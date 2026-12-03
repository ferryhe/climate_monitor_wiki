# Deployment: Docker + Caddy HTTPS

The wiki runs as two containers behind Caddy. The public site is available at
`https://$PUBLIC_HOST` with Caddy-managed public-CA TLS. The host's
private IP remains available for internal health checks with Caddy's internal
CA.

The examples below are generic contracts. For an existing server,
read the deployed `PUBLIC_HOST` and `SITE_HOST` from `.env` and record the
current commit and service state; do not infer live configuration from this
document. Current pipeline cutover gates and wrapper ownership are in
[PIPELINE_REFERENCE.md](../PIPELINE_REFERENCE.md) and
[PIPELINE_CONFIG.md](../PIPELINE_CONFIG.md).

## Stack

| Compose service | Image | Role |
|---|---|---|
| `wiki` | built from `Dockerfile`; `${COMPOSE_PROJECT_NAME}-wiki:local` by default | uvicorn serving `api_server:app` on 8501 (internal only) |
| `caddy` | `caddy:2-alpine` | TLS termination on 443, HTTP→HTTPS redirect on 80, reverse proxy to the app |
| `pdf-intake-writer` (optional import override) | same `CLIMATE_WIKI_IMAGE` selection as `wiki` | existing PDF intake writer |

Compose owns container and volume names through its project namespace (`-p` or
`COMPOSE_PROJECT_NAME`). `CLIMATE_WIKI_IMAGE` overrides the common app/writer image.
Distinct projects get distinct images and acquisition/runtime volumes by default.
Multiple stacks on one host still need locally selected host ports and nonoverlapping
`CLIMATE_PROXY_NETWORK_PREFIX` values; project names do not isolate those resources.

Set `CLIMATE_REGISTRY_USER_AGENT` in the local env file to advertise this operator's
contact information. Empty or unset uses the generic `ClimateMonitorRegistry/1.0`.
The fetcher reads it at request time, including after host CLI dotenv loading.

Compose forwards `TZ` and `HERMES_TIMEZONE` with `America/New_York` defaults.
`CLIMATE_SCHEDULE` selects the existing `biweekly-et`, `independent-et` or `weekly-utc` profile.
These runtime selections do not change the defined ET anchor (2026-09-14), business
slots, incremental T1 checks, Chat's New York day boundaries, or the deliberate
daily library default. Record and preserve actual server values before upgrading.

## Python runtime ownership

Climate and Hermes have separate dependency environments. Host system Python is
not used to launch Climate jobs, native Hermes sessions, or their package installs.

| Role | Interpreter | Required series |
|---|---|---|
| Host Climate scripts and tests | `<repo>/.venv/bin/python`, linked to the external `<ops-root>/runtimes/climate-py312` environment | 3.12 |
| Host Hermes gateway, native sessions and Dashboard | `<hermes-root>/venv/bin/python` | 3.11 |
| Host operating-system utilities | `/usr/bin/python3` | 3.14 on the audited host |
| Container Climate API and intake writer | `/usr/local/bin/python` | 3.12 |
| Container Hermes CLI and built-in Dashboard | `/opt/hermes-venv/bin/python` | 3.11 |

The 2026-10-17 read-only audit measured host Climate 3.12.13, Hermes 3.11.15,
and system 3.14.4. The complete `.venv` directory was a link to the external
Climate environment, including the same `site-packages`; different
`sys.executable` or `sys.prefix` spellings through that alias do not indicate
separate dependencies. Inspect the directory link, `pyvenv.cfg`, and resolved
`site-packages`, rather than only resolving the final Python binary.

The audited external Climate environment also had group-writable configuration
and interpreter files. Existing frozen-runtime validation rejects those modes.
Validate the selected executable, its environment configuration and their path
identities before enabling acquisition; a correct version and directory link
alone are not evidence that a managed frozen attempt can start. PR tests use
private interpreter fixtures and do not change the shared host runtime.

At that audit, both running application containers used Python 3.12.15 and also
installed Hermes into that environment. The Dockerfile change isolates Hermes
3.11 in its own venv on a Trixie runtime while retaining Climate 3.12 as the
default. A rebuilt and verified image is required to change running containers;
updating host `.venv` does not change an image or a container interpreter.
Do not prepend the Hermes venv to the whole container's `PATH`: `python`,
`uvicorn`, application tests and health checks must continue using Climate.
The stable `hermes` command resolves to its native 3.11 console script.
The image also checks SQLite 3.43 or newer: older SQLite versions reject the
Registry's JSON checks when read-only API connections disable trusted schemas.

The frozen Hermes acquisition boundary must also preserve these roles. Native
Hermes runs in 3.11; the existing governed candidate-stage and reader code runs
in the pinned Climate 3.12 child with its own frozen dependency closure. Never
add Climate's 3.12 `site-packages` to Hermes' 3.11 import path. Interpreter,
environment and content identities remain bound to the original attempt.

Read back both container interpreters in the exact candidate image before
deployment, for both `wiki` and `pdf-intake-writer` where present:

```bash
docker compose exec -T wiki /usr/local/bin/python -c 'import sys; print(sys.version); print(sys.executable)'
docker compose exec -T wiki /opt/hermes-venv/bin/python -c 'import sys; print(sys.version); print(sys.executable)'
docker compose exec -T wiki /opt/hermes-venv/bin/python -c 'import hermes_cli; print(hermes_cli.__file__)'
```

Version output alone is not a complete runtime check. Verify the frozen native
3.11 session can stage a candidate through the governed 3.12 reader, with the
same source scope, session, result handle and evidence identities. External
host-Dashboard mode continues using its configured socket and host Hermes
environment; it does not start an additional container Dashboard.

## Existing-server portability upgrade

This is the canonical application upgrade recipe. It requires separate deployment
authorization; a PR or offline Compose render does not prove a server was upgraded.
Keep actual env values, ordered Compose paths, project/image/volume bindings, content
sources and deployment receipts outside Git, optionally under ignored
`external/deployment/`. Do not overwrite an existing `.env` from `.env.example`.

1. Read the current checkout/HEAD and actual running containers. Use existing Docker
   access (including `sudo -n docker` where already allowed); no new sudo Python
   permission is assumed. Inspect the current containers' Compose labels
   `com.docker.compose.project`, `com.docker.compose.project.config_files`, and
   `com.docker.compose.project.working_dir`, image IDs and mounts. Record the complete
   ordered file set and actual env-file path. Read only the relevant timezone/schedule
   values from the app and scheduler; never print credentials or an unfiltered env.
   Record Registry schema/mode, approved content identity and current API results.
   The reported `base-wiki-corrected` server override is not in main: inspect the
   actual local file instead of guessing its content or removing base mounts.
2. Stop application writers through the complete current model before backup.
   Retain the previous images, whole external Registry backup and migration receipt,
   queue, active metadata, Wiki/sources cohort, task bindings and all runtime volumes
   (including Chat state, acquisition browser/state/artifacts and Caddy certificates).
   Use the existing Registry migration/backup procedure below. Never use `down -v`,
   delete a volume, or infer a deployed schema from a historical runbook.
3. Preserve the existing Compose project name locally. If upgrading from fixed names,
   use the original model to stop/remove only its service containers after backup;
   the new model creates project-named replacements. Record each existing volume's
   actual name, then explicitly retain it through a local final override. For example,
   with operator-selected names in the local env file:

   ```yaml
   # external/deployment/retained-resources.yml (local, ignored)
   volumes:
     web_listening_runtime:
       external: true
       name: ${RETAINED_ACQUISITION_VOLUME:?record the existing acquisition volume}
     climate_runtime:
       external: true
       name: ${RETAINED_APP_RUNTIME_VOLUME:?record the existing app runtime volume}
   ```

   Retain Caddy volumes the same way if the project name changes. An existing
   acquisition volume may have a legacy name: select that name locally unchanged.
   Do not rename it, copy only selected subdirectories, or expect image copy-up to
   refresh a nonempty browser volume. Keep `CLIMATE_WIKI_IMAGE` set to the retained
   image binding when needed; build the candidate under the selected common app/writer
   tag and retain the old image ID under a distinct rollback tag before rebuilding.
