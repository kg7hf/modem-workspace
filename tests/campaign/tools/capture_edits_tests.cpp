// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// =============================================================================
// capture_edits_tests - self-checking test of capture_edits.cpp: the two option
// parsers and apply_edits. A standalone program: it prints each failed check
// and exits 1, or prints the number of checks passed and exits 0.
// =============================================================================
#include "capture_edits.hpp"
#include "json_text.hpp"

#include <array>
#include <cstdio>
#include <numeric>
#include <string>
#include <vector>

namespace
{

using namespace campaign_tools;

int g_checks = 0;
int g_failures = 0;

#define CHECK(expression)                                                                                                                                                                              \
    do                                                                                                                                                                                                 \
    {                                                                                                                                                                                                  \
        ++g_checks;                                                                                                                                                                                    \
        if (!(expression))                                                                                                                                                                             \
        {                                                                                                                                                                                              \
            ++g_failures;                                                                                                                                                                              \
            std::printf("FAILED: %s (%s:%d)\n", #expression, __FILE__, __LINE__);                                                                                                                      \
        }                                                                                                                                                                                              \
    } while (false)

CaptureEdit make_edit(EditKind kind, std::uint64_t at, std::uint32_t frames, bool announced = false, std::uint32_t report = 0U)
{
    CaptureEdit edit;
    edit.kind = kind;
    edit.at_frame = at;
    edit.frames = frames;
    edit.announced = announced;
    edit.report_frames = report;
    return edit;
}

// The capture the apply tests start from: sample i holds the value i.
std::vector<float> ramp(std::size_t count)
{
    std::vector<float> samples(count);
    std::iota(samples.begin(), samples.end(), 0.0F);
    return samples;
}

// The expected captures are built from pieces: a range of ramp values, or a run
// of one value.
void append_range(std::vector<float>& out, std::size_t first, std::size_t last)
{
    for (std::size_t i = first; i < last; ++i)
    {
        out.push_back(static_cast<float>(i));
    }
}

void append_run(std::vector<float>& out, float value, std::size_t count)
{
    out.insert(out.end(), count, value);
}

void test_parse_cut()
{
    CaptureEdit edit;

    const auto parsed1 = parse_cut("100:20");
    CHECK(parsed1);
    if (!parsed1)
    {
        return;
    }
    edit = *parsed1;
    CHECK(edit.kind == EditKind::cut);
    CHECK(edit.at_frame == 100U);
    CHECK(edit.frames == 20U);
    CHECK(!edit.announced);
    CHECK(edit.report_frames == 0U);

    const auto parsed2 = parse_cut("0:1");
    CHECK(parsed2);
    if (!parsed2)
    {
        return;
    }
    edit = *parsed2;
    CHECK(edit.at_frame == 0U);
    CHECK(edit.frames == 1U);

    const auto parsed3 = parse_cut("5000000000:7:announced");
    CHECK(parsed3);
    if (!parsed3)
    {
        return;
    }
    edit = *parsed3;
    CHECK(edit.at_frame == 5000000000ULL);
    CHECK(edit.announced);
    CHECK(edit.report_frames == 7U);

    const auto parsed4 = parse_cut("10:20:announced=15");
    CHECK(parsed4);
    if (!parsed4)
    {
        return;
    }
    edit = *parsed4;
    CHECK(edit.frames == 20U);
    CHECK(edit.announced);
    CHECK(edit.report_frames == 15U);

    const auto parsed5 = parse_cut("10:20:announced=20");
    CHECK(parsed5);
    if (!parsed5)
    {
        return;
    }
    edit = *parsed5;
    CHECK(edit.report_frames == 20U);

    // A rejected text returns no edit and says what and where.
    const char* const bad_cuts[] = {
        nullptr,
        "",
        "10",
        "10:",
        ":20",
        "10:0",
        "-1:5",
        "10:-5",
        "10:5x",
        "x:5",
        "10:5:bogus",
        "10:5:announced=",
        "10:5:announced=0",
        "10:5:announced=-1",
        "10:5:announced=6",
        "10:5:announcedx",
        "10:5:announced:announced",
        "10:5:announced:zeros",
        "10:5:zeros",
        "10:4294967296",
        " 10:5",
        "+10:5",
    };
    for (const char* const text : bad_cuts)
    {
        const auto result = parse_cut(text);
        CHECK(!result);
        if (result)
        {
            continue;
        }
        const auto& error = result.error();
        CHECK(!error.empty());
        CHECK(error.find('\n') == std::string::npos);
        CHECK(error.find("--cut") != std::string::npos);
        if (text != nullptr && text[0] != '\0')
        {
            CHECK(error.find(text) != std::string::npos);
        }
    }
}

void test_parse_insert()
{
    CaptureEdit edit;

    const auto parsed6 = parse_insert("100:20");
    CHECK(parsed6);
    if (!parsed6)
    {
        return;
    }
    edit = *parsed6;
    CHECK(edit.kind == EditKind::insert_zeros);
    CHECK(edit.at_frame == 100U);
    CHECK(edit.frames == 20U);
    CHECK(!edit.announced);

    const auto parsed7 = parse_insert("100:20:zeros");
    CHECK(parsed7);
    if (!parsed7)
    {
        return;
    }
    edit = *parsed7;
    CHECK(edit.kind == EditKind::insert_zeros);
    CHECK(!edit.announced);

    const auto parsed8 = parse_insert("100:20:repeat");
    CHECK(parsed8);
    if (!parsed8)
    {
        return;
    }
    edit = *parsed8;
    CHECK(edit.kind == EditKind::insert_repeat);
    CHECK(!edit.announced);

    // An insertion is never announced: an announced gap reports missing frames,
    // and an insertion leaves none missing. The refusal says so and leaves the
    // edit as it was.
    const char* const announced_inserts[] = {
        "0:3:announced", "7:30:announced=12", "7:30:repeat:announced=12", "7:30:announced=12:repeat", "7:30:announced:zeros",
    };
    for (const char* const text : announced_inserts)
    {
        const auto result = parse_insert(text);
        CHECK(!result);
        if (result)
        {
            continue;
        }
        const auto& error = result.error();
        CHECK(error.find("cannot be announced") != std::string::npos);
    }

    const char* const bad_inserts[] = {
        nullptr,
        "",
        "10",
        "10:",
        ":20",
        "10:0",
        "-1:5",
        "10:-5",
        "x:5",
        "10:5:bogus",
        "10:5:zeros:bogus",
        "10:5:announced=",
        "10:5:announced=0",
        "10:5:announced=6",
        "10:5:repeat:announced=6",
        "10:5:zeros:zeros",
        "10:5:zeros:repeat",
        "10:5:announced:announced",
        "10:5:announced:announced=2",
        "10:5:announced:zeros:announced",
        "10:5:zeros:announced:repeat",
        "10:5:zeros:announced:announced",
        "10:5:Zeros",
    };
    for (const char* const text : bad_inserts)
    {
        const auto result = parse_insert(text);
        CHECK(!result);
        if (result)
        {
            continue;
        }
        const auto& error = result.error();
        CHECK(!error.empty());
        CHECK(error.find('\n') == std::string::npos);
        CHECK(error.find("--insert") != std::string::npos);
        if (text != nullptr && text[0] != '\0')
        {
            CHECK(error.find(text) != std::string::npos);
        }
    }
}

void test_cut_removes_span()
{
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps;
    const std::array<CaptureEdit, 1> edits{make_edit(EditKind::cut, 10, 5)};

    CHECK(apply_edits(samples, edits, gaps));
    std::vector<float> expected;
    append_range(expected, 0, 10);
    append_range(expected, 15, 50);
    CHECK(samples == expected);
    CHECK(samples.size() == 45U);
    CHECK(gaps.empty());

    // A cut at the very start and one that ends exactly at the end of the capture
    // are inside it.
    samples = ramp(50);
    const std::array<CaptureEdit, 2> ends{make_edit(EditKind::cut, 0, 2), make_edit(EditKind::cut, 45, 5)};
    CHECK(apply_edits(samples, ends, gaps));
    expected.clear();
    append_range(expected, 2, 45);
    CHECK(samples == expected);

    // No edits is a successful no-op.
    samples = ramp(50);
    CHECK(apply_edits(samples, std::span<const CaptureEdit>{}, gaps));
    CHECK(samples == ramp(50));
}

void test_insert_zeros()
{
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps;
    const std::array<CaptureEdit, 1> edits{make_edit(EditKind::insert_zeros, 20, 4)};

    CHECK(apply_edits(samples, edits, gaps));
    std::vector<float> expected;
    append_range(expected, 0, 20);
    append_run(expected, 0.0F, 4);
    append_range(expected, 20, 50);
    CHECK(samples == expected);
    CHECK(samples.size() == 54U);

    // At the start and at the end of the capture.
    samples = ramp(50);
    const std::array<CaptureEdit, 2> ends{make_edit(EditKind::insert_zeros, 0, 2), make_edit(EditKind::insert_zeros, 50, 3)};
    CHECK(apply_edits(samples, ends, gaps));
    expected.clear();
    append_run(expected, 0.0F, 2);
    append_range(expected, 0, 50);
    append_run(expected, 0.0F, 3);
    CHECK(samples == expected);
}

void test_insert_repeat()
{
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps;
    const std::array<CaptureEdit, 1> edits{make_edit(EditKind::insert_repeat, 20, 3)};

    CHECK(apply_edits(samples, edits, gaps));
    std::vector<float> expected;
    append_range(expected, 0, 20);
    append_run(expected, 19.0F, 3);
    append_range(expected, 20, 50);
    CHECK(samples == expected);

    // At position 0 there is no preceding frame: sample 0 is repeated.
    samples = ramp(50);
    const std::array<CaptureEdit, 1> start{make_edit(EditKind::insert_repeat, 0, 2)};
    CHECK(apply_edits(samples, start, gaps));
    expected.clear();
    append_run(expected, 0.0F, 2);
    append_range(expected, 0, 50);
    CHECK(samples == expected);

    // At the end it repeats the last sample.
    samples = ramp(50);
    const std::array<CaptureEdit, 1> end{make_edit(EditKind::insert_repeat, 50, 2)};
    CHECK(apply_edits(samples, end, gaps));
    expected.clear();
    append_range(expected, 0, 50);
    append_run(expected, 49.0F, 2);
    CHECK(samples == expected);
}

void test_offsets_and_announced_gaps()
{
    // An announced cut, an insertion, then a second announced cut: the second
    // cut's original position maps through both earlier edits, and the gaps
    // come back at edited-capture positions.
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps;
    const std::array<CaptureEdit, 3> edits{make_edit(EditKind::cut, 10, 5, true, 3), make_edit(EditKind::insert_zeros, 30, 4), make_edit(EditKind::cut, 40, 2, true)};

    CHECK(apply_edits(samples, edits, gaps));
    std::vector<float> expected;
    append_range(expected, 0, 10);
    append_range(expected, 15, 30);
    append_run(expected, 0.0F, 4);
    append_range(expected, 30, 40);
    append_range(expected, 42, 50);
    CHECK(samples == expected);
    CHECK(gaps.size() == 2U);
    if (gaps.size() == 2U)
    {
        CHECK(gaps[0].at_sample == 10U);
        CHECK(gaps[0].report_frames == 3U);
        CHECK(gaps[1].at_sample == 39U); // original 40, less the 5 cut, plus the 4 inserted
        CHECK(gaps[1].report_frames == 2U);
    }

    // The position of an edit after an earlier insertion moves later, not
    // earlier.
    samples = ramp(50);
    gaps.clear();
    const std::array<CaptureEdit, 4> four{make_edit(EditKind::insert_zeros, 5, 2), make_edit(EditKind::cut, 10, 3, true), make_edit(EditKind::insert_repeat, 20, 6),
                                          make_edit(EditKind::cut, 30, 4, true, 2)};
    CHECK(apply_edits(samples, four, gaps));
    expected.clear();
    append_range(expected, 0, 5);
    append_run(expected, 0.0F, 2);
    append_range(expected, 5, 10);
    append_range(expected, 13, 20);
    append_run(expected, 19.0F, 6);
    append_range(expected, 20, 30);
    append_range(expected, 34, 50);
    CHECK(samples == expected);
    CHECK(gaps.size() == 2U);
    if (gaps.size() == 2U)
    {
        CHECK(gaps[0].at_sample == 12U); // 10 + 2 inserted
        CHECK(gaps[0].report_frames == 3U);
        CHECK(gaps[1].at_sample == 35U); // 30 + 2 inserted - 3 cut + 6 inserted
        CHECK(gaps[1].report_frames == 2U);
    }

    // An unannounced edit contributes no gap, and gaps already in the vector are
    // kept.
    samples = ramp(50);
    gaps.assign(1, AnnouncedGap{99U, 1U});
    const std::array<CaptureEdit, 1> quiet{make_edit(EditKind::cut, 3, 2)};
    CHECK(apply_edits(samples, quiet, gaps));
    CHECK(gaps.size() == 1U);
    CHECK(gaps[0].at_sample == 99U);

    // A cut ending exactly where the next edit starts is not an overlap.
    samples = ramp(50);
    gaps.clear();
    const std::array<CaptureEdit, 2> touching{make_edit(EditKind::cut, 10, 5, true), make_edit(EditKind::insert_zeros, 15, 1)};
    CHECK(apply_edits(samples, touching, gaps));
    CHECK(gaps.size() == 1U);
    if (!gaps.empty())
    {
        CHECK(gaps[0].at_sample == 10U);
    }
}

void test_order_independence()
{
    const std::array<CaptureEdit, 4> sorted{make_edit(EditKind::insert_zeros, 5, 2), make_edit(EditKind::cut, 10, 3, true), make_edit(EditKind::insert_repeat, 20, 6),
                                            make_edit(EditKind::cut, 30, 4, true)};
    const std::array<CaptureEdit, 4> shuffled{sorted[3], sorted[0], sorted[2], sorted[1]};

    std::vector<float> a = ramp(50);
    std::vector<float> b = ramp(50);
    std::vector<AnnouncedGap> gaps_a;
    std::vector<AnnouncedGap> gaps_b;
    CHECK(apply_edits(a, sorted, gaps_a));
    CHECK(apply_edits(b, shuffled, gaps_b));
    CHECK(a == b);
    CHECK(gaps_a.size() == 2U);
    CHECK(gaps_b.size() == 2U);
    if (gaps_a.size() == 2U && gaps_b.size() == 2U)
    {
        CHECK(gaps_a[0].at_sample == gaps_b[0].at_sample);
        CHECK(gaps_a[1].at_sample == gaps_b[1].at_sample);
        CHECK(gaps_b[0].at_sample < gaps_b[1].at_sample);
    }
}

// Applies `edits` to a fresh ramp and checks the call is refused with the
// capture and the gap list untouched and a message set.
template <std::size_t N> void expect_refused(const std::array<CaptureEdit, N>& edits, const char* what)
{
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps{AnnouncedGap{1U, 1U}};
    const auto result = apply_edits(samples, edits, gaps);
    const bool ok = result.has_value();
    const auto error = result ? std::string{} : result.error();
    if (ok || samples != ramp(50) || gaps.size() != 1U || error.empty())
    {
        std::printf("  case: %s\n", what);
    }
    CHECK(!ok);
    CHECK(samples == ramp(50));
    CHECK(gaps.size() == 1U);
    CHECK(!error.empty());
}

void test_refusals()
{
    // Past the end.
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::cut, 48, 3)}, "cut runs past the end");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::cut, 50, 1)}, "cut starts at the end");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::cut, 60, 1)}, "cut starts past the end");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::insert_zeros, 51, 1)}, "insertion past the end");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::insert_repeat, 51, 1)}, "repeat past the end");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::cut, std::uint64_t{1} << 63U, 1)}, "huge position");
    // A good edit before a bad one is not applied either.
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 2, 2), make_edit(EditKind::cut, 49, 5)}, "good edit then bad edit");
    // Zero length.
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::cut, 5, 0)}, "zero-length cut");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::insert_zeros, 5, 0)}, "zero-length insertion");
    // Overlap: a later edit inside a cut's removed span.
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 10, 10), make_edit(EditKind::cut, 15, 2)}, "cut inside a cut");
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 10, 10), make_edit(EditKind::insert_zeros, 12, 1)}, "insertion inside a cut");
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::insert_zeros, 12, 1), make_edit(EditKind::cut, 10, 10)}, "overlap with edits out of order");
    // Equal positions.
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::insert_zeros, 10, 2), make_edit(EditKind::insert_repeat, 10, 2)}, "two insertions at one frame");
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 10, 2), make_edit(EditKind::insert_zeros, 10, 2)}, "cut and insertion at one frame");
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 10, 2), make_edit(EditKind::cut, 10, 1)}, "two cuts at one frame");
    // An announced insertion: the parser refuses one, and apply_edits does too.
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::insert_zeros, 5, 2, true)}, "announced insertion of zeros");
    expect_refused(std::array<CaptureEdit, 1>{make_edit(EditKind::insert_repeat, 5, 2, true, 1)}, "announced repeat");
    expect_refused(std::array<CaptureEdit, 2>{make_edit(EditKind::cut, 2, 2, true), make_edit(EditKind::insert_zeros, 20, 2, true)}, "announced cut then announced insertion");
    std::vector<float> samples = ramp(50);
    std::vector<AnnouncedGap> gaps;
    const auto result = apply_edits(samples, std::array<CaptureEdit, 1>{make_edit(EditKind::insert_zeros, 5, 2, true)}, gaps);
    CHECK(!result);
    if (!result)
    {
        CHECK(result.error().find("cannot be announced") != std::string::npos);
    }
}

