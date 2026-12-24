"""Case 7 service: WhatsApp text -> intent + people + time ranges (local model: LM Studio or Ollama),
with an approval gate before anything is written to the calendar.
Run:  python case7_service.py      (listens on CASE7_PORT, default 5001)"""
import json
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import requests
from flask import Flask, jsonify, request

import case7_approval as A
import case7_assistant as AS
import case7_booking as B
import case7_llm as LLM
import case7_logic as L
import case7_negotiation as NG
import case7_notify as NT
import case7_transcript as TR
import case7_slots as S
from case7_common import (env, get_driver, load_config, normalize_alias,
                          normalize_phone, split_list)

app = Flask(__name__)
driver = get_driver()
PROMPT_PATH = Path(__file__).parent / "data" / "intent_prompt.txt"
BOOKING_PROMPT_PATH = Path(__file__).parent / "data" / "booking_prompt.txt"
ASSISTANT_PROMPT_PATH = Path(__file__).parent / "data" / "assistant_prompt.txt"


@contextmanager
def _open_store():
    """A fresh Neo4j session for the watchdog's background checks."""
    with driver.session() as s:
        yield NG.Neo4jNegotiationStore(s)


NT.configure(_open_store)


def call_llm(prompt, schema=None):
    """The model call lives in case7_llm.py (LM Studio or Ollama, chosen in .env)."""
    return LLM.call(prompt, schema or L.build_schema(), env)


def find_sender(session, phone):
    rec = session.run(
        "MATCH (p:Person {phone:$p}) RETURN p.person_id AS id, p.name AS name, p.role AS role",
        p=phone).single()
    return dict(rec) if rec else None


def get_person(session, person_id):
    rec = session.run(
        """MATCH (p:Person {person_id:$id})
           RETURN p.person_id AS id, p.name AS name, p.role AS role,
                  p.phone AS phone, p.calendar_id AS calendar_id, p.note AS note""", id=person_id).single()
    return dict(rec) if rec else None


def resolve_mentions(session, mentions, honorifics):
    out = []
    for text in mentions:
        norm = normalize_alias(text, honorifics)
        rows = session.run(
            """MATCH (a:Alias {text:$t})-[:ALIAS_OF]->(p:Person)
               RETURN p.person_id AS id, p.name AS name, p.role AS role""", t=norm)
        cands = [dict(r) for r in rows]
        status = "unresolved" if not cands else "resolved" if len(cands) == 1 else "ambiguous"
        out.append({"text": text, "status": status, "candidates": cands})
    return out


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/slots")
def api_slots():
    """Free slots from calendar events. n8n reads the calendar and sends the events here.
    Body: {"start": "2026-11-02", "end": "2026-11-09", "events": [...google events...],
           "slot_minutes": 60 (optional)}.  `end` is exclusive."""
    data = request.get_json(force=True)
    try:
        start_day = date.fromisoformat(str(data.get("start") or "")[:10])
        end_day = date.fromisoformat(str(data.get("end") or "")[:10])
    except ValueError:
        return jsonify({"status": "error", "error": "start and end must be dates like 2026-11-02"}), 400
    events = data.get("events") or []
    if not isinstance(events, list):
        return jsonify({"status": "error", "error": "events must be a list"}), 400

    with driver.session() as s:
        cfg = load_config(s)
    tz = L.need(cfg, "timezone")
    try:
        slot_minutes = int(data.get("slot_minutes") or L.need(cfg, "slot_minutes"))
        workdays = [int(x) for x in str(cfg.get("workdays") or "1|2|3|4|5").split("|") if x.strip()]
        ignore_free = str(cfg.get("ignore_free_events", "yes")).strip().lower() != "no"
        now = L.parse_ts(None, tz)
        slots, skipped = S.free_slots(
            events, start_day, end_day, tz, L.need(cfg, "workday_start"),
            L.need(cfg, "workday_end"), slot_minutes, workdays, ignore_free, now)
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    out = {"status": "ok", "timezone": tz, "slot_minutes": slot_minutes,
           "count": len(slots), "slots": slots, "by_day": S.group_by_day(slots),
           "skipped_events": skipped}
    if data.get("ref"):
        out["ref"] = str(data["ref"])  # lets the assistant tell which calendar this answer is for
    return jsonify(out)


