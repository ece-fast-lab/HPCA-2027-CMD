#include "cmdp.h"

alignas(64) static unsigned char buffer[256];

static __attribute__((noinline)) unsigned char read_byte(
    const unsigned char *base, size_t span, size_t offset, size_t length) {
    cmdp_region_scope region(base, span, "dynamic");
    cmdp_phase_scope phase;
    cmdp_hint_candidate(base, span, base + offset, length, "dynamic");
    return base[offset];
}

int main() {
    unsigned sum = 0;
    sum += read_byte(buffer, 128, 64, 4);
    sum += read_byte(buffer + 1, 64, 0, 1);
    sum += read_byte(buffer + 1, 127, 63, 64);
    sum += read_byte(buffer, 64, 63, 2);
    sum += read_byte(buffer, 128, 64, 0);
    sum += read_byte(buffer, 128, 64, SIZE_MAX);
    sum += read_byte(buffer, SIZE_MAX, 64, 1);
    return sum;
}
