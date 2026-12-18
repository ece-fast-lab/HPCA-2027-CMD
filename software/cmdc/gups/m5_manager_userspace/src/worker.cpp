#include "worker.h"
#include "writer_cpuset.h"
#include "algo.h"
#include "csr.h"
#include "util.h"
#include <array>
#include <malloc.h>
#include <stdexcept>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <regex>
#include <sstream>
#include <sys/select.h>
#include <sys/stat.h>
#include <unistd.h>
#include <spawn.h>
#include <sys/wait.h>

#include "pcm-memory-shared.c"
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <semaphore.h>
#include <sys/shm.h>
#include <unistd.h>

#include <fcntl.h>    // open, O_* flags (optional, if you open files)
#include <sys/mman.h> // mmap, munmap, PROT_*, MAP_*
#include <unistd.h>   // close(), getpagesize(), etc.

// #define PRINT_PFN_LIST
// #define PRINT_COUNTER

// void init_bandwidth_env(double delay);

#define DUMMY_OUTPUT_TXT "dummy_mig.txt"

// Each worker should not queue more than
//  this number of PFN
#define MAX_WORKER_QUEUE_PFN 256

#define RATIO_DELTA_FACTOR 0.05
#define THRESHOLD_PRECENTAGE 1000
#define PFN_SHM_SIZE (4096 * 16)
#define PFN_SHM_MAX_ENTRY (PFN_SHM_SIZE / sizeof(uint64_t))
#define MIGRATION_WORKER_ID 0

extern char **environ;
uint64_t *pci_vaddr_stop = nullptr;

// global variable for consumer / producer
std::atomic<bool> stop_flag(false);
std::vector<Worker> workers;
std::vector<thread> threads_vec;
std::atomic<int> dump_cnt(0);
static std::atomic<int> thread_error(0);
static std::atomic<bool> pcm_ready(false);
static std::mutex startup_mtx;
static std::condition_variable startup_cv;
static bool writer_ready = false;  // protected by startup_mtx
static uint64_t mmio_pfns_read = 0;
static uint64_t adaptive_updates = 0; // producer thread only
static uint64_t completed_requests = 0;
static uint64_t submitted_request_pages = 0;
static size_t request_capacity = 0;

uint64_t move_accu;
uint64_t last_print;
uint64_t *pfn_shm = nullptr;
std::mutex migration_state_mtx;
std::condition_variable migration_state_cv;
bool migration_buffer_ready = false;
bool migration_inflight = false;
void stop_all() {
    {
        lock_guard<mutex> lock(migration_state_mtx);
        stop_flag = true;
    }
    if (stop_mmio_tracker(pci_vaddr_stop))
        thread_error = 1;
    migration_state_cv.notify_all();
    for (auto &curr_worker : workers) {
        lock_guard<mutex> lock(*curr_worker.mtx);
        curr_worker.cv->notify_all();
    }
    {
        lock_guard<mutex> lock(startup_mtx);
        startup_cv.notify_all();
    }
}

void fail_worker(const char *name) {
    LOG_ERROR("%s failed; stopping the manager.\n", name);
    thread_error = 1;
    stop_all();
}

// Reserve memory under the original binding before changing the writer cpuset.
// Touch a small stack range in each thread while the tracker is still off.
__attribute__((noinline)) static void prepare_thread_stack() {
    volatile char stack[64 * 1024];
    for (size_t i = 0; i < sizeof(stack); i += 4096)
        stack[i] = 0;
    if (mlock(const_cast<char *>(stack), sizeof(stack)) != 0)
        throw std::runtime_error("cannot lock the manager stack reserve");
}

// All manager threads share the same glibc arena. Keep its pre-faulted
// pages for the bounded PFN map, submission vectors and sampling buffers.
// This runs before mapping the FPGA. Lock only these ordinary user pages.
bool prepare_manager_memory() {
    constexpr size_t bytes = 1024 * 1024;
    if (!mallopt(M_ARENA_MAX, 1) || !mallopt(M_TRIM_THRESHOLD, -1) ||
        !mallopt(M_MMAP_THRESHOLD, 2 * bytes))
        return false;
    auto *reserve = static_cast<unsigned char *>(malloc(bytes));
    if (!reserve)
        return false;
    volatile unsigned char *area = reserve;
    for (size_t i = 0; i < bytes; i += 4096)
        area[i] = 0;
    const int locked = mlock(reserve, bytes);
    free(reserve);
    if (locked != 0)
        return false;
    try {
        prepare_thread_stack();
    } catch (const std::exception &) {
        return false;
    }
    LOG_INFO("Manager reserve ready: heap=1024 KiB, stack=64 KiB/thread, one arena\n");
    return true;
}

// No exception may escape a std::thread entry point: terminate() would leave
// the tracker armed. Report failure and stop it from ordinary thread context.
template <typename Function>
void run_guarded_thread(const char *name, Function body) {
    try {
        prepare_thread_stack();
        if (body() || !stop_flag)
            fail_worker(name);
    } catch (const std::exception &error) {
        LOG_ERROR("%s exception: %s\n", name, error.what());
        fail_worker(name);
    } catch (...) {
        LOG_ERROR("%s unknown exception\n", name);
        fail_worker(name);
    }
}

