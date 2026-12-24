"""Two agents agree on a time by exchanging short messages. Each side sees ONLY its own calendar.

    OFFER   provider -> user : "how about this slot?"            (the provider's own free slot)
    ACCEPT  user -> provider : "yes"          } decided by CODE against the user's own calendar,
    DECLINE user -> provider : "no" (busy)    } never by the language model
    CONFIRM provider -> user : "booked"       (after re-checking its own calendar once more)

Either side can start (user: REQUEST, provider: OFFER). The state of the conversation lives in a Negotiation
record (the agents' MEMORY), so they can never loop: a slot is offered at most once, and a round limit ends it.
The language model only does the understanding and the talking; calendar truth and the rules are code.
Pure logic: every function gets the caller's own free slots (n8n reads the calendar) and returns the message.
"""
import json
import secrets
from datetime import datetime, timedelta

import case7_assistant as AS
import case7_logic as L

MAX_ROUNDS_DEFAULT = 6
CLOSED = ("CONFIRMED", "FAILED", "CANCELLED")


def _dt(x):
    return datetime.fromisoformat(x)


class UnknownNegotiation(KeyError):
    """No such negotiation id (the service answers 404)."""


def norm_slot(s):
    """A slot always carries date + label, even if the caller only sent start and end."""
    a, b = _dt(s["start"]), _dt(s["end"])
    out = dict(s)
    out.setdefault("date", a.date().isoformat())
    out.setdefault("label", f"{a.date().isoformat()} {a:%H:%M}-{b:%H:%M}")
    return out


def same_slot(a, b):
    return _dt(a["start"]) == _dt(b["start"]) and _dt(a["end"]) == _dt(b["end"])


# ---------------------------------------------------------------- memory (state of a negotiation)
class MemoryNegotiationStore:
    def __init__(self):
        self.rows = {}

    def save(self, neg):
        self.rows[neg["negotiation_id"]] = json.loads(json.dumps(neg))

    def get(self, nid):
        n = self.rows.get(nid)
        return json.loads(json.dumps(n)) if n else None

    def recent(self, limit=10):
        return [json.loads(json.dumps(n)) for n in list(self.rows.values())[::-1][:limit]]


class Neo4jNegotiationStore:
    """One (:Negotiation) per conversation; the whole record is kept as JSON."""

    def __init__(self, session):
        self.s = session

    def save(self, neg):
        self.s.run("""MERGE (n:Negotiation {negotiation_id:$id})
                      SET n.data_json = $d, n.status = $st, n.updated = datetime()""",
                   id=neg["negotiation_id"], d=json.dumps(neg, ensure_ascii=False), st=neg["status"])

    def get(self, nid):
        rec = self.s.run("MATCH (n:Negotiation {negotiation_id:$id}) RETURN n.data_json AS d", id=nid).single()
        return json.loads(rec["d"]) if rec else None

    def recent(self, limit=10):
        rows = self.s.run("MATCH (n:Negotiation) RETURN n.data_json AS d ORDER BY n.updated DESC LIMIT $n", n=int(limit))
        return [json.loads(r["d"]) for r in rows]


def ensure_schema(driver):
    try:
        with driver.session() as s:
            s.run("CREATE CONSTRAINT negotiation_id IF NOT EXISTS "
                  "FOR (n:Negotiation) REQUIRE n.negotiation_id IS UNIQUE")
    except Exception as e:
        print(f"[case7] could not create Negotiation constraint: {e}")


def _msg(neg, type_, **kw):
    return {"type": type_, "negotiation_id": neg["negotiation_id"], "status": neg["status"],
            "round": neg["round"], **kw}


def _description(cfg, neg, side):
    """Calendar description of ONE side: the agreement line (with the negotiation id, which is how a cancel finds the
    event again) plus the notes meant for that side. What the starter wrote goes to the OTHER side only: the customer's
    wish to the provider, the provider's remark to the customer. The provider's standing note (people.csv) goes to the customer."""
    parts = [L.render(L.need(cfg, "calendar_description_NEGOTIATION"), id=neg["negotiation_id"])]
    details = neg.get("details") or ""
    if side == "provider" and neg["initiator"] == "user" and details:
        parts.append(L.render(L.need(cfg, "calendar_note_FROM_CUSTOMER"), user=neg["user"]["name"], note=details))
    if side == "user":
        for note in (neg["provider"].get("note") or "", details if neg["initiator"] == "provider" else ""):
            if note:
                parts.append(L.render(L.need(cfg, "calendar_note_FROM_PROVIDER"), provider=neg["provider"]["name"], note=note))
    return "\n".join(parts)


