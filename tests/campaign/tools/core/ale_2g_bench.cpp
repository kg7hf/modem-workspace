// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// modem_ale_2g_bench - 2G ALE receiver characterization bench.
//
// Generates real ALE transmissions, adds calibrated AWGN, decodes, and reports word
// recovery rate against SNR. Its purpose is to make receiver changes MEASURABLE: every
// soft-decision enhancement must beat the hard-decision baseline on identical inputs -
// same frame, same channel, same seed - or it does not go in.
//
// SNR CONVENTION. Signal-to-noise ratio in a 3 kHz noise bandwidth, the HF convention
// this repository already uses for the 110B conformance work, so ALE numbers are
// comparable with the rest of the program. The rendered audio is 48 kHz, i.e. 24 kHz of
// Nyquist bandwidth, so white noise of total variance V carries V * (3000/24000) = V/8
// inside 3 kHz. Hence for a wanted 3 kHz SNR:
//
//     noise_power_in_3k = signal_power / 10^(snr_db/10)
//     total_variance    = 8 * noise_power_in_3k
//
// Signal power is measured on the rendered waveform itself (mean square over the
// transmission), not assumed from the amplitude constant.
//
// DETERMINISM. Every trial's channel is drawn from a seed derived from (base seed,
// SNR index, trial index), so a run is exactly reproducible and two engines can be
// compared on bit-identical noise realizations.

#include "modem/m141/modulation/tone_synth.hpp"
#include "modem/m141/profiles/ale_2g_profile.hpp"
#include "modem/m141/rx/receiver.hpp"
#include "modem/m141/words/ale_frame.hpp"
#include "modem/m141/words/ale_word.hpp"

#include <algorithm>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <numbers>
#include <random>
#include <span>
#include <string_view>
#include <vector>

using ::modem::m141::Ale2GEngine;
using ::modem::m141::Ale2GFrame;
using ::modem::m141::Ale2GWordType;
using ::modem::m141::ale_build_sounding;
using ::modem::m141::ale_default_amplitude;
using ::modem::m141::ale_encode_frame;
using ::modem::m141::ale_render_symbols;
using ::modem::m141::ale_samples_per_symbol;
namespace modem_app
{

using ::modem::common::Result;
using ::modem::m141::ale_receive;

namespace
{

struct BenchOptions
{
    double snr_from{-6.0};
    double snr_to{12.0};
    double snr_step{1.0};
    std::size_t trials{40U};
    std::size_t words{4U};
    std::uint32_t seed{1U};
    bool verbose{};