int get_addr_from_kmod(const char *file_name, uint64_t byte_size,
                       uint64_t *ret_pa_val, uint64_t **ret_va_ptr,
                       uint64_t *pci_vaddr_ptr, int csr_num) {
    int kmod_fd = -1;
    ssize_t bytes_read;

    if (file_name == NULL) {
        LOG_ERROR("BAD file name\n");
        return -1;
    }
    LOG_INFO("Opening %s ...\n", file_name);
    kmod_fd = open(file_name,
                   O_RDWR | O_CLOEXEC); // shared request mapping
                            // if we want to map it for both read and write
    if (kmod_fd == -1) {
        LOG_ERROR(" Failed with open %s\n", file_name);
        goto FAILED;
    }
    if ((bytes_read = read(kmod_fd, ret_pa_val, sizeof(uint64_t))) != sizeof(uint64_t)) {
        LOG_ERROR(" Read %s from proc file failed. Remember to use sudo. \n",
                  file_name);
        goto FAILED;
    }
    LOG_INFO(" %s read from the proc is 0x%lx (size=%ld)\n", file_name,
             *ret_pa_val, bytes_read);
    if (csr_num > 0) {
        pci_vaddr_ptr[csr_num] = *ret_pa_val;
        LOG_INFO(" pci_vaddr_ptr[%d] = 0x%lx\n", csr_num,
                 pci_vaddr_ptr[csr_num]);
    }
    *ret_va_ptr = (uint64_t *)mmap(NULL, byte_size, PROT_READ | PROT_WRITE,
                                   MAP_SHARED, kmod_fd, 0);

    if (*ret_va_ptr == (void *)-1) {
        LOG_ERROR(" HPPB buffer mmap not successful. Found -1. buf size: %ld\n",
                  byte_size);
        goto FAILED;
    }
    if (*ret_va_ptr == (void *)0) {
        LOG_ERROR(" HPPB buffer mmap not successful. Found 0.\n");
        goto FAILED;
    }
    close(kmod_fd);
    return 0;
FAILED:
    if (kmod_fd >= 0)
        close(kmod_fd);
    *ret_va_ptr = nullptr;
    return -1;
}

int init_migration_ndoe(int node, bool is_test) {
    string proc_file_path = PATH_TO_MIGRATION_NODE;
    if (is_test) {
        proc_file_path = DUMMY_OUTPUT_TXT;
    }
    ofstream proc_file(proc_file_path);
    if (!proc_file.is_open()) {
        cerr << "Error: Unable to open node file: " << proc_file_path << endl;
        return 1;
    }
    // Write data to the proc file
    proc_file << node << std::flush;

    // Check if the write was successful
    if (!proc_file.good()) {
        cerr << "Error: Failed to write to proc file " << proc_file_path
             << endl;
        proc_file.close();
        return 1;
    }
    // Close the proc file
    proc_file.close();
    cout << "Data successfully written to proc file: " << proc_file_path
         << endl;
    return 0;
}

void check_path_exist(const char *dump_path) {
    struct stat st{};
    if (stat(dump_path, &st) == -1) {
        LOG_INFO("path {%s} does not exist, creating one ...\n", dump_path);
        mkdir(dump_path, 0777);
        // LOG_INFO("after creation, %d\n", stat(dump_path, &st));
    } else {
        LOG_INFO("path {%s} exist!\n", dump_path);
    }
}

int worker_dump_func(char *dump_path) {
    cout << "Worker dumping thread is executing..." << endl;
    volatile int dump_cnt_local = 0;

    string file_path = string(dump_path);
    ofstream proc_file(file_path + "/offset_0/klog.txt");
    if (!proc_file.is_open()) {
        cerr << "[worker dump] Error: Unable to open [fist] dir "
             << (file_path + "/offset_0/klog.txt") << endl;
        return 1;
    } else {
        LOG_DEBUG("[worker dump] first dir ok\n");
    }

    while (!stop_flag) {
        // new path from eac_func
        if (dump_cnt_local != dump_cnt) {
            dump_cnt_local = dump_cnt;
            proc_file.close();

            std::ostringstream oss;
            oss.str("");
            // legacy naming ...
            oss << "/offset_" << (dump_cnt_local) << "/klog.txt";
            proc_file = ofstream(file_path + oss.str());
            cout << oss.str() << endl;
            if (!proc_file.is_open()) {
                cerr << "[worker dump] Error: Unable to [later] open proc file "
                     << (file_path + oss.str()) << endl;
                return 1;
            }
        }

        Worker &worker_self = workers[0];
        unique_lock<mutex> lock(*(worker_self.mtx));

        // wait until not empty
        worker_self.cv->wait(lock, [&worker_self]() {
            return !worker_self.buffer.empty() || stop_flag;
        });

        if (worker_self.buffer.empty()) {
            lock.unlock();
            worker_self.cv->notify_all();
            continue;
        }

        uint64_t pfn_to_migrate = worker_self.buffer.front();
        worker_self.buffer.pop();

        // Write data to the proc file
        proc_file << std::hex << pfn_to_migrate << endl;

        // Check if the write was successful
        if (!proc_file.good()) {
            LOG_ERROR("Error: Failed to write to proc file %s\n",
                      file_path.c_str());
            proc_file.close();
            return 1;
        } else {
            // LOG_DEBUG("Data successfully written to proc file");
        }

        lock.unlock();
        worker_self.cv->notify_all(); // --> producer, ready to append
    }

    LOG_INFO("Worker dump exit ok\n");
    cout << "stop flag = " << stop_flag << endl;
    proc_file.close();
    return 0;
}

int eac_func(char *dump_path, uint64_t *pci_vaddr, bool eac_m5) {
    int dump_cnt_local, ret;
    cout << "EAC dumping thread is executing..." << endl;
    string file_path = string(dump_path);
    while (!stop_flag) {
        dump_cnt_local = dump_cnt;
        LOG_INFO("eac iter: %d\n", (int)dump_cnt);
        // zero out
        start_zeroout(pci_vaddr);

        // sleep
        std::this_thread::sleep_for(std::chrono::milliseconds(100));

        // dump
        // legacy naming ...
        string name = file_path + "/offset_" + std::to_string(dump_cnt_local) +
                      "/counter_val_0.txt";
        dump_eac_buff(pci_vaddr, name.c_str());

        if (!eac_m5) {
            string cmd = "sudo dmesg -c > " + file_path + "/offset_" +
                         std::to_string(dump_cnt_local) + "/klog.txt";
            ret = system(cmd.c_str());
            if (ret) {
                LOG_ERROR("eac_func dmesg dump failed \n");
            }
        }

        // mkdir
        dump_cnt_local += 1;
        name = file_path + "/offset_" + std::to_string(dump_cnt_local);
        check_path_exist(name.c_str());

        // inc
        dump_cnt += 1;
    }
    return 0;
}

