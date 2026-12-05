"""Source-linked actual dates for the IPCC plenary resumption."""

import base64
import hashlib
import re
from datetime import date, timedelta
from urllib.parse import urlsplit

from .acquisition_review import timestamp
from .capture import extract_html, extract_pdf

IPCC_RESUMPTION = "official_ipcc_resumption"
BEIJING_TIMEZONE = "Asia/Shanghai"


def _read_capture(capture, *, host, path_prefix):
    fields = {"requested_url", "final_url", "captured_at", "status", "bytes_base64", "sha256"}
    if not isinstance(capture, dict) or set(capture) != fields or capture["status"] != 200:
        raise ValueError("resumed IPCC session needs each original successful source capture")
    requested = capture["requested_url"]
    if not isinstance(requested, str) or requested != capture["final_url"]:
        raise ValueError("resumed IPCC session requires exact source URLs without redirects")
    url = urlsplit(requested)
    if (url.scheme != "https" or url.netloc != host or not url.path.startswith(path_prefix)
            or url.query or url.fragment):
        raise ValueError("resumed IPCC session source does not match its publisher and path")
    timestamp(capture["captured_at"])
    body = base64.b64decode(capture["bytes_base64"], validate=True)
    if hashlib.sha256(body).hexdigest() != capture["sha256"]:
        raise ValueError("resumed IPCC session source bytes differ from their SHA")
    return body


def verify_ipcc_resumption(target, entry, parse_dates):
    from .fetch import FetchFailure

    identity = entry["source_identity"]
    original, capture = target["fields"], entry["capture"]
    name = original.get("name") or ""
    event = re.fullmatch(r"Resumed (\d+)(?:st|nd|rd|th) Session of the IPCC \(IPCC-\1\), virtual", name)
    if (set(identity) != {"kind", "original_capture", "schedule_capture", "actual_capture"}
            or target["entity_kind"] != "pdf_meeting" or target["check_kind"] != "meetings" or not event):
        raise ValueError("cross-source dates apply only to the original virtual IPCC plenary resumption")
    origin, letter, actual = (identity[key] for key in ("original_capture", "schedule_capture", "actual_capture"))
    try:
        original_html = _read_capture(origin, host="twn.my", path_prefix="/title2/climate/info.service/")
        letter_pdf = _read_capture(letter, host="extranet.wmo.int", path_prefix="/edistrib_exped/grp_prs/_en/IPCC%20Copy%20letters/")
        actual_html = _read_capture(actual, host="www.cma.gov.cn", path_prefix="/2011xwzx/")
        twn = " ".join(extract_html(original_html, base_url=origin["final_url"], charset="iso-8859-1").split())
        wmo = " ".join(extract_pdf(letter_pdf).split())
        cma = extract_html(actual_html, base_url=actual["final_url"], charset="utf-8")
    except FetchFailure as exc:
        raise ValueError("could not extract the retained resumed IPCC session sources") from exc
    if (origin["requested_url"] != target["source_url"] or original.get("source_urls") != [target["source_url"]]
            or any(actual[key] != capture[key] for key in ("requested_url", "final_url", "captured_at"))
            or cma != capture["text"]):
        raise ValueError("resumed IPCC session captures must bind the original PDF link and the actual participant report")

    session = event[1]
    day_range = r"\d{1,2}(?:-| to )\d{1,2} [A-Za-z]+ 20\d{2}"
    original_schedule = re.search(
        rf"the IPCC Secretariat, on behalf of the IPCC Chair, informed delegates to reserve "
        rf"({day_range}) for the resumed {session}(?:st|nd|rd|th) session, which will be held virtually\.", twn)
    planned = re.search(
        rf"the resumed [A-Za-z-]+ Session of the IPCC \(IPCC-{session}\), which will take place virtually from "
        rf"({day_range})\. The resumed session constitutes a continuation of the Session that was suspended\.", wmo)
    if not (re.search(rf"\(IPCC-{session}\), held from", twn) and original_schedule and planned
            and "IPCC Secretariat c/o WMO" in wmo):
        raise ValueError("original link and official schedule must identify the same resumed IPCC plenary")
    dates = parse_dates(planned[1], strict=True)
    if (dates["date_precision"] != "day" or not dates["end_date"]
            or dates != parse_dates(original_schedule[1], strict=True)
            or any(dates[key] != original.get(key) for key in ("start_date", "end_date", "date_precision"))):
        raise ValueError("original PDF and official IPCC schedule must agree on the planned dates")

    reports = re.findall(
        rf"(?m)^发布时间：(20\d{{2}})年(\d{{1,2}})月(\d{{1,2}})日 来源：中国气象报社\s+"
        rf"(北京时间(\d{{1,2}})月(\d{{1,2}})日至(\d{{1,2}})日凌晨)，"
        rf"政府间气候变化专门委员会（IPCC）第{session}次全会复会以线上形式召开。", cma)
    if len(reports) != 1:
        raise ValueError("CMA participant report must explicitly date the same online resumption in Beijing time")
    year, month, day, wording, actual_month, start_day, end_day = reports[0]
    dateline = date(int(year), int(month), int(day))
    start = date(int(year), int(actual_month), int(start_day))
    end = date(int(year), int(actual_month), int(end_day))
    planned_end = date.fromisoformat(dates["end_date"])
    if (start.isoformat() != dates["start_date"] or end != dateline
            or not planned_end <= end <= planned_end + timedelta(days=1)):
        raise ValueError("CMA dateline and Beijing dates must agree with the resumed session's official schedule")

    fields = {"name": name, "event_type": "meeting", "location": "Online",
        "event_timezone": BEIJING_TIMEZONE, "raw_date": wording, "date_precision": "day",
        "start_date": start.isoformat(), "end_date": end.isoformat()}
    if entry["public_fields"] != fields:
        raise ValueError("public resumed IPCC session facts differ from the source-supported day interval")
    # shortcut: this evidence rule supports the original TWN/IPCC/CMA source relationship and the documented Beijing day interval only.
    return {"kind": IPCC_RESUMPTION, "planned_start_date": dates["start_date"], "planned_end_date": dates["end_date"],
        "planned_source_url": letter["final_url"], "planned_capture_sha256": letter["sha256"],
        "original_capture_sha256": origin["sha256"], "actual_capture_sha256": actual["sha256"],
        "timezone": BEIJING_TIMEZONE}
