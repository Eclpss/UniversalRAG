"""Test the service without WhatsApp.
python send_test.py 081200000001 "besok saya tidak bisa jam 9 sampai 12"
(the phone must exist in data/people.csv)"""
import sys
import time
import uuid

import requests

from case7_common import env

if len(sys.argv) < 3:
    sys.exit(__doc__)
body = {"message_id": f"test_{uuid.uuid4().hex[:8]}", "sender": sys.argv[1],
        "text": sys.argv[2], "timestamp": str(int(time.time()))}
r = requests.post(f"http://localhost:{env('CASE7_PORT', '5001')}/api/message",
                  json=body, timeout=600)
print(r.status_code)
print(r.text if r.status_code != 200 else __import__("json").dumps(r.json(), indent=2, ensure_ascii=False))