4. Preserve every current override, including local content corrections and optional
   Registry/import, delivery, status and host-Hermes mounts. Confirm the exact resolved
   `/app/wiki`, `/app/sources`, `/app/article_metadata` sources form one approved cohort
   and remain read-only. DB-approved rendering and static flag modes are separate:
   keep the deployed mode and its sources rather than switching modes to make a
   health check pass. If the operator already has direct Docker access, use the
   commands below normally. For operators whose existing permission is only
   `sudo -n docker`, first install this local CLI entrypoint so both the existing
   `safe_compose` preflight and its daemon command use that permitted Docker route.
   Run this from the verified checkout and verify `docker_real` is the
   original absolute Docker executable, never this entrypoint. No sudo Python
   permission is needed. The file stays in ignored local deployment storage:

   ```bash
   docker_real="$(command -v docker)"
   case "$docker_real" in /*) ;; *) printf 'Use the original absolute Docker executable\n' >&2; exit 2 ;; esac
   sudo -n "$docker_real" compose version
   mkdir -p external/deployment/docker-cli
   printf '#!/bin/sh\nexec sudo -n "%s" "$@"\n' "$docker_real" > external/deployment/docker-cli/docker
   chmod 700 external/deployment/docker-cli/docker
   sudo_docker_path="$PWD/external/deployment/docker-cli:$PATH"
   ```

   Normal Compose `config` needs no daemon; the entrypoint is necessary for this
   operator's recreate operation and ensures the helper uses the same route for
   its model validation. Scope that PATH to the upgrade commands below; keep the
   original caller PATH for the information-check wrapper's unprivileged Compose
   env query and interpolation. Use the standard ordered configuration for every command:

   The information-check wrapper resolves a relative `CLIMATE_WIKI_ENV_FILE` from
   the original caller directory. Relative `COMPOSE_FILE` members resolve from the
   reviewed checkout; use absolute paths for every override outside it. Preserve
   all absolute paths and their order from the actual `config_files` inventory.
   If Compose omits the Registry bind's `create_host_path` field, `safe_compose`
   checks that CLI's serialization with a tiny daemon-free config query. The full
   deployment model and all mount checks still apply; unknown results stop recreate.

   ```bash
   cd /path/to/verified/checkout
   # Set actual absolute paths and project from the local deployment receipt.
   : "${CLIMATE_WIKI_ENV_FILE:?set the existing env file}"
   : "${COMPOSE_PROJECT_NAME:?set the existing project name}"
   # The env file's COMPOSE_FILE must include the full ordered list and local override.
   compose=(--project-directory "$PWD" --env-file "$CLIMATE_WIKI_ENV_FILE" -p "$COMPOSE_PROJECT_NAME")
   docker compose "${compose[@]}" config --quiet
   PATH="${sudo_docker_path:-$PATH}" .venv/bin/python -m scripts.safe_compose "${compose[@]}" config --quiet
   # Review resolved mounts/images/volumes locally; config can contain secrets.
   # Pass the public reviewed commit explicitly; sudo may strip shell env values.
   PATH="${sudo_docker_path:-$PATH}" .venv/bin/python -m scripts.safe_compose "${compose[@]}" build \
     --build-arg "CLIMATE_REPOSITORY_COMMIT_SHA=$(git rev-parse --verify HEAD)" wiki
   PATH="${sudo_docker_path:-$PATH}" .venv/bin/python -m scripts.safe_compose "${compose[@]}" up -d --no-build --force-recreate wiki caddy
   PATH="${sudo_docker_path:-$PATH}" docker compose "${compose[@]}" ps
   ```

   Recreate the writer after the app content gates pass below, if deployed. Preserve
   the same complete selection when elevation is needed; sudo can remove exported
   Compose variables, so pass the env file/project explicitly. Recreate services to
   apply env/mount/image changes; a restart keeps the previous configuration.
5. Verify actual running image IDs, project, mounts, timezones/schedule and volume
   names against the receipt. Verify `/api/health`, sanitized `/api/config`, Registry
   status/schema, approved article/Wiki identities and a cited Chat result against
   the same approved cohort. HTTP 200 alone does not prove content. Once these gates
   pass, recreate the configured writer with the same selection using
   `PATH="${sudo_docker_path:-$PATH}" .venv/bin/python -m scripts.safe_compose "${compose[@]}" up -d --no-build --force-recreate pdf-intake-writer`,
   then run the information-check `--preflight` with the original caller PATH and the same env/project/file selection;
   preserve the existing stdin credential transport. Keep saved staging bound to
   its original prompt/commit; old unbound v1 staging must finish on its original
   revision or be prepared fresh, never rehashed/relabelled as v2. Keep scheduled writers
   disabled until the documented gates and required separately authorized operations
   pass. Store the verified revision/results and rollback pair locally.

The commands later in this document illustrate individual features. On an existing
server always add its complete configured Compose selection; a partial example is
not permission to remove other deployed overrides.

`wiki/`, `sources/`, and `article_metadata/` are bind-mounted read-only into the
app container. A host-side report ingest is visible after `POST /api/reload`;
article annotations are read per Registry request. Neither content-only change
requires an image rebuild.

Chat allows five completed questions per public client IP per New York calendar
day. Its SQLite database at `/app/output/chat-access.sqlite3` uses the existing
`climate_runtime` volume; retain it across restarts. The Chat tokens tab in the
authenticated console creates labelled tokens, displays each secret once, and
revokes access. Tokens and browser Chat sessions are stored as SHA-256 verifiers
of random secrets. A token grants Chat access only; direct API clients can send
it as `Authorization: Bearer <token>`.

Run exactly one Uvicorn process against this database, as the declared stack
does. It reserves slots atomically, charges only completed responses, and clears
abandoned in-flight reservations when that process initializes after a restart.
Do not add Uvicorn workers or replicas sharing this store without replacing that
startup recovery with process-aware reservation ownership. Day boundaries and
the next reset use `America/New_York`, including DST transitions.

The dedicated Compose network uses the three-octet
`CLIMATE_PROXY_NETWORK_PREFIX` setting. Caddy takes suffix `.3`, the private app
takes `.2`, and the subnet is `.0/29`. Uvicorn's `FORWARDED_ALLOW_IPS` trusts only
Caddy, whose default reverse proxy replaces untrusted incoming forwarded
headers. Keep app port 8501 unpublished. If the subnet conflicts with a host
network, change the prefix setting; it updates both addresses, the subnet, and
proxy trust together. Never widen proxy trust to `*`.

## Governed acquisition runtime

The application image contains one `web-listening` distribution pinned to
`web_listening_new` revision
`ac2343f89bc7939736d85f049ebe2beac571034a`. The same frozen upstream checkout
is retained at `/opt/web-listening-source` for its browser lifecycle installer
and controlled qualification fixture. The build provisions Playwright 1.62.0
and Chromium 151 revision 1234 at the final in-container path and checks the
upstream lock before completing:

```text
/opt/web-listening-data/browser-runtimes/playwright
```

The project-scoped `web_listening_runtime` volume mounts the whole
Runtime root at `/opt/web-listening-data`. Docker's initial empty-volume copy-up
seeds the locked browser runtime. Never reuse a non-empty HTTP-only volume and
expect a new image to update it. The root also owns lifecycle state, jobs,
artifacts and journals, so it must not be reduced to selected file mounts or
replaced by a host-runtime bind.

Before production use, qualify the adapter inside the exact candidate image and
fresh mounted volume against the upstream-owned controlled fixture:

```bash
docker run --rm --network none --user 0:0 \
  --entrypoint /usr/local/bin/python \
  --mount type=volume,src="$ACQUISITION_VOLUME",dst=/opt/web-listening-data \
  "$CANDIDATE_IMAGE_ID" /app/scripts/qualify_web_listening_playwright.py \
  --authorization-window "$AUTHORIZATION_WINDOW"
```

Set `ACQUISITION_VOLUME` to the actual approved volume from the resolved model;
retain an existing local binding during upgrades. This qualifies the installed runtime only. Every public target still receives
fresh robots/network/scope/budget checks, and exact-20 browser coverage must be
reported from actual attempts. CloakBrowser is absent and remains excluded.
The monitor producer must mount this same volume and set
`CLIMATE_WEB_LISTENING_DATA_DIR=/opt/web-listening-data`; delivery stays on its
existing network-none, no-send path and does not need the acquisition volume.

After qualification, recreate a container with the same image and volume,
reopen `RuntimeService`, and verify lifecycle eligibility plus an existing
artifact identity/hash. A browser-only rollback uses the upstream lifecycle
disable command and then reopens Runtime for HTTP-only operation. Application
rollback restores the retained image and matching external scheduler config
without deleting the Runtime volume or rewriting report/Registry history.

## First run

Initial installation only: the following creates `.env`. Do not run it during
an existing-production update, where configuration and tokens must be preserved.

```bash
cd /path/to/checkout   # the verified production checkout

# SITE_HOST and PUBLIC_HOST have no defaults — compose refuses to start
# without them. CLIMATE_PUBLIC_ORIGIN may be empty while the Dashboard is
# disabled, but set it here so the public-host pair starts in sync. Replace
# the host's own values below: export HOST_PRIVATE_IP and PUBLIC_HOST first.
: "${HOST_PRIVATE_IP:?export this host's private address first}"
: "${PUBLIC_HOST:?export this host's public DNS name first}"
printf 'SITE_HOST=%s\nPUBLIC_HOST=%s\nCLIMATE_PUBLIC_ORIGIN=https://%s\nRELOAD_TOKEN=%s\n' \
  "$HOST_PRIVATE_IP" "$PUBLIC_HOST" "$PUBLIC_HOST" "$(openssl rand -hex 24)" > .env
chmod 600 .env

CLIMATE_REPOSITORY_COMMIT_SHA="$(git rev-parse --verify HEAD)"
sudo CLIMATE_REPOSITORY_COMMIT_SHA="$CLIMATE_REPOSITORY_COMMIT_SHA" docker compose build
sudo docker compose up -d
sudo docker compose ps      # both containers should be Up, app "(healthy)"
```

The build rejects a missing or invalid commit. The validated value is embedded
in the application image as `CLIMATE_REPOSITORY_COMMIT_SHA`, because the image
deliberately contains no `.git` directory. Managed runs freeze that exact value
before acquisition and reuse it for report provenance on resume.

Verify:

```bash
set -a; . ./.env; set +a   # the checks below need PUBLIC_HOST and SITE_HOST
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://$PUBLIC_HOST/  # 301 -> HTTPS
curl -s -o /dev/null -w '%{http_code}\n' https://$PUBLIC_HOST/api/config  # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://$SITE_HOST/api/config   # 200
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://$SITE_HOST/  # 301 -> https
```

## Certificate trust

Caddy automatically obtains and renews a publicly trusted certificate for
`$PUBLIC_HOST`; DNS must resolve to this host and ports 80/443 must
be reachable for issuance and renewal.

The private-IP site uses Caddy's local CA, so clients connecting to the IP show
a trust warning until its root is imported. Export it with:

```bash
sudo docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
```

Then import `caddy-root.crt` into the OS/browser trust store. `curl -k` skips
this only for private-IP scripted checks. Public checks should not use `-k`.

