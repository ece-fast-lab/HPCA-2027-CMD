#include "cmdp.h"

#include <cstring>

#ifndef CMDP_TEST_CASE
#error "CMDP_TEST_CASE must select a regression case"
#endif

alignas(64) static unsigned char region[128];
alignas(64) static unsigned char source_data[128];
static volatile unsigned char sink;

extern "C" int readonly_external(const void *, size_t)
    __attribute__((pure, noinline));
extern "C" void unresolved_external(void *) noexcept;
using IndirectWriter = void (*)(void *) noexcept;
extern IndirectWriter indirect_writer;

static void begin_region(const char *name, size_t size = sizeof(region)) {
    region[0] = 1;
    cmdp_region_candidate(region, size, name);
}

static void end_region(const char *name, size_t size = sizeof(region)) {
    cmdp_region_candidate_end(region, size, name);
}

static void hint_at(
    const char *name,
    size_t offset = 64,
    size_t bytes = 8,
    size_t region_bytes = sizeof(region)) {
    cmdp_hint_candidate(
        region,
        region_bytes,
        region + offset,
        bytes,
        name);
}

#if CMDP_TEST_CASE == 1
int main() {
    begin_region("test.read_only");
    cmdp_init_complete();
    hint_at("test.read_only");
    sink = region[64];
    cmdp_phase_end();
    end_region("test.read_only");
}
#elif CMDP_TEST_CASE == 2
int main() {
    begin_region("test.direct_store");
    cmdp_init_complete();
    hint_at("test.direct_store");
    region[64] = 2;
    sink = region[64];
    cmdp_phase_end();
    end_region("test.direct_store");
}
#elif CMDP_TEST_CASE == 3
int main() {
    begin_region("test.alias_store");
    unsigned char *alias = region + 64;
    cmdp_init_complete();
    hint_at("test.alias_store");
    *alias = 3;
    sink = region[64];
    cmdp_phase_end();
    end_region("test.alias_store");
}
#elif CMDP_TEST_CASE == 4
int main() {
    begin_region("test.memset");
    cmdp_init_complete();
    hint_at("test.memset");
    std::memset(region + 64, 0, 8);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.memset");
}
#elif CMDP_TEST_CASE == 5
int main() {
    begin_region("test.memcpy");
    cmdp_init_complete();
    hint_at("test.memcpy");
    std::memcpy(region + 64, source_data, 8);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.memcpy");
}
#elif CMDP_TEST_CASE == 6
int main() {
    begin_region("test.readonly_external");
    cmdp_init_complete();
    hint_at("test.readonly_external");
    sink = static_cast<unsigned char>(
        readonly_external(region + 64, 8));
    cmdp_phase_end();
    end_region("test.readonly_external");
}
#elif CMDP_TEST_CASE == 7
int main() {
    begin_region("test.unresolved_external");
    cmdp_init_complete();
    hint_at("test.unresolved_external");
    unresolved_external(region + 64);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.unresolved_external");
}
#elif CMDP_TEST_CASE == 8
int main() {
    begin_region("test.indirect_call");
    cmdp_init_complete();
    hint_at("test.indirect_call");
    indirect_writer(region + 64);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.indirect_call");
}
#elif CMDP_TEST_CASE == 9
__attribute__((noinline)) static void mixed_context_helper() {
    hint_at("test.mixed_context");
    sink = region[64];
}

