#!/usr/bin/env python3
"""Tuman monitoringi: METAR + Open-Meteo -> data/fog.json (har 30 daqiqada).
Faqat standart kutubxona. Rejimlar: (boʻsh)=asosiy yurish | stations | hide | names | geo | report | score [--thr 1000] | tune data/districts.json tartibi bilan bir xil tartibda ishlaydi."""
import bisect, hashlib, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import satfog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIV = '.private'   # SYNOP bilan bogʻliq hamma narsa shu yerda: fog.json, data/ va stations.json ga CHIQMAYDI; workflow uni actions/cache bilan saqlaydi
def PD(name):
    os.makedirs(os.path.join(ROOT, PRIV), exist_ok=True); return os.path.join(ROOT, PRIV, name)
D = lambda *p: os.path.join(ROOT, *p)
UA = {'User-Agent': 'meteo-kuzatuv-fog/1.0'}
R_INFL = 15.0   # km: METAR taʼsiri Gauss shaklida soʻnadi (exp(-(d/R)^2)); 3R dan uzoqda 0. Stansiya joylashgan tumanda vazn = 1
LIVE_H = int(os.environ.get('FOG_LIVE_H', '6'))   # soat: Jonli kuzatuv tarixi (30 daqiqalik kadrlar: LIVE_H*2+1 ta)
LIVE_KM = float(os.environ.get('FOG_LIVE_KM', '1000'))   # km: JONLI rejimda stansiyasiz tuman qiymati haqiqiy stansiyalar (METAR/SYNOP) oraligʻida interpolyatsiya qilinadi; 1000 = chegara yoʻq, hamma tuman toʻladi (uzoq boʻlsa ishonchlilik kamayadi)
R_WIDE = 40.0; W_FAR = 0.5; WIDE_KM = 80.0   # km: stansiyasiz tumanlarga kengaytirilgan tuzatma (oraliq muvofiqlashtirish)
NEAR_KM = 15.0  # km: yaqin stansiya bilan ishonchlilik tekshiruvi radiusi (blend). Oldin 35 edi: tumanni ochiq aeroport 'oʻchirib' yuborardi
NEAR_W = 0.3    # yaqin stansiya tomon tortish vazni (oldin 0.6)
S_BIAS = 0.5    # K: model 2 m da vodiy/tun sharoitida quruqroq: T-Td ayirmasidan shuncha ayriladi (verify.csv bilan sozlang)
DRY_S, DRY_RH = 3.0, 85
TPI_BASIN, TPI_RIDGE = -40.0, 60.0   # m: atrofdan (5-10 km) shuncha pastda = sovuq havo toʻplanadigan pastlik; yuqorida = yonbagʻir/tepalik
RW = 4.0        # km: suv taʼsiri masofasi (Gauss): exp(-(d/RW)^2)
DZ0 = 250.0     # m: stansiya va tuman balandligi farqi shundan oshsa, METAR vazni kamayadi
RING_KM = (5.0, 10.0)   # shundan quruq boʻlsa model koʻrinishi 5 km+ ga koʻtariladi
TAU_H = 3.0     # soat: kuzatuv tuzatmasining bazaviy soʻnishi; adaptive_tau() uni TAU_MIN..TAU_MAX oraligʻida oʻzgartiradi
TAU_MIN, TAU_MAX = 1.5, 8.0
MODEL_TTL_H = float(os.environ.get('FOG_MODEL_TTL_H', '6'))   # model keshi: modellar ~6 soatda yangilanadi, shuning uchun har soat emas
MODEL_VER = 3       # kesh formati; oshirilsa kesh yangidan olinadi
MODELS = tuple(m for m in os.environ.get('FOG_MODELS', 'ecmwf_ifs025,gfs_global,icon_global').split(',') if m)   # konsensus uchun qoʻshimcha modellar ('' = oʻchirish)
HOLD = {x for x in os.environ.get('FOG_HOLDOUT', '').split(',') if x}   # faqat baholash uchun, kalibrlash/tuzatmaga kirmaydigan stansiyalar (masalan UZTT,UZSS)
LONELY_W, AGREE_W = 0.15, 0.4   # konsensus: yolgʻiz model tumani / hamma boshqa modellar tumani tomon tortish
_F = lambda n: os.environ.get(n, '1') not in ('0', '', 'false', 'no')
CONSENSUS = _F('FOG_CONSENSUS')
GEOMEAN, TAU_ADAPT, NEWSIGNS, TREND_TAF, DIURN_ON = _F('FOG_GEOMEAN'), _F('FOG_TAU_ADAPTIVE'), _F('FOG_NEWSIGNS'), _F('FOG_TREND_TAF'), _F('FOG_DIURN')   # har biri 0 bilan oʻchiriladi
TAG = os.environ.get('FOG_TAG', '')   # shadow rejim: FOG_TAG=_new -> data/fog_new.json va alohida arxivlar; asosiy fog.json ga tegmaydi
def PT(name): b, e = os.path.splitext(name); return PD(b + TAG + e)
DF0 = {'vis': 1e4, 'T': 10, 'Td': 0, 'rh': 50, 'ws': 3, 'pr': 0, 'cl': 50, 'wc': 0}
UTC = timezone.utc
UZ_BBOX = '34.0,52.0,48.5,76.5'   # kengaytirilgan: qoʻshni davlatlar stansiyalari ham (Mashhad, Turkmaniston, Qirgʻiziston, Tojikiston, Qozogʻiston, Afgʻoniston)
NEIGH_KM = float(os.environ.get('FOG_NEIGH_KM', '200'))   # chet el stansiyasi tuman markazidan shu masofagacha olinadi
UZC = []   # tuman markazlari (main to'ldiradi)
near_uz = lambda la, lo: not UZC or min(hav(c[1], c[0], la, lo) for c in UZC) <= NEIGH_KM   # lat0,lon0,lat1,lon1: butun Oʻzbekiston (qoʻshni davlatlar ICAO boʻyicha saralanadi)
ICAO_RE = r'(?:UZ|UC|UT|UA|OA|OI)[A-Z]{2}'   # qo'shnilar ham; 2025-yil 2-oktyabrdan Oʻzbekiston ICAO kodlari UZxx (qoʻshni davlatlar avtomatik chiqib ketadi)

def get(url, tries=3, timeout=40):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as e:
            print('ogohlantirish:', url[:90], e, file=sys.stderr); time.sleep(2 * (i + 1))
    return None

# ---------- Open-Meteo: limitni asrash ----------
# Bepul tarif: ~600/daqiqa, 5000/soat, 10000/kun. Bitta soʻrov "vazni" nuqtalar va oʻzgaruvchilar soniga qarab oshadi.
OM_PER_MIN = float(os.environ.get('FOG_OM_PER_MIN', '300'))   # daqiqasiga sarflanadigan vazn (zaxira bilan: GitHub IP umumiy)
_om_log = []   # (vaqt, vazn)

def om_weight(url):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    n = len(q['latitude'][0].split(','))
    nv = len(q['hourly'][0].split(',')) * len(q.get('models', ['x'])[0].split(','))
    days = (int(q.get('past_hours', ['0'])[0]) + int(q.get('forecast_hours', ['168'])[0])) / 24
    return n * max(1.0, nv / 10) * max(1.0, days / 14)