// Results keep their diagnostics after the input storage changes or another parse runs.
void test_owned_results()
{
    std::string text = "10:0";
    const auto refused = parse_cut(text.c_str());
    text.assign("100:20");
    const auto accepted = parse_cut(text.c_str());
    CHECK(!refused);
    CHECK(accepted);
    if (!refused)
    {
        CHECK(refused.error() == "--cut: frames must be a positive integer in '10:0'");
    }
    if (accepted)
    {
        CHECK(accepted->at_frame == 100U && accepted->frames == 20U);
    }
}

// The JSON string escape the live tool's record writer uses: a quote, a
// backslash and a control character in a free-text line must still parse.
void test_json_escape()
{
    CHECK(campaign_tools::json_escape("plain") == "plain");
    CHECK(campaign_tools::json_escape("reason=\"a capture gap\"") == "reason=\\\"a capture gap\\\"");
    CHECK(campaign_tools::json_escape("a\\b") == "a\\\\b");
    CHECK(campaign_tools::json_escape(std::string{"tab\there"}) == "tab\\there");
    CHECK(campaign_tools::json_escape(std::string{"bell\x07"}) == "bell\\u0007");
    CHECK(campaign_tools::json_escape("new\nline") == "new\\nline");
}

} // namespace

int main()
{
    test_parse_cut();
    test_parse_insert();
    test_cut_removes_span();
    test_insert_zeros();
    test_insert_repeat();
    test_offsets_and_announced_gaps();
    test_order_independence();
    test_refusals();
    test_json_escape();
    test_owned_results();

    if (g_failures != 0)
    {
        std::printf("capture_edits_tests: %d of %d checks FAILED\n", g_failures, g_checks);
        return 1;
    }
    std::printf("capture_edits_tests: %d checks passed\n", g_checks);
    return 0;
}
