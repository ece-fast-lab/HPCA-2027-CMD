// One measured application per process. The Python runner owns the hardware
// lock, sets the prefetch MSRs and checks the physical mapping and counters.
#include "cmdp_hw.hpp"
#include "util.hpp"
#include <array>
#include <cstring>
#include <fstream>
#include <iostream>
#include <memory>
#include <numaif.h>
#include "hnswlib/hnswlib.h"
#include "evaluator.h"
#include "team.hpp"

constexpr size_t capacity = 8 * GiB;

struct Run {
    Mapping buffer{"/proc/buff_test", capacity};
    const u64 va = reinterpret_cast<u64>(buffer.data());
    const bool hwpf, swpf, cmdp;
    std::unique_ptr<Push> push;

    const std::vector<int> cpus;
    const int samples;
    const bool paired;

    Run(const std::string &mode, u64 expected_pa, int threads, int passes, bool ids)
        : hwpf(mode == "hwpf" || mode == "hw+sw"),
          swpf(mode == "swpf" || mode == "hw+sw"), cmdp(mode == "cmd-p"),
          cpus(thread_cpus(threads)), samples(passes), paired(ids) {
        check(hwpf || swpf || cmdp || mode == "none", "Unknown prefetch case");
        check(!ids || cmdp, "ID mode requires CMD-P");
        check(buffer.pa() == expected_pa && !(va & 4095) && va <= (1ULL << 48) - capacity,
              "Unexpected CXL buffer");
        check(sched_getcpu() == (threads ? cpus.front() : worker_cpu), "Wrong launcher CPU");
    }

    static std::vector<int> thread_cpus(int count) {
        if (!count) return {};
        check(count == 1 || count == 2 || count == 4, "Invalid scaling group");
        std::vector<int> group;
        for (int i=0; i<count; ++i) group.push_back(i);
        return group;
    }

    uint64_t *start(u64 base = 0, u64 maximum = 0) {
        if (cmdp) push = std::make_unique<Push>(va, buffer.pa(), false, 1024,
                                                paired ? base : 0, paired ? maximum : 0);
        std::cout << (cpus.empty() ? "APP13" : "APP14") << " va=" << va << " pa=" << buffer.pa()
                  << " csr66=" << (push ? push->offset() : 0)
                  << " cpu=" << sched_getcpu() << " hwpf=" << hwpf
                  << " swpf=" << swpf << " cmdp=" << cmdp << std::endl;
        return push ? push->doorbell() : nullptr;
    }
};

static int page_node(void *addr) {
    int node = -1;
    check(get_mempolicy(&node, nullptr, 0, addr, MPOL_F_NODE | MPOL_F_ADDR) == 0,
          "Cannot read NUMA placement");
    return node;
}

static auto now_ns() {
    using namespace std::chrono;
    return duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
}

