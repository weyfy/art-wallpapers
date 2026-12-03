#!/usr/bin/env python3
"""Fetch public-domain paintings from open-access museum sources.

Usage: python3 -I tools/fetch.py .rmart [--target 300] [--orient portrait|landscape] [--cache .rmart]
Then run make.py and verify.py with the same directory and --orient. No device access.
--all exhausts Met, NGA, Rijksmuseum and Cleveland paintings (no canon/caps; implies --wide).
New sources: portrait w/h <= 1, landscape 1 < w/h <= 2.6; short side >=1800.
--budget-gb defaults to 30, retaining a 2 GB reserve. IIIF short side <=2400.
--cache hard-links already downloaded files from another data folder on the same filesystem.
Raw API responses in metadata/ preserve the licence/identity evidence. sources.csv
is the resumable download manifest; catalogue.csv is the final rendered subset.
Existing downloads and persistent rejections are reused. Increase --target for a
later batch. Never run two fetchers against the same directory at once.
"""
import argparse
import csv
import email.utils
import errno
import hashlib
import html
import json
import math
import os
import re
import socket
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

FIELDS = 'file artist title year museum source source_id source_url image_url licence src_width src_height crop_window notes'.split()
LICENCES = {'CC0', 'Public domain', 'PD-Art', 'PD-US', 'PD-old'}
LIMIT = 30_000_000_000
# Output size and accepted source ratio w/h per orientation. The picture area is
# the output minus the 64 px caption strip (1620x2096 or 2160x1556).
ORIENTS = {'portrait': dict(size=(1620, 2160), ratio=(0.0, 1.45)),
           'landscape': dict(size=(2160, 1620), ratio=(1.0, 2.6))}
ORIENT = 'portrait'
# Batch 3 (about a thousand paintings across the periods, to compare them):
# at most ERA_CAP works per 50-year period; WIDE also takes
# museum paintings beyond the canon and the highlight lists.
ERA_CAP = None
WIDE = False
ALL = False
UA = 'remarkable-art/1.0 (public-domain personal art collection; sequential 1 request/second)'
HOSTS = {'raw.githubusercontent.com', 'collectionapi.metmuseum.org',
         'images.metmuseum.org', 'api.nga.gov', 'data.rijksmuseum.nl',
         'iiif.micr.io', 'commons.wikimedia.org', 'upload.wikimedia.org',
         'thumb.wikimedia.org', 'www.artic.edu',
         'openaccess-api.clevelandart.org', 'openaccess-cdn.clevelandart.org'}


def clean(s):
    return ' '.join(html.unescape(re.sub('<[^>]+>', ' ', str(s or ''))).split())


def normal(s):
    return re.sub(r'[^a-z0-9]+', ' ', unicodedata.normalize('NFKD', clean(s)).encode('ascii', 'ignore').decode().lower()).strip()


def slug(s):
    return normal(s).replace(' ', '-') or 'unknown'


def read_csv(path):
    if not path.exists():
        return []
    with path.open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields=FIELDS):
    tmp = path.with_suffix('.csv.tmp')
    with tmp.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def source_path(root, row):
    return root / 'src' / (slug(row['source']) + '--' + slug(row['source_id']) + '.jpg')


def year_slug(year):
    value = slug(re.sub('[‐‑‒–—−]', '-', year))
    if len(value) > 14:
        dates = list(dict.fromkeys(re.findall(r'(?<!\d)\d{3,4}(?!\d)', year)))
        if dates:
            value = '-'.join(dates[:2])
    return value[:14].rstrip('-')


def filename(row):
    parts = [slug(row[k]) for k in ('artist', 'title', 'year', 'museum')]
    parts[2] = year_slug(row['year'])
    # Preserve all four components, leaving room for collision suffixes.
    limits = [27, 45, 14, 24]
    return '--'.join(p[:n].rstrip('-') for p, n in zip(parts, limits)) + '.png'


def identity(row):
    return tuple(normal(row[k]) for k in ('artist', 'title', 'year', 'museum'))


def key(row):
    return row['source'], row['source_id']


def era(year):
    m = re.search(r'1[0-9]\d\d', year or '')
    return int(m.group()) // 50 * 50 if m else None


def transient(reason):
    return any(token in reason.lower() for token in
               ('http error 429', 'http error 500', 'http error 502', 'http error 503',
                'http error 504', 'timed out', 'connection reset', 'source cooldown'))


def canon():
    artists, works, section = {}, [], ''
    for line in Path(__file__).with_name('canon.txt').read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        if line.startswith('['):
            section = line
            continue
        parts = line.split('|')
        if section == '[artists]':
            name, death, aliases = parts
            if int(death) >= 1956:
                raise ValueError(f'Artist outside batch cutoff: {name}')
            for alias in [name] + aliases.split(';'):
                if alias:
                    artists[normal(alias)] = name
        else:
            works.append(parts)
    return artists, works


class Skip(Exception):
    """A source/content problem, never a sandbox denial."""


