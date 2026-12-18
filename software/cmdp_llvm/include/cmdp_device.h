#pragma once
#include "cmdp.h"

// Each marker describes one complete, initialized packet of future targets.
// Zero denotes an unused lane. The pass validates the region and the entire
// phase before inserting the per-lane guard and device store.
extern "C" {
void cmdp_va8_candidate(const void *base, size_t bytes, const uintptr_t va[8],
                        size_t lines, const char *id) noexcept;
void cmdp_fid16_candidate(const void *base, size_t bytes, const uint32_t rows[16],
                          size_t row_bytes, const char *id) noexcept;
}

namespace cmdp {
enum Format : unsigned { va = 1, fid1 = 2 };

// Trusted host adapter. One immutable device mapping, one phase owner per
// worker. Pass the checked doorbell page and the exact application subrange.
// The owner retains the arena and excludes writers until the whole team has
// stopped and the host has checked the device. No mapped memory is owned here.
struct Binding {
    const void *arena;
    size_t capacity;
    const void *base;
    size_t bytes;
    const char *id;
    Format format;
    uint64_t *page;
    unsigned worker;
};
bool bind_worker(const Binding &) noexcept;
bool unbind_worker() noexcept;
} // namespace cmdp
