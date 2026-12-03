from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from climate_monitor.request_budget import (
    AGENT_PROTOCOL_VERSION,
    CANDIDATE_RECEIPT_POLICY,
    DEFAULT_FETCH_ATTEMPTS,
    DEFAULT_SEARCH_ATTEMPTS,
    DEFAULT_SEARCH_RESULTS,
    PROVIDER_NATIVE_SEARCH_POLICY,
    V2_AGENT_PROTOCOL_VERSION,
    provider_native_unbounded_search,
)

from climate_registry.acquisition import (
    AcquisitionIncompleteError,
    PublicationDatePolicy,
    load_acquisition_batch,
    verify_reportable_freeze,
)
from climate_registry.errors import RegistryInputError
from climate_registry.acquisition import ACQUISITION_WRITER_SCHEMA_VERSION
from climate_registry.contract import validate_registry_contract

JOB_ROOT = Path(__file__).resolve().parents[1] / "monitoring" / "jobs" / "weekly-climate-monitor-08h"
PROMPT_ROOT = JOB_ROOT / "prompts"
DEFAULT_TASK_PATH = JOB_ROOT / "task-definition.json"
DEFAULT_VERSION_ROOT = JOB_ROOT / ".task-versions"
TASK_SCHEMA = "climate-acquisition-task.v1"
STATE_SCHEMA = "climate-acquisition-task-state.v1"
BINDING_SCHEMA = "climate-acquisition-run-binding.v1"
PROMPT_NAMES = (
    "acquisition_task",
    "search_guidance",
    "relevance",
    "article_summary",
    "executive_summary",
)
_PROMPT_FILES = {
    "acquisition_task": ("v2", "acquisition-task-v2.prompt.md"),
    "search_guidance": ("v2", "pillar-b-search-v2.prompt.md"),
    "relevance": ("v1", "article-relevance-v1.prompt.md"),
    "article_summary": ("v1", "article-summary-v1.prompt.md"),
    "executive_summary": ("v1", "executive-summary-v1.prompt.md"),
}
MEETING_PROMPT_FILE = PROMPT_ROOT / "meeting-extraction-v1.prompt.md"
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SOURCE_INVENTORY_PATH = Path(__file__).resolve().parents[1] / "monitoring" / "supranational_sources.yaml"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_COMMIT_ENV = "CLIMATE_REPOSITORY_COMMIT_SHA"
SITE_SKILL_GUIDANCE_VERSION = "hermes-production-guidance.v1"
SITE_SKILL_GUIDANCE_MAX_BYTES = 1200
_SITE_SKILL_GUIDANCE_HEADING = "## Hermes production guidance"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_text(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _text_sha(value: str) -> str:
    return hashlib.sha256(_normalize_text(value).encode("utf-8")).hexdigest()


def resolve_repository_commit_sha() -> str:
    """Resolve one real repository revision before a managed run starts."""
    from climate_monitor.weekly_monitor.driver import validate_repository_commit_sha

    configured = os.environ.get(REPOSITORY_COMMIT_ENV)
    if configured is not None:
        try:
            return validate_repository_commit_sha(configured)
        except ValueError as exc:
            raise ValueError(f"{REPOSITORY_COMMIT_ENV}: {exc}") from exc
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=REPOSITORY_ROOT, check=True, capture_output=True, text=True,
        )
        return validate_repository_commit_sha(completed.stdout)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise ValueError(
            f"{REPOSITORY_COMMIT_ENV} is required outside a real Git checkout"
        ) from exc


def _canonical_existing_path(value: object, label: str) -> Path:
    raw = Path(str(value))
    if not raw.is_absolute():
        raise ValueError(f"{label} must be an absolute canonical regular file or directory")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"{label} must be an absolute canonical regular file or directory") from exc
    if resolved != raw or raw.is_symlink():
        raise ValueError(f"{label} must be an absolute canonical regular file or directory")
    return resolved


def _canonical_regular_file(value: object, label: str) -> Path:
    path = _canonical_existing_path(value, label)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"{label} must be an absolute canonical regular file")
    return path


def _canonical_directory(value: object, label: str) -> Path:
    path = _canonical_existing_path(value, label)
    if not path.is_dir():
        raise ValueError(f"{label} must be an absolute canonical directory")
    return path


