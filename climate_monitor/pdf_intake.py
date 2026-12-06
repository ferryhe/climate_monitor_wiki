"""Read report PDFs into a provenance-preserving, TypeSafe-assisted bundle."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, timezone
from io import BytesIO
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from dotenv import load_dotenv
from pypdf import PdfReader

from climate_monitor.dedupe import canonical_url
from climate_registry.audit import _stable_id


MAX_PDF_BYTES = 50_000_000
MAX_PDF_PAGES = 500
TYPE_SAFE_BATCH_SIZE = 20
PDF_INTAKE_V1 = "climate-pdf-intake.v1"
PDF_INTAKE_V2 = "climate-pdf-intake.v2"
PDF_INTAKE_V3 = "climate-pdf-intake.v3"
PDF_COVERAGE_V1 = "climate-pdf-source-coverage.v1"
PDF_COVERAGE_V2 = "climate-pdf-source-coverage.v2"
_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_MONTHS = {name.casefold(): number for number, name in enumerate((
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
), 1)}
_MONTHS.update({name[:3].casefold(): number for name, number in _MONTHS.items() if len(name) > 3})
_CHOICES = {
    "article": None,
    "event": None,
    "landing_page": None,
    "other": None,
}


def _sha256(value: bytes | str) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def _compact(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _month_number(value: str) -> int | None:
    return _MONTHS.get(value.casefold())


def _iso_day(day: str, month: str, year: str) -> str | None:
    month_number = _month_number(month)
    if month_number is None:
        return None
    try:
        return date(int(year), month_number, int(day)).isoformat()
    except ValueError:
        return None


def _parse_calendar_date(raw: str) -> dict[str, Any]:
    value = _compact(raw).replace("—", "–").rstrip(" .·")
    quarter = re.fullmatch(r"Q([1-4])\s+(20\d{2})", value, re.I)
    if quarter:
        return {"start_date": f"{quarter[2]}-Q{quarter[1]}", "end_date": None, "date_precision": "quarter"}
    vague_year = re.fullmatch(r"(?:(?:Early|Mid|Late)\s+)?(20\d{2})", value, re.I)
    if vague_year:
        return {"start_date": vague_year[1], "end_date": None, "date_precision": "year"}
    month_year_range = re.fullmatch(rf"({_MONTH})\s+(20\d{{2}})\s*[–-]\s*({_MONTH})\s+(20\d{{2}})", value, re.I)
    if month_year_range:
        start_month = _month_number(month_year_range[1])
        end_month = _month_number(month_year_range[3])
        if start_month and end_month:
            return {
                "start_date": f"{month_year_range[2]}-{start_month:02d}",
                "end_date": f"{month_year_range[4]}-{end_month:02d}",
                "date_precision": "month",
            }
    month_range = re.fullmatch(rf"({_MONTH})\s*[–-]\s*({_MONTH})\s+(20\d{{2}})", value, re.I)
    if month_range:
        start_month = _month_number(month_range[1])
        end_month = _month_number(month_range[2])
        if start_month and end_month:
            return {
                "start_date": f"{month_range[3]}-{start_month:02d}",
                "end_date": f"{month_range[3]}-{end_month:02d}",
                "date_precision": "month",
            }
    one_month = re.fullmatch(rf"({_MONTH})\s+(20\d{{2}})", value, re.I)
    if one_month:
        month_number = _month_number(one_month[1])
        return {
            "start_date": f"{one_month[2]}-{month_number:02d}" if month_number else None,
            "end_date": None,
            "date_precision": "month" if month_number else "unknown",
        }

    day_month_range = re.fullmatch(rf"(\d{{1,2}})(?:\s*[–-]\s*(\d{{1,2}}))?\s+({_MONTH})\s+(20\d{{2}})", value, re.I)
    if day_month_range:
        start = _iso_day(day_month_range[1], day_month_range[3], day_month_range[4])
        end = _iso_day(day_month_range[2], day_month_range[3], day_month_range[4]) if day_month_range[2] else None
        if start:
            return {"start_date": start, "end_date": end, "date_precision": "day"}
    cross_month_range = re.fullmatch(rf"(\d{{1,2}})\s+({_MONTH})\s*[–-]\s*(\d{{1,2}})\s+({_MONTH})\s+(20\d{{2}})", value, re.I)
    if cross_month_range:
        start = _iso_day(cross_month_range[1], cross_month_range[2], cross_month_range[5])
        end = _iso_day(cross_month_range[3], cross_month_range[4], cross_month_range[5])
        if start and end:
            return {"start_date": start, "end_date": end, "date_precision": "day"}
    single_day = re.fullmatch(rf"(\d{{1,2}})\s+({_MONTH})\s+(20\d{{2}})", value, re.I)
    if single_day:
        start = _iso_day(single_day[1], single_day[2], single_day[3])
        if start:
            return {"start_date": start, "end_date": None, "date_precision": "day"}
    return {"start_date": None, "end_date": None, "date_precision": "unknown"}


def _parse_report_period(text: str) -> tuple[str | None, str | None]:
    value = _compact(text).replace("—", "–")
    match = re.search(rf"(\d{{1,2}})\s*[–-]\s*(\d{{1,2}})\s+({_MONTH})\s+(20\d{{2}})", value, re.I)
    if match:
        return _iso_day(match[1], match[3], match[4]), _iso_day(match[2], match[3], match[4])
    match = re.search(rf"(\d{{1,2}})\s+({_MONTH})\s*[–-]\s*(\d{{1,2}})\s+({_MONTH})\s+(20\d{{2}})", value, re.I)
    if match:
        return _iso_day(match[1], match[2], match[5]), _iso_day(match[3], match[4], match[5])
    return None, None


def _reported_publication_date(text: str, anchor: str = "") -> tuple[str | None, str | None]:
    value = _compact(text)
    match = re.search(rf"\bIN WINDOW\s+(\d{{1,2}}\s+{_MONTH}\s+20\d{{2}})", value, re.I)
    if match:
        parsed = _parse_calendar_date(match.group(1))
        return match.group(1), parsed["start_date"]
    match = re.search(rf"\bIN WINDOW\s+({_MONTH}\s+20\d{{2}})\b", value, re.I)
    if match:
        parsed = _parse_calendar_date(match.group(1))
        return match.group(1), parsed["start_date"]
    date_pattern = rf"(?:\d{{1,2}}\s+{_MONTH}\s+20\d{{2}}|{_MONTH}\s+20\d{{2}})"
    label_pattern = r"(?:published|publication(?:\s+date)?|released|release\s+date|documents\s*&\s*reports)"
    match = re.search(
        rf"\b{label_pattern}\b\s*(?:on\s+|date\s*[:–—-]?\s*)?[:–—-]?\s*({date_pattern})",
        value,
        re.I,
    )
    if match:
        parsed = _parse_calendar_date(match.group(1))
        return match.group(1), parsed["start_date"]
    match = re.search(
        rf"\b\d{{1,2}}\s*[–-]\s*\d{{1,2}}\s+{_MONTH}\s+"
        rf"(\d{{1,2}}\s+{_MONTH}\s+20\d{{2}})\s+"
        r"(?:WORKSHOP REPORT|PRESS RELEASE|DATA ANALYSIS|POLICY BRIEF|MARKET DATA|"
        r"ANALYSIS|COMMENTARY|HANDBOOK|INITIATIVE|OP-ED|REPORT)\b",
        value,
        re.I,
    )
    if match:
        parsed = _parse_calendar_date(match.group(1))
        return match.group(1), parsed["start_date"]
    if not re.search(rf"\b{label_pattern}\b", anchor, re.I):
        return None, None
    anchor = _compact(anchor)
    match = re.search(rf"\b({date_pattern})\b", anchor, re.I)
    if not match:
        match = re.search(rf"\b({_MONTH}\s+20\d{{2}})\b", anchor, re.I)
    if match:
        parsed = _parse_calendar_date(match.group(1))
        return match.group(1), parsed["start_date"]
    return None, None


def _report_metadata(first_page: str) -> dict[str, Any]:
    compact = _compact(first_page)
    period = re.search(r"REPORTING PERIOD\s+(.+?)\s+DATE OF RUN", compact, re.I)
    run_date = re.search(rf"DATE OF RUN\s+(\d{{1,2}}\s+{_MONTH}\s+20\d{{2}})", compact, re.I)
    edition = re.search(r"\bEdition\s+(\d+)\b", compact, re.I)
    raw_period = period.group(1).strip(" .·") if period else None
    period_start, period_end = _parse_report_period(raw_period or "")
    parsed_run_date = _parse_calendar_date(run_date.group(1)) if run_date else {}
    return {
        "title": "Climate Risk Intelligence Report" if "climate risk intelligence report" in compact.casefold() else None,
        "edition": int(edition.group(1)) if edition else None,
        "reporting_period": raw_period,
        "period_start": period_start,
        "period_end": period_end,
        "date_of_run": parsed_run_date.get("start_date"),
    }


def _pdf_timestamp(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _extract_text_fragments(page: Any) -> list[dict[str, Any]]:
    fragments: list[dict[str, Any]] = []
    raw_parts: list[str] = []
    offset = 0

    def collect(text: str, cm: list[float], tm: list[float], _font: Any, font_size: Any, *_: Any) -> None:
        nonlocal offset
        raw_parts.append(text)
        start = offset + len(text) - len(text.lstrip())
        end = offset + len(text.rstrip())
        offset += len(text)
        text = _compact(text)
        if not text:
            return
        x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
        y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
        try:
            size = max(float(font_size or 0), 0)
        except (TypeError, ValueError):
            size = 0
        # ponytail: estimate common report-font widths; use font metrics if this causes misassociation.
        width = size * sum(1 if ord(char) > 0x2E80 else 0.55 for char in text)
        font_name = str(_font.get("/BaseFont", "")) if _font else ""
        fragments.append({
            "x": x, "y": y, "right": x + width, "text": text,
            "font_size": size, "font_name": font_name,
            "source_char_start": start, "source_char_end": end,
        })

    try:
        extracted = page.extract_text(visitor_text=collect)
    except Exception:
        return []
    if "".join(raw_parts) != extracted:
        for fragment in fragments:
            fragment.pop("source_char_start")
            fragment.pop("source_char_end")
    return fragments


def _fragment_lines(page: dict[str, Any], fragment: dict[str, Any]) -> list[int]:
    """Tie visitor geometry to exact extracted text; repeated unknown spans stay ambiguous."""
    start, end = fragment.get("source_char_start"), fragment.get("source_char_end")
    if start is None or end is None:
        pattern = r"\s+".join(re.escape(word) for word in fragment["text"].split())
        matches = list(re.finditer(pattern, page["text"])) if pattern else []
        if len(matches) != 1:
            return []
        start, end = matches[0].span()
    if _compact(page["text"][start:end]) != fragment["text"]:
        return []
    offsets, cursor = [], 0
    for index, line in enumerate(page["text"].splitlines(keepends=True)):
        if cursor < end and cursor + len(line) > start:
            offsets.append(index)
        cursor += len(line)
    return offsets


_UNREGISTERED_REPORTLAB_FONTS: set[str] = set()


def _fragment_right(fragment: dict[str, Any]) -> float:
    from reportlab.pdfbase import pdfmetrics
    font_name = None
    try:
        font_name = fragment["font_name"].lstrip("/")
        if font_name in _UNREGISTERED_REPORTLAB_FONTS and font_name not in pdfmetrics.getRegisteredFontNames():
            return fragment["right"]
        width = pdfmetrics.stringWidth(fragment["text"], font_name, fragment["font_size"])
    except KeyError:
        if font_name is not None:
            _UNREGISTERED_REPORTLAB_FONTS.add(font_name)
        width = fragment["right"] - fragment["x"]
    else:
        _UNREGISTERED_REPORTLAB_FONTS.discard(font_name)
    return fragment["x"] + width


def _link_text_lines(page: dict[str, Any], link: dict[str, Any]) -> list[int]:
    """Locate link text by its rectangle, never by annotation or duplicate-title order."""
    rect = link.get("rect", [])
    if len(rect) != 4:
        return []
    located = set()
    for fragment in page.get("_text_fragments", []):
        if (rect[0] - 2 <= _fragment_right(fragment) and fragment["x"] <= rect[2] + 2
                and rect[1] - 3 <= fragment["y"] <= rect[3] + 3):
            lines = _fragment_lines(page, fragment)
            if not lines:
                return []
            located.update(lines)
    return sorted(located)


def _link_anchor_line(page: dict[str, Any], link: dict[str, Any]) -> int | None:
    lines = _link_text_lines(page, link)
    if not lines:
        return None
    # A wrapped anchor is one contiguous text span; separate identical titles
    # inside one rectangle are competing locations, not an ordinal choice.
    text = page["text"].splitlines()
    anchor = _compact(link.get("anchor_text", ""))
    combined = _compact(" ".join(text[index] for index in lines))
    if len(lines) == 1 or anchor and combined.casefold() == anchor.casefold():
        return lines[0]
    return None


def _extract_links(
    page: Any, page_number: int, fragments: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    fragments = _extract_text_fragments(page) if fragments is None else fragments
    links = []
    for annotation_index, ref in enumerate(page.get("/Annots") or []):
        try:
            annotation = ref.get_object()
            action = annotation.get("/A")
            if action is not None:
                action = action.get_object()
            url = str(action.get("/URI") or "").strip() if action else ""
            if not url:
                continue
            rect = [float(value) for value in annotation.get("/Rect", [])]
            anchors = []
            if len(rect) == 4:
                x0, y0, x1, y1 = rect
                anchors = [
                    fragment["text"] for fragment in fragments
                    if x0 - 2 <= fragment["x"] <= x1 + 2 and y0 - 3 <= fragment["y"] <= y1 + 3
                ]
            links.append({
                "url": url,
                "anchor_text": _compact(" ".join(dict.fromkeys(anchors))),
                "page": page_number,
                "rect": rect,
                "annotation_index": annotation_index,
            })
        except (TypeError, ValueError, KeyError):
            continue
    return links


def _group_page_links(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped = []
    for url in dict.fromkeys(link["url"] for link in links):
        same_url = [link for link in links if link["url"] == url]
        same_url.sort(key=lambda link: link["rect"][1] if len(link["rect"]) == 4 else 0, reverse=True)
        clusters: list[list[dict[str, Any]]] = []
        for link in same_url:
            rect = link["rect"]
            center = (rect[1] + rect[3]) / 2 if len(rect) == 4 else None
            prior_rect = clusters[-1][-1]["rect"] if clusters else []
            prior_center = (prior_rect[1] + prior_rect[3]) / 2 if len(prior_rect) == 4 else None
            if center is not None and prior_center is not None and abs(center - prior_center) <= 16:
                clusters[-1].append(link)
            else:
                clusters.append([link])
        for cluster in clusters:
            rects = [link["rect"] for link in cluster if len(link["rect"]) == 4]
            grouped.append({
                "url": url,
                "anchor_text": _compact(" ".join(link["anchor_text"] for link in cluster if link["anchor_text"])),
                "page": cluster[0]["page"],
                "rect": [
                    round(min(rect[0] for rect in rects), 2),
                    round(min(rect[1] for rect in rects), 2),
                    round(max(rect[2] for rect in rects), 2),
                    round(max(rect[3] for rect in rects), 2),
                ] if rects else [],
                "rects": rects,
            })
    return grouped


def _find_anchor_line(lines: list[str], anchor: str, occurrence: int = 0) -> int | None:
    target = [word.casefold() for word in re.findall(r"\w+", anchor, re.UNICODE)]
    if not target:
        return None
    words = [
        (word.casefold(), line_index)
        for line_index, line in enumerate(lines)
        for word in re.findall(r"\w+", line, re.UNICODE)
    ]
    matches = []
    best = (0, None)
    for start, (word, line_index) in enumerate(words):
        if word != target[0]:
            continue
        matched = 0
        while (matched < len(target) and start + matched < len(words)
               and words[start + matched][0] == target[matched]):
            matched += 1
        if matched == len(target):
            matches.append(line_index)
        elif matched > best[0]:
            best = (matched, line_index)
    if matches:
        return matches[min(occurrence, len(matches) - 1)]
    return best[1] if best[0] >= min(3, len(target)) else None


_RECORD_MARKERS = {"updates", "news", "publications", "upcoming events", "watch item", "key dates"}


def _large_bold_lines(page: dict[str, Any]) -> list[int]:
    result = set()
    for fragment in page.get("_text_fragments", []):
        if fragment.get("font_size", 0) < 14 or "bold" not in fragment.get("font_name", "").casefold():
            continue
        text = _compact(fragment.get("text", "")).casefold()
        if text:
            result.update(_fragment_lines(page, fragment))
    return sorted(result)


def _record_context(page: dict[str, Any], anchor: str, occurrence: int = 0, *, anchor_line: int | None = None) -> tuple[str, str]:
    lines = page["text"].splitlines()
    if anchor_line is None:
        anchor_line = _find_anchor_line(lines, anchor, occurrence)
    if anchor_line is None:
        return "\n".join(lines).strip(), "verbatim_pdf_page_context"

    numbered = [
        index for index, line in enumerate(lines)
        if line.strip().isdigit() and len(line.strip()) <= 3 and int(line.strip()) < 1000
    ]
    markers = [
        index for index, line in enumerate(lines)
        if (value := _compact(line).casefold()) in _RECORD_MARKERS
        or any(value.startswith(marker + " ") for marker in _RECORD_MARKERS)
    ]
    bold = _large_bold_lines(page)
    starts = [index + 1 for index in numbered if index < anchor_line]
    starts.extend(index + 1 for index in markers if index < anchor_line)
    starts.extend(index for index in bold if index <= anchor_line)
    start = min(anchor_line, max(starts, default=0))

    ends = [index for index in numbered if index > anchor_line]
    ends.extend(index for index in markers if index > anchor_line)
    ends.extend(index for index in bold if index > anchor_line)
    ends.extend(
        index for index, line in enumerate(lines)
        if index > anchor_line and re.search(r"\bPage\s+\d+\s+of\s+\d+\b", line, re.I)
    )
    end = min(ends, default=len(lines))
    basis = "verbatim_pdf_record" if ends else "verbatim_pdf_page_context"
    return "\n".join(lines[start:end]).strip(), basis


def _calendar_pages(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = []
    for page in pages:
        lines = page["text"].splitlines()
        if "table of contents" in page["text"].casefold():
            continue
        compact = re.sub(r"[^a-z]", "", page["text"].casefold())
        if (any(re.fullmatch(r"\s*DATE\(S\)\s+EVENT\s+HOST\s+RELEVANCE\s*", line, re.I) for line in lines)
                or "dateseventhostrelevance" in compact or "eventhostrelevance" in compact):
            found.append(page)
        elif re.search(r"(?mi)^\s*Key Dates\s*$", page["text"]):
            found.append(page)
    return found


def _executive_summary(pages: list[dict[str, Any]]) -> str | None:
    section: list[str] = []
    active = False
    for page in pages:
        lines = page["text"].splitlines()
        if not active:
            if not lines or _compact(lines[0]).casefold() != "executive summary":
                continue
            active = True
            lines = lines[1:]
        if re.search(r"(?mi)^\s*(?:Key Dates|DATE\(S\)\s+EVENT\s+HOST\s+RELEVANCE)\s*$", "\n".join(lines)):
            break
        section.extend(line for line in lines if not re.search(r"AI-assisted|AI-generated.*see disclaimer|Page \d+ of \d+", line, re.I))
    text = "\n".join(section).strip()
    return text or None


def _is_calendar_date_line(value: str) -> bool:
    value = _compact(value).rstrip(" .·")
    if _parse_calendar_date(value)["date_precision"] != "unknown":
        return True
    return bool(re.fullmatch(
        r"(?:TBA|TBD|TBC|ongoing|various dates|date\s+(?:TBA|TBD|TBC|to be (?:announced|confirmed))|"
        r"to be (?:announced|confirmed)|H[1-2]\s+20\d{2})",
        value,
        re.I,
    ))


def _is_calendar_kind_line(value: str) -> bool:
    return "".join(_compact(value).split()).casefold() in {
        "event", "deadline", "launch", "publication", "watch", "webinar",
    }


def _calendar_row_starts(lines: list[str]) -> list[int]:
    starts = []
    for index, line in enumerate(lines):
        if not _is_calendar_date_line(line):
            continue
        next_line = next((candidate for candidate in lines[index + 1:] if candidate.strip()), "")
        if _is_calendar_kind_line(next_line):
            starts.append(index)
    return starts


def _calendar_section_start(page: dict[str, Any], starts: list[int]) -> int | None:
    if not starts:
        return None
    lines = page["text"].splitlines()
    candidates = [
        index for index, line in enumerate(lines)
        if index > starts[0] and re.search(r"\bPage\s+\d+\s+of\s+\d+\b", line, re.I)
    ]
    for fragment in page.get("_text_fragments", []):
        if fragment.get("font_size", 0) < 14 or "bold" not in fragment.get("font_name", "").casefold():
            continue
        text = _compact(fragment.get("text", "")).casefold()
        if not text:
            continue
        candidates.extend(
            index for index, line in enumerate(lines)
            if index > starts[0] and text in _compact(line).casefold()
        )
    return min(candidates) if candidates else None


def _link_overlaps_title(link: dict[str, Any], title: str, fragments: list[dict[str, Any]]) -> bool:
    rect = link.get("rect", [])
    normalized_title = _compact(title).casefold()
    if len(rect) != 4 or not normalized_title:
        return False
    x0, y0, x1, y1 = rect
    for fragment in fragments:
        text = _compact(fragment["text"]).casefold()
        if not text or not (
            text == normalized_title or text in normalized_title or normalized_title in text
        ):
            continue
        if (x0 - 2 <= fragment["right"] and fragment["x"] <= x1 + 2
                and y0 - 3 <= fragment["y"] <= y1 + 3):
            return True
    return False


def _extract_calendar_items(document: dict[str, Any]) -> list[dict[str, Any]]:
    items = []
    for page in _calendar_pages(document["pages"]):
        lines = page["text"].splitlines()
        starts = _calendar_row_starts(lines)
        section_start = _calendar_section_start(page, starts)
        if section_start is not None:
            starts = [start for start in starts if start < section_start]
        rows = []
        for ordinal, start in enumerate(starts, 1):
            end = starts[ordinal] if ordinal < len(starts) else section_start or len(lines)
            row = [line.strip() for line in lines[start:end] if line.strip()]
            if len(row) >= 3 and _is_calendar_kind_line(row[1]):
                offsets = page["text"].splitlines(keepends=True)
                rows.append({"ordinal": ordinal, "row": row, "links": [],
                    "source_region": {"char_start": len("".join(offsets[:start])),
                        "char_end": len("".join(offsets[:end]))}})

        fragments = page.get("_text_fragments", [])
        for link in page["links"]:
            if "_text_fragments" in page and len(link.get("rect", [])) == 4:
                line = _link_anchor_line(page, link)
                offset = len("".join(page["text"].splitlines(keepends=True)[:line])) if line is not None else None
                matches = [entry for entry in rows if offset is not None
                    and entry["source_region"]["char_start"] <= offset < entry["source_region"]["char_end"]]
                if len(matches) == 1:
                    matches[0]["links"].append(link)
                continue
            anchor = _compact(link["anchor_text"]).casefold()
            matches = [
                entry for entry in rows
                if anchor and anchor in _compact("\n".join(entry["row"])).casefold()
            ]
            if matches:
                for entry in matches:
                    entry["links"].append(link)
                continue
            matches = [entry for entry in rows if _link_overlaps_title(link, entry["row"][2], fragments)]
            if len(matches) == 1:
                matches[0]["links"].append(link)

        for entry in rows:
            ordinal, row = entry["ordinal"], entry["row"]
            raw_date = row[0]
            raw_kind = row[1]
            kind = "".join(_compact(raw_kind).split()).casefold()
            row_text = "\n".join(row)
            page_links = entry["links"]
            linked_title = max((link["anchor_text"] for link in page_links), key=len, default=None)
            title = linked_title or row[2]
            date_fields = _parse_calendar_date(raw_date)
            source_urls = list(dict.fromkeys(link["url"] for link in page_links))
            explicit_location = _explicit_calendar_location(row_text)
            explicit_online_url = _explicit_calendar_online_url(row_text)
            identity_urls = sorted({canonical_url(url) or url for url in source_urls})
            item_hash = _sha256(f"{document['source']['sha256']}\n{page['page']}\n{ordinal}\n{row_text}")
            summary = "\n".join(row[2:]).strip()
            identity_title = _compact(linked_title or " ".join(row[2:5])).casefold()
            if identity_urls:
                # ponytail: title disambiguates reused links; use source event IDs if PDFs expose them.
                event_identity = "\n".join((kind, identity_title, *identity_urls))
            else:
                event_identity = "\n".join((
                    kind, date_fields["start_date"] or raw_date.casefold(),
                    date_fields["end_date"] or "", identity_title,
                ))
            items.append({
                "event_id": f"event-{_sha256(event_identity)[:24]}",
                "occurrence_id": f"pdf-event-occurrence-{item_hash[:24]}",
                "name": title,
                "kind": kind,
                "raw_kind": raw_kind,
                "raw_date": raw_date,
                **date_fields,
                "date_evidence": raw_date,
                "summary": summary,
                "summary_basis": "verbatim_pdf_row",
                "summary_sha256": _sha256(summary),
                "raw_text": row_text,
                "page": page["page"],
                "source_urls": source_urls,
                "location": explicit_location,
                "online_url": explicit_online_url,
                "source_links": [{"url": link["url"], "rect": link.get("rect", [])} for link in page_links],
                "source_document_sha256": document["source"]["sha256"],
                "content_sha256": _sha256(row_text),
                "page_sha256": _sha256(page["text"]),
                "source_region": entry["source_region"],
            })
    return items


@lru_cache(maxsize=2)
def _calendar_table_rows(raw_pdf: bytes, pages: tuple[int, ...]) -> tuple[dict[str, Any], ...]:
    """Read column geometry; line-order extraction mixes the four calendar cells."""
    import pdfplumber

    rows = []
    with pdfplumber.open(BytesIO(raw_pdf)) as pdf:
        for number in pages:
            page = pdf.pages[number - 1]
            page_rows = []
            for table in page.find_tables():
                columns = None
                for row, values in zip(table.rows, table.extract()):
                    if [_compact(v) for v in values if v] == ["DATE(S)", "EVENT", "HOST", "RELEVANCE"]:
                        columns = [cell for cell, value in zip(row.cells, values) if value]
                        continue
                    if columns is None:
                        continue
                    top, bottom = row.bbox[1], row.bbox[3]
                    raw_cells = [page.crop((cell[0] + 1, top + .3, cell[2] - .3, bottom - .3))
                        .extract_text(x_tolerance=2, y_tolerance=2) or "" for cell in columns]
                    cells = [_compact(value) for value in raw_cells]
                    match = re.fullmatch(r"(.+?)\s+(EVENT|DEADLINE|LAUNCH|PUBLICATION|WATCH|WEBINAR)", cells[0], re.I)
                    if match is None:
                        continue
                    urls = list(dict.fromkeys(link["uri"] for link in page.hyperlinks
                        if link.get("uri", "").startswith(("https://", "http://"))
                        and link["top"] < bottom and link["bottom"] > top
                        and link["x0"] < columns[1][2] and link["x1"] > columns[1][0]))
                    page_rows.append({"page": number, "raw_date": match[1], "kind": match[2].lower(),
                        "name": _calendar_event_title(raw_cells[1], cells[1]),
                        "publisher": cells[2], "relevance": cells[3],
                        "location": _explicit_calendar_location(raw_cells[1], multiline=True),
                        "online_url": _explicit_calendar_online_url(raw_cells[1], multiline=True),
                        "source_urls": urls})
            # Borderless tables use one thin separator per cell. Group those
            # separators by y, then read each row inside the inferred columns.
            separators = {}
            for rect in getattr(page, "rects", []):
                if rect["height"] <= 2 and rect["width"] >= 35:
                    separators.setdefault(round(rect["top"], 1), []).append(rect)
            levels = sorted(y for y, rects in separators.items() if len(rects) >= 3)
            if len(levels) < 2:
                rows.extend(page_rows)
                continue
            segments = sorted((rect["x0"], rect["x1"]) for y in levels for rect in separators[y])
            columns = []
            for left, right in segments:
                if columns and abs(columns[-1][0] - left) <= 1 and abs(columns[-1][1] - right) <= 1:
                    columns[-1] = ((columns[-1][0] + left) / 2, (columns[-1][1] + right) / 2)
                else:
                    columns.append((left, right))
            if len(columns) != 4:
                rows.extend(page_rows)
                continue
            geometry_rows = []
            words = page.extract_words(x_tolerance=2, y_tolerance=2)
            for ordinal, (top, bottom) in enumerate(zip(levels, levels[1:]), 1):
                if bottom - top <= 2:
                    continue
                raw_cells = []
                for left, right in columns:
                    cell_words = [word for word in words if left + .2 < (word["x0"] + word["x1"]) / 2 < right - .2
                        and top + 1 < (word["top"] + word["bottom"]) / 2 < bottom - 1]
                    lines = {}
                    for word in cell_words:
                        lines.setdefault(round(word["top"] / 2) * 2, []).append(word)
                    raw_cells.append("\n".join(" ".join(word["text"] for word in sorted(line, key=lambda value: value["x0"]))
                        for _, line in sorted(lines.items())))
                cells = [_compact(value) for value in raw_cells]
                match = re.fullmatch(r"(.+?)\s+(EVENT|DEADLINE|LAUNCH|PUBLICATION|WATCH|WEBINAR)", cells[0], re.I)
                if match is None:
                    continue
                urls = list(dict.fromkeys(link["uri"] for link in page.hyperlinks
                    if link.get("uri", "").startswith(("https://", "http://"))
                    and link["top"] < bottom and link["bottom"] > top
                    and link["x0"] < columns[1][1] and link["x1"] > columns[1][0]))
                geometry_rows.append({"page": number, "ordinal": ordinal, "raw_date": match[1], "kind": match[2].lower(),
                    "name": _calendar_event_title(raw_cells[1], cells[1]),
                    "publisher": cells[2], "relevance": cells[3], "raw_cells": raw_cells,
                    "bbox": [columns[0][0], top, columns[-1][1], bottom],
                    "location": _explicit_calendar_location(raw_cells[1], multiline=True),
                    "online_url": _explicit_calendar_online_url(raw_cells[1], multiline=True),
                    "source_urls": urls})
            rows.extend(geometry_rows if len(geometry_rows) > len(page_rows) else page_rows)
    return tuple(rows)


def _calendar_geometry_items(document: dict[str, Any], rows: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    items = []
    for row in rows:
        if not row.get("bbox"):
            continue
        page = document["pages"][row["page"] - 1]
        x0, top, x1, bottom = row["bbox"]
        page_height = page["page_rect"][3]
        fragments = [fragment for fragment in page.get("_text_fragments", [])
            if x0 <= fragment["x"] <= x1 and top <= page_height - fragment["y"] <= bottom]
        offsets = [fragment[key] for fragment in fragments for key in ("source_char_start", "source_char_end")
            if isinstance(fragment.get(key), int)]
        if not offsets:
            continue
        raw_cells = row["raw_cells"]
        raw_date, raw_kind = row["raw_date"], row["kind"]
        date_fields = _parse_calendar_date(raw_date)
        row_text = "\n".join(value.strip() for value in raw_cells if value.strip())
        summary = "\n".join(value.strip() for value in raw_cells[1:] if value.strip())
        item_hash = _sha256(f"{document['source']['sha256']}\n{row['page']}\n{row['ordinal']}\n{row_text}")
        identity_title = _compact(row["name"]).casefold()
        identity_urls = sorted({canonical_url(url) or url for url in row["source_urls"]})
        event_identity = ("\n".join((raw_kind, identity_title, *identity_urls)) if identity_urls else
            "\n".join((raw_kind, date_fields["start_date"] or raw_date.casefold(),
                date_fields["end_date"] or "", identity_title)))
        source_links = [link for link in page["links"] if len(link.get("rect", [])) == 4
            and link["rect"][0] < x1 and link["rect"][2] > x0
            and link["rect"][1] <= page_height - top and link["rect"][3] >= page_height - bottom]
        source_region = {"char_start": min(offsets), "char_end": max(offsets), "bbox": row["bbox"]}
        items.append({
            "event_id": f"event-{_sha256(event_identity)[:24]}",
            "occurrence_id": f"pdf-event-occurrence-{item_hash[:24]}",
            "name": row["name"], "kind": raw_kind, "raw_kind": raw_kind, "raw_date": raw_date,
            **date_fields, "date_evidence": raw_date, "summary": summary,
            "summary_basis": "verbatim_pdf_row", "summary_sha256": _sha256(summary),
            "raw_text": row_text, "page": row["page"], "source_urls": row["source_urls"],
            "location": row["location"], "online_url": row["online_url"],
            "publisher": row["publisher"], "relevance": row["relevance"],
            "source_links": [{"url": link["url"], "rect": link["rect"]} for link in source_links],
            "source_document_sha256": document["source"]["sha256"], "content_sha256": _sha256(row_text),
            "page_sha256": _sha256(page["text"]), "source_region": source_region,
        })
    return items


def _calendar_fragment(page, words, columns, top, bottom):
    raw_cells = []
    for left, right in columns:
        lines = {}
        for word in words:
            if (left < (word["x0"] + word["x1"]) / 2 < right
                    and top < (word["top"] + word["bottom"]) / 2 < bottom):
                lines.setdefault(round(word["top"] / 2) * 2, []).append(word)
        raw_cells.append("\n".join(" ".join(word["text"] for word in sorted(line, key=lambda word: word["x0"]))
            for _, line in sorted(lines.items())))
    if not any(raw_cells):
        return None
    left, right = columns[0][0], columns[-1][1]
    height = page["page_rect"][3]
    offsets = [fragment[key] for fragment in page["_text_fragments"]
        if left - 1 <= fragment["x"] <= right + 1 and top <= height - fragment["y"] <= bottom
        for key in ("source_char_start", "source_char_end") if key in fragment]
    if not offsets:
        raise ValueError(f"cannot bind calendar cells to PDF text on page {page['page']}")
    start, end = min(offsets), max(offsets)
    links = [link for link in page["native_links"] if len(link["rect"]) == 4
        and left <= (link["rect"][0] + link["rect"][2]) / 2 <= right
        and top < height - (link["rect"][1] + link["rect"][3]) / 2 < bottom]
    raw_text = page["text"][start:end]
    return {"page": page["page"], "page_sha256": page["content_sha256"],
        "bbox": [left, top, right, bottom], "char_start": start, "char_end": end,
        "raw_text": raw_text, "text_sha256": _sha256(raw_text), "raw_cells": raw_cells,
        "native_links": links}


def _continued_calendar_items(document, raw_pdf):
    """Read the IAA Key Dates layout across page breaks, retaining the original observations."""
    import pdfplumber

    starts = [page["page"] for page in _calendar_pages(document["pages"])
        if re.search(r"(?mi)^\s*Key Dates\s*$", page["text"])]
    if len(starts) != 1:
        raise ValueError("calendar continuation requires one Key Dates heading")
    first = starts[0]
    rows, reference = [], None
    open_tail = False
    with pdfplumber.open(BytesIO(raw_pdf)) as pdf:
        for page, layout in zip(document["pages"][first - 1:], pdf.pages[first - 1:]):
            separators = {}
            for rect in layout.rects:
                if rect["height"] <= 2 and rect["width"] >= 35:
                    separators.setdefault(round(rect["top"], 1), []).append((rect["x0"], rect["x1"]))
            rules = {y: sorted(edges) for y, edges in sorted(separators.items()) if len(edges) == 4}
            height = page["page_rect"][3]
            words = layout.extract_words(x_tolerance=2, y_tolerance=2)
            if reference is None:
                anchors = [word for word in words if word["text"] == "DATE(S)"]
                header = sorted((word for word in words if len(anchors) == 1
                    and abs(word["top"] - anchors[0]["top"]) <= 2), key=lambda word: word["x0"])
                if [word["text"] for word in header] != ["DATE(S)", "EVENT", "HOST", "RELEVANCE"]:
                    raise ValueError("Key Dates heading has no four-column header")
                start = next((y for y in rules if max(word["bottom"] for word in header) < y), None)
                if start is None:
                    raise ValueError("Key Dates heading has no four-column separator")
                reference = rules[start]
                if any(not left < (word["x0"] + word["x1"]) / 2 < right
                    for word, (left, right) in zip(header, reference)):
                    raise ValueError("Key Dates header does not match its column separators")
            else:
                banner = words[:4]
                banner_bottom = (banner[0]["bottom"] if [word["text"] for word in banner]
                    == ["INTERNAL", "—", "IAA", "CLIMATE"] else 0)
                start = max((height - f["y"] for f in page["_text_fragments"]
                    if f["text"].startswith("INTERNAL — IAA CLIMATE")), default=banner_bottom)
            end = min((height - f["y"] - f["font_size"] for f in page["_text_fragments"]
                if f["text"].startswith("IAA CSC Climate Risk Intelligence Report")), default=height)
            levels = [y for y, edges in rules.items() if start < y < end and all(
                abs(a - b) <= 1 for actual, expected in zip(edges, reference) for a, b in zip(actual, expected))]
            if not levels and page["page"] != first:
                if open_tail:
                    raise ValueError("Key Dates continuation ended without a closing separator")
                break
            for top, bottom in zip([start, *levels], [*levels, end]):
                fragment = _calendar_fragment(page, words, reference, top, bottom)
                if fragment is None:
                    open_tail = False
                    continue
                date_cell, title, _, _ = fragment["raw_cells"]
                date_line = date_cell.split("\n", 1)[0]
                if title and (_is_calendar_date_line(date_line) or re.search(r"\b20\d{2}\b", _compact(date_cell))):
                    rows.append([fragment])
                elif top == start and page["page"] != first and open_tail:
                    rows[-1].append(fragment)
                else:
                    raise ValueError(f"unbound Key Dates calendar fragment on page {page['page']}")
                open_tail = bottom == end
    if not rows or open_tail:
        raise ValueError("Key Dates calendar has no closed four-column table")

    items = []
    original = {item["occurrence_id"]: item for item in document["calendar_items"]}
    document_sha = document["source"]["sha256"]
    for fragments in rows:
        cells = ["\n".join(value for value in parts if value) for parts in zip(*(part["raw_cells"] for part in fragments))]
        date_lines = cells[0].splitlines()
        if len(date_lines) < 2 or not _is_calendar_kind_line(date_lines[-1]):
            raise ValueError(f"Key Dates calendar row has no kind on page {fragments[0]['page']}")
        raw_kind = date_lines[-1]
        kind = "".join(raw_kind.split()).lower()
        raw_date = _compact(" ".join(date_lines[:-1]))
        title = _calendar_event_title(cells[1], _compact(cells[1]))
        first_fragment = fragments[0]
        page_number = first_fragment["page"]
        previous = [item for item in original.values() if item["page"] == page_number
            and (item["raw_date"], item["kind"], item["name"]) == (raw_date, kind, title)]
        if len(previous) == 1:
            items.append(original.pop(previous[0]["occurrence_id"]))
            continue
        if previous:
            raise ValueError("Key Dates calendar rows do not uniquely match legacy observations")
        source_links = [link for part in fragments for link in part["native_links"]]
        source_urls = list(dict.fromkeys(link["url"] for link in source_links
            if link["url"].startswith(("https://", "http://"))
            and reference[1][0] - 1 <= link["rect"][0] < reference[1][1]))
        raw_text = "\n".join(value for value in cells if value)
        summary = "\n".join(value for value in cells[1:] if value)
        row_hash = _coverage_id("", [document_sha, page_number, first_fragment["bbox"], raw_text])
        date_text = re.sub(r"\s*\([^()]*\)$", "", raw_date)
        date_text = re.sub(r"^(?:early(?:-mid)?|mid|late)[ -](?=[A-Za-z])", "", date_text, flags=re.I)
        date_text = re.sub(r'^"?end of (20\d{2})"?$', r"\1", date_text, flags=re.I)
        items.append({"event_id": f"event-{row_hash[:24]}", "occurrence_id": f"pdf-event-occurrence-{row_hash[:24]}",
            "name": title, "kind": kind, "raw_kind": raw_kind, "raw_date": raw_date,
            **_parse_calendar_date(date_text), "date_evidence": raw_date, "summary": summary,
            "summary_basis": "verbatim_pdf_row", "summary_sha256": _sha256(summary),
            "raw_text": raw_text, "page": page_number, "source_urls": source_urls,
            "location": _explicit_calendar_location(cells[1], multiline=True),
            "online_url": _explicit_calendar_online_url(cells[1], multiline=True),
            "publisher": _compact(cells[2]), "relevance": _compact(cells[3]), "source_links": source_links,
            "source_document_sha256": document_sha, "content_sha256": _sha256(raw_text),
            "page_sha256": first_fragment["page_sha256"], "calendar_fragments": fragments,
            "source_region": {key: first_fragment[key] for key in ("char_start", "char_end", "bbox")}})
    if original:
        raise ValueError("Key Dates calendar continuation could not preserve all legacy observations")
    return items


def recover_calendar_fields(raw_pdf: bytes, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recover cells for existing and new imports, preserving stored observations."""
    if not any(item.get("raw_text") for item in items):
        return items
    digest = _sha256(raw_pdf)
    if any(item["source_document_sha256"] != digest for item in items):
        raise ValueError("calendar PDF bytes do not match the source document")
    pages = tuple(sorted({item["page"] for item in items if item.get("raw_text") and not item.get("calendar_fragments")}))
    if not pages:
        return items
    normalize = lambda value: re.sub(r"[^\w]", "", value.casefold())
    rows = _calendar_table_rows(raw_pdf, pages)
    result = []
    for item in items:
        if item.get("calendar_fragments"):
            result.append(item)
            continue
        text = normalize(item.get("raw_text") or "")
        matches = [row for row in rows if row["page"] == item["page"]
            and row["kind"] == item["kind"] and normalize(row["raw_date"]) == normalize(item["raw_date"])
            and all(normalize(row[key]) in text for key in ("name", "publisher", "relevance"))]
        if len(matches) > 1:
            # Legacy raw text preserves the event cell, including labeled fields.
            # Use that bounded cell evidence to disambiguate otherwise identical rows;
            # if it cannot identify exactly one row, leave the item untouched.
            matches = [row for row in matches if any(
                normalize(value) in text
                for value in (row["location"], row["online_url"])
                if value
            ) and all(
                normalize(value) in text
                for value in (row["location"], row["online_url"])
                if value
            )]
        if len(matches) == 1:
            row = matches[0]
            item = dict(item, name=row["name"], publisher=row["publisher"], relevance=row["relevance"],
                source_urls=row["source_urls"] or item["source_urls"],
                calendar_field_basis="pdf_table_cells")
            item["location"] = row["location"]
            item["online_url"] = row["online_url"]
        result.append(item)
    return result


