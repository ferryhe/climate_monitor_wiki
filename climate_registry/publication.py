"""Exact candidates, native final review and one shared public SQL projection.

Business writes remain in the external Registry. The disposable projection is
never saved or treated as a valid durable database contract.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from functools import cached_property
from pathlib import Path

from climate_monitor.publisher_mapping import publisher_name
from .acquisition_review import digest, now_stamp


def resolve_database(database=None, *, frozen=None):
    configured = database or os.getenv("CLIMATE_REGISTRY_DB", "").strip()
    if not configured:
        raise ValueError("CLIMATE_REGISTRY_DB is required")
    selected=Path(configured).expanduser()
    if not selected.is_absolute():
        raise ValueError("Registry must be an absolute existing database")
    try:
        path=selected.resolve(strict=True)
    except (OSError,RuntimeError) as exc:
        raise ValueError("Registry must be an absolute existing database") from exc
    if not path.is_file():
        raise ValueError("Registry must be an absolute existing database")
    root = Path(__file__).resolve().parents[1]
    if path == root or root in path.parents:
        raise ValueError("Registry must be outside the application repository")
    if frozen is not None and path != Path(frozen).expanduser().resolve(strict=True):
        raise ValueError("configured Registry differs from the frozen task binding")
    return path


ARTICLE_TABLES = {
    "articles": "article_id", "article_versions": "article_id",
    "article_content_versions": "article_id", "article_fetches": "article_id",
    "article_enrichments": "article_id", "url_aliases": "article_id",
    "discoveries": "article_id", "report_appearances": "article_id",
    "article_semantics": "article_id", "article_capture_resolutions": "article_id",
    "acquisition_items": "article_id", "article_date_observations": "article_id",
}
PDF_TABLES = {"pdf_intake_articles": "article_id", "pdf_intake_article_occurrences": "article_id",
    "pdf_article_date_observations": "article_id"}
MEETING_TABLES = {"climate_events": "event_id", "climate_event_versions": "event_id",
    "climate_event_sources": "event_id"}
PDF_MEETING_TABLES = {"pdf_intake_calendar_items": "event_id"}
ENTITY_TABLES = {"article": ARTICLE_TABLES, "pdf_article": PDF_TABLES,
    "meeting": MEETING_TABLES, "pdf_meeting": PDF_MEETING_TABLES}
PROJECTED_TABLES = set().union(*(set(value) for value in ENTITY_TABLES.values())) | {
    "article_check_attempts", "meeting_check_attempts", "knowledge_versions", "pdf_intake_documents", "pdf_intake_document_sources"}


def enabled(connection):
    return connection.execute("PRAGMA user_version").fetchone()[0] >= 21


def _load_snapshot_json(encoded, strings):
    def share_values(row):
        for key, value in row.items():
            if isinstance(value, str):
                row[key] = strings.setdefault(value, value)
        return row

    return json.loads(encoded, object_hook=share_values)


def published_snapshots(connection, kinds, entity_ids=None, *, candidate_cache=None, candidate_sha_out=None,
    packet_cache=None, apply_policy=True, include_hidden=False, selected_publication_scope=False):
    """Return permitted projections bound to exact visible approved snapshots."""
    kinds = tuple(sorted(set(kinds)))
    if apply_policy and not include_hidden and kinds and next(iter(connection.execute("""SELECT 1 FROM registry_publication p JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256
            WHERE json_type(c.snapshot_json,'$.identity_correction')='object' OR json_type(c.snapshot_json,'$.approved_identity_history')='array' LIMIT 1""")), None):
        # Approved ownership survives hiding; visibility cannot revive old aliases.
        if entity_ids is not None and selected_publication_scope:
            identity_families = ({"article", "pdf_article"}, {"meeting", "pdf_meeting"})
            identity_kinds = tuple(sorted(set().union(*(family for family in identity_families
                if set(kinds) & family))))
            all_views = published_snapshots(connection, identity_kinds, entity_ids=entity_ids,
                candidate_cache=candidate_cache, candidate_sha_out=candidate_sha_out,
                packet_cache=packet_cache, include_hidden=True)
        elif entity_ids is None:
            all_views = published_snapshots(connection, tuple(ENTITY_TABLES), candidate_cache=candidate_cache,
                candidate_sha_out=candidate_sha_out, packet_cache=packet_cache, include_hidden=True)
        else:
            # Resolve the approved identity graph first, then load only the requested
            # entities and their exact alias family. Article and meeting identities
            # cannot alias across families, so unrelated families need no validation.
            identity_families = ({"article", "pdf_article"}, {"meeting", "pdf_meeting"})
            identity_kinds = tuple(sorted(set().union(*(family for family in identity_families
                if set(kinds) & family))))
            identity_ids = {}
            if identity_kinds:
                query = ("SELECT p.entity_kind,p.entity_id FROM registry_publication p "
                    "JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256 "
                    "WHERE p.entity_kind IN (" + ",".join("?" for _ in identity_kinds) + ") "
                    "AND (json_type(c.snapshot_json,'$.identity_correction')='object' "
                    "OR json_type(c.snapshot_json,'$.approved_identity_history')='array')")
                rows = connection.execute(query, identity_kinds)
                for kind, identity in rows:
                    identity_ids.setdefault(kind, set()).add(identity)
            from .identity import selected_entities
            identity_views = published_snapshots(connection, identity_kinds, entity_ids=identity_ids,
                candidate_cache=candidate_cache, candidate_sha_out=candidate_sha_out, packet_cache=packet_cache,
                include_hidden=True)
            selected = {(kind, identity) for kind in kinds for identity in
                (entity_ids.get(kind, ()) if isinstance(entity_ids, dict) else entity_ids)}
            selected = selected_entities(identity_views, selected)
            selected_ids = {}
            for kind, identity in selected:
                selected_ids.setdefault(kind, set()).add(identity)
            all_views = published_snapshots(connection, identity_kinds, entity_ids=selected_ids,
                candidate_cache=candidate_cache, candidate_sha_out=candidate_sha_out, packet_cache=packet_cache,
                include_hidden=True)
        visible = {(row[0], row[1]) for row in connection.execute("SELECT entity_kind,entity_id FROM registry_publication WHERE is_visible=1")}
        selected = None
        if entity_ids is not None:
            selected = {(kind, identity) for kind in kinds for identity in
                (entity_ids.get(kind, ()) if isinstance(entity_ids, dict) else entity_ids)}
            from .identity import selected_entities
            selected = selected_entities(all_views, selected)
            selected |= {key for key, view in all_views.items() if
                (view.get("_publication_reference", {}).get("entity_kind"),
                 view.get("_publication_reference", {}).get("entity_id")) in selected}
        return {key: value for key, value in all_views.items()
            if ((value.get("_publication_reference", {}).get("entity_kind", key[0]),
                 value.get("_publication_reference", {}).get("entity_id", key[1])) in visible)
            and key[0] in kinds and (selected is None or key in selected)}
    if not kinds:
        return {}
    query_kinds = tuple(sorted(set(kinds) | ({"article"} if apply_policy and "pdf_article" in kinds else set())))
    params = list(query_kinds)
    where = "p.entity_kind IN (" + ",".join("?" for _ in query_kinds) + ")"
    if entity_ids is not None:
        if isinstance(entity_ids, dict):
            filters = []
            for kind in kinds:
                values = tuple(sorted(set(entity_ids.get(kind, ()))))
                if values:
                    filters.append("(p.entity_kind=? AND p.entity_id IN (" + ",".join("?" for _ in values) + "))")
                    params.extend((kind, *values))
            pdf_ids = tuple(sorted(set(entity_ids.get("pdf_article", ())))) if apply_policy and "pdf_article" in kinds else ()
            if pdf_ids:
                filters.append("(p.entity_kind='article' AND EXISTS (SELECT 1 FROM json_each(c.snapshot_json,'$.tables.pdf_intake_articles') pdf WHERE json_extract(pdf.value,'$.article_id') IN (" + ",".join("?" for _ in pdf_ids) + ")))" )
                params.extend(pdf_ids)
            if not filters:
                return {}
            where += " AND (" + " OR ".join(filters) + ")"
        else:
            values = tuple(sorted(set(entity_ids)))
            if not values:
                return {}
            where += " AND p.entity_id IN (" + ",".join("?" for _ in values) + ")"
            params.extend(values)
    snapshot_column = "c.snapshot_json"
    cached_hashes = sorted({key[2] for key, value in (candidate_cache or {}).items() if value is not None})
    if cached_hashes:
        snapshot_column = "CASE WHEN c.candidate_sha256 IN (" + ",".join("?" for _ in cached_hashes) + ") THEN NULL ELSE c.snapshot_json END"
        params = cached_hashes + params
    rows = connection.execute(f"""SELECT p.entity_kind,p.entity_id,p.is_visible,
            p.published_candidate_sha256,c.candidate_sha256,c.entity_kind AS candidate_kind,
            c.entity_id AS candidate_id,{snapshot_column},
            c.candidate_sha256 IN (SELECT candidate_sha256 FROM registry_reviews
                WHERE status IN ('pass','accepted_legacy')) AS approved
        FROM registry_publication p
        LEFT JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256
        WHERE {where} ORDER BY p.entity_kind,p.entity_id""", params)
    snapshots = {}
    visibility = {}
    published_entities = set()
    candidate_bindings = {}
    strings = {}
    for row in rows:
        key = (row[0], row[1])
        visibility[key] = bool(row[2])
        if row[3] is not None:
            published_entities.add(key)
        if (not row[2] and not include_hidden) or row[3] is None:
            continue
        if row[4] != row[3] or row[5] != row[0] or row[6] != row[1] or not row[8]:
            raise ValueError("published Registry candidate binding differs")
        cache_key = (row[0], row[1], row[3])
        snapshot = candidate_cache.get(cache_key) if candidate_cache is not None else None
        if snapshot is None:
            try:
                snapshot = _load_snapshot_json(row[7], strings)
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError("published Registry snapshot is invalid") from exc
            if (not isinstance(snapshot, dict) or snapshot.get("entity_kind") != row[0]
                    or snapshot.get("entity_id") != row[1] or digest(snapshot) != row[3]):
                raise ValueError("published Registry snapshot hash differs")
            if candidate_cache is not None:
                candidate_cache[cache_key] = snapshot
        if candidate_sha_out is not None:
            candidate_sha_out[key] = row[3]
        candidate_bindings[key] = row[3]
        snapshots[key] = snapshot

    if apply_policy:
        from .verification import evaluate_snapshot, canonical_target, permitted_view, review_context
        reviews = review_context(connection, bound_snapshots={candidate_bindings[key]: value for key, value in snapshots.items()})
        verdicts = {key: evaluate_snapshot(value, reviews=reviews.get(candidate_bindings[key], ()), packet_cache=packet_cache,
            candidate_binding=candidate_bindings.get(key)) for key, value in snapshots.items()}
    # Alias identity is frozen in the approved candidate dependencies. Current
    # business rows can already contain a later, unapproved association.
    for key, snapshot in list(snapshots.items()):
        if key[0] not in {"pdf_article", "pdf_meeting"}:
            continue
        table = "pdf_intake_article_occurrences" if key[0] == "pdf_article" else "pdf_intake_calendar_items"
        observed = {row.get("occurrence_id") for row in snapshot.get("tables", {}).get(table, [])}
        target = None
        if key[0] == "pdf_article":
            for article in snapshot.get("tables", {}).get("pdf_intake_articles", []):
                target = ("article", article.get("core_article_id")) if article.get("core_article_id") else None
                if target:
                    break
        else:
            from .information_checks import verified_packet_from_attempt
            for attempt in snapshot.get("tables", {}).get("meeting_check_attempts", []):
                try:
                    packet = verified_packet_from_attempt(attempt, packet_cache=packet_cache,
                        candidate_binding=candidate_bindings.get(key))
                except (ValueError, TypeError) as exc:
                    raise ValueError("published meeting check packet is invalid") from exc
                if packet.get("canonical_event_id"):
                    target = ("meeting", packet["canonical_event_id"])
                    break
        if not include_hidden and target and target in visibility and not visibility[target]:
            del snapshots[key]
            continue
        canonical = snapshots.get(target) if target else None
        if not observed:
            continue
        if canonical is None:
            # Meeting check attempts are frozen with the native candidate, so
            # a pre-check PDF candidate may not itself carry the alias ID.
            # If exactly one approved native snapshot absorbed every exact
            # occurrence, that native snapshot owns their public identity.
            owners = [
                value for owner_key, value in snapshots.items()
                if owner_key[0] == ("article" if key[0] == "pdf_article" else "meeting")
                and not (apply_policy and verdicts[owner_key].get("_legacy_pdf_primary"))
                and observed <= {
                    row.get("occurrence_id")
                    for row in value.get("tables", {}).get(table, [])
                }
            ]
            if len(owners) > 1:
                raise ValueError("published PDF observation has multiple canonical owners")
            if owners:
                del snapshots[key]
            continue
        canonical_observed = {
            row.get("occurrence_id")
            for row in canonical.get("tables", {}).get(table, [])
        }
        if observed <= canonical_observed:
            del snapshots[key]
    if apply_policy:
        permitted = {}
        for key, snapshot in snapshots.items():
            target = canonical_target(snapshot)
            target_snapshot = snapshots.get(target)
            if target and target_snapshot is None:
                target_snapshot = published_snapshots(connection, (target[0],), entity_ids={target[0]: [target[1]]},
                    candidate_cache=candidate_cache, apply_policy=False, include_hidden=include_hidden).get(target)
            target_verdict = verdicts.get(target)
            if target_snapshot is not None and target_verdict is None:
                sha = digest(target_snapshot)
                target_reviews = review_context(connection, bound_snapshots={sha: target_snapshot})
                target_verdict = evaluate_snapshot(target_snapshot, reviews=target_reviews.get(sha, ()),
                    packet_cache=packet_cache, candidate_binding=sha)
            view = permitted_view(snapshot, verdicts[key], target_snapshot, target_verdict)
            if view is not None:
                public_key = (view["entity_kind"], view["entity_id"])
                if view.get("_publication_reference") and public_key in published_entities:
                    continue  # A real PDF publication/hold supersedes the retained Article-scope projection.
                if public_key in permitted:
                    raise ValueError("published source scope has multiple public owners")
                permitted[public_key] = view
        from .identity import reconcile_approved_views
        return {key: view for key, view in reconcile_approved_views(permitted).items() if key[0] in kinds}
    return snapshots


def require_publication_migration(connection):
    """Ordinary writers must not bypass the explicit legacy publication migration."""
    from .errors import RegistryInputError
    if connection.execute("PRAGMA user_version").fetchone()[0] < 22:
        raise RegistryInputError("Registry writes require schema 22; run migrate-publication --apply before writing")


def _identity_aliases(connection):
    """Load the current approved graph once for a writer's unchanged source batch."""
    from .identity import approved_aliases
    if connection.execute("SELECT 1 FROM sqlite_temp_master WHERE name='public_snapshot_metadata'").fetchone():
        strings = {}
        views = {(row[0], row[1]): _load_snapshot_json(row[2], strings) for row in connection.execute(
            "SELECT entity_kind,entity_id,snapshot_json FROM public_snapshot_metadata")}
    elif enabled(connection) and next(iter(connection.execute("""SELECT 1 FROM registry_publication p
            JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256
            WHERE json_type(c.snapshot_json,'$.identity_correction')='object'
                OR json_type(c.snapshot_json,'$.approved_identity_history')='array' LIMIT 1""")), None):
        views = published_snapshots(connection, tuple(ENTITY_TABLES), include_hidden=True)
    else:
        views = {}
    return approved_aliases(views) if views else {}


