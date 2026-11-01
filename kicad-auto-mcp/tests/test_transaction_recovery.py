"""A process killed before the commit point recovers to the old file set, after it to the new."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from kicad_auto_mcp.core.errors import KicadAutoError
from kicad_auto_mcp.core.transaction import TXN_DIR, commit_files, recover

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.mark.parametrize("kill_after,expect", [(1, "old"), (3, "new")])
def test_killed_commit_recovers_to_one_side(tmp_path: Path, kill_after: int, expect: str) -> None:
    for name in ("a.txt", "manifest.json"):
        (tmp_path / name).write_text(f"old {name}", encoding="utf-8")
    script = textwrap.dedent(f"""
        import os
        from pathlib import Path
        import kicad_auto_mcp.core.transaction as tx
        real, count = tx.write_bytes_atomic, [0]
        def dying(path, data):
            count[0] += 1
            real(path, data)
            if count[0] == {kill_after}:
                os._exit(9)
        tx.write_bytes_atomic = dying
        root = Path({str(tmp_path)!r})
        tx.commit_files(root, "op-1", [(root / "a.txt", b"new a"), (root / "b.txt", b"new b")],
                        (root / "manifest.json", b"new manifest"))
    """)
    killed = subprocess.run([sys.executable, "-c", script], env={**os.environ, "PYTHONPATH": str(SRC)})
    assert killed.returncode == 9
    assert recover(tmp_path) == ("rolled_back" if expect == "old" else "committed")
    texts = {path.name: path.read_text(encoding="utf-8") for path in tmp_path.glob("*.*")
             if path.is_file()}
    if expect == "old":
        assert texts == {"a.txt": "old a.txt", "manifest.json": "old manifest.json"}
    else:
        assert texts == {"a.txt": "new a", "b.txt": "new b", "manifest.json": "new manifest"}
    assert not (tmp_path / TXN_DIR / "journal.json").exists()
    assert recover(tmp_path) is None


def test_a_failed_recovery_locks_the_root_until_repaired(tmp_path: Path) -> None:
    (tmp_path / TXN_DIR).mkdir()
    (tmp_path / TXN_DIR / "journal.json").write_text("{not json", encoding="utf-8")
    for _ in range(2):
        with pytest.raises(KicadAutoError) as refused:
            recover(tmp_path)
        assert refused.value.code == "workspace_recovery_required"


def test_an_exception_during_commit_leaves_the_old_files(tmp_path: Path, monkeypatch) -> None:
    import kicad_auto_mcp.core.transaction as tx
    (tmp_path / "a.txt").write_text("old", encoding="utf-8")
    real = tx.write_bytes_atomic

    def failing(path, data):
        if path.name == "manifest.json":
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(tx, "write_bytes_atomic", failing)
    with pytest.raises(KicadAutoError) as failed:
        commit_files(tmp_path, "op-2", [(tmp_path / "a.txt", b"new")],
                     (tmp_path / "manifest.json", b"m"))
    assert failed.value.code == "commit_failed"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "old"
    assert not (tmp_path / "manifest.json").exists()
