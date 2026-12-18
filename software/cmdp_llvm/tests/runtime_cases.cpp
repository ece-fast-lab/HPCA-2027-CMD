// Exercise the lowered interface directly. The test driver checks both the
// per-phase counts and the invalid-hint diagnostics, with tracing enabled.
#include "cmdp.h"

#include <thread>

alignas(64) static unsigned char a[256], b[256];

int main() {
    cmdp_register_region(a, 128, "first");
    cmdp_register_region(b, 128, "second");

    cmdp_phase_begin();
    cmdp_hint_region(a, 128, a + 64, 8, "first");  // accepted
    cmdp_hint_region(b, 128, b + 64, 8, "first");  // wrong region
    cmdp_hint_region(a, 64, a, 8, "first");        // wrong size
    cmdp_hint_region(a, 128, a + 127, 2, "first");
    cmdp_phase_end();
    cmdp_hint_region(a, 128, a, 1, "first");       // outside phase

    std::thread worker([] {
        cmdp_phase_begin();
        cmdp_hint_region(a, 128, a, 1, "first");    // another thread's range
        cmdp_phase_end();
        cmdp_register_region(a, 128, "first");
        cmdp_phase_begin();
        cmdp_hint_region(a, 128, a, 1, "first");
        cmdp_phase_end();
        cmdp_unregister_region(a, 128, "first");
    });
    worker.join();

    a[0] = 5;
    cmdp_init_complete();
    cmdp_hint_region(a, 128, a, 1, "first");        // still live here
    cmdp_phase_end();
    cmdp_unregister_region(a, 128, "first");
    cmdp_phase_begin();
    cmdp_hint_region(a, 128, a, 1, "first");        // revoked
    cmdp_phase_end();
    cmdp_unregister_region(b, 128, "second");

    cmdp_register_region(a, 128, "first");
    cmdp_phase_begin();
    cmdp_phase_begin();
    cmdp_hint_region(a, 128, a, 1, "first");        // nested
    cmdp_phase_end();
    cmdp_phase_end();
    cmdp_unregister_region(a, 128, "first");

    char id[] = "test.long.graph.identifier.with.a.shared.prefix";
    char copy[] = "test.long.graph.identifier.with.a.shared.prefix";
    cmdp_register_region(a, 128, id);
    cmdp_phase_begin();
    cmdp_hint_region(a, 128, a, 8, copy);  // Same ID, distinct address.
    cmdp_hint_region(a, 128, a, 8, "test.long.graph.identifier.with.a.shared");
    cmdp_phase_end();
    cmdp_unregister_region(a, 128, copy);
}
