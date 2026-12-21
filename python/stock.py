"""Exact Android baselines. The packaged index contains digests, never user assets."""
import hashlib
import re
from functools import lru_cache
from pathlib import Path

from texture_pairs import normalized


def pixels(image):
    return f'{image.width}x{image.height}:' + hashlib.sha256(image.convert('RGBA').tobytes()).hexdigest()


def key(bundle, name, signature):
    # Keep the route: a stock image reused on another outfit is a valid Mod.
    identity = '\0'.join((bundle.casefold(), normalized(name), signature))
    return hashlib.sha256(identity.encode('utf-8')).digest()[:16]


@lru_cache(maxsize=1)
def index():
    file = Path(__file__).with_name('android_stock.bin')
    if not file.is_file():
        return frozenset()
    data = file.read_bytes()
    return frozenset(data[i:i+16] for i in range(0, len(data), 16)) if len(data) % 16 == 0 else frozenset()


def matches(bundle, name, signature):
    return key(bundle, name, signature) in index()


def part(plan):
    name = normalized(plan['resource']).split('.')[0]
    name = re.sub(r'\[alpha\]$', '', name)
    name = re.sub(r'(?:__atlas\d+)?__page\d+$|__atlas\d+$', '', name)
    if plan['bundle'].lower().startswith(('chararts/', 'skinpack/')):
        if name.startswith(('front_', 'back_', 'build_')):
            return re.sub('^(front|back)_', 'battle_', name)
        # A low-res colour plate and its own mask can be independently
        # stock even when the high-res painting was edited.
        return name.split('__texture_')[-1]
    return ''


def classify(plans, signatures):
    groups = {}
    for row in plans:
        if row.get('bundle'):
            groups.setdefault((row['bundle'], part(row)), []).append(row)
    for rows in groups.values():
        # Never drop a companion of a modified page, skeleton or atlas.
        if all(row['comparison'] == 'identical' or row['target'].casefold() in signatures for row in rows):
            for row in rows:
                if row['comparison'] != 'identical':
                    row.update(comparison='identical', androidStock=True)
