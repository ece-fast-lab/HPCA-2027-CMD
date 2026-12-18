// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/kernel-page-flags.h>
#include <linux/mempolicy.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define PAGE_BYTES 4096U
#define SHM_BYTES (16U * PAGE_BYTES)
#define WORDS_PER_PAGE (PAGE_BYTES / sizeof(uint64_t))
#define CONTROL_NODE "/proc/cxl_migrate_node"
#define CONTROL_BATCH "/proc/cxl_migrate_batch"
#define CONTROL_OUTER "/proc/offload_migrate_batch_size"

struct counters {
    uint64_t cpu, cxl, dsa, fallback_batches, fallback_pages, errors;
};
struct writer {
    _Atomic uint64_t *data;
    uint64_t *expected;
    size_t words;
    atomic_bool stop, started;
    uint64_t updates;
};
static volatile sig_atomic_t interrupted;
static int saved_node = -1, saved_batch = -1, saved_outer = -1;
static bool controls_changed;
static bool diagnose_pfns;
static int writer_cpu;

static int pin_submission_cpu(void)
{
    cpu_set_t allowed, selected;
    int main_cpu = -1;
    if (sched_getaffinity(0, sizeof(allowed), &allowed))
        return -1;
    writer_cpu = -1;
    for (int cpu = 0; cpu < CPU_SETSIZE; cpu++) {
        if (!CPU_ISSET(cpu, &allowed))
            continue;
        if (main_cpu < 0)
            main_cpu = cpu;
        else if (writer_cpu < 0)
            writer_cpu = cpu;
    }
    if (main_cpu < 0) {
        errno = EINVAL;
        return -1;
    }
    if (writer_cpu < 0)
        writer_cpu = main_cpu;
    CPU_ZERO(&selected);
    CPU_SET(main_cpu, &selected);
    if (sched_setaffinity(0, sizeof(selected), &selected))
        return -1;
    printf("submission_cpu=%d writer_cpu=%d\n", main_cpu, writer_cpu);
    return 0;
}

