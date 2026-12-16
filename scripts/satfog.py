"""Yo'ldosh (EUMETView, Meteosat IODC Fog RGB) va GFS ansambl tuman ehtimoli. Faqat standart kutubxona.
Fog RGB faqat TUNDA ishlaydi va past bulutni ham, tumanni ham bir xil ko'rsatadi.
Chegaralar boshlang'ich taxmin: .private/sat_verify.csv yig'ilgach `fetch_fog.py sattune` bilan sozlang."""
import json, math, os, struct, sys, time, urllib.parse, urllib.request, zlib, csv
from datetime import datetime, timezone

WMS = 'https://view.eumetsat.int/geoserver/wms'
BB = (55.5, 36.5, 74.0, 46.5); STEP = 0.04
W, H = round((BB[2] - BB[0]) / STEP), round((BB[3] - BB[1]) / STEP)
TH = dict(gr=float(os.environ.get('SAT_GR', 20)), g=float(os.environ.get('SAT_G', 130)), b=float(os.environ.get('SAT_B', 60)), rhi=float(os.environ.get('SAT_RHI', 50)))

def png_rgb(buf):
    """8 bitli, interlace'siz PNG (RGB/RGBA/palitra) -> (w, h, [(r,g,b,a)...])."""
    if buf[:8] != b'\x89PNG\r\n\x1a\n': raise ValueError('PNG emas: ' + buf[:200].decode('latin1'))
    i, idat, pal, trns = 8, b'', None, b''
    while i < len(buf):
        n = struct.unpack('>I', buf[i:i + 4])[0]; k = buf[i + 4:i + 8]; d = buf[i + 8:i + 8 + n]; i += 12 + n
        if k == b'IHDR': w, h, depth, ct, _, _, il = struct.unpack('>IIBBBBB', d)
        elif k == b'PLTE': pal = d
        elif k == b'tRNS': trns = d
        elif k == b'IDAT': idat += d
    if depth != 8 or il or ct not in (2, 3, 6): raise ValueError(f'PNG turi qo‘llanmaydi: {depth}/{ct}/{il}')
    bpp = {2: 3, 3: 1, 6: 4}[ct]; raw = zlib.decompress(idat); line = w * bpp; prev = bytearray(line); out = []; p = 0
    for _ in range(h):
        f = raw[p]; row = bytearray(raw[p + 1:p + 1 + line]); p += line + 1
        for x in range(line):
            a = row[x - bpp] if x >= bpp else 0; b = prev[x]; c = prev[x - bpp] if x >= bpp else 0
            if f == 1: row[x] = (row[x] + a) & 255
            elif f == 2: row[x] = (row[x] + b) & 255
            elif f == 3: row[x] = (row[x] + (a + b) // 2) & 255
            elif f == 4:
                q = a + b - c; pa, pb, pc = abs(q - a), abs(q - b), abs(q - c)
                row[x] = (row[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = row
        for x in range(w):
            if ct == 3:
                j = row[x]; out.append((*pal[3 * j:3 * j + 3], trns[j] if j < len(trns) else 255))
            else:
                v = row[x * bpp:x * bpp + bpp]; out.append((v[0], v[1], v[2], v[3] if bpp == 4 else 255))
    return w, h, out

def sun_elev(lat, lon, ts):
    d = datetime.fromtimestamp(ts, timezone.utc); n = d.timetuple().tm_yday
    dec = math.radians(-23.44 * math.cos(2 * math.pi * (n + 10) / 365))
    ha = math.radians(15 * (d.hour + d.minute / 60 - 12) + lon); la = math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha)))

def classify(px, th=TH):
    """1 = past bulut/tuman, 0 = ochiq, None = ko'rib bo'lmaydi (baland/sovuq bulut yoki ma'lumot yo'q)."""
    r, g, b, a = px
    if a < 128 or r + g + b < 30 or r < th['rhi'] or b < th['b']: return None
    return 1 if g >= th['g'] and g - r >= th['gr'] else 0