    // Everything the receiver is told, so a sweep varies exactly one thing at a time.
    // The engine defaults to `hard` here rather than to the receiver's own default:
    // the bench exists to measure improvements against the baseline, so the baseline
    // is what it runs unless told otherwise.
    ::modem::m141::Ale2GReceiveOptions receive{.engine = ::modem::m141::Ale2GEngine::hard};
};

struct TrialResult
{
    std::size_t transmitted{};
    std::size_t recovered{};
    std::size_t spurious{};
};

[[nodiscard]] double measure_power(std::span<const float> audio) noexcept
{
    double sum = 0.0;

    for (const float sample : audio)
    {
        sum += static_cast<double>(sample) * static_cast<double>(sample);
    }

    return audio.empty() ? 0.0 : (sum / static_cast<double>(audio.size()));
}

// One trial: render the frame, add AWGN for this SNR, decode, score.
[[nodiscard]] TrialResult run_trial(const ::modem::m141::Ale2GFrame& frame, std::span<const float> clean, double snr_db, std::uint32_t seed, const ::modem::m141::Ale2GReceiveOptions& receive)
{
    const double signal_power = measure_power(clean);
    const double noise_in_3k = signal_power / std::pow(10.0, snr_db / 10.0);
    const double total_variance = noise_in_3k * (static_cast<double>(::modem::m141::ale_audio_sample_rate_hz.hertz()) / 2.0) / 3000.0;
    const double sigma = std::sqrt(total_variance);
    std::mt19937 noise_engine{seed};
    std::normal_distribution<double> gaussian{0.0, sigma};
    std::vector<float> noisy(clean.size(), 0.0F);

    for (std::size_t index = 0U; index < clean.size(); ++index)
    {
        noisy[index] = static_cast<float>(static_cast<double>(clean[index]) + gaussian(noise_engine));
    }

    std::vector<::modem::m141::Ale2GReceivedWord> received(frame.word_count() * 4U + 16U);
    const Result<::modem::m141::Ale2GReceiveReport> report = ale_receive(noisy, received, receive);
    TrialResult result{};
    result.transmitted = frame.word_count();

    if (!report.has_value())
    {
        return result;
    }

    // Score by multiset: every decoded word that matches a transmitted word (each
    // transmitted word consumed at most once) counts as recovered; anything else is
    // spurious. Position is not required to match - a receiver that acquires late
    // still recovered the words it heard.
    std::vector<bool> consumed(frame.word_count(), false);

    for (std::size_t index = 0U; index < report.value().words_written; ++index)
    {
        bool matched = false;

        for (std::size_t candidate = 0U; candidate < frame.word_count(); ++candidate)
        {
            if (!consumed[candidate] && (frame.words()[candidate] == received[index].word))
            {
                consumed[candidate] = true;
                matched = true;
                break;
            }
        }

        if (matched)
        {
            ++result.recovered;
        }
        else
        {
            ++result.spurious;
        }
    }

    return result;
}

// Print every accepted word of one trial, flagging which were actually transmitted.
void dump_trial(const ::modem::m141::Ale2GFrame& frame, std::span<const float> clean, double snr_db, std::uint32_t seed, const ::modem::m141::Ale2GReceiveOptions& receive)
{
    const double signal_power = measure_power(clean);
    const double noise_in_3k = signal_power / std::pow(10.0, snr_db / 10.0);
    const double sigma = std::sqrt(noise_in_3k * (static_cast<double>(::modem::m141::ale_audio_sample_rate_hz.hertz()) / 2.0) / 3000.0);
    std::mt19937 noise_engine{seed};
    std::normal_distribution<double> gaussian{0.0, sigma};
    std::vector<float> noisy(clean.size(), 0.0F);

    for (std::size_t index = 0U; index < clean.size(); ++index)
    {
        noisy[index] = static_cast<float>(static_cast<double>(clean[index]) + gaussian(noise_engine));
    }

    std::vector<::modem::m141::Ale2GReceivedWord> received(256U);
    const Result<::modem::m141::Ale2GReceiveReport> report = ale_receive(noisy, received, receive);

    if (!report.has_value())
    {
        std::printf("#   dump: receive failed\n");
        return;
    }

    std::printf("#   dump @ %.1f dB: offset=%zu dominance=%.4f symbols=%zu detected=%zu (transmitted %zu)\n", snr_db, report.value().timing_offset,
                static_cast<double>(report.value().timing_dominance), report.value().symbols_demodulated, report.value().words_detected, frame.word_count());

    for (std::size_t index = 0U; index < report.value().words_written; ++index)
    {
        const ::modem::m141::Ale2GReceivedWord& word = received[index];
        bool transmitted = false;

        for (const std::uint32_t sent : frame.words())
        {
            if (sent == word.word)
            {
                transmitted = true;
                break;
            }
        }

        std::printf("#     sym %5zu  word=0x%06lX  golay=%u/%u votes=%u residual=%u  %s\n", word.symbol_index, static_cast<unsigned long>(word.word), static_cast<unsigned>(word.errors_a),
                    static_cast<unsigned>(word.errors_b), static_cast<unsigned>(word.vote_disagreements), static_cast<unsigned>(word.symbol_mismatches), transmitted ? "SENT" : "<-- SPURIOUS");
    }
}

[[nodiscard]] bool parse_double(std::string_view text, double& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return (result.ec == std::errc{}) && (result.ptr == (text.data() + text.size()));
}

[[nodiscard]] bool parse_size(std::string_view text, std::size_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return (result.ec == std::errc{}) && (result.ptr == (text.data() + text.size()));
}

} // namespace
} // namespace modem_app

