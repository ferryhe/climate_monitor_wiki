import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from climate_delivery.errors import LockStateError
from climate_registry import display, owner_checks
from climate_registry.cli import main
from climate_registry.errors import RegistryBuildError, RegistryInputError, RegistryLockError
from climate_registry.publication import public_revision
from test_owner_checks import _manifest
from test_verified_publication import _database, _pdf_pair


def _sha(database):
    return hashlib.sha256(database.read_bytes()).hexdigest()


def _count_runs(database):
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as reader:
        return reader.execute("SELECT count(*) FROM meeting_check_runs").fetchone()[0]


@pytest.fixture
def registry(tmp_path):
    database = _database(tmp_path)
    _pdf_pair(database)
    fields = {"name": "IAIS Annual Conference 2027", "raw_date": "10–12 June 2027",
              "start_date": "2027-06-10", "end_date": "2027-06-12", "date_precision": "day"}
    dates = [_manifest(database, kind="pdf_meeting", identity=key, occurrence=f"{key}-occ", fields=fields,
                       body=f'{fields["name"]}\n{fields["raw_date"]}') for key in ("target", "source")]
    articles = [_manifest(database), _manifest(database, identity="unchecked", occurrence="core:unchecked")]
    return database, dates, articles


def test_date_batch_binds_both_fingerprints_between_native_writers(registry, tmp_path, monkeypatch):
    database, dates, articles = registry
    ingest = owner_checks.ingest_owner_check
    queue = tmp_path / "queue"
    backups = tmp_path / "date-backups"
    frozen_sha = _sha(database)
    with ThreadPoolExecutor(1) as actor:
        first = actor.submit(ingest, database, articles[0], queue_dir=queue,
                             backup_dir=tmp_path / "first-backups", apply=True).result()
        assert first["status"] == "staged"
        assert "committed_database_sha256" not in first
        baseline_sha = _sha(database)
        assert baseline_sha != frozen_sha
        with pytest.raises(RegistryLockError, match="does not match the expected SHA-256"):
            ingest(database, dates, queue_dir=queue, backup_dir=backups, apply=True,
                   expected_database_sha256=frozen_sha)
        assert _sha(database) == baseline_sha and _count_runs(database) == 0
        assert not backups.exists()

        revision = public_revision(database)
        fingerprints = []
        real_fingerprint = owner_checks._owner_database_fingerprint

        def probe_fingerprint(path):
            fingerprint = real_fingerprint(path)
            for writer_queue, error, message in (
                (queue, LockStateError, "already owned: intake-writer"),
                (tmp_path / "alternate-queue", RegistryLockError, "registry update is locked"),
            ):
                with pytest.raises(error, match=message):
                    actor.submit(ingest, database, articles[1], queue_dir=writer_queue,
                                 backup_dir=tmp_path / "blocked-backups", apply=True).result()
            fingerprints.append((fingerprint, _count_runs(path)))
            return fingerprint

        monkeypatch.setattr(owner_checks, "_owner_database_fingerprint", probe_fingerprint)
        receipt = ingest(database, dates, queue_dir=queue, backup_dir=backups, apply=True,
                         expected_database_sha256=baseline_sha)
        committed = receipt["committed_database_sha256"]
        assert fingerprints == [(baseline_sha, 0), (committed, 2)]
        assert committed == _sha(database) and committed != baseline_sha
        assert not owner_checks._sqlite_sidecars(database) and not (tmp_path / "blocked-backups").exists()
        assert receipt["status"] == "staged" and len(receipt["results"]) == 2
        assert len(list(backups.iterdir())) == 1
        backup = Path(receipt["backup_path"])
        assert _count_runs(backup) == 0 and public_revision(backup) == revision
        with closing(sqlite3.connect(database)) as reader:
            for manifest, result in zip(dates, receipt["results"]):
                occurrence = manifest["observations"][0]["target"]
                assert reader.execute(
                    """SELECT r.latest_candidate_sha256, r.published_candidate_sha256,
                              a.occurrence_id, a.source_revision_sha256
                       FROM registry_publication r
                       JOIN meeting_check_attempts a ON a.run_id = ?
                       WHERE r.entity_kind = 'pdf_meeting' AND r.entity_id = ?""",
                    (result["run_id"], manifest["plan"]["entity_id"]),
                ).fetchone() == (result["candidate_sha256"], None,
                                 occurrence["occurrence_id"], occurrence["source_revision_sha256"])
        assert public_revision(database) == revision

        second = actor.submit(ingest, database, articles[1], queue_dir=queue,
                              backup_dir=tmp_path / "second-backups", apply=True).result()
        assert second["status"] == "staged" and _sha(database) != committed
        assert receipt["committed_database_sha256"] == committed and _count_runs(database) == 2


