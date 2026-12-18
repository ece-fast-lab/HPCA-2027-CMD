#define _GNU_SOURCE
#include <fcntl.h>
#include <errno.h>
#include <float.h>
#include <immintrin.h>
#include <limits.h>
#include <math.h>
#include <numa.h>
#include <numaif.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <time.h>
#include <stdlib.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/time.h>
#include <unistd.h>

#define LOG_INTERVAL_MS 1000
#define MAX_THREADS 32

#define LOCAL_NUMA 1
#define REMOTE_NUMA 0

#define WSS (12ULL * 1024 * 1024 * 1024) // 12G
#define HOTSS (6UL * 1024 * 1024 * 1024) // 6G
#define HOT_ACCESS_PCT 100

// #define WSS 103079215104ULL
// #define WSS 77309411328ULL
// #define WSS 1073741824ULL
// #define WSS 21474836480ULL
// #define HOTSS 25769803776ULL
// #define HOTSS 21474836480ULL
// #define HOTSS 1073741824ULL
// #define WSS 2147483648ULL
// #define HOTSS 1073741824ULL
// #define CHUNK_SIZE 4096
// #define CL_PER_CHUNK 64

// int TSC_ratio;
// uint64_t begin_ts;

size_t pg_size;

static inline __attribute__((always_inline)) unsigned long rdtsc() {
  unsigned long a, d;

  __asm__ volatile("rdtsc" : "=a"(a), "=d"(d));

  return (a | (d << 32));
}

static inline __attribute__((always_inline)) unsigned long rdtscp() {
  unsigned long a, d, c;

  __asm__ volatile("rdtscp" : "=a"(a), "=d"(d), "=c"(c));

  return (a | (d << 32));
}

typedef struct {
  int thread_id;
  size_t buf_size;
  size_t hot_size;
  _Atomic uint64_t *count_ptr;
  int manual_placement;
  size_t local_hot_pages;
  int reset_mbind;
  size_t local_free;
  _Atomic int move_hotset;
  _Atomic int finish;
} ThreadArgs;

#define MAP_HUGE_1GB (30 << MAP_HUGE_SHIFT)

_Atomic int g_move_hotset;

/* The controller queries locations only. No page addresses enter the hot loop.
 * Within each worker and each region the same 256 strata are sampled every
 * second. A 384 MiB region has 384 pages per stratum on this host. */
#define PROBES 256
#define WARMUP 30
static _Atomic(char *) bases[MAX_THREADS];
static void *probe_addrs[2][MAX_THREADS * PROBES];
static int locations[MAX_THREADS * PROBES];
static int cxl_node = 1;

static int prepare_probes(ThreadArgs *args, int n) {
  for (int i = 0; i < n; ++i) {
    char *base = atomic_load(&bases[i]);
    if (!base) return -1;
    size_t stride = args[i].hot_size / (PROBES * 4096UL);
    for (int region = 1; region <= 2; ++region) {
      char *start = base + args[i].buf_size - region * args[i].hot_size;
      uint64_t seed = 0x51becc5235ULL + 47*i + region;
      for (int j = 0; j < PROBES; ++j) {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        probe_addrs[region-1][i*PROBES+j] =
            start + (j * stride + seed % stride) * 4096UL;
      }
    }
  }
  return 0;
}

static long long nanos(struct timespec t) {
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}

/* Never exit or release worker memory on query errors while tracking is on.
 * The runner validates coverage after the ordinary hold and manager drain. */
static void residency(int sample, int region, int n, int ready) {
  struct timespec a, b;
  int dram = 0, cxl = 0, err = 0;
  int count = n * PROBES;
  clock_gettime(CLOCK_MONOTONIC, &a);
  if (!ready) err = EINVAL;
  else if (move_pages(0, count, probe_addrs[region-1], NULL, locations, 0) < 0)
    err = errno;
  else {
    for (int j = 0; j < count; ++j) {
      dram += locations[j] == 0;
      cxl += locations[j] == cxl_node;
      if (cxl_node == 2 && locations[j] > 0 && locations[j] != cxl_node) {
        /* Keep the array mapped while the supervisor drains the tracker. */
        fprintf(stderr, "placement_error sample=%d region=%d node=%d probe=%d\n",
                sample, region, locations[j], j);
        if (getenv("CMD_AE_GUPS_HOLD"))
          raise(SIGSTOP);
        return;
      }
    }
  }
  clock_gettime(CLOCK_MONOTONIC, &b);
  printf("probe=%d region=%d dram=%d cxl=%d unknown=%d errno=%d cost_ns=%lld mono_ns=%lld\n",
         sample, region, dram, cxl, count-dram-cxl, err, nanos(b)-nanos(a), nanos(b));
}

