// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// modem_ale_2g_rx - decode 2G ALE from a raw mono PCM16 file.
//
// Purpose: run the receiver against audio this project did NOT generate - notably the
// 8 kHz off-air recording in the owner's 2GALE reference tree - which is the
// independent, reverse-direction counterpart to the transmit interop result recorded in
// docs/status/m141-implementation-status.md.
//
// Input is raw little-endian mono int16 at a stated sample rate. Raw rather than WAV
// on purpose: it keeps this tool clear of the shared PCM/WAV consolidation still open
// with the M110D team, and the reference recording is raw
// anyway.
//
// The platform runs at 48 kHz, so a lower-rate file is upsampled by an integer factor
// before decoding. Nothing is discarded: upsampling only adds samples. Linear
// interpolation is sufficient here because its error energy lands in images around
// multiples of the input rate (>= 5.5 kHz for an 8 kHz file), far outside the
// 750-2500 Hz ALE tone band that the Goertzel bank actually projects onto.

#include "modem/m141/profiles/ale_2g_profile.hpp"
#include "modem/m141/rx/frame_assembler.hpp"
#include "modem/m141/rx/receive_stream.hpp"
#include "modem/m141/rx/receiver.hpp"
#include "modem/m141/words/ale_word.hpp"

#include <array>
#include <charconv>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <span>
#include <string_view>
#include <utility>
#include <vector>

using ::modem::m141::Ale2GEngine;
using ::modem::m141::Ale2GFrameAssembler;
using ::modem::m141::Ale2GReceivedWord;
using ::modem::m141::Ale2GReceiveOptions;
using ::modem::m141::Ale2GReceiveReport;
using ::modem::m141::Ale2GReceiveStream;
using ::modem::m141::ale_audio_sample_rate_hz;
using ::modem::m141::ale_default_maximum_errors;
using ::modem::m141::ale_receive;
using ::modem::m141::ale_word_character;
using ::modem::m141::ale_word_type;
using ::modem::m141::ale_word_type_name;
namespace modem_app
{

// Render one reassembled frame the way an operator reads it: the call on one line,
// then anything that qualifies it. An address that is not `complete()` is shown with a
// trailing '?' because a chain with a hole in it is a partial identity, and this layer
// must never let one pass as a whole one.
static void print_element(const char* label, const ::modem::m141::Ale2GFrameElement& element) noexcept
{
    // A data field need not be text: A.5.2.3.1 allows a 21-bit unformatted field, and
    // CMD orderwire uses it - the ION2G vector carries a CMD of 'a' plus two DELs.
    // Printing those raw makes a three-character field look like a one-character one,
    // so non-printables are shown as '.'. The library keeps the bytes; only the
    // DISPLAY is sanitized, which is the right side of that split.
    std::printf("    %-6s %-4s [", label, ::modem::m141::ale_word_type_name(element.type).data());

    for (const char character : element.view())
    {
        const auto value = static_cast<unsigned char>(character);
        std::printf("%c", ((value >= 0x20U) && (value < 0x7FU)) ? character : '.');
    }

    std::printf("]%s", element.complete() ? "" : "?");

    if (element.repeats > 1U)
    {
        std::printf(" x%u", static_cast<unsigned>(element.repeats));
    }

    if (element.chain_broken)
    {
        std::printf("  <-- address chain incomplete, a continuation word was lost");
    }

    if (element.truncated)
    {
        std::printf("  <-- truncated");
    }

    std::printf("\n");
}

static void print_frame(const ::modem::m141::Ale2GReceivedFrame& frame) noexcept
{
    const ::modem::m141::Ale2GFrameElement* destination = frame.destination();
    const ::modem::m141::Ale2GFrameElement* origin = frame.origin();
    std::printf("  %s  %zu words, %zu ms\n", frame.is_sounding() ? "SOUNDING" : (frame.has_message ? "CALL + MESSAGE" : "CALL"), frame.words, frame.duration_ms());

    if (destination != nullptr)
    {
        print_element("to", *destination);
    }

    if (origin != nullptr)
    {
        print_element("from", *origin);
    }

    for (const ::modem::m141::Ale2GFrameElement& element : frame.view())
    {
        if ((&element != destination) && (&element != origin))
        {
            print_element("", element);
        }
    }

    if (frame.concluded)
    {
        std::printf("    %s\n", frame.invites_response ? "invites a response (TIS)" : "rejects responses (TWAS)");
    }

    if (frame.acquired_mid_chain)
    {
        std::printf("    acquired mid-chain: leading address characters were not heard\n");
    }

    if (frame.overflow_elements > 0U)
    {
        std::printf("    %u further element(s) not shown\n", static_cast<unsigned>(frame.overflow_elements));
    }
}

static bool parse_size(std::string_view text, std::size_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return (result.ec == std::errc{}) && (result.ptr == (text.data() + text.size()));
}

// Read raw little-endian mono int16 into normalized floats.
static bool read_raw_pcm16(const char* path, std::vector<float>& samples) noexcept
{
    std::ifstream file{path, std::ios::binary};

    if (!file)
    {
        return false;
    }

    file.seekg(0, std::ios::end);
    const std::streamoff bytes = file.tellg();
    file.seekg(0, std::ios::beg);

    if (bytes <= 0)
    {
        return false;
    }

    const std::size_t count = static_cast<std::size_t>(bytes) / sizeof(std::int16_t);
    std::vector<std::int16_t> raw(count, 0);
    file.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(count * sizeof(std::int16_t)));

