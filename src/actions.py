"""Jarvis texting actions: calendar add/move/cancel through Home Assistant, plus Skylight grocery and
to-do lists, dinners and recipe box (optional). Stdlib only.

Calendars: Google calendars in HA support create + delete only (supported_features 3), so a move is
create-new-then-delete-old. Deletes go over HA's websocket API (calendar/event/delete).
Skylight: its unofficial app API with a bearer token (see settings.example.json). It can change or
break without notice."""
import base64, datetime as dt, html, json, os, re, socket, struct, sys, urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings as C
import ha as F

TZ = ZoneInfo(C.TIMEZONE)
SKY = "https://app.ourskylight.com"
FRAME = str(C.SKY.get("frame_id") or "")
DINNER_CAT = str(C.SKY.get("dinner_category_id") or "")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"

# calendars Jarvis may write to: each person's own ("mine") plus the shared ones in settings.json
WRITABLE = {pid: p["calendar"] for pid, p in C.PEOPLE.items() if p.get("calendar")}
WRITABLE.update(C.SHARED_CALENDARS)
CAL_NAME = {cal: C.CALENDARS.get(cal, {}).get("writable_name") or C.CALENDARS.get(cal, {}).get("label", cal)
            for cal in WRITABLE.values()}


def enabled():
    """Skylight features are on when settings.json has a skylight frame_id."""
    return bool(FRAME)


# ------------------------------------------------------------------ HA websocket (stdlib)
def ha_ws(msg):
    host, port = F.HA.split("//")[1].split(":")
    s = socket.create_connection((host, int(port)), timeout=30)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise RuntimeError("websocket handshake failed")
        buf += chunk
    head, buf = buf.split(b"\r\n\r\n", 1)
    if b" 101 " not in head.split(b"\r\n")[0]:
        raise RuntimeError("websocket handshake: " + head.split(b"\r\n")[0].decode())
    state = {"buf": buf}

    def need(n):
        while len(state["buf"]) < n:
            chunk = s.recv(65536)
            if not chunk:
                raise RuntimeError("websocket closed")
            state["buf"] += chunk
        out, state["buf"] = state["buf"][:n], state["buf"][n:]
        return out

    def recv():
        data = b""
        while True:
            b1, b2 = need(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", need(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", need(8))[0]
            mask = need(4) if b2 & 0x80 else None
            p = need(n)
            if mask:
                p = bytes(c ^ mask[i % 4] for i, c in enumerate(p))
            if b1 & 0x0F in (0x1, 0x0):
                data += p
                if b1 & 0x80:
                    return json.loads(data)
            elif b1 & 0x0F == 0x8:
                raise RuntimeError("websocket closed by HA")

    def send(obj):
        p = json.dumps(obj).encode()
        h = bytes([0x81])
        if len(p) < 126:
            h += bytes([0x80 | len(p)])
        elif len(p) < 65536:
            h += bytes([0x80 | 126]) + struct.pack(">H", len(p))
        else:
            h += bytes([0x80 | 127]) + struct.pack(">Q", len(p))
        m = os.urandom(4)
        s.sendall(h + m + bytes(c ^ m[i % 4] for i, c in enumerate(p)))

    try:
        if recv().get("type") != "auth_required":
            raise RuntimeError("unexpected websocket greeting")
        send({"type": "auth", "access_token": F.token()})
        if recv().get("type") != "auth_ok":
            raise RuntimeError("websocket auth failed")
        send(dict(msg, id=1))
        while True:
            r = recv()
            if r.get("id") == 1 and r.get("type") == "result":
                if not r.get("success"):
                    raise RuntimeError(f"HA: {r.get('error')}")
                return r.get("result")
    finally:
        s.close()


# ------------------------------------------------------------------ time helpers
def tfmt(t):
    return t.strftime("%-I:%M %p").replace(":00 ", " ")


def parse_day(v):
    return dt.date.fromisoformat(str(v).strip()[:10])


def parse_hm(v):
    v = str(v or "").strip()
    if not v:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})", v)
    if not m:
        raise ValueError(v)
    return dt.time(int(m.group(1)), int(m.group(2)))


