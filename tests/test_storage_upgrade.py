"""Opening a database written by an older LadybugDB storage version."""

from __future__ import annotations

import json
import shutil
from importlib.metadata import version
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


def test_known_runtime_storage_version_matches_a_new_file():
    if version("ladybug") not in recovery._STORAGE_VERSIONS:
        pytest.skip("unlisted runtime is probed")
    assert recovery._STORAGE_VERSIONS[version("ladybug")] == recovery._probe_storage_version()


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


def test_new_and_current_databases_are_not_preserved(tmp_path):
    db = tmp_path / "new.lbdb"
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is None
    with Engine(GragConfig(db_path=db)) as engine:
        assert engine.storage_backup is None
    assert _bundles(db) == []
