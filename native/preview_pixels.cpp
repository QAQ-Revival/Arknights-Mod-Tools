// Pixel operations shared by preview and conversion. Match the integer channel
// arithmetic of the Pillow fallback, including colours at zero coverage.
#include <algorithm>
#include <cstddef>
#include <cstdint>

// Accumulate per-strip counts. Both decisions use totals for the entire page.
extern "C" __declspec(dllexport) void count_page_alpha(
    const uint8_t* rgba, size_t pixels, uint64_t* counts) noexcept {
    if (!rgba || !counts) return;
    uint64_t transparent = 0, coloured = 0, samples = 0, over = 0;
    for (size_t i = 0; i < pixels; ++i, rgba += 4) {
        const int alpha = rgba[3];
        if (alpha == 0) {
            ++transparent;
            coloured += std::max({rgba[0], rgba[1], rgba[2]}) > 8;
        } else if (alpha >= 17 && alpha <= 239) {
            ++samples;
            over += std::max({rgba[0], rgba[1], rgba[2]}) > alpha + 16;
        }
    }
    counts[0] += transparent;
    counts[1] += coloured;
    counts[2] += samples;
    counts[3] += over;
}

// Opaque neighbours are references and are never changed. This makes an
// in-place pass equivalent to separate 3x3 maximum filters on each plane.
extern "C" __declspec(dllexport) void repair_page_edges(uint8_t* rgba, int width, int height) noexcept {
    if (!rgba || width <= 0 || height <= 0 || width > 2048 || height > 2048) return;
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            auto* p = rgba + 4 * (y * width + x);
            const int alpha = p[3];
            const int brightest = std::max({p[0], p[1], p[2]});
            if (alpha >= 248 || brightest <= 5) continue;
            int maximum[3] = {};
            bool has_reference = false;
            for (int row = std::max(0, y - 1); row <= std::min(y + 1, height - 1); ++row) {
                for (int col = std::max(0, x - 1); col <= std::min(x + 1, width - 1); ++col) {
                    const auto* q = rgba + 4 * (row * width + col);
                    if (q[3] < 248) continue;
                    has_reference = true;
                    for (int c = 0; c < 3; ++c) {
                        const int straight = std::min(255, q[c] * 255 / q[3]);
                        maximum[c] = std::max(maximum[c], straight);
                    }
                }
            }
            if (!has_reference) continue;
            int limit[3], excess = 0;
            for (int c = 0; c < 3; ++c) {
                limit[c] = maximum[c] * alpha / 255;
                excess += p[c] > limit[c] + 5;
            }
            if (excess < 2 && brightest <= alpha + 5) continue;
            for (int c = 0; c < 3; ++c)
                p[c] = static_cast<uint8_t>(std::min<int>(p[c], limit[c]));
        }
    }
}
