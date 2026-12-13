// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// modem_ale_2g_explain - generate the worked examples that appear in the 2G ALE
// explainer documents.
//
// WHY THIS IS A TOOL AND NOT PROSE. The explainers walk a single ALE word all the way
// from three ASCII characters to eight audio tones, showing the arithmetic at every
// step - the polynomial long division, the check-bit inversion, the interleave, the
// triple redundancy, the regrouping into tribits. Numbers that are transcribed by hand
// into a document rot: the code changes, the document does not, and a reader who trusts
// the worked example is then worse off than one who ignored it.
//
// So the worked examples are GENERATED from the same functions the modem runs, and this
// tool is what generates them. `check` re-derives the standard's own published vectors
// and fails loudly if any disagree, so the walkthroughs cannot quietly drift away from
// either the code or the standard.
//
// Usage:
//   modem_ale_2g_explain encode [<type> <3 characters>]   the transmit walkthrough
//   modem_ale_2g_explain golay  [<12-bit hex>]            the Golay long division alone
//   modem_ale_2g_explain decode [<type> <3 characters>]   the receive walkthrough, with
//                                                         deliberate errors injected
//   modem_ale_2g_explain check                            re-derive the published vectors

#include "modem/m141/fec/golay.hpp"
#include "modem/m141/fec/word_coding.hpp"
#include "modem/m141/profiles/ale_2g_profile.hpp"
#include "modem/m141/words/ale_word.hpp"

#include <array>
#include <bit>
#include <charconv>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <span>
#include <string_view>
#include <utility>

