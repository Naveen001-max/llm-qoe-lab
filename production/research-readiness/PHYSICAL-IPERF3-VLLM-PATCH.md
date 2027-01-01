# Physical iPerf3 / vLLM metrics patch

- Profile and baseline iPerf3 collection now runs synchronously in the confirmed profile window, with two separate repetitions per profile.
- Every repetition includes TCP upload, TCP reverse/download and UDP. TCP tests use 3 seconds; UDP uses a fixed 0.25 Mbps offer for 10 seconds.
- Repeat index/total and the raw batch IDs/timestamps are retained in the existing physical-LAN batch schema.
- The API profile-control and ASUS session-arm timeouts are extended to 75 seconds for the bounded baseline/profile measurement sequence.
- A WSL launcher starts the manually hosted Qwen model with vLLM's native per-request metrics and usage chunks enabled.

Interpretation: reverse TCP data is ASUS-to-HP; its ACKs travel HP-to-ASUS and can therefore be affected by HP egress shaping. UDP receiver loss is an observed result, not a direct copy of configured random loss. Transition-overlap/unknown attribution remains excluded from stable-profile evidence.

The patch does not change credentials, consent, session duration, database volumes, model weights, or running services. The launcher warns if no immutable model revision is supplied; pinning the exact current model revision remains a deployment step.
