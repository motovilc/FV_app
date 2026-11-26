#!/usr/bin/env python3
"""Domača energija: lokalni strežnik.

Zagon:   python server.py          (odpre http://localhost:8765)
Preizkus: python server.py --test   (izpiše surove odgovore virov, za iskanje napak)

Potrebuje samo Python 3.9+ (brez dodatnih paketov). Ključi so v datoteki nastavitve.env.
"""
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIR = Path(__file__).resolve().parent
CACHE_FILE = DIR / "cache.json"
PORT = 8765

STATE = {"live": None, "today": None, "balance": None, "car": None, "errors": {}}


# ---------- nastavitve in predpomnilnik ----------
def load_env():
    cfg = {}
    f = DIR / "nastavitve.env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.strip().strip("\"'")
                if v:
                    cfg[k.strip()] = v
    return cfg


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")


def short(e):
    if isinstance(e, urllib.error.HTTPError):
        hint = {401: " (napačen ključ ali žeton)", 403: " (dostop zavrnjen)", 429: " (preveč klicev)"}.get(e.code, "")
        return f"HTTP {e.code}{hint}"
    if isinstance(e, urllib.error.URLError):
        return "ni povezave"
    return f"{type(e).__name__}: {e}"[:120]


# ---------- Moj Elektro: dnevna stanja števca ----------
ME_URL = "https://api.informatika.si/mojelektro/v1/meter-readings"
RT_IN = "32.0.4.1.1.2.12.0.0.0.0.0.0.0.0.3.72.0"    # prejeta energija (iz omrežja), dnevno stanje, kWh
RT_OUT = "32.0.4.1.19.2.12.0.0.0.0.0.0.0.0.3.72.0"  # oddana energija (v omrežje), dnevno stanje, kWh


def me_fetch(cfg, start, end):
    q = urllib.parse.urlencode([
        ("usagePoint", cfg["MOJELEKTRO_MERILNO_MESTO"]),
        ("startTime", start.isoformat()), ("endTime", end.isoformat()),
        ("option", "ReadingType=" + RT_IN), ("option", "ReadingType=" + RT_OUT),
    ])
    req = urllib.request.Request(ME_URL + "?" + q, headers={
        "X-API-TOKEN": cfg["MOJELEKTRO_ZETON"], "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def me_parse(data, store):
    n = 0
    for block in data.get("intervalBlocks") or []:
        key = {RT_IN: "in", RT_OUT: "out"}.get(block.get("readingType"))
        if not key:
            continue
        for r in block.get("intervalReadings") or []:
            try:
                store[key][str(r["timestamp"])[:10]] = float(r["value"])
                n += 1
            except (KeyError, TypeError, ValueError):
                pass
    return n


def month_ranges(start, end):
    a = start.replace(day=1)
    while a <= end:
        nxt = (a.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield a, nxt - timedelta(days=1)
        a = nxt


def me_update(cfg, cache):
    st = cache.setdefault("me", {"in": {}, "out": {}})
    today = date.today()
    for a, b in month_ranges(date(today.year - 1, 1, 1), today):
        days = [(a + timedelta(i)).isoformat() for i in range((b - a).days + 1)]
        full = all(d in st["in"] and d in st["out"] for d in days)
        if full and b < today - timedelta(days=3):
            continue
        me_parse(me_fetch(cfg, a, min(b + timedelta(days=1), today)), st)
        time.sleep(0.4)
    save_cache(cache)


def me_series(st, year):
    """Kumulativno stanje (oddano minus prejeto) po dnevih od 1. januarja."""
    days = sorted(d for d in st["in"] if d[:4] == str(year) and d in st["out"])
    if not days:
        return [], None
    base = days[0]
    i0, o0 = st["in"][base], st["out"][base]
    d, last = date.fromisoformat(base), date.fromisoformat(days[-1])
    out = [0.0] * (d - date(year, 1, 1)).days
    val = 0.0
    while d <= last:
        k = d.isoformat()
        if k in st["in"] and k in st["out"]:
            val = (st["out"][k] - o0) - (st["in"][k] - i0)
        out.append(round(val, 1))
        d += timedelta(days=1)
    return out, days[-1]


def balance_from_cache(cache):
    st = cache.get("me") or {"in": {}, "out": {}}
    y = date.today().year
    cur, as_of = me_series(st, y)
    prev, _ = me_series(st, y - 1)
    if not cur or not prev:
        return None
    return {"cur": cur, "prev": prev, "asOf": as_of}


# ---------- myenergi (Zappi) ----------
def my_open(cfg, url):
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, url, cfg["MYENERGI_HUB_SERIJSKA"], cfg["MYENERGI_API_KLJUC"])
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr))
    return opener.open(url, timeout=25)


