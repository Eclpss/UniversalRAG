"""The user's personal assistant: "next week I want to go to the salon and the doctor".

Pure logic (no Flask / Neo4j / network). The flow, with n8n doing all calendar reading/writing:
  plan   : the LLM splits the sentence into requests (one per service); each service is matched to a
           provider (people.csv aliases); the service returns which calendars n8n must read
  (n8n)  : reads the user's calendar and every provider's calendar (the Provider workflow, once each)
  finish : for every request, the candidate slots are the provider's free slots that ALSO fit the user's
           own calendar and the user's wishes; then one slot per request is picked so that NOTHING
           overlaps; booked directly on the provider's calendar and on the user's own calendar.
"""
from datetime import datetime, time, timedelta

import case7_booking as B
import case7_logic as L

MAX_SERVICES_DEFAULT = 4
_RANGE_SCHEMA = {"type": "array", "items": {
    "type": "object",
    "properties": {"date": {"type": "string"}, "weekday": {"type": "string"},
                   "start_time": {"type": "string"}, "end_time": {"type": "string"}},
    "required": ["date", "weekday", "start_time", "end_time"]}}


def clean_details(raw, service="", max_chars=None):
    """The model's optional short note about ONE service ("model undercut"). Code keeps it short and plain: one line,
    no longer than details_max_chars, and never just the service name again."""
    text = " ".join(str(raw or "").split())
    limit = int(max_chars or 120)
    if text.lower() == str(service or "").strip().lower():
        return ""
    return text[:limit].rstrip()