static int drain_local_lru(void)
{
    /*
     * MADV_COLD drains this CPU's LRU batches before walking its range.
     * Keep this mapping unfaulted so that walk cannot queue new deactivations.
     * Applying MADV_COLD to the data itself would leave up to 30 folios in
     * the deactivate batch, temporarily !LRU and ineligible for the helper.
     */
    void *scratch = mmap(NULL, PAGE_BYTES, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (scratch == MAP_FAILED)
        return -1;
    int ret = madvise(scratch, PAGE_BYTES, MADV_COLD);
    int saved_errno = errno;
    munmap(scratch, PAGE_BYTES);
    errno = saved_errno;
    return ret;
}

static void stop_signal(int signum)
{
    interrupted = signum;
}

static int read_int(const char *path, int *value)
{
    FILE *fp = fopen(path, "r");
    if (!fp)
        return -1;
    int ok = fscanf(fp, "%d", value) == 1;
    int closed = fclose(fp);
    if (!ok || closed) {
        errno = EIO;
        return -1;
    }
    return 0;
}

static int write_int(const char *path, int value)
{
    char buf[32];
    int len = snprintf(buf, sizeof(buf), "%d\n", value);
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    ssize_t written = write(fd, buf, (size_t)len);
    int saved_errno = errno;
    int closed = close(fd);
    if (written != len) {
        errno = written < 0 ? saved_errno : EIO;
        return -1;
    }
    return closed;
}

static int check_cpu_controls(void)
{
    int value;
    if (read_int("/proc/cxl_offload_mode", &value) || value != 0 ||
        read_int("/proc/cxl_migrate_mode", &value) || value != 1 ||
        read_int(CONTROL_OUTER, &value) || value != 1) {
        fprintf(stderr, "FAIL: ordinary CPU controls must remain mode 0, migrate mode 1, outer batch 1\n");
        return -1;
    }
    return 0;
}

static int restore_controls(void)
{
    int failed = 0;
    if (!controls_changed)
        return 0;
    if (write_int(CONTROL_NODE, saved_node))
        failed = 1;
    if (write_int(CONTROL_BATCH, saved_batch))
        failed = 1;
    if (write_int(CONTROL_OUTER, saved_outer))
        failed = 1;
    if (failed)
        fprintf(stderr, "FAIL: could not restore all migration controls\n");
    return failed;
}

static int read_counters(struct counters *c)
{
    FILE *fp = fopen("/proc/migrate_copy_stats", "r");
    char key[64];
    uint64_t value;
    unsigned int seen = 0;
    if (!fp)
        return -1;
    memset(c, 0, sizeof(*c));
    while (fscanf(fp, "%63s %" SCNu64, key, &value) == 2) {
        if (!strcmp(key, "cpu_pages")) { c->cpu = value; seen |= 1; }
        else if (!strcmp(key, "cxl_pages")) { c->cxl = value; seen |= 2; }
        else if (!strcmp(key, "dsa_pages")) { c->dsa = value; seen |= 4; }
        else if (!strcmp(key, "fallback_batches")) { c->fallback_batches = value; seen |= 8; }
        else if (!strcmp(key, "fallback_pages")) { c->fallback_pages = value; seen |= 16; }
        else if (!strcmp(key, "copy_errors")) { c->errors = value; seen |= 32; }
    }
    int bad = ferror(fp) || seen != 63;
    if (fclose(fp))
        bad = 1;
    if (bad)
        errno = EIO;
    return bad ? -1 : 0;
}

static uint64_t pattern(size_t word)
{
    uint64_t x = (uint64_t)word + UINT64_C(0x9e3779b97f4a7c15);
    x = (x ^ (x >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)) * UINT64_C(0x94d049bb133111eb);
    return x ^ (x >> 31);
}

static int check_contents(_Atomic uint64_t *data, const uint64_t *expected, size_t words)
{
    for (size_t i = 0; i < words; i++) {
        uint64_t actual = atomic_load_explicit(&data[i], memory_order_relaxed);
        if (actual != expected[i]) {
            fprintf(stderr, "FAIL: page=%zu word=%zu expected=%016" PRIx64
                    " actual=%016" PRIx64 "\n", i / WORDS_PER_PAGE,
                    i % WORDS_PER_PAGE, expected[i], actual);
            return -1;
        }
    }
    return 0;
}

static int page_nodes(void **pages, int nr, int wanted, bool move)
{
    int nodes[512], status[512];
    for (int i = 0; i < nr; i++) {
        nodes[i] = wanted;
        status[i] = INT_MIN;
    }
    long result = syscall(SYS_move_pages, 0, (unsigned long)nr, pages,
                          move ? nodes : NULL, status, move ? MPOL_MF_MOVE : 0);
    if (result < 0) {
        perror(move ? "move_pages restore source" : "move_pages query");
        return -1;
    }
    for (int i = 0; i < nr; i++) {
        if (status[i] != wanted) {
            fprintf(stderr, "FAIL: page %d placement=%d, expected node=%d\n",
                    i, status[i], wanted);
            return -1;
        }
    }
    return 0;
}

static int publish_addresses(int fd, void **pages, int nr, uint64_t *shared)
{
    for (int i = 0; i < nr; i++) {
        uint64_t entry;
        off_t offset = (off_t)((uintptr_t)pages[i] / PAGE_BYTES * sizeof(entry));
        if (pread(fd, &entry, sizeof(entry), offset) != sizeof(entry)) {
            perror("read /proc/self/pagemap");
            return -1;
        }
        uint64_t pfn = entry & ((UINT64_C(1) << 55) - 1);
        if (!(entry & (UINT64_C(1) << 63)) || (entry & (UINT64_C(1) << 62)) || !pfn) {
            fprintf(stderr, "FAIL: page %d is absent/swapped or PFN unavailable; root with CAP_SYS_ADMIN required\n", i);
            return -1;
        }
        shared[i] = pfn * PAGE_BYTES;
    }
    atomic_thread_fence(memory_order_seq_cst);
    return 0;
}

static int dump_pfns(const char *stage, int pagemap_fd, void **pages, int nr)
{
    if (!diagnose_pfns)
        return 0;
    int flags_fd = open("/proc/kpageflags", O_RDONLY | O_CLOEXEC);
    int count_fd = open("/proc/kpagecount", O_RDONLY | O_CLOEXEC);
    int status[512], result = -1;
    if (flags_fd < 0 || count_fd < 0 ||
        syscall(SYS_move_pages, 0, (unsigned long)nr, pages, NULL, status, 0) < 0)
        goto out;
    for (int i = 0; i < nr; i++) {
        uint64_t entry, flags, count;
        off_t offset = (off_t)((uintptr_t)pages[i] / PAGE_BYTES * sizeof(entry));
        if (pread(pagemap_fd, &entry, sizeof(entry), offset) != sizeof(entry))
            goto out;
        uint64_t pfn = entry & ((UINT64_C(1) << 55) - 1);
        offset = (off_t)(pfn * sizeof(uint64_t));
        if (pread(flags_fd, &flags, sizeof(flags), offset) != sizeof(flags) ||
            pread(count_fd, &count, sizeof(count), offset) != sizeof(count))
            goto out;
        printf("PFN stage=%s page=%d pfn=%" PRIx64 " node=%d flags=%016" PRIx64
               " lru=%d active=%d anon=%d locked=%d compound=%d mapcount=%" PRIu64 "\n",
               stage, i, pfn, status[i], flags,
               !!(flags & (UINT64_C(1) << KPF_LRU)),
               !!(flags & (UINT64_C(1) << KPF_ACTIVE)),
               !!(flags & (UINT64_C(1) << KPF_ANON)),
               !!(flags & (UINT64_C(1) << KPF_LOCKED)),
               !!(flags & ((UINT64_C(1) << KPF_COMPOUND_HEAD) |
                            (UINT64_C(1) << KPF_COMPOUND_TAIL))), count);
    }
    fflush(stdout);
    result = 0;
out:
    if (result)
        perror("read PFN diagnostics");
    if (flags_fd >= 0)
        close(flags_fd);
    if (count_fd >= 0)
        close(count_fd);
    return result;
}

static void *write_pages(void *arg)
{
    struct writer *w = arg;
    while (!atomic_load_explicit(&w->stop, memory_order_relaxed) && !interrupted) {
        for (size_t i = 0; i < w->words; i++) {
            atomic_fetch_add_explicit(&w->data[i], 1, memory_order_relaxed);
            /* Independent oracle: never derive expectations from copied data. */
            w->expected[i]++;
            w->updates++;
            if (!i)
                atomic_store_explicit(&w->started, true, memory_order_release);
        }
    }
    return NULL;
}

static int run_phase(const char *name, int nr, void **pages, int pagemap_fd,
                     uint64_t *shared, _Atomic uint64_t *data,
                     uint64_t *expected, bool concurrent, int copy_mode)
{
    struct counters before, after;
    struct writer w = { .data = data, .expected = expected,
                        .words = (size_t)nr * WORDS_PER_PAGE };
    pthread_t tid;
    bool running = false;
    int result = -1;
    atomic_init(&w.stop, false);
    atomic_init(&w.started, false);
    if (copy_mode == 0 && check_cpu_controls())
        goto out;
    /* The pinned submission thread drains its own pending folio batches. */
    if (drain_local_lru()) {
        perror("drain local LRU before PFN submission");
        goto out;
    }
    if (page_nodes(pages, nr, 2, false) ||
        check_contents(data, expected, w.words) ||
        publish_addresses(pagemap_fd, pages, nr, shared))
        goto out;
    if (read_counters(&before)) {
        perror("read copy counters before migration");
        goto out;
    }
    if (concurrent) {
        pthread_attr_t attr;
        cpu_set_t selected;
        int error = pthread_attr_init(&attr);
        if (error) {
            fprintf(stderr, "pthread_attr_init: %s\n", strerror(error));
            goto out;
        }
        CPU_ZERO(&selected);
        CPU_SET(writer_cpu, &selected);
        error = pthread_attr_setaffinity_np(&attr, sizeof(selected), &selected);
        if (!error)
            error = pthread_create(&tid, &attr, write_pages, &w);
        pthread_attr_destroy(&attr);
        if (error) {
            fprintf(stderr, "pthread_create: %s\n", strerror(error));
            goto out;
        }
        running = true;
        while (!atomic_load_explicit(&w.started, memory_order_acquire) && !interrupted)
            sched_yield();
    }
    if (interrupted)
        goto out;
    if (dump_pfns("before", pagemap_fd, pages, nr))
        goto out;
    if (write_int("/proc/cxl_migrate_pfn_cnt", nr)) {
        perror("trigger helper migration");
        goto out;
    }
    if (running) {
        atomic_store_explicit(&w.stop, true, memory_order_relaxed);
        pthread_join(tid, NULL);
        running = false;
    }
    if (read_counters(&after)) {
        perror("read copy counters after migration");
        goto out;
    }
    if (copy_mode == 0 && check_cpu_controls())
        goto out;
    if (dump_pfns("after", pagemap_fd, pages, nr) ||
        check_contents(data, expected, w.words) ||
        page_nodes(pages, nr, 0, false))
        goto out;
    uint64_t selected_before = copy_mode == 0 ? before.cpu : copy_mode == 82 ? before.cxl : before.dsa;
    uint64_t selected_after = copy_mode == 0 ? after.cpu : copy_mode == 82 ? after.cxl : after.dsa;
    /* Ordinary mode-0 migration bypasses the generic copy-provider counters.
     * Contents and placement above prove CPU promotion; zero provider activity
     * proves that the DSA/CXL pipeline was not silently selected instead.
     */
    uint64_t expected_delta = copy_mode == 0 ? 0 : (uint64_t)nr;
    if (selected_after < selected_before || selected_after - selected_before != expected_delta ||
        after.cpu != before.cpu ||
        (copy_mode != 82 && after.cxl != before.cxl) ||
        ((copy_mode == 0 || copy_mode == 82) && after.dsa != before.dsa) ||
        after.errors != before.errors || after.fallback_pages != before.fallback_pages ||
        after.fallback_batches != before.fallback_batches) {
        fprintf(stderr, "FAIL: unexpected counters: dsa=%" PRIu64 "->%" PRIu64
                " cpu=%" PRIu64 "->%" PRIu64 " cxl=%" PRIu64 "->%" PRIu64
                " fallback_pages=%" PRIu64 "->%" PRIu64 " errors=%" PRIu64 "->%" PRIu64 "\n",
                before.dsa, after.dsa, before.cpu, after.cpu, before.cxl, after.cxl,
                before.fallback_pages, after.fallback_pages, before.errors, after.errors);
        goto out;
    }
    printf("PASS phase=%s batch=%d pages=%d selected_delta=%" PRIu64
           " writer_updates=%" PRIu64 " source=2 target=0 copy_backend=%s"
           " verified_promoted_pages=%d counter_scope=%s\n",
           name, nr, nr, selected_after - selected_before, w.updates,
           copy_mode == 0 ? "cpu" : copy_mode == 82 ? "cxl" : "dsa", nr,
           copy_mode == 0 ? "ordinary_cpu_not_counted" : "copy_provider");
    result = 0;
out:
    if (running) {
        atomic_store_explicit(&w.stop, true, memory_order_relaxed);
        pthread_join(tid, NULL);
    }
    return result;
}

static int lock_file(const char *path)
{
    int fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0)
        return -1;
    if (flock(fd, LOCK_EX | LOCK_NB)) {
        int saved_errno = errno;
        close(fd);
        errno = saved_errno;
        return -1;
    }
    return fd;
}

