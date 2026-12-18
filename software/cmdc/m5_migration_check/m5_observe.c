// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include <errno.h>
#include <getopt.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/mempolicy.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define PAGE_BYTES 4096UL
#define WORDS_PER_LINE 8UL
#define GATE_SECONDS 15
static volatile sig_atomic_t stopped;

static void stop_signal(int signum)
{
    stopped = signum;
}

static double now(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) {
        perror("clock_gettime");
        abort();
    }
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static uint64_t pattern(size_t word)
{
    uint64_t x = (uint64_t)word + UINT64_C(0x9e3779b97f4a7c15);
    x = (x ^ (x >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)) * UINT64_C(0x94d049bb133111eb);
    return x ^ (x >> 31);
}

static int check_word(volatile const uint64_t *data, size_t word)
{
    uint64_t actual = data[word], expected = pattern(word);
    if (actual == expected)
        return 0;
    fprintf(stderr, "FAIL contents page=%zu word=%zu expected=%016" PRIx64
            " actual=%016" PRIx64 "\n", word / (PAGE_BYTES / 8),
            word % (PAGE_BYTES / 8), expected, actual);
    return -1;
}

static int placement(void *data, size_t bytes, bool initial,
                     size_t *node0, size_t *node2)
{
    void *pages[256];
    int status[256];
    *node0 = *node2 = 0;
    size_t nr_pages = bytes / PAGE_BYTES;
    for (size_t first = 0; first < nr_pages; first += 256) {
        size_t count = nr_pages - first;
        if (count > 256)
            count = 256;
        for (size_t i = 0; i < count; i++) {
            pages[i] = (char *)data + (first + i) * PAGE_BYTES;
            status[i] = INT_MIN;
        }
        if (syscall(SYS_move_pages, 0, count, pages, NULL, status, 0) < 0) {
            perror("move_pages placement query");
            return -1;
        }
        for (size_t i = 0; i < count; i++) {
            if (status[i] == 0)
                (*node0)++;
            else if (status[i] == 2)
                (*node2)++;
            else {
                fprintf(stderr, "FAIL placement page=%zu status=%d\n", first + i, status[i]);
                return -1;
            }
        }
    }
    if (initial && *node2 != nr_pages) {
        fprintf(stderr, "FAIL initial placement node0=%zu node2=%zu total=%zu\n",
                *node0, *node2, nr_pages);
        return -1;
    }
    return 0;
}

static bool gate_exists(const char *path)
{
    struct stat st;
    return !lstat(path, &st) && S_ISREG(st.st_mode);
}

static int wait_start(const char *path)
{
    double deadline = now() + GATE_SECONDS;
    const struct timespec pause = { .tv_nsec = 10000000 };
    while (!gate_exists(path)) {
        if (stopped || now() >= deadline) {
            fprintf(stderr, "FAIL start gate timed out or interrupted\n");
            return -1;
        }
        nanosleep(&pause, NULL);
    }
    return 0;
}

