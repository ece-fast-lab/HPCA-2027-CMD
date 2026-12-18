#include "cmdp.h"

#include <cinttypes>
#include <cstdio>
#include <cstdlib>
#include <map>
#include <string>
#include <unordered_map>

namespace {

struct Range {
    const void *base;
    size_t bytes;
};

// Registration and phase state belong to the issuing thread. A worker can
// unregister its own range without revoking an identical range on a peer.
// A transparent comparator lets the hot path look up a C string directly.
// In particular, long graph IDs must not allocate a temporary per hint.
thread_local std::map<std::string, Range, std::less<>> regions;
thread_local unsigned depth;
thread_local bool invalid_phase;
thread_local uint64_t phase_hints;
thread_local uint64_t invalid_hints;

bool tracing_enabled() {
    static const bool enabled = [] {
        const char *value = std::getenv("CMDP_TRACE");
        return value && value[0] && value[0] != '0';
    }();
    return enabled;
}

void record(bool valid, const void *address, size_t size) {
    if (!valid) {
        if (tracing_enabled() && ++invalid_hints <= 8)
            std::fprintf(stderr, "CMDP runtime: invalid hint address=%p size=%zu active=%d\n",
                         address, size, depth == 1 && !invalid_phase);
        return;
    }
    ++phase_hints;
    // Software validation only. No device commands are submitted here.
}

bool matches(const Range &region, const void *base, size_t size) {
    return region.base == base && region.bytes == size;
}

}  // namespace

extern "C" void cmdp_phase_begin() noexcept {
    if (depth++ == 0) {
        invalid_phase = false;
        phase_hints = 0;
    } else {
        invalid_phase = true;
    }
}

extern "C" void cmdp_init_complete() noexcept {
    cmdp_phase_begin();
}

extern "C" void cmdp_phase_end() noexcept {
    if (!depth || --depth)
        return;
    if (tracing_enabled())
        std::fprintf(stderr, "CMDP runtime: phase end, hints=%" PRIu64 "\n", phase_hints);
    phase_hints = 0;
}

extern "C" void cmdp_register_region(
    const void *base, size_t bytes, const char *id) noexcept {
    if (!id || !*id)
        return;
    if (depth || !base || !bytes || bytes > UINTPTR_MAX - uintptr_t(base) ||
        !regions.emplace(id, Range{base, bytes}).second) {
        // Ambiguous registration or lifetime change revokes authorization.
        regions.erase(id);
        invalid_phase = depth != 0;
        return;
    }
    if (tracing_enabled())
        std::fprintf(stderr, "CMDP runtime: register base=%p size=%zu id=%s\n",
                     base, bytes, id);
}

extern "C" void cmdp_unregister_region(
    const void *base, size_t bytes, const char *id) noexcept {
    if (!id || !*id)
        return;
    auto found = regions.find(id);
    if (depth)
        invalid_phase = true;
    if (found == regions.end())
        return;
    if (tracing_enabled() && matches(found->second, base, bytes))
        std::fprintf(stderr, "CMDP runtime: unregister base=%p size=%zu id=%s\n",
                     base, bytes, id);
    regions.erase(found);
}

extern "C" void cmdp_hint_region(
    const void *base, size_t bytes, const void *address, size_t size,
    const char *id) noexcept {
    auto found = id ? regions.find(id) : regions.end();
    record(depth == 1 && !invalid_phase && found != regions.end() &&
           matches(found->second, base, bytes) &&
           cmdp_cacheline_contained(base, bytes, address, size), address, size);
}

// Preserve the old runtime ABI in an isolated registry. A legacy caller
// cannot authorize a compiler-generated request with an anonymous range.
namespace {
thread_local std::unordered_map<const void *, size_t> legacy;
}

extern "C" void cmdp_register(const void *base, size_t bytes) noexcept {
    legacy[base] = bytes;
}

extern "C" void cmdp_unregister(const void *base, size_t bytes) noexcept {
    auto it = legacy.find(base);
    if (it != legacy.end() && it->second == bytes)
        legacy.erase(it);
}

extern "C" void cmdp_hint(const void *address, size_t size) noexcept {
    for (const auto &entry : legacy) {
        if (cmdp_cacheline_contained(entry.first, entry.second, address, size)) {
            record(depth == 1 && !invalid_phase, address, size);
            return;
        }
    }
    record(false, address, size);
}

extern "C" void cmdp_region_candidate(
    const void *,
    size_t,
    const char *) noexcept {
    if (tracing_enabled()) {
        std::fprintf(stderr, "CMDP runtime: unconsumed region candidate marker\n");
    }
}

extern "C" void cmdp_region_candidate_end(
    const void *,
    size_t,
    const char *) noexcept {
    if (tracing_enabled()) {
        std::fprintf(stderr, "CMDP runtime: unconsumed region end marker\n");
    }
}

extern "C" void cmdp_hint_candidate(
    const void *,
    size_t,
    const void *,
    size_t,
    const char *) noexcept {
    if (tracing_enabled()) {
        std::fprintf(stderr, "CMDP runtime: unconsumed hint candidate marker\n");
    }
}
