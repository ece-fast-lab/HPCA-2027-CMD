#include "cmdp_device.h"
#include <cassert>
#include <array>
#include <cstring>
#include <cstdio>
#include <thread>

extern "C" {
unsigned scalar(const uint8_t *, size_t, uintptr_t, size_t) noexcept;
unsigned packet(const uint8_t *, size_t, const uintptr_t *, size_t) noexcept;
unsigned paired(const uint8_t *, size_t, const uint32_t *, size_t) noexcept;
unsigned unproven(uint8_t *, size_t, const uintptr_t *) noexcept;
unsigned writes(uint8_t *, size_t, const uint32_t *) noexcept;
unsigned outside(const uint8_t *, size_t, const uintptr_t *) noexcept;
unsigned mixed(const uint8_t *, size_t, const uintptr_t *, const uint32_t *) noexcept;
bool unknown_effect(uint8_t *base) noexcept { return *base != 0; }
}

using Words = std::array<uint64_t, 8>;
alignas(4096) static uint64_t door[512]{};
alignas(4096) static uint8_t arena[8192]{};
static thread_local Words actual;
static thread_local unsigned calls;
static thread_local void *address;
static thread_local bool ordered;
extern "C" void capture_packet(void *slot, const void *msg, bool fence) {
    std::memcpy(actual.data(), msg, 64);
    address = slot;
    ordered = fence;
    ++calls;
}

static cmdp::Binding binding(const char *id, unsigned w = 0) {
    return {arena, sizeof arena, arena, 1024, id, cmdp::va, door, w};
}

static void test_va(unsigned w) {
    uintptr_t a = uintptr_t(arena);
    uintptr_t va[] = {a, a+63, a+960, a+1023, a-1, a+1024, 0, UINTPTR_MAX};
    assert(cmdp::bind_worker(binding("packet", w)));
    calls = 0;
    assert(packet(arena, 1024, va, 1) == *arena);
    assert(cmdp::unbind_worker());
    uint64_t first = (a << 16) | 1, last = ((a+960) << 16) | 1;
    assert(calls == 1 && ordered && address == door + 16*w);
    assert((actual == Words{first, first, last, last, 0, 0, 0, 0}));
}

int main() {
    arena[0] = 12;
    auto a = uintptr_t(arena);
    uintptr_t va[8]{a+64};
    uint32_t ids[16]{1, 3, 0, 4, UINT32_MAX, 2};
    // Submission rejected at runtime or by proof cannot suppress computation.
    assert(scalar(arena, 1024, a, 64) == 12 && !calls);
    assert(!cmdp::unbind_worker());
    for (int i = 0; i < 5; ++i) {
        auto b = binding("packet");
        if (!i) b.id = "other";
        if (i == 1) b.bytes = 512;
        if (i == 2) b.base = arena+64;
        if (i == 3) b.format = cmdp::fid1;
        assert(cmdp::bind_worker(b));
        if (i == 4) assert(!cmdp::bind_worker(b));
        assert(packet(arena, 1024, va, 1) == 12 && !calls && !cmdp::unbind_worker());
    }
    for (int i = 0; i < 8; ++i) {
        auto b = binding("packet");
        if (!i) ++b.page;
        if (i == 1) b.page = reinterpret_cast<uint64_t *>(arena);
        if (i == 2) b.worker = 32;
        if (i == 3) b.bytes = sizeof(arena)+1;
        if (i == 4) b.capacity = SIZE_MAX;
        if (i == 5) b.base = reinterpret_cast<void *>(1ULL << 48);
        if (i == 6) { b.format = cmdp::fid1; b.base = arena+1; }
        if (i == 7) { b.format = cmdp::fid1; b.bytes = 511; }
        assert(!cmdp::bind_worker(b) && !cmdp::unbind_worker());
    }
    assert(unproven(arena, 1024, va) == 13);
    assert(outside(arena, 1024, va) == 12);
    assert(mixed(arena, 1024, va, ids) == 12);
    assert(writes(arena, 1024, ids) == 13 && !calls);
    test_va(31);
    std::thread t(test_va, 1);
    test_va(2);
    t.join();
    for (size_t lines : {0ul, 17ul, 65536ul, SIZE_MAX}) {
        calls = 0;
        assert(cmdp::bind_worker(binding("packet")));
        assert(packet(arena, 1024, va, lines) == 13);
        assert(cmdp::unbind_worker() && !calls);
    }
    auto b = binding("paired", 2);
    b.format = cmdp::fid1;
    assert(cmdp::bind_worker(b));
    assert(paired(arena, 1024, ids, 256) == 13 && cmdp::unbind_worker());
    assert(calls == 1 && !ordered && address == door+32);
    assert((actual == Words{1 | (3ULL<<32), 0, 2ULL<<32}));
    calls = 0;
    assert(cmdp::bind_worker(b));
    assert(paired(arena, 1024, ids, 128) == 13 && cmdp::unbind_worker() && !calls);
    std::memset(ids, 0, sizeof ids);
    assert(cmdp::bind_worker(b));
    assert(paired(arena, 1024, ids, 256) == 13 && cmdp::unbind_worker() && !calls);

    // Independent arithmetic oracle including crossing/partial cachelines.
    unsigned tested = 0;
    for (unsigned off = 0; off < 64; ++off)
        for (auto bytes : {1u, 63u, 64u, 65u, 127u, 128u, 193u, 1024u})
            for (int delta = -2; delta < int(bytes) + 2; ++delta)
                for (auto size : {0ul, 1ul, 64ul, 65ul, 192ul, SIZE_MAX}) {
                    auto p = binding("scalar");
                    p.base = arena+off;
                    p.bytes = bytes;
                    auto target = a+off+delta;
                    calls = 0;
                    assert(cmdp::bind_worker(p));
                    assert(scalar(arena+off, bytes, target, size) == arena[off]);
                    assert(cmdp::unbind_worker());
                    auto start = target & ~63ULL;
                    auto end = (static_cast<__uint128_t>(target) + size + 63) & ~__uint128_t(63);
                    bool valid = size && start >= a+off && end <= a+off+bytes;
                    assert(calls == unsigned(valid));
                    if (calls) assert(ordered && actual == Words{(start<<16) | uint64_t((end-start)/64)});
                    ++tested;
                }
    std::printf("PASS %u scalar boundaries, VA8, FID16, TLS, invalid bindings and suppressed hints\n", tested);
}
