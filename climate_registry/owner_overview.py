"""Proof for one official report Overview bound to its publisher's directory."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .acquisition_review import digest
from .capture import EXTRACTOR_VERSION, MAX_EXTRACTED_TEXT_CHARS
from .errors import RegistryInputError

OVERVIEW = "official_report_overview"
_MAX_BYTES = 8 * 1024 * 1024
_CALLER = "climate-monitor"
_TOOL = f"climate_registry.capture.extract_pdf.v{EXTRACTOR_VERSION}"


def is_overview(entry):
    identity = entry.get("source_identity")
    return isinstance(identity, dict) and identity.get("kind") == OVERVIEW


def _handoff(value, url, types):
    if (not isinstance(value, dict) or value.get("schema_version") != "acquisition-handoff.v1"
            or value.get("handoff_id") != digest({key: part for key, part in value.items() if key != "handoff_id"})):
        raise ValueError("official Overview acquisition handoff identity differs")
    handoff = value
    source = handoff["source"]
    artifacts = handoff["artifacts"]
    fetches = [attempt for attempt in handoff["attempts"] if attempt["final_url"] is not None]
    if (handoff["status"] != "completed" or handoff["errors"] or source["redirects"]
            or any(source[key] != url for key in ("requested_url", "current_url", "final_url"))
            or [(item["role"], item["mime_type"]) for item in artifacts] != types
            or artifacts[0]["source_url"] != url or artifacts[0]["lineage"]
            or any(not 0 < item["size_bytes"] <= _MAX_BYTES for item in artifacts)
            or handoff["usage"]["bytes_received"] > _MAX_BYTES or len(fetches) != 1):
        raise ValueError("official Overview needs the exact successful bounded acquisition")
    fetch = fetches[0]
    if (fetch["outcome"] != "succeeded" or fetch["http_status"] != 200
            or fetch["requested_url"] != url or fetch["final_url"] != url
            or not any(decision["target_url"] == url and decision["decision"] == "allowed"
                       for decision in fetch["robots_decisions"])):
        raise ValueError("official Overview requires a successful HTTP capture with robots permission")
    if len(artifacts) == 2:
        lineage = artifacts[1]["lineage"]
        if (len(lineage) != 1 or lineage[0]["relation"] != "derived_from"
                or lineage[0]["source_artifact_id"] != artifacts[0]["artifact_id"]
                or lineage[0]["source_observation_id"] != artifacts[0]["observation_id"]):
            raise ValueError("official directory text must derive from its own captured HTML")
    return handoff


def _title(value):
    return re.findall(r"\w+", value.casefold())


def _origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
        raise ValueError("official Overview and directory URLs must be HTTPS publisher URLs")
    return parsed.netloc


def _directory_anchor(target):
    fields = target["fields"]
    return fields.get("title") in (None, "") and fields.get("anchor_text") == target["source_url"]


def validate_overview_pairs(entries):
    overviews = [entry for entry in entries if is_overview(entry)]
    for entry in overviews:
        target = entry["target"]
        if not _directory_anchor(target):
            continue
        binding = target["source_binding"]
        keys = ("article_id", "source_document_sha256", "page", "raw_url", "content_sha256")
        if not any(not _directory_anchor(peer["target"])
                and peer["source_identity"] == entry["source_identity"]
                and peer["capture"]["sha256"] == entry["capture"]["sha256"]
                and all(peer["target"]["source_binding"].get(key) == binding[key] for key in keys)
                for peer in overviews):
            raise ValueError("Overview directory anchor needs the same report's title anchor in the same original PDF passage")


def validate_overview(target, entry):
    identity = entry["source_identity"]
    fields, capture = entry["public_fields"], entry["capture"]
    if (target["entity_kind"] != "pdf_article" or target["check_kind"] != "articles"
            or set(identity) != {"kind", "directory_handoff", "directory_text", "attachment_handoff",
                                 "report_number", "extraction_tool", "pypdf_version"}
            or set(capture) != {"requested_url", "final_url", "title", "captured_at", "tool",
                                "text", "bytes_base64", "sha256"}
            or not isinstance(fields, dict) or set(fields) != {"title", "summary"}
            or not isinstance(entry.get("editorial_metadata"), dict)
            or not all(isinstance(fields[key], str) and fields[key].strip() for key in fields)):
        raise ValueError("official Overview requires an exact PDF Article v2 title, summary and editorial scope")

    url = capture["requested_url"]
    number = identity["report_number"]
    if (capture["final_url"] != url or url == target["source_url"]
            or _origin(url) != _origin(target["source_url"])
            or not isinstance(number, str) or not re.fullmatch(r"[\w./-]{3,100}", number)
            or not isinstance(identity["extraction_tool"], str)
            or not re.fullmatch(r"climate_registry\.capture\.extract_pdf\.v\d+", identity["extraction_tool"])
            or not isinstance(identity["pypdf_version"], str)
            or not re.fullmatch(r"\d+\.\d+\.\d+(?:[a-zA-Z0-9.+-]+)?", identity["pypdf_version"])
            or len(capture["text"]) > MAX_EXTRACTED_TEXT_CHARS
            or capture["tool"] != identity["extraction_tool"]):
        raise ValueError("official Overview must be a distinct PDF at the original publisher")

    directory = _handoff(identity["directory_handoff"], target["source_url"],
                         [("source", "text/html"), ("derived", "text/markdown")])
    attachment = _handoff(identity["attachment_handoff"], url, [("source", "application/pdf")])
    directory_text = identity["directory_text"]
    if (directory["job_id"] == attachment["job_id"] or capture["captured_at"] != attachment["artifacts"][0]["observed_at"]
            or not isinstance(directory_text, str)
            or len(directory_text.encode()) != directory["artifacts"][1]["size_bytes"]
            or hashlib.sha256(directory_text.encode()).hexdigest() != directory["artifacts"][1]["sha256"]):
        raise ValueError("official Overview PDF or directory identity differs from the captured source")

    # shortcut: explicit Markdown download entries, until another publisher layout needs support.
    def links(suffix):
        return re.findall(rf"(?im)^\[([^\]\n]+)\]\((https://[^)\n]+)\)\n(?:[ \t]*\n)*"
                          rf"\({re.escape(number + suffix)}\)[ \t]*(?:-|$)", directory_text)

    overview, full = links(" (Overview)"), links("")
    if len(overview) != 1 or len(full) != 1:
        raise ValueError("official directory must list distinct full report and Overview entries by document number")
    overview_title, overview_url = overview[0]
    full_title, full_url = full[0]
    work_title = _title(fields["title"])
    original = target["fields"]
    original_title = original.get("title") or original.get("anchor_text") or ""
    if _directory_anchor(target):
        binding = target["source_binding"]
        if (binding.get("occurrence_id") != target["occurrence_id"]
                or binding.get("article_id") != target["entity_id"]
                or binding.get("raw_url") != target["source_url"]
                or not re.fullmatch(r"[a-f0-9]{64}", binding.get("source_document_sha256") or "")
                or binding["source_document_sha256"] != original.get("source_document_sha256")
                or not re.fullmatch(r"[a-f0-9]{64}", binding.get("content_sha256") or "")
                or type(binding.get("page")) is not int or binding["page"] < 1):
            raise ValueError("Overview directory anchor differs from its exact original PDF source binding")
    elif _title(full_title) != _title(original_title):
        raise ValueError("official directory full report title must match the original PDF title or title anchor")
    if (overview_url != url or full_url in {url, target["source_url"]} or _origin(full_url) != _origin(url)
            or _title(overview_title) != [*work_title, "overview"]
            or _title(full_title.split(":", 1)[0]) != work_title
            or capture["title"] != fields["title"]
            or not re.search(r"\bofficial Overview\b", fields["summary"], re.I)):
        raise ValueError("official directory must link this exact report and named Overview; summary must identify its scope")

    text = capture["text"]
    starts = list(re.finditer(r"(?m)^## Page ([1-9]\d*)\n\n", text))
    pages = {int(match[1]): text[match.end():starts[i + 1].start() if i + 1 < len(starts) else len(text)]
             for i, match in enumerate(starts)}
    front = [page for index, page in pages.items() if index <= 4]
    if (not starts or starts[0].start() != 0 or len(pages) != len(starts)
            or not any(re.search(rf"(?m)^{re.escape(number)} \(Overview\)$", page) for page in front)
            or not any(re.search(r"(?m)^OVERVIEW$", page) and
                       " " + " ".join(work_title) + " " in " " + " ".join(_title(page)) + " " for page in front)):
        raise ValueError("official Overview PDF front matter must identify the report and Overview document number")
    passages = entry["field_evidence"].get("summary", {}).get("supporting_passages")
    if (not isinstance(passages, list) or not passages
            or any(not isinstance(proof, dict) or set(proof) != {"page", "excerpt"}
                   or type(proof["page"]) is not int or not isinstance(proof["excerpt"], str)
                   or not proof["excerpt"].strip() or proof["excerpt"] not in pages.get(proof["page"], "")
                   for proof in passages)):
        raise ValueError("official Overview summary needs literal supporting passages on their PDF pages")


def verify_archives(manifest, runtime_root):
    entries = [entry for entry in manifest["observations"] if is_overview(entry)]
    if not entries:
        return
    if runtime_root is None or not (Path(runtime_root) / "jobs.sqlite3").is_file():
        raise ValueError("official Overview ingest requires the original local acquisition runtime")
    from pypdf import __version__ as pypdf_version
    from web_listening.artifact.model import ArtifactStoreError
    from web_listening.runtime.handoff import HandoffError
    from web_listening.runtime.jobs import JobStateError
    from web_listening.runtime.service import RuntimeService

    def read(runtime, artifact):
        data = runtime.read_owned_artifact(artifact["artifact_id"], _CALLER).content
        if len(data) != artifact["size_bytes"] or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValueError("official Overview acquisition artifact bytes differ")
        return data

    extracted = {}
    runtime = None
    try:
        runtime = RuntimeService.open(Path(runtime_root).resolve())
        for entry in entries:
            identity, capture = entry["source_identity"], entry["capture"]
            directory, attachment = identity["directory_handoff"], identity["attachment_handoff"]
            if identity["extraction_tool"] != _TOOL or identity["pypdf_version"] != pypdf_version:
                raise ValueError("official Overview ingest requires the current PDF extraction version")
            for archived in (directory, attachment):
                job_id = archived["job_id"]
                if runtime.get_owned_handoff(job_id, _CALLER).to_dict() != archived:
                    raise ValueError("official Overview acquisition handoff differs from the caller-owned runtime")
                job = runtime.get_owned_job(job_id, _CALLER)
                request = json.loads(job.execution_request_json)
                if (request["scope"]["seeds"] != [archived["source"]["requested_url"]]
                        or not 0 < request["budgets"]["max_bytes"] <= _MAX_BYTES):
                    raise ValueError("official Overview acquisition must use an exact URL and at most 8 MiB")
            raw, derived = directory["artifacts"]
            read(runtime, raw)
            if read(runtime, derived).decode("utf-8") != identity["directory_text"]:
                raise ValueError("official Overview directory derivation differs from the runtime")
            source = attachment["artifacts"][0]
            if source["sha256"] not in extracted:
                result = subprocess.run(
                    [sys.executable, "-c", "import sys; from climate_registry.capture import extract_pdf; "
                     "sys.stdout.buffer.write(extract_pdf(sys.stdin.buffer.read()).encode('utf-8'))"],
                    input=read(runtime, source), cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, timeout=60, check=True,
                )
                extracted[source["sha256"]] = result.stdout.decode("utf-8")
            if capture["text"] != extracted[source["sha256"]]:
                raise ValueError("official Overview capture differs from the actual PDF extraction")
    except (ArtifactStoreError, HandoffError, JobStateError, OSError, subprocess.SubprocessError) as exc:
        raise RegistryInputError("official Overview local acquisition cannot be verified") from exc
    finally:
        if runtime is not None:
            runtime.close()
