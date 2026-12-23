"""Watch two agents negotiate, with no n8n, no Google and no model:   python simulate.py
Each side has its own calendar and only ever sees its own. The user's side auto-declines when it is busy."""
import csv
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import case7_negotiation as N
import case7_slots as S

TZ = "Asia/Jakarta"
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=ZoneInfo(TZ))      # Wednesday; "next week" = 23-29 Nov
DEFAULTS = {"negotiation_max_rounds": "6", "calendar_summary_BOOKING": "BOOKING: {service}",
            "calendar_summary_ASSISTANT": "{service} di {provider}",
            "calendar_description_NEGOTIATION": "Disepakati antar agen (negosiasi #{id})."}


def load_cfg(**override):
    cfg = dict(DEFAULTS)
    path = Path(__file__).parent / "data" / "config.csv"
    if path.exists():
        cfg.update({r["key"]: r["value"] for r in csv.DictReader(open(path, encoding="utf-8"))})
    cfg.update(override)
    return cfg


def busy(day, a, b):
    return {"start": {"dateTime": f"{day}T{a}:00+07:00"}, "end": {"dateTime": f"{day}T{b}:00+07:00"},
            "status": "confirmed", "summary": "private"}


class Side:
    """One agent's own calendar. Nothing here is ever passed to the other side."""

    def __init__(self, name, calendar_id, events=()):
        self.name, self.calendar_id, self.events = name, calendar_id, list(events)

    def info(self, pid):
        return {"id": pid, "name": self.name, "calendar_id": self.calendar_id}

    def free(self, a, b):
        return S.free_slots(self.events, date.fromisoformat(a), date.fromisoformat(b), TZ, "08:00", "17:00", 60, now=NOW)[0]

    def write(self, ev):
        self.events.append({"start": {"dateTime": ev["start"]}, "end": {"dateTime": ev["end"]},
                            "status": "confirmed", "summary": ev["summary"]})


def converse(store, cfg, user, provider, service, a, b, *, initiator="user", wishes=None, on_accept=None, say=print):
    """Runs one negotiation to its end. Returns {outcome, slot, rounds, log}."""
    log = []

    def out(line):
        log.append(line)
        say(line)

    start = N.start(store, cfg, initiator=initiator, user=user.info("usr_001"), provider=provider.info("prov_001"),
                    service=service, wishes=wishes)
    nid = start["negotiation_id"]
    out(f"{'User -> ' + provider.name + ': REQUEST' if initiator == 'user' else provider.name + ' reaches out first'}"
        f" ({service}, {a} to {b}, max {start['max_rounds']} rounds)")
    for _ in range(40):  # safety net only; the engine ends every conversation by itself
        offer = N.provider_offer(store, nid, provider.free(a, b))
        if offer["type"] != "OFFER":
            out(f"{provider.name} -> User: {offer['type']}" + (f" ({offer.get('reason')})" if offer.get("reason") else ""))
            return {"outcome": offer["type"], "slot": None, "rounds": offer["round"], "log": log, "id": nid}
        out(f"{provider.name} -> User: OFFER {offer['slot']['label']}")
        ans = N.user_respond(store, nid, user.free(a, b))
        out(f"User -> {provider.name}: {ans['type']}" + (f" ({ans['reason']})" if ans.get("reason") else ""))
        if ans["type"] == "DECLINE":
            continue
        if on_accept:
            on_accept(offer["slot"])  # a hook for tests: something changes between ACCEPT and CONFIRM
        conf = N.provider_confirm(store, cfg, nid, provider.free(a, b))
        out(f"{provider.name} -> User: {conf['type']}")
        if conf["type"] == "CONFLICT":
            continue
        for e in conf["calendar_events"]:
            provider.write(e)
        for e in N.user_finalize(store, cfg, nid)["calendar_events"]:
            user.write(e)
        out(f"  booked {conf['slot']['label']} on both calendars")
        return {"outcome": "CONFIRMED", "slot": conf["slot"], "rounds": conf["round"], "log": log, "id": nid}
    raise RuntimeError("negotiation did not end")


def scenarios(say=print):
    results = {}
    cfg = load_cfg()

    def title(t):
        say(f"\n=== {t}")

    title("1. User asks, the first offer fits")
    results["first_fits"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u"), Side("Salon", "s"), "haircut", "2026-11-26", "2026-11-27", say=say)

    title("2. The user is busy at the first offers: auto-decline, wait for the next one")
    results["auto_decline"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u", [busy("2026-11-26", "08:00", "11:00")]),
                                       Side("Salon", "s"), "haircut", "2026-11-26", "2026-11-27", say=say)

    title("3. The user is free only in the afternoon (wishes): the provider offers only inside that")
    pm = [{"start": "2026-11-26T13:00:00+07:00", "end": "2026-11-26T17:00:00+07:00"}]
    results["wishes"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u"), Side("Salon", "s"), "haircut", "2026-11-26", "2026-11-27", wishes=pm, say=say)

    title("4. The provider reaches out first, the user declines once")
    results["provider_first"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u", [busy("2026-11-26", "08:00", "09:00")]),
                                         Side("Salon", "s"), "haircut", "2026-11-26", "2026-11-27", initiator="provider", say=say)

    title("5. Nothing fits: the provider runs out of slots")
    results["no_slots"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u", [busy("2026-11-26", "08:00", "17:00")]),
                                   Side("Salon", "s", [busy("2026-11-26", "10:00", "17:00")]), "haircut", "2026-11-26", "2026-11-27", say=say)

    title("6. The user keeps declining: the round limit stops it (no endless loop)")
    results["round_limit"] = converse(N.MemoryNegotiationStore(), load_cfg(negotiation_max_rounds="3"), Side("User", "u", [busy("2026-11-26", "08:00", "17:00")]),
                                      Side("Salon", "s"), "haircut", "2026-11-26", "2026-11-27", say=say)

    title("7. Someone else takes the slot between ACCEPT and CONFIRM")
    salon = Side("Salon", "s")
    results["race"] = converse(N.MemoryNegotiationStore(), cfg, Side("User", "u"), salon, "haircut", "2026-11-26", "2026-11-27",
                               on_accept=lambda slot: (salon.events.append(busy("2026-11-26", "08:00", "09:00")) if not any(
                                   e.get("summary") == "private" for e in salon.events) else None), say=say)

    title("8. Two services in a row (salon, then doctor): no overlap, because the user's calendar already has the first one")
    user, salon, doctor = Side("User", "u"), Side("Salon", "s"), Side("Doctor", "d")
    store = N.MemoryNegotiationStore()
    first = converse(store, cfg, user, salon, "haircut", "2026-11-26", "2026-11-27", say=say)
    second = converse(store, cfg, user, doctor, "doctor", "2026-11-26", "2026-11-27", say=say)
    results["two_services"] = {"first": first, "second": second, "user": user}
    return results


if __name__ == "__main__":
    scenarios()