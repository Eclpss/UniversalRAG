"""Postman between the agents: after each negotiation step the service delivers the message to the OTHER
agent's inbox (an n8n webhook), so nobody copies negotiation ids by hand. The id travels inside the message.

  REQUEST  user     -> provider   (the user's agent started a negotiation)
  OFFER    provider -> user       ACCEPT / DECLINE / CONFLICT -> provider      CONFIRM -> user

Everything comes from config.csv: the inbox address (`agent_inbox_url`, with {person_id}) and every text
(`notify_text_<TYPE>`). A missing `agent_inbox_url` switches delivery off; delivery never breaks a negotiation
(a failed delivery is only printed). Loops are impossible: the engine never repeats a slot and stops at max rounds."""
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import case7_logic as L
import case7_negotiation as NG

ASYNC = True  # tests set this to False
OPEN_STORE = None  # set by the service: a function returning a context manager that yields a negotiation store
WATCHED = {"STARTED", "OFFER", "ACCEPT", "DECLINE", "CONFLICT", "CONFIRM", "CANCEL_BOOKING", "RESCHEDULED"}  # messages that must lead to a reply


def configure(open_store):
    global OPEN_STORE
    OPEN_STORE = open_store


def _schedule(fn, seconds):
    t = threading.Timer(seconds, fn)
    t.daemon = True
    t.start()

# message type -> (who receives it, config key of the text)
ROUTES = {"STARTED": ("provider", "REQUEST"), "OFFER": ("user", "OFFER"), "ACCEPT": ("provider", "ACCEPT"),
          "DECLINE": ("provider", "DECLINE"), "CONFLICT": ("provider", "CONFLICT"), "CONFIRM": ("user", "CONFIRM"),
          "NO_SLOTS": ("user", "GIVE_UP"), "GIVE_UP": ("user", "GIVE_UP")}


def _vars(neg, msg, side=None):
    slot = msg.get("slot")
    return dict(id=neg["negotiation_id"], user=neg["user"]["name"], provider=neg["provider"]["name"],
                service=neg.get("service") or "", slot=NG.norm_slot(slot)["label"] if slot else "",
                by=msg.get("by", ""), who=neg[side]["name"] if side else "")


def build(cfg, msg, neg):
    """-> (inbox url, payload) or None when this message is not delivered."""
    t = msg.get("type")
    if (t not in ROUTES and t not in ("CANCEL_BOOKING", "RESCHEDULED")) or not cfg.get("agent_inbox_url"):
        return None
    if t == "CONFIRM" and msg.get("already_confirmed"):
        return None  # a retry, nothing new
    if t == "CANCEL_BOOKING":  # told to the OTHER side than the one that cancelled
        side, key = ("provider" if msg.get("side") == "user" else "user"), "CANCEL_BOOKING"
    elif t == "RESCHEDULED":  # told to the customer's OWN agent: remove the old event from your own calendar
        side, key = "user", "RESCHEDULED"
    else:
        side, key = ROUTES[t]
    if t == "STARTED" and msg.get("initiator") != "user":
        key = "PROVIDER_START"  # the provider began: its own agent is told to make the first offer
    template = cfg.get(f"notify_text_{key}")
    if not template:
        return None
    target = neg[side]
    text = L.render(template, **_vars(neg, msg, side))
    url = L.render(cfg["agent_inbox_url"], person_id=target["id"])
    return url, {"to": target["id"], "side": side, "negotiation_id": neg["negotiation_id"], "type": t, "text": text}


def entry(cfg, msg, neg):
    """One line of the transcript, or None. Texts come from config (notify_text_*, transcript_text_DONE)."""
    t = msg.get("type")
    if t == "DONE" and not msg.get("already_done"):
        side, key, other = "user", "transcript_text_DONE", None
    elif t == "STARTED" and msg.get("initiator") != "user":
        side, key, other = "provider", "transcript_text_PROVIDER_START", "user"
    elif t == "CANCEL_BOOKING":
        side, key, other = msg["side"], "transcript_text_CANCEL_BOOKING", ("provider" if msg["side"] == "user" else "user")
    elif t == "RESCHEDULED":
        side, key, other = "user", "transcript_text_RESCHEDULED", None
    elif t == "REMOVED" and not msg.get("already_removed"):
        side, key, other = msg["side"], "transcript_text_REMOVED", None
    elif t in ROUTES and not (t == "CONFIRM" and msg.get("already_confirmed")):
        to, k = ROUTES[t]
        side, key, other = ("provider" if to == "user" else "user"), f"notify_text_{k}", to
    else:
        return None
    template = cfg.get(key)
    if not template:
        return None
    text = L.render(template, **_vars(neg, msg, side))
    tz = cfg.get("timezone")
    now = datetime.now(ZoneInfo(tz)) if tz else datetime.now()
    return {"at": now.isoformat(timespec="seconds"), "type": t, "side": side,
            "from": neg[side]["name"], "to": neg[other]["name"] if other else None, "text": text}