def om_get(url, tries=3, timeout=40):
    """get() kabi, lekin soʻrovlarni vaqtga taqsimlaydi. 429 (daqiqalik) -> kutadi; soatlik/kunlik -> vaqtincha toʻxtaydi."""
    bp = PD('openmeteo_block.json')
    try:
        with open(bp) as f:
            if time.time() < json.load(f)['until']: return None
    except (OSError, ValueError, KeyError): pass
    w = om_weight(url)
    for i in range(tries):
        while True:   # soʻnggi 60 soniyadagi sarf limitdan oshmasin
            now = time.time(); _om_log[:] = [x for x in _om_log if now - x[0] < 60]
            if not _om_log or sum(x[1] for x in _om_log) + w <= OM_PER_MIN: break
            time.sleep(60 - (now - _om_log[0][0]) + 0.5)
        _om_log.append((time.time(), w))
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as ex:
            body = ex.read().decode('utf-8', 'replace')
            print('ogohlantirish: Open-Meteo HTTP', ex.code, body[:150], file=sys.stderr)
            if ex.code == 429:
                low = body.lower()
                if 'hourly' in low or 'daily' in low:
                    t = time.time(); step = 86400 if 'daily' in low else 3600
                    with open(bp, 'w') as f: json.dump(dict(until=(t // step + 1) * step), f)
                    return None
                if i + 1 < tries: time.sleep(65)
            elif ex.code < 500: return None
            else: time.sleep(5 * (i + 1))
        except Exception as ex:
            print('ogohlantirish: Open-Meteo', ex, file=sys.stderr); time.sleep(5 * (i + 1))
    return None

# ---------- Ogimet: limitni asrash ----------
# Ogimet aniq limit raqamini eʼlon qilmagan: soʻrovlar orasida pauza, rad javobida bir soat toʻxtash.
OGI_GAP = float(os.environ.get('FOG_OGI_GAP', '20'))     # s: soʻrovlar orasi
OGI_WAIT = float(os.environ.get('FOG_OGI_WAIT', '3600'))  # s: kvota rad etgandan keyingi tanaffus
OGI_METAR_MAX = int(os.environ.get('FOG_OGI_METAR_MAX', '3'))
_ogi_last = [0.0]

def ogimet(url):
    """Javob matni yoki None. Qayta urinmaydi; kvota xabari kelsa .private/ogimet_block.json ga vaqt yozadi."""
    bp = PD('ogimet_block.json')
    try:
        with open(bp) as f:
            if time.time() < json.load(f)['until']: return None
    except (OSError, ValueError, KeyError): pass
    time.sleep(max(0.0, _ogi_last[0] + OGI_GAP - time.time()))
    code = 200
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r: txt = r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as ex: code, txt = ex.code, ex.read().decode('utf-8', 'replace')
    except Exception as ex:
        print('ogohlantirish: Ogimet', ex, file=sys.stderr); return None
    finally: _ogi_last[0] = time.time()
    if code == 429 or 'quota limit' in txt.lower():
        with open(bp, 'w') as f: json.dump(dict(until=time.time() + OGI_WAIT), f)
        print('Ogimet kvotasi tugadi: soʻrovlar vaqtincha toʻxtatildi', file=sys.stderr); return None
    if code != 200:
        print('ogohlantirish: Ogimet HTTP', code, file=sys.stderr); return None
    return txt

def polys(f):
    g = f['geometry']
    return [g['coordinates']] if g['type'] == 'Polygon' else g['coordinates'] if g['type'] == 'MultiPolygon' else []

def cen(f):  # index.html dagi cen() bilan bir xil
    r = polys(f)[0][0]; xs = [p[0] for p in r]; ys = [p[1] for p in r]
    return ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)

def centroid(f):
    """Eng katta poligonning yuza boʻyicha markazi (bbox oʻrtasidan yaxshiroq: notoʻgʻri shakldagi tumanlarda togʻga tushib qolmaydi)."""
    best = max(polys(f), key=lambda pl: abs(ring_area(pl[0])))[0]
    a = cx = cy = 0.0
    for i in range(len(best)):
        x0, y0 = best[i][0], best[i][1]; x1, y1 = best[(i + 1) % len(best)][0], best[(i + 1) % len(best)][1]
        k = x0 * y1 - x1 * y0; a += k; cx += (x0 + x1) * k; cy += (y0 + y1) * k
    if abs(a) < 1e-12: return cen(f)
    return (cx / (3 * a), cy / (3 * a))

def ring_area(r):
    return sum(r[i][0] * r[(i + 1) % len(r)][1] - r[(i + 1) % len(r)][0] * r[i][1] for i in range(len(r))) / 2

NAME_KEYS = ('name', 'NAME', 'Name', 'shapeName', 'NAME_2', 'name_uz', 'district', 'NAME_UZ')
def fname(f):
    p = f.get('properties') or {}
    for k in NAME_KEYS:
        if p.get(k): return str(p[k])
    return None

def sample_points(feats):
    """Model va blend uchun nuqtalar: data/centers.json ({tuman nomi yoki indeks: [lon, lat]}) ustun, aks holda yuza markazi."""
    cj = {}
    for p in (D('data', 'centers.json'), D('centers.json')):
        if os.path.exists(p):
            try: cj = json.load(open(p, encoding='utf-8')); break
            except ValueError: print('centers.json oʻqilmadi', file=sys.stderr)
    out = []
    for i, f in enumerate(feats):
        c = cj.get(fname(f) or '') or cj.get(str(i))
        out.append(tuple(c) if c and len(c) == 2 else centroid(f))
    return out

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
    cut = next((j for j, x in enumerate(tk) if x in ('BECMG', 'TEMPO', 'NOSIG', 'RMK')), len(tk)); body = tk[:cut]   # TREND/RMK faktga aralashmasin
    vis = None
    for x in body[2:]:
        if x == 'CAVOK': vis = 9999; break
        if re.fullmatch(r'\d{4}', x): vis = int(x); break
        mi = re.fullmatch(r'P?(\d{1,2})SM', x)
        if mi: vis = min(9999, int(int(mi.group(1)) * 1609.34)); break
    m = re.search(r'\s(M?\d{2})/(M?\d{2})?\s', ' ' + ' '.join(body) + ' ')
    cv = lambda s: None if not s else -int(s[1:]) if s[0] == 'M' else int(s)
    temp, dew = (cv(m.group(1)), cv(m.group(2))) if m else (None, None)
    wx = [x for x in body[2:] if re.fullmatch(r'[-+]?(VC)?(MI|BC|PR|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|PL|GR|GS|BR|FG|FU|HZ|DU|SA|SQ|DS|SS)+', x)]
    if vis is None:   # koʻrinish berilmagan: tuman yozilgan boʻlsa 500 m, aks holda xabar tashlanadi
        if not any(x.lstrip('+-') in ('FG', 'FZFG') for x in wx): return None
        vis = 500
    low = any(int(b) <= 50 for a, b in re.findall(r'\b(BKN|OVC)(\d{3})', ' '.join(body)))   # past bulut: baza <= 5000 fut, BKN/OVC
    try: trend = parse_trend(tk, t)
    except Exception: trend = []
    return dict(icao=icao, t=t, raw=raw, vis=vis, temp=temp, dew=dew, wx=wx, low=low, trend=trend)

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
    txt = get(f'https://aviationweather.gov/api/data/metar?bbox={UZ_BBOX}&format=json&hours=8')
    try: arr = json.loads(txt) if txt else []
    except ValueError: arr = []
    for r in arr:
        icao = r.get('icaoId') or ''
        if not re.fullmatch(ICAO_RE, icao) or r.get('lat') is None or r.get('lon') is None: continue
        ext = not icao.startswith('UZ')
        if ext and not near_uz(r['lat'], r['lon']): continue
        found.setdefault(icao, dict(ext=ext, type='metar', icao=icao, name=r.get('name') or icao, lat=r['lat'], lon=r['lon']))
        for o in metar_lines(r.get('rawOb') or '', now):
            if o['icao'] == icao: obs.setdefault(icao, []).append(o)
    return found, obs

def fetch_metar(stations, now, pre=None):
    pre = pre or {}
    by = {s['icao']: list(pre.get(s['icao'], [])) for s in stations}
    miss = [s['icao'] for s in stations if not by[s['icao']]]
    if miss:
        for o in metar_lines(get(f"https://aviationweather.gov/api/data/metar?ids={','.join(miss)}&format=raw&hours=8"), now):
            if o['icao'] in by: by[o['icao']].append(o)
    left = [s['icao'] for s in stations if not by[s['icao']]]   # zaxira: Ogimet, bir yurishda cheklangan son
    if left:
        k = int(now.timestamp() // 1800) * OGI_METAR_MAX % len(left)   # navbat har yurishda siljiydi
        for icao in (left[k:] + left[:k])[:OGI_METAR_MAX]:
            b, e = (now - timedelta(hours=8)).strftime('%Y%m%d%H%M'), now.strftime('%Y%m%d%H%M')
            for o in metar_lines(ogimet(f"https://www.ogimet.com/cgi-bin/getmetar?icao={icao}&begin={b}&end={e}"), now):
                if o['icao'] == icao: by[icao].append(o)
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
             blh='boundary_layer_height', cc='cloud_cover', ccm='cloud_cover_mid', cch='cloud_cover_high', sw='shortwave_radiation', sn='snow_depth',
             gh950='geopotential_height_950hPa', gh925='geopotential_height_925hPa', gh900='geopotential_height_900hPa', gh850='geopotential_height_850hPa')

def probe_extra():
    ok = []
    for k, name in EXTRA.items():
        q = urllib.parse.urlencode(dict(latitude=41.3, longitude=69.2, hourly=name, forecast_hours=2, timezone='GMT'))
        txt = om_get('https://api.open-meteo.com/v1/forecast?' + q, timeout=20)
        if not txt: return None   # soʻrov oʻtmadi: chala roʻyxat keshga yozilmasin
        try: h = json.loads(txt)['hourly'] if txt else {}
        except (ValueError, KeyError): h = {}
        if name in h and any(x is not None for x in h[name]): ok.append(k)
    print('Qoʻshimcha maydonlar mavjud:', ok, '| yoʻq:', [k for k in EXTRA if k not in ok], file=sys.stderr)
    return ok

def fetch_model(cens, now, cache):
    sig = pts_sig(cens)
    if cache and cache.get('sig') != sig: cache = None   # tuman nuqtalari oʻzgargan: eski model mos emas
    good = lambda c: bool(c) and c.get('ver') == MODEL_VER and 'okvars' in c and len(c.get('pts', [])) == len(cens)
    if good(cache) and now.timestamp() - cache.get('at', 0) < MODEL_TTL_H * 3600: return cache
    okvars = cache['okvars'] if good(cache) else probe_extra()
    if okvars is None: sys.exit('Open-Meteo maʼlumoti olinmadi')
    want = dict(BASE, **{k: EXTRA[k] for k in okvars})
    pts, elev, times = [], [], None
    for i in range(0, len(cens), 50):
        ch = cens[i:i + 50]
        q = urllib.parse.urlencode(dict(latitude=','.join(f'{c[1]:.3f}' for c in ch), longitude=','.join(f'{c[0]:.3f}' for c in ch),
            hourly=','.join(want.values()), past_hours=24, forecast_hours=17, timezone='GMT', wind_speed_unit='ms'))
        txt = om_get('https://api.open-meteo.com/v1/forecast?' + q)
        if not txt: pts = None; break
        j = json.loads(txt); j = j if isinstance(j, list) else [j]
        for r in j:
            h = r['hourly']; times = times or h['time']; elev.append(r.get('elevation') or 0)
            pts.append({k: h.get(v) for k, v in want.items()})
    if pts is None or len(pts) != len(cens):
        if good(cache): print('Open-Meteo ishlamadi, eski kesh ishlatildi', file=sys.stderr); return cache
        sys.exit('Open-Meteo maʼlumoti olinmadi')
    mm = fetch_multi(cens, cache.get('mm') if good(cache) else None)
    return dict(ver=MODEL_VER, at=now.timestamp(), times=times, pts=pts, elev=elev, okvars=okvars, sig=sig, mm=mm)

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
    """Qoʻshimcha fizik belgilar: yer harorati, inversiya (haqiqiy geopotensial bilan), chegara qatlam, tuproq namligi, bulut, radiatsiya, nam yer, qor."""
    o = {}; gr = p.get('ts') or p.get('st0')
    if gr: o['tsx'] = min(lerp(tt, gr, min(x + h * 3600, tt[-1])) for h in (0, 1, 2, 3))   # kelgusi 3 soatdagi eng past yer harorati
    el = p.get('elev') or 0
    for lv in (950, 925, 900, 850):   # yer ustidan >=250 m dagi eng past bosim sathi
        ser = p.get(f't{lv}'); gh = p.get(f'gh{lv}')
        dz = (lerp(tt, gh, x) if gh else 8400 * math.log(1013.25 / lv)) - el   # geopotensial boʻlsa u, aks holda standart atmosfera
        if ser and dz >= 250: o['g'] = (lerp(tt, ser, x) - lerp(tt, p['T'], x)) / dz * 100; break   # K/100 m; >0 = inversiya
    if p.get('blh'): o['blh'] = lerp(tt, p['blh'], x)
    if p.get('sm'): o['sm'] = lerp(tt, p['sm'], x)
    if NEWSIGNS and p.get('cc'): o['cc'] = lerp(tt, p['cc'], x)
    hi = [lerp(tt, p[k], x) for k in ('ccm', 'cch') if p.get(k)] if NEWSIGNS else []
    if NEWSIGNS and hi: o['cch'] = max(hi)
    if NEWSIGNS and p.get('sw'): o['sw'] = lerp(tt, p['sw'], x)
    if NEWSIGNS and p.get('sn'): o['sn'] = lerp(tt, p['sn'], x)
    if NEWSIGNS and p.get('pr'): o['pr24'] = sum(v for t_, v in zip(tt, p['pr']) if x - 86400 < t_ <= x)   # oldingi 24 soat yogʻin (nam yer)
    if p.get('tpi') is not None: o['tpi'] = p['tpi']   # relyef: pastlik/tepalik
    if p.get('wpi') is not None: o['wpi'] = p['wpi']   # daryo/koʻl/kanal yaqinligi
    if p.get('sb') is not None:   # METAR+SYNOP T-Td dan kalibrlangan quruqlik; sutka soatiga qarab siljitiladi
        sb = p['sb']; hx = datetime.fromtimestamp(x, UTC).hour; h0 = p.get('h0')
        if DIURN_ON and h0 is not None and hx in DIURN and h0 in DIURN: sb += DIURN[hx] - DIURN[h0]
        o['sb'] = max(-1.0, min(3.0, sb))
    return o

def fogvis(v, T, Td, rh, ws, pr=0, cl=0, wc=0, e=None):
    return fogvis2(v, T, Td, rh, ws, pr, cl, wc, e)[0]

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

def iso(t): return t.strftime('%Y-%m-%dT%H:%M:%SZ')

def district_temps(stations, obs_by, home, cens, P, ts, now):
    """Kartochkada koʻrsatiladigan harorat: model T, yopiq SYNOP stansiyalar bilan tuzatilgan (METAR harorati ishlatilmaydi).
    Stansiya haroratining modeldan chetlanishi (anomaliya) 25 km Gauss bilan tumanlarga tarqatiladi; stansiya yoʻq joyda sof model."""
    x = now.timestamp(); pts = []
    for s in stations:
        if s.get('type') != 'synop': continue
        o = obs_by.get(sid(s)); L = next((z for z in reversed(o or []) if z.get('temp') is not None), None)
        if not L: continue
        age = (now - L['t']).total_seconds() / 3600
        if age > 3.5 or age < -0.5: continue
        h = home.get(sid(s)); i = next(iter(h)) if h else min(range(len(cens)), key=lambda k: hav(cens[k][1], cens[k][0], s['lat'], s['lon']))
        pts.append((s['lon'], s['lat'], max(-8.0, min(8.0, L['temp'] - lerp(ts, P[i]['T'], L['t'].timestamp()))), math.exp(-age / 2.0)))
    out = []
    for i, c in enumerate(cens):
        num, den = 0.0, 0.25
        for lo, la, a, w in pts:
            d = hav(c[1], c[0], la, lo)
            if d <= 60: k = w * math.exp(-(d / 25.0) ** 2); num += k * a; den += k
        out.append(round(lerp(ts, P[i]['T'], x) + num / den, 1))
    return out

CAL_R, CAL_PRIOR = 25.0, 0.3   # km: kalibrlash radiusi (Gauss); prior vazni (stansiya yoʻq boʻlsa tuzatma = S_BIAS)

def calib_bias(stations, obs_by, home, cens, P, ts, now):
    """Har stansiyaning oxirgi 3 soat OʻRTACHA T-Td sini modelning shu joydagi T-Td si bilan solishtiradi (METAR butun gradus: bitta oʻlchov ±1 K xato).
    b = model_s - obs_s tuzatma tumanlarga masofa boʻyicha tarqatiladi. Qaytaradi (sb, stansiyalar soni, tarmoq oʻrtacha tuzatmasi)."""
    pts = []   # (lon, lat, b, vazn)
    for s in stations:
        o = obs_by.get(sid(s))
        if not o: continue
        rec = [z for z in o if z.get('temp') is not None and z.get('dew') is not None and -0.5 <= (now - z['t']).total_seconds() / 3600 <= 3.0]
        if not rec: continue
        h = home.get(sid(s)); i = next(iter(h)) if h else min(range(len(cens)), key=lambda k: hav(cens[k][1], cens[k][0], s['lat'], s['lon']))
        p = P[i]
        if p.get('T') is None or p.get('Td') is None: continue
        bs = [(lerp(ts, p['T'], z['t'].timestamp()) - lerp(ts, p['Td'], z['t'].timestamp())) - (z['temp'] - z['dew']) for z in rec]
        age = (now - rec[-1]['t']).total_seconds() / 3600
        pts.append((s['lon'], s['lat'], max(-1.0, min(3.0, sum(bs) / len(bs))), math.exp(-age / 2.0)))
    sb = []
    for c in cens:
        num = S_BIAS * CAL_PRIOR; den = CAL_PRIOR
        for lo, la, b, w in pts:
            d = hav(c[1], c[0], la, lo)
            if d <= 2 * CAL_R:
                k = w * math.exp(-(d / CAL_R) ** 2); num += k * b; den += k
        sb.append(round(num / den, 2))
    ws_ = sum(w for *_, w in pts)
    return sb, len(pts), (sum(b * w for _, _, b, w in pts) / ws_ if ws_ > 0 else None)

# ---------- RELYEF (AWS Terrain Tiles) va SUV (data/water.json: HydroRIVERS + HydroLAKES + ixtiyoriy kanallar) ----------
TERR = {'elev_d': None, 'elev_s': {}}

def pts_sig(pts): return hashlib.md5(','.join(f'{c[0]:.3f},{c[1]:.3f}' for c in pts).encode()).hexdigest()[:12]

def offset(lon, lat, km, brg):
    b = math.radians(brg); return (lon + km * math.sin(b) / (111.32 * math.cos(math.radians(lat))), lat + km * math.cos(b) / 110.57)

DEM_URL = 'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png'   # AWS Open Data, kalitsiz
DEM_Z = int(os.environ.get('FOG_DEM_Z', '12'))   # 12: piksel ~29 m (40° kenglikda); manba SRTM ~30 m

def elev_api(pts):
    """[(lon, lat)] -> [balandlik, m] yoki None. Har plitka bir marta yuklanadi."""
    n = 2 ** DEM_Z; tiles = {}
    for i, (lon, lat) in enumerate(pts):
        fx = (lon + 180) / 360 * n; r = math.radians(lat)
        fy = (1 - math.asinh(math.tan(r)) / math.pi) / 2 * n
        tiles.setdefault((int(fx), int(fy)), []).append((i, int(fx % 1 * 256), int(fy % 1 * 256)))
    def load(key):
        url = DEM_URL.format(z=DEM_Z, x=key[0], y=key[1])
        for t in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as resp: return resp.read()
            except Exception as ex:
                if t == 2: print('relyef plitkasi olinmadi:', url, ex, file=sys.stderr); return None
                time.sleep(2 * (t + 1))
    out = [None] * len(pts); keys = list(tiles)
    print(f'relyef: {len(keys)} ta plitka (z{DEM_Z})', file=sys.stderr)
    with ThreadPoolExecutor(8) as pool:
        for i0 in range(0, len(keys), 64):   # boʻlib: xotirada koʻpi bilan 64 plitka
            part = keys[i0:i0 + 64]
            for key, buf in zip(part, pool.map(load, part)):
                if buf is None: return None
                try: w, _, px = satfog.png_rgb(buf)
                except Exception as ex: print('relyef plitkasi oʻqilmadi:', ex, file=sys.stderr); return None
                for i, cx, cy in tiles[key]:
                    c = px[cy * w + cx]; out[i] = c[0] * 256 + c[1] + c[2] / 256 - 32768
    return out

def load_terrain(cens, stations):
    """Har tuman nuqtasi uchun: balandlik va TPI (nuqta balandligi - atrofdagi 5/10 km halqalar oʻrtachasi; <0 = pastlik). Stansiya balandliklari ham. data/terrain.json da keshlanadi."""
    cp = D('data', 'terrain.json'); sig = pts_sig(cens); c = {}
    if os.path.exists(cp):
        try: c = json.load(open(cp, encoding='utf-8'))
        except ValueError: c = {}
    d = c.get('d') if c.get('sig') == sig else None; es = c.get('s', {})
    if d is None:
        pts = []
        for lo, la in cens:
            pts.append((lo, la))
            for r in RING_KM: pts += [offset(lo, la, r, b) for b in range(0, 360, 45)]
        el = elev_api(pts); k = 1 + 8 * len(RING_KM)
        if el:
            d = []
            for i in range(len(cens)):
                v = el[i * k:(i + 1) * k]; ec = v[0]; rings = [v[1 + 8 * j:9 + 8 * j] for j in range(len(RING_KM))]
                m = sum(sum(r) / len(r) for r in rings) / len(rings)
                d.append(dict(e=round(ec), tpi=round(ec - m, 1), rel=round(max(v) - min(v))))
        else: print('relyef olinmadi (AWS Terrain Tiles); relyefsiz davom etadi', file=sys.stderr)
    # SYNOP stansiyalar balandligi ochiq terrain.json ga tushmaydi: .private/terrain_synop.json da
    sp = PD('terrain_synop.json'); esp = {}
    if os.path.exists(sp):
        try: esp = json.load(open(sp, encoding='utf-8'))
        except ValueError: esp = {}
    syn = {sid(s) for s in stations if s.get('type') == 'synop'}
    esp.update({k: v for k, v in es.items() if k in syn}); es = {k: v for k, v in es.items() if k not in syn}
    miss = [s for s in stations if sid(s) not in es and sid(s) not in esp]
    if miss:
        el = elev_api([(s['lon'], s['lat']) for s in miss])
        if el:
            for s_, e_ in zip(miss, el): (esp if sid(s_) in syn else es)[sid(s_)] = round(e_)
    if esp:
        with open(sp, 'w', encoding='utf-8') as f: json.dump(esp, f, separators=(',', ':'))
    if d or es:
        os.makedirs(D('data'), exist_ok=True)
        with open(cp + '.tmp', 'w', encoding='utf-8') as f: json.dump(dict(sig=sig, d=d, s=es), f, separators=(',', ':'))
        os.replace(cp + '.tmp', cp)
    TERR['elev_d'] = [x['e'] for x in d] if d else None; TERR['elev_s'] = {**es, **esp}
    return d

def dz_fac(i, s):
    ed, es = TERR.get('elev_d'), TERR['elev_s'].get(sid(s))
    if ed is None or es is None or i is None or i >= len(ed): return 1.0, 0.0
    dz = abs(ed[i] - es); return math.exp(-(dz / DZ0) ** 2), dz

def _segs(c, w, closed, step=0.03):
    n = len(c)
    for i in range(n if closed else n - 1):
        (x0, y0), (x1, y1) = c[i], c[(i + 1) % n]; k = max(1, int(max(abs(x1 - x0), abs(y1 - y0)) / step))
        for j in range(k): yield (x0 + (x1 - x0) * j / k, y0 + (y1 - y0) * j / k, x0 + (x1 - x0) * (j + 1) / k, y0 + (y1 - y0) * (j + 1) / k, w)

def load_water(cens):
    """data/water.json (prep_water.py yaratadi) -> har tuman uchun {wpi: 0..1 suv yaqinligi indeksi, wd: eng yaqin suvgacha km}. Fayl yoʻq boʻlsa None."""
    p = next((q for q in (D('data', 'water.json'), D('water.json')) if os.path.exists(q)), None)
    if not p: print('data/water.json yoʻq: suv hisobga olinmaydi (prep_water.py ni ishga tushiring)', file=sys.stderr); return None
    W = json.load(open(p, encoding='utf-8')); grid = {}; lakes = []
    def add(sg):
        for x0, y0, x1, y1, w in sg:
            for k in {(math.floor(x0 * 4), math.floor(y0 * 4)), (math.floor(x1 * 4), math.floor(y1 * 4))}: grid.setdefault(k, []).append((x0, y0, x1, y1, w))
    for r in W.get('rivers', []): add(_segs(r['c'], min(1.0, math.log10(1 + r['q']) / 2), False))
    for l in W.get('lakes', []):
        w = 0.6 if l['a'] < 1 else 0.8 if l['a'] < 10 else 1.0; xs = [q[0] for q in l['c']]; ys = [q[1] for q in l['c']]
        lakes.append((min(xs), min(ys), max(xs), max(ys), l['c'], w)); add(_segs(l['c'], w, True))
    for x in W.get('extra', []):
        w = x.get('w', 0.5); add(_segs(x['c'], w, bool(x.get('poly'))))
        if x.get('poly'):
            xs = [q[0] for q in x['c']]; ys = [q[1] for q in x['c']]; lakes.append((min(xs), min(ys), max(xs), max(ys), x['c'], w))
    out = []
    for lo, la in cens:
        kx, ky = 111.32 * math.cos(math.radians(la)), 110.57; wpi = 0.0; wd = 99.0
        for l in lakes:
            if l[0] <= lo <= l[2] and l[1] <= la <= l[3] and pip(lo, la, l[4]): wpi = max(wpi, l[5]); wd = 0.0
        for gx in range(math.floor(lo * 4) - 1, math.floor(lo * 4) + 2):
            for gy in range(math.floor(la * 4) - 1, math.floor(la * 4) + 2):
                for x0, y0, x1, y1, w in grid.get((gx, gy), ()):
                    ax, ay, bx, by = (x0 - lo) * kx, (y0 - la) * ky, (x1 - lo) * kx, (y1 - la) * ky
                    dx, dy = bx - ax, by - ay; L = dx * dx + dy * dy
                    t = 0.0 if L == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / L)); d = math.hypot(ax + t * dx, ay + t * dy)
                    if d < wd: wd = d
                    wpi = max(wpi, w * math.exp(-(d / RW) ** 2))
        out.append(dict(wpi=round(wpi, 3), wd=round(wd, 1)))
    return out

