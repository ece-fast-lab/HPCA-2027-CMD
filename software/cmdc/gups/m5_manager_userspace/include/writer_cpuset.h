#pragma once

#include <fcntl.h>
#include <fstream>
#include <stdexcept>
#include <string>
#include <sys/syscall.h>
#include <unistd.h>

// Only the non-leader doing the synchronous migration write joins this child.
// Its stack has already been faulted and locked under the manager's policy.
inline long enter_writer_cpuset() {
    const long tid = syscall(SYS_gettid);
    const std::string prefix = "0::/cmd-ae-10d-manager-";
    std::string line;
    std::ifstream group("/proc/thread-self/cgroup");
    if (tid <= 0 || tid == getpid() || !std::getline(group, line) ||
        line.compare(0, prefix.size(), prefix) || line.size() == prefix.size() ||
        line.find_first_not_of("0123456789", prefix.size()) != std::string::npos)
        throw std::runtime_error("missing Figure 10d manager cgroup");

    const std::string child = line + "/writer";
    const std::string path = "/sys/fs/cgroup" + child.substr(3) + "/cgroup.threads";
    const std::string id = std::to_string(tid);
    int fd = open(path.c_str(), O_WRONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        throw std::runtime_error("cannot open writer cgroup.threads");
    ssize_t n = write(fd, id.data(), id.size());
    int rc = close(fd);
    if (n != static_cast<ssize_t>(id.size()) || rc)
        throw std::runtime_error("cannot attach migration writer");

    std::ifstream attached("/proc/thread-self/cgroup");
    std::ifstream status("/proc/thread-self/status");
    bool cpu = false, mems = false;
    if (!std::getline(attached, line) || line != child)
        throw std::runtime_error("unexpected migration writer cgroup");
    while (std::getline(status, line)) {
        if (line == "Cpus_allowed_list:\t31") cpu = true;
        if (line == "Mems_allowed_list:\t0,2") mems = true;
    }
    if (!cpu || !mems)
        throw std::runtime_error("migration writer requires CPU 31 and memory 0,2");
    return tid;
}
