#!/usr/bin/env python3
"""Tuman monitoringi: METAR + Open-Meteo -> data/fog.json (har 30 daqiqada).
Faqat standart kutubxona. data/districts.json tartibi bilan bir xil tartibda ishlaydi."""
import bisect, json, math, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = lambda *p: os.path.join(ROOT, *p)
UA = {'User-Agent': 'meteo-kuzatuv-fog/1.0'}
R_INFL = 15.0   # km: METAR taʼsiri Gauss shaklida soʻnadi (exp(-(d/R)^2)); 3R dan uzoqda 0. Stansiya joylashgan tumanda vazn = 1
NEAR_KM = 35.0  # km: yaqin stansiya bilan ishonchlilik tekshiruvi radiusi (blend)
TAU_H = 3.0     # soat: METAR taʼsiri prognozda shu tezlikda soʻnadi
UTC = timezone.utc
UZ_BBOX = '37.0,55.9,45.7,73.2'   # lat0,lon0,lat1,lon1: butun Oʻzbekiston (qoʻshni davlatlar ICAO boʻyicha saralanadi)
ICAO_RE = r'UZ[A-Z]{2}'   # 2025-yil 2-oktyabrdan Oʻzbekiston ICAO kodlari UZxx (qoʻshni davlatlar avtomatik chiqib ketadi)

def get(url, tries=3, timeout=40):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as e:
            print('ogohlantirish:', url[:90], e, file=sys.stderr); time.sleep(2 * (i + 1))
    return None

def polys(f):
    g = f['geometry']
    return [g['coordinates']] if g['type'] == 'Polygon' else g['coordinates'] if g['type'] == 'MultiPolygon' else []

def cen(f):  # index.html dagi cen() bilan bir xil
    r = polys(f)[0][0]; xs = [p[0] for p in r]; ys = [p[1] for p in r]
    return ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)

sid = lambda s: s.get('icao') or s['wmo']

def hav(la1, lo1, la2, lo2):
    p = math.pi / 180; x = (lo2 - lo1) * p * math.cos((la1 + la2) * p / 2); y = (la2 - la1) * p
    return 6371 * math.hypot(x, y)

# ---------- METAR ----------
def parse_metar(raw, now):
    tk = raw.split(); icao = tk[0]; d = tk[1]
    day, hh, mm = int(d[:2]), int(d[2:4]), int(d[4:6]); t = None
    for off in (0, -1):
        y, m = now.year, now.month + off
        if m == 0: y, m = y - 1, 12
        try: c = datetime(y, m, day, hh, mm, tzinfo=UTC)
        except ValueError: continue
        if c <= now + timedelta(hours=1): t = c; break
    if t is None: return None
    vis = None
    for x in tk[2:]:
        if x == 'CAVOK': vis = 9999; break
        if re.fullmatch(r'\d{4}', x): vis = int(x); break
    m = re.search(r'\s(M?\d{2})/(M?\d{2})?\s', ' ' + raw + ' ')
    cv = lambda s: None if not s else -int(s[1:]) if s[0] == 'M' else int(s)
    temp, dew = (cv(m.group(1)), cv(m.group(2))) if m else (None, None)
    wx = [x for x in tk[2:] if re.fullmatch(r'[-+]?(VC)?(MI|BC|PR|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|PL|GR|GS|BR|FG|FU|HZ|DU|SA|SQ|DS|SS)+', x)]
    low = any(int(b) <= 50 for a, b in re.findall(r'\b(BKN|OVC)(\d{3})', raw))   # past bulut: baza <= 5000 fut, BKN/OVC
    return dict(icao=icao, t=t, raw=raw, vis=vis if vis is not None else 9999, temp=temp, dew=dew, wx=wx, low=low)

def metar_lines(text, now):
    out = []
    for line in (text or '').splitlines():
        m = re.search(r'\b(' + ICAO_RE + r')\s+\d{6}Z\b.*', line)
        if m:
            try:
                o = parse_metar(m.group(0).rstrip('= ').strip(), now)
                if o: out.append(o)
            except Exception as e: print('METAR oʻqilmadi:', line[:60], e, file=sys.stderr)
    return out

