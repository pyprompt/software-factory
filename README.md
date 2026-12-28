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

Starting planning gives the conversation and the card a shared fantasy name.
The name stays with the card through retries and development; the idea text is
not changed. An untitled legacy card still shows its idea heading.

Accepting a plan saves the exact accepted snapshot and moves the card to
**Ready**. It does not start development or approve a commit. Tap **Building**
to start one attempt. The planning assistant coordinates in the same conversation
and delegates implementation to a native helper. The planner relays questions
and revision feedback; answer product questions in the planning conversation.
Later **Building** taps reopen the coordinator without sending another message.
Look for the conversation with the same name as the card, or use
**Development Conversation** in the build details. If a legacy plan has no
accessible planning chat, the app links and reuses a coordinator conversation.

**Review** becomes available only after the current helper reports and the
coordinator confirms the helper has finished editing. Review the report, file
list and Git diff before choosing **Accept & Commit** on the card or in Review.
It makes one local commit of exactly the reviewed Git tree; it does not push or
merge. **Request Changes** sends feedback to the same coordinator instead. A
verified commit removes the card from the active list, but retains the plan,
conversation, build record and commit ID. Use a new idea for a later plan revision.

Only one development build or review may use the project checkout at a time.
Start on a local branch with an existing commit, a clean index and working tree
(including non-ignored untracked files), and no merge, rebase or other Git
operation in progress. Do not edit, stage, switch branches, or run Git writes in
that checkout during development or review. Those changes could invalidate the
review, or be included in the proposed commit if made before review capture.

On iPhone and iPad, the app holds an in-memory lease while a development
operation is running. It is shared across Factory windows for the same database
and does not open or create `factory.sqlite-operations`. SQLite writes to
`factory.sqlite` still use short transactions. On Mac and other platforms, the
app keeps the existing nonblocking SQLite lease in `factory.sqlite-operations`
to prevent overlapping operations across processes.

The busy lease is separate from the saved checkout reservation. Fully quitting
PyPrompt on iPhone or iPad clears the lease, not the checkout reservation, and
does not prove that a helper stopped. The app leaves edits intact and does not
resend turns on launch. If helper exit
is unverified, open **Building** and ask the coordinator to verify or stop that
helper. **Resume Build** and **Abandon Build** stay blocked until it confirms
that the helper has stopped. If the helper cannot be verified, the card and
checkout reservation remain in place. If approval detects new changes, it will
not commit; resume to create a fresh review. For a blocked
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