static void hnsw(Run &run, const char *file, const char *result, int d, int m,
                 const std::string &policy) {
    constexpr size_t n = 1000000, nq = 100000, k = 5;
    check((d == 128 || d == 256) && m >= 16 && m <= 64 && m % 16 == 0, "Invalid graph");
    hnswlib::L2Space space(d);
    hnswlib::HierarchicalNSW<float> graph(&space, file, false, 2*n, false, run.buffer.data(), capacity);
    check(graph.cur_element_count == n && graph.getDeletedCount() == 0 && graph.ef_ == 10 && graph.M_ == size_t(m) &&
          graph.data_level0_memory_ == reinterpret_cast<char *>(run.buffer.data()) &&
          graph.vector_hint_lines() == size_t(d / 16 + 1), "Unexpected HNSW index or layout");
    graph.set_wppp_lead(0);
    std::array<hnswlib::WpppBurstStats, 4> stats{};
    if (!policy.empty()) {
        if (policy == "n16-p3") graph.wppp_burst = {16, 3};
        graph.wppp_stats = &stats;
        std::cout << "SELECTION first=" << graph.wppp_burst.first << " cap=" << graph.wppp_burst.cap
                  << " evict=" << capacity << " stride=" << graph.size_data_per_element_ << std::endl;
    }
    std::vector<float> queries(nq*d);
    std::mt19937 rng(47);
    std::uniform_real_distribution<> distrib;
    for (auto &x : queries) x = distrib(rng);
    std::vector<std::priority_queue<std::pair<float, hnswlib::labeltype>>> answers(nq);
    check(page_node(queries.data()) == 0 && page_node(&queries.back()) == 0 &&
          page_node(graph.linkLists_) == 0, "Queries and upper links must use DRAM");
    std::cout << "HNSW_RUN dimension=" << d << " m=" << graph.M_ << " queries=" << nq
              << " k=" << k << " ef=" << graph.ef_ << " vector_lines=" << graph.vector_hint_lines()
              << " query_node=0 links_node=0 lead=0" << std::endl;
    clflush_block(reinterpret_cast<uint32_t *>(run.buffer.data()), capacity);
    auto *door = run.start();
    auto search = [&](int worker, int first, int limit) {
        for (int j=first; j<limit; ++j)
            answers[j] = graph.searchKnnOpt(queries.data()+j*d, k, run.swpf, run.cmdp,
                                            door, 0, nullptr, worker);
    };
    if (run.cpus.empty()) {
        const auto cpu = sched_getcpu();
        const auto begin = now_ns();
        search(0, 0, nq);
        const auto end = now_ns();
        std::cout << "HNSW_WINDOW repeat=0 begin_ns=" << begin << " end_ns=" << end
                  << " cpu_begin=" << cpu << " cpu_end=" << sched_getcpu() << std::endl;
    } else {
        scaling::timed("HNSW", 0, nq, run.cpus, search);
    }
    run.push.reset();

    if (graph.wppp_stats) {
        for (size_t w=0; w<run.cpus.size(); ++w) {
            std::cout << "HINTS worker=" << w << " sent=" << stats[w].sent;
            for (size_t i=0; i<stats[w].lengths.size(); ++i)
                if (stats[w].lengths[i]) std::cout << " d" << i << "=" << stats[w].lengths[i];
            std::cout << '\n';
        }
    }
    // Preserve fpga_test's ordered (label, float bits) reference format.
    std::ofstream out(result, std::ios::binary);
    for (auto &neighbors : answers) {
        check(neighbors.size() == k, "Incomplete nearest-neighbor result");
        while (!neighbors.empty()) {
            const auto &point = neighbors.top();
            uint32_t bits;
            std::memcpy(&bits, &point.first, sizeof(bits));
            check((bits & 0x7f800000U) != 0x7f800000U, "Nonfinite HNSW distance");
            const std::array<u64, 2> record{point.second, bits};
            out.write(reinterpret_cast<const char *>(record.data()), sizeof(record));
            neighbors.pop();
        }
    }
    out.close();
    check(bool(out), "Cannot write HNSW results");
}

