// Run both real search kernels concurrently with an in-memory doorbell.
#include "team.hpp"
#include <array>
#include <cstring>
#include <numeric>
#include "hnswlib/hnswlib.h"
#include "evaluator.h"

using Msg = std::array<uint64_t, 8>;
static thread_local int sender = -1;
alignas(4096) static uint64_t door[512];
alignas(4096) static char storage[1<<20];
static std::vector<Msg> packets[4];

static void verify(bool value) {
    if (!value) throw std::runtime_error("Parallel query, result or packet mismatch");
}

void ntst_addr(uint64_t *src, uint64_t *dest) {
    verify(sender >= 0 && sender < 4 && dest == door + 16*sender);
    Msg packet;
    std::memcpy(packet.data(), src, sizeof packet);
    packets[sender].push_back(packet);
}
void ntst_addr_unfenced(uint64_t *src, uint64_t *dest) { ntst_addr(src, dest); }

static void merci(const std::vector<int> &cpus, int count, bool ids) {
    const int n = cpus.size();
    MerciArena arena{storage, sizeof storage};
    std::ostringstream rows;
    for (int q=0; q<count; ++q)
        rows << "1 " << q+1 << " 2 3\n";
    std::istringstream in(rows.str());
    std::srand(1);
    QueryData data(in, arena, count);
    data.partition(n);
    std::vector<TInfo> local(n);
    Baseline test(n, arena, true, door, local.data());
    test.policy = MerciPolicy::parse(ids ? "q4id2x8" : "q4x8");
    test.build_embedding_table(count);
    test.init(count);
    test.setqbase(data);
    scaling::timed("MERCI", 0, count, cpus, [&](int i, int first, int limit) {
        sender = i;
        packets[i].clear();
        verify(data.core_query_start[i] == first && data.core_query_start[i+1] == limit);
        test.reduce(data, i);
    });
    for (int i=0; i<n; ++i) {
        const int first = data.core_query_start[i], limit = data.core_query_start[i+1];
        verify(packets[i].size() == size_t(ids ? (limit-first+1)/2 : limit-first));
        for (int q=first; q<limit; ++q) {
            const int *features = data.query_features(q);
            float expected = .01f*features[0] + .01f*2 + .01f*3;
            for (auto lane : test.qres[q]) verify(std::abs(lane-expected) < .00001f);
            int offset = q-first;
            auto &packet = packets[i][ids ? offset/2 : offset];
            for (int j=0; j<8; ++j) {
                if (ids) {
                    const uint32_t id = packet[4*(offset%2)+j/2] >> (32*(j%2));
                    verify(id == uint32_t(j<3 ? features[j] : 0));
                } else {
                    uint64_t word = j<3 ? wppp_hint_word(
                        reinterpret_cast<uintptr_t>(test.embedding_table[features[j]]), 4) : 0;
                    verify(packet[j] == word);
                }
            }
        }
        if (ids && (limit-first)%2)
            for (int j=4; j<8; ++j) verify(!packets[i].back()[j]);
    }
}

static void hnsw(const std::vector<int> &cpus) {
    constexpr int d = 128, count = 67;
    hnswlib::L2Space space(d);
    hnswlib::HierarchicalNSW<float> graph(&space, 64, 32, 100, 47);
    std::array<float,d> query{};
    for (int i=0; i<64; ++i) {
        std::array<float,d> x;
        x.fill(float(i));
        graph.addPoint(x.data(), i);
    }
    graph.set_wppp_lead(0);
    // Give every query one known list so a tuned sender must issue exactly
    // three packets and a full sender must issue eight, on every worker.
    graph.maxlevel_ = 0;
    graph.enterpoint_node_ = 0;
    auto *links = graph.get_linklist0(0);
    graph.setListCount(links, 63);
    std::iota(links+1, links+64, 1);
    for (int i=1; i<64; ++i) graph.setListCount(graph.get_linklist0(i), 0);
    auto baseline = graph.searchKnnOpt(query.data(), 5, false, false, nullptr, 0);
    for (int mode : {0,1,2,3}) {
        if (mode == 3 && cpus.size() != 4) continue;
        std::array<hnswlib::WpppBurstStats,4> stats{};
        graph.wppp_stats = &stats;
        graph.wppp_burst = mode == 3 ? hnswlib::WpppBurst{16,3} : hnswlib::WpppBurst{};
        std::vector<int> done(count);
        scaling::timed("HNSW", 0, count, cpus, [&](int i, int first, int limit) {
            sender = i;
            packets[i].clear();
            for (int j=first; j<limit; ++j) {
                auto answer = graph.searchKnnOpt(query.data(), 5, mode==1, mode>=2, door, 0, nullptr, i);
                auto ref = baseline;
                while (!ref.empty()) {
                    verify(!answer.empty() && answer.top() == ref.top());
                    answer.pop();
                    ref.pop();
                }
                verify(answer.empty());
                done[j]++;
            }
            size_t expected = (limit-first)*(mode==3 ? 3 : mode==2 ? 8 : 0);
            verify(packets[i].size() == expected && stats[i].sent == expected);
            verify(stats[i].lengths[63] == size_t(mode >= 2 ? limit-first : 0));
            for (auto &packet : packets[i])
                for (auto word : packet) verify((word & 65535) == 9);
        });
        verify(std::all_of(done.begin(), done.end(), [](int x){return x==1;}));
    }
}

int main() {
    cpu_set_t allowed;
    verify(!sched_getaffinity(0, sizeof allowed, &allowed));
    std::vector<int> available;
    for (int i=0; i<CPU_SETSIZE; ++i)
        if (CPU_ISSET(i, &allowed)) available.push_back(i);
    verify(!available.empty());
    for (int n : {1,2,4}) {
        std::vector<int> cpus;
        for (int i=0; i<n; ++i) cpus.push_back(available[i%available.size()]);
        for (int count : {5, 11, 43, 52})
            for (bool ids : {false,true}) merci(cpus, count, ids);
        hnsw(cpus);
    }
    std::cout << "PASS 1T/2T/4T workers, HNSW and both MERCI formats\n";
}
