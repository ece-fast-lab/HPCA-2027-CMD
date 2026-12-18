#pragma once
#include <cstddef>
#include <cstdint>

// Plain data at the Clang (verified loop) / GCC (application loader) boundary.
namespace kernels {
constexpr char graph_id[] = "hnsw.data_level0_memory";
constexpr char table_id[] = "merci.embedding_table";
struct Index {
    const char *const *upper;
    size_t stride, links, offset, count;
    int max_level;
    unsigned entry, first, cap;
};
struct Hit { float score; unsigned id; };
struct Answer { uint64_t label, bits; };
struct alignas(64) Stats { uint64_t packets, lengths[129]; };
enum class Mode { plain, swpf, push };

template<unsigned D, Mode M>
bool search(const char *base, size_t bytes, const Index *index, const float *queries,
            int count, unsigned *visited, Hit *scratch, Answer *answers, Stats *stats) noexcept;
template<bool Push>
void reduce(const float (*table)[64], size_t bytes, const int *offsets, const int *features,
            int first, int limit, float (*answers)[64]) noexcept;
}
