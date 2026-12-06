"""Run the independent PDF and web activation intake writer."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from urllib import request
from urllib.parse import urlencode

from climate_registry.pdf_pipeline import PdfIntakePipeline


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _reload_chat(expected_generation_id: str) -> None:
    timeout = int(os.getenv("CLIMATE_PDF_RELOAD_TIMEOUT_SECONDS", "900"))
    if not 1 <= timeout <= 3600:
        raise ValueError("CLIMATE_PDF_RELOAD_TIMEOUT_SECONDS must be between 1 and 3600")
    call = request.Request(
        _required("CLIMATE_PDF_RELOAD_URL") + "?" + urlencode({"generation_id": expected_generation_id}),
        method="POST",
        headers={"X-Reload-Token": _required("RELOAD_TOKEN")},
    )
    with request.urlopen(call, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"Chat reload returned HTTP {response.status}")
        payload = json.load(response)
    projection = payload.get("pdf_projection") if isinstance(payload, dict) else None
    if not isinstance(projection, dict) or projection.get("generation_id") != expected_generation_id:
        raise RuntimeError("Chat reload did not activate the requested PDF Wiki projection")


def _pipeline() -> PdfIntakePipeline:
    from climate_registry.publication import resolve_database
    database = resolve_database()
    return PdfIntakePipeline(
        queue_dir=Path(_required("CLIMATE_PDF_INTAKE_QUEUE_DIR")),
        database=database,
        backup_dir=Path(_required("CLIMATE_REGISTRY_BACKUP_DIR")),
        runtime_wiki_dir=Path(_required("CLIMATE_PDF_RUNTIME_WIKI_DIR")),
        reload_chat=_reload_chat,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Process durable PDF and web activation batches.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--seal-prepared", type=Path, metavar="OUT")
    mode.add_argument("--adopt-prepared", type=Path, metavar="SEAL")
    parser.add_argument("--seal-sha256")
    parser.add_argument("--expected-active-sha256")
    parser.add_argument("--apply", action="store_true", help="Install and activate --adopt-prepared after validation")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    args = parser.parse_args()
    if args.adopt_prepared and not (args.seal_sha256 and args.expected_active_sha256):
        parser.error("--adopt-prepared requires --seal-sha256 and --expected-active-sha256")
    if not args.adopt_prepared and (args.apply or args.seal_sha256 or args.expected_active_sha256):
        parser.error("--apply and the expected SHA-256 options require --adopt-prepared")
    pipeline = _pipeline()
    if args.seal_prepared:
        from climate_registry.prepared_publication import seal_prepared
        print(json.dumps(seal_prepared(pipeline, args.seal_prepared)))
        return 0
    if args.adopt_prepared:
        from climate_registry.prepared_publication import install_prepared, load_seal
        result = install_prepared(pipeline, load_seal(args.adopt_prepared, args.seal_sha256),
                                  args.expected_active_sha256, apply=args.apply)
        print(json.dumps(result))
        return 0 if result.get("chat_ready") or not args.apply else 1
    while True:
        from climate_registry.pdf_author import advance
        # Dispatch/reconcile outside intake-writer; children own their model waits.
        advance(pipeline)
        result = pipeline.process_next()
        advance(pipeline)
        if result is not None:
            print(f"{result['batch_id']} {result['stage']}", flush=True)
        if args.once:
            return 0 if result is None or result.get("chat_ready") else 1
        time.sleep(max(args.poll_seconds, 0.1))


if __name__ == "__main__":
    raise SystemExit(main())