class _PublicSnapshotConnection(sqlite3.Connection):
    @cached_property
    def identity_aliases(self):
        # This projection is immutable before it is exposed; retain only its graph.
        return _identity_aliases(self)


def canonical_entity(connection, kind, entity_id, *, identity_aliases=None):
    if identity_aliases is None and isinstance(connection, _PublicSnapshotConnection):
        identity_aliases = connection.identity_aliases
    aliases = _identity_aliases(connection) if identity_aliases is None else identity_aliases
    if aliases:
        mapped = aliases.get((kind, entity_id))
        if mapped:
            return mapped
    if kind == "pdf_article":
        rows = connection.execute("""SELECT a.article_id FROM pdf_intake_articles p JOIN articles a
            ON a.article_id=p.core_article_id
            WHERE p.article_id=? ORDER BY a.article_id""", (entity_id,)).fetchall()
        if len(rows) == 1:
            return aliases.get(("article", rows[0][0]), ("article", rows[0][0]))
    if kind == "pdf_meeting":
        row = connection.execute("""SELECT json_extract(packet_json,'$.canonical_event_id') FROM meeting_check_attempts
            WHERE occurrence_id IN (SELECT occurrence_id FROM pdf_intake_calendar_items WHERE event_id=?)
              AND verification_status='verified' AND json_extract(packet_json,'$.canonical_event_id') IS NOT NULL
            ORDER BY checked_at DESC LIMIT 1""", (entity_id,)).fetchone()
        if row and connection.execute("SELECT 1 FROM climate_events WHERE event_id=?", (row[0],)).fetchone():
            return aliases.get(("meeting", row[0]), ("meeting", row[0]))
    return kind, entity_id


def _rows(connection, table, predicate, params, *, preserve_order=False):
    cursor = connection.execute(f"SELECT * FROM {table} WHERE {predicate}" + (" ORDER BY rowid" if preserve_order else ""), params)
    names = [column[0] for column in cursor.description]
    import hashlib
    rows = []
    for row in cursor:
        rows.append({key: {"blob_sha256": hashlib.sha256(value).hexdigest(), "blob_size": len(value)} if isinstance(value, bytes) else value for key, value in zip(names,row)})
    return rows if preserve_order else sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))


def _information_groups(connection, *, resolve_identity=True, identity_aliases=None):
    from .information_checks import information_targets
    groups = {}
    aliases = (_identity_aliases(connection) if identity_aliases is None else identity_aliases) if resolve_identity else {}
    for check_kind in ("articles","meetings"):
        for target in information_targets(connection,check_kind):
            key = (canonical_entity(connection,target["entity_kind"],target["entity_id"],identity_aliases=aliases) if resolve_identity else (target["entity_kind"],target["entity_id"]))
            groups.setdefault(key,[]).append({"check_kind":check_kind,**target})
    return groups


def snapshot_entity(connection, kind, entity_id, *, include_pending=True, annotations=None, source_dir=None, report_cache=None, information_groups=None, resolve_identity=True, identity_aliases=None):
    aliases = (_identity_aliases(connection) if identity_aliases is None else identity_aliases) if resolve_identity else {}
    if resolve_identity:
        kind, entity_id = canonical_entity(connection, kind, entity_id, identity_aliases=aliases)
    tables = {}
    for table, column in ENTITY_TABLES[kind].items():
        if table == "pdf_article_date_observations" and connection.execute("PRAGMA user_version").fetchone()[0] < 25:
            continue
        predicate, params = f"{column}=?", (entity_id,)
        if table == "article_enrichments":
            predicate = "article_id=? OR content_version_id IN (SELECT content_version_id FROM article_content_versions WHERE article_id=?)"
            params = (entity_id, entity_id)
        tables[table] = _rows(connection, table, predicate, params)
    dependencies = {}
    if kind == "meeting":
        dependencies["article_content_versions"] = _rows(connection, "article_content_versions",
            "content_version_id IN (SELECT content_version_id FROM climate_event_sources WHERE event_id=?)", (entity_id,))
        dependencies["meeting_runs"] = _rows(connection, "meeting_runs",
            "meeting_run_id IN (SELECT meeting_run_id FROM climate_event_sources WHERE event_id=?)", (entity_id,))
        batch_ids = sorted({row["batch_id"] for row in dependencies["meeting_runs"]})
        if batch_ids:
            dependencies["acquisition_batches"] = [row for batch_id in batch_ids
                for row in _rows(connection, "acquisition_batches", "batch_id=?", (batch_id,))]
            run_ids = sorted({row["meeting_run_id"] for row in dependencies["meeting_runs"]})
            dependencies["meeting_run_items"] = [row for run_id in run_ids
                for row in _rows(connection, "meeting_run_items", "meeting_run_id=?", (run_id,))]
    if kind == "meeting":
        tables["pdf_intake_calendar_items"] = _rows(connection, "pdf_intake_calendar_items",
            "event_id=? OR occurrence_id IN (SELECT occurrence_id FROM meeting_check_attempts WHERE json_extract(packet_json,'$.canonical_event_id')=?)", (entity_id, entity_id))
        tables["meeting_check_attempts"] = [row for item in tables["pdf_intake_calendar_items"] for row in _rows(connection, "meeting_check_attempts", "occurrence_id=?", (item["occurrence_id"],))]
    if kind in {"pdf_article", "pdf_meeting"}:
        table = "pdf_intake_article_occurrences" if kind == "pdf_article" else "pdf_intake_calendar_items"
        check = "article_check_attempts" if kind == "pdf_article" else "meeting_check_attempts"
        tables[check] = _rows(connection, check,
            f"occurrence_id IN (SELECT occurrence_id FROM {table} WHERE {ENTITY_TABLES[kind][table]}=?)", (entity_id,))
    if kind == "article":
        core_ids = sorted({entity_id} | {source_id for (source_kind, source_id), target in aliases.items()
            if source_kind == "article" and target == (kind, entity_id)})
        tables["pdf_intake_articles"] = _rows(connection, "pdf_intake_articles",
            "core_article_id IN (" + ",".join("?" for _ in core_ids) + ")", core_ids)
        if aliases:
            existing = {row["article_id"] for row in tables["pdf_intake_articles"]}
            for (source_kind, source_id), target in sorted(aliases.items()):
                if source_kind == "pdf_article" and target == (kind, entity_id) and source_id not in existing:
                    tables["pdf_intake_articles"].extend(_rows(connection, "pdf_intake_articles", "article_id=?", (source_id,)))
        pdf_ids = [row["article_id"] for row in tables["pdf_intake_articles"]]
        tables["pdf_intake_article_occurrences"] = [row for key in pdf_ids for row in _rows(connection, "pdf_intake_article_occurrences", "article_id=?", (key,))]
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 25:
            tables["pdf_article_date_observations"] = [row for key in pdf_ids for row in _rows(
                connection, "pdf_article_date_observations", "article_id=?", (key,))]
        tables["article_check_attempts"] = [row for key in pdf_ids for row in _rows(connection, "article_check_attempts",
            "occurrence_id IN (SELECT occurrence_id FROM pdf_intake_article_occurrences WHERE article_id=?)", (key,))]
        batch_ids = sorted({row["batch_id"] for row in tables.get("acquisition_items", [])})
        if batch_ids:
            dependencies["acquisition_searches"] = _rows(connection, "acquisition_searches",
                "batch_id IN (" + ",".join("?" for _ in batch_ids) + ")", batch_ids)
    knowledge_kind = "article" if kind in {"article", "pdf_article"} else "meeting"
    knowledge_ids = {entity_id} | {row["article_id"] for row in tables.get("pdf_intake_articles", [])}
    knowledge = [row for identity in sorted(knowledge_ids) for row in _rows(connection, "knowledge_versions", "entity_kind=? AND entity_id=?", (knowledge_kind, identity),preserve_order=True)]
    tables["knowledge_versions"] = knowledge
    targets = (information_groups if information_groups is not None else _information_groups(connection, resolve_identity=resolve_identity, identity_aliases=aliases)).get((kind,entity_id),[])
    for prefix, check_kind in (("article","articles"),("meeting","meetings")):
        ids = {target["occurrence_id"] for target in targets if target["check_kind"]==check_kind}
        if not ids:
            continue
        from .information_checks import attempt_identity
        identity_values = sorted(ids)
        attempts = _rows(connection, prefix+"_check_attempts", "occurrence_id IN (" + ",".join("?" for _ in ids) + ")", identity_values)
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 22:
            column = "core_article_id" if prefix == "article" else "event_source_id"
            predicate = "('core:' || " + column + ") IN (" + ",".join("?" for _ in ids) + ")" if prefix == "article" else column + " IN (" + ",".join("?" for _ in ids) + ")"
            attempts.extend(_rows(connection, prefix+"_check_attempts", "occurrence_id IS NULL AND " + predicate, identity_values))
            attempts.sort(key=lambda row: json.dumps(row, sort_keys=True))
        attempts = [row for row in attempts if attempt_identity(row,prefix) in ids]
        tables[prefix+"_check_attempts"] = list({row["attempt_id"]:row for row in tables.get(prefix+"_check_attempts",[])+attempts}.values())
        run_ids = {row["run_id"] for row in tables[prefix+"_check_attempts"]}
        run_predicates = ["EXISTS (SELECT 1 FROM json_each(" + prefix + "_check_runs.input_json,'$.targets') target "
            "WHERE json_extract(target.value,'$.occurrence_id') IN (" + ",".join("?" for _ in ids) + "))"]
        run_values = list(sorted(ids))
        if run_ids:
            run_predicates.insert(0, "run_id IN (" + ",".join("?" for _ in run_ids) + ")")
            run_values = list(sorted(run_ids)) + run_values
        dependencies[prefix+"_check_runs"] = _rows(connection, prefix+"_check_runs", "(" + " OR ".join(run_predicates) + ")", run_values)
    # Supplements and category-correction audit records are not business content.
    tables["knowledge_versions"] = [row for row in tables["knowledge_versions"]
        if not row["source_ref"].startswith(("registry-supplement:", "pdf-classification:", "category-correction:"))]
    document_ids = {row["source_document_sha256"] for table in ("pdf_intake_article_occurrences","pdf_intake_calendar_items") for row in tables.get(table,[])}
    if document_ids:
        dependencies["pdf_intake_documents"] = [row for identity in sorted(document_ids) for row in _rows(connection,"pdf_intake_documents","document_sha256=?",(identity,))]
        dependencies["pdf_intake_document_sources"] = [row for identity in sorted(document_ids) for row in _rows(connection,"pdf_intake_document_sources","document_sha256=?",(identity,))]
    report_ids = {row["report_id"] for row in tables.get("report_appearances",[])}
    if report_ids:
        dependencies["reports"] = [row for identity in sorted(report_ids) for row in _rows(connection,"reports","report_id=?",(identity,))]
    report_fallbacks = {}
    from dataclasses import asdict
    from .reports import parse_historical_report
    from climate_delivery.errors import ClimateDeliveryError
    source_dir = Path(source_dir) if source_dir is not None else Path(os.getenv("SOURCE_DIR") or Path(__file__).resolve().parents[1]/"sources")
    report_cache = {} if report_cache is None else report_cache
    for row in dependencies.get("reports",[]):
        key = (row["filename"],row["report_sha256"])
        if key not in report_cache:
            report_cache[key]=None
            if row["filename"] == "climate-monitor-"+row["report_date"]+".md":
                try:
                    parsed=parse_historical_report(source_dir/row["filename"],allow_offcycle=True)
                    if parsed.sha256 == row["report_sha256"]:
                        report_cache[key] = {**asdict(parsed),"path":row["filename"]}
                except (ClimateDeliveryError,OSError,UnicodeError,ValueError):
                    pass
        if report_cache[key] is not None:
            report_fallbacks[row["report_date"]]=report_cache[key]
    source_ids = [row["source_id"] for row in tables.get("articles", [])]
    sources = [_rows(connection, "sources", "source_id=?", (key,))[0] for key in source_ids]
    if annotations is None:
        from .annotations import load_article_annotations
        annotations = load_article_annotations(Path(os.getenv("ARTICLE_METADATA_DIR") or Path(__file__).resolve().parents[1] / "article_metadata"))
    from dataclasses import asdict
    urls = [row["canonical_url"] for row in tables.get("articles", [])]
    metadata = {url: asdict(annotations[url]) for url in urls if url in annotations}
    supplement = []
    if include_pending:
        for row in knowledge:
            prefixes = ("registry-supplement:", "pdf-classification:") if kind == "article" else ("pdf-classification:",) if kind == "pdf_article" else ("__none__",)
            if row["source_ref"].startswith(prefixes):
                evidence = json.loads(row["evidence_json"])
                if evidence.get("pending_enrichment"):
                    supplement.append(row)
    # Date-only checks inherit the approved verification; they never replace T1.
    from .information_checks import is_publication_date_only_attempt
    date_run_ids = set()
    for row in tables.get("article_check_attempts", []):
        if is_publication_date_only_attempt(row):
            date_run_ids.add(row["run_id"])
    if date_run_ids:
        tables["article_check_attempts"] = [row for row in tables.get("article_check_attempts", [])
            if row["run_id"] not in date_run_ids]
        if "article_check_runs" in dependencies:
            dependencies["article_check_runs"] = [row for row in dependencies["article_check_runs"]
                if row["run_id"] not in date_run_ids]
    unlinked_pdf_references = []
    if kind == "article" and resolve_identity:
        # Diagnostic source entries are not identity links, content rows or authority.
        unlinked_pdf_references = [{"pdf_article_id": row[0], "core_article_id": None,
            "content_binding": "unavailable", "reason": "no_stored_canonical_article_link"}
            for row in connection.execute("""SELECT article_id FROM pdf_intake_articles
                WHERE core_article_id IS NULL AND canonical_url IN
                    (SELECT canonical_url FROM articles WHERE article_id=?) ORDER BY article_id""", (entity_id,))
            if row[0] not in {value["article_id"] for value in tables.get("pdf_intake_articles", [])}]
    return {"schema_version": "registry-public-candidate.v1", "entity_kind": kind,
        **({"unlinked_pdf_references": unlinked_pdf_references} if unlinked_pdf_references else {}),
        "entity_id": entity_id, "tables": tables, "sources": sources,
        "fallback_annotations": metadata, "report_fallbacks": report_fallbacks, "supplements": supplement, "dependencies": dependencies,
        "information_targets":targets}


