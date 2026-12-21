"""On-demand part comparisons, using the original inputs before preview scaling."""
import hashlib
from pathlib import Path
from PIL import Image, ImageChops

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


def difference(a, b):
    # Include alpha and all RGB channels. A one-pixel change survives even
    # when two scaled-down previews would be indistinguishable.
    with Image.open(a) as x, Image.open(b) as y:
        if x.size != y.size:
            return {'sizes': [x.size, y.size]}
        r, g, blue, alpha = ImageChops.difference(x.convert('RGBA'), y.convert('RGBA')).split()
        delta = ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(blue, alpha))
        return {'changed': sum(delta.histogram()[1:]), 'bounds': delta.getbbox(),
                'peak': delta.getextrema()[1], 'peakTileMean': delta.reduce(12).getextrema()[1]}


def compare(a, b):
    names = sorted(set(a) | set(b))
    changed = [k for k in names if k not in a or k not in b or a[k][0] != b[k][0]]
    details = {'files': len(names), 'different': len(changed)}
    main = [k for k in names if k.endswith('.png') and not k.endswith('[alpha].png')]
    # Report the principal painting separately from its cropped "b" image.
    for key in main:
        if key not in a or key not in b:
            continue
        if key not in changed:
            if key.startswith('char_') and '__texture_' not in key and not key.endswith('b.png'):
                details['samePlate'] = True
            continue
        if 'texture' not in details:
            details.update(texture=key, **difference(a[key][1], b[key][1]))
    return details


def run(request):
    reference, *others = request['versions']
    base = inspect(reference)
    return {'success': True, 'results': [compare(base, inspect(other)) for other in others]}