static void usage(FILE *out, const char *name)
{
    fprintf(out, "Usage: %s --tracker-disabled [--batch-size 1|64|256|512] [--mode 0|4|82|84]\n"
            "       [--concurrent-writer] [--rounds 1..10] [--timeout 1..30]\n"
            "       [--diagnose-pfns]\n"
            "Requires root, idle tracker/HAPB, requested copy mode (default 84); DSA modes require chunk 32, helper loaded.\n"
            "CPU mode 0 requires batch 1; modes 4/82/84 require batch 64, 256, or 512.\n"
            "Ordinary CPU copies are verified by contents/placement; their generic copy-counter delta must remain zero.\n"
            "Each round tests static data, then optional concurrent writes.\n"
            "No hardware registers are accessed. Signals stop between kernel calls;\n"
            "the deadline cannot interrupt a stuck kernel/DMA operation safely.\n", name);
}

static int number(const char *text)
{
    char *end;
    errno = 0;
    long value = strtol(text, &end, 10);
    if (errno || !*text || *end || value < 1 || value > INT_MAX)
        return -1;
    return (int)value;
}

int main(int argc, char **argv)
{
    int nr = 64, rounds = 1, timeout = 30, copy_mode = 84;
    bool tracker_disabled = false, concurrent = false;
    const struct option options[] = {
        { "batch-size", required_argument, NULL, 'b' },
        { "mode", required_argument, NULL, 'm' },
        { "rounds", required_argument, NULL, 'r' },
        { "timeout", required_argument, NULL, 't' },
        { "tracker-disabled", no_argument, NULL, 'i' },
        { "concurrent-writer", no_argument, NULL, 'w' },
        { "diagnose-pfns", no_argument, NULL, 'd' },
        { "help", no_argument, NULL, 'h' },
        { NULL, 0, NULL, 0 }
    };
    int option;
    while ((option = getopt_long(argc, argv, "", options, NULL)) != -1) {
        switch (option) {
        case 'b': nr = number(optarg); break;
        case 'm': copy_mode = !strcmp(optarg, "0") ? 0 : number(optarg); break;
        case 'r': rounds = number(optarg); break;
        case 't': timeout = number(optarg); break;
        case 'i': tracker_disabled = true; break;
        case 'w': concurrent = true; break;
        case 'd': diagnose_pfns = true; break;
        case 'h': usage(stdout, argv[0]); return 0;
        default: usage(stderr, argv[0]); return 2;
        }
    }
    if (optind != argc || !tracker_disabled ||
        (copy_mode == 0 ? nr != 1 : (nr != 64 && nr != 256 && nr != 512)) ||
        rounds < 1 || rounds > 10 || timeout < 1 || timeout > 30 ||
        (copy_mode != 0 && copy_mode != 4 && copy_mode != 82 && copy_mode != 84)) {
        usage(stderr, argv[0]);
        return 2;
    }
    if (geteuid() || sysconf(_SC_PAGESIZE) != PAGE_BYTES) {
        fprintf(stderr, "Root and 4 KiB base pages are required\n");
        return 2;
    }
    if (pin_submission_cpu()) {
        perror("pin submission thread to one allowed CPU");
        return 1;
    }
    int result = 1, experiment_lock = -1, manager_lock = -1;
    int shm_fd = -1, pagemap_fd = -1;
    size_t bytes = (size_t)nr * PAGE_BYTES, words = bytes / sizeof(uint64_t);
    _Atomic uint64_t *data = MAP_FAILED;
    uint64_t *shared = MAP_FAILED, *expected = NULL;
    void *pages[512];
    int mode, chunk;
    struct sigaction action = { .sa_handler = stop_signal };
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    sigaction(SIGALRM, &action, NULL);
    alarm((unsigned int)timeout);
    experiment_lock = lock_file("/run/lock/page_mig_testing.lock");
    manager_lock = lock_file("/run/lock/m5_manager.lock");
    if (experiment_lock < 0 || manager_lock < 0) {
        perror("acquire exclusive experiment/manager locks");
        goto out;
    }
    if (read_int("/proc/cxl_offload_mode", &mode) || mode != copy_mode ||
        read_int("/proc/cxl_migrate_mode", &mode) || mode != 1 ||
        ((copy_mode == 4 || copy_mode == 84) &&
         (read_int("/sys/module/idxd_migrate/parameters/chunk_pages", &chunk) || chunk != 32))) {
        fprintf(stderr, "Require cxl_offload_mode=%d, cxl_migrate_mode=1; DSA modes additionally require chunk_pages=32\n", copy_mode);
        goto out;
    }
    if (read_int(CONTROL_NODE, &saved_node) || read_int(CONTROL_BATCH, &saved_batch) ||
        read_int(CONTROL_OUTER, &saved_outer)) {
        perror("read migration controls");
        goto out;
    }
    if (copy_mode == 0 && saved_outer != 1) {
        fprintf(stderr, "CPU mode 0 requires outer batch 1 to be configured before this check\n");
        goto out;
    }
    controls_changed = true;
    if (write_int(CONTROL_NODE, 0) || write_int(CONTROL_BATCH, nr) ||
        write_int(CONTROL_OUTER, nr)) {
        perror("set migration controls");
        goto out;
    }
    shm_fd = open("/proc/pfn_shm", O_RDWR | O_CLOEXEC);
    pagemap_fd = open("/proc/self/pagemap", O_RDONLY | O_CLOEXEC);
    if (shm_fd < 0 || pagemap_fd < 0) {
        perror("open helper/pagemap");
        goto out;
    }
    shared = mmap(NULL, SHM_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, shm_fd, 0);
    data = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    expected = calloc(words, sizeof(*expected));
    if (shared == MAP_FAILED || data == MAP_FAILED || !expected) {
        perror("allocate/map test memory");
        goto out;
    }
    if (!atomic_is_lock_free(data)) {
        fprintf(stderr, "64-bit atomics must be lock-free\n");
        goto out;
    }
    unsigned long node_mask = 1UL << 2;
    if (madvise(data, bytes, MADV_NOHUGEPAGE) ||
        syscall(SYS_mbind, data, bytes, MPOL_BIND, &node_mask,
                sizeof(node_mask) * CHAR_BIT, 0)) {
        perror("bind base pages to node 2");
        goto out;
    }
    for (size_t i = 0; i < words; i++) {
        expected[i] = pattern(i);
        atomic_init(&data[i], expected[i]);
    }
    for (int i = 0; i < nr; i++)
        pages[i] = (char *)data + (size_t)i * PAGE_BYTES;
    for (int round = 0; round < rounds && !interrupted; round++) {
        if (round && page_nodes(pages, nr, 2, true))
            goto out;
        printf("round=%d/%d batch=%d\n", round + 1, rounds, nr);
        if (run_phase("static", nr, pages, pagemap_fd, shared, data, expected, false, copy_mode))
            goto out;
        if (concurrent) {
            if (page_nodes(pages, nr, 2, true) ||
                run_phase("concurrent", nr, pages, pagemap_fd, shared, data, expected, true, copy_mode))
                goto out;
        }
    }
    if (!interrupted)
        result = 0;
out:
    if (interrupted) {
        fprintf(stderr, "FAIL: stopped by signal %d (deadline or cancellation)\n", interrupted);
        result = 1;
    }
    if (data != MAP_FAILED)
        munmap(data, bytes);
    if (shared != MAP_FAILED)
        munmap(shared, SHM_BYTES);
    free(expected);
    if (shm_fd >= 0)
        close(shm_fd);
    if (pagemap_fd >= 0)
        close(pagemap_fd);
    if (restore_controls())
        result = 1;
    if (manager_lock >= 0)
        close(manager_lock);
    if (experiment_lock >= 0)
        close(experiment_lock);
    alarm(0);
    return result;
}
