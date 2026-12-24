"""Booking-request helpers (pure logic, no Flask / Neo4j / network).

A customer writes something like "mau potong rambut minggu depan, saya bisa Selasa dan Kamis".
  1. parse  : the LLM turns the text into the windows when the customer is free
  2. (n8n)  : asks the Provider workflow for the provider's free slots over that period
  3. match  : keep only the provider slots that fit completely inside the customer's windows
"""
import json
import re
from datetime import date, datetime, timedelta

import case7_logic as L

MAX_DAYS = 62


def build_schema():
    return {
        "type": "object",
        "properties": {
            "service": {"type": "string"},
            "ranges": {"type": "array", "items": {
                "type": "object",
                "properties": {"weekday": {"type": "string"},
                               "date": {"type": "string"},
                               "start_time": {"type": "string"},
                               "end_time": {"type": "string"}},
                "required": ["date", "weekday", "start_time", "end_time"]}},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["service", "ranges", "confidence"],
    }


def next_week_block(now):
    """The 7 days of NEXT week (Monday-Sunday after the current week), ready to copy from."""
    monday = (now - timedelta(days=now.weekday())).date() + timedelta(days=7)
    return "\n".join(f"{(monday + timedelta(days=i)).strftime('%A')} {(monday + timedelta(days=i)).isoformat()}"
                      for i in range(7))


def render_prompt(template, now, tz_name, message):
    values = {
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "weekday": now.strftime("%A"),
        "timezone": tz_name,
        "calendar": L.calendar_block(now, days=28),
        "next_week": next_week_block(now),
        "message": message,
    }
    out = template
    for k, v in values.items():
        out = out.replace("{{" + k + "}}", str(v))
    return out


_WEEKDAYS = {
    "monday": 0, "mon": 0, "senin": 0, "tuesday": 1, "tue": 1, "tues": 1, "selasa": 1,
    "wednesday": 2, "wed": 2, "rabu": 2, "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "kamis": 3,
    "friday": 4, "fri": 4, "jumat": 4, "jum'at": 4, "jumaat": 4, "saturday": 5, "sat": 5, "sabtu": 5,
    "sunday": 6, "sun": 6, "minggu": 6, "ahad": 6,
}


def fix_weekday(date_str, weekday_name):
    """The model names the weekday it means AND writes a date. If they disagree, trust the weekday (a model
    reads "Kamis" reliably, but its date arithmetic can slip by a day) and move the date to the closest day
    with that name (never more than 3 days away). Returns the date string to use."""
    wd = _WEEKDAYS.get(str(weekday_name or "").strip().lower().rstrip("."))
    try:
        d = date.fromisoformat(str(date_str or "").strip())
    except ValueError:
        return date_str
    if wd is None or d.weekday() == wd:
        return date_str
    return (d + timedelta(days=(wd - d.weekday() + 3) % 7 - 3)).isoformat()


def apply_weekday_fix(ranges, corrections=None):
    """Copy of the ranges with every date checked against its weekday name. Changes are listed in `corrections`."""
    out = []
    for r in ranges or []:
        if not isinstance(r, dict):
            continue
        r = dict(r)
        fixed = fix_weekday(r.get("date"), r.get("weekday"))
        if fixed != r.get("date"):
            if corrections is not None:
                corrections.append({"from": r.get("date"), "to": fixed, "weekday": r.get("weekday")})
            r["date"] = fixed
        out.append(r)
    return out


def apply_week_fix(ranges, message, now, phrases, corrections=None):
    """If the message says "next week" (phrases come from config: next_week_phrases), every date must lie in
    next week, Monday to Sunday after the current week. The model sometimes copies the right weekday from the
    wrong week (today is a Wednesday, the customer says "Rabu minggu depan", the model picks the Wednesday
    after next). Such a date is moved to the same weekday inside next week. Changes are listed in `corrections`."""
    text = str(message or "").lower()
    if not any(str(p).strip().lower() in text for p in phrases or [] if str(p).strip()):
        return [dict(r) for r in ranges or [] if isinstance(r, dict)]
    monday = (now - timedelta(days=now.weekday())).date() + timedelta(days=7)
    sunday = monday + timedelta(days=6)
    out = []
    for r in ranges or []:
        if not isinstance(r, dict):
            continue
        r = dict(r)
        try:
            d = date.fromisoformat(str(fix_weekday(r.get("date"), r.get("weekday")) or "").strip())
        except ValueError:
            out.append(r)
            continue
        if not (monday <= d <= sunday):
            fixed = monday + timedelta(days=d.weekday())
            if corrections is not None:
                corrections.append({"from": r.get("date"), "to": fixed.isoformat(), "weekday": r.get("weekday"),
                                    "reason": "next week"})
            r["date"] = fixed.isoformat()
        out.append(r)
    return out


def message_weekdays(message, names, followers):
    """Weekdays the CUSTOMER wrote, as numbers (0=Monday ... 6=Sunday), in the order written.
    `names` = {number: [words]} and `followers` = words that turn a day-name into something else, both from config.
    ("minggu" is Sunday AND "week": "minggu depan" / "minggu ini" is a week, so a name followed by a follower is skipped.)"""
    word_to_day = {str(w).strip().lower(): int(n) for n, ws in (names or {}).items() for w in ws if str(w).strip()}
    follow = {str(w).strip().lower() for w in followers or [] if str(w).strip()}
    tokens = re.findall(r"[\w']+", str(message or "").lower())
    found = []
    for i, t in enumerate(tokens):
        if t in word_to_day and not (i + 1 < len(tokens) and tokens[i + 1] in follow):
            if word_to_day[t] not in found:
                found.append(word_to_day[t])
    return found


def apply_named_weekdays(ranges, message, now, names, followers, phrases, corrections=None):
    """The words of the customer beat the model's weekday. If the message names weekdays, every range must be
    on one of them. One named day: a wrong range is moved to that day. Several named days: a wrong range is
    dropped (and if nothing is left, one range per named day is made). The week is next week when the message
    says so (phrases from config), else the next time that day comes. Hours are kept. No names in config or none
    in the message: nothing changes."""
    named = message_weekdays(message, names, followers)
    ranges = [dict(r) for r in ranges or [] if isinstance(r, dict)]
    if not named or not ranges:
        return ranges
    text = str(message or "").lower()
    next_week = any(str(p).strip().lower() in text for p in phrases or [] if str(p).strip())
    monday = (now - timedelta(days=now.weekday())).date() + timedelta(days=7)

    def where(wd):
        if next_week:
            return monday + timedelta(days=wd)
        today = now.date()
        return today + timedelta(days=(wd - today.weekday()) % 7)

    out, dropped = [], []
    for r in ranges:
        try:
            wd = date.fromisoformat(str(fix_weekday(r.get("date"), r.get("weekday")) or "").strip()).weekday()
        except ValueError:
            out.append(r)
            continue
        if wd in named:
            out.append(r)
        elif len(named) == 1:
            fixed = where(named[0]).isoformat()
            if corrections is not None:
                corrections.append({"from": r.get("date"), "to": fixed, "weekday": r.get("weekday"), "reason": "named in message"})
            r["date"] = fixed
            r["weekday"] = ""
            out.append(r)
        else:
            dropped.append(r)
            if corrections is not None:
                corrections.append({"from": r.get("date"), "to": None, "weekday": r.get("weekday"), "reason": "day not named in message"})
    if dropped and not out:
        out = [{"date": where(wd).isoformat(), "weekday": "", "start_time": "", "end_time": ""} for wd in named]
    return out


def fill_open_times(ranges, workday_start, workday_end, corrections=None):
    """'after 2pm' -> 14:00 until closing; 'before noon' -> opening until 12:00.
    Also checks each date against the weekday the model named (see fix_weekday)."""
    out = []
    for r in apply_weekday_fix(ranges, corrections):
        st = str(r.get("start_time") or "").strip()
        en = str(r.get("end_time") or "").strip()
        if st and not en:
            en = workday_end
        elif en and not st:
            st = workday_start
        out.append({"date": r.get("date"), "start_time": st, "end_time": en})
    return out


def keep_future(ranges, now):
    return [r for r in ranges if datetime.fromisoformat(r["end"]) > now]


def query_window(ranges):
    """Dates to ask the provider about: (first day, day after the last day, truncated?)."""
    first = min(datetime.fromisoformat(r["start"]) for r in ranges).date()
    last = max(datetime.fromisoformat(r["end"]) for r in ranges)
    end_day = (last - timedelta(seconds=1)).date() + timedelta(days=1)
    truncated = (end_day - first).days > MAX_DAYS
    if truncated:
        end_day = first + timedelta(days=MAX_DAYS)
    return first, end_day, truncated


def match_slots(slots, ranges):
    """Slots that lie completely inside at least one of the customer's ranges."""
    windows = [(datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])) for r in ranges]
    out = []
    for s in slots:
        a, b = datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"])
        if any(a >= ws and b <= we for ws, we in windows):
            out.append(s)
    return out


