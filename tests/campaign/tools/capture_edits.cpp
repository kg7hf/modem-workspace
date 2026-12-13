// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// capture_edits - see capture_edits.hpp. The parsers take the command-line text
// of one edit; apply_edits validates the whole list against the capture before
// it changes a sample, so a refused list leaves the capture exactly as it was.
// =============================================================================
#include "capture_edits.hpp"

#include <algorithm>
#include <charconv>
#include <cstdio>
#include <limits>
#include <numeric>
#include <string_view>
#include <system_error>

namespace campaign_tools
{

namespace
{

constexpr std::string_view announced_word = "announced";

// An announced gap tells the receivers that frames are MISSING from the capture.
// An insertion leaves none missing, so announcing one would hand the core a gap
// of the wrong sign; no capture path reports an insertion that way.
constexpr const char* insertion_not_announced = "an insertion cannot be announced (an announced gap reports missing frames)";

// One-line diagnostic: what is wrong, and the text it was found in.
std::unexpected<std::string> failure(const char* option, const char* problem, const char* text)
{
    char line[512];
    std::snprintf(line, sizeof line, "%s: %s in '%s'", option, problem, text != nullptr ? text : "(null)");
    return std::unexpected{std::string{line}};
}

// A non-negative decimal integer made only of digits: no sign, no spaces, no
// suffix.
bool parse_unsigned(std::string_view field, std::uint64_t& value)
{
    if (field.empty())
    {
        return false;
    }
    const char* const first = field.data();
    const char* const last = first + field.size();
    std::uint64_t parsed{};
    const auto [end, ec] = std::from_chars(first, last, parsed);
    if (ec != std::errc{} || end != last)
    {
        return false;
    }
    value = parsed;
    return true;
}

// A positive count that fits the 32-bit frame fields.
bool parse_count(std::string_view field, std::uint32_t& value)
{
    std::uint64_t parsed{};
    if (!parse_unsigned(field, parsed) || parsed == 0U || parsed > std::numeric_limits<std::uint32_t>::max())
    {
        return false;
    }
    value = static_cast<std::uint32_t>(parsed);
    return true;
}

bool is_announced_field(std::string_view field)
{
    return field.substr(0, announced_word.size()) == announced_word;
}

// `announced` or `announced=<report_frames>`; the report defaults to the edit's
// own frames and may not exceed them. A refused field returns a static reason.
std::expected<void, const char*> parse_announced(std::string_view field, CaptureEdit& edit)
{
    if (!is_announced_field(field))
    {
        return std::unexpected{"unknown field"};
    }
    const std::string_view rest = field.substr(announced_word.size());
    if (!rest.empty() && rest.front() != '=')
    {
        return std::unexpected{"unknown field"};
    }
    std::uint32_t report = edit.frames;
    if (!rest.empty())
    {
        if (!parse_count(rest.substr(1), report))
        {
            return std::unexpected{"report frames must be a positive integer"};
        }
        if (report > edit.frames)
        {
            return std::unexpected{"report frames larger than the edit's frames"};
        }
    }
    edit.announced = true;
    edit.report_frames = report;
    return {};
}

// Splits `text` at ':' into at most `max_fields` fields; false when there are
// more.
bool split_fields(std::string_view text, std::string_view* fields, std::size_t max_fields, std::size_t& count)
{
    count = 0U;
    std::size_t start = 0U;
    for (;;)
    {
        if (count == max_fields)
        {
            return false;
        }
        const std::size_t colon = text.find(':', start);
        if (colon == std::string_view::npos)
        {
            fields[count++] = text.substr(start);
            return true;
        }
        fields[count++] = text.substr(start, colon - start);
        start = colon + 1U;
    }
}

// The leading `<frame>:<frames>` shared by both options.
std::expected<void, std::string> parse_position(const std::string_view* fields, std::size_t count, CaptureEdit& parsed, const char* option, const char* text)
{
    if (count < 2U)
    {
        return failure(option, "expected <frame>:<frames>", text);
    }
    if (!parse_unsigned(fields[0], parsed.at_frame))
    {
        return failure(option, "frame must be a non-negative integer", text);
    }
    if (!parse_count(fields[1], parsed.frames))
    {
        return failure(option, "frames must be a positive integer", text);
    }
    return {};
}

} // namespace

std::expected<CaptureEdit, std::string> parse_cut(const char* text)
{
    constexpr const char* option = "--cut";
    if (text == nullptr)
    {
        return failure(option, "missing value", text);
    }
    std::string_view fields[3];
    std::size_t count{};
    if (!split_fields(text, fields, 3U, count))
    {
        return failure(option, "too many fields", text);
    }
    CaptureEdit parsed{};
    parsed.kind = EditKind::cut;
    if (const auto position = parse_position(fields, count, parsed, option, text); !position)
    {
        return std::unexpected{position.error()};
    }
    if (count == 3U)
    {
        if (const auto announcement = parse_announced(fields[2], parsed); !announcement)
        {
            return failure(option, announcement.error(), text);
        }
    }
    return parsed;
}

std::expected<CaptureEdit, std::string> parse_insert(const char* text)
{
    constexpr const char* option = "--insert";
    if (text == nullptr)
    {
        return failure(option, "missing value", text);
    }
    // Four fields are split so an announced field after the kind still gets the
    // message that says why it is refused.
    std::string_view fields[4];
    std::size_t count{};
    if (!split_fields(text, fields, 4U, count))
    {
        return failure(option, "too many fields", text);
    }
    CaptureEdit parsed{};
    parsed.kind = EditKind::insert_zeros;
    if (const auto position = parse_position(fields, count, parsed, option, text); !position)
    {
        return std::unexpected{position.error()};
    }
    for (std::size_t i = 2U; i < count; ++i)
    {
        if (is_announced_field(fields[i]))
        {
            return failure(option, insertion_not_announced, text);
        }
    }
    if (count == 4U)
    {
        return failure(option, "too many fields", text);
    }
    if (count == 3U)
    {
        if (fields[2] != "zeros" && fields[2] != "repeat")
        {
            return failure(option, "unknown field", text);
        }
        parsed.kind = fields[2] == "zeros" ? EditKind::insert_zeros : EditKind::insert_repeat;
    }
    return parsed;
}

std::expected<void, std::string> apply_edits(std::vector<float>& samples, std::span<const CaptureEdit> edits, std::vector<AnnouncedGap>& announced)
{
    // Order by position in the original capture. The sort is stable, but equal
    // positions are refused below, so the result never depends on that.
    std::vector<std::size_t> order(edits.size());
    std::iota(order.begin(), order.end(), std::size_t{0});
    std::stable_sort(order.begin(), order.end(), [&](std::size_t a, std::size_t b) { return edits[a].at_frame < edits[b].at_frame; });

    // Validate the whole list before the first mutation.
    const std::uint64_t size = samples.size();
    char line[256];
    for (std::size_t i = 0U; i < order.size(); ++i)
    {
        const CaptureEdit& edit = edits[order[i]];
        const auto at = static_cast<unsigned long long>(edit.at_frame);
        if (edit.frames == 0U)
        {
            std::snprintf(line, sizeof line, "edit at frame %llu has no frames", at);
            return std::unexpected{std::string{line}};
        }
        if (edit.announced && edit.kind != EditKind::cut)
        {
            std::snprintf(line, sizeof line, "edit at frame %llu: %s", at, insertion_not_announced);
            return std::unexpected{std::string{line}};
        }
        const bool inside = edit.kind == EditKind::cut ? (edit.at_frame <= size && edit.frames <= size - edit.at_frame) : edit.at_frame <= size;
        if (!inside)
        {
            std::snprintf(line, sizeof line,
                          "edit at frame %llu (%u frames) lies outside the capture "
                          "of %llu frames",
                          at, static_cast<unsigned>(edit.frames), static_cast<unsigned long long>(size));
            return std::unexpected{std::string{line}};
        }
        if (i + 1U == order.size())
        {
            continue;
        }
        const CaptureEdit& next = edits[order[i + 1U]];
        if (next.at_frame == edit.at_frame)
        {
            std::snprintf(line, sizeof line, "two edits at frame %llu", at);
            return std::unexpected{std::string{line}};
        }
        if (edit.kind == EditKind::cut && next.at_frame < edit.at_frame + edit.frames)
        {
            std::snprintf(line, sizeof line, "edit at frame %llu lies inside the cut at frame %llu (%u frames)", static_cast<unsigned long long>(next.at_frame), at,
                          static_cast<unsigned>(edit.frames));
            return std::unexpected{std::string{line}};
        }
    }

    // Everything is valid: apply in order. `offset` is how far the edits so far
    // have moved the later original positions in the edited capture.
    using Diff = std::vector<float>::difference_type;
    std::vector<AnnouncedGap> gaps;
    std::int64_t offset = 0;
    for (const std::size_t index : order)
    {
        const CaptureEdit& edit = edits[index];
        const auto position = static_cast<std::size_t>(static_cast<std::int64_t>(edit.at_frame) + offset);
        const auto where = samples.begin() + static_cast<Diff>(position);
        const auto frames = static_cast<std::size_t>(edit.frames);
        if (edit.announced)
        {
            gaps.push_back(AnnouncedGap{position, edit.report_frames != 0U ? edit.report_frames : edit.frames});
        }
        switch (edit.kind)
        {
        case EditKind::cut:
            samples.erase(where, where + static_cast<Diff>(frames));
            offset -= static_cast<std::int64_t>(edit.frames);
            break;
        case EditKind::insert_zeros:
            samples.insert(where, frames, 0.0F);
            offset += static_cast<std::int64_t>(edit.frames);
            break;
        case EditKind::insert_repeat:
        {
            // The frame before the position; at position 0 there is none, so sample 0
            // stands in.
            float previous = 0.0F;
            if (!samples.empty())
            {
                previous = samples[position == 0U ? 0U : position - 1U];
            }
            samples.insert(where, frames, previous);
            offset += static_cast<std::int64_t>(edit.frames);
            break;
        }
        }
    }
    announced.insert(announced.end(), gaps.begin(), gaps.end());
    return {};
}

} // namespace campaign_tools
