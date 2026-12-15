#!/usr/bin/env python3
"""Bir martalik ishlov: HydroRIVERS + HydroLAKES (+ ixtiyoriy kanallar GeoJSON) -> data/water.json

Yuklab olish (hydrosheds.org, bepul, CC-BY 4.0):
  HydroRIVERS  -> Asia (shapefile: .shp + .dbf, yoki butun .zip)
  HydroLAKES   -> poligonlar (.shp yoki .zip; .gdb boʻlsa: pip install geopandas pyogrio)
  Kanallar (ixtiyoriy) -> GeoJSON; har obʻyektda "w" (0..1) xossasi boʻlishi mumkin, yoʻq boʻlsa 0.5.

Ishlatish:
  python prep_water.py --rivers HydroRIVERS_v10_as.shp --lakes HydroLAKES_polys_v10.shp \
         [--districts data/districts.json] [--extra kanallar.geojson] [--out data/water.json]

--districts berilsa, faqat tumanlar atrofidagi (chegara + 0.4 gradus) obʻyektlar olinadi: fayl kichik chiqadi.
Natija odatda <2 MB; fetch_fog.py faqat shu faylni oʻqiydi.
"""
import argparse, glob, json, math, os, struct, sys, tempfile, zipfile

def die(msg): sys.exit('XATO: ' + msg)

def sidecar(path, ext):
    """.shp yoniga tegishli .dbf (katta/kichik harfga qaramay)."""
    base = os.path.splitext(path)[0]
    for e in (ext, ext.upper()):
        if os.path.exists(base + e): return base + e
    hit = [p for p in glob.glob(glob.escape(base) + '.*') if p.lower().endswith(ext)]
    return hit[0] if hit else None

class Dbf:
    def __init__(self, path):
        self.f = open(path, 'rb'); h = self.f.read(32)
        if len(h) < 32: die(f'{path}: .dbf buzilgan (juda qisqa)')
        self.n, self.hl, self.rl = struct.unpack('<I', h[4:8])[0], struct.unpack('<H', h[8:10])[0], struct.unpack('<H', h[10:12])[0]
        self.fields = []; off = 1
        while True:
            d = self.f.read(32)
            if not d or d[0] == 0x0D: break
            self.fields.append((d[:11].split(b'\0')[0].decode('latin-1'), chr(d[11]), d[16], off)); off += d[16]
    def get(self, i):
        self.f.seek(self.hl + i * self.rl); r = self.f.read(self.rl); out = {}
        if len(r) < self.rl: return out
        for name, t, ln, off in self.fields:
            raw = r[off:off + ln].decode('latin-1').strip()
            if t in 'NFI':
                try: out[name] = float(raw)
                except ValueError: out[name] = None
            else: out[name] = raw
        return out

def read_shp(path, bbox):
    """Standart kutubxonada .shp oʻqish (PolyLine/Polygon, M va Z variantlari ham). Yields (parts, index)."""
    with open(path, 'rb') as f:
        head = f.read(100)
        if len(head) < 100 or struct.unpack('>i', head[:4])[0] != 9994: die(f'{path}: shapefile emas yoki buzilgan')
        idx = 0
        while True:
            h = f.read(8)
            if len(h) < 8: break
            ln = struct.unpack('>i', h[4:])[0] * 2; c = f.read(min(36, ln))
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

_TMP = []
def unzip(path):
    """.zip ichidan .shp (va .dbf) ni vaqtinchalik papkaga ochadi; .gdb boʻlsa papka yoʻlini qaytaradi."""
    d = tempfile.mkdtemp(prefix='water_'); _TMP.append(d)
    with zipfile.ZipFile(path) as z: z.extractall(d)
    shp = [p for p in glob.glob(os.path.join(d, '**', '*'), recursive=True) if p.lower().endswith('.shp')]
    if shp: return sorted(shp)[0]
    gdb = [p for p in glob.glob(os.path.join(d, '**', '*.gdb'), recursive=True)]
    if gdb: return gdb[0]
    die(f'{path}: zip ichida .shp ham, .gdb ham topilmadi')