# ---------------------------------------------------------------- picking a slot
# The customer answers an offer with "3", "slot 3", "pilih 3", "nomor 3", "#3" ...
_PICK = re.compile(r"^\s*(?:pilih|slot|nomor|nomer|no|number|pick|choose|book)?\s*#?\s*(\d{1,3})\s*[.!]?\s*$", re.I)
_CANCEL_WORDS = {"batal", "batalkan", "cancel"}


def parse_pick(text):
    m = _PICK.match(text or "")
    return int(m.group(1)) if m else None


def is_cancel(text):
    return re.sub(r"[\s.!]+$", "", (text or "").strip().lower()) in _CANCEL_WORDS


class Neo4jOfferStore:
    """What the chat session was last offered, so "3" means something. One (:Offer) per session."""

    def __init__(self, session):
        self.s = session

    def save(self, sid, offer):
        self.s.run("""MERGE (o:Offer {session_id:$sid})
                      SET o.slots_json = $sl, o.service = $sv, o.calendar_id = $cal, o.updated = datetime()""",
                   sid=sid, sl=json.dumps(offer["slots"], ensure_ascii=False),
                   sv=offer["service"], cal=offer["calendar_id"])

    def get(self, sid):
        rec = self.s.run("""MATCH (o:Offer {session_id:$sid})
                            RETURN o.slots_json AS sl, o.service AS sv, o.calendar_id AS cal""", sid=sid).single()
        if not rec:
            return None
        return {"slots": json.loads(rec["sl"] or "[]"), "service": rec["sv"] or "",
                "calendar_id": rec["cal"] or ""}

    def clear(self, sid):
        self.s.run("MATCH (o:Offer {session_id:$sid}) DETACH DELETE o", sid=sid)