def _category_correction_inputs(snapshot):
    """Content/semantics used for classification; repeated observations are not content."""
    tables = snapshot["tables"]
    fields = {
        "article_enrichments": ("status", "summary", "categories_json", "keywords_json"),
        "article_semantics": ("summary", "categories_json", "keywords_json"),
    }
    if snapshot["entity_kind"] == "article":
        article = tables["articles"][0]
        from .read_api import select_snapshot_article_content
        _selected, available_content = select_snapshot_article_content(snapshot, article["article_id"],
            article.get("current_content_version_id"))
        fields.update(articles=("canonical_url", "document_kind", "publication_eligible", "display_policy"),
            article_versions=("observed_title", "canonical_title", "observed_summary"),
            article_content_versions=("content_sha256", "markdown_sha256", "markdown_content"))
        tables = {**tables, "article_versions": [row for row in tables.get("article_versions", [])
            if row["version_id"] == article.get("current_version_id")],
            "article_content_versions": [row for row in tables.get("article_content_versions", [])
                if row["content_version_id"] == article.get("current_content_version_id")]}
    else:
        fields.update(pdf_intake_articles=("canonical_url", "title", "type_safe_classification_json"))
    inputs = {table: sorted({digest({key: row.get(key) for key in keys}) for row in tables.get(table, [])})
        for table, keys in fields.items()}
    if snapshot["entity_kind"] == "article":
        inputs["available_content"] = {key: (available_content or {}).get(key)
            for key in fields["article_content_versions"]}
    semantic_keys = ("title", "anchor_text", "summary", "summary_basis", "categories", "keywords", "body_sha256")
    if snapshot["entity_kind"] == "pdf_article":
        inputs["pdf_occurrences"] = sorted({digest({"content_sha256": row.get("content_sha256"),
            **{key: json.loads(row["occurrence_json"]).get(key) for key in semantic_keys}})
            for row in tables.get("pdf_intake_article_occurrences", [])})
        inputs["verified_information"] = sorted({digest({key: information.get(key) for key in semantic_keys})
            for row in tables.get("article_check_attempts", [])
            for information in [json.loads(row.get("packet_json") or "{}").get("verified_information") or {}] if information})
    inputs["annotations"] = {url: {key: value.get(key) for key in semantic_keys}
        for url, value in snapshot.get("fallback_annotations", {}).items()}
    if snapshot["entity_kind"] == "article":
        inputs["report_fallbacks"] = sorted({digest({key: value.get(key) for key in semantic_keys})
            for report in snapshot.get("report_fallbacks", {}).values() for value in report.get("articles", [])
            if value.get("url") == article["canonical_url"]})
    inputs["supplements"] = [{key: pending.get(key) for key in semantic_keys}
        for row in snapshot.get("supplements", [])
        for pending in [json.loads(row["evidence_json"]).get("pending_enrichment") or {}]]
    return inputs


def stage_snapshot(connection, snapshot, *, basis="pending", created_at=None, enrichment_scope=None, identity_aliases=None):
    from .identity import OVERLAY as IDENTITY, is_identity_scope, _frozen
    if is_identity_scope(snapshot):
        _frozen(snapshot)
        return _store_snapshot(connection, snapshot, basis, created_at, identity_aliases=identity_aliases)
    from .identity import retain_approved_identity
    if "publication_date_only" not in snapshot:
        retain_approved_identity(connection, snapshot)
    explicit_content_scope = enrichment_scope is not None or "enrichment_scope" in snapshot
    if enrichment_scope is not None:
        from .enrichment_contract import BINDING, SCOPE_VERSION
        snapshot[BINDING] = {"schema_version": SCOPE_VERSION, "scope": enrichment_scope,
            **({"native_taxonomies": snapshot[BINDING]["native_taxonomies"]}
                if isinstance(snapshot.get(BINDING), dict) and "native_taxonomies" in snapshot[BINDING] else {})}
    previous = connection.execute("""SELECT c.snapshot_json FROM registry_publication p JOIN registry_candidates c
        ON c.candidate_sha256=p.latest_candidate_sha256 WHERE p.entity_kind=? AND p.entity_id=?""",
        (snapshot["entity_kind"], snapshot["entity_id"])).fetchone()
    from .owner_dates import OVERLAY
    if previous and OVERLAY not in snapshot:
        prior = json.loads(previous[0])
        if OVERLAY in prior and digest(snapshot) == prior[OVERLAY]["manifest"]["plan"]["source_snapshot_sha256"]:
            snapshot = prior
    if previous and "derived_display" not in snapshot and OVERLAY not in snapshot:
        old = json.loads(previous[0])
        if old.get("content_authoring"):
            from .content_enrichment import bind_current_body
            bind_current_body(snapshot)
        display = old.pop("derived_display", None)
        def business_rows(value):
            value=json.loads(json.dumps(value))
            value.pop("enrichment_scope",None)
            value.pop("information_targets",None)
            value.pop("content_authoring",None)
            for prefix in ("article","meeting"):
                value["tables"].pop(prefix+"_check_attempts",None)
                value["dependencies"].pop(prefix+"_check_runs",None)
            value["tables"]["knowledge_versions"]=[row for row in value["tables"].get("knowledge_versions",[])
                if row["source_kind"]!="information_check" and not row["source_ref"].startswith("category-correction:")]
            return value
        corrected = (display and snapshot["entity_kind"] in {"article", "pdf_article"}
            and display.get("metadata_provenance", {}).get("categories") == "reviewed_category_correction")
        same_semantics = corrected and digest(_category_correction_inputs(old)) == digest(_category_correction_inputs(snapshot))
        if display and (not corrected or same_semantics) and digest(business_rows(old)) == digest(business_rows(snapshot)):
            snapshot["derived_display"] = display
            if "content_authoring" in old:
                snapshot["content_authoring"] = old["content_authoring"]
            if "enrichment_scope" in old and "enrichment_scope" not in snapshot:
                snapshot["enrichment_scope"] = old["enrichment_scope"]
        elif same_semantics:
            snapshot["derived_display"] = {"categories": display["categories"],
                "metadata_provenance": {"categories": "reviewed_category_correction"}}
            if "manual_enrichment" in display:
                snapshot["derived_display"]["manual_enrichment"] = display["manual_enrichment"]
    from .owner_dates import carry_manual_dates, inherited_article_date, current_date_view
    if snapshot.get("enrichment_scope") and OVERLAY not in snapshot:
        published = current_date_view(connection, snapshot["entity_kind"], snapshot["entity_id"])
        raw = connection.execute("SELECT c.snapshot_json FROM registry_publication p JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256 WHERE p.entity_kind=? AND p.entity_id=?",
            (snapshot["entity_kind"], snapshot["entity_id"])).fetchone()
        unchanged = raw and digest({key: value for key, value in snapshot.items() if key != "enrichment_scope"}) == digest(
            {key: value for key, value in json.loads(raw[0]).items() if key != "enrichment_scope"})
        if not unchanged:
            approved = published.get("derived_display", {})
            for field in ("categories", "keywords"):
                if field in approved and field not in snapshot.get("derived_display", {}):
                    snapshot.setdefault("derived_display", {})[field] = approved[field]
                    provenance = approved.get("metadata_provenance", {}).get(field)
                    if provenance is not None:
                        snapshot["derived_display"].setdefault("metadata_provenance", {})[field] = provenance
    if not explicit_content_scope and OVERLAY not in snapshot and snapshot["entity_kind"] == "article":
        from .enrichment_contract import bind_existing_content
        bind_existing_content(connection, snapshot)
    strict_content_dates = False
    if OVERLAY not in snapshot and snapshot["entity_kind"] in {"article", "pdf_article"}:
        published = current_date_view(connection, snapshot["entity_kind"], snapshot["entity_id"])
        from .article_dates import validate_content_update
        display = snapshot.get("derived_display", {})
        if snapshot["entity_kind"] == "article" and not {"summary", "content_update"} & display.keys():
            bundle = validate_content_update(published)
            if bundle:
                restored = {**snapshot, "derived_display": {**display,
                    "summary": bundle["summary"], "content_update": bundle}}
                try:
                    validate_content_update(restored)
                except ValueError:
                    pass  # A changed body or scope needs its own complete package.
                else:
                    snapshot["derived_display"] = restored["derived_display"]
        supplied = snapshot.get("derived_display", {}).get("manual_date_overrides", {})
        decisions = published.get("derived_display", {}).get("manual_date_overrides", {})
        if any(field not in decisions or decisions[field] != value for field, value in supplied.items()):
            raise ValueError("candidate cannot introduce or change a human authorization outside the date writer")
        for field in ("publication_date", "updated_date", "revision_date"):
            inherited = inherited_article_date(published, field=field, incoming=snapshot)
            if inherited:
                display = snapshot.setdefault("derived_display", {})
                for key in (field, field + "_evidence", field + "_verification"):
                    display.pop(key, None)
                display.update(inherited)
        carry_manual_dates(snapshot, decisions)
        bundle = snapshot.get("derived_display", {}).get("content_update")
        strict_content_dates = bool(bundle and bundle != published.get("derived_display", {}).get("content_update"))
    from .article_dates import validate_content_update
    validate_content_update(snapshot, strict_ranges=strict_content_dates)
    from .enrichment_contract import bind_content_scope
    bind_content_scope(connection, snapshot)
    return _store_snapshot(connection, snapshot, basis, created_at, identity_aliases=identity_aliases)


