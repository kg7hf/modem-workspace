// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

#include "modem/m110a/body_waveform.hpp"
#include "modem/m110a/demapper.hpp"
#include "modem/m110a/receiver.hpp"
#include "modem/m110a/synchronization.hpp"
#include "modem/m110a/transmitter.hpp"
#include "modem/m110a/turbo_burst_decoder.hpp"
#include "modem/m110a/turbo_equalizer.hpp"
#include "modem/common/bits.hpp"
#include "modem/common/convert.hpp"
#include "modem/common/dsp/timing_recovery.hpp"
#include "modem/common/fec/convolutional_k7.hpp"
#include "modem/common/fec/siso_decoder.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <charconv>
#include <cmath>
#include <complex>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <limits>
#include <span>
#include <string>
#include <string_view>
#include <tuple>
#include <utility>
#include <vector>

namespace modem_app
{

using ::modem::common::BitSpan;
using ::modem::common::BodyInterleave;
using ::modem::common::DataRate;
using ::modem::common::IQSample;
using ::modem::common::IQSampleSpan;
using ::modem::common::Result;
using ::modem::common::SampleSpan;
using ::modem::common::Status;
using ::modem::common::StatusCode;
using ::modem::common::TimingRecoveryConfig;
using ::modem::common::advance_by;
using ::modem::common::approx_real;
using ::modem::common::as_real;
using ::modem::common::low_bits;
using ::modem::common::narrow;
using ::modem::common::popcount_as;
using ::modem::common::round_to;
using ::modem::common::to_offset;
using ::modem::common::to_subscript;
using ::modem::common::widen;
using ::modem::common::make_root_raised_cosine_taps;
using ::modem::common::matched_filter_and_recover_timing;
using ::modem::common::siso_alpha_scratch_size;
using ::modem::common::siso_decode_rate_half;
using ::modem::common::viterbi_decode_rate_half;
using ::modem::m110a::BodyAcquisition;
using ::modem::m110a::BodyAcquisitionConfig;
using ::modem::m110a::BodyAdaptiveReceiver;
using ::modem::m110a::BodyBlockPlan;
using ::modem::m110a::BodyDataEqualizer;
using ::modem::m110a::BodyDecodeState;
using ::modem::m110a::BodyDelaySpreadProfile;
using ::modem::m110a::BodyDesignatorState;
using ::modem::m110a::BodyEncodeState;
using ::modem::m110a::BodyEomMatch;
using ::modem::m110a::BodyMode;
using ::modem::m110a::BodyReceiverGeometry;
using ::modem::m110a::TurboAnchor;
using ::modem::m110a::TurboBurstDecoder;
using ::modem::m110a::TurboBurstInputs;
using ::modem::m110a::TurboBurstOptions;
using ::modem::m110a::TurboBurstScheduleEvent;
using ::modem::m110a::TurboBurstScheduleObserver;
using ::modem::m110a::TurboBurstScheduleReport;
using ::modem::m110a::TurboBurstStorage;
using ::modem::m110a::TurboEqualizer;
using ::modem::m110a::TurboEqualizerWorkspace;
using ::modem::m110a::TurboIterationObserver;
using ::modem::m110a::TurboIterationReport;
using ::modem::m110a::TurboProbeRows;
using ::modem::m110a::TurboSeedFrequency;
using ::modem::m110a::acquire_body_preamble;
using ::modem::m110a::body_audio_sample_rate_hz;
using ::modem::m110a::body_block_plan;
using ::modem::m110a::body_block_soft_metrics;
using ::modem::m110a::body_carrier_hz;
using ::modem::m110a::body_payload_bits;
using ::modem::m110a::body_preamble_acquisition_prefix_symbols;
using ::modem::m110a::body_preamble_symbols;
using ::modem::m110a::body_receiver_carrier_integral_gain;
using ::modem::m110a::body_receiver_carrier_proportional_gain;
using ::modem::m110a::body_receiver_collapse_absolute_threshold;
using ::modem::m110a::body_receiver_equalizer_step;
using ::modem::m110a::body_receiver_equalizer_step_for;
using ::modem::m110a::body_carrier_radians_per_sample;
using ::modem::m110a::body_symbol_rate;
using ::modem::m110a::body_symbol_rate_baud;
using ::modem::m110a::body_transmission_plan;
using ::modem::m110a::decode_body_block;
using ::modem::m110a::decode_body_burst_turbo;
using ::modem::m110a::encode_body_block;
using ::modem::m110a::estimate_body_preamble_delay_spread;
using ::modem::m110a::find_body_eom;
using ::modem::m110a::generate_body_preamble;
using ::modem::m110a::generate_body_transmission_audio;
using ::modem::m110a::pack_body_payload;
using ::modem::m110a::psk8_hard_demapper;
using ::modem::m110a::psk8_symbol;
using ::modem::m110a::select_body_receiver_geometry;
using ::modem::m110a::turbo_burst_layout;


constexpr float pi = 3.14159265358979323846F;
constexpr std::size_t audio_samples_per_symbol = body_audio_sample_rate_hz / body_symbol_rate_baud;
constexpr std::size_t timing_filter_span_symbols = 8U;
constexpr std::size_t timing_filter_taps = timing_filter_span_symbols * audio_samples_per_symbol + 1U;

// EXPERIMENT: runtime tuning overrides for the 300L low-rate parameter sweep.
// Default to the shipped constants so an un-flagged run is byte-identical.
// g_force_geometry: 0=auto (measured), 1=short {24,12,8}, 2=long {32,6,14}.
static float g_eq_step = body_receiver_equalizer_step;
static bool g_eq_step_overridden = false;
static float g_carrier_pgain = body_receiver_carrier_proportional_gain;
static float g_carrier_igain = body_receiver_carrier_integral_gain;
static int g_force_geometry = 0;
// EXPERIMENT (4800-U fading diversity): override the equalizer feedback-tap count.
// -1 = unset = the measured geometry's feedback (byte-identical default). 0 turns
// the CIR MMSE-DFE into a pure LINEAR MMSE equalizer, which COMBINES the delayed
// path as diversity instead of CANCELLING it as ISI (the 2 ms echo sits ~4.8
// symbols out, inside the default 8-tap feedback span, so the DFE throws its
// energy away). Diagnostic-only: the shippable 4800 override lives in the core
// entry, gated to 4800 + a non-adaptive engine.
static int g_force_feedback = -1;
// Diagnostic genie (WBS 6.7): train the main equalization pass on the TRUE
// transmitted symbols instead of its own decisions. Not a shippable receiver -
// it needs the reference payload - but it separates receiver-side decision/
// tracking loss (fixable) from channel/noise information loss (fundamental):
// if the deep-fade seeds still fail with perfect training, the fade destroyed
// the information. Requires --expect-file (the reference tribits).
static bool g_genie_supervised = false;
// WBS 6.16 S7: route the uncoded 4800 block through the reduced-state sequence
// detector (core/sequence_detector) instead of the MMSE-DFE. With --genie-supervised
// it uses a per-frame genie CIR (measures the detector ceiling). Default off.
static bool g_mlse = false;
// ORACLE-ACQ PROOF (4800-U fading, echo-anchored seeds; the serial-tone analog of
// rev-D's --oracle-acq --bypass-data-start): shift the acquired anchor N whole
// symbols EARLIER before training/decoding. On the 2 ms conformance channel the
// direct path sits 4.8 symbols before an echo anchor, so --oracle-anchor-shift 5
// places the direct at the cursor and the echo at +9.6 T/2 postcursor. Feeds
// channel knowledge in (not a receiver) to prove the failure is acquisition-
// limited. 0 = off (byte-identical default).
static int g_oracle_anchor_shift = 0;
// DATA-AIDED RE-ANCHOR (4800-U fading, EXP-ACQ-01; the serial-tone form of the
// rev-D WID-0 data-aided acquisition). A burst whose preamble shows a single
// path (delay_spread 0) is PROVISIONAL: on the 2-path fading channel it may be
// anchored on the ECHO while the direct path is in a fade, and when the direct
// emerges mid-burst it sits ~10 T/2 taps BEFORE the cursor, outside the CIR
// support, and the decode collapses. The receiver's own known-content check
// (the per-block probe residual the CIR walk measures on the known probe
// symbols) exposes that collapse without any reference. When a provisional
// burst fails the check, the burst is re-decoded under earlier anchors
// (shift_min..shift_max symbols) and the candidate that cuts the mean probe
// residual to reanchor_ratio of the original is adopted; otherwise the original
// decode stands. Default off = byte-identical.
static bool g_reanchor = false;
static float g_reanchor_trigger = 0.15F;   // mirrors SerialBurstDecodeOptions::reanchor_trigger
static float g_reanchor_ratio = 0.5F;
static int g_reanchor_shift_min = 3;
static int g_reanchor_shift_max = 8;
// DECISION-DIRECTED RE-EQUALIZATION for the uncoded 4800 block (EXP-ACQ-02):
// the coded modes' iterative pass with the hard 8-PSK decisions of the previous
// pass standing in for the re-encoded reference (no FEC to clean them). Each
// iteration restarts the receiver at the block's entry state and re-equalizes
// the block SUPERVISED on the previous pass's decisions, so every probe row's
// data regressors are decided symbols instead of the walk's contaminated
// pass-1 decisions - a realizable approximation of the genie-supervised
// channel estimate. With --mlse the supervised pass routes through the
// sequence detector (decision-directed CIR). 0 = off (byte-identical).
static int g_dd_iterations = 0;
static bool g_dd_carry = false;
// GEOMETRY RACE (EXP-ACQ-03): decode the burst under BOTH equalizer geometries
// (short 24/12/8 and long 32/6/14) and keep the one with the lower measured
// probe residual. On the 2 ms channel the echo's raised-cosine tail sits at the
// edge of the short window; the long window holds it but loses on deep-fade
// blocks, and neither wins everywhere (measured). Combined with --reanchor the
// re-anchor candidates race both geometries too. Default off (byte-identical).
static bool g_geometry_race = false;
// SINGLE-PATH GATE (mirrors SerialBurstDecodeOptions::single_path_gate and
// single_path_confirm_residual; the rationale and the measured bound are there).
// With --reanchor or --geometry-race on, a PROVISIONAL 4800 burst whose every
// block probe residual is at or below the bound is a confirmed single path: it
// is re-decoded without --mlse under the same geometry, that decode is adopted,
// and the race and the re-anchor are skipped. On by default so the flagged route
// matches the core entry; --no-single-path-gate reproduces the ungated route.
static bool g_single_path_gate = true;
static float g_single_path_confirm_residual = 0.025F;  // mirrors SerialBurstDecodeOptions::single_path_confirm_residual
// EXP-ACQ-04: CIR walk ridge-to-prior scale (BodyAdaptiveReceiver::set_cir_prior_scale).
static float g_cir_prior_scale = 1.0F;
// Genie data-aided channel estimation (G-DA-CE experiment,
// docs/process/M110-genie-ceiling-experiment.md). Turbo engine only: feeds the
// TRUE transmitted symbols into solve_anchor's CIR least-squares rows (perfect
// data-aided estimation) while leaving detection/decoding on the real beliefs,
// so it isolates channel-ESTIMATION headroom within the receiver's own model.
// Requires --expect-file (the reference tribits) and --equalizer siso --fec siso.
// Unlike --genie-supervised it does NOT leak truth into the DFE/carrier.
static bool g_genie_data_aided_ce = false;
// Errors-in-variables / EM channel estimation (CE-R2 realizable experiment,
// docs/process/M110-genie-ceiling-experiment.md). Adds the soft-regressor
// covariance to the CIR normal-matrix diagonal (E[X^H X] form) so the estimator
// stops attenuating taps built from uncertain symbols. Realizable (uses only
// decoder posteriors); targets the G-DA-CE gap. Off = shipped decode.
static bool g_turbo_eiv = false;
// CE-R2b strict EM: uniform (noise-only) weighting so the posterior covariance is
// the only uncertainty term (--turbo-eiv-strict sets this and g_turbo_eiv).
static bool g_turbo_eiv_uniform = false;
// CE-R3 forward/backward CIR smoothing strength (0 = off = shipped decode).
static float g_turbo_cir_smoothing = 0.0F;
// CE-R3b adaptive (Doppler-aware) smoothing sensitivity (0 = fixed smoother).
static float g_turbo_cir_adaptive = 0.0F;
// CE-R3c: noise-floor-relative adaptive smoothing (needs --turbo-cir-adaptive).
static bool g_turbo_cir_noise_aware = false;
// Tunable iterative (hard-turbo) decode-loop params (default = shipped values), so
// the loop's headroom can be swept held-out without a rebuild per value.
static std::size_t g_iter_max = 6U;
static float g_iter_gate = 0.25F;
// --anchor-minimum N: the anchor's minimum path delay for every engine (0: the engine's own, see host_acquisition_config).
static std::size_t g_anchor_minimum = 0U;
// WBS 6.16 S0 diagnostics (defaults reproduce the shipped decode byte-for-byte):
//   --force-frequency-hz X   train the preamble at a KNOWN carrier offset (the
//                            bench commands 0 Hz) with the frequency race
//                            disabled, separating frequency-race loss from
//                            equalizer loss;
//   --no-frequency-race      keep the acquisition estimate, skip the race;
//   --collapse-absolute T    add the CIR family's absolute-outage term to the
//                            adaptive collapse retrain (T = 0.9 mirrors it);
//   --diag-lag-profile       print the delay-spread estimator's lag-power
//                            profile and the race escalation flag.
static bool g_force_frequency = false;
static float g_force_frequency_hz = 0.0F;
static bool g_no_frequency_race = false;
static float g_collapse_absolute = body_receiver_collapse_absolute_threshold;
static bool g_diag_lag_profile = false;
// --diag-turbo: one line per channel anchor per turbo iteration (rows, ridge,
// noise, power, strongest taps, and the frame's reference symbol errors).
static bool g_diag_turbo = false;
// WBS 6.16 S1 engine selection: --equalizer adaptive|cir (default adaptive =
// the shipped receiver, byte-identical; cir = the runtime-selected
// channel-estimate MMSE-DFE engine, host builds only).
static BodyDataEqualizer g_equalizer_engine = BodyDataEqualizer::adaptive;
// WBS 6.16 S2a candidate: --anchor earliest re-anchors the acquired burst to
// the earliest significant propagation path (the default acquisition anchors
// on whichever path correlated strongest, which on a two-equal-path channel
// is the ECHO about a third of the time; the direct path then sits at a
// negative lag the delay-spread estimator never searches and the equalizer
// geometry cannot reach).
static bool g_anchor_earliest = true; // S2c: the promoted default; --anchor acquired restores the pre-6.16 scan
// WBS 6.16 S3: FEC engine for the continuous whole-transmission pass at the
// end of decode_burst(). false = viterbi_decode_rate_half (the shipped,
// byte-identical default); true = the max-log-MAP SISO decoder's hard
// decisions (--fec siso), the drop-in that a turbo equalizer will iterate.
static bool g_fec_siso = false;
// WBS 6.16 S4: --equalizer siso runs the host-driven LMMSE-SIC turbo
// equalizer (core/turbo_equalizer.hpp) over the whole burst instead of the
// per-block loop; --turbo-iterations N bounds the passes (early exit when the
// decoder's hard decisions settle) and --turbo-reestimate on|off selects
// whether iterations >= 2 re-solve the channel anchors with soft data rows.
static std::size_t g_turbo_iterations = 4U;
static bool g_turbo_reestimate = true;
// --turbo-seed-frequency arbitrate|tracker|acquisition: where the engine's
// seed anchor ramps from (see TurboSeedFrequency).
static TurboSeedFrequency g_turbo_seed_frequency = TurboSeedFrequency::arbitrate;
// --turbo-noise held|fitted: hold the seed's noise estimate through the
// probe-only iteration (default) or let every anchor's fit residual update it.
static bool g_turbo_noise_fitted = false;
// --turbo-rows auto|clean|weighted: iteration-1 anchor rows (see TurboProbeRows).
static TurboProbeRows g_turbo_rows = TurboProbeRows::automatic;
// --turbo-probe-noise on|off: per-frame probe-residual noise tracking that
// raises the held seed-noise scalar where a fade's local SINR falls below the
// preamble average (see TurboEqualizerOptions::probe_noise_tracking). Off by
// default so the shipped decode is unchanged.
static bool g_turbo_probe_noise = false;
// --turbo-extrinsic-damping F: scale the SISO decoder's extrinsic feedback to
// the equalizer by F in (0, 1] (see TurboEqualizerOptions::extrinsic_damping).
// 1.0 (default) reproduces the shipped decode.
static float g_turbo_extrinsic_damping = 1.0F;
// --turbo-log-map on|off: run the SISO decoder as exact log-MAP (max*) instead
// of max-log (see TurboEqualizerOptions::log_map). Off reproduces the shipped
// decode.
static bool g_turbo_log_map = false;

struct WavData
{
    std::uint32_t sample_rate_hz{};
    std::vector<float> samples;
};

struct Burst
{
    std::size_t first_sample{};
    std::size_t last_sample{};
};

struct AcquisitionCandidate
{
    BodyAcquisition acquisition{};
    std::size_t timing_phase{};
    float final_timing_correction{};
    bool fractionally_spaced{};
    bool valid{};
};

struct DecodedPayload
{
    std::vector<std::uint8_t> bytes;
    BodyEomMatch eom{};
};

struct ExpectedPayload
{
    std::vector<std::uint8_t> bytes;
    std::size_t minimum_exact_matches{1U};
    bool enabled{};
};

struct ForcedMode
{
    BodyMode mode{};
    bool enabled{};
};

struct ReferenceTransmission
{
    std::vector<std::uint8_t> body_tribits;
    bool enabled{};
};

static bool read_exact(std::ifstream& input, void* destination, std::size_t bytes)
{
    input.read(static_cast<char*>(destination), narrow<std::streamsize>(bytes));
    return input.good();
}

static bool skip_bytes(std::ifstream& input, std::uint32_t bytes)
{
    input.seekg(widen<std::streamoff>(bytes + (bytes & 1U)), std::ios::cur);
    return input.good();
}

static bool read_binary_file(std::string_view path, std::vector<std::uint8_t>& bytes)
{
    std::ifstream input{path.data(), std::ios::binary | std::ios::ate};

    if (!input)
    {
        return false;
    }

    const std::streamoff end = input.tellg();

    if (end < 0)
    {
        return false;
    }

    bytes.resize(narrow<std::size_t>(end));
    input.seekg(0, std::ios::beg);

    if (!bytes.empty())
    {
        input.read(reinterpret_cast<char*>(bytes.data()), narrow<std::streamsize>(bytes.size()));
    }

    return input.good();
}

static bool parse_positive_size(std::string_view text, std::size_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{}&& result.ptr == text.data() + text.size()&& value > 0U;
}

static float parse_float_arg(const char* text) noexcept
{
    float value = 0.0F;
    std::from_chars(text, text + std::strlen(text), value);
    return value;
}

static bool parse_forced_mode(std::string_view text, BodyMode& mode) noexcept
{
    if (text.size() < 2U)
    {
        return false;
    }

    const char interleave = text.back();
    const auto rate_text = text.substr(0U, text.size() - 1U);
    std::uint32_t rate{};
    const auto result = std::from_chars(rate_text.data(), rate_text.data() + rate_text.size(), rate);

    if (result.ec != std::errc{} || result.ptr != rate_text.data() + rate_text.size())
    {
        return false;
    }

    switch (rate)
    {
        case 75U:
            mode.data_rate = DataRate::bps75;
            break;

        case 150U:
            mode.data_rate = DataRate::bps150;
            break;

        case 300U:
            mode.data_rate = DataRate::bps300;
            break;

        case 600U:
            mode.data_rate = DataRate::bps600;
            break;

        case 1200U:
            mode.data_rate = DataRate::bps1200;
            break;

        case 2400U:
            mode.data_rate = DataRate::bps2400;
            break;

        case 4800U:
            mode.data_rate = DataRate::bps4800;
            break;

        default:
            return false;
    }

    if (interleave == 'S' && rate != 4800U)
    {
        mode.interleave = BodyInterleave::short_block;
        return true;
    }

    if (interleave == 'L' && rate != 4800U)
    {
        mode.interleave = BodyInterleave::long_block;
        return true;
    }

    if (interleave == 'U' && rate == 4800U)
    {
        mode.interleave = BodyInterleave::zero;
        return true;
    }

    return false;
}

static bool parse_decode_options(int argc, char** argv, ExpectedPayload& expected, std::size_t& maximum_clipped_samples, ForcedMode& forced_mode, bool& single_burst)
{
    for (int index = 2; index < argc; ++index)
    {
        const std::string_view option{argv[index]};

        if ((option == "--expect-ascii" || option == "--expect-file") && index + 1 >= argc)
        {
            return false;
        }

        if (option == "--single-burst")
        {
            // Statistical campaigns at low SNR carry one known transmission
            // whose deep fades would otherwise split the energy gate into
            // fragments; treat the whole capture as a single burst so the
            // receiver, not the host gating heuristic, is what is measured.
            single_burst = true;
        }
        else if (option == "--genie-supervised")
        {
            g_genie_supervised = true;
        }
        else if (option == "--genie-ce" || option == "--genie-da-ce")
        {
            // Unified genie-ladder flag; --genie-da-ce kept as a deprecated alias
            // (docs/experimental/genie-ladder-consolidation.md).
            g_genie_data_aided_ce = true;
        }
        else if (option == "--turbo-eiv")
        {
            g_turbo_eiv = true;
        }
        else if (option == "--turbo-eiv-strict")
        {
            g_turbo_eiv = true;
            g_turbo_eiv_uniform = true;
        }
        else if (option == "--turbo-cir-smoothing")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            g_turbo_cir_smoothing = parse_float_arg(argv[++index]);
        }
        else if (option == "--turbo-cir-adaptive")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            g_turbo_cir_adaptive = parse_float_arg(argv[++index]);
        }
        else if (option == "--turbo-cir-noise-aware")
        {
            g_turbo_cir_noise_aware = true;
        }
        else if (option == "--iter-max")
        {
            if (index + 1 >= argc || !parse_positive_size(argv[++index], g_iter_max))
            {
                return false;
            }
        }
        else if (option == "--no-iterative")
        {
            // No iterative re-encode pass: the first decode of each block stands.
            g_iter_max = 0U;
        }
        else if (option == "--anchor-minimum")
        {
            if (index + 1 >= argc || !parse_positive_size(argv[++index], g_anchor_minimum))
            {
                return false;
            }
        }
        else if (option == "--iter-gate")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            g_iter_gate = parse_float_arg(argv[++index]);
        }
        else if (option == "--expect-ascii")
        {
            if (expected.enabled)
            {
                return false;
            }

            const std::string_view text{argv[++index]};
            expected.bytes.assign(text.begin(), text.end());
            expected.enabled = true;
        }
        else if (option == "--expect-file")
        {
            if (expected.enabled || !read_binary_file(argv[++index], expected.bytes))
            {
                return false;
            }

            expected.enabled = true;
        }
        else if (option == "--minimum-exact")
        {
            if (index + 1 >= argc || !parse_positive_size(argv[++index], expected.minimum_exact_matches))
            {
                return false;
            }
        }
        else if (option == "--maximum-clipped")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            const std::string_view value{argv[++index]};
            const auto result = std::from_chars(value.data(), value.data() + value.size(), maximum_clipped_samples);

            if (result.ec != std::errc{} || result.ptr != value.data() + value.size())
            {
                return false;
            }
        }
        else if (option == "--force-mode")
        {
            if (forced_mode.enabled || index + 1 >= argc || !parse_forced_mode(argv[++index], forced_mode.mode))
            {
                return false;
            }

            forced_mode.enabled = true;
        }
        else if (option == "--eq-step")
        {
            if (index + 1 >= argc) { return false; }
            g_eq_step = parse_float_arg(argv[++index]);
            g_eq_step_overridden = true;
        }
        else if (option == "--carrier-pgain")
        {
            if (index + 1 >= argc) { return false; }
            g_carrier_pgain = parse_float_arg(argv[++index]);
        }
        else if (option == "--carrier-igain")
        {
            if (index + 1 >= argc) { return false; }
            g_carrier_igain = parse_float_arg(argv[++index]);
        }
        else if (option == "--force-geometry")
        {
            if (index + 1 >= argc) { return false; }
            const std::string_view value{argv[++index]};
            g_force_geometry = value == "short" ? 1 : (value == "long" ? 2 : 0);
        }
        else if (option == "--force-feedback")
        {
            if (index + 1 >= argc) { return false; }
            g_force_feedback = static_cast<int>(parse_float_arg(argv[++index]));
        }
        else if (option == "--mlse")
        {
            g_mlse = true;
        }
        else if (option == "--oracle-anchor-shift")
        {
            if (index + 1 >= argc) { return false; }
            g_oracle_anchor_shift = static_cast<int>(parse_float_arg(argv[++index]));
        }
        else if (option == "--reanchor")
        {
            g_reanchor = true;
        }
        else if (option == "--reanchor-trigger")
        {
            if (index + 1 >= argc) { return false; }
            g_reanchor_trigger = parse_float_arg(argv[++index]);
        }
        else if (option == "--reanchor-ratio")
        {
            if (index + 1 >= argc) { return false; }
            g_reanchor_ratio = parse_float_arg(argv[++index]);
        }
        else if (option == "--reanchor-shifts")
        {
            if (index + 2 >= argc) { return false; }
            g_reanchor_shift_min = static_cast<int>(parse_float_arg(argv[++index]));
            g_reanchor_shift_max = static_cast<int>(parse_float_arg(argv[++index]));
        }
        else if (option == "--dd-iter")
        {
            if (index + 1 >= argc) { return false; }
            g_dd_iterations = static_cast<int>(parse_float_arg(argv[++index]));
        }
        else if (option == "--geometry-race")
        {
            g_geometry_race = true;
        }
        else if (option == "--no-single-path-gate")
        {
            g_single_path_gate = false;
        }
        else if (option == "--single-path-residual")
        {
            if (index + 1 >= argc) { return false; }
            g_single_path_confirm_residual = parse_float_arg(argv[++index]);
        }
        else if (option == "--dd-carry")
        {
            g_dd_carry = true;
        }
        else if (option == "--cir-prior-scale")
        {
            if (index + 1 >= argc) { return false; }
            g_cir_prior_scale = parse_float_arg(argv[++index]);
        }
        else if (option == "--force-frequency-hz")
        {
            if (index + 1 >= argc) { return false; }
            g_force_frequency_hz = parse_float_arg(argv[++index]);
            g_force_frequency = true;
        }
        else if (option == "--no-frequency-race")
        {
            g_no_frequency_race = true;
        }
        else if (option == "--collapse-absolute")
        {
            if (index + 1 >= argc) { return false; }
            g_collapse_absolute = parse_float_arg(argv[++index]);
        }
        else if (option == "--diag-turbo")
        {
            g_diag_turbo = true;
        }
        else if (option == "--diag-lag-profile")
        {
            g_diag_lag_profile = true;
        }
        else if (option == "--equalizer")
        {
            if (index + 1 >= argc) { return false; }
            const std::string_view value{argv[++index]};

            if (value == "adaptive")
            {
                g_equalizer_engine = BodyDataEqualizer::adaptive;
            }
            else if (value == "cir")
            {
                g_equalizer_engine = BodyDataEqualizer::cir_mmse;
            }
            else if (value == "siso")
            {
                g_equalizer_engine = BodyDataEqualizer::lmmse_siso;
            }
            else
            {
                return false;
            }
        }
        else if (option == "--turbo-iterations")
        {
            if (index + 1 >= argc || !parse_positive_size(argv[++index], g_turbo_iterations))
            {
                return false;
            }
        }
        else if (option == "--turbo-seed-frequency")
        {
            if (index + 1 >= argc)
            {
                std::fprintf(stderr, "--turbo-seed-frequency needs arbitrate|tracker|acquisition\n");
                return false;
            }

            const std::string_view choice{argv[++index]};

            if (choice == "arbitrate")
            {
                g_turbo_seed_frequency = TurboSeedFrequency::arbitrate;
            }
            else if (choice == "tracker")
            {
                g_turbo_seed_frequency = TurboSeedFrequency::tracker;
            }
            else if (choice == "acquisition")
            {
                g_turbo_seed_frequency = TurboSeedFrequency::acquisition;
            }
            else
            {
                std::fprintf(stderr, "--turbo-seed-frequency needs arbitrate|tracker|acquisition\n");
                return false;
            }
        }
        else if (option == "--turbo-rows")
        {
            if (index + 1 >= argc)
            {
                std::fprintf(stderr, "--turbo-rows needs auto|clean|weighted\n");
                return false;
            }

            const std::string_view choice{argv[++index]};

            if (choice == "auto")
            {
                g_turbo_rows = TurboProbeRows::automatic;
            }
            else if (choice == "clean")
            {
                g_turbo_rows = TurboProbeRows::clean;
            }
            else if (choice == "weighted")
            {
                g_turbo_rows = TurboProbeRows::weighted;
            }
            else
            {
                std::fprintf(stderr, "--turbo-rows needs auto|clean|weighted\n");
                return false;
            }
        }
        else if (option == "--turbo-noise")
        {
            if (index + 1 >= argc)
            {
                std::fprintf(stderr, "--turbo-noise needs held|fitted\n");
                return false;
            }

            const std::string_view choice{argv[++index]};

            if (choice == "held")
            {
                g_turbo_noise_fitted = false;
            }
            else if (choice == "fitted")
            {
                g_turbo_noise_fitted = true;
            }
            else
            {
                std::fprintf(stderr, "--turbo-noise needs held|fitted\n");
                return false;
            }
        }
        else if (option == "--turbo-reestimate")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            const std::string_view value{argv[++index]};

            if (value == "on")
            {
                g_turbo_reestimate = true;
            }
            else if (value == "off")
            {
                g_turbo_reestimate = false;
            }
            else
            {
                return false;
            }
        }
        else if (option == "--turbo-probe-noise")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            const std::string_view value{argv[++index]};

            if (value == "on")
            {
                g_turbo_probe_noise = true;
            }
            else if (value == "off")
            {
                g_turbo_probe_noise = false;
            }
            else
            {
                std::fprintf(stderr, "--turbo-probe-noise needs on|off\n");
                return false;
            }
        }
        else if (option == "--turbo-extrinsic-damping")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            g_turbo_extrinsic_damping = parse_float_arg(argv[++index]);

            if (!(g_turbo_extrinsic_damping > 0.0F) || g_turbo_extrinsic_damping > 1.0F)
            {
                std::fprintf(stderr, "--turbo-extrinsic-damping needs a value in (0, 1]\n");
                return false;
            }
        }
        else if (option == "--turbo-log-map")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            const std::string_view value{argv[++index]};

            if (value == "on")
            {
                g_turbo_log_map = true;
            }
            else if (value == "off")
            {
                g_turbo_log_map = false;
            }
            else
            {
                std::fprintf(stderr, "--turbo-log-map needs on|off\n");
                return false;
            }
        }
        else if (option == "--anchor")
        {
            if (index + 1 >= argc) { return false; }
            const std::string_view value{argv[++index]};

            if (value == "earliest")
            {
                g_anchor_earliest = true;
            }
            else if (value == "acquired")
            {
                g_anchor_earliest = false;
            }
            else
            {
                return false;
            }
        }
        else if (option == "--fec")
        {
            if (index + 1 >= argc)
            {
                return false;
            }

            const std::string_view value{argv[++index]};

            if (value == "siso")
            {
                g_fec_siso = true;
            }
            else if (value == "viterbi")
            {
                g_fec_siso = false;
            }
            else
            {
                return false;
            }
        }
        else
        {
            return false;
        }
    }

    return expected.enabled && !expected.bytes.empty();
}

