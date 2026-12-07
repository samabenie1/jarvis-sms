#!/usr/bin/env python3
"""Jarvis texts: an SMS household assistant on Home Assistant + Twilio + a local LLM. Stdlib only.

  jarvis.py evening [--dry-run]        tomorrow's events, weather and dinner as one text
  jarvis.py evening --scheduled        timer entry point: sends once a day at the time set by text
  jarvis.py poll                       every minute: read new texts from Twilio's API (no webhook), reply
  jarvis.py welcome --to <person id>   welcome text listing what it can do + contact card (vCard MMS)
  jarvis.py card                       write the contact card (jarvis.vcf) to host somewhere public
  jarvis.py selftest [--dry-run]       fake texts from the admin's number through the reply logic
  jarvis.py twilio-setup               clear the number's SmsUrl so Twilio sends no auto-reply

Household details: settings.json (see settings.example.json). Secrets: the Twilio env file named there
(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM, one <ID>_NUMBER per person, TEST_MODE).
TEST_MODE=1 (or missing): texts go ONLY to the admin, and texts from anyone else are logged, not answered.
Only the numbers of people in settings.json are ever answered.
"""
import base64, datetime as dt, email.utils, fcntl, json, os, re, sys, time
import urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import settings as C
import ha as F
import actions as A

HOME = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HOME, "state.json")
TZ = ZoneInfo(C.TIMEZONE)
NAME = C.ASSISTANT
# calendars shown to the AI: entity -> label (from settings.json)
CALS = {cal: v["label"] for cal, v in C.CALENDARS.items()}


# ---------------------------------------------------------------- basics
def env():
    out = {}
    for line in open(C.TWILIO_ENV):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


E = env()


def test_mode():
    return E.get("TEST_MODE", "1").strip() != "0"


def now():
    return dt.datetime.now(TZ)


