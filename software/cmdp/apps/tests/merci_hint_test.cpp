// Run the real MERCI reducer with a recording doorbell, without an FPGA.
#include "util.hpp"
#include "evaluator.h"
#include <array>
#include <stdexcept>

using Packet = std::array<uint64_t, 8>;
static std::vector<Packet> packets;
static std::vector<int> completed;
static const Baseline *active;
alignas(64) static uint64_t door[512];
alignas(4096) static char memory[65536];

static void check(bool ok) {
    if (!ok) throw std::runtime_error("MERCI packet or result mismatch");
}

static void record_packet(uint64_t *message, uint64_t *dest) {
    check(dest == door && !(uintptr_t(message) & 63));
    int q = 0;
    while (q < active->qres_count && active->qres[q][0] != 0) ++q;
    completed.push_back(q);
    Packet p;
    std::memcpy(p.data(), message, sizeof(p));
    packets.push_back(p);
}

void ntst_addr(uint64_t *message, uint64_t *dest) {
    check(Evaluator::FENCE_EACH);
    record_packet(message, dest);
}

void ntst_addr_unfenced(uint64_t *message, uint64_t *dest) {
    check(!Evaluator::FENCE_EACH);
    record_packet(message, dest);
}

template<class F> static void expect_rejection(F f) {
    try { f(); } catch (const std::exception &) { return; }
    throw std::runtime_error("invalid MERCI input accepted");
}

static void exercise(const std::string &input, int expected_queries, uint64_t expected_lanes,
                     int expected_long, MerciPolicy policy) {
    MerciArena arena{memory, sizeof(memory)};
    std::istringstream stream(input);
    QueryData qd(stream, arena, 73);
    check(qd.num_queries == expected_queries && qd.hints_per_pass == expected_lanes);
    check(qd.long_queries == uint64_t(expected_long));
    qd.partition(1);
    Baseline ep(1, arena, true, door);
    ep.policy = policy;
    active = &ep;
    ep.build_embedding_table(73);
    ep.init(qd.num_queries);
    ep.setqbase(qd);
    check(ep.emb_table_entries == 74 && ep.embedding_table + 74 <= ep.qres);
    check(ep.thread_hint_va(31) + 8 <= door + 512);
    packets.clear();
    completed.clear();
    ep.reduce(qd, 0);
    const size_t expected_packets = policy.paired_ids ? (expected_queries + 1) / 2 :
        expected_queries + (policy.adaptive ? expected_long : 0);
    check(packets.size() == expected_packets);
    size_t packet = 0;
    std::vector<uint32_t> answers;
    merci_check_rows(ep.qres, qd.num_queries, answers);
    for (int q = 0; q < qd.num_queries; ++q) {
        const int n = qd.query_len(q);
        const int *ids = qd.query_features(q);
        const int stride = std::max(1,n/8);
        if (policy.paired_ids) {
            check(completed.at(q/2) == std::max(0, 2*(q/2) - 4));
            for (int lane = 0; lane < 8; ++lane) {
                int index = 8 * (q%2) + lane;
                auto word = packets.at(q/2)[index/2];
                uint32_t observed = uint32_t(word >> (32 * (index%2)));
                check(observed == (lane < n ? uint32_t(ids[lane*stride]) : 0));
            }
            if (q+1 == qd.num_queries && q%2 == 0)
                for (int i = 4; i < 8; ++i) check(packets.back()[i] == 0);
        }
        const int count = policy.paired_ids ? 0 : (policy.adaptive && n >= 64 ? 2 : 1);
        for (int p = 0; p < count; ++p, ++packet) {
            check(completed.at(packet) == std::max(0, q - policy.lead));
            for (int lane = 0; lane < 8; ++lane) {
                auto word = packets.at(packet)[lane];
                if (lane >= n) {
                    check(word == 0);
                    continue;
                }
                int pos = (2 * lane + p) * stride / 2;
                check(pos < n);
                auto va = reinterpret_cast<uintptr_t>(ep.embedding_table[ids[pos]]);
                check((word >> 16) == va && (va & 63) == 0 && (word & 65535) == 4);
            }
        }
        float expected = 0;
        for (int i = 0; i < n; ++i) expected += .01f * ids[i];
        check(std::abs(ep.qres[q][0] - expected) < .0001f);
    }
    ep.do_push = false;
    ep.init(qd.num_queries);
    ep.reduce(qd, 0);
    check(packets.size() == expected_packets);
    merci_check_rows(ep.qres, qd.num_queries, answers);
    ep.qres[0][63] += 1;
    expect_rejection([&]{merci_check_rows(ep.qres, qd.num_queries, answers);});
    active = nullptr;
}

int main() {
    check(MerciPolicy::parse(nullptr).lead == 4 && !MerciPolicy::parse(nullptr).adaptive);
    expect_rejection([]{MerciPolicy::parse("q0x8");});
    std::string input = "1";
    for (int i = 1; i <= 73; ++i) input += " " + std::to_string(i);
    std::string edges;
    for (int n : {63,64,65,73}) {
        edges += "2";
        for (int i = 1; i <= n; ++i) edges += " " + std::to_string(i);
        edges += "\n";
    }
    for (const char *id : {"q4x8","q4x16","q3x8","q2x8","q3x16","q4id2x8"}) {
        const auto policy = MerciPolicy::parse(id);
        check(policy.lead == id[1]-'0' && policy.adaptive == (id[3]=='1'));
        check(policy.paired_ids == (std::string(id) == "q4id2x8"));
        exercise("1 73\n", 1, 1, 0, policy);
        exercise(input+"\n", 1, 8, 1, policy);
        exercise(input+"\n2 73 1 73\n1 1 2 3 4 5 6 7 8\n1 1 1 1 1 1 1 1 1 1\n1 71\n", 6, 31, 1, policy);
        exercise(edges, 8, 64, 6, policy);
        exercise(edges+"1 4 4 1 73 6\n", 9, 69, 6, policy);
    }
    MerciArena arena{memory, sizeof(memory)};
    for (const char *text : {"", "1 0", "1 74", "1 -2", "1 3 x", "0 1", "2147483647 1 2"}) {
        expect_rejection([&]{std::istringstream f(text); QueryData q(f, arena, 73);});
    }
    expect_rejection([&]{Baseline bad(33, arena, true, door);});
    expect_rejection([&]{MerciArena tiny{memory, 512}; Baseline bad(1,tiny,false,nullptr); bad.build_embedding_table(73);});
}
