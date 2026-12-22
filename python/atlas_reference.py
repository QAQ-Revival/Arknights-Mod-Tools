"""Recover unchanged Spine attachments from a denser original, never its rig.

Compare in the attachment's untrimmed UV space. Rotation, trim, packing,
padding and unused texels outside the mesh can differ between exports.
"""
from PIL import Image, ImageChops, ImageDraw, ImageFilter
import spine


def _regions(data, size):
    atlas = spine.read_atlas(data.decode('utf-8-sig'))
    if len(atlas['pages']) != 1 or not 0 < len(atlas['regions']) <= 2048:
        return {}
    page = atlas['pages'][0]
    if size != (page.get('width'), page.get('height')):
        return {}
    used = Image.new('L', size)
    result = {}
    for r in atlas['regions']:
        name = r['name']
        values = [r[k] for k in ('x', 'y', 'width', 'height', 'originalWidth', 'originalHeight', 'offsetX', 'offsetY')]
        if name in result or any(not 0 <= n <= 2048 or int(n) != n for n in values):
            return {}
        x, y, w, h, ow, oh, left, bottom = map(int, values)
        if not w or not h or left+w > ow or bottom+h > oh:
            return {}
        sw, sh = (h, w) if r['rotate'] % 180 else (w, h)
        box = (x, y, x+sw, y+sh)
        if box[2] > size[0] or box[3] > size[1] or used.crop(box).getbbox():
            return {}
        used.paste(255, box)
        result[name] = (box, r['rotate'], (ow, oh), (left, oh-bottom-h, left+w, oh-bottom))
    return result


def _meshes(data):
    model = spine.read_json_skeleton(data) if data[:1] in (b'{', b'\xef') else spine.read_skeleton(data)
    result = {}
    for skin in model['skins']:
        for items in skin['attachments'].values():
            for key, item in items.items():
                name = item.get('path', item.get('name', key))
                kind = item.get('type', 'region')
                if kind not in ('region', 'mesh'):
                    continue
                mesh = (kind, item.get('uvs', []), item.get('triangles', []))
                if result.setdefault(name, mesh) != mesh:
                    result[name] = None
    return result


def _mask(mesh, size):
    kind, uv, indices = mesh
    if kind == 'region':
        return Image.new('L', size, 255)
    if not uv or len(uv)%2 or not indices or len(indices)%3 or len(indices)>12000:
        return None
    points = [(round(x*size[0]-.5), round(y*size[1]-.5)) for x,y in zip(uv[::2],uv[1::2])]
    mask = Image.new('L', size)
    draw = ImageDraw.Draw(mask)
    for i in range(0, len(indices), 3):
        draw.polygon([points[j] for j in indices[i:i+3]], fill=255)
    return mask


def _tile(page, region):
    box, angle, size, trim = region
    tile = page.crop(box)
    if angle:
        tile = tile.rotate(-angle, expand=True)
    if tile.size == size:
        return tile
    full = Image.new(page.mode, size)
    full.paste(tile, trim)
    return full


def _difference(a, b):
    r, g, b, alpha = ImageChops.difference(a, b).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(b, alpha))


def _agreement(a, b, mask):
    # Both images contain premultiplied values in an RGBA byte container.
    # Ignore hidden padding only when both skeletons use the same UV mesh.
    n = mask.histogram()[255]
    if n < 20:
        return None
    diff = _difference(a, b)
    hist = diff.histogram(mask)
    if sum(i*v for i,v in enumerate(hist)) > 40*n or sum(hist[128:]) > .06*n:
        return None
    def smooth(image):
        padded = Image.composite(image, Image.new('RGBA', image.size), mask)
        return padded.filter(ImageFilter.BoxBlur(2))
    drift = _difference(smooth(a), smooth(b))
    if sum(i*v for i,v in enumerate(drift.histogram(mask))) > 17*n:
        return None
    # Compression along an edge alternates signs. Protect local paint
    # strokes in flat areas, and any sustained colour or silhouette change.
    flat = _difference(b.filter(ImageFilter.MaxFilter(3)), b.filter(ImageFilter.MinFilter(3)))
    edit = ImageChops.subtract(diff, flat).point(lambda x: 255 if x > 18 else 0)
    edit = ImageChops.lighter(edit, drift.point(lambda x: min(255, max(0, (x-39)*12))))
    edit = ImageChops.multiply(edit, mask).filter(ImageFilter.MaxFilter(3))
    if sum(edit.histogram(mask)[128:]) > n*.22:
        return None
    return ImageChops.invert(edit)


def _resample(im, size):
    return Image.merge('RGBA', [c.resize(size, Image.Resampling.LANCZOS) for c in im.split()])


def _visible(im, pma):
    return im if pma else Image.frombytes('RGBA', im.size, im.convert('RGBa').tobytes())


def restore(image, reference, scripts, *, matched=None):
    from quality import has_straight_alpha, reconstruct, spine_size
    source, original = (_regions(script, page.size) for script, page in zip(scripts['.atlas'], (image, reference)))
    if not source or not original or len(source.keys() & original.keys()) < .5*len(source):
        return None
    mesh, other = map(_meshes, scripts['.skel'])
    factor = min(3 if max(reference.size) > max(image.size)*2.25 else 2, 2048//max(image.size))
    pma = not has_straight_alpha(image)
    low = _visible(image, pma)
    high = _visible(reference, not has_straight_alpha(reference))
    result = None
    for name, region in source.items():
        if name not in original or not mesh.get(name) or mesh[name] != other.get(name):
            continue
        box, angle, size, trim = region
        peer = original[name]
        w,h = size
        rw,rh = peer[2]
        if (min(rw/w,rh/h) < 1.2 or abs(w*rh-h*rw) > 1.6*max(rw,rh) or
                any(s[2][0]*s[2][1] > 4*(s[0][2]-s[0][0])*(s[0][3]-s[0][1]) for s in (region,peer))):
            continue
        valid = _mask(mesh[name],size)
        if valid is None:
            continue
        target = _tile(high,peer)
        confidence = _agreement(_tile(low,region), _resample(target,size), valid)
        if confidence is None:
            continue
        if result is None:
            base = reconstruct(image, spine_size(image.size), premultiplied=pma, chibi=True)
            result = _visible(base,pma)
            if result.size != (image.width*factor,image.height*factor):
                result = _resample(result,(image.width*factor,image.height*factor))
        # The packed coordinates, scripts, draw order and animations remain
        # the Mod's. Only replace texels belonging to this one attachment.
        dest = (w*factor,h*factor)
        rect = tuple(v*factor for v in trim)
        tile = _resample(target,dest).crop(rect)
        weight = confidence.resize(dest,Image.Resampling.BILINEAR).crop(rect)
        if angle:
            tile = tile.rotate(angle, expand=True)
            weight = weight.rotate(angle, expand=True)
        result.paste(tile,tuple(v*factor for v in box),weight)
        if matched is not None:
            matched.add(name)
    if result is None:
        return None
    alpha = result.getchannel('A')
    rgb = [ImageChops.darker(c,alpha) for c in result.split()[:3]]
    return Image.merge('RGBA' if pma else 'RGBa', (*rgb,alpha)).convert('RGBA')