def check_dimensions(w, h):
    low, high = ORIENTS[ORIENT]['ratio']
    if min(w, h) < 1800:
        raise Skip(f'source short side below 1800 px ({w}x{h})')
    if w / h > high:
        raise Skip(f'landscape wider than {high:g} ({w}x{h})')
    if w / h < low:
        raise Skip(f'narrower than {low:g} ({w}x{h})')


class Client:
    def __init__(self, root, cache=None):
        self.root, self.last, self.cache = root, 0.0, cache
        self.bytes = sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
        self.cooldown_path = root / 'metadata/cooldowns.json'
        self.cooldowns = json.loads(self.cooldown_path.read_text()) if self.cooldown_path.exists() else {}
        client = self

        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                client.allowed(newurl)
                client.check_cooldown(newurl)
                client.pace()
                return super().redirect_request(req, fp, code, msg, headers, newurl)
        self.opener = urllib.request.build_opener(Redirect)

    @staticmethod
    def allowed(url):
        u = urllib.parse.urlsplit(url)
        if u.scheme != 'https' or u.hostname not in HOSTS or u.username or u.password or u.port not in (None, 443):
            raise Skip(f'URL outside museum download allowlist: {url}')
        if u.hostname == 'raw.githubusercontent.com' and not u.path.startswith('/NationalGalleryOfArt/opendata/main/data/'):
            raise Skip('GitHub URL outside NGA open data')

    def pace(self):
        time.sleep(max(0, 1.02 - (time.monotonic() - self.last)))
        self.last = time.monotonic()

    @staticmethod
    def source_group(url):
        host = urllib.parse.urlsplit(url).hostname
        return 'wikimedia.org' if host.endswith('.wikimedia.org') else host

    def check_cooldown(self, url):
        group = self.source_group(url)
        remaining = self.cooldowns.get(group, 0) - time.time()
        if remaining > 0:
            raise Skip(f'{group}: source cooldown after HTTP 429 ({int(remaining) + 1}s remaining); no request sent')

    def download(self, url, path, cap=100_000_000, attempts=3, use_cache=True):
        self.allowed(url)
        if path.exists():
            return path
        if self.cache and use_cache:
            cached = self.cache / path.relative_to(self.root)
            if cached.is_file() and not cached.is_symlink():
                size = cached.stat().st_size
                if self.bytes + size > LIMIT - 2_000_000_000:
                    raise SystemExit('STOP: data budget reserve reached')
                os.link(cached, path)
                self.bytes += size
                return path
        self.check_cooldown(url)
        tmp = path.with_suffix(path.suffix + '.part')
        for attempt in range(attempts):
            self.pace()
            try:
                req = urllib.request.Request(urllib.parse.quote(url, safe=":/?&=%#,;+@!$'()*~"), headers={'User-Agent': UA, 'Accept': 'application/json, image/*, text/csv, */*'})
                with self.opener.open(req, timeout=60) as response, tmp.open('wb') as f:
                    total = 0
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > cap:
                            raise Skip(f'download exceeds {cap} byte file limit')
                        if self.bytes + total > LIMIT - 2_000_000_000:
                            raise SystemExit(f'STOP: data budget reserve reached ({LIMIT / 1e9:g} GB maximum)')
                        f.write(chunk)
                tmp.replace(path)
                self.bytes += total
                return path
            except urllib.error.HTTPError as e:
                retry_after = e.headers.get('Retry-After', '')
                if e.code == 429:
                    delay = 60
                    if retry_after.isdigit():
                        delay = max(1, int(retry_after))
                    elif retry_after:
                        try:
                            delay = max(1, email.utils.parsedate_to_datetime(retry_after).timestamp() - time.time())
                        except (ValueError, TypeError):
                            pass
                    if delay <= 90 and attempt < attempts - 1:
                        print(f'WAIT {int(delay) + 1}s: HTTP 429 from {self.source_group(url)}', flush=True)
                        time.sleep(delay + 1)
                        continue
                    self.cooldowns[self.source_group(url)] = time.time() + delay
                    tmp_state = self.cooldown_path.with_suffix('.json.tmp')
                    tmp_state.write_text(json.dumps(self.cooldowns) + '\n')
                    tmp_state.replace(self.cooldown_path)
                    raise Skip(f'{e}; Retry-After={retry_after or "unspecified"}; source deferred for {int(delay)}s') from e
                if e.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                    raise Skip(str(e)) from e
                time.sleep(max(2 ** (attempt + 1), int(retry_after) if retry_after.isdigit() else 0))
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                reason = getattr(e, 'reason', e)
                if isinstance(reason, socket.gaierror) or 'name resolution' in str(e).lower() or 'name or service not known' in str(e).lower():
                    raise SystemExit(f'STOP: {e}') from e
                if isinstance(reason, PermissionError) or getattr(reason, 'errno', None) in (errno.EACCES, errno.EPERM):
                    raise SystemExit(f'STOP: {e}') from e
                if attempt == attempts - 1:
                    raise Skip(str(e)) from e
                time.sleep(2 ** (attempt + 1))
            finally:
                if tmp.exists():
                    tmp.unlink()
        raise Skip('retries exhausted')

    def json(self, url, label=None):
        label = label or hashlib.sha256(url.encode()).hexdigest()[:24]
        p = self.download(url, self.root / 'metadata' / (label + '.json'), cap=30_000_000)
        try:
            return json.loads(p.read_text())
        except (ValueError, UnicodeError) as e:
            raise Skip(f'invalid JSON: {p.name}') from e


