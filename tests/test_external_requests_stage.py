"""The Requests runner stages sources at a fixed path length, whatever the checkout path."""
from __future__ import annotations

import pytest

from external_requests_eval import STAGE_CHARS, stage


@pytest.mark.parametrize("depth", [1, 6])
def test_staged_path_length_is_fixed_and_copies_are_exact(tmp_path, depth):
    source = tmp_path.joinpath(*["long-checkout-folder"] * depth, "src", "requests")
    source.mkdir(parents=True)
    (source / "utils.py").write_text("def select_proxy(url, proxies):\n    return None\n")
    (source / "notes.txt").write_text("not staged\n")
    staged = stage(source, tmp_path / "work")
    assert len(str(staged)) == STAGE_CHARS and staged.name == "requests"
    assert (staged / "utils.py").read_bytes() == (source / "utils.py").read_bytes()
    assert not (staged / "notes.txt").exists()


def test_too_long_temporary_folder_is_refused(tmp_path):
    source = tmp_path / "requests"
    source.mkdir()
    with pytest.raises(SystemExit, match="too long"):
        stage(source, tmp_path / ("x" * STAGE_CHARS))