    if (!file)
    {
        return false;
    }

    samples.resize(count);

    for (std::size_t index = 0U; index < count; ++index)
    {
        samples[index] = static_cast<float>(raw[index]) / 32768.0F;
    }

    return true;
}

// Word sink for the streaming path: appends to the caller's vector so the display and
// frame-reassembly code below is identical for both receive paths.
struct StreamCollector final : ::modem::m141::Ale2GWordSink
{
    std::vector<::modem::m141::Ale2GReceivedWord>* words{};
    std::size_t written{};

    void on_word(const ::modem::m141::Ale2GReceivedWord& word) noexcept override
    {
        if (written < words->size())
        {
            (*words)[written] = word;
            ++written;
        }
    }
};

// Integer-factor upsample by linear interpolation.
static std::vector<float> upsample(std::span<const float> input, std::size_t factor) noexcept
{
    if (factor <= 1U)
    {
        return std::vector<float>{input.begin(), input.end()};
    }

    std::vector<float> output(input.size() * factor, 0.0F);

    for (std::size_t index = 0U; index < output.size(); ++index)
    {
        const std::size_t base = index / factor;
        const std::size_t phase = index % factor;
        const float current = input[base];
        const float next = ((base + 1U) < input.size()) ? input[base + 1U] : current;
        const float fraction = static_cast<float>(phase) / static_cast<float>(factor);
        output[index] = current + ((next - current) * fraction);
    }

    return output;
}

} // namespace modem_app

