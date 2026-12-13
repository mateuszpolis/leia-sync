# leia-sync

Read-only mirror of a student's LeIA (PW Moodle) courses and PW Outlook mail.
- `leia_sync.py`: the sync (LeIA, plus mail when `mail_user` is set).
- `mail.py`: read-only mailbox access; also the CLI of the `outlook-mail` skill.

- Run: `uv run leia_sync.py` (`--mail-only` for just mail). Check after any edit: `uv run leia_sync.py --selftest`.
- Before changing how pages are fetched or parsed, read `docs/platform.md`; for mail, `docs/mail.md`.
- All LeIA requests go through `Client._send`; keep it that way. Never weaken `DENY` or add
  non-read methods to `AJAX_READ_ONLY`: a wrong request can start a test or submit work.
- All IMAP commands go through `ReadOnlyImap._command`. Never widen `IMAP_ALLOWED`, never use
  SELECT or a fetch without `.PEEK`, never request a scope that can send or write mail.
- No course ids or names in code: other students use this repo.
- Output goes to `data_dir` from `config.toml`. Only `leia/` and `mail/` folders, the root generated
  files and `.claude/skills/outlook-mail/` are written; `work/` folders are the student's.
- Guidance for agents working with the mirrored data is `templates/CLAUDE.md` and
  `templates/skills/outlook-mail/SKILL.md`, installed into the data folder on each run.
- `config.toml`, state, tokens and reports are gitignored. Never commit credentials, course content or mail.
