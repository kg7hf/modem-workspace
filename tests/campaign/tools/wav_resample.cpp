// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

#include <algorithm>
#include <array>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <limits>
#include <string_view>
#include <vector>

namespace modem_app
{

constexpr double pi = 3.1415926535897932384626433832795;
constexpr std::size_t filter_radius = 96U;

struct WavData
{
    std::uint32_t sample_rate_hz{};
    std::vector<double> samples;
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
    std::vector<char> data;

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
            }
        }
        else if (!skip_bytes(input, chunk_size))
        {
            return false;
        }
    }

    if (channels != 1U || wav.sample_rate_hz == 0U || data.empty())
    {
        return false;
    }

    if (format == 1U && bits_per_sample == 16U && data.size() % 2U == 0U)
    {
        wav.samples.resize(data.size() / 2U);

        for (std::size_t index = 0U; index < wav.samples.size(); ++index)
        {
            std::int16_t sample{};
            std::memcpy(&sample, data.data() + index * 2U, sizeof(sample));
            wav.samples[index] = static_cast<double>(sample) / 32768.0;
        }

        return true;
    }

    if (format == 1U && bits_per_sample == 24U && data.size() % 3U == 0U)
    {
        wav.samples.resize(data.size() / 3U);

        for (std::size_t index = 0U; index < wav.samples.size(); ++index)
        {
            const auto offset = index * 3U;
            const auto byte0 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset]));
            const auto byte1 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset + 1U]));
            const auto byte2 = static_cast<std::uint32_t>(static_cast<unsigned char>(data[offset + 2U]));
            auto sample = static_cast<std::int32_t>(byte0 | (byte1 << 8U) | (byte2 << 16U));

            if ((sample & 0x00800000) != 0)
            {
                sample |= static_cast<std::int32_t>(0xFF000000U);
            }

            wav.samples[index] = static_cast<double>(sample) / 8388608.0;
        }

        return true;
    }

    if (format == 3U && bits_per_sample == 32U && data.size() % sizeof(float) == 0U)
    {
        wav.samples.resize(data.size() / sizeof(float));

        for (std::size_t index = 0U; index < wav.samples.size(); ++index)
        {
            float sample{};
            std::memcpy(&sample, data.data() + index * sizeof(float), sizeof(sample));
            wav.samples[index] = sample;
        }

        return true;
    }

    return false;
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

static bool write_pcm16_wav(const char* path, std::uint32_t sample_rate_hz, const std::vector<double>& samples) noexcept
{
    constexpr std::uint16_t format = 1U;
    constexpr std::uint16_t channels = 1U;
    constexpr std::uint16_t bits_per_sample = 16U;
    constexpr std::uint16_t block_alignment = 2U;
    const auto byte_rate = sample_rate_hz * block_alignment;

    if (samples.size() > (std::numeric_limits<std::uint32_t>::max() - 36U) / sizeof(std::int16_t))
    {
        return false;
    }

    std::vector<std::int16_t> pcm(samples.size());

    for (std::size_t index = 0U; index < samples.size(); ++index)
    {
        const auto scaled = std::clamp(samples[index] * 32767.0, -32768.0, 32767.0);
        pcm[index] = static_cast<std::int16_t>(std::lround(scaled));
    }

    const auto data_size = static_cast<std::uint32_t>(pcm.size() * sizeof(std::int16_t));
    const auto riff_size = 36U + data_size;
    constexpr std::uint32_t format_size = 16U;
    auto* file = std::fopen(path, "wb");

    if (file == nullptr)
    {
        return false;
    }

    const auto wrote_all = write_all(file, "RIFF", 4U) && write_value(file, riff_size) && write_all(file, "WAVEfmt ", 8U) && write_value(file, format_size) &&
                           write_value(file, format) && write_value(file, channels) && write_value(file, sample_rate_hz) && write_value(file, byte_rate) &&
                           write_value(file, block_alignment) && write_value(file, bits_per_sample) && write_all(file, "data", 4U) && write_value(file, data_size) &&
                           write_all(file, pcm.data(), pcm.size() * sizeof(std::int16_t));
    const auto close_result = std::fclose(file);
    return wrote_all && close_result == 0;
}

static double sinc(double value) noexcept
{
    return std::abs(value) < 1.0e-12 ? 1.0 : std::sin(pi * value) / (pi * value);
}

static std::vector<double> resample(const WavData& input, std::uint32_t output_rate_hz)
{
    const auto output_count = static_cast<std::size_t>(std::llround(static_cast<double>(input.samples.size()) * output_rate_hz / input.sample_rate_hz));
    const auto input_per_output = static_cast<double>(input.sample_rate_hz) / output_rate_hz;
    const auto cutoff = 0.45 * std::min(1.0, static_cast<double>(output_rate_hz) / input.sample_rate_hz);
    std::vector<double> output(output_count);

    for (std::size_t output_index = 0U; output_index < output.size(); ++output_index)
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
            weighted_sum += input.samples[static_cast<std::size_t>(source_index)] * weight;
            weight_sum += weight;
        }

        output[output_index] = std::abs(weight_sum) > 1.0e-12 ? weighted_sum / weight_sum : 0.0;
    }

    return output;
}

static bool parse_rate(std::string_view text, std::uint32_t& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{}&& result.ptr == text.data() + text.size()&& value >= 8000U && value <= 192000U;
}

static bool parse_gain(std::string_view text, double& value) noexcept
{
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    return result.ec == std::errc{}&& result.ptr == text.data() + text.size()&& value >= -120.0 && value <= 24.0;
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

    auto output = modem_app::resample(input, output_rate_hz);
    const auto gain = std::pow(10.0, gain_db / 20.0);

    for (auto& sample : output)
    {
        sample *= gain;
    }

    if (!modem_app::write_pcm16_wav(argv[2], output_rate_hz, output))
    {
        std::fprintf(stderr, "failed to write PCM16 WAV %s\n", argv[2]);
        return 1;
    }

    std::fprintf(stderr, "resampled %zu samples at %u Hz to %zu samples at %u Hz using a %zu-tap Blackman-windowed sinc filter, gain %.1f dB\n", input.samples.size(),
                 input.sample_rate_hz, output.size(), output_rate_hz, 2U * modem_app::filter_radius, gain_db);
    return 0;
}
