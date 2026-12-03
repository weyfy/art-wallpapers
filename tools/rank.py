#!/usr/bin/env python3
"""Rank fetched paintings by fame and split them into screensaver packs.

Fame is the Wikidata sitelink count of the painting (how many Wikipedias and
sister sites have a page on it); the artist's sitelink count breaks ties and
ranks works that Wikidata does not list. Matching uses the museums' own object
IDs: Met P3634, NGA P4683, Rijksmuseum P13234 or its inventory number, and the
Cleveland inventory number (P217 qualified by collection). Public data only.

    rank.py .rmart .rmart-landscape --exclude .rmart/pack-00.csv --pack-size 1000

Writes `packs.csv` (rank, pack, orient, file, score fields) into the first
folder and caches the SPARQL answers in `<first>/metadata/wikidata-*.json`
(`--refresh` asks again). Rows in the exclude list (pack 0, already on the
tablet) are left out. Run as `python3 -I`.
"""
import argparse, csv, json, os, re, sys, time, urllib.parse, urllib.request

ENDPOINT = 'https://query.wikidata.org/sparql'
AGENT = 'rmart-rank/1.0 (reMarkable sleep-screen script; public data only)'
PAINTING = 'wd:Q3305213'
# source -> (name, SPARQL pattern binding ?id); ?item is a painting.
QUERIES = {
    'met': ('Met', '?item wdt:P3634 ?id.'),
    'nga': ('NGA', '?item wdt:P4683 ?id.'),
    'rijks-id': ('Rijksmuseum', '?item wdt:P13234 ?id.'),
    'rijks-inv': ('Rijksmuseum', '?item p:P217 [ps:P217 ?id; pq:P195 wd:Q190804].'),
    'cleveland-inv': ('Cleveland', '?item p:P217 [ps:P217 ?id; pq:P195 wd:Q657415].'),
}


def sparql(query, tries=4):
    url = ENDPOINT + '?' + urllib.parse.urlencode({'query': query})
    req = urllib.request.Request(url, headers={'Accept': 'application/sparql-results+json', 'User-Agent': AGENT})
    for n in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)['results']['bindings']
        except Exception as e:  # 429/5xx/timeouts: back off and retry
            if n == tries - 1:
                raise
            print(f'sparql retry {n + 1}: {e}', file=sys.stderr)
            time.sleep(30 * (n + 1))


def fetch_table(name, pattern, cache, refresh):
    """id -> (painting sitelinks, best creator sitelinks, item QID)."""
    path = os.path.join(cache, f'wikidata-{name}.json')
    if refresh or not os.path.exists(path):
        q = f'''SELECT ?id ?item ?sl (MAX(?csl) AS ?artist) WHERE {{
  {pattern} ?item wdt:P31 {PAINTING}; wikibase:sitelinks ?sl.
  OPTIONAL {{ ?item wdt:P170 ?c. ?c wikibase:sitelinks ?csl. }}
}} GROUP BY ?id ?item ?sl'''
        rows = sparql(q)
        data = {'query': q, 'fetched': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'rows': [
            [b['id']['value'], b['item']['value'].rsplit('/', 1)[1], int(b['sl']['value']),
             int(b['artist']['value']) if 'artist' in b else 0] for b in rows]}
        os.makedirs(cache, exist_ok=True)
        with open(path + '.tmp', 'w') as f:
            json.dump(data, f)
        os.replace(path + '.tmp', path)
    table = {}
    for i, qid, sl, art in json.load(open(path))['rows']:
        old = table.get(i)
        if not old or (sl, art) > old[:2]:
            table[i] = (sl, art, qid)
    return table


def lookup_ids(row):
    """(query name, id) pairs to try for one catalogue row, best first."""
    s, sid, url = row['source'], row['source_id'], row.get('source_url') or ''
    if s == 'Met':
        return [('met', sid)]
    if s == 'NGA':
        return [('nga', sid)]
    if s == 'Rijksmuseum':
        m = re.search(r'/object/(.+?)--[0-9a-f]+$', url)
        return [('rijks-id', sid)] + ([('rijks-inv', m.group(1))] if m else [])
    if s == 'Cleveland':
        m = re.search(r'/art/([^/?#]+)', url)
        return [('cleveland-inv', m.group(1))] if m else []
    return []


def norm(s):
    return re.sub(r'[^a-z0-9]+', ' ', (s or '').lower()).strip()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('folders', nargs='+', help='rmart folders; the first gets packs.csv')
    ap.add_argument('--orients', default='portrait,landscape', help='orientation of each folder, in order')
    ap.add_argument('--exclude', action='append', default=[], help='CSV with source,source_id to leave out')
    ap.add_argument('--pack-size', type=int, default=1000)
    ap.add_argument('--first-pack', type=int, default=1)
    ap.add_argument('--refresh', action='store_true', help='ask Wikidata again instead of the cache')
    a = ap.parse_args()
    orients = a.orients.split(',')
    if len(orients) != len(a.folders):
        sys.exit('--orients needs one entry per folder')
    cache = os.path.join(a.folders[0], 'metadata')
    tables = {n: fetch_table(n, p, cache, a.refresh) for n, (_, p) in QUERIES.items()}

    skip = set()
    for path in a.exclude:
        skip |= {(r['source'], r['source_id']) for r in csv.DictReader(open(path))}

    rows, seen = [], set()
    for folder, orient in zip(a.folders, orients):
        for r in csv.DictReader(open(os.path.join(folder, 'catalogue.csv'))):
            k = (r['source'], r['source_id'])
            if k in skip or k in seen:
                continue
            seen.add(k)
            hit = next((tables[n][i] for n, i in lookup_ids(r) if i in tables[n]), None)
            rows.append(dict(orient=orient, file=r['file'], artist=r['artist'], title=r['title'],
                             year=r['year'], museum=r['museum'], source=r['source'], source_id=r['source_id'],
                             qid=hit[2] if hit else '', painting_sitelinks=hit[0] if hit else 0,
                             artist_sitelinks=hit[1] if hit else 0))

    # Works Wikidata does not list take their artist's best known sitelink count.
    best = {}
    for r in rows:
        n = norm(r['artist'])
        if n and n != 'unknown artist':
            best[n] = max(best.get(n, 0), r['artist_sitelinks'])
    for r in rows:
        if not r['qid']:
            r['artist_sitelinks'] = best.get(norm(r['artist']), 0)

    rows.sort(key=lambda r: (-r['painting_sitelinks'], -r['artist_sitelinks'], r['source'], r['source_id']))
    for i, r in enumerate(rows):
        r['rank'] = i + 1
        r['pack'] = f'pack-{a.first_pack + i // a.pack_size:02d}'
    fields = ['rank', 'pack', 'orient', 'file', 'artist', 'title', 'year', 'museum', 'source', 'source_id',
              'qid', 'painting_sitelinks', 'artist_sitelinks']
    out = os.path.join(a.folders[0], 'packs.csv')
    with open(out + '.tmp', 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    os.replace(out + '.tmp', out)

    matched = sum(1 for r in rows if r['qid'])
    print(f'{len(rows)} works ranked ({matched} on Wikidata, {len(skip)} excluded) -> {out}')
    for p in sorted({r['pack'] for r in rows}):
        sel = [r for r in rows if r['pack'] == p]
        print(f"{p}: {sum(r['orient'] == 'portrait' for r in sel)} portrait, "
              f"{sum(r['orient'] == 'landscape' for r in sel)} landscape")


if __name__ == '__main__':
    main()
