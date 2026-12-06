"""Render the Registry's article-first Wiki projection."""

from __future__ import annotations

import os
import re
import json
import sqlite3
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from climate_monitor.meeting_fields import key_date_label
from .persistent import _file_sha256, _read_only_connection, _validate_database
from .capture import article_body_markdown, article_preview
from .read_api import RegistryNotFoundError, RegistryReader
from .meeting_sections import approved_meeting_answer_fields, approved_meeting_schedule_fields, meeting_wiki_section
from .information_checks import deduplicate_pdf_occurrences, pdf_occurrence_passage_key


OccurrenceFilter = Callable[[dict], bool]


def _reviewed_checked_source_url(item: dict) -> str | None:
    occurrences = [item.get("latest_occurrence") or {}, *(item.get("occurrences") or []), *(item.get("pdf_occurrences") or [])]
    for value in (item, *occurrences):
        url = value.get("checked_source_url")
        owner = value.get("owner_agent_verification") or {}
        if (url and owner.get("verification_status") == "verified" and owner.get("review_id")
                and owner.get("reviewer") and owner.get("final_url") == url):
            return url
    return None


def _source_provenance_value(original_url: str, checked_url: str) -> str:
    return f"`{original_url}`" if original_url == checked_url else f"[{original_url}]({original_url})"


def _article_citation(article: dict, label: str) -> str:
    original_url = article["canonical_url"]
    checked_url = _reviewed_checked_source_url(article)
    if not checked_url:
        return f"{label}: [{original_url}]({original_url})"
    return (f"{label}: [checked source]({checked_url}); original canonical/source link "
            f"(provenance): {_source_provenance_value(original_url, checked_url)}")


def _write_if_changed(path: Path, content: str) -> str:
    if path.exists():
        if path.read_text(encoding="utf-8") == content:
            return "unchanged"
        path.write_text(content, encoding="utf-8")
        return "updated"
    path.write_text(content, encoding="utf-8")
    return "created"


def _citation(occurrence: dict) -> str:
    files = sorted(
        {
            item.get("filename", "")
            for item in occurrence.get("source_observations", [])
            if item.get("filename")
        }
    )
    filename = ", ".join(files) or occurrence.get("source_filename") or occurrence.get("source_document") or "unknown PDF"
    sha256 = occurrence.get("source_document_sha256", "unknown")
    page = occurrence.get("page", "unknown")
    url = occurrence.get("raw_url") or occurrence.get("original_source_url", "")
    checked_url = _reviewed_checked_source_url(occurrence)
    if checked_url:
        link = (f"; [checked source]({checked_url})" + (f"; original PDF/source link (provenance): "
            f"{_source_provenance_value(url, checked_url)}" if url else "") if checked_url != url else "")
    else:
        link = f"; [original link]({url})" if url else ""
    return f"PDF: {filename}; SHA-256: {sha256}; page {page}{link}"


def _pdf_heading(occurrence: dict) -> str:
    return f"PDF report observation: {occurrence.get('occurrence_id') or 'unknown'}"


def _verified_information_blocks(occurrence: dict) -> list[str]:
    information = occurrence.get("verified_information")
    if not information:
        return []
    checked_url = _reviewed_checked_source_url(occurrence) or information["source_url"]
    return ["", "### Verified information", "", "" if occurrence.get("display_summary") else information["summary"],
        *( ["", "Categories: " + ", ".join(information["categories"])] if information["categories"] else []),
        *( ["Keywords: " + ", ".join(information["keywords"])] if information["keywords"] else []),
        f"Website evidence: {checked_url}; checked {information['generated_at']}"]


def _registry_article_has_renderable_content(article: dict) -> bool:
    content = article.get("available_content") or article.get("content", {})
    return bool(
        content.get("markdown")
        or content.get("supporting_excerpt")
        or article.get("summary")
        or article.get("report_summary")
        or article.get("acquisition_observations")
        or article.get("date_observations")
        or any(item.get("summary") for item in article.get("pdf_occurrences", []))
        or any(item.get("summary") for item in article.get("appearances", []))
    )


def public_date(value, precision):
    if precision == "month" and isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-15", value):
        return value[:7]
    return value


def public_date_evidence(evidence):
    if not isinstance(evidence, dict):
        return evidence
    precision = evidence.get("source_date_precision", evidence.get("date_precision"))
    return {key: public_date(value, precision) if key in {"value", "new_value"} else value
        for key, value in evidence.items()}


def public_article_dates(record: dict) -> dict:
    """Return public date fields without exposing month-midpoint sort keys."""
    result = dict(record)
    for field in ("publication_date", "updated_date", "revision_date", "content_date"):
        evidence = result.get(field + "_evidence")
        if field + "_evidence" in result:
            result[field + "_evidence"] = public_date_evidence(result[field + "_evidence"])
        precision = result.get("content_date_precision") if field == "content_date" else (
            evidence.get("source_date_precision", evidence.get("date_precision")) if isinstance(evidence, dict) else None)
        value = result.get(field)
        display = public_date(value, precision)
        if display != value:
            result[field] = display
            if field == "publication_date" and result.get("date") == value and not result.get("content_date"):
                result["date"] = display
            if field == "content_date":
                for label in ("date", "display_date"):
                    if result.get(label) == value:
                        result[label] = display
    overrides = result.get("manual_date_overrides")
    if isinstance(overrides, dict):
        projected = {}
        for field, decision in overrides.items():
            if not isinstance(decision, dict):
                projected[field] = decision
                continue
            proof = decision.get("evidence")
            precision = proof.get("source_date_precision", proof.get("date_precision")) if isinstance(proof, dict) else None
            updated = dict(decision)
            # Older decisions do not bind old_value to its own date precision.
            old = updated.get("old_value")
            if (field in {"publication_date", "updated_date", "revision_date"}
                    and isinstance(old, str) and re.fullmatch(r"\d{4}-\d{2}-15", old)):
                updated.pop("old_value")
            if "new_value" in updated:
                updated["new_value"] = public_date(updated["new_value"], precision)
            if "evidence" in updated:
                updated["evidence"] = public_date_evidence(proof)
            if isinstance(updated.get("source_effective"), dict):
                updated["source_effective"] = public_article_dates(updated["source_effective"])
            projected[field] = updated
        result["manual_date_overrides"] = projected
    bundle = result.get("content_update")
    if isinstance(bundle, dict) and isinstance(bundle.get("date_evidence"), dict):
        result["content_update"] = {**bundle, "date_evidence": {
            field: public_date_evidence(proof) for field, proof in bundle["date_evidence"].items()}}
    return result


def public_http_article_dates(item: dict) -> dict:
    """Project the supported article and PDF-observation containers only."""
    result = public_article_dates(item)
    for key in ("occurrences", "pdf_occurrences", "appearances"):
        if isinstance(result.get(key), list):
            result[key] = [public_http_article_dates(row) if isinstance(row, dict) else row for row in result[key]]
    if isinstance(result.get("latest_occurrence"), dict):
        result["latest_occurrence"] = public_http_article_dates(result["latest_occurrence"])
    reviewed = result.get("reviewed_pdf_source_dates")
    if isinstance(reviewed, dict) and isinstance(reviewed.get("occurrences"), dict):
        result["reviewed_pdf_source_dates"] = {**reviewed, "occurrences": {
            key: public_http_article_dates(row) if isinstance(row, dict) else row
            for key, row in reviewed["occurrences"].items()}}
    return result


