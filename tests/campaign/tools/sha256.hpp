// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// sha256 - the host's SHA-256 (FIPS 180-4): incremental for the capture monitor's
// sidecars, one-shot for the system tests' stored cards.
// =============================================================================
// The monitor digests each burst's decoded octets as they arrive, so a sidecar pins
// its .bin file without reading it back. A system test pins each card (a stored
// render or payload, kept outside the repository) by its digest and refuses to run
// on a file that does not match. Self-contained: the host links no crypto library.
// =============================================================================
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <optional>
#include <span>
#include <string>

namespace campaign_tools
{

class Sha256
{
public:
    static constexpr std::size_t block_bytes = 64U;
    static constexpr std::size_t digest_bytes = 32U;

    Sha256() noexcept { reset(); }

    void reset() noexcept;
    void update(std::span<const std::byte> bytes) noexcept;
    void update(std::span<const std::uint8_t> bytes) noexcept;

    // The lower-case hexadecimal digest of everything fed since the last reset; the
    // object is reset afterwards.
    [[nodiscard]] std::string finish_hex();

    [[nodiscard]] std::uint64_t bytes_digested() const noexcept { return mLength; }

private:
    void compress(std::span<const std::uint8_t, block_bytes> block) noexcept;

    std::array<std::uint32_t, 8> mState{};
    std::array<std::uint8_t, block_bytes> mBuffer{};
    std::size_t mBuffered{};
    std::uint64_t mLength{};
};

// One-shot convenience over Sha256: the lower-case hexadecimal digest of the bytes.
[[nodiscard]] std::string sha256_hex(std::span<const std::byte> bytes);
[[nodiscard]] std::string sha256_hex(std::span<const std::uint8_t> bytes);

// The same for a whole file, read in pieces; nullopt when it cannot be opened.
[[nodiscard]] std::optional<std::string> sha256_hex_of_file(const std::filesystem::path& path);

} // namespace campaign_tools
