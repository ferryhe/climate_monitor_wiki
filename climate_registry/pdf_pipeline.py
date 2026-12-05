"""Durable handoff from authenticated PDF intake to the Registry and Chat."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from climate_delivery.io import atomic_write_json, transaction_lock
from .acquisition import _exact_date
from .pdf_intake import _existing_occurrence_ids, persist_pdf_intake
from .persistent import _file_sha256, _read_only_connection, _validate_database
from .prepared_publication import check_offline_active_binding, has_offline_publication, read_publication_receipt
from .wiki import render_runtime_registry, snapshot_registry
from .publication import public_revision, canonical_entity


_SHA256 = re.compile(r"[0-9a-f]{64}")
_RFC3339_TIMESTAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\Z"
)
PROJECTION_MANIFEST_SCHEMA = "climate-intake-projection.v1"


def _pending_pdf_entities(connection, document_sha256):
    identities = [("pdf_article", row[0]) for row in connection.execute(
        "SELECT article_id FROM pdf_intake_article_occurrences WHERE source_document_sha256=?", (document_sha256,))]
    identities.extend(("pdf_meeting", row[0]) for row in connection.execute(
        "SELECT event_id FROM pdf_intake_calendar_items WHERE source_document_sha256=?", (document_sha256,)))
    pending = set()
    for kind, identity in identities:
        kind, identity = canonical_entity(connection, kind, identity)
        state = connection.execute("SELECT published_candidate_sha256,latest_candidate_sha256 FROM registry_publication WHERE entity_kind=? AND entity_id=?", (kind, identity)).fetchone()
        if state is None or state[0] != state[1]:
            pending.add((kind, identity))
    return pending


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _valid_collected_at(value: Any) -> bool:
    if not isinstance(value, str) or _RFC3339_TIMESTAMP.fullmatch(value) is None:
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _external(path: Path, repository_root: Path) -> Path:
    resolved, repository = path.resolve(), repository_root.resolve()
    if resolved == repository or repository in resolved.parents:
        raise ValueError("PDF pipeline storage must be outside the repository")
    return resolved


def _batch_dir(queue_dir: Path, batch_id: str) -> Path:
    if not _SHA256.fullmatch(batch_id):
        raise ValueError("invalid PDF batch ID")
    return queue_dir.resolve() / batch_id


def _bundle_digest(bundle: dict[str, Any]) -> str:
    normalized = dict(bundle)
    normalized.pop("generated_at", None)
    encoded = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def enqueue_pdf_batch(
    queue_dir: Path,
    bundle: dict[str, Any],
    *,
    repository_root: Path,
    authorization: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Durably enqueue one already parsed PDF without touching the Registry."""
    queue = _external(queue_dir, repository_root)
    if not queue.is_dir():
        raise ValueError("PDF batch queue is unavailable")
    documents = bundle.get("documents", [])
    if len(documents) != 1:
        raise ValueError("PDF intake requires exactly one document")

    batch_id = _bundle_digest(bundle)
    batch = queue / batch_id
    batch.mkdir(exist_ok=True)
    bundle_path, status_path = batch / "bundle.json", batch / "status.json"
    with transaction_lock(batch, "status", wait=True):
        if not bundle_path.exists():
            atomic_write_json(bundle_path, bundle)
        if status_path.exists():
            if authorization is not None:
                status = read_pdf_batch(queue, batch_id)
                if "author_authorization" not in status:
                    status.pop("author", None)
                    atomic_write_json(status_path, {**status, "author_authorization": authorization})
            return read_pdf_batch(queue, batch_id)

        now = _now()
        status = {
            "batch_id": batch_id,
            "stage": "queued",
            "imported": False,
            "indexed": False,
            "chat_ready": False,
            "error": None,
            "failure_history": [],
            "attempts": 0,
            "document_sha256": documents[0]["source"]["sha256"],
            "created_at": now,
            "updated_at": now,
        }
        if authorization is not None:
            status["author_authorization"] = authorization
        if "source_coverage" in bundle:
            from climate_monitor.pdf_intake import source_coverage_status
            status["source_coverage"] = source_coverage_status(bundle["source_coverage"])
        atomic_write_json(status_path, status)
        return status


def read_pdf_batch(queue_dir: Path, batch_id: str) -> dict[str, Any]:
    try:
        value = json.loads(
            (_batch_dir(queue_dir, batch_id) / "status.json").read_text(encoding="utf-8")
        )
    except json.JSONDecodeError as exc:
        raise ValueError("invalid PDF batch status") from exc
    except OSError as exc:
        raise FileNotFoundError("PDF batch was not found") from exc
    if not isinstance(value, dict) or value.get("batch_id") != batch_id:
        raise ValueError("invalid PDF batch status")
    author_path = _batch_dir(queue_dir, batch_id) / "author" / "status.json"
    if author_path.is_file():
        from .pdf_author import read_status
        value["author"] = read_status(queue_dir, batch_id)
    return value


def _save_pdf_batch_status(queue_dir: Path, batch_id: str, status: dict[str, Any], **changes: Any) -> dict[str, Any]:
    with transaction_lock(_batch_dir(queue_dir, batch_id), "status", wait=True):
        current = read_pdf_batch(queue_dir, batch_id)
        status.pop("author", None)
        status.update(changes, updated_at=_now())
        # Confirmation may finish while the writer owns an older intake snapshot.
        if "author_authorization" in current:
            status["author_authorization"] = current["author_authorization"]
        else:
            status.pop("author_authorization", None)
        atomic_write_json(_batch_dir(queue_dir, batch_id) / "status.json", status)
        return status


def list_pdf_batches(queue_dir: Path) -> dict[str, Any]:
    """Return the PDF queue's current stages and independent milestones."""
    batches: list[dict[str, Any]] = []
    for status_path in queue_dir.glob("*/status.json"):
        status = read_pdf_batch(queue_dir, status_path.parent.name)
        bundle = json.loads((status_path.parent / "bundle.json").read_text(encoding="utf-8"))
        documents = bundle.get("documents", [])
        filename = documents[0].get("source", {}).get("filename") if len(documents) == 1 else None
        batches.append({**status, "filename": filename})
    batches.sort(key=lambda item: (str(item.get("created_at", "")), item["batch_id"]), reverse=True)
    stage_counts: dict[str, int] = {}
    for status in batches:
        stage = str(status.get("stage", "unknown"))
        stage_counts[stage] = stage_counts.get(stage, 0) + 1
    return {
        "total_batches": len(batches),
        "stage_counts": dict(sorted(stage_counts.items())),
        "milestone_counts": {
            name: sum(bool(status.get(name)) for status in batches)
            for name in ("imported", "indexed", "chat_ready")
        },
        "batches": batches,
    }


def _validate_pdf_binding(status, database=None):
    binding = status.get("registry_database")
    if not binding:
        if not status.get("imported") and status.get("stage") == "queued" and status.get("attempts", 0) == 0:
            return
        raise ValueError("historical started PDF batch has no frozen Registry binding; preserve its audit and create a new task")
    from .publication import resolve_database
    resolve_database(database or binding, frozen=binding)
    if os.getenv("CLIMATE_REGISTRY_DB", "").strip():
        resolve_database(frozen=binding)


