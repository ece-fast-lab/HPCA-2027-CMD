#pragma once
// SPR4 fixed-offset CMD-P host interface from fpga_test 9f81ba2.
#include <cstdint>
#include <cstddef>
#include <immintrin.h>
#include <stdexcept>
#include <string>

using u64 = std::uint64_t;
constexpr size_t MiB = 1UL << 20;
constexpr size_t GiB = 1UL << 30;
constexpr int worker_cpu = 16;
constexpr u64 idle_image = 0x5750010249000000ULL;
constexpr size_t chunk_bytes = 65536;
constexpr size_t chase_batch = 8;
constexpr size_t chase_ahead = 8192;

inline void check(bool ok, const char *message) {
    if (!ok) throw std::runtime_error(message);
}

class Mapping {
    void *addr;
    size_t bytes;
    u64 physical = 0;
public:
    Mapping(const char *path, size_t bytes, bool sync = false);
    ~Mapping();
    Mapping(const Mapping &) = delete;
    Mapping &operator=(const Mapping &) = delete;
    u64 pa() const { return physical; }
    u64 *data() const { return static_cast<u64 *>(addr); }
};

struct alignas(64) Packet {
    u64 words[8];
};
static_assert(sizeof(Packet) == 64);

inline u64 hint_word(u64 va, u64 lines) {
    // Region alignment and 48-bit range are checked once before the loop.
    return (va << 16) | lines;
}

inline Packet chase_packet(u64 base, size_t offset, size_t size) {
    // The original two hints start one batch plus 8 KiB ahead.
    const size_t target = (offset + chase_batch * 64 + chase_ahead) & (size - 1);
    return {{hint_word(base + target, 4), hint_word(base + target + 256, 4)}};
}

inline Packet stream_packet(u64 base, size_t offset, size_t size) {
    // All chunks start on a 64 KiB boundary. Wrap the final lookahead.
    const size_t target = (offset + chunk_bytes) & (size - 1);
    Packet packet{};
    for (unsigned i = 0; i < 8; ++i)
        packet.words[i] = hint_word(base + target + i * 8192, 128);
    return packet;
}

inline void send_packet(u64 *doorbell, const Packet &packet) {
    _mm512_stream_si512(reinterpret_cast<__m512i *>(doorbell), _mm512_load_si512(&packet));
    _mm_sfence();
}

class Push {
    Mapping bar{"/sys/bus/pci/devices/0000:43:00.1/resource2", 4096, true};
    Mapping hints{"/proc/hint_buf", 8192};
    volatile u64 *csr = bar.data();
public:
    Push(u64 va, u64 pa, bool chase, u64 ahead = chunk_bytes,
         u64 table_va = 0, u64 maximum_id = 0);
    ~Push();
    u64 *doorbell() const { return hints.data() + 512; }
    u64 offset() const { return csr[66]; }
};
