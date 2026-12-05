from climate_registry.acceptance import _retrieval_dates


def test_public_projection_preserves_legacy_string_date_evidence():
    from climate_registry.wiki import public_http_article_dates
    article = {"occurrences": [{"publication_date": "2026-07-15", "publication_date_evidence": "legacy evidence"}]}
    assert public_http_article_dates(article) == article


def test_public_markdown_preserves_non_month_metadata():
    import json
    from climate_registry.wiki import public_article_markdown
    for precision, value in (("day", "2026-07-15"), ("unknown", None)):
        metadata = {"content_date": value, "content_date_precision": precision}
        page = "# Article\n\nContent date metadata: " + json.dumps(metadata) + "\n"
        assert public_article_markdown(page) == page
        assert "Content date metadata:" not in public_article_markdown(page, strip_metadata=True)
from climate_registry.wiki import public_article_dates


def test_month_retrieval_acceptance_distinguishes_internal_and_public_values():
    facts = {"content_date": "2026-07-15", "content_date_basis": "publication_date",
        "content_date_precision": "month", "content_date_normalization": "month_midpoint",
        "content_date_evidence": {"text": "Jul 2026", "source_date_precision": "month"}}
    internal = {**facts, "date": "2026-07-15", "date_kind": "publication_date"}
    public = public_article_dates(internal)
    assert _retrieval_dates(facts, internal) == ([], [])
    assert _retrieval_dates(facts, public, public=True) == ([], [])
    assert "date" in _retrieval_dates(facts, internal, public=True)[1]
    assert "content_date" in _retrieval_dates(facts, internal, public=True)[1]


def test_static_pdf_month_text_is_sanitized_for_get_and_head(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api_server
    metadata = {"content_date": "2026-07-15", "content_date_precision": "month",
        "content_date_basis": "publication_date", "content_date_normalization": "month_midpoint"}
    import json
    page = ("# Article\n\nPublication date: Jul 2026 (normalized to 2026-07-15 for sorting)\n"
        "Content sort date: 2026-07-15\nContent date metadata: " + json.dumps(metadata) + "\n")
    (tmp_path / "pdf-article-example.md").write_text(page, encoding="utf-8")
    monkeypatch.setattr(api_server, "responder", SimpleNamespace(kb=SimpleNamespace(registry_database=None)))
    app = FastAPI()
    app.mount("/wiki", api_server.WikiStaticFiles(directory=tmp_path))
    with TestClient(app) as client:
        get = client.get("/wiki/pdf-article-example.md")
        head = client.head("/wiki/pdf-article-example.md")
    assert get.status_code == head.status_code == 200
    assert "Jul 2026" in get.text and "2026-07-15" not in get.text
    assert int(head.headers["content-length"]) == len(get.content) and not head.content