int worker_func(int thread_id, bool is_test, bool snc2) {
    cout << "Worker thread " << thread_id << " is executing..." << endl;
    string proc_file_path = PATH_TO_MIGRATION_PFN;
    int proc_fd;
    if (is_test) {
        proc_file_path = DUMMY_OUTPUT_TXT;
    }
    proc_fd = open(proc_file_path.c_str(), O_WRONLY | O_CLOEXEC);

    if (proc_fd < 0) {
        LOG_ERROR("Error: Unable to open proc file %s: errno=%d (%s)\n",
                  proc_file_path.c_str(), errno, strerror(errno));
        return 1;
    }

    struct ProcFdGuard {
        int fd;
        ~ProcFdGuard() { close(fd); }
    } fd_guard{proc_fd};

    if (snc2) {
        const long tid = enter_writer_cpuset();
        LOG_INFO("Migration writer ready tid=%ld cpu=31 mems=0,2\n", tid);
        {
            lock_guard<mutex> lock(startup_mtx);
            writer_ready = true;
        }
        startup_cv.notify_all();
    }

    while (!stop_flag) {
        Worker &worker_self = workers[thread_id];
        unique_lock<mutex> lock(*(worker_self.mtx));
        // cout << "Worker " << thread_id << " waiting ... " << endl;

        // wait until not empty
        worker_self.cv->wait(lock, [&worker_self]() {
            return !worker_self.buffer.empty() || stop_flag;
        });

        if (worker_self.buffer.empty()) {
            lock.unlock();
            worker_self.cv->notify_all();
            continue;
        }

        uint64_t num_pages = worker_self.buffer.front();
        worker_self.buffer.pop();
        lock.unlock();
        worker_self.cv->notify_all(); // --> producer, ready to append

        {
            unique_lock<mutex> migration_lock(migration_state_mtx);
            migration_state_cv.wait(migration_lock, []() {
                return ((migration_buffer_ready && !migration_inflight) ||
                        stop_flag);
            });
            if (stop_flag) {
                break;
            }
            migration_inflight = true;
        }

        // Write data to the proc file
        if (num_pages <= PFN_SHM_MAX_ENTRY) {
            char payload[32];
            const size_t payload_size = snprintf(payload, sizeof(payload), "%lu\n", num_pages);
            ssize_t bytes_written = write(proc_fd, payload, payload_size);

            if (bytes_written < 0) {
                int saved_errno = errno;
                LOG_ERROR(
                    "Error: Failed to write to proc file %s: errno=%d (%s), "
                    "payload_size=%zu\n",
                    proc_file_path.c_str(), saved_errno, strerror(saved_errno),
                    payload_size);
                {
                    lock_guard<mutex> migration_lock(migration_state_mtx);
                    migration_inflight = false;
                    migration_buffer_ready = false;
                }
                migration_state_cv.notify_all();
                return 1;
            }

            if (bytes_written != static_cast<ssize_t>(payload_size)) {
                LOG_ERROR(
                    "Error: Short write to proc file %s: wrote=%zd expected=%zu\n",
                    proc_file_path.c_str(), bytes_written, payload_size);
                {
                    lock_guard<mutex> migration_lock(migration_state_mtx);
                    migration_inflight = false;
                    migration_buffer_ready = false;
                }
                migration_state_cv.notify_all();
                return 1;
            }
        } else {
            LOG_ERROR("very large page count??? %ld\n", num_pages);
            {
                lock_guard<mutex> migration_lock(migration_state_mtx);
                migration_inflight = false;
                migration_buffer_ready = false;
            }
            migration_state_cv.notify_all();
            return 1;
        }

        ++completed_requests;
        submitted_request_pages += num_pages;
        {
            lock_guard<mutex> migration_lock(migration_state_mtx);
            migration_inflight = false;
            migration_buffer_ready = false;
        }
        migration_state_cv.notify_all();
    }
    LOG_DEBUG("Worker %d exit ok\n", thread_id);
    cout << "stop flag = " << stop_flag << endl;
    return 0;
}

void clean_up_algo_structure() {
    // TODO
    LOG_DEBUG("S4: Producer clean up algo struct [TODO] \n");
}

int threshold_policy_v2(uint64_t *pci_vaddr, bool is_traffic, double base_freq,
                        double ratio_power, sys_counters_t &sys_counters_curr,
                        float d_ratio, float c_ratio, float total_bw,
                        uint64_t &pfn_period, uint64_t &push_period) {

    int ret = THRESHOLD_PRECENTAGE;
    uint64_t period_pfn, period_cl;
    double freq_factor = (double)c_ratio / (double)d_ratio;
    // higher rate = smaller migration
    //  d-c inc == larger period == less mig
    LOG_DEBUG("S3: freq_factor before powerd: %f\n", freq_factor);
    freq_factor = pow(freq_factor, ratio_power);
    LOG_DEBUG("S3: ratio after powered: %f\n", freq_factor);

    // change in total_bw
    double delta_total_bw = total_bw - sys_counters_curr.prev_total_bw;
    double dram_norm = d_ratio / total_bw;
    double delta_norm = dram_norm - sys_counters_curr.prev_factor;
    if (delta_norm > 0.0) {
        ret = 0; // disable migration
        LOG_DEBUG("S3: set threshold to 0, d_T: %f, d_F: %f\n", delta_total_bw,
                  delta_norm);
    }

    // finaliziing
    double freq_out = (freq_factor * (double)base_freq);
    sys_counters_curr.freq_out = freq_out;
    period_pfn = (uint64_t)((double)1.0 / freq_out);
    // LOG_DEBUG("S3: set threshold to 0, d_T: %f, d_F: %f\n", delta_total_bw,
    // delta_freq_factor);

    if (period_pfn < 256) {
        period_pfn = 256;
    } else if (period_pfn > 0xFFFFFF) {
        period_pfn = 0xFFFFFF;
    }
    period_cl = period_pfn >> 6;

    if (is_traffic) {
        period_pfn |= 0x80000000;
        period_cl |= 0x80000000;
    }

    pfn_period = period_pfn;
    push_period = period_cl;
    ++adaptive_updates;
    if (set_counters(pci_vaddr, pfn_period, push_period) && !stop_flag)
        fail_worker("tracker rate update");

    sys_counters_curr.dram_ratio = d_ratio;
    sys_counters_curr.cxl_ratio = c_ratio;
    sys_counters_curr.d2c = freq_factor;
    sys_counters_curr.prev_total_bw = total_bw;
    sys_counters_curr.prev_factor = dram_norm;

    return THRESHOLD_PRECENTAGE;
}

