#!/usr/bin/env python3
"""Second caption line from Wikidata (CC0): painter, life dates, epoch.

    about.py .rmart [.rmart-landscape ...]

Writes `<folder>/about.csv` (source, source_id, painting_qid, creator_qid,
description, dates, epoch; epochs joined by '; ') for every row of the
folder's sources.csv; make.py composes the line from it. The painting comes
from rank.py's museum-ID tables or, for Commons rows, from the Wikidata item
the file's own Artwork metadata links. The painter is the painting's single
non-anonymous P170 whose label shares a name token with the catalogue artist;
`workshop of`, `follower of`, `after` and unknown artists get no painter.
Works without a painter on Wikidata borrow it from matched works by the same
artist name. Epoch: the painting's P135, else the painter's, at most two.
Entities come from the Wikidata Action API (wbgetentities, 50 per call) and
are cached in `<first>/metadata/wikidata-entities.json` (`--refresh` re-asks).
Public data only. Run as `python3 -I`.
"""
import argparse, json, os, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rank
from fetch import normal, read_csv, write_csv

API = 'https://www.wikidata.org/w/api.php'
ANONYMOUS = 'Q4233718'
FIELDS = ['source', 'source_id', 'painting_qid', 'creator_qid', 'description', 'dates', 'epoch']
MONTHS = 'January February March April May June July August September October November December'.split()
# Rijksmuseum role notes on the maker, not part of the name ('(I)', '(le vieux)' are names).
RIJKS_ROLE = re.compile(r'\s*\((?:mentioned on object|signed by artist)\)$', re.I)
NO_PAINTER = re.compile(r'^(?:(?:workshop|studio|follower|followers|circle|manner|style|school|pupil|imitator)\s+of'
                        r'|(?:copy\s+)?after|copy)\b', re.I)


def clean_artist(row):
    """Artist for the caption: Rijks role notes dropped, attributions kept."""
    artist = ' '.join((row.get('artist') or '').split())
    return RIJKS_ROLE.sub('', artist) if row.get('source') == 'Rijksmuseum' else artist


def api(params, tries=5):
    url = API + '?' + urllib.parse.urlencode({**params, 'format': 'json'})
    req = urllib.request.Request(url, headers={'User-Agent': rank.AGENT})
    for n in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            if 'error' in data:
                raise RuntimeError(data['error'].get('info') or data['error'])
            time.sleep(1)
            return data
        except Exception as e:  # maxlag, 429/5xx, timeouts: back off and retry
            if n == tries - 1:
                raise
            print(f'api retry {n + 1}: {e}', file=sys.stderr)
            time.sleep(20 * (n + 1))


def best(claims, pid):
    """Best-rank statement values (preferred if any, else normal)."""
    stmts = [s for s in claims.get(pid, []) if s.get('rank') != 'deprecated'
             and s.get('mainsnak', {}).get('snaktype') == 'value']
    pref = [s for s in stmts if s['rank'] == 'preferred']
    return [s['mainsnak']['datavalue']['value'] for s in pref or stmts]


def trim(e):
    claims, labels = e.get('claims', {}), e.get('labels', {})
    # Personal names often sit only in the language-neutral 'mul' label.
    names = [labels[k]['value'] for k in ('en', 'mul') if k in labels]
    names += [a['value'] for k in ('en', 'mul') for a in e.get('aliases', {}).get(k, [])]
    return {'label': names[0] if names else '', 'aliases': names[1:],
            'description': e.get('descriptions', {}).get('en', {}).get('value', ''),
            'P170': [v['id'] for v in best(claims, 'P170')],
            'P135': [v['id'] for v in best(claims, 'P135')],
            'P569': [[v['time'], v['precision']] for v in best(claims, 'P569')],
            'P570': [[v['time'], v['precision']] for v in best(claims, 'P570')]}


class Entities:
    def __init__(self, path, refresh):
        self.path = path
        self.data = {} if refresh or not os.path.exists(path) else json.load(open(path))

    def get(self, qids):
        missing = sorted({q for q in qids if q and 'aliases' not in self.data.get(q, {})})
        for i in range(0, len(missing), 50):
            batch = missing[i:i + 50]
            got = api({'action': 'wbgetentities', 'ids': '|'.join(batch),
                       'props': 'labels|aliases|descriptions|claims', 'languages': 'en|mul'})['entities']
            for key, e in got.items():
                self.data[key] = {'missing': True, 'aliases': []} if 'missing' in e else trim(e)
            for q in batch:
                self.data.setdefault(q, {'missing': True, 'aliases': []})
            self.save()
            print(f'entities {min(i + 50, len(missing))}/{len(missing)}', file=sys.stderr, flush=True)
        return {q: self.data.get(q, {}) for q in qids if q}

    def save(self):
        with open(self.path + '.tmp', 'w') as f:
            json.dump(self.data, f)
        os.replace(self.path + '.tmp', self.path)


def commons_qid(root, row):
    """The artwork item named by the Commons file's own Artwork metadata."""
    m = re.search(r'evidence=([^;]+)', row.get('notes', ''))
    if not m or not (root / m[1]).is_file():
        return ''
    text = (root / m[1]).read_text()
    found = set(re.findall(r'wikidata\.org/wiki/(Q\d+)#P(?:1476|571|195|217)\b', text))
    return found.pop() if len(found) == 1 else ''