def record(store, cfg, msg):
    """Append the message to the negotiation's transcript (kept in Neo4j with the negotiation)."""
    try:
        neg = store.get(msg.get("negotiation_id")) if isinstance(msg, dict) and msg.get("negotiation_id") else None
        e = entry(cfg, msg, neg) if neg else None
        if e:
            neg.setdefault("log", []).append(e)
            store.save(neg)
    except Exception as ex:
        print(f"[case7] transcript skipped: {ex}")


def _post(url, payload, timeout):
    try:
        r = requests.post(url, json=payload, timeout=timeout)
        if r.status_code >= 400:
            print(f"[case7] inbox {url} answered {r.status_code}")
    except Exception as e:  # n8n down / workflow not published: the negotiation itself is unaffected
        print(f"[case7] could not deliver to {url}: {e}")


def after(store, cfg, msg):
    """Call with every engine result. Safe to call with any message."""
    record(store, cfg, msg)
    try:
        neg = store.get(msg.get("negotiation_id")) if isinstance(msg, dict) and msg.get("negotiation_id") else None
        job = build(cfg, msg, neg) if neg else None
        if not job:
            return
        timeout = float(cfg.get("notify_timeout_seconds") or 5)
        if ASYNC:
            threading.Thread(target=_post, args=(*job, timeout), daemon=True).start()
        else:
            _post(*job, timeout)
        _watch(cfg, msg["type"], neg, *job, timeout, attempt=0)
    except Exception as e:
        print(f"[case7] notify skipped: {e}")


# ---------------------------------------------------------------- watchdog: a message nobody answered is sent again
def _log(store, cfg, neg, key, **kw):
    """Add a system line to the transcript; returns the new transcript length."""
    template = cfg.get(f"transcript_text_{key}")
    if template:
        tz = cfg.get("timezone")
        now = datetime.now(ZoneInfo(tz)) if tz else datetime.now()
        neg.setdefault("log", []).append({"at": now.isoformat(timespec="seconds"), "type": key, "side": "system",
                                          "from": "system", "to": None,
                                          "text": L.render(template, id=neg["negotiation_id"], **kw)})
        store.save(neg)
    return len(neg.get("log", []))


def _watch(cfg, mtype, neg, url, payload, timeout, attempt):
    """After delivering, check later whether the negotiation moved. If not, deliver the message again
    (the engine ignores duplicates, so a retry is safe). Needs notify_retry_after_seconds in config."""
    delay = float(cfg.get("notify_retry_after_seconds") or 0)
    if OPEN_STORE is None or delay <= 0 or mtype not in WATCHED:
        return
    snap = len(neg.get("log", []))
    _schedule(lambda: _check(cfg, url, payload, timeout, snap, attempt), delay)


def _check(cfg, url, payload, timeout, snap, attempt):
    try:
        nid = payload["negotiation_id"]
        with OPEN_STORE() as store:
            neg = store.get(nid)
            if payload.get("type") in ("CANCEL_BOOKING", "RESCHEDULED"):  # done when THAT agent has removed its own calendar event
                if not neg or (neg.get("cancel_acted") or {}).get(payload.get("side")):
                    return
            elif (not neg or neg["status"] in ("FAILED", "CANCELLED") or neg.get("user_event_written")
                    or len(neg.get("log", [])) > snap):
                return  # it moved on (or ended): nothing to do
            max_retries = int(cfg.get("notify_max_retries") or 0)
            if attempt >= max_retries:
                _log(store, cfg, neg, "STALLED", n=attempt)
                return
            snap = _log(store, cfg, neg, "RETRY", n=attempt + 1, seconds=cfg.get("notify_retry_after_seconds"))
            snap = snap if snap else len(neg.get("log", []))
        template = cfg.get("notify_retry_text")
        text = L.render(template, text=payload["text"]) if template else payload["text"]
        _post(url, {**payload, "text": text, "retry": attempt + 1}, timeout)
        _schedule(lambda: _check(cfg, url, payload, timeout, snap, attempt + 1), float(cfg["notify_retry_after_seconds"]))
    except Exception as e:
        print(f"[case7] watchdog skipped: {e}")