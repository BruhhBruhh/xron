// SPDX-License-Identifier: GPL-2.0-or-later
// xron_mine — the FULL GPU miner worker (option 2 / "C-side keygen").
//
// Unlike xron_hash (which returns every digest for the Python driver to encode &
// scan), xron_mine does keygen + PHC-encode + the XENBLOCKS pattern scan ITSELF,
// in C, and emits ONLY the rare hits. That removes the Python per-hash driver cap
// (~15k H/s) so the GPU runs at its real ceiling. Pattern logic lives here via
// xron_scan.h — a deliberate move into the GPL layer (see core/LICENSING.md).
//
//   argv: <salt_hex> <t> <m> <lanes> <outlen> <batch> [seed]
//   stdout protocol (line-based):
//     PROG <cumulative_hash_count>            (progress, ~1/batch, for H/s)
//     HIT <tag> <key_hex> <encoded>           (tag: 1=normal 2=super 3=xuni)
//   EOF/closed stdin ends the process.
#include <csignal>
#include <cstdint>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <iostream>
#include <memory>
#include <string>
#include <unistd.h>
#include <vector>

#include "argon2-gpu-common/argon2-common.h"
#include "argon2-gpu-common/argon2params.h"
#include "argon2-cuda/globalcontext.h"
#include "argon2-cuda/programcontext.h"
#include "argon2-cuda/processingunit.h"
#include "argon2-cuda/device.h"
#include "xron_scan.h"

using argon2::Argon2Params;
using argon2::ARGON2_ID;
using argon2::ARGON2_VERSION_13;

static std::vector<uint8_t> hexdecode(const std::string &h) {
    std::vector<uint8_t> o; o.reserve(h.size() / 2);
    for (size_t i = 0; i + 1 < h.size(); i += 2)
        o.push_back((uint8_t)strtol(h.substr(i, 2).c_str(), nullptr, 16));
    return o;
}

static uint64_t seed_from_urandom() {
    uint64_t s = 0;
    std::ifstream f("/dev/urandom", std::ios::binary);
    if (f) f.read(reinterpret_cast<char *>(&s), sizeof(s));
    if (!s) s = (uint64_t)time(nullptr) ^ ((uint64_t)getpid() << 32);
    return s;
}

