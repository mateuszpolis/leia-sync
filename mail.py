# /// script
# requires-python = ">=3.11"
# dependencies = ["msal", "msal-extensions", "markdownify"]
# ///
"""Read-only access to a Microsoft 365 (Outlook) mailbox over IMAP. It cannot send, move, delete or mark mail read."""

import argparse
import email
import email.policy
import imaplib
import json
import mimetypes
import re
import sys
import tomllib
import warnings
import webbrowser
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlparse

import msal
import msal_extensions
from markdownify import markdownify

REPO = Path(__file__).resolve().parent
# Thunderbird's public Entra app: tenants that allow Thunderbird (PW does) have already consented it for IMAP.
CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"
AUTHORITY = "https://login.microsoftonline.com/organizations"
# IMAP only. Never add SMTP.Send or Mail.Send: without them the token cannot send mail.
SCOPES = ["https://outlook.office.com/IMAP.AccessAsUser.All"]
REDIRECT = "https://localhost"
IMAP_HOST = "outlook.office365.com"
TOKEN = REPO / ".mail-token"
FLOW = REPO / ".mail-login-flow.json"

# Commands that cannot change the mailbox. Folders are opened with EXAMINE (read-only), never SELECT.
IMAP_ALLOWED = {"CAPABILITY", "AUTHENTICATE", "LIST", "EXAMINE", "UID SEARCH", "UID FETCH", "NOOP", "LOGOUT"}
# Fetching BODY[], BINARY[] or RFC822 marks a message read; BODY.PEEK[] does not.
SEEN_FETCH = re.compile(r"BODY\[|BINARY\[|RFC822(?!\.SIZE)", re.I)
SKIP_FOLDERS = re.compile(r"\\(Junk|Trash|Drafts)\b", re.I)
LIST_LINE = re.compile(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)')
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class Denied(Exception):
    pass


class LoginNeeded(Exception):
    pass


def check(name, args):
    """Raise Denied unless the IMAP command is read-only."""
    cmd = f"UID {str(args[0]).upper()}" if name == "UID" and args else name
    if cmd not in IMAP_ALLOWED:
        raise Denied(cmd)
    if cmd == "UID FETCH" and any(SEEN_FETCH.search(str(a)) for a in args):
        raise Denied(f"fetch that marks mail read: {args}")


class ReadOnlyImap(imaplib.IMAP4_SSL):
    def _command(self, name, *args):
        check(name, args)  # every imaplib command passes through here
        return super()._command(name, *args)


def load_config():
    cfg = tomllib.loads((REPO / "config.toml").read_text())
    if not cfg.get("mail_user"):
        sys.exit("Set mail_user in config.toml (see config.example.toml).")
    return cfg


def _app():
    try:
        if sys.platform == "darwin":  # own Keychain item instead of msal-extensions' shared default
            store = msal_extensions.KeychainPersistence(str(TOKEN), "leia-sync-mail", "token-cache")
        else:
            store = msal_extensions.build_encrypted_persistence(str(TOKEN))
    except Exception as e:
        print(f"warning: no encrypted token store ({e}); using the plain file {TOKEN}", file=sys.stderr)
        TOKEN.touch(mode=0o600)
        store = msal_extensions.FilePersistence(str(TOKEN))
    return msal.PublicClientApplication(CLIENT_ID, authority=AUTHORITY, token_cache=msal_extensions.PersistedTokenCache(store))


def login(cfg, address=None):
    """Browser sign-in (password + Authenticator). Microsoft then redirects to a dead https://localhost page whose address holds the code."""
    app = _app()
    if not address:
        with warnings.catch_warnings():  # form_post needs a local server; the paste-back flow can't use it
            warnings.simplefilter("ignore")
            flow = app.initiate_auth_code_flow(SCOPES, redirect_uri=REDIRECT, login_hint=cfg["mail_user"])
        FLOW.touch(mode=0o600)
        FLOW.write_text(json.dumps(flow))
        print(f"Sign in with your university account in the browser:\n\n{flow['auth_uri']}\n")
        print("It ends on a page that fails to load (https://localhost/...). Copy that page's full address.")
        webbrowser.open(flow["auth_uri"])
        if not sys.stdin.isatty():
            return print(f"Then run: uv run {__file__} login '<address>'")
        try:
            import readline  # noqa: F401  # terminal line input stops at 1024 bytes; the address is longer
        except ImportError:
            pass
        address = input("Address: ")
    if not FLOW.exists():
        sys.exit("Run `login` without an address first.")
    reply = dict(parse_qsl(urlparse(address.strip()).query))
    try:
        r = app.acquire_token_by_auth_code_flow(json.loads(FLOW.read_text()), reply)
    except ValueError as e:  # state mismatch: address cut off, or from an older login attempt
        sys.exit(f"That address is incomplete or from an earlier attempt ({e}). Run `login` again and paste the newest one.")
    FLOW.unlink()
    if "access_token" not in r:
        sys.exit(f"Login failed: {r.get('error')}: {r.get('error_description')}")
    print(f"Signed in as {r.get('id_token_claims', {}).get('preferred_username')}. Mail sync can run unattended now.")


