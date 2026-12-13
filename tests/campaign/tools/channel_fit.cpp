// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 Paul R. Decker

// channel_fit - see channel_fit.hpp.
#include "channel_fit.hpp"

#include <algorithm>
#include <cmath>

namespace campaign_tools
{

namespace
{

using Complex = std::complex<double>;

[[nodiscard]] Complex to_double(::modem::common::IQSample sample) noexcept
{
    return Complex{static_cast<double>(sample.real()), static_cast<double>(sample.imag())};
}

[[nodiscard]] bool row_selected(Rows rows, std::size_t k) noexcept
{
    return rows.empty() || (k < rows.size() && rows[k] != 0U);
}

// The regressor x_{k - l} exists for every lag of the fit.
[[nodiscard]] bool regressors_exist(std::size_t k, std::size_t n, ChannelFitOptions options) noexcept
{
    const auto first = static_cast<long long>(k) - static_cast<long long>(options.first_lag);
    const auto last = first - static_cast<long long>(options.taps) + 1LL;
    return last >= 0LL && first < static_cast<long long>(n);
}

[[nodiscard]] Complex regressor(Symbols expected, std::size_t k, int first_lag, std::size_t tap) noexcept
{
    const auto index = static_cast<long long>(k) - static_cast<long long>(first_lag) - static_cast<long long>(tap);
    return to_double(expected[static_cast<std::size_t>(index)]);
}

// Solve A h = b for Hermitian positive A (the normal equations) by Cholesky with a small
// ridge, so an under-determined fit (few rows, a flat spectrum) still returns a value.
[[nodiscard]] bool solve_hermitian(std::vector<Complex>& a, std::vector<Complex>& b, std::size_t n)
{
    double trace = 0.0;

    for (std::size_t i = 0U; i < n; ++i)
    {
        trace += a[i * n + i].real();
    }

    const double ridge = trace > 0.0 ? 1e-9 * trace / static_cast<double>(n) : 1e-12;

    for (std::size_t i = 0U; i < n; ++i)
    {
        a[i * n + i] += ridge;
    }

    // In-place lower Cholesky: a = L L^H.
    for (std::size_t j = 0U; j < n; ++j)
    {
        double diagonal = a[j * n + j].real();

        for (std::size_t k = 0U; k < j; ++k)
        {
            diagonal -= std::norm(a[j * n + k]);
        }

        if (!(diagonal > 0.0))
        {
            return false;
        }

        const double root = std::sqrt(diagonal);
        a[j * n + j] = Complex{root, 0.0};

        for (std::size_t i = j + 1U; i < n; ++i)
        {
            Complex sum = a[i * n + j];

            for (std::size_t k = 0U; k < j; ++k)
            {
                sum -= a[i * n + k] * std::conj(a[j * n + k]);
            }

            a[i * n + j] = sum / root;
        }
    }

    // Forward L z = b, then backward L^H h = z, both in b.
    for (std::size_t i = 0U; i < n; ++i)
    {
        Complex sum = b[i];

        for (std::size_t k = 0U; k < i; ++k)
        {
            sum -= a[i * n + k] * b[k];
        }

        b[i] = sum / a[i * n + i].real();
    }

    for (std::size_t step = 0U; step < n; ++step)
    {
        const std::size_t i = n - 1U - step;
        Complex sum = b[i];

        for (std::size_t k = i + 1U; k < n; ++k)
        {
            sum -= std::conj(a[k * n + i]) * b[k];
        }

        b[i] = sum / a[i * n + i].real();
    }

    return true;
}

} // namespace

double normalized_correlation(Symbols received, Symbols expected, Rows rows)
{
    const auto n = std::min(received.size(), expected.size());
    Complex cross{};
    double received_power = 0.0;
    double expected_power = 0.0;

    for (std::size_t k = 0U; k < n; ++k)
    {
        if (!row_selected(rows, k))
        {
            continue;
        }

        const auto y = to_double(received[k]);
        const auto x = to_double(expected[k]);
        cross += y * std::conj(x);
        received_power += std::norm(y);
        expected_power += std::norm(x);
    }

    if (received_power <= 0.0 || expected_power <= 0.0)
    {
        return 0.0;
    }

    return std::abs(cross) / std::sqrt(received_power * expected_power);
}

// The ramp is read from segment means of z_k = y_k x_k*: a symbol-by-symbol lag product is
// swamped by the other paths' symbols (every x_{k - l} x_k* term is unit noise), while a
// 32-symbol mean averages them down and still turns by well under a radian for any residual
// the acquisition leaves (the segment length bounds the ramp it can tell apart at pi / 32
// per symbol, 37 Hz at 2400 Bd). The coarse value comes from consecutive segment means; the
// fine value and the phase from a weighted line through the residual segment phases.
double frame_coherent_correlation(Symbols received, Symbols expected, std::size_t frame_symbols, Rows rows)
{
    const auto n = std::min(received.size(), expected.size());

    if (frame_symbols == 0U)
    {
        return normalized_correlation(received, expected, rows);
    }

    double frame_sum = 0.0;
    double received_power = 0.0;
    double expected_power = 0.0;

    for (std::size_t first = 0U; first < n; first += frame_symbols)
    {
        Complex cross{};

        for (std::size_t k = first; k < std::min(first + frame_symbols, n); ++k)
        {
            if (!row_selected(rows, k))
            {
                continue;
            }

            const auto y = to_double(received[k]);
            const auto x = to_double(expected[k]);
            cross += y * std::conj(x);
            received_power += std::norm(y);
            expected_power += std::norm(x);
        }

        frame_sum += std::abs(cross);
    }

    if (received_power <= 0.0 || expected_power <= 0.0)
    {
        return 0.0;
    }

    return frame_sum / std::sqrt(received_power * expected_power);
}

namespace
{

// |sum y[k] x*[k - lag]| per frame, summed over the frames of [first, last), with the powers,
// over the rows where select(k) holds and x[k - lag] exists.
struct Agreement
{
    double numerator{};
    double received_power{};
    double expected_power{};

