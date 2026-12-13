// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// modem_ale_2g_link_bench - 2G ALE LINK-completion characterization bench.
//
// The receiver bench (ale_2g_bench) measures WORD recovery: does a word survive the
// channel. This measures the thing above it - does a full A.5.5 three-way handshake
// COMPLETE over the channel. It drives two real link stations through the real modem and
// calibrated AWGN, both directions, and reports the fraction of trials in which BOTH ends
// reach the linked state, swept against SNR.
//
// This is the link-layer analogue of the receiver waterfall, and the direct answer to
// "how reliably is a link established", as opposed to "how reliably is a word recovered". Every
// leg - call, response, acknowledgment - goes through its own AWGN realization, so a link
// fails if any one of its three transmissions is corrupted past recovery.
//
// SNR CONVENTION and DETERMINISM follow ale_2g_bench exactly: 3 kHz-referenced SNR,
// signal power measured on the rendered body, and per-trial seeds derived from the SNR
// value so a run is reproducible and comparable across engines. This bench is a
// measurement tool, not a ctest gate: it is stochastic and slow, and its output is a
// characterization artifact, like the receiver waterfall.

#include "modem/m141/link/link_station.hpp"
#include "modem/m141/modulation/tone_synth.hpp"
#include "modem/m141/profiles/ale_2g_profile.hpp"
#include "modem/m141/rx/frame_assembler.hpp"
#include "modem/m141/rx/receiver.hpp"
#include "modem/m141/words/ale_frame.hpp"

#include <array>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <random>
#include <span>
#include <string_view>
#include <vector>