@app.post("/api/parse")
def api_parse():
    """Chat text -> what to do next. Nothing is booked here.
    Body: {"text": "...", "session_id": "<chat session>", "timestamp": optional}
    Returns an `action`:
      search -> the customer says when they are free: ask the provider for slots between `start`/`end`
      pick   -> the customer answered an offer ("3"): re-check that slot's day with the provider
      (needs_clarification = true means: just show `reply`, no provider call)"""
    data = request.get_json(force=True)
    text = str(data.get("text") or "").strip()
    session_id = str(data.get("session_id") or "").strip()
    if not text:
        return jsonify({"status": "error", "error": "text is required"}), 400

    with driver.session() as s:
        cfg = load_config(s)
        if session_id:
            picked = B.resolve_pick(B.Neo4jOfferStore(s), cfg, session_id, text)
            if picked is not None:
                return jsonify(picked)

        tz = L.need(cfg, "timezone")
        ws, we = L.need(cfg, "workday_start"), L.need(cfg, "workday_end")
        now = L.parse_ts(data.get("timestamp"), tz)
        try:
            prompt = B.render_prompt(BOOKING_PROMPT_PATH.read_text(encoding="utf-8"), now, tz, text)
            ex = call_llm(prompt, B.build_schema())
        except Exception as e:  # LLM down / bad JSON: answer politely instead of crashing the chat
            return jsonify({"status": "llm_error", "error": str(e), "needs_clarification": True,
                            "reply": L.need(cfg, "reply_low_confidence")})

        corrections = []
        good, bad = L.parse_ranges(B.fill_open_times(ex.get("ranges"), ws, we, corrections), tz, "AVAILABLE", ws, we)
        good = B.keep_future(good, now)
        confidence = float(ex.get("confidence") or 0)
        base = {"action": "search", "service": ex.get("service") or "", "ranges": good,
                "bad_ranges": bad, "confidence": confidence, "reason": ex.get("reason", ""),
                "date_corrections": corrections}
        if not good or confidence < float(L.need(cfg, "intent_confidence_threshold")):
            return jsonify({**base, "status": "ok", "needs_clarification": True,
                            "reply": L.need(cfg, "reply_booking_unclear")})

        provider_id = str(data.get("provider_id") or "").strip() or L.need(cfg, "provider_person_id")
        provider = get_person(s, provider_id)
        if not provider or provider.get("role") != "provider":
            return jsonify({"status": "error",
                            "error": f"'{provider_id}' is not a provider in people.csv"}), 400
        calendar_id = provider.get("calendar_id") or L.need(cfg, "default_calendar_id")
    first, end_day, truncated = B.query_window(good)
    return jsonify({**base, "status": "ok", "needs_clarification": False, "reply": "",
                    "calendar_id": calendar_id, "start": first.isoformat(),
                    "end": end_day.isoformat(), "truncated": truncated})


@app.post("/api/finish")
def api_finish():
    """Last step of a chat turn, after the provider's FRESH free slots are known.
    Body: {"session_id": "...", "parse": <the /api/parse response>, "slots": [...provider slots...]}
    search -> numbered offer (remembered for this session)
    pick   -> books the chosen slot if it is still free. `calendar_events` is what n8n writes to Google
              Calendar (empty unless booked). `output` is the text to show in the chat."""
    data = request.get_json(force=True)
    session_id = str(data.get("session_id") or "").strip()
    parse, slots = data.get("parse"), data.get("slots")
    if not session_id or not isinstance(parse, dict) or not isinstance(slots, list):
        return jsonify({"status": "error", "error": "session_id, parse (object) and slots (list) are required"}), 400
    with driver.session() as s:
        cfg = load_config(s)
        try:
            out = B.finish(B.Neo4jOfferStore(s), cfg, session_id, parse, slots)
        except (ValueError, KeyError, TypeError) as e:
            return jsonify({"status": "error", "error": f"bad parse or slots: {e}"}), 400
    return jsonify(out)