void apply_threshold(int curr_threshold,
                     unordered_map<uint64_t, uint64_t> &migration_pfn,
                     bool hwt_only) {
    // XXX size() of migration_pfn? or max len
    // int max_valid = ((float)curr_threshold / 100.0) *
    // (float)MIGRATE_LIST_MAX_LEN;
    int max_valid = 0;
    max_valid = ((float)curr_threshold / (float)(THRESHOLD_PRECENTAGE)) *
                migration_pfn.size();
    /*
    if (hwt_only) {
    } else {
        //max_valid = ((float)curr_threshold / (float)(THRESHOLD_PRECENTAGE)) *
    (float)1024;
    }*/
    int valid_cnt = 0;
    int skip_cnt = 0;
    for (auto &pair : migration_pfn) {
        if (pair.second != (uint64_t)-1) {
            valid_cnt++;
        }
        // final filter for PFN
        if (valid_cnt >= max_valid) {
            pair.second = (uint64_t)-1;
            skip_cnt++;
        }
    }
    LOG_DEBUG("S3: threshold filter: valid: %d, skip: %d, threshold: %d, "
              "max_valid: %d\n",
              valid_cnt, skip_cnt, curr_threshold, max_valid);
}

/**
 * update_algo_structure
 *   @brief this function is called rateically by the producer thread.
 *      It takes in 1. counter value from hardware, 2. hot pfn list from
 * hardware,
 *          3. user defined selection algorithm for the pfn list
 *      The user defined selection algorithm should udpate 2. by
 *          setting any non-migrating entry to 0
 *   @param counter_curr, the counter value return from the monitoring unit in
 * hardware
 *   @param pfn_to_migrate, the hot pfn list generated by the hardware
 *   @param algo, the user defined algorithm for selecting pages to migrate,
 * upon insertion
 */
void update_algo_structure(uint64_t *pci_vaddr, bool is_traffic, bool hwt_only,
                           double base_freq, double ratio_power,
                           fpga_counters_t &counter_curr,
                           sys_counters_t &sys_counters_curr,
                           unordered_map<uint64_t, uint64_t> &migration_pfn,
                           uint64_t &pfn_period, uint64_t &push_period,
                           Selection &algo) {

    // S2 algo for selection
    LOG_DEBUG("S2: Producer update algo struct\n");
    algo.insert_new_pfn(migration_pfn);

    // S3 algo, should use `counter_curr`
    //  store share variable in local variable,
    //      avoid race condition
    float fast_util = (float)sys_counters_curr.fast_util;
    float slow_util = (float)sys_counters_curr.slow_util;
    float cxl_read = counter_curr.rd_bw;
    float dram_read = (float)sys_counters_curr.rd_bw;

    int curr_threshold = sys_counters_curr.prev_threshold;
    float d_ratio, c_ratio;

    if (slow_util == 0 || dram_read == 0 || cxl_read == 0 || fast_util == 0) {
        curr_threshold = THRESHOLD_PRECENTAGE; // XXX?
        LOG_DEBUG(
            "S3: avoid div by 0, slow_util: %f, dram_read: %f, cxl_read: %f\n",
            slow_util, dram_read, cxl_read);
    } else {
        d_ratio = (dram_read / fast_util);
        c_ratio = (cxl_read / slow_util);
        LOG_DEBUG("S3: d, c = %f, %f\n", d_ratio, c_ratio);

        curr_threshold = threshold_policy_v2(
            pci_vaddr, is_traffic, base_freq, ratio_power, sys_counters_curr,
            d_ratio, c_ratio, cxl_read + dram_read, pfn_period, push_period);
    }
    apply_threshold(curr_threshold, migration_pfn, hwt_only);
    sys_counters_curr.prev_threshold = curr_threshold;
}

uint64_t issue_migraiton(unordered_map<uint64_t, uint64_t> &migration_pfn) {
    // The helper request cap is separate from the kernel copy outer batch.
    // Preserve every selected address across bounded, serialized submissions.
    vector<uint64_t> selected;
    selected.reserve(migration_pfn.size());
    for (const auto &pair : migration_pfn) {
        if (pair.second != static_cast<uint64_t>(-1))
            selected.push_back(pair.first << 12);
    }
    migration_pfn.clear();
    auto &worker = workers[MIGRATION_WORKER_ID];
    size_t issued = 0;
    while (issued < selected.size() && !stop_flag) {
        unique_lock<mutex> migration_lock(migration_state_mtx);
        migration_state_cv.wait(migration_lock, [] {
            return ((!migration_buffer_ready && !migration_inflight) || stop_flag);
        });
        if (stop_flag)
            break;
        migration_lock.unlock();

        unique_lock<mutex> lock(*worker.mtx);
        worker.cv->wait(lock, [&worker] {
            return worker.buffer.empty() || stop_flag;
        });
        if (stop_flag)
            break;
        const size_t count = std::min(request_capacity, selected.size() - issued);
        std::copy_n(selected.begin() + issued, count, pfn_shm);
        {
            lock_guard<mutex> ready_lock(migration_state_mtx);
            if (stop_flag)
                break;
            migration_buffer_ready = true;
        }
        worker.buffer.push(count);
        issued += count;
        lock.unlock();
        worker.cv->notify_all();
    }
    return issued;
}

