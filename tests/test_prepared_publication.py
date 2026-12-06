"""Native sealed-generation handoff and activation tests."""

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from climate_delivery.errors import LockStateError
from climate_delivery.io import atomic_write_json, transaction_lock
from climate_registry import pdf_pipeline, prepared_publication as prepared
from climate_registry.errors import RegistryLockError
from climate_registry.persistent import _exclusive_database_lock
from climate_registry.publication import _approve, set_visibility, stage_entities
from test_registry_publication import _database


def _fail_reload(*_):
    raise TimeoutError("reload deferred in the source environment")


def _local_preparation(pipeline, tmp_path, *, expected_error="TimeoutError"):
    queue = tmp_path / "source-queue"
    queue.mkdir()
    (queue / "active.json").write_bytes(pipeline.active_pointer.read_bytes())
    source = pdf_pipeline.PdfIntakePipeline(queue, pipeline.database, pipeline.backup_dir,
        pipeline.runtime_wiki_dir, _fail_reload)
    receipt = source.refresh_publication()
    assert receipt["stage"] == "failed" and receipt["error"] == expected_error
    return source, receipt["prepared_generation"]


def _stage_sealed_package(pipeline, sealed, tmp_path):
    wiki = Path(sealed["wiki_artifact"])
    generation = pipeline.runtime_wiki_dir / "generations" / wiki.name
    snapshot = Path(sealed["registry_artifact"])
    knowledge = Path(sealed["knowledge_artifact"])
    incoming = generation.with_name(f".incoming-{generation.name}")
    incoming_frozen = snapshot.with_name(f".incoming-{snapshot.name}")
    generation.rename(tmp_path / f"native-{generation.name}")  # The fixture shares one runtime between machines.
    shutil.copytree(wiki, incoming)
    snapshot.rename(incoming_frozen)
    shutil.copyfile(knowledge, snapshot.with_name(f".incoming-{knowledge.name}"))
    return incoming, incoming_frozen


def _crash_during_adoption(pipeline, tmp_path, seal, expected):
    path = tmp_path / "old-seal.json"
    atomic_write_json(path, seal)
    code = '''import os, sys
from pathlib import Path
from climate_registry.pdf_pipeline import PdfIntakePipeline
from climate_registry.prepared_publication import install_prepared, load_seal
queue, database, backup, wiki, path = map(Path, sys.argv[1:6])
pipeline = PdfIntakePipeline(queue, database, backup, wiki, lambda _: os._exit(42))
install_prepared(pipeline, load_seal(path, sys.argv[6]), sys.argv[7], apply=True)
'''
    child = subprocess.run([sys.executable, "-c", code, str(pipeline.queue_dir), str(pipeline.database),
        str(pipeline.backup_dir), str(pipeline.runtime_wiki_dir), str(path),
        hashlib.sha256(path.read_bytes()).hexdigest(), expected], capture_output=True, timeout=30)
    assert child.returncode == 42, child.stderr.decode()
    pending = pipeline.pending_pointer.read_bytes()
    assert json.loads(pending) == seal["metadata"]
    return pending


def _api_client(pipeline, tmp_path, monkeypatch, responder):
    from fastapi.testclient import TestClient
    import api_server

    wiki, sources = responder.kb.wiki_dir, responder.kb.source_dir
    monkeypatch.setattr(api_server, "responder", responder)
    monkeypatch.setattr(api_server._wiki_static_files, "all_directories", [str(wiki)])
    monkeypatch.setattr(api_server, "WIKI_DIR", wiki)
    monkeypatch.setattr(api_server, "SOURCE_DIR", sources)
    monkeypatch.setattr(api_server, "PDF_RUNTIME_WIKI_DIR", pipeline.runtime_wiki_dir)
    monkeypatch.setattr(api_server, "RELOAD_TOKEN", "fixture-token")
    monkeypatch.setattr(api_server, "chat_access_store", None)
    monkeypatch.setenv("CLIMATE_CHAT_ACCESS_DB", str(tmp_path / "chat-access.sqlite3"))
    monkeypatch.setenv("CLIMATE_PDF_INTAKE_QUEUE_DIR", str(pipeline.queue_dir))
    monkeypatch.delenv("CLIMATE_INTAKE_QUEUE_DIR", raising=False)
    return TestClient(api_server.app), {"X-Reload-Token": "fixture-token"}


def _confirm_via_api(handoff, tmp_path, monkeypatch):
    from agentic_wiki import AgenticWikiResponder

    pipeline, expected, seal, _, _, _ = handoff
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    responder = AgenticWikiResponder(wiki, sources)
    responder.client = None
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, responder)

    def reload(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["pdf_projection"]["generation_id"] == generation

    pipeline.reload_chat = reload
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["chat_ready"]
    assert pipeline._active_projection()[1] == seal["metadata"]
    return pipeline, seal, responder, client, headers


def _commit_with_damaged_knowledge_and_lost_reply(handoff, tmp_path, monkeypatch):
    from agentic_wiki import AgenticWikiResponder

    pipeline, previous_sha, seal, _, _, _ = handoff
    predecessor = json.loads(pipeline.active_pointer.read_bytes())
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, AgenticWikiResponder(wiki, sources))
    metadata = seal["metadata"]
    knowledge = prepared._knowledge_path(Path(metadata["public_registry_snapshot"]))
    original = []

    def lose_reply(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200 and response.json()["pdf_projection"] == metadata
        assert not pipeline.pending_pointer.exists()
        original.append(knowledge.read_bytes())
        knowledge.write_bytes(original[0][:-1])
        raise TimeoutError("response was lost after the API committed")

    pipeline.reload_chat = lose_reply
    failure = prepared.install_prepared(pipeline, seal, previous_sha, apply=True)
    assert failure["stage"] == "failed" and failure["active_generation_verified"] is False
    assert failure["last_confirmed_generation"] == predecessor
    assert client.post("/api/reload", headers=headers).status_code == 409
    return failure, knowledge, original[0], client, headers


def _enqueue_pdf_cover(pipeline, document):
    from climate_monitor.pdf_intake import import_pdf_reports
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(document))
    canvas.drawString(50, 760, "Climate Risk Outlook")
    canvas.drawString(50, 740, document.name)
    canvas.showPage()
    canvas.save()
    bundle = import_pdf_reports([document])
    assert not bundle["articles"] and not bundle["calendar_items"]
    return pdf_pipeline.enqueue_pdf_batch(pipeline.queue_dir, bundle, repository_root=pipeline.repository_root)


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    database = _database(tmp_path, version=27)
    with sqlite3.connect(database) as connection:
        for sha in stage_entities(connection):
            _approve(connection, sha, {"basis": "approved handoff fixture"}, status="accepted_legacy")
    queue, runtime = tmp_path / "queue", tmp_path / "runtime"
    queue.mkdir()
    runtime.mkdir()
    calls = []

    def reload(generation):
        calls.append(generation)
        pending = json.loads((queue / "pending.json").read_text())
        assert pending["generation_id"] == generation
        atomic_write_json(queue / "active.json", pending)

    pipeline = pdf_pipeline.PdfIntakePipeline(queue, database, tmp_path / "backups", runtime, reload)
    monkeypatch.setenv("CLIMATE_REGISTRY_DB", str(database))
    monkeypatch.setenv("CLIMATE_REPOSITORY_COMMIT_SHA", "1" * 40)
    monkeypatch.delenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT", raising=False)
    assert pipeline.refresh_publication()["chat_ready"]
    expected = hashlib.sha256(pipeline.active_pointer.read_bytes()).hexdigest()
    set_visibility(database, "article", "a", False)
    previous = (queue / "public-refresh.json").read_bytes()

    pipeline.reload_chat = _fail_reload
    native = pipeline.refresh_publication()
    assert native["stage"] == "failed"
    native_receipt = (queue / "public-refresh.json").read_bytes()
    seal_path = tmp_path / "seal.json"
    sealed = prepared.seal_prepared(pipeline, seal_path)
    seal = prepared.load_seal(seal_path, sealed["seal_sha256"])
    assert (queue / "public-refresh.json").read_bytes() == native_receipt
    incoming, incoming_frozen = _stage_sealed_package(pipeline, sealed, tmp_path)
    (queue / "public-refresh.json").write_bytes(previous)
    pipeline.reload_chat = reload
    return pipeline, expected, seal, incoming, incoming_frozen, calls


def test_install_prepared_through_existing_writer_without_processing_queue(handoff, monkeypatch, capsys):
    from scripts import run_pdf_intake_writer as entry
    pipeline, expected, seal, incoming, frozen, calls = handoff
    receipt = pipeline.queue_dir / "public-refresh.json"
    previous = receipt.read_bytes()
    queued = pipeline.queue_dir / "queued" / "status.json"
    queued.parent.mkdir()
    queued.write_text('{"stage":"queued"}')
    manifest = pipeline.queue_dir / "seal.json"
    atomic_write_json(manifest, seal)
    sha = hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setattr(entry, "_pipeline", lambda: pipeline)
    monkeypatch.setattr(pipeline, "process_next", lambda: pytest.fail("unrelated queue processed"))

    for apply in (False, True, True):
        argv = ["writer", "--adopt-prepared", str(manifest), "--seal-sha256", sha,
                "--expected-active-sha256", expected]
        monkeypatch.setattr("sys.argv", argv + (["--apply"] if apply else []))
        assert entry.main() == 0
        result = json.loads(capsys.readouterr().out)
        if not apply:
            assert result["status"] == "validated"
            assert receipt.read_bytes() == previous and incoming.is_dir() and frozen.is_file()
        else:
            assert result["chat_ready"]
            assert pipeline._active_projection()[1] == seal["metadata"]
    assert len(calls) == 2  # The original active generation and one upload activation.
    assert queued.read_text() == '{"stage":"queued"}'
    archived = pipeline.queue_dir / "public-refresh-history" / (hashlib.sha256(previous).hexdigest() + ".json")
    assert archived.read_bytes() == previous
    assert not pipeline.pending_pointer.exists()


@pytest.mark.parametrize("change, reason", [
    ("extra", "file set"), ("page", "checksum"), ("symlink", "unsafe"),
    ("manifest", "checksum"), ("sqlite_payload", "byte-equivalent"),
    ("sqlite_counter", "header"), ("sqlite_page_layout", "registry database is unavailable|source layout"),
    ("sidecar", "sidecars"), ("wrong_version", "SQLite writer version"),
    ("pending", "another activation"), ("active", "expected predecessor"),
    ("same_revision_canonical", "byte-equivalent"), ("changed_revision", "revision changed"),
    ("missing_knowledge", "exactly one incoming or installed"), ("changed_knowledge", "knowledge checksum"),
])
def test_prepared_adoption_rejects_changes_without_changing_pointers(handoff, tmp_path, change, reason):
    pipeline, expected, seal, incoming, frozen, calls = handoff
    page = next(incoming.glob("*.md"))
    receipt = pipeline.queue_dir / "public-refresh.json"
    previous = receipt.read_bytes()
    active = pipeline.active_pointer.read_bytes()
    if change == "extra":
        (incoming / "unexpected.md").write_text("not sealed")
    elif change == "page":
        page.write_text("replaced")
    elif change == "symlink":
        genuine = tmp_path / "same.md"
        shutil.move(page, genuine)
        page.symlink_to(genuine)
    elif change == "manifest":
        (incoming / prepared.MANIFEST).write_text("{}")
    elif change == "sqlite_payload":
        with frozen.open("r+b") as file:
            file.seek(-1, 2)
            byte = file.read(1)[0]
            file.seek(-1, 2)
            file.write(bytes([byte ^ 1]))
    elif change in ("sqlite_counter", "sqlite_page_layout"):
        path, offset = (frozen, 95) if change == "sqlite_counter" else (pipeline.database, 17)
        with path.open("r+b") as file:
            file.seek(offset)
            file.write(b"\xff")
    elif change == "sidecar":
        Path(str(frozen) + "-wal").touch()
    elif change == "wrong_version":
        seal["sqlite_version"] += 1
    elif change == "pending":
        atomic_write_json(pipeline.pending_pointer, {"generation_id": "some-other-pending-generation"})
    elif change == "active":
        expected = "1" * 64
    elif change == "same_revision_canonical":
        with sqlite3.connect(pipeline.database) as connection:
            connection.execute("UPDATE article_versions SET last_seen='2026-09-02' WHERE article_id='a'")
    elif change == "missing_knowledge":
        prepared._knowledge_path(frozen).unlink()
    elif change == "changed_knowledge":
        with prepared._knowledge_path(frozen).open("ab") as knowledge:
            knowledge.write(b" ")
    else:
        set_visibility(pipeline.database, "article", "b", False)

    with pytest.raises((RuntimeError, ValueError), match=reason):
        prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert pipeline.active_pointer.read_bytes() == active
    assert receipt.read_bytes() == previous and incoming.is_dir() and frozen.is_file()
    assert len(calls) == 1