static bool read_supported_wav(std::string_view path, WavData& wav)
{
    std::ifstream input{path.data(), std::ios::binary};
    std::array<char, 4> id{};
    std::uint32_t riff_size{};

    if (!input || !read_exact(input, id.data(), id.size()) || std::memcmp(id.data(), "RIFF", 4U) != 0 || !read_exact(input, &riff_size, sizeof(riff_size)) ||
            !read_exact(input, id.data(), id.size()) || std::memcmp(id.data(), "WAVE", 4U) != 0)
    {
        return false;
    }

    std::uint16_t format{};
    std::uint16_t channels{};
    std::uint16_t bits_per_sample{};
    std::vector<std::uint8_t> data;

    while (input && (format == 0U || data.empty()))
    {
        std::uint32_t chunk_size{};

        if (!read_exact(input, id.data(), id.size()) || !read_exact(input, &chunk_size, sizeof(chunk_size)))
        {
            break;
        }

        if (std::memcmp(id.data(), "fmt ", 4U) == 0)
        {
            std::uint32_t byte_rate{};
            std::uint16_t block_alignment{};

            if (chunk_size < 16U || !read_exact(input, &format, sizeof(format)) || !read_exact(input, &channels, sizeof(channels)) ||
                    !read_exact(input, &wav.sample_rate_hz, sizeof(wav.sample_rate_hz)) || !read_exact(input, &byte_rate, sizeof(byte_rate)) ||
                    !read_exact(input, &block_alignment, sizeof(block_alignment)) || !read_exact(input, &bits_per_sample, sizeof(bits_per_sample)) ||
                    (chunk_size > 16U && !skip_bytes(input, chunk_size - 16U)))
            {
                return false;
            }
        }
        else if (std::memcmp(id.data(), "data", 4U) == 0)
        {
            data.resize(chunk_size);

            if (!read_exact(input, data.data(), data.size()))
            {
                return false;
            }

            if ((chunk_size & 1U) != 0U)
            {
                input.seekg(1, std::ios::cur);

                if (!input.good())
                {
                    return false;
                }
            }
        }
        else if (!skip_bytes(input, chunk_size))
        {
            return false;
        }
    }

    if (channels != 1U || wav.sample_rate_hz != body_audio_sample_rate_hz || data.empty())
    {
        return false;
    }

    if (format == 3U && bits_per_sample == 32U && data.size() % sizeof(float) == 0U)
    {
        wav.samples.resize(data.size() / sizeof(float));
        std::memcpy(wav.samples.data(), data.data(), data.size());
        return true;
    }

    if (format == 1U && bits_per_sample == 16U && data.size() % sizeof(std::int16_t) == 0U)
    {
        wav.samples.resize(data.size() / sizeof(std::int16_t));

        for (std::size_t index = 0U; index < wav.samples.size(); ++index)
        {
            std::int16_t sample{};
            std::memcpy(&sample, data.data() + index * sizeof(sample), sizeof(sample));
            wav.samples[index] = as_real(sample) / 32768.0F;
        }

        return true;
    }

    if (format == 1U && bits_per_sample == 24U && data.size() % 3U == 0U)
    {
        wav.samples.resize(data.size() / 3U);

        for (std::size_t index = 0U; index < wav.samples.size(); ++index)
        {
            const auto offset = index * 3U;
            const std::uint32_t byte0 = data[offset];
            const std::uint32_t byte1 = data[offset + 1U];
            const std::uint32_t byte2 = data[offset + 2U];
            auto sample = narrow<std::int32_t>(byte0 | (byte1 << 8U) | (byte2 << 16U));

            if ((sample & 0x00800000) != 0)
            {
                sample -= 0x01000000; // sign-extend the 24-bit two's-complement sample
            }

            wav.samples[index] = as_real(sample) / 8388608.0F;
        }

        return true;
    }

    return false;
}

