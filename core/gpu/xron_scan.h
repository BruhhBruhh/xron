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
#include <cstring>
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

// --- SHA-256 (public domain) + challenge keygen ------------------------------ //
// Sovereign/challenge mode: the key is sha256(prefix + grind) instead of random,
// where prefix = "XRON1|<challenge>|<rigID>|<account>|". This MUST reproduce
// xron_core.protocol.challenge_key byte for byte (cross-checked off-GPU by
// core/gpu/test_challenge_key). challenge.py folds the epoch challenge into the
// argon2 password so the work commits the epoch (freshness).
struct Sha256 {
    uint32_t h[8];
    uint64_t total;
    uint8_t buf[64];
    size_t buflen;
    Sha256() { reset(); }
    void reset() {
        static const uint32_t iv[8] = {0x6a09e667u, 0xbb67ae85u, 0x3c6ef372u,
            0xa54ff53au, 0x510e527fu, 0x9b05688cu, 0x1f83d9abu, 0x5be0cd19u};
        for (int i = 0; i < 8; ++i) h[i] = iv[i];
        total = 0; buflen = 0;
    }
    static uint32_t ror(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
    void block(const uint8_t *p) {
        static const uint32_t k[64] = {
            0x428a2f98u,0x71374491u,0xb5c0fbcfu,0xe9b5dba5u,0x3956c25bu,0x59f111f1u,0x923f82a4u,0xab1c5ed5u,
            0xd807aa98u,0x12835b01u,0x243185beu,0x550c7dc3u,0x72be5d74u,0x80deb1feu,0x9bdc06a7u,0xc19bf174u,
            0xe49b69c1u,0xefbe4786u,0x0fc19dc6u,0x240ca1ccu,0x2de92c6fu,0x4a7484aau,0x5cb0a9dcu,0x76f988dau,
            0x983e5152u,0xa831c66du,0xb00327c8u,0xbf597fc7u,0xc6e00bf3u,0xd5a79147u,0x06ca6351u,0x14292967u,
            0x27b70a85u,0x2e1b2138u,0x4d2c6dfcu,0x53380d13u,0x650a7354u,0x766a0abbu,0x81c2c92eu,0x92722c85u,
            0xa2bfe8a1u,0xa81a664bu,0xc24b8b70u,0xc76c51a3u,0xd192e819u,0xd6990624u,0xf40e3585u,0x106aa070u,
            0x19a4c116u,0x1e376c08u,0x2748774cu,0x34b0bcb5u,0x391c0cb3u,0x4ed8aa4au,0x5b9cca4fu,0x682e6ff3u,
            0x748f82eeu,0x78a5636fu,0x84c87814u,0x8cc70208u,0x90befffau,0xa4506cebu,0xbef9a3f7u,0xc67178f2u};
        uint32_t w[64];
        for (int i = 0; i < 16; ++i)
            w[i] = ((uint32_t)p[i*4] << 24) | ((uint32_t)p[i*4+1] << 16) |
                   ((uint32_t)p[i*4+2] << 8) | (uint32_t)p[i*4+3];
        for (int i = 16; i < 64; ++i) {
            uint32_t s0 = ror(w[i-15],7) ^ ror(w[i-15],18) ^ (w[i-15] >> 3);
            uint32_t s1 = ror(w[i-2],17) ^ ror(w[i-2],19) ^ (w[i-2] >> 10);
            w[i] = w[i-16] + s0 + w[i-7] + s1;
        }
        uint32_t a=h[0],b=h[1],c=h[2],d=h[3],e=h[4],f=h[5],g=h[6],hh=h[7];
        for (int i = 0; i < 64; ++i) {
            uint32_t S1 = ror(e,6) ^ ror(e,11) ^ ror(e,25);
            uint32_t ch = (e & f) ^ (~e & g);
            uint32_t t1 = hh + S1 + ch + k[i] + w[i];
            uint32_t S0 = ror(a,2) ^ ror(a,13) ^ ror(a,22);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            uint32_t t2 = S0 + maj;
            hh=g; g=f; f=e; e=d+t1; d=c; c=b; b=a; a=t1+t2;
        }
        h[0]+=a; h[1]+=b; h[2]+=c; h[3]+=d; h[4]+=e; h[5]+=f; h[6]+=g; h[7]+=hh;
    }
    void update(const uint8_t *p, size_t n) {
        total += n;
        while (n) {
            size_t take = 64 - buflen; if (take > n) take = n;
            std::memcpy(buf + buflen, p, take);
            buflen += take; p += take; n -= take;
            if (buflen == 64) { block(buf); buflen = 0; }
        }
    }
    void final(uint8_t out[32]) {
        uint64_t bits = total * 8;  // capture length BEFORE padding
        uint8_t one = 0x80; update(&one, 1);
        uint8_t zero = 0;
        while (buflen != 56) update(&zero, 1);
        uint8_t lb[8];
        for (int i = 0; i < 8; ++i) lb[i] = (uint8_t)(bits >> (56 - i * 8));
        update(lb, 8);
        for (int i = 0; i < 8; ++i) {
            out[i*4]   = (uint8_t)(h[i] >> 24); out[i*4+1] = (uint8_t)(h[i] >> 16);
            out[i*4+2] = (uint8_t)(h[i] >> 8);  out[i*4+3] = (uint8_t)(h[i]);
        }
    }
};

inline void sha256_hex(const uint8_t *data, size_t n, char *out /* 64 */) {
    Sha256 s; s.update(data, n);
    uint8_t d[32]; s.final(d);
    static const char HX[] = "0123456789abcdef";
    for (int i = 0; i < 32; ++i) { out[i*2] = HX[d[i] >> 4]; out[i*2+1] = HX[d[i] & 0xF]; }
}

// key = sha256(prefix + decimal(grind)) -> 64 lowercase hex, matching
// xron_core.protocol.challenge_key(challenge, rigID, account, grind).
inline void gen_key_challenge(const std::string &prefix, uint64_t grind, char *out) {
    std::string s = prefix;
    s += std::to_string(grind);
    sha256_hex((const uint8_t *)s.data(), s.size(), out);
}

}  // namespace xron
#endif  // XRON_SCAN_H