def _calendar_event_title(value: str, fallback: str) -> str:
    """Keep event-title lines while excluding explicitly labeled cell fields."""
    lines = value.splitlines()
    field_line = re.compile(
        r"\s*(?:location|venue|address|online|meeting|registration)\s*(?:link|url)?\s*:", re.I
    )
    first_field = next((index for index, line in enumerate(lines) if field_line.match(line)), None)
    if first_field is None:
        return fallback
    title = _compact(" ".join(lines[:first_field]))
    return title or fallback


def _explicit_calendar_location(value: str, *, multiline: bool = False) -> str | None:
    lines = value.splitlines()
    for index, line in enumerate(lines):
        match = re.fullmatch(r"\s*(?:location|venue|address)\s*:\s*(.*?)\s*", line, re.I)
        if match:
            first = match.group(1).strip()
            if not first and not multiline:
                return None
            continuation = []
            if multiline:
                for next_line in lines[index + 1:]:
                    if not next_line.strip():
                        if continuation:
                            break
                        continue
                    if re.match(
                        r"\s*(?:location|venue|address|online|meeting|registration)\s*(?:link|url)?\s*:",
                        next_line, re.I,
                    ):
                        break
                    continuation.append(next_line.strip())
            location = "\n".join([part for part in (first, *continuation) if part])
            return location or None
    for line in lines:
        match = re.fullmatch(r"\s*(online|virtual|hybrid)(?:\s+(?:meeting|event))?\s*", line, re.I)
        if match:
            return match.group(1).strip()
    return None


