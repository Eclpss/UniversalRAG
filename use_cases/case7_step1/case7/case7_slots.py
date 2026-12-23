"""Free-slot calculation. Pure logic (no Flask / Neo4j / network), so it can be tested alone.

Input  : the events n8n read from Google Calendar (Google's own event format),
         a date range, and the working-hours settings from config.
Output : the free slots, each exactly `slot_minutes` long, aligned to the start of
         the working day (08:00, 09:00, ... for 60-minute slots).

A slot is free when it overlaps no busy event. Rules:
  * every event is busy, timed or all-day (all-day = the whole day, end date exclusive)
  * cancelled events are ignored
  * events Google marks as "free" (transparency = transparent) are ignored by default
  * only configured working days are offered, and nothing in the past
"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MAX_DAYS = 62


def _hhmm(s):
    h, m = str(s).strip().split(":")
    return time(int(h), int(m))


def _parse_dt(s, zone):
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    d = datetime.fromisoformat(s)
    return d.astimezone(zone) if d.tzinfo else d.replace(tzinfo=zone)


def busy_intervals(events, zone, ignore_free=True):
    """Returns (sorted list of (start, end) tz-aware datetimes, number of events skipped)."""
    out, skipped = [], 0
    for ev in events or []:
        if not isinstance(ev, dict) or not ev.get("start"):
            continue  # empty item (e.g. n8n output for an empty calendar)
        if ev.get("status") == "cancelled":
            continue
        if ignore_free and ev.get("transparency") == "transparent":
            continue
        st, en = ev.get("start") or {}, ev.get("end") or {}
        try:
            if st.get("dateTime") and en.get("dateTime"):
                s, e = _parse_dt(st["dateTime"], zone), _parse_dt(en["dateTime"], zone)
            elif st.get("date"):
                s = datetime.combine(date.fromisoformat(st["date"]), time(0, 0), tzinfo=zone)
                e = datetime.combine(date.fromisoformat(en.get("date") or st["date"]),
                                     time(0, 0), tzinfo=zone)
                if e <= s:  # all-day end is exclusive; tolerate end == start
                    e = s + timedelta(days=1)
            else:
                raise ValueError("no usable start/end")
        except (ValueError, TypeError, AttributeError):
            skipped += 1
            continue
        if e > s:
            out.append((s, e))
    return sorted(out), skipped


def free_slots(events, start_day, end_day, tz_name, workday_start, workday_end,
               slot_minutes, workdays=(1, 2, 3, 4, 5), ignore_free=True, now=None):
    """Free slots for start_day <= day < end_day. Returns (slots, skipped_events)."""
    if slot_minutes <= 0:
        raise ValueError("slot_minutes must be positive")
    if end_day <= start_day:
        raise ValueError("end must be after start")
    if (end_day - start_day).days > MAX_DAYS:
        raise ValueError(f"range is longer than {MAX_DAYS} days")

    zone = ZoneInfo(tz_name)
    busy, skipped = busy_intervals(events, zone, ignore_free)
    ws, we = _hhmm(workday_start), _hhmm(workday_end)
    step = timedelta(minutes=slot_minutes)

    slots, day = [], start_day
    while day < end_day:
        if day.isoweekday() in workdays:
            cur = datetime.combine(day, ws, tzinfo=zone)
            limit = datetime.combine(day, we, tzinfo=zone)
            while cur + step <= limit:
                nxt = cur + step
                in_past = now is not None and cur < now
                clash = any(s < nxt and cur < e for s, e in busy)
                if not in_past and not clash:
                    slots.append({"date": day.isoformat(), "start": cur.isoformat(),
                                  "end": nxt.isoformat(),
                                  "label": f"{day.isoformat()} {cur:%H:%M}-{nxt:%H:%M}"})
                cur = nxt
        day += timedelta(days=1)
    return slots, skipped


def group_by_day(slots):
    out = {}
    for s in slots:
        out.setdefault(s["date"], []).append(f"{s['label'].split(' ', 1)[1]}")
    return out