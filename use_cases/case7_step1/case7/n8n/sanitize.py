"""Clean n8n workflow exports before they are committed to a public repo.

    python n8n/sanitize.py

Looks at every *.json next to this file and, in place:
  - drops pinned test data and static data,
  - removes credential ids (the credential name stays, as a hint),
  - replaces calendar ids / e-mail addresses with your-calendar-1@example.com, -2, ...
    (the same address always gets the same number),
  - replaces private network addresses (192.168.x.x, 10.x.x.x, 172.16-31.x.x) with HOST_IP.
Then it lists every other URL it found, so you can check by eye.
Nothing here needs the n8n server. Safe to run twice.
"""
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).parent
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PRIVATE_IP = re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
                        r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")
URL = re.compile(r"https?://[^\s\"'<>)]+")
SAFE_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal", "example.com", "n8n.io", "docker.n8n.io")

aliases = {}      # real address -> placeholder, shared by all files in this run
seen_urls = set()


def placeholder(addr):
    if addr.endswith("@example.com") or addr.endswith("@example.org"):
        return addr
    if addr not in aliases:
        aliases[addr] = f"your-calendar-{len(aliases) + 1}@example.com"
    return aliases[addr]


def clean_text(text):
    text = EMAIL.sub(lambda m: placeholder(m.group(0)), text)
    text = PRIVATE_IP.sub("HOST_IP", text)
    for u in URL.findall(text):
        host = re.sub(r"^https?://", "", u).split("/")[0].split(":")[0]
        if not host.endswith(SAFE_HOSTS) and host != "HOST_IP" and "{{" not in host:
            seen_urls.add(u)
    return text


def walk(x):
    if isinstance(x, str):
        return clean_text(x)
    if isinstance(x, list):
        return [walk(i) for i in x]
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if k in ("pinData", "staticData"):
                continue
            if k == "credentials" and isinstance(v, dict):
                out[k] = {t: {kk: vv for kk, vv in c.items() if kk != "id"} if isinstance(c, dict) else c
                          for t, c in v.items()}
                continue
            out[k] = walk(v)
        return out
    return x


def main():
    files = sorted(p for p in HERE.glob("*.json"))
    if not files:
        print("no *.json files next to sanitize.py. Export your workflows from n8n into this folder first.")
        return 1
    for p in files:
        data = json.loads(p.read_text(encoding="utf-8"))
        p.write_text(json.dumps(walk(data), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("cleaned", p.name)
    print(f"\n{len(aliases)} address(es) replaced:")
    for i, (real, ph) in enumerate(aliases.items(), 1):
        print(f"  {ph}   <-  {real[:3]}...{real[-12:]}")
    if seen_urls:
        print("\nOther URLs still in the files. Make sure none of them is private:")
        for u in sorted(seen_urls):
            print("  ", u)
    print("\nNow open one file and search for your name, phone number and the word 'password' before you commit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