## Gotcha: bare-IP TLS needs `default_sni`

RFC 6066 forbids IP literals in the TLS SNI extension, so a client connecting to
`https://$SITE_HOST` sends **no** SNI. Without a `default_sni` in the global
options block, Caddy cannot match a site block and aborts the handshake with:

```
TLS connect error: error:0A000438:SSL routines::tlsv1 alert internal error
```

The `Caddyfile` sets `default_sni {$SITE_HOST}` to fix this. `SITE_HOST` has
no default — compose refuses to start without it, so it must be set in
`.env` at install time (see First run above). If you change the host IP,
update `SITE_HOST` in `.env`, reuse the exact complete Compose override set
described in the public-host procedure below, and run its `safe_compose`
command with `up -d --no-deps --force-recreate caddy`. Do not run a bare
`docker compose up -d`, which can recreate `wiki` without its deployed
Registry, delivery, and status overrides.

## Changing the public hostname

The public site block reads `{$PUBLIC_HOST}` from `.env` instead of a
hardcoded domain, so switching hostnames never requires a code change or PR.
`PUBLIC_HOST` (bare hostname) belongs to the `caddy` service; `CLIMATE_PUBLIC_ORIGIN`
(full `https://` origin) belongs to the `wiki` service (it builds Hermes
dashboard OAuth callback and WebSocket-Origin checks) — **both must be
updated and both containers must be recreated**, or the hostname will
work for plain HTTP traffic while OAuth/WebSocket still trust the old one:

1. Point DNS for the new hostname at this host.
2. Update `PUBLIC_HOST` and `CLIMATE_PUBLIC_ORIGIN` together in `.env` — they
   must stay in sync (same host, different shape).
3. Recreate **both** services using the exact complete Compose override set
   currently deployed. Omitting an existing override removes its mounts and
   environment. For the full deployment:
   ```bash
   .venv/bin/python -m scripts.safe_compose \
     -f docker-compose.yml \
     -f docker-compose.registry.yml \
     -f docker-compose.delivery.yml \
     -f docker-compose.update-status.yml \
     -f docker-compose.job-status.yml \
     up -d --force-recreate wiki caddy
   ```
   Include `-f docker-compose.host-hermes.yml` before `up` only when that
   deployment uses host Hermes. Omit only overrides not used by that deployment;
   preserve every other deployed override as well.
   `docker restart` is not sufficient here: a restart re-executes the
   existing container with its already-baked-in environment, it does not
   re-read `.env`. Recreating both services with the complete configuration
   picks up each changed variable's *value*. Do not substitute
   a restart for either service in this step.
4. Verify all of the following before considering the switch complete:
   ```bash
   # substitute this host's own names first:
   #   NEW_HOST=<this host's public DNS name>   OLD_HOST=<the previous one>
   # Caddy is serving the new hostname
   curl -s -o /dev/null -w '%{http_code}\n' "https://$NEW_HOST/api/config"   # 200

   # wiki picked up the new CLIMATE_PUBLIC_ORIGIN (not the old one)
   docker compose exec -T wiki printenv CLIMATE_PUBLIC_ORIGIN

   # the old hostname no longer serves this deployment
   curl -sk -o /dev/null -w '%{http_code}\n' "https://$OLD_HOST/" || true
   ```
   `CLIMATE_PUBLIC_ORIGIN` is not exposed via any HTTP response (it only
   gates the Hermes dashboard's WebSocket same-origin check internally in
   `climate_monitor/hermes_dashboard.py`), so checking the container's own
   environment directly is the only way to confirm `wiki` actually picked
   up the change.

A plain `caddy reload` is not reliable here if `.env` or the `Caddyfile` was
just rewritten by an editing tool: some tools replace the file via a new
inode, and Docker's single-file bind mount stays pinned to the old
(now-unlinked) inode. The recreation command in step 3 forces
Docker to re-resolve the mount as part of recreating the container.

## Operations

```bash
sudo docker compose logs -f caddy      # TLS / proxy logs
sudo docker compose logs -f wiki       # app logs
sudo docker compose restart wiki       # restart just the app
sudo docker compose down               # stop everything (volumes persist)
```

Access logs are written as JSON to the `caddy_logs` volume at
`/var/log/caddy/access.log`. Caddy deliberately skips the complete Hermes MCP
OAuth callback path because its query carries short-lived `code` and `state`
credentials; all other site requests remain logged. The application container's
shipped Uvicorn command disables its duplicate request access log, preventing
the same callback URI from being retained by Docker's logging driver. Uvicorn
lifecycle and error logs remain available through `docker compose logs wiki`.
Caddy's separate runtime/error stream remains available through
`docker compose logs caddy`, including request paths and reverse-proxy failure
details, but its encoder removes all query strings from `request.uri` before
stdout/stderr reaches Docker. This prevents an outage-time callback from leaking
credentials at the cost of omitting query parameters from Caddy process-log
diagnostics. Non-callback access-log records are unaffected.

## Upgrade checklist

Run this list for every image or commit upgrade of this stack.
`climate_monitor_update.sh` is a convenience wrapper, not a substitute for these
gates: each item is a stop condition, not a warning. Keep scheduled writers disabled
until every gate below passes.

1. **Pin the target.** Record the target commit and the running image
   (`docker inspect "$(docker compose ps -q wiki)" --format '{{.Image}}'`), and keep the previous
   image tagged for rollback. The scheduler that owns the four slots
   (`monitor`, `email`, `publisher`, `registry` — `SCHEDULE` in
   `scripts/hermes_job.py`) lives on the host, outside this repository, and pins the
   revision and image it will accept; update those pins in the same change
   that starts the new image. What this repository can verify is the slot's own
   preflight, which returns before dispatch: run it with the flags, environment and run
   date the schedule gives that slot (see the slot table in
   [biweekly-et-deployment.md](biweekly-et-deployment.md); `REPORT_DATE` is the Monday
   the run belongs to, and the monitor slot uses the managed path):

   ```bash
   # substitute the Monday this run belongs to, then run one slot:
   export REPORT_DATE="${REPORT_DATE:-$(date -d 'last monday' +%F)}"
   # prints {"status": "preflight_passed", ...}
   .venv/bin/python scripts/hermes_job.py monitor --managed --preflight
   .venv/bin/python scripts/hermes_job.py email --preflight

   ```
   Then the candidate image itself: it has no project `.venv` (dependencies are global
   and the image carries a separate Playwright runtime), so call
   `/usr/local/bin/python` and bypass the entrypoint, which seeds task config and
   creates run directories. This template is schematic -- add the environment and the
   mounts that slot gets, plus the candidate image tag:

   ```text
   docker run --rm --entrypoint /usr/local/bin/python \
     -e REPORT_DATE="$REPORT_DATE" \
     <the environment and mounts that slot gets> \
     <candidate image> scripts/hermes_job.py monitor --managed --preflight
   ```

   The host run checks the deployment state; the container run checks the candidate
   image. Both need the environment and the mounts the schedule provides for that slot,
   which live on the host and not in this repository; without them the preflight fails
   closed with a JSON verdict. Start the new image only after step 2 passes: a schema
   mismatch makes the write side fail closed.
   **Collaborative application source and private runtime inputs.** A group-writable
   checkout is supported only when every group writer is already trusted to edit
   and execute application code. Snapshot collection permits that source group's
   writes only within the application's own source root; ancestors outside it,
   external Hermes/interpreter/reader dependencies, credentials and private
   snapshots retain strict checks. This is not an immutable release boundary. If
   checkout writers must be excluded from execution, run the scheduler and build
   the image from the same verified, privately owned release copy instead.

   Use a trusted test temporary root with non-group-writable ancestors. A shared
   pytest temp ancestor independently fails private socket/token and snapshot
   checks; do not relax those checks to accommodate it. Some dry-run tests require
   `/tmp`, and Caddy subprocess tests require a traversable temporary path. Check
   available space before a full run and report environment failures separately.

   Probe application file and directory modes inside the exact candidate image
   built from the intended source context: Docker COPY can retain group-writable
   file modes even when directories become 0755. Record the commit, image ID and
   observed modes. In both the host execution context and that image, qualify
   `create_snapshot()` and a managed start with private disposable configuration,
   the installed Hermes/reader runtime, no production credentials and no outbound
   inference. Verify the frozen snapshot and binding before a controlled launcher
   accepts the run. This managed-start canary is separate from `--preflight`, which
   does not collect snapshot inputs, and from the API health/import smoke tests.
   Keep the old image and paired scheduler configuration until candidate checks
   and separately authorized deployment pass.

