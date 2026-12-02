"""A minimal Torappu ResourceManifest writer for tests: a 128-byte signature,
then a FlatBuffer with the bundle names and asset paths the tools read."""
import json
import struct


def manifest_bytes(bundles, assets):
    """bundles: names; assets: (path, bundle index) pairs."""
    buf = bytearray()
    def placeholder():
        buf.extend(b'\0\0\0\0')
        return len(buf) - 4
    def point(at):
        struct.pack_into('<I', buf, at, len(buf) - at)
    def table(fields):
        start = len(buf)
        buf.extend(struct.pack('<HH', 4 + 2 * len(fields), 4 + 4 * len(fields)))
        buf.extend(b''.join(struct.pack('<H', 4 + 4 * index) for index in range(len(fields))))
        while len(buf) % 4:
            buf.append(0)
        position = len(buf)
        buf.extend(struct.pack('<i', position - start))
        refs = []
        for kind, value in fields:
            if kind == 'int':
                buf.extend(struct.pack('<i', value))
            else:
                refs.append((placeholder(), value))
        return position, refs
    def string(at, value):
        point(at)
        data = value.encode('utf-8')
        buf.extend(struct.pack('<I', len(data)) + data + b'\0')
        while len(buf) % 4:
            buf.append(0)
    def vector(at, items):
        point(at)
        buf.extend(struct.pack('<I', len(items)))
        slots = [placeholder() for _ in items]
        for slot, fields in zip(slots, items):
            struct.pack_into('<I', buf, slot, 0)
            position, refs = table(fields)
            struct.pack_into('<I', buf, slot, position - slot)
            for ref, value in refs:
                string(ref, value)
    root_slot = placeholder()
    root, refs = table([('int', len(bundles)), ('ref', None), ('ref', None)])
    struct.pack_into('<I', buf, root_slot, root - root_slot)
    (bundle_ref, _), (asset_ref, _) = refs
    vector(bundle_ref, [[('ref', name)] for name in bundles])
    vector(asset_ref, [[('ref', path.rsplit('/', 1)[-1]), ('int', index), ('ref', path.rsplit('/', 1)[-1]), ('ref', path)] for path, index in assets])
    return bytes(128) + bytes(buf)


def write_root(root, version, bundles, assets, files=True):
    """A bundle root with its hot update list, resource manifest and, optionally, the bundle files."""
    root.mkdir(parents=True, exist_ok=True)
    name = '0123456789abcdef0123456789abcdef.idx'
    (root / name).write_bytes(manifest_bytes(bundles, assets))
    (root / 'hot_update_list.json').write_text(json.dumps({'versionId': version, 'manifestName': name, 'abInfos': [{'name': bundle} for bundle in bundles]}), encoding='utf-8')
    if files:
        for bundle in bundles:
            (root / bundle).parent.mkdir(parents=True, exist_ok=True)
            (root / bundle).write_bytes(b'original ' + bundle.encode())