using ::modem::m141::Ale2GEngine;
using ::modem::m141::ale_max_address_characters;
namespace modem_app
{

using ::modem::common::Result;
using ::modem::m141::Ale2GLinkAction;
using ::modem::m141::Ale2GLinkStation;
using ::modem::m141::Ale2GReceivedFrame;
using ::modem::m141::ale_encode_frame;
using ::modem::m141::ale_receive;

namespace
{

struct LinkBenchOptions
{
    double snr_from{-4.0};
    double snr_to{12.0};
    double snr_step{2.0};
    std::size_t trials{24U};
    std::uint32_t seed{1U};
    // Table A-II's conformance test uses ONE-word (3-char) addresses, which keep the response and
    // acknowledgment to two words. Default to that; longer callsigns are a harder, non-spec case.
    std::string_view caller{"KG7"};
    std::string_view callee{"ABC"};
    ::modem::m141::Ale2GReceiveOptions receive{}; // the production default engine, not the hard baseline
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

// Render one frame, add AWGN calibrated to `snr_db` (referenced to the rendered body's
// power in a 3 kHz bandwidth), then demodulate and reassemble it - the channel one leg of
// the handshake crosses. Returns the reassembled frame the far station would see.
[[nodiscard]] ::modem::m141::Ale2GReceivedFrame channel(const ::modem::m141::Ale2GFrame& frame, double snr_db, std::uint32_t seed, const ::modem::m141::Ale2GReceiveOptions& receive)
{
    if (frame.word_count() == 0U)
    {
        return ::modem::m141::Ale2GReceivedFrame{};
    }

    std::vector<std::uint8_t> symbols(frame.symbol_count(), 0U);

    if (!ale_encode_frame(frame, symbols).has_value())
    {
        return ::modem::m141::Ale2GReceivedFrame{};
    }

    constexpr std::size_t guard = 4U * ::modem::m141::ale_samples_per_symbol;
    const std::size_t body_samples = symbols.size() * ::modem::m141::ale_samples_per_symbol;
    std::vector<float> audio(guard + body_samples + guard, 0.0F);
    const std::span<float> body{audio.data() + guard, body_samples};

    if (!::modem::m141::ale_render_symbols(symbols, ::modem::m141::ale_default_amplitude, body).has_value())
    {
        return ::modem::m141::Ale2GReceivedFrame{};
    }

    const double signal_power = measure_power(body);
    const double noise_in_3k = signal_power / std::pow(10.0, snr_db / 10.0);
    const double sigma = std::sqrt(noise_in_3k * (static_cast<double>(::modem::m141::ale_audio_sample_rate_hz.hertz()) / 2.0) / 3000.0);
    std::mt19937 noise_engine{seed};
    std::normal_distribution<double> gaussian{0.0, sigma};

    for (float& sample : audio)
    {
        sample = static_cast<float>(static_cast<double>(sample) + gaussian(noise_engine));
    }

    std::vector<::modem::m141::Ale2GReceivedWord> words((frame.word_count() * 4U) + 64U);
    const Result<::modem::m141::Ale2GReceiveReport> report = ale_receive(audio, words, receive);
    ::modem::m141::Ale2GFrameAssembler assembler{};

    if (report.has_value())
    {
        for (std::size_t index = 0U; index < report.value().words_written; ++index)
        {
            static_cast<void>(assembler.add(words[index]));
        }
    }

    static_cast<void>(assembler.flush());
    return assembler.completed();
}

// 0 = linked; 1/2/3 = the leg (call / response / acknowledgment) that failed.
[[nodiscard]] int run_link_trial(double snr_db, std::uint32_t seed, std::string_view caller, std::string_view callee, const ::modem::m141::Ale2GReceiveOptions& receive)
{
    using namespace modem::m141;
    Ale2GLinkStation alpha{};
    Ale2GLinkStation bravo{};

    if (!alpha.configure(caller).is_ok() || !bravo.configure(callee).is_ok())
    {
        return 1;
    }

    // Leg 1: the call. alpha originates; bravo must hear it and respond.
    if (!alpha.begin_call(callee, 0U).has_value())
    {
        return 1;
    }

    const Ale2GReceivedFrame call_rx = channel(alpha.outgoing(), snr_db, seed ^ 0x11111111U, receive);
    static_cast<void>(alpha.on_transmit_complete(0U));

    if (bravo.on_frame(call_rx, 0U).action != Ale2GLinkAction::transmit)
    {
        return 1;
    }

    // Leg 2: the response. bravo answers; alpha must hear it and acknowledge.
    const Ale2GReceivedFrame response_rx = channel(bravo.outgoing(), snr_db, seed ^ 0x22222222U, receive);
    static_cast<void>(bravo.on_transmit_complete(0U));

    if (alpha.on_frame(response_rx, 0U).action != Ale2GLinkAction::transmit)
    {
        return 2;
    }

    // Leg 3: the acknowledgment. alpha links on sending it; bravo links on hearing it.
    const Ale2GReceivedFrame ack_rx = channel(alpha.outgoing(), snr_db, seed ^ 0x33333333U, receive);
    static_cast<void>(alpha.on_transmit_complete(0U));
    static_cast<void>(bravo.on_frame(ack_rx, 0U));

    return (alpha.is_linked() && bravo.is_linked()) ? 0 : 3;
}

// Print one frame as `<label>-words:` (hex) and `<label>-symbols:` (tribits), the format the
// pathsim link campaign parses - the exact bytes the real transmitter would put on the air.
void print_frame_dump(const char* label, const ::modem::m141::Ale2GFrame& frame)
{
    std::printf("%s-words:", label);

    for (const std::uint32_t word : frame.words())
    {
        std::printf(" %06lX", static_cast<unsigned long>(word));
    }

    std::printf("\n%s-symbols:", label);
    std::vector<std::uint8_t> symbols(frame.symbol_count(), 0U);

    if (ale_encode_frame(frame, symbols).has_value())
    {
        for (const std::uint8_t symbol : symbols)
        {
            std::printf(" %u", static_cast<unsigned>(symbol));
        }
    }

    std::printf("\n");
}

// Run one clean handshake (caller calls callee) and dump the three frames the stations build, so
// the fading campaign drives the real call/response/ack through pathsim.
[[nodiscard]] int dump_handshake(std::string_view caller, std::string_view callee, const ::modem::m141::Ale2GReceiveOptions& receive)
{
    using namespace modem::m141;
    Ale2GLinkStation alpha{};
    Ale2GLinkStation bravo{};

    if (!alpha.configure(caller).is_ok() || !bravo.configure(callee).is_ok())
    {
        return 1;
    }

    if (!alpha.begin_call(callee, 0U).has_value())
    {
        return 1;
    }

    print_frame_dump("call", alpha.outgoing());
    const Ale2GReceivedFrame call_rx = channel(alpha.outgoing(), 100.0, 1U, receive); // noiseless
    static_cast<void>(alpha.on_transmit_complete(0U));

    if (bravo.on_frame(call_rx, 0U).action != Ale2GLinkAction::transmit)
    {
        return 1;
    }

    print_frame_dump("response", bravo.outgoing());
    const Ale2GReceivedFrame response_rx = channel(bravo.outgoing(), 100.0, 2U, receive);
    static_cast<void>(bravo.on_transmit_complete(0U));

    if (alpha.on_frame(response_rx, 0U).action != Ale2GLinkAction::transmit)
    {
        return 1;
    }

    print_frame_dump("ack", alpha.outgoing());
    return 0;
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
    modem_app::LinkBenchOptions options{};
    bool dump = false;

    for (int index = 1; index < argc; ++index)
    {
        const std::string_view flag{argv[index]};
        const bool has_value = ((index + 1) < argc);
        const std::string_view value = has_value ? std::string_view{argv[index + 1]} : std::string_view{};

        if (flag == "--dump-handshake")
        {
            dump = true;
        }
        else if ((flag == "--snr-from") && modem_app::parse_double(value, options.snr_from))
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
        else if ((flag == "--caller") && has_value && !value.empty() && (value.size() <= ale_max_address_characters))
        {
            options.caller = value;
            ++index;
        }
        else if ((flag == "--callee") && has_value && !value.empty() && (value.size() <= ale_max_address_characters))
        {
            options.callee = value;
            ++index;
        }
        else if ((flag == "--engine") && has_value && ((value == "hard") || (value == "soft") || (value == "xw")))
        {
            options.receive.engine = (value == "xw") ? Ale2GEngine::soft_cross_word : (value == "soft") ? Ale2GEngine::soft : Ale2GEngine::hard;
            ++index;
        }
        else
        {
            std::fprintf(stderr, "usage: modem_ale_2g_link_bench [--snr-from dB] [--snr-to dB] [--step dB]\n"
                                 "                             [--trials N] [--engine hard|soft|xw]\n"
                                 "Reports the fraction of A.5.5 handshakes that COMPLETE (both ends linked)\n"
                                 "versus SNR (3 kHz reference). leg1/2/3 are the call/response/ack failure shares.\n");
            return 2;
        }
    }

    if (dump)
    {
        return modem_app::dump_handshake(options.caller, options.callee, options.receive);
    }

    if ((options.snr_step <= 0.0) || (options.trials == 0U))
    {
        std::fprintf(stderr, "invalid options\n");
        return 2;
    }

    std::printf("# 2G ALE link-completion bench - full A.5.5 handshake through AWGN, both directions\n");
    std::printf("# %zu trials per point, SNR in 3 kHz; a link needs all three legs to survive\n", options.trials);
    std::printf("# %8s %10s %8s %8s %8s\n", "snr_db", "link_rate", "leg1", "leg2", "leg3");

    for (double snr = options.snr_from; snr <= (options.snr_to + 1.0e-9); snr += options.snr_step)
    {
        std::size_t linked = 0U;
        std::array<std::size_t, 4U> failed{}; // index by returned leg (0 unused for failures)

        for (std::size_t trial = 0U; trial < options.trials; ++trial)
        {
            const auto snr_key = static_cast<std::uint32_t>(static_cast<std::int32_t>(std::lround(snr * 100.0)) + 100000);
            const std::uint32_t seed = (options.seed * 2654435761U) ^ (snr_key * 40503U) ^ (static_cast<std::uint32_t>(trial) * 2246822519U);
            const int leg = modem_app::run_link_trial(snr, seed, options.caller, options.callee, options.receive);

            if (leg == 0)
            {
                ++linked;
            }
            else
            {
                ++failed[static_cast<std::size_t>(leg)];
            }
        }

        const double denom = static_cast<double>(options.trials);
        std::printf("  %8.2f %10.4f %8.3f %8.3f %8.3f\n", snr, static_cast<double>(linked) / denom, static_cast<double>(failed[1]) / denom, static_cast<double>(failed[2]) / denom,
                    static_cast<double>(failed[3]) / denom);
        std::fflush(stdout);
    }

    return 0;
}
