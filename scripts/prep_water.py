#!/usr/bin/env python3
"""Bir martalik ishlov: HydroRIVERS + HydroLAKES (+ ixtiyoriy kanallar GeoJSON) -> data/water.json

Yuklab olish (hydrosheds.org, bepul, CC-BY 4.0):
  HydroRIVERS  -> Asia (shapefile, .shp + .dbf)
  HydroLAKES   -> poligonlar (.shp boʻlsa standart kutubxona yetadi; .gdb boʻlsa: pip install geopandas pyogrio)
  Kanallar (ixtiyoriy) -> GeoJSON (masalan JRC Global Surface Water dan vektorlashtirilgan, yoki qoʻlda chizilgan);
                          har obʻyektda "w" (0..1, suv taʼsiri kuchi) xossasi boʻlishi mumkin, yoʻq boʻlsa 0.5.

Ishlatish:
  python prep_water.py --rivers HydroRIVERS_v10_as.shp --lakes HydroLAKES_polys_v10.shp [--extra kanallar.geojson] [--out data/water.json]

Natija kichik (odatda <2 MB); fetch_fog.py faqat shu faylni oʻqiydi.
"""
import argparse, json, math, os, struct, sys

def read_dbf_field_names(path):
    with open(path, 'rb') as f:
        h = f.read(32); n_fields = (struct.unpack('<H', h[8:10])[0] - 33) // 32
        return [f.read(32)[:11].split(b'\0')[0].decode('latin-1') for _ in range(n_fields)]

class Dbf:
    def __init__(self, path):
        self.f = open(path, 'rb'); h = self.f.read(32)
        self.n, self.hl, self.rl = struct.unpack('<I', h[4:8])[0], struct.unpack('<H', h[8:10])[0], struct.unpack('<H', h[10:12])[0]
        self.fields = []; off = 1
        while True:
            d = self.f.read(32)
            if not d or d[0] == 0x0D: break
            self.fields.append((d[:11].split(b'\0')[0].decode('latin-1'), chr(d[11]), d[16], off)); off += d[16]
    def get(self, i):
        self.f.seek(self.hl + i * self.rl); r = self.f.read(self.rl); out = {}
        for name, t, ln, off in self.fields:
            raw = r[off:off + ln].decode('latin-1').strip()
            if t in 'NF':
                try: out[name] = float(raw)
                except ValueError: out[name] = None
            else: out[name] = raw
        return out

def read_shp(path, bbox):
    """Standart kutubxonada .shp oʻqish (PolyLine/Polygon). Yields (parts, index). bbox = (minx, miny, maxx, maxy) dan tashqaridagilar oʻtkazib yuboriladi."""
    with open(path, 'rb') as f:
        f.read(100); idx = 0
        while True:
            h = f.read(8)
            if len(h) < 8: break
            ln = struct.unpack('>i', h[4:])[0] * 2; c = f.read(min(36, ln))   # avval faqat tur va chegara qutisi; tashqaridagilar oʻqilmasdan oʻtkaziladi (katta fayllarda tez)
            st = struct.unpack('<i', c[:4])[0] if len(c) >= 4 else 0
            if st in (3, 5, 13, 15, 23, 25) and len(c) == 36:
                x0, y0, x1, y1 = struct.unpack('<4d', c[4:36])
                if x1 < bbox[0] or x0 > bbox[2] or y1 < bbox[1] or y0 > bbox[3]: f.seek(ln - 36, 1)
                else:
                    c += f.read(ln - 36)
                    npart, npt = struct.unpack('<2i', c[36:44]); parts = list(struct.unpack(f'<{npart}i', c[44:44 + 4 * npart]))
                    o = 44 + 4 * npart; pts = struct.unpack(f'<{2 * npt}d', c[o:o + 16 * npt]); pts = list(zip(pts[0::2], pts[1::2]))
                    parts.append(npt); yield [pts[parts[k]:parts[k + 1]] for k in range(npart)], idx
            else: f.seek(ln - len(c), 1)
            idx += 1

