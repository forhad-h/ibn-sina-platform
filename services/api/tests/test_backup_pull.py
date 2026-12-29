"""scripts/backup-pull.sh's clean-up of old copies (--prune-only needs no cluster; CI runs the pull itself)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta

from conftest import REPO

SCRIPT = REPO / "scripts" / "backup-pull.sh"


def _stamp(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%SZ")


def _copies(tmp_path, ages, enc_for=()):
    names = {}
    for age in ages:
        stamp = _stamp(age)
        dump = tmp_path / (f"ibn-sina-{stamp}.dump" + (".enc" if age in enc_for else ""))
        dump.write_bytes(b"x")
        (tmp_path / f"ibn-sina-{stamp}.dump.sha256").write_text(f"{'0' * 64}  ibn-sina-{stamp}.dump\n")
        names[age] = stamp
    return names


def _run(tmp_path, *args):
    return subprocess.run(["bash", str(SCRIPT), "--to", str(tmp_path), "--prune-only", *args],
                          capture_output=True, text=True, check=False)


def _left(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


def test_keep_days_drops_old_copies_and_their_checksums(tmp_path):
    names = _copies(tmp_path, [0.1, 3, 10, 40], enc_for={40})
    (tmp_path / "notes.txt").write_text("not ours")
    (tmp_path / "ibn-sina-manual.dump").write_bytes(b"not a name we write")
    r = _run(tmp_path, "--keep-days", "7")
    assert r.returncode == 0, r.stderr
    left = _left(tmp_path)
    assert f"ibn-sina-{names[3]}.dump" in left and f"ibn-sina-{names[3]}.dump.sha256" in left
    assert not any(names[10] in n or names[40] in n for n in left)
    assert "notes.txt" in left and "ibn-sina-manual.dump" in left  # only files the script writes
    assert r.stdout.count("dropped") == 2


def test_keep_counts_and_the_newest_copy_always_stays(tmp_path):
    names = _copies(tmp_path, [1, 2, 3, 4])
    assert _run(tmp_path, "--keep", "2").returncode == 0
    assert {n.split(".")[0] for n in _left(tmp_path)} == {f"ibn-sina-{names[1]}", f"ibn-sina-{names[2]}"}
    old = _copies(tmp_path, [100])  # even a newest copy older than the limit stays
    for p in tmp_path.iterdir():
        if old[100] not in p.name:
            p.unlink()
    assert _run(tmp_path, "--keep-days", "7").returncode == 0
    assert _left(tmp_path) == [f"ibn-sina-{old[100]}.dump", f"ibn-sina-{old[100]}.dump.sha256"]


def test_both_rules_and_bad_input(tmp_path):
    names = _copies(tmp_path, [1, 2, 20])
    assert _run(tmp_path, "--keep-days", "30", "--keep", "2").returncode == 0  # count drops the third
    assert not any(names[20] in n for n in _left(tmp_path))
    assert _run(tmp_path).returncode == 2  # --prune-only with no rule
    assert _run(tmp_path, "--keep", "0").returncode == 2
    assert _run(tmp_path, "--keep-days", "x").returncode == 2
    assert len(_left(tmp_path)) == 4
