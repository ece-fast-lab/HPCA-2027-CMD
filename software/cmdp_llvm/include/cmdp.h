#pragma once

#include <stddef.h>
#include <stdint.h>

#define CMDP_CACHE_LINE_SIZE 64u

static inline int cmdp_cacheline_contained(
    const void *region_base,
    size_t region_size,
    const void *address,
    size_t size) {
    const uintptr_t region_begin = (uintptr_t)region_base;
    const uintptr_t begin = (uintptr_t)address;
    if (region_size > UINTPTR_MAX - region_begin || size == 0 ||
        size - 1 > UINTPTR_MAX - begin) {
        return 0;
    }

    const uintptr_t region_end = region_begin + region_size;
    const uintptr_t last = begin + size - 1;
    const uintptr_t line_begin =
        begin & ~((uintptr_t)CMDP_CACHE_LINE_SIZE - 1);
    if (last > UINTPTR_MAX - CMDP_CACHE_LINE_SIZE) {
        return 0;
    }
    const uintptr_t line_end =
        (last + CMDP_CACHE_LINE_SIZE) &
        ~((uintptr_t)CMDP_CACHE_LINE_SIZE - 1);
    return line_begin >= region_begin && line_end <= region_end;
}

#ifdef __cplusplus
extern "C" {
#define CMDP_NOEXCEPT noexcept
#else
#define CMDP_NOEXCEPT
#endif

void cmdp_phase_begin(void) CMDP_NOEXCEPT;
void cmdp_init_complete(void) CMDP_NOEXCEPT;  // Original phase-begin spelling.
void cmdp_phase_end(void) CMDP_NOEXCEPT;

void cmdp_register(const void *base, size_t size) CMDP_NOEXCEPT;
void cmdp_unregister(const void *base, size_t size) CMDP_NOEXCEPT;
void cmdp_hint(const void *address, size_t size) CMDP_NOEXCEPT;

// Lowered operations preserve the exact issuing thread's registration.
void cmdp_register_region(const void *base, size_t size,
                          const char *id) CMDP_NOEXCEPT;
void cmdp_unregister_region(const void *base, size_t size,
                            const char *id) CMDP_NOEXCEPT;
void cmdp_hint_region(const void *base, size_t bytes, const void *address,
                      size_t size, const char *id) CMDP_NOEXCEPT;

/*
 * Compiler markers. The CMD-P LLVM pass consumes these calls and emits the
 * runtime operations above for accepted regions.
 */
void cmdp_region_candidate(
    const void *base,
    size_t size,
    const char *name) CMDP_NOEXCEPT;
void cmdp_region_candidate_end(
    const void *base,
    size_t size,
    const char *name) CMDP_NOEXCEPT;
void cmdp_hint_candidate(
    const void *region_base,
    size_t region_size,
    const void *address,
    size_t size,
    const char *region_name) CMDP_NOEXCEPT;

#ifdef __cplusplus
}

class cmdp_region_scope {
  public:
    cmdp_region_scope(const void *base, size_t bytes, const char *id) noexcept
        : base_(base), bytes_(bytes), id_(id) {
        cmdp_region_candidate(base_, bytes_, id_);
    }

    ~cmdp_region_scope() noexcept {
        cmdp_region_candidate_end(base_, bytes_, id_);
    }

    cmdp_region_scope(const cmdp_region_scope &) = delete;
    cmdp_region_scope &operator=(const cmdp_region_scope &) = delete;

  private:
    const void *base_;
    size_t bytes_;
    const char *id_;
};

class cmdp_phase_scope {
  public:
    cmdp_phase_scope() noexcept {
        cmdp_phase_begin();
    }

    ~cmdp_phase_scope() noexcept {
        if (active_) {
            cmdp_phase_end();
        }
    }

    cmdp_phase_scope(const cmdp_phase_scope &) = delete;
    cmdp_phase_scope &operator=(const cmdp_phase_scope &) = delete;

    void end() noexcept {
        if (active_) {
            cmdp_phase_end();
            active_ = false;
        }
    }

  private:
    bool active_ = true;
};
#endif

#undef CMDP_NOEXCEPT