def connect(cfg):
    app = _app()
    accounts = app.get_accounts(username=cfg["mail_user"]) or app.get_accounts()
    r = app.acquire_token_silent(SCOPES, accounts[0]) if accounts else None
    if not r or "access_token" not in r:
        raise LoginNeeded(f"mail sign-in needed: run `uv run {__file__} login`")
    imap = ReadOnlyImap(IMAP_HOST)
    imap.authenticate("XOAUTH2", lambda _: f"user={accounts[0]['username']}\1auth=Bearer {r['access_token']}\1\1".encode())
    return imap


def decode_utf7(name):
    """IMAP modified UTF-7 folder name to text: "Elementy wys&AUI-ane" -> "Elementy wysłane"."""
    return re.sub(r"&([^-]*)-", lambda m: "&" if not m[1] else f"+{m[1].replace(',', '/')}-".encode().decode("utf-7"), name)


def folders(imap, everything=False):
    """(name for commands, readable name, is_sent) per folder. Junk, trash and drafts only with everything=True."""
    out = []
    for line in imap.list()[1]:
        m = isinstance(line, bytes) and LIST_LINE.match(line.decode())
        if m and "\\noselect" not in m["flags"].lower() and (everything or not SKIP_FOLDERS.search(m["flags"])):
            out.append((m["name"], decode_utf7(m["name"].strip('"')), bool(re.search(r"\\Sent\b", m["flags"], re.I))))
    return out


def examine(imap, name):
    """Open a folder read-only; returns its UIDVALIDITY."""
    typ, dat = imap.select(name, readonly=True)
    if typ != "OK":
        raise RuntimeError(f"cannot open folder {name}: {dat}")
    return int(imap.response("UIDVALIDITY")[1][0])


def imap_date(d):
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def uids(imap, *criteria, literal=None):
    """UID SEARCH. A non-ASCII value goes last as a UTF-8 literal: literal=(key, value)."""
    if literal:
        imap.literal = literal[1].encode()
        typ, dat = imap.uid("SEARCH", "CHARSET", "UTF-8", *criteria, literal[0])
    else:
        typ, dat = imap.uid("SEARCH", *(criteria or ["ALL"]))
    return sorted(int(x) for x in dat[0].split()) if typ == "OK" else []


def fetch(imap, uid_list, items):
    """{uid: bytes} of 'UID FETCH <uids> <items>' for one BODY.PEEK[...] item."""
    out = {}
    for i in range(0, len(uid_list), 50):
        dat = imap.uid("FETCH", ",".join(map(str, uid_list[i : i + 50])), items)[1]
        for j, part in enumerate(dat):
            if isinstance(part, tuple):
                # The server may put UID before or after the literal.
                m = re.search(rb"UID (\d+)", part[0]) or re.search(rb"UID (\d+)", dat[j + 1] if j + 1 < len(dat) and isinstance(dat[j + 1], bytes) else b"")
                if m:
                    out[int(m[1])] = part[1]
    return out


def parse(raw):
    return email.message_from_bytes(raw, policy=email.policy.default)


def subject(msg):
    return " ".join(str(msg["Subject"] or "").split()) or "(no subject)"


def addresses(msg, *headers):
    return [a.addr_spec.lower() for h in headers for a in getattr(msg[h], "addresses", ())]


def sent_at(msg):
    try:
        return parsedate_to_datetime(str(msg["Date"])).astimezone()
    except (TypeError, ValueError):
        return datetime.now().astimezone()


