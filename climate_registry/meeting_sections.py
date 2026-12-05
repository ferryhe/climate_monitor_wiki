"""Bind generated Dates sections to exact approved Registry records."""
from collections import Counter
import re


DATES_WIKI_PAGE = "registry-meetings.md"
_MARKER = "<!-- registry-meeting-v1 "
_REFERENCE = re.compile(r"<!-- registry-meeting-v1 (meeting|pdf_meeting) ([A-Za-z0-9_-]{1,128}) ([0-9a-f]{64}) -->")
_HEADING = re.compile(r"^## (.+)$", re.M)


def meeting_wiki_section(title, blocks, reference):
    lines = [title.replace(_MARKER, "&lt;" + _MARKER[1:])]
    for line in "\n".join(blocks).splitlines():
        # Only the renderer can produce a section or its version marker.
        if re.match(r"^\s*#", line):
            line = re.sub(r"^(\s*)#", r"\1\\#", line, count=1)
        lines.append(line.replace(_MARKER, "&lt;" + _MARKER[1:]))
    if reference:
        marker = _MARKER + "{entity_kind} {entity_id} {candidate_sha256} -->".format(**reference)
        if _REFERENCE.fullmatch(marker):
            lines.append(marker)
    return lines


def meeting_wiki_sections(markdown):
    """Return heading, exact visible text and an unambiguous approved binding."""
    headings = list(_HEADING.finditer(markdown))
    sections = []
    references = Counter()
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        section = markdown[heading.start():end].rstrip()
        body, _, marker = section.rpartition("\n")
        match = _REFERENCE.fullmatch(marker)
        reference = None
        if match and _MARKER not in body:
            kind, identity, sha = match.groups()
            reference = (kind, identity, sha)
            references[reference[:2]] += 1
            section = body
        sections.append((heading[1].strip(), section, reference))
    return [(title, body, dict(zip(("entity_kind", "entity_id", "published_candidate_sha256"), reference))
        if reference and references[reference[:2]] == 1 else {})
        for title, body, reference in sections]


def without_meeting_markers(markdown):
    return "\n".join(line for line in markdown.split("\n") if not _REFERENCE.fullmatch(line))