def discover_metar(now):
    """Oʻzbekistondagi BARCHA METAR stansiyalarini avtomatik topadi (stations.json ga bogʻliq emas)."""
    found, obs = {}, {}
    txt = get(f'https://aviationweather.gov/api/data/metar?bbox={UZ_BBOX}&format=json&hours=4')
    try: arr = json.loads(txt) if txt else []
    except ValueError: arr = []
    for r in arr:
        icao = r.get('icaoId') or ''
        if not re.fullmatch(ICAO_RE, icao) or r.get('lat') is None or r.get('lon') is None: continue
        found.setdefault(icao, dict(type='metar', icao=icao, name=r.get('name') or icao, lat=r['lat'], lon=r['lon']))
        for o in metar_lines(r.get('rawOb') or '', now):
            if o['icao'] == icao: obs.setdefault(icao, []).append(o)
    return found, obs

def fetch_metar(stations, now, pre=None):
    pre = pre or {}
    by = {s['icao']: list(pre.get(s['icao'], [])) for s in stations}
    miss = [s['icao'] for s in stations if not by[s['icao']]]
    if miss:
        for o in metar_lines(get(f"https://aviationweather.gov/api/data/metar?ids={','.join(miss)}&format=raw&hours=4"), now):
            if o['icao'] in by: by[o['icao']].append(o)
    for s in stations:  # zaxira: Ogimet
        if by[s['icao']]: continue
        b, e = (now - timedelta(hours=4)).strftime('%Y%m%d%H%M'), now.strftime('%Y%m%d%H%M')
        for o in metar_lines(get(f"https://www.ogimet.com/cgi-bin/getmetar?icao={s['icao']}&begin={b}&end={e}"), now):
            if o['icao'] == s['icao']: by[s['icao']].append(o)
    for k in by:
        seen = {}; [seen.__setitem__(o['t'], o) for o in by[k]]
        by[k] = [seen[t] for t in sorted(seen)]
    return by

# ---------- model ----------
BASE = dict(vis='visibility', T='temperature_2m', Td='dew_point_2m', rh='relative_humidity_2m', ws='wind_speed_10m',
            pr='precipitation', cl='cloud_cover_low', wc='weather_code')
# Qoʻshimcha (ixtiyoriy) maydonlar: yer harorati, tuproq namligi, inversiya qatlami (bosim sathlari), chegara qatlam balandligi.
# Qaysilari mavjudligi birinchi yurishda tekshiriladi (okvars) va keshda saqlanadi — notoʻgʻri nom butun soʻrovni buzmaydi.
EXTRA = dict(st0='soil_temperature_0cm', ts='surface_temperature', sm='soil_moisture_0_to_1cm',
             t950='temperature_950hPa', t925='temperature_925hPa', t900='temperature_900hPa', t850='temperature_850hPa',
             blh='boundary_layer_height')

def probe_extra():
    ok = []
    for k, name in EXTRA.items():
        q = urllib.parse.urlencode(dict(latitude=41.3, longitude=69.2, hourly=name, forecast_hours=2, timezone='GMT'))
        txt = get('https://api.open-meteo.com/v1/forecast?' + q, tries=1, timeout=20)
        try: h = json.loads(txt)['hourly'] if txt else {}
        except (ValueError, KeyError): h = {}
        if name in h and any(x is not None for x in h[name]): ok.append(k)
    print('Qoʻshimcha maydonlar mavjud:', ok, '| yoʻq:', [k for k in EXTRA if k not in ok], file=sys.stderr)
    return ok

def fetch_model(cens, now, cache):
    hour = now.strftime('%Y-%m-%dT%H')
    if cache and cache.get('hour') == hour and len(cache.get('pts', [])) == len(cens) and 'okvars' in cache and 'wc' in cache['pts'][0]: return cache
    okvars = cache['okvars'] if cache and 'okvars' in cache else probe_extra()
    want = dict(BASE, **{k: EXTRA[k] for k in okvars})
    pts, elev, times = [], [], None
    for i in range(0, len(cens), 50):
        ch = cens[i:i + 50]
        q = urllib.parse.urlencode(dict(latitude=','.join(f'{c[1]:.3f}' for c in ch), longitude=','.join(f'{c[0]:.3f}' for c in ch),
            hourly=','.join(want.values()), past_hours=3, forecast_hours=14, timezone='GMT', wind_speed_unit='ms'))
        txt = get('https://api.open-meteo.com/v1/forecast?' + q)
        if not txt: pts = None; break
        j = json.loads(txt); j = j if isinstance(j, list) else [j]
        for r in j:
            h = r['hourly']; times = times or h['time']; elev.append(r.get('elevation') or 0)
            pts.append({k: h.get(v) for k, v in want.items()})
    if pts is None or len(pts) != len(cens):
        if cache and 'okvars' in cache: print('Open-Meteo ishlamadi, eski kesh ishlatildi', file=sys.stderr); return cache
        sys.exit('Open-Meteo maʼlumoti olinmadi')
    return dict(hour=hour, times=times, pts=pts, elev=elev, okvars=okvars)