def span(date, start, end, default_len=None):
    """-> (start_dt, end_dt, all_day). No start = all day."""
    d = parse_day(date)
    st = parse_hm(start)
    if st is None:
        return d, d + dt.timedelta(days=1), True
    a = dt.datetime.combine(d, st, TZ)
    en = parse_hm(end)
    b = dt.datetime.combine(d, en, TZ) if en else a + (default_len or dt.timedelta(hours=1))
    if b <= a:
        b = a + (default_len or dt.timedelta(hours=1))
    return a, b, False


def when_text(a, b, all_day):
    if all_day:
        return f"{a:%a %-m/%-d} (all day)"
    return f"{a:%a %-m/%-d} {tfmt(a)}-{tfmt(b)}"


# ------------------------------------------------------------------ calendar
def create_event(cal, summary, a, b, all_day, description=None, location=None):
    data = {"entity_id": cal, "summary": summary}
    if all_day:
        data.update(start_date=a.isoformat(), end_date=b.isoformat())
    else:
        data.update(start_date_time=a.strftime("%Y-%m-%d %H:%M:%S"), end_date_time=b.strftime("%Y-%m-%d %H:%M:%S"))
    if description:
        data["description"] = description
    if location:
        data["location"] = location
    F.service("calendar", "create_event", data)


def delete_event(ev):
    msg = {"type": "calendar/event/delete", "entity_id": ev["entity"], "uid": ev["uid"]}
    if ev.get("rrule") and ev.get("recurrence_id"):
        msg["recurrence_id"] = ev["recurrence_id"]   # this occurrence only
    ha_ws(msg)


def add_event(a_, who):
    title = str(a_.get("title") or "").strip()[:120]
    if not title or not a_.get("date"):
        return "I need a name and a day to add that event."
    cal = WRITABLE.get(str(a_.get("calendar") or "mine").lower(), None) or WRITABLE[who]
    try:
        a, b, allday = span(a_["date"], a_.get("start"), a_.get("end"))
    except ValueError:
        return f"I couldn't tell when {title} is. Try a day and time."
    if (b if allday else b.date()) < dt.datetime.now(TZ).date():
        return f"That day has already passed, so I didn't add {title}."
    create_event(cal, title, a, b, allday, location=(a_.get("location") or None))
    return f"Added {title}, {when_text(a, b, allday)}, to {CAL_NAME[cal]}."


def plan_change(a_, evmap):
    """Move/cancel -> pending action (needs OK) or an error string."""
    ev = evmap.get(str(a_.get("id") or "").strip().upper())
    if not ev:
        return None, "I couldn't find that event. Which one do you mean?"
    if ev["entity"] not in CAL_NAME:
        return None, f"{ev['summary']} is on a calendar I can't change."
    label = f"{ev['summary']} ({when_text(ev['start'], ev['end'], ev['all_day'])})"
    once = " (just this one)" if ev.get("rrule") else ""
    if a_.get("op") == "cancel":
        return {"op": "cancel", "ev": ser(ev)}, f"Cancel {label}{once}? Reply OK to confirm."
    length = ev["end"] - ev["start"]
    date = a_.get("date") or ev["start"].date().isoformat()
    start = a_.get("start") or ("" if ev["all_day"] else ev["start"].strftime("%H:%M"))
    try:
        a, b, allday = span(date, start, a_.get("end"), default_len=length if not ev["all_day"] else None)
    except ValueError:
        return None, "I couldn't tell the new time. Try something like: move it to 5 PM."
    new = {"start": a.isoformat(), "end": b.isoformat(), "all_day": allday}
    return ({"op": "move", "ev": ser(ev), "new": new},
            f"Move {label}{once} to {when_text(a, b, allday)}? Reply OK to confirm.")


def ser(ev):
    return {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v) for k, v in ev.items()}


def deser(ev):
    ev = dict(ev)
    for k in ("start", "end"):
        ev[k] = (dt.date.fromisoformat(ev[k]) if ev.get("all_day") else dt.datetime.fromisoformat(ev[k]))
    return ev