int main() {
    begin_region("test.mixed_context");
    cmdp_init_complete();
    mixed_context_helper();
    cmdp_phase_end();
    mixed_context_helper();
    end_region("test.mixed_context");
}
#elif CMDP_TEST_CASE == 10
int main() {
    begin_region("test.other_thread_contract");
    cmdp_init_complete();
    hint_at("test.other_thread_contract");
    sink = region[64];
    cmdp_phase_end();
    end_region("test.other_thread_contract");
}
#elif CMDP_TEST_CASE == 11
int main() {
    begin_region("test.boundary", 64);
    cmdp_init_complete();
    hint_at("test.boundary", 63, 2, 64);
    sink = region[63];
    cmdp_phase_end();
    end_region("test.boundary", 64);
}
#elif CMDP_TEST_CASE == 12
int main() {
    begin_region("test.reused_region");
    cmdp_init_complete();
    hint_at("test.reused_region", 0);
    sink = region[0];
    cmdp_phase_end();

    region[0] = 4;

    cmdp_init_complete();
    hint_at("test.reused_region", 64);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.reused_region");
}
#elif CMDP_TEST_CASE == 13
int main() {
    begin_region("test.other_line");
    cmdp_phase_begin();
    hint_at("test.other_line");
    sink = region[64];
    region[0] = 7;
    cmdp_phase_end();
    end_region("test.other_line");
}
#elif CMDP_TEST_CASE == 14 || CMDP_TEST_CASE == 15
static __attribute__((noinline)) void leaf() noexcept {
    hint_at("test.caller");
    sink = region[64];
}
static __attribute__((noinline)) void intermediate() noexcept {
    leaf();
}
int main() {
    begin_region("test.caller");
    cmdp_phase_begin();
    intermediate();
#if CMDP_TEST_CASE == 14
    region[64] = 23;
#endif
    cmdp_phase_end();
    end_region("test.caller");
}
#elif CMDP_TEST_CASE == 16
unsigned char *escaped;
extern void opaque_write() noexcept;
int check(unsigned char *p) {
    escaped = p;
    cmdp_region_candidate(p, 128, "test.escaped");
    cmdp_phase_begin();
    cmdp_hint_candidate(p, 128, p + 64, 4, "test.escaped");
    opaque_write();
    int result = p[64];
    cmdp_phase_end();
    cmdp_region_candidate_end(p, 128, "test.escaped");
    return result;
}
#elif CMDP_TEST_CASE == 17
int check(unsigned char *__restrict p, bool condition) {
    cmdp_region_candidate(p, 128, "test.select");
    cmdp_phase_begin();
    cmdp_hint_candidate(p, 128, p + 64, 4, "test.select");
    auto *target = condition ? p + 64 : source_data;
    *target = 37;
    int result = p[64];
    cmdp_phase_end();
    cmdp_region_candidate_end(p, 128, "test.select");
    return result;
}
#elif CMDP_TEST_CASE == 18
__attribute__((noinline)) void public_helper() noexcept {
    hint_at("test.public");
    sink = region[64];
}
int main() {
    begin_region("test.public");
    cmdp_phase_begin();
    public_helper();
    cmdp_phase_end();
    end_region("test.public");
}
#elif CMDP_TEST_CASE >= 19 && CMDP_TEST_CASE <= 26
void test_lifetime(bool choose) {
    const char *name = "test.lifetime";
#if CMDP_TEST_CASE == 20
    if (choose) begin_region(name);
#elif CMDP_TEST_CASE != 19
    begin_region(name);
#endif
#if CMDP_TEST_CASE == 21
    end_region(name);
#endif
    cmdp_phase_begin();
#if CMDP_TEST_CASE == 22
    cmdp_hint_candidate(source_data, 128, source_data, 1, name);
    sink = source_data[0];
#elif CMDP_TEST_CASE == 23
    hint_at(name, 0, 8, 64);
#else
    hint_at(name);
#endif
    sink = region[64];
#if CMDP_TEST_CASE == 24
    end_region(name);
#endif
    cmdp_phase_end();
#if CMDP_TEST_CASE == 26
    end_region(name, 64);
#elif CMDP_TEST_CASE != 19 && CMDP_TEST_CASE != 21 && CMDP_TEST_CASE != 24 && CMDP_TEST_CASE != 25
    end_region(name);
#endif
}
#elif CMDP_TEST_CASE == 27
static __attribute__((noinline)) void sibling_write() noexcept {
    region[1] = 4;
}
int main() {
    begin_region("test.sibling");
    cmdp_phase_begin();
    sibling_write();
    hint_at("test.sibling");
    sink = region[64];
    cmdp_phase_end();
    end_region("test.sibling");
}
#elif CMDP_TEST_CASE == 28
int main() {
    begin_region("test.disjoint", 64);
    cmdp_phase_begin();
    hint_at("test.disjoint", 0, 8, 64);
    sink = region[0];
    region[64] = 5;
    cmdp_phase_end();
    end_region("test.disjoint", 64);
}
#elif CMDP_TEST_CASE == 29
int main() {
    begin_region("test.separate_phases");
    cmdp_phase_begin();
    hint_at("test.separate_phases");
    sink = region[64];
    region[0] = 42;
    cmdp_phase_end();
    region[64] = 1;
    cmdp_phase_begin();
    hint_at("test.separate_phases");
    sink = region[64];
    cmdp_phase_end();
    end_region("test.separate_phases");
}
#elif CMDP_TEST_CASE == 30
int main() {
    begin_region("test.atomic");
    cmdp_phase_begin();
    hint_at("test.atomic");
    sink = region[64];
    __atomic_fetch_add(region, 1, __ATOMIC_RELAXED);
    cmdp_phase_end();
    end_region("test.atomic");
}
#elif CMDP_TEST_CASE == 31
int main() {
    begin_region("test.nested");
    cmdp_phase_begin();
    cmdp_phase_begin();
    hint_at("test.nested");
    sink = region[64];
    cmdp_phase_end();
    cmdp_phase_end();
    end_region("test.nested");
}
#elif CMDP_TEST_CASE == 32
int main() {
    begin_region("test.mixed");
    cmdp_phase_begin();
    hint_at("test.mixed", 0);
    hint_at("test.mixed", 64);
    sink = region[0] + region[64];
    region[0] = 17;
    cmdp_phase_end();
    end_region("test.mixed");
}
#elif CMDP_TEST_CASE == 33
int main() {
    begin_region("test.a");
    cmdp_region_candidate(source_data, 128, "test.b");
    cmdp_phase_begin();
    cmdp_hint_candidate(source_data, 128, source_data + 64, 1, "test.a");
    cmdp_hint_candidate(source_data, 128, source_data + 64, 1, "test.b");
    sink = source_data[64];
    cmdp_phase_end();
    cmdp_region_candidate_end(source_data, 128, "test.b");
    end_region("test.a");
}
#elif CMDP_TEST_CASE == 34
int main() {
    cmdp_region_candidate(region + 1, 64, "test.offset");
    cmdp_phase_begin();
    cmdp_hint_candidate(region + 1, 64, region + 1, 1, "test.offset");
    sink = region[1];
    cmdp_phase_end();
    cmdp_region_candidate_end(region + 1, 64, "test.offset");
}
#elif CMDP_TEST_CASE == 35
void check(unsigned char *base, size_t bytes, bool flag) {
    cmdp_region_candidate(base, bytes, "test.dynamic_write");
    cmdp_phase_begin();
    if (flag) base[0] = 10;
    cmdp_hint_candidate(base, bytes, base + 64, 8, "test.dynamic_write");
    sink = base[64];
    cmdp_phase_end();
    cmdp_region_candidate_end(base, bytes, "test.dynamic_write");
}
#elif CMDP_TEST_CASE == 36
void check(const char *id) {
    begin_region(id);
    cmdp_phase_begin();
    hint_at(id);
    sink = region[64];
    cmdp_phase_end();
    end_region(id);
}
#elif CMDP_TEST_CASE == 37
static __attribute__((noinline)) int callee(unsigned char *p, size_t n) noexcept {
    cmdp_hint_candidate(p, n, p + 64, 8, "test.translated");
    return p[64];
}
int check(unsigned char *base, size_t n) {
    cmdp_region_candidate(base, n, "test.translated");
    cmdp_phase_begin();
    int out = callee(base, n);
    cmdp_phase_end();
    cmdp_region_candidate_end(base, n, "test.translated");
    return out;
}
#elif CMDP_TEST_CASE == 38
int main() {
    begin_region("test.a");
    cmdp_region_candidate(source_data, 128, "test.b");
    cmdp_phase_begin();
    hint_at("test.a");
    cmdp_hint_candidate(source_data, 128, source_data + 64, 1, "test.b");
    sink = region[64] + source_data[64];
    region[1] = 7;
    cmdp_phase_end();
    cmdp_region_candidate_end(source_data, 128, "test.b");
    end_region("test.a");
}
#elif CMDP_TEST_CASE == 39 || CMDP_TEST_CASE == 40
#include <cstdlib>
int check(unsigned char *p) {
    cmdp_region_candidate(p, 128, "test.release");
    cmdp_phase_begin();
    cmdp_hint_candidate(p, 128, p + 64, 1, "test.release");
    int result = p[64];
#if CMDP_TEST_CASE == 39
    cmdp_phase_end();
    std::free(p);
#else
    std::free(p);
    cmdp_phase_end();
#endif
    cmdp_region_candidate_end(p, 128, "test.release");
    return result;
}
#elif CMDP_TEST_CASE == 41
int check(bool early) {
    begin_region("test.early");
    cmdp_phase_begin();
    hint_at("test.early");
    sink = region[64];
    if (early) return 1;
    cmdp_phase_end();
    end_region("test.early");
    return 0;
}
#elif CMDP_TEST_CASE == 42
int check(bool early) {
    cmdp_region_scope reg(region, 128, "test.raii");
    cmdp_phase_scope phase;
    hint_at("test.raii");
    sink = region[64];
    if (early) return 1;
    sink = region[0];
    return 2;
}
#elif CMDP_TEST_CASE == 43
static __attribute__((noinline)) void update(unsigned char *p) noexcept {
    p[0] = 2;
}
int check(unsigned char *p, size_t bytes) {
    cmdp_region_candidate(p, bytes, "test.callee_store");
    cmdp_phase_begin();
    cmdp_hint_candidate(p, bytes, p + 64, 1, "test.callee_store");
    int result = p[64];
    update(p);
    cmdp_phase_end();
    cmdp_region_candidate_end(p, bytes, "test.callee_store");
    return result;
}
#elif CMDP_TEST_CASE == 44
int main() {
    begin_region("test.subrange");
    cmdp_phase_begin();
    hint_at("test.subrange", 64, 0);
    sink = region[64];
    cmdp_phase_end();
    end_region("test.subrange");
}
#elif CMDP_TEST_CASE == 45
static __attribute__((noinline)) void inner() noexcept {
    cmdp_region_scope registration(region, 128, "test.nested_caller");
    cmdp_phase_scope phase;
    hint_at("test.nested_caller");
    sink = region[64];
}
static __attribute__((noinline)) void relay() noexcept { inner(); }
int main() {
    cmdp_phase_scope phase;
    relay();
}
#elif CMDP_TEST_CASE == 46
#include <cstdlib>
int check(unsigned char *p) {
    cmdp_region_scope reg(p, 128, "test.second_release");
    cmdp_phase_begin();
    cmdp_hint_candidate(p, 128, p + 64, 1, "test.second_release");
    int result = p[64];
    cmdp_phase_end();
    cmdp_phase_begin();
    std::free(p);
    cmdp_phase_end();
    return result;
}
#elif CMDP_TEST_CASE == 47
extern "C" void may_throw();
int main() {
    begin_region("test.unwind");
    cmdp_phase_begin();
    hint_at("test.unwind");
    sink = region[64];
    may_throw();
    cmdp_phase_end();
    end_region("test.unwind");
}
#elif CMDP_TEST_CASE >= 48 && CMDP_TEST_CASE <= 55
// Keep the same helper and vary only the pointer and function actually
// supplied by a caller. The pass must check every invocation separately.
using Callback = int (*)(unsigned char *) noexcept;
static __attribute__((noinline)) int read_value(unsigned char *p) noexcept {
    return p[1];
}
static __attribute__((noinline)) int change_value(unsigned char *p) noexcept {
    return ++p[0];
}
static __attribute__((noinline)) int use(unsigned char *p, unsigned char *tmp,
                                         Callback cb, bool flag) noexcept {
    cmdp_hint_candidate(p, 128, p + 64, 8, "test.arguments");
    int result = cb(p);
#if CMDP_TEST_CASE == 54
    tmp = flag ? tmp : p;
#endif
#if CMDP_TEST_CASE == 55
    tmp = *reinterpret_cast<unsigned char **>(tmp);
#endif
    tmp[0] = 19;
    return result + p[64];
}
int check(unsigned char *p, unsigned char *other, Callback cb, bool flag) {
    unsigned char local[128] = {};
#if CMDP_TEST_CASE == 55
    unsigned char *alias = p;
    unsigned char *scratch = reinterpret_cast<unsigned char *>(&alias);
#elif CMDP_TEST_CASE == 49
    unsigned char *scratch = p;
#elif CMDP_TEST_CASE == 50
    unsigned char *scratch = flag ? local : other;
#else
    unsigned char *scratch = local;
#endif
    cmdp_region_scope reg(p, 128, "test.arguments");
    cmdp_phase_scope phase;
#if CMDP_TEST_CASE == 51
    int result = use(p, scratch, change_value, flag);
#elif CMDP_TEST_CASE == 52
    int result = use(p, scratch, cb, flag);
#else
    int result = use(p, scratch, read_value, flag);
#endif
#if CMDP_TEST_CASE == 53
    if (flag)
        result += use(p, p, change_value, flag);
#endif
    return result + local[0];
}
#elif CMDP_TEST_CASE == 56
int check(unsigned char *base, size_t n, const unsigned *offsets, int count) {
    cmdp_region_scope reg(base, n, "test.guard_loop");
    cmdp_phase_scope phase;
    int sum = 0;
    for (int i = 0; i < count; ++i) {
        cmdp_hint_candidate(base, n, base + offsets[i], 1, "test.guard_loop");
        sum += base[offsets[i]];
    }
    return sum;
}
#elif CMDP_TEST_CASE == 57
int check(unsigned char *base, size_t n, const unsigned *offsets, int count) {
    int sum = 0;
    for (int i = 0; i < count; ++i) {
        unsigned char *row = base + offsets[i];
        cmdp_region_scope reg(row, n, "test.guard_row");
        cmdp_phase_scope phase;
        cmdp_hint_candidate(row, n, row, 1, "test.guard_row");
        sum += row[0];
    }
    return sum;
}
#else
#error "unknown CMDP_TEST_CASE"
#endif