def _explicit_calendar_online_url(value: str, *, multiline: bool = False) -> str | None:
    lines = value.splitlines()
    label = re.compile(r"\s*(?:online|meeting|registration)\s*(?:link|url)\s*:\s*(.*?)\s*$", re.I)
    next_field = re.compile(
        r"\s*(?:location|venue|address|online|meeting|registration)\s*(?:link|url)?\s*:", re.I
    )
    for index, line in enumerate(lines):
        match = label.fullmatch(line)
        if not match:
            continue
        parts = [match.group(1).strip()] if match.group(1).strip() else []
        if multiline:
            for next_line in lines[index + 1:]:
                if not next_line.strip():
                    if parts:
                        break
                    continue
                if next_field.match(next_line):
                    break
                parts.append(next_line.strip())
        candidate = "".join("".join(parts).split())
        url = re.match(r"https?://\S+", candidate)
        if url:
            return url.group(0).rstrip(".,)")
    return None


def _read_pdf(path: Path, *, raw_pdf: bytes | None = None, calendar_continuations: bool = False) -> dict[str, Any]:
    if raw_pdf is None and (path.suffix.casefold() != ".pdf" or not path.is_file()):
        raise ValueError(f"input is not a PDF file: {path}")
    raw = path.read_bytes() if raw_pdf is None else raw_pdf
    if len(raw) > MAX_PDF_BYTES:
        raise ValueError(f"PDF exceeds the {MAX_PDF_BYTES}-byte limit: {path.name}")
    if not raw.startswith(b"%PDF-"):
        raise ValueError(f"PDF signature is invalid: {path.name}")
    reader = PdfReader(BytesIO(raw))
    if reader.is_encrypted:
        raise ValueError(f"encrypted PDF is unsupported: {path.name}")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"PDF exceeds the {MAX_PDF_PAGES}-page limit: {path.name}")
    pages = []
    for page_number, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        if len(text) > 1_000_000:
            raise ValueError(f"extracted page exceeds the text limit: {path.name} page {page_number}")
        fragments = _extract_text_fragments(page)
        pages.append({
            "page": page_number,
            "text": text,
            "content_sha256": _sha256(text),
            "native_links": _extract_links(page, page_number, fragments),
            "page_rect": [float(value) for value in page.mediabox],
            "links": _group_page_links(_extract_links(page, page_number, fragments)),
            "_text_fragments": fragments,
        })
    if not any(page["text"].strip() for page in pages):
        raise ValueError(f"PDF contains no extractable text: {path.name}")
    metadata = _report_metadata(pages[0]["text"])
    pdf_metadata = reader.metadata
    source_path = str(path.resolve())
    full_text = "\n\f\n".join(page["text"] for page in pages)
    executive_summary = _executive_summary(pages)
    document = {
        "source": {
            "path": source_path,
            "filename": path.name,
            "source_observations": [{"path": source_path, "filename": path.name}],
            "media_type": "application/pdf",
            "size_bytes": len(raw),
            "sha256": _sha256(raw),
            "pdf_metadata": {str(key): str(value) for key, value in (pdf_metadata or {}).items()},
            "pdf_created_at": _pdf_timestamp(getattr(pdf_metadata, "creation_date", None)),
            "pdf_modified_at": _pdf_timestamp(getattr(pdf_metadata, "modification_date", None)),
            "original_pdf_base64": base64.b64encode(raw).decode("ascii"),
        },
        **metadata,
        "page_count": len(pages),
        "extracted_text_sha256": _sha256(full_text),
        "executive_summary": executive_summary,
        "executive_summary_sha256": _sha256(executive_summary) if executive_summary else None,
        "pages": pages,
    }
    line_items = _extract_calendar_items(document)
    calendar_page_numbers = tuple(page["page"] for page in _calendar_pages(pages))
    geometry_items = _calendar_geometry_items(document, _calendar_table_rows(raw, calendar_page_numbers))
    if geometry_items:
        line_items = recover_calendar_fields(raw, line_items)
        geometry_anchors = {}
        for item in geometry_items:
            page = document["pages"][item["page"] - 1]
            x0, top, x1, bottom = item["source_region"]["bbox"]
            height = page["page_rect"][3]
            geometry_anchors.setdefault(item["page"], []).extend(
                (fragment["source_char_start"], fragment["source_char_end"])
                for fragment in page.get("_text_fragments", [])
                if isinstance(fragment.get("source_char_start"), int)
                and isinstance(fragment.get("source_char_end"), int)
                and x0 - 1 <= fragment["x"] <= x1 + 1
                and top - 1 <= height - fragment["y"] <= bottom + 1
            )

        def is_geometry_row(item: dict[str, Any]) -> bool:
            page = document["pages"][item["page"] - 1]
            region = item["source_region"]
            start, end = region["char_start"], region["char_end"]
            anchor = next((offset for offset in range(start, min(end, len(page["text"])))
                if not page["text"][offset].isspace()), None)
            return anchor is not None and any(fragment_start <= anchor < fragment_end
                for fragment_start, fragment_end in geometry_anchors.get(item["page"], []))

        document["calendar_items"] = sorted([*geometry_items,
            *(item for item in line_items if not is_geometry_row(item))],
            key=lambda item: (item["page"], item.get("source_region", {}).get("char_start", 0)))
    else:
        document["calendar_items"] = recover_calendar_fields(raw, line_items)
    if calendar_continuations:
        document["calendar_items"] = _continued_calendar_items(document, raw)
    return document