2. **Registry schema — one business database.** Compare the schema the new image
   requires (`climate_registry.acquisition.ACQUISITION_WRITER_SCHEMA_VERSION`)
   with `PRAGMA user_version` of the existing external database selected by
   `CLIMATE_REGISTRY_DB`. Website acquisition, search, PDF intake and T1/T10 all
   write that file. The runtime volume holds queues, task state and artifacts;
   its legacy SQLite file is historical state, not another migration target or
   business writer.

   ```bash
   # In this host CLI process, use the real existing host database path.
   # Container processes use the mounted path to the same physical file.
   : "${CLIMATE_REGISTRY_DB:?set the existing host database path first}"
   CLIMATE_BACKUP_DIR="/path/to/backup"   # outside the source tree

   # read-only: preview the one-time publication migration and staged data
   .venv/bin/python -m climate_registry migrate-publication \
     --database "$CLIMATE_REGISTRY_DB" --backup-dir "$CLIMATE_BACKUP_DIR"

   # migrate/materialize with a backup and the shared database lock
   .venv/bin/python -m climate_registry migrate-publication \
     --database "$CLIMATE_REGISTRY_DB" --backup-dir "$CLIMATE_BACKUP_DIR" --apply
   ```

   Gates around it:
   - writers quiesced (no producer container or slot mid-run); reconcile active
     `-wal`, `-shm` or rollback-journal sidecars before migration, never delete
     them to get past the check;
   - a verified private full-database backup, exact path/role identity and hashes;
   - read the preview before applying it. This entrypoint preserves accepted
     legacy public versions and applies the explicitly approved historical
     supplements; new automated candidates still require their exact review;
   - freeze the original public baseline with this explicit schema22 migration
     before appending any later audit/check/knowledge delta from a retired
     Runtime database. Reconcile that delta as pending candidates with its
     original source hashes/times; do not append it to schema19 and implicitly
     accept it as legacy publication. Keep old task bindings as read-only audit;
     missing or mismatched bindings require a new operation, never rebinding;
   - schema21→22 is a storage-only upgrade: preserve its existing approved and
     pending snapshots, receipts and visibility; it grants no new approvals.
   - after applying, read back `PRAGMA user_version` and
     `PRAGMA integrity_check`, then repeat the command: it must add no legacy
     approvals or manual rows. Existing `plan-update`/`update` remain the report
     history import tools for this same database, not the publication bootstrap.
3. **Inference identity.** A new binding strips the task definition's
   `provider`/`model`, so those fields are not what the run uses; an already-frozen
   binding keeps the `provider`/`model` it recorded, and the acquisition path resolves
   the ambient Hermes identity from its own configuration and credentials. To change
   what a slot runs, change the environment and config the slot inherits, and verify
   the identity recorded in the produced artifact rather than the task definition.
4. **Preflight and canaries.** Before enabling the slots,
   `python -m scripts.preflight_registry --host-dir "$CLIMATE_REGISTRY_HOST_DIR"`
   exits 0 (it rejects relative, missing or in-repository host directories, invalid
   or corrupt databases, failed SQLite checks, and any sidecar). Then confirm public
   `/api/health` and `/api/registry/status` return 200, the checkout is still clean on
   `main`, and no producer container is left behind.
5. **Rollback pair.** Keep the previous image tag and the step-2 snapshots until a
   full cycle completes; the rollback pair is (image tag, whole-database snapshot).
   Restoring a snapshot after newer writes exist discards them, so it needs the
   explicit data-loss decision described in
   [biweekly-et-deployment.md](biweekly-et-deployment.md); never downgrade the schema
   or restore rows selectively to avoid that decision.

The business Registry and runtime state have different roles. Only the business
database is selected by `CLIMATE_REGISTRY_DB` and migrated to the writer schema:

| Database | Host path | In-container path | Writer |
| --- | --- | --- | --- |
| Business Registry | host `CLIMATE_REGISTRY_DB`, an existing file under the external `CLIMATE_REGISTRY_HOST_DIR` mount | `${CLIMATE_REGISTRY_DB:-/registry/article-registry.sqlite3}` in both existing services | Wiki acquisition, PDF intake and T1/T10; public API uses read-only connections |
| Runtime state | existing `climate_runtime` volume | `/app/output` and `/pipeline` | task bindings, queues and artifacts; no separate Registry DB |

Deployment-specific values — host paths, hostnames and credentials — belong to the
host and to the untracked `.env`, not to tracked documentation: new and edited content
refers to them by the environment variable or Compose key that names them, never by
value. Older sections of this document and of
[biweekly-et-deployment.md](biweekly-et-deployment.md) still carry literal host values
written before that rule; replacing them is tracked separately.

## Optional Hermes Dashboard

The Dashboard is disabled by default. This fail-safe keeps an existing Wiki,
retrieval Chat, and management deployment available when it has not yet been
provisioned with a trusted callback origin. In that state authenticated
`/hermes` requests show the documented `Hermes Dashboard unavailable` response.

To opt in, add both settings to `.env` in one operator-reviewed change before
recreating the application service:

```text
# Replace every <...> placeholder below with this host's own value.
HERMES_DASHBOARD_ENABLED=1
CLIMATE_PUBLIC_ORIGIN=https://<host-public-dns>
```

The origin must be the exact browser-facing HTTPS origin with no path,
credentials, query, or fragment. Explicit enablement without a valid origin is
a configuration error and the entrypoint fails closed. To opt out again, set
`HERMES_DASHBOARD_ENABLED=0` (or remove it) and recreate only `wiki`; the
persistent `climate_runtime` volume and stored Dashboard sessions remain intact.

The base Compose deployment continues to set
`HERMES_HOME=/app/output/hermes`, exactly as it did before this Dashboard was
added. The directory lives in the existing `climate_runtime` volume. No home
migration is required: disabled and enabled operation both keep `/manage` jobs,
profiles, configuration, and session history on that same persistent tree.
Recreating only `wiki` or toggling the Dashboard does not change the selected
Hermes home.

### Optional host-owned Hermes connection

The application can instead proxy a Dashboard owned by the host. This is the
mode that exposes the host Hermes configuration and its configured API, Feishu,
and Discord connections. It is a shared, full-management connection: changes
made by a logged-in website operator affect the host Hermes instance, and the
Gateway shown in the Dashboard is the host Gateway. Enable it only when those
operators should have the same management capability as a host Hermes user.

Keep the host Hermes home private. Do not mount the host Hermes home (`$HERMES_HOME`) or its
configuration into the application container. The only shared directory is a
private relay directory containing:

- `dashboard.sock`, a Unix socket served by the host's native
  `systemd-socket-proxyd` relay to the host Dashboard's loopback listener; and
- `session-token`, the same session token supplied to the host Dashboard as
  `HERMES_DASHBOARD_SESSION_TOKEN`.

The host Dashboard must use its existing host interpreter and `HERMES_HOME`, a
frontend built from that Hermes version with `/hermes/` as its base, and
`CLIMATE_PUBLIC_ORIGIN` as the trusted callback origin. Versions 0.20.0 and
0.20.5 have explicit callback-adapter support. The image defaults to its pinned
0.20.5; a 0.20.0 host launcher must set
`HERMES_DASHBOARD_EXPECTED_VERSION=0.20.0` so the adapter verifies the installed
host package before binding. `HERMES_DASHBOARD_PORT=19119` selects the host
loopback listener. Set `HERMES_WEB_DIST` to the exact 0.20.0 frontend built with
the `/hermes/` base. Only the native Unix-socket relay is mounted into the
container.

Set the host relay directory and trusted origin in `.env`. Retain every Compose
override already used by the production `wiki` service; omitting one removes
that feature's environment and mount when the container is recreated. For the
current full deployment, append the host override after the Registry, delivery,
weekly-status, and scheduler-status overrides:

```text
# Replace every <...> placeholder below with this host's own value.
HERMES_DASHBOARD_RELAY_DIR=<host-relay-dir>
CLIMATE_PUBLIC_ORIGIN=https://<host-public-dns>
```

```bash
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml \
  -f docker-compose.registry.yml \
  -f docker-compose.delivery.yml \
  -f docker-compose.update-status.yml \
  -f docker-compose.job-status.yml \
  -f docker-compose.host-hermes.yml \
  up -d --build --no-deps wiki

docker compose restart caddy
```

Complete the required tests against the new revision before this command. The
`--build` step makes the recreated service use the image containing the UDS
proxy code. If production does not use one of the four optional data/status
overrides above, omit only that unused file; always preserve the complete set
from the currently deployed service. Restarting Caddy immediately after
recreating `wiki` makes it resolve the new application-container address.

External mode reads the token file for each new HTTP request and WebSocket. A
host Dashboard restart may therefore rotate the token without rebuilding the
application image; existing WebSockets reconnect with the new token. In this
mode the entrypoint does not start the image's pinned Dashboard child and does
not create or modify `/app/output/hermes`. Removing the override returns to the
default isolated, managed runtime and its existing `climate_runtime` state.

## Publishing and deploying weekly content

The Hermes schedule invokes the locked publisher wrapper:

```bash
bash scripts/weekly_wiki_refresh.sh
```

The wrapper writes the successful Publisher attempt to the external weekly-run
ledger while it still holds the Publisher lock. Configure the same explicit
ledger and lock paths used by Registry validation; do not add a second external
flat-record writer:

```bash
export CLIMATE_RUN_LEDGER_DIR=/var/lib/climate-monitor/weekly-run-ledger
export CLIMATE_PUBLISH_LOCK=/tmp/climate-monitor-weekly-publisher.lock
bash scripts/weekly_wiki_refresh.sh
```

This is a publication command, not a deployment command. It validates and
imports reports in a temporary clone of the latest `origin/main`, regenerates
the weekly wiki, runs the full checks, and updates the fixed
`codex/hermes-weekly-monitor` pull request. It never changes the production
checkout, reads `.env`, reloads the API, or restarts a container.

Every newly introduced authoritative report is parsed before it is copied.
Each recognized Pillar item must have exactly one attached explicit HTTP(S)
source-link marker; missing, orphaned, multiple, malformed, or ambiguous link
forms fail closed. The copied bytes must retain the SHA validated by that gate.
Candidate and report source URLs must be ASCII HTTP(S) URIs: producers
IDNA-encode Unicode hostnames and percent-encode Unicode path/query/fragment
data with uppercase triplets and no encoded ASCII unreserved characters. Port
tokens use canonical decimal without leading zeroes. Empty or scheme-default
ports, dot segments, noncanonical IPv4/DNS/IDNA 2008 labels, and noncanonical
bracketed IP-literals fail closed. Raw square brackets are reserved for a
canonical IPv6 or valid IPvFuture authority rather than path, query, or
fragment text. The gate deliberately preserves internal path slashes, path
case, path reserved-encoding, transport, `www`, and non-default-port
distinctions. Query ordering remains distinct, but the inherited query
parse/re-encode treats `%2F` and `/`, `%20` and `+`, and `?flag` and `?flag=`
as equivalent.
The Publisher rejects same-pillar or cross-pillar canonical URL duplicates
and publication-ineligible root/topic
pages. Multiple pending reports share an in-memory history overlay. Existing
reports already in `main` are not revalidated, so a clean no-op remains a
clean no-op.