static std::vector<Burst> detect_bursts(SampleSpan samples)
{
    constexpr std::size_t window_samples = body_audio_sample_rate_hz / 100U;
    constexpr std::size_t merge_gap_samples = body_audio_sample_rate_hz / 2U;
    constexpr std::size_t margin_samples = body_audio_sample_rate_hz / 4U;
    std::vector<float> rms((samples.size() + window_samples - 1U) / window_samples);
    float maximum_rms{};

    for (std::size_t window = 0U; window < rms.size(); ++window)
    {
        const auto first = window * window_samples;
        const auto count = std::min(window_samples, samples.size() - first);
        float energy{};

        for (std::size_t index = 0U; index < count; ++index)
        {
            energy += samples[first + index] * samples[first + index];
        }

        rms[window] = std::sqrt(energy / as_real(count));
        maximum_rms = std::max(maximum_rms, rms[window]);
    }

    // The gate reference is the 90th percentile of the active windows, not
    // the single loudest one: receiver AGC ramps and Rayleigh fading peaks
    // otherwise raise a maximum-relative threshold above the quieter early
    // part of the same transmission and split it into fragments.
    std::vector<float> active_rms;
    active_rms.reserve(rms.size());

    for (const auto value : rms)
    {
        if (value > 0.005F)
        {
            active_rms.push_back(value);
        }
    }

    auto reference_rms = maximum_rms;

    if (!active_rms.empty())
    {
        const auto percentile_index = (active_rms.size() * 9U) / 10U;
        std::nth_element(active_rms.begin(), advance_by(active_rms.begin(), std::min(percentile_index, active_rms.size() - 1U)), active_rms.end());
        reference_rms = active_rms[std::min(percentile_index, active_rms.size() - 1U)];
    }

    const auto threshold = std::max(0.005F, reference_rms * 0.18F);
    std::vector<Burst> raw;
    bool active{};
    Burst current{};

    for (std::size_t window = 0U; window < rms.size(); ++window)
    {
        if (rms[window] >= threshold && !active)
        {
            current.first_sample = window * window_samples;
            active = true;
        }

        if (rms[window] < threshold && active)
        {
            current.last_sample = std::min(window * window_samples, samples.size());
            raw.push_back(current);
            active = false;
        }
    }

    if (active)
    {
        current.last_sample = samples.size();
        raw.push_back(current);
    }

    std::vector<Burst> merged;

    for (const auto& burst : raw)
    {
        if (!merged.empty() && burst.first_sample <= merged.back().last_sample + merge_gap_samples)
        {
            merged.back().last_sample = burst.last_sample;
        }
        else
        {
            merged.push_back(burst);
        }
    }

    for (auto& burst : merged)
    {
        burst.first_sample = burst.first_sample > margin_samples ? burst.first_sample - margin_samples : 0U;
        burst.last_sample = std::min(samples.size(), burst.last_sample + margin_samples);
    }

    return merged;
}

static IQSample demodulate_symbol(SampleSpan samples, std::size_t first_sample) noexcept
{
    constexpr float carrier_step = body_carrier_radians_per_sample;
    float cosine_energy{};
    float sine_energy{};
    float cross_energy{};
    float cosine_cross{};
    float sine_cross{};

    for (std::size_t index = 0U; index < audio_samples_per_symbol; ++index)
    {
        const auto phase = carrier_step * approx_real(first_sample + index); // absolute index, may pass 2^24
        const auto cosine = std::cos(phase);
        const auto negative_sine = -std::sin(phase);
        const auto sample = samples[first_sample + index];
        cosine_energy += cosine * cosine;
        sine_energy += negative_sine * negative_sine;
        cross_energy += cosine * negative_sine;
        cosine_cross += sample * cosine;
        sine_cross += sample * negative_sine;
    }

    const auto determinant = cosine_energy * sine_energy - cross_energy * cross_energy;
    return {(sine_energy * cosine_cross - cross_energy * sine_cross) / determinant, (cosine_energy * sine_cross - cross_energy * cosine_cross) / determinant};
}

static void mix_to_complex_baseband(SampleSpan samples, std::size_t first_sample, std::size_t last_sample, std::vector<IQSample>& output)
{
    constexpr float carrier_step = body_carrier_radians_per_sample;
    const auto count = last_sample > first_sample ? last_sample - first_sample : 0U;
    output.resize(count);

    for (std::size_t index = 0U; index < count; ++index)
    {
        const auto phase = carrier_step * approx_real(first_sample + index); // absolute index, may pass 2^24
        output[index] = 2.0F * samples[first_sample + index] * std::polar(1.0F, -phase);
    }
}

