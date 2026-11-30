# Behavioural profile assets

Place one `.json`, `.md`, `.txt`, or `.py` file per profile in this folder. A profile is a communication-style instruction applied as a system message; it must not change task facts, answer correctness, or task requirements.

Recommended JSON shape:
```json
{
  "id": "high-extroversion",
  "name": "High extroversion",
  "description": "More socially expressive communication style",
  "system_prompt": "Use an outgoing, socially expressive, conversational communication style..."
}
```

For Python, the existing profile format is supported directly:
```python
TRAIT = """You are active, energetic, and talkative."""
STYLE_CUES = [
    "Use an informal, energetic greeting if needed.",
    "Favor present-tense, action verbs and contractions."
]
```
The loader combines `TRAIT` and `STYLE_CUES`. It also accepts literal `PROFILE_ID`, `PROFILE_NAME`, and `SYSTEM_PROMPT` constants. Only literal assignments are parsed; code is never executed. For Markdown, use front matter with `id`, `name`, and optional `description`; the body becomes `system_prompt`.
