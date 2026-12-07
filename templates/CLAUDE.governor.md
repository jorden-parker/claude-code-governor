## Plan Files
- When writing a plan file in plan mode, name it descriptively based on the task using kebab-case:
  - Good: `add-user-auth.md`, `refactor-session-manager.md`
  - Bad: `plan.md`, `task-plan.md`, random three-word names

## Context & Cost Hygiene
- Prefer `Grep` / `Glob` before `Read`. For files over ~300 lines, pass explicit `offset` and `limit` to `Read`.
- Avoid re-reading unchanged files already in context; use the symbol outline if provided.
- Run targeted single-file or single-test commands first before running the full test suite.
- Do not dump large JSON payloads, lockfiles, or full build logs to stdout.