static void demodulate_symbols(SampleSpan samples, std::size_t first_sample, std::size_t last_sample, std::size_t timing_phase, std::vector<IQSample>& output)
{
    const auto aligned_first = first_sample + timing_phase;
    const auto count = last_sample > aligned_first ? (last_sample - aligned_first) / audio_samples_per_symbol : 0U;
    output.resize(count);

    for (std::size_t symbol = 0U; symbol < count; ++symbol)
    {
        output[symbol] = demodulate_symbol(samples, aligned_first + symbol * audio_samples_per_symbol);
    }
}

// The host acquisition configuration: the shipped scan (0.35 prefix
// correlation floor, 120 Hz, 1200-symbol window) plus the WBS 6.16 S2a
// earliest-path anchor when --anchor earliest is given.
static BodyAcquisitionConfig host_acquisition_config() noexcept
{
    BodyAcquisitionConfig config{body_symbol_rate.per_second_real(), 0.35F, 120.0F, 1200U};
    config.anchor_earliest_path = g_anchor_earliest;

    // The precursor-reach minimum protects the adaptive DFE, whose 24-tap
    // window equalizes a 2 ms precursor path on its own (re-anchoring there
    // only re-rolled a marginal decode: 2400L 10 -> 77 errors). The channel-
    // estimate engines (cir_mmse, lmmse_siso) model a postcursor-heavy support
    // (precursor <= 8 half-symbols) and cannot represent a path 10 half-symbols
    // BEFORE the anchor at all - measured: 600L seed 60016 echo-anchored at
    // +5 symbols decodes 0 errors adaptive, 8,500/11,520 symbol errors on both
    // block engines. For them the earliest path is the only valid anchor, so
    // the minimum drops to the main-lobe exclusion.
    if (g_equalizer_engine != BodyDataEqualizer::adaptive)
    {
        config.anchor_minimum_path_delay_symbols = 3U;
    }

    // An explicit minimum overrides the engine's, so the anchor and engine effects can be measured apart.
    if (g_anchor_minimum != 0U)
    {
        config.anchor_minimum_path_delay_symbols = g_anchor_minimum;
    }

    return config;
}

static AcquisitionCandidate acquire_burst_symbol_spaced(SampleSpan samples, const Burst& burst, std::vector<IQSample>& symbols)
{
    AcquisitionCandidate best{};
    best.acquisition.normalized_correlation = -std::numeric_limits<float>::infinity();
    std::vector<IQSample> candidate_symbols;

    for (std::size_t phase = 0U; phase < audio_samples_per_symbol; ++phase)
    {
        demodulate_symbols(samples, burst.first_sample, burst.last_sample, phase, candidate_symbols);
        const auto acquisition = acquire_body_preamble(candidate_symbols, host_acquisition_config());

        if (acquisition && acquisition.value().normalized_correlation > best.acquisition.normalized_correlation)
        {
            best.acquisition = acquisition.value();
            best.timing_phase = phase;
            best.valid = true;
        }
    }

    if (best.valid)
    {
        demodulate_symbols(samples, burst.first_sample, burst.last_sample, best.timing_phase, symbols);
    }

    return best;
}

static AcquisitionCandidate acquire_burst_fractionally_spaced(SampleSpan samples, const Burst& burst, std::vector<IQSample>& symbols, std::vector<IQSample>& half_symbols)
{
    AcquisitionCandidate candidate{};
    std::vector<IQSample> baseband;
    mix_to_complex_baseband(samples, burst.first_sample, burst.last_sample, baseband);

    if (baseband.size() < timing_filter_taps + audio_samples_per_symbol)
    {
        return candidate;
    }

    std::array<float, timing_filter_taps> taps{};

    if (!make_root_raised_cosine_taps(audio_samples_per_symbol, 0.35F, taps).is_ok())
    {
        return candidate;
    }

    std::vector<IQSample> filtered(baseband.size());
    const auto capacity = baseband.size() / audio_samples_per_symbol;
    symbols.resize(capacity);
    half_symbols.resize(capacity * 2U);
    const TimingRecoveryConfig config{audio_samples_per_symbol, timing_filter_taps - 1U, std::min<std::size_t>(1200U, capacity), 0.08F, 0.20F};
    const auto timing = matched_filter_and_recover_timing(baseband, taps, config, filtered, symbols, half_symbols);

    if (!timing)
    {
        symbols.clear();
        half_symbols.clear();
        return candidate;
    }

    symbols.resize(timing.value().symbols_written);
    half_symbols.resize(timing.value().symbols_written * 2U);
    const auto acquisition = acquire_body_preamble(symbols, host_acquisition_config());
    candidate.timing_phase = timing.value().selected_integer_phase;
    candidate.final_timing_correction = timing.value().final_step_correction;
    candidate.fractionally_spaced = true;

    if (!acquisition)
    {
        return candidate;
    }

    candidate.acquisition = acquisition.value();
    candidate.valid = true;
    return candidate;
}

static AcquisitionCandidate acquire_burst(SampleSpan samples, const Burst& burst, std::vector<IQSample>& symbols, std::vector<IQSample>& half_symbols)
{
    auto fractional_candidate = acquire_burst_fractionally_spaced(samples, burst, symbols, half_symbols);

    if (fractional_candidate.valid)
    {
        return fractional_candidate;
    }

    std::vector<IQSample> symbol_spaced_symbols;
    auto symbol_candidate = acquire_burst_symbol_spaced(samples, burst, symbol_spaced_symbols);

    if (!symbol_candidate.valid || half_symbols.empty())
    {
        symbols = std::move(symbol_spaced_symbols);
        half_symbols.clear();
        return symbol_candidate;
    }

    constexpr float matched_filter_group_delay = as_real(timing_filter_taps - 1U) * 0.5F;
    const auto symbol_center = as_real(symbol_candidate.timing_phase) + as_real(audio_samples_per_symbol - 1U) * 0.5F;
    const auto first_fractional_center = as_real(timing_filter_taps - 1U + fractional_candidate.timing_phase) - matched_filter_group_delay;
    const auto index_offset = (symbol_center - first_fractional_center) / as_real(audio_samples_per_symbol);
    const auto map_index = [index_offset](std::size_t index) noexcept
    {
        // Already rounded and non-negative, so the conversion is exact.
        return round_to<std::size_t>(std::max(0.0F, std::round(approx_real(index) + index_offset)));
    };
    const auto original_preamble_symbol = symbol_candidate.acquisition.first_preamble_symbol;
    symbol_candidate.acquisition.first_preamble_symbol = map_index(symbol_candidate.acquisition.first_preamble_symbol);
    symbol_candidate.acquisition.detected_segment_symbol = map_index(symbol_candidate.acquisition.detected_segment_symbol);
    symbol_candidate.acquisition.first_body_symbol = map_index(symbol_candidate.acquisition.first_body_symbol);
    const auto preamble_symbols = body_preamble_symbols(symbol_candidate.acquisition.recognition.mode.interleave);
    std::vector<std::uint8_t> expected_preamble(preamble_symbols);
    std::ptrdiff_t best_alignment{};
    float best_alignment_score = -std::numeric_limits<float>::infinity();

    if (generate_body_preamble(symbol_candidate.acquisition.recognition.mode, expected_preamble).is_ok())
    {
        for (std::ptrdiff_t alignment = -2; alignment <= 2; ++alignment)
        {
            const auto training_first = symbol_candidate.acquisition.preamble_start_in_buffer ? symbol_candidate.acquisition.first_preamble_symbol
                                        : symbol_candidate.acquisition.detected_segment_symbol;
            const auto shifted_training_first = to_offset(training_first) + alignment;
            const auto shifted_first_body = to_offset(symbol_candidate.acquisition.first_body_symbol) + alignment;

            if (shifted_training_first < 0 || shifted_first_body <= shifted_training_first || shifted_first_body > to_offset(half_symbols.size() / 2U))
            {
                continue;
            }

            const auto training_symbols = to_subscript(shifted_first_body - shifted_training_first);

            if (training_symbols > preamble_symbols)
            {
                continue;
            }

            const auto score_symbols = std::min(training_symbols, body_preamble_acquisition_prefix_symbols);
            const auto expected_offset = preamble_symbols - training_symbols;
            IQSample correlation{};
            float input_energy{};
            const auto frequency_radians = symbol_candidate.acquisition.frequency_offset_hz * 2.0F * pi / body_symbol_rate.per_second_real();

            for (std::size_t index = 0U; index < score_symbols; ++index)
            {
                const auto sample = half_symbols[(to_subscript(shifted_training_first) + index) * 2U + 1U] * std::polar(1.0F, -frequency_radians * as_real(index));
                correlation += sample * std::conj(psk8_symbol(expected_preamble[expected_offset + index]));
                input_energy += std::norm(sample);
            }

            const auto score = std::abs(correlation) / std::sqrt(std::max(input_energy * as_real(score_symbols), 1.0e-12F));

            if (score > best_alignment_score)
            {
                best_alignment_score = score;
                best_alignment = alignment;
            }
            else if (best_alignment_score > 0.0F && score >= best_alignment_score * 0.995F && alignment > best_alignment)
            {
                // Adjacent matched-filter outputs can have effectively equal
                // preamble correlation. Prefer the later decision instant so
                // the final preamble symbol cannot be replayed as body data.
                best_alignment = alignment;
            }
        }
    }

    const auto align_index = [best_alignment](std::size_t index) noexcept
    {
        return to_subscript(std::max<std::ptrdiff_t>(0, to_offset(index) + best_alignment));
    };
    symbol_candidate.acquisition.first_preamble_symbol = align_index(symbol_candidate.acquisition.first_preamble_symbol);
    symbol_candidate.acquisition.detected_segment_symbol = align_index(symbol_candidate.acquisition.detected_segment_symbol);
    symbol_candidate.acquisition.first_body_symbol = align_index(symbol_candidate.acquisition.first_body_symbol);
    constexpr float two_pi = 2.0F * pi;
    const auto frequency_radians = symbol_candidate.acquisition.frequency_offset_hz * two_pi / body_symbol_rate.per_second_real();
    // Absolute sample positions: may pass 2^24 in a long capture, rounding as before.
    const auto mapped_preamble_center = first_fractional_center + approx_real(symbol_candidate.acquisition.first_preamble_symbol * audio_samples_per_symbol);
    const auto original_preamble_center = symbol_center + approx_real(original_preamble_symbol * audio_samples_per_symbol);
    symbol_candidate.acquisition.carrier_phase_radians += frequency_radians * (mapped_preamble_center - original_preamble_center) / as_real(audio_samples_per_symbol);
    symbol_candidate.timing_phase = fractional_candidate.timing_phase;
    symbol_candidate.final_timing_correction = fractional_candidate.final_timing_correction;
    symbol_candidate.fractionally_spaced = true;
    return symbol_candidate;
}

// The payload contract of every verdict this tool prints: the EOM search
// (<= 2 bit errors) and the LSB-first packing are the core's (find_body_eom,
// pack_body_payload), shared with the WBS 6.16 S6 burst decoder.
static Result<DecodedPayload> extract_payload(BitSpan bits)
{
    DecodedPayload payload;
    payload.eom = find_body_eom(bits);
    payload.bytes.resize(body_payload_bits(bits, payload.eom, 2U) / 8U);
    const auto packed = pack_body_payload(bits, 0U, payload.bytes);

    if (!packed.is_ok())
    {
        return packed;
    }

    return payload;
}

static void print_payload(const DecodedPayload& payload)
{
    std::printf("  payload_hex=");

    for (const auto byte : payload.bytes)
    {
        std::printf("%02x", static_cast<unsigned>(byte));
    }

    std::printf("\n  payload_ascii=");

    for (const auto byte : payload.bytes)
    {
        std::putchar(byte >= 0x20U && byte <= 0x7EU ? widen<int>(byte) : '.');
    }

    std::printf("\n  eom=%s eom_bit_errors=%zu\n", payload.eom.bit_errors <= 2U ? "found" : "not-found", payload.eom.bit_errors);
}

static ReferenceTransmission make_reference_transmission(BodyMode mode, std::span<const std::uint8_t> payload)
{
    ReferenceTransmission reference;
    const auto plan_result = body_transmission_plan(mode, payload.size());

    if (!plan_result)
    {
        return reference;
    }

    const auto plan = plan_result.value();
    std::vector<std::uint8_t> framed(plan.framed_bits);
    std::vector<std::uint8_t> transmitted(plan.transmitted_symbols);
    std::vector<std::uint8_t> coded(plan.block.coded_bits);
    std::vector<std::uint8_t> matrix(plan.block.coded_bits);
    std::vector<std::uint8_t> interleaved(plan.block.coded_bits);
    std::vector<float> audio(plan.audio_samples);
    const auto status = generate_body_transmission_audio(plan, payload, {framed, transmitted, coded, matrix, interleaved}, audio);

    if (!status.is_ok())
    {
        return reference;
    }

    reference.body_tribits.assign(advance_by(transmitted.begin(), plan.preamble_symbols), transmitted.end());
    reference.enabled = true;
    return reference;
}

static std::size_t count_symbol_errors(IQSampleSpan equalized, BitSpan expected) noexcept
{
    const auto count = std::min(equalized.size(), expected.size());
    std::size_t errors{};

    for (std::size_t index = 0U; index < count; ++index)
    {
        errors += psk8_hard_demapper(equalized[index]) == expected[index] ? 0U : 1U;
    }

    return errors + std::max(equalized.size(), expected.size()) - count;
}