def geo():
    """python fetch_fog.py geo -> har tuman: balandlik, TPI, suv indeksi, eng yaqin suv (tekshirish uchun)."""
    dp = next((q for q in (D('data', 'districts.json'), D('districts.json')) if os.path.exists(q)), None)
    if not dp: sys.exit('districts.json topilmadi')
    feats = json.load(open(dp, encoding='utf-8'))['features']; cens = sample_points(feats)
    st = json.load(open(D('stations.json'), encoding='utf-8')) if os.path.exists(D('stations.json')) else []
    t = load_terrain(cens, st) or [{}] * len(cens); w = load_water(cens) or [{}] * len(cens)
    print('indeks nom | balandlik(m) TPI(m) relyef(m) | suv_indeksi eng_yaqin_suv(km)')
    for i, f in enumerate(feats): print(i, fname(f), '|', t[i].get('e'), t[i].get('tpi'), t[i].get('rel'), '|', w[i].get('wpi'), w[i].get('wd'))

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
        if 42 <= ww <= 49: vis = min(vis, 900) if vis else 500         # tuman (40-41: uzoqda/parcha, koʻrinish oʻzgarmaydi)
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
    cp = PD('synop_stations_v2.json'); cache = None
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
                    if r['CTRY'] not in ('UZ', 'KG', 'TI', 'KZ', 'TX', 'AF', 'IR') or r['WBAN'] != '99999' or not r['USAF'].isdigit() or len(r['USAF']) != 6 or r['USAF'][-1] != '0': continue
                    if (r['END'] or '0') < lim: continue
                    la, lo = float(r['LAT']), float(r['LON'])
                    if r['CTRY'] != 'UZ' and not near_uz(la, lo): continue
                except (KeyError, ValueError): continue
                found.append(dict(type='synop', wmo=r['USAF'][:5], name=(r['STATION NAME'] or r['USAF'][:5]).title() + ' (meteostansiya)', lat=la, lon=lo, auto=True))
            print(f'ISD: jami {n_all} qator, CTRY=UZ: {n_uz} ta, filtrdan oʻtdi: {len(found)} ta', file=sys.stderr)
            if found:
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

# ---------- pogodaiklimat.ru (SYNOP zaxirasi + ob-havo hodisasi) ----------
# Bitta soʻrov butun Oʻzbekiston jadvalini beradi (~80 stansiya): harorat, shudring nuqtasi, koʻrinish va "Явления" ustuni.
# Stansiya koordinatalari alohida sahifalarda (station/<wmo>.htm): bir marta olinadi va .private da 30 kun saqlanadi.
PGK_CUR = 'https://www.pogodaiklimat.ru/current.php?id=uz'
PGK_LIST = 'https://www.pogodaiklimat.ru/station.php?id=uz'
WX_KM = float(os.environ.get('FOG_WX_KM', '60'))   # km: tuman uchun ob-havo hodisasi shu masofagacha eng yaqin stansiyadan olinadi

def _cells(row):
    import html as _h
    out = []
    for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', row, re.S | re.I):
        c = re.sub(r'<br\s*/?>', ' ', c, flags=re.I); c = re.sub(r'<[^>]+>', '', c)
        out.append(re.sub(r'\s+', ' ', _h.unescape(c)).strip())
    return out

def _num(x):
    x = (x or '').replace(',', '.').replace('\u2212', '-').strip()
    try: return float(x)
    except ValueError: return None

def ru_ww(text):
    """Rus tilidagi "Явления" matni -> WMO ww kodi. Boʻsh matn = 0 (hodisa yoʻq); tanib boʻlmasa None (nomaʼlum)."""
    t = re.sub(r'\{[^}]*\}', ' ', (text or '').lower()).replace('ё', 'е')   # {..} = oraliqda boʻlgan hodisa: hozirgi emas
    t = re.sub(r'\s+', ' ', t).strip(' ,;')
    if not t: return 0
    best = None
    for part in [p.strip() for p in t.split(',') if p.strip()]:
        w = _ru_one(part)
        if w is None: return None if best is None else best
        if best is None or ww_rank(w) > ww_rank(best): best = w
    return best

