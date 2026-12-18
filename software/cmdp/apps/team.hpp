#pragma once
// Figure 14 uses a fixed amount of work. Pin each worker before releasing
// the group, and time from the first worker's start to the last one's end.
#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <exception>
#include <iostream>
#include <mutex>
#include <sched.h>
#include <stdexcept>
#include <thread>
#include <vector>

namespace scaling {
struct alignas(64) Worker {
    int first, limit, cpu_begin, cpu_end;
    long long begin_ns, end_ns;
    std::exception_ptr error;
};

inline int boundary(int queries, int workers, int index) {
    return (queries / workers) * index + std::min(queries % workers, index);
}

inline long long time_ns() {
    using namespace std::chrono;
    return duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
}

template<class Fn>
void timed(const char *task, int repeat, int queries, const std::vector<int> &cpus, Fn work) {
    const int n = static_cast<int>(cpus.size());
    if (!n || n > queries) throw std::runtime_error("Invalid worker count");
    std::vector<Worker> stats(n);
    std::vector<std::thread> workers;
    std::mutex lock;
    std::condition_variable gate;
    int ready = 0;
    bool cancel = false;
    auto run = [&](int i) {
        auto &s = stats[i];
        try {
            cpu_set_t set;
            CPU_ZERO(&set);
            CPU_SET(cpus[i], &set);
            if (sched_setaffinity(0, sizeof set, &set) || sched_getcpu() != cpus[i])
                throw std::runtime_error("Worker affinity failed");
            s.first = boundary(queries, n, i);
            s.limit = boundary(queries, n, i+1);
            {
                std::unique_lock<std::mutex> guard(lock);
                if (++ready == n) gate.notify_all();
                else gate.wait(guard, [&] { return ready == n || cancel; });
                if (cancel) return;
            }
            s.cpu_begin = sched_getcpu();
            s.begin_ns = time_ns();
            work(i, s.first, s.limit);
            s.end_ns = time_ns();
            s.cpu_end = sched_getcpu();
            if (s.cpu_begin != cpus[i] || s.cpu_end != cpus[i])
                throw std::runtime_error("Worker moved");
        } catch (...) {
            s.error = std::current_exception();
            std::lock_guard<std::mutex> guard(lock);
            cancel = true;
            gate.notify_all();
        }
    };
    try {
        for (int i=0; i<n; ++i) workers.emplace_back(run, i);
    } catch (...) {
        {
            std::lock_guard<std::mutex> guard(lock);
            cancel = true;
            gate.notify_all();
        }
        for (auto &worker : workers) worker.join();
        throw;
    }
    for (auto &worker : workers) worker.join();
    for (const auto &s : stats) if (s.error) std::rethrow_exception(s.error);
    auto begin = stats[0].begin_ns, end = stats[0].end_ns;
    for (int i=0; i<n; ++i) {
        auto &s = stats[i];
        begin = std::min(begin, s.begin_ns);
        end = std::max(end, s.end_ns);
        std::cout << "WORKER repeat=" << repeat << " worker=" << i
                  << " first=" << s.first << " limit=" << s.limit
                  << " cpu_begin=" << s.cpu_begin << " cpu_end=" << s.cpu_end
                  << " begin_ns=" << s.begin_ns << " end_ns=" << s.end_ns << '\n';
    }
    std::cout << task << "_WINDOW repeat=" << repeat << " begin_ns=" << begin
              << " end_ns=" << end << std::endl;
}
} // namespace scaling