int main(int argc, char** argv)
{
    using namespace modem::m141;
    modem_app::BenchOptions options{};

    for (int index = 1; index < argc; ++index)
    {
        const std::string_view flag{argv[index]};
        const bool has_value = ((index + 1) < argc);
        const std::string_view value = has_value ? std::string_view{argv[index + 1]} : std::string_view{};

        if ((flag == "--snr-from") && modem_app::parse_double(value, options.snr_from))
        {
            ++index;
        }
        else if ((flag == "--snr-to") && modem_app::parse_double(value, options.snr_to))
        {
            ++index;
        }
        else if ((flag == "--step") && modem_app::parse_double(value, options.snr_step))
        {
            ++index;
        }
        else if ((flag == "--trials") && modem_app::parse_size(value, options.trials))
        {
            ++index;
        }
        else if ((flag == "--words") && modem_app::parse_size(value, options.words))
        {
            ++index;
        }
        else if (flag == "--verbose")
        {
            options.verbose = true;
        }
        else if ((flag == "--max-votes") && has_value)
        {
            std::size_t v = 0U;

            if (!modem_app::parse_size(value, v))
            {
                return 2;
            }

            options.receive.maximum_vote_disagreements = static_cast<std::uint8_t>(v);
            ++index;
        }
        else if ((flag == "--engine") && has_value && ((value == "hard") || (value == "soft") || (value == "xw")))
        {
            options.receive.engine = (value == "xw") ? Ale2GEngine::soft_cross_word : (value == "soft") ? Ale2GEngine::soft : Ale2GEngine::hard;
            ++index;
        }
        else if ((flag == "--excision") && has_value && ((value == "on") || (value == "off")))
        {
            // Per-tone interference excision, so the sweep can price it rather than
            // assume it: it is the receiver's default, and a default that has never
            // been measured against its own absence is a guess.
            options.receive.remove_tone_background = (value == "on");
            ++index;
        }
        else
        {
            std::fprintf(stderr, "usage: modem_ale_2g_bench [--snr-from dB] [--snr-to dB] [--step dB]\n"
                                 "                        [--trials N] [--words N]\n"
                                 "                        [--engine hard|soft|xw] [--excision on|off]\n"
                                 "SNR is referenced to a 3 kHz noise bandwidth.\n");
            return 2;
        }
    }

    if ((options.snr_step <= 0.0) || (options.trials == 0U) || (options.words == 0U))
    {
        std::fprintf(stderr, "invalid options\n");
        return 2;
    }

    // A sounding is the natural bench frame: it is what a receiver must pull out of the
    // noise before anything else can happen.
    Ale2GFrame frame{};
    const modem::common::Status built = ale_build_sounding(frame, Ale2GWordType::twas, "KG7", options.words);

    if (!built.is_ok())
    {
        std::fprintf(stderr, "frame build failed: %s\n", built.message);
        return 1;
    }

    std::vector<std::uint8_t> symbols(frame.symbol_count(), 0U);

    if (!ale_encode_frame(frame, symbols).has_value())
    {
        std::fprintf(stderr, "frame encode failed\n");
        return 1;
    }

    // Guard silence either side of the transmission. Without it the audio ends exactly
    // on the last symbol, so any non-zero timing alignment truncates it and the final
    // word is lost - an artifact of the harness, not the receiver. Real transmissions
    // are surrounded by silence, and the leading pad also exercises the energy-gated
    // acquisition rather than letting the signal start conveniently at sample 0.
    constexpr std::size_t guard_symbols = 4U;
    constexpr std::size_t guard_samples = guard_symbols * ale_samples_per_symbol;
    std::vector<float> clean((symbols.size() * ale_samples_per_symbol) + (2U * guard_samples), 0.0F);
    const std::span<float> body{clean.data() + guard_samples, symbols.size() * ale_samples_per_symbol};

    if (!ale_render_symbols(symbols, ale_default_amplitude, body).has_value())
    {
        std::fprintf(stderr, "render failed\n");
        return 1;
    }

    std::printf("# 2G ALE receiver bench - hard-decision baseline\n");
    std::printf("# frame: %zu words (%.2f s), %zu trials per point, SNR in 3 kHz\n", frame.word_count(), static_cast<double>(frame.duration_ms()) / 1000.0, options.trials);
    std::printf("# %8s %10s %10s %10s\n", "snr_db", "recovery", "wer", "spurious");
    std::size_t snr_index = 0U;

    for (double snr = options.snr_from; snr <= (options.snr_to + 1.0e-9); snr += options.snr_step, ++snr_index)
    {
        std::size_t transmitted = 0U;
        std::size_t recovered = 0U;
        std::size_t spurious = 0U;

        for (std::size_t trial = 0U; trial < options.trials; ++trial)
        {
            // Derive the seed from the SNR VALUE, never its index in the sweep:
            // otherwise the same SNR gets different noise depending on where the sweep
            // started, and two runs are not comparable. Quantized to 0.01 dB.
            const auto snr_key = static_cast<std::uint32_t>(static_cast<std::int32_t>(std::lround(snr * 100.0)) + 100000);
            const std::uint32_t seed = (options.seed * 2654435761U) ^ (snr_key * 40503U) ^ (static_cast<std::uint32_t>(trial) * 2246822519U);

            if (options.verbose && (trial == 0U))
            {
                modem_app::dump_trial(frame, clean, snr, seed, options.receive);
            }

            const modem_app::TrialResult result = modem_app::run_trial(frame, clean, snr, seed, options.receive);
            transmitted += result.transmitted;
            recovered += result.recovered;
            spurious += result.spurious;
        }

        const double recovery = (transmitted == 0U) ? 0.0 : (static_cast<double>(recovered) / static_cast<double>(transmitted));
        std::printf("  %8.2f %10.4f %10.4f %10zu\n", snr, recovery, 1.0 - recovery, spurious);
        std::fflush(stdout);
    }

    return 0;
}
