from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections import Counter
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

try:
    from openai import OpenAI
except Exception:  # pragma: no cover - openai is optional for offline demo mode.
    OpenAI = None  # type: ignore[assignment]


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WIKI_DIR = REPO_ROOT / "wiki"
DEFAULT_SOURCE_DIR = REPO_ROOT / "sources"
MAX_HISTORY_CHARS = 6000
MAX_EVIDENCE_CHARS_BRIEF = 9000
MAX_EVIDENCE_CHARS_DETAILED = 18000
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9.+:/-]*|[\u4e00-\u9fff]+", re.IGNORECASE)
LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
URL_RE = re.compile(r"https?://[^\s)>\]]+")
REGISTRY_RUNTIME_PATH_RE = re.compile(r"(?:article|registry-source-observation)-[A-Za-z0-9_-]+\.md")
SOURCE_ITEM_RE = re.compile(r"^(?:→\s*)?\*\*(.+?)\*\*\s*$")
DAY_RANGE_RE = re.compile(r"(?:past|last|recent)\s+(\d{1,2})\s+(?:day|days)", re.IGNORECASE)
WEEK_RANGE_RE = re.compile(r"(?:past|last|recent)\s+(\d{1,2})\s+(?:week|weeks)", re.IGNORECASE)
MAX_ROLLING_WINDOW_DAYS = 366
ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
ISO_RANGE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})\b\s*(?:to|through|thru|until)\s*\b(\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
MONTH_NAME_RE = (
    r"january|february|march|april|may|june|july|august|september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)
MONTH_RANGE_RE = re.compile(
    rf"\b(?:from\s+|between\s+)?({MONTH_NAME_RE})\s+(\d{{1,2}})(?:,\s*(\d{{4}})|\s+(\d{{4}}))?"
    rf"\s*(?:to|through|thru|until|and)\s*"
    rf"({MONTH_NAME_RE})\s+(\d{{1,2}})(?:,\s*(\d{{4}})|\s+(\d{{4}}))?\b",
    re.IGNORECASE,
)
MONTH_YEAR_RE = re.compile(rf"\b({MONTH_NAME_RE})\s+(\d{{4}})\b", re.IGNORECASE)

STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "has",
    "how",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "to",
    "what",
    "with",
}

QUERY_ALIASES = {
    "secondary perils": "secondary perils severe convective storms wildfire flood nat cat losses",
    "nat cat": "natural catastrophe reinsurance catastrophe losses protection gap",
    "natural catastrophe": "natural catastrophe reinsurance catastrophe losses protection gap",
    "protection gap": "nat cat protection gap uninsured losses sovereign balance sheets",
    "parametric": "parametric insurance index triggered products protection gap",
    "actuarial": "actuaries actuarial climate risk modelling reserving pricing",
    "climate risk": "climate risk physical risk transition risk liability risk",
    "disclosure": "IFRS S2 ISSB TCFD TNFD disclosure reporting standards",
    "supervision": "IAIS FSB EIOPA climate risk supervision framework",
    "solvency": "solvency insurance regulation capital risk management",
    "reinsurance": "Swiss Re sigma reinsurance natural catastrophe losses",
    "talent": "talent gap climate analytics skills shortage insurance",
    "colombia": "WRI Colombia water energy food nexus energy communities",
}

CONCEPT_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("Actuaries Climate Index", "topic", (r"\bactuaries climate index\b", r"\baci\b")),
    ("Adaptation Finance", "topic", (r"\badaptation finance\b", r"\badaptation fund\b")),
    ("Aon", "organization", (r"\baon\b",)),
    ("ARC", "organization", (r"\barc\b", r"\bafrican risk capacity\b")),
    ("CAS / SOA", "organization", (r"\bcas\b", r"\bsoa\b")),
    ("Climate Risk", "topic", (r"\bclimate risk\b", r"\bphysical risk\b", r"\btransition risk\b")),
    ("Colombia", "geography", (r"\bcolombia\b",)),
    ("CSRD / ESRS", "framework", (r"\bcsrd\b", r"\besrs\b")),
    ("EIOPA", "organization", (r"\beiopa\b",)),
    ("EU", "geography", (r"\beu\b", r"\beuropean union\b", r"\beuropean\b")),
    ("FSB", "organization", (r"\bfsb\b",)),
    ("IAIS", "organization", (r"\biais\b",)),
    ("IFRS S2", "framework", (r"\bifrs s2\b", r"\bissb\b", r"\bifrs\b")),
    ("IPCC", "organization", (r"\bipcc\b", r"\bar7\b")),
    ("ISO 14091", "framework", (r"\biso 14091\b",)),
    ("Madagascar", "geography", (r"\bmadagascar\b",)),
    ("Nat-Cat Protection Gap", "topic", (r"\bprotection gap\b", r"\bunder-?insurance\b")),
    ("NFIP", "program", (r"\bnfip\b", r"\bnational flood insurance program\b")),
    ("Parametric Insurance", "topic", (r"\bparametric insurance\b", r"\bparametric products?\b")),
    ("Secondary Perils", "topic", (r"\bsecondary perils?\b", r"\bsevere convective storms?\b")),
    ("Swiss Re", "organization", (r"\bswiss re\b", r"\bsigma\b")),
    ("Talent Gap", "topic", (r"\btalent gap\b", r"\bskills shortage\b")),
    ("TCFD", "framework", (r"\btcfd\b",)),
    ("TNFD", "framework", (r"\btnfd\b",)),
    ("US", "geography", (r"\bu\.?s\.?\b", r"\bunited states\b")),
    ("Weather Derivatives", "topic", (r"\bweather derivatives?\b", r"\bcdd/hdd\b", r"\bcme\b")),
    ("WRI", "organization", (r"\bwri\b", r"\bworld resources institute\b")),
)

CONCEPT_HEADING_SKIP = {
    "Actuarial Relevant Research",
    "Actuarial-Relevant Research",
    "All Source Links",
    "Daily Climate Actuarial Monitor",
    "Executive Summary",
    "Generated",
    "Key Facts",
    "Overview",
    "Part 1",
    "Part 2",
    "Related",
    "Report Date",
    "Sites Monitored",
    "Source Links",
    "Sources",
    "Summary",
    "Summary Statistics",
    "Tags",
    "Website Updates",
}
CONCEPT_HEADING_SKIP_KEYS = {item.casefold() for item in CONCEPT_HEADING_SKIP}

CONCEPT_TOKEN_CASE = {
    "aci": "ACI",
    "aon": "Aon",
    "arc": "ARC",
    "cas": "CAS",
    "csrd": "CSRD",
    "eiopa": "EIOPA",
    "esrs": "ESRS",
    "eu": "EU",
    "fsb": "FSB",
    "iais": "IAIS",
    "ifrs": "IFRS",
    "ipcc": "IPCC",
    "iso": "ISO",
    "issb": "ISSB",
    "nat": "Nat",
    "nfip": "NFIP",
    "soa": "SOA",
    "tcfd": "TCFD",
    "tnfd": "TNFD",
    "us": "US",
    "wri": "WRI",
}

GRAPH_HIDDEN_CONCEPTS = {
    "date observations",
    "article semantic summary",
    "report observation",
    "verified article content",
    "registry article-version summary",
    "acquisition observation",
    "pdf report observation",
    "registry source observations",
    "original links",
    "categories",
    "keywords",
    "key findings",
    "new research",
    "anti-bot / acquisition notes",
    "stealth escalation enabled",
    "dedup notes",
    "climate",
    "news",
}
DOMAIN_LABEL_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", re.IGNORECASE)
DISPLAY_TITLE_TOKEN_CASE = {
    "cop31": "COP31",
    "imf": "IMF",
    "nyc": "NYC",
    "unep": "UNEP",
}

BOILERPLATE_HEADINGS = {
    "all source links",
    "source links",
    "summary statistics",
    "tags",
}

MONTH_NAME_TO_NUMBER = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

CorpusType = Literal["wiki", "source"]
AnswerMode = Literal["brief", "detailed", "executive"]
VALID_ANSWER_MODES = {"brief", "detailed", "executive"}


def answer_mode_instruction(answer_mode: AnswerMode) -> str:
    if answer_mode == "detailed":
        return (
            "First cover all requested parts with a short direct answer, then expand with "
            "supporting evidence, concrete figures, dates, and distinctions between the curated wiki view "
            "and the raw source reports when useful. Prefer a few relevant findings to repetitive background; keep the answer complete within the output budget."
        )
    if answer_mode == "executive":
        return (
            "Write an executive brief for insurance and climate-risk readers. "
            "Use the exact section headings: Executive Summary, Major Themes, Date Coverage, "
            "Notable Signals, Report-by-Report Coverage, and Gaps and Caveats. "
            "Use the supplied theme clusters as the primary organizing structure, and use the report-by-report notes as supporting coverage. "
            "State which report dates are present; do not treat non-report days between weekly runs as missing reports."
        )
    return "Write a concise answer with a short direct answer first, then key evidence bullets only if useful."


PROMPT_STARTERS: tuple[dict[str, str], ...] = (
    {
        "label": "Generate PDF report",
        "prompt": "Generate a monitoring PDF report for the last 14 days.",
        "answer_mode": "executive",
        "description": "Creates an on-demand PDF with its actual date basis and citations; it does not approve a formal report or send email."
    },
    {
        "label": "Key dates & opportunities",
        "prompt": "Summarize upcoming dates that matter to the climate committee, including consultation and submission deadlines, conferences, and expert reviews. Highlight newly added opportunities to review, respond, or attend, with dates, organizers, participation details, and sources.",
        "answer_mode": "detailed",
        "description": "Shows sourced dates and participation facts together, with missing fields and coverage gaps."
    },
    {
        "label": "New reports & articles",
        "prompt": "Summarize climate- and insurance-related reports and articles added or materially updated in the last 14 days. Explain the key findings and relevance to the climate committee, and cite sources.",
        "answer_mode": "detailed",
        "description": "Separates publication dates from approved added and material-update times."
    },
    {
        "label": "Insurance implications",
        "prompt": "Which recent developments matter most for insurance pricing, reserving, and capital? Explain why and cite sources.",
        "answer_mode": "detailed",
        "description": "Connects cited evidence to pricing, reserving and capital."
    },
    {
        "label": "Regulation & disclosure",
        "prompt": "What are the latest developments in climate regulation, supervision, and disclosure relevant to insurers?",
        "answer_mode": "detailed",
        "description": "Reviews regulation, supervision and disclosure with source evidence."
    },
    {
        "label": "Physical risks",
        "prompt": "What does the available evidence say about changing climate hazards and their implications for insurance losses?",
        "answer_mode": "detailed",
        "description": "Explains climate hazards and insurance loss evidence."
    },
    {
        "label": "Transition risks",
        "prompt": "What recent developments in the energy transition could affect insurers and actuaries?",
        "answer_mode": "detailed",
        "description": "Reviews energy transition evidence for insurers and actuaries."
    }

)


def _title_from_file(path: Path) -> str:
    return path.stem


def _context_title_from_path(path: str | None) -> str:
    if not path:
        return ""
    return Path(path).stem


def _detect_type(title: str) -> str:
    if title == "index":
        return "index"
    if re.fullmatch(r"climate-monitor-\d{4}-\d{2}-\d{2}", title):
        return "daily"
    return "topic"


def _extract_date(title: str, markdown: str) -> str:
    match = re.search(r"(\d{4}-\d{2}-\d{2})", title)
    if match:
        return match.group(1)
    match = re.search(r"Updated\D+(\d{4}-\d{2}-\d{2})", markdown, re.IGNORECASE)
    return match.group(1) if match else "-"


def _normalize_text(text: str) -> str:
    return (
        text.replace("\r\n", "\n")
        .replace("\u922b\ufffd", "->")
        .replace("\u9225\ufffd", "-")
        .replace("\u951f\ufffd", "")
        .replace("â†’", "->")
        .replace("â€”", "-")
        .replace("â€“", "-")
        .replace("â€œ", '"')
        .replace("â€\x9d", '"')
        .replace("â€˜", "'")
        .replace("â€™", "'")
        .replace("�", "")
    )


def is_registry_runtime_path(filename: str) -> bool:
    return bool(
        REGISTRY_RUNTIME_PATH_RE.fullmatch(filename)
        or filename == "registry-source-observations.md"
    )


def merge_registry_runtime_markdown(
    filename: str, public_markdown: str, runtime_markdown: str
) -> str | None:
    """Combine approved Public history with the activated intake projection."""
    if not is_registry_runtime_path(filename):
        return None
    combined = runtime_markdown if not public_markdown or public_markdown == runtime_markdown else (
        public_markdown.rstrip()
        + "\n\n---\n\n## Activated intake projection\n\n"
        + runtime_markdown.lstrip()
    )
    return deduplicate_registry_pdf_markdown({filename: combined})[filename]


def deduplicate_registry_pdf_markdown(files: dict[str, str]) -> dict[str, str]:
    """Keep one physical PDF passage, including when intake links it to an article."""
    from climate_monitor.dedupe import canonical_url
    blocks, passages = {}, {}
    # ponytail: only generated PDF sections; update this parser with renderer format changes.
    for filename in sorted(files, key=lambda name: (name.startswith("article-"), name)):
        blocks[filename] = []
        for block in re.split(r"(?=^## )", files[filename], flags=re.MULTILINE):
            passage = re.match(r"## PDF report observation: [^\n]+\n+(.*?)\n+PDF: [^\n]*?; "
                r"SHA-256: ([0-9a-f]{64}); page (\d+|unknown)(?:; \[original link\]\(([^\n]+)\))?", block, re.DOTALL)
            if passage:
                summary = passage[1].strip().removesuffix("Report-provided summary; article details are unconfirmed.").strip()
                key = (passage[2], passage[3], canonical_url(passage[4] or ""), " ".join(summary.split()))
                if key in passages:
                    previous_file, index = passages[key]
                    previous = blocks[previous_file][index]
                    if "### Verified information" in previous and "### Verified information" not in block:
                        block = block.rstrip() + "\n\n### Verified information" + previous.split("### Verified information", 1)[1]
                    blocks[previous_file][index] = ""
                passages[key] = (filename, len(blocks[filename]))
            blocks[filename].append(block)
    return {filename: "".join(parts) for filename, parts in blocks.items()}


