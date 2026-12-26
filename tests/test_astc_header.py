"""A texture stored as a whole .astc file is read past the file's header."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from PIL import Image
from UnityPy.enums import TextureFormat
from UnityPy.export import Texture2DConverter
from worker import astc_file_header, texture_picture


class Texture:
    """What the reader uses of a Unity Texture2D."""
    def __init__(self, raw, size):
        self.raw, (self.m_Width, self.m_Height) = raw, size
        self.m_TextureFormat, self.m_PlatformBlob = TextureFormat.ASTC_RGBA_6x6, None
        self.object_reader = SimpleNamespace(version=(2021, 3, 39, 1), platform=13)
    def get_image_data(self):
        return self.raw
    @property
    def image(self):
        return Texture2DConverter.get_image_from_texture2d(self)


def header(size, block=(6, 6)):
    return b'\x13\xab\xa1\x5c' + bytes((*block, 1)) + size[0].to_bytes(3, 'little') + size[1].to_bytes(3, 'little') + (1).to_bytes(3, 'little')


class AstcFileHeader(unittest.TestCase):
    # Neither side is a whole number of blocks, as with most Mod atlases.
    size = (44, 26)

    def blocks(self):
        picture = Image.new('RGBA', self.size, (0, 0, 0, 0))
        # A different colour in every block column: one block out of place shows.
        for x in range(self.size[0]):
            for y in range(self.size[1]):
                picture.putpixel((x, y), (x // 6 * 30, 255 - x // 6 * 30, y // 6 * 50, 255))
        return Texture2DConverter.image_to_texture2d(picture, TextureFormat.ASTC_RGBA_6x6)[0]

    def test_picture_is_read_past_the_header(self):
        blocks = self.blocks()
        texture = Texture(blocks, self.size)
        with patch.object(texture, 'get_image_data', wraps=texture.get_image_data) as read:
            plain = texture_picture(texture).convert('RGBA')
            read.assert_called_once()
        stored_as_file = Texture(header(self.size) + blocks, self.size)
        self.assertEqual(astc_file_header(stored_as_file.raw, *self.size), 16)
        self.assertEqual(texture_picture(stored_as_file).convert('RGBA').tobytes(), plain.tobytes())
        # Read as stored, the header is a block and the picture sits one block to the right.
        shifted = stored_as_file.image.convert('RGBA')
        self.assertNotEqual(shifted.tobytes(), plain.tobytes())
        self.assertEqual(shifted.crop((6, 0, 42, 6)).tobytes(), plain.crop((0, 0, 36, 6)).tobytes())

    def test_only_a_header_of_this_texture_is_skipped(self):
        blocks = self.blocks()
        self.assertEqual(astc_file_header(blocks, *self.size), 0)
        # The same four bytes in front of another picture's size, or of too few blocks, are data.
        self.assertEqual(astc_file_header(header((48, 26)) + blocks, *self.size), 0)
        self.assertEqual(astc_file_header(header(self.size, (4, 4)) + blocks, *self.size), 0)
        self.assertEqual(astc_file_header(header(self.size) + blocks[:-16], *self.size), 0)
        self.assertEqual(astc_file_header(b'', *self.size), 0)


if __name__ == '__main__':
    unittest.main()
