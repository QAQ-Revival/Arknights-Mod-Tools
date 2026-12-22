"""On-demand part comparisons, using the original inputs before preview scaling."""
import hashlib
from pathlib import Path
from PIL import Image, ImageChops, ImageFilter

from pc_layout import checked_file
from stock import pixels
from texture_pairs import normalized


def inspect(version):
    root = Path(version['source']).resolve(strict=True)
    result = {}
    for binding in version['bindings']:
        name = normalized(binding['target'])
        if name in result:
            raise ValueError('Ambiguous target: ' + name)
        file = checked_file(root, binding['file'])
        if name.endswith('.png'):
            with Image.open(file) as im:
                if im.is_animated or im.width * im.height > 32_000_000:
                    raise ValueError('Unsupported texture: ' + name)
                signature = pixels(im)
        else:
            with file.open('rb') as stream:
                signature = hashlib.file_digest(stream, 'sha256').hexdigest()
        result[name] = (signature, file)
    if not result:
        raise ValueError('No comparable resources')
    return result


def maximum(x, y):
    r, g, b, a = ImageChops.difference(x, y).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(b, a))


def local_peak(delta):
    # First occurrence only. The centre of a bounding box can fall between
    # two unrelated changes where the pictures are actually identical.
    value = delta.getextrema()[1]
    mask = delta.point(lambda x: 255 if x == value else 0)
    y = mask.getbbox()[1]
    return [mask.crop((0, y, mask.width, y + 1)).getbbox()[0], y]


def difference(a, b, plate=False):
    # Include alpha and all RGB channels. A one-pixel change survives even
    # when two scaled-down previews would be indistinguishable.
    with Image.open(a) as x, Image.open(b) as y:
        details = {}
        if x.size != y.size:
            details['sizes'] = [x.size, y.size]
            if abs(x.width*y.height - y.width*x.height) > max(x.width, y.width) or not 0.94 <= x.height/y.height <= 1.064:
                return details
            if x.width * x.height < y.width * y.height:
                x, y = y, x
            y = y.resize(x.size, Image.Resampling.LANCZOS)
        x, y = x.convert('RGBA'), y.convert('RGBA')
        if plate:
            x, y = (Image.frombytes('RGBA', im.size, im.convert('RGBa').tobytes()) for im in (x, y))
        delta = maximum(x, y)
        hist = delta.histogram()
        n = x.width * x.height
        changed = n - hist[0]
        peak = delta.getextrema()[1]
        details.update(changed=changed, bounds=delta.getbbox(), peak=peak, peakTileMean=delta.reduce(12).getextrema()[1])
        if not changed or n > 12_000_000:
            return details
        if changed < max(32, n // 500) and peak > 3:
            return dict(details, at=local_peak(delta))
        # Spatial coherence is more informative than the number of changed
        # pixels. These badges are diagnostic only, never a removal decision.
        mean = sum(i * count for i, count in enumerate(hist)) / n
        for size, limit in ((32, 4), (16, 7), (8, 15), (4, 42)):
            blur = ImageFilter.BoxBlur((size - 1) / 2)
            residual = maximum(x.filter(blur), y.filter(blur))
            if residual.getextrema()[1] > (2 if mean < .05 else limit):
                return dict(details, at=local_peak(residual))
        if mean <= 2.65 and peak <= 220 and sum(hist[33:]) <= n * .003:
            details['noise'] = True
        return details


def compare(a, b):
    names = sorted(set(a) | set(b))
    changed = [k for k in names if k not in a or k not in b or a[k][0] != b[k][0]]
    details = {'files': len(names), 'different': len(changed), 'changes': []}
    if not changed:
        return details
    plate = all(k.startswith('char_') and '__texture_' not in k and not k.endswith('[alpha].png') for k in names)
    # Report the principal painting separately from its cropped "b" image.
    if any(k not in changed and k.startswith('char_') and '__texture_' not in k
           and k.endswith('.png') and not k.endswith(('b.png', '[alpha].png')) for k in names):
        details['samePlate'] = True
    # Return all changed filenames. Bound full image comparisons on large
    # effect packs, but include both facings and both coverage maps for chibis.
    measured = 0
    for key in sorted(changed, key=lambda k: (not k.endswith('.png'), not k.startswith('front_'), k)):
        row = {'name': key}
        if key not in a or key not in b:
            row['only'] = 'base' if key in a else 'other'
        elif key.endswith('.png') and (not measured or (measured < 8 and key.startswith(('front_', 'back_', 'build_')))):
            metrics = difference(a[key][1], b[key][1], plate)
            if not measured:
                details.update(texture=key, **metrics)
            row.update(metrics)
            measured += 1
        details['changes'].append(row)
    return details


def run(request):
    reference, *others = request['versions']
    base = inspect(reference)
    return {'success': True, 'results': [compare(base, inspect(other)) for other in others]}
