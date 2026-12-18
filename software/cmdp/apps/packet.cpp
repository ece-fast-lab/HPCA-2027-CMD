#include "util.hpp"
static inline void store_hint_packet(uint64_t* content_addr, uint64_t* wr_addr)
{
	asm volatile("mov %[wr_addr], %%r10\n"
				 "mov %[content_addr], %%r9\n"
				 "vmovdqa64 0x0(%%r9), %%zmm0 \n"
				 "vmovntdq %%zmm0, 0x0(%%r10) \n"
		:
		: [wr_addr] "r"(wr_addr), [content_addr] "r"(content_addr)
		: "r9", "r10", "zmm0", "memory");
}

void ntst_addr(uint64_t* content_addr, uint64_t* wr_addr)
{
	store_hint_packet(content_addr, wr_addr);
	asm volatile("sfence" ::: "memory");
}

void ntst_addr_unfenced(uint64_t* content_addr, uint64_t* wr_addr)
{
	store_hint_packet(content_addr, wr_addr);
}

void clflush_block(uint32_t* addr, uint64_t size)
{ // maybe make this addr void or char type
	__asm__ __volatile__("mov %[addr], %%r10\n"
						 "xor %%r11, %%r11\n"
						 "1:\n"
						 "clflush (%%r11, %%r10)\n"
						 "add $0x40, %%r11\n"
						 "cmp %[size], %%r11\n"
						 "jl 1b\n"
						 "mfence\n"
		:
		: [addr] "r"(addr), [size] "r"(size)
		: "r10", "r11", "memory");
}
