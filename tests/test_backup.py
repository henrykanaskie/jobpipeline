"""scripts/backup.sh with a fake pg_dump, and the alert for backups that stopped."""
import os
import subprocess
import time
from pathlib import Path

import pytest

from jobpipeline import screening

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup.sh"


@pytest.fixture
def run(tmp_path):
    backups, bin_dir = tmp_path / "backups", tmp_path / "bin"
    backups.mkdir()
    bin_dir.mkdir()

    def go(ok: bool) -> int:
        fake = bin_dir / "pg_dump"      # writes to the -f argument, then succeeds or fails
        fake.write_text('#!/bin/sh\nwhile [ "$1" != "-f" ]; do shift; done\n'
                        f'echo {"new" if ok else "half"} > "$2"\nexit {0 if ok else 1}\n')
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "BACKUP_DIR": str(backups)}
        return subprocess.run(["sh", str(SCRIPT), "--once"], env=env, capture_output=True).returncode
    return backups, go


def _old(folder, name, days):
    f = folder / name
    f.write_text("old")
    os.utime(f, (time.time() - days * 86400,) * 2)
    return f


def test_failed_dump_keeps_every_good_backup(run):
    backups, go = run
    _old(backups, "jobs-2026-01-01.sql.gz", 20)
    assert go(ok=True) == 0
    [today] = backups.iterdir()                       # the 20-day-old one was pruned
    assert today.read_text() == "new\n"
    old = _old(backups, "jobs-2026-01-02.sql.gz", 20)
    assert go(ok=False) != 0
    assert set(backups.iterdir()) == {today, old} and today.read_text() == "new\n"


def test_alert_when_backups_stop(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(screening.notify, "alert", alerts.append)
    monkeypatch.setattr(screening, "_backup_alerted", False)
    monkeypatch.setattr(screening, "_started", time.monotonic())
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    screening.check_backups()                         # new install: the first dump may still be running
    assert alerts == []
    monkeypatch.setattr(screening, "_started", time.monotonic() - 2 * 3600)
    screening.check_backups()
    screening.check_backups()
    assert len(alerts) == 1 and "No database backup exists" in alerts[0]
    f = _old(tmp_path, "jobs-2026-01-01.sql.gz", 0)
    screening.check_backups()                         # healthy again
    os.utime(f, (time.time() - 2 * 86400,) * 2)
    screening.check_backups()
    assert len(alerts) == 2 and "36 hours" in alerts[1]
