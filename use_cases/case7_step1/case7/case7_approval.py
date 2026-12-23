"""Approval gate: the AI only PROPOSES schedule changes, a human approves them.

Flow (approval_mode = required):
  1. Sender says "gabisa 28 Okt"      -> Change(AWAITING_SENDER), bot asks "Balas YA".
  2. Sender replies YA                -> Change(AWAITING_APPROVAL), approver gets
                                         "Setujui? Balas YA <kode> / TIDAK <kode>".
  3. Approver replies "YA 4821"       -> Change(APPROVED) + calendar_events to write.
     Approver replies "TIDAK 4821"    -> Change(REJECTED), nothing is written.
With approval_mode = bypass, step 2 and 3 are skipped (the sender's YA is enough).

Reads are never gated. Only calendar WRITES go through here.
Everything user-facing and every setting comes from config (no hardcoding).
"""
import json
import re
import secrets
import uuid
from datetime import datetime, time, timedelta

import case7_logic as L

OPEN = ("AWAITING_SENDER", "AWAITING_APPROVAL")

YES_WORDS = {"ya", "iya", "y", "yes", "ok", "oke", "siap", "benar", "betul", "setuju", "approve"}
NO_WORDS = {"tidak", "ga", "gak", "nggak", "no", "tolak", "reject", "salah", "bukan"}
CANCEL_WORDS = {"batal", "batalkan", "cancel"}

# "YA 4821", "tidak #4821", "ok: 4821"
_DECISION = re.compile(r"^\s*([a-z]+)\s*[#:\-]?\s*(\d{4})\s*[.!]?\s*$", re.I)


# ---------------------------------------------------------------- parsing
def parse_decision(text):
    """Approver reply with a code. Returns (approve: bool, code) or None."""
    m = _DECISION.match(text or "")
    if not m:
        return None
    word, code = m.group(1).lower(), m.group(2)
    if word in YES_WORDS:
        return True, code
    if word in NO_WORDS:
        return False, code
    return None


def parse_simple(text):
    """Bare YA / TIDAK / BATAL from the sender. Returns 'CONFIRM', 'CANCEL' or None."""
    w = re.sub(r"[\s.!]+$", "", (text or "").strip().lower())
    if w in YES_WORDS:
        return "CONFIRM"
    if w in NO_WORDS or w in CANCEL_WORDS:
        return "CANCEL"
    return None


# ---------------------------------------------------------------- storage
class Neo4jStore:
    """Changes live as (:Change) nodes. Ranges are stored as a JSON string."""

    def __init__(self, session):
        self.s = session

    @staticmethod
    def _out(node):
        d = dict(node)
        d["ranges"] = json.loads(d.pop("ranges_json", "[]"))
        d.pop("created", None)
        d.pop("updated", None)
        return d

    def create(self, ch):
        props = {k: v for k, v in ch.items() if k != "ranges"}
        props["ranges_json"] = json.dumps(ch["ranges"], ensure_ascii=False)
        self.s.run("CREATE (c:Change) SET c = $p, c.created = datetime()", p=props)
        return dict(ch)

    def code_in_use(self, code):
        rec = self.s.run("MATCH (c:Change {code:$c}) WHERE c.status IN $open RETURN c LIMIT 1",
                         c=code, open=list(OPEN)).single()
        return rec is not None

    def get_open_by_code(self, code, statuses):
        rec = self.s.run("""MATCH (c:Change {code:$c}) WHERE c.status IN $st
                            RETURN c ORDER BY c.created DESC LIMIT 1""",
                         c=code, st=list(statuses)).single()
        return self._out(rec["c"]) if rec else None

    def latest_open(self, requester_id, statuses):
        rec = self.s.run("""MATCH (c:Change {requester_id:$r}) WHERE c.status IN $st
                            RETURN c ORDER BY c.created DESC LIMIT 1""",
                         r=requester_id, st=list(statuses)).single()
        return self._out(rec["c"]) if rec else None

    def update(self, change_id, **fields):
        self.s.run("MATCH (c:Change {change_id:$id}) SET c += $f, c.updated = datetime()",
                   id=change_id, f=fields)