static int wait_release(const char *path)
{
    double deadline = now() + GATE_SECONDS;
    const struct timespec pause = { .tv_nsec = 10000000 };
    bool late = false;
    while (!gate_exists(path)) {
        if (!late && now() >= deadline) {
            fprintf(stderr, "HOLDING_FOR_RELEASE: supervisor must stop/join manager before creating %s; no further workload reads\n", path);
            late = true;
        }
        /* Even cancellation must not release pages under a live manager. */
        nanosleep(&pause, NULL);
    }
    return late ? -1 : 0;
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

static void usage(FILE *out, const char *name)
{
    fprintf(out, "Usage: %s --expect-no-migration|--expect-promotion\n"
            "       [--megabytes 128..1024] [--seconds 1..30]\n"
            "       [--start-file PATH --release-file PATH]\n"
            "Promotion requires both gate files, initially absent. Supervisor:\n"
            "wait READY, start manager, create start; wait HOT_DONE, stop/join\n"
            "manager, create release. Release must acknowledge quiescence.\n"
            "Timeout/signals stop reads but retain pages until release.\n"
            "No migration controls, hardware registers, or process signals written.\n", name);
}

int main(int argc, char **argv)
{
    int megabytes = 128, seconds = 10, expectation = 0;
    const char *start_file = NULL, *release_file = NULL;
    const struct option options[] = {
        { "megabytes", required_argument, NULL, 'm' },
        { "seconds", required_argument, NULL, 's' },
        { "expect-no-migration", no_argument, NULL, 'n' },
        { "expect-promotion", no_argument, NULL, 'p' },
        { "start-file", required_argument, NULL, 'a' },
        { "release-file", required_argument, NULL, 'r' },
        { "help", no_argument, NULL, 'h' },
        { NULL, 0, NULL, 0 }
    };
    int option;
    while ((option = getopt_long(argc, argv, "", options, NULL)) != -1) {
        switch (option) {
        case 'm': megabytes = number(optarg); break;
        case 's': seconds = number(optarg); break;
        case 'n': expectation |= 1; break;
        case 'p': expectation |= 2; break;
        case 'a': start_file = optarg; break;
        case 'r': release_file = optarg; break;
        case 'h': usage(stdout, argv[0]); return 0;
        default: usage(stderr, argv[0]); return 2;
        }
    }
    if (optind != argc || (expectation != 1 && expectation != 2) ||
        megabytes < 128 || megabytes > 1024 || seconds < 1 || seconds > 30 ||
        !!start_file != !!release_file || (expectation == 2 && !release_file) ||
        (start_file && (!strcmp(start_file, release_file) ||
                        gate_exists(start_file) || gate_exists(release_file)))) {
        usage(stderr, argv[0]);
        return 2;
    }
    if (sysconf(_SC_PAGESIZE) != PAGE_BYTES) {
        fprintf(stderr, "FAIL: 4 KiB base pages required\n");
        return 2;
    }
    struct sigaction action = { .sa_handler = stop_signal };
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    size_t bytes = (size_t)megabytes << 20, words = bytes / sizeof(uint64_t);
    uint64_t *data = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    int result = 1;
    size_t node0 = 0, node2 = 0;
    uint64_t reads = 0, sweeps = 0;
    if (data == MAP_FAILED) {
        perror("mmap observer memory");
        return 1;
    }
    unsigned long node_mask = 1UL << 2;
    if (madvise(data, bytes, MADV_NOHUGEPAGE) ||
        syscall(SYS_mbind, data, bytes, MPOL_BIND, &node_mask,
                sizeof(node_mask) * CHAR_BIT, 0)) {
        perror("bind observer base pages to node 2");
        goto out;
    }
    for (size_t i = 0; i < words; i++) {
        data[i] = pattern(i);
        if (!(i % 131072) && stopped)
            goto out;
    }
    if (madvise(data, bytes, MADV_COLD) || placement(data, bytes, true, &node0, &node2)) {
        fprintf(stderr, "FAIL: observer initialization/placement\n");
        goto out;
    }
    printf("READY pid=%ld megabytes=%d seconds=%d pages=%zu node2=%zu\n",
           (long)getpid(), megabytes, seconds, bytes / PAGE_BYTES, node2);
    fflush(stdout);
    if (start_file && wait_start(start_file))
        goto quiesce;
    double deadline = now() + seconds;
    bool finished = false;
    while (!finished && !stopped) {
        for (size_t i = 0; i < words; i += WORDS_PER_LINE) {
            if (check_word(data, i))
                goto quiesce;
            reads++;
            if (!(i % 8192) && (stopped || now() >= deadline)) {
                finished = true;
                break;
            }
        }
        if (!finished)
            sweeps++;
    }
    if (!stopped && sweeps)
        result = 0;
quiesce:
    printf("HOT_DONE pid=%ld reads=%" PRIu64 " full_sweeps=%" PRIu64 " read_status=%s\n",
           (long)getpid(), reads, sweeps, result ? "FAIL" : "OK");
    fflush(stdout);
    if (release_file && wait_release(release_file))
        result = 1;
    if (stopped) {
        fprintf(stderr, "FAIL: interrupted by signal %d\n", stopped);
        result = 1;
    }
    /* Supervisor has acknowledged manager exit before this final snapshot. */
    for (size_t i = 0; i < words; i++) {
        if (check_word(data, i)) {
            result = 1;
            break;
        }
    }
    if (placement(data, bytes, false, &node0, &node2))
        result = 1;
    else if ((expectation == 1 && node0) || (expectation == 2 && !node0)) {
        fprintf(stderr, "FAIL: promotion expectation unmet, node0=%zu node2=%zu\n", node0, node2);
        result = 1;
    }
    printf("%s observer expect=%s pages=%zu node0=%zu node2=%zu reads=%" PRIu64
           " full_sweeps=%" PRIu64 " contents=%s\n", result ? "FAIL" : "PASS",
           expectation == 1 ? "no-migration" : "promotion", bytes / PAGE_BYTES,
           node0, node2, reads, sweeps, result ? "see-status" : "verified");
    fflush(stdout);
out:
    munmap(data, bytes);
    return result;
}