static void print_symbol_error_profile(IQSampleSpan equalized, BitSpan expected) noexcept
{
    constexpr std::size_t profile_symbols = 720U;
    const auto count = std::min(equalized.size(), expected.size());
    std::printf("  reference_symbol_error_profile=");

    for (std::size_t first = 0U; first < count; first += profile_symbols)
    {
        const auto chunk = std::min(profile_symbols, count - first);
        const auto errors = count_symbol_errors(equalized.subspan(first, chunk), expected.subspan(first, chunk));
        std::printf("%s%zu/%zu", first == 0U ? "" : ",", errors, chunk);
    }

    std::printf("\n");
}

#if M110_BODY_RECEIVER_CIR_ENGINE
// Per-iteration diagnostics of the turbo loop: the decoder's decision churn,
// the a-priori variance the soft cancellation ran with, the LMMSE gain, and
// (with a reference transmission) each block's raw symbol errors on the
// CSI-scaled outputs so the equalizer's convergence is visible separately
// from the decoder's.
class TurboIterationTrace final : public TurboIterationObserver
{
public:
    TurboIterationTrace(const BodyBlockPlan& plan, BitSpan reference) noexcept : mPlan{&plan}, mReference{reference} {}

    void on_iteration(const TurboIterationReport& report) noexcept override;

private:
    const BodyBlockPlan* mPlan{};
    BitSpan mReference{};
};

void TurboIterationTrace::on_iteration(const TurboIterationReport& report) noexcept
{
    std::printf("  turbo_iteration=%zu blocks=%zu changed_bits=%zu mean_apriori_variance=%.4f mean_symbol_gain=%.4f decoder_agreement=%.3f\n", report.iteration, report.blocks,
                report.changed_bits, static_cast<double>(report.mean_apriori_variance), static_cast<double>(report.mean_symbol_gain), static_cast<double>(report.decoder_agreement));
    const auto symbols = mPlan->transmitted_symbols;

    for (std::size_t block = 0U; block < report.blocks; ++block)
    {
        if ((block + 1U) * symbols > mReference.size())
        {
            break;
        }

        const auto errors = count_symbol_errors(report.equalized.subspan(block * symbols, symbols), mReference.subspan(block * symbols, symbols));
        std::printf("  turbo_iteration=%zu block=%zu reference_symbol_errors=%zu/%zu\n", report.iteration, block, errors, symbols);
    }

    if (!g_diag_turbo || report.frames_per_block == 0U)
    {
        return;
    }

    const auto frame_symbols = mPlan->frame_symbols();

    for (std::size_t index = 0U; index < report.anchors.size(); ++index)
    {
        const auto& anchor = report.anchors[index];
        const auto channel = report.anchor_channel.subspan(index * report.anchor_taps, report.support);
        // The three strongest taps (T/2 index, magnitude, phase in degrees).
        std::array<std::size_t, 3U> strongest{};
        std::size_t found = 0U;

        for (std::size_t rank = 0U; rank < strongest.size(); ++rank)
        {
            float best = -1.0F;

            for (std::size_t tap = 0U; tap < channel.size(); ++tap)
            {
                bool taken = false;

                for (std::size_t previous = 0U; previous < found; ++previous)
                {
                    taken = taken || strongest[previous] == tap;
                }

                if (!taken && std::norm(channel[tap]) > best)
                {
                    best = std::norm(channel[tap]);
                    strongest[rank] = tap;
                }
            }

            if (best >= 0.0F)
            {
                ++found;
            }
        }

        std::size_t frame_errors = 0U;
        std::size_t frame_count = 0U;

        if (index > 0U)
        {
            const auto block = (index - 1U) / report.frames_per_block;
            const auto frame = (index - 1U) % report.frames_per_block;
            const auto first = block * symbols + frame * frame_symbols;

            if (first + frame_symbols <= mReference.size() && first + frame_symbols <= report.equalized.size())
            {
                frame_errors = count_symbol_errors(report.equalized.subspan(first, frame_symbols), mReference.subspan(first, frame_symbols));
                frame_count = frame_symbols;
            }
        }

        std::printf("  turbo_anchor iteration=%zu index=%zu position=%.1f rows=%zu held=%d lambda=%.2f noise=%.4f noise_eff=%.4f power=%.3f freq=%.5f next=%.5f taps=",
                    report.iteration, index, static_cast<double>(anchor.position), anchor.rows, anchor.held ? 1 : 0, static_cast<double>(anchor.lambda),
                    static_cast<double>(anchor.noise_variance), static_cast<double>(anchor.noise_effective), static_cast<double>(anchor.channel_power),
                    static_cast<double>(anchor.frequency), static_cast<double>(anchor.next_frequency));

        for (std::size_t rank = 0U; rank < found; ++rank)
        {
            const auto tap = strongest[rank];
            std::printf("%s%zu:%.3f:%.0f", rank == 0U ? "" : ",", tap, static_cast<double>(std::abs(channel[tap])),
                        static_cast<double>(std::arg(channel[tap]) * 180.0F / 3.14159265F));
        }

        std::printf(" errors=%zu/%zu\n", frame_errors, frame_count);
    }
}

// The burst schedule's decisions, printed where the pre-S6 inline loop
// printed them: the block count the EOM search settled on before the final
// loop, and the EOM-bounded re-run.
class TurboScheduleTrace final : public TurboBurstScheduleObserver
{
public:
    void on_schedule(const TurboBurstScheduleReport& report) noexcept override;
};

void TurboScheduleTrace::on_schedule(const TurboBurstScheduleReport& report) noexcept
{
    if (report.event == TurboBurstScheduleEvent::search_complete)
    {
        std::printf("  turbo_blocks=%zu available_blocks=%zu\n", report.blocks, report.available_blocks);
        return;
    }

    std::printf("  turbo_blocks_eom=%zu (iteration 1 found no EOM; re-running on the EOM-bounded burst)\n", report.blocks);
}

// WBS 6.16 S4 host block processor for --equalizer siso. The receiver has
// trained and seeded (cir_channel_seed); this owns the workspace and the
// diagnostics, and the core TurboBurstDecoder (WBS 6.16 S6) owns the
// schedule this function used to run inline: find the burst's block count
// the way the per-block loop does (stop at the first block whose decode
// carries the EOM, using iteration-1 passes that the engine memoizes), run
// the full turbo loop over exactly those blocks, re-run on the EOM-bounded
// burst when no search pass read the EOM, and report the SISO decoder's
// final bits as the payload. This path prints byte-identically to the
// pre-S6 inline loop (the refactor's proof on the retained S5 bursts).
static Status decode_burst_turbo(const BodyAdaptiveReceiver& receiver, IQSampleSpan half_symbols, std::size_t first_body_symbol, BitSpan preamble_tail,
                                 const BodyBlockPlan& plan, std::vector<std::uint8_t>& decoded, std::size_t& decoded_blocks, BitSpan reference_tribits)
{
    if (half_symbols.empty())
    {
        return {StatusCode::unavailable, "the turbo equalizer needs the fractionally-spaced (T/2) stream"};
    }

    const auto seed = receiver.cir_channel_seed();

    if (!seed.seeded)
    {
        return {StatusCode::unavailable, "the turbo equalizer needs the preamble channel seed (no CIR seed after training)"};
    }

    const auto available_symbols = half_symbols.size() / 2U;
    const auto available_blocks = available_symbols > first_body_symbol ? (available_symbols - first_body_symbol) / plan.transmitted_symbols : 0U;

    if (available_blocks == 0U)
    {
        return {StatusCode::buffer_too_small, "capture ends before the first complete body block"};
    }

    const auto layout_result = turbo_burst_layout(plan, available_blocks);

    if (!layout_result)
    {
        return layout_result.error();
    }

    // Host-owned storage sized once for every block the capture holds (a
    // tool may allocate; the core decoder does not).
    const auto& layout = layout_result.value();
    std::vector<float> apriori_bits(layout.apriori_bits);
    std::vector<float> demapper_extrinsic(layout.demapper_extrinsic);
    std::vector<float> coded_extrinsic(layout.coded_extrinsic);
    std::vector<float> coded_apriori(layout.coded_apriori);
    std::vector<float> interleaver_scratch(layout.interleaver_scratch);
    std::vector<float> decoder_channel(layout.decoder_channel);
    std::vector<float> decoder_extrinsic(layout.decoder_extrinsic);
    std::vector<float> alpha_scratch(layout.alpha_scratch);
    std::vector<std::uint8_t> previous_decoded(layout.previous_decoded);
    std::vector<std::uint8_t> scramble(layout.scramble);
    std::vector<IQSample> symbol_mean(layout.symbol_mean);
    std::vector<float> symbol_variance(layout.symbol_variance);
    std::vector<IQSample> anchor_channel(layout.anchor_channel);
    std::vector<TurboAnchor> anchors(layout.anchors);
    std::vector<std::uint8_t> bits(layout.decoded);
    std::vector<IQSample> equalized(layout.equalized);
    const TurboEqualizerWorkspace workspace{apriori_bits, demapper_extrinsic, coded_extrinsic, coded_apriori, interleaver_scratch, decoder_channel, decoder_extrinsic, alpha_scratch,
                                            previous_decoded, scramble, symbol_mean, symbol_variance, anchor_channel, anchors};
    // ~30 KiB of solver scratch: keep it off the stack of this deep call.
    std::vector<TurboEqualizer> engine_storage(1U);
    TurboIterationTrace iteration_trace{plan, reference_tribits};
    TurboScheduleTrace schedule_trace{};
    const TurboBurstInputs inputs{seed, receiver.equalizer().feedforward_taps(), receiver.equalizer().cursor(), plan, available_blocks, preamble_tail};
    const TurboBurstStorage storage{workspace, bits, equalized, &engine_storage.front()};
    TurboBurstOptions options{};
    options.engine.iterations = g_turbo_iterations;
    options.engine.reestimate = g_turbo_reestimate;
    options.engine.seed_frequency = g_turbo_seed_frequency;
    options.engine.hold_seed_noise_iteration_one = !g_turbo_noise_fitted;
    options.engine.probe_rows = g_turbo_rows;
    options.engine.probe_noise_tracking = g_turbo_probe_noise;
    options.engine.extrinsic_damping = g_turbo_extrinsic_damping;
    options.engine.log_map = g_turbo_log_map;
    options.engine.genie_data_aided_ce = g_genie_data_aided_ce && !reference_tribits.empty();
    options.engine.genie_reference = reference_tribits;
    options.engine.eiv_channel_estimation = g_turbo_eiv;
    options.engine.eiv_uniform_weight = g_turbo_eiv_uniform;
    options.engine.cir_smoothing = g_turbo_cir_smoothing;
    options.engine.cir_smoothing_adaptive = g_turbo_cir_adaptive;
    options.engine.cir_smoothing_noise_aware = g_turbo_cir_noise_aware;
    options.engine.observer = &iteration_trace;
    options.schedule_observer = &schedule_trace;
    TurboBurstDecoder decoder;
    const auto status = decoder.configure(inputs, storage, options);

    if (!status.is_ok())
    {
        return status;
    }

    const auto outcome = decode_body_burst_turbo(decoder, half_symbols, first_body_symbol, available_blocks);

    if (!outcome)
    {
        return outcome.error();
    }

    const auto& result = outcome.value();
    std::printf("  turbo_iterations_run=%zu turbo_early_exit=%d turbo_reestimate=%s turbo_seed_frequency=%s turbo_seed_used=%s turbo_seed_scores=%.3f:%.3f turbo_noise=%s turbo_rows=%s "
                "turbo_probe_noise=%s turbo_extrinsic_damping=%.3f turbo_log_map=%s turbo_changed_bits=%zu\n",
                result.engine.iterations_run, result.engine.early_exit ? 1 : 0, g_turbo_reestimate ? "on" : "off",
                g_turbo_seed_frequency == TurboSeedFrequency::arbitrate ? "arbitrate" : g_turbo_seed_frequency == TurboSeedFrequency::tracker ? "tracker" : "acquisition",
                result.engine.seed_frequency_used == TurboSeedFrequency::tracker ? "tracker" : "acquisition", static_cast<double>(result.engine.seed_arbitration_score),
                static_cast<double>(result.engine.seed_arbitration_other), g_turbo_noise_fitted ? "fitted" : "held",
                g_turbo_rows == TurboProbeRows::automatic ? "auto" : g_turbo_rows == TurboProbeRows::clean ? "clean" : "weighted",
                g_turbo_probe_noise ? "on" : "off", static_cast<double>(g_turbo_extrinsic_damping), g_turbo_log_map ? "on" : "off", result.engine.changed_bits);
    const auto block_count = result.blocks;
    const auto equalized_final = decoder.equalized_symbols();

    for (std::size_t block = 0U; block < block_count; ++block)
    {
        if (!reference_tribits.empty() && (block + 1U) * plan.transmitted_symbols <= reference_tribits.size())
        {
            const auto expected_block = reference_tribits.subspan(block * plan.transmitted_symbols, plan.transmitted_symbols);
            const auto equalized_block = equalized_final.subspan(block * plan.transmitted_symbols, plan.transmitted_symbols);
            const auto symbol_errors = count_symbol_errors(equalized_block, expected_block);
            std::printf("  block=%zu reference_symbol_errors=%zu/%zu\n", block, symbol_errors, plan.transmitted_symbols);

            if (symbol_errors != 0U)
            {
                print_symbol_error_profile(equalized_block, expected_block);
            }
        }
    }

    const auto final_bits = decoder.decoded_bits();
    decoded.assign(final_bits.begin(), final_bits.end());
    decoded_blocks = block_count;
    // The payload IS the turbo decoder's final hard decisions; there is no
    // separate continuous pass to replace them.
    std::printf("  fec_engine=turbo_siso\n");
    return Status::success();
}
#endif