class MemoryStore:
    """Same interface as Neo4jStore, for tests."""

    def __init__(self):
        self.rows = []

    def create(self, ch):
        self.rows.append(dict(ch))
        return dict(ch)

    def code_in_use(self, code):
        return any(c["code"] == code and c["status"] in OPEN for c in self.rows)

    def get_open_by_code(self, code, statuses):
        hits = [c for c in self.rows if c["code"] == code and c["status"] in statuses]
        return dict(hits[-1]) if hits else None

    def latest_open(self, requester_id, statuses):
        hits = [c for c in self.rows if c["requester_id"] == requester_id and c["status"] in statuses]
        return dict(hits[-1]) if hits else None

    def update(self, change_id, **fields):
        for c in self.rows:
            if c["change_id"] == change_id:
                c.update(fields)


def ensure_schema(driver):
    """Run once at startup. Harmless if it already exists."""
    try:
        with driver.session() as s:
            s.run("CREATE CONSTRAINT change_id IF NOT EXISTS "
                  "FOR (c:Change) REQUIRE c.change_id IS UNIQUE")
    except Exception as e:  # old Neo4j syntax etc. - the service still works without it
        print(f"[case7] could not create Change constraint: {e}")


# ---------------------------------------------------------------- helpers
def _mode(cfg):
    """Anything other than the exact word 'bypass' means approval is required (fail safe)."""
    return "bypass" if str(cfg.get("approval_mode", "required")).strip().lower() == "bypass" else "required"


def _msg(to, text):
    return {"to": to, "text": text}


def _new_code(store):
    for _ in range(30):
        code = str(secrets.randbelow(9000) + 1000)
        if not store.code_in_use(code):
            return code
    raise RuntimeError("could not allocate a free change code")


def _out(messages, events=None, intent=None, change_code=None):
    messages = [m for m in messages if m["text"]]
    out = {"messages": messages, "calendar_events": events or [],
           "reply": messages[0]["text"] if messages else ""}
    if intent:
        out["intent"] = intent
    if change_code:
        out["change_code"] = change_code
    return out


def ensure_outputs(result, phone):
    """Every response has `messages` and `calendar_events`, whatever path produced it."""
    if "messages" not in result:
        reply = result.get("reply") or ""
        result["messages"] = [_msg(phone, reply)] if reply else []
    result.setdefault("calendar_events", [])
    return result


def build_events(cfg, ch, lookup):
    """Calendar writes for an approved change. All-day ranges use date-only start/end
    (end = next day, exclusive, which is how Google Calendar wants all-day events)."""
    subject = lookup(ch["subject_id"]) or {}
    calendar_id = subject.get("calendar_id") or L.need(cfg, "default_calendar_id")
    summary_t = L.need(cfg, f"calendar_summary_{ch['type']}")
    desc_t = L.need(cfg, "calendar_description")
    events = []
    for r in ch["ranges"]:
        s, e = datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])
        all_day = s.time() == time(0, 0) and e - s == timedelta(days=1)
        events.append({
            "calendar_id": calendar_id,
            "summary": L.render(summary_t, who=ch["subject_name"]),
            "description": L.render(desc_t, requester=ch["requester_name"], code=ch["code"]),
            "all_day": "yes" if all_day else "no",
            "start": s.date().isoformat() if all_day else r["start"],
            "end": e.date().isoformat() if all_day else r["end"],
            "change_code": ch["code"],
        })
    return events


# ---------------------------------------------------------------- state machine
def create_pending(store, sender, phone, subject, result, message_id, cfg):
    # a newer request replaces one still waiting for the sender's YA
    old = store.latest_open(sender["id"], ("AWAITING_SENDER",))
    while old:
        store.update(old["change_id"], status="SUPERSEDED")
        old = store.latest_open(sender["id"], ("AWAITING_SENDER",))
    return store.create({
        "change_id": uuid.uuid4().hex, "code": _new_code(store),
        "type": result["intent"], "status": "AWAITING_SENDER",
        "requester_id": sender["id"], "requester_name": sender["name"],
        "requester_phone": phone,
        "subject_id": subject["id"], "subject_name": subject["name"],
        "ranges": result["ranges"], "source_message_id": message_id,
    })


def _approve(store, cfg, ch, lookup, decided_by):
    events = build_events(cfg, ch, lookup)  # build first: a config problem must not leave a half-approved change
    store.update(ch["change_id"], status="APPROVED", decided_by=decided_by or "bypass")
    return events