bool check_alive_worker() {
    return thread_error.load() == 0;
}

int print_sys_counters(sys_counters_t &counter, uint64_t &pfn_period,
                       uint64_t &push_period, bool parsing_mode) {
    if (parsing_mode) {
        cout << counter.rd_bw << ",";
        cout << counter.fast_util << ",";
        cout << counter.slow_util << ",";
        cout << counter.prev_threshold << ",";
        cout << counter.page_mig_cnt << ",";
        cout << counter.dram_ratio << ",";
        cout << counter.cxl_ratio << ",";
        cout << counter.prev_total_bw << ",";
        cout << counter.d2c << ",";
        cout << pfn_period << ",";
        cout << push_period << endl;
    } else {
        // LOG_INFO("       l1_lats: %f\n", counter.l1_lats);
        LOG_INFO("[print_sys_counters] ===============================\n");
        // LOG_INFO("       dram_lats: %f\n", counter.dram_lats);
        LOG_INFO("       read:  %f\n", counter.rd_bw.load());
        // LOG_INFO("       write: %f\n", counter.wr_bw);
        LOG_INFO("       fast_util:  %d\n", counter.fast_util.load());
        LOG_INFO("       slow_util:  %d\n", counter.slow_util.load());
        LOG_INFO("       threshold:  %d\n", counter.prev_threshold);
        LOG_INFO("       page mig :  %ld\n", counter.page_mig_cnt);
        LOG_INFO("       d_ratio  :  %f\n", counter.dram_ratio);
        LOG_INFO("       c_ratio  :  %f\n", counter.cxl_ratio);
        LOG_INFO("       total_bw :  %f\n", counter.prev_total_bw);
        LOG_INFO("       d2c      :  %.15lf\n", counter.d2c);
        LOG_INFO("       freq_out :  %.15lf\n", counter.freq_out);
        LOG_INFO("       rate PFN :  0x%lx\n", pfn_period);
        LOG_INFO("       rate CL  :  0x%lx\n", push_period);
        LOG_INFO("[print_sys_counters] ===============================\n");
    }
    return 0;
}

// =================================================
//                      Main function
// =================================================

int producer_func(int thread_id, uint64_t *pci_vaddr,
                  sys_counters_t &sys_counters_curr, cfg_t cfg, bool no_algo,
                  bool do_migration) {
    fpga_counters_t counter_curr{}, counter_record{}, counter_prev{};
    unordered_map<uint64_t, uint64_t> migration_pfn;
    bool all_worker_alive = true;
    uint64_t pfn_period, push_period;

    // HAPB
    uint64_t hapb_base_addr = cfg.hapb_buf_paddr;
    uint64_t hapb_prev_count = 0;
    uint32_t *hapb_buf_vaddr_base = cfg.hapb_buf_vaddr;

    // Do not write obsolete CSR9/27 or briefly arm a default rate.

    if (cfg.is_traffic) {
        if (cfg.is_traffic_rate > 0) {
            pfn_period = (cfg.is_traffic_rate | 0x80000000);
            push_period = cfg.is_traffic_rate >> 6;
            if (push_period < 128)
                push_period = 128;
            push_period |= 0x80000000;
        } else {
            pfn_period = PFN_BASE_RATE_TRAFFIC;
            push_period = PUSH_BASE_RATE_TRAFFIC;
        }
    } else {
        pfn_period = PFN_BASE_RATE_CLK;
        push_period = PUSH_BASE_RATE_CLK;
    }
    if (set_counters(pci_vaddr, pfn_period, push_period)) {
        if (!stop_flag)
            fail_worker("initial tracker rate");
        return thread_error ? -1 : 0;
    }
    LOG_INFO("Tracker enabled: CSR8=0x%lx; consuming PFNs by MMIO only.\n", pfn_period);
    volatile uint64_t *csr = pci_vaddr;
    counter_record.clock = csr[CSR_CLOCK];
    counter_record.read = csr[CSR_READ_CNT];
    counter_record.write = csr[CSR_WRITE_CNT];
    counter_record.push_cnt = csr[CSR_PUSH_CNT];
    counter_record.pfn_cnt = csr[CSR_PFN_CNT];

    // Repetition algo(cfg.look_back_hist);
    // Repetition algo(cfg.look_back_hist, 0);
    // PID algo(cfg.look_back_hist, 1, 1, 1, 100, PID::SCORE_GLOBAL);
    // PID algo(cfg.look_back_hist, 1, 1, 1, 100, PID::SCORE_LOCAL);
    // Pass algo(cfg.look_back_hist);
    Selection *algo;
    if (cfg.hwt_only) {
        algo = new HWT(cfg.look_back_hist);
    } else if (cfg.c2p_ratio > 0) {
        algo = new Filter(cfg.look_back_hist);
    } else {
        algo = new Pass(cfg.look_back_hist);
    }

    cout << "Producer thread " << thread_id << " is executing..." << endl;
    auto next_report = std::chrono::steady_clock::now();

    while (!stop_flag) {
        all_worker_alive = check_alive_worker();
        if (!all_worker_alive) {
            stop_all();
            break;
        }

        // S0 / S1 - fetch
        if (cfg.address_accumulate == 0) {
            migration_pfn.clear();
        }
        if (check_mmio_tracker(pci_vaddr, false)) {
            fail_worker("MMIO safety invariant");
            break;
        }
        int fetched = fetch_counters(
            pci_vaddr, counter_curr, counter_record, migration_pfn, cfg.wait_ms,
            cfg.c2p_ratio, MIGRATE_LIST_MAX_LEN, cfg.hwt_only,
            cfg.hapb_enabled && cfg.hapb_buf_vaddr != NULL, hapb_base_addr,
            &cfg.hapb_buf_vaddr, hapb_buf_vaddr_base, hapb_prev_count);
        if (fetched < 0) {
            fail_worker("PFN fetch");
            break;
        }
        mmio_pfns_read += counter_curr.queue_len;
        if (!no_algo) {
            // S2 / S3 ALGO
            update_algo_structure(pci_vaddr, cfg.is_traffic, cfg.hwt_only,
                                  cfg.base_freq, cfg.ratio_power, counter_curr,
                                  sys_counters_curr, migration_pfn, pfn_period,
                                  push_period, *algo);
        }

        const auto now = std::chrono::steady_clock::now();
        if (now >= next_report) {
            const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                now.time_since_epoch()).count();
            LOG_INFO("GUPS_sample mono_ns=%lld period=%lu updates=%lu "
                     "dram_active_mib=%d cxl_active_mib=%d mmio=%lu\n",
                     static_cast<long long>(ns), pfn_period & 0xffffffUL,
                     adaptive_updates, sys_counters_curr.fast_util.load(),
                     sys_counters_curr.slow_util.load(), mmio_pfns_read);
            next_report += std::chrono::seconds(1);
        }
        // SHOW
        if (cfg.print_list)
            print_unordered_map(migration_pfn);
        if (cfg.print_counter) {
            print_counters(pci_vaddr, counter_curr, cfg.parsing_mode);
            print_sys_counters(sys_counters_curr, pfn_period, push_period,
                               cfg.parsing_mode);
        }

        // SET
        // Release migration target to workers
        if (do_migration && migration_pfn.size() > static_cast<size_t>(cfg.address_accumulate)) {
            sys_counters_curr.page_mig_cnt = issue_migraiton(migration_pfn);
        } else {
            LOG_DEBUG("S4: migration accumulating, curr: %d, expect: %d\n",
                      migration_pfn.size(), cfg.address_accumulate);
            sys_counters_curr.page_mig_cnt = 0;
        }

        if (!do_migration)
            migration_pfn.clear(); // tracking-only diagnostics do not queue work

        // set rate for HPAT, HWAT
        counter_prev = counter_curr;

        if (cfg.c2p_ratio <= 0) {
            unique_lock<mutex> lock(migration_state_mtx);
            migration_state_cv.wait_for(lock, std::chrono::milliseconds(cfg.wait_ms),
                                         [] { return stop_flag.load(); });
        }
    }

    clean_up_algo_structure();
    delete algo;
    return thread_error ? -1 : 0;
}

