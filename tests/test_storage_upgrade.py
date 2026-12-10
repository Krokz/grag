"""Opening a database written by an older LadybugDB storage version."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from grag import recovery
from grag.config import GragConfig
from grag.core.engine import Engine
from grag.core.errors import GragError

FIXTURE = Path(__file__).parent / "fixtures" / "storage" / "v47.lbdb"
RUNTIME = recovery.runtime_storage_version()
newer_runtime = pytest.mark.skipif(RUNTIME <= 47, reason="the installed LadybugDB writes storage version 47")


def _copy(tmp_path: Path) -> Path:
    db = tmp_path / "old.lbdb"
    shutil.copyfile(FIXTURE, db)
    return db


def _bundles(db: Path) -> list[Path]:
    return sorted(db.parent.glob(f"{db.name}.pre-storage-v*"))


def test_fixture_and_header_reader():
    assert recovery.storage_version(FIXTURE) == 47
    assert recovery.storage_version(Path(__file__)) is None
    assert recovery.storage_version(FIXTURE.parent / "absent.lbdb") is None


def test_runtime_storage_version_matches_a_new_file(tmp_path):
    with Engine(GragConfig(db_path=tmp_path / "new.lbdb")):
        pass
    assert recovery.storage_version(tmp_path / "new.lbdb") == RUNTIME


@newer_runtime
def test_writable_open_preserves_the_original_files_first(tmp_path):
    db = _copy(tmp_path)
    original = db.read_bytes()
    with Engine(GragConfig(db_path=db)) as engine:
        bundle = engine.storage_backup
    assert bundle is not None and _bundles(db) == [bundle]
    assert (bundle / "database.lbdb").read_bytes() == original
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["status"] == "complete"
    assert (manifest["from_storage_version"], manifest["to_storage_version"]) == (47, RUNTIME)
    assert recovery.storage_version(db) == RUNTIME
    # The upgraded file is not preserved again.
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is None
    assert _bundles(db) == [bundle]


@newer_runtime
def test_backup_ignores_modules_in_the_working_directory(tmp_path, monkeypatch):
    # grag runs from project checkouts; their files must not shadow the stdlib.
    project = tmp_path / "project"
    project.mkdir()
    for name in ("inspect.py", "json.py"):
        (project / name).write_text("raise SystemExit('shadowed the standard library')\n")
    monkeypatch.chdir(project)
    db = _copy(tmp_path)
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is not None


@newer_runtime
def test_recovery_of_an_old_file_keeps_one_copy_of_the_originals(tmp_path):
    db = _copy(tmp_path)
    manifest = recovery.recover_database(GragConfig(db_path=db))
    bundle = Path(manifest["bundle"])
    assert manifest["status"] == "verified"
    assert (bundle / "original" / "database.lbdb").read_bytes() == FIXTURE.read_bytes()
    assert list(bundle.rglob("*.pre-storage-v*")) == []
    assert db.read_bytes() == FIXTURE.read_bytes()


@newer_runtime
def test_read_only_open_leaves_an_old_file_alone(tmp_path):
    db = _copy(tmp_path)
    with Engine(GragConfig(db_path=db), read_only=True) as engine:
        assert engine.storage_backup is None
    assert db.read_bytes() == FIXTURE.read_bytes()
    assert _bundles(db) == []


@newer_runtime
def test_failed_backup_refuses_the_open_and_keeps_the_file(tmp_path, monkeypatch):
    db = _copy(tmp_path)
    monkeypatch.setattr(recovery, "_worker", lambda args, timeout: {"ok": False, "error": "disk full"})
    with pytest.raises(GragError, match="disk full") as error:
        Engine(GragConfig(db_path=db))
    assert "unchanged" in error.value.hint
    assert db.read_bytes() == FIXTURE.read_bytes()
    manifest = json.loads((_bundles(db)[0] / "manifest.json").read_text())
    assert manifest["status"] == "failed"


FTS_DASH = "CALL QUERY_FTS_INDEX('Note', 'grag_fts__Note', '—') RETURN node.id"


def _fts_definitions(engine: Engine) -> list[str]:
    # The Linux extension also reports its built-in jieba dictionary path.
    return [Engine._FTS_BUILD_DEFAULTS.sub("", row["index_definition"])
            for row in engine.execute("CALL SHOW_INDEXES() RETURN *").as_dicts()
            if row["index_type"] == "FTS"]


@newer_runtime
def test_upgrade_rebuilds_fts_once_and_reports_non_ascii_keys(tmp_path, caplog):
    db = _copy(tmp_path)
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.execute(FTS_DASH).rows == [["dash"]]
        engine.execute_write("MATCH (n:Note {id: 'dash'}) SET n.body = 'ascii now'")
        assert engine.execute(FTS_DASH).rows == []
        assert engine._get_meta("storage_version") == str(RUNTIME)
        assert engine._get_meta("storage_rebuild_pending") == "{}"
        # The replayed definition keeps the original index options.
        assert _fts_definitions(engine) == [(
            "CALL CREATE_FTS_INDEX('Note', 'grag_fts__Note', ['title', 'body'], "
            "stemmer := 'english', stopWords := 'default');")]
    assert "Tag" in caplog.text and "grag export" in caplog.text
    assert "Rebuilt 1 full-text index(es)" in caplog.text
    caplog.clear()
    with Engine(GragConfig(db_path=db)):
        pass
    assert "Rebuilt" not in caplog.text and "Tag" not in caplog.text


@newer_runtime
def test_interrupted_rebuild_resumes_on_the_next_open(tmp_path, monkeypatch, caplog):
    db = _copy(tmp_path)
    real = Engine.execute_write

    def fail_create(self, cypher, params=None):
        if cypher.startswith("CALL CREATE_FTS_INDEX"):
            raise GragError("simulated crash")
        return real(self, cypher, params)

    monkeypatch.setattr(Engine, "execute_write", fail_create)
    with Engine(GragConfig(db_path=db)) as engine:
        assert _fts_definitions(engine) == []  # dropped, not yet recreated
        assert engine._get_meta("storage_version") is None
    assert "simulated crash" in caplog.text
    monkeypatch.setattr(Engine, "execute_write", real)
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.execute(FTS_DASH).rows == [["dash"]]
        assert engine._get_meta("storage_version") == str(RUNTIME)


@newer_runtime
def test_stale_index_errors_name_the_remedy(tmp_path):
    db = _copy(tmp_path)
    with Engine(GragConfig(db_path=db), read_only=True) as engine, pytest.raises(GragError) as stale_fts:
        engine.execute(FTS_DASH)
    with Engine(GragConfig(db_path=db)) as engine, pytest.raises(GragError) as stale_key:
        engine.execute("MATCH (t:Tag {name: $name}) RETURN t.name", {"name": "naïve"})
    for error in (stale_fts.value, stale_key.value):
        assert error.code == "index_stale"
        assert "grag import" in error.hint and "for writes" in error.hint


def test_new_database_records_its_storage_version(tmp_path):
    with Engine(GragConfig(db_path=tmp_path / "new.lbdb")) as engine:
        expected = str(RUNTIME) if RUNTIME >= Engine._REHASHED_STORAGE_VERSION else None
        assert engine._get_meta("storage_version") == expected


def test_new_and_current_databases_are_not_preserved(tmp_path):
    db = tmp_path / "new.lbdb"
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is None
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is None
    assert _bundles(db) == []


def test_replayed_fts_definition_drops_the_extension_build_dictionary_path():
    linux = ("CALL CREATE_FTS_INDEX('Note', 'grag_fts__Note', ['title', 'body'], stemmer := 'english', "
             "stopWords := 'default', jieba_dict_dir := '/Users/runner/work/ladybug/ladybug/extension/fts/build/dict');")
    assert Engine._FTS_BUILD_DEFAULTS.sub("", linux) == (
        "CALL CREATE_FTS_INDEX('Note', 'grag_fts__Note', ['title', 'body'], stemmer := 'english', "
        "stopWords := 'default');")