def test_prepared_adoption_recovers_partial_install_and_revalidates_after_failed_reload(handoff, monkeypatch):
    pipeline, expected, seal, incoming, frozen, calls = handoff
    active = pipeline.active_pointer.read_bytes()
    real_replace = prepared.atomic_replace
    reload = pipeline.reload_chat

    def no_space(source, destination):
        if source == incoming:
            raise OSError(errno.ENOSPC, "disk full while saving final directory")
        return real_replace(source, destination)

    with monkeypatch.context() as limited:
        limited.setattr(prepared, "atomic_replace", no_space)
        with pytest.raises(OSError, match="disk full"):
            prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert pipeline.active_pointer.read_bytes() == active and not frozen.exists() and incoming.is_dir()

    def unavailable(*_):
        raise TimeoutError("reload temporarily unavailable")

    pipeline.reload_chat = unavailable
    failed = prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert failed["stage"] == "failed" and failed["offline_adoption"]["seal"] == seal
    assert pipeline.active_pointer.read_bytes() == active and not pipeline.pending_pointer.exists()
    generation = Path(seal["metadata"]["path"])
    page = next(generation.glob("*.md"))
    previous = page.read_bytes()
    page.write_text("modified after registration")
    pipeline.reload_chat = reload
    waiting = pipeline.refresh_publication()
    assert waiting is None  # Observe the normal durable backoff before native retry.
    with pytest.raises(ValueError, match="checksum"):
        prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert pipeline.active_pointer.read_bytes() == active and len(calls) == 1
    page.write_bytes(previous)
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["chat_ready"]


def test_adoption_declines_contention_and_untrusted_seal(handoff, tmp_path):
    pipeline, expected, seal, incoming, frozen, calls = handoff
    with transaction_lock(pipeline.queue_dir, "intake-writer"):
        with pytest.raises(LockStateError):
            prepared.install_prepared(pipeline, seal, expected, apply=True)
    with _exclusive_database_lock(pipeline.database):
        with pytest.raises(RegistryLockError):
            prepared.install_prepared(pipeline, seal, expected, apply=True)
    path = tmp_path / "seal.json"
    with pytest.raises(ValueError, match="seal SHA-256 differs"):
        prepared.load_seal(path, "f" * 64)
    assert incoming.is_dir() and frozen.is_file() and len(calls) == 1


@pytest.mark.parametrize("damage", ["interrupted_render_output", "changed", "extra", "legacy_manifest"])
def test_seal_requires_complete_native_render_before_transfer(handoff, tmp_path, monkeypatch, damage):
    pipeline, expected, seal, _, _, _ = handoff
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["chat_ready"]
    set_visibility(pipeline.database, "article", "a", True)

    if damage == "interrupted_render_output":
        render = pdf_pipeline.render_runtime_registry

        def omit_page(generation, **kwargs):
            result = render(generation, **kwargs)
            assert len(result) > 1
            (generation / next(iter(result))).unlink()
            return result

        monkeypatch.setattr(pdf_pipeline, "render_runtime_registry", omit_page)
    elif damage == "legacy_manifest":
        write = pdf_pipeline._write_projection_manifest

        def legacy_manifest(generation, generation_id, **kwargs):
            kwargs.pop("rendered_pages")
            return write(generation, generation_id, **kwargs)

        monkeypatch.setattr(pdf_pipeline, "_write_projection_manifest", legacy_manifest)

    rejection_before_reload = damage in {"interrupted_render_output", "legacy_manifest"}
    source, native = _local_preparation(
        pipeline, tmp_path, expected_error="ValueError" if rejection_before_reload else "TimeoutError",
    )
    if rejection_before_reload:
        assert not source.pending_pointer.exists()
        assert source.active_pointer.read_bytes() == pipeline.active_pointer.read_bytes()
    directory = Path(native["path"])
    if damage == "changed":
        next(directory.glob("*.md")).write_text("changed before sealing")
    elif damage == "extra":
        (directory / "extra.md").write_text("added before sealing")
    path = tmp_path / "invalid-seal.json"
    with pytest.raises(ValueError, match="complete native render"):
        prepared.seal_prepared(source, path)
    assert not path.exists()


@pytest.mark.parametrize("mode", ["new_seal", "regular_writer", "foreign_pending", "committed_before_crash"])
def test_new_revision_reconciles_only_its_own_interrupted_adoption(handoff, tmp_path, mode):
    pipeline, expected, seal, _, _, calls = handoff
    original_predecessor = expected
    old_active = pipeline.active_pointer.read_bytes()
    pending = _crash_during_adoption(pipeline, tmp_path, seal, expected)
    if mode == "committed_before_crash":
        # Model the native API committing active just before pending cleanup.
        atomic_write_json(pipeline.active_pointer, seal["metadata"])
        old_active = pipeline.active_pointer.read_bytes()
        expected = hashlib.sha256(old_active).hexdigest()
    receipt = pipeline.queue_dir / "public-refresh.json"
    old_receipt = receipt.read_bytes()
    set_visibility(pipeline.database, "article", "a", True)
    set_visibility(pipeline.database, "article", "b", False)
    source, native = _local_preparation(pipeline, tmp_path)
    path = tmp_path / "new-seal.json"
    sealed = prepared.seal_prepared(source, path)
    new = prepared.load_seal(path, sealed["seal_sha256"])
    _stage_sealed_package(pipeline, sealed, tmp_path)
    metadata = new["metadata"]
    assert metadata["public_registry_revision"] != seal["metadata"]["public_registry_revision"]
    assert metadata["generation_id"] == native["generation_id"]
    with pytest.raises(ValueError, match="approved Registry revision changed"):
        prepared.install_prepared(pipeline, seal, original_predecessor, apply=True)

    if mode == "foreign_pending":
        atomic_write_json(pipeline.pending_pointer, {**seal["metadata"], "projection_kind": "web"})
        foreign = pipeline.pending_pointer.read_bytes()
        with pytest.raises(ValueError, match="another activation is pending"):
            prepared.install_prepared(pipeline, new, expected, apply=True)
        blocked = pipeline.process_next()
        assert blocked["stage"] == "failed" and "another activation is pending" in blocked["error"]
        assert pipeline.pending_pointer.read_bytes() == foreign and receipt.read_bytes() == old_receipt
        assert pipeline.active_pointer.read_bytes() == old_active
        return

    if mode == "regular_writer":
        queued = pipeline.queue_dir / "queued" / "status.json"
        queued.parent.mkdir()
        queued.write_text('{"stage":"queued"}')
        waiting = pipeline.process_next()
        assert waiting["stage"] == "awaiting_prepared" and waiting["active_generation_verified"] is True
        assert waiting["last_confirmed_generation"] == json.loads(old_active)
        assert queued.read_text() == '{"stage":"queued"}'
        assert not pipeline.pending_pointer.exists() and pipeline.active_pointer.read_bytes() == old_active
        assert pipeline.refresh_publication() is None
    else:
        assert prepared.install_prepared(pipeline, new, expected)["status"] == "validated"
        assert pipeline.pending_pointer.read_bytes() == pending and receipt.read_bytes() == old_receipt
        assert pipeline.active_pointer.read_bytes() == old_active

    assert prepared.install_prepared(pipeline, new, expected, apply=True)["chat_ready"]
    assert prepared.install_prepared(pipeline, new, expected, apply=True)["chat_ready"]
    assert pipeline._active_projection()[1] == metadata and not pipeline.pending_pointer.exists()
    assert calls[-1] == metadata["generation_id"] and len(calls) == 2
    for raw in (pending, old_receipt):
        history = pipeline.queue_dir / "public-refresh-history" / (hashlib.sha256(raw).hexdigest() + ".json")
        assert history.read_bytes() == raw


def test_same_revision_confirms_a_committed_generation_after_lost_cleanup(handoff, tmp_path):
    pipeline, expected, seal, _, _, calls = handoff
    _crash_during_adoption(pipeline, tmp_path, seal, expected)
    atomic_write_json(pipeline.active_pointer, seal["metadata"])
    with _exclusive_database_lock(pipeline.database), sqlite3.connect(pipeline.database) as connection:
        connection.execute("UPDATE article_versions SET last_seen='2026-09-02' WHERE article_id='a'")
    confirmation = pipeline.process_next()
    assert confirmation["chat_ready"] and confirmation["active_generation"] == seal["metadata"]
    assert not pipeline.pending_pointer.exists() and len(calls) == 1


@pytest.mark.parametrize("interruption", ["writer_restart", "lost_acknowledgment"])
@pytest.mark.parametrize("damage", ["knowledge", "manifest", "overlay", "frozen_registry"])
def test_lost_confirmation_keeps_unverified_active_and_pending_until_artifacts_are_restored(
        handoff, tmp_path, monkeypatch, interruption, damage):
    from agentic_wiki import AgenticWikiResponder

    pipeline, expected, seal, _, _, _ = handoff
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, AgenticWikiResponder(wiki, sources))
    predecessor = json.loads(pipeline.active_pointer.read_bytes())
    receipt = pipeline.queue_dir / "public-refresh.json"
    metadata = seal["metadata"]
    directory = Path(metadata["path"])
    frozen = Path(metadata["public_registry_snapshot"])
    affected = {"knowledge": prepared._knowledge_path(frozen), "manifest": directory / prepared.MANIFEST,
                "overlay": directory / "article-b.md", "frozen_registry": frozen}[damage]
    callbacks = []

    def damage_file():
        raw = affected.read_bytes()
        affected.write_bytes(raw[:-1])
        return raw

    def confirm(generation):
        prepared_receipt, pending = receipt.read_bytes(), pipeline.pending_pointer.read_bytes()
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200 and response.json()["pdf_projection"] == metadata
        original = None
        if interruption == "lost_acknowledgment":
            pipeline.pending_pointer.write_bytes(pending)
            original = damage_file()
        callbacks.append((prepared_receipt, pending, original))
        if interruption == "lost_acknowledgment":
            raise TimeoutError("response was lost after the API committed")

    pipeline.reload_chat = confirm
    result = prepared.install_prepared(pipeline, seal, expected, apply=True)
    active = pipeline.active_pointer.read_bytes()
    old_receipt, pending, original = callbacks[0]
    if interruption == "writer_restart":
        assert result["chat_ready"]
        receipt.write_bytes(old_receipt)
        pipeline.pending_pointer.write_bytes(pending)
        original = damage_file()
        result = pipeline.process_next()
    assert result["stage"] == "failed" and not result["chat_ready"] and not result["active_generation_verified"]
    assert result["active_generation"] == metadata and result["last_confirmed_generation"] == predecessor
    assert result["confirmation_error"] and result["offline_adoption"]["seal"] == seal
    assert pipeline.active_pointer.read_bytes() == active and pipeline.pending_pointer.read_bytes() == pending
    failure = receipt.read_bytes()

    affected.write_bytes(original)
    recovered = pipeline.process_next()
    assert recovered["chat_ready"] and recovered["active_generation_verified"]
    assert recovered["active_generation"] == metadata and len(callbacks) == 1
    assert pipeline.active_pointer.read_bytes() == active and not pipeline.pending_pointer.exists()
    digest = hashlib.sha256(failure).hexdigest()
    assert recovered["recovered_failure_sha256"] == digest
    assert (pipeline.queue_dir / "public-refresh-history" / f"{digest}.json").read_bytes() == failure


def test_lost_acknowledgment_still_confirms_an_intact_offline_publication(handoff):
    pipeline, expected, seal, _, _, calls = handoff
    activate = pipeline.reload_chat

    def lost_acknowledgment(generation):
        activate(generation)
        raise TimeoutError("response was lost after the API committed")

    pipeline.reload_chat = lost_acknowledgment
    result = prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert result["chat_ready"] and result["active_generation_verified"]
    assert result["active_generation"] == seal["metadata"] and len(calls) == 2
    assert not pipeline.pending_pointer.exists()