def district_pixels(feats, polys, pip, cens):
    out = []
    for f, c in zip(feats, cens):
        idx = []
        for pl in polys(f):
            ring = pl[0]; xs = [q[0] for q in ring]; ys = [q[1] for q in ring]
            for y in range(max(0, int((BB[3] - max(ys)) / STEP)), min(H, int((BB[3] - min(ys)) / STEP) + 1)):
                for x in range(max(0, int((min(xs) - BB[0]) / STEP)), min(W, int((max(xs) - BB[0]) / STEP) + 1)):
                    if pip(BB[0] + (x + .5) * STEP, BB[3] - (y + .5) * STEP, ring): idx.append(y * W + x)
        if not idx: idx = [min(H - 1, max(0, int((BB[3] - c[1]) / STEP))) * W + min(W - 1, max(0, int((c[0] - BB[0]) / STEP)))]
        out.append(idx)
    return out

def download(ts):
    q = dict(service='WMS', version='1.1.1', request='GetMap', layers='msg_iodc:rgb_fog', styles='', srs='EPSG:4326',
             bbox=','.join(map(str, BB)), width=W, height=H, format='image/png',
             time=datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:00.000Z'))
    with urllib.request.urlopen(urllib.request.Request(WMS + '?' + urllib.parse.urlencode(q), headers={'User-Agent': 'meteo-kuzatuv-fog/1.0'}), timeout=60) as r:
        return r.read()

def load_sat(path, pix, cens, now_ts, keep_png=None):
    """Oxirgi ~2,5 soatlik tasvirlar -> {vaqt: [[past_bulut_ulushi | None, [r,g,b]] har tuman]}."""
    try: cache = json.load(open(path, encoding='utf-8'))
    except (OSError, ValueError): cache = {}
    if cache.get('n') != len(pix) or cache.get('th') != TH: cache = dict(n=len(pix), th=TH, s={})
    last = int((now_ts - 1200) // 900 * 900); fails = 0
    for ts in range(last, last - 10 * 900, -900):
        if str(ts) in cache['s']: continue
        if all(sun_elev(c[1], c[0], ts) > -3 for c in cens): continue   # kunduz/shom: Fog RGB yaroqsiz
        try:
            raw = download(ts); w, h, px = png_rgb(raw)
            if (w, h) != (W, H): raise ValueError('o‘lcham mos emas')
        except Exception as e:
            print('yo‘ldosh:', e, file=sys.stderr); fails += 1
            if fails >= 2: break
            continue
        if keep_png and ts == last: open(keep_png, 'wb').write(raw)
        row = []
        for idx, c in zip(pix, cens):
            if sun_elev(c[1], c[0], ts) > -3: row.append([None, None]); continue
            cl = [classify(px[i]) for i in idx]; seen = [v for v in cl if v is not None]
            rgb = [sorted(px[i][k] for i in idx)[len(idx) // 2] for k in range(3)]
            row.append([round(sum(seen) / len(seen), 2) if len(seen) >= 0.6 * len(cl) else None, rgb])
        cache['s'][str(ts)] = row
    cache['s'] = {k: v for k, v in cache['s'].items() if now_ts - int(k) < 10800}
    with open(path, 'w', encoding='utf-8') as f: json.dump(cache, f, separators=(',', ':'))
    return {int(k): v for k, v in cache['s'].items()}

def sat_at(sat, i, x, now_ts):
    """t vaqt uchun (ulush, vazn). O'tgan vaqt: 30 daqiqagacha yaqin tasvir. Prognoz: oxirgi tasvir 2 soatlik so'nish bilan."""
    if not sat: return None, 0.0
    if x <= now_ts:
        k = min(sat, key=lambda t: abs(t - x))
        return (sat[k][i][0], 1.0) if abs(k - x) <= 1800 else (None, 0.0)
    k = max(sat); age = (x - k) / 3600
    return (sat[k][i][0], math.exp(-age / 2)) if age <= 4 and now_ts - k <= 3600 else (None, 0.0)

def apply_sat(vis, frac, w, humid, station_wt):
    """Stansiya kuzatuvi kuchli joyda (station_wt -> 1) yo'ldosh ta'siri kamayadi."""
    if frac is None or w <= 0: return vis
    w *= 1 - station_wt
    if frac <= 0.1 and vis < 3000: k, tgt = 0.8 * w, 3000
    elif frac >= 0.5 and humid and vis > 600: k, tgt = 0.6 * w * frac, 600
    else: return vis
    return max(vis, 50) ** (1 - k) * tgt ** k

def load_ens(path, cens, now_ts):
    """GFS 0.25° ansambli (31 a'zo): ko'rinish < 1000 m bo'lgan a'zolar ulushi."""
    sig = [[round(c[0], 2), round(c[1], 2)] for c in cens]
    try: c0 = json.load(open(path, encoding='utf-8'))
    except (OSError, ValueError): c0 = {}
    if c0.get('sig') == sig and now_ts - c0['at'] < 6 * 3600: return c0
    times, prob = None, []
    try:
        for i in range(0, len(cens), 50):
            ch = cens[i:i + 50]
            q = urllib.parse.urlencode(dict(latitude=','.join(f'{c[1]:.3f}' for c in ch), longitude=','.join(f'{c[0]:.3f}' for c in ch),
                hourly='visibility', models='gfs025', past_hours=6, forecast_hours=19, timezone='GMT'))
            with urllib.request.urlopen('https://ensemble-api.open-meteo.com/v1/ensemble?' + q, timeout=60) as r: j = json.load(r)
            for p in (j if isinstance(j, list) else [j]):
                h = p['hourly']; times = times or h['time']; mem = [v for k, v in h.items() if k.startswith('visibility')]
                col = []
                for vals in zip(*mem):
                    ok = [v for v in vals if v is not None]
                    col.append(round(sum(v < 1000 for v in ok) / len(ok), 2) if len(ok) >= 10 else None)
                prob.append(col)
        if len(prob) != len(cens): raise ValueError('nuqtalar soni mos emas')
    except Exception as e:
        print('ansambl olinmadi:', e, file=sys.stderr)
        return c0 if c0.get('sig') == sig and now_ts - c0['at'] < 12 * 3600 else None
    out = dict(sig=sig, at=now_ts, ts=[datetime.strptime(t, '%Y-%m-%dT%H:%M').replace(tzinfo=timezone.utc).timestamp() for t in times], p=prob)
    with open(path, 'w', encoding='utf-8') as f: json.dump(out, f, separators=(',', ':'))
    return out

def ens_at(ens, i, x):
    if not ens: return None
    k = min(range(len(ens['ts'])), key=lambda j: abs(ens['ts'][j] - x))
    return ens['p'][i][k] if abs(ens['ts'][k] - x) <= 3600 else None

def log_verify(path, rows):
    """rows: (vaqt, stansiya, ko'rinish, r, g, b)."""
    seen = set()
    if os.path.exists(path): seen = {tuple(l.split(',')[:2]) for l in open(path, encoding='utf-8')}
    with open(path, 'a', encoding='utf-8') as f:
        if not seen: f.write('t,id,obs_vis,r,g,b\n')
        for r in rows:
            if (str(r[0]), str(r[1])) not in seen: f.write(','.join(map(str, r)) + '\n')

def tune(path):
    R = [(float(r['obs_vis']) < 1000, (int(r['r']), int(r['g']), int(r['b']), 255)) for r in csv.DictReader(open(path, encoding='utf-8'))]
    ne = sum(e for e, _ in R); print(f'qator: {len(R)}, tuman hodisasi: {ne}')
    if ne < 30: print('ESLATMA: hodisa kam, tavsiya ishonchsiz')
    res = []
    for gr in (0, 10, 20, 30, 45, 60):
        for g in (90, 110, 130, 150, 170):
            tp = fp = fn = 0
            for ev, px in R:
                c = classify(px, dict(TH, gr=gr, g=g))
                if c is None: continue
                tp += ev and c == 1; fp += c == 1 and not ev; fn += ev and c == 0
            res.append((tp / (tp + fp + fn) if tp + fp + fn else 0, gr, g))
    for s, gr, g in sorted(res, reverse=True)[:5]: print(f'CSI {s:.2f}: SAT_GR={gr} SAT_G={g}')