def fill(v, dflt):
    v = list(v); last = next((x for x in v if x is not None), dflt)
    for i, x in enumerate(v):
        if x is None: v[i] = last
        else: last = x
    return v

def lerp(ts, vs, x, log=False):
    if x <= ts[0]: return vs[0]
    if x >= ts[-1]: return vs[-1]
    i = bisect.bisect_right(ts, x) - 1; f = (x - ts[i]) / (ts[i + 1] - ts[i]); a, b = vs[i], vs[i + 1]
    if log:
        a, b = math.log10(max(a, 50)), math.log10(max(b, 50)); return 10 ** (a + (b - a) * f)
    return a + (b - a) * f

def env(p, x, tt):
    """Qoʻshimcha fizik belgilar: kutilayotgan yer harorati, inversiya gradiyenti, chegara qatlam, tuproq namligi."""
    o = {}; gr = p.get('ts') or p.get('st0')
    if gr: o['tsx'] = min(lerp(tt, gr, min(x + h * 3600, tt[-1])) for h in (0, 1, 2, 3))   # kelgusi 3 soatdagi eng past yer harorati
    el = p.get('elev') or 0
    for lv in (950, 925, 900, 850):   # yer ustidan >=250 m dagi eng past bosim sathi
        ser = p.get(f't{lv}'); dz = 8400 * math.log(1013.25 / lv) - el
        if ser and dz >= 250: o['g'] = (lerp(tt, ser, x) - lerp(tt, p['T'], x)) / dz * 100; break   # K/100 m; >0 = inversiya
    if p.get('blh'): o['blh'] = lerp(tt, p['blh'], x)
    if p.get('sm'): o['sm'] = lerp(tt, p['sm'], x)
    return o

def fogvis(v, T, Td, rh, ws, pr=0, cl=0, wc=0, e=None):
    """Model koʻrinishini tuzatish: asosiy qoidalar + yogʻin + past bulut + yer harorati / inversiya / chegara qatlam."""
    e = e or {}; s = T - Td
    if pr >= 0.2 or wc >= 51: return max(v, 2000)           # yogʻin: namlik tuman emas; xom model koʻrinishi (masalan 116 m) ishonchsiz
    if wc in (45, 48): return min(v, 800)                   # modelning oʻzi tuman deydi
    cap = None
    if cl >= 80:
        if s <= 0.5 and rh >= 98 and ws <= 2: cap = 1500
    elif s <= 0.8 and rh >= 97 and ws <= 2.5: cap = 600
    elif s <= 1.5 and rh >= 94 and ws <= 3.5: cap = 2500
    pos = neg = 0
    if 'tsx' in e: pos += e['tsx'] <= Td + 0.3; neg += e['tsx'] >= Td + 2.5   # yer shudringdan sovuq / iliq
    if 'g' in e:   pos += e['g'] >= 0.0;        neg += e['g'] <= -0.5          # inversiya / kuchli aralashish
    if 'blh' in e: pos += e['blh'] <= 200;      neg += e['blh'] >= 600         # past / baland chegara qatlam
    if 'sm' in e:  pos += e['sm'] >= 0.30                                       # nam tuproq
    if cap is not None:
        if neg >= 2 and pos == 0: return max(v, 5000)       # fizik belgilar qarshi: tuman chiqarilmaydi (xom qiymat ham koʻtariladi)
        if pos >= 2 and neg == 0: cap = max(200, cap * 0.6) # belgilar tasdiqlaydi: quyuqroq tuman
        return min(v, cap)
    if s <= 2.0 and rh >= 92 and ws <= 3.0 and cl < 80 and pos >= 3 and neg == 0: return min(v, 2500)   # qoidalar sezmagan, lekin belgilar kuchli
    if v < 2500 and not (s <= 2.0 and rh >= 92 and ws <= 3.5): return max(v, 5000)   # tuman sharti bajarilmagan: modelning xom past koʻrinishiga ishonmaymiz
    return v