def read_any(path, bbox, layer=None):
    """Yields (parts, attrs, is_polygon). .shp -> standart kutubxona; .gdb/.gpkg/.geojson -> geopandas."""
    ext = os.path.splitext(path)[1].lower()
    if ext == '.shp':
        dbf = Dbf(os.path.splitext(path)[0] + '.dbf')
        for parts, i in read_shp(path, bbox): yield parts, dbf.get(i), None
        return
    try: import geopandas as gpd
    except ImportError: sys.exit(f'{path}: .shp emas. geopandas kerak: pip install geopandas pyogrio')
    g = gpd.read_file(path, layer=layer, bbox=bbox)
    for _, r in g.iterrows():
        geom = r.geometry
        if geom is None: continue
        gs = list(geom.geoms) if hasattr(geom, 'geoms') else [geom]; parts = []
        for x in gs: parts.append(list(x.exterior.coords) if x.geom_type == 'Polygon' else list(x.coords))
        yield parts, {k: v for k, v in r.items() if k != 'geometry'}, None

def thin(c, tol=0.004):
    out = [c[0]]
    for p in c[1:-1]:
        if abs(p[0] - out[-1][0]) + abs(p[1] - out[-1][1]) >= tol: out.append(p)
    out.append(c[-1]); return [[round(x, 4), round(y, 4)] for x, y in out]

def pick(a, *names):
    low = {k.lower(): v for k, v in a.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] is not None: return low[n.lower()]
    return None

def area_km2(ring):
    la = sum(p[1] for p in ring) / len(ring); k = 111.32 * math.cos(math.radians(la)) * 110.57
    return abs(sum(ring[i][0] * ring[(i + 1) % len(ring)][1] - ring[(i + 1) % len(ring)][0] * ring[i][1] for i in range(len(ring))) / 2) * k

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--rivers'); ap.add_argument('--lakes'); ap.add_argument('--extra')
    ap.add_argument('--out', default=os.path.join('data', 'water.json')); ap.add_argument('--bbox', default='55.0,36.0,74.0,46.5', help='minlon,minlat,maxlon,maxlat')
    ap.add_argument('--qmin', type=float, default=0.5, help='daryo: oʻrtacha sarf (m3/s) dan kichiklari tashlanadi')
    ap.add_argument('--amin', type=float, default=0.3, help='koʻl/suv ombori: yuza (km2) dan kichiklari tashlanadi')
    ap.add_argument('--layer-rivers'); ap.add_argument('--layer-lakes'); a = ap.parse_args()
    bbox = tuple(float(x) for x in a.bbox.split(',')); out = dict(rivers=[], lakes=[], extra=[], src=dict(bbox=a.bbox, qmin=a.qmin, amin=a.amin))
    if a.rivers:
        n = noq = 0
        for parts, at, _ in read_any(a.rivers, bbox, a.layer_rivers):
            q = pick(at, 'DIS_AV_CMS', 'dis_av_cms'); n += 1
            if q is None: noq += 1; q = 1.0
            if q < a.qmin: continue
            for c in parts:
                if len(c) >= 2: out['rivers'].append(dict(q=round(q, 2), c=thin(c)))
        print(f'daryo uchastkalari: {len(out["rivers"])} (bbox ichida koʻrildi: {n}, sarfsiz: {noq})')
        if n and noq == n: print('OGOHLANTIRISH: DIS_AV_CMS maydoni topilmadi; hamma uchastka q=1 deb olindi', file=sys.stderr)
    if a.lakes:
        n = 0
        for parts, at, _ in read_any(a.lakes, bbox, a.layer_lakes):
            ring = max(parts, key=len)
            ar = pick(at, 'Lake_area', 'lake_area'); ar = ar if ar is not None else area_km2(ring)
            if ar < a.amin or len(ring) < 4: continue
            out['lakes'].append(dict(a=round(ar, 2), c=thin(ring, 0.003))); n += 1
        print(f'koʻl va suv omborlari: {n}')
    if a.extra:
        gj = json.load(open(a.extra, encoding='utf-8')); n = 0
        for f in gj.get('features', []):
            g = f.get('geometry') or {}; w = float((f.get('properties') or {}).get('w', 0.5)); t = g.get('type'); co = g.get('coordinates')
            lines = [(co, False)] if t == 'LineString' else [(l, False) for l in co] if t == 'MultiLineString' else [(co[0], True)] if t == 'Polygon' else [(p[0], True) for p in co] if t == 'MultiPolygon' else []
            for c, poly in lines:
                c = [p[:2] for p in c]; out['extra'].append(dict(w=w, poly=poly, c=thin(c))); n += 1
        print(f'qoʻshimcha (kanallar va b.): {n}')
    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    with open(a.out, 'w', encoding='utf-8') as f: json.dump(out, f, separators=(',', ':'))
    print(f'yozildi: {a.out} ({os.path.getsize(a.out) / 1024:.0f} KB)')

if __name__ == '__main__': main()