def public_article_markdown(markdown: str, *, strip_metadata: bool = False) -> str:
    """Remove generated month sort metadata without changing other date facts."""
    sections = markdown.split("\n\n---\n\n## Activated intake projection\n\n")
    output = []
    for section in sections:
        metadata = re.search(r"(?m)^Content date metadata: (\{[^\n]+\})$", section)
        try:
            data = json.loads(metadata.group(1)) if metadata else {}
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        month_value = data.get("content_date") if data.get("content_date_precision") == "month" else None
        lines = []
        for line in section.split("\n"):
            if line.startswith("Content date metadata: ") and (strip_metadata or data.get("content_date_precision") == "month"):
                continue
            if month_value and line == "Content sort date: " + str(month_value):
                continue
            line = re.sub(r" \(normalized to \d{4}-\d{2}-15 for sorting\)", "", line)
            if month_value and line.startswith("Current content date:"):
                line = line.replace(str(month_value), str(month_value)[:7])
            evidence = data.get("content_date_evidence") or {}
            if (month_value and data.get("content_date_basis") == "publication_date"
                    and isinstance(evidence, dict) and evidence.get("source_date_precision") == "month"
                    and line == "Publication date: " + str(month_value)):
                line = "Publication date: " + (evidence.get("text") or str(month_value)[:7])
            lines.append(line)
        output.append("\n".join(lines))
    return "\n\n---\n\n## Activated intake projection\n\n".join(output)


def _article_date_text(value, evidence: dict | None = None) -> str:
    evidence = evidence or {}
    if (evidence.get("date_normalization") == "month_midpoint"
            and evidence.get("source_date_precision") == "month"):
        source_text = evidence.get("text") or evidence.get("date_text")
        if source_text or value:
            return str(source_text or value[:7]) + (" (human override)" if evidence.get("authority") == "human_override" else "")
    return str(value) + (" (human override)" if evidence.get("authority") == "human_override" else "")


def _reviewed_date_text(record: dict, field: str) -> str | None:
    value = record.get(field)
    verification = record.get(field + "_verification") or {}
    if (not value or verification.get("review_scope") not in
            {"article_publication_date_only", "article_date_fields_only"}):
        return None
    return _article_date_text(value, record.get(field + "_evidence"))


def wiki_content_date_metadata(article: dict) -> dict:
    metadata = {key: article.get(key) for key in (
        "content_date", "content_date_basis", "content_date_label", "content_date_authority",
        "content_date_precision", "content_date_normalization", "content_date_evidence",
        "published_candidate_sha256", "content_version_id")}
    source_dates = {}
    for field in ("updated_date", "revision_date"):
        if _reviewed_date_text(article, field):
            value = article[field]
            evidence = article.get(field + "_evidence") or {}
            precision = evidence.get("source_date_precision") or evidence.get("date_precision")
            precision = precision or ("month" if len(value) == 7 else "day")
            source_dates[field] = {"value": value[:7] if precision == "month" else value, "precision": precision}
    if source_dates:
        metadata["source_dates"] = source_dates
    if change_note := (article.get("content_update") or {}).get("change_note"):
        metadata["change_note"] = change_note
    return metadata


def _content_date_blocks(article: dict) -> list[str]:
    blocks = []
    if article.get("content_date"):
        if article.get("content_date_precision") != "month":
            blocks.append(f"Content sort date: {article['content_date']}")
        evidence = article.get("content_date_evidence") or {}
        if article.get("content_date_precision") == "month" and not evidence:
            evidence = {"source_date_precision": "month", "date_normalization": "month_midpoint"}
        blocks.append(f"Current content date: {article['content_date_label']}: " + _article_date_text(
            article["content_date"], evidence))
        blocks.append(f"Content date basis: {article['content_date_basis']}; authority: {article['content_date_authority']}")
    if "content_date_basis" in article:
        blocks.append("Content date metadata: " + json.dumps(wiki_content_date_metadata(article), ensure_ascii=False))
    return blocks


def registry_article_version_summary(article: dict) -> str | None:
    """Return the standalone version summary when it is outside the report history."""
    report_summary = article.get("report_summary")
    if report_summary and not any(appearance.get("version_id") == article.get("current_version_id")
            and appearance.get("summary") == report_summary for appearance in article.get("appearances", ())):
        return report_summary
    return None