void signal_waiter() {
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGINT);
    sigaddset(&signals, SIGTERM);
    while (!stop_flag) {
        timespec timeout{0, 100000000};
        int signal = sigtimedwait(&signals, nullptr, &timeout);
        if (signal == SIGINT || signal == SIGTERM) {
            LOG_INFO("Received signal %d; stopping production and waiting for in-flight migration.\n", signal);
            stop_all();
            return;
        }
        if (signal < 0 && errno != EAGAIN && errno != EINTR) {
            fail_worker("sigtimedwait");
            return;
        }
    }
}

int start_worker_threads(int num_threads, cfg_t &cfg, uint64_t *pci_vaddr, bool snc2) {
    int ret;

    if (cfg.do_dump) {
        // first dir
        std::ostringstream oss;
        oss << "/offset_" << 0;
        string proc_file_path = string(cfg.dump_path);
        check_path_exist(cfg.dump_path);
        check_path_exist(proc_file_path.append(oss.str()).c_str());

        threads_vec.emplace_back(eac_func, cfg.dump_path, pci_vaddr,
                                 cfg.eac_m5);
        //
        threads_vec.emplace_back(worker_dump_func, cfg.dump_path);

        ret = 0;
    } else {
        // Create and start threads
        ret = init_migration_ndoe(MIGRATION_TARGET_NODE, cfg.is_test);
        if (ret)
            return ret;
        for (int i = 0; i < num_threads; ++i) {
            const bool is_test = cfg.is_test;
            threads_vec.emplace_back([i, is_test, snc2] {
                run_guarded_thread("migration worker", [i, is_test, snc2] {
                    return worker_func(i, is_test, snc2);
                });
            });
        }
    }
    // Do not start the samplers or enable tracking before placement is verified.
    if (snc2) {
        unique_lock<mutex> lock(startup_mtx);
        if (!startup_cv.wait_for(lock, std::chrono::seconds(5), [] {
                return writer_ready || stop_flag.load();
            }) || !writer_ready) {
            LOG_ERROR("SNC-2 migration writer failed to become ready\n");
            return -1;
        }
    }
    cout << "All worker threads have [started]" << endl;
    return ret;
}

// Regular expression to match the lines with required values
std::regex socket0Regex(R"(Socket0: (\d+\.\d+))");
std::regex readRegex("System Read Throughput\\(MB/s\\):\\s+(\\d+\\.?\\d*)");
std::regex writeRegex("System Write Throughput\\(MB/s\\):\\s+(\\d+\\.?\\d*)");
void pcm_latency_extract(const std::string &input,
                         sys_counters_t &sys_counters_curr) {
    std::smatch matches;
    std::istringstream stream(input);
    std::string line;
    bool l1CacheContext = false;
    while (std::getline(stream, line)) {
        // Check the context of the line
        if (line.find("L1 Cache Miss Latency") != std::string::npos) {
            l1CacheContext = true;
        } else if (line.find("DDR read Latency") != std::string::npos) {
            l1CacheContext = false;
        }

        // Search for "Socket0: <number>"
        if (std::regex_search(line, matches, socket0Regex) &&
            !matches.empty()) {
            // double value = std::stof(matches[1].str());
            if (l1CacheContext) {
                sys_counters_curr.l1_lats = std::stof(matches[1].str());
            } else {
                sys_counters_curr.dram_lats = std::stod(matches[1].str());
            }
        }
    }
}

