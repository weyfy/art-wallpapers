#!/usr/bin/env python3
"""Desktop wallpapers (16:9) from the paintings of the sleep-screen packs, with the same two-line caption.

    python3 -I tools/desk.py list DATA --packs PACKS --source met|nga|rijks|cleveland
    python3 -I tools/about.py DATA/met DATA/nga DATA/rijks DATA/cleveland
    python3 -I tools/desk.py make DATA --packs PACKS --source met --faces yunet.onnx [--limit N]
    python3 -I tools/desk.py verify DATA

PACKS holds pack-NN/catalogue.csv of the sleep screens: only those works are taken, each in its pack.
list asks the museum for each work's record (no picture) and writes DATA/<source>/sources.csv; about.py then
finds caption line 2. make takes one picture at a time: download, cut the photograph's black or white ground
and a photographed frame, crop to 16:9 on the part with most detail (make.py's edge energy) without cutting a
face, write DATA/out/pack-NN/<name>.jpg, delete the download. Each side also loses 0.5 %, or up to 5 % where
a straight line runs along it (the canvas edge, a frame's lip). Arched, round and torn pictures and
black-and-white photographs are skipped. So the disk holds the wallpapers and one download, never the 35 GB
of museum files.

A wallpaper is 3840x2160 when the museum's file has those pixels after the crop, else 2560x1440, else the work
is skipped: nothing is enlarged. Only paintings wider than high (1.2 to 2.6) are taken; the crop then keeps at
least 63 % of the painting. The caption strip is the sleep screens' one, scaled with the height.
The four sources can run side by side (one process each, own folder, own 1 request/second pace).
make stops when the disk has less than 6 GB free; a second run goes on where the first stopped.
DATA/exclude.csv (source, source_id, reason) names works to leave out by hand; make also drops them when made.
verify reads every wallpaper again and writes DATA/out/pack-NN/catalogue.csv and SHA256SUMS.
Faces: OpenCV's YuNet finds them (pip install opencv-python-headless; the model, 233 KB, MIT:
https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx,
sha256 8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4). It only moves the cut. A work whose
large faces do not fit the cut is skipped. --no-faces cuts by detail alone.
Talks only to the museums' public APIs (fetch.py's allowlist). Run as `python3 -I`.
"""
import argparse
import hashlib
import io
import json
import math
import shutil
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch
import make
from fetch import FIELDS, LICENCES, Skip, clean, filename, identity, key, read_csv, source_path, transient, write_csv

# (width, height) of a wallpaper, best first. The caption strip is 96 px on the tablet's 1620 px.
TIERS = [(3840, 2160), (2560, 1440)]
RATIO = (1.2, 2.6)          # accepted painting shape, width / height, after the trim
QUALITY = 95                # JPEG, no chroma subsampling
FREE = 6_000_000_000        # make stops when the disk has less free
SOURCES = {'met': 'Met', 'nga': 'NGA', 'rijks': 'Rijksmuseum', 'cleveland': 'Cleveland'}
CATALOGUE = ['pack', 'file', 'width', 'height', 'artist', 'title', 'year', 'museum', 'source', 'source_id',
             'source_url', 'licence', 'src_width', 'src_height', 'trim', 'frame_cut', 'faces', 'crop_window', 'sha256']


def scale(height):
    return height / 1620


def strip_height(height):
    return round(make.STRIP * scale(height))


def desk_iiif(service, w, h):
    """The museum's file up to 4200 px wide: a 3840 px picture needs that much after the trim."""
    if min(w, h) <= 0:
        raise Skip('invalid IIIF dimensions')
    return service.rstrip('/') + f'/full/{min(w, 4200)},/0/default.jpg'


def wanted(packs):
    """(source, source_id) -> (pack, place in the pack) from the sleep screens' catalogues: the works that
    are a landscape screen there; first pack wins."""
    out = {}
    for path in sorted(Path(packs).glob('pack-*/catalogue.csv')):
        for place, row in enumerate(read_csv(path)):
            if row.get('orient', 'landscape') == 'landscape':
                out.setdefault((row['source'], row['source_id']), (path.parent.name, place))
    if not out:
        raise SystemExit(f'No pack-NN/catalogue.csv under {packs}')
    return out


