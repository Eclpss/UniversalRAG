"""Applies schema.cypher, then loads data/config.csv and data/people.csv into Neo4j.
Safe to re-run: everything uses MERGE."""
import csv
from pathlib import Path

from case7_common import (get_driver, load_config, normalize_alias,
                          normalize_phone, split_list)

BASE = Path(__file__).parent


def read_csv(name):
    with open(BASE / "data" / name, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def apply_schema(session):
    text = (BASE / "schema.cypher").read_text(encoding="utf-8")
    for stmt in (s.strip() for s in text.split(";")):
        if stmt:
            session.run(stmt)
    print("schema applied")


def load_settings(session):
    """config.csv is public and shared. config.local.csv (git-ignored, optional) overrides it,
    so private values such as default_calendar_id never have to be committed."""
    for name in ("config.csv", "config.local.csv"):
        if not (BASE / "data" / name).exists():
            continue
        for row in read_csv(name):
            session.run("MERGE (c:Config {key:$k}) SET c.value=$v",
                        k=row["key"].strip(), v=row["value"].strip())
        print(f"{name} loaded")


def load_people(session, cfg):
    honorifics = set(split_list(cfg.get("honorifics")))
    cc = cfg.get("default_country_code", "")
    count = 0
    for p in read_csv("people.csv"):
        pid = p["person_id"].strip()
        session.run(
            """MERGE (x:Person {person_id:$pid})
               SET x.name=$name, x.role=$role, x.phone=$phone,
                   x.calendar_id=$cal, x.tenant=$tenant, x.note=$note""",
            pid=pid, name=p["name"].strip(), role=p["role"].strip(),
            phone=normalize_phone(p["phone"], cc),
            cal=p["calendar_id"].strip(), tenant=p["tenant"].strip(), note=(p.get("note") or "").strip())
        for raw in [p["name"]] + split_list(p["aliases"]):
            norm = normalize_alias(raw, honorifics)
            if norm:
                session.run(
                    """MATCH (x:Person {person_id:$pid})
                       MERGE (a:Alias {text:$t})
                       MERGE (a)-[:ALIAS_OF]->(x)""", pid=pid, t=norm)
        count += 1
    print(f"{count} people loaded")


def report_ambiguous_aliases(session):
    rows = session.run(
        """MATCH (a:Alias)-[:ALIAS_OF]->(p:Person)
           WITH a, collect(p.name) AS people WHERE size(people) > 1
           RETURN a.text AS alias, people""")
    for r in rows:
        print(f"AMBIGUOUS alias '{r['alias']}': {r['people']} "
              "(the bot must ask which one)")


def main():
    driver = get_driver()
    with driver.session() as session:
        apply_schema(session)
        load_settings(session)
        cfg = load_config(session)
        load_people(session, cfg)
        report_ambiguous_aliases(session)
    driver.close()


if __name__ == "__main__":
    main()
