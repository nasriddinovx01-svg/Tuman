#!/usr/bin/env python3
"""HydroRIVERS + HydroLAKES (HydroSHEDS) + OSM kanallari -> data/water.json.
Qism-qism ishlaydi: har qism tayyor boʻlishi bilan water.json yoziladi.
Qayta yurishda faqat yetishmaganlari olinadi; hammasi tayyor boʻlsa, toʻliq yangilanadi.
Faqat standart kutubxona."""
import json, math, os, struct, sys, tempfile, time, urllib.parse, urllib.request, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'water.json')
S, W, N, E = 36.8, 55.8, 45.8, 73.4
BUDGET = int(os.environ.get('WATER_BUDGET', '1500'))
UA = {'User-Agent': 'meteo-kuzatuv-fog/1.0', 'Accept': '*/*'}
BASE = 'https://data.hydrosheds.org/file/'
RIVERS = {k: BASE + f'HydroRIVERS/HydroRIVERS_v10_{k}_shp.zip' for k in ('as', 'eu')}
LAKES = BASE + 'hydrolakes/HydroLAKES_polys_v10_shp.zip'
MIN_Q, MIN_LAKE_KM2, CANAL_W = 1.0, 0.5, 0.4
SERVERS = ('https://overpass-api.de/api/interpreter',
           'https://overpass.private.coffee/api/interpreter',
           'https://maps.mail.ru/osm/tools/overpass/api/interpreter')
TILES = {f'canal_{i}_{j}': (S + i * 4.5, W + j * 4.4, S + (i + 1) * 4.5, W + (j + 1) * 4.4)
         for i in range(2) for j in range(4)}
PARTS = ['river_as', 'river_eu', 'lakes', *TILES]

def download(url, path, deadline):
    for i in range(4):
        have = os.path.getsize(path) if os.path.exists(path) else 0
        head = dict(UA, Range=f'bytes={have}-') if have else UA
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=head), timeout=60) as r:
                total = have if r.status == 206 else 0
                total += int(r.headers.get('Content-Length') or 0)
                with open(path, 'ab' if r.status == 206 else 'wb') as f:
                    while True:
                        if time.time() > deadline: raise TimeoutError('vaqt chegarasi')
                        b = r.read(1 << 20)
                        if not b: break
                        f.write(b)
            if total and os.path.getsize(path) < total: raise IOError('chala yuklandi')
            return
        except Exception as ex:
            print(f'  {url}: {ex}', file=sys.stderr, flush=True)
            if time.time() > deadline or i == 3: raise
            time.sleep(5 * (i + 1))

def read_exact(f, n):
    b = f.read(n)
    while len(b) < n:
        more = f.read(n - len(b))
        if not more: raise EOFError('fayl chala')
        b += more
    return b

def shapes(zpath, field):
    """Zip ichidagi shapefile: bbox ga tushganlar uchun (qiymat, [halqa/chiziq])."""
    with zipfile.ZipFile(zpath) as z1, zipfile.ZipFile(zpath) as z2:
        names = z1.namelist()
        shp = next(n for n in names if n.lower().endswith('.shp'))
        dbf = next(n for n in names if n.lower() == shp.lower()[:-4] + '.dbf')
        with z1.open(shp) as s, z2.open(dbf) as d:
            read_exact(s, 100)
            count, hlen, rlen = struct.unpack('<IHH', read_exact(d, 32)[4:12])
            desc = read_exact(d, hlen - 32)
            off, pos = 1, None
            for i in range(0, len(desc) - 1, 32):
                name = desc[i:i + 11].split(b'\0')[0].decode()
                if name == field: pos = (off, desc[i + 16]); break
                off += desc[i + 16]
            if pos is None: raise KeyError(field)
            for _ in range(count):
                row = read_exact(d, rlen)
                size = struct.unpack('>I', read_exact(s, 8)[4:])[0] * 2
                rec = read_exact(s, size)
                if struct.unpack_from('<i', rec)[0] % 10 not in (3, 5): continue
                x0, y0, x1, y1 = struct.unpack_from('<4d', rec, 4)
                if x1 < W or x0 > E or y1 < S or y0 > N: continue
                nparts, npts = struct.unpack_from('<2i', rec, 36)
                starts = list(struct.unpack_from(f'<{nparts}i', rec, 44)) + [npts]
                xy = struct.unpack_from(f'<{2 * npts}d', rec, 44 + 4 * nparts)
                pts = [(round(xy[2 * k], 4), round(xy[2 * k + 1], 4)) for k in range(npts)]
                value = float(row[pos[0]:pos[0] + pos[1]].strip() or 0)
                yield value, [pts[a:b] for a, b in zip(starts, starts[1:])]

def thin(c, d=0.004):
    out = c[:1]
    for p in c[1:-1]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= d: out.append(p)
    return out + c[-1:] if len(c) > 1 else out

def clockwise(r):   # shapefile: tashqi halqa soat yoʻnalishida
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(r, r[1:])) < 0