def _store_snapshot(connection, snapshot, basis, created_at, *, identity_aliases=None):
    sha = digest(snapshot)
    connection.execute("INSERT OR IGNORE INTO registry_candidates VALUES(?,?,?,?,?,?)",
        (sha, snapshot["entity_kind"], snapshot["entity_id"], json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
         created_at or now_stamp(), basis))
    identity=(snapshot["entity_kind"],snapshot["entity_id"])
    current_row=connection.execute("SELECT is_visible FROM registry_publication WHERE entity_kind=? AND entity_id=?",identity).fetchone()
    current=current_row[0] if current_row else None
    aliases=[]
    if identity[0]=="article":
        linked=connection.execute("""SELECT p.entity_kind,p.entity_id,p.is_visible FROM registry_publication p
            JOIN pdf_intake_articles pdf ON pdf.article_id=p.entity_id JOIN articles a
            ON pdf.core_article_id=a.article_id
            WHERE p.entity_kind='pdf_article' AND a.article_id=?""",(identity[1],)).fetchall()
        aliases=[row for row in linked if canonical_entity(connection,row[0],row[1],identity_aliases=identity_aliases)==identity]
    elif identity[0]=="meeting":
        linked=connection.execute("""SELECT DISTINCT p.entity_kind,p.entity_id,p.is_visible FROM registry_publication p
            JOIN pdf_intake_calendar_items c ON c.event_id=p.entity_id
            JOIN meeting_check_attempts check_row ON check_row.occurrence_id=c.occurrence_id
            WHERE p.entity_kind='pdf_meeting' AND json_extract(check_row.packet_json,'$.canonical_event_id')=?""",(identity[1],)).fetchall()
        aliases=[row for row in linked if canonical_entity(connection,row[0],row[1],identity_aliases=identity_aliases)==identity]
    visible=min(([current] if current is not None else [])+[flag for _,_,flag in aliases],default=1)
    connection.execute("""INSERT INTO registry_publication(entity_kind,entity_id,latest_candidate_sha256,is_visible)
        VALUES(?,?,?,?) ON CONFLICT(entity_kind,entity_id) DO UPDATE SET latest_candidate_sha256=excluded.latest_candidate_sha256,is_visible=excluded.is_visible""",
        (*identity,sha,visible))
    for kind,key,_ in aliases:
        connection.execute("UPDATE registry_publication SET is_visible=? WHERE entity_kind=? AND entity_id=?",(visible,kind,key))
    return sha


def _entity_ids(connection, *, article_ids=None, pdf_article_ids=None, entities=None, identity_aliases=None):
    for kind, table, column in (("article", "articles", "article_id"),
        ("pdf_article", "pdf_intake_articles", "article_id"), ("meeting", "climate_events", "event_id"),
        ("pdf_meeting", "pdf_intake_calendar_items", "event_id")):
        for (entity_id,) in connection.execute(f"SELECT DISTINCT {column} FROM {table} ORDER BY {column}").fetchall():
            if canonical_entity(connection, kind, entity_id, identity_aliases=identity_aliases) != (kind, entity_id):
                continue
            if entities is not None and (kind, entity_id) not in entities:
                continue
            if article_ids is not None or pdf_article_ids is not None:
                if kind == "article" and article_ids is not None:
                    if entity_id not in article_ids:
                        continue
                elif kind == "pdf_article" and pdf_article_ids is not None:
                    if entity_id not in pdf_article_ids:
                        continue
                else:
                    continue
            yield kind, entity_id


def stage_entities(connection, *, article_ids=None, pdf_article_ids=None, annotations=None, source_dir=None, entities=None):
    if not enabled(connection):
        return []
    staged = []
    report_cache = {}
    identity_aliases = _identity_aliases(connection)
    information_groups = _information_groups(connection, identity_aliases=identity_aliases)
    from .annotations import load_article_annotations
    if annotations is None:
        annotations = load_article_annotations(Path(os.getenv("ARTICLE_METADATA_DIR") or Path(__file__).resolve().parents[1] / "article_metadata"))
    for kind, entity_id in _entity_ids(connection, article_ids=article_ids, pdf_article_ids=pdf_article_ids, entities=entities, identity_aliases=identity_aliases):
        staged.append(stage_snapshot(connection, snapshot_entity(connection, kind, entity_id, annotations=annotations,source_dir=source_dir,report_cache=report_cache,information_groups=information_groups,identity_aliases=identity_aliases), identity_aliases=identity_aliases))
    return staged


def _prepare_entities(connection, root):
    """Isolate a whole failed staging operation before freezing a ready packet."""
    from .annotations import load_article_annotations
    from .item_lifecycle import partition_items
    from .errors import RegistryInputError
    if not enabled(connection):
        return {"ready": [], "held": [], "invalid": [], "staged": []}
    annotations = load_article_annotations(Path(os.getenv("ARTICLE_METADATA_DIR") or Path(__file__).resolve().parents[1] / "article_metadata"))
    identity_aliases = _identity_aliases(connection)
    groups, cache, staged, invalid = _information_groups(connection, identity_aliases=identity_aliases), {}, [], []
    for kind, identity in _entity_ids(connection, identity_aliases=identity_aliases):
        connection.execute("SAVEPOINT prepare_item")
        try:
            snapshot = snapshot_entity(connection, kind, identity, annotations=annotations, report_cache=cache, information_groups=groups, identity_aliases=identity_aliases)
            staged.append(stage_snapshot(connection, snapshot, identity_aliases=identity_aliases))
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError, RegistryInputError) as exc:
            connection.execute("ROLLBACK TO prepare_item")
            invalid.append({"entity_kind": kind, "entity_id": identity, "classification": "invalid", "reason": str(exc)})
        finally:
            connection.execute("RELEASE prepare_item")
    partition = partition_items(connection, root, staged, invalid_entities=invalid)
    partition["invalid"].extend(invalid)
    return {**partition, "staged": staged}


def information_ready(connection, snapshot, *, information_groups=None):
    """T10 consumes real terminal T1 results for this exact current source/version."""
    from .information_checks import _sha, attempt_identity, CHECK_VERSION
    from .acquisition_review import timestamp
    from .owner_dates import OVERLAY
    if OVERLAY in snapshot:
        return False  # This scope has its own independent receipt, not native T10.
    targets = snapshot.get("information_targets",[])
    current = (information_groups if information_groups is not None else _information_groups(connection)).get(
        (snapshot["entity_kind"],snapshot["entity_id"]),[])
    if not targets or targets != current:
        return False
    from .owner_checks import owner_information_ready
    if owner_information_ready(snapshot):
        return True
    database = Path(connection.execute("PRAGMA database_list").fetchone()[2]).resolve()
    for target in targets:
        prefix = "article" if target["check_kind"]=="articles" else "meeting"
        frozen_target = {key:value for key,value in target.items() if key!="check_kind"}
        relevant = []
        run_order=dict(connection.execute("SELECT run_id,rowid FROM "+prefix+"_check_runs"))
        for run in _rows(connection,prefix+"_check_runs","1=1",()):
            try:
                frozen = json.loads(run["input_json"])
                if frozen_target not in frozen.get("targets",[]):
                    continue
                if hashlib.sha256(run["input_json"].encode()).hexdigest() != run["input_sha256"]:
                    return False
                if frozen.get("schema_version")!=CHECK_VERSION or Path(frozen["registry_database"]).resolve() != database or frozen.get("kind")!=target["check_kind"]:
                    return False
                relevant.append((timestamp(run["created_at"]),run_order[run["run_id"]],run))
            except (ValueError,KeyError,TypeError):
                return False
        if not relevant:
            return False
        run = max(relevant,key=lambda value:value[:2])[2]
        if (run not in snapshot.get("dependencies",{}).get(prefix+"_check_runs",[])
                or run["status"] not in {"complete","partial"} or not run["completed_at"]
                or run["item_count"]<=0 or run["completed_count"]!=run["item_count"]):
            return False
        if len(json.loads(run["input_json"])["targets"])!=run["item_count"]:
            return False
        cursor = connection.execute("SELECT * FROM "+prefix+"_check_runs WHERE run_id=?",(run["run_id"],))
        actual = cursor.fetchone()
        if actual is None or dict(zip((item[0] for item in cursor.description),actual)) != run:
            return False
        attempts = [row for row in snapshot["tables"].get(prefix+"_check_attempts",[])
            if row["run_id"]==run["run_id"] and attempt_identity(row,prefix)==target["occurrence_id"] and row["source_url"]==target["source_url"]]
        if len(attempts)!=1:
            return False
        attempt = attempts[0]
        try:
            packet = json.loads(attempt["packet_json"])
            timestamp(attempt["checked_at"])
            generated = packet.get("content_enrichment")
            if generated:
                if generated["status"] == "held":
                    return False
                if generated["status"] == "generated" and snapshot.get("content_authoring") != generated["record"]:
                    return False
                if generated["status"] == "no-op":
                    from .content_enrichment import validate_noop
                    validate_noop(connection, frozen_target, generated)
            if (_sha(packet)!=attempt["packet_sha256"] or packet.get("checked_at")!=attempt["checked_at"]
                    or attempt["source_revision_sha256"]!=target["source_revision_sha256"]
                    or any(packet.get(key)!=value for key,value in frozen_target.items())
                    or packet.get("access_status")!=attempt["access_status"]
                    or packet.get("verification_status")!=attempt["verification_status"]):
                return False
        except (ValueError,KeyError,TypeError):
            return False
    return True


def require_review_information(connection, packet):
    """Check before native ownership or history mutations, including old packets."""
    groups = _information_groups(connection)
    pending = False
    for item in packet.get("candidates",[]):
        if packet.get("schema_version")!="registry-final-review.v1" and not item.get("registry_candidate_sha256"):
            raise ValueError("historical source-only candidate requires a new source-bound review packet")
        row = connection.execute("""SELECT c.snapshot_json,p.latest_candidate_sha256,p.published_candidate_sha256
            FROM registry_candidates c JOIN registry_publication p ON p.entity_kind=c.entity_kind AND p.entity_id=c.entity_id
            WHERE c.candidate_sha256=?""",((item.get("registry_candidate_sha256") or item["candidate_sha256"]),)).fetchone()
        if row is None or row[1]!=(item.get("registry_candidate_sha256") or item["candidate_sha256"]) or not information_ready(connection,json.loads(row[0]),information_groups=groups):
            raise ValueError("candidate awaits completed source-bound T1 information improvement")
        pending |= row[2]!=row[1]
    if not pending and packet.get("schema_version")=="registry-final-review.v1":
        raise ValueError("no current T1-completed candidates await final review")


def _approve(connection, sha, receipt, *, status="pass", information_groups=None):
    row = connection.execute("SELECT entity_kind,entity_id,snapshot_json FROM registry_candidates WHERE candidate_sha256=?", (sha,)).fetchone()
    if row is None or digest(json.loads(row[2])) != sha:
        raise ValueError("candidate snapshot identity differs")
    latest = connection.execute("SELECT latest_candidate_sha256 FROM registry_publication WHERE entity_kind=? AND entity_id=?", row[:2]).fetchone()
    if latest is None or (status in {"pass", "accepted_legacy"} and latest[0] != sha):
        raise ValueError("changed candidate requires another final review")
    snapshot = json.loads(row[2])
    from .identity import OVERLAY as IDENTITY, is_identity_scope, validate_review as validate_identity_review, _current as current_identity
    if is_identity_scope(snapshot):
        if status != "pass":
            raise ValueError("identity scope cannot inherit a legacy PASS")
        validate_identity_review(snapshot, receipt)
        current_identity(connection, snapshot)
        from .identity import validate_publication
        validate_publication(connection, snapshot, receipt)
        return _record_approval(connection, row, sha, status, receipt)
    if status in {"pass", "accepted_legacy"}:
        for kind, table, scope, label in (
            ("meeting", "meeting_check_attempts", "schedule_review_required", "a source schedule proposal"),
            ("pdf_article", "article_check_attempts", "overview_review_required", "an official Overview proposal"),
        ):
            if snapshot["entity_kind"] != kind or not any(
                    json.loads(attempt["packet_json"]).get(scope)
                    for attempt in snapshot["tables"].get(table, [])):
                continue
            from .owner_checks import review_bindings, validate_review
            if any(binding.get(scope) for binding in review_bindings(snapshot)):
                if status != "pass":
                    raise ValueError(label + " requires exact independent review")
                validate_review(snapshot, receipt)
        if status == "accepted_legacy" and snapshot.get("enrichment_scope") and "publication_date_only" not in snapshot:
            raise ValueError("new enrichment scope requires a new exact review, not legacy acceptance")
        from .owner_dates import active_manual_dates, applicable_manual_dates
        active = applicable_manual_dates(snapshot, active_manual_dates(connection, *row[:2]))
        incoming = snapshot.get("derived_display", {}).get("manual_date_overrides", {})
        overlay_manifest = snapshot.get("publication_date_only", {}).get("manifest", {})
        if (incoming != active) and not overlay_manifest:
            raise ValueError("candidate has stale human date authorizations; stage against current publication")
        strict_content_dates = False
        if not overlay_manifest and snapshot["entity_kind"] in {"article", "pdf_article"}:
            from .owner_dates import inherited_article_date, current_date_view
            current = current_date_view(connection, snapshot["entity_kind"], snapshot["entity_id"])
            display = snapshot.get("derived_display", {})
            for field in ("publication_date", "updated_date", "revision_date"):
                inherited = inherited_article_date(current, field=field, incoming=snapshot)
                actual = {key: display[key] for key in (field, field + "_evidence", field + "_verification") if key in display}
                if inherited and actual != inherited:
                    raise ValueError("candidate has stale approved article date; stage against current publication")
                if field not in active and any((display.get(field + suffix) or {}).get("authority") == "human_override"
                        for suffix in ("_evidence", "_verification")):
                    raise ValueError("candidate has stale human date authority outside its content version")
            bundle = display.get("content_update")
            strict_content_dates = bool(bundle and bundle != current.get("derived_display", {}).get("content_update"))
        from .article_dates import validate_content_update
        validate_content_update(snapshot, strict_ranges=strict_content_dates)
        from .enrichment_contract import validate_content_baselines, validate_review_contract
        validate_content_baselines(connection, snapshot, sha)
        validate_review_contract(snapshot, receipt)
    from .owner_dates import OVERLAY, validate_date_review, _current_binding
    if OVERLAY in snapshot and status in {"pass", "accepted_legacy"}:
        if status != "pass":
            raise ValueError("date-only publication requires its independent date review receipt")
        from .owner_dates import DATE_SEMANTICS
        if snapshot[OVERLAY]["manifest"]["plan"].get("date_semantics") != DATE_SEMANTICS:
            raise ValueError("new date approvals require the current typed-date policy; frozen legacy receipts remain readable")
        validate_date_review(snapshot, receipt)
        _current_binding(connection, snapshot, allow_published=True)
    elif status == "pass" and not information_ready(connection,snapshot,information_groups=information_groups):
        raise ValueError("candidate awaits completed source-bound T1 information improvement")
    review_id = digest([sha, status, receipt])
    if status == "pass" and snapshot.get("enrichment_scope") and OVERLAY not in snapshot:
        from .owner_checks import owner_information_ready
        if owner_information_ready(snapshot):
            from .verification import evaluate_snapshot
            proposed_review = {"review_id": review_id, "candidate_sha256": sha, "status": status,
                "receipt_json": json.dumps(receipt)}
            from .enrichment_contract import approval_context
            verdict = evaluate_snapshot(snapshot, reviews=approval_context(connection, snapshot, [proposed_review]))
            if not verdict["eligible"]:
                raise ValueError("content review does not establish public owner eligibility: " + ", ".join(verdict["reasons"]))
    return _record_approval(connection, row, sha, status, receipt)


