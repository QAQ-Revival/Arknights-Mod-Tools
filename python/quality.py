"""Bounded spatial reconstruction for colour textures, never masks or data maps in isolation."""
from PIL import Image, ImageChops, ImageFilter


def spine_size(size):
    # A page refers to logical units in the atlas. Limit the physical page
    # independently, avoiding a 4x allocation for already detailed artwork.
    w, h = size
    if min(w, h) >= 64 and max(w, h) <= 768:
        return w * 2, h * 2
    return size


def art_size(size, original=None):
    w, h = size
    if min(w, h) < 128 or max(w, h) > 1536:
        return size
    if original:
        # The PC Sprite carries its own rectangle and pivot in native pixels.
        # Do not resize a crop or a deliberately higher resolution replacement.
        x, y = original
        if x > w and y > h and max(x, y) <= 4096 and abs(x * h - w * y) <= max(x, y):
            return original
    elif max(size) <= 1024:
        return w * 2, h * 2
    return size


def reconstruct(image, size, *, premultiplied=False):
    """Interpolate on coverage-weighted channels. Cap overshoot against a
    bilinear reference so fine dark strokes do not acquire bright fringes."""
    if image.size == size:
        return image
    rgba = image.convert('RGBA')
    rgb = rgba.convert('RGB') if premultiplied else Image.merge('RGB', rgba.convert('RGBa').split()[:3])
    alpha = rgba.getchannel('A')
    def detail(channel):
        smooth = channel.resize(size, Image.Resampling.BILINEAR)
        sharp = channel.resize(size, Image.Resampling.LANCZOS).filter(
            ImageFilter.UnsharpMask(radius=1.2, percent=45, threshold=3))
        # Constrain overshoot even around thin strokes. ImageChops runs
        # these bounded operations in native code, outside the UI process.
        upper = ImageChops.add(smooth, smooth, scale=2, offset=22)
        lower = ImageChops.add(smooth, smooth, scale=2, offset=-22)
        return ImageChops.lighter(lower, ImageChops.darker(upper, sharp))
    colour = detail(rgb)
    if alpha.getextrema() == (255, 255):
        return colour.convert('RGBA')
    coverage = detail(alpha)
    channels = [ImageChops.darker(c, coverage) for c in colour.split()]
    result = Image.merge('RGBA' if premultiplied else 'RGBa', (*channels, coverage))
    return result.convert('RGBA')


def has_straight_alpha(picture):
    """Whether a page keeps colour in its transparent texels (straight alpha) or is premultiplied.
    The materials do not tell: most say premultiplied, yet the game's base chibis, dynamic
    illustrations and some battle chibis are straight. Measured on the game's own pages, the
    texels a premultiplied page leaves fully transparent are black (at most 0.07% carry colour
    above 8, compression noise), those of a straight page are not (16% to 99%)."""
    r, g, b, a = picture.split()
    transparent = a.point(lambda value: 255 if value == 0 else 0)
    brightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    coloured = brightest.point(lambda value: 255 if value > 8 else 0)
    count = ImageChops.multiply(transparent, coloured).histogram()[255]
    if count > transparent.histogram()[255] // 100:
        return True
    # Some exporters clear all fully transparent pixels on a straight-alpha
    # page. Test the actual edges too: in PMA, RGB cannot exceed alpha.
    # Ignore near-zero/opaque pixels and allow compression error as in AMR.
    partial = a.point(lambda value: 255 if 17 <= value <= 239 else 0)
    samples = partial.histogram()[255]
    if samples < 50:
        return False
    excess = ImageChops.subtract(brightest, a)
    over = sum(ImageChops.multiply(partial, excess).histogram()[17:])
    return over * 25 >= samples
