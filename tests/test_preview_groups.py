import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import preview_groups
import atlas_reference


class PreviewGroups(unittest.TestCase):
    def test_each_page_is_hashed_once_per_group_request(self):
        with tempfile.TemporaryDirectory() as folder:
            entries = []
            for i in range(4):
                path = Path(folder) / f'{i}.png'
                Image.new('RGBA', (64, 64), (i * 50, 0, 0, 255)).save(path)
                entries.append(dict(source=folder, bindings=[dict(file=path.name, target='char_test.png')]))
            request = dict(kind='illustration', versions=entries)
            with patch.object(preview_groups, '_signature', wraps=preview_groups._signature) as digest:
                self.assertEqual(preview_groups.group(request)['groups'], [])
                self.assertEqual(digest.call_count, len(entries))
            (Path(folder) / '1.png').write_bytes((Path(folder) / '0.png').read_bytes())
            self.assertEqual(preview_groups.group(request)['groups'], [
                dict(base=0, others=[dict(index=1, match='same')])])

    def test_mask_fringe_does_not_hide_local_repaint(self):
        a = Image.new('RGBA',(1024,1024),(90,80,60,255))
        b = Image.new('RGBA',a.size,(91,81,60,255))
        b.paste((91,81,60,170),(0,0,10,1024))
        self.assertEqual(preview_groups._match(a,b,False,False),'coverage')
        b.paste((150,96,20,255),(440,520,448,528))
        self.assertIsNone(preview_groups._match(a,b,False,False))

    def test_detailed_paintings_with_more_quantisation_noise(self):
        original = Image.new('RGBA', (256,256), (94,113,205,255))
        compressed = original.copy()
        compressed.putdata([(97 if i%2 else 91, 113, 205, 255) for i in range(256*256)])
        self.assertEqual(preview_groups._match(original,compressed,False,False), 'near')
        self.assertIsNone(preview_groups._match(original,compressed,False,True))
        compressed.paste((122,101,210,255),(125,123,135,133))
        self.assertIsNone(preview_groups._match(original,compressed,False,False))

    def test_fold_visible_colour_but_keep_tiny_repair_and_animation(self):
        with tempfile.TemporaryDirectory() as folder:
            def version(index, image, script):
                path = Path(folder)/str(index)
                path.mkdir()
                image.save(path/'dyn_illust_test.png')
                (path/'dyn_illust_test.skel').write_bytes(script)
                Image.new('RGB',(8,8),(index*60,0,0)).save(path/'dyn_portrait_test.png')
                return dict(source=str(path),bindings=[dict(file=f.name,target=f.name) for f in path.iterdir()])
            first = Image.new('RGBA',(256,256),(113,49,220,255))
            other = Image.new('RGBA',first.size,(112,50,220,255))
            edited = other.copy()
            edited.paste((128,40,50,255), (125,123,130,128))
            entries = [version(i,x,s) for i,(x,s) in enumerate(
                [(first,b'one'),(other,b'one'),(edited,b'one'),(other,b'two')])]
            self.assertEqual(preview_groups.group(dict(kind='dynamic',versions=entries))['groups'],
                             [dict(base=0,others=[dict(index=1,match='near')])])

    def test_repacked_rotation_trim_and_local_edit(self):
        import json
        def atlas(w, x, y, size, original, offset, rotate):
            text = f'page.png\nsize: {w}, {w}\npart\nrotate: {rotate}\nxy: {x}, {y}\nsize: {size}\norig: {original}\noffset: {offset}\n'
            return text.encode()
        lo = atlas(96,1,5,'40, 50','40, 50','0, 0',90)
        hi = atlas(288,70,40,'114, 144','120, 150','3, 3',0)
        rig = json.dumps(dict(skeleton={'spine':'3.8.99'},bones=[dict(name='root')], slots=[],
            skins=[dict(name='default',attachments=dict(slot=dict(part={'type':'region'})))],animations={})).encode()
        ref = Image.new('RGBA',(288,288))
        part = Image.new('RGBA',(114,144),'navy')
        draw = ImageDraw.Draw(part)
        for x in range(10,95,3):
            draw.line([(x,6),(x,60)],fill='white')
        ref.paste(part,(70,40))
        small = Image.new('RGBA',(96,96))
        grid = Image.new('RGBA',(120,150))
        grid.paste(part,(3,3))
        thumb = grid.resize((40,50),Image.Resampling.LANCZOS)
        thumb.paste((254,100,0,255),(20,35,23,38))
        small.paste(thumb.rotate(90,expand=True),(1,5))
        used=set()
        scripts={'.atlas':(lo,hi),'.skel':(rig,rig)}
        result = atlas_reference.restore(small,ref,scripts,matched=used)
        self.assertEqual(used,{'part'})
        self.assertEqual(result.size,(288,288))
        restored = result.crop((3,15,153,135)).rotate(-90,expand=True)
        self.assertEqual(restored.getpixel((13,20)),(255,255,255,255))
        self.assertEqual(restored.getpixel((14,20)),(0,0,128,255))
        self.assertGreater(restored.getpixel((64,109))[0],210)
        self.assertIsNone(atlas_reference.restore(Image.new('RGBA',small.size,'red'),ref,scripts))
        self.assertIsNone(atlas_reference.restore(small,ref,{**scripts,'.atlas':(lo+lo[lo.index(b'part'):],hi)}))
