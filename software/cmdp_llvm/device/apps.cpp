// Figures 13 and 14. Use run_cmdp_llvm.py to acquire host locks, set up
// the FPGA, verify inputs and check the global counters after each worker.
// The capture build has no access to device memory or PCI configuration.
#include "cmdp_device.h"
#include "kernels.hpp"
#include "cmdp_hw.hpp"
#include "util.hpp"
#include <array>
#include <cstring>
#include <fstream>
#include <iostream>
#include <memory>
#include <numaif.h>
#include <sys/mman.h>
#include <unistd.h>
#include "hnswlib/hnswlib.h"
#include "evaluator.h"
#include "team.hpp"

constexpr size_t capacity = 8 * GiB;
using namespace kernels;
#ifdef CMDP_CAPTURE
// A rolling fingerprint per worker preserves the order, padding, packet
// boundaries and fence policy. Normalize VAs for independent ASLR mappings.
alignas(4096) static uint64_t page[512];
static uintptr_t arena_va;
static thread_local int sender = -1;
struct alignas(64) Trace {
    uint64_t packets = 0, hash = 14695981039346656037ULL;
    void append(uint64_t v) {
        hash = (hash ^ v) * 1099511628211ULL;
    }
};
static Trace traces[4];
extern "C" void capture_packet(void *slot, const void *data, bool fenced) {
    check(sender >= 0 && sender < 4 && slot == page + 16*sender, "wrong doorbell");
    auto &trace = traces[sender];
    trace.append(fenced);
    ++trace.packets;
    uint64_t words[8];
    std::memcpy(words, data, sizeof words);
    for (auto word : words) {
        if (fenced && word) {
            check((word >> 16) >= arena_va && (word >> 16) < arena_va + capacity,
                  "VA outside the arena");
            word -= uint64_t(arena_va) << 16;
        }
        trace.append(word);
    }
}
void ntst_addr(uint64_t *data, uint64_t *slot) { capture_packet(slot, data, true); }
void ntst_addr_unfenced(uint64_t *data, uint64_t *slot) { capture_packet(slot, data, false); }
void clflush_block(uint32_t *, uint64_t) {}
#endif