def test_bound_ingest_rejects_real_write_ahead_log_before_backup(registry, tmp_path):
    database, dates, articles = registry
    queue = tmp_path / "queue"
    backups = tmp_path / "date-backups"
    with closing(sqlite3.connect(database)) as keeper:
        assert keeper.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        keeper.execute("SELECT count(*) FROM article_check_runs").fetchone()
        baseline_sha = _sha(database)
        result = owner_checks.ingest_owner_check(database, articles[0], queue_dir=queue,
                                                  backup_dir=tmp_path / "legacy-backups", apply=True)
        assert result["status"] == "staged" and _sha(database) == baseline_sha
        assert Path(f"{database}-wal").stat().st_size > 0
        with pytest.raises(RegistryInputError, match="SQLite sidecar files"):
            owner_checks.ingest_owner_check(database, dates, queue_dir=queue, backup_dir=backups,
                                             apply=True, expected_database_sha256=baseline_sha)
        assert _count_runs(database) == 0 and _sha(database) == baseline_sha and not backups.exists()
    assert not owner_checks._sqlite_sidecars(database)


def test_bound_ingest_distinguishes_rollback_from_a_successful_retry(registry, tmp_path, monkeypatch):
    database, dates, _ = registry
    baseline_sha = _sha(database)
    backups = tmp_path / "failed-backups"
    queue = tmp_path / "queue"

    def fail_refresh(connection):
        assert connection.execute("SELECT count(*) FROM meeting_check_runs").fetchone()[0] == 2
        raise RuntimeError("fixture display refresh failure")

    with monkeypatch.context() as fault:
        fault.setattr(display, "refresh_display", fail_refresh)
        with pytest.raises(RuntimeError, match="fixture display refresh failure"):
            owner_checks.ingest_owner_check(database, dates, queue_dir=queue, backup_dir=backups,
                                             apply=True, expected_database_sha256=baseline_sha)
    assert _sha(database) == baseline_sha and _count_runs(database) == 0
    [backup] = backups.iterdir()
    assert _count_runs(backup) == 0 and not owner_checks._sqlite_sidecars(database)
    result = owner_checks.ingest_owner_check(database, dates, queue_dir=queue, backup_dir=tmp_path / "retry",
                                             apply=True, expected_database_sha256=baseline_sha)
    assert result["committed_database_sha256"] == _sha(database) and _count_runs(database) == 2


def test_bound_ingest_flags_committed_write_when_reader_keeps_wal_open(registry, tmp_path, monkeypatch):
    database, dates, _ = registry
    with closing(sqlite3.connect(database)) as setup:
        assert setup.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    baseline_sha = _sha(database)
    assert not owner_checks._sqlite_sidecars(database)
    original_refresh = display.refresh_display
    backups = tmp_path / "date-backups"
    with closing(sqlite3.connect(database)) as reader:
        def hold_old_read_snapshot(connection):
            original_refresh(connection)
            reader.execute("BEGIN")
            assert reader.execute("SELECT count(*) FROM meeting_check_runs").fetchone()[0] == 0

        monkeypatch.setattr(display, "refresh_display", hold_old_read_snapshot)
        with pytest.raises(RegistryBuildError, match="may have committed.*before retrying.*SQLite sidecar"):
            owner_checks.ingest_owner_check(database, dates, queue_dir=tmp_path / "queue", backup_dir=backups,
                                             apply=True, expected_database_sha256=baseline_sha)
        assert _count_runs(database) == 2
        [backup] = backups.iterdir()
        assert _count_runs(backup) == 0
    assert _count_runs(database) == 2


def test_cli_bound_single_ingest_preserves_existing_output_and_idempotency(registry, tmp_path, capsys):
    database, _, articles = registry
    manifest_path = tmp_path / "single.json"
    manifest_path.write_text(json.dumps(articles[0]), encoding="utf-8")
    args = ["ingest-owner-check", "--database", str(database), "--input", str(manifest_path),
            "--queue-dir", str(tmp_path / "queue"), "--backup-dir", str(tmp_path / "backups")]
    baseline_sha = _sha(database)
    assert main(args) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["status"] == "dry_run" and "committed_database_sha256" not in dry
    assert main([*args, "--expected-database-sha256", baseline_sha]) == 2
    assert "requires apply" in json.loads(capsys.readouterr().out)["message"]
    assert main([*args, "--apply", "--expected-database-sha256", "bad"]) == 2
    assert "64 lowercase hex digits" in json.loads(capsys.readouterr().out)["message"]
    assert _sha(database) == baseline_sha and not (tmp_path / "backups").exists()

    assert main([*args, "--apply", "--expected-database-sha256", baseline_sha]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "staged" and applied["committed_database_sha256"] == _sha(database)
    assert Path(applied["backup_path"]).is_file()
    assert main([*args, "--apply", "--expected-database-sha256", _sha(database)]) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["status"] == "no-op" and repeated["backup_path"] is None
    assert repeated["committed_database_sha256"] == _sha(database)
