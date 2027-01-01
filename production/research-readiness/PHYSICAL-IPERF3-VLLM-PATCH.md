# Research readiness patch v1.2

## Phase 1 — physical network measurement
- HP baseline and profile iPerf3 collection runs synchronously inside verified profile windows.
- Two independent repetitions are recorded for baseline and every applied profile.
- Each repetition contains TCP upload, TCP reverse/download and UDP.
- TCP tests run for 3 seconds; UDP runs for 10 seconds at a fixed 0.25 Mbps offered rate with a recorded 256-byte datagram size.
- Repeat indices, raw batch IDs and per-test timestamps remain separate observations.
- The next profile cannot be applied until the current profile's two batches finish.
- Early-completion and near-deadline batches share the same profile-transition lock, so they cannot overlap a profile apply or reset.

## Phase 2 — participant relay reliability
- Participant samples have session-scoped idempotency IDs.
- ASUS persists each sample to a JSONL spool before transmission.
- Uploads retry up to three times; unacknowledged samples remain pending for later attempts.
- The API uses a unique (session_id, agent_sample_id) constraint, so a timeout after database commit cannot create duplicate sample rows.
- Physical iPerf3 batches are acknowledged only after backend persistence is confirmed.
- ASUS relay socket read/write timeouts are raised to 15 seconds and the HP relay sender timeout to 25 seconds to tolerate fragmented or slow HTTP delivery.
- The agent reports generated, acknowledged, pending and retry-attempt counts, and drains queued samples before completing a session.
- The workbook includes a Participant Sessions worksheet; active sessions are explicitly marked INCOMPLETE_ACTIVE_SESSION_REVIEW_REQUIRED. Participant CSV/XLSX rows carry session status and finalized flags.

## Phase 3 — native vLLM metrics
- The WSL launcher enables vLLM per-request metrics and forced usage chunks.
- The existing API stream parser reads the final usage chunk's native metrics object; application-observed timings remain separate.
- The launcher warns when QOE_VLLM_REVISION is unset. Exact revision pinning remains a deployment step.

## Phase 4 — scientific interpretation
- UDP offered bitrate is fixed and recorded; receiver loss remains an observed result, not a direct copy of configured random loss.
- Reverse TCP data travels ASUS-to-HP; its ACKs travel HP-to-ASUS and can be affected by HP egress shaping.
- Transition-overlap and unknown profile attribution are not stable measurements.
- No Linux qdisc values are fabricated for the Windows physical Ethernet path.

## Phases 5–8
The existing repository contains the research export normalizer, dynamic profile event capture, canonical participant network export schema, data-validation worksheet and model configuration/image provenance checks. This patch adds the sample idempotency field to both participant CSV and workbook exports, plus regression checks. The final physical acceptance run still requires the two laptops and WSL inference process.

## Safety
No secrets, consent controls, session duration, existing DB rows, database volumes, running services, or experiment topology are changed by this source patch. The Alembic migration adds one nullable sample identifier column and one unique constraint; it does not delete or rewrite existing data.
