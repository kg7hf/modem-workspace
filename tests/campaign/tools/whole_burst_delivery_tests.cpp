// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// whole_burst_delivery_tests - self-checking test of whole_burst_delivery.hpp:
// which copy app_decode's whole-burst route delivers and how many octets. A
// standalone program: it prints each failed check and exits 1, or prints the
// number of checks passed and exits 0.
// =============================================================================
#include "whole_burst_delivery.hpp"

#include <cstdio>

namespace
{

using namespace campaign_tools;

int g_checks = 0;
int g_failures = 0;

#define CHECK(expression)                                                                                                                                                                              \
    do                                                                                                                                                                                                 \
    {                                                                                                                                                                                                  \
        ++g_checks;                                                                                                                                                                                    \
        if (!(expression))                                                                                                                                                                             \
        {                                                                                                                                                                                              \
            ++g_failures;                                                                                                                                                                              \
            std::printf("FAILED: %s (%s:%d)\n", #expression, __FILE__, __LINE__);                                                                                                                      \
        }                                                                                                                                                                                              \
    } while (false)

// The receiver's exact EOM wins over a turbo copy without one (the 150L seed 60012 case
// before the band-limit pre-filter: the receiver exact, the turbo copy 270 octets with no EOM).
void test_exact_stream_beats_turbo_without_eom()
{
    CHECK(choose_whole_burst_copy(false, true) == WholeBurstCopy::stream);
}

// Where the copies agree on the EOM, the turbo copy stays the delivered one.
void test_turbo_kept_when_the_eom_agrees()
{
    CHECK(choose_whole_burst_copy(true, true) == WholeBurstCopy::turbo);
    CHECK(choose_whole_burst_copy(false, false) == WholeBurstCopy::turbo);
}

// The turbo copy's exact EOM wins over a receiver without one.
void test_exact_turbo_beats_stream_without_eom()
{
    CHECK(choose_whole_burst_copy(true, false) == WholeBurstCopy::turbo);
}

// Four 150 bps blocks are 360 octets; the cap of 256 cuts them, a shorter copy stays whole.
void test_cap()
{
    CHECK(delivered_octets(360U, 256U) == 256U);
    CHECK(delivered_octets(256U, 256U) == 256U);
    CHECK(delivered_octets(200U, 256U) == 200U);
    CHECK(delivered_octets(0U, 256U) == 0U);
}

} // namespace

int main()
{
    test_exact_stream_beats_turbo_without_eom();
    test_turbo_kept_when_the_eom_agrees();
    test_exact_turbo_beats_stream_without_eom();
    test_cap();

    if (g_failures != 0)
    {
        std::printf("whole_burst_delivery_tests: %d of %d checks FAILED\n", g_failures, g_checks);
        return 1;
    }

    std::printf("whole_burst_delivery_tests: %d checks passed\n", g_checks);
    return 0;
}
