#ifndef EVALUATOR_H
#define EVALUATOR_H

#include "merci_utils.h"
#include "util.hpp"
#include <map>

#define FEAT_STAT 0 // Set to 1 to enable feature count statistics (for analysis, not timing)

class Evaluator {
public:
#if defined(WPPP_MERCI_FENCE_EACH) && WPPP_MERCI_FENCE_EACH
    static constexpr bool FENCE_EACH = true;
#else
    static constexpr bool FENCE_EACH = false;
#endif
    static constexpr size_t HINT_PAGE_BYTES = 4096;
    static constexpr size_t HINT_WORDS_PER_SLOT = sizeof(ControlBlock) / sizeof(uint64_t);
    static constexpr size_t HINT_SLOTS_PER_PAGE = HINT_PAGE_BYTES / (2 * sizeof(ControlBlock));

    /*class members */
    float (*embedding_table)[EMBEDDING_DIM];  // points into va buffer
    float (*qres)[EMBEDDING_DIM];             // points into va buffer
    int    emb_table_entries;                  // how many rows in embedding_table
    int    qres_count;                         // how many rows in qres
    TInfo *thrinfo;
    CustomBarrier cstart;
    CustomBarrier cend;

    steady_clock::time_point start;
    steady_clock::time_point end;
    size_t core_count;

    MerciArena &arena;
    uint64_t *cl_hint_va;
    bool do_push;

    Evaluator(int cores, MerciArena &storage, bool push, uint64_t *doorbell, TInfo *local = nullptr)
        : embedding_table(nullptr), qres(nullptr), emb_table_entries(0), qres_count(0),
          core_count(cores), arena(storage), cl_hint_va(doorbell), do_push(push) {
        if (cores <= 0 || (push && (!doorbell || size_t(cores) > HINT_SLOTS_PER_PAGE)))
            throw invalid_argument("invalid MERCI thread count or hint page");
        // Keep the one-worker table offset for every Figure 14 group.
        // Extra thread metadata in the arena would move the table by 64 B
        // at 4T, changing the number of page splits in the hint stream.
        thrinfo = arena.allocate<TInfo>(local ? 1 : cores);
        if (local) thrinfo = local;
        memset(thrinfo, 0, cores * sizeof(TInfo));
    }

    void build_embedding_table(int num_features) {
        // MERCI's filter_by_occurrence.py starts at ID 1. Keep row zero
        // unused so the last ID cannot alias the first query result.
        if (num_features <= 0 || num_features == INT_MAX)
            throw invalid_argument("invalid MERCI feature count");
        emb_table_entries = num_features + 1;
        embedding_table = arena.allocate<float[EMBEDDING_DIM]>(emb_table_entries);
        for (int i = 0; i < emb_table_entries; ++i)
            for (int j = 0; j < EMBEDDING_DIM; ++j)
                embedding_table[i][j] = 0.01f * i;
    }

    void init(int qcount) {
        if (qres_count < qcount) {
            qres = arena.allocate<float[EMBEDDING_DIM]>(qcount);
            qres_count = qcount;
        }
        memset(qres, 0, qcount * sizeof(*qres));
    }

    void setqbase(QueryData &qd) {
        int accum = 0;
        for (int i = 0; i < qd.num_cores; i++) {
            thrinfo[i].qbase = accum;
            accum += (qd.core_query_start[i + 1] - qd.core_query_start[i]);
        }
    }

    inline uint64_t *thread_hint_va(int core_id) const {
        return cl_hint_va + (size_t)core_id * HINT_WORDS_PER_SLOT * 2;
    }

    inline void send_push(ControlBlock &msg, int core_id) {
        if constexpr (FENCE_EACH)
            ntst_addr(&msg.word[0].raw, thread_hint_va(core_id));
        else
            ntst_addr_unfenced(&msg.word[0].raw, thread_hint_va(core_id));
    }
};


/* ========================================================================
 * Baseline — simple embedding lookup + reduce.
 * ======================================================================== */
struct MerciPolicy {
    int lead = 4;
    bool adaptive = false;
    bool paired_ids = false;

    static MerciPolicy parse(const char *value) {
        if (!value || !strcmp(value, "q4x8")) return {};
        if (!strcmp(value, "q4id2x8")) return {4, false, true};
        if (!strcmp(value, "q4x16")) return {4, true};
        if (!strcmp(value, "q3x8")) return {3, false};
        if (!strcmp(value, "q2x8")) return {2, false};
        if (!strcmp(value, "q3x16")) return {3, true};
        throw invalid_argument("invalid WPPP_MERCI_POLICY");
    }
};

class Baseline : public Evaluator {
public:
    using Evaluator::Evaluator;
    MerciPolicy policy;
    static_assert(sizeof(float[EMBEDDING_DIM]) % 64 == 0);
    static constexpr int EMB_NUM_CL = sizeof(float[EMBEDDING_DIM]) / 64;

#if FEAT_STAT
    std::map<int, int> feat_count; // counting features per query for analysis
#endif