def _strip_markdown(text: str) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " ", text)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]", r"\2 \1", cleaned)
    cleaned = re.sub(r"<br\s*/?>", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?<!\w)_(?=\S)|(?<=\S)_(?!\w)", "", cleaned)
    cleaned = re.sub(r"[#>*`|]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _approved_pdf_observation_summary(markdown: str) -> str:
    """Read the summary paragraph from a single approved PDF observation page."""
    parts = markdown.strip().split("\n\n")
    if (len(parts) < 4 or not parts[0].startswith("# ")
            or not re.fullmatch(r"## PDF report observation: pdf-article-occurrence-[A-Za-z0-9_-]+", parts[1])
            or "\n## " in markdown[markdown.find(parts[1]) + len(parts[1]):]
            or not any(part.startswith(("Approved reviewed summary.\n",
                "Owner-agent source-supported public summary; independently reviewed. ")) for part in parts[3:])):
        return ""
    return _strip_markdown(parts[2])


def _approved_registry_article_summary(markdown: str) -> str:
    """Read the generated current summary section from a public Registry article page."""
    for section in ("Article semantic summary", "Registry article-version summary"):
        matches = re.findall(rf"(?ms)^## {section}\n\n((?:(?!^## ).)+?)\n\n^Provenance: [^\n]+", markdown)
        if len(matches) == 1:
            return _strip_markdown(matches[0])
    return ""


def _approved_monthly_pdf_quote(chunk, index, budget):
    from .article_citations import approved_pdf_publication_month

    month = approved_pdf_publication_month(chunk.date_metadata, chunk.path)
    if not month:
        return None
    summary = _approved_pdf_observation_summary(chunk.markdown)
    visible_date = f"Published in {month}. [{index}]"
    quote = f"> {summary} [{index}]" if summary else ""
    if quote and len(quote) <= budget:
        dated_quote = f"{visible_date}\n\n{quote}"
        return dated_quote if len(dated_quote) <= budget else quote
    pointer = f"{visible_date} See the cited source for the full approved summary."
    return pointer if len(pointer) <= budget else visible_date


def _tokens(text: str) -> list[str]:
    values: list[str] = []
    for match in TOKEN_RE.finditer(text.lower()):
        token = match.group(0).strip("-_.,;:()[]{}")
        if len(token) < 2 or token in STOPWORDS:
            continue
        values.append(token)
    return values


def _expand_query(query: str, latest_date: str = "") -> str:
    expanded = [query]
    lower = query.lower()
    for key, value in QUERY_ALIASES.items():
        if key in query or key.lower() in lower:
            expanded.append(value)
    if latest_date and "latest" in lower:
        expanded.append(f"{latest_date} latest weekly Climate Monitor report current summary")
    if latest_date and "today" in lower:
        expanded.append(f"{latest_date} latest weekly Climate Monitor report current update")
    if "ifrs" in lower or "issb" in lower:
        expanded.append("IFRS S2 ISSB scope 3 financed emissions climate disclosure")
    if "iais" in lower:
        expanded.append("IAIS climate risk holistic framework climada protection gaps")
    if "fsb" in lower:
        expanded.append("FSB climate roadmap vulnerability analysis financial stability")
    if "swiss" in lower or "sigma" in lower:
        expanded.append("Swiss Re sigma nat cat insured losses forecast")
    if "aci" in lower:
        expanded.append("Actuaries Climate Index ACI weather derivatives extremes")
    if any(term in lower for term in ["detail", "detailed", "evidence", "raw", "source"]):
        expanded.append("primary source detailed evidence figures dates")
    return " ".join(expanded)


def _shorten(text: str, limit: int = 900) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    return f"{compact[:limit].rstrip()}..."


def _evidence_excerpt(text: str, limit: int, *, citation_text: str | None = None) -> str:
    excerpt = _shorten(text, limit)
    citation = re.search(
        r"PDF:\s*[^;\n]+;\s*SHA-256:\s*[0-9a-f]{64};\s*page\s+(?:\d+|unknown)",
        citation_text or text,
        re.IGNORECASE,
    )
    if citation and citation.group(0) not in excerpt:
        return f"{excerpt} [{citation.group(0)}]"
    return excerpt


def _summary_excerpt(text: str, limit: int = 240) -> str:
    compact = _shorten(text, limit)
    return re.sub(r"^(?:summary|executive summary)\s+", "", compact, flags=re.IGNORECASE)


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _dates_between(start: date, end: date, *, max_days: int = 93) -> list[str]:
    if end < start:
        start, end = end, start
    span = (end - start).days + 1
    if span > max_days:
        return []
    return [(start + timedelta(days=offset)).isoformat() for offset in range(span)]


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _month_number(value: str) -> int | None:
    return MONTH_NAME_TO_NUMBER.get(value.strip().lower())


def _explicit_range_dates(question: str, latest_date: str) -> list[str]:
    latest = _parse_iso_date(latest_date)

    iso_match = ISO_RANGE_RE.search(question)
    if iso_match:
        start = _parse_iso_date(iso_match.group(1))
        end = _parse_iso_date(iso_match.group(2))
        if start and end:
            return _dates_between(start, end)

    month_match = MONTH_RANGE_RE.search(question)
    if not month_match:
        return []

    start_month = _month_number(month_match.group(1) or "")
    end_month = _month_number(month_match.group(5) or "")
    if start_month is None or end_month is None:
        return []

    default_year = latest.year if latest else None
    start_year_text = month_match.group(3) or month_match.group(4)
    end_year_text = month_match.group(7) or month_match.group(8)
    start_year = int(start_year_text) if start_year_text else default_year
    end_year = int(end_year_text) if end_year_text else start_year or default_year
    if start_year is None or end_year is None:
        return []

    try:
        start = date(start_year, start_month, int(month_match.group(2)))
        end = date(end_year, end_month, int(month_match.group(6)))
    except ValueError:
        return []
    return _dates_between(start, end)


def _month_window_dates(question: str, latest_date: str) -> list[str]:
    latest = _parse_iso_date(latest_date)
    if latest is None:
        return []

    lower = question.lower()
    if any(term in lower for term in ["this month", "current month"]):
        start = date(latest.year, latest.month, 1)
        return _dates_between(start, latest)

    if any(term in lower for term in ["last month", "previous month"]):
        if latest.month == 1:
            year = latest.year - 1
            month = 12
        else:
            year = latest.year
            month = latest.month - 1
        start, end = _month_bounds(year, month)
        return _dates_between(start, end)

    month_year_match = MONTH_YEAR_RE.search(question)
    if not month_year_match:
        return []

    month = _month_number(month_year_match.group(1) or "")
    year = int(month_year_match.group(2))
    if month is None:
        return []

    start, end = _month_bounds(year, month)
    if latest.year == year and latest.month == month:
        end = min(end, latest)
    return _dates_between(start, end)


def _date_range_days(question: str) -> int | None:
    lower = question.lower()
    if any(term in lower for term in ["last week", "past week", "recent week"]):
        return 7
    if "past month" in lower or "recent month" in lower:
        return 30

    match = WEEK_RANGE_RE.search(question)
    if match:
        weeks = max(1, min(int(match.group(1)), 52))
        return weeks * 7

    match = DAY_RANGE_RE.search(question)
    if match:
        return max(1, min(int(match.group(1)), MAX_ROLLING_WINDOW_DAYS))

    return None


def _window_dates(question: str, latest_date: str) -> list[str]:
    days = _date_range_days(question)
    latest = _parse_iso_date(latest_date)
    if not days or latest is None:
        return []
    start = latest - timedelta(days=days - 1)
    return [(start + timedelta(days=offset)).isoformat() for offset in range(days)]


def _requested_dates(question: str, latest_date: str = "") -> list[str]:
    explicit_range = _explicit_range_dates(question, latest_date)
    if explicit_range:
        return explicit_range
    month_window = _month_window_dates(question, latest_date)
    if month_window:
        return month_window
    explicit = list(dict.fromkeys(ISO_DATE_RE.findall(question)))
    window = _window_dates(question, latest_date)
    return explicit or window


def _heading_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _is_boilerplate_heading(value: str) -> bool:
    return _heading_key(value) in BOILERPLATE_HEADINGS


def _asks_report_summary(question: str) -> bool:
    lower = question.lower()
    if _date_range_days(question) is not None:
        return True
    return any(
        term in lower
        for term in [
            "daily report",
            "daily reports",
            "weekly report",
            "weekly reports",
            "report by report",
            "day by day",
            "past week",
            "last week",
            "past 7 days",
            "last 7 days",
            "recent 7 days",
            "past month",
            "last month",
            "previous month",
            "this month",
            "current month",
            "monthly",
            "executive brief",
            "executive summary",
            "summarize",
            "summary",
        ]
    )


def _display_title(title: str) -> str:
    parts = [part for part in title.replace("_", "-").split("-") if part]
    if not parts:
        return title
    return " ".join(CONCEPT_TOKEN_CASE.get(part.lower(), part.title()) for part in parts)


def _clean_concept_candidate(text: str) -> str:
    cleaned = re.sub(r"^[#>*+\-\s]+", "", text).strip()
    cleaned = re.sub(r"[^\w\s/&:+.-]", " ", cleaned, flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:/")
    return cleaned


def _guess_concept_type(label: str) -> str:
    upper = label.upper()
    lower = label.lower()
    if label in {"EU", "US", "Colombia", "Madagascar"}:
        return "geography"
    if any(token in upper for token in ["IFRS", "TCFD", "TNFD", "ISO", "CSRD", "ESRS"]):
        return "framework"
    if any(token in lower for token in ["insurance", "risk", "perils", "gap", "finance", "derivatives"]):
        return "topic"
    if re.fullmatch(r"[A-Z0-9 /.&+-]{2,24}", label):
        return "organization"
    return "topic"


def _canonicalize_candidate(candidate: str) -> tuple[str, str] | None:
    cleaned = _clean_concept_candidate(candidate)
    if not cleaned:
        return None

    skip_key = cleaned.replace("-", " ").strip()
    if skip_key.casefold() in CONCEPT_HEADING_SKIP_KEYS or cleaned.casefold() in CONCEPT_HEADING_SKIP_KEYS:
        return None

    normalized = cleaned.casefold()
    for label, concept_type, patterns in CONCEPT_RULES:
        if any(re.search(pattern, normalized, re.IGNORECASE) for pattern in patterns):
            return (label, concept_type)

    words = cleaned.split()
    if len(words) > 5 or re.fullmatch(r"[\d\s./-]+", cleaned):
        return None
    if re.search(r"\b20\d{2}\b", cleaned) and len(words) > 3:
        return None

    if ":" in cleaned:
        prefix = cleaned.split(":", 1)[0].strip()
        if prefix and prefix != cleaned:
            return _canonicalize_candidate(prefix)
    if " — " in cleaned:
        prefix = cleaned.split(" — ", 1)[0].strip()
        if prefix and prefix != cleaned:
            return _canonicalize_candidate(prefix)
    if " - " in cleaned:
        prefix = cleaned.split(" - ", 1)[0].strip()
        if prefix and prefix != cleaned:
            return _canonicalize_candidate(prefix)

    if " and " in cleaned and re.fullmatch(r"[A-Za-z0-9 /.+-]+", cleaned):
        parts = [part.strip() for part in cleaned.split(" and ") if part.strip()]
        if len(parts) == 2 and all(len(part.split()) <= 2 for part in parts):
            return None

    canonical = " ".join(CONCEPT_TOKEN_CASE.get(word.lower(), word.title()) for word in words)
    return (canonical, _guess_concept_type(canonical))


def _heading_candidates(markdown: str) -> list[str]:
    candidates: list[str] = []

    for match in re.finditer(r"^(#{2,4})\s+(.+?)\s*$", markdown, re.MULTILINE):
        candidates.append(match.group(2).strip())

    for line in markdown.splitlines():
        bold_only = SOURCE_ITEM_RE.match(line.strip())
        if bold_only:
            candidates.append(bold_only.group(1).strip())
            continue

        bullet_bold = re.match(r"^\s*[-*+]\s+\*\*([^*\n]+)\*\*", line)
        if bullet_bold:
            candidates.append(bullet_bold.group(1).strip())

    return candidates


def _extract_concepts(title: str, markdown: str, *, include_title: bool = False) -> set[tuple[str, str]]:
    matches: set[tuple[str, str]] = set()
    text = _strip_markdown(f"{title}\n{markdown}")

    for label, concept_type, patterns in CONCEPT_RULES:
        if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns):
            matches.add((label, concept_type))

    for candidate in _heading_candidates(markdown):
        canonical = _canonicalize_candidate(candidate)
        if canonical is not None:
            label, concept_type = canonical
            if label.casefold() not in CONCEPT_HEADING_SKIP_KEYS:
                matches.add((label, concept_type))

    if include_title and _detect_type(title) == "topic" and title not in {"index", "log"}:
        matches.add((_display_title(title), "topic"))

    return matches


def _safe_json_loads(value: str) -> Any:
    text = value.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text, flags=re.IGNORECASE).strip()
        text = re.sub(r"```$", "", text).strip()
    match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if match:
        text = match.group(1)
    return json.loads(text)


