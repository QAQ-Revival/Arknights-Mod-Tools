"""Bounded spatial reconstruction for colour textures, never masks or data maps in isolation."""
import ctypes
import re
import sys
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageChops, ImageFilter


def bundle_quality(settings, path):
    """Return only the switches capable of affecting this particular AB."""
    logical = path.lower()
    operator = re.search(r'char_\d+_[a-z0-9]+', logical)
    if settings.get('enabled') is False or (operator and operator[0] in settings.get('disabledOperators', ())):
        return False
    exclusions = []
    for key in settings.get('disabledParts', ()):
        owner, _, part = key.partition('::')
        if owner != logical:
            continue
        if not part or logical.startswith('arts/dynchars/'):
            return False
        exclusions.append(part)
    return sorted(exclusions) or True


def page_enabled(rule, target):
    if isinstance(rule, bool):
        return rule
    name = re.sub(r'\.(?:png|atlas|skel|json)$', '', target.lower())
    name = re.sub(r'(?:\[alph[ae]\]|_alpha)$', '', name)
    name = re.sub(r'(?:__atlas\d+)?__page\d+$|__atlas\d+$', '', name)
    name = name.split('__texture_')[-1]
    role = 'illustration'
    model = re.match(r'^(front|back|build)_(.+)$', name)
    if model:
        role = 'base' if model[1] == 'build' else 'battle'
        name = model[2]
    else:
        name = re.sub(r'^(?:sp_)?illust_', '', name)
        name = re.sub(r'_spb?$|(?<=\d)b$', '', name)
    def token(text):
        return text.replace('#', '_').replace('@', '_')
    for item in rule:
        kind, _, outfit = item.partition('::')
        if kind != role:
            continue
        # Default models sometimes reuse the internal name of another
        # operator. Their owning chararts AB still determines the switch.
        if model and re.fullmatch(r'char_\d+_[a-z0-9]+', outfit):
            return False
        if token(outfit) == token(name):
            return False
    return True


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
    if rgba.mode == 'RGBA' and 0 < min(rgba.size) and max(rgba.size) <= 2048 and (kernels := _pixel_kernels()):
        data = ctypes.create_string_buffer(rgba.tobytes(), rgba.width * rgba.height * 4)
        kernels[1](data, *rgba.size)
        return Image.frombuffer('RGBA', rgba.size, data, 'raw', 'RGBA', 0, 1)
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


@lru_cache(maxsize=1)
def _spine_library():
    if getattr(sys, 'frozen', False):
        dll = Path(sys._MEIPASS) / 'SpineScale.dll'
    else:
        dll = Path(__file__).resolve().parents[1] / 'build/native/SpineScale.dll'
        if not dll.is_file():
            return None  # Source-only tests without the native build.
    return ctypes.CDLL(str(dll))


@lru_cache(maxsize=1)
def _pixel_kernels():
    dll = _spine_library()
    if not dll or not hasattr(dll, 'count_page_alpha') or not hasattr(dll, 'repair_page_edges'):
        return None
    count = dll.count_page_alpha
    count.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint64)]
    count.restype = None
    repair = dll.repair_page_edges
    repair.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    repair.restype = None
    return count, repair


@lru_cache(maxsize=1)
def _spine_kernel():
    dll = _spine_library()
    if not dll:
        return None
    func = dll.scale_page
    func.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    func.restype = ctypes.c_int
    return func


def reconstruct(image, size, *, premultiplied=False, split=False, chibi=False):
    """Interpolate on coverage-weighted channels. Cap overshoot against a
    bilinear reference so fine dark strokes do not acquire bright fringes."""
    split = split and max(image.size) <= 2048
    if split and premultiplied:
        image = repair_split_edges(image)
    if image.size == size:
        return image
    rgba = image if image.mode == 'RGBA' else image.convert('RGBA')
    if (chibi or split) and size == spine_size(rgba.size) and (kernel := _spine_kernel()):
        dest = ctypes.create_string_buffer(size[0]*size[1]*4)
        if not kernel(rgba.tobytes(), dest, *rgba.size, int(premultiplied)):
            raise ValueError('Sprite page reconstruction failed')
        return Image.frombuffer('RGBA', size, dest, 'raw', 'RGBA', 0, 1)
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


def can_reference(size, other):
    """A reference must provide finer texels on the same normalised grid."""
    w, h = size
    x, y = other
    return (64 <= min(w, h) and max(w, h) <= 1024 and max(x, y) <= 2048 and x > w and y > h
            and abs(x*h - y*w) <= 2*max(x, y))


