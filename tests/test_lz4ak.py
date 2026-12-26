"""The native normalizer and the portable decoder must accept the same UnityFS blocks."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import lz4ak


class BlockTest(unittest.TestCase):
    def test_overlapping_match_and_extended_lengths(self):
        tail = bytes(range(256)) + b'0123456789abcdef'
        block = b'\xf1a\x00\x01\xff\x05\x0f\xff\x02' + tail
        expected = b'a' * 280 + tail
        for normalize in (lz4ak._normalizer(), None):
            with patch.object(lz4ak, '_normalizer', return_value=normalize):
                self.assertEqual(lz4ak.decompress_lz4ak(block, len(expected)), expected)
                self.assertEqual(lz4ak.decompress_lz4ak(b'\x05hello', 5), b'hello')

    def test_rejects_truncation_bad_offsets_and_mismatched_sizes(self):
        invalid = [(b'\x0f\xff', 300), (b'\x02a', 2), (b'\x01a\x00', 9),
                   (b'\x01a\x00\x00', 9), (b'\x01a\x00\x02', 9),
                   (b'\xf1a\x00\x01\xff', 300), (b'\x01a\x00\x01', 4),
                   (b'\x01ab', 1), (b'\x01a', 257 << 20)]
        for normalize in (lz4ak._normalizer(), None):
            with patch.object(lz4ak, '_normalizer', return_value=normalize):
                for block, size in invalid:
                    with self.subTest(block=block, size=size), self.assertRaises(ValueError):
                        lz4ak.decompress_lz4ak(block, size)
