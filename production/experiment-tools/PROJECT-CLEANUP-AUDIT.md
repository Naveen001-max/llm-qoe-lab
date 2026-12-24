# LLM-QoE-Lab project file audit

Audit basis: the uploaded `llm-qoe-lab` ZIP, its embedded Git index, the production Dockerfiles/Compose configuration, and source references found inside the archive. This is a conservative audit: no existing project file is deleted by the session-manager installer.

## Keep — active project components

- `production/app/` — FastAPI backend and lifecycle routes.
- `production/web/` — active frontend source, build files and public participant-agent download.
- `production/gateway/` — part of the existing Compose deployment.
- `production/migrations/` — database schema migrations.
- `production/participant_agent/` — canonical ASUS Windows participant agent.
- `production/study_assets/`, `production/inference/`, `production/protocol/`, `production/calibration/`, `production/observability/`, `production/tests/` — retain; these contain experiment assets, inference support, calibration, observability and validation material.
- `production/experiment-tools/` — new project-local Windows controller, profiles, launchers and operational documentation.
- `production/docker-compose.yml`, `production/requirements.txt`, Dockerfiles, `production/web/package.json` and `production/web/package-lock.json`.
- `production/web/public/participant-agent/participant-network-agent.zip` — this is the download artifact referenced by the active frontend.
- `production/test-reports/` — retain as research/validation evidence unless you deliberately archive old reports.

## Safe to remove locally after the application build is confirmed

- `production/web/node_modules/` — generated npm dependencies. The uploaded archive contained approximately 6,473 entries / 88.4 MiB here. It is not source code and is ignored by Git. Docker/npm can recreate it from `package.json` and the lockfile.
- Python `__pycache__/` and `*.pyc` files — generated caches.
- Old local diagnostic outputs such as `production/baseline_tcp.json`, `production/profile2_tcp.json`, `production/profile2_udp.json`, and `production/compose-inspect.txt` — useful during debugging, but not required to run the application. These are ignored by the updated `production/.gitignore`.

Do not delete `production/web/package-lock.json`; it should be retained and committed for reproducible frontend builds. The patch corrects the ignore rule that previously excluded it.

## Keep locally, but do not publish to GitHub

- `production/.env.production`, `production/.env.qa`, and any `.env.*` backups — local credentials/configuration.
- `C:\ProgramData\LLM-QoE-Windows-Controller\controller.env` — contains the controller bearer token; it stays outside the repository.
- Database `.dump` files and local database backups.
- `production/backup-softperfect-*`, `production/backup_response_profiles_*`, `production/patch-backup-*`, `production/qoe_patch_backup_*`, and other local patch snapshots.
- `production/app/*.bak*`, `production/app/*.pre-*`, `production/participant_agent/*.bak*`, `production/web/src/*.bak*`, and similar one-off rollback copies.

The updated `production/.gitignore` excludes these local snapshots. Existing tracked historical snapshots are not deleted by this patch; restore them to their committed versions before a full `git add -A` if their only changes are local line-ending changes.

## Legacy/duplicate candidates — archive first, do not delete yet

The following paths were not referenced by the active Docker build or frontend source during this audit:

- `production/payload/`
- `production/src/App.tsx`
- `production/public/participant-agent/` — duplicate of the active download artifact under `production/web/public/participant-agent/`.
- Root `production-pre-*` snapshots and `.qoe-repair-backup-*`.
- Historical `.bak` and `.pre-*` source copies.

These are candidates for a later cleanup commit after a successful end-to-end run and after preserving an offline archive. Some are already tracked by Git, so removing them would create a large deletion commit. They are deliberately retained now.

## Git hygiene findings

- The uploaded repository's `origin` points to `https://github.com/Naveen001-max/llm-qoe-lab.git`, on branch `main`.
- The uploaded working tree had 175 modified tracked paths and 19 untracked paths at the time of inspection. Some changes appear to be Windows line-ending changes; others are substantive. Review the staged diff before committing.
- `.env.production`, `.env.qa`, the database dump and `node_modules` were not tracked in the embedded Git index, and no Git history entries for the checked production environment files or dump were found.
- Do not upload `.git` as a normal project folder. Git manages that metadata itself.
