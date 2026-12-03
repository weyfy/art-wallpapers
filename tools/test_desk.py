#!/usr/bin/env python3
"""Offline checks of desk.py: python3 -I tools/test_desk.py."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import desk
import fetch
import make
from fetch import FIELDS, Skip, write_csv
import numpy as np
from PIL import Image

ROW = dict(source='Met', source_id='1', artist='Rosa Bonheur', title='The Horse Fair', year='1852–55',
           museum='The Metropolitan Museum of Art', source_url='https://example.org/1', image_url='https://example.org/1.jpg',
           licence='CC0')
ABOUT = dict(description='French painter', dates='1822–1899', epoch='Realism')


def painting(w, h, seed=1, block=40):
    """Coloured noise in soft blocks: no long straight line, no black row."""
    rng = np.random.default_rng(seed)
    small = rng.integers(70, 220, (h // block + 1, w // block + 1, 3), dtype=np.uint8)
    return Image.fromarray(small).resize((w, h), Image.Resampling.BICUBIC)


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rmart-test-desk-', dir=Path(__file__).resolve().parent)
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.multiple(make, WIDTH=make.WIDTH, HEIGHT=make.HEIGHT, PICTURE=make.PICTURE).start()
        patch.multiple(fetch, ALL=fetch.ALL, WIDE=fetch.WIDE, iiif_url=fetch.iiif_url).start()

    def save(self, image, name='a.jpg'):
        path = self.root / name
        image.save(path, quality=92)
        return path

    def test_strip_scales_with_the_height(self):
        self.assertEqual(desk.strip_height(1620), make.STRIP)
        self.assertEqual(desk.strip_height(2160), 128)
        self.assertEqual(desk.strip_height(1440), 85)

    def test_tier_takes_the_largest_size_that_needs_no_enlarging(self):
        self.assertEqual(desk.tier(4000, 2448), (3840, 2160))
        self.assertEqual(desk.tier(3839, 2448), (2560, 1440))   # one pixel short of 4K
        self.assertEqual(desk.tier(4200, 2031), (2560, 1440))   # wide: the height limits (2032 needed)
        self.assertEqual(desk.tier(4200, 2032), (3840, 2160))
        for size, words in (((2559, 1600), 'too small'), ((3000, 2600), 'shape'), ((4000, 1500), 'shape')):
            with self.assertRaisesRegex(Skip, words):
                desk.tier(*size)

    def test_trim_cuts_a_black_ground_and_leaves_a_painting_alone(self):
        image = painting(1000, 600)
        self.assertEqual(desk.trim_box(image), (0, 0, 1000, 600))
        ground = Image.new('RGB', (1100, 600), (8, 8, 8))
        ground.paste(image, (60, 0))
        self.assertEqual(desk.trim_box(ground), (60 + 11, 0, 1060 - 11, 600))  # each cut side loses 1 % more
        paper = Image.new('RGB', (1000, 700), (252, 252, 252))
        paper.paste(image, (0, 50))
        self.assertEqual(desk.trim_box(paper), (0, 50 + 18, 1000, 650 - 18))   # white ground: 2.5 % more
        dusk = np.asarray(image.convert('L'), dtype=np.float32) * np.linspace(0.02, 1, 600)[:, None]
        self.assertEqual(desk.trim_box(Image.fromarray(dusk.astype(np.uint8))), (0, 0, 1000, 600))  # dark sky, no ground
        self.assertEqual(desk.trim_box(Image.new('RGB', (800, 500), (10, 10, 10))), (0, 0, 800, 500))  # a dark painting

    def test_frame_is_cut_only_when_all_four_sides_have_one(self):
        inner = painting(3600, 2000, block=300)
        framed = Image.new('RGB', (4000, 2400), (90, 70, 30))
        framed.paste(inner, (200, 200))
        box = desk.frame_box(framed)
        self.assertIsNotNone(box)
        self.assertTrue(200 <= box[0] <= 240 and 200 <= box[1] <= 240, box)
        self.assertEqual((box[2], box[3]), (4000 - box[0], 2400 - box[1]))
        self.assertIsNone(desk.frame_box(inner))
        horizon = inner.copy()                       # a painting with one straight edge near the top: sky over sea
        horizon.paste((235, 235, 240), (0, 0, 3600, 220))
        self.assertIsNone(desk.frame_box(horizon))
        table = horizon.copy()                       # and a second one at the bottom: still no frame
        table.paste((40, 30, 20), (0, 1800, 3600, 2000))
        self.assertIsNone(desk.frame_box(table))

    def test_render_has_the_size_the_strip_and_the_caption(self):
        path = self.save(painting(4000, 2500))
        image, src, box, window, framed, seen = desk.render(path, ROW, ABOUT)
        self.assertEqual((image.size, src, box, framed, seen), ((3840, 2160), (4000, 2500), (20, 12, 3980, 2488), False, 0))
        self.assertAlmostEqual((window[2] - window[0]) / (window[3] - window[1]), 3840 / (2160 - 128), places=2)
        pixels = np.asarray(image)
        self.assertTrue((pixels[-128:, -300:] == 237).all())            # the strip, where no text is
        self.assertTrue((pixels[-128:, :1200] < 160).any())             # the caption
        self.assertFalse((pixels[:-128] == 237).all(axis=2).all(axis=1).any())  # the picture reaches the strip
        self.assertEqual((make.WIDTH, make.PICTURE), (3840, 2160 - 128))

    def test_render_takes_the_smaller_size_and_cuts_a_frame(self):
        framed = Image.new('RGB', (3400, 2100), (90, 70, 30))
        framed.paste(painting(3000, 1700, block=300), (200, 200))
        image, src, box, window, cut, _ = desk.render(self.save(framed), ROW, ABOUT)
        self.assertEqual((image.size, cut), ((2560, 1440), True))
        self.assertGreaterEqual(box[0], 200)
        self.assertLessEqual(box[2], 3200)
        with self.assertRaisesRegex(Skip, 'too small'):
            desk.render(self.save(painting(2400, 1500), 'small.jpg'), ROW, ABOUT)

    def test_arched_picture_is_skipped(self):
        arched = painting(4000, 2500)
        arched.paste((254, 254, 254), (0, 0, 200, 200))
        with self.assertRaisesRegex(Skip, 'not a rectangular picture'):
            desk.render(self.save(arched), ROW, ABOUT)

    def test_round_picture_is_skipped_and_a_dark_painting_is_not(self):
        from PIL import ImageDraw
        tondo = Image.new('RGB', (4000, 2600), (60, 45, 30))
        mask = Image.new('L', tondo.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 3999, 2599), fill=255)
        tondo.paste(painting(4000, 2600), (0, 0), mask)
        self.assertTrue(desk.round_picture(tondo))
        with self.assertRaisesRegex(Skip, 'round or oval'):
            desk.render(self.save(tondo), ROW, ABOUT)
        self.assertFalse(desk.round_picture(painting(4000, 2600)))
        night = Image.new('RGB', (4000, 2600), (20, 20, 24))          # dark all round, light in the middle
        night.paste(painting(1600, 1000), (1200, 800))
        self.assertFalse(desk.round_picture(night))

    def test_shaped_panel_on_black_ground_is_skipped(self):
        shaped = painting(4000, 2250)
        shaped.paste((0, 0, 0), (1500, 0, 2500, 600))                  # black ground between two pointed tops
        self.assertFalse(desk.plain_corner(shaped))
        with self.assertRaisesRegex(Skip, 'plain ground at an edge'):
            desk.render(self.save(shaped), ROW, ABOUT)
        self.assertFalse(desk.plain_edge(painting(3840, 2032)))

    def test_edge_sliver_is_cut_and_a_plain_painting_loses_half_a_percent(self):
        plain = painting(4000, 2400)
        self.assertEqual(desk.edge_box(plain), (20, 12, 3980, 2388))
        lipped = plain.copy()
        lipped.paste((20, 15, 10), (0, 0, 60, 2400))                   # a frame's dark lip, 1.5 % of the width
        lipped.paste((250, 240, 200), (0, 2360, 4000, 2400))           # a light canvas edge below
        left, top, right, bottom = desk.edge_box(lipped)
        self.assertTrue(60 <= left <= 110, left)
        self.assertTrue(2290 <= bottom <= 2360, bottom)
        self.assertEqual((top, right), (12, 3980))
        deep = plain.copy()
        deep.paste((20, 15, 10), (0, 0, 400, 2400))                    # 10 % is a part of the picture, not a sliver
        self.assertEqual(desk.edge_box(deep)[0], 20)

    def test_black_and_white_photograph_is_skipped(self):
        grey = painting(4000, 2400).convert('L').convert('RGB')
        with self.assertRaisesRegex(Skip, 'black-and-white photograph'):
            desk.render(self.save(grey), ROW, ABOUT)
        self.assertFalse(desk.colourless(painting(4000, 2400)))

    def test_window_moves_for_faces_and_large_faces_that_do_not_fit_skip(self):
        size, window = (4000, 3000), [0.0, 800.0, 4000.0, 2800.0]      # the cut moves up and down, 2000 high
        self.assertEqual(desk.face_window(size, window, []), window)
        head = (1000.0, 300.0, 1400.0, 900.0, 400.0)
        self.assertEqual(desk.face_window(size, window, [head]), [0.0, 300.0, 4000.0, 2300.0])
        inside = (1000.0, 1000.0, 1400.0, 1600.0, 400.0)
        self.assertEqual(desk.face_window(size, window, [inside]), window)
        low = (2000.0, 2500.0, 2300.0, 2950.0, 300.0)
        with self.assertRaisesRegex(Skip, 'faces do not fit'):
            desk.face_window(size, window, [head, low])
        small = (2000.0, 2880.0, 2060.0, 2990.0, 60.0)                 # a far figure gives way to the head
        self.assertEqual(desk.face_window(size, window, [small, head]), [0.0, 300.0, 4000.0, 2300.0])
        wide = [500.0, 0.0, 3500.0, 1500.0]                            # the cut moves sideways
        self.assertEqual(desk.face_window((4000, 1500), wide, [(3400.0, 500.0, 3700.0, 900.0, 300.0)]), [700.0, 0.0, 3700.0, 1500.0])

    def test_render_uses_the_faces_it_is_given(self):
        path = self.save(painting(4000, 3000))
        _, _, _, free, _, _ = desk.render(path, ROW, ABOUT)
        image, _, _, window, _, seen = desk.render(path, ROW, ABOUT, lambda im: [(100.0, 0.0, 500.0, 400.0, 300.0)])
        self.assertEqual((image.size, seen, window[1]), ((3840, 2160), 1, 0.0))
        self.assertGreater(free[1], 0.0)

    def test_exif_names_the_work_and_its_source(self):
        data = desk.exif(ROW)
        self.assertIn('Rosa Bonheur - The Horse Fair, 1852–55', data[0x010E])
        self.assertIn('https://example.org/1', data[0x010E])
        self.assertEqual(data[0x8298], 'Public domain (CC0)')

    def packs(self):
        fields = ['rank', 'pack', 'orient', 'file', 'artist', 'title', 'source', 'source_id']
        for pack, rows in (('pack-00', [('landscape', 'Met', '1'), ('portrait', 'Met', '2'), ('landscape', 'NGA', '7')]),
                           ('pack-01', [('landscape', 'Met', '1'), ('landscape', 'Met', '3')])):
            (self.root / 'packs' / pack).mkdir(parents=True)
            write_csv(self.root / 'packs' / pack / 'catalogue.csv',
                      [dict(orient=o, source=s, source_id=i, pack=pack) for o, s, i in rows], fields)
        return self.root / 'packs'

    def test_wanted_is_the_landscape_works_in_their_first_pack(self):
        want = desk.wanted(self.packs())
        self.assertEqual({k: v[0] for k, v in want.items()},
                         {('Met', '1'): 'pack-00', ('NGA', '7'): 'pack-00', ('Met', '3'): 'pack-01'})
        not_wanted = desk.NotWanted(want, 'Met')
        self.assertIn(('Met', '2'), not_wanted)
        self.assertNotIn(('Met', '3'), not_wanted)
        self.assertNotIn(('NGA', '99'), not_wanted)   # another museum's key is not this filter's business
        with self.assertRaises(SystemExit):
            desk.wanted(self.root / 'nothing')

    def test_list_asks_only_for_wanted_works_and_fetches_no_picture(self):
        packs = self.packs()
        asked = []

        def answer(client, url, label=None):
            asked.append(url)
            if 'objects?departmentIds' in url:
                return {'objectIDs': [1, 2, 3, 4]}
            if 'search?' in url:
                return {'objectIDs': []}
            oid = url.rsplit('/', 1)[-1]
            return dict(artistDisplayName='Painter', title='Work ' + oid, objectDate='1800', objectURL='https://example.org/' + oid,
                        primaryImage='' if oid == '3' else 'https://example.org/' + oid + '.jpg',
                        classification='Paintings', department='European Paintings', isPublicDomain=True)
        with patch.object(fetch.Client, 'json', answer), patch.object(fetch.Client, 'download', side_effect=AssertionError('no download')), \
                contextlib.redirect_stdout(io.StringIO()):
            desk.run_list(self.root / 'data', packs, 'met')
        self.assertEqual(sorted(u.rsplit('/', 1)[-1] for u in asked if '/objects/' in u), ['1', '3'])
        rows = fetch.read_csv(self.root / 'data/met/sources.csv')
        self.assertEqual([(r['source_id'], r['title']) for r in rows], [('1', 'Work 1')])
        skipped = fetch.read_csv(self.root / 'data/met/skipped.csv')
        self.assertEqual([(r['source_id'], r['reason']) for r in skipped], [('3', 'missing image_url')])

    def make_run(self, pictures):
        packs = self.packs()
        root = self.root / 'data/met'
        (root / 'metadata').mkdir(parents=True)
        rows = [{**ROW, 'source_id': i, 'title': t} for i, t in (('1', 'The Horse Fair'), ('3', 'Small Work'))]
        write_csv(root / 'sources.csv', rows, FIELDS)
        write_csv(root / 'about.csv', [dict(source='Met', source_id=r['source_id'], **ABOUT) for r in rows],
                  ['source', 'source_id', 'description', 'dates', 'epoch'])

        def download(client, url, path, **kw):
            path.parent.mkdir(parents=True, exist_ok=True)
            pictures[url].save(path, quality=90)
            return path
        with patch.object(fetch.Client, 'download', download), contextlib.redirect_stdout(io.StringIO()) as out:
            desk.run_make(self.root / 'data', packs, 'met', None, None)
        return root, out.getvalue()

    def test_make_writes_the_wallpaper_drops_the_download_and_verify_passes(self):
        root, _ = self.make_run({ROW['image_url']: painting(2700, 1600)})
        done = fetch.read_csv(root / 'catalogue.csv')
        self.assertEqual([(r['source_id'], r['pack'], r['width'], r['height']) for r in done],
                         [('1', 'pack-00', '2560', '1440'), ('3', 'pack-01', '2560', '1440')])
        self.assertEqual(done[0]['file'], 'rosa-bonheur--the-horse-fair--1852-55--the-metropolitan-museum.jpg')
        self.assertEqual(list((root / 'src').glob('*')), [])
        out = self.root / 'data/out/pack-00' / done[0]['file']
        with Image.open(out) as im:
            self.assertEqual(im.size, (2560, 1440))
            self.assertIn('The Horse Fair', im.getexif()[0x010E])
        with contextlib.redirect_stdout(io.StringIO()) as text:
            desk.run_verify(self.root / 'data')
        self.assertIn('VERIFY PASS: 2 wallpapers in 2 packs, 0 at 3840x2160, 2 at 2560x1440', text.getvalue())
        self.assertTrue((self.root / 'data/out/pack-01/SHA256SUMS').read_text().endswith(done[1]['file'] + '\n'))
        self.assertEqual(len(fetch.read_csv(self.root / 'data/out/pack-00/catalogue.csv')), 1)
        # A changed file and a stray file both fail the check.
        out.write_bytes(out.read_bytes() + b'x')
        (self.root / 'data/out/pack-01/stray.jpg').write_bytes(b'x')
        with self.assertRaisesRegex(SystemExit, 'VERIFY FAIL: 2 problems'), contextlib.redirect_stdout(io.StringIO()):
            desk.run_verify(self.root / 'data')

    def test_make_drops_and_skips_what_the_hand_list_names(self):
        root, _ = self.make_run({ROW['image_url']: painting(2700, 1600)})
        small = self.root / 'data/out/pack-01' / fetch.read_csv(root / 'catalogue.csv')[1]['file']
        self.assertTrue(small.exists())
        write_csv(self.root / 'data/exclude.csv', [dict(source='Met', source_id='3', reason='a frame shows')],
                  ['source', 'source_id', 'reason'])
        with patch.object(fetch.Client, 'download', side_effect=AssertionError('no download')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            desk.run_make(self.root / 'data', self.root / 'packs', 'met', None, None)
        self.assertFalse(small.exists())
        self.assertEqual([r['source_id'] for r in fetch.read_csv(root / 'catalogue.csv')], ['1'])
        self.assertEqual([(r['source_id'], r['reason']) for r in fetch.read_csv(root / 'skipped-make.csv')],
                         [('3', 'left out by hand: a frame shows')])
        self.assertIn('DROP pack-01', out.getvalue())

    def test_make_records_a_skip_and_goes_on(self):
        root, text = self.make_run({ROW['image_url']: painting(2000, 1200)})
        self.assertEqual(fetch.read_csv(root / 'catalogue.csv'), [])
        skipped = fetch.read_csv(root / 'skipped-make.csv')
        self.assertEqual(len(skipped), 2)
        self.assertIn('too small', skipped[0]['reason'])
        self.assertIn('MAKE COMPLETE met: 0 wallpapers, 2 skips', text)


if __name__ == '__main__':
    unittest.main()