def run_pending(p):
    ev = deser(p["ev"])
    if p["op"] == "cancel":
        delete_event(ev)
        return f"Done. {ev['summary']} is off the calendar."
    n = p["new"]
    a = dt.date.fromisoformat(n["start"]) if n["all_day"] else dt.datetime.fromisoformat(n["start"])
    b = dt.date.fromisoformat(n["end"]) if n["all_day"] else dt.datetime.fromisoformat(n["end"])
    create_event(ev["entity"], ev["summary"], a, b, n["all_day"], ev.get("description"), ev.get("location"))
    try:
        delete_event(ev)
    except Exception as e:
        return (f"I added {ev['summary']} at {when_text(a, b, n['all_day'])}, but couldn't remove the old one "
                f"({e}). Please delete it in the calendar.")
    return f"Done. {ev['summary']} is now {when_text(a, b, n['all_day'])}."


# ------------------------------------------------------------------ Skylight
def sky(path, method="GET", body=None):
    if not enabled():
        raise RuntimeError("Skylight is not set up in settings.json")
    tok = C.skylight_token()
    req = urllib.request.Request(SKY + path.replace("{f}", FRAME), method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + tok, "Accept": "application/json",
                                          "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def lists():
    """-> {"grocery": (list_id, [items]), "todo": (...)}; items = dicts with id,label,section."""
    out = {}
    for l in sky("/api/frames/{f}/lists")["data"]:
        kind = {"shopping": "grocery", "to_do": "todo"}.get(l["attributes"].get("kind"))
        if not kind or kind in out:
            continue
        items = [{"id": i["id"], "label": i["attributes"]["label"], "section": i["attributes"].get("section")}
                 for i in sky(f"/api/frames/{{f}}/lists/{l['id']}/list_items")["data"]
                 if i["attributes"].get("status") == "pending"]
        out[kind] = (l["id"], items)
    return out


def list_facts(L, idmap):
    lines = []
    for kind, pre, name in (("grocery", "G", "Grocery list"), ("todo", "T", "To-do list")):
        if kind not in L:
            continue
        lid, items = L[kind]
        parts = []
        for n, it in enumerate(items, 1):
            key = f"{pre}{n}"
            idmap[key] = (kind, lid, it)
            parts.append(f"{key} {it['label']}")
        lines.append(f"{name} ({len(items)} items): " + ("; ".join(parts) or "empty"))
    return lines


def list_add(kind, labels, L):
    if kind not in L:
        return f"I couldn't find the {kind} list."
    lid, items = L[kind]
    have = {i["label"].strip().lower() for i in items}
    added, dup = [], []
    for lab in labels:
        lab = str(lab).strip()[:80]
        if not lab:
            continue
        if lab.lower() in have:
            dup.append(lab)
            continue
        sky(f"/api/frames/{{f}}/lists/{lid}/list_items", "POST",
            {"label": lab})
        have.add(lab.lower())
        added.append(lab)
    name = "grocery list" if kind == "grocery" else "to-do list"
    out = []
    if added:
        out.append(f"Added {join(added)} to the {name}.")
    if dup:
        out.append(f"{join(dup)} {'was' if len(dup) == 1 else 'were'} already on it.")
    return " ".join(out) or None


def list_done(keys, idmap):
    done = []
    for k in keys:
        hit = idmap.get(str(k).strip().upper())
        if not hit:
            continue
        kind, lid, it = hit
        sky(f"/api/frames/{{f}}/lists/{lid}/list_items/{it['id']}", "PUT",
            {"status": "completed"})
        done.append(it["label"])
    return f"Checked off {join(done)}." if done else None


def page_title(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            h = r.read(300000).decode("utf-8", "replace")
    except Exception:
        return None
    m = (re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', h, re.I)
         or re.search(r"<title[^>]*>([^<]+)</title>", h, re.I))
    return html.unescape(m.group(1)).strip()[:100] if m else None


def save_recipe(r, who):
    link = str(r.get("link") or "").strip()
    if link and not re.match(r"^https?://", link):
        link = ""
    jname, ing, steps = recipe_jsonld(link) if link else (None, [], [])
    name = str(r.get("name") or "").strip() or jname or (page_title(link) if link else "")
    if not name:
        return "What should I call that recipe?"
    parts = [x for x in [link, str(r.get("notes") or "").strip()] if x]
    if ing:
        parts.append("Ingredients:\n" + "\n".join("- " + i for i in ing))
    if steps:
        parts.append("Instructions:\n" + "\n".join(f"{n}. {t}" for n, t in enumerate(steps, 1)))
    parts.append(f"Saved by text from {C.name(who) if who in C.PEOPLE else who} {dt.datetime.now(TZ):%-m/%-d}")
    sky("/api/frames/{f}/meals/recipes", "POST",
        {"summary": name[:100], "description": "\n\n".join(parts), "meal_category_id": DINNER_CAT})
    extra = f" with {len(ing)} ingredients" if ing else ""
    return f"Saved {name[:100]} to the Skylight recipe box{extra}."


def join(xs):
    xs = list(xs)
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


# ------------------------------------------------------------------ meals (Skylight dinners)
def dinners(d0, days=8):
    """-> {date_iso: [(sitting_id, summary)]} for non-recurring Skylight dinners."""
    r = sky(f"/api/frames/{{f}}/meals/sittings?date_min={d0.isoformat()}"
            f"&date_max={(d0 + dt.timedelta(days=days)).isoformat()}")
    out = {}
    for i in r.get("data", []):
        a = i["attributes"]
        cat = ((i.get("relationships") or {}).get("meal_category") or {}).get("data") or {}
        if a.get("recurring") or str(cat.get("id")) != DINNER_CAT:
            continue
        for d in a.get("instances") or []:
            out.setdefault(d, []).append((i["id"], a.get("summary") or ""))
    return out


def plan_dinner(m, who):
    dish = str(m.get("dish") or "").strip()[:100]
    if not dish or not m.get("date"):
        return "Which day, and what's for dinner?"
    d = parse_day(m["date"])
    if d < dt.datetime.now(TZ).date():
        return f"That day has already passed, so I didn't plan {dish}."
    old = dinners(d, 1).get(d.isoformat(), [])
    sky("/api/frames/{f}/meals/sittings", "POST", {"date": d.isoformat(), "meal_category_id": DINNER_CAT,
                                                   "summary": dish, "note": f"Planned by text from {C.name(who) if who in C.PEOPLE else who}"})
    for sid, _ in old:
        sky(f"/api/frames/{{f}}/meals/sittings/{sid}/instances/{d.isoformat()}", "DELETE")
    was = f" (was {join([s for _, s in old])})" if old else ""
    return f"{d:%A}'s dinner is now {dish}{was} on Skylight."


# ------------------------------------------------------------------ recipes -> ingredients
def recipe_jsonld(url):
    """-> (name, [ingredients], [steps]) from a recipe page's schema.org JSON-LD, or (None, [], [])."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            h = r.read(2000000).decode("utf-8", "replace")
    except Exception:
        return None, [], []
    for blk in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', h, re.S | re.I):
        try:
            data = json.loads(blk.strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack += x
            elif isinstance(x, dict):
                t = x.get("@type")
                if t == "Recipe" or (isinstance(t, list) and "Recipe" in t):
                    ing = [html.unescape(str(i)).strip() for i in x.get("recipeIngredient") or [] if str(i).strip()]
                    steps = []
                    for s in x.get("recipeInstructions") or []:
                        if isinstance(s, dict) and s.get("text"):
                            steps.append(html.unescape(s["text"]).strip())
                        elif isinstance(s, dict) and s.get("itemListElement"):
                            steps += [html.unescape(e.get("text", "")).strip() for e in s["itemListElement"] if isinstance(e, dict)]
                        elif isinstance(s, str):
                            steps.append(html.unescape(s).strip())
                    return html.unescape(str(x.get("name") or "")).strip() or None, ing, [s for s in steps if s]
                stack += [v for v in x.values() if isinstance(v, (list, dict))]
    return None, [], []


def recipes():
    out = []
    for r in sky("/api/frames/{f}/meals/recipes").get("data", []):
        a = r["attributes"]
        out.append({"id": r["id"], "name": a.get("summary") or "", "desc": a.get("description") or ""})
    return out


def recipe_ingredients(rec):
    """Ingredient lines from a Skylight recipe: its description's ingredient list, else its link's JSON-LD."""
    lines, on = [], False
    for ln in rec["desc"].splitlines():
        s = ln.strip()
        if re.match(r"^(ingredients|for the .*):?$", s, re.I):
            on = True
            continue
        if re.match(r"^(instructions|directions|steps|method):?$", s, re.I):
            on = False
        if on and s.startswith(("-", "*", "•")):
            lines.append(s.lstrip("-*• ").strip())
    if lines:
        return lines
    m = re.search(r"https?://\S+", rec["desc"])
    return recipe_jsonld(m.group(0))[1] if m else []
