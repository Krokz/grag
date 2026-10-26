"""Rebuild v47.lbdb: a database written by LadybugDB 0.20.3 (storage version 47).

Run with ladybug==0.20.3 installed: python tests/fixtures/storage/make_v47.py
It holds the two shapes LadybugDB#1092 breaks under 0.22: an FTS index over
non-ASCII text and a node table with a non-ASCII STRING primary key.
"""

from pathlib import Path

import ladybug as lb

path = Path(__file__).with_name("v47.lbdb")
path.unlink(missing_ok=True)
db = lb.Database(str(path))
conn = lb.Connection(db)
conn.execute("INSTALL FTS")
conn.execute("LOAD EXTENSION FTS")
conn.execute("CREATE NODE TABLE Note(id STRING PRIMARY KEY, title STRING, body STRING)")
conn.execute("CREATE NODE TABLE Tag(name STRING PRIMARY KEY)")
for key, title, body in [
    ("plain", "Plain note", "ascii words only"),
    ("dash", "Dash note", "storage — one way"),
    ("cafe", "Café note", "résumé straße"),
]:
    conn.execute("CREATE (:Note {id: $id, title: $title, body: $body})", {"id": key, "title": title, "body": body})
for name in ("ascii", "naïve"):
    conn.execute("CREATE (:Tag {name: $name})", {"name": name})
conn.execute("CALL CREATE_FTS_INDEX('Note', 'grag_fts__Note', ['title', 'body'])")
conn.close()
db.close()