def report_update_fields(occurrence: dict[str, Any], document: dict[str, Any]) -> dict[str, Any] | None:
    """Read an explicitly dated report item, excluding calendar/website links."""
    summary, anchor = occurrence.get("summary") or "", occurrence.get("anchor_text") or ""
    marker = re.search(r"\n(IN WINDOW[^\n]+)\n", summary, re.I)
    if marker is None or re.fullmatch(r"(?:www\.)?[a-z0-9.-]+\.[a-z]+(?:/[^ ]*)?", anchor, re.I):
        return None
    normalize = lambda value: re.sub(r"[^\w]", "", value.casefold())
    head = summary[:marker.start()]
    page = next((page for page in document.get("pages", []) if page["page"] == occurrence["page"]), None)
    if page is None:
        return None
    titles = [link["anchor_text"] for link in page["links"]
        if canonical_url(link["url"]) == canonical_url(occurrence["raw_url"])
        and len(link["anchor_text"]) > 20 and normalize(link["anchor_text"]) in normalize(head)]
    title = _compact(max(titles, key=len) if titles else head)
    publisher = None
    for prior in document.get("pages", []):
        if prior["page"] > page["page"]:
            break
        lines = prior["text"].splitlines()
        if prior["page"] == page["page"]:
            stop = _find_anchor_line(lines, title)
            if stop is not None:
                lines = lines[:stop]
        for index, line in enumerate(lines):
            if index and line.startswith("Website:"):
                publisher = _compact(lines[index - 1])
    tail = summary[marker.end():]
    source = re.search(r"(?:📎\s*)?Source:\s*(.+)", tail)
    source_label = _compact(source[1]) if source else ""
    if source:
        tail = tail[:source.start()]
    badges = _compact(marker[1])[len("IN WINDOW "):]
    date_label = _compact(occurrence.get("publication_date_evidence") or "")
    if date_label and badges.casefold().startswith(date_label.casefold()):
        badges = badges[len(date_label):].strip()
    return {"title": title, "publisher": publisher, "topic": badges or "Update",
        "summary": tail.strip(), "source_label": source_label}


