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


def repair_split_edges(rgba):
    """Limit bright fringes in a premultiplied atlas with a separate mask.

    Independently block-compressed colour and coverage can disagree at a
    contour. Even RGB <= alpha can be much brighter than the adjacent fill.
    Bound only suspect transition texels with an opaque neighbour. Leave
    interior highlights and translucent regions without a reference alone.
    """
    alpha = rgba.getchannel('A')
    histogram = alpha.histogram()
    if histogram[255] == rgba.width * rgba.height or not sum(histogram[248:]):
        return rgba
    channels = rgba.split()[:3]
    # RGBa is Pillow's premultiplied mode. Decode the reference colour
    # using its own coverage, including almost-opaque compressed texels.
    reference = Image.frombytes('RGBa', rgba.size, rgba.tobytes()).convert('RGBA')
    opaque = alpha.point(lambda a: 255 if a >= 248 else 0)
    expand = ImageFilter.MaxFilter(3)
    edge = ImageChops.subtract(opaque.filter(expand), opaque)
    limits, excess = [], []
    for i, channel in enumerate(channels):
        neighbour = ImageChops.darker(reference.getchannel(i), opaque).filter(expand)
        limit = ImageChops.multiply(neighbour, alpha)
        limits.append(limit)
        excess.append(ImageChops.subtract(channel, limit))
    # A single brighter channel can be an intentional coloured line.
    lo, hi = ImageChops.darker, ImageChops.lighter
    r, g, b = excess
    majority = hi(lo(r, g), lo(hi(r, g), b))
    over = ImageChops.subtract(hi(hi(channels[0], channels[1]), channels[2]), alpha)
    suspect = lo(edge, hi(majority, over).point(lambda x: 255 if x > 5 else 0))
    fixed = [Image.composite(lo(channel, limit), channel, suspect)
             for channel, limit in zip(channels, limits)]
    return Image.merge('RGBA', (*fixed, alpha))


def reconstruct(image, size, *, premultiplied=False, split=False):
    """Interpolate on coverage-weighted channels. Cap overshoot against a
    bilinear reference so fine dark strokes do not acquire bright fringes."""
    split = split and max(image.size) <= 2048
    if split and premultiplied:
        image = repair_split_edges(image)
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
    if split and premultiplied:
        # Sharpen only solid interiors. Applying two independent nonlinear
        # filters across an edge would undo the coverage correction above.
        solid = alpha.point(lambda v: 255 if v == 255 else 0).filter(ImageFilter.MinFilter(3))
        weight = solid.resize(size, Image.Resampling.BILINEAR).point(lambda v: 255 if v == 255 else 0)
        colour = Image.composite(detail(rgb), rgb.resize(size, Image.Resampling.BILINEAR), weight)
        coverage = alpha.resize(size, Image.Resampling.BILINEAR)
        return Image.merge('RGBA', (*[ImageChops.darker(c, coverage) for c in colour.split()], coverage))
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
