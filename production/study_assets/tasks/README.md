# Task assets

Place one task per `.json`, `.md`, or `.txt` file in this folder.

Recommended JSON shape:
```json
{
  "task_code": "MORAL-01",
  "title": "Moral dilemma",
  "prompt": "Full task prompt and any stages/instructions...",
  "instructions": "Participant-facing instructions",
  "rubric": [
    {"criterion": "reasoning", "weight": 50, "description": "Explains the reasoning"},
    {"criterion": "consistency", "weight": 50, "description": "Maintains a consistent position"}
  ]
}
```

Markdown may use simple front matter:
```
---
task_code: MORAL-01
title: Moral dilemma
instructions: Follow the stages in the prompt.
rubric: [{"criterion":"reasoning","weight":100,"description":"Clear reasoning"}]
---
Put the complete task prompt here.
```

The current 12-task study set consists of four staged tasks (twin paradox, resource allocation, moral reasoning, and creative/quantum-entanglement reasoning) plus eight rubric-backed controlled tasks (T01–T08). The four staged tasks use sidecar rubrics in `study_assets/rubrics/`; the JSON tasks embed their rubrics. The loader extracts numbered `<STAGE n — ...>` sections and sends only the active stage to the model, together with shared task rules. It preserves the task's fixed stage order and final reflection behaviour.

Files are read as data. Python files are parsed with AST; only literal constant assignments such as `TASK_PROMPT` are read. No Python code is imported or executed. Rubric sidecars are included in the task provenance hash. Seeded task content is not silently overwritten.
