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
from datetime import datetime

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


def _load(store, nid):
    neg = store.get(str(nid or "").strip())
    if not neg:
        raise UnknownNegotiation(f"unknown negotiation '{nid}'")
    return neg


# ---------------------------------------------------------------- starting
def start(store, cfg, *, initiator, user, provider, service, wishes=None, window=None):
    """initiator = 'user' (the user asked) or 'provider' (the provider reaches out first).
    wishes = the user's allowed time windows, ISO ranges (what the user chose to share; empty = any).
    window = {"start": "2026-11-23", "end": "2026-11-30"}: the days both sides look at (end is exclusive)."""
    if initiator not in ("user", "provider"):
        raise ValueError("initiator must be 'user' or 'provider'")
    neg = {
        "negotiation_id": secrets.token_hex(3), "initiator": initiator, "status": "OPEN", "round": 0,
        "max_rounds": int(cfg.get("negotiation_max_rounds") or MAX_ROUNDS_DEFAULT),
        "user": {"id": user["id"], "name": user["name"], "calendar_id": user["calendar_id"]},
        "provider": {"id": provider["id"], "name": provider["name"], "calendar_id": provider["calendar_id"]},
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
             "description": L.render(L.need(cfg, "calendar_description_NEGOTIATION"), id=neg["negotiation_id"]),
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
             "description": L.render(L.need(cfg, "calendar_description_NEGOTIATION"), id=neg["negotiation_id"]),
             "all_day": "no", "start": slot["start"], "end": slot["end"]}
    return _msg(neg, "DONE", slot=slot, calendar_events=[event])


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