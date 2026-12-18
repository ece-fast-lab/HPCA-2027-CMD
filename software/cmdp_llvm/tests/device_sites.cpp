#include "cmdp_device.h"

extern "C" unsigned scalar(const uint8_t *base, size_t bytes, uintptr_t address,
                            size_t size) noexcept {
    cmdp_region_scope life(base, bytes, "scalar");
    cmdp_phase_scope phase;
    cmdp_hint_candidate(base, bytes, reinterpret_cast<const void *>(address), size, "scalar");
    return *base;
}

extern "C" unsigned packet(const uint8_t *base, size_t bytes, const uintptr_t *va,
                            size_t lines) noexcept {
    cmdp_region_scope life(base, bytes, "packet");
    cmdp_phase_scope phase;
    cmdp_va8_candidate(base, bytes, va, lines, "packet");
    return *base;
}

extern "C" unsigned paired(const uint8_t *base, size_t bytes, const uint32_t *ids,
                            size_t width) noexcept {
    cmdp_region_scope life(base, bytes, "paired");
    cmdp_phase_scope phase;
    cmdp_fid16_candidate(base, bytes, ids, width, "paired");
    return *base;
}

extern "C" bool unknown_effect(uint8_t *) noexcept;

extern "C" unsigned unproven(uint8_t *base, size_t n, const uintptr_t *va) noexcept {
    cmdp_region_scope life(base, n, "unknown");
    cmdp_phase_scope phase;
    cmdp_va8_candidate(base, n, va, 1, "unknown");
    return *base + unknown_effect(base);
}

extern "C" unsigned writes(uint8_t *base, size_t n, const uint32_t *ids) noexcept {
    cmdp_region_scope life(base, n, "writer");
    cmdp_phase_scope phase;
    cmdp_fid16_candidate(base, n, ids, 256, "writer");
    return ++*base;
}

extern "C" unsigned outside(const uint8_t *base, size_t n, const uintptr_t *va) noexcept {
    cmdp_region_scope life(base, n, "outside");
    cmdp_va8_candidate(base, n, va, 1, "outside");
    return *base;
}

extern "C" unsigned mixed(const uint8_t *base, size_t n, const uintptr_t *va,
                           const uint32_t *ids) noexcept {
    cmdp_region_scope life(base, n, "mixed");
    cmdp_phase_scope phase;
    cmdp_va8_candidate(base, n, va, 1, "mixed");
    cmdp_fid16_candidate(base, n, ids, 256, "mixed");
    return *base;
}

extern "C" unsigned repeated(const uint8_t *base, size_t n, const uintptr_t *va,
                             unsigned times) noexcept {
    cmdp_region_scope life(base, n, "repeated");
    unsigned sum = 0;
    for (unsigned i = 0; i < times; ++i) {
        cmdp_phase_scope phase;
        cmdp_va8_candidate(base, n, va, 1, "repeated");
        sum += *base;
    }
    return sum;
}
