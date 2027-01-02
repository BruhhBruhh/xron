// SPDX-License-Identifier: GPL-2.0-or-later
// Off-GPU cross-check: xron_scan.h SHA-256 + gen_key_challenge must reproduce
// xron_core.protocol.challenge_key byte for byte. Pure C++ (no CUDA), so it runs
// anywhere:
//   clang++ -std=c++11 -I. test_challenge_key.cpp -o /tmp/ck && /tmp/ck
// then diff its KEY/SHA lines against the Python reference:
//   python3 - <<'PY'
//   import hashlib; from xron_core.protocol import challenge_key
//   # ... same (challenge, rigID, account, grind) tuples ...
//   PY
#include "xron_scan.h"
#include <cstdio>
#include <string>

int main() {
    char out[65];
    out[64] = 0;
    xron::sha256_hex((const uint8_t *)"abc", 3, out);          printf("SHA_ABC %s\n", out);
    xron::sha256_hex((const uint8_t *)"", 0, out);             printf("SHA_EMPTY %s\n", out);
    std::string lng(200, 'x');                                  // multi-block
    xron::sha256_hex((const uint8_t *)lng.data(), lng.size(), out); printf("SHA_200X %s\n", out);
    std::string bb(55, 'a'); bb += 'b';                         // 56 bytes: padding edge
    xron::sha256_hex((const uint8_t *)bb.data(), bb.size(), out); printf("SHA_56 %s\n", out);

    std::string prefix = "XRON1|deadbeef|SomeBase58Rig|abc123|";
    unsigned long long gs[] = {0ULL, 1ULL, 42ULL, 1000000ULL, 18446744073709551615ULL};
    for (unsigned long long g : gs) {
        xron::gen_key_challenge(prefix, g, out);
        printf("KEY %llu %s\n", g, out);
    }
    return 0;
}
