// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

#include "audio/audio.hpp"

#include "modem/common/status.hpp"

namespace modem_app
{

using ::modem::common::Result;
using ::modem::common::Status;
using ::modem::common::StatusCode;

struct NativeAudioDevice::Implementation
{
};

Result<std::uint32_t> enumerate_audio_devices(AudioDirection, AudioDeviceVisitor, void*) noexcept
{
    return Status{StatusCode::unavailable, "native audio backend was not available at configure time"};
}

NativeAudioDevice::~NativeAudioDevice() noexcept = default;

Status NativeAudioDevice::open(const AudioConfig&, AudioProcessCallback, void*) noexcept
{
    return {StatusCode::unavailable, "native audio backend was not available at configure time"};
}

Status NativeAudioDevice::start() noexcept
{
    return {StatusCode::unavailable, "native audio backend unavailable"};
}

Status NativeAudioDevice::stop() noexcept
{
    return Status::success();
}

AudioStreamStatistics NativeAudioDevice::statistics() const noexcept
{
    return {};
}

Result<std::uint8_t> NativeAudioDevice::set_receive_level_percent(std::uint8_t) noexcept
{
    return Status{StatusCode::unavailable, "native audio level control unavailable"};
}

Result<std::uint8_t> NativeAudioDevice::set_transmit_level_percent(std::uint8_t) noexcept
{
    return Status{StatusCode::unavailable, "native audio level control unavailable"};
}

Result<std::uint8_t> NativeAudioDevice::receive_level_percent() const noexcept
{
    return Status{StatusCode::unavailable, "native audio level control unavailable"};
}

Result<std::uint8_t> NativeAudioDevice::transmit_level_percent() const noexcept
{
    return Status{StatusCode::unavailable, "native audio level control unavailable"};
}

Status NativeAudioDevice::close() noexcept
{
    return Status::success();
}

} // namespace modem_app