class MemoryOfferStore:
    """Same interface, for tests."""

    def __init__(self):
        self.rows = {}

    def save(self, sid, offer):
        self.rows[sid] = json.loads(json.dumps(offer))

    def get(self, sid):
        o = self.rows.get(sid)
        return json.loads(json.dumps(o)) if o else None

    def clear(self, sid):
        self.rows.pop(sid, None)


def ensure_schema(driver):
    try:
        with driver.session() as s:
            s.run("CREATE CONSTRAINT offer_session IF NOT EXISTS "
                  "FOR (o:Offer) REQUIRE o.session_id IS UNIQUE")
    except Exception as e:
        print(f"[case7] could not create Offer constraint: {e}")


def _clarify(reply, action):
    return {"status": "ok", "action": action, "needs_clarification": True, "reply": reply}


def resolve_pick(offers, cfg, session_id, text):
    """If the text answers an offer, return the response for /api/parse; otherwise None."""
    if is_cancel(text):
        offers.clear(session_id)
        return _clarify(L.need(cfg, "reply_pick_cancelled"), "cancel")
    n = parse_pick(text)
    if n is None:
        return None
    offer = offers.get(session_id)
    if not offer or not offer["slots"]:
        return _clarify(L.need(cfg, "reply_pick_no_offer"), "no_offer")
    slots = offer["slots"]
    if not 1 <= n <= len(slots):
        return _clarify(L.render(L.need(cfg, "reply_pick_invalid"), n=n, max=len(slots)), "invalid_pick")
    chosen = slots[n - 1]
    day = datetime.fromisoformat(chosen["start"]).date()
    return {"status": "ok", "action": "pick", "needs_clarification": False, "reply": "",
            "pick": n, "slot": chosen, "service": offer["service"],
            "calendar_id": offer["calendar_id"],
            "start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}


def numbered_text(cfg, slots):
    """Header, one bullet per day with globally numbered slots, footer."""
    by_day, n = {}, 0
    for s in slots:
        n += 1
        by_day.setdefault(s["date"], []).append(f"{n}) {s['label'].split(' ', 1)[1]}")
    lines = [f"- {d}: {', '.join(items)}" for d, items in by_day.items()]
    return (L.need(cfg, "reply_match_found") + "\n\n" + "\n".join(lines)
            + "\n\n" + L.need(cfg, "reply_match_footer"))


def slot_still_free(chosen, fresh_slots):
    a, b = datetime.fromisoformat(chosen["start"]), datetime.fromisoformat(chosen["end"])
    return any(datetime.fromisoformat(f["start"]) == a and datetime.fromisoformat(f["end"]) == b
               for f in fresh_slots)


def booking_event(cfg, service_name, calendar_id, chosen, session_id):
    """Same shape as the approval flow's calendar_events, so the same n8n nodes write it."""
    return {
        "calendar_id": calendar_id or L.need(cfg, "default_calendar_id"),
        "summary": L.render(L.need(cfg, "calendar_summary_BOOKING"), service=service_name),
        "description": L.render(L.need(cfg, "calendar_description_BOOKING"), session=session_id[:8]),
        "all_day": "no", "start": chosen["start"], "end": chosen["end"],
    }


def finish(offers, cfg, session_id, parse, slots):
    """After the provider's fresh free slots are known:
       action 'pick'  -> re-check the chosen slot is STILL free, then book it
       otherwise      -> keep the slots that fit the customer's windows and remember them as the offer"""
    service = parse.get("service") or ""
    if parse.get("action") == "pick":
        chosen = parse["slot"]
        offers.clear(session_id)  # one pick per offer, so a repeated "3" can never double-book
        if not slot_still_free(chosen, slots):
            return {"status": "ok", "booked": False, "calendar_events": [],
                    "output": L.need(cfg, "reply_slot_taken")}
        name = service or L.need(cfg, "default_service_name")
        event = booking_event(cfg, name, parse.get("calendar_id"), chosen, session_id)
        output = L.render(L.need(cfg, "reply_booked"), service=name, slot=chosen["label"])
        return {"status": "ok", "booked": True, "calendar_events": [event], "output": output}

    matched = match_slots(slots, parse.get("ranges") or [])
    if matched:
        offers.save(session_id, {"slots": matched, "service": service,
                                 "calendar_id": parse.get("calendar_id") or ""})
        output = numbered_text(cfg, matched)
    else:
        offers.clear(session_id)  # an old offer must not stay bookable after a failed search
        output = L.need(cfg, "reply_match_none")
    return {"status": "ok", "booked": False, "count": len(matched), "slots": matched,
            "calendar_events": [], "output": output}