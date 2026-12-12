"""data.json, temp.json, regions.json, districts.json. Limit tugasa cache.json dan davom etadi."""
import json, os, time, base64, array, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
R, C, NF, MISS = 35, 69, 24, 65535
LAT0, LON0, LAT1, LON1 = 36.99679506289477, 55.998613833203024, 45.596891962756125, 73.00102100883107
IDS = ["ecmwf_ifs025", "ecmwf_aifs025_single", "icon_global", "gfs_global"]
PTS = [(round(LAT0+i*(LAT1-LAT0)/(R-1), 3), round(LON0+j*(LON1-LON0)/(C-1), 3)) for i in range(R) for j in range(C)]
CHUNK = 100

def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; MeteoMap/1.0)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)

def dump(name, obj):
    with open(name, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))

for name, lvl in (("regions.json", "ADM1"), ("districts.json", "ADM2")):
    if not os.path.exists(name):
        meta = get(f"https://www.geoboundaries.org/api/current/gbOpen/UZB/{lvl}/")
        dump(name, get(meta["simplifiedGeometryGeoJSON"]))

def rings(g):
    return g["coordinates"] if g["type"] == "Polygon" else [r for p in g["coordinates"] for r in p]

def inside(x, y, rs):
    c = False
    for r in rs:
        for a, b in zip(r, r[1:]):
            if (a[1] > y) != (b[1] > y) and x < (b[0]-a[0])*(y-a[1])/(b[1]-a[1]) + a[0]:
                c = not c
    return c