class Batch:
    def __init__(self, root, cache=None):
        self.root = root
        for d in ('src', 'metadata', 'sized'):
            (root / d).mkdir(parents=True, exist_ok=True)
        self.client = Client(root, cache)
        self.rows = read_csv(root / 'sources.csv')
        for row in self.rows:
            if row['source'] == 'NGA':
                row['source_url'] = f'https://www.nga.gov/collection/art-object-page.{row["source_id"]}.html'
        # Keep the actual date when a long phrase would otherwise truncate it
        # away (e.g. "shortly after 1475"). Preserve cached renders on resume.
        renamed, used = {}, set()
        for row in self.rows:
            old = row['file']
            parts = Path(old).stem.split('--')
            parts[2] = year_slug(row['year'])
            new = '--'.join(parts) + '.png'
            if new in used:
                parts[1] = parts[1][:34] + '-' + hashlib.sha256('|'.join(key(row)).encode()).hexdigest()[:8]
                new = '--'.join(parts) + '.png'
            used.add(new)
            if new != old:
                before, after = root / 'sized' / old, root / 'sized' / new
                if before.exists():
                    if after.exists():
                        raise ValueError(f'Conflicting cached filenames: {old}, {new}')
                    before.rename(after)
                row['file'] = new
                renamed[old] = new
        if renamed:
            rendered = read_csv(root / 'catalogue.csv')
            for row in rendered:
                row['file'] = renamed.get(row['file'], row['file'])
            write_csv(root / 'sources.csv', self.rows)
            write_csv(root / 'catalogue.csv', rendered)
        self.skipped = read_csv(root / 'skipped.csv')
        self.counts = {}
        for row in self.rows:
            self.counts[row['source']] = self.counts.get(row['source'], 0) + 1
        self.keys = {key(r) for r in self.rows}
        self.rejected = {key(r) for r in self.skipped if not transient(r['reason'])}
        self.retry_keys = {key(r) for r in self.skipped if transient(r['reason'])}
        self.identities = {identity(r) for r in self.rows}
        self.eras = {}
        for r in self.rows:
            self.eras[era(r['year'])] = self.eras.get(era(r['year']), 0) + 1
        self.names = {r['file'] for r in self.rows}
        self.changes = 0
        self.hashes = {}
        for r in self.rows:
            path = source_path(root, r)
            if not path.exists():
                raise SystemExit(f'Missing cached source: {path}')
            digest = re.search(r'(?:^|;\s*)sha256=([0-9a-f]{64})(?:;|$)', r.get('notes', ''))
            if not digest:
                raise SystemExit(f'Missing source hash in notes: {path}')
            self.hashes[digest[1]] = r['file']

    def changed(self):
        self.changes += 1
        if self.changes >= 25:
            self.save()

    def save(self):
        self.changes = 0
        write_csv(self.root / 'sources.csv', self.rows)
        write_csv(self.root / 'skipped.csv', self.skipped, FIELDS + ['reason'])
        # Never replace an already rendered catalogue with unfinished candidates.
        if not any((self.root / 'sized').glob('*.png')):
            write_csv(self.root / 'catalogue.csv', self.rows)

    def reject(self, row, reason):
        if key(row) not in self.rejected:
            self.skipped.append({**row, 'reason': reason})
            self.rejected.add(key(row))
            self.changed()
        print(f"SKIP {row['source']} {row.get('title', row['source_id'])}: {reason}", flush=True)

    def accept(self, row):
        if key(row) in self.keys or key(row) in self.rejected:
            return False
        try:
            if ALL and not row.get('artist'):
                row['artist'] = 'Unknown artist'
            for field in ('artist', 'title', 'year', 'museum', 'source_url', 'image_url'):
                if not row.get(field):
                    raise Skip('missing ' + field)
            if row.get('licence') not in LICENCES:
                raise Skip('licence not accepted')
            if identity(row) in self.identities:
                raise Skip('duplicate artwork identity')
            period = era(row['year'])
            if ERA_CAP and period is not None and self.eras.get(period, 0) >= ERA_CAP:
                return False  # period full; not a rejection, a later batch may take it
            if row.get('src_width') and row.get('src_height'):
                self.dimensions(int(row['src_width']), int(row['src_height']))
            path = self.client.download(row['image_url'], source_path(self.root, row))
            try:
                w, h = self.measure(path)
            except Skip:
                # A cached Commons rendition was requested for another orientation;
                # fetch the one this run asked for.
                if row['source'] != 'Commons' or not self.client.cache or path.stat().st_nlink < 2:
                    raise
                path.unlink()
                path = self.client.download(row['image_url'], path, use_cache=False)
                w, h = self.measure(path)
            row.update(src_width=w, src_height=h)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in self.hashes:
                raise Skip('duplicate source bytes: ' + self.hashes[digest])
            row['file'] = filename(row)
            if row['file'] in self.names:
                stem = Path(row['file']).stem
                parts = stem.split('--')
                parts[1] = parts[1][:34] + '-' + hashlib.sha256('|'.join(key(row)).encode()).hexdigest()[:8]
                row['file'] = '--'.join(parts) + '.png'
            row['notes'] = row.get('notes', '') + '; sha256=' + digest
            self.rows.append(row)
            self.counts[row['source']] = self.counts.get(row['source'], 0) + 1
            if key(row) in self.retry_keys:
                self.skipped = [r for r in self.skipped if not (key(r) == key(row) and transient(r['reason']))]
                self.retry_keys.discard(key(row))
            if row['source'] == 'Commons':
                # A better discovery query may recover a previously missed work.
                obsolete = {key(r) for r in self.skipped if r['source'] == 'Commons'
                            and r['source_id'].startswith('lead-') and identity(r) == identity(row)}
                self.skipped = [r for r in self.skipped if key(r) not in obsolete]
                self.rejected -= obsolete
            self.keys.add(key(row))
            self.names.add(row['file'])
            self.identities.add(identity(row))
            self.hashes[digest] = row['file']
            self.eras[period] = self.eras.get(period, 0) + 1
            self.changed()
            print(f"KEEP {len(self.rows):3d} {row['source']}: {row['artist']} — {row['title']} ({w}x{h})", flush=True)
            return True
        except Skip as e:
            self.reject(row, str(e))
            return False

    @staticmethod
    def dimensions(w, h):
        check_dimensions(w, h)
        if (ORIENT == 'portrait' and w > h) or (ORIENT == 'landscape' and w <= h):
            raise Skip(f'not native {ORIENT} ({w}x{h})')

    def measure(self, path):
        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                w, h = im.size
                self.dimensions(w, h)
                im.load()
        except (ValueError, Image.UnidentifiedImageError, Image.DecompressionBombError) as e:
            raise Skip(f'invalid or oversized image: {e}') from e
        return w, h

    def count(self, source):
        return self.counts.get(source, 0)