@pytest.mark.parametrize("wait_for_preparation", [True, False])
def test_supersession_carries_unverified_active_and_last_confirmation_through_next_adoption(
        handoff, tmp_path, monkeypatch, wait_for_preparation):
    failure, _, _, client, headers = _commit_with_damaged_knowledge_and_lost_reply(handoff, tmp_path, monkeypatch)
    pipeline, _, old, _, _, _ = handoff
    old_active = pipeline.active_pointer.read_bytes()
    receipt = pipeline.queue_dir / "public-refresh.json"
    failed_receipt = receipt.read_bytes()
    original_confirmation = failure["last_confirmed_generation"]

    set_visibility(pipeline.database, "article", "a", True)
    if wait_for_preparation:
        first_wait = pipeline.process_next()
        assert first_wait["stage"] == "awaiting_prepared" and first_wait["active_generation_verified"] is False
        assert first_wait["last_confirmed_generation"] == original_confirmation
    set_visibility(pipeline.database, "article", "b", False)
    if wait_for_preparation:
        second_wait = pipeline.process_next()
        assert second_wait["stage"] == "awaiting_prepared" and second_wait["active_generation_verified"] is False
        assert second_wait["last_confirmed_generation"] == original_confirmation
        assert second_wait["confirmation_error"] == failure["confirmation_error"]
        assert pipeline.process_next() is None

    source, _ = _local_preparation(pipeline, tmp_path)
    path = tmp_path / "next-seal.json"
    sealed = prepared.seal_prepared(source, path)
    next_seal = prepared.load_seal(path, sealed["seal_sha256"])
    _stage_sealed_package(pipeline, sealed, tmp_path)
    expected = hashlib.sha256(old_active).hexdigest()
    preparations = []

    def unavailable(_):
        preparations.append(json.loads(receipt.read_bytes()))
        raise TimeoutError("next generation did not switch")

    pipeline.reload_chat = unavailable
    rejected = prepared.install_prepared(pipeline, next_seal, expected, apply=True)
    assert rejected["stage"] == "failed" and rejected["active_generation_verified"] is False
    for state in (preparations[0], rejected):
        assert state["active_generation"] == old["metadata"]
        assert state["active_generation_verified"] is False
        assert state["last_confirmed_generation"] == original_confirmation
        assert state["confirmation_error"] == failure["confirmation_error"]
    history = pipeline.queue_dir / "public-refresh-history"
    assert (history / f"{hashlib.sha256(failed_receipt).hexdigest()}.json").read_bytes() == failed_receipt
    assert pipeline.active_pointer.read_bytes() == old_active

    def acknowledge(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200 and response.json()["pdf_projection"] == next_seal["metadata"]

    pipeline.reload_chat = acknowledge
    confirmed = prepared.install_prepared(pipeline, next_seal, expected, apply=True)
    assert confirmed["chat_ready"] and confirmed["active_generation_verified"]
    assert confirmed["active_generation"] == next_seal["metadata"]


@pytest.mark.parametrize("wait_already_recorded", [False, True])
def test_pdf_queue_does_not_confirm_an_unverified_offline_active_generation(
        handoff, tmp_path, monkeypatch, wait_already_recorded):
    failure, knowledge, original, _, _ = _commit_with_damaged_knowledge_and_lost_reply(handoff, tmp_path, monkeypatch)
    pipeline, _, seal, _, _, _ = handoff
    pipeline.reload_chat = lambda *_: pytest.fail("committed publication replayed HTTP reload")
    if wait_already_recorded:
        set_visibility(pipeline.database, "article", "b", False)
        assert pipeline.process_next()["stage"] == "awaiting_prepared"
        set_visibility(pipeline.database, "article", "b", True)
        waiting = pipeline.process_next()
        assert waiting["stage"] == "awaiting_prepared" and waiting["active_generation_verified"] is False
        assert waiting["public_registry_revision"] == seal["metadata"]["public_registry_revision"]
        assert pipeline.refresh_publication()["active_generation_verified"] is False

    batch = _enqueue_pdf_cover(pipeline, tmp_path / "cover.pdf")
    outcome = pipeline.process_next()
    assert outcome == pdf_pipeline.read_pdf_batch(pipeline.queue_dir, batch["batch_id"])
    assert outcome["stage"] == "failed" and not outcome["chat_ready"]
    assert outcome["target_public_registry_revision"] == seal["metadata"]["public_registry_revision"]
    assert outcome["public_registry_revision"] is None
    assert pipeline._active_projection()[1] == failure["active_generation"]

    if wait_already_recorded:
        return

    knowledge.write_bytes(original)
    recovered = pipeline.process(batch["batch_id"])
    assert recovered["chat_ready"] and recovered["generation_id"] == seal["metadata"]["generation_id"]
    next_batch = _enqueue_pdf_cover(pipeline, tmp_path / "later-cover.pdf")
    assert pipeline.refresh_publication() is None
    idle = pipeline.process_next()
    assert idle["batch_id"] == next_batch["batch_id"] and idle["chat_ready"]
    assert idle["generation_id"] == seal["metadata"]["generation_id"]


@pytest.mark.parametrize("resume_with", ["writer", "same_seal"])
def test_roundtrip_reconfirms_exact_active_files_and_releases_pdf_queue(handoff, tmp_path, monkeypatch, resume_with):
    failure, knowledge, original, client, headers = _commit_with_damaged_knowledge_and_lost_reply(handoff, tmp_path, monkeypatch)
    pipeline, expected, seal, _, _, _ = handoff
    metadata = seal["metadata"]
    receipt = pipeline.queue_dir / "public-refresh.json"
    failed_raw = receipt.read_bytes()
    failed_sha = hashlib.sha256(failed_raw).hexdigest()
    archive = pipeline.queue_dir / "public-refresh-history" / f"{failed_sha}.json"
    for visible in (False, True):
        set_visibility(pipeline.database, "article", "b", visible)
        waiting = pipeline.process_next()
        assert waiting["stage"] == "awaiting_prepared" and not waiting["active_generation_verified"]
        assert waiting["last_confirmed_generation"] == failure["last_confirmed_generation"]
    waiting_raw = receipt.read_bytes()
    assert archive.read_bytes() == failed_raw
    assert waiting["public_registry_revision"] == metadata["public_registry_revision"]

    knowledge.write_bytes(original)
    reload = client.post("/api/reload", headers=headers)
    assert reload.status_code == 200 and reload.json()["pdf_projection"] == metadata
    overlay = Path(metadata["path"]) / "article-b.md"
    original_overlay = overlay.read_bytes()
    overlay.write_bytes(original_overlay[:-1])
    assert not pipeline.process_next()["chat_ready"] and receipt.read_bytes() == waiting_raw
    with pytest.raises(ValueError, match="file set, size or checksum"):
        prepared.install_prepared(pipeline, seal, expected, apply=True)
    overlay.write_bytes(original_overlay)

    archive.write_bytes(failed_raw + b"\n")
    assert not pipeline.process_next()["chat_ready"] and receipt.read_bytes() == waiting_raw
    with pytest.raises(ValueError, match="archive.*checksum"):
        prepared.install_prepared(pipeline, seal, expected)
    archive.write_bytes(failed_raw)
    assert prepared.install_prepared(pipeline, seal, expected)["status"] == "validated"
    assert receipt.read_bytes() == waiting_raw
    substitute = {**seal, "canonical_sha256": "0" * 64}
    with pytest.raises(ValueError, match="registered preparation differs"):
        prepared.install_prepared(pipeline, substitute, expected, apply=True)

    pipeline.reload_chat = lambda *_: pytest.fail("exact committed recovery replayed HTTP reload")
    restored = (pipeline.process_next() if resume_with == "writer"
                else prepared.install_prepared(pipeline, seal, expected, apply=True))
    assert restored["chat_ready"] and restored["active_generation_verified"]
    assert restored["active_generation"] == metadata and restored["recovered_failure_sha256"] == failed_sha
    assert archive.read_bytes() == failed_raw
    confirmed = receipt.read_bytes()
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["chat_ready"]
    assert receipt.read_bytes() == confirmed

    batch = _enqueue_pdf_cover(pipeline, tmp_path / "after-recovery.pdf")
    result = pipeline.process_next()
    assert result == pdf_pipeline.read_pdf_batch(pipeline.queue_dir, batch["batch_id"])
    assert result["chat_ready"] and result["generation_id"] == metadata["generation_id"]


def test_pdf_queue_can_reconcile_repaired_generation_on_first_poll_after_approval_returns(handoff, tmp_path, monkeypatch):
    _, knowledge, original, client, headers = _commit_with_damaged_knowledge_and_lost_reply(handoff, tmp_path, monkeypatch)
    pipeline, _, seal, _, _, _ = handoff
    set_visibility(pipeline.database, "article", "b", False)
    assert pipeline.process_next()["stage"] == "awaiting_prepared"
    set_visibility(pipeline.database, "article", "b", True)
    knowledge.write_bytes(original)
    reload = client.post("/api/reload", headers=headers)
    assert reload.status_code == 200 and reload.json()["pdf_projection"] == seal["metadata"]
    pipeline.reload_chat = lambda *_: pytest.fail("exact committed recovery replayed HTTP reload")

    batch = _enqueue_pdf_cover(pipeline, tmp_path / "first-poll.pdf")
    result = pipeline.process_next()
    assert result == pdf_pipeline.read_pdf_batch(pipeline.queue_dir, batch["batch_id"])
    assert result["chat_ready"] and result["generation_id"] == seal["metadata"]["generation_id"]


def test_reconciliation_can_cross_multiple_failed_adoptions_only_for_the_exact_active_predecessor(
        handoff, tmp_path, monkeypatch):
    first_failure, knowledge, original, client, headers = _commit_with_damaged_knowledge_and_lost_reply(
        handoff, tmp_path, monkeypatch)
    pipeline, expected, original_seal, _, _, _ = handoff
    active = original_seal["metadata"]
    active_raw = pipeline.active_pointer.read_bytes()
    active_sha = hashlib.sha256(active_raw).hexdigest()
    receipt = pipeline.queue_dir / "public-refresh.json"
    history = pipeline.queue_dir / "public-refresh-history"
    failures = [receipt.read_bytes()]
    successors = []

    set_visibility(pipeline.database, "article", "a", True)
    for visible in (False, True):
        set_visibility(pipeline.database, "article", "b", visible)
        waiting = pipeline.process_next()
        assert waiting["stage"] == "awaiting_prepared" and waiting["active_generation"] == active
        waiting_sha = hashlib.sha256(receipt.read_bytes()).hexdigest()
        source_root = tmp_path / str(visible)
        source_root.mkdir()
        source, _ = _local_preparation(pipeline, source_root)
        path = source_root / "seal.json"
        sealed = prepared.seal_prepared(source, path)
        successor = prepared.load_seal(path, sealed["seal_sha256"])
        _stage_sealed_package(pipeline, sealed, source_root)
        pipeline.reload_chat = _fail_reload
        failed = prepared.install_prepared(pipeline, successor, active_sha, apply=True)
        assert failed["stage"] == "failed" and failed["active_generation_verified"] is False
        assert failed["active_generation"] == active and failed["last_confirmed_generation"] == first_failure["last_confirmed_generation"]
        assert failed["offline_adoption"]["previous_receipt_sha256"] == waiting_sha
        successors.append(failed)
        failures.append(receipt.read_bytes())

    set_visibility(pipeline.database, "article", "a", False)
    assert pipeline.process_next()["stage"] == "awaiting_prepared"
    waiting_raw = receipt.read_bytes()
    waiting = json.loads(waiting_raw)
    knowledge.write_bytes(original)
    response = client.post("/api/reload", headers=headers)
    assert response.status_code == 200 and response.json()["pdf_projection"] == active
    pipeline.reload_chat = lambda *_: pytest.fail("recovery replayed HTTP activation")

    intermediate = history / f"{hashlib.sha256(failures[1]).hexdigest()}.json"
    intermediate.write_bytes(failures[1] + b"\n")
    assert not pipeline.process_next()["chat_ready"] and receipt.read_bytes() == waiting_raw
    with pytest.raises(ValueError, match="archived publication receipt checksum differs"):
        prepared.install_prepared(pipeline, original_seal, expected, apply=True)
    intermediate.write_bytes(failures[1])

    successor = successors[-1]
    for invalid in (
            {**successor, "active_generation": {**active, "manifest_sha256": "0" * 64}},
            {**successor, "offline_adoption": {**successor["offline_adoption"], "expected_active_sha256": "0" * 64}},
            {**successor, "stage": "chat_ready", "chat_ready": True},
    ):
        invalid_sha = prepared.archive_refresh_receipt(pipeline.queue_dir, json.dumps(invalid).encode())
        atomic_write_json(receipt, {**waiting, "superseded_receipt_sha256": invalid_sha})
        blocked = receipt.read_bytes()
        assert pipeline.process_next() is None and receipt.read_bytes() == blocked
        with pytest.raises(ValueError, match="expected predecessor"):
            prepared.install_prepared(pipeline, original_seal, expected, apply=True)
        assert pipeline.active_pointer.read_bytes() == active_raw
    receipt.write_bytes(waiting_raw)

    assert prepared.install_prepared(pipeline, original_seal, expected)["status"] == "validated"
    assert receipt.read_bytes() == waiting_raw
    restored = prepared.install_prepared(pipeline, original_seal, expected, apply=True)
    assert restored["chat_ready"] and restored["active_generation_verified"] and restored["active_generation"] == active
    assert restored["recovered_failure_sha256"] == hashlib.sha256(failures[0]).hexdigest()
    confirmed = receipt.read_bytes()
    assert prepared.install_prepared(pipeline, original_seal, expected, apply=True)["chat_ready"]
    assert receipt.read_bytes() == confirmed and pipeline.active_pointer.read_bytes() == active_raw
    for raw in failures:
        assert (history / f"{hashlib.sha256(raw).hexdigest()}.json").read_bytes() == raw
    batch = _enqueue_pdf_cover(pipeline, tmp_path / "after-recovery.pdf")
    result = pipeline.process_next()
    assert result == pdf_pipeline.read_pdf_batch(pipeline.queue_dir, batch["batch_id"])
    assert result["chat_ready"] and result["generation_id"] == active["generation_id"]


@pytest.mark.parametrize("damage", ["knowledge", "manifest", "overlay", "frozen_registry"])
def test_writer_rechecks_confirmed_offline_files_before_pdf_ready(handoff, tmp_path, monkeypatch, damage):
    pipeline, seal, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    metadata = seal["metadata"]
    active = pipeline.active_pointer.read_bytes()
    receipt = pipeline.queue_dir / "public-refresh.json"
    confirmed = receipt.read_bytes()
    older = _enqueue_pdf_cover(pipeline, tmp_path / "previously-ready.pdf")
    older_status = pipeline.process_next()
    assert older_status["chat_ready"] and older_status["generation_id"] == metadata["generation_id"]
    frozen = Path(metadata["public_registry_snapshot"])
    directory = Path(metadata["path"])
    path = {"knowledge": prepared._knowledge_path(frozen), "manifest": directory / prepared.MANIFEST,
            "overlay": directory / "article-b.md", "frozen_registry": frozen}[damage]
    original = path.read_bytes()
    path.write_bytes(original[:-1])
    pipeline.reload_chat = lambda *_: pytest.fail("readiness verification requested an HTTP replay")
    with monkeypatch.context() as idle:
        idle.setattr(prepared, "_verified_committed_preparation", lambda *_: pytest.fail("idle poll checked installed files"))
        assert pipeline.process_next() is None

    batch = _enqueue_pdf_cover(pipeline, tmp_path / "while-unavailable.pdf")
    failed = pipeline.process_next()
    assert failed == pdf_pipeline.read_pdf_batch(pipeline.queue_dir, batch["batch_id"])
    assert failed["stage"] == "failed" and not failed["chat_ready"] and failed["error"]
    assert failed.get("public_registry_revision") is None and not pipeline.process(older["batch_id"])["chat_ready"]
    assert pdf_pipeline.read_pdf_batch(pipeline.queue_dir, older["batch_id"]) == older_status
    assert pipeline.active_pointer.read_bytes() == active and receipt.read_bytes() == confirmed

    path.write_bytes(original)
    acknowledged = client.post("/api/reload", headers=headers)
    assert acknowledged.status_code == 200 and acknowledged.json()["pdf_projection"] == metadata
    ready = pipeline.process(batch["batch_id"])
    assert ready["chat_ready"] and ready["stage"] == "chat_ready" and ready["generation_id"] == metadata["generation_id"]
    assert pipeline.process(older["batch_id"]) == older_status
    assert pipeline.active_pointer.read_bytes() == active and receipt.read_bytes() == confirmed


def test_acknowledgment_does_not_confirm_files_changed_after_chat_validation(handoff, tmp_path, monkeypatch):
    from agentic_wiki import AgenticWikiResponder

    pipeline, expected, seal, _, _, _ = handoff
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, AgenticWikiResponder(wiki, sources))
    metadata = seal["metadata"]
    artifact = prepared._knowledge_path(Path(metadata["public_registry_snapshot"]))
    original = []

    def acknowledge(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200 and response.json()["pdf_projection"] == metadata
        original.append(artifact.read_bytes())
        artifact.write_bytes(original[0][:-1])

    pipeline.reload_chat = acknowledge
    failed = prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert failed["stage"] == "failed" and not failed["chat_ready"] and not failed["active_generation_verified"]
    assert failed["active_generation"] == metadata and "checksum" in failed["confirmation_error"]
    artifact.write_bytes(original[0])
    result = pipeline.process_next()
    assert result["chat_ready"] and result["active_generation_verified"] and len(original) == 1


def test_pdf_verification_rejects_files_changed_during_the_registry_check(handoff, tmp_path, monkeypatch):
    pipeline, seal, _, _, _ = _confirm_via_api(handoff, tmp_path, monkeypatch)
    original_validation = pdf_pipeline.approved_projection_snapshot
    artifact = prepared._knowledge_path(Path(seal["metadata"]["public_registry_snapshot"]))
    original = artifact.read_bytes()

    def validate_then_change(*args, **kwargs):
        snapshot = original_validation(*args, **kwargs)
        artifact.write_bytes(original[:-1])
        return snapshot

    batch = _enqueue_pdf_cover(pipeline, tmp_path / "files-change-mid-check.pdf")
    with monkeypatch.context() as change:
        change.setattr(pdf_pipeline, "approved_projection_snapshot", validate_then_change)
        failed = pipeline.process_next()
    assert not failed["chat_ready"] and "files changed during confirmation" in failed["error"]
    artifact.write_bytes(original)
    assert pipeline.process(batch["batch_id"])["chat_ready"]


@pytest.mark.parametrize("damage", ["truncated", "missing", "non_object", "missing_binding"])
def test_invalid_offline_active_pointer_blocks_reload_startup_and_live_pdf_claims(handoff, tmp_path, monkeypatch, damage):
    import api_server
    from climate_registry import publication

    pipeline, seal, responder, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    previous_kb = responder.kb
    previous_directories = list(api_server._wiki_static_files.all_directories)
    active = pipeline.active_pointer.read_bytes()
    receipt = pipeline.queue_dir / "public-refresh.json"
    confirmed = receipt.read_bytes()
    older = _enqueue_pdf_cover(pipeline, tmp_path / "previously-ready.pdf")
    ready = pipeline.process_next()
    assert ready["chat_ready"] and ready["generation_id"] == seal["metadata"]["generation_id"]
    batch_status = pipeline.queue_dir / older["batch_id"] / "status.json"
    prior_batch = batch_status.read_bytes()
    set_visibility(pipeline.database, "article", "a", True)

    if damage == "truncated":
        pipeline.active_pointer.write_bytes(active[:len(active) // 2])
    elif damage == "missing":
        pipeline.active_pointer.unlink()
    elif damage == "non_object":
        pipeline.active_pointer.write_bytes(b"[]")
    else:
        unbound = json.loads(active)
        del unbound["kb_pages_sha256"]
        atomic_write_json(pipeline.active_pointer, unbound)

    def no_bulk(*args, **kwargs):
        pytest.fail("missing offline active publication triggered bulk rendering")

    code = '''from climate_registry import publication
def no_bulk(*args, **kwargs):
    raise AssertionError("unexpected bulk rendering after pointer damage")
publication.public_wiki_snapshot = no_bulk
import api_server
'''
    with monkeypatch.context() as invalid:
        invalid.setattr(publication, "public_wiki_snapshot", no_bulk)
        response = client.post("/api/reload", headers=headers)
        assert response.status_code == 409 and responder.kb is previous_kb
        assert api_server._wiki_static_files.all_directories == previous_directories
        env = {**os.environ, "CLIMATE_PDF_RUNTIME_WIKI_DIR": str(pipeline.runtime_wiki_dir), "WIKI_DIR": str(tmp_path / "wiki")}
        cold = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        assert cold.returncode != 0 and "offline publication" in cold.stderr
        assert "AssertionError: unexpected bulk rendering" not in cold.stderr
        assert not pipeline.process(older["batch_id"])["chat_ready"]
        batch = _enqueue_pdf_cover(pipeline, tmp_path / "while-invalid.pdf")
        assert not pipeline.process_next()["chat_ready"]
        assert batch_status.read_bytes() == prior_batch and receipt.read_bytes() == confirmed

    pipeline.active_pointer.write_bytes(active)
    assert client.post("/api/reload", headers=headers).json()["pdf_projection"] == seal["metadata"]
    set_visibility(pipeline.database, "article", "a", False)
    assert pipeline.process(older["batch_id"]) == ready
    assert batch_status.read_bytes() == prior_batch and receipt.read_bytes() == confirmed


def test_pending_registered_seal_cannot_load_as_native_with_missing_marker(handoff, tmp_path, monkeypatch):
    from agentic_wiki import AgenticWikiResponder

    pipeline, expected, seal, *_ = handoff
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    responder = AgenticWikiResponder(wiki, sources)
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, responder)
    old_pointer = pipeline.active_pointer.read_bytes()
    original = responder.kb
    responses = []

    def reload_with_missing_marker(generation):
        pending = json.loads(pipeline.pending_pointer.read_bytes())
        del pending["kb_pages_sha256"]
        pipeline.pending_pointer.write_text(json.dumps(pending))
        result = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        responses.append(result.status_code)
        if result.status_code == 409:
            raise RuntimeError("the registered seal marker is missing")

    pipeline.reload_chat = reload_with_missing_marker
    result = prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert responses == [409] and not result["chat_ready"]
    assert pipeline.active_pointer.read_bytes() == old_pointer and responder.kb is original


def test_native_successor_after_offline_failure_requires_current_confirmation(handoff, tmp_path, monkeypatch):
    pipeline, seal, responder, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    active = seal["metadata"]
    older = _enqueue_pdf_cover(pipeline, tmp_path / "historical.pdf")
    older_ready = pipeline.process_next()
    previous_raw = (pipeline.queue_dir / "public-refresh.json").read_bytes()
    knowledge = prepared._knowledge_path(Path(active["public_registry_snapshot"]))
    original = knowledge.read_bytes()
    knowledge.write_bytes(original[:-1])
    set_visibility(pipeline.database, "article", "a", True)
    pipeline.reload_chat = _fail_reload
    failed = pipeline.refresh_publication()
    assert failed["stage"] == "failed" and not failed["chat_ready"] and not failed["active_generation_verified"]
    assert failed["active_generation"] == active and failed["last_confirmed_generation"] == active
    digest = hashlib.sha256(previous_raw).hexdigest()
    assert (pipeline.queue_dir / "public-refresh-history" / f"{digest}.json").read_bytes() == previous_raw
    knowledge.write_bytes(original)

    changed = []

    def acknowledge_then_damage(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200
        candidate = response.json()["pdf_projection"]
        assert candidate["generation_id"] != active["generation_id"] and "kb_pages_sha256" not in candidate
        path = Path(candidate["path"]) / "article-b.md"
        original_page = path.read_bytes()
        path.write_bytes(original_page[:-1])
        changed.append((candidate, path, original_page))
        raise TimeoutError("reply lost after the native successor switched")

    pipeline.reload_chat = acknowledge_then_damage
    with monkeypatch.context() as later:
        later.setattr(pdf_pipeline, "_now", lambda: failed["retry_after"])
        unverified = pipeline.refresh_publication()
    candidate, path, original_page = changed[0]
    assert not unverified["chat_ready"] and not unverified["active_generation_verified"]
    assert unverified["active_generation"] == candidate and unverified["last_confirmed_generation"] == active

    arriving = _enqueue_pdf_cover(pipeline, tmp_path / "arriving-during-successor-failure.pdf")
    refused = pipeline.process(arriving["batch_id"])
    assert refused["stage"] == "failed" and refused["chat_ready"] is False
    assert "complete native render" in refused["error"]
    receipt_path = pipeline.queue_dir / "public-refresh.json"
    failure_raw = receipt_path.read_bytes()
    failure = json.loads(failure_raw)
    assert failure["active_generation_verified"] is False and failure["last_confirmed_generation"] == active

    path.write_bytes(original_page)
    recovered = pipeline.refresh_publication()
    assert recovered["chat_ready"] and recovered["active_generation_verified"] and recovered["active_generation"] == candidate
    assert recovered["offline_successor"] is True
    digest = hashlib.sha256(failure_raw).hexdigest()
    assert recovered["recovered_failure_sha256"] == digest
    assert (pipeline.queue_dir / "public-refresh-history" / f"{digest}.json").read_bytes() == failure_raw
    ready = pipeline.process(arriving["batch_id"])
    assert ready["chat_ready"] and ready["generation_id"] == candidate["generation_id"] and len(changed) == 1

    path.write_bytes(original_page[:-1])
    still_current = pipeline.process(arriving["batch_id"])
    assert still_current["stage"] == "failed" and still_current["chat_ready"] is False
    assert pdf_pipeline.read_pdf_batch(pipeline.queue_dir, arriving["batch_id"]) == ready
    newcomer = _enqueue_pdf_cover(pipeline, tmp_path / "arriving-after-successor-confirmation.pdf")
    assert pipeline.process(newcomer["batch_id"])["chat_ready"] is False
    path.write_bytes(original_page)
    assert pipeline.process(arriving["batch_id"]) == ready
    assert pipeline.process(newcomer["batch_id"])["chat_ready"] is True

    # The legitimate successor makes the old batch historical, with no scan of its retired files.
    knowledge.write_bytes(original[:-1])
    assert pipeline.process(older["batch_id"]) == older_ready
    assert client.post("/api/reload", headers=headers).json()["pdf_projection"] == candidate
    env = {**os.environ, "CLIMATE_PDF_RUNTIME_WIKI_DIR": str(pipeline.runtime_wiki_dir), "WIKI_DIR": str(tmp_path / "wiki")}
    cold = subprocess.run([sys.executable, "-c", "import api_server"], env=env, capture_output=True, text=True, timeout=30)
    assert cold.returncode == 0, cold.stderr
    assert responder.kb.public_registry_revision == candidate["public_registry_revision"]


def _enqueue_approved_web_fixture(pipeline, *, source_kind="search", published_date="2026-09-01"):
    from climate_registry.acquisition import freeze_acquisition_for_report, store_acquisition_batch
    from climate_registry.publication import _approve, digest, stage_entities
    from climate_registry.web_ingest_pipeline import enqueue_web_activation
    from test_issue112_acquisition import _batch, _item

    payload = _batch([_item(
        "https://example.test/actual-web-successor", published_date=published_date,
        discovery_kind=source_kind, discovery_ref="result-1" if source_kind == "search" else "site-1",
        discovery_search_ref="search-1" if source_kind == "search" else None,
    )])
    store_acquisition_batch(pipeline.database, payload)
    frozen = freeze_acquisition_for_report(pipeline.database, payload["batch_id"], report_date=payload["report_date"])
    with sqlite3.connect(pipeline.database) as connection:
        for sha in stage_entities(connection):
            _approve(connection, sha, {"basis": "approved Web fixture"}, status="accepted_legacy")
    return enqueue_web_activation(
        pipeline.queue_dir, pipeline.database, payload["batch_id"], frozen_payload_sha256=digest(frozen),
        repository_root=pipeline.repository_root,
    )


@pytest.mark.parametrize("source_kind", ["site", "search"])
def test_controlled_web_activation_preserves_unknown_date_and_rejects_false_claims(handoff, tmp_path, monkeypatch, source_kind):
    from climate_registry.web_ingest_pipeline import WebIngestPipeline, _status_path

    pipeline, seal, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    prior = seal["metadata"]
    job = _enqueue_approved_web_fixture(pipeline, source_kind=source_kind, published_date=None)
    request_path = _status_path(pipeline.queue_dir, job["batch_id"]).with_name("request.json")
    request_raw = request_path.read_bytes()
    request = json.loads(request_raw)
    item = request["web_items"][0]
    assert item["publication_date"] is None and item["publication_date_evidence"] == {}
    item.update(publication_date="2026-09-10", publication_date_evidence={
        "kind": "publisher", "url": "https://example.test/different-article", "text": "Published 10 September 2026",
    })
    request_path.write_text(json.dumps(request))
    reloads = []

    def reload_web(generation):
        result = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert result.status_code == 200, result.text
        reloads.append(result.json()["pdf_projection"])

    pipeline.reload_chat = reload_web
    rejected = pipeline.process_next()
    assert rejected["stage"] == "failed" and "differs from its Registry snapshot" in rejected["error"]
    assert not reloads and pipeline._active_projection()[1] == prior
    request_path.write_bytes(request_raw)
    web_writer = WebIngestPipeline(pipeline.queue_dir, pipeline.database, pipeline.runtime_wiki_dir, reload_web,
                                   repository_root=pipeline.repository_root)
    assert web_writer.process(job["batch_id"])["chat_ready"]
    generation, active = pipeline._active_projection()
    assert reloads == [active] and active["projection_kind"] == "web"
    manifest = pdf_pipeline.load_projection_manifest(generation, active)
    assert manifest["wiki_pages"] and manifest["web_items"][0]["publication_date"] is None
    assert manifest["web_items"][0]["publication_date_evidence"] == {}
    native_reload = client.post("/api/reload", headers=headers)
    assert native_reload.status_code == 200 and native_reload.json()["pdf_projection"] == active
    manifest_path = generation / "intake-manifest.json"
    saved_manifest = manifest_path.read_bytes()
    manifest_path.write_bytes(saved_manifest + b" ")
    assert client.post("/api/reload", headers=headers).status_code == 409
    manifest_path.write_bytes(saved_manifest)

    page = generation / "article-b.md"
    page_raw = page.read_bytes()
    page.write_bytes(page_raw[:-1])
    arriving = _enqueue_pdf_cover(pipeline, tmp_path / f"{source_kind}-no-publication-date.pdf")
    after_damage = pipeline.process_next()
    assert after_damage["batch_id"] == arriving["batch_id"] and not after_damage["chat_ready"]
    assert "complete native render" in after_damage["error"]
    page.write_bytes(page_raw)
    ready = pipeline.process(arriving["batch_id"])
    assert ready["chat_ready"] and ready["generation_id"] == active["generation_id"]


@pytest.mark.parametrize(("publication_date", "evidence"), [
    (None, {"kind": "publisher"}), ("2026-09-10", {}), (None, None),
    ("2026-9-10", {"kind": "publisher"}), ("2026-02-30", {"kind": "publisher"}),
])
def test_manifest_refuses_false_or_malformed_date_pairs(tmp_path, publication_date, evidence):
    sha = pdf_pipeline._write_projection_manifest(
        tmp_path, "native", web_items=[{
            "acquisition_item_id": "capture", "batch_id": "source", "article_id": "article",
            "content_version_id": "content", "publication_date": publication_date, "publication_date_evidence": evidence,
        }], pdf_occurrence_ids=set(),
    )
    with pytest.raises(RuntimeError, match="manifest is invalid"):
        pdf_pipeline.load_projection_manifest(tmp_path, {"generation_id": "native", "manifest_sha256": sha})


@pytest.mark.parametrize("damage_after_ack", [False, True])
def test_web_successor_confirms_pdf_against_same_approved_generation(handoff, tmp_path, monkeypatch, damage_after_ack):
    from climate_registry.publication import public_revision
    from climate_registry.web_ingest_pipeline import WebIngestPipeline, _status_path

    pipeline, seal, responder, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    prior = seal["metadata"]
    receipt = pipeline.queue_dir / "public-refresh.json"
    prior_raw = receipt.read_bytes()
    web_job = _enqueue_approved_web_fixture(pipeline)
    web_source = _status_path(pipeline.queue_dir, web_job["batch_id"])
    web_writer = WebIngestPipeline(
        pipeline.queue_dir, pipeline.database, pipeline.runtime_wiki_dir, pipeline.reload_chat,
        repository_root=pipeline.repository_root,
    )
    switched = []

    def reload_web(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200, response.text
        metadata = response.json()["pdf_projection"]
        assert metadata["public_registry_revision"] == public_revision(pipeline.database)
        page = Path(metadata["path"]) / "article-b.md"
        original = page.read_bytes()
        switched.append((metadata, page, original))
        if damage_after_ack:
            page.write_bytes(original[:-1])
            raise TimeoutError("Web Chat response lost after switching")

    pipeline.reload_chat = reload_web
    web = pipeline.process_next()
    successor, page, original = switched[0]
    assert web["batch_id"] == web_job["batch_id"] and web["chat_ready"] is not damage_after_ack
    assert successor["projection_kind"] == "web" and pipeline._active_projection()[1] == successor
    assert responder.kb.public_registry_revision == successor["public_registry_revision"]
    prior_sha = hashlib.sha256(prior_raw).hexdigest()
    assert (pipeline.queue_dir / "public-refresh-history" / f"{prior_sha}.json").read_bytes() == prior_raw

    pdf_job = _enqueue_pdf_cover(pipeline, tmp_path / "pdf-after-approved-web.pdf")
    pdf = pipeline.process_next()
    assert pdf["batch_id"] == pdf_job["batch_id"]
    if damage_after_ack:
        assert not pdf["chat_ready"] and pdf["stage"] == "failed"
        failure = receipt.read_bytes()
        failed_status = json.loads(failure)
        assert not failed_status["active_generation_verified"] and failed_status["last_confirmed_generation"] == prior
        assert failed_status["active_generation"] == successor
        page.write_bytes(original)
        recovered = pipeline.process_next()
        assert recovered["active_generation"] == successor and recovered["chat_ready"]
        assert len(switched) == 1
        recovered_sha = hashlib.sha256(failure).hexdigest()
        assert recovered["recovered_failure_sha256"] == recovered_sha
        assert (pipeline.queue_dir / "public-refresh-history" / f"{recovered_sha}.json").read_bytes() == failure
        pdf = pipeline.process(pdf_job["batch_id"])
    assert pdf["chat_ready"] and pdf["generation_id"] == successor["generation_id"]
    assert pipeline.process_next() is None
    assert json.loads(receipt.read_bytes())["active_generation"] == successor
    web_ready = web_source.read_bytes()
    assert json.loads(web_ready)["chat_ready"] is True

    page.write_bytes(original[:-1])
    assert not pipeline.process(pdf_job["batch_id"])["chat_ready"]
    assert not web_writer.process(web_job["batch_id"])["chat_ready"]
    assert web_source.read_bytes() == web_ready
    page.write_bytes(original)
    assert pipeline.process(pdf_job["batch_id"]) == pdf
    assert web_writer.process(web_job["batch_id"])["chat_ready"]

    set_visibility(pipeline.database, "article", "a", True)
    assert public_revision(pipeline.database) != successor["public_registry_revision"]
    assert not pipeline.process(pdf_job["batch_id"])["chat_ready"]
    assert not web_writer.process(web_job["batch_id"])["chat_ready"]
    pipeline.reload_chat = lambda generation: reload_web_without_fault(client, headers, generation)
    next_publication = pipeline.process_next()
    assert next_publication["chat_ready"] and next_publication["active_generation_verified"]
    active_dir, after = pipeline._active_projection()
    assert after["projection_kind"] == "web" and after["generation_id"] != successor["generation_id"]
    current_manifest = pdf_pipeline.load_projection_manifest(active_dir, after)
    prior_manifest = pdf_pipeline.load_projection_manifest(Path(successor["path"]), successor)
    assert current_manifest["web_items"] == prior_manifest["web_items"] and current_manifest["wiki_pages"]
    assert pipeline.process(pdf_job["batch_id"]) == pdf
    assert web_source.read_bytes() == web_ready
    new_pdf = _enqueue_pdf_cover(pipeline, tmp_path / "pdf-after-web-public-refresh.pdf")
    current = pipeline.process_next()
    assert current["batch_id"] == new_pdf["batch_id"] and current["chat_ready"]
    assert current["generation_id"] == after["generation_id"]


def reload_web_without_fault(client, headers, generation):
    response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("foreign_pending", [False, True])
def test_web_successor_retires_only_its_superseded_pending(handoff, tmp_path, monkeypatch, foreign_pending):
    pipeline, seal, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    job = _enqueue_approved_web_fixture(pipeline)
    receipt = pipeline.queue_dir / "public-refresh.json"
    prior = seal["metadata"]
    interrupted = []

    def stop_at_pending(_generation):
        interrupted.append(pipeline.pending_pointer.read_bytes())
        raise SystemExit("interrupt before Web reload")

    pipeline.reload_chat = stop_at_pending
    with pytest.raises(SystemExit):
        pipeline.process_next()
    stale = interrupted[0]
    previous_raw = receipt.read_bytes()
    assert json.loads(previous_raw)["prepared_generation"] == json.loads(stale)
    assert pipeline._active_projection()[1] == prior
    # Restore the exact pending bytes an abrupt process death leaves before finally runs.
    if foreign_pending:
        replaced = json.loads(stale)
        replaced["batch_id"] = "another job"
        stale = json.dumps(replaced).encode()
    pipeline.pending_pointer.write_bytes(stale)
    set_visibility(pipeline.database, "article", "a", True)
    pipeline.reload_chat = lambda generation: reload_web_without_fault(client, headers, generation)
    resumed = pipeline.process_next()
    assert resumed["batch_id"] == job["batch_id"]
    if foreign_pending:
        assert resumed["stage"] == "failed" and "another activation is pending" in resumed["error"]
        assert pipeline.pending_pointer.read_bytes() == stale and receipt.read_bytes() == previous_raw
        assert pipeline._active_projection()[1] == prior
        scope = pipeline.process_next()
        assert scope["stage"] == "failed" and not scope["chat_ready"]
        assert pipeline.pending_pointer.read_bytes() == stale and receipt.read_bytes() == previous_raw
    else:
        assert resumed["chat_ready"] and not pipeline.pending_pointer.exists()
        active = pipeline._active_projection()[1]
        assert active["generation_id"] != json.loads(stale)["generation_id"]
        digest = hashlib.sha256(stale).hexdigest()
        assert json.loads(receipt.read_bytes())["superseded_pending_sha256"] == digest
        assert (pipeline.queue_dir / "public-refresh-history" / f"{digest}.json").read_bytes() == stale


@pytest.mark.parametrize("mode", [
    "damaged_page", "damaged_snapshot", "foreign_pending", "owned_pending",
    "tampered_history", "two_failed_successors", "before_preparation", "pdf_predecessor",
    "sealed_owned_pending", "sealed_foreign_pending", "sealed_damaged_chat", "sealed_before_preparation",
])
def test_native_revision_roundtrip_revalidates_recorded_predecessor(handoff, tmp_path, monkeypatch, mode):
    from climate_registry.publication import public_revision

    sealed_predecessor = mode.startswith("sealed_")
    mode = mode.removeprefix("sealed_")
    pipeline, _, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    receipt = pipeline.queue_dir / "public-refresh.json"
    history = pipeline.queue_dir / "public-refresh-history"
    pipeline.reload_chat = lambda generation: reload_web_without_fault(client, headers, generation)
    if not sealed_predecessor:
        if mode == "pdf_predecessor":
            set_visibility(pipeline.database, "article", "a", True)
        else:
            _enqueue_approved_web_fixture(pipeline)
        assert pipeline.process_next()["chat_ready"]
    active = pipeline._active_projection()[1]
    prior_raw = receipt.read_bytes()
    prior_digest = hashlib.sha256(prior_raw).hexdigest()
    prior_revision = public_revision(pipeline.database)
    pending_attempts = []

    def fail_before_switch(generation):
        pending_attempts.append(pipeline.pending_pointer.read_bytes())
        raise TimeoutError("the next native generation timed out before switching")

    pipeline.reload_chat = fail_before_switch
    changed_article, changed_visibility = ("b", False) if mode == "pdf_predecessor" else ("a", True)
    set_visibility(pipeline.database, "article", changed_article, changed_visibility)
    with monkeypatch.context() as failure:
        if mode == "before_preparation":
            failure.setattr(pipeline, "_refresh_checks_unlocked", fail_before_preparation)
        rejected = pipeline.process_next()
    assert rejected["stage"] == "failed" and rejected["last_confirmed_generation"] == active
    assert not rejected["active_generation_verified"]
    failure_raw = receipt.read_bytes()
    assert rejected["superseded_receipt_sha256"] == prior_digest
    first_failed_sha = None
    if mode == "two_failed_successors":
        first_failed_sha = hashlib.sha256(failure_raw).hexdigest()
        set_visibility(pipeline.database, "article", "b", False)
        later = pipeline.process_next()
        assert later["stage"] == "failed" and later["superseded_receipt_sha256"] == first_failed_sha
        assert (history / f"{first_failed_sha}.json").read_bytes() == failure_raw
        set_visibility(pipeline.database, "article", "b", True)
        failure_raw = receipt.read_bytes()

    set_visibility(pipeline.database, "article", changed_article, not changed_visibility)
    assert public_revision(pipeline.database) == prior_revision
    response = client.post("/api/reload", headers=headers)
    assert response.status_code == 200 and response.json()["pdf_projection"] == active
    pipeline.reload_chat = lambda _: pytest.fail("same-generation recovery replayed HTTP")

    restored_file = None
    saved_bytes = None
    expected_error = None
    if mode == "damaged_page":
        restored_file = Path(active["path"]) / "article-b.md"
        expected_error = "complete native render"
    elif mode == "damaged_snapshot":
        restored_file = Path(active["public_registry_snapshot"])
        expected_error = "active public Registry snapshot is invalid"
    elif mode == "tampered_history":
        restored_file = history / f"{prior_digest}.json"
        expected_error = "archived publication receipt checksum differs"
    elif mode == "damaged_chat":
        restored_file = prepared._knowledge_path(Path(active["public_registry_snapshot"]))
        expected_error = "prepared Wiki knowledge checksum differs"
    if restored_file:
        saved_bytes = restored_file.read_bytes()
        restored_file.write_bytes(saved_bytes + b" ")
    if mode == "foreign_pending":
        foreign = json.loads(pending_attempts[-1])
        foreign["batch_id"] = "foreign job"
        foreign_raw = json.dumps(foreign).encode()
        pipeline.pending_pointer.write_bytes(foreign_raw)
        expected_error = "another activation is pending"
    if mode == "owned_pending":
        pipeline.pending_pointer.write_bytes(pending_attempts[-1])

    failed_pdf = None
    if expected_error:
        refused = pipeline.process_next()
        assert refused["stage"] == "failed" and not refused["active_generation_verified"]
        assert expected_error in refused["confirmation_error"]
        assert receipt.read_bytes() == failure_raw
        failed_pdf = _enqueue_pdf_cover(pipeline, tmp_path / "while-native-recovery-blocked.pdf")
        not_ready = pipeline.process_next()
        assert not_ready["batch_id"] == failed_pdf["batch_id"] and not not_ready["chat_ready"]
        assert expected_error in not_ready["error"] and receipt.read_bytes() == failure_raw
        if restored_file:
            restored_file.write_bytes(saved_bytes)
        else:
            assert pipeline.pending_pointer.read_bytes() == foreign_raw
            pipeline.pending_pointer.unlink()

    recovered = pipeline.process_next()
    assert recovered["chat_ready"] and recovered["active_generation_verified"]
    assert recovered["active_generation"] == recovered["prepared_generation"] == active
    assert recovered["public_registry_revision"] == prior_revision
    digest = hashlib.sha256(failure_raw).hexdigest()
    assert recovered["recovered_failure_sha256"] == recovered["superseded_receipt_sha256"] == digest
    assert (history / f"{digest}.json").read_bytes() == failure_raw
    assert (history / f"{prior_digest}.json").read_bytes() == prior_raw
    if sealed_predecessor:
        assert recovered["offline_adoption"] == json.loads(prior_raw)["offline_adoption"]
        assert "offline_successor" not in recovered
    if first_failed_sha:
        assert (history / f"{first_failed_sha}.json").is_file()
    if mode == "owned_pending":
        pending_sha = hashlib.sha256(pending_attempts[-1]).hexdigest()
        assert recovered["superseded_pending_sha256"] == pending_sha
        assert (history / f"{pending_sha}.json").read_bytes() == pending_attempts[-1]
    assert not pipeline.pending_pointer.exists() and pipeline.process_next() is None
    if failed_pdf:
        pdf = pipeline.process(failed_pdf["batch_id"])
    else:
        job = _enqueue_pdf_cover(pipeline, tmp_path / "after-native-revision-roundtrip.pdf")
        pdf = pipeline.process_next()
        assert pdf["batch_id"] == job["batch_id"]
    assert pdf["chat_ready"] and pdf["generation_id"] == active["generation_id"]


def fail_before_preparation(*_args, **_kwargs):
    raise OSError("injected native preparation error before registration")


@pytest.mark.parametrize("mode", [
    "multiple", "damaged_archive", "damaged_chat", "two_edges",
    "owned_pending", "foreign_pending", "native_pending_before_offline",
    "confirmed_successor", "native_pdf_predecessor",
])
def test_mixed_successor_history_recovers_only_the_active_generation(handoff, tmp_path, monkeypatch, mode):
    from climate_registry.publication import public_revision

    pipeline, first_seal, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    expected = handoff[1]
    pointer = pipeline.active_pointer
    receipt = pipeline.queue_dir / "public-refresh.json"
    history = pipeline.queue_dir / "public-refresh-history"
    original_a = receipt.read_bytes()
    if mode == "native_pdf_predecessor":
        set_visibility(pipeline.database, "article", "a", True)
        pipeline.reload_chat = lambda generation: reload_web_without_fault(client, headers, generation)
        assert pipeline.process_next()["chat_ready"]
    active = pipeline._active_projection()[1]
    active_raw = pointer.read_bytes()
    active_sha = hashlib.sha256(active_raw).hexdigest()
    confirmed = receipt.read_bytes()
    pending_writes = []

    def timeout(_):
        pending_writes.append(pipeline.pending_pointer.read_bytes())
        raise TimeoutError("successor did not switch")

    def fail_native():
        pipeline.reload_chat = timeout
        failed = pipeline.process_next()
        assert failed["stage"] == "failed" and failed["offline_successor"]
        assert failed["last_confirmed_generation"] == active and pointer.read_bytes() == active_raw
        return receipt.read_bytes()

    def make_offline(name, reload_chat):
        root = tmp_path / name
        root.mkdir()
        source, _ = _local_preparation(pipeline, root)
        seal_path = root / "next-seal.json"
        exported = prepared.seal_prepared(source, seal_path)
        seal = prepared.load_seal(seal_path, exported["seal_sha256"])
        _stage_sealed_package(pipeline, exported, root)
        pipeline.reload_chat = reload_chat
        return prepared.install_prepared(pipeline, seal, active_sha, apply=True)

    if mode == "native_pdf_predecessor":
        set_visibility(pipeline.database, "article", "b", False)
    else:
        set_visibility(pipeline.database, "article", "a", True)
    first_native = fail_native()
    archived = [confirmed, first_native]
    if mode == "multiple":
        set_visibility(pipeline.database, "article", "b", False)
        archived.append(fail_native())
        set_visibility(pipeline.database, "article", "b", True)
    elif mode == "native_pdf_predecessor":
        set_visibility(pipeline.database, "article", "b", True)
        set_visibility(pipeline.database, "article", "a", False)
    else:
        set_visibility(pipeline.database, "article", "b", False)

    if mode == "confirmed_successor":
        successor = make_offline("confirmed", lambda generation: reload_web_without_fault(client, headers, generation))
        assert successor["chat_ready"] and pipeline._active_projection()[1] != active
        current_pointer = pointer.read_bytes()
        current_receipt = receipt.read_bytes()
        set_visibility(pipeline.database, "article", "a", False)
        set_visibility(pipeline.database, "article", "b", True)
        with pytest.raises(ValueError, match="expected predecessor"):
            prepared.install_prepared(pipeline, first_seal, expected, apply=True)
        assert pointer.read_bytes() == current_pointer and receipt.read_bytes() == current_receipt
        assert (history / f"{hashlib.sha256(original_a).hexdigest()}.json").read_bytes() == original_a
        return

    if mode == "native_pending_before_offline":
        old_pending = pending_writes[-1]
        pipeline.pending_pointer.write_bytes(old_pending)
    offline = make_offline("failed-offline", timeout)
    assert not offline["chat_ready"] and offline["last_confirmed_generation"] == active
    if mode == "native_pending_before_offline":
        old_pending_sha = hashlib.sha256(old_pending).hexdigest()
        assert offline["offline_adoption"]["superseded_pending_sha256"] == old_pending_sha
        assert (history / f"{old_pending_sha}.json").read_bytes() == old_pending
    archived.append(receipt.read_bytes())
    if mode == "multiple":
        set_visibility(pipeline.database, "article", "b", False)
        second = make_offline("another-offline", timeout)
        assert second["stage"] == "failed"
        archived.append(receipt.read_bytes())

    set_visibility(pipeline.database, "article", "a", mode == "native_pdf_predecessor")
    set_visibility(pipeline.database, "article", "b", True)
    assert public_revision(pipeline.database) == active["public_registry_revision"]
    response = client.post("/api/reload", headers=headers)
    assert response.status_code == 200 and response.json()["pdf_projection"] == active
    pipeline.reload_chat = lambda _: pytest.fail("history recovery reissued HTTP")
    before = receipt.read_bytes()

    if mode == "owned_pending":
        pending_raw = pending_writes[-1]
        pipeline.pending_pointer.write_bytes(pending_raw)
        assert prepared.install_prepared(pipeline, first_seal, expected)["status"] == "validated"
        assert pipeline.pending_pointer.read_bytes() == pending_raw and receipt.read_bytes() == before
        recovered = prepared.install_prepared(pipeline, first_seal, expected, apply=True)
        pending_sha = hashlib.sha256(pending_raw).hexdigest()
        assert recovered["superseded_pending_sha256"] == pending_sha
        assert (history / f"{pending_sha}.json").read_bytes() == pending_raw
    else:
        damaged_file = None
        saved_bytes = None
        if mode == "damaged_archive":
            damaged_file = history / f"{hashlib.sha256(first_native).hexdigest()}.json"
        if mode == "damaged_chat":
            damaged_file = prepared._knowledge_path(Path(active["public_registry_snapshot"]))
        if damaged_file:
            saved_bytes = damaged_file.read_bytes()
            damaged_file.write_bytes(saved_bytes + b" ")
        if mode == "foreign_pending":
            foreign = {**json.loads(pending_writes[-1]), "batch_id": "foreign job"}
            foreign_raw = json.dumps(foreign).encode()
            pipeline.pending_pointer.write_bytes(foreign_raw)
        if mode == "two_edges":
            conflicting = {**json.loads(before), "superseded_receipt_sha256": hashlib.sha256(confirmed).hexdigest()}
            receipt.write_bytes(json.dumps(conflicting).encode())
        if mode in {"damaged_archive", "damaged_chat", "foreign_pending", "two_edges"}:
            blocked_receipt = receipt.read_bytes()
            with pytest.raises((OSError, ValueError)):
                prepared.install_prepared(pipeline, first_seal, expected, apply=True)
            assert pointer.read_bytes() == active_raw and receipt.read_bytes() == blocked_receipt
            if damaged_file:
                damaged_file.write_bytes(saved_bytes)
            if mode == "foreign_pending":
                assert pipeline.pending_pointer.read_bytes() == foreign_raw
                pipeline.pending_pointer.unlink()
            if mode == "two_edges":
                receipt.write_bytes(before)
        recovered = pipeline.process_next()

    assert recovered["chat_ready"] and recovered["active_generation_verified"]
    assert recovered["active_generation"] == recovered["prepared_generation"] == active
    assert pointer.read_bytes() == active_raw and not pipeline.pending_pointer.exists()
    assert all((history / f"{hashlib.sha256(raw).hexdigest()}.json").read_bytes() == raw for raw in archived)
    job = _enqueue_pdf_cover(pipeline, tmp_path / "after-mixed-successor-history.pdf")
    pdf = pipeline.process_next()
    assert pdf["batch_id"] == job["batch_id"] and pdf["chat_ready"] and pdf["generation_id"] == active["generation_id"]
    assert pipeline.process_next() is None


@pytest.mark.parametrize("mode", [
    "two_failures", "mixed_offline", "same_revision_retry", "registered_retry",
    "old_pending", "archive_full", "receipt_full", "web_predecessor", "approval_shift",
    "tampered_unregistered", "archived_pending",
])
def test_unregistered_failure_keeps_its_revision_and_prior_failure(handoff, tmp_path, monkeypatch, mode):
    from climate_delivery.errors import GenerationError
    from climate_registry.publication import public_revision

    pipeline, first_seal, _, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    if mode == "web_predecessor":
        _enqueue_approved_web_fixture(pipeline)
        pipeline.reload_chat = lambda generation: reload_web_without_fault(client, headers, generation)
        assert pipeline.process_next()["chat_ready"]
    active = pipeline._active_projection()[1]
    active_raw = pipeline.active_pointer.read_bytes()
    receipt = pipeline.queue_dir / "public-refresh.json"
    history = pipeline.queue_dir / "public-refresh-history"
    original = receipt.read_bytes()
    pending = []

    def timeout(_):
        pending.append(pipeline.pending_pointer.read_bytes())
        raise TimeoutError("first native successor timed out before switching")

    set_visibility(pipeline.database, "article", "a", True)
    pipeline.reload_chat = timeout
    first = pipeline.process_next()
    assert first["last_confirmed_generation"] == active and first["stage"] == "failed"
    assert first["prepared_generation"]["public_registry_revision"] == first["public_registry_revision"]
    first_failure = receipt.read_bytes()
    first_sha = hashlib.sha256(first_failure).hexdigest()
    first_archive = history / f"{first_sha}.json"
    first_pending = pending[-1]
    set_visibility(pipeline.database, "article", "b", False)
    attempted_revision = public_revision(pipeline.database)
    assert len({attempted_revision, first["public_registry_revision"], active["public_registry_revision"]}) == 3
    actual_snapshot = pdf_pipeline._snapshot_registry
    actual_archive = prepared.atomic_write_bytes
    actual_receipt_write = pdf_pipeline.atomic_write_json

    def no_space(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device during Registry snapshot")

    def archive_full(path, value):
        if path == first_archive:
            raise GenerationError("could not atomically write first failure archive") from OSError(errno.ENOSPC, "No space")
        return actual_archive(path, value)

    def receipt_full(path, value):
        if path == receipt:
            raise GenerationError("could not atomically write public-refresh.json") from OSError(errno.ENOSPC, "No space")
        return actual_receipt_write(path, value)

    def approval_shift(database, destination):
        set_visibility(pipeline.database, "article", "b", True)
        set_visibility(pipeline.database, "article", "a", False)
        set_visibility(pipeline.database, "article", "b", False)
        return actual_snapshot(database, destination)

    if mode == "old_pending":
        pipeline.pending_pointer.write_bytes(first_pending)
    with monkeypatch.context() as fault:
        fault.setattr(pdf_pipeline, "_snapshot_registry", approval_shift if mode == "approval_shift" else no_space)
        if mode == "archive_full":
            fault.setattr(prepared, "atomic_write_bytes", archive_full)
        if mode == "receipt_full":
            fault.setattr(pdf_pipeline, "atomic_write_json", receipt_full)
        second = pipeline.process_next()
    assert second["stage"] == "failed" and not second["chat_ready"]
    assert second["public_registry_revision"] == attempted_revision and second["last_confirmed_generation"] == active
    assert "prepared_generation" not in second and "offline_adoption" not in second
    assert pipeline.active_pointer.read_bytes() == active_raw

    if mode == "approval_shift":
        registered = json.loads(receipt.read_bytes())
        assert registered["stage"] == "prepared"
        assert registered["public_registry_revision"] == registered["prepared_generation"]["public_registry_revision"]
        assert registered["public_registry_revision"] != attempted_revision
        assert first_archive.read_bytes() == first_failure
    else:
        assert "No space left on device" in second["preparation_error"]
        if mode in {"archive_full", "receipt_full", "old_pending"}:
            assert receipt.read_bytes() == first_failure
            if mode == "old_pending":
                assert pipeline.pending_pointer.read_bytes() == first_pending
            else:
                assert second["receipt_error"].startswith("could not atomically write")
        else:
            assert second == json.loads(receipt.read_bytes())
            assert second["superseded_receipt_sha256"] == first_sha
            assert first_archive.read_bytes() == first_failure

    post_failure = [receipt.read_bytes()]
    if mode in {"same_revision_retry", "registered_retry"}:
        with monkeypatch.context() as retry:
            retry.setattr(pdf_pipeline, "_now", lambda: second["retry_after"])
            if mode == "same_revision_retry":
                retry.setattr(pdf_pipeline, "_snapshot_registry", no_space)
            repeated = pipeline.process_next()
        assert repeated["stage"] == "failed" and repeated["public_registry_revision"] == attempted_revision
        assert repeated["superseded_receipt_sha256"] == hashlib.sha256(post_failure[-1]).hexdigest()
        if mode == "same_revision_retry":
            assert "prepared_generation" not in repeated
        else:
            assert repeated["prepared_generation"]["public_registry_revision"] == attempted_revision
        post_failure.append(receipt.read_bytes())
    elif mode in {"mixed_offline", "tampered_unregistered"}:
        set_visibility(pipeline.database, "article", "b", True)
        root = tmp_path / "after-unregistered-native"
        root.mkdir()
        source, _ = _local_preparation(pipeline, root)
        seal_path = root / "next-seal.json"
        exported = prepared.seal_prepared(source, seal_path)
        seal = prepared.load_seal(seal_path, exported["seal_sha256"])
        _stage_sealed_package(pipeline, exported, root)
        failed = prepared.install_prepared(pipeline, seal, hashlib.sha256(active_raw).hexdigest(), apply=True)
        assert failed["stage"] == "failed" and failed["offline_adoption"]["previous_receipt_sha256"] == (
            hashlib.sha256(post_failure[-1]).hexdigest()
        )
        post_failure.append(receipt.read_bytes())

    set_visibility(pipeline.database, "article", "a", False)
    set_visibility(pipeline.database, "article", "b", True)
    assert public_revision(pipeline.database) == active["public_registry_revision"]
    response = client.post("/api/reload", headers=headers)
    assert response.status_code == 200 and response.json()["pdf_projection"] == active
    pipeline.reload_chat = lambda _: pytest.fail("history recovery replayed HTTP")
    if mode == "tampered_unregistered":
        archive = history / f"{hashlib.sha256(post_failure[0]).hexdigest()}.json"
        archive.write_bytes(post_failure[0] + b" ")
        assert not pipeline.process_next()["chat_ready"]
        blocked = receipt.read_bytes()
        assert not pipeline.process_next()["chat_ready"] and receipt.read_bytes() == blocked
        archive.write_bytes(post_failure[0])
    elif mode == "archived_pending":
        pipeline.pending_pointer.write_bytes(first_pending)
        assert not pipeline.process_next()["chat_ready"]
        assert pipeline.pending_pointer.read_bytes() == first_pending and receipt.read_bytes() == post_failure[-1]
        pipeline.pending_pointer.unlink()
    recovered = pipeline.process_next()
    assert recovered["chat_ready"] and recovered["active_generation_verified"]
    assert recovered["active_generation"] == recovered["prepared_generation"] == active
    assert not pipeline.pending_pointer.exists() and pipeline.active_pointer.read_bytes() == active_raw
    assert all((history / f"{hashlib.sha256(raw).hexdigest()}.json").read_bytes() == raw
               for raw in (original, first_failure, *post_failure))
    job = _enqueue_pdf_cover(pipeline, tmp_path / "after-unregistered-native-failure.pdf")
    pdf = pipeline.process_next()
    assert pdf["batch_id"] == job["batch_id"] and pdf["chat_ready"] and pdf["generation_id"] == active["generation_id"]


def test_new_revision_after_reload_failure_without_pending_keeps_old_active(handoff):
    pipeline, expected, seal, _, _, _ = handoff
    active = pipeline.active_pointer.read_bytes()
    pipeline.reload_chat = _fail_reload
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["stage"] == "failed"
    assert not pipeline.pending_pointer.exists()
    set_visibility(pipeline.database, "article", "b", False)
    waiting = pipeline.process_next()
    assert waiting["stage"] == "awaiting_prepared" and not waiting["chat_ready"]
    assert pipeline.process_next() is None and pipeline.active_pointer.read_bytes() == active


@pytest.mark.parametrize("explicit", [True, False])
def test_revision_change_during_prepared_retry_never_renders_another_generation(handoff, tmp_path, monkeypatch, explicit):
    pipeline, expected, seal, _, _, calls = handoff
    active = pipeline.active_pointer.read_bytes()
    if not explicit:
        _crash_during_adoption(pipeline, tmp_path, seal, expected)
    generations = pipeline.runtime_wiki_dir / "generations"
    snapshots = pipeline.runtime_wiki_dir / "registry-snapshots"
    existing = set(generations.iterdir()) | set(snapshots.iterdir())
    installed = {Path(seal["metadata"][key]) for key in ("path", "public_registry_snapshot")}
    installed.add(prepared._knowledge_path(Path(seal["metadata"]["public_registry_snapshot"])))
    refresh = pipeline._refresh_checks_unlocked

    def approval_changes(*args, **kwargs):
        set_visibility(pipeline.database, "article", "b", False)
        return refresh(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_refresh_checks_unlocked", approval_changes)
    result = (prepared.install_prepared(pipeline, seal, expected, apply=True) if explicit
              else pipeline.process_next())
    assert result["stage"] == "failed" and result["prepared_generation"] == seal["metadata"]
    assert (set(generations.iterdir()) | set(snapshots.iterdir())) - existing <= installed
    assert pipeline.active_pointer.read_bytes() == active and len(calls) == 1
    assert pipeline.refresh_publication()["stage"] == "awaiting_prepared"


@pytest.mark.parametrize("interruption", ["during_pending_load", "after_replacement_build"])
def test_withdrawn_reload_cannot_commit_a_replacement_generation(handoff, tmp_path, monkeypatch, interruption):
    from agentic_wiki import AgenticWikiResponder
    import api_server

    pipeline, expected, seal, _, _, _ = handoff
    old_active = pipeline.active_pointer.read_bytes()
    _crash_during_adoption(pipeline, tmp_path, seal, expected)
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    responder = AgenticWikiResponder(wiki, sources)
    responder.client = None
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, responder)
    started, resume, new_requested, allow_new = Event(), Event(), Event(), Event()
    build, load = api_server.WikiKnowledgeBase, api_server.load_active_projection

    def wait_for_new_pending():
        started.set()
        assert resume.wait(timeout=15)

    def after_build(*args, **kwargs):
        result = build(*args, **kwargs)
        wait_for_new_pending()
        return result

    def before_load(runtime, pointer):
        if pointer == pipeline.pending_pointer:
            wait_for_new_pending()
        return load(runtime, pointer)

    if interruption == "during_pending_load":
        monkeypatch.setattr(api_server, "load_active_projection", before_load)
    else:
        monkeypatch.setattr(api_server, "WikiKnowledgeBase", after_build)
    def reload(generation):
        new_requested.set()
        assert allow_new.wait(timeout=15)
        confirmed = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["pdf_projection"]["generation_id"] == generation

    with ThreadPoolExecutor(max_workers=2) as pool:
        late = pool.submit(client.post, "/api/reload", params={"generation_id": seal["metadata"]["generation_id"]},
                           headers=headers)
        try:
            assert started.wait(timeout=15)
            set_visibility(pipeline.database, "article", "a", True)
            set_visibility(pipeline.database, "article", "b", False)
            source, _ = _local_preparation(pipeline, tmp_path)
            path = tmp_path / "fresh-seal.json"
            sealed = prepared.seal_prepared(source, path)
            new = prepared.load_seal(path, sealed["seal_sha256"])
            _stage_sealed_package(pipeline, sealed, tmp_path)
            metadata = new["metadata"]
            pipeline.reload_chat = reload
            installing = pool.submit(prepared.install_prepared, pipeline, new, expected, apply=True)
            assert new_requested.wait(timeout=15)
            resume.set()
            assert late.result(timeout=15).status_code == 409
            assert pipeline.active_pointer.read_bytes() == old_active
            assert json.loads(pipeline.pending_pointer.read_bytes()) == metadata
        finally:
            resume.set()
            allow_new.set()
        assert installing.result(timeout=15)["chat_ready"]
    assert not pipeline.pending_pointer.exists() and pipeline._active_projection()[1] == metadata
    assert api_server.responder.kb.public_registry_revision == metadata["public_registry_revision"]


def test_application_uses_equivalent_transferred_pages_and_keeps_wiki_and_chat_contracts(handoff, tmp_path, monkeypatch):
    from agentic_wiki import AgenticWikiResponder
    from climate_registry import publication, wiki as registry_wiki
    import api_server

    pipeline, expected, seal, incoming, frozen, _ = handoff
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    for name in ("CLIMATE_CHAT_PROVIDER", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    expected_pages, revision = publication.public_wiki_snapshot(frozen, wiki_dir=wiki)
    knowledge = json.loads(prepared._knowledge_path(frozen).read_bytes())
    assert knowledge["pages"] == expected_pages and knowledge["public_registry_revision"] == revision
    assert knowledge["files"] == {name: {"size": len(page.encode()), "sha256": hashlib.sha256(page.encode()).hexdigest()}
                                   for name, page in expected_pages.items()}
    assert "index.md" in expected_pages and not (incoming / "index.md").exists()
    responder = AgenticWikiResponder(wiki, sources, approved_registry_snapshot=frozen)
    original = responder.kb
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, responder)
    question = {"message": "Observed summary for Title b", "answer_mode": "brief", "language": "en"}
    before = client.post("/api/chat", json=question)
    assert before.status_code == 200 and before.json()["sources"]
    article = client.get("/wiki/article-b.md")
    assert article.status_code == 200

    def blocked_bulk(*args, **kwargs):
        pytest.fail("target attempted to generate the approved Wiki Markdown")

    monkeypatch.setattr(publication, "public_wiki_snapshot", blocked_bulk)
    monkeypatch.setattr(registry_wiki, "_registry_pages_read", blocked_bulk)

    def reload(generation):
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["pdf_projection"] == seal["metadata"]

    pipeline.reload_chat = reload
    assert prepared.install_prepared(pipeline, seal, expected, apply=True)["chat_ready"]
    loaded = responder.kb
    assert loaded.approved_registry_snapshot == Path(seal["metadata"]["public_registry_snapshot"])
    assert loaded.public_registry_revision == revision
    for field in ("documents", "source_documents", "chunks", "concepts", "graphs", "report_dates", "latest_date"):
        assert getattr(loaded, field) == getattr(original, field)
    assert loaded.search("Observed summary") == original.search("Observed summary")
    after = client.post("/api/chat", json=question)
    assert after.status_code == 200
    for key in ("text", "sources", "plan", "retrieval_summary"):
        assert after.json()[key] == before.json()[key]
    assert client.get("/wiki/article-b.md").content == article.content
    assert client.get("/wiki/article-a.md").status_code == 404
    assert client.get(f"/wiki/{prepared._knowledge_path(loaded.approved_registry_snapshot).name}").status_code == 404
    assert client.get("/api/registry/articles/b").status_code == 200

    projection, metadata = pipeline._active_projection()
    cold_start = AgenticWikiResponder(wiki, sources, projection, **api_server._knowledge_registry_inputs(projection, metadata))
    cold_start.kb.reload()
    assert cold_start.kb.chunks == original.chunks


@pytest.mark.parametrize("failure", ["corrupt_knowledge", "different_renderer"])
def test_application_rejects_invalid_declared_knowledge_before_switch(handoff, tmp_path, monkeypatch, failure):
    from agentic_wiki import AgenticWikiResponder

    pipeline, expected, seal, _, _, _ = handoff
    active = pipeline.active_pointer.read_bytes()
    wiki, sources = tmp_path / "wiki", tmp_path / "sources"
    wiki.mkdir()
    sources.mkdir()
    responder = AgenticWikiResponder(wiki, sources)
    original = responder.kb
    client, headers = _api_client(pipeline, tmp_path, monkeypatch, responder)
    responses = []

    def reload(generation):
        if failure == "corrupt_knowledge":
            path = prepared._knowledge_path(Path(seal["metadata"]["public_registry_snapshot"]))
            path.write_bytes(path.read_bytes() + b" ")
        else:
            monkeypatch.setenv("CLIMATE_REPOSITORY_COMMIT_SHA", "2" * 40)
        response = client.post("/api/reload", params={"generation_id": generation}, headers=headers)
        responses.append(response.status_code)
        raise RuntimeError(response.text)

    pipeline.reload_chat = reload
    result = prepared.install_prepared(pipeline, seal, expected, apply=True)
    assert result["stage"] == "failed" and responses == [409]
    assert responder.kb is original and pipeline.active_pointer.read_bytes() == active


def test_next_ordinary_publication_does_not_inherit_the_confirmed_knowledge_artifact(handoff, tmp_path, monkeypatch):
    pipeline, seal, responder, _, _ = _confirm_via_api(handoff, tmp_path, monkeypatch)
    assert seal["metadata"]["kb_pages_sha256"]
    set_visibility(pipeline.database, "article", "a", True)
    result = pipeline.refresh_publication()
    assert result["chat_ready"] and result["generation_id"] != seal["metadata"]["generation_id"]
    generation, active = pipeline._active_projection()
    assert active == result["active_generation"] and "kb_pages_sha256" not in active
    assert "kb_pages" not in pdf_pipeline.load_projection_manifest(generation, active)
    assert responder.kb.public_registry_revision == active["public_registry_revision"]
    assert {doc.file for doc in responder.kb.documents} >= {"article-a.md", "article-b.md"}


@pytest.mark.parametrize("change", ["renderer", "corpus"])
def test_confirmed_knowledge_survives_environment_change_and_still_rejects_damage(handoff, tmp_path, monkeypatch, change):
    from climate_registry import publication

    pipeline, seal, responder, client, headers = _confirm_via_api(handoff, tmp_path, monkeypatch)
    metadata = seal["metadata"]
    active = pipeline.active_pointer.read_bytes()
    pages = {doc.file: hashlib.sha256(doc.markdown.encode()).hexdigest() for doc in responder.kb.documents}
    if change == "renderer":
        monkeypatch.setenv("CLIMATE_REPOSITORY_COMMIT_SHA", "f" * 40)
    else:
        sources = tmp_path / "sources-after-confirmation"
        sources.mkdir()
        (sources / "climate-monitor-2026-12-14.md").write_text("# New weekly report\n", encoding="utf-8")
        monkeypatch.setenv("SOURCE_DIR", str(sources))

    def no_bulk(*args, **kwargs):
        pytest.fail("an admitted generation called the bulk renderer during recovery")

    monkeypatch.setattr(publication, "public_wiki_snapshot", no_bulk)
    assert client.post("/api/reload", headers=headers).status_code == 200
    atomic_write_json(pipeline.pending_pointer, metadata)  # A crash after committing active left pending behind.
    replay = client.post("/api/reload", params={"generation_id": metadata["generation_id"]}, headers=headers)
    assert replay.status_code == 200 and replay.json()["pdf_projection"] == metadata
    assert not pipeline.pending_pointer.exists() and pipeline.active_pointer.read_bytes() == active

    def cold_start():
        code = '''import hashlib, json
from climate_registry import publication
def no_bulk(*args, **kwargs):
    raise AssertionError("active generation called the bulk renderer")
publication.public_wiki_snapshot = no_bulk
import api_server
kb = api_server.responder.kb
print(json.dumps({"revision": kb.public_registry_revision,
    "pages": {doc.file: hashlib.sha256(doc.markdown.encode()).hexdigest() for doc in kb.documents}}))
'''
        env = {**os.environ, "CLIMATE_PDF_RUNTIME_WIKI_DIR": str(pipeline.runtime_wiki_dir),
               "WIKI_DIR": str(tmp_path / "wiki")}
        return subprocess.run([sys.executable, "-c", code], env=env, text=True, capture_output=True, timeout=30)

    process = cold_start()
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == {"revision": metadata["public_registry_revision"], "pages": pages}
    artifact = prepared._knowledge_path(Path(metadata["public_registry_snapshot"]))
    artifact.write_bytes(artifact.read_bytes() + b" ")
    assert client.post("/api/reload", headers=headers).status_code == 409
    assert pipeline.active_pointer.read_bytes() == active
    process = cold_start()
    assert process.returncode and "prepared Wiki knowledge checksum differs" in process.stderr


@pytest.mark.parametrize("page_size", [1024, 65536])
def test_native_backup_header_proof_accepts_supported_page_sizes_and_rejects_edited_header(tmp_path, page_size):
    canonical, frozen = tmp_path / "canonical.sqlite3", tmp_path / "frozen.sqlite3"
    with sqlite3.connect(canonical) as source:
        source.execute(f"PRAGMA page_size={page_size}")
        source.execute("PRAGMA user_version=13")
        source.execute("CREATE TABLE sample(value BLOB)")
        source.execute("INSERT INTO sample VALUES(zeroblob(131072))")
        source.commit()
        with sqlite3.connect(frozen) as destination:
            source.backup(destination)
    version = prepared._sqlite_version()
    assert prepared._sqlite_backup_identity(canonical, frozen, version=version) == (
        hashlib.sha256(canonical.read_bytes()).hexdigest(), hashlib.sha256(frozen.read_bytes()).hexdigest())
    with frozen.open("r+b") as file:
        file.seek(60)  # user_version is business schema data, unlike the backup cookie.
        file.write(b"\0\0\0\x0e")
    with pytest.raises(ValueError, match="snapshot header differs"):
        prepared._sqlite_backup_identity(canonical, frozen, version=version)
