// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// modem_ale_2g_tx_live - transmit 2G ALE traffic as live 48 kHz audio out a named
// WinMM output device (the virtual audio cable).
//
// BENCH AND VIRTUAL AUDIO CABLE ONLY. This tool plays audio into an output device, and it may only ever drive the
// VB-Audio virtual cable on the bench. Unless the output device name contains "CABLE", or the operator passes
// --allow-real-audio-device, it prints a refusal naming the device and the flag and exits non-zero before it opens
// anything (bench_guard.hpp). Never run it against the COMMCEN station radios; the M710 transceivers never transmit.
// There is no PTT, CAT or rig-keying path in this tool (keying is a VOX lead tone into the audio device) and none
// may be added. See README.md in this directory. "--dump" in place of the device prints the words and tribits and
// plays nothing.
//
// Purpose: prove the ALE transmit chain against an INDEPENDENT 2G ALE receiver.
// Everything from the frame structure to the tones comes from modem/m141/; this
// tool only sequences it and hands the float samples to the host NativeAudioDevice
// playback path (audio/), so device selection and threading match the live station.
//
// Frames follow A.5.2.5: the words of a frame go out BACK TO BACK with no gap,
// because a receiver self-synchronizes on word phase (there is no unique sync word)
// and a scanning receiver must be caught mid-scan. That is why this does not use
// m110_tx_live's inter-transmission silence.
//
// No WAV is involved: samples go from the synthesizer straight to the device, which
// keeps this tool clear of the shared PCM/WAV question entirely.

#include "audio/audio.hpp"
#include "bench_guard.hpp"
#include "modem/m141/modulation/tone_synth.hpp"
#include "modem/m141/profiles/ale_2g_profile.hpp"
#include "modem/m141/words/ale_frame.hpp"
#include "modem/m141/words/ale_word.hpp"

#include <array>
#include <atomic>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <span>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

using ::modem::m141::Ale2GFrame;
using ::modem::m141::Ale2GWordType;
using ::modem::m141::ale_audio_sample_rate_hz;
using ::modem::m141::ale_build_individual_call;
using ::modem::m141::ale_build_message;
using ::modem::m141::ale_build_sounding;
using ::modem::m141::ale_default_amplitude;
using ::modem::m141::ale_encode_frame;
using ::modem::m141::ale_render_symbols;
using ::modem::m141::ale_samples_per_symbol;
using ::modem::m141::ale_scanning_call_words;
namespace modem_app
{

struct AlePlayback
{
    static constexpr std::size_t edge_silence_samples = ::modem::m141::ale_audio_sample_rate_hz.hertz() / 2U; // 0.5 s
    static constexpr std::size_t channel_count = 2U;

    std::span<const float> transmission{};
    float gain{};
    std::size_t index{};
    std::size_t leading_silence{edge_silence_samples};
    std::size_t trailing_silence{};
    std::atomic<bool> finished{};