def met(batch, limit):
    c = batch.client
    if ALL:
        ids = c.json('https://collectionapi.metmuseum.org/public/collection/v1/objects?departmentIds=11').get('objectIDs') or []
        ids.extend(c.json('https://collectionapi.metmuseum.org/public/collection/v1.1/search?departmentId=1&hasImages=true&q=painting').get('objectIDs') or [])
    else:
        # Famous highlights first, followed by the museum's highlight search results.
        ids = [436535, 436532, 436533, 436534, 436529, 436121, 437853,
               437881, 437878, 437879, 437880, 437891, 436105, 436106,
               436101, 436004, 435882, 435702, 10497, 10159, 11122]
        for dept in (11, 1):
            url = 'https://collectionapi.metmuseum.org/public/collection/v1.1/search?' + urllib.parse.urlencode(dict(isHighlight='true', hasImages='true', departmentId=dept, q='painting'))
            try:
                ids.extend(c.json(url).get('objectIDs') or [])
            except Skip as e:
                batch.reject(dict(source='Met', source_id=f'search-{dept}', title='Highlight search'), str(e))
        if WIDE:
            # Round-robin over 50-year slices so every period gets its turn.
            slices = []
            for begin in range(1250, 1950, 50):
                url = 'https://collectionapi.metmuseum.org/public/collection/v1.1/search?' + urllib.parse.urlencode(dict(hasImages='true', departmentId=11, dateBegin=begin, dateEnd=begin + 49, q='painting'))
                try:
                    slices.append(c.json(url).get('objectIDs') or [])
                except Skip as e:
                    batch.reject(dict(source='Met', source_id=f'search-11-{begin}', title='Period search'), str(e))
            for i in range(max(map(len, slices), default=0)):
                ids.extend(s[i] for s in slices if i < len(s))
    for oid in dict.fromkeys(ids):
        if batch.count('Met') >= limit:
            break
        row = dict(source='Met', source_id=str(oid))
        if key(row) in batch.keys or key(row) in batch.rejected:
            continue
        url = f'https://collectionapi.metmuseum.org/public/collection/v1/objects/{oid}'
        try:
            o = c.json(url, f'met-{oid}')
            row.update(artist=clean(o.get('artistDisplayName')), title=clean(o.get('title')),
                       year=clean(o.get('objectDate')), museum='The Metropolitan Museum of Art',
                       source_url=o.get('objectURL', url), image_url=o.get('primaryImage', ''))
            if not (o.get('isHighlight') or WIDE) or o.get('classification') != 'Paintings' or o.get('department') not in ('European Paintings', 'The American Wing'):
                raise Skip('not a European/American painting highlight')
            if o.get('isPublicDomain') is not True:
                raise Skip('museum isPublicDomain is not true')
            row.update(licence='CC0', notes=f'isPublicDomain=true; isHighlight={str(bool(o.get("isHighlight"))).lower()}; evidence=metadata/met-{oid}.json')
            batch.accept(row)
        except Skip as e:
            batch.reject(row, str(e))