def pip(x, y, ring):
    ins = False; j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]; xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi: ins = not ins
        j = i
    return ins

def home_districts(feats, stations):
    """Har stansiya qaysi tumanga tushishini aniqlaydi (tuman markazi emas, haqiqiy chegara boʻyicha)."""
    h = {}
    for s in stations:
        h[sid(s)] = {i for i, f in enumerate(feats) if any(pip(s['lon'], s['lat'], pl[0]) for pl in polys(f))}
    return h

def blend(lm, t, c, stations, obs_by, live=False, i=None, home=None):
    num = den = 0.0; near = None   # near = (masofa, koʻrinish): 35 km ichidagi eng yaqin yangi kuzatuv
    for s in stations:
        o = obs_by.get(sid(s))
        if not o: continue
        ob = o[-1] if t >= o[-1]['t'] else min(o, key=lambda z: abs((z['t'] - t).total_seconds()))
        d = hav(c[1], c[0], s['lat'], s['lon'])
        age = abs((t - ob['t']).total_seconds()) / 3600   # eskirgan METAR live kadrda ham toʻliq vazn olmaydi
        wd = 1.0 if (home and i in home.get(sid(s), ())) else (math.exp(-(d / R_INFL) ** 2) if d <= 3 * R_INFL else 0.0)
        w = math.exp(-age / TAU_H) * wd
        num += w * math.log10(max(min(ob['vis'], 1e4), 50)); den += w
        if d <= NEAR_KM and age <= 1.5 and (near is None or d < near[0]): near = (d, ob['vis'])
    wt = min(1.0, den)
    # Tumanda oʻz stansiyasi yoʻq, model esa quyuq tuman desa-yu, yaqin (<=35 km) stansiya ochiq havo (>=5 km) koʻrsatsa: modelga toʻliq ishonmaymiz
    if wt < 0.5 and near and near[1] >= 5000 and lm < math.log10(1000):
        lm = 0.4 * lm + 0.6 * math.log10(min(near[1], 1e4))
    if den < 1e-6: return lm
    return (1 - wt) * lm + wt * (num / den)

def iso(t): return t.strftime('%Y-%m-%dT%H:%M:%SZ')

# ---------- SYNOP (METARsiz meteostansiyalar, faqat fakt uchun) ----------

def synop_vis(vv):
    if not vv or not vv.isdigit(): return None
    n = int(vv)
    if n == 0: return 50
    if n <= 50: return n * 100
    if 56 <= n <= 80: return (n - 50) * 1000
    if 81 <= n <= 89: return (30 + (n - 80) * 5) * 1000
    return {90: 50, 91: 50, 92: 200, 93: 500, 94: 1000, 95: 2000, 96: 4000, 97: 10000, 98: 20000, 99: 50000}.get(n)

def parse_synop(line):
    p = line.split(',', 6)
    if len(p) < 7: return None
    try: t = datetime(int(p[1]), int(p[2]), int(p[3]), int(p[4]), int(p[5]), tzinfo=UTC)
    except ValueError: return None
    tk = p[6].replace('=', '').split()
    if 'AAXX' not in tk: return None
    body = tk[tk.index('AAXX') + 3:]
    if len(body) < 2 or len(body[0]) != 5: return None
    ix, vv = body[0][1], body[0][3:5]; vals = {}
    for x in body[2:]:
        if x in ('333', '555'): break
        if len(x) == 5: vals.setdefault(x[0], x)
    def tmp(k):
        x = vals.get(k)
        if not x or x[1] not in '01' or not x[2:].isdigit(): return None
        v = int(x[2:]) / 10; return -v if x[1] == '1' else v
    ww = None; w7 = vals.get('7')
    if w7 and ix == '1' and w7[1:3].isdigit(): ww = int(w7[1:3])
    vis = synop_vis(vv)
    if ww is not None:
        if 40 <= ww <= 49: vis = min(vis, 1000) if vis else 500        # tuman
        elif ww in (10, 11, 12): vis = min(vis, 4900) if vis else 3000  # tumanchalik
    if vis is None: return None
    return dict(t=t, vis=vis, temp=tmp('1'), dew=tmp('2'), ww=ww)