def jload(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def jsave(path, data):
    json.dump(data, open(path + ".tmp", "w"), indent=1, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def log(ev, **kw):
    d = os.path.join(HOME, "log")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{now():%Y-%m-%d}.jsonl"), "a") as f:
        f.write(json.dumps({"t": now().isoformat(timespec="seconds"), "ev": ev, **kw}, ensure_ascii=False) + "\n")


def who_is(number):
    for pid, p in C.PEOPLE.items():
        if number and number == E.get(p["number_env"]):
            return pid
    return None


def number_of(who):
    return E.get(C.PEOPLE[who]["number_env"])


def load_state():
    st = jload(STATE_FILE, {})
    st.setdefault("seen", [])
    st.setdefault("welcomed", {})
    st.setdefault("history", {})
    return st


# ---------------------------------------------------------------- Twilio
def tw(method, path, form=None, query=None):
    sid, tok = E["TWILIO_ACCOUNT_SID"], E["TWILIO_AUTH_TOKEN"]
    url = path if path.startswith("https://") else f"https://api.twilio.com/2010-04-01/Accounts/{sid}{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = urllib.parse.urlencode(form, doseq=True).encode() if form is not None else None
    auth = base64.b64encode(f"{sid}:{tok}".encode()).decode()
    req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": "Basic " + auth})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Twilio HTTP {e.code}: {e.read()[:400].decode(errors='replace')}")
    return json.loads(raw) if raw else {}


def send(to, body, media=None):
    """The only way a text leaves. TEST_MODE: the admin's number only."""
    who = who_is(to)
    if who is None:
        raise RuntimeError("refusing to text a number that isn't in settings.json")
    if test_mode() and who != C.ADMIN:
        raise RuntimeError("TEST_MODE=1: refusing to text anyone but the admin")
    if not E.get("TWILIO_FROM"):
        raise RuntimeError("TWILIO_FROM is empty: nothing sent")
    form = {"To": to, "From": E["TWILIO_FROM"], "Body": body}
    if media:
        form["MediaUrl"] = media
    m = tw("POST", "/Messages.json", form)
    log("sent", to=who, sid=m.get("sid"), status=m.get("status"), body=body, media=bool(media))
    print(f"SENT to {who}: sid={m.get('sid')} status={m.get('status')} media={bool(media)}")
    return m


def show_status(msgs, wait=20):
    time.sleep(wait)
    for m in msgs:
        try:
            r = tw("GET", f"/Messages/{m['sid']}.json")
            print(f"STATUS {r.get('sid')}: {r.get('status')} error_code={r.get('error_code')} "
                  f"num_media={r.get('num_media')} to={who_is(r.get('to'))}")
            log("status", sid=r.get("sid"), status=r.get("status"), error_code=r.get("error_code"))
        except Exception as e:
            print(f"STATUS {m.get('sid')}: lookup failed: {e}")


# ---------------------------------------------------------------- Home Assistant facts
def _when(v):
    if "dateTime" in v:
        return dt.datetime.fromisoformat(v["dateTime"]).astimezone(TZ), False
    return dt.datetime.combine(dt.date.fromisoformat(v["date"]), dt.time(0), TZ), True


def tfmt(t):
    s = t.strftime("%-I:%M %p")
    return s.replace(":00 ", " ")


def events(day0, days=1):
    """Events overlapping local dates [day0, day0+days). Returns (list, errors)."""
    s = dt.datetime.combine(day0, dt.time(0), TZ)
    e = s + dt.timedelta(days=days)
    out, errs, seen = [], [], set()
    for cal, label in CALS.items():
        try:
            evs = F.api("GET", f"/api/calendars/{cal}?start={urllib.parse.quote(s.isoformat())}"
                               f"&end={urllib.parse.quote(e.isoformat())}") or []
        except Exception as ex:
            errs.append(f"{cal}: {ex}")
            continue
        for ev in evs:
            st, allday = _when(ev["start"])
            en, _ = _when(ev["end"])
            if not (st < e and en > s):
                continue
            summ = (ev.get("summary") or "").strip()
            key = (summ.lower(), st.isoformat())
            if not summ or key in seen:
                continue
            seen.add(key)
            out.append({"summary": summ, "start": st, "end": en, "all_day": allday, "cal": label,
                        "location": (ev.get("location") or "").strip(), "entity": cal,
                        "uid": ev.get("uid"), "recurrence_id": ev.get("recurrence_id"),
                        "rrule": ev.get("rrule"), "description": ev.get("description")})
    out.sort(key=lambda x: (x["start"].date(), not x["all_day"], x["start"]))
    return out, errs


def event_line(ev, day=None):
    if ev["all_day"]:
        when = "all day"
    else:
        when = tfmt(ev["start"])
        if ev["end"] > ev["start"]:
            when += "-" + tfmt(ev["end"])
        if day and ev["start"].date() < day:
            when = f"(started {ev['start']:%a}) until {tfmt(ev['end'])}"
    loc = f" at {ev['location'][:60]}" if ev["location"] else ""
    return f"{when}: {ev['summary']}{loc} [{ev['cal']}]"


def forecast():
    r = F.service("weather", "get_forecasts", {"entity_id": C.WEATHER, "type": "daily"}, response=True)
    out = {}
    for f in r["service_response"][C.WEATHER]["forecast"]:
        # HA dates daily forecasts at 00:00 UTC of the local date: use the UTC date
        d = dt.datetime.fromisoformat(f["datetime"]).date()
        out[d] = f
    return out


def weather_line(day, f):
    if not f:
        return f"{day:%a %-m/%-d}: no forecast"
    hi, lo = f.get("temperature"), f.get("templow")
    s = (f"{day:%a %-m/%-d}: high {round(hi) if hi is not None else '?'}, "
         f"low {round(lo) if lo is not None else '?'}, {f.get('condition', '?')}")
    if f.get("precipitation_probability") is not None:
        s += f", {f['precipitation_probability']}% chance of rain"
    if f.get("precipitation"):
        s += f", {f['precipitation']} in rain"
    if f.get("wind_speed") is not None and f["wind_speed"] >= 15:
        s += f", wind {round(f['wind_speed'])} mph"
    return s


def dinner(day):
    """Skylight dinner for the day if one is planned there (texts write there), else the optional
    dinner_helpers in settings.json (input_text entities holding 'Mon 12/7: dish')."""
    try:
        sk = A.dinners(day, 1).get(day.isoformat()) if A.enabled() else None
        if sk:
            return "; ".join(x for _, x in sk)
    except Exception as e:
        log("dinners_failed", err=str(e)[:300])
    tag = f"{day:%a} {day.month}/{day.day}:"
    for ent in C.DINNER_HELPERS:
        try:
            v = F.api("GET", f"/api/states/{ent}")["state"]
        except Exception:
            continue
        if v.startswith(tag):
            dish = v[len(tag):].strip()
            return None if dish.lower().startswith("no meal plan") else dish
    return None


def reminders_for(who):
    try:
        r = F.service("todo", "get_items", {"entity_id": C.REMINDER_TODO, "status": "needs_action"},
                      response=True)
        items = r["service_response"][C.REMINDER_TODO]["items"]
    except Exception:
        return []
    out = []
    for i in items:
        tag = re.search(r"for:(\w+)", i.get("description") or "")
        if (tag.group(1) if tag else C.ADMIN) == who:
            due = i.get("due")
            try:
                due = dt.datetime.fromisoformat(due).astimezone(TZ).strftime("%a %-m/%-d %-I:%M %p")
            except (TypeError, ValueError):
                pass
            out.append(f"{i.get('summary')} ({due})")
    return out


# ---------------------------------------------------------------- LLM (any OpenAI-compatible server)
def llm(messages, json_mode=False, max_tokens=220):
    body = {"messages": messages, "max_tokens": max_tokens, "temperature": 0.3, "stream": False}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(C.LLM_URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as r:
        out = json.loads(r.read())
    text = out["choices"][0]["message"].get("content") or ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def clean(text):
    text = text.strip().strip('"').strip()
    text = re.sub(r"[*_#`]", "", text)
    return re.sub(r"\s+", " ", text)


# ---------------------------------------------------------------- evening text
# Layout: greeting, then EVENTS / WEATHER / DINNER lists built straight from the data, then an optional
# HEADS UP sentence from the LLM. No emojis (one emoji switches SMS to UCS-2: ~3x the segments).
OWNER = {cal: v["owner"] for cal, v in C.CALENDARS.items() if v.get("owner")}

NOTE_SYSTEM = """You look at tomorrow's plans for a family and decide if ONE short heads-up is worth texting.
Worth it only for a real issue: rain, snow, ice, cold or strong wind during an event or outing; events that overlap or are back to back; a very early start; or dinner timing against an evening event.
Use only the facts given. Never invent anything. Keep it to one plain sentence under 140 characters, no emojis.
Answer ONLY with JSON: {"note": "..."} or {"note": ""} when nothing matters."""


def trange(ev):
    a, b = ev["start"], ev["end"]
    if b <= a:
        return tfmt(a)
    if a.strftime("%p") == b.strftime("%p"):
        return tfmt(a).rsplit(" ", 1)[0] + " - " + tfmt(b)
    return tfmt(a) + " - " + tfmt(b)


def evening_event(ev, day):
    who = OWNER.get(ev["entity"])
    tag = f" ({who})" if who else ""
    if ev["all_day"]:
        return f"- {ev['summary']} (all day){'' if not who else ' - ' + who}"
    if ev["start"].date() < day:
        return f"- {ev['summary']} until {tfmt(ev['end'])}{tag}"
    return f"- {ev['summary']} {trange(ev)}{tag}"


def evening_weather(f):
    if not f:
        return "- No forecast right now"
    hi, lo = f.get("temperature"), f.get("templow")
    cond = (f.get("condition") or "").replace("partlycloudy", "partly cloudy").replace("clear-night", "clear") \
        .replace("lightning-rainy", "storms").replace("snowy-rainy", "sleet").replace("-", " ")
    s = f"- {cond.capitalize()}, high {round(hi) if hi is not None else '?'} / low {round(lo) if lo is not None else '?'}"
    pp = f.get("precipitation_probability")
    if pp is not None and pp >= 30:
        s += f", {pp}% chance of rain"
    if f.get("wind_speed") is not None and f["wind_speed"] >= 15:
        s += f", wind {round(f['wind_speed'])} mph"
    return s


def evening_facts():
    t = now().date() + dt.timedelta(days=1)
    evs, errs = events(t, 1)
    fc = forecast()
    din = dinner(t)
    L = [f"Tomorrow is {t:%A, %B} {t.day}."]
    L.append("Tomorrow's events:" if evs else "Tomorrow's events: none on the calendar.")
    L += ["- " + event_line(e, t) for e in evs]
    L.append("Weather tomorrow: " + weather_line(t, fc.get(t)))
    L.append(f"Dinner tomorrow: {din}" if din else "Dinner tomorrow: not planned yet.")
    hide = set(evening_prefs()["hide"])
    body = [f"Good evening, {C.HOUSEHOLD}! Here's what's on the calendar for {t:%A}."]
    if "events" not in hide:
        body += ["", "EVENTS:"] + ([evening_event(e, t) for e in evs] or ["- Nothing on the calendar"])
    if "weather" not in hide:
        body += ["", "WEATHER:", evening_weather(fc.get(t))]
    if "dinner" not in hide:
        body += ["", "DINNER:", f"- {din}" if din else "- Not planned yet"]
    return "\n".join(L), "\n".join(body), {"date": t.isoformat(), "events": len(evs),
                                            "calendar_errors": errs, "dinner": din}


def write_evening(facts, body):
    note = ""
    if "heads_up" in evening_prefs()["hide"]:
        return body
    try:
        raw = llm([{"role": "system", "content": NOTE_SYSTEM}, {"role": "user", "content": facts}],
                   json_mode=True, max_tokens=120)
        note = clean(str(parse_json(raw).get("note") or ""))
    except Exception as ex:
        log("evening_note_failed", err=str(ex))
    if note and len(note) <= 200:
        body += "\n\nHEADS UP: " + note
    return body


def cmd_evening_scheduled():
    p = evening_prefs()
    n = now()
    hh, mm = map(int, p["time"].split(":"))
    due = n.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if not (due <= n < due + dt.timedelta(minutes=90)):
        return
    if load_state().get("evening_sent") == n.date().isoformat():
        return
    cmd_evening(False)


def cmd_evening(dry):
    facts, body, meta = evening_facts()
    text = write_evening(facts, body)
    who = C.ADMIN if test_mode() else C.EVENING_TO
    print("FACTS:\n" + facts + "\n")
    print(f"TEXT ({len(text)} chars) -> {who}"
          f"{' (TEST_MODE)' if test_mode() else ''}:\n{text}\n")
    log("evening", dry=dry, to=who, text=text, **meta)
    if dry:
        print("DRY RUN: nothing sent.")
        return
    st = load_state()
    sent = []
    if who not in st["welcomed"]:
        sent += welcome(who, st)
    m = send(number_of(who), text)
    sent.append(m)
    st = load_state()
    if who == C.EVENING_TO:
        st["evening_sent"] = now().date().isoformat()
    st.setdefault("history", {}).setdefault(who, []).append({"role": "assistant", "text": text,
                                                              "t": now().isoformat(timespec="seconds")})
    st["history"][who] = st["history"][who][-12:]
    jsave(STATE_FILE, st)
    show_status(sent)


# ---------------------------------------------------------------- welcome + contact card
def welcome_text(with_card):
    hh, mm = map(int, evening_prefs()["time"].split(":"))
    at = A.tfmt(dt.datetime.combine(now().date(), dt.time(hh, mm)))
    t = (f"Hi, it's {NAME}, the house assistant {C.name(C.ADMIN)} set up. Every evening at {at} I'll text you "
         "tomorrow's calendar, weather and dinner. Text me anytime to ask what tomorrow looks like or what's for "
         "dinner, or to set a reminder on your phone (try: remind me to pay the water bill Friday).")
    if with_card:
        t += f" I recommend adding this number as a contact: tap the attached card to save me as {NAME}."
    return t + " Reply STOP anytime to stop these texts."


def vcard():
    num = E.get("TWILIO_FROM", "")
    return (f"BEGIN:VCARD\r\nVERSION:3.0\r\nN:;{NAME};;;\r\nFN:{NAME}\r\nORG:Home\r\n"
            f"TEL;TYPE=CELL:{num}\r\nNOTE:Home assistant texts ({C.name(C.ADMIN)}'s house). Text me to ask what "
            "tomorrow looks like or to set a reminder.\r\nEND:VCARD\r\n").encode()


def card_ok():
    """The contact card's public URL if it serves a vCard, else None."""
    if not C.CARD_URL:
        return None
    try:
        with urllib.request.urlopen(urllib.request.Request(C.CARD_URL, headers={"User-Agent": "jarvis-check"}),
                                    timeout=30) as r:
            if r.status == 200 and b"BEGIN:VCARD" in r.read(4096):
                return C.CARD_URL
    except Exception as e:
        log("card_unavailable", err=str(e)[:200])
    return None


def welcome(who, st):
    url = card_ok()
    msgs = [send(number_of(who), welcome_text(bool(url)), media=url)]
    st["welcomed"][who] = {"at": now().isoformat(timespec="seconds"), "card": bool(url)}
    jsave(STATE_FILE, st)
    return msgs


def cmd_welcome(who):
    if who not in C.PEOPLE:
        sys.exit("--to " + "|".join(C.PEOPLE))
    st = load_state()
    show_status(welcome(who, st))


# ---------------------------------------------------------------- two-way texting
CHAT_SYSTEM = """You are {assistant}, the family's home assistant, texting with {name} by SMS. {relationship}
- Reply in 1 to 3 short plain sentences. No emojis, no markdown.
- Use only the facts below. Never invent events, times, weather, dishes, list items or reminders. If something is not listed, say you don't see it.
- "What does tomorrow look like": cover tomorrow's events, weather and dinner. "What's on the grocery list": read the items.
- For any change below, do NOT confirm it in "reply" (the system adds the confirmation). Leave "reply" empty unless there is also a question to answer.
- Reminders: "remind me to..." goes in "reminders". "message" is short, e.g. "pay the water bill". Use "in_minutes" for relative times ("in 2 hours" = 120). Otherwise "when" = local "YYYY-MM-DD HH:MM" from the date table; a day with no time means 09:00, "tonight" means 19:00.
- Calendar: "add soccer Tuesday at 4" -> events op "add" with title, date (YYYY-MM-DD from the date table), start "HH:MM" 24h (empty = all day), end "HH:MM" or empty, calendar: {calendars}. "Dentist moved to 3pm" -> op "move" with the event id (E#) from the facts and only the parts that change (date/start/end). "Cancel ..." -> op "cancel" with id. If you can't tell which event, ask in "reply" and add no event action.
- Lists: groceries go on "grocery", tasks on "todo": list_add [{{"list": "grocery", "items": ["milk", "eggs"]}}]. "Got the milk" / "take eggs off" / "done with X" -> list_done with the item ids (G# or T#).
- Recipes: a recipe link or "save this recipe" -> recipes [{{"name": "..." or "", "link": "https://..." or "", "notes": "..."}}].
- Reminders for someone else: "remind {other} to take out the trash" -> reminders with "for": "{other_id}". People: {people}. Leave "for" out when it's for the texter.
- Dinner plans: "tacos Thursday" / "make Friday pizza night" -> meals [{{"date": "YYYY-MM-DD", "dish": "Tacos"}}]. Use the date table.
- Recipe ingredients: "add the meatloaf ingredients to the grocery list" -> recipe_groceries [{{"recipe": "R#"}}] using the recipe box ids, or [{{"link": "https://..."}}] for a link.
- Evening text settings: "send it at 7" -> evening {{"time": "19:00"}}; "stop showing the weather" -> evening {{"hide": ["weather"]}}; "show the weather again" -> evening {{"show": ["weather"]}}. Sections: events, weather, dinner, heads_up.
- You cannot control devices or text other people. Say so if asked.
Examples:
"add milk and eggs" -> {{"reply": "", "list_add": [{{"list": "grocery", "items": ["milk", "eggs"]}}]}}
"got the milk" (milk is G3) -> {{"reply": "", "list_done": ["G3"]}}
"move the dentist to 3pm" (dentist is E4) -> {{"reply": "", "events": [{{"op": "move", "id": "E4", "start": "15:00"}}]}}
"send the evening text at 7" -> {{"reply": "", "evening": {{"time": "19:00"}}}}
"stop showing the weather" -> {{"reply": "", "evening": {{"hide": ["weather"]}}}}
"soccer Tuesday 4 to 5:30" -> {{"reply": "", "events": [{{"op": "add", "title": "Soccer", "date": "<Tuesday's date>", "start": "16:00", "end": "17:30", "calendar": "mine"}}]}}
Answer ONLY with JSON: {{"reply": "...", "reminders": [], "events": [], "list_add": [], "list_done": [], "recipes": [], "meals": [], "recipe_groceries": [], "evening": {{}}}}"""


def chat_system(who):
    others = [p for p in C.PEOPLE if p != who] or [who]
    cals = ['"mine" (default)'] + [f'"{k}" ({C.CALENDARS.get(v, {}).get("label", v)})' for k, v in C.SHARED_CALENDARS.items()]
    return CHAT_SYSTEM.format(assistant=NAME, name=C.name(who), relationship=C.RELATIONSHIP,
                              calendars=", ".join(cals), other=C.name(others[0]), other_id=others[0],
                              people=", ".join(f"{p} = {C.name(p)}" for p in C.PEOPLE))


def chat_facts(who):
    n = now()
    today = n.date()
    evs, _ = events(today, 8)
    fc = forecast()
    ctx = {"ev": {}, "items": {}, "lists": {}, "recipes": {}}
    n_ev = 0
    for e in evs:
        n_ev += 1
        e["key"] = f"E{n_ev}"
        ctx["ev"][e["key"]] = e
    L = [f"Now: {n:%A, %B} {n.day}, {n.year}, {tfmt(n)}.",
         "Date table: " + "; ".join(f"{(today + dt.timedelta(days=i)):%a} = {(today + dt.timedelta(days=i)).isoformat()}"
                                    + (" (today)" if i == 0 else " (tomorrow)" if i == 1 else "")
                                    for i in range(8))]
    for i in range(8):
        d = today + dt.timedelta(days=i)
        name = "Today" if i == 0 else "Tomorrow" if i == 1 else f"{d:%A}"
        d0 = dt.datetime.combine(d, dt.time(0), TZ)
        mine = [e for e in evs if e["start"] < d0 + dt.timedelta(days=1) and e["end"] > d0]
        L.append(f"{name} ({d:%a %-m/%-d}) events: " + ("; ".join(e["key"] + " " + event_line(e, d) for e in mine) or "none"))
    L.append("Weather: " + "; ".join(weather_line(today + dt.timedelta(days=i), fc.get(today + dt.timedelta(days=i)))
                                    for i in range(5)))
    try:
        sk = A.dinners(today, 8)
    except Exception as e:
        log("dinners_failed", err=str(e)[:300])
        sk = {}
    dl = []
    for i in range(8):
        d = today + dt.timedelta(days=i)
        dish = "; ".join(x for _, x in sk.get(d.isoformat(), [])) or (dinner(d) if i < 2 else None)
        dl.append(f"{d:%a %-m/%-d}: {dish or 'not planned'}")
    L.append("Dinners: " + "; ".join(dl))
    try:
        ctx["recipes"] = {f"R{n}": r for n, r in enumerate(A.recipes(), 1)}
        L.append("Recipe box: " + "; ".join(f"{k} {r['name']}" for k, r in ctx["recipes"].items()))
    except Exception as e:
        log("recipes_failed", err=str(e)[:300])
        ctx["recipes"] = {}
    ev = evening_prefs()
    L.append(f"Evening text settings: sent at {ev['time']}, hidden sections: {', '.join(ev['hide']) or 'none'}")
    rem = reminders_for(who)
    L.append(f"{C.name(who)}'s pending reminders: " + ("; ".join(rem) if rem else "none"))
    try:
        ctx["lists"] = A.lists()
        L += A.list_facts(ctx["lists"], ctx["items"])
    except Exception as e:
        log("lists_failed", err=str(e)[:300])
        L.append("Grocery and to-do lists: not available right now.")
    return "\n".join(L), ctx


def parse_json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        try:
            return json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except ValueError:
            return {"reply": clean(raw)}


def set_reminder(r, who):
    msg = clean(str(r.get("message") or ""))[:200]
    if not msg:
        return None
    target = str(r.get("for") or "").strip().lower()
    target = target if target in C.PEOPLE else who
    data = {"message": msg, "for_person": target}
    if r.get("in_minutes"):
        try:
            data["in_minutes"] = max(1, int(float(r["in_minutes"])))
        except (TypeError, ValueError):
            return f"I couldn't tell when to remind you to {msg}."
    elif r.get("when"):
        try:
            w = dt.datetime.fromisoformat(str(r["when"]).strip().replace("T", " "))
        except ValueError:
            return f"I couldn't tell when to remind you to {msg}. Try a day and time."
        if w.tzinfo is None:
            w = w.replace(tzinfo=TZ)
        if w <= now():
            return f"That time has already passed, so I didn't set the reminder to {msg}."
        data["when"] = w.astimezone(TZ).strftime("%Y-%m-%d %H:%M:00")
    else:
        return f"When should I remind you to {msg}?"
    try:
        res = F.api("POST", f"/api/services/script/{C.REMINDER_SCRIPT.split('.', 1)[1]}?return_response", data)
        out = (res or {}).get("service_response") or {}
        log("reminder_set", who=who, data=data, result=out)
        for_txt = "" if target == who else f" for {C.name(target)}"
        if out.get("time"):
            return f"Reminder set{for_txt}: {out.get('reminder', msg)} at {out['time']}."
        return f"Reminder set{for_txt}: {msg}."
    except Exception as e:
        log("reminder_failed", who=who, data=data, err=str(e)[:300])
        return f"Sorry, I couldn't set the reminder to {msg}."


CLAIM = re.compile(r"^(added|moved|removed|cancel+ed|deleted|saved|checked|done|i('ve| have| added| moved| removed| saved| checked| put)|"
                   r"reminder set|i'll remind|got it|you'?re all set|ok(ay)?[,.]? i)", re.I)


def do_safe(fn, who, what):
    try:
        return fn()
    except Exception as e:
        log("action_failed", who=who, what=what, err=str(e)[:300])
        return f"Sorry, I couldn't {what}."


CLAIM2 = re.compile(r"\b(is now set|now set|set for|is now|has been|have been|is hidden|are hidden|hidden from|"
                    r"turned off|turned on|updated|changed|i'll leave|i will leave|i'll include|i will)\b", re.I)


def strip_claims(reply):
    """The LLM sometimes 'confirms' a change in its reply instead of asking for the action. Only the
    system confirms changes, so drop any sentence that claims one."""
    keep = [x for x in sentences(reply) if not CLAIM.match(x.strip('"\' ')) and not CLAIM2.search(x)]
    return " ".join(keep)


def do_actions(obj, ctx, who, hk):
    out = []
    def safe(fn, what):
        try:
            return fn()
        except Exception as e:
            log("action_failed", who=who, what=what, err=str(e)[:300])
            return f"Sorry, I couldn't {what}."
    for a in obj.get("events") or []:
        if not isinstance(a, dict):
            continue
        op = str(a.get("op") or "").lower()
        if op == "add":
            out.append(safe(lambda: A.add_event(a, who), "add that event"))
            log("event_add", who=who, a=a)
        elif op in ("move", "cancel"):
            action, msg = A.plan_change(a, ctx["ev"])
            if action:
                st = load_state()
                st.setdefault("pending", {})[hk] = {"action": action, "t": now().isoformat(timespec="seconds")}
                jsave(STATE_FILE, st)
            out.append(msg)
    for a in obj.get("list_add") or []:
        if isinstance(a, dict) and a.get("items"):
            kind = "todo" if str(a.get("list", "")).lower().startswith("to") else "grocery"
            items = a["items"] if isinstance(a["items"], list) else [a["items"]]
            out.append(safe(lambda: A.list_add(kind, items, ctx["lists"]), "update the list"))
    if obj.get("list_done"):
        keys = obj["list_done"] if isinstance(obj["list_done"], list) else [obj["list_done"]]
        out.append(safe(lambda: A.list_done(keys, ctx["items"]), "check that off"))
    for r in obj.get("recipes") or []:
        if isinstance(r, dict):
            out.append(safe(lambda: A.save_recipe(r, who), "save that recipe"))
    for m in obj.get("meals") or []:
        if isinstance(m, dict):
            out.append(safe(lambda: A.plan_dinner(m, who), "plan that dinner"))
            log("dinner_planned", who=who, m=m)
    for g in obj.get("recipe_groceries") or []:
        if isinstance(g, dict):
            out.append(safe(lambda: recipe_to_grocery(g, ctx), "add those ingredients"))
    if isinstance(obj.get("evening"), dict) and obj["evening"]:
        out.append(safe(lambda: set_evening(obj["evening"], who), "change the evening text"))
    return [x for x in out if x]


GROCERY_SYSTEM = """Turn recipe ingredient lines into short grocery list items, the way a person writes a shopping list.
Drop amounts and prep words ("2 lb ground beef, browned" -> "Ground beef"). Combine duplicates.
Leave out pantry basics most kitchens have: salt, pepper, water, cooking oil, sugar, flour, baking soda, baking powder.
Answer ONLY with JSON: {"items": ["Ground beef", "Onion soup mix"], "skipped": ["salt", "pepper"]}"""


def recipe_to_grocery(g, ctx):
    rec = ctx["recipes"].get(str(g.get("recipe") or "").strip().upper())
    if rec:
        name, lines = rec["name"], A.recipe_ingredients(rec)
    elif g.get("link"):
        name, lines, _ = A.recipe_jsonld(str(g["link"]).strip())
        name = name or "that recipe"
    else:
        return "Which recipe? Send the name from the recipe box or a link."
    if not lines:
        return f"I couldn't find an ingredient list for {name}."
    obj = parse_json(llm([{"role": "system", "content": GROCERY_SYSTEM},
                           {"role": "user", "content": "\n".join(lines)}], json_mode=True, max_tokens=400))
    items = [clean(str(x))[:60] for x in obj.get("items") or [] if str(x).strip()]
    if not items:
        return f"I couldn't read the ingredients for {name}."
    msg = A.list_add("grocery", items, ctx["lists"]) or ""
    skipped = [clean(str(x)) for x in obj.get("skipped") or [] if str(x).strip()]
    if skipped:
        msg += f" Skipped pantry basics: {A.join(skipped)}."
    return msg.strip()


EVENING_SECTIONS = ("events", "weather", "dinner", "heads_up")


def evening_prefs():
    p = load_state().get("evening_prefs") or {}
    return {"time": p.get("time", "20:00"), "hide": p.get("hide", [])}


def set_evening(e, who):
    st = load_state()
    p = st.get("evening_prefs") or {"time": "20:00", "hide": []}
    out = []
    if e.get("time"):
        try:
            t = A.parse_hm(e["time"])
        except ValueError:
            t = None
        if not t or not (dt.time(15, 0) <= t <= dt.time(22, 30)):
            out.append("I can send the evening text between 3 PM and 10:30 PM.")
        else:
            p["time"] = t.strftime("%H:%M")
            out.append(f"The evening text will come at {A.tfmt(dt.datetime.combine(now().date(), t))}.")
    hide = [x for x in (e.get("hide") or []) if x in EVENING_SECTIONS]
    show = [x for x in (e.get("show") or []) if x in EVENING_SECTIONS]
    if hide or show:
        p["hide"] = sorted((set(p.get("hide", [])) | set(hide)) - set(show))
        nice = lambda xs: A.join([x.replace("_", " ") for x in xs])
        if hide:
            out.append(f"I'll leave {nice(hide)} out of the evening text.")
        if show:
            out.append(f"I'll include {nice(show)} again.")
    st["evening_prefs"] = p
    jsave(STATE_FILE, st)
    log("evening_prefs", who=who, prefs=p)
    return " ".join(out) or None


def handle(who, text, dry=False, hist_key=None):
    """One incoming text -> reply (sent unless dry). Reminders are set either way."""
    st = load_state()
    hk = hist_key or who
    hist = st["history"].get(hk, [])[-6:]
    pend = st.get("pending", {}).get(hk)
    if pend and now() - dt.datetime.fromisoformat(pend["t"]) > dt.timedelta(minutes=30):
        pend = None
    final = None
    if pend and re.fullmatch(r"(ok|okay|k|confirm|do it|go ahead|sure|yep|yup|yes please|please do)[.! ]*",
                             text.strip().lower()):
        try:
            final = A.run_pending(pend["action"])
            log("calendar_change", who=who, action=pend["action"], dry=dry)
        except Exception as e:
            log("calendar_change_failed", who=who, err=str(e)[:300])
            final = "Sorry, that change didn't go through. Please make it in the calendar."
        st = load_state(); st.setdefault("pending", {}).pop(hk, None); jsave(STATE_FILE, st)
    if final is None:
        facts, ctx = chat_facts(who)
        msgs = [{"role": "system", "content": chat_system(who) + "\n\nFacts:\n" + facts}]
        msgs += [{"role": h["role"], "content": h["text"] if h["role"] == "user" else json.dumps({"reply": h["text"]})}
                 for h in hist]
        msgs.append({"role": "user", "content": text})
        try:
            raw = llm(msgs, json_mode=True, max_tokens=400)
            if not raw.lstrip().startswith("{"):
                log("llm_not_json", who=who, raw=raw[:500])
                raw = llm(msgs + [{"role": "assistant", "content": raw},
                                   {"role": "user", "content": "That was not JSON. Answer my last message again, "
                                                               "ONLY with the JSON object described above."}],
                           json_mode=True, max_tokens=400)
            obj = parse_json(raw)
            log("llm", who=who, text=text, raw=raw[:1500])
            reply = strip_claims(clean(str(obj.get("reply") or "")))
            out = [set_reminder(r, who) for r in (obj.get("reminders") or []) if isinstance(r, dict)]
            out += do_actions(obj, ctx, who, hk)
            url = re.search(r"https?://\S+", text)
            if url and re.search(r"ingredient|grocer|shopping|list", text, re.I) and not obj.get("recipe_groceries"):
                link = url.group(0).rstrip(").,")
                out.append(do_safe(lambda: recipe_to_grocery({"link": link}, ctx), who, "add those ingredients"))
                reply = ""
            elif url and not obj.get("recipes") and not any(out) and not reply:
                try:
                    out.append(A.save_recipe({"link": url.group(0).rstrip(").,")}, who))
                except Exception as e:
                    log("action_failed", who=who, what="save recipe (link fallback)", err=str(e)[:300])
                    out.append("Sorry, I couldn't save that recipe.")
            final = " ".join([x for x in [reply] + out if x]) or "Sorry, I didn't catch that. Try: what does tomorrow look like?"
        except Exception as e:
            log("reply_failed", who=who, err=str(e)[:300])
            final = "Sorry, I'm having trouble right now. Try again in a few minutes."
    final = final[:900]
    t = now().isoformat(timespec="seconds")
    st = load_state()
    h = st["history"].setdefault(hk, [])
    h += [{"role": "user", "text": text, "t": t}, {"role": "assistant", "text": final, "t": t}]
    st["history"][hk] = h[-12:]
    jsave(STATE_FILE, st)
    log("reply", who=who, dry=dry, text=text, reply=final)
    if not dry:
        if who not in st["welcomed"]:
            welcome(who, st)
        send(number_of(who), final)
    return final


def cmd_poll():
    st = load_state()
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).date().isoformat()
    try:
        msgs = tw("GET", "/Messages.json", query={"To": E["TWILIO_FROM"], "DateSent>": since, "PageSize": 50})
    except Exception as e:  # network/Twilio blip: try again next minute, don't alert every minute
        print(f"poll skipped: {e}")
        return
    inbound = [m for m in msgs.get("messages", []) if m.get("direction") == "inbound"]
    if not st.get("poll_started"):
        st["seen"] = [m["sid"] for m in inbound]
        st["poll_started"] = now().isoformat(timespec="seconds")
        jsave(STATE_FILE, st)
        print(f"poll bootstrap: {len(inbound)} older inbound texts marked seen, not answered")
        log("poll_bootstrap", n=len(inbound))
        return
    seen = set(st["seen"])
    new = [m for m in inbound if m["sid"] not in seen]
    new.sort(key=lambda m: email.utils.parsedate_to_datetime(m["date_created"]))
    for m in new:
        st = load_state()
        st["seen"] = (st["seen"] + [m["sid"]])[-500:]   # mark first so a crash never answers twice
        jsave(STATE_FILE, st)
        who = who_is(m.get("from"))
        body = (m.get("body") or "").strip()
        age = dt.datetime.now(dt.timezone.utc) - email.utils.parsedate_to_datetime(m["date_created"])
        if who is None:
            log("ignored_unknown_sender", sid=m["sid"])
            continue
        if age > dt.timedelta(minutes=30):
            log("ignored_old", who=who, sid=m["sid"], body=body)
            continue
        if test_mode() and who != C.ADMIN:
            log("ignored_test_mode", who=who, sid=m["sid"], body=body)
            continue
        if not body or body.upper() in ("STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT",
                                        "START", "YES", "UNSTOP", "HELP", "INFO", "JOIN"):
            log("ignored_keyword", who=who, body=body)   # Twilio answers these itself
            continue
        print(f"IN from {who}: {body!r}")
        print(f"REPLY: {handle(who, body)}")


def cmd_selftest(dry):
    tests = ["what does tomorrow look like", "remind me in 3 min to test"]
    for t in tests:
        print(f"> {t}")
        r = handle(C.ADMIN, t, dry=dry, hist_key="selftest")
        print(f"< {r}\n")
    print(f"{C.name(C.ADMIN)}'s pending reminders now: {reminders_for(C.ADMIN)}")
    print("DRY RUN: no texts sent (reminders were really set, for the admin)." if dry else "Replies sent to the admin.")


def cmd_twilio_setup():
    pn = tw("GET", "/IncomingPhoneNumbers.json", query={"PhoneNumber": E["TWILIO_FROM"]}).get("incoming_phone_numbers", [])
    if not pn:
        sys.exit(f"number {E['TWILIO_FROM']} not found on the account")
    p = pn[0]
    print(f"number {p['phone_number']} sid={p['sid']} sms_url={p.get('sms_url')!r} "
          f"sms_fallback_url={p.get('sms_fallback_url')!r} sms_application_sid={p.get('sms_application_sid')!r}")
    if p.get("sms_url"):
        tw("POST", f"/IncomingPhoneNumbers/{p['sid']}.json", {"SmsUrl": ""})
        p = tw("GET", f"/IncomingPhoneNumbers/{p['sid']}.json")
        print(f"after: sms_url={p.get('sms_url')!r}")
        log("twilio_setup", sms_url_cleared=True, now=p.get("sms_url"))
    else:
        print("sms_url already empty: no change")
    # read-only: a Messaging Service (needed for A2P) can override inbound handling
    try:
        for s in tw("GET", "https://messaging.twilio.com/v1/Services", query={"PageSize": 20}).get("services", []):
            nums = tw("GET", f"https://messaging.twilio.com/v1/Services/{s['sid']}/PhoneNumbers").get("phone_numbers", [])
            if any(n.get("phone_number") == E["TWILIO_FROM"] for n in nums):
                print(f"messaging service {s['sid']} ({s.get('friendly_name')}): "
                      f"use_inbound_webhook_on_number={s.get('use_inbound_webhook_on_number')} "
                      f"inbound_request_url={s.get('inbound_request_url')!r}")
    except Exception as e:
        print(f"messaging service check failed (read-only): {e}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    lock = open(os.path.join(HOME, ".lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    dry = "--dry-run" in a
    if a[0] == "evening" and "--scheduled" in a:
        cmd_evening_scheduled()
    elif a[0] == "evening":
        cmd_evening(dry)
    elif a[0] == "poll":
        cmd_poll()
    elif a[0] == "welcome":
        cmd_welcome(a[a.index("--to") + 1] if "--to" in a else "")
    elif a[0] == "card":
        open(os.path.join(HOME, "jarvis.vcf"), "wb").write(vcard())
        print(f"wrote {os.path.join(HOME, 'jarvis.vcf')}: host it at a public URL and put that in contact_card_url")
    elif a[0] == "selftest":
        cmd_selftest(dry)
    elif a[0] == "twilio-setup":
        cmd_twilio_setup()
    else:
        sys.exit(__doc__)