def my_host(cfg):
    if cfg.get("MYENERGI_STREZNIK"):
        return "https://" + cfg["MYENERGI_STREZNIK"].replace("https://", "").strip("/")
    try:
        with my_open(cfg, "https://director.myenergi.net/cgi-jstatus-Z") as r:
            asn = r.headers.get("x_myenergi-asn")
            if asn and asn != "undefined":
                return "https://" + asn
    except urllib.error.HTTPError as e:
        asn = e.headers.get("x_myenergi-asn") if e.headers else None
        if asn and asn != "undefined":
            return "https://" + asn
        if e.code == 401:
            raise
    except urllib.error.URLError:
        pass
    return "https://s18.myenergi.net"


def my_status(cfg, host):
    with my_open(cfg, host + "/cgi-jstatus-Z") as r:
        data = json.load(r)
    z = (data.get("zappi") or [None])[0]
    if not z:
        raise ValueError("v odgovoru ni polnilnice Zappi")
    return z


def live_from_zappi(z):
    gen, grd, div = z.get("gen", 0) / 1000, z.get("grd", 0) / 1000, z.get("div", 0) / 1000
    pst = str(z.get("pst", "A"))
    mode = {1: "Fast", 2: "Eco", 3: "Eco+", 4: "ustavljeno"}.get(z.get("zmo"), "")
    if pst == "A":
        state = "Ni priključen"
    elif div > 0.05:
        state = "Polni se" + (f" ({mode})" if mode else "")
    else:
        state = "Priključen, čaka" + (f" ({mode})" if mode else "")
    return {"pv": round(max(0.0, gen), 2), "house": round(max(0.0, gen + grd - div), 2),
            "car": round(max(0.0, div), 2), "carState": state}


def my_day(cfg, host, sno, d):
    with my_open(cfg, f"{host}/cgi-jdayhour-Z{sno}-{d.year}-{d.month}-{d.day}") as r:
        data = json.load(r)
    rows = data.get("U" + str(sno))
    if not isinstance(rows, list):
        rows = next((v for v in data.values() if isinstance(v, list)), [])
    kwh = lambda *keys: sum(row.get(k, 0) for row in rows for k in keys) / 3.6e6
    return {"pv": kwh("gep"), "imp": kwh("imp"), "exp": kwh("exp"),
            "div": kwh("h1d", "h2d", "h3d"), "boost": kwh("h1b", "h2b", "h3b")}


def my_month(cfg, host, sno, cache):
    zd = cache.setdefault("zday", {})
    today = date.today()
    d = today.replace(day=1)
    while d <= today:
        k = d.isoformat()
        if d == today or k not in zd:
            zd[k] = my_day(cfg, host, sno, d)
            time.sleep(0.2)
        d += timedelta(days=1)
    save_cache(cache)
    month = [(k, v) for k, v in sorted(zd.items()) if k[:7] == today.isoformat()[:7]]
    t = zd[today.isoformat()]
    car_today = t["div"] + t["boost"]
    today_out = {"pv": round(t["pv"], 1), "exported": round(t["exp"], 1), "imported": round(t["imp"], 1),
                 "house": round(max(0.0, t["pv"] + t["imp"] - t["exp"] - car_today), 1)}
    kwh = sum(v["div"] + v["boost"] for _, v in month)
    div = sum(v["div"] for _, v in month)
    days = [{"d": k, "kwh": round(v["div"] + v["boost"], 1),
             "solar": round(v["div"] / (v["div"] + v["boost"]), 2)}
            for k, v in reversed(month) if v["div"] + v["boost"] > 0.2][:6]
    try:
        km = float(cfg["KM_TA_MESEC"].replace(",", "."))
    except (KeyError, ValueError):
        km = None
    car = {"kwh": round(kwh, 1), "km": km, "solarShare": round(div / kwh, 2) if kwh > 0 else None, "sessions": days}
    return today_out, car