@app.post("/api/match")
def api_match():
    """Keep only the provider's free slots that fit inside the customer's windows.
    Body: {"ranges": [...from /api/parse...], "slots": [...from /api/slots...], "service": optional}.
    `output` is the text to show in the chat."""
    data = request.get_json(force=True)
    ranges, slots = data.get("ranges"), data.get("slots")
    if not isinstance(ranges, list) or not isinstance(slots, list):
        return jsonify({"status": "error", "error": "ranges and slots must be lists"}), 400
    with driver.session() as s:
        cfg = load_config(s)
    try:
        matched = B.match_slots(slots, ranges)
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"status": "error", "error": f"bad ranges or slots: {e}"}), 400
    by_day = S.group_by_day(matched)
    if matched:
        # blank line + "- " bullets: chat UIs (n8n chat, WhatsApp) collapse single line breaks
        lines = [f"- {d}: {', '.join(hours)}" for d, hours in by_day.items()]
        output = L.need(cfg, "reply_match_found") + "\n\n" + "\n".join(lines)
    else:
        output = L.need(cfg, "reply_match_none")
    return jsonify({"status": "ok", "service": data.get("service") or "", "count": len(matched),
                    "slots": matched, "by_day": by_day, "output": output})


def resolve_provider(session, text, honorifics):
    """A service word ("salon", "dokter", "dentist") -> the providers whose aliases match it.
    Tries the whole phrase first, then each word of it."""
    norm = normalize_alias(text, honorifics)

    def find(t):
        rows = session.run(
            """MATCH (a:Alias {text:$t})-[:ALIAS_OF]->(p:Person)
               RETURN p.person_id AS id, p.name AS name, p.role AS role""", t=t)
        return {r["id"]: dict(r) for r in rows if r["role"] == "provider"}

    found = find(norm) if norm else {}
    if not found:
        for tok in norm.split():
            found.update(find(tok))
    return list(found.values())