void pcm_memory_extract(const std::string &line,
                        sys_counters_t &sys_counters_curr) {
    std::smatch match;
    if (std::regex_search(line, match, readRegex)) {
        sys_counters_curr.rd_bw = std::stof(match[1].str());
    }
    if (std::regex_search(line, match, writeRegex)) {
        sys_counters_curr.wr_bw = std::stof(match[1].str());
    }
}

int readZoneInfo(sys_counters_t *sys_counters_curr) {
    std::ifstream zoneinfoFile("/proc/zoneinfo");
    if (!zoneinfoFile.is_open()) {
        std::cerr << "Failed to open /proc/zoneinfo" << std::endl;
        return 1;
    }
    std::string line;
    std::regex nodeRegex(R"(Node\s+(\d+),\s+zone\s+Normal)");
    std::regex pagesFreeRegex(R"(\s+nr_zone_active_anon\s+(\d+))");

    int currentNode = -1;
    uint64_t val;
    while (std::getline(zoneinfoFile, line)) {
        std::smatch match;
        if (std::regex_search(line, match, nodeRegex)) {
            currentNode = std::stoi(match[1]);
        } else if (std::regex_search(line, match, pagesFreeRegex)) {
            if (currentNode < 0)
                continue;

            val = std::stoul(match[1]);
            if (currentNode == MIGRATION_TARGET_NODE) {
                sys_counters_curr->fast_util = (val * 4096) >> 20;
            } else if (currentNode == m5_sample_node) {
                sys_counters_curr->slow_util = (val * 4096) >> 20;
                break;
            }
            // std::cout << "NUMA Node: " << currentNode << ", act_anon: " <<
            // val << std::endl;
        }
    }
    zoneinfoFile.close();
    return 0;
}

int vmstat_sampler_thread(sys_counters_t *sys_counters_curr) {
    LOG_INFO("vmstat sampler started\n");
    while (!stop_flag) {
        LOG_DEBUG("Reading /proc/zoneinfo...\n");
        if (readZoneInfo(sys_counters_curr))
            return 1;
        std::this_thread::sleep_for(std::chrono::seconds(1));
    }
    return 0;
}

