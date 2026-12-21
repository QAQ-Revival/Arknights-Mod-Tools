"""UnityFS legacy LZMA blocks use the size from the directory, with or without EOS."""
import lzma
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from worker import CompressionHelper, CompressionFlags


class UnityLzmaTest(unittest.TestCase):
    def test_with_and_without_marker_and_wrong_sizes(self):
        decode = CompressionHelper.DECOMPRESSION_MAP[CompressionFlags.LZMA]
        raw = b'UnityFS legacy test' * 6
        props = b'\x5d' + (1 << 20).to_bytes(4, 'little')
        marked = lzma.compress(raw, format=lzma.FORMAT_RAW, filters=[
            dict(id=lzma.FILTER_LZMA1, dict_size=1 << 20)])
        # XZ for Java, raw LZMAOutputStream with useEndMarker=false.
        plain = bytes.fromhex('002a9b8927786125f45d29b5910824710d42e2a479bbb4299fc80000')
        for block in (props + marked, props + plain):
            self.assertEqual(decode(block, len(raw)), raw)
            for wrong in (len(raw) - 1, len(raw) + 1):
                with self.assertRaises(ValueError):
                    decode(block, wrong)
            with self.assertRaises((ValueError, lzma.LZMAError)):
                decode(block[:15], len(raw))