def _record_approval(connection, row, sha, status, receipt):
    review_id = digest([sha, status, receipt])
    connection.execute("INSERT OR IGNORE INTO registry_reviews VALUES(?,?,?,?,?)",
        (review_id, sha, status, now_stamp(), json.dumps(receipt, sort_keys=True, ensure_ascii=False)))
    if status in {"pass", "accepted_legacy"}:
        connection.execute("UPDATE registry_publication SET published_candidate_sha256=? WHERE entity_kind=? AND entity_id=?", (sha, *row[:2]))
    return review_id


def set_visibility(database, kind, entity_id, is_visible):
    if type(is_visible) is not bool:
        raise ValueError("is_visible must be boolean")
    from .information_checks import _writer
    with _writer(resolve_database(database)) as connection:
        from .identity import approved_aliases
        aliases = approved_aliases(published_snapshots(connection, tuple(ENTITY_TABLES), include_hidden=True))
        kind, entity_id = canonical_entity(connection, kind, entity_id, identity_aliases=aliases)
        identities = [(row[0], row[1]) for row in connection.execute("SELECT entity_kind,entity_id FROM registry_publication")
            if canonical_entity(connection, row[0], row[1], identity_aliases=aliases) == (kind, entity_id)]
        cursor = connection.execute("UPDATE registry_publication SET is_visible=? WHERE entity_kind=? AND entity_id=?", (int(is_visible), kind, entity_id))
        for alias_kind, alias_id in identities:
            connection.execute("UPDATE registry_publication SET is_visible=? WHERE entity_kind=? AND entity_id=?", (int(is_visible), alias_kind, alias_id))
        if cursor.rowcount != 1:
            raise ValueError("Registry identity not found")


def public_connection(source):
    """Restore only approved immutable rows, then expose a query-only connection."""
    if not enabled(source):
        return source
    from .schema import apply_migrations
    projection = sqlite3.connect("", factory=_PublicSnapshotConnection)
    projection.row_factory = sqlite3.Row
    try:
        apply_migrations(projection)
        for (name,) in projection.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            projection.execute(f'DROP TRIGGER "{name}"')
        projection.execute("PRAGMA foreign_keys=OFF")
        for (table,) in source.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            if table.startswith(("sqlite_", "display_")) or table in PROJECTED_TABLES or table in {"schema_migrations", "registry_candidates", "registry_reviews", "registry_publication"}:
                continue
            cursor = source.execute(f'SELECT * FROM "{table}"')
            if cursor.description:
                projection.executemany(f'INSERT INTO "{table}" VALUES({",".join("?" for _ in cursor.description)})', cursor)
        # PDF archive metadata is independent of whether any extracted item is public.
        if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pdf_intake_documents'").fetchone():
            source_columns = [
                row[1] for row in source.execute('PRAGMA table_info("pdf_intake_documents")')
            ]
            selected_columns = ",".join(
                'NULL AS "original_pdf"' if column == "original_pdf"
                else '"' + column.replace('"', '""') + '"'
                for column in source_columns
            )
            cursor = source.execute(f"SELECT {selected_columns} FROM pdf_intake_documents")
            columns = [item[0] for item in cursor.description]
            for row in cursor:
                values = dict(zip(columns, row))
                values["original_pdf"] = None
                projection.execute(
                    f'INSERT OR REPLACE INTO pdf_intake_documents ({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',
                    tuple(values[column] for column in columns),
                )
        selected_sql = """SELECT c.candidate_sha256,c.snapshot_json FROM registry_publication p
            JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256
            WHERE p.is_visible=1 AND EXISTS(SELECT 1 FROM registry_reviews r
                WHERE r.candidate_sha256=c.candidate_sha256 AND r.status IN ('pass','accepted_legacy'))"""
        projection.execute("CREATE TEMP TABLE public_snapshot_metadata(entity_kind TEXT,entity_id TEXT,snapshot_json TEXT)")
        projection.execute("CREATE TEMP TABLE approved_public_reviews(entity_kind TEXT,entity_id TEXT,approved_at TEXT)")
        projection.executemany("INSERT INTO approved_public_reviews VALUES(?,?,?)", source.execute("SELECT p.entity_kind,p.entity_id,min(r.reviewed_at) FROM registry_publication p JOIN registry_reviews r ON r.candidate_sha256=p.published_candidate_sha256 WHERE p.is_visible=1 AND r.status='pass' GROUP BY p.entity_kind,p.entity_id").fetchall())
        from .verification import evaluate_snapshot, canonical_target, permitted_view, review_context
        published_occurrences, verdicts, references = {}, {}, {}
        reviews = review_context(source)
        for sha, encoded in source.execute(selected_sql):
            snapshot = _load_snapshot_json(encoded, {})
            if digest(snapshot) != sha:
                raise ValueError("published Registry snapshot hash differs")
            key = (snapshot["entity_kind"], snapshot["entity_id"])
            verdicts[key] = evaluate_snapshot(snapshot, reviews=reviews.get(sha, ()))
            references[key] = {"entity_kind": key[0], "entity_id": key[1], "_approved_candidate_sha256": sha}
            kind = snapshot["entity_kind"]
            table = "pdf_intake_article_occurrences" if kind in {"article", "pdf_article"} else "pdf_intake_calendar_items"
            published_occurrences[(kind, snapshot["entity_id"])] = {
                row["occurrence_id"] for row in snapshot.get("tables", {}).get(table, [])
            }
        has_identity = source.execute("""SELECT 1 FROM registry_publication p JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256
            WHERE json_type(c.snapshot_json,'$.identity_correction')='object'
                OR json_type(c.snapshot_json,'$.approved_identity_history')='array' LIMIT 1""").fetchone()
        needs_pdf_ownership = any(verdict.get("_legacy_pdf_primary") for verdict in verdicts.values())
        approved_views = published_snapshots(source, tuple(ENTITY_TABLES)) if has_identity or needs_pdf_ownership else None
        approved_by_sha = {view["_approved_candidate_sha256"]: view for view in approved_views.values()} if approved_views is not None else None
        identity_aliases = _identity_aliases(source)
        for sha, encoded in source.execute(selected_sql):
            snapshot = _load_snapshot_json(encoded, {})
            if digest(snapshot) != sha:
                raise ValueError("published Registry snapshot hash differs")
            if approved_by_sha is not None and sha not in approved_by_sha:
                continue
            canonical = canonical_entity(
                source, snapshot["entity_kind"], snapshot["entity_id"], identity_aliases=identity_aliases)
            if canonical != (snapshot["entity_kind"], snapshot["entity_id"]):
                state = source.execute("SELECT is_visible,published_candidate_sha256 FROM registry_publication WHERE entity_kind=? AND entity_id=?", canonical).fetchone()
                # A pending raw alias cannot replace an older approved observation.
                # Suppress it only when the approved canonical snapshot absorbed it.
                canonical_occurrences = published_occurrences.get(canonical)
                table = "pdf_intake_article_occurrences" if snapshot["entity_kind"] == "pdf_article" else "pdf_intake_calendar_items"
                observations = {row["occurrence_id"] for row in snapshot["tables"].get(table, [])}
                absorbed = canonical_occurrences is not None and bool(observations) and observations <= canonical_occurrences
                if state and (not state[0] or absorbed):
                    continue
            key = (snapshot["entity_kind"], snapshot["entity_id"])
            target = canonical_target(snapshot)
            snapshot = approved_by_sha.get(sha) if approved_by_sha is not None else permitted_view(snapshot, verdicts[key], references.get(target), verdicts.get(target))
            if snapshot is None:
                continue
            projection.execute("INSERT INTO public_snapshot_metadata VALUES(?,?,?)", (snapshot["entity_kind"], snapshot["entity_id"], json.dumps(snapshot, ensure_ascii=False)))
            for row in snapshot["sources"]:
                projection.execute("UPDATE sources SET hostname=?,display_name=?,first_seen=?,last_seen=? WHERE source_id=?",
                    (row["hostname"], row["display_name"], row["first_seen"], row["last_seen"], row["source_id"]))
            for table, rows in {**snapshot.get("dependencies", {}), **snapshot["tables"]}.items():
                for row in rows:
                    row = dict(row)
                    for column, value in row.items():
                        if isinstance(value,dict) and set(value)=={"blob_sha256","blob_size"}:
                            import hashlib
                            identity=row["document_sha256"]
                            blob=source.execute(f'SELECT "{column}" FROM "{table}" WHERE document_sha256=?',(identity,)).fetchone()[0]
                            if blob is None or len(blob)!=value["blob_size"] or hashlib.sha256(blob).hexdigest()!=value["blob_sha256"]:
                                raise ValueError("approved PDF bytes identity differs")
                            row[column]=blob
                    if table == "report_appearances" and snapshot["entity_kind"] == "article":
                        row["article_id"] = snapshot["entity_id"]
                    columns = list(row)
                    projection.execute(f'INSERT OR REPLACE INTO "{table}" ({",".join(columns)}) VALUES({",".join("?" for _ in columns)})', tuple(row.values()))
        # An invisible core identity also excludes linked PDF observations.
        hidden = [row[0] for row in source.execute("SELECT entity_id FROM registry_publication WHERE entity_kind='article' AND is_visible=0")]
        for identity in hidden:
            projection.execute("DELETE FROM pdf_intake_article_occurrences WHERE article_id IN (SELECT article_id FROM pdf_intake_articles WHERE core_article_id=?)", (identity,))
            projection.execute("DELETE FROM pdf_intake_articles WHERE core_article_id=?", (identity,))
        projection.commit()
        projection.execute("PRAGMA query_only=ON")
        projection.execute("PRAGMA trusted_schema=OFF")
        return projection
    except BaseException:
        projection.close()
        raise


