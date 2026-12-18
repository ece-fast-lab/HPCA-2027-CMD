/* Direct SPR4 Type2 copy test for the dsa-baseline proc ABI. The setup
 * entry point holds both experiment locks and disables kernel copy submissions.
 * The kernel owns these buffers across process exit, including on timeout.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <emmintrin.h>

enum { PAGE = 4096, MAX_PAGES = 512, GROUP = 32, DATA_PAGES = 1024 };
struct buffer {
    uint64_t pa;
    size_t bytes;
    void *va;
};

static void fail(const char *message)
{
    fprintf(stderr, "%s\n", message);
    exit(EXIT_FAILURE);
}

static struct buffer map_buffer(const char *path, size_t bytes)
{
    struct buffer buf = { .bytes = bytes };
    int fd = open(path, O_RDWR | O_CLOEXEC);
    if (fd == -1 || read(fd, &buf.pa, sizeof(buf.pa)) != sizeof(buf.pa)) {
        fprintf(stderr, "Cannot read kernel buffer %s\n", path);
        exit(EXIT_FAILURE);
    }
    if (!buf.pa || buf.pa % PAGE || buf.pa > (UINT64_C(1) << 44) - bytes)
        fail("Unrepresentable or unaligned kernel buffer address");
    buf.va = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (buf.va == MAP_FAILED) {
        perror(path);
        exit(EXIT_FAILURE);
    }
    close(fd);
    return buf;
}

/* Batch-specific values expose both stale copies and wrong source pages. */
static uint32_t pattern(unsigned int pages, size_t word)
{
    return (UINT32_C(0xdeadbeef) + (uint32_t)word) ^ (pages * UINT32_C(0x9e3779b9));
}

static void prepare_pairs(uint64_t *pairs, unsigned int pages, uint64_t src_pa, uint64_t dst_pa)
{
    memset(pairs, 0, PAGE);
    for (unsigned int i = 0; i < pages; i++)
        pairs[i] = (((dst_pa / PAGE) + i) << 32) | ((src_pa / PAGE) + i);
    /* Same redistribution as the kernel's set_remain_pairs(). Each final
     * group needs four live pairs. Zero slots are ignored by both channels. */
    unsigned int slots = pages;
    while (slots % GROUP && slots % GROUP < 4) {
        pairs[slots] = pairs[slots - 4];
        pairs[slots - 4] = 0;
        slots++;
    }
}

static double seconds(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
        fail("Cannot read monotonic clock");
    return (double)ts.tv_sec + ts.tv_nsec * 1e-9;
}

static void test_copy(unsigned int pages, struct buffer src, struct buffer dst,
                      struct buffer pair, struct buffer hint, volatile const uint64_t *csr)
{
    volatile uint32_t *doorbell = hint.va;
    volatile uint32_t *source = src.va, *dest = dst.va;
    const size_t words = pages * PAGE / sizeof(*dest);
    const size_t checked = MAX_PAGES * PAGE / sizeof(*dest);
    const unsigned int groups = (pages + GROUP - 1) / GROUP;
    uint32_t issued = *doorbell;
    if (csr[24] || csr[8] || csr[9] || csr[27] || csr[60] & (1ULL << 31) ||
        csr[25] != pair.pa || csr[65] != hint.pa || csr[35] != issued)
        fail("Type2 engine is busy or its guarded configuration changed");
    if (UINT32_MAX - issued < groups)
        fail("Type2 completion counter would wrap");
    for (size_t i = 0; i < checked; i++) {
        source[i] = pattern(pages, i);
        dest[i] = ~pattern(pages, i);
    }
    prepare_pairs(pair.va, pages, src.pa, dst.pa);
    _mm_sfence();  /* Publish the page contents and pair list before the UC doorbell. */
    const uint32_t target = issued + groups;
    double deadline = seconds() + 5.0;
    *doorbell = target;
    uint64_t done;
    while ((done = csr[35]) != target) {
        if (done < issued || done > target || seconds() >= deadline) {
            fprintf(stderr, "Unconfirmed copy: pages=%u issued=%u target=%u CSR35=%" PRIu64 "\n",
                    pages, issued, target, done);
            exit(EXIT_FAILURE);
        }
        _mm_pause();
    }
    _mm_lfence();
    for (size_t i = 0; i < checked; i++) {
        uint32_t expected = i < words ? pattern(pages, i) : ~pattern(pages, i);
        uint32_t observed = dest[i];
        if (observed != expected) {
            fprintf(stderr, "Data mismatch: pages=%u page=%zu word=%zu got=%08x expected=%08x\n",
                    pages, i * sizeof(*dest) / PAGE, i, observed, expected);
            exit(EXIT_FAILURE);
        }
    }
    printf("PASS pages=%u groups=%u CSR35=%u copied_bytes=%zu\n",
           pages, groups, target, words * sizeof(*dest));
}

int main(int argc, char **argv)
{
    if (argc != 3) fail("Use scripts/setup/diagnostics/test_type2_page_copy.sh");
    char *end;
    long first = strtol(argv[1], &end, 10);
    if (*end || first < 4 || first > MAX_PAGES) fail("Expected 4..512 pages");
    long last = strtol(argv[2], &end, 10);
    if (*end || last < first || last > MAX_PAGES) fail("Invalid final batch");
    if (geteuid() || sysconf(_SC_PAGESIZE) != PAGE) fail("Requires root and 4 KiB pages");

    FILE *selector = fopen("/proc/cxl_offload_mode", "r");
    int mode;
    if (!selector || fscanf(selector, "%d", &mode) != 1 || mode != 0)
        fail("The setup wrapper must first quiesce the kernel copy backend");
    fclose(selector);
    int fd = open("/sys/bus/pci/devices/0000:43:00.1/resource2", O_RDONLY | O_CLOEXEC);
    if (fd == -1) fail("Cannot open Type2 BAR");
    volatile const uint64_t *csr = mmap(NULL, PAGE, PROT_READ, MAP_SHARED, fd, 0);
    if (csr == MAP_FAILED) fail("Cannot map Type2 BAR");
    close(fd);
    struct buffer src = map_buffer("/proc/hppb_cxl_buf", DATA_PAGES * PAGE);
    struct buffer dst = map_buffer("/proc/hppb_host_buf", DATA_PAGES * PAGE);
    struct buffer pair = map_buffer("/proc/hppb_dst_addr_buf", PAGE);
    struct buffer hint = map_buffer("/proc/hint_buf", 2 * PAGE);
    struct buffer buffers[] = {src, dst, pair, hint};
    for (size_t i = 0; i < 4; i++)
        for (size_t j = i + 1; j < 4; j++)
            if (buffers[i].pa < buffers[j].pa + buffers[j].bytes &&
                buffers[j].pa < buffers[i].pa + buffers[i].bytes)
                fail("Unexpected overlapping kernel buffers");
    for (long pages = first; pages <= last; pages++)
        test_copy((unsigned int)pages, src, dst, pair, hint, csr);
    return EXIT_SUCCESS;
}
