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

## Developing accepted plans

Accepting a plan replaces its planning card in place with a development card
under the same idea title. It does not start an assistant or approve a commit.
**Ready** opens a read-only copy of the exact accepted plan. Tap **Building** on
the card to start the build and open the conversation once it is saved. Later
**Building** taps reopen the conversation without sending another message.
At **Review**, read the report, file list, and Git diff.
Use **Request Changes** to send feedback in the same conversation, or **Accept
Changes & Commit** to make one local commit of exactly the reviewed Git tree.
The app does not push or merge. Use a new idea card for a later plan revision.

Only one development build or review may use the project checkout at a time.
Start on a local branch with an existing commit, a clean index and working tree
(including non-ignored untracked files), and no merge, rebase or other Git
operation in progress. Do not edit, stage, switch branches, or run Git writes in
that checkout during development or review. Those changes could invalidate the
review, or be included in the proposed commit if made before review capture.

If a build stops, use **Resume Build** after checking the reported error. The
app leaves edits intact and does not resend turns on launch. If approval detects
new changes, it will not commit; resume to create a fresh review. For a blocked
approval, use **Check Commit Outcome** after investigating the error. This
verifies Git history and index state; it never retries a commit. Do not delete
Git locks or change the index until you know no Git operation is active. To
**Abandon Build**, first preserve or manually resolve your changes and return to
the original branch and clean baseline. Abandoning only releases the app's
checkout reservation; it does not reset Git or remove any files.

PyPrompt on iOS uses its bundled Git library rather than a `git` subprocess.
That backend supports standard SHA-1 checkouts with a conventional Git index;
it refuses unsupported repository layouts, commit hooks or required signing
rather than silently bypassing them. Submodules and nested repositories are
not supported in development reviews.
