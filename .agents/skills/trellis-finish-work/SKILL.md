---
name: trellis-finish-work
description: "Manually archive an accepted Trellis task or record a journal entry when requested."
---

# Finish Trellis Work

Use this entry point when the user requests task archiving or a session journal.

- **Archive an accepted task** by name. Check the acceptance evidence and run `python ./.trellis/scripts/task.py archive <task-name> --no-commit`.
- **Record a session** with `python ./.trellis/scripts/add_session.py --title "<title>" --summary "<summary>" --no-commit`. Include `--commit "<hash>"` when an existing commit is useful to the record.

Report the task or journal path. Use the regular Git workflow if a commit is requested.
