---
name: developing
description: Implement an accepted plan and report unstaged changes for the user's review.
argument-hint: <build_id>
---

# Developing

Implement the accepted plan for the build ID in `/developing <build_id>`. For follow-up feedback in the same conversation, use the same build ID.

1. Run `get_build.py` with `[build_id]` before editing, including on each revision or resume. Confirm the build is `building`, read the saved plan, and retain the current `attempt` number for the report. The saved plan is the accepted snapshot; do not use a later draft in its place.
2. Implement the plan and incorporate any user feedback from the current conversation. Preserve existing work. Do not edit the factory database; use only the skill scripts for build records.
3. Run relevant checks. Report what passed, what failed, and what you did not run (and why). If blocked or interrupted, say what remains incomplete. Do not claim success without evidence.
4. Near the end of the turn, run `report_build.py` with `[build_id, attempt, report_markdown]` using the captured attempt. Pass the whole Markdown report as one argument. Include a summary and verification results. Only the first report from the current attempt is accepted. If the attempt is stale, do not report under a different attempt number.
5. Finish the turn so the app can capture the proposed changes for review. The report does not approve any changes. Leave all edits unstaged. Never stage, commit, push, switch branches, stash, clean, reset, or otherwise discard changes. Only the user can approve the exact review in the app.

From a CLI with `src` on the Python path, `report_build.py` also accepts Markdown on stdin when the Markdown argument is omitted.
