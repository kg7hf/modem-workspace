// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// m110_wav_resample (compliance build) - a byte-identical, lower-memory, multi-threaded rebuild of
// hold/M110-modem-revD/tools/modem/wav_resample.cpp (the reference 8k<->48k resampler of every
// historical pathsim campaign). Proof tooling only; never committed.
//
// Identity argument (verified by compliance/verify/verify_resampler.py against the reference exe):
//   * every output sample is computed by the SAME expression sequence as the reference resample():
//     same source_position = output_index * input_per_output, same tap loop order, same window /
//     sinc / weight formulas in double, same weighted_sum / weight_sum accumulation order, same
//     final division, then the same gain multiply and the same clamp/lround PCM16 quantization;
//   * input samples are stored as float instead of double: PCM16 (int16/32768) and PCM24
//     (int24/8388608) values have <= 24 significant bits and are EXACT in float, and IEEE float32
//     input is float to begin with, so the double promoted in the MAC is bit-identical;
//   * outputs are independent of each other, so computing disjoint index ranges on several threads
//     and writing them in order changes nothing.
// What changes: memory (float input, output streamed in chunks, no whole-output double vector:
// a 1-hour 8k->48k upsample drops from ~2 GB to ~0.2 GB) and wall time (M110_RESAMPLE_THREADS,
// default 4).
#include <algorithm>
#include <array>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <limits>
#include <string_view>
#include <thread>
#include <vector>

namespace modem_app
{

constexpr double pi = 3.1415926535897932384626433832795;
constexpr std::size_t filter_radius = 96U;

struct WavData
{
    std::uint32_t sample_rate_hz{};
    std::vector<float> samples;
};

static bool read_exact(std::ifstream& input, void* destination, std::size_t bytes)
{
    input.read(static_cast<char*>(destination), static_cast<std::streamsize>(bytes));
    return input.good();
}

static bool skip_bytes(std::ifstream& input, std::uint32_t bytes)
{
    input.seekg(static_cast<std::streamoff>(bytes + (bytes & 1U)), std::ios::cur);
    return input.good();
}

// Decode `count` samples of `data` (format/bits already validated) into out.
static void decode_block(const char* data, std::size_t count, std::uint16_t format, std::uint16_t bits, float* out)
{
    if (format == 1U && bits == 16U)
    {
        for (std::size_t i = 0U; i < count; ++i)
        {
            std::int16_t sample{};
            std::memcpy(&sample, data + i * 2U, sizeof(sample));
            out[i] = static_cast<float>(static_cast<double>(sample) / 32768.0);
        }
    }
    else if (format == 1U && bits == 24U)
    {
        for (std::size_t i = 0U; i < count; ++i)
        {
            const auto offset = i * 3U;
            const auto byte0 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset]));
            const auto byte1 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset + 1U]));
            const auto byte2 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset + 2U]));
            auto sample = static_cast<std::int32_t>(byte0 | (byte1 << 8U) | (byte2 << 16U));

            if ((sample & 0x00800000) != 0)
            {
                sample |= static_cast<std::int32_t>(0xFF000000U);
            }

            out[i] = static_cast<float>(static_cast<double>(sample) / 8388608.0);
        }
    }
    else
    {
        std::memcpy(out, data, count * sizeof(float));
    }
}