def ncei_obs(wmo, now):
    """Zaxira manba: NOAA NCEI global-hourly (ISD), API kalitsiz. Stansiya id = WMO+'0'+'99999' (USAF+WBAN)."""
    q = urllib.parse.urlencode(dict(dataset='global-hourly', stations=f'{wmo}099999', dataTypes='VIS,TMP,DEW', format='json',
        startDate=(now - timedelta(hours=8)).strftime('%Y-%m-%dT%H:%M:%S'), endDate=now.strftime('%Y-%m-%dT%H:%M:%S')))
    txt = get('https://www.ncei.noaa.gov/access/services/data/v1?' + q, tries=2, timeout=30)
    out = []
    try: rows = json.loads(txt) if txt else []
    except ValueError: rows = []
    def fld(r, k, bad):
        try:
            v, qc = r[k].split(',')[:2]; v = int(v)
            return None if v == bad or qc not in '01459' else v
        except Exception: return None
    for r in rows if isinstance(rows, list) else []:
        try: t = datetime.strptime(r['DATE'][:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=UTC)
        except Exception: continue
        vis = fld(r, 'VIS', 999999)
        if vis is None: continue
        tp, dw = fld(r, 'TMP', 9999), fld(r, 'DEW', 9999)
        out.append(dict(t=t, vis=min(vis, 9999), temp=None if tp is None else tp / 10, dew=None if dw is None else dw / 10, ww=None))
    return out

ISD_URL = 'https://www.ncei.noaa.gov/pub/data/noaa/isd-history.csv'   # NOAA: butun dunyo stansiyalar roʻyxati (CTRY=UZ)

def discover_synop(now, stations, max_idle_days=180, cache_days=7):
    """Oʻzbekistondagi barcha faol SYNOP stansiyalarni NOAA ISD roʻyxatidan avtomatik topadi (stations.json ga qoʻshimcha).
    USAF = WMO+'0', WBAN = 99999 boʻlganlar olinadi; mavjud stansiya yoki METAR aeroportidan 3 km ichidagilar tashlab ketiladi.
    Natija data/synop_stations.json da 7 kun saqlanadi; internet boʻlmasa eski keshdan foydalaniladi."""
    import csv, io
    cp = D('data', 'synop_stations.json'); cache = None
    if os.path.exists(cp):
        try: cache = json.load(open(cp, encoding='utf-8'))
        except ValueError: cache = None
    P = lambda x: datetime.strptime(x, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)
    found = None
    if cache and (now - P(cache['fetched'])).total_seconds() < cache_days * 86400: found = cache['stations']
    else:
        txt = get(ISD_URL, tries=2, timeout=120); found = []
        print('ISD roʻyxati:', 'olinmadi (internet/URL)' if not txt else f'{len(txt)//1024} KB olindi', file=sys.stderr)
        if txt:
            lim = (now - timedelta(days=max_idle_days)).strftime('%Y%m%d'); n_all = n_uz = 0
            for r in csv.DictReader(io.StringIO(txt)):
                n_all += 1; n_uz += r.get('CTRY') == 'UZ'
                try:
                    if r['CTRY'] != 'UZ' or r['WBAN'] != '99999' or not r['USAF'].isdigit() or len(r['USAF']) != 6 or r['USAF'][-1] != '0': continue
                    if (r['END'] or '0') < lim: continue
                    la, lo = float(r['LAT']), float(r['LON'])
                except (KeyError, ValueError): continue
                found.append(dict(type='synop', wmo=r['USAF'][:5], name=(r['STATION NAME'] or r['USAF'][:5]).title() + ' (meteostansiya)', lat=la, lon=lo, auto=True))
            print(f'ISD: jami {n_all} qator, CTRY=UZ: {n_uz} ta, filtrdan oʻtdi: {len(found)} ta', file=sys.stderr)
            if found:
                os.makedirs(D('data'), exist_ok=True)
                with open(cp, 'w', encoding='utf-8') as f: json.dump(dict(fetched=iso(now), stations=found), f, ensure_ascii=False, separators=(',', ':'))
        if not found and cache: found = cache['stations']; print('ISD roʻyxati olinmadi, eski kesh ishlatildi', file=sys.stderr)
    have = {s.get('wmo') for s in stations if s.get('wmo')}
    metar = [s for s in stations if s.get('type', 'metar') == 'metar']
    out = [s for s in found if s['wmo'] not in have and not any(hav(s['lat'], s['lon'], m['lat'], m['lon']) < 3 for m in metar)]
    print(f'SYNOP avto-topildi: {len(found)} ta roʻyxatda, {len(out)} ta yangi qoʻshildi', file=sys.stderr)
    return out

def save_stations(stations):
    """stations.json ni bir qatordan-bir stansiya koʻrinishida qayta yozadi (eskilari oʻz holicha, yangilari oxiriga)."""
    path = D('stations.json')
    try:
        body = ',\n'.join('  ' + json.dumps(x, ensure_ascii=False) for x in stations)
        with open(path + '.tmp', 'w', encoding='utf-8') as f: f.write('[\n' + body + '\n]\n')
        os.replace(path + '.tmp', path)
        print('stations.json yangilandi:', len(stations), 'ta stansiya', file=sys.stderr)
    except OSError as e: print('stations.json yozilmadi:', e, file=sys.stderr)

def fetch_synop(stations, now, per_run=80, min_age=3300):
    """Har stansiya ~soatda bir marta, bir yurishda eng koʻpi per_run ta soʻrov (Ogimetni ortiqcha yuklamaslik uchun)."""
    cp = D('data', 'synop.json'); cache = json.load(open(cp, encoding='utf-8')) if os.path.exists(cp) else {}
    P = lambda s: datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)
    n = 0
    for s in sorted(stations, key=lambda s: cache.get(s['wmo'], {}).get('fetched', '')):
        c = cache.get(s['wmo'], {})
        if c.get('fetched') and (now - P(c['fetched'])).total_seconds() < min_age: continue
        if n >= per_run: break
        n += 1
        b, e = (now - timedelta(hours=7)).strftime('%Y%m%d%H%M'), now.strftime('%Y%m%d%H%M')
        txt = get(f"https://www.ogimet.com/cgi-bin/getsynop?block={s['wmo']}&begin={b}&end={e}", tries=2, timeout=30); time.sleep(1)
        txt = txt or ''
        old = {o['t']: o for o in c.get('obs', [])}
        for line in txt.splitlines():
            try: o = parse_synop(line)
            except Exception as ex: print('SYNOP oʻqilmadi:', line[:60], ex, file=sys.stderr); continue
            if o: old[iso(o['t'])] = dict(t=iso(o['t']), vis=o['vis'], temp=o['temp'], dew=o['dew'], ww=o['ww'])
        if not old:  # Ogimet boʻsh: NCEI (ISD) zaxirasi
            for o in ncei_obs(s['wmo'], now): old[iso(o['t'])] = dict(t=iso(o['t']), vis=o['vis'], temp=o['temp'], dew=o['dew'], ww=None)
        keep = [old[k] for k in sorted(old) if (now - P(k)).total_seconds() < 8 * 3600]
        cache[s['wmo']] = dict(fetched=iso(now), obs=keep)
    with open(cp + '.tmp', 'w', encoding='utf-8') as f: json.dump(cache, f, separators=(',', ':'), ensure_ascii=False)
    os.replace(cp + '.tmp', cp)
    return {w: [dict(o, t=P(o['t'])) for o in c['obs']] for w, c in cache.items() if c.get('obs')}

