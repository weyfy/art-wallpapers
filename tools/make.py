#!/usr/bin/env python3
"""Render upright Paper Pro sleep screens from fetch.py's source manifest.

Usage: python3 -I tools/make.py .rmart [--orient portrait|landscape]
Portrait renders 1620x2160, landscape 2160x1620 (keyboard-on screen); the data
folder must have been fetched with the same --orient. Reuses existing valid PNGs. Crop coordinates are in EXIF-transposed source pixels.
No rotation, fit mode, padding, sharpening or saturation changes. Embedded colour
profiles are converted to sRGB; untagged RGB sources are assumed to be sRGB.
--compact uses a 256-colour Floyd-Steinberg palette with exact #ededed,
including conversion of existing RGB renders without changing their crops.
--budget-gb sets the data limit (default 30).
The 96 px caption strip holds line 1 (artist - title, year - museum; 26 px,
one or two lines) and line 2 (painter description · life dates · epoch,
22 px) from `about.csv`, which about.py must have written for every source.
"""
import argparse
import hashlib
import io
import json
import math
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps

# -I deliberately omits the script directory from sys.path.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch
from about import clean_artist
from fetch import FIELDS, ORIENTS, Skip, check_dimensions, clean, read_csv, source_path, write_csv

WIDTH, HEIGHT, STRIP = 1620, 2160, 96
PICTURE = HEIGHT - STRIP


def set_orient(orient):
    global WIDTH, HEIGHT, PICTURE
    fetch.ORIENT = orient
    WIDTH, HEIGHT = ORIENTS[orient]['size']
    PICTURE = HEIGHT - STRIP
FONT = '/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf'
LINE1, LINE2 = 26, 22
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB'))


def crop_window(image):
    """Maximise edge energy over all windows on a <=512 px grey copy.

    Crop-to-fill keeps one entire dimension, so exhaustive window scoring is
    one-dimensional. Prefix sums make it linear. Ties favour the centre.
    """
    w, h = image.size
    ratio = WIDTH / PICTURE
    cw, ch = (h * ratio, float(h)) if w / h >= ratio else (float(w), w / ratio)
    grey = image.convert('L')
    grey.thumbnail((512, 512), Image.Resampling.LANCZOS)
    a = np.asarray(grey, dtype=np.float64)
    energy = np.zeros_like(a)
    energy[:, 1:] += np.abs(np.diff(a, axis=1))
    energy[1:, :] += np.abs(np.diff(a, axis=0))
    sw, sh = grey.size
    if cw < w:
        window = max(1, min(sw, round(cw / w * sw)))
        prefix = np.concatenate(([0.0], energy.sum(axis=0).cumsum()))
        scores = prefix[window:] - prefix[:-window]
        best = np.flatnonzero(np.isclose(scores, scores.max(), rtol=1e-12, atol=1e-9))
        offset = int(best[np.argmin(np.abs(best - (sw - window) / 2))])
        left = min(w - cw, offset / max(1, sw - window) * (w - cw))
        top = 0.0
    elif ch < h:
        window = max(1, min(sh, round(ch / h * sh)))
        prefix = np.concatenate(([0.0], energy.sum(axis=1).cumsum()))
        scores = prefix[window:] - prefix[:-window]
        best = np.flatnonzero(np.isclose(scores, scores.max(), rtol=1e-12, atol=1e-9))
        offset = int(best[np.argmin(np.abs(best - (sh - window) / 2))])
        left = 0.0
        top = min(h - ch, offset / max(1, sh - window) * (h - ch))
    else:
        left = top = 0.0
    return [round(v, 6) for v in (left, top, left + cw, top + ch)]


def caption_lines(row, draw, font):
    caption = f"{clean_artist(row)} - {row['title']}, {row['year']} - {row['museum']}"
    caption = ' '.join(caption.split())
    available = WIDTH - 36
    if draw.textlength(caption, font=font) <= available:
        return [caption]
    words = caption.split()
    choices = []
    for i in range(1, len(words)):
        lines = [' '.join(words[:i]), ' '.join(words[i:])]
        widths = [draw.textlength(line, font=font) for line in lines]
        if max(widths) <= available:
            choices.append((abs(widths[0] - widths[1]), lines))
    if not choices:
        raise Skip('full caption does not fit two lines at 26 px')
    return min(choices, key=lambda item: item[0])[1]


