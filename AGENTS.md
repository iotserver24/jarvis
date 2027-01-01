# AGENTS.md — Jarvis alt

**Read `PLAN.md` first. It is the complete, current build spec for this project**
(product definition, verified APIs with gotchas, architecture, file map, current
state, milestones M1–M6, verification rules).

Quick rules for any agent working here:

1. **Treat the existing code as untested.** Only two things are verified:
   TinyASR model load + transcribe, and Piper voice download + synthesis
   (see PLAN.md §7). The LLM path has never run with a real key.
2. **Start at M1 in PLAN.md** — paste the user's real API key into `config.json`
   (placeholder there now), fix the known thread-safety bug in `jarvis/app.py`
   (UI calls from worker threads must go through `root.after`), then run
   `python -m jarvis` end-to-end.
3. **Environment:** Python 3.12 venv at `.venv/` (use `uv`), Fedora GNOME **Wayland**.
   Do not swap the chosen stack (TinyASR / Piper / OpenAI-compatible endpoint)
   without asking the user — they chose these explicitly.
4. **Secrets:** `config.json` holds an API key. Never commit it, print it, or
   send it anywhere. Keep a `config.example.json` instead.
5. **Verify by running** the app and exercising each feature like a user; claim
   nothing works until you triggered it. Keep screenshots to a minimum (≤5).
