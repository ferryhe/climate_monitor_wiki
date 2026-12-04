"""Seal and install one native PDF prepared publication without building it again."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from climate_delivery.io import atomic_replace, atomic_write_bytes, atomic_write_json, transaction_lock
from .persistent import _file_sha256, _read_only_connection

SCHEMA = "climate-pdf-prepared-publication.v2"
KNOWLEDGE_SCHEMA = "climate-prepared-wiki-pages.v1"
SHA = re.compile(r"[0-9a-f]{64}")
GENERATION = re.compile(r"checks-[0-9a-f]{32}")
PAGE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.md")
MANIFEST = "intake-manifest.json"


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _directory(path):
    _check(path.is_dir() and path.resolve() == path, "unsafe prepared publication directory")


def _file(path):
    metadata = path.lstat()
    _check(stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and path.resolve() == path,
           "unsafe prepared publication file")
    return metadata


def _stamp(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def _sidecar_free(path):
    _check(all(not os.path.lexists(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm")),
           "prepared publication requires SQLite files without sidecars")


def _sqlite_backup_identity(database, snapshot, *, version):
    """Compare a closed rollback database and a native SQLite backup to a new file."""
    source_info, snapshot_info = _file(database), _file(snapshot)
    _sidecar_free(database)
    _sidecar_free(snapshot)
    canonical_sha, frozen_sha = hashlib.sha256(), hashlib.sha256()
    with database.open("rb") as source, snapshot.open("rb") as destination:
        header, frozen = source.read(100), destination.read(100)
        pagesize = int.from_bytes(header[16:18], "big")
        pagesize = 65536 if pagesize == 1 else pagesize
        pages = int.from_bytes(header[28:32], "big")
        _check(len(header) == len(frozen) == 100 and header[:16] == b"SQLite format 3\0"
               and header[18:20] == b"\x01\x01" and header[24:28] == header[92:96]
               and pagesize in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536)
               and pages > 0 and pages * pagesize == source_info.st_size == snapshot_info.st_size,
               "unsupported SQLite backup source layout")
        # SQLite's fresh destination backup increments the schema cookie and pager counters from zero.
        expected = bytearray(header)
        for offset, value in ((24, 1), (40, 1), (92, 1), (96, version)):
            expected[offset:offset + 4] = value.to_bytes(4, "big")
        _check(frozen == expected, "SQLite snapshot header differs from the native backup")
        canonical_sha.update(header)
        frozen_sha.update(frozen)
        while block := source.read(1024 * 1024):
            other = destination.read(len(block))
            _check(block == other, "SQLite snapshot is not a byte-equivalent backup of the Registry")
            canonical_sha.update(block)
            frozen_sha.update(other)
        _check(not destination.read(1), "SQLite snapshot size changed during validation")
    _sidecar_free(database)
    _sidecar_free(snapshot)
    _check(_stamp(source_info) == _stamp(_file(database)) and _stamp(snapshot_info) == _stamp(_file(snapshot)),
           "SQLite file changed during preparation validation")
    return canonical_sha.hexdigest(), frozen_sha.hexdigest()


def _generation_location(pipeline, metadata, revision):
    generation_id = metadata.get("generation_id")
    _check(isinstance(generation_id, str) and GENERATION.fullmatch(generation_id),
           "prepared generation is not a native publication generation")
    directory = pipeline.runtime_wiki_dir / "generations" / generation_id
    snapshot = pipeline.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3"
    sha = metadata.get("public_registry_sha256")
    _check(isinstance(sha, str) and SHA.fullmatch(sha) and metadata.get("projection_kind") == "pdf"
           and metadata.get("path") == str(directory)
           and metadata.get("registry_database") == str(pipeline.database)
           and metadata.get("public_registry_revision") == revision
           and metadata.get("check_run_id") == "public-" + revision
           and all(metadata.get(key + "_snapshot") == str(snapshot)
                   and metadata.get(key + "_sha256") == sha
                   for key in ("pdf_registry", "public_registry", "registry"))
           and not any(key.startswith("web_registry_") for key in metadata),
           "prepared generation metadata differs from the native PDF binding")
    return directory, snapshot


def _native_generation_location(pipeline, metadata, revision):
    generation_id = metadata.get("generation_id")
    batch_id = metadata.get("batch_id")
    kind = metadata.get("projection_kind")
    _check(isinstance(generation_id, str) and kind in {"pdf", "web"}, "invalid native publication generation")
    web_batch = isinstance(batch_id, str) and kind == "web" and re.fullmatch(
        rf"web-{hashlib.sha256(batch_id.encode()).hexdigest()[:16]}-[0-9]{{4,}}", generation_id,
    )
    _check((web_batch or GENERATION.fullmatch(generation_id)) and "kb_pages_sha256" not in metadata,
           "invalid native publication generation")
    directory = pipeline.runtime_wiki_dir / "generations" / generation_id
    snapshot = pipeline.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3"
    sha = metadata.get("public_registry_sha256")
    aliases = ("web_registry", "registry") if web_batch else ("pdf_registry",)
    if kind == "pdf":
        aliases += ("registry",)
    _check(metadata.get("path") == str(directory) and metadata.get("registry_database") == str(pipeline.database)
           and metadata.get("public_registry_revision") == revision
           and isinstance(sha, str) and SHA.fullmatch(sha)
           and all(metadata.get(key + "_snapshot") == str(snapshot) and metadata.get(key + "_sha256") == sha
                   for key in ("public_registry", *aliases)),
           "native publication metadata differs from its Registry binding")
    return directory, snapshot


def _file_index(directory, *, sync=False):
    _directory(directory)
    index = {}
    for path in sorted(directory.iterdir()):
        _check(path.name == MANIFEST or PAGE.fullmatch(path.name), "unexpected prepared publication file")
        info = _file(path)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if sync:
                os.fsync(stream.fileno())
        _check(_stamp(info) == _stamp(_file(path)), "prepared Wiki file changed during validation")
        index[path.name] = {"sha256": digest, "size": info.st_size}
    _check(MANIFEST in index and len(index) > 1, "prepared Wiki generation is incomplete")
    if sync:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return index


def _manifest(directory, metadata, index, *, pdf_only=True):
    from .pdf_pipeline import load_projection_manifest
    manifest = load_projection_manifest(directory, metadata)
    _check(manifest is not None and index[MANIFEST]["sha256"] == metadata["manifest_sha256"],
           "native publication requires its exact intake manifest")
    _check(not pdf_only or not manifest["web_items"], "prepared publication requires a native PDF-only intake manifest")
    _check(manifest.get("wiki_pages") == {name: info for name, info in index.items() if name != MANIFEST},
           "prepared Wiki pages differ from the complete native render")
    return manifest


def _json(path):
    _file(path)
    raw = path.read_bytes()
    value = json.loads(raw)
    _check(isinstance(value, dict), "prepared publication JSON must be an object")
    return raw, value


def _render_identity():
    from .annotations import annotation_catalog_fingerprint

    root = Path(__file__).resolve().parents[1]
    commit = os.getenv("CLIMATE_REPOSITORY_COMMIT_SHA", "")
    _check(re.fullmatch(r"[0-9a-f]{40}", commit) and os.getenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT") != "1",
           "prepared Wiki pages require a versioned application image in approved Registry mode")
    sources = Path(os.getenv("SOURCE_DIR") or root / "sources")
    source_hashes = [(path.name, _file_sha256(path)) for path in sorted(sources.glob("climate-monitor-*.md"))]
    metadata = Path(os.getenv("ARTICLE_METADATA_DIR") or root / "article_metadata")
    return {"app_commit": commit,
            "renderer": {name: _file_sha256(root / "climate_registry" / name)
                         for name in ("publication.py", "read_api.py", "wiki.py", "meeting_sections.py")},
            "sources_sha256": hashlib.sha256(json.dumps(source_hashes).encode()).hexdigest(),
            "annotations_sha256": annotation_catalog_fingerprint(metadata)}


def _knowledge_path(snapshot):
    return snapshot.with_suffix(".kb-pages.json")


def _markdown_index(pages):
    _check(isinstance(pages, dict) and "index.md" in pages, "prepared Wiki knowledge pages are incomplete")
    index = {}
    for name, markdown in pages.items():
        _check(PAGE.fullmatch(name) and isinstance(markdown, str), "invalid prepared Wiki knowledge page")
        data = markdown.encode("utf-8")
        index[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return index


def _unique_json_object(pairs):
    value = dict(pairs)
    _check(len(value) == len(pairs), "duplicate prepared Wiki knowledge field or page")
    return value


def _knowledge_snapshot(path, manifest, metadata, *, check_renderer=False, sync=False):
    descriptor = manifest.get("kb_pages")
    generation_id = metadata.get("generation_id")
    filename = f"{generation_id}.kb-pages.json"
    expected_sha = metadata.get("kb_pages_sha256")
    _check(isinstance(descriptor, dict) and isinstance(expected_sha, str) and SHA.fullmatch(expected_sha)
           and descriptor.get("schema") == KNOWLEDGE_SCHEMA and descriptor.get("filename") == filename
           and path.name in {filename, f".incoming-{filename}"} and descriptor.get("sha256") == expected_sha,
           "prepared Wiki knowledge manifest binding differs")
    info = _file(path)
    with path.open("rb") as stream:
        raw = stream.read()
        if sync:
            os.fsync(stream.fileno())
    _check(_stamp(info) == _stamp(_file(path)) and descriptor.get("size") == len(raw)
           and hashlib.sha256(raw).hexdigest() == expected_sha,
           "prepared Wiki knowledge checksum differs")
    value = json.loads(raw, object_pairs_hook=_unique_json_object)
    revision = metadata.get("public_registry_revision")
    _check(isinstance(value, dict) and value.get("schema") == KNOWLEDGE_SCHEMA
           and value.get("generation_id") == generation_id and value.get("public_registry_revision") == revision
           and value.get("public_registry_sha256") == metadata.get("public_registry_sha256")
           and isinstance(value.get("render_identity"), dict), "prepared Wiki knowledge Registry binding differs")
    pages = value.get("pages")
    index = _markdown_index(pages)
    _check(value.get("files") == index and value.get("page_count") == len(index)
           and value.get("page_bytes") == sum(page["size"] for page in index.values()),
           "prepared Wiki knowledge file set, size or checksum differs")
    if check_renderer:
        _check(value["render_identity"] == _render_identity(), "prepared Wiki knowledge renderer or input corpus differs")
    return pages, revision


def load_prepared_knowledge_pages(generation, metadata, approved_snapshot, *, check_renderer=True):
    """Verify frozen Chat pages, including the live render inputs on first admission."""
    from .pdf_pipeline import load_projection_manifest

    if not metadata or "kb_pages_sha256" not in metadata:
        return None
    _check(approved_snapshot is not None, "prepared Wiki knowledge requires the approved Registry snapshot")
    manifest = load_projection_manifest(generation, metadata) or {}
    return _knowledge_snapshot(_knowledge_path(approved_snapshot), manifest, metadata, check_renderer=check_renderer)


def _export_knowledge_pages(snapshot, metadata, output):
    from .publication import public_wiki_snapshot

    identity = _render_identity()
    frozen = _stamp(_file(snapshot))
    root = Path(__file__).resolve().parents[1]
    pages, revision = public_wiki_snapshot(snapshot, wiki_dir=root / os.getenv("WIKI_DIR", "wiki"))
    _check(revision == metadata["public_registry_revision"] and frozen == _stamp(_file(snapshot))
           and identity == _render_identity(), "approved Wiki render inputs changed during local export")
    index = _markdown_index(pages)
    value = {"schema": KNOWLEDGE_SCHEMA, "generation_id": metadata["generation_id"],
             "public_registry_revision": revision, "public_registry_sha256": metadata["public_registry_sha256"],
             "render_identity": identity, "pages": pages, "files": index,
             "page_count": len(index), "page_bytes": sum(page["size"] for page in index.values())}
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    atomic_write_bytes(output, data)
    return {"schema": KNOWLEDGE_SCHEMA, "filename": output.name,
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _sqlite_version():
    major, minor, patch = sqlite3.sqlite_version_info
    return major * 1_000_000 + minor * 1000 + patch


def archive_refresh_receipt(queue, raw):
    digest = hashlib.sha256(raw).hexdigest()
    archive = queue / "public-refresh-history" / f"{digest}.json"
    if os.path.lexists(archive.parent):
        _directory(archive.parent)
    if os.path.lexists(archive):
        _file(archive)
        _check(_file_sha256(archive) == digest, "existing publication receipt archive differs")
    else:
        atomic_write_bytes(archive, raw)
    return digest


def seal_prepared(pipeline, output):
    from .pdf_pipeline import _approved_pdf_scope, approved_projection_snapshot
    from .persistent import _exclusive_database_lock
    from .publication import public_revision

    output = output.absolute()
    package = output.with_name(f"{output.name}.artifacts")
    with transaction_lock(pipeline.queue_dir, "intake-writer"), _exclusive_database_lock(pipeline.database):
        _check(not os.path.lexists(output) and not os.path.lexists(package), "prepared publication seal or package already exists")
        _, receipt = _json(pipeline.queue_dir / "public-refresh.json")
        _sidecar_free(pipeline.database)
        revision = public_revision(pipeline.database)
        _check(revision and receipt.get("batch_id") == "public-registry"
               and receipt.get("public_registry_revision") == revision
               and receipt.get("stage") in {"prepared", "failed", "chat_ready"},
               "native writer has no preparation receipt for this Registry revision")
        metadata = receipt["prepared_generation"]
        directory, snapshot = _generation_location(pipeline, metadata, revision)
        frozen = _stamp(_file(snapshot))
        index = _file_index(directory)
        manifest = _manifest(directory, metadata, index)
        version = _sqlite_version()
        source_sha, frozen_sha = _sqlite_backup_identity(pipeline.database, snapshot, version=version)
        _check(frozen_sha == metadata["public_registry_sha256"], "prepared Registry checksum differs")
        approved_projection_snapshot(pipeline.runtime_wiki_dir, metadata, database=pipeline.database)
        pdf_ids, calendar_ids = _approved_pdf_scope(snapshot, repository_root=pipeline.repository_root)
        _check(manifest["pdf_occurrence_ids"] == sorted(pdf_ids)
               and manifest["pdf_calendar_occurrence_ids"] == sorted(calendar_ids),
               "prepared intake scope differs from the approved Registry")
        output.parent.mkdir(parents=True, exist_ok=True)
        _directory(output.parent)
        with TemporaryDirectory(prefix=".prepared-", dir=output.parent) as temporary:
            outgoing = Path(temporary)
            knowledge = outgoing / _knowledge_path(snapshot).name
            descriptor = _export_knowledge_pages(snapshot, metadata, knowledge)
            wiki = outgoing / directory.name
            wiki.mkdir()
            for name in manifest["wiki_pages"]:
                shutil.copyfile(directory / name, wiki / name)
            atomic_write_json(wiki / MANIFEST, {**manifest, "kb_pages": descriptor})
            metadata = {**metadata, "manifest_sha256": _file_sha256(wiki / MANIFEST), "kb_pages_sha256": descriptor["sha256"]}
            index = _file_index(wiki, sync=True)
            _manifest(wiki, metadata, index)
            _knowledge_snapshot(knowledge, {"kb_pages": descriptor}, metadata)
            _check(frozen == _stamp(_file(snapshot)), "prepared Registry changed during local export")
            seal = {"schema": SCHEMA, "canonical_sha256": source_sha, "sqlite_version": version,
                    "metadata": metadata, "files": index}
            atomic_replace(outgoing, package)
        atomic_write_json(output, seal)
        return {"status": "sealed", "generation_id": metadata["generation_id"],
                "seal_sha256": _file_sha256(output), "canonical_sha256": source_sha,
                "wiki_artifact": str(package / directory.name), "knowledge_artifact": str(package / knowledge.name),
                "registry_artifact": str(snapshot)}


def load_seal(path, expected_sha):
    raw, value = _json(path)
    _check(SHA.fullmatch(expected_sha or "") and hashlib.sha256(raw).hexdigest() == expected_sha,
           "prepared publication seal SHA-256 differs from the operator's expected value")
    _check(value.get("schema") == SCHEMA and type(value.get("sqlite_version")) is int
           and 3_000_000 <= value["sqlite_version"] < 4_000_000
           and isinstance(value.get("files"), dict) and isinstance(value.get("metadata"), dict)
           and isinstance(value.get("canonical_sha256"), str) and SHA.fullmatch(value["canonical_sha256"]),
           "prepared publication seal has invalid fields")
    return value


def _incoming_or_installed(final):
    incoming = final.with_name(f".incoming-{final.name}")
    staged, installed = os.path.lexists(incoming), os.path.lexists(final)
    _check(staged != installed, "expected exactly one incoming or installed prepared artifact")
    return incoming if staged else final


def _verify_publication_files(pipeline, seal, revision, *, incoming=False, sync=False):
    metadata = seal["metadata"]
    directory, snapshot = _generation_location(pipeline, metadata, revision)
    _directory(directory.parent)
    _directory(snapshot.parent)
    _sidecar_free(snapshot)
    files = _incoming_or_installed(directory) if incoming else directory
    frozen = _incoming_or_installed(snapshot) if incoming else snapshot
    knowledge = _knowledge_path(snapshot)
    knowledge_file = _incoming_or_installed(knowledge) if incoming else knowledge
    index = _file_index(files, sync=sync)
    _check(index == seal["files"], "prepared Wiki file set, size or checksum differs from its seal")
    manifest = _manifest(files, metadata, index)
    _knowledge_snapshot(knowledge_file, manifest, metadata, sync=sync)
    return files, directory, frozen, snapshot, knowledge_file, knowledge


def installed_publication_stamps(pipeline, seal, revision):
    """Observe the installed files before validation and again after Chat acknowledges."""
    directory, snapshot = _generation_location(pipeline, seal["metadata"], revision)
    return _installed_file_stamps(directory, snapshot, (_knowledge_path(snapshot),))


def activate_native_successor(pipeline, metadata):
    from .pdf_pipeline import activate_intake_projection, generation_activation_lock
    from .persistent import _exclusive_database_lock
    from .publication import public_revision

    revision = metadata["public_registry_revision"]
    directory, snapshot = _native_generation_location(pipeline, metadata, revision)
    with _exclusive_database_lock(pipeline.database):
        _check(public_revision(pipeline.database) == revision, "approved Registry revision changed before activation")
        stamps = _installed_file_stamps(directory, snapshot)
        _manifest(directory, metadata, _file_index(directory), pdf_only=False)
        activate_intake_projection(pipeline, metadata, require_acknowledgment=True)
        with generation_activation_lock(pipeline.queue_dir):
            _check(pipeline._active_projection()[1] == metadata, "Chat confirmed different successor publication metadata")
            _check(_installed_file_stamps(directory, snapshot) == stamps, "successor files changed during Chat reload")


def _installed_file_stamps(directory, snapshot, side_files=()):
    _directory(directory)
    _sidecar_free(snapshot)
    return {path: _stamp(_file(path)) for path in (*directory.iterdir(), snapshot, *side_files)}


def verify_artifacts(pipeline, seal, revision, *, incoming=False, sync=False):
    _check(seal["sqlite_version"] == _sqlite_version(),
           "SQLite writer version differs from the sealed preparation")
    paths = _verify_publication_files(pipeline, seal, revision, incoming=incoming, sync=sync)
    frozen = paths[2]
    canonical, frozen_sha = _sqlite_backup_identity(pipeline.database, frozen, version=seal["sqlite_version"])
    _check(canonical == seal["canonical_sha256"], "canonical Registry checksum differs from the sealed preparation")
    _check(frozen_sha == seal["metadata"]["public_registry_sha256"], "prepared Registry checksum differs")
    if sync:
        with frozen.open("rb") as stream:
            os.fsync(stream.fileno())
    return paths


def _active_state(pipeline):
    raw, metadata = _json(pipeline.active_pointer)
    generation, active = pipeline._active_projection()
    _check(active == metadata, "active generation changed during validation")
    return raw, generation, active


def _superseded_native_pending(pipeline, previous, revision, active, pending):
    old_revision = previous.get("public_registry_revision")
    if not (previous.get("batch_id") == "public-registry" and previous.get("offline_successor") is True
            and previous.get("offline_adoption") is None and previous.get("stage") in {"prepared", "failed"}
            and previous.get("chat_ready") is False and pending == previous.get("prepared_generation")
            and isinstance(old_revision, str) and SHA.fullmatch(old_revision)
            and pending.get("public_registry_revision") == old_revision != revision
            and (active == previous.get("active_generation") or active == pending)):
        return False
    _native_generation_location(pipeline, pending, old_revision)
    return True


def _superseded_pending(pipeline, previous, revision, active_raw, active, *, retry_metadata=None,
                        superseded_preparation=None):
    # The caller holds the intake, Registry and activation locks in that order.
    adoption = previous.get("offline_adoption")
    superseded = adoption and not previous.get("chat_ready") and previous.get("public_registry_revision") != revision
    if superseded:
        metadata = previous.get("prepared_generation")
        old_revision = previous.get("public_registry_revision")
        _check(previous.get("batch_id") == "public-registry" and previous.get("stage") in {"prepared", "failed"}
               and isinstance(old_revision, str) and SHA.fullmatch(old_revision)
               and isinstance(metadata, dict) and adoption.get("seal", {}).get("metadata") == metadata
               and (active == metadata or hashlib.sha256(active_raw).hexdigest() == adoption.get("expected_active_sha256")),
               "superseded offline preparation or its active predecessor could not be verified")
        _generation_location(pipeline, metadata, old_revision)
    if not os.path.lexists(pipeline.pending_pointer):
        return None
    raw, pending = _json(pipeline.pending_pointer)
    if retry_metadata is not None and pending == retry_metadata:
        return None
    if superseded_preparation is not None and pending == superseded_preparation:
        return raw
    _check((superseded and pending == previous["prepared_generation"])
           or _superseded_native_pending(pipeline, previous, revision, active, pending), "another activation is pending")
    return raw


def _archive_superseded_pending(pipeline, raw):
    if raw is None:
        return {}
    digest = archive_refresh_receipt(pipeline.queue_dir, raw)
    pipeline.pending_pointer.unlink()
    return {"superseded_pending_sha256": digest}


def publication_active_evidence(previous, active):
    """Carry forward confirmation evidence for the generation actually observed."""
    previous_active = previous.get("active_generation")
    previous_verified = previous.get("active_generation_verified") is True
    verified = bool(active and previous_verified and previous_active == active)
    last_confirmed = (previous_active if previous_active and previous_verified
                      else previous.get("last_confirmed_generation"))
    evidence = {"active_generation": active, "active_generation_verified": verified,
                "last_confirmed_generation": last_confirmed}
    if active and previous_active == active and not verified and previous.get("confirmation_error"):
        evidence["confirmation_error"] = previous["confirmation_error"]
    return evidence


def register_native_successor(pipeline, previous, active, metadata):
    from .pdf_pipeline import _now, generation_activation_lock
    from .persistent import _exclusive_database_lock
    from .publication import public_revision

    receipt = pipeline.queue_dir / "public-refresh.json"
    with _exclusive_database_lock(pipeline.database), generation_activation_lock(pipeline.queue_dir):
        pending_raw = None
        if os.path.lexists(pipeline.pending_pointer):
            pending_raw, pending = _json(pipeline.pending_pointer)
            revision = metadata["public_registry_revision"]
            _check(public_revision(pipeline.database) == revision and pipeline._active_projection()[1] == active
                   and _superseded_native_pending(pipeline, previous, revision, active, pending),
                   "another activation is pending")
        history = {}
        if receipt.is_file():
            history["superseded_receipt_sha256"] = archive_refresh_receipt(pipeline.queue_dir, receipt.read_bytes())
        prepared = {
            "batch_id": "public-registry", "stage": "prepared", "chat_ready": False,
            "public_registry_revision": metadata["public_registry_revision"],
            "prepared_generation": metadata, "observed_at": _now(),
            **publication_active_evidence(previous, active),
            "active_generation_verified": False, "offline_successor": True,
            **history, **_archive_superseded_pending(pipeline, pending_raw),
        }
        atomic_write_json(receipt, prepared)
        return prepared


def read_publication_receipt(queue):
    try:
        receipt = json.loads((queue / "public-refresh.json").read_bytes())
    except FileNotFoundError:
        return {}
    _check(isinstance(receipt, dict), "invalid public refresh receipt")
    return receipt


def offline_generation_bindings(receipt):
    return tuple(metadata for key in ("active_generation", "last_confirmed_generation", "prepared_generation")
                 if isinstance(metadata := receipt.get(key), dict) and "kb_pages_sha256" in metadata)


def has_offline_publication(receipt):
    return bool(receipt.get("offline_successor") is True or receipt.get("stage") == "awaiting_prepared"
                or receipt.get("offline_adoption") or offline_generation_bindings(receipt))


def check_offline_active_binding(receipt, active):
    if has_offline_publication(receipt):
        _check(active and active.get("public_registry_revision"), "registered offline publication has no valid active generation")
        expected = [metadata for metadata in offline_generation_bindings(receipt)
                    if metadata.get("generation_id") == active.get("generation_id")]
        _check(not expected or active in expected, "active generation differs from the recorded offline publication")


def reconcile_superseded_adoption(pipeline):
    from .pdf_pipeline import _now, generation_activation_lock
    from .persistent import _exclusive_database_lock
    from .publication import public_revision

    receipt = pipeline.queue_dir / "public-refresh.json"
    with _exclusive_database_lock(pipeline.database), generation_activation_lock(pipeline.queue_dir):
        previous_raw, previous = _json(receipt)
        revision = public_revision(pipeline.database)
        if not revision or previous.get("public_registry_revision") == revision:
            return None
        active_raw, _, active = _active_state(pipeline)
        check_offline_active_binding(previous, active)
        pending = _superseded_pending(pipeline, previous, revision, active_raw, active)
        history = archive_refresh_receipt(pipeline.queue_dir, previous_raw)
        result = {"batch_id": "public-registry", "status": "awaiting_prepared", "stage": "awaiting_prepared",
                  "chat_ready": False, "observed_at": _now(), "public_registry_revision": revision,
                  **publication_active_evidence(previous, active),
                  "superseded_receipt_sha256": history, **_archive_superseded_pending(pipeline, pending)}
        atomic_write_json(receipt, result)
        return result


def check_adoption_state(pipeline, seal, expected_active_sha, *, previous=None, registered=False,
                         superseded_preparation=None):
    from .pdf_pipeline import load_projection_manifest
    from .publication import public_revision

    _check(bool(SHA.fullmatch(expected_active_sha or "")), "expected active pointer SHA-256 is required")
    old_bytes, generation, active = _active_state(pipeline)
    _sidecar_free(pipeline.database)
    revision = public_revision(pipeline.database)
    _check(revision and revision == seal["metadata"].get("public_registry_revision"),
           "approved Registry revision changed since preparation")
    pending = _superseded_pending(pipeline, previous or {}, revision, old_bytes, active,
                                  retry_metadata=seal["metadata"] if registered else None,
                                  superseded_preparation=superseded_preparation)
    if registered and active == seal["metadata"]:
        return revision, active, pending
    _check(hashlib.sha256(old_bytes).hexdigest() == expected_active_sha
           and active.get("public_registry_revision") != revision
           and active.get("projection_kind") == "pdf",
           "active generation differs from the expected predecessor")
    previous_manifest = load_projection_manifest(generation, active)
    _check(previous_manifest is not None and previous_manifest["web_items"] == [],
           "the current active generation has additional Web intake bindings")
    return revision, active, pending


@contextmanager
def _verified_committed_preparation(pipeline, adoption, metadata, revision, *, superseded=None):
    from .pdf_pipeline import approved_projection_snapshot, generation_activation_lock
    from .persistent import _exclusive_database_lock
    from .publication import public_revision

    seal = adoption["seal"] if adoption else None
    if seal:
        _check(seal["metadata"] == metadata, "registered prepared publication seal differs")
    else:
        _check("kb_pages_sha256" not in metadata, "offline publication has no registered seal")
    location = _generation_location if seal else _native_generation_location
    directory, frozen = location(pipeline, metadata, revision)
    side_files = (_knowledge_path(frozen),) if seal else ()

    def observed_state():
        if seal:
            return check_adoption_state(pipeline, seal, adoption["expected_active_sha256"],
                                        registered=True, superseded_preparation=superseded)
        _, _, active = _active_state(pipeline)
        pending_raw = None
        if os.path.lexists(pipeline.pending_pointer):
            pending_raw, pending = _json(pipeline.pending_pointer)
            _check(pending == metadata or pending == superseded, "another activation is pending")
        return public_revision(pipeline.database), active, pending_raw

    with _exclusive_database_lock(pipeline.database):
        with generation_activation_lock(pipeline.queue_dir):
            state = observed_state()
        _check(state[:2] == (revision, metadata), "Chat confirmed different prepared publication metadata")
        stamps = _installed_file_stamps(directory, frozen, side_files)
        if seal:
            _verify_publication_files(pipeline, seal, revision)
        else:
            _manifest(directory, metadata, _file_index(directory), pdf_only=False)
        approved_projection_snapshot(pipeline.runtime_wiki_dir, metadata, database=pipeline.database)
        with generation_activation_lock(pipeline.queue_dir):
            _check(observed_state() == state, "publication state changed during confirmation")
            _check(_installed_file_stamps(directory, frozen, side_files) == stamps,
                   "prepared files changed during confirmation")
            yield sum(info[2] for info in stamps.values())


def confirm_committed_preparation(pipeline, adoption, metadata, revision):
    """Reconcile a lost acknowledgment against the installed, accepted generation."""
    with _verified_committed_preparation(pipeline, adoption, metadata, revision):
        pipeline.pending_pointer.unlink(missing_ok=True)


def verify_confirmed_readiness(pipeline, receipt, active, *, verify_artifacts=True):
    """Require a matching receipt and verify files unless this operation already did so."""
    _check(receipt.get("chat_ready") is True and receipt.get("active_generation_verified") is True
           and receipt.get("active_generation") == active, "active publication has no matching confirmation")
    if not verify_artifacts:
        return
    adoption = None
    if "kb_pages_sha256" in active:
        registration, _, _ = find_active_publication(pipeline, receipt, active)
        _check(registration is not None, "active publication has no matching offline registration")
        adoption = registration["offline_adoption"]
    with _verified_committed_preparation(pipeline, adoption, active, active["public_registry_revision"]):
        pass


def failed_native_successor_of(receipt, active):
    prepared = receipt.get("prepared_generation")
    revision = receipt.get("public_registry_revision")
    return (receipt.get("batch_id") == "public-registry" and receipt.get("offline_successor") is True
            and not receipt.get("offline_adoption") and receipt.get("stage") in {"prepared", "failed"}
            and receipt.get("chat_ready") is False and receipt.get("active_generation_verified") is False
            and receipt.get("active_generation") == active and receipt.get("last_confirmed_generation") == active
            and isinstance(revision, str) and SHA.fullmatch(revision) and revision != active.get("public_registry_revision")
            and ((prepared is None and receipt["stage"] == "failed" and "superseded_pending_sha256" not in receipt)
                 or (isinstance(prepared, dict) and (prepared == active or (
                     prepared.get("generation_id") != active.get("generation_id")
                     and prepared.get("public_registry_revision") == revision)))))


def _read_archived_refresh_receipt(pipeline, digest, visited):
    _check(isinstance(digest, str) and SHA.fullmatch(digest), "invalid archived publication receipt reference")
    _check(digest not in visited, "repeated archived publication receipt reference")
    visited.add(digest)
    archive = pipeline.queue_dir / "public-refresh-history" / f"{digest}.json"
    raw, receipt = _json(archive)
    _check(hashlib.sha256(raw).hexdigest() == digest, "archived publication receipt checksum differs")
    return receipt


def find_active_publication(pipeline, receipt, active):
    """Walk only failed successors of the exact generation still selected by Chat."""
    if not active:
        return None, None, None
    digest = active_sha = superseded = None
    visited = set()
    targets = {}
    require_confirmation = False
    while receipt.get("batch_id") == "public-registry":
        stage = receipt.get("stage")
        metadata = receipt.get("prepared_generation")
        revision = receipt.get("public_registry_revision")
        adoption = receipt.get("offline_adoption")
        if not isinstance(revision, str) or not SHA.fullmatch(revision):
            break
        if stage == "awaiting_prepared":
            if (receipt.get("chat_ready") is not False or receipt.get("active_generation") != active
                    or metadata is not None or adoption is not None or receipt.get("offline_successor") is True):
                break
            digest = receipt.get("superseded_receipt_sha256")
            receipt = _read_archived_refresh_receipt(pipeline, digest, visited)
            if receipt.get("public_registry_revision") == revision:
                break
            continue

        if stage not in {"prepared", "failed", "chat_ready"}:
            break
        if adoption is not None:
            if not isinstance(metadata, dict):
                break
            seal = adoption.get("seal") if isinstance(adoption, dict) else None
            predecessor_sha = adoption.get("expected_active_sha256") if isinstance(adoption, dict) else None
            if not (isinstance(seal, dict) and seal.get("schema") == SCHEMA and isinstance(seal.get("files"), dict)
                    and isinstance(predecessor_sha, str) and SHA.fullmatch(predecessor_sha)
                    and seal.get("metadata") == metadata and metadata.get("public_registry_revision") == revision
                    and receipt.get("offline_successor") is not True):
                break
            _generation_location(pipeline, metadata, revision)
        elif receipt.get("offline_successor") is not True:
            break

        if stage == "chat_ready":
            if (receipt.get("chat_ready") is True and receipt.get("active_generation_verified") is True
                    and receipt.get("active_generation") == metadata == active
                    and metadata.get("public_registry_revision") == revision):
                if adoption is None:
                    _native_generation_location(pipeline, metadata, revision)
                return receipt, digest, superseded
            break

        if receipt.get("chat_ready") is not False:
            break
        if adoption is not None and metadata == active:
            recorded = receipt.get("active_generation")
            if isinstance(recorded, dict) and recorded.get("generation_id") == metadata["generation_id"] and recorded != active:
                break
            if not require_confirmation:
                return receipt, digest, superseded
            break

        if receipt.get("active_generation") != active or revision == active.get("public_registry_revision"):
            break
        if adoption is not None:
            # The seal records the original byte identity of its unchanged predecessor.
            if ("superseded_receipt_sha256" in receipt or active.get("projection_kind") != "pdf"
                    or metadata.get("generation_id") == active.get("generation_id")):
                break
            if active_sha is None:
                raw, _, observed = _active_state(pipeline)
                _check(observed == active, "active generation changed while reading publication history")
                active_sha = hashlib.sha256(raw).hexdigest()
            if predecessor_sha != active_sha:
                break
            reference = adoption.get("previous_receipt_sha256")
            if reference is None:
                break
        else:
            if not failed_native_successor_of(receipt, active):
                break
            require_confirmation = True
            reference = receipt.get("superseded_receipt_sha256")
            if metadata is not None and metadata != active:
                _native_generation_location(pipeline, metadata, revision)

        if metadata is not None and metadata != active:
            generation_id = metadata["generation_id"]
            if targets.setdefault(generation_id, metadata) != metadata:
                break
            if digest is None:
                superseded = metadata
        digest = reference
        receipt = _read_archived_refresh_receipt(pipeline, digest, visited)
    return None, None, None


def resume_active_publication(pipeline, previous_raw, registration, archive_sha, superseded, *, apply):
    from .pdf_pipeline import _now

    previous = json.loads(previous_raw)
    metadata = registration["prepared_generation"]
    adoption = registration.get("offline_adoption")
    revision = metadata["public_registry_revision"]
    with _verified_committed_preparation(pipeline, adoption, metadata, revision, superseded=superseded) as prepared_bytes:
        plan = {"status": "validated", "generation_id": metadata["generation_id"],
                "public_registry_revision": revision, "prepared_bytes": prepared_bytes}
        if not apply:
            return plan
        if previous.get("chat_ready") and previous.get("active_generation_verified") is True and previous.get("active_generation") == metadata:
            pipeline.pending_pointer.unlink(missing_ok=True)
            return {**plan, "status": "chat_ready", "chat_ready": True}

        result = {"batch_id": "public-registry", "stage": "chat_ready", "status": "chat_ready", "chat_ready": True,
                  "generation_id": metadata["generation_id"], "public_registry_revision": revision,
                  "active_generation": metadata, "active_generation_verified": True, "observed_at": _now(),
                  "prepared_generation": metadata}
        if adoption is None:
            result["offline_successor"] = True
        else:
            result["offline_adoption"] = adoption
        if archive_sha is not None or registration.get("stage") == "failed":
            previous_sha = archive_refresh_receipt(pipeline.queue_dir, previous_raw)
            if archive_sha is not None:
                result["superseded_receipt_sha256"] = previous_sha
            if registration.get("stage") == "failed":
                result["recovered_failure_sha256"] = archive_sha or previous_sha
            elif previous.get("stage") == "failed":
                result["recovered_failure_sha256"] = previous_sha
        if previous.get("superseded_pending_sha256"):
            result["superseded_pending_sha256"] = previous["superseded_pending_sha256"]
        if pipeline.pending_pointer.exists():
            pending_raw, pending = _json(pipeline.pending_pointer)
            if pending == superseded:
                result.update(_archive_superseded_pending(pipeline, pending_raw))
            else:
                pipeline.pending_pointer.unlink()
        atomic_write_json(pipeline.queue_dir / "public-refresh.json", result)
        return result


def install_prepared(pipeline, seal, expected_active_sha, *, apply=False):
    from .pdf_pipeline import _now, generation_activation_lock
    from .persistent import _exclusive_database_lock, _validate_database
    from .publication import public_revision

    receipt_path = pipeline.queue_dir / "public-refresh.json"
    metadata = seal["metadata"]
    with transaction_lock(pipeline.queue_dir, "intake-writer"):
        previous_raw, previous = _json(receipt_path) if os.path.lexists(receipt_path) else (None, {})
        _, active = pipeline._active_projection()
        if active == metadata:
            registration, archive_sha, superseded = find_active_publication(pipeline, previous, active)
            if registration is not None and registration.get("offline_adoption"):
                original = registration["offline_adoption"]
                _check(original["seal"] == seal and original["expected_active_sha256"] == expected_active_sha,
                       "registered preparation differs from the sealed retry")
                return resume_active_publication(pipeline, previous_raw, registration, archive_sha, superseded, apply=apply)
        with _exclusive_database_lock(pipeline.database):
            adoption = {"seal": seal, "expected_active_sha256": expected_active_sha}
            registered = (previous.get("offline_adoption") or {}).get("seal") == seal
            if registered:
                _check(previous.get("prepared_generation") == metadata
                       and previous["offline_adoption"]["expected_active_sha256"] == expected_active_sha,
                       "registered preparation differs from the sealed retry")
                adoption = previous["offline_adoption"]
            with generation_activation_lock(pipeline.queue_dir):
                state = check_adoption_state(pipeline, seal, expected_active_sha, previous=previous, registered=registered)
            revision, active, pending = state
            existing = previous.get("prepared_generation")
            _check(registered or not existing or existing.get("public_registry_revision") != revision,
                   "a different preparation is already registered for this revision")
            files, directory, frozen, snapshot, knowledge_file, knowledge = verify_artifacts(
                pipeline, seal, revision, incoming=not registered, sync=apply and not registered)
            with closing(_read_only_connection(frozen)) as connection:
                _validate_database(connection)
                _check(public_revision(frozen, connection=connection) == revision,
                       "prepared Registry public revision differs")
            plan = {"status": "validated", "generation_id": metadata["generation_id"],
                    "public_registry_revision": revision,
                    "prepared_bytes": sum(item["size"] for item in seal["files"].values()) + frozen.stat().st_size
                                      + knowledge_file.stat().st_size}
            with generation_activation_lock(pipeline.queue_dir):
                _check(check_adoption_state(pipeline, seal, expected_active_sha, previous=previous,
                    registered=registered) == state, "publication state changed during preparation validation")
                if not apply:
                    return plan
                if not registered:
                    if frozen != snapshot:
                        _check(not os.path.lexists(snapshot), "prepared Registry destination appeared")
                        atomic_replace(frozen, snapshot)
                    if knowledge_file != knowledge:
                        _check(not os.path.lexists(knowledge), "prepared Wiki knowledge destination appeared")
                        atomic_replace(knowledge_file, knowledge)
                    if files != directory:
                        _check(not os.path.lexists(directory), "prepared Wiki destination appeared")
                        atomic_replace(files, directory)
                    if previous_raw is not None:
                        adoption["previous_receipt_sha256"] = archive_refresh_receipt(pipeline.queue_dir, previous_raw)
                    adoption.update(_archive_superseded_pending(pipeline, pending))
                    atomic_write_json(receipt_path, {"batch_id": "public-registry", "stage": "prepared",
                        "chat_ready": False, "observed_at": _now(), "public_registry_revision": revision,
                        "prepared_generation": metadata, **publication_active_evidence(previous, active),
                        "offline_adoption": adoption})
        result = pipeline._refresh_publication_unlocked(retry=True, expected_prepared=metadata)
        _check(result is not None, "prepared publication has no current confirmation")
        return result