def second_line(about, draw, font):
    """Line 2, shortened until it fits: second epoch, description, dates go first."""
    epochs = [e for e in (about.get('epoch') or '').split('; ') if e]
    description, dates = about.get('description') or '', about.get('dates') or ''
    for drop in range(4):
        shown = epochs[:1] if drop >= 1 else epochs
        parts = [description if drop < 2 else '', dates if drop < 3 else '', ', '.join(shown)]
        line = ' · '.join(p for p in parts if p)
        if draw.textlength(line, font=font) <= WIDTH - 36:
            return line
    return ''


def render(path, row, about):
    with Image.open(path) as original:
        original.load()
        icc = original.info.get('icc_profile')
        image = ImageOps.exif_transpose(original)
        if image.size != (int(row['src_width']), int(row['src_height'])):
            raise ValueError(f'Source dimensions changed: {path}')
        check_dimensions(image.width, image.height)
        if icc:
            try:
                profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
                # Convert RGB/CMYK/L with their actual source profile; drop alpha.
                if image.mode not in ('RGB', 'CMYK', 'L'):
                    image = image.convert('RGB')
                image = ImageCms.profileToProfile(image, profile, SRGB, outputMode='RGB')
            except (ImageCms.PyCMSError, OSError, ValueError) as e:
                raise Skip(f'invalid embedded colour profile: {e}') from e
            colour = 'embedded profile converted to sRGB'
        else:
            image = image.convert('RGB')
            colour = 'untagged source assumed sRGB'
        box = crop_window(image)
        picture = image.resize((WIDTH, PICTURE), Image.Resampling.LANCZOS, box=tuple(box))
    output = Image.new('RGB', (WIDTH, HEIGHT), '#ededed')
    output.paste(picture, (0, 0))
    draw = ImageDraw.Draw(output)
    font, small = ImageFont.truetype(FONT, LINE1), ImageFont.truetype(FONT, LINE2)
    lines = [(line, font) for line in caption_lines(row, draw, font)]
    extra = second_line(about, draw, small)
    if extra:
        lines.append((extra, small))
    # Each line takes ascent + descent; the worst case (two 26 px lines and
    # one 22 px line, 2 px apart) is 93 px, inside the 96 px strip.
    heights = [sum(f.getmetrics()) for _, f in lines]
    y = PICTURE + (STRIP - sum(heights) - 2 * (len(lines) - 1)) // 2
    for (line, f), h in zip(lines, heights):
        draw.text((18, y), line, font=f, fill='#7a7a7a', anchor='la')
        y += h + 2
    return output, box, colour