int main(int argc, char** argv)
{
    using namespace modem::m141;

    if (argc < 2)
    {
        std::fprintf(stderr, "usage: modem_ale_2g_rx <file.raw> [input-sample-rate] [max-errors] [engine] [--stream]\n"
                             "  --stream decodes through Ale2GReceiveStream (the live path) instead of ale_receive\n"
                             "  raw little-endian mono int16; rate defaults to 8000, max-errors to 3\n"
                             "example:\n"
                             "  modem_ale_2g_rx \"recordings/input-8000-mono-le.raw\" 8000 3\n");
        return 2;
    }

    std::size_t input_rate = 8000U;

    if ((argc >= 3) && !modem_app::parse_size(argv[2], input_rate))
    {
        std::fprintf(stderr, "bad sample rate\n");
        return 2;
    }

    std::size_t maximum_errors = ale_default_maximum_errors;

    if ((argc >= 4) && !modem_app::parse_size(argv[3], maximum_errors))
    {
        std::fprintf(stderr, "bad max-errors\n");
        return 2;
    }

    const std::size_t audio_rate = ale_audio_sample_rate_hz.hertz();

    if ((input_rate == 0U) || ((audio_rate % input_rate) != 0U))
    {
        std::fprintf(stderr, "input rate must divide %u exactly\n", static_cast<unsigned>(audio_rate));
        return 2;
    }

    std::vector<float> input{};

    if (!modem_app::read_raw_pcm16(argv[1], input))
    {
        std::fprintf(stderr, "failed to read %s\n", argv[1]);
        return 1;
    }

    const std::size_t factor = audio_rate / input_rate;
    const std::vector<float> audio = modem_app::upsample(input, factor);
    std::printf("input : %s\n", argv[1]);
    std::printf("samples: %zu at %zu Hz -> %zu at %u Hz (x%zu), %.2f s\n", input.size(), input_rate, audio.size(), static_cast<unsigned>(audio_rate), factor,
                static_cast<double>(audio.size()) / static_cast<double>(audio_rate));
    // Optional 4th argument selects the decoder engine (default: the receiver's own).
    Ale2GEngine engine = Ale2GEngine::soft;

    if (argc >= 5)
    {
        const std::string_view requested{argv[4]};

        if (requested == "hard")
        {
            engine = Ale2GEngine::hard;
        }
        else if ((requested == "xw") || (requested == "soft_cross_word"))
        {
            engine = Ale2GEngine::soft_cross_word;
        }
        else if (requested != "soft")
        {
            std::fprintf(stderr, "engine must be 'hard', 'soft' or 'xw'\n");
            return 2;
        }
    }

    bool streaming = false;

    for (int index = 1; index < argc; ++index)
    {
        if (std::string_view{argv[index]} == "--stream")
        {
            streaming = true;
        }
    }

    const Ale2GReceiveOptions options{.maximum_errors = static_cast<std::uint8_t>(maximum_errors), .engine = engine};
    std::vector<Ale2GReceivedWord> words(4096U);
    std::size_t words_written = 0U;
    std::size_t words_detected = 0U;

    if (streaming)
    {
        // The live path. Audio is handed over in 480-sample blocks - 10 ms, a typical
        // codec callback - rather than all at once, so this exercises the same chunked
        // arrival a radio produces.
        modem_app::StreamCollector collector{};
        collector.words = &words;
        Ale2GReceiveStream stream{};

        if (!stream.open(options, &collector).is_ok())
        {
            std::fprintf(stderr, "stream open failed\n");
            return 1;
        }

        constexpr std::size_t block = 480U;

        for (std::size_t position = 0U; position < audio.size(); position += block)
        {
            const std::size_t take = ((audio.size() - position) < block) ? (audio.size() - position) : block;
            stream.process_audio(std::span<const float>{audio.data() + position, take});
        }

        words_written = collector.written;
        words_detected = stream.statistics().words_emitted;
        std::printf("engine : streaming (Ale2GReceiveStream)\n");
        std::printf("timing : offset=%zu dominance=%.4f, %zu acquisition(s)\n", stream.statistics().timing_offset, static_cast<double>(stream.statistics().timing_dominance),
                    stream.statistics().acquisitions);
        std::printf("symbols: %zu demodulated\n", stream.statistics().symbols_demodulated);
        std::printf("words  : %zu detected (%zu captured)\n\n", words_detected, words_written);
    }
    else
    {
        const modem::common::Result<Ale2GReceiveReport> report = ale_receive(audio, words, options);

        if (!report.has_value())
        {
            std::fprintf(stderr, "receive failed: %s\n", report.error().message);
            return 1;
        }

        const Ale2GReceiveReport& summary = report.value();
        words_written = summary.words_written;
        words_detected = summary.words_detected;
        std::printf("timing : offset=%zu dominance=%.4f\n", summary.timing_offset, static_cast<double>(summary.timing_dominance));
        std::printf("symbols: %zu demodulated\n", summary.symbols_demodulated);
        std::printf("words  : %zu detected (%zu captured)\n\n", words_detected, words_written);
    }

    for (std::size_t index = 0U; index < words_written; ++index)
    {
        const Ale2GReceivedWord& word = words[index];
        std::printf("  sym %6zu  %-4s [%c%c%c]  golay=%u/%u  votes=%u/48  residual=%u/49  word=0x%06lX\n", word.symbol_index, ale_word_type_name(ale_word_type(word.word)).data(),
                    ale_word_character(word.word, 0U), ale_word_character(word.word, 1U), ale_word_character(word.word, 2U), static_cast<unsigned>(word.errors_a), static_cast<unsigned>(word.errors_b),
                    static_cast<unsigned>(word.vote_disagreements), static_cast<unsigned>(word.symbol_mismatches), static_cast<unsigned long>(word.word));
    }

    // ---- reassembled frames --------------------------------------------------
    // What a station actually acts on. The word list above is the evidence; this is
    // the conclusion drawn from it - who called whom, and whether an answer is
    // invited (A.5.2.5, A.5.2.3.3).
    Ale2GFrameAssembler assembler{};
    std::printf("\nframes :\n");
    std::size_t frames = 0U;

    for (std::size_t index = 0U; index <= words_written; ++index)
    {
        const bool finished = (index == words_written) ? assembler.flush() : assembler.add(words[index]);

        if (finished)
        {
            modem_app::print_frame(assembler.completed());
            ++frames;
        }
    }

    if (frames == 0U)
    {
        std::printf("  (none)\n");
    }

    return (words_detected > 0U) ? 0 : 3;
}
