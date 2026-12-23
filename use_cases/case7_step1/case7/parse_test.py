"""Try the booking parser without n8n:  python parse_test.py "I want a haircut next week, free Tuesday and Thursday"
Prints what /api/parse understood. Needs case7_service.py running."""
import json
import os
import sys

import requests

text = " ".join(sys.argv[1:]) or "I want a haircut next week, I'm free Tuesday and Thursday"
port = os.environ.get("CASE7_PORT", "5001")
r = requests.post(f"http://127.0.0.1:{port}/api/parse", json={"text": text}, timeout=600)
print(r.status_code)
print(json.dumps(r.json(), indent=2, ensure_ascii=False))