def read_any(path, bbox, layer=None):
    """Yields (parts, attrs). .shp/.zip -> standart kutubxona; .gdb/.gpkg/.geojson -> geopandas."""
    if not os.path.exists(path): die(f'fayl topilmadi: {path}')
    if path.lower().endswith('.zip'): path = unzip(path)
    ext = os.path.splitext(path)[1].lower()
    if ext == '.shp':
        dp = sidecar(path, '.dbf'); dbf = Dbf(dp) if dp else None
        if not dbf: print(f'OGOHLANTIRISH: {path} uchun .dbf yoʻq: xossalar (sarf, yuza) topilmaydi', file=sys.stderr)
        for parts, i in read_shp(path, bbox): yield parts, (dbf.get(i) if dbf else {})
        return
    try: import geopandas as gpd
    except ImportError: die(f'{path}: .shp emas, geopandas kerak: pip install geopandas pyogrio')
    g = gpd.read_file(path, layer=layer, bbox=bbox)
    for _, r in g.iterrows():
        geom = r.geometry
        if geom is None or geom.is_empty: continue
        gs = list(geom.geoms) if hasattr(geom, 'geoms') else [geom]; parts = []
        for x in gs:
            if x.geom_type == 'Polygon': parts.append([p[:2] for p in x.exterior.coords])
            elif hasattr(x, 'coords'): parts.append([p[:2] for p in x.coords])
        yield parts, {k: v for k, v in r.items() if k != 'geometry'}

def thin(c, tol=0.004, closed=False):
    c = [(p[0], p[1]) for p in c]; out = [c[0]]
    for p in c[1:-1]:
        if abs(p[0] - out[-1][0]) + abs(p[1] - out[-1][1]) >= tol: out.append(p)
    out.append(c[-1])
    if closed:
        if out[0] != out[-1]: out.append(out[0])
        if len(out) < 4: out = c if len(c) >= 4 else out   # juda kichik poligon: ixchamlanmaydi
    return [[round(x, 4), round(y, 4)] for x, y in out]

def pick(a, *names):
    low = {k.lower(): v for k, v in a.items()}
    for n in names:
        v = low.get(n.lower())
        if v is not None and v == v: return v   # v == v: NaN ni tashlaydi
    return None

def area_km2(ring):
    la = sum(p[1] for p in ring) / len(ring); k = 111.32 * math.cos(math.radians(la)) * 110.57
    return abs(sum(ring[i][0] * ring[(i + 1) % len(ring)][1] - ring[(i + 1) % len(ring)][0] * ring[i][1] for i in range(len(ring))) / 2) * k