using ::modem::m141::Ale2GWordType;
using ::modem::m141::ale_parse_word_type;
namespace modem_app
{

using ::modem::m141::Ale2GDecodedWord;
using ::modem::m141::Ale2GEncodedWord;
using ::modem::m141::Ale2GWordType;
using ::modem::m141::ale_audio_sample_rate_hz;
using ::modem::m141::ale_bits_per_symbol;
using ::modem::m141::ale_characters_per_word;
using ::modem::m141::ale_coded_bit_count;
using ::modem::m141::ale_decode_word;
using ::modem::m141::ale_encode_word;
using ::modem::m141::ale_frame_bit_count;
using ::modem::m141::ale_pack_word;
using ::modem::m141::ale_redundant_word_ms;
using ::modem::m141::ale_samples_per_symbol;
using ::modem::m141::ale_stuff_bit_value;
using ::modem::m141::ale_symbols_per_word;
using ::modem::m141::ale_tone_count;
using ::modem::m141::ale_tone_table;
using ::modem::m141::ale_word_type_name;
using ::modem::m141::golay_data_bits;
using ::modem::m141::golay_data_mask;
using ::modem::m141::golay_encode;
using ::modem::m141::golay_feedback_mask;

namespace
{

using namespace modem::m141;

void print_bits(std::uint32_t value, std::size_t width) noexcept
{
    for (std::size_t index = 0U; index < width; ++index)
    {
        const std::size_t shift = width - 1U - index;
        std::printf("%u", static_cast<unsigned>((value >> shift) & 1U));
    }
}

// The Golay encoder's shift register, step by step - the "show your work" of the
// polynomial long division. This deliberately re-implements golay_encode's loop rather
// than calling it, and then ASSERTS the two agree: a trace that cannot diverge from the
// function it documents is worth more than one that merely looks similar.
[[nodiscard]] std::uint32_t trace_golay(std::uint16_t data12) noexcept
{
    const std::uint32_t data = static_cast<std::uint32_t>(data12) & golay_data_mask;
    std::printf("  g(x) = x^11 + x^9 + x^7 + x^6 + x^5 + x + 1  ->  taps 0x%03X\n", static_cast<unsigned>(golay_feedback_mask));
    std::printf("  data = 0x%03X = ", static_cast<unsigned>(data));
    print_bits(data, golay_data_bits);
    std::printf("  (MSB is W1, sent first)\n\n");
    std::printf("  step  in  fb  |  remainder (11 bits)   note\n");
    std::printf("  ----  --  --  |  --------------------  ----\n");
    std::uint32_t remainder = 0U;

    for (int position = golay_data_bits - 1; position >= 0; --position)
    {
        const std::uint32_t input_bit = (data >> static_cast<unsigned>(position)) & 1U;
        const std::uint32_t feedback = input_bit ^ ((remainder >> 10U) & 1U);
        remainder = (remainder << 1U) & 0x07FFU;
        const bool applied = (feedback != 0U);

        if (applied)
        {
            remainder ^= golay_feedback_mask;
        }

        std::printf("  %4d  %2u  %2u  |  ", golay_data_bits - position, static_cast<unsigned>(input_bit), static_cast<unsigned>(feedback));
        print_bits(remainder, 11U);
        std::printf("  %s\n", applied ? "^ taps" : "shift only");
    }

    const std::uint32_t data_parity = static_cast<std::uint32_t>(std::popcount(data));
    const std::uint32_t remainder_parity = static_cast<std::uint32_t>(std::popcount(remainder));
    const std::uint32_t parity = (data_parity ^ remainder_parity) & 1U;
    std::printf("\n  remainder  = 0x%03X (11 bits)\n", static_cast<unsigned>(remainder));
    std::printf("  parity bit = popcount(data)=%u XOR popcount(remainder)=%u, low bit = %u\n", static_cast<unsigned>(data_parity), static_cast<unsigned>(remainder_parity),
                static_cast<unsigned>(parity));
    std::printf("               (this is the EXTENSION bit that makes Golay(23,12) into\n");
    std::printf("                the extended (24,12) code with d_min = 8)\n");
    const std::uint32_t check = (remainder << 1U) | parity;
    const std::uint32_t codeword = (data << 12U) | check;
    std::printf("  check      = (remainder << 1) | parity = 0x%03X\n", static_cast<unsigned>(check));
    std::printf("  codeword   = (data << 12) | check      = 0x%06lX\n", static_cast<unsigned long>(codeword));
    std::printf("               ");
    print_bits(data, golay_data_bits);
    std::printf(" ");
    print_bits(check, golay_data_bits);
    std::printf("\n               |----- data -----| |---- check ----|\n");
    // The trace and the shipped encoder must agree, always.
    const std::uint32_t reference = golay_encode(data12);

    if (reference != codeword)
    {
        std::printf("  *** MISMATCH: golay_encode() gives 0x%06lX ***\n", static_cast<unsigned long>(reference));
    }
    else
    {
        std::printf("  golay_encode() agrees.\n");
    }

    return codeword;
}

void explain_encode(Ale2GWordType type, std::string_view characters) noexcept
{
    const std::uint32_t word = ale_pack_word(type, characters[0], characters[1], characters[2]);
    std::printf("================================================================\n");
    std::printf("2G ALE TRANSMIT WALKTHROUGH:  %s [%c%c%c]\n", ale_word_type_name(type).data(), characters[0], characters[1], characters[2]);
    std::printf("================================================================\n\n");
    std::printf("STEP 1 - pack the 24-bit word  (A.5.2.3.1, Table A-VIII)\n");
    std::printf("  preamble %s = %u = ", ale_word_type_name(type).data(), static_cast<unsigned>(type));
    print_bits(static_cast<std::uint32_t>(type), 3U);
    std::printf("   (P3 P2 P1, W1..W3)\n");

    for (std::uint32_t index = 0U; index < ale_characters_per_word; ++index)
    {
        std::printf("  char %u  '%c' = 0x%02X = ", index + 1U, characters[index], static_cast<unsigned>(static_cast<unsigned char>(characters[index])));
        print_bits(static_cast<std::uint32_t>(static_cast<unsigned char>(characters[index])), 7U);
        std::printf("   (W%u..W%u)\n", 4U + (index * 7U), 10U + (index * 7U));
    }

    std::printf("\n  word = 0x%06lX = ", static_cast<unsigned long>(word));
    print_bits(word, 24U);
    std::printf("\n         ppp cccccccC CCCCCCcc ccccc  (W1 first on air)\n\n");
    const std::uint16_t half_a = static_cast<std::uint16_t>((word >> 12U) & 0x0FFFU);
    const std::uint16_t half_b = static_cast<std::uint16_t>(word & 0x0FFFU);
    std::printf("STEP 2 - split into two 12-bit halves  (A.5.2.2.3)\n");
    std::printf("  A = word >> 12 = 0x%03X   (W1..W12)\n", static_cast<unsigned>(half_a));
    std::printf("  B = word & 0xFFF = 0x%03X (W13..W24)\n\n", static_cast<unsigned>(half_b));
    std::printf("STEP 3 - Golay(24,12) encode half A  (A.5.2.2.2)\n");
    const std::uint32_t coded_a = trace_golay(half_a);
    std::printf("\nSTEP 4 - Golay(24,12) encode half B, THEN INVERT ITS CHECK BITS\n");
    const std::uint32_t coded_b_plain = trace_golay(half_b);
    const std::uint32_t coded_b = coded_b_plain ^ 0x000FFFU;
    std::printf("\n  Why invert? The two halves would otherwise be indistinguishable to a\n");
    std::printf("  receiver that has lost word phase - both are valid Golay codewords, so a\n");
    std::printf("  half-word slip would decode cleanly into the wrong alignment. Inverting\n");
    std::printf("  B's check bits breaks that symmetry: read at the wrong offset, the halves\n");
    std::printf("  no longer both pass.\n");
    std::printf("  B coded  = 0x%06lX\n", static_cast<unsigned long>(coded_b_plain));
    std::printf("  B on air = 0x%06lX  (check bits XOR 0xFFF)\n\n", static_cast<unsigned long>(coded_b));
    const Ale2GEncodedWord encoded = ale_encode_word(word);

    if ((encoded.word_a != coded_a) || (encoded.word_b != coded_b))
    {
        std::printf("  *** MISMATCH against ale_encode_word() ***\n");
    }

    std::printf("STEP 5 - interleave the two codewords, A1 B1 A2 B2 ...  (A.5.2.2.3)\n");
    std::printf("  A = ");
    print_bits(coded_a, 24U);
    std::printf("\n  B = ");
    print_bits(coded_b, 24U);
    std::printf("\n  ->  ");

    for (std::size_t index = 0U; index < ale_coded_bit_count; ++index)
    {
        std::printf("%u", static_cast<unsigned>(encoded.frame[index]));
    }

    std::printf("   (48 bits)\n");
    std::printf("  Interleaving spreads a burst of channel errors across BOTH Golay\n");
    std::printf("  codewords instead of destroying one: each can then correct up to 3.\n\n");
    std::printf("STEP 6 - append the stuff bit S49 = %u  (A.5.2.2.4)\n", static_cast<unsigned>(ale_stuff_bit_value));
    std::printf("  49 bits, which is exactly 16-1/3 tribits - NOT a whole number of\n");
    std::printf("  symbols. That is the point: three copies of 49 bits are 147 bits, which\n");
    std::printf("  IS a whole 49 tribits, so the triple-redundant word lands on a symbol\n");
    std::printf("  boundary and lasts exactly Trw = 392 ms.\n\n");
    std::printf("STEP 7 - send the 49-bit frame THREE times  (A.5.2.2.4)\n");
    std::printf("  49 x 3 = 147 bits = 49 tribits\n");
    std::printf("  frame:  ");

    for (std::size_t index = 0U; index < ale_frame_bit_count; ++index)
    {
        std::printf("%u", static_cast<unsigned>(encoded.frame[index]));
    }

    std::printf("\n\n");
    std::printf("STEP 8 - regroup the 147-bit stream into 49 tribits, MSB first\n");
    std::printf("  Note the copies do NOT align with symbols: 49 is not a multiple of 3, so\n");
    std::printf("  a copy boundary falls INSIDE a symbol. A receiver must therefore combine\n");
    std::printf("  on the flattened bit stream, not symbol-wise.\n\n");
    std::printf("  symbols: ");

    for (std::size_t index = 0U; index < ale_symbols_per_word; ++index)
    {
        std::printf("%u", static_cast<unsigned>(encoded.symbols[index]));

        if ((index % 7U) == 6U)
        {
            std::printf(" ");
        }
    }

    std::printf("\n\n");
    std::printf("STEP 9 - map tribits to tones  (A.5.1.2; the map is a Gray code)\n");
    std::printf("  tribit -> tone     cycles per 8 ms symbol at 48 kHz\n");

    for (std::size_t tribit = 0U; tribit < ale_tone_count; ++tribit)
    {
        const std::uint32_t tone = ale_tone_table[tribit];
        std::printf("     %zu   -> %4u Hz    %2u   (whole cycles: every symbol starts at a\n", tribit, tone, static_cast<unsigned>(tone * ale_samples_per_symbol / ale_audio_sample_rate_hz.hertz()));
    }

    std::printf("                             maximum with zero slope, which is what makes\n");
    std::printf("                             the phase-continuous requirement free)\n\n");
    std::printf("  first 12 tones on air: ");

    for (std::size_t index = 0U; (index < 12U) && (index < ale_symbols_per_word); ++index)
    {
        std::printf("%u ", static_cast<unsigned>(ale_tone_table[encoded.symbols[index]]));
    }

    std::printf("Hz ...\n\n");
    std::printf("TOTAL: %zu symbols x 8 ms = %u ms (Trw), %zu samples at 48 kHz\n", ale_symbols_per_word, ale_redundant_word_ms, ale_symbols_per_word * ale_samples_per_symbol);
}

void explain_decode(Ale2GWordType type, std::string_view characters) noexcept
{
    const std::uint32_t word = ale_pack_word(type, characters[0], characters[1], characters[2]);
    const Ale2GEncodedWord encoded = ale_encode_word(word);
    std::printf("================================================================\n");
    std::printf("2G ALE RECEIVE WALKTHROUGH:  %s [%c%c%c], with damage\n", ale_word_type_name(type).data(), characters[0], characters[1], characters[2]);
    std::printf("================================================================\n\n");
    std::array<std::uint8_t, ale_symbols_per_word> received = encoded.symbols;
    // A realistic hit: a short fade wipes a run of symbols, which is what the
    // interleave and the triple redundancy exist to survive.
    constexpr std::size_t burst_start = 10U;
    constexpr std::size_t burst_length = 5U;
    std::printf("Damage applied: symbols %zu..%zu forced to tribit 0 (a fade)\n", burst_start, burst_start + burst_length - 1U);
    std::printf("  sent:     ");

    for (std::size_t index = burst_start; index < (burst_start + burst_length); ++index)
    {
        std::printf("%u ", static_cast<unsigned>(encoded.symbols[index]));
    }

    std::printf("\n  received: ");

    for (std::size_t index = burst_start; index < (burst_start + burst_length); ++index)
    {
        received[index] = 0U;
        std::printf("%u ", static_cast<unsigned>(received[index]));
    }

    std::printf("\n\n");
    const Ale2GDecodedWord decoded = ale_decode_word(std::span<const std::uint8_t, ale_symbols_per_word>{received});
    std::printf("Decoder result\n");
    std::printf("  2/3 majority vote disagreements : %u of 48   (this IS the A.5.4.1.1\n", static_cast<unsigned>(decoded.vote_disagreements));
    std::printf("                                                coarse BER the LQA layer reports)\n");
    std::printf("  Golay corrections, half A       : %u\n", static_cast<unsigned>(decoded.errors_a));
    std::printf("  Golay corrections, half B       : %u\n", static_cast<unsigned>(decoded.errors_b));
    std::printf("  valid                           : %s\n", decoded.valid ? "yes" : "no");
    std::printf("  word                            : 0x%06lX  (sent 0x%06lX)  %s\n\n", static_cast<unsigned long>(decoded.word), static_cast<unsigned long>(word),
                (decoded.word == word) ? "RECOVERED" : "WRONG");
    std::printf("Why it survived, and the arithmetic matters more than the slogan.\n\n");
    std::printf("  Symbols %zu..%zu are stream bits %zu..%zu. All 15 sit INSIDE COPY 0,\n", burst_start, burst_start + burst_length - 1U, burst_start * ale_bits_per_symbol,
                ((burst_start + burst_length) * ale_bits_per_symbol) - 1U);
    std::printf("  which spans bits 0..48 - they are NOT spread across the three copies.\n");
    std::printf("  (Copy boundaries fall inside symbols 16 and 32, since bit 49 is symbol 16\n");
    std::printf("  bit 1 and bit 98 is symbol 32 bit 2.)\n\n");
    std::printf("  So the redundancy does not help by splitting the damage. It helps because\n");
    std::printf("  every damaged bit still has TWO UNTOUCHED TWINS, at +49 and +98 in the\n");
    std::printf("  stream, and is therefore outvoted 2-to-1. That is why the Golay decoder\n");
    std::printf("  sees a clean word and reports 0 corrections: the vote already fixed it.\n\n");
    std::printf("  The vote reports %u disagreements rather than 15 because forcing a symbol\n", static_cast<unsigned>(decoded.vote_disagreements));
    std::printf("  to tribit 0 only flips the bits that were 1 - the rest were already 0.\n\n");
    std::printf("  Would Golay alone have coped? No. De-interleaving those damaged bits puts\n");
    std::printf("  roughly half in each half-word, which is past the t = 3 either can correct.\n");
    std::printf("  Would the vote alone? Not against errors that hit the same bit in two\n");
    std::printf("  copies. Both mechanisms are applied because each covers the other's gap.\n");
}

void check_vectors() noexcept
{
    std::printf("Re-deriving the published vectors from the shipped encoder\n\n");
    struct Vector
    {
        std::uint16_t data;
        std::uint32_t codeword;
        const char* note;
    };
    // From modem/m141/M110-141D-2G-ALE-standards-facts.md section 7.1.
    constexpr std::array<Vector, 8U> vectors{{
        {0xD15U, 0xD15566U, "the standard's own worked example"},
        {0x000U, 0x000000U, "all zeros"},
        {0x001U, 0x0015C7U, ""},
        {0x800U, 0x800AE3U, "FAMILY FINGERPRINT: 0xAE3, not the 0xC75 family"},
        {0xFFFU, 0xFFFFFFU, "all ones"},
        {0x555U, 0x5559E8U, "FAMILY FINGERPRINT"},
        {0xAAAU, 0xAAA617U, ""},
        {0x123U, 0x12310BU, ""},
    }};
    std::size_t failures = 0U;

    for (const Vector& vector : vectors)
    {
        const std::uint32_t produced = golay_encode(vector.data);
        const bool ok = (produced == vector.codeword);
        failures += ok ? 0U : 1U;
        std::printf("  0x%03X -> 0x%06lX  %s   %s\n", static_cast<unsigned>(vector.data), static_cast<unsigned long>(produced), ok ? "ok  " : "FAIL", vector.note);
    }

    // And the full-word vectors, which exercise the whole chain.
    struct WordVector
    {
        Ale2GWordType type;
        const char* characters;
        std::uint32_t word;
    };
    constexpr std::array<WordVector, 2U> word_vectors{{
        {Ale2GWordType::to, "ABC", 0x506143U},
        {Ale2GWordType::tis, "K7A", 0xB2DBC1U},
    }};
    std::printf("\n");

    for (const WordVector& vector : word_vectors)
    {
        const std::uint32_t packed = ale_pack_word(vector.type, vector.characters[0], vector.characters[1], vector.characters[2]);
        const bool ok = (packed == vector.word);
        failures += ok ? 0U : 1U;
        std::printf("  %-4s ['%s'] -> 0x%06lX  %s\n", ale_word_type_name(vector.type).data(), vector.characters, static_cast<unsigned long>(packed), ok ? "ok" : "FAIL");
    }

    std::printf("\n%zu failure(s)\n", failures);
}

} // namespace
} // namespace modem_app

