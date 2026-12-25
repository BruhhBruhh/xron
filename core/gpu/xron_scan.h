// SPDX-License-Identifier: GPL-2.0-or-later
// xron_scan.h — the PATTERN layer, moved GPU-side (option 2 / "C-side keygen").
//
// This is a deliberate design change: key generation + PHC encoding + the
// XENBLOCKS pattern scan (which used to live in the MIT xron_core) are performed
// in the GPL C worker so it can report ONLY the rare hits, removing the Python
// per-hash driver cap. These functions mirror xron_core/{protocol,encoding}.py
// EXACTLY and are cross-checked byte-for-byte (see core/gpu/test_scan + the
// GPU path's check). Pure C++ (no CUDA) so it is unit-testable off-GPU.
#ifndef XRON_SCAN_H
#define XRON_SCAN_H
#include <cstdint>
#include <cstdio>
#include <string>

namespace xron {

// --- argon2 PHC base64: standard alphabet, NO '=' padding (== encoding.py) --- //
inline std::string b64_nopad(const uint8_t *d, size_t n) {
    static const char B64[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string o;
    o.reserve((n + 2) / 3 * 4);
    size_t i = 0;
    for (; i + 3 <= n; i += 3) {
        uint32_t v = (uint32_t(d[i]) << 16) | (uint32_t(d[i + 1]) << 8) | d[i + 2];
        o += B64[(v >> 18) & 63]; o += B64[(v >> 12) & 63];
        o += B64[(v >> 6) & 63];  o += B64[v & 63];
    }
    size_t rem = n - i;
    if (rem == 1) {
        uint32_t v = uint32_t(d[i]) << 16;
        o += B64[(v >> 18) & 63]; o += B64[(v >> 12) & 63];     // 2 chars, no pad
    } else if (rem == 2) {
        uint32_t v = (uint32_t(d[i]) << 16) | (uint32_t(d[i + 1]) << 8);
        o += B64[(v >> 18) & 63]; o += B64[(v >> 12) & 63]; o += B64[(v >> 6) & 63];
    }
    return o;
}

// Reconstruct the argon2id PHC string from raw digest + salt + params
// (== xron_core.encoding.encode_phc).
inline std::string encode_phc(const uint8_t *raw, size_t raw_len,
                              const uint8_t *salt, size_t salt_len,
                              uint32_t m, uint32_t t, uint32_t p, uint32_t version) {
    char hdr[96];
    int k = std::snprintf(hdr, sizeof(hdr), "$argon2id$v=%u$m=%u,t=%u,p=%u$",
                          version, m, t, p);
    std::string s(hdr, (size_t)k);
    s += b64_nopad(salt, salt_len);
    s += '$';
    s += b64_nopad(raw, raw_len);
    return s;
}

// Classify an encoded PHC string (== xron_core.protocol.classify, minus the XUNI
// time-window gate, which the Python reader applies). Returns:
//   0 = none, 1 = normal (XEN11), 2 = super (XEN11 + >=50 uppercase), 3 = xuni.
enum { TAG_NONE = 0, TAG_NORMAL = 1, TAG_SUPER = 2, TAG_XUNI = 3 };

inline int classify(const std::string &enc) {
    const int TAIL = 87, SUPER_MIN = 50;
    size_t n = enc.size();
    std::string tail = n > (size_t)TAIL ? enc.substr(n - TAIL) : enc;
    if (tail.find("XEN11") != std::string::npos) {           // normal block
        size_t dollar = enc.rfind('$');                      // hash segment
        int up = 0;
        if (dollar != std::string::npos)
            for (size_t i = dollar + 1; i < n; ++i)
                if (enc[i] >= 'A' && enc[i] <= 'Z') ++up;
        return up >= SUPER_MIN ? TAG_SUPER : TAG_NORMAL;
    }
    // XUNI[0-9] anywhere (window gate handled by the Python reader)
    for (size_t i = 0; i + 4 < n; ++i)
        if (enc[i] == 'X' && enc[i + 1] == 'U' && enc[i + 2] == 'N' &&
            enc[i + 3] == 'I' && enc[i + 4] >= '0' && enc[i + 4] <= '9')
            return TAG_XUNI;
    return TAG_NONE;
}

// --- key generation (== format of xron_core.protocol.generate_key) --- //
// The reference key is sha256(random chars).hexdigest() -> 64 lowercase hex. The
// server only re-hashes `key` as the argon2 password, so any 64-hex string is a
// valid, correctly-formatted key; we draw it straight from a fast PRNG.
struct Rng {  // xorshift128+ seeded from a 64-bit seed via splitmix64
    uint64_t s0, s1;
    explicit Rng(uint64_t seed) {
        auto sm = [&]() {
            uint64_t z = (seed += 0x9E3779B97F4A7C15ULL);
            z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
            z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
            return z ^ (z >> 31);
        };
        s0 = sm(); s1 = sm();
    }
    uint64_t next() {
        uint64_t x = s0, y = s1;
        s0 = y;
        x ^= x << 23;
        s1 = x ^ y ^ (x >> 17) ^ (y >> 26);
        return s1 + y;
    }
};

// Write 64 lowercase hex chars (32 random bytes) into out[0..63]. Not NUL-term.
inline void gen_key_hex(Rng &rng, char *out) {
    static const char HX[] = "0123456789abcdef";
    for (int w = 0; w < 4; ++w) {              // 4 x 64-bit = 32 bytes = 64 hex
        uint64_t v = rng.next();
        for (int b = 0; b < 8; ++b) {
            uint8_t byte = (uint8_t)(v >> (b * 8));
            out[w * 16 + b * 2]     = HX[byte >> 4];
            out[w * 16 + b * 2 + 1] = HX[byte & 0xF];
        }
    }
}

}  // namespace xron
#endif  // XRON_SCAN_H