def _load(store, nid):
    neg = store.get(str(nid or "").strip())
    if not neg:
        raise UnknownNegotiation(f"unknown negotiation '{nid}'")
    return neg


# ---------------------------------------------------------------- starting
def start(store, cfg, *, initiator, user, provider, service, wishes=None, window=None, details="", replaces=""):
    """initiator = 'user' (the user asked) or 'provider' (the provider reaches out first).
    wishes = the user's allowed time windows, ISO ranges (what the user chose to share; empty = any).
    window = {"start": "2026-11-23", "end": "2026-11-30"}: the days both sides look at (end is exclusive).
    details = a short note from whoever started (the customer's wish, or the provider's remark). It reaches the OTHER side's
    calendar event only."""
    if initiator not in ("user", "provider"):
        raise ValueError("initiator must be 'user' or 'provider'")
    neg = {
        "negotiation_id": secrets.token_hex(3), "initiator": initiator, "status": "OPEN", "round": 0,
        "max_rounds": int(cfg.get("negotiation_max_rounds") or MAX_ROUNDS_DEFAULT),
        "user": {"id": user["id"], "name": user["name"], "calendar_id": user["calendar_id"]},
        "provider": {"id": provider["id"], "name": provider["name"], "calendar_id": provider["calendar_id"],
                     "note": str(provider.get("note") or "")},
        "details": str(details or ""), "replaces": str(replaces or ""),
        "service": service or "", "wishes": wishes or [], "window": window or {}, "offers": [], "confirmed_slot": None,
        "provider_event_written": False, "user_event_written": False,
    }
    store.save(neg)
    return _msg(neg, "STARTED", initiator=initiator, service=neg["service"], max_rounds=neg["max_rounds"], window=neg["window"])


# ---------------------------------------------------------------- provider side (sees only the provider's calendar)
def provider_offer(store, nid, provider_free_slots):
    neg = _load(store, nid)
    if neg["status"] in CLOSED:
        return _msg(neg, "CLOSED")
    if any(o["status"] == "pending" for o in neg["offers"]):
        return _msg(neg, "WAIT", slot=next(o["slot"] for o in neg["offers"] if o["status"] == "pending"))
    if neg["status"] == "ACCEPTED":
        return _msg(neg, "WAIT")  # an offer was accepted: confirm it instead of offering more
    if neg["round"] >= neg["max_rounds"]:
        neg["status"], neg["fail_reason"] = "FAILED", "max_rounds"
        store.save(neg)
        return _msg(neg, "GIVE_UP", reason="max_rounds")
    already = [o["slot"] for o in neg["offers"]]  # a slot is NEVER offered twice: this is what stops loops
    options = [norm_slot(s) for s in sorted(provider_free_slots, key=lambda x: _dt(x["start"]))
               if not any(same_slot(s, a) for a in already) and AS.inside_any(s, neg["wishes"])]
    if not options:
        neg["status"], neg["fail_reason"] = "FAILED", "no_slots"
        store.save(neg)
        return _msg(neg, "NO_SLOTS")
    neg["round"] += 1
    neg["offers"].append({"slot": options[0], "status": "pending", "round": neg["round"]})
    neg["status"] = "OFFERED"
    store.save(neg)
    return _msg(neg, "OFFER", slot=options[0])