@dataclass
class WikiDocument:
    title: str
    path: str
    file: str
    type: str
    date: str
    markdown: str
    text: str
    links: list[str]
    words: int
    corpus: CorpusType
    date_metadata: dict[str, Any] = field(default_factory=dict)
    layers: list[WikiDocument] = field(default_factory=list)


def _catalog_date(value: str) -> date | None:
    quarter = re.fullmatch(r"(\d{4})-Q([1-4])", value)
    if quarter:
        return date(int(quarter.group(1)), 3 * (int(quarter.group(2)) - 1) + 1, 1)
    parts = value.split("-")
    if not 1 <= len(parts) <= 3 or any(not part.isdigit() for part in parts):
        return None
    try:
        return date(
            int(parts[0]),
            int(parts[1]) if len(parts) > 1 else 1,
            int(parts[2]) if len(parts) > 2 else 1,
        )
    except ValueError:
        return None


def _humanize_lowercase_title(value: str) -> str:
    display_title = value[:1].upper() + value[1:] if value and value == value.lower() else value
    display_title = re.sub(r"\bUNEP\s+FI\b", "UNEP FI", display_title, flags=re.IGNORECASE)
    display_title = re.sub(r"\b(?:COP31|IMF|NYC)\b", lambda match: DISPLAY_TITLE_TOKEN_CASE[match.group(0).casefold()], display_title, flags=re.IGNORECASE)
    return re.sub(r"^Un\b", "UN", display_title)


def _canonical_article_host(markdown: str) -> str | None:
    match = re.search(r"(?im)^Canonical article:\s*\[?(https?://[^\s\])]+)", markdown)
    if not match:
        return None
    host = urlsplit(match.group(1)).hostname
    return host.removeprefix("www.") if host else None


def _checked_source_original(match: re.Match[str]) -> str:
    return match.groupdict().get("original_link") or match.groupdict()["original_code"]


def _document_display_title(doc: WikiDocument) -> str:
    heading = re.search(r"(?m)^#\s+(.+?)\s*$", doc.markdown)
    raw_title = heading.group(1).strip() if heading else doc.title

    if doc.path.startswith("wiki/registry-source-observation-") and DOMAIN_LABEL_RE.fullmatch(raw_title):
        website = re.search(r"(?im)^Website:\s*(\S+)", doc.markdown)
        host = website.group(1).rstrip(".,;") if website else raw_title
        is_pdf = re.search(r"(?im)^##\s+PDF report observation:", doc.markdown)
        pdf_page = re.search(r"(?im)^PDF:.*?\bpage\s+(\d+)\b", doc.markdown) if is_pdf else None
        details = ["PDF source observation" if is_pdf else "Source observation", host]
        if pdf_page:
            details.append(f"p. {pdf_page.group(1)}")
        return " · ".join(details)

    display_title = _humanize_lowercase_title(raw_title)
    host = _canonical_article_host(doc.markdown) if raw_title == raw_title.lower() else None
    return f"{display_title} — {host}" if host else display_title


def _is_displayable_graph_concept(label: str) -> bool:
    normalized = label.strip().casefold()
    return normalized not in GRAPH_HIDDEN_CONCEPTS and not DOMAIN_LABEL_RE.fullmatch(label.strip()) and not re.fullmatch(
        r"Article Article [a-f0-9]{24}", label.strip(), re.IGNORECASE
    )


def _local_wiki_markdown_links(markdown: str) -> list[str]:
    targets: list[str] = []
    for href in MARKDOWN_LINK_RE.findall(markdown):
        parsed = urlsplit(href)
        target = parsed.path.replace("\\", "/").removeprefix("./")
        if parsed.scheme or parsed.netloc or target.startswith("/"):
            continue
        parts = target.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            continue
        if len(parts) > 2 or (len(parts) == 2 and parts[0] != "wiki"):
            continue
        if not parts[-1].lower().endswith(".md"):
            continue
        targets.append(Path(parts[-1]).stem)
    return targets


def _document_catalog_presentation(doc: WikiDocument) -> dict[str, str | None]:
    if doc.layers:
        return _document_catalog_presentation(doc.layers[-1])
    display_title = _document_display_title(doc)
    candidates: list[tuple[date, int, str, str]] = []
    # shortcut: accept explicit year/month/day and ISO quarter precision only.
    date_pattern = r"(\d{4}-Q[1-4]|\d{4}(?:-\d{2}(?:-\d{2})?)?)"
    basis_priority = {"publication_date": 3, "report_date": 2, "topic_update_date": 1, "page_update_date": 0}

    def add(value: str, basis: str) -> None:
        parsed = _catalog_date(value)
        if parsed is not None:
            candidates.append((parsed, basis_priority[basis], value, basis))

    if doc.type == "daily":
        if _catalog_date(doc.date) is not None:
            add(doc.date, "report_date")
    else:
        for basis, label in (
            ("publication_date", "Publication date"),
            ("report_date", "Report date"),
            ("topic_update_date", "Topic update date"),
        ):
            pattern = re.compile(
                rf"(?im)^\s*(?:[-*]\s*)?(?:#{{1,6}}\s*)?(?:\*\*)?{label}:\s*"
                rf"(?:\*\*)?{date_pattern}(?![\w-])"
            )
            for match in pattern.finditer(doc.markdown):
                add(match.group(1), basis)
        report_observation = re.compile(
            rf"(?im)^\s*-\s*Report observation date:\s*{date_pattern}"
            rf"(?![\w-])(?P<rest>[^\n]*)"
        )
        for match in report_observation.finditer(doc.markdown):
            if re.search(
                r"\bdate basis:\s*daily_or_weekly_report_date\b",
                match.group("rest"),
                re.IGNORECASE,
            ):
                add(match.group(1), "report_date")
        page_information = re.compile(
            rf"(?im)^\s*-\s*Page information date:\s*{date_pattern}"
            rf"(?![\w-])(?P<rest>[^\n]*)"
        )
        page_kind_basis = {"published": "publication_date", "publication_date": "publication_date",
            "updated": "page_update_date"}
        for match in page_information.finditer(doc.markdown):
            kind = re.search(
                r"\bpage date kind:\s*(published|publication_date|updated)\b",
                match.group("rest"),
                re.IGNORECASE,
            )
            if kind:
                add(match.group(1), page_kind_basis[kind.group(1).lower()])

    selected = max(candidates, default=None)
    content_metadata = {}
    authoritative_unknown = False
    explicit = re.search(r"(?m)^Content date metadata: (\{[^\n]+\})$", doc.markdown)
    if (explicit or doc.date_metadata) and doc.type != "daily":
        try:
            content_metadata = json.loads(explicit[1]) if explicit else dict(doc.date_metadata)
            parsed = _catalog_date(content_metadata.get("content_date") or "")
            is_registry_article = doc.type == "article" or (doc.corpus == "wiki"
                and Path(doc.path).name.startswith(("article-", "pdf-article-", "registry-source-observation-")))
            authoritative_unknown = (is_registry_article and "content_date" in content_metadata
                and content_metadata["content_date"] is None and content_metadata.get("content_date_basis") == "unknown")
            if authoritative_unknown:
                selected = None
            elif parsed:
                selected = (parsed, 4, content_metadata["content_date"], content_metadata["content_date_basis"])
        except (ValueError, TypeError, KeyError):
            content_metadata = {}
    return {
        "display_title": display_title,
        "display_date": selected[2] if selected else None,
        "display_date_basis": selected[3] if selected else "unknown" if authoritative_unknown else None,
        **content_metadata,
    }


@dataclass
class WikiChunk:
    id: str
    title: str
    path: str
    heading: str
    type: str
    date: str
    text: str
    markdown: str
    links: list[str]
    corpus: CorpusType
    document_title: str | None = None
    canonical_url: str | None = None
    checked_source_url: str | None = None
    original_source_url: str | None = None
    checked_source_provenance: str | None = None
    tokens: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    date_metadata: dict[str, Any] = field(default_factory=dict)
    layer_index: int | None = None


@dataclass
class SearchHit:
    chunk: WikiChunk
    score: float
    reason: str
    ranked: bool = True

    def preview(self, limit: int) -> str:
        if self.chunk.date_metadata.get("entity_kind") in {"meeting", "pdf_meeting"}:
            # The Dates title has its own label. Use the preview for the source facts.
            body = self.chunk.markdown.partition("\n")[2]
            return _evidence_excerpt(_strip_markdown(body), limit, citation_text=body)
        return _evidence_excerpt(self.chunk.text, limit, citation_text=self.chunk.markdown)

    def to_source(self, index: int, base_url: str = "") -> dict[str, Any]:
        url = f"{base_url}/{self.chunk.path}" if base_url else self.chunk.path
        metadata = self.chunk.date_metadata
        event = metadata.get("entity_kind") in {"meeting", "pdf_meeting"}
        from climate_registry.wiki import public_article_dates
        return public_article_dates({
            "index": index,
            "evidence_id": self.chunk.id,
            "title": self.chunk.title,
            "document_title": self.chunk.document_title or self.chunk.title,
            "path": self.chunk.path,
            "heading": self.chunk.heading,
            "url": url,
            "canonical_url": self.chunk.canonical_url,
            **({"checked_source_url": self.chunk.checked_source_url,
                "original_source_url": self.chunk.original_source_url,
                "checked_source_provenance": self.chunk.checked_source_provenance}
                if self.chunk.checked_source_url else {}),
            **({"score": round(self.score, 3)} if self.ranked else {}),
            "snippet": self.preview(420),
            "source_urls": self.chunk.urls[:4],
            "type": self.chunk.type,
            "date": (self.chunk.date or "-") if "content_date_basis" in metadata else self.chunk.date,
            **metadata,
            **({"date_kind": metadata["content_date_basis"]} if "content_date_basis" in metadata else {}),
            **({"date_kind": "event_date", "document_id": self.chunk.path,
                "excerpt": self.chunk.markdown} if event else {}),
            "corpus": self.chunk.corpus,
        })


@dataclass
class ThemeCluster:
    label: str
    concept_type: str
    days: list[str]
    report_days: int
    raw_source_days: int
    summary: str
    raw_signal: str
    wiki_hit: SearchHit | None
    source_hit: SearchHit | None