def _ru_one(p):
    past = p.startswith('в посл')
    lv = 0 if p.startswith('слаб') else 2 if p.startswith('сильн') else 1
    pick = lambda a, b, c: (a, b, c)[lv]
    if re.search(r'небо не видно', p): return 46
    if re.search(r'небо видно', p): return 44
    if 'туман' in p: return 28 if past else 45
    if 'дымка' in p: return 10
    if 'мгла' in p: return 5
    if 'пыльн' in p and 'бур' in p or 'песчан' in p and 'бур' in p: return 31
    if p.startswith('пыль') or ' пыль' in p: return 6
    if 'гроза' in p: return 29 if past else 95
    if 'град' in p or 'крупа' in p: return 89
    if 'метел' in p: return pick(38, 38, 39)
    if 'поземок' in p or 'позем' in p: return 36
    if 'ливн' in p and 'дожд' in p and 'снег' in p: return pick(83, 83, 84)
    if 'ливн' in p and 'снег' in p: return pick(85, 85, 86)
    if 'ливн' in p and 'дожд' in p: return pick(80, 81, 82)
    if 'дожд' in p and 'снег' in p or 'мокрый снег' in p: return pick(68, 68, 69)
    if ('ледян' in p or 'замерз' in p) and 'дожд' in p: return pick(66, 66, 67)
    if ('замерз' in p or 'ледян' in p) and 'морос' in p: return pick(56, 56, 57)
    if 'снежн' in p and 'зерн' in p: return 77
    if 'снег' in p: return 27 if past else pick(71, 73, 75)
    if 'морос' in p: return 20 if past else pick(51, 53, 55)
    if 'дожд' in p: return 21 if past else pick(61, 63, 65)
    return None

def ww_rank(w):
    if w is None: return -1
    if 95 <= w <= 99: return 9
    if 60 <= w <= 94: return 8
    if 50 <= w <= 59: return 7
    if 36 <= w <= 39: return 6
    if 40 <= w <= 49: return 5
    if 30 <= w <= 35: return 4
    if 10 <= w <= 12 or w == 5: return 3
    if 20 <= w <= 29: return 2
    return 1

def ww_wx(ww):
    """WMO ww kodi -> METAR koʻrinishidagi belgi ('-SHSN', 'FG', 'RA' ...). Hodisa yoʻq/oʻtgan = ''."""
    if ww is None: return None
    if ww in (5,): return 'HZ'
    if ww in (6, 7, 8): return 'DU'
    if ww == 9 or 30 <= ww <= 35: return 'DS'
    if ww in (10, 11, 12): return 'BR'
    if ww in (36, 38): return 'BLSN'
    if ww in (37, 39): return '+BLSN'
    if 40 <= ww <= 49: return 'FG'
    if 50 <= ww <= 55: return '-DZ' if ww <= 51 else 'DZ' if ww <= 53 else '+DZ'
    if ww in (56, 57): return 'FZDZ'
    if 60 <= ww <= 65: return '-RA' if ww <= 61 else 'RA' if ww <= 63 else '+RA'
    if ww in (66, 67): return 'FZRA'
    if ww in (68, 69): return 'RASN'
    if 70 <= ww <= 75: return '-SN' if ww <= 71 else 'SN' if ww <= 73 else '+SN'
    if ww == 77: return 'SG'
    if ww == 79: return 'PL'
    if 80 <= ww <= 82: return '-SHRA' if ww == 80 else 'SHRA' if ww == 81 else '+SHRA'
    if ww in (83, 84): return 'SHRASN'
    if ww == 85: return '-SHSN'
    if ww == 86: return '+SHSN'
    if 87 <= ww <= 90: return 'GR' if ww >= 89 else 'GS'
    if 95 <= ww <= 99: return 'TS'
    return ''

WX_ORD = ('TS', 'FZ', 'SN', 'SG', 'GR', 'GS', 'PL', 'RA', 'DZ', 'FG', 'BR', 'HZ', 'DU', 'SA', 'DS', 'SS', 'FU')
def wx_pick(tokens):
    """METAR hodisa belgilaridan eng muhimini tanlaydi (momaqaldiroq > qor > yomgʻir > tuman > dimka)."""
    best = None
    for tk in tokens or []:
        r = next((i for i, k in enumerate(WX_ORD) if k in tk), None)
        if r is not None and (best is None or r < best[0]): best = (r, tk)
    return best[1] if best else ''

def wx_of(L):
    """Bitta kuzatuvdan hodisa belgisi: METAR -> 'wx' roʻyxati, SYNOP -> ww kodi. Nomaʼlum boʻlsa None."""
    if 'wx' in L: return wx_pick(L['wx'])
    return ww_wx(L.get('ww'))

def pgk_obs(now):
    """pogodaiklimat.ru: Oʻzbekiston jadvali -> {wmo: [kuzatuv]}; kuzatuv formati parse_synop bilan bir xil."""
    txt = get(PGK_CUR, tries=2, timeout=40); out = {}
    if not txt: return out
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', txt, re.S | re.I):
        m = re.search(r'current/(\d{5})\.htm', row)
        if not m: continue
        cs = _cells(row)
        j = next((i for i in range(1, len(cs) - 8) if re.fullmatch(r'\d{2}', cs[i]) and re.fullmatch(r'\d{2}\.\d{2}', cs[i + 1])), None)
        if j is None: continue
        try:
            hh = int(cs[j]); dd, mm = (int(x) for x in cs[j + 1].split('.'))
            t = datetime(now.year, mm, dd, hh, tzinfo=UTC)
            if t > now + timedelta(days=2): t = t.replace(year=now.year - 1)
        except ValueError: continue
        vm = re.match(r'(<)?\s*([\d.,]+)\s*(км|м)', cs[j + 4].replace('&lt;', '<'))
        if not vm: continue
        v = _num(vm.group(2)); vis = None if v is None else 50 if vm.group(1) else int(v * (1000 if vm.group(3) == 'км' else 1))
        if vis is None: continue
        ww = ru_ww(cs[j + 5])
        if ww is not None:
            if 42 <= ww <= 49: vis = min(vis, 900)
            elif ww in (10, 11, 12): vis = min(vis, 4900)
        out.setdefault(m.group(1), []).append(dict(t=t, vis=min(vis, 9999), temp=_num(cs[j + 7]), dew=_num(cs[j + 8]), ww=ww))
    print(f'pogodaiklimat: {len(out)} ta stansiya', file=sys.stderr)
    return out

def pgk_stations(now, cache_days=30):
    """pogodaiklimat.ru Oʻzbekiston stansiyalari roʻyxati + koordinatalar (station/<wmo>.htm). Natija .private/pgk_stations.json da."""
    cp = PD('pgk_stations.json'); cache = {}
    try: cache = json.load(open(cp, encoding='utf-8')) if os.path.exists(cp) else {}
    except ValueError: cache = {}
    st = cache.get('st', {}); fetched = cache.get('fetched')
    P = lambda x: datetime.strptime(x, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)
    if not st or not fetched or (now - P(fetched)).total_seconds() > cache_days * 86400:
        txt = get(PGK_LIST, tries=2, timeout=40)
        names = {w: re.sub(r'<[^>]+>', '', n).strip() for w, n in re.findall(r'<a[^>]*href="[^"]*station/(\d{5})\.htm"[^>]*>(.*?)</a>', txt or '', re.S | re.I)} if txt else {}
        names = {w: n for w, n in names.items() if w.startswith('38') and n}
        n_req = 0
        for w, nm in names.items():
            if w in st or n_req >= 120: continue
            pg = get(f'https://www.pogodaiklimat.ru/station/{w}.htm', tries=2, timeout=30); n_req += 1; time.sleep(0.5)
            if not pg: continue
            la = re.search(r'Широта:[^(]{0,120}\((-?\d+(?:\.\d+)?)°\)', pg); lo = re.search(r'Долгота:[^(]{0,120}\((-?\d+(?:\.\d+)?)°\)', pg)
            if la and lo: st[w] = dict(name=nm, lat=float(la.group(1)), lon=float(lo.group(1)))
        if names:   # roʻyxat olingan boʻlsagina yangilanadi (sahifa ochilmasa eski kesh saqlanadi)
            if len(st) >= len(names) or n_req < 120: cache['fetched'] = iso(now)
            cache['st'] = st
            with open(cp + '.tmp', 'w', encoding='utf-8') as f: json.dump(cache, f, ensure_ascii=False, separators=(',', ':'))
            os.replace(cp + '.tmp', cp)
        print(f'pogodaiklimat stansiyalari: {len(st)} ta koordinata bilan', file=sys.stderr)
    return [dict(type='synop', wmo=w, name=v['name'] + ' (meteostansiya)', lat=v['lat'], lon=v['lon'], auto=True) for w, v in st.items()]

def district_wx(cens, stations, obs_by, home, now, P=None, ts=None):
    """Har tuman uchun ob-havo hodisasi: tumandagi stansiya yoki WX_KM ichidagi eng yaqin stansiyaning oxirgi kuzatuvi.
    d[i]: METAR koʻrinishidagi belgi ('-SHSN','FG','RA'...), '' = hodisa yoʻq, '?' = yaqin atrofda maʼlumot yoʻq.
    cc[i]: faqat atrofida stansiya yoʻq tumanlar uchun jonli model umumiy bulutliligi (%), boshqalarda -1.
    Stansiya raqami va masofasi CHIQARILMAYDI: SYNOP manbasi ochiq faylda koʻrinmasligi kerak."""
    smap = {sid(s): s for s in stations}; cand = []
    for k, o in obs_by.items():
        s = smap.get(k)
        if not s or not o: continue
        L = o[-1]
        if (now - L['t']).total_seconds() > (14400 if s.get('type') == 'synop' else 5400): continue
        w = wx_of(L)
        if w is not None: cand.append((k, s, w))
    d, cc, da = [], [], []
    for i, c in enumerate(cens):
        best = None   # (masofa, hodisa muhimligi, belgi): bir tumandagi stansiyalardan eng muhim hodisa olinadi
        for k, s, w in cand:
            dist = 0.0 if i in home.get(k, ()) else hav(c[1], c[0], s['lat'], s['lon'])
            key = (dist, next((n for n, x in enumerate(WX_ORD) if x in w), len(WX_ORD)))
            if dist <= WX_KM and (best is None or key < best[:2]): best = (*key, w)
        d.append(best[2] if best else '?')
        own = {w for k, s, w in cand if w and i in home.get(k, ())}   # tumanning BARCHA stansiyalaridagi hodisalar
        if not own and best and best[2]: own = {best[2]}   # oʻz stansiyasida hodisa yoʻq: asosiy qiymat bilan bir xil
        da.append(sorted(own, key=lambda w: (next((n for n, x in enumerate(WX_ORD) if x in w), len(WX_ORD)), w)))
        v = -1
        if not best and P and ts and P[i].get('cc'):
            try: v = int(round(min(100, max(0, lerp(ts, P[i]['cc'], now.timestamp())))))
            except Exception: v = -1
        cc.append(v)
    return dict(t=iso(now), d=d, cc=cc, all=da)

SYN_DIAG = dict(req=0, ogimet=0, ncei=0, pgk=0, empty=[], heads=[])

