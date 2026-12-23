"""Pure logic (no Neo4j / Flask / network) so it can be tested on its own."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

INTENTS = ["AVAILABLE", "UNAVAILABLE", "CONFIRM", "CANCEL",
           "RESCHEDULE", "QUESTION", "NOISE"]
SCHEDULE_INTENTS = ("AVAILABLE", "UNAVAILABLE")


class _Safe(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def need(cfg, key):
    if key not in cfg:
        raise RuntimeError(f"Config key '{key}' is missing. Update data/config.csv and run load_data.py")
    return cfg[key]


def render(template, **kw):
    return template.format_map(_Safe(kw))


def build_schema():
    return {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": INTENTS},
            "person_mentions": {"type": "array", "items": {"type": "string"}},
            "ranges": {"type": "array", "items": {
                "type": "object",
                "properties": {"date": {"type": "string"},
                               "start_time": {"type": "string"},
                               "end_time": {"type": "string"}},
                "required": ["date", "start_time", "end_time"]}},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["intent", "person_mentions", "ranges", "confidence"],
    }


def parse_ts(raw, tz_name):
    """WhatsApp sends epoch seconds; also accepts ISO; falls back to now."""
    zone = ZoneInfo(tz_name)
    s = str(raw or "").strip()
    try:
        if s.isdigit():
            return datetime.fromtimestamp(int(s), zone)
        if s:
            d = datetime.fromisoformat(s)
            return d.astimezone(zone) if d.tzinfo else d.replace(tzinfo=zone)
    except ValueError:
        pass
    return datetime.now(zone)


def calendar_block(now, days=21):
    return "\n".join(
        f"{(now + timedelta(days=i)).strftime('%A')} {(now + timedelta(days=i)).date().isoformat()}"
        for i in range(days))


def render_prompt(template, now, tz_name, sender, message):
    values = {
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "weekday": now.strftime("%A"),
        "timezone": tz_name,
        "calendar": calendar_block(now),
        "sender_name": sender["name"],
        "sender_role": sender["role"],
        "intents": ", ".join(INTENTS),
        "message": message,
    }
    out = template
    for k, v in values.items():
        out = out.replace("{{" + k + "}}", str(v))
    return out


def _hhmm(s):
    h, m = s.strip().split(":")
    return time(int(h), int(m))


def parse_ranges(ranges, tz_name, intent, workday_start, workday_end):
    """Turn the model's local dates/times into timezone-aware ISO ranges.
    Returns (good, bad). Anything odd goes to 'bad' for a human to look at."""
    zone = ZoneInfo(tz_name)
    good, bad = [], []
    for r in ranges or []:
        try:
            d = datetime.strptime((r.get("date") or "").strip(), "%Y-%m-%d").date()
            st = (r.get("start_time") or "").strip()
            en = (r.get("end_time") or "").strip()
            if bool(st) != bool(en):
                raise ValueError("only one of start_time/end_time given")
            if not st:  # no hours given
                if intent == "AVAILABLE":
                    st, en = workday_start, workday_end
                    s = datetime.combine(d, _hhmm(st), tzinfo=zone)
                    e = datetime.combine(d, _hhmm(en), tzinfo=zone)
                else:  # whole day
                    s = datetime.combine(d, time(0, 0), tzinfo=zone)
                    e = datetime.combine(d + timedelta(days=1), time(0, 0), tzinfo=zone)
            else:
                s = datetime.combine(d, _hhmm(st), tzinfo=zone)
                e = datetime.combine(d, _hhmm(en), tzinfo=zone)
            if e <= s:
                raise ValueError("end is not after start")
            good.append({"start": s.isoformat(), "end": e.isoformat()})
        except (ValueError, TypeError, AttributeError) as ex:
            bad.append({"raw": r, "error": str(ex)})
    return good, bad


def format_ranges(ranges):
    parts = []
    for r in ranges:
        s, e = datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])
        if s.time() == time(0, 0) and e - s == timedelta(days=1):
            parts.append(f"{s.date().isoformat()} (seharian)")
        else:
            parts.append(f"{s.date().isoformat()} {s:%H:%M}-{e:%H:%M}")
    return ", ".join(parts)


def decide_reasons(intent, confidence, threshold, mentions, good, bad, now):
    reasons = []
    if confidence < threshold:
        reasons.append("low_confidence")
    if bad:
        reasons.append("bad_range")
    if any(m["status"] == "ambiguous" for m in mentions):
        reasons.append("ambiguous_person")
    if any(m["status"] == "unresolved" for m in mentions):
        reasons.append("unresolved_person")
    if sum(m["status"] == "resolved" for m in mentions) > 1:
        reasons.append("multiple_people")
    if intent in SCHEDULE_INTENTS:
        if not good and not bad:
            reasons.append("no_range")
        if any(datetime.fromisoformat(r["end"]) < now for r in good):
            reasons.append("in_the_past")
    return reasons


def pick_subject(sender, mentions):
    resolved = [m for m in mentions if m["status"] == "resolved"]
    if len(resolved) == 1:
        return resolved[0]["candidates"][0]
    return sender


def build_reply(cfg, intent, reasons, mentions, good, sender):
    if intent == "NOISE" and "low_confidence" not in reasons:
        return ""
    amb = [m for m in mentions if m["status"] == "ambiguous"]
    if amb:
        return render(need(cfg, "reply_ambiguous_person"), mention=amb[0]["text"],
                      options=" / ".join(c["name"] for c in amb[0]["candidates"]))
    unres = [m for m in mentions if m["status"] == "unresolved"]
    if unres:
        return render(need(cfg, "reply_unresolved_person"),
                      names=", ".join(m["text"] for m in unres))
    if reasons:
        return render(need(cfg, "reply_low_confidence"))
    if intent in SCHEDULE_INTENTS:
        who = pick_subject(sender, mentions)["name"]
        return render(need(cfg, f"reply_parsed_{intent}"), who=who,
                      ranges=format_ranges(good))
    return render(need(cfg, "reply_not_ready"))