    // Keep the original eight positions. A second packet samples the gaps.
    template<bool Adaptive>
    inline void push_query_strided(QueryData &qd, int q, ControlBlock &msg, int core_id) {
        const int fs = qd.query_offsets[q];
        const int total = qd.query_offsets[q + 1] - fs;
        const int n = min(8, total);
        const int stride = max(1, total / 8);
        for (int i = 0; i < n; ++i) {
            const int fid = qd.query_data[fs + i * stride];
            // CSR 66 is applied once by the ATC. Each row is 64-byte aligned.
            const auto va = reinterpret_cast<uintptr_t>(embedding_table[fid]);
            msg.word[i].raw = wppp_hint_word(va, EMB_NUM_CL);
        }
        for (int i = n; i < 8; ++i)
            msg.word[i].raw = 0;
        send_push(msg, core_id);
        if constexpr (Adaptive) {
            if (total >= QueryData::SECOND_PACKET_MIN) {
                // For 73 features, add 4,13,22,31,40,49,58,67. With stride
                // >= 8 all eight are distinct from the first packet's positions.
                for (int i = 0; i < 8; ++i) {
                    const int fid = qd.query_data[fs + i * stride + stride / 2];
                    const auto va = reinterpret_cast<uintptr_t>(embedding_table[fid]);
                    msg.word[i].raw = wppp_hint_word(va, EMB_NUM_CL);
                }
                send_push(msg, core_id);
            }
        }
    }

    // FID1 consumes little-endian 32-bit IDs. A zero marks an empty lane.
    // Sample the same positions as q4x8, retaining independent query halves.
    inline void push_pair(QueryData &qd, int first, int end, ControlBlock &msg, int core_id) {
        uint32_t ids[16]{};
        static_assert(sizeof(ids) == sizeof(msg));
        for (int half = 0; half < 2 && first + half < end; ++half) {
            const int q = first + half;
            const int n = qd.query_len(q);
            const int *features = qd.query_features(q);
            const int stride = max(1, n / 8);
            for (int i = 0; i < min(8, n); ++i)
                ids[8 * half + i] = uint32_t(features[i * stride]);
        }
        std::memcpy(&msg, ids, sizeof(ids));
        send_push(msg, core_id);
    }

    void reduce(QueryData &qd, int core_id) {
        if (policy.paired_ids) reduce_impl<false, true>(qd, core_id);
        else if (policy.adaptive) reduce_impl<true>(qd, core_id);
        else reduce_impl<false>(qd, core_id);
        // The issuing worker orders its stores before completing the timed
        // pass. Device progress and final idle state are checked separately.
        if (do_push) asm volatile("sfence" ::: "memory");
    }

    template<bool Adaptive, bool Paired = false>
    void reduce_impl(QueryData &qd, const int core_id) {
        const int lead = policy.lead;
        int q_begin = qd.core_query_start[core_id];
        int q_end   = qd.core_query_start[core_id + 1];
        int myqbase = thrinfo[core_id].qbase;

        ControlBlock msg;

        if (do_push) {
            memset(&msg, 0, sizeof(ControlBlock));

            int init_end = q_begin + min(lead, q_end - q_begin);
            for (int q = q_begin; q < init_end; q += Paired ? 2 : 1) {
                if constexpr (Paired) push_pair(qd, q, q_end, msg, core_id);
                else push_query_strided<Adaptive>(qd, q, msg, core_id);
            }
        }

        for (int q = q_begin; q < q_end; q++) {
            if (do_push && q_end - q > lead) {
                if constexpr (Paired) {
                    // Pair relative to this worker's partition. Leads are 4 and 5.
                    if ((q - q_begin) % 2 == 0)
                        push_pair(qd, q + lead, q_end, msg, core_id);
                } else {
                    push_query_strided<Adaptive>(qd, q + lead, msg, core_id);
                }
            }

            /* Compute — no push code in this loop */
            int feat_start = qd.query_offsets[q];
            int feat_end   = qd.query_offsets[q + 1];

#if FEAT_STAT
            feat_count[feat_end - feat_start]++; // count features for analysis
#endif

            int local_idx  = q - q_begin;
            for (int f = feat_start; f < feat_end; f++) {
                int fid = qd.query_data[f];
                for (int l = 0; l < EMBEDDING_DIM; l++)
                    qres[local_idx + myqbase][l] += embedding_table[fid][l];
            }
        }
#if FEAT_STAT
        if (core_id == 0) {
            cout << "Feature count distribution for core 0:" << endl;
            for (const auto &p : feat_count) {
                cout << "  " << p.first << " features: " << p.second << " queries" << endl;
            }
        }
#endif
    }

    void process(QueryData &qd, const int core_id) {
        thrinfo[core_id].start_cpu = sched_getcpu();
        cstart.barrier_wait(core_count);
        if (core_id == 0) {
            start = steady_clock::now();
        }
        thrinfo[core_id].tstart = steady_clock::now();
        // Core
        reduce(qd, core_id);
        // Epilogue
        thrinfo[core_id].tend = steady_clock::now();
        cend.barrier_wait(core_count);
        if (core_id == 0) {
            end = steady_clock::now();
        }
        thrinfo[core_id].end_cpu = sched_getcpu();
    }
};

#endif // EVALUATOR_H
