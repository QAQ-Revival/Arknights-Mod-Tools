"""Generate a route-scoped reference from pristine, content-addressed AMR backups."""
import argparse
import hashlib
import json
from pathlib import Path
import re

from stock import key, pixels
from worker import bundle_records, texture_image


def fingerprints(file, bundle):
    records, _, platforms = bundle_records(file)
    if platforms != [13]:
        return
    for record in records:
        name = record['target'].replace(file.stem + '__texture_', Path(bundle).stem + '__texture_', 1)
        if record['kind'] == 'texture':
            yield key(bundle, name, pixels(texture_image(record)))
            if record.get('alphaObject') and not record.get('alphaAmbiguous') and record.get('alphaTransformCompatible', True):
                yield key(bundle, name, pixels(texture_image(record, True)))
        else:
            script = record['object'].read().m_Script
            raw = script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)
            yield key(bundle, name, hashlib.sha256(raw).hexdigest())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('backups', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    keys = set()
    # Never use the live Android install: applying a Mod also updates its manifest.
    for entry in json.loads((args.backups / 'index.json').read_text('utf-8'))['entries']:
        bundle, digest = entry['logical'], entry['md5']
        if not re.fullmatch('[0-9a-f]{32}', digest) or not bundle.startswith(('chararts/', 'skinpack/', 'arts/', 'avg/')):
            continue
        file = args.backups / (digest + '.bin')
        if hashlib.md5(file.read_bytes()).hexdigest() != digest:
            raise ValueError('Invalid backup: ' + bundle)
        keys.update(fingerprints(file, bundle))
    args.output.write_bytes(b''.join(sorted(keys)))
    print(len(keys), 'reference signatures')