def _submit(store, cfg, ch, lookup):
    """The sender said YA. Either ask the approver, or (bypass) approve right away."""
    code = ch["code"]
    if _mode(cfg) == "bypass":
        events = _approve(store, cfg, ch, lookup, None)
        text = L.render(L.need(cfg, "reply_approved"), code=code)
        return _out([_msg(ch["requester_phone"], text)], events)

    approver = lookup(L.need(cfg, "approver_person_id"))
    if not approver or not approver.get("phone"):
        raise RuntimeError("approver_person_id in config.csv does not match a person with a phone in people.csv")
    store.update(ch["change_id"], status="AWAITING_APPROVAL", approver_id=approver["id"])
    to_requester = L.render(L.need(cfg, "reply_forwarded"), approver=approver["name"], code=code)
    to_approver = L.render(
        L.need(cfg, f"msg_approval_request_{ch['type']}"), code=code,
        requester=ch["requester_name"], who=ch["subject_name"],
        ranges=L.format_ranges(ch["ranges"]))
    return _out([_msg(ch["requester_phone"], to_requester), _msg(approver["phone"], to_approver)])


def handle_sender_reply(store, cfg, sender, phone, kind, lookup):
    """Sender sent a bare YA (CONFIRM) or TIDAK/BATAL (CANCEL)."""
    if kind == "CONFIRM":
        ch = store.latest_open(sender["id"], ("AWAITING_SENDER",))
        if not ch:
            return _out([_msg(phone, L.need(cfg, "reply_nothing_pending"))], intent=kind)
        out = _submit(store, cfg, ch, lookup)
        out.update(intent=kind, change_code=ch["code"])
        return out
    ch = store.latest_open(sender["id"], OPEN)
    if not ch:
        return _out([_msg(phone, L.need(cfg, "reply_nothing_pending"))], intent=kind)
    store.update(ch["change_id"], status="CANCELLED")
    return _out([_msg(phone, L.render(L.need(cfg, "reply_cancelled"), code=ch["code"]))],
                intent=kind, change_code=ch["code"])


def handle_decision(store, cfg, sender, phone, approve, code, lookup):
    """Approver replied 'YA 4821' / 'TIDAK 4821'."""
    if sender["id"] != L.need(cfg, "approver_person_id"):
        return _out([_msg(phone, L.need(cfg, "reply_not_approver"))], intent="DECISION")
    ch = store.get_open_by_code(code, ("AWAITING_APPROVAL",))
    if not ch:
        return _out([_msg(phone, L.render(L.need(cfg, "reply_bad_code"), code=code))], intent="DECISION")

    if approve:
        events = _approve(store, cfg, ch, lookup, sender["id"])
        to_requester = L.render(L.need(cfg, "reply_approved"), code=code)
        to_approver = L.render(L.need(cfg, "reply_decision_approved"), code=code)
    else:
        events = []
        store.update(ch["change_id"], status="REJECTED", decided_by=sender["id"])
        to_requester = L.render(L.need(cfg, "reply_rejected"), code=code)
        to_approver = L.render(L.need(cfg, "reply_decision_rejected"), code=code)

    msgs = [_msg(phone, to_approver)]
    if ch["requester_phone"] != phone:  # in testing the approver can be the requester
        msgs.append(_msg(ch["requester_phone"], to_requester))
    return _out(msgs, events, intent="DECISION", change_code=code)


def apply_intent(store, cfg, result, sender, phone, message_id, lookup):
    """Called after the LLM parse. Schedule intents become pending changes,
    CONFIRM/CANCEL act on the sender's open change. Anything else is unchanged."""
    if result.get("needs_human"):
        return result
    intent = result.get("intent")
    if intent in L.SCHEDULE_INTENTS:
        subject = L.pick_subject(sender, result["mentions"])
        ch = create_pending(store, sender, phone, subject, result, message_id, cfg)
        result["change_code"] = ch["code"]  # reply stays "Saya tangkap ... Balas YA jika benar."
    elif intent in ("CONFIRM", "CANCEL"):
        result.update(handle_sender_reply(store, cfg, sender, phone, intent, lookup))
    return result