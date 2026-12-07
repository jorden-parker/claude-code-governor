## Context & Cost Hygiene
- Prefer `Grep` / `Glob` before `Read`. For files over ~300 lines, pass explicit `offset` and `limit` to `Read`.
- Avoid re-reading unchanged files already in context; use the symbol outline if provided.
- Run targeted single-file or single-test commands first before running the full test suite.
- Do not dump large JSON payloads, lockfiles, or full build logs to stdout.
