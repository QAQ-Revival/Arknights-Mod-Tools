// Adapted from isHarryh/Ark-Unpacker src/lz4ak/Block.py (BSD-3-Clause).
// Copyright (c) 2022-2026, Harry Huang. See licenses/Ark-Unpacker-LICENSE.txt.
// The original implementation credits Kengxxiao and MooncellWiki/UnityPy.
#include <cstddef>
#include <cstdint>
#include <utility>

// Convert the token and distance fields in a private copy, leaving decompression
// and its final block checks to the same liblz4 used by the Python implementation.
extern "C" __declspec(dllexport) int normalize_lz4ak(
    std::uint8_t* bytes, std::size_t length, std::size_t size) noexcept {
    if (!bytes || size > (256u << 20)) return 1;
    std::size_t in = 0, out = 0;
    auto extend = [&](std::size_t& count) {
        if (count != 15) return true;
        unsigned next;
        do {
            if (in == length) return false;
            next = bytes[in++];
            count += next;
        } while (next == 255);
        return true;
    };
    while (in < length) {
        auto token = bytes[in];
        std::size_t literals = token & 15, match = token >> 4;
        bytes[in++] = static_cast<std::uint8_t>((literals << 4) | match);
        if (!extend(literals)) return 2;
        if (literals > length - in || literals > size - out) return 3;
        in += literals;
        out += literals;
        if (out == size) break;
        if (length - in < 2) return 4;
        const std::size_t distance = (bytes[in] << 8) | bytes[in + 1];
        if (distance == 0 || distance > out) return 5;
        std::swap(bytes[in], bytes[in + 1]);
        in += 2;
        if (!extend(match)) return 2;
        if (match + 4 > size - out) return 6;
        out += match + 4;
    }
    return (in == length && out == size) ? 0 : 7;
}
