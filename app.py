"""MNQ Trade Charts - local web app. Run: py app.py  (opens http://127.0.0.1:8765)
Needs only: pip install requests"""
import base64, hashlib, hmac, os, json, re, time, threading, webbrowser, requests
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
CLOUD = bool(APP_PASSWORD)
DB_URL = os.environ.get("DATABASE_URL", "")
HOST = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
SECRET = hashlib.sha256(("mnq|" + APP_PASSWORD + "|" + os.environ.get("SESSION_SECRET", "")).encode()).hexdigest()
FAILS = {}
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "kv.json")
LOCK = threading.Lock()
LOGIN = '''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Log in</title>
<body style="margin:0;background:#0b0d11;color:#dde1ea;font:16px system-ui;display:flex;min-height:100vh;align-items:center;justify-content:center">
<form method="post" action="/login" style="background:#141821;border:1px solid #232938;border-radius:10px;padding:28px;display:flex;flex-direction:column;gap:12px;width:280px">
<b style="font-size:20px">MNQ Trade Charts</b><label for="pw" style="font-size:13px;color:#9aa3b8">Password</label>
<input id="pw" name="pw" type="password" autofocus style="padding:10px;border-radius:6px;border:1px solid #2a3142;background:#0f1218;color:#dde1ea;font-size:16px">
<button style="padding:10px;border:0;border-radius:6px;background:#2456c8;color:#fff;font-size:16px;cursor:pointer">Log in</button>
<div style="color:#ef5350;font-size:13px">__ERR__</div></form>'''


def session_token():
    return hmac.new(SECRET.encode(), b"ok", hashlib.sha256).hexdigest()


def pg(sql, args=()):
    import psycopg2
    c = psycopg2.connect(DB_URL, connect_timeout=20)
    try:
        with c, c.cursor() as cur:
            cur.execute("create table if not exists kv(k text primary key, v text not null)")
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else None
    finally:
        c.close()


def _file_kv():
    try:
        return json.load(open(DATA, encoding="utf-8"))
    except Exception:
        return {}


def kv_get(k):
    if DB_URL:
        r = pg("select v from kv where k=%s", (k,))
        return json.loads(r[0][0]) if r else None
    return _file_kv().get(k)


def kv_set(k, v):
    if DB_URL:
        pg("insert into kv(k,v) values(%s,%s) on conflict(k) do update set v=excluded.v", (k, json.dumps(v)))
        return
    with LOCK:
        d = _file_kv()
        d[k] = v
        os.makedirs(os.path.dirname(DATA), exist_ok=True)
        json.dump(d, open(DATA, "w", encoding="utf-8"))


def kv_del(k):
    if DB_URL:
        pg("delete from kv where k=%s", (k,))
        return
    with LOCK:
        d = _file_kv()
        d.pop(k, None)
        json.dump(d, open(DATA, "w", encoding="utf-8"))


def kv_keys(prefix):
    if DB_URL:
        return [r[0] for r in pg("select k from kv where k like %s order by k", (prefix + "%",))]
    return sorted(k for k in _file_kv() if k.startswith(prefix))


BASE = os.environ.get("TOPSTEPX_BASE", "https://api.topstepx.com")
S = requests.Session()
AUTH, CONTRACTS = {}, {}


def login(u, k):
    u, k = (u or "").strip().strip("\"'"), (k or "").strip().strip("\"'")
    c = AUTH.get(u)
    if c and c[2] == k and time.time() - c[1] < 1200:
        return c[0]
    d = S.post(BASE + "/api/Auth/loginKey", json={"userName": u, "apiKey": k}, timeout=20).json()
    if not d.get("success"):
        raise Exception(f"TopstepX did not accept the login (errorCode {d.get('errorCode')}). Check TOPSTEPX_USERNAME and TOPSTEPX_API_KEY "
                        "(in Render: Environment tab). If you created a new API key, the old one no longer works and the new one must be saved there.")
    AUTH[u] = (d["token"], time.time(), k)
    return d["token"]


def ts_status(b):
    info = {"username_set": bool(os.environ.get("TOPSTEPX_USERNAME")), "key_set": bool(os.environ.get("TOPSTEPX_API_KEY"))}
    try:
        login(os.environ.get("TOPSTEPX_USERNAME") or b.get("username", ""), os.environ.get("TOPSTEPX_API_KEY") or b.get("apiKey", ""))
        info["ok"] = True
    except Exception as e:
        info["ok"], info["error"] = False, str(e)
    return info


def api(path, tok, body):
    r = S.post(BASE + path, json=body, timeout=60,
               headers={"Authorization": "Bearer " + tok, "accept": "text/plain"})
    r.raise_for_status()
    return r.json()


INSTR = {
    "MNQ": {"name": "Micro E-mini Nasdaq-100", "pv": 2.0, "tick": 0.25, "months": "HMUZ", "roll": "same"},
    "MES": {"name": "Micro E-mini S&P 500", "pv": 5.0, "tick": 0.25, "months": "HMUZ", "roll": "same"},
    "MGC": {"name": "Micro Gold", "pv": 10.0, "tick": 0.1, "months": "GJMQVZ", "roll": "next"},
}
MCODE = {"F": 1, "G": 2, "H": 3, "J": 4, "K": 5, "M": 6, "N": 7, "Q": 8, "U": 9, "V": 10, "X": 11, "Z": 12}


def inst_root(symbol, default="MNQ"):
    """MNQ / MES / MGC from a contract name such as MESZ6; otherwise the default."""
    m = re.match(r"^([A-Z]{2,3})([FGHJKMNQUVXZ])(\d{1,2})$", (symbol or "").upper().strip())
    if m and m.group(1) in INSTR:
        return m.group(1)
    return default if default in INSTR else "MNQ"


def front_month(root, when):
    """(letter, year) of the contract that is normally the busy one on that date."""
    ins = INSTR[root]
    ms = sorted(MCODE[c] for c in ins["months"])
    inv = {v: k for k, v in MCODE.items()}
    for k in range(0, 40):
        mm = (when.month - 1 + k) % 12 + 1
        yy = when.year + (when.month - 1 + k) // 12
        if mm not in ms:
            continue
        if ins["roll"] == "next":
            if (yy, mm) <= (when.year, when.month):
                continue
        elif yy == when.year and mm == when.month and when.day > 14:
            continue
        return inv[mm], yy
    return "Z", when.year


def candidates(tok, symbol, when, root=None):
    """Contract ids to try, best guess first. Expired contracts are not in the
    search list, so also build their ids directly (CON.F.US.MNQ.U26)."""
    root = inst_root(symbol, root or "MNQ")
    if not CONTRACTS.get(root):
        d = api("/api/Contract/search", tok, {"live": False, "searchText": root})
        lst = [c for c in d.get("contracts", []) if c.get("symbolId") == "F.US." + root]
        lst.sort(key=lambda c: not c.get("activeContract"))
        CONTRACTS[root] = lst
    out = []

    def add(cid, name):
        if cid and cid not in [x[0] for x in out]:
            out.append((cid, name))
    m = re.search(r"([FGHJKMNQUVXZ])(\d{1,2})$", (symbol or "").upper())
    if m and inst_root(symbol, "") == root:
        yy = m.group(2) if len(m.group(2)) == 2 else str(when.year)[2:3] + m.group(2)
        add(f"CON.F.US.{root}.{m.group(1)}{yy}", root + m.group(1) + m.group(2))
    code, y = front_month(root, when)
    add(f"CON.F.US.{root}.{code}{str(y)[2:]}", f"{root}{code}{str(y)[-1]}")
    for c in CONTRACTS[root]:
        add(c.get("id"), c.get("name"))
    return out


LIVE = {}


def live_bars(tok, minutes, root="MNQ"):
    """The last few minutes of 1-minute candles INCLUDING the candle that is still forming. The contract is remembered
    for 10 minutes, so a normal poll is a single call to TopstepX."""
    root = root if root in INSTR else "MNQ"
    L = LIVE.setdefault(root, {"cid": None, "name": None, "t": 0})
    now = datetime.now(timezone.utc)
    st, en = now - timedelta(minutes=minutes), now + timedelta(minutes=1)

    def get(cid):
        return api("/api/History/retrieveBars", tok, {
            "contractId": cid, "live": False, "startTime": st.isoformat(), "endTime": en.isoformat(),
            "unit": 2, "unitNumber": 1, "limit": 2000, "includePartialBar": True})
    if L["cid"] and time.time() - L["t"] < 600:
        d = get(L["cid"])
        if d.get("bars"):
            return L["name"], d
    best = None
    for cid, cname in candidates(tok, "", now, root)[:3]:
        dd = get(cid)
        bb = dd.get("bars") or []
        if bb:
            last = max(x["t"] for x in bb)
            if not best or last > best[0]:
                best = (last, dd, cid, cname or cid)
    if not best:
        return L["name"] or root, {"bars": []}
    L.update(cid=best[2], name=best[3], t=time.time())
    return best[3], best[1]


ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trades snapshot")


def clean(n):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(n)).strip(" .")[:80] or "trades"


def save_png(b):
    folder = os.path.join(ROOT, clean(b["folder"]))
    os.makedirs(folder, exist_ok=True)
    fn = clean(b["name"])
    if not fn.lower().endswith((".png", ".csv")):
        fn += ".png"
    path = os.path.join(folder, fn)
    existed = os.path.exists(path)
    with open(path, "wb") as f:  # same name = old picture is replaced
        f.write(base64.b64decode(b["data"].split(",", 1)[1]))
    return {"path": path, "dir": folder, "replaced": existed}


def notes_file(b):
    return os.path.join(ROOT, clean(b["folder"]), "notes.json")


def notes_get(b):
    if DB_URL:
        return kv_get("notes:" + clean(b["folder"])) or {}
    p = notes_file(b)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}


def notes_set(b):
    if DB_URL:
        d, n = notes_get(b), b["note"]
        if n.get("text") or n.get("tags"):
            d[b["key"]] = n
        else:
            d.pop(b["key"], None)
        kv_set("notes:" + clean(b["folder"]), d)
        return {"ok": True}
    p = notes_file(b)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    d, n = notes_get(b), b["note"]
    if n.get("text") or n.get("tags"):
        d[b["key"]] = n
    else:
        d.pop(b["key"], None)
    json.dump(d, open(p, "w", encoding="utf-8"), indent=1)
    return {"ok": True}


def kv_items(prefix):
    if DB_URL:
        return {k: json.loads(v) for k, v in pg("select k,v from kv where k like %s", (prefix + "%",))}
    return {k: v for k, v in _file_kv().items() if k.startswith(prefix)}


AI_SYSTEM = (
    "You are a trading-performance coach reviewing ONE day of MNQ futures trades for the trader who made them. "
    "Use only the data provided. All statistics and discipline checks were computed for you: quote them exactly and do not recompute them differently. "
    "Be specific, honest and constructive, not flattering. Refer to individual trades by number and time (New York time) when useful. "
    "Use these plain-text headings: What went well / What hurt most / Behaviour patterns / Rules for tomorrow (at most 3, about process and risk, never market calls). "
    "Do not give trade signals, price predictions or financial advice. Mention if the sample is too small to conclude anything. Maximum 350 words. No markdown tables."
)


def ai_review(b):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"error": "AI review is not set up yet. In Render, open your service, go to Environment, add ANTHROPIC_API_KEY with your key, and let it redeploy."}
    models = [m for m in dict.fromkeys([os.environ.get("ANTHROPIC_MODEL"), "claude-sonnet-5-5", "claude-sonnet-4-6", "claude-haiku-5-5"]) if m]
    tried = []
    for model in models:
        try:
            r = S.post("https://api.anthropic.com/v1/messages", timeout=90,
                       headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                       json={"model": model, "max_tokens": 1500, "system": AI_SYSTEM,
                             "messages": [{"role": "user", "content": "Here is the day's data as JSON:\n" + json.dumps(b["data"])}]})
        except requests.RequestException as e:
            return {"error": "Could not reach the Anthropic service: " + str(e)[:200]}
        try:
            d = r.json()
        except Exception:
            return {"error": f"Unexpected reply from the Anthropic service (status {r.status_code})."}
        if r.status_code == 200:
            return {"text": "".join(c.get("text", "") for c in d.get("content", []) if c.get("type") == "text").strip(), "model": model}
        err = d.get("error") or {}
        if r.status_code == 404 or err.get("type") == "not_found_error":
            tried.append(model)
            continue
        return {"error": f"AI request failed ({r.status_code}): " + str(err.get("message", d))[:300]}
    return {"error": "None of these models were available to your account: " + ", ".join(tried) + ". Add ANTHROPIC_MODEL in Render with a model name from your Anthropic Console."}


def plan_api(path, b):
    if path == "/api/plan_ind_get":
        return {"list": kv_get("indicators:main") or []}
    if path == "/api/plan_ind_set":
        lst = [x for x in (b.get("list") or []) if isinstance(x, dict)][:40]
        for x in lst:
            x["code"] = str(x.get("code", ""))[:60000]
        kv_set("indicators:main", lst)
        return {"ok": True}
    pre = "plan:"
    if path == "/api/plan_list":
        return {"plans": {k[len(pre):]: v for k, v in kv_items(pre).items() if k.startswith(pre)}}
    d = clean(b.get("date", ""))
    if path == "/api/plan_save":
        p = b.get("plan") or {}
        for sec in ("pre", "eod"):
            for k, v in list((p.get(sec) or {}).items()):
                if isinstance(v, str):
                    p[sec][k] = v[:20000]
        kv_set(pre + d, p)
        return {"ok": True}
    if path == "/api/plan_del":
        kv_del(pre + d)
        return {"ok": True}
    if path == "/api/plan_snap_get":
        return {"snaps": kv_get("psnap:" + d) or {}}
    if path == "/api/plan_snap_put":
        img = str(b.get("img", ""))
        if not img.startswith("data:image/") or len(img) > 900000:
            return {"error": "picture too large or not a picture"}
        cur = kv_get("psnap:" + d) or {}
        cur[clean(b.get("key", ""))] = {"img": img, "ts": int(b.get("ts") or time.time()), "cut": int(b.get("cut") or 0)}
        kv_set("psnap:" + d, cur)
        return {"ok": True}
    if path == "/api/plan_snap_del":
        cur = kv_get("psnap:" + d) or {}
        for k in [k for k in cur if k.startswith(str(b.get("prefix", "")))]:
            cur.pop(k)
        kv_set("psnap:" + d, cur)
        return {"ok": True}
    return {"error": "unknown"}


def rev_api(path, b):
    pre = "review:" + clean(b.get("csv", "")) + ":"
    if path == "/api/review_all":
        return {"reviews": {k[len(pre):]: v for k, v in kv_items(pre).items() if k.startswith(pre)}}
    if path == "/api/review_save":
        kv_set(pre + clean(b["day"]), b["review"])
        return {"ok": True}
    if path == "/api/review_del":
        kv_del(pre + clean(b["day"]))
        return {"ok": True}
    if path == "/api/ai_review":
        return ai_review(b)
    if path == "/api/ai_status":
        return {"key": bool(os.environ.get("ANTHROPIC_API_KEY"))}
    return {"error": "unknown"}


def log_rename(b):
    old, new = clean(b["name"]), clean(b.get("new", ""))
    if not new or new == old:
        return {"error": "Please type a different name."}
    if kv_get("log:" + new) is not None:
        return {"error": f'A saved log called "{new}" already exists.'}
    v = kv_get("log:" + old)
    if v is None:
        return {"error": "That saved log was not found."}
    kv_set("log:" + new, v)
    kv_del("log:" + old)
    if DB_URL:
        n = kv_get("notes:" + old)
        if n is not None:
            kv_set("notes:" + new, n)
            kv_del("notes:" + old)
    else:
        od, nd = os.path.join(ROOT, old), os.path.join(ROOT, new)
        if os.path.isdir(od) and not os.path.exists(nd):
            os.rename(od, nd)
    pre = "review:" + old + ":"
    for k, val in kv_items(pre).items():
        if k.startswith(pre):
            kv_set("review:" + new + ":" + k[len(pre):], val)
            kv_del(k)
    return {"ok": True, "name": new}


def log_api(path, b):
    if path == "/api/log_rename":
        return log_rename(b)
    if path == "/api/log_save":
        kv_set("log:" + clean(b["name"]), b["csv"])
        return {"ok": True}
    if path == "/api/log_list":
        return {"names": [k[4:] for k in kv_keys("log:")]}
    if path == "/api/log_del":
        kv_del("log:" + clean(b["name"]))
        if b.get("notes"):
            if DB_URL:
                kv_del("notes:" + clean(b["name"]))
            elif os.path.exists(notes_file({"folder": b["name"]})):
                os.remove(notes_file({"folder": b["name"]}))
        return {"ok": True}
    if path == "/api/log_get":
        return {"csv": kv_get("log:" + clean(b["name"]))}
    return {"error": "unknown"}


# ---------- TopstepX trade auto-update (saved logs of your TopstepX accounts) ----------
TS_HDR = "Id,ContractName,EnteredAt,ExitedAt,EntryPrice,ExitPrice,Fees,PnL,Size,Type,TradeDay,TradeDuration,Commissions"
TS_LOCK = threading.Lock()
IST = timezone(timedelta(hours=5, minutes=30))


def pts(x):
    x = str(x).replace("Z", "+00:00")
    x = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], x)
    d = datetime.fromisoformat(x)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def ts_creds():
    u, k = os.environ.get("TOPSTEPX_USERNAME"), os.environ.get("TOPSTEPX_API_KEY")
    if not (u and k):
        raise Exception("TOPSTEPX_USERNAME and TOPSTEPX_API_KEY are not saved on the server (Render: Environment tab).")
    return u, k


def ts_accounts():
    tok = login(*ts_creds())
    d = api("/api/Account/search", tok, {"onlyActiveAccounts": True})
    if d.get("success") is False:
        raise Exception("TopstepX did not return the accounts (errorCode %s)." % d.get("errorCode"))
    return [{"id": a.get("id"), "name": a.get("name") or str(a.get("id")), "balance": a.get("balance"), "simulated": a.get("simulated")}
            for a in d.get("accounts", [])]


def ts_fills(tok, acct, a, b):
    out, seen, t = [], set(), a
    fm = lambda x: x.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    while t < b:
        e = min(t + timedelta(days=7), b)
        d = api("/api/Trade/search", tok, {"accountId": acct, "startTimestamp": fm(t), "endTimestamp": fm(e)})
        if d.get("success") is False:
            raise Exception("TopstepX did not return the trades (errorCode %s)." % d.get("errorCode"))
        for x in d.get("trades", []):
            if not x.get("voided") and x.get("id") not in seen:
                seen.add(x.get("id"))
                out.append(x)
        t = e
    out.sort(key=lambda x: (pts(x["creationTimestamp"]), x["id"]))
    return out


def ts_pairs(fills):
    """TopstepX sends every fill on its own. Match each closing fill with the opening fills (first in, first out) so
    that every row is one entry and one exit, like the export file."""
    lots, rows = {}, []
    for f in fills:
        cid, side, size0 = f["contractId"], f["side"], int(f["size"])
        left, px, fee, pnl, t = size0, float(f["price"]), float(f.get("fees") or 0), f.get("profitAndLoss"), pts(f["creationTimestamp"])
        q = lots.setdefault(cid, [])
        while left > 0 and q and q[0]["side"] != side:
            L = q[0]
            m = min(left, L["left"])
            long_ = L["side"] == 0
            root = inst_root(re.sub(r"^CON\.F\.US\.", "", cid).split(".")[0], "MNQ")
            g = float(pnl) * m / size0 if pnl is not None else (px - L["px"]) * (1 if long_ else -1) * m * INSTR[root]["pv"]
            rows.append({"id": "api-%s-%s" % (f["id"], L["id"]), "cid": cid, "et": L["t"], "xt": t, "ep": L["px"], "xp": px, "size": m,
                         "long": long_, "fees": L["fee"] * m / L["size"] + fee * m / size0, "pnl": g})
            L["left"] -= m
            left -= m
            if L["left"] <= 0:
                q.pop(0)
        if left > 0:
            q.append({"side": side, "px": px, "left": left, "size": left, "t": t, "fee": fee * left / size0, "id": f["id"]})
    rows.sort(key=lambda r: (r["xt"], r["et"]))
    return rows


def ts_cname(cid):
    m = re.match(r"^CON\.F\.US\.([A-Z0-9]+)\.([FGHJKMNQUVXZ])(\d{2})$", cid or "")
    return (m.group(1) + m.group(2) + m.group(3)[-1]) if m else (cid or "").split(".")[-1]


def ts_line(r):
    from zoneinfo import ZoneInfo
    f = lambda d: d.astimezone(IST).strftime("%m/%d/%Y %H:%M:%S +05:30")
    day = (r["et"].astimezone(ZoneInfo("America/New_York")) + timedelta(hours=6)).strftime("%m/%d/%Y 00:00:00 -06:00")
    dur = int((r["xt"] - r["et"]).total_seconds())
    return ",".join([r["id"], ts_cname(r["cid"]), f(r["et"]), f(r["xt"]), "%.9f" % r["ep"], "%.9f" % r["xp"], "%.4f" % r["fees"],
                     "%.9f" % r["pnl"], str(r["size"]), "Long" if r["long"] else "Short", day,
                     "%02d:%02d:%02d.0000000" % (dur // 3600, dur % 3600 // 60, dur % 60), "0.0000"])


def ts_last_exit(text):
    import csv, io
    rd = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rd:
        return None, None
    h = [x.strip().lower() for x in rd[0]]
    if "exitedat" not in h:
        return None, h
    i, best = h.index("exitedat"), None
    for w in rd[1:]:
        m = re.match(r"(\d\d)/(\d\d)/(\d{4}) (\d\d):(\d\d):(\d\d) ([+-]\d\d):(\d\d)", w[i].strip()) if len(w) > i else None
        if m:
            sg = -1 if m.group(7)[0] == "-" else 1
            tz = timezone(sg * timedelta(hours=abs(int(m.group(7))), minutes=int(m.group(8))))
            t = datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)), int(m.group(4)), int(m.group(5)), int(m.group(6)), tzinfo=tz)
            if best is None or t > best:
                best = t
    return best, h


TS_CACHE = {}


def ts_entries(text):
    """(entry time, entry price) of every trade row in a TopstepX export log."""
    import csv, io
    rd = list(csv.reader(io.StringIO((text or "").lstrip("\ufeff"))))
    if not rd:
        return []
    h = [x.strip().lower() for x in rd[0]]
    if "enteredat" not in h or "entryprice" not in h:
        return []
    ie, ip, out = h.index("enteredat"), h.index("entryprice"), []
    for w in rd[1:]:
        m = re.match(r"(\d\d)/(\d\d)/(\d{4}) (\d\d):(\d\d):(\d\d) ([+-]\d\d):(\d\d)", w[ie].strip()) if len(w) > max(ie, ip) else None
        if m:
            sg = -1 if m.group(7)[0] == "-" else 1
            tz = timezone(sg * timedelta(hours=abs(int(m.group(7))), minutes=int(m.group(8))))
            t = datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)), int(m.group(4)), int(m.group(5)), int(m.group(6)), tzinfo=tz)
            try:
                out.append((t.timestamp(), round(float(w[ip]), 4)))
            except ValueError:
                pass
    return out


def ts_recent(tok, acct):
    c = TS_CACHE.get(acct)
    if c and time.time() - c[0] < 600:
        return c[1]
    now = datetime.now(timezone.utc)
    p = ts_pairs(ts_fills(tok, acct, now - timedelta(days=45), now + timedelta(minutes=1)))
    TS_CACHE[acct] = (time.time(), p)
    return p


def ts_score(pairs, ent):
    """How many of the account's recent entries (inside the time span the log covers) are also in the log."""
    if not ent:
        return 0, 0
    lo, hi = min(e[0] for e in ent), max(e[0] for e in ent)
    by = {}
    for t, px in ent:
        by.setdefault(px, []).append(t)
    chk = [p for p in pairs if lo - 3 <= p["et"].timestamp() <= hi + 3]
    ok = sum(1 for p in chk if any(abs(t - p["et"].timestamp()) <= 3 for t in by.get(round(p["ep"], 4), [])))
    return ok, len(chk)


def ts_suggest(tok, accts, logs):
    out = {}
    ents = {n: ts_entries(kv_get("log:" + n) or "") for n in logs}
    for a in accts:
        try:
            pr = ts_recent(tok, a["id"])
        except Exception:
            continue
        best = None
        for n, e in ents.items():
            ok, chk = ts_score(pr, e)
            if ok >= 3 and ok >= 0.5 * chk and (best is None or ok > best["matched"]):
                best = {"log": n, "matched": ok, "checked": chk}
        if best:
            out[str(a["id"])] = best
    return out


def ts_sync_one(tok, acct, log):
    key = "log:" + log
    old = kv_get(key) or ""
    last, h = ts_last_exit(old) if old.strip() else (None, None)
    if old.strip() and (not h or "exitedat" not in h):
        raise Exception('The saved log "%s" is not a TopstepX export file, so it cannot be updated automatically.' % log)
    now = datetime.now(timezone.utc)
    a = max((last - timedelta(hours=36)) if last else now - timedelta(days=30), now - timedelta(days=120))
    rows = ts_pairs(ts_fills(tok, acct, a, now + timedelta(minutes=1)))
    new = [r for r in rows if last is None or int(r["xt"].timestamp()) > int(last.timestamp())]
    if not new:
        return 0
    body = old if old.strip() else "\ufeff" + TS_HDR + "\n"
    if not body.endswith("\n"):
        body += "\n"
    kv_set(key, body + "\n".join(ts_line(r) for r in new) + "\n")
    return len(new)


def ts_sync_all():
    if not TS_LOCK.acquire(blocking=False):
        return {"busy": True}
    try:
        links, res, errs = kv_get("tslinks") or {}, {}, {}
        if links:
            tok = login(*ts_creds())
            for acct, l in links.items():
                try:
                    res[l["log"]] = ts_sync_one(tok, int(acct), l["log"])
                except Exception as e:
                    errs[l["log"]] = str(e)[:300]
        st = {"at": int(time.time()), "res": res, "errs": errs}
        kv_set("tsstat", st)
        return {"ok": True, **st}
    except Exception as e:
        st = {"at": int(time.time()), "res": {}, "errs": {"all": str(e)[:300]}}
        kv_set("tsstat", st)
        return {"ok": False, **st}
    finally:
        TS_LOCK.release()


def ts_auto():
    time.sleep(90)
    while True:
        try:
            if kv_get("tslinks") and os.environ.get("TOPSTEPX_USERNAME") and os.environ.get("TOPSTEPX_API_KEY"):
                ts_sync_all()
        except Exception:
            pass
        time.sleep(900)


def tsa_api(path, b):
    if path == "/api/tsa_accounts":
        out = {"links": kv_get("tslinks") or {}, "logs": sorted(k[4:] for k in kv_keys("log:")), "stat": kv_get("tsstat")}
        try:
            out["accounts"] = ts_accounts()
            try:
                tok = login(*ts_creds())
                un = [a for a in out["accounts"] if str(a["id"]) not in out["links"]]
                out["sugg"] = ts_suggest(tok, un, [n for n in out["logs"] if n not in {v["log"] for v in out["links"].values()}]) if un else {}
            except Exception:
                out["sugg"] = {}
        except Exception as e:
            out["error"] = str(e)[:300]
        return out
    if path == "/api/tsa_link":
        links = kv_get("tslinks") or {}
        lg = b.get("log") or ""
        if lg == "__new__":
            lg = clean(b.get("name") or "TopstepX " + str(b.get("acct")))
        if lg:
            lg = clean(lg)
            for k, v in links.items():
                if v["log"] == lg and k != str(b["acct"]):
                    return {"ok": False, "msg": 'The log "%s" is already kept up to date by another TopstepX account (%s). Two accounts cannot share one log.' % (lg, v.get("name") or k), "links": links}
            old = kv_get("log:" + lg) or ""
            ver = "new"
            if old.strip() and b.get("log") != "__new__":
                try:
                    ok, chk = ts_score(ts_recent(login(*ts_creds()), int(b["acct"])), ts_entries(old))
                except Exception as e:
                    return {"ok": False, "msg": str(e)[:300], "links": links}
                if chk == 0:
                    ver = "unknown"
                elif ok >= 0.5 * chk:
                    ver = "match"
                elif not b.get("force"):
                    return {"ok": False, "mismatch": True, "matched": ok, "checked": chk, "log": lg, "links": links}
                else:
                    ver = "forced"
            links[str(b["acct"])] = {"log": lg, "name": b.get("name") or "", "ver": ver}
        else:
            links.pop(str(b["acct"]), None)
        kv_set("tslinks", links)
        return {"ok": True, "links": links}
    if path == "/api/tsa_sync":
        return ts_sync_all()
    return {"error": "unknown"}


def open_dir(b):
    d = os.path.join(ROOT, clean(b.get("folder", "")))
    if not os.path.isdir(d):
        os.makedirs(ROOT, exist_ok=True)
        d = ROOT
    try:
        os.startfile(d)
    except AttributeError:
        webbrowser.open(d)
    return {"ok": True}


# ---------- candle library: 1-minute candles per instrument (MNQ, MES, MGC) kept in our own storage, used by Replay ----------
CANDLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "candles")
LIB = {"running": False, "msg": "", "err": "", "t0": 0, "saved": 0, "root": "MNQ", "tried": {}}
LIB_LOCK = threading.Lock()


def _root(r):
    return r if r in INSTR else "MNQ"


def lib_mk(root):  # MNQ keeps the original keys, so nothing already saved has to move
    return "cxmeta" if root == "MNQ" else "cxmeta:" + root


def lib_dk(d, root):
    return "cx:" + d if root == "MNQ" else "cx:" + root + ":" + d


def lib_dir(root):
    return CANDLES if root == "MNQ" else os.path.join(CANDLES, root)


def lib_day_get(d, root="MNQ"):
    if DB_URL:
        return kv_get(lib_dk(d, root)) or []
    try:
        return json.load(open(os.path.join(lib_dir(root), d + ".json"), encoding="utf-8"))
    except Exception:
        return []


def lib_day_put(d, rows, root="MNQ"):
    if DB_URL:
        kv_set(lib_dk(d, root), rows)
        return
    os.makedirs(lib_dir(root), exist_ok=True)
    json.dump(rows, open(os.path.join(lib_dir(root), d + ".json"), "w", encoding="utf-8"), separators=(",", ":"))


def lib_days(root="MNQ"):
    if DB_URL:
        if root == "MNQ":
            return sorted(k[3:] for k in kv_keys("cx:") if re.fullmatch(r"cx:\d{4}-\d\d-\d\d", k))
        p = "cx:" + root + ":"
        return sorted(k[len(p):] for k in kv_keys(p))
    p = lib_dir(root)
    return sorted(f[:-5] for f in os.listdir(p) if f.endswith(".json")) if os.path.isdir(p) else []


def lib_store(bars, root="MNQ"):
    """bars: TopstepX bar dicts. Merged into the per-day lists by candle time (no duplicates). Returns number of new candles."""
    by, new = {}, 0
    for x in bars:
        t = int(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).timestamp())
        by.setdefault(datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d"), {})[t] = [t, x["o"], x["h"], x["l"], x["c"], x.get("v") or 0]
    meta = kv_get(lib_mk(root)) or {}
    for d, rows in by.items():
        old = {r[0]: r for r in lib_day_get(d, root)}
        new += len([t for t in rows if t not in old])
        old.update(rows)
        lib_day_put(d, [old[t] for t in sorted(old)], root)
        lo, hi = min(rows), max(rows)
        meta["first"] = min(meta.get("first") or lo, lo)
        meta["last"] = max(meta.get("last") or hi, hi)
    kv_set(lib_mk(root), meta)
    return new


def lib_call(path, tok, body):
    for k in range(4):
        try:
            return api(path, tok, body)
        except Exception as e:
            if k == 3:
                raise
            time.sleep(4 * (k + 1))  # TopstepX limits how fast history can be asked for; wait and retry


def lib_fetch(tok, a, b, root="MNQ"):
    """1-minute bars between unix times a and b, from the contract that was the busy front month at that time."""
    mid = datetime.fromtimestamp((a + b) // 2, timezone.utc)
    ids = []
    for dd in (0, -12, 12):
        c = candidates(tok, "", mid + timedelta(days=dd), root)[0]
        if c[0] not in [x[0] for x in ids]:
            ids.append(c)
    spans = [(a, b)]
    if len(ids) > 1:  # near a contract roll: decide day by day, so the switch happens on the right day
        spans = [(x, min(x + 86400, b)) for x in range(a, b, 86400)]
    out = []
    for x, y in spans:
        best = None
        alt = []
        for dd in (-95, 95):  # if the expected contract has nothing, also try the neighbouring quarter's contract
            c = candidates(tok, "", mid + timedelta(days=dd), root)[0]
            if c[0] not in [z[0] for z in ids + alt]:
                alt.append(c)
        for k, (cid, nm) in enumerate(ids + alt):
            if k >= len(ids) and best:
                break
            LIB["tried"][nm] = LIB["tried"].get(nm, 0)
            d = lib_call("/api/History/retrieveBars", tok, {
                "contractId": cid, "live": False, "startTime": datetime.fromtimestamp(x, timezone.utc).isoformat(),
                "endTime": datetime.fromtimestamp(y, timezone.utc).isoformat(), "unit": 2, "unitNumber": 1,
                "limit": 20000, "includePartialBar": False})
            bb = d.get("bars") or []
            LIB["tried"][nm] = LIB["tried"].get(nm, 0) + len(bb)
            vol = sum((q.get("v") or 0) for q in bb)
            if bb and (not best or vol > best[0]):
                best = (vol, bb)
            time.sleep(0.5)
        if best:
            out += best[1]
    return out


def lib_sync(user, key, days, root="MNQ"):
    tok = login(user, key)
    mk = lib_mk(root)
    pre = "" if root == "MNQ" else root + ": "
    meta = kv_get(mk) or {}
    now = int(time.time())
    W = 7 * 86400
    if not meta.get("first") and not days:
        days = 90
    saved = 0
    empty = 0
    LIB["tried"] = {}
    # 1) catch up from where we stopped until now (oldest first)
    if meta.get("first"):
        a = (meta.get("scanned") or meta["last"]) - 3600
        while a < now:
            b = min(a + W, now)
            LIB["msg"] = pre + "Catching up: " + datetime.fromtimestamp(a, timezone.utc).strftime("%d %b %Y")
            saved += lib_store(lib_fetch(tok, a, b, root), root)
            LIB["saved"] = saved
            meta = kv_get(mk) or {}
            meta["scanned"] = b
            kv_set(mk, meta)
            a = b
    # 2) go back in time (newest first) until the wanted start, or until TopstepX has nothing older
    if days:
        floor = now - int(days) * 86400
        edge = (meta.get("first") or now)
        while edge > floor and empty < 3:
            a = max(edge - W, floor)
            LIB["msg"] = pre + "Downloading older candles: " + datetime.fromtimestamp(a, timezone.utc).strftime("%d %b %Y")
            n = lib_store(lib_fetch(tok, a, edge, root), root)
            saved += n
            LIB["saved"] = saved
            empty = 0 if n else empty + 1
            edge = a
            meta = kv_get(mk) or {}
            if not meta.get("scanned"):
                meta["scanned"] = now
                kv_set(mk, meta)
    LIB["msg"] = pre + f"Done. {saved} new candles saved."
    if days and empty >= 3:
        f = (kv_get(mk) or {}).get("first")
        LIB["msg"] += (" Stopped going back: TopstepX returned no 1-minute candles before "
                       + (datetime.fromtimestamp(f, timezone.utc).strftime("%d %b %Y") if f else "that") + " (contracts asked: "
                       + ", ".join(LIB["tried"]) + "). That is TopstepX's own limit, so older days cannot be downloaded from it. Days already saved stay saved.")


def lib_start(user, key, days, root="MNQ"):
    root = _root(root)
    with LIB_LOCK:
        if LIB["running"]:
            return False
        LIB.update(running=True, msg="Starting...", err="", t0=time.time(), saved=0, root=root)

    def run():
        try:
            lib_sync(user, key, days, root)
        except Exception as e:
            LIB["err"] = str(e)
        finally:
            LIB["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def lib_auto():
    """Keeps every library that has been started growing by itself every 10 minutes while the app is running (needs the
    TopstepX login saved on the server)."""
    time.sleep(30)
    while True:
        u, k = os.environ.get("TOPSTEPX_USERNAME"), os.environ.get("TOPSTEPX_API_KEY")
        for root in INSTR:
            try:
                if u and k and (kv_get(lib_mk(root)) or {}).get("first"):
                    while not lib_start(u, k, 0, root):
                        time.sleep(15)
                    time.sleep(5)
                    while LIB["running"]:
                        time.sleep(5)
            except Exception:
                pass
        time.sleep(600)


def lib_api(path, b):
    root = _root(b.get("inst"))
    if path == "/api/lib_status":
        meta = kv_get(lib_mk(root)) or {}
        return {"running": LIB["running"], "busy_root": LIB["root"] if LIB["running"] else None, "msg": LIB["msg"], "err": LIB["err"], "saved": LIB["saved"],
                "first": meta.get("first"), "last": meta.get("last"), "scanned": meta.get("scanned"), "list": lib_days(root), "inst": root}
    if path == "/api/lib_sync":
        u = os.environ.get("TOPSTEPX_USERNAME") or b.get("username", "")
        k = os.environ.get("TOPSTEPX_API_KEY") or b.get("apiKey", "")
        if not u or not k:
            raise Exception("Enter your TopstepX username and API key in Settings first.")
        login(u, k)  # fail now (with a clear message) if the login is wrong
        return {"started": lib_start(u, k, max(0, min(int(b.get("days") or 0), 800)), root)}
    if path == "/api/lib_get":
        a, e = int(b["start"]), int(b["end"])
        e = min(e, a + 12 * 86400)
        out, d = [], datetime.fromtimestamp(a, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        while d.timestamp() <= e:
            out += [r for r in lib_day_get(d.strftime("%Y-%m-%d"), root) if a <= r[0] <= e]
            d += timedelta(days=1)
        return {"b": out}
    if path == "/api/lib_inst":
        return {"inst": {r: {"pv": v["pv"], "tick": v["tick"], "name": v["name"]} for r, v in INSTR.items()}}
    raise Exception("unknown " + path)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        if not CLOUD:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "s" and hmac.compare_digest(v, session_token()):
                return True
        return False

    def login(self):
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        n, t0 = FAILS.get(ip, (0, time.time()))
        if time.time() - t0 > 900:
            n, t0 = 0, time.time()
        if n >= 8:
            return self.send(429, b"Too many attempts. Try again in 15 minutes.", "text/plain")
        pw = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()).get("pw", [""])[0]
        if hmac.compare_digest(pw.encode(), APP_PASSWORD.encode()):
            FAILS.pop(ip, None)
            sec = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            return self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie":
                             f"s={session_token()}; HttpOnly; SameSite=Lax; Path=/; Max-Age=2592000{sec}"})
        FAILS[ip] = (n + 1, t0)
        time.sleep(1.5)
        return self.send(401, LOGIN.replace("__ERR__", "Wrong password").encode(), "text/html; charset=utf-8")

    def do_GET(self):
        if self.path == "/logout":
            return self.send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": "s=; Path=/; Max-Age=0"})
        if not self.authed():
            return self.send(200, LOGIN.replace("__ERR__", "").encode(), "text/html; charset=utf-8")
        page = PAGE.replace("__CLOUD__", "true" if CLOUD else "false")
        self.send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path == "/login":
            return self.login()
        if not self.authed():
            return self.send(401, b'{"error":"Not logged in - reload the page"}', "application/json")
        try:
            b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/save":
                return self.send(200, json.dumps(save_png(b)).encode(), "application/json")
            if self.path == "/api/ts_status":
                return self.send(200, json.dumps(ts_status(b)).encode(), "application/json")
            if self.path.startswith("/api/review_") or self.path.startswith("/api/ai_"):
                return self.send(200, json.dumps(rev_api(self.path, b)).encode(), "application/json")
            if self.path.startswith("/api/lib_"):
                return self.send(200, json.dumps(lib_api(self.path, b)).encode(), "application/json")
            if self.path.startswith("/api/plan_"):
                return self.send(200, json.dumps(plan_api(self.path, b)).encode(), "application/json")
            if self.path.startswith("/api/tsa_"):
                return self.send(200, json.dumps(tsa_api(self.path, b)).encode(), "application/json")
            if self.path.startswith("/api/log_"):
                return self.send(200, json.dumps(log_api(self.path, b)).encode(), "application/json")
            if self.path == "/api/notes_get":
                return self.send(200, json.dumps(notes_get(b)).encode(), "application/json")
            if self.path == "/api/notes_set":
                return self.send(200, json.dumps(notes_set(b)).encode(), "application/json")
            if self.path == "/api/open":
                return self.send(200, json.dumps(open_dir(b)).encode(), "application/json")
            tok = login(os.environ.get("TOPSTEPX_USERNAME") or b.get("username", ""), os.environ.get("TOPSTEPX_API_KEY") or b.get("apiKey", ""))
            if self.path == "/api/live":
                nm, d = live_bars(tok, max(5, min(int(b.get("minutes") or 30), 240)), _root(b.get("instrument")))
                bars = [{"time": int(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).timestamp()),
                         "open": x["o"], "high": x["h"], "low": x["l"], "close": x["c"], "volume": x.get("v") or 0}
                        for x in (d.get("bars") or [])]
                bars.sort(key=lambda x: x["time"])
                return self.send(200, json.dumps({"contract": nm, "bars": bars, "now": int(time.time())}).encode(), "application/json")
            st = datetime.fromtimestamp(b["start"], timezone.utc)
            en = datetime.fromtimestamp(b["end"], timezone.utc)
            tried, d = [], {}
            sym = b.get("symbol")
            when = st if sym else min(en, datetime.now(timezone.utc))

            def fetch(cid):
                return api("/api/History/retrieveBars", tok, {
                    "contractId": cid, "live": False, "startTime": st.isoformat(),
                    "endTime": en.isoformat(), "unit": 2, "unitNumber": 1,
                    "limit": 20000, "includePartialBar": False})

            cands = candidates(tok, sym, when, _root(b.get("instrument")))
            c = None
            if sym:
                for cid, cname in cands:
                    tried.append(cname or cid)
                    d = fetch(cid)
                    if d.get("bars"):
                        c = {"name": cname or cid}
                        break
            else:
                # no contract given (e.g. the Plan tab): of the two likeliest contracts, use the one with the NEWEST candles,
                # so an expired contract that stops at its expiry date is never shown as "latest"
                best = None
                for cid, cname in cands[:2]:
                    tried.append(cname or cid)
                    dd = fetch(cid)
                    bb = dd.get("bars") or []
                    if bb:
                        last = max(x["t"] for x in bb)
                        if not best or last > best[0]:
                            best = (last, dd, cname or cid)
                if not best:
                    for cid, cname in cands[2:]:
                        tried.append(cname or cid)
                        dd = fetch(cid)
                        if dd.get("bars"):
                            best = ("", dd, cname or cid)
                            break
                if best:
                    d, c = best[1], {"name": best[2]}
            if not c:
                raise Exception("No data from any contract tried: " + ", ".join(tried))
            bars = [{"time": int(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).timestamp()),
                     "open": x["o"], "high": x["h"], "low": x["l"], "close": x["c"], "volume": x.get("v") or 0}
                    for x in (d.get("bars") or [])]
            bars.sort(key=lambda x: x["time"])
            out, code = {"contract": c.get("name"), "bars": bars}, 200
        except Exception as e:
            out, code = {"error": str(e)}, 400
        self.send(code, json.dumps(out).encode(), "application/json")


PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>MNQ Trade Charts v64</title>
<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>
body{margin:0;font:14px system-ui,sans-serif;background:#0b0d11;color:#dde1ea}
header{display:flex;flex-wrap:wrap;gap:10px;align-items:end;padding:12px 16px;background:#141821;border-bottom:1px solid #232938}
label{display:flex;flex-direction:column;font-size:11px;color:#8b93a7;gap:3px}
input,select,button{background:#0f1218;color:#dde1ea;border:1px solid #2a3142;border-radius:6px;padding:7px 9px;font:inherit}
button{cursor:pointer}button:hover{border-color:#4c8dff}button.on{background:#2456c8;border-color:#2456c8}
main{display:flex;height:calc(100vh - 78px)}
#left{width:300px;display:flex;flex-direction:column;border-right:1px solid #232938}#list{flex:1;overflow:auto}
.it{padding:9px 12px;border-bottom:1px solid #181d28;cursor:pointer;font-size:13px}
.it:hover{background:#151a25}.it.sel{background:#1b2740}
.w{color:#26a69a}.l{color:#ef5350}
#right{flex:1;padding:12px 16px;overflow:auto}
#bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
#list .dh{padding:8px 12px;background:#10151f;color:#aab2c5;font-size:12px;border-bottom:1px solid #232938;position:sticky;top:0}
#chart{overflow:hidden;width:100%}
.wc{display:inline-block;margin:2px 5px 2px 0;padding:3px 9px;border-radius:999px;font-size:12px;border:1px solid;white-space:nowrap}.wc b{font-weight:600;margin-left:4px}.wc.strong{background:rgba(38,166,154,.38);border-color:#26a69a}.wc.good{background:rgba(38,166,154,.14);border-color:#2f7d75}.wc.poor{background:rgba(239,83,80,.22);border-color:#ef5350}
.sb{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;border:1px solid;white-space:nowrap}.sb.ce{background:rgba(38,166,154,.38);border-color:#26a69a}.sb.pe{background:rgba(38,166,154,.18);border-color:#2f7d75}.sb.qe{border-color:#2f7d75;color:#9fd9d2}.sb.cl{background:rgba(239,83,80,.3);border-color:#ef5350}.sb.pl{background:rgba(239,83,80,.15);border-color:#a84341}.sb.ql{border-color:#a84341;color:#f0a3a1}.sb.ne{border-color:#2a3142;color:#8b93a7}
.pin{width:78px;background:#0f1218;color:#dde1ea;border:1px solid #2a3142;border-radius:6px;padding:6px 8px;font:inherit}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:7px}.chip.off{background:#0f1218}
header#top{display:flex;align-items:center;gap:18px;padding:0 20px;height:60px;background:linear-gradient(90deg,#141821,#181d2e);border-bottom:1px solid #232938;position:sticky;top:0;z-index:40}
.brand{display:flex;align-items:center;gap:10px;font-size:16px}#nav{display:flex;gap:6px}
#nav button{white-space:nowrap;background:transparent;border:0;color:#9aa3b8;padding:9px 16px;border-radius:999px;font-weight:600;transition:all .15s}#nav button:hover{color:#fff;background:#1c2233}
#nav button.act{color:#fff;background:linear-gradient(135deg,#6d5efc,#4c8dff);box-shadow:0 4px 16px rgba(92,110,255,.35)}
.topr{margin-left:auto;display:flex;align-items:center;gap:10px}.topr #ver{margin-left:0}#lo{margin-left:0!important}
label.btn{flex-direction:row;align-items:center;background:#2456c8;color:#fff;font-size:13px;font-weight:600;padding:8px 14px;border-radius:8px;cursor:pointer}label.btn:hover{background:#2d63de}
#setp{display:none;position:fixed;top:64px;right:16px;z-index:45;width:330px;max-height:calc(100vh - 84px);overflow:auto;background:#141821;border:1px solid #2a3142;border-radius:12px;padding:14px;box-shadow:0 14px 44px rgba(0,0,0,.55);flex-direction:column;gap:12px}
#setp select,#setp input:not([type=color]){width:100%;box-sizing:border-box}
@media(min-width:801px){main{height:calc(100vh - 61px)}}
#dash{max-width:1500px;margin:0 auto}.dh2{display:flex;align-items:flex-end;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:14px}
.kg{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:14px}
.kp{background:linear-gradient(160deg,#171c28,#12161f);border:1px solid #232938;border-radius:14px;padding:16px 18px;display:flex;justify-content:space-between;align-items:center;gap:10px;transition:transform .15s,border-color .15s}.kp:hover{transform:translateY(-2px);border-color:#3a4766}
.kl{font-size:12px;color:#9aa3b8;margin-bottom:6px}.kv{font-size:26px;font-weight:700}.ks{font-size:12px;color:#8b93a7;margin-top:4px}
.gc{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}.g3{display:grid;grid-template-columns:1fr 1fr 1.5fr;gap:12px;margin-bottom:14px}
.cd2{background:linear-gradient(160deg,#171c28,#12161f);border:1px solid #232938;border-radius:14px;padding:16px 18px;min-width:0}.cd2 h3{margin:0 0 10px;font-size:14px;font-weight:600}
.rseg{transition:stroke-dasharray .9s cubic-bezier(.2,.8,.2,1)}.hb{height:8px;background:#232938;border-radius:4px;margin-top:6px;overflow:hidden}.hb span{display:block;height:100%;border-radius:4px}
.eqw{position:relative}.tip{position:absolute;pointer-events:none;display:none;background:#0b0d11ee;border:1px solid #3a4766;border-radius:8px;padding:8px 10px;font-size:12px;line-height:1.5;z-index:5;white-space:nowrap}
.rt{width:100%;border-collapse:collapse;font-size:13px}.rt td,.rt th{padding:8px 6px;border-top:1px solid #1c2230;text-align:left}.rt th{color:#9aa3b8;font-weight:500;border-top:0}.rt tr.cl{cursor:pointer}.rt tr.cl:hover{background:#1a2030}
.bb{cursor:pointer}.bb:hover rect{opacity:.8}.note2{background:#1b2740;border:1px solid #2456c8;border-radius:8px;padding:8px 12px;margin-bottom:12px;font-size:13px}
.strip{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0 14px}.chip2{background:#141821;border:1px solid #232938;border-radius:999px;padding:6px 14px;font-size:13px}
@media(max-width:1100px){.kg{grid-template-columns:repeat(2,1fr)}.gc,.g3{grid-template-columns:1fr}}
@media(max-width:800px){header#top{height:auto;flex-wrap:wrap;padding:8px 12px;gap:8px}#nav{order:3;width:100%;overflow-x:auto}.topr{flex-wrap:wrap}.kg{grid-template-columns:1fr}}
details.rv{background:#141821;border:1px solid #232938;border-radius:8px;margin-bottom:10px}details.rv>summary{cursor:pointer;padding:12px 14px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}details.rv .rb{padding:0 14px 14px}.ck{display:flex;gap:10px;padding:7px 0;border-top:1px solid #1c2230;font-size:13px}.ck b{width:60px}
#scbox svg{display:block;border-radius:6px;max-width:100%;height:auto}
.cal{display:grid;grid-template-columns:repeat(7,minmax(92px,1fr)) 110px;gap:4px;min-width:760px}.ch{color:#9aa3b8;font-size:12px;text-align:center;padding:4px}.cd{min-height:70px;border-radius:6px;padding:6px 8px;font-size:11px;background:#10141c;border:1px solid #1c2230}.cd.has{cursor:pointer}.cd.has:hover{outline:1px solid #4c8dff}.cd .dn{color:#c3cada;font-size:11px}.cd b{display:block;font-size:14px;margin:2px 0}
table.tb{width:100%;border-collapse:collapse;font-size:13px}.tb th{color:#9aa3b8;font-weight:normal;text-align:right;padding:8px 10px;border-bottom:1px solid #1c2230;white-space:nowrap}.tb td{padding:8px 10px;text-align:right;border-top:1px solid #1c2230;white-space:nowrap}.tb th:first-child,.tb td:first-child{text-align:left}
#toast{display:none;position:fixed;right:16px;bottom:16px;max-width:430px;background:#1b2740;border:1px solid #2456c8;color:#dde1ea;padding:12px 14px;border-radius:8px;font-size:13px;z-index:50}
.lr{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 12px;border-bottom:1px solid #1c2230;font-size:13px;color:#dde1ea}.ln{cursor:pointer;flex:1}.ln:hover{color:#4c8dff}.lx{cursor:pointer;color:#9aa3b8;padding:2px 8px;border-radius:4px}.lx:hover{background:#ef5350;color:#fff}
@media(max-width:800px){main{flex-direction:column;height:auto}#left{width:auto;max-height:45vh}#right{padding:10px}#det{grid-template-columns:1fr}.cg{grid-template-columns:repeat(2,1fr)}header{padding:8px}#ver{display:none}.sr span:first-child{width:90px!important}}
.mu{color:#9aa3b8;font-size:12px}.chip{padding:4px 10px;border:1px solid #2a3142;border-radius:14px;font-size:12px;cursor:pointer;background:#0f1218}.chip.on{background:#2456c8;border-color:#2456c8}
#flt{padding:10px;border-bottom:1px solid #232938;display:flex;flex-direction:column;gap:8px}#flt .fg{display:grid;grid-template-columns:1fr 1fr;gap:6px}#flt select,#flt button{font-size:12px;padding:5px}
.c2{background:#141821;border:1px solid #232938;border-radius:8px;padding:12px 14px}.cg{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}.cg .c2{display:flex;flex-direction:column;gap:4px}
.sr{display:flex;gap:12px;align-items:center;padding:9px 12px;border-top:1px solid #1c2230;cursor:pointer}
.poppn{position:fixed;z-index:80;display:none;padding:12px 16px;overflow:auto;line-height:1.9;box-shadow:0 12px 34px #000b}.drtb{display:flex;flex-direction:column;gap:2px;padding:4px;background:#121620;border:1px solid #232938;border-radius:10px;flex:none}.drtb button{width:34px;height:34px;padding:0;display:flex;align-items:center;justify-content:center;background:transparent;border:1px solid transparent;border-radius:6px;color:#aab2c5;position:relative}.drtb button:hover{background:#1e2536;color:#fff}.drtb button.on{background:#2a3350;color:#fff;border-color:#4c8dff}.drtb button[data-lv]:after{content:attr(data-lv);position:absolute;bottom:-1px;right:1px;font-size:8px;color:#4c8dff}.drtb hr{width:70%;border:0;border-top:1px solid #232938;margin:4px auto}[data-dxh].tool *{cursor:crosshair !important}[data-dxh].hit *{cursor:move !important}
#note{margin-top:12px;padding:12px 14px;background:#121620;border:1px solid #232938;border-radius:8px;display:flex;flex-direction:column;gap:8px}#note textarea{height:70px;resize:vertical}#tg{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input[type=color]{padding:2px;width:46px;height:34px;cursor:pointer}
#ver{margin-left:auto;align-self:center;color:#5d667a;font-size:12px}
#det{display:grid;grid-template-columns:repeat(3,1fr);gap:6px 18px;margin-top:12px;padding:12px 14px;background:#121620;border:1px solid #232938;border-radius:8px}#det div{font-size:13px}#det span{color:#8b93a7;margin-right:6px}#det span:after{content:':'}
#st{margin:8px 0;color:#8b93a7}#st.err{color:#ef5350}
</style></head><body>
<header id="top">
<div class="brand"><svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true"><rect width="26" height="26" rx="7" fill="#2b2f4a"/><path d="M7 17l4-5 3 3 5-7" fill="none" stroke="#8f86ff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg><b>MNQ Journal</b></div>
<nav id="nav"><button data-v="dash" onclick="showDash()">Dashboard</button><button data-v="daily" onclick="showJournal()">Daily log</button><button data-v="accts" onclick="showAccts()">Accounts</button><button data-v="trades" onclick="showTrades()">Trades &amp; chart</button><button data-v="summary" onclick="showSummary()">Summary</button><button data-v="pat" onclick="showPatterns()">Patterns</button><button data-v="hab" onclick="showHabits()">Habits</button><button data-v="plan" onclick="showPlan()">Plan</button><button data-v="rp" onclick="showReplay()">Replay</button></nav>
<div class="topr"><select id="instsel" onchange="setInstSel(this.value)" title="Show the trades of one instrument only"><option value="all">All instruments</option><option value="MNQ">MNQ</option><option value="MES">MES</option><option value="MGC">MGC</option></select><div style="position:relative"><button id="slogb" type="button">Saved logs &#9662;</button><div id="slogm" style="display:none;position:absolute;z-index:50;top:100%;right:0;margin-top:6px;min-width:320px;max-height:320px;overflow:auto;background:#141821;border:1px solid #2a3142;border-radius:8px"></div></div>
<label class="btn">Upload CSV<input id="f" type="file" accept=".csv" hidden></label>
<button id="setb" type="button" onclick="toggleSet()">&#9881; Settings</button>
<a id="lo" href="/logout" style="display:none;color:#9aa3b8;font-size:12px">Log out</a><div id="ver">v64</div></div>
</header>
<div id="setp">
<label>TopstepX username<input id="u" autocomplete="off"></label>
<label>API key<input id="k" type="password" autocomplete="off"></label>
<label>CSV times without offset are in<select id="logtz"><option>America/New_York</option><option>America/Chicago</option><option>UTC</option><option>Asia/Kolkata</option></select></label>
<label>Show chart time in<select id="disptz"><option>Asia/Kolkata</option><option>America/New_York</option><option>UTC</option></select></label>
<label>Candle colours<select id="cpre"></select></label>
<div style="display:flex;gap:14px"><label>Up<input id="cup" type="color"></label><label>Down<input id="cdn" type="color"></label></div>
<label>PNG size<select id="psz"><option value="1600x900">Large 1600x900</option><option value="1920x1080" selected>Extra large 1920x1080</option><option value="2560x1440">Huge 2560x1440</option></select></label>
<label>Trading window after each open<select id="winlen" onchange="winLenChange(this.value)"><option value="120">2 hours</option><option value="150" selected>2.5 hours</option><option value="180">3 hours</option></select></label>
<button type="button" onclick="testTS()">Test TopstepX connection</button><div id="tsres" class="mu" style="line-height:1.5"></div>
</div>
<main><div id="left"><div id="flt"></div><div id="list"><div class="it">Enter login, then choose your CSV.</div></div></div>
<div id="right"><div id="bar"></div><div id="st"></div><div id="dash"></div><div id="chart" style="display:none"></div><div id="det" style="display:none"></div><div id="note" style="display:none"></div><div id="sum" style="display:none"></div><div id="jr" style="display:none"></div><div id="tsa" style="display:none"></div><div id="ac" style="display:none"></div><div id="pt" style="display:none"></div><div id="hb" style="display:none"></div><div id="pm" style="display:none"></div><div id="rp" style="display:none"></div></div></main><div id="toast"></div>
<script>
const CLOUD=__CLOUD__;
const $=id=>document.getElementById(id);
const TFS={'1m':1,'5m':5,'15m':15,'30m':30,'1h':60},PAD={'1m':[90,30],'5m':[80,25],'15m':[70,20],'30m':[60,15],'1h':[50,12]};
let notes={},pn=true,sumOn=false,flt={res:'all',side:'all',day:'all',time:'all',size:'all',sort:'t'},cs,csvName='trades',nS=0,nR=0,lastDir='',lastFile='',days={},tznote='',trades=[],sel=-1,tf='5m',chart,cache={};
const st=(m,e)=>{$('st').textContent=m;$('st').className=e?'err':''};

function csv(t){t=t.replace(/^\uFEFF/,'');const fl=t.split(/\r?\n/)[0]||'',dl=[',',';','\t'].map(d=>[fl.split(d).length,d]).sort((a,b)=>b[0]-a[0])[0][1];const o=[];let r=[],f='',q=false;
 for(let i=0;i<t.length;i++){const c=t[i];
  if(q){if(c=='"'){if(t[i+1]=='"'){f+='"';i++}else q=false}else f+=c}
  else if(c=='"')q=true;else if(c==dl){r.push(f);f=''}
  else if(c=='\n'||c=='\r'){if(c=='\r'&&t[i+1]=='\n')i++;r.push(f);f='';o.push(r);r=[]}
  else f+=c}
 if(f||r.length){r.push(f);o.push(r)}return o.filter(x=>x.length>1)}

function off(tz,ms){const p=Object.fromEntries(new Intl.DateTimeFormat('en-US',{timeZone:tz,hourCycle:'h23',year:'numeric',month:'numeric',day:'numeric',hour:'numeric',minute:'numeric',second:'numeric'}).formatToParts(new Date(ms)).map(x=>[x.type,x.value]));
 return (Date.UTC(p.year,p.month-1,p.day,p.hour,p.minute,p.second)-Math.floor(ms/1000)*1000)/1000}

function parseTs(s,tz){s=s.trim();let Y,M,D,h,mi,sec,ap,z,m;
 if(m=s.match(/^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d)(?::(\d\d))?(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?$/)){[,Y,M,D,h,mi,sec,z]=m}
 else if(m=s.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4}),?\s+(\d{1,2}):(\d\d)(?::(\d\d))?\s*(AM|PM)?\s*(Z|[+-]\d\d:?\d\d)?$/i)){[,M,D,Y,h,mi,sec,ap,z]=m}
 else return NaN;
 h=+h;if(ap){ap=ap.toUpperCase();if(ap=='PM'&&h<12)h+=12;if(ap=='AM'&&h==12)h=0}
 const g=Date.UTC(+Y,M-1,+D,h,+mi,+(sec||0))/1000;
 if(z){if(z=='Z')return g;const sg=z[0]=='-'?-1:1,d=z.slice(1).replace(':','');return g-sg*(+d.slice(0,2)*3600+ +d.slice(2)*60)}
 let o=off(tz,g*1000);o=off(tz,(g-o)*1000);return g-o}

function closedET(u){const o=off('America/New_York',u*1000),d=new Date((u+o)*1000),wd=d.getUTCDay(),h=d.getUTCHours();
 return wd==6||(wd==5&&h>=17)||(wd==0&&h<18)||(h==17&&wd>=1&&wd<=4)}
function dayKey(u){const o=off('America/New_York',u*1000);let d=new Date((u+o)*1000);if(d.getUTCHours()>=18)d=new Date(d.getTime()+864e5);return d.toISOString().slice(0,10)}
function load(text){const r=csv(text);if(!r.length)throw new Error('This file looks empty or has no header row. Export the trade log again as a CSV and try once more.');const H=r[0].map(x=>x.trim().toLowerCase()),ix=n=>H.indexOf(n),g=(w,n)=>ix(n)>=0?w[ix(n)]:'',nu=v=>v===''?NaN:+v;let mk;
 if(['enteredat','exitedat','entryprice','exitprice','type'].every(n=>ix(n)>=0))
  mk=tz=>r.slice(1).map(w=>({long:/long|buy/i.test(g(w,'type')),et:parseTs(g(w,'enteredat'),tz),xt:parseTs(g(w,'exitedat'),tz),ep:+g(w,'entryprice'),xp:+g(w,'exitprice'),pnl:nu(g(w,'pnl')),day:(/^\d{4}-\d\d-\d\d/.exec(g(w,'tradeday'))||[''])[0],sym:g(w,'contractname').trim(),size:g(w,'size'),fees:nu(g(w,'fees')),comm:nu(g(w,'commissions'))}));
 else if(['buyprice','sellprice','boughttimestamp','soldtimestamp'].every(n=>ix(n)>=0))
  mk=tz=>r.slice(1).map(w=>{const bp=+g(w,'buyprice'),sp=+g(w,'sellprice'),bt=parseTs(g(w,'boughttimestamp'),tz),sd=parseTs(g(w,'soldtimestamp'),tz),L=bt<=sd;
   return {long:L,et:L?bt:sd,xt:L?sd:bt,ep:L?bp:sp,xp:L?sp:bp,pnl:nu(g(w,'pnl')),sym:g(w,'symbol').trim(),size:g(w,'qty'),fees:NaN,comm:NaN}});
 else throw new Error('Unrecognised CSV format. Found columns: '+r[0].join(', '));
 let best={tz:$('logtz').value,n:1e9,a:[]};
 for(const tz of [$('logtz').value,'Asia/Kolkata','America/New_York','America/Chicago','UTC']){
  const a=mk(tz).filter(t=>![t.et,t.xt,t.ep,t.xp].some(isNaN)),n=a.filter(t=>closedET(t.et)).length;if(n<best.n)best={tz,n,a}}
 $('logtz').value=best.tz;trades=best.a.filter(instOK).sort((a,b)=>a.et-b.et);cache={};days={};
 for(const t of trades){t.day=t.day||dayKey(t.et);const D=days[t.day]??={n:0,sum:0};D.n++;D.sum+=net(t);t.run=D.sum}
 const ic={};best.a.forEach(t=>{const q=iRoot(t.sym);ic[q]=(ic[q]||0)+1});const icx=Object.keys(ic).length>1||INSTSEL!='all'?' | Instruments in this file: '+Object.keys(ic).map(q=>q+' '+ic[q]).join(', ')+(INSTSEL!='all'?' (showing only '+INSTSEL+')':''):'';
 tznote='CSV timezone: '+best.tz+icx+(best.n?` (WARNING: ${best.n} trades fall in market-closed hours)`:'')+(r.length-1>best.a.length?` | ${r.length-1-best.a.length} rows skipped (dates or prices could not be read)`:'');return best}

const fmt=s=>new Intl.DateTimeFormat('en-GB',{timeZone:$('disptz').value,day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(s*1000));
const win=t=>net(t)>0;
const usd=v=>isNaN(v)?'-':(v<0?'-':v>0?'+':'')+'$'+Math.abs(v).toFixed(2);
const INST={MNQ:{pv:2,tick:.25,name:'Micro Nasdaq-100'},MES:{pv:5,tick:.25,name:'Micro S&P 500'},MGC:{pv:10,tick:.1,name:'Micro Gold'}},iRoot=(s,d)=>{const m=/^(MNQ|MES|MGC)/i.exec(String(s||'').trim());return m?m[1].toUpperCase():(d===undefined?'MNQ':d)},iPv=t=>INST[iRoot(t&&t.sym)].pv;
let INSTSEL='all',curCsv='';try{INSTSEL=['all','MNQ','MES','MGC'].includes(localStorage.instSel)?localStorage.instSel:'all'}catch(e){}
const instOK=t=>INSTSEL=='all'||iRoot(t.sym)==INSTSEL,PAI=()=>INSTSEL!='all'?INSTSEL:'MNQ';
try{document.getElementById('instsel').value=INSTSEL}catch(e){}
async function setInstSel(v){INSTSEL=v;try{localStorage.instSel=v}catch(e){}if(v!='all'){if(PM.inst!=v)pmInst(v);if(RP.inst!=v)rpInst(v)}
 cmp.data=null;try{if(curCsv)await openCsv(curCsv,csvName)}catch(e){}
 const f={dash:showDash,daily:showJournal,accts:showAccts,trades:showTrades,summary:showSummary,pat:showPatterns,hab:showHabits,plan:showPlan,rp:showReplay}[curView];if(f)f()}
const gross=t=>(t.xp-t.ep)*(t.long?1:-1)*iPv(t)*(+t.size||1);
const cost=t=>(isNaN(t.fees)?0:t.fees)+(isNaN(t.comm)?0:t.comm);
const grs=t=>isNaN(t.pnl)?gross(t):t.pnl;
const net=t=>grs(t)-cost(t);

const dlab=d=>new Intl.DateTimeFormat('en-GB',{timeZone:'UTC',weekday:'short',day:'2-digit',month:'short',year:'numeric'}).format(new Date(d+'T00:00:00Z'));
function renderList(){const v=view(),dv={};v.forEach(i=>{const t=trades[i];(dv[t.day]??={n:0,s:0});dv[t.day].n++;dv[t.day].s+=net(t)});let last='';
 $('list').innerHTML=v.map(i=>{const t=trades[i];let h='';if(flt.sort=='t'&&t.day!=last){last=t.day;const D=dv[t.day];h=`<div class="dh">${dlab(t.day)} | ${D.n} trade${D.n>1?'s':''} | Day net <b class="${D.s>=0?'w':'l'}">${usd(D.s)}</b></div>`}
  return h+`<div class="it ${i==sel?'sel':''}" onclick="show(${i})">#${i+1} ${t.long?'LONG':'SHORT'} <span class="${net(t)>=0?'w':'l'}">${win(t)?'WIN':'LOSS'} ${usd(net(t))}</span>${hasN(t)?' <small>[note]</small>':''}<br><small>${fmt(t.et)}</small></div>`}).join('')||'<div class="it">No trades match.</div>';
 renderFlt();
 $('bar').innerHTML=(flt.day!='all'?'<button onclick="backToSummary()" style="border-color:#4c8dff">&larr; Back to all days</button><span class="mu" style="align-self:center">Showing only '+dlab(flt.day)+'</span>':'')+Object.keys(TFS).map(k=>`<button class="${k==tf?'on':''}" onclick="show(sel,'${k}')">${k}</button>`).join('')+'<button onclick="dl1()">Save this PNG</button><button onclick="dl5(sel)">Save all 5 timeframes</button><button onclick="dlAll()">Save ALL trades</button>'+(CLOUD?'':'<button onclick="openF()">Open snapshot folder</button>')}

async function bars(t){const k=t.et+'|'+t.xt;if(cache[k])return cache[k];
 const r=await fetch('/api/bars',{method:'POST',body:JSON.stringify({username:$('u').value.trim(),apiKey:$('k').value.trim(),symbol:t.sym,start:t.et-6*86400,end:t.xt+86400})});
 const d=await r.json();if(d.error)throw new Error(d.error);if(!d.bars.length)throw new Error('No data returned for this trade (contract '+d.contract+')');return cache[k]=d}

function agg(b,m){const s=m*60,o=[],dz=$('disptz').value,oc={};
 for(const x of b){const u=Math.floor(x.time/s)*s,L=o[o.length-1];
  if(L&&L.u==u){L.high=Math.max(L.high,x.high);L.low=Math.min(L.low,x.low);L.close=x.close}
  else o.push({u,open:x.open,high:x.high,low:x.low,close:x.close})}
 for(const x of o){const h=Math.floor(x.u/3600);oc[h]??=off(dz,h*3600000);x.time=x.u+oc[h]}return o}

const chartW=()=>Math.max(600,$('right').clientWidth-34);
const chartH=()=>innerWidth<800?380:Math.max(700,innerHeight-230);
new ResizeObserver(()=>{if(chart){$('chart').style.height=chartH()+'px';chart.resize(chartW(),chartH(),true)}}).observe($('right'));
const fmtF=()=>new Intl.DateTimeFormat('en-GB',{timeZone:$('disptz').value,day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
function rows(t,i){const f=x=>fmtF().format(new Date(x*1000)),p=(t.xp-t.ep)*(t.long?1:-1),du=Math.round(t.xt-t.et),n=v=>isNaN(v)?'-':v;
 return [['Trade','#'+(i+1)+' of '+trades.length],['Side',t.long?'LONG':'SHORT'],['Result',win(t)?'WIN':'LOSS'],['Contract',(t.sym||'-')+' x '+(t.size||1)],['Points',(p>0?'+':'')+p.toFixed(2)],['Gross $ (pts x $'+iPv(t)+')',usd(gross(t))],
 ['Entry',t.ep+' @ '+f(t.et)],['Exit',t.xp+' @ '+f(t.xt)],['Gross PnL',usd(grs(t))],['Fees / Comm',n(t.fees)+' / '+n(t.comm)],['Net PnL',usd(net(t))],['Duration',Math.floor(du/60)+'m '+du%60+'s'],['Day running',usd(t.run)],['Day end net ('+t.day+')',usd(days[t.day].sum)+' | '+days[t.day].n+' trades'],['Time zone',$('disptz').value]]}
function draw(t,d){const c=agg(d.bars,TFS[tf]);
 if(t.et<c[0].u||t.xt>c[c.length-1].u+TFS[tf]*60)throw new Error('Trade time ('+fmt(t.et)+' '+$('disptz').value+') is outside the data returned - the CSV timezone may be wrong. '+tznote);
 if(chart)chart.remove();
 $('chart').style.height=chartH()+'px';chart=LightweightCharts.createChart($('chart'),{width:chartW(),height:chartH(),layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:13},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},timeScale:{timeVisible:true,secondsVisible:false}});
 const se=cs=chart.addCandlestickSeries({upColor:$('cup').value,downColor:$('cdn').value,wickUpColor:$('cup').value,wickDownColor:$('cdn').value,borderUpColor:$('cup').value,borderDownColor:$('cdn').value,borderVisible:false});se.setData(c);
 const bar=u=>c.findLast(x=>x.u<=u)||c[0],eb=bar(t.et),xb=bar(t.xt);
 se.setMarkers([{time:eb.time,position:t.long?'belowBar':'aboveBar',color:'#2196f3',shape:t.long?'arrowUp':'arrowDown',text:'Entry '+t.ep},{time:xb.time,position:t.long?'aboveBar':'belowBar',color:'#ff9800',shape:t.long?'arrowDown':'arrowUp',text:'Exit '+t.xp}].sort((a,b)=>a.time-b.time));
 se.createPriceLine({price:t.ep,color:'#2196f3',lineStyle:2,lineWidth:1,title:'Entry'});
 se.createPriceLine({price:t.xp,color:'#ff9800',lineStyle:2,lineWidth:1,title:'Exit'});
 if(eb.time!=xb.time){const ln=chart.addLineSeries({color:win(t)?'#26a69a':'#ef5350',lineWidth:2,lastValueVisible:false,priceLineVisible:false});ln.setData([{time:eb.time,value:t.ep},{time:xb.time,value:t.xp}])}
 chart.timeScale().setVisibleLogicalRange({from:c.indexOf(eb)-PAD[tf][0],to:c.indexOf(xb)+PAD[tf][1]});
 $('det').innerHTML=rows(t,sel).map(x=>`<div><span>${x[0]}</span>${x[0]=='Net PnL'||x[0]=='Result'?`<b class="${net(t)>=0?'w':'l'}">${x[1]}</b>`:x[0]=='Day running'?`<b class="${t.run>=0?'w':'l'}">${x[1]}</b>`:x[0].startsWith('Day end')?`<b class="${days[t.day].sum>=0?'w':'l'}">${x[1]}</b>`:x[1]}</div>`).join('');
 st(`${d.contract} | ${t.long?'LONG':'SHORT'} ${t.ep} → ${t.xp} | ${tf} | ${tznote}`)}

async function show(i,k){if(i<0)return;syncNote();setView('trades');sel=i;if(k)tf=k;renderList();st('Loading data…');if(chart){chart.remove();chart=null;cs=null}$('det').innerHTML='';
 try{draw(trades[i],await bars(trades[i]));renderNote(trades[i])}catch(e){st(e.message,1)}}

function shot(){const t=trades[sel],[W,Hh]=$('psz').value.split('x').map(Number),ts=chart.timeScale(),rg=ts.getVisibleLogicalRange(),ow=chartW(),oh=chartH();
 chart.applyOptions({layout:{fontSize:17}});chart.resize(W,Hh,true);if(rg)ts.setVisibleLogicalRange(rg);
 const cv=chart.takeScreenshot();
 chart.resize(ow,oh,true);chart.applyOptions({layout:{fontSize:13}});if(rg)ts.setVisibleLogicalRange(rg);
 const k=cv.width/1280,R=rows(t,sel),o=document.createElement('canvas'),hh=46*k,fh=152*k,n=notes[nk(t)],hn=pn&&n&&(n.text||n.tags.length)?64*k:0;
 o.width=cv.width;o.height=cv.height+hh+fh+hn;
 const g=o.getContext('2d');g.fillStyle='#0f1115';g.fillRect(0,0,o.width,o.height);g.fillStyle='#fff';g.font=`bold ${20*k}px sans-serif`;
 g.fillText(`${iRoot(t.sym)} ${tf} | ${t.long?'LONG':'SHORT'} ${t.ep} -> ${t.xp} (${win(t)?'WIN':'LOSS'} ${usd(net(t))})`,14*k,31*k);
 g.drawImage(cv,0,hh);g.font=`${15*k}px sans-serif`;
 R.forEach((x,i)=>{const cx=14*k+(i%3)*(o.width/3),cy=hh+cv.height+28*k+Math.floor(i/3)*28*k;g.fillStyle='#8b93a7';g.fillText(x[0]+': ',cx,cy);g.fillStyle=(x[0]=='Result'||x[0]=='Net PnL')?(net(t)>=0?'#26a69a':'#ef5350'):x[0]=='Day running'?(t.run>=0?'#26a69a':'#ef5350'):x[0].startsWith('Day end')?(days[t.day].sum>=0?'#26a69a':'#ef5350'):'#fff';g.fillText(x[1],cx+g.measureText(x[0]+': ').width,cy)});
 if(hn){const y=hh+cv.height+fh;g.font=`${15*k}px sans-serif`;g.fillStyle='#9aa3b8';g.fillText('Tags: '+(n.tags.join(', ')||'-'),14*k,y+18*k);g.fillStyle='#fff';
  let tx='Note: '+n.text.replace(/\s+/g,' ');const mw=o.width-28*k;if(g.measureText(tx).width>mw){while(g.measureText(tx+'...').width>mw&&tx.length>8)tx=tx.slice(0,-1);tx+='...'}g.fillText(tx,14*k,y+44*k)}
 return o}
async function save(name,data){const u=data||shot().toDataURL('image/png');if(CLOUD){const a=document.createElement('a');a.href=u;a.download=csvName+'_'+name;a.click();nS++;lastDir='your browser Downloads folder';lastFile=a.download;return}const r=await fetch('/api/save',{method:'POST',body:JSON.stringify({folder:csvName,name,data:u})}),d=await r.json();
 if(d.error)throw new Error('Save failed: '+d.error);nS++;if(d.replaced)nR++;lastDir=d.dir;lastFile=d.path}
async function openF(){await fetch('/api/open',{method:'POST',body:JSON.stringify({folder:csvName})})}
const nm=i=>`trade_${String(i+1).padStart(3,'0')}_${tf}.png`,sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function dl1(){if(!(chart&&sel>=0))return;nS=nR=0;try{await save(nm(sel));st(`Saved${nR?' (replaced the old file)':''}: ${lastFile}`)}catch(e){st(e.message,1)}}
async function dl5(i,quiet){if(i<0)return;if(!quiet)nS=nR=0;const keep=tf;
 for(const k of Object.keys(TFS)){tf=k;await show(i);if(chart&&!$('st').className){try{await save(nm(i))}catch(e){st(e.message,1);return}}}
 tf=keep;await show(i);if(!quiet)st(`Saved ${nS} images (${nR} replaced old files) in: ${lastDir}`)}
async function dlAll(){const v=view();if(!v.length||!confirm('Save 5 PNGs for each of the '+v.length+' trades shown'+(CLOUD?' (they download to your browser)?':'? Pictures with the same name in the snapshot folder will be replaced.')))return;nS=nR=0;for(const i of v)await dl5(i,true);st(`Saved ${nS} images`+(nR?` (${nR} replaced old files)`:'')+` in: ${lastDir}`)}

const TB=['NY open','Midday','NY afternoon','Overnight / Asia / London'],TAGS=['Early entry','Late entry','FOMO','Good setup','Broke my rules','Good exit'],esc=x=>String(x).replace(/&/g,'&amp;').replace(/</g,'&lt;'),nk=t=>t.et+'|'+t.xt,hasN=t=>{const n=notes[nk(t)];return n&&(n.text||n.tags.length)};
function bucket(t){const o=off('America/New_York',t.et*1000),d=new Date((t.et+o)*1000),m=d.getUTCHours()*60+d.getUTCMinutes();return m>=570&&m<660?TB[0]:m>=660&&m<840?TB[1]:m>=840&&m<1020?TB[2]:TB[3]}
function view(){const o=[];trades.forEach((t,i)=>{if(flt.res=='w'&&!win(t)||flt.res=='l'&&win(t)||flt.side!='all'&&(flt.side=='L')!=t.long||flt.day!='all'&&t.day!=flt.day||flt.time!='all'&&bucket(t)!=flt.time||flt.size!='all'&&(+t.size||1)!=+flt.size)return;o.push(i)});
 return o.sort({t:(a,b)=>a-b,l:(a,b)=>net(trades[a])-net(trades[b]),w:(a,b)=>net(trades[b])-net(trades[a])}[flt.sort])}
function renderFlt(){const v=view(),sm=v.reduce((a,i)=>a+net(trades[i]),0),mk=(id,op,cur)=>`<select onchange="setF('${id}',this.value)">${op.map(o=>`<option value="${o[0]}" ${o[0]==cur?'selected':''}>${o[1]}</option>`).join('')}</select>`;
 $('flt').innerHTML=`<div style="display:flex;gap:6px">${[['all','All'],['w','Winners'],['l','Losers']].map(o=>`<span class="chip ${flt.res==o[0]?'on':''}" onclick="setF('res','${o[0]}')">${o[1]}</span>`).join('')}</div><div class="fg">${mk('side',[['all','Any side'],['L','Long'],['S','Short']],flt.side)}${mk('day',[['all','All days'],...Object.keys(days).sort().map(d=>[d,dlab(d)])],flt.day)}${mk('time',[['all','Any time (NY)'],...TB.map(x=>[x,x])],flt.time)}${mk('size',[['all','Any size'],...[...new Set(trades.map(t=>+t.size||1))].sort((a,b)=>a-b).map(z=>[z,z+(z>1?' contracts':' contract')])],flt.size)}${mk('sort',[['t','By time'],['l','Biggest loss'],['w','Biggest win']],flt.sort)}</div><div class="mu">Showing ${v.length} of ${trades.length} | net <b class="${sm>=0?'w':'l'}">${usd(sm)}</b></div><button onclick="dlAll()">Save these ${v.length} as PNGs</button>`}
function setF(k,v){flt[k]=v;renderList();if(sumOn)showSummary();else if(curView=='dash')renderDash()}
function backToSummary(){flt.day='all';renderList();showSummary()}
function gotoDay(d){flt.day=d;renderList();const v=view();if(v.length)show(v[0])}
function stats(v){const a=v.map(i=>trades[i]),nt=a.map(net),W=nt.filter(x=>x>0),L=nt.filter(x=>x<0),sm=x=>x.reduce((p,q)=>p+q,0),bd={},bt={},bs={},bh={},nyH=t=>{const o=off('America/New_York',t.et*1000);return new Date((t.et+o)*1000).getUTCHours()};
 a.forEach(t=>{const z=+t.size||1,hr=nyH(t);for(const [M,k] of [[bd,t.day],[bt,bucket(t)],[bs,z],[bh,hr+'|'+z]]){const o=M[k]??={n:0,w:0,s:0};o.n++;o.s+=net(t);if(net(t)>0){o.w++;o.sw=(o.sw||0)+net(t)}else if(net(t)<0){o.l=(o.l||0)+1;o.sl=(o.sl||0)+net(t)}}});
 return {n:a.length,net:sm(nt),wr:a.length?W.length/a.length:0,aw:W.length?sm(W)/W.length:0,al:L.length?sm(L)/L.length:0,pf:L.length?sm(W)/Math.abs(sm(L)):NaN,byDay:bd,byT:bt,bySize:bs,byHS:bh}}
let reviews={},jrInit=false,jrRange='auto',jrWin=true;const jrOpen=new Set(),med=a=>{if(!a.length)return 0;const q=[...a].sort((x,y)=>x-y),m=q.length>>1;return q.length%2?q[m]:(q[m-1]+q[m])/2},dayTrades=d=>trades.filter(t=>t.day==d).sort((a,b)=>a.et-b.et);
function nyStr(sec){const o=off('America/New_York',sec*1000),d=new Date((sec+o)*1000);return String(d.getUTCHours()).padStart(2,'0')+':'+String(d.getUTCMinutes()).padStart(2,'0')}
function analyzeDay(d){const T=dayTrades(d),n=T.length;if(!n)return null;
 const P=T.map(net),sz=T.map(t=>+t.size||1),sm=x=>x.reduce((p,q)=>p+q,0),avg=x=>x.length?sm(x)/x.length:0,W=P.filter(x=>x>0),Lo=P.filter(x=>x<0),gw=sm(W),gl=sm(Lo),aW=avg(W),aL=avg(Lo),
  hw=T.filter(t=>net(t)>0).map(t=>(t.xt-t.et)/60),hl=T.filter(t=>net(t)<0).map(t=>(t.xt-t.et)/60),medAll=med(trades.map(t=>+t.size||1)),
  others=[...new Set(trades.map(t=>t.day))].filter(x=>x!=d).map(x=>trades.filter(t=>t.day==x).length),medN=others.length>=2?med(others):null;
 let c=0,pk=0,dd=0,run=0,mr=0,en=0,ep=0,rn=0,rp=0;P.forEach(v=>{c+=v;pk=Math.max(pk,c);dd=Math.max(dd,pk-c);if(v<0){run++;mr=Math.max(mr,run)}else run=0});
 for(let i=1;i<n;i++)if(P[i-1]<0){if(sz[i]>sz[i-1]){en++;ep+=P[i]}if((T[i].et-T[i-1].xt)/60<3){rn++;rp+=P[i]}}
 const ck=[],add=(label,ok,detail)=>ck.push({label,ok,detail}),mxs=Math.max(...sz);
 add('No bigger size right after a loss',en==0,en?`${en} trade(s) were larger than the losing trade just before them; those trades netted ${usd(ep)}`:'Size never went up straight after a loss');
 add('No re-entry within 3 minutes of a loss',rn==0,rn?`${rn} quick re-entr${rn>1?'ies':'y'} after a loss, net ${usd(rp)}`:'No rapid re-entries after a loss');
 add('Average loss within 1.5x the average win',!Lo.length||(aW>0&&-aL<=1.5*aW),Lo.length?`Average win ${usd(aW)} vs average loss ${usd(aL)}`:'No losing trades');
 add('Largest size within 2x your typical size',mxs<=2*medAll,`Largest ${mxs} contracts vs typical (median) ${medAll}`);
 add('No more than 3 losses in a row',mr<=3,`Longest losing streak: ${mr}`);
 add('Did not give back more than half of the peak profit',pk<=0||c>=pk*.5,pk>0?`Peak ${usd(pk)}, finished ${usd(c)}`:'Never in profit during the day');
 if(hw.length&&hl.length)add('Losers not held much longer than winners',avg(hl)<=1.5*avg(hw),`Average hold: winners ${avg(hw).toFixed(1)} min, losers ${avg(hl).toFixed(1)} min`);
 if(medN)add('Trade count close to your usual',n<=1.5*medN,`${n} trades vs about ${Math.round(medN)} on a usual day`);
 const S_=sessData(T),ins=[],ss=TB.filter(b=>S_[b].n>0).sort((a,b)=>S_[b].s-S_[a].s),big=T.filter((t,i)=>medAll>0&&sz[i]>=1.5*medAll),small=T.filter((t,i)=>sz[i]<1.5*medAll),wst=Math.min(...P);
 if(ss.length>1)ins.push(`Best session: ${ss[0]} (${usd(S_[ss[0]].s)}, ${S_[ss[0]].n} trades). Weakest: ${ss[ss.length-1]} (${usd(S_[ss[ss.length-1]].s)}, ${S_[ss[ss.length-1]].n} trades).`);
 if(big.length>=2&&small.length>=2)ins.push(`Larger trades (1.5x typical size or more) averaged ${usd(avg(big.map(net)))} per trade, normal-size trades ${usd(avg(small.map(net)))}.`);
 if(gl<0&&Lo.length>1&&wst/gl>.5)ins.push(`One trade made up ${(wst/gl*100).toFixed(0)}% of all the losses that day (${usd(wst)}).`);
 const tg={};T.forEach(t=>((notes[nk(t)]||{}).tags||[]).forEach(g=>{(tg[g]??={n:0,s:0}).n++;tg[g].s+=net(t)}));Object.entries(tg).forEach(([g,o])=>ins.push(`Tagged "${g}": ${o.n} trade(s), net ${usd(o.s)}.`));
 return {day:d,fp:n+'|'+sm(P).toFixed(2),n,w:W.length,l:Lo.length,wr:W.length/n,net:sm(P),pf:Lo.length?gw/-gl:null,aW,aL,best:Math.max(...P),worst:wst,dd,mr,peak:pk,avgSz:sm(sz)/n,maxSz:mxs,avgHold:avg(T.map(t=>(t.xt-t.et)/60)),sess:S_,checks:ck,ins}}
async function syncReviews(){try{const r=await(await fetch('/api/review_all',{method:'POST',body:JSON.stringify({csv:csvName})})).json();if(r.error)return;reviews=r.reviews||{};
 const core=o=>JSON.stringify({...o,mine:0,ai:0,aiFp:0,aiAt:0,aiModel:0,gen:0});
 for(const d of [...new Set(trades.map(t=>t.day))]){const a=analyzeDay(d),o=reviews[d]||{},nw={...a,mine:o.mine||'',ai:o.ai||'',aiFp:o.aiFp||'',aiAt:o.aiAt||0,aiModel:o.aiModel||'',gen:o.gen||0};
  if(!reviews[d]||core(o)!=core(nw)){nw.gen=Date.now();reviews[d]=nw;await fetch('/api/review_save',{method:'POST',body:JSON.stringify({csv:csvName,day:d,review:nw})})}}
 if($('jr').style.display=='block')renderJournal();else if(curView=='dash')renderDash(true)}catch(e){}}
const saveRev=d=>fetch('/api/review_save',{method:'POST',body:JSON.stringify({csv:csvName,day:d,review:reviews[d]})});
function setJrRange(v){jrRange=v;renderJournal()}
function setJrWin(){jrWin=!jrWin;renderJournal()}
function dayPng(d){const svg=document.querySelector('#dc-'+d+' svg');if(!svg)return;const w=+svg.dataset.w*2,h=+svg.dataset.h*2,cl=svg.cloneNode(true);cl.setAttribute('width',w);cl.setAttribute('height',h);
 const img=new Image();img.onload=()=>{const c=document.createElement('canvas');c.width=w;c.height=h;c.getContext('2d').drawImage(img,0,0,w,h);nS=nR=0;save('day_'+d+'_pnl_by_session.png',c.toDataURL('image/png')).then(()=>st('Saved'+(nR?' (replaced old file)':'')+': '+lastFile)).catch(e=>{st(e.message,1);toast(e.message)})};
 img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(new XMLSerializer().serializeToString(cl))}
function toggleJ(d,o){o?jrOpen.add(d):jrOpen.delete(d)}
async function saveMine(d){const e=$('jm-'+d);if(!e||!reviews[d])return;reviews[d].mine=e.value;await saveRev(d)}
async function resetRev(d){if(!confirm('Reset the log for '+dlab(d)+'? This clears its AI review and your reflection, then rebuilds the numbers from your trades.'))return;await fetch('/api/review_del',{method:'POST',body:JSON.stringify({csv:csvName,day:d})});delete reviews[d];await syncReviews();renderJournal()}
function aiPayload(d){const r=reviews[d],T=dayTrades(d),nt=t=>notes[nk(t)]||{};
 return {day:d,csv:csvName,contract:(T[0]||{}).sym||'MNQ',times:'New York time',
  trades:T.map((t,i)=>({n:i+1,side:t.long?'long':'short',size:+t.size||1,entry_time:nyStr(t.et),exit_time:nyStr(t.xt),held_min:+((t.xt-t.et)/60).toFixed(1),entry_price:t.ep,exit_price:t.xp,pnl_usd:+net(t).toFixed(2),session:bucket(t),tags:nt(t).tags||[],note:(nt(t).text||'').slice(0,200)})),
  stats:{trades:r.n,wins:r.w,losses:r.l,win_rate_pct:+(r.wr*100).toFixed(1),net_usd:+r.net.toFixed(2),profit_factor:r.pf==null?null:+r.pf.toFixed(2),avg_win:+r.aW.toFixed(2),avg_loss:+r.aL.toFixed(2),best_trade:+r.best.toFixed(2),worst_trade:+r.worst.toFixed(2),max_intraday_drawdown:+r.dd.toFixed(2),longest_losing_streak:r.mr,avg_size:+r.avgSz.toFixed(1),max_size:r.maxSz,avg_hold_min:+r.avgHold.toFixed(1)},
  sessions:Object.fromEntries(TB.filter(b=>r.sess[b].n).map(b=>[b,{trades:r.sess[b].n,win_rate_pct:+(r.sess[b].w/r.sess[b].n*100).toFixed(0),profit_factor:pfS(r.sess[b]),net_usd:+r.sess[b].s.toFixed(2)}])),
  discipline_checks:r.checks.map(c=>({check:c.label,passed:c.ok,detail:c.detail})),observations:r.ins,trader_reflection:(r.mine||'').slice(0,600)}}
let aiOn=null;
async function aiRev(d){const r=reviews[d];if(!r)return;const m=$('aim-'+d),b=$('aib-'+d),say=(t,e)=>{if(m){m.textContent=t;m.style.color=e?'#ef5350':'#9aa3b8'}};
 if(b)b.disabled=true;say('Writing the AI review... this can take up to a minute.');
 try{const resp=await fetch('/api/ai_review',{method:'POST',body:JSON.stringify({data:aiPayload(d)})});let res;try{res=await resp.json()}catch(x){throw new Error('The server gave an unexpected reply (status '+resp.status+'). Check the Logs tab in Render.')}
  if(res.error)throw new Error(res.error);
  r.ai=res.text;r.aiFp=r.fp;r.aiAt=Date.now();r.aiModel=res.model;await saveRev(d);jrOpen.add(d);renderJournal();toast('AI review saved for '+dlab(d))}
 catch(e){say('AI review failed: '+e.message,1);toast('AI review failed: '+e.message);if(b)b.disabled=false}}
const COACH=`You are a trading-performance coach reviewing ONE day of MNQ futures trades for the trader who made them. Use only the data below. The statistics and discipline checks were already computed: quote them exactly and do not recompute them differently. Be specific, honest and constructive, not flattering. Refer to individual trades by number and time (New York time) when useful. Use these plain-text headings: What went well / What hurt most / Behaviour patterns / Rules for tomorrow (at most 3, about process and risk, never market calls). Do not give trade signals, price predictions or financial advice. Say so if the sample is too small to conclude anything. Maximum 350 words. No markdown tables.`;
async function copyPacket(d){const r=reviews[d];if(!r)return;syncNote();const p=aiPayload(d),tr=p.trades;delete p.trades;
 const txt=COACH+'\n\nHere is the day\'s data. Summary as JSON:\n'+JSON.stringify(p)+'\n\nTrades, one per line:\n'+tr.map(x=>JSON.stringify(x)).join('\n'),m=$('cpm-'+d);
 try{await navigator.clipboard.writeText(txt);if(m){m.textContent='Copied ('+txt.length+' characters). Now paste it into a Claude chat.';m.style.color='#26a69a'}toast('Copied. Paste it into Claude.')}
 catch(e){if(m){m.style.color='#ef5350';m.innerHTML='Your browser blocked automatic copying. Click in the box, press Ctrl+A then Ctrl+C, and paste it into Claude:<textarea readonly style="width:100%;height:130px;box-sizing:border-box;margin-top:6px">'+esc(txt)+'</textarea>'}}}
async function savePasted(d){const e=$('pr-'+d),t=((e&&e.value)||'').trim(),r=reviews[d];if(!r)return;if(!t){toast('Paste the review from Claude into the box first.');return}
 r.ai=t;r.aiFp=r.fp;r.aiAt=Date.now();r.aiModel='Claude chat (pasted by you)';await saveRev(d);jrOpen.add(d);renderJournal();toast('Review saved for '+dlab(d))}
/* ===== NY open: first N minutes (default 30), per day and all days together ===== */
var jrOL=30;try{jrOL=[15,30,45,60].includes(+localStorage.jrOL)?+localStorage.jrOL:30}catch(e){}
const nyMinOf=sec=>{const o=off('America/New_York',sec*1000),d=new Date((sec+o)*1000);return d.getUTCHours()*60+d.getUTCMinutes()+d.getUTCSeconds()/60};
const openTr=a=>a.filter(t=>{const m=nyMinOf(t.et);return m>=570&&m<570+jrOL});
function openSt(a){const n=a.length,o={n,w:0,l:0,s:0,sw:0,sl:0,fees:0,hold:0,z:0,best:0,worst:0};a.forEach((t,i)=>{const v=net(t);o.s+=v;o.fees+=cost(t);o.hold+=t.xt-t.et;o.z+=(+t.size||1);if(v>0){o.w++;o.sw+=v}else if(v<0){o.l++;o.sl+=v}if(!i||v>o.best)o.best=v;if(!i||v<o.worst)o.worst=v});o.wr=n?o.w/n:0;o.avg=n?o.s/n:0;o.hm=n?o.hold/n/60:0;o.az=n?o.z/n:0;o.aW=o.w?o.sw/o.w:0;o.aL=o.l?o.sl/o.l:0;return o}
const jrOLb=()=>'NY open, first '+jrOL+' min ('+(jrOL<=30?'9:30 to '+(jrOL==30?'10:00':'9:45'):jrOL==45?'9:30 to 10:15':'9:30 to 10:30')+' NY)';
function jrOLgrid(q){const g=(a,b,c)=>`<div class="c2"><span class="mu">${a}</span><b class="${c||''}" style="font-size:17px">${b}</b></div>`;return `<div class="cg">${g('Net',usd(q.s),q.s>=0?'w':'l')}${g('Trades',q.n+' ('+q.w+'W '+q.l+'L)')}${g('Win rate',(q.wr*100).toFixed(0)+'%')}${g('Profit factor',pfS(q))}${g('Average per trade',usd(q.avg),q.avg>=0?'w':'l')}${g('Avg win / avg loss',usd(q.aW)+' / '+usd(q.aL))}${g('Best / worst trade',usd(q.best)+' / '+usd(q.worst))}${g('Avg size / avg hold',q.az.toFixed(1)+' / '+q.hm.toFixed(1)+' min')}</div>`}
function jrOLvs(a,r){const rest=a.filter(t=>!r.includes(t)),R=openSt(rest),W=openSt(r);return `<table class="tb"><tr><th style="text-align:left"></th><th>Trades</th><th>Win rate</th><th>Avg per trade</th><th>Net</th></tr>
 <tr><td style="text-align:left">${jrOLb()}</td><td>${W.n}</td><td>${W.n?(W.wr*100).toFixed(0)+'%':'-'}</td><td class="${W.avg>=0?'w':'l'}">${W.n?usd(W.avg):'-'}</td><td class="${W.s>=0?'w':'l'}">${usd(W.s)}</td></tr>
 <tr><td style="text-align:left">Rest of the day</td><td>${R.n}</td><td>${R.n?(R.wr*100).toFixed(0)+'%':'-'}</td><td class="${R.avg>=0?'w':'l'}">${R.n?usd(R.avg):'-'}</td><td class="${R.s>=0?'w':'l'}">${usd(R.s)}</td></tr></table>`}
function jrOpenDay(d){const a=dayTrades(d),r=openTr(a);if(!r.length)return `<div class="c2" style="margin:12px 0"><b>${jrOLb()}</b><div class="mu" style="margin-top:6px">You took no trades in this window on ${dlab(d)}.</div></div>`;
 const q=openSt(r);return `<div class="c2" style="margin:12px 0"><b>${jrOLb()}</b>${jrOLgrid(q)}<div style="overflow-x:auto">${jrOLvs(a,r)}</div>
 <table class="tb" style="margin-top:10px"><tr><th style="text-align:left">Trade</th><th>Time (NY)</th><th>Side</th><th>Size</th><th>Entry</th><th>Exit</th><th>Held</th><th>Net</th></tr>${r.map(t=>`<tr><td style="text-align:left">#${a.indexOf(t)+1}</td><td>${nyStr(t.et).slice(-8)}</td><td>${t.long?'Long':'Short'}</td><td>${t.size||1}</td><td>${t.ep}</td><td>${t.xp}</td><td>${((t.xt-t.et)/60).toFixed(1)} min</td><td class="${net(t)>=0?'w':'l'}">${usd(net(t))}</td></tr>`).join('')}</table></div>`}
function setJrOL(v){jrOL=+v;try{localStorage.jrOL=v}catch(e){}renderJournal()}
function jrGoDay(d){jrOpen.add(d);renderJournal();const e=$('jd-'+d);if(e)e.scrollIntoView({block:'start'})}
function jrOLbars(rows){const n=rows.length,W=640,H=170,L=46,R=8,T=12,B=22,PW=W-L-R,PH=H-T-B;let c=0;const cum=rows.map(x=>c+=x.s),all=rows.map(x=>x.s).concat(cum,[0]),mx=Math.max(...all),mn=Math.min(...all),rg=(mx-mn)||1,y=v=>T+(mx-v)/rg*PH,bw=Math.min(28,PW/n*.7),sx=i=>L+PW/n*(i+.5);
 let o=`<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px;height:auto;background:#0f1218;border-radius:8px"><line x1="${L}" x2="${W-R}" y1="${y(0)}" y2="${y(0)}" stroke="#3a4256" stroke-dasharray="3 3"/>`;
 [mx,mn].forEach(v=>{o+=`<text x="${L-6}" y="${y(v)+4}" text-anchor="end" fill="#8b93a7" font-size="10">${Math.round(v)}</text>`});
 rows.forEach((x,i)=>{const t=Math.min(y(0),y(x.s)),h=Math.max(1,Math.abs(y(x.s)-y(0)));o+=`<rect x="${sx(i)-bw/2}" y="${t}" width="${bw}" height="${h}" fill="${x.s>=0?'#26a69a':'#ef5350'}"><title>${dlab(x.d)}: ${usd(x.s)} (${x.n} trades)</title></rect>`;if(n<=18)o+=`<text x="${sx(i)}" y="${H-6}" text-anchor="middle" fill="#8b93a7" font-size="9">${x.d.slice(8)}</text>`});
 o+=`<polyline fill="none" stroke="#4c8dff" stroke-width="2" points="${cum.map((v,i)=>sx(i)+','+y(v)).join(' ')}"/></svg>`;return o}
function jrOpenAll(ds){if(!ds.length)return '';const days=ds.slice().sort(),rows=[],all=[],inW=[];days.forEach(d=>{const a=dayTrades(d),r=openTr(a);all.push(...a);inW.push(...r);if(r.length){const q=openSt(r);rows.push({d,n:q.n,s:q.s,w:q.w,day:reviews[d]?reviews[d].net:0})}});
 const sel=`<span class="mu">Window after the open:</span> <select onchange="setJrOL(this.value)">${[15,30,45,60].map(v=>`<option value="${v}" ${v==jrOL?'selected':''}>first ${v} minutes</option>`).join('')}</select>`;
 const head=`<summary><b style="min-width:150px">${jrOLb()}</b><b style="min-width:90px;font-size:16px" class="${openSt(inW).s>=0?'w':'l'}">${usd(openSt(inW).s)}</b><span class="mu">all ${days.length} days combined | ${inW.length} trades on ${rows.length} days</span></summary>`;
 if(!inW.length)return `<details class="rv" id="jd-open" open>${head}<div class="rb"><div style="margin:8px 0">${sel}</div><div class="mu">No trades fall in this window.</div></div></details>`;
 const q=openSt(inW),R=openSt(all.filter(t=>!inW.includes(t))),sl=[],K=Math.ceil(jrOL/5);for(let k=0;k<K;k++)sl.push([]);inW.forEach(t=>{const k=Math.min(K-1,Math.floor((nyMinOf(t.et)-570)/5));sl[k].push(t)});
 const fm=m=>{const t=570+m;return Math.floor(t/60)+':'+String(t%60).padStart(2,'0')},posD=rows.filter(x=>x.s>0).length,tot=all.length,share=tot?inW.length/tot*100:0;
 const note=inW.length<20?'<div class="mu" style="margin-top:8px">Fewer than 20 trades so far, so treat these numbers as a first look, not a verdict.</div>':'';
 const best=sl.map((a,k)=>[k,openSt(a)]).filter(x=>x[1].n>=3).sort((a,b)=>b[1].avg-a[1].avg);
 return `<details class="rv" id="jd-open" open>${head}<div class="rb"><div style="margin:8px 0">${sel}</div>${jrOLgrid(q)}
 <div class="mu" style="line-height:1.7;margin:4px 0 10px">${rows.length} days with trades in this window: <b class="w">${posD} positive</b>, <b class="l">${rows.length-posD} negative</b>. It is ${share.toFixed(0)}% of all your trades. Per trade you average <b class="${q.avg>=0?'w':'l'}">${usd(q.avg)}</b> here against <b class="${R.avg>=0?'w':'l'}">${R.n?usd(R.avg):'-'}</b> for the rest of the day (both after fees).</div>
 <div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start"><div style="flex:1 1 420px;min-width:300px"><div class="mu" style="margin-bottom:4px">Net per day in this window (bars) and running total (blue line)</div>${jrOLbars(rows)}</div>
 <div style="flex:1 1 340px;min-width:300px;overflow-x:auto"><div class="mu" style="margin-bottom:4px">Inside the window, in 5-minute slices (by entry time, NY)</div><table class="tb"><tr><th style="text-align:left">Slice</th><th>Trades</th><th>Win rate</th><th>Avg per trade</th><th>Net</th></tr>${sl.map((a,k)=>{const z=openSt(a);return `<tr><td style="text-align:left">${fm(k*5)} to ${fm(k*5+5)}</td><td>${z.n}</td><td>${z.n?(z.wr*100).toFixed(0)+'%':'-'}</td><td class="${z.avg>=0?'w':'l'}">${z.n?usd(z.avg):'-'}</td><td class="${z.s>=0?'w':'l'}">${usd(z.s)}</td></tr>`}).join('')}</table>
 ${best.length?`<div class="mu" style="margin-top:6px">Best slice so far (at least 3 trades): <b>${fm(best[0][0]*5)} to ${fm(best[0][0]*5+5)}</b>, ${usd(best[0][1].avg)} per trade. Worst: <b>${fm(best[best.length-1][0]*5)} to ${fm(best[best.length-1][0]*5+5)}</b>, ${usd(best[best.length-1][1].avg)} per trade.</div>`:''}</div></div>
 <div style="overflow-x:auto;margin-top:12px"><div class="mu" style="margin-bottom:4px">${jrOLb()} versus the rest of the day, all days</div>${jrOLvs(all,inW)}</div>
 <div style="overflow-x:auto;margin-top:12px"><div class="mu" style="margin-bottom:4px">Day by day (click a day to open its log)</div><table class="tb"><tr><th style="text-align:left">Day</th><th>Trades</th><th>Win rate</th><th>Net in window</th><th>Whole day net</th></tr>${rows.slice().reverse().map(x=>`<tr class="cl" onclick="jrGoDay('${x.d}')"><td style="text-align:left">${dlab(x.d)}</td><td>${x.n}</td><td>${(x.w/x.n*100).toFixed(0)}%</td><td class="${x.s>=0?'w':'l'}">${usd(x.s)}</td><td class="${x.day>=0?'w':'l'}">${usd(x.day)}</td></tr>`).join('')}</table></div>${note}</div></details>`}
function jrBody(d,r){const g=(a,b,c)=>`<div class="c2"><span class="mu">${a}</span><b class="${c||''}" style="font-size:17px">${b}</b></div>`,pf=r.pf==null?'-':r.pf.toFixed(2),stale=r.ai&&r.aiFp!=r.fp,pc=r.checks.filter(c=>c.ok).length;
 return `<div class="cg">${g('Net',usd(r.net),r.net>=0?'w':'l')}${g('Win rate',(r.wr*100).toFixed(0)+'%')}${g('Profit factor',pf)}${g('Avg win / avg loss',usd(r.aW)+' / '+usd(r.aL))}${g('Best / worst trade',usd(r.best)+' / '+usd(r.worst))}${g('Max drawdown in the day',usd(-r.dd),'l')}${g('Longest losing streak',r.mr)}${g('Size avg / max',r.avgSz.toFixed(1)+' / '+r.maxSz)}</div>
 <div class="c2" id="dc-${d}" style="margin:12px 0;padding:12px"><div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px"><b>${dlab(d)}: P&amp;L through the day, by session</b><button onclick="dayPng('${d}')">Save this chart as PNG</button></div><div style="max-width:1100px">${sessionSvg(dayTrades(d),{rg:jrRange,lay:'stack',dots:true,dsel:d,cmpct:true,win:jrWin})}</div></div>
 ${jrOpenDay(d)}
 <div class="mu" style="margin:6px 0">Discipline checks: ${pc} of ${r.checks.length} passed</div>${r.checks.map(c=>`<div class="ck"><b class="${c.ok?'w':'l'}">${c.ok?'PASS':'CHECK'}</b><span style="flex:1">${esc(c.label)}<br><span class="mu">${esc(c.detail)}</span></span></div>`).join('')}
 ${r.ins.length?`<div class="mu" style="margin:12px 0 4px">Observations</div><ul style="margin:0;padding-left:18px;font-size:13px;line-height:1.6">${r.ins.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`:''}
 <div class="c2" style="padding:0;margin-top:12px;overflow-x:auto"><table class="tb"><tr><th>Session (NY)</th><th>Trades</th><th>Win rate</th><th>Profit factor</th><th>Net</th></tr>${TB.filter(b=>r.sess[b].n).map(b=>{const q=r.sess[b];return `<tr><td>${b}</td><td>${q.n}</td><td>${(q.w/q.n*100).toFixed(0)}%</td><td>${pfS(q)}</td><td class="${q.s>=0?'w':'l'}">${usd(q.s)}</td></tr>`}).join('')}</table></div>
 <div class="mu" style="margin:14px 0 4px">My reflection (saved with this day)</div><textarea id="jm-${d}" style="width:100%;height:70px;box-sizing:border-box" onblur="saveMine('${d}')">${esc(r.mine||'')}</textarea>
 <div class="mu" style="margin:14px 0 4px">AI deep review${stale?' (outdated: your trades for this day changed after it was written)':''}</div>${r.ai?`<div style="white-space:pre-wrap;font-size:13px;line-height:1.55">${esc(r.ai)}</div><div class="mu" style="margin-top:6px">Written ${new Date(r.aiAt).toLocaleString()} | ${esc(r.aiModel||'')}</div>`:'<div class="mu">Not written yet. Use the AI button below, or the Claude chat option further down.</div>'}
 <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap"><button id="aib-${d}" onclick="aiRev('${d}')">${r.ai?'Regenerate':'Generate'} AI deep review</button><button onclick="gotoDay('${d}')">Open this day on the chart</button><button onclick="resetRev('${d}')">Reset this log</button></div><div id="aim-${d}" class="mu" style="margin-top:8px"></div>
 <div class="c2" style="margin-top:14px"><div style="font-weight:600;margin-bottom:4px">No API key? Use a Claude chat instead (free of API charges)</div><div class="mu" style="line-height:1.6">1. Click <b>Copy day for Claude</b>. 2. Paste it into a Claude chat (or your Claude Project). 3. Paste Claude's answer into the box below and click <b>Save pasted review</b>. It is then stored with this day, like an automatic one.</div>
 <textarea id="pr-${d}" placeholder="Paste Claude's review here" style="width:100%;height:100px;box-sizing:border-box;margin-top:8px"></textarea>
 <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap"><button onclick="copyPacket('${d}')">Copy day for Claude</button><button onclick="savePasted('${d}')">Save pasted review</button></div><div id="cpm-${d}" class="mu" style="margin-top:8px"></div></div>`}
function renderJournal(){const ds=Object.keys(reviews).sort().reverse();if(!ds.length){$('jr').innerHTML='<div class="mu" style="padding:12px">Load a trade CSV first. A log is created automatically for each trading day.</div>';return}
 if(!jrInit){jrOpen.add(ds[0]);jrInit=true}
 $('jr').innerHTML=`<h2 style="margin:0">Daily log</h2><div class="mu" style="margin:4px 0 12px">${ds.length} trading days | total net ${usd(ds.reduce((a,d)=>a+reviews[d].net,0))} | created automatically from your uploads and saved online | <b style="color:${aiOn&&aiOn.key?'#26a69a':'#ef5350'}">AI review: ${aiOn==null?'checking...':aiOn.key?'ready':'not set up (add ANTHROPIC_API_KEY in Render, Environment)'}</b></div>${jrStrip(ds)}<div style="display:flex;gap:8px;align-items:center;margin:0 0 12px;flex-wrap:wrap"><span class="mu">Day chart range:</span><span class="chip ${jrRange=='auto'?'on':''}" onclick="setJrRange('auto')">Zoom to my trades</span><span class="chip ${jrRange=='full'?'on':''}" onclick="setJrRange('full')">Full trading day</span><span class="chip ${jrWin?'on':''}" style="margin-left:10px" onclick="setJrWin()">Trading windows: London and NY open +${WINLEN()/60}h</span></div>`+jrOpenAll(ds)+
 ds.map(d=>{const r=reviews[d],pc=r.checks.filter(c=>c.ok).length;return `<details class="rv" id="jd-${d}" ${jrOpen.has(d)?'open':''} ontoggle="toggleJ('${d}',this.open)"><summary><b style="min-width:150px">${dlab(d)}</b><b class="${r.net>=0?'w':'l'}" style="min-width:90px;font-size:16px">${usd(r.net)}</b>${spark(d)}<span class="mu">${r.n} trades | ${r.w}W ${r.l}L | ${Math.round(r.avgSz*r.n)} contracts | win ${(r.wr*100).toFixed(0)}% | PF ${r.pf==null?'-':r.pf.toFixed(2)} | checks ${pc}/${r.checks.length}</span>${r.ai?'<span class="chip on">AI review</span>':''}${r.mine?'<span class="chip">my note</span>':''}</summary><div class="rb">${jrBody(d,r)}</div></details>`}).join('')}
async function showJournal(){syncNote();setView('daily');$('jr').innerHTML='<div class="mu" style="padding:12px">Building the daily log...</div>';await syncReviews();renderJournal();try{aiOn=await(await fetch('/api/ai_status',{method:'POST',body:'{}'})).json();renderJournal()}catch(e){}st('Daily log | one entry per trading day, saved online')}
let cmp={data:null,sel:null,range:'all',loading:false,err:'',sess:'all',sort:'acct',min:0,win:30};
const ACC_COL=['#4c8dff','#ffb74d','#26a69a','#ef5350','#b388ff','#4dd0e1','#f06292','#aed581'],SES=[['Overnight','Asia/London','Overnight / Asia / London'],['NY open','','NY open'],['Midday','','Midday'],['NY afternoon','','NY afternoon'],['All day','','All day']];
function parseOnly(text){const sv=[trades,days,tznote,cache],tz=$('logtz').value;let out=null;try{load(text);out=trades}catch(e){out=null}finally{[trades,days,tznote,cache]=sv;$('logtz').value=tz}return out}
function acctNames(){return Object.keys(cmp.data||{}).sort()}
const accCol=n=>ACC_COL[acctNames().indexOf(n)%ACC_COL.length];
async function loadAccts(){if(!cmp.data){cmp.loading=true;renderAccts()}
 try{await loadLogs();const raw={};await Promise.all(logNames.map(async n=>{const r=await(await fetch('/api/log_get',{method:'POST',body:JSON.stringify({name:n})})).json();if(r.csv)raw[n]=r.csv}));
  const data={};for(const n of Object.keys(raw)){const t=parseOnly(raw[n]);if(t&&t.length)data[n]=t}
  cmp.data=data;cmp.err='';if(!cmp.sel){try{cmp.sel=JSON.parse(localStorage.cmpSel||'null')}catch(e){}}
  cmp.sel=(cmp.sel||Object.keys(data)).filter(n=>data[n]);if(!cmp.sel.length)cmp.sel=Object.keys(data)}catch(e){cmp.err=e.message}
 cmp.loading=false;renderAccts()}
/* ===== TopstepX auto-update of saved logs ===== */
const TSA={d:null,busy:0};
const tsaAgo=t=>{if(!t)return 'never';const m=Math.round((Date.now()/1000-t)/60);return m<1?'just now':m<90?m+' min ago':Math.round(m/60)+' h ago'};
async function tsaUI(){const el=$('tsa');if(!el)return;if(!TSA.d)el.innerHTML='<div class="cd2" style="margin-bottom:12px"><div class="mu">Checking your TopstepX accounts...</div></div>';
 try{TSA.d=await(await fetch('/api/tsa_accounts',{method:'POST',body:'{}'})).json()}catch(e){TSA.d={error:e.message}}tsaDraw()}
function tsaDraw(){const el=$('tsa'),d=TSA.d;if(!el||!d)return;const L=d.links||{},st=d.stat;
 if(d.error){el.innerHTML=`<div class="cd2" style="margin-bottom:12px"><b>TopstepX auto-update</b><div class="note2" style="margin-top:8px">${esc(d.error)}</div></div>`;return}
 const rows=(d.accounts||[]).map(a=>{const l=L[a.id],cur=l?l.log:'';return `<tr><td><b>${esc(a.name)}</b>${a.simulated?' <span class="mu">(practice)</span>':''}${l&&l.ver?` <span class="mu" style="font-size:11px">${{match:'&#10003; trades match',unknown:'could not verify',forced:'linked anyway',new:'new log'}[l.ver]||''}</span>`:''}${!l&&(d.sugg||{})[a.id]?`<div style="margin-top:4px"><button onclick="tsaLink(${a.id},'${esc(d.sugg[a.id].log).replace(/'/g,'&#39;')}',this.dataset.n)" data-n="${esc(a.name)}" style="padding:2px 8px">Looks like "${esc(d.sugg[a.id].log)}" (${d.sugg[a.id].matched} of ${d.sugg[a.id].checked} recent trades match). Use it</button></div>`:''}</td><td><select onchange="tsaLink(${a.id},this.value,this.options[this.selectedIndex].dataset.n)" data-n="${esc(a.name)}"><option value="" data-n="${esc(a.name)}">Do not update</option>${(d.logs||[]).map(n=>`<option value="${esc(n)}" data-n="${esc(a.name)}" ${n==cur?'selected':''}>${esc(n)}</option>`).join('')}<option value="__new__" data-n="${esc(a.name)}">+ New log named "${esc(a.name)}"</option></select></td></tr>`}).join('');
 const res=st&&st.res?Object.entries(st.res).map(([k,v])=>`${esc(k)}: ${v?'+'+v+' new':'up to date'}`).join(' &nbsp;|&nbsp; '):'',er=st&&st.errs?Object.entries(st.errs).map(([k,v])=>`<div class="note2" style="margin-top:6px">${esc(k)}: ${esc(v)}</div>`).join(''):'';
 el.innerHTML=`<div class="cd2" style="margin-bottom:12px"><div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><b>TopstepX auto-update</b><span class="mu">Pick the saved log for each TopstepX account. New trades are added by themselves about every 15 minutes, no upload needed.</span><button onclick="tsaSync()" style="margin-left:auto" ${TSA.busy?'disabled':''}>${TSA.busy?'Updating...':'Update now'}</button></div>
 ${rows?`<table class="rt" style="margin-top:8px"><tr><th>TopstepX account</th><th>Saved log to keep updated</th></tr>${rows}</table>`:'<div class="mu" style="margin-top:8px">No active TopstepX accounts were returned.</div>'}
 <div class="mu" style="margin-top:8px">Last update: ${tsaAgo(st&&st.at)}${res?' | '+res:''}. Only TopstepX accounts can be updated this way; other firms (Lucid and so on) still need their CSV upload.</div>${er}</div>`}
async function tsaLink(id,log,name,force){try{const r=await(await fetch('/api/tsa_link',{method:'POST',body:JSON.stringify({acct:id,log,name,force:!!force})})).json();if(TSA.d&&r.links)TSA.d.links=r.links;
 if(r.mismatch){tsaDraw();if(confirm('The saved log "'+r.log+'" does not look like this TopstepX account. Only '+r.matched+' of '+r.checked+' of its recent trades are in that log.\n\nYou may have picked the wrong log. Link it anyway?'))return tsaLink(id,log,name,true);return}
 if(r.ok===false){tsaDraw();toast(r.msg||'Could not link.');return}
 if(log&&log!=''){await tsaSync()}else tsaDraw()}catch(e){toast('Could not save that choice.')}}
async function tsaSync(quiet){if(TSA.busy)return;TSA.busy=1;tsaDraw();let r=null;try{r=await(await fetch('/api/tsa_sync',{method:'POST',body:'{}'})).json()}catch(e){}TSA.busy=0;
 if(r&&!r.busy){const n=Object.values(r.res||{}).reduce((a,b)=>a+b,0);if(TSA.d){TSA.d.stat={at:r.at,res:r.res,errs:r.errs}}
  if(n>0){try{await loadLogs()}catch(e){}cmp.data=null;if(curView=='accts')loadAccts();const ch=Object.keys(r.res||{}).filter(k=>r.res[k]>0);if(csvName&&ch.includes(csvName)){try{const g=await(await fetch('/api/log_get',{method:'POST',body:JSON.stringify({name:csvName})})).json();if(g.csv)openCsv(g.csv,csvName)}catch(e){}}if(!quiet||n)toast('TopstepX: '+n+' new trades added.')}
  else if(!quiet)toast(Object.keys(r.errs||{}).length?'TopstepX update had a problem. See the Accounts tab.':'Already up to date.')}
 tsaDraw()}
function showAccts(){setView('accts');if(cmp.data)renderAccts();loadAccts();tsaUI();st('')}
function togAcct(i){const n=acctNames()[i],k=cmp.sel.indexOf(n);k>=0?cmp.sel.splice(k,1):cmp.sel.push(n);try{localStorage.cmpSel=JSON.stringify(cmp.sel)}catch(e){}renderAccts()}
function setAcctSel(all){cmp.sel=all?acctNames():[];try{localStorage.cmpSel=JSON.stringify(cmp.sel)}catch(e){}renderAccts()}
function setCmpRange(v){cmp.range=v;renderAccts()}
function acctStats(trs,keep){const o={};SES.forEach(x=>o[x[2]]={n:0,w:0,l:0,sw:0,sl:0,s:0});trs.forEach(t=>{if(!keep.has(t.day))return;const v=net(t);for(const b of [bucket(t),'All day']){const x=o[b];x.n++;x.s+=v;if(v>0){x.w++;x.sw+=v}else if(v<0){x.l++;x.sl+=v}}});return o}
const rrOf=x=>x&&x.w&&x.l?(x.sw/x.w)/(-x.sl/x.l):null;
function gbars(names,ST,kind){const VW=1100,VH=310,L=56,R=52,T=22,B=62,PW=VW-L-R,PH=VH-T-B,n=names.length,gw=PW/5,bw=Math.min(40,gw*.82/Math.max(1,n)),
 val=(a,k)=>{const x=ST[a][k];if(!x||!x.n)return null;return kind=='wr'?x.w/x.n*100:rrOf(x)},
 mx=kind=='wr'?100:(()=>{const rel=names.flatMap(a=>SES.map(s=>{const x=ST[a][s[2]];return x&&x.n>=5?rrOf(x):null})).filter(v=>v!=null),al=names.flatMap(a=>SES.map(s=>rrOf(ST[a][s[2]]))).filter(v=>v!=null);return Math.max(1.5,...(rel.length?rel:al.map(v=>Math.min(v,5))))*1.15})(),Y=v=>T+PH-v/mx*PH,fv=v=>kind=='wr'?v.toFixed(0)+'%':v>=10?v.toFixed(0):v.toFixed(2),ref=kind=='wr'?50:1,
 stp=kind=='wr'?25:mx<=3?.5:mx<=6?1:Math.ceil(mx/5);let g=`<rect width="${VW}" height="${VH}" fill="none"/>`;
 for(let v=0;v<=mx+1e-9;v+=stp)g+=`<line x1="${L}" x2="${L+PW}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="#1c2230"/><text x="${L-8}" y="${(Y(v)+4).toFixed(1)}" font-size="11" fill="#9aa3b8" text-anchor="end">${kind=='wr'?v+'%':v}</text>`;
 g+=`<line x1="${L}" x2="${L+PW}" y1="${Y(ref).toFixed(1)}" y2="${Y(ref).toFixed(1)}" stroke="#6b7389" stroke-dasharray="5 4"/><text x="${L+PW+6}" y="${(Y(ref)+4).toFixed(1)}" font-size="11" fill="#9aa3b8">${kind=='wr'?'50%':'RR 1.0'}</text>`;
 SES.forEach((s,gi)=>{const gx=L+gi*gw,x0=gx+(gw-bw*n)/2;
  names.forEach((a,ai)=>{const x=ST[a][s[2]],v=val(a,s[2]),bx=x0+ai*bw;if(v==null){g+=`<text x="${(bx+bw/2).toFixed(1)}" y="${(Y(0)-5).toFixed(1)}" font-size="10" fill="#6b7389" text-anchor="middle">-</text>`;return}
   const h=Math.max(1.5,Math.min(v,mx)/mx*PH),rr=rrOf(x),wr=x.w/x.n,few=x.n<5,tk=kind=='wr'?(rr!=null?100/(1+rr):null):(wr>0?(1-wr)/wr:null),
    tip=`${a} | ${s[2]}: ${x.n} trades | win rate ${(wr*100).toFixed(0)}% | avg win ${usd(x.w?x.sw/x.w:0)} | avg loss ${usd(x.l?x.sl/x.l:0)} | RR ${rr==null?'-':rr.toFixed(2)} | net ${usd(x.s)}${few?' | fewer than 5 trades, treat with care':''}`;
   g+=`<g><rect x="${(bx+1.5).toFixed(1)}" y="${(T+PH-h).toFixed(1)}" width="${(bw-3).toFixed(1)}" height="${h.toFixed(1)}" rx="3" fill="${accCol(a)}" opacity="${few?.38:.92}"/>`+(bw>=22?`<text x="${(bx+bw/2).toFixed(1)}" y="${(Math.min(T+PH-h,tk!=null&&tk<=mx?Y(tk):1e9)-6).toFixed(1)}" font-size="10.5" fill="#dde1ea" text-anchor="middle">${fv(v)}${v>mx?' \u25B2':''}</text>`:'')+
    (tk!=null&&tk<=mx?`<line x1="${(bx+1.5).toFixed(1)}" x2="${(bx+bw-1.5).toFixed(1)}" y1="${Y(tk).toFixed(1)}" y2="${Y(tk).toFixed(1)}" stroke="#fff" stroke-width="2.2"/>`:'')+`<title>${esc(tip)}</title></g>`});
  g+=`<text x="${(gx+gw/2).toFixed(1)}" y="${VH-38}" font-size="12" fill="#c3cada" text-anchor="middle">${s[0]}</text>`+(s[1]?`<text x="${(gx+gw/2).toFixed(1)}" y="${VH-23}" font-size="12" fill="#c3cada" text-anchor="middle">${s[1]}</text>`:'')});
 return `<svg viewBox="0 0 ${VW} ${VH}" width="100%" style="display:block">${g}</svg>`}
function setCmp(k,v){cmp[k]=(k=='min'||k=='win')?+v:v;renderAccts()}
const hm=m=>String(Math.floor(m/60)%24).padStart(2,'0')+':'+String(m%60).padStart(2,'0');
function winStats(names,keep,wm){const dsp=$('disptz').value,out={};
 names.forEach(a=>{const o=out[a]={};cmp.data[a].forEach(t=>{if(!keep.has(t.day))return;const of=off(dsp,t.et*1000),d=new Date((t.et+of)*1000),w=Math.floor((d.getUTCHours()*60+d.getUTCMinutes())/wm)*wm,v=net(t);
  for(const s of [bucket(t),'All day']){const x=((o[s]??={})[w]??={n:0,w:0,sw:0,sl:0,s:0,days:{}});x.n++;x.s+=v;x.days[t.day]=(x.days[t.day]||0)+v;if(v>0){x.w++;x.sw+=v}else if(v<0)x.sl+=v}})});return out}
function classifyW(x){const dn=Object.keys(x.days),d=dn.length;if(x.n<5||d<3)return null;const pd=dn.filter(k=>x.days[k]>0).length,nd=dn.filter(k=>x.days[k]<0).length,pf=x.sl<0?x.sw/-x.sl:(x.sw>0?99:0),
 k=pd/d>=.7&&x.s>0&&pf>=1.5?'strong':pd/d>=.55&&x.s>0?'good':nd/d>=.6&&x.s<0?'poor':null;return k?{k,d,pd,nd,pf}:null}
function winChips(WS,a,sname,wm){const o=(WS[a]||{})[sname]||{},fl=Object.entries(o).map(([w,x])=>({w:+w,x,c:classifyW(x)})).filter(r=>r.c).sort((p,q)=>Math.abs(q.x.s)-Math.abs(p.x.s));
 if(!fl.length)return '<span class="mu">-</span>';const lab={strong:'Strong',good:'Good',poor:'Poor'},
 chip=r=>`<span class="wc ${r.c.k}" title="${esc(`${hm(r.w)}-${hm(r.w+wm)}: ${r.x.n} trades over ${r.c.d} days | ${r.c.pd} winning days, ${r.c.nd} losing days | win rate ${(r.x.w/r.x.n*100).toFixed(0)}% | profit factor ${r.c.pf>=99?'inf':r.c.pf.toFixed(2)} | net ${usd(r.x.s)}`)}">${hm(r.w)}-${hm(r.w+wm)} <b>${lab[r.c.k]}</b></span>`;
 return fl.slice(0,3).map(chip).join('')+(fl.length>3?` <span class="mu" title="${esc(fl.slice(3).map(r=>hm(r.w)+'-'+hm(r.w+wm)+' '+lab[r.c.k]).join(', '))}">+${fl.length-3} more</span>`:'')}
function renderAccts(){const box=$('ac'),all=acctNames();
 if(cmp.loading){box.innerHTML='<div class="mu" style="padding:16px">Loading your accounts...</div>';return}
 if(cmp.err){box.innerHTML='<div class="note2">Could not load the accounts: '+esc(cmp.err)+'</div>';return}
 if(!all.length){box.innerHTML='<div class="cd2" style="text-align:center;padding:50px 20px"><div style="font-size:20px;font-weight:700;margin-bottom:8px">No saved accounts yet</div><div class="mu" style="line-height:1.7">Upload each account\'s trade CSV. Every saved log counts as one account here.<br>Use the pencil in <b>Saved logs</b> to rename a log to its account name.</div></div>';return}
 const days0=[...new Set(Object.values(cmp.data).flatMap(a=>a.map(t=>t.day)))].sort(),keep=new Set(cmp.range=='all'?days0:days0.slice(-(+cmp.range))),sel=all.filter(n=>cmp.sel.includes(n)),ST={};
 sel.forEach(n=>ST[n]=acctStats(cmp.data[n],keep));
 const chips=all.map((n,i)=>{const on=cmp.sel.includes(n),c=accCol(n);return `<span class="chip ${on?'':'off'}" style="${on?`border-color:${c};background:${c}22`:'opacity:.55'}" onclick="togAcct(${i})"><i class="dot" style="background:${c}"></i>${esc(n)} <span class="mu">${cmp.data[n].length}</span></span>`}).join(''),
  rch=[['all','All time'],['5','Last 5 days'],['10','Last 10 days'],['20','Last 20 days']].map(([v,l])=>`<span class="chip ${String(cmp.range)==v?'on':''}" onclick="setCmpRange('${v}')">${l}</span>`).join('');
 const WS=winStats(sel,keep,cmp.win),tzl=$('disptz').value=='Asia/Kolkata'?'IST':$('disptz').value.split('/').pop(),R=[];
 sel.forEach(a=>SES.forEach(s=>{const x=ST[a][s[2]];if(!x.n||(cmp.sess!='all'&&cmp.sess!=s[2])||x.n<cmp.min)return;R.push({a,s:s[2],x,wr:x.w/x.n,rr:rrOf(x)})}));
 const so={wr_desc:(p,q)=>q.wr-p.wr,wr_asc:(p,q)=>p.wr-q.wr,net_desc:(p,q)=>q.x.s-p.x.s,net_asc:(p,q)=>p.x.s-q.x.s}[cmp.sort];if(so)R.sort(so);
 const op=(arr,cur)=>arr.map(([v,l])=>`<option value="${v}" ${String(v)==String(cur)?'selected':''}>${l}</option>`).join(''),
  tbl=R.map(r=>{const x=r.x,rr=r.rr;return `<tr><td><i class="dot" style="background:${accCol(r.a)}"></i>${esc(r.a)}</td><td>${r.s}</td><td>${x.n}${x.n<5?' <span class="mu">(few)</span>':''}</td><td><b>${(r.wr*100).toFixed(0)}%</b></td><td class="w">${usd(x.w?x.sw/x.w:0)}</td><td class="l">${usd(x.l?x.sl/x.l:0)}</td><td>${rr==null?'-':rr.toFixed(2)}</td><td>${rr==null?'-':(100/(1+rr)).toFixed(0)+'%'}</td><td class="${x.s>=0?'w':'l'}"><b>${usd(x.s)}</b></td><td>${winChips(WS,r.a,r.s,cmp.win)}</td></tr>`}).join('')||'<tr><td colspan="10" class="mu" style="padding:14px">No rows match these filters.</td></tr>',
  tblHtml=`<div class="cd2" style="overflow-x:auto"><h3>The numbers behind the graphs</h3>
  <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px"><label class="mu" style="flex-direction:row;align-items:center;gap:6px">Session <select onchange="setCmp('sess',this.value)"><option value="all">All sessions</option>${op(SES.map(x=>[x[2],x[2]]),cmp.sess)}</select></label>
  <label class="mu" style="flex-direction:row;align-items:center;gap:6px">Sort <select onchange="setCmp('sort',this.value)">${op([['acct','By account'],['wr_desc','Win rate: high to low'],['wr_asc','Win rate: low to high'],['net_desc','Net: high to low'],['net_asc','Net: low to high']],cmp.sort)}</select></label>
  <label class="mu" style="flex-direction:row;align-items:center;gap:6px">Show rows with <select onchange="setCmp('min',this.value)">${op([[0,'any number of trades'],[5,'5+ trades'],[10,'10+ trades']],cmp.min)}</select></label>
  <label class="mu" style="flex-direction:row;align-items:center;gap:6px">Time windows of <select onchange="setCmp('win',this.value)">${op([[30,'30 minutes'],[60,'60 minutes']],cmp.win)}</select></label></div>
  <div class="mu" style="margin-bottom:10px;line-height:1.6">Windows are in ${tzl} time and use the period chosen above. A window is flagged only if it has at least 5 trades on at least 3 different days. <b class="w">Strong</b> = profitable on 70%+ of those days with profit factor 1.5+. <b class="w">Good</b> = profitable on 55%+ of those days. <b class="l">Poor</b> = losing on 60%+ of those days. Hover a window for the details.</div>
  <table class="rt"><tr><th>Account</th><th>Session (NY)</th><th>Trades</th><th>Win rate</th><th>Avg win</th><th>Avg loss</th><th>RR</th><th>Break-even win rate</th><th>Net</th><th>Repeated windows (${tzl})</th></tr>${tbl}</table></div>`;
 box.innerHTML=`<div class="dh2"><div><h2 style="margin:0">Accounts compared</h2><div class="mu" style="margin-top:4px">${all.length} account${all.length>1?'s':''} | ${days0.length} trading days | each saved log is one account</div></div><div style="display:flex;gap:8px;flex-wrap:wrap">${rch}</div></div>
 <div class="cd2" style="margin-bottom:14px"><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><b style="margin-right:6px">Accounts on the graphs</b>${chips}<button onclick="setAcctSel(true)">All</button><button onclick="setAcctSel(false)">None</button><button onclick="loadAccts()">Refresh</button></div></div>
 ${sel.length?`<div class="cd2" style="margin-bottom:14px"><h3>Win rate by session <span class="mu">(white tick = win rate needed to break even at that account's RR; faded bar = fewer than 5 trades)</span></h3>${gbars(sel,ST,'wr')}</div>
 <div class="cd2" style="margin-bottom:14px"><h3>RR by session <span class="mu">(RR = average win / average loss; white tick = RR needed to break even at that account's win rate; \u25B2 = bar cut off because its RR is far above the rest)</span></h3>${gbars(sel,ST,'rr')}</div>
 ${tblHtml}`:'<div class="note2">No account is ticked. Click an account name above to show it on the graphs.</div>'}`}
let dashRange='all',curView='dash',eqD=null;
function setView(v){curView=v;sumOn=v=='summary';const tr=v=='trades',dp=(id,on,k)=>{$(id).style.display=on?k:'none'};
 dp('dash',v=='dash','block');dp('jr',v=='daily','block');dp('ac',v=='accts','block');dp('tsa',v=='accts','block');dp('pt',v=='pat','block');dp('hb',v=='hab','block');dp('pm',v=='plan','block');dp('rp',v=='rp','block');if(v!='rp'&&typeof rpLeave=='function')rpLeave();dp('sum',v=='summary','block');dp('chart',tr,'block');dp('det',tr,'grid');dp('note',tr,'flex');dp('left',tr,'flex');dp('bar',tr,'flex');
 if(typeof document!='undefined'&&document.querySelectorAll)document.querySelectorAll('#nav button').forEach(b=>b.classList.toggle('act',b.dataset.v==v))}
function showDash(){flt.day='all';setView('dash');renderDash();st('')}
function showTrades(){const v=view();if(!v.length){setView('trades');renderList();st(trades.length?'No trades match the filters.':'Load a trade CSV first.',1);return}show(sel>=0&&v.includes(sel)?sel:v[0])}
function needKey(){$('setp').style.display='flex';st('Enter your TopstepX username and API key in the Settings panel, then try again.',1)}
async function testTS(){const o=$('tsres');o.style.color='#9aa3b8';o.textContent='Testing the connection...';
 try{const r=await(await fetch('/api/ts_status',{method:'POST',body:JSON.stringify({username:$('u').value.trim(),apiKey:$('k').value.trim()})})).json();
  if(r.error&&r.ok===undefined){o.style.color='#ef5350';o.textContent=r.error;return}
  o.style.color=r.ok?'#26a69a':'#ef5350';o.textContent=(r.ok?'Connected to TopstepX.':'Not connected: '+r.error)+(CLOUD?` (saved on the server - username: ${r.username_set?'yes':'MISSING'}, API key: ${r.key_set?'yes':'MISSING'})`:'')}
 catch(e){o.style.color='#ef5350';o.textContent=e.message}}
function toggleSet(){const p=$('setp');p.style.display=p.style.display=='flex'?'none':'flex'}
if(typeof document!='undefined')document.addEventListener('click',e=>{const p=$('setp');if(p&&p.style.display=='flex'&&!p.contains(e.target)&&e.target.id!='setb')p.style.display='none'});
function dashSet(v){dashRange=v;renderDash()}
function openDayLog(d){jrOpen.add(d);jrInit=true;showJournal();if(typeof document!='undefined')setTimeout(()=>{const e=document.getElementById('jd-'+d);e&&e.scrollIntoView({behavior:'smooth',block:'start'})},350)}
function dashData(){const v=view().map(i=>trades[i]),ds=[...new Set(v.map(t=>t.day))].sort(),keep=dashRange=='all'?ds:ds.slice(-(+dashRange));return v.filter(t=>keep.includes(t.day)).sort((a,b)=>a.et-b.et)}
function ringSvg(parts,size){const r=34,C=2*Math.PI*r,tot=parts.reduce((a,p)=>a+p[0],0);let acc=0,segs='';
 if(tot>0)parts.forEach(([v,c])=>{if(v<=0)return;const d=C*v/tot;segs+=`<circle class="rseg" cx="45" cy="45" r="${r}" fill="none" stroke="${c}" stroke-width="9" stroke-dasharray="0 ${C.toFixed(1)}" data-d="${d.toFixed(1)}" data-c="${C.toFixed(1)}" stroke-dashoffset="${(-acc).toFixed(1)}"/>`;acc+=d});
 return `<svg width="${size}" height="${size}" viewBox="0 0 90 90" style="flex:none" aria-hidden="true"><g transform="rotate(-90 45 45)"><circle cx="45" cy="45" r="${r}" fill="none" stroke="#232938" stroke-width="9"/>${segs}</g></svg>`}
function animateDash(q){if(typeof document=='undefined'||!document.querySelectorAll)return;if(q){document.querySelectorAll('#dash .rseg').forEach(c=>c.setAttribute('stroke-dasharray',c.dataset.d+' '+(c.dataset.c-c.dataset.d)));return}
 requestAnimationFrame(()=>document.querySelectorAll('#dash .rseg').forEach(c=>c.setAttribute('stroke-dasharray',c.dataset.d+' '+(c.dataset.c-c.dataset.d))));
 document.querySelectorAll('#dash .cu').forEach(e=>{const to=+e.dataset.to,f=e.dataset.f,t0=performance.now(),fm=v=>f=='usd'?usd(v):f=='pct'?v.toFixed(0)+'%':v.toFixed(2),step=t=>{const k=Math.min(1,(t-t0)/700);e.textContent=fm(to*(1-Math.pow(1-k,3)));if(k<1)requestAnimationFrame(step)};requestAnimationFrame(step)})}
const usdk=v=>(v<0?'-':'')+'$'+Math.abs(Math.round(v)),dshort=k=>new Date(k+'T00:00:00Z').toLocaleDateString('en-GB',{timeZone:'UTC',day:'numeric',month:'short'});
function gridY(L,PW,mn,mx,Y){const raw=(mx-mn)/4,mag=10**Math.floor(Math.log10(raw)),stp=[1,2,5,10].map(q=>q*mag).find(q=>q>=raw);let g='';for(let v=Math.ceil(mn/stp)*stp;v<=mx+1e-9;v+=stp)g+=`<line x1="${L}" x2="${L+PW}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${Math.abs(v)<1e-9?'#6b7389':'#1c2230'}" ${Math.abs(v)<1e-9?'stroke-dasharray="4 4"':''}/><text x="${L-8}" y="${(Y(v)+4).toFixed(1)}" font-size="11" fill="#9aa3b8" text-anchor="end">${usdk(v)}</text>`;return g}
function eqSvg(a){const n=a.length,VW=620,VH=270,L=56,R=14,T=14,B=34,PW=VW-L-R,PH=VH-T-B;let c=0;const pts=[0,...a.map(t=>c+=net(t))],mn0=Math.min(...pts),mx0=Math.max(...pts),rg=(mx0-mn0)||1,mn=mn0-rg*.08,mx=mx0+rg*.12,
  X=i=>L+i/Math.max(1,n)*PW,Y=v=>T+PH-(v-mn)/(mx-mn)*PH,col=pts[n]>=0?'#26a69a':'#ef5350',line=pts.map((v,i)=>`${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(' ');eqD={n,pts,a,VW,VH,L,PW,T,PH,mn,mx};
 let sep='',st0=0;for(let i=1;i<=n;i++)if(i==n||a[i].day!=a[i-1].day){const mid=(st0+i)/2;sep+=(st0>0?`<line x1="${X(st0).toFixed(1)}" x2="${X(st0).toFixed(1)}" y1="${T}" y2="${T+PH}" stroke="#232938" stroke-dasharray="2 4"/>`:'');
  sep+=`<text x="${X(mid).toFixed(1)}" y="${VH-12}" font-size="11" fill="#9aa3b8" text-anchor="middle">${dshort(a[i-1].day)}</text>`;st0=i}
 return `<svg id="eqs" viewBox="0 0 ${VW} ${VH}" width="100%" style="display:block"><rect width="${VW}" height="${VH}" fill="none"/>${gridY(L,PW,mn,mx,Y)}${sep}<polygon points="${X(0).toFixed(1)},${Y(0).toFixed(1)} ${line} ${X(n).toFixed(1)},${Y(0).toFixed(1)}" fill="${col}" fill-opacity=".14"/><polyline points="${line}" fill="none" stroke="${col}" stroke-width="2.2" stroke-linejoin="round"/>
 <line id="eql" y1="${T}" y2="${T+PH}" stroke="#6b7389" stroke-dasharray="3 3" style="display:none"/><circle id="eqd" r="4.6" fill="${col}" stroke="#fff" stroke-width="1.5" style="display:none"/><rect x="${L}" y="${T}" width="${PW}" height="${PH}" fill="transparent" onmousemove="eqHover(event)" onmouseleave="eqOut()"/></svg>`}
function eqHover(ev){const d=eqD;if(!d)return;const s=$('eqs'),r=s.getBoundingClientRect(),x=(ev.clientX-r.left)/r.width*d.VW,i=Math.max(0,Math.min(d.n,Math.round((x-d.L)/d.PW*d.n))),px=d.L+i/Math.max(1,d.n)*d.PW,py=d.T+d.PH-(d.pts[i]-d.mn)/(d.mx-d.mn)*d.PH,t=i?d.a[i-1]:null,l=$('eql'),c=$('eqd'),tp=$('eqt');
 l.setAttribute('x1',px);l.setAttribute('x2',px);l.style.display='';c.setAttribute('cx',px);c.setAttribute('cy',py);c.style.display='';
 tp.style.display='block';tp.innerHTML=t?`<b>Trade ${i} of ${d.n}</b><br>${fmt(t.xt)}<br>${t.long?'LONG':'SHORT'} x${t.size||1}: <b class="${net(t)>=0?'w':'l'}">${usd(net(t))}</b><br>Cumulative: <b class="${d.pts[i]>=0?'w':'l'}">${usd(d.pts[i])}</b>`:'<b>Start of period</b><br>Cumulative: $0';
 tp.style.left=Math.min(px/d.VW*r.width+14,r.width-190)+'px';tp.style.top=Math.max(0,py/d.VH*r.height-64)+'px'}
function eqOut(){['eql','eqd','eqt'].forEach(k=>$(k).style.display='none')}
function barsSvg(dk,by){const VW=620,VH=270,L=56,R=14,T=14,B=34,PW=VW-L-R,PH=VH-T-B,vals=dk.map(k=>by[k].s),mx0=Math.max(0,...vals),mn0=Math.min(0,...vals),rg=(mx0-mn0)||1,mx=mx0+rg*.14,mn=mn0-rg*.14,Y=v=>T+PH-(v-mn)/(mx-mn)*PH,bw=PW/dk.length,w=Math.min(46,bw*.64),lab=dk.length<=12;
 return `<svg viewBox="0 0 ${VW} ${VH}" width="100%" style="display:block">${gridY(L,PW,mn,mx,Y)}`+dk.map((k,i)=>{const o=by[k],x=L+bw*i+(bw-w)/2,y0=Y(0),y1=Y(o.s),c=o.s>=0?'#26a69a':'#ef5350',ty=o.s>=0?y1-5:y1+13;
  return `<g class="bb" onclick="openDayLog('${k}')"><rect x="${x.toFixed(1)}" y="${Math.min(y0,y1).toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(Math.abs(y1-y0),2).toFixed(1)}" rx="3" fill="${c}"/>${lab?`<text x="${(x+w/2).toFixed(1)}" y="${ty.toFixed(1)}" font-size="10.5" fill="${c}" text-anchor="middle">${usdk(o.s)}</text>`:''}<text x="${(x+w/2).toFixed(1)}" y="${VH-12}" font-size="11" fill="#9aa3b8" text-anchor="middle">${dk.length>16&&i%2?'':dshort(k)}</text><title>${dlab(k)}: ${usd(o.s)} | ${o.n} trades | ${(o.w/o.n*100).toFixed(0)}% win</title></g>`}).join('')+'</svg>'}
function spark(d){const P=dayTrades(d).map(net);let c=0;const pts=[0,...P.map(v=>c+=v)],mn=Math.min(...pts),mx=Math.max(...pts),W=150,H=38,rg=(mx-mn)||1,X=i=>i/(pts.length-1||1)*W,Y=v=>H-3-(v-mn)/rg*(H-6),col=pts[pts.length-1]>=0?'#26a69a':'#ef5350',ln=pts.map((v,i)=>`${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(' ');
 return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" aria-hidden="true"><polygon points="0,${H} ${ln} ${W},${H}" fill="${col}" fill-opacity=".15"/><polyline points="${ln}" fill="none" stroke="${col}" stroke-width="1.8"/></svg>`}
const jrStrip=ds=>{const v=ds.map(d=>reviews[d].net),tot=v.reduce((a,b)=>a+b,0),c=(l,x,k)=>`<span class="chip2"><span class="mu">${l}</span> <b class="${k||''}">${x}</b></span>`;
 return `<div class="strip">${c('Total net',usd(tot),tot>=0?'w':'l')}${c('Green days',v.filter(x=>x>0).length,'w')}${c('Red days',v.filter(x=>x<0).length,'l')}${c('Avg day',usd(tot/ds.length),tot>=0?'w':'l')}${c('Best day',usd(Math.max(...v)),'w')}${c('Worst day',usd(Math.min(...v)),'l')}</div>`};
/* ===== TRADER SCORE (Dashboard): six factors, 0-100 each ===== */
const SC_W={cons:20,pf:20,wr:10,freq:10,tilt:20,give:20},scC=v=>v>=70?'#26a69a':v>=45?'#ffb74d':'#ef5350',scG=v=>v>=80?'A':v>=65?'B':v>=50?'C':v>=35?'D':'F',scK=(v,lo,hi)=>Math.max(0,Math.min(1,(v-lo)/(hi-lo)));
function scoreCalc(a){const n=a.length;if(n<20)return null;const by={};a.forEach(t=>{(by[t.day]??=[]).push(t)});const dk=Object.keys(by).sort();if(dk.length<3)return null;
 const P=a.map(net),sm=x=>x.reduce((p,q)=>p+q,0),W=P.filter(x=>x>0),Lo=P.filter(x=>x<0),gw=sm(W),gl=sm(Lo),tot=sm(P),pf=Lo.length?gw/-gl:null,wr=W.length/n,aW=W.length?gw/W.length:0,aL=Lo.length?-gl/Lo.length:0,I=[];
 // 1 consistency
 const dn=dk.map(d=>sm(by[d].map(net))),gd=dn.filter(x=>x>0).length,best=Math.max(...dn),bs=tot>0?best/tot:1,A1=scK(gd/dk.length,.35,.65),B1=tot>0?scK(bs,.6,.2):0;
 I.push({k:'cons',name:'Consistency',score:Math.round(100*(.5*A1+.5*B1)),val:pc0(gd/dk.length)+' green days',det:`Best day is ${tot>0?pc0(bs)+' of your total profit':'bigger than your whole result (you are not net positive)'}. Steady traders keep this under about 40%, with most days green.`,tip:'Spread profit over more days: when a day is already good, cut size or stop instead of pushing for a record.'});
 // 2 profit factor
 I.push({k:'pf',name:'Profit factor',score:pf==null?(gw>0?100:0):Math.round(100*scK(pf,.8,2)),val:pf==null?(gw>0?'no losing trades':'-'):pf.toFixed(2),det:`$${gw.toFixed(0)} won against $${(-gl).toFixed(0)} lost. Average win $${aW.toFixed(0)}, average loss $${aL.toFixed(0)}. Above 1.0 you make money, 2.0 or more is excellent.`,tip:'Your losers are too big compared with your winners: cut losing trades earlier or hold winners longer.'});
 // 3 win rate
 const be=aW+aL>0?aL/(aW+aL):.5;
 I.push({k:'wr',name:'Win rate',score:Math.round(100*scK(wr,.35,.65)),val:pc0(wr),det:`${W.length} winners, ${Lo.length} losers out of ${n} trades. With your average win and loss you need about ${pc0(be)} to break even.`,tip:'Take fewer, cleaner setups. Skip trades that are not your best pattern.'});
 // 4 trade frequency
 const cnt=dk.map(d=>by[d].length),med=hbMed(cnt),lim=Math.max(med*1.5,med+5),od=dk.filter(d=>by[d].length>lim),odNet=sm(od.map(d=>sm(by[d].map(net)))),shr=od.length/dk.length;
 I.push({k:'freq',name:'Trade frequency',score:Math.round(100*(1-scK(shr,0,.25))),val:(n/dk.length).toFixed(1)+' trades/day',det:`Typical day: ${med.toFixed(0)} trades, busiest: ${Math.max(...cnt)}. ${od.length} of ${dk.length} days went above ${Math.ceil(lim)} trades (overtrading)${od.length?', and those days made $'+odNet.toFixed(0):''}.`,tip:`Set a daily trade limit of about ${Math.ceil(lim)} and stop when you reach it.`});
 // 5 tilt (size up after a loss, rushing back in)
 let tilt=null;try{const H=hbAnalyse(a,HB.P);if(H.H1.nL>=10)tilt={nL:H.H1.nL,up:H.H1.upL,fast:H.H5.fL}}catch(e){}
 I.push(tilt?{k:'tilt',name:'Tilt control',score:Math.round(100*(.5*(1-scK(tilt.up,0,.3))+.5*(1-scK(tilt.fast,0,.7)))),val:pc0(tilt.up)+' bigger after loss',det:`After a loss, ${pc0(tilt.up)} of your next trades were ${HB.P.up}x bigger or more, and ${pc0(tilt.fast)} were taken within 2 minutes. Out of ${tilt.nL} trades that followed a loss. Calm traders keep the same size and take a breath.`,tip:'After a loss keep the same size and wait a few minutes before the next trade. Never size up to win it back.'}:{k:'tilt',name:'Tilt control',score:null,val:'-',det:'Needs at least 10 trades that came right after a loss.',tip:''});
 // 6 giving back profit
 let pkT=0,gbT=0,nPk=0,nGb=0,nRed=0;dk.forEach(d=>{let c=0,pk=0;by[d].slice().sort((x,y)=>x.xt-y.xt).forEach(t=>{c+=net(t);if(c>pk)pk=c});if(pk>0){nPk++;pkT+=pk;const g=pk-c;gbT+=Math.min(g,pk);if(g>pk*.5)nGb++;if(c<0)nRed++}});
 const gr=pkT>0?gbT/pkT:0;
 I.push(nPk>=3?{k:'give',name:'Keeping profits',score:Math.round(100*(1-scK(gr,0,.8))),val:pc0(gr)+' given back',det:`On ${nPk} days you were in profit at some point. You handed back ${pc0(gr)} of those peak profits; ${nGb} days lost more than half of the peak and ${nRed} ended red after being green.`,tip:'Set a give-back rule: when you lose about a third of the day\'s peak profit, stop for the day.'}:{k:'give',name:'Keeping profits',score:null,val:'-',det:'Needs at least 3 days that were in profit at some point.',tip:''});
 let ws=0,tw=0;I.forEach(x=>{x.w=SC_W[x.k];if(x.score!=null){ws+=x.score*x.w;tw+=x.w}});const total=Math.round(ws/tw),low=I.filter(x=>x.score!=null).sort((x,y)=>x.score-y.score)[0];
 return{I,total,grade:scG(total),low,n,days:dk.length}}
const pc0=x=>Math.round(x*100)+'%';
function scoreHtml(a){const S=scoreCalc(a);if(!S)return '<div class="cd2" style="margin-bottom:14px"><h3>Trader score</h3><div class="mu">The score needs at least 20 trades over 3 different days in the chosen range.</div></div>';
 const C=2*Math.PI*52,col=scC(S.total),ring=`<svg width="130" height="130" viewBox="0 0 130 130"><circle cx="65" cy="65" r="52" fill="none" stroke="#1c2230" stroke-width="11"/><circle cx="65" cy="65" r="52" fill="none" stroke="${col}" stroke-width="11" stroke-linecap="round" stroke-dasharray="${(S.total/100*C).toFixed(1)} ${C.toFixed(1)}" transform="rotate(-90 65 65)"/><text x="65" y="64" text-anchor="middle" font-size="34" font-weight="700" fill="${col}">${S.total}</text><text x="65" y="86" text-anchor="middle" font-size="13" fill="#9aa3b8">Grade ${S.grade}</text></svg>`,
 tile=x=>{const c=x.score==null?'#6b7389':scC(x.score);return `<div style="background:#12151c;border:1px solid #1c2230;border-radius:10px;padding:12px 14px"><div style="display:flex;justify-content:space-between;align-items:baseline"><b>${x.name}</b><span style="font-size:22px;font-weight:700;color:${c}">${x.score==null?'-':x.score}</span></div><div class="hb" style="margin:8px 0 6px"><span style="width:${x.score==null?0:x.score}%;background:${c}"></span></div><div style="font-size:13px"><b>${esc(x.val)}</b> <span class="mu">(weight ${x.w}%)</span></div><div class="mu" style="font-size:12px;line-height:1.55;margin-top:4px">${esc(x.det)}</div></div>`};
 return `<div class="cd2" style="margin-bottom:14px"><h3>Trader score <span class="mu">(follows the range chosen above: ${S.n} trades, ${S.days} days)</span></h3><div style="display:flex;gap:22px;flex-wrap:wrap;align-items:flex-start"><div style="flex:0 0 190px;text-align:center">${ring}${S.low&&S.low.tip?`<div style="font-size:12px;line-height:1.55;margin-top:8px;text-align:left"><b style="color:${scC(S.low.score)}">Work on first: ${S.low.name}.</b><br><span class="mu">${esc(S.low.tip)}</span></div>`:''}</div><div style="flex:1 1 560px;display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:12px">${S.I.map(tile).join('')}</div></div><details style="margin-top:12px"><summary class="mu" style="cursor:pointer">How the score is worked out</summary><div class="mu" style="line-height:1.8;margin-top:8px;font-size:12.5px">Each factor is turned into 0 to 100 and the total is a weighted average (factors without enough data are left out). <b>Consistency (20%)</b>: half from the share of green days (35% scores 0, 65% scores 100) and half from how much of your profit came from your single best day (60% or more scores 0, 20% or less scores 100). <b>Profit factor (20%)</b>: 0.8 scores 0, 2.0 scores 100. <b>Win rate (10%)</b>: 35% scores 0, 65% scores 100. <b>Trade frequency (10%)</b>: the share of days with far more trades than your usual (over 1.5 times your typical day, at least 5 more); 25% of days or more scores 0. <b>Tilt control (20%)</b>: half from how often a trade after a loss was much bigger, half from how often you re-entered within 2 minutes of a loss. <b>Keeping profits (20%)</b>: how much of each day's peak profit you gave back by the close; 80% given back scores 0. Grades: A 80+, B 65+, C 50+, D 35+, F below. The size-up level for tilt follows your setting in the Habits tab.</div></details></div>`}
function renderDash(quiet){const box=$('dash');
 if(!trades.length){box.innerHTML='<div class="cd2" style="text-align:center;padding:64px 20px"><div style="font-size:22px;font-weight:700;margin-bottom:10px">Welcome to your trading journal</div><div class="mu" style="font-size:14px;line-height:1.8">Click <b>Upload CSV</b> in the top right to load your trade report,<br>or open one from <b>Saved logs</b>.<br>Your dashboard, daily log and charts will appear here.</div></div>';return}
 const a=dashData(),n=a.length,fa=view().length,rch=[['all','All time'],['5','Last 5 days'],['10','Last 10 days'],['20','Last 20 days']].map(([v,l])=>`<span class="chip ${String(dashRange)==v?'on':''}" onclick="dashSet('${v}')">${l}</span>`).join('');
 if(!n){box.innerHTML=`<div class="dh2"><h2 style="margin:0">Dashboard</h2><div style="display:flex;gap:8px">${rch}</div></div><div class="note2">No trades match the current filters. <button onclick="flt={res:'all',side:'all',day:'all',time:'all',size:'all',sort:'t'};renderList();renderDash()">Reset filters</button></div>`;return}
 const P=a.map(net),sm=x=>x.reduce((p,q)=>p+q,0),W=P.filter(x=>x>0),Lo=P.filter(x=>x<0),be=n-W.length-Lo.length,gw=sm(W),gl=sm(Lo),aW=W.length?gw/W.length:0,aL=Lo.length?gl/Lo.length:0,pf=Lo.length?gw/-gl:null,tot=sm(P),by={};
 a.forEach(t=>{const o=by[t.day]??={n:0,w:0,s:0};o.n++;o.s+=net(t);if(net(t)>0)o.w++});const dk=Object.keys(by).sort(),gd=dk.filter(k=>by[k].s>0).length,rd=dk.filter(k=>by[k].s<0).length,ratio=aL<0&&aW>0?aW/-aL:null,mxA=Math.max(aW,-aL,1),
  cu=(to,f,txt,cls)=>`<div class="kv ${cls||''} cu" data-to="${to}" data-f="${f}">${txt}</div>`,pc=x=>(x*100).toFixed(0)+'%',
  K=`<div class="kg"><div class="kp"><div><div class="kl">Net P&amp;L</div>${cu(tot,'usd',usd(tot),tot>=0?'w':'l')}<div class="ks">${n} trades | ${dk.length} days</div></div></div>
  <div class="kp"><div><div class="kl">Trade win %</div>${cu(W.length/n*100,'pct',pc(W.length/n))}<div class="ks"><span class="w">${W.length}W</span> / <span class="l">${Lo.length}L</span>${be?` / ${be} BE`:''}</div></div>${ringSvg([[W.length,'#26a69a'],[be,'#6b7389'],[Lo.length,'#ef5350']],84)}</div>
  <div class="kp"><div><div class="kl">Profit factor</div>${pf==null?`<div class="kv">${gw>0?'&infin;':'-'}</div>`:cu(pf,'x',pf.toFixed(2),pf>=1?'w':'l')}<div class="ks">${usd(gw)} won / ${usd(gl)} lost</div></div>${ringSvg([[gw,'#26a69a'],[-gl,'#ef5350']],84)}</div>
  <div class="kp"><div><div class="kl">Day win %</div>${cu(gd/dk.length*100,'pct',pc(gd/dk.length))}<div class="ks"><span class="w">${gd} green</span> / <span class="l">${rd} red</span> days</div></div>${ringSvg([[gd,'#26a69a'],[dk.length-gd-rd,'#6b7389'],[rd,'#ef5350']],84)}</div>
  <div class="kp" style="display:block"><div class="kl">Avg win / avg loss</div>${ratio==null?'<div class="kv">-</div>':cu(ratio,'x',ratio.toFixed(2),ratio>=1?'w':'l')}<div style="margin:8px 0 6px"><div class="hb"><span style="width:${aW/mxA*100}%;background:#26a69a"></span></div><div class="hb"><span style="width:${-aL/mxA*100}%;background:#ef5350"></span></div></div><div class="ks"><span class="w">${usd(aW)}</span> / <span class="l">${usd(aL)}</span></div></div></div>`,
  S_=sessData(a),sessRows=SBD.slice().sort((p,q)=>p[1]-q[1]).map(([nm])=>{const q=S_[nm],mx=Math.max(1,...TB.map(b=>Math.abs(S_[b].s)));return `<div style="display:flex;align-items:center;gap:10px;padding:7px 0;border-top:1px solid #1c2230;font-size:13px"><span style="width:128px">${nm}</span><span class="mu" style="width:68px">${q.n} trades</span><span class="mu" style="width:56px">${q.n?pc(q.w/q.n):'-'}</span><span style="flex:1"><span class="hb" style="margin:0"><span style="width:${Math.abs(q.s)/mx*100}%;background:${q.s>=0?'#26a69a':'#ef5350'}"></span></span></span><b class="${q.s>=0?'w':'l'}" style="width:84px;text-align:right">${usd(q.s)}</b></div>`}).join(''),
  ld=dk[dk.length-1],rv=reviews[ld],fails=rv?rv.checks.filter(c=>!c.ok):[],
  rec=a.slice(-8).reverse().map(t=>`<tr class="cl" onclick="show(${trades.indexOf(t)})"><td>${fmt(t.xt)}</td><td><span class="chip">${t.long?'LONG':'SHORT'}</span></td><td>${t.size||1}</td><td class="${net(t)>=0?'w':'l'}"><b>${usd(net(t))}</b></td></tr>`).join('');
 box.innerHTML=`<div class="dh2"><div><h2 style="margin:0">Dashboard</h2><div class="mu" style="margin-top:4px">${csvName} | ${dk.length} trading days | ${n} trades</div></div><div style="display:flex;gap:8px;flex-wrap:wrap">${rch}</div></div>
 ${fa!=trades.length?`<div class="note2">Trade filters are active (${fa} of ${trades.length} trades included). <button onclick="flt={res:'all',side:'all',day:'all',time:'all',size:'all',sort:'t'};renderList();renderDash()">Reset filters</button></div>`:''}${K}${scoreHtml(a)}
 <div class="gc"><div class="cd2"><h3>Cumulative P&amp;L <span class="mu">(hover for details)</span></h3><div class="eqw">${eqSvg(a)}<div id="eqt" class="tip"></div></div></div><div class="cd2"><h3>Daily net P&amp;L <span class="mu">(click a bar to open that day)</span></h3>${barsSvg(dk,by)}</div></div>
 <div style="margin-bottom:14px">${calHtml(by,'openDayLog')}</div>
 <div class="g3"><div class="cd2"><h3>By session <span class="mu">(New York time)</span></h3>${sessRows}</div>
 <div class="cd2"><h3>Latest day: ${dshort(ld)}</h3>${rv?`<div style="font-size:22px;font-weight:700" class="${rv.net>=0?'w':'l'}">${usd(rv.net)}</div><div class="mu" style="margin:4px 0 8px">${rv.n} trades | discipline checks ${rv.checks.filter(c=>c.ok).length} of ${rv.checks.length} passed</div>${fails.slice(0,3).map(c=>`<div style="font-size:13px;padding:4px 0"><b class="l">CHECK</b> ${esc(c.label)}</div>`).join('')||'<div class="w" style="font-size:13px">All checks passed</div>'}`:'<div class="mu">The daily log is still being built...</div>'}<div style="margin-top:12px"><button onclick="openDayLog('${ld}')">Open daily log</button></div></div>
 <div class="cd2"><h3>Recent trades</h3><table class="rt"><tr><th>When (${$('disptz').value=='Asia/Kolkata'?'IST':$('disptz').value.split('/').pop()})</th><th>Side</th><th>Size</th><th>Net</th></tr>${rec}</table></div></div>`;animateDash(quiet)}
let scSel={d:'all',r:'auto',l:'stack',dot:true};
const SBD=[['Overnight / Asia / London',0,930],['NY open',930,1020],['Midday',1020,1200],['NY afternoon',1200,1380]];
function sessData(a){const o={};TB.forEach(b=>o[b]={n:0,w:0,sw:0,sl:0,s:0,z:0});a.forEach(t=>{const x=o[bucket(t)],v=net(t);x.n++;x.s+=v;x.z+=(+t.size||1);if(v>0){x.w++;x.sw+=v}else if(v<0)x.sl+=v});return o}
const pfS=x=>x.sl<0?(x.sw/-x.sl).toFixed(2):(x.sw>0?'inf':'-');
function etPos(sec){const o=off('America/New_York',sec*1000),d=new Date((sec+o)*1000),m=d.getUTCHours()*60+d.getUTCMinutes()+d.getUTCSeconds()/60;return m>=1080?m-1080:m>=1020?1380:m+360}
function renderSession(){const box=$('scbox');if(!box)return;const dsel=$('scd').value||'all',rg=$('scr').value||'auto',lay=$('scl').value||'stack',dots=$('scdot').checked!==false;scSel={d:dsel,r:rg,l:lay,dot:dots};
 let a=view().map(i=>trades[i]);if(dsel!='all')a=a.filter(t=>t.day==dsel);
 box.innerHTML=sessionSvg(a,{rg,lay,dots,dsel,win:$('scwin').checked!==false})}
const WINLEN=()=>+(($('winlen')||{}).value||150)||150;
function inWin(t){const ms=t.et*1000,no=off('America/New_York',ms),d=new Date((t.et+no)*1000),m=d.getUTCHours()*60+d.getUTCMinutes(),ls=480-(off('Europe/London',ms)-no)/60,L=WINLEN();return m>=ls&&m<ls+L?'L':m>=570&&m<570+L?'N':''}
function winLenChange(v){try{localStorage.winlen=v}catch(e){}if(curView=='daily')renderJournal();else if(curView=='summary')showSummary()}
function sessionSvg(a,{rg,lay,dots,dsel,cmpct,win}){
 if(!a.length)return '<div class="mu" style="padding:12px">No trades for this selection.</div>';
 const dsp=$('disptz').value,tzn=dsp=='Asia/Kolkata'?'IST':dsp.split('/').pop(),rowsT=[...new Map(a.map(t=>{const ms=t.et*1000,no=off('America/New_York',ms);return [no,Math.round((off(dsp,ms)-no)/60)]})).entries()].sort((p,q)=>q[0]-p[0]),xr=16*(rowsT.length-1);
 const nd=new Set(a.map(t=>t.day)).size,ps=a.flatMap(t=>[etPos(t.et),etPos(t.xt)]);let T0=0,T1=1380;
 if(rg=='us')T0=930;else if(rg=='auto'){T0=Math.max(0,Math.floor((Math.min(...ps)-20)/30)*30);T1=Math.min(1380,Math.ceil((Math.max(...ps)+20)/30)*30);if(T1-T0<120){T1=Math.min(1380,T0+120);T0=Math.max(0,T1-120)}}
 const stk=lay=='stack',W=1100,L=72,R=stk?24:64,PW=W-L-R,TP=56+(win?24:0),PH=stk?(cmpct?190:240):300,SH=stk?(cmpct?80:110):PH,py0=TP,sy0=stk?TP+PH+34:TP,bot=sy0+SH,H=bot+150+xr+(win?52:0),f=n=>n.toFixed(1),X=p=>L+(Math.min(Math.max(p,T0),T1)-T0)/(T1-T0)*PW,ev=[],sev=[];
 a.forEach(t=>{const z=(+t.size||1)/nd;ev.push([etPos(t.xt),net(t),t]);sev.push([etPos(t.et),z],[etPos(t.xt),-z])});ev.sort((p,q)=>p[0]-q[0]);sev.sort((p,q)=>p[0]-q[0]);
 const steps=E=>{let v=0;const pts=[];for(const e of E){v+=e[1];if(e[0]<T0){pts.length=0;pts.push([T0,v])}else{if(!pts.length)pts.push([T0,0]);pts.push([e[0],v])}}if(!pts.length)pts.push([T0,0]);return pts},
  cp=steps(ev),sp=steps(sev),vals=cp.map(p=>p[1]).concat(0),mn0=Math.min(...vals),mx0=Math.max(...vals),rg_=(mx0-mn0||1),mn=mn0-rg_*.08,mx=mx0+rg_*.28,
  Y=v=>py0+PH-(v-mn)/(mx-mn)*PH,mz=Math.max(1,...sp.map(p=>p[1]))*1.12,Z=v=>sy0+SH-v/mz*SH,
  path=(pts,F)=>{let d=`M${f(X(T0))},${f(F(pts[0][1]))}`;for(let i=1;i<pts.length;i++)d+=`H${f(X(pts[i][0]))}V${f(F(pts[i][1]))}`;return d+`H${f(X(T1))}`},
  D=sessData(a),col=x=>x.n?(x.s>0?'38,166,154':'239,83,80'):'120,130,150',m0=v=>(v<0?'-':'')+'$'+Math.abs(Math.round(v)),
  tx=(x,y,t,o='')=>`<text x="${f(x)}" y="${f(y)}" ${/font-size=/.test(o)?'':'font-size="12"'} ${/fill=/.test(o)?'':'fill="#c3cada"'} ${o}>${t}</text>`,hl=(y,c)=>`<line x1="${L}" x2="${L+PW}" y1="${f(y)}" y2="${f(y)}" stroke="${c}"/>`;
 let g=`<rect width="${W}" height="${H}" fill="#0f1115"/>`;
 SBD.forEach(([nm,s0,e0])=>{if(e0<=T0||s0>=T1)return;const x0=X(s0),x1=X(e0),w=x1-x0,q=D[nm],wr=q.n?(q.w/q.n*100).toFixed(0)+'%':'-',lines=[];
  if(w>=60)lines.push(nm.length*6.6>w-8?nm.split(' ')[0]:nm);if(w>=150)lines.push(`WR ${wr} | PF ${pfS(q)}`);
  g+=`<rect x="${f(x0)}" y="${py0}" width="${f(w)}" height="${bot-py0}" fill="rgba(${col(q)},${q.n?.07:.03})"><title>${nm}: ${q.n} trades | win rate ${wr} | profit factor ${pfS(q)} | net ${usd(q.s)}</title></rect><rect x="${f(x0)}" y="${py0}" width="${f(w)}" height="4" fill="rgba(${col(q)},.9)"/><line x1="${f(x0)}" x2="${f(x0)}" y1="${py0}" y2="${bot}" stroke="#2a3142" stroke-dasharray="2 4"/>`+lines.map((t,i)=>tx(x0+6,py0+20+i*15,t,'fill="#e6e9f2"')).join('')});
 if(win){const WL=WINLEN(),ms0=a[0].et*1000,no0=off('America/New_York',ms0),dl0=(off('Europe/London',ms0)-no0)/60,dm0=(off(dsp,ms0)-no0)/60,pp=m=>m>=1080?m-1080:m<1020?m+360:1380,hh_=WL/60;
  [{k:'London',c:'#b388ff',s:480-dl0,lab:'London +'+hh_+'h',loc:[480,480+WL]},{k:'New York',c:'#4c8dff',s:570,lab:'NY +'+hh_+'h',loc:null}].forEach(w=>{const p0=pp(w.s),p1=p0+WL;if(p1<=T0||p0>=T1)return;const x0=X(p0),x1=X(p1),bw_=x1-x0,
   tip=`${w.k} window: ${w.loc?hm(w.loc[0])+'-'+hm(w.loc[1])+' London time = ':''}${hm(w.s)}-${hm(w.s+WL)} New York time = ${hm(w.s+dm0)}-${hm(w.s+WL+dm0)} ${tzn}`;
   g+=`<rect x="${f(x0)}" y="${py0}" width="${f(bw_)}" height="${bot-py0}" fill="${w.c}" fill-opacity=".13"><title>${tip}</title></rect><line x1="${f(x0)}" x2="${f(x0)}" y1="${py0-34}" y2="${bot}" stroke="${w.c}" stroke-dasharray="5 3"/><line x1="${f(x1)}" x2="${f(x1)}" y1="${py0-34}" y2="${bot}" stroke="${w.c}" stroke-dasharray="5 3"/>
   <rect x="${f(x0)}" y="${py0-34}" width="${f(bw_)}" height="17" fill="${w.c}" fill-opacity=".9"><title>${tip}</title></rect>`+(bw_>=64?`<text x="${f(x0+6)}" y="${py0-21}" font-size="11" font-weight="bold" fill="#0b0d11">${w.lab}</text>`:'')})}
 {const raw=(mx-mn)/5,mag=10**Math.floor(Math.log10(raw)),stp=[1,2,5,10].map(q=>q*mag).find(q=>q>=raw);for(let v=Math.ceil(mn/stp)*stp;v<=mx+1e-9;v+=stp)g+=hl(Y(v),'#1c2230')+tx(L-8,Y(v)+4,m0(v),'text-anchor="end"')}
 const zs=Math.max(1,Math.ceil(mz/(stk?3:5)));for(let z=0;z<=mz;z+=zs)g+=(stk?hl(Z(z),'#1c2230'):'')+tx(stk?L-8:L+PW+8,Z(z)+4,z,stk?'text-anchor="end" fill="#ffb74d"':'fill="#ffb74d"');
 if(mn<0&&mx>0)g+=`<line x1="${L}" x2="${L+PW}" y1="${f(Y(0))}" y2="${f(Y(0))}" stroke="#6b7389" stroke-dasharray="4 4"/>`;
 if(stk)g+=hl(py0+PH,'#2a3142')+hl(sy0+SH,'#2a3142');
 g+=`<path d="${path(sp,Z)}V${f(Z(0))}H${f(X(T0))}Z" fill="rgba(255,183,77,.2)" stroke="none"/><path d="${path(sp,Z)}" fill="none" stroke="#ffb74d" stroke-width="1.8"/><path d="${path(cp,Y)}" fill="none" stroke="#e6e9f2" stroke-width="2.4"/>`;
 if(dots){let cum=0;const r=a.length>40?2.6:3.4;for(const e of ev){cum+=e[1];if(e[0]<T0)continue;g+=`<circle cx="${f(X(e[0]))}" cy="${f(Y(cum))}" r="${r}" fill="${e[1]>0?'#26a69a':'#ef5350'}" stroke="#0f1115" stroke-width=".8"><title>${fmt(e[2].xt)} | ${e[2].long?'LONG':'SHORT'} x${e[2].size||1} | ${usd(e[1])}</title></circle>`}}
 const hh=m=>{m=((m%1440)+1440)%1440;return String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0')},
  sp_=T1-T0,tstep=sp_<=240?30:sp_<=600?60:120;
 for(let p=Math.ceil(T0/tstep)*tstep;p<=T1;p+=tstep){const nyMin=(1080+p)%1440;g+=`<line x1="${f(X(p))}" x2="${f(X(p))}" y1="${bot}" y2="${bot+5}" stroke="#6b7389"/>`+tx(X(p),bot+20,hh(nyMin),'text-anchor="middle"')+rowsT.map(([no,dm],i)=>tx(X(p),bot+36+16*i,hh(nyMin+dm),'text-anchor="middle" fill="#8b93a7"')).join('')}
 g+=tx(6,bot+20,'NY')+rowsT.map(([no],i)=>tx(6,bot+36+16*i,`${tzn} (${no==-14400?'EDT':no==-18000?'EST':'NY'})`,'fill="#8b93a7" font-size="10"')).join('');
 g+=tx(L,22,`<tspan font-weight="bold" font-size="15" fill="#fff">Cumulative P&amp;L and position size by time of day</tspan>  ${dsel=='all'?nd+' day'+(nd>1?'s':'')+' (P&amp;L summed, size averaged per day)':dlab(dsel)}`);
 if(stk)g+=tx(L,py0-8,'Cumulative P&amp;L ($)','fill="#aab2c5" font-size="11"')+tx(L,sy0-8,'Position size (contracts)','fill="#ffb74d" font-size="11"');
 else g+=`<line x1="${L}" x2="${L+24}" y1="38" y2="38" stroke="#e6e9f2" stroke-width="2.4"/>`+tx(L+30,42,'P&amp;L ($, left axis)')+`<line x1="${L+170}" x2="${L+194}" y1="38" y2="38" stroke="#ffb74d" stroke-width="2"/>`+tx(L+200,42,'Position size (contracts, right axis)','fill="#ffb74d"');
 const cw=(W-40)/4,ly=bot+62+xr;
 SBD.slice().sort((p,q)=>p[1]-q[1]).forEach(([nm],i)=>{const q=D[nm],x0=20+i*cw,wr=q.n?(q.w/q.n*100).toFixed(0)+'%':'-';
  g+=`<rect x="${f(x0)}" y="${ly}" width="12" height="12" fill="rgba(${col(q)},.75)"/>`+tx(x0+18,ly+11,nm,'font-weight="bold" fill="#fff"')+tx(x0,ly+34,`Win rate ${wr} | Profit factor ${pfS(q)}`)+tx(x0,ly+52,`Net ${usd(q.s)} | ${q.n} trade${q.n==1?'':'s'}`)+tx(x0,ly+70,`Avg size ${q.n?(q.z/q.n).toFixed(1):'-'} contracts`,'fill="#8b93a7"')});
 if(win){const WL=WINLEN(),ms0=a[0].et*1000,no0=off('America/New_York',ms0),dl0=(off('Europe/London',ms0)-no0)/60,dm0=(off(dsp,ms0)-no0)/60,c3={L:{n:0,w:0,s:0},N:{n:0,w:0,s:0},O:{n:0,w:0,s:0}};
  a.forEach(t=>{const k=inWin(t)||'O',v=net(t);c3[k].n++;c3[k].s+=v;if(v>0)c3[k].w++});const w3=(W-40)/3,y3=ly+96;
  [['L','#b388ff','London +'+WL/60+'h ('+hm(480)+'-'+hm(480+WL)+' London = '+hm(480-dl0+dm0)+'-'+hm(480+WL-dl0+dm0)+' '+tzn+')'],['N','#4c8dff','NY +'+WL/60+'h (09:30-'+hm(570+WL)+' NY = '+hm(570+dm0)+'-'+hm(570+WL+dm0)+' '+tzn+')'],['O','#6b7389','Outside both windows']].forEach(([k,c,l],i)=>{const q=c3[k],x0=20+i*w3;
   g+=`<rect x="${f(x0)}" y="${y3-11}" width="12" height="12" fill="${c}"/>`+tx(x0+18,y3,l,'font-weight="bold" fill="#fff"')+tx(x0,y3+20,`${q.n} trade${q.n==1?'':'s'} | win rate ${q.n?(q.w/q.n*100).toFixed(0)+'%':'-'} | net ${usd(q.s)}`,q.s<0?'fill="#ef5350"':q.s>0?'fill="#26a69a"':'')})}
 return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${H}\" width="100%" font-family="Segoe UI,Arial,sans-serif" data-w="${W}" data-h="${H}">${g}</svg>`}
function scPng(){const svg=$('scbox').querySelector('svg');if(!svg)return;const w=+svg.dataset.w*2,h=+svg.dataset.h*2,cl=svg.cloneNode(true);cl.setAttribute('width',w);cl.setAttribute('height',h);
 const img=new Image();img.onload=()=>{const c=document.createElement('canvas');c.width=w;c.height=h;c.getContext('2d').drawImage(img,0,0,w,h);nS=nR=0;save('session_chart.png',c.toDataURL('image/png')).then(()=>st('Saved'+(nR?' (replaced old file)':'')+': '+lastFile)).catch(e=>st(e.message,1))};
 img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(new XMLSerializer().serializeToString(cl))}
function calHtml(bd,fn){fn=fn||'gotoDay';const ks=Object.keys(bd).sort();if(!ks.length)return'';const mx=Math.max(1,...ks.map(k=>Math.abs(bd[k].s))),p2=n=>String(n).padStart(2,'0'),mon=[...new Set(ks.map(k=>k.slice(0,7)))],MN=['January','February','March','April','May','June','July','August','September','October','November','December'];
 return '<div class="c2" style="margin-bottom:12px"><div class="mu">Calendar (click a day to open its '+(fn=='gotoDay'?'trades':'daily log')+')</div>'+mon.map(m=>{const [Y,M]=m.split('-').map(Number),dim=new Date(Date.UTC(Y,M,0)).getUTCDate(),lead=(new Date(Date.UTC(Y,M-1,1)).getUTCDay()+6)%7,cells=Array(lead).fill(null);
  for(let d=1;d<=dim;d++)cells.push(d);while(cells.length%7)cells.push(null);let mt=0;ks.filter(k=>k.startsWith(m)).forEach(k=>mt+=bd[k].s);
  let h=`<div style="margin:12px 0 6px"><b>${MN[M-1]} ${Y}</b> <span class="${mt>=0?'w':'l'}" style="margin-left:10px">${usd(mt)}</span></div><div style="overflow-x:auto"><div class="cal">`+['Mon','Tue','Wed','Thu','Fri','Sat','Sun','Week'].map(x=>`<div class="ch">${x}</div>`).join('');
  const nw=cells.length/7,hasW=w=>cells.slice(w*7,w*7+7).some(d=>d&&bd[m+'-'+p2(d)]);let w0=0,w1=nw-1;while(w0<w1&&!hasW(w0))w0++;while(w1>w0&&!hasW(w1))w1--;
  for(let i=w0*7;i<(w1+1)*7;i+=7){let wt=0,wn=0;
   for(let j=0;j<7;j++){const d=cells[i+j];if(!d){h+='<div class="cd" style="opacity:.35"></div>';continue}const k=m+'-'+p2(d),o=bd[k];
    if(o){wt+=o.s;wn+=o.n;const a=(.18+.5*Math.abs(o.s)/mx).toFixed(2);h+=`<div class="cd has" onclick="${fn}('${k}')" style="background:${o.s>=0?`rgba(38,166,154,${a})`:`rgba(239,83,80,${a})`}"><span class="dn">${d}</span><b>${usd(o.s)}</b>${o.n} trade${o.n>1?'s':''} | ${(o.w/o.n*100).toFixed(0)}% win</div>`}
    else h+=`<div class="cd"><span class="dn">${d}</span></div>`}
   h+=`<div class="cd" style="background:#141a26">${wn?`<b class="${wt>=0?'w':'l'}">${usd(wt)}</b>${wn} trades`:''}</div>`}
  return h+'</div></div>'}).join('')+'</div>'}
function sizeHtml(S){const sz=Object.keys(S.bySize).map(Number).sort((a,b)=>a-b);if(!sz.length)return'';const pc=x=>(x*100).toFixed(0)+'%',mxS=Math.max(1,...Object.values(S.byHS).map(o=>Math.abs(o.s))),
 tint=s=>{const a=(.15+.5*Math.min(1,Math.abs(s)/mxS)).toFixed(2);return s>=0?`rgba(38,166,154,${a})`:`rgba(239,83,80,${a})`},
 rows=sz.map(z=>{const o=S.bySize[z];return `<tr><td>${z} contract${z>1?'s':''}</td><td>${o.n}</td><td>${pc(o.w/o.n)}</td><td class="w">${usd(o.w?o.sw/o.w:0)}</td><td class="l">${usd(o.l?o.sl/o.l:0)}</td><td>${usd(o.s/o.n)}</td><td>${usd(o.s/o.n/z)}</td><td><b class="${o.s>=0?'w':'l'}">${usd(o.s)}</b></td></tr>`}).join(''),
 hrs=[...new Set(Object.keys(S.byHS).map(k=>+k.split('|')[0]))].sort((a,b)=>a-b),
 mat=hrs.map(h=>{let tn=0,ts=0;const c=sz.map(z=>{const o=S.byHS[h+'|'+z];if(!o)return'<td></td>';tn+=o.n;ts+=o.s;return `<td style="background:${tint(o.s)}"><b>${usd(o.s)}</b><br><span class="mu">${o.n} trade${o.n>1?'s':''}</span></td>`}).join('');return `<tr><td>${String(h).padStart(2,'0')}:00</td>${c}<td><b class="${ts>=0?'w':'l'}">${usd(ts)}</b><br><span class="mu">${tn} trades</span></td></tr>`}).join('');
 return `<div class="c2" style="padding:0;margin-top:12px;overflow-x:auto"><div class="mu" style="padding:10px 12px">Position size vs profit (use the Size filter on the left to look at one size)</div><table class="tb"><tr><th>Size</th><th>Trades</th><th>Win rate</th><th>Avg win</th><th>Avg loss</th><th>Avg $/trade</th><th>$/trade per contract</th><th>Net</th></tr>${rows}</table></div>
 <div class="c2" style="padding:0;margin-top:12px;overflow-x:auto"><div class="mu" style="padding:10px 12px">Entry hour (New York time) by position size: net profit and number of trades</div><table class="tb"><tr><th>Hour</th>${sz.map(z=>`<th>${z} contract${z>1?'s':''}</th>`).join('')}<th>Total</th></tr>${mat}</table></div>`}
function showSummary(){sumOn=true;syncNote();const v=view(),S=stats(v),pc=x=>(x*100).toFixed(0)+'%',D=Object.entries(S.byDay).sort(),bs=D.slice().sort((a,b)=>b[1].s-a[1].s),
 mx=Math.max(1,...D.map(x=>Math.abs(x[1].s)),...Object.values(S.byT).map(x=>Math.abs(x.s))),card=(a,b,c)=>`<div class="c2"><span class="mu">${a}</span><b class="${c||''}" style="font-size:22px">${b}</b></div>`,
 row=(lab,o,ck)=>`<div class="sr" ${ck?`onclick="${ck}"`:''}><span style="width:150px">${lab}</span><span class="mu" style="width:80px">${o.n} trades</span><span class="mu" style="width:80px">Win ${pc(o.w/o.n)}</span><span style="flex:1"><span style="display:block;height:12px;width:${Math.abs(o.s)/mx*100}%;background:${o.s>=0?'#26a69a':'#ef5350'};border-radius:3px"></span></span><b class="${o.s>=0?'w':'l'}" style="width:100px;text-align:right">${usd(o.s)}</b></div>`;
 setView('summary');
 $('sum').innerHTML=`<h2 style="margin:0">Summary</h2><div class="mu">${S.n} trades currently shown in the list (use the filters on the left to change this)${flt.day!='all'?` | only ${dlab(flt.day)} <button onclick="backToSummary()" style="margin-left:8px">Show all days</button>`:''}</div><div class="cg">${card('Net',usd(S.net),S.net>=0?'w':'l')}${card('Win rate',pc(S.wr))}${card('Trades',S.n)}${card('Avg win',usd(S.aw),'w')}${card('Avg loss',usd(S.al),'l')}${card('Profit factor',isFinite(S.pf)?S.pf.toFixed(2):'-')}${card('Best day',bs.length?usd(bs[0][1].s):'-','w')}${card('Worst day',bs.length?usd(bs[bs.length-1][1].s):'-','l')}</div>
 <div class="c2" style="margin-bottom:12px"><div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px"><b>Session chart</b><select id="scd" onchange="renderSession()"><option value="all">All days</option>${D.map(([d])=>`<option value="${d}">${dlab(d)}</option>`).join('')}</select><select id="scr" onchange="renderSession()"><option value="auto">Zoom to my trades</option><option value="full">Full trading day (18:00-17:00 NY)</option><option value="us">US hours (09:30-17:00 NY)</option></select><select id="scl" onchange="renderSession()"><option value="stack">Two panels (cleaner)</option><option value="overlay">One panel (overlay)</option></select><label class="mu" style="flex-direction:row;align-items:center;gap:4px"><input id="scdot" type="checkbox" checked onchange="renderSession()"> Trade dots</label><label class="mu" style="flex-direction:row;align-items:center;gap:4px"><input id="scwin" type="checkbox" checked onchange="renderSession()"> Trading windows</label><button onclick="scPng()">Save chart as PNG</button></div><div id="scbox"></div></div>${calHtml(S.byDay)}<div class="c2" style="padding:0"><div class="mu" style="padding:10px 12px">Day-end net (click a day to open its trades)</div>${D.map(([d,o])=>row(dlab(d),o,`gotoDay('${d}')`)).join('')}</div>
 <div class="c2" style="padding:0;margin-top:12px"><div class="mu" style="padding:10px 12px">By time of day (New York time)</div>${TB.filter(b=>S.byT[b]).map(b=>row(b,S.byT[b])).join('')}</div>
 ${sizeHtml(S)}<div style="margin:12px 0;display:flex;gap:8px"><button onclick="sumPng()">Save summary as PNG</button><button onclick="sumCsv()">Export day table (CSV)</button></div>`;if([...(($('scd').options)||[])].some(o=>o.value==scSel.d))$('scd').value=scSel.d;$('scr').value=scSel.r;$('scl').value=scSel.l;$('scdot').checked=scSel.dot;renderSession();st('Summary view | click any trade or a day to go back to the chart')}
function sumPng(){const S=stats(view()),D=Object.entries(S.byDay).sort(),W=1280,H=190+D.length*34+40,c=document.createElement('canvas');c.width=W;c.height=H;const g=c.getContext('2d');
 g.fillStyle='#0b0d11';g.fillRect(0,0,W,H);g.fillStyle='#fff';g.font='bold 28px sans-serif';g.fillText((INSTSEL=='all'?'Trade':INSTSEL)+' summary | '+csvName,24,44);
 [['Net',usd(S.net)],['Win rate',(S.wr*100).toFixed(0)+'%'],['Trades',S.n],['Avg win',usd(S.aw)],['Avg loss',usd(S.al)],['Profit factor',isFinite(S.pf)?S.pf.toFixed(2):'-']].forEach((x,i)=>{g.font='15px sans-serif';g.fillStyle='#9aa3b8';g.fillText(x[0],24+i*205,92);g.font='bold 26px sans-serif';g.fillStyle=['Net','Avg win','Avg loss'].includes(x[0])?(String(x[1])[0]=='-'?'#ef5350':'#26a69a'):'#fff';g.fillText(x[1],24+i*205,126)});
 const mx=Math.max(1,...D.map(x=>Math.abs(x[1].s)));D.forEach(([d,o],i)=>{const y=180+i*34;g.font='16px sans-serif';g.fillStyle='#fff';g.fillText(dlab(d),24,y);g.fillStyle='#9aa3b8';g.fillText(`${o.n} trades | Win ${(o.w/o.n*100).toFixed(0)}%`,220,y);g.fillStyle=o.s>=0?'#26a69a':'#ef5350';g.fillRect(480,y-14,Math.abs(o.s)/mx*560,16);g.textAlign='right';g.fillText(usd(o.s),W-24,y);g.textAlign='left'});
 nS=nR=0;save('summary.png',c.toDataURL('image/png')).then(()=>st('Saved'+(nR?' (replaced old file)':'')+': '+lastFile)).catch(e=>st(e.message,1))}
function sumCsv(){const S=stats(view()),t='day,trades,wins,win_rate,net\n'+Object.entries(S.byDay).sort().map(([d,o])=>`${d},${o.n},${o.w},${(o.w/o.n*100).toFixed(1)},${o.s.toFixed(2)}`).join('\n');
 nS=nR=0;save('day_table.csv','data:text/csv;base64,'+btoa(t)).then(()=>st('Saved'+(nR?' (replaced old file)':'')+': '+lastFile)).catch(e=>st(e.message,1))}
function syncNote(){const e=$('nt'),t=trades[sel];if(!e||!t)return;const k=nk(t);if(e.value||notes[k])(notes[k]??={text:'',tags:[]}).text=e.value}
function renderNote(t){const n=notes[nk(t)]||{text:'',tags:[]};$('note').innerHTML=`<label for="nt" class="mu">Note for this trade (saved in the snapshot folder)</label><textarea id="nt" onblur="saveNote()">${esc(n.text)}</textarea><div id="tg">${TAGS.concat(habAll()).map(g=>`<span class="chip ${n.tags.includes(g)?'on':''}" onclick="tagT('${g}')">${g}</span>`).join('')}<span style="flex:1"></span><label class="mu"><input type="checkbox" ${pn?'checked':''} onchange="pn=this.checked"> Print note in PNG footer</label><button onclick="saveNote()">Save note</button></div>`}
function tagT(g){const t=trades[sel],n=notes[nk(t)]??={text:'',tags:[]};n.text=$('nt').value;n.tags=n.tags.includes(g)?n.tags.filter(x=>x!=g):[...n.tags,g];renderNote(t);saveNote()}
async function saveNote(){const t=trades[sel];if(!t)return;syncNote();const k=nk(t),n=notes[k]||{text:'',tags:[]};if(!n.text&&!n.tags.length)delete notes[k];
 try{await fetch('/api/notes_set',{method:'POST',body:JSON.stringify({folder:csvName,key:k,note:n})});st('Note saved');const L=$('list'),y=L.scrollTop;renderList();L.scrollTop=y}catch(e){st(e.message,1)}}
const CP={'Green / Red':['#26a69a','#ef5350'],'Bright green / Red':['#00c853','#ff1744'],'Blue / Orange':['#2196f3','#ff9800'],'White / Blue':['#ffffff','#2962ff'],'Yellow / Purple':['#ffd54f','#ab47bc']};
let rq=0;
function applyColors(){try{localStorage.cc=$('cup').value+','+$('cdn').value}catch(e){}
 if(rq||!chart||sel<0)return;
 rq=requestAnimationFrame(()=>{rq=0;const t=trades[sel],d=t&&cache[t.et+'|'+t.xt];if(!d||!chart)return;
  const rg=chart.timeScale().getVisibleLogicalRange();
  try{draw(t,d);if(rg)chart.timeScale().setVisibleLogicalRange(rg)}catch(e){st('Colour change failed: '+e.message,1)}})}
$('cpre').innerHTML='<option value="">Custom</option>'+Object.keys(CP).map(k=>`<option>${k}</option>`).join('');
$('cpre').onchange=e=>{const p=CP[e.target.value];if(p){$('cup').value=p[0];$('cdn').value=p[1];applyColors()}};
$('cup').oninput=$('cdn').oninput=()=>{$('cpre').value='';applyColors()};
let sv=['#26a69a','#ef5350'];try{const x=(localStorage.cc||'').split(',');if(x.length==2)sv=x}catch(e){}
$('cup').value=sv[0];$('cdn').value=sv[1];
$('cpre').value=Object.keys(CP).find(k=>CP[k][0]==sv[0]&&CP[k][1]==sv[1])||'';
async function openCsv(x,name){csvName=name;curCsv=x;try{load(x);notes=await(await fetch('/api/notes_get',{method:'POST',body:JSON.stringify({folder:csvName})})).json();if(notes.error)notes={};flt={res:'all',side:'all',day:'all',time:'all',size:'all',sort:'t'};sel=-1;renderList();st(trades.length+' trades loaded | Total net '+usd(trades.reduce((a,t)=>a+net(t),0))+' | '+tznote);syncReviews();if(trades.length)showDash();return true}catch(er){st(er.message,1);return false}}
let logNames=[];
function renderLogs(){$('slogm').innerHTML=logNames.length?logNames.map((n,i)=>`<div class="lr"><span class="ln" onclick="pickLog(${i})">${esc(n)}</span><span class="lx" title="Rename (for example to the account name)" onclick="renLog(${i})">&#9998;</span><span class="lx" title="Delete this saved file" onclick="delLog(${i})">&#10005;</span></div>`).join(''):'<div class="lr mu">Nothing saved yet</div>'}
async function loadLogs(){try{const r=await(await fetch('/api/log_list',{method:'POST',body:'{}'})).json();logNames=r.names||[];renderLogs()}catch(e){}}
$('slogb').onclick=e=>{e.stopPropagation();const m=$('slogm');m.style.display=m.style.display=='block'?'none':'block'};
$('slogm').onclick=e=>e.stopPropagation();document.addEventListener('click',()=>{$('slogm').style.display='none'});
async function pickLog(i){$('slogm').style.display='none';const n=logNames[i];if(needLogin()){needKey();return}
 const r=await(await fetch('/api/log_get',{method:'POST',body:JSON.stringify({name:n})})).json();if(r.csv)openCsv(r.csv,n);else st('Could not load that log',1)}
async function renLog(i){const n=logNames[i],nn=prompt('New name for this saved log (for example the account name):',n);if(!nn||nn.trim()==n)return;
 try{const r=await(await fetch('/api/log_rename',{method:'POST',body:JSON.stringify({name:n,new:nn.trim()})})).json();if(r.error)throw new Error(r.error);
  if(csvName==n){csvName=r.name;if(curView=='dash')renderDash()}toast('Renamed "'+n+'" to "'+r.name+'"');await loadLogs();$('slogm').style.display='block'}catch(e){st(e.message,1);toast(e.message)}}
async function delLog(i){const n=logNames[i];if(!confirm('Delete "'+n+'" from Saved online?'))return;const nt=confirm('Also delete the notes saved for "'+n+'"?\nOK = delete the notes too, Cancel = keep the notes.');
 try{const r=await(await fetch('/api/log_del',{method:'POST',body:JSON.stringify({name:n,notes:nt})})).json();if(r.error)throw new Error(r.error);st('Deleted "'+n+'" from Saved online'+(nt?' (notes deleted too)':''));await loadLogs();$('slogm').style.display='block'}catch(e){st(e.message,1)}}
let toastT;function toast(m){const e=$('toast');e.textContent=m;e.style.display='block';clearTimeout(toastT);toastT=setTimeout(()=>e.style.display='none',12000)}
function tkeys(text){const r=csv(text);if(!r.length)return{hdr:[],rows:[],keys:[],strong:false};const H=r[0].map(x=>x.trim().toLowerCase()),
 idc=H.includes('id')?['id']:H.includes('buyfillid')&&H.includes('sellfillid')?['buyfillid','sellfillid']:null,
 wk=[['enteredat','exitedat','entryprice','exitprice'],['boughttimestamp','soldtimestamp','buyprice','sellprice']].find(a=>a.every(n=>H.includes(n)));
 if(!wk)return{hdr:r[0],rows:r.slice(1),keys:[],strong:false};
 const wi=wk.map(n=>H.indexOf(n)),ii=idc?idc.map(n=>H.indexOf(n)):null,
  keys=r.slice(1).map(w=>{if(ii){const id=ii.map(i=>(w[i]||'').trim());if(id.every(Boolean))return 'id:'+id.join('|')}return wi.map(i=>(w[i]||'').trim()).join('|')});
 return{hdr:r[0],rows:r.slice(1),keys,strong:!!ii}}
function toCsv(h,rows){const q=v=>/[",\n\r]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v;return [h,...rows].map(r=>r.map(q).join(',')).join('\n')+'\n'}
async function smartOpen(x,name){const nw=tkeys(x);let best=null,text=x,target=name,msg='';
 if(nw.keys.length){try{await loadLogs();
  const olds=await Promise.all(logNames.map(async n=>({n,csv:(await(await fetch('/api/log_get',{method:'POST',body:JSON.stringify({name:n})})).json()).csv||''})));
  for(const o of olds){const t=tkeys(o.csv),set=new Set(t.keys),ov=nw.keys.filter(k=>set.has(k)).length;if(ov>0&&(!best||ov>best.ov||ov==best.ov&&o.n==name))best={n:o.n,ov,t}}
  if(best&&!nw.strong&&best.n!=name&&!confirm(`This file has ${best.ov} trades that look identical to trades in "${best.n}", but it has no trade IDs to prove they are the same trades.\n\nIf it is a DIFFERENT account (for example a copy-trading account), click Cancel to keep it as its own log.\nIf it is the same account with newer trades, click OK to update "${best.n}".`))best=null;
  const sm=olds.find(o=>o.n==name);
  if(!best&&sm){if(confirm(`A saved log called "${name}" already exists, but this file has none of the same trades.\n\nIs it the SAME account with newer trades? Click OK to add the trades to "${name}".\nIs it a DIFFERENT account? Click Cancel to save it as a separate log.`))best={n:name,ov:0,t:tkeys(sm.csv)};else{let q=2;while(logNames.includes(name+' ('+q+')'))q++;target=name+' ('+q+')'}}}catch(e){}
  if(best){target=best.n;const lo=h=>JSON.stringify(h.map(v=>v.trim().toLowerCase()));
   if(best.t.keys.length&&lo(nw.hdr)==lo(best.t.hdr)){const have=new Set(nw.keys),tp=v=>{const m=/(\d\d)\/(\d\d)\/(\d{4}) (\d\d):(\d\d):(\d\d) ([+-]\d\d):(\d\d)/.exec(v||'');return m?Date.UTC(+m[3],+m[1]-1,+m[2],+m[4],+m[5],+m[6])/1000-(m[7][0]=='-'?-1:1)*(Math.abs(+m[7])*3600+(+m[8])*60):NaN},hx=h=>nw.hdr.map(v=>v.trim().toLowerCase()).indexOf(h),I={e:hx('enteredat'),x:hx('exitedat'),p:hx('entryprice'),q:hx('exitprice'),z:hx('size'),i:hx('id')},sg=new Map();
    if(I.e>=0&&I.x>=0&&I.i>=0)nw.rows.forEach(w=>{const k=+w[I.p]+'|'+ +w[I.q]+'|'+ +w[I.z];(sg.get(k)||sg.set(k,[]).get(k)).push([tp(w[I.e]),tp(w[I.x])])});
    const dupApi=w=>I.i>=0&&String(w[I.i]||'').startsWith('api-')&&(sg.get(+w[I.p]+'|'+ +w[I.q]+'|'+ +w[I.z])||[]).some(a=>Math.abs(a[0]-tp(w[I.e]))<=2&&Math.abs(a[1]-tp(w[I.x]))<=2),keep=best.t.rows.filter((w,i)=>!have.has(best.t.keys[i])&&!dupApi(w));text=toCsv(nw.hdr,[...keep,...nw.rows]);
    msg=`Updated saved log "${target}": ${nw.rows.length} trades from this file + ${keep.length} older trades kept.`}
   else msg=`Updated saved log "${target}" with this file.`;
   if(target!=name)msg=`This file has ${best.ov} trades already in "${target}", so I updated that one instead of adding a new file. `+msg}}
 if(!best&&target!=name)msg='Saved as a separate log "'+target+'" because "'+name+'" already holds other trades.';const ok=await openCsv(text,target);
 if(ok&&trades.length){await fetch('/api/log_save',{method:'POST',body:JSON.stringify({name:target,csv:text})});await loadLogs();if(msg)toast(msg)}}
const needLogin=()=>!CLOUD&&(!$('u').value||!$('k').value);
if(CLOUD){$('u').parentNode.style.display='none';$('k').parentNode.style.display='none';$('lo').style.display='block'}
$('f').onchange=e=>{const f=e.target.files[0];if(!f)return;
 if(needLogin()){needKey();e.target.value='';return}
 f.text().then(async x=>{await smartOpen(x,f.name.replace(/\.csv$/i,'')||'trades')})};
/* ===== PATTERNS: edge finder for my method (bias + support/resistance + price extension + doji / spinning top) ===== */
const PA={P:{tf:5,extPts:50,extK:6,tol:10,bias:'dayopen',minN:10,ses:'all'},sel:null,res:null,scope:'',pat:-1,busy:0};
try{const x=JSON.parse(localStorage.paP||'null');if(x)Object.assign(PA.P,x)}catch(e){}
const pbars={},paSum=a=>a.reduce((p,q)=>p+q,0),paAvg=a=>a.length?paSum(a)/a.length:0,paKey=t=>[t.et,t.xt,t.long?1:0,t.ep,t.xp].join('|');
const lowT=(B,x)=>{let lo=0,hi=B.length;while(lo<hi){const m=(lo+hi)>>1;if(B[m].time<x)lo=m+1;else hi=m}return lo},lowU=(C,x)=>{let lo=0,hi=C.length;while(lo<hi){const m=(lo+hi)>>1;if(C[m].u<x)lo=m+1;else hi=m}return lo};
/* --- statistics --- */
function lgam(x){const c=[76.18009172947146,-86.50532032941677,24.01409824083091,-1.231739572450155,0.1208650973866179e-2,-0.5395239384953e-5];let y=x,t=x+5.5;t-=(x+.5)*Math.log(t);let s=1.000000000190015;for(const q of c)s+=q/++y;return -t+Math.log(2.5066282746310005*s/x)}
function betacf(a,b,x){const qab=a+b,qap=a+1,qam=a-1;let c=1,d=1-qab*x/qap;if(Math.abs(d)<1e-30)d=1e-30;d=1/d;let h=d;for(let m=1;m<=200;m++){const m2=2*m;let aa=m*(b-m)*x/((qam+m2)*(a+m2));d=1+aa*d;if(Math.abs(d)<1e-30)d=1e-30;c=1+aa/c;if(Math.abs(c)<1e-30)c=1e-30;d=1/d;h*=d*c;aa=-(a+m)*(qab+m)*x/((a+m2)*(qap+m2));d=1+aa*d;if(Math.abs(d)<1e-30)d=1e-30;c=1+aa/c;if(Math.abs(c)<1e-30)c=1e-30;d=1/d;const del=d*c;h*=del;if(Math.abs(del-1)<3e-12)break}return h}
function betai(a,b,x){if(x<=0)return 0;if(x>=1)return 1;const bt=Math.exp(lgam(a+b)-lgam(a)-lgam(b)+a*Math.log(x)+b*Math.log(1-x));return x<(a+1)/(a+b+2)?bt*betacf(a,b,x)/a:1-bt*betacf(b,a,1-x)/b}
const tCdf=(t,df)=>{const p=.5*betai(df/2,.5,df/(df+t*t));return t>0?1-p:p};
function tQ(p,df){let lo=0,hi=60;for(let i=0;i<60;i++){const m=(lo+hi)/2;tCdf(m,df)<p?lo=m:hi=m}return (lo+hi)/2}
function edgeStats(v){const n=v.length;if(!n)return{n:0,mean:0,sd:0,se:0,t:0,pPos:1,pNeg:1,lo:0,hi:0,wr:0,pf:null,sw:0,sl:0,sum:0};
 const mean=paSum(v)/n,sd=n>1?Math.sqrt(paSum(v.map(x=>(x-mean)**2))/(n-1)):0,se=sd/Math.sqrt(n),t=se>0?mean/se:0,df=Math.max(1,n-1),q=n>1&&se>0?tQ(.975,df):0,
  pPos=se>0?1-tCdf(t,df):(mean>0?0:1),pNeg=se>0?tCdf(t,df):(mean<0?0:1),W=v.filter(x=>x>0),L=v.filter(x=>x<0),sw=paSum(W),sl=paSum(L);
 return{n,mean,sd,se,t,pPos,pNeg,lo:mean-q*se,hi:mean+q*se,wr:W.length/n,pf:sl<0?sw/-sl:null,sw,sl,sum:paSum(v)}}
function bh(ps){const m=ps.length,ix=ps.map((p,i)=>[p,i]).sort((a,b)=>a[0]-b[0]),q=Array(m);let prev=1;for(let k=m-1;k>=0;k--){prev=Math.min(prev,ix[k][0]*m/(k+1));q[ix[k][1]]=prev}return q}
function welch(a,b){if(a.length<3||b.length<3)return null;const ma=paAvg(a),mb=paAvg(b),va=paSum(a.map(x=>(x-ma)**2))/(a.length-1),vb=paSum(b.map(x=>(x-mb)**2))/(b.length-1),sa=va/a.length,sb=vb/b.length,se=Math.sqrt(sa+sb);if(!(se>0))return null;const t=(ma-mb)/se,df=(sa+sb)**2/(sa*sa/(a.length-1)+sb*sb/(b.length-1));return{diff:ma-mb,p:2*(1-tCdf(Math.abs(t),df))}}
/* --- candles and levels --- */
function paAgg(B,tf){B._a??={};if(B._a[tf])return B._a[tf];const s=tf*60,o=[];for(const x of B){const u=Math.floor(x.time/s)*s,L=o[o.length-1];if(L&&L.u==u){if(x.high>L.high)L.high=x.high;if(x.low<L.low)L.low=x.low;L.close=x.close}else o.push({u,open:x.open,high:x.high,low:x.low,close:x.close})}return B._a[tf]=o}
function nyDayStart(sec){const o=off('America/New_York',sec*1000),d=new Date((sec+o)*1000);let dd=d.getUTCDate();if(d.getUTCHours()<18)dd--;const ls=Date.UTC(d.getUTCFullYear(),d.getUTCMonth(),dd,18,0,0)/1000;return ls-off('America/New_York',(ls-o)*1000)}
function paLevels(B,cut,ds,tol){const lv=[],j=lowT(B,ds)-1;
 if(j>=0&&ds-B[j].time<=4*86400){const from=B[j].time-23*3600;let hi=-1e9,lo=1e9;for(let q=j;q>=0&&B[q].time>from;q--){if(B[q].high>hi)hi=B[q].high;if(B[q].low<lo)lo=B[q].low}lv.push({p:hi,k:'Previous day high',c:'prev'},{p:lo,k:'Previous day low',c:'prev'})}
 const a=lowT(B,ds),b=lowT(B,cut);if(b-a>=15){let hi=-1e9,lo=1e9;for(let q=a;q<b;q++){if(B[q].high>hi)hi=B[q].high;if(B[q].low<lo)lo=B[q].low}lv.push({p:hi,k:'Day high before the move',c:'day'},{p:lo,k:'Day low before the move',c:'day'})}
 const C=paAgg(B,15),i0=lowU(C,cut-48*3600),i1=lowU(C,cut-900+1)-1,pv=[];
 for(let i=Math.max(i0,3);i<=i1-3;i++){let ph=true,pl=true;for(let d=1;d<=3;d++){if(!(C[i].high>C[i-d].high&&C[i].high>C[i+d].high))ph=false;if(!(C[i].low<C[i-d].low&&C[i].low<C[i+d].low))pl=false}if(ph)pv.push(C[i].high);if(pl)pv.push(C[i].low)}
 pv.sort((x,y)=>x-y);let g=[];const flush=()=>{if(g.length>=2)lv.push({p:paAvg(g),k:`Swing level (${g.length} touches)`,c:'swing'});g=[]};for(const p of pv){if(g.length&&p-g[g.length-1]>tol)flush();g.push(p)}flush();return lv}
/* --- the features of one trade, using only candles that had closed before entry --- */
function paFeat(t,B,P){const s=t.long?1:-1,tfS=P.tf*60,A=paAgg(B,P.tf),K=P.extK;let lo=0,hi=A.length;while(lo<hi){const m=(lo+hi)>>1;if(A[m].u+tfS<=t.et)lo=m+1;else hi=m}
 const si=lo-1;if(si<K+2||!B.length)return{skip:'nobars'};if(t.et-(A[si].u+tfS)>3*tfS||A[si].u-A[si-K+1].u>(K+3)*tfS)return{skip:'gap'};
 const Pc=A[si],R=Pc.high-Pc.low,body=Math.abs(Pc.close-Pc.open),bR=R>0?body/R:1,uw=Pc.high-Math.max(Pc.open,Pc.close),lw=Math.min(Pc.open,Pc.close)-Pc.low;
 let sig='none';if(R>=1){if(bR<=.10)sig='doji';else if(bR<=.30&&uw/R>=.2&&lw/R>=.2)sig='spin';else if(bR<=.30&&Math.max(uw,lw)/R>=.6)sig='pin';else if(bR>=.6)sig='big'}
 const W=A.slice(si-K+1,si+1);let hiW=-1e9,loW=1e9,ih=0,il=0;W.forEach((x,i)=>{if(x.high>hiW){hiW=x.high;ih=i}if(x.low<loW){loW=x.low;il=i}});
 const rW=(hiW-loW)||1,net_=Pc.close-W[0].open;let ext=null;if(net_>=P.extPts&&Pc.high>=hiW-.2*rW&&il<=ih)ext='up';else if(net_<=-P.extPts&&Pc.low<=loW+.2*rW&&ih<=il)ext='down';
 const fade=ext?((ext=='up'&&s<0)||(ext=='down'&&s>0)):null,ds=nyDayStart(t.et),ref=ext=='up'?hiW:ext=='down'?loW:(s>0?Pc.low:Pc.high);
 const lv=paLevels(B,W[0].u,ds,P.tol);let lvl=null,bd=1e9;for(const L of lv){const d=Math.abs(L.p-ref);if(d<=P.tol&&d<bd){bd=d;lvl={...L,d}}}
 const side=ext=='up'?'resistance':ext=='down'?'support':(s>0?'support':'resistance');
 let bref=null;if(P.bias=='dayopen'){const q=lowT(B,ds);if(q<B.length&&B[q].time-ds<=1800)bref=B[q].open}else if(P.bias=='prevclose'){const q=lowT(B,ds)-1;if(q>=0&&ds-B[q].time<=4*86400)bref=B[q].close}else{const x=Pc.u+tfS-4*3600,q=lowT(B,x+1)-1;if(q>=0&&x-B[q].time<=1800)bref=B[q].close}
 const bi=bref==null?null:(Math.abs(Pc.close-bref)<1?0:Math.sign(Pc.close-bref)),c1=bi!=null&&bi==s,c2=!!lvl,c3=!!ext,c4=sig=='doji'||sig=='spin',met=c1+c2+c3+c4;
 const tags=[],add=(g,l)=>{if(l)tags.push({g,l})};
 add('Signal candle',{doji:'Doji before entry',spin:'Spinning top/bottom before entry',pin:'Pin bar before entry',big:'Big-body candle before entry',none:'Ordinary candle before entry'}[sig]);
 add('Extension',ext=='up'?'Price extended UP before entry':ext=='down'?'Price extended DOWN before entry':'No extension before entry');
 add('Direction',ext?(fade?'Traded AGAINST the extension (fade)':'Traded WITH the extension'):null);
 add('Level',lvl?'At support/resistance':'Not at a level');add('Level type',lvl?{prev:'At previous day high/low',day:'At day high/low',swing:'At a swing level'}[lvl.c]:null);
 add('Bias',bi==null?null:(c1?'Traded WITH bias':'Traded AGAINST bias'));add('Setup',met==4?'All 4 setup checks met':met==3?'3 of 4 setup checks met':'2 or fewer setup checks met');
 add('Session',bucket(t));add('Side',s>0?'Long':'Short');
 const i1=lowT(B,Math.floor(t.et/60)*60);let x1=lowT(B,Math.floor(t.xt/60)*60);if(x1>=B.length)x1=B.length-1;if(x1<i1)x1=i1;
 const hd=B.slice(i1,x1+1),Af=B.slice(x1+1,x1+16),hh=Math.max(...hd.map(x=>x.high)),ll=Math.min(...hd.map(x=>x.low)),pts=(t.xp-t.ep)*s,mfe=Math.max(0,s>0?hh-t.ep:t.ep-ll),mae=Math.max(0,s>0?t.ep-ll:hh-t.ep);
 let after=0,revEntry=false;if(Af.length>=5){const aH=Math.max(...Af.map(x=>x.high)),aL=Math.min(...Af.map(x=>x.low));after=Math.max(0,s>0?aH-t.xp:t.xp-aL);revEntry=s>0?aH>=t.ep:aL<=t.ep}
 let ei=si+1;while(ei+1<A.length&&A[ei+1].u<=t.et)ei++;let xa=ei;while(xa+1<A.length&&A[xa+1].u<=t.xt)xa++;
 return{A,si,ei,xa,sig,ext,fade,lvl,lvside:side,bi,c:[c1,c2,c3,c4],met,tags,ls:new Set(tags.map(x=>x.l)),pts,mfe,mae,after,revEntry,hasAfter:Af.length>=5}}
/* --- mining: which patterns have a real edge --- */
const PA_METH=new Set(['Doji before entry','Spinning top/bottom before entry','At support/resistance','Traded WITH bias','Traded AGAINST bias','Price extended UP before entry','Price extended DOWN before entry','Traded AGAINST the extension (fade)','Traded WITH the extension','All 4 setup checks met','3 of 4 setup checks met']);
function paMine(rows,minN){const N=rows.length;if(N<minN)return[];const map=new Map(),push=(k,r,pair)=>{let e=map.get(k);if(!e){e={k,pair,rs:[]};map.set(k,e)}e.rs.push(r)};
 for(const r of rows){const T=r.tags;for(let i=0;i<T.length;i++){push(T[i].l,r,false);for(let j=i+1;j<T.length;j++)if(T[i].g!==T[j].g){const a=T[i].l<T[j].l?[T[i].l,T[j].l]:[T[j].l,T[i].l];push(a[0]+'  +  '+a[1],r,true)}}}
 const out=[...map.values()].filter(e=>e.rs.length>=minN&&e.rs.length<=.9*N),sorted=rows.slice().sort((a,b)=>a.t.et-b.t.et),half=new Map(sorted.map((r,i)=>[r,i<sorted.length/2?0:1]));
 out.forEach(e=>{e.st=edgeStats(e.rs.map(r=>r.ppc));e.h=[0,1].map(q=>{const a=e.rs.filter(r=>half.get(r)===q).map(r=>r.ppc),z=edgeStats(a);return{n:a.length,mean:paAvg(a),p:z.pPos,pn:z.pNeg}})});
 const fam=out.filter(e=>!e.pair&&PA_METH.has(e.k)),srch=out.filter(e=>e.pair||!PA_METH.has(e.k));
 [[fam,'Your method'],[srch,'Search']].forEach(([list,nm])=>{const qp=bh(list.map(e=>e.st.pPos)),qn=bh(list.map(e=>e.st.pNeg));list.forEach((e,i)=>{e.qPos=qp[i];e.qNeg=qn[i];e.fam=nm})});return out}
function paStatus(e){const s=e.st,h=e.h,both=h[0].n>=5&&h[1].n>=5,rp=!e.rep||e.rep.tot<2||e.rep.pos/e.rep.tot>=.5,rn=!e.rep||e.rep.tot<2||e.rep.neg/e.rep.tot>=.5;
 if(s.mean>0){if(s.n>=30&&s.pPos<.01&&e.qPos<.02&&both&&h[0].mean>0&&h[1].mean>0&&h[1].p<.25&&rp)return'Confirmed edge';if(s.n>=20&&e.qPos<.10&&h[1].mean>0&&rp)return'Probable edge';if(s.pPos<.05)return'Weak lead'}
 else if(s.mean<0){if(s.n>=30&&s.pNeg<.01&&e.qNeg<.02&&both&&h[0].mean<0&&h[1].mean<0&&h[1].pn<.25&&rn)return'Confirmed leak';if(s.n>=20&&e.qNeg<.10&&h[1].mean<0&&rn)return'Probable leak';if(s.pNeg<.05)return'Weak warning'}
 return'No edge shown'}
const EDGE=['Confirmed edge','Probable edge','Weak lead'],LEAK=['Confirmed leak','Probable leak','Weak warning'];
function paScope(name,rows,comb){const sc={name,rows,N:rows.length,comb:!!comb,all:edgeStats(rows.map(r=>r.ppc)),pats:paMine(rows,PA.P.minN)};return sc}
function paFinish(scs){const comb=scs.find(x=>x.comb),accs=scs.filter(x=>!x.comb);
 for(const sc of scs){for(const e of sc.pats){if(sc.comb&&accs.length>1){const ks=e.k.split('  +  ');let pos=0,neg=0,tot=0;for(const a of accs){const v=a.rows.filter(r=>ks.every(k=>r.ls.has(k))).map(r=>r.ppc);if(v.length>=5){tot++;const m=paAvg(v);if(m>0)pos++;else if(m<0)neg++}}e.rep={pos,neg,tot}}e.status=paStatus(e)}
  const rk=e=>[...EDGE,...LEAK].indexOf(e.status);sc.edges=sc.pats.filter(e=>EDGE.includes(e.status)).sort((a,b)=>rk(a)-rk(b)||a.st.pPos-b.st.pPos||b.st.n-a.st.n);sc.leaks=sc.pats.filter(e=>LEAK.includes(e.status)).sort((a,b)=>rk(a)-rk(b)||a.st.pNeg-b.st.pNeg||b.st.n-a.st.n)}}
const needN=e=>e.st.sd>0&&e.st.mean>0?Math.ceil(2.485**2*e.st.sd**2/e.st.mean**2):null;
/* --- running the analysis --- */
function paReadP(){const g=i=>$(i)?+$(i).value:0,P=PA.P;P.tf=g('pa_tf')||5;P.extPts=g('pa_ext')||50;P.extK=Math.max(2,Math.min(20,g('pa_k')||6));P.tol=g('pa_tol')||10;P.bias=$('pa_bias').value;P.minN=Math.max(5,g('pa_min')||10);P.ses=$('pa_ses')?$('pa_ses').value:'all';try{localStorage.paP=JSON.stringify(P)}catch(e){}}
async function paRun(){if(PA.busy)return;if(needLogin()){needKey();return}const say=m=>{const e=$('pastat');if(e)e.textContent=m};PA.busy=1;paReadP();
 try{say('Loading your accounts...');await loadAccts();const all=acctNames();if(!PA.sel)PA.sel=all.slice();const names=all.filter(n=>PA.sel.includes(n));if(!names.length){say('Tick at least one account.');PA.busy=0;return}
  let other=0;const by={};names.forEach(n=>by[n]=cmp.data[n].filter(t=>{if(t.sym&&iRoot(t.sym,'')!=PAI()){other++;return false}return PA.P.ses=='all'||bucket(t)==PA.P.ses}));
  const D=new Map();names.forEach(n=>by[n].forEach(t=>{const k=paKey(t);if(!D.has(k))D.set(k,t)}));
  const G=new Map();for(const t of D.values()){const k=(t.sym||'MNQ')+'|'+t.day;if(!G.has(k))G.set(k,[]);G.get(k).push(t)}
  const keys=[...G.keys()].filter(k=>!pbars[k]);let done=0,errs=0,first='';const tot=keys.length;
  const work=async()=>{while(keys.length){const k=keys.pop(),L=G.get(k);try{const r=await fetch('/api/bars',{method:'POST',body:JSON.stringify({username:$('u').value.trim(),apiKey:$('k').value.trim(),symbol:L[0].sym,start:Math.min(...L.map(t=>t.et))-36*3600,end:Math.max(...L.map(t=>t.xt))+3600})}),d=await r.json();if(d.error)throw new Error(d.error);pbars[k]=d.bars||[]}catch(e){errs++;first=first||e.message;pbars[k]=[]}done++;say(`Loading candles: ${done} of ${tot} days${errs?` (${errs} failed)`:''}...`)}};
  await Promise.all([work(),work(),work()]);say('Analysing...');await new Promise(r=>setTimeout(r,20));
  const F=new Map(),cov={ok:0,gap:0,nobars:0,other,err:first};
  for(const [k,t] of D){const B=pbars[(t.sym||'MNQ')+'|'+t.day];if(!B||!B.length){cov.nobars++;continue}const f=paFeat(t,B,PA.P);if(f.skip){cov[f.skip]++;continue}F.set(k,f);cov.ok++}
  const mk=(t,f,ppc)=>({...f,t,ppc,dol:net(t)}),scs=[];
  for(const n of names){const rows=[];for(const t of by[n]){const f=F.get(paKey(t));if(f)rows.push(mk(t,f,net(t)/(+t.size||1)))}scs.push(paScope(n,rows,false))}
  const grp=new Map();names.forEach(n=>by[n].forEach(t=>{const k=paKey(t);if(!F.has(k))return;if(!grp.has(k))grp.set(k,[]);grp.get(k).push(net(t)/(+t.size||1))}));
  const crow=[];for(const [k,v] of grp)crow.push(mk(D.get(k),F.get(k),paAvg(v)));
  if(names.length>1)scs.push(paScope('All accounts combined',crow,true));paFinish(scs);
  PA.res={scs,cov,names,dup:names.reduce((a,n)=>a+by[n].length,0)-D.size};PA.scope=scs[scs.length-1].name;PA.pat=-1;paRender();say('')}
 catch(e){say('Analysis failed: '+e.message)}PA.busy=0}
function togPaAcct(i){const n=acctNames()[i];if(!PA.sel)PA.sel=acctNames();const k=PA.sel.indexOf(n);k>=0?PA.sel.splice(k,1):PA.sel.push(n);paRender()}
function paPickScope(i){PA.scope=PA.res.scs[i].name;PA.pat=-1;paRender()}
function paPickPat(k){PA.pat=PA.pat==k?-1:k;paRender();const e=$('pasel');if(e)e.scrollIntoView({behavior:'smooth',block:'start'})}
function paOpen(ix){if(ix>=0)show(ix)}
/* --- showing the results --- */
const pv=p=>p<.001?'&lt;0.001':p.toFixed(3),stCls=s=>({'Confirmed edge':'ce','Probable edge':'pe','Weak lead':'qe','Confirmed leak':'cl','Probable leak':'pl','Weak warning':'ql'}[s]||'ne'),stB=s=>`<span class="sb ${stCls(s)}">${s}</span>`;
function paMini(r){const A=r.A,a=Math.max(0,r.si-8),b=Math.min(A.length-1,r.xa+2),sl=A.slice(a,b+1),W=260,H=130,hi=Math.max(...sl.map(x=>x.high),r.t.ep,r.t.xp,r.lvl?r.lvl.p:-1e9),lo=Math.min(...sl.map(x=>x.low),r.t.ep,r.t.xp,r.lvl?r.lvl.p:1e9),Y=v=>6+(hi-v)/((hi-lo)||1)*(H-12),bw=W/sl.length,cx=i=>(i+.5)*bw,up=$('cup').value,dn=$('cdn').value;let g='';
 if(r.lvl)g+=`<line x1="0" x2="${W}" y1="${Y(r.lvl.p).toFixed(1)}" y2="${Y(r.lvl.p).toFixed(1)}" stroke="#b388ff" stroke-dasharray="5 3"/>`;
 sl.forEach((x,i)=>{const c=x.close>=x.open?up:dn,x0=cx(i);g+=`<line x1="${x0.toFixed(1)}" x2="${x0.toFixed(1)}" y1="${Y(x.high).toFixed(1)}" y2="${Y(x.low).toFixed(1)}" stroke="${c}"/><rect x="${(x0-bw*.33).toFixed(1)}" y="${Y(Math.max(x.open,x.close)).toFixed(1)}" width="${(bw*.66).toFixed(1)}" height="${Math.max(1,Math.abs(Y(x.open)-Y(x.close))).toFixed(1)}" fill="${c}"/>`});
 const sg=sl[r.si-a];if(sg)g+=`<rect x="${(cx(r.si-a)-bw*.5).toFixed(1)}" y="2" width="${bw.toFixed(1)}" height="${H-4}" fill="none" stroke="#fff" stroke-opacity=".55" stroke-dasharray="2 2"/>`;
 g+=`<circle cx="${cx(r.ei-a).toFixed(1)}" cy="${Y(r.t.ep).toFixed(1)}" r="4.5" fill="#2196f3" stroke="#fff"/><circle cx="${cx(r.xa-a).toFixed(1)}" cy="${Y(r.t.xp).toFixed(1)}" r="4.5" fill="#ff9800" stroke="#fff"/>`;
 return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" style="background:#0f1115;border-radius:6px">${g}</svg>`}
function paPatRows(list,showRep){return list.map(e=>{const s=e.st,i=PA.res.scs.find(x=>x.name==PA.scope).pats.indexOf(e);return `<tr class="cl" onclick="paPickPat(${i})"><td style="max-width:430px;white-space:normal">${e.pair?'<span class="mu">combo</span> ':e.fam=='Your method'?'<span class="mu">your method</span> ':''}${esc(e.k).replace('  +  ',' <b>and</b> ')}</td><td>${s.n}</td><td>${(s.wr*100).toFixed(0)}%</td><td class="${s.mean>=0?'w':'l'}"><b>${usd(s.mean)}</b></td><td class="mu">${usd(s.lo)} to ${usd(s.hi)}</td><td>${pv(e.status.includes('leak')?s.pNeg:s.pPos)}</td><td>${pv(e.status.includes('leak')?e.qNeg:e.qPos)}</td><td class="mu">${e.h[0].n?usd(e.h[0].mean):'-'} / ${e.h[1].n?usd(e.h[1].mean):'-'}</td><td>${showRep&&e.rep&&e.rep.tot>=2?`${e.rep[e.status.includes('leak')?'neg':'pos']} of ${e.rep.tot}`:'-'}</td><td>${stB(e.status)}</td></tr>`}).join('')}
function paPatTable(list,title,showRep,empty){return `<div class="cd2" style="overflow-x:auto;margin-bottom:14px"><h3>${title}</h3><table class="rt"><tr><th>Pattern</th><th>Trades</th><th>Win %</th><th>Avg $ per contract</th><th>95% range</th><th>p (luck)</th><th>q (after many tests)</th><th>1st half / 2nd half</th><th>${showRep?'Accounts agreeing':''}</th><th>Verdict</th></tr>${list.length?paPatRows(list.slice(0,12),showRep):`<tr><td colspan="10" class="mu" style="padding:12px">${empty}</td></tr>`}</table></div>`}
function paChecks(sc){const R=sc.rows,names=['Traded WITH your bias','At a support/resistance level','Price had extended before entry','Doji or spinning top/bottom signal candle'],ch=(k)=>{const y=R.filter(r=>r.c[k]).map(r=>r.ppc),n=R.filter(r=>!r.c[k]).map(r=>r.ppc),a=edgeStats(y),b=edgeStats(n),w=welch(y,n);return `<tr><td>${names[k]}</td><td>${a.n}</td><td class="${a.mean>=0?'w':'l'}">${a.n?usd(a.mean):'-'}</td><td>${b.n}</td><td class="${b.mean>=0?'w':'l'}">${b.n?usd(b.mean):'-'}</td><td>${w?usd(w.diff):'-'}</td><td>${w?pv(w.p):'-'}</td><td>${!w?'-':w.p<.05?(w.diff>0?'<b class="w">Helps</b>':'<b class="l">Hurts</b>'):w.p<.2?'<span class="mu">Maybe</span>':'<span class="mu">Not shown</span>'}</td></tr>`},
 cnt=[4,3,2,1,0].map(m=>{const v=R.filter(r=>r.met==m).map(r=>r.ppc),a=edgeStats(v);return `<tr><td>${m} of 4 checks met</td><td>${a.n}</td><td>${(a.wr*100).toFixed(0)}%</td><td class="${a.mean>=0?'w':'l'}">${a.n?usd(a.mean):'-'}</td><td class="mu">${a.n>1?usd(a.lo)+' to '+usd(a.hi):'-'}</td><td>${a.n>1?pv(a.pPos):'-'}</td></tr>`}).join('');
 return `<div class="cd2" style="margin-bottom:14px"><h3>Your four checks: bias, support/resistance, extension, doji / spinning top</h3><table class="rt" style="margin-bottom:14px"><tr><th>Setup</th><th>Trades</th><th>Win %</th><th>Avg $ per contract</th><th>95% range</th><th>p (luck)</th></tr>${cnt}</table>
 <table class="rt"><tr><th>Does this check matter?</th><th>Trades with it</th><th>Avg $/contract</th><th>Trades without</th><th>Avg $/contract</th><th>Difference</th><th>p (luck)</th><th>Verdict</th></tr>${[0,1,2,3].map(ch).join('')}</table></div>`}
function paSess(sc){const R=sc.rows,nm=['With bias','At a level','After extension','Doji / spin','All 4 checks'],cell=v=>{const a=edgeStats(v);return a.n<5?`<td class="mu">${a.n?a.n+' trades':'-'}</td>`:`<td class="${a.mean>=0?'w':'l'}">${usd(a.mean)} <span class="mu">(${a.n})</span></td>`},
 rows=TB.map(b=>{const q=R.filter(r=>bucket(r.t)==b);if(!q.length)return '';const a=edgeStats(q.map(r=>r.ppc));return `<tr><td><b>${b}</b></td><td>${a.n}</td><td>${(a.wr*100).toFixed(0)}%</td><td class="${a.mean>=0?'w':'l'}"><b>${usd(a.mean)}</b></td><td>${a.n>1?pv(a.pPos):'-'}</td>`+[0,1,2,3].map(k=>cell(q.filter(r=>r.c[k]).map(r=>r.ppc))).join('')+cell(q.filter(r=>r.met==4).map(r=>r.ppc))+'</tr>'}).join('');
 return `<div class="cd2" style="overflow-x:auto;margin-bottom:14px"><h3>By session: where do your checks pay? <span class="mu">(avg $ per contract, trades in brackets; blank under 5 trades)</span></h3><table class="rt"><tr><th>Session (New York time)</th><th>Trades</th><th>Win %</th><th>Avg $/contract</th><th>p (luck)</th>${nm.map(x=>`<th>${x}</th>`).join('')}</tr>${rows||'<tr><td colspan="10" class="mu">No trades.</td></tr>'}</table><div class="mu" style="margin-top:8px;line-height:1.6">Each column shows only trades that had that check. Small counts swing wildly: treat a session as real only with 30+ trades, then use the Session filter above to re-run the full edge test inside it.</div></div>`}
function paVerdict(sc){const a=sc.all,E=sc.edges.filter(e=>e.status!='Weak lead'),Lk=sc.leaks.filter(e=>e.status!='Weak warning'),top=sc.edges[0];
 let h=`<b>${sc.N} trades.</b> On average you made <b class="${a.mean>=0?'w':'l'}">${usd(a.mean)}</b> per contract per trade (95% range ${usd(a.lo)} to ${usd(a.hi)}). `;
 h+=a.mean>0&&a.pPos<.05?'<b class="w">Statistically profitable</b>: the chance this is just luck is under 5%.':a.mean>0?`Positive, but there is about a ${(a.pPos*100).toFixed(0)}% chance this is luck, so it is <b>not proven</b>.`:`<b class="l">Negative</b>${a.pNeg<.05?' and unlikely to be bad luck.':', though not yet clearly different from zero.'}`;
 h+=E.length?`<br><br><b class="w">Patterns with real evidence of an edge:</b><ul style="margin:6px 0 0;padding-left:20px">${E.slice(0,4).map(e=>`<li style="margin-bottom:4px">${esc(e.k).replace('  +  ',' <b>and</b> ')}: ${e.st.n} trades, ${usd(e.st.mean)} per contract, ${stB(e.status)}</li>`).join('')}</ul>`:`<br><br><b>No pattern has been proven to have an edge yet.</b>${top?` The closest is "${esc(top.k).replace('  +  ',' and ')}" (${top.st.n} trades, ${usd(top.st.mean)} per contract, ${(top.st.pPos*100).toFixed(0)}% chance of luck)${needN(top)?`; at this strength you would need about <b>${needN(top)}</b> trades of it to prove it (you have ${top.st.n})`:''}.`:' There is nothing positive worth following yet.'}`;
 if(Lk.length)h+=`<br><br><b class="l">Patterns that really lose you money (avoid or cut size):</b><ul style="margin:6px 0 0;padding-left:20px">${Lk.slice(0,3).map(e=>`<li style="margin-bottom:4px">${esc(e.k).replace('  +  ',' <b>and</b> ')}: ${e.st.n} trades, ${usd(e.st.mean)} per contract, ${stB(e.status)}</li>`).join('')}</ul>`;return h}
function paRender(){const box=$('pt'),P=PA.P,all=acctNames(),res=PA.res;if(cmp.data&&!PA.sel)PA.sel=all.slice();
 const chips=cmp.data?all.map((n,i)=>{const on=(PA.sel||all).includes(n),c=accCol(n);return `<span class="chip ${on?'':'off'}" style="${on?`border-color:${c};background:${c}22`:'opacity:.55'}" onclick="togPaAcct(${i})"><i class="dot" style="background:${c}"></i>${esc(n)}</span>`}).join(''):'<span class="mu">Press Analyze to load your accounts.</span>',
  o=(v,l,c)=>`<option value="${v}" ${String(v)==String(c)?'selected':''}>${l}</option>`,
  head=`<div class="dh2"><div><h2 style="margin:0">Patterns: do you have a real edge?</h2><div class="mu" style="margin-top:4px;max-width:900px;line-height:1.6">Tests your own method on every account separately and on all accounts together: bias, support/resistance, a price extension, then a doji or spinning top/bottom. Only candles that had closed before you entered are used. Copy trades are counted once in the combined result.</div></div><div style="display:flex;gap:8px;align-items:center"><button class="on" onclick="paRun()">${res?'Re-run':'Analyze'}</button></div></div>
  <div class="cd2" style="margin-bottom:14px;display:flex;flex-direction:column;gap:12px"><div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center"><b>Accounts</b>${chips}</div>
  <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center" class="mu"><label style="flex-direction:row;align-items:center;gap:6px">Candles <select id="pa_tf">${o(1,'1-minute',P.tf)}${o(5,'5-minute',P.tf)}${o(15,'15-minute',P.tf)}</select></label>
  <label style="flex-direction:row;align-items:center;gap:6px">Extension: at least <input class="pin" id="pa_ext" type="number" min="5" step="5" value="${P.extPts}" style="width:64px"> points within <input class="pin" id="pa_k" type="number" min="2" max="20" value="${P.extK}" style="width:54px"> candles</label>
  <label style="flex-direction:row;align-items:center;gap:6px">Level tolerance <input class="pin" id="pa_tol" type="number" min="1" step="1" value="${P.tol}" style="width:58px"> points</label>
  <label style="flex-direction:row;align-items:center;gap:6px">Bias <select id="pa_bias">${o('dayopen','Price above/below the day open (18:00 NY)',P.bias)}${o('prevclose','Price above/below the previous close',P.bias)}${o('trend4h','Direction of the last 4 hours',P.bias)}</select></label>
  <label style="flex-direction:row;align-items:center;gap:6px">Session <select id="pa_ses">${o('all','All sessions',P.ses)}${TB.map(b=>o(b,b,P.ses)).join('')}</select></label>
  <label style="flex-direction:row;align-items:center;gap:6px">Min trades per pattern <input class="pin" id="pa_min" type="number" min="5" value="${P.minN}" style="width:58px"></label></div><div id="pastat" class="mu"></div></div>`;
 if(!res){box.innerHTML=head+'<div class="cd2 mu" style="padding:30px;line-height:1.8">Press <b>Analyze</b>. The app downloads the candles around your trades from TopstepX (your login must be set in Settings), reads your four checks for every trade, then tests which patterns really pay, for each account and combined.</div>';return}
 const sc=res.scs.find(x=>x.name==PA.scope)||res.scs[res.scs.length-1],cv=res.cov,
  rowsT=res.scs.map((x,i)=>{const a=x.all,best=x.edges[0],ok=a.mean>0&&a.pPos<.05;return `<tr class="cl" ${x.name==sc.name?'style="background:#1a2030"':''} onclick="paPickScope(${i})"><td>${x.comb?'<b>':''}${esc(x.name)}${x.comb?'</b> <span class="mu">(copy trades once)</span>':''}</td><td>${x.N}</td><td>${(a.wr*100).toFixed(0)}%</td><td class="${a.mean>=0?'w':'l'}"><b>${usd(a.mean)}</b></td><td class="mu">${x.N>1?usd(a.lo)+' to '+usd(a.hi):'-'}</td><td>${x.N>1?pv(a.pPos):'-'}</td><td>${x.N<10?'<span class="mu">too few trades</span>':ok?'<b class="w">Profitable (proven)</b>':a.mean>0?'<span class="mu">Positive, not proven</span>':'<span class="l">Not profitable</span>'}</td><td style="white-space:normal;max-width:360px">${best?esc(best.k).replace('  +  ',' and ')+' '+stB(best.status):'<span class="mu">none</span>'}</td></tr>`}).join(''),
  r5=sc.rows.filter(r=>r.hasAfter),W=sc.rows.filter(r=>r.ppc>0),Ls=sc.rows.filter(r=>r.ppc<0),lw=Ls.filter(r=>r.hasAfter),ww=W.filter(r=>r.hasAfter),
  rv=lw.length?lw.filter(r=>r.revEntry).length/lw.length:null,left=ww.length?ww.filter(r=>r.after>=Math.abs(r.pts)).length/ww.length:null,av=a=>a.length?paAvg(a).toFixed(1)+' pts':'-',
  chip2=(l,v)=>`<span class="chip2"><span class="mu">${l}</span> <b>${v}</b></span>`,
  sE=sc.edges.filter(e=>e.status!='Weak lead'),wE=sc.edges.filter(e=>e.status=='Weak lead'),sL=sc.leaks.filter(e=>e.status!='Weak warning'),wL=sc.leaks.filter(e=>e.status=='Weak warning');
 let ex='';const sp=PA.pat>=0&&sc.pats[PA.pat];
 if(sp){const rs=sp.rs.slice().sort((a,b)=>b.ppc-a.ppc),pick=[...rs.slice(0,6),...rs.slice(-6)].filter((r,i,a)=>a.indexOf(r)===i);
  ex=`<div class="cd2" id="pasel" style="margin-bottom:14px;border-color:#4c8dff"><h3>${esc(sp.k).replace('  +  ',' <b>and</b> ')} <span class="mu">| ${sp.st.n} trades | blue dot = entry, orange dot = exit, dashed box = signal candle, purple line = level | best and worst examples</span></h3><div style="display:flex;flex-wrap:wrap;gap:12px">`+
  pick.map(r=>{const ix=trades.indexOf(r.t);return `<div style="width:260px"><div ${ix>=0?`onclick="paOpen(${ix})" style="cursor:pointer"`:''}>${paMini(r)}</div><div class="mu" style="font-size:12px">${fmt(r.t.et)} | ${r.t.long?'LONG':'SHORT'} | <b class="${r.ppc>=0?'w':'l'}">${usd(r.ppc)}</b> per contract${ix>=0?' | click to open':''}</div></div>`}).join('')+'</div></div>'}
 box.innerHTML=head+`<div class="strip">${chip2('Accounts tested',res.names.length)}${chip2('Trades read',sc.N)}${chip2('Candles missing',cv.nobars+cv.gap)}${res.dup>0?chip2('Duplicate copy trades merged in the combined result',res.dup):''}${cv.other?chip2('Skipped (not MNQ)',cv.other):''}</div>
 <div class="cd2" style="overflow-x:auto;margin-bottom:14px"><h3>Each account and all combined <span class="mu">(click a row to look inside it)</span></h3><table class="rt"><tr><th>Account</th><th>Trades</th><th>Win %</th><th>Avg $ per contract</th><th>95% range</th><th>p (luck)</th><th>Overall</th><th>Strongest pattern found</th></tr>${rowsT}</table></div>
 <div class="cd2" style="margin-bottom:14px;border-color:#6d5efc"><h3 style="font-size:16px">${esc(sc.name)}: what the evidence says</h3><div style="font-size:14px;line-height:1.7">${paVerdict(sc)}</div></div>
 ${paSess(sc)}${paChecks(sc)}${ex}${paPatTable(sE,'Patterns with real evidence of making you money',sc.comb,'No pattern has real evidence of an edge yet. That is a normal and honest answer with a limited number of trades.')}${paPatTable(sL,'Patterns with real evidence of losing you money',sc.comb,'No pattern has real evidence of a leak yet.')}
 <details class="cd2" style="margin-bottom:14px"><summary style="cursor:pointer;font-weight:600">Weak leads and weak warnings (${wE.length+wL.length}): expected from luck alone, do not trade on these</summary><div class="mu" style="margin:8px 0;line-height:1.7">When hundreds of patterns are tried, a trader with no edge at all still finds some that look good. In my tests on simulated no-edge traders, at least one such lead appeared in over 80% of the analyses. Use these only to decide what to keep recording and testing.</div>${paPatTable(wE,'Weak leads',sc.comb,'None.')}${paPatTable(wL,'Weak warnings',sc.comb,'None.')}</details>
 <div class="cd2" style="margin-bottom:14px"><h3>Entries and exits, from the candles</h3><div class="strip" style="margin:0">${chip2('Avg drawdown on winners',av(W.map(r=>r.mae)))}${chip2('Avg drawdown on losers',av(Ls.map(r=>r.mae)))}${chip2('Avg best open profit, winners',av(W.map(r=>r.mfe)))}${chip2('Avg best open profit, losers',av(Ls.map(r=>r.mfe)))}${rv==null?'':chip2('Losers where price got back to my entry within 15 min',(rv*100).toFixed(0)+'%')}${left==null?'':chip2('Winners where price kept going past my exit',(left*100).toFixed(0)+'%')}</div></div>
 <details class="cd2"><summary style="cursor:pointer;font-weight:600">How to read this, and how the edge test works</summary><div class="mu" style="line-height:1.8;margin-top:8px"><b>Avg $ per contract</b> is your net result divided by contracts, so a 10-lot day and a 1-lot day count equally. <b>95% range</b>: the true average is probably somewhere in it; if it includes zero, there is no proof of an edge. <b>p (luck)</b>: the chance of a result this good if you had no edge at all. <b>q</b>: the same after allowing for the fact that hundreds of patterns were tested (many would look good by pure luck). <b>1st half / 2nd half</b>: your older and newer trades must both agree. <b>Accounts agreeing</b> (combined view): how many accounts show the same direction. <b>Confirmed edge</b> needs 30+ trades, a luck chance under 1%, a corrected q under 2%, both halves positive, and most accounts agreeing. <b>Probable</b> needs 20+ trades and q under 20% with the newer half positive. <b>Weak lead</b> or <b>Weak warning</b> means only that luck is under 5% before correcting for all the patterns tried, so treat it as something to watch, not as proof. The checks of your own method (bias, level, extension, doji, spinning top, the setup score) are tested as one small group, which needs less proof than the blind search over combinations, so your own ideas get a fair chance. Candidates are only ever corrected within their own group. <b>How reliable is this?</b> I tested the rules on 1,000 simulated traders with no edge at all per trade count: a Confirmed edge appeared by mistake in about 1 to 3% of analyses and a Probable edge in about 10 to 11%. With 400 trades, a real edge of $100 per contract on 8% of trades was found 84% of the time. With under about 150 trades per account, only large edges can be proven, so use the combined view and keep adding trades. These tests assume trades are independent and not wildly skewed. Setup checks: bias uses the method chosen above, a level is the previous day high/low, the day high/low before the move, or a swing level touched at least twice; an extension is the chosen number of points within the chosen candles; doji = body 10% or less of the candle, spinning top/bottom = body 30% or less with wicks on both sides. These are my reading of your method, so change the numbers above until they match how you see the chart.</div></details>`}
function showPatterns(){setView('pat');paRender();st('')}

/* ===== HABITS: size after losses, size jumps after a good day, giving profit back, fast re-entries ===== */
const HB={P:{minPeak:500,give:50,jump:1.5,up:1.5},res:null,scope:null,busy:0};
try{const x=JSON.parse(localStorage.hbP||'null');if(x)Object.assign(HB.P,x)}catch(e){}
const hbMed=a=>{if(!a.length)return 0;const s=a.slice().sort((p,q)=>p-q),m=s.length>>1;return s.length%2?s[m]:(s[m-1]+s[m])/2},hbSz=t=>+t.size||1,hbPpc=t=>net(t)/hbSz(t),hbLn=Math.log;
function hbAnalyse(T0,P){const T=T0.slice().sort((a,b)=>a.et-b.et||a.xt-b.xt),by=new Map();T.forEach(t=>{if(!by.has(t.day))by.set(t.day,[]);by.get(t.day).push(t)});const dl=[...by.keys()].sort(),pairs=[],days=[];
 for(const d of dl){const L=by.get(d);
  for(let i=0;i<L.length;i++){const t=L[i],cl=L.slice(0,i).filter(u=>u.xt<=t.et).sort((a,b)=>a.xt-b.xt);if(!cl.length)continue;const prev=cl[cl.length-1];let st=0;for(let j=cl.length-1;j>=0&&net(cl[j])<0;j--)st++;
   const r=hbSz(t)/hbSz(prev);pairs.push({t,prev,r,lr:hbLn(r),loss:net(prev)<0,win:net(prev)>0,gap:(t.et-prev.xt)/60,st,ppc:hbPpc(t),extra:hbPpc(t)*(hbSz(t)-hbSz(prev))})}
  const ex=L.slice().sort((a,b)=>a.xt-b.xt);let c=0,pk=0,pi=-1;ex.forEach((t,i)=>{c+=net(t);if(c>pk){pk=c;pi=i}});
  days.push({d,L,n:L.length,net:c,avg:paAvg(L.map(hbSz)),pk,pi,ex})}
 const AL=pairs.filter(p=>p.loss),AW=pairs.filter(p=>p.win),med=a=>hbMed(a.map(p=>p.r)),
  H1={nL:AL.length,nW:AW.length,mL:paAvg(AL.map(p=>p.r)),mW:paAvg(AW.map(p=>p.r)),dL:med(AL),dW:med(AW),upL:AL.length?AL.filter(p=>p.r>=P.up).length/AL.length:0,upW:AW.length?AW.filter(p=>p.r>=P.up).length/AW.length:0,w:welch(AL.map(p=>p.lr),AW.map(p=>p.lr))},
  U=AL.filter(p=>p.r>=P.up),Rst=AL.filter(p=>p.r<P.up);
 H1.U={n:U.length,st:edgeStats(U.map(p=>p.ppc)),sum:paSum(U.map(p=>net(p.t))),extra:paSum(U.map(p=>p.extra)),rest:edgeStats(Rst.map(p=>p.ppc)),w:welch(U.map(p=>p.ppc),Rst.map(p=>p.ppc))};
 const typ=hbMed(T.map(hbSz)),H2=[0,1,2,3].map(k=>{const q=k==3?pairs.filter(p=>p.st>=3):pairs.filter(p=>p.st==k),a=edgeStats(q.map(p=>p.ppc));return{k,n:q.length,sz:paAvg(q.map(p=>hbSz(p.t))),x:typ?paAvg(q.map(p=>hbSz(p.t)))/typ:0,wr:a.wr,m:a.mean,sum:paSum(q.map(p=>net(p.t)))}});
 const jd=[];for(let k=1;k<days.length;k++){const pr=days.slice(Math.max(0,k-10),k);if(pr.length<3)continue;const base=hbMed(pr.map(x=>x.avg)),r=days[k].avg/base;jd.push({...days[k],base,r,lr:hbLn(r),prev:days[k-1].net})}
 const JP=jd.filter(x=>x.prev>0),JL=jd.filter(x=>x.prev<0),big=JP.filter(x=>x.r>=P.jump),oth=JP.filter(x=>x.r<P.jump),
  H3={nP:JP.length,nL:JL.length,mP:paAvg(JP.map(x=>x.r)),mL:paAvg(JL.map(x=>x.r)),w:welch(JP.map(x=>x.lr),JL.map(x=>x.lr)),big,nbig:big.length,bigNet:paSum(big.map(x=>x.net)),bigAvg:paAvg(big.map(x=>x.net)),othAvg:paAvg(oth.map(x=>x.net)),nOth:oth.length,w2:welch(big.map(x=>x.net),oth.map(x=>x.net))};
 const up=days.filter(x=>x.pk>=P.minPeak),gb=up.filter(x=>x.net<=x.pk*(1-P.give/100)),det=gb.map(x=>{const a=x.ex.slice(0,x.pi+1),b=x.ex.slice(x.pi+1),gp=s=>{const g=[];for(let i=1;i<s.length;i++)g.push((s[i].et-s[i-1].xt)/60);return g};return{...x,a,b,nb:b.length,sa:paAvg(a.map(hbSz)),sb:b.length?paAvg(b.map(hbSz)):0,wb:b.length?b.filter(t=>net(t)>0).length/b.length:0,lost:x.net-x.pk,red:x.net<0}}),
  ds=det.filter(x=>x.nb>0&&x.sa>0).map(x=>hbLn(x.sb/x.sa)),
  H4={nUp:up.length,nGb:gb.length,det,lost:paSum(det.map(x=>x.lost)),red:det.filter(x=>x.red).length,nSz:ds.length,mSz:ds.length?Math.exp(paAvg(ds)):null,upSz:ds.filter(v=>v>hbLn(1.25)).length,t:ds.length>=5?edgeStats(ds):null,tr:paAvg(det.map(x=>x.nb))};
 const GL=pairs.filter(p=>p.loss).map(p=>p.gap),GW=pairs.filter(p=>p.win).map(p=>p.gap),F=AL.filter(p=>p.gap<=2),S=AL.filter(p=>p.gap>2),
  H5={mL:hbMed(GL),mW:hbMed(GW),fL:GL.length?GL.filter(g=>g<=2).length/GL.length:0,fW:GW.length?GW.filter(g=>g<=2).length/GW.length:0,F:{n:F.length,st:edgeStats(F.map(p=>p.ppc)),sum:paSum(F.map(p=>net(p.t))),rest:edgeStats(S.map(p=>p.ppc)),w:welch(F.map(p=>p.ppc),S.map(p=>p.ppc))}};
 return{N:T.length,nd:days.length,pairs:pairs.length,typ,H1,H2,H3,H4,H5}}
const hbVd=(w,n,hi)=>{if(n<10)return['mu','Too few trades to say.'];if(!w)return['mu','Not shown by your data'];if(w.p<.01&&n>=20)return[hi?'l':'w',hi?'Clear habit':'Clear opposite habit'];if(w.p<.05)return[hi?'l':'w',hi?'Likely habit':'Leans the other way'];return['mu','Not shown by your data']};
function hbRun(){hbRead();const names=acctNames(),res={};names.forEach(n=>res[n]=hbAnalyse(cmp.data[n],HB.P));HB.res=res;if(!HB.scope||!res[HB.scope])HB.scope=names[0];hbRender()}
function hbRead(){const g=i=>$(i)?+$(i).value:0,P=HB.P;P.minPeak=Math.max(50,g('hb_pk')||500);P.give=Math.min(100,Math.max(10,g('hb_gv')||50));P.jump=Math.max(1.1,g('hb_jp')||1.5);P.up=Math.max(1.1,g('hb_up')||1.5);try{localStorage.hbP=JSON.stringify(P)}catch(e){}}
function hbTagPick(n){HB.tagScope=n;hbRender()}
async function hbTagLoad(){await Promise.all(acctNames().map(async n=>{if(n==csvName||RH.nc[n])return;try{const r=await(await fetch('/api/notes_get',{method:'POST',body:JSON.stringify({folder:n})})).json();RH.nc[n]=r&&!r.error?r:{}}catch(e){}}));HB.tagLoaded=1}
function hbTagCard(){const nm=acctNames(),sc=HB.tagScope&&nm.includes(HB.tagScope)?HB.tagScope:'all',use=sc=='all'?nm:[sc],q=n=>JSON.stringify(n).replace(/"/g,'&quot;');
 const chips=['all'].concat(nm).map(n=>`<span class="chip ${n==sc?'on':''}" onclick="hbTagPick(${q(n)})">${n=='all'?'All logs together':esc(n)}</span>`).join('');
 let body;
 if(!HB.tagLoaded)body='<div class="mu">Loading your tags...</div>';
 else{let nT=0,sT=0,nTag=0;const st={};
  use.forEach(n=>{const N=rhNotes(n);(cmp.data[n]||[]).forEach(t=>{const v=net(t);nT++;sT+=v;const g=((N[nk(t)]||{}).tags)||[];if(g.length)nTag++;g.forEach(x=>{const o=st[x]??={n:0,w:0,s:0,by:{}};o.n++;o.s+=v;if(v>0)o.w++;o.by[n]=(o.by[n]||0)+1})})});
  const ks=Object.keys(st).sort((a,b)=>st[b].n-st[a].n),avg=nT?sT/nT:0;
  body=!ks.length?'<div class="mu" style="line-height:1.7">No tagged trades yet. In the Replay tab, open "My real trades", press the flag next to a trade and tick your habits. They will be counted here.</div>'
  :`<div class="mu" style="margin-bottom:8px;line-height:1.7">${nTag} of ${nT} trades tagged. Average of all trades here: <b class="${avg>=0?'w':'l'}">${usd(avg)}</b> each (net of fees). A habit whose average is below that is costing you; above it is helping.</div>
  <table class="rt"><tr><th>Habit</th><th>Trades</th><th>Win %</th><th>Net</th><th>Average per trade</th><th>Compared with all trades</th>${sc=='all'&&nm.length>1?'<th>In which logs</th>':''}</tr>${ks.map(g=>{const o=st[g],a=o.s/o.n,d=a-avg;return `<tr><td>${esc(g)}</td><td>${o.n}</td><td>${Math.round(o.w/o.n*100)}%</td><td class="${o.s>=0?'w':'l'}">${usd(o.s)}</td><td class="${a>=0?'w':'l'}">${usd(a)}</td><td class="${d>=0?'w':'l'}">${d>=0?'+':'-'}$${Math.abs(d).toFixed(2)} per trade</td>${sc=='all'&&nm.length>1?'<td class="mu">'+Object.entries(o.by).map(([n,c])=>esc(n)+' '+c).join(', ')+'</td>':''}</tr>`}).join('')}</table>
  <div class="mu" style="margin-top:8px;line-height:1.7">Small counts (under about 20 trades) can look like a pattern by chance. With copy trading, a trade you tagged in two logs is counted once in each.</div>`}
 return `<div class="cd2" style="margin-bottom:14px;border-color:#2e7d6b"><h3 style="font-size:16px">Your tagged habits <span class="mu" style="font-weight:400">(from the flags in Replay and the tags on each trade)</span></h3><div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 12px">${chips}</div>${body}</div>`}
function hbPick(n){HB.scope=n;hbRender()}
function hbRender(){const box=$('hb'),P=HB.P,R=HB.res,nm=cmp.data?acctNames():[];
 const head=`<div class="dh2"><div><h2 style="margin:0">Habits: what you repeat when it is going badly or well</h2><div class="mu" style="margin-top:4px;max-width:900px;line-height:1.6">Each account is read separately, because position size only means something inside one account (copy trading would double count). It looks for sizing up after a loss, a sudden size jump after a profitable day, giving a good day back, and rushing back in after a loss.</div></div><button class="on" onclick="hbRun()">Re-run</button></div>
 <div class="cd2" style="margin-bottom:14px;display:flex;gap:14px;flex-wrap:wrap;align-items:center" ><span class="mu">Counts as sizing up when size is at least <input class="pin" id="hb_up" type="number" min="1.1" step="0.1" value="${P.up}" style="width:58px"> times the last trade</span><span class="mu">size jump day: at least <input class="pin" id="hb_jp" type="number" min="1.1" step="0.1" value="${P.jump}" style="width:58px"> times your usual</span><span class="mu">gave back: was up at least $<input class="pin" id="hb_pk" type="number" min="50" step="50" value="${P.minPeak}" style="width:70px"> and lost at least <input class="pin" id="hb_gv" type="number" min="10" max="100" step="5" value="${P.give}" style="width:58px">% of it</span></div>`;
 if(!R){box.innerHTML=head+'<div class="cd2 mu" style="padding:30px">'+(cmp.loading?'Loading your accounts...':cmp.err?'Could not load: '+esc(cmp.err):'No saved trade logs yet. Open a CSV first.')+'</div>';return}
 if(!nm.length){box.innerHTML=head+'<div class="cd2 mu" style="padding:30px">No saved trade logs yet. Open a CSV first.</div>';return}
 const sum=nm.map(n=>{const r=R[n],a=r.H1,c=accCol(n);return `<tr class="cl" ${n==HB.scope?'style="background:#1a2030"':''} onclick="hbPick(${JSON.stringify(n).replace(/"/g,'&quot;')})"><td><i class="dot" style="background:${c}"></i> ${esc(n)}</td><td>${r.N}</td><td>${r.nd}</td><td>${a.nL>=5?a.mL.toFixed(2)+'x vs '+a.mW.toFixed(2)+'x':'-'}</td><td>${a.U.n} <span class="mu">(${usd(a.U.extra)})</span></td><td>${r.H3.nbig}</td><td>${r.H4.nGb} <span class="mu">(${usd(r.H4.lost)})</span></td><td>${(r.H5.fL*100).toFixed(0)}%</td></tr>`}).join(''),
 r=R[HB.scope],A=r.H1,B=r.H2,C=r.H3,D=r.H4,E=r.H5,x2=v=>v.toFixed(2)+'x',pc=v=>(v*100).toFixed(0)+'%',
 tag=(c,t)=>`<b class="${c}">${t}</b>`,
 v1=A.nL<10?['mu','Too few trades after a loss to say.']:hbVd(A.w,Math.min(A.nL,A.nW),A.mL>A.mW),
 v3=hbVd(C.w,Math.min(C.nP,C.nL),C.mP>C.mL),
 v4=D.nUp<3?['mu','Too few winning days to say.']:D.nGb==0?['w','You did not give back a big day in this data.']:D.t&&D.t.pPos<.05&&D.mSz>1?['l','Likely habit: you size up after your peak, then give it back']:['l',D.nGb+' day'+(D.nGb>1?'s':'')+' where a good day was given back'],
 v5=hbVd(E.F.w&&E.F.n>=5?{p:E.F.w.p}:null,E.F.n,E.F.w&&E.F.w.diff<0);
 const cost=A.U.extra+D.lost;
 const hab=(t,v,body)=>`<div class="cd2" style="margin-bottom:14px"><h3 style="font-size:15px">${t} <span class="${v[0]}" style="margin-left:8px">${v[1]}</span></h3>${body}</div>`;
 box.innerHTML=head+hbTagCard()+`<div class="cd2" style="overflow-x:auto;margin-bottom:14px"><h3>All accounts at a glance <span class="mu">(click a row to open it)</span></h3><table class="rt"><tr><th>Account</th><th>Trades</th><th>Days</th><th>Size after a loss vs after a win</th><th>Sized up after a loss (money effect)</th><th>Size jump days after a profit day</th><th>Good days given back (amount)</th><th>Back in within 2 min of a loss</th></tr>${sum}</table></div>
 <div class="cd2" style="margin-bottom:14px;border-color:#6d5efc"><h3 style="font-size:16px">${esc(HB.scope)}: ${r.N} trades on ${r.nd} days, usual size ${r.typ} contract${r.typ==1?'':'s'}</h3><div style="line-height:1.8;font-size:14px">Sizing up right after a loss: ${tag(v1[0],v1[1])}. Size after a profitable day: ${tag(v3[0],v3[1])}. Rough money effect of the extra contracts you took after losses: <b class="${A.U.extra>=0?'w':'l'}">${usd(A.U.extra)}</b>. Profit handed back on good days: <b class="l">${usd(D.lost)}</b> (${D.nGb} of ${D.nUp} days that were up $${P.minPeak}+).</div></div>`+
 hab('1. Do you size up after a loss?',v1,`<table class="rt"><tr><th></th><th>Trades</th><th>Typical size vs the trade before</th><th>Sized up (${P.up}x or more)</th></tr><tr><td>After a loss</td><td>${A.nL}</td><td><b>${A.nL?x2(A.mL):'-'}</b> <span class="mu">(middle ${A.nL?x2(A.dL):'-'})</span></td><td>${A.nL?pc(A.upL):'-'}</td></tr><tr><td>After a win</td><td>${A.nW}</td><td><b>${A.nW?x2(A.mW):'-'}</b> <span class="mu">(middle ${A.nW?x2(A.dW):'-'})</span></td><td>${A.nW?pc(A.upW):'-'}</td></tr></table>
 <div class="mu" style="margin:8px 0;line-height:1.7">Difference tested with a luck check: ${A.w?'p = '+pv(A.w.p):'not enough trades'}. ${A.U.n?`<br>The <b>${A.U.n}</b> times you sized up after a loss: win rate ${pc(A.U.st.wr)}, average ${usd(A.U.st.mean)} per contract, net ${usd(A.U.sum)}. Your other trades after a loss: ${A.U.rest.n?usd(A.U.rest.mean)+' per contract':'-'}${A.U.w?` (p = ${pv(A.U.w.p)})`:''}. The extra contracts alone made or lost about <b class="${A.U.extra>=0?'w':'l'}">${usd(A.U.extra)}</b>.`:''}</div>
 <table class="rt"><tr><th>Before this trade</th><th>Trades</th><th>Avg size</th><th>Size vs your usual</th><th>Win %</th><th>Avg $/contract</th><th>Net</th></tr>${B.map(b=>`<tr><td>${['No loss just before','1 loss in a row','2 losses in a row','3+ losses in a row'][b.k]}</td><td>${b.n}</td><td>${b.n?b.sz.toFixed(1):'-'}</td><td>${b.n?x2(b.x):'-'}</td><td>${b.n?pc(b.wr):'-'}</td><td class="${b.m>=0?'w':'l'}">${b.n?usd(b.m):'-'}</td><td class="${b.sum>=0?'w':'l'}">${b.n?usd(b.sum):'-'}</td></tr>`).join('')}</table>`)+
 hab('2. Do you jump in size after a profitable day?',v3,`<table class="rt"><tr><th></th><th>Days</th><th>Avg size vs your usual (last 10 days)</th></tr><tr><td>Day after a profit day</td><td>${C.nP}</td><td><b>${C.nP?x2(C.mP):'-'}</b></td></tr><tr><td>Day after a losing day</td><td>${C.nL}</td><td><b>${C.nL?x2(C.mL):'-'}</b></td></tr></table>
 <div class="mu" style="margin:8px 0;line-height:1.7">Luck check on the difference: ${C.w?'p = '+pv(C.w.p):'not enough days'}. Days after a profit day where your size was ${P.jump}x your usual or more: <b>${C.nbig}</b>${C.nbig?`, averaging <b class="${C.bigAvg>=0?'w':'l'}">${usd(C.bigAvg)}</b> a day (total ${usd(C.bigNet)}) against ${C.nOth?`<b class="${C.othAvg>=0?'w':'l'}">${usd(C.othAvg)}</b>`:'-'} on your other days after a profit day${C.w2?` (p = ${pv(C.w2.p)})`:''}`:''}.</div>
 ${C.nbig?`<table class="rt"><tr><th>Day</th><th>Day before</th><th>Avg size</th><th>Your usual</th><th>Times usual</th><th>That day</th></tr>${C.big.slice(-10).reverse().map(x=>`<tr><td>${dlab(x.d)}</td><td class="w">${usd(x.prev)}</td><td>${x.avg.toFixed(1)}</td><td>${x.base.toFixed(1)}</td><td>${x2(x.r)}</td><td class="${x.net>=0?'w':'l'}"><b>${usd(x.net)}</b></td></tr>`).join('')}</table>`:''}`)+
 hab('3. Do you give a good day back and tilt?',v4,`<div class="strip" style="margin:0 0 10px"><span class="chip2"><span class="mu">Days up $${P.minPeak}+ at some point</span> <b>${D.nUp}</b></span><span class="chip2"><span class="mu">Gave back ${P.give}%+ of it</span> <b>${D.nGb}</b></span><span class="chip2"><span class="mu">Ended the day red</span> <b>${D.red}</b></span><span class="chip2"><span class="mu">Total handed back</span> <b class="l">${usd(D.lost)}</b></span>${D.mSz!=null?`<span class="chip2"><span class="mu">Size after the peak vs before</span> <b>${x2(D.mSz)}</b>${D.t?` <span class="mu">(p = ${pv(D.t.pPos)})</span>`:''}</span>`:''}${D.nGb?`<span class="chip2"><span class="mu">Trades taken after the peak</span> <b>${D.tr.toFixed(1)}</b> a day</span>`:''}</div>
 ${D.nGb?`<table class="rt"><tr><th>Day</th><th>Peak</th><th>Final</th><th>Handed back</th><th>Trades after peak</th><th>Avg size before to after</th><th>Win % after peak</th></tr>${D.det.slice().sort((a,b)=>a.lost-b.lost).slice(0,12).map(x=>`<tr><td>${dlab(x.d)}</td><td class="w">${usd(x.pk)}</td><td class="${x.net>=0?'w':'l'}">${usd(x.net)}</td><td class="l"><b>${usd(x.lost)}</b></td><td>${x.nb}</td><td>${x.sa.toFixed(1)} to ${x.nb?x.sb.toFixed(1):'-'}</td><td>${x.nb?pc(x.wb):'-'}</td></tr>`).join('')}</table>`:'<div class="mu">No days matched. Lower the amounts above to look at smaller days.</div>'}`)+
 hab('4. Do you rush back in after a loss?',v5,`<table class="rt"><tr><th></th><th>Typical wait before next trade</th><th>Back in within 2 minutes</th></tr><tr><td>After a loss</td><td><b>${E.mL.toFixed(1)} min</b></td><td>${pc(E.fL)}</td></tr><tr><td>After a win</td><td><b>${E.mW.toFixed(1)} min</b></td><td>${pc(E.fW)}</td></tr></table><div class="mu" style="margin-top:8px;line-height:1.7">Trades taken within 2 minutes of a loss: <b>${E.F.n}</b>${E.F.n?`, average ${usd(E.F.st.mean)} per contract, net ${usd(E.F.sum)}, against ${E.F.rest.n?usd(E.F.rest.mean):'-'} when you waited longer${E.F.w?` (p = ${pv(E.F.w.p)})`:''}.`:'.'}</div>`)+
 `<details class="cd2"><summary style="cursor:pointer;font-weight:600">How to read this</summary><div class="mu" style="line-height:1.8;margin-top:8px">A "trade" here is one row of your export. If you add to a position in pieces, those rows can look like sizing up, so check the examples before drawing conclusions. Only trades on the same trading day are compared, and the "trade before" is the last one that had already closed. <b>p</b> is the chance of seeing a gap this big by luck alone; four habits are tested, so only trust p under 0.01 as clear, and 0.01 to 0.05 as a lead. <b>Money effect of the extra contracts</b> = for each trade where you sized up, its result per contract times the extra contracts you took. It is an estimate of what the larger size added or cost, not a promise about the future. Small samples (under about 20 trades or days) can show a habit by chance or hide a real one.</div></details>`}
async function showHabits(){setView('hab');RH.nc={};HB.tagLoaded=0;if(cmp.data)hbRun();else hbRender();st('');await loadAccts();hbRun();await hbTagLoad();hbRender()}
/* ===== PLAN: pre-market analysis before the NY open, and day-end review ===== */
const PM={inst:'MNQ',fb:null,lastFull:0,dh:0,vw:{lv:1,lc:1,ial:0,leg:1},lvx:{every:5,busy:0,rtt:0,rtts:[],at:0,lag:null,err:'',note:'',newest:0,n:0},tf:'15m',date:'',asof:'latest',B:null,end:0,lv:null,plan:null,all:{},built:0,busy:0,ch:null,tm:null,sv:null,sum:null},PM_TF={'1m':1,'5m':5,'15m':15,'30m':30,'1h':60,'4h':240},PM_N={'1m':150,'5m':150,'15m':120,'30m':100,'1h':90,'4h':60},PM_NY='America/New_York',PM_BIAS=['Bullish','Bearish','Neutral','No view'],PM_FOL=['Yes','Partly','No'];
const pmNyAt=(D,h,m)=>{const L=Date.parse(D+'T00:00:00Z')/1000+h*3600+m*60;let u=L-off(PM_NY,L*1000);u=L-off(PM_NY,u*1000);return u},pmDow=D=>new Date(D+'T12:00:00Z').getUTCDay(),pmAdd=(D,k)=>new Date(Date.parse(D+'T12:00:00Z')+k*86400000).toISOString().slice(0,10),pmWk=D=>[0,6].includes(pmDow(D)),
 pmToday=()=>{let D=new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date());while(pmWk(D))D=pmAdd(D,1);return D},
 pmEnd=()=>{const now=Math.floor(Date.now()/1000);if(PM.asof=='open')return Math.min(now,pmNyAt(PM.date,9,30));if(PM.date==pmToday())return now;return Math.min(now,pmNyAt(PM.date,17,0))},
 pmTm=(s,tz)=>new Intl.DateTimeFormat('en-GB',{timeZone:tz,day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(s*1000)),
 pmF=v=>v==null?'-':(+v).toFixed(2);
function pmAgg(b,m){const s=m*60,o=[],nc={};for(const x of b){const h=Math.floor(x.time/3600);nc[h]??=off(PM_NY,h*3600000);const u=Math.floor((x.time+nc[h]-64800)/s)*s+64800-nc[h],L=o[o.length-1];if(L&&L.u==u){if(x.high>L.high)L.high=x.high;if(x.low<L.low)L.low=x.low;L.close=x.close;L.v+=x.volume||0}else o.push({u,open:x.open,high:x.high,low:x.low,close:x.close,v:x.volume||0})}return o}
function pmLevels(B,D,end){const open=pmNyAt(D,9,30),hl=(a,b)=>{const q=B.filter(x=>x.time>=a&&x.time<b);return q.length?{hi:Math.max(...q.map(x=>x.high)),lo:Math.min(...q.map(x=>x.low)),close:q[q.length-1].close,n:q.length}:null};
 let pd=null,pdD='';for(let k=1;k<=6&&!pd;k++){const d=pmAdd(D,-k);if(pmWk(d))continue;const r=hl(pmNyAt(d,9,30),pmNyAt(d,16,0));if(r&&r.n>=120){pd=r;pdD=d}}
 return{on:hl(pmNyAt(pmAdd(D,-1),18,0),Math.min(end,open)),pd,pdD}}
function pmSummary(B,end){const E=B[B.length-1].time+60,live=end-E<300,out={};for(const k in PM_TF){const c=pmAgg(B,PM_TF[k]),L=c[c.length-1],done=L.u+PM_TF[k]*60<=E||!live,lc=done?L:c[c.length-2],fm=done?null:L;out[k]={c,lc,fm}}return{out,price:B[B.length-1].close,E,live}}
async function pmBars(){if(PM.busy)return;if(needLogin()){needKey();return}const say=m=>{const e=$('pm_s');if(e){e.textContent=m;e.className='mu'}};PM.busy=1;say('Loading candles from TopstepX...');
 try{const end=pmEnd(),r=await fetch('/api/bars',{method:'POST',body:JSON.stringify({username:$('u').value.trim(),apiKey:$('k').value.trim(),symbol:'',instrument:PM.inst,start:Math.floor(end/86400)*86400-10*86400,end:end+60})}),d=await r.json();if(d.error)throw new Error(d.error);const B=d.bars.filter(x=>x.time<end);if(B.length<60)throw new Error('Not enough candles came back (market closed, or too early for this date).');
  PM.B=B;PM.end=end;PM.fb=null;PM.lastFull=Date.now();PM.lv=pmLevels(B,PM.date,end);PM.sum=pmSummary(B,end);PM.sum.contract=d.contract;say('Candles up to '+pmTm(PM.sum.E,'Asia/Kolkata')+' IST / '+pmTm(PM.sum.E,PM_NY)+' New York.');pmShow();pmLiveUI()}
 catch(e){say(e.message);$('pm_s').className='err'}PM.busy=0}
function pmShow(){if(!PM.sum)return;const S=PM.sum,tz=$('disptz').value;
 $('pm_strip').innerHTML=`<div class="cd2" style="padding:10px 14px"><div class="mu">Current price</div><div style="font-size:22px;font-weight:700" id="pm_px">${pmF(PM.fb?PM.fb.close:S.price)}</div><div class="mu" style="font-size:11px">${esc(S.contract||PM.inst)}</div></div>`+Object.keys(PM_TF).map(k=>{const o=S.out[k],c=o.lc;if(!c)return '';const up=c.close>=c.open,cl=up?'w':'l',t=c.u+PM_TF[k]*60;return `<div class="cd2 cl" onclick="pmTf('${k}')" style="padding:10px 14px;cursor:pointer;${k==PM.tf?'border-color:#4c8dff;background:#1a2030':''}"><div class="mu">${k} last close</div><div style="font-size:22px;font-weight:700" class="${cl}">${pmF(c.close)}</div><div class="mu" style="font-size:11px">${up?'up':'down'} ${pmF(Math.abs(c.close-c.open))} | closed ${pmTm(t,'Asia/Kolkata').slice(7)} IST / ${pmTm(t,PM_NY).slice(7)} NY${o.fm?` | forming: ${pmF(o.fm.close)}`:''}</div></div>`}).join('');
 const lv=PM.lv,ch=(l,v)=>v?`<span class="chip2"><span class="mu">${l}</span> <b>${pmF(v.hi)}</b> / <b>${pmF(v.lo)}</b></span>`:'';
 $('pm_lv').innerHTML=ch('Overnight high / low (from 18:00 NY)',lv.on)+(lv.pd?ch('Previous day '+dlab(lv.pdD)+', 9:30-16:00 NY, high / low',lv.pd)+`<span class="chip2"><span class="mu">Previous day close</span> <b>${pmF(lv.pd.close)}</b></span>`:'');
 document.querySelectorAll('#pm_tf button').forEach(b=>b.classList.toggle('on',b.dataset.k==PM.tf));pmDraw();snUI();setTimeout(snCheck,300)}

/* ----- live price on the Plan chart ----- */
function pmLiveOn(){return curView=='plan'&&!document.hidden&&PM.sum&&PM.asof=='latest'&&PM.date==pmToday()&&!PM.busy&&PM.lvx.every>0}
async function pmLiveRun(){const X=PM.lvx;let wait=2000;
 if(pmLiveOn()&&!X.busy){X.busy=1;const t0=performance.now();try{const r=await(await fetch('/api/live',{method:'POST',body:JSON.stringify({username:$('u').value.trim(),apiKey:$('k').value.trim(),minutes:30,instrument:PM.inst})})).json();if(r.error)throw new Error(r.error);const rtt=Math.round(performance.now()-t0);X.rtts.push(rtt);if(X.rtts.length>20)X.rtts.shift();X.rtt=rtt;X.err='';pmLiveApply(r)}catch(e){X.err=e.message;pmLiveUI()}X.busy=0;wait=Math.max(1000,X.every*1000-(performance.now()-t0))}
 else if(pmLiveOn())wait=1000;setTimeout(pmLiveRun,wait)}
function pmLiveApply(r){const X=PM.lvx,bars=r.bars||[],B=PM.B;X.at=Date.now();X.n++;
 if(!bars.length||!B||!B.length){X.lag=null;X.note='TopstepX returned no candles for the last 30 minutes (market closed?).';pmLiveUI();return}
 const last=bars[bars.length-1],fb=last.time+60>r.now?last:null,done=fb?bars.slice(0,-1):bars;let added=0;
 for(const x of done){const L=B[B.length-1];if(x.time>L.time){B.push(x);added++}else{for(let i=B.length-1;i>=Math.max(0,B.length-40);i--){if(B[i].time==x.time){B[i]=x;break}}}}
 PM.fb=fb;X.note='';X.newest=last.time;X.isLive=!!fb;X.lag=Math.max(0,Math.floor(r.now/60)*60-last.time);
 if(added&&PM.sum){const c=PM.sum.contract;PM.end=r.now;PM.lv=pmLevels(B,PM.date,r.now);PM.sum=pmSummary(B,r.now);PM.sum.contract=c;pmShow()}else pmTick();
 pmLiveUI()}
function pmTick(){try{pqTick()}catch(e){}const C=PM.cur,S=PM.sum;if(!C||!S||!PM.B)return;const m=PM_TF[PM.tf],fb=PM.fb,a=pmAgg(PM.B.slice(-(m+5)).concat(fb?[fb]:[]),m),L=a[a.length-1];const px=fb?fb.close:S.price;[$('pm_px'),$('pm_mini')].forEach(e=>{if(e)e.textContent=pmF(px)});if(!L)return;
 const dz=$('disptz').value,h=Math.floor(L.u/3600),d={time:L.u+off(dz,h*3600000),open:L.open,high:L.high,low:L.low,close:L.close,u:L.u,v:L.v},D=C.data,E=D[D.length-1];if(E&&d.time<E.time)return;try{C.se.update(d)}catch(e){return}if(E&&E.time==d.time)D[D.length-1]=d;else{D.push(d);C.us.push(L.u);DR.dirty=1}if(HT.o.on)DR.dirty=1}
function pmLiveUI(){const el=$('pm_live');if(!el)return;const X=PM.lvx;if(!X.every){el.innerHTML='<span class="mu">Live updates are off.</span>';return}
 if(X.err){el.innerHTML='<span class="l">Live feed error: '+esc(X.err)+'</span>';return}
 if(!X.at){el.innerHTML='<span class="mu">'+(pmLiveOn()?'Connecting...':'Live updates run for today, with "The latest (now)" chosen.')+'</span>';return}
 if(X.note){el.innerHTML='<span style="color:#ffb74d">'+esc(X.note)+'</span>';return}
 const avg=X.rtts.length?Math.round(X.rtts.reduce((a,b)=>a+b,0)/X.rtts.length):0,tz=$('disptz').value,t=new Intl.DateTimeFormat('en-GB',{timeZone:tz,hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(new Date(X.at)),nw=new Intl.DateTimeFormat('en-GB',{timeZone:tz,hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(X.newest*1000));
 let c,tx;if(X.isLive){c='#26a69a';tx='LIVE'}else if(X.lag<=60){c='#26a69a';tx='LIVE (candle by candle)'}else{c='#ffb74d';tx='DELAYED '+Math.round(X.lag/60)+' min'}
 el.innerHTML=`<span style="color:${c}"><b>&#9679; ${tx}</b></span> <span class="mu">checked ${t} | newest candle ${nw} | round trip ${X.rtt} ms (average ${avg} ms) | every ${X.every}s${!X.isLive&&X.lag<=60?' | TopstepX sends each candle only after its minute ends, so the price moves once a minute':''}</span>`}
function pmLiveSet(v){PM.lvx.every=+v;try{localStorage.pmLiveS=v}catch(e){}pmLiveUI()}
function pmData(){PM.dh=PM.dh?0:1;try{localStorage.pmDh=PM.dh}catch(e){}pmDataUI()}
function pmDataUI(){const d=$('pm_data'),b=$('pm_db');if(!d)return;d.style.display=PM.dh?'none':'block';b.innerHTML=PM.dh?'&#9656; Show data panel':'&#9662; Hide data panel';b.classList.toggle('on',!PM.dh);setTimeout(pmFit,30)}
function pmVwTog(){const e=$('pm_vw');e.style.display=e.style.display=='none'?'block':'none'}
function pmVw(){const g=k=>$('pm_vw_'+k).checked?1:0;PM.vw={lv:g('lv'),lc:g('lc'),ial:g('ial'),leg:g('leg')};try{localStorage.pmVw=JSON.stringify(PM.vw)}catch(e){}pmVwUI();if(PM.sum){pmDraw();pmTick()}}
function pmVwUI(){['lv','lc','ial','leg'].forEach(k=>{const c=$('pm_vw_'+k);if(c)c.checked=!!PM.vw[k]});const l=$('pm_leg');if(l)l.style.display=PM.vw.leg?'':'none'}
function pmInst(v){if(!INST[v]||v==PM.inst)return;PM.inst=v;try{localStorage.pmInst=v}catch(e){}const e=$('pm_in');if(e)e.value=v;PM.sum=null;PM.B=null;PM.fb=null;PM.lv=null;PM.cur=null;if(PM.ch){try{PM.ch.remove()}catch(x){}PM.ch=null}PM.lvx.lag=null;PM.lvx.newest=0;PM.lvx.isLive=0;if(PM.built&&curView=='plan')pmBars()}
function pmTf(k){PM.tf=k;try{localStorage.pmTf=k}catch(e){}pmShow();htfUI()}
function pmDraw(){const S=PM.sum;if(!S)return;const k=PM.tf,c=S.out[k].c,dz=$('disptz').value,oc={},up=$('cup').value,dn=$('cdn').value,lc=S.out[k].lc,el=$('pm_ch'),lv=PM.lv;
 const data=c.map(x=>{const h=Math.floor(x.u/3600);oc[h]??=off(dz,h*3600000);return{time:x.u+oc[h],open:x.open,high:x.high,low:x.low,close:x.close,u:x.u,v:x.v}});
 let C=PM.cur;const fresh=!C||C.tf!=k||!PM.ch;
 if(fresh){if(PM.ch){try{PM.ch.remove()}catch(e){}}const W=Math.max(500,el.clientWidth||700),ch=PM.ch=LightweightCharts.createChart(el,{width:W,height:pmH(),layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:13},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:84},timeScale:{timeVisible:true,secondsVisible:false,rightOffset:6}}),
  se=ch.addCandlestickSeries({upColor:up,downColor:dn,wickUpColor:up,wickDownColor:dn,borderUpColor:up,borderDownColor:dn,borderVisible:false});C=PM.cur={tf:k,ch,se,lines:[]};csApply(ch,se)}
 C.data=data;C.us=data.map(x=>x.u);C.s=PM_TF[k]*60;C.se.setData(data);C.lines.forEach(l=>{try{C.se.removePriceLine(l)}catch(e){}});C.lines=[];
 const pl=(p,col,t,ls)=>{if(p!=null)C.lines.push(C.se.createPriceLine({price:p,color:col,lineStyle:ls??2,lineWidth:1,title:t}))};
 if(lc&&PM.vw.lc){pl(lc.close,'#4c8dff','Last '+k+' close',0);const d=data.find(x=>x.u==lc.u);C.lcm=d?[{time:d.time,position:'aboveBar',color:'#4c8dff',shape:'arrowDown',text:'Last close '+pmF(lc.close)}]:[]}else C.lcm=[];
 if(PM.vw.lv&&lv.on){pl(lv.on.hi,'#b388ff','ON high');pl(lv.on.lo,'#b388ff','ON low')}if(PM.vw.lv&&lv.pd){pl(lv.pd.hi,'#ffb74d','PD high');pl(lv.pd.lo,'#ffb74d','PD low');pl(lv.pd.close,'#8b93a7','PD close',1)}
 if(fresh){const n=Math.min(PM_N[k],data.length);C.ch.timeScale().setVisibleLogicalRange({from:data.length-n,to:data.length+5})}pmTrMk();pmApplyMarkers();piRefresh();DR.dirty=1;pqDraw();if(PM.fb)pmTick()}
/* ===== Plan: four charts at once, each with its own timeframe ===== */
const PQ={on:0,tfs:['5m','15m','1h','4h'],c:[],key:'',ro:0};
try{PQ.on=+localStorage.pqOn||0;const t=JSON.parse(localStorage.pqTf||'null');if(t&&t.length==4&&t.every(k=>PM_TF[k]))PQ.tfs=t}catch(e){}
function pqH(){return Math.max(270,Math.round((innerHeight-250)/2))}
function pqLay(n){PQ.on=n==4?1:0;try{localStorage.pqOn=PQ.on}catch(e){}pqUI();if(PQ.on)pqDraw();else{pqKill();pmFit();DR.dirty=1}}
function pqUI(){const o=$('pm_one'),q=$('pm_quad');if(!o||!q)return;o.style.display=PQ.on?'none':'flex';q.style.display=PQ.on?'grid':'none';document.querySelectorAll('#pm_ly button').forEach(b=>b.classList.toggle('on',+b.dataset.n==(PQ.on?4:1)));const t=$('pm_tf');if(t)t.style.display=PQ.on?'none':'flex'}
function pqKill(){PQ.c.forEach(C=>{try{C&&C.ch.remove()}catch(e){}});PQ.c=[];PQ.key='';const q=$('pm_quad');if(q)q.innerHTML=''}
function pqSetTf(i,v){if(!PM_TF[v])return;PQ.tfs[i]=v;try{localStorage.pqTf=JSON.stringify(PQ.tfs)}catch(e){}pqDraw()}
function pqBuild(){const q=$('pm_quad');if(!q)return;pqKill();const H=pqH();q.innerHTML=[0,1,2,3].map(i=>`<div style="border:1px solid #232938;border-radius:6px;overflow:hidden;min-width:0"><div style="display:flex;align-items:center;gap:8px;padding:4px 8px;background:#12151c"><select onchange="pqSetTf(${i},this.value)">${Object.keys(PM_TF).map(k=>`<option value="${k}" ${k==PQ.tfs[i]?'selected':''}>${k}</option>`).join('')}</select><span class="mu" id="pq_i${i}" style="font-size:12px"></span></div><div style="position:relative"><div id="pq_ch${i}" style="width:100%;height:${H}px"></div><canvas id="pq_cv${i}" style="position:absolute;left:0;top:0;pointer-events:none;z-index:5"></canvas></div></div>`).join('');
 const up=$('cup').value,dn=$('cdn').value;
 PQ.c=[0,1,2,3].map(i=>{const el=$('pq_ch'+i),ch=LightweightCharts.createChart(el,{width:Math.max(300,el.clientWidth||500),height:H,layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:12},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:70},timeScale:{timeVisible:true,secondsVisible:false,rightOffset:6}}),se=ch.addCandlestickSeries({upColor:up,downColor:dn,wickUpColor:up,wickDownColor:dn,borderUpColor:up,borderDownColor:dn,borderVisible:false});csApply(ch,se);ch.timeScale().subscribeVisibleLogicalRangeChange(()=>pqSched());return{ch,se,lines:[],data:[],us:[],tf:'',s:60,sig:'',k:''}});
 if(!PQ.ro){PQ.ro=1;new ResizeObserver(()=>pqFit()).observe(q)}}
function pqFit(){if(!PQ.on||!PQ.c.length)return;const H=pqH();PQ.c.forEach((C,i)=>{const el=$('pq_ch'+i);if(!el||el.clientWidth<200)return;el.style.height=H+'px';C.ch.resize(el.clientWidth,H,true)});pqSched()}
function pqDraw(){if(!PQ.on||!PM.sum||curView!='plan')return;const S=PM.sum;if(PQ.c.length!=4||!$('pq_ch0'))pqBuild();
 const dz=$('disptz').value,lv=PM.lv,key=PM.inst+'|'+PM.date+'|'+PM.asof;
 PQ.c.forEach((C,i)=>{const k=PQ.tfs[i],o=S.out[k];if(!o)return;const oc={},data=o.c.map(x=>{const h=Math.floor(x.u/3600);oc[h]??=off(dz,h*3600000);return{time:x.u+oc[h],open:x.open,high:x.high,low:x.low,close:x.close,u:x.u,v:x.v}}),fresh=C.tf!=k||PQ.key!=key;
  C.tf=k;C.s=PM_TF[k]*60;C.data=data;C.us=data.map(x=>x.u);C.se.setData(data);C.lines.forEach(l=>{try{C.se.removePriceLine(l)}catch(e){}});C.lines=[];
  const pl=(p,col,t,ls)=>{if(p!=null)C.lines.push(C.se.createPriceLine({price:p,color:col,lineStyle:ls??2,lineWidth:1,title:t}))};
  if(PM.vw.lv&&lv){if(lv.on){pl(lv.on.hi,'#b388ff','ON high');pl(lv.on.lo,'#b388ff','ON low')}if(lv.pd){pl(lv.pd.hi,'#ffb74d','PD high');pl(lv.pd.lo,'#ffb74d','PD low');pl(lv.pd.close,'#8b93a7','PD close',1)}}
  if(fresh){const n=Math.min(PM_N[k],data.length);C.ch.timeScale().setVisibleLogicalRange({from:data.length-n,to:data.length+5})}
  });
 PQ.key=key;pqFit();pqSched()}
function pqTick(){if(!PQ.on||!PQ.c.length||!PM.B||!PM.sum)return;const dz=$('disptz').value;PQ.c.forEach(C=>{if(!C.tf||!C.data.length)return;const m=PM_TF[C.tf],a=pmAgg(PM.B.slice(-(m+5)).concat(PM.fb?[PM.fb]:[]),m),L=a[a.length-1];if(!L)return;const h=Math.floor(L.u/3600),d={time:L.u+off(dz,h*3600000),open:L.open,high:L.high,low:L.low,close:L.close,u:L.u,v:L.v},D=C.data,E=D[D.length-1];if(E&&d.time<E.time)return;try{C.se.update(d)}catch(e){return}if(E&&E.time==d.time)D[D.length-1]=d;else{D.push(d);C.us.push(L.u)}});pqSched()}
function pqPaint(i){const C=PQ.c[i],cv=$('pq_cv'+i),el=$('pq_ch'+i);if(!C||!cv||!el||!C.data.length)return;const W=el.clientWidth,H=el.clientHeight,dpr=devicePixelRatio||1;if(W<50||H<50)return;if(cv.width!=Math.round(W*dpr)||cv.height!=Math.round(H*dpr)){cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr);cv.style.width=W+'px';cv.style.height=H+'px'}
 const g=cv.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);let pw=70,th=28;try{pw=C.ch.priceScale('right').width()||70}catch(e){}try{th=C.ch.timeScale().height()||28}catch(e){}
 const PW=W-pw,PH=H-th,sk=DX.ov;g.save();g.beginPath();g.rect(0,0,PW,PH);g.clip();DX.ov={ch:C.ch,se:C.se,data:C.data,us:C.us,s:C.s};try{sxDraw(g,PW,PH)}catch(e){}try{if(!DR.hide&&PM.dr)PM.dr.forEach(sh=>{try{drShape(g,sh,PW,PH,false)}catch(e){}})}catch(e){}DX.ov=sk;g.restore()}
let pqRaf=0;function pqSched(){if(!PQ.on||pqRaf)return;pqRaf=requestAnimationFrame(()=>{pqRaf=0;if(!PQ.on||curView!='plan')return;PQ.c.forEach((C,i)=>{try{pqPaint(i)}catch(e){}})})}
setInterval(()=>{if(!PQ.on||curView!='plan'||!PQ.c.length)return;let ch=0;PQ.c.forEach(C=>{try{const r=C.ch.timeScale().getVisibleLogicalRange(),sg=(r?r.from.toFixed(2)+'|'+r.to.toFixed(2):'')+'|'+(C.se.coordinateToPrice(0)||0).toFixed(3)+'|'+(C.se.coordinateToPrice(300)||0).toFixed(3)+'|'+C.data.length+'|'+(SX.v||0)+'|'+(PM.dr?PM.dr.length:0)+'|'+(DR.hide?1:0);if(sg!=C.sig){C.sig=sg;ch=1}}catch(e){}});if(ch)pqSched()},250);
/* ===== Automatic snapshots of the Plan chart: 9:25 NY and 12:30 NY, in 5m, 15m and 30m ===== */
const SN={busy:0,d:'',snaps:{},slots:[{k:'pre',h:9,m:25,t:'Before the NY open',c:'9:25 NY'},{k:'mid',h:12,m:30,t:'Three hours after the open',c:'12:30 NY'}],tfs:[5,15,30]};
const snKey=(sl,m)=>PM.inst+'-'+sl.k+'-'+m;
async function snLoad(){const d=PM.date,i=PM.inst;if(!d)return;try{const r=await(await fetch('/api/plan_snap_get',{method:'POST',body:JSON.stringify({date:d})})).json();if(PM.date==d){SN.snaps=r.snaps||{};SN.d=d+'|'+i}}catch(e){}snUI()}
function snHave(sl){return SN.tfs.every(m=>SN.snaps[snKey(sl,m)])}
function snCut(sl){return pmNyAt(PM.date,sl.h,sl.m)}
function snStatus(sl){const cut=snCut(sl),now=Math.floor(Date.now()/1000);if(snHave(sl)){const x=SN.snaps[snKey(sl,SN.tfs[0])];return 'Saved '+pmTm(x.ts,'Asia/Kolkata')+' IST (candles up to '+pmTm(cut,PM_NY).slice(-5)+' NY)'}
 if(now<cut)return 'Will be taken by itself at '+sl.c+' ('+pmTm(cut,'Asia/Kolkata').slice(-5)+' IST) while this page is open';
 if(!PM.B||!PM.sum)return 'Waiting for the candles to load';const L=PM.B[PM.B.length-1];if(L.time<cut-180)return 'Needs candles up to '+sl.c+' (choose "The latest (now)" under Candles up to)';return 'Taking it...'}
function snUI(){const el=$('pm_snapc');if(!el)return;const inst=PM.inst;
 el.innerHTML=`<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><h3 style="margin:0">Automatic snapshots</h3><span class="mu">${esc(PM.inst)} | ${esc(dlab(PM.date||''))} | taken by themselves at 9:25 and 12:30 New York time, in 5m, 15m and 30m. If the page was closed, they are made from the saved candles the next time you open this day.</span></div>`+
 SN.slots.map(sl=>`<div style="margin-top:12px"><div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap"><b>${sl.t} (${sl.c})</b><span class="mu" style="font-size:12px">${esc(snStatus(sl))}</span><button onclick="snRetake('${sl.k}')" style="padding:2px 10px" title="Make this snapshot again from the candles now loaded">Retake</button></div><div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:6px">${SN.tfs.map(m=>{const x=SN.snaps[snKey(sl,m)];return x?`<img src="${x.img}" onclick="snOpen('${snKey(sl,m)}')" title="Click to enlarge" style="width:100%;border:1px solid #232938;border-radius:8px;cursor:zoom-in">`:`<div class="mu" style="border:1px dashed #2a3350;border-radius:8px;padding:26px 10px;text-align:center">${m}m: not taken yet</div>`}).join('')}</div></div>`).join('')}
function snOpen(k){const x=SN.snaps[k];if(!x)return;let o=$('sn_box');if(!o){o=document.createElement('div');o.id='sn_box';o.style.cssText='position:fixed;inset:0;z-index:200;background:#000d;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:10px;cursor:zoom-out';o.onclick=()=>o.style.display='none';document.body.appendChild(o)}
 o.innerHTML=`<img src="${x.img}" style="max-width:94vw;max-height:88vh;border-radius:8px"><a href="${x.img}" download="${esc(PM.date)}-${esc(k)}.jpg" onclick="event.stopPropagation()" style="color:#8cb4ff">Download this picture</a>`;o.style.display='flex'}
async function snRetake(k){const sl=SN.slots.find(x=>x.k==k);if(!sl)return;if(!PM.B||!PM.sum||PM.B[PM.B.length-1].time<snCut(sl)-180){toast('The candles up to '+sl.c+' are not loaded. Choose "The latest (now)" first.');return}await snGen(sl,true)}
function snCheck(){if(SN.busy||curView!='plan'||!PM.B||!PM.sum||!PM.date||typeof LightweightCharts=='undefined')return;if(SN.d!=PM.date+'|'+PM.inst){if(!SN.loading){SN.loading=1;snLoad().then(()=>{SN.loading=0;snCheck()})}return}
 const now=Math.floor(Date.now()/1000);for(const sl of SN.slots){if(snHave(sl))continue;const cut=snCut(sl);if(now<cut+3)continue;const L=PM.B[PM.B.length-1];if(L.time<cut-180)continue;const has=PM.B.some(x=>x.time>=cut-60&&x.time<cut);if(!has&&now<cut+90)continue;snGen(sl,false);return}}
async function snGen(sl,force){if(SN.busy)return;SN.busy=1;const d=PM.date,inst=PM.inst;try{const cut=snCut(sl),Bc=PM.B.filter(x=>x.time<cut);if(Bc.length<30)throw new Error('few candles');
  for(const m of SN.tfs){if(!force&&SN.snaps[snKey(sl,m)])continue;const img=await snRender(Bc,m,cut,sl),rec={img,ts:Math.floor(Date.now()/1000),cut};
   await fetch('/api/plan_snap_put',{method:'POST',body:JSON.stringify({date:d,key:snKey(sl,m),img,ts:rec.ts,cut})});if(PM.date==d&&PM.inst==inst){SN.snaps[snKey(sl,m)]=rec;snUI()}}
  if(PM.date==d)toast('Snapshots saved for '+sl.c+' ('+inst+')')}catch(e){SN.err=e.message;console.log('snapshot failed',e)}SN.busy=0;snUI()}
async function snRender(Bc,m,cut,sl){const W=1040,H=600,dz=$('disptz').value,cs=pmAgg(Bc,m),N={5:110,15:90,30:80}[m],oc={},up=$('cup').value,dn=$('cdn').value;
 const div=document.createElement('div');div.style.cssText='position:fixed;left:-12000px;top:0;width:'+W+'px;height:'+H+'px';document.body.appendChild(div);
 const ch=LightweightCharts.createChart(div,{width:W,height:H,layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:13},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:84},timeScale:{timeVisible:true,secondsVisible:false,rightOffset:6}}),
  se=ch.addCandlestickSeries({upColor:up,downColor:dn,wickUpColor:up,wickDownColor:dn,borderUpColor:up,borderDownColor:dn,borderVisible:false});csApply(ch,se);
 const data=cs.map(x=>{const h=Math.floor(x.u/3600);oc[h]??=off(dz,h*3600000);return{time:x.u+oc[h],open:x.open,high:x.high,low:x.low,close:x.close,u:x.u}});se.setData(data);
 const lv=pmLevels(Bc,PM.date,cut),pl=(p,col,t,ls)=>{if(p!=null)se.createPriceLine({price:p,color:col,lineStyle:ls??2,lineWidth:1,title:t})};
 if(lv.on){pl(lv.on.hi,'#b388ff','ON high');pl(lv.on.lo,'#b388ff','ON low')}if(lv.pd){pl(lv.pd.hi,'#ffb74d','PD high');pl(lv.pd.lo,'#ffb74d','PD low');pl(lv.pd.close,'#8b93a7','PD close',1)}
 ch.timeScale().setVisibleLogicalRange({from:Math.max(0,data.length-N),to:data.length+6});
 await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
 const shot=ch.takeScreenshot(),hd=Math.round(38*shot.width/W),out=document.createElement('canvas');out.width=shot.width;out.height=shot.height+hd;const g=out.getContext('2d'),k=shot.width/W;
 g.fillStyle='#0f1115';g.fillRect(0,0,out.width,out.height);g.fillStyle='#e6e9f2';g.font=(15*k)+'px sans-serif';g.textBaseline='middle';
 g.fillText(PM.inst+'  '+m+'m  |  '+dlab(PM.date)+'  |  '+sl.t+' ('+sl.c+')  |  candles up to '+pmTm(cut-60,PM_NY).slice(-5)+' NY',12*k,hd/2);g.drawImage(shot,0,hd);
 try{if(!DR.hide&&PM.dr&&PM.dr.length){DX.ov={ch,se,data,us:data.map(x=>x.u),s:m*60};g.save();g.translate(0,hd);g.scale(k,k);g.beginPath();g.rect(0,0,W-84,H-28);g.clip();PM.dr.forEach(sh=>{try{drShape(g,sh,W-84,H-28,false)}catch(e){}});g.restore()}}catch(e){}finally{DX.ov=null}
 const url=out.toDataURL('image/jpeg',.8);try{ch.remove()}catch(e){}div.remove();return url}
setInterval(()=>{try{snCheck()}catch(e){}},12000);
/* ===== My own trades of the Plan day, drawn on the Plan chart ===== */
const PMT={src:'auto'};try{PMT.src=localStorage.pmTs||'auto'}catch(e){}
function pmTrSrc(){if(PMT.src=='off')return null;const o=rrSrcs();return o.find(x=>x[0]==PMT.src)||o[0]||null}
function pmTrList(){const s=pmTrSrc();return s?s[2].filter(t=>iRoot(t.sym)==PM.inst&&t.day==PM.date).sort((a,b)=>a.et-b.et):[]}
function pmTrUI(){const e=$('pm_ts');if(!e)return;const o=rrSrcs(),s=pmTrSrc();e.innerHTML='<option value="off">Off</option>'+o.map(x=>`<option value="${esc(x[0])}">${esc(x[1])}</option>`).join('');e.value=PMT.src=='off'?'off':(s?s[0]:'off')}
function pmTrSet(v){PMT.src=v;try{localStorage.pmTs=v}catch(e){}pmTrRe()}
function pmTrRe(){pmTrMk();pmApplyMarkers();DR.dirty=1}
function pmTrIdx(C,t){const u=C.us;if(!u.length||t<u[0]||t>=u[u.length-1]+C.s)return -1;let a=0,b=u.length-1;while(a<b){const m=(a+b+1)>>1;if(u[m]<=t)a=m;else b=m-1}return a}
function pmTrMk(){const C=PM.cur,sm=$('pm_tsum');if(!C||!C.us){return}C.tm=[];C.tl=[];const L=pmTrList(),usd=v=>(v>0?'+':'')+rpUsd(v),lb=L.length<=15;
 L.forEach(t=>{const i=pmTrIdx(C,t.et),j=pmTrIdx(C,t.xt);if(i<0&&j<0)return;const n=net(t),col=n>=0?'#26a69a':'#ef5350';
  if(i>=0)C.tm.push({time:C.data[i].time,position:t.long?'belowBar':'aboveBar',color:'#ffb74d',shape:t.long?'arrowUp':'arrowDown',text:lb?(t.long?'L ':'S ')+t.size:''});
  if(j>=0)C.tm.push({time:C.data[j].time,position:t.long?'aboveBar':'belowBar',color:col,shape:'circle',text:lb?usd(n):''});
  C.tl.push({i,j,ep:t.ep,xp:t.xp,col})});
 if(sm){if(!L.length){sm.innerHTML=PMT.src=='off'?'':'<span class="mu">No '+PM.inst+' trades on this day in the chosen log.</span>'}else{const tot=L.reduce((a,t)=>a+net(t),0),w=L.filter(t=>net(t)>0).length;sm.innerHTML=`<span class="mu">${L.length} trade${L.length>1?'s':''}, ${w} won, net</span> <b class="${tot>=0?'w':'l'}">${usd(tot)}</b>`}}}
function trDraw(g,PW,PH){const C=PM.cur;if(!C||!C.tl||!C.tl.length)return;const ts=C.ch.timeScale();g.save();g.lineWidth=1.5;g.setLineDash([5,4]);
 C.tl.forEach(q=>{if(q.i<0||q.j<0)return;const xa=ts.logicalToCoordinate(q.i),xb=ts.logicalToCoordinate(q.j),ya=C.se.priceToCoordinate(q.ep),yb=C.se.priceToCoordinate(q.xp);if([xa,xb,ya,yb].some(v=>v==null))return;g.strokeStyle=q.col;g.globalAlpha=.85;g.beginPath();g.moveTo(xa,ya);g.lineTo(xb,yb);g.stroke();g.setLineDash([]);g.fillStyle='#ffb74d';g.beginPath();g.arc(xa,ya,3,0,7);g.fill();g.fillStyle=q.col;g.beginPath();g.arc(xb,yb,3,0,7);g.fill();g.setLineDash([5,4])});g.restore()}
/* ===== Higher-timeframe candles drawn hollow on a lower-timeframe Plan chart ===== */
const HT_TF=[5,15,30,60,240],HT_NM={5:'5m',15:'15m',30:'30m',60:'1h',240:'4h'},htfDef=()=>({ver:2,on:1,tf:{5:0,15:1,30:1,60:0,240:0},col:{5:'#ffd54f',15:'#4c8dff',30:'#ff9800',60:'#ab47bc',240:'#26c6da'},mode:'tf',up:'#26a69a',dn:'#ef5350',w:1.5,ls:'solid',fill:0,fade:.6,wick:0,wk:{5:0,15:0,30:0,60:0,240:0},bw:100,n:0,lbl:1,left:0,open:0,range:0}),HT={o:htfDef(),nc:{},loaded:0};
function htfLoad(){if(HT.loaded)return;HT.loaded=1;try{const v=JSON.parse(localStorage.pmHtf||'null');if(v){const d=htfDef(),m={tf:{...d.tf,...(v.tf||{})},col:{...d.col,...(v.col||{})},wk:{...d.wk,...(v.wk||(v.wick?{5:1,15:1,30:1,60:1,240:1}:{}))}};HT.o=(v.ver||0)>=2?{...d,...v,...m}:{...d,on:v.on==null?1:v.on,...m}}}catch(e){}}
function htfSave(){try{localStorage.pmHtf=JSON.stringify(HT.o)}catch(e){}}
function htfTog(){const e=$('pm_hc');const o=e.style.display=='none';if(o)htfUI();e.style.display=o?'block':'none'}
function htfUI(){const e=$('pm_hc');if(!e)return;htfLoad();const o=HT.o,m=PM_TF[PM.cur?PM.cur.tf:PM.tf]||5,byTf=o.mode=='tf';
 const sel=(id,opts,v,fn)=>`<select id="${id}" onchange="${fn||'htfSet()'}">${opts.map(x=>`<option value="${x[0]}" ${String(x[0])==String(v)?'selected':''}>${x[1]}</option>`).join('')}</select>`,
 row=(l,c,dim)=>`<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;opacity:${dim?.4:1}"><span class="mu" style="font-size:12.5px">${l}</span><span>${c}</span></div>`,
 chk=(id,v,l)=>`<label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" id="${id}" ${v?'checked':''} onchange="htfSet()"> ${l}</label>`,
 col=(id,v)=>`<input type="color" id="${id}" value="${v}" oninput="htfSet()" style="width:30px;height:22px;padding:0;border:0;background:none;vertical-align:middle">`;
 e.innerHTML=chk('hc_on',o.on,'<b>Show higher-timeframe candles</b> (hollow, drawn over the chart)')+`<div class="mu" style="margin:6px 0 2px">Which higher timeframes${byTf?', border colour':''} and high / low wick (each one separately)</div>`+HT_TF.map(h=>{const ok=h>m&&h%m==0;return `<div style="display:flex;align-items:center;gap:8px;opacity:${ok?1:.4}"><input type="checkbox" id="hc_t${h}" ${o.tf[h]?'checked':''} ${ok?'':'disabled'} onchange="htfSet()"><span style="width:30px">${HT_NM[h]}</span><span style="opacity:${byTf?1:.35}">${col('hc_c'+h,o.col[h])}</span><label style="flex-direction:row;display:flex;gap:4px;align-items:center;margin-left:4px" title="Draw the high and low wick of this timeframe's candle"><input type="checkbox" id="hc_k${h}" ${o.wk[h]?'checked':''} ${ok?'':'disabled'} onchange="htfSet()"> wick</label><span class="mu" style="font-size:11px">${ok?'':'needs a lower chart timeframe'}</span></div>`}).join('')
 +`<div style="border-top:1px solid #232938;margin:8px 0 4px"></div>`
 +row('Border colour comes from',sel('hc_mode',[['tf','The timeframe (colours above)'],['dir','Direction (up / down)']],o.mode,'htfSet(1)'))
 +row(byTf?'Inside tint: up / down colour':'Up colour / down colour',col('hc_up',o.up)+' '+col('hc_dn',o.dn))
 +row('Inside colour',sel('hc_fill',[[0,'Hollow (none)'],[0.05,'Faint tint'],[0.1,'Light tint'],[0.2,'Medium tint'],[0.3,'Strong tint']],o.fill))
 +row('Border thickness',sel('hc_w',[[1,'Thin'],[1.5,'Normal'],[2,'Thick'],[3,'Very thick'],[4,'Extra thick']],o.w))
 +row('Border style',sel('hc_ls',[['solid','Solid'],['dashed','Dashed'],['dotted','Dotted']],o.ls))
 +row('Candles shown',sel('hc_n',[[0,'All on screen'],[1,'Only the forming one'],[2,'Last 2'],[3,'Last 3'],[5,'Last 5'],[10,'Last 10']],o.n))
 +row('Closed candles',sel('hc_fade',[[1,'Full strength'],[0.6,'Faded'],[0.35,'Very faded'],[0.2,'Barely visible']],o.fade))
 +row('Body width',sel('hc_bw',[[100,'Full period'],[80,'80%'],[60,'60%'],[40,'40%'],[25,'25%']],o.bw))
 +row('Labels',sel('hc_lbl',[[0,'None'],[1,'Forming candle only'],[2,'Every candle']],o.lbl))
 +chk('hc_range',o.range,'Faint box around the full high to low range')+chk('hc_open',o.open,'Dotted line from the forming candle\'s open')+chk('hc_left',o.left,'Show time left to close on the forming candle')
 +`<div style="margin-top:8px"><button onclick="htfReset()">Reset to defaults</button></div>`}
function htfSet(redraw){const o=HT.o,g=i=>$(i),on=i=>g(i)&&g(i).checked?1:0;o.ver=2;o.on=on('hc_on');HT_TF.forEach(h=>{if(!g('hc_t'+h).disabled)o.tf[h]=on('hc_t'+h);o.col[h]=g('hc_c'+h).value;if(g('hc_k'+h)&&!g('hc_k'+h).disabled)o.wk[h]=on('hc_k'+h)});o.mode=g('hc_mode').value;o.up=g('hc_up').value;o.dn=g('hc_dn').value;o.w=+g('hc_w').value;o.ls=g('hc_ls').value;o.fill=+g('hc_fill').value;o.fade=+g('hc_fade').value;o.bw=+g('hc_bw').value;o.n=+g('hc_n').value;o.lbl=+g('hc_lbl').value;['left','open','range'].forEach(k=>{o[k]=on('hc_'+k)});htfSave();DR.dirty=1;if(redraw)htfUI()}
function htfReset(){const c=HT.o.col;HT.o={...htfDef(),col:{...c}};htfSave();htfUI();DR.dirty=1}
function htfU(u,h){const k=Math.floor(u/3600),nc=HT.nc[k]??=off(PM_NY,k*3600000),s=h*60;return Math.floor((u+nc-64800)/s)*s+64800-nc}
function htfGroups(D,h,lo,hi){let a=lo;while(a>0&&htfU(D[a-1].u,h)==htfU(D[a].u,h))a--;let b=hi;while(b<D.length-1&&htfU(D[b+1].u,h)==htfU(D[b].u,h))b++;
 const gs=[];let cur=null;for(let i=a;i<=b;i++){const x=D[i],u=htfU(x.u,h);if(!cur||cur.u!=u){cur={u,a:i,b:i,o:x.open,h:x.high,l:x.low,c:x.close};gs.push(cur)}else{cur.b=i;if(x.high>cur.h)cur.h=x.high;if(x.low<cur.l)cur.l=x.low;cur.c=x.close}}return gs.filter(q=>q.b>=lo&&q.a<=hi)}
function htfDraw(g,PW,PH){htfLoad();const o=HT.o,C=PM.cur;if(!o.on||!C||!C.data||!C.data.length)return;const m=PM_TF[C.tf],D=C.data,ts=C.ch.timeScale(),r=ts.getVisibleLogicalRange();if(!r)return;
 const act=HT_TF.filter(h=>o.tf[h]&&h>m&&h%m==0);if(!act.length)return;
 const lo=Math.max(0,Math.floor(r.from)-1),hi=Math.min(D.length-1,Math.ceil(r.to)+1),x0=ts.logicalToCoordinate(0),x1=ts.logicalToCoordinate(1),bs=(x0!=null&&x1!=null&&x1>x0)?x1-x0:6,py=v=>{const y=C.se.priceToCoordinate(v);return y==null?null:Math.round(y)},sx=v=>Math.round(v)+.5,now=Math.floor(Date.now()/1000),dash=o.ls=='dashed'?[7,4]:o.ls=='dotted'?[2,3]:[];
 g.save();g.font='11px sans-serif';
 act.slice().reverse().forEach((h,ri)=>{const rank=act.length-1-ri;let gs=htfGroups(D,h,lo,hi);if(o.n>0)gs=gs.slice(-o.n);
  gs.forEach((q,qi)=>{const xa=ts.logicalToCoordinate(q.a),xb=ts.logicalToCoordinate(q.b);if(xa==null||xb==null)return;const yO=py(q.o),yC=py(q.c),yH=py(q.h),yL=py(q.l);if([yO,yC,yH,yL].some(v=>v==null))return;
   const live=qi==gs.length-1&&q.b==D.length-1,up=q.c>=q.o,color=o.mode=='dir'?(up?o.up:o.dn):o.col[h],tint=o.mode=='dir'?color:(up?o.up:o.dn),full=xb-xa+bs,w=Math.max(4,full*o.bw/100),cx=(xa+xb)/2,xl=sx(cx-w/2),xr=sx(cx+w/2),top=Math.min(yO,yC)+.5,bot=Math.max(yO,yC)+.5,hgt=Math.max(bot-top,1);
   g.globalAlpha=live?1:o.fade;g.strokeStyle=color;g.fillStyle=color;g.lineWidth=o.w;g.setLineDash(dash);
   if(o.range){g.save();g.globalAlpha=g.globalAlpha*.5;g.setLineDash([3,3]);g.lineWidth=1;g.strokeRect(xl,Math.min(yH,yL)+.5,xr-xl,Math.abs(yL-yH));g.restore()}
   if(o.fill>0){g.save();g.globalAlpha=g.globalAlpha*o.fill;g.fillStyle=tint;g.fillRect(xl,top,xr-xl,hgt);g.restore()}
   if(o.wk[h]){g.beginPath();g.moveTo(sx(cx),yH+.5);g.lineTo(sx(cx),top);g.moveTo(sx(cx),top+hgt);g.lineTo(sx(cx),yL+.5);g.stroke()}
   g.strokeRect(xl,top,xr-xl,hgt);
   if(o.open&&live){g.save();g.globalAlpha=.7;g.setLineDash([2,4]);g.lineWidth=1;g.beginPath();g.moveTo(xl,yO+.5);g.lineTo(PW,yO+.5);g.stroke();g.restore()}
   if((o.lbl==2||(o.lbl==1&&live))||(o.left&&live)){let t=o.lbl==2||(o.lbl==1&&live)?HT_NM[h]+' '+(up?'\u25B2':'\u25BC'):'';if(o.left&&live){const rem=Math.max(0,q.u+h*60-now);if(rem>0&&rem<=h*60)t+=(t?' ':'')+Math.floor(rem/60)+':'+String(rem%60).padStart(2,'0')+' left'}
    if(t){g.setLineDash([]);g.fillStyle=color;g.textBaseline='bottom';const ty=top-3-rank*12;g.fillText(t,Math.max(2,xl+2),ty<12?bot+14+rank*12:ty)}}})});
 g.restore()}
function pmFill(){const p=PM.plan||{pre:{},eod:{}},pr=p.pre||{},ed=p.eod||{};PM.dr=JSON.parse(JSON.stringify(p.draw||[]));DR.sel=null;DR.undo=[];DR.redo=[];DR.draft=null;DR.meas=null;DR.dirty=1;const v=(i,x)=>{if($(i))$(i).value=x||''};v('pm_lvl',pr.levels);v('pm_plan',pr.plan);v('pm_obs',pr.obs);v('pm_what',ed.what);v('pm_concl',ed.concl);v('pm_next',ed.next);
 document.querySelectorAll('#pm_bias button').forEach(b=>b.classList.toggle('on',b.dataset.k==pr.bias));document.querySelectorAll('#pm_fol button').forEach(b=>b.classList.toggle('on',b.dataset.k==ed.followed));
 $('pm_snap').innerHTML=pr.snap?`<div class="mu" style="font-size:12px;margin-top:4px">What you saw when you last saved this (${pmTm(pr.snap.ts,'Asia/Kolkata')} IST): price <b>${pmF(pr.snap.price)}</b> | ${Object.keys(pr.snap.closes).map(k=>k+' <b>'+pmF(pr.snap.closes[k])+'</b>').join(' | ')}</div>`:'';
 const prev=Object.keys(PM.all).filter(d=>d<PM.date&&PM.all[d].eod&&PM.all[d].eod.next).sort().pop();$('pm_rem').innerHTML=prev?`<div class="cd2" style="border-color:#ffb74d;margin-bottom:10px;padding:10px 14px"><div class="mu">Note to yourself from ${dlab(prev)}</div><div style="white-space:pre-wrap;margin-top:4px">${esc(PM.all[prev].eod.next)}</div></div>`:'';$('pm_sv').textContent=p.upd?'Saved '+pmTm(p.upd,'Asia/Kolkata')+' IST':'Not saved yet';pmNoteUI()}
function pmPickB(k){const b=document.querySelector('#pm_bias button.on');const same=b&&b.dataset.k==k;document.querySelectorAll('#pm_bias button').forEach(x=>x.classList.toggle('on',!same&&x.dataset.k==k));pmDirty()}
function pmPickF(k){const b=document.querySelector('#pm_fol button.on');const same=b&&b.dataset.k==k;document.querySelectorAll('#pm_fol button').forEach(x=>x.classList.toggle('on',!same&&x.dataset.k==k));pmDirty()}
function pmDirty(){PM.dirty=1;$('pm_sv').textContent='Typing...';clearTimeout(PM.tm);PM.tm=setTimeout(pmSave,900)}
async function pmFlush(){if(PM.dirty){clearTimeout(PM.tm);await pmSave()}}
async function pmSave(){if(!PM.dirty)return;PM.dirty=0;const g=i=>$(i).value.trim(),sel=id=>{const b=document.querySelector(id+' button.on');return b?b.dataset.k:''},old=PM.plan||{},D=PM.date,
  pre={bias:sel('#pm_bias'),levels:g('pm_lvl'),plan:g('pm_plan'),obs:g('pm_obs'),snap:old.pre&&old.pre.snap};
 if(PM.sum&&D==pmToday()&&Math.floor(Date.now()/1000)<pmNyAt(D,9,30)){pre.snap={ts:Math.floor(Date.now()/1000),price:PM.sum.price,closes:Object.fromEntries(Object.keys(PM_TF).filter(k=>PM.sum.out[k].lc).map(k=>[k,PM.sum.out[k].lc.close]))}}
 const p={pre,eod:{followed:sel('#pm_fol'),what:g('pm_what'),concl:g('pm_concl'),next:g('pm_next')},upd:Math.floor(Date.now()/1000),draw:PM.dr},empty=!PM.dr.length&&!pre.bias&&!pre.levels&&!pre.plan&&!pre.obs&&!p.eod.followed&&!p.eod.what&&!p.eod.concl&&!p.eod.next;
 try{if(empty){await fetch('/api/plan_del',{method:'POST',body:JSON.stringify({date:D})});delete PM.all[D];PM.plan=null;$('pm_sv').textContent='Empty, nothing saved'}
  else{const r=await(await fetch('/api/plan_save',{method:'POST',body:JSON.stringify({date:D,plan:p})})).json();if(r.error)throw new Error(r.error);PM.all[D]=p;PM.plan=p;$('pm_sv').textContent='Saved '+pmTm(p.upd,'Asia/Kolkata')+' IST'}
  pmHist()}catch(e){PM.dirty=1;$('pm_sv').textContent='Could not save: '+e.message}}
async function pmLoadPlan(){try{const r=await(await fetch('/api/plan_list',{method:'POST',body:'{}'})).json();PM.all=r.plans||{}}catch(e){}PM.plan=PM.all[PM.date]||null;pmFill();pmHist()}
function pmHist(){const ks=Object.keys(PM.all).sort().reverse().slice(0,40),c=x=>x=='Yes'?'w':x=='No'?'l':'mu';$('pm_h').innerHTML=ks.length?`<table class="rt"><tr><th>Day</th><th>Bias</th><th>Followed plan?</th><th>Plan</th><th>Conclusion</th></tr>${ks.map(d=>{const p=PM.all[d],a=p.pre||{},e=p.eod||{};return `<tr class="cl" onclick="pmGo('${d}')" ${d==PM.date?'style="background:#1a2030"':''}><td>${dlab(d)}</td><td>${esc(a.bias||'-')}</td><td class="${c(e.followed)}">${esc(e.followed||'-')}</td><td style="white-space:normal;max-width:340px">${esc((a.plan||'').slice(0,110))}</td><td style="white-space:normal;max-width:340px">${esc((e.concl||'').slice(0,110))}</td></tr>`}).join('')}</table>`:'<div class="mu">Nothing saved yet. Your plans and reviews will be listed here.</div>'}
async function pmGo(D){await pmFlush();PM.date=D;$('pm_d').value=D;$('pm_dl').textContent=dlab(D);PM.sum=null;PM.plan=PM.all[D]||null;pmFill();pmHist();pmBars()}
function pmStep(k){let D=pmAdd(PM.date,k);while(pmWk(D))D=pmAdd(D,k);pmGo(D)}
function pmBuild(){PM.date=pmToday();try{PM.tf=localStorage.pmTf||PM.tf}catch(e){}const ta=(i,l,h,ph)=>`<div class="mu" style="margin:10px 0 4px">${l}</div><textarea id="${i}" oninput="pmDirty()" placeholder="${ph||''}" style="width:100%;height:${h}px;box-sizing:border-box;resize:vertical"></textarea>`;
 $('pm').innerHTML=`<div class="dh2"><div><h2 style="margin:0">Plan: before the NY open, and after the close</h2><div class="mu" style="margin-top:4px;max-width:900px;line-height:1.6">The latest closed candle on each timeframe, straight from TopstepX. Write your plan and observations before 9:30 New York, then your conclusions at the end of the day. Everything saves by itself.</div></div></div>
 <div class="cd2" style="margin-bottom:14px;display:flex;gap:12px;flex-wrap:wrap;align-items:center"><button onclick="pmStep(-1)">&larr; Previous day</button><b id="pm_dl" style="min-width:150px;text-align:center">${dlab(PM.date)}</b><input type="date" id="pm_d" class="pin" value="${PM.date}" style="width:140px" onchange="pmGo(this.value)"><button onclick="pmStep(1)">Next day &rarr;</button>
 <label class="mu" style="flex-direction:row;align-items:center;gap:6px">Candles up to <select id="pm_a" onchange="PM.asof=this.value;pmBars()"><option value="latest">The latest (now)</option><option value="open">NY open, 9:30</option></select></label><button onclick="pmBars()">Refresh</button><label class="mu" style="flex-direction:row;align-items:center;gap:6px">Live price <select id="pm_ls" onchange="pmLiveSet(this.value)"><option value="0">Off</option><option value="2">every 2 s</option><option value="5">every 5 s</option><option value="10">every 10 s</option><option value="30">every 30 s</option></select></label><span class="chip2" title="Current price"><span class="mu">Price</span> <b id="pm_mini">-</b></span><label class="mu" style="flex-direction:row;align-items:center;gap:6px">Instrument <select id="pm_in" onchange="pmInst(this.value)"><option value="MNQ">MNQ</option><option value="MES">MES</option><option value="MGC">MGC</option></select></label><button id="pm_db" onclick="pmData()">&#9662; Hide data panel</button><span id="pm_s" class="mu"></span><div id="pm_live" style="flex-basis:100%;font-size:12.5px"></div></div>
 <div id="pm_data"><div id="pm_strip" class="strip" style="margin-top:0"></div><div id="pm_lv" class="strip" style="margin-top:0"></div></div>
 <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start"><div style="flex:1 1 640px;min-width:0"><div style="display:flex;gap:6px;margin-bottom:8px;align-items:center;flex-wrap:wrap"><div id="pm_tf" style="display:flex;gap:6px">${Object.keys(PM_TF).map(k=>`<button data-k="${k}" onclick="pmTf('${k}')">${k}</button>`).join('')}</div><div id="pm_ly" style="display:flex;gap:6px;margin-left:6px"><button data-n="1" onclick="pqLay(1)" title="One big chart">1 chart</button><button data-n="4" onclick="pqLay(4)" title="Four charts, each with its own timeframe">4 charts</button></div><label class="mu" style="flex-direction:row;align-items:center;gap:6px;margin-left:8px" title="Show your own trades for this day on the chart">My trades <select id="pm_ts" onchange="pmTrSet(this.value)" style="max-width:220px"></select></label><span id="pm_tsum" style="font-size:13px"></span><span style="position:relative;margin-left:8px"><button id="pm_vwb" onclick="pmVwTog()">View &#9662;</button><div id="pm_vw" class="cd2" style="display:none;position:absolute;z-index:30;top:36px;left:0;padding:12px 16px;line-height:2;white-space:nowrap"><div class="mu" style="margin-bottom:4px">Show on the chart</div><label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" id="pm_vw_lv" onchange="pmVw()"> Overnight and previous-day levels (purple, orange)</label><label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" id="pm_vw_lc" onchange="pmVw()"> Last closed candle line and arrow (blue)</label><label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" id="pm_vw_ial" onchange="pmVw()"> Price labels of indicators (boxes on the price scale)</label><label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" id="pm_vw_leg" onchange="pmVw()"> Indicator list at the top left (eye icons)</label></div></span><button onclick="sxTog(this)" title="Highlight trading sessions. You can edit them">Sessions &#9662;</button><button onclick="csTog(this)" title="Candle colours, background, grid, crosshair and price scale">Chart settings &#9662;</button><span style="position:relative"><button id="pm_hcb" onclick="htfTog()" title="Show how a 15m or 30m candle forms while you look at a lower timeframe">HTF candles &#9662;</button><div id="pm_hc" class="cd2" style="display:none;position:absolute;z-index:31;top:36px;left:0;padding:12px 16px;width:390px;line-height:1.9;max-height:70vh;overflow:auto"></div></span><button id="pm_nb" onclick="pmNotes()" style="margin-left:auto" title="Open or hide the notes panel (Alt+N)">Notes</button></div>
 <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:8px" class="mu">Drawing colour <input type="color" id="dr_c" value="#4c8dff" onchange="drStyle()" style="width:34px;height:26px;padding:0;border:0;background:none"> <select id="dr_w" onchange="drStyle()"><option value="1">Thin</option><option value="2" selected>Normal</option><option value="3">Thick</option><option value="4">Extra thick</option></select> <select id="dr_l" onchange="drStyle()"><option value="0">Solid</option><option value="1">Dashed</option></select> <button onclick="drCopyPrev()">Copy drawings from my last saved day</button><span>Drawings save with each day's plan. Pick a tool on the left, or press Alt+T for a trend line, Alt+H horizontal line.</span></div>
 <div style="margin-bottom:10px"><button id="pi_btn" onclick="piToggle()">Indicators (0)</button> <span class="mu">Write your own indicators in Pine Script and add them to this chart.</span><div id="pi_panel" class="cd2" style="display:none;margin-top:8px;padding:10px 14px"></div></div><div id="pm_one" style="display:flex;gap:8px;align-items:flex-start">${drToolbar()}<div id="pm_wrap" data-dxh="pm" style="position:relative;flex:1;min-width:0"><div id="pm_ch" style="width:100%;height:560px"></div><canvas id="pm_cv" style="position:absolute;left:0;top:0;pointer-events:none;z-index:5"></canvas><div id="pm_leg" style="position:absolute;left:10px;top:8px;z-index:6;pointer-events:none;font-size:12px;color:#cfd3dc;line-height:1.5;text-shadow:0 0 4px #000"></div><div id="pm_panes"></div></div></div><div id="pm_quad" style="display:none;grid-template-columns:1fr 1fr;gap:10px"></div></div>
 <div class="cd2" id="pm_notes" style="flex:0 1 460px;min-width:320px;display:none"><div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px"><b>Notes for this day</b><button onclick="pmNotes()">Hide &rsaquo;</button></div><div id="pm_rem"></div><h3 style="font-size:15px;margin:0">Before the NY open</h3><div class="mu" style="margin:8px 0 4px">My bias</div><div id="pm_bias" style="display:flex;gap:6px;flex-wrap:wrap">${PM_BIAS.map(k=>`<button data-k="${k}" onclick="pmPickB('${k}')">${k}</button>`).join('')}</div>${ta('pm_lvl','Key levels I am watching',64,'Support, resistance, where I expect reactions')}${ta('pm_plan','My plan: what I will trade, and what I will NOT trade',110,'If price does X at level Y, I will... I will not trade if...')}${ta('pm_obs','What I observe (structure, overnight, news)',110,'')}<div id="pm_snap"></div>
 <h3 style="font-size:15px;margin:22px 0 0;border-top:1px solid #232938;padding-top:14px">End of the day</h3><div class="mu" style="margin:8px 0 4px">Did I follow my plan?</div><div id="pm_fol" style="display:flex;gap:6px">${PM_FOL.map(k=>`<button data-k="${k}" onclick="pmPickF('${k}')">${k}</button>`).join('')}</div>${ta('pm_what','What happened (observations)',110,'')}${ta('pm_concl','Conclusions: what I did right, what I would change',110,'')}${ta('pm_next','Note to myself for the next session (shown at the top of tomorrow\'s plan)',64,'')}<div id="pm_sv" class="mu" style="margin-top:10px"></div></div></div>
 <div class="cd2" id="pm_snapc" style="margin-top:14px"></div>
 <div class="cd2" style="margin-top:14px;overflow-x:auto"><h3>Past plans and reviews <span class="mu">(click a day to open it)</span></h3><div id="pm_h"></div></div>`;
 PM.built=1;PM.dr=[];try{PM.nopen=localStorage.pmNo=='1'}catch(e){}try{PM.dh=+localStorage.pmDh||0;const v=JSON.parse(localStorage.pmVw||'null');if(v)Object.assign(PM.vw,v);const e=localStorage.pmLiveS;if(e!=null)PM.lvx.every=+e}catch(e){}$('pm_ls').value=String(PM.lvx.every);try{if(INST[localStorage.pmInst])PM.inst=localStorage.pmInst}catch(e){}$('pm_in').value=PM.inst;pmDataUI();pmVwUI();htfUI();pqUI();setInterval(()=>{if(HT.o.on&&HT.o.left&&curView=='plan')DR.dirty=1},1000);pmLiveUI();setTimeout(pmLiveRun,3000);pmNoteUI();new ResizeObserver(()=>pmFit()).observe($('pm_wrap'));$('pm_ch').style.height=pmH()+'px';drInit();document.body.insertAdjacentHTML('beforeend',piModalHtml());setInterval(()=>{if(curView=='plan'&&PM.asof=='latest'&&PM.date==pmToday()&&!document.hidden&&(!PM.lvx.every||Date.now()-PM.lastFull>300000))pmBars()},30000)}
async function showPlan(){setView('plan');if(!PM.built)pmBuild();st('');if(!PI.loaded)piLoad();pmTrUI();if(!cmp.data)loadAccts().then(()=>{pmTrUI();pmTrRe()});await pmLoadPlan();if(!PM.sum)pmBars();else pmShow()}
const pmH=()=>Math.max(560,Math.min(1000,innerHeight-110));
function pmFit(){if(curView!='plan'||!PM.ch||!$('pm_ch'))return;const w=$('pm_ch').clientWidth;if(w<300)return;$('pm_ch').style.height=pmH()+'px';PM.ch.resize(w,pmH(),true);PI.panes.forEach(p=>p.ch.resize(w,150,true));DR.dirty=1}
function pmNotes(on){PM.nopen=on===undefined||on===null||typeof on=='object'?!PM.nopen:on;try{localStorage.pmNo=PM.nopen?'1':'0'}catch(e){}pmNoteUI();setTimeout(pmFit,30)}
function pmNoteUI(){const n=$('pm_notes'),b=$('pm_nb');if(!n)return;n.style.display=PM.nopen?'block':'none';const p=PM.plan,has=p&&JSON.stringify([p.pre&&[p.pre.bias,p.pre.levels,p.pre.plan,p.pre.obs],p.eod&&[p.eod.followed,p.eod.what,p.eod.concl,p.eod.next]]).replace(/[\[\]",null]/g,'').length>0;b.textContent=(PM.nopen?'Hide notes \u203a':'\u270e Notes')+(has&&!PM.nopen?'  \u2022':'');b.classList.toggle('on',!!PM.nopen)}
window.addEventListener('keydown',e=>{if(curView=='plan'&&e.altKey&&e.key.toLowerCase()=='n'){e.preventDefault();pmNotes()}});
new ResizeObserver(()=>pmFit()).observe($('right'));
/* ===== DRAWING TOOLS on the Plan chart (TradingView style) ===== */
/* ===== Session highlights (editable) ===== */
const SXD=()=>({on:1,lbl:1,ln:0,v:0,list:[{n:'Asia',s:'18:00',e:'03:00',c:'#7e57c2',a:.09,on:1},{n:'London',s:'03:00',e:'09:30',c:'#ff9800',a:.08,on:1},{n:'New York',s:'09:30',e:'16:00',c:'#26a69a',a:.07,on:1},{n:'NY open, first 30 min',s:'09:30',e:'10:00',c:'#ffd54f',a:.14,on:0}]});
let SX=SXD();try{const v=JSON.parse(localStorage.sesCfg||'null');if(v&&v.list)SX={...SX,...v}}catch(e){}
const SXF=new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}),SXT={};
const sxDay=t=>SXF.format(new Date(t*1000)),sxT=(D,h,m)=>SXT[D+'|'+h+':'+m]??=pmNyAt(D,h,m),sxHex=(c,a)=>drHex(/^#[0-9a-f]{6}$/i.test(c)?c:'#888888',a);
function sxSave(){SX.v=(SX.v||0)+1;try{localStorage.sesCfg=JSON.stringify(SX)}catch(e){}DR.dirty=1}
function sxDraw(g,PW,PH){if(!SX.on)return;const c=DX.c;if(!c||!c.data||!c.data.length)return;const ts=c.ch.timeScale(),r=ts.getVisibleLogicalRange();if(!r)return;const t0=drL2T(r.from),t1=drL2T(r.to);if(!(t1>t0))return;
 const d0=sxDay(t0-86400),d1=sxDay(t1+86400),days=[];for(let d=d0,k=0;d<=d1&&k<45;d=pmAdd(d,1),k++)days.push(d);if(days.length>=45)return;
 const X=t=>ts.logicalToCoordinate(drT2L(t));g.save();g.font='11px sans-serif';g.textBaseline='top';
 SX.list.forEach(q=>{if(!q.on||!/^\d\d?:\d\d$/.test(q.s)||!/^\d\d?:\d\d$/.test(q.e))return;const [sh,sm]=q.s.split(':').map(Number),[eh,em]=q.e.split(':').map(Number),wrap=eh*60+em<=sh*60+sm;
  days.forEach(D=>{const a=sxT(D,sh,sm),b=wrap?sxT(pmAdd(D,1),eh,em):sxT(D,eh,em);if(b<t0||a>t1)return;let xa=X(a),xb=X(b);if(xa==null||xb==null)return;const lx=Math.max(0,xa),rx=Math.min(PW,xb);if(rx-lx<1)return;
   g.fillStyle=sxHex(q.c,q.a);g.fillRect(lx,0,rx-lx,PH);
   if(SX.ln){g.strokeStyle=sxHex(q.c,.55);g.lineWidth=1;g.setLineDash([4,4]);g.beginPath();if(xa>=0&&xa<=PW){g.moveTo(Math.round(xa)+.5,0);g.lineTo(Math.round(xa)+.5,PH)}g.stroke();g.setLineDash([])}
   if(SX.lbl&&rx-lx>34){g.fillStyle=sxHex(q.c,.95);g.fillText(q.n,lx+5,4)}})});g.restore()}
function sxTog(btn){popTog('ses_pn',btn,sxUI)}
function sxUI(el){el.style.width='min(660px,94vw)';const L=SX.list,row=(q,i)=>`<div style="display:grid;grid-template-columns:22px 150px 112px 112px 40px 74px 26px;gap:6px;align-items:center;margin-bottom:4px"><input type="checkbox" ${q.on?'checked':''} onchange="sxSet(${i},'on',this.checked?1:0)" title="Show this session"><input value="${esc(q.n)}" onchange="sxSet(${i},'n',this.value)" style="width:100%;box-sizing:border-box"><input type="time" value="${esc(q.s)}" onchange="sxSet(${i},'s',this.value)"><input type="time" value="${esc(q.e)}" onchange="sxSet(${i},'e',this.value)"><input type="color" value="${esc(q.c)}" oninput="sxSet(${i},'c',this.value)" style="width:38px"><select onchange="sxSet(${i},'a',+this.value)">${[.04,.07,.1,.14,.2,.3].map(a=>`<option value="${a}" ${Math.abs(a-q.a)<.006?'selected':''}>${Math.round(a*100)}%</option>`).join('')}</select><button onclick="sxDel(${i})" title="Remove" style="padding:0 6px">&times;</button></div>`;
 el.innerHTML=`<label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" ${SX.on?'checked':''} onchange="SX.on=this.checked?1:0;sxSave()"> <b>Show session highlights</b></label><div class="mu" style="margin:6px 0 8px;line-height:1.5">Times are New York time. A session that ends earlier than it starts (like Asia, 18:00 to 03:00) runs past midnight.</div><div style="display:grid;grid-template-columns:22px 150px 112px 112px 40px 74px 26px;gap:6px;font-size:11px" class="mu"><span></span><span>Name</span><span>Start</span><span>End</span><span>Colour</span><span>Strength</span><span></span></div>${L.map(row).join('')}
 <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-top:8px"><button onclick="sxAdd()">+ Add a session</button><label style="flex-direction:row;display:flex;gap:6px;align-items:center"><input type="checkbox" ${SX.lbl?'checked':''} onchange="SX.lbl=this.checked?1:0;sxSave()"> Names</label><label style="flex-direction:row;display:flex;gap:6px;align-items:center"><input type="checkbox" ${SX.ln?'checked':''} onchange="SX.ln=this.checked?1:0;sxSave()"> Dashed line at the start</label><button onclick="SX=SXD();sxSave();sxUI($('ses_pn'))">Reset</button></div>`}
function sxSet(i,k,v){if(!SX.list[i])return;SX.list[i][k]=v;sxSave()}
function sxAdd(){SX.list.push({n:'Session '+(SX.list.length+1),s:'08:30',e:'11:00',c:'#4c8dff',a:.1,on:1});sxSave();sxUI($('ses_pn'))}
function sxDel(i){SX.list.splice(i,1);sxSave();sxUI($('ses_pn'))}
/* ===== popups ===== */
function popTog(id,btn,fill){let el=$(id);if(!el){el=document.createElement('div');el.id=id;el.className='cd2 poppn';document.body.appendChild(el);document.addEventListener('mousedown',e=>{const p=$(id);if(p&&p.style.display!='none'&&!p.contains(e.target)&&!e.target.closest('[data-pop]'))p.style.display='none'})}
 if(el.style.display=='block'&&el.dataset.b==btn.id+btn.textContent){el.style.display='none';return}document.querySelectorAll('.poppn').forEach(p=>p.style.display='none');btn.dataset.pop=1;fill(el);el.dataset.b=btn.id+btn.textContent;el.style.display='block';
 const r=btn.getBoundingClientRect(),w=Math.min(el.offsetWidth||520,innerWidth-20);el.style.left=Math.max(8,Math.min(r.left,innerWidth-w-10))+'px';
 if(r.top>innerHeight*.55){el.style.top='';el.style.bottom=(innerHeight-r.top+6)+'px';el.style.maxHeight=(r.top-20)+'px'}else{el.style.bottom='';el.style.top=(r.bottom+6)+'px';el.style.maxHeight=(innerHeight-r.bottom-20)+'px'}}
/* ===== Chart settings: candles, canvas, grid, crosshair, price scale ===== */
const CSD=()=>({up:'',dn:'',bu:'',bd:'',wu:'',wd:'',bo:0,hol:0,pl:1,lv:1,bg:'#0f1115',bg2:'#1b2030',gr:0,tx:'#cfd3dc',fs:13,gv:1,gh:1,gc:'#1c2029',cm:0,cc:'#758696',cl:3,sm:0,inv:0,mt:.1,mb:.2,ro:8,wm:'',wmc:'#ffffff'});
let CS=CSD();try{const v=JSON.parse(localStorage.csCfg||'null');if(v)CS={...CS,...v}}catch(e){}
function csSer(){const up=CS.up||$('cup').value,dn=CS.dn||$('cdn').value,bu=CS.bu||up,bd=CS.bd||dn;return{upColor:CS.hol?'rgba(0,0,0,0)':up,downColor:dn,borderUpColor:bu,borderDownColor:bd,wickUpColor:CS.wu||up,wickDownColor:CS.wd||dn,borderVisible:!!(CS.bo||CS.hol),priceLineVisible:!!CS.pl,lastValueVisible:!!CS.lv}}
function csApply(ch,se){if(!ch)return;try{ch.applyOptions({layout:{background:CS.gr?{type:'gradient',topColor:CS.bg,bottomColor:CS.bg2}:{type:'solid',color:CS.bg},textColor:CS.tx,fontSize:+CS.fs},grid:{vertLines:{visible:!!CS.gv,color:CS.gc},horzLines:{visible:!!CS.gh,color:CS.gc}},crosshair:{mode:+CS.cm,vertLine:{color:CS.cc,style:+CS.cl},horzLine:{color:CS.cc,style:+CS.cl}},rightPriceScale:{mode:+CS.sm,invertScale:!!CS.inv,scaleMargins:{top:+CS.mt,bottom:+CS.mb}},timeScale:{rightOffset:+CS.ro},watermark:{visible:!!CS.wm,text:CS.wm||'',color:CS.wmc,fontSize:56,horzAlign:'center',vertAlign:'center'}})}catch(e){}
 try{if(se)se.applyOptions(csSer())}catch(e){}}
function csAll(){csApply(PM.cur&&PM.cur.ch,PM.cur&&PM.cur.se);PQ.c.forEach(C=>csApply(C&&C.ch,C&&C.se));pqSched();RP.P.forEach(P=>csApply(P.ch,P.se));DR.dirty=1}
function csSave(){try{localStorage.csCfg=JSON.stringify(CS)}catch(e){}csAll()}
function csSet(k,v){CS[k]=v;csSave()}
function csTog(btn){popTog('cs_pn',btn,csUI)}
function csUI(el){const col=(k,l,fb)=>`<label style="flex-direction:row;display:flex;gap:6px;align-items:center;justify-content:space-between"><span>${l}</span><span><input type="color" value="${CS[k]||fb}" oninput="csSet('${k}',this.value)" style="width:38px;height:26px">${fb!=null&&k.length<=2&&'up dn bu bd wu wd'.includes(k)?` <button onclick="csSet('${k}','');csUI($('cs_pn'))" title="Use the colour from the top bar" style="padding:0 6px;font-size:11px">auto</button>`:''}</span></label>`,
 chk=(k,l)=>`<label style="flex-direction:row;display:flex;gap:8px;align-items:center"><input type="checkbox" ${CS[k]?'checked':''} onchange="csSet('${k}',this.checked?1:0)"> ${l}</label>`,
 sel=(k,l,o)=>`<label style="flex-direction:row;display:flex;gap:6px;align-items:center;justify-content:space-between"><span>${l}</span><select onchange="csSet('${k}',+this.value)">${o.map(x=>`<option value="${x[0]}" ${+CS[k]==x[0]?'selected':''}>${x[1]}</option>`).join('')}</select></label>`,
 hd=t=>`<div style="font-weight:600;margin:10px 0 2px;border-top:1px solid #232938;padding-top:8px">${t}</div>`;
 const up=$('cup').value,dn=$('cdn').value;
 el.style.width='min(400px,92vw)';el.innerHTML=`<b>Candles</b><div class="mu" style="font-size:12px;margin:2px 0 6px">"auto" follows the Up / Down colours in the top bar.</div>${col('up','Body, up',up)}${col('dn','Body, down',dn)}${col('bu','Border, up',up)}${col('bd','Border, down',dn)}${col('wu','Wick, up',up)}${col('wd','Wick, down',dn)}${chk('bo','Show candle borders')}${chk('hol','Hollow up candles (like TradingView)')}${chk('pl','Line at the current price')}${chk('lv','Price label on the scale')}
 ${hd('Canvas')}${col('bg','Background',CS.bg)}${chk('gr','Gradient background')}${CS.gr?col('bg2','Gradient bottom colour',CS.bg2):''}${col('tx','Text colour',CS.tx)}${sel('fs','Text size',[[11,'11'],[12,'12'],[13,'13'],[14,'14'],[16,'16']])}${col('gc','Grid colour',CS.gc)}${chk('gv','Vertical grid lines')}${chk('gh','Horizontal grid lines')}
 <label style="display:flex;flex-direction:row;gap:6px;align-items:center;justify-content:space-between"><span>Watermark text</span><input value="${esc(CS.wm)}" onchange="csSet('wm',this.value)" placeholder="for example MNQ" style="width:150px"></label>
 ${hd('Crosshair')}${sel('cm','Mode',[[0,'Free'],[1,'Snap to candle values']])}${sel('cl','Line style',[[0,'Solid'],[1,'Dotted'],[2,'Dashed'],[3,'Long dashes']])}${col('cc','Colour',CS.cc)}
 ${hd('Price scale')}${sel('sm','Scale type',[[0,'Normal'],[1,'Logarithmic'],[2,'Percentage']])}${chk('inv','Upside down')}${sel('mt','Space above candles',[[.02,'Small'],[.1,'Normal'],[.2,'Large'],[.3,'Very large']])}${sel('mb','Space below candles',[[.02,'Small'],[.1,'Normal'],[.2,'Large'],[.3,'Very large']])}${sel('ro','Empty space on the right',[[2,'2 candles'],[8,'8 candles'],[14,'14 candles'],[25,'25 candles']])}
 <div style="margin-top:10px"><button onclick="CS=CSD();csSave();csUI($('cs_pn'))">Reset to defaults</button></div>`}
/* ===== the drawing engine works on the Plan chart and on every Replay chart ===== */
const DX={k:'pm',pi:0,
 get c(){return this.ov||(this.k=='pm'?PM.cur:rpCtx(RP.P[this.pi]))},
 get s(){if(this.k=='pm'||this.ov)return PM.dr;if(RP.drI!=RP.inst){RP.dr=rpDrLoad();RP.drI=RP.inst}return RP.dr},set s(v){if(this.k=='pm')PM.dr=v;else{RP.dr=v;RP.drI=RP.inst}},
 dirty(){if(this.k=='pm')pmDirty();else rpDrSave()},
 el(){return this.k=='pm'?$('pm_ch'):$('rp_ch'+(this.pi||''))},cv(){return this.k=='pm'?$('pm_cv'):$('rp_cv'+this.pi)},wrap(){return this.k=='pm'?$('pm_wrap'):$('rp_pn'+this.pi)},
 on(){return this.k=='pm'?curView=='plan':curView=='rp'},inst(){return this.k=='pm'?PM.inst:RP.inst},q(id){return $(id+(this.k=='rp'?'_r':''))},
 n(){return this.k=='pm'?PM_N[PM.tf]:RP_N[RP.P[this.pi].tf]}};
function dxUse(k,i){DX.k=k;DX.pi=i||0}
function dxView(){if(curView=='plan'&&DX.k!='pm')dxUse('pm');else if(curView=='rp'&&DX.k!='rp')dxUse('rp',0)}
function rpCtx(P){if(!P||!P.ch||!P.c||!P.c.length)return null;let d=P.dx;if(!d||d.ch!==P.ch){d=P.dx={ch:P.ch,se:P.se,get s(){return rpM(P)*60},
  get data(){const q=rpPart(P),L=P.c[P.c.length-1];return q&&q.u!=L.u?P.c.concat([q]):P.c},
  get us(){const c=P.c,n=c.length,l=c[n-1].u;if(P._un!=n||P._ul!=l){P._us=c.map(x=>x.u);P._un=n;P._ul=l}return P._us}}}return d}
function rpDrLoad(){try{return JSON.parse(localStorage['rpDr_'+RP.inst]||'[]')}catch(e){return[]}}
function rpDrSave(){try{localStorage['rpDr_'+RP.inst]=JSON.stringify(RP.dr||[])}catch(e){}}
const DR={sigs:{},tool:'cursor',draft:null,sel:null,mag:0,hide:0,lock:0,keep:0,col:'#4c8dff',w:2,ls:0,undo:[],redo:[],drag:null,sig:'',meas:null,dirty:1,pw:0,th:0};
const DR_N={trend:2,ray:2,ext:2,hline:1,hray:1,vline:1,rect:2,chan:3,fib:2,long:2,short:2,measure:2,text:1,arrow:2,brush:0},DR_FIB=[0,.236,.382,.5,.618,.786,1];
const drIc=p=>`<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`,
 DR_T=[['cursor','Cursor: select, move and edit drawings (Esc)','<path d="M5 3l10 6.5-4.3 1.2L9 15z" fill="currentColor"/>'],
 ['trend','Trend line (Alt+T)','<path d="M4 16L16 4"/><circle cx="4" cy="16" r="1.8" fill="currentColor"/><circle cx="16" cy="4" r="1.8" fill="currentColor"/>'],
 ['ray','Ray: line that continues to the right','<path d="M4 15L18 5"/><circle cx="4" cy="15" r="1.8" fill="currentColor"/>'],
 ['ext','Extended line: continues both ways','<path d="M2 17L18 3"/><circle cx="7" cy="12.5" r="1.8" fill="currentColor"/><circle cx="13" cy="7.5" r="1.8" fill="currentColor"/>'],
 ['hline','Horizontal line (Alt+H)','<path d="M2 10h16"/><circle cx="10" cy="10" r="1.8" fill="currentColor"/>'],
 ['hray','Horizontal ray','<circle cx="4" cy="10" r="1.8" fill="currentColor"/><path d="M6 10h12"/>'],
 ['vline','Vertical line (Alt+V)','<path d="M10 2v16"/><circle cx="10" cy="10" r="1.8" fill="currentColor"/>'],
 ['rect','Rectangle (Alt+R)','<rect x="3.5" y="5.5" width="13" height="9" rx="1"/>'],
 ['chan','Parallel channel: click 3 points','<path d="M3 13L13 4M7 17L17 8"/>'],
 ['fib','Fib retracement (Alt+F)','<path d="M3 4h14M3 8h14M3 12h14M3 16h14" stroke-width="1.1"/><path d="M5 16L15 4" stroke-dasharray="2 2"/>'],
 ['long','Long position: click entry, then stop. Target is set at 2R, drag it to change','<rect x="3" y="3" width="14" height="7" fill="currentColor" opacity=".35"/><rect x="3" y="3" width="14" height="14"/><path d="M3 10h14"/>'],
 ['short','Short position: click entry, then stop. Target is set at 2R, drag it to change','<rect x="3" y="10" width="14" height="7" fill="currentColor" opacity=".35"/><rect x="3" y="3" width="14" height="14"/><path d="M3 10h14"/>'],
 ['measure','Measure: points, % , candles and time between two spots','<path d="M3 15L15 3l2 2L5 17z"/><path d="M7 11l1.5 1.5M10 8l1.5 1.5"/>'],
 ['arrow','Arrow','<path d="M4 16L16 4M9 4h7v7"/>'],
 ['brush','Brush: freehand','<path d="M3 15c2-5 4-5 5-2s3 2 4-2 3-7 5-6"/>'],
 ['text','Text note (double-click a note to edit it)','<path d="M5 5h10M10 5v11"/>']],
 DR_S=[['mag','Magnet: snaps to the open, high, low or close of the nearest candle. Click: off, weak, strong','<path d="M5 3v7a5 5 0 0010 0V3h-3v7a2 2 0 01-4 0V3zM5 6h3M12 6h3"/>'],
 ['keep','Stay in drawing mode after each drawing','<circle cx="10" cy="10" r="6"/><path d="M10 7v6M7 10h6"/>'],
 ['lock','Lock all drawings so they cannot be moved by accident','<rect x="5" y="9" width="10" height="8" rx="1.5"/><path d="M7 9V6.5a3 3 0 016 0V9"/>'],
 ['hide','Hide or show all drawings','<path d="M2 10s3-5.5 8-5.5S18 10 18 10s-3 5.5-8 5.5S2 10 2 10z"/><circle cx="10" cy="10" r="2.3"/>'],
 ['undo','Undo (Ctrl+Z)','<path d="M4 8h8a4 4 0 010 8H8M4 8l3-3M4 8l3 3"/>'],
 ['redo','Redo (Ctrl+Y)','<path d="M16 8H8a4 4 0 000 8h4M16 8l-3-3M16 8l-3 3"/>'],
 ['del','Delete the selected drawing (Delete key)','<path d="M4 6h12M8 6V4h4v2M6 6l1 11h6l1-11"/>'],
 ['clear','Remove ALL drawings of this day','<path d="M4 6h12M8 6V4h4v2M6 6l1 11h6l1-11M8 9l4 5M12 9l-4 5"/>'],
 ['reset','Reset the chart view','<path d="M4 10a6 6 0 111.8 4.3M4 5v5h5"/>']];
const drHex=(c,a)=>{const n=parseInt(c.slice(1),16);return`rgba(${n>>16&255},${n>>8&255},${n&255},${a})`};
function drToolbar(){return `<div class="drtb">${DR_T.map(t=>`<button data-t="${t[0]}" title="${t[1]}" onclick="drTool('${t[0]}')">${drIc(t[2])}</button>`).join('')}<hr>${DR_S.map(t=>`<button data-s="${t[0]}" title="${t[1]}" onclick="drAct('${t[0]}')">${drIc(t[2])}</button>`).join('')}</div>`}
function drUI(){document.querySelectorAll('.drtb [data-t]').forEach(b=>b.classList.toggle('on',b.dataset.t==DR.tool));const on={mag:DR.mag>0,keep:DR.keep,lock:DR.lock,hide:DR.hide};document.querySelectorAll('.drtb [data-s]').forEach(b=>{b.classList.toggle('on',!!on[b.dataset.s]);if(b.dataset.s=='mag')b.dataset.lv=DR.mag==2?'strong':DR.mag==1?'weak':''});
 document.querySelectorAll('[data-dxh]').forEach(w=>w.classList.toggle('tool',DR.tool!='cursor'));DR.dirty=1}
function drTool(t){dxView();DR.draft=null;DR.meas=null;DR.tool=t;if(t!='cursor')DR.sel=null;drUI()}
function drPush(){DR.undo.push(JSON.stringify(DX.s));if(DR.undo.length>60)DR.undo.shift();DR.redo=[]}
function drAct(a){dxView();if(a=='mag')DR.mag=(DR.mag+1)%3;else if(a=='keep')DR.keep=!DR.keep;else if(a=='lock')DR.lock=!DR.lock;else if(a=='hide')DR.hide=!DR.hide;
 else if(a=='undo'&&DR.undo.length){DR.redo.push(JSON.stringify(DX.s));DX.s=JSON.parse(DR.undo.pop());DR.sel=null;DX.dirty()}
 else if(a=='redo'&&DR.redo.length){DR.undo.push(JSON.stringify(DX.s));DX.s=JSON.parse(DR.redo.pop());DR.sel=null;DX.dirty()}
 else if(a=='del'&&DR.sel!=null){drPush();DX.s=DX.s.filter(s=>s.id!=DR.sel);DR.sel=null;DX.dirty()}
 else if(a=='clear'&&DX.s.length&&confirm('Remove all '+DX.s.length+' drawings from this day?')){drPush();DX.s=[];DR.sel=null;DX.dirty()}
 else if(a=='reset'&&DX.c){const n=Math.min(DX.n(),DX.c.data.length);DX.c.ch.timeScale().setVisibleLogicalRange({from:DX.c.data.length-n,to:DX.c.data.length+5});DX.c.se.priceScale().applyOptions({autoScale:true})}
 drUI()}
function drCopyPrev(){const ks=Object.keys(PM.all).filter(d=>d<PM.date&&(PM.all[d].draw||[]).length).sort(),d=ks.pop();if(!d){$('pm_s').textContent='No earlier day has saved drawings.';return}drPush();(PM.all[d].draw||[]).forEach(s=>DX.s.push({...JSON.parse(JSON.stringify(s)),id:Date.now()+Math.random()}));pmDirty();DR.dirty=1;$('pm_s').textContent='Copied '+PM.all[d].draw.length+' drawings from '+dlab(d)+'.'}
function drStyle(){dxView();const c=DX.q('dr_c').value,w=+DX.q('dr_w').value,l=+DX.q('dr_l').value;DR.col=c;DR.w=w;DR.ls=l;const s=DX.s.find(x=>x.id==DR.sel);if(s&&!DR.lock){drPush();s.c=c;s.w=w;s.ls=l;DX.dirty()}DR.dirty=1}
/* time and price <-> pixels */
const drL2T=l=>{const c=DX.c,u=c.us,n=u.length;if(l<=0)return u[0]+l*c.s;if(l>=n-1)return u[n-1]+(l-(n-1))*c.s;const i=Math.floor(l);return u[i]+(l-i)*(u[i+1]-u[i])};
function drT2L(t){const c=DX.c,u=c.us,n=u.length;if(t<=u[0])return(t-u[0])/c.s;if(t>=u[n-1])return n-1+(t-u[n-1])/c.s;let a=0,b=n-1;while(b-a>1){const m=(a+b)>>1;if(u[m]<=t)a=m;else b=m}return a+(t-u[a])/(u[b]-u[a])}
const drX=t=>DX.c.ch.timeScale().logicalToCoordinate(drT2L(t)),drY=p=>DX.c.se.priceToCoordinate(p),drPx=q=>({x:drX(q[0]),y:drY(q[1])});
function drPt(x,y,snap){const c=DX.c,l=c.ch.timeScale().coordinateToLogical(x);let t=drL2T(l),p=c.se.coordinateToPrice(y);
 if(snap&&DR.mag&&c.data.length){const i=Math.max(0,Math.min(c.data.length-1,Math.round(l))),b=c.data[i];let best=null,bd=1e9;for(const v of [b.open,b.high,b.low,b.close]){const yy=c.se.priceToCoordinate(v);if(yy==null)continue;const d=Math.abs(yy-y);if(d<bd){bd=d;best=v}}if(best!=null&&(DR.mag==2||bd<=24)){p=best;t=c.us[i]}}return[t,p]}
const drPW=()=>{try{return DX.c.ch.priceScale('right').width()||64}catch(e){return 64}},drTH=()=>{try{return DX.c.ch.timeScale().height()||26}catch(e){return 26}};
/* geometry and hit tests */
const dSeg=(px,py,ax,ay,bx,by)=>{const dx=bx-ax,dy=by-ay,L=dx*dx+dy*dy;let t=L?((px-ax)*dx+(py-ay)*dy)/L:0;t=Math.max(0,Math.min(1,t));return Math.hypot(px-(ax+t*dx),py-(ay+t*dy))};
function drFar(a,b,mode,W){const dx=b.x-a.x,dy=b.y-a.y,L=Math.hypot(dx,dy)||1,k=5000/L;return{a:mode=='ext'?{x:a.x-dx*k,y:a.y-dy*k}:a,b:{x:a.x+dx*k,y:a.y+dy*k}}}
function drPos(sh){const P=sh.pts.map(drPx),E=P[0],S=P[1],T=P[2],X=P[3];return{E,S,T,X,x0:E.x,x1:X.x}}
function drBody(sh,x,y,W,H){const P=sh.pts.map(drPx);if(P.some(q=>q.x==null||q.y==null||isNaN(q.x)))return false;const k=sh.k,A=P[0],B=P[1],tol=6;
 if(k=='trend'||k=='arrow')return dSeg(x,y,A.x,A.y,B.x,B.y)<tol;
 if(k=='ray'||k=='ext'){const f=drFar(A,B,k,W);return dSeg(x,y,f.a.x,f.a.y,f.b.x,f.b.y)<tol}
 if(k=='hline')return Math.abs(y-A.y)<tol;if(k=='hray')return Math.abs(y-A.y)<tol&&x>=A.x-tol;if(k=='vline')return Math.abs(x-A.x)<tol;
 if(k=='rect'||k=='fib')return x>=Math.min(A.x,B.x)-tol&&x<=Math.max(A.x,B.x)+tol&&y>=Math.min(A.y,B.y)-tol&&y<=Math.max(A.y,B.y)+tol;
 if(k=='chan'){const C=P[2],dy=C.y-(A.y+(B.y-A.y)*((C.x-A.x)/((B.x-A.x)||1)));return dSeg(x,y,A.x,A.y,B.x,B.y)<tol||dSeg(x,y,A.x,A.y+dy,B.x,B.y+dy)<tol}
 if(k=='long'||k=='short'){const q=drPos(sh),ys=[q.E.y,q.S.y,q.T.y];return x>=q.x0-tol&&x<=q.x1+tol&&y>=Math.min(...ys)-tol&&y<=Math.max(...ys)+tol}
 if(k=='text'){const w=(sh.txt||'').length*8+10;return x>=A.x-4&&x<=A.x+w&&y>=A.y-18&&y<=A.y+6}
 if(k=='brush'){for(let i=1;i<P.length;i++)if(dSeg(x,y,P[i-1].x,P[i-1].y,P[i].x,P[i].y)<tol)return true;return false}return false}
function drHandle(sh,x,y){const P=sh.pts.map(drPx);if(sh.k=='brush'||sh.k=='hline'&&false)return -1;for(let i=0;i<P.length;i++){if(sh.k=='hline'||sh.k=='vline'||sh.k=='hray'||sh.k=='text'){if(i>0)break}if(Math.hypot(P[i].x-x,P[i].y-y)<=9)return i}return -1}
/* drawing */
function drShape(g,sh,PW,PH,selected){const P=sh.pts.map(drPx);if(!P.length||P.some(q=>q.x==null||q.y==null||isNaN(q.x)||isNaN(q.y)))return;const k=sh.k,A=P[0],B=P[1]||A,c=sh.c||'#4c8dff';
 g.lineWidth=sh.w||2;g.strokeStyle=c;g.fillStyle=c;g.setLineDash(sh.ls?[7,5]:[]);g.font='12px sans-serif';g.textBaseline='middle';
 const L=(a,b)=>{g.beginPath();g.moveTo(a.x,a.y);g.lineTo(b.x,b.y);g.stroke()},tag=(txt,x,y,col)=>{const w=g.measureText(txt).width+10;g.setLineDash([]);g.fillStyle=col||c;g.fillRect(x,y-9,w,18);g.fillStyle='#fff';g.fillText(txt,x+5,y+.5);g.fillStyle=c};
 if(k=='trend')L(A,B);else if(k=='ray'||k=='ext'){const f=drFar(A,B,k,PW);L(f.a,f.b)}
 else if(k=='arrow'){L(A,B);const a=Math.atan2(B.y-A.y,B.x-A.x),h=12;g.setLineDash([]);g.beginPath();g.moveTo(B.x,B.y);g.lineTo(B.x-h*Math.cos(a-.45),B.y-h*Math.sin(a-.45));g.lineTo(B.x-h*Math.cos(a+.45),B.y-h*Math.sin(a+.45));g.closePath();g.fill()}
 else if(k=='hline'){L({x:0,y:A.y},{x:PW,y:A.y});tag(pmF(sh.pts[0][1]),PW-70,A.y)}
 else if(k=='hray'){L(A,{x:PW,y:A.y});tag(pmF(sh.pts[0][1]),PW-70,A.y)}
 else if(k=='vline')L({x:A.x,y:0},{x:A.x,y:PH});
 else if(k=='rect'){g.fillStyle=drHex(c,.15);g.fillRect(Math.min(A.x,B.x),Math.min(A.y,B.y),Math.abs(B.x-A.x),Math.abs(B.y-A.y));g.strokeRect(Math.min(A.x,B.x),Math.min(A.y,B.y),Math.abs(B.x-A.x),Math.abs(B.y-A.y))}
 else if(k=='chan'){const C=P[2]||B,dy=C.y-(A.y+(B.y-A.y)*((C.x-A.x)/((B.x-A.x)||1)));g.fillStyle=drHex(c,.1);g.beginPath();g.moveTo(A.x,A.y);g.lineTo(B.x,B.y);g.lineTo(B.x,B.y+dy);g.lineTo(A.x,A.y+dy);g.closePath();g.fill();L(A,B);L({x:A.x,y:A.y+dy},{x:B.x,y:B.y+dy});g.setLineDash([4,4]);L({x:A.x,y:A.y+dy/2},{x:B.x,y:B.y+dy/2})}
 else if(k=='fib'){const x0=Math.min(A.x,B.x),x1=Math.max(A.x,B.x),pa=sh.pts[0][1],pb=sh.pts[1][1];let prev=null;DR_FIB.forEach((l,i)=>{const p=pb+(pa-pb)*l,y=drY(p);if(y==null)return;if(prev!=null){g.fillStyle=drHex(c,i%2?.05:.1);g.fillRect(x0,Math.min(prev,y),x1-x0,Math.abs(y-prev))}prev=y;g.strokeStyle=drHex(c,.9);g.setLineDash([]);g.lineWidth=1;L({x:x0,y},{x:x1,y});g.fillStyle=c;g.fillText(l+'  ('+pmF(p)+')',x0+4,y-8)});g.strokeStyle=drHex(c,.6);g.setLineDash([4,4]);L(A,B)}
 else if(k=='long'||k=='short'){const q=drPos(sh),E=sh.pts[0][1],S=sh.pts[1][1],T=sh.pts[2][1],w=q.x1-q.x0,risk=Math.abs(E-S),rew=Math.abs(T-E),rr=risk?rew/risk:0;g.fillStyle='rgba(38,166,154,.22)';g.fillRect(q.x0,Math.min(q.E.y,q.T.y),w,Math.abs(q.T.y-q.E.y));g.fillStyle='rgba(239,83,80,.22)';g.fillRect(q.x0,Math.min(q.E.y,q.S.y),w,Math.abs(q.S.y-q.E.y));
  g.setLineDash([]);g.lineWidth=1.5;g.strokeStyle='#26a69a';L({x:q.x0,y:q.T.y},{x:q.x1,y:q.T.y});g.strokeStyle='#ef5350';L({x:q.x0,y:q.S.y},{x:q.x1,y:q.S.y});g.strokeStyle='#cfd3dc';L({x:q.x0,y:q.E.y},{x:q.x1,y:q.E.y});g.fillStyle='#cfd3dc';
  g.fillText(`Target ${pmF(rew)} pts ($${(rew*INST[DX.inst()||'MNQ'].pv).toFixed(0)} per contract)`,q.x0+6,(q.E.y+q.T.y)/2);g.fillText(`Stop ${pmF(risk)} pts ($${(risk*INST[DX.inst()||'MNQ'].pv).toFixed(0)} per contract)   |   Risk : Reward  1 : ${rr.toFixed(2)}`,q.x0+6,(q.E.y+q.S.y)/2);g.fillText(pmF(E),q.x0+6,q.E.y-8)}
 else if(k=='measure'){const d=sh.pts[1][1]-sh.pts[0][1],pc=d/sh.pts[0][1]*100,bars=Math.round(drT2L(sh.pts[1][0])-drT2L(sh.pts[0][0])),sec=Math.abs(sh.pts[1][0]-sh.pts[0][0]),tm=sec>=86400?(sec/86400).toFixed(1)+' days':Math.floor(sec/3600)+'h '+Math.round(sec%3600/60)+'m',col=d>=0?'#26a69a':'#ef5350';g.fillStyle=drHex(col,.18);g.strokeStyle=col;g.fillRect(Math.min(A.x,B.x),Math.min(A.y,B.y),Math.abs(B.x-A.x),Math.abs(B.y-A.y));g.setLineDash([5,4]);g.lineWidth=1;g.strokeRect(Math.min(A.x,B.x),Math.min(A.y,B.y),Math.abs(B.x-A.x),Math.abs(B.y-A.y));
  const txt=`${d>=0?'+':''}${d.toFixed(2)} pts (${pc.toFixed(2)}%)   $${(d*INST[DX.inst()||'MNQ'].pv).toFixed(0)} per contract   ${Math.abs(bars)} candles   ${tm}`;g.font='bold 12px sans-serif';const tw=g.measureText(txt).width+14,tx=Math.min(Math.max(4,(A.x+B.x)/2-tw/2),PW-tw-4),ty=d>=0?Math.min(A.y,B.y)-24:Math.max(A.y,B.y)+8;g.setLineDash([]);g.fillStyle=col;g.fillRect(tx,ty,tw,20);g.fillStyle='#fff';g.fillText(txt,tx+7,ty+10.5)}
 else if(k=='text'){g.font='14px sans-serif';g.fillStyle=c;g.fillText(sh.txt||'',A.x,A.y)}
 else if(k=='brush'){g.beginPath();P.forEach((q,i)=>i?g.lineTo(q.x,q.y):g.moveTo(q.x,q.y));g.stroke()}
 if(selected&&k!='measure'){g.setLineDash([]);g.lineWidth=1.5;const hs=(k=='brush')?[P[0],P[P.length-1]]:(k=='hline'||k=='vline'||k=='hray'||k=='text')?[A]:P;for(const q of hs){g.fillStyle='#fff';g.strokeStyle=c;g.beginPath();g.arc(q.x,q.y,5,0,7);g.fill();g.stroke()}}}
function drRender(){const cv=DX.cv(),C=DX.c;if(!cv||!C)return;const wr=DX.el(),W=wr.clientWidth,H=wr.clientHeight,dpr=devicePixelRatio||1;if(W<50||H<50)return;if(cv.width!=Math.round(W*dpr)||cv.height!=Math.round(H*dpr)){cv.width=Math.round(W*dpr);cv.height=Math.round(H*dpr);cv.style.width=W+'px';cv.style.height=H+'px'}
 const g=cv.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,W,H);DR.pw=drPW();DR.th=drTH();const PW=W-DR.pw,PH=H-DR.th;g.save();g.beginPath();g.rect(0,0,PW,PH);g.clip();
 try{sxDraw(g,PW,PH)}catch(e){}if(DX.k=='pm'){piDrawBg(g,PW,PH);try{htfDraw(g,PW,PH)}catch(e){}try{trDraw(g,PW,PH)}catch(e){}}if(!DR.hide)for(const sh of DX.s)drShape(g,sh,PW,PH,sh.id==DR.sel&&DR.tool=='cursor');if(DR.draft)drShape(g,DR.draft,PW,PH,false);if(DR.meas)drShape(g,DR.meas,PW,PH,false);g.restore()}
function drTick(force){const c=DX.c;if(!c||!c.data||!c.data.length)return;const r=c.ch.timeScale().getVisibleLogicalRange(),k=DX.k+DX.pi,sg=(r?r.from.toFixed(2)+'|'+r.to.toFixed(2):'')+'|'+(c.se.coordinateToPrice(0)||0).toFixed(3)+'|'+(c.se.coordinateToPrice(400)||0).toFixed(3)+'|'+DX.el().clientWidth+'|'+c.data.length+'|'+(SX.v||0)+'|'+(c.data[c.data.length-1].close);if(force||sg!=DR.sigs[k]){DR.sigs[k]=sg;drRender()}}
function drLoop(){const sk=DX.k,sp=DX.pi,f=DR.dirty;DR.dirty=0;try{if(curView=='plan'&&PM.cur&&PM.built&&$('pm_cv')){dxUse('pm');drTick(f)}else if(curView=='rp'&&RP.built)rpAct().forEach(P=>{if(P.ch&&P.c&&P.c.length&&$('rp_cv'+P.i)){dxUse('rp',P.i);drTick(f)}})}catch(e){}dxUse(sk,sp);requestAnimationFrame(drLoop)}
/* mouse */
function drXY(e){const r=DX.el().getBoundingClientRect();return[e.clientX-r.left,e.clientY-r.top]}
const drIn=(x,y)=>x>=0&&y>=0&&x<=DX.el().clientWidth-DR.pw&&y<=DX.el().clientHeight-DR.th;
function drMake(k,pt){const s={id:Date.now()+Math.random(),k,pts:[pt],c:DR.col,w:DR.w,ls:DR.ls};if(DR_N[k]>1)s.pts=[pt,pt];return s}
function drFinish(sh){const k=sh.k;if(k=='long'||k=='short'){const E=sh.pts[0],S=sh.pts[1],T=[E[0],E[1]+(E[1]-S[1])*2];sh.pts=[E,[E[0],S[1]],T,[E[0]+12*DX.c.s,E[1]]]}else if(k=='chan'&&sh.pts.length>3)sh.pts=sh.pts.slice(0,3);
 if(k=='brush'){const P=sh.pts;if(P.length>200){const q=[];const st=(P.length-1)/199;for(let i=0;i<200;i++)q.push(P[Math.round(i*st)]);sh.pts=q}}
 delete sh.i;DR.draft=null;if(k=='measure'){DR.meas=sh}else{drPush();DX.s.push(sh);DR.sel=sh.id;DX.dirty()}if(!DR.keep||k=='measure')DR.tool='cursor';drUI()}
function drDown(e){if(e.button!==0||!DX.c)return;if(e.target.closest&&e.target.closest('#pm_leg,select,button,.drtb'))return;const [x,y]=drXY(e);if(!drIn(x,y))return;const t=DR.tool;
 if(t!='cursor'){e.stopPropagation();e.preventDefault();DR.meas=null;const pt=drPt(x,y,true);
  if(t=='brush'){DR.draft={id:0,k:'brush',pts:[pt],c:DR.col,w:DR.w,ls:DR.ls};DR.drag={mode:'brush'};DR.dirty=1;return}
  if(DR_N[t]==1){const s=drMake(t,pt);if(t=='text'){const v=prompt('Text note:','');if(!v){return}s.txt=v}drFinish(s);return}
  if(!DR.draft){DR.draft=drMake(t,pt);DR.draft.i=1;DR.drag={mode:'new',x0:x,y0:y,moved:0}}
  else{const d=DR.draft;d.pts[d.i]=pt;d.i++;if(d.i>=DR_N[t])drFinish(d);else d.pts[d.i]=pt}
  DR.dirty=1;return}
 if(DR.lock||DR.hide)return;
 const sel=DX.s.find(s=>s.id==DR.sel);if(sel){const h=drHandle(sel,x,y);if(h>=0){e.stopPropagation();e.preventDefault();DR.drag={mode:'pt',sh:sel,i:h,moved:0};return}}
 for(let i=DX.s.length-1;i>=0;i--){const s=DX.s[i];if(drBody(s,x,y,0,0)){e.stopPropagation();e.preventDefault();DR.sel=s.id;DR.drag={mode:'move',sh:s,x0:x,y0:y,orig:s.pts.map(drPx),moved:0};DX.q('dr_c').value=s.c;DX.q('dr_w').value=s.w;DX.q('dr_l').value=s.ls||0;DR.dirty=1;return}}
 if(DR.sel!=null){DR.sel=null;DR.dirty=1}}
function drMove(e){if(!DR.drag&&!DR.draft){const h=e.target&&e.target.closest?e.target.closest('[data-dxh]'):null;if(h){const v=h.dataset.dxh;dxUse(v=='pm'?'pm':'rp',v=='pm'?0:+v.slice(2))}}if(!DX.c||!DX.on())return;const [x,y]=drXY(e),D=DR.drag,w=DX.wrap();
 if(D&&D.mode=='brush'&&DR.draft){const p=DR.draft.pts,l=drPx(p[p.length-1]);if(Math.hypot(l.x-x,l.y-y)>3)p.push(drPt(x,y,false));DR.dirty=1;return}
 if(DR.draft){const d=DR.draft;d.pts[d.i]=drPt(x,y,true);if(D&&D.mode=='new'&&Math.hypot(x-D.x0,y-D.y0)>6)D.moved=1;DR.dirty=1;return}
 if(D&&(D.mode=='pt'||D.mode=='move')){if(!D.moved){if(Math.hypot(x-(D.x0??x),y-(D.y0??y))<3&&D.mode=='move')return;drPush();D.moved=1}const s=D.sh;
  if(D.mode=='move'){const dx=x-D.x0,dy=y-D.y0;s.pts=D.orig.map(q=>drPt(q.x+dx,q.y+dy,false))}
  else{const q=drPt(x,y,true),i=D.i;if((s.k=='long'||s.k=='short')&&(i==1||i==2))s.pts[i]=[s.pts[i][0],q[1]];else if((s.k=='long'||s.k=='short')&&i==3)s.pts[3]=[q[0],s.pts[3][1]];else s.pts[i]=q}
  DR.dirty=1;return}
 if(w){let hit=false;if(DR.tool=='cursor'&&!DR.lock&&!DR.hide&&drIn(x,y)){const sel=DX.s.find(s=>s.id==DR.sel);hit=(sel&&drHandle(sel,x,y)>=0)||DX.s.some(s=>drBody(s,x,y,0,0))}w.classList.toggle('hit',hit)}}
function drUp(e){const D=DR.drag;if(!D)return;const [x,y]=drXY(e);
 if(D.mode=='brush'&&DR.draft){DR.drag=null;if(DR.draft.pts.length>2)drFinish(DR.draft);else DR.draft=null;return}
 if(D.mode=='new'&&DR.draft){const d=DR.draft;if(D.moved){d.pts[d.i]=drPt(x,y,true);d.i++;if(d.i>=DR_N[d.k])drFinish(d);else d.pts[d.i]=d.pts[d.i-1]}DR.drag=null;return}
 if(D.moved)DX.dirty();DR.drag=null;DR.dirty=1}
function drKey(e){dxView();if(!DX.on()||!DX.c)return;const tg=e.target&&e.target.tagName;if(['INPUT','TEXTAREA','SELECT'].includes(tg))return;
 if(e.key=='Escape'){DR.draft=null;DR.drag=null;DR.meas=null;DR.sel=null;drTool('cursor')}
 else if((e.key=='Delete'||e.key=='Backspace')&&DR.sel!=null&&!DR.lock){e.preventDefault();drAct('del')}
 else if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()=='z'){e.preventDefault();drAct(e.shiftKey?'redo':'undo')}else if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()=='y'){e.preventDefault();drAct('redo')}
 else if(e.altKey){const m={t:'trend',h:'hline',v:'vline',r:'rect',f:'fib'}[e.key.toLowerCase()];if(m){e.preventDefault();drTool(m)}}}
function drDbl(e){const [x,y]=drXY(e),s=[...DX.s].reverse().find(s=>s.k=='text'&&drBody(s,x,y,0,0));if(s&&!DR.lock){const v=prompt('Edit text note:',s.txt||'');if(v!=null){drPush();s.txt=v;DX.dirty();DR.dirty=1}}}
function drWin(){if(DR.win)return;DR.win=1;window.addEventListener('mousemove',drMove);window.addEventListener('mouseup',drUp);window.addEventListener('keydown',drKey);requestAnimationFrame(drLoop)}
function drInit(){const w=$('pm_wrap');w.addEventListener('mousedown',e=>{dxUse('pm');drDown(e)},true);w.addEventListener('dblclick',e=>{dxUse('pm');drDbl(e)});drWin();drUI()}
/* ===== PINE SCRIPT (subset) interpreter ===== */
const PN_COL={red:'#F23645',green:'#089981',blue:'#2962FF',orange:'#FF9800',yellow:'#FDD835',white:'#FFFFFF',black:'#000000',gray:'#787B86',purple:'#9C27B0',aqua:'#00BCD4',lime:'#00E676',teal:'#00897B',navy:'#311B92',maroon:'#880E4F',fuchsia:'#E040FB',olive:'#808000',silver:'#B2B5BE'};
class PineErr extends Error{constructor(m,ln){super((ln?'Line '+ln+': ':'')+m);this.ln=ln}}
function pnStrip(L){let q=null;for(let i=0;i<L.length;i++){const c=L[i];if(q){if(c=='\\')i++;else if(c==q)q=null}else if(c=='"'||c=="'")q=c;else if(c=='/'&&L[i+1]=='/')return L.slice(0,i)}return L}
function pnDepth(s){let q=null,d=0;for(let i=0;i<s.length;i++){const c=s[i];if(q){if(c=='\\')i++;else if(c==q)q=null}else if(c=='"'||c=="'")q=c;else if(c=='('||c=='[')d++;else if(c==')'||c==']')d--}return d}
const pnOpener=t=>/^(if|for|while|else|switch)\b/.test(t)||/=>\s*$/.test(t);
function pnLines(code){const raw=code.replace(/\r/g,'').split('\n'),out=[];
 for(let k=0;k<raw.length;k++){const L=pnStrip(raw[k]);if(!L.trim())continue;const ind=L.match(/^[ \t]*/)[0].replace(/\t/g,'    ').length,txt=L.trim(),prev=out[out.length-1];
  const endOp=prev&&/([+\-*\/%<>=?:,(&|]|\band|\bor)$/.test(prev.txt)&&!/=>$/.test(prev.txt),startOp=/^(\?|:(?!=)|and\b|or\b|[+\-*\/%<>,)\]]|==|!=|=(?!>))/.test(txt)&&!/^(\+=|-=|\*=|\/=|%=)/.test(txt);
  if(prev&&(pnDepth(prev.txt)>0||endOp||startOp&&ind>prev.ind||ind>prev.ind&&!pnOpener(prev.txt)&&prev.txt!='')){prev.txt+=' '+txt}else out.push({ind,txt,ln:k+1})}
 return out}
function pnTok(s,ln){const t=[];let i=0;const n=s.length;
 while(i<n){const c=s[i];if(c==' '||c=='\t'){i++;continue}
  if(c=='"'||c=="'"){let j=i+1,v='';while(j<n&&s[j]!=c){if(s[j]=='\\'){j++;v+=s[j]=='n'?'\n':s[j]}else v+=s[j];j++}if(j>=n)throw new PineErr('Unclosed string',ln);t.push({k:'str',v,ln});i=j+1;continue}
  if(c=='#'){const m=/^#[0-9a-fA-F]{3,8}/.exec(s.slice(i));if(!m)throw new PineErr("Unexpected '#'",ln);t.push({k:'str',v:m[0],ln});i+=m[0].length;continue}
  let m=/^(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?/.exec(s.slice(i));if(m&&(/[0-9]/.test(c)||c=='.')){t.push({k:'num',v:parseFloat(m[0]),ln});i+=m[0].length;continue}
  m=/^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*/.exec(s.slice(i));if(m){t.push({k:'id',v:m[0],ln});i+=m[0].length;continue}
  const two=s.substr(i,2);if([':=','==','!=','<=','>=','=>','+=','-=','*=','/=','%='].includes(two)){t.push({k:'op',v:two,ln});i+=2;continue}
  if('+-*/%<>=?:,()[].'.includes(c)){t.push({k:'op',v:c,ln});i++;continue}
  throw new PineErr("Unexpected character '"+c+"'",ln)}
 return t}
let PN_ID=0;
function pnParse(code){const lines=pnLines(code);let p=0;
 const TYPES=new Set(['int','float','bool','string','color','line','label','box','series','simple','const']);
 function expr(tk,ln){let i=0;const pk=()=>tk[i],nx=()=>tk[i++],isOp=v=>tk[i]&&tk[i].k=='op'&&tk[i].v==v,isId=v=>tk[i]&&tk[i].k=='id'&&tk[i].v==v,E=m=>{throw new PineErr(m,ln)};
  function tern(){const c=orx();if(isOp('?')){i++;const a=tern();if(!isOp(':'))E("Expected ':' in ?: expression");i++;const b=tern();return{t:'tern',c,a,b,id:++PN_ID,ln}}return c}
  function orx(){let l=andx();while(isId('or')){i++;l={t:'bin',o:'or',l,r:andx(),ln}}return l}
  function andx(){let l=cmp();while(isId('and')){i++;l={t:'bin',o:'and',l,r:cmp(),ln}}return l}
  function cmp(){let l=add();while(tk[i]&&tk[i].k=='op'&&['==','!=','<','>','<=','>='].includes(tk[i].v)){const o=nx().v;l={t:'bin',o,l,r:add(),ln}}return l}
  function add(){let l=mul();while(tk[i]&&tk[i].k=='op'&&(tk[i].v=='+'||tk[i].v=='-')){const o=nx().v;l={t:'bin',o,l,r:mul(),ln}}return l}
  function mul(){let l=un();while(tk[i]&&tk[i].k=='op'&&['*','/','%'].includes(tk[i].v)){const o=nx().v;l={t:'bin',o,l,r:un(),ln}}return l}
  function un(){if(isOp('-')){i++;return{t:'un',o:'-',e:un(),ln}}if(isOp('+')){i++;return un()}if(isId('not')){i++;return{t:'un',o:'not',e:un(),ln}}return post()}
  function post(){let e=prim();while(isOp('[')){i++;const x=tern();if(!isOp(']'))E("Expected ']'");i++;e={t:'idx',b:e,x,id:++PN_ID,h:[],ln}}return e}
  function prim(){const x=nx();if(!x)E('Unexpected end of line');
   if(x.k=='num')return{t:'num',v:x.v};if(x.k=='str')return{t:'str',v:x.v};
   if(x.k=='op'&&x.v=='('){const e=tern();if(!isOp(')'))E("Expected ')'");i++;return e}
   if(x.k=='op'&&x.v=='['){const items=[];if(!isOp(']')){for(;;){items.push(tern());if(isOp(',')){i++;continue}break}}if(!isOp(']'))E("Expected ']'");i++;return{t:'arr',items,ln}}
   if(x.k=='id'){if(x.v=='true')return{t:'bool',v:true};if(x.v=='false')return{t:'bool',v:false};if(x.v=='na'&&!isOp('('))return{t:'na'};
    if(isOp('(')){i++;const args=[];if(!isOp(')')){for(;;){let nm=null;if(tk[i]&&tk[i].k=='id'&&tk[i+1]&&tk[i+1].k=='op'&&tk[i+1].v=='='){nm=tk[i].v;i+=2}args.push({nm,e:tern()});if(isOp(',')){i++;continue}break}}if(!isOp(')'))E("Expected ')' to close the call to "+x.v);i++;return{t:'call',name:x.v,args,id:++PN_ID,ln}}
    return{t:'id',v:x.v,ln}}
   E("Unexpected '"+x.v+"'")}
  const e=tern();return{e,i}}
 const exprAll=(tk,ln)=>{const r=expr(tk,ln);if(r.i<tk.length)throw new PineErr("Unexpected '"+tk[r.i].v+"'",ln);return r.e};
 function block(ind){const out=[];while(p<lines.length&&lines[p].ind>=ind){if(lines[p].ind>ind)throw new PineErr('Unexpected indentation',lines[p].ln);out.push(stmt(ind))}return out}
 const sub=ind=>(p<lines.length&&lines[p].ind>ind)?block(lines[p].ind):[];
 function stmt(ind){const L=lines[p++],ln=L.ln,tk=pnTok(L.txt,ln),f=tk[0];
  if(f.k=='id'&&f.v=='if'){const cond=exprAll(tk.slice(1),ln),body=sub(ind);let els=null;
   if(p<lines.length&&lines[p].ind==ind&&/^else\b/.test(lines[p].txt)){if(/^else\s+if\b/.test(lines[p].txt)){lines[p].txt=lines[p].txt.replace(/^else\s+/,'');els=[stmt(ind)]}else{p++;els=sub(ind)}}
   return{t:'if',cond,body,els,ln}}
  if(f.k=='id'&&f.v=='for'){
   const v=tk[1];if(!v||v.k!='id'||!tk[2]||tk[2].v!='=')throw new PineErr("Use: for i = start to end",ln);let rest=tk.slice(3),ti=rest.findIndex(x=>x.k=='id'&&x.v=='to');if(ti<0)throw new PineErr("Missing 'to' in for loop",ln);const bi=rest.findIndex(x=>x.k=='id'&&x.v=='by');
   const from=exprAll(rest.slice(0,ti),ln),to=exprAll(rest.slice(ti+1,bi<0?rest.length:bi),ln),by=bi<0?null:exprAll(rest.slice(bi+1),ln);return{t:'for',v:v.v,from,to,by,body:sub(ind),ln}}
  if(f.k=='id'&&f.v=='while')return{t:'while',cond:exprAll(tk.slice(1),ln),body:sub(ind),ln};
  if(f.k=='id'&&(f.v=='break'||f.v=='continue')&&tk.length==1)return{t:f.v,ln};
  if(f.k=='id'&&f.v=='switch')throw new PineErr("'switch' is not supported yet, use if / else if",ln);
  if(f.k=='id'&&f.v=='import'||f.k=='id'&&(f.v=='type'||f.v=='method'))throw new PineErr("'"+f.v+"' is not supported yet",ln);
  /* function definition: name(params) => ... */
  if(f.k=='id'&&tk[1]&&tk[1].v=='('){let d=0,j=1;for(;j<tk.length;j++){if(tk[j].v=='(')d++;else if(tk[j].v==')'){d--;if(!d)break}}
   if(tk[j+1]&&tk[j+1].v=='=>'){const params=[];let cur=[];for(let q=2;q<j;q++){if(tk[q].v==','){params.push(cur);cur=[]}else cur.push(tk[q])}if(cur.length)params.push(cur);
    const ps=params.map(a=>{const ids=a.filter(x=>x.k=='id'&&!TYPES.has(x.v));return ids[0].v});const after=tk.slice(j+2);
    return{t:'fn',name:f.v,params:ps,body:after.length?[{t:'expr',e:exprAll(after,ln),ln}]:sub(ind),ln}}}
  /* tuple: [a, b] = expr */
  if(f.k=='op'&&f.v=='['){let j=1;const names=[];for(;j<tk.length&&tk[j].v!=']';j++)if(tk[j].k=='id')names.push(tk[j].v);if(tk[j+1]&&tk[j+1].v=='=')return{t:'tuple',names,e:exprAll(tk.slice(j+2),ln),ln}}
  /* declaration / assignment */
  let q=0,isVar=false;while(tk[q]&&tk[q].k=='id'&&(tk[q].v=='var'||tk[q].v=='varip')){isVar=true;q++}while(tk[q]&&tk[q].k=='id'&&TYPES.has(tk[q].v)&&tk[q+1]&&tk[q+1].k=='id')q++;
  if(tk[q]&&tk[q].k=='id'&&tk[q+1]&&tk[q+1].k=='op'){const o=tk[q+1].v;
   if(o=='=')return{t:'decl',name:tk[q].v,isVar,e:exprAll(tk.slice(q+2),ln),ln};
   if([':=','+=','-=','*=','/=','%='].includes(o))return{t:'asg',name:tk[q].v,o,e:exprAll(tk.slice(q+2),ln),ln}}
  return{t:'expr',e:exprAll(tk,ln),ln}}
 const prog=block(lines.length?lines[0].ind:0);if(p<lines.length)throw new PineErr('Unexpected indentation',lines[p].ln);return prog}
/* ---------- runtime ---------- */
function pineRun(code,bars,ov,env){ov=ov||{};const R={meta:{title:'Script',overlay:false},inputs:[],plots:[],shapes:[],bg:null,hlines:[],warn:[],err:null,errLn:null};
 try{const prog=pnParse(code),n=bars.length;if(!n)throw new PineErr('No candles to run on');let I=0,ops=0;const MAX=60e6;
  const nyOff=env&&env.off?env.off:()=>0,cache={};const nyo=t=>{const h=Math.floor(t/3600);return cache[h]??=nyOff(h*3600*1000)};
  const SER={open:[],high:[],low:[],close:[],volume:[],hl2:[],hlc3:[],ohlc4:[],hlcc4:[],time:[],bar_index:[],tr:[],dayofweek:[],hour:[],minute:[],month:[],year:[],dayofmonth:[]};
  bars.forEach((b,k)=>{SER.open.push(b.open);SER.high.push(b.high);SER.low.push(b.low);SER.close.push(b.close);SER.volume.push(b.volume||0);SER.hl2.push((b.high+b.low)/2);SER.hlc3.push((b.high+b.low+b.close)/3);SER.ohlc4.push((b.open+b.high+b.low+b.close)/4);SER.hlcc4.push((b.high+b.low+2*b.close)/4);SER.time.push(b.time*1000);SER.bar_index.push(k);
   const pc=k?bars[k-1].close:NaN;SER.tr.push(k?Math.max(b.high-b.low,Math.abs(b.high-pc),Math.abs(b.low-pc)):b.high-b.low);
   const d=new Date((b.time+nyo(b.time))*1000);SER.dayofweek.push(d.getUTCDay()+1);SER.hour.push(d.getUTCHours());SER.minute.push(d.getUTCMinutes());SER.month.push(d.getUTCMonth()+1);SER.year.push(d.getUTCFullYear());SER.dayofmonth.push(d.getUTCDate())});
  const CONST={'barstate.islast':null,'barstate.isfirst':null,'barstate.isconfirmed':true,'barstate.isnew':true,'barstate.ishistory':true,'barstate.isrealtime':false,'timeframe.period':env&&env.tf||'5','syminfo.ticker':'MNQ','syminfo.tickerid':'CME_MINI:MNQ1!','syminfo.mintick':0.25,'syminfo.pointvalue':2,'math.pi':Math.PI,'math.e':Math.E,'last_bar_index':n-1,
   'plot.style_line':'line','plot.style_linebr':'linebr','plot.style_histogram':'histogram','plot.style_columns':'columns','plot.style_circles':'circles','plot.style_cross':'cross','plot.style_area':'area','plot.style_areabr':'area','plot.style_stepline':'stepline','hline.style_solid':'solid','hline.style_dashed':'dashed','hline.style_dotted':'dotted',
   'shape.triangleup':'up','shape.triangledown':'down','shape.arrowup':'up','shape.arrowdown':'down','shape.labelup':'up','shape.labeldown':'down','shape.circle':'circle','shape.square':'square','shape.diamond':'circle','shape.xcross':'circle','shape.cross':'circle','shape.flag':'up',
   'location.abovebar':'aboveBar','location.belowbar':'belowBar','location.top':'aboveBar','location.bottom':'belowBar','location.absolute':'inBar','size.auto':1,'size.tiny':.7,'size.small':1,'size.normal':1.5,'size.large':2,'size.huge':3,
   'dayofweek.sunday':1,'dayofweek.monday':2,'dayofweek.tuesday':3,'dayofweek.wednesday':4,'dayofweek.thursday':5,'dayofweek.friday':6,'dayofweek.saturday':7,'extend.none':'none','extend.right':'right','extend.left':'left','extend.both':'both','display.all':1,'display.none':0,'display.pane':1,'display.data_window':0};
  for(const k in PN_COL)CONST['color.'+k]=PN_COL[k];
  const G=new Map(),UF=new Map(),STATE=new Map(),stack=[],inV={},plotIx={};let flow=null;
  const chk=()=>{if(++ops>MAX)throw new PineErr('The script is too slow (too many operations). Reduce loop sizes.')};
  const num=x=>typeof x=='number'?x:(typeof x=='boolean'?(x?1:0):NaN),tru=x=>x===true||(typeof x=='number'&&x!==0&&!isNaN(x));
  const hexRgb=c=>{if(typeof c!='string')return null;let m=/^#([0-9a-f]{6})([0-9a-f]{2})?$/i.exec(c);if(m){const v=parseInt(m[1],16);return[v>>16&255,v>>8&255,v&255,m[2]?parseInt(m[2],16)/255:1]}m=/^#([0-9a-f]{3})$/i.exec(c);if(m){const s=m[1];return[parseInt(s[0]+s[0],16),parseInt(s[1]+s[1],16),parseInt(s[2]+s[2],16),1]}m=/^rgba?\(([^)]+)\)/.exec(c);if(m){const q=m[1].split(',').map(Number);return[q[0],q[1],q[2],q[3]==null?1:q[3]]}return null};
  const stOf=(nd)=>{const k=stack.join('/')+'#'+nd.id;let o=STATE.get(k);if(!o){o={};STATE.set(k,o)}return o};
  const ring=(o,v,len)=>{(o.b??=[]).push(v);if(o.b.length>len)o.b.shift();return o.b};
  const mean=a=>a.reduce((x,y)=>x+y,0)/a.length;
  const emaStep=(o,v,len,alpha)=>{if(o.v===undefined){const b=ring(o,v,len);if(b.length<len||b.some(isNaN))return NaN;o.v=mean(b);return o.v}if(isNaN(v))return o.v;o.v=alpha*v+(1-alpha)*o.v;return o.v};
  const hi=(o,v,len)=>Math.max(...ring(o,v,len)),lo=(o,v,len)=>Math.min(...ring(o,v,len));
  const winFull=(b,len)=>b.length>=len&&!b.some(isNaN);
  const parseSession=s=>{const m=/^(\d{2})(\d{2})-(\d{2})(\d{2})/.exec(String(s||''));return m?[+m[1]*60+ +m[2],+m[3]*60+ +m[4]]:null};
  const F={
   'indicator':{p:['title','shorttitle','overlay'],f:a=>{R.meta.title=String(a[0]||'Script');R.meta.overlay=a[2]===true;return 0}},
     'strategy':{va:1,f:()=>{throw new PineErr('strategy() scripts are not supported. Use indicator() instead.')}},
   'alertcondition':{p:[],f:()=>0},'alert':{p:[],f:()=>0},'fill':{p:[],f:()=>{if(!R.warn.includes('fill() is ignored'))R.warn.push('fill() is ignored');return 0}},
   'plot':{p:['series','title','color','linewidth','style','trackprice','histbase','offset','join','editable','show_last','display'],f:(a,nd)=>{let P=plotIx[nd.id];if(!P){P=plotIx[nd.id]={title:a[1]||'Plot '+(R.plots.length+1),width:a[3]||1,style:a[4]||'line',base:a[6]||0,offset:a[7]||0,color0:a[2]||'#2962FF',v:new Array(n).fill(NaN),c:new Array(n).fill(null)};R.plots.push(P)}P.v[I]=num(a[0]);P.c[I]=typeof a[2]=='string'?a[2]:null;return a[0]}},
   'plotshape':{p:['series','title','style','location','color','offset','text','textcolor','editable','size','show_last','display'],f:(a)=>{if(tru(a[0]))R.shapes.push({i:I+(a[5]||0),shape:a[2]||'circle',loc:a[3]||'aboveBar',color:a[4]||'#2962FF',text:a[6]||'',tcolor:a[7],size:a[9]||1});return 0}},
   'plotchar':{p:['series','title','char','location','color','offset','text','textcolor','editable','size','show_last','display'],f:(a)=>{if(tru(a[0]))R.shapes.push({i:I+(a[5]||0),shape:'circle',loc:a[3]||'aboveBar',color:a[4]||'#2962FF',text:a[6]||a[2]||'',size:a[9]||1});return 0}},
   'plotarrow':{p:['series','title','colorup','colordown','offset','minheight','maxheight','editable','show_last','display'],f:(a)=>{const v=num(a[0]);if(v>0)R.shapes.push({i:I+(a[4]||0),shape:'up',loc:'belowBar',color:a[2]||'#089981',text:'',size:1});else if(v<0)R.shapes.push({i:I+(a[4]||0),shape:'down',loc:'aboveBar',color:a[3]||'#F23645',text:'',size:1});return 0}},
   'bgcolor':{p:['color','offset','editable','show_last','title','display'],f:(a)=>{R.bg??=new Array(n).fill(null);if(typeof a[0]=='string')R.bg[Math.max(0,Math.min(n-1,I+(a[1]||0)))]=a[0];return 0}},
   'hline':{p:['price','title','color','linestyle','linewidth','editable','display'],f:(a,nd)=>{if(!plotIx['h'+nd.id]){plotIx['h'+nd.id]=1;R.hlines.push({price:num(a[0]),title:a[1]||'',color:a[2]||'#787B86',style:a[3]||'dashed',width:a[4]||1})}return a[0]}},
   'color.new':{p:['color','transp'],f:a=>{const c=hexRgb(a[0]);if(!c)return a[0];return`rgba(${c[0]},${c[1]},${c[2]},${(1-(num(a[1])||0)/100).toFixed(3)})`}},
   'color.rgb':{p:['r','g','b','transp'],f:a=>`rgba(${a[0]},${a[1]},${a[2]},${(1-(num(a[3])||0)/100).toFixed(3)})`},
   'na':{p:['x'],f:a=>typeof a[0]=='number'?isNaN(a[0]):a[0]==null},'nz':{p:['x','r'],f:a=>(typeof a[0]=='number'&&isNaN(a[0]))?(a[1]===undefined?0:a[1]):a[0]},
   'fixnan':{p:['x'],f:(a,nd)=>{const o=stOf(nd);if(!isNaN(num(a[0])))o.v=a[0];return o.v===undefined?NaN:o.v}},
   'int':{p:['x'],f:a=>Math.trunc(num(a[0]))},'float':{p:['x'],f:a=>num(a[0])},'bool':{p:['x'],f:a=>tru(a[0])},
   'str.tostring':{p:['x','fmt'],f:a=>typeof a[0]=='number'?(isNaN(a[0])?'NaN':String(+a[0].toFixed(4))):String(a[0])},
   'math.abs':{p:['x'],f:a=>Math.abs(a[0])},'math.sqrt':{p:['x'],f:a=>Math.sqrt(a[0])},'math.log':{p:['x'],f:a=>Math.log(a[0])},'math.log10':{p:['x'],f:a=>Math.log10(a[0])},'math.exp':{p:['x'],f:a=>Math.exp(a[0])},'math.sign':{p:['x'],f:a=>Math.sign(a[0])},
   'math.floor':{p:['x'],f:a=>Math.floor(a[0])},'math.ceil':{p:['x'],f:a=>Math.ceil(a[0])},'math.round':{p:['x','p'],f:a=>{const k=Math.pow(10,a[1]||0);return Math.round(a[0]*k)/k}},'math.pow':{p:['a','b'],f:a=>Math.pow(a[0],a[1])},
   'math.sin':{p:['x'],f:a=>Math.sin(a[0])},'math.cos':{p:['x'],f:a=>Math.cos(a[0])},'math.tan':{p:['x'],f:a=>Math.tan(a[0])},'math.atan':{p:['x'],f:a=>Math.atan(a[0])},'math.round_to_mintick':{p:['x'],f:a=>Math.round(a[0]*4)/4},
   'math.max':{va:1,f:a=>a.some(x=>x!==x)?NaN:Math.max(...a)},'math.min':{va:1,f:a=>a.some(x=>x!==x)?NaN:Math.min(...a)},'math.avg':{va:1,f:a=>mean(a)},
   'ta.sma':{p:['src','len'],f:(a,nd)=>{const o=stOf(nd),b=ring(o,num(a[0]),a[1]);return winFull(b,a[1])?mean(b):NaN}},
   'ta.ema':{p:['src','len'],f:(a,nd)=>emaStep(stOf(nd),num(a[0]),a[1],2/(a[1]+1))},
   'ta.rma':{p:['src','len'],f:(a,nd)=>emaStep(stOf(nd),num(a[0]),a[1],1/a[1])},
   'ta.wma':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]);if(!winFull(b,a[1]))return NaN;let s=0,w=0;b.forEach((v,k)=>{s+=v*(k+1);w+=k+1});return s/w}},
   'ta.vwma':{p:['src','len'],f:(a,nd)=>{const o=stOf(nd),b=ring(o,num(a[0])*SER.volume[I],a[1]),c=ring(o.q??={},SER.volume[I],a[1]);if(!winFull(b,a[1]))return NaN;const sv=c.reduce((x,y)=>x+y,0);return sv?b.reduce((x,y)=>x+y,0)/sv:NaN}},
   'ta.stdev':{p:['src','len','biased'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]);if(!winFull(b,a[1]))return NaN;const m=mean(b),v=b.reduce((s,x)=>s+(x-m)*(x-m),0)/(a[2]===false?a[1]-1:a[1]);return Math.sqrt(v)}},
   'ta.highest':{p:['src','len'],f:(a,nd)=>{let s=a[0],l=a[1];if(l===undefined){l=a[0];s=SER.high[I]}const b=ring(stOf(nd),num(s),l);return winFull(b,l)?Math.max(...b):NaN}},
   'ta.lowest':{p:['src','len'],f:(a,nd)=>{let s=a[0],l=a[1];if(l===undefined){l=a[0];s=SER.low[I]}const b=ring(stOf(nd),num(s),l);return winFull(b,l)?Math.min(...b):NaN}},
   'ta.highestbars':{p:['src','len'],f:(a,nd)=>{let s=a[0],l=a[1];if(l===undefined){l=a[0];s=SER.high[I]}const b=ring(stOf(nd),num(s),l);if(!winFull(b,l))return NaN;return b.lastIndexOf(Math.max(...b))-(b.length-1)}},
   'ta.lowestbars':{p:['src','len'],f:(a,nd)=>{let s=a[0],l=a[1];if(l===undefined){l=a[0];s=SER.low[I]}const b=ring(stOf(nd),num(s),l);if(!winFull(b,l))return NaN;return b.lastIndexOf(Math.min(...b))-(b.length-1)}},
   'ta.change':{p:['src','len'],f:(a,nd)=>{const l=a[1]||1,b=ring(stOf(nd),num(a[0]),l+1);return b.length>l?b[l]-b[0]:NaN}},
   'ta.mom':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]+1);return b.length>a[1]?b[a[1]]-b[0]:NaN}},
   'ta.roc':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]+1);return b.length>a[1]?100*(b[a[1]]-b[0])/b[0]:NaN}},
   'ta.sum':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]);return winFull(b,a[1])?b.reduce((x,y)=>x+y,0):NaN}},
   'math.sum':{p:['src','len'],f:(a,nd)=>F['ta.sum'].f(a,nd)},
   'ta.cum':{p:['src'],f:(a,nd)=>{const o=stOf(nd);o.s=(o.s||0)+(isNaN(num(a[0]))?0:num(a[0]));return o.s}},
   'ta.crossover':{p:['a','b'],f:(a,nd)=>{const o=stOf(nd),r=o.pa!==undefined&&num(a[0])>num(a[1])&&o.pa<=o.pb;o.pa=num(a[0]);o.pb=num(a[1]);return r}},
   'ta.crossunder':{p:['a','b'],f:(a,nd)=>{const o=stOf(nd),r=o.pa!==undefined&&num(a[0])<num(a[1])&&o.pa>=o.pb;o.pa=num(a[0]);o.pb=num(a[1]);return r}},
   'ta.cross':{p:['a','b'],f:(a,nd)=>{const o=stOf(nd),r=o.pa!==undefined&&((num(a[0])>num(a[1])&&o.pa<=o.pb)||(num(a[0])<num(a[1])&&o.pa>=o.pb));o.pa=num(a[0]);o.pb=num(a[1]);return r}},
   'ta.barssince':{p:['cond'],f:(a,nd)=>{const o=stOf(nd);if(tru(a[0]))o.c=0;else if(o.c!==undefined)o.c++;return o.c===undefined?NaN:o.c}},
   'ta.valuewhen':{p:['cond','src','occ'],f:(a,nd)=>{const o=stOf(nd);o.l??=[];if(tru(a[0]))o.l.push(a[1]);const k=o.l.length-1-(a[2]||0);return k>=0?o.l[k]:NaN}},
   'ta.rising':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]+1);if(b.length<=a[1])return false;for(let k=1;k<b.length;k++)if(!(b[k]>b[k-1]))return false;return true}},
   'ta.falling':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]+1);if(b.length<=a[1])return false;for(let k=1;k<b.length;k++)if(!(b[k]<b[k-1]))return false;return true}},
   'ta.tr':{p:['h'],v:1,f:()=>SER.tr[I]},
   'ta.atr':{p:['len'],f:(a,nd)=>emaStep(stOf(nd),SER.tr[I],a[0],1/a[0])},
   'ta.rsi':{p:['src','len'],f:(a,nd)=>{const o=stOf(nd),v=num(a[0]);if(o.pv===undefined){o.pv=v;return NaN}const d=v-o.pv;o.pv=v;const up=emaStep(o.u??={},Math.max(d,0),a[1],1/a[1]),dn=emaStep(o.d??={},Math.max(-d,0),a[1],1/a[1]);if(isNaN(up)||isNaN(dn))return NaN;return dn==0?100:up==0?0:100-100/(1+up/dn)}},
   'ta.macd':{p:['src','fast','slow','sig'],f:(a,nd)=>{const o=stOf(nd),v=num(a[0]),m=emaStep(o.f??={},v,a[1],2/(a[1]+1))-emaStep(o.s??={},v,a[2],2/(a[2]+1)),sg=emaStep(o.g??={},m,a[3],2/(a[3]+1));return[m,sg,m-sg]}},
   'ta.bb':{p:['src','len','mult'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]);if(!winFull(b,a[1]))return[NaN,NaN,NaN];const m=mean(b),sd=Math.sqrt(b.reduce((s,x)=>s+(x-m)*(x-m),0)/a[1]);return[m,m+a[2]*sd,m-a[2]*sd]}},
   'ta.stoch':{p:['src','high','low','len'],f:(a,nd)=>{const o=stOf(nd),h=ring(o.h??={},num(a[1]),a[3]),l=ring(o.l??={},num(a[2]),a[3]);if(!winFull(h,a[3])||!winFull(l,a[3]))return NaN;const hh=Math.max(...h),ll=Math.min(...l);return hh==ll?NaN:100*(num(a[0])-ll)/(hh-ll)}},
   'ta.cci':{p:['src','len'],f:(a,nd)=>{const b=ring(stOf(nd),num(a[0]),a[1]);if(!winFull(b,a[1]))return NaN;const m=mean(b),md=b.reduce((s,x)=>s+Math.abs(x-m),0)/a[1];return md?(num(a[0])-m)/(0.015*md):0}},
   'ta.pivothigh':{p:['src','left','right'],f:(a,nd)=>{let s=a[0],l=a[1],r=a[2];if(r===undefined){r=a[1];l=a[0];s=SER.high[I]}const b=ring(stOf(nd),num(s),l+r+1);if(b.length<l+r+1)return NaN;const c=b[l];for(let k=0;k<b.length;k++){if(k<l&&!(c>b[k]))return NaN;if(k>l&&!(c>=b[k]))return NaN}return c}},
   'ta.pivotlow':{p:['src','left','right'],f:(a,nd)=>{let s=a[0],l=a[1],r=a[2];if(r===undefined){r=a[1];l=a[0];s=SER.low[I]}const b=ring(stOf(nd),num(s),l+r+1);if(b.length<l+r+1)return NaN;const c=b[l];for(let k=0;k<b.length;k++){if(k<l&&!(c<b[k]))return NaN;if(k>l&&!(c<=b[k]))return NaN}return c}},
   'ta.vwap':{p:['src'],v:1,f:(a,nd)=>{const o=stOf(nd),src=a[0]===undefined?SER.hlc3[I]:num(a[0]),t=bars[I].time,sess=Math.floor((t+nyo(t)-64800)/86400);if(o.sess!==sess){o.sess=sess;o.pv=0;o.v=0}const vol=SER.volume[I]||1;o.pv+=src*vol;o.v+=vol;return o.pv/o.v}},
   'time':{p:['tf','session','tz'],f:(a)=>{const s=parseSession(a[1]);if(!s)return SER.time[I];const m=SER.hour[I]*60+SER.minute[I];const ok=s[0]<=s[1]?(m>=s[0]&&m<s[1]):(m>=s[0]||m<s[1]);return ok?SER.time[I]:NaN}},
   'input':{p:['defval','title'],inp:1},'input.int':{p:['defval','title','minval','maxval','step','tooltip','inline','group'],inp:'int'},'input.float':{p:['defval','title','minval','maxval','step','tooltip','inline','group'],inp:'float'},'input.bool':{p:['defval','title','tooltip','inline','group'],inp:'bool'},
   'input.string':{p:['defval','title','options','tooltip','inline','group'],inp:'string'},'input.color':{p:['defval','title','tooltip','inline','group'],inp:'color'},'input.source':{p:['defval','title','tooltip','inline','group'],inp:'source'},'input.timeframe':{p:['defval','title'],inp:'string'},'input.session':{p:['defval','title'],inp:'string'}};
  CONST['barstate.isfirst']=false;
  const callFn=(nd,sc)=>{chk();const name=nd.name;
   if(UF.has(name)){const fn=UF.get(name),sc2={vars:new Map(),parent:null,fn:1};const vals=nd.args.map(x=>ev(x.e,sc));fn.params.forEach((p,k)=>sc2.vars.set(p,vals[k]===undefined?NaN:vals[k]));
    stack.push(nd.id);let r;try{r=run(fn.body,sc2)}finally{stack.pop()}return r}
   const sp=F[name];if(!sp){if(/^(label|line|box|table|array|map|matrix|request|strategy|chart|polyline|linefill)\./.test(name))throw new PineErr("'"+name+"' is not supported yet",nd.ln);throw new PineErr("Unknown function '"+name+"'",nd.ln)}
   if(sp.inp){const a=[];nd.args.forEach((x,k)=>{if(x.nm){const q=sp.p.indexOf(x.nm);if(q>=0)a[q]=ev(x.e,sc)}else a[k]=ev(x.e,sc)});const key=a[1]||('Input '+(R.inputs.length+1));
    let d=inV[nd.id];if(!d){let kind=sp.inp===1?(typeof a[0]=='boolean'?'bool':typeof a[0]=='number'?'float':typeof a[0]=='string'&&/^#|^rgba?\(/.test(a[0])?'color':'string'):sp.inp,def=a[0],srcName=null;
     if(kind=='source'){const e0=nd.args.find((x,k)=>!x.nm&&k==0||x.nm=='defval');srcName=e0&&e0.e.t=='id'?e0.e.v:'close';def=srcName}
     if(kind=='int'&&typeof def=='number')def=Math.trunc(def);const opt=nd.args.find(x=>x.nm=='options'),o={id:nd.id,title:String(key),kind,def,min:a[2],max:a[3],step:a[4],options:kind=='string'&&a[2]&&Array.isArray(a[2])?a[2]:null};if(sp.inp=='string'||sp.inp=='source'){o.min=undefined;o.max=undefined}
     if(sp.inp=='string'&&opt)o.options=ev(opt.e,sc);let val=ov[o.title]!==undefined?ov[o.title]:def;if(kind=='int'||kind=='float')val=+val;if(kind=='bool')val=val===true||val==='true';d=inV[nd.id]={o,val};R.inputs.push(o)}
    if(d.o.kind=='source'){const nm=SER[d.val]?d.val:'close';return SER[nm][I]}return d.val}
   const a=[];if(sp.va){nd.args.forEach(x=>a.push(ev(x.e,sc)))}else{nd.args.forEach((x,k)=>{if(x.nm){const q=sp.p.indexOf(x.nm);if(q<0)throw new PineErr("'"+name+"' has no argument named '"+x.nm+"'",nd.ln);a[q]=ev(x.e,sc)}else{if(k>=sp.p.length)throw new PineErr("Too many arguments for "+name+"()",nd.ln);a[k]=ev(x.e,sc)}})}
   if(['ta.sma','ta.ema','ta.rma','ta.wma','ta.vwma','ta.stdev','ta.rsi','ta.bb','ta.cci','ta.mom','ta.roc','ta.sum','math.sum'].includes(name)&&(typeof a[1]!='number'||a[1]<1||a[1]!=Math.floor(a[1])))throw new PineErr(name+"() needs a whole-number length of 1 or more",nd.ln);
   try{return sp.f(a,nd)}catch(e){if(e instanceof PineErr)throw e;throw new PineErr(e.message,nd.ln)}};
  const getVar=(nd,sc)=>{const name=nd.v;for(let s=sc;s;s=s.parent)if(s.vars&&s.vars.has(name))return s.vars.get(name);
   const g=G.get(name);if(g){const v=g.s[I];return v===undefined?NaN:v}if(name in SER)return SER[name][I];
   if(name=='barstate.islast')return I==n-1;if(name=='barstate.isfirst')return I==0;if(name in CONST)return CONST[name];
   const sp=F[name];if(sp&&sp.v)return sp.f([],{id:'v'+name});throw new PineErr("Undefined variable '"+name+"'",nd.ln)};
  const ev=(nd,sc)=>{chk();switch(nd.t){
   case 'num':case 'str':case 'bool':return nd.v;case 'na':return NaN;case 'id':return getVar(nd,sc);
   case 'arr':return nd.items.map(x=>ev(x,sc));
   case 'un':{const v=ev(nd.e,sc);return nd.o=='-'?-num(v):!tru(v)}
   case 'bin':{if(nd.o=='and'){return tru(ev(nd.l,sc))&&tru(ev(nd.r,sc))}if(nd.o=='or'){return tru(ev(nd.l,sc))||tru(ev(nd.r,sc))}
    const l=ev(nd.l,sc),r=ev(nd.r,sc);switch(nd.o){case '+':return(typeof l=='string'||typeof r=='string')?String(l)+String(r):num(l)+num(r);case '-':return num(l)-num(r);case '*':return num(l)*num(r);case '/':return num(l)/num(r);case '%':return num(l)%num(r);
     case '==':return l===r||(typeof l=='number'&&typeof r=='number'&&l==r);case '!=':return!(l===r||(typeof l=='number'&&typeof r=='number'&&l==r));case '<':return num(l)<num(r);case '>':return num(l)>num(r);case '<=':return num(l)<=num(r);case '>=':return num(l)>=num(r)}return NaN}
   case 'tern':return tru(ev(nd.c,sc))?ev(nd.a,sc):ev(nd.b,sc);
   case 'idx':{const k=num(ev(nd.x,sc));if(isNaN(k)||k<0)return NaN;if(nd.b.t=='id'){const name=nd.b.v;let local=false;for(let s=sc;s;s=s.parent)if(s.vars&&s.vars.has(name))local=true;if(local)throw new PineErr("History [] on local variables is not supported. Declare '"+name+"' at the top level of the script.",nd.ln);
     const g=G.get(name);if(g){const v=g.s[I-k];return v===undefined?NaN:v}if(name in SER){const v=SER[name][I-k];return v===undefined?NaN:v}}
    const v=ev(nd.b,sc);nd.h[I]=v;const q=nd.h[I-k];return q===undefined?NaN:q}
   case 'call':return callFn(nd,sc)}
   throw new PineErr('Cannot evaluate '+nd.t)};
  const declare=(nm,val,sc)=>{if(!sc.parent&&!sc.fn&&!sc.vars){let g=G.get(nm);if(!g){g={s:[],var:false};G.set(nm,g)}g.s[I]=val}else sc.vars.set(nm,val)};
  const assign=(nm,val,sc,ln)=>{for(let s=sc;s;s=s.parent)if(s.vars&&s.vars.has(nm)){s.vars.set(nm,val);return}const g=G.get(nm);if(g){g.s[I]=val;return}throw new PineErr("Cannot assign to '"+nm+"' because it was not declared",ln)};
  const lastVal=x=>x;
  function run(stmts,sc){let last=NaN;for(const s of stmts){if(flow)break;chk();switch(s.t){
    case 'expr':last=ev(s.e,sc);break;
    case 'decl':{if(s.isVar&&!sc.vars){let g=G.get(s.name);if(!g){g={s:[],var:true};G.set(s.name,g);g.s[I]=ev(s.e,sc)}else g.s[I]=g.s[I-1]!==undefined?g.s[I-1]:g.s[I]}else{const v=ev(s.e,sc);declare(s.name,v,sc);last=v}break}
    case 'asg':{let v=ev(s.e,sc);if(s.o!=':='){let cur=getVar({v:s.name,ln:s.ln},sc);const o=s.o[0];v=o=='+'?num(cur)+num(v):o=='-'?num(cur)-num(v):o=='*'?num(cur)*num(v):o=='/'?num(cur)/num(v):num(cur)%num(v)}assign(s.name,v,sc,s.ln);last=v;break}
    case 'tuple':{const v=ev(s.e,sc);if(!Array.isArray(v))throw new PineErr('Expected a function that returns several values',s.ln);s.names.forEach((nm,k)=>{if(nm!='_')declare(nm,v[k],sc)});break}
    case 'fn':UF.set(s.name,s);break;
    case 'if':{if(tru(ev(s.cond,sc))){const c2={vars:new Map(),parent:sc};last=run(s.body,c2)}else if(s.els){const c2={vars:new Map(),parent:sc};last=run(s.els,c2)}break}
    case 'for':{const a=num(ev(s.from,sc)),b=num(ev(s.to,sc)),st=s.by?num(ev(s.by,sc)):(a<=b?1:-1);if(!st)throw new PineErr('for loop step cannot be 0',s.ln);for(let v=a;st>0?v<=b:v>=b;v+=st){const c2={vars:new Map([[s.v,v]]),parent:sc};last=run(s.body,c2);if(flow=='break'){flow=null;break}if(flow=='continue')flow=null;chk()}break}
    case 'while':{let g=0;while(tru(ev(s.cond,sc))){if(++g>100000)throw new PineErr('while loop ran too long',s.ln);const c2={vars:new Map(),parent:sc};last=run(s.body,c2);if(flow=='break'){flow=null;break}if(flow=='continue')flow=null}break}
    case 'break':flow='break';break;case 'continue':flow='continue';break}}return last}
  const root={vars:null,parent:null};
  for(I=0;I<n;I++){/* carry var variables */for(const g of G.values())if(g.var&&g.s[I]===undefined)g.s[I]=g.s[I-1];stack.length=0;flow=null;run(prog,root)}
  R.n=n;R.G=G;
 }catch(e){R.err=e.message;R.errLn=e.ln||null;if(!(e instanceof PineErr))R.err='Internal error: '+e.message}
 return R}

/* ===== INDICATORS: Pine Script editor, list and chart rendering ===== */
const PI={list:[],res:{},ser:[],panes:[],mk:[],bg:[],pl:[],loaded:0,edit:null,open:0,cfg:null},
PI_EX=[
['EMA cross with arrows',`//@version=5
indicator("EMA cross", overlay=true)
fast = input.int(9, "Fast EMA", minval=1)
slow = input.int(21, "Slow EMA", minval=1)
f = ta.ema(close, fast)
s = ta.ema(close, slow)
plot(f, "Fast", color=color.orange, linewidth=2)
plot(s, "Slow", color=color.blue, linewidth=2)
plotshape(ta.crossover(f, s), "Up", shape.triangleup, location.belowbar, color.green, size=size.small)
plotshape(ta.crossunder(f, s), "Down", shape.triangledown, location.abovebar, color.red, size=size.small)`],
['Spinning top at resistance after a bull move',`//@version=5
indicator("Spinning top at resistance after a bull move", overlay=true)
spinBody = input.float(30, "Spinning top: body at most this % of the candle range", minval=1)
wickMin  = input.float(20, "Spinning top: each wick at least this % of the range", minval=1)
incDoji  = input.bool(true, "Also count doji candles")
lookback = input.int(4, "Bull move: candles to look back (before the signal candle)", minval=1)
minRise  = input.float(30, "Bull move: price rose at least this many points", minval=1)
needBull = input.bool(true, "The candle right before must be a green candle")
tol      = input.float(10, "Near resistance: within this many points", minval=0)
useSwing = input.bool(true, "Resistance: recent swing highs")
useDay   = input.bool(true, "Resistance: high of the day so far (from 18:00 NY)")
usePrev  = input.bool(true, "Resistance: previous day high")
showLvl  = input.bool(true, "Draw the resistance levels")
showAll  = input.bool(false, "Also mark other spinning tops in grey")

// resistance levels
newDay = hour == 18 and hour[1] != 18
var float dayH = na
var float prevH = na
if newDay
    prevH := dayH
    dayH := high
else
    dayH := math.max(nz(dayH, high), high)
ph = ta.pivothigh(high, 5, 5)
var float swA = na
var float swB = na
if not na(ph)
    swB := swA
    swA := ph
near(level) => not na(level) and math.abs(high - level) <= tol
atRes = (useSwing and (near(swA) or near(swB))) or (useDay and near(dayH[1])) or (usePrev and near(prevH))

// bull move before the candle
rise = close[1] - open[lookback]
bullMove = rise >= minRise and (not needBull or close[1] > open[1])

// the candle itself
rng = high - low
body = math.abs(close - open)
upW = high - math.max(open, close)
dnW = math.min(open, close) - low
bodyPct = rng > 0 ? body / rng * 100 : 100
isDoji = bodyPct <= 10
isSpin = rng > 0 and bodyPct <= spinBody and upW / rng * 100 >= wickMin and dnW / rng * 100 >= wickMin and (incDoji or not isDoji)
signal = isSpin and bullMove and atRes

plotshape(signal, "Spinning top at resistance", shape.triangledown, location.abovebar, color.orange, text="ST", size=size.small)
plotshape(showAll and isSpin and not signal, "Other spinning top", shape.circle, location.abovebar, color.gray, size=size.tiny)
bgcolor(signal ? color.new(color.orange, 85) : na)
plot(showLvl and useSwing ? swA : na, "Swing high", color=color.new(color.orange, 40), style=plot.style_linebr)
plot(showLvl and useDay ? dayH : na, "Day high", color=color.new(color.purple, 40), style=plot.style_linebr)
plot(showLvl and usePrev ? prevH : na, "Previous day high", color=color.new(color.yellow, 40), style=plot.style_linebr)`],
['Doji / spinning top finder',`//@version=5
indicator("Doji / spinning top", overlay=true)
dojiBody = input.float(10, "Doji: body is at most this % of the range", minval=1)
spinBody = input.float(30, "Spinning top: body is at most this % of the range", minval=1)
wickMin  = input.float(20, "Spinning top: each wick at least this % of the range", minval=1)
rng  = high - low
body = math.abs(close - open)
upW  = high - math.max(open, close)
dnW  = math.min(open, close) - low
isDoji = rng > 0 and body / rng * 100 <= dojiBody
isSpin = rng > 0 and not isDoji and body / rng * 100 <= spinBody and upW / rng * 100 >= wickMin and dnW / rng * 100 >= wickMin
plotshape(isDoji, "Doji", shape.diamond, location.abovebar, color.yellow, size=size.tiny)
plotshape(isSpin, "Spinning top", shape.circle, location.abovebar, color.aqua, size=size.tiny)`],
['NY session background',`//@version=5
indicator("NY session", overlay=true)
sess = input.session("0930-1100", "Session (New York time)")
inSess = not na(time(timeframe.period, sess))
bgcolor(inSess ? color.new(color.blue, 88) : na)`],
['Opening range 9:30-9:45',`//@version=5
indicator("Opening range", overlay=true)
inOR = not na(time(timeframe.period, "0930-0945"))
var float hi = na
var float lo = na
if inOR and not inOR[1]
    hi := high
    lo := low
if inOR
    hi := math.max(hi, high)
    lo := math.min(lo, low)
plot(hi, "OR high", color=color.green, style=plot.style_linebr)
plot(lo, "OR low", color=color.red, style=plot.style_linebr)`],
['Day high / low (from 18:00 NY)',`//@version=5
indicator("Day high / low", overlay=true)
newDay = hour == 18 and hour[1] != 18
var float dh = na
var float dl = na
if newDay
    dh := high
    dl := low
else
    dh := math.max(dh, high)
    dl := math.min(dl, low)
plot(dh, "High", color=color.orange, style=plot.style_linebr)
plot(dl, "Low", color=color.orange, style=plot.style_linebr)`],
['VWAP (resets 18:00 NY)',`//@version=5
indicator("VWAP", overlay=true)
plot(ta.vwap(hlc3), "VWAP", color=color.purple, linewidth=2)`],
['Bollinger Bands',`//@version=5
indicator("Bollinger Bands", overlay=true)
len = input.int(20, "Length", minval=1)
mult = input.float(2.0, "Multiplier", minval=0.1, step=0.1)
[mid, up, dn] = ta.bb(close, len, mult)
plot(mid, "Basis", color=color.orange)
plot(up, "Upper", color=color.blue)
plot(dn, "Lower", color=color.blue)`],
['RSI (own pane)',`//@version=5
indicator("RSI", overlay=false)
len = input.int(14, "Length", minval=1)
r = ta.rsi(close, len)
plot(r, "RSI", color=color.purple, linewidth=2)
hline(70, "Overbought", color.gray, hline.style_dashed)
hline(30, "Oversold", color.gray, hline.style_dashed)`],
['MACD (own pane)',`//@version=5
indicator("MACD", overlay=false)
[m, s, h] = ta.macd(close, 12, 26, 9)
plot(h, "Histogram", color=h >= 0 ? color.green : color.red, style=plot.style_columns)
plot(m, "MACD", color=color.blue)
plot(s, "Signal", color=color.orange)`]],
PI_HELP=`<b>What works</b> (Pine Script v5 style): <code>indicator()</code>, <code>input.int / float / bool / string / color / source / session</code>, variables (<code>=</code>, <code>:=</code>, <code>+=</code>, <code>var</code>), history <code>x[1]</code>, <code>if / else if / else</code>, <code>for</code>, <code>while</code>, your own functions (<code>f(x) =&gt;</code>), tuples <code>[a, b] = ...</code>, <code>? :</code>, <code>and / or / not</code>.<br>
<b>Series:</b> open high low close volume hl2 hlc3 ohlc4 hlcc4 time bar_index tr hour minute dayofweek month year dayofmonth (hour, minute and day are New York time).<br>
<b>ta.*</b> sma ema rma wma vwma rsi atr tr stdev highest lowest highestbars lowestbars change mom roc sum cum crossover crossunder cross barssince valuewhen rising falling macd bb stoch cci pivothigh pivotlow vwap.<br>
<b>math.*</b> abs max min avg sum round floor ceil sqrt pow log log10 exp sign sin cos tan atan pi. Also nz, na, fixnan, int, float, str.tostring, <code>time(timeframe.period, "0930-1600")</code> for sessions.<br>
<b>Output:</b> plot (line, histogram, columns, area, circles, stepline, linebr), plotshape, plotchar, plotarrow, hline, bgcolor, color.new, color.rgb and the named colours.<br>
<b>Not supported yet:</b> strategy(), label / line / box / table drawing objects, arrays and maps, switch, request.security (other timeframes), fill(), alerts. Scripts run on the chart timeframe you picked.`;
async function piLoad(){try{const r=await(await fetch('/api/plan_ind_get',{method:'POST',body:'{}'})).json();PI.list=r.list||[]}catch(e){}PI.loaded=1;piList()}
async function piPersist(){try{await fetch('/api/plan_ind_set',{method:'POST',body:JSON.stringify({list:PI.list.map(x=>({id:x.id,name:x.name,code:x.code,on:x.on,inputs:x.inputs||{}}))})})}catch(e){}}
const piBars=()=>PM.cur?PM.cur.data.map(x=>({time:x.u,open:x.open,high:x.high,low:x.low,close:x.close,volume:x.v||0})):[],
 piRun=(code,inp)=>pineRun(code,piBars(),inp||{},{off:ms=>off(PM_NY,ms),tf:String(PM_TF[PM.tf])});
function piClear(){PI.ser.forEach(s=>{try{s.ch.removeSeries(s.se)}catch(e){}});PI.pl.forEach(s=>{try{s.se.removePriceLine(s.l)}catch(e){}});PI.panes.forEach(p=>{try{p.main.unsubscribeVisibleLogicalRangeChange(p.h1)}catch(e){}try{p.ch.remove()}catch(e){}});const b=$('pm_panes');if(b)b.innerHTML='';PI.ser=[];PI.pl=[];PI.panes=[];PI.mk=[];PI.bg=[]}
function piSeries(ch,P,data){const col=P.color0,pts=[];let se;const st=P.style;
 if(st=='histogram'||st=='columns')se=ch.addHistogramSeries({color:col,base:P.base||0,priceLineVisible:false,lastValueVisible:false,title:P.title});
 else if(st=='area')se=ch.addAreaSeries({lineColor:col,topColor:col+'55',bottomColor:'rgba(0,0,0,0)',lineWidth:P.width,priceLineVisible:false,lastValueVisible:false,title:P.title});
 else se=ch.addLineSeries({color:col,lineWidth:P.width,priceLineVisible:false,lastValueVisible:!!PM.vw.ial,crosshairMarkerVisible:false,title:P.title,lineType:st=='stepline'?1:0,lineVisible:!(st=='circles'||st=='cross'),pointMarkersVisible:st=='circles'||st=='cross'});
 const oo=P.offset||0;for(let i=0;i<data.length;i++){const j=i-oo,v=j>=0&&j<P.v.length?P.v[j]:NaN;if(isNaN(v)||!isFinite(v))pts.push({time:data[i].time});else{const q={time:data[i].time,value:v};if(P.c[j])q.color=P.c[j];pts.push(q)}}se.setData(pts);return se}
function piPane(ind,W){const box=$('pm_panes'),d=document.createElement('div');d.style.cssText='position:relative;margin-top:2px';d.innerHTML=`<div style="position:absolute;left:8px;top:4px;z-index:3;font-size:12px;color:#cfd3dc;pointer-events:none">${esc(ind.name)}</div><div></div>`;box.appendChild(d);
 const ch=LightweightCharts.createChart(d.lastChild,{width:W,height:150,layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:12},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:84},timeScale:{visible:false,rightOffset:6}}),main=PM.cur.ch.timeScale(),pts=ch.timeScale();let busy=0;
 const rg=main.getVisibleLogicalRange();if(rg)pts.setVisibleLogicalRange(rg);const h1=r=>{if(busy||!r)return;busy=1;try{pts.setVisibleLogicalRange(r)}catch(e){}busy=0};main.subscribeVisibleLogicalRangeChange(h1);
 pts.subscribeVisibleLogicalRangeChange(r=>{if(busy||!r)return;busy=1;try{main.setVisibleLogicalRange(r)}catch(e){}busy=0});const p={ch,main,h1,mk:[]};PI.panes.push(p);return p}
function piRefresh(){const C=PM.cur;if(!C||!PI.loaded)return;piClear();const data=C.data,W=$('pm_ch').clientWidth;
 for(const ind of PI.list){if(!ind.on){delete PI.res[ind.id];continue}const r=PI.res[ind.id]=piRun(ind.code,ind.inputs);if(r.err)continue;
  const over=r.meta.overlay,pane=over?null:piPane(ind,W),host=over?C.ch:pane.ch;let first=null;
  r.plots.forEach(P=>{const se=piSeries(host,P,data);first=first||se;PI.ser.push({ch:host,se})});
  r.hlines.forEach(h=>{let tgt=over?C.se:first;if(!tgt){tgt=first=host.addLineSeries({lastValueVisible:false,priceLineVisible:false});PI.ser.push({ch:host,se:tgt})}PI.pl.push({se:tgt,l:tgt.createPriceLine({price:h.price,color:h.color,lineWidth:h.width,lineStyle:h.style=='solid'?0:h.style=='dotted'?1:2,axisLabelVisible:false,title:h.title})})});
  r.shapes.forEach(s=>{const d=data[s.i];if(!d)return;(over?PI.mk:pane.mk).push({time:d.time,position:s.loc,color:s.color,shape:s.shape=='up'?'arrowUp':s.shape=='down'?'arrowDown':s.shape,text:s.text||'',size:s.size||1})});
  if(over&&r.bg)PI.bg.push(r.bg);if(pane&&pane.mk.length&&first)first.setMarkers(pane.mk.sort((a,b)=>a.time-b.time))}
 pmApplyMarkers();piLegend();piList();DR.dirty=1}
function pmApplyMarkers(){const C=PM.cur;if(!C)return;C.se.setMarkers([...(C.lcm||[]),...(C.tm||[]),...PI.mk].sort((a,b)=>a.time-b.time))}
function piDrawBg(g,PW,PH){if(!PI.bg.length||!PM.cur)return;const ts=PM.cur.ch.timeScale(),r=ts.getVisibleLogicalRange();if(!r)return;const a=Math.max(0,Math.floor(r.from)-1),b=Math.min(PM.cur.data.length-1,Math.ceil(r.to)+1);for(const arr of PI.bg){for(let i=a;i<=b;i++){const c=arr[i];if(!c)continue;const x0=ts.logicalToCoordinate(i-.5),x1=ts.logicalToCoordinate(i+.5);if(x0==null||x1==null)continue;g.fillStyle=c;g.fillRect(x0,0,Math.max(1,x1-x0+.5),PH)}}}
function piLegend(){const el=$('pm_leg');if(!el)return;const eye=on=>`<svg width="15" height="15" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px">${on?'<path d="M2 10s3-5.5 8-5.5S18 10 18 10s-3 5.5-8 5.5S2 10 2 10z"/><circle cx="10" cy="10" r="2.3"/>':'<path d="M2 10s3-5.5 8-5.5S18 10 18 10s-3 5.5-8 5.5S2 10 2 10z"/><path d="M3 17L17 3"/>'}</svg>`;
 el.innerHTML=PI.list.map(x=>{const r=PI.res[x.id],vals=x.on&&r&&!r.err&&r.meta.overlay?r.plots.map(P=>{let v=NaN;for(let i=P.v.length-1;i>=0;i--)if(!isNaN(P.v[i])){v=P.v[i];break}return`<span style="color:${P.color0}">${isNaN(v)?'':pmF(v)}</span>`}).join(' '):'',bad=x.on&&r&&r.err;
  return`<div style="pointer-events:auto;display:inline-flex;align-items:center;gap:6px;cursor:pointer;padding:1px 6px;border-radius:5px;background:rgba(15,17,21,.55);${x.on?'':'opacity:.5;text-decoration:line-through'}" onclick="piOn('${x.id}',${!x.on})" title="${x.on?'Click to hide this indicator':'Click to show this indicator'}"><span style="color:${x.on?'#cfd3dc':'#8b93a7'}">${eye(x.on)}</span><span${bad?' class="l"':''}>${esc(x.name)}${r&&r.meta&&!r.meta.overlay&&x.on?' <span class="mu">(pane below)</span>':''}</span> ${vals}${bad?' <span class="l">error</span>':''}</div>`}).join('<br>')}
function piToggle(){PI.open=!PI.open;$('pi_panel').style.display=PI.open?'block':'none';piList()}
function piList(){const el=$('pi_panel'),btn=$('pi_btn');if(btn)btn.textContent='Indicators ('+PI.list.filter(x=>x.on).length+')';if(!el||!PI.open)return;
 el.innerHTML=(PI.list.length?PI.list.map(x=>{const r=PI.res[x.id],err=x.on&&r&&r.err;return`<div style="display:flex;gap:8px;align-items:center;padding:6px 0;border-top:1px solid #1c2230"><input type="checkbox" ${x.on?'checked':''} onchange="piOn('${x.id}',this.checked)"><b>${esc(x.name)}</b>${err?`<span class="l" style="font-size:12px">Error: ${esc(r.err)}</span>`:''}<span style="flex:1"></span><button onclick="piCfg('${x.id}')" title="Settings">Settings</button><button onclick="piEdit('${x.id}')" title="Edit the code">Edit code</button><button onclick="piDel('${x.id}')" title="Remove">Remove</button></div>${PI.cfg==x.id?piInputs(x):''}`}).join(''):'<div class="mu" style="padding:6px 0">No indicators yet.</div>')+`<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button class="on" onclick="piEdit(null)">+ New Pine Script</button><select onchange="piAddEx(this.value);this.selectedIndex=0"><option value="">Add an example...</option>${PI_EX.map((e,k)=>`<option value="${k}">${esc(e[0])}</option>`).join('')}</select></div>`}
function piInputs(x){const r=PI.res[x.id];if(!r||!r.inputs.length)return'<div class="mu" style="padding:6px 0 8px 26px">This script has no settings.</div>';return`<div style="padding:6px 0 10px 26px;display:flex;gap:14px;flex-wrap:wrap">${r.inputs.map(o=>{const v=x.inputs&&x.inputs[o.title]!==undefined?x.inputs[o.title]:o.def,t=esc(o.title),k=esc(JSON.stringify(o.title)).replace(/'/g,'&#39;');let c;
  if(o.kind=='bool')c=`<input type="checkbox" ${v===true||v==='true'?'checked':''} onchange="piSet('${x.id}',${k},this.checked)">`;
  else if(o.kind=='color')c=`<input type="color" value="${/^#[0-9a-f]{6}/i.test(v)?String(v).slice(0,7):'#2962ff'}" onchange="piSet('${x.id}',${k},this.value)" style="width:34px;height:26px;padding:0;border:0;background:none">`;
  else if(o.kind=='source')c=`<select onchange="piSet('${x.id}',${k},this.value)">${['open','high','low','close','hl2','hlc3','ohlc4','hlcc4'].map(s=>`<option ${s==v?'selected':''}>${s}</option>`).join('')}</select>`;
  else if(o.options&&o.options.length)c=`<select onchange="piSet('${x.id}',${k},this.value)">${o.options.map(s=>`<option ${s==v?'selected':''}>${esc(s)}</option>`).join('')}</select>`;
  else if(o.kind=='string')c=`<input class="pin" style="width:120px" value="${esc(v)}" onchange="piSet('${x.id}',${k},this.value)">`;
  else c=`<input class="pin" type="number" style="width:84px" value="${v}" ${o.min!=null?`min="${o.min}"`:''} ${o.max!=null?`max="${o.max}"`:''} step="${o.step||(o.kind=='int'?1:'any')}" onchange="piSet('${x.id}',${k},+this.value)">`;
  return`<label class="mu" style="flex-direction:row;align-items:center;gap:6px">${t} ${c}</label>`}).join('')}</div>`}
function piSet(id,k,v){const x=PI.list.find(q=>q.id==id);x.inputs=x.inputs||{};x.inputs[k]=v;piPersist();piRefresh()}
function piOn(id,on){PI.list.find(x=>x.id==id).on=on;piPersist();piRefresh()}
function piCfg(id){PI.cfg=PI.cfg==id?null:id;piList()}
function piDel(id){const x=PI.list.find(q=>q.id==id);if(!confirm('Remove "'+x.name+'" from the chart? Its code will be deleted.'))return;PI.list=PI.list.filter(q=>q.id!=id);piPersist();piRefresh()}
function piAddEx(k){if(k==='')return;const e=PI_EX[+k],r=piRun(e[1],{});if(r.err){$('pm_s').textContent='That example could not run: '+r.err;return}PI.list.push({id:'i'+Date.now(),name:r.meta.title,code:e[1],on:true,inputs:{}});piPersist();piRefresh()}
function piEdit(id){PI.edit=id;const x=id?PI.list.find(q=>q.id==id):null;$('pi_code').value=x?x.code:PI_EX[0][1];$('pi_err').textContent='';$('pi_ok').textContent=x?'Save and update':'Add to chart';$('pi_head').textContent=x?'Edit: '+x.name:'New Pine Script indicator';$('pi_modal').style.display='flex';$('pi_code').focus()}
function piClose(){$('pi_modal').style.display='none'}
function piSubmit(){const code=$('pi_code').value;if(!PM.cur){$('pi_err').textContent='Wait for the chart to load first.';return}const r=piRun(code,{});
 if(r.err){$('pi_err').textContent=r.err;if(r.errLn){const L=code.split('\n');let s=0;for(let i=0;i<r.errLn-1;i++)s+=L[i].length+1;const ta=$('pi_code');ta.focus();ta.setSelectionRange(s,s+(L[r.errLn-1]||'').length)}return}
 if(PI.edit){const x=PI.list.find(q=>q.id==PI.edit);x.code=code;x.name=r.meta.title}else PI.list.push({id:'i'+Date.now(),name:r.meta.title,code,on:true,inputs:{}});
 piClose();piPersist();piRefresh()}
function piKey(e){if(e.key=='Tab'){e.preventDefault();const t=e.target,s=t.selectionStart;t.value=t.value.slice(0,s)+'    '+t.value.slice(t.selectionEnd);t.selectionStart=t.selectionEnd=s+4}else if(e.key=='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();piSubmit()}else if(e.key=='Escape')piClose()}
function piModalHtml(){return`<div id="pi_modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:60;align-items:center;justify-content:center"><div class="cd2" style="width:min(1000px,94vw);max-height:92vh;overflow:auto;display:flex;flex-direction:column;gap:10px"><div style="display:flex;align-items:center;gap:10px"><h3 id="pi_head" style="margin:0;font-size:16px;flex:1">Pine Script</h3><select onchange="if(this.value!==''){$('pi_code').value=PI_EX[+this.value][1];$('pi_err').textContent=''}this.selectedIndex=0"><option value="">Start from an example...</option>${PI_EX.map((e,k)=>`<option value="${k}">${esc(e[0])}</option>`).join('')}</select><button onclick="piClose()">Close</button></div>
 <textarea id="pi_code" spellcheck="false" onkeydown="piKey(event)" style="width:100%;height:380px;box-sizing:border-box;font:13px/1.5 Consolas,Menlo,monospace;background:#0b0e14;color:#dde1ea;border:1px solid #2a3142;border-radius:8px;padding:10px;tab-size:4;white-space:pre"></textarea>
 <div id="pi_err" class="l" style="min-height:20px;font-size:13px"></div><div style="display:flex;gap:10px;align-items:center"><button class="on" id="pi_ok" onclick="piSubmit()">Add to chart</button><span class="mu" style="font-size:12px">Ctrl+Enter also saves. Tab inserts 4 spaces.</span></div>
 <details><summary style="cursor:pointer;font-weight:600">What Pine Script features are supported</summary><div class="mu" style="line-height:1.8;margin-top:8px">${PI_HELP}</div></details></div></div>`}

try{if(localStorage.winlen)$('winlen').value=localStorage.winlen}catch(e){}
loadLogs().then(()=>setTimeout(()=>{try{tsaSync(true)}catch(e){}},1500));setView('dash');renderDash();
/* ===== Replay / backtest: candles come from the saved library (/api/lib_*) ===== */
var RP={inst:'MNQ',lay:1,tf:'5m',bars:[],i:0,f:0,play:0,speed:60,lib:null,c:[],ch:null,se:null,pl:[],pos:null,trades:[],raf:0,lt:0,stop:0,built:0,ext:0,noMore:0,d0:Infinity,oc:{},poll:null,busy:0,wasRun:0,dset:0,real:null,rl:[]};
const RP_TF={'1m':1,'5m':5,'15m':15,'30m':30,'1h':60,'4h':240},RP_N={'1m':150,'5m':150,'15m':120,'30m':100,'1h':90,'4h':60},
RP_SP=[['Real time (1x)',1],['5x',5],['15x',15],['30x',30],['1 minute per second',60],['2 minutes per second',120],['5 minutes per second',300],['15 minutes per second',900],['30 minutes per second',1800],['1 hour per second',3600]],
RP_DUR=[['No limit','0'],['15 minutes','15'],['30 minutes','30'],['1 hour','60'],['2 hours','120'],['2.5 hours','150'],['4 hours','240'],['Until 4:00 pm New York (cash close)','close'],['Until 5:00 pm New York (day end)','eod']],
rpU=(t,m)=>{const h=Math.floor(t/3600),k='n'+h;RP.oc[k]??=off(PM_NY,h*3600000);const s=m*60;return Math.floor((t+RP.oc[k]-64800)/s)*s+64800-RP.oc[k]},
rpZ=u=>{const z=$('disptz').value,h=Math.floor(u/3600),k='z'+z+h;RP.oc[k]??=off(z,h*3600000);return u+RP.oc[k]},
rpM=P=>RP_TF[(P||RP.P[0]).tf],rpAct=()=>RP.lay==4?RP.P:[RP.P[0]],rpHP=()=>RP.lay==4?Math.max(220,Math.min(520,Math.floor((innerHeight-420)/2))):rpH(),
rpLW=x=>({time:rpZ(x.u),open:x.open,high:x.high,low:x.low,close:x.close}),
rpNow=()=>{const B=RP.bars;if(!B.length)return 0;return RP.i<B.length?B[RP.i].time+60*RP.f:B[B.length-1].time+60},
rpT=(ts,tz,full)=>(RPF[tz+full]??=new Intl.DateTimeFormat('en-GB',full?{timeZone:tz,weekday:'short',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}:{timeZone:tz,day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'})).format(new Date(ts*1000)),
rpD=ts=>(RPF.d??=new Intl.DateTimeFormat('en-GB',{timeZone:PM_NY,day:'2-digit',month:'short',year:'numeric'})).format(new Date(ts*1000)),
rpUsd=v=>(v<0?'-':'')+'$'+Math.abs(v).toFixed(2),
rpH=()=>Math.max(380,Math.min(820,innerHeight-400));
const RPF={};RP.mo={tr:1,num:1,ln:1};RP.pk=null;RP.pbase=0;
RP.P=[0,1,2,3].map(i=>({i,tf:['5m','15m','1h','4h'][i],c:[],d0:Infinity,ch:null,se:null,pl:[],rl:[],el:null}));
function rpLeave(){if(RP&&RP.play)rpPause()}
function rpSay(m,e){const el=$('rp_msg');if(el){el.textContent=m||'';el.style.color=e?'#ef5350':'#9aa3b8'}}
function rpAdd(c,x,m){const u=rpU(x.time,m),L=c[c.length-1];if(L&&L.u==u){if(x.high>L.high)L.high=x.high;if(x.low<L.low)L.low=x.low;L.close=x.close;L.v+=x.volume||0;return c.length-1}c.push({u,open:x.open,high:x.high,low:x.low,close:x.close,v:x.volume||0});return c.length-1}
function rpPartial(){const x=RP.bars[RP.i];if(!x||RP.f<=0)return null;const T=INST[RP.inst].tick,tk=v=>+(Math.round(v/T)*T).toFixed(4),f=Math.min(RP.f,.999),P=x.close>=x.open?[x.open,x.low,x.high,x.close]:[x.open,x.high,x.low,x.close],s=f*3,k=Math.min(2,Math.floor(s)),cur=P[k]+(P[k+1]-P[k])*(s-k);let hi=x.open,lo=x.open;for(let j=0;j<=k;j++){hi=Math.max(hi,P[j]);lo=Math.min(lo,P[j])}return{time:x.time,open:x.open,high:Math.max(hi,tk(cur)),low:Math.min(lo,tk(cur)),close:tk(cur),volume:(x.volume||0)*f}}
function rpPart(P){const p=rpPartial();if(!p)return null;const u=rpU(p.time,rpM(P)),L=P.c[P.c.length-1];return L&&L.u==u?{u,open:L.open,high:Math.max(L.high,p.high),low:Math.min(L.low,p.low),close:p.close}:{u,open:p.open,high:p.high,low:p.low,close:p.close}}
function rpPx(){const p=rpPartial();if(p)return p.close;return RP.i>0&&RP.bars.length?RP.bars[Math.min(RP.i,RP.bars.length)-1].close:null}
function rpEnsureChart(P){if(P.ch)return;const el=P.el=$('rp_ch'+(P.i||'')),up=$('cup').value,dn=$('cdn').value;el.style.height=rpHP()+'px';P.ch=LightweightCharts.createChart(el,{width:Math.max(300,el.clientWidth||600),height:rpHP(),layout:{background:{color:'#0f1115'},textColor:'#cfd3dc',fontSize:13},grid:{vertLines:{color:'#1c2029'},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:84},timeScale:{timeVisible:true,secondsVisible:false,rightOffset:8}});P.se=P.ch.addCandlestickSeries({upColor:up,downColor:dn,wickUpColor:up,wickDownColor:dn,borderUpColor:up,borderDownColor:dn,borderVisible:false});csApply(P.ch,P.se)}
function rpRebuildPane(P,fit){rpEnsureChart(P);const m=rpM(P),c=[];for(let k=0;k<RP.i&&k<RP.bars.length;k++)rpAdd(c,RP.bars[k],m);P.c=c;P.d0=Infinity;const data=c.map(rpLW),q=rpPart(P);if(q){const d=rpLW(q);if(data.length&&data[data.length-1].time==d.time)data[data.length-1]=d;else data.push(d)}
 P.se.setData(data);if(fit){const n=Math.min(RP_N[P.tf],data.length);P.ch.timeScale().setVisibleLogicalRange({from:data.length-n,to:data.length+8})}}
function rpRebuild(fit){RP.pk=null;rpAct().forEach(P=>rpRebuildPane(P,fit));rpRealSync();rpLines();rpMarkers();rpInfo();rpTrUI()}
function rpPaint(){if(!RP.bars.length)return;for(const P of rpAct()){if(!P.se)continue;const c=P.c;try{if(P.d0<=c.length-1)for(let k=Math.max(0,P.d0);k<c.length;k++)P.se.update(rpLW(c[k]));P.d0=Infinity;const q=rpPart(P);if(q)P.se.update(rpLW(q))}catch(e){rpRebuildPane(P,false)}}rpRealChk()}
function rpCommitOne(){const x=RP.bars[RP.i];rpChk(x,RP.i,x.time+60);for(const P of rpAct()){const k=rpAdd(P.c,x,rpM(P));if(k<P.d0)P.d0=k}RP.i++}
/* ----- paper trading ----- */
function rpChk(x,idx,tm){const p=RP.pos;if(!p||idx==p.skip)return;const L=p.side=='L';let h=null;
 if(L){if(p.sl!=null&&x.low<=p.sl)h=[Math.min(p.sl,x.open),'Stop loss'];else if(p.tp!=null&&x.high>=p.tp)h=[p.tp,'Take profit']}
 else{if(p.sl!=null&&x.high>=p.sl)h=[Math.max(p.sl,x.open),'Stop loss'];else if(p.tp!=null&&x.low<=p.tp)h=[p.tp,'Take profit']}
 if(h)rpExit(h[0],h[1],tm)}
function rpExit(px,why,tm){const p=RP.pos;if(!p)return;const sg=p.side=='L'?1:-1,pts=sg*(px-p.entry),fee=(+$('rp_fee').value||0)*2*p.qty,usd=pts*INST[RP.inst].pv*p.qty-fee;RP.trades.push({inst:RP.inst,side:p.side,qty:p.qty,entry:p.entry,exit:px,pts,usd,why,t0:p.t0,t1:tm});RP.pos=null;rpSaveTr();rpLines();rpMarkers();rpTrUI();rpInfo();if(RP.play&&$('rp_stopT').checked&&(why=='Stop loss'||why=='Take profit'))rpPause(why+' hit at '+pmF(px)+'. Paused.')}
function rpOrder(side){if(!RP.bars.length||RP.i<1){toast('Press "Start here" first, then you can place paper trades.');return}const px=rpPx(),p=RP.pos;if(p&&p.side==side){toast('You are already '+(side=='L'?'long':'short')+'. Close it first, or press the opposite button to reverse.');return}
 if(p)rpExit(px,'Reversed',rpNow());const q=Math.max(1,Math.floor(+$('rp_q').value||1)),sl=+$('rp_sl').value||0,tp=+$('rp_tp').value||0,sg=side=='L'?1:-1;
 RP.pos={side,qty:q,entry:px,sl:sl>0?px-sg*sl:null,tp:tp>0?px+sg*tp:null,t0:rpNow(),skip:RP.f>0?RP.i:-1};rpLines();rpMarkers();rpTrUI();rpInfo()}
function rpFlat(){if(!RP.pos){toast('No open position.');return}rpExit(rpPx(),'Closed by you',rpNow())}
function rpSaveTr(){try{localStorage.rpTr=JSON.stringify(RP.trades.slice(-500))}catch(e){}}
function rpClear(){if(RP.pos)rpFlat();if(!RP.trades.length||!confirm('Delete all paper trade results?'))return;RP.trades=[];rpSaveTr();rpMarkers();rpTrUI()}
function rpLines(){const p=RP.pos;for(const P of rpAct()){if(!P.se)continue;P.pl.forEach(l=>{try{P.se.removePriceLine(l)}catch(e){}});P.pl=[];if(!p)continue;const add=(v,c,t)=>{if(v!=null)P.pl.push(P.se.createPriceLine({price:v,color:c,lineStyle:2,lineWidth:1,title:t}))};add(p.entry,'#4c8dff',(p.side=='L'?'Long ':'Short ')+p.qty);add(p.sl,'#ef5350','Stop');add(p.tp,'#26a69a','Target')}}
function rpMkFor(m){const B=RP.bars,ms=[],o=RP.mo;if(!B.length||!o.tr)return ms;const a=B[0].time,z=B[B.length-1].time+60,num=v=>o.num?(v>=0?'+':'')+Math.round(v):'';
 RP.trades.filter(t=>t.t0>=a&&t.t1<=z).forEach(t=>{const L=t.side=='L';ms.push({time:rpZ(rpU(t.t0,m)),position:L?'belowBar':'aboveBar',color:'#4c8dff',shape:L?'arrowUp':'arrowDown',text:''});ms.push({time:rpZ(rpU(t.t1,m)),position:L?'aboveBar':'belowBar',color:t.usd>=0?'#26a69a':'#ef5350',shape:'circle',text:num(t.usd)})});
 const p=RP.pos;if(p&&p.t0>=a){const L=p.side=='L';ms.push({time:rpZ(rpU(p.t0,m)),position:L?'belowBar':'aboveBar',color:'#4c8dff',shape:L?'arrowUp':'arrowDown',text:''})}
 const Rl=RP.real;if(Rl)Rl.ev.slice(0,Rl.k).forEach(e=>{const t=e.t,L=t.long;if(t.et<a)return;if(e.type=='in')ms.push({time:rpZ(rpU(t.et,m)),position:L?'belowBar':'aboveBar',color:'#ffb74d',shape:L?'arrowUp':'arrowDown',text:''});else ms.push({time:rpZ(rpU(t.xt,m)),position:L?'aboveBar':'belowBar',color:net(t)>=0?'#26a69a':'#ef5350',shape:'square',text:(num(net(t))+(rhCount(t)?' \u2713':'')).trim()})});
 ms.sort((x,y)=>x.time-y.time);return ms}
function rpTLines(P){(P.tl||[]).forEach(l=>{try{P.ch.removeSeries(l)}catch(e){}});P.tl=[];const B=RP.bars;if(!B.length||!P.ch||!RP.mo.ln)return;const m=rpM(P),a=B[0].time,z=B[B.length-1].time+60,out=[];
 RP.trades.filter(t=>t.t0>=a&&t.t1<=z).forEach(t=>out.push([t.t0,t.t1,t.entry,t.exit,t.usd>=0,0]));const R=RP.real;if(R)R.ev.slice(0,R.k).forEach(e=>{const t=e.t;if(e.type=='out'&&t.et>=a)out.push([t.et,t.xt,t.ep,t.xp,net(t)>=0,1])});
 out.forEach(o=>{const u0=rpZ(rpU(o[0],m)),u1=rpZ(rpU(o[1],m));if(u1<=u0)return;try{const ls=P.ch.addLineSeries({color:o[4]?'#26a69a':'#ef5350',lineWidth:o[5]?2:1,lineStyle:o[5]?0:2,lastValueVisible:false,priceLineVisible:false,crosshairMarkerVisible:false});ls.setData([{time:u0,value:o[2]},{time:u1,value:o[3]}]);P.tl.push(ls)}catch(e){}})}
function rpMarkers(){for(const P of rpAct()){if(!P.se)continue;try{P.se.setMarkers(rpMkFor(rpM(P)))}catch(e){}try{rpTLines(P)}catch(e){}}}
function rpTrUI(){const T=RP.trades,w=T.filter(t=>t.usd>0),l=T.filter(t=>t.usd<=0),net=T.reduce((a,t)=>a+t.usd,0),gw=w.reduce((a,t)=>a+t.usd,0),gl=-l.reduce((a,t)=>a+t.usd,0);
 $('rp_res').innerHTML=T.length?`Trades <b>${T.length}</b> | Win rate <b>${(w.length/T.length*100).toFixed(0)}%</b><br>Net <b class="${net>=0?'w':'l'}">${rpUsd(net)}</b> | Profit factor <b>${gl?(gw/gl).toFixed(2):'-'}</b><br>Avg win ${w.length?rpUsd(gw/w.length):'-'} | Avg loss ${l.length?rpUsd(-gl/l.length):'-'}`:'<span class="mu">No paper trades yet.</span>';
 $('rp_tr').innerHTML=T.length?`<table class="rt"><tr><th>#</th><th>Time (NY)</th><th>Side</th><th>Entry</th><th>Exit</th><th>Net $</th></tr>${T.slice().reverse().slice(0,200).map((t,k)=>`<tr title="${t.why}"><td>${T.length-k}</td><td>${rpT(t.t0,PM_NY)}</td><td>${t.side=='L'?'L':'S'} ${t.qty}</td><td>${pmF(t.entry)}</td><td>${pmF(t.exit)}</td><td class="${t.usd>=0?'w':'l'}">${rpUsd(t.usd)}</td></tr>`).join('')}</table>`:'<div class="mu">Your paper trades will be listed here. They are saved in this browser.</div>'}
function rpInfo(){const el=$('rp_info');if(!el)return;const B=RP.bars;if(!B.length){el.innerHTML='<span class="mu">Pick a day and time, then press "Start here".</span>';$('rp_pos').innerHTML='<span class="mu">No open position.</span>';rpPnl();return}
 const t=rpNow(),px=rpPx(),p=RP.pos;el.innerHTML=`<span class="chip2">New York <b>${rpT(t,PM_NY,1)}</b></span><span class="chip2">India <b>${rpT(t,'Asia/Kolkata',1)}</b></span><span class="chip2">Price <b>${pmF(px)}</b></span><span class="chip2">Candles revealed <b>${RP.i}</b> of ${B.length} loaded</span>`;
 if(p){const u=(p.side=='L'?1:-1)*(px-p.entry),usd=u*INST[RP.inst].pv*p.qty;$('rp_pos').innerHTML=`<b>${p.side=='L'?'LONG':'SHORT'} ${p.qty}</b> @ ${pmF(p.entry)}<br>Open P&amp;L: <b class="${usd>=0?'w':'l'}">${u.toFixed(2)} pts / ${rpUsd(usd)}</b>${p.sl!=null?'<br>Stop '+pmF(p.sl):''}${p.tp!=null?'<br>Target '+pmF(p.tp):''}`}else $('rp_pos').innerHTML='<span class="mu">No open position.</span>';rpPnl()}
/* ----- loading candles from the library ----- */
async function rpFetch(a,b){const r=await(await fetch('/api/lib_get',{method:'POST',body:JSON.stringify({start:Math.floor(a),end:Math.floor(b),inst:RP.inst})})).json();if(r.error)throw new Error(r.error);return r.b.map(x=>({time:x[0],open:x[1],high:x[2],low:x[3],close:x[4],volume:x[5]}))}
async function rpExtend(){if(RP.ext||RP.noMore||!RP.bars.length)return;RP.ext=1;try{let a=RP.bars[RP.bars.length-1].time+1,got=0;const last=(RP.lib&&RP.lib.last)||0;for(let k=0;k<8&&!got;k++){if(a>last){RP.noMore=1;break}const nb=await rpFetch(a,a+5*86400);if(nb.length){RP.bars=RP.bars.concat(nb);got=1}a+=5*86400}}catch(e){}RP.ext=0}
async function rpNeed(){if(RP.i>RP.bars.length-600)await rpExtend()}
async function rpStart(ts0){rpPause();if(RP.busy)return;let ts=ts0;if(typeof ts!='number'){const D=$('rp_d').value,tt=($('rp_t').value||'09:30').split(':').map(Number);if(!D){toast('Pick a day first.');return}ts=pmNyAt(D,tt[0],tt[1]||0)}else{ts=Math.floor(ts/60)*60;$('rp_d').value=new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date(ts*1000));$('rp_t').value=new Intl.DateTimeFormat('en-GB',{timeZone:PM_NY,hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(ts*1000))}RP.busy=1;RP.pbase=RP.trades.length;RP.pk=null;RP.t0=ts;rpSay('Loading candles from your library...');
 try{const b=await rpFetch(ts-3*86400,ts+5*86400),i=b.findIndex(x=>x.time>=ts);if(i<0){rpSay('Your library has no candles from that time. Pick another day, or press "Download / update" above (choose a longer "go back" if the day is old).',1);RP.busy=0;return}
  RP.bars=b;RP.i=Math.max(1,i);RP.f=0;RP.noMore=0;RP.ext=0;if(RP.pos){RP.pos=null;toast('Your open position was discarded because you started a new replay.')}RP.oc={};rpRebuild(true);rpSay(b[i].time-ts>3600?'Nearest candles in the library start at '+rpT(b[i].time,PM_NY)+' New York.':'')}catch(e){rpSay('Could not load candles: '+e.message,1)}RP.busy=0}
function rpRandom(){const L=RP.lib;if(!L||!L.list||L.list.length<4){toast('Download some candle history first.');return}const ds=L.list.filter(d=>{const w=pmDow(d);return w>0&&w<6}).slice(1,-1);if(!ds.length){toast('Not enough weekdays in the library yet.');return}$('rp_d').value=ds[Math.floor(Math.random()*ds.length)];$('rp_t').value='09:30';rpStart()}
/* ----- play, pause, stepping ----- */
function rpPlayUI(){const b=$('rp_pl');if(b){b.textContent=RP.play?'Pause':'Play';b.classList.toggle('on',!!RP.play)}}
function rpPause(msg){RP.play=0;cancelAnimationFrame(RP.raf);rpPlayUI();if(msg)rpSay(msg);rpInfo()}
function rpToggle(){RP.play?rpPause():rpPlay()}
function rpPlay(){if(!RP.bars.length){toast('Press "Start here" first.');return}if(RP.play)return;const d=$('rp_du').value,now=rpNow();let stop=0;
 if(d=='close'||d=='eod'){const h=d=='close'?16:17;let D=new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date(now*1000)),u=pmNyAt(D,h,0);if(u<=now+30){D=pmAdd(D,1);u=pmNyAt(D,h,0)}stop=u}else if(+d)stop=now+60*(+d);
 RP.stop=stop;RP.play=1;RP.lt=performance.now();rpSay('');rpPlayUI();RP.raf=requestAnimationFrame(rpLoop)}
function rpLoop(ts){if(!RP.play)return;const dt=Math.min(.25,Math.max(0,(ts-RP.lt)/1000));RP.lt=ts;const B=RP.bars;if(RP.i>B.length-600)rpExtend();
 if(RP.i<B.length){RP.f+=dt*RP.speed/60;while(RP.f>=1&&RP.i<B.length&&RP.play){if(RP.stop&&B[RP.i].time>=RP.stop){RP.f=0;rpPause('Auto-paused: the time you chose is over.');break}rpCommitOne();RP.f-=1}}
 if(RP.i>=B.length){RP.f=0;if(RP.noMore&&!RP.ext)rpPause('You reached the newest candle in your library. Press "Download / update" to add newer ones.');}
 if(RP.play&&RP.stop&&rpNow()>=RP.stop)rpPause('Auto-paused: the time you chose is over.');
 if(RP.play&&RP.pos&&RP.f>0){const p=rpPartial();if(p)rpChk(p,RP.i,rpNow())}
 rpPaint();if(ts-(RP.li||0)>220){RP.li=ts;rpInfo()}if(RP.play)RP.raf=requestAnimationFrame(rpLoop)}
async function rpOne(){if(!RP.bars.length){toast('Press "Start here" first.');return}rpPause();await rpNeed();if(RP.i>=RP.bars.length)return;RP.f=0;rpCommitOne();rpPaint();rpInfo()}
async function rpNext(){if(!RP.bars.length){toast('Press "Start here" first.');return}rpPause();await rpNeed();const B=RP.bars,m=rpM();if(RP.i>=B.length)return;const b=rpU(B[RP.i].time,m);let j=RP.i+1;while(j<B.length&&rpU(B[j].time,m)==b)j++;RP.f=0;while(RP.i<j)rpCommitOne();rpPaint();rpInfo()}
function rpPrev(){if(!RP.bars.length)return;if(RP.pos){toast('Close your open position first, then you can go back.');return}rpPause();const B=RP.bars,m=rpM();if(RP.i<2)return;const b=rpU(B[RP.i-1].time,m);let j=RP.i-1;while(j>1&&rpU(B[j-1].time,m)==b)j--;RP.i=j;RP.f=0;rpRebuild(false)}
function rpInstUI(){try{if(INST[localStorage.rpInst]&&!RP.instSet){RP.inst=localStorage.rpInst}}catch(e){}RP.instSet=1;const e=$('rp_in');if(e)e.value=RP.inst;const n=$('rp_pvn');if(n)n.textContent=RP.inst+' = $'+INST[RP.inst].pv+' per point per contract, one tick is '+INST[RP.inst].tick+'.';['rp_sl','rp_tp'].forEach(i=>{const x=$(i);if(x)x.step=INST[RP.inst].tick})}
function rpInst(v){if(!INST[v]||v==RP.inst)return;rpPause();RP.inst=v;RP.instSet=1;try{localStorage.rpInst=v}catch(e){}RP.lib=null;RP.libSet=0;RP.dset=0;RP.noMore=0;RP.ext=0;RP.bars=[];RP.i=0;RP.f=0;RP.real=null;RP.pos=null;RP.oc={};RP.pk=null;RP.t0=0;
 if(RP.built){rpInstUI();if(curView=='rp'){rpRebuild(false);rrUI();rpLibStatus()}}}
function rpTf(k){RP.P[0].tf=k;try{localStorage.rpTf=k}catch(e){}rpTfUI();if(RP.bars.length)rpRebuild(true);rpSpeedUI()}
function rpTfUI(){document.querySelectorAll('#rp_tf button').forEach(b=>b.classList.toggle('on',b.dataset.k==RP.P[0].tf))}
function rpSpeedSel(v){if(v=='c')return;RP.speed=+v;try{localStorage.rpSp=RP.speed}catch(e){}rpSpeedUI()}
function rpCandSec(v){v=+v;if(!(v>0))return;RP.speed=Math.min(36000,rpM()*60/v);try{localStorage.rpSp=RP.speed}catch(e){}rpSpeedUI(1)}
function rpSpeedUI(keep){const s=$('rp_sp'),n=$('rp_cs');if(!s)return;const hit=RP_SP.find(x=>Math.abs(x[1]-RP.speed)<1e-9);s.value=hit?String(hit[1]):'c';if(!keep||document.activeElement!=n)n.value=+(rpM()*60/RP.speed).toFixed(2);$('rp_cl').textContent=RP.P[0].tf}
/* ----- library status and download ----- */
async function rpLibStatus(){try{const r=await(await fetch('/api/lib_status',{method:'POST',body:JSON.stringify({inst:RP.inst})})).json();if(r.error)throw new Error(r.error);const was=RP.lib&&RP.lib.running;RP.lib=r;RP.noMore=0;rpLibUI();if(!RP.dset&&r.last){RP.dset=1;$('rp_d').value=new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date(r.last*1000))}clearTimeout(RP.poll);if(r.running)RP.poll=setTimeout(rpLibStatus,2000)}catch(e){const el=$('rp_lib');if(el)el.innerHTML='<span style="color:#ef5350">Could not read the library: '+esc(e.message)+'</span>'}return RP.lib}
function rpLibUI(){const L=RP.lib,el=$('rp_lib');if(!el||!L)return;const n=(L.list||[]).length;let h=L.first?`<b>${n}</b> days saved, from <b>${rpD(L.first)}</b> to <b>${rpD(L.last)}</b>. Newest candle: ${rpT(L.last,'Asia/Kolkata')} India time / ${rpT(L.last,PM_NY)} New York.`:'<b>Your ${RP.inst} library is empty.</b> Choose how far back to start and press Download.';
 if(L.running)h+=` <span style="color:#ffb74d">Working: ${esc(L.msg)} (${L.saved} new candles so far)</span>`;else if(L.err)h+=` <span style="color:#ef5350">${esc(L.err)}</span>`;else if(L.msg)h+=` <span class="mu">${esc(L.msg)}</span>`;el.innerHTML=h;$('rp_sy').disabled=!!L.running;const ls=$('rp_ls');if(ls)ls.textContent=L.running?'- downloading...':L.first?'- '+n+' days, newest '+rpT(L.last,PM_NY):'- empty';if(!RP.libSet){RP.libSet=1;let pref=null;try{pref=localStorage.rpLib}catch(e){}rpLibTog(pref!=null?pref=='1':!L.first)}}
async function rpSync(days){if(needLogin()){needKey();return}try{const r=await(await fetch('/api/lib_sync',{method:'POST',body:JSON.stringify({days,inst:RP.inst,username:$('u').value.trim(),apiKey:$('k').value.trim()})})).json();if(r.error){const el=$('rp_lib');if(el)el.innerHTML='<span style="color:#ef5350">'+esc(r.error)+'</span>';return}RP.wasRun=1;await rpLibStatus()}catch(e){toast('Could not start the download: '+e.message)}}

/* ----- replay my real trades ----- */
function rrSrcs(){const o=[];if(typeof trades!='undefined'&&trades.length)o.push(['__cur','Currently open log ('+trades.length+' trades)',trades]);Object.keys(cmp.data||{}).sort().forEach(n=>o.push(['a:'+n,n+' ('+cmp.data[n].length+' trades)',cmp.data[n]]));return o}
function rrUI(){const el=$('rr_src');if(!el)return;const o=rrSrcs(),v=el.value;el.innerHTML=o.length?o.map(x=>`<option value="${esc(x[0])}">${esc(x[1])}</option>`).join(''):'<option value="">No trades loaded yet</option>';if(o.some(x=>x[0]==v))el.value=v;rrDays();rhLoad().then(()=>{rrList();rhUI()})}
function rrTr(){const o=rrSrcs().find(x=>x[0]==$('rr_src').value);return o?o[2].filter(t=>iRoot(t.sym)==RP.inst):[]}
function rrEmpty(){const o=rrSrcs().find(x=>x[0]==$('rr_src').value),a=o?o[2]:[];if(!a.length)return 'Load a trade CSV or open a saved log (Saved logs, top right) and your days will appear here.';const c={};a.forEach(t=>{const q=iRoot(t.sym);c[q]=(c[q]||0)+1});return 'This log has no '+RP.inst+' trades. It has '+Object.keys(c).map(q=>q+': '+c[q]).join(', ')+'. Change the Instrument at the top of this page to replay those.'}
function rrDays(){const T=rrTr(),m={};T.forEach(t=>{(m[t.day]??=[]).push(t)});const ds=Object.keys(m).sort().reverse(),el=$('rr_day'),v=el.value;el.innerHTML=ds.length?ds.map(d=>{const n=m[d].reduce((a,t)=>a+net(t),0);return `<option value="${d}">${dlab(d)}: ${m[d].length} trades, ${rpUsd(n)}</option>`}).join(''):'<option value="">-</option>';if(ds.includes(v))el.value=v;rrList()}
function rrDayTr(){const d=$('rr_day').value;return rrTr().filter(t=>t.day==d).sort((a,b)=>a.et-b.et)}
const RRC={};
function rrAll(){const T=rrTr(),ds=[...new Set(T.map(t=>t.day))].sort().reverse();return ds.flatMap(d=>T.filter(t=>t.day==d).sort((a,b)=>a.et-b.et))}
function rrTogDay(d){const sel=$('rr_day').value,cur=RRC[d]===undefined?d==sel:RRC[d];RRC[d]=!cur;rrList()}
function rrPickDay(d){$('rr_day').value=d;RRC[d]=true;rrList()}
function rrList(){const el=$('rr_list');if(!el)return;const A=rrAll();if(!A.length){el.innerHTML='<div class="mu">'+rrEmpty()+'</div>';return}
 const now=RP.real&&RP.bars.length?rpNow():0,sel=$('rr_day').value,days=[...new Set(A.map(t=>t.day))];let h='';
 days.forEach(d=>{const L=A.filter(t=>t.day==d),live=!!(RP.real&&RP.real.list[0]===L[0]),open=RRC[d]===undefined?d==sel:RRC[d],dn=L.reduce((a,t)=>a+net(t),0),wn=L.filter(t=>net(t)>0).length;let tot=0;
  h+=`<div style="margin-top:8px;border:1px solid #232938;border-radius:8px;overflow:hidden"><div onclick="rrTogDay('${d}')" style="display:flex;align-items:center;gap:8px;padding:7px 10px;background:${d==sel?'#1a2235':'#141823'};cursor:pointer"><span>${open?'&#9662;':'&#9656;'}</span><b>${dlab(d)}</b><span class="mu">${L.length} trade${L.length>1?'s':''}, ${wn} won</span><span class="${dn>=0?'w':'l'}" style="margin-left:auto"><b>${rpUsd(dn)}</b></span><button onclick="event.stopPropagation();rrPickDay('${d}');rrStartDay()" title="Replay this whole day" style="padding:2px 8px">&#9654; Day</button></div>`;
  if(open){h+=`<table class="rt"><tr><th>#</th><th>Time (NY)</th><th>Side</th><th>Entry</th><th>Exit</th><th>Result</th><th title="Tag habits">Tag</th><th></th></tr>${L.map((t,k)=>{const g=A.indexOf(t),st=!live?'':now<t.et?'Upcoming':now<t.xt?'Open':'Closed',done=st=='Closed';if(done)tot+=net(t);const hc=rhCount(t);return `<tr${RH.sel===t?' style="background:#1a2235"':''}><td>${k+1}</td><td>${rpT(t.et,PM_NY)}</td><td>${t.long?'L':'S'} ${t.size}</td><td>${pmF(t.ep)}</td><td>${pmF(t.xp)}</td><td class="${done?(net(t)>=0?'w':'l'):'mu'}" title="${st}">${!live?rpUsd(net(t)):done?rpUsd(net(t)):st=='Open'?'Open':'...'}</td><td><button onclick="rhOpen(${g})" title="Tag habits for this trade" style="padding:2px 7px;${hc?'color:#26a69a;border-color:#26a69a':''}">${hc?'&#10003; '+hc:'&#9873;'}</button></td><td><button onclick="rrStartTrade(${g})" title="Replay this trade">&#9654;</button></td></tr>`}).join('')}</table>${live?`<div class="mu" style="margin:6px 10px">Result so far (closed trades only): <b class="${tot>=0?'w':'l'}">${rpUsd(tot)}</b></div>`:''}`}
  h+='</div>'});
 el.innerHTML=h}
var RH={nc:{},sel:null,own:[]};try{RH.own=JSON.parse(localStorage.rhOwn||'[]')}catch(e){}
const HAB_G=[['Location',['Sold near support','Bought near resistance']],['Entry basis',['Entry on 1m candle','Entry on 5m candle','Traded on 5m candle close','Traded on 15m candle close','Traded on 30m candle close']],['Take profit',['TP near 5m candle open/close','TP near 15m candle open/close','TP near 30m candle open/close']],['Stop loss',['Wrong SL','Tight SL','Bigger SL']]];
const habAll=()=>HAB_G.flatMap(g=>g[1]).concat(RH.own);
function rhFolder(){const e=$('rr_src');if(!e)return '';const v=e.value;return v=='__cur'?(csvName||''):v.slice(2)}
function rhNotes(f){return f==csvName?(notes||{}):(RH.nc[f]||{})}
async function rhLoad(){const f=rhFolder();if(!f||f==csvName||RH.nc[f])return;try{const r=await(await fetch('/api/notes_get',{method:'POST',body:JSON.stringify({folder:f})})).json();RH.nc[f]=r&&!r.error?r:{}}catch(e){}}
function rhTags(t,f){const n=rhNotes(f===undefined?rhFolder():f)[nk(t)],A=habAll();return n&&n.tags?n.tags.filter(g=>A.includes(g)):[]}
function rhCount(t){return rhTags(t).length}
function rhOpenT(t){RH.sel=t;rhLoad().then(()=>{rhUI();rrList()})}
function rhOpen(k){const t=rrAll()[k];if(!t)return;if(RH.sel===t){RH.sel=null;rhUI();rrList();return}rhOpenT(t)}
async function rhTog(g){const t=RH.sel,f=rhFolder();if(!t||!f){toast('Open a log first.');return}await rhLoad();const N=f==csvName?notes:(RH.nc[f]??={}),k=nk(t),n=N[k]??={text:'',tags:[]};n.tags=n.tags.includes(g)?n.tags.filter(x=>x!=g):[...n.tags,g];const out={text:n.text||'',tags:n.tags};if(!out.text&&!out.tags.length)delete N[k];
 rhUI();rrList();rpMarkers();try{await fetch('/api/notes_set',{method:'POST',body:JSON.stringify({folder:f,key:k,note:out})})}catch(e){toast('Could not save the tag. Check your connection.')}}
function rhAdd(){const i=$('rh_in');if(!i)return;const g=i.value.replace(/[<>&"'\\`$]/g,'').trim().slice(0,40);if(!g)return;if(!habAll().includes(g)&&!TAGS.includes(g)){RH.own.push(g);try{localStorage.rhOwn=JSON.stringify(RH.own)}catch(e){}}i.value='';rhTog2(g)}
function rhTog2(g){const t=RH.sel;if(t&&!rhTags(t).includes(g))rhTog(g);else rhUI()}
function rhDel(i){RH.own.splice(i,1);try{localStorage.rhOwn=JSON.stringify(RH.own)}catch(e){}rhUI()}
function rhUI(){const el=$('rr_tag');if(!el)return;const T=rrTr(),f=rhFolder();if(RH.sel&&!T.includes(RH.sel))RH.sel=null;const N=rhNotes(f),A=habAll();
 const st={};T.forEach(t=>{rhTags(t,f).forEach(g=>{const o=st[g]??={n:0,w:0,s:0},v=net(t);o.n++;o.s+=v;if(v>0)o.w++})});const ks=Object.keys(st).sort((a,b)=>st[b].n-st[a].n);
 let h='';const t=RH.sel;
 if(!t)h+='<div class="mu" style="margin-top:10px">Press the flag in the Tag column to tag a trade with your habits. When a replay pauses at one of your exits, that trade opens here by itself.</div>';
 else{const cur=rhTags(t,f),ch=g=>`<span class="chip ${cur.includes(g)?'on':''}" onclick="rhTog(this.dataset.g)" data-g="${g}">${g}</span>`;
  h+=`<div style="margin-top:12px;border-top:1px solid #232938;padding-top:10px"><b>Tag this trade</b> <span class="mu">${t.long?'Long':'Short'} ${t.size} at ${pmF(t.ep)}, ${rpT(t.et,PM_NY)} NY, <span class="${net(t)>=0?'w':'l'}">${rpUsd(net(t))}</span> net</span><button onclick="RH.sel=null;rhUI();rrList()" style="float:right">Close</button>`;
  HAB_G.forEach(g=>{h+=`<div class="mu" style="margin:8px 0 3px">${g[0]}</div><div style="display:flex;flex-wrap:wrap;gap:5px">${g[1].map(ch).join('')}</div>`});
  h+=`<div class="mu" style="margin:8px 0 3px">Your own</div><div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center">${RH.own.map((g,i)=>`<span style="display:inline-flex;align-items:center;gap:3px">${ch(g)}<span class="mu" style="cursor:pointer" title="Remove from my list" onclick="rhDel(${i})">&times;</span></span>`).join('')}<input id="rh_in" placeholder="New habit" maxlength="40" style="width:120px" onkeydown="if(event.key=='Enter')rhAdd()"><button onclick="rhAdd()">Add</button></div></div>`}
 if(ks.length)h+=`<div style="margin-top:12px;border-top:1px solid #232938;padding-top:10px"><b>Habit results</b> <span class="mu">for all trades in this log</span><table class="rt" style="margin-top:6px"><tr><th>Habit</th><th>Trades</th><th>Win</th><th>Net</th></tr>${ks.map(g=>{const o=st[g];return `<tr><td>${g}</td><td>${o.n}</td><td>${Math.round(o.w/o.n*100)}%</td><td class="${o.s>=0?'w':'l'}">${rpUsd(o.s)}</td></tr>`}).join('')}</table></div>`;
 el.innerHTML=h}
function rrLead(first){const v=$('rr_lead').value;if(v=='open'){const o=pmNyAt(new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date(first.et*1000)),9,30);return Math.min(o,first.et-30*60)}return first.et-(+v)*60}
function rrBegin(L,first){RP.real={list:L,k:0,ev:L.flatMap(t=>[{ts:t.et,type:'in',t},{ts:t.xt,type:'out',t}]).sort((a,b)=>a.ts-b.ts||(a.type=='in'?-1:1))};return rpStart(rrLead(first))}
async function rrStartDay(){const L=rrDayTr();if(!L.length){toast('Choose a day that has trades.');return}await rrBegin(L,L[0]);rrList()}
async function rrStartTrade(k){const t=rrAll()[k];if(!t)return;$('rr_day').value=t.day;RRC[t.day]=true;await rrBegin(rrDayTr(),t);rrList()}
function rrOff(){RP.real=null;rpRealDraw();rrList()}
function rpRealSync(){const R=RP.real;if(!R)return rpRealDraw();const t=rpNow();R.k=0;while(R.k<R.ev.length&&R.ev[R.k].ts<=t)R.k++;rpRealDraw()}
function rpRealDraw(){const R=RP.real;for(const P of rpAct()){if(!P.se)continue;P.rl.forEach(l=>{try{P.se.removePriceLine(l)}catch(e){}});P.rl=[];if(R&&RP.bars.length){const t=rpNow();R.list.filter(x=>x.et<=t&&x.xt>t).forEach(x=>P.rl.push(P.se.createPriceLine({price:x.ep,color:'#ffb74d',lineStyle:2,lineWidth:1,title:'Me '+(x.long?'Long ':'Short ')+x.size})))}}rpMarkers();rrList()}
function rpRealChk(){const R=RP.real;if(!R||!RP.bars.length)return;const t=rpNow();let last=null;while(R.k<R.ev.length&&R.ev[R.k].ts<=t){last=R.ev[R.k];R.k++}if(!last)return;rpRealDraw();if(RP.play&&$('rp_rpz')&&$('rp_rpz').checked){const x=last.t;rpPause(last.type=='in'?'You entered '+(x.long?'LONG':'SHORT')+' '+x.size+' at '+pmF(x.ep)+'. Paused.':'You exited at '+pmF(x.xp)+': '+rpUsd(net(x))+'. Paused.');if(last.type=='out')rhOpenT(x)}}

function rpDockUI(){const d=$('rp_dock'),k=$('rp_dk');if(!d)return;d.style.display=RP.dock?'flex':'none';k.style.display=RP.dock?'none':'block';d.style.maxHeight=Math.max(rpH(),460)+'px';const c=d.previousElementSibling;if(c)c.style.flex=RP.dock?'1 1 640px':'1 1 100%'}
function rpDock(on){RP.dock=on===undefined?!RP.dock:!!on;try{localStorage.rpDock=RP.dock?'1':'0'}catch(e){}rpDockUI();setTimeout(rpFit,40)}
function rpLibTog(open){const b=$('rp_lb');if(!b)return;const o=open===undefined?b.style.display=='none':!!open;b.style.display=o?'block':'none';$('rp_lt').innerHTML=o?'&#9662;':'&#9656;';try{localStorage.rpLib=o?'1':'0'}catch(e){}}

function rpLayUI(){const g=$('rp_grid');if(!g)return;g.style.gridTemplateColumns=RP.lay==4?'1fr 1fr':'1fr';RP.P.forEach(P=>{$('rp_pn'+P.i).style.display=(RP.lay==4||P.i==0)?'block':'none';const s=$('rp_ps'+P.i);s.style.display=RP.lay==4?'block':'none';s.value=P.tf;$('rp_ch'+(P.i||'')).style.height=rpHP()+'px'});document.querySelectorAll('#rp_ly button').forEach(b=>b.classList.toggle('on',+b.dataset.n==RP.lay));$('rp_tf').style.display=RP.lay==4?'none':'flex';$('rp_tfn').style.display=RP.lay==4?'inline':'none'}
function rpLay(n){RP.lay=n==4?4:1;try{localStorage.rpLy=RP.lay}catch(e){}rpLayUI();if(RP.bars.length)rpRebuild(true);rpFit()}
function rpPaneTf(i,k){const P=RP.P[i];P.tf=k;try{localStorage.rpTf4=JSON.stringify(RP.P.map(x=>x.tf));if(i==0)localStorage.rpTf=k}catch(e){}if(i==0){rpTfUI();rpSpeedUI()}if(RP.bars.length){rpRebuildPane(P,true);rpLines();rpMarkers()}}

function rpMk(k){RP.mo[k]=RP.mo[k]?0:1;try{localStorage.rpMk=JSON.stringify(RP.mo)}catch(e){}rpMkUI();rpMarkers()}
function rpMkUI(){['tr','num','ln'].forEach(k=>{const b=$('rp_mk_'+k);if(b)b.classList.toggle('on',!!RP.mo[k])})}
function rpPnlChart(){if(RP.pch)return RP.pch;const el=$('rp_pc');if(!el||el.clientWidth<100)return null;const ch=LightweightCharts.createChart(el,{width:el.clientWidth,height:110,layout:{background:{color:'rgba(0,0,0,0)'},textColor:'#9aa3b8',fontSize:11},grid:{vertLines:{visible:false},horzLines:{color:'#1c2029'}},rightPriceScale:{minimumWidth:64,borderVisible:false},timeScale:{timeVisible:true,secondsVisible:false,borderVisible:false},handleScroll:false,handleScale:false});
 RP.pch={ch,real:ch.addBaselineSeries({baseValue:{type:'price',price:0},topLineColor:'#26a69a',topFillColor1:'rgba(38,166,154,.30)',topFillColor2:'rgba(38,166,154,.02)',bottomLineColor:'#ef5350',bottomFillColor1:'rgba(239,83,80,.02)',bottomFillColor2:'rgba(239,83,80,.30)',lineWidth:2,priceLineVisible:false}),paper:ch.addLineSeries({color:'#4c8dff',lineWidth:2,priceLineVisible:false})};return RP.pch}
function rpPnl(){const el=$('rp_pt');if(!el)return;const R=RP.real,B=RP.bars;let rc=[],ru=0;if(R&&B.length){rc=R.ev.slice(0,R.k).filter(e=>e.type=='out').map(e=>e.t);const px=rpPx(),t=rpNow();R.list.filter(x=>x.et<=t&&x.xt>t).forEach(x=>{ru+=(px-x.ep)*(x.long?1:-1)*iPv(x)*(+x.size||1)})}
 const dk=t=>new Intl.DateTimeFormat('en-CA',{timeZone:PM_NY}).format(new Date((t+21600)*1000)),cd=R&&R.list.length?dk(R.list[0].et):(B.length?dk(rpNow()):''),dEnd=cd?pmNyAt(cd,18,0):0,pl=RP.trades.slice(RP.pbase||0).filter(t=>!cd||dk(t.t1)==cd);let pu=0;if(RP.pos&&B.length)pu=(RP.pos.side=='L'?1:-1)*(rpPx()-RP.pos.entry)*INST[RP.inst].pv*RP.pos.qty;
 const key=rc.length+'|'+pl.length+'|'+Math.round(ru)+'|'+Math.round(pu)+'|'+!!R+!!RP.pos;if(key==RP.pk)return;
 const C=rpPnlChart();if(!C){return}RP.pk=key;
 const sum=a=>a.reduce((x,y)=>x+y,0),f=v=>`<b class="${v>=0?'w':'l'}">${v>0?'+':''}${rpUsd(v)}</b>`,blk=(t,tot,n,of,open)=>`<div><div class="mu">${t}</div><div style="font-size:20px;line-height:1.3">${f(tot)}</div><div class="mu">${n}${of?' of '+of:''} closed | open ${f(open)}</div></div>`;
 if(!R&&!pl.length&&!RP.pos){el.innerHTML='<span class="mu">Cumulative profit and loss appears here when you replay your real trades or take paper trades.</span>';C.real.setData([]);C.paper.setData([]);return}
 const now=dEnd?Math.min(rpNow(),dEnd):rpNow(),t0=(RP.t0&&(!cd||dk(RP.t0)==cd))?RP.t0:(R&&R.list.length?R.list[0].et-60:now),series=(items,open)=>{const mp=new Map();let c=0;mp.set(rpZ(Math.floor(t0/60)*60),0);items.forEach(([t,v])=>{c+=v;mp.set(rpZ(Math.floor(t/60)*60),c)});mp.set(rpZ(Math.floor(now/60)*60),c+open);return [...mp.entries()].sort((a,b)=>a[0]-b[0]).map(([time,value])=>({time,value:Math.round(value*100)/100}))};
 el.innerHTML=(R?blk('My real trades (so far)',sum(rc.map(t=>net(t))),rc.length,R.list.length,ru):'')+(pl.length||RP.pos?blk('Paper trades (this day)',sum(pl.map(t=>t.usd)),pl.length,0,pu):'');
 C.real.setData(R?series(rc.map(t=>[t.xt,net(t)]),ru):[]);C.paper.setData(pl.length||RP.pos?series(pl.map(t=>[t.t1,t.usd]),pu):[]);C.ch.timeScale().fitContent()}
/* ----- page ----- */
function rpBuild(){RP.built=1;try{if(localStorage.rpTf&&RP_TF[localStorage.rpTf])RP.P[0].tf=localStorage.rpTf;const t4=JSON.parse(localStorage.rpTf4||'null');if(t4&&t4.length==4&&t4.every(k=>RP_TF[k]))t4.forEach((k,i)=>RP.P[i].tf=k);RP.lay=localStorage.rpLy=='4'?4:1;if(+localStorage.rpSp>0)RP.speed=+localStorage.rpSp;RP.trades=JSON.parse(localStorage.rpTr||'[]')}catch(e){}
 $('rp').innerHTML=`<div class="dh2"><div><h2 style="margin:0;font-size:20px">Replay: practise and backtest on your own candle library <select id="rp_in" onchange="rpInst(this.value)" title="Instrument to replay" style="margin-left:12px;font-size:14px"><option value="MNQ">MNQ</option><option value="MES">MES</option><option value="MGC">MGC</option></select></h2><div class="mu" style="margin-top:4px;max-width:900px;line-height:1.6">Every 1-minute candle from TopstepX (MNQ, MES or MGC, one library each) is saved in your own library and keeps growing. Pick a day and a time (New York time), press Play, and the market unfolds candle by candle. Change the timeframe at any moment, and take paper trades to test an idea.</div></div></div>
 <div id="rp_info" class="strip" style="margin-top:0;margin-bottom:8px"></div>
 <div id="rp_pnl" class="cd2" style="padding:8px 16px;margin-bottom:10px;display:flex;gap:26px;align-items:center;flex-wrap:wrap;min-height:120px"><div id="rp_pt" style="display:flex;gap:26px;align-items:center;flex-wrap:wrap;min-width:240px"></div><div id="rp_pc" style="flex:1 1 320px;min-width:260px;height:110px"></div></div>
 <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start"><div style="flex:1 1 640px;min-width:0;position:relative"><div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:8px" class="mu">Drawing colour <input type="color" id="dr_c_r" value="#4c8dff" onchange="drStyle()" style="width:34px;height:26px;padding:0;border:0;background:none"> <select id="dr_w_r" onchange="drStyle()"><option value="1">Thin</option><option value="2" selected>Normal</option><option value="3">Thick</option><option value="4">Extra thick</option></select> <select id="dr_l_r" onchange="drStyle()"><option value="0">Solid</option><option value="1">Dashed</option></select><button id="rp_ses" onclick="sxTog(this)" title="Highlight trading sessions (Asia, London, New York). You can edit them">Sessions &#9662;</button><button id="rp_cs_b" onclick="csTog(this)" title="Candle colours, borders, background, grid, crosshair and price scale">Chart settings &#9662;</button><span>Pick a tool on the left. Drawings stay on this instrument and show on every replay chart. The magnet (left) snaps to open, high, low or close.</span></div><div style="display:flex;gap:8px;align-items:flex-start">${drToolbar()}<div style="flex:1;min-width:0"><div id="rp_grid" style="display:grid;grid-template-columns:1fr;gap:8px">${[0,1,2,3].map(i=>`<div id="rp_pn${i}" data-dxh="rp${i}" style="position:relative;min-width:0;${i?'display:none':''}"><div id="rp_ch${i||''}" style="width:100%;height:560px"></div><canvas id="rp_cv${i}" style="position:absolute;left:0;top:0;pointer-events:none;z-index:5"></canvas><select id="rp_ps${i}" onchange="rpPaneTf(${i},this.value)" title="Timeframe of this chart" style="display:none;position:absolute;left:8px;top:6px;z-index:6;padding:3px 6px">${Object.keys(RP_TF).map(k=>`<option>${k}</option>`).join('')}</select></div>`).join('')}</div></div></div><button id="rp_dk" onclick="rpDock(1)" style="display:none;position:absolute;right:96px;top:8px;z-index:6" title="Show the trades panel (T)">&lsaquo; Trades panel</button></div>
 <div id="rp_dock" style="flex:0 0 400px;max-width:100%;display:flex;flex-direction:column;gap:12px;overflow:auto"><div class="cd2" style="padding:10px 14px;display:flex;align-items:center;justify-content:space-between"><b>Trades panel</b><button onclick="rpDock(0)" title="Hide the panel (T)">Hide &rsaquo;</button></div>
 <div class="cd2"><h3>Paper trading</h3><div style="display:grid;grid-template-columns:1fr 1fr;gap:8px"><label class="mu">Contracts<input id="rp_q" type="number" min="1" value="1" class="pin" style="width:100%;box-sizing:border-box"></label><label class="mu">Fee per side $<input id="rp_fee" type="number" min="0" step="0.01" value="0" class="pin" style="width:100%;box-sizing:border-box"></label><label class="mu">Stop (points)<input id="rp_sl" type="number" min="0" step="0.25" placeholder="none" class="pin" style="width:100%;box-sizing:border-box"></label><label class="mu">Target (points)<input id="rp_tp" type="number" min="0" step="0.25" placeholder="none" class="pin" style="width:100%;box-sizing:border-box"></label></div>
 <div style="display:flex;gap:8px;margin-top:12px"><button onclick="rpOrder('L')" style="flex:1;background:#1d6f63;border-color:#1d6f63">Buy</button><button onclick="rpOrder('S')" style="flex:1;background:#a83a39;border-color:#a83a39">Sell</button><button onclick="rpFlat()" style="flex:1">Close</button></div><div id="rp_pos" style="margin-top:12px;line-height:1.6;font-size:13px"></div><div class="mu" style="margin-top:6px;font-size:11px"><span id="rp_pvn"></span> If a stop and a target are both touched inside one minute, the stop is counted first.</div>
 <h3 style="margin-top:16px">Results</h3><div id="rp_res" style="line-height:1.7;font-size:13px"></div><button onclick="rpClear()" style="margin-top:10px">Clear results</button></div>
 <div class="cd2"><h3>My real trades <span class="mu" style="font-weight:400">(choose the day in the box further down)</span></h3><div id="rr_list"></div><div id="rr_tag"></div></div>
 <div class="cd2"><h3>Paper trades</h3><div id="rp_tr"></div></div></div></div>
 <div class="cd2" id="rp_tp" style="position:sticky;bottom:0;z-index:20;margin-top:12px"><div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:0"><div id="rp_tf" style="display:flex;gap:6px">${Object.keys(RP_TF).map(k=>`<button data-k="${k}" onclick="rpTf('${k}')">${k}</button>`).join('')}</div><div id="rp_ly" style="display:flex;gap:6px;margin-left:10px"><button data-n="1" onclick="rpLay(1)" title="One big chart (key 1)">1 chart</button><button data-n="4" onclick="rpLay(4)" title="Four charts, each with its own timeframe (key 4)">4 charts</button></div><span id="rp_tfn" class="mu" style="display:none;max-width:330px">Pick each chart's timeframe in the menu at its top left. "Next / Back candle" follow the top-left chart.</span><span style="width:10px"></span><button onclick="rpPrev()" title="Left arrow">&larr; Back 1 candle</button><button id="rp_pl" onclick="rpToggle()" style="min-width:76px" title="Space">Play</button><button onclick="rpNext()" title="Right arrow">Next candle &rarr;</button><button onclick="rpOne()" title="Shift + right arrow">+1 minute</button></div>
 <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;margin-top:12px" class="mu"><label style="flex-direction:row;display:flex;align-items:center;gap:6px">Speed <select id="rp_sp" onchange="rpSpeedSel(this.value)">${RP_SP.map(x=>`<option value="${x[1]}">${x[0]}</option>`).join('')}<option value="c">Custom</option></select></label><label style="flex-direction:row;display:flex;align-items:center;gap:6px">or one <b id="rp_cl">5m</b> candle every <input id="rp_cs" type="number" min="0.01" step="0.5" class="pin" style="width:70px" onchange="rpCandSec(this.value)"> seconds</label><label style="flex-direction:row;display:flex;align-items:center;gap:6px">Pause automatically after <select id="rp_du">${RP_DUR.map(x=>`<option value="${x[1]}">${x[0]}</option>`).join('')}</select></label><label style="flex-direction:row;display:flex;align-items:center;gap:6px"><input type="checkbox" id="rp_stopT" checked> Pause when my stop or target is hit</label></div>
 <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px" class="mu">Show on chart: <button id="rp_mk_tr" onclick="rpMk('tr')" title="Arrows and squares where trades opened and closed">Trade marks</button><button id="rp_mk_num" onclick="rpMk('num')" title="The profit or loss number next to each exit">P/L numbers</button><button id="rp_mk_ln" onclick="rpMk('ln')" title="A line from each entry to its exit">Trade lines</button><span style="width:14px"></span><span id="rp_msg" style="min-height:16px"></span></div>
 <div class="mu" style="margin-top:8px">Keys: Space play/pause | &rarr; next candle | &larr; back one candle | Shift+&rarr; one minute | B buy | S sell | X close position | T show or hide the trades panel | 1 or 4 charts</div></div>
 <div class="cd2" style="margin:12px 0"><div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center"><label class="mu">Day <input type="date" id="rp_d" class="pin" style="width:140px"></label><label class="mu">Time (New York) <input type="time" id="rp_t" class="pin" value="09:30" style="width:100px"></label><button onclick="rpStart()" style="background:#2456c8;border-color:#2456c8">Start here</button><button onclick="rpRandom()">Random day, NY open</button></div></div>
 <div class="cd2" style="margin-bottom:12px"><h3>Replay my real trades</h3><div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center" class="mu"><label style="flex-direction:row;display:flex;align-items:center;gap:6px">Account / log <select id="rr_src" onchange="rrDays()"></select></label><label style="flex-direction:row;display:flex;align-items:center;gap:6px">Day <select id="rr_day" onchange="rrList()"></select></label><label style="flex-direction:row;display:flex;align-items:center;gap:6px">Start <select id="rr_lead"><option value="15">15 min before my first trade</option><option value="30" selected>30 min before my first trade</option><option value="60">1 hour before my first trade</option><option value="120">2 hours before my first trade</option><option value="open">At the NY open (9:30)</option></select></label><button onclick="rrStartDay()" style="background:#2456c8;border-color:#2456c8">Replay this day</button><label style="flex-direction:row;display:flex;align-items:center;gap:6px"><input type="checkbox" id="rp_rpz" checked> Pause at each of my entries and exits</label><button onclick="rrOff()">Hide my trades</button></div><div class="mu" style="margin-top:6px">Your trades appear on the chart (orange) at the moment you took them, so nothing is shown before it happened. Green = a trade that closed in profit, red = closed in a loss. Everything works the same as the other replay: timeframes, speed, stepping, and paper trading on top.</div></div>
 <div class="cd2" style="margin-bottom:12px"><h3 style="cursor:pointer;margin:0;display:flex;gap:10px;align-items:center" onclick="rpLibTog()" title="Show or hide the library"><span id="rp_lt">&#9662;</span>Candle library <span id="rp_ls" class="mu" style="font-weight:400"></span></h3><div id="rp_lb" style="margin-top:10px"><div id="rp_lib" class="mu" style="line-height:1.7">Reading...</div><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px"><label class="mu" style="flex-direction:row;display:flex;align-items:center;gap:6px">Go back as far as <select id="rp_back"><option value="30">1 month</option><option value="90" selected>3 months</option><option value="180">6 months</option><option value="365">1 year</option><option value="730">2 years (as much as TopstepX has)</option></select></label><button id="rp_sy" onclick="rpSync(+$('rp_back').value)">Download / update library</button><span class="mu">Newer candles are added by themselves every 10 minutes while the app is running, and each time you open this tab.</span></div></div></div>`;
 [0,1,2,3].forEach(i=>{const w=$('rp_pn'+i);w.addEventListener('mousedown',e=>{dxUse('rp',i);drDown(e)},true);w.addEventListener('dblclick',e=>{dxUse('rp',i);drDbl(e)})});drWin();drUI();$('rp_du').value='0';try{RP.dock=localStorage.rpDock!='0'}catch(e){RP.dock=true}try{const m=JSON.parse(localStorage.rpMk||'null');if(m)RP.mo=Object.assign(RP.mo,m)}catch(e){}rpMkUI();rpDockUI();rpLibUI();rpTfUI();rpLayUI();rpSpeedUI();rpInfo();rpTrUI();new ResizeObserver(()=>rpFit()).observe($('right'))}
function rpFit(){if(curView!='rp')return;if(RP.pch){const e=$('rp_pc');if(e&&e.clientWidth>100)RP.pch.ch.resize(e.clientWidth,110)}for(const P of rpAct()){const el=$('rp_ch'+(P.i||''));if(!P.ch||!el)continue;const w=el.clientWidth;if(w<200)continue;el.style.height=rpHP()+'px';P.ch.resize(w,rpHP(),true)}}
async function showReplay(){setView('rp');if(!RP.built)rpBuild();rpInstUI();st('');setTimeout(rpFit,30);rrUI();if(!cmp.data)loadAccts().then(rrUI);const L=await rpLibStatus();if(L&&L.first&&!L.running&&Date.now()/1000-(L.scanned||L.last||0)>900&&!needLogin())rpSync(0)}
window.addEventListener('keydown',e=>{if(curView!='rp'||e.altKey||e.ctrlKey||e.metaKey)return;const tg=e.target.tagName||'';if(['INPUT','TEXTAREA','SELECT'].includes(tg))return;const k=e.key,go=f=>{e.preventDefault();if(tg=='BUTTON')e.target.blur();f()};
 if(k==' ')go(rpToggle);else if(k=='ArrowRight')go(e.shiftKey?rpOne:rpNext);else if(k=='ArrowLeft')go(rpPrev);else if(k=='b'||k=='B')go(()=>rpOrder('L'));else if(k=='s'||k=='S')go(()=>rpOrder('S'));else if(k=='x'||k=='X')go(rpFlat);else if(k=='t'||k=='T')go(()=>rpDock());else if(k=='4')go(()=>rpLay(4));else if(k=='1')go(()=>rpLay(1))});
</script></body></html>"""

if __name__ == "__main__":
    srv, port = None, 8765
    if os.environ.get("PORT") and not APP_PASSWORD:
        raise SystemExit("Set APP_PASSWORD before running online.")
    if CLOUD and not DB_URL:
        print("WARNING: no DATABASE_URL set - saved data will be lost when the server restarts.")
    for port in ([int(os.environ["PORT"])] if os.environ.get("PORT") else range(8765, 8776)):
        try:
            srv = ThreadingHTTPServer((HOST, port), H)
            break
        except OSError:
            print(f"Port {port} is busy (an older copy may still be running) - trying the next one...")
    if srv is None:
        raise SystemExit("No free port found. Close all black windows and try again.")
    url = f"http://{HOST}:{port}"
    print(f"MNQ Trade Charts v64 running at {url}  (close this window to stop)")
    print("Pictures are saved in:", ROOT)
    if not os.environ.get("PORT"):
        threading.Timer(1, lambda: webbrowser.open(url)).start()
    threading.Thread(target=lib_auto, daemon=True).start()
    threading.Thread(target=ts_auto, daemon=True).start()
    srv.serve_forever()
