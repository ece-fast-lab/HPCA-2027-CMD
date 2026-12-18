#pragma once
#include <cstddef>
#include <cstdint>
#include <immintrin.h>

typedef union {
	uint64_t raw;
	struct {
		// WPPP v3 production format: word = (VA[47:0] << 16) | count[15:0].
		// The field keeps its legacy name; TEST_12/13 store the user VA here.
		uint64_t num_cl : 16;
		uint64_t pa : 48;
	} bits;
} ControlWord;

struct ControlBlock {
	ControlWord word[8];
} __attribute__((aligned(64)));

// V3 consumes an aligned user VA and a number of 64-byte cachelines.
inline uint64_t wppp_hint_word(uint64_t line_va, size_t lines)
{
	constexpr uint64_t va_limit = uint64_t{1} << 48;
	if (line_va == 0 || (line_va & 63) != 0 || lines == 0 || lines > UINT16_MAX ||
	    line_va > va_limit - lines * 64) {
		return 0;
	}
	return (line_va << 16) | lines;
}

void ntst_addr(uint64_t* content_addr, uint64_t* wr_addr);

// The issuing worker must fence before declaring the batch complete.
void ntst_addr_unfenced(uint64_t* content_addr, uint64_t* wr_addr);


void clflush_block(uint32_t *addr, uint64_t size);