def fetch_synop(stations, now, per_run=40, min_age=3300):
    """SYNOP WMO indeksining dastlabki 2 raqami boʻyicha guruhlab olinadi (bitta guruh = bitta soʻrov).
    per_run: bir yurishda NCEI zaxirasiga soʻrovlar chegarasi."""
    cp = PD('synop.json'); cache = json.load(open(cp, encoding='utf-8')) if os.path.exists(cp) else {}
    P = lambda s: datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC)
    # pogodaiklimat.ru: bitta soʻrov = butun Oʻzbekiston; ww (hodisa) bor kuzatuvlar Ogimet/NCEI dan ustun turadi
    ws = {s['wmo'] for s in stations}
    try: pg = pgk_obs(now)
    except Exception as ex: pg = {}; print('pogodaiklimat oʻqilmadi:', ex, file=sys.stderr)
    for w, obs in pg.items():
        if w not in ws: continue
        c = cache.setdefault(w, {}); o2 = {o['t']: o for o in c.get('obs', [])}
        for o in obs:
            k = iso(o['t'])
            if k in o2 and o2[k].get('ww') is not None: continue
            o2[k] = dict(t=k, vis=o['vis'], temp=o['temp'], dew=o['dew'], ww=o['ww'])
        c['obs'] = [o2[k] for k in sorted(o2) if (now - P(k)).total_seconds() < 8 * 3600]; SYN_DIAG['pgk'] += 1
    groups = {}
    for s in stations: groups.setdefault(s['wmo'][:2], []).append(s['wmo'])
    age = lambda w: (now - P(cache[w]['fetched'])).total_seconds() if cache.get(w, {}).get('fetched') else 1e12
    b, e = (now - timedelta(hours=7)).strftime('%Y%m%d%H%M'), now.strftime('%Y%m%d%H%M')
    n_ncei = 0
    # 38 (Oʻzbekiston) birinchi, qolganlari eskirganligi boʻyicha
    for pre, wmos in sorted(groups.items(), key=lambda g: (g[0] != '38', -max(map(age, g[1])))):
        if max(map(age, wmos)) < min_age: continue
        txt = ogimet(f"https://www.ogimet.com/cgi-bin/getsynop?block={pre}&begin={b}&end={e}")
        SYN_DIAG['req'] += 1
        lines = {}
        for line in (txt or '').splitlines(): lines.setdefault(line.split(',', 1)[0], []).append(line)
        ok = bool(lines.keys() & set(wmos))
        if not ok and txt is not None and len(SYN_DIAG['heads']) < 3: SYN_DIAG['heads'].append(txt[:80].replace('\n', ' ') or '(boʻsh javob)')
        for w in sorted(wmos, key=age, reverse=True):
            c = cache.get(w, {}); old = {o['t']: o for o in c.get('obs', [])}; got = False
            for line in lines.get(w, []):
                try: o = parse_synop(line)
                except Exception as ex: print('SYNOP satri oʻqilmadi:', ex, file=sys.stderr); continue
                if not o: continue
                k = iso(o['t']); got = True
                if o['ww'] is None and old.get(k, {}).get('ww') is not None: continue
                old[k] = dict(t=k, vis=o['vis'], temp=o['temp'], dew=o['dew'], ww=o['ww'])
            if got: SYN_DIAG['ogimet'] += 1
            old = {k: v for k, v in old.items() if (now - P(k)).total_seconds() < 8 * 3600}
            if not old and n_ncei < per_run:
                n_ncei += 1
                for o in ncei_obs(w, now): old[iso(o['t'])] = dict(t=iso(o['t']), vis=o['vis'], temp=o['temp'], dew=o['dew'], ww=None)
                if old: SYN_DIAG['ncei'] += 1
            cache[w] = dict(c, obs=[old[k] for k in sorted(old)])
            if ok: cache[w]['fetched'] = iso(now)
            if not old: SYN_DIAG['empty'].append(w)
    with open(cp + '.tmp', 'w', encoding='utf-8') as f: json.dump(cache, f, separators=(',', ':'), ensure_ascii=False)
    os.replace(cp + '.tmp', cp)
    return {w: [dict(o, t=P(o['t'])) for o in c['obs']] for w, c in cache.items() if c.get('obs')}

def verify(stations, obs_by, home, cens, P, mv, now, cons):
    """Har yurishda: modelning (kuzatuv aralashmagan) koʻrinishi va fakt -> .private/verify.csv (qoidalar chegaralarini `tune` bilan sozlash uchun)."""
    rows = []; rows_p = []
    for s in stations:
        o = obs_by.get(sid(s))
        if not o: continue
        L = o[-1]
        if (now - L['t']).total_seconds() > (7200 if s.get('type') == 'synop' else 3600): continue
        i = _near_i(s, home, cens); x = L['t'].timestamp(); p = P[i]; e = env(p, x, ts_g[0]); tt = ts_g[0]
        v = mv(p, x); nf, n = cons(i, x)
        raw = int(min(max(lerp(tt, p['vis'], x, True), 50), 1e4)); T_, Td_ = lerp(tt, p['T'], x), lerp(tt, p['Td'], x)
        (rows_p if s.get('type') == 'synop' else rows).append([iso(L['t']), sid(s), L['vis'], int(v), ' '.join(L.get('wx', [])) or '-', int(L.get('low', False)), round(lerp(tt, p['pr'], x), 2), round(lerp(tt, p['cl'], x)),
            *[('' if k not in e else round(e[k] - (Td_ if k == 'tsx' else 0), 2)) for k in ('tsx', 'g', 'blh', 'sm', 'tpi', 'wpi')],
            raw, '' if L.get('temp') is None or L.get('dew') is None else L['temp'] - L['dew'], round(T_ - Td_, 2), round(lerp(tt, p['rh'], x)), round(lerp(tt, p['ws'], x), 1),
            '' if 'cc' not in e else round(e['cc']), '' if 'sw' not in e else round(e['sw']), round(e.get('sb', S_BIAS), 2), '' if n == 0 else round((nf + (v < 1000)) / (n + 1), 2)])
    hdr = 't,icao,obs_vis,model_vis,obs_wx,obs_low_cloud,model_precip,model_cloud_low,ground_minus_dew,inversion_k_per_100m,blh_m,soil_moisture,tpi_m,water_idx,raw_model_vis,t_td_obs,t_td_model,rh,ws,cloud_total,sw,bias_used,consensus_p\n'
    for pth, rr in ((PT('verify.csv'), rows), (PT('verify_synop.csv'), rows_p)):
        if os.path.exists(pth) and 'consensus_p' not in open(pth, encoding='utf-8').readline(): os.replace(pth, pth.replace('.csv', '_old.csv'))
        seen = set(); fresh = not os.path.exists(pth)
        if not fresh:
            for l in open(pth, encoding='utf-8'): seen.add(tuple(l.split(',')[:2]))
        with open(pth, 'a', encoding='utf-8') as f:
            if fresh: f.write(hdr)
            for r in rr:
                if (str(r[0]), str(r[1])) not in seen: f.write(','.join(map(str, r)) + '\n')

def update_stations():
    """python scripts/fetch_fog.py stations -> stations.json ni NOAA roʻyxati bilan toʻldiradi (mavjud yozuvlar oʻzgarmaydi, yangilari oxiriga qoʻshiladi)."""
    now = datetime.now(UTC); path = D('stations.json')
    stations = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else []
    before = len(stations)
    new = discover_synop(now, stations, cache_days=0)   # keshni chetlab, ISD roʻyxatini yangidan oladi (natija faqat .private da)
    stations += new
    c = lambda t: sum(1 for s in stations if s.get('type', 'metar') == t)
    print(f'stations.json: {before} -> {len(stations)} ta (+{len(new)}) | METAR: {c("metar")}, SYNOP: {c("synop")}')

def hide():
    """python fetch_fog.py hide -> stations.json dagi SYNOP yozuvlarini .private/synop_stations.json ga koʻchiradi (ochiq faylda faqat METAR qoladi)."""
    path = D('stations.json'); st = json.load(open(path, encoding='utf-8')); now = datetime.now(UTC)
    syn = [x for x in st if x.get('type') == 'synop']; keep = [x for x in st if x.get('type') != 'synop']
    cp = PD('synop_stations.json'); old = json.load(open(cp, encoding='utf-8')) if os.path.exists(cp) else dict(stations=[])
    have = {x['wmo'] for x in old['stations']}; old['stations'] += [x for x in syn if x['wmo'] not in have]; old['fetched'] = iso(now)
    with open(cp, 'w', encoding='utf-8') as f: json.dump(old, f, ensure_ascii=False, separators=(',', ':'))
    save_stations(keep); print(f'{len(syn)} ta SYNOP yozuvi {PRIV}/ ga koʻchirildi; stations.json da {len(keep)} ta METAR qoldi')

def names():
    """python fetch_fog.py names -> har tuman: indeks, nom, joriy namuna nuqtasi (centers.json ni toʻldirish uchun)."""
    dp = next((p for p in (D('data', 'districts.json'), D('districts.json')) if os.path.exists(p)), None)
    if not dp: sys.exit('districts.json topilmadi')
    feats = json.load(open(dp, encoding='utf-8'))['features']
    for i, (f, c) in enumerate(zip(feats, sample_points(feats))): print(i, fname(f), f'{c[0]:.4f},{c[1]:.4f}', '(bbox:', '%.4f,%.4f)' % cen(f))

def report():
    """python fetch_fog.py report -> tuman topish aniqligi (kuzatuv koʻrinishi < 1000 = fakt), lead = 0."""
    import csv
    p = PT('verify.csv') if os.path.exists(PT('verify.csv')) else D('data', 'verify.csv')
    R = list(csv.DictReader(open(p, encoding='utf-8')))
    tp = fp = fn = tn = 0
    for r in R:
        o, m = int(r['obs_vis']) < 1000, int(r['model_vis']) < 1000
        tp += o and m; fn += o and not m; fp += m and not o; tn += not o and not m
    print(f'yozuv: {len(R)} | toʻgʻri topildi: {tp} | oʻtkazib yuborildi: {fn} | yolgʻon tuman: {fp} | toʻgʻri "yoʻq": {tn}')
    if tp + fn: print(f'tuman topish (POD): {tp/(tp+fn):.0%}')
    if tp + fp: print(f'ishonchlilik (1-FAR): {tp/(tp+fp):.0%}')
    print('Prognoz (lead > 0) aniqligi uchun: python fetch_fog.py score')

def parse_times(times):
    return [datetime.strptime(x, '%Y-%m-%dT%H:%M').replace(tzinfo=UTC).timestamp() for x in times]

def pull(v, target, w):
    """v ni target tomon geometrik tortish (w = 0..1)."""
    return max(v, 1.0) ** (1 - w) * target ** w

_FGRE = re.compile(r'[-+]?(VC)?(MI|BC|PR|FZ)?FG')

def parse_trend(tk, t):
    """METAR oxiridagi TREND (BECMG/TEMPO ...) -> keyingi ~2 soat bashorati: [dict(kind, t0, t1, vis)] (t0/t1 = epoch)."""
    idx = next((j for j, x in enumerate(tk) if x in ('NOSIG', 'BECMG', 'TEMPO')), None)
    if idx is None or tk[idx] == 'NOSIG': return []
    end = next((j for j in range(idx, len(tk)) if tk[j] == 'RMK'), len(tk)); segs, cur = [], None
    for x in tk[idx:end]:
        if x in ('BECMG', 'TEMPO'): cur = dict(kind=x, tok=[]); segs.append(cur)
        elif cur is not None: cur['tok'].append(x)
    base = t.replace(hour=0, minute=0, second=0, microsecond=0); out = []
    for sg in segs:
        t0, t1, vis, fg = t, t + timedelta(hours=2), None, None
        for x in sg['tok']:
            m = re.fullmatch(r'(FM|TL|AT)(\d{2})(\d{2})', x)
            if m:
                c = base + timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
                if c < t - timedelta(minutes=30): c += timedelta(days=1)
                if m.group(1) in ('FM', 'AT'): t0 = c
                if m.group(1) == 'TL' or (m.group(1) == 'AT' and sg['kind'] == 'TEMPO'): t1 = c
            elif x == 'CAVOK': vis = 9999
            elif re.fullmatch(r'\d{4}', x) and vis is None: vis = int(x)
            elif _FGRE.fullmatch(x): fg = x
        if vis is None and fg: vis = 1500 if re.search(r'(MI|BC|PR)FG', fg) else 400
        if vis is None or t1 <= t0: continue
        out.append(dict(kind=sg['kind'], t0=t0.timestamp(), t1=t1.timestamp(), vis=vis))
    return out

def _vis_sm(v):
    if v is None: return None
    s = str(v).strip()
    if s.endswith('+'): return 9999
    try: return int(min(9999, float(s) * 1609.34))   # TAF koʻrinishi statut milyada
    except ValueError: return None

def fetch_taf(stations, now):
    """TAF (aviationweather.gov): METAR stansiyalari uchun prognozchi bashorati -> {icao: [dict(kind, t0, t1, vis)]}. TAF boʻlmasa {}."""
    ids = [s['icao'] for s in stations if s.get('icao') and s.get('type', 'metar') == 'metar']
    if not ids: return {}
    cp = PD('taf.json')
    try:
        c = json.load(open(cp, encoding='utf-8'))
        if now.timestamp() - c.get('at', 0) < 3000 and c.get('ids') == ids: return c['data']
    except (OSError, ValueError, KeyError): pass
    data = {}; txt = get('https://aviationweather.gov/api/data/taf?ids=' + ','.join(ids) + '&format=json', tries=2)
    try: arr = json.loads(txt) if txt else []
    except ValueError: arr = []
    for r in arr if isinstance(arr, list) else []:
        for g in r.get('fcsts') or []:
            try: t0, t1 = float(g['timeFrom']), float(g['timeTo'])
            except (KeyError, TypeError, ValueError): continue
            wxs = str(g.get('wxString') or ''); vis = _vis_sm(g.get('visib'))
            if vis is None and 'FG' in wxs: vis = 1500 if re.search(r'(MI|BC|PR)FG', wxs) else 400
            if vis is None or not r.get('icaoId'): continue
            data.setdefault(r['icaoId'], []).append(dict(kind=str(g.get('fcstChange') or 'BASE').upper(), t0=t0, t1=t1, vis=vis))
    print(f'TAF: {len(data)} / {len(ids)} stansiyada bor', file=sys.stderr)
    with open(cp, 'w', encoding='utf-8') as f: json.dump(dict(at=now.timestamp(), ids=ids, data=data), f, separators=(',', ':'))
    return data

