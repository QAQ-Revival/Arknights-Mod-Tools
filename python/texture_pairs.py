"""Legacy split textures. Bind within one Mod and logical bundle, never by folder order."""
import re
from pathlib import PurePosixPath

from PIL import Image

ART_MASK = re.compile(r'^(char_\d+_[a-z0-9]+)__texture_(\1_.+)$')
MASK = '[alpha].png'


def normalized(name):
    return re.sub(r"(?:\[alph[ae]\]|_alpha)(?=\.png$)", "[alpha]", name.lower().replace("#", "_").replace("@", "_")).removeprefix("illust_")


def companions(items):
    """Map colour file to (mask file, inferred). Exact page names take precedence."""
    groups = {}
    for item in items:
        if item['key'].endswith('.png'):
            file = item['file']
            group = (item.get('mod'), (item.get('bundle') or '').casefold() or file.parent)
            groups.setdefault(group, {}).setdefault(item['key'], []).append(file)
    result = {}
    for files in groups.values():
        for key, masks in files.items():
            if not key.endswith(MASK) or len(masks) != 1:
                continue
            bare = key[:-len(MASK)]
            colours = files.get(bare + '.png')
            inferred = not colours
            if inferred:
                match = ART_MASK.fullmatch(bare)
                if not match or match[2] + MASK in files:
                    continue
                colours = files.get(match[2] + '.png')
            if colours and len(colours) == 1:
                result[colours[0]] = (masks[0], inferred)
    return result


def read_rgba(file):
    with Image.open(file) as image:
        if image.width * image.height > 64 * 1024 * 1024:
            raise ValueError("Texture is too large")
        return image.convert("RGBA")


def scaled(channel, size):
    return channel if channel.size == size else channel.resize(size, Image.Resampling.BILINEAR)


def use_mask(picture, inferred):
    # Some imports kept the old material texture beside a finished RGBA painting.
    if not inferred:
        return True
    low, high = picture.getchannel('A').getextrema()
    # Block compression can leave the opaque channel one or two levels off.
    return low >= 253 or high == 0


# These two old Android exports contain the same stock dissolve pattern.
# On PC the material now references refs/fx/texture/star.ab externally. Do
# not write that shared bundle or silently drop a user's edited effect.
STOCK_STAR = 'bd997640433f7467e3ff56d2cf9f623722a85a795c04da7065fdc0e21c45295f'


def stock_effect(bundle, target, digest):
    stem = PurePosixPath(bundle).stem
    return (stem in ('[uc]nc_as2025_glazedgrace', '[uc]nc_as2025_divinereverie')
            and bundle == 'arts/ui/namecardskin/' + stem + '.ab'
            and target == stem + '__texture_star_253.png' and digest() == STOCK_STAR)
