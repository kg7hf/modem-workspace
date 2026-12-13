// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// live_receiver - m110_app_decode's live mode (`--receiver live`,
// kg7hf/modem-core-full#66 step 3): the product's live receive path run from a
// WAV, offline and deterministic.
// -----------------------------------------------------------------------------
// What runs is the shipped receiver: the primary BodyReceiveStream with its
// tap, the second receiver (timing tracker off), StreamingBurstDecoder with its
// windows, the arbiter, the selection and the CaptureRoutes. The tool plays the
// host, as the terminal's turbo worker and ModemAudioService do and in their
// order of work per 240-sample block: the capture ring, the tap's commands, the
// audio_request / complete_audio loop, tick once a pass, the NO DCD holds by
// the core's rules, the DTE's late rule, the second receiver's follower rule.
// Nothing here decides a route: every decision is the core's. Paced by the
// file, not a clock: the audio-clock waits are served by audio position, so a
// run is a function of the capture alone.
// =============================================================================
#pragma once

#include "capture_edits.hpp"
#if M110_CW_TONE_CANCELLER
#include "modem/m110a/body_receive_stream.hpp"
#include "modem/m110a/cw_tone_canceller.hpp"
#endif
#include "modem/m110a/streaming_burst_decoder.hpp"

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <span>
#include <string>
#include <vector>

namespace campaign_tools
{

struct LiveReceiverOptions
{
    // The host's defaults (network_configuration): the whole-block 4800 route on,
    // the second receiver on, a 240 s capture ring, the 1.2 M octet payload cap,
    // no DCD hold deadline.
    bool whole_block_4800{true};
    bool second_receiver{true};
    // The gate's switch: every judged candidate of the two-lane selection is delivered
    // (after the ones the rules deliver), so a replay can judge the withheld ones.
    bool deliver_all{};
    // The screen's figure: best (the lanes' streams), probe (the probe-fit stream), pass (the stream pass's symbols when it ran).
    std::string lanes_figure{"best"};
    // The class's second pass (modem-core-full#68 phase 3); off is the gate's before side.
    bool second_pass{true};
    // The completion jobs (two-lane D9): run on a thread of their own (the terminal's way)
    // unless inline (the board's way, and bit-exact offline runs); the deadline after a
    // burst's end by which main's product goes out whatever the job has decided.
    bool completion_inline{};
    double completion_deadline_seconds{static_cast<double>(::modem::m110a::completion_deadline_bound_seconds)}; // the core's backstop bound
    // The input stage's CW canceller (modem-core-full#93 phase 1), on as in the host's receive
    // profile; off is the before side, byte for byte today's chain.
    bool cw_cancel{true};
    // kg7hf/modem-core-full#114: the 75 bps group quality thresholds (BodyReceiveStreamConfig::
    // loss_of_lock_group_error / _margin); the core's defaults when left at these sentinels.
    float group_error{-1.0F};
    float group_margin{-2.0F};
    std::size_t capture_seconds{240U};
    std::size_t maximum_payload_octets{1200000U};
    std::size_t dcd_hold_equivalent_octets{};
    // The payload each burst must deliver, in burst order; the last one stands
    // for every later burst; empty means no expectation.
    std::vector<std::vector<std::uint8_t>> expected;
    bool single_burst{};
    // The gaps the edited capture announces (capture_edits.hpp), at block
    // boundaries.
    std::vector<AnnouncedGap> announced;
    // After the capture, silence as the file source plays it: until the receivers
    // are back in search and nothing has reached the DTE for settle_seconds, but
    // at least minimum_tail_seconds and at most maximum_tail_seconds (the
    // terminal's in-process harness uses the same three).
    double minimum_tail_seconds{5.0};
    double settle_seconds{2.0};
    double maximum_tail_seconds{90.0};
    // One JSON line per burst, when set (the matrix reads these; the text report
    // is for people).
    std::FILE* json{};
};

struct LiveReceiverSummary
{
    std::size_t bursts{};
    std::size_t exact_payloads{};
    std::size_t late_octets{};
    std::uint32_t completion_jobs{};
    std::uint32_t completion_cut_short{};
    std::uint32_t completion_deadline_hits{};
    std::uint32_t completion_max_depth{};
    std::uint64_t blocks{};
    bool settled{};
    // The class's second-pass counters (SelectionCounters).
    std::uint32_t second_pass_runs{};
    std::uint32_t second_pass_chosen{};
    std::uint32_t second_pass_dropped{};
    std::uint32_t second_pass_failed{};
    // The input stage (ReceiveInputStage): the stream's delay (the pre-filter's group delay,
    // plus the canceller's when it is on), and what the canceller tracked.
    std::size_t stage_delay_samples{};
    std::uint32_t cw_births{};
    std::uint32_t cw_refused{};
    std::uint64_t cw_cancelled_samples{};
    std::string cw_lines{"none"}; // the frequencies of the lines born, in Hz, comma-separated
};

#if M110_CW_TONE_CANCELLER
// The frequencies of the lines the canceller birthed, to a tenth of a hertz, comma-separated;
// "none" when it birthed none. For the summary lines, so a birth can be placed on the band.
[[nodiscard]] std::string cw_born_lines(const ::modem::m110a::CwToneCanceller& canceller);
// kg7hf/modem-core-full#114: the receiver's 75 bps group quality counters as one line of
// fields (groups=, bad_groups=, group_error_bins=, group_margin_bins=), for the calibration of
// the thresholds; the same line in the whole-burst and the live summaries.
[[nodiscard]] std::string group_quality_line(const ::modem::m110a::BodyReceiveCounters& counters);
#endif

// Runs the capture through the live receive path and prints each burst's report
// to `out` under the m110_rx_decode contract (burst=, payload_hex=, eom=,
// exact_payload=).
[[nodiscard]] LiveReceiverSummary run_live_receiver(const LiveReceiverOptions& options, std::span<const float> samples, std::FILE* out);

} // namespace campaign_tools