def nga(batch, limit, artists):
    base = 'https://raw.githubusercontent.com/NationalGalleryOfArt/opendata/main/data/'
    for remote, local in [('objects.csv', 'nga-objects.csv'), ('published_images.csv', 'nga-images.csv')]:
        batch.client.download(base + remote, batch.root / 'metadata' / local, cap=400_000_000)
    images = {}
    for im in read_csv(batch.root / 'metadata/nga-images.csv'):
        if im['openaccess'] != '1' or im['viewtype'] != 'primary':
            continue
        oid = im['depictstmsobjectid']
        if oid not in images or int(im['width']) * int(im['height']) > int(images[oid]['width']) * int(images[oid]['height']):
            images[oid] = im
    choices = []
    for o in read_csv(batch.root / 'metadata/nga-objects.csv'):
        if o['classification'] != 'Painting' or o['accessioned'] != '1' or o['isvirtual'] == '1':
            continue
        artist = artists.get(normal(o['attribution']), '' if ALL or (WIDE and o['attribution']) else None)
        if artist is not None and o['objectid'] in images:
            choices.append((o, images[o['objectid']], artist))
    famous = {'ginevra de benci', 'woman with a parasol madame monet and her son',
              'a lady writing', 'girl with the red hat', 'self portrait', 'the japanese footbridge',
              'the railway', 'the bohemian', 'the skater', 'the adoration of the magi',
              'the annunciation', 'saint george and the dragon', 'the old violin'}
    priority = ['Leonardo da Vinci', 'Vincent van Gogh', 'Johannes Vermeer', 'Rembrandt van Rijn']
    # Round-robin artists after famous works so a prolific painter cannot fill the batch.
    groups = {}
    for item in choices:
        groups.setdefault(item[2] or item[0]['attribution'], []).append(item)
    ordered = []
    for name, items in groups.items():
        items.sort(key=lambda x: (normal(x[0]['title']) not in famous, int(x[0]['objectid'])))
        for rank, item in enumerate(items):
            ordered.append((0 if normal(item[0]['title']) in famous else 1, not item[2], rank,
                            priority.index(name) if name in priority else 10, name, item))
    for *_, (o, im, artist) in sorted(ordered, key=lambda x: x[:5]):
        if batch.count('NGA') >= limit:
            break
        oid = o['objectid']
        row = dict(artist=o['attribution'], title=clean(o['title']), year=o['displaydate'] or o['beginyear'],
                   museum='National Gallery of Art, Washington', source='NGA', source_id=oid,
                   source_url=f'https://www.nga.gov/collection/art-object-page.{oid}.html', image_url=iiif_url(im['iiifurl'], int(im['width']), int(im['height'])),
                   licence='CC0', src_width=im['width'], src_height=im['height'],
                   notes=f'openaccess=1; primary; canon={artist}; evidence=metadata/nga-objects.csv+nga-images.csv; image_uuid={im["uuid"]}')
        row['notes'] += '; IIIF request=' + row['image_url']
        batch.accept(row)


def iiif_url(service, w, h):
    if min(w, h) <= 0:
        raise Skip('invalid IIIF dimensions')
    width = w * min(2400, w, h) // min(w, h)
    return service.rstrip('/') + f'/full/{width},/0/default.jpg'


RIJKS_WORKS = [
    ('Rembrandt van Rijn', 'The Night Watch'), ('Johannes Vermeer', 'The Milkmaid'),
    ('Johannes Vermeer', 'Woman Reading a Letter'), ('Johannes Vermeer', 'The Little Street'),
    ('Johannes Vermeer', 'The Love Letter'), ('Rembrandt van Rijn', 'The Jewish Bride'),
    ('Rembrandt van Rijn', 'The Sampling Officials'), ('Rembrandt van Rijn', 'Self-portrait'),
    ('Rembrandt van Rijn', 'Portrait of a Couple'), ('Rembrandt van Rijn', 'Jeremiah'),
    ('Rembrandt van Rijn', 'The Stone Bridge'), ('Rembrandt van Rijn', 'Tobit'),
    ('Frans Hals', 'The Merry Drinker'), ('Frans Hals', 'Portrait of a Couple'),
    ('Frans Hals', 'Portrait of a Man'), ('Frans Hals', 'Portrait of a Woman'),
    ('Jan Steen', 'The Merry Family'), ('Jan Steen', 'The Feast of St Nicholas'),
    ('Jan Steen', 'The Drawing Lesson'), ('Jan Steen', 'The Drunken Couple'),
    ('Jan Steen', 'The Sick Woman'), ('Jan Steen', 'The Baker'),
    ('Hendrick Avercamp', 'Winter Landscape'), ('Hendrick Avercamp', 'Ice'),
    ('Jacob van Ruisdael', 'The Windmill at Wijk'), ('Jacob van Ruisdael', 'Waterfall'),
    ('Jacob van Ruisdael', 'Landscape'), ('Vincent van Gogh', 'Self-portrait'),
    ('Vincent van Gogh', 'Undergrowth'), ('Vincent van Gogh', 'Wheatfield'),
]


def english(items, fallback=''):
    return next((i.get('content', '') for i in items if any(l.get('id', '').endswith('300388277') for l in i.get('language', []))), fallback)


def walk(value):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)