class WikiKnowledgeBase:
    def __init__(
        self,
        wiki_dir: Path = DEFAULT_WIKI_DIR,
        source_dir: Path = DEFAULT_SOURCE_DIR,
        wiki_overlay_dir: Path | None = None,
        *, approved_registry_snapshot: Path | None = None,
        prepared_wiki_snapshot: tuple[dict[str, str], str] | None = None,
    ) -> None:
        self.wiki_dir = wiki_dir
        self.source_dir = source_dir
        self.wiki_overlay_dir = wiki_overlay_dir
        self.approved_registry_snapshot = approved_registry_snapshot
        self._prepared_wiki_snapshot = prepared_wiki_snapshot
        self.documents: list[WikiDocument] = []
        self.source_documents: list[WikiDocument] = []
        self.source_documents_by_title: dict[str, WikiDocument] = {}
        self.chunks: list[WikiChunk] = []
        self.document_concepts: dict[str, list[dict[str, str]]] = {}
        self.concepts: list[dict[str, Any]] = []
        self.graphs: dict[str, dict[str, Any]] = {}
        self.report_dates: list[str] = []
        self.latest_date = ""
        self._load()

    @property
    def registry_database(self) -> str:
        return str(self.approved_registry_snapshot) if self.approved_registry_snapshot else os.getenv("CLIMATE_REGISTRY_DB", "").strip()

    def _load(self) -> None:
        configured_registry = self.registry_database
        pages, self.public_registry_revision = None, None
        self.public_registry_unavailable = False
        if self._prepared_wiki_snapshot is not None:
            from climate_registry.publication import public_revision

            pages, revision = self._prepared_wiki_snapshot
            if self.approved_registry_snapshot is None or public_revision(configured_registry) != revision:
                raise RuntimeError("prepared Wiki knowledge no longer matches its approved Registry snapshot")
            self.public_registry_revision = revision
        elif configured_registry:
            from climate_registry.publication import public_wiki_snapshot
            from climate_registry.read_api import RegistryContractError, RegistryUnavailableError
            try:
                pages, self.public_registry_revision = public_wiki_snapshot(configured_registry, wiki_dir=self.wiki_dir)
            except (RegistryContractError, RegistryUnavailableError, OSError, ValueError):
                # A configured but unavailable Registry must not expose disk/source history.
                pages = {}
                self.public_registry_unavailable = True
        if pages is None:
            if not self.wiki_dir.exists():
                raise FileNotFoundError(f"Wiki directory not found: {self.wiki_dir}")
            wiki_docs = self._load_directory(
                self.wiki_dir, "wiki", path_root="wiki"
            )
            if self.wiki_overlay_dir is not None:
                overlay_docs = self._load_directory(
                    self.wiki_overlay_dir, "wiki", path_root="wiki"
                )
                overlay_paths = {doc.path for doc in overlay_docs}
                base_by_path = {doc.path: doc for doc in wiki_docs}
                merged_overlay_docs = []
                for overlay_doc in overlay_docs:
                    base_doc = base_by_path.get(overlay_doc.path)
                    merged = (
                        merge_registry_runtime_markdown(
                            overlay_doc.file, base_doc.markdown, overlay_doc.markdown
                        )
                        if base_doc is not None
                        else None
                    )
                    merged_overlay_docs.append(
                        self._document_from_markdown(
                            self.wiki_overlay_dir / overlay_doc.file,
                            merged,
                            "wiki",
                            path_root="wiki",
                        )
                        if merged is not None
                        else overlay_doc
                    )
                wiki_docs = [
                    doc for doc in wiki_docs if doc.path not in overlay_paths
                ] + merged_overlay_docs
            source_docs = self._load_directory(self.source_dir, "source")
        else:
            wiki_docs = [self._document_from_markdown(self.wiki_dir / name, markdown, "wiki", path_root="wiki")
                for name, markdown in sorted(pages.items())]
            source_docs = []

        registry_markdown = deduplicate_registry_pdf_markdown({
            doc.file: doc.markdown for doc in wiki_docs if is_registry_runtime_path(doc.file)})
        wiki_docs = [self._document_from_markdown(self.wiki_dir / doc.file,
            registry_markdown[doc.file], "wiki", path_root="wiki")
            if doc.file in registry_markdown and registry_markdown[doc.file] != doc.markdown else doc
            for doc in wiki_docs]
        from climate_registry.wiki import public_article_markdown
        for doc in wiki_docs:
            if doc.file.startswith(("article-", "pdf-article-", "registry-source-observation-")):
                parts = doc.markdown.split("\n\n---\n\n## Activated intake projection\n\n")
                if len(parts) > 1:
                    doc.layers = [self._document_from_markdown(self.wiki_dir / doc.file, part, "wiki", path_root="wiki") for part in parts]
                    for layer in doc.layers:
                        layer.markdown = public_article_markdown(layer.markdown, strip_metadata=True)
                        layer.text = _strip_markdown(layer.markdown)
                        layer.words = len(_tokens(layer.text))
                    doc.date = doc.layers[-1].date
                    doc.date_metadata = doc.layers[-1].date_metadata
                doc.markdown = public_article_markdown(doc.markdown, strip_metadata=True)
                doc.text = _strip_markdown(doc.markdown)
                doc.words = len(_tokens(doc.text))
        self._approved_dates = pages is not None and self.public_registry_revision is not None
        wiki_chunks = [chunk for doc in wiki_docs for chunk in self._chunk_document(doc)]
        source_chunks = [chunk for doc in source_docs for chunk in self._chunk_document(doc)]

        self.documents = wiki_docs
        self.source_documents = source_docs
        self.source_documents_by_title = {doc.title: doc for doc in source_docs}
        self.chunks = wiki_chunks + source_chunks
        self.token_chunk_counts = Counter(token for chunk in self.chunks for token in set(chunk.tokens))
        self.average_chunk_tokens = max(1, sum(len(chunk.tokens) for chunk in self.chunks) / max(1, len(self.chunks)))
        self.document_concepts, self.concepts = self._build_concept_index()
        self.graphs = self._build_graph_catalog()
        source_dates = {
            doc.date for doc in source_docs if re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc.date)
        }
        wiki_report_dates = {
            doc.date
            for doc in wiki_docs
            if doc.type == "daily" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc.date)
        }
        self.report_dates = sorted(source_dates or wiki_report_dates)
        self.latest_date = max(self.report_dates, default="")

    def _load_directory(
        self,
        directory: Path,
        corpus: CorpusType,
        *,
        path_root: str | None = None,
    ) -> list[WikiDocument]:
        if not directory.exists():
            return []

        docs: list[WikiDocument] = []
        for path in sorted(directory.glob("*.md")):
            doc = self._document_from_markdown(
                path,
                path.read_text(encoding="utf-8"),
                corpus,
                path_root=path_root,
            )
            docs.append(doc)
        return docs

    def _document_from_markdown(
        self,
        path: Path,
        markdown: str,
        corpus: CorpusType,
        *,
        path_root: str | None = None,
    ) -> WikiDocument:
        from climate_registry.meeting_sections import DATES_WIKI_PAGE, without_meeting_markers
        dates_page = corpus == "wiki" and path.name == DATES_WIKI_PAGE
        if not dates_page:
            markdown = _normalize_text(markdown)
        if is_registry_runtime_path(path.name):
            markdown = merge_registry_runtime_markdown(path.name, "", markdown)
        title = _title_from_file(path)
        links = []
        if corpus == "wiki":
            links = [item.replace("wiki/", "").replace(".md", "").strip() for item in LINK_RE.findall(markdown)]
            links.extend(_local_wiki_markdown_links(markdown))
            links = list(dict.fromkeys(links))
        text = _strip_markdown(without_meeting_markers(markdown) if dates_page else markdown)
        doc = WikiDocument(
            title=title,
            path=f"{path_root or path.parent.name}/{path.name}",
            file=path.name,
            type=_detect_type(title),
            date=_extract_date(title, markdown),
            markdown=markdown,
            text=text,
            links=links,
            words=len(_tokens(text)),
            corpus=corpus,
        )
        if corpus == "wiki" and path.name.startswith(("article-", "pdf-article-", "registry-source-observation-")):
            presentation = _document_catalog_presentation(doc)
            if "content_date" in presentation:
                from climate_registry.article_dates import CONTENT_DATE_FIELDS
                doc.date_metadata = {key: value for key, value in presentation.items()
                    if key in CONTENT_DATE_FIELDS or key in {"published_candidate_sha256", "source_dates", "change_note"}}
                doc.date = presentation["content_date"] or ""
        return doc

    def _split_markdown_sections(self, markdown: str, title: str) -> list[tuple[str, list[str]]]:
        sections: list[tuple[str, list[str]]] = []
        current_heading = title
        current_lines: list[str] = []

        for line in markdown.splitlines():
            heading = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
            if heading:
                if current_lines:
                    sections.append((current_heading, current_lines))
                current_heading = heading.group(2).strip()
                current_lines = [line]
            else:
                current_lines.append(line)

        if current_lines:
            sections.append((current_heading, current_lines))

        if not sections:
            sections = [(title, [markdown])]
        return sections

    def _split_registry_pdf_sections(
        self, markdown: str, title: str
    ) -> list[tuple[str, list[str]]]:
        sections: list[tuple[str, list[str]]] = []
        heading, lines, in_pdf = title, [], False
        for line in markdown.splitlines():
            markdown_heading = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
            starts_pdf = line.startswith("## PDF report observation:")
            ends_pdf = (
                line.startswith("## Acquisition observation:")
                or line == "## Activated intake projection"
            )
            if markdown_heading and (not in_pdf or starts_pdf or ends_pdf):
                if lines:
                    sections.append((heading, lines))
                heading, lines = markdown_heading.group(2).strip(), [line]
                in_pdf = starts_pdf
            else:
                lines.append(line)
        if lines:
            sections.append((heading, lines))
        return sections

    def _split_source_sections(self, doc: WikiDocument) -> list[tuple[str, list[str]]]:
        blocks: list[tuple[str, list[str]]] = []

        for section_heading, lines in self._split_markdown_sections(doc.markdown, doc.title):
            current_heading = section_heading
            current_lines: list[str] = []

            for line in lines:
                item_heading = SOURCE_ITEM_RE.match(line.strip())
                if item_heading:
                    if current_lines:
                        blocks.append((current_heading, current_lines))
                    current_heading = item_heading.group(1).strip()
                    current_lines = [line]
                    continue
                current_lines.append(line)

            if current_lines:
                blocks.append((current_heading, current_lines))

        return blocks

    def _build_chunk(
        self,
        doc: WikiDocument,
        heading: str,
        lines: list[str],
        index: int,
    ) -> WikiChunk | None:
        markdown = "\n".join(lines).strip()
        text = _strip_markdown(markdown)
        if not text:
            return None
        is_registry_article = doc.corpus == "wiki" and Path(doc.path).name.startswith(("article-", "pdf-article-"))
        canonical = (re.search(r"(?m)^Canonical article:\s*\[[^\]]*\]\((https?://[^)\s]+)\)", doc.markdown)
            if is_registry_article else None)
        checked_roles = None
        if is_registry_article:
            checked_roles = re.search(
                r"(?m)^Canonical article: \[checked source\]\((https?://[^)\s]+)\)\s*$\n"
                r"^Original canonical/PDF source link \(provenance\): "
                r"(?:\[(?P<original_link>https?://[^)\s]+)\]\((?P=original_link)\)|"
                r"`(?P<original_code>https?://[^`\s]+)`)\s*$\n"
                r"^Source verification: owner_agent_verified_source; independently reviewed\.\s*$",
                doc.markdown,
            )
        is_source_observation = (doc.corpus == "wiki" and
            Path(doc.path).name.startswith("registry-source-observation-pdf-article-occurrence-"))
        if not checked_roles and is_source_observation:
            checked_roles = re.search(
                r"(?m)^Checked source: \[checked source\]\((https?://[^)\s]+)\)\s*$\n"
                r"^Original PDF/source link \(provenance\): "
                r"(?:\[(?P<original_link>https?://[^)\s]+)\]\((?P=original_link)\)|"
                r"`(?P<original_code>https?://[^`\s]+)`)\s*$\n"
                r"^Source verification: owner_agent_verified_source; independently reviewed\.\s*$",
                markdown,
            )
        is_registry_report = (doc.corpus == "wiki" and
            re.fullmatch(r"climate-monitor-\d{4}-\d{2}-\d{2}\.md", Path(doc.path).name))
        if not checked_roles and is_registry_report:
            checked_roles = re.search(
                r"(?m)^Report article citation: \[checked source\]\((https?://[^)\s]+)\); "
                r"original canonical/source link \(provenance\): "
                r"(?:\[(?P<original_link>https?://[^)\s]+)\]\((?P=original_link)\)|"
                r"`(?P<original_code>https?://[^`\s]+)`)\s*$",
                markdown,
            )

        return WikiChunk(
            id=f"{doc.file}:{doc.corpus}:{index}",
            title=doc.title,
            document_title=_document_catalog_presentation(doc)["display_title"] or doc.title,
            path=doc.path,
            heading=heading,
            type=doc.type,
            date=doc.date,
            date_metadata=doc.date_metadata,
            text=text,
            markdown=markdown,
            links=doc.links,
            corpus=doc.corpus,
            canonical_url=checked_roles[1] if checked_roles else canonical[1] if canonical else None,
            checked_source_url=checked_roles[1] if checked_roles else None,
            original_source_url=_checked_source_original(checked_roles) if checked_roles else None,
            checked_source_provenance="owner_agent_verified_source" if checked_roles else None,
            tokens=_tokens(f"{doc.title} {heading} {text}"),
            urls=URL_RE.findall(markdown),
        )

    def _chunk_document(self, doc: WikiDocument) -> list[WikiChunk]:
        if doc.layers:
            chunks = []
            index = 0
            for position, layer in enumerate(doc.layers):
                if position:
                    index += 1  # Preserve the former activation-heading slot.
                for chunk in self._chunk_single_document(layer):
                    index += 1
                    chunk.id = f"{doc.file}:{doc.corpus}:{index}"
                    chunk.layer_index = position
                    chunks.append(chunk)
            return chunks
        return self._chunk_single_document(doc)

    def _chunk_single_document(self, doc: WikiDocument) -> list[WikiChunk]:
        from climate_registry.meeting_sections import DATES_WIKI_PAGE, meeting_wiki_sections, without_meeting_markers
        if doc.corpus == "wiki" and doc.file == DATES_WIKI_PAGE:
            chunks = []
            preamble = re.split(r"(?m)^## (?:.+)$", doc.markdown, maxsplit=1)[0]
            sections = [(doc.title, preamble, {})] + meeting_wiki_sections(doc.markdown)
            for index, (heading, markdown, reference) in enumerate(sections, start=1):
                chunk = self._build_chunk(doc, heading, without_meeting_markers(markdown).splitlines(), index)
                if chunk is None:
                    continue
                if self._approved_dates and reference:
                    # Reordering the shared Dates page cannot retarget a saved citation.
                    chunk.id = "dates:" + reference["published_candidate_sha256"]
                    chunk.title = heading
                    chunk.markdown = markdown
                    chunk.date_metadata = reference
                chunks.append(chunk)
            return chunks
        if (is_registry_runtime_path(doc.file) and doc.file.startswith("registry-source-observation")
                and "## PDF report observation:" not in doc.markdown):
            return []
        if "## PDF report observation:" in doc.markdown:
            sections = self._split_registry_pdf_sections(doc.markdown, doc.title)
            if is_registry_runtime_path(doc.file) and doc.file.startswith("registry-source-observation-"):
                heading = next(heading for heading, _lines in sections if heading.startswith("PDF report observation:"))
                sections = [(heading, doc.markdown.splitlines())]
        else:
            sections = (
                self._split_source_sections(doc)
                if doc.corpus == "source"
                else self._split_markdown_sections(doc.markdown, doc.title)
            )

        chunks: list[WikiChunk] = []
        for index, (heading, lines) in enumerate(sections, start=1):
            chunk = self._build_chunk(doc, heading, lines, index)
            if chunk is not None:
                chunks.append(chunk)
        return chunks

    def reload(self) -> None:
        self._load()

    def _build_concept_index(self) -> tuple[dict[str, list[dict[str, str]]], list[dict[str, Any]]]:
        source_by_title = {doc.title: doc for doc in self.source_documents}
        concept_index: dict[str, dict[str, Any]] = {}
        document_concepts: dict[str, list[dict[str, str]]] = {}

        for doc in self.documents:
            doc_matches = _extract_concepts(doc.title, doc.markdown, include_title=True)
            source_matches: set[tuple[str, str]] = set()
            source_matches_by_title: dict[str, set[tuple[str, str]]] = {}

            source_titles: set[str] = set()
            if doc.type == "daily" and doc.title in source_by_title:
                source_titles.add(doc.title)
            if doc.type == "topic":
                source_titles.update(link for link in doc.links if link in source_by_title)

            for source_title in source_titles:
                source_doc = source_by_title[source_title]
                matched = _extract_concepts(source_doc.title, source_doc.markdown)
                source_matches_by_title[source_title] = matched
                source_matches.update(matched)

            combined = sorted(doc_matches | source_matches, key=lambda item: (item[1], item[0].casefold()))
            document_concepts[doc.path] = [
                {
                    "label": label,
                    "type": concept_type,
                }
                for label, concept_type in combined
            ]

            for label, concept_type in doc_matches | source_matches:
                bucket = concept_index.setdefault(
                    label,
                    {
                        "id": re.sub(r"[^a-z0-9]+", "-", label.casefold()).strip("-"),
                        "label": label,
                        "type": concept_type,
                        "documents": set(),
                        "source_documents": set(),
                    },
                )
                bucket["documents"].add(doc.path)
                for source_title, matched in source_matches_by_title.items():
                    source_doc = source_by_title[source_title]
                    if (label, concept_type) in matched:
                        bucket["source_documents"].add(source_doc.path)

        concepts = sorted(
            (
                {
                    "id": item["id"],
                    "label": item["label"],
                    "type": item["type"],
                    "documents": sorted(item["documents"]),
                    "source_documents": sorted(item["source_documents"]),
                    "document_count": len(item["documents"]),
                    "source_document_count": len(item["source_documents"]),
                }
                for item in concept_index.values()
                if item["documents"]
            ),
            key=lambda item: (-item["document_count"], item["label"].casefold()),
        )
        return document_concepts, concepts

    @staticmethod
    def _keyword_node_id(label: str) -> str:
        return f"keyword:{re.sub(r'[^a-z0-9]+', '-', label.casefold()).strip('-')}"

    def _build_note_graph(self) -> dict[str, Any]:
        by_title = {doc.title: doc for doc in self.documents}
        nodes = [
            {
                "id": doc.path,
                "refPath": doc.path,
                "label": _document_display_title(doc),
                "kind": "note",
                "type": doc.type,
            }
            for doc in sorted(self.documents, key=lambda item: item.title.casefold())
        ]

        links: list[dict[str, str]] = []
        for doc in self.documents:
            for raw_link in dict.fromkeys(doc.links):
                normalized = raw_link.replace("wiki/", "").replace(".md", "").strip()
                target = by_title.get(normalized)
                if target is None:
                    continue
                links.append({"source": doc.path, "target": target.path})

        return {"nodes": nodes, "links": links, "static_layout": True}

    def _build_keyword_graph(self) -> dict[str, Any]:
        rows = sorted(self.documents, key=lambda item: item.title.casefold())
        displayable_concepts = [concept for concept in self.concepts if _is_displayable_graph_concept(concept["label"])]
        keyword_entries = [concept for concept in displayable_concepts if concept["document_count"] >= 2][:18]
        fallback_entries = displayable_concepts[:12]
        selected_entries = keyword_entries or fallback_entries
        selected_labels = {concept["label"] for concept in selected_entries}

        connected_rows = [
            doc
            for doc in rows
            if any(
                concept["label"] in selected_labels
                for concept in self.document_concepts.get(doc.path, [])
            )
        ]

        nodes = [
            {
                "id": doc.path,
                "refPath": doc.path,
                "label": _document_display_title(doc),
                "kind": "note",
                "type": doc.type,
            }
            for doc in connected_rows
        ]
        for concept in selected_entries:
            nodes.append(
                {
                    "id": self._keyword_node_id(concept["label"]),
                    "label": concept["label"],
                    "kind": "keyword",
                    "type": "keyword",
                    "weight": concept["document_count"],
                }
            )

        links: list[dict[str, str]] = []
        for doc in connected_rows:
            for concept in self.document_concepts.get(doc.path, []):
                label = concept["label"]
                if label not in selected_labels:
                    continue
                links.append({"source": doc.path, "target": self._keyword_node_id(label)})

        return {
            "nodes": nodes,
            "links": links,
            "static_layout": True,
        }

    def _build_graph_catalog(self) -> dict[str, dict[str, Any]]:
        return {
            "notes": self._build_note_graph(),
            "keywords": self._build_keyword_graph(),
        }

    def stats(self) -> dict[str, Any]:
        return {
            "documents": len(self.documents),
            "source_documents": len(self.source_documents),
            "retrieval_documents": len(self.documents) + len(self.source_documents),
            "chunks": len(self.chunks),
            "concepts": len(self.concepts),
            "wiki_words": sum(doc.words for doc in self.documents),
            "source_words": sum(doc.words for doc in self.source_documents),
            "words": sum(doc.words for doc in self.documents + self.source_documents),
        }

    def reports_in_window(self, requested_dates: list[str]) -> list[str]:
        available = set(self.report_dates)
        return [report_date for report_date in requested_dates if report_date in available]

    def document_catalog(self, github_blob_base_url: str = "") -> list[dict[str, Any]]:
        from climate_registry.wiki import public_article_dates
        return [
            public_article_dates({
                "title": doc.title,
                **_document_catalog_presentation(doc),
                "path": doc.path,
                "file": doc.file,
                "type": doc.type,
                "date": doc.date,
                "words": doc.words,
                "links": doc.links,
                "concepts": self.document_concepts.get(doc.path, []),
                "status": ("No report" if re.search(r"no climate monitor report|no report", doc.markdown, re.I)
                    else "Reported") if doc.type == "daily" else "-",
                "source_path": self.source_documents_by_title[doc.title].path
                if doc.type == "daily" and doc.title in self.source_documents_by_title
                else None,
                "source_url": (
                    f"{github_blob_base_url}/{self.source_documents_by_title[doc.title].path}"
                    if github_blob_base_url and doc.type == "daily" and doc.title in self.source_documents_by_title
                    else None
                ),
            })
            for doc in self.documents
        ]

    def concept_catalog(self) -> list[dict[str, Any]]:
        return self.concepts

    def graph_catalog(self) -> dict[str, dict[str, Any]]:
        return self.graphs

    def search(
        self,
        query: str,
        *,
        top_k: int = 6,
        context_path: str | None = None,
        corpus: CorpusType | None = None,
    ) -> list[SearchHit]:
        expanded = _expand_query(query, self.latest_date)
        query_tokens = _tokens(expanded)
        if not query_tokens:
            query_tokens = _tokens(query)
        query_set = set(query_tokens)
        query_lower = expanded.lower()
        requested_dates = _requested_dates(expanded, self.latest_date)
        asks_latest = any(term in query_lower for term in ["latest", "current", "recent"])
        asks_evidence = any(
            term in query_lower
            for term in ["detail", "detailed", "evidence", "quote", "quotes", "raw", "source"]
        )
        asks_report_summary = _asks_report_summary(query)
        requested_date_set = set(requested_dates)
        context_path = (context_path or "").lstrip("/")
        context_title = _context_title_from_path(context_path)

        scored: list[SearchHit] = []
        for chunk in self.chunks:
            if corpus is not None and chunk.corpus != corpus:
                continue
            chunk_set = set(chunk.tokens)
            overlap = query_set & chunk_set
            context_match = bool(context_path and chunk.path == context_path)
            raw_context_match = bool(
                context_title and chunk.corpus == "source" and chunk.title == context_title
            )
            date_match = bool(
                requested_date_set
                and ((chunk.date_metadata.get("content_date_precision") != "month" and chunk.date in requested_date_set) or any(day in chunk.title for day in requested_date_set))
            )
            if (
                not overlap
                and query_lower not in chunk.text.lower()
                and not context_match
                and not raw_context_match
                and not date_match
            ):
                continue

            score = 0.0
            reason_parts: list[str] = []
            for token in overlap:
                frequency = chunk.tokens.count(token) / (0.5 + 0.5 * len(chunk.tokens) / self.average_chunk_tokens)
                token_weight = (1.0 + math.log(1 + frequency)) * math.log(
                    1 + (len(self.chunks) - self.token_chunk_counts[token] + 0.5) / (self.token_chunk_counts[token] + 0.5))
                if token in chunk.title.lower() or token in chunk.heading.lower():
                    token_weight += 1.8
                score += token_weight

            if overlap:
                reason_parts.append(f"matched {', '.join(sorted(list(overlap))[:5])}")

            title_lower = chunk.title.lower().replace("-", " ")
            heading_lower = chunk.heading.lower()
            for phrase in {query.strip().lower(), query_lower.strip()}:
                if phrase and len(phrase) > 4:
                    if phrase in chunk.text.lower():
                        score += 5.0
                        reason_parts.append("exact phrase")
                    if phrase in title_lower or phrase in heading_lower:
                        score += 4.0
                        reason_parts.append("title phrase")

            if context_match:
                score += 10.0
                reason_parts.append("active Obsidian note")
            elif raw_context_match:
                score += 7.0
                reason_parts.append("raw source for active note")

            for requested_date in requested_dates:
                if requested_date in chunk.title:
                    score += 6.0
                    reason_parts.append("requested date in title")
                elif requested_date == chunk.date and chunk.date_metadata.get("content_date_precision") != "month":
                    score += 3.0
                    reason_parts.append("requested date")

            if requested_date_set and chunk.date and chunk.date not in requested_date_set:
                if chunk.type == "daily" or chunk.corpus == "source":
                    score -= 4.5

            if asks_report_summary and chunk.type == "daily":
                score += 2.5
                reason_parts.append("report-summary intent")

            if asks_report_summary and _heading_key(chunk.heading) in {"summary", "executive summary"}:
                score += 3.5
                reason_parts.append("summary section")

            if asks_latest and self.latest_date:
                if self.latest_date in chunk.title:
                    score += 0.6
                    reason_parts.append("latest dated report")
                elif chunk.date == self.latest_date:
                    score += 0.3
                    reason_parts.append("latest dated page")

            if asks_evidence and chunk.corpus == "source":
                score += 2.0
                reason_parts.append("raw evidence corpus")

            if chunk.corpus == "source":
                score += 0.8
            elif chunk.type == "topic":
                score += 0.4
            elif chunk.type == "daily":
                score += 0.2

            if _is_boilerplate_heading(chunk.heading):
                score -= 8.0

            if chunk.title == "log" and not any(term in query_lower for term in ["log", "history"]):
                score -= 2.0

            if "no climate monitor report" in chunk.text.lower():
                if not any(requested_date in chunk.title for requested_date in requested_dates):
                    score -= 6.0

            if score > 0:
                scored.append(
                    SearchHit(
                        chunk=chunk,
                        score=score,
                        reason="; ".join(reason_parts) or "lexical match",
                    )
                )

        scored.sort(key=lambda item: item.score, reverse=True)

        deduped: list[SearchHit] = []
        seen: set[tuple[str, str]] = set()
        for hit in scored:
            chunk = hit.chunk
            key = (chunk.path, chunk.id if chunk.date_metadata.get("entity_kind") in {"meeting", "pdf_meeting"} else chunk.heading)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(hit)
            if len(deduped) >= top_k:
                break
        return deduped


