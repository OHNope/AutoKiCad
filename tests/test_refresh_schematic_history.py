"""A requested repository that has no local clone must not receive a successful refresh."""
from pathlib import Path
import subprocess
import sys


def test_absent_selected_clone_fails_before_contacting_github(tmp_path: Path):
    (tmp_path / "owner" / "present" / ".git").mkdir(parents=True)
    selected = tmp_path / "only.list"
    selected.write_text("owner/absent\n")
    script = Path(__file__).resolve().parents[1] / "benchmarks/schematic/refresh_history.py"
    result = subprocess.run([sys.executable, str(script), "--repos", str(tmp_path),
                             "--only", str(selected)], capture_output=True)
    assert result.returncode != 0
    assert not result.stdout