@app.post("/api/assistant/plan")
def api_assistant_plan(data=None):
    """Step 1 of the user's assistant. "next week I want to go to the salon and the doctor" ->
    one request per service, each matched to a provider, plus the list of calendars n8n must read
    (the user's own + every provider's). Nothing is booked here.
    Body: {"text": "...", "session_id": "...", "user_id": optional (else user_person_id from config)}"""
    data = data if data is not None else request.get_json(force=True)
    text = str(data.get("text") or "").strip()
    session_id = str(data.get("session_id") or "").strip()
    if not text:
        return jsonify({"status": "error", "error": "text is required"}), 400

    with driver.session() as s:
        cfg = load_config(s)
        user_id = str(data.get("user_id") or "").strip() or L.need(cfg, "user_person_id")
        user = get_person(s, user_id)
        if not user or user.get("role") != "user":
            return jsonify({"status": "error", "error": f"'{user_id}' is not a user in people.csv"}), 400
        if not user.get("calendar_id"):
            return jsonify({"status": "error", "error": f"'{user_id}' has no calendar_id in people.csv"}), 400

        forced = str(data.get("provider_id") or "").strip()  # set when a PROVIDER starts the conversation
        forced_provider = get_person(s, forced) if forced else None
        if forced and (not forced_provider or forced_provider.get("role") != "provider" or not forced_provider.get("calendar_id")):
            return jsonify({"status": "error", "error": f"'{forced}' is not a provider with a calendar_id in people.csv"}), 400

        tz = L.need(cfg, "timezone")
        ws, we = L.need(cfg, "workday_start"), L.need(cfg, "workday_end")
        now = L.parse_ts(data.get("timestamp"), tz)

        def clarify(reply, action="clarify"):
            return jsonify({"status": "ok", "action": action, "needs_clarification": True, "reply": reply})

        try:
            prompt = AS.render_prompt(ASSISTANT_PROMPT_PATH.read_text(encoding="utf-8"), now, tz, text)
            ex = call_llm(prompt, AS.build_schema())
        except Exception as e:  # LLM down / bad JSON
            return jsonify({"status": "llm_error", "error": str(e), "needs_clarification": True,
                            "reply": L.need(cfg, "reply_low_confidence")})

        raw = [r for r in (ex.get("requests") or []) if isinstance(r, dict) and str(r.get("service") or "").strip()]
        confidence = float(ex.get("confidence") or 0)
        if not raw or confidence < float(L.need(cfg, "intent_confidence_threshold")):
            return clarify(L.need(cfg, "reply_assistant_unclear"))
        max_services = int(cfg.get("assistant_max_services") or AS.MAX_SERVICES_DEFAULT)
        if len(raw) > max_services:
            return clarify(L.render(L.need(cfg, "reply_assistant_too_many"), max=max_services))

        honorifics = set(split_list(cfg.get("honorifics")))
        corrections = []
        week_words = split_list(cfg.get("next_week_phrases"))
        day_names = {n: split_list(cfg.get(f"weekday_names_{n}")) for n in range(7)}
        day_followers = split_list(cfg.get("weekday_name_followers"))
        named = lambda rg: B.apply_named_weekdays(rg, text, now, day_names, day_followers, week_words, corrections)
        glob, _ = AS.to_ranges(B.apply_week_fix(named(ex.get("ranges")), text, now, week_words, corrections),
                               tz, ws, we, now, corrections)
        requests, unresolved = [], []
        for r in raw:
            word = str(r["service"]).strip()
            if forced_provider:
                provider = forced_provider  # the provider's own agent: the service word is just the label
            else:
                found = resolve_provider(s, word, honorifics)
                provider = get_person(s, found[0]["id"]) if len(found) == 1 else None
            if not provider:
                unresolved.append(word)
                continue
            own, _ = AS.to_ranges(B.apply_week_fix(named(r.get("ranges")), text, now, week_words, corrections),
                                  tz, ws, we, now, corrections)
            requests.append({"service": word, "provider_id": provider["id"], "provider_name": provider["name"],
                             "calendar_id": provider.get("calendar_id") or L.need(cfg, "default_calendar_id"),
                             "provider_note": str(provider.get("note") or ""),
                             "details": AS.clean_details(r.get("details"), word, cfg.get("details_max_chars")),
                             "ranges": own})
    if not requests:
        return clarify(L.render(L.need(cfg, "reply_assistant_unresolved"), services=", ".join(unresolved)))
    if not glob and any(not r["ranges"] for r in requests):
        return clarify(L.need(cfg, "reply_assistant_unclear"))  # a service without any time to aim for

    first, end_day, truncated = B.query_window(glob + [x for r in requests for x in r["ranges"]])
    window = {"start": first.isoformat(), "end": end_day.isoformat()}
    calendars = [{"ref": "user", "calendar_id": user["calendar_id"], **window}]
    for r in requests:  # each provider is read once, even if asked for twice
        if all(c["ref"] != r["provider_id"] for c in calendars):
            calendars.append({"ref": r["provider_id"], "calendar_id": r["calendar_id"], **window})
    return jsonify({"status": "ok", "action": "assist", "needs_clarification": False, "reply": "",
                    "user": {"id": user["id"], "name": user["name"], "calendar_id": user["calendar_id"]},
                    "requests": requests, "unresolved": unresolved, "ranges": glob,
                    "calendars": calendars, **window, "truncated": truncated,
                    "confidence": confidence, "reason": ex.get("reason", ""),
                    "date_corrections": corrections})


@app.post("/api/assistant/finish")
def api_assistant_finish():
    """Step 2: n8n has read every calendar (the Provider workflow, once per calendar). The assistant
    picks one slot per request that fits the user's calendar and clashes with nothing, and books it:
    `calendar_events` (provider's calendar + user's own) is what n8n writes; `output` is the chat text.
    Body: {"session_id": "...", "plan": <the /api/assistant/plan response>, "results": [<one /api/slots answer per calendar, same order>]}"""
    data = request.get_json(force=True)
    session_id = str(data.get("session_id") or "").strip()
    plan, results = data.get("plan"), data.get("results")
    if (not session_id or not isinstance(plan, dict) or not isinstance(results, list)
            or not all(isinstance(plan.get(k), list) for k in ("requests", "calendars"))
            or not isinstance(plan.get("user"), dict)):
        return jsonify({"status": "error", "error": "session_id, plan (from /api/assistant/plan) and results (list) are required"}), 400
    with driver.session() as s:
        cfg = load_config(s)
    try:
        out = AS.finish(cfg, session_id, plan, results)
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({"status": "error", "error": f"bad plan or results: {e}"}), 400
    return jsonify(out)