def tokens(s):
    return {t for t in normal(s).split() if len(t) >= 3}


def life_date(values):
    """One date at Wikidata's precision; disagreeing values keep what they share."""
    parts = []
    for time_, precision in values:
        m = re.fullmatch(r'\+(\d+)-(\d\d)-(\d\d)T.*', time_)
        if not m or precision < 9:
            return ''
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
        parts.append((y, mo if precision >= 10 else 0, d if precision >= 11 and mo else 0))
    if not parts:
        return ''
    y, mo, d = parts[0]
    if any(p[0] != y for p in parts):
        return ''
    if any(p[1] != mo for p in parts):
        mo = d = 0
    if any(p[2] != d for p in parts):
        d = 0
    return f'{d} {MONTHS[mo - 1]} {y}' if d else f'{MONTHS[mo - 1]} {y}' if mo else str(y)


def life_dates(painter):
    born, died = life_date(painter.get('P569', [])), life_date(painter.get('P570', []))
    if born and died:
        return f'{born} – {died}'
    return f'born {born}' if born else f'died {died}' if died else ''


def description(painter):
    d = painter.get('description', '')
    d = re.sub(r'\s*\([^()]*\d{3,4}[^()]*\)\s*$', '', d)
    d = re.sub(r',?\s*(?:(?:born|died|active|fl\.)\s+)?(?:c\.\s*)?\d{3,4}(?:\s*[–-]\s*\d{3,4})?\s*$', '', d).strip()
    return d[:1].upper() + d[1:]


def has_painter(artist):
    n = normal(artist)
    return bool(n) and not n.startswith(('unknown', 'anonymous')) and not NO_PAINTER.match(artist)


def creator(painting, artist, ents):
    """The painting's one named creator, if the catalogue artist agrees."""
    if not has_painter(artist):
        return ''
    found = list(dict.fromkeys(q for q in painting.get('P170', []) if q != ANONYMOUS))
    names = ' '.join([ents.get(found[0], {}).get('label', '')] + ents.get(found[0], {}).get('aliases', [])) if found else ''
    if len(found) != 1 or not tokens(names) & tokens(artist):
        return ''
    return found[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('folders', nargs='+', type=Path)
    ap.add_argument('--refresh', action='store_true', help='ask Wikidata again instead of the cache')
    a = ap.parse_args()
    cache = a.folders[0] / 'metadata'
    tables = {n: rank.fetch_table(n, p, str(cache), False) for n, (_, p) in rank.QUERIES.items()}
    ents = Entities(str(cache / 'wikidata-entities.json'), a.refresh)

    work = []  # (folder, row, painting qid)
    for root in a.folders:
        for r in read_csv(root / 'sources.csv'):
            if r['source'] == 'Commons':
                qid = commons_qid(root, r)
            else:
                qid = next((tables[n][i][2] for n, i in rank.lookup_ids(r) if i in tables[n]), '')
            work.append((root, r, qid))
    paintings = ents.get({q for _, _, q in work})
    ents.get({c for p in paintings.values() for c in p.get('P170', []) if c != ANONYMOUS})

    # Painter per row; works without one borrow it from same-name matches.
    chosen, by_name = [], {}
    for root, r, qid in work:
        artist = clean_artist(r)
        c = creator(paintings.get(qid, {}), artist, ents.data)
        chosen.append(c)
        if c:
            by_name.setdefault(normal(artist), set()).add(c)
    for i, (root, r, qid) in enumerate(work):
        artist = clean_artist(r)
        if not chosen[i] and has_painter(artist) and len(by_name.get(normal(artist), ())) == 1:
            chosen[i] = next(iter(by_name[normal(artist)]))
    movements = {m for q in paintings for m in paintings[q].get('P135', [])}
    movements |= {m for c in chosen if c for m in ents.data.get(c, {}).get('P135', [])}
    labels = {q: e.get('label', '') for q, e in ents.get(movements).items()}

    out = {root: [] for root in a.folders}
    for (root, r, qid), c in zip(work, chosen):
        painter = ents.data.get(c, {}) if c else {}
        epoch = paintings.get(qid, {}).get('P135') or painter.get('P135', [])
        names = sorted({labels.get(m, '') for m in epoch} - {''})[:2]
        out[root].append(dict(source=r['source'], source_id=r['source_id'], painting_qid=qid, creator_qid=c,
                              description=description(painter), dates=life_dates(painter),
                              epoch='; '.join(n[:1].upper() + n[1:] for n in names)))
    for root, rows in out.items():
        write_csv(root / 'about.csv', rows, FIELDS)
        print(f'{root}/about.csv: {len(rows)} rows, {sum(bool(x["painting_qid"]) for x in rows)} paintings matched, '
              f'{sum(bool(x["creator_qid"]) for x in rows)} with painter, '
              f'{sum(any(x[k] for k in ("description", "dates", "epoch")) for x in rows)} with line 2')


if __name__ == '__main__':
    main()
