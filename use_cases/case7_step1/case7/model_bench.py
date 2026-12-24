"""Which model should the service use?   python model_bench.py
Sends 7 typical sentences through the SAME prompts the service uses, with whatever TEXT_MODEL / LLM_* is in .env,
and checks the answers against the dates they should give (after the same weekday check the service applies). Prints the time and PASS/FAIL per sentence.
Change TEXT_MODEL in .env, run again, compare. Pick the fastest model that passes everything."""
import statistics
import time
from datetime import timedelta
from pathlib import Path

import case7_assistant as AS
import case7_booking as B
import case7_llm
import case7_logic as L
from case7_common import env

TZ = "Asia/Jakarta"
DATA = Path(__file__).parent / "data"
now = L.parse_ts(None, TZ)
monday = (now - timedelta(days=now.weekday())).date() + timedelta(days=7)   # Monday of NEXT week
nxt = lambda i: (monday + timedelta(days=i)).isoformat()                       # 0=Mon ... 6=Sun
tomorrow = (now + timedelta(days=1)).date().isoformat()


CORR = []  # dates the weekday check had to fix in the current case (the service does the same fix)


def _week_words():
    """next_week_phrases from the config files (the service reads the same key from the database)."""
    import csv
    for name in ("config.local.csv", "config.csv", "config_additions_week.csv"):
        p = DATA / name
        if p.exists():
            for r in csv.reader(open(p, encoding="utf-8")):
                if len(r) >= 2 and r[0].strip() == "next_week_phrases":
                    return [w.strip() for w in r[1].split("|") if w.strip()]
    return ["minggu depan", "next week", "pekan depan"]


WEEK = _week_words()


def booking(text):
    o = case7_llm.call(B.render_prompt((DATA / "booking_prompt.txt").read_text(encoding="utf-8"), now, TZ, text),
                       B.build_schema(), env)
    o["ranges"] = B.apply_week_fix(B.apply_weekday_fix(o.get("ranges"), CORR), text, now, WEEK, CORR)
    return o


def assistant(text):
    o = case7_llm.call(AS.render_prompt((DATA / "assistant_prompt.txt").read_text(encoding="utf-8"), now, TZ, text),
                       AS.build_schema(), env)
    o["ranges"] = B.apply_weekday_fix(o.get("ranges"), CORR)
    for r in o.get("requests", []):
        r["ranges"] = B.apply_week_fix(B.apply_weekday_fix(r.get("ranges"), CORR), text, now, WEEK, CORR)
    return o


def whatsapp(text):
    sender = {"name": "Masdani", "role": "examiner"}
    return case7_llm.call(L.render_prompt((DATA / "intent_prompt.txt").read_text(encoding="utf-8"), now, TZ, sender, text),
                          L.build_schema(), env)


dates = lambda ranges: sorted({r.get("date") for r in ranges or []})


def c1(o): return dates(o["ranges"]) == [nxt(1), nxt(3)], f"dates {dates(o['ranges'])}, want {[nxt(1), nxt(3)]}"
def c2(o): r = o["ranges"]; return len(r) == 1 and r[0]["date"] == nxt(2) and r[0]["start_time"] == "14:00", f"ranges {r}"
def c3(o): return o["ranges"] == [], f"ranges {o['ranges']}, want none"
def c4(o):
    s = " ".join(r["service"].lower() for r in o["requests"])
    ok = len(o["requests"]) == 2 and ("salon" in s) and ("doctor" in s or "dokter" in s) and set(dates(o["ranges"])) >= {nxt(i) for i in range(5)}
    return ok, f"{len(o['requests'])} requests ({s}), general dates {dates(o['ranges'])}"
def c5(o):
    rq = o["requests"]
    ok = len(rq) == 2 and dates(rq[0]["ranges"]) == [nxt(1)] and dates(rq[1]["ranges"]) == [nxt(3)]
    return ok, "requests: " + "; ".join(f"{r['service']} {dates(r['ranges'])}" for r in rq)
def c7(o):
    by = {("hair" if any(w in r["service"].lower() for w in ("rambut", "cukur", "hair", "salon")) else "doc"): dates(r["ranges"]) for r in o["requests"]}
    return by == {"hair": [nxt(3)], "doc": [nxt(2)]}, f"haircut {by.get('hair')} (want {[nxt(3)]}), doctor {by.get('doc')} (want {[nxt(2)]})"
def c6(o): return o["intent"] == "UNAVAILABLE" and dates(o["ranges"]) == [tomorrow], f"intent {o['intent']}, dates {dates(o['ranges'])}, want {tomorrow}"


CASES = [
    ("EN  haircut, Tue + Thu next week", booking, "I want a haircut next week, I'm free Tuesday and Thursday", c1),
    ("ID  haircut, Wed after 2pm", booking, "mau potong rambut minggu depan, Rabu jam 2 siang ke atas", c2),
    ("--  greeting (must find nothing)", booking, "halo", c3),
    ("EN  assistant: salon + doctor", assistant, "next week I want to go to the salon and the doctor", c4),
    ("ID  assistant: Tue haircut, Thu doctor", assistant, "minggu depan saya mau potong rambut hari Selasa dan periksa ke dokter hari Kamis", c5),
    ("ID  WhatsApp: cannot make it tomorrow", whatsapp, "besok saya ga bisa", c6),
    ("ID  assistant: haircut Thu, doctor Wed", assistant, "minggu depan saya ingin cukur rambut kamis dan ke dokter rabu", c7),
]

print(f"model: {env('TEXT_MODEL', '?')} | backend: {env('LLM_BACKEND', 'ollama')} | today: {now:%A %Y-%m-%d}\n")
times, toks, speeds, passed = [], [], [], 0
for name, fn, text, check in CASES:
    case7_llm.LAST.clear()
    CORR.clear()
    t0 = time.time()
    try:
        ok, detail = check(fn(text))
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    dt = time.time() - t0
    n = case7_llm.LAST.get("completion_tokens")
    times.append(dt)
    passed += ok
    extra = ""
    if n:
        toks.append(n)
        speeds.append(n / dt)
        extra = f"  {n:5d} tok  {n / dt:5.1f} tok/s"
    note = f"  [weekday check fixed {len(CORR)} date(s)]" if CORR else ""
    print(f"{'PASS' if ok else 'FAIL'}  {dt:5.1f}s{extra}  {name}{note}" + ("" if ok else f"\n        -> {detail}"))

median = statistics.median(times)
print(f"\n{passed}/{len(CASES)} passed | median {median:.1f}s | slowest {max(times):.1f}s")
if passed < len(CASES):
    print("Not all passed: try another model (or fix the prompt) before relying on this one.")
elif median <= 10:
    print("Good enough: everything passed and a chat message gets its answer in seconds.")
else:
    print(f"ACCURATE BUT TOO SLOW for a live chat (median {median:.0f}s, aim for under 10s).")
    if toks and statistics.median(toks) > 700:
        print(f"  The model writes ~{statistics.median(toks):.0f} tokens for a ~100-token answer: it is THINKING.")
        print("  Fix: turn thinking off (Chat Template line in LM Studio), or try a non-thinking model.")
    if speeds and statistics.median(speeds) < 12:
        print(f"  Speed is only ~{statistics.median(speeds):.0f} tok/s: the model is probably running partly on the CPU.")
        print("  Fix: load it with GPU Offload at max, or use a smaller / mixture-of-experts model.")
    if not toks:
        print("  (token counts not reported by the server, so I can't tell thinking from slow hardware)")