@app.get("/api/person/<pid>/calendar")
def api_person_calendar(pid):
    """An agent asks for ITS OWN calendar id (so no calendar id is typed into n8n). Providers and users only."""
    with driver.session() as s:
        p = get_person(s, pid)
    if not p or p.get("role") not in ("provider", "user") or not p.get("calendar_id"):
        return jsonify({"status": "error", "error": f"'{pid}' is not a provider/user with a calendar_id"}), 404
    return jsonify({"id": p["id"], "name": p["name"], "role": p["role"], "calendar_id": p["calendar_id"]})


def _neg(fn):
    """Run one negotiation step; unknown id -> 404, bad input -> 400."""
    with driver.session() as s:
        cfg = load_config(s)
        try:
            store = NG.Neo4jNegotiationStore(s)
            out = fn(store, cfg)
            NT.after(store, cfg, out)  # hand the message to the other agent's inbox
            return jsonify(out)
        except NG.UnknownNegotiation as e:
            return jsonify({"status": "error", "error": str(e).strip("'\"")}), 404
        except (KeyError, ValueError, TypeError) as e:
            return jsonify({"status": "error", "error": f"bad input: {e}"}), 400


def _slots(data):
    slots = data.get("slots")
    if not isinstance(slots, list) or not all(isinstance(x, dict) and x.get("start") and x.get("end") for x in slots):
        raise ValueError("slots must be a list of {start, end} (the free slots of YOUR OWN calendar)")
    return slots


@app.post("/api/neg/start")
def api_neg_start():
    """Open a conversation between a user's agent and a provider's agent. Either side may start.
    Body: {"initiator": "user"|"provider", "service": "...", "start": "2026-11-23", "end": "2026-11-30",
           "wishes": [ISO ranges, optional], "user_id": optional, "provider_id": optional}"""
    data = request.get_json(force=True)

    def go(store, cfg):
        user = get_person(s_, str(data.get("user_id") or "").strip() or L.need(cfg, "user_person_id"))
        provider = get_person(s_, str(data.get("provider_id") or "").strip() or L.need(cfg, "provider_person_id"))
        if not user or user.get("role") != "user" or not user.get("calendar_id"):
            raise ValueError("user_id is not a user with a calendar_id in people.csv")
        if not provider or provider.get("role") != "provider" or not provider.get("calendar_id"):
            raise ValueError("provider_id is not a provider with a calendar_id in people.csv")
        window = {"start": str(data.get("start") or ""), "end": str(data.get("end") or "")}
        date.fromisoformat(window["start"][:10]); date.fromisoformat(window["end"][:10])
        msg = NG.start(store, cfg, initiator=str(data.get("initiator") or "user"), user=user, provider=provider,
                       service=str(data.get("service") or "").strip(), wishes=data.get("wishes") or [], window=window)
        NT.after(store, cfg, msg)
        return msg

    with driver.session() as s_:
        cfg0 = load_config(s_)
        try:
            return jsonify(go(NG.Neo4jNegotiationStore(s_), cfg0))
        except (ValueError, TypeError) as e:
            return jsonify({"status": "error", "error": str(e)}), 400


