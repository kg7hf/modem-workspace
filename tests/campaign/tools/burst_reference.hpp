// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// burst_reference - the body symbols a decode implies (P33 step 3a, the re-encode
// check): the decoded octets framed with the EOM and the flush, encoded block by
// block through one continuous K=7 encoder state as the transmitter does, and
// mapped to 8-PSK. Beside the symbols, a mask of the known (probe) symbols, so the
// channel sounder (step 6a) can measure the channel on the probes alone and the
// re-encode check can judge the data symbols alone: at 600 bps half of every
// frame is probes, so a wrong decode still agrees with half of the body.
// -----------------------------------------------------------------------------
// Symbol k of the reference is body symbol k of the transmission: the symbol the
// receiver's burst tap reports at index first_body_symbol + k. The octets are the
// reference decode's (the bank's live .bin or clip_decode's offline one); they are
// ciphertext and are read as bits only.
// =============================================================================
#pragma once

#include "modem/m110a/body_waveform.hpp"

#include <cstddef>
#include <cstdint>
#include <span>
#include <vector>

namespace campaign_tools
{

struct BurstReference
{
    ::modem::m110a::BodyBlockPlan plan{};
    // Framed body blocks: the payload, the EOM and the flush, padded to whole blocks.
    std::size_t blocks{};
    // blocks * plan.transmitted_symbols unit-magnitude 8-PSK symbols, body symbol k at [k].
    std::vector<::modem::common::IQSample> symbols;
    // 1 where symbol k is a probe the receiver knows, 0 where it carries data. The 75 bps
    // mode has no probes: every entry is 0.
    std::vector<std::uint8_t> known;
    std::size_t known_symbols{};
};

// The reference for a mode and a decode. invalid_configuration for a rate that is not a
// serial-tone body mode; the encoder's own status otherwise.
[[nodiscard]] ::modem::common::Result<BurstReference> make_burst_reference(::modem::m110a::BodyMode mode, std::span<const std::uint8_t> octets);

} // namespace campaign_tools