    void fill(std::span<float> output) noexcept
    {
        for (std::size_t frame = 0U; frame < output.size() / channel_count; ++frame)
        {
            float sample{};

            if (leading_silence != 0U)
            {
                --leading_silence;
            }
            else if (index < transmission.size())
            {
                sample = transmission[index++] * gain;

                if (index == transmission.size())
                {
                    trailing_silence = edge_silence_samples;
                }
            }
            else if (trailing_silence != 0U)
            {
                --trailing_silence;

                if (trailing_silence == 0U)
                {
                    finished.store(true);
                }
            }

            output[(frame * channel_count)] = sample;
            output[(frame * channel_count) + 1U] = sample;
        }
    }
};

static void ale_playback_callback(void* context, std::span<const float>, std::span<float> playback) noexcept
{
    static_cast<AlePlayback*>(context)->fill(playback);
}

static bool parse_size(std::string_view text, std::size_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return (result.ec == std::errc{}) && (result.ptr == (text.data() + text.size()));
}

static bool parse_level(std::string_view text, float& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return (result.ec == std::errc{}) && (result.ptr == (text.data() + text.size())) && (value >= -100.0F) && (value <= 0.0F);
}

static void print_frame(const ::modem::m141::Ale2GFrame& frame) noexcept
{
    std::printf("frame: %zu words, %zu symbols, %.2f s on air\n", frame.word_count(), frame.symbol_count(), static_cast<double>(frame.duration_ms()) / 1000.0);
    std::size_t index = 0U;

    for (const std::uint32_t word : frame.words())
    {
        std::printf("  [%2zu] %-4.*s '%c%c%c'  0x%06lX\n", index, static_cast<int>(::modem::m141::ale_word_type_name(::modem::m141::ale_word_type(word)).size()),
                    ::modem::m141::ale_word_type_name(::modem::m141::ale_word_type(word)).data(), ::modem::m141::ale_word_character(word, 0U), ::modem::m141::ale_word_character(word, 1U),
                    ::modem::m141::ale_word_character(word, 2U), static_cast<unsigned long>(word));
        ++index;
    }
}

static void print_usage(std::FILE* out) noexcept
{
    std::fprintf(out, "usage:\n"
                      "  modem_ale_2g_tx_live sound   <own-addr> <repeats> <level-dBFS> <device|--dump>\n"
                      "  modem_ale_2g_tx_live call    <dest-addr> <own-addr> <scan-seconds> <level-dBFS> <device|--dump>\n"
                      "  modem_ale_2g_tx_live message <dest-addr> <own-addr> <text> <scan-seconds> <level-dBFS> <device|--dump>\n"
                      "  modem_ale_2g_tx_live word    <type> <3-characters> <repeats> <level-dBFS> <device|--dump>\n"
                      "\n"
                      "options (anywhere after the program name):\n"
                      "  --allow-real-audio-device   drive an output device whose name does not contain \"CABLE\"\n"
                      "  --help, -h                  this text\n"
                      "\n"
                      "addresses are 1..15 characters (padded to multiples of 3 with '@');\n"
                      "word types: data thru to twas from tis cmd rep\n"
                      "--dump in place of the device prints the frame's words and tribit symbols and plays nothing.\n"
                      "\n"
                      "WHAT IT WILL DRIVE. The device must be either the VB-Audio virtual cable (its name contains\n"
                      "\"CABLE\") or the one device named by --transmit-device, with --transmit given. Any other\n"
                      "output, \"default\" included, is refused unless --allow-real-audio-device is given. An M710 is\n"
                      "never permitted; the M710 transceivers never transmit. There is no PTT, CAT or rig keying\n"
                      "here: keying is a VOX lead tone into the audio device, so a radio transmits only if its VOX\n"
                      "hears it.\n"
                      "\n"
                      "examples (into the virtual cable):\n"
                      "  modem_ale_2g_tx_live sound KG7HF 6 -6 \"CABLE Input (VB-Audio Virtual C\"\n"
                      "  modem_ale_2g_tx_live call  BRAVO KG7HF 3 -6 \"CABLE Input (VB-Audio Virtual C\"\n"
                      "  modem_ale_2g_tx_live message BRAVO KG7HF \"HELLO\" 3 -6 \"CABLE Input (VB-Audio Virtual C\"\n"
                      "  modem_ale_2g_tx_live sound KG7HF 6 -6 --dump\n");
}

// What a command line asks for: the frame, the level, and where it goes (a device name, "default" or --dump).
struct LiveRequest
{
    Ale2GFrame frame{};
    float level_dbfs{};
    std::string_view device_argument{};
    modem::common::Status build_status{modem::common::Status::success()};
};

enum class RequestOutcome : std::uint8_t
{
    built,
    usage,
    build_failed
};

[[nodiscard]] static RequestOutcome finish_request(LiveRequest& request, const modem::common::Status& status) noexcept
{
    request.build_status = status;
    return status.is_ok() ? RequestOutcome::built : RequestOutcome::build_failed;
}

// sound <own-addr> <repeats> <level-dBFS> <device>
[[nodiscard]] static RequestOutcome build_sound(char** argv, LiveRequest& request) noexcept
{
    std::size_t repeats{};

    if (!parse_size(argv[3], repeats) || !parse_level(argv[4], request.level_dbfs))
    {
        return RequestOutcome::usage;
    }

    request.device_argument = argv[5];
    // A sounding is unilateral and invites nothing: TWAS is the conventional
    // conclusion for a beacon-style sound (A.5.3 / A.5.2.3.3).
    return finish_request(request, ale_build_sounding(request.frame, Ale2GWordType::twas, argv[2], repeats));
}

// call <dest-addr> <own-addr> <scan-seconds> <level-dBFS> <device>
[[nodiscard]] static RequestOutcome build_call(char** argv, LiveRequest& request) noexcept
{
    std::size_t scan_seconds{};

    if (!parse_size(argv[4], scan_seconds) || !parse_level(argv[5], request.level_dbfs))
    {
        return RequestOutcome::usage;
    }

    request.device_argument = argv[6];
    return finish_request(request, ale_build_individual_call(request.frame, argv[2], argv[3], ale_scanning_call_words(scan_seconds * 1000U), Ale2GWordType::tis));
}

// message <dest-addr> <own-addr> <text> <scan-seconds> <level-dBFS> <device>
[[nodiscard]] static RequestOutcome build_message_request(char** argv, LiveRequest& request) noexcept
{
    std::size_t scan_seconds{};

    if (!parse_size(argv[5], scan_seconds) || !parse_level(argv[6], request.level_dbfs))
    {
        return RequestOutcome::usage;
    }

    request.device_argument = argv[7];
    return finish_request(request, ale_build_message(request.frame, argv[2], argv[3], argv[4], ale_scanning_call_words(scan_seconds * 1000U), Ale2GWordType::tis));
}

// word <type> <3-characters> <repeats> <level-dBFS> <device>
[[nodiscard]] static RequestOutcome build_word(char** argv, LiveRequest& request) noexcept
{
    Ale2GWordType type{};
    std::size_t repeats{};

    if (!::modem::m141::ale_parse_word_type(argv[2], type) || !parse_size(argv[4], repeats) || !parse_level(argv[5], request.level_dbfs))
    {
        return RequestOutcome::usage;
    }

    request.device_argument = argv[6];
    const std::string_view characters{argv[3]};
    modem::common::Status status = modem::common::Status::success();

    for (std::size_t repetition = 0U; (repetition < repeats) && status.is_ok(); ++repetition)
    {
        status = request.frame.add(type, characters);
    }

    return finish_request(request, status);
}

// argv[1] is the mode; the argument count is part of each mode's shape.
[[nodiscard]] static RequestOutcome build_request(int argc, char** argv, LiveRequest& request) noexcept
{
    const std::string_view mode{argv[1]};

    if ((mode == "sound") && (argc == 6))
    {
        return build_sound(argv, request);
    }

    if ((mode == "call") && (argc == 7))
    {
        return build_call(argv, request);
    }

    if ((mode == "message") && (argc == 8))
    {
        return build_message_request(argv, request);
    }

    if ((mode == "word") && (argc == 7))
    {
        return build_word(argv, request);
    }

    return RequestOutcome::usage;
}

// "--dump" in place of a device: emit the frame's words and tribit symbols in a
// parseable form and stop. The pathsim campaign renders its own 8 kHz stimulus
// from these, which keeps WAV writing out of the C++ tools entirely.
static void dump_frame(const Ale2GFrame& frame, const std::vector<std::uint8_t>& symbols, std::size_t symbol_count) noexcept
{
    std::printf("words:");

    for (const std::uint32_t word : frame.words())
    {
        std::printf(" 0x%06lX", static_cast<unsigned long>(word));
    }

    std::printf("\nsymbols:");

    for (std::size_t index = 0U; index < symbol_count; ++index)
    {
        std::printf(" %u", static_cast<unsigned>(symbols[index]));
    }

    std::printf("\n");
}

// Play the rendered audio out the requested device and wait for it to drain. Only reached once the bench guard has passed.
// `virtual_cable_only` is the guard's second line, repeated by the audio layer on the device it resolves.
[[nodiscard]] static int play_audio(std::span<const float> audio, float level_dbfs, std::string_view requested_device, bool virtual_cable_only) noexcept
{
    AlePlayback playback{audio, std::pow(10.0F, level_dbfs / 20.0F)};
    NativeAudioDevice device;
    const AudioConfig config{ale_audio_sample_rate_hz.hertz(), static_cast<std::uint16_t>(AlePlayback::channel_count), 960U, 0U, AudioStreamMode::playback, {}, requested_device, virtual_cable_only};
    auto status = device.open(config, &ale_playback_callback, &playback);

    if (!status.is_ok())
    {
        std::fprintf(stderr, "failed to open audio output: %s\n", status.message);
        return 1;
    }

    const std::string_view shown_device = requested_device.empty() ? std::string_view{"the default output"} : requested_device;
    std::fprintf(stderr, "playing through %.*s\n", static_cast<int>(shown_device.size()), shown_device.data());
    status = device.start();

    if (!status.is_ok())
    {
        std::fprintf(stderr, "failed to start audio output: %s\n", status.message);
        static_cast<void>(device.close());
        return 1;
    }

    while (!playback.finished.load())
    {
        std::this_thread::sleep_for(std::chrono::milliseconds{20});
    }

    static_cast<void>(device.stop());

    const auto statistics = device.statistics();

    static_cast<void>(device.close());

    std::printf("done: blocks=%lu underruns=%lu\n", static_cast<unsigned long>(statistics.processed_blocks), static_cast<unsigned long>(statistics.output_underruns));

    return 0;
}

} // namespace modem_app