// What one whole-burst decode attempt measured about itself, for the
// data-aided re-anchor policy (decode_burst below): the preamble delay spread
// that drove the geometry, and the per-block probe residual (the CIR walk's
// mean squared error on the KNOWN probe symbols - a content check that needs
// no reference payload).
struct BurstDecodeMetrics
{
    std::size_t delay_spread_symbols{};
    std::vector<float> block_probe_errors;

    [[nodiscard]] float worst() const noexcept
    {
        float value{};

        for (const auto error : block_probe_errors)
        {
            value = std::max(value, error);
        }

        return value;
    }

    [[nodiscard]] float mean() const noexcept
    {
        if (block_probe_errors.empty())
        {
            return 0.0F;
        }

        float sum{};

        for (const auto error : block_probe_errors)
        {
            sum += error;
        }

        return sum / approx_real(block_probe_errors.size()); // one entry per decoded block: grows with the capture
    }
};

// Move every position of an acquired burst `shift` symbols earlier and retard
// the coherent phase reference by the acquired frequency ramp over that span.
// Countdown, mode and preamble length are unchanged, so the boundary checks in
// decode_burst_at hold. False (nothing changed) when the anchor is too close to
// the buffer start. Shared by the oracle proof and the data-aided re-anchor.
static bool shift_acquisition_earlier(BodyAcquisition& acquisition, std::size_t shift) noexcept
{
    if (acquisition.first_preamble_symbol < shift || acquisition.detected_segment_symbol < shift || acquisition.first_body_symbol < shift)
    {
        return false;
    }

    constexpr float two_pi = 6.2831853071795864769F;
    const auto frequency_radians = acquisition.frequency_offset_hz * two_pi / acquisition.symbol_rate_hz;
    acquisition.first_preamble_symbol -= shift;
    acquisition.detected_segment_symbol -= shift;
    acquisition.first_body_symbol -= shift;
    acquisition.carrier_phase_radians -= frequency_radians * approx_real(shift); // --oracle-anchor-shift is bounded only by the anchor's absolute position
    return true;
}

static Status decode_burst_at(IQSampleSpan symbols, IQSampleSpan half_symbols, const BodyAcquisition& acquired, BodyMode decode_mode, std::vector<std::uint8_t>& decoded,
                              std::size_t& decoded_blocks, BitSpan reference_tribits, BurstDecodeMetrics& metrics)
{
    if (acquired.recognition.state != BodyDesignatorState::supported)
    {
        return {StatusCode::unavailable, "body mode designators were not recognized"};
    }

    const auto acquired_mode = acquired.recognition.mode;

    // Default the equalizer step to the rate-dependent value unless --eq-step
    // forced a specific one (parameter sweeps).
    if (!g_eq_step_overridden)
    {
        g_eq_step = body_receiver_equalizer_step_for(acquired_mode.data_rate);
    }
    const auto plan_result = body_block_plan(decode_mode);

    if (!plan_result)
    {
        return plan_result.error();
    }

    const auto plan = plan_result.value();
    const auto preamble_symbols = body_preamble_symbols(acquired_mode.interleave);
    const auto first_body_symbol = acquired.first_body_symbol;
    const auto training_first_symbol = acquired.preamble_start_in_buffer ? acquired.first_preamble_symbol : acquired.detected_segment_symbol;

    if (first_body_symbol <= training_first_symbol || first_body_symbol - training_first_symbol > preamble_symbols)
    {
        return {StatusCode::invalid_argument, "acquired body boundary is inconsistent with the recognized preamble"};
    }

    const auto training_symbols = first_body_symbol - training_first_symbol;
    const auto expected_preamble_offset = preamble_symbols - training_symbols;

    if (first_body_symbol + plan.transmitted_symbols > symbols.size() || (!half_symbols.empty() && (first_body_symbol + plan.transmitted_symbols) * 2U > half_symbols.size()))
    {
        return {StatusCode::buffer_too_small, "capture ends before the first complete body block"};
    }

    std::vector<std::uint8_t> expected_preamble(preamble_symbols);
    auto status = generate_body_preamble(acquired_mode, expected_preamble);

    if (!status.is_ok())
    {
        return status;
    }

    BodyAdaptiveReceiver receiver;
    const auto engine_status = receiver.select_data_equalizer(g_equalizer_engine);

    if (!engine_status.is_ok())
    {
        return engine_status;
    }

    receiver.set_preamble_race_enabled(!g_no_frequency_race && !g_force_frequency);
    receiver.set_collapse_absolute_threshold(g_collapse_absolute);
    receiver.set_sequence_detector_enabled(g_mlse);
    receiver.set_cir_prior_scale(g_cir_prior_scale);
    const auto expected_training = std::span<const std::uint8_t> {expected_preamble} .subspan(expected_preamble_offset, training_symbols);
    auto local_acquisition = acquired;
    local_acquisition.first_preamble_symbol = 0U;
    local_acquisition.detected_segment_symbol = 0U;
    local_acquisition.first_body_symbol = training_symbols;
    local_acquisition.preamble_start_in_buffer = true;

    if (g_force_frequency)
    {
        // Known-frequency diagnostic: the acquisition hypothesis IS the forced
        // value and the race is disabled above, so training, the delay-spread
        // estimate and the geometry decision all run at this frequency.
        local_acquisition.frequency_offset_hz = g_force_frequency_hz;
    }
    // The delay-spread estimator derotates its 32-chip correlations with the
    // caller's frequency estimate, and its structural-sidelobe subtraction is
    // calibrated for a well-derotated signal: a residual multi-hertz ramp
    // un-cancels the period-8 reference sidelobes and reads as a phantom
    // long echo (a fading-biased 12.2 Hz acquisition estimate on
    // governed-dwell seed 7244 measured a 9-symbol spread on a 2 ms channel,
    // flipping the receiver into the long-delay geometry for 155 payload bit
    // errors that decode to zero under the correct geometry; seed 7697 shows
    // the mirror failure when the refined estimate is the biased one). No
    // static choice between the acquisition and refined estimates survives
    // both cases, so train under the default geometry first - preamble
    // training selects the frequency hypothesis by measured residual - and
    // feed the estimator the winning frequency, reconfiguring the geometry
    // only when the trustworthy estimate demands it.
    const auto configure_and_train = [&](const BodyReceiverGeometry & geometry) -> Status
    {
        auto feedback_taps = acquired_mode.data_rate == DataRate::bps75 ? 0U : geometry.feedback_taps;
        // --force-feedback N (diagnostic, default -1 = unset): override the feedback
        // span. 0 = pure linear MMSE (combines the delayed path as diversity).
        if (g_force_feedback >= 0)
        {
            feedback_taps = narrow<std::size_t>(g_force_feedback);
        }
        auto inner_status = half_symbols.empty() ? receiver.configure(geometry.feedforward_taps, g_eq_step, g_carrier_pgain,
                            g_carrier_igain, feedback_taps)
                            : receiver.configure_fractionally_spaced(geometry.feedforward_taps, feedback_taps, g_eq_step, g_carrier_pgain,
                                    g_carrier_igain, geometry.cursor);

        if (!inner_status.is_ok())
        {
            return inner_status;
        }

        return half_symbols.empty() ? receiver.train_preamble(symbols.subspan(training_first_symbol, training_symbols), expected_training, local_acquisition)
               : receiver.train_preamble_fractional(half_symbols.subspan(training_first_symbol * 2U, training_symbols * 2U), expected_training, local_acquisition);
    };
    status = configure_and_train(select_body_receiver_geometry(0U));

    if (!status.is_ok())
    {
        return status;
    }

    constexpr float estimator_two_pi = 6.2831853071795864769F;
    auto estimator_acquisition = acquired;
    estimator_acquisition.frequency_offset_hz = receiver.selected_training_frequency_radians() * acquired.symbol_rate_hz / estimator_two_pi;
    // The equalizer geometry follows the measured preamble delay spread, not
    // the mode label; an unavailable estimate keeps the default geometry.
    std::size_t delay_spread_symbols = 0U;
    BodyDelaySpreadProfile delay_profile{};
    const auto delay_estimate = estimate_body_preamble_delay_spread(symbols, estimator_acquisition, 15U, g_diag_lag_profile ? &delay_profile : nullptr);

    if (delay_estimate)
    {
        delay_spread_symbols = delay_estimate.value();
        std::printf("  delay_spread_symbols=%zu\n", delay_spread_symbols);
    }

    metrics.delay_spread_symbols = delay_spread_symbols;
    metrics.block_probe_errors.clear();

    if (g_diag_lag_profile)
    {
        std::printf("  race_escalated=%d\n", receiver.last_preamble_race_escalated() ? 1 : 0);
        const auto race = receiver.last_preamble_race();
        std::printf("  race_winner=%zu race_candidates=", race.winner);

        for (std::size_t index = 0U; index < race.count; ++index)
        {
            std::printf("%s%.2f:%.4f", index == 0U ? "" : ",", static_cast<double>(race.frequency_radians[index] * acquired.symbol_rate_hz / estimator_two_pi),
                        static_cast<double>(race.residual[index]));
        }

        std::printf("\n");
        std::printf("  delay_spread_segments=%zu\n", delay_profile.segments);
        std::printf("  delay_spread_lag_powers=");

        for (std::size_t lag = 0U; lag < delay_profile.lag_powers.size(); ++lag)
        {
            std::printf("%s%.6g", lag == 0U ? "" : ",", static_cast<double>(delay_profile.lag_powers[lag]));
        }

        std::printf("\n");
    }

    const auto geometry = g_force_geometry == 1 ? select_body_receiver_geometry(0U)
                          : g_force_geometry == 2 ? select_body_receiver_geometry(24U)
                          : select_body_receiver_geometry(delay_spread_symbols);

    if (geometry.feedforward_taps != receiver.equalizer().feedforward_taps() || geometry.cursor != receiver.equalizer().cursor())
    {
        status = configure_and_train(geometry);

        if (!status.is_ok())
        {
            return status;
        }
    }

    std::printf("  training_frequency_hz=%.2f\n", static_cast<double>(receiver.selected_training_frequency_radians() * acquired.symbol_rate_hz / estimator_two_pi));
    std::printf("  anchor_precursor_lag=%zu anchor_precursor_fraction=%.3f anchor_precursor_candidates=%zu anchor_precursor_segments=%zu anchor_walk_segments=%zu "
                "anchor_walk_rejected=%zu:%zu:%zu:%zu anchor_reanchored=%d anchor_reanchored_lag=%zu\n",
                acquired.anchor.precursor_lag, static_cast<double>(acquired.anchor.precursor_fraction), acquired.anchor.precursor_candidates, acquired.anchor.precursor_segments,
                acquired.anchor.walk_segments, acquired.anchor.walk_rejected_frequency, acquired.anchor.walk_rejected_correlation, acquired.anchor.walk_rejected_invalid,
                acquired.anchor.walk_rejected_mode, acquired.anchor.reanchored ? 1 : 0, acquired.anchor.reanchored_lag);
    std::printf("  anchor_precursor_powers=");

    for (std::size_t lag = 0U; lag < acquired.anchor.precursor_powers.size(); ++lag)
    {
        std::printf("%s%.3f", lag == 0U ? "" : ",", static_cast<double>(acquired.anchor.precursor_powers[lag]));
    }

    std::printf("\n");
    std::printf("  equalizer_engine=%s anchor=%s\n",
                receiver.data_equalizer() == BodyDataEqualizer::cir_mmse ? "cir" : receiver.data_equalizer() == BodyDataEqualizer::lmmse_siso ? "siso" : "adaptive",
                g_anchor_earliest ? "earliest" : "acquired");

#if M110_BODY_RECEIVER_CIR_ENGINE
    if (receiver.data_equalizer() == BodyDataEqualizer::lmmse_siso)
    {
        // The turbo loop is transmission-scope (every block, N passes, one
        // continuous SISO decode), so it replaces the per-block loop below
        // entirely; the trained receiver only contributes its preamble seed.
        return decode_burst_turbo(receiver, half_symbols, first_body_symbol, expected_training, plan, decoded, decoded_blocks, reference_tribits);
    }
#endif

    std::vector<IQSample> equalized(plan.transmitted_symbols);
    std::vector<IQSample> equalized_pass2(plan.transmitted_symbols);
    std::vector<float> interleaved_soft(plan.coded_bits);
    std::vector<float> soft_matrix(plan.coded_bits);
    std::vector<float> coded_soft(plan.coded_bits);
    std::vector<float> rate_half_soft(plan.information_bits * 2U);
    std::vector<std::uint8_t> survivors(plan.mode.data_rate == DataRate::bps4800 ? 0U : plan.information_bits * 64U);
    std::vector<std::uint8_t> block_bits(plan.information_bits);
    std::vector<std::uint8_t> block_bits_pass2(plan.information_bits);
    std::vector<std::uint8_t> reencode_coded(plan.coded_bits);
    std::vector<std::uint8_t> reencode_matrix(plan.coded_bits);
    std::vector<std::uint8_t> reencode_interleaved(plan.coded_bits);
    std::vector<std::uint8_t> reencoded_tribits(plan.transmitted_symbols);
    const auto available_symbols = half_symbols.empty() ? symbols.size() : half_symbols.size() / 2U;
    const auto available_blocks = (available_symbols - first_body_symbol) / plan.transmitted_symbols;
    decoded.clear();
    decoded.reserve(available_blocks * plan.information_bits);
    decoded_blocks = 0U;
    std::vector<float> continuous_soft;
    continuous_soft.reserve(available_blocks * plan.information_bits * 2U);
    BodyDecodeState decode_state{};
    BodyEncodeState reencode_state{};
    // Iterative decode feedback: a Viterbi result that re-encodes into a
    // nearly-agreeing symbol stream is a near-perfect training reference, so
    // one supervised re-equalization pass recovers the handful of symbols the
    // decision-directed pass lost. Raw symbol agreement is deliberately NOT
    // the entry gate: under fast fading the tracker's phase lag makes most
    // hard decisions adjacent-wrong while the repetition-diversity soft
    // decode still delivers a nearly correct payload, so a low raw agreement
    // says nothing about reference quality. Acceptance instead requires the
    // re-encode self-consistency to strictly improve AND the re-decoded bits
    // to stay close to the previous pass (a refinement, not a rewrite of a
    // garbage first pass by self-fulfilling supervised training).
    const float iterate_maximum_bit_change = g_iter_gate;
    const auto reencode_block = [&](BitSpan bits, BodyEncodeState & state) noexcept -> Status
    {
        return encode_body_block(bits, plan, {reencode_coded, reencode_matrix, reencode_interleaved}, reencoded_tribits, state);
    };

    for (std::size_t block = 0U; block < available_blocks; ++block)
    {
        const auto first_block_symbol = first_body_symbol + block * plan.transmitted_symbols;
        const auto receiver_at_block = receiver;
        const auto decode_state_at_block = decode_state;
        const bool genie_block = g_genie_supervised && !reference_tribits.empty()
                && (block + 1U) * plan.transmitted_symbols <= reference_tribits.size();

        if (genie_block)
        {
            // Genie (WBS 6.7 diagnostic): equalize with the TRUE transmitted
            // symbols as the training reference, removing all decision/tracking
            // error to isolate channel/noise information loss.
            const auto genie_reference = reference_tribits.subspan(block * plan.transmitted_symbols, plan.transmitted_symbols);
            status = half_symbols.empty()
                     ? receiver.equalize_block_supervised(symbols.subspan(first_block_symbol, plan.transmitted_symbols), plan, genie_reference, equalized)
                     : receiver.equalize_block_supervised_fractional(half_symbols.subspan(first_block_symbol * 2U, plan.transmitted_symbols * 2U), plan, genie_reference, equalized);
        }
        else
        {
            status = half_symbols.empty() ? receiver.equalize_block(symbols.subspan(first_block_symbol, plan.transmitted_symbols), plan, equalized)
                     : receiver.equalize_block_fractional(half_symbols.subspan(first_block_symbol * 2U, plan.transmitted_symbols * 2U), plan, equalized);
        }

        if (!status.is_ok())
        {
            return status;
        }

        // The block's known-content residual (probe symbols under the CIR walk;
        // the whole-block reference residual under a genie block). Recorded for
        // the data-aided re-anchor policy; the print is diagnostic.
        {
            const auto block_probe_error = receiver.last_block_probe_error();
            metrics.block_probe_errors.push_back(block_probe_error);
            std::printf("  block=%zu probe_error=%.4f\n", block, static_cast<double>(block_probe_error));
        }

        // EXP-ACQ-02: decision-directed re-equalization of the uncoded block
        // (see g_dd_iterations). Restart at the block's entry state each pass.
        if (!genie_block && plan.mode.data_rate == DataRate::bps4800 && g_dd_iterations > 0 && !half_symbols.empty())
        {
            std::vector<std::uint8_t> dd_reference(plan.transmitted_symbols);
            auto receiver_dd = receiver_at_block;

            for (int pass = 0; pass < g_dd_iterations; ++pass)
            {
                for (std::size_t symbol = 0U; symbol < plan.transmitted_symbols; ++symbol)
                {
                    dd_reference[symbol] = psk8_hard_demapper(equalized[symbol]);
                }

                receiver_dd = receiver_at_block;
                const auto dd_status = receiver_dd.equalize_block_supervised_fractional(half_symbols.subspan(first_block_symbol * 2U, plan.transmitted_symbols * 2U), plan,
                                       dd_reference, equalized_pass2);

                if (!dd_status.is_ok())
                {
                    std::printf("  block=%zu dd_pass=%d dd_status=failed\n", block, pass + 1);
                    break;
                }

                std::size_t changed{};

                for (std::size_t symbol = 0U; symbol < plan.transmitted_symbols; ++symbol)
                {
                    changed += psk8_hard_demapper(equalized_pass2[symbol]) == dd_reference[symbol] ? 0U : 1U;
                }

                std::printf("  block=%zu dd_pass=%d dd_changed=%zu dd_residual=%.4f\n", block, pass + 1, changed, static_cast<double>(receiver_dd.last_block_probe_error()));
                equalized = equalized_pass2;

                if (g_dd_carry)
                {
                    // Carry the supervised pass's end state into the next block
                    // (measured NEGATIVE: the next block's walk starts worse).
                    receiver = receiver_dd;
                }
            }
        }

        status = decode_body_block(equalized, plan, {interleaved_soft, soft_matrix, coded_soft, rate_half_soft, survivors}, block_bits, decode_state);

        if (!status.is_ok())
        {
            return status;
        }

        // Gate on the per-block genie flag, not the global option: a block the
        // reference does not cover (genie_block == false) was equalized normally
        // above, so it must run the iterative loop exactly as a non-genie run
        // would - otherwise a genie run with a short reference silently changes
        // the decode of its uncovered blocks.
        if (!genie_block && plan.mode.data_rate != DataRate::bps4800)
        {
            const std::size_t maximum_iterations = g_iter_max;
            auto best_disagreements = plan.transmitted_symbols + 1U;

            for (std::size_t iteration = 0U; iteration < maximum_iterations; ++iteration)
            {
                auto probe_reencode_state = reencode_state;

                if (!reencode_block(block_bits, probe_reencode_state).is_ok())
                {
                    break;
                }

                const auto disagreements = count_symbol_errors(equalized, reencoded_tribits);

                if (iteration == 0U)
                {
                    best_disagreements = disagreements;

                    if (disagreements == 0U)
                    {
                        break;
                    }
                }

                auto receiver_next = receiver_at_block;
                auto decode_state_next = decode_state_at_block;
                const auto supervised_status = half_symbols.empty()
                                               ? receiver_next.equalize_block_supervised(symbols.subspan(first_block_symbol, plan.transmitted_symbols), plan, reencoded_tribits,
                                                       equalized_pass2)
                                               : receiver_next.equalize_block_supervised_fractional(half_symbols.subspan(first_block_symbol * 2U, plan.transmitted_symbols * 2U), plan,
                                                       reencoded_tribits, equalized_pass2);

                if (!supervised_status.is_ok() ||
                        !decode_body_block(equalized_pass2, plan, {interleaved_soft, soft_matrix, coded_soft, rate_half_soft, survivors}, block_bits_pass2, decode_state_next).is_ok())
                {
                    break;
                }
                auto next_reencode_state = reencode_state;

                if (!reencode_block(block_bits_pass2, next_reencode_state).is_ok())
                {
                    break;
                }

                const auto next_disagreements = count_symbol_errors(equalized_pass2, reencoded_tribits);
                std::size_t changed_bits{};

                for (std::size_t bit = 0U; bit < plan.information_bits; ++bit)
                {
                    changed_bits += block_bits[bit] == block_bits_pass2[bit] ? 0U : 1U;
                }

                if (next_disagreements >= best_disagreements ||
                        as_real(changed_bits) > iterate_maximum_bit_change * as_real(plan.information_bits))
                {
                    break;
                }

                std::printf("  block=%zu iterative_pass=%zu disagreements=%zu->%zu\n", block, iteration + 1U, best_disagreements, next_disagreements);
                best_disagreements = next_disagreements;
                block_bits = block_bits_pass2;
                equalized = equalized_pass2;
                receiver = receiver_next;
                decode_state = decode_state_next;
            }

            // Track the accepted bits so the next block's re-encode reference
            // continues from the right convolutional-encoder state.
            // Advances the encoder state only; the same buffers already re-encoded this block above.
            std::ignore = reencode_block(block_bits, reencode_state);
        }

        if (!reference_tribits.empty() && (block + 1U) * plan.transmitted_symbols <= reference_tribits.size())
        {
            const auto expected_block = reference_tribits.subspan(block * plan.transmitted_symbols, plan.transmitted_symbols);
            const auto symbol_errors = count_symbol_errors(equalized, expected_block);
            std::printf("  block=%zu reference_symbol_errors=%zu/%zu\n", block, symbol_errors, plan.transmitted_symbols);

            if (symbol_errors != 0U)
            {
                print_symbol_error_profile(equalized, expected_block);
            }
        }

        if (plan.mode.data_rate != DataRate::bps4800)
        {
            const auto metrics_status = body_block_soft_metrics(equalized, plan, {interleaved_soft, soft_matrix, coded_soft, rate_half_soft, survivors},
                                        std::span<float> {rate_half_soft} .first(plan.information_bits * 2U));

            if (metrics_status.is_ok())
            {
                continuous_soft.insert(continuous_soft.end(), rate_half_soft.begin(), advance_by(rate_half_soft.begin(), plan.information_bits * 2U));
            }
        }

        decoded.insert(decoded.end(), block_bits.begin(), block_bits.end());
        ++decoded_blocks;

        if (find_body_eom(decoded).bit_errors <= 2U)
        {
            break;
        }
    }

    // The transmit FEC is one continuous stream with flush at the end, so
    // the per-block decisions above (used for iterative decode feedback and
    // the early EOM stop) are replaced by a single continuous Viterbi pass
    // over the whole transmission: per-block decoding leaves every block
    // boundary's trailing bits unterminated and pins the next block to one
    // possibly-wrong state, which measurably concentrated rare-tail errors
    // in the ~30 bits straddling each boundary (five of seven 600L governed
    // dwell error seeds failed at exactly bits 2872-2903 of 4096).
    const char* fec_engine = "none";

    if (plan.mode.data_rate != DataRate::bps4800 && continuous_soft.size() == decoded.size() * 2U && !decoded.empty())
    {
        std::vector<std::uint8_t> continuous_bits(decoded.size());

        if (g_fec_siso)
        {
            // --fec siso: the max-log-MAP SISO decoder's hard decisions in
            // place of the Viterbi pass (no a-priori, no extrinsic output,
            // free final state - the same trellis the Viterbi pass decodes).
            std::vector<float> alpha_scratch(siso_alpha_scratch_size(decoded.size()));

            if (siso_decode_rate_half(continuous_soft, {}, {}, continuous_bits, {}, alpha_scratch, 0U, false).is_ok())
            {
                decoded = continuous_bits;
                fec_engine = "siso";
            }
        }
        else
        {
            std::vector<std::uint8_t> continuous_survivors(decoded.size() * 64U);

            if (viterbi_decode_rate_half(continuous_soft, continuous_bits, continuous_survivors, 0U).is_ok())
            {
                decoded = continuous_bits;
                fec_engine = "viterbi";
            }
        }
    }

    // Recorded at the pass site so a campaign log shows the engine whose
    // decisions actually replaced the per-block ones: "none" when the pass
    // was skipped (4800 bps, or a soft/decision length mismatch) or failed.
    std::printf("  fec_engine=%s\n", fec_engine);

    return Status::success();
}

