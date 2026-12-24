# KuraDen On-Prem Install / Upgrade / Rollback / Release Packaging

Operator guide for a first-annual-contract-grade on-prem lifecycle. Local-only;
no Docker required, no deploy, no secrets. Pairs with `docs/operations.md`.

## Release bundle checklist

A release bundle (a tagged git revision) must include:

- [ ] Ship `requirements.txt` together with `requirements-qdrant.txt` and the hashed product lock.
      The release check resolves local `-r` and `--requirement` text files relative to the including
      file. Keep includes inside the bundle with no parent traversal. Missing files, cycles, remote
      includes and more than 64 files yield `invalid_include` and exit code 1. Version ranges
      still check presence only. Use the hashed lock for exact installed versions.
- [ ] `webapi/`, `rag_core/`, `eval/`, `scripts/`, `deploy/`, `configs/` sources.
- [ ] Ops scripts: `deploy_smoke.sh`, `backup.sh`, `restore.sh`,
      `limited_beta_preflight.sh`, `monitoring_runner.sh`, `release_check.py`,
      `promote_collection.py`.
- [ ] Docs: operations, security, SSO, monitoring acceptance, runbooks.
- [ ] A recorded git tag (e.g. `prompt0XX-...`) as the release identifier.

## Environment prerequisites

- Linux host, Python venv; outbound network only for the initial dependency
  install (offline-installable wheels recommended for closed networks).
- TLS-terminating reverse proxy in front of `:8000` (never expose `:8000`).
- Persistent storage for `vectorstore/`, `data/`, `runs/`.

## Install

1. Create venv; `pip install -r requirements.txt`.
2. **Dependency-freeze verification:** `python scripts/release_check.py`
   (must print `RELEASE CHECK: OK`; fails on missing pkg or pinned-version
   mismatch).
3. Configure env (auth, tenants, optional SSO, branding) per the onboarding
   checklist. Never commit `.env`.
4. **Smoke:** `scripts/limited_beta_preflight.sh` (exit 0) and, if Docker is
   available and the operator opts in, `scripts/deploy_smoke.sh`.

## Upgrade

1. **Back up first:** `bash scripts/backup.sh --output-dir backups` (verify the
   archive).
2. Check out the new release tag; `pip install -r requirements.txt`.
3. `python scripts/release_check.py` → OK.
4. `scripts/limited_beta_preflight.sh` → exit 0.
5. Restart the service; confirm `/health` 200 and `/metrics` 200.

## Rollback

1. Stop the service.
2. Check out the previous release tag; reinstall pinned deps; `release_check.py`.
3. If data changed, restore from the pre-upgrade backup
   (`bash scripts/restore.sh <archive> --in-place --source-dir .` with the API
   stopped).
4. Restart; re-run preflight + `/health`.

## Notes

- Single-node; no HA. Upgrades require a brief maintenance window.
- For closed networks, mirror the pinned wheels internally; `release_check.py`
  enforces the freeze.

## Dependency, model and index upgrades (2026-11)

- Install from the lock files only: `pip install --require-hashes -r requirements.lock.txt` (and
  `requirements-embedding.lock.txt` for the embedding extras). Regenerate them with `scripts/lock_dependencies.sh`.
- A change of the embedding model, tokenizer, dictionary or an embedding/tokenizer library changes the embedding
  fingerprint: do NOT serve the old vectors. Re-embed into a NEW generation (`switch_generation.py register ...
  --reembedded`, `verify`, `activate`) and keep the previous one for `rollback`.
- `python scripts/release_check.py --fingerprint` compares the running embedding profile with the served generation's
  manifest and fails on a difference or a missing manifest. Run it after every upgrade, before opening to users.
- A chromadb upgrade may migrate the on-disk store irreversibly: take a backup (`scripts/backup.sh`) first and test
  the restore.
- Cadence: review the lock files and run the release check monthly, and after every security advisory.

## Qdrant default and cutover

- A blank VECTOR_BACKEND selects Qdrant for fresh deployments. The single-process development
  default is VECTORSTORE_DIR/qdrant. Use QDRANT_URL for a server and clear QDRANT_PATH, which
  takes priority. An explicit VECTOR_BACKEND=qdrant with neither setting keeps the original
  loopback server endpoint. The default scale benchmark is local and cannot size a server.
- Check the effective configuration, active generation, source directory and volumes before an
  upgrade. An implicit selection refuses known Chroma files in VECTORSTORE_DIR. This check does
  not identify detached volumes or historical stores at other paths. Never edit the original
  volume or let a new target receive live writes during validation.
- Use a separate legacy environment with chromadb and a restored copy of the source. The normal
  and embedding images do not contain this package. Preserve the old image and configuration.
  Use a new target, reconcile all document IDs, vectors, embedding fingerprints, tenant ownership,
  deleted document exclusions and the keyword generation. Counts alone do not establish parity.
- Before accepting writes, check denied access, retrieval, health, and backup recovery on the
  intended target. Roll back to the matching generation, image, configuration and volume as a
  unit. After accepting writes reconcile the new records and deletions before reverting.
  Never send traffic to a blank collection on a configuration error.

## Pre-release checklist additions (2026-11)

- [ ] `AUDIT_QUESTION_MODE=hash` for production and pilot customers (`mask` does not mask Japanese names/addresses).
- [ ] If `CHAT_USE_TENANT_PROFILE=true` is planned: every tenant profile checked first; the shipped product profiles
      set `allow_llm_calls=false` and would make `/chat` answer extractively.
- [ ] Clients and the console poll mail ingestion: `POST /admin/ingestion/mail` with `execute=true` returns 202; they
      poll `GET /admin/ingestion/jobs/{job_id}` until it is no longer `queued`/`running` (`ok`, `issues_found` or `failed`).
- [ ] Mail ingestion runs on a single node when `INGESTION_REGISTRY_BACKEND=postgres` (mail state is node-local).
- [ ] Conversation clients send `source_docs` with saved turns; `CONVERSATION_RETENTION_DAYS` decided for old turns.
- [ ] Legacy untyped rows stamped with `scripts/stamp_legacy_types.py` before promotion (not `PROMOTION_ALLOW_UNTYPED`).

## CI and branch protection (2026-11)

- Protect `main`: pull request required, required status check **`test`** (the CI job), branch up to date, no bypass.
  The job's final step fails when any gated step fails; the step ids, the skip allowlist and the audit-ignore policy
  are in `docs/operations/ci_gates.md`.
- A release is cut only from a commit whose `test` check passed. Ignored pip-audit advisories
  (`security/pip-audit-ignore.txt`) carry an expiry date; an expired entry fails CI and must be re-reviewed before the
  release.
