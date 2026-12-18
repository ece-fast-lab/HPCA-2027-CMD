// Linked as LLVM bitcode only after analysis. The always-inliner puts each
// bounded command directly at its accepted site. No MMIO or CSR reads here.
#include <immintrin.h>
#include <stddef.h>
#include <stdint.h>

#ifdef CMDP_CAPTURE
extern "C" void capture_packet(void *, const void *, bool);
#endif

static inline __attribute__((always_inline))
void submit(void *slot, __m512i packet, bool fence) {
#ifdef CMDP_CAPTURE
    capture_packet(slot, &packet, fence);
#else
    _mm512_stream_si512(static_cast<__m512i *>(slot), packet);
    if (fence) _mm_sfence();
#endif
}

// All accesses are conditional on a successful acquisition. Its precondition
// bounds the complete declaration below 2^48, including the exclusive end.
// For VA8, each hints N lines starting at the line containing the supplied VA.
extern "C" __attribute__((always_inline))
void cmdp_lower_va8(void *slot, const void *base, size_t bytes,
                    const void *targets, size_t lines) {
    if (!slot || !lines || lines > UINT16_MAX || bytes < lines * 64) return;
    uintptr_t first = uintptr_t(base);
    auto a = _mm512_and_si512(_mm512_loadu_si512(targets), _mm512_set1_epi64(-64));
    auto offsets = _mm512_sub_epi64(a, _mm512_set1_epi64(first));
    // An address below the base underflows and cannot satisfy this bound.
    auto mask = _mm512_cmple_epu64_mask(offsets, _mm512_set1_epi64(bytes - lines * 64));
    if (!mask) return;
    auto packet = _mm512_maskz_or_epi64(mask, _mm512_slli_epi64(a, 16),
                                        _mm512_set1_epi64(lines));
    submit(slot, packet, true);
}

extern "C" __attribute__((always_inline))
void cmdp_lower_fid16(void *slot, const void *, size_t bytes,
                      const void *targets, size_t row_bytes) {
    if (!slot || row_bytes != 256) return;
    // Binding has checked 64-byte alignment and an integral number of rows.
    auto ids = _mm512_loadu_si512(targets);
    auto mask = _mm512_cmple_epu32_mask(ids, _mm512_set1_epi32(bytes / 256 - 1));
    auto packet = _mm512_maskz_mov_epi32(mask, ids);
    if (_mm512_test_epi32_mask(packet, packet)) submit(slot, packet, false);
}

extern "C" __attribute__((always_inline))
void cmdp_lower_scalar(void *slot, const void *base, size_t bytes,
                       const void *addr, size_t size) {
    if (!slot || !size || size > UINT16_MAX * 64u) return;
    uintptr_t begin = uintptr_t(addr) & ~uintptr_t(63);
    size_t lines = ((uintptr_t(addr) & 63) + size + 63) / 64;
    if (lines > UINT16_MAX || bytes < lines * 64 ||
        begin - uintptr_t(base) > bytes - lines * 64) return;
    submit(slot, _mm512_maskz_set1_epi64(1, (begin << 16) | lines), true);
}
