# WP1-WP6 integrated implementation

## WP1 — Network-emulation laboratory

The local Compose topology creates a Linux gateway network namespace with separate frontend and inference interfaces. The API and web containers share it, so chatbot response and API-to-inference traffic traverse the controlled namespace. `tc/netem`, gateway counters, iPerf3 and packet-capture tools are provided. Local mode shapes egress on both application-facing legs; configured one-way delay is cumulative across the frontend and inference legs. This virtual setup is a local emulator, not proof of a physical two-NIC gateway.

## WP2 — LLM/SLM inference

Inference is provided by the API providers configured in `.env.production`; the application does not deploy or download local model weights. The experiment freeze endpoint records provider/model identity and generation configuration. Provider-managed weights are marked as provider-managed rather than being assigned fabricated immutable revisions.

## WP3 — Instrumented chatbot

The existing React/FastAPI/PostgreSQL/Redis implementation is retained. Trace/request IDs, SSE event timing, client rendering events, JSONL and database events, request telemetry, and workbook exports remain in place. Admin network profiles can be changed during a stream or between turns of an in-progress task. Server TTFT, event-gap ITL estimate, TPOT estimate, admission queue time and E2E duration are captured. ITL/TPOT are explicitly labelled as estimates when provider event boundaries are not true token boundaries.

## WP4 — Experiment and questionnaires

The folder contains 12 tasks: four supplied multi-stage task assets plus eight rubric-backed tasks from the existing protocol. High/low extraversion profiles are retained. Each participant keeps one profile across tasks; task order and LLM/SLM × network conditions are counterbalanced. NASA-TLX raw six-subscale ratings and local P.852-aligned supplemental QoE items are captured. The supplemental QoE items are not represented as a verbatim or certified P.852 instrument.

## WP5 — Calibration and pilot

The network calibration script repeats baseline, moderate, high-delay and constrained network profiles. It records gateway acknowledgements, qdisc counters, ping RTT/loss and iPerf3 throughput. Inference timing metrics are obtained from actual participant API streams, not direct synthetic model requests. Human pilot recruitment must follow institutional approval.

## WP6 — Main study and QoE modelling

The analysis pipeline exports trace-level data, performs descriptive and non-parametric comparisons, participant-grouped cross-validation, mixed-effects modelling when sample-size thresholds are met, and inter-rater checks when at least two scorers rate a trace. The report and data dictionary templates are in `protocol/`.

## What cannot be truthfully completed by source code alone

This patch can build and run the local single-laptop emulator. It cannot certify a separate physical emulator/inference machine, recruit human participants, obtain institutional ethics approval, validate a psychometric instrument, or claim a completed human pilot. Those are external physical/research activities. The app retains participant consent; institutional approval remains necessary before human recruitment/data collection.
