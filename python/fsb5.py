"""Unity AudioClips as files a browser plays, without FMOD.

Unity keeps AudioClips in FMOD sample banks (FSB5). Their Vorbis sounds are bare
packets: FMOD leaves out the three Vorbis headers and names the setup header it
used only by its CRC32. The identification and comment headers are written here,
the setup header comes from vorbis_setups.bin, and the packets go into Ogg pages
with granule positions from the block sizes the setup header's modes give.

vorbis_setups.bin is the setup header table of python-fsb5 (fsb5/vorbis_headers.py,
MIT, licenses/python-fsb5-LICENSE.txt) in a compact form: gzip of
  b'VSH1', count (uint32 LE), then count times: CRC32 (uint32 LE), length (uint32 LE), header bytes.
"""
import gzip
import struct
import sys
from functools import lru_cache
from pathlib import Path

VORBIS = 15
FREQUENCIES = (0, 8000, 11000, 11025, 16000, 22050, 24000, 32000, 44100, 48000)
# FMOD encodes with blocks of 256 and 2048 samples.
SHORT_BLOCK, LONG_BLOCK = 256, 2048


@lru_cache(maxsize=1)
def setup_headers():
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    data = gzip.decompress((base / 'vorbis_setups.bin').read_bytes())
    if data[:4] != b'VSH1':
        raise ValueError('Invalid Vorbis setup table')
    count, = struct.unpack_from('<I', data, 4)
    headers, position = {}, 8
    for _ in range(count):
        crc, length = struct.unpack_from('<II', data, position)
        headers[crc] = data[position + 8:position + 8 + length]
        position += 8 + length
    return headers


class Sound:
    def __init__(self, codec, frequency, channels, samples, data, crc):
        self.codec, self.frequency, self.channels, self.samples, self.data, self.crc = codec, frequency, channels, samples, data, crc


def read_bank(data):
    """The first sound of an FSB5 bank."""
    if data[:4] != b'FSB5':
        raise ValueError('Not an FSB5 bank')
    version, count, headers_size, names_size, data_size, codec = struct.unpack_from('<6I', data, 4)
    if not count:
        raise ValueError('Empty FSB5 bank')
    position = 64 if version == 0 else 60
    raw, = struct.unpack_from('<Q', data, position)
    position += 8
    more = raw & 1
    frequency = FREQUENCIES[(raw >> 1) & 0xF] if (raw >> 1) & 0xF < len(FREQUENCIES) else 44100
    channels = ((raw >> 5) & 1) + 1
    offset = ((raw >> 6) & 0xFFFFFFF) * 16
    samples = (raw >> 34) & 0x3FFFFFFF
    crc = None
    while more:
        chunk, = struct.unpack_from('<I', data, position)
        more = chunk & 1
        size, kind = (chunk >> 1) & 0xFFFFFF, (chunk >> 25) & 0x7F
        body = position + 4
        if kind == 1:
            channels = data[body]
        elif kind == 2:
            frequency, = struct.unpack_from('<I', data, body)
        elif kind == 11:
            crc, = struct.unpack_from('<I', data, body)
        position = body + size
    start = 60 + (4 if version == 0 else 0) + headers_size + names_size
    end = start + data_size
    if count > 1:
        # The next sound's offset ends this one.
        following, = struct.unpack_from('<Q', data, position)
        end = start + ((following >> 6) & 0xFFFFFFF) * 16
    return Sound(codec, frequency, channels, samples, bytes(data[start + offset:min(end, len(data))]), crc)


class Bits:
    def __init__(self, data, start):
        self.value = int.from_bytes(data[start:], 'little')
        self.left = (len(data) - start) * 8

    def read(self, count):
        if count > self.left:
            raise ValueError('Vorbis setup header ends early')
        result = self.value & ((1 << count) - 1)
        self.value >>= count
        self.left -= count
        return result


def ilog(value):
    return value.bit_length() if value > 0 else 0


def lookup1_values(entries, dimensions):
    result = int(entries ** (1 / dimensions))
    while (result + 1) ** dimensions <= entries:
        result += 1
    while result > 0 and result ** dimensions > entries:
        result -= 1
    return result