Legacy reports also reject exact normalized-title duplicates. When a report has
a verified SHA-bound semantic sidecar, the Publisher uses canonical URL identity
and permits distinct URLs with the same title. Current Registry migrations target
v22; supported older read contracts are not silently migrated by publication.

Registry-backed publication uses the same `CLIMATE_REGISTRY_DB` selection.
A host process uses the real host path to the same physical database; the
container uses its mounted path:

```bash
export CLIMATE_REGISTRY_DB=/external/path/article-registry.sqlite3
bash scripts/weekly_wiki_refresh.sh
```

The wrapper passes `--registry-database` only when that value is non-empty. It
does not source `.env`, guess or print the path, or reload the application.
The configured database must satisfy an exact supported schema contract
(including v22) and be an immutable, sidecar-free snapshot
whose report filename/SHA identities exactly match `origin/main`'s `sources/`.
It is opened with SQLite read-only URI and `query_only`; a missing, corrupt,
wrong-schema, contract-broken, or out-of-sync snapshot stops publication before
copy, commit, push, or PR mutation.

This application release does not set the host environment or edit the Hermes
prompt. Server integration remains a separate owner-approved change. The
intended operational order is: read the current Registry while selecting and
publishing candidates, merge/deploy the accepted report, then run the existing
`plan-update`/`update` procedure to atomically advance the Registry. A changed
report title or summary is not treated as proof that an external article body
changed; only separately captured external content supports that conclusion.

After human review and merge, the server deployment process may fast-forward a
clean production checkout to `origin/main` and reload content. Code or
dependency changes require rebuilding only the application container. Those
deployment actions are intentionally separate from weekly generation.

Flow: **Hermes generate → rolling PR → human merge → server deploy**. See
[weekly-cadence.md](weekly-cadence.md).

## Optional read-only Article Registry

The Compose application writer requires an existing external Registry directory.
The optional registry override uses the same selector and mount. A directly launched
static Render process can still rebuild its temporary read API from committed
sources and the approved Git public display snapshot, without a production DB.

For every optional bind override in this section, use
`python -m scripts.safe_compose` for the supported container-creating `up` and
`create` operations. The wrapper rejects `run`, `watch`, `help`, and unknown
subcommands before starting Docker. It preserves the caller's working
directory, environment, and Compose global options and first asks Docker
Compose itself for `--profile "*" config --format json`, with the wildcard
passed as one literal argument. That all-profile model prevents an explicitly
selected profile-hidden `wiki` service from bypassing validation. It validates
every final `/registry`, `/runtime/wiki`, `/pdf-intake-queue`,
`/delivery-output`, `/update-status`, and `/job-status` mount that appears in
that resolved model. Each must be one unique bind from an absolute, existing
ordinary directory and is read-only by default. A service may write the queue
only when it explicitly selects `/pdf-intake-queue`. `/runtime/wiki` may be
writable only on the existing `pdf-intake-writer`. The shared `/registry` parent
directory may be writable on the actual Wiki acquisition service and that writer, only with
a database path inside `/registry`, an external whole-directory bind, and
`create_host_path: false`. API connections remain read-only. The source and every
existing parent are checked
with no-follow metadata; symlinks and Windows reparse points or junctions are
rejected. Errors do not print the source path or environment value.

This wrapper is preflight hardening, not an atomic filesystem guarantee. A
trusted host path can still be replaced in the TOCTOU interval after validation
and before Docker opens it, so operators must prevent hostile same-user changes.
The check runs immediately before the requested Compose process. Every source
YAML also keeps `bind.create_host_path: false` as a second fail-closed layer on
engines that honor it.

Recovery and inspection commands such as `down`, `stop`, `rm`, `ps`, `logs`,
and `config` pass directly to Docker Compose and are not blocked when an
optional source is absent. `config` therefore retains Compose's normal errors
but does not perform the wrapper's filesystem check. An unknown or
unrecognizable subcommand fails closed without starting Docker.

```bash
export CLIMATE_REGISTRY_HOST_DIR=/path/to/registry   # outside the checkout, on the host
# Optional: CLIMATE_REGISTRY_USER_AGENT replaces the crawler's advertised
# contact URL; leave it unset to keep the built-in value.

docker compose -f docker-compose.yml config --quiet
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml -f docker-compose.registry.yml config --quiet
```

### Explicit management PDF imports

`docker-compose.registry-import.yml` enables authenticated PDF intake using the
existing `pdf-intake-writer`. Both existing writers use `CLIMATE_REGISTRY_DB` and
mount the whole external Registry parent read/write, allowing SQLite journals,
shared `<db>.lock` and atomic replacement. Public API connections use `mode=ro`
and `query_only`; the API does not become a business writer.

`climate_runtime` stores queues, task bindings, temporary generations and backups.
It does not contain a separately routed business database. The configured
container filename is selected once by `CLIMATE_REGISTRY_DB`; host CLI operations
use the same file under `CLIMATE_REGISTRY_HOST_DIR` with explicit `--database`.
T1/T10 improve and review pending items. Final automatic checks publish immutable
exact snapshots. Pending updates preserve old published versions. The existing
writer activates approved Wiki generations; no new writer or cron is required.
The writer waits up to `CLIMATE_PDF_RELOAD_TIMEOUT_SECONDS` for the reload
handshake (default 900 seconds, configurable from 1 to 3600). A large approved
corpus may need several minutes while the old generation continues serving.
`public-refresh.json` retains the complete prepared generation before reload;
retries and restarts at the same approved revision validate and reuse its frozen
files. A changed approved revision requires a new snapshot. An activation failure
preserves the old active generation and does not establish a successful refresh.
All intake operations share a process-released transaction lock, so a terminated
writer does not leave an occupied lock that blocks recovery after restart.

#### Receive a locally prepared PDF publication

Generate the approved publication with the normal writer on the local staging
environment. Match the server's container paths and SQLite writer version. Use
the existing approved Registry, previous active generation and application
corpus. Seal the native prepared receipt locally using the exact receiving
application image and the same source and article metadata mounts.
The native refresh binds the complete rendered page list and page checksums
in its projection manifest. The seal command checks those files and exports
the application's complete approved Chat page mapping from the same frozen
Registry. Generate a fresh local preparation for an older generation whose
manifest lacks the native page record.

```bash
python -m scripts.run_pdf_intake_writer --seal-prepared /staging/seal.json
```

Use the paths printed by the seal command. `wiki_artifact` and
`knowledge_artifact` are in the new `/staging/seal.json.artifacts` directory.
The native preparation and `registry_artifact` stay in place on the source.
Send the seal and stage the three final artifacts through the existing
operator access:

- `wiki_artifact` goes to `generations/.incoming-GENERATION`.
- `registry_artifact` goes to `registry-snapshots/.incoming-GENERATION.sqlite3`.
- `knowledge_artifact` goes to `registry-snapshots/.incoming-GENERATION.kb-pages.json`.

Complete the upload before running the writer. The receiving directories must
be controlled by the operator and writer. Pin `SEAL_SHA` from the local command output and
`ACTIVE_SHA` from the target's previous `active.json` via the operator's
trusted session. The receipt or an uploaded checksum by itself does not
authorize adoption.

```bash
python -m scripts.run_pdf_intake_writer --adopt-prepared /staging/seal.json \
  --seal-sha256 "$SEAL_SHA" --expected-active-sha256 "$ACTIVE_SHA"
```

The default validates without publishing. Add `--apply` during coordinated
maintenance with the normal writer stopped. The same writer locks the intake
and Registry, verifies the prepared generation against the installed approved
Registry, renames the three artifacts into place and registers the preparation.
It uses the normal reload and generation confirmation. On first admission,
the application checks the declared Chat artifact and its rendering and corpus
identity. Startup and reload of an already confirmed generation verify the
same frozen artifact and Registry binding, including after an application
release or source update. Its pages load into the existing index. Other queued work
stays queued. The prior receipt is kept verbatim in
`public-refresh-history/`. The same sealed input can resume an interrupted
installation or reload. If the application switched before the writer recorded
its confirmation, the writer verifies the exact installed files and approved
snapshot before clearing any pending record. A failed verification preserves that
record and the previous confirmed generation in the receipt. Successful recovery
keeps the failure receipt in `public-refresh-history/`. If the approved revision
changed, prepare and seal that revision locally. The writer can archive and withdraw a stale pending
pointer only when it matches the exact registered offline preparation and the
expected predecessor is still active or Chat already confirmed that preparation.
The regular writer reports `awaiting_prepared` after this recovery and retains
the prior confirmation outcome and last confirmed generation. Before a PDF batch
is marked ready against an offline generation, the writer verifies the current
installed files or uses verification completed during the same operation. A
failed check preserves the original public confirmation as history and prevents
the batch from being reported ready. Idle writer polling does not rescan the
files. A conflicting pending pointer blocks adoption and remains available for
its owner to recover.
If a recorded offline publication has an invalid or missing active pointer,
the application refuses startup and reports a reload conflict without replacing
the loaded generation. Explicit PDF reprocessing also reports that the current
generation cannot be confirmed. Historical batch records remain available.
After offline adoption, native Web and PDF changes record their complete Wiki page
lists and use the same public refresh receipt. Web items with no supported
publication date keep a null date and empty publication evidence in the manifest. A later intake can report the
current generation ready after checking the exact approved snapshot and Wiki
files. An interrupted native switch can reuse that generation. If approval
advances, the writer can retire a pending record only when it identifies the
exact superseded preparation in its receipt. If approval later returns to
the generation still in service, the writer can follow its receipt
history and recheck that generation's files before marking it ready again.
If approval returns to the same active generation, the writer can use its
original registration from the checksum-verified receipt history. It verifies
the complete installed artifacts against that registration before recording
confirmation. It can follow intervening native and sealed preparations only
while each still links to the exact generation that remained active. A
preparation that fails before registration records its target revision and
the previous receipt checksum, leaving the generation and pending identity
with the operation that registered them. An exact retry of the same seal can perform
the same recovery.
This entry handles the PDF projection with an empty inherited Web intake manifest
and closed rollback-mode SQLite files.

