"""Yo'ldosh (EUMETView, Meteosat IODC Fog RGB) va GFS ansambl tuman ehtimoli. Faqat standart kutubxona.
Fog RGB faqat TUNDA ishlaydi va past bulutni ham, tumanni ham bir xil ko'rsatadi.
Chegaralar boshlang'ich taxmin: .private/sat_verify.csv yig'ilgach `fetch_fog.py sattune` bilan sozlang."""
import json, math, os, struct, sys, time, urllib.parse, urllib.request, zlib, csv
from datetime import datetime, timezone

WMS = 'https://view.eumetsat.int/geoserver/wms'
BB = (55.5, 36.5, 74.0, 46.5); STEP = 0.04
W, H = round((BB[2] - BB[0]) / STEP), round((BB[3] - BB[1]) / STEP)
TH = dict(gr=float(os.environ.get('SAT_GR', 20)), g=float(os.environ.get('SAT_G', 130)), b=float(os.environ.get('SAT_B', 60)), rhi=float(os.environ.get('SAT_RHI', 50)),
          dmin=float(os.environ.get('SAT_DMIN', 170)), dsat=float(os.environ.get('SAT_DSAT', 45)), dcy=float(os.environ.get('SAT_DCY', 20)))   # d*: kunduzgi (Natural Colour) chegaralar, boshlang'ich taxmin
LAYER = dict(n='msg_iodc:rgb_fog', d='msg_iodc:rgb_natural')   # n = tun (Fog RGB), d = kunduz (Natural Colour RGB)
SUN_DAY = float(os.environ.get('SAT_SUN_DAY', 8))   # Quyosh balandligi shundan baland bo'lsa kunduz rejimi; -3 dan past = tun; oralig'i (alacha) = ma'lumot yo'q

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

def classify(px, th=TH, mode='n'):
    """1 = past bulut/tuman, 0 = ochiq, None = ko'rib bo'lmaydi (baland/sovuq bulut yoki ma'lumot yo'q).
    mode 'd' (kunduz, Natural Colour): oq/och-kulrang (R~G~B, yorqin) = past suv buluti/tuman; jigarrang/yashil yer = ochiq;
    zangori (R past) = qor/muz bulut: ajratib bo'lmaydi (None). Tuman va past bulutni yo'ldosh ajratolmaydi."""
    r, g, b, a = px
    if mode == 'd':
        if a < 128 or r + g + b < 30 or b - r >= th['dcy']: return None
        mx, mn = max(r, g, b), min(r, g, b)
        if mn >= th['dmin'] and mx - mn <= th['dsat']: return 1
        if mx < th['dmin'] and (r - b >= 10 or g - b >= 10): return 0
        return None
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

def download(ts, layer=None):
    q = dict(service='WMS', version='1.1.1', request='GetMap', layers=layer or LAYER['n'], styles='', srs='EPSG:4326',
             bbox=','.join(map(str, BB)), width=W, height=H, format='image/png',
             time=datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:00.000Z'))
    with urllib.request.urlopen(urllib.request.Request(WMS + '?' + urllib.parse.urlencode(q), headers={'User-Agent': 'meteo-kuzatuv-fog/1.0'}), timeout=60) as r:
        return r.read()

def load_sat(path, pix, cens, now_ts, keep_png=None):
    """Oxirgi ~2,5 soatlik tasvirlar -> {vaqt: [[past_bulut_ulushi | None, [r,g,b], 'n'|'d'] har tuman]}.
    Tunda Fog RGB, kunduzi Natural Colour RGB; alacha (Quyosh -3..+SUN_DAY) da ma'lumot yo'q."""
    try: cache = json.load(open(path, encoding='utf-8'))
    except (OSError, ValueError): cache = {}
    if cache.get('n') != len(pix) or cache.get('th') != TH: cache = dict(n=len(pix), th=TH, s={})
    last = int((now_ts - 1200) // 900 * 900); fails = 0
    for ts in range(last, last - 26 * 900, -900):
        if str(ts) in cache['s']: continue
        md = ['n' if sun_elev(c[1], c[0], ts) <= -3 else 'd' if sun_elev(c[1], c[0], ts) >= SUN_DAY else None for c in cens]
        imgs = {}
        for m in sorted(set(x for x in md if x)):
            try:
                raw = download(ts, LAYER[m]); w, h, px = png_rgb(raw)
                if (w, h) != (W, H): raise ValueError('o‘lcham mos emas')
                imgs[m] = px
                if keep_png and ts == last: open(keep_png.replace('.png', f'_{m}.png'), 'wb').write(raw)
            except Exception as e:
                print(f'yo‘ldosh ({m}):', e, file=sys.stderr); fails += 1
        if fails >= 2: break
        if not imgs and any(md): continue
        row = []
        for idx, c, m in zip(pix, cens, md):
            if m not in imgs: row.append([None, None, m]); continue
            px = imgs[m]; cl = [classify(px[i], TH, m) for i in idx]; seen = [v for v in cl if v is not None]
            rgb = [sorted(px[i][k] for i in idx)[len(idx) // 2] for k in range(3)]
            row.append([round(sum(seen) / len(seen), 2) if len(seen) >= 0.6 * len(cl) else None, rgb, m])
        cache['s'][str(ts)] = row
    cache['s'] = {k: v for k, v in cache['s'].items() if now_ts - int(k) < 23400}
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

def tune(path, mode='n'):
    R = [(float(r['obs_vis']) < 1000, (int(r['r']), int(r['g']), int(r['b']), 255)) for r in csv.DictReader(open(path, encoding='utf-8'))]
    ne = sum(e for e, _ in R); print(f'qator: {len(R)}, tuman hodisasi: {ne} (rejim: {"kunduz" if mode == "d" else "tun"})')
    if ne < 30: print('ESLATMA: hodisa kam, tavsiya ishonchsiz')
    res = []
    grid = [(dict(dmin=a, dsat=b_), f'SAT_DMIN={a} SAT_DSAT={b_}') for a in (150, 170, 190, 210) for b_ in (25, 45, 65)] if mode == 'd' else \
           [(dict(gr=gr, g=g), f'SAT_GR={gr} SAT_G={g}') for gr in (0, 10, 20, 30, 45, 60) for g in (90, 110, 130, 150, 170)]
    for kw, name in grid:
        tp = fp = fn = 0
        for ev, px in R:
            c = classify(px, dict(TH, **kw), mode)
            if c is None: continue
            tp += ev and c == 1; fp += c == 1 and not ev; fn += ev and c == 0
        res.append((tp / (tp + fp + fn) if tp + fp + fn else 0, name))
    for sc, name in sorted(res, reverse=True)[:5]: print(f'CSI {sc:.2f}: {name}')