static bool read_mono_wav(std::string_view path, WavData& wav)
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
    bool have_data = false;

    while (input && (format == 0U || !have_data))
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
            // Same acceptance rules as the reference (format/bits/size divisibility).
            const bool pcm16 = format == 1U && bits_per_sample == 16U && chunk_size % 2U == 0U;
            const bool pcm24 = format == 1U && bits_per_sample == 24U && chunk_size % 3U == 0U;
            const bool f32 = format == 3U && bits_per_sample == 32U && chunk_size % sizeof(float) == 0U;

            if (format == 0U || chunk_size == 0U || !(pcm16 || pcm24 || f32))
            {
                return false;
            }

            const std::size_t width = bits_per_sample / 8U;
            const std::size_t total = chunk_size / width;
            wav.samples.resize(total);
            constexpr std::size_t block = 1U << 20;
            std::vector<char> buffer(block * width);

            for (std::size_t first = 0U; first < total; first += block)
            {
                const auto count = std::min(block, total - first);

                if (!read_exact(input, buffer.data(), count * width))
                {
                    return false;
                }

                decode_block(buffer.data(), count, format, bits_per_sample, wav.samples.data() + first);
            }

            if ((chunk_size & 1U) != 0U)
            {
                input.seekg(1, std::ios::cur);
            }

            have_data = true;
        }
        else if (!skip_bytes(input, chunk_size))
        {
            return false;
        }
    }

    return channels == 1U && wav.sample_rate_hz != 0U && have_data && !wav.samples.empty();
}

static bool write_all(std::FILE* file, const void* data, std::size_t bytes) noexcept
{
    return std::fwrite(data, 1U, bytes, file) == bytes;
}

template <typename Value>
static bool write_value(std::FILE* file, const Value& value) noexcept
{
    return write_all(file, &value, sizeof(value));
}

static double sinc(double value) noexcept
{
    return std::abs(value) < 1.0e-12 ? 1.0 : std::sin(pi * value) / (pi * value);
}

// The reference resample() body for one output index, verbatim.
static double resample_one(const WavData& input, std::size_t output_index, double input_per_output, double cutoff) noexcept
{
    const auto source_position = static_cast<double>(output_index) * input_per_output;
    const auto center = static_cast<std::int64_t>(std::floor(source_position));
    double weighted_sum{};
    double weight_sum{};

    for (std::int64_t tap = -static_cast<std::int64_t>(filter_radius) + 1; tap <= static_cast<std::int64_t>(filter_radius); ++tap)
    {
        const auto source_index = center + tap;

        if (source_index < 0 || source_index >= static_cast<std::int64_t>(input.samples.size()))
        {
            continue;
        }

        const auto distance = source_position - static_cast<double>(source_index);
        const auto normalized_distance = distance / static_cast<double>(filter_radius);

        if (std::abs(normalized_distance) >= 1.0)
        {
            continue;
        }

        const auto window = 0.42 + 0.5 * std::cos(pi * normalized_distance) + 0.08 * std::cos(2.0 * pi * normalized_distance);
        const auto weight = 2.0 * cutoff * sinc(2.0 * cutoff * distance) * window;
        weighted_sum += static_cast<double>(input.samples[static_cast<std::size_t>(source_index)]) * weight;
        weight_sum += weight;
    }

    return std::abs(weight_sum) > 1.0e-12 ? weighted_sum / weight_sum : 0.0;
}

static bool parse_rate(std::string_view text, std::uint32_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{} && result.ptr == text.data() + text.size() && value >= 8000U && value <= 192000U;
}

static bool parse_gain(std::string_view text, double& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{} && result.ptr == text.data() + text.size() && value >= -120.0 && value <= 24.0;
}

} // namespace modem_app