@app.post("/api/neg/begin")
def api_neg_begin():
    """Starts one negotiation per service in a sentence. The date-safe planner finds the days (never the chat model).
    USER first:     {"text": "minggu depan saya ingin cukur rambut kamis dan ke dokter rabu"}  (providers come from aliases)
    PROVIDER first: {"text": "tawarkan potong rambut minggu depan", "provider_id": "prov_001", "user_id": optional}
    Returns the negotiation ids, or the question to ask when the sentence is unclear."""
    body = request.get_json(force=True) or {}
    replaces = str(body.get("replaces") or "").strip()
    old = None
    if replaces:  # RESCHEDULE: the service and provider come from the old booking, the text only says the new time
        with driver.session() as s:
            cfg = load_config(s)
            try:
                old = NG.reschedulable(NG.Neo4jNegotiationStore(s), replaces,
                                       str(body.get("user_id") or "").strip() or L.need(cfg, "user_person_id"))
            except ValueError as e:
                return jsonify({"status": "error", "error": str(e)}), 400
            body = {**body, "text": L.render(L.need(cfg, "reschedule_text"), service=old["service"], text=str(body.get("text") or ""))}
    raw = api_assistant_plan(body)
    resp, code = raw if isinstance(raw, tuple) else (raw, raw.status_code)
    plan = resp.get_json()
    if code != 200 or plan.get("needs_clarification") or not plan.get("requests"):
        return resp, code
    if old and (len(plan["requests"]) != 1 or plan["requests"][0]["provider_id"] != old["provider"]["id"]):
        return jsonify({"status": "error", "error": "a reschedule must stay with the same provider and the same service"}), 400
    out = []
    initiator = "provider" if str((request.get_json(force=True) or {}).get("provider_id") or "").strip() else "user"
    with driver.session() as s:
        cfg = load_config(s)
        store = NG.Neo4jNegotiationStore(s)
        for r in plan["requests"]:
            wishes = r["ranges"] or plan["ranges"]
            first, end_day, _ = B.query_window(wishes)
            msg = NG.start(store, cfg, initiator=initiator, user=plan["user"],
                           provider={"id": r["provider_id"], "name": r["provider_name"], "calendar_id": r["calendar_id"],
                                     "note": r.get("provider_note", "")},
                           service=r["service"], wishes=wishes, details=r.get("details", ""), replaces=replaces,
                           window={"start": first.isoformat(), "end": end_day.isoformat()})
            NT.after(store, cfg, msg)  # the provider's agent is told right away (its own inbox when it started)
            out.append({"negotiation_id": msg["negotiation_id"], "service": r["service"],
                        "provider": r["provider_name"], "window": msg["window"]})
    return jsonify({"status": "ok", "negotiations": out, "not_found": plan.get("unresolved", []),
                    "date_corrections": plan.get("date_corrections", [])})


@app.post("/api/neg/offer")
def api_neg_offer():
    """PROVIDER side. Body: {"negotiation_id": "...", "slots": <free slots of the provider's own calendar>}"""
    d = request.get_json(force=True)
    return _neg(lambda st, cfg: NG.provider_offer(st, d.get("negotiation_id"), _slots(d)))


@app.post("/api/neg/respond")
def api_neg_respond():
    """USER side. Auto-declines when the user is busy. Body: {"negotiation_id": "...", "slots": <free slots of the user's own calendar>}"""
    d = request.get_json(force=True)
    return _neg(lambda st, cfg: NG.user_respond(st, d.get("negotiation_id"), _slots(d)))


@app.post("/api/neg/confirm")
def api_neg_confirm():
    """PROVIDER side, after ACCEPT. Body: {"negotiation_id": "...", "slots": <free slots of the provider's own calendar NOW>}.
    Returns calendar_events for the provider's own calendar."""
    d = request.get_json(force=True)
    return _neg(lambda st, cfg: NG.provider_confirm(st, cfg, d.get("negotiation_id"), _slots(d)))


@app.post("/api/neg/finalize")
def api_neg_finalize():
    """USER side, after CONFIRM. Returns calendar_events for the user's own calendar."""
    d = request.get_json(force=True)

    def run(st, cfg):
        out = NG.user_finalize(st, cfg, d.get("negotiation_id"))
        if out.get("type") == "DONE" and not out.get("already_done"):
            for m in NG.replace_old(st, cfg, out["negotiation_id"]):  # a rescheduled booking: now the OLD one is cancelled
                NT.after(st, cfg, m)
        return out
    return _neg(run)


@app.post("/api/neg/cancel")
def api_neg_cancel():
    d = request.get_json(force=True)
    return _neg(lambda st, cfg: NG.cancel(st, d.get("negotiation_id")))


@app.post("/api/neg/cancel_booking")
def api_neg_cancel_booking():
    """EITHER side cancels a confirmed booking. Body: {"negotiation_id": "...", "agent_id": "usr_001" | "prov_001" | ...}
    The other agent is told through its inbox and calls this same endpoint (idempotent). The answer says what to delete
    from the caller's OWN calendar: remove_event, search_from, search_to, match (the id the event description must contain)."""
    d = request.get_json(force=True)
    return _neg(lambda st, cfg: NG.cancel_booking(st, cfg, d.get("negotiation_id"), d.get("agent_id")))


