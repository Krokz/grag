"""The Requests runner stages sources at a fixed path length, whatever the checkout path."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from external_requests_eval import STAGE_CHARS, stage


@pytest.fixture
def short_tmp():
    """A short temporary root: staging needs room under 96 characters.

    pytest's tmp_path is too long on macOS runners (/private/var/folders/...).
    """
    short = "/tmp"  # noqa: S108 - mkdtemp below creates a unique, private folder in it
    parent = short if os.name == "posix" and os.access(short, os.W_OK) else None
    base = Path(tempfile.mkdtemp(prefix="rq-", dir=parent))
    yield base
    shutil.rmtree(base, ignore_errors=True)


@pytest.mark.parametrize("depth", [1, 6])
def test_staged_path_length_is_fixed_and_copies_are_exact(tmp_path, short_tmp, depth):
    source = tmp_path.joinpath(*["long-checkout-folder"] * depth, "src", "requests")
    source.mkdir(parents=True)
    (source / "utils.py").write_text("def select_proxy(url, proxies):\n    return None\n")
    (source / "notes.txt").write_text("not staged\n")
    staged = stage(source, short_tmp / "work")
    assert len(str(staged)) == STAGE_CHARS and staged.name == "requests"
    assert (staged / "utils.py").read_bytes() == (source / "utils.py").read_bytes()
    assert not (staged / "notes.txt").exists()


def test_too_long_temporary_folder_is_refused(tmp_path):
    source = tmp_path / "requests"
    source.mkdir()
    with pytest.raises(SystemExit, match="too long"):
        stage(source, tmp_path / ("x" * STAGE_CHARS))


def _fake_requests(root):
    source = root / "src" / "requests"
    source.mkdir(parents=True)
    (source / "__version__.py").write_text('__version__ = "2.32.5"\n')
    (source / "utils.py").write_text('def select_proxy(url, proxies):\n    """Pick a proxy for a URL."""\n'
                                     '    return None\n\n\ndef iter_lines(response):\n    """Stream lines."""\n'
                                     '    return []\n')
    return source


def test_runs_own_their_storage_and_agree_across_roots_and_checkouts(tmp_path, short_tmp, monkeypatch):
    from external_requests_eval import diff, evaluate, identical

    short = _fake_requests(tmp_path / "a")
    long = _fake_requests(tmp_path.joinpath("b", *["much-longer-checkout"] * 4))
    reports = []
    base = short_tmp
    for name, source in (("t1", short), ("t1", long), ("t22", short)):
        root = base / name
        root.mkdir(exist_ok=True)
        shared = root / "grag-requests-2.32.5-stage"  # the old fixed name: never touched now
        shared.mkdir(exist_ok=True)
        (shared / "keep.txt").write_text("someone else's")
        monkeypatch.setattr(tempfile, "tempdir", str(root))
        reports.append(evaluate(source, budgets=(2000,), hops=(0,)))
        assert (shared / "keep.txt").read_text() == "someone else's"
        assert sorted(p.name for p in root.iterdir()) == ["grag-requests-2.32.5-stage"]  # own folder removed
    for other in reports[1:]:
        result = diff(reports[0], other)
        assert identical(result), result
    assert reports[0]["fixture_identity"].startswith("requests-") and len(reports[0]["results"]) == 30


def test_diff_reports_missing_duplicate_and_incompatible_rows():
    from external_requests_eval import diff, identical

    row = {"case": "c", "mode": "exact", "hops": 0, "budget": 2000, "prepack": True, "cited": True, "top1": True,
           "response_token_estimate": 10}
    base = {"requests_version": "2.32.5", "files": {"a": "1"}, "staged_path_chars": 96, "fixture_identity": "x",
            "settings": {}, "installed": "v", "results": [row]}
    assert identical(diff(base, base))
    other = {**base, "installed": "w", "results": [row, row, {**row, "case": "d"}]}
    result = diff(base, other)
    assert result["incompatible"] == ["installed"]
    assert result["duplicates_after"] == [["c", "exact", 0, 2000]] and result["missing_before"] == [["d", "exact", 0, 2000]]
    changed = diff(base, {**base, "results": [{**row, "cited": False, "response_token_estimate": 11}]})
    assert [c["metric"] for c in changed["metric_changes"]] == ["cited"]
    assert len(changed["token_estimate_changes"]) == 1 and not identical(changed)
