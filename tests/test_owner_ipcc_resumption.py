import base64
from copy import deepcopy
from hashlib import sha256
from io import BytesIO

import pytest
from reportlab.pdfgen.canvas import Canvas

from climate_registry.capture import extract_html
from climate_registry.owner_checks import validate_observation


TWN = "https://twn.my/title2/climate/info.service/resumption.htm"
WMO = "https://extranet.wmo.int/edistrib_exped/grp_prs/_en/IPCC%20Copy%20letters/resumption.pdf"
CMA = "https://www.cma.gov.cn/2011xwzx/followup.html"
NAME = "Resumed 65th Session of the IPCC (IPCC-65), virtual"
WORDING = "北京时间12月1日至4日凌晨"
ACTUAL = WORDING + "，政府间气候变化专门委员会（IPCC）第65次全会复会以线上形式召开。"
DATELINE = "发布时间：2026年12月04日 来源：中国气象报社"


def _archive(url, body):
    return {"requested_url": url, "final_url": url, "captured_at": "2026-12-05T06:00:00Z",
        "status": 200, "bytes_base64": base64.b64encode(body).decode(), "sha256": sha256(body).hexdigest()}


def _letter(session="65", dates="1 to 3 December 2026"):
    body = BytesIO()
    pdf = Canvas(body)
    lines = ["IPCC Secretariat", "c/o WMO",
        f"the resumed Sixty-Fifth Session of the IPCC (IPCC-{session}), which will take place virtually from",
        dates + ". The resumed session constitutes a continuation of the Session that was suspended."]
    for row, line in enumerate(lines):
        pdf.drawString(25, 750 - row * 20, line)
    pdf.save()
    return _archive(WMO, body.getvalue())


def _participant(entry, *, dateline=DATELINE, actual=ACTUAL):
    body = f"<h1>IPCC</h1><p>{dateline}</p><p>{actual}</p><p>2027年度预算</p>".encode()
    archive = _archive(CMA, body)
    text = extract_html(body, base_url=CMA, charset="utf-8")
    entry["source_identity"]["actual_capture"] = archive
    entry["capture"] = {**{key: archive[key] for key in ("requested_url", "final_url", "captured_at")},
        "title": "IPCC", "tool": "fixture", "text": text,
        "bytes_base64": base64.b64encode(text.encode()).decode(), "sha256": sha256(text.encode()).hexdigest()}


@pytest.fixture
def evidence():
    date_fields = {"start_date": "2026-12-01", "end_date": "2026-12-03", "date_precision": "day"}
    target = {"entity_kind": "pdf_meeting", "check_kind": "meetings", "source_url": TWN,
        "fields": {"name": NAME, "raw_date": "1-3 Dec 2026", "source_urls": [TWN], **date_fields}}
    fields = {**date_fields, "end_date": "2026-12-04", "name": NAME, "raw_date": WORDING,
        "event_type": "meeting", "event_timezone": "Asia/Shanghai", "location": "Online"}
    twn = ("<p>(IPCC-65), held from 12 to 16 October, was suspended. In a letter, the IPCC Secretariat, "
        "on behalf of the IPCC Chair, informed delegates to reserve 1-3 December 2026 for the resumed "
        "65th session, which will be held virtually.</p>").encode()
    entry = {"target": deepcopy(target), "public_fields": fields, "access_status": "accessible",
        "source_identity": {"kind": "official_ipcc_resumption", "original_capture": _archive(TWN, twn),
        "schedule_capture": _letter()},
        "field_evidence": {key: {"value": value, "excerpt": ACTUAL, "record_context": ACTUAL}
            for key, value in fields.items()},
        "original_comparisons": {key: {"status": "supported"} for key in target["fields"]},
        "excluded_fields": ["end_date", "raw_date", "source_urls"]}
    _participant(entry)
    return target, entry


def test_pdf_ipcc_resumption_keeps_the_planned_and_actual_intervals_distinct(evidence):
    target, entry = evidence
    decision = validate_observation(target, entry, strict_ranges=True)
    assert decision["verification_status"] == "verified"
    assert decision["public_fields"]["start_date"] == target["fields"]["start_date"]
    assert decision["public_fields"]["end_date"] == "2026-12-04"
    assert decision["public_fields"]["date_precision"] == "day"
    assert decision["public_fields"]["event_timezone"] == "Asia/Shanghai"
    assert "raw_time_text" not in decision["public_fields"]
    assert decision["actual_session"]["planned_end_date"] == "2026-12-03"
    assert decision["actual_session"]["planned_source_url"] == WMO
    assert decision["actual_session"]["actual_capture_sha256"] == entry["source_identity"]["actual_capture"]["sha256"]


@pytest.mark.parametrize("change", [
    lambda entry: entry["source_identity"].update(schedule_capture=_letter(session="66")),
    lambda entry: entry["source_identity"].update(schedule_capture=_letter(dates="1 to 3 November 2026")),
    lambda entry: entry["source_identity"]["schedule_capture"].update(sha256="0" * 64),
    lambda entry: entry["source_identity"]["schedule_capture"].update(final_url=WMO + "?redirect"),
    lambda entry: entry["source_identity"].pop("original_capture"),
    lambda entry: entry.pop("source_identity"),
    lambda entry: _participant(entry, dateline=DATELINE.replace("2026", "2027")),
    lambda entry: _participant(entry, actual=ACTUAL.replace("第65次", "第66次")),
    lambda entry: _participant(entry, actual=ACTUAL.replace("12月", "11月")),
    lambda entry: _participant(entry, actual=ACTUAL.replace("北京时间", "日内瓦时间")),
    lambda entry: _participant(entry, actual=ACTUAL.replace("凌晨", "凌晨01:00")),
    lambda entry: entry["public_fields"].update(event_timezone="UTC"),
    lambda entry: entry["public_fields"].update(end_date="2026-12-03"),
    lambda entry: entry["field_evidence"]["end_date"].update(excerpt="2027年度预算", record_context="2027年度预算"),
], ids=["other-letter-edition", "other-planned-month", "wrong-pdf-hash", "redirected-letter",
    "missing-origin", "missing-relationship", "wrong-dateline-year", "other-reported-edition",
    "wrong-reported-month", "substituted-timezone", "invented-hour", "utc-field",
    "planned-end-as-actual", "budget-as-date-proof"])
def test_pdf_ipcc_resumption_rejects_other_editions_sources_and_invented_precision(evidence, change):
    target, entry = evidence
    change(entry)
    with pytest.raises(ValueError, match="IPCC|CMA|capture requested URL"):
        validate_observation(target, entry, strict_ranges=True)