@app.post("/api/neg/bookings")
def api_neg_bookings():
    """The upcoming confirmed bookings of one agent, so it can find the negotiation_id to cancel.
    Body: {"agent_id": "usr_001" | "prov_001" | ..., "timestamp": optional}"""
    d = request.get_json(force=True)
    with driver.session() as s:
        cfg = load_config(s)
        try:
            now = L.parse_ts(d.get("timestamp"), L.need(cfg, "timezone"))
            return jsonify(NG.bookings(NG.Neo4jNegotiationStore(s), cfg, d.get("agent_id") or d.get("person_id"), now))
        except (KeyError, ValueError, TypeError) as e:
            return jsonify({"status": "error", "error": f"bad input: {e}"}), 400


@app.get("/api/neg/state/<nid>")
def api_neg_state(nid):
    """What the agents remember about this conversation (their memory). No calendar contents in it."""
    return _neg(lambda st, cfg: NG.state(st, nid))


@app.get("/api/neg/transcript/<nid>")
def api_neg_transcript(nid):
    """Who said what in one negotiation (JSON)."""
    with driver.session() as s:
        neg = NG.Neo4jNegotiationStore(s).get(nid)
    if not neg:
        return jsonify({"status": "error", "error": f"unknown negotiation '{nid}'"}), 404
    return jsonify(TR.view(neg))


@app.get("/transcript")
def page_transcript():
    """Demo view: the latest conversations between the agents, refreshed automatically."""
    with driver.session() as s:
        cfg = load_config(s)
        negs = NG.Neo4jNegotiationStore(s).recent(int(request.args.get("limit") or 5))
    return TR.page(negs, cfg.get("transcript_refresh_seconds") or 3)


def process_message(s, cfg, message_id, text, phone, now, sender_override=None):
    """The whole 'one message in -> one result out' pipeline (WhatsApp and provider chat share it).
    `sender_override` is used by the provider chat, where the sender is a known provider, not a phone."""
    tz = L.need(cfg, "timezone")

    # Log first. A WhatsApp retry of the same message returns the stored result.
    prev = s.run(
        """MERGE (m:Message {message_id:$id})
           ON CREATE SET m.created = datetime(), m.text = $text,
                         m.sender_phone = $phone, m.ts = $ts
           RETURN m.result AS result""",
        id=message_id, text=text, phone=phone, ts=now.isoformat()).single()
    if prev["result"]:
        # Replay: same answer, but nothing to send or write a second time.
        old = json.loads(prev["result"])
        old.update(replayed=True, messages=[], calendar_events=[])
        return old

    sender = sender_override or find_sender(s, phone)
    store = A.Neo4jStore(s)

    def lookup(pid):
        return get_person(s, pid)

    if not sender:
        result = {"status": "unknown_sender", "intent": None, "needs_human": True,
                  "reply": L.need(cfg, "reply_unknown_sender")}
    else:
        s.run("""MATCH (p:Person {person_id:$pid}), (m:Message {message_id:$id})
                 MERGE (p)-[:SENT]->(m)""", pid=sender["id"], id=message_id)
        base = {"status": "ok", "message_id": message_id, "sender": sender,
                "confidence": 1.0, "mentions": [], "ranges": [], "bad_ranges": [],
                "needs_human": False, "reasons": [], "reason_llm": ""}
        decision = A.parse_decision(text)           # "YA 4821" / "TIDAK 4821"
        simple = None if decision else A.parse_simple(text)  # bare YA / TIDAK / BATAL
        if decision:
            # Approver replies and bare YA/TIDAK/BATAL skip the LLM (fast and deterministic).
            result = {**base, **A.handle_decision(store, cfg, sender, phone,
                                                  decision[0], decision[1], lookup)}
        elif simple and store.latest_open(sender["id"], A.OPEN):
            result = {**base, **A.handle_sender_reply(store, cfg, sender, phone,
                                                      simple, lookup)}
        else:
            prompt = L.render_prompt(PROMPT_PATH.read_text(encoding="utf-8"),
                                     now, tz, sender, text)
            try:
                ex = call_llm(prompt)
            except Exception as e:  # LLM down / bad JSON: never crash the webhook
                ex = None
                llm_error = str(e)

            if ex is None:
                result = {"status": "llm_error", "error": llm_error, "intent": None,
                          "needs_human": True, "reply": L.need(cfg, "reply_low_confidence")}
            else:
                honorifics = set(split_list(cfg.get("honorifics")))
                intent = ex.get("intent")
                confidence = float(ex.get("confidence") or 0)
                mentions = resolve_mentions(s, ex.get("person_mentions") or [], honorifics)
                good, bad = L.parse_ranges(
                    ex.get("ranges"), tz, intent,
                    L.need(cfg, "workday_start"), L.need(cfg, "workday_end"))
                reasons = L.decide_reasons(
                    intent, confidence, float(L.need(cfg, "intent_confidence_threshold")),
                    mentions, good, bad, now)
                result = {
                    "status": "ok", "message_id": message_id, "sender": sender,
                    "intent": intent, "confidence": confidence,
                    "mentions": mentions, "ranges": good, "bad_ranges": bad,
                    "needs_human": bool(reasons), "reasons": reasons,
                    "reason_llm": ex.get("reason", ""),
                    "reply": L.build_reply(cfg, intent, reasons, mentions, good, sender),
                }
                result = A.apply_intent(store, cfg, result, sender, phone,
                                        message_id, lookup)

    result = A.ensure_outputs(result, phone)

    s.run("""MATCH (m:Message {message_id:$id})
             SET m.result = $r, m.intent = $intent, m.needs_human = $nh""",
          id=message_id, r=json.dumps(result, ensure_ascii=False),
          intent=result.get("intent"), nh=result.get("needs_human", False))
    return result


