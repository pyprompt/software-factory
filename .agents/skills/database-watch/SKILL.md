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
