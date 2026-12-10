"""Idle WAL checkpoints: a crash must only replay a short WAL tail."""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path

import pytest

from grag.config import GragConfig
from grag.core.engine import Engine, _version_tuple
from grag.core.errors import ConfigurationError

_POOL = 128 * 1024**2


def _cfg(tmp_path: Path, idle: float) -> GragConfig:
    return GragConfig(db_path=tmp_path / "g.lbdb", buffer_pool_size=_POOL, checkpoint_idle_s=idle)


def _wal(cfg: GragConfig) -> Path:
    return Path(f"{cfg.db_path}.wal")


def _wal_empty(cfg: GragConfig) -> bool:
    wal = _wal(cfg)
    return not wal.exists() or wal.stat().st_size == 0


def _wait(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _count_checkpoints(engine: Engine, monkeypatch, fail_first: int = 0) -> list[str]:
    calls: list[str] = []
    run = engine._run

    def wrapped(conn, cypher, params, **kwargs):
        if cypher == "CHECKPOINT":
            calls.append("CHECKPOINT")
            if len(calls) <= fail_first:
                raise RuntimeError("simulated checkpoint failure")
        return run(conn, cypher, params, **kwargs)

    monkeypatch.setattr(engine, "_run", wrapped)
    return calls


def test_writes_are_checkpointed_once_quiet_and_the_thread_exits(tmp_path):
    cfg = _cfg(tmp_path, 0.05)
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        engine.execute_write("CREATE (:Doc {id: 'a'})")
        assert _wait(lambda: engine._checkpointer is None)
        assert engine._wal_dirty_since is None
        assert _wal_empty(cfg)


def test_zero_idle_leaves_the_wal_to_close(tmp_path):
    cfg = _cfg(tmp_path, 0)
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        engine.execute_write("CREATE (:Doc {id: 'a'})")
        time.sleep(0.2)
        assert engine._checkpointer is None
        assert not _wal_empty(cfg)
    assert _wal_empty(cfg)


def test_memory_and_read_only_engines_never_start_a_checkpointer(tmp_path):
    with Engine(GragConfig(db_path=":memory:", buffer_pool_size=_POOL, checkpoint_idle_s=0.01)) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        assert engine._checkpointer is None
    cfg = _cfg(tmp_path, 0.01)
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
    with Engine(cfg, read_only=True) as engine:
        assert engine._checkpoint_idle_s == 0


def test_close_stops_a_pending_checkpointer(tmp_path):
    cfg = _cfg(tmp_path, 30)
    engine = Engine(cfg)
    engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
    thread = engine._checkpointer
    assert thread is not None and thread.is_alive()
    started = time.monotonic()
    engine.close()
    assert time.monotonic() - started < 5
    assert not thread.is_alive()
    assert _wal_empty(cfg)


def test_no_checkpoint_inside_an_open_transaction(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, 0.02)
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        assert _wait(lambda: engine._checkpointer is None)
        calls = _count_checkpoints(engine, monkeypatch)
        with engine.write_transaction():
            engine.execute_write("CREATE (:Doc {id: 'a'})")
            time.sleep(0.3)
            assert calls == []
        assert _wait(lambda: calls == ["CHECKPOINT"] and engine._checkpointer is None)


def test_continuous_writes_still_checkpoint_after_the_max_delay(tmp_path, monkeypatch):
    monkeypatch.setattr(Engine, "_CHECKPOINT_MAX_DELAY_S", 1.0)
    cfg = _cfg(tmp_path, 0.5)  # writes below are never quiet for 0.5 s
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        calls = _count_checkpoints(engine, monkeypatch)
        deadline = time.monotonic() + 8.0
        i = 0
        while len(calls) < 2 and time.monotonic() < deadline:
            engine.execute_write("CREATE (:Doc {id: $id})", {"id": str(i)})
            i += 1
            time.sleep(0.02)
        assert len(calls) >= 2


def test_reads_through_the_writer_do_not_checkpoint_an_empty_wal(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, 0.02)
    with Engine(cfg) as engine:
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
        assert _wait(lambda: engine._checkpointer is None)
        assert _wal_empty(cfg)
        calls = _count_checkpoints(engine, monkeypatch)
        engine.execute_write("CALL SHOW_INDEXES() RETURN *")
        assert _wait(lambda: engine._checkpointer is None)
        assert calls == []
        assert engine._wal_dirty_since is None


def test_a_failed_checkpoint_is_logged_and_retried(tmp_path, monkeypatch, caplog):
    cfg = _cfg(tmp_path, 0.02)
    with Engine(cfg) as engine:
        calls = _count_checkpoints(engine, monkeypatch, fail_first=1)
        with caplog.at_level(logging.WARNING, logger="grag"):
            engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY)")
            assert _wait(lambda: engine._checkpointer is None)
        assert calls == ["CHECKPOINT", "CHECKPOINT"]
        assert "WAL checkpoint failed (attempt 1)" in caplog.text
        assert engine._wal_dirty_since is None


