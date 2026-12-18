#ifndef WORKER_H
#define WORKER_H

#include "util.h"
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <queue>
#include <thread>
#include <vector>

#define PATH_TO_MIGRATION_PFN "/proc/cxl_migrate_pfn_cnt"
#define PATH_TO_MIGRATION_NODE "/proc/cxl_migrate_node"

// TODO, make this arg?
#define MIGRATION_TARGET_NODE 0

using std::cerr;
using std::condition_variable;
using std::cout;
using std::endl;
using std::lock_guard;
using std::mutex;
using std::ofstream;
using std::shared_ptr;
using std::string;
using std::thread;
using std::unique_lock;
using std::vector;

bool prepare_manager_memory();
int start_threads(int num_threads, uint64_t *pci_vaddr, cfg_t cfg, bool snc2);
class Worker {
  public:
    // mutex mtx;
    std::queue<uint64_t> buffer;
    shared_ptr<condition_variable> cv;
    shared_ptr<mutex> mtx;
    int id;

    Worker(int id)
        : cv(std::make_shared<condition_variable>()),
          mtx(std::make_shared<mutex>()), id(id) {}
};

typedef struct sys_counters {
    // Sampled concurrently; keep individual published samples race-free.
    std::atomic<float> rd_bw{0};
    std::atomic<float> wr_bw{0};
    std::atomic<float> l1_lats{0};
    std::atomic<float> dram_lats{0};
    std::atomic<int> fast_util{0};
    std::atomic<int> slow_util{0};

    // used by same thread
    int prev_threshold;
    float prev_total_bw;
    float prev_factor;
    int stable_cnt;
    uint64_t page_mig_cnt;
    float dram_ratio;
    float cxl_ratio;
    double d2c;
    double freq_out;
} sys_counters_t;

#endif