def prepare_review(database, root):
    """Freeze pending candidates for the existing T1/T10 native review context."""
    from .information_checks import _writer
    from climate_delivery.io import atomic_write_json
    from .acquisition_review import freeze_readable
    database, root = resolve_database(database), Path(root)
    claim_path = root / "claim.json"
    packet_path = root / "packet.json"
    if claim_path.exists() and packet_path.exists():
        from .acquisition_review import owner_finished
        claim = json.loads(claim_path.read_text())
        if not claim.get("released_at") and not owner_finished(claim):
            packet = json.loads(packet_path.read_text())
            resolve_database(database,frozen=packet["registry_database"])
            return packet  # The native owner finishes its exact immutable packet.
    with _writer(database) as connection:
        preparation = _prepare_entities(connection, root.parent)
        ready = {item["candidate_sha256"] for item in preparation["ready"] if item.get("stage") not in {"approved", "no_change"}}
        candidates = []
        for row in connection.execute("""SELECT c.* FROM registry_publication p JOIN registry_candidates c
            ON c.candidate_sha256=p.latest_candidate_sha256
            WHERE p.published_candidate_sha256 IS NOT p.latest_candidate_sha256"""):
            snapshot = json.loads(row[3])
            if row[0] not in ready:
                continue
            path = root / "evidence" / (row[0] + ".json")
            atomic_write_json(path, snapshot)
            view = freeze_readable(path.with_suffix(".readable.json"), path.read_text(encoding="utf-8"))
            from .enrichment_contract import review_projection
            contract = review_projection(snapshot)
            candidates.append({"candidate_sha256": row[0], "entity_kind": row[1], "entity_id": row[2], "snapshot_path": str(path.resolve()), "snapshot_view": view,
                "enrichment_contract": contract, "enrichment_contract_sha256": digest(contract)})
    packet = {"schema_version": "registry-final-review.v1", "registry_database": str(database), "run_id": "registry-review", "candidates": candidates}
    atomic_write_json(root / "packets" / (digest(packet)+".json"),packet)
    atomic_write_json(root / "packet.json", packet)
    from .item_lifecycle import record_items
    record_items(root.parent, database, preparation["staged"])
    atomic_write_json(root / "preparation.json", {key: value for key, value in preparation.items() if key != "staged"})
    from .acquisition_review import refresh_acquisition_reviews
    refresh_acquisition_reviews(database,root.parent)
    return packet


def claim_registry_review(root, **context):
    """Freeze ready work only at actual ownership, under the short review lock."""
    from climate_delivery.io import transaction_lock
    from .acquisition_review import claim_review
    root = Path(root)
    with transaction_lock(root, "review"):
        previous = json.loads((root / "packet.json").read_text(encoding="utf-8"))
        packet = prepare_review(resolve_database(frozen=previous["registry_database"]), root)
        claim = claim_review(root, packet, **context)
        return {**claim, "packet": packet}


def review_candidates(root, token, conclusions):
    from .acquisition_review import validate_claim, read_verified_text
    from .information_checks import _writer
    from climate_delivery.io import atomic_write_json
    root = Path(root)
    packet = json.loads((root / "packet.json").read_text(encoding="utf-8"))
    claim, events = validate_claim(root, packet, token)
    outcomes = []
    with _writer(resolve_database(frozen=packet["registry_database"])) as connection:
        stage_entities(connection, entities={(item["entity_kind"], item["entity_id"]) for item in packet["candidates"]})
        from .item_lifecycle import require_no_disputes
        require_no_disputes(connection, root.parent, packet, session_id=claim["session_id"])
        groups = _information_groups(connection)
        for item in packet["candidates"]:
            sha = item["candidate_sha256"]
            conclusion = conclusions.get(sha)
            if not conclusion:
                continue
            if conclusion.get("candidate_sha256") != sha or conclusion.get("status") not in {"pass", "needs_correction", "rejected"} or not conclusion.get("reason"):
                raise ValueError("final review must identify the exact candidate and reason")
            text = Path(item["snapshot_path"]).read_text(encoding="utf-8")
            if digest(json.loads(text)) != sha:
                raise ValueError("reviewed snapshot changed")
            snapshot = json.loads(text)
            if snapshot.get("enrichment_scope") and "publication_date_only" not in snapshot:
                from .enrichment_contract import review_projection
                contract = review_projection(snapshot)
                if (item.get("enrichment_contract") != contract or item.get("enrichment_contract_sha256") != digest(contract)
                        or conclusion.get("enrichment_contract_sha256") != digest(contract)):
                    raise ValueError("new content review must cover the exact complete enrichment contract")
            inspection = read_verified_text(events, item["snapshot_path"], text, item.get("snapshot_view"))
            receipt = {"claim": claim, "conclusion": conclusion, "inspection": inspection, "events_sha256": digest(events)}
            try:
                outcomes.append(_approve(connection, sha, receipt, status=conclusion["status"],information_groups=groups))
            except ValueError as exc:
                outcomes.append(_approve(connection, sha, {**receipt, "final_check_error": str(exc)}, status="needs_correction"))
    atomic_write_json(root / "receipts" / (digest(outcomes) + ".json"), {"reviews": outcomes, "claim": claim})
    atomic_write_json(root / "claim.json", {**claim, "released_at": now_stamp()})
    return {"reviewed": len(outcomes), "review_ids": outcomes}


