// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

#pragma once

#include "modem/common/status.hpp"

#include <cstddef>
#include <cstdint>
#include <span>
#include <string_view>

namespace modem_app
{

using ::modem::common::Result;
using ::modem::common::Status;

enum class AudioStreamMode : std::uint8_t
{
    duplex,
    capture,
    playback
};

struct AudioConfig
{
    std::uint32_t sample_rate_hz{48000U};
    std::uint16_t channels{1U};
    std::uint16_t frames_per_block{480U};
    // Capture-buffer size in frames for the backing device, when it must differ
    // from frames_per_block (e.g. a virtual-audio cable that only delivers clean
    // buffers at a coarser granularity). 0 = use frames_per_block. The platform
    // layer re-chunks captured audio back to frames_per_block callbacks, so the
    // processing block size the caller sees is unchanged. Capture mode only.
    std::uint16_t capture_frames_per_buffer{0U};
    AudioStreamMode mode{AudioStreamMode::duplex};
    std::string_view input_device_name{};
    std::string_view output_device_name{};
    // Bench safety, playback and duplex: when set, open() uses only an output device whose driver name contains "CABLE"
    // (the VB-Audio virtual cable) and fails rather than fall back to the default output or a real sound card. The
    // 2G ALE bench tools set it unless the operator passes --allow-real-audio-device (see ale/bench_guard.hpp).
    bool virtual_cable_output_only{false};
};

struct AudioStreamStatistics
{
    std::uint32_t dropped_blocks{};
    std::uint32_t output_underruns{};
    std::uint32_t processed_blocks{};
    std::uint32_t dma_errors{};
    std::uint32_t stream_errors{};
    std::uint32_t maximum_backlog_blocks{};
    std::uint32_t maximum_block_cycles{};
    std::uint32_t maximum_service_latency_cycles{};
};

using AudioProcessCallback = void (*)(void* context, std::span<const float> captured_interleaved, std::span<float> playback_interleaved) noexcept;

enum class AudioDirection : std::uint8_t
{
    capture,
    playback
};

// Reports one enumerated device. The name is the driver's own string (WinMM:
// szPname, <= 31 characters and possibly truncated); the index is the native
// device index. The name is only valid for the duration of the call.
using AudioDeviceVisitor = void (*)(void* context, AudioDirection direction, std::uint32_t index, std::string_view name) noexcept;

// Enumerate the host audio devices for one direction, invoking the visitor once
// per device. Returns the device count. Backends without enumeration return
// StatusCode::unavailable. The visitor may be null to only count devices.
[[nodiscard]] Result<std::uint32_t> enumerate_audio_devices(AudioDirection direction, AudioDeviceVisitor visitor, void* context) noexcept;

class NativeAudioDevice
{
public:
    NativeAudioDevice() = default;
    ~NativeAudioDevice() noexcept;
    NativeAudioDevice(const NativeAudioDevice&) = delete;
    NativeAudioDevice& operator=(const NativeAudioDevice&) = delete;

    [[nodiscard]] Status open(const AudioConfig& config, AudioProcessCallback callback, void* context) noexcept;
    [[nodiscard]] Status start() noexcept;
    [[nodiscard]] Status stop() noexcept;
    [[nodiscard]] AudioStreamStatistics statistics() const noexcept;
    [[nodiscard]] Result<std::uint8_t> set_receive_level_percent(std::uint8_t percent) noexcept;
    [[nodiscard]] Result<std::uint8_t> set_transmit_level_percent(std::uint8_t percent) noexcept;
    [[nodiscard]] Result<std::uint8_t> receive_level_percent() const noexcept;
    [[nodiscard]] Result<std::uint8_t> transmit_level_percent() const noexcept;
    [[nodiscard]] Status close() noexcept;

    [[nodiscard]] bool is_open() const noexcept { return implementation_ != nullptr; }

private:
    struct Implementation;
    Implementation* implementation_{};
};

} // namespace modem_app