def fetch_multi(cens, old=None):
    """Qoʻshimcha modellar (har biri alohida soʻrov): tuman qoidalari uchun kerakli maydonlar. Model yoʻq/xato boʻlsa oʻtkazib yuboriladi."""
    out = {}
    for m in MODELS:
        got = None
        for drop in ((), ('vis', 'wc')):   # ayrim modellarda koʻrinish/ob-havo kodi yoʻq: ularsiz qayta urinish
            keys = {k: v for k, v in BASE.items() if k not in drop}; pts, times, ok = [], None, True
            for i in range(0, len(cens), 50):
                ch = cens[i:i + 50]
                q = urllib.parse.urlencode(dict(latitude=','.join(f'{c[1]:.3f}' for c in ch), longitude=','.join(f'{c[0]:.3f}' for c in ch),
                    hourly=','.join(keys.values()), models=m, past_hours=24, forecast_hours=17, timezone='GMT', wind_speed_unit='ms'))
                txt = om_get('https://api.open-meteo.com/v1/forecast?' + q)
                try: j = json.loads(txt) if txt else None
                except ValueError: j = None
                if not j or (isinstance(j, dict) and j.get('error')): ok = False; break
                for r in (j if isinstance(j, list) else [j]):
                    h = r.get('hourly') or {}; times = times or h.get('time')
                    pts.append({k: (h.get(v) if h.get(v) is not None else h.get(f'{v}_{m}')) for k, v in BASE.items()})
            if ok and times and len(pts) == len(cens): got = dict(times=times, pts=pts); break
        if got: out[m] = got
        elif old and m in old: out[m] = old[m]; print(f'{m}: yangilanmadi, eski maʼlumot', file=sys.stderr)
        else: print(f'{m}: olinmadi, konsensusga kirmaydi', file=sys.stderr)
    return out

def build_multi(mm, ncen):
    """Keshdagi modellar -> {model: dict(ts, P)}. T, Td, RH, shamoldan birortasi yoʻq model konsensusga kirmaydi."""
    out = {}
    for m, d in (mm or {}).items():
        try:
            tsm = parse_times(d['times']); pts = d['pts']
            if len(pts) != ncen: continue
            Pm, ok = [], True
            for p in pts:
                q = {}
                for k, dflt in DF0.items():
                    v = p.get(k)
                    if v and any(x is not None for x in v): q[k] = fill(v, dflt)
                    elif k in ('T', 'Td', 'rh', 'ws'): ok = False; break
                    else: q[k] = [dflt] * len(tsm)
                if not ok: break
                Pm.append(q)
            if ok: out[m] = dict(ts=tsm, P=Pm)
            else: print(f'{m}: asosiy maydonlar yoʻq, konsensusga kirmaydi', file=sys.stderr)
        except Exception as ex: print(f'{m}: oʻqilmadi ({ex})', file=sys.stderr)
    return out

def fogvis2(v, T, Td, rh, ws, pr=0, cl=0, wc=0, e=None):
    """Model koʻrinishini tuzatish -> (koʻrinish m, belgi balansi pos-neg). Asosiy qoidalar + yogʻin + bulut + yer/inversiya/chegara qatlam + radiatsiya."""
    e = e or {}
    bias = e.get('sb', S_BIAS) + (0.3 if e.get('tpi', 0) <= TPI_BASIN else 0.0) + (0.3 if e.get('wpi', 0) >= 0.3 else 0.0)   # pastlik va suv yaqinligi: model quruqligi kattaroq
    s = max(0.0, T - Td - bias)
    if pr >= 0.2 or wc >= 51: return max(v, 2000), -3          # yogʻin: namlik tuman emas; xom model koʻrinishi (masalan 116 m) ishonchsiz
    if wc in (45, 48): return min(v, 800), 3                   # modelning oʻzi tuman deydi
    cap = None
    if cl >= 80:
        if s <= 0.5 and rh >= 98 and ws <= 2.5: cap = 800     # past bulut ostida ham quyuq tuman mumkin
        elif s <= 1.0 and rh >= 95 and ws <= 3.0: cap = 1500
    elif s <= 0.8 and rh >= 97 and ws <= 2.5: cap = 600
    elif s <= 1.5 and rh >= 94 and ws <= 3.0: cap = 800
    elif s <= 2.0 and rh >= 92 and ws <= 3.5: cap = 2500
    pos = neg = 0
    if 'tsx' in e: pos += e['tsx'] <= Td + 0.3; neg += e['tsx'] >= Td + 2.5   # yer shudringdan sovuq / iliq
    if 'g' in e:   pos += e['g'] >= 0.0;        neg += e['g'] <= -0.5          # inversiya / kuchli aralashish
    if 'blh' in e: pos += e['blh'] <= 200;      neg += e['blh'] >= 600         # past / baland chegara qatlam
    if 'sm' in e:  pos += e['sm'] >= 0.30                                       # nam tuproq
    if 'tpi' in e: pos += e['tpi'] <= TPI_BASIN; neg += e['tpi'] >= TPI_RIDGE   # pastlik / yonbagʻir-tepalik
    if 'wpi' in e: pos += e['wpi'] >= 0.3                                       # daryo, koʻl, kanal yaqin
    if 'cc' in e:  pos += e['cc'] <= 40; neg += (e['cc'] >= 90 and cl < 80)     # ochiq osmon radiatsion tuman sharti
    if 'cch' in e: neg += e['cch'] >= 85                                        # oʻrta/baland bulut sovishni sekinlatadi
    if 'pr24' in e: pos += e['pr24'] >= 1.0                                     # oxirgi 24 soatda yogʻin: nam yer
    if 'sn' in e:  pos += e['sn'] >= 0.02                                       # qor qoplami: sovuq yer
    sig = int(pos - neg)
    if cap is not None:
        if neg >= 2 and pos == 0: return max(v, 5000), sig  # fizik belgilar qarshi: tuman chiqarilmaydi (xom qiymat ham koʻtariladi)
        if pos >= 2 and neg == 0: cap = max(200, cap * 0.6) # belgilar tasdiqlaydi: quyuqroq tuman
        sw = e.get('sw')
        if sw is not None and sw >= 150 and not (sw < 300 and e.get('g', -1.0) >= 0.5 and e.get('blh', 9999) <= 200):   # quyosh: tuman tarqaladi (kuchli inversiyada kechikadi)
            cap = min(2500, cap * (1.5 if sw < 300 else 2.5))
        return max(50.0, cap if v >= cap else math.sqrt(max(v, 50.0) * cap) if GEOMEAN else v), sig   # xom qiymat bilan cap geometrik oʻrtachasi (116 m kabi ishonchsiz qiymat saqlanmaydi)
    if s <= 2.0 and rh >= 92 and ws <= 3.0 and cl < 80 and pos >= 3 and neg == 0: return min(v, 2500), sig   # qoidalar sezmagan, lekin belgilar kuchli
    if v < 2500 and not (s <= 2.0 and rh >= 92 and ws <= 3.5):   # tuman sharti bajarilmagan
        return (max(v, 5000) if (s > DRY_S or rh < DRY_RH or ws > 5.0) else max(v, 2500)), sig
    return v, sig

def adaptive_tau(p, ts, x, vis):
    """Kuzatuv tuzatmasining soʻnish vaqti (soat). Inversiya, past chegara qatlam, sokin shamol: tuman uzoq turadi (6-8 s). Yogʻin/kuchli shamol: qisqa."""
    if vis >= 3000 or not TAU_ADAPT: return TAU_H
    e = env(p, x, ts); wsx = lerp(ts, p['ws'], x); pr = lerp(ts, p['pr'], x)
    if pr >= 0.2 or wsx >= 4.0: return TAU_MIN
    tau = TAU_H
    if e.get('g', -9.0) >= 0.3: tau += 2.0
    if e.get('blh', 9999) <= 250: tau += 1.5
    if wsx <= 2.0: tau += 1.0
    if e.get('sw', 0.0) >= 300 and e.get('g', -9.0) < 0.0: tau -= 1.5
    return max(TAU_MIN, min(TAU_MAX, tau))

def make_corrector(stations, obs_by, home, cens, P, ts, modelvis, taf=None, now_ts=0):
    """Kuzatuvni modelga ARALASHTIRMAYDI, balki tuzatma sifatida qoʻshadi: xato = log(kuzatuv) - log(model, kuzatuv vaqtida);
    u tumanlarga masofa boʻyicha tarqatiladi va adaptiv tau bilan soʻnadi. Model tumanning keyinroq paydo boʻlishini koʻrsatsa, shu saqlanadi.
    Qoʻshimcha: METAR TREND va TAF pseudo-kuzatuv sifatida (oynasi ichida)."""
    info = {}
    for s in stations:
        k = sid(s)
        if not obs_by.get(k): continue
        h = home.get(k); hi = next(iter(h)) if h else min(range(len(cens)), key=lambda j: hav(cens[j][1], cens[j][0], s['lat'], s['lon']))
        info[k] = (s, hi)
    memo = {}; mmv = {}
    def mvm(hi, x):
        if (hi, x) not in mmv: mmv[(hi, x)] = math.log10(max(modelvis(hi, x), 50))
        return mmv[(hi, x)]
    def stn_err(k, ob, hi):
        key = (k, ob['t'])
        if key not in memo:
            x = ob['t'].timestamp()
            memo[key] = (math.log10(max(min(ob['vis'], 1e4), 50)) - mvm(hi, x), adaptive_tau(P[hi], ts, x, ob['vis']))
        return memo[key]
    def pseudo(k, x):
        out = []
        if not TREND_TAF or x <= now_ts: return out   # jonli kadrga bashorat aralashmaydi
        for tr in obs_by[k][-1].get('trend') or ():
            if tr['t0'] <= x <= tr['t1']: out.append((tr['vis'], 0.6 if tr['kind'] == 'BECMG' else 0.3))
        for g in (taf or {}).get(k, ()):
            if g['t0'] <= x <= g['t1']: out.append((g['vis'], 0.5 if g['kind'] in ('BASE', 'FM', 'BECMG') else 0.25 if g['kind'] == 'TEMPO' else 0.15))
        return out
    def corr(lm, t, c, i):
        num = den = 0.0; near = None; x = t.timestamp()
        for k, (s, hi) in info.items():
            o = obs_by[k]; ob = o[-1] if t >= o[-1]['t'] else min(o, key=lambda z: abs((z['t'] - t).total_seconds()))
            d = hav(c[1], c[0], s['lat'], s['lon']); fz, dz = dz_fac(i, s)   # fz: balandlik farqi boʻyicha vazn
            age = abs((t - ob['t']).total_seconds()) / 3600
            wd = 1.0 if i in home.get(k, ()) else (max(math.exp(-(d / R_INFL) ** 2), W_FAR * math.exp(-(d / R_WIDE) ** 2)) * fz if d <= WIDE_KM else 0.0)   # uzoq stansiya ham tuzatma beradi: stansiyasiz tumanlarda model ulushi kamayadi
            if wd > 0:
                e, tau = stn_err(k, ob, hi); w = math.exp(-age / tau) * wd; num += w * e; den += w
                for pv, pw in pseudo(k, x):
                    ww = wd * pw; num += ww * (math.log10(max(min(pv, 1e4), 50)) - mvm(hi, x)); den += ww
            if d <= NEAR_KM and age <= 1.5 and dz <= 150 and (near is None or d < near[0]): near = (d, ob['vis'])
        wt = min(1.0, den)
        # Tumanda oʻz stansiyasi yoʻq, model quyuq tuman desa-yu, yaqin stansiya ochiq havo (>=5 km) koʻrsatsa: modelga toʻliq ishonmaymiz
        if wt < 0.5 and near and near[1] >= 5000 and lm < math.log10(1000):
            lm = (1 - NEAR_W) * lm + NEAR_W * math.log10(min(near[1], 1e4))
        if den < 1e-6: return lm, 0.0
        return max(math.log10(50), min(4.0, lm + wt * num / den)), wt
    return corr

DIURN = {}

def load_diurn():
    try: d = json.load(open(PT('bias_hour.json'), encoding='utf-8'))
    except (OSError, ValueError): return {}, {}
    return {int(k): v[0] for k, v in d.items() if v[1] >= 5}, d

