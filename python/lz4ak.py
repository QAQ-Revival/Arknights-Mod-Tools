# Adapted from isHarryh/Ark-Unpacker src/lz4ak/Block.py (BSD-3-Clause).
# Copyright (c) 2022-2026, Harry Huang. See licenses/Ark-Unpacker-LICENSE.txt.
# The original implementation credits Kengxxiao and MooncellWiki/UnityPy.
import ctypes
import sys
from functools import lru_cache
from pathlib import Path

import lz4.block


@lru_cache(maxsize=1)
def _normalizer():
    """The frozen worker ships this helper. Source-only builds can run without it."""
    if getattr(sys, 'frozen', False):
        dll = Path(sys._MEIPASS) / 'SpineScale.dll'
    else:
        dll = Path(__file__).resolve().parents[1] / 'build/native/SpineScale.dll'
        if not dll.is_file():
            return None
    func = getattr(ctypes.CDLL(str(dll)), 'normalize_lz4ak', None)
    if func is not None:
        func.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)
        func.restype = ctypes.c_int
    return func


_ERRORS = ('', 'Invalid LZ4AK block size', 'Truncated LZ4AK length', 'Invalid LZ4AK literal',
           'Truncated LZ4AK offset', 'Invalid LZ4AK offset', 'Invalid LZ4AK match', 'Invalid LZ4AK output size')


def decompress_lz4ak(data, size):
    if size < 0 or size > 256 * 1024 * 1024:
        raise ValueError("Invalid LZ4AK block size")
    fixed = bytearray(data)
    native = _normalizer()
    if native is not None and fixed:
        code = native(ctypes.byref(ctypes.c_ubyte.from_buffer(fixed)), len(fixed), size)
        if code:
            raise ValueError(_ERRORS[code])
    else:
        _normalize(fixed, size)
    return lz4.block.decompress(fixed, uncompressed_size=size)


def _normalize(fixed, size):
    """Reference implementation for source-only runs."""
    ip = op = 0

    def extra(position):
        length = 0
        while True:
            if position >= len(fixed):
                raise ValueError("Truncated LZ4AK length")
            value = fixed[position]
            position += 1
            length += value
            if value != 255:
                return length, position

    while ip < len(fixed):
        literal = fixed[ip] & 15
        match = fixed[ip] >> 4
        fixed[ip] = (literal << 4) | match
        ip += 1
        if literal == 15:
            length, ip = extra(ip)
            literal += length
        ip += literal
        op += literal
        if ip > len(fixed) or op > size:
            raise ValueError("Invalid LZ4AK literal")
        if op == size:
            break
        if ip + 2 > len(fixed):
            raise ValueError("Truncated LZ4AK offset")
        offset = (fixed[ip] << 8) | fixed[ip + 1]
        if offset == 0 or offset > op:
            raise ValueError("Invalid LZ4AK offset")
        fixed[ip], fixed[ip + 1] = fixed[ip + 1], fixed[ip]
        ip += 2
        if match == 15:
            length, ip = extra(ip)
            match += length
        op += match + 4
        if op > size:
            raise ValueError("Invalid LZ4AK match")
    if op != size or ip != len(fixed):
        raise ValueError("Invalid LZ4AK output size")