def body(msg):
    part = msg.get_body(("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, UnicodeError):  # unknown or wrong charset
        text = part.get_payload(decode=True).decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        text = markdownify(text, heading_style="ATX")
    return re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n")).strip()


def _leaves(part):
    if part.is_multipart() and part.get_content_type() != "message/rfc822" and not part.is_attachment():
        for p in part.iter_parts():
            yield from _leaves(p)
    else:
        yield part


def safe_name(name, taken):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "attachment"
    p = Path(name)
    if len(name) > 120:
        name = p.stem[:100] + p.suffix[:20]
    n = 2
    while name.lower() in taken:
        name, n = f"{p.stem[:100]}-{n}{p.suffix[:20]}", n + 1
    taken.add(name.lower())
    return name


def attachments(msg):
    """(file name, bytes) for each attachment, forwarded messages as .eml."""
    main, out, taken = msg.get_body(("plain", "html")), [], set()
    for p in _leaves(msg):
        ctype = p.get_content_type()
        if p is main or (ctype in ("text/plain", "text/html") and not p.is_attachment() and not p.get_filename()):
            continue
        if ctype == "message/rfc822":
            inner = p.get_payload(0)
            data, name = bytes(inner), p.get_filename() or f"{subject(inner)}.eml"
        else:
            data = p.get_payload(decode=True) or b""
            name = p.get_filename() or f"attachment{mimetypes.guess_extension(ctype) or '.bin'}"
        # ponytail: inline images under 30 KB count as signature logos; inspect cid: references if real images go missing.
        if p.get_content_maintype() == "image" and not p.is_attachment() and len(data) < 30_000:
            continue
        out.append((safe_name(name, taken), data))
    return out


def render(msg, source, files=()):
    """Markdown for one message. files: (name, relative link, or None if it was not saved)."""
    lines = [f"# {subject(msg)}\n", f"Source: {source}\n"]
    lines += [f"- {h}: {msg[h]}" for h in ("From", "To", "Cc") if msg[h]]
    lines.append(f"- Date: {sent_at(msg):%Y-%m-%d %H:%M}")
    if files:
        lines.append("- Attachments: " + ", ".join(f"[{n}]({link})" if link else f"{n} (too large, not saved)" for n, link in files))
    return "\n".join(lines) + "\n\n" + body(msg) + "\n"


def find_folder(imap, name):
    for raw, readable, _ in folders(imap, everything=True):
        if name.lower() in (raw.strip('"').lower(), readable.lower()):
            return raw
    sys.exit(f"No folder {name!r}. Folders: " + ", ".join(r for _, r, _ in folders(imap, everything=True)))


def cmd_search(imap, a):
    criteria, literal = ["SINCE", imap_date(a.since)] if a.since else [], None
    for key, value in (("FROM", a.frm), ("TO", a.to), ("SUBJECT", a.subject), ("TEXT", a.text)):
        if not value:
            continue
        if value.isascii():
            criteria += [key, '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"']
        elif literal:
            sys.exit("Only one search value may contain non-ASCII letters.")
        else:
            literal = (key, value)
    rows = []
    for raw, readable, _ in [(f, f, False) for f in [find_folder(imap, a.folder)]] if a.folder else folders(imap):
        examine(imap, raw)
        found = uids(imap, *criteria, literal=literal)[-a.limit :]
        for uid, head in fetch(imap, found, "(UID BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT)])").items():
            h = parse(head)
            rows.append((sent_at(h), decode_utf7(raw.strip('"')), uid, str(h["From"] or ""), subject(h)))
    for when, folder, uid, sender, subj in sorted(rows, reverse=True)[: a.limit]:
        print(f"{when:%Y-%m-%d %H:%M} | {folder} | {uid} | {sender} | {subj}")


def cmd_show(imap, a):
    raw = find_folder(imap, a.folder)
    examine(imap, raw)
    data = fetch(imap, [a.uid], "(UID BODY.PEEK[])").get(a.uid)
    if not data:
        sys.exit(f"No message with UID {a.uid} in {a.folder}.")
    msg, files = parse(data), []
    for name, content in attachments(msg) if a.attachments else []:
        a.attachments.mkdir(parents=True, exist_ok=True)
        (a.attachments / name).write_bytes(content)
        files.append((name, quote(str(a.attachments / name))))
    print(render(msg, f'Outlook, folder "{a.folder}", UID {a.uid}', files or [(n, None) for n, _ in attachments(msg)]))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("login", help="sign in once in the browser (password + Authenticator)")
    lg.add_argument("address", nargs="?", help="the https://localhost/... address the browser ended on")
    se = sub.add_parser("search", help="find messages on the server, newest first")
    se.add_argument("--folder", help="one folder (default: all but junk, trash and drafts)")
    se.add_argument("--since", type=date.fromisoformat, help="YYYY-MM-DD")
    se.add_argument("--from", dest="frm")
    se.add_argument("--to")
    se.add_argument("--subject")
    se.add_argument("--text", help="anywhere in headers or body")
    se.add_argument("--limit", type=int, default=20)
    sh = sub.add_parser("show", help="print one message as markdown")
    sh.add_argument("folder")
    sh.add_argument("uid", type=int)
    sh.add_argument("--attachments", type=Path, help="save its attachments into this folder")
    sub.add_parser("selftest", help="check the read-only rules and parsing, no network")
    a = ap.parse_args()
    if a.cmd == "selftest":
        return selftest()
    cfg = load_config()
    if a.cmd == "login":
        return login(cfg, a.address)
    try:
        imap = connect(cfg)
    except LoginNeeded as e:
        sys.exit(str(e))
    try:
        (cmd_search if a.cmd == "search" else cmd_show)(imap, a)
    finally:
        imap.logout()


def selftest():
    for bad in (("SELECT", ("INBOX",)), ("STORE", ("1", "+FLAGS", "\\Seen")), ("APPEND", ("INBOX",)), ("EXPUNGE", ()),
                ("COPY", ("1", "x")), ("MOVE", ("1", "x")), ("DELETE", ("x",)), ("CREATE", ("x",)), ("RENAME", ("x", "y")),
                ("SUBSCRIBE", ("x",)), ("CLOSE", ()), ("FETCH", ("1", "(BODY.PEEK[])")), ("UID", ("STORE", "1", "+FLAGS", "\\Seen")),
                ("UID", ("COPY", "1", "x")), ("UID", ("MOVE", "1", "x")), ("UID", ("EXPUNGE", "1")),
                ("UID", ("FETCH", "1", "(BODY[])")), ("UID", ("FETCH", "1", "(RFC822)")), ("UID", ("FETCH", "1", "(BINARY[1])"))):
        try:
            check(*bad)
        except Denied:
            continue
        raise AssertionError(f"allowed: {bad}")
    for ok in (("EXAMINE", ('"Sent Items"',)), ("LIST", ('""', "*")), ("UID", ("SEARCH", "SINCE", "01-Oct-2026")),
               ("UID", ("FETCH", "1:5", "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")), ("UID", ("FETCH", "7", "(UID BODY.PEEK[] RFC822.SIZE)")),
               ("AUTHENTICATE", ("XOAUTH2",)), ("CAPABILITY", ()), ("LOGOUT", ())):
        check(*ok)
    fake = object.__new__(ReadOnlyImap)  # unconnected: a call that got past the guard would fail differently
    fake.state, fake.untagged_responses, fake.literal, fake.utf8_enabled = "SELECTED", {}, None, False
    for call in (lambda: fake.select("INBOX"), lambda: fake.store("1", "+FLAGS", "(\\Seen)"), lambda: fake.uid("STORE", "1", "+FLAGS", "(\\Seen)"),
                 lambda: fake.append("INBOX", None, None, b"x"), lambda: fake.expunge(), lambda: fake.uid("FETCH", "1", "(RFC822)")):
        try:
            call()
        except Denied:
            continue
        raise AssertionError("imaplib call bypassed the guard")
    assert not any("send" in s.lower() for s in SCOPES)
    assert decode_utf7("Elementy wys&AUI-ane") == "Elementy wysłane" and decode_utf7("A &- B") == "A & B"
    assert imap_date(date(2026, 10, 1)) == "01-Oct-2026"

    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = "Wyniki kolokwium – zażółć", "Jan Kowalski <Jan.K@pw.edu.pl>", "student@pw.edu.pl"
    m["Date"] = "Thu, 10 Dec 2026 14:32:00 +0100"
    m.set_content("Dzień dobry,\nwyniki w załączniku.")
    m.add_alternative("<p>Dzień dobry,<br>wyniki w <b>załączniku</b>.</p>", subtype="html")
    m.get_payload()[1].add_related(b"\x89PNG" + b"0" * 100, "image", "png", cid="<logo>", filename="image001.png", disposition="inline")
    m.add_attachment(b"%PDF-1.4 test", maintype="application", subtype="pdf", filename="wyniki ł.pdf")
    fwd = EmailMessage()
    fwd["Subject"] = "Termin"
    fwd.set_content("x")
    m.add_attachment(fwd)
    msg = parse(m.as_bytes())
    assert subject(msg) == "Wyniki kolokwium – zażółć" and addresses(msg, "From", "To") == ["jan.k@pw.edu.pl", "student@pw.edu.pl"]
    assert body(msg) == "Dzień dobry,\nwyniki w załączniku."
    assert [n for n, _ in attachments(msg)] == ["wyniki ł.pdf", "Termin.eml"], attachments(msg)
    assert safe_name("a/b:c.pdf", {"a_b_c.pdf"}) == "a_b_c-2.pdf"
    md = render(msg, "test", [("wyniki ł.pdf", "x/wyniki%20%C5%82.pdf")])
    assert "- Date: 2026-12-10" in md and "[wyniki ł.pdf](x/wyniki%20%C5%82.pdf)" in md
    print("mail selftest ok")


if __name__ == "__main__":
    main()
