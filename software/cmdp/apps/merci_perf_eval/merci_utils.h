#ifndef MERCI_UTILS_H
#define MERCI_UTILS_H

#include "util.hpp"
#include <iostream>
#include <string>
#include <fstream>
#include <sstream>
#include <vector>
#include <chrono>
#include <random>
#include <algorithm>
#include <climits>
#include <sched.h>
#include <stdexcept>
#include <thread>
#include <bitset>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cstdint>
#include <cmath>
#include <cassert>
#include <atomic>
#include <malloc.h>
#include <sys/time.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/stat.h>

using namespace std;
using namespace std::chrono;

// TODO: support various embedding dimension, we only support embedding dimension 64 for now.
#define EMBEDDING_DIM 64    //dimension of each embedding vector
#define CACHE_FLUSH_PARAM 12
#define PARTITION_SIZE 128   //number of features in each partition

struct TInfo {
    steady_clock::time_point tstart; // 8B
    steady_clock::time_point tend; // 8B
    int qbase;
    int start_cpu, end_cpu;
};

uint64_t convertTime(steady_clock::time_point start, steady_clock::time_point end) {
    long long nanoseconds = chrono::duration_cast<std::chrono::nanoseconds>(end - start).count();
    return nanoseconds; 
}

class CustomBarrier {
public:
    std::atomic<int> bar = 0; // Counter of threads, faced barrier.
    std::atomic<int> passed = 0; // Number of barriers, passed by all threads.
public:

    void barrier_wait(int P)
    {
        int passed_old = passed.load(std::memory_order_relaxed);

        if(bar.fetch_add(1) == (P - 1))
        {
            // The last thread, faced barrier.
            bar = 0;
            // Synchronize and store in one operation.
            passed.store(passed_old + 1, std::memory_order_release);
        }
        else
        {
            // Not the last thread. Wait others.
            while(passed.load(std::memory_order_relaxed) == passed_old) {__builtin_ia32_pause();};
            // Need to synchronize cache with other threads, passed barrier.
            std::atomic_thread_fence(std::memory_order_acquire);
        }
    }
};

volatile float *v;
volatile double vval;
void __attribute__((optimize("O2"))) cacheFlush() {
    #if defined(MERCI_DEBUG) && MERCI_DEBUG
    const unsigned long bigger_than_cachesize = (unsigned long) 1 * 1024 * 1024;
    #else
    const unsigned long bigger_than_cachesize = (unsigned long) (CACHE_FLUSH_PARAM * 1024 * 1024);
    #endif
    float *p = (float *)malloc(bigger_than_cachesize * sizeof(float));
    assert(p != NULL);
    v = p;
    for(unsigned long i = 0; i < bigger_than_cachesize; i++) {
       p[i] = 1;
    }
    volatile float sink = 0;
    for(unsigned long i = 0; i < bigger_than_cachesize; i++) {
        sink += p[i];
    }
    vval = sink;
    free(p);
}


// Every array shares the same mapping and the same CSR 66 translation.
struct MerciArena {
    char *base;
    size_t size;
    size_t used = 0;

    template<class T>
    T *allocate(size_t count) {
        size_t off = (used + 63) & ~size_t(63);
        if (off < used || off > size || count > (size - off) / sizeof(T))
            throw length_error("MERCI arrays exceed the mapped buffer");
        used = off + count * sizeof(T);
        return reinterpret_cast<T *>(base + off);
    }
};

class QueryData {
public:
    static constexpr int SECOND_PACKET_MIN = 64;
    int *query_data;
    int *query_offsets;
    int num_queries;
    int total_data_len;
    int *core_query_start;
    int num_cores;
    uint64_t hints_per_pass = 0;
    uint64_t long_queries = 0;
    MerciArena &arena;

    // The filtered files contain a weight followed by one-based feature IDs.
    QueryData(istream &input, MerciArena &storage, int features) : arena(storage) {
        vector<int> data, offsets{0}, ids;
        string line;
        while (getline(input, line)) {
            istringstream fields(line);
            if ((fields >> ws).eof()) continue;
            int weight, id;
            if (!(fields >> weight) || weight <= 0)
                throw runtime_error("invalid MERCI query weight");
            ids.clear();
            while (!(fields >> ws).eof()) {
                if (!(fields >> id) || id < 1 || id > features)
                    throw runtime_error("MERCI feature outside [1,N]");
                ids.push_back(id);
            }
            if (ids.empty()) continue;
            if (size_t(weight) > INT_MAX - offsets.size() ||
                ids.size() > (INT_MAX - data.size()) / size_t(weight))
                throw length_error("MERCI query index exceeds 32 bits");
            const size_t next = data.size() + size_t(weight) * ids.size();
            if (next > arena.size / sizeof(int) ||
                offsets.size() + weight > arena.size / sizeof(int))
                throw length_error("MERCI queries exceed the mapped buffer");
            hints_per_pass += min<size_t>(8, ids.size()) * weight;
            if (ids.size() >= SECOND_PACKET_MIN) long_queries += weight;
            for (int i = 0; i < weight; ++i) {
                data.insert(data.end(), ids.begin(), ids.end());
                offsets.push_back(static_cast<int>(data.size()));
            }
        }
        if (input.bad() || data.empty()) throw runtime_error("empty or unreadable MERCI queries");
        num_queries = static_cast<int>(offsets.size() - 1);
        total_data_len = static_cast<int>(data.size());
        query_data = arena.allocate<int>(data.size());
        query_offsets = arena.allocate<int>(offsets.size());
        copy(data.begin(), data.end(), query_data);
        copy(offsets.begin(), offsets.end(), query_offsets);
        _shuffle();

        cout << "# of Queries                   : " << num_queries << endl;
        cout << "Sum of Transaction Length (SOT): " << total_data_len << endl;
        cout << "Average Transaction Length     : " << double(total_data_len) / num_queries << endl;
    }