class NotWanted:
    """fetch.py's walkers skip a record whose key is `in batch.rejected` before they ask the museum for it."""

    def __init__(self, want, source):
        self.want, self.source, self.seen = want, source, set()

    def __contains__(self, k):
        return k in self.seen or (k[0] == self.source and k not in self.want)

    def add(self, k):
        self.seen.add(k)


class Listing:
    """What fetch.py's walkers need of a Batch; accept() keeps the record and fetches no picture."""

    def __init__(self, root, want, source):
        self.root, self.want, self.source = root, want, source
        (root / 'metadata').mkdir(parents=True, exist_ok=True)
        (root / 'src').mkdir(exist_ok=True)
        self.client = fetch.Client(root)
        self.rows = read_csv(root / 'sources.csv')
        self.skipped = [r for r in read_csv(root / 'skipped.csv') if not transient(r['reason'])]
        self.keys = {key(r) for r in self.rows}
        self.identities = {identity(r) for r in self.rows}
        self.rejected = NotWanted(want, source)
        for r in self.skipped:
            self.rejected.add(key(r))
        self.changes = 0

    def count(self, source):
        return len(self.rows) if source == self.source else 0

    def accept(self, row):
        if key(row) in self.keys or key(row) in self.rejected:
            return False
        try:
            if not row.get('artist'):
                row['artist'] = 'Unknown artist'
            for field in ('title', 'year', 'museum', 'source_url', 'image_url'):
                if not row.get(field):
                    raise Skip('missing ' + field)
            if row.get('licence') not in LICENCES:
                raise Skip('licence not accepted')
        except Skip as e:
            self.reject(row, str(e))
            return False
        self.rows.append(row)
        self.keys.add(key(row))
        self.identities.add(identity(row))
        self.changed()
        print(f"LIST {len(self.rows):4d} {row['source']}: {row['artist']} — {row['title']}", flush=True)
        return True

    def reject(self, row, reason):
        if key(row) not in self.rejected:
            self.skipped.append({**row, 'reason': reason})
            self.rejected.add(key(row))
            self.changed()
        print(f"SKIP {row['source']} {row.get('title', row['source_id'])}: {reason}", flush=True)

    def changed(self):
        self.changes += 1
        if self.changes >= 25:
            self.save()

    def save(self):
        self.changes = 0
        write_csv(self.root / 'sources.csv', self.rows)
        write_csv(self.root / 'skipped.csv', self.skipped, FIELDS + ['reason'])


def run_list(data, packs, source):
    want = wanted(packs)
    fetch.ALL = fetch.WIDE = True
    fetch.iiif_url = desk_iiif
    batch = Listing(data / source, want, SOURCES[source])
    mine = sum(1 for k in want if k[0] == SOURCES[source])
    try:
        {'met': lambda: fetch.met(batch, math.inf), 'nga': lambda: fetch.nga(batch, math.inf, {}),
         'rijks': lambda: fetch.rijks(batch, math.inf, {}), 'cleveland': lambda: fetch.cleveland(batch, math.inf)}[source]()
    finally:
        batch.save()
    print(f'LIST COMPLETE {source}: {len(batch.rows)} of {mine} wanted works, {len(batch.skipped)} skips. Run about.py next.', flush=True)