def _article_records(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for document in documents:
        occurrence_ordinals: dict[tuple[str, int], int] = {}
        calendar_links = {
            (event["page"], canonical_url(link["url"]), tuple(link.get("rect", [])))
            for event in document["calendar_items"] if "calendar_fragments" not in event
            for link in event.get("source_links", [])
        }
        anchor_ordinals: dict[tuple[int, str], int] = {}
        for page in document["pages"]:
            for link in page["links"]:
                parsed = urlsplit(link["url"])
                if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc:
                    continue
                canonical = canonical_url(link["url"])
                if not canonical:
                    continue
                # Calendar hyperlinks belong to the calendar observation. The same
                # URL in a non-calendar paragraph remains an article occurrence.
                if (page["page"], canonical, tuple(link.get("rect", []))) in calendar_links:
                    continue
                record = grouped.setdefault(canonical, {
                    "article_id": _stable_id("article", canonical),
                    "canonical_url": canonical,
                    "title": None,
                    "type_safe_classification": None,
                    "occurrences": [],
                })
                anchor_key = (page["page"], _compact(link["anchor_text"]).casefold())
                anchor_ordinals[anchor_key] = anchor_ordinals.get(anchor_key, 0) + 1
                if "_text_fragments" in page:
                    line = _link_anchor_line(page, link)
                    context, summary_basis = _record_context(page, link["anchor_text"] if line is not None else "", anchor_line=line)
                else:
                    context, summary_basis = _record_context(page, link["anchor_text"] or "", anchor_ordinals[anchor_key] - 1)
                publication_date_evidence, publication_date = _reported_publication_date(
                    context, link["anchor_text"]
                )
                occurrence_key = (canonical, page["page"])
                occurrence_ordinals[occurrence_key] = occurrence_ordinals.get(occurrence_key, 0) + 1
                occurrence_id = "pdf-article-occurrence-" + _sha256(
                    f"{document['source']['sha256']}\n{canonical}\n{page['page']}\n"
                    f"{occurrence_ordinals[occurrence_key]}\n{_sha256(context)}"
                )[:24]
                record["occurrences"].append({
                    "occurrence_id": occurrence_id,
                    "raw_url": link["url"],
                    "anchor_text": link["anchor_text"],
                    "page": page["page"],
                    "report_date": document.get("date_of_run"),
                    "reporting_period": document.get("reporting_period"),
                    "publication_date_evidence": publication_date_evidence,
                    "publication_date": publication_date,
                    "source_document_sha256": document["source"]["sha256"],
                    "source_document": document["source"]["filename"],
                    "summary": context,
                    "summary_basis": summary_basis,
                    "content_sha256": _sha256(context),
                    "page_sha256": page["content_sha256"],
                    "link_rects": link.get("rects", [link.get("rect", [])]),
                })
                title = link["anchor_text"]
                if title and (not record["title"] or len(title) > len(record["title"])):
                    record["title"] = title
    return [grouped[key] for key in sorted(grouped)]


def _typesafe_classify(records: list[dict[str, Any]]) -> dict[str, Any]:
    api_key = os.getenv("TYPESAFE_API_KEY", "").strip()
    if not api_key:
        return {"status": "not_configured", "classified": 0, "failed_batches": 0}
    if not records:
        return {"status": "complete", "classified": 0, "failed_batches": 0}
    try:
        from typesafe_sdk import Choice, TypeSafeClient
    except ImportError:
        return {"status": "unavailable", "classified": 0, "failed_batches": 1, "error": "sdk_missing"}

    classified = failed = 0
    try:
        with TypeSafeClient(api_key=api_key, timeout=20.0) as client:
            for start in range(0, len(records), TYPE_SAFE_BATCH_SIZE):
                batch = records[start:start + TYPE_SAFE_BATCH_SIZE]
                state = {"items": [
                    {
                        "index": index,
                        "url": item["canonical_url"],
                        "anchor_text": item["title"] or "",
                        "context": item["occurrences"][0]["summary"][:1200],
                    }
                    for index, item in enumerate(batch)
                ]}
                questions = {
                    f"item_{index}": Choice(
                        instructions=(
                            f"Classify items[{index}] using only its link title and nearby report text. "
                            "Use article for a specific publication, news story, paper, dataset, or research report; "
                            "event for a dated event, meeting, webinar, launch, deadline, or open call; "
                            "landing_page for a publisher homepage, archive, organization site, or portal; "
                            "other for any other link. This is a routing suggestion, not a factual claim."
                        ),
                        criteria=_CHOICES,
                    )
                    for index in range(len(batch))
                }
                try:
                    response = client.system_one(state, questions)
                    for index, item in enumerate(batch):
                        label = response.choices[f"item_{index}"].choice
                        item["type_safe_classification"] = {
                            "provider": "typesafe",
                            "label": label if label in _CHOICES else "other",
                        }
                        classified += 1
                except Exception as exc:
                    failed += 1
                    logging.getLogger(__name__).warning(
                        "TypeSafe PDF classification failed (%s); preserving unclassified records",
                        type(exc).__name__,
                    )
    except Exception as exc:
        failed += 1
        logging.getLogger(__name__).warning(
            "TypeSafe PDF classification unavailable (%s); preserving unclassified records",
            type(exc).__name__,
        )
    return {
        "status": "complete" if not failed else "partial",
        "classified": classified,
        "failed_batches": failed,
    }


def _input_pdfs(inputs: Iterable[str | Path]) -> list[Path]:
    found: dict[str, Path] = {}
    for value in inputs:
        path = Path(value).expanduser()
        paths = sorted(
            (item for item in path.iterdir() if item.suffix.casefold() == ".pdf"),
            key=lambda item: str(item).casefold(),
        ) if path.is_dir() else [path]
        for item in paths:
            resolved = item.resolve()
            if not resolved.is_file() or resolved.suffix.casefold() != ".pdf":
                raise ValueError(f"input is not a PDF file or directory: {item}")
            found.setdefault(str(resolved).casefold(), resolved)
    if not found:
        raise ValueError("no PDF files found")
    return list(found.values())


def _coverage_id(prefix: str, value: Any) -> str:
    return prefix + _sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def build_source_coverage(documents: list[dict[str, Any]], articles: list[dict[str, Any]], *,
    calendar_continuations: bool = False) -> list[dict[str, Any]]:
    """Partition every page's exact text; uncertain semantics stay visible for review.

    Text offsets and the actual page rectangle are source regions, not invented
    PDF annotations. Native link rectangles are retained separately, unchanged.
    """
    result = []
    for document in documents:
        sha = document["source"]["sha256"]
        calendar_items = document.get("calendar_items", [])
        legacy_calendar = [event for event in calendar_items if "calendar_fragments" not in event]
        bindings, entries, linked_title_offsets = [], [], {}
        unlocalized_native_links, localization_gaps = [], {}
        for page in document["pages"]:
            lines = page["text"].splitlines(keepends=True)
            starts = {0}
            starts.update(_large_bold_lines(page))
            for index, line in enumerate(lines):
                if re.match(r"\s*IN WINDOW\b", line, re.I) and index:
                    starts.add(index - 1)
                if line.strip().isdigit() or _compact(line).casefold() in _RECORD_MARKERS:
                    starts.add(index)
                    if index + 1 < len(lines):
                        starts.add(index + 1)
            # A title annotation can establish a candidate boundary; source/domain
            # anchors remain inside their material until a reviewer splits them.
            title_offsets = set()
            for link in page.get("links", []):
                anchor = _compact(link.get("anchor_text", ""))
                line = _link_anchor_line(page, link)
                if line is not None and anchor and not re.match(r"(?:Source:|https?://|www\.)", anchor, re.I):
                    starts.add(line)
                    end, title = line + 1, _compact(lines[line])
                    while len(title) < len(anchor) and end < len(lines):
                        title = _compact(title + " " + lines[end])
                        end += 1
                    if title.casefold() == anchor.casefold():
                        rect = link["rect"]
                        fragments = [item for item in page.get("_text_fragments", []) if len(rect) == 4
                            and rect[0] - 2 <= item["x"] <= rect[2] + 2 and rect[1] - 3 <= item["y"] <= rect[3] + 3]
                        right_edges = [_fragment_right(fragment) for fragment in fragments]
                        # The anchor extractor also returns a whole line for a
                        # clipped inline link; it is not a new material title.
                        if right_edges and max(right_edges) <= rect[2] + 2:
                            title_offsets.add(len("".join(lines[:line])))
            linked_title_offsets[page["page"]] = title_offsets
            for event in legacy_calendar:
                if event["page"] == page["page"]:
                    start = event.get("source_region", {}).get("char_start")
                    if start is not None:
                        starts.add(len(page["text"][:start].splitlines()))
            native_locations = []
            for index, link in enumerate(page.get("native_links", [])):
                annotation_index = link.get("annotation_index", index)
                located = dict(link, annotation_index=annotation_index,
                    source_occurrence_id=_coverage_id("pdf-native-link-", [sha, page["page"], annotation_index, link]))
                line = _link_anchor_line(page, link)
                native_locations.append((line, located))
                if line is None:
                    unlocalized_native_links.append(dict(located, disposition="gap", reason="Native link has no unique text region"))
            boundaries = sorted(starts | {len(lines)})
            spans = list(zip(boundaries, boundaries[1:])) or [(0, 0)]
            for first, end in spans:
                offset = len("".join(lines[:first]))
                raw_text = "".join(lines[first:end])
                native_links = []
                text_positions = []
                for fragment in page.get("_text_fragments", []):
                    if any(first <= line < end for line in _fragment_lines(page, fragment)):
                        # The visitor's coordinates are actual PDF text origins;
                        # its estimated glyph width is deliberately not evidence.
                        text_positions.append({key: fragment[key] for key in ("x", "y", "text", "font_size", "font_name")})
                for line, link in native_locations:
                    if line is not None and first <= line < end:
                        native_links.append(link)
                evidence = {"source_document_sha256": sha, "page": page["page"],
                    "page_sha256": page["content_sha256"], "page_rect": page.get("page_rect", []),
                    "char_start": offset, "char_end": offset + len(raw_text),
                    "raw_text": raw_text, "text_sha256": _sha256(raw_text),
                    "text_positions": text_positions, "native_links": native_links}
                binding_id = _coverage_id("pdf-binding-", evidence)
                binding = {"binding_id": binding_id, **evidence}
                bindings.append(binding)
                observations = [occurrence["occurrence_id"] for article in articles for occurrence in article["occurrences"]
                    if occurrence["source_document_sha256"] == sha and occurrence["page"] == page["page"]
                    and any(link["url"] == occurrence["raw_url"] and link["rect"] in occurrence.get("link_rects", [])
                        for link in native_links)]
                observations += [event["occurrence_id"] for event in legacy_calendar
                    if event["page"] == page["page"] and (
                        event.get("name") and _compact(event["name"]) in _compact(raw_text)
                        or event.get("raw_date") and _compact(event["raw_date"]) in _compact(raw_text))]
                entries.append({"entry_id": _coverage_id("pdf-entry-", [binding_id]),
                    "binding_ids": [binding_id], "observation_ids": sorted(set(observations)),
                    "disposition": "pending" if observations else "gap",
                    "reason": "Semantic coverage requires review" if observations else "No independently localized material; review, exclude or supplement",
                    "canonical_identity": None, "content_version_id": None,
                    "identity_status": "pending_g4", "revisions": []})
        observation_bindings = {}
        occurrences = [item for article in articles for item in article["occurrences"]
            if item["source_document_sha256"] == sha] + legacy_calendar
        for occurrence in occurrences:
            page = document["pages"][occurrence["page"] - 1]
            on_page = [item for item in bindings if item["page"] == occurrence["page"]]
            native = [item for item in on_page if any(link["url"] == occurrence.get("raw_url")
                and link["rect"] in occurrence.get("link_rects", []) for link in item["native_links"])]
            region = occurrence.get("source_region")
            if region is None:
                raw_links = [link for link in page.get("native_links", []) if link["url"] == occurrence.get("raw_url")
                    and link["rect"] in occurrence.get("link_rects", [])]
                if not raw_links or any(_link_anchor_line(page, link) is None for link in raw_links):
                    localization_gaps[occurrence["occurrence_id"]] = "Native article link has no unique source region"
            else:
                for link in unlocalized_native_links:
                    if link["page"] != occurrence["page"]:
                        continue
                    possible = _link_text_lines(page, link)
                    if not possible or any(region["char_start"] <= len("".join(page["text"].splitlines(keepends=True)[:line]))
                        < region["char_end"] for line in possible):
                        localization_gaps[occurrence["occurrence_id"]] = "Calendar source has an ambiguously located native link"
            if region is None:
                text = occurrence.get("summary", "")
                matches, start = [], page["text"].find(text) if text else -1
                while start >= 0:
                    matches.append((start, start + len(text)))
                    start = page["text"].find(text, start + 1)
                matching = [span for span in matches if any(item["char_start"] < span[1]
                    and item["char_end"] > span[0] for item in native)]
                start, end = (matching or matches or [(0, len(page["text"]))])[0]
                if native:
                    # Keep the original wide summary, but localize this native
                    # observation between independent linked-title boundaries.
                    titles = linked_title_offsets[occurrence["page"]]
                    first, last = min(item["char_start"] for item in native), max(item["char_start"] for item in native)
                    start = max(start, max((offset for offset in titles if offset <= first), default=start))
                    end = min(end, min((offset for offset in titles if offset > last), default=end))
            else:
                start, end = region["char_start"], region["char_end"]
            required = [item["binding_id"] for item in on_page
                if item["char_start"] < end and item["char_end"] > start or item in native]
            observation_bindings[occurrence["occurrence_id"]] = required
        for occurrence in calendar_items:
            if "calendar_fragments" not in occurrence:
                continue
            identity = occurrence["occurrence_id"]
            required = []
            for fragment in occurrence["calendar_fragments"]:
                page = document["pages"][fragment["page"] - 1]
                evidence = dict(fragment, source_document_sha256=sha, page_rect=page["page_rect"])
                binding_id = _coverage_id("pdf-binding-", evidence)
                bindings.append(dict(evidence, binding_id=binding_id))
                required.append(binding_id)
            observation_bindings[identity] = required
            entries.append({"entry_id": _coverage_id("pdf-entry-", required), "binding_ids": required,
                "observation_ids": [identity], "disposition": "pending", "reason": "Semantic coverage requires review",
                "canonical_identity": None, "content_version_id": None, "identity_status": "pending_g4", "revisions": []})
        result.append({"schema_version": PDF_COVERAGE_V2 if calendar_continuations else PDF_COVERAGE_V1,
            "source_document_sha256": sha,
            "bindings": bindings, "entries": entries, "observation_bindings": observation_bindings,
            "localization_gaps": localization_gaps, "unlocalized_native_links": unlocalized_native_links})
    return result


def reconcile_source_coverage(bundle: dict[str, Any], decisions: list[dict[str, Any]]) -> None:
    """Append source-bound judgments; one binding can describe several materials.

    Several bindings can also form one material (including across pages). These
    associations do not decide canonical Article/Dates identity or body versions.
    """
    coverage = {item["source_document_sha256"]: item for item in bundle["source_coverage"]}
    for decision in decisions:
        if not isinstance(decision, dict) or set(decision) - {
            "source_document_sha256", "entry_key", "binding_ids", "observation_ids", "disposition",
            "reason", "agent", "previous_revision_id", "reuse_revision_id", "supplement_text", "downstream",
        }:
            raise ValueError("unsupported PDF coverage decision fields")
        decision = dict(decision)
        source = coverage.get(decision.get("source_document_sha256"))
        if source is None:
            raise ValueError("coverage decision requires relocalization to this PDF source hash")
        bindings = {item["binding_id"]: item for item in source["bindings"]}
        ids = decision.get("binding_ids")
        if not isinstance(ids, list) or not ids or any(not isinstance(key, str) or key not in bindings for key in ids) or len(ids) != len(set(ids)):
            raise ValueError("coverage decision requires exact current source bindings")
        if any(not isinstance(decision.get(key), str) or not decision[key].strip() for key in ("entry_key", "reason", "agent")):
            raise ValueError("coverage decision requires entry_key, reason and agent")
        if decision.get("disposition") not in {"mapped", "excluded", "gap", "pending"}:
            raise ValueError("coverage decision has invalid disposition")
        if decision.get("downstream") not in {None, "G4", "G8"}:
            raise ValueError("unsupported coverage scope must be routed to G4 or G8")
        if decision.get("downstream") == "G8" and decision["disposition"] not in {"pending", "gap"}:
            raise ValueError("unsupported scope remains pending")
        known_observations = source["observation_bindings"]
        observation_ids = decision.get("observation_ids", [])
        if not isinstance(observation_ids, list) or any(not isinstance(key, str) or key not in known_observations for key in observation_ids):
            raise ValueError("coverage mapping references an unknown source observation")
        if any(key in source["localization_gaps"] for key in observation_ids):
            raise ValueError("coverage observation requires a unique native-link source region")
        if any(not set(known_observations[key]).issubset(ids) for key in observation_ids):
            raise ValueError("coverage mapping requires every original text/link binding of its observation")
        if "supplement_text" in decision and decision["supplement_text"] != "".join(bindings[key]["raw_text"] for key in ids):
            raise ValueError("supplement must retain the exact bound PDF text")
        if not observation_ids and "supplement_text" in decision and decision["disposition"] != "excluded":
            # No standalone supplement-candidate contract exists in this writer.
            decision.update(disposition="pending", downstream="G8")
        if decision["disposition"] == "mapped":
            if not observation_ids:
                raise ValueError("mapped coverage requires a real source-bound observation or candidate")
            covered = {key for identity in observation_ids for key in known_observations[identity]}
            if not set(ids).issubset(covered):
                raise ValueError("mapped coverage contains a region without a source-bound observation")
        entry_id = _coverage_id("pdf-entry-", [source["source_document_sha256"], decision["entry_key"]])
        entry = next((item for item in source["entries"] if item["entry_id"] == entry_id), None)
        revision = dict(decision, binding_ids=list(ids), observation_ids=sorted(set(observation_ids)),
            previous_revision_id=decision.get("previous_revision_id"), reuse_revision_id=decision.get("reuse_revision_id"),
            downstream=decision.get("downstream"))
        revision_id = _coverage_id("pdf-coverage-review-", revision)
        if entry and any(item["revision_id"] == revision_id for item in entry["revisions"]):
            continue
        previous = entry["revisions"][-1] if entry and entry["revisions"] else None
        if decision.get("previous_revision_id") != (previous["revision_id"] if previous else None):
            raise ValueError("coverage review changed; re-read the current source revision")
        if decision.get("reuse_revision_id"):
            reused = next((item for value in source["entries"] for item in value["revisions"]
                if item["revision_id"] == decision["reuse_revision_id"]), None)
            if reused is None or any(reused.get(key) != revision.get(key) for key in (
                "entry_key", "binding_ids", "observation_ids", "disposition", "supplement_text", "downstream",
            )):
                raise ValueError("only an explicitly referenced unchanged source judgment can be reused")
        if entry is None:
            entry = {"entry_id": entry_id, "canonical_identity": None, "content_version_id": None,
                "identity_status": "pending_g4", "revisions": []}
            source["entries"].append(entry)
        entry.update(binding_ids=list(ids), observation_ids=sorted(set(observation_ids)),
            disposition=decision["disposition"], reason=decision["reason"])
        entry["revisions"].append(dict(revision, revision_id=revision_id))


def source_coverage_status(coverage: list[dict[str, Any]]) -> dict[str, Any]:
    """G2 milestones are independent of downstream review/publication milestones."""
    entries, pending_bindings = [], []
    for source in coverage:
        reviewed = [entry for entry in source["entries"] if entry["revisions"]]
        claimed = {key for entry in reviewed for key in entry["binding_ids"]}
        entries.extend(reviewed)
        entries.extend(entry for entry in source["entries"] if not entry["revisions"] and not claimed.intersection(entry["binding_ids"]))
        pending_bindings.extend(item["binding_id"] for item in source["bindings"] if item["binding_id"] not in claimed)
    pending = [item["entry_id"] for item in entries if item["disposition"] in {"pending", "gap"}
        or item["disposition"] == "mapped" and not item["observation_ids"]]
    blocked = {key for item in entries if item["entry_id"] in pending for key in item["binding_ids"]}
    localization_gaps = {key: reason for source in coverage for key, reason in source.get("localization_gaps", {}).items()}
    unlocalized = [link["source_occurrence_id"] for source in coverage for link in source.get("unlocalized_native_links", [])]
    return {"source_complete": not pending_bindings and not pending and not localization_gaps and not unlocalized,
        "handoff_entry_ids": [item["entry_id"] for item in entries if item["disposition"] == "mapped"
            and item["observation_ids"] and not blocked.intersection(item["binding_ids"])
            and not any(key in localization_gaps for key in item["observation_ids"])],
        "pending_entry_ids": pending, "unreviewed_binding_ids": pending_bindings,
        "effective_entry_ids": [item["entry_id"] for item in entries],
        "localization_gaps": localization_gaps, "unlocalized_native_link_ids": unlocalized,
        "canonical_identity_status": "pending_g4", "registry_complete": False, "display_complete": False}


def import_pdf_reports(inputs: Iterable[str | Path], *, calendar_continuations: bool = False,
    edition6_action_source: Path | None = None) -> dict[str, Any]:
    """Build a normalized bundle while preserving each PDF's text and provenance."""
    calendar_continuations = calendar_continuations or edition6_action_source is not None
    documents = [_read_pdf(path, calendar_continuations=calendar_continuations) for path in _input_pdfs(inputs)]
    documents_by_sha: dict[str, dict[str, Any]] = {}
    for document in documents:
        source = document["source"]
        existing = documents_by_sha.setdefault(source["sha256"], document)
        if existing is not document:
            known_paths = {item["path"] for item in existing["source"]["source_observations"]}
            existing["source"]["source_observations"].extend(
                item for item in source["source_observations"] if item["path"] not in known_paths
            )
    documents = list(documents_by_sha.values())
    articles = _article_records(documents)
    source_coverage = build_source_coverage(documents, articles, calendar_continuations=calendar_continuations)
    for document in documents:
        for page in document["pages"]:
            page.pop("_text_fragments", None)
    typesafe = ({"status": "not_run", "classified": 0, "failed_batches": 0} if calendar_continuations
        else _typesafe_classify(articles))
    calendar_items = [item for document in documents for item in document["calendar_items"]]
    calendar_inputs = [{"canonical_url": next(iter(item["source_urls"]), ""),
                        "title": item.get("name"), "occurrences": [{"summary": item["raw_text"]}]}
                       for item in calendar_items]
    calendar_typesafe = dict(typesafe) if calendar_continuations else _typesafe_classify(calendar_inputs)
    for item, classified in zip(calendar_items, calendar_inputs):
        item["type_safe_classification"] = classified.get("type_safe_classification")
    bundle = {
        "schema_version": PDF_INTAKE_V2 if calendar_continuations else PDF_INTAKE_V1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "typesafe": typesafe,
        "calendar_typesafe": calendar_typesafe,
        "documents": documents,
        "articles": articles,
        "calendar_items": calendar_items,
        "source_coverage": source_coverage,
    }
    if edition6_action_source is not None:
        from .edition6_calendar_actions import recover_calendar_actions

        official_pdf = edition6_action_source.read_bytes()
        bundle.update(schema_version=PDF_INTAKE_V3,
            calendar_action_pdf_base64=base64.b64encode(official_pdf).decode("ascii"),
            calendar_action_items=recover_calendar_actions(calendar_items, official_pdf))
    return bundle


def _paths_alias(left: Path, right: Path) -> bool:
    left, right = left.expanduser(), right.expanduser()
    try:
        if left.exists() and right.exists() and left.samefile(right):
            return True
    except OSError:
        pass
    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def _validate_output_path(output: Path | None, inputs: list[Path], registry: Path | None) -> None:
    if output is None:
        return
    protected = [*inputs, *([registry] if registry is not None else [])]
    if any(_paths_alias(output, path) for path in protected):
        raise ValueError("--output must not overwrite input evidence or the Registry database")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Extract searchable report PDFs into a provenance-preserving JSON bundle.")
    parser.add_argument("--input", action="append", required=True, help="PDF file or directory of PDFs; may be repeated")
    parser.add_argument("--output", type=Path, help="Export the complete verifiable JSON bundle without requiring --apply")
    parser.add_argument("--coverage-decisions", type=Path, help="JSON list of source-bound coverage judgments")
    parser.add_argument("--coverage-history", type=Path, help="Previous exported bundle for append-only review continuation")
    parser.add_argument("--calendar-continuations", action="store_true",
        help="Recover additional Key Dates rows across IAA report pages with replayable fragment evidence")
    parser.add_argument("--edition6-action-source", type=Path,
        help="Add two separately reviewable Edition 6 actions from the exact archived UNFCCC decision PDF")
    parser.add_argument("--registry-db", type=Path, help="Existing Registry SQLite database")
    parser.add_argument("--backup-dir", type=Path, help="Directory for the pre-import Registry backup")
    parser.add_argument("--apply", action="store_true", help="Persist the bundle to the Registry after creating a backup")
    args = parser.parse_args(argv)
    if args.apply and not (args.registry_db and args.backup_dir):
        parser.error("--apply requires both --registry-db and --backup-dir")
    if not args.apply and (args.registry_db or args.backup_dir):
        parser.error("--registry-db and --backup-dir require --apply")
    try:
        input_paths = _input_pdfs(args.input)
        evidence_paths = (args.coverage_history, args.coverage_decisions, args.edition6_action_source)
        _validate_output_path(args.output, input_paths + [path for path in evidence_paths if path], args.registry_db)
        bundle = import_pdf_reports(input_paths, calendar_continuations=args.calendar_continuations,
            edition6_action_source=args.edition6_action_source)
        if args.coverage_history:
            history = json.loads(args.coverage_history.read_text(encoding="utf-8"))
            bundle["source_coverage"] = history["source_coverage"]
            from climate_registry.pdf_intake import validate_source_coverage
            validate_source_coverage(bundle)
        if args.coverage_decisions:
            reconcile_source_coverage(bundle, json.loads(args.coverage_decisions.read_text(encoding="utf-8")))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        registry_result = None
        if args.apply:
            from climate_registry.pdf_intake import persist_pdf_intake

            registry_result = persist_pdf_intake(args.registry_db, args.backup_dir, bundle)
    except Exception as exc:
        parser.exit(2, f"pdf intake failed ({type(exc).__name__}): {str(exc)[:300]}\n")
    print(json.dumps({
        "status": "complete" if args.apply else "dry_run",
        "output": str(args.output) if args.output else None,
        "documents": len(bundle["documents"]),
        "articles": len(bundle["articles"]),
        "calendar_items": len(bundle["calendar_items"]),
        **({"calendar_action_items": len(bundle["calendar_action_items"])} if args.edition6_action_source else {}),
        "typesafe": bundle["typesafe"],
        "registry": registry_result,
        "source_coverage": source_coverage_status(bundle["source_coverage"]),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