def get_rivers(path, key):
    return [dict(c=thin(c), q=round(q, 1), src=key)
            for q, parts in shapes(path, 'DIS_AV_CMS') if q >= MIN_Q for c in parts if len(c) > 1]

def get_lakes(path):
    return [dict(c=thin(r), a=round(a, 2))
            for a, parts in shapes(path, 'Lake_area') if a >= MIN_LAKE_KM2
            for r in parts if len(r) >= 4 and clockwise(r)]

def get_canals(key, deadline):
    box = ','.join(f'{v:.2f}' for v in TILES[key])
    body = urllib.parse.urlencode({'data': f'[out:json][timeout:90];way["waterway"="canal"]({box});out geom;'}).encode()
    for url in SERVERS:
        left = deadline - time.time()
        if left <= 0: break
        try:
            req = urllib.request.Request(url, body, UA)
            with urllib.request.urlopen(req, timeout=min(100, left)) as r: j = json.load(r)
            if 'runtime error' in j.get('remark', ''): raise RuntimeError(j['remark'])
            out = []
            for e in j['elements']:
                tag = e.get('tags', {})
                if tag.get('intermittent') == 'yes' or tag.get('tunnel'): continue
                c = thin([(round(p['lon'], 4), round(p['lat'], 4)) for p in e.get('geometry', []) if p])
                if len(c) > 1: out.append(dict(c=c, w=CANAL_W, src='osm', k=key))
            return out
        except Exception as ex:
            print(f'  {url}: {ex}', file=sys.stderr, flush=True)
            time.sleep(5)
    raise IOError('serverlar javob bermadi')

def extra_geojson():
    fp = os.path.join(ROOT, 'data', 'water_extra.geojson')
    if not os.path.exists(fp): return []
    with open(fp, encoding='utf-8') as f: feats = json.load(f).get('features', [])
    out = []
    for ft in feats:
        g = ft.get('geometry') or {}; t = g.get('type'); c = g.get('coordinates')
        w = (ft.get('properties') or {}).get('w', 0.5)
        parts = ([c] if t == 'LineString' else c if t == 'MultiLineString' else
                 [c[0]] if t == 'Polygon' else [q[0] for q in c] if t == 'MultiPolygon' else [])
        out += [dict(c=[p[:2] for p in q], w=w, poly=t.endswith('Polygon'), src='geojson') for q in parts]
    return out

def load():
    try:
        with open(OUT, encoding='utf-8') as f: d = json.load(f)
    except (OSError, ValueError): d = {}
    for k in ('rivers', 'lakes', 'extra'): d.setdefault(k, [])
    d.setdefault('done', [])
    return d

def save(d):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + '.tmp', 'w', encoding='utf-8') as f: json.dump(d, f, separators=(',', ':'))
    os.replace(OUT + '.tmp', OUT)

def merge(d, key, items):
    if key.startswith('river'):
        d['rivers'] = [r for r in d['rivers'] if r.get('src') != key] + items
    elif key == 'lakes':
        d['lakes'] = items
    else:
        d['extra'] = [x for x in d['extra'] if x.get('k') != key] + items
    d['done'].append(key)
    # eski (belgisiz) yozuvlar oʻrni toʻliq bosilgandagina oʻchiriladi
    if {'river_as', 'river_eu'} <= set(d['done']):
        d['rivers'] = [r for r in d['rivers'] if r.get('src')]
    if set(TILES) <= set(d['done']):
        d['extra'] = [x for x in d['extra'] if x.get('src') != 'osm' or x.get('k')]

def main():
    deadline = time.time() + BUDGET
    d = load()
    if set(PARTS) <= set(d['done']): d['done'] = []
    d['extra'] = [x for x in d['extra'] if x.get('src') != 'geojson'] + extra_geojson()
    with tempfile.TemporaryDirectory() as tmp:
        for key in PARTS:
            if key in d['done']: continue
            if time.time() > deadline: break
            print('qism:', key, file=sys.stderr, flush=True)
            path = os.path.join(tmp, key + '.zip')
            try:
                if key in TILES:
                    items = get_canals(key, deadline)
                else:
                    download(LAKES if key == 'lakes' else RIVERS[key[-2:]], path, deadline)
                    items = get_lakes(path) if key == 'lakes' else get_rivers(path, key)
                    if not items: raise ValueError('boʻsh natija, eskisi saqlandi')
                merge(d, key, items); save(d)
                print(f'  tayyor: {len(items)} ta', file=sys.stderr)
            except Exception as ex:
                print(f'  {key} olinmadi: {ex}', file=sys.stderr)
            finally:
                if os.path.exists(path): os.remove(path)
    missing = [k for k in PARTS if k not in d['done']]
    print(f"daryo {len(d['rivers'])}, koʻl {len(d['lakes'])}, kanal/qoʻshimcha {len(d['extra'])}", file=sys.stderr)
    if missing:
        print(f"::warning::water.json chala, yetishmaydi: {', '.join(missing)}. rebuild_water bilan qayta ishga tushiring.")

if __name__ == '__main__':
    main()