class AgenticWikiResponder:
    def __init__(
        self,
        wiki_dir: Path = DEFAULT_WIKI_DIR,
        source_dir: Path = DEFAULT_SOURCE_DIR,
        wiki_overlay_dir: Path | None = None,
        *, approved_registry_snapshot: Path | None = None,
        prepared_wiki_snapshot: tuple[dict[str, str], str] | None = None,
    ) -> None:
        self.kb = WikiKnowledgeBase(wiki_dir, source_dir, wiki_overlay_dir,
            approved_registry_snapshot=approved_registry_snapshot, prepared_wiki_snapshot=prepared_wiki_snapshot)
        self.model = os.getenv("OPENAI_MODEL", "gpt-5.2")
        self.temperature = float(os.getenv("OPENAI_TEMPERATURE", "0.2"))
        self.base_source_url = self._github_blob_base_url()
        self.source_document_base_url = self._github_blob_base_url(
            branch=self._github_default_branch()
        ) or self.base_source_url
        self.client = None
        from .chat_evidence import ChatEvidence
        self.chat_evidence = ChatEvidence(self)
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if api_key and OpenAI is not None:
            self.client = OpenAI(api_key=api_key)
        self.anthropic_client = None
        self.anthropic_model = os.getenv("ANTHROPIC_MODEL", "").strip()
        if os.getenv("ANTHROPIC_API_KEY", "").strip() and self.anthropic_model:
            from anthropic import Anthropic
            self.anthropic_client = Anthropic()

    @staticmethod
    def _github_default_branch() -> str:
        try:
            remote_head = subprocess.run(
                ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except Exception:
            return "main"

        if remote_head.startswith("origin/"):
            return remote_head.split("/", 1)[1] or "main"
        return remote_head or "main"

    @staticmethod
    def _github_blob_base_url(branch: str | None = None) -> str:
        try:
            remote = subprocess.run(
                ["git", "config", "--get", "remote.origin.url"],
                cwd=REPO_ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except Exception:
            return ""

        if branch is None:
            default_branch = AgenticWikiResponder._github_default_branch()
            try:
                current_branch = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=REPO_ROOT,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            except Exception:
                current_branch = ""

            branch = default_branch
            if current_branch and current_branch != "HEAD":
                branch_on_origin = (
                    subprocess.run(
                        ["git", "show-ref", "--verify", f"refs/remotes/origin/{current_branch}"],
                        cwd=REPO_ROOT,
                        check=False,
                        capture_output=True,
                        text=True,
                    ).returncode
                    == 0
                )
                if branch_on_origin:
                    branch = current_branch

        if remote.startswith("git@github.com:"):
            remote = remote.replace("git@github.com:", "https://github.com/")
        if remote.endswith(".git"):
            remote = remote[:-4]
        if remote.startswith("https://github.com/"):
            return f"{remote}/blob/{branch or 'main'}"
        return ""

    def config(self) -> dict[str, Any]:
        return {
            "capabilities": self.chat_evidence.capabilities(),
            "agent_mode": self.chat_evidence.provider if self.chat_evidence.client else "offline",
            "model": self.chat_evidence.model if self.chat_evidence.client else "offline-extractive",
            "wiki": self.kb.stats(),
            "documents": self.kb.document_catalog(self.source_document_base_url),
            "concepts": self.kb.concept_catalog(),
            "graphs": self.kb.graph_catalog(),
            "github_blob_base_url": self.base_source_url,
            "answer_modes": ["brief", "detailed", "executive"],
            "default_answer_mode": "detailed",
            "prompt_starters": [dict(item) for item in PROMPT_STARTERS],
            "retrieval_corpora": {
                "wiki_documents": len(self.kb.documents),
                "source_documents": len(self.kb.source_documents),
            },
            "obsidian_plugin": {
                "id": "climate-agent-chat",
                "default_server_url": "http://localhost:8501",
            },
        }

    def answer(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        context_path: str | None = None,
        language: str = "en",
        answer_mode: AnswerMode = "detailed",
        context: str | None = None,
    ) -> dict[str, Any]:
        question = question.strip()
        if not question:
            raise ValueError("Question is empty.")
        if answer_mode not in VALID_ANSWER_MODES:
            raise ValueError(f"Unsupported answer mode: {answer_mode}")

        configured_registry = self.kb.registry_database
        if configured_registry:
            from climate_registry.publication import public_revision
            from climate_registry.read_api import RegistryContractError, RegistryUnavailableError
            try:
                revision = public_revision(configured_registry)
            except (RegistryContractError, RegistryUnavailableError, OSError, ValueError):
                self.kb.reload()
            else:
                if revision != self.kb.public_registry_revision or self.kb.public_registry_unavailable:
                    self.kb.reload()
        from .chat_evidence import MEETINGS, RECENT, REFERENCES, URLS
        if self.chat_evidence.client or os.getenv("CLIMATE_CHAT_PROVIDER", "").strip() or context or MEETINGS.search(question) or RECENT.search(question) or URLS.search(question) or (REFERENCES.search(question) and (history or re.search(r"\b(articles?|pages?|notes?|pdf)\b", question, re.I))):
            return self.chat_evidence.answer(question, history=history, context=context,
                language=language, answer_mode=answer_mode, context_path=context_path)

        planned_queries = self._plan_queries(question, history or [], language, answer_mode)
        requested_dates = _requested_dates(question, self.kb.latest_date)
        report_dates = self.kb.reports_in_window(requested_dates)
        hits: list[SearchHit] = []
        retrieval_log: list[dict[str, Any]] = []
        seen_chunks: set[str] = set()
        initial_top_k = 6 if answer_mode == "detailed" else 5
        if report_dates:
            initial_top_k = min(20, max(initial_top_k, len(report_dates) * 2))

        for query in planned_queries:
            round_hits = self.kb.search(query, top_k=initial_top_k, context_path=context_path)
            new_hits = []
            for hit in round_hits:
                if hit.chunk.id in seen_chunks:
                    continue
                seen_chunks.add(hit.chunk.id)
                hits.append(hit)
                new_hits.append(hit)
            retrieval_log.append(
                {
                    "query": query,
                    "hits": [
                        {
                            "path": hit.chunk.path,
                            "heading": hit.chunk.heading,
                            "score": round(hit.score, 3),
                            "corpus": hit.chunk.corpus,
                        }
                        for hit in new_hits
                    ],
                }
            )

        reflection = self._reflect(question, hits, answer_mode)
        if reflection["additional_queries"]:
            for query in reflection["additional_queries"]:
                follow_up_top_k = 5
                if report_dates:
                    follow_up_top_k = min(18, max(follow_up_top_k, len(report_dates) * 2 - 1))
                round_hits = self.kb.search(query, top_k=follow_up_top_k, context_path=context_path)
                new_hits = []
                for hit in round_hits:
                    if hit.chunk.id in seen_chunks:
                        continue
                    seen_chunks.add(hit.chunk.id)
                    hits.append(hit)
                    new_hits.append(hit)
                retrieval_log.append(
                    {
                        "query": query,
                        "hits": [
                            {
                                "path": hit.chunk.path,
                                "heading": hit.chunk.heading,
                                "score": round(hit.score, 3),
                                "corpus": hit.chunk.corpus,
                            }
                            for hit in new_hits
                        ],
                    }
                )

        ranked_hits = self._rank_for_answer(
            question,
            hits,
            context_path=context_path,
            answer_mode=answer_mode,
        )
        synthesis_hits = ranked_hits
        if answer_mode == "executive" and requested_dates:
            coverage_hits = self._window_coverage_hits(requested_dates, ranked_hits)
            cluster_hits = self._theme_cluster_supporting_hits(
                self._theme_clusters(self._timeline_entries(requested_dates, ranked_hits), ranked_hits)
            )
            synthesis_hits = []
            seen_ids: set[str] = set()
            for hit in [*cluster_hits, *coverage_hits, *ranked_hits]:
                if hit.chunk.id in seen_ids:
                    continue
                synthesis_hits.append(hit)
                seen_ids.add(hit.chunk.id)
        elif requested_dates:
            synthesis_hits = self._window_coverage_hits(requested_dates, synthesis_hits)

        max_sources = 10 if answer_mode == "detailed" else 12 if answer_mode == "executive" else 8
        if requested_dates:
            max_sources = max(max_sources, min(18 if answer_mode == "executive" else 14, len(requested_dates) + 4))
        synthesis_pool = synthesis_hits
        if requested_dates:
            requested_date_set = set(requested_dates)
            date_scoped_hits = [
                hit
                for hit in synthesis_hits
                if hit.chunk.date in requested_date_set and hit.chunk.date_metadata.get("content_date_precision") != "month"
                and not _is_boilerplate_heading(hit.chunk.heading)
            ]
            if date_scoped_hits:
                synthesis_pool = date_scoped_hits
        source_hits = synthesis_pool[:max_sources]
        sources = [
            hit.to_source(index, self.base_source_url)
            for index, hit in enumerate(source_hits, start=1)
        ]
        synthesis_selection = synthesis_pool if answer_mode == "executive" else source_hits
        text = self._synthesize(question, synthesis_selection, history or [], language, answer_mode)

        return {
            "text": text,
            "sources": sources,
            "context": self.chat_evidence.frames.save({"ordered": [], "focus": None, "web": {}, "sources": sources,
                "source_order": [{"kind": "wiki", "source": source} for source in sources], "source_focus": None}),
            "capabilities": self.chat_evidence.capabilities(),
            "plan": {
                "sub_queries": planned_queries,
                "reflection": reflection,
                "retrieval_log": retrieval_log,
            },
            "model": self.model if self.client else "offline-extractive",
            "agent_mode": "openai" if self.client else "offline",
            "language": language,
            "answer_mode": answer_mode,
            "retrieval_summary": {
                "wiki_hits": sum(1 for hit in source_hits if hit.chunk.corpus == "wiki"),
                "source_hits": sum(1 for hit in source_hits if hit.chunk.corpus == "source"),
            },
        }

    def _chat(self, messages: list[dict[str, str]], *, temperature: float = 0.0) -> str:
        if self.client is None:
            raise RuntimeError("OpenAI client is not configured.")
        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=temperature,
        )
        return response.choices[0].message.content or ""

    def _plan_queries(
        self,
        question: str,
        history: list[dict[str, str]],
        language: str,
        answer_mode: AnswerMode,
    ) -> list[str]:
        local = self._local_plan(question, answer_mode)
        if self.client is None:
            return local

        history_text = self._render_history(history)
        messages = [
            {
                "role": "system",
                "content": (
                "You plan retrieval for a grounded Markdown RAG system that has both curated wiki notes "
                "and raw weekly source reports. Return JSON only: {\"sub_queries\": [\"...\"]}. "
                "Create 2-4 search queries that cover the user's intent and include canonical English domain terms. "
                "If the user wants detail or an executive brief, include a raw-source-oriented query "
                "and a date-coverage-oriented query when the prompt spans a period."
            ),
        },
            {
                "role": "user",
                "content": (
                    f"Language: {language}\n"
                    f"Answer mode: {answer_mode}\n"
                    f"Recent conversation:\n{history_text or '(none)'}\n\n"
                    f"Question: {question}\n"
                    "The corpus covers climate risk, natural catastrophe insurance, "
                    "actuarial research, ISSB/IFRS S2, IAIS, FSB, Swiss Re, "
                    "parametric insurance, protection gaps, and raw weekly monitoring reports."
                ),
            },
        ]
        try:
            payload = _safe_json_loads(self._chat(messages, temperature=0.0))
            values = payload.get("sub_queries", []) if isinstance(payload, dict) else []
            planned = self._unique_queries([str(item) for item in values] + local, 4)
            return planned or local
        except Exception:
            return local

    def _local_plan(self, question: str, answer_mode: AnswerMode) -> list[str]:
        expanded = _expand_query(question, self.kb.latest_date)
        queries = [question, expanded]
        lower = question.lower()
        window_dates = _window_dates(question, self.kb.latest_date)
        if window_dates:
            date_span = f"{window_dates[0]} through {window_dates[-1]}"
            queries.append(f"Climate Monitor weekly report summaries {date_span}")
            if answer_mode == "detailed":
                queries.append(f"Climate Monitor raw weekly reports highlights figures dates {date_span}")
        if any(term in lower for term in ["latest", "current", "recent"]):
            queries.append(f"{self.kb.latest_date} latest Climate Monitor summary")
        if _asks_report_summary(question):
            queries.append("Climate Monitor weekly report summary highlights")
        if "compare" in lower or "difference" in lower or "distinguish" in lower:
            queries.append("climate risk frameworks comparison IAIS FSB ISSB TCFD TNFD")
        if answer_mode == "detailed":
            queries.append(f"{question} raw source detailed evidence figures dates")
        if answer_mode == "executive":
            queries.append(f"{question} executive brief major themes coverage insurance implications")
            queries.append(f"{question} raw source executive brief figures dates")
        return self._unique_queries(queries, 4)

    @staticmethod
    def _unique_queries(values: list[str], limit: int) -> list[str]:
        seen: set[str] = set()
        output: list[str] = []
        for value in values:
            query = re.sub(r"\s+", " ", value).strip()
            if not query:
                continue
            key = query.lower()
            if key in seen:
                continue
            seen.add(key)
            output.append(query)
            if len(output) >= limit:
                break
        return output

    def _reflect(
        self,
        question: str,
        hits: list[SearchHit],
        answer_mode: AnswerMode,
    ) -> dict[str, Any]:
        requested_dates = _requested_dates(question, self.kb.latest_date)
        if not hits:
            return {
                "decision": "continue",
                "reason": "No evidence found on the first pass; broadened to the wiki index and raw weekly reports.",
                "additional_queries": ["climate risk insurance actuarial wiki index raw source report"],
            }

        top_paths = {hit.chunk.path for hit in hits[:5]}
        source_hits = [hit for hit in hits[:6] if hit.chunk.corpus == "source"]
        if answer_mode in {"detailed", "executive"} and not source_hits:
            return {
                "decision": "continue",
                "reason": "This answer mode wants raw evidence, but the first pass was mostly curated wiki notes.",
                "additional_queries": [f"{question} primary source report figures dates"],
            }

        if requested_dates:
            report_dates = self.kb.reports_in_window(requested_dates)
            covered_dates = {
                hit.chunk.date
                for hit in hits
                if hit.chunk.date in set(report_dates) and not _is_boilerplate_heading(hit.chunk.heading)
            }
            if report_dates and len(covered_dates) < min(len(report_dates), 4):
                return {
                    "decision": "continue",
                    "reason": "A date-range question needs broader weekly-report coverage across the requested window.",
                    "additional_queries": [
                        f"Climate Monitor weekly report summaries {requested_dates[0]} through {requested_dates[-1]}"
                    ],
                }

        if len(top_paths) == 1 and "index.md" not in next(iter(top_paths), ""):
            return {
                "decision": "continue",
                "reason": "Evidence is concentrated in one page; adding index context for cross-links.",
                "additional_queries": [f"{question} wiki index related topics"],
            }

        return {
            "decision": "synthesize",
            "reason": "Retrieved evidence covers multiple relevant chunks.",
            "additional_queries": [],
        }

    def _rank_for_answer(
        self,
        question: str,
        hits: list[SearchHit],
        *,
        context_path: str | None = None,
        answer_mode: AnswerMode,
    ) -> list[SearchHit]:
        if not hits:
            return []

        expanded_tokens = set(_tokens(_expand_query(question, self.kb.latest_date)))
        normalized_context_path = (context_path or "").lstrip("/")
        context_title = _context_title_from_path(normalized_context_path)
        requested_dates = _requested_dates(question, self.kb.latest_date)
        asks_report_summary = _asks_report_summary(question)

        def corpus_bonus(hit: SearchHit) -> float:
            if hit.chunk.corpus == "source":
                if answer_mode == "detailed":
                    return 1.6
                if answer_mode == "executive":
                    return 1.2
                return 1.0
            if hit.chunk.type == "topic":
                return 0.9
            if hit.chunk.type == "daily":
                return 0.3
            return 0.1

        def answer_score(hit: SearchHit) -> float:
            overlap = len(expanded_tokens & set(hit.chunk.tokens))
            context_bonus = 0.0
            if normalized_context_path and hit.chunk.path == normalized_context_path:
                context_bonus += 6.0
            if context_title and hit.chunk.corpus == "source" and hit.chunk.title == context_title:
                context_bonus += 4.5
            date_bonus = 0.0
            if requested_dates and hit.chunk.date in set(requested_dates) and hit.chunk.date_metadata.get("content_date_precision") != "month":
                date_bonus += 3.0
            if asks_report_summary and hit.chunk.type == "daily":
                date_bonus += 2.0
            if asks_report_summary and _heading_key(hit.chunk.heading) in {"summary", "executive summary"}:
                date_bonus += 2.5
            if _is_boilerplate_heading(hit.chunk.heading):
                date_bonus -= 10.0
            return hit.score + overlap + corpus_bonus(hit) + context_bonus + date_bonus

        ranked = sorted(hits, key=answer_score, reverse=True)

        if requested_dates and asks_report_summary:
            selected: list[SearchHit] = []
            selected_ids: set[str] = set()
            for requested_date in requested_dates:
                candidates = [
                    hit
                    for hit in ranked
                    if hit.chunk.date == requested_date and hit.chunk.date_metadata.get("content_date_precision") != "month" and hit.chunk.id not in selected_ids
                ]
                if not candidates:
                    continue

                def coverage_key(hit: SearchHit) -> tuple[int, int, float]:
                    heading = _heading_key(hit.chunk.heading)
                    summary_rank = 0
                    if heading == "summary":
                        summary_rank = 3
                    elif heading == "executive summary":
                        summary_rank = 2
                    elif _is_boilerplate_heading(hit.chunk.heading):
                        summary_rank = -3
                    corpus_rank = 1 if hit.chunk.path.startswith("wiki/") else 0
                    return (summary_rank, corpus_rank, answer_score(hit))

                best = max(candidates, key=coverage_key)
                selected.append(best)
                selected_ids.add(best.chunk.id)

            remainder = [hit for hit in ranked if hit.chunk.id not in selected_ids]
            ranked = selected + remainder

        if not normalized_context_path:
            return ranked

        context_hits = [hit for hit in ranked if hit.chunk.path == normalized_context_path]
        raw_context_hits = [
            hit
            for hit in ranked
            if hit.chunk.corpus == "source" and hit.chunk.title == context_title
        ]
        pinned_ids = {hit.chunk.id for hit in context_hits + raw_context_hits}
        non_context_hits = [hit for hit in ranked if hit.chunk.id not in pinned_ids]
        return context_hits + raw_context_hits + non_context_hits

    @staticmethod
    def _daily_page_path(day: str, corpus: CorpusType) -> str:
        return f"{corpus}/climate-monitor-{day}.md"

    def _daily_hit_candidates(
        self,
        requested_date: str,
        hits: list[SearchHit],
        *,
        corpus: CorpusType,
    ) -> list[SearchHit]:
        path = self._daily_page_path(requested_date, corpus)
        candidates = [
            hit
            for hit in hits
            if hit.chunk.date == requested_date and hit.chunk.path == path
        ]
        if candidates:
            return candidates

        fallback_candidates = [
            hit
            for hit in hits
            if hit.chunk.date == requested_date and hit.chunk.corpus == corpus
            and hit.chunk.date_metadata.get("content_date_precision") != "month"
        ]
        if fallback_candidates:
            return fallback_candidates

        chunk_candidates = [
            chunk
            for chunk in self.kb.chunks
            if chunk.date == requested_date and chunk.path == path
        ]
        return [
            SearchHit(chunk=chunk, score=0.0, reason="window coverage fallback", ranked=False)
            for chunk in chunk_candidates
        ]

    def _best_daily_wiki_hit(self, requested_date: str, hits: list[SearchHit]) -> SearchHit | None:
        candidates = self._daily_hit_candidates(requested_date, hits, corpus="wiki")
        if not candidates:
            return None

        def sort_key(hit: SearchHit) -> tuple[int, float]:
            heading = _heading_key(hit.chunk.heading)
            summary_rank = 0
            if heading == "summary":
                summary_rank = 4
            elif heading == "executive summary":
                summary_rank = 3
            elif _is_boilerplate_heading(hit.chunk.heading):
                summary_rank = -3
            return (summary_rank, hit.score)

        return max(candidates, key=sort_key)

    def _best_daily_source_hit(self, requested_date: str, hits: list[SearchHit]) -> SearchHit | None:
        candidates = self._daily_hit_candidates(requested_date, hits, corpus="source")
        candidates = [hit for hit in candidates if not _is_boilerplate_heading(hit.chunk.heading)]
        if not candidates:
            return None

        def sort_key(hit: SearchHit) -> tuple[int, float]:
            heading = _heading_key(hit.chunk.heading)
            preferred = 1 if heading in {"summary", "executive summary"} else 0
            return (preferred, hit.score)

        return max(candidates, key=sort_key)

    def _window_coverage_hits(self, requested_dates: list[str], hits: list[SearchHit]) -> list[SearchHit]:
        if not requested_dates:
            return hits

        pinned: list[SearchHit] = []
        pinned_ids: set[str] = set()
        for requested_date in requested_dates:
            for hit in (
                self._best_daily_wiki_hit(requested_date, hits),
                self._best_daily_source_hit(requested_date, hits),
            ):
                if hit is None or hit.chunk.id in pinned_ids:
                    continue
                pinned.append(hit)
                pinned_ids.add(hit.chunk.id)

        remainder = [hit for hit in hits if hit.chunk.id not in pinned_ids]
        return pinned + remainder

    def _timeline_entries(self, requested_dates: list[str], hits: list[SearchHit]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for requested_date in requested_dates:
            wiki_hit = self._best_daily_wiki_hit(requested_date, hits)
            source_hit = self._best_daily_source_hit(requested_date, hits)
            concepts = self.kb.document_concepts.get(wiki_hit.chunk.path, []) if wiki_hit is not None else []
            summary_text = ""
            if wiki_hit is not None:
                summary_text = _summary_excerpt(wiki_hit.chunk.text, 220)
            elif source_hit is not None:
                summary_text = _summary_excerpt(source_hit.chunk.text, 220)
            else:
                summary_text = "No retrieved evidence was selected for this report date."
            entries.append(
                {
                    "date": requested_date,
                    "wiki_hit": wiki_hit,
                    "source_hit": source_hit,
                    "summary": summary_text,
                    "has_evidence": bool(wiki_hit or source_hit),
                    "concepts": concepts,
                }
            )
        return entries

    def _clusterable_concepts(self, entry: dict[str, Any]) -> list[tuple[str, str]]:
        values: list[tuple[str, str]] = []
        for concept in entry.get("concepts", []):
            label = str(concept.get("label", "")).strip()
            concept_type = str(concept.get("type", "")).strip()
            if not label or concept_type == "geography":
                continue
            values.append((label, concept_type or "topic"))
        return values

    @staticmethod
    def _label_mention_score(label: str, hit: SearchHit) -> int:
        label_lower = label.casefold()
        score = 0
        if label_lower in hit.chunk.heading.casefold():
            score += 4
        if label_lower in hit.chunk.title.casefold():
            score += 3
        if label_lower in hit.chunk.text.casefold():
            score += 2
        return score

    def _theme_clusters(self, entries: list[dict[str, Any]], hits: list[SearchHit]) -> list[ThemeCluster]:
        buckets: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if not entry.get("has_evidence"):
                continue
            for label, concept_type in self._clusterable_concepts(entry):
                bucket = buckets.setdefault(
                    label,
                    {
                        "concept_type": concept_type,
                        "entries": [],
                        "days": set(),
                        "raw_source_days": set(),
                    },
                )
                bucket["entries"].append(entry)
                bucket["days"].add(entry["date"])
                if entry.get("source_hit") is not None:
                    bucket["raw_source_days"].add(entry["date"])

        if not buckets:
            return []

        minimum_days = 2 if len(entries) >= 10 else 1
        type_bonus = {
            "topic": 2.2,
            "framework": 1.8,
            "program": 1.5,
            "organization": 1.0,
        }

        clusters: list[ThemeCluster] = []
        for label, bucket in buckets.items():
            days = sorted(bucket["days"])
            if len(days) < minimum_days:
                continue

            cluster_entries = bucket["entries"]
            wiki_candidates = [
                hit
                for hit in [entry["wiki_hit"] for entry in cluster_entries if entry.get("wiki_hit") is not None]
            ]
            source_candidates = [
                hit
                for hit in hits
                if hit.chunk.corpus == "source" and hit.chunk.date in bucket["days"]
            ]

            wiki_hit = max(
                wiki_candidates,
                key=lambda hit: (
                    self._label_mention_score(label, hit),
                    hit.score,
                ),
                default=None,
            )
            source_hit = max(
                source_candidates,
                key=lambda hit: (
                    self._label_mention_score(label, hit),
                    0 if _heading_key(hit.chunk.heading) in {"summary", "executive summary"} else 2,
                    0 if _is_boilerplate_heading(hit.chunk.heading) else 1,
                    hit.score,
                ),
                default=None,
            )

            source_mention = self._label_mention_score(label, source_hit) if source_hit is not None else 0
            summary_seed = source_hit if source_hit is not None and source_mention > 0 else (wiki_hit or source_hit)
            summary = _summary_excerpt(summary_seed.chunk.text, 220) if summary_seed is not None else ""
            raw_signal = _summary_excerpt(source_hit.chunk.text, 180) if source_hit is not None and source_mention > 0 else ""

            clusters.append(
                ThemeCluster(
                    label=label,
                    concept_type=bucket["concept_type"],
                    days=days,
                    report_days=len(days),
                    raw_source_days=len(bucket["raw_source_days"]),
                    summary=summary or "No cluster summary was available.",
                    raw_signal=raw_signal,
                    wiki_hit=wiki_hit,
                    source_hit=source_hit,
                )
            )

        if not clusters:
            return []

        def cluster_score(cluster: ThemeCluster) -> tuple[float, int, str]:
            score = (
                cluster.report_days * 3.0
                + cluster.raw_source_days * 1.2
                + type_bonus.get(cluster.concept_type, 0.8)
            )
            return (score, cluster.report_days, cluster.label.casefold())

        clusters.sort(key=cluster_score, reverse=True)
        return clusters[:5]

    def _theme_cluster_lines(self, clusters: list[ThemeCluster]) -> list[str]:
        if not clusters:
            return ["- No recurring themes could be extracted from the requested window."]

        lines: list[str] = []
        for cluster in clusters:
            days_preview = ", ".join(cluster.days[:6])
            if len(cluster.days) > 6:
                days_preview += ", ..."
            lines.append(
                f"- {cluster.label} ({cluster.concept_type}) | {cluster.report_days} report(s) | dates: {days_preview}"
            )
            lines.append(f"  Summary: {cluster.summary}")
            if cluster.raw_signal:
                lines.append(f"  Raw signal: {cluster.raw_signal}")
        return lines

    def _theme_cluster_supporting_hits(self, clusters: list[ThemeCluster]) -> list[SearchHit]:
        hits: list[SearchHit] = []
        seen_ids: set[str] = set()
        for cluster in clusters:
            for hit in (cluster.wiki_hit, cluster.source_hit):
                if hit is None or hit.chunk.id in seen_ids:
                    continue
                hits.append(hit)
                seen_ids.add(hit.chunk.id)
        return hits

    def _format_executive_context(self, question: str, hits: list[SearchHit]) -> str:
        requested_dates = _requested_dates(question, self.kb.latest_date)
        if not requested_dates:
            return (
                "Question:\n"
                f"{question}\n\n"
                "Supporting Evidence Blocks:\n"
                f"{self._format_evidence(hits[: min(12, len(hits))], 'detailed')}"
            )

        report_dates = self.kb.reports_in_window(requested_dates)
        entries = self._timeline_entries(report_dates, hits)
        clusters = self._theme_clusters(entries, hits)
        raw_source_reports = sum(1 for entry in entries if entry["source_hit"] is not None)
        reports_with_evidence = sum(1 for entry in entries if entry["has_evidence"])

        timeline_lines = []
        for entry in entries:
            raw_signal = ""
            if entry["source_hit"] is not None:
                raw_signal = f" | raw source: {_shorten(entry['source_hit'].chunk.text, 150)}"
            timeline_lines.append(f"- {entry['date']}: {entry['summary']}{raw_signal}")

        cluster_lines = self._theme_cluster_lines(clusters)

        coverage_lines = [
            f"Coverage window: {requested_dates[0]} to {requested_dates[-1]}",
            f"Reports with evidence: {reports_with_evidence}",
            f"Raw source reports: {raw_source_reports}",
            f"Report dates: {', '.join(report_dates) if report_dates else 'none available'}",
        ]

        supporting_hits = self._theme_cluster_supporting_hits(clusters)
        if len(supporting_hits) < 12:
            seen_ids = {hit.chunk.id for hit in supporting_hits}
            for hit in hits:
                if hit.chunk.id in seen_ids:
                    continue
                supporting_hits.append(hit)
                seen_ids.add(hit.chunk.id)
                if len(supporting_hits) >= 12:
                    break
        return (
            "Question:\n"
            f"{question}\n\n"
            "Date Coverage:\n"
            f"{chr(10).join(coverage_lines)}\n\n"
            "Theme Clusters:\n"
            f"{chr(10).join(cluster_lines)}\n\n"
            "Report-by-Report Notes:\n"
            f"{chr(10).join(timeline_lines)}\n\n"
            "Supporting Evidence Blocks:\n"
            f"{self._format_evidence(supporting_hits, 'detailed')}"
        )

    def _synthesize(
        self,
        question: str,
        hits: list[SearchHit],
        history: list[dict[str, str]],
        language: str,
        answer_mode: AnswerMode,
    ) -> str:
        if not hits:
            from .chat_evidence import verification_guidance
            return (
                "I could not find enough evidence in the current Climate Monitor corpus to answer this question. "
                "Try a more specific topic such as secondary perils, IFRS S2, IAIS, "
                "parametric insurance, the nat-cat protection gap, or a specific report date.\n\n"
                + verification_guidance(question, [])
            )

        if self.client is None:
            return self._offline_answer(question, hits, language, answer_mode)

        evidence = self._format_executive_context(question, hits) if answer_mode == "executive" else self._format_evidence(hits, answer_mode)
        history_text = self._render_history(history)
        requested_dates = _requested_dates(question, self.kb.latest_date)
        system = (
            "You are an agentic assistant for the Climate Monitor Wiki. "
            "Answer only from the supplied evidence. "
            "If the evidence is incomplete, say what is missing. "
            "Cite every material claim using bracket citations like [1] or [2]. "
            "Do not invent sources, dates, figures, or URLs."
        )
        user_instruction = answer_mode_instruction(answer_mode)
        if requested_dates and _asks_report_summary(question):
            user_instruction += (
                f" This is a date-window weekly-report summary request. Cover the window from "
                f"{requested_dates[0]} to {requested_dates[-1]}, mention the available report dates explicitly, "
                "and do not invent reports for intervening days."
            )

        user = (
            "Answer language: English\n"
            f"Answer mode: {answer_mode}\n"
            f"Recent conversation:\n{history_text or '(none)'}\n\n"
            f"Question: {question}\n\n"
            f"Evidence:\n{evidence}\n\n"
            f"{user_instruction}"
        )
        try:
            return self._chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=self.temperature,
            ).strip()
        except Exception as exc:
            fallback = self._offline_answer(question, hits, language, answer_mode)
            return f"{fallback}\n\n(OpenAI synthesis failed, so this answer used offline extraction: {exc})"

    def _format_evidence(self, hits: list[SearchHit], answer_mode: AnswerMode) -> str:
        blocks: list[str] = []
        used_chars = 0
        block_limit = 1500 if answer_mode in {"detailed", "executive"} else 1000
        char_limit = (
            MAX_EVIDENCE_CHARS_DETAILED if answer_mode in {"detailed", "executive"} else MAX_EVIDENCE_CHARS_BRIEF
        )
        for index, hit in enumerate(hits, start=1):
            source_urls = "\n".join(f"URL: {url}" for url in hit.chunk.urls[:4])
            from climate_registry.wiki import public_date
            display_date = public_date(hit.chunk.date, hit.chunk.date_metadata.get("content_date_precision"))
            block = (
                f"[{index}] {hit.chunk.corpus.upper()} | {hit.chunk.path} | {hit.chunk.heading} | {display_date}\n"
                f"{_evidence_excerpt(hit.chunk.text, block_limit, citation_text=hit.chunk.markdown)}\n"
                f"{source_urls}".strip()
            )
            used_chars += len(block)
            if used_chars > char_limit:
                break
            blocks.append(block)
        return "\n\n".join(blocks)

    def _offline_executive_answer(self, question: str, hits: list[SearchHit]) -> str:
        requested_dates = _requested_dates(question, self.kb.latest_date)
        if not requested_dates:
            leading = hits[0].chunk
            overview = _shorten(leading.text, 420)
            approved_quote = _approved_monthly_pdf_quote(leading, 1, len(overview))
            lines = [
                "I found relevant evidence, but no OpenAI API key is configured, so this is a structured extractive report.",
                "",
                "Executive Summary:",
                approved_quote or overview,
                "",
                "Major Themes:",
            ]
            for index, hit in enumerate(hits[:5], start=1):
                preview = _evidence_excerpt(hit.chunk.text, 220, citation_text=hit.chunk.markdown)
                quote = _approved_monthly_pdf_quote(hit.chunk, index, len(preview))
                if quote is not None:
                    if index == 1:
                        quote = f"See the cited source. [{index}]"
                    lines.extend([f"- {hit.chunk.path}:", quote])
                else:
                    lines.append(f"- [{index}] {hit.chunk.path}: {preview}")
            lines.append("")
            lines.append("Set OPENAI_API_KEY in .env to enable synthesized reports.")
            return "\n".join(lines)

        report_dates = self.kb.reports_in_window(requested_dates)
        entries = self._timeline_entries(report_dates, hits)
        clusters = self._theme_clusters(entries, hits)
        raw_source_reports = sum(1 for entry in entries if entry["source_hit"] is not None)
        reports_with_evidence = sum(1 for entry in entries if entry["has_evidence"])
        cluster_lines = self._theme_cluster_lines(clusters)

        notable_signal_lines: list[str] = []
        for cluster in clusters:
            source_hit = cluster.source_hit
            if source_hit is None:
                continue
            notable_signal_lines.append(
                f"- {cluster.label}: {_shorten(source_hit.chunk.text, 220)}"
            )
            if len(notable_signal_lines) >= 6:
                break
        if not notable_signal_lines:
            notable_signal_lines = ["- No raw-source-only signals were available in the selected window."]

        summary_seed = [entry["summary"] for entry in entries if entry["has_evidence"]][:3]
        summary_text = " ".join(summary_seed) if summary_seed else "No reports were available in the selected window."
        lines = [
            "I found relevant evidence, but no OpenAI API key is configured, so this is a structured extractive report.",
            "",
            "Executive Summary:",
            (
                f"The requested window runs from {requested_dates[0]} to {requested_dates[-1]}. "
                f"The current corpus has {reports_with_evidence} report(s) with evidence, "
                f"including raw source support for {raw_source_reports} report(s). {_shorten(summary_text, 520)}"
            ),
            "",
            "Major Themes:",
            *cluster_lines,
            "",
            "Date Coverage:",
            f"- Coverage window: {requested_dates[0]} to {requested_dates[-1]}",
            f"- Reports with evidence: {reports_with_evidence}",
            f"- Raw source reports: {raw_source_reports}",
            f"- Report dates: {', '.join(report_dates) if report_dates else 'none available'}",
        ]
        lines.extend(
            [
                "",
                "Notable Signals:",
                *notable_signal_lines,
                "",
                "Report-by-Report Coverage:",
            ]
        )
        for entry in entries:
            lines.append(f"- {entry['date']}: {entry['summary']}")
        lines.extend(
            [
                "",
                "Gaps and Caveats:",
                "- This answer is extractive and based only on the current local corpus.",
                "- Set OPENAI_API_KEY in .env to enable synthesized reports.",
            ]
        )
        return "\n".join(lines)

    def _offline_answer(
        self,
        question: str,
        hits: list[SearchHit],
        language: str,
        answer_mode: AnswerMode,
    ) -> str:
        del language  # Current offline mode is English-only in practice.
        from .article_citations import approved_pdf_publication_month, approved_publication_answer, publication_source

        if (answer_mode in {"brief", "executive"} and hits
                and approved_pdf_publication_month(hits[0].chunk.date_metadata, hits[0].chunk.path)
                and not _requested_dates(question, self.kb.latest_date)):
            # A source-focused answer can use the original preview allowance for approved evidence.
            # Generic index previews add no facts about this report.
            evidence_hits = hits[:5]
            limit = 240 if answer_mode == "brief" else 220
            budget = sum(len(hit.preview(limit)) for hit in evidence_hits)
            if answer_mode == "executive":
                budget += len(_shorten(hits[0].chunk.text, 420))
            records = {str(index): publication_source({**hit.chunk.date_metadata, "path": hit.chunk.path},
                hit.chunk.document_title, _approved_pdf_observation_summary(hit.chunk.markdown))
                for index, hit in enumerate(evidence_hits, start=1)
                if hit.chunk.date_metadata.get("published_candidate_sha256")
                and hit.chunk.path.startswith("wiki/registry-source-observation-pdf-article-occurrence-")}
            return approved_publication_answer(records, budget)

        if answer_mode == "brief":
            lines = [
                "I found relevant evidence, but no OpenAI API key is configured, so this is a concise extractive answer.",
                "",
                "Key evidence:",
            ]
            for index, hit in enumerate(hits[:5], start=1):
                corpus = "raw source" if hit.chunk.corpus == "source" else "wiki"
                preview = hit.preview(240)
                quote = _approved_monthly_pdf_quote(hit.chunk, index, len(preview))
                if quote is not None:
                    lines.extend([f"- {hit.chunk.title}:", quote])
                else:
                    lines.append(f"- [{index}] ({corpus}) {hit.chunk.title}: {preview}")
            lines.append("")
            lines.append("Set OPENAI_API_KEY in .env to enable synthesized answers.")
            return "\n".join(lines)

        if answer_mode == "executive":
            return self._offline_executive_answer(question, hits)

        requested_dates = _requested_dates(question, self.kb.latest_date)
        if requested_dates and _asks_report_summary(question):
            report_dates = set(self.kb.reports_in_window(requested_dates))
            lines = [
                "I found relevant evidence, but no OpenAI API key is configured, so this is a detailed extractive answer.",
                "",
                f"Coverage window: {requested_dates[0]} to {requested_dates[-1]}",
                "",
                "Report-by-report summary:",
            ]
            used_dates: set[str] = set()
            for hit in hits:
                if hit.chunk.date not in report_dates or hit.chunk.date in used_dates or hit.chunk.date_metadata.get("content_date_precision") == "month":
                    continue
                if _is_boilerplate_heading(hit.chunk.heading):
                    continue
                used_dates.add(hit.chunk.date)
                lines.append(
                    f"- {hit.chunk.date}: "
                    f"{_evidence_excerpt(hit.chunk.text, 360, citation_text=hit.chunk.markdown)}"
                )

            source_hits = [hit for hit in hits if hit.chunk.corpus == "source" and hit.chunk.date in report_dates]
            if source_hits:
                lines.extend(
                    [
                        "",
                        f"Raw source coverage: {len({hit.chunk.date for hit in source_hits})} report(s) in the window have raw-source evidence in the selected set.",
                    ]
                )
            lines.append("")
            lines.append("Set OPENAI_API_KEY in .env to enable synthesized detailed answers.")
            return "\n".join(lines)

        leading = hits[0]
        direct = _shorten(leading.chunk.text, 520)
        evidence_hits = hits[:8]
        previews = [hit.preview(420) for hit in evidence_hits]
        budget = len(direct) + sum(map(len, previews))
        month = approved_pdf_publication_month(leading.chunk.date_metadata, leading.chunk.path)
        if month:
            direct = f"Published in {month}. See the cited source for the full approved summary. [1]"
        exact_title = _strip_markdown(question).casefold() == (leading.chunk.document_title or "").casefold()
        if (self.kb._approved_dates
                and leading.chunk.path.startswith("wiki/registry-source-observation-pdf-article-occurrence-")
                and leading.chunk.date_metadata.get("published_candidate_sha256")
                and (month or exact_title)):
            matches = {chunk.date_metadata.get("published_candidate_sha256") for chunk in self.kb.chunks
                if chunk.path.startswith("wiki/registry-source-observation-pdf-article-occurrence-")
                and (chunk.document_title or "").casefold() == (leading.chunk.document_title or "").casefold()}
            if len(matches) == 1:
                summary = _approved_pdf_observation_summary(leading.chunk.markdown)
                if summary:
                    citation = " [1]"
                    if len(summary) + len(citation) > budget:
                        if month:
                            summary = f"Published in {month}. See the cited source for the full approved summary."
                        else:
                            citation += " (Approved summary shortened. See the cited source for the full summary.)"
                            summary = _shorten(summary, budget - len(citation) - 3)
                    elif month and not exact_title:
                        date_line = f"\nPublished in {month}. [1]"
                        if len(summary) + len(citation) + len(date_line) <= budget:
                            citation += date_line
                    direct = summary + citation
                    extra = len(direct) + sum(map(len, previews)) - budget
                    # Reuse the leading source's repeated preview first, then the least relevant previews.
                    for position in (0, *range(len(previews) - 1, 0, -1)):
                        if extra <= 0:
                            break
                        preview = previews[position]
                        limit = len(preview) - extra
                        previews[position] = _shorten(preview, limit - 3) if limit > 3 else ""
                        extra -= len(preview) - len(previews[position])
        lines = [
            "I found relevant evidence, but no OpenAI API key is configured, so this is a detailed extractive answer.",
            "",
            "Direct answer:",
            direct,
            "",
            "Detailed evidence:",
        ]
        for index, (hit, preview) in enumerate(zip(evidence_hits, previews), start=1):
            corpus = "raw source" if hit.chunk.corpus == "source" else "wiki"
            if approved_pdf_publication_month(hit.chunk.date_metadata, hit.chunk.path):
                pointer = "See the cited source for the full approved summary."
                preview = pointer if len(pointer) <= len(preview) else ""
            lines.append(
                f"- [{index}] ({corpus}) {hit.chunk.path} | {hit.chunk.heading}: "
                f"{preview}"
            )
        source_hits = [hit for hit in evidence_hits if hit.chunk.corpus == "source"]
        if source_hits:
            lines.extend(
                [
                    "",
                    f"Raw source coverage: {len(source_hits)} of the top {min(len(hits), 8)} evidence blocks came from sources/.",
                ]
            )
        lines.append("")
        lines.append("Set OPENAI_API_KEY in .env to enable synthesized detailed answers.")
        return "\n".join(lines)

    @staticmethod
    def _render_history(history: list[dict[str, str]]) -> str:
        rendered: list[str] = []
        for item in history[-8:]:
            role = item.get("role", "")
            content = item.get("content", "")
            if role not in {"user", "assistant"} or not content:
                continue
            rendered.append(f"{role}: {content}")
        text = "\n".join(rendered)
        if len(text) > MAX_HISTORY_CHARS:
            text = text[-MAX_HISTORY_CHARS:]
        return text