@lru_cache(maxsize=64)
def long_modes(setup, channels):
    """Which modes of a setup header use long blocks: its codebooks, floors, residues and
    mappings are walked only to reach the mode list (Vorbis I specification, section 4.2.4)."""
    b = Bits(setup, 7)
    for _ in range(b.read(8) + 1):
        if b.read(24) != 0x564342:
            raise ValueError('Invalid Vorbis codebook')
        dimensions, entries = b.read(16), b.read(24)
        if not b.read(1):
            sparse = b.read(1)
            for _ in range(entries):
                if not sparse or b.read(1):
                    b.read(5)
        else:
            b.read(5)
            current = 0
            while current < entries:
                current += b.read(ilog(entries - current))
        lookup = b.read(4)
        if lookup in (1, 2):
            b.read(32)
            b.read(32)
            bits = b.read(4) + 1
            b.read(1)
            values = lookup1_values(entries, dimensions) if lookup == 1 else entries * dimensions
            b.read(values * bits)
        elif lookup:
            raise ValueError('Invalid Vorbis lookup type')
    for _ in range(b.read(6) + 1):
        b.read(16)
    for _ in range(b.read(6) + 1):
        kind = b.read(16)
        if kind == 0:
            b.read(8 + 16 + 16 + 6 + 8)
            b.read(8 * (b.read(4) + 1))
        elif kind == 1:
            classes = [b.read(4) for _ in range(b.read(5))]
            dimensions = {}
            for index in range(max(classes, default=-1) + 1):
                dimensions[index] = b.read(3) + 1
                subclasses = b.read(2)
                if subclasses:
                    b.read(8)
                b.read(8 * (1 << subclasses))
            b.read(2)
            bits = b.read(4)
            b.read(bits * sum(dimensions[index] for index in classes))
        else:
            raise ValueError('Invalid Vorbis floor type')
    for _ in range(b.read(6) + 1):
        b.read(16 + 24 + 24 + 24)
        classifications = b.read(6) + 1
        b.read(8)
        cascade = []
        for _ in range(classifications):
            low = b.read(3)
            cascade.append((b.read(5) if b.read(1) else 0) * 8 + low)
        b.read(8 * sum(bin(value).count('1') for value in cascade))
    for _ in range(b.read(6) + 1):
        b.read(16)
        submaps = b.read(4) + 1 if b.read(1) else 1
        if b.read(1):
            bits = ilog(channels - 1)
            b.read(2 * bits * (b.read(8) + 1))
        b.read(2)
        if submaps > 1:
            b.read(4 * channels)
        b.read(24 * submaps)
    modes = []
    for _ in range(b.read(6) + 1):
        modes.append(bool(b.read(1)))
        b.read(16 + 16 + 8)
    return modes


def ogg_crc(data):
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ OGG_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def _ogg_table():
    table = []
    for index in range(256):
        value = index << 24
        for _ in range(8):
            value = ((value << 1) ^ 0x04C11DB7 if value & 0x80000000 else value << 1) & 0xFFFFFFFF
        table.append(value)
    return table


OGG_TABLE = _ogg_table()


class OggWriter:
    def __init__(self):
        self.pages, self.sequence, self.segments, self.body, self.first, self.continued = [], 0, [], bytearray(), True, False

    def packet(self, packet, granule, ends_page=False, last=False):
        position = 0
        while True:
            if len(self.segments) == 255:
                self.flush(-1, continues=True)
            take = min(255, len(packet) - position)
            self.segments.append(take)
            self.body += packet[position:position + take]
            position += take
            if take < 255:
                break
            if position == len(packet):
                if len(self.segments) == 255:
                    self.flush(-1, continues=True)
                self.segments.append(0)
                break
        if ends_page or last or len(self.body) >= 4096:
            self.flush(granule, last=last)

    def flush(self, granule, continues=False, last=False):
        flags = (1 if self.continued else 0) | (2 if self.first else 0) | (4 if last else 0)
        header = b'OggS\x00' + bytes([flags]) + struct.pack('<qIII', granule, 1, self.sequence, 0) + bytes([len(self.segments)]) + bytes(self.segments)
        page = bytearray(header + self.body)
        page[22:26] = struct.pack('<I', ogg_crc(page))
        self.pages.append(bytes(page))
        self.sequence += 1
        self.segments, self.body, self.first, self.continued = [], bytearray(), False, continues

    def bytes(self):
        return b''.join(self.pages)


def vorbis_ogg(sound, setup):
    modes = long_modes(setup, sound.channels)
    mode_bits = ilog(len(modes) - 1)
    writer = OggWriter()
    identification = b'\x01vorbis' + struct.pack('<IBIiiiBB', 0, sound.channels, sound.frequency, 0, 0, 0, 8 | (11 << 4), 1)
    writer.packet(identification, 0, ends_page=True)
    writer.packet(b'\x03vorbis' + struct.pack('<I', 4) + b'QAQR' + struct.pack('<I', 0) + b'\x01', 0)
    writer.packet(setup, 0, ends_page=True)
    data, position, granule, previous = sound.data, 0, 0, 0
    packets = []
    while position + 2 <= len(data):
        size, = struct.unpack_from('<H', data, position)
        if not size or position + 2 + size > len(data):
            break
        packets.append(data[position + 2:position + 2 + size])
        position += 2 + size
    if not packets:
        raise ValueError('No Vorbis packets')
    for index, packet in enumerate(packets):
        mode = (packet[0] >> 1) & ((1 << mode_bits) - 1) if mode_bits else 0
        block = LONG_BLOCK if mode < len(modes) and modes[mode] else SHORT_BLOCK
        granule = granule + (block + previous) // 4 if previous else 0
        previous = block
        last = index == len(packets) - 1
        # The last page carries the true length, which trims the final block.
        writer.packet(packet, sound.samples if last and 0 < sound.samples < granule else granule, last=last)
    return writer.bytes()


def decode(data):
    """(file suffix, bytes) a browser plays, or (None, reason) for a sound left as it is."""
    sound = read_bank(data)
    if sound.codec == VORBIS:
        setup = setup_headers().get(sound.crc) if sound.crc is not None else None
        if setup is None:
            return None, 'vorbisSetup'
        return '.ogg', vorbis_ogg(sound, setup)
    return None, 'codec'
