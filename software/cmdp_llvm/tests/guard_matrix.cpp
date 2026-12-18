// The probe is linked with a counting stub in a separate translation unit.
// The stub has no bounds checks, so a missing compiler guard is observable.
#include "cmdp.h"

#ifndef CMDP_COUNTER
extern "C" unsigned char probe(const unsigned char *base, size_t span,
                               const unsigned char *address, size_t length) {
    cmdp_region_scope region(base, span, "matrix");
    cmdp_phase_scope phase;
    cmdp_hint_candidate(base, span, address, length, "matrix");
    return *base;
}
#else
#include <cstdio>

extern "C" unsigned char probe(const unsigned char *, size_t, const unsigned char *, size_t);
static unsigned issued;
extern "C" void cmdp_register_region(const void *, size_t, const char *) noexcept {}
extern "C" void cmdp_unregister_region(const void *, size_t, const char *) noexcept {}
extern "C" void cmdp_phase_begin() noexcept {}
extern "C" void cmdp_phase_end() noexcept {}
extern "C" void cmdp_hint_region(const void *, size_t, const void *,
                                 size_t, const char *) noexcept {
    ++issued;
}

int main() {
    alignas(64) unsigned char buffer[512] = {};
    using Wide = unsigned __int128;
    const size_t spans[] = {0, 1, 63, 64, 65, 126, 127, 128, 129, 191, 192, 256, SIZE_MAX};
    const size_t sizes[] = {0, 1, 2, 63, 64, 65, 127, 128, 129, 192, SIZE_MAX};
    unsigned checks = 0;
    for (int shift = 0; shift < 64; ++shift) {
        auto *base = buffer + 64 + shift;
        for (size_t span : spans) {
            for (int offset = -64; offset <= 256; ++offset) {
                auto *address = base + offset;
                for (size_t size : sizes) {
                    Wide start = uintptr_t(base), pos = uintptr_t(address);
                    Wide line_begin = pos / 64 * 64;
                    Wide line_end = (pos + size + 63) / 64 * 64;
                    unsigned expected = size && start + span <= UINTPTR_MAX &&
                                        line_begin >= start && line_end <= start + span;
                    issued = 0;
                    probe(base, span, address, size);
                    if (issued != expected) {
                        std::fprintf(stderr, "shift=%d span=%zu offset=%d size=%zu issued=%u expected=%u\n",
                                     shift, span, offset, size, issued, expected);
                        return 1;
                    }
                    ++checks;
                }
            }
        }
    }
    std::printf("Verified %u compiler guards\n", checks);
}
#endif
