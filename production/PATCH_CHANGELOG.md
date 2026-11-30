# Consolidated patch changelog

- Reconciles the active 12-task protocol with the actual folder assets: four supplied staged tasks plus eight rubric-backed tasks.
- Changes experiment seeding to use `database_task_records()` from the folder loader, storing each task's asset filename and SHA-256.
- Refuses to rewrite task prompts/rubrics after assignments exist; unassigned draft experiments can be safely synchronized.
- Requires the two study behavioural profiles (high and low extraversion) and exactly 12 rubric-backed task assets before experiment start.
- Keeps local Ollama API-key settings empty; does not modify `.env.production`.
- Removes the explicit pre-deployment API/web stop. Compose performs service recreation after successful image builds.
- Retains existing project name and persistent data volumes.
