# LLM QoE Lab — implementation patch

## Security boundary

- I did not open `.env`, `.env.production`, API-key files, password files, certificates, private keys, database volumes, or credential values.
- None of those files are included in this patch.
- Gateway readiness reports only boolean configuration state and a non-secret reason code. It never returns the gateway URL or credential.
- Keep the existing credentials in your local `.env.production`. Do not send them in chat.
- This is a source patch only. It has not been deployed and does not modify the running containers or database.

## Included user assets

The exact task and behavioural files previously supplied are included:

**Tasks**
- `twin_paradox_task.py` — 7 stages
- `creative_task.py` — 7 stages
- `moral_reasoning_task.py` — 8 stages
- `resource_allocation_task.py` — 8 stages

**Behavioural profiles**
- `high_extraversion.py`
- `low_extraversion.py`

The files are copied unchanged into `production/study_assets/`. Python files are parsed using AST literal evaluation only; they are never imported or executed.

## Implementation

### Folder-based task and profile loading
- The API discovers task files under `production/study_assets/tasks/`.
- It discovers behavioural profiles under `production/study_assets/behavioural_profiles/`.
- JSON, Markdown, TXT, and Python literal-constant files are supported.
- The existing Python task format using `TASK_PROMPT` is supported.
- The existing behavioural profile format using `TRAIT` and `STYLE_CUES` is supported.
- Task file SHA-256 and filename are stored with the task record.
- Profile ID, name, and source hash are stored in each participant assignment.
- Seeded task content is not silently overwritten.

### Fixed-stage task execution
- The application detects numbered `<STAGE n — ...>` sections.
- It sends the shared task rules and only the active stage to the model; future stage content is not included in the active-stage prompt.
- Participants can submit their stage response or request clarification.
- The stage advances only on the explicit continue action.
- The twin-paradox and creative tasks end with their participant-summary stage.
- The moral-reasoning and resource-allocation tasks open the exact final reflection supplied in their task prompt.
- Each staged task gets a persistent session record and transcript in the new `study_task_sessions` table.
- The complete staged transcript is included in the authenticated JSON study export.

### Behavioural assignment
- High- and low-extraversion profiles are balanced across participants.
- A participant keeps the same behavioural profile across all assigned tasks.
- Task order is shuffled per participant.
- Network/model conditions are counterbalanced across task sequence.
- Behavioural instructions are applied separately from task content. Fixed stage questions and task constraints take priority over style cues.

### Participant workflow
- Admin uses one **Start experiment + auto-assign** action.
- That action loads the four task files, activates the experiment, and assigns currently eligible participants.
- A participant who has accepted the current consent is assigned automatically on first opening the task list if no assignment exists.
- The participant app automatically opens the first incomplete assigned task.
- After a task and its questionnaires are completed, the next assigned task opens automatically.
- Repeated loads do not create duplicate assignments.
- A new active experiment pauses the previous active experiment so automatic assignment has one unambiguous target.
- The hard-coded 12-task randomization requirement and mandatory two-model-arm freeze gate are removed from the standard start workflow. The one-step start uses the configured LLM arm.

### Network control and measurements
- Added an admin endpoint to apply a selected network profile during an active participant response stream.
- The profile change is timestamped in the event ledger with the previous profile, new profile, gateway acknowledgement, and before/after gateway status.
- The admin UI polls for the active response stream and exposes **Apply selected profile to active task now**.
- Gateway status distinguishes missing control URL, missing controller credential, and unreachable controller without exposing values.
- Participant telemetry now records same-origin HTTPS RTT probes and application-layer HTTP download goodput probes.
- Browser-reported RTT/downlink are stored separately as supplemental values.
- Linux `tc -s qdisc` counters remain separate gateway-observed byte/packet/drop counters.

Important measurement boundaries:
- HTTP RTT variation is application-level RTT variation, not packet-level jitter.
- HTTP download goodput is application-layer throughput, not guaranteed link capacity.
- qdisc drop counters are not end-to-end packet loss.
- Packet-level jitter and end-to-end packet loss still require packet capture/probe analysis.

### Ethics approval
- The legacy moral-dilemma router that enforced an ethics-approval reference is no longer registered in the application.
- Its admin-panel link is removed.
- Legacy database columns are left untouched to avoid destructive changes. No ethics-approval gate is active in the new workflow.
- Participant consent remains in place.

## Database change

One Alembic migration is included:
- Adds `asset_sha256` and `asset_filename` to `tasks`.
- Creates `study_task_sessions` for stage state and transcript persistence.

The existing API startup runs Alembic upgrades automatically. The migration has not been run against your live database.

## Gateway limitation

The gateway agent uses one shared physical gateway profile, not per-participant network namespaces. Response streams are serialized by the existing Redis lock. Live changes are supported while a participant response stream is active. This patch does not claim per-participant network isolation.

The gateway is an external Ubuntu host agent as documented in `production/gateway/README.md`. The API container must be able to reach it over the configured TLS URL. Actual reachability cannot be verified without using the local runtime configuration, which was deliberately not inspected.

## Validation performed

- Backend Python syntax compilation: passed.
- Migration syntax compilation: passed.
- Asset inventory: 4 tasks and 2 behavioural profiles detected.
- Stage-isolation tests: passed for all four tasks (7, 7, 8, and 8 stages).
- Behavioural profile parsing: passed.
- Frontend TypeScript build (`tsc -b`): passed.
- Full Vite bundle was not completed in this review environment because the uploaded `node_modules` did not include Rollup's Linux optional native package. The Docker build should install the platform-specific dependency from the lockfile.
- No live API, Redis, gateway, database migration, or deployment test was run.

## Apply to the existing deployment

1. Back up the current source and database using your existing backup procedure.
2. Copy the patch files into the matching paths under your existing `production` directory. Do not replace `.env.production`.
3. Review the included four task files and two profile files in `production/study_assets/`.
4. Confirm the external Ubuntu gateway agent is running and reachable from the API container. Keep its URL and credential only in your local environment configuration.
5. Review the patch before rebuilding. When approved, rebuild only the existing API and web services:

```powershell
docker compose --env-file .env.production build api web
docker compose --env-file .env.production up -d --no-deps api web
```

Do not run `docker compose down`; do not create a second deployment.