def rijks_year(production):
    # Some records provide several dating statements, not a single TimeSpan.
    spans = production.get('timespan') or []
    if isinstance(spans, dict):
        spans = [spans]
    dates = [english(span.get('identified_by', [])) for span in spans]
    return '; '.join(dict.fromkeys(date for date in dates if date))

def rijks_items(batch):
    if ALL:
        url = 'https://data.rijksmuseum.nl/search/collection?type=painting&imageAvailable=true'
        seen = set()
        while url:
            if url in seen:
                raise Skip('repeated Rijks pagination URL')
            seen.add(url)
            search = batch.client.json(url)
            for item in search.get('orderedItems', []):
                yield None, '', item
            following = search.get('next')
            if isinstance(following, dict):
                following = following.get('id')
            url = urllib.parse.urljoin(url, following) if following else None
    else:
        for intended, title in RIJKS_WORKS:
            url = 'https://data.rijksmuseum.nl/search/collection?' + urllib.parse.urlencode({'title': title})
            try:
                search = batch.client.json(url)
            except Skip as e:
                batch.reject(dict(source='Rijksmuseum', source_id='search-' + slug(title), title=title), str(e))
                continue
            for item in search.get('orderedItems', [])[:20]:
                yield intended, title, item


def rijks(batch, limit, artists):
    for intended, title, item in rijks_items(batch):
        if batch.count('Rijksmuseum') >= limit:
            break
        oid = item['id'].rsplit('/', 1)[-1]
        row = dict(source='Rijksmuseum', source_id=oid, title=title)
        if key(row) in batch.keys or key(row) in batch.rejected:
            continue
        try:
            o = batch.client.json('https://data.rijksmuseum.nl/' + oid, 'rijks-' + oid)
            if 'painting' not in [x.get('@value') for x in walk(o.get('classified_as', []))]:
                continue
            production = o.get('produced_by', {})
            painter = english(production.get('referred_to_by', []))
            painter = re.sub(r'\s*\(signed by artist\)$', '', painter)
            if not ALL and artists.get(normal(painter)) != intended:
                continue
            names = [n for n in o.get('identified_by', []) if n.get('type') == 'Name']
            row.update(artist=painter, title=english(names), year=rijks_year(production), museum='Rijksmuseum')
            for s in o.get('subject_of', []):
                for d in s.get('digitally_carried_by', []):
                    for ap in d.get('access_point', []):
                        link = ap.get('id', '')
                        if link.startswith('https://www.rijksmuseum.nl/'):
                            row['source_url'] = link
                        if link.startswith('https://iiif.micr.io/'):
                            rights = json.dumps(d.get('referred_to_by', []))
                            if 'creativecommons.org/publicdomain/zero/' in rights:
                                row['licence'] = 'CC0'
                            elif 'creativecommons.org/publicdomain/mark/' in rights:
                                row['licence'] = 'Public domain'
                            else:
                                continue
                            service = link.split('/full/')[0]
                            info = batch.client.json(service + '/info.json')
                            row.update(src_width=info['width'], src_height=info['height'], image_url=iiif_url(service, info['width'], info['height']))
            row['notes'] = f'image-specific rights (not metadata CC0); evidence=metadata/rijks-{oid}.json'
            row['notes'] += '; IIIF request=' + row.get('image_url', '')
            batch.accept(row)
        except Skip as e:
            batch.reject(row, str(e))


def cleveland(batch, limit):
    offset, page_size = 0, 100
    while batch.count('Cleveland') < limit:
        label = f'cleveland-page-{offset}'
        url = 'https://openaccess-api.clevelandart.org/api/artworks/?' + urllib.parse.urlencode(
            dict(type='Painting', cc0=1, has_image=1, skip=offset, limit=page_size))
        page = batch.client.json(url, label)
        objects = page.get('data', [])
        if not objects:
            break
        for o in objects:
            if batch.count('Cleveland') >= limit:
                return
            row = dict(source='Cleveland', source_id=str(o['id']))
            if key(row) in batch.keys or key(row) in batch.rejected:
                continue
            try:
                if o.get('type') != 'Painting':
                    raise Skip('not a painting')
                if o.get('share_license_status') != 'CC0':
                    raise Skip('share_license_status is not CC0')
                im = (o.get('images') or {}).get('print') or {}
                creators = o.get('creators') or [{}]
                row.update(artist=clean(re.sub(r'\s*\([^)]*\)', '', creators[0].get('description') or '')),
                           title=clean(o.get('title')), year=clean(o.get('creation_date')),
                           museum='The Cleveland Museum of Art', source_url=o.get('url'),
                           image_url=im.get('url'), src_width=im.get('width'), src_height=im.get('height'),
                           licence='CC0', notes=f'share_license_status=CC0; evidence=metadata/{label}.json')
                batch.accept(row)
            except Skip as e:
                batch.reject(row, str(e))
        offset += len(objects)


