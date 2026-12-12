#!/usr/bin/env python3
"""Tuman monitoringi: METAR + Open-Meteo -> data/fog.json (har 30 daqiqada).
Faqat standart kutubxona. data/districts.json tartibi bilan bir xil tartibda ishlaydi."""
import bisect, json, math, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = lambda *p: os.path.join(ROOT, *p)
UA = {'User-Agent': 'meteo-kuzatuv-fog/1.0'}
R_INFL = 10.0   # km: METAR faqat stansiyadan shu masofagacha; undan uzoqda sof model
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
    return dict(icao=icao, t=t, raw=raw, vis=vis if vis is not None else 9999, temp=temp, dew=dew)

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
def fetch_model(cens, now, cache):
    hour = now.strftime('%Y-%m-%dT%H')
    if cache and cache.get('hour') == hour and len(cache.get('pts', [])) == len(cens): return cache
    pts, times = [], None
    for i in range(0, len(cens), 50):
        ch = cens[i:i + 50]
        q = urllib.parse.urlencode(dict(latitude=','.join(f'{c[1]:.3f}' for c in ch), longitude=','.join(f'{c[0]:.3f}' for c in ch),
            hourly='visibility,temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m', past_hours=3, forecast_hours=14,
            timezone='GMT', wind_speed_unit='ms'))
        txt = get('https://api.open-meteo.com/v1/forecast?' + q)
        if not txt: pts = None; break
        j = json.loads(txt); j = j if isinstance(j, list) else [j]
        for r in j:
            h = r['hourly']; times = times or h['time']
            pts.append({k: h[v] for k, v in dict(vis='visibility', T='temperature_2m', Td='dew_point_2m', rh='relative_humidity_2m', ws='wind_speed_10m').items()})
    if pts is None or len(pts) != len(cens):
        if cache: print('Open-Meteo ishlamadi, eski kesh ishlatildi', file=sys.stderr); return cache
        sys.exit('Open-Meteo maʼlumoti olinmadi')
    return dict(hour=hour, times=times, pts=pts)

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

def fogvis(v, T, Td, rh, ws):
    """Model koʻrinishini fizik belgilar bilan tuzatish (chegaralarni sozlash mumkin)."""
    s = T - Td
    if s <= 0.8 and rh >= 97 and ws <= 2.5: return min(v, 600)
    if s <= 1.5 and rh >= 94 and ws <= 3.5: return min(v, 2500)
    return v

def blend(lm, t, c, stations, obs_by, live=False):
    num = den = 0.0
    for s in stations:
        o = obs_by.get(sid(s))
        if not o: continue
        ob = o[-1] if t >= o[-1]['t'] else min(o, key=lambda z: abs((z['t'] - t).total_seconds()))
        d = hav(c[1], c[0], s['lat'], s['lon']); age = 0 if live else max(0, (t - ob['t']).total_seconds() / 3600)
        w = math.exp(-age / TAU_H) if d <= R_INFL else 0.0
        num += w * math.log10(max(min(ob['vis'], 1e4), 50)); den += w
    if den < 1e-6: return lm
    wt = min(1.0, den); return (1 - wt) * lm + wt * (num / den)

def iso(t): return t.strftime('%Y-%m-%dT%H:%M:%SZ')

# ---------- SYNOP (METARsiz meteostansiyalar, faqat fakt uchun) ----------
sid = lambda s: s.get('icao') or s['wmo']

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

def fetch_synop(stations, now, per_run=40, min_age=3300):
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

def main():
    now = datetime.now(UTC)
    dp = next((p for p in (D('data', 'districts.json'), D('districts.json')) if os.path.exists(p)), None)
    if not dp: sys.exit('districts.json topilmadi (data/ papkasiga qoʻying)')
    feats = json.load(open(dp, encoding='utf-8'))['features']; cens = [cen(f) for f in feats]
    stations = json.load(open(D('stations.json'), encoding='utf-8'))
    found, pre = discover_metar(now)   # barcha METAR avtomatik; stations.json dagi yozuv nomni ustidan bosadi
    have = {s['icao'] for s in stations if s.get('icao')}
    stations += [s for k, s in found.items() if k not in have]
    cp = D('data', 'model.json'); cache = json.load(open(cp)) if os.path.exists(cp) else None
    model = fetch_model(cens, now, cache)
    mst = [s for s in stations if s.get('type', 'metar') == 'metar']; sst = [s for s in stations if s.get('type') == 'synop']
    obs_by = fetch_metar(mst, now, pre); obs_by.update(fetch_synop(sst, now))
    ts = [datetime.strptime(x, '%Y-%m-%dT%H:%M').replace(tzinfo=UTC).timestamp() for x in model['times']]
    P = [{k: fill(p[k], {'vis': 1e4, 'T': 10, 'Td': 0, 'rh': 50, 'ws': 3}[k]) for k in p} for p in model['pts']]
    n30 = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    live_t = [n30 - timedelta(minutes=30 * k) for k in (4, 3, 2, 1, 0)]; fc_t = [n30 + timedelta(hours=k) for k in range(1, 13)]
    def frame(t):
        x = t.timestamp(); row = []
        for c, p in zip(cens, P):
            v = min(max(lerp(ts, p['vis'], x, True), 50), 1e4)
            v = fogvis(v, lerp(ts, p['T'], x), lerp(ts, p['Td'], x), lerp(ts, p['rh'], x), lerp(ts, p['ws'], x))
            row.append(int(round(10 ** blend(math.log10(max(v, 50)), t, c, stations, obs_by, t <= n30))))
        return dict(t=iso(t), d=row)
    metar = []
    for s in stations:
        o = obs_by.get(sid(s))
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
    out = dict(updated=iso(now), live=[frame(t) for t in live_t], fcst=[frame(t) for t in fc_t], metar=metar)
    os.makedirs(D('data'), exist_ok=True)
    for path, obj in ((cp, model), (D('data', 'fog.json'), out)):
        with open(path + '.tmp', 'w', encoding='utf-8') as f: json.dump(obj, f, separators=(',', ':'), ensure_ascii=False)
        os.replace(path + '.tmp', path)
    print('tayyor:', len(feats), 'tuman,', sum(m['type'] == 'metar' for m in metar), 'METAR,', sum(m['type'] == 'nodata' for m in metar), 'maʼlumotsiz stansiya,', iso(now))

if __name__ == '__main__':
    main()