Reserve space for the incoming final artifacts and the app's reload workspace.
The reload still builds its knowledge base under the existing memory limit.
Older generations without a Chat artifact keep their original load path.
Only the real reload confirmation and subsequent public Chat verification
establish a complete sync.

#### PDF author dispatch, status and resume (G9)

The existing `scripts.run_pdf_intake_writer` loop now scans confirmed PDF batches
before and after its ordinary intake tick. It starts short-lived
`climate_registry.pdf_author work` children, with at most four live dispatches.
No model call runs in the API or while holding `intake-writer`. This is a
PDF-specific adapter, not an acquisition kind, another permanent writer, reviewer
launcher or scheduler. Enabling the import compose override alone does **not**
provision a Hermes installation, profile, credentials or compatible reader runtime.
The existing frozen Hermes execution helper must be usable in the writer's actual
environment. Missing runtime/profile/input prerequisites remain technical holds
with a one-minute retry backoff; they never establish author-started.

Only an authenticated, confirmed import grants `pdf_coverage_and_pending_content`
scope. Its queue record retains the real console principal ID, email, confirmation
time and validated preview digest. Preview creates no author handoff. A historical
batch without that authorization remains held until the operator confirms the
same exact PDF through the existing preview/import flow; this appends the missing
authorization without importing duplicate source facts. The first author dispatch
freezes the same external Registry binding used by the intake writer.

There are two independent readiness facts. `bundle_ready` means the saved bundle
digest, embedded original PDF SHA, actual page count/text/regions and coverage
evidence replay from readable original bytes. `source_persisted` additionally
requires the actual Registry original bytes and real occurrence mappings. An
`imported` flag alone is insufficient. Coverage can run at the first readiness
point. Source-dependent T1/G7 work uses only actual persisted targets, G4-confirmed
canonical links and the existing exact-occurrence coverage handoff. Missing links,
complete bodies or unsupported scope remain item-level `held` with a next owner;
independent ready items continue. A new PDF is a new source artifact, not evidence
of a new canonical article or a substantive content change.

Authenticated API I/O:

| Request | Result |
| --- | --- |
| `POST /api/manage/pdf-intake/import` with the existing confirmed preview binding | Durable batch and authorization; `queued` is not author-started |
| `GET /api/manage/pdf-intake/batches/{batch_id}` (or the batch list) | Separate intake milestones and `author` readiness, current/historical handoffs, held reasons, dispatch PID/start identity, validated Hermes sessions/actors and next owner |
| `POST /api/manage/pdf-intake/batches/{batch_id}/author/resume` | `resume_requested`, batch ID and `next_owner=existing_intake_writer`; records the requesting principal, then the existing loop reconciles before retrying |

The existing `/retry` route retries intake/projection failures; author resume is
separate. Neither response claims that a model has started. Runtime handoffs live
under `<queue>/<batch>/author/<handoff_id>/`. `handoff_id` is a local immutable
binding digest, **not** a fabricated Hermes task ID. `dispatch.json` identifies the
real child process by PID, Linux start ticks and boot ID. `runtime.json` names the
actual frozen Hermes snapshot/source/profile. `calls/*/` retains exact requests,
dispatch intents, raw stdout/stderr, process starts, failures and validated
receipts with the actual quiet-mode session ID and observed provider/model.
`state.json` retains heartbeat, real T1 `check_run_id`, output digest and next
owner. `output.json` is a pending author result, never an approval receipt.
Status reads revalidate task/bundle/source/prompt and saved session/output proof.
Only validated session/actor and readable exact output establish `author_started`;
queued/imported, a PID, a packet or a locally assigned handoff ID cannot do so.
The profile reference means the existing helper's frozen default configuration;
the adapter does not invent a named Hermes profile or substitute ambient settings.

The following implemented CLI reads or resumes an **existing** exact handoff; it
does not require copying files or manually starting an agent after confirmation:

```bash
python -m climate_registry.pdf_author status --task /external/queue/BATCH/author/HANDOFF
python -m climate_registry.pdf_author resume --task /external/queue/BATCH/author/HANDOFF
```

`status` returns the frozen binding plus checked state, dispatch and actual
session receipts. `resume` rechecks the same claim/runtime/output and returns the
current state; it can attach to existing progress rather than dispatching again.
The absolute directory must already exist and match the stored queue/batch binding.
`work` is the existing writer's internal child entrypoint, not a separate service.

Dispatch claims are inherited by both the short-lived worker and its real Hermes
child. A lost creation response therefore cannot authorize another concurrent
author. On restart the adapter first checks the claim, exact process identity and
saved output. A completed response with a lost callback is parsed and bound again,
and a T1 run committed before its callback is recovered from its frozen author
binding in the Registry. An intent without a living claim or valid result is
retained as a failed attempt; the next retry first validates the runtime and keeps
the failed attempt's lineage. Existing Hermes auth rules still apply: a hard kill
during an unsealed OAuth/auth mutation requires a new valid frozen runtime, and
the adapter reports that technical block rather than bypassing the seal or
blindly repeating the request. No automatic credential repair is supplied here.

A temporary inference interruption leaves the real T1 run resumable, without
inserting a terminal source-check attempt. Its run ID and completed counters are
retained even on the worker's exception path. A `partial`/failed T1 result is an
author `held` state, never author completion. Resume continues an unfinished
frozen run; an actually terminal failed run uses the existing T1 retry contract,
with a new real check-run ID and the old run retained in its predecessor lineage.
Already committed attempts and valid saved model responses are reused.

Coverage judgments append through the existing intake writer and leave the
submitted bundle unchanged. Model output cannot nominate its own coverage author:
the adapter attaches the verified actual provider/model and native session ID to
each persisted coverage revision. The separate handoff ID only locates its bound
request and receipt. Source/content version, prompt, code or scope changes
create a successor handoff with explicit lineage.
Coverage successors freeze the existing Registry reader's current coverage ledger,
its actual coverage IDs and read time, including every retained revision and
`previous_revision_id`; they do not start again from the uploaded preview's empty
review chain. The existing writer still rejects an append if another writer
advanced that chain after the task read it. The old result remains held, and a
linked successor rereads the actual ledger before another author attempt. The
submitted bundle remains byte-for-byte unchanged.
Across batches, coverage predecessors require the same real document SHA;
content predecessors may additionally follow an already confirmed canonical
Article/meeting in the same Registry. These references retain old batch,
document, occurrence and content versions without merging source facts or guessing
identity from URLs. Early published observations
retain both the actual published and latest candidate SHA at the same read time;
they are observations, not approval baselines. G7 still rereads its distinct
content-comparison and approval-inheritance baselines before staging. Manual date overrides and
published-read times do not enter the dispatch key; pure date operations do not
restart PDF authors. Existing G7 generation/staging rechecks content comparison
and approval inheritance baselines and preserves applicable manual instructions.
Its output remains a candidate for G10; author completion neither launches an
independent reviewer nor approves, publishes or activates Chat. Full production
author-to-display execution remains a G12b verification step; local fixtures,
task creation and packet files do not prove it.

#### Single Registry publication migration

Before enabling any writer on schema 19, rehearse and run the one-time migration:

```bash
python -m climate_registry migrate-publication --database /external/copied-registry.sqlite3 --backup-dir /external/backups
python -m climate_registry migrate-publication --database /external/copied-registry.sqlite3 --backup-dir /external/backups --apply
```

The default is dry-run. Apply holds the shared lock, creates an exact backup,
accepts the existing published baseline with an explicit legacy basis, materializes
only flagged approved manual rows and applies owner-approved historical supplement
snapshots without inventing a native Agent PASS. Repeating apply reports zero new
legacy/manual changes. Original content and knowledge timestamps remain unchanged.
New automated changes still require real native review evidence.

Historical T1 runs without a frozen `registry_database` remain audit records.
Start a new check with the existing `scripts/check_information.py` command and
the current `--database`/`--backup-dir`; omit `--resume`, `--retry` and
`--scheduled`. Existing frozen runs may continue only with their original database.

A started PDF task without a database binding cannot be rebound, including an
interrupted first import whose status still says `processing` or `failed` with
`imported=false`. Only a never-started queued task may select the current database.
Quiesce the
existing intake API/writer and preserve a backup of its old queue. Configure both
existing processes with the same new, empty `CLIMATE_PDF_INTAKE_QUEUE_DIR`, keeping
`CLIMATE_REGISTRY_DB` on the selected business
database, then submit the original PDF as a new task. Reuploading into the old
queue can return the same hash-based batch and does not reset its binding. Keep
the old queue for read-only audit; do not edit its status or review files.
Historical Web activation requests without `source_registry_database` also remain
read-only audit, even when their frozen snapshot uses an older schema. Keep their
queue and start a new acquisition task against the selected Registry; do not
resume the old activation or add a guessed binding to its request.
For the existing Compose import stack, select a new empty host queue directory
with `CLIMATE_PDF_QUEUE_HOST_DIR`; both existing containers keep their
`CLIMATE_PDF_INTAKE_QUEUE_DIR=/pdf-intake-queue` mount path.