struct Run {
#ifdef CMDP_CAPTURE
    void *data = mmap(nullptr, capacity, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    ~Run() { munmap(data, capacity); }
#else
    Mapping buffer{"/proc/buff_test", capacity};
    void *data = buffer.data();
    std::unique_ptr<Push> push;
#endif
    const uintptr_t va = uintptr_t(data);
    const uint64_t pa;
    const bool single, hwpf, swpf, hints;
    std::vector<int> cpus;
    uint64_t *door{};
    Run(int n, uint64_t expected, const std::string &mode, bool fig13)
        : pa(expected), single(fig13), hwpf(mode=="hwpf" || mode=="hw+sw"),
          swpf(mode=="swpf" || mode=="hw+sw"), hints(mode=="cmd-p") {
        check(hwpf || swpf || hints || mode=="none", "unsupported policy");
        check(n == 1 || n == 2 || n == 4, "unsupported team");
        for (int i = 0; i < n; ++i) cpus.push_back(single ? worker_cpu : i);
        check(va && !(va & 4095) && va <= (1ULL<<48) - capacity, "bad mapping");
#ifdef CMDP_CAPTURE
        check(expected == 0, "capture requires anonymous memory");
        arena_va = va;
#else
        check(pa && buffer.pa() == pa && sched_getcpu() == cpus.front(), "bad arena or CPU");
#endif
    }
    void start(uint64_t table = 0, uint64_t last = 0) {
#ifdef CMDP_CAPTURE
        if (hints) door = page;
#else
        if (hints) {
            push = std::make_unique<Push>(va, pa, false, 1024, table, last);
            door = push->doorbell();
        }
        std::cout << (single ? "APP13" : "APP14") << " va=" << va << " pa=" << pa << " csr66=" << (push ? push->offset() : 0)
                  << " cpu=" << sched_getcpu() << " hwpf=" << hwpf << " swpf=" << swpf << " cmdp=" << hints << std::endl;
#endif
    }
    void bind(int w, const void *base, size_t bytes, const char *id, cmdp::Format fmt) {
#ifdef CMDP_CAPTURE
        sender = w;
#endif
#ifndef CMDP_REFERENCE
        if (hints) check(cmdp::bind_worker({data, capacity, base, bytes, id, fmt, door, unsigned(w)}),
              "invalid device binding");
#endif
    }
    template<class F> void timed(const char *name, int count, F body) {
        if (!single) return scaling::timed(name, 0, count, cpus, body);
        const int cpu = sched_getcpu();
        check(cpu == worker_cpu, "Figure 13 requires CPU 16");
        const auto begin = scaling::time_ns();
        body(0, 0, count);
        const auto end = scaling::time_ns();
        std::cout << name << "_WINDOW repeat=0 begin_ns=" << begin << " end_ns=" << end
                  << " cpu_begin=" << cpu << " cpu_end=" << sched_getcpu() << std::endl;
    }
    void stop() {
#ifdef CMDP_CAPTURE
        for (size_t i = 0; i < cpus.size(); ++i)
            std::cout << "TRACE worker=" << i << " packets=" << traces[i].packets
                      << " hash=" << traces[i].hash << std::endl;
#else
        // All issuers have fenced and joined. Keep the immutable arena
        // mapped while admission closes and while checking settled counters.
        push.reset();
        Mapping bar("/sys/bus/pci/devices/0000:43:00.1/resource2", 4096, true);
        volatile uint64_t *csr = bar.data();
        std::array<uint64_t, 7> prev{};
        int settled = 0;
        for (int i = 0; i < 200; ++i) {
            usleep(10000);
            std::array<uint64_t, 7> sample{csr[63], csr[69], csr[70], csr[89],
                                           csr[92], csr[96], csr[97]};
            bool idle = !csr[60] && !csr[18] && csr[95] == idle_image &&
                        (csr[68] & 0x1ff07) == 5;
            settled = idle && prev == sample ? settled + 1 : 0;
            if (settled == 3) {
                std::cout << "QUIET snapshots=4" << std::endl;
                return;
            }
            prev = sample;
        }
        throw std::runtime_error("device idle timeout");
#endif
    }
};

static int node(void *p) {
    int n = -1;
    check(get_mempolicy(&n, nullptr, 0, p, MPOL_F_NODE | MPOL_F_ADDR) == 0,
          "cannot check NUMA placement");
    return n;
}
template<class T> void save(const char *path, const std::vector<T> &v) {
    std::ofstream out(path, std::ios::binary);
    out.write(reinterpret_cast<const char *>(v.data()), sizeof(T) * v.size());
    out.close();
    check(bool(out), "cannot write answers");
}

template<unsigned D>
static void hnsw(Run &r, const char *file, const char *result, int m) {
    constexpr size_t n = 1000000, nq = 100000;
    hnswlib::L2Space space(D);
    hnswlib::HierarchicalNSW<float> g(&space, file, false, 2*n, false, r.data, capacity);
    auto *base = static_cast<const char *>(r.data);
    check(g.cur_element_count == n && !g.getDeletedCount() && g.ef_ == 10 &&
          g.M_ == size_t(m) && g.data_level0_memory_ == base && g.vector_hint_lines() == D/16+1 &&
          g.offsetLevel0_ == 0 && g.offsetData_ == 8u*m+4 && g.label_offset_ == g.offsetData_+D*sizeof(float) &&
          g.size_data_per_element_ == g.label_offset_+8 && g.enterpoint_node_ < n,
          "unexpected HNSW layout");
    const size_t size = n * g.size_data_per_element_;
    check(size <= capacity && !(size & 63), "bad graph size");
    bool tuned = r.hints && r.cpus.size() == 4;
    const Index ix{g.linkLists_, g.size_data_per_element_, g.size_links_per_element_,
                   g.offsetData_, n, g.maxlevel_, g.enterpoint_node_,
                   tuned ? 16u : 0u, tuned ? 3u : 0u};
    std::vector<float> queries(nq * D);
    std::mt19937 rng(47);
    std::uniform_real_distribution<> dist;
    for (auto &x : queries) x = dist(rng);
    check(node(queries.data()) == 0 && node(&queries.back()) == 0 && node(g.linkLists_) == 0,
          "queries and upper links must use DRAM");
    std::vector<Answer> answers(nq * 5);
    std::array<Stats, 4> stats{};
#ifdef CMDP_REFERENCE
    std::array<hnswlib::WpppBurstStats, 4> original{};
    g.wppp_stats = &original;
    g.wppp_burst = {ix.first, ix.cap};
#else
    std::vector<std::vector<unsigned>> visited(r.cpus.size());
    std::vector<std::vector<Hit>> scratch(r.cpus.size());
    for (size_t i = 0; i < r.cpus.size(); ++i) {
        visited[i].resize(n);
        scratch[i].resize(n);
    }
#endif
    std::cout << "SELECTION first=" << ix.first << " cap=" << ix.cap
              << " evict=" << capacity << " stride=" << ix.stride << '\n'
              << "HNSW_RUN dimension=" << D << " m=" << m << " queries=" << nq
              << " k=5 ef=10 vector_lines=" << (D/16+1) << " query_node=0 links_node=0 lead=0" << std::endl;
    clflush_block(static_cast<uint32_t *>(r.data), capacity);
    r.start();
    r.timed("HNSW", nq, [&](int w, int first, int end) {
        r.bind(w, base, size, graph_id, cmdp::va);
#ifdef CMDP_REFERENCE
        for (int q = first; q < end; ++q) {
            auto top = g.searchKnnOpt(queries.data() + D*q, 5, r.swpf, r.hints, r.door, 0, nullptr, w);
            for (int i = 0; i < 5; ++i) {
                uint32_t bits;
                std::memcpy(&bits, &top.top().first, 4);
                answers[q*5+i] = {top.top().second, bits};
                top.pop();
            }
        }
        stats[w].packets = original[w].sent;
        std::copy_n(original[w].lengths.data(), 129, stats[w].lengths);
#else
        const auto search_fn = r.hints ? kernels::search<D,Mode::push> :
                               r.swpf ? kernels::search<D,Mode::swpf> : kernels::search<D,Mode::plain>;
        bool ok = search_fn(base, size, &ix, queries.data() + D*first, end-first,
                         visited[w].data(), scratch[w].data(), answers.data()+5*first, &stats[w]);
        check((!r.hints || cmdp::unbind_worker()) && ok, "HNSW worker failed");
#endif
    });
    r.stop();
    for (size_t w = 0; w < r.cpus.size(); ++w) {
        std::cout << "HINTS worker=" << w << " sent=" << stats[w].packets;
        for (int i = 0; i <= 128; ++i)
            if (stats[w].lengths[i]) std::cout << " d" << i << "=" << stats[w].lengths[i];
        std::cout << '\n';
    }
    save(result, answers);
}

static void merci(Run &r, const char *file, const char *result) {
    std::ifstream input(file);
    char marker;
    int features;
    check((input >> marker >> features) && marker == '#' && features > 0 && features < INT_MAX,
          "invalid MERCI header");
    MerciArena arena{static_cast<char *>(r.data), capacity};
    std::srand(1);
    QueryData qd(input, arena, features);
    qd.partition(r.cpus.size());
    std::vector<TInfo> local(r.cpus.size());
    Baseline model(r.cpus.size(), arena, false, nullptr, local.data());
    model.policy = MerciPolicy::parse(r.hints ? "q4id2x8" : "q4x8");
    model.build_embedding_table(features);
    model.init(qd.num_queries);
    model.setqbase(qd);
    auto table = model.embedding_table;
    size_t size = size_t(model.emb_table_entries) * sizeof(*table);
    std::cout << "MERCI_RUN features=" << features << " queries=" << qd.num_queries
              << " lookups=" << qd.total_data_len << " hints_per_pass=" << qd.hints_per_pass
              << " dimension=64 lines=4 lead=4 adaptive=0 paired_ids=" << int(r.hints) << " fence_each=0"
              << " table_va=" << uintptr_t(table) << " arena_bytes=" << arena.used << std::endl;
    r.start(uintptr_t(table), features);
    model.cl_hint_va = r.door;
    model.do_push = r.hints;
#ifndef CMDP_CAPTURE
    cacheFlush();
    clflush_block(reinterpret_cast<uint32_t *>(table), size);
#endif
    r.timed("MERCI", qd.num_queries, [&](int w, int first, int end) {
        check(first == qd.core_query_start[w] && end == qd.core_query_start[w+1],
              "partition mismatch");
        r.bind(w, table, size, table_id, cmdp::fid1);
#ifdef CMDP_REFERENCE
        model.reduce(qd, w);
#else
        const auto reduce_fn = r.hints ? kernels::reduce<true> : kernels::reduce<false>;
        reduce_fn(table, size, qd.query_offsets, qd.query_data, first, end, model.qres);
        if (r.hints) check(cmdp::unbind_worker(), "MERCI worker failed");
#endif
    });
    r.stop();
    std::vector<uint32_t> reference;
    merci_check_rows(model.qres, qd.num_queries, reference);
    save(result, reference);
}

int main(int argc, char **argv) try {
    check(argc >= 8, "use run_cmdp_llvm.py");
    const std::string panel(argv[1]), mode(argv[2]);
    const bool single = panel == "13a" || panel == "13b";
    const bool graph = panel == "13a" || panel == "14a";
    check(single || panel == "14a" || panel == "14b", "expected Figure 13 or 14");
    check(argc == (single ? (graph ? 8 : 10) : (graph ? 12 : 11)), "wrong argument count");
    const int n = single ? 1 : std::stoi(argv[8]);
    const int d = std::stoi(argv[6]), m = std::stoi(argv[7]);
    if (!single || !graph) {
        const int pos = single ? 8 : 9;
        check(std::stoi(argv[pos]) == 1, "expected one pass");
        check(std::string(argv[pos+1]) == (!graph && mode=="cmd-p" ? "fid1" : "va"),
              "unexpected packet format");
    }
    if (graph) {
        check((d==128 || d==256) && m>=16 && m<=64 && !(m%16), "wrong index");
        if (!single) {
            const char *policy = mode!="cmd-p" ? "off" : n==4 ? "n16-p3" : "full";
            check(d==128 && m>=32 && std::string(argv[11])==policy &&
                  (mode=="none" || mode=="cmd-p" || mode=="hw+sw"), "wrong 14a policy");
        }
    } else {
        check(!m && d==64 && (mode=="none" || mode=="hwpf" || mode=="cmd-p"), "wrong MERCI case");
    }
    Run run(n, std::stoull(argv[3]), mode, single);
#ifndef CMDP_REFERENCE
    std::cout << "LLVM_WORKER guarded=" << run.hints << " swpf=" << run.swpf << std::endl;
#endif
    if (!graph) merci(run, argv[4], argv[5]);
    else if (d==128) hnsw<128>(run, argv[4], argv[5], m);
    else hnsw<256>(run, argv[4], argv[5], m);
} catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
    return 1;
}