static void merci(Run &run, const char *file, const char *result) {
    static_assert(!Baseline::FENCE_EACH && Baseline::EMB_NUM_CL == 4);
    check(!run.swpf, "No MERCI SWPF mode");
    std::ifstream input(file);
    char marker;
    int features;
    check((input >> marker >> features) && marker == '#' && features > 0 && features < INT_MAX,
          "Invalid MERCI input");
    MerciArena arena{reinterpret_cast<char *>(run.buffer.data()), capacity};
    std::srand(1);
    QueryData qd(input, arena, features);
    input.close();
    const int n = run.cpus.empty() ? 1 : int(run.cpus.size());
    qd.partition(n);
    std::vector<TInfo> local(run.cpus.size());
    Baseline baseline(n, arena, false, nullptr, run.cpus.empty() ? nullptr : local.data());
    baseline.policy = MerciPolicy::parse(run.paired ? "q4id2x8" : "q4x8");
    baseline.build_embedding_table(features);
    baseline.init(qd.num_queries);
    baseline.cl_hint_va = run.start(reinterpret_cast<u64>(baseline.embedding_table), features);
    baseline.do_push = run.cmdp;
    std::cout << "MERCI_RUN features=" << features << " queries=" << qd.num_queries
              << " lookups=" << qd.total_data_len << " hints_per_pass=" << qd.hints_per_pass
              << " dimension=" << EMBEDDING_DIM << " lines=" << Baseline::EMB_NUM_CL
              << " lead=" << baseline.policy.lead << " adaptive=" << baseline.policy.adaptive
              << " paired_ids=" << baseline.policy.paired_ids << " fence_each=" << Baseline::FENCE_EACH
              << " table_va=" << reinterpret_cast<u64>(baseline.embedding_table)
              << " arena_bytes=" << arena.used << std::endl;
    if (run.cpus.empty()) {
        std::vector<std::thread> workers(1);
        check(setenv("WPPP_MERCI_RESULTS", result, 1) == 0, "Cannot set MERCI output");
        eval<Baseline>(baseline, qd, 1, workers, run.samples, "Baseline");
        return;
    }
    baseline.setqbase(qd);
    std::vector<uint32_t> reference;
    for (int r=0; r<run.samples; ++r) {
        baseline.init(qd.num_queries);
        cacheFlush();
        clflush_block(reinterpret_cast<uint32_t*>(baseline.embedding_table),
                      u64(baseline.emb_table_entries) * sizeof(*baseline.embedding_table));
        scaling::timed("MERCI", r, qd.num_queries, run.cpus, [&](int worker, int first, int limit) {
            check(qd.core_query_start[worker] == first && qd.core_query_start[worker+1] == limit,
                  "Inconsistent MERCI partition");
            baseline.reduce(qd, worker);
        });
        merci_check_rows(baseline.qres, qd.num_queries, reference);
    }
    run.push.reset();
    std::ofstream out(result, std::ios::binary);
    out.write(reinterpret_cast<const char*>(reference.data()), reference.size() * sizeof(uint32_t));
    out.close();
    check(bool(out), "Cannot write MERCI results");
}

int main(int argc, char **argv) try {
    const std::string exp = argc > 1 ? argv[1] : "";
    const bool scaling = exp == "14" || exp == "14a" || exp == "14b";
    const bool single_merci = exp == "13b";
    check(argc == (exp == "14a" ? 12 : scaling ? 11 : single_merci ? 10 : 8),
          "Unexpected worker arguments");
    const int threads = scaling ? std::stoi(argv[8]) : 0;
    const int passes = scaling ? std::stoi(argv[9]) : single_merci ? std::stoi(argv[8]) : 1;
    const std::string format = scaling ? argv[10] : single_merci ? argv[9] : "va";
    const bool ids = format == "fid1";
    const bool graph = std::stoi(argv[7]) != 0;
    check((format == "va" || (ids && !graph)) && (passes == 1 || (!graph && passes == 10)),
          "Invalid sample count or hint format");
    check(!single_merci || (!graph && std::stoi(argv[6]) == EMBEDDING_DIM),
          "Figure 13b requires MERCI");
    check(exp != "13a" || graph, "Figure 13a requires HNSW");
    const std::string policy = exp == "14a" ? argv[11] : "";
    if (exp == "14a") {
        const bool push = std::string(argv[2]) == "cmd-p";
        const char *expected = !push ? "off" : threads == 4 ? "n16-p3" : "full";
        check(graph && std::stoi(argv[6]) == 128 && std::stoi(argv[7]) >= 32 && policy == expected,
              "Invalid Figure 14a graph or hint policy");
    }
    check(exp != "14b" || !graph, "Figure 14b requires MERCI");
    check(!scaling || threads > 0, "Invalid scaling group");
    Run run(argv[2], std::stoull(argv[3]), threads, passes, ids);
    if ((scaling && graph) || exp == "13a")
        hnsw(run, argv[4], argv[5], std::stoi(argv[6]), std::stoi(argv[7]), policy);
    else if (scaling || exp == "13b")
        merci(run, argv[4], argv[5]);
    else throw std::invalid_argument("Unknown experiment");
} catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
    return 1;
}