// The whole-burst decode with the data-aided re-anchor policy (EXP-ACQ-01)
// layered on decode_burst_at. Off (the default) it is exactly decode_burst_at.
// On: a PROVISIONAL burst (preamble delay spread 0 - a single visible path,
// which on a two-path fading channel may be the echo with the direct path in a
// fade) whose worst per-block probe residual exceeds the trigger is re-decoded
// under earlier anchors; a candidate is adopted only if it cuts the mean probe
// residual to reanchor_ratio of the original AND is the best candidate. Bursts
// that confirm (AWGN, direct-anchored, or an echo-anchored burst whose direct
// path never emerges) keep their original decode untouched.
static Status decode_burst(IQSampleSpan symbols, IQSampleSpan half_symbols, const BodyAcquisition& acquired, BodyMode decode_mode, std::vector<std::uint8_t>& decoded,
                           std::size_t& decoded_blocks, BitSpan reference_tribits)
{
    BurstDecodeMetrics metrics{};
    const auto status = decode_burst_at(symbols, half_symbols, acquired, decode_mode, decoded, decoded_blocks, reference_tribits, metrics);

    if (!g_reanchor && !g_geometry_race)
    {
        return status;
    }

    // One whole-burst decode attempt under (anchor shift, forced geometry).
    struct Attempt
    {
        Status status{};
        std::vector<std::uint8_t> decoded;
        std::size_t blocks{};
        BurstDecodeMetrics metrics{};
        int shift{};
        int geometry{};
        bool usable{};
    };
    const auto saved_geometry = g_force_geometry;
    const auto attempt = [&](int shift, int geometry) -> Attempt
    {
        Attempt result{};
        result.shift = shift;
        result.geometry = geometry;
        auto candidate = acquired;

        if (shift > 0 && !shift_acquisition_earlier(candidate, narrow<std::size_t>(shift)))
        {
            return result;
        }

        std::printf("  reanchor_try shift=%d geometry=%s\n", shift, geometry == 1 ? "short" : geometry == 2 ? "long" : "auto");
        g_force_geometry = geometry;
        result.status = decode_burst_at(symbols, half_symbols, candidate, decode_mode, result.decoded, result.blocks, reference_tribits, result.metrics);
        g_force_geometry = saved_geometry;
        result.usable = result.status.is_ok() && !result.metrics.block_probe_errors.empty();
        std::printf("  reanchor_candidate shift=%d geometry=%s status=%s delay_spread=%zu worst=%.4f mean=%.4f\n", shift, geometry == 1 ? "short" : geometry == 2 ? "long" : "auto",
                    result.usable ? "ok" : "failed", result.metrics.delay_spread_symbols, static_cast<double>(result.metrics.worst()), static_cast<double>(result.metrics.mean()));
        return result;
    };

    const bool provisional = metrics.delay_spread_symbols == 0U;
    const auto original_mean = metrics.mean();
    const bool triggered = g_reanchor && status.is_ok() && provisional && !metrics.block_probe_errors.empty() && metrics.worst() > g_reanchor_trigger;
    std::printf("  reanchor_provisional=%d reanchor_worst_probe_error=%.4f reanchor_mean_probe_error=%.4f reanchor_triggered=%d\n", provisional ? 1 : 0,
                static_cast<double>(metrics.worst()), static_cast<double>(original_mean), triggered ? 1 : 0);

    // Single-path gate (mirrors decode_serial_burst): a provisional 4800 burst
    // whose every block passed the clean content check adopts the plain decode
    // (without --mlse) and skips the race and the re-anchor; the plain re-decode
    // must itself stay under the bound to be adopted.
    if (g_single_path_gate && decode_mode.data_rate == DataRate::bps4800 && status.is_ok() && provisional && !metrics.block_probe_errors.empty()
            && metrics.worst() <= g_single_path_confirm_residual)
    {
        if (!g_mlse)
        {
            // The incumbent already is the plain decode.
            std::printf("  single_path_confirmed=1 worst=%.4f mean=%.4f\n", widen<double>(metrics.worst()), widen<double>(original_mean));
            return status;
        }

        Attempt plain{};
        g_mlse = false;
        plain.status = decode_burst_at(symbols, half_symbols, acquired, decode_mode, plain.decoded, plain.blocks, reference_tribits, plain.metrics);
        g_mlse = true;
        plain.usable = plain.status.is_ok() && !plain.metrics.block_probe_errors.empty() && plain.metrics.worst() <= g_single_path_confirm_residual;

        if (plain.usable)
        {
            std::printf("  single_path_confirmed=1 worst=%.4f mean=%.4f\n", widen<double>(plain.metrics.worst()), widen<double>(plain.metrics.mean()));
            decoded = std::move(plain.decoded);
            decoded_blocks = plain.blocks;
            return plain.status;
        }
    }

    if (!triggered && !g_geometry_race)
    {
        return status;
    }

    // Incumbent: the decode above. Candidates: the other geometry (race) at
    // the acquired anchor, and - when the provisional burst failed its content
    // check - earlier anchors under the auto geometry (or both geometries under
    // the race). Selection is the measured probe residual (mean over decoded
    // blocks); a re-anchored candidate must also cut it to reanchor_ratio of
    // the incumbent's so a well-anchored burst is never moved.
    Attempt best{};
    best.status = status;
    best.decoded = decoded;
    best.blocks = decoded_blocks;
    best.metrics = metrics;
    best.usable = status.is_ok() && !metrics.block_probe_errors.empty();
    best.geometry = saved_geometry;
    std::vector<std::pair<int, int>> candidates;

    if (g_geometry_race && saved_geometry == 0)
    {
        candidates.emplace_back(0, 1);
        candidates.emplace_back(0, 2);
    }

    if (triggered)
    {
        const int shift_max = std::min(g_reanchor_shift_max, 64);  // bounded search, mirrors the core entry

        for (int shift = std::max(1, g_reanchor_shift_min); shift <= shift_max; ++shift)
        {
            if (g_geometry_race)
            {
                candidates.emplace_back(shift, 1);
                candidates.emplace_back(shift, 2);
            }
            else
            {
                candidates.emplace_back(shift, saved_geometry);
            }
        }
    }

    for (const auto& [shift, geometry] : candidates)
    {
        auto candidate = attempt(shift, geometry);

        if (!candidate.usable)
        {
            continue;
        }

        const auto candidate_mean = candidate.metrics.mean();
        const bool passes_gate = shift == 0 || candidate_mean < g_reanchor_ratio * original_mean;

        if (passes_gate && (!best.usable || candidate_mean < best.metrics.mean()))
        {
            best = std::move(candidate);
        }
    }

    std::printf("  reanchor_adopted shift=%d geometry=%s mean_probe_error=%.4f original_mean=%.4f\n", best.shift, best.geometry == 1 ? "short" : best.geometry == 2 ? "long" : "auto",
                static_cast<double>(best.metrics.mean()), static_cast<double>(original_mean));
    decoded = std::move(best.decoded);
    decoded_blocks = best.blocks;
    return best.status;
}