def commons(batch, limit, artists, works):
    for intended, title, year, museum, query in works:
        if batch.count('Commons') >= limit:
            break
        lead_id = 'lead-' + hashlib.sha256('|'.join((intended, title, year, museum)).encode()).hexdigest()[:12]
        lead = dict(source='Commons', source_id=lead_id, artist=intended, title=title, year=year, museum=museum)
        if key(lead) in batch.rejected or identity(lead) in batch.identities:
            continue
        if museum == 'Private collection':
            batch.reject(lead, 'not held by a museum')
            continue
        width = 4700 if ORIENT == 'landscape' else 3300
        params = dict(action='query', format='json', generator='search', gsrsearch=query,
                      gsrnamespace=6, gsrlimit=12, prop='imageinfo', iiprop='url|size|extmetadata', iiurlwidth=width)
        url = 'https://commons.wikimedia.org/w/api.php?' + urllib.parse.urlencode(params)
        label = 'commons-' + lead_id + '-12' + ('' if width == 3300 else f'-w{width}')
        try:
            data = batch.client.json(url, label)
            if 'error' in data:
                raise Skip(str(data['error']))
        except Skip as e:
            batch.reject(lead, str(e))
            continue
        pages = list(data.get('query', {}).get('pages', {}).values())
        pages.sort(key=lambda p: ('google art project' not in p['title'].lower(), p.get('index', 99)))
        failures = []
        for page in pages:
            if not page.get('imageinfo'):
                continue
            im = page['imageinfo'][0]
            md = {k: clean(v.get('value', '')) for k, v in im.get('extmetadata', {}).items()}
            lic = md.get('LicenseShortName', '')
            if lic == 'Public domain':
                licence = lic
            elif lic in ('CC0', 'CC0 1.0'):
                licence = 'CC0'
            elif re.fullmatch(r'PD-Art(?:\s*\([^)]*\))?', lic):
                licence = 'PD-Art'
            else:
                failures.append('unaccepted LicenseShortName=' + lic)
                continue
            artist_md = normal(md.get('Artist', ''))
            if re.search(r'\b(after|school|circle|follower|manner)\b', artist_md) or artist_md.startswith('workshop of '):
                failures.append('qualified attribution or reproduction by another artist')
                continue
            aliases = [a for a, n in artists.items() if n == intended]
            if not any(re.search(r'\b' + re.escape(a) + r'\b', artist_md) for a in aliases):
                failures.append('artist metadata does not identify intended painter')
                continue
            # Exclude details, copies and altered derivatives before title matching.
            page_name = normal(page['title'])
            if re.search(r'\b(detail|frame|framed|copy|after|parody|collage|restoration|grayscale|greyscale)\b', page_name):
                failures.append('detail, copy, frame or altered derivative')
                continue
            name_md = normal(md.get('ObjectName', '') + ' ' + page['title'])
            words = [w for w in normal(title).split() if w not in {'the', 'a', 'an', 'of', 'with', 'at', 'in', 'and', 'on', 'his', 'her', 'from', 'to', 'over', 'la', 'le', 'de', 'du'}]
            if words and sum(w in name_md.split() for w in words) / len(words) < .65:
                failures.append('work title not sufficiently matched')
                continue
            # Museum evidence may be in ImageDescription/credit/categories. The
            # Commons extended metadata often omits the dedicated Collection key.
            evidence = normal(' '.join(md.get(k, '') for k in ('ImageDescription', 'Credit', 'Categories', 'Collection')) + ' ' + page['title'])
            tokens = [w for w in normal(museum).split() if w not in {'museum', 'musee', 'gallery', 'national', 'of', 'the', 'art', 'fine', 'arts', 'collection', 'museums'}]
            museum_alias = {'Kunsthistorisches Museum': ['kunsthistorisches', 'vienna', 'wien'], 'National Museum, Oslo': ['oslo', 'nasjonalmuseet', 'nasjonalgalleriet'], 'Kroller-Muller Museum': ['kroller', 'kroeller'], 'National Gallery, London': ['london'], 'Museum of Modern Art': ['moma'], 'J. Paul Getty Museum': ['getty'], 'Czartoryski Museum': ['czartoryski', 'czartoryskich'], 'Munch Museum': ['munchmuseet']}
            tokens = museum_alias.get(museum, tokens)
            if tokens and not any(w in evidence.split() for w in tokens):
                # Commons imageinfo often leaves out the Institution template.
                # Read the public file description on the same permitted API.
                detail_url = 'https://commons.wikimedia.org/w/api.php?' + urllib.parse.urlencode(dict(action='query', format='json', pageids=page['pageid'], prop='revisions', rvprop='content', rvslots='main'))
                try:
                    detail = batch.client.json(detail_url, f'commons-page-{page["pageid"]}')
                    for item in detail.get('query', {}).get('pages', {}).values():
                        for revision in item.get('revisions', []):
                            evidence += ' ' + normal(revision.get('slots', {}).get('main', {}).get('*', ''))
                except Skip as e:
                    failures.append('file description unavailable: ' + str(e))
            if not tokens or not any(w in evidence.split() for w in tokens):
                failures.append('holding museum not confirmed in metadata')
                continue
            if im.get('width', 0) < 1800 or im.get('height', 0) < 1800:
                failures.append('original short side below 1800 px')
                continue
            row = {**lead, 'source_id': str(page['pageid']), 'source_url': im['descriptionurl'],
                   'image_url': im.get('thumburl', ''), 'licence': licence,
                   'src_width': im['width'], 'src_height': im['height'],
                   'notes': f'{width}px rendition requested; LicenseShortName={lic}; evidence=metadata/{label}.json; Commons file={page["title"]}'}
            if (batch.root / 'metadata' / f'commons-page-{page["pageid"]}.json').exists():
                row['notes'] += f'; institution_evidence=metadata/commons-page-{page["pageid"]}.json'
            if key(row) in batch.keys:
                break
            if batch.accept(row):
                break
        else:
            batch.reject(lead, 'no verified matching image: ' + '; '.join(dict.fromkeys(failures)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--target', type=int)
    parser.add_argument('--all', action='store_true', help='all open-access paintings, no canon or source/era caps')
    parser.add_argument('--budget-gb', type=float, default=30)
    parser.add_argument('--sources', default=None, help='comma-separated sources, in desired order')
    parser.add_argument('--retry-discovery', action='store_true', help='retry unsuccessful Commons discovery leads using cached/downloaded metadata')
    parser.add_argument('--orient', choices=sorted(ORIENTS), default='portrait', help='accepted source aspect and output size')
    parser.add_argument('--cache', type=Path, help='another data folder whose downloads are hard-linked instead of fetched')
    parser.add_argument('--era-cap', type=int, help='at most N works per 50-year period, counting those already kept')
    parser.add_argument('--wide', action='store_true', help='also take NGA paintings beyond the canon and Met paintings beyond the highlights')
    parser.add_argument('--exclude', type=Path, action='append', default=[], help='another data folder whose works are not taken again')
    args = parser.parse_args()
    if args.target is None:
        args.target = math.inf if args.all else 300
    if not math.isfinite(args.budget_gb) or args.budget_gb <= 2:
        parser.error('--budget-gb must be finite and greater than 2')
    args.sources = args.sources or ('met,nga,rijks,cleveland' if args.all else 'met,nga,rijks,commons')
    sources = args.sources.split(',')
    if any(s not in ('met', 'nga', 'rijks', 'cleveland', 'commons') for s in sources) or (args.all and 'commons' in sources):
        parser.error('invalid sources (Commons is unavailable with --all)')
    if args.target < (1 if args.all else 100):
        parser.error('--target must be positive with --all, otherwise at least 100')
    global ORIENT, ERA_CAP, WIDE, ALL, LIMIT
    ALL, LIMIT = args.all, int(args.budget_gb * 1e9)
    ORIENT, ERA_CAP, WIDE = args.orient, None if ALL else args.era_cap, args.wide or ALL
    if args.cache and (not args.cache.is_dir() or args.cache.resolve() == args.folder.resolve()):
        parser.error('--cache must be a different existing data folder')
    artists, works = ({}, []) if ALL else canon()
    batch = Batch(args.folder, args.cache)
    try:
        for other in args.exclude:
            batch.identities |= {identity(r) for r in read_csv(other / 'sources.csv')}
        if args.retry_discovery:
            batch.rejected = {k for k in batch.rejected if not (k[0] == 'Commons' and k[1].startswith('lead-'))}
        # One Chicago probe only. A recorded response prevents
        # repeated Cloudflare requests on all subsequent runs.
        probe = batch.root / 'metadata/aic-once-error.txt'
        aic = dict(source='AIC', source_id='iiif-probe', museum='Art Institute of Chicago',
                   title='IIIF availability probe',
                   image_url='https://www.artic.edu/iiif/2/27992d28-79a0-7633-e270-dc448d9b91b4/full/843,/0/default.jpg')
        if not ALL and key(aic) not in batch.rejected:
            if probe.exists():
                batch.reject(aic, probe.read_text().strip())
            else:
                try:
                    batch.client.download(aic['image_url'], batch.root / 'metadata/aic-once.jpg', attempts=1)
                    batch.reject(aic, 'probe succeeded; direct AIC collection is outside batch 1 selection')
                except Skip as e:
                    probe.write_text(str(e) + '\n')
                    batch.reject(aic, str(e))
        for source in args.sources.split(','):
            remaining = args.target - len(batch.rows)
            if remaining <= 0:
                break
            if source == 'met':
                met(batch, min(math.inf if ALL else (300 if WIDE else 100), remaining + batch.count('Met')))
            elif source == 'nga':
                nga(batch, min(math.inf if ALL else 100, remaining + batch.count('NGA')), artists)
            elif source == 'rijks':
                rijks(batch, min(math.inf if ALL else 30, remaining + batch.count('Rijksmuseum')), artists)
            elif source == 'cleveland':
                cleveland(batch, remaining + batch.count('Cleveland'))
            elif source == 'commons':
                commons(batch, remaining + batch.count('Commons'), artists, works)
            else:
                parser.error('unknown source: ' + source)
        if not ALL and len(batch.rows) < args.target and 'nga' in args.sources.split(','):
            nga(batch, args.target - len(batch.rows) + batch.count('NGA'), artists)
    finally:
        batch.save()
    print(f'FETCH COMPLETE: {len(batch.rows)} sources, {len(batch.skipped)} skips. Run make.py next.', flush=True)


if __name__ == '__main__':
    main()