```bash
python -m climate_registry set-visibility --database /external/registry.sqlite3 --kind article --id ARTICLE_ID --is-visible false
python -m climate_registry export-public-snapshot --database /external/registry.sqlite3 --output /checkout/wiki/public-registry.json
```

The export contains approved public DTOs/Wiki only. Commit no SQLite database,
private candidate, review transcript, credential or raw debug metadata. Render
imports this Git snapshot through its existing temporary Registry startup path;
production continues reading the external live database.

Create `CLIMATE_PDF_QUEUE_HOST_DIR` and `CLIMATE_RUNTIME_WIKI_HOST_DIR` as empty
directories outside the checkout before starting Compose. Keep `RELOAD_TOKEN`
configured because the writer calls the site over the private Compose network.

```bash
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml \
  -f docker-compose.registry.yml \
  -f docker-compose.registry-import.yml \
  up -d --build wiki pdf-intake-writer

docker compose restart caddy
```

Restart Caddy immediately after recreating `wiki` so it resolves the new
application-container address.

The management page shows the durable `imported`, `indexed`, and `chat_ready`
states. A failed indexing or reload step leaves the imported Registry row and
queued bundle intact; use **Retry processing** without uploading the PDF again.
Schema 21 reads one approved Registry projection for API, Wiki and Chat. Pending
items report `pending_review`, and a successful reload alone is not publication.
The old Runtime/Public manifest merging rules are compatibility for schema 20
and earlier. Current consumers do not use an old Runtime snapshot to republish
hidden or pending data.

Back up the one external business database, queue, active metadata and referenced
snapshots before enabling current schema 22. Run the migration above and retain its
receipt. Historical task database paths remain audit records; a mismatched
configured database blocks resume. Preserve queued evidence and immutable source
archives. This repository change installs no jobs and does not deploy code.

Before enabling it, prepare `article-registry.sqlite3` outside the checkout.
It must be a complete main database satisfying an exact supported schema contract
(v3–v22), with no dependency on WAL, SHM,
or rollback-journal sidecars. Perform the publisher/copyright review first and
set articles without public full-text rights to `metadata_only` in the offline
candidate database. The deterministic preflight rejects relative, missing, or
in-repository directories, invalid schemas, corrupt databases, failed SQLite
checks, and any sidecar without creating or changing a database:

```bash
.venv/bin/python -m scripts.preflight_registry --host-dir "$CLIMATE_REGISTRY_HOST_DIR"

find "$CLIMATE_REGISTRY_HOST_DIR" -maxdepth 1 -type f \
  \( -name '*-wal' -o -name '*-shm' -o -name '*-journal' \) -print
chmod 0750 "$CLIMATE_REGISTRY_HOST_DIR"
chmod 0640 "$CLIMATE_REGISTRY_HOST_DIR/article-registry.sqlite3"
```

Expected results are the actual supported snapshot version (3–22;
new migrated databases use 21), `ok` from both checks, no rows from
`foreign_key_check`, and no sidecar files. Keep the host directory and file
owner-writable by the approved standalone update/capture operator; align the
group/read bits with the container's read identity and do not make them public.
The application writers share the external directory and database lock. The
API uses fresh short-lived SQLite `mode=ro` connections with `query_only` and never migrates, repairs, or writes the
Registry.

Before building, retain the currently deployed app image under a unique rollback
tag. Then deploy or roll forward the app container. Recreating `wiki` can change
its Docker IP while a running Caddy process still holds the previous resolved
upstream address, so restart Caddy immediately afterwards. This reloads the
existing Caddy configuration and certificates; scheduled jobs do not change:

```bash
ROLLBACK_TAG="climate-monitor-wiki:pre-registry-$(date -u +%Y%m%dT%H%M%SZ)"
: "${CLIMATE_WIKI_IMAGE:?set the selected app/writer image tag from the resolved model}"
docker image tag "$CLIMATE_WIKI_IMAGE" "$ROLLBACK_TAG"

.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml -f docker-compose.registry.yml \
  up -d --build --no-deps wiki

docker compose restart caddy

set -a; . ./.env; set +a   # PUBLIC_HOST comes from the untracked .env
curl --fail-with-body -sS https://$PUBLIC_HOST/api/health

curl --fail-with-body -sS https://$PUBLIC_HOST/api/registry/status \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data.get("available") is True; print(data)'
```

Status contract:

| Condition | HTTP | Safe reason |
|---|---:|---|
| Valid exact schema v3–v22, including an empty Registry | 200 | `available: true` and actual version |
| No Registry configured | 503 | `not_configured` |
| Missing, unreadable, or corrupt main database | 503 | `database_unavailable` |
| Path inside the checkout or not absolute | 503 | `invalid_location` |
| Wrong/incomplete schema or invalid relationships | 503 | `invalid_schema` |

Responses never contain host paths, SQL, or exception text. `/api/health`, the
home page, and offline Chat remain available when Registry status is 503.

Rollback is app-only only when the saved image supports the database's actual
schema. After a schema migration, an incompatible image requires the image and
whole-database backup pair described above; decide how to preserve any new writes
before restoring that pair. Do not downgrade the schema or selectively repair rows.
For a compatible image, retag the saved image as the Compose image and recreate
only `wiki`; omit the Registry override if the rollback version predates this
wiring:

```bash
: "${CLIMATE_WIKI_IMAGE:?set the selected app/writer image tag from the resolved model}"
docker image tag "$ROLLBACK_TAG" "$CLIMATE_WIKI_IMAGE"
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml -f docker-compose.registry.yml \
  up -d --no-build --no-deps --force-recreate wiki
docker compose restart caddy
# For a pre-Registry image, use only: docker compose up -d --no-build --no-deps --force-recreate wiki
```

For this compatible app-only rollback, do not delete or modify the external database. This
wiring adds no Hermes job and does not schedule `update` or `capture-enrich`;
those remain explicit, separately reviewed server operations.

## Optional read-only delivery artifacts

Historical Reports can consume an operator-managed delivery artifact tree with
the independent `docker-compose.delivery.yml` override. Set the host path
explicitly. The command below checks the resolved Compose configuration; a
later container-creating wrapper invocation also performs the filesystem
preflight before Docker can create a missing directory:

```bash
export CLIMATE_DELIVERY_ARTIFACTS_HOST_DIR=/external/climate-delivery-output

.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml \
  -f docker-compose.registry.yml \
  -f docker-compose.delivery.yml \
  config --quiet
```

The web container sees only the artifact output at `/delivery-output`, mounted
read-only. Do not mount the delivery config, recipient list, SMTP environment,
or email state. Omit this override to disable the feature; the app continues to
start and Historical Reports keeps its Markdown fallback. Enabling the mount
does not run delivery, backfill, email, reload, deployment, or any scheduled job.

Roll forward or back by recreating only the application container with the same
set of approved overrides. For a rollback image that predates artifact support,
omit `docker-compose.delivery.yml`; never delete or rewrite the external
artifact tree as part of application rollback.

For local verification, `.venv/bin/python scripts/test_registry_container.py` builds the real
Dockerfile without a source checkout mount and exercises unconfigured, empty,
seeded, missing, corrupt, wrong-schema, read-only, and offline-chat cases.
`.venv/bin/python scripts/test_registry_browser.py` runs deterministic Archive UI states
in a real local Chrome/Chromium. The browser smoke intentionally avoids a
general frontend project: it needs the optional `playwright==1.62.1` Python
package installed into that environment and `SYSTEM_CHROME` when Chrome is not
in a documented default path.

## Optional read-only weekly run status

The weekly run ledger and `/api/update-status` are independent of the Article
Registry. They require a separate external directory and optional Compose
override:

```bash
export CLIMATE_UPDATE_STATUS_HOST_DIR=/external/weekly-run-ledger
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml \
  -f docker-compose.update-status.yml \
  config --quiet
```

Add `-f docker-compose.registry.yml` when the separately configured Article
Registry is enabled; neither override depends on the other.

The override mounts the parent directory read-only at `/update-status` with
implicit host-path creation disabled. The app reads fresh immutable JSON files
only; it does not update the ledger. See
[`update-status.md`](update-status.md) for the attempt contract, permissions,
failure reasons, resource limits, writer verification, and app-only rollback.

Enabling this override does not create or change a Monitor, Email, Registry
updater, or Registry capture job. The repo-owned Publisher wrapper is the sole
supported Publisher ledger producer. The legacy repair is complete; any older
external flat-record step must remain disabled so it cannot append
a newer identity-less success. This phase does not change Caddy, Fail2Ban, the
firewall, or any scheduled workflow.

## Optional sanitized scheduler status

`/api/job-status` is a separate read-only projection of scheduler liveness. It
does not read the Hermes database and does not replace `/api/update-status`.
Enable its independent directory mount with:

```bash
export CLIMATE_JOB_STATUS_HOST_DIR=/external/sanitized-job-status
.venv/bin/python -m scripts.safe_compose \
  -f docker-compose.yml \
  -f docker-compose.job-status.yml \
  config --quiet
```

The override mounts the external parent at `/job-status` read-only with host
path creation disabled. It composes independently with the Registry and update
status overrides. See [`job-status.md`](job-status.md) for the strict snapshot
contract, API responses, atomic replacement procedure, and security boundary.