def trim_box(image):
    """Cut the plain ground a museum photographs an unframed picture on: black (canvas) or white (paper).
    A side that had one loses 1 % more (black) or 2.5 % more (white, torn paper edges): there the edge shows.
    Returns (left, top, right, bottom); the painting itself is not judged."""
    grey = np.asarray(image.convert('L'), dtype=np.uint8)
    h, w = grey.shape

    def run(lines):
        n, kind = 0, None
        for line in lines:
            m = line.mean()
            k = ('black' if m < 12 and np.percentile(line, 95) < 48 else
                 'white' if m > 240 and np.percentile(line, 5) > 215 else None)
            if k is None or (kind and k != kind):
                break
            kind, n = k, n + 1
        if n < 3:
            return 0, 0
        after = lines[min(len(lines) - 1, n + max(3, len(lines) // 300))].mean()
        if kind == 'black' and after < 20:
            return 0, 0  # a dark painting that grows lighter, no ground
        return n, 0.01 if kind == 'black' else 0.025
    (left, il), (right, ir), (top, it), (bottom, ib) = run(grey.T), run(grey.T[::-1]), run(grey), run(grey[::-1])
    if left + right >= w * 0.5 or top + bottom >= h * 0.5:
        return 0, 0, w, h  # a dark or pale painting, not a ground
    return (left + round(w * il), top + round(h * it), w - right - round(w * ir), h - bottom - round(h * ib))


def plain_corner(image):
    """True when a corner is plain ground: an arched or torn picture, not a rectangle."""
    grey = np.asarray(image.convert('L'), dtype=np.float32)
    h, w = grey.shape
    a, b = max(8, h // 50), max(8, w // 50)
    for patch in (grey[:a, :b], grey[:a, -b:], grey[-a:, :b], grey[-a:, -b:]):
        if patch.std() < 4 and (patch.mean() > 235 or patch.mean() < 8):
            return True
    return False


def plain_edge(picture):
    """True when the cut picture has plain black or white ground at an edge: a shaped panel on the photographer's
    ground. Painted darks are never that even."""
    grey = np.asarray(picture.convert('L'), dtype=np.float32)
    h, w = grey.shape
    a, b = max(8, h // 40), max(8, w // 40)
    bands = [grey[:a], grey[-a:], grey[:, :b].T, grey[:, -b:].T]
    for band in bands:
        step = b if band.shape[0] == a else a
        for x in range(0, band.shape[1] - step + 1, step):
            patch = band[:, x:x + step]
            mean = patch.mean()
            if (mean < 8 or mean > 247) and patch.std() < 1.5:
                return True
    return False


def round_picture(image):
    """True for a round or oval picture in a rectangle: the four corners are one plain ground (two patches along
    each diagonal, all flat and alike) while the picture reaches the middle of at least three sides."""
    w, h = image.size
    s = 512 / max(w, h)
    grey = np.asarray(image.convert('L').resize((max(8, round(w * s)), max(8, round(h * s))), Image.Resampling.BILINEAR),
                      dtype=np.float32)
    h, w = grey.shape
    a, b = max(4, round(h * 0.035)), max(4, round(w * 0.035))

    def at(fx, fy):
        y, x = round(fy * (h - a)), round(fx * (w - b))
        patch = grey[y:y + a, x:x + b]
        return float(patch.mean()), float(patch.std())

    corners = [at(x, y) for x in (0, 1) for y in (0, 1)] + [at(x, y) for x in (0.07, 0.93) for y in (0.07, 0.93)]
    means = [m for m, _ in corners]
    if max(sd for _, sd in corners) >= 12 or max(means) - min(means) >= 25:
        return False
    ground = float(np.median(means))
    sides = [at(0.5, 0), at(0.5, 1), at(0, 0.5), at(1, 0.5)]
    return sum(1 for m, sd in sides if abs(m - ground) > 18 or sd > 15) >= 3


def frame_box(image, band=0.16):
    """The picture inside a photographed frame, or None. A frame shows as a long straight edge near each of the
    four borders, at about the same distance. One or two such edges (a table's edge, a wall) are the painting."""
    w, h = image.size
    s = 1024 / max(w, h)
    grey = np.asarray(image.convert('L').resize((round(w * s), round(h * s)), Image.Resampling.BILINEAR), dtype=np.int16)
    found = []
    for a in (grey, grey[::-1], grey.T, grey.T[::-1]):  # top, bottom, left, right
        n = a.shape[0]
        strength = np.median(np.abs(np.diff(a, axis=0)), axis=1)  # an edge along more than half the side
        limit = max(3, int(n * band))
        inner = np.median(strength[limit:n - limit])
        lines = np.flatnonzero(strength[:limit] >= max(10, 6 * inner + 4))
        found.append((int(lines[-1]) + 1) / s if len(lines) else 0)
    if min(found) < 0.015 * min(w, h) or max(found) > 2 * min(found):
        return None
    cut = round(max(found) + 0.004 * max(w, h))  # the same on all sides, past the frame's shadow
    return cut, cut, w - cut, h - cut


def edge_box(image, band=0.05, least=0.005, spans=(0.001, 0.002, 0.004)):
    """Cut the sliver a museum photograph often shows at a side: the canvas edge, the frame's lip or its shadow.
    Each side loses 0.5 %. Where a straight line runs along a side within 5 % of it (the same step of
    brightness in 85 % of the side's length), the side is cut just past the deepest such line. A painted line
    that close to the edge goes too: that costs 5 % of the painting at most."""
    w, h = image.size
    s = min(1.0, 2048 / max(w, h))
    grey = np.asarray(image.convert('L').resize((max(64, round(w * s)), max(64, round(h * s))), Image.Resampling.BILINEAR),
                      dtype=np.float32)
    cuts = []
    for a, full in ((grey, w), (grey[:, ::-1], w), (grey.T, h), (grey.T[:, ::-1], h)):  # left, right, top, bottom
        depth = max(8, round(a.shape[1] * band))
        line = 0
        for k in spans:  # a sharp line and a soft one
            k = max(1, round(a.shape[1] * k))
            profile = np.stack([part[:, :depth + 2 * k].mean(axis=0) for part in np.array_split(a, 24, axis=0)])
            step = profile[:, 2 * k:] - profile[:, :-2 * k]
            share = np.maximum((step > 5).mean(axis=0), (step < -5).mean(axis=0))
            lines = np.flatnonzero(share >= 0.85)
            if len(lines):
                line = max(line, (int(lines[-1]) + 2 * k) / s + 0.003 * full)
        cuts.append(round(max(least * full, line)))
    left, right, top, bottom = cuts
    return left, top, w - right, h - bottom


def colourless(image):
    """True for a black-and-white photograph of a painting: the three channels are the same."""
    a = np.asarray(image.resize((256, 256), Image.Resampling.BILINEAR), dtype=np.int16)
    return float(np.abs(a[..., 0] - a[..., 1]).mean()) < 1 and float(np.abs(a[..., 1] - a[..., 2]).mean()) < 1


def find_faces(image, model):
    """Faces in a painting: (left, top, right, bottom, face height), the box widened for hair and chin.
    YuNet (OpenCV) on a copy 1280 px long; it only chooses where the cut goes and changes no pixel."""
    import cv2
    w, h = image.size
    s = 1280 / max(w, h)
    small = cv2.cvtColor(np.asarray(image.resize((round(w * s), round(h * s)), Image.Resampling.BILINEAR)), cv2.COLOR_RGB2BGR)
    detector = cv2.FaceDetectorYN.create(str(model), '', (small.shape[1], small.shape[0]), 0.7, 0.3, 50)
    found = detector.detect(small)[1]
    out = []
    for f in found if found is not None else []:
        x, y, fw, fh = (float(v) / s for v in f[:4])
        out.append((max(0.0, x - 0.2 * fw), max(0.0, y - 0.5 * fh), min(w, x + 1.2 * fw), min(h, y + 1.25 * fh), fh))
    return out


def face_window(size, window, faces, must=0.05):
    """make.py's window, moved as little as needed so that it cuts no face. Largest faces first; a small face
    that does not fit any more is let go, a large one (5 % of the short side or more) skips the work."""
    w, h = size
    left, top, right, bottom = window
    cw, ch = right - left, bottom - top
    if not faces or (w - cw < 1 and h - ch < 1):
        return window
    across = w - cw >= 1  # the window moves sideways, else up and down
    span, low, high = (cw, 0.0, w - cw) if across else (ch, 0.0, h - ch)
    for f in sorted(faces, key=lambda f: -f[4]):
        a, b = (f[0], f[2]) if across else (f[1], f[3])
        lo, hi = max(low, b - span), min(high, a)
        if lo <= hi:
            low, high = lo, hi
        elif f[4] >= must * min(w, h):
            raise Skip('the faces do not fit a 16:9 cut')
    start = min(max(left if across else top, low), high)
    return [round(v, 6) for v in ((start, 0.0, start + cw, float(h)) if across else (0.0, start, float(w), start + ch))]


def tier(w, h):
    """The largest wallpaper size whose picture area the painting fills without enlarging."""
    if not RATIO[0] <= w / h <= RATIO[1]:
        raise Skip(f'painting shape {w / h:.2f} outside {RATIO[0]:g} to {RATIO[1]:g} ({w}x{h})')
    for width, height in TIERS:
        picture = height - strip_height(height)
        ratio = width / picture
        cw, ch = (h * ratio, h) if w / h >= ratio else (w, w / ratio)
        if cw >= width and ch >= picture:
            return width, height
    raise Skip(f'museum file too small for {TIERS[-1][0]}x{TIERS[-1][1]} ({w}x{h})')


def to_srgb(original):
    icc = original.info.get('icc_profile')
    image = ImageOps.exif_transpose(original)
    if not icc:
        return image.convert('RGB')
    try:
        if image.mode not in ('RGB', 'CMYK', 'L'):
            image = image.convert('RGB')
        return ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(icc)), make.SRGB, outputMode='RGB')
    except (ImageCms.PyCMSError, OSError, ValueError) as e:
        raise Skip(f'invalid embedded colour profile: {e}') from e


def render(path, row, about, faces=None):
    """The wallpaper as an image, plus source size, trim box, crop window (in trimmed pixels), frame cut or not,
    faces found. faces: a function from the trimmed picture to find_faces' list, or None."""
    try:
        with Image.open(path) as original:
            original.load()
            image = to_srgb(original)
    except (ValueError, OSError, Image.DecompressionBombError) as e:
        raise Skip(f'invalid or oversized image: {e}') from e
    src = image.size
    if colourless(image):
        raise Skip('a black-and-white photograph of the painting')
    box = trim_box(image)
    image = image.crop(box)
    frame = frame_box(image)
    if frame:
        image = image.crop(frame)
        box = (box[0] + frame[0], box[1] + frame[1], box[0] + frame[2], box[1] + frame[3])
    if plain_corner(image):
        raise Skip('not a rectangular picture: plain ground in a corner')
    if round_picture(image):
        raise Skip('not a rectangular picture: round or oval')
    edge = edge_box(image)
    image = image.crop(edge)
    box = (box[0] + edge[0], box[1] + edge[1], box[0] + edge[2], box[1] + edge[3])
    width, height = tier(*image.size)
    k, strip = scale(height), strip_height(height)
    picture = height - strip
    margin = round(18 * k)
    # make.py's crop and caption code reads these module values.
    make.WIDTH, make.PICTURE = width, picture
    seen = faces(image) if faces else []
    window = face_window(image.size, make.crop_window(image), seen)
    output = Image.new('RGB', (width, height), '#ededed')
    output.paste(image.resize((width, picture), Image.Resampling.LANCZOS, box=tuple(window)), (0, 0))
    if plain_edge(output.crop((0, 0, width, picture))):
        raise Skip('not a rectangular picture: plain ground at an edge of the cut')
    draw = ImageDraw.Draw(output)
    font, small = ImageFont.truetype(make.FONT, round(make.LINE1 * k)), ImageFont.truetype(make.FONT, round(make.LINE2 * k))
    make.WIDTH = width - 2 * margin + 36  # caption_lines and second_line keep 36 px free
    lines = [(line, font) for line in make.caption_lines(row, draw, font)]
    extra = make.second_line(about, draw, small)
    make.WIDTH = width
    if extra:
        lines.append((extra, small))
    gap = round(2 * k)
    heights = [sum(f.getmetrics()) for _, f in lines]
    total = sum(heights) + gap * (len(lines) - 1)
    if total > strip:
        raise Skip('caption does not fit the strip')
    y = picture + (strip - total) // 2
    for (line, f), h in zip(lines, heights):
        draw.text((margin, y), line, font=f, fill='#7a7a7a', anchor='la')
        y += h + gap
    return output, src, box, window, bool(frame), len(seen)


def exif(row):
    data = Image.Exif()
    data[0x010E] = f"{row['artist']} - {row['title']}, {row['year']} - {row['museum']}. {row['source_url']}"[:900]
    data[0x013B] = row['artist'][:200]
    data[0x8298] = 'Public domain (' + row['licence'] + ')'
    return data


def run_make(data, packs, source, limit, model):
    want = wanted(packs)
    faces = (lambda image: find_faces(image, model)) if model else None
    root = data / source
    rows = read_csv(root / 'sources.csv')
    about = {(r['source'], r['source_id']): r for r in read_csv(root / 'about.csv')}
    if not rows or len(about) < len(rows):
        raise SystemExit(f'{root}: run `desk.py list` and about.py first ({len(rows)} sources, {len(about)} about rows)')
    done = read_csv(root / 'catalogue.csv')
    skipped = [r for r in read_csv(root / 'skipped-make.csv') if not transient(r['reason'])]
    by_hand = {(r['source'], r['source_id']): r['reason'] for r in read_csv(data / 'exclude.csv')}
    for r in [r for r in done if key(r) in by_hand]:
        (data / 'out' / r['pack'] / r['file']).unlink(missing_ok=True)
        done.remove(r)
        print(f"DROP {r['pack']} {r['file']}: {by_hand[key(r)]}", flush=True)
    settled = {key(r) for r in done} | {key(r) for r in skipped}
    names = {r['file'] for r in done}
    client = fetch.Client(root)
    made = 0

    def save():
        write_csv(root / 'catalogue.csv', done, CATALOGUE)
        write_csv(root / 'skipped-make.csv', skipped, FIELDS + ['reason'])
    try:
        for row in rows:
            if key(row) in settled:
                continue
            if limit is not None and made >= limit:
                break
            if shutil.disk_usage(data).free < FREE:
                save()
                raise SystemExit(f'STOP: less than {FREE / 1e9:g} GB free under {data}; make room and run again')
            path = source_path(root, row)
            try:
                if key(row) in by_hand:
                    raise Skip(f'left out by hand: {by_hand[key(row)]}')
                if row.get('src_width') and row.get('src_height') and source != 'cleveland':
                    # IIIF sources: the full file's size is known before the download.
                    w, h = int(row['src_width']), int(row['src_height'])
                    if w < TIERS[-1][0] or not RATIO[0] * 0.9 <= w / h <= RATIO[1] * 1.1:
                        raise Skip(f'not a wide painting or too small before download ({w}x{h})')
                client.download(row['image_url'], path)
                image, src, box, window, framed, seen = render(path, row, about[key(row)], faces)
                name = Path(filename(row)).with_suffix('.jpg').name
                if name in names:
                    parts = Path(name).stem.split('--')
                    parts[1] = parts[1][:34] + '-' + hashlib.sha256('|'.join(key(row)).encode()).hexdigest()[:8]
                    name = '--'.join(parts) + '.jpg'
                pack = want[key(row)][0]
                out = data / 'out' / pack / name
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix('.part')
                image.save(tmp, 'JPEG', quality=QUALITY, subsampling=0, optimize=True, exif=exif(row))
                tmp.replace(out)
                done.append({**row, 'pack': pack, 'file': name, 'width': image.width, 'height': image.height,
                             'src_width': src[0], 'src_height': src[1], 'trim': json.dumps(box, separators=(',', ':')), 'frame_cut': 'yes' if framed else '', 'faces': seen if faces else '',
                             'crop_window': json.dumps(window, separators=(',', ':')),
                             'sha256': hashlib.sha256(out.read_bytes()).hexdigest()})
                names.add(name)
                made += 1
                print(f"MAKE {len(done):4d} {pack} {image.width}x{image.height} {name}", flush=True)
            except Skip as e:
                skipped.append({**row, 'reason': str(e)})
                print(f"SKIP {row['source']} {row['title']}: {e}", flush=True)
            finally:
                if path.exists():
                    client.bytes -= path.stat().st_size
                    path.unlink()
            settled.add(key(row))
            if (len(done) + len(skipped)) % 25 == 0:
                save()
    finally:
        save()
    print(f'MAKE {"PAUSED" if limit is not None and made >= limit else "COMPLETE"} {source}: {len(done)} wallpapers, {len(skipped)} skips.', flush=True)


def run_verify(data):
    """Every wallpaper once more: opens, has a tier's size and its recorded digest; no file without a row."""
    rows = [r for s in SOURCES for r in read_csv(data / s / 'catalogue.csv')]
    errors, packs = [], {}
    for r in rows:
        path = data / 'out' / r['pack'] / r['file']
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() != r['sha256']:
                raise ValueError('digest differs')
            with Image.open(path) as im:
                im.load()
                if im.size not in TIERS or im.size != (int(r['width']), int(r['height'])) or im.mode != 'RGB':
                    raise ValueError(f'size or mode {im.size} {im.mode}')
                strip = np.asarray(im.crop((im.width - 8, im.height - 8, im.width, im.height)), dtype=np.int16)
                if np.abs(strip - 237).max() > 6:
                    raise ValueError('no caption strip at the bottom')
        except (OSError, ValueError) as e:
            errors.append(f'{path}: {e}')
            continue
        packs.setdefault(r['pack'], []).append(r)
    listed = {(r['pack'], r['file']) for r in rows}
    for path in sorted((data / 'out').glob('pack-*/*')):
        if path.suffix == '.jpg' and (path.parent.name, path.name) not in listed:
            errors.append(f'{path}: no catalogue row')
    if len(listed) != len(rows):
        errors.append('two rows share a file name')
    if errors:
        print('\n'.join(errors[:40]))
        raise SystemExit(f'VERIFY FAIL: {len(errors)} problems')
    for pack, items in sorted(packs.items()):
        items.sort(key=lambda r: r['file'])
        write_csv(data / 'out' / pack / 'catalogue.csv', items, CATALOGUE)
        (data / 'out' / pack / 'SHA256SUMS').write_text(''.join(f"{r['sha256']}  {r['file']}\n" for r in items))
    big = sum(1 for r in rows if int(r['width']) == TIERS[0][0])
    size = sum((data / 'out' / r['pack'] / r['file']).stat().st_size for r in rows)
    print(f'VERIFY PASS: {len(rows)} wallpapers in {len(packs)} packs, {big} at {TIERS[0][0]}x{TIERS[0][1]}, '
          f'{len(rows) - big} at {TIERS[1][0]}x{TIERS[1][1]}, {size / 1e9:.2f} GB')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('step', choices=['list', 'make', 'verify'])
    parser.add_argument('data', type=Path)
    parser.add_argument('--packs', type=Path)
    parser.add_argument('--source', choices=sorted(SOURCES))
    parser.add_argument('--limit', type=int, help='make: stop after N new wallpapers')
    parser.add_argument('--faces', type=Path, help='make: the YuNet model file (see the head of this file)')
    parser.add_argument('--no-faces', action='store_true', help='make: cut without looking for faces')
    args = parser.parse_args()
    if args.step == 'verify':
        return run_verify(args.data)
    if not args.packs or not args.source:
        parser.error('list and make need --packs and --source')
    fetch.LIMIT = 30_000_000_000
    if args.step == 'list':
        run_list(args.data, args.packs, args.source)
    else:
        if not args.no_faces:
            if not args.faces or not args.faces.is_file():
                parser.error('make needs --faces MODEL (or --no-faces)')
            try:
                import cv2  # noqa: F401
            except ImportError:
                raise SystemExit('make --faces needs OpenCV: pip install opencv-python-headless')
        run_make(args.data, args.packs, args.source, args.limit, None if args.no_faces else args.faces)


if __name__ == '__main__':
    main()
