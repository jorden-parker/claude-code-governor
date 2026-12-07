## Opus Planning & Context/Cost Hygiene
- Use Plan Mode (Opus) for architecture and complex design in one consolidated pass; avoid toggling back and forth between Plan Mode and execution mid-session (each model switch invalidates the prompt cache).
- After approving a written plan, run `/clear` (or "Clear context and auto-accept edits") so Sonnet executes from the plan file with a fresh, small cache instead of re-caching the full planning transcript.
- Prefer `Grep` / `Glob` before `Read`. For files over ~300 lines, pass explicit `offset` and `limit` to `Read`.
- Avoid re-reading unchanged files already in context; use the symbol outline if provided.
- Run targeted single-file or single-test commands first before running the full test suite.
- Do not dump large JSON payloads, lockfiles, or full build logs to stdout.
