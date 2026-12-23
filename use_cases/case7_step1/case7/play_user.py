"""Play the USER's side by hand while the provider agent is being tested.
    python play_user.py <negotiation_id> accept     answers the pending offer as a user whose calendar is EMPTY
    python play_user.py <negotiation_id> decline    answers it as a user who is busy (auto-decline)
Needs case7_service.py running."""
import json
import os
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

BASE = f"http://127.0.0.1:{os.environ.get('CASE7_PORT', '5001')}"
TZ = ZoneInfo("Asia/Jakarta")


def empty_calendar_slots(window, workday=(8, 17), minutes=60):
    """The free slots of a user who has nothing on: every working hour (Mon-Fri) in the window."""
    day, end = date.fromisoformat(window["start"][:10]), date.fromisoformat(window["end"][:10])
    slots = []
    while day < end:
        if day.isoweekday() <= 5:
            t = datetime(day.year, day.month, day.day, workday[0], tzinfo=TZ)
            while t + timedelta(minutes=minutes) <= datetime(day.year, day.month, day.day, workday[1], tzinfo=TZ):
                slots.append({"start": t.isoformat(), "end": (t + timedelta(minutes=minutes)).isoformat()})
                t += timedelta(minutes=minutes)
        day += timedelta(days=1)
    return slots


def play(negotiation_id, action, get=requests.get, post=requests.post, base=BASE):
    if action not in ("accept", "decline"):
        raise SystemExit("action must be accept or decline")
    state = get(f"{base}/api/neg/state/{negotiation_id}", timeout=30).json()
    slots = empty_calendar_slots(state["window"]) if action == "accept" else []
    return post(f"{base}/api/neg/respond", json={"negotiation_id": negotiation_id, "slots": slots}, timeout=30).json()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(json.dumps(play(sys.argv[1], sys.argv[2]), indent=2))