// Own the child directly: popen/pclose could leave shutdown waiting forever
// for PCM, and did not report an exec failure before tracking was enabled.
int pcm_sampler_thread_shmem(string cmd, sys_counters_t *sys_counters_curr) {
    memdata_t *md = openShmem();
    if (!md)
        return 1;
    uint64_t version = md->extra.Version;
    posix_spawnattr_t attr;
    int err = posix_spawnattr_init(&attr);
    if (err) {
        closeShmem(md);
        return 1;
    }
    sigset_t empty, defaults;
    sigemptyset(&empty);
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGTERM);
    posix_spawnattr_setsigmask(&attr, &empty);
    posix_spawnattr_setsigdefault(&attr, &defaults);
    posix_spawnattr_setpgroup(&attr, 0);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK |
                                  POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP);
    char *args[] = {const_cast<char *>(cmd.c_str()), nullptr};
    pid_t child = -1;
    err = posix_spawn(&child, cmd.c_str(), nullptr, &attr, args, environ);
    posix_spawnattr_destroy(&attr);
    if (err) {
        LOG_ERROR("Cannot start PCM %s: %s\n", cmd.c_str(), strerror(err));
        closeShmem(md);
        return 1;
    }
    LOG_INFO("PCM child pid=%d executable=%s\n", child, cmd.c_str());
    bool reaped = false;
    int result = 0, status = 0;
    try {
        auto last_update = std::chrono::steady_clock::now();
        while (!stop_flag) {
            pid_t waited = waitpid(child, &status, WNOHANG);
            if (waited == child || (waited < 0 && errno != EINTR)) {
                reaped = true;
                LOG_ERROR("PCM exited unexpectedly: wait_status=%d\n", status);
                result = 1;
                break;
            }
            const uint64_t current = md->extra.Version;
            if (current != version) {
                version = current;
                last_update = std::chrono::steady_clock::now();
                sys_counters_curr->rd_bw = md->iMC_Rd_socket[0];
                {
                    lock_guard<mutex> lock(startup_mtx);
                    pcm_ready = true;
                }
                startup_cv.notify_all();
            } else if (std::chrono::steady_clock::now() - last_update >
                       std::chrono::seconds(10)) {
                LOG_ERROR("PCM did not publish a fresh sample within 10 seconds\n");
                result = 1;
                break;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
    } catch (const std::exception &error) {
        LOG_ERROR("PCM sampler exception: %s\n", error.what());
        result = 1;
    } catch (...) {
        LOG_ERROR("PCM sampler unknown exception\n");
        result = 1;
    }
    if (result)
        fail_worker("PCM sampler"); // stop tracking before child cleanup
    if (!reaped) {
        kill(-child, SIGTERM);
        for (int attempt = 0; attempt < 200; ++attempt) {
            pid_t waited = waitpid(child, &status, WNOHANG);
            if (waited == child || (waited < 0 && errno == ECHILD)) {
                reaped = true;
                break;
            }
            usleep(10000); // cleanup cannot throw while owning the child
        }
        if (!reaped) {
            LOG_WARN("PCM child did not stop after TERM; killing owned process group\n");
            kill(-child, SIGKILL);
            while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
        }
    }
    closeShmem(md);
    LOG_INFO("PCM child reaped\n");
    return result;
}

int pcm_sampler_thread(string cmd, sys_counters_t *sys_counters_curr) {
    std::array<char, 256> buffer;
    string result;
    cout << "Starting thead for " << cmd << endl;
    FILE *pipe = popen(cmd.c_str(), "r");
    bool is_latency;

    is_latency = cmd.find("memory") != std::string::npos;

    if (!pipe) {
        std::cerr << "Failed to open pipe!" << std::endl;
        return 1;
    }

    // Get the file descriptor from the FILE stream
    int fd = fileno(pipe);

    // Make the file descriptor non-blocking
    fcntl(fd, F_SETFL, O_NONBLOCK);

    // Use select() to wait for data to be available
    fd_set set;
    struct timeval timeout;

    while (!stop_flag) {
        FD_ZERO(&set);    // clear the set
        FD_SET(fd, &set); // add our file descriptor to the set

        timeout.tv_sec = 5; // timeout after 5 seconds
        timeout.tv_usec = 0;

        int rv = select(fd + 1, &set, NULL, NULL, &timeout);

        if (rv == -1) {
            perror("select\n"); // an error occured
            cout << "Ending thead for " << cmd << endl;
            break;
        } else if (rv == 0) {
            std::cout << "Timeout occurred! No data within 2 seconds."
                      << std::endl;
        } else {
            if (FD_ISSET(fd, &set)) {
                ssize_t bytes_read = read(fd, buffer.data(), buffer.size() - 1);
                if (bytes_read > 0) {
                    buffer[bytes_read] = '\0'; // null terminate

                    if (is_latency) {
                        pcm_memory_extract(buffer.data(), *sys_counters_curr);
                    } else {
                        pcm_latency_extract(buffer.data(), *sys_counters_curr);
                    }
                }
                // cout << buffer.data() << endl;
            }
        }

        // Check if the command is still running
        if (feof(pipe)) {
            break;
        }
    }

    pclose(pipe);
    return 0;
}

int start_sampler_threads(sys_counters_t &sys_counters_curr) {
    threads_vec.emplace_back([&sys_counters_curr] {
        run_guarded_thread("PCM sampler", [&sys_counters_curr] {
            return pcm_sampler_thread_shmem(PCM_MEMORY_REDUCED_PATH,
                                           &sys_counters_curr);
        });
    });
    threads_vec.emplace_back([&sys_counters_curr] {
        run_guarded_thread("vmstat sampler", [&sys_counters_curr] {
            return vmstat_sampler_thread(&sys_counters_curr);
        });
    });
    unique_lock<mutex> lock(startup_mtx);
    bool ready = startup_cv.wait_for(lock, std::chrono::seconds(12), [] {
        return pcm_ready.load() || stop_flag.load();
    });
    if (!ready || (!pcm_ready && !stop_flag)) {
        lock.unlock();
        fail_worker("PCM startup timeout");
        return -1;
    }
    return thread_error ? -1 : 0;
}

void join_threads() {
    for (auto &worker : threads_vec) {
        if (worker.joinable())
            worker.join();
    }
    threads_vec.clear();
}

int start_threads(int num_threads, uint64_t *pci_vaddr, cfg_t cfg, bool snc2) {
    int ret = 0;
    sys_counters_t sys_counters_curr{};
    sys_counters_curr.prev_threshold = THRESHOLD_PRECENTAGE;
    move_accu = last_print = 0;
    migration_buffer_ready = migration_inflight = false;
    pci_vaddr_stop = pci_vaddr;
    const bool do_migration = !cfg.no_mig;
    std::thread signal_thread;
    try {
        workers.reserve(num_threads);
        for (int i = 0; i < num_threads; ++i)
            workers.emplace_back(i);
        signal_thread = std::thread([] {
            run_guarded_thread("signal waiter", [] {
                signal_waiter();
                return 0;
            });
        });
        if (do_migration) {
            std::ifstream cap_file("/proc/cxl_migrate_batch");
            unsigned long cap = 0;
            if (!(cap_file >> cap) || !cap || cap > 2048) {
                LOG_ERROR("Invalid helper request cap; expected /proc/cxl_migrate_batch in 1..2048\n");
                ret = -1;
            } else {
                request_capacity = cap;
                LOG_INFO("Helper request cap=%zu; independent of kernel outer batch.\n", request_capacity);
            }
            uint64_t dummy;
            if (!ret && !stop_flag)
                ret = get_addr_from_kmod("/proc/pfn_shm", PFN_SHM_SIZE, &dummy,
                                         &pfn_shm, nullptr, -1);
            if (!ret && !stop_flag)
                ret = start_worker_threads(num_threads, cfg, pci_vaddr, snc2);
        }
        if (!ret && !stop_flag)
            ret = start_sampler_threads(sys_counters_curr);
        if (!ret && !stop_flag)
            ret = producer_func(0, pci_vaddr, sys_counters_curr, cfg,
                                cfg.no_algo, do_migration);
    } catch (const std::exception &error) {
        LOG_ERROR("Manager thread/setup failure: %s\n", error.what());
        ret = -1;
    } catch (...) {
        LOG_ERROR("Manager thread/setup failure: unknown exception\n");
        ret = -1;
    }
    // Stop CSR8 before joining; a synchronous migration write already in
    // progress completes before its mapping is released.
    stop_all();
    join_threads();
    if (signal_thread.joinable())
        signal_thread.join();
    if (pfn_shm) {
        if (munmap(pfn_shm, PFN_SHM_SIZE)) {
            LOG_ERROR("Request mapping cleanup failed: %s\n", strerror(errno));
            ret = -1;
        }
        pfn_shm = nullptr;
    }
    LOG_INFO("M5 shutdown complete: workers joined, request mapping released, "
             "migration_inflight=%d\n", migration_inflight);
    LOG_INFO("M5 counters: mmio_pfns_read=%lu completed_requests=%lu "
             "submitted_request_pages=%lu\n", mmio_pfns_read,
             completed_requests, submitted_request_pages);
    return (ret || thread_error) ? -1 : 0;
}