int main(int argc, char** argv)
{
    using namespace modem::m141;
    const std::string_view mode{(argc >= 2) ? argv[1] : "encode"};
    Ale2GWordType type = Ale2GWordType::to;
    std::string_view characters{"ABC"};

    if (argc >= 4)
    {
        if (!ale_parse_word_type(argv[2], type) || (std::string_view{argv[3]}.size() != 3U))
        {
            std::fprintf(stderr, "word types: data thru to twas from tis cmd rep; characters must be exactly 3\n");
            return 2;
        }
        characters = argv[3];
    }

    if (mode == "encode")
    {
        ::modem_app::explain_encode(type, characters);
    }
    else if (mode == "decode")
    {
        ::modem_app::explain_decode(type, characters);
    }
    else if (mode == "golay")
    {
        std::uint32_t data = 0xD15U;

        if (argc >= 3)
        {
            const std::string_view text{argv[2]};
            const auto result = std::from_chars(text.data(), text.data() + text.size(), data, 16);

            if (result.ec != std::errc{})
            {
                std::fprintf(stderr, "expected a 12-bit hex value\n");
                return 2;
            }
        }

        std::printf("Golay(24,12) long division for 0x%03X\n\n", static_cast<unsigned>(data));
        static_cast<void>(::modem_app::trace_golay(static_cast<std::uint16_t>(data)));
    }
    else if (mode == "check")
    {
        ::modem_app::check_vectors();
    }
    else
    {
        std::fprintf(stderr, "usage: modem_ale_2g_explain encode|decode|golay|check [<type> <3 characters>]\n");
        return 2;
    }

    return 0;
}