def pc_page(image, texture, logical, name, scripts):
    """Use whole-page correspondence only when both original scripts match."""
    size = texture.m_Width, texture.m_Height
    if not (64 <= min(image.size) and max(image.size) <= 1024 and max(size) <= 2048
            and all(y>x for x,y in zip(image.size, size))):
        return None
    from worker import texture_picture
    import stock
    reference = texture_picture(texture).convert('RGBA')
    if any(src != ref for src, ref in scripts.values()):
        import atlas_reference
        try:
            return atlas_reference.restore(image, reference, scripts)
        except (ValueError, KeyError, IndexError, UnicodeError, TypeError, OverflowError):
            return None
    pristine = stock.matches(logical, name, stock.pixels(image))
    return guided_page(image, reference, not has_straight_alpha(image), pristine)


def guided_page(image, reference, premultiplied, pristine=False):
    """Use a verified high-resolution counterpart for unchanged data. When
    the Mod differs, preserve its colour and transfer only the missing high
    frequencies, excluding changed neighbourhoods and incompatible layouts."""
    if not can_reference(image.size, reference.size) or has_straight_alpha(reference) == premultiplied:
        return None
    if pristine:
        return reference
    def visible(im):
        return im if premultiplied else Image.frombytes('RGBA', im.size, im.convert('RGBa').tobytes())
    def resize(im, size):
        return Image.merge('RGBA', [channel.resize(size, Image.Resampling.LANCZOS) for channel in im.split()])
    original = visible(reference)
    src = visible(image)
    reduced = resize(original, src.size)
    # Compare before sharpening to avoid injecting the original contours
    # into a moved or redrawn attachment. Protect both sides of each edit.
    diff = ImageChops.difference(src, reduced)
    planes = diff.split()
    delta = ImageChops.lighter(ImageChops.lighter(*planes[:2]), ImageChops.lighter(*planes[2:]))
    if sum(delta.histogram()[44:]) > src.width * src.height * .08:
        return None
    region = delta.filter(ImageFilter.BoxBlur(1)).point(lambda d: min(255, max(0, (d - 8)*14)))
    edits = ImageChops.lighter(region, delta.point(lambda d: 255 if d >= 44 else 0))
    protected = edits.filter(ImageFilter.MaxFilter(5)).resize(original.size, Image.Resampling.BILINEAR)
    # Bound the detail residual, never blend the PC colours into the Mod.
    base = visible(reconstruct(image, original.size, premultiplied=premultiplied))
    high = ImageChops.subtract(original, resize(reduced, original.size), offset=128)
    high = high.point([max(100, min(156, v)) for v in range(256)] * 4)
    detailed = ImageChops.add(base, high, offset=-128)
    result = Image.composite(base, detailed, protected)
    a = result.getchannel('A')
    result = Image.merge('RGBA' if premultiplied else 'RGBa',
                         (*[ImageChops.darker(c, a) for c in result.split()[:3]], a))
    return result.convert('RGBA')


def has_straight_alpha(picture):
    """Whether a page keeps colour in its transparent texels (straight alpha) or is premultiplied.
    The materials do not tell: most say premultiplied, yet the game's base chibis, dynamic
    illustrations and some battle chibis are straight. Measured on the game's own pages, the
    texels a premultiplied page leaves fully transparent are black (at most 0.07% carry colour
    above 8, compression noise), those of a straight page are not (16% to 99%)."""
    # Apply both thresholds to the entire page. Only the temporary channels
    # and masks are local to a strip, including on multi-page illustrations.
    transparent = coloured = samples = over = 0
    rows = max(1, (256 * 1024) // max(1, picture.width))
    kernels = _pixel_kernels() if picture.mode == 'RGBA' else None
    if kernels:
        counts = (ctypes.c_uint64 * 4)()
    for top in range(0, picture.height, rows):
        bottom = min(top + rows, picture.height)
        strip = picture if rows >= picture.height else picture.crop((0, top, picture.width, bottom))
        if kernels:
            kernels[0](strip.tobytes(), strip.width * strip.height, counts)
            transparent, coloured, samples, over = counts
            if coloured > (transparent + (picture.height - bottom) * picture.width) // 100:
                return True
            continue
        r, g, b, a = strip.split()
        hist = a.histogram()
        partial = sum(hist[17:240])
        if not hist[0] and not partial:
            continue
        brightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
        if hist[0]:
            transparent += hist[0]
            mask = a.point(lambda value: 255 if value == 0 else 0)
            coloured += sum(brightest.histogram(mask=mask)[9:])
            # Even if every remaining pixel is transparent black, the
            # full-page ratio can no longer fall below the threshold.
            if coloured > (transparent + (picture.height - bottom) * picture.width) // 100:
                return True
        # Some exporters clear all transparent pixels. Check the edges too:
        # in PMA RGB cannot exceed alpha, apart from compression noise.
        if partial:
            samples += partial
            mask = a.point(lambda value: 255 if 17 <= value <= 239 else 0)
            over += sum(ImageChops.subtract(brightest, a).histogram(mask=mask)[17:])
    return coloured > transparent // 100 or (samples >= 50 and over * 25 >= samples)
