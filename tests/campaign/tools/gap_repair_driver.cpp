// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// gap_repair_driver - the core's capture-gap repair on a stored 48 kHz render, one search or one uncut decode per call (tests/campaign/run_gap_repair.py drives it).
//
//   search : removes --remove-frames frames at --remove-at (a PC capture stall: the frames never reach the receiver), then runs decode_serial_burst_gap_search with the host's size
//            estimates (--candidates, the first being the declared size) and prints the chosen fill, resolved flag, payload bit errors, the runner-up and the search wall time.
//   uncut  : decode_serial_burst on the render as given, with the same options: the ceiling a repair is measured against.
// --turbo 1 turns on SerialBurstDecodeOptions::turbo_payload with the terminal worker's engine settings (cir_smoothing 0.5, adaptive 8, noise aware), 0 is the reference walk.
//
// usage: gap_repair_driver --wav F --expect payload.bin --label L --turbo 0|1 (--only-search 1 --remove-at N --remove-frames R --declare-frames D --candidates a,b,c | --uncut-only 1)
// Output, one line:  label,search|uncut,ok,eom=<0|1>,<payload bytes>,<bit errors>,key=value ...      or      label,search|uncut,fail,eom=0,0,0,<message> wall_ms=<n>
// The renders are the lane's stored pathsim renders (48 kHz mono PCM16); the payload is the packed expected bytes. Built against the core under test (see CMakeLists.txt).
#include "modem/m110a/serial_burst_capture.hpp"
#include "modem/m110a/serial_burst_decode.hpp"
#include "modem/m110a/serial_gap_repair.hpp"

#include <algorithm>
#include <bit>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iterator>
#include <span>
#include <sstream>
#include <string>
#include <vector>

namespace ca = ::modem::m110a;

namespace
{

bool read_wav16(const std::string& path, std::vector<float>& out)
{
    std::ifstream file(path, std::ios::binary);
    if (!file) return false;
    std::vector<char> bytes((std::istreambuf_iterator<char>(file)), std::istreambuf_iterator<char>());
    if (bytes.size() < 44 || std::memcmp(bytes.data(), "RIFF", 4) != 0 || std::memcmp(bytes.data() + 8, "WAVE", 4) != 0) return false;
    std::size_t pos = 12;
    std::uint16_t channels = 0, bits = 0;
    std::uint32_t rate = 0;
    while (pos + 8 <= bytes.size())
    {
        std::uint32_t size = 0;
        std::memcpy(&size, bytes.data() + pos + 4, 4);
        if (std::memcmp(bytes.data() + pos, "fmt ", 4) == 0)
        {
            std::memcpy(&channels, bytes.data() + pos + 10, 2);
            std::memcpy(&rate, bytes.data() + pos + 12, 4);
            std::memcpy(&bits, bytes.data() + pos + 22, 2);
        }
        else if (std::memcmp(bytes.data() + pos, "data", 4) == 0)
        {
            if (channels != 1 || bits != 16 || rate != 48000) return false;
            const std::size_t available = std::min<std::size_t>(size, bytes.size() - pos - 8);
            out.resize(available / 2);
            for (std::size_t i = 0; i < out.size(); ++i)
            {
                std::int16_t value = 0;
                std::memcpy(&value, bytes.data() + pos + 8 + 2 * i, 2);
                out[i] = static_cast<float>(value) / 32768.0F;
            }
            return true;
        }
        pos += 8 + size + (size & 1U);
    }
    return false;
}

std::size_t bit_errors(const std::vector<std::uint8_t>& got, const std::vector<std::uint8_t>& want)
{
    const auto common = std::min(got.size(), want.size());
    std::size_t errors = 0;
    for (std::size_t i = 0; i < common; ++i) errors += static_cast<std::size_t>(std::popcount(static_cast<unsigned>(got[i] ^ want[i])));
    const auto difference = got.size() > want.size() ? got.size() - want.size() : want.size() - got.size();
    return errors + 8U * difference;   // a missing or extra byte counts as 8 bit errors
}

std::vector<std::size_t> parse_list(const std::string& text)
{
    std::vector<std::size_t> values;
    std::stringstream stream(text);
    std::string item;
    while (std::getline(stream, item, ',')) if (!item.empty()) values.push_back(static_cast<std::size_t>(std::strtoull(item.c_str(), nullptr, 10)));
    return values;
}

ca::SerialBurstDecodeOptions make_options(bool turbo)
{
    ca::SerialBurstDecodeOptions options{};
    options.acquisition_start_symbols = ca::SerialBurstAudioCapture::acquisition_scan_symbols();
    if (turbo)
    {
        options.turbo_payload = true;
        options.turbo.engine.cir_smoothing = 0.5F;
        options.turbo.engine.cir_smoothing_adaptive = 8.0F;
        options.turbo.engine.cir_smoothing_noise_aware = true;
    }
    return options;
}

double milliseconds_since(std::chrono::steady_clock::time_point start)
{
    return std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
}

} // namespace