def provider_confirm(store, cfg, nid, provider_free_slots_now):
    """The user accepted. Re-check the provider's own calendar one last time, then book it (provider event)."""
    neg = _load(store, nid)
    if neg["status"] == "CONFIRMED":  # agents retry; never write twice
        return _msg(neg, "CONFIRM", slot=neg["confirmed_slot"], calendar_events=[], already_confirmed=True)
    offer = next((o for o in neg["offers"] if o["status"] == "accepted"), None)
    if neg["status"] != "ACCEPTED" or not offer:
        return _msg(neg, "NOTHING_TO_CONFIRM")
    if not AS.covered(offer["slot"], AS.merge_free(provider_free_slots_now)):
        offer["status"], offer["reason"] = "declined", "taken"  # someone booked it meanwhile
        neg["status"] = "OPEN"
        store.save(neg)
        return _msg(neg, "CONFLICT", slot=offer["slot"])
    neg["status"], neg["confirmed_slot"], neg["provider_event_written"] = "CONFIRMED", offer["slot"], True
    store.save(neg)
    event = {"calendar_id": neg["provider"]["calendar_id"],
             "summary": L.render(L.need(cfg, "calendar_summary_BOOKING"), service=neg["service"] or "booking"),
             "description": _description(cfg, neg, "provider"),
             "all_day": "no", "start": offer["slot"]["start"], "end": offer["slot"]["end"]}
    return _msg(neg, "CONFIRM", slot=offer["slot"], calendar_events=[event])


# ---------------------------------------------------------------- user side (sees only the user's calendar)
def user_respond(store, nid, user_free_slots):
    """Auto-decline when the user already has something then. Decided by code; the reason sent back is only 'busy'."""
    neg = _load(store, nid)
    if neg["status"] in CLOSED:
        return _msg(neg, "CLOSED")
    offer = next((o for o in reversed(neg["offers"]) if o["status"] == "pending"), None)
    if not offer:
        return _msg(neg, "NOTHING_TO_ANSWER")
    if AS.covered(offer["slot"], AS.merge_free(user_free_slots)):
        offer["status"], neg["status"] = "accepted", "ACCEPTED"
        store.save(neg)
        return _msg(neg, "ACCEPT", slot=offer["slot"])
    offer["status"], offer["reason"] = "declined", "busy"
    neg["status"] = "OPEN"
    store.save(neg)
    return _msg(neg, "DECLINE", slot=offer["slot"], reason="busy")


def user_finalize(store, cfg, nid):
    """After CONFIRM: the user's own calendar event (written by the user's agent, never by the provider)."""
    neg = _load(store, nid)
    if neg["status"] != "CONFIRMED":
        return _msg(neg, "NOT_CONFIRMED", calendar_events=[])
    if neg["user_event_written"]:
        return _msg(neg, "DONE", slot=neg["confirmed_slot"], calendar_events=[], already_done=True)
    neg["user_event_written"] = True
    store.save(neg)
    slot = neg["confirmed_slot"]
    event = {"calendar_id": neg["user"]["calendar_id"],
             "summary": L.render(L.need(cfg, "calendar_summary_ASSISTANT"), service=neg["service"] or "booking",
                                 provider=neg["provider"]["name"]),
             "description": _description(cfg, neg, "user"),
             "all_day": "no", "start": slot["start"], "end": slot["end"]}
    return _msg(neg, "DONE", slot=slot, calendar_events=[event])


def reschedulable(store, old_id, user_id):
    """The CONFIRMED booking a user wants to move. Raises ValueError when it cannot be moved."""
    try:
        old = _load(store, str(old_id or "").strip())
    except UnknownNegotiation:
        raise ValueError("that booking does not exist")
    if old["user"]["id"] != str(user_id or "").strip():
        raise ValueError("that booking belongs to someone else")
    if old["status"] != "CONFIRMED":
        raise ValueError("that booking is not confirmed, so there is nothing to move")
    return old


def replace_old(store, cfg, nid):
    """Called once when a rescheduled booking is DONE. Only now is the OLD booking cancelled (never before: if the new
    time fails, the old one stays). Returns two messages for the notifier: the provider is told the customer cancelled,
    and the customer's own agent is told to remove the old event from the customer's own calendar."""
    neg = _load(store, nid)
    old_id = neg.get("replaces")
    if not old_id or neg.get("replaced_done"):
        return []
    neg["replaced_done"] = True
    store.save(neg)
    old = _load(store, old_id)
    if old["status"] != "CONFIRMED":
        return []
    old["status"], old["fail_reason"], old["cancelled_by"] = "CANCELLED", "rescheduled", "user"
    old["cancel_acted"] = {"user": False, "provider": False}
    store.save(old)
    common = dict(service=old["service"], slot=old["confirmed_slot"], remove_event=True, **_search(cfg, old))
    return [_msg(old, "CANCEL_BOOKING", side="user", by=old["user"]["name"], **common),
            _msg(old, "RESCHEDULED", side="user", by=old["user"]["name"], new_id=nid, **common)]