def verify(stations, obs_by, home, cens, P, mv, now):
    """Har yurishda: modelning (blend qilinmagan) koʻrinishi va METAR faktini data/verify.csv ga yozadi -> chegaralarni sozlash uchun."""
    path = D('data', 'verify.csv'); rows = []
    if os.path.exists(path) and 'soil_moisture' not in open(path, encoding='utf-8').readline(): os.replace(path, D('data', 'verify_old.csv'))   # eski sarlavha
    new = not os.path.exists(path)
    for s in stations:
        o = obs_by.get(sid(s))
        if not o or s.get('type', 'metar') != 'metar': continue
        L = o[-1]
        if (now - L['t']).total_seconds() > 3600: continue
        h = home.get(sid(s)); i = next(iter(h)) if h else min(range(len(cens)), key=lambda k: hav(cens[k][1], cens[k][0], s['lat'], s['lon']))
        x = L['t'].timestamp(); p = P[i]; e = env(p, x, ts_g[0])
        rows.append([iso(L['t']), sid(s), L['vis'], int(mv(p, x)), ' '.join(L.get('wx', [])) or '-', int(L.get('low', False)), round(lerp(ts_g[0], p['pr'], x), 2), round(lerp(ts_g[0], p['cl'], x)),
                     *[('' if k not in e else round(e[k] - (lerp(ts_g[0], p['Td'], x) if k == 'tsx' else 0), 2)) for k in ('tsx', 'g', 'blh', 'sm')]])
    seen = set()
    if not new:
        for l in open(path, encoding='utf-8'): seen.add(tuple(l.split(',')[:2]))
    with open(path, 'a', encoding='utf-8') as f:
        if new: f.write('t,icao,obs_vis,model_vis,obs_wx,obs_low_cloud,model_precip,model_cloud_low,ground_minus_dew,inversion_k_per_100m,blh_m,soil_moisture\n')
        for r in rows:
            if (r[0], r[1]) not in seen: f.write(','.join(map(str, r)) + '\n')