def save_diurn(raw, hour, b, n_cal):
    if b is None or n_cal < 3: return
    e = raw.get(str(hour), [b, 0]); k = max(0.1, 1.0 / (e[1] + 1)); raw[str(hour)] = [round(e[0] + k * (b - e[0]), 3), e[1] + 1]
    with open(PT('bias_hour.json'), 'w', encoding='utf-8') as f: json.dump(raw, f, separators=(',', ':'))

def _near_i(s, home, cens):
    h = home.get(sid(s))
    return next(iter(h)) if h else min(range(len(cens)), key=lambda k: hav(cens[k][1], cens[k][0], s['lat'], s['lon']))

def compact(path, days=14):
    """Fayldan `days` kundan eski qatorlarni oʻchiradi (birinchi ustun = ISO vaqt)."""
    if not os.path.exists(path): return
    cut = iso(datetime.now(UTC) - timedelta(days=days)); keep = []
    with open(path, encoding='utf-8') as f:
        hdr = f.readline(); keep = [l for l in f if l[:20] >= cut]
    with open(path + '.tmp', 'w', encoding='utf-8') as f: f.write(hdr); f.writelines(keep)
    os.replace(path + '.tmp', path)

def _append_unique(path, hdr, rows, keylen):
    seen = set()
    if os.path.exists(path):
        for l in open(path, encoding='utf-8'): seen.add(tuple(l.rstrip('\n').split(',')[:keylen]))
    fresh = not os.path.exists(path)
    with open(path, 'a', encoding='utf-8') as f:
        if fresh: f.write(hdr + '\n')
        for r in rows:
            if tuple(str(x) for x in r[:keylen]) in seen: continue
            f.write(','.join(map(str, r)) + '\n')

def archive_obs(stations, obs_by, now):
    """Haqiqiy kuzatuvlar arxivi (METAR + SYNOP): prognozni keyinroq baholash uchun. .private/obs_archive.csv"""
    rows = []
    for s in stations:
        for z in obs_by.get(sid(s)) or []:
            rows.append([iso(z['t']), sid(s), s.get('type', 'metar'), z['vis'], '' if z.get('temp') is None else z['temp'], '' if z.get('dew') is None else z['dew'], ' '.join(z.get('wx', [])) or '-'])
    path = PD('obs_archive.csv'); _append_unique(path, 't,id,type,vis,temp,dew,wx', rows, 2)
    if now.hour == 0 and now.minute < 30:
        for p_ in (path, PT('fcst_archive.csv'), PT('verify.csv'), PT('verify_synop.csv')): compact(p_)

ARC_LEADS = (1, 2, 3, 6, 9, 12)

def archive_fcst(stations, obs_by, home, cens, fc, now, n30):
    """Har soatda chiqarilgan prognozni (stansiya tumani uchun) arxivlaydi: oxirgi (kuzatuv bilan tuzatilgan), konsensus, xom model va persistentlik asosi."""
    mark = iso(now.replace(minute=0, second=0, microsecond=0)); lp = PT('fcst_last.txt')
    if os.path.exists(lp) and open(lp).read().strip() == mark: return
    rows = []
    for s in stations:
        o = obs_by.get(sid(s))
        if not o: continue
        L = o[-1]; age = (now - L['t']).total_seconds()
        if age > 7200: continue
        i = _near_i(s, home, cens)
        for k in ARC_LEADS:
            fr, cells = fc[k - 1]; z = cells[i]
            rows.append([mark, sid(s), k, fr['t'], s.get('type', 'metar'), z[0], z[1], z[2], -1 if z[3] is None else round(z[3], 2), L['vis'], int(age / 60)])
    if rows:
        path = PT('fcst_archive.csv'); fresh = not os.path.exists(path)
        with open(path, 'a', encoding='utf-8') as f:
            if fresh: f.write('run_t,id,lead_h,valid_t,type,final_vis,cons_vis,raw_vis,p,obs_vis_run,obs_age_min\n')
            for r in rows: f.write(','.join(map(str, r)) + '\n')
    with open(lp, 'w') as f: f.write(mark)

def _epoch(s): return datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC).timestamp()

def score():
    """python fetch_fog.py score [--thr 1000] -> prognoz aniqligi, lead boʻyicha (POD, FAR, CSI): oxirgi / konsensus / xom model / persistentlik.
    Haqiqat = METAR/SYNOP kuzatuvi (stansiya nuqtasi). Faqat prognoz chiqqandan KEYIN kelgan kuzatuv hisoblanadi."""
    import csv
    thr = float(sys.argv[sys.argv.index('--thr') + 1]) if '--thr' in sys.argv else 1000.0
    fp, op = PT('fcst_archive.csv'), PD('obs_archive.csv')
    if not (os.path.exists(fp) and os.path.exists(op)): sys.exit('Arxiv yoʻq: asosiy yurish bir necha kun ishlasin (.private/fcst_archive.csv, obs_archive.csv)')
    obs = {}
    for r in csv.DictReader(open(op, encoding='utf-8')):
        try: obs.setdefault(r['id'], []).append((_epoch(r['t']), float(r['vis'])))
        except (ValueError, KeyError): pass
    for v in obs.values(): v.sort()
    st = {}; used = 0
    for r in csv.DictReader(open(fp, encoding='utf-8')):
        o = obs.get(r['id'])
        if not o: continue
        try: vt = _epoch(r['valid_t']); rt = _epoch(r['run_t'])
        except (ValueError, KeyError): continue
        j = bisect.bisect_left([z[0] for z in o], vt); cand = [o[k] for k in (j - 1, j) if 0 <= k < len(o)]
        if not cand: continue
        z = min(cand, key=lambda q: abs(q[0] - vt))
        if abs(z[0] - vt) > 1800 or z[0] <= rt: continue
        ev = z[1] < thr; used += 1
        for name, key in (('final', 'final_vis'), ('cons', 'cons_vis'), ('raw', 'raw_vis'), ('persist', 'obs_vis_run')):
            if r.get(key) in (None, ''): continue
            f = float(r[key]) < thr; c = st.setdefault(int(r['lead_h']), {}).setdefault(name, [0, 0, 0, 0])
            c[0] += ev and f; c[1] += f and not ev; c[2] += ev and not f; c[3] += not ev and not f
    print(f'Tuman = koʻrinish < {thr:.0f} m | solishtirilgan juftlik: {used}')
    res = {}
    for lead in sorted(st):
        line = [f'+{lead:>2}s']
        for name in ('final', 'cons', 'raw', 'persist'):
            c = st[lead].get(name)
            if not c: continue
            tp, fpp, fn, tn = c; pod = tp / (tp + fn) if tp + fn else None; far = fpp / (tp + fpp) if tp + fpp else None; csi = tp / (tp + fpp + fn) if tp + fpp + fn else None
            res.setdefault(lead, {})[name] = dict(n=sum(c), events=tp + fn, pod=pod, far=far, csi=csi)
            fm = lambda v: ' -- ' if v is None else f'{v:.2f}'
            line.append(f'{name}: tuman={tp + fn} POD {fm(pod)} FAR {fm(far)} CSI {fm(csi)}')
        print(' | '.join(line))
    with open(PT('score.json'), 'w', encoding='utf-8') as f: json.dump(res, f, indent=1)
    if not any(v.get('final', {}).get('events', 0) >= 20 for v in res.values()): print('ESLATMA: tuman hodisalari 20 tadan kam: natija statistik jihatdan ishonchsiz', file=sys.stderr)

def tune():
    """python fetch_fog.py tune -> .private/verify.csv boʻyicha asosiy qoida (T-Td, RH, shamol) chegaralarini CSI boʻyicha qidiradi."""
    import csv, itertools
    p = PT('verify.csv')
    if not os.path.exists(p): sys.exit('verify.csv yoʻq')
    R = []
    for r in csv.DictReader(open(p, encoding='utf-8')):
        try: R.append((float(r['obs_vis']) < 1000, float(r['t_td_model']) - float(r['bias_used']), float(r['rh']), float(r['ws']), float(r['model_precip']) < 0.2 and float(r['model_cloud_low']) < 80))
        except (ValueError, KeyError): pass
    ne = sum(1 for z in R if z[0])
    print(f'qator: {len(R)}, tuman hodisasi: {ne}')
    if ne < 20: print('ESLATMA: hodisa kam: tavsiya ishonchsiz', file=sys.stderr)
    def csi(s, rh, w):
        tp = fp = fn = 0
        for ev, ttd, r_, w_, ok in R:
            f = ok and ttd <= s and r_ >= rh and w_ <= w; tp += ev and f; fp += f and not ev; fn += ev and not f
        return tp / (tp + fp + fn) if tp + fp + fn else 0.0
    grid = sorted(((csi(s, rh, w), s, rh, w) for s, rh, w in itertools.product((0.5, 0.8, 1.0, 1.5, 2.0), (90, 92, 94, 95, 97, 98), (1.5, 2.0, 2.5, 3.0, 3.5, 4.0))), reverse=True)
    print(f'hozirgi (0.8 K, 97 %, 2.5 m/s): CSI {csi(0.8, 97, 2.5):.2f}')
    for c, s, rh, w in grid[:5]: print(f'CSI {c:.2f}: T-Td <= {s} K, RH >= {rh} %, shamol <= {w} m/s')

ts_g = []