def compact_image(image):
    palette = image.quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    palette.putpalette(palette.getpalette()[:765] + [237, 237, 237])
    result = image.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG)
    # Error diffusion from the picture/text can perturb even an exact palette
    # colour. Restore only the original blank strip pixels, never the artwork.
    strip = np.asarray(image.crop((0, PICTURE, WIDTH, HEIGHT)))
    mask = Image.fromarray((np.all(strip == 237, axis=2) * 255).astype(np.uint8))
    result.paste(255, (0, PICTURE, WIDTH, HEIGHT), mask)
    return result

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--compact', action='store_true')
    parser.add_argument('--budget-gb', type=float, default=30)
    parser.add_argument('--orient', choices=sorted(ORIENTS), default='portrait')
    args = parser.parse_args()
    if not math.isfinite(args.budget_gb) or args.budget_gb <= 0:
        parser.error('--budget-gb must be finite and positive')
    limit = int(args.budget_gb * 1e9)
    set_orient(args.orient)
    root = args.folder
    rows = read_csv(root / 'sources.csv')
    if not rows:
        parser.error('no sources.csv rows; run fetch.py first')
    abouts = {(r['source'], r['source_id']): r for r in read_csv(root / 'about.csv')}
    lacking = [r['file'] for r in rows if (r['source'], r['source_id']) not in abouts]
    if lacking:
        parser.error(f'{len(lacking)} sources lack an about.csv row (first: {lacking[0]}); run about.py first')
    (root / 'sized').mkdir(exist_ok=True)
    existing = {r['file']: r for r in read_csv(root / 'catalogue.csv')}
    skips = read_csv(root / 'skipped.csv')
    skipkeys = {(r['source'], r['source_id'], r['reason']) for r in skips}
    accepted = []
    usage = sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
    for row in rows:
        if row['source'] == 'Commons':
            evidence = re.search(r'evidence=([^;]+)', row['notes'])
            if evidence:
                data = json.loads((root / evidence[1]).read_text())
                page = data['query']['pages'][row['source_id']]
                attribution = clean(page['imageinfo'][0]['extmetadata'].get('Artist', {}).get('value', ''))
                if attribution.lower().startswith('attributed to ') or attribution.lower().endswith(' and workshop'):
                    row['artist'] = attribution
                    row['notes'] += '; qualified attribution preserved from Commons'
        output = root / 'sized' / row['file']
        if output.exists():
            previous = existing.get(row['file'])
            if not previous or not previous.get('crop_window'):
                raise SystemExit(f'Existing PNG has no completed catalogue row: {output}')
            with Image.open(output) as im:
                im.load()
                modes = ('RGB', 'P') if args.compact else ('RGB',)
                if im.size != (WIDTH, HEIGHT) or im.mode not in modes or 'transparency' in im.info or not im.info.get('icc_profile'):
                    raise SystemExit(f'Existing PNG is invalid: {output}')
                if args.compact and im.mode == 'RGB':
                    compact = compact_image(im)
                    temp = output.with_suffix('.png.part')
                    try:
                        compact.save(temp, format='PNG', optimize=True, icc_profile=SRGB.tobytes())
                        new_usage = usage - output.stat().st_size + temp.stat().st_size
                        if new_usage >= limit:
                            raise SystemExit(f'STOP: data would exceed {args.budget_gb:g} GB')
                        temp.replace(output)
                        usage = new_usage
                    finally:
                        if temp.exists():
                            temp.unlink()
            accepted.append(previous)
            continue
        try:
            path = source_path(root, row)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if 'sha256=' + digest not in row['notes']:
                raise ValueError(f'Source hash changed: {path}')
            image, box, colour = render(path, row, abouts[(row['source'], row['source_id'])])
            if args.compact:
                image = compact_image(image)
            temp = output.with_suffix('.png.part')
            try:
                image.save(temp, format='PNG', optimize=True, icc_profile=SRGB.tobytes())
                size = temp.stat().st_size
                if usage + size >= limit:
                    raise SystemExit(f'STOP: data would exceed {args.budget_gb:g} GB')
                temp.replace(output)
                usage += size
            finally:
                if temp.exists():
                    temp.unlink()
            row['crop_window'] = json.dumps(box, separators=(',', ':'))
            row['notes'] += '; edge-energy crop, no rotation; ' + colour
            accepted.append(row)
            # Persist after every image so interruption never loses its crop record.
            write_csv(root / 'catalogue.csv', accepted + [r for name, r in existing.items() if name not in {a['file'] for a in accepted} and (root / 'sized' / name).exists()])
            print(f"MADE {len(accepted):3d}: {row['file']}", flush=True)
        except Skip as e:
            k = (row['source'], row['source_id'], str(e))
            if k not in skipkeys:
                skips.append({**row, 'reason': str(e)})
                skipkeys.add(k)
                write_csv(root / 'skipped.csv', skips, FIELDS + ['reason'])
            print(f"SKIP {row['file']}: {e}", flush=True)
    write_csv(root / 'catalogue.csv', accepted)
    write_csv(root / 'skipped.csv', skips, FIELDS + ['reason'])
    print(f'RENDER COMPLETE: {len(accepted)} {args.orient} {"P" if args.compact else "RGB"} PNGs ({WIDTH}x{HEIGHT}); {usage / 1e9:.3f} GB data directory.', flush=True)


if __name__ == '__main__':
    main()
