# software-factory

## Database watch (PyPrompt)

The [database-watch skill](.agents/skills/database-watch/SKILL.md) watches one
existing SQLite file at a time. It checks read-only once per second and sends a
change notification, without row data, to the assistant that started the watch.
Multiple commits between polls can produce one notification.

Run these commands separately in the same PyPrompt project runtime:

```python
from software_factory.database_watch import connect, disconnect, status

print(connect("path/to/database.sqlite3"))  # Start watching
# print(status())                          # Check later
# print(disconnect())                      # Stop and close the connection
```

The watch is not a background service: it only runs while the PyPrompt runtime
is active. Disconnect and reconnect if the database file is replaced.
