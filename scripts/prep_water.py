#!/usr/bin/env python3
"""OpenStreetMap (Overpass API) -> data/water.json (daryo, koʻl, suv ombori, kanal).
Bir marta ishga tushiriladi: python prep_water.py
Maʼlumot: © OpenStreetMap hissadorlari (ODbL)."""
import json, math, os, shutil, sys, time, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'water.json')
S, W, N, E = 36.8, 55.8, 45.8, 73.4            # Oʻzbekiston va chegara atrofi
STEP = 1.5                                     # soʻrov katagi, gradus
CACHE = os.path.join(ROOT, '.private', 'osm_tiles')   # yuklangan kataklar: keyingi yurish qolganidan davom etadi
BUDGET = int(os.environ.get('WATER_BUDGET', '3000'))   # s: bir yurishdagi vaqt chegarasi
SERVERS = ('https://overpass-api.de/api/interpreter',
           'https://overpass.private.coffee/api/interpreter',
           'https://maps.mail.ru/osm/tools/overpass/api/interpreter',
           'https://overpass.kumi.systems/api/interpreter')
FAILS = dict.fromkeys(SERVERS, 0)              # ketma-ket xatolar soni
RIVER_Q, CANAL_W, MIN_LAKE_KM2 = 50.0, 0.4, 0.5   # OSM da suv sarfi yoʻq: taxminiy qiymatlar

def overpass(query, deadline):
    """Eng kam xato bergan serverdan boshlab, har biriga bir marta urinadi."""
    body = urllib.parse.urlencode({'data': query}).encode()
    for url in sorted(SERVERS, key=FAILS.get):
        left = deadline - time.time()
        if left <= 0: break
        try:
            req = urllib.request.Request(url, body, {'User-Agent': 'meteo-kuzatuv-fog/1.0', 'Accept': '*/*'})
            with urllib.request.urlopen(req, timeout=min(120, left)) as r: j = json.load(r)
            if 'runtime error' in j.get('remark', ''): raise RuntimeError(j['remark'])
            FAILS[url] = 0
            return j['elements']
        except Exception as ex:
            FAILS[url] += 1
            print(f'  {url}: {ex}', file=sys.stderr, flush=True)
            time.sleep(5)
    return None

def line(geom):
    return [(round(p['lon'], 4), round(p['lat'], 4)) for p in geom if p]

def thin(c, d=0.004):
    out = c[:1]
    for p in c[1:-1]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= d: out.append(p)
    return out + c[-1:] if len(c) > 1 else out

def rings(parts):
    """Relation boʻlaklarini yopiq halqalarga ulaydi; yopilmaganlari tashlanadi."""
    parts = [list(p) for p in parts if len(p) > 1]
    while parts:
        r = parts.pop()
        while r[0] != r[-1]:
            for i, p in enumerate(parts):
                if p[0] == r[-1] or p[-1] == r[-1]:
                    r += (p if p[0] == r[-1] else p[::-1])[1:]; parts.pop(i); break
            else: break
        if r[0] == r[-1] and len(r) >= 4: yield r

def area_km2(r):
    k = 111.32 * math.cos(math.radians(sum(p[1] for p in r) / len(r))) * 110.57
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(r, r[1:]))) / 2 * k

def parse(elements):
    rivers, lakes, canals = [], [], []
    for e in elements:
        tag = e.get('tags', {})
        if tag.get('intermittent') == 'yes' or tag.get('tunnel'): continue
        ww = tag.get('waterway')
        if ww in ('river', 'canal'):
            c = thin(line(e.get('geometry', [])))
            if len(c) < 2: continue
            if ww == 'river': rivers.append(dict(c=c, q=RIVER_Q))
            else: canals.append(dict(c=c, w=CANAL_W, src='osm'))
        elif tag.get('natural') == 'water' and tag.get('water') not in ('river', 'canal', 'wastewater'):
            parts = ([line(e.get('geometry', []))] if e['type'] == 'way' else
                     [line(m.get('geometry', [])) for m in e.get('members', []) if m.get('role') == 'outer'])
            for r in rings(parts):
                a = area_km2(r)
                if a >= MIN_LAKE_KM2: lakes.append(dict(c=thin(r), a=round(a, 2)))
    return rivers, lakes, canals