    [[nodiscard]] double value() const noexcept { return received_power > 0.0 && expected_power > 0.0 ? numerator / std::sqrt(received_power * expected_power) : 0.0; }
};

template <class Select> [[nodiscard]] Agreement frame_agreement(Symbols received, Symbols expected, std::size_t first, std::size_t last, std::size_t frame_symbols, int lag, Select select)
{
    Agreement agreement{};
    const auto n = std::min(received.size(), expected.size());

    for (std::size_t frame_first = first; frame_first < last; frame_first += frame_symbols)
    {
        Complex cross{};

        for (std::size_t k = frame_first; k < std::min(frame_first + frame_symbols, last); ++k)
        {
            const auto j = static_cast<long long>(k) - lag;

            if (j < 0 || j >= static_cast<long long>(n) || !select(k))
            {
                continue;
            }

            const auto y = to_double(received[k]);
            const auto x = to_double(expected[static_cast<std::size_t>(j)]);
            cross += y * std::conj(x);
            agreement.received_power += std::norm(y);
            agreement.expected_power += std::norm(x);
        }

        agreement.numerator += std::abs(cross);
    }

    return agreement;
}

} // namespace

std::vector<ChunkAgreement> track_alignment(Symbols received, Symbols expected, Rows known, std::size_t frame_symbols, std::size_t chunk_frames, int maximum_lag)
{
    std::vector<ChunkAgreement> chunks;
    const auto n = std::min(received.size(), expected.size());

    if (frame_symbols == 0U || chunk_frames == 0U)
    {
        return chunks;
    }

    const bool probes = std::any_of(known.begin(), known.end(), [](std::uint8_t flag) { return flag != 0U; });
    const auto is_probe = [known](std::size_t k) { return k < known.size() && known[k] != 0U; };
    const auto is_data = [known](std::size_t k) { return k >= known.size() || known[k] == 0U; };
    const auto chunk_symbols = chunk_frames * frame_symbols;
    // The search window walks with the lag: a capture clock hundreds of ppm off (the IC-9100's
    // USB codec read -912 ppm on one burst) moves the alignment by a dozen symbols over a 19 s
    // burst, so each chunk looks +-maximum_lag around the lag the previous chunk settled on.
    int centre = 0;

    for (std::size_t first = 0U; first < n; first += chunk_symbols)
    {
        const auto last = std::min(first + chunk_symbols, n);
        ChunkAgreement chunk{};
        chunk.lag = centre;
        double best = -1.0;

        for (int lag = centre - maximum_lag; lag <= centre + maximum_lag; ++lag)
        {
            const auto guide = probes ? frame_agreement(received, expected, first, last, frame_symbols, lag, is_probe) : frame_agreement(received, expected, first, last, frame_symbols, lag, is_data);
            const auto value = guide.value();

            if (value > best)
            {
                best = value;
                chunk.lag = lag;
            }
        }

        const auto data = frame_agreement(received, expected, first, last, frame_symbols, chunk.lag, is_data);
        chunk.data_numerator = data.numerator;
        chunk.data_received_power = data.received_power;
        chunk.data_expected_power = data.expected_power;

        if (probes)
        {
            const auto probe = frame_agreement(received, expected, first, last, frame_symbols, chunk.lag, is_probe);
            chunk.probe_numerator = probe.numerator;
            chunk.probe_received_power = probe.received_power;
            chunk.probe_expected_power = probe.expected_power;
        }

        chunks.push_back(chunk);
        centre = chunk.lag;
    }

    return chunks;
}

TrackedCorrelation aggregate_tracked(std::span<const ChunkAgreement> chunks)
{
    TrackedCorrelation tracked{};
    Agreement data_total{};
    Agreement probe_total{};

    for (const auto& chunk : chunks)
    {
        data_total.numerator += chunk.data_numerator;
        data_total.received_power += chunk.data_received_power;
        data_total.expected_power += chunk.data_expected_power;
        probe_total.numerator += chunk.probe_numerator;
        probe_total.received_power += chunk.probe_received_power;
        probe_total.expected_power += chunk.probe_expected_power;

        if (tracked.chunks == 0U)
        {
            tracked.lag_first = chunk.lag;
            tracked.lag_minimum = chunk.lag;
            tracked.lag_maximum = chunk.lag;
        }

        tracked.lag_last = chunk.lag;
        tracked.lag_minimum = std::min(tracked.lag_minimum, chunk.lag);
        tracked.lag_maximum = std::max(tracked.lag_maximum, chunk.lag);
        ++tracked.chunks;
    }

    tracked.data = data_total.value();
    tracked.probe = probe_total.value();
    return tracked;
}

TrackedCorrelation tracked_frame_correlation(Symbols received, Symbols expected, Rows known, std::size_t frame_symbols, std::size_t chunk_frames, int maximum_lag)
{
    const auto chunks = track_alignment(received, expected, known, frame_symbols, chunk_frames, maximum_lag);
    return aggregate_tracked(chunks);
}

std::size_t chunk_frames_for(std::size_t frames_per_block, std::size_t maximum_frames)
{
    for (auto frames = std::min(maximum_frames, frames_per_block); frames > 1U; --frames)
    {
        if (frames_per_block % frames == 0U)
        {
            return frames;
        }
    }

    return 1U;
}

PhaseRamp estimate_phase_ramp(Symbols received, Symbols expected, Rows rows)
{
    constexpr std::size_t segment_symbols = 32U;
    constexpr std::size_t minimum_segment_rows = 4U;
    const auto n = std::min(received.size(), expected.size());
    PhaseRamp ramp{};

    struct Segment
    {
        Complex mean{};
        double center{};
    };

    std::vector<Segment> segments;

    for (std::size_t first = 0U; first < n; first += segment_symbols)
    {
        Complex sum{};
        double centers = 0.0;
        std::size_t count = 0U;

        for (std::size_t k = first; k < std::min(first + segment_symbols, n); ++k)
        {
            if (!row_selected(rows, k))
            {
                continue;
            }

            sum += to_double(received[k]) * std::conj(to_double(expected[k]));
            centers += static_cast<double>(k);
            ++count;
        }

        if (count >= minimum_segment_rows)
        {
            segments.push_back(Segment{sum / static_cast<double>(count), centers / static_cast<double>(count)});
        }
    }

    if (segments.empty())
    {
        return ramp;
    }

    Complex lag_product{};
    double spacing = 0.0;
    std::size_t pairs = 0U;

    for (std::size_t s = 1U; s < segments.size(); ++s)
    {
        lag_product += segments[s].mean * std::conj(segments[s - 1U].mean);
        spacing += segments[s].center - segments[s - 1U].center;
        ++pairs;
    }

    double coarse = 0.0;

    if (pairs != 0U && std::abs(lag_product) > 0.0 && spacing > 0.0)
    {
        coarse = std::arg(lag_product) / (spacing / static_cast<double>(pairs));
    }

    // Residual phase of each segment after the coarse ramp, a weighted least-squares line
    // through them: the slope refines the ramp, the intercept is the phase at symbol 0.
    double weight_sum = 0.0;
    double center_sum = 0.0;
    double theta_sum = 0.0;
    double center_square_sum = 0.0;
    double center_theta_sum = 0.0;

    for (const auto& segment : segments)
    {
        const double weight = std::abs(segment.mean);
        const double theta = std::arg(segment.mean * std::polar(1.0, -coarse * segment.center));
        weight_sum += weight;
        center_sum += weight * segment.center;
        theta_sum += weight * theta;
        center_square_sum += weight * segment.center * segment.center;
        center_theta_sum += weight * segment.center * theta;
    }

    double slope = 0.0;
    double intercept = 0.0;

    if (weight_sum > 0.0)
    {
        const double denominator = weight_sum * center_square_sum - center_sum * center_sum;
        slope = denominator > 0.0 ? (weight_sum * center_theta_sum - center_sum * theta_sum) / denominator : 0.0;
        intercept = (theta_sum - slope * center_sum) / weight_sum;
    }

    ramp.radians_per_symbol = coarse + slope;
    ramp.phase_radians = intercept;
    return ramp;
}

void remove_phase_ramp(Symbols received, PhaseRamp ramp, std::span<::modem::common::IQSample> out)
{
    const auto n = std::min(received.size(), out.size());

    for (std::size_t k = 0U; k < n; ++k)
    {
        const auto rotated = to_double(received[k]) * std::polar(1.0, -(ramp.phase_radians + ramp.radians_per_symbol * static_cast<double>(k)));
        out[k] = ::modem::common::IQSample{static_cast<float>(rotated.real()), static_cast<float>(rotated.imag())};
    }
}

ChannelFit fit_channel(Symbols received, Symbols expected, ChannelFitOptions options, Rows rows)
{
    ChannelFit fit;
    fit.first_lag = options.first_lag;
    fit.taps.assign(options.taps, Complex{});

    if (options.taps == 0U)
    {
        return fit;
    }

    const auto n = std::min(received.size(), expected.size());
    const auto taps = options.taps;
    std::vector<Complex> gram(taps * taps);
    std::vector<Complex> cross(taps);
    double received_power = 0.0;

    for (std::size_t k = 0U; k < n; ++k)
    {
        if (!row_selected(rows, k) || !regressors_exist(k, n, options))
        {
            continue;
        }

        const auto y = to_double(received[k]);
        received_power += std::norm(y);
        ++fit.rows;

        for (std::size_t i = 0U; i < taps; ++i)
        {
            const auto xi = regressor(expected, k, options.first_lag, i);
            cross[i] += std::conj(xi) * y;

            for (std::size_t j = 0U; j < taps; ++j)
            {
                gram[i * taps + j] += std::conj(xi) * regressor(expected, k, options.first_lag, j);
            }
        }
    }

    if (fit.rows < taps || received_power <= 0.0 || !solve_hermitian(gram, cross, taps))
    {
        return fit;
    }

    fit.taps = cross;
    fit.solved = true;
    fit.residual_fraction = residual_fraction(received, expected, fit, rows);
    return fit;
}

double residual_fraction(Symbols received, Symbols expected, const ChannelFit& fit, Rows rows)
{
    const auto n = std::min(received.size(), expected.size());
    const ChannelFitOptions options{fit.first_lag, fit.taps.size()};
    double received_power = 0.0;
    double residual_power = 0.0;

    for (std::size_t k = 0U; k < n; ++k)
    {
        if (!row_selected(rows, k) || !regressors_exist(k, n, options))
        {
            continue;
        }

        const auto y = to_double(received[k]);
        Complex model{};

        for (std::size_t i = 0U; i < fit.taps.size(); ++i)
        {
            model += fit.taps[i] * regressor(expected, k, fit.first_lag, i);
        }

        received_power += std::norm(y);
        residual_power += std::norm(y - model);
    }

    return received_power > 0.0 ? residual_power / received_power : 1.0;
}

std::vector<std::uint8_t> known_rows(Rows known, ChannelFitOptions options)
{
    std::vector<std::uint8_t> rows(known.size(), 0U);

    for (std::size_t k = 0U; k < known.size(); ++k)
    {
        if (known[k] == 0U || !regressors_exist(k, known.size(), options))
        {
            continue;
        }

        bool all_known = true;

        for (std::size_t i = 0U; i < options.taps && all_known; ++i)
        {
            const auto index = static_cast<long long>(k) - static_cast<long long>(options.first_lag) - static_cast<long long>(i);
            all_known = known[static_cast<std::size_t>(index)] != 0U;
        }

        rows[k] = all_known ? 1U : 0U;
    }

    return rows;
}

} // namespace campaign_tools