def update_stations():
    """python scripts/fetch_fog.py stations -> stations.json ni NOAA roʻyxati bilan toʻldiradi (mavjud yozuvlar oʻzgarmaydi, yangilari oxiriga qoʻshiladi)."""
    now = datetime.now(UTC); path = D('stations.json')
    stations = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else []
    before = len(stations)
    new = discover_synop(now, stations, cache_days=0)   # keshni chetlab, ISD roʻyxatini yangidan oladi
    if new: stations += new; save_stations(stations)
    c = lambda t: sum(1 for s in stations if s.get('type', 'metar') == t)
    print(f'stations.json: {before} -> {len(stations)} ta (+{len(new)}) | METAR: {c("metar")}, SYNOP: {c("synop")}')
    for s in new: print('  +', s['wmo'], s['name'], s['lat'], s['lon'])

def report():
    """python fetch_fog.py report -> tuman topish aniqligi (METAR vis<1000 = fakt)."""
    import csv
    R = list(csv.DictReader(open(D('data', 'verify.csv'), encoding='utf-8')))
    tp = fp = fn = tn = 0
    for r in R:
        o, m = int(r['obs_vis']) < 1000, int(r['model_vis']) < 1000
        tp += o and m; fn += o and not m; fp += m and not o; tn += not o and not m
    print(f'yozuv: {len(R)} | toʻgʻri topildi: {tp} | oʻtkazib yuborildi: {fn} | yolgʻon tuman: {fp} | toʻgʻri "yoʻq": {tn}')
    if tp + fn: print(f'tuman topish (POD): {tp/(tp+fn):.0%}')
    if tp + fp: print(f'ishonchlilik (1-FAR): {tp/(tp+fp):.0%}')

ts_g = []

