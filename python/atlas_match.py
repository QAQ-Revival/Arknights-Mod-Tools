"""Compare single-page repacks without treating idle pose equality as motion equality."""
import math
from PIL import ImageChops
from atlas_reference import _regions, _tile
import spine


def _canonical(model):
    model.get('skeleton', {}).pop('hash', None)
    deformed = set()
    for anim in model.get('animations', {}).values():
        for skin in anim.get('deform', {}).values():
            for slot in skin.values():
                for attachment, keys in slot.items():
                    deformed.add(attachment)
                    for key in keys:
                        # Binary exporters trim different numbers of leading and trailing zeros.
                        offset = key.pop('offset', 0)
                        if not 0 <= offset <= 65536:
                            raise ValueError('Unexpected offset')
                        values = [0.0]*offset + key.get('vertices', [])
                        while values and abs(values[-1]) < .0001:
                            values.pop()
                        key['vertices'] = values
    percent = {c['target'] for c in model.get('path', []) if c.get('positionMode')=='percent'}
    for skin in model['skins']:
        for slot, items in skin['attachments'].items():
            for name, item in items.items():
                if slot in percent and item.get('type')=='path' and item.get('constantSpeed'):
                    item.pop('lengths', None)
                if item.get('type') != 'mesh':
                    continue
                ts = item['triangles']
                item['triangles'] = sorted(sorted(ts[i:i+3]) for i in range(0,len(ts),3))
                values = item['vertices']
                if len(values)==len(item['uvs']) or name in deformed:
                    continue
                # A weighted vertex is a sum of influences. Their order only
                # matters when an animation addresses them by deform offsets.
                points = []
                i = 0
                while i < len(values):
                    n = int(values[i])
                    i += 1
                    if n < 1 or i+n*4 > len(values):
                        raise ValueError('Bad weight count')
                    points.append(sorted(values[j:j+4] for j in range(i,i+n*4,4)))
                    i += n*4
                item['vertices'] = points
    return model


def _equal(a,b):
    if isinstance(a,dict):
        return isinstance(b,dict) and a.keys()==b.keys() and all(_equal(v,b[k]) for k,v in a.items())
    if isinstance(a,list):
        return isinstance(b,list) and len(a)==len(b) and all(_equal(x,y) for x,y in zip(a,b))
    if isinstance(a,float) and isinstance(b,float):
        return math.isclose(a,b,abs_tol=.0001,rel_tol=0)
    return a==b


def compare(left, right):
    """Only used for similarity, never auto-skip. Check every motion and every visible texel."""
    if left[0][0] != right[0][0]:
        return False
    relation='same'
    for (x,xmask),(y,ymask) in zip(left[1],right[1]):
        if xmask or ymask:
            return False
        if x.read_bytes()==y.read_bytes() and all(x.with_suffix(ext).read_bytes()==y.with_suffix(ext).read_bytes()
                                                  for ext in ('.skel','.atlas')):
            continue
        from PIL import Image
        from quality import has_straight_alpha
        rigs, pages, regions = [], [], []
        for path in (x,y):
            rigs.append(_canonical(spine.read_skeleton(path.with_suffix('.skel').read_bytes())))
            with Image.open(path) as im:
                if max(im.size)>2048:
                    return False
                page=im.convert('RGBA')
            pages.append(page.convert('RGBa') if has_straight_alpha(page) else page)
            regions.append(_regions(path.with_suffix('.atlas').read_bytes(),page.size))
        a,b=regions
        first,second=(rig['animations'] for rig in rigs)
        if first.keys()!=second.keys():
            side='left' if first.keys()>second.keys() else 'right' if second.keys()>first.keys() else None
            if not side or relation not in ('same',side):
                return False
            relation=side
            common=first.keys() & second.keys()
            if not common:
                return False
            for rig in rigs:
                rig['animations']={name:rig['animations'][name] for name in common}
        if not a or a.keys()!=b.keys() or not _equal(*rigs) or pages[0].mode!=pages[1].mode:
            return False
        for name in a:
            if a[name][2:]!=b[name][2:]:
                return False
            if ImageChops.difference(_tile(pages[0],a[name]),_tile(pages[1],b[name])).getbbox(alpha_only=False):
                return False
    return relation
