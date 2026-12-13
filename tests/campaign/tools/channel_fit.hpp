// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// channel_fit - how well a received symbol stream agrees with the symbols it
// should carry (P33 step 3a, the re-encode check), and the channel that relates
// them (step 6a, the channel sounder, uses the same fit on the probes alone).
// -----------------------------------------------------------------------------
// received[k] is the receiver's on-time symbol for body symbol k (the burst tap's
// stream after the front end's mix at the acquired carrier and its symbol timing,
// before any equalizer); expected[k] is the transmitted symbol (burst_reference).
// Every measure takes a rows mask: symbol k counts only where rows is empty or
// rows[k] is set, so a block, a frame, the data symbols or the probes alone are
// one mask away.
//   normalized_correlation: |sum y x*| / (|y| |x|), the gain-only agreement; 1 for
//     a scaled copy, about 1/sqrt(n) for unrelated sequences, 1/sqrt(1 + 1/SNR) for
//     a flat channel in white noise.
//   estimate_phase_ramp / remove_phase_ramp: y x* carries the channel's phase; a
//     residual carrier error turns it into a ramp, measured from the lag-1 product
//     of consecutive rows and taken out before the fit.
//   fit_channel: least squares y_k ~ sum_l h_l x_{k - l} over the lags
//     first_lag .. first_lag + taps - 1 (a negative lag is a precursor), on the rows
//     whose every regressor exists; residual_fraction says what the fit leaves.
//   residual_fraction: |y - X h|^2 / |y|^2 of a given fit over other rows: a channel
//     measured on the probes, tried on the data symbols, is the re-encode measure
//     that a wrong decode cannot pass by matching the probes.
// All arithmetic is double; the symbols arrive as the core's float IQSample.
// =============================================================================
#pragma once

#include "modem/common/types.hpp"

#include <complex>
#include <cstddef>
#include <cstdint>
#include <span>
#include <vector>

namespace campaign_tools
{

using Symbols = std::span<const ::modem::common::IQSample>;
using Rows = std::span<const std::uint8_t>;

[[nodiscard]] double normalized_correlation(Symbols received, Symbols expected, Rows rows = {});

// The frame-coherent agreement: |sum y x*| taken over each frame of frame_symbols symbols
// with its own phase, the magnitudes summed over the frames, divided by |y| |x| over all the
// rows. A fading channel turns its phase inside a 4.8 s long-interleave block, which
// collapses the block-coherent correlation on a burst the receiver decoded exactly; within
// one 40-symbol frame (17 ms) the phase holds. Unrelated sequences give about 1 / sqrt(n)
// for n selected symbols per frame (0.22 for 20 data symbols), a scaled copy 1.
[[nodiscard]] double frame_coherent_correlation(Symbols received, Symbols expected, std::size_t frame_symbols, Rows rows = {});

// The frame-coherent agreement with the symbol alignment tracked chunk by chunk: a burst's body
// start can sit a symbol off the tapped stream, and a transmit clock offset walks the stream
// against the transmitter by a symbol every few seconds (a 19 s 600L burst lost its agreement
// in its third block), which the receiver's own decode follows and a fixed alignment does not.
// For each chunk of chunk_frames frames the lag within maximum_lag of the previous chunk's
// (of 0 for the first) with the best probe agreement is taken (the data agreement where the
// mode has no probes) and the data and probe agreements are accumulated at it; the window walks
// with the lag, so a capture clock hundreds of ppm off is followed. lag_first / lag_last are
// the chunks' lags at the two ends, the clock's walk over the span.
struct ChunkAgreement
{
    int lag{};
    double data_numerator{};
    double data_received_power{};
    double data_expected_power{};
    double probe_numerator{};
    double probe_received_power{};
    double probe_expected_power{};
};

struct TrackedCorrelation
{
    double data{};
    double probe{};
    int lag_first{};
    int lag_last{};
    int lag_minimum{};
    int lag_maximum{};
    std::size_t chunks{};
};

// The track over a whole span, one record per chunk; the caller aggregates the chunks of a block
// (or of the whole span) with aggregate_tracked. Tracking once over the burst and reading it per
// block is what keeps the window on a lag that has walked past +-maximum_lag by the last block.
[[nodiscard]] std::vector<ChunkAgreement> track_alignment(Symbols received, Symbols expected, Rows known, std::size_t frame_symbols, std::size_t chunk_frames, int maximum_lag);
[[nodiscard]] TrackedCorrelation aggregate_tracked(std::span<const ChunkAgreement> chunks);
[[nodiscard]] TrackedCorrelation tracked_frame_correlation(Symbols received, Symbols expected, Rows known, std::size_t frame_symbols, std::size_t chunk_frames, int maximum_lag);
// The largest chunk of at most maximum_frames frames that divides a block's frames, so chunks
// never straddle a block.
[[nodiscard]] std::size_t chunk_frames_for(std::size_t frames_per_block, std::size_t maximum_frames);

struct PhaseRamp
{
    double radians_per_symbol{};
    double phase_radians{}; // at symbol 0 of the arrays
};

[[nodiscard]] PhaseRamp estimate_phase_ramp(Symbols received, Symbols expected, Rows rows = {});
// out[k] = received[k] * exp(-j (phase + radians_per_symbol * k)); out may alias received.
void remove_phase_ramp(Symbols received, PhaseRamp ramp, std::span<::modem::common::IQSample> out);

struct ChannelFitOptions
{
    int first_lag{-2};
    std::size_t taps{8U};
};

struct ChannelFit
{
    int first_lag{};
    std::vector<std::complex<double>> taps; // taps[i] is the lag first_lag + i
    std::size_t rows{};                     // rows the fit used
    double residual_fraction{1.0};          // over the fit's own rows
    bool solved{};
};

[[nodiscard]] ChannelFit fit_channel(Symbols received, Symbols expected, ChannelFitOptions options, Rows rows = {});
[[nodiscard]] double residual_fraction(Symbols received, Symbols expected, const ChannelFit& fit, Rows rows = {});
// The rows whose symbol and every regressor the fit reaches are known: the probe rows a
// channel fit can use without touching a data symbol.
[[nodiscard]] std::vector<std::uint8_t> known_rows(Rows known, ChannelFitOptions options);

} // namespace campaign_tools