def main():
    now = datetime.now(UTC)
    dp = next((p for p in (D('data', 'districts.json'), D('districts.json')) if os.path.exists(p)), None)
    if not dp: sys.exit('districts.json topilmadi (data/ papkasiga qoʻying)')
    feats = json.load(open(dp, encoding='utf-8'))['features']; cens = [cen(f) for f in feats]
    stations = json.load(open(D('stations.json'), encoding='utf-8'))
    found, pre = discover_metar(now)   # barcha METAR avtomatik; stations.json dagi yozuv nomni ustidan bosadi
    have = {s['icao'] for s in stations if s.get('icao')}
    stations += [s for k, s in found.items() if k not in have]
    new = discover_synop(now, stations)   # roʻyxatdagi stansiyalardan tashqari barcha faol SYNOP stansiyalar
    if new:   # yangilarini stations.json ning oʻziga yonma-yon qoʻshib qoʻyamiz (eskilari oʻzgarmaydi) -> bitta fayl
        stations += new; save_stations(stations)
    cp = D('data', 'model.json'); cache = json.load(open(cp)) if os.path.exists(cp) else None
    model = fetch_model(cens, now, cache)
    mst = [s for s in stations if s.get('type', 'metar') == 'metar']; sst = [s for s in stations if s.get('type') == 'synop']
    obs_by = fetch_metar(mst, now, pre); obs_by.update(fetch_synop(sst, now))
    ts = [datetime.strptime(x, '%Y-%m-%dT%H:%M').replace(tzinfo=UTC).timestamp() for x in model['times']]
    ts_g.append(ts)
    DF0 = {'vis': 1e4, 'T': 10, 'Td': 0, 'rh': 50, 'ws': 3, 'pr': 0, 'cl': 50, 'wc': 0}
    prep = lambda p: {k: (fill(v, DF0[k]) if k in DF0 else (fill(v, 0) if v and any(x is not None for x in v) else None)) for k, v in p.items()}
    P = [prep(p) for p in model['pts']]
    for p, el in zip(P, model.get('elev', [0] * len(P))): p['elev'] = el
    n30 = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    live_t = [n30 - timedelta(minutes=30 * k) for k in (4, 3, 2, 1, 0)]; fc_t = [n30 + timedelta(hours=k) for k in range(1, 13)]
    home = home_districts(feats, stations)
    def mv(p, x):
        v = min(max(lerp(ts, p['vis'], x, True), 50), 1e4)
        return fogvis(v, lerp(ts, p['T'], x), lerp(ts, p['Td'], x), lerp(ts, p['rh'], x), lerp(ts, p['ws'], x), lerp(ts, p['pr'], x), lerp(ts, p['cl'], x), lerp(ts, p['wc'], x), env(p, x, ts))
    def frame(t):
        x = t.timestamp(); row = []
        for i, (c, p) in enumerate(zip(cens, P)):
            v = mv(p, x)
            row.append(int(round(10 ** blend(math.log10(max(v, 50)), t, c, stations, obs_by, t <= n30, i, home))))
        return dict(t=iso(t), d=row)
    verify(stations, obs_by, home, cens, P, mv, now)
    metar = []
    for s in stations:
        o = obs_by.get(sid(s))
        if not o and s.get('auto'): continue   # avto-topilgan, maʼlumoti yoʻq stansiya: xaritani ifloslantirmaydi
        if not o:  # METARsiz / maʼlumoti yopiq stansiya: faqat xaritada nuqta sifatida chiqadi
            print('Fakt yoʻq:', sid(s), file=sys.stderr)
            metar.append(dict(icao=sid(s), type='nodata', name=s['name'], lat=s['lat'], lon=s['lon'], raw='', t=None, vis=None, temp=None, dew=None, hist=[])); continue
        L = o[-1]
        if s.get('type') == 'synop':
            metar.append(dict(icao=sid(s), type='synop', name=s['name'], lat=s['lat'], lon=s['lon'], raw='', t=iso(L['t']), vis=L['vis'], temp=L['temp'], dew=L['dew'], hist=[]))
            continue
        hist = []
        for k in (3, 2, 1, 0):
            tg = L['t'] - timedelta(minutes=30 * k); n = min(o, key=lambda z: abs((z['t'] - tg).total_seconds()))
            hist.append(n['vis'] if abs((n['t'] - tg).total_seconds()) <= 1500 else (hist[-1] if hist else L['vis']))
        metar.append(dict(icao=s['icao'], type='metar', name=s['name'], lat=s['lat'], lon=s['lon'], raw=L['raw'], t=iso(L['t']), vis=L['vis'], temp=L['temp'], dew=L['dew'], hist=hist))
    stats = dict(total=len(stations), metar=len(mst), synop=len(sst), auto=sum(1 for s in stations if s.get('auto')),
                 with_data=sum(1 for m in metar if m['type'] in ('metar', 'synop')), no_data=sum(1 for m in metar if m['type'] == 'nodata'))
    print('Stansiyalar:', stats, file=sys.stderr)
    out = dict(updated=iso(now), stats=stats, live=[frame(t) for t in live_t], fcst=[frame(t) for t in fc_t], metar=metar)
    os.makedirs(D('data'), exist_ok=True)
    for path, obj in ((cp, model), (D('data', 'fog.json'), out)):
        with open(path + '.tmp', 'w', encoding='utf-8') as f: json.dump(obj, f, separators=(',', ':'), ensure_ascii=False)
        os.replace(path + '.tmp', path)
    print('tayyor:', len(feats), 'tuman,', sum(m['type'] == 'metar' for m in metar), 'METAR,', sum(m['type'] == 'nodata' for m in metar), 'maʼlumotsiz stansiya,', iso(now))

if __name__ == '__main__':
    update_stations() if sys.argv[1:] == ['stations'] else report() if sys.argv[1:] == ['report'] else main()
