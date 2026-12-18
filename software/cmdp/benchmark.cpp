// One-worker versions of fpga_test TEST_12 and TEST_13 (host 9f81ba2).
#include "cmdp_hw.hpp"
#include <atomic>
#include <array>
#include <chrono>
#include <cstdio>
#include <memory>
#include <numeric>
#include <sched.h>
#include <thread>
#include <time.h>

namespace {
constexpr int samples = 5;
constexpr size_t unroll = 200;
constexpr size_t words = chunk_bytes / sizeof(u64);

u64 monotonic_ns() {
    timespec t{};
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000000000ULL + t.tv_nsec;
}

struct Control {
    alignas(64) std::atomic<bool> started{false}, stop{false};
    alignas(64) std::atomic<u64> operations{0};
    u64 final_value = 0;
    int cpu = -1;
};

void build_ring(u64 *data, size_t bytes) {
    for (size_t i = 0; i < bytes; i += 64)
        data[i / 8] = reinterpret_cast<u64>(data) + ((i + 64) & (bytes - 1));
}

inline u64 step(u64 address) {
    u64 next;
    asm volatile("mov (%1),%0" : "=r"(next) : "r"(address) : "memory");
    return next;
}

template<bool push>
void chase_loop(Control &run, u64 *data, size_t size, u64 *hint) {
    u64 base = reinterpret_cast<u64>(data), p = base;
    size_t offset = 0;
    constexpr size_t batch = push ? chase_batch : 1;
    while (!run.stop.load(std::memory_order_relaxed)) {
        for (size_t n = 0; n < unroll; ++n) {
            if constexpr (push) {
                send_packet(hint, chase_packet(base, offset, size));
                offset = (offset + batch * 64) & (size - 1);
            }
            for (size_t k = 0; k < batch; ++k)
                p = step(p);
        }
        run.operations.fetch_add(unroll * batch, std::memory_order_relaxed);
    }
    run.final_value = p;
}

template<bool push>
void stream_loop(Control &run, const u64 *data, size_t size, u64 *hint) {
    u64 sum = 0;
    size_t index = 0;
    while (!run.stop.load(std::memory_order_relaxed)) {
        if constexpr (push)
            send_packet(hint, stream_packet(reinterpret_cast<u64>(data), index * 8, size));
        for (size_t j = 0; j < words; ++j)
            sum += data[index + j];
        index = (index + words) & (size / 8 - 1);
        run.operations.fetch_add(words, std::memory_order_relaxed);
    }
    run.final_value = sum;
}

u64 checksum(u64 count, u64 length) {
    auto prefix = [](u64 n) { return n * (n + 1) / 2; };
    return count / length * prefix(length) + prefix(count % length);
}

void measure(bool chase, bool cmdp, unsigned node, size_t size, u64 pa) {
    Mapping map(node ? "/proc/buff_test" : "/proc/cmdp_local", node ? 8 * GiB : GiB);
    check(pa == map.pa(), "arena PA changed before mapping");
    u64 *data = map.data();
    const u64 base = reinterpret_cast<u64>(data);
    if (chase) build_ring(data, size);
    else std::iota(data, data + size / 8, u64{1});
    for (size_t i = 0; i < size; i += 64)
        _mm_clflush(data + i / 8);
    _mm_mfence();

    std::unique_ptr<Push> device;
    if (cmdp) device = std::make_unique<Push>(base, pa, chase);
    u64 *hint = cmdp ? device->doorbell() : nullptr;
    std::printf("{\"type\":\"mapping\",\"node\":%u,\"size\":%zu,\"va\":%lu,\"pa\":%lu,"
                "\"chase\":%d,\"cmdp\":%d,\"csr66\":%lu}\n",
                node, size, base, pa, chase, cmdp, cmdp ? device->offset() : 0);
    std::fflush(stdout);

    Control run;
    std::atomic<bool> ready{false};
    std::thread worker([&] {
        cpu_set_t cpus;
        CPU_ZERO(&cpus);
        CPU_SET(worker_cpu, &cpus);
        if (!sched_setaffinity(0, sizeof(cpus), &cpus))
            run.cpu = sched_getcpu();
        ready.store(true, std::memory_order_release);
        if (run.cpu != worker_cpu) return;
        while (!run.started.load(std::memory_order_acquire)) _mm_pause();
        if (chase) {
            if (cmdp) chase_loop<true>(run, data, size, hint);
            else chase_loop<false>(run, data, size, hint);
        } else {
            if (cmdp) stream_loop<true>(run, data, size, hint);
            else stream_loop<false>(run, data, size, hint);
        }
    });
    while (!ready.load(std::memory_order_acquire)) std::this_thread::yield();
    if (run.cpu != worker_cpu) {
        worker.join();
        throw std::runtime_error("worker affinity failed");
    }
    u64 total = 0;
    u64 start = monotonic_ns();
    run.started.store(true, std::memory_order_release);
    for (int sample = 0; sample <= samples; ++sample) {
        std::this_thread::sleep_for(std::chrono::milliseconds(500));
        u64 count = run.operations.exchange(0, std::memory_order_relaxed);
        u64 end = monotonic_ns();
        total += count;
        std::printf("{\"type\":\"sample\",\"index\":%d,\"begin_ns\":%lu,"
                    "\"end_ns\":%lu,\"operations\":%lu}\n", sample, start, end, count);
        start = end;
    }
    run.stop.store(true, std::memory_order_release);
    worker.join();
    device.reset();
    u64 tail = run.operations.load();
    total += tail;
    u64 expected = chase ? base + (total % (size / 64)) * 64 : checksum(total, size / 8);
    std::printf("{\"type\":\"check\",\"cpu\":%d,\"operations\":%lu,\"tail\":%lu,"
                "\"actual\":%lu,\"expected\":%lu,\"packets\":%lu}\n",
                run.cpu, total, tail, run.final_value, expected,
                cmdp ? total / (chase ? chase_batch : words) : 0);
    check(total && run.final_value == expected, "end pointer or sum differs from expected");
}

void self_test() {
    constexpr u64 base = 0x710000000000;
    for (size_t bytes = 16 * MiB; bytes <= 512 * MiB; bytes *= 2) {
        for (size_t at = 0; at < bytes; at += 512) {
            auto p = chase_packet(base, at, bytes);
            for (size_t slot = 0; slot < 8; ++slot) {
                u64 target = base + (at + 8192 + 512 + slot * 256) % bytes;
                check(p.words[slot] == (slot < 2 ? (target << 16) + 4 : 0), "chase packet");
            }
        }
    }
    for (size_t at = 0; at < GiB; at += chunk_bytes) {
        auto p = stream_packet(base, at, GiB);
        for (size_t j = 0; j < 8; ++j) {
            u64 target = base + (at + 65536 + j * 8192) % GiB;
            check((p.words[j] >> 16) == target && (p.words[j] & 65535) == 128, "stream packet");
        }
    }
    alignas(64) std::array<u64, 512> ring{};
    build_ring(ring.data(), sizeof(ring));
    u64 p = reinterpret_cast<u64>(ring.data());
    for (size_t i = 1; i <= 257; ++i) {
        p = step(p);
        check(p == reinterpret_cast<u64>(&ring[(i % 64) * 8]), "ring order");
    }
    check(checksum(14, 5) == 40, "partial stream");
    std::puts("PASS ring, ramp sum and packet boundaries for all Figure 12 sizes");
}
} // namespace

int main(int argc, char **argv) {
    try {
        if (argc == 2 && std::string(argv[1]) == "--self-test") { self_test(); return 0; }
        check(argc == 6, "invoke through exp-12a or exp-12b");
        std::string bench(argv[1]), mode(argv[4]);
        unsigned node = std::stoul(argv[2]);
        size_t mib = std::stoul(argv[3]);
        check(bench == "12a" || bench == "12b", "unknown benchmark");
        check(node <= 1 && (mode == "cpu" || (mode == "cmdp" && node == 1)), "bad placement");
        check(bench == "12a" ? (mib >= 16 && mib <= 512 && !(mib & (mib - 1))) : mib == 1024,
              "invalid buffer size");
        measure(bench == "12a", mode == "cmdp", node, mib * MiB, std::stoull(argv[5]));
    } catch (const std::exception &error) {
        std::fprintf(stderr, "CMD-P error: %s\n", error.what());
        return 1;
    }
}