def _search(cfg, neg):
    """Where the agent looks for its own calendar event: the booked day plus a margin. `match` is what the event's
    description must contain, so only THIS booking can be deleted, never a neighbour."""
    slot = neg.get("confirmed_slot") or {}
    margin = timedelta(hours=float(cfg.get("cancel_search_margin_hours") or 24))
    return {"search_from": (_dt(slot["start"]) - margin).isoformat(), "search_to": (_dt(slot["end"]) + margin).isoformat(),
            "match": neg["negotiation_id"]}


def cancel_booking(store, cfg, nid, by_id):
    """EITHER side cancels a booking. The same call is made by the other side's agent when it is told ("please remove it"),
    so it is idempotent: the first call cancels, later calls only report what to delete from THAT agent's own calendar.
    Returns remove_event (true: delete your own calendar event now) with search_from / search_to / match."""
    neg = _load(store, nid)
    by_id = str(by_id or "").strip()
    side = "user" if by_id == neg["user"]["id"] else "provider" if by_id == neg["provider"]["id"] else None
    if side is None:
        raise ValueError("agent_id is not part of this negotiation")
    other = "provider" if side == "user" else "user"
    if neg["status"] == "CONFIRMED":
        neg["status"], neg["fail_reason"], neg["cancelled_by"] = "CANCELLED", "booking cancelled", side
        neg["cancel_acted"] = {side: True, other: False}
        store.save(neg)
        return _msg(neg, "CANCEL_BOOKING", side=side, by=neg[side]["name"], service=neg["service"],
                    slot=neg["confirmed_slot"], remove_event=True, **_search(cfg, neg))
    if neg["status"] == "CANCELLED" and neg.get("cancelled_by"):
        acted = neg.setdefault("cancel_acted", {})
        first = not acted.get(side)
        acted[side] = True
        store.save(neg)
        return _msg(neg, "REMOVED", side=side, by=neg[neg["cancelled_by"]]["name"], service=neg["service"],
                    slot=neg["confirmed_slot"], remove_event=True, already_removed=not first, **_search(cfg, neg))
    if neg["status"] in ("OPEN", "ACCEPTED"):  # not booked yet: nothing is in any calendar
        neg["status"], neg["fail_reason"] = "CANCELLED", "cancelled"
        store.save(neg)
        return _msg(neg, "CANCELLED", side=side, remove_event=False)
    return _msg(neg, "NO_BOOKING", remove_event=False)


def bookings(store, cfg, person_id, now):
    """The upcoming confirmed bookings of one person, as user or as provider, soonest first (so an agent can find the id)."""
    pid = str(person_id or "").strip()
    if not pid:
        raise ValueError("agent_id is required")
    out = []
    for neg in store.recent(int(cfg.get("bookings_scan_limit") or 200)):
        if neg["status"] != "CONFIRMED" or pid not in (neg["user"]["id"], neg["provider"]["id"]):
            continue
        slot = neg["confirmed_slot"]
        if _dt(slot["end"]) < now:
            continue
        other = neg["provider"] if pid == neg["user"]["id"] else neg["user"]
        out.append({"negotiation_id": neg["negotiation_id"], "service": neg["service"], "with": other["name"],
                    "weekday": _dt(slot["start"]).strftime("%A"), "slot": norm_slot(slot)["label"], "start": slot["start"]})
    out.sort(key=lambda b: b["start"])
    return {"type": "BOOKINGS", "agent_id": pid, "count": len(out), "bookings": out}


def cancel(store, nid):
    neg = _load(store, nid)
    if neg["status"] not in CLOSED:
        neg["status"], neg["fail_reason"] = "CANCELLED", "cancelled"
        store.save(neg)
    return _msg(neg, "CANCELLED")


def state(store, nid):
    """What an agent remembers about this conversation (for its memory / for debugging)."""
    neg = _load(store, nid)
    return {"negotiation_id": nid, "status": neg["status"], "round": neg["round"], "max_rounds": neg["max_rounds"],
            "initiator": neg["initiator"], "service": neg["service"], "window": neg["window"], "confirmed_slot": neg["confirmed_slot"],
            "history": [{"round": o["round"], "slot": norm_slot(o["slot"])["label"], "result": o["status"], "reason": o.get("reason")}
                        for o in neg["offers"]]}