def review_activation_status(root, *, database=None):
    """Report this packet's actual review and current pointers without queuing work."""
    root = Path(root)
    packet = json.loads((root / "packet.json").read_text(encoding="utf-8"))
    selected = resolve_database(database, frozen=packet["registry_database"])
    if os.getenv("CLIMATE_REGISTRY_DB", "").strip():
        resolve_database(frozen=packet["registry_database"])
    candidates = {item["candidate_sha256"] for item in packet["candidates"]}
    result = {"status": "pending_review" if candidates else "no_approved_candidates",
        "candidate_count": len(candidates), "reviewed_count": 0, "approved_count": 0,
        "published_count": 0, "needs_correction_count": 0, "rejected_count": 0,
        "pending_count": len(candidates), "queued_count": 0,
        "approved_candidates": [], "public_revision": None,
        "downstream_sync_status": "not_checked"}
    claim_path = root / "claim.json"
    claim = json.loads(claim_path.read_text(encoding="utf-8")) if claim_path.is_file() else {}
    review_ids = set()
    if claim.get("packet_sha256") == digest(packet):
        for path in (root / "receipts").glob("*.json"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if (receipt.get("claim") or {}).get("token") == claim["token"]:
                review_ids.update(receipt.get("reviews", []))
    reviewed = {}
    with sqlite3.connect(f"{selected.as_uri()}?mode=ro", uri=True) as connection:
        # The handoff revision and candidate approvals must describe one read snapshot.
        connection.execute("BEGIN")
        result["public_revision"] = public_revision(selected, connection=connection)
        for review_id in sorted(review_ids):
            row = connection.execute("""SELECT r.candidate_sha256,r.status,r.receipt_json,
                p.latest_candidate_sha256,p.published_candidate_sha256,p.is_visible,
                c.entity_kind,c.entity_id,r.review_id
                FROM registry_reviews r JOIN registry_candidates c ON c.candidate_sha256=r.candidate_sha256
                JOIN registry_publication p ON p.entity_kind=c.entity_kind AND p.entity_id=c.entity_id
                WHERE r.review_id=?""", (review_id,)).fetchone()
            if row is None or row[0] not in candidates:
                continue
            evidence = json.loads(row[2]).get("claim") or {}
            if evidence.get("token") == claim["token"] and evidence.get("packet_sha256") == digest(packet):
                reviewed[row[0]] = row
    result["reviewed_count"] = len(reviewed)
    result["pending_count"] = len(candidates - reviewed.keys())
    for sha, row in reviewed.items():
        if row[1] == "pass" and row[3] == sha and row[4] == sha:
            result["approved_count"] += 1
            result["published_count"] += int(bool(row[5]))
            result["approved_candidates"].append({"entity_kind": row[6], "entity_id": row[7],
                "candidate_sha256": sha, "review_id": row[8], "is_visible": bool(row[5])})
        elif row[1] in {"needs_correction", "rejected"}:
            result[row[1] + "_count"] += 1
        else:
            result["pending_count"] += 1
    approved, published = result["approved_count"], result["published_count"]
    if approved:
        result["status"] = ("published" if published == approved else "approved") if approved == len(candidates) else (
            "partially_published" if published else "partially_approved")
    elif result["needs_correction_count"]:
        result["status"] = "needs_correction"
    elif result["reviewed_count"]:
        result["status"] = "no_approved_candidates"
    return result


def migrate_publication(database, backup_dir, *, apply=False):
    """One-time schema migration: accept the actual legacy view, then stage updates."""
    from .persistent import _exclusive_database_lock, _backup_name, _sqlite_sidecars
    from .schema import apply_migrations
    from .contract import validate_registry_contract, SCHEMA_VERSION
    database = resolve_database(database)
    with _exclusive_database_lock(database):
        with sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            version = validate_registry_contract(connection)
            if not apply:
                has_pdf = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pdf_intake_articles'").fetchone() is not None
                return {"status": "dry_run", "schema_version": version, "target_version": SCHEMA_VERSION,
                    "core_articles": connection.execute("SELECT count(*) FROM articles").fetchone()[0],
                    "pdf_articles": connection.execute("SELECT count(*) FROM pdf_intake_articles").fetchone()[0] if has_pdf else 0}
            if version < SCHEMA_VERSION:
                backup_dir = Path(backup_dir)
                backup_dir.mkdir(parents=True, exist_ok=True)
                backup = backup_dir / _backup_name(database)
                if _sqlite_sidecars(database):
                    raise ValueError("Registry migration requires checkpointed SQLite sidecars")
                import shutil
                with database.open("rb") as source, backup.open("xb") as target:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
                apply_migrations(connection)
            else:
                backup = None
            if version >= 21:
                from .display import refresh_display
                with connection:
                    refresh_display(connection)
                return {"status":"migrated","schema_version":SCHEMA_VERSION,"accepted_legacy":0,"manual_materialized":0,
                    "manual_published":0,"staged":0,
                    "core_supplements":connection.execute("SELECT count(*) FROM knowledge_versions WHERE source_ref LIKE 'registry-supplement:%'").fetchone()[0],
                    "pdf_classifications":connection.execute("SELECT count(*) FROM knowledge_versions WHERE source_ref LIKE 'pdf-classification:%'").fetchone()[0],
                    "backup":str(backup) if backup else None}
            accepted = 0
            with connection:
                information_groups = _information_groups(connection)
                for kind, table, column in (("article", "articles", "article_id"), ("pdf_article", "pdf_intake_articles", "article_id"),
                    ("meeting", "climate_events", "event_id"), ("pdf_meeting", "pdf_intake_calendar_items", "event_id")):
                    for (identity,) in connection.execute(f"SELECT DISTINCT {column} FROM {table}").fetchall():
                        if version >= 21:
                            continue
                        if canonical_entity(connection, kind, identity) != (kind, identity):
                            continue
                        if connection.execute("SELECT 1 FROM registry_publication WHERE entity_kind=? AND entity_id=?", (kind, identity)).fetchone():
                            continue
                        sha = stage_snapshot(connection, snapshot_entity(connection, kind, identity, include_pending=False,information_groups=information_groups), basis="accepted_legacy")
                        _approve(connection, sha, {"basis": "pre-migration actual public Registry rows", "previous_schema": version}, status="accepted_legacy")
                        accepted += 1
                from .display import refresh_display
                refresh_display(connection)
            with connection:
                materialized = materialize_manual(connection)
                staged = stage_entities(connection)
                supplemented = 0
                for row in connection.execute("""SELECT c.candidate_sha256,c.snapshot_json FROM registry_publication p
                    JOIN registry_candidates c ON c.candidate_sha256=p.latest_candidate_sha256
                    WHERE p.published_candidate_sha256 IS NOT p.latest_candidate_sha256""").fetchall():
                    snapshot = json.loads(row[1])
                    baseline_row = connection.execute("SELECT c.snapshot_json FROM registry_publication p JOIN registry_candidates c ON c.candidate_sha256=p.published_candidate_sha256 WHERE p.entity_kind=? AND p.entity_id=?", (snapshot["entity_kind"],snapshot["entity_id"])).fetchone()
                    baseline = json.loads(baseline_row[0]) if baseline_row else None
                    comparable = json.loads(json.dumps(snapshot))
                    comparable["supplements"] = []
                    comparable.pop("information_targets",None)
                    if baseline:
                        baseline.pop("information_targets",None)
                    baseline_ids = {item["enrichment_id"] for item in (baseline or {}).get("tables",{}).get("article_enrichments",[])}
                    flagged_ids = {"manual-"+digest([item["knowledge_id"],json.loads(item["evidence_json"])])[:32] for item in snapshot.get("supplements",[]) if json.loads(item["evidence_json"]).get("materialize_manual_enrichment")} - baseline_ids
                    if "article_enrichments" in comparable["tables"]:
                        comparable["tables"]["article_enrichments"] = [item for item in comparable["tables"]["article_enrichments"] if item["enrichment_id"] not in flagged_ids]
                    if snapshot.get("supplements") and baseline and not baseline.get("supplements") and digest(baseline)==digest(comparable):
                        _approve(connection, row[0], {"basis": "owner-approved historical manual supplement",
                            "source_rows": [json.loads(item["evidence_json"])["source_row_sha256"] for item in snapshot["supplements"]]}, status="accepted_legacy")
                        supplemented += 1
                refresh_display(connection)
            return {"status": "migrated", "schema_version": SCHEMA_VERSION, "accepted_legacy": accepted,
                "manual_materialized": materialized, "manual_published": supplemented,
                "staged": len(staged), "core_supplements": connection.execute("SELECT count(*) FROM knowledge_versions WHERE source_ref LIKE 'registry-supplement:%'").fetchone()[0],
                "pdf_classifications": connection.execute("SELECT count(*) FROM knowledge_versions WHERE source_ref LIKE 'pdf-classification:%'").fetchone()[0],
                "backup": str(backup) if backup else None}


def materialize_manual(connection):
    """Only the seven explicitly approved core supplements become manual rows."""
    added = 0
    for row in _rows(connection, "knowledge_versions", "source_ref LIKE 'registry-supplement:%'", ()):
        evidence = json.loads(row["evidence_json"])
        if not evidence.get("materialize_manual_enrichment"):
            continue
        pending = evidence["pending_enrichment"]
        content_id, version_id = evidence.get("content_version_id"), evidence.get("article_version_id")
        if not content_id and not version_id:
            raise ValueError("manual supplement lacks an exact article version")
        if content_id:
            content = connection.execute("SELECT content_sha256 FROM article_content_versions WHERE content_version_id=? AND article_id=?", (content_id, row["entity_id"])).fetchone()
            if content is None or content[0] != evidence.get("content_sha256"):
                raise ValueError("manual supplement body identity differs")
        key = "manual-" + digest([row["knowledge_id"], evidence])[:32]
        cursor = connection.execute("""INSERT OR IGNORE INTO article_enrichments(
            enrichment_id,article_id,content_version_id,article_version_id,status,summary,categories_json,keywords_json,
            language,generator_kind,generator_name,generator_version,generated_at,error_code,error_message)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)""", (key, row["entity_id"], content_id,
                None if content_id else version_id, "complete", pending["summary"], json.dumps(pending["categories"]),
                json.dumps(pending["keywords"]), pending["language"], "manual", "registry-supplement",
                evidence.get("source_row_sha256") or row["knowledge_id"], row["recorded_at"]))
        added += cursor.rowcount
    return added


def snapshot_metadata(connection, kind, entity_id):
    if not enabled(connection) or not connection.execute("SELECT 1 FROM sqlite_temp_master WHERE name='public_snapshot_metadata'").fetchone():
        return None
    kind, entity_id = canonical_entity(connection, kind, entity_id)
    row = connection.execute("SELECT snapshot_json FROM public_snapshot_metadata WHERE entity_kind=? AND entity_id=?", (kind, entity_id)).fetchone()
    return json.loads(row[0]) if row else None


def _core_supplement_fields(snapshot, item, evidence):
    """The one-time supplement belongs to its original version/enrichment."""
    article=next(row for row in snapshot["tables"]["articles"] if row["article_id"]==snapshot["entity_id"])
    if "article_version_id" in evidence and evidence["article_version_id"]!=article["current_version_id"]:
        return set()
    if "content_version_id" in evidence and evidence["content_version_id"]!=article.get("current_content_version_id"):
        return {"title"}
    if evidence.get("content_sha256"):
        content=next((row for row in snapshot["tables"]["article_content_versions"] if row["content_version_id"]==article.get("current_content_version_id")),None)
        if not content or content["content_sha256"]!=evidence["content_sha256"]:
            return {"title"}
    candidates=[row for row in snapshot["tables"].get("article_enrichments",[]) if row["status"]=="complete" and (
        (article.get("current_content_version_id") is not None and row.get("content_version_id")==article["current_content_version_id"]) or
        (row.get("content_version_id") is None and row.get("article_id")==article["article_id"] and row.get("article_version_id")==article["current_version_id"]))]
    selected=max(candidates,key=lambda row:(row.get("content_version_id") is not None,row["generated_at"],row["enrichment_id"]),default=None)
    if selected is None:
        return {"title","summary","categories","keywords"}
    original={json.loads(row["evidence_json"]).get("enrichment_id") for row in snapshot["tables"].get("knowledge_versions",[]) if
        row["entity_id"]==article["article_id"] and row["source_ref"]=="legacy-core:"+article["article_id"]}
    if evidence.get("materialize_manual_enrichment"):
        original.add("manual-"+digest([item["knowledge_id"],evidence])[:32])
    return {"title","summary","categories","keywords"} if selected["enrichment_id"] in original else {"title"}


def approved_display(snapshot):
    """A reused report/PDF summary keeps its observed provenance after classification."""
    display = {}
    for item in snapshot.get("supplements", []):
        if snapshot["entity_kind"] == "article" and not item["source_ref"].startswith("registry-supplement:"):
            continue
        evidence = json.loads(item["evidence_json"])
        pending = evidence["pending_enrichment"]
        fields=_core_supplement_fields(snapshot,item,evidence) if snapshot["entity_kind"]=="article" else {"title","summary","categories","keywords"}
        display.update({key: value for key, value in pending.items() if key in fields and value is not None})
        if "summary" not in fields:
            continue
        source = evidence.get("field_sources", {}).get("summary")
        display["summary_provenance"] = ("content_enrichment" if source == "current_content_enrichment"
            else "source_report" if source in {"observed_summary", "report_summary"}
            else evidence.get("summary_basis") or "manual_enrichment")
        display["metadata_provenance"] = {"categories": "manual_supplement", "keywords": "manual_supplement"}
        display["supplement_provenance"] = evidence
        display["supplement_generator"] = {"kind": "manual", "name": "registry-supplement",
            "version": evidence["source_row_sha256"]}
    display.update(snapshot.get("derived_display", {}))
    return display


def public_revision(database, *, connection=None):
    if connection is not None:
        if not enabled(connection):
            return None
        from .verification import PUBLICATION_POLICY
        adoptions = [tuple(row) for row in connection.execute("SELECT adoption_id FROM pdf_intake_summary_adoptions ORDER BY adoption_id")] if connection.execute("PRAGMA user_version").fetchone()[0] >= 23 else []
        return digest({"policy": PUBLICATION_POLICY, "adoptions": adoptions, "publications": [tuple(row) for row in connection.execute("SELECT entity_kind,entity_id,is_visible,published_candidate_sha256 FROM registry_publication WHERE published_candidate_sha256 IS NOT NULL ORDER BY entity_kind,entity_id")]})
    from .read_api import RegistryReader
    with RegistryReader(database, repository_root=Path(__file__).resolve().parents[1], public=False).connect() as connection:
        return public_revision(database, connection=connection)


def public_wiki_snapshot(database, *, wiki_dir=None):
    """Bind public pages to the revision from the same frozen Registry read."""
    from .read_api import RegistryReader
    reader = RegistryReader(database, repository_root=Path(__file__).resolve().parents[1])
    # Bulk Wiki/KB construction keeps the existing approved projection contract.
    # Target-page HTTP reads use public_wiki_pages(page=...) and the direct reader.
    with reader.public_snapshot():
        with reader.connect() as connection:
            revision = public_revision(database, connection=getattr(reader, "_snapshot_source_connection", connection))
        if revision is None and os.getenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT") != "1":
            return None, None
        return public_wiki_pages(database, wiki_dir=wiki_dir, reader=reader), revision


def public_wiki_pages(database, *, wiki_dir=None, reader=None, source_dir=None, page=None):
    from tempfile import TemporaryDirectory
    from .wiki import sync_registry_wiki
    static_dir = Path(wiki_dir) if wiki_dir is not None else Path(__file__).resolve().parents[1] / "wiki"
    static_path = static_dir / "public-registry.json"
    if os.getenv("CLIMATE_REGISTRY_STATIC_SNAPSHOT") == "1":
        if static_path.is_file():
            artifact = json.loads(static_path.read_text(encoding="utf-8"))
            sha = artifact.pop("artifact_sha256")
            from .verification import PUBLICATION_POLICY
            if artifact.get("publication_policy") != PUBLICATION_POLICY or digest(artifact) != sha:
                raise ValueError("Git public Wiki snapshot identity differs")
            pages = artifact["wiki_pages"]
            return pages if page is None else ({page: pages[page]} if page in pages else {})
        return {}
    if page is not None:
        from .read_api import RegistryNotFoundError, RegistryReader
        selected = reader or RegistryReader(database, repository_root=Path(__file__).resolve().parents[1], source_dir=source_dir)
        with selected.public_snapshot(direct=True):
            with selected.connect() as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version >= 21:
                from .wiki import render_registry_page
                try:
                    markdown = render_registry_page(Path(database), page, reader=selected, source_dir=source_dir)
                except RegistryNotFoundError:
                    match = re.fullmatch(r"article-([A-Za-z0-9_-]+)\.md", page)
                    if match:
                        with selected.connect() as connection:
                            exists = connection.execute(
                                "SELECT 1 FROM articles WHERE article_id=?", (match.group(1),)
                            ).fetchone()
                        # Older PDF intake still serves its activated projection
                        # when this Registry has never owned the article. An
                        # existing but hidden/unapproved core identity stays
                        # denied by the exact public read above.
                        if exists is None:
                            return None
                    raise
                if markdown is None:
                    match = re.fullmatch(r"article-([A-Za-z0-9_-]+)\.md", page)
                    if match:
                        with selected.connect() as connection:
                            exists = connection.execute(
                                "SELECT 1 FROM articles WHERE article_id=?", (match.group(1),)
                            ).fetchone()
                        if exists is None:
                            return None
                return {page: markdown} if markdown is not None else {}
        # Keep the existing full renderer for private and schema-20 registries.
        with TemporaryDirectory(prefix="climate-public-wiki-page-") as temporary:
            directory = Path(temporary)
            sync_registry_wiki(Path(database), directory)
            target = directory / page
            return {page: target.read_text(encoding="utf-8")} if target.is_file() else None
    if reader is None and public_revision(database) is None:
        return None
    with TemporaryDirectory(prefix="climate-public-wiki-") as temporary:
        directory = Path(temporary)
        if reader is None:
            sync_registry_wiki(Path(database), directory)
        else:
            from .wiki import _registry_pages_read
            _registry_pages_read(Path(database),directory,reader=reader)
        pages = {path.name: path.read_text(encoding="utf-8") for path in directory.glob("*.md")}
        if source_dir is not None:
            selected_reader = reader
            if selected_reader is None:
                from .read_api import RegistryReader
                selected_reader=RegistryReader(database,repository_root=Path(__file__).resolve().parents[1])
            with selected_reader.public_snapshot():
                with selected_reader.connect() as connection:
                    registered = {row[0]: (row[1], row[2]) for row in connection.execute(
                        "SELECT report_date,filename,report_sha256 FROM reports")}
                from .reports import parse_report_directory
                from .wiki import _render_registry_report_page, _registry_report_markdown
                from climate_monitor.dedupe import canonical_url
                archive_details = None
                for report in parse_report_directory(Path(source_dir), allow_offcycle=True):
                    if report.report_date in registered:
                        if registered[report.report_date] == (report.path.name, report.sha256):
                            rendered = _render_registry_report_page(selected_reader, report.report_date, source_report=report)
                            if rendered is not None:
                                pages[report.path.name] = rendered
                        continue
                    if archive_details is None:
                        if getattr(selected_reader, "_snapshot_direct", False):
                            identities = [identity for (_, identity), snapshot in selected_reader._public_candidates("article").items()
                                if any(row.get("publication_eligible") and row.get("document_kind") == "article"
                                    for row in snapshot.get("tables", {}).get("articles", []))]
                        else:
                            with selected_reader.connect() as connection:
                                identities = [row[0] for row in connection.execute("SELECT article_id FROM articles WHERE publication_eligible=1 AND document_kind='article'")]
                        archive_details = {}
                        for identity in identities:
                            detail = selected_reader.article(identity)
                            archive_details.setdefault(canonical_url(detail["canonical_url"]), []).append(detail)
                    articles = []
                    for article in report.articles:
                        choices = archive_details.get(canonical_url(article.url), [])
                        if len(choices) == 1:
                            articles.append({"article": choices[0], "source_report_article": True})
                    if articles:
                        pages[report.path.name] = _registry_report_markdown(report.report_date, report.path.name,
                            report.sha256, articles, approved_versions=True, include_top_source=True)
        pages["index.md"] = ("# Climate Registry\n\n" + "\n".join(f"- [{name.removesuffix('.md')}]({name})" for name in sorted(pages))).rstrip("\n") + "\n"
        return pages


def public_meeting_coverage(coverage):
    """Keep the existing public meeting status/counts, never raw run evidence."""
    coverage = coverage if isinstance(coverage, dict) else {}
    result = {"status": coverage.get("status") if coverage.get("status") in {
        "processed", "partial", "failed", "running", "disabled", "enabled_unprocessed", "unavailable"
    } else "unavailable"}
    if coverage.get("records_scope") == "approved_versions":
        result["records_scope"] = "approved_versions"
    if type(coverage.get("returned_record_count")) is int and coverage["returned_record_count"] >= 0:
        result["returned_record_count"] = coverage["returned_record_count"]
    return result


def export_public_snapshot(database, output, *, reader=None, source_dir=None):
    """Export approved public data, never a business database or pending rows."""
    from .read_api import RegistryReader
    from climate_delivery.io import atomic_write_json
    database = resolve_database(database)
    reader = reader or RegistryReader(database, repository_root=Path(__file__).resolve().parents[1])
    with reader.public_snapshot(direct=True):
        if getattr(reader, "_snapshot_direct", False):
            ids = [identity for kind, identity in reader._public_candidates("article")]
        else:
            with reader.connect() as connection:
                ids = [row[0] for row in connection.execute("SELECT article_id FROM articles ORDER BY article_id")]
        pdf_reports = reader.pdf_reports_all()
        pdf_details = {}
        from .read_api import RegistryNotFoundError
        for report in pdf_reports:
            try:
                pdf_details[report["document_sha256"]] = _pdf_report_dto(reader.pdf_report(report["document_sha256"]))
            except RegistryNotFoundError:
                # Preserve the full-source archive gate when only some observations are public.
                pass
        registry_reports, registry_details = [], {}
        page = 1
        while True:
            result = reader.reports(page=page, page_size=100)
            registry_reports.extend(result["items"])
            if len(registry_reports) >= result["pagination"]["total"]:
                break
            page += 1
        for report in registry_reports:
            payload, identity = reader.report_with_identity(report["report_date"])
            payload["articles"] = [_public_dto(item) for item in payload.get("articles", [])]
            registry_details[report["report_date"]] = {"payload": payload, "identity": {
                key: getattr(identity, key) for key in ("report_date", "filename", "report_title", "report_sha256")}}
        from .verification import PUBLICATION_POLICY
        pdf_articles = reader.pdf_articles_all(include_linked=True)
        value = {"schema_version": "climate-public-snapshot.v1", "publication_policy": PUBLICATION_POLICY,
            "knowledge_chronology": reader.knowledge_chronology(),
            "articles": [_public_article_dto(reader.article(identity)) for identity in ids],
            "pdf_articles": [_pdf_dto(reader.pdf_article_appearances(item)) for item in pdf_articles],
            "meetings": [_calendar_dto(item) for item in reader.pdf_calendar_items_all()], "meeting_records": [_calendar_dto(item) for item in reader.meetings_all(base_date="1900-01-01")],
            "meeting_coverage": public_meeting_coverage(reader.meetings(base_date="1900-01-01", page_size=1)["coverage"]),
            "pdf_reports": pdf_reports, "pdf_report_details": pdf_details,
            "registry_status": reader.status(), "registry_reports": registry_reports,
            "registry_report_details": registry_details,
            "wiki_pages": public_wiki_pages(database,reader=reader,source_dir=source_dir)}
        date_scopes = {item["record_reference"]["candidate_sha256"]: context
            for item in pdf_articles if (context := reader.legacy_pdf_date_context(item))}
        if date_scopes:
            value["pdf_date_scopes"] = date_scopes
    value["artifact_sha256"] = digest(value)
    atomic_write_json(Path(output), value)
    return {"status": "exported", "articles": len(value["articles"]),
        "pdf_articles": len(value["pdf_articles"]), "artifact_sha256": value["artifact_sha256"]}


def install_git_snapshot(database, wiki_dir):
    """The existing Render temporary DB can serve committed approved Git data."""
    from .information_checks import _writer
    wiki_dir = Path(wiki_dir)
    path = wiki_dir / "public-registry.json"
    artifact = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if artifact is None:
        return None
    if artifact:
        sha = artifact.pop("artifact_sha256")
        from .verification import PUBLICATION_POLICY
        if artifact.get("schema_version") != "climate-public-snapshot.v1" or artifact.get("publication_policy") != PUBLICATION_POLICY or digest(artifact) != sha:
            raise ValueError("Git public snapshot identity differs")
        artifact["artifact_sha256"] = sha
    with _writer(Path(database)) as connection:
        if artifact:
            payloads = {item["article_id"]: item for item in artifact["articles"]}
            # The Git snapshot defines the current public allowlist; source files
            # remain an immutable archive and cannot republish excluded articles.
            connection.execute("UPDATE registry_publication SET is_visible=0 WHERE entity_kind='article'")
            for identity, item in payloads.items():
                if connection.execute("SELECT 1 FROM articles WHERE article_id=?", (identity,)).fetchone():
                    continue
                source = connection.execute("SELECT source_id FROM sources WHERE hostname=?",(item["source"],)).fetchone()
                source_id = source[0] if source else "git-source-" + digest(item["source"])[:24]
                if source is None:
                    connection.execute("INSERT INTO sources VALUES(?,?,?,?,?)", (source_id, item["source"], item["publisher"], item["first_seen"], item["last_seen"]))
                connection.execute("""INSERT INTO articles(article_id,canonical_url,source_id,first_seen,last_seen,document_kind,publication_eligible,display_policy)
                    VALUES(?,?,?,?,?,?,?,?)""", (identity,item["canonical_url"],source_id,item["first_seen"],item["last_seen"],item["document_kind"],int(item["publication_eligible"]),item["display_policy"]))
        else:
            payloads = {}
        aliases = _identity_aliases(connection)
        groups = _information_groups(connection, identity_aliases=aliases)
        for (identity,) in connection.execute("SELECT article_id FROM articles").fetchall():
            snapshot = snapshot_entity(connection, "article", identity, include_pending=False,
                information_groups=groups, identity_aliases=aliases)
            payload = payloads.get(identity)
            if artifact and payload is None:
                continue
            article_page = wiki_dir / ("article-" + identity + ".md")
            if payload:
                snapshot["static_payload"] = payload
            elif article_page.is_file():
                snapshot["git_wiki"] = {"markdown": article_page.read_text(encoding="utf-8"),
                    "sha256": digest(article_page.read_text(encoding="utf-8")), "basis": "approved committed Wiki"}
            sha = stage_snapshot(connection, snapshot, basis="accepted_legacy")
            _approve(connection, sha, {"basis": "approved committed Git snapshot"}, status="accepted_legacy")
            connection.execute("UPDATE registry_publication SET is_visible=1 WHERE entity_kind='article' AND entity_id=?", (identity,))
    return artifact


def _public_dto(payload):
    excluded = {"latest_fetch", "supplement_provenance", "record_reference"}
    value = {key: item for key, item in payload.items() if key not in excluded}
    if "publisher" in value:
        value["publisher"] = publisher_name(value["publisher"],
            [value.get("canonical_url"), value.get("url")])
    if "acquisition_observations" in payload:
        value["acquisition_observations"] = [{key: item for key, item in row.items() if key in {
            "acquisition_item_id", "batch_id", "raw_url", "source_name", "title", "summary", "discovered_at",
            "discovery_kind", "discovery_ref", "publication_date", "publication_date_evidence", "date_status", "collected_at", "content_version_id", "origins", "fetch", "resolved_fetch"}}
            for row in payload.get("acquisition_observations", []) if row.get("processing_status", "complete") == "complete" and row.get("selection_status", "selected") == "selected"]
        for row in value["acquisition_observations"]:
            for key in ("fetch", "resolved_fetch"):
                fetch = row.pop(key, None) or {}
                if fetch.get("status") == "success":
                    row[key] = {field:fetch.get(field) for field in ("fetch_id", "status", "fetched_at", "content_version_id", "requested_url", "final_url")}
            if "publication_date_evidence" in row:
                row["publication_date_evidence"] = _date_evidence_dto(row["publication_date_evidence"])
    if "date_observations" in payload:
        value["date_observations"] = [{key:item for key,item in row.items() if key in {"observation_id","kind","observed_at","recorded_at"}} | {
            "evidence":_date_evidence_dto(row.get("evidence",{}))}
            for row in payload.get("date_observations", [])]
    if "pdf_occurrences" in value:
        value["pdf_occurrences"]=[_occurrence_dto(item) for item in value["pdf_occurrences"]]
    if value.get("manual_supplement"):
        value["manual_supplement"] = _manual_dto(value["manual_supplement"])
    return value


def _public_article_dto(payload):
    """Keep top-level article detail keys consistent across direct and static reads."""
    value = dict(payload)
    value.setdefault("activity_dates", [])
    value.setdefault("is_activity", bool(value["activity_dates"]))
    return _public_dto(value)


def _date_evidence_dto(value):
    if not isinstance(value, dict):
        return value
    return {key:item for key,item in value.items() if key in {
        "kind","url","date_kind","match_basis","source_url","target_url","field","label","text","source_system",
        "table","record_id","date_basis","date_precision","date_text","report_filename","report_date","note","acquisition_item_id",
        "event_name","event_type","event_status","event_start_date","event_end_date","event_organizer",
        "event_location","event_timezone","event_url","event_summary","review_status",
        "date_normalization","source_date_precision","authority","instruction_reference","authorization_id","event_id"}}


def _manual_dto(value):
    return {key: item for key, item in value.items() if key in {"generator", "field_sources", "summary_basis", "source_row_sha256"}}


def _calendar_dto(item):
    value={key: value for key, value in item.items() if key not in {"checks", "reader", "attempts", "source_observations", "item_json", "evidence", "original_pdf_base64"}}
    if "pdf_observations" in value:
        value["pdf_observations"]=[_calendar_dto(observation) for observation in value["pdf_observations"]]
    return value


def public_pdf_source_provenance(sources):
    """AC1/6 export contract: source labels/times survive; storage locators stay internal."""
    values=[]
    for source in sources if isinstance(sources,list) else []:
        if not isinstance(source,dict) or not isinstance(source.get("filename"),str) or not source["filename"]:
            continue
        value={"filename":source["filename"].replace("\\","/").rsplit("/",1)[-1]}
        if isinstance(source.get("observed_at"),str):
            value["observed_at"]=source["observed_at"]
        values.append(value)
    return values


def _occurrence_dto(item):
    value = {key:value for key,value in item.items() if key not in {"checks","reader","attempts","source_observations","source_provenance","original_pdf_base64"}}
    provenance=public_pdf_source_provenance(item.get("source_observations",item.get("source_provenance",[])))
    if provenance:
        value["source_provenance"]=provenance
    if "publication_date_evidence" in value:
        value["publication_date_evidence"] = _date_evidence_dto(value["publication_date_evidence"])
    return value


def _pdf_dto(item):
    payload = {key: value for key, value in item.items() if key not in {"checks", "reader", "attempts"}}
    if "publisher" in payload:
        payload["publisher"] = publisher_name(payload["publisher"],
            [payload.get("canonical_url"), payload.get("url")])
    if payload.get("manual_enrichment"):
        manual = payload["manual_enrichment"]
        payload["manual_enrichment"] = {key: value for key, value in manual.items() if key in {"generator", "categories", "keywords", "summary_basis", "source_row_sha256"}}
    if "occurrences" in item:
        payload["occurrences"] = [_occurrence_dto(row) for row in item["occurrences"]]
    if "date_observations" in payload:
        payload["date_observations"] = [{key: value for key, value in row.items()
            if key in {"observation_id", "kind", "observed_at", "recorded_at"}} | {
                "evidence": _date_evidence_dto(row.get("evidence", {}))}
            for row in payload["date_observations"]]
    if isinstance(item.get("latest_occurrence"), dict):
        payload["latest_occurrence"] = _occurrence_dto(item["latest_occurrence"])
    return payload


def _pdf_report_dto(item):
    # Original bytes and arbitrary PDF metadata remain in the external archive.
    fields = {"report_id","document_sha256","source_kind","report_title","filename","report_date",
        "article_count","calendar_count","page_count","monitoring_status","source_label","edition",
        "reporting_period","period_start","period_end","pdf_created_at","pdf_modified_at",
        "imported_at","source_filenames"}
    value = {key: field for key, field in item.items() if key in fields}
    value["articles"] = [_pdf_dto(article) for article in item.get("articles",[])]
    value["calendar_items"] = [_calendar_dto(meeting) for meeting in item.get("calendar_items",[])]
    from .pdf_summary import public_adopted_summary
    value.update(public_adopted_summary(item))
    value["pages"] = []
    value["report_pdf"] = None  # Git provides metadata, never a PDF download.
    return value


def _merge_pdf_article_payloads(
    public: dict[str, Any] | None, runtime: dict[str, Any] | None,
) -> dict[str, Any] | None:
    from .information_checks import merge_checked_observation
    payloads = [item for item in (public, runtime) if item is not None]
    if not payloads:
        return None
    merged = {**payloads[-1], **payloads[0]}
    occurrences: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        for item in payload.get("occurrences", []):
            occurrence_id = item["occurrence_id"]
            if not isinstance(occurrence_id, str) or not occurrence_id.strip():
                raise ValueError("PDF occurrence requires an exact occurrence identity")
            occurrences[occurrence_id] = (
                merge_checked_observation(occurrences[occurrence_id], item)
                if occurrence_id in occurrences else item
            )
    merged["occurrences"] = sorted(
        occurrences.values(),
        key=lambda item: (item.get("report_date") or "", item.get("page") or 0, item["occurrence_id"]),
        reverse=True,
    )
    dates = [item.get("report_date") for item in merged["occurrences"] if item.get("report_date")]
    merged["first_seen"] = min(dates) if dates else None
    merged["last_seen"] = max(dates) if dates else None
    if runtime and runtime.get("type_safe_classification") is not None:
        merged["type_safe_classification"] = runtime["type_safe_classification"]
    if merged["occurrences"]:
        latest = next((item for item in merged["occurrences"] if not item.get("metadata_only")), None)
        if latest is None:
            return merged if public and all(item.get("metadata_only") for item in merged["occurrences"]) else None
        if not (isinstance(merged.get("summary"), str) and merged["summary"].strip()
                and merged.get("summary_provenance")):
            summary = latest.get("display_summary")
            if isinstance(summary, str) and summary.strip() and latest.get("display_summary_provenance"):
                merged["summary"] = summary
                merged["summary_provenance"] = latest["display_summary_provenance"]
            else:
                merged["summary"] = latest.get("summary")
                merged.pop("summary_provenance", None)
    return merged