int main(int argc, char** argv)
{
    std::string wav, expect_path, label = "case", candidate_text;
    bool turbo = false, only_search = false, uncut_only = false;
    std::size_t remove_at = 0, remove_frames = 0, declare_frames = 0;
    for (int i = 1; i + 1 < argc; i += 2)
    {
        const std::string key = argv[i];
        const std::string value = argv[i + 1];
        if (key == "--wav") wav = value;
        else if (key == "--expect") expect_path = value;
        else if (key == "--label") label = value;
        else if (key == "--turbo") turbo = value != "0";
        else if (key == "--only-search") only_search = value != "0";
        else if (key == "--uncut-only") uncut_only = value != "0";
        else if (key == "--remove-at") remove_at = std::strtoull(value.c_str(), nullptr, 10);
        else if (key == "--remove-frames") remove_frames = std::strtoull(value.c_str(), nullptr, 10);
        else if (key == "--declare-frames") declare_frames = std::strtoull(value.c_str(), nullptr, 10);
        else if (key == "--candidates") candidate_text = value;
        else { std::fprintf(stderr, "unknown option %s\n", key.c_str()); return 2; }
    }
    if (only_search == uncut_only) { std::fprintf(stderr, "choose exactly one of --only-search 1 and --uncut-only 1\n"); return 2; }
    std::vector<float> audio;
    if (wav.empty() || !read_wav16(wav, audio)) { std::fprintf(stderr, "cannot read %s\n", wav.c_str()); return 2; }
    std::vector<std::uint8_t> expected;
    {
        std::ifstream file(expect_path, std::ios::binary);
        expected.assign(std::istreambuf_iterator<char>(file), std::istreambuf_iterator<char>());
    }
    const auto options = make_options(turbo);

    if (uncut_only)
    {
        const auto start = std::chrono::steady_clock::now();
        const auto result = ca::decode_serial_burst(std::span<const float>{audio}, options);
        const double ms = milliseconds_since(start);
        if (result)
            std::printf("%s,uncut,ok,eom=%d,%zu,%zu,eom_err=%zu turbo=%d turbo_decoded=%d wall_ms=%.0f\n", label.c_str(), result.value().eom_found ? 1 : 0, result.value().payload.size(),
                        bit_errors(result.value().payload, expected), result.value().eom_bit_errors, turbo ? 1 : 0, result.value().turbo_decoded ? 1 : 0, ms);
        else
            std::printf("%s,uncut,fail,eom=0,0,0,%s wall_ms=%.0f\n", label.c_str(), result.error().message, ms);
        return 0;
    }

    if (remove_frames == 0 || remove_at + remove_frames > audio.size()) { std::fprintf(stderr, "the cut lies outside the render\n"); return 2; }
    std::vector<float> captured(audio.begin(), audio.begin() + static_cast<std::ptrdiff_t>(remove_at));
    captured.insert(captured.end(), audio.begin() + static_cast<std::ptrdiff_t>(remove_at + remove_frames), audio.end());
    auto candidates = parse_list(candidate_text);
    if (candidates.empty()) candidates = {declare_frames};
    const auto start = std::chrono::steady_clock::now();
    const auto result = ca::decode_serial_burst_gap_search(std::span<const float>{captured}, remove_at, std::span<const std::size_t>{candidates}, options);
    const double ms = milliseconds_since(start);
    if (!result)
    {
        std::printf("%s,search,fail,eom=0,0,0,%s wall_ms=%.0f\n", label.c_str(), result.error().message, ms);
        return 0;
    }
    const auto& r = result.value();
    std::printf("%s,search,ok,eom=%d,%zu,%zu,resolved=%d fill=%zu probe=%.4f eom_err=%zu candidate_decoded=%d runner_fill=%zu runner_probe=%.4f runner_eom_err=%zu runner_bytes=%zu seeds=%zu wall_ms=%.0f turbo=%d turbo_decoded=%d\n",
                label.c_str(), r.decode.eom_found ? 1 : 0, r.decode.payload.size(), bit_errors(r.decode.payload, expected), r.phase_resolved ? 1 : 0, r.inserted_samples,
                static_cast<double>(r.decode.mean_probe_error), r.decode.eom_bit_errors, r.candidate_decoded ? 1 : 0, r.runner_up_inserted_samples, static_cast<double>(r.runner_up_probe_error),
                r.runner_up_eom_bit_errors, r.runner_up_payload_octets, candidates.size(), ms, turbo ? 1 : 0, r.decode.turbo_decoded ? 1 : 0);
    return 0;
}