int main(int argc, char** argv)
{
    if (modem_app::has_flag(argc, argv, "--help") || modem_app::has_flag(argc, argv, "-h"))
    {
        modem_app::print_usage(stdout);
        return 0;
    }

    modem_app::TransmitGate gate{};
    gate.allow_real_device = modem_app::take_flag(argc, argv, modem_app::allow_real_audio_device_flag);
    gate.armed = modem_app::take_flag(argc, argv, modem_app::transmit_flag);
    // Taken with its value, because every other argument here is positional.
    gate.permitted_device = modem_app::take_option(argc, argv, modem_app::transmit_device_flag);
    modem_app::LiveRequest request{};

    if (argc < 2)
    {
        modem_app::print_usage(stderr);
        return 2;
    }

    const modem_app::RequestOutcome outcome = modem_app::build_request(argc, argv, request);

    if (outcome == modem_app::RequestOutcome::usage)
    {
        modem_app::print_usage(stderr);
        return 2;
    }

    if (outcome == modem_app::RequestOutcome::build_failed)
    {
        std::fprintf(stderr, "frame build failed: %s\n", request.build_status.message);
        return 2;
    }

    const Ale2GFrame& frame = request.frame;
    // ---- encode the frame and render it -----------------------------------------
    std::vector<std::uint8_t> symbols(frame.symbol_count(), 0U);
    const modem::common::Result<std::size_t> encoded = ale_encode_frame(frame, symbols);

    if (!encoded.has_value())
    {
        std::fprintf(stderr, "frame encode failed: %s\n", encoded.error().message);
        return 1;
    }

    std::vector<float> audio(symbols.size() * ale_samples_per_symbol, 0.0F);
    const modem::common::Result<std::size_t> rendered = ale_render_symbols(symbols, ale_default_amplitude, audio);

    if (!rendered.has_value())
    {
        std::fprintf(stderr, "render failed: %s\n", rendered.error().message);
        return 1;
    }

    if (request.device_argument == "--dump")
    {
        modem_app::dump_frame(frame, symbols, encoded.value());
        return 0;
    }

    // ---- the bench guard (bench_guard.hpp), before anything is opened ----------------
    const std::string_view requested_device = (request.device_argument == "default") ? std::string_view{} : request.device_argument;
    gate.output_device = requested_device;

    // tx_live exists to PLAY a word, so it leaves TransmitGate::receive_only_allowed false:
    // an unnamed device here is the system default output, and the gate refuses it.
    if (!modem_app::output_device_permitted("modem_ale_2g_tx_live", gate))
    {
        return modem_app::bench_refusal_exit_code;
    }

    modem_app::print_frame(frame);
    std::printf("audio: %zu samples, %.2f s at %u Hz, %.1f dBFS\n", audio.size(), static_cast<double>(audio.size()) / static_cast<double>(ale_audio_sample_rate_hz.hertz()),
                static_cast<unsigned>(ale_audio_sample_rate_hz.hertz()), static_cast<double>(request.level_dbfs));
    // ---- play ---------------------------------------------------------------------
    return modem_app::play_audio(audio, request.level_dbfs, requested_device, !gate.allow_real_device && !gate.armed);
}
