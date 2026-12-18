#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <thread>
#include <vector>
#include <fcntl.h>
#include <sys/mman.h>
#include <stdarg.h>
#include <cerrno>
#include <cstring>
#include <cmath>
#include <sys/file.h>
#include <pthread.h>

#include "util.h"
#include "csr.h"
#include "worker.h"

int m5_sample_node = -1;

static int detect_cxl_node() {
    std::string online, cpus;
    std::ifstream nodes("/sys/devices/system/node/online");
    if (!(nodes >> online) || (online != "0-1" && online != "0-2"))
        return -1;
    const int cxl = online == "0-1" ? 1 : 2;
    for (int n = 0; n <= cxl; ++n) {
        std::ifstream file("/sys/devices/system/node/node" +
                           std::to_string(n) + "/cpulist");
        if (!std::getline(file, cpus) || (cpus.empty() != (n == cxl)))
            return -1;
    }
    return cxl;
}

void set_default_cfg(cfg_t& cfg) {
    cfg.thread_cnt = 1;
    cfg.look_back_hist = 10;
    cfg.wait_ms = 1000;
    cfg.is_test = false;
    cfg.print_list = false;
    cfg.print_counter = false;
    cfg.c2p_ratio = 0;
    cfg.is_traffic = false;
    cfg.do_dump = false;
    cfg.parsing_mode = false;
    cfg.base_freq = PFN_BASE_FREQ;
    cfg.eac_m5 = false;
    cfg.no_mig = false;
    cfg.ratio_power = 3;
    cfg.hwt_only = false;
    cfg.no_algo = false;
    cfg.is_traffic_rate = -1;
    cfg.sampling_N = 8;
	cfg.hapb_buf_vaddr = NULL;
	cfg.hapb_buf_paddr = 0;
	cfg.hapb_enabled = false;
	cfg.address_accumulate = 0;
}


int main(int argc, char **argv) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    cfg_t cfg{};
    set_default_cfg(cfg);
    int parsed = parse_arg(argc, argv, cfg);
    if (parsed)
        return parsed > 0 ? EXIT_SUCCESS : EXIT_FAILURE;
    const int cxl = detect_cxl_node();
    const char *profile = getenv("CMD_GUPS_SAMPLER");
    if (cxl < 0 || !profile || (strcmp(profile, "legacy") &&
                               strcmp(profile, "auto"))) {
        LOG_ERROR("Invalid GUPS topology or missing sampler selection\n");
        return EXIT_FAILURE;
    }
    m5_sample_node = !strcmp(profile, "legacy") ? 2 : cxl;
    LOG_INFO("GUPS sampler=%s sample_node=%d detected_cxl=%d\n",
             profile, m5_sample_node, cxl);
    // The deployed CSR map only supports this manager's PFN MMIO path.
    if (cfg.hapb_enabled || cfg.hwt_only || cfg.c2p_ratio || cfg.do_dump ||
        cfg.eac_m5 || cfg.is_test || cfg.thread_cnt != 1 || cfg.wait_ms <= 0 ||
        cfg.look_back_hist <= 0 || cfg.address_accumulate < 0 ||
        cfg.address_accumulate >= 8192 || !std::isfinite(cfg.base_freq) ||
        cfg.base_freq <= 0 || !std::isfinite(cfg.ratio_power)) {
        LOG_ERROR("Supported mode: one MMIO PFN worker, positive sleep/history, "
                  "accumulation <8192. HAPB (-H), cacheline/EAC/dump and dummy "
                  "migration modes are disabled until their hardware contracts "
                  "are implemented safely.\n");
        return EXIT_FAILURE;
    }

    // Separate from the runner's experiment lock; do not unlink this inode.
    int lock_fd = open("/run/lock/m5_manager.lock",
                       O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (lock_fd < 0 || flock(lock_fd, LOCK_EX | LOCK_NB)) {
        LOG_ERROR("Cannot acquire exclusive manager lock: %s\n", strerror(errno));
        if (lock_fd >= 0)
            close(lock_fd);
        return EXIT_FAILURE;
    }

    // All child threads inherit this mask. A sigwait thread handles termination
    // in normal context; no C++ runtime or MMIO runs in a signal handler.
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGINT);
    sigaddset(&signals, SIGTERM);
    int mask_error = pthread_sigmask(SIG_BLOCK, &signals, NULL);
    if (mask_error) {
        LOG_ERROR("Cannot block termination signals: %s\n", strerror(mask_error));
        close(lock_fd);
        return EXIT_FAILURE;
    }

    if (!prepare_manager_memory()) {
        LOG_ERROR("Cannot prepare manager memory on the requested NUMA node.\n");
        close(lock_fd);
        return EXIT_FAILURE;
    }

    uint64_t *pci_vaddr = NULL;
    int pci_fd = -1;
    int ret = init_csr(&pci_fd, &pci_vaddr);
    if (!ret)
        ret = check_mmio_tracker(pci_vaddr, true);
    if (!ret) {
        LOG_INFO("M5 mode=MMIO migration=%s policy=%s source_node=%d target_node=%d "
                 "accumulate=%d sleep_ms=%d history=%d traffic_rate=%d; "
                 "HAPB disabled, CSR9/27 not written.\n",
                 cfg.no_mig ? "disabled" : "enabled",
                 cfg.no_algo ? "fixed" : "adaptive", cxl,
                 MIGRATION_TARGET_NODE, cfg.address_accumulate, cfg.wait_ms,
                 cfg.look_back_hist, cfg.is_traffic_rate);
        ret = start_threads(cfg.thread_cnt, pci_vaddr, cfg, cxl == 2);
    }
    if (pci_vaddr && clean_csr(pci_fd, pci_vaddr))
        ret = -1;
    close(lock_fd);
    LOG_INFO("M5 exit status=%d\n", ret ? 1 : 0);
    return ret ? EXIT_FAILURE : EXIT_SUCCESS;
}
