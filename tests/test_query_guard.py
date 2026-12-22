"""Unit tests for the read-only guard and LIMIT pushdown in grag.service."""

from __future__ import annotations

import pytest

from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.errors import CypherError, ReadOnlyViolation
from grag.service import _assert_read_only, _with_limit


@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (p:Person) RETURN p",
        # write keywords inside string literals / comments are not writes
        "MATCH (p:Person) WHERE p.name = 'Set Theory' RETURN p",
        "MATCH (p:Person) WHERE p.name = 'DROP TABLE' RETURN p",
        "MATCH (p:Person) RETURN p.name // a MERGE sounds nice",
        "/* CREATE nothing */ MATCH (p:Person) RETURN p",
        "MATCH (p:Person) RETURN p.name AS `set`",
        # known read procedures are allowed
        "CALL TABLE_INFO('Person') RETURN *",
        "CALL SHOW_TABLES() RETURN *",
        "CALL QUERY_FTS_INDEX('Doc', 'idx', $q, TOP := 5) RETURN node, score",
        "CALL QUERY_VECTOR_INDEX('Doc', 'idx', $q, 5) RETURN node, distance",
    ],
)
def test_reads_allowed(cypher):
    _assert_read_only(cypher)


@pytest.mark.parametrize(
    "cypher",
    [
        "CREATE (p:Person {name: 'x'})",
        "MATCH (p:Person) SET p.name = 'x'",
        "MATCH (p:Person) DELETE p",
        "MERGE (p:Person {name: 'x'})",
        "DROP TABLE Person",
        "LOAD EXTENSION FTS",
        # side-effecting procedures: underscores make \bCREATE\b miss these
        "CALL CREATE_VECTOR_INDEX('Doc', 'idx', 'embedding', metric := 'cosine')",
        "CALL DROP_FTS_INDEX('Doc', 'idx')",
        # a quote inside a backtick-quoted name does not open a string literal
        "MATCH (n) WITH n, 1 AS `'` SET n.t = 'x' WITH n, 2 AS `'` RETURN n",
        "RETURN 1 AS `\"`; DROP TABLE Person; RETURN 1 AS `\"`",
        "WITH 1 AS `'` LOAD FROM \"in.csv\" WITH x, 1 AS `'` RETURN x",
        "RETURN 1 AS `'`; COPY (MATCH (n) RETURN n) TO \"out.csv\"; RETURN 1 AS `'`",
    ],
)
def test_writes_rejected(cypher):
    with pytest.raises(ReadOnlyViolation):
        _assert_read_only(cypher)


def test_with_limit_appends():
    assert _with_limit("MATCH (n) RETURN n", 101) == "MATCH (n) RETURN n\nLIMIT 101"


def test_with_limit_strips_trailing_semicolon():
    assert _with_limit("MATCH (n) RETURN n;  ", 101) == "MATCH (n) RETURN n\nLIMIT 101"


def test_with_limit_respects_existing_limit():
    q = "MATCH (n) RETURN n LIMIT 5"
    assert _with_limit(q, 101) == q


def test_with_limit_ignores_limit_inside_string_literal():
    assert _with_limit("RETURN 'no limit here'", 101).endswith("\nLIMIT 101")


def test_with_limit_leaves_union_alone():
    q = "MATCH (a) RETURN a UNION MATCH (b) RETURN b"
    assert _with_limit(q, 101) == q


# --- engine enforcement, without the keyword guard in front ---------------------------


@pytest.fixture
def people(tmp_path):
    with Engine(GragConfig(db_path=tmp_path / "q.lbdb", max_read_conns=1)) as engine:
        engine.execute_write("CREATE NODE TABLE Person(id STRING PRIMARY KEY, name STRING)")
        engine.execute_write("CREATE (:Person {id: 'a', name: 'Ada'})")
        yield engine


def _names(engine):
    return engine.execute("MATCH (p:Person) RETURN p.name", read_only=True).rows


@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (p:Person) SET p.name = 'x' RETURN p.name",
        "CREATE (:Person {id: 'b'})",
        "MATCH (p:Person) DELETE p",
        "DROP TABLE Person",
    ],
)
def test_engine_refuses_writes_and_the_reader_stays_usable(people, cypher):
    with pytest.raises(ReadOnlyViolation):
        people.execute(cypher, read_only=True)
    assert _names(people) == [["Ada"]]


def test_engine_accepts_one_statement_so_the_transaction_cannot_be_ended(people):
    with pytest.raises(CypherError, match="multiple statements"):
        people.execute("COMMIT; MATCH (p:Person) SET p.name = 'x'; RETURN 1", read_only=True)
    assert _names(people) == [["Ada"]]


@pytest.mark.parametrize("cypher", ["MATCH (p:Person) RETURN p.nope", "nonsense", "RETURN 1/0"])
def test_failed_read_only_query_returns_its_connection(people, cypher):
    with pytest.raises(CypherError):
        people.execute(cypher, read_only=True)
    people.execute_write("MATCH (p:Person) SET p.name = 'Grace'")
    assert _names(people) == [["Grace"]]  # a new snapshot, not a leaked transaction


def test_reader_with_a_failed_rollback_is_replaced(people, monkeypatch):
    real = people._run

    def run(conn, cypher, params, **kwargs):
        if cypher == "ROLLBACK":
            raise CypherError("rollback broke")
        return real(conn, cypher, params, **kwargs)

    monkeypatch.setattr(people, "_run", run)
    assert _names(people) == [["Ada"]]
    monkeypatch.undo()
    assert people._readers.qsize() == people._readers_created == 1
    assert _names(people) == [["Ada"]]