# tumanlar ro'yxati: bir marta yaratiladi, nomlarni qo'lda tuzatish mumkin
if not os.path.exists("tumanlar.json"):
    regions = json.load(open("regions.json", encoding="utf-8"))["features"]
    out = {}
    for f in json.load(open("districts.json", encoding="utf-8"))["features"]:
        r = max(rings(f["geometry"]), key=len)
        x, y = sum(p[0] for p in r)/len(r), sum(p[1] for p in r)/len(r)
        reg = next((g["properties"]["shapeName"] for g in regions if inside(x, y, rings(g["geometry"]))), "Boshqa")
        out.setdefault(reg, {})[f["properties"]["shapeID"]] = f["properties"]["shapeName"]
    with open("tumanlar.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

# viloyat chegarasi tuzatishi: markaz nuqtasi noto'g'ri viloyatga tushgan tumanlar (har safar tekshiriladi)
def _n(t):
    return t.lower().replace("'", "").replace("\u2018", "").replace("\u2019", "").replace("`", "")
FIX = {"bulung": "samar"}  # tuman nomi boshlanishi -> to'g'ri viloyat nomi boshlanishi
_td = json.load(open("tumanlar.json", encoding="utf-8"))
_changed = False
for _frag, _reg in FIX.items():
    _target = next((k for k in _td if _n(k).startswith(_reg)), None)
    if not _target:
        continue
    for _k in list(_td):
        if _k == _target:
            continue
        for _id, _name in list(_td[_k].items()):
            if _n(_name).startswith(_frag):
                _td[_target][_id] = _td[_k].pop(_id)
                _changed = True
        if not _td[_k]:
            del _td[_k]
if _changed:
    with open("tumanlar.json", "w", encoding="utf-8") as fh:
        json.dump(_td, fh, ensure_ascii=False, indent=1)

now = datetime.now(timezone.utc)
run = f"{now:%Y-%m-%d}-{now.hour // 12}"
try:
    cache = json.load(open("cache.json"))
except Exception:
    cache = {}
def fresh():
    t = now + timedelta(hours=5)  # Toshkent vaqti
    # h0: prognoz yangilanish soatidan boshlanadi (00:00 dan emas); davr: shu soatdan keyingi 72 soat
    return {"run": run, "day": f"{t:%Y-%m-%d}", "h0": t.hour, "start": f"{t:%Y-%m-%dT%H}:00", "parts": {}, "done": False}
if cache.get("run") != run:
    cache = fresh()
if cache["done"]:
    # har ishga tushganda (qo'lda ham, avtomatik ham) ma'lumot qaytadan yangilanadi
    cache = fresh()
cache.setdefault("h0", 0)  # eski cache (h0 yo'q) 00:00 dan olingan edi
h0 = cache["h0"]
cache.setdefault("start", f"{cache['day']}T{h0:02d}:00")
day = datetime.strptime(cache["day"], "%Y-%m-%d")
START = datetime.strptime(cache["start"], "%Y-%m-%dT%H:%M")
END = START + timedelta(hours=72)  # masalan 17:00 da yangilansa -> 3 kundan keyingi 17:00 gacha (72 soat)

def val(h, name, i):
    a = h.get(name) or []
    return a[i] if i < len(a) else None

def enc(v, off=0):
    return MISS if v is None else max(0, min(65534, round((v + off) * 100)))

def point(h, h0=0):
    out = {"p": [], "r": [], "s": [], "t": []}
    for m in IDS:
        row = {k: [] for k in out}
        for k in range(NF):
            def total(var):
                x = [val(h, f"{var}_{m}", i) for i in range(h0+k*3+1, h0+k*3+4)]
                return None if None in x else sum(x)
            p, s = total("precipitation"), total("snowfall")
            sw = None if s is None else s / 0.7
            t = [val(h, f"temperature_2m_{m}", i) for i in range(h0+k*3, h0+k*3+3)]
            row["p"].append(enc(p))
            row["s"].append(enc(sw))
            row["r"].append(enc(None if p is None or sw is None else max(0, p - sw)))
            row["t"].append(enc(None if None in t else sum(t) / 3, 80))
        for k in out:
            out[k].append(row[k])
    return out

for a in range(0, len(PTS), CHUNK):
    if str(a) in cache["parts"]:
        continue
    part = PTS[a:a+CHUNK]
    url = ("https://api.open-meteo.com/v1/forecast?latitude=" + ",".join(str(p[0]) for p in part)
           + "&longitude=" + ",".join(str(p[1]) for p in part)
           + "&hourly=precipitation,snowfall,temperature_2m&models=" + ",".join(IDS)
           + f"&timezone=Asia%2FTashkent&start_date={day:%Y-%m-%d}&end_date={END:%Y-%m-%d}")
    try:
        res = get(url)
    except urllib.error.URLError as e:
        dump("cache.json", cache)
        print("To'xtadi:", e, "- keyingi ishga tushishda davom etadi")
        raise SystemExit(0)
    cache["parts"][str(a)] = [point(x["hourly"], h0) for x in res]
    dump("cache.json", cache)
    print(a + len(part), "/", len(PTS), flush=True)
    time.sleep(20)

pts = [p for a in range(0, len(PTS), CHUNK) for p in cache["parts"][str(a)]]
# --- holat: ok (yogʻin bor) / dry (aniqlangan, yogʻin yoʻq) / nodata (hech bir nuqtada yogʻin prognozi aniqlanmagan)
CHANNEL = "@kuzatuv_meteo"
_v = [v for p in pts for row in p["p"] for v in row if v != MISS]
state = "nodata" if not _v else ("ok" if any(v >= 10 for v in _v) else "dry")  # 10 = 0.1 mm / 3 soat
status = {"state": state, "updated": int(time.time()*1000), "from": cache["start"], "to": f"{END:%Y-%m-%dT%H}:00", "hours": 72, "channel": CHANNEL,
          "button": {"text": "Kanalga obuna boʻlish", "url": "https://t.me/" + CHANNEL.lstrip("@")}}
if state == "dry":
    status.update(png="dry.png", text="Keyingi 3 kun uchun Oʻzbekiston boʻyicha yogʻingarchilik kutilmaydi. Oʻzgarishlarni kuzatib borish uchun kanalga obuna boʻling.")
if state == "nodata":
    # hech qayerda prognoz yoʻq: animatsiya chiqarilmaydi, yangilanmaydi, eskisi ham oʻchiriladi
    for f in ("data.json", "temp.json"):
        if os.path.exists(f): os.remove(f)
    dump("status.json", status)
    cache.update(done=True, parts={}); dump("cache.json", cache)
    print("Yogʻin prognozi aniqlanmadi: animatsiya toʻxtatildi")
    raise SystemExit(0)
def pack(key):
    return [base64.b64encode(array.array("H", [v for p in pts for v in p[key][m]]).tobytes()).decode() for m in range(len(IDS))]
base = {"R": R, "C": C, "NF": NF, "ids": IDS, "t0": cache["day"], "h0": h0, "from": cache["start"], "hours": 72, "dry": state == "dry", "saved": int(time.time()*1000), "slot": 0}
dump("data.json", {**base, "d": pack("p"), "r": pack("r"), "s": pack("s")})
dump("temp.json", {**base, "d": pack("t")})
cache.update(done=True, parts={})
dump("cache.json", cache)
dump("status.json", status)