int main(int argc, char **argv) {
    if (argc < 7) {
        std::cerr << "usage: xron_mine <salt_hex> <t> <m> <lanes> <outlen> <batch> [depth] [seed]\n";
        return 2;
    }
    std::vector<uint8_t> salt = hexdecode(argv[1]);
    uint32_t t = (uint32_t)atoi(argv[2]), m = (uint32_t)atoi(argv[3]);
    uint32_t lanes = (uint32_t)atoi(argv[4]);
    int outlen = atoi(argv[5]);
    int batch = atoi(argv[6]);
    int depth = argc > 7 ? atoi(argv[7]) : 3;        // # batches kept in flight
    if (depth < 1) depth = 1;
    uint64_t seed = argc > 8 ? strtoull(argv[8], nullptr, 10) : seed_from_urandom();
    const uint32_t VERSION = 19;

    // Sovereign/challenge mode (challenge.py): XRON_CHALLENGE_PREFIX =
    // "XRON1|<challenge>|<rigID>|<account>|". When set, keygen is
    // sha256(prefix + grind) instead of random, and each HIT carries its grind so
    // the verifier can re-derive the key. XRON_GRIND_BASE (default a urandom draw)
    // offsets the counter so a restart within an epoch doesn't refind the same
    // proofs. The prefix MUST match challenge_key's preimage byte for byte.
    const char *cprefix = getenv("XRON_CHALLENGE_PREFIX");
    const bool sovereign = cprefix && *cprefix;
    const std::string prefix = sovereign ? std::string(cprefix) : std::string();
    uint64_t next_grind = 0;
    if (sovereign) {
        if (const char *gb = getenv("XRON_GRIND_BASE")) next_grind = strtoull(gb, nullptr, 10);
        else next_grind = seed_from_urandom();
    }

    argon2::cuda::GlobalContext global;
    auto &devs = global.getAllDevices();
    if (devs.empty()) { std::cerr << "no cuda device\n"; return 3; }
    const argon2::cuda::Device &dev = devs[0];
    argon2::cuda::ProgramContext ctx(
        &global, std::vector<argon2::cuda::Device>{dev}, ARGON2_ID, ARGON2_VERSION_13);
    Argon2Params params(outlen, salt.data(), salt.size(), nullptr, 0, nullptr, 0, t, m, lanes);

    // Option 2b — GPU-side pipeline: keep `depth` batches in flight across `depth`
    // ProcessingUnits (each on its own CUDA stream). While the GPU computes the
    // other units, the CPU does keygen for the slot it just drained and scans the
    // results it just read — so keygen + encode + scan overlap GPU compute instead
    // of stalling it (the single-stream version idled the GPU on that CPU work).
    // argon2-gpu builds as C++11 (no std::make_unique) — match xron_hash.cpp.
    std::vector<std::unique_ptr<argon2::cuda::ProcessingUnit>> units((size_t)depth);
    std::vector<std::vector<char>> keys((size_t)depth);     // keys[slot][batch*64]
    std::vector<std::vector<uint64_t>> grinds((size_t)depth); // grinds[slot][batch] (sovereign)
    for (int s = 0; s < depth; ++s) {
        units[s].reset(new argon2::cuda::ProcessingUnit(&ctx, &params, &dev, (size_t)batch, false, false));
        keys[s].resize((size_t)batch * 64);
        grinds[s].resize((size_t)batch);
    }

    // Exit cleanly when the driver goes away: SIGPIPE (closed stdout) and
    // SIGTERM both just end the process. The worker generates its own work, so
    // it never reads stdin — it runs flat out until the driver kills it.
    std::signal(SIGPIPE, SIG_DFL);

    xron::Rng rng(seed);
    std::vector<uint8_t> out(outlen);
    uint64_t count = 0;

    // Correctness self-check: XRON_MINE_DEBUG=N emits the first N computed
    // (key, encoded) pairs so the driver can recompute argon2id(key,salt) on the
    // CPU and confirm the whole GPU keygen->hash->encode chain is byte-correct.
    // It also catches any key<->result mispairing in the pipeline ring.
    long dbg = 0;
    if (const char *e = getenv("XRON_MINE_DEBUG")) dbg = atol(e);

    auto fill_and_launch = [&](int s) {
        for (int i = 0; i < batch; ++i) {
            char *k = &keys[(size_t)s][(size_t)i * 64];
            if (sovereign) {
                uint64_t g = next_grind++;
                grinds[(size_t)s][(size_t)i] = g;
                xron::gen_key_challenge(prefix, g, k);   // key = sha256(prefix + grind)
            } else {
                xron::gen_key_hex(rng, k);
            }
            units[s]->setPassword((size_t)i, k, 64);
        }
        units[s]->beginProcessing();                 // async launch on slot s's stream
    };

    // Prime: launch all `depth` batches so the GPU has a full queue.
    for (int s = 0; s < depth; ++s) fill_and_launch(s);

    for (uint64_t it = 0;; ++it) {
        int s = (int)(it % (uint64_t)depth);         // drain the oldest in-flight slot
        units[s]->endProcessing();                   // wait only for slot s (others keep computing)
        for (int i = 0; i < batch; ++i) {
            units[s]->getHash((size_t)i, out.data());
            std::string enc = xron::encode_phc(out.data(), (size_t)outlen,
                                               salt.data(), salt.size(), m, t, lanes, VERSION);
            const char *key = &keys[(size_t)s][(size_t)i * 64];
            if (dbg > 0) {                            // self-check: dump (key, encoded)
                std::cout << "DBG " << std::string(key, 64) << " " << enc << "\n";
                std::cout.flush();
                --dbg;
            }
            int tag = xron::classify(enc);
            if (tag) {
                if (sovereign)   // HIT <tag> <grind> <key> <encoded>
                    std::cout << "HIT " << tag << " " << grinds[(size_t)s][(size_t)i]
                              << " " << std::string(key, 64) << " " << enc << "\n";
                else             // HIT <tag> <key> <encoded>
                    std::cout << "HIT " << tag << " " << std::string(key, 64) << " " << enc << "\n";
                std::cout.flush();
            }
        }
        count += (uint64_t)batch;
        std::cout << "PROG " << count << "\n";
        std::cout.flush();
        fill_and_launch(s);                           // refill + relaunch this slot (CPU work overlaps the other streams)
    }
    return 0;
}