static const char* interleave_name(BodyInterleave interleave) noexcept
{
    switch (interleave)
    {
        case BodyInterleave::zero:
            return "zero";

        case BodyInterleave::short_block:
            return "short";

        case BodyInterleave::long_block:
            return "long";
    }

    return "unknown";
}

} // namespace modem_app

int main(int argc, char** argv)
{
    modem_app::ExpectedPayload expected;
    std::size_t maximum_clipped_samples = std::numeric_limits<std::size_t>::max();
    modem_app::ForcedMode forced_mode;
    bool single_burst = false;

    if (argc < 2 || !modem_app::parse_decode_options(argc, argv, expected, maximum_clipped_samples, forced_mode, single_burst))
    {
        std::fprintf(
            stderr,
            "usage: m110_rx_decode <capture.wav> (--expect-ascii <text> | --expect-file <path>) [--minimum-exact <count>] [--maximum-clipped <count>] [--force-mode <rate><S|L|U>] [--single-burst]\n"
            "       engine/diagnostic options (defaults reproduce the shipped decode): [--equalizer adaptive|cir|siso] [--anchor acquired|earliest]\n"
            "       [--fec viterbi|siso] [--turbo-iterations N] [--turbo-reestimate on|off]\n"
            "       [--turbo-seed-frequency arbitrate|tracker|acquisition] [--turbo-noise held|fitted] [--turbo-rows auto|clean|weighted] [--turbo-probe-noise on|off] [--turbo-extrinsic-damping F] "
            "[--turbo-log-map on|off] [--diag-turbo]\n"
            "       [--genie-supervised] [--iter-max N] [--iter-gate F] [--no-iterative] [--anchor-minimum N] [--eq-step F] [--carrier-pgain F] [--carrier-igain F] [--force-geometry short|long] "
            "[--force-feedback N]\n"
            "       [--force-frequency-hz F] [--no-frequency-race] [--collapse-absolute F] [--diag-lag-profile]\n");
        return 2;
    }

    modem_app::WavData wav;

    if (!modem_app::read_supported_wav(argv[1], wav))
    {
        std::fprintf(stderr, "failed to read 48-kHz mono PCM16/PCM24/IEEE-float32 WAV %s\n", argv[1]);
        return 1;
    }

    const auto peak = std::abs(std::ranges::max(wav.samples, {}, [](float sample)
    {
        return std::abs(sample);
    }));
    const auto clipped_samples = modem::common::narrow<std::size_t>(std::ranges::count_if(wav.samples, [](float sample)
    {
        return std::abs(sample) >= 0.999F;
    }));
    const auto peak_dbfs = peak > 0.0F ? 20.0F * std::log10(peak) : -std::numeric_limits<float>::infinity();
const auto bursts = single_burst ? std::vector<modem_app::Burst> {{0U, wav.samples.size()}} :
    modem_app::detect_bursts(wav.samples);
    std::printf("capture=%s samples=%zu peak=%.1f_dBFS clipped_samples=%zu bursts=%zu\n", argv[1], wav.samples.size(), static_cast<double>(peak_dbfs), clipped_samples,
                bursts.size());
    std::size_t decoded_bursts{};
    std::size_t exact_payloads{};

    for (std::size_t index = 0U; index < bursts.size(); ++index)
    {
        std::vector<modem::common::IQSample> symbols;
        std::vector<modem::common::IQSample> half_symbols;
        auto candidate = modem_app::acquire_burst(wav.samples, bursts[index], symbols, half_symbols);

        if (!candidate.valid)
        {
            std::printf("burst=%zu start=%.3f acquisition=failed\n", index, static_cast<double>(bursts[index].first_sample) / modem::m110a::body_audio_sample_rate_hz);
            continue;
        }

        if (modem_app::g_oracle_anchor_shift > 0)
        {
            // Oracle anchor shift (diagnostic): move every position of the acquired
            // burst `shift` symbols earlier and retard the coherent phase reference
            // by the acquired frequency ramp over that span. Countdown, mode and
            // preamble length are unchanged, so decode_burst's boundary checks hold.
            auto& oracle = candidate.acquisition;
            const auto shift = modem::common::narrow<std::size_t>(modem_app::g_oracle_anchor_shift);

            if (modem_app::shift_acquisition_earlier(oracle, shift))
            {
                std::printf("  oracle_anchor_shift=%zu oracle_first_preamble_symbol=%zu oracle_first_body_symbol=%zu\n", shift, oracle.first_preamble_symbol,
                            oracle.first_body_symbol);
            }
            else
            {
                std::printf("  oracle_anchor_shift=%zu oracle_status=not-applied (anchor too close to the buffer start)\n", shift);
            }
        }

        const auto& acquisition = candidate.acquisition;
        std::printf("burst=%zu start=%.3f timing=%s phase=%zu timing_correction=%.5f correlation=%.4f frequency_offset_hz=%.2f preamble_symbol=%zu detected_segment=%zu countdown=%u", index,
                    static_cast<double>(bursts[index].first_sample) / modem::m110a::body_audio_sample_rate_hz, candidate.fractionally_spaced ? "fractional" : "symbol", candidate.timing_phase,
                    static_cast<double>(candidate.final_timing_correction), static_cast<double>(acquisition.normalized_correlation), static_cast<double>(acquisition.frequency_offset_hz),
                    acquisition.first_preamble_symbol, acquisition.detected_segment_symbol, static_cast<unsigned>(acquisition.preamble_countdown));

        if (acquisition.recognition.state == modem::m110a::BodyDesignatorState::supported)
        {
            std::printf(" mode=%u/%s\n", static_cast<unsigned>(acquisition.recognition.mode.data_rate), modem_app::interleave_name(acquisition.recognition.mode.interleave));
        }
        else
        {
            std::printf(" mode=unrecognized\n");
            continue;
        }

        const auto decode_mode = forced_mode.enabled ? forced_mode.mode : acquisition.recognition.mode;

        if (forced_mode.enabled)
        {
            std::printf("  forced_decode_mode=%u/%s\n", static_cast<unsigned>(decode_mode.data_rate), modem_app::interleave_name(decode_mode.interleave));
        }

        std::vector<std::uint8_t> decoded;
        std::size_t decoded_blocks{};
        const auto reference = modem_app::make_reference_transmission(decode_mode, expected.bytes);
        const auto status = modem_app::decode_burst(symbols, half_symbols, acquisition, decode_mode, decoded, decoded_blocks, reference.body_tribits);

        if (!status.is_ok())
        {
            std::printf("  decode=failed reason=%s\n", status.message);
            continue;
        }

        std::printf("  decoded_blocks=%zu\n", decoded_blocks);
        const auto extracted = modem_app::extract_payload(decoded);

        if (!extracted)
        {
            std::printf("  payload=failed reason=%s\n", extracted.error().message);
            continue;
        }

        const auto& payload = extracted.value();
        modem_app::print_payload(payload);

        if (expected.enabled)
        {
            const bool exact = payload.eom.bit_errors == 0U && payload.bytes == expected.bytes;
            // Fixed-offset payload bit-error count over the common prefix, so an
            // A/B that does not reach an exact decode still shows whether the BER
            // moved (diagnostic; the exact flag above is the pass/fail gate).
            const auto common = std::min(payload.bytes.size(), expected.bytes.size());
            std::size_t byte_mismatches = 0U;
            std::size_t bit_errors = 0U;

            for (std::size_t i = 0U; i < common; ++i)
            {
                const auto diff = modem::common::low_bits<8>(payload.bytes[i] ^ expected.bytes[i]);

                if (diff != 0U)
                {
                    ++byte_mismatches;
                    bit_errors += modem::common::popcount_as<std::size_t>(diff);
                }
            }

            const auto compared_bits = common * 8U;
            std::printf("  exact_payload=%s expected_bytes=%zu received_bytes=%zu byte_mismatches=%zu bit_errors=%zu compared_bits=%zu payload_ber=%.3e\n",
                        exact ? "yes" : "no", expected.bytes.size(), payload.bytes.size(), byte_mismatches, bit_errors, compared_bits,
                        compared_bits == 0U ? 0.0 : static_cast<double>(bit_errors) / static_cast<double>(compared_bits));
            exact_payloads += exact ? 1U : 0U;
        }

        ++decoded_bursts;
    }

    std::printf("summary decoded_bursts=%zu exact_payloads=%zu", decoded_bursts, exact_payloads);

    if (expected.enabled)
    {
        std::printf(" required_exact_payloads=%zu", expected.minimum_exact_matches);
    }

    const bool audio_quality_passed = clipped_samples <= maximum_clipped_samples;
    std::printf(" clipped_samples=%zu maximum_clipped_samples=%zu audio_quality=%s\n", clipped_samples, maximum_clipped_samples,
                audio_quality_passed ? "pass" : "fail");
    return exact_payloads >= expected.minimum_exact_matches && audio_quality_passed ? 0 : 1;
}