def districts_bbox(path, margin):
    xs, ys = [], []
    def walk(c):
        if isinstance(c, (list, tuple)) and len(c) >= 2 and isinstance(c[0], (int, float)): xs.append(c[0]); ys.append(c[1])
        elif isinstance(c, (list, tuple)):
            for z in c: walk(z)
    for f in json.load(open(path, encoding='utf-8')).get('features', []): walk((f.get('geometry') or {}).get('coordinates', []))
    if not xs: die(f'{path}: koordinata topilmadi')
    return (min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--rivers'); ap.add_argument('--lakes'); ap.add_argument('--extra'); ap.add_argument('--districts')
    ap.add_argument('--out', default=os.path.join('data', 'water.json')); ap.add_argument('--bbox', default='55.0,36.0,74.0,46.5', help='minlon,minlat,maxlon,maxlat')
    ap.add_argument('--margin', type=float, default=0.4, help='--districts bilan: chegaradan tashqariga qoʻshiladigan gradus')
    ap.add_argument('--qmin', type=float, default=0.5, help='daryo: oʻrtacha sarf (m3/s) dan kichiklari tashlanadi')
    ap.add_argument('--amin', type=float, default=0.3, help='koʻl/suv ombori: yuza (km2) dan kichiklari tashlanadi')
    ap.add_argument('--layer-rivers'); ap.add_argument('--layer-lakes'); a = ap.parse_args()
    if not (a.rivers or a.lakes or a.extra): ap.error('kamida bittasi kerak: --rivers, --lakes yoki --extra')
    try: bbox = tuple(float(x) for x in a.bbox.split(',')); assert len(bbox) == 4 and bbox[0] < bbox[2] and bbox[1] < bbox[3]
    except (ValueError, AssertionError): die('--bbox "minlon,minlat,maxlon,maxlat" koʻrinishida boʻlsin')
    if a.districts: bbox = districts_bbox(a.districts, a.margin); print('tumanlar atrofi bbox:', ','.join(f'{v:.2f}' for v in bbox))
    out = dict(rivers=[], lakes=[], extra=[], src=dict(bbox=','.join(f'{v:.3f}' for v in bbox), qmin=a.qmin, amin=a.amin))
    if a.rivers:
        n = noq = 0
        for parts, at in read_any(a.rivers, bbox, a.layer_rivers):
            q = pick(at, 'DIS_AV_CMS', 'dis_av_cms', 'Q_AVG', 'dis_m3_pyr'); n += 1
            if q is None: noq += 1; q = 1.0
            if q < a.qmin: continue
            for c in parts:
                if len(c) >= 2: out['rivers'].append(dict(q=round(q, 2), c=thin(c)))
        print(f'daryo uchastkalari: {len(out["rivers"])} (bbox ichida koʻrildi: {n}, sarfsiz: {noq})')
        if n == 0: print('OGOHLANTIRISH: bbox ichida hech narsa yoʻq. Fayl Osiyo (as) ekanini va --bbox ni tekshiring', file=sys.stderr)
        elif noq == n: print('OGOHLANTIRISH: DIS_AV_CMS maydoni topilmadi; hamma uchastka q=1 deb olindi', file=sys.stderr)
    if a.lakes:
        n = seen = 0
        for parts, at in read_any(a.lakes, bbox, a.layer_lakes):
            seen += 1
            if not parts: continue
            ring = max(parts, key=len)
            if len(ring) < 4: continue
            ar = pick(at, 'Lake_area', 'lake_area', 'area_km2'); ar = ar if ar is not None else area_km2(ring)
            if ar < a.amin: continue
            out['lakes'].append(dict(a=round(ar, 2), c=thin(ring, 0.003, True))); n += 1
        print(f'koʻl va suv omborlari: {n} (bbox ichida koʻrildi: {seen})')
        if seen == 0: print('OGOHLANTIRISH: bbox ichida koʻl topilmadi', file=sys.stderr)
    if a.extra:
        gj = json.load(open(a.extra, encoding='utf-8')); n = 0
        for f in gj.get('features', []):
            g = f.get('geometry') or {}; pr = f.get('properties') or {}
            try: w = float(pr.get('w') if pr.get('w') is not None else 0.5)
            except (TypeError, ValueError): w = 0.5
            t = g.get('type'); co = g.get('coordinates')
            lines = [(co, False)] if t == 'LineString' else [(l, False) for l in co] if t == 'MultiLineString' else [(co[0], True)] if t == 'Polygon' else [(p[0], True) for p in co] if t == 'MultiPolygon' else []
            for c, poly in lines:
                if len(c) < 2: continue
                out['extra'].append(dict(w=max(0.0, min(1.0, w)), poly=poly, c=thin(c, closed=poly))); n += 1
        print(f'qoʻshimcha (kanallar va b.): {n}')
    os.makedirs(os.path.dirname(a.out) or '.', exist_ok=True)
    with open(a.out + '.tmp', 'w', encoding='utf-8') as f: json.dump(out, f, separators=(',', ':'))
    os.replace(a.out + '.tmp', a.out)
    kb = os.path.getsize(a.out) / 1024; print(f'yozildi: {a.out} ({kb:.0f} KB)')
    if kb > 5000: print('OGOHLANTIRISH: fayl katta. --districts data/districts.json bering yoki --qmin 2 / --amin 1 qiling', file=sys.stderr)
    for d in _TMP:
        import shutil; shutil.rmtree(d, ignore_errors=True)

if __name__ == '__main__': main()
