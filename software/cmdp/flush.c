#include <stdint.h>
#include <time.h>

static uint64_t monotonic_ns(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000000u + (uint64_t)now.tv_nsec;
}

/* Observe busy or cleared complete before accepting a new completion. */
int flush_atc(volatile uint64_t *csr)
{
    if ((csr[68] & 7) != 5)
        return 1;
    csr[67] = 1;
    int ack = 0;
    uint64_t deadline = monotonic_ns() + 200000000u;
    do {
        uint64_t status = csr[68];
        if ((status & 2) || !(status & 4))
            ack = 1;
        if (ack && (status & 7) == 5)
            return 0;
    } while (monotonic_ns() < deadline);
    return ack ? 3 : 2;
}
