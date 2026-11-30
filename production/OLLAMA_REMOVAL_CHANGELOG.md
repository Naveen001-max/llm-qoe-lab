# Ollama removal correction

- Removed the Ollama service and model-initialization service from Compose.
- Removed only the Ollama provider branch and provider allow-list entry; retained the patched vLLM/provider-managed code paths and all non-Ollama WP1-WP6 additions.
- Removed Compose overrides that forced Ollama and blanked hosted-provider/fallback settings. Provider values now come from the existing `.env.production` file, which this correction does not read, copy, print, or modify.
- Removed the Ollama-only model plan and replaced direct-local-runtime calibration with network-only calibration. Inference timing must be sourced from real API participant streams.
- Removed only the Ollama Compose containers and the exact project-owned Ollama data volume if its Compose project label matches. No other containers, images, volumes, databases, or participant records are targeted.
- API and web are started in the existing Compose project after the service dependency is removed. No `compose down`, database reset, or volume pruning is performed.

Important source finding: the supplied pre-correction `app/main.py` contains Groq/Gemini as supported provider names, and `config.py` contains fallback configuration fields, but that supplied `main.py` does not implement a Groq-to-Gemini retry/failover path. This correction restores the provider-managed configuration path; it does not claim to add failover logic that is absent from the supplied backup.
