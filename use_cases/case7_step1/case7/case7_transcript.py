"""A readable view of the conversations between the agents (for the demo). Pure functions, no Flask/Neo4j."""
from html import escape


def view(neg):
    return {"negotiation_id": neg["negotiation_id"], "service": neg.get("service", ""), "status": neg["status"],
            "round": neg["round"], "user": neg["user"]["name"], "provider": neg["provider"]["name"],
            "confirmed_slot": (neg.get("confirmed_slot") or {}).get("label"), "log": neg.get("log", [])}


_CSS = """:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--mute:#68717d;--u:#e3f0ff;--p:#e6f6ea;--line:#dde1e6}
@media (prefers-color-scheme:dark){:root{--bg:#14171a;--card:#1d2125;--ink:#e8eaed;--mute:#9aa3ad;--u:#173049;--p:#163a24;--line:#2d333a}}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif}main{max-width:760px;margin:0 auto;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:0 0 16px}
h2{font-size:16px;margin:0 0 2px}.meta{color:var(--mute);font-size:13px;margin:0 0 10px}
.b{max-width:85%;padding:8px 12px;border-radius:12px;margin:6px 0}.u{background:var(--u)}.p{background:var(--p);margin-left:auto}
.s{background:transparent;border:1px dashed var(--line);color:var(--mute);margin:6px auto;text-align:center;font-size:13px}
.who{font-size:12px;color:var(--mute)}.t{font-size:12px;color:var(--mute)}"""


def page(negs, refresh_seconds=None):
    head = f'<meta http-equiv="refresh" content="{int(refresh_seconds)}">' if refresh_seconds else ""
    cards = []
    for n in negs:
        v = view(n)
        bubbles = "".join(
            f'<div class="b {"u" if e["side"] == "user" else "s" if e["side"] == "system" else "p"}"><div class="who">{escape(e["from"])}'
            f'{" → " + escape(e["to"]) if e.get("to") else ""} · {escape(e["type"])} · '
            f'<span class="t">{escape(e["at"][11:19])}</span></div>{escape(e["text"])}</div>' for e in v["log"])
        done = f' · {escape(v["confirmed_slot"])}' if v["confirmed_slot"] else ""
        cards.append(f'<section class="card"><h2>{escape(v["service"] or "-")}: {escape(v["user"])} ↔ {escape(v["provider"])}</h2>'
                     f'<p class="meta">#{escape(v["negotiation_id"])} · {escape(v["status"])} · round {v["round"]}{done}</p>{bubbles}</section>')
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'{head}<title>Agent conversations</title><style>{_CSS}</style></head><body><main>{"".join(cards) or "<p>No negotiations yet.</p>"}</main></body></html>')