int main(int argc, char** argv)
{
    std::uint32_t output_rate_hz{};
    double gain_db{};

    if ((argc != 4 && argc != 5) || !modem_app::parse_rate(argv[3], output_rate_hz) || (argc == 5 && !modem_app::parse_gain(argv[4], gain_db)))
    {
        std::fprintf(stderr, "usage: m110_wav_resample <input.wav> <output.wav> <output-rate-hz> [gain-db]\n");
        return 2;
    }

    modem_app::WavData input;

    if (!modem_app::read_mono_wav(argv[1], input))
    {
        std::fprintf(stderr, "failed to read mono PCM16/PCM24/IEEE-float32 WAV %s\n", argv[1]);
        return 1;
    }

    const auto output_count = static_cast<std::size_t>(std::llround(static_cast<double>(input.samples.size()) * output_rate_hz / input.sample_rate_hz));
    const auto input_per_output = static_cast<double>(input.sample_rate_hz) / output_rate_hz;
    const auto cutoff = 0.45 * std::min(1.0, static_cast<double>(output_rate_hz) / input.sample_rate_hz);
    const auto gain = std::pow(10.0, gain_db / 20.0);

    if (output_count > (std::numeric_limits<std::uint32_t>::max() - 36U) / sizeof(std::int16_t))
    {
        std::fprintf(stderr, "failed to write PCM16 WAV %s\n", argv[2]);
        return 1;
    }

    unsigned threads = 4U;

    if (const char* env = std::getenv("M110_RESAMPLE_THREADS"); env != nullptr)
    {
        threads = static_cast<unsigned>(std::max(1, std::atoi(env)));
    }

    auto* file = std::fopen(argv[2], "wb");

    if (file == nullptr)
    {
        std::fprintf(stderr, "failed to write PCM16 WAV %s\n", argv[2]);
        return 1;
    }

    constexpr std::uint16_t format = 1U;
    constexpr std::uint16_t channels = 1U;
    constexpr std::uint16_t bits_per_sample = 16U;
    constexpr std::uint16_t block_alignment = 2U;
    const auto byte_rate = output_rate_hz * block_alignment;
    const auto data_size = static_cast<std::uint32_t>(output_count * sizeof(std::int16_t));
    const auto riff_size = 36U + data_size;
    constexpr std::uint32_t format_size = 16U;
    bool ok = modem_app::write_all(file, "RIFF", 4U) && modem_app::write_value(file, riff_size) && modem_app::write_all(file, "WAVEfmt ", 8U) &&
              modem_app::write_value(file, format_size) && modem_app::write_value(file, format) && modem_app::write_value(file, channels) &&
              modem_app::write_value(file, output_rate_hz) && modem_app::write_value(file, byte_rate) && modem_app::write_value(file, block_alignment) &&
              modem_app::write_value(file, bits_per_sample) && modem_app::write_all(file, "data", 4U) && modem_app::write_value(file, data_size);

    constexpr std::size_t chunk = 1U << 20;
    std::vector<std::int16_t> pcm(chunk);

    for (std::size_t first = 0U; ok && first < output_count; first += chunk)
    {
        const auto count = std::min(chunk, output_count - first);
        const auto per = (count + threads - 1U) / threads;
        std::vector<std::thread> pool;

        for (unsigned t = 0U; t < threads; ++t)
        {
            const auto lo = std::min(count, static_cast<std::size_t>(t) * per);
            const auto hi = std::min(count, lo + per);

            if (lo >= hi)
            {
                break;
            }

            pool.emplace_back([&, lo, hi]() {
                for (std::size_t i = lo; i < hi; ++i)
                {
                    // Reference: output[i] = resample(i); output[i] *= gain; then clamp(x*32767)/lround.
                    auto sample = modem_app::resample_one(input, first + i, input_per_output, cutoff);
                    sample *= gain;
                    const auto scaled = std::clamp(sample * 32767.0, -32768.0, 32767.0);
                    pcm[i] = static_cast<std::int16_t>(std::lround(scaled));
                }
            });
        }

        for (auto& worker : pool)
        {
            worker.join();
        }

        ok = modem_app::write_all(file, pcm.data(), count * sizeof(std::int16_t));
    }

    ok = std::fclose(file) == 0 && ok;

    if (!ok)
    {
        std::fprintf(stderr, "failed to write PCM16 WAV %s\n", argv[2]);
        return 1;
    }

    std::fprintf(stderr, "resampled %zu samples at %u Hz to %zu samples at %u Hz using a %zu-tap Blackman-windowed sinc filter, gain %.1f dB\n", input.samples.size(),
                 input.sample_rate_hz, output_count, output_rate_hz, 2U * modem_app::filter_radius, gain_db);
    return 0;
}