def extra_geojson():
    """data/water_extra.geojson (ixtiyoriy, qoʻlda chizilgan kanallar/suvlar) -> extra yozuvlari."""
    fp = os.path.join(ROOT, 'data', 'water_extra.geojson')
    if not os.path.exists(fp): return []
    with open(fp, encoding='utf-8') as f: feats = json.load(f).get('features', [])
    out = []
    for ft in feats:
        g = ft.get('geometry') or {}; t = g.get('type'); c = g.get('coordinates')
        w = (ft.get('properties') or {}).get('w', 0.5)
        parts = [c] if t == 'LineString' else c if t == 'MultiLineString' else [c[0]] if t == 'Polygon' else [q[0] for q in c] if t == 'MultiPolygon' else []
        out += [dict(c=[p[:2] for p in q], w=w, poly=t.endswith('Polygon'), src='geojson') for q in parts]
    return out

def fetch_box(s, w, n, e, deadline, depth=0):
    """Katak elementlari yoki None. Olinmasa 4 boʻlakka boʻlinadi; har boʻlak keshga yoziladi."""
    fp = os.path.join(CACHE, f'{s:.3f}_{w:.3f}_{n:.3f}_{e:.3f}.json')
    if os.path.exists(fp):
        with open(fp, encoding='utf-8') as f: return json.load(f)
    ym, xm = (s + n) / 2, (w + e) / 2
    quads = [(s, w, ym, xm), (s, xm, ym, e), (ym, w, n, xm), (ym, xm, n, e)]
    started = any(os.path.exists(os.path.join(CACHE, '%.3f_%.3f_%.3f_%.3f.json' % q)) for q in quads)
    if time.time() > deadline: return None
    els = None
    if not started:
        box = f'({s},{w},{n},{e})'
        print('katak', box, file=sys.stderr, flush=True)
        els = overpass(f'[out:json][timeout:90];(way["waterway"~"^(river|canal)$"]{box};'
                       f'way["natural"="water"]{box};relation["natural"="water"]{box};);out geom;', deadline)
        time.sleep(5)
    if els is None:
        if depth >= 2: return None
        parts = [fetch_box(*q, deadline, depth + 1) for q in quads]
        if any(p is None for p in parts): return None
        els = [x for p in parts for x in p]
    with open(fp + '.tmp', 'w', encoding='utf-8') as f: json.dump(els, f, separators=(',', ':'))
    os.replace(fp + '.tmp', fp)
    return els

def main():
    os.makedirs(CACHE, exist_ok=True)
    seen, missing, deadline = {}, 0, time.time() + BUDGET
    lat = S
    while lat < N:
        lon = W
        while lon < E:
            els = fetch_box(lat, lon, min(lat + STEP, N), min(lon + STEP, E), deadline)
            if els is None: missing += 1
            else:
                for x in els: seen[(x['type'], x['id'])] = x
            lon += STEP
        lat += STEP
    if missing: sys.exit(f'{missing} ta katak olinmadi; yuklanganlari saqlandi, keyingi yurishda davom etadi')
    rivers, lakes, canals = parse(seen.values())
    if not rivers or not lakes: sys.exit('Natija shubhali (daryo yoki koʻl yoʻq); water.json oʻzgartirilmadi')
    manual = []
    if os.path.exists(OUT):   # qoʻlda qoʻshilgan "extra" yozuvlar saqlanadi
        with open(OUT, encoding='utf-8') as f: manual = [x for x in json.load(f).get('extra', []) if x.get('src') not in ('osm', 'geojson')]
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(dict(rivers=rivers, lakes=lakes, extra=manual + extra_geojson() + canals), f, separators=(',', ':'))
    os.replace(OUT + '.tmp', OUT)
    shutil.rmtree(CACHE, ignore_errors=True)   # keyingi rebuild yangidan yuklaydi
    print(f'{OUT}: daryo {len(rivers)}, koʻl {len(lakes)}, kanal {len(canals)}', file=sys.stderr)

if __name__ == '__main__':
    main()