    // partition query by # of threads
    void partition(size_t core_count_) {
        num_cores = (int)core_count_;

        core_query_start = arena.allocate<int>(num_cores + 1);
        int query_per_core = num_queries / num_cores;
        int last_queries   = num_queries % num_cores;

        for(int i = 0; i < num_cores; i++) {
            int base;
            if(i < last_queries) {
                base = i * (query_per_core + 1);
            }
            else {
                base = last_queries * (query_per_core + 1) + (i - last_queries) * query_per_core;
            }
            core_query_start[i] = base;
        }
        core_query_start[num_cores] = num_queries;
    }

    // Helper: get number of features in query q
    inline int query_len(int q) const {
        return query_offsets[q + 1] - query_offsets[q];
    }

    // Helper: get pointer to feature IDs for query q
    inline const int* query_features(int q) const {
        return &query_data[query_offsets[q]];
    }

private:
    void _shuffle() {
        if (num_queries <= 1) return;
        vector<int> order(num_queries);
        for (int i = 0; i < num_queries; i++) order[i] = i;

        // Fisher-Yates
        for (int i = num_queries - 1; i > 0; i--) {
            int j = rand() % (i + 1);
            int tmp = order[i]; order[i] = order[j]; order[j] = tmp;
        }

        int *new_data = arena.allocate<int>(total_data_len);
        int *new_offsets = arena.allocate<int>(num_queries + 1);

        int offset = 0;
        for (int i = 0; i < num_queries; i++) {
            int src = order[i];
            int len = query_offsets[src + 1] - query_offsets[src];
            new_offsets[i] = offset;
            memcpy(&new_data[offset], &query_data[query_offsets[src]], len * sizeof(int));
            offset += len;
        }
        new_offsets[num_queries] = offset;

        query_data   = new_data;
        query_offsets = new_offsets;
    }

    // Prevent copy (we own malloc'd memory)
    QueryData(const QueryData&) = delete;
    QueryData& operator=(const QueryData&) = delete;
};


// All 64 synthetic embedding components are identical. Verify every lane
// outside the timed region and store one lossless 32-bit value per query.
inline void merci_check_rows(const float (*rows)[EMBEDDING_DIM], int count,
                             vector<uint32_t> &reference) {
    bool first = reference.empty();
    if (first) reference.resize(count);
    if (reference.size() != size_t(count)) throw runtime_error("MERCI row count changed");
    for (int q = 0; q < count; ++q) {
        if (first) memcpy(&reference[q], &rows[q][0], sizeof(uint32_t));
        uint32_t bad = 0;
        for (int j = 0; j < EMBEDDING_DIM; ++j) {
            uint32_t bits;
            memcpy(&bits, &rows[q][j], sizeof(bits));
            bad |= bits ^ reference[q];
        }
        if (bad) throw runtime_error("MERCI output mismatch at query " + to_string(q));
    }
}

template <class T>
void eval(T &ep, QueryData &qd, const size_t core_count, vector<thread> &t, int repeat, string name) {
    const char *answers = getenv("WPPP_MERCI_RESULTS");
    vector<uint32_t> reference;
    double total_time_accum = 0;
    for(int k = 0; k <repeat; k++) {
        double time_accum = 0;
        ep.init(qd.num_queries);
        ep.setqbase(qd);
        cacheFlush();

        // force flush embedding table from cache
        clflush_block((uint32_t *)ep.embedding_table,
            (uint64_t)ep.emb_table_entries * sizeof(float[EMBEDDING_DIM]));

        if(core_count > 0) {
            for(size_t i=0; i<core_count; i++) {
                t[i] = thread(&T::process, &ep, std::ref(qd), (int)i);
                // A single worker inherits numactl's CPU mask. Do not move it to CPU 0.
                if (core_count == 1) continue;
                cpu_set_t cpuset;
                CPU_ZERO(&cpuset);
                CPU_SET(i, &cpuset);
                int rc = pthread_setaffinity_np(t[i].native_handle(),sizeof(cpu_set_t), &cpuset);
                (void)rc;
            }
            for(size_t i=0; i<core_count; i++)
                t[i].join();
        }
        else
            assert(false);
        time_accum += ((double)convertTime(ep.start, ep.end)) / 1000 / 1000;

        if (answers) merci_check_rows(ep.qres, qd.num_queries, reference);
        cout << "MERCI_WINDOW repeat=" << k
             << " begin_ns=" << duration_cast<nanoseconds>(ep.start.time_since_epoch()).count()
             << " end_ns=" << duration_cast<nanoseconds>(ep.end.time_since_epoch()).count()
             << " cpu_begin=" << ep.thrinfo[0].start_cpu
             << " cpu_end=" << ep.thrinfo[0].end_cpu << endl;
        cout << "REPEAT # " << k << " " << name << " Total time : " << time_accum << " ms" << endl;
        total_time_accum += time_accum;
    }
    if (answers) {
        ofstream out(answers, ios::binary);
        out.write(reinterpret_cast<const char *>(reference.data()), reference.size()*sizeof(uint32_t));
        out.close();
        if (!out) throw runtime_error("failed to write MERCI results");
    }
    cout << endl;
    cout << "\n========= " << name << " RESULT =========" << endl;
    cout << "Average Time: " << total_time_accum/repeat << " ms" << endl;
    cout << "================================" << endl;
}

#endif // MERCI_UTILS_H

