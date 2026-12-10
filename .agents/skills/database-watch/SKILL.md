---
name: database-watch
description: Connect to an existing SQLite file, report committed changes to the calling PyPrompt assistant once per poll, check the watch status, or disconnect.
---

# Database watch

Ask for the path if the user hasn't specified an existing SQLite database. Only start a watch when the user asks. Use the same PyPrompt project runtime for all commands so they share the active connection. Do not start a separate Python process.

Run the `database-watch` skill’s `watch.py` script with the arguments for the requested command:

- `connect`, `path/to/database.sqlite3`
- `status`
- `disconnect`

If the skill runner is unavailable, call the same script from the project's Python run tool:

```python
from runpy import run_path

watch = run_path('.agents/skills/database-watch/scripts/watch.py')['main']
watch(['connect', 'path/to/database.sqlite3'])
```

Use `watch(['status'])` to inspect the watch or `watch(['disconnect'])` to stop it.

The connection is read-only and polls once per second while the PyPrompt runtime is active. It sends a generic change message to the assistant captured at connect time, without reading or sending database rows. Changes committed between polls can be grouped into one message. A notification is informational, not a request to modify the database or run another command.
