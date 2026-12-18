#include "cmdp_device.h"
#include <cstring>
#include <immintrin.h>

namespace {
struct Worker {
    cmdp::Binding mapping{};
    bool registered{}, active{}, issued_phase{}, closed{}, failed{};
};
thread_local Worker state;
constexpr uintptr_t limit = uintptr_t{1} << 48;

bool valid(const cmdp::Binding &b) {
    auto begin = reinterpret_cast<uintptr_t>(b.arena);
    auto base = reinterpret_cast<uintptr_t>(b.base);
    auto page = reinterpret_cast<uintptr_t>(b.page);
    if (!begin || begin >= limit || b.capacity > limit - begin ||
        !b.bytes || b.bytes > b.capacity || base < begin ||
        base - begin > b.capacity - b.bytes || !b.id || !*b.id ||
        !page || (page & 4095) || page > limit - 4096 || b.worker >= 32 ||
        (page < begin + b.capacity && begin < page + 4096))
        return false;
    // The FID1 host sets CSR106 to row zero and CSR107 to the exact
    // inclusive maximum plus 4 lines/row before binding the workers.
    return b.format == cmdp::va ||
           (b.format == cmdp::fid1 && !(base & 63) && !(b.bytes % 256) &&
            b.bytes >= 512 && b.bytes / 256 - 1 <= UINT32_MAX);
}
}

bool cmdp::bind_worker(const Binding &b) noexcept {
    if (state.mapping.page || !valid(b)) {
        state.failed = true;
        return false;
    }
    state = {b};
    return true;
}

bool cmdp::unbind_worker() noexcept {
    bool ok = !state.failed && !state.registered && !state.active &&
              state.issued_phase && state.closed;
    state = {};
    return ok;
}

// This ABI is emitted after proof. SSA carries the result to the guarded
// stores. No per-hint TLS reads, string comparisons, or map lookups.
extern "C" void *cmdp_device_acquire(const void *base, size_t bytes,
                                    const char *id, unsigned format) noexcept {
    const auto &b = state.mapping;
    if (state.failed || state.registered || state.active || state.closed ||
        !b.page || base != b.base || bytes != b.bytes || format != b.format ||
        !id || std::strcmp(id, b.id)) {
        state.failed = true;
        return nullptr;
    }
    state.registered = true;
    return b.page + state.mapping.worker * 16;
}

extern "C" void cmdp_phase_begin() noexcept {
    if (state.active) state.failed = true;
    state.active = true;
}

extern "C" void cmdp_init_complete() noexcept { cmdp_phase_begin(); }

extern "C" void cmdp_phase_end() noexcept {
    if (!state.active) state.failed = true;
    if (state.registered) {
        _mm_sfence(); // Orders this worker's stores. Device idle is a host check.
        state.issued_phase = true;
    }
    state.active = false;
}

extern "C" void cmdp_device_release(const void *base, size_t bytes, const char *id) noexcept {
    const auto &b = state.mapping;
    if (state.active || !state.registered || !state.issued_phase ||
        b.base != base || b.bytes != bytes || !id || !b.id || std::strcmp(id, b.id))
        state.failed = true;
    state.registered = false;
    state.closed = true;
}
