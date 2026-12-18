// Proof-friendly specializations of the Figure 13 and 14 read-only loops. The AE
// loader owns the buffers. Scratch and output arrays must be distinct.
#include "kernels.hpp"
#include "cmdp_device.h"
#include <algorithm>
#include <immintrin.h>
#include <type_traits>
namespace kernels {
// Only the push specializations contain phase and registration markers.
struct NoRegion { NoRegion(const void *, size_t, const char *) {} };
struct NoPhase {};
template<bool Push>
using Region = std::conditional_t<Push, cmdp_region_scope, NoRegion>;
template<bool Push>
using Phase = std::conditional_t<Push, cmdp_phase_scope, NoPhase>;

static inline __attribute__((always_inline))
void pair_hint(const float (*table)[64], size_t bytes, const int *offsets,
               const int *features, int q, int limit) {
    uint32_t ids[16]{};
    for (int half = 0; half < 2 && q + half < limit; ++half) {
        int start = offsets[q + half], n = offsets[q + half + 1] - start;
        int step = std::max(1, n / 8);
        for (int i = 0; i < std::min(8, n); ++i)
            ids[8 * half + i] = unsigned(features[start + i * step]);
    }
    cmdp_fid16_candidate(table, bytes, ids, sizeof(*table), table_id);
}

template<bool Push>
void reduce(const float (*__restrict table)[64], size_t bytes,
                       const int *offsets, const int *features, int first,
                       int limit, float (*__restrict answers)[64]) noexcept {
    Region<Push> region(table, bytes, table_id);
    Phase<Push> phase;
    // q4id2x8 primes two pairs and then looks ahead four and five queries.
    if constexpr (Push) {
        for (int q = first; q < first + std::min(4, limit - first); q += 2)
            pair_hint(table, bytes, offsets, features, q, limit);
    }
    for (int q = first; q < limit; ++q) {
        if (Push && (q - first) % 2 == 0 && limit - q > 4)
            pair_hint(table, bytes, offsets, features, q + 4, limit);
        for (int f = offsets[q]; f < offsets[q + 1]; ++f) {
            const float *row = table[features[f]];
            for (int i = 0; i < 64; ++i)
                answers[q][i] += row[i];
        }
    }
}

namespace {
// Match the GCC reference's AVX-512 FMA and ordered horizontal reduction.
template<unsigned D>
inline __attribute__((always_inline)) float distance(const float *query, const char *vector) {
    __m512 sum = _mm512_setzero_ps();
    for (int i = 0; i < D; i += 16) {
        __m512 d = _mm512_sub_ps(_mm512_loadu_ps(query + i),
                                 _mm512_loadu_ps(vector + i * 4));
        sum = _mm512_fmadd_ps(d, d, sum);
    }
    float lanes[16];
    _mm512_storeu_ps(lanes, sum);
    float total = lanes[0];
    for (int i = 1; i < 16; ++i) total += lanes[i];
    return total;
}

struct ByScore {
    bool operator()(Hit a, Hit b) const { return a.score < b.score; }
};
struct Heap {
    Hit *p;
    unsigned used = 0;
    __attribute__((always_inline)) void push(float score, unsigned id) {
        p[used++] = {score, id};
        std::push_heap(p, p + used, ByScore{});
    }
    __attribute__((always_inline)) void pop() {
        std::pop_heap(p, p + used, ByScore{});
        --used;
    }
};
inline unsigned degree(const unsigned *list) {
    return list[0] & 0xffff;
}
}

// The same deletion-free path as the scalar proof example, specialized
// for the AE's 128- and 256-float vectors, ef=10 and top five ordered answers.
template<unsigned D, Mode M>
bool search(const char *__restrict base, size_t bytes,
    const Index *__restrict ix, const float *queries, int count,
    unsigned *__restrict visited, Hit *__restrict scratch,
    Answer *__restrict answers, Stats *__restrict stats) noexcept {
    constexpr bool Push = M == Mode::push;
    Region<Push> region(base, bytes, graph_id);
    Phase<Push> phase;
    const auto vector_at = [&](unsigned id) { return base + id * ix->stride + ix->offset; };
    for (int q = 0; q < count; ++q) {
        const float *query = queries + size_t(q) * D;
        unsigned entry = ix->entry;
        float best = distance<D>(query, vector_at(entry));
        for (int l = ix->max_level; l; --l) {
            bool again;
            do {
                again = false;
                auto list = reinterpret_cast<const unsigned *>(ix->upper[entry] + (l-1)*ix->links);
                for (unsigned j = 1; j <= degree(list); ++j) {
                    unsigned id = list[j];
                    if (id >= ix->count) return false;
                    float d = distance<D>(query, vector_at(id));
                    if (d < best) { best = d; entry = id; again = true; }
                }
            } while (again);
        }
        Hit top[11];
        Heap nearest{top}, next{scratch};
        nearest.push(best, entry);
        next.push(-best, entry);
        const unsigned tag = unsigned(q) + 1;
        visited[entry] = tag;
        while (next.used && -scratch[0].score <= top[0].score) {
            unsigned current = scratch[0].id;
            next.pop();
            auto list = reinterpret_cast<const unsigned *>(base + ix->stride * current);
            unsigned n = degree(list);
            if (n > 128 || (n + 1) * 4 > ix->offset) return false;
            if constexpr (Push) {
                ++stats->lengths[n];
                unsigned end = ix->cap ? std::min(n, ix->first + ix->cap * 8 - 1) : n;
                for (unsigned first = ix->first; first + 7 <= end; first += 8) {
                    uintptr_t va[8];
                    for (unsigned i = 0; i < 8; ++i) {
                        unsigned id = list[first + i]; // raw slot 0 includes the header
                        va[i] = id < ix->count ? uintptr_t(vector_at(id)) : 0;
                    }
                    cmdp_va8_candidate(base, bytes, va, D/16 + 1, graph_id);
                    ++stats->packets;
                }
            }
            // T0 lookahead mirrors the original SWPF case. Stop at the
            // last valid neighbor and keep speculative addresses in bounds.
            const auto prefetch = [&](unsigned id) {
                if (id >= ix->count) return;
                __builtin_prefetch(visited + id, 0, 3);
                __builtin_prefetch(vector_at(id), 0, 3);
            };
            if constexpr (M == Mode::swpf) {
                if (n) {
                    prefetch(list[1]);
                    if (list[1] + size_t(64) < ix->count)
                        __builtin_prefetch(visited + list[1] + 64, 0, 3);
                    if (n >= 2) __builtin_prefetch(list + 2, 0, 3);
                }
            }
            for (unsigned i = 1; i <= n; ++i) {
                unsigned id = list[i];
                if (id >= ix->count) return false;
                if constexpr (M == Mode::swpf)
                    if (i < n) prefetch(list[i+1]);
                if (visited[id] == tag) continue;
                visited[id] = tag;
                float d = distance<D>(query, vector_at(id));
                if (nearest.used < 10 || d < top[0].score) {
                    next.push(-d, id);
                    if constexpr (M == Mode::swpf)
                        __builtin_prefetch(base + scratch[0].id * ix->stride, 0, 3);
                    nearest.push(d, id);
                    if (nearest.used > 10) nearest.pop();
                }
            }
        }
        if (nearest.used < 5) return false;
        while (nearest.used > 5) nearest.pop();
        // Match the final std::priority_queue<pair<score,label>> tie break.
        for (int i = 0; i < 5; ++i) {
            auto hit = top[0];
            nearest.pop();
            uint64_t label;
            uint32_t bits;
            __builtin_memcpy(&label, vector_at(hit.id) + D * sizeof(float), 8);
            __builtin_memcpy(&bits, &hit.score, 4);
            auto out = answers + 5 * q;
            int j = i;
            while (j && out[j-1].bits == bits && out[j-1].label < label) {
                out[j] = out[j-1];
                --j;
            }
            out[j] = {label, bits};
        }
    }
    return true;
}

// Pin the six graph specializations and two reductions in the same object.
using Search = decltype(search<128,Mode::plain>);
using Reduction = decltype(reduce<false>);
template Search search<128,Mode::plain>;
template Search search<128,Mode::swpf>;
template Search search<128,Mode::push>;
template Search search<256,Mode::plain>;
template Search search<256,Mode::swpf>;
template Search search<256,Mode::push>;
template Reduction reduce<false>;
template Reduction reduce<true>;
} // namespace kernels