@app.post("/api/message")
def api_message():
    data = request.get_json(force=True)
    message_id = str(data.get("message_id") or "").strip()
    text = str(data.get("text") or "").strip()
    if not message_id or not text:
        return jsonify({"status": "error", "error": "message_id and text are required"}), 400

    with driver.session() as s:
        cfg = load_config(s)
        tz = L.need(cfg, "timezone")
        cc = L.need(cfg, "default_country_code")
        phone = normalize_phone(data.get("sender"), cc)
        now = L.parse_ts(data.get("timestamp"), tz)
        result = process_message(s, cfg, message_id, text, phone, now)
    return jsonify(result)


@app.post("/api/provider_chat")
def api_provider_chat():
    """A provider's own chat window (no WhatsApp). The provider says when they can't make it,
    confirms with YA, and the change goes to their calendar.
    Body: {"text": "...", "provider_id": "doc_001" (optional, else provider_person_id from config)}.
    `output` is the text for the chat; `calendar_events` is what n8n writes to Google Calendar.
    There is no secretary in a chat, so this chat's approval mode comes from the SERVER config key
    provider_chat_approval (bypass = the provider's own YA is enough; anything else = approval required)."""
    data = request.get_json(force=True)
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"status": "error", "error": "text is required"}), 400

    with driver.session() as s:
        cfg = load_config(s)
        provider_id = str(data.get("provider_id") or "").strip() or L.need(cfg, "provider_person_id")
        provider = get_person(s, provider_id)
        if not provider or provider.get("role") != "provider":
            return jsonify({"status": "error",
                            "error": f"'{provider_id}' is not a provider in people.csv"}), 400
        tz = L.need(cfg, "timezone")
        chat_cfg = {**cfg, "approval_mode": cfg.get("provider_chat_approval", "required")}
        sender = {"id": provider["id"], "name": provider["name"], "role": provider["role"]}
        result = process_message(s, chat_cfg, "chat-" + uuid.uuid4().hex, text, provider["phone"],
                                 L.parse_ts(None, tz), sender_override=sender)
    mine = [m["text"] for m in result.get("messages", []) if m["to"] == provider["phone"]]
    result["output"] = "\n\n".join(mine) or L.need(cfg, "reply_provider_chat_empty")
    return jsonify(result)


if __name__ == "__main__":
    A.ensure_schema(driver)
    B.ensure_schema(driver)
    NG.ensure_schema(driver)
    app.run(port=int(env("CASE7_PORT", "5001")), debug=False)