This application phase creates no exporter, systemd timer, Hermes job, or
snapshot. App-only deployment or rollback rebuilds/recreates only Wiki and then
restarts Caddy so it resolves the recreated app container; it does not alter the
existing scheduler jobs. It also does not create or verify the 10:30
Weekly Registry Sync job, which remains a separate production-completion gate.

## Future weekly Registry sync

The application now contains a supported exact-date Registry candidate
transaction and a tested 10:30 operations runner, but no scheduler entry is
created or enabled by this repository. See
[`weekly-registry-automation.md`](weekly-registry-automation.md) for the DB/JSON
precedence decision, explicit paths, dry-run, exit codes, exact backup/restore
boundary, API verification, and the disabled Hermes job draft. Deployment must
retain the 09:00 Email/PDF responsibility and its four existing recipients
unchanged; the Registry runner never sends mail.

## Historical ledger-contract rollout (August 2026)

Stages A–D retain the August rollout and exact-date repair evidence. The old
baseline `cf19da8`, capture counts and deployment expectations are historical,
not current pending work or instructions to replay against production. Do not
reapply the completed repair. For a new cutover use the reviewed current commits,
actual server inventory and gates in [PIPELINE_REFERENCE.md](../PIPELINE_REFERENCE.md).

### Stage A — deploy validated fallback coverage

1. Confirm the production checkout is clean, fetch `origin`, and fast-forward
   only to the human-approved merge commit containing Registry schema v6 and
   validated fallback coverage.
2. Rebuild/recreate only the app with the already approved Registry, delivery,
   update-status, and job-status overrides. This application-deployment substep
   restarts Caddy after recreating the app container and does not alter any
   Hermes job.
3. Verify `/api/health`, `/api/config`, Registry status, Article Detail DB-first
   and JSON-fallback behavior, and Historical Report detail/PDF responses for
   `2026-07-27`, `2026-08-03`, `2026-08-10`, and `2026-08-17`.
4. Before the next 10:00 run and under separate scheduler-change authorization,
   inspect its Hermes command, deploy the repo wrapper as the sole Publisher
   recorder, and remove or disable any external flat ledger assembler. Do not
   create or enable the 10:30 job in this stage.
5. From the verified production checkout, bind the runbook paths to that exact
   checkout and the configured Publisher lock; do not copy a path from an older
   host example:

   ```bash
   CLIMATE_REPO="$(pwd -P)"
   CLIMATE_SOURCE_DIR="$CLIMATE_REPO/sources"
   CLIMATE_PUBLISH_LOCK="${CLIMATE_PUBLISH_LOCK:-/tmp/climate-monitor-weekly-publisher.lock}"
   export CLIMATE_PUBLISH_LOCK
   test -d "$CLIMATE_SOURCE_DIR" && test -f "$CLIMATE_PUBLISH_LOCK"
   ```

### Stage B — completed legacy-ledger validation (historical evidence)

The exact repair has already been applied and validates. Do not repeat it as a
deployment step. Retain the following command and SHA only as the audit recipe
for checking the completed overlay and untouched original attempt/claim.

Run the repair without `--apply`; dry-run is the default:

```bash
.venv/bin/python scripts/repair_publisher_ledger.py \
  --date 2026-08-17 \
  --ledger-dir /var/lib/climate-monitor/weekly-run-ledger \
  --source-dir "$CLIMATE_SOURCE_DIR" \
  --registry-database /var/lib/climate-registry/article-registry.sqlite3 \
  --artifact-root /var/lib/climate-delivery/output \
  --lock-file "$CLIMATE_PUBLISH_LOCK"
```

The expected status is now `already_valid`. Source raw bytes, the Registry report row, the exact artifact
directory, and the manifest report identity must all resolve to:

```text
ed19d7b8c8fbe99a5f66b333b5e2d5fbee63c3f41cf927d79d812888fc333972
```

Dry-run must create no repair overlay, backup, temporary file, or lock. The
pre-existing configured Publisher lock file must remain byte-for-byte unchanged;
the command must not read delivery configuration/state or modify any input.

### Stage C — completed repair invariants (do not reapply)

The raw-hash-bound overlay under `.attempt-repairs` has already been created and
validated without changing the original attempt or private claim. The steps
below describe retained audit/rollback evidence, not pending production work.

Retained evidence records the ledger tree hash, Registry DB hash, artifact
inventory, delivery state, and checkout status from before and after the repair.
It proves that only one raw-hash-bound overlay was added and that the legacy
attempt and private identity hard link were unchanged. Validation must return
`already_valid` without another write.

Rollback is correspondingly narrow: under separate audited authorization,
remove only that exact repair overlay and revalidate the untouched legacy
attempt/claim. Do not edit the attempt, source, Registry DB, artifact, or
delivery state to roll back this projection.

### Stage D — validate weekly-sync

Run `python -m climate_registry weekly-sync` for exact date `2026-08-17` with
the explicit source, Registry, artifact, backup, standard DB-lock, and Publisher
ledger paths documented in
[`weekly-registry-automation.md`](weekly-registry-automation.md). Dry-run must
pass identity preflight. The two prior controlled candidates each observed 21
capture successes and four deterministic publisher-wall 403 failures, then
stopped before promotion with the live DB unchanged. With validated fallback
deployed, expect 21 captured / 4 failed / 4 validated fallback / 0 unresolved
and atomic promotion, or a safe no-op (exit `6`) if those exact resolutions are
already current. Verify DB hashes, fetch/resolution audit rows, API provenance,
Historical Report/PDF views, and absence of email or delivery-state access.

### Current scheduling gate

After the current full-chain gates pass, use the existing
`scripts/hermes_job_registry.sh` wrapper with the explicit environment described
in [PIPELINE_REFERENCE.md](../PIPELINE_REFERENCE.md#hermes-job-wrappers-ac-1310).
The target is **10:30 ET every other Monday**, anchored to September 14, 2026.
Use [the ET runbook](biweekly-et-deployment.md). Read back the timezone, command and paths;
do not change the global timezone or preserve an obsolete job merely by its ID.
Stage the replacement disabled, then switch the unique schedule under the owner's
cutover authorization after validation. Observe a normal Monday cycle before
claiming production completion.


### Verified public facts, original PDF summaries, and the normal T10 inventory

Schema 23 adds only the append-only `pdf_intake_summary_adoptions` receipt table.
Run the existing `migrate-publication` dry run and `--apply` against the canonical
external Registry, retaining its full backup. Migration does not turn legacy
approval into factual verification. Public readers now require effective,
source-bound verification inside the exact visible published candidate. A newer
pending or failed check does not erase an older verified published version.
Approved sibling report/page references may remain as metadata only; their
unchecked text, dates and venues are private. PDF downloads remain independent.
Retained `manual-website-verification.v1` meeting evidence is accepted only with
its exact source/run bindings and independent review receipt. It exposes the
reviewed identity/date and explicitly confirmed fields; other PDF descriptions,
organizers and relevance text remain private. Missing years stay unknown unless
the same reviewed title supplies the year. Historical failed webpage access is
preserved even when the independent review used a source index. Native article
summaries come from the actual checked fields; unverified generated enrichment
and native dates cannot ride on a verified linked PDF observation.

Schema 24 adds rebuildable display projections inside that same physical
Registry database. Schema 25 adds append-only typed date observations for PDF
articles. Date backfills use the existing `backfill_article_dates.py` importer;
reviewed activity dates are projected to Dates and excluded from Articles,
while page update and revision dates remain separate from publication dates.

The existing T10 entrypoint emits the complete private verification inventory on
acquisition `peek`, `submit` and `activate`, including when `peek` has no review
to wake:

```bash
python scripts/review_pipeline.py peek --kind acquisition --root /external/runs --database /external/registry.sqlite3
```

The JSON response contains `verification_report.json_path` and
`verification_report.human_report_path`. Full JSON and a English human-readable
Markdown table live under `ROOT/registry-review/verification-reports/`; its
`latest.json` points to the newest pair. An unchanged complete inventory reuses
the same verified artifacts; changes to any version, source outcome or adoption
produce a new pair. They list current/latest/published
versions, actual public roles, source URLs and PDF pages, checks and English
reason codes with English explanations, real review dispositions, retained good
older versions, and source failures with zero candidates. Report generation is
read-only with respect to the Registry and does not claim a native Hermes review
ran or grant PASS. Terminal failed checks remain reviewable but do not publish
facts.

An owner can separately adopt the **exact stored original PDF Executive Summary**.
This accepts no replacement prose and is not independent fact verification:

```bash
python -m climate_registry adopt-pdf-summary --database /external/registry.sqlite3 \
  --document-sha256 DOCUMENT_SHA --expected-summary-sha256 EXACT_TEXT_SHA \
  --actor ACTUAL_OWNER --reason 'Actual owner authorization to copy original text' \
  --backup-dir /external/backups
# Inspect the dry run, then repeat the same command with --apply.
```

Each applied adoption takes the existing full backup, records the actual receipt,
and binds both document and exact UTF-8 summary hashes. Do not normalize whitespace
or fabricate adoption receipts in a copied database. Public report page 1 and Wiki
show the exact original text, followed by the note **Adopted from the original PDF**,
attributed to its source PDF; later
pages omit the summary. Unadopted or mismatched text stays hidden.

Rebuild `wiki/public-registry.json` and derived Wiki pages through the existing
Registry export/sync flow after the policy change, then again after actual canonical
adoptions. Old or missing policy-marked artifacts fail closed. Render consumes the
new export; it never treats arbitrary committed Markdown as newly verified facts.
Use separate render and activation processes and the existing publication/reload
gates; do not run another production responder to prepare the content.