void *thread_function(void *arg) {
  ThreadArgs *args = (ThreadArgs *)arg;
  // char *a = (char *)malloc(args->buf_size);
  int mmap_flags = MAP_PRIVATE | MAP_ANONYMOUS;
  if (getenv("GUPS_HUGEPAGES") != NULL) {
    mmap_flags |= MAP_HUGETLB;
  }
  if (getenv("GUPS_HUGEPAGES_1GB") != NULL) {
    mmap_flags |= MAP_HUGETLB;
    mmap_flags |= MAP_HUGE_1GB;
  }
  char *a = mmap(0, args->buf_size, PROT_READ | PROT_WRITE, mmap_flags, -1, 0);
  if (a == MAP_FAILED) {
    perror("mmap");
    exit(EXIT_FAILURE);
  }

  uint64_t cur_ts = 0, prev_ts = 0;
  cur_ts = rdtscp();
  prev_ts = cur_ts;

  if (args->manual_placement) {
    unsigned long local_nodemask = (1UL << LOCAL_NUMA);
    unsigned long remote_nodemask = (1UL << REMOTE_NUMA);

    // New manual placement mechanism

    // Set mbind policy for hot set
    if (args->local_hot_pages > 0) {
      if (mbind(a + args->buf_size - args->hot_size,
                args->local_hot_pages * pg_size, MPOL_BIND, &local_nodemask,
                sizeof(local_nodemask) * 8, MPOL_MF_STRICT) != 0) {
        fprintf(stderr, "second mbind failed\n");
        return NULL;
      }
    }
    if (mbind(a + args->buf_size - args->hot_size +
                  args->local_hot_pages * pg_size,
              args->hot_size - args->local_hot_pages * pg_size, MPOL_BIND,
              &remote_nodemask, sizeof(remote_nodemask) * 8,
              MPOL_MF_STRICT) != 0) {
      fprintf(stderr, "third mbind failed\n");
      return NULL;
    }

    // Set mbind policy for cold set
    size_t cold_in_local = args->local_free - args->hot_size;
    if (cold_in_local > args->buf_size - args->hot_size) {
      cold_in_local = args->buf_size - args->hot_size;
    }
    // printf("fourth mbind, cold_in_local: %lu\n", cold_in_local);
    if (cold_in_local > 0 &&
        mbind(a, cold_in_local, MPOL_BIND, &local_nodemask,
              sizeof(local_nodemask) * 8, MPOL_MF_STRICT) != 0) {
      fprintf(stderr, "fourth mbind failed\n");
      return NULL;
    }
    if (cold_in_local < args->buf_size - args->hot_size &&
        mbind(a + cold_in_local,
              args->buf_size - args->hot_size - cold_in_local, MPOL_BIND,
              &remote_nodemask, sizeof(remote_nodemask) * 8,
              MPOL_MF_STRICT) != 0) {
      fprintf(stderr, "fifth mbind failed\n");
      return NULL;
    }

    // Old manual placement mechanism
    // if(mbind(a, args->buf_size - args->hot_size, MPOL_BIND, &remote_nodemask,
    // sizeof(remote_nodemask)*8, MPOL_MF_STRICT) != 0) {
    //     fprintf(stderr, "first mbind failed\n");
    //     return NULL;
    //}
    // Setting mbind policy only for hot set. cold set will be allocated in
    // remaining space if(args->local_hot_pages > 0){
    //     if(mbind(a + args->buf_size - args->hot_size,
    //     args->local_hot_pages*pg_size, MPOL_BIND, &local_nodemask,
    //     sizeof(local_nodemask)*8, MPOL_MF_STRICT) != 0) {
    //         fprintf(stderr, "second mbind failed\n");
    //         return NULL;
    //     }
    // }
    // if(mbind(a + args->buf_size - args->hot_size +
    // args->local_hot_pages*pg_size, args->hot_size -
    // args->local_hot_pages*pg_size, MPOL_BIND, &remote_nodemask,
    // sizeof(remote_nodemask)*8, MPOL_MF_STRICT) != 0) {
    //     fprintf(stderr, "third mbind failed\n");
    //     return NULL;
    // }
  }

  // printf("allocated %lu buf\n", args->buf_size);
  // memset(a, 'm', args->buf_size);
  // Fill buffer in reverse order, so that hot set pages fault and are allocated
  // first (so that mbind policy can be satisfied) Remaining memory will be used
  // to opportunistically allocate cold set pages
  if (args->manual_placement) {
    // for(char *p = a + args->buf_size-1; p >= a; p--) {
    // *p = 'm';
    // asm volatile("" : : : "memory");
    // }
    memset(a, 'm', args->buf_size);
  } else {
    memset(a, 'm', args->buf_size);
  }

  asm volatile("" : : : "memory");

  if (args->manual_placement && args->reset_mbind) {
    // reset mbind policy to default
    if (mbind(a, args->buf_size, MPOL_DEFAULT, NULL, 0, 0) != 0) {
      fprintf(stderr, "reset mbind failed\n");
      return NULL;
    }
    fprintf(stderr, "resent mbind\n");
  }

  asm volatile("" : : : "memory");

  // Prevent compiler reordering

  // Perform manual placement if needed
  // if(args->manual_placement) {
  //     size_t pg_count = (args->buf_size)/4096ULL;
  //     size_t hot_pg_count = (args->hot_size)/4096ULL;
  //     void **page_ptrs = (void **)malloc(pg_count*sizeof(void *));
  //     int *target_nodes = (int *)malloc(pg_count*sizeof(int));
  //     int *move_status = (int *)malloc(pg_count*sizeof(int));
  //     if(!page_ptrs || !target_nodes || !move_status) {
  //         fprintf(stderr, "malloc failed in manual memory placement\n");
  //         return NULL;
  //     }
  //     for(int pg_idx = 0; pg_idx < pg_count; pg_idx++) {
  //         page_ptrs[pg_idx] = a + pg_idx*4096;
  //         move_status[pg_idx] = 1024;
  //     }
  //     // Get current locations of pages
  //     if(move_pages(0, pg_count, page_ptrs, NULL, move_status, 0) != 0) {
  //         fprintf(stderr, "move_pages to remote failed\n");
  //         return NULL;
  //     }
  //     size_t status_local = 0, status_remote = 0, status_fault = 0;
  //     for(int pg_idx = 0; pg_idx < pg_count; pg_idx++) {
  //         if(move_status[pg_idx] == LOCAL_NUMA) status_local += 1;
  //         else if (move_status[pg_idx] == REMOTE_NUMA) status_remote += 1;
  //         else if (move_status[pg_idx] == -14) status_fault += 1;
  //         else {
  //             printf("Different status: %d\n", move_status[pg_idx]);
  //         }
  //     }
  //     printf("status local: %lu, status remote: %lu, status_fault: %lu\n",
  //     status_local, status_remote, status_fault);
  //     // All pages in remote except required number of hot pages in local
  //     size_t local_pg_count = 0;
  //     for(int pg_idx = 0; pg_idx < pg_count; pg_idx++) {
  //         int in_local = (pg_idx >= pg_count - hot_pg_count && pg_idx <
  //         pg_count - hot_pg_count + args->local_hot_pages);
  //         target_nodes[pg_idx] = (in_local)?(LOCAL_NUMA):(REMOTE_NUMA);
  //         if(in_local) local_pg_count += 1;
  //     }
  //     printf("local_pg_count: %lu\n", local_pg_count);
  //     if(move_pages(0, pg_count, page_ptrs, target_nodes, move_status,
  //     MPOL_MF_MOVE) != 0) {
  //         fprintf(stderr, "move_pages to remote failed\n");
  //         return NULL;
  //     }
  //     status_local = 0; status_remote = 0; status_fault = 0;
  //     for(int pg_idx = 0; pg_idx < pg_count; pg_idx++) {
  //         if(move_status[pg_idx] == LOCAL_NUMA) status_local += 1;
  //         else if (move_status[pg_idx] == REMOTE_NUMA) status_remote += 1;
  //         else if (move_status[pg_idx] == -14) status_fault += 1;
  //         else {
  //             printf("Different status: %d\n", move_status[pg_idx]);
  //         }
  //     }
  //     printf("status local: %lu, status remote: %lu, status_fault: %lu\n",
  //     status_local, status_remote, status_fault); free(page_ptrs);
  //     free(target_nodes);
  //     free(move_status);
  // }

  atomic_store(&bases[args->thread_id], a);
  uint64_t x = 432437644 + args->thread_id;
  uint64_t count = 0, prev_count = 0;
  __m512i sum =
      _mm512_set_epi32(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0);
  __m512i val =
      _mm512_set_epi32(1995, 1995, 2002, 2002, 1995, 1995, 2002, 2002, 1995,
                       1995, 2002, 2002, 1995, 1995, 2002, 2002);
  int i;
  char *hot_start = a + (args->buf_size - args->hot_size);
  size_t hot_slots = args->hot_size / 64;
  size_t cold_slots = (args->buf_size - args->hot_size) / 64;
  size_t hot_offset_slots = (size_t)(hot_start - a) / 64;
  size_t slots;
  char *chunk;
  while (count < 999999999999999ULL) {
#if defined(WORKLOAD_READWRITE)
    for (i = 0; i < 131072; i++) {
      int use_hot;
      size_t slot;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      __m512i mm_a = _mm512_load_si512(chunk);
      _mm512_store_si512(chunk, _mm512_add_epi32(mm_a, val));
      count++;
    }
#elif defined(WORKLOAD_READ)
    for (i = 0; i < 131072; i++) {
      int use_hot;
      size_t slot;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      __m512i mm_a = _mm512_load_si512(chunk);
      sum = _mm512_add_epi32(sum, mm_a);
      count++;
    }
#elif defined(WORKLOAD_2TO1)
    for (i = 0; i < 65536; i++) {
      int use_hot;
      size_t slot;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      __m512i mm_a = _mm512_load_si512(chunk);
      sum = _mm512_add_epi32(sum, mm_a);
      count++;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      mm_a = _mm512_load_si512(chunk);
      _mm512_store_si512(chunk, _mm512_add_epi32(mm_a, val));
      count++;
    }
#elif defined(WORKLOAD_3TO1)
    for (i = 0; i < 45000; i++) {
      int use_hot;
      size_t slot;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      __m512i mm_a = _mm512_load_si512(chunk);
      sum = _mm512_add_epi32(sum, mm_a);
      count++;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      mm_a = _mm512_load_si512(chunk);
      sum = _mm512_add_epi32(sum, mm_a);
      count++;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      use_hot = (x % 100 < HOT_ACCESS_PCT);
      slots = use_hot ? hot_slots : cold_slots;
      x ^= x << 13;
      x ^= x >> 7;
      x ^= x << 17;
      slot = x % slots;
      if (use_hot) {
        chunk = hot_start + 64 * slot;
      } else {
        if (slot >= hot_offset_slots) {
          slot += hot_slots;
        }
        chunk = a + 64 * slot;
      }
      mm_a = _mm512_load_si512(chunk);
      _mm512_store_si512(chunk, _mm512_add_epi32(mm_a, val));
      count++;
    }
#else
#error "Define WORKLOAD"
#endif

    atomic_store(args->count_ptr, count);
    if (atomic_load(&(args->move_hotset))) {
      hot_start = a + (args->buf_size -
                       ((args->hot_size) * (int)atomic_load(&(g_move_hotset))));
      hot_offset_slots = (size_t)(hot_start - a) / 64;
      atomic_store(&(args->move_hotset), 0);
    }
    if (atomic_load(&(args->finish))) {
#ifdef WORKLOAD_READ
      asm volatile("" : : "v"(sum));
#endif
      if (munmap(a, args->buf_size) != 0) {
        printf("munmap failed\n");
      }
      return NULL;
    }
    // cur_ts = rdtscp();
    // printf("cur_ts: %lu, prev_ts: %lu\n", cur_ts, prev_ts);
    // if(cur_ts - prev_ts >= LOG_INTERVAL_MS*TSC_ratio*100*1e3) {
    //     printf("%lu %lu\n", cur_ts-begin_ts, count - prev_count);
    //     prev_ts = cur_ts;
    //     prev_count = count;
    // }
    // if(__builtin_expect(count % 1000 == 0, 0)) {
    //     cur_ts = rdtscp();
    //     if(__builtin_expect(cur_ts - prev_ts >=
    //     LOG_INTERVAL_MS*TSC_ratio*100*1e3, 0)) {
    //         printf("%lu %lu\n", cur_ts-begin_ts, count - prev_count);
    //         prev_ts = cur_ts;
    //         prev_count = count;
    //     }
    // }
  }

  uint64_t read_checksum;
  int chx0, chx1, chx2, chx3;
  __m128i chx;
  chx = _mm512_extracti32x4_epi32(sum, 0);
  chx0 = _mm_extract_epi32(chx, 0);
  chx1 = _mm_extract_epi32(chx, 1);
  chx2 = _mm_extract_epi32(chx, 2);
  chx3 = _mm_extract_epi32(chx, 3);
  read_checksum += chx0 + chx1 + chx2 + chx3;
  chx = _mm512_extracti32x4_epi32(sum, 1);
  chx0 = _mm_extract_epi32(chx, 0);
  chx1 = _mm_extract_epi32(chx, 1);
  chx2 = _mm_extract_epi32(chx, 2);
  chx3 = _mm_extract_epi32(chx, 3);
  read_checksum += chx0 + chx1 + chx2 + chx3;
  chx = _mm512_extracti32x4_epi32(sum, 2);
  chx0 = _mm_extract_epi32(chx, 0);
  chx1 = _mm_extract_epi32(chx, 1);
  chx2 = _mm_extract_epi32(chx, 2);
  chx3 = _mm_extract_epi32(chx, 3);
  read_checksum += chx0 + chx1 + chx2 + chx3;
  chx = _mm512_extracti32x4_epi32(sum, 3);
  chx0 = _mm_extract_epi32(chx, 0);
  chx1 = _mm_extract_epi32(chx, 1);
  chx2 = _mm_extract_epi32(chx, 2);
  chx3 = _mm_extract_epi32(chx, 3);
  read_checksum += chx0 + chx1 + chx2 + chx3;
  printf("checksum reached: %lu\n", read_checksum);
  int xyz;
  uint64_t wrchk = 0;
  for (xyz = 0; xyz < args->buf_size; xyz++) {
    wrchk += (int)(a[xyz]);
  }
  printf("wrchk: %lu\n", wrchk);

  return NULL;
}