# ---------- zanka v ozadju ----------
def worker(cfg):
    cache = load_cache()
    has_me = "MOJELEKTRO_ZETON" in cfg and "MOJELEKTRO_MERILNO_MESTO" in cfg
    has_my = "MYENERGI_HUB_SERIJSKA" in cfg and "MYENERGI_API_KLJUC" in cfg
    err = STATE["errors"]
    if not has_me:
        err["Moj Elektro"] = "ni nastavljeno"
    if not has_my:
        err["myenergi"] = "ni nastavljeno"
    STATE["balance"] = balance_from_cache(cache)
    host = sno = None
    tick = 0
    while True:
        if has_my:
            try:
                if host is None:
                    host = my_host(cfg)
                z = my_status(cfg, host)
                sno = z.get("sno")
                STATE["live"] = live_from_zappi(z)
                err.pop("myenergi", None)
            except Exception as e:  # noqa: BLE001
                STATE["live"] = None
                err["myenergi"] = short(e)
            if sno and tick % 30 == 0:
                try:
                    STATE["today"], STATE["car"] = my_month(cfg, host, sno, cache)
                except Exception as e:  # noqa: BLE001
                    err["myenergi (dnevni podatki)"] = short(e)
                else:
                    err.pop("myenergi (dnevni podatki)", None)
        if has_me and tick % 1080 == 0:
            try:
                print("Moj Elektro: berem dnevna stanja (prvič traja do ene minute) ...")
                me_update(cfg, cache)
                STATE["balance"] = balance_from_cache(cache)
                if STATE["balance"]:
                    err.pop("Moj Elektro", None)
                    print("Moj Elektro: v redu, podatki do", STATE["balance"]["asOf"])
                else:
                    err["Moj Elektro"] = "odgovor brez podatkov (zaženi: python server.py --test)"
            except Exception as e:  # noqa: BLE001
                err["Moj Elektro"] = short(e)
                print("Moj Elektro: napaka:", short(e))
        tick += 1
        time.sleep(10)


# ---------- spletni strežnik ----------
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body, ctype = (DIR / "index.html").read_bytes(), "text/html; charset=utf-8"
        elif path == "/api/stanje":
            body, ctype = json.dumps(STATE).encode("utf-8"), "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run_test(cfg):
    today = date.today()
    print("== Moj Elektro ==")
    try:
        data = me_fetch(cfg, today - timedelta(days=4), today)
        print(json.dumps(data, ensure_ascii=False)[:1500])
    except KeyError as e:
        print("manjka nastavitev", e)
    except Exception as e:  # noqa: BLE001
        print("napaka:", short(e))
    print("\n== myenergi ==")
    try:
        host = my_host(cfg)
        print("strežnik:", host)
        print(json.dumps(my_status(cfg, host), ensure_ascii=False)[:1500])
    except KeyError as e:
        print("manjka nastavitev", e)
    except Exception as e:  # noqa: BLE001
        print("napaka:", short(e))


def main():
    cfg = load_env()
    if "--test" in sys.argv:
        run_test(cfg)
        return
    if not cfg:
        print("Ni datoteke nastavitve.env (ali je prazna): stran bo kazala demo podatke.")
    threading.Thread(target=worker, args=(cfg,), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print("Domača energija teče na", url, "(ustaviš s Ctrl+C)")
    if "--brez-brskalnika" not in sys.argv:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nUstavljeno.")


if __name__ == "__main__":
    main()
