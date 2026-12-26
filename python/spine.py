"""Spine 3.8 skeletons and atlases, read into plain data for the preview.

A binary skeleton becomes the structure of Spine's JSON export (3.8), so the
manager renders a .skel and a .json skeleton alike. Written from the export
format, not from a Spine runtime. Every count is checked against what is left
of the input: the files come from Mods.
"""
import json
import math
import re
import struct

TRANSFORM_MODES = ('normal', 'onlyTranslation', 'noRotationOrReflection', 'noScale', 'noScaleOrReflection')
BLEND_MODES = ('normal', 'additive', 'multiply', 'screen')
POSITION_MODES = ('fixed', 'percent')
SPACING_MODES = ('length', 'fixed', 'percent')
ROTATE_MODES = ('tangent', 'chain', 'chainScale')
ATTACHMENT_TYPES = ('region', 'boundingbox', 'mesh', 'linkedmesh', 'path', 'point', 'clipping')
MAX_SKELETON = 64 * 1024 * 1024


class Reader:
    def __init__(self, data):
        self.data = bytes(data)
        self.position = 0

    def take(self, size):
        end = self.position + size
        if size < 0 or end > len(self.data):
            raise ValueError('Spine skeleton ends early')
        value = self.data[self.position:end]
        self.position = end
        return value

    def byte(self):
        at = self.position
        if at >= len(self.data):
            raise ValueError('Spine skeleton ends early')
        self.position = at + 1
        return self.data[at]

    def signed_byte(self):
        value = self.byte()
        return value - 256 if value > 127 else value

    def boolean(self):
        return self.byte() != 0

    def short(self):
        return struct.unpack('>h', self.take(2))[0]

    def int(self):
        return struct.unpack('>i', self.take(4))[0]

    def float(self):
        at = self.position
        if at + 4 > len(self.data):
            raise ValueError('Spine skeleton ends early')
        value = struct.unpack_from('>f', self.data, at)[0]
        self.position = at + 4
        # A rounded time can move a stepped key to the next rendered frame.
        # Preserve the float32 exactly through the renderer's JSON decoder.
        return value if math.isfinite(value) else 0.0

    def floats(self, count):
        """Read contiguous UV, vertex and deformation keys without slicing per value."""
        end = self.position + count * 4
        if count < 0 or end > len(self.data):
            raise ValueError('Spine skeleton ends early')
        if count <= 4096:
            block = struct.unpack_from(f'>{count}f', self.data, self.position)
            self.position = end
            return [v if math.isfinite(v) else 0.0 for v in block]
        # Bound the unpacker's temporary tuple for large or untrusted meshes.
        values = []
        while self.position < end:
            values.extend(self.floats(min(4096, (end - self.position) // 4)))
        return values

    def varint(self, positive=True):
        value = self.byte()
        result = value & 0x7F
        if value & 0x80:
            for shift in (7, 14, 21, 28):
                value = self.byte()
                result |= (value & 0x7F) << shift
                if not value & 0x80:
                    break
            result &= 0xFFFFFFFF
        if not positive:
            return (result >> 1) ^ -(result & 1)
        return result - (1 << 32) if result & 0x80000000 else result

    def count(self, unit=1):
        value = self.varint()
        if value < 0 or value * unit > len(self.data) - self.position:
            raise ValueError('Invalid count in Spine skeleton')
        return value

    def string(self):
        # The prefix includes one extra unit to distinguish null from an
        # empty string. Only the payload needs to fit before end-of-file.
        size = self.varint()
        if size == 0:
            return None
        return self.take(size - 1).decode('utf-8', 'replace')

    def color(self):
        return self.take(4).hex()


def deform_length(attachment):
    """How many values a deform key of this attachment holds: two per vertex, or
    two per bone influence of a weighted one."""
    values = attachment['vertices']
    count = attachment.get('vertexCount', len(attachment.get('uvs', ())) // 2)
    if len(values) == count * 2:
        return len(values)
    influences, i = 0, 0
    while i < len(values):
        influences += values[i]
        i += 1 + values[i] * 4
    return influences * 2


def _index(items, value, what):
    if not 0 <= value < len(items):
        raise ValueError(f'Invalid {what} reference in Spine skeleton')
    return items[value]


def read_skeleton(data):
    """A binary Spine 3.8 skeleton as Spine JSON data."""
    if len(data) > MAX_SKELETON:
        raise ValueError('Spine skeleton is too large')
    r = Reader(data)
    hash_value = r.string()
    version = r.string() or ''
    if not version.startswith('3.8'):
        raise ValueError(f'Unsupported Spine version {version or "?"}')
    skeleton = {'hash': hash_value, 'spine': version, 'x': r.float(), 'y': r.float(), 'width': r.float(), 'height': r.float()}
    nonessential = r.boolean()
    if nonessential:
        skeleton['fps'] = r.float()
        r.string()
        r.string()
    strings = [r.string() for _ in range(r.count())]

    def ref():
        index = r.varint()
        return None if index == 0 else _index(strings, index - 1, 'string')

    bones = []
    for i in range(r.count()):
        bone = {'name': r.string()}
        if i:
            bone['parent'] = _index(bones, r.varint(), 'bone')['name']
        for key in ('rotation', 'x', 'y', 'scaleX', 'scaleY', 'shearX', 'shearY', 'length'):
            bone[key] = r.float()
        bone['transform'] = _index(TRANSFORM_MODES, r.varint(), 'transform mode')
        bone['skin'] = r.boolean()
        if nonessential:
            r.int()
        bones.append(bone)
    slots = []
    for _ in range(r.count()):
        slot = {'name': r.string(), 'bone': _index(bones, r.varint(), 'bone')['name'], 'color': r.color()}
        dark = r.take(4)
        if dark != b'\xff\xff\xff\xff':
            slot['dark'] = dark[1:].hex()
        attachment = ref()
        if attachment is not None:
            slot['attachment'] = attachment
        slot['blend'] = _index(BLEND_MODES, r.varint(), 'blend mode')
        slots.append(slot)

    def bone_names():
        return [_index(bones, r.varint(), 'bone')['name'] for _ in range(r.count())]

    ik = []
    for _ in range(r.count()):
        item = {'name': r.string(), 'order': r.varint(), 'skin': r.boolean(), 'bones': bone_names(), 'target': _index(bones, r.varint(), 'bone')['name']}
        item.update(mix=r.float(), softness=r.float(), bendPositive=r.signed_byte() >= 0, compress=r.boolean(), stretch=r.boolean(), uniform=r.boolean())
        ik.append(item)
    transform = []
    for _ in range(r.count()):
        item = {'name': r.string(), 'order': r.varint(), 'skin': r.boolean(), 'bones': bone_names(), 'target': _index(bones, r.varint(), 'bone')['name']}
        item.update(local=r.boolean(), relative=r.boolean())
        for key in ('rotation', 'x', 'y', 'scaleX', 'scaleY', 'shearY', 'rotateMix', 'translateMix', 'scaleMix', 'shearMix'):
            item[key] = r.float()
        transform.append(item)
    paths = []
    for _ in range(r.count()):
        item = {'name': r.string(), 'order': r.varint(), 'skin': r.boolean(), 'bones': bone_names(), 'target': _index(slots, r.varint(), 'slot')['name']}
        item.update(positionMode=_index(POSITION_MODES, r.varint(), 'position mode'), spacingMode=_index(SPACING_MODES, r.varint(), 'spacing mode'), rotateMode=_index(ROTATE_MODES, r.varint(), 'rotate mode'))
        for key in ('rotation', 'position', 'spacing', 'rotateMix', 'translateMix'):
            item[key] = r.float()
        paths.append(item)

    floats = r.floats

    def vertices(count):
        if not r.boolean():
            return floats(count * 2)
        values = []
        for _ in range(count):
            bone_count = r.count(13)
            values.append(bone_count)
            for _ in range(bone_count):
                bone = r.varint()
                _index(bones, bone, 'bone')
                values.append(bone)
                values.extend(floats(3))
        return values

    def shorts():
        count = r.count(2)
        # Triangle indexes are unsigned. Leave no unbounded tuple beside the result.
        values = []
        while count:
            length = min(count, 4096)
            values.extend(struct.unpack_from(f'>{length}H', r.data, r.position))
            r.position += 2 * length
            count -= length
        return values

    def attachment(slot_index, key):
        name = ref() or key
        kind = _index(ATTACHMENT_TYPES, r.byte(), 'attachment type')
        item = {'type': kind}
        if name != key:
            item['name'] = name
        if kind == 'region':
            path = ref()
            if path is not None:
                item['path'] = path
            for field in ('rotation', 'x', 'y', 'scaleX', 'scaleY', 'width', 'height'):
                item[field] = r.float()
            item['color'] = r.color()
        elif kind == 'boundingbox':
            count = r.count()
            item.update(vertexCount=count, vertices=vertices(count))
            if nonessential:
                r.int()
        elif kind == 'mesh':
            path = ref()
            if path is not None:
                item['path'] = path
            item['color'] = r.color()
            count = r.count(8)
            item['uvs'] = floats(count * 2)
            item['triangles'] = shorts()
            item['vertices'] = vertices(count)
            item['hull'] = r.varint()
            if nonessential:
                shorts()
                item['width'] = r.float()
                item['height'] = r.float()
        elif kind == 'linkedmesh':
            path = ref()
            if path is not None:
                item['path'] = path
            item['color'] = r.color()
            skin = ref()
            if skin is not None:
                item['skin'] = skin
            item['parent'] = ref()
            item['deform'] = r.boolean()
            if nonessential:
                item['width'] = r.float()
                item['height'] = r.float()
        elif kind == 'path':
            item['closed'] = r.boolean()
            item['constantSpeed'] = r.boolean()
            count = r.count()
            item.update(vertexCount=count, vertices=vertices(count), lengths=floats(count // 3))
            if nonessential:
                r.int()
        elif kind == 'point':
            item.update(rotation=r.float(), x=r.float(), y=r.float())
            if nonessential:
                r.int()
        else:
            item['end'] = _index(slots, r.varint(), 'slot')['name']
            count = r.count()
            item.update(vertexCount=count, vertices=vertices(count))
            if nonessential:
                r.int()
        return item

    def skin(default):
        if default:
            slot_count = r.count()
            if not slot_count:
                return None
            data = {'name': 'default'}
        else:
            data = {'name': ref()}
            for key, items in (('bones', bones), ('ik', ik), ('transform', transform), ('path', paths)):
                names = [_index(items, r.varint(), key)['name'] for _ in range(r.count())]
                if names:
                    data[key] = names
            slot_count = r.count()
        attachments = {}
        for _ in range(slot_count):
            slot_index = r.varint()
            slot = _index(slots, slot_index, 'slot')['name']
            for _ in range(r.count()):
                key = ref()
                attachments.setdefault(slot, {})[key] = attachment(slot_index, key)
        data['attachments'] = attachments
        return data

    skins = []
    default = skin(True)
    if default:
        skins.append(default)
    for _ in range(r.count()):
        skins.append(skin(False))

    events = {}
    event_list = []
    for _ in range(r.count()):
        name = ref()
        event = {'int': r.varint(False), 'float': r.float(), 'string': r.string()}
        audio = r.string()
        if audio is not None:
            event.update(audio=audio, volume=r.float(), balance=r.float())
        events[name] = event
        event_list.append((name, event))

    def curve(frame, last):
        if last:
            return frame
        kind = r.byte()
        if kind == 1:
            frame['curve'] = 'stepped'
        elif kind == 2:
            frame['curve'] = floats(4)
        return frame

    def frames(read):
        count = r.count()
        return [curve(read(), i == count - 1) for i in range(count)]

    def bone_frames(rotation):
        # Rotation keys are time/angle, other bone keys are time/x/y.
        count = r.count()
        size, fmt = (8, '>ff') if rotation else (12, '>fff')
        result = []
        for index in range(count):
            at = r.position
            if at + size > len(r.data):
                raise ValueError('Spine skeleton ends early')
            values = struct.unpack_from(fmt, r.data, at)
            r.position = at + size
            key = {'time': values[0] if math.isfinite(values[0]) else 0.0}
            key['angle' if rotation else 'x'] = values[1] if math.isfinite(values[1]) else 0.0
            if not rotation:
                key['y'] = values[2] if math.isfinite(values[2]) else 0.0
            result.append(curve(key, index == count - 1))
        return result

    def find_attachment(skin_data, slot, key):
        found = skin_data['attachments'].get(slot, {}).get(key)
        if found is None:
            raise ValueError('Deform timeline names a missing attachment')
        while found['type'] == 'linkedmesh':
            parent_skin = next((item for item in skins if item['name'] == found.get('skin', 'default')), None)
            found = parent_skin and parent_skin['attachments'].get(slot, {}).get(found['parent'])
            if found is None:
                raise ValueError('Linked mesh names a missing parent')
        return found

    animations = {}
    for _ in range(r.count()):
        name = r.string()
        animation = {}
        slot_timelines = {}
        for _ in range(r.count()):
            slot = _index(slots, r.varint(), 'slot')['name']
            timelines = slot_timelines.setdefault(slot, {})
            for _ in range(r.count()):
                kind = r.byte()
                if kind == 0:
                    timelines['attachment'] = [{'time': r.float(), 'name': ref()} for _ in range(r.count())]
                elif kind == 1:
                    timelines['color'] = frames(lambda: {'time': r.float(), 'color': r.color()})
                elif kind == 2:
                    timelines['twoColor'] = frames(lambda: {'time': r.float(), 'light': r.color(), 'dark': r.take(4)[1:].hex()})
                else:
                    raise ValueError('Unknown slot timeline in Spine skeleton')
        if slot_timelines:
            animation['slots'] = slot_timelines
        bone_timelines = {}
        for _ in range(r.count()):
            bone = _index(bones, r.varint(), 'bone')['name']
            timelines = bone_timelines.setdefault(bone, {})
            for _ in range(r.count()):
                kind = r.byte()
                if kind == 0:
                    timelines['rotate'] = bone_frames(True)
                elif kind in (1, 2, 3):
                    timelines[('translate', 'scale', 'shear')[kind - 1]] = bone_frames(False)
                else:
                    raise ValueError('Unknown bone timeline in Spine skeleton')
        if bone_timelines:
            animation['bones'] = bone_timelines
        ik_timelines = {}
        for _ in range(r.count()):
            item = _index(ik, r.varint(), 'IK constraint')['name']
            ik_timelines[item] = frames(lambda: {'time': r.float(), 'mix': r.float(), 'softness': r.float(), 'bendPositive': r.signed_byte() >= 0, 'compress': r.boolean(), 'stretch': r.boolean()})
        if ik_timelines:
            animation['ik'] = ik_timelines
        transform_timelines = {}
        for _ in range(r.count()):
            item = _index(transform, r.varint(), 'transform constraint')['name']
            transform_timelines[item] = frames(lambda: {'time': r.float(), 'rotateMix': r.float(), 'translateMix': r.float(), 'scaleMix': r.float(), 'shearMix': r.float()})
        if transform_timelines:
            animation['transform'] = transform_timelines
        path_timelines = {}
        for _ in range(r.count()):
            item = _index(paths, r.varint(), 'path constraint')['name']
            timelines = path_timelines.setdefault(item, {})
            for _ in range(r.count()):
                kind = r.byte()
                if kind == 0:
                    timelines['position'] = frames(lambda: {'time': r.float(), 'position': r.float()})
                elif kind == 1:
                    timelines['spacing'] = frames(lambda: {'time': r.float(), 'spacing': r.float()})
                elif kind == 2:
                    timelines['mix'] = frames(lambda: {'time': r.float(), 'rotateMix': r.float(), 'translateMix': r.float()})
                else:
                    raise ValueError('Unknown path timeline in Spine skeleton')
        if path_timelines:
            animation['path'] = path_timelines
        deform = {}
        for _ in range(r.count()):
            skin_data = _index(skins, r.varint(), 'skin')
            for _ in range(r.count()):
                slot = _index(slots, r.varint(), 'slot')['name']
                for _ in range(r.count()):
                    key = ref()
                    target = find_attachment(skin_data, slot, key)
                    length = deform_length(target)

                    def deform_frame():
                        frame = {'time': r.float()}
                        end = r.count()
                        if end:
                            start = r.varint()
                            if start < 0 or start + end > length:
                                raise ValueError('Deform frame exceeds its attachment')
                            frame['offset'] = start
                            frame['vertices'] = floats(end)
                        return frame
                    deform.setdefault(skin_data['name'], {}).setdefault(slot, {})[key] = frames(deform_frame)
        if deform:
            animation['deform'] = deform
        draw_order = []
        for _ in range(r.count()):
            frame = {'time': r.float()}
            offsets = []
            for _ in range(r.count()):
                offsets.append({'slot': _index(slots, r.varint(), 'slot')['name'], 'offset': r.varint()})
            if offsets:
                frame['offsets'] = offsets
            draw_order.append(frame)
        if draw_order:
            animation['drawOrder'] = draw_order
        event_frames = []
        for _ in range(r.count()):
            time = r.float()
            event_name, event_data = _index(event_list, r.varint(), 'event')
            frame = {'time': time, 'name': event_name, 'int': r.varint(False), 'float': r.float()}
            if r.boolean():
                frame['string'] = r.string()
            if event_data.get('audio') is not None:
                frame['volume'] = r.float()
                frame['balance'] = r.float()
            event_frames.append(frame)
        if event_frames:
            animation['events'] = event_frames
        animations[name] = animation
    if r.position != len(r.data):
        raise ValueError('Spine skeleton has trailing data')
    result = {'skeleton': skeleton, 'bones': bones, 'slots': slots, 'skins': skins, 'animations': animations}
    for key, items in (('ik', ik), ('transform', transform), ('path', paths)):
        if items:
            result[key] = items
    if events:
        result['events'] = events
    return result


def _numbers(value, count):
    parts = [part.strip() for part in value.split(',')]
    if len(parts) != count:
        raise ValueError('Invalid atlas entry')
    return [float(part) for part in parts]


def read_atlas(text):
    """A libGDX texture atlas (Spine 3.8 or 4.x layout) as pages and regions."""
    pages, regions = [], []
    page = region = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            page = region = None
            continue
        if ':' not in line:
            name = line.strip()
            if page is None:
                page = {'name': name}
                pages.append(page)
                if len(pages) > 64:
                    raise ValueError('Too many atlas pages')
            else:
                region = {'name': name, 'page': len(pages) - 1, 'rotate': 0, 'index': -1}
                regions.append(region)
                if len(regions) > 65536:
                    raise ValueError('Too many atlas regions')
            continue
        key, value = (part.strip() for part in line.split(':', 1))
        if page is None:
            raise ValueError('Invalid atlas entry')
        if region is None:
            if key == 'size':
                page['width'], page['height'] = _numbers(value, 2)
            continue
        if key == 'rotate':
            # true is a quarter turn; a number of degrees is kept to a multiple of 90 in 0..270 (-90 is 270).
            region['rotate'] = 90 if value == 'true' else 0 if value == 'false' else int(round(float(value) / 90)) % 4 * 90
        elif key == 'xy':
            region['x'], region['y'] = _numbers(value, 2)
        elif key == 'size':
            region['width'], region['height'] = _numbers(value, 2)
        elif key == 'bounds':
            region['x'], region['y'], region['width'], region['height'] = _numbers(value, 4)
        elif key == 'orig':
            region['originalWidth'], region['originalHeight'] = _numbers(value, 2)
        elif key == 'offset':
            region['offsetX'], region['offsetY'] = _numbers(value, 2)
        elif key == 'offsets':
            region['offsetX'], region['offsetY'], region['originalWidth'], region['originalHeight'] = _numbers(value, 4)
        elif key == 'index':
            region['index'] = int(float(value))
    for item in regions:
        if 'x' not in item or 'width' not in item:
            raise ValueError('Atlas region without bounds: ' + item['name'][:80])
        item.setdefault('originalWidth', item['width'])
        item.setdefault('originalHeight', item['height'])
        item.setdefault('offsetX', 0)
        item.setdefault('offsetY', 0)
    return {'pages': pages, 'regions': regions}


def read_json_skeleton(data):
    """A Spine JSON skeleton, checked to be one and of version 3.8."""
    if len(data) > MAX_SKELETON:
        raise ValueError('Spine skeleton is too large')
    value = json.loads(bytes(data).decode('utf-8-sig'))
    version = str(value.get('skeleton', {}).get('spine', '')) if isinstance(value, dict) else ''
    if not version.startswith('3.8') or not isinstance(value.get('bones'), list):
        raise ValueError(f'Unsupported Spine version {version or "?"}')
    return value


def is_binary_skeleton(data):
    """Whether bytes start like a binary Spine 3.x skeleton (hash then version)."""
    try:
        r = Reader(data[:256])
        r.string()
        return re.fullmatch(r'3\.\d+\.\d+', r.string() or '') is not None
    except ValueError:
        return False
