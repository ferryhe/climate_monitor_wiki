import json
from copy import deepcopy

from climate_registry.acceptance import _retrieval_dates, _retrieval_page_facts


def test_each_pdf_observation_uses_its_own_frozen_source_date():
    common = {"content_date": "2026-07-15", "content_date_basis": "publication_date",
              "content_date_precision": "day", "content_date_authority": "source",
              "content_date_evidence": {"text": "2026-07-15"}}
    source_a = {**common, "content_date_precision": "month", "content_date_normalization": "month_midpoint",
                "content_date_evidence": {"text": "Jul 2026", "source_binding": {
                    "occurrence_id": "a", "source_url": "https://example.org/a", "capture_sha256": "a" * 64}}}
    source_b = deepcopy(source_a)
    source_b["content_date_evidence"]["source_binding"].update(occurrence_id="b", source_url="https://example.org/b", capture_sha256="b" * 64)
    page_a = "Content date metadata: " + json.dumps(source_a)
    page_b = "Content date metadata: " + json.dumps(source_b)
    facts_a = _retrieval_page_facts(common, "registry-source-observation-a.md", page_a)
    facts_b = _retrieval_page_facts(common, "registry-source-observation-b.md", page_b)
    hit_a = {"date": "2026-07", "date_kind": "publication_date", **source_a, "content_date": "2026-07"}
    assert _retrieval_dates(facts_a, hit_a, public=True) == ([], [])
    assert "content_date_evidence" in _retrieval_dates(facts_b, hit_a, public=True)[1]
    assert _retrieval_page_facts(common, "article-good.md", page_a) == common
    day_hit = {"date": "2026-07-15", "date_kind": "publication_date", **common}
    assert _retrieval_dates(common, day_hit, public=True) == ([], [])
    assert "date" in _retrieval_dates(facts_a, {**hit_a, "date": "2026-07-15"}, public=True)[1]
