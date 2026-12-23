from case7_common import get_driver

with get_driver().session() as s:
    before = s.run("MATCH (:Alias)-[r:ALIAS_OF]->(:Person {person_id:'usr_001'}) RETURN count(r) AS n").single()["n"]
    s.run("MATCH (:Alias)-[r:ALIAS_OF]->(:Person {person_id:'usr_001'}) DELETE r")
    print("removed", before, "alias links from usr_001")