def _source_inventory(source_keys: list[str]) -> dict[str, Any]:
    from climate_monitor.config import load_sources

    indexed = {source.key: source for source in load_sources(SOURCE_INVENTORY_PATH)}
    records = [asdict(indexed[key]) for key in source_keys]
    raw = canonical_json_bytes(records)
    return {
        "schema_version": "climate-source-inventory-binding.v1",
        "path": str(SOURCE_INVENTORY_PATH.resolve(strict=True)),
        "records": records,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _site_skill_inventory(source_keys: list[str]) -> dict[str, Any]:
    records = []
    for source_key in source_keys:
        relative_path = Path(".agents") / "skills" / f"climate-site-{source_key}" / "SKILL.md"
        path = REPOSITORY_ROOT / relative_path
        if not path.is_file():
            raise ValueError(f"missing site skill for source_key {source_key!r}: {relative_path}")
        text = _normalize_text(path.read_text(encoding="utf-8"))
        match = re.search(
            rf"(?ms)^{re.escape(_SITE_SKILL_GUIDANCE_HEADING)}\s*\n(.*?)(?=^#{{1,6}}\s|\Z)",
            text,
        )
        guidance = match.group(1).strip() if match else ""
        if not guidance:
            raise ValueError(
                f"site skill for source_key {source_key!r} is missing "
                f"{_SITE_SKILL_GUIDANCE_HEADING}"
            )
        if len(guidance.encode("utf-8")) > SITE_SKILL_GUIDANCE_MAX_BYTES:
            raise ValueError(
                f"site skill guidance for source_key {source_key!r} exceeds "
                f"{SITE_SKILL_GUIDANCE_MAX_BYTES} bytes"
            )
        records.append({
            "source_key": source_key,
            "path": relative_path.as_posix(),
            "version": SITE_SKILL_GUIDANCE_VERSION,
            "skill_sha256": _text_sha(text),
            "guidance": guidance,
            "guidance_sha256": _text_sha(guidance),
        })
    return {
        "schema_version": "climate-site-skill-inventory.v1",
        "records": records,
        "sha256": hashlib.sha256(canonical_json_bytes(records)).hexdigest(),
    }


def frozen_site_skill_hints(binding: Mapping[str, Any]) -> dict[str, str]:
    """Validate and return the immutable short guidance for each bound source."""
    inventory = binding.get("site_skill_inventory")
    if inventory is None:  # Historical bindings predate repo-backed Hermes hints.
        return {}
    if not isinstance(inventory, Mapping) or inventory.get("schema_version") != "climate-site-skill-inventory.v1":
        raise ValueError("unsupported frozen site skill inventory")
    records = inventory.get("records")
    if not isinstance(records, list) or hashlib.sha256(canonical_json_bytes(records)).hexdigest() != inventory.get("sha256"):
        raise ValueError("frozen site skill inventory hash differs")
    source_keys = binding.get("source_keys")
    if not isinstance(source_keys, list) or [row.get("source_key") for row in records if isinstance(row, Mapping)] != source_keys:
        raise ValueError("frozen site skill inventory does not match bound sources")
    hints = {}
    for row in records:
        if not isinstance(row, Mapping):
            raise ValueError("frozen site skill inventory contains an invalid record")
        source_key = row.get("source_key")
        guidance = row.get("guidance")
        if (
            row.get("version") != SITE_SKILL_GUIDANCE_VERSION
            or not isinstance(source_key, str)
            or not isinstance(guidance, str)
            or not guidance.strip()
            or len(guidance.encode("utf-8")) > SITE_SKILL_GUIDANCE_MAX_BYTES
            or _text_sha(guidance) != row.get("guidance_sha256")
            or source_key in hints
        ):
            raise ValueError("frozen site skill guidance is invalid")
        hints[source_key] = guidance
    return hints


def default_task_definition() -> dict[str, Any]:
    from climate_monitor.config import load_sources
    root = Path(__file__).resolve().parents[1]
    run_root = root / "output" / "acquisition-runs"
    run_root.mkdir(parents=True, exist_ok=True)

    prompts = {
        name: {
            "version": version,
            "text": (PROMPT_ROOT / filename).read_text(encoding="utf-8"),
        }
        for name, (version, filename) in _PROMPT_FILES.items()
    }
    return {
        "schema_version": TASK_SCHEMA,
        "task_id": "weekly-climate-monitor-acquisition",
        "parameters": {
            "report_date": "auto",
            "timezone": "America/New_York",
            "source_keys": [source.key for source in load_sources(SOURCE_INVENTORY_PATH)],
            "date_policy": {"mode": "unlimited"},
            "budgets": {
                "search_attempts": DEFAULT_SEARCH_ATTEMPTS,
                "search_results": DEFAULT_SEARCH_RESULTS,
                "fetch_attempts": DEFAULT_FETCH_ATTEMPTS,
                "retries_per_item": 2,
                "runtime_seconds": 3600,
            },
            "provider": "openai-api",
            "model": "gpt-5.6-luna",
        },
        "runtime": {
            "run_root": str(run_root),
        },
        "taxonomy": {
            "schema_version": "article-taxonomy-ref.v1",
            "path": "monitoring/taxonomies/article_categories.yaml",
            "version": "v1",
        },
        "prompts": prompts,
        "meeting": {
            "enabled": False,
            "prompt": {"version": "v1", "text": MEETING_PROMPT_FILE.read_text(encoding="utf-8")},
        },
    }


def _validate_date_policy(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("date_policy must be an object")
    mode = value.get("mode", "unlimited")
    if mode == "unlimited":
        if set(value) != {"mode"}:
            raise ValueError("unlimited date_policy accepts only mode")
        return {"mode": "unlimited"}
    if mode in {"recent", "last_n_days"}:
        raw_days = value.get("days")
        if type(raw_days) is not int or raw_days <= 0:
            raise ValueError("recent days must be a positive integer")
        return {"mode": "recent", "days": raw_days}
    if mode == "custom":
        try:
            start = date.fromisoformat(str(value["start"]))
            end = date.fromisoformat(str(value["end"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("custom date_policy requires ISO start and end") from exc
        if start > end:
            raise ValueError("custom date_policy start must not be after end")
        return {"mode": "custom", "start": start.isoformat(), "end": end.isoformat()}
    raise ValueError("date_policy mode must be unlimited, recent, or custom")


def validate_task_definition(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("task definition must be an object")
    required = {"schema_version", "task_id", "parameters", "runtime", "taxonomy", "prompts"}
    if set(value) not in {frozenset(required), frozenset(required | {"meeting"})}:
        raise ValueError(f"task definition fields must be exactly {sorted(required)} with optional meeting")
    if value.get("schema_version") != TASK_SCHEMA:
        raise ValueError(f"unsupported task definition schema_version; expected {TASK_SCHEMA}")
    task_id = str(value.get("task_id", "")).strip()
    if not task_id:
        raise ValueError("task_id is required")
    params = value.get("parameters")
    if not isinstance(params, Mapping):
        raise ValueError("parameters must be an object")
    parameter_fields = {"report_date", "timezone", "source_keys", "date_policy", "budgets"}
    optional = {"provider", "model", "exact_article_url"}
    if not parameter_fields <= set(params) <= parameter_fields | optional:
        raise ValueError(f"parameters fields must be {sorted(parameter_fields)} with optional {sorted(optional)}")
    report_date_value = str(params.get("report_date", ""))
    if report_date_value != "auto":
        try:
            report_date_value = date.fromisoformat(report_date_value).isoformat()
        except ValueError as exc:
            raise ValueError("report_date must be auto or an ISO calendar date") from exc
    tz_name = str(params.get("timezone", ""))
    try:
        ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError("timezone must be a valid IANA timezone") from exc
    source_keys = params.get("source_keys")
    if not isinstance(source_keys, list) or any(not isinstance(item, str) or not item.strip() for item in source_keys):
        raise ValueError("source_keys must be a list of non-empty strings")
    normalized_keys = [item.strip().lower() for item in source_keys]
    if len(set(normalized_keys)) != len(normalized_keys):
        raise ValueError("source_keys must not contain duplicates")
    from climate_monitor.config import load_sources
    inventory = {source.key: source for source in load_sources(SOURCE_INVENTORY_PATH)}
    unknown = sorted(set(normalized_keys) - inventory.keys())
    if unknown:
        raise ValueError(f"source_keys are not in the configured source inventory: {unknown}")
    exact_article_url = params.get("exact_article_url")
    if "exact_article_url" in params and (
        not isinstance(exact_article_url, str) or not exact_article_url.startswith("https://")
        or "?" in exact_article_url or "#" in exact_article_url
        or len(normalized_keys) != 1 or inventory[normalized_keys[0]].url != exact_article_url
    ):
        raise ValueError("exact_article_url must be the single configured HTTPS source URL with no query or fragment")
    budgets = params.get("budgets")
    budget_fields = {"search_attempts", "search_results", "fetch_attempts", "retries_per_item", "runtime_seconds"}
    if not isinstance(budgets, Mapping) or set(budgets) != budget_fields:
        raise ValueError(f"budgets fields must be exactly {sorted(budget_fields)}")
    normalized_budgets: dict[str, int] = {}
    for key in sorted(budget_fields):
        number = budgets[key]
        if isinstance(number, bool) or not isinstance(number, int) or number < (0 if key == "retries_per_item" else 1):
            raise ValueError(f"budget {key} must be a valid positive integer")
        normalized_budgets[key] = number
    if (("provider" in params) != ("model" in params)
            or ("provider" in params and not all(
                isinstance(params[key], str) and params[key].strip()
                for key in ("provider", "model")
            ))):
        raise ValueError("provider and model must both be absent or non-empty strings")
    provider, model = params.get("provider", "").strip(), params.get("model", "").strip()
    runtime = value.get("runtime")
    if not isinstance(runtime, Mapping) or set(runtime) not in ({"run_root"}, {"registry_database", "run_root"}):
        raise ValueError("runtime must contain run_root; historical registry_database is audit only")
    if not all(str(runtime.get(key, "")).strip() for key in runtime):
        raise ValueError("runtime paths are required")
    run_root = _canonical_directory(runtime["run_root"], "run root")
    taxonomy = value.get("taxonomy")
    taxonomy_fields = {"schema_version", "path", "version"}
    if not isinstance(taxonomy, Mapping) or set(taxonomy) != taxonomy_fields:
        raise ValueError(f"taxonomy fields must be exactly {sorted(taxonomy_fields)}")
    if taxonomy.get("schema_version") != "article-taxonomy-ref.v1" or not taxonomy.get("version") or not taxonomy.get("path"):
        raise ValueError("taxonomy reference is incomplete or unsupported")
    taxonomy_path = Path(str(taxonomy["path"]))
    root = Path(__file__).resolve().parents[1]
    resolved_taxonomy = taxonomy_path.resolve() if taxonomy_path.is_absolute() else (root / taxonomy_path).resolve()
    taxonomy_root = (root / "monitoring" / "taxonomies").resolve()
    if resolved_taxonomy.parent != taxonomy_root or not resolved_taxonomy.is_file():
        raise ValueError("taxonomy path must name an existing file in monitoring/taxonomies")
    taxonomy_schema = resolved_taxonomy.read_text(encoding="utf-8").splitlines()[0].partition(":")[2].strip()
    if taxonomy_schema != "article-category-taxonomy.v1" or str(taxonomy["version"]) != "v1":
        raise ValueError("taxonomy version/contract mismatch")
    prompts = value.get("prompts")
    if not isinstance(prompts, Mapping) or set(prompts) != set(PROMPT_NAMES):
        raise ValueError(f"prompts must contain exactly {list(PROMPT_NAMES)}")
    normalized_prompts: dict[str, dict[str, str]] = {}
    for name in PROMPT_NAMES:
        component = prompts[name]
        if not isinstance(component, Mapping) or set(component) != {"version", "text"}:
            raise ValueError(f"prompt {name} must contain only version and text")
        version = str(component.get("version", "")).strip()
        text = _normalize_text(str(component.get("text", "")))
        if not version or not text.strip():
            raise ValueError(f"prompt {name} version and text are required")
        normalized_prompts[name] = {"version": version, "text": text}
    acquisition = normalized_prompts["acquisition_task"]["text"]
    for component in PROMPT_NAMES[1:]:
        if component not in acquisition:
            raise ValueError(f"acquisition_task must reference prompt component {component}")
    search_text = normalized_prompts["search_guidance"]["text"]
    missing_placeholders = [
        placeholder for placeholder in (
            "${report_date}", "${date_policy_json}",
            "${search_time_guidance}", "${output_path_json}",
        ) if placeholder not in search_text
    ]
    if missing_placeholders:
        raise ValueError(f"search_guidance is missing required placeholders: {missing_placeholders}")
    if "climate_related" not in normalized_prompts["article_summary"]["text"]:
        raise ValueError("article_summary prompt contract is missing climate_related")
    if "executive_summary" not in normalized_prompts["executive_summary"]["text"]:
        raise ValueError("executive_summary prompt contract is missing executive_summary")
    meeting = value.get("meeting")
    if meeting is None:
        normalized_meeting = {
            "enabled": False,
            "prompt": {"version": "v1", "text": MEETING_PROMPT_FILE.read_text(encoding="utf-8")},
        }
    else:
        if not isinstance(meeting, Mapping) or set(meeting) != {"enabled", "prompt"}:
            raise ValueError("meeting must contain only enabled and prompt")
        if type(meeting.get("enabled")) is not bool:
            raise ValueError("meeting enabled must be a boolean")
        prompt = meeting.get("prompt")
        if not isinstance(prompt, Mapping) or set(prompt) != {"version", "text"}:
            raise ValueError("meeting prompt must contain only version and text")
        prompt_version = str(prompt.get("version", "")).strip()
        prompt_text = _normalize_text(str(prompt.get("text", "")))
        if not prompt_version or not prompt_text.strip():
            raise ValueError("meeting prompt version and text are required")
        normalized_meeting = {
            "enabled": meeting["enabled"],
            "prompt": {"version": prompt_version, "text": prompt_text},
        }
    return {
        "schema_version": TASK_SCHEMA,
        "task_id": task_id,
        "parameters": {
            "report_date": report_date_value,
            "timezone": tz_name,
            "source_keys": normalized_keys,
            "date_policy": _validate_date_policy(params["date_policy"]),
            "budgets": normalized_budgets,
            **({"provider": provider} if "provider" in params else {}),
            **({"model": model} if "model" in params else {}),
            **({"exact_article_url": exact_article_url} if "exact_article_url" in params else {}),
        },
        "runtime": {"run_root": str(run_root)},
        "taxonomy": {key: str(taxonomy[key]).strip() for key in ("schema_version", "path", "version")},
        "prompts": normalized_prompts,
        "meeting": normalized_meeting,
    }


def _resolved_report_date(parameters: Mapping[str, Any], now: datetime | None = None) -> date:
    configured = parameters["report_date"]
    if configured != "auto":
        return date.fromisoformat(configured)
    instant = now or _utc_now()
    return instant.astimezone(ZoneInfo(parameters["timezone"])).date()


def _resolved_date_range(parameters: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    policy = parameters["date_policy"]
    report_date = _resolved_report_date(parameters, now)
    if policy["mode"] == "unlimited":
        return {"mode": "unlimited", "start": None, "end": None}
    if policy["mode"] == "recent":
        start = report_date - timedelta(days=policy["days"] - 1)
        return {"mode": "recent", "start": start.isoformat(), "end": report_date.isoformat()}
    return {"mode": "custom", "start": policy["start"], "end": policy["end"]}


def effective_task(value: Mapping[str, Any]) -> dict[str, Any]:
    definition = validate_task_definition(value)
    hashes = {name: _text_sha(definition["prompts"][name]["text"]) for name in PROMPT_NAMES}
    prompt_versions = {name: definition["prompts"][name]["version"] for name in PROMPT_NAMES}
    return {
        "task_id": definition["task_id"],
        "parameters": copy.deepcopy(definition["parameters"]),
        "runtime": copy.deepcopy(definition["runtime"]),
        "taxonomy": copy.deepcopy(definition["taxonomy"]),
        "taxonomy_sha256": hashlib.sha256((Path(__file__).resolve().parents[1] / definition["taxonomy"]["path"]).read_bytes()).hexdigest(),
        "prompt_versions": prompt_versions,
        "prompt_hashes": hashes,
    }


def definition_view(definition: Mapping[str, Any], *, version: int) -> dict[str, Any]:
    normalized = validate_task_definition(definition)
    effective = effective_task(normalized)
    return {
        "version": version,
        "definition": normalized,
        "effective": effective,
        "resolved_date_range": _resolved_date_range(effective["parameters"]),
        "effective_prompts": copy.deepcopy(normalized["prompts"]),
        "effective_meeting": {
            "enabled": normalized["meeting"]["enabled"],
            "prompt": copy.deepcopy(normalized["meeting"]["prompt"]),
            "prompt_sha256": _text_sha(normalized["meeting"]["prompt"]["text"]),
        },
        "hashes": {
            "definition_sha256": _sha(normalized),
            "effective_sha256": _sha(effective),
            "components": copy.deepcopy(effective["prompt_hashes"]),
            "meeting": _text_sha(normalized["meeting"]["prompt"]["text"]),
        },
    }


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@contextmanager
def _exclusive_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield descriptor
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


@contextmanager
def _exclusive_lock_nowait(path: Path):
    """Take an interprocess lock or reject instead of silently overlapping."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("managed acquisition state is already owned by another run") from exc
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


class TaskDefinitionStore:
    def __init__(self, active_path: str | Path = DEFAULT_TASK_PATH, version_root: str | Path = DEFAULT_VERSION_ROOT):
        self.active_path = Path(active_path)
        self.version_root = Path(version_root)

    def _state(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.active_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"task definition not configured: {self.active_path}") from exc
        if isinstance(payload, dict) and payload.get("schema_version") == "climate-acquisition-task-bootstrap.v1":
            definition = default_task_definition()
            return {
                "schema_version": STATE_SCHEMA,
                "version": 1,
                "saved_at": str(payload.get("created_at", "2026-09-10T00:00:00Z")),
                "saved_by": "repository-bootstrap",
                "definition_sha256": _sha(definition),
                "definition": definition,
                "_raw_definition": copy.deepcopy(definition),
            }
        if not isinstance(payload, dict) or payload.get("schema_version") != STATE_SCHEMA:
            raise ValueError(f"unsupported or malformed task state at {self.active_path}")
        if not isinstance(payload.get("version"), int) or payload["version"] < 1:
            raise ValueError("task state version must be a positive integer")
        raw_definition = payload.get("definition", {})
        if payload.get("definition_sha256") != _sha(raw_definition):
            raise ValueError("task definition hash mismatch")
        payload["_raw_definition"] = copy.deepcopy(raw_definition)
        payload["definition"] = validate_task_definition(raw_definition)
        return payload

    def load(self, *, include_raw: bool = False) -> dict[str, Any]:
        state = self._state()
        result = definition_view(state["definition"], version=state["version"])
        # Historical states predate the optional meeting section.  Keep their
        # stored identity readable even though the API supplies a disabled UI default.
        result["hashes"]["definition_sha256"] = state["definition_sha256"]
        result.update(saved_at=state["saved_at"], saved_by=state["saved_by"])
        if include_raw:
            result["_raw_definition"] = copy.deepcopy(state["_raw_definition"])
        return result

    def preview(self, definition: Mapping[str, Any]) -> dict[str, Any]:
        try:
            version = self._state()["version"]
        except FileNotFoundError:
            version = 0
        return definition_view(definition, version=version)

    def save(self, definition: Mapping[str, Any], *, expected_version: int | None = None, actor: str) -> dict[str, Any]:
        with _exclusive_lock(self.active_path.parent / ".task-definition.lock"):
            return self._save_locked(definition, expected_version=expected_version, actor=actor)

    def _save_locked(self, definition: Mapping[str, Any], *, expected_version: int | None, actor: str) -> dict[str, Any]:
        normalized = validate_task_definition(definition)
        current: dict[str, Any] | None = None
        try:
            current = self._state()
            previous = current["version"]
        except FileNotFoundError:
            previous = 0
        if expected_version is not None and expected_version != previous:
            raise RuntimeError(f"task version conflict: expected {expected_version}, current {previous}")
        version = previous + 1
        state = {
            "schema_version": STATE_SCHEMA,
            "version": version,
            "saved_at": _rfc3339(_utc_now()),
            "saved_by": actor,
            "definition_sha256": _sha(normalized),
            "definition": normalized,
        }
        encoded = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        if previous:
            assert current is not None
            previous_path = self.version_root / f"{previous:08d}.json"
            if not previous_path.exists():
                stored = json.loads(self.active_path.read_text(encoding="utf-8"))
                if stored.get("schema_version") == STATE_SCHEMA:
                    # Preserve historical definitions and their original hash exactly;
                    # validation may have supplied a disabled optional meeting section.
                    previous_encoded = self.active_path.read_bytes()
                else:
                    previous_encoded = json.dumps(
                        {key: value for key, value in current.items() if key != "_raw_definition"},
                        ensure_ascii=False, sort_keys=True, indent=2
                    ).encode("utf-8") + b"\n"
                _atomic_write(previous_path, previous_encoded)
        version_path = self.version_root / f"{version:08d}.json"
        if version_path.exists():
            raise RuntimeError(f"task version already exists: {version}")
        _atomic_write(version_path, encoded)
        try:
            _atomic_write(self.active_path, encoded)
        except Exception:
            version_path.unlink(missing_ok=True)
            raise
        return self.load()

    def versions(self) -> list[dict[str, Any]]:
        current = self.load()["version"]
        result = []
        if self.version_root.exists():
            for path in sorted(self.version_root.glob("[0-9]" * 8 + ".json")):
                payload = json.loads(path.read_text(encoding="utf-8"))
                result.append({
                    "version": payload["version"],
                    "saved_at": payload["saved_at"],
                    "saved_by": payload["saved_by"],
                    "definition_sha256": payload["definition_sha256"],
                    "active": payload["version"] == current,
                })
        if not result:
            state = self._state()
            result.append({key: state[key] for key in ("version", "saved_at", "saved_by", "definition_sha256")} | {"active": True})
        return result

    def _version(self, version: int) -> dict[str, Any]:
        path = self.version_root / f"{version:08d}.json"
        if not path.exists():
            state = self._state()
            if state["version"] == version:
                return state
            raise KeyError(f"task version {version} not found")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != version or payload.get("definition_sha256") != _sha(payload.get("definition", {})):
            raise ValueError(f"task version {version} is invalid")
        payload["_raw_definition"] = copy.deepcopy(payload["definition"])
        payload["definition"] = validate_task_definition(payload["definition"])
        return payload

    def diff(self, old_version: int, new_version: int) -> dict[str, Any]:
        old, new = self._version(old_version), self._version(new_version)
        old_view, new_view = definition_view(old["definition"], version=old_version), definition_view(new["definition"], version=new_version)
        old_view["hashes"]["definition_sha256"] = old["definition_sha256"]
        new_view["hashes"]["definition_sha256"] = new["definition_sha256"]
        return {
            "old_version": old_version,
            "new_version": new_version,
            "effective_changed": old_view["hashes"]["effective_sha256"] != new_view["hashes"]["effective_sha256"],
            "changed_components": [name for name in PROMPT_NAMES if old_view["hashes"]["components"][name] != new_view["hashes"]["components"][name]],
            "meeting_changed": (
                old_view["effective_meeting"]["enabled"] != new_view["effective_meeting"]["enabled"]
                or old_view["hashes"]["meeting"] != new_view["hashes"]["meeting"]
                or old_view["effective_meeting"]["prompt"]["version"]
                != new_view["effective_meeting"]["prompt"]["version"]
            ),
            "old_hashes": old_view["hashes"],
            "new_hashes": new_view["hashes"],
        }

    def restore(self, version: int, *, expected_version: int, actor: str) -> dict[str, Any]:
        return self.save(self._version(version)["definition"], expected_version=expected_version, actor=actor)


def managed_report_inputs(definition: Mapping[str, Any], run_id: str) -> dict[str, str]:
    """Resolve the report paths frozen into a managed acquisition binding."""
    run_root = Path(definition["runtime"]["run_root"])
    run_dir = run_root / run_id
    return {
        "acquisition_batch": str(run_dir / "report-acquisition-batch.json"),
        "web_listening_manifest": str(run_dir / "report-web-listening-manifest.json"),
        "pillar_b_artifact": str(run_dir / "report-pillar-b.json"),
        "staging_dir": str(run_dir / "report-staging"),
        "state_dir": os.environ.get(
            "CLIMATE_MANAGED_STATE_DIR", str(REPOSITORY_ROOT / "monitoring" / "state")
        ),
        "source_dir": os.environ.get(
            "CLIMATE_MANAGED_SOURCE_DIR", str(REPOSITORY_ROOT / "sources")
        ),
        "wiki_dir": os.environ.get(
            "CLIMATE_MANAGED_WIKI_DIR", str(REPOSITORY_ROOT / "wiki")
        ),
    }


def build_task_binding(
    definition: Mapping[str, Any], *, task_version: int, run_id: str,
    attempt: int, created_at: datetime | None = None,
    definition_sha256: str | None = None,
    acquisition_kind: str = "report",
) -> dict[str, Any]:
    raw_definition = copy.deepcopy(dict(definition))
    raw_sha256 = _sha(raw_definition)
    if definition_sha256 is not None and definition_sha256 != raw_sha256:
        raise ValueError("task definition hash mismatch")
    # Validate historical identity before deriving a new execution definition.
    # Stored definitions and already-frozen bindings are never migrated.
    normalized = validate_task_definition(raw_definition)
    for key in ("provider", "model"):
        raw_definition["parameters"].pop(key, None)
        normalized["parameters"].pop(key, None)
    execution_definition = raw_definition if definition_sha256 is not None else normalized
    if normalized["parameters"].get("exact_article_url") and acquisition_kind != "weekly_search":
        raise ValueError("exact_article_url is available only for weekly_search")
    from climate_registry.publication import resolve_database
    configured_database = _canonical_regular_file(resolve_database(), "registry database")
    connection = sqlite3.connect(f"{configured_database.as_uri()}?mode=ro", uri=True)
    try:
        schema_version = validate_registry_contract(connection)
    except (sqlite3.Error,RegistryInputError) as exc:
        raise ValueError(f"registry database contract is invalid: {exc}") from exc
    finally:
        connection.close()
    if schema_version < ACQUISITION_WRITER_SCHEMA_VERSION:
        raise ValueError(f"registry database must use schema {ACQUISITION_WRITER_SCHEMA_VERSION} or later; found {schema_version}; run migrate-publication --apply")
    view = definition_view(normalized, version=task_version)
    parameters = normalized["parameters"]
    frozen_at = created_at or _utc_now()
    repository_commit_sha = resolve_repository_commit_sha()
    report_date = _resolved_report_date(parameters, frozen_at)
    policy_input = parameters["date_policy"]
    policy = PublicationDatePolicy.resolve(policy_input, anchor_date=report_date, frozen_at=_rfc3339(frozen_at))
    run_root = Path(normalized["runtime"]["run_root"])
    from climate_monitor.config import load_site_scopes
    from climate_monitor.models import MonitorSource
    from climate_monitor.web_listening_adapter import _url_allowed, gateway_configuration

    source_inventory = _source_inventory(parameters["source_keys"])
    scopes = {scope.source_key: scope for scope in load_site_scopes(
        REPOSITORY_ROOT / "monitoring" / "site_scopes.yaml"
    ) if scope.source_key in parameters["source_keys"]}
    if target := parameters.get("exact_article_url"):
        scope = scopes.get(parameters["source_keys"][0])
        if scope is None or not _url_allowed(target, scope):
            raise ValueError("exact_article_url must belong to its reviewed site scope")
    scope_records = [asdict(scopes[key]) for key in parameters["source_keys"] if key in scopes]
    scope_inventory = {
        "records": scope_records,
        "sha256": hashlib.sha256(canonical_json_bytes(scope_records)).hexdigest(),
    }
    gateway = gateway_configuration(
        [MonitorSource(**record) for record in source_inventory["records"]], scopes,
        budget_limit=parameters["budgets"]["fetch_attempts"],
    )
    return {
        "schema_version": BINDING_SCHEMA,
        "run_id": run_id,
        "attempt": attempt,
        "trigger": "manual",
        "created_at": _rfc3339(frozen_at),
        "task_id": normalized["task_id"],
        "task_version": task_version,
        "definition_sha256": _sha(execution_definition),
        "effective_sha256": view["hashes"]["effective_sha256"],
        "repository_commit_sha": repository_commit_sha,
        "taxonomy_sha256": view["effective"]["taxonomy_sha256"],
        "taxonomy_definition_yaml": (REPOSITORY_ROOT / normalized["taxonomy"]["path"]).read_bytes().decode("utf-8"),
        "prompt_hashes": view["hashes"]["components"],
        "prompt_versions": view["effective"]["prompt_versions"],
        "report_date": report_date.isoformat(),
        "timezone": parameters["timezone"],
        "resolved_date_range": _resolved_date_range(parameters, frozen_at),
        "date_policy": policy.to_dict(),
        "budgets": copy.deepcopy(parameters["budgets"]),
        "source_keys": copy.deepcopy(parameters["source_keys"]),
        "source_inventory": source_inventory,
        "site_scope_inventory": scope_inventory,
        "site_skill_inventory": _site_skill_inventory(parameters["source_keys"]),
        "governed_gateway": gateway,
        "meeting": {
            "enabled": normalized["meeting"]["enabled"],
            "prompt_version": normalized["meeting"]["prompt"]["version"],
            "prompt_sha256": view["hashes"]["meeting"],
            "prompt_text": normalized["meeting"]["prompt"]["text"],
        },
        "agent_protocol": (
            {
                "version": V2_AGENT_PROTOCOL_VERSION,
                "search_policy": PROVIDER_NATIVE_SEARCH_POLICY,
            }
            if acquisition_kind == "weekly_search"
            else {
                "version": AGENT_PROTOCOL_VERSION,
                "search_policy": PROVIDER_NATIVE_SEARCH_POLICY,
                "candidate_policy": CANDIDATE_RECEIPT_POLICY,
            }
        ),
        "acquisition_lineage_id": f"acq-{run_id}",
        "acquisition_batch_id": f"acq-{run_id}-attempt-{attempt}",
        "checkpoint_dir": str(run_root / run_id / "checkpoint"),
        "registry_database": str(configured_database),
        "registry_routing": "environment",
        "frozen_report_input": str(run_root / run_id / "frozen-report-input.json"),
        "report_inputs": managed_report_inputs(normalized, run_id),
        "definition": execution_definition,
    }


Launcher = Callable[[dict[str, Any]], int | Mapping[str, Any]]


class ManagementService:
    def __init__(
        self, *, store: TaskDefinitionStore, runtime_root: str | Path,
        launcher: Launcher | None = None, meeting_launcher: Launcher | None = None,
    ):
        self.store = store
        configured = Path(store.load()["definition"]["runtime"]["run_root"])
        supplied = _canonical_directory(runtime_root, "run root")
        if supplied != configured:
            raise ValueError("management runtime root must equal the task definition run_root")
        self.runtime_root = configured
        self._launcher = launcher or self._launch_process
        self._meeting_launcher = meeting_launcher or self._launch_meeting_process

    @classmethod
    def from_environment(cls) -> "ManagementService":
        store = TaskDefinitionStore(
            os.environ.get("CLIMATE_TASK_CONFIG", str(DEFAULT_TASK_PATH)),
            os.environ.get("CLIMATE_TASK_VERSION_DIR", str(DEFAULT_VERSION_ROOT)),
        )
        configured = Path(store.load()["definition"]["runtime"]["run_root"])
        override = os.environ.get("CLIMATE_ACQUISITION_RUN_DIR")
        return cls(store=store, runtime_root=override or configured)

    def _run_dir(self, run_id: str) -> Path:
        if not _SAFE_RUN_ID.fullmatch(run_id):
            raise KeyError("invalid run id")
        return self.runtime_root / run_id

    def _attempt_path(self, run_id: str, attempt: int) -> Path:
        return self._run_dir(run_id) / f"attempt-{attempt}.json"

    @staticmethod
    def _state_lock_path(binding: Mapping[str, Any]) -> Path:
        return Path(binding["report_inputs"]["state_dir"]) / ".managed-acquisition.lock"

    @staticmethod
    def _pid_is_alive(value: object) -> bool:
        if not isinstance(value, int) or value <= 0:
            return False
        try:
            os.kill(value, 0)
        except (OSError, ValueError):
            return False
        return True

    def _assert_no_startup_owner(self, binding: Mapping[str, Any], *, exclude_run_id: str | None = None) -> None:
        """Cover the short interval before a launched child acquires the state lock."""
        state_dir = str(Path(binding["report_inputs"]["state_dir"]))
        for path in self.runtime_root.iterdir():
            if not path.is_dir() or path.name == exclude_run_id:
                continue
            try:
                active = self.binding(path.name)
                if str(Path(active["report_inputs"]["state_dir"])) != state_dir:
                    continue
                run_lock = path / ".run.lock"
                if run_lock.is_file():
                    try:
                        with _exclusive_lock_nowait(run_lock):
                            pass
                    except RuntimeError as exc:
                        raise RuntimeError(
                            f"managed acquisition state is already owned by run {path.name}"
                        ) from exc
                result_path = path / f"attempt-{active['attempt']}-result.json"
                if result_path.exists():
                    continue
                runtime = json.loads((path / "runtime.json").read_text(encoding="utf-8"))
                launched = datetime.fromisoformat(
                    str(runtime.get("launched_at", "")).replace("Z", "+00:00")
                )
                recent_launch = (_utc_now() - launched).total_seconds() <= 300
                if recent_launch or self._pid_is_alive(runtime.get("pid")):
                    raise RuntimeError(
                        f"managed acquisition state is already owned by run {path.name}"
                    )
            except RuntimeError:
                raise
            except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue

    def _existing_scheduled_run(self, binding: Mapping[str, Any]) -> str | None:
        """Return the immutable same-task/date scheduled run, if one exists."""
        for path in sorted(self.runtime_root.iterdir()):
            if not path.is_dir() or not (path / "binding.json").is_file():
                continue
            try:
                existing = json.loads(
                    (path / "binding.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if (
                existing.get("trigger") == "scheduled"
                and existing.get("task_id") == binding.get("task_id")
                and existing.get("report_date") == binding.get("report_date")
                and existing.get("acquisition_kind", "report") == binding.get("acquisition_kind", "report")
            ):
                return path.name
        return None

    def _launch_process(self, binding: dict[str, Any]) -> int:
        attempt_path = self._attempt_path(binding["run_id"], binding["attempt"])
        script = Path(__file__).resolve().parents[1] / "scripts" / "run_agent_acquisition.py"
        log_path = self._run_dir(binding["run_id"]) / f"attempt-{binding['attempt']}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = log_path.open("ab")
        try:
            command = [sys.executable, str(script), "--binding", str(attempt_path.resolve())]
            if binding.get("execution_mode") == "ingest_only":
                command.append("--ingest-only")
            process = subprocess.Popen(
                command,
                cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
            )
            threading.Thread(
                target=process.wait,
                name=f"acquisition-reaper-{process.pid}",
                daemon=True,
            ).start()
        finally:
            log.close()
        return process.pid

    def _launch_meeting_process(self, binding: dict[str, Any]) -> int:
        run_dir = self._run_dir(binding["acquisition_run_id"])
        binding_path = run_dir / f"meeting-{binding['meeting_attempt']}.json"
        _atomic_write(
            binding_path,
            json.dumps(binding, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n",
        )
        script = Path(__file__).resolve().parents[1] / "scripts" / "run_meeting_extraction.py"
        log = (run_dir / f"meeting-{binding['meeting_attempt']}.log").open("ab")
        try:
            process = subprocess.Popen(
                [sys.executable, str(script), "--binding", str(binding_path.resolve())],
                cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
            )
            threading.Thread(target=process.wait, name=f"meeting-reaper-{process.pid}", daemon=True).start()
        finally:
            log.close()
        return process.pid

    def start_meetings(self, run_id: str, *, retry_failed: bool = False) -> dict[str, Any]:
        """Start meeting extraction for an already stored acquisition batch."""
        acquisition = self.binding(run_id)
        from climate_registry.publication import resolve_database
        resolve_database(frozen=acquisition["registry_database"])
        meeting = acquisition.get("meeting") or {"enabled": False}
        if not retry_failed and not meeting["enabled"]:
            raise RuntimeError("meeting module is disabled in the frozen acquisition task version")
        # Readback proves the requested batch exists before launching an isolated child.
        load_acquisition_batch(acquisition["registry_database"], acquisition["acquisition_batch_id"])
        from climate_monitor.meetings import active_meeting_run

        active = active_meeting_run(
            acquisition["registry_database"], acquisition["acquisition_batch_id"],
        )
        if active is not None:
            return {
                "accepted": True, "run_id": run_id, "meeting_attempt": None, "pid": None,
                "task_version": active.get("task_version", acquisition["task_version"]),
                "prompt_version": active.get("prompt_version", meeting.get("prompt_version")),
                "prompt_sha256": active.get("prompt_sha256", meeting.get("prompt_sha256")),
                "retry_meeting_run_id": active.get("retry_of_meeting_run_id"),
                "meeting_run_id": active["meeting_run_id"], "attached": True,
            }
        attempt = int(time.time_ns())
        retry_run = None
        if retry_failed:
            from climate_monitor.meetings import meeting_retry_run

            retry_run = meeting_retry_run(
                acquisition["registry_database"], batch_id=acquisition["acquisition_batch_id"],
            )
            if retry_run is None:
                raise RuntimeError("no partial or failed meeting run is available to retry")
            prompt_version = retry_run["prompt_version"]
            prompt_sha256 = retry_run["prompt_sha256"]
            prompt_text = retry_run["prompt_text"]
            identity = {key: retry_run[key] for key in ("provider", "model") if key in retry_run}
            if identity == {"provider": "", "model": ""}:
                identity = {}  # Persisted absence is an empty pair, never a partial pair.
            task_version = retry_run["task_version"]
        else:
            prompt_version = meeting["prompt_version"]
            prompt_sha256 = meeting["prompt_sha256"]
            prompt_text = meeting["prompt_text"]
            identity = {key: meeting[key] for key in ("provider", "model") if key in meeting}
            task_version = acquisition["task_version"]
        if identity and (set(identity) != {"provider", "model"} or not all(
            isinstance(value, str) and value.strip() for value in identity.values()
        )):
            raise ValueError("provider and model must both be absent or non-empty strings")
        from climate_monitor.hermes_identity import load_snapshot
        load_snapshot(self._run_dir(run_id), acquisition.get("hermes_snapshot"))
        binding = {
            "schema_version": "climate-meeting-worker-binding.v1",
            "hermes_snapshot": acquisition.get("hermes_snapshot"),
            "acquisition_binding_path": str(self._attempt_path(run_id, acquisition["attempt"]).resolve()),
            "acquisition_run_id": run_id,
            "acquisition_batch_id": acquisition["acquisition_batch_id"],
            "registry_database": acquisition["registry_database"],
            "meeting_attempt": attempt,
            "retry_failed": retry_failed,
            "retry_meeting_run_id": retry_run["meeting_run_id"] if retry_run else None,
            "task_version": task_version,
            "prompt_version": prompt_version,
            "prompt_sha256": prompt_sha256,
            "prompt_text": prompt_text,
            **identity,
        }
        launched = self._meeting_launcher(copy.deepcopy(binding))
        launch = dict(launched) if isinstance(launched, Mapping) else {"pid": launched}
        return {
            "accepted": True, "run_id": run_id, "meeting_attempt": attempt,
            "pid": launch.get("pid"), "task_version": task_version,
            "prompt_version": binding["prompt_version"], "prompt_sha256": binding["prompt_sha256"],
            "retry_meeting_run_id": binding["retry_meeting_run_id"],
        }

    def meeting_progress(self, run_id: str) -> dict[str, Any]:
        from climate_monitor.meetings import meeting_status

        binding = self.binding(run_id)
        status = meeting_status(
            binding["registry_database"], batch_id=binding["acquisition_batch_id"],
        )
        frozen = binding.get("meeting") or {"enabled": False}
        return {
            "acquisition_run_id": run_id, "batch_id": binding["acquisition_batch_id"],
            "automatic_enabled": bool(frozen.get("enabled")),
            "automatic_worker": self._automatic_meeting_result(run_id, binding),
            **status,
        }

    def _automatic_meeting_result(
        self, run_id: str, acquisition_binding: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        run_dir = self._run_dir(run_id)
        candidates = []
        for path in run_dir.glob("meeting-auto-*-result.json"):
            match = re.fullmatch(r"meeting-auto-(\d+)-result\.json", path.name)
            if match:
                candidates.append((int(match.group(1)), path))
        if not candidates:
            return None
        meeting_attempt, result_path = max(candidates)
        binding_path = result_path.with_name(result_path.name.removesuffix("-result.json") + ".json")
        try:
            worker_binding = json.loads(binding_path.read_text(encoding="utf-8"))
            result = json.loads(result_path.read_text(encoding="utf-8"))
            bound_database = Path(worker_binding["registry_database"]).resolve()
            expected_database = Path(acquisition_binding["registry_database"]).resolve()
            if (
                worker_binding.get("schema_version") != "climate-meeting-worker-binding.v1"
                or worker_binding.get("meeting_attempt") != meeting_attempt
                or worker_binding.get("acquisition_run_id") != run_id
                or worker_binding.get("acquisition_batch_id") != acquisition_binding["acquisition_batch_id"]
                or bound_database != expected_database
                or not isinstance(result, Mapping)
            ):
                raise ValueError("meeting worker result binding mismatch")
        except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
            return {"status": "result_unreadable", "error": "meeting worker result could not be read"}
        if result.get("status") not in {"launch_failed", "worker_failed"}:
            return None
        return {
            "status": result["status"],
            "error": " ".join(str(result.get("error") or "meeting worker failed").split())[:800],
        }

    def _meeting_query_context(self) -> tuple[str, dict[str, Any]]:
        from climate_monitor.meetings import meeting_status

        loaded = self.store.load()
        from climate_registry.publication import resolve_database
        database = str(resolve_database())
        context = {
            "meeting_enabled": loaded["definition"]["meeting"]["enabled"],
            "target_batch_id": None,
            "task_version": loaded["version"],
        }
        if self.runtime_root.exists():
            for path in sorted(self.runtime_root.iterdir(), reverse=True):
                binding_path = path / "binding.json"
                if not binding_path.is_file():
                    continue
                try:
                    binding = json.loads(binding_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if binding.get("task_id") != loaded["definition"]["task_id"]:
                    continue
                context.update(
                    meeting_enabled=bool((binding.get("meeting") or {}).get("enabled")),
                    target_batch_id=binding.get("acquisition_batch_id"),
                    task_version=binding.get("task_version"),
                )
                if context["target_batch_id"]:
                    runs = meeting_status(database, batch_id=context["target_batch_id"])["runs"]
                    if runs:
                        context.update(meeting_enabled=True, task_version=runs[0]["task_version"])
                break
        return database, context

    def meeting_events(self, **filters: Any) -> dict[str, Any]:
        from climate_monitor.meetings import query_events

        database, context = self._meeting_query_context()
        return query_events(database, **filters, **context)

    def freeze_meeting_snapshot(self, **filters: Any) -> dict[str, Any]:
        from climate_monitor.meetings import freeze_snapshot

        database, context = self._meeting_query_context()
        return freeze_snapshot(database, **filters, **context)

    def start(
        self,
        *,
        trigger: str = "manual",
        now: datetime | None = None,
        execution_mode: str = "report",
        acquisition_kind: str = "report",
        rotation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if trigger not in {"manual", "scheduled"}:
            raise ValueError("trigger must be manual or scheduled")
        if execution_mode not in {"report", "ingest_only"}:
            raise ValueError("execution mode must be report or ingest_only")
        if acquisition_kind not in {"report", "website_rotation", "weekly_search"}:
            raise ValueError("invalid acquisition kind")
        if acquisition_kind != "report" and execution_mode != "ingest_only":
            raise ValueError("independent acquisition roles require ingest_only")
        loaded = self.store.load(include_raw=True)
        stamp = now or _utc_now()
        run_id = (rotation["run_id"] if rotation else
            stamp.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4))
        definition = copy.deepcopy(loaded["_raw_definition"])
        if acquisition_kind != "report":
            definition["parameters"].update(report_date=stamp.astimezone(ZoneInfo("America/New_York")).date().isoformat(),
                timezone="America/New_York", date_policy={"mode": "unlimited"})
        if rotation:
            definition["parameters"]["source_keys"] = rotation["source_keys"]
        binding = build_task_binding(
            definition, task_version=loaded["version"], run_id=run_id,
            attempt=1, created_at=stamp,
            definition_sha256=_sha(definition),
            acquisition_kind=acquisition_kind,
        )
        binding["trigger"] = trigger
        binding["execution_mode"] = execution_mode
        if acquisition_kind != "report":
            binding.update(acquisition_kind=acquisition_kind,
                activation_policy="acquisition_review",
                rotation=rotation, task_definition_sha256=loaded["hashes"]["definition_sha256"])
        if acquisition_kind == "weekly_search":
            # Validate the bound protocol before creating any run artifacts.
            from scripts.run_agent_acquisition import _acquisition_task_instructions

            _acquisition_task_instructions(binding, require_scoped_protocol=True)
        with _exclusive_lock(self.runtime_root / ".runs.lock"):
            if trigger == "scheduled":
                existing = self._existing_scheduled_run(binding)
                if existing is not None:
                    raise RuntimeError(
                        f"scheduled run already exists for this task/date: {existing}; "
                        "use the explicit managed recovery command"
                    )
            with _exclusive_lock_nowait(self._state_lock_path(binding)):
                self._assert_no_startup_owner(binding)
                run_dir = self._run_dir(run_id)
                run_dir.mkdir(parents=False, exist_ok=False, mode=0o700)
                from climate_monitor.hermes_identity import create_snapshot
                binding["hermes_snapshot"] = create_snapshot(run_dir)
                encoded = json.dumps(binding, ensure_ascii=False, sort_keys=True, indent=2).encode() + b"\n"
                _atomic_write(run_dir / "binding.json", encoded)
                _atomic_write(self._attempt_path(run_id, 1), encoded)
                launched_at = _rfc3339(_utc_now())
                self._write_runtime(run_id, {"schema_version": "climate-acquisition-runtime.v1", "state": "launching", "attempt": 1, "pid": None, "command": None, "launched_at": launched_at, "heartbeat_at": launched_at})
                self._write_progress(run_id, binding, stage="launching")
                launched = self._launcher(copy.deepcopy(binding))
                launch_info = dict(launched) if isinstance(launched, Mapping) else {"pid": launched}
                pid = launch_info.get("pid")
                self._write_runtime(run_id, {"schema_version": "climate-acquisition-runtime.v1", "state": "running", "attempt": 1, "pid": pid, "command": launch_info.get("command"), "launched_at": launched_at, "heartbeat_at": _rfc3339(_utc_now())})
                self._write_progress(run_id, binding, stage="running")
        return {
            "accepted": True, "run_id": run_id, "attempt": 1, "pid": pid,
            "task_version": loaded["version"], "execution_mode": execution_mode,
        }

    def _write_runtime(self, run_id: str, payload: dict[str, Any]) -> None:
        _atomic_write(self._run_dir(run_id) / "runtime.json", json.dumps(payload, sort_keys=True, indent=2).encode() + b"\n")

    def _write_progress(self, run_id: str, binding: Mapping[str, Any], *, stage: str, error: str | None = None, next_step: str | None = None) -> None:
        payload = {
            "schema_version": "climate-acquisition-progress.v1",
            "run_id": run_id, "attempt": binding["attempt"], "stage": stage,
            "updated_at": _rfc3339(_utc_now()),
            "current": {"organization": None, "url": None},
            "error": error, "next_step": next_step,
        }
        _atomic_write(self._run_dir(run_id) / "progress.json", json.dumps(payload, sort_keys=True, indent=2).encode() + b"\n")

    def binding(self, run_id: str) -> dict[str, Any]:
        base_path = self._run_dir(run_id) / "binding.json"
        if not base_path.exists():
            raise KeyError(f"run {run_id} not found")
        base = json.loads(base_path.read_text(encoding="utf-8"))
        attempts: list[tuple[int, Path]] = []
        for path in self._run_dir(run_id).glob("attempt-*.json"):
            match = re.fullmatch(r"attempt-(\d+)\.json", path.name)
            if match:
                attempts.append((int(match.group(1)), path))
        return json.loads(max(attempts)[1].read_text(encoding="utf-8")) if attempts else base

    def resume(self, run_id: str) -> dict[str, Any]:
        with _exclusive_lock(self.runtime_root / ".runs.lock"):
            binding = self.binding(run_id)
            with _exclusive_lock_nowait(self._state_lock_path(binding)):
                self._assert_no_startup_owner(binding, exclude_run_id=run_id)
                return self._resume_locked(run_id)

    def attach_or_resume(self, run_id: str) -> dict[str, Any]:
        """Attach to the exact live attempt or resume one stale attempt."""
        with _exclusive_lock(self.runtime_root / ".runs.lock"):
            current = self.binding(run_id)
            run_dir = self._run_dir(run_id)

            def terminal_result(binding: Mapping[str, Any]) -> dict[str, Any] | None:
                path = run_dir / f"attempt-{binding['attempt']}-result.json"
                return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

            def reconciled(binding: Mapping[str, Any], result: Mapping[str, Any] | None):
                if result is None:
                    return None
                if result.get("exit_code") == 0 and result.get("execution_complete") is True:
                    return {
                        "accepted": True, "run_id": run_id,
                        "attempt": binding["attempt"], "reconciled": True,
                    }
                if not result.get("retryable"):
                    raise RuntimeError("acquisition attempt is terminal and non-retryable")
                return None

            result = terminal_result(current)
            completed = reconciled(current, result)
            if completed is not None:
                return completed

            runtime_path = run_dir / "runtime.json"
            try:
                with _exclusive_lock_nowait(self._state_lock_path(current)):
                    self._assert_no_startup_owner(current, exclude_run_id=run_id)
                    # Acquisition may have completed while the caller was
                    # entering the shared state transaction.
                    current = self.binding(run_id)
                    result = terminal_result(current)
                    completed = reconciled(current, result)
                    if completed is not None:
                        return completed
                    runtime = (
                        json.loads(runtime_path.read_text(encoding="utf-8"))
                        if runtime_path.is_file() else {}
                    )
                    active = (
                        result is None
                        and runtime.get("attempt") == current["attempt"]
                        and runtime.get("state") in {"launching", "running"}
                    )
                    if active:
                        try:
                            heartbeat = datetime.fromisoformat(
                                str(runtime.get("heartbeat_at")).replace("Z", "+00:00")
                            )
                            fresh = (_utc_now() - heartbeat).total_seconds() <= 300
                        except (TypeError, ValueError):
                            fresh = False
                        if fresh:
                            return {
                                "accepted": True, "run_id": run_id,
                                "attempt": current["attempt"], "attached": True,
                            }
                    return self._resume_locked(run_id)
            except RuntimeError as exc:
                if str(exc) != "managed acquisition state is already owned by another run":
                    raise
                # A finishing child can publish its terminal between the lock
                # probe and this read.  Reconcile it, or attach only when the
                # requested attempt itself still has a live process.
                current = self.binding(run_id)
                result = terminal_result(current)
                completed = reconciled(current, result)
                if completed is not None:
                    return completed
                self._assert_no_startup_owner(current, exclude_run_id=run_id)
                runtime = (
                    json.loads(runtime_path.read_text(encoding="utf-8"))
                    if runtime_path.is_file() else {}
                )
                report_active = False
                run_lock = run_dir / ".run.lock"
                if run_lock.is_file():
                    try:
                        with _exclusive_lock_nowait(run_lock):
                            pass
                    except RuntimeError:
                        report_active = True
                if (
                    result is None
                    and runtime.get("attempt") == current["attempt"]
                    and runtime.get("state") in {"launching", "running"}
                    and (
                        self._pid_is_alive(runtime.get("pid"))
                        or (
                            report_active
                            and Path(current["frozen_report_input"]).is_file()
                        )
                    )
                ):
                    return {
                        "accepted": True, "run_id": run_id,
                        "attempt": current["attempt"], "attached": True,
                    }
                raise

    def _resume_locked(self, run_id: str) -> dict[str, Any]:
        with _exclusive_lock(self._run_dir(run_id) / ".run.lock"):
            original_path = self._run_dir(run_id) / "binding.json"
            if not original_path.exists():
                raise KeyError(f"run {run_id} not found")
            original = json.loads(original_path.read_text(encoding="utf-8"))
            from climate_registry.publication import resolve_database
            resolve_database(frozen=original["registry_database"])
            from climate_registry.acquisition import _open_database
            _open_database(original["registry_database"], acquisition_writer=True).close()
            from climate_monitor.hermes_identity import load_snapshot
            load_snapshot(self._run_dir(run_id), original.get("hermes_snapshot"))
            current = self.binding(run_id)
            result_path = self._run_dir(run_id) / f"attempt-{current['attempt']}-result.json"
            result = None
            if not result_path.exists():
                runtime_path = self._run_dir(run_id) / "runtime.json"
                runtime = json.loads(runtime_path.read_text(encoding="utf-8")) if runtime_path.exists() else {}
                try:
                    heartbeat = datetime.fromisoformat(str(runtime.get("heartbeat_at")).replace("Z", "+00:00"))
                    age = (_utc_now() - heartbeat).total_seconds()
                except (TypeError, ValueError):
                    age = float("inf")
                active = (
                    runtime.get("attempt") == current["attempt"]
                    and runtime.get("state") in {"launching", "running"}
                )
                if active and (
                    age <= 300 or self._pid_is_alive(runtime.get("pid"))
                ):
                    raise RuntimeError("acquisition attempt is already running")
            else:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if result.get("exit_code") != 0 and not result.get("retryable"):
                    raise RuntimeError("acquisition attempt is terminal and non-retryable")
            if Path(original["frozen_report_input"]).exists():
                resume_phase = (
                    "post_processing"
                    if current.get("execution_mode") == "ingest_only"
                    else "report"
                )
                if result is not None:
                    if result.get("exit_code") == 0:
                        raise RuntimeError("frozen run is already complete")
                    if not result.get("retryable") or result.get("resume_phase") != resume_phase:
                        raise RuntimeError("frozen run is terminal and non-retryable")
                launched_at = _rfc3339(_utc_now())
                if result is not None:
                    archived_result = self._run_dir(run_id) / (
                        f"attempt-{current['attempt']}-{resume_phase.replace('_', '-')}-failure.json"
                    )
                    _atomic_write(
                        archived_result,
                        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n",
                    )
                    result_path.unlink()
                self._write_runtime(run_id, {
                    "schema_version": "climate-acquisition-runtime.v1", "state": "launching",
                    "attempt": current["attempt"], "pid": None, "command": None,
                    "launched_at": launched_at, "heartbeat_at": launched_at,
                    "resume_phase": resume_phase,
                })
                launched = self._launcher(copy.deepcopy(current))
                launch_info = dict(launched) if isinstance(launched, Mapping) else {"pid": launched}
                pid = launch_info.get("pid")
                self._write_runtime(run_id, {
                    "schema_version": "climate-acquisition-runtime.v1", "state": "running",
                    "attempt": current["attempt"], "pid": pid,
                    "command": launch_info.get("command"), "launched_at": launched_at,
                    "heartbeat_at": _rfc3339(_utc_now()), "resume_phase": resume_phase,
                })
                self._write_progress(
                    run_id, current,
                    stage=("post_processing_resuming" if resume_phase == "post_processing" else "report_resuming"),
                )
                return {
                    "accepted": True, "run_id": run_id, "attempt": current["attempt"],
                    "pid": pid, "task_version": current["task_version"], "phase": resume_phase,
                }
            attempt = int(current["attempt"]) + 1
            resumed = copy.deepcopy(original)
            resumed["attempt"] = attempt
            resumed["created_at"] = _rfc3339(_utc_now())
            _atomic_write(self._attempt_path(run_id, attempt), json.dumps(resumed, ensure_ascii=False, sort_keys=True, indent=2).encode() + b"\n")
            launched_at = _rfc3339(_utc_now())
            self._write_runtime(run_id, {"schema_version": "climate-acquisition-runtime.v1", "state": "launching", "attempt": attempt, "pid": None, "command": None, "launched_at": launched_at, "heartbeat_at": launched_at})
            launched = self._launcher(copy.deepcopy(resumed))
            launch_info = dict(launched) if isinstance(launched, Mapping) else {"pid": launched}
            pid = launch_info.get("pid")
            self._write_runtime(run_id, {"schema_version": "climate-acquisition-runtime.v1", "state": "running", "attempt": attempt, "pid": pid, "command": launch_info.get("command"), "launched_at": launched_at, "heartbeat_at": _rfc3339(_utc_now())})
            self._write_progress(run_id, resumed, stage="running")
            return {"accepted": True, "run_id": run_id, "attempt": attempt, "pid": pid, "task_version": resumed["task_version"]}

    def list_runs(self) -> list[dict[str, Any]]:
        if not self.runtime_root.exists():
            return []
        result = []
        for path in sorted(self.runtime_root.iterdir(), reverse=True):
            if path.is_dir() and (path / "binding.json").exists():
                result.append(self.progress(path.name))
        return result

    def progress(self, run_id: str) -> dict[str, Any]:
        from climate_registry.acquisition_review import acquisition_state
        binding = self.binding(run_id)
        ingest_only = binding.get("execution_mode") == "ingest_only"
        runtime_path = self._run_dir(run_id) / "runtime.json"
        runtime = json.loads(runtime_path.read_text(encoding="utf-8")) if runtime_path.exists() else {}
        result_path = self._run_dir(run_id) / f"attempt-{binding['attempt']}-result.json"
        result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else None
        database = Path(binding["registry_database"])
        if not database.is_absolute():
            database = Path(__file__).resolve().parents[1] / database
        batch = None
        if database.exists():
            try:
                batch = load_acquisition_batch(database, binding["acquisition_batch_id"])
            except (KeyError, ValueError):
                batch = None
        source_keys = {
            row.get("key") for row in binding.get("source_inventory", {}).get("records", [])
            if row.get("key")
        }
        completed_source_keys: set[str] = set()
        outcomes_path = Path(binding["report_inputs"]["acquisition_batch"])
        if outcomes_path.exists():
            try:
                for outcome in json.loads(outcomes_path.read_text(encoding="utf-8")):
                    if (outcome.get("authoritative_status") != "completed"
                            or outcome.get("full_success") is not True):
                        continue
                    for disposition in outcome.get("dispositions", []):
                        if (disposition.get("site_key") in source_keys
                                and disposition.get("disposition") in {"updated", "unchanged"}):
                            completed_source_keys.add(disposition["site_key"])
            except (AttributeError, KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
                pass
        else:
            context_path = self._run_dir(run_id) / f"attempt-{binding['attempt']}-trusted-context.json"
            try:
                trusted_context = json.loads(context_path.read_text(encoding="utf-8"))
                source_results = trusted_context.get("web_listening", {}).get("source_results", [])
                for source_result in source_results:
                    outcome = source_result.get("outcome", {})
                    if (
                        source_result.get("source") in source_keys
                        and source_result.get("status") == "succeeded"
                        and outcome.get("authoritative_status") == "completed"
                        and outcome.get("full_success") is True
                    ):
                        completed_source_keys.add(source_result["source"])
            except (AttributeError, KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
                pass
        source_progress = {"completed": len(completed_source_keys), "total": len(source_keys)}
        counts: dict[str, Any] = {
            "scopes": source_progress,
            "organizations": dict(source_progress),
            **{key: None for key in (
                "candidates", "body_available", "stored", "unchanged", "failed", "pending"
            )},
        }
        items: list[dict[str, Any]] = []
        progress_path = self._run_dir(run_id) / "progress.json"
        persisted = json.loads(progress_path.read_text(encoding="utf-8")) if progress_path.exists() else {}
        persisted_stage = str(persisted.get("stage") or "")
        active_report_stage = (
            persisted_stage
            if (
                persisted_stage in {"report_preparing", "report_resuming"}
                and runtime.get("state") == "running"
                and runtime.get("run_id") == run_id
                and runtime.get("attempt") == binding["attempt"]
                and persisted.get("attempt") == binding["attempt"]
            )
            else None
        )
        stage = str(persisted_stage or runtime.get("state") or "unknown")
        frozen_valid = False
        if result:
            stage = (
                "report_failed"
                if result.get("resume_phase") == "report" and result.get("exit_code") != 0
                else (
                    "terminal_partial"
                    if result.get("retryable")
                    else ("completed" if result.get("exit_code") == 0 else "terminal_failure")
                )
            )
        if batch:
            articles = batch.get("items", [])
            searches = batch.get("searches", [])
            provenance_path = self._run_dir(run_id) / f"attempt-{binding['attempt']}-tool-provenance.json"
            provenance = None
            try:
                provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            used_budget = (
                provenance.get("cumulative_actual", provenance.get("actual"))
                if isinstance(provenance, dict) else {
                "search_attempts": len(searches),
                "search_results": sum(search.get("budget", {}).get("used_results", 0) for search in searches),
                "fetch_attempts": sum(len(item.get("attempts", [])) for item in articles),
                "retries": sum(max(0, len(item.get("attempts", [])) - 1) for item in articles),
                "runtime_seconds": None,
            })
            counts.update(
                candidates=len(articles),
                body_available=sum(bool(item.get("markdown_content")) for item in articles),
                stored=sum(bool(item.get("content_version_id")) for item in articles),
                unchanged=sum(item.get("update_status") == "unchanged" for item in articles),
                failed=sum(item.get("fetch_status") == "failed" or item.get("processing_status") == "failed" for item in articles),
                pending=sum(item.get("date_status") == "unknown_pending_review" or item.get("processing_status") == "pending" for item in articles),
            )
            items = [self._item_summary(item) for item in articles]
            stage = "acquisition_stored"
            frozen = Path(binding["frozen_report_input"])
            try:
                frozen_payload = json.loads(frozen.read_text(encoding="utf-8"))
                acquisition_payload = json.loads(
                    (self._run_dir(run_id) / f"attempt-{binding['attempt']}-acquisition.json")
                    .read_text(encoding="utf-8")
                )
                verify_reportable_freeze(
                    database, binding["acquisition_batch_id"],
                    report_date=binding["report_date"], payload=frozen_payload,
                    acquisition_payload=acquisition_payload,
                )
                frozen_valid = True
                if ingest_only:
                    stage = (
                        "chat_ready"
                        if result and result.get("outcome") == "ingest_only_chat_ready"
                        else (
                            persisted_stage
                            if persisted_stage in {"acquisition_complete", "indexed", "chat_ready"}
                            else "acquisition_complete"
                        )
                    )
                elif frozen_payload["reportability"]["reportable"]:
                    stage = ("report_completed" if result and result.get("exit_code") == 0
                             else ("report_failed" if result and result.get("resume_phase") == "report"
                                   else "report_input_frozen"))
            except (AcquisitionIncompleteError, FileNotFoundError, json.JSONDecodeError, ValueError):
                pass
            if (result and not ingest_only
                    and stage not in {"report_input_frozen", "report_completed", "report_failed"}):
                stage = ("terminal_partial" if result.get("retryable")
                         else ("completed" if result.get("exit_code") == 0 else "terminal_failure"))
        else:
            used_budget = None
        no_eligible_ingest = bool(
            ingest_only
            and batch
            and result
            and result.get("exit_code") == 0
            and result.get("execution_complete") is True
            and result.get("outcome") == "no_eligible_information"
            and (result.get("reportability") or {}).get("outcome")
            == "no_eligible_information"
            and (result.get("reportability") or {}).get("reportable") is False
            and (result.get("reportability") or {}).get("selected_record_count") == 0
        )
        if active_report_stage and batch:
            # A matching running attempt is authoritative while authoring is
            # inside the existing report command; frozen is only the idle handoff.
            stage = active_report_stage
        source_rows = []
        acquisition_path = self._run_dir(run_id) / f"attempt-{binding['attempt']}-acquisition.json"
        try:
            from climate_registry.acquisition import readback_source_outcomes
            acquisition_payload = json.loads(acquisition_path.read_text())
            source_rows = readback_source_outcomes(database, acquisition_payload)
        except (OSError, KeyError, ValueError):
            pass
        coverage = {
            "execution_complete": (result or {}).get("execution_complete", False),
            "full_success": bool(source_rows) and all(row.get("status") == "succeeded" for row in source_rows)
                            and (result or {}).get("full_coverage") is not False,
            "successful_sources": sum(row.get("status") == "succeeded" for row in source_rows),
            "rejected_sources": sum(row.get("coverage_status") == "rejected" for row in source_rows),
            "incomplete_sources": sum(row.get("coverage_status") == "incomplete" for row in source_rows),
            "total_sources": len(source_keys),
            "outcome": (result or {}).get("outcome"),
            "reportable": ((result or {}).get("reportability") or {}).get("reportable", False),
            "selected_record_count": ((result or {}).get("reportability") or {}).get(
                "selected_record_count", 0
            ),
        }
        if result and result.get("execution_complete") and (
            not ingest_only or no_eligible_ingest
        ):
            if result.get("outcome") == "no_eligible_information":
                stage = "no_eligible_information"
            elif result.get("outcome") == "completed_with_gaps":
                stage = "report_completed_with_gaps"
            elif result.get("full_coverage") is False:
                stage = "completed_with_gaps"
        elif result and result.get("outcome") == "systemic_failure":
            stage = "systemic_failure"
        from climate_monitor.request_budget import RequestBudget, ledger_path
        if ledger_path(binding).is_file():
            used_budget = RequestBudget(ledger_path(binding), binding).usage()
        updated_at = persisted.get("updated_at") or runtime.get("heartbeat_at") or runtime.get("launched_at") or binding["created_at"]
        try:
            age = (_utc_now() - datetime.fromisoformat(updated_at.replace("Z", "+00:00"))).total_seconds()
            freshness = "stale" if age > 300 else "fresh"
        except (TypeError, ValueError):
            freshness = "unknown"
        budget_limits = copy.deepcopy(binding["budgets"])
        budget_view = {"limits": budget_limits, "used": used_budget}
        if provider_native_unbounded_search(binding):
            budget_limits.pop("search_attempts", None)
            budget_limits.pop("search_results", None)
            budget_view["search_policy"] = PROVIDER_NATIVE_SEARCH_POLICY
            budget_view["search_activity"] = {
                "role": "informational_actuals_only",
                "attempts": (used_budget or {}).get("search_attempts"),
                "results": (used_budget or {}).get("search_results"),
            }
        return {
            "run_id": run_id,
            "attempt": binding["attempt"],
            "stage": stage,
            "acquisition_kind": binding.get("acquisition_kind", "report"),
            "rotation": binding.get("rotation"),
            "acquisition_review": (acquisition_state(self._run_dir(run_id) / "acquisition-review")
                if (self._run_dir(run_id) / "acquisition-review" / "state.json").is_file() else None),
            "current": persisted.get("current") or {"organization": None, "url": None},
            "counts": counts,
            "coverage": coverage,
            "search_decision": {"status": batch.get("search_decision"),
                                "reason": batch.get("no_search_reason")} if batch else None,
            "source_outcomes": [{key: row.get(key) for key in (
                "source", "coverage_status", "artifact_id", "warnings")} for row in source_rows],
            "budget": budget_view,
            "freshness": freshness,
            "updated_at": updated_at,
            "items": items,
            "scheduler_snapshot": None,
            "report_phase": ("not_started" if ingest_only else
                             ("completed" if stage in {"report_completed", "report_completed_with_gaps"}
                             else ("failed" if stage == "report_failed"
                             else ("active" if stage in {"report_preparing", "report_resuming"}
                             else ("frozen" if stage == "report_input_frozen"
                                   else "not_started"))))),
            "ingest_phase": ({
                "acquisition_complete": bool(batch) and (frozen_valid or no_eligible_ingest),
                "indexed": stage in {"indexed", "chat_ready"},
                "chat_ready": stage == "chat_ready",
            } if ingest_only else None),
            "publish_phase": "not_started",
            "error": persisted.get("error") or (result or {}).get("error"),
            "next_step": persisted.get("next_step"),
        }

    @staticmethod
    def _item_summary(item: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "item_id": item.get("article_id") or item.get("canonical_url_hash") or item.get("url"),
            "organization": item.get("source_key") or item.get("source"),
            "url": item.get("url") or item.get("canonical_url"),
            "title": item.get("title"),
            "publication_date": item.get("publication_date"),
            "eligibility": item.get("date_status"),
            "error": item.get("processing_error") or item.get("failure_reason"),
            "status": item.get("processing_status") or ("stored" if item.get("content_version_id") else "pending"),
        }

    def item_detail(self, run_id: str, item_id: str) -> dict[str, Any]:
        binding = self.binding(run_id)
        database = Path(binding["registry_database"])
        if not database.is_absolute():
            database = Path(__file__).resolve().parents[1] / database
        try:
            batch = load_acquisition_batch(database, binding["acquisition_batch_id"])
        except (FileNotFoundError, KeyError, ValueError, RegistryInputError) as exc:
            raise KeyError(f"item {item_id} not found") from exc
        for item in batch.get("items", []):
            summary = self._item_summary(item)
            if item_id in {str(summary["item_id"]), str(summary["url"])}:
                search_ref = next((origin.get("search_ref") for origin in item.get("origins", []) if origin.get("search_ref")), None)
                search_attempt = next((search for search in batch.get("searches", []) if search.get("search_ref") == search_ref), None)
                body = item.get("markdown_content") or ""
                return {
                    **summary,
                    "date_evidence": item.get("publication_date_evidence"),
                    "source_evidence": item.get("origins") or [],
                    "stored_body": {"content_version_id": item.get("content_version_id"), "content_sha256": item.get("content_sha256"), "preview": body[:1000], "truncated": len(body) > 1000},
                    "tool_attempts": item.get("attempts") or [],
                    "search_reason": batch.get("no_search_reason") if batch.get("search_decision") == "no_search" else ((search_attempt or {}).get("reason")),
                    "search_attempt": search_attempt,
                    "retry_reason": item.get("processing_error"),
                    "error": item.get("error_message") or item.get("processing_error"),
                    "next_step": item.get("next_step"),
                }
        raise KeyError(f"item {item_id} not found")


def load_active_prompt(name: str, *, task_path: str | Path | None = None) -> dict[str, str]:
    if name not in PROMPT_NAMES:
        raise KeyError(name)
    store = TaskDefinitionStore(task_path or os.environ.get("CLIMATE_TASK_CONFIG", str(DEFAULT_TASK_PATH)), os.environ.get("CLIMATE_TASK_VERSION_DIR", str(DEFAULT_VERSION_ROOT)))
    loaded = store.load()
    component = loaded["definition"]["prompts"][name]
    return {
        "version": component["version"],
        "text": component["text"],
        "sha256": loaded["hashes"]["components"][name],
        "path": str(store.active_path),
    }


def load_active_meeting(*, task_path: str | Path | None = None) -> dict[str, Any]:
    """Load the optional meeting component without expanding PROMPT_NAMES."""
    store = TaskDefinitionStore(
        task_path or os.environ.get("CLIMATE_TASK_CONFIG", str(DEFAULT_TASK_PATH)),
        os.environ.get("CLIMATE_TASK_VERSION_DIR", str(DEFAULT_VERSION_ROOT)),
    )
    loaded = store.load()
    meeting = loaded["definition"]["meeting"]
    return {
        "enabled": meeting["enabled"], "version": meeting["prompt"]["version"],
        "text": meeting["prompt"]["text"], "sha256": loaded["hashes"]["meeting"],
        "path": str(store.active_path),
    }