def build_schema():
    return {
        "type": "object",
        "properties": {
            "requests": {"type": "array", "items": {
                "type": "object",
                "properties": {"service": {"type": "string"}, "details": {"type": "string"}, "ranges": _RANGE_SCHEMA},
                "required": ["service", "ranges"]}},
            "ranges": _RANGE_SCHEMA,
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["requests", "ranges", "confidence"],
    }


def render_prompt(template, now, tz_name, message):
    return B.render_prompt(template, now, tz_name, message)


def to_ranges(raw_ranges, tz, ws, we, now, corrections=None):
    """LLM date/time ranges -> (good ISO ranges that are still in the future, bad ranges).
    Dates are checked against the weekday the model named; fixes are listed in `corrections`."""
    good, bad = L.parse_ranges(B.fill_open_times(raw_ranges, ws, we, corrections), tz, "AVAILABLE", ws, we)
    return B.keep_future(good, now), bad


# ---------------------------------------------------------------- time arithmetic
def _dt(x):
    return datetime.fromisoformat(x)


def merge_free(slots):
    """Free slots -> merged (start, end) intervals (back-to-back slots become one interval)."""
    out = []
    for s in sorted(slots, key=lambda x: _dt(x["start"])):
        a, b = _dt(s["start"]), _dt(s["end"])
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def covered(slot, merged):
    a, b = _dt(slot["start"]), _dt(slot["end"])
    return any(x <= a and b <= y for x, y in merged)


def inside_any(slot, ranges):
    if not ranges:
        return True
    a, b = _dt(slot["start"]), _dt(slot["end"])
    return any(_dt(r["start"]) <= a and b <= _dt(r["end"]) for r in ranges)


def overlaps(s1, s2):
    return _dt(s1["start"]) < _dt(s2["end"]) and _dt(s2["start"]) < _dt(s1["end"])


# ---------------------------------------------------------------- scheduling
def schedule(candidates, budget=200_000):
    """candidates: one list of slots per request (earliest first).
    Returns (assignment {request index: slot}, indexes of requests that could not be placed).
    Books as many requests as possible, never two overlapping slots, and prefers early times.
    Depth-first search, so a request with only one possible slot gets it even if listed second."""
    n = len(candidates)
    order = sorted(range(n), key=lambda i: (len(candidates[i]), i))  # most constrained first
    best = {}

    def search(pos, chosen, steps):
        nonlocal best
        if len(chosen) > len(best):
            best = dict(chosen)
        if pos == len(order) or len(best) == n or steps[0] > budget:
            return
        i = order[pos]
        for slot in candidates[i]:
            steps[0] += 1
            if all(not overlaps(slot, other) for other in chosen.values()):
                chosen[i] = slot
                search(pos + 1, chosen, steps)
                del chosen[i]
                if len(best) == n:
                    return
        search(pos + 1, chosen, steps)  # or leave this request unplaced

    search(0, {}, [0])
    return best, [i for i in range(n) if i not in best]


def candidates_for(request, provider_slots, user_free, wishes):
    """Provider slots that fit this request's wishes AND the user's own calendar."""
    merged = merge_free(user_free)
    ranges = request.get("ranges") or wishes
    return [s for s in sorted(provider_slots, key=lambda x: _dt(x["start"]))
            if inside_any(s, ranges) and covered(s, merged)]


# ---------------------------------------------------------------- events and text
def build_events(cfg, user, request, slot, session_id):
    """Two writes per booking: on the provider's calendar and on the user's own calendar."""
    desc = L.render(L.need(cfg, "calendar_description_ASSISTANT"), user=user["name"], session=session_id[:8])
    return [
        {"calendar_id": request["calendar_id"],
         "summary": L.render(L.need(cfg, "calendar_summary_BOOKING"), service=request["service"]),
         "description": desc, "all_day": "no", "start": slot["start"], "end": slot["end"]},
        {"calendar_id": user["calendar_id"],
         "summary": L.render(L.need(cfg, "calendar_summary_ASSISTANT"),
                             service=request["service"], provider=request["provider_name"]),
         "description": desc, "all_day": "no", "start": slot["start"], "end": slot["end"]},
    ]


def build_output(cfg, lines, missing, unresolved):
    parts = []
    if lines:
        parts.append(L.need(cfg, "reply_assistant_header") + "\n\n" + "\n".join(lines))
    if missing:
        parts.append(L.render(L.need(cfg, "reply_assistant_missing"), services=", ".join(missing)))
    if unresolved:
        parts.append(L.render(L.need(cfg, "reply_assistant_unresolved"), services=", ".join(unresolved)))
    return "\n\n".join(parts)


def match_results(calendars, results):
    """Provider-workflow answers -> {ref: slots}. Uses `ref` when n8n passed it back,
    otherwise the order (n8n keeps item order). Raises ValueError if they can't be matched."""
    if not isinstance(results, list) or len(results) != len(calendars):
        raise ValueError(f"expected {len(calendars)} calendar answers, got "
                         f"{len(results) if isinstance(results, list) else 'none'}")
    out = {}
    for cal, res in zip(calendars, results):
        if not isinstance(res, dict) or not isinstance(res.get("slots"), list):
            raise ValueError("a calendar answer has no 'slots' list")
        out[res.get("ref") or cal["ref"]] = res["slots"]
    missing = [c["ref"] for c in calendars if c["ref"] not in out]
    if missing:
        raise ValueError(f"no answer for: {', '.join(missing)}")
    return out


def finish(cfg, session_id, plan, results):
    user, requests, calendars = plan["user"], plan["requests"], plan["calendars"]
    free = match_results(calendars, results)
    wishes = plan.get("ranges") or []
    cands = [candidates_for(r, free.get(r["provider_id"], []), free.get("user", []), wishes)
             for r in requests]
    chosen, unplaced = schedule(cands)

    events, lines, bookings = [], [], []
    for i in sorted(chosen):
        r, slot = requests[i], chosen[i]
        events += build_events(cfg, user, r, slot, session_id)
        lines.append(L.render(L.need(cfg, "reply_assistant_line"), service=r["service"],
                              provider=r["provider_name"], slot=slot["label"]))
        bookings.append({"service": r["service"], "provider_id": r["provider_id"], "slot": slot})
    missing = [requests[i]["service"] for i in unplaced]
    output = build_output(cfg, lines, missing, plan.get("unresolved") or [])
    return {"status": "ok", "booked": len(bookings), "bookings": bookings, "not_booked": missing,
            "calendar_events": events, "output": output}