def retry_pdf_batch(queue_dir: Path, batch_id: str) -> dict[str, Any]:
    with transaction_lock(queue_dir, "intake-writer"):
        status = read_pdf_batch(queue_dir, batch_id)
        if status.get("chat_ready") or status.get("stage") != "failed":
            return status
        _validate_pdf_binding(status)
        if status.get("error"):
            failure = {
                "at": status.get("updated_at"),
                "attempt": status.get("attempts"),
                "reason": status["error"],
            }
            history = list(status.get("failure_history", []))
            if not any(
                item.get("attempt") == failure["attempt"]
                and item.get("reason") == failure["reason"]
                for item in history
                if isinstance(item, dict)
            ):
                history.append(failure)
            status["failure_history"] = history
        return _save_pdf_batch_status(queue_dir, batch_id, status, stage="queued", error=None)


def load_active_projection(
    runtime_dir: Path | None, pointer_path: Path | None = None
) -> tuple[Path | None, dict[str, Any] | None]:
    """Resolve the atomically selected read-only PDF observation projection."""
    if runtime_dir is None:
        return None, None
    root = runtime_dir.resolve()
    pointer = pointer_path or root / "active.json"
    if not pointer.is_file():
        return None, None
    try:
        value = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("active PDF Wiki projection is invalid") from exc
    return _validated_projection(root, value)