def _render_registry_article(article: dict) -> str | None:
    content = article.get("available_content") or article.get("content", {})
    report_summary = registry_article_version_summary(article)
    appearances = article.get("appearances", [])
    pdf_occurrences = deduplicate_pdf_occurrences(article.get("pdf_occurrences", []))
    acquisition_observations = article.get("acquisition_observations", [])
    date_observations = article.get("date_observations", [])
    if not _registry_article_has_renderable_content({**article, "pdf_occurrences": pdf_occurrences}):
        return None

    title = article.get("title") or next(
        (item.get("title") for item in acquisition_observations if item.get("title")),
        article["article_id"],
    )
    checked_source_url = _reviewed_checked_source_url({**article, "pdf_occurrences": pdf_occurrences})
    original_url = article["canonical_url"]
    canonical_label = "checked source" if checked_source_url else original_url
    blocks = [
        f"# {title}",
        "",
        f"Canonical article: [{canonical_label}]({checked_source_url or original_url})",
    ]
    if checked_source_url:
        blocks.append(f"Original canonical/PDF source link (provenance): "
            f"{_source_provenance_value(original_url, checked_source_url)}")
        blocks.append("Source verification: owner_agent_verified_source; independently reviewed.")
    publication_date = article.get("publication_date")
    if publication_date:
        blocks.append("Publication date: " + _article_date_text(
            publication_date, article.get("publication_date_evidence")))
    elif article.get("first_collected_at"):
        blocks.append(f"Publication date fallback (first collection date): {article['first_collected_at'][:10]}")
    elif article.get("collected_at"):
        blocks.append(f"Publication date fallback (collection date): {article['collected_at'][:10]}")
    elif article.get("information_date"):
        blocks.append(f"Information date: {article['information_date']}")
    elif article.get("report_date"):
        blocks.append(f"Report date: {article['report_date']} (article publication date unconfirmed)")
    if article.get("collected_at"):
        blocks.append(f"Collected at: {article['collected_at']}")
    blocks.extend(_content_date_blocks(article))
    if article.get("content_update"):
        blocks.append(f"Content version: {article['content_update']['content_version_id']}")
        blocks.append("Change note: " + article["content_update"]["change_note"])
    for field, label in (("updated_date", "Updated"), ("revision_date", "Version revised")):
        value = _reviewed_date_text(article, field)
        if value:
            blocks.append(f"{label}: {value}")
    if (article.get("updated_date") or article.get("revision_date")) and not article.get("content_update"):
        blocks.append("These source date facts do not establish a complete content update; the current content sorting basis is retained.")
    if date_observations:
        blocks.extend(["", "## Date observations", ""])
        for observation in date_observations:
            evidence = observation["evidence"]
            label = ("Human activity date override" if evidence.get("authority") == "human_override" else
                     "Report observation date" if evidence.get("date_basis")=="daily_or_weekly_report_date" else
                     "Collection time" if observation["kind"] == "collection" else "Page information date")
            detail = f"{label}: {observation['observed_at']}"
            if all(evidence.get(key) for key in ("source_system","table","record_id")):
                detail += f"; source record: {evidence['source_system']}.{evidence['table']} {evidence['record_id']}"
            elif evidence.get("report_filename") or evidence.get("report_date"):
                detail += "; source report: " + str(evidence.get("report_filename") or evidence["report_date"])
            elif evidence.get("acquisition_item_id"):
                detail += "; acquisition record: " + str(evidence["acquisition_item_id"])
            else:
                detail += "; source observation: " + str(observation.get("observation_id") or "not supplied")
            if evidence.get("date_basis"):
                detail += "; date basis: " + str(evidence["date_basis"])
            if evidence.get("note"):
                detail += "; " + str(evidence["note"])
            if evidence.get("match_basis"):
                detail += f"; match: {evidence['match_basis']}"
            if evidence.get("date_kind"):
                detail += f"; page date kind: {evidence['date_kind']}"
            if evidence.get("source_url"):
                detail += f"; source URL: {evidence['source_url']}"
            detail += f"; evidence imported at: {observation['recorded_at']}"
            blocks.append(f"- {detail}")
    if article.get("categories"):
        blocks.extend(["", f"Categories: {', '.join(article['categories'])}"])
    if article.get("keywords"):
        blocks.extend(["", f"Keywords: {', '.join(article['keywords'])}"])
    if content.get("markdown") or content.get("supporting_excerpt"):
        blocks.extend(
            [
                "",
                "## Verified article content",
                "",
                content.get("markdown") or content["supporting_excerpt"],
                "",
                _article_citation(article, "Article citation"),
            ]
        )
        if content.get("content_version_id"):
            blocks.append(f"Registry content version: {content['content_version_id']}")
        if content.get("content_sha256"):
            blocks.append(f"Content SHA-256: {content['content_sha256']}")
        if content.get("acquisition_item_id"):
            blocks.append(
                f"Acquisition observation: {content['acquisition_item_id']}; "
                f"fetch: {content.get('fetch_id') or 'unknown'}"
            )
    if article.get("summary"):
        semantic_content_version = article.get("enrichment", {}).get("content_version_id")
        blocks.extend(
            [
                "",
                "## Article semantic summary",
                "",
                article["summary"],
                "",
                f"Provenance: {article.get('summary_provenance') or 'unknown'}; "
                f"content version: {semantic_content_version or 'unknown'}; "
                + _article_citation(article, "article citation"),
            ]
        )
    if report_summary:
        blocks.extend(
            [
                "",
                "## Registry article-version summary",
                "",
                report_summary,
                "",
                "Provenance: Registry article version; Registry article version: "
                f"{article.get('current_version_id') or 'unknown'}; "
                + _article_citation(article, "Article citation"),
            ]
        )
    for appearance in appearances:
        if appearance.get("summary"):
            blocks.extend(
                [
                    "",
                    f"## Report observation: {appearance['source_filename']}",
                    "",
                    appearance["summary"],
                    "",
                    f"Report citation: {appearance['source_filename']}; SHA-256: "
                    f"{appearance['source_sha256']}; [original link]({appearance['original_url']})",
                ]
            )
    for occurrence in pdf_occurrences:
        if occurrence.get("summary"):
            blocks.extend(
                [
                    "",
                    f"## {_pdf_heading(occurrence)}",
                    "",
                    occurrence.get("display_summary") or occurrence["summary"],
                    "",
                    "Approved reviewed summary." if occurrence.get("display_summary") else "",
                    _citation(occurrence),
                ]
            )
            blocks.extend(_verified_information_blocks(occurrence))
    for observation in acquisition_observations:
        observation_blocks = [
            "",
            f"## Acquisition observation: {observation['acquisition_item_id']}",
            "",
            observation.get("summary") or "No summary was stored for this observation.",
            "",
            f"Provenance: {observation['discovery_kind']} observation; source: "
            f"{observation['source_name']}; discovered: {observation['discovered_at']}; "
            f"reference: {observation['discovery_ref']}; [original link]({observation['raw_url']})",
            f"Batch: {observation['batch_id']}; fetch: {observation['fetch_id']}; content version: "
            f"{observation.get('content_version_id') or observation.get('resolved_fetch', {}).get('content_version_id') or 'none'}; "
            f"status: {observation['processing_status']}/{observation['material_status']}",
        ]
        if observation.get("collected_at"):
            observation_blocks.append(f"Collected at: {observation['collected_at']}")
        if observation.get("publication_date"):
            observation_blocks.append(
                f"Publication date: {observation['publication_date']}"
            )
        if observation.get("publication_date_evidence"):
            observation_blocks.append(
                "Publication-date evidence: "
                + json.dumps(
                    observation["publication_date_evidence"],
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        blocks.extend(observation_blocks)
        for origin in observation.get("origins", []):
            search = origin.get("search") or {}
            search_detail = (
                f"; search: {search['search_id']} ({search['engine']}, {search['status']}, "
                f"{search['attempted_at']})"
                if search
                else ""
            )
            blocks.append(
                f"- Origin ({origin.get('discovery_kind', 'unknown')}): "
                f"{origin.get('source', 'unknown')}; {origin.get('discovered_at', 'unknown')}; "
                f"{origin.get('discovery_ref', 'unknown')}; "
                f"[link]({origin.get('url', observation['raw_url'])}){search_detail}"
            )
    blocks.append("")
    return "\n".join(blocks)


def _registry_source_observation_occurrences(items: list[dict]) -> list[dict]:
    # Keep the first imported identity when later imports repeat the same passage.
    occurrences = sorted(
        [occurrence for item in items for occurrence in item.get("occurrences", [])
         if occurrence.get("summary")],
        key=lambda occurrence: (occurrence.get("imported_at") or "", occurrence["occurrence_id"]),
    )
    return deduplicate_pdf_occurrences(occurrences, preserve_page_identity=True)


def _registry_source_observation_page_name(occurrence: dict) -> str:
    identity = occurrence.get("display_occurrence_id") or occurrence["occurrence_id"]
    name = f"registry-source-observation-{identity}.md"
    if not re.fullmatch(r"registry-source-observation-[A-Za-z0-9_-]+\.md", name):
        raise ValueError("invalid PDF observation page identity")
    return name


def _registry_source_observation_page_names(items: list[dict]) -> set[str]:
    return {_registry_source_observation_page_name(occurrence)
        for occurrence in _registry_source_observation_occurrences(items)}


def _registry_source_observation_pages(items: list[dict], *, reader: RegistryReader | None = None) -> dict[str, str]:
    pages = {}
    from .article_dates import pdf_occurrence_content_date
    if reader is not None:
        items = [reader.pdf_article_source_dates(article) for article in items]
    reviewed_dates = {}
    for article in items:
        for occurrence in article.get("occurrences", []):
            if scoped := pdf_occurrence_content_date(article, occurrence):
                reviewed_dates[occurrence["occurrence_id"]] = scoped
    for occurrence in _registry_source_observation_occurrences(items):
        name = _registry_source_observation_page_name(occurrence)
        title = (occurrence.get("report_fields") or {}).get("title") or _pinned_pdf_title(
            [occurrence], "PDF source observation"
        )
        if title == occurrence.get("raw_url"):
            filename = _citation(occurrence).split("; SHA-256:", 1)[0].removeprefix("PDF: ")
            title = f"PDF source observation: {filename} (page {occurrence.get('page', 'unknown')})"
        blocks = [f"# {title}", "",
            f"## {_pdf_heading(occurrence)}", "", occurrence.get("display_summary") or occurrence["summary"], ""]
        owner = occurrence.get("owner_agent_verification") or {}
        date_labels = (
            ("publication_date", "Source publication date"),
            ("updated_date", "Source updated date"),
            ("revision_date", "Source version revised date"),
        )
        reviewed = reviewed_dates.get(occurrence["occurrence_id"])
        rendered_dates = []
        for field, label in date_labels:
            value = _reviewed_date_text(reviewed[0] if reviewed else occurrence, field)
            if value:
                rendered_dates.append(f"{label}: {value}")
        if not any(line.startswith("Source publication date:") for line in rendered_dates):
            legacy_publication_date = owner.get("public_fields", {}).get("publication_date")
            if legacy_publication_date:
                rendered_dates.insert(0, "Source publication date: " + legacy_publication_date)
        if rendered_dates:
            blocks.extend([*rendered_dates, ""])
        if reviewed and reviewed[1]["content_date"]:
            blocks.extend([*_content_date_blocks({**reviewed[0], **reviewed[1]}), ""])
        blocks += [
            "Approved reviewed summary." if occurrence.get("display_summary") else
            "Owner-agent source-supported public summary; independently reviewed. Original PDF claims retain their separate disposition." if occurrence.get("owner_agent_verification") else
            "Report-provided summary; article details are unconfirmed.", _citation(occurrence)]
        checked_url = _reviewed_checked_source_url(occurrence)
        original_url = occurrence.get("raw_url") or occurrence.get("original_source_url")
        if checked_url and original_url:
            blocks += [f"Checked source: [checked source]({checked_url})",
                f"Original PDF/source link (provenance): "
                f"{_source_provenance_value(original_url, checked_url)}",
                "Source verification: owner_agent_verified_source; independently reviewed."]
        blocks.extend(_verified_information_blocks(occurrence))
        pages[name] = "\n".join([*blocks, ""])
    return dict(sorted(pages.items()))


def _render_registry_source_observations(items: list[dict], *, reader: RegistryReader | None = None) -> str | None:
    pages = _registry_source_observation_pages(items, reader=reader)
    if not pages:
        return None
    blocks = ["# Registry report source observations", "",
        "These are report-provided summaries; article details are unconfirmed.", ""]
    for name, markdown in pages.items():
        title = markdown.splitlines()[0].removeprefix("# ")
        blocks.append(f"- [[{name.removesuffix('.md')}|{title}]]")
    return "\n".join([*blocks, ""])


def _meeting_date_text(item, missing):
    if session := (item.get("owner_agent_verification") or {}).get("actual_session"):
        return "\n".join((
            f"Actual dates (Beijing time, day precision): {item['start_date']} to {item['end_date']}",
            f"Source wording: {item['raw_date']}",
            f"Original planned dates: {session['planned_start_date']} to {session['planned_end_date']}"
            f" ([official schedule]({session['planned_source_url']}))",
        ))
    if label := key_date_label(item):
        from climate_monitor.meeting_fields import deadline_derivation_text
        date = item.get("start_date") or item.get("deadline_date")
        source = item.get("raw_date")
        derivation = deadline_derivation_text(item)
        return "\n".join(filter(None, (f"{label}: {date}", "Date precision: day",
            f"Source wording: {source}" if source else None,
            f"Derivation: {derivation}. [Official session schedule]({item['deadline_derivation']['anchor_url']})"
                if derivation else None)))
    if item.get("raw_date"):
        if ("\n" in str(item["raw_date"]) and item.get("verification_status") == "verified"
                and item.get("date_precision") == "day" and item.get("start_date")):
            interval = str(item["start_date"])
            if item.get("end_date"):
                interval += " to " + str(item["end_date"])
            return "Date(s): " + interval + "\n" + str(item["raw_date"])
        return str(item["raw_date"])
    dates = []
    if item.get("start_date"):
        interval = str(item["start_date"])
        if item.get("end_date"):
            interval += " to " + str(item["end_date"])
        if item.get("date_precision"):
            interval += " (precision: " + str(item["date_precision"]) + ")"
        dates.append(interval)
    if item.get("deadline_date"):
        dates.append("Deadline: " + str(item["deadline_date"]))
    return "; ".join(dates) or missing


def _render_registry_meetings(meetings: list[dict]) -> str | None:
    if not meetings:
        return None
    def observation_blocks(observation):
        if observation.get("metadata_only"):
            name = (observation.get("verified_primary_display") or {}).get("name") or "Meeting"
            return ["Report reference to verified meeting: " + name + "; this report observation is unverified.", _citation(observation)]
        summary = observation.get("summary")
        return (["PDF observation: " + str(summary)] if summary else []) + [_citation(observation)]
    blocks = ["# Meetings and key dates", ""]
    for item in meetings:
        start = len(blocks)
        verified = item.get("verification_status") == "verified"
        blocks.append("## " + " ".join(str(item.get("name") or "Key date").split()))
        fields = approved_meeting_answer_fields(item) if verified else ()
        if item.get("origin") == "pdf_import":
            if verified:
                blocks.extend(fields or ("Date not provided",))
            else:
                blocks.append(_meeting_date_text(item, "Date not provided"))
            blocks.append("Provenance: PDF observed record; " + item.get("verification_status", "unchecked"))
            if owner := item.get("owner_agent_verification"):
                blocks.append("Public facts: owner-agent source verification; independently reviewed. Original PDF claims retain their separate disposition.")
                url = owner.get("final_url") or owner.get("source_url")
                if url:
                    blocks.append("Source: [" + url + "](" + url + ")")
                if owner.get("source_url") and owner["source_url"] != url:
                    blocks.append("Original PDF/source link: " + owner["source_url"])
            elif verified and (url := item.get("collected_candidate_source_url")):
                blocks.append("Source: [checked source](" + url + ")")
            for observation in item.get("pdf_observations") or [item]:
                blocks += observation_blocks(observation)
            blocks.append("")
        else:
            if verified:
                blocks.extend(fields)
            else:
                blocks += ["Date(s): " + str(item.get("start_date") or item.get("raw_time_text") or "Unknown"),
                    item.get("relevance_reason") or "", "Status: " + str(item.get("status") or "Unknown")]
                blocks += [label + ": " + str(item[field]) for field, label in (
                    ("end_date", "End date"), ("deadline_date", "Deadline"), ("deadline_type", "Deadline type"),
                    ("organizer", "Host"), ("location", "Location")) if item.get(field)]
                blocks.extend(approved_meeting_schedule_fields(item))
            if item.get("authority") == "human_override":
                blocks.append("Date authority: human_override; source not verified; instruction reference: " + item["instruction_reference"])
            if item.get("owner_agent_verification"):
                blocks.append("Public facts: owner-agent source verification; independently reviewed.")
            checked_url = _reviewed_checked_source_url(item)
            if checked_url:
                blocks.append("Source: [checked source](" + checked_url + ")")
                original_url = item.get("original_source_url") or item["owner_agent_verification"].get("source_url")
                if original_url and original_url != checked_url:
                    blocks.append("Original source link (provenance): [" + original_url + "](" + original_url + ")")
            else:
                for source in item.get("sources", []):
                    url = source.get("source_url")
                    if url:
                        blocks.append("Source: [" + url + "](" + url + ")")
            for observation in item.get("pdf_observations", []):
                blocks += observation_blocks(observation)
            blocks.append("")
        reference = item.get("record_reference")
        serving_id = item.get("pdf_event_id") or item.get("event_id")
        if reference and reference["entity_id"] != serving_id:
            reference = None
        blocks[start:] = [*meeting_wiki_section(blocks[start], blocks[start + 1:-1], reference), ""]
    return "\n".join(blocks).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def _registry_report_markdown(report_date: str, filename: str, report_sha256: str,
    articles: list[dict[str, Any]], *, approved_versions: bool = False,
    include_top_source: bool = False) -> str:
    blocks = ["# Climate Monitor " + report_date, ""]
    source_line = "Source report: " + filename + "; SHA-256: " + report_sha256
    if include_top_source:
        blocks += [source_line, ""]
    seen = set()
    for entry in articles:
        article = entry["article"]
        if article["article_id"] in seen:
            continue
        seen.add(article["article_id"])
        appearance = entry.get("appearance") or {}
        if entry.get("source_report_article"):
            summary = article.get("summary") or article.get("report_summary")
        else:
            summary = article.get("summary") if article.get("summary") is not None else appearance.get("summary") or article.get("report_summary")
        blocks += ["## " + str(article.get("title") or article["canonical_url"]), summary or ""]
        if approved_versions:
            blocks.append("Approved Registry version: " + article["published_candidate_sha256"])
        else:
            blocks.append(source_line)
        checked_url = _reviewed_checked_source_url(article)
        if checked_url:
            blocks += [_article_citation(article, "Report article citation"), ""]
        else:
            blocks += [article["canonical_url"], ""]
    return "\n".join(blocks).rstrip("\n") + "\n"


def _render_registry_report_page(reader: RegistryReader, report_date: str, source_dir=None, *, source_report=None) -> str | None:
    with reader.connect() as connection:
        report = connection.execute("SELECT report_id,filename,report_sha256 FROM reports WHERE report_date=?",
            (report_date,)).fetchone()
        if report is None:
            return None
        appearances = connection.execute("SELECT article_id,version_id,ordinal FROM report_appearances WHERE report_id=? ORDER BY ordinal,article_id",
            (report["report_id"],)).fetchall()
        if getattr(reader, "_snapshot_direct", False):
            identities = [row["article_id"] for row in appearances]
            candidates = reader._public_candidates("article", entity_ids={"article": identities}) if identities else {}
        else:
            from .publication import _load_snapshot_json
            strings = {}
            candidates = {(kind, identity): _load_snapshot_json(encoded, strings) for kind, identity, encoded in connection.execute(
                """SELECT DISTINCT m.entity_kind,m.entity_id,m.snapshot_json FROM public_snapshot_metadata m
                   JOIN report_appearances ra ON ra.article_id=m.entity_id
                   WHERE m.entity_kind='article' AND ra.report_id=?""", (report["report_id"],))}
    from .identity import approved_aliases
    aliases = approved_aliases(candidates)
    details = {key: reader._article_from_snapshot(snapshot) for key, snapshot in candidates.items()}
    articles = []
    for appearance_row in appearances:
        source = ("article", appearance_row["article_id"])
        article = details.get(aliases.get(source, source))
        if article is None:
            continue
        if article.get("document_kind") != "article" or not article.get("publication_eligible"):
            continue
        appearance = next((item for item in article.get("appearances", [])
            if item.get("report_date") == report_date and item.get("ordinal") == appearance_row["ordinal"]
            and item.get("version_id") == appearance_row["version_id"]), None)
        if appearance is not None:
            articles.append({"article": article, "appearance": appearance})
    if not articles:
        return None

    if source_report is not None and (source_report.report_date != report_date
            or source_report.path.name != report["filename"] or source_report.sha256 != report["report_sha256"]):
        source_report = None
    if source_report is None and source_dir is not None:
        source_report = reader._source_report(report_date, report["filename"], report["report_sha256"], archive=True)
    if source_report is not None:
        return _registry_report_markdown(report_date, source_report.path.name, source_report.sha256,
            [{**entry, "source_report_article": True} for entry in articles],
            approved_versions=True, include_top_source=True)
    return _registry_report_markdown(report_date, report["filename"], report["report_sha256"], articles)


def _adopted_original_pages(reader):
    pages = {}
    for item in reader.adopted_pdf_summaries():
        identity = item["document_sha256"]
        pages["registry-pdf-report-" + identity + ".md"] = "\n".join([
            "# " + (item.get("filename") or "Original PDF report"), "", "## Executive Summary", "",
            *item["executive_summary"], "",
            "Note: " + item["executive_summary_label"] + ". Independent factual verification is not asserted.", "",
            "Source PDF: [" + (item.get("filename") or "Download") + "](/api/registry/pdf-intake/reports/" + identity + "/pdf)", ""])
    return pages


def _registry_page_index(reader: RegistryReader) -> str:
    names = set(_adopted_original_pages(reader))
    for snapshot in reader._public_candidates("article").values():
        tables = snapshot.get("tables", {})
        article = snapshot.get("static_payload") or next(iter(tables.get("articles", [])), {})
        if article.get("document_kind") != "article" or not article.get("publication_eligible"):
            continue
        # The list DTO applies the same approved annotation/report/enrichment
        # precedence as detail without loading article bodies.
        card = reader._article_card_from_snapshot(snapshot)
        content = next((row for row in tables.get("article_content_versions", [])
            if row.get("content_version_id") == article.get("current_content_version_id")), {})
        static_payload = snapshot.get("static_payload") or {}
        static_content = static_payload.get("available_content") or static_payload.get("content") or {}
        git_wiki_content = snapshot.get("git_wiki") or {}
        occurrence_summaries = []
        for row in tables.get("pdf_intake_article_occurrences", []):
            try:
                occurrence = json.loads(row.get("occurrence_json") or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                from .read_api import RegistryContractError
                raise RegistryContractError("invalid PDF article occurrence data") from exc
            if isinstance(occurrence, dict) and occurrence.get("summary_basis") != "verbatim_pdf_calendar_row":
                occurrence_summaries.append({"summary": occurrence.get("summary")})
        # Pass only truthy sentinels into the shared eligibility check. The
        # index names pages without rendering or returning their body text.
        index_view = {
            "available_content": {
                "markdown": "present" if (static_content.get("markdown") or git_wiki_content.get("markdown")
                    or content.get("markdown_content")) else None,
                "supporting_excerpt": "present" if static_content.get("supporting_excerpt") else None,
            },
            "summary": card.get("summary"),
            "report_summary": card.get("report_summary"),
            "acquisition_observations": (static_payload.get("acquisition_observations")
                or ([{}] if tables.get("acquisition_items") else [])),
            "date_observations": static_payload.get("date_observations") or tables.get("article_date_observations", []),
            "pdf_occurrences": [*static_payload.get("pdf_occurrences", []), *occurrence_summaries],
            "appearances": card.get("appearances") or static_payload.get("appearances", []),
        }
        if _registry_article_has_renderable_content(index_view):
            names.add("article-" + str(snapshot.get("entity_id")) + ".md")
        for row in tables.get("report_appearances", []):
            report = next((item for item in snapshot.get("dependencies", {}).get("reports", [])
                if item.get("report_id") == row.get("report_id")), None)
            if report:
                names.add("climate-monitor-" + report["report_date"] + ".md")
    pdf_items = reader.pdf_articles_all(include_linked=False)
    source_names = _registry_source_observation_page_names(pdf_items)
    names.update(source_names)
    if source_names:
        names.add("registry-source-observations.md")
    if reader.meetings_all(base_date="1900-01-01"):
        names.add("registry-meetings.md")
    return ("# Climate Registry\n\n" + "\n".join(f"- [{name.removesuffix('.md')}]({name})" for name in sorted(names))).rstrip("\n") + "\n"


def render_registry_page(database: Path, page: str, *, reader: RegistryReader, source_dir=None) -> str | None:
    """Render one requested public page from exact approved candidate snapshots."""
    if page == "index.md":
        return _registry_page_index(reader)
    if re.fullmatch(r"registry-pdf-report-[a-f0-9]{64}\.md", page):
        return _adopted_original_pages(reader).get(page)
    match = re.fullmatch(r"article-([A-Za-z0-9_-]+)\.md", page)
    if match:
        article = reader.article(match.group(1))
        if article.get("document_kind") != "article" or not article.get("publication_eligible"):
            return None
        rendered = _render_registry_article(article)
        if rendered:
            observed_date = (article.get("collected_at") or article.get("information_date") or article.get("publication_date") or article.get("report_date") or article.get("last_seen") or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed_date):
                rendered += "\nUpdated (source observation): " + observed_date + "\n"
        return rendered
    match = re.fullmatch(r"registry-source-observation-([A-Za-z0-9_-]+)\.md", page)
    if match:
        occurrence_id = match.group(1)
        with reader.connect() as connection:
            row = connection.execute("SELECT article_id,source_document_sha256,page FROM pdf_intake_article_occurrences WHERE occurrence_id=?",
                (occurrence_id,)).fetchone()
        if row is None:
            return None
        try:
            article = reader.pdf_article(row[0])
        except RegistryNotFoundError:
            return None
        target = next((item for item in article.get("occurrences", []) if item.get("occurrence_id") == occurrence_id), None)
        if target is None:
            return None
        if article.get("core_article_id"):
            return None
        # Index and batch rendering deduplicate exact passages across article
        # identities. For a target page, limit that same reduction to the
        # document page that can contain this passage, then select only those
        # approved article candidates in one batch.
        with reader.connect() as connection:
            related = connection.execute("""SELECT DISTINCT o.occurrence_id,o.article_id,p.core_article_id
                FROM pdf_intake_article_occurrences o JOIN pdf_intake_articles p ON p.article_id=o.article_id
                WHERE o.source_document_sha256=? AND o.page IS ?""",
                (row["source_document_sha256"], row["page"])).fetchall()
        related_ids = {item["article_id"] for item in related}
        core_ids = {item["core_article_id"] for item in related if item["core_article_id"]}
        # Same-URL core IDs only locate an approved snapshot that may own the
        # occurrence. They do not make an unlinked PDF record ineligible.
        if article.get("canonical_url"):
            with reader.connect() as connection:
                core_ids.update(row[0] for row in connection.execute(
                    "SELECT article_id FROM articles WHERE canonical_url=? ORDER BY article_id",
                    (article["canonical_url"],)).fetchall())
        candidates = reader._public_candidates("article", "pdf_article", entity_ids={
            "article": core_ids, "pdf_article": related_ids,
        })
        related_occurrences = []
        related_articles = {}
        target_key = pdf_occurrence_passage_key(target)
        wanted_ids = {item["occurrence_id"] for item in related}
        for identity in sorted(related_ids):
            owner = next((snapshot for (kind, _), snapshot in candidates.items() if kind == "article"
                and any(item.get("article_id") == identity for item in snapshot.get("tables", {}).get("pdf_intake_articles", []))), None)
            snapshot = owner or candidates.get(("pdf_article", identity))
            if snapshot is None:
                continue
            scoped = snapshot if snapshot.get("entity_id") == identity else {**snapshot, "entity_id": identity}
            try:
                related_article = reader.pdf_article_source_dates(reader._pdf_article_from_snapshot(scoped))
            except RegistryNotFoundError:
                continue
            related_articles[identity] = related_article
            for occurrence in related_article["occurrences"]:
                if occurrence.get("occurrence_id") not in wanted_ids:
                    continue
                if pdf_occurrence_passage_key(occurrence) == target_key:
                    related_occurrences.append(occurrence)
        related_occurrences.sort(key=lambda item: (item.get("imported_at") or "", item.get("occurrence_id") or ""))
        winners = deduplicate_pdf_occurrences(related_occurrences, preserve_page_identity=True)
        winner = next((item for item in winners if _registry_source_observation_page_name(item) == page), None)
        if winner is None:
            return None
        article_id = next(item["article_id"] for item in related if item["occurrence_id"] == winner["occurrence_id"])
        return _registry_source_observation_pages([{**related_articles[article_id], "occurrences": [winner]}]).get(page)
    if page == "registry-source-observations.md":
        items = reader.pdf_articles_all(include_linked=False)
        return _render_registry_source_observations(items, reader=reader)
    if page == "registry-meetings.md":
        return _render_registry_meetings(reader.meetings_all(base_date="1900-01-01"))
    match = re.fullmatch(r"climate-monitor-(\d{4}-\d{2}-\d{2})\.md", page)
    if match:
        return _render_registry_report_page(reader, match.group(1), source_dir=source_dir)
    return None


def _json_strings(value: str | None) -> list[str]:
    parsed = json.loads(value) if value else []
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise RuntimeError("pinned Registry enrichment is invalid")
    return parsed


def _pinned_web_article(
    reader: RegistryReader, identities: list[dict[str, Any]]
) -> dict[str, Any]:
    article_id = identities[0]["article_id"]
    article = reader.article(article_id)
    with reader.connect() as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 21:
            return article
    expected = {item["acquisition_item_id"]: item for item in identities}
    observations = [
        item
        for item in article.get("acquisition_observations", [])
        if item["acquisition_item_id"] in expected
    ]
    if len(observations) != len(expected):
        raise RuntimeError("active web projection identity is missing")
    for observation in observations:
        identity = expected[observation["acquisition_item_id"]]
        bound_fields = ("batch_id", "content_version_id", "publication_date")
        if "collected_at" in identity:
            bound_fields += ("collected_at",)
        if any(
            observation.get(key) != identity[key]
            for key in bound_fields
        ) or observation.get("publication_date_evidence") != identity["publication_date_evidence"]:
            raise RuntimeError("active web projection identity changed")

    selected = max(
        observations,
        key=lambda item: (item.get("discovered_at") or "", item["acquisition_item_id"]),
    )
    version_id = selected["content_version_id"]
    with reader.connect() as connection:
        content = connection.execute(
            """SELECT content_version_id, content_sha256, markdown_content, content_type,
                      source_bytes, extraction_method, extraction_version, first_fetched_at
               FROM article_content_versions
               WHERE article_id=? AND content_version_id=?""",
            (article_id, version_id),
        ).fetchone()
        enrichment = connection.execute(
            """SELECT summary, categories_json, keywords_json, language, generator_kind,
                      generator_name, generator_version, generated_at
               FROM article_enrichments
               WHERE content_version_id=? AND status='complete'
               ORDER BY generated_at DESC, enrichment_id DESC LIMIT 1""",
            (version_id,),
        ).fetchone()
    if content is None:
        raise RuntimeError("active web projection content version is missing")

    pinned_content = {
        "content_version_id": version_id,
        "content_sha256": content["content_sha256"],
        "content_type": content["content_type"],
        "source_bytes": content["source_bytes"],
        "extraction_method": content["extraction_method"],
        "extraction_version": content["extraction_version"],
        "fetched_at": content["first_fetched_at"],
        "collected_at": selected.get("collected_at"),
        "acquisition_item_id": selected["acquisition_item_id"],
        "fetch_id": selected.get("fetch_id"),
        "selection_basis": "active_intake_manifest",
    }
    if article["display_policy"] == "full_markdown":
        pinned_content["markdown"] = article_body_markdown(content["markdown_content"])
    elif article["display_policy"] == "summary_excerpt":
        pinned_content["supporting_excerpt"] = article_preview(content["markdown_content"])

    article.update(
        title=selected.get("title") or article["canonical_url"],
        report_summary=None,
        appearances=[],
        acquisition_observations=observations,
        collected_at=selected.get("collected_at"),
        pdf_occurrences=[],
        content=pinned_content,
        available_content=pinned_content,
    )
    if enrichment is not None:
        provenance = (
            "manual_enrichment"
            if enrichment["generator_kind"] == "manual"
            else "content_enrichment"
        )
        article.update(
            summary=enrichment["summary"],
            summary_provenance=provenance,
            categories=_json_strings(enrichment["categories_json"]),
            keywords=_json_strings(enrichment["keywords_json"]),
            metadata_provenance={"categories": provenance, "keywords": provenance},
            enrichment={
                "summary": enrichment["summary"],
                "categories": _json_strings(enrichment["categories_json"]),
                "keywords": _json_strings(enrichment["keywords_json"]),
                "language": enrichment["language"],
                "content_version_id": version_id,
                "generator": {
                    "kind": enrichment["generator_kind"],
                    "name": enrichment["generator_name"],
                    "version": enrichment["generator_version"],
                    "generated_at": enrichment["generated_at"],
                },
            },
        )
    else:
        article.update(
            summary=selected.get("summary"),
            summary_provenance="registry_acquisition",
            categories=[],
            keywords=[],
            enrichment={},
        )
    approved_display = expected[selected["acquisition_item_id"]].get("review", {}).get("display", {})
    article.update(approved_display)
    return article


def _pinned_pdf_title(occurrences: list[dict[str, Any]], canonical_url: str) -> str:
    for occurrence in occurrences:
        title = occurrence.get("anchor_text") or occurrence.get("title")
        if title:
            return str(title)
    return next(
        (str(item["raw_url"]) for item in occurrences if item.get("raw_url")),
        canonical_url,
    )


def render_runtime_registry(
    wiki_dir: Path,
    *,
    web_database: Path | None,
    pdf_database: Path | None,
    manifest: dict[str, Any],
    fresh_generation: bool = False,
) -> dict[str, str]:
    """Render the intake projection, returning the planned pages for a fresh directory."""
    wiki_dir.mkdir(parents=True, exist_ok=True)
    canonical = web_database or pdf_database
    schema_version = None
    if canonical is not None:
        with RegistryReader(canonical, repository_root=Path(__file__).resolve().parents[1], public=False).connect() as connection:
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
    if schema_version is not None and schema_version >= 21:
        if fresh_generation:
            return _registry_pages(canonical, wiki_dir, return_contents=True)
        _registry_pages(canonical, wiki_dir)
        return {path.name: path.read_text(encoding="utf-8") for path in wiki_dir.glob("*.md")}
    articles: dict[str, dict[str, Any]] = {}
    web_items = list(manifest.get("web_items", []))
    by_article: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in web_items:
        by_article[item["article_id"]].append(item)
    if by_article:
        if web_database is None:
            raise RuntimeError("active web Registry snapshot is missing")
        web_reader = RegistryReader(
            web_database, repository_root=Path(__file__).resolve().parents[1]
        )
        for identities in by_article.values():
            article = _pinned_web_article(web_reader, identities)
            articles[article["article_id"]] = article

    pdf_ids = {str(value) for value in manifest.get("pdf_occurrence_ids", [])}
    source_observations: list[dict[str, Any]] = []
    if pdf_ids:
        if pdf_database is None:
            raise RuntimeError("active PDF Registry snapshot is missing")
        pdf_reader = RegistryReader(
            pdf_database, repository_root=Path(__file__).resolve().parents[1]
        )
        with pdf_reader.connect() as connection:
            rows = connection.execute(
                """SELECT o.occurrence_id, p.article_id AS pdf_article_id,
                          p.core_article_id
                   FROM pdf_intake_article_occurrences o
                   JOIN pdf_intake_articles p ON p.article_id=o.article_id"""
            ).fetchall()
        selected = [row for row in rows if row["occurrence_id"] in pdf_ids]
        if {row["occurrence_id"] for row in selected} != pdf_ids:
            raise RuntimeError("active PDF projection identity is missing")
        # Historical imports saved calendar links as article observations. Keep
        # those rows intact, but route their content to the meeting projection.
        with pdf_reader.connect() as connection:
            calendar_links = {row[0] for row in connection.execute(
                "SELECT occurrence_id FROM pdf_intake_article_occurrences WHERE json_extract(occurrence_json,'$.summary_basis')='verbatim_pdf_calendar_row'")}
        selected = [row for row in selected if row["occurrence_id"] not in calendar_links]
        confirmed: dict[str, set[str]] = defaultdict(set)
        unconfirmed: dict[str, set[str]] = defaultdict(set)
        for row in selected:
            target = confirmed if row["core_article_id"] else unconfirmed
            target[row["core_article_id"] or row["pdf_article_id"]].add(
                row["occurrence_id"]
            )
        for article_id, occurrence_ids in confirmed.items():
            detail = pdf_reader.article(article_id)
            occurrences = [
                item
                for item in detail.get("pdf_occurrences", [])
                if item.get("occurrence_id") in occurrence_ids
            ]
            if len(occurrences) != len(occurrence_ids):
                raise RuntimeError("active PDF projection occurrence is missing")
            if article_id in articles:
                articles[article_id]["pdf_occurrences"] = occurrences
            else:
                detail.update(
                    title=_pinned_pdf_title(occurrences, detail["canonical_url"]),
                    summary=None,
                    summary_provenance=None,
                    categories=[],
                    keywords=[],
                    enrichment={},
                    report_summary=None,
                    appearances=[],
                    acquisition_observations=[],
                    pdf_occurrences=occurrences,
                    content={},
                    available_content={},
                )
                articles[article_id] = detail
        for pdf_article_id, occurrence_ids in unconfirmed.items():
            detail = pdf_reader.pdf_article(pdf_article_id)
            detail["occurrences"] = [
                item
                for item in detail.get("occurrences", [])
                if item.get("occurrence_id") in occurrence_ids
            ]
            if len(detail["occurrences"]) != len(occurrence_ids):
                raise RuntimeError("active PDF source observation is missing")
            detail["title"] = _pinned_pdf_title(
                detail["occurrences"], detail["canonical_url"]
            )
            source_observations.append(pdf_reader.pdf_article_source_dates(detail))

    pages: dict[str, str] = {}
    for article_id, article in sorted(articles.items()):
        rendered = _render_registry_article(article)
        if rendered:
            pages[f"article-{article_id}.md"] = rendered
    pages.update(_registry_source_observation_pages(source_observations))
    rendered_sources = _render_registry_source_observations(source_observations)
    if rendered_sources:
        pages["registry-source-observations.md"] = rendered_sources
    calendar_ids = set(manifest.get("pdf_calendar_occurrence_ids", []))
    if calendar_ids:
        if pdf_database is None:
            raise RuntimeError("active meeting Registry snapshot is missing")
        meeting_reader = RegistryReader(pdf_database, repository_root=Path(__file__).resolve().parents[1])
        records = meeting_reader.pdf_calendar_items_all(allowed_occurrence_ids=calendar_ids)
        if {item["occurrence_id"] for item in records} != calendar_ids:
            raise RuntimeError("active PDF calendar observation is missing")
        blocks = ["# Meetings and key dates", ""]
        for item in records:
            candidate = item.get("collected_candidate") or {}
            date_text = _meeting_date_text(item, "Not provided")
            blocks.extend([f"## {item['name']}", _citation(item),
                "PDF calendar observation: " + item["occurrence_id"],
                date_text if key_date_label(item) else "Date(s): " + date_text,
                "Host: " + str(item.get("organizer") or "Not provided"),
                "Relevance (PDF author): " + str(item.get("relevance_reason") or "Not provided"),
                "Verification: " + item["verification_status"],
                *[f"Collected {field}: {candidate[field]}" for field in
                    ("raw_time_text", "timezone", "location", "online_url", "status") if candidate.get(field)],
                *item.get("source_urls", []), ""])
        pages["registry-meetings.md"] = "\n".join(blocks) + "\n"
    for name, content in pages.items():
        (wiki_dir / name).write_text(content, encoding="utf-8")
    return pages


def _filtered(items: list[dict], occurrence_filter: OccurrenceFilter | None) -> list[dict]:
    return items if occurrence_filter is None else [item for item in items if occurrence_filter(item)]


def _registry_pages_read(
    database: Path,
    wiki_dir: Path,
    *,
    occurrence_filter: OccurrenceFilter | None = None,
    reader: RegistryReader | None = None,
    return_contents: bool = False,
) -> dict[str, str]:
    reader = reader or RegistryReader(database, repository_root=Path(__file__).resolve().parents[1])
    pages: dict[str, str] = _adopted_original_pages(reader)
    article_details = {}
    if getattr(reader, "_snapshot_direct", False):
        with reader.connect() as connection:
            direct = connection.execute("PRAGMA user_version").fetchone()[0] >= 21
        if direct:
            candidates = reader._public_candidates("article")
            for snapshot in candidates.values():
                article = reader._article_from_snapshot(snapshot)
                if article.get("document_kind") != "article" or not article.get("publication_eligible"):
                    continue
                article_details[article["article_id"]] = article
                article["pdf_occurrences"] = _filtered(article.get("pdf_occurrences", []), occurrence_filter)
                rendered = _render_registry_article(article)
                if rendered:
                    observed_date = (article.get("collected_at") or article.get("information_date") or article.get("publication_date") or article.get("report_date") or article.get("last_seen") or "")[:10]
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed_date):
                        rendered += "\nUpdated (source observation): " + observed_date + "\n"
                    pages[f"article-{article['article_id']}.md"] = rendered
            pdf_items = reader.pdf_articles_all(include_linked=False)
            pdf_items = [reader.pdf_article_source_dates({**item,
                "occurrences": _filtered(item.get("occurrences", []), occurrence_filter)}) for item in pdf_items]
            pages.update(_registry_source_observation_pages(pdf_items))
            rendered_sources = _render_registry_source_observations(pdf_items)
            if rendered_sources:
                pages["registry-source-observations.md"] = rendered_sources
            meetings = reader.meetings_all(base_date="1900-01-01")
            rendered_meetings = _render_registry_meetings(meetings)
            if rendered_meetings:
                pages["registry-meetings.md"] = rendered_meetings
            by_date = defaultdict(list)
            report_identities = {}
            for snapshot in candidates.values():
                article = article_details.get(snapshot.get("entity_id"))
                if article is None:
                    continue
                dependencies = {row.get("report_id"): row for row in snapshot.get("dependencies", {}).get("reports", [])}
                for row in snapshot.get("tables", {}).get("report_appearances", []):
                    report = dependencies.get(row.get("report_id"))
                    if not report:
                        continue
                    appearance = next((item for item in article.get("appearances", [])
                        if item.get("report_date") == report.get("report_date") and item.get("ordinal") == row.get("ordinal")
                        and item.get("version_id") == row.get("version_id")), {})
                    by_date[report["report_date"]].append({"article": article, "appearance": appearance})
                    report_identities[report["report_date"]] = (report["filename"], report["report_sha256"])
            for report_date, items in by_date.items():
                filename, sha = report_identities[report_date]
                pages["climate-monitor-" + report_date + ".md"] = _registry_report_markdown(
                    report_date, filename, sha, items)
            for name, content in pages.items():
                (wiki_dir / name).write_text(content, encoding="utf-8")
            return pages
    page = 1
    while True:
        payload = reader.articles(page=page, page_size=100)
        for item in payload["items"]:
            if item["document_kind"] != "article" or not item["publication_eligible"]:
                continue
            article = reader.article(item["article_id"])
            article_details[item["article_id"]] = article
            article["pdf_occurrences"] = _filtered(
                article.get("pdf_occurrences", []), occurrence_filter
            )
            rendered = _render_registry_article(article)
            if rendered:
                observed_date = (article.get("collected_at") or article.get("information_date") or article.get("publication_date") or article.get("report_date") or article.get("last_seen") or "")[:10]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", observed_date):
                    rendered += "\nUpdated (source observation): " + observed_date + "\n"
                pages[f"article-{article['article_id']}.md"] = rendered
        if page >= payload["pagination"]["pages"]:
            break
        page += 1
    page = 1
    pdf_items: list[dict] = []
    while True:
        payload = reader.pdf_articles(page=page, page_size=100)
        for item in payload["items"]:
            article = reader.pdf_article(item["article_id"])
            article["occurrences"] = _filtered(article.get("occurrences", []), occurrence_filter)
            pdf_items.append(reader.pdf_article_source_dates(article))
        if page >= payload["pagination"]["pages"]:
            break
        page += 1
    pages.update(_registry_source_observation_pages(pdf_items))
    rendered = _render_registry_source_observations(pdf_items)
    if rendered:
        pages["registry-source-observations.md"] = rendered
    with reader.connect() as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 21:
            meetings = reader.meetings_all(base_date="1900-01-01")
            if meetings:
                pages["registry-meetings.md"] = _render_registry_meetings(meetings)
            by_date = defaultdict(list)
            report_identities = {}
            for row in connection.execute("""SELECT r.report_date,r.filename,r.report_sha256,ra.article_id,av.observed_title,av.observed_summary,a.canonical_url
                FROM report_appearances ra JOIN reports r ON r.report_id=ra.report_id JOIN articles a ON a.article_id=ra.article_id
                JOIN article_versions av ON av.version_id=ra.version_id WHERE a.publication_eligible=1 ORDER BY r.report_date,ra.ordinal"""):
                detail=article_details.get(row["article_id"]) or reader.article(row["article_id"])
                appearance = next((item for item in detail.get("appearances", [])
                    if item.get("report_date") == row["report_date"]), None)
                if appearance is None:
                    appearance = {"summary": row["observed_summary"], "ordinal": None}
                by_date[row["report_date"]].append({"article": detail, "appearance": appearance})
                report_identities[row["report_date"]] = (row["filename"], row["report_sha256"])
            for report_date, entries in by_date.items():
                filename, sha = report_identities[report_date]
                pages["climate-monitor-" + report_date + ".md"] = _registry_report_markdown(
                    report_date, filename, sha, entries)
    states = {name: _write_if_changed(wiki_dir / name, content) for name, content in pages.items()
        if not name.startswith("climate-monitor-") or not (wiki_dir / name).exists()}
    for existing in [*wiki_dir.glob("article-*.md"), *wiki_dir.glob("registry-source-observation-*.md")]:
        if (
            re.fullmatch(r"(?:article|registry-source-observation)-[A-Za-z0-9_-]+\.md", existing.name)
            and existing.name not in pages
        ):
            existing.unlink()
            states[existing.name] = "deleted"
    source_only = wiki_dir / "registry-source-observations.md"
    if not rendered and source_only.exists():
        source_only.unlink()
        states[source_only.name] = "deleted"
    return pages if return_contents else states



def _registry_pages(database, wiki_dir, *, occurrence_filter=None, return_contents=False):
    with RegistryReader(database, repository_root=Path(__file__).resolve().parents[1]).public_snapshot() as reader:
        return _registry_pages_read(database, wiki_dir, occurrence_filter=occurrence_filter, reader=reader,
            return_contents=return_contents)

def sync_registry_wiki(
    database: Path,
    wiki_dir: Path,
    *,
    occurrence_filter: OccurrenceFilter | None = None,
) -> dict[str, str]:
    """Project Registry records into an explicitly selected Wiki directory."""
    wiki_dir.mkdir(parents=True, exist_ok=True)
    return _registry_pages(database, wiki_dir, occurrence_filter=occurrence_filter)


def snapshot_registry(database: Path, destination: Path) -> str:
    """Create and validate one transactionally consistent SQLite snapshot."""
    database = database.resolve(strict=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    temporary.unlink()
    source = _read_only_connection(database)
    target = sqlite3.connect(temporary)
    try:
        _validate_database(source)
        source.backup(target)
        target.close()
        target = None
        validation = _read_only_connection(temporary)
        try:
            _validate_database(validation)
        finally:
            validation.close()
        sha256 = _file_sha256(temporary)
        os.replace(temporary, destination)
        return sha256
    finally:
        source.close()
        if target is not None:
            target.close()
        temporary.unlink(missing_ok=True)
