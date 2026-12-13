// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// burst_reference - see burst_reference.hpp.
#include "burst_reference.hpp"

#include "modem/m110a/transmitter.hpp"

namespace campaign_tools
{

using ::modem::common::BitSpan;
using ::modem::common::MutableBitSpan;
using ::modem::common::Result;
using ::modem::common::Status;
using ::modem::common::StatusCode;

Result<BurstReference> make_burst_reference(::modem::m110a::BodyMode mode, std::span<const std::uint8_t> octets)
{
    constexpr std::size_t bits_per_octet = 8U;
    const auto plan_result = ::modem::m110a::body_transmission_plan(mode, octets.size());

    if (!plan_result)
    {
        return plan_result.error();
    }

    const auto& plan = plan_result.value();
    BurstReference reference;
    reference.plan = plan.block;
    reference.blocks = plan.body_blocks;

    // The octets enter least-significant bit first, as the DTE delivers them, then the EOM
    // and the flush are appended and the last block padded (the transmitter's framing).
    std::vector<std::uint8_t> framed(plan.framed_bits);
    std::size_t bit_index = 0U;

    for (const auto octet : octets)
    {
        for (std::size_t bit = 0U; bit < bits_per_octet; ++bit)
        {
            framed[bit_index++] = static_cast<std::uint8_t>((octet >> bit) & 1U);
        }
    }

    const auto framed_result = ::modem::m110a::append_body_eom_and_flush(BitSpan{framed}.first(plan.payload_bits), plan.block.information_bits, MutableBitSpan{framed});

    if (!framed_result)
    {
        return framed_result.error();
    }

    if (framed_result.value() != plan.framed_bits)
    {
        return Status{StatusCode::internal_error, "burst reference framing count mismatch"};
    }

    std::vector<std::uint8_t> coded(plan.block.coded_bits);
    std::vector<std::uint8_t> interleaver_matrix(plan.block.coded_bits);
    std::vector<std::uint8_t> interleaved(plan.block.coded_bits);
    std::vector<std::uint8_t> tribits(plan.body_blocks * plan.block.transmitted_symbols);
    ::modem::m110a::BodyEncodeState encode_state{};

    for (std::size_t block = 0U; block < plan.body_blocks; ++block)
    {
        const auto information = BitSpan{framed}.subspan(block * plan.block.information_bits, plan.block.information_bits);
        const auto output = MutableBitSpan{tribits}.subspan(block * plan.block.transmitted_symbols, plan.block.transmitted_symbols);
        const auto status = ::modem::m110a::encode_body_block(information, plan.block, {coded, interleaver_matrix, interleaved}, output, encode_state);

        if (!status.is_ok())
        {
            return status;
        }
    }

    reference.symbols.resize(tribits.size());
    const auto mapped = ::modem::m110a::body_tribits_to_iq(tribits, reference.symbols);

    if (!mapped.is_ok())
    {
        return mapped;
    }

    // The probe mask: every frame is the unknown data symbols and then the known probe
    // (body_waveform.cpp's frame layout). A mode without probes leaves the mask clear.
    reference.known.assign(tribits.size(), 0U);

    if (plan.block.known_symbols_per_probe != 0U && plan.block.unknown_symbols_per_probe != 0U)
    {
        const auto frames = plan.block.data_channel_symbols / plan.block.unknown_symbols_per_probe;

        for (std::size_t block = 0U; block < plan.body_blocks; ++block)
        {
            for (std::size_t frame = 0U; frame < frames; ++frame)
            {
                const auto probe_start = block * plan.block.transmitted_symbols + frame * plan.block.frame_symbols() + plan.block.unknown_symbols_per_probe;

                for (std::size_t symbol = 0U; symbol < plan.block.known_symbols_per_probe; ++symbol)
                {
                    reference.known[probe_start + symbol] = 1U;
                    ++reference.known_symbols;
                }
            }
        }
    }

    return reference;
}

} // namespace campaign_tools
