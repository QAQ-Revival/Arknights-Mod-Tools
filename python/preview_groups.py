"""Reversible grouping for one visible part. Never a file removal proof."""
import hashlib
from pathlib import Path
from PIL import Image, ImageChops as C
from pc_layout import checked_file
from texture_pairs import normalized, companions, read_rgba, scaled, use_mask


def _max_rgb(im):
    r, g, b = im.split()
    return C.lighter(C.lighter(r, g), b)


def _signature(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').digest()


def _sources(version, kind):
    root = Path(version['source']).resolve(strict=True)
    items = {}
    for binding in version['bindings']:
        name = normalized(binding['target'])
        if name in items:
            return None
        items[name] = checked_file(root, binding['file'])
    pairs = companions([dict(key=k, file=p, bundle='same') for k,p in items.items()])
    prefixes = dict(illustration=('char_',), dynamic=('dyn_illust_',), battle=('front_', 'back_'), base=('build_',))[kind]
    main = sorted(k for k in items if k.startswith(prefixes) and k.endswith('.png') and
                  '__texture_' not in k and not k.endswith('[alpha].png') and
                  not (kind == 'illustration' and k.endswith('b.png')))
    if not main or len(main)>2 or (kind != 'battle' and len(main)!=1):
        return None
    if any('__page' in k or '__atlas' in k for k in items):
        return None
    scripts = tuple((k, _signature(items[k])) for k in sorted(items)
                    if k.startswith(prefixes) and k.endswith(('.skel', '.atlas', '.json')))
    # Auxiliary portraits, effects and low-resolution copies are deliberately
    # retained as selectable alternatives even if the main drawing is equal.
    return (tuple(main), scripts), [(items[k],pairs.get(items[k])) for k in main]


def _page(info):
    path, pair = info
    image = read_rgba(path)
    if image.width*image.height > 32_000_000:
        raise ValueError('Oversized preview')
    if pair and use_mask(image, pair[1]):
        image.putalpha(scaled(read_rgba(pair[0]).getchannel('R'), image.size))
    return image


def _mean(hist):
    return sum(i*n for i,n in enumerate(hist))/sum(hist)


def _match(x, y, same_mask, model):
    resized = x.size != y.size
    if x.size != y.size:
        ratio = max(x.width/y.width,y.width/x.width)
        if abs(x.width*y.height-y.width*x.height)>max(x.width,y.width) or ratio > (1.55 if model else 1.15):
            return None
        if x.width>y.width:
            x,y=y,x
        y=y.resize(x.size, Image.Resampling.LANCZOS)
    if not C.difference(x,y).getbbox(alpha_only=False):
        return 'same'
    ax, ay = x.getchannel('A'), y.getchannel('A')
    alpha = C.difference(ax,ay)
    ah = alpha.histogram()
    count = x.width*x.height
    if _mean(ah)>2.6 or (0 < count-ah[0] < 32 and sum(ah[8:])):
        return None
    alpha_peak = alpha.reduce(8).getextrema()[1]
    if resized and alpha_peak > 128:
        return None
    shape = alpha_peak > 50
    if shape and (not (same_mask or resized) or model or sum(ah[96:]) > .004*count):
        return None
    cover = C.darker(ax,ay).convert('RGB')
    # Compare visible colours separately from the contour. Opposite signs
    # around a compressed stroke cancel, a local repaint stays visible.
    a,b = [C.multiply(im.convert('RGB'),cover) for im in (x,y)]
    hist = _max_rgb(C.difference(a,b)).histogram()
    peak = max(i for i,n in enumerate(hist) if n)
    mean = _mean(hist)
    # Re-encoding a detailed image can raise the mean even when the
    # signed errors cancel within every small patch. Only admit that
    # extra noise with tighter peak, coverage and local-drift limits.
    noisy = mean > 2.8
    # Resampled linework produces hard colour changes on both sides of a
    # stroke. Only call it similar when the signed drift decays at all scales.
    resampled = resized and not model and min(x.size)>=512 and mean<=7 and sum(hist[96:])<=.005*count
    if noisy and not resampled and (model or mean > 4 or peak > 145 or sum(hist[33:]) > .006*count or shape):
        return None
    if (sum(hist[33:])>(.04 if resampled else .015)*count or
            (count-hist[0]<max(32,count//500) and peak>3) or
            (peak>48 and sum(hist[33:])<=8)):
        return None
    if peak<=2 and not sum(ah[3:]):
        return 'near'
    limits = ((16,7),(32,4),(8,13),(4,34)) if noisy else ((16,8),(32,5),(8,16),(4,43))
    if resampled:
        limits = ((64,8),(32,13),(16,24),(8,50),(4,98))
    for size, limit in limits:
        if min(x.size)<size:
            return None
        for start in (0,size//2):
            # Keep only complete tiles, but include right and bottom edges.
            for dx,dy in ((start,start),) if start else ((0,0),(x.width%size,x.height%size)):
                box = (dx,dy,x.width-(x.width-dx)%size,x.height-(x.height-dy)%size)
                if box[2]<=dx or box[3]<=dy:
                    continue
                diff=C.difference(a.reduce(size,box),b.reduce(size,box))
                if max(hi for lo,hi in diff.getextrema()) > (min(2,limit) if mean<.05 else limit):
                    return None
    return 'resized' if resized else 'coverage' if shape else 'near'


def group(request):
    kind = request['kind']
    versions = request['versions']
    rows = []
    for version in versions:
        try:
            rows.append(_sources(version,kind))
        except (OSError,ValueError,KeyError):
            rows.append(None)
    groups = []
    for i,left in enumerate(rows):
        if not left:
            continue
        followers = []
        base = None
        for j in range(i+1,len(rows)):
            right = rows[j]
            if not right or left[0][0] != right[0][0]:
                continue
            try:
                if left[0] != right[0]:
                    if kind in ('base','battle'):
                        import atlas_match
                        relation = atlas_match.compare(left, right)
                        if relation:
                            followers.append({'index':j,'match':'repacked','motion':relation})
                            rows[j]=None
                    continue
                if base is None:
                    base = [_page(p) for p in left[1]]
                results = []
                for image, (_,mask), candidate in zip(base,left[1],right[1]):
                    other = candidate[1]
                    same = bool(mask and other and _signature(mask[0])==_signature(other[0]))
                    match = _match(image, _page(candidate), same, kind in ('battle','base'))
                    if match is None:
                        break
                    results.append(match)
                if len(results)==len(base):
                    followers.append({'index':j,'match':max(results, key=('same','near','resized','coverage').index)})
                    rows[j]=None
            except (OSError,ValueError,KeyError,IndexError,TypeError):
                continue
        if followers:
            groups.append({'base':i,'others':followers})
    return {'success':True,'groups':groups}