def main():
    now = datetime.now(UTC)
    dp = next((p for p in (D('data', 'districts.json'), D('districts.json')) if os.path.exists(p)), None)
    if not dp: sys.exit('districts.json topilmadi (data/ papkasiga qoʻying)')
    feats = json.load(open(dp, encoding='utf-8'))['features']; cens = sample_points(feats)
    stations = json.load(open(D('stations.json'), encoding='utf-8'))
    UZC[:] = cens
    found, pre = discover_metar(now)   # barcha METAR avtomatik; stations.json dagi yozuv nomni ustidan bosadi
    have = {s['icao'] for s in stations if s.get('icao')}
    stations += [s for k, s in found.items() if k not in have]
    new = discover_synop(now, stations)   # roʻyxatdagi stansiyalardan tashqari barcha faol SYNOP stansiyalar
    stations += new   # SYNOP faqat xotirada va .private keshida: stations.json ga YOZILMAYDI
    try:   # pogodaiklimat.ru: NOAA roʻyxatida yoʻq stansiyalar (koordinatasi saytning oʻzidan)
        have_w = {s.get('wmo') for s in stations if s.get('wmo')}; metar_ = [s for s in stations if s.get('type', 'metar') == 'metar']
        add = [s for s in pgk_stations(now) if s['wmo'] not in have_w and not any(hav(s['lat'], s['lon'], m['lat'], m['lon']) < 3 for m in metar_)]
        stations += add; print(f'pogodaiklimat: {len(add)} ta yangi SYNOP stansiya qoʻshildi', file=sys.stderr)
    except Exception as ex: print('pogodaiklimat stansiyalari olinmadi:', ex, file=sys.stderr)
    cp = PD('model.json')   # model keshi .private da: gitga tushmaydi, actions/cache bilan saqlanadi
    try: cache = json.load(open(cp, encoding='utf-8')) if os.path.exists(cp) else None
    except ValueError: cache = None
    model = fetch_model(cens, now, cache)
    if model is not cache:   # darhol saqlanadi: keyingi qismda xato boʻlsa ham qayta yuklanmaydi
        with open(cp + '.tmp', 'w', encoding='utf-8') as f: json.dump(model, f, separators=(',', ':'), ensure_ascii=False)
        os.replace(cp + '.tmp', cp)
    mst = [s for s in stations if s.get('type', 'metar') == 'metar']; sst = [s for s in stations if s.get('type') == 'synop']
    obs_by = fetch_metar(mst, now, pre); obs_by.update(fetch_synop(sst, now))
    obs_use = {k: v for k, v in obs_by.items() if k not in HOLD}   # HOLD stansiyalar faqat baholash uchun: kalibrlash/tuzatmaga kirmaydi
    ts = parse_times(model['times']); ts_g.append(ts)
    prep = lambda p: {k: (fill(v, DF0[k]) if k in DF0 else (fill(v, 0) if v and any(x is not None for x in v) else None)) for k, v in p.items()}
    P = [prep(p) for p in model['pts']]
    for p, el in zip(P, model.get('elev', [0] * len(P))): p['elev'] = el
    terr = load_terrain(cens, stations); water = load_water(cens)   # relyef va suv (yoʻq boʻlsa model ularsiz ishlaydi)
    for i, p in enumerate(P):
        if terr: p['tpi'] = terr[i]['tpi']
        if water: p['wpi'] = water[i]['wpi']
    MP = build_multi(model.get('mm'), len(cens)) if CONSENSUS else {}
    n30 = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    live_t = [n30 - timedelta(minutes=30 * k) for k in range(LIVE_H * 2, -1, -1)]; fc_t = [n30 + timedelta(hours=k) for k in range(1, 13)]
    home = home_districts(feats, stations)
    dm, raw_d = load_diurn(); DIURN.clear(); DIURN.update(dm)
    sb, n_cal, bmean = calib_bias(stations, obs_use, home, cens, P, ts, now)   # METAR+SYNOP T-Td bilan model quruqligini tuzatish
    for p, v in zip(P, sb): p['sb'] = v; p['h0'] = now.hour
    save_diurn(raw_d, now.hour, bmean, n_cal)
    dt = district_temps(stations, obs_use, home, cens, P, ts, now)
    taf = fetch_taf(stations, now) if TREND_TAF else {}
    print(f'T-Td kalibrlash: {n_cal} ta stansiya, tuzatma {min(sb):.2f}..{max(sb):.2f} K | modellar: 1 + {len(MP)} ({", ".join(MP) or "-"}) | sutkalik tuzatma soatlari: {len(DIURN)}', file=sys.stderr)
    def raw_vis(p, x): return min(max(lerp(ts, p['vis'], x, True), 50), 1e4)
    def mv2(p, x):
        return fogvis2(raw_vis(p, x), lerp(ts, p['T'], x), lerp(ts, p['Td'], x), lerp(ts, p['rh'], x), lerp(ts, p['ws'], x), lerp(ts, p['pr'], x), lerp(ts, p['cl'], x), lerp(ts, p['wc'], x), env(p, x, ts))
    def mv(p, x): return mv2(p, x)[0]
    def cons(i, x):   # boshqa modellar: (tuman deganlar soni, jami)
        nf = n = 0; st = {k: P[i][k] for k in ('tpi', 'wpi', 'sb') if P[i].get(k) is not None}
        for m, d in MP.items():
            q = d['P'][i]; tm = d['ts']
            vv = fogvis(min(max(lerp(tm, q['vis'], x, True), 50), 1e4), lerp(tm, q['T'], x), lerp(tm, q['Td'], x), lerp(tm, q['rh'], x), lerp(tm, q['ws'], x), lerp(tm, q['pr'], x), lerp(tm, q['cl'], x), lerp(tm, q['wc'], x), st)
            n += 1; nf += vv < 1000
        return nf, n
    nts = now.timestamp(); sat, ens = {}, None
    if _F('FOG_SAT'):
        try: sat = satfog.load_sat(PT('sat.json'), satfog.district_pixels(feats, polys, pip, cens), cens, nts, PD('sat_last.png'))
        except Exception as ex: print('yo‘ldosh ishlamadi:', ex, file=sys.stderr)
    if _F('FOG_ENS'): ens = satfog.load_ens(PD('ens.json'), cens, nts)
    print(f'yo‘ldosh tasvirlari: {len(sat)} | ansambl: {"bor" if ens else "yo‘q"}', file=sys.stderr)
    def humid(i, x): return lerp(ts, P[i]['rh'], x) >= 90 and lerp(ts, P[i]['ws'], x) <= 3.5 and lerp(ts, P[i]['pr'], x) < 0.2
    def pre_obs(i, x):   # kuzatuvsiz yakuniy model: qoidalar + konsensus -> (koʻrinish, qoidalarsiz-konsensussiz qiymat, tuman ulushi, belgi balansi)
        v, sig = mv2(P[i], x); v0 = v; nf, n = cons(i, x); pf = (nf + (v < 1000)) / (n + 1) if n else None
        if n >= 2:
            if v < 1000 and nf == 0: v = pull(v, 2500, LONELY_W)    # yolgʻiz model tuman deydi (masalan, Chust): ishonchsiz
            elif v >= 1000 and nf == n: v = pull(v, 800, AGREE_W)   # hamma boshqa modellar tuman deydi
        pe = satfog.ens_at(ens, i, x)
        if pe is not None:
            if pe >= 0.3 and v >= 1000 and humid(i, x): v = pull(v, 800, 0.5 * pe)
            elif pe == 0 and v < 1000: v = pull(v, 2000, 0.15)
        return v, v0, pf, sig
    corr = make_corrector(stations, obs_use, home, cens, P, ts, lambda i, x: pre_obs(i, x)[0], taf, now.timestamp())
    def frame(t):
        x = t.timestamp(); cells = []
        for i, (c, p) in enumerate(zip(cens, P)):
            v, v0, pf, sig = pre_obs(i, x); lv, wt = corr(math.log10(max(v, 50)), t, c, i)
            frac, sw_ = satfog.sat_at(sat, i, x, nts)
            lv = math.log10(max(50, satfog.apply_sat(10 ** lv, frac, sw_, humid(i, x), wt)))
            cf = 50 + 10 * max(-3, min(3, sig)) + (0 if pf is None else (pf - 0.5) * 30)   # ishonchlilik 5..95: belgilar + konsensus; kuzatuv boʻlsa 90 ga yaqinlashadi
            cf = int(round(max(5, min(95, cf)) * (1 - wt) + 90 * wt))
            cells.append((int(round(10 ** lv)), int(round(v)), int(round(raw_vis(p, x))), pf, cf))
        fr = dict(t=iso(t), d=[z[0] for z in cells], c=[z[4] for z in cells])
        fr['s'] = [-1 if a[0] is None or a[1] <= 0 else int(round(a[0] * 100)) for a in (satfog.sat_at(sat, i, x, nts) for i in range(len(cens)))]
        fr['e'] = [-1 if a is None else int(round(a * 100)) for a in (satfog.ens_at(ens, i, x) for i in range(len(cens)))]
        if MP: fr['p'] = [-1 if z[3] is None else int(round(z[3] * 100)) for z in cells]
        return fr, cells
    smap = {sid(st): st for st in stations}
    def obs_at(k, t):   # t vaqtiga eng yaqin HAQIQIY kuzatuv (±45 daqiqa; oxirgi kuzatuvdan keyingi kadrlar uchun 90 daqiqagacha)
        o = obs_use.get(k)
        if not o: return None
        n = min(o, key=lambda z: abs((z['t'] - t).total_seconds()))
        if abs((n['t'] - t).total_seconds()) <= 2700: return n
        if t >= o[-1]['t'] and (t - o[-1]['t']).total_seconds() <= 5400: return o[-1]
        return None
    def live_frame(t):   # JONLI: model, konsensus, ansambl YOʻQ: faqat METAR/SYNOP kuzatuvlari
        x = t.timestamp(); at = {k: obs_at(k, t) for k in obs_use}; at = {k: v for k, v in at.items() if v and k in smap}
        dd_, cc_ = [], []
        for i, c in enumerate(cens):
            own = [math.log10(max(min(o['vis'], 1e4), 50)) for k, o in at.items() if i in home.get(k, ())]   # tumanda oʻz stansiyasi bor: oʻsha oʻlchov
            if own: dd_.append(int(round(10 ** (sum(own) / len(own))))); cc_.append(95); continue
            num = den = 0.0; dmin = 1e9   # tumanda stansiya yoʻq: atrofdagi stansiyalar oraligʻida interpolyatsiya (1/(d+5)^2, balandlik farqi bilan), model YOʻQ
            for k, o in at.items():
                st = smap[k]; d = hav(c[1], c[0], st['lat'], st['lon'])
                if d > LIVE_KM: continue
                fz, _ = dz_fac(i, st); w = max(fz, 0.05) / (d + 5.0) ** 2
                num += w * math.log10(max(min(o['vis'], 1e4), 50)); den += w; dmin = min(dmin, d)
            if den <= 0: dd_.append(-1); cc_.append(0)   # LIVE_KM ichida hech bir haqiqiy stansiya yoʻq
            else: dd_.append(int(round(10 ** (num / den)))); cc_.append(int(max(20, 90 - dmin)))   # uzoqroq stansiya = past ishonch
        fr = dict(t=iso(t), d=dd_, c=cc_)
        fr['s'] = [-1 if a[0] is None or a[1] <= 0 else int(round(a[0] * 100)) for a in (satfog.sat_at(sat, i, x, nts) for i in range(len(cens)))]
        fr['e'] = [-1] * len(cens)
        if MP: fr['p'] = [-1] * len(cens)
        return fr, None
    live = [live_frame(t) for t in live_t]; fc = [frame(t) for t in fc_t]
    verify(stations, obs_by, home, cens, P, mv, now, cons)
    archive_obs(stations, obs_by, now); archive_fcst(stations, obs_by, home, cens, fc, now, n30)
    if sat:
        rows = dict(n=[], d=[])
        for s in stations:
            i = _near_i(s, home, cens)
            for o in obs_by.get(sid(s), []):
                k = min(sat, key=lambda z: abs(z - o['t'].timestamp()))
                if abs(k - o['t'].timestamp()) <= 900 and sat[k][i][1] and sat[k][i][2] in rows: rows[sat[k][i][2]].append((iso(o['t']), sid(s), o['vis'], *sat[k][i][1]))
        satfog.log_verify(PT('sat_verify.csv'), rows['n']); satfog.log_verify(PT('sat_verify_day.csv'), rows['d'])
    metar = []
    for s in stations:
        if s.get('type') == 'synop' or s.get('ext'): continue   # chet el METAR va SYNOP yopiq: modelga kiradi, xaritaga/fog.json ga chiqmaydi
        o = obs_by.get(sid(s))
        if not o and s.get('auto'): continue   # avto-topilgan, maʼlumoti yoʻq stansiya: xaritani ifloslantirmaydi
        if not o:  # METARsiz / maʼlumoti yopiq stansiya: faqat xaritada nuqta sifatida chiqadi
            print('Fakt yoʻq:', sid(s), file=sys.stderr)
            metar.append(dict(icao=sid(s), type='nodata', name=s['name'], lat=s['lat'], lon=s['lon'], raw='', t=None, vis=None, temp=None, dew=None, hist=[])); continue
        L = o[-1]; hist = []
        for k in range(LIVE_H * 2, -1, -1):
            tg = L['t'] - timedelta(minutes=30 * k); n = min(o, key=lambda z: abs((z['t'] - tg).total_seconds()))
            hist.append(n['vis'] if abs((n['t'] - tg).total_seconds()) <= 1500 else (hist[-1] if hist else L['vis']))
        metar.append(dict(icao=s['icao'], type='metar', name=s['name'], lat=s['lat'], lon=s['lon'], raw=L['raw'], t=iso(L['t']), vis=L['vis'], temp=None, dew=None, hist=hist))   # METAR harorati fog.json ga chiqmaydi: harorat dt (tuman) dan
    stats = dict(total=len(mst), metar=len(mst), auto=sum(1 for s in mst if s.get('auto')),
                 with_data=sum(1 for m in metar if m['type'] in ('metar', 'synop')), no_data=sum(1 for m in metar if m['type'] == 'nodata'))
    print('Stansiyalar:', stats, file=sys.stderr)
    if sst: print(f"SYNOP: soʻrov {SYN_DIAG['req']}, Ogimet'dan {SYN_DIAG['ogimet']}, NCEI zaxirasidan {SYN_DIAG['ncei']}, pogodaiklimat {SYN_DIAG['pgk']}, maʼlumotsiz {len(SYN_DIAG['empty'])}; T-Td kalibrlashda {n_cal} ta stansiya", file=sys.stderr)
    for h in SYN_DIAG['heads']: print('  Ogimet javobi (maʼlumotsiz stansiya):', h, file=sys.stderr)
    try: wxd = district_wx(cens, stations, obs_by, home, now, P, ts)   # tumanlar uchun ob-havo hodisasi (qor, yomgʻir, tuman...)
    except Exception as ex: wxd = None; print('ob-havo hodisasi hisoblanmadi:', ex, file=sys.stderr)
    out = dict(ver=2, updated=iso(now), models=1 + len(MP), stats=stats, dt=dt, live=[f for f, _ in live], fcst=[f for f, _ in fc], metar=metar, wx=wxd)
    os.makedirs(D('data'), exist_ok=True)
    for path, obj in ((cp, model), (D('data', f'fog{TAG}.json'), out)):
        with open(path + '.tmp', 'w', encoding='utf-8') as f: json.dump(obj, f, separators=(',', ':'), ensure_ascii=False)
        os.replace(path + '.tmp', path)
    print('tayyor:', len(feats), 'tuman,', sum(m['type'] == 'metar' for m in metar), 'METAR,', sum(m['type'] == 'nodata' for m in metar), 'maʼlumotsiz stansiya,', iso(now))

if __name__ == '__main__':
    satfog.tune(PT('sat_verify.csv')) if sys.argv[1:] == ['sattune'] else satfog.tune(PT('sat_verify_day.csv'), 'd') if sys.argv[1:] == ['sattuneday'] else update_stations() if sys.argv[1:] == ['stations'] else hide() if sys.argv[1:] == ['hide'] else names() if sys.argv[1:] == ['names'] else geo() if sys.argv[1:] == ['geo'] else report() if sys.argv[1:] == ['report'] else score() if sys.argv[1:2] == ['score'] else tune() if sys.argv[1:] == ['tune'] else main()
