#include "cmdp_hw.hpp"
#include <cerrno>
#include <fcntl.h>
#include <system_error>
#include <sys/mman.h>
#include <unistd.h>

extern "C" int flush_atc(volatile u64 *csr);

Mapping::Mapping(const char *path, size_t length, bool sync) : bytes(length) {
    int fd = open(path, O_RDWR | O_CLOEXEC | (sync ? O_SYNC : 0));
    if (fd < 0) throw std::system_error(errno, std::generic_category(), path);
    if (!sync && read(fd, &physical, sizeof(physical)) != sizeof(physical)) {
        close(fd);
        throw std::runtime_error("missing physical address from driver");
    }
    addr = mmap(nullptr, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    int error = errno;
    close(fd);
    if (addr == MAP_FAILED) throw std::system_error(error, std::generic_category(), path);
}

Mapping::~Mapping() { munmap(addr, bytes); }

Push::Push(u64 va, u64 pa, bool chase, u64 ahead, u64 table_va, u64 maximum_id) {
    check(csr[60] == 0 && csr[18] == 0 && csr[95] == idle_image, "device not idle");
    check(csr[10] == pa && csr[15] == 0 && csr[16] == 8 * GiB, "CXL physical guard");
    check(hints.pa() + 4096 == csr[64], "doorbell PA changed");
    check(va >= pa && !(pa & 4095) && !(va & 4095) && va <= (1ULL << 48) - 8 * GiB,
          "unencodable mapping");
    csr[17] = chase ? chase_ahead : ahead;
    csr[66] = va - pa;
    check(csr[66] == va - pa, "CSR 66 mismatch");
    if (table_va || maximum_id) {
        constexpr u64 fid1 = 0x4649443100000000ULL;
        check(csr[105] == fid1 && table_va >= va && !(table_va & 63) &&
              table_va < va + 8*GiB && maximum_id && maximum_id <= UINT32_MAX &&
              (maximum_id+1)*256 <= va + 8*GiB - table_va, "Invalid FID1 image or table");
        const u64 layout = (maximum_id << 32) | 4;
        // Only the parent resets the format, after disabling and draining.
        csr[106] = table_va;
        csr[107] = layout;
        csr[105] = 1;
        check(csr[105] == (fid1 | 1) && csr[106] == table_va && csr[107] == layout,
              "FID1 table readback failed");
    }
    usleep(10);
    check(flush_atc(csr) == 0, "ATC flush did not acknowledge and finish");
    csr[60] = 1ULL << 31;
    check(csr[60] == (1ULL << 31), "CMD-P admission did not enable");
}

Push::~Push() {
    csr[60] = 0;
    (void)csr[60];
}
