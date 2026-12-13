// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// whole_burst_delivery.hpp - which copy app_decode's whole-burst route delivers, and how many octets.
//
// What: under --engine siso the route holds two copies of a released burst: the turbo decoder's
// (whole interleaver blocks, cut at the EOM when the decoder reads one) and the streaming
// receiver's own DFE + Viterbi bytes. choose_whole_burst_copy picks the one delivered;
// delivered_octets bounds it by --maximum-payload-octets.
//
// Why: the route used to deliver the turbo copy whenever its final loop ran, and at full length.
// On the 150L moderate 1 dB burst seed 60012 (smoke-offline-linux) the receiver's copy was exact
// with its EOM while the turbo copy read no EOM and carried 64 bit errors in 270 octets; once the
// receiver also lost the EOM the turbo copy ran to all four blocks, 360 octets past a 256-octet cap.
// The product's own choice between two copies puts an exact EOM first
// (modem-core-full modem/m110a/two_pass_selection.hpp choose_two_pass, and order_tie in
// lane_selection.cpp), and the product path delivers that burst exact. The receiver's copy has
// no decoder agreement to compare, so where both copies agree on the EOM the turbo copy stays the
// delivered one, as before.
//
// How: both functions are pure; app_decode.cpp release_burst calls them with the turbo copy's
// exact-EOM flag (EOM found with no bit errors, rx_decode's rule) and the receiver's (released with
// no fault: the receiver's EOM match is exact). whole_burst_delivery_tests.cpp holds the rules.
#pragma once

#include <algorithm>
#include <cstddef>

namespace campaign_tools
{

enum class WholeBurstCopy
{
    turbo,  // the whole-burst turbo decoder's copy
    stream, // the streaming receiver's own copy
};

// An exact EOM wins over none; otherwise the turbo copy.
[[nodiscard]] constexpr WholeBurstCopy choose_whole_burst_copy(bool turbo_exact_eom, bool stream_exact_eom) noexcept
{
    return stream_exact_eom && !turbo_exact_eom ? WholeBurstCopy::stream : WholeBurstCopy::turbo;
}

// The octets the route prints: the copy's own length, never past the payload cap.
[[nodiscard]] constexpr std::size_t delivered_octets(std::size_t copy_octets, std::size_t maximum_payload_octets) noexcept
{
    return std::min(copy_octets, maximum_payload_octets);
}

} // namespace campaign_tools