int main(int argc, char *argv[]) {
  // pg_size = 4096ULL;
  pg_size = 2ULL * 1024ULL * 1024ULL;
  if (getenv("GUPS_HUGEPAGES") != NULL) {
    pg_size = 2ULL * 1024ULL * 1024ULL;
  }
  setbuf(stdout, NULL);
  const char *node = getenv("CMD_GUPS_CXL_NODE");
  if (node) {
    if (strcmp(node, "1") && strcmp(node, "2")) {
      fprintf(stderr, "invalid GUPS CXL node\n");
      return 1;
    }
    cxl_node = atoi(node);
  }
  int cores[32] = {1,  3,  5,  7,  9,  11, 13, 15, 17, 19, 21,
                   23, 25, 27, 29, 31, 33, 35, 37, 39, 41, 43,
                   45, 47, 49, 51, 53, 55, 57, 59, 61, 63};
  if (argc < 2) {
    fprintf(stderr,
            "Usage: %s <num_threads> [manual] [fraction of hotset in local] "
            "[distribute/localize] [reset]\n",
            argv[0]);
    return 1;
  }

  int num_threads = atoi(argv[1]);
  if (num_threads <= 0 || num_threads > MAX_THREADS) {
    fprintf(stderr, "Number of threads invalid\n");
    return 1;
  }

  int manual_placement = 0;
  float hotset_local_frac = 0.0;
  int placement_mode = 0;
  int reset_mbind = 0;
  size_t local_free = 0;
  long long node_local_free = 0;
  enum { PLACEMENT_DISTRIBUTE, PLACEMENT_LOCALIZE };
  if (argc >= 3 && strncmp(argv[2], "manual", sizeof("manual")) == 0) {
    if (argc < 5) {
      fprintf(stderr,
              "Usage: %s <num_threads> [manual] [fraction of hotset in local] "
              "[distribute/localize] [reset]\n",
              argv[0]);
      return 1;
    }
    manual_placement = 1;
    hotset_local_frac = atof(argv[3]);
    if (strncmp(argv[4], "distribute", sizeof("distribute")) == 0) {
      placement_mode = PLACEMENT_DISTRIBUTE;
    } else if (strncmp(argv[4], "localize", sizeof("localize")) == 0) {
      placement_mode = PLACEMENT_LOCALIZE;
    } else {
      fprintf(stderr, "Unknown manual placement mode\n");
      return 1;
    }
    if (argc >= 6 && strncmp(argv[5], "reset", sizeof("reset")) == 0) {
      reset_mbind = 1;
    }

    numa_node_size(LOCAL_NUMA, &node_local_free);
    local_free = (node_local_free > 0) ? (size_t)node_local_free : 0;
    printf("Free size: %lu\n", local_free);
    local_free -= 10 * pg_size; // Leave buffer
  }

  int move_hotset = 0;
  int move_time = 0;

  if (argc >= 3 && strncmp(argv[2], "move", sizeof("move")) == 0) {
    if (argc < 4) {
      fprintf(stderr, "Usage: %s <num_threads> [move] [move time]\n", argv[0]);
      return 1;
    }
    move_hotset = 1;
    move_time = atoi(argv[3]);
    if (move_time <= 0) {
      fprintf(stderr, "Move time must be positive\n");
      return 1;
    }
  }
  atomic_init(&g_move_hotset, 0);

  // Get TSC frequency
  // int msr_fd;
  // ssize_t ret;
  // uint64_t msr_val;
  // msr_fd = open("/dev/cpu/0/msr", O_RDWR);
  // if(msr_fd == -1) {
  //     fprintf(stderr, "An error occurred while opening msr file.\n");
  // 	return EXIT_FAILURE;
  // }
  // ret = pread(msr_fd, &msr_val, sizeof(msr_val), 0xCEL);
  // TSC_ratio = (msr_val & 0x000000000000ff00L) >> 8;

  _Atomic uint64_t thread_counts[MAX_THREADS];
  pthread_t threads[MAX_THREADS];
  ThreadArgs thread_args[MAX_THREADS];
  cpu_set_t cpuset;

  if (manual_placement && placement_mode == PLACEMENT_DISTRIBUTE) {
    for (int i = 0; i < num_threads; i++) {
      thread_args[i].local_hot_pages =
          (int)(hotset_local_frac *
                ((HOTSS / pg_size) / ((size_t)num_threads)));
    }
  } else if (manual_placement && placement_mode == PLACEMENT_LOCALIZE) {
    size_t total_local_pages = (int)(hotset_local_frac * (HOTSS / pg_size));
    size_t per_thread_hot_pages = ((HOTSS / pg_size) / ((size_t)num_threads));
    for (int i = 0; i < num_threads; i++) {
      if (total_local_pages > 0) {
        size_t num_pages = (total_local_pages < per_thread_hot_pages)
                               ? (total_local_pages)
                               : (per_thread_hot_pages);
        thread_args[i].local_hot_pages = num_pages;
        total_local_pages -= num_pages;
      } else {
        thread_args[i].local_hot_pages = 0;
      }
    }
  }

  for (int i = 0; i < num_threads; ++i) {
    thread_args[i].thread_id = i;
    thread_args[i].buf_size =
        ((WSS / pg_size) / ((size_t)num_threads)) * pg_size;
    thread_args[i].hot_size =
        ((HOTSS / pg_size) / ((size_t)num_threads)) * pg_size;
    atomic_init(&thread_counts[i], 0);
    thread_args[i].count_ptr = &thread_counts[i];
    thread_args[i].manual_placement = manual_placement;
    thread_args[i].reset_mbind = reset_mbind;
    thread_args[i].local_free =
        ((local_free / pg_size) / ((size_t)num_threads)) * pg_size;
    atomic_init(&(thread_args[i].move_hotset), 0);
    atomic_init(&(thread_args[i].finish), 0);

    CPU_ZERO(&cpuset);
    CPU_SET(cores[i], &cpuset);

    if (pthread_create(&threads[i], NULL, thread_function, &thread_args[i]) !=
        0) {
      perror("pthread_create");
      return 1;
    }

    if (pthread_setaffinity_np(threads[i], sizeof(cpu_set_t), &cpuset) != 0) {
      perror("pthread_setaffinity_np");
      return 1;
    }
  }

  struct timespec prev, now;
  if (clock_gettime(CLOCK_MONOTONIC, &prev)) return EXIT_FAILURE;
  uint64_t prev_op_count = 0;
  int elapsed = 0;
  int max_duration = 100;
  int starting_point = 1;

  if (getenv("GUPS_DURATION") != NULL) {
    max_duration = atoi(getenv("GUPS_DURATION"));
  }
  if (!move_hotset || num_threads != 16 || max_duration <= WARMUP ||
      (max_duration-WARMUP) % move_time || sysconf(_SC_PAGESIZE) != 4096) {
    fprintf(stderr, "Expected 16 workers and complete post-warmup intervals\n");
    return 1;
  }
  struct timespec next = prev;
  int ready = 0;
  while (elapsed < max_duration) {
    ++next.tv_sec;
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL) == EINTR) {}
    uint64_t cur_op_count = 0;
    for (int i = 0; i < num_threads; i++) {
      cur_op_count += atomic_load(&thread_counts[i]);
    }
    if (clock_gettime(CLOCK_MONOTONIC, &now)) return EXIT_FAILURE;
    long long elapsed_ns = (now.tv_sec - prev.tv_sec) * 1000000000LL + now.tv_nsec - prev.tv_nsec;
    printf("sample=%d reads=%lu elapsed_ns=%lld\n", elapsed + 1, cur_op_count - prev_op_count, elapsed_ns);
    prev = now;
    prev_op_count = cur_op_count;
    elapsed++;
    if (elapsed == WARMUP)
      ready = (prepare_probes(thread_args, num_threads) == 0);
    if (elapsed >= WARMUP)
      residency(elapsed, starting_point, num_threads, ready);
    if (elapsed >= WARMUP && elapsed < max_duration && (elapsed-WARMUP) % move_time == 0) {
      residency(elapsed, 3 - starting_point, num_threads, ready);
      printf("moved hotset\n");
      starting_point = (starting_point % (int)(WSS / HOTSS)) + 1;
      atomic_store(&(g_move_hotset), starting_point);
      for (int t = 0; t < num_threads; ++t) {
        atomic_store(&(thread_args[t].move_hotset), 1);
      }
    }
  }

  /* Hold all mappings until the external runner has drained static_m5. */
  if (getenv("CMD_AE_GUPS_HOLD"))
    raise(SIGSTOP);

  for (int i = 0; i < num_threads; i++) {
    atomic_store(&(thread_args[i].finish), 1);
  }

  for (int i = 0; i < num_threads; ++i) {
    if (pthread_join(threads[i], NULL) != 0) {
      perror("pthread_join");
      return 1;
    }
  }

  printf("total op count: %lu\nops: %lf\n", prev_op_count,
         (double)prev_op_count / (double)max_duration);

  return 0;
}
