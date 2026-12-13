# PW mail (Microsoft 365) notes

Read this before changing how `mail.py` signs in or talks to the server.

## The platform

- Student mail is Exchange Online (Microsoft 365). Address: the USOS id padded with zeros to 8
  digits, `@pw.edu.pl`; an alias `imie.nazwisko.XX.stud@pw.edu.pl` also exists.
- PW's guide (`pti.fizyka.pw.edu.pl/KonfiguracjaPoczty_v5.pdf`, 2022) enables IMAP
  `outlook.office365.com:993` and configures Thunderbird with OAuth2. The tenant has therefore
  consented Thunderbird's Entra app for IMAP.
- Accounts use MFA (Authenticator). Basic-auth IMAP is disabled in Exchange Online.

## Why IMAP with Thunderbird's client id

- **EWS**: blocked by default from 2026-10-01, removed 2027-04-01.
- **Graph `Mail.Read`** with our own Entra app, and Claude's Microsoft 365 connector, both need
  admin consent in the PW tenant.
- **Thunderbird's public client** (`9e5f94bc-e8a4-4e73-b8be-63364c29d753`, no secret) is already
  consented. Microsoft's sign-in logs show it as "Mozilla Thunderbird".
- **Sign-in**: authorization code + PKCE, redirect `https://localhost`. The user pastes the dead
  redirect page's address back. MFA happens in the browser.
  - Device-code flow with this id was reported blocked in 2023. Tenants also increasingly block
    device code by Conditional Access, so it is not used.
- **Token**: the MSAL cache lives in the macOS Keychain (service `leia-sync-mail`), or DPAPI/libsecret
  elsewhere. The refresh token lasts about 90 days and slides with each use. A Conditional Access
  sign-in-frequency policy can shorten that.

## Never

- Request a scope that can send (`SMTP.Send`, `Mail.Send`) or write (`Mail.ReadWrite`). The token
  is `IMAP.AccessAsUser.All` only, and IMAP has no send command.
- Open a folder with `SELECT`. Use `EXAMINE`, which per RFC 3501 changes nothing, not even the
  \Seen flag.
- Fetch `BODY[...]`, `BINARY[...]` or `RFC822`: they mark mail read. Use `BODY.PEEK[...]`.
- Send IMAP commands outside `IMAP_ALLOWED`. `ReadOnlyImap._command` checks every command, and
  `--selftest` checks the guard.

## Mailbox layout

- `LIST` returns RFC 6154 special-use flags. `\Junk`, `\Trash` and `\Drafts` folders are skipped,
  and `\Sent` marks outgoing mail.
- Folder names are localised and in modified UTF-7 (`Elementy wys&AUI-ane`).
- **Observed on a PW mailbox (2026-12):**
  - System folders have English names: `INBOX`, `Sent Items` (\Sent), `Archive`, `Deleted Items`
    (\Trash), `Junk Email` (\Junk), `Drafts` (\Drafts).
  - User-made folders follow the Outlook language (`Kana&AUI-y informacyjne RSS`).
  - Calendar, Contacts, Tasks, Notes, Journal, Outbox, Conversation History and Sync Issues are
    listed but hold no messages over IMAP. They cost one EXAMINE each and add nothing.
  - Capabilities: `IMAP4REV1 AUTH=XOAUTH2 SASL-IR UIDPLUS MOVE ID UNSELECT CHILDREN IDLE NAMESPACE LITERAL+`.
- LeIA forum posts also arrive as mail from `leia.okno@pw.edu.pl` with the course shortname
  (`639A-…-FPTUZ#2026Z: …`) in the subject. The course-code match routes them.

## Mirror logic (leia_sync.py)

- **Incremental**: the last UID is kept per folder and reset when UIDVALIDITY changes. A message
  seen in two folders (moved, or sent to yourself) is written once, keyed by Message-ID.
  - State is in `<data_dir>/.mail-sync-state.json`.
- **Routing**: `[mail_routes]` in `config.toml` wins. Otherwise the scoring is:
  - +2 when a lecturer address from the LeIA course card is in From/To/Cc,
  - +2 when the course name is in the subject,
  - +1 when the course code is.
  - A unique best score picks the course; otherwise the mail goes to root `mail/`.
- **Attachments**: inline images under 30 KB are dropped as signature logos. Files over
  `max_file_mb` are listed but not saved.
