// SPDX-License-Identifier: GPL-2.0-or-later
// xron_hash — persistent GPU hashing worker over argon2-gpu (MIT).
//
// Protocol (line-based on stdin/stdout), so Python can drive it as a long-lived
// process and avoid per-batch spawn cost:
//   argv: <salt_hex> <t_cost> <m_cost> <lanes> <out_len>
//   then, repeatedly:  read an integer N, then N key lines; emit N hex-digest lines.
//   N<=0 emits a blank line (keep-alive). EOF ends the process.
//
// Build with build_rig.sh + compile_glue.sh on a GPU rig. This is the real
// `cuda_raw_backend` behind xron_core.hasher.GpuHasher (via core/gpu/cuda_backend.py).
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <memory>
#include <string>
#include <vector>

#include "argon2-gpu-common/argon2-common.h"
#include "argon2-gpu-common/argon2params.h"
#include "argon2-cuda/globalcontext.h"
#include "argon2-cuda/programcontext.h"
#include "argon2-cuda/processingunit.h"
#include "argon2-cuda/device.h"

using argon2::Argon2Params;
using argon2::ARGON2_ID;
using argon2::ARGON2_VERSION_13;

static std::vector<uint8_t> hexdecode(const std::string &h) {
    std::vector<uint8_t> o;
    o.reserve(h.size() / 2);
    for (size_t i = 0; i + 1 < h.size(); i += 2)
        o.push_back((uint8_t)strtol(h.substr(i, 2).c_str(), nullptr, 16));
    return o;
}

int main(int argc, char **argv) {
    if (argc < 6) {
        std::cerr << "usage: xron_hash <salt_hex> <t> <m> <lanes> <outlen>\n";
        return 2;
    }
    std::vector<uint8_t> salt = hexdecode(argv[1]);
    uint32_t t = (uint32_t)atoi(argv[2]);
    uint32_t m = (uint32_t)atoi(argv[3]);
    uint32_t lanes = (uint32_t)atoi(argv[4]);
    int outlen = atoi(argv[5]);

    argon2::cuda::GlobalContext global;
    auto &devs = global.getAllDevices();
    if (devs.empty()) { std::cerr << "no cuda device\n"; return 3; }
    const argon2::cuda::Device &dev = devs[0];
    argon2::cuda::ProgramContext ctx(
        &global, std::vector<argon2::cuda::Device>{dev}, ARGON2_ID, ARGON2_VERSION_13);
    Argon2Params params(outlen, salt.data(), salt.size(), nullptr, 0, nullptr, 0, t, m, lanes);

    static const char *HX = "0123456789abcdef";
    // Reuse one ProcessingUnit across same-size batches — constructing it
    // allocates GPU memory, so rebuilding per batch was the throughput killer.
    std::unique_ptr<argon2::cuda::ProcessingUnit> unit;
    int cur_n = -1;
    std::string line;
    while (std::getline(std::cin, line)) {
        int n = atoi(line.c_str());
        if (n <= 0) { std::cout << "\n"; std::cout.flush(); continue; }
        std::vector<std::string> keys;
        keys.reserve(n);
        for (int i = 0; i < n; ++i) {
            std::string k;
            if (!std::getline(std::cin, k)) { n = (int)keys.size(); break; }
            keys.push_back(k);
        }
        if (n == 0) continue;
        if (n != cur_n) {
            unit.reset();  // free the old unit's GPU memory BEFORE allocating the new one
            unit.reset(new argon2::cuda::ProcessingUnit(&ctx, &params, &dev, (size_t)n, false, false));
            cur_n = n;
        }
        for (int i = 0; i < n; ++i)
            unit->setPassword((size_t)i, keys[i].data(), keys[i].size());
        unit->beginProcessing();
        unit->endProcessing();
        std::vector<uint8_t> out(outlen);
        std::string obuf;
        obuf.reserve((size_t)n * (outlen * 2 + 1));
        for (int i = 0; i < n; ++i) {
            unit->getHash((size_t)i, out.data());
            for (int j = 0; j < outlen; ++j) {
                obuf.push_back(HX[out[j] >> 4]);
                obuf.push_back(HX[out[j] & 0xF]);
            }
            obuf.push_back('\n');
        }
        std::cout << obuf;
        std::cout.flush();
    }
    return 0;
}