def test_wal_size_threshold_checkpoints_at_commit(tmp_path):
    threshold = 64 * 1024
    cfg = _cfg(tmp_path, 0).model_copy(update={"wal_checkpoint_bytes": threshold})
    sizes = []
    with Engine(cfg) as engine:
        setting = engine.execute("CALL current_setting('checkpoint_threshold') RETURN *").rows
        assert setting == [[str(threshold)]]
        engine.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY, embedding FLOAT[384])")
        for i in range(60):  # ~3 KB of WAL per row
            engine.execute_write("CREATE (:Doc {id: $id, embedding: $v})", {"id": str(i), "v": [0.5] * 384})
            sizes.append(_wal(cfg).stat().st_size if _wal(cfg).exists() else 0)
    assert max(sizes) < 2 * threshold
    assert any(after < before for before, after in pairwise(sizes))


@pytest.mark.parametrize("idle", [0.05, 0])
def test_a_crash_after_quiet_embedding_writes_reopens_strictly(tmp_path, idle):
    """LadybugDB 0.20.x cannot replay FLOAT[] SET records from its WAL.

    With idle checkpoints a crash after the writes went quiet replays nothing;
    without them the same crash leaves a WAL that only grag recover can open
    on 0.20.x. Later runtimes replay it.
    """
    cfg = _cfg(tmp_path, idle)
    script = """
import os, sys, time
from grag.config import GragConfig
from grag.core.engine import Engine
e = Engine(GragConfig(db_path=sys.argv[1], buffer_pool_size=128*1024**2, checkpoint_idle_s=float(sys.argv[2])))
e.execute_write("CREATE NODE TABLE Doc(id STRING PRIMARY KEY, embedding FLOAT[384])")
for i in range(20):
    e.execute_write("CREATE (:Doc {id: $id})", {"id": str(i)})
    e.execute_write("MATCH (d:Doc {id: $id}) SET d.embedding = $v", {"id": str(i), "v": [i / 20.0] * 384})
deadline = time.monotonic() + 20
while e._checkpoint_idle_s and e._checkpointer is not None and time.monotonic() < deadline:
    time.sleep(0.02)
os._exit(73)
"""
    result = subprocess.run(  # noqa: S603 — fixed fixture script and argv paths
        [sys.executable, "-c", script, str(cfg.db_path), str(idle)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 73, result.stderr
    if idle:
        assert _wal_empty(cfg)
        with Engine(cfg) as engine:
            rows = engine.execute("MATCH (d:Doc) WHERE d.embedding IS NOT NULL RETURN count(d)").rows
        assert rows == [[20]]
    else:
        assert not _wal_empty(cfg)
        if _version_tuple(version("ladybug")) < (0, 22):
            with pytest.raises(ConfigurationError, match="replay failed"):
                Engine(cfg)