def _validated_projection(root: Path, value: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    """Validate the same generation identity for active and prepared metadata."""
    try:
        generation_id = value["generation_id"]
        generation = Path(value["path"]).resolve()
        generations = (root / "generations").resolve()
        registry_sha256 = value["registry_sha256"]
        if (
            not isinstance(generation_id, str)
            or generation.name != generation_id
            or generation.parent != generations
            or not generation.is_dir()
            or not isinstance(registry_sha256, str)
            or not _SHA256.fullmatch(registry_sha256)
        ):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("active PDF Wiki projection is invalid") from exc
    return generation, value


def load_projection_manifest(
    generation: Path | None, metadata: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Load the exact activated intake allowlist, when the generation has one."""
    if generation is None or metadata is None or "manifest_sha256" not in metadata:
        return None
    path = generation / "intake-manifest.json"
    try:
        payload = path.read_bytes()
        value = json.loads(payload)
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("active intake projection manifest is invalid") from exc
    if (
        hashlib.sha256(payload).hexdigest() != metadata["manifest_sha256"]
        or not isinstance(value, dict)
        or value.get("schema_version") != PROJECTION_MANIFEST_SCHEMA
        or value.get("generation_id") != metadata.get("generation_id")
        or not isinstance(value.get("web_items"), list)
        or not isinstance(value.get("pdf_occurrence_ids"), list)
        or any(
            not isinstance(item, dict)
            or set(item) - {"review"} not in ({
                "acquisition_item_id", "batch_id", "article_id", "content_version_id",
                "publication_date", "publication_date_evidence",
            }, {
                "acquisition_item_id", "batch_id", "article_id", "content_version_id",
                "collected_at", "publication_date", "publication_date_evidence",
            })
            or any(not isinstance(item.get(key), str) or not item[key] for key in (
                "acquisition_item_id", "batch_id", "article_id", "content_version_id",
            ))
            or "collected_at" in item and not _valid_collected_at(item["collected_at"])
            or not isinstance(item.get("publication_date_evidence"), dict)
            or (item["publication_date"] is None) != (not item["publication_date_evidence"])
            for item in value.get("web_items", [])
        )
        or any(not isinstance(item, str) or not item for item in value.get("pdf_occurrence_ids", []))
        or not isinstance(value.get("pdf_calendar_occurrence_ids", []), list)
        or any(not isinstance(item, str) or not item for item in value.get("pdf_calendar_occurrence_ids", []))
    ):
        raise RuntimeError("active intake projection manifest is invalid")
    identities = [item["acquisition_item_id"] for item in value["web_items"]]
    try:
        for item in value["web_items"]:
            if item["publication_date"] is not None:
                _exact_date(item["publication_date"], "publication_date")
    except ValueError as exc:
        raise RuntimeError("active intake projection manifest is invalid") from exc
    if len(identities) != len(set(identities)):
        raise RuntimeError("active intake projection manifest is invalid")
    return value


def _write_projection_manifest(
    generation: Path,
    generation_id: str,
    *,
    web_items: list[dict[str, Any]],
    pdf_occurrence_ids: set[str],
    pdf_calendar_occurrence_ids: set[str] | None = None,
    rendered_pages: dict[str, str] | None = None,
) -> str:
    value = {
        "schema_version": PROJECTION_MANIFEST_SCHEMA,
        "generation_id": generation_id,
        "web_items": sorted(web_items, key=lambda item: item["acquisition_item_id"]),
        "pdf_occurrence_ids": sorted(pdf_occurrence_ids),
        "pdf_calendar_occurrence_ids": sorted(pdf_calendar_occurrence_ids or []),
    }
    if rendered_pages is not None:
        value["wiki_pages"] = {}
        for name, content in rendered_pages.items():
            page = content.replace("\n", os.linesep).encode("utf-8")
            value["wiki_pages"][name] = {"sha256": hashlib.sha256(page).hexdigest(), "size": len(page)}
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    (generation / "intake-manifest.json").write_bytes(payload)
    return hashlib.sha256(payload).hexdigest()


_snapshot_registry = snapshot_registry


def generation_activation_lock(queue: Path):
    """Serialize pending changes with the API's final check and active commit."""
    return transaction_lock(queue, "generation-activation", wait=True)


@contextmanager
def _pending_generation(queue: Path, metadata: dict[str, Any], *, keep_unacknowledged: bool = False):
    pointer = queue / "pending.json"
    with generation_activation_lock(queue):
        if keep_unacknowledged and pointer.exists() and json.loads(pointer.read_bytes()) != metadata:
            raise RuntimeError("another activation is pending")
        atomic_write_json(pointer, metadata)
    interrupted = True
    try:
        yield
        interrupted = False
    finally:
        with generation_activation_lock(queue):
            try:
                pending = json.loads(pointer.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pending = None
            if pending == metadata:
                keep = False
                if interrupted and keep_unacknowledged:
                    try:
                        keep = json.loads((queue / "active.json").read_text(encoding="utf-8")) == metadata
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError):
                        keep = True  # An unreadable active pointer leaves the switch uncertain.
                if not keep:
                    pointer.unlink(missing_ok=True)


def activate_intake_projection(pipeline, metadata, *, require_acknowledgment=False):
    generation = metadata["generation_id"]
    with _pending_generation(pipeline.queue_dir, metadata, keep_unacknowledged=require_acknowledgment):
        try:
            pipeline.reload_chat(generation)
        except Exception:
            if require_acknowledgment:
                raise
            _, active = pipeline._active_projection()
            if active is None or active.get("generation_id") != generation:
                raise
    _, active = pipeline._active_projection()
    if active is None or active.get("generation_id") != generation:
        raise RuntimeError("Chat reload did not activate the requested intake projection")


def _projection_contains(
    generation: Path,
    document_sha256: str,
    filename: str,
    pages: set[str],
) -> bool:
    citation = re.compile(
        rf"^PDF:\s*[^;\n]*{re.escape(filename)}[^;\n]*;\s*"
        rf"SHA-256:\s*{re.escape(document_sha256)};\s*page\s+(\d+|unknown)",
        re.MULTILINE,
    )
    found: set[str] = set()
    for page in generation.glob("*.md"):
        found.update(citation.findall(page.read_text(encoding="utf-8")))
    return bool(found) and pages <= found


def _active_pdf_occurrence_ids(
    generation: Path | None, manifest: dict[str, Any] | None
) -> set[str]:
    if manifest is not None:
        return {str(value) for value in manifest["pdf_occurrence_ids"]}
    if generation is None:
        return set()
    return {
        match.group(1)
        for page in generation.glob("*.md")
        for match in re.finditer(
            r"^## PDF report observation:\s*(\S+)\s*$",
            page.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
    }


def _active_calendar_ids(database: Path, manifest: dict[str, Any] | None, pdf_ids: set[str]) -> set[str]:
    if manifest is not None and "pdf_calendar_occurrence_ids" in manifest:
        return set(manifest["pdf_calendar_occurrence_ids"])
    with sqlite3.connect(database) as connection:
        documents = {row[1] for row in connection.execute(
            "SELECT occurrence_id,source_document_sha256 FROM pdf_intake_article_occurrences") if row[0] in pdf_ids}
        return {row[0] for row in connection.execute(
            "SELECT occurrence_id,source_document_sha256 FROM pdf_intake_calendar_items") if row[1] in documents}


def _active_registry_snapshot(
    runtime_wiki_dir: Path,
    active: dict[str, Any] | None,
    kind: str,
    *,
    required: bool,
) -> Path | None:
    if not required:
        return None
    if active is None:
        raise RuntimeError(f"active {kind} Registry snapshot is missing")
    raw_path = active.get(f"{kind}_registry_snapshot")
    raw_sha256 = active.get(f"{kind}_registry_sha256")
    snapshot = Path(str(raw_path or "")).resolve()
    if (
        snapshot.parent != (runtime_wiki_dir / "registry-snapshots").resolve()
        or not snapshot.is_file()
        or not isinstance(raw_sha256, str)
        or _file_sha256(snapshot) != raw_sha256
    ):
        raise RuntimeError(f"active {kind} Registry snapshot is invalid")
    connection = _read_only_connection(snapshot)
    try:
        _validate_database(connection)
    finally:
        connection.close()
    return snapshot


def _approved_snapshot_metadata(database: Path, snapshot: Path, sha256: str) -> dict[str, Any]:
    revision = public_revision(snapshot)
    return ({"public_registry_revision": revision, "registry_database": str(database.resolve()),
        "public_registry_snapshot": str(snapshot.resolve()), "public_registry_sha256": sha256}
        if revision is not None else {})


def approved_projection_snapshot(runtime_wiki_dir: Path, metadata: dict[str, Any] | None,
    *, database: Path | str | None = None) -> Path | None:
    """New writer generations bind Wiki and Chat to one approved immutable read."""
    if not metadata or metadata.get("public_registry_revision") is None:
        return None
    from .publication import resolve_database
    if not metadata.get("registry_database"):
        raise RuntimeError("approved Wiki generation has no Registry binding")
    resolve_database(database, frozen=metadata["registry_database"])
    snapshot = _active_registry_snapshot(runtime_wiki_dir, metadata, "public", required=True)
    if public_revision(snapshot) != metadata["public_registry_revision"]:
        raise RuntimeError("approved Wiki generation revision differs from its frozen Registry")
    return snapshot


def _approved_pdf_scope(snapshot: Path, *, repository_root: Path) -> tuple[set[str], set[str]]:
    from .read_api import RegistryReader

    reader = RegistryReader(snapshot, repository_root=repository_root)
    with reader.public_snapshot(direct=True):
        articles = {row["occurrence_id"] for item in reader.pdf_articles_all(include_linked=True)
                    for row in item["occurrences"]}
        calendars = {row["occurrence_id"] for row in reader.pdf_calendar_items_all()}
    return articles, calendars


def _stored_bundle_occurrence_ids(database: Path, bundle: dict[str, Any]) -> set[str]:
    """Resolve this bundle's natural identities to their persisted occurrence IDs."""
    connection = sqlite3.connect(f"file:{database.resolve()}?mode=ro", uri=True)
    try:
        matches, _ = _existing_occurrence_ids(
            connection,
            bundle.get("documents", []),
            bundle.get("articles", []),
            bundle.get("calendar_items", []),
        )
    finally:
        connection.close()
    incoming = {
        str(occurrence["occurrence_id"])
        for article in bundle.get("articles", [])
        for occurrence in article.get("occurrences", [])
    }
    if set(matches) != incoming:
        raise RuntimeError("persisted PDF occurrence identity is missing")
    return {str(value) for value in matches.values()}


def _stored_calendar_ids(database: Path, bundle: dict[str, Any]) -> set[str]:
    with sqlite3.connect(database) as connection:
        _, matches = _existing_occurrence_ids(connection, bundle.get("documents", []),
            bundle.get("articles", []), bundle.get("calendar_items", []))
    if set(matches) != {item["occurrence_id"] for item in bundle.get("calendar_items", [])}:
        raise RuntimeError("persisted PDF calendar identity is missing")
    return set(matches.values())


class PdfIntakePipeline:
    """Single-writer processor for durable management PDF batches."""

    def __init__(
        self,
        queue_dir: Path,
        database: Path,
        backup_dir: Path,
        runtime_wiki_dir: Path,
        reload_chat: Callable[[str], None],
        *,
        repository_root: Path | None = None,
    ) -> None:
        repository = repository_root or Path(__file__).resolve().parents[1]
        self.repository_root = repository.resolve()
        self.queue_dir = _external(queue_dir, repository)
        self.database = _external(database, repository)
        self.backup_dir = _external(backup_dir, repository)
        self.runtime_wiki_dir = _external(runtime_wiki_dir, repository)
        self.reload_chat = reload_chat

    @property
    def active_pointer(self) -> Path:
        return self.queue_dir / "active.json"

    @property
    def pending_pointer(self) -> Path:
        return self.queue_dir / "pending.json"

    def _active_projection(self) -> tuple[Path | None, dict[str, Any] | None]:
        return load_active_projection(self.runtime_wiki_dir, self.active_pointer)

    def _activate(self, metadata: dict[str, Any], *, require_acknowledgment: bool = False) -> None:
        metadata.update(_approved_snapshot_metadata(self.database, Path(metadata["pdf_registry_snapshot"]),
            metadata["pdf_registry_sha256"]))
        if metadata.get("public_registry_revision") is not None and public_revision(self.database) != metadata["public_registry_revision"]:
            raise RuntimeError("approved Registry revision changed before activation")
        activate_intake_projection(self, metadata, require_acknowledgment=require_acknowledgment)

    def _save(self, batch_id: str, status: dict[str, Any], **changes: Any) -> dict[str, Any]:
        return _save_pdf_batch_status(self.queue_dir, batch_id, status, **changes)

    def _build_generation(
        self,
        batch_id: str,
        attempt: int,
        document_sha256: str,
        filename: str,
        pages: set[str],
        occurrence_ids: set[str],
        calendar_ids: set[str] | None = None,
    ) -> tuple[Path, str, str, str]:
        generation_id = f"{batch_id[:16]}-{attempt:04d}"
        generations = self.runtime_wiki_dir / "generations"
        generation = generations / generation_id
        snapshot = self.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3"
        generations.mkdir(parents=True, exist_ok=True)
        registry_sha256 = _snapshot_registry(self.database, snapshot)
        active_generation, active_metadata = self._active_projection()
        active_manifest = load_projection_manifest(active_generation, active_metadata)
        web_items = list((active_manifest or {}).get("web_items", []))
        pdf_occurrence_ids = _active_pdf_occurrence_ids(
            active_generation, active_manifest
        ) | occurrence_ids
        pdf_calendar_ids = _active_calendar_ids(self.database, active_manifest,
            _active_pdf_occurrence_ids(active_generation, active_manifest)) | (calendar_ids or set())
        web_snapshot = _active_registry_snapshot(
            self.runtime_wiki_dir,
            active_metadata,
            "web",
            required=bool(web_items),
        )
        staging = Path(tempfile.mkdtemp(prefix=f".{generation_id}.", dir=generations))
        try:
            render_runtime_registry(
                staging,
                web_database=snapshot if public_revision(snapshot) is not None else web_snapshot,
                pdf_database=snapshot,
                manifest={
                    "web_items": web_items,
                    "pdf_occurrence_ids": sorted(pdf_occurrence_ids),
                    "pdf_calendar_occurrence_ids": sorted(pdf_calendar_ids),
                },
            )
            if not _projection_contains(staging, document_sha256, filename, pages):
                raise RuntimeError("the imported PDF produced no searchable Wiki projection")
            if generation.exists():
                raise RuntimeError("Wiki generation already exists")
            os.replace(staging, generation)
            manifest_sha256 = _write_projection_manifest(
                generation,
                generation_id,
                web_items=web_items,
                pdf_occurrence_ids=pdf_occurrence_ids,
                pdf_calendar_occurrence_ids=pdf_calendar_ids,
            )
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return generation, generation_id, registry_sha256, manifest_sha256

    def process(self, batch_id: str) -> dict[str, Any]:
        with transaction_lock(self.queue_dir, "intake-writer"):
            return self._process_unlocked(batch_id)

    def bind_author_database(self, batch_id: str) -> None:
        with transaction_lock(self.queue_dir, "intake-writer"):
            status = read_pdf_batch(self.queue_dir, batch_id)
            _validate_pdf_binding(status, self.database)
            if not status.get("registry_database"):
                self._save(batch_id, status, registry_database=str(self.database.resolve()))

    def persist_author_coverage(self, batch_id: str, task_id: str, bundle: dict[str, Any]) -> None:
        """The existing intake writer owns coverage writes, never the model process."""
        with transaction_lock(self.queue_dir, "intake-writer"):
            status = read_pdf_batch(self.queue_dir, batch_id)
            _validate_pdf_binding(status, self.database)
            if task_id in status.get("author_coverage_tasks", []):
                return
            # The adapter validated the unchanged original bundle and its appended judgments.
            for article in bundle.get("articles", []):
                for occurrence in article.get("occurrences", []):
                    occurrence["management_batch_id"] = batch_id
            persist_pdf_intake(self.database, self.backup_dir, bundle)
            from climate_monitor.pdf_intake import source_coverage_status
            self._save(batch_id, status, imported=True, registry_database=str(self.database),
                source_coverage=source_coverage_status(bundle["source_coverage"]),
                author_coverage_tasks=[*status.get("author_coverage_tasks", []), task_id])

    def _process_unlocked(self, batch_id: str) -> dict[str, Any]:
        status = read_pdf_batch(self.queue_dir, batch_id)
        if status.get("chat_ready") and status.get("stage") != "pending_review":
            return self._report_completed_batch(status)
        _validate_pdf_binding(status, self.database)
        retry_requested = status.get("stage") in {"queued", "failed"} and bool(status.get("imported"))
        attempt = int(status.get("attempts", 0)) + 1
        status = self._save(
            batch_id,
            status,
            stage="processing",
            error=None,
            chat_ready=False,
            attempts=attempt,
            registry_database=str(self.database.resolve()),
        )
        try:
            bundle = json.loads(
                (_batch_dir(self.queue_dir, batch_id) / "bundle.json").read_text(
                    encoding="utf-8"
                )
            )
            documents = bundle.get("documents", [])
            if len(documents) != 1:
                raise RuntimeError("PDF intake requires exactly one document")
            source = documents[0]["source"]
            document_sha256 = source["sha256"]
            filename = source["filename"]
            pages = {
                str(occurrence.get("page") or "unknown")
                for article in bundle.get("articles", [])
                for occurrence in article.get("occurrences", [])
            }
            pages.update(str(item.get("page") or "unknown") for item in bundle.get("calendar_items", []))
            for article in bundle.get("articles", []):
                for occurrence in article.get("occurrences", []):
                    occurrence["management_batch_id"] = batch_id
            if not status.get("imported"):
                persist_pdf_intake(self.database, self.backup_dir, bundle)
            status = self._save(batch_id, status, stage="imported", imported=True,
                registry_database=str(self.database.resolve()))
            occurrence_ids = _stored_bundle_occurrence_ids(self.database, bundle)
            calendar_ids = _stored_calendar_ids(self.database, bundle)

            from .publication import public_revision, prepare_review
            revision = public_revision(self.database)
            if revision is not None:
                with sqlite3.connect(f"{self.database.resolve().as_uri()}?mode=ro", uri=True) as connection:
                    pending_ids = _pending_pdf_entities(connection, document_sha256)
                if pending_ids:
                    review_dir = os.getenv("CLIMATE_ACQUISITION_RUN_DIR", "").strip()
                    review_root = Path(review_dir) / "registry-review" if review_dir else None
                    if review_root:
                        prepare_review(self.database, review_root)
                    status.update(review_root=str(review_root) if review_root else None)
                # Batch review progress does not gate the complete approved public snapshot.
                result = self._refresh_publication_unlocked(retry=retry_requested)
                active_generation, active = self._active_projection()
                manifest = load_projection_manifest(active_generation, active)
                scope = (occurrence_ids & set((manifest or {}).get("pdf_occurrence_ids", []))) | (
                    calendar_ids & set((manifest or {}).get("pdf_calendar_occurrence_ids", [])))
                synced = (active or {}).get("public_registry_revision") == revision
                confirmation = result or {}
                error = (result or {}).get("error")
                if synced and result is None:
                    confirmation = read_publication_receipt(self.queue_dir)
                if synced:
                    check_offline_active_binding(confirmation, active)
                    if has_offline_publication(confirmation) or "kb_pages_sha256" in active:
                        readiness_error = self._publication_readiness_error(
                            confirmation, active, verify_artifacts=result is None and (bool(scope) or not pending_ids),
                        )
                        synced = readiness_error is None
                        error = confirmation.get("confirmation_error") or readiness_error or error
                ready = synced and (bool(scope) or not pending_ids)
                prepared = (result or {}).get("prepared_generation")
                metadata = active if synced else prepared or {}
                return self._save(batch_id, status,
                    stage="pending_review" if pending_ids else "chat_ready" if ready else "failed",
                    source_batch_complete=not pending_ids, pending_review_count=len(pending_ids),
                    target_public_registry_revision=revision,
                    indexed=bool(metadata), chat_ready=ready,
                    public_registry_revision=metadata.get("public_registry_revision") if synced else None,
                    generation_id=metadata.get("generation_id"), manifest_sha256=metadata.get("manifest_sha256"),
                    prepared_generation=prepared,
                    error=error or confirmation.get("confirmation_error"))
            generation = None
            source_registry_sha256 = _file_sha256(self.database)
            if status.get("indexed") and status.get(
                "source_registry_sha256", status.get("registry_sha256")
            ) == source_registry_sha256:
                candidate = self.runtime_wiki_dir / "generations" / str(
                    status.get("generation_id", "")
                )
                active_generation, active_metadata = self._active_projection()
                active_manifest = load_projection_manifest(active_generation, active_metadata)
                candidate_manifest = load_projection_manifest(candidate, {
                    "generation_id": candidate.name,
                    "manifest_sha256": status.get("manifest_sha256"),
                }) if candidate.is_dir() and status.get("manifest_sha256") else None
                expected_pdf_ids = _active_pdf_occurrence_ids(
                    active_generation, active_manifest
                ) | occurrence_ids
                if (
                    candidate.is_dir()
                    and _projection_contains(candidate, document_sha256, filename, pages)
                    and list((candidate_manifest or {}).get("web_items", []))
                    == list((active_manifest or {}).get("web_items", []))
                    and set((candidate_manifest or {}).get("pdf_occurrence_ids", []))
                    == expected_pdf_ids
                ):
                    generation = candidate
                    generation_id = candidate.name
                    registry_sha256 = str(status["registry_sha256"])
                    manifest_sha256 = str(status["manifest_sha256"])
            if generation is None:
                generation, generation_id, registry_sha256, manifest_sha256 = self._build_generation(
                    batch_id,
                    attempt,
                    document_sha256,
                    filename,
                    pages,
                    occurrence_ids,
                    calendar_ids,
                )
                _, prior_active = self._active_projection()
                status = self._save(
                    batch_id,
                    status,
                    stage="indexed",
                    indexed=True,
                    generation_id=generation_id,
                    registry_sha256=registry_sha256,
                    source_registry_sha256=source_registry_sha256,
                    manifest_sha256=manifest_sha256,
                    registry_snapshot=str((self.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3").resolve()),
                    pdf_registry_snapshot=str((self.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3").resolve()),
                    pdf_registry_sha256=registry_sha256,
                    web_registry_snapshot=(prior_active or {}).get("web_registry_snapshot"),
                    web_registry_sha256=(prior_active or {}).get("web_registry_sha256"),
                )

            status = self._save(batch_id, status, stage="activating")
            active_generation, active = self._active_projection()
            active_kind = active.get("projection_kind") if active is not None else None
            if (
                active is not None
                and active_kind is None
                and _SHA256.fullmatch(str(active.get("batch_id", ""))) is not None
                and isinstance(active.get("document_sha256"), str)
            ):
                active_kind = "pdf"
            if active is not None and active_kind not in {"pdf", "web"}:
                raise RuntimeError("active intake projection kind is invalid")
            if (
                active_generation is not None
                and active is not None
                and active["generation_id"] != generation.name
                and str(active.get("batch_created_at", "")) > str(status["created_at"])
                and active_kind == "pdf"
            ):
                active_status = read_pdf_batch(
                    self.queue_dir, str(active.get("batch_id", ""))
                )
                if _projection_contains(
                    active_generation, document_sha256, filename, pages
                ):
                    if not active_status.get("chat_ready"):
                        self._activate(active)
                        self._save(
                            active_status["batch_id"],
                            active_status,
                            stage="chat_ready",
                            chat_ready=True,
                            error=None,
                        )
                    return self._save(
                        batch_id,
                        status,
                        stage="chat_ready",
                        indexed=True,
                        chat_ready=True,
                        generation_id=active["generation_id"],
                        registry_sha256=active["registry_sha256"],
                    )
                active_filename = active.get("filename")
                active_pages = {
                    str(page) for page in active.get("pages", []) if page is not None
                }
                if (
                    isinstance(active_filename, str)
                    and active_pages
                    and _projection_contains(
                        generation,
                        active["document_sha256"],
                        active_filename,
                        active_pages,
                    )
                ):
                    replacement = {
                        "batch_id": active["batch_id"],
                        "batch_created_at": active["batch_created_at"],
                        "projection_kind": "pdf",
                        "generation_id": generation.name,
                        "path": str(generation.resolve()),
                        "registry_sha256": registry_sha256,
                        "registry_snapshot": status.get("registry_snapshot"),
                        "pdf_registry_snapshot": status.get("pdf_registry_snapshot"),
                        "pdf_registry_sha256": status.get("pdf_registry_sha256"),
                        "web_registry_snapshot": status.get("web_registry_snapshot"),
                        "web_registry_sha256": status.get("web_registry_sha256"),
                        "document_sha256": active["document_sha256"],
                        "filename": active_filename,
                        "pages": sorted(active_pages),
                        "activated_at": _now(),
                        "manifest_sha256": status.get("manifest_sha256"),
                    }
                    self._activate(replacement)
                    self._save(
                        active_status["batch_id"],
                        active_status,
                        stage="chat_ready",
                        chat_ready=True,
                        error=None,
                        generation_id=generation.name,
                        registry_sha256=registry_sha256,
                    )
                    return self._save(
                        batch_id,
                        status,
                        stage="chat_ready",
                        indexed=True,
                        chat_ready=True,
                        generation_id=generation.name,
                        registry_sha256=registry_sha256,
                    )
                raise RuntimeError("a newer Wiki generation is already active")
            self._activate(
                {
                    "batch_id": batch_id,
                    "batch_created_at": status["created_at"],
                    "projection_kind": "pdf",
                    "generation_id": generation.name,
                    "path": str(generation.resolve()),
                    "registry_sha256": registry_sha256,
                    "registry_snapshot": status.get("registry_snapshot"),
                    "pdf_registry_snapshot": status.get("pdf_registry_snapshot"),
                    "pdf_registry_sha256": status.get("pdf_registry_sha256"),
                    "web_registry_snapshot": status.get("web_registry_snapshot"),
                    "web_registry_sha256": status.get("web_registry_sha256"),
                    "document_sha256": document_sha256,
                    "filename": filename,
                    "pages": sorted(pages),
                    "activated_at": _now(),
                    "manifest_sha256": status.get("manifest_sha256"),
                }
            )
            return self._save(
                batch_id, status, stage="chat_ready", chat_ready=True, error=None
            )
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            history = list(status.get("failure_history", []))
            history.append({"at": _now(), "attempt": attempt, "reason": reason})
            return self._save(
                batch_id,
                status,
                stage="failed",
                chat_ready=False,
                error=reason,
                failure_history=history,
            )

    def _publication_readiness_error(
        self, confirmation: dict[str, Any], active: dict[str, Any], *, verify_artifacts: bool = True,
    ) -> str | None:
        from .errors import RegistryError
        from .prepared_publication import verify_confirmed_readiness

        try:
            verify_confirmed_readiness(self, confirmation, active, verify_artifacts=verify_artifacts)
        except (OSError, RegistryError, RuntimeError, ValueError, sqlite3.Error) as exc:
            return f"{type(exc).__name__}: {exc}"
        return None

    def _report_completed_batch(self, status: dict[str, Any]) -> dict[str, Any]:
        try:
            _, active = self._active_projection()
        except (OSError, RuntimeError, ValueError):
            active = None
        try:
            confirmation = read_publication_receipt(self.queue_dir)
            check_offline_active_binding(confirmation, active)
            if not active:
                raise RuntimeError("no valid active generation for completed batch")
            if active.get("generation_id") != status.get("generation_id"):
                return status
            if not has_offline_publication(confirmation) and "kb_pages_sha256" not in active:
                return status
            if any(status.get(key) != active.get(key) for key in ("manifest_sha256", "public_registry_revision", "registry_database")):
                raise RuntimeError("completed batch does not match the active publication")
            error = self._publication_readiness_error(confirmation, active)
        except (OSError, RuntimeError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        return {**status, "stage": "failed", "chat_ready": False, "error": error} if error else status

    def refresh_checks(self, run_id: str) -> dict[str, Any]:
        """Refresh the existing writer after exact Registry approval."""
        with transaction_lock(self.queue_dir, "intake-writer"):
            return self._refresh_checks_unlocked(run_id)

    def _refresh_checks_unlocked(self, run_id: str, *, expected_prepared: dict[str, Any] | None = None) -> dict[str, Any]:
        prior_generation, metadata = self._active_projection()
        revision = public_revision(self.database)
        receipt = self.queue_dir / "public-refresh.json"
        previous = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
        check_offline_active_binding(previous, metadata)
        offline_predecessor = has_offline_publication(previous) or "kb_pages_sha256" in (metadata or {})
        prepared = previous.get("prepared_generation")
        adoption = previous.get("offline_adoption")
        from .prepared_publication import activate_native_successor, register_native_successor
        matching_revision = revision is not None and prepared and prepared.get("public_registry_revision") == revision
        if expected_prepared is not None and (prepared != expected_prepared or not adoption):
            raise RuntimeError("requested prepared publication is no longer registered")
        if (expected_prepared is not None or (adoption and not previous.get("chat_ready"))) and not matching_revision:
            raise RuntimeError("approved Registry revision changed before prepared activation")
        if (prior_generation is None or metadata is None) and revision is None:
            return {"status": "not_active", "run_id": run_id}
        if matching_revision:
            generation, prepared = _validated_projection(self.runtime_wiki_dir, prepared)
            if load_projection_manifest(generation, prepared) is None:
                raise RuntimeError("prepared public generation manifest is missing")
            if adoption is None:
                approved_projection_snapshot(self.runtime_wiki_dir, prepared, database=self.database)
                if offline_predecessor:
                    activate_native_successor(self, prepared)
                else:
                    self._activate(prepared)
            else:
                from .persistent import _exclusive_database_lock
                from .prepared_publication import check_adoption_state, installed_publication_stamps, verify_artifacts

                with _exclusive_database_lock(self.database):
                    seal = adoption["seal"]
                    if seal["metadata"] != prepared:
                        raise RuntimeError("registered prepared publication seal differs")
                    with generation_activation_lock(self.queue_dir):
                        check_adoption_state(self, seal, adoption["expected_active_sha256"], registered=True)
                    stamps = installed_publication_stamps(self, seal, revision)
                    verify_artifacts(self, seal, revision)
                    approved_projection_snapshot(self.runtime_wiki_dir, prepared, database=self.database)
                    self._activate(prepared, require_acknowledgment=True)
                    with generation_activation_lock(self.queue_dir):
                        if check_adoption_state(self, seal, adoption["expected_active_sha256"], registered=True)[1] != prepared:
                            raise RuntimeError("Chat confirmed different prepared publication metadata")
                        if installed_publication_stamps(self, seal, revision) != stamps:
                            raise RuntimeError("prepared files changed during Chat reload")
            return {"status": "chat_ready", "generation_id": generation.name, "run_id": run_id}
        metadata = metadata or {"batch_id": "public-registry", "batch_created_at": "", "projection_kind": "pdf"}
        manifest = load_projection_manifest(prior_generation, metadata)
        pdf_ids = _active_pdf_occurrence_ids(prior_generation, manifest)
        calendar_ids = _active_calendar_ids(self.database, manifest, pdf_ids)
        generation_id = "checks-" + uuid.uuid4().hex
        generation = self.runtime_wiki_dir / "generations" / generation_id
        snapshot = self.runtime_wiki_dir / "registry-snapshots" / f"{generation_id}.sqlite3"
        digest = _snapshot_registry(self.database, snapshot)
        revision = public_revision(snapshot)
        if revision is not None:
            pdf_ids, calendar_ids = _approved_pdf_scope(snapshot, repository_root=self.repository_root)
        web_items = list((manifest or {}).get("web_items", []))
        web_snapshot = _active_registry_snapshot(self.runtime_wiki_dir, metadata, "web", required=bool(web_items))
        generation.mkdir(parents=True)
        record_pages = revision is not None and (offline_predecessor or
            (not web_items and metadata.get("projection_kind") == "pdf"))
        rendered = render_runtime_registry(generation, web_database=snapshot if revision is not None else web_snapshot, pdf_database=snapshot,
            manifest={"web_items": web_items, "pdf_occurrence_ids": sorted(pdf_ids),
                "pdf_calendar_occurrence_ids": sorted(calendar_ids)}, fresh_generation=record_pages)
        manifest_sha = _write_projection_manifest(generation, generation_id, web_items=web_items,
            pdf_occurrence_ids=pdf_ids, pdf_calendar_occurrence_ids=calendar_ids,
            rendered_pages=rendered if record_pages else None)
        del rendered  # Release the rendered corpus before Chat builds its index.
        updated = {**metadata, "generation_id": generation_id, "path": str(generation.resolve()),
            "pdf_registry_snapshot": str(snapshot.resolve()), "pdf_registry_sha256": digest,
            "manifest_sha256": manifest_sha, "activated_at": _now(), "check_run_id": run_id}
        updated.pop("kb_pages_sha256", None)  # The new native generation does not include a prebuilt Chat artifact.
        if metadata.get("projection_kind") != "web":
            updated.update(registry_snapshot=str(snapshot.resolve()), registry_sha256=digest)
        if revision is not None:
            updated.update(_approved_snapshot_metadata(self.database, snapshot, digest))
            if offline_predecessor:
                register_native_successor(self, previous, metadata, updated)
            else:
                atomic_write_json(receipt, {"batch_id": "public-registry", "stage": "prepared", "chat_ready": False,
                    "public_registry_revision": revision, "prepared_generation": updated, "observed_at": _now()})
        if offline_predecessor:
            activate_native_successor(self, updated)
        else:
            self._activate(updated)
        return {"status": "chat_ready", "generation_id": generation_id, "run_id": run_id}

    def refresh_publication(self) -> dict[str, Any] | None:
        """The existing writer polls the durable approved revision, including after restart."""
        from climate_delivery.errors import LockStateError
        try:
            with transaction_lock(self.queue_dir, "intake-writer"):
                return self._refresh_publication_unlocked()
        except LockStateError as exc:
            # A contender reports failure without changing the owner's durable receipt.
            return {"batch_id": "public-registry", "stage": "failed", "status": "failed", "chat_ready": False,
                "error": type(exc).__name__, "observed_at": _now()}

    def _refresh_publication_unlocked(
        self, *, retry: bool = False, expected_prepared: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        revision = public_revision(self.database)
        if expected_prepared is not None and revision != expected_prepared["public_registry_revision"]:
            raise RuntimeError("approved Registry revision changed before prepared activation")
        if revision is None:
            return None
        receipt = self.queue_dir / "public-refresh.json"
        previous_raw = receipt.read_bytes() if receipt.is_file() else None
        previous = json.loads(previous_raw) if previous_raw is not None else {}
        if expected_prepared is not None and (previous.get("prepared_generation") != expected_prepared
                                               or not previous.get("offline_adoption")):
            raise RuntimeError("requested prepared publication is no longer registered")
        if previous.get("stage") == "awaiting_prepared" or (
                previous.get("offline_adoption") and not previous.get("chat_ready")
                and previous.get("public_registry_revision") != revision):
            from climate_delivery.errors import ClimateDeliveryError
            from .errors import RegistryError
            from .prepared_publication import find_active_publication, reconcile_superseded_adoption, resume_active_publication

            waiting = None
            try:
                if previous.get("public_registry_revision") != revision:
                    waiting = reconcile_superseded_adoption(self)
                    if waiting is None:
                        return None
                    previous, previous_raw = waiting, receipt.read_bytes()
                    revision = waiting["public_registry_revision"]
                _, active = self._active_projection()
                check_offline_active_binding(previous, active)
                if (active or {}).get("public_registry_revision") == revision:
                    registration, archive_sha, superseded = find_active_publication(self, previous, active)
                    if registration is not None:
                        return resume_active_publication(self, previous_raw, registration, archive_sha, superseded, apply=True)
                return waiting
            except (ClimateDeliveryError, RegistryError, RuntimeError, OSError, ValueError, sqlite3.Error) as exc:
                if waiting is not None:
                    return waiting
                failure = {"batch_id": "public-registry", "stage": "failed", "status": "failed", "chat_ready": False,
                        "public_registry_revision": revision, "observed_at": _now(),
                        "error": f"{type(exc).__name__}: {exc}", "active_generation_verified": False}
                if previous.get("public_registry_revision") == revision:
                    return {**previous, **failure, "active_generation_verified": False, "confirmation_error": failure["error"]}
                return failure
        from .prepared_publication import (
            archive_refresh_receipt, confirm_committed_preparation, failed_native_successor_of,
            find_active_publication, publication_active_evidence, resume_active_publication,
        )

        last_confirmed = previous.get("last_confirmed_generation")
        if previous.get("active_generation_verified", True):
            last_confirmed = previous.get("active_generation") or last_confirmed
        prepared = previous.get("prepared_generation") or {}
        adoption = previous.get("offline_adoption")
        offline_workflow = has_offline_publication(previous)
        active_binding_checked = False
        attempted_confirmation = False
        recover_predecessor = False
        failure_detail = None
        try:
            _, active = self._active_projection()
            offline_workflow = offline_workflow or "kb_pages_sha256" in (active or {})
            check_offline_active_binding(previous, active)
            active_binding_checked = True
            if not offline_workflow:
                last_confirmed = active or last_confirmed
            if (active or {}).get("public_registry_revision") == revision:
                recover_predecessor = expected_prepared is None and failed_native_successor_of(previous, active)
                if recover_predecessor:
                    attempted_confirmation = True
                    registration, archive_sha, superseded = find_active_publication(self, previous, active)
                    if registration is None:
                        raise RuntimeError("active predecessor has no verified confirmation")
                    return resume_active_publication(self, previous_raw, registration, archive_sha, superseded, apply=True)
                else:
                    if (previous.get("chat_ready") or prepared.get("generation_id") != active["generation_id"]
                            or previous.get("public_registry_revision") != revision):
                        return None
                    # Chat switched before a crash/lost receipt; record it without replaying reload.
                    if offline_workflow:
                        attempted_confirmation = True
                        if active != prepared:
                            raise RuntimeError("Chat confirmed different prepared publication metadata")
                        confirm_committed_preparation(self, adoption, prepared, revision)
                    result = {"status": "chat_ready", "generation_id": active["generation_id"]}
            else:
                if active is None:
                    with _read_only_connection(self.database) as connection:
                        if not connection.execute("SELECT 1 FROM registry_publication WHERE published_candidate_sha256 IS NOT NULL LIMIT 1").fetchone():
                            return None
                if not retry and previous.get("public_registry_revision") == revision and previous.get("retry_after") and _now() < previous["retry_after"]:
                    return None
                result = self._refresh_checks_unlocked("public-" + revision, expected_prepared=expected_prepared)
                _, active = self._active_projection()
            if expected_prepared is not None and active != expected_prepared:
                raise RuntimeError("Chat confirmed different prepared publication metadata")
            result.update(batch_id="public-registry", stage="chat_ready", chat_ready=True,
                public_registry_revision=active["public_registry_revision"], observed_at=_now(),
                active_generation=active, active_generation_verified=True)
        except Exception as exc:
            from datetime import timedelta
            result = {"batch_id": "public-registry", "stage": "failed", "status": "failed", "chat_ready": False,
                "public_registry_revision": revision, "error": type(exc).__name__, "observed_at": _now(),
                "retry_after": (datetime.fromisoformat(_now()) + timedelta(seconds=60)).isoformat()}
            try:
                _, actual = self._active_projection()
                result.update(active_generation=actual, active_generation_verified=True)
            except Exception:
                result.update(active_generation=None, active_generation_verified=False)
            offline_workflow = offline_workflow or "kb_pages_sha256" in (result["active_generation"] or {})
            if offline_workflow:
                result.update(publication_active_evidence(previous, result["active_generation"]))
                result["active_generation_verified"] = False
            else:
                result["last_confirmed_generation"] = last_confirmed
            failure_detail = f"{type(exc).__name__}: {exc}"
            if attempted_confirmation:
                result["confirmation_error"] = failure_detail
            if recover_predecessor or (offline_workflow and not active_binding_checked):
                if previous.get("offline_successor") is True:
                    result["offline_successor"] = True
                return result
        # The old active pointer remains authoritative until reload acknowledges this generation.
        current_raw = receipt.read_bytes() if receipt.is_file() else None
        current = json.loads(current_raw) if current_raw is not None else {}
        prepared = current.get("prepared_generation")
        registered = (isinstance(prepared, dict) and current.get("public_registry_revision")
                      == prepared.get("public_registry_revision") == result["public_registry_revision"])
        if registered:
            adoption = current.get("offline_adoption")
            result["prepared_generation"] = prepared
            actual = result.get("active_generation") or {}
            if not result["chat_ready"] and actual.get("generation_id") == prepared.get("generation_id"):
                can_confirm = (actual.get("public_registry_revision") == revision
                               and (expected_prepared is None or actual == expected_prepared))
                if offline_workflow:
                    result["active_generation_verified"] = False
                    if can_confirm and actual == prepared and not attempted_confirmation:
                        try:
                            confirm_committed_preparation(self, adoption, prepared, revision)
                        except Exception as exc:
                            result["confirmation_error"] = f"{type(exc).__name__}: {exc}"
                        else:
                            result["active_generation_verified"] = True
                if can_confirm and result.get("active_generation_verified"):
                    result = {"batch_id": "public-registry", "stage": "chat_ready", "status": "chat_ready", "chat_ready": True,
                        "generation_id": actual["generation_id"], "public_registry_revision": revision,
                        "active_generation": actual, "active_generation_verified": True, "observed_at": _now(),
                        "prepared_generation": prepared}
        failed_before_preparation = not result["chat_ready"] and not registered
        if registered and current.get("offline_adoption"):
            result["offline_adoption"] = current["offline_adoption"]
        if offline_workflow and not result.get("offline_adoption"):
            result["offline_successor"] = True
        if failed_before_preparation and failure_detail:
            result["preparation_error"] = failure_detail
        if failed_before_preparation and current_raw is not None and (
                current_raw != previous_raw or (current.get("offline_successor") and self.pending_pointer.exists()
                                                and current.get("public_registry_revision") != revision)):
            # A changed receipt or an outstanding activation still owns its registered generation.
            return result

        if registered and current.get("offline_successor"):
            for key in ("superseded_pending_sha256", "superseded_receipt_sha256"):
                if current.get(key):
                    result[key] = current[key]
        from climate_delivery.errors import GenerationError

        try:
            if failed_before_preparation and current_raw is not None:
                result["superseded_receipt_sha256"] = archive_refresh_receipt(self.queue_dir, current_raw)
            elif offline_workflow and current.get("stage") == "failed":
                archived = archive_refresh_receipt(self.queue_dir, current_raw)
                if result["chat_ready"]:
                    result["recovered_failure_sha256"] = archived
            atomic_write_json(receipt, result)
        except GenerationError as exc:
            if result["chat_ready"]:
                raise
            return {**result, "receipt_error": str(exc)}
        if offline_workflow and result.get("chat_ready") and result["active_generation"]["projection_kind"] == "web":
            from .web_ingest_pipeline import confirm_web_batch

            confirm_web_batch(self.queue_dir, result["active_generation"])
        return result

    def process_next(self) -> dict[str, Any] | None:
        if self.pending_pointer.is_file():
            receipt = self.queue_dir / "public-refresh.json"
            if receipt.is_file():
                previous = json.loads(receipt.read_text(encoding="utf-8"))
                if previous.get("offline_adoption") and not previous.get("chat_ready"):
                    return self.refresh_publication()
        resumable = {"queued", "processing", "imported", "indexed", "activating"}
        candidates: list[dict[str, Any]] = []
        for status_path in sorted(self.queue_dir.glob("*/status.json")):
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if status.get("registry_database") or status.get("stage") in resumable or status.get("stage") == "pending_review":
                if not status.get("registry_database") and not (
                    status.get("stage") == "queued"
                    and not status.get("imported")
                    and status.get("attempts", 0) == 0
                ):
                    # Preserve invalid historical work as-is; it must not block other queue items.
                    continue
                _validate_pdf_binding(status, self.database)
            ready_review = False
            if status.get("stage") == "pending_review":
                with sqlite3.connect(f"{self.database.resolve().as_uri()}?mode=ro", uri=True) as connection:
                    ready_review = not _pending_pdf_entities(connection, status["document_sha256"])
                revision = public_revision(self.database)
                try:
                    _, active = self._active_projection()
                except (OSError, RuntimeError):
                    return self.refresh_publication()
                ready_review = ready_review or revision != status.get("target_public_registry_revision") or (
                    (active or {}).get("public_registry_revision") == revision
                    and status.get("public_registry_revision") != revision)
            if status.get("stage") in resumable or ready_review:
                candidates.append({**status, "projection_kind": "pdf"})
        for status_path in sorted((self.queue_dir / "web").glob("*/status.json")):
            ready_review = False
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            retry_requested = (status_path.parent / "retry.json").is_file()
            request = None
            if status.get("stage") in resumable or status.get("stage") == "pending_review" or (status.get("stage") == "failed" and retry_requested):
                from .web_ingest_pipeline import read_web_activation_request, preflight_web_activation
                preflight_web_activation(self.queue_dir, status["batch_id"], self.database)
                try:
                    request = read_web_activation_request(self.queue_dir, status["batch_id"])
                except (ValueError, RuntimeError, OSError, sqlite3.Error):
                    pass  # Preserve ordinary invalid-request handling at dispatch.
            if status.get("stage") == "pending_review":
                try:
                    if request is None:
                        request=read_web_activation_request(self.queue_dir,status["batch_id"])
                    with sqlite3.connect(f"{self.database.as_uri()}?mode=ro",uri=True) as connection:
                        ready_review=all(connection.execute("SELECT 1 FROM registry_publication WHERE entity_kind='article' AND entity_id=? AND published_candidate_sha256 IS NOT NULL AND published_candidate_sha256=latest_candidate_sha256", (item["article_id"],)).fetchone() for item in request["web_items"])
                except (ValueError,RuntimeError,OSError,sqlite3.Error):
                    ready_review=False
            if status.get("stage") in resumable or ready_review or (
                status.get("stage") == "failed" and retry_requested
            ):
                candidates.append({
                    **status, "projection_kind": "web",
                })
        if not candidates:
            return self.refresh_publication()
        status = min(
            candidates,
            key=lambda item: (str(item.get("created_at", "")), str(item.get("batch_id", ""))),
        )
        batch_id = str(status.get("batch_id", ""))
        if status["projection_kind"] == "web":
            from .web_ingest_pipeline import WebIngestPipeline, preflight_web_activation

            preflight_web_activation(self.queue_dir, batch_id, self.database)
            return WebIngestPipeline(
                self.queue_dir,
                self.database,
                self.runtime_wiki_dir,
                self.reload_chat,
                repository_root=self.repository_root,
            ).process(batch_id)
        return self.process(batch_id)
