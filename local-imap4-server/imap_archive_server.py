#!/usr/bin/env python3
"""
Read-only, multi-account IMAP4rev1 server for local mail repositories
(each: repository.json + repository.db + messages/<shard>/<file>.eml), as produced by
gmail_local_repository_api.py (schema 2) or imap_local_repository.py (schema 1).
Gmail and generic-IMAP repositories can be served side by side, one account each.

  - Accounts        = one [account:LOGIN] section per repository in the .ini; the login
                      name used by the mail client selects the repository, and a session
                      can never see any other account's mail
  - Passwords       = stored salted + hashed (scrypt) in a separate password file,
                      managed with --set-password
  - IMAP UID        = messages.message_id (stable, increasing, 32-bit safe)
  - UIDVALIDITY     = derived from repository.json "created_at" (or set in the .ini)
  - Folders         = the `folders` table (one per imported Gmail label / IMAP folder)
  - Flags           = is_read -> \\Seen, is_starred -> \\Flagged
  - Message bytes   = served exactly as stored; size/SHA-256 checked against the database
  - Database access = opened with PRAGMA query_only=ON (safe alongside a running sync, WAL mode)

All settings live in imap_archive_server.ini next to this script (every option is
documented there). Usage:

    ./imap_archive_server.py                     # run the server
    ./imap_archive_server.py --set-password USER [--password-stdin] # create/change an account's password
    ./imap_archive_server.py --verify            # check every file's size/SHA-256, then exit
    ./imap_archive_server.py --verify --account USER   # ... for one account only
    ./imap_archive_server.py --build-cache [--account USER]   # fill the metadata cache up front
    ./imap_archive_server.py --check-config      # validate the .ini, accounts, TLS, passwords; no server
    ./imap_archive_server.py --check-config --strict --check-bind
    ./imap_archive_server.py -v                  # run with debug logging
    ./imap_archive_server.py --config /path/to/other.ini
"""
import sys

MIN_PYTHON = (3, 11)


def python_too_old(version_info=None, minimum=MIN_PYTHON):
    """A message if this Python is older than `minimum`, else None."""
    v = tuple(version_info if version_info is not None else sys.version_info)[:2]
    if v < tuple(minimum):
        return (f"imap_archive_server needs Python {minimum[0]}.{minimum[1]} or later "
                f"(this is Python {v[0]}.{v[1]}); please upgrade")
    return None


if python_too_old():
    sys.exit(python_too_old())

import argparse
import asyncio
import base64
import binascii
import bisect
import calendar
import codecs
import configparser
import email
import fnmatch
import getpass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import signal
import sqlite3
import shutil
import socket
import ssl
import quopri
import threading
import time
import unicodedata
import zlib
import urllib.parse
from collections import Counter, OrderedDict, deque, namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.header import decode_header, make_header
from email.utils import collapse_rfc2231_value, getaddresses, parsedate_tz

log = logging.getLogger("imapd")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# ============================================================================
# BACKEND: local repository layout (Gmail API importer or generic IMAP importer)
# ============================================================================
@dataclass
class Msg:
    uid: int                 # messages.message_id
    path: str                # absolute path to the .eml file
    size: int                # messages.message_size
    sha256: str              # messages.sha256
    internaldate: datetime
    flags: frozenset = frozenset()
    gm_id: int = 0           # Gmail repositories: messages.gm_id as a number (X-GM-MSGID)
    gm_thr: int = 0          # Gmail repositories: messages.gmail_thread_id as a number (X-GM-THRID)


def _try_date(s):
    if not s:
        return None
    s = str(s).strip()
    try:
        if s.isdigit():
            v = int(s)
            return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc)
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def parse_date(*candidates):
    for c in candidates:
        d = _try_date(c)
        if d:
            return d
    return datetime.fromtimestamp(0, timezone.utc)


# application name in repository.json -> supported schema versions. Both repository types
# share the tables and columns this server reads (folders, folder_messages, messages,
# message_shards); they differ only in the importer-specific message identifier.
SUPPORTED_REPOSITORIES = {
    "gmail-local-repository": {2, 3},
    "imap-local-repository": {1},
}


# Tables and columns the server reads (load(), all_messages(), folders()); --check-config and the
# startup check verify them so that an incompatible repository fails early with a clear message.
REQUIRED_COLUMNS = {
    "folders": {"folder_id", "name"},
    "folder_messages": {"folder_id", "message_id"},
    "messages": {"message_id", "shard_id", "filename", "message_size", "sha256", "internal_date",
                 "imported_at", "is_read", "is_starred"},
    "message_shards": {"shard_id", "directory_name"},
}


# RFC 6154 roles. An account can name the folder for a role with `special_use_<role>` in the .ini;
# otherwise the first folder whose name matches one of these (exactly, ignoring case) is used.
SPECIAL_USE_ROLES = {"all": "\\All", "archive": "\\Archive", "drafts": "\\Drafts",
                     "flagged": "\\Flagged", "junk": "\\Junk", "sent": "\\Sent",
                     "trash": "\\Trash", "important": "\\Important"}
# Gmail repositories: IMAP-style names and the label ids the Gmail API importer stores.
GMAIL_ROLE_NAMES = {
    "all": ["[Gmail]/All Mail"],
    "sent": ["[Gmail]/Sent Mail", "SENT"],
    "drafts": ["[Gmail]/Drafts", "DRAFT"],
    "trash": ["[Gmail]/Trash", "TRASH"],
    "junk": ["[Gmail]/Spam", "SPAM"],
    "flagged": ["[Gmail]/Starred", "STARRED"],
    "important": ["[Gmail]/Important", "IMPORTANT"],
}
# Generic IMAP repositories (Yahoo, Dovecot, Outlook.com, ...): names those servers use.
IMAP_ROLE_NAMES = {
    "sent": ["Sent", "Sent Items", "Sent Messages"],
    "drafts": ["Drafts", "Draft"],
    "trash": ["Trash", "Deleted", "Deleted Items", "Deleted Messages"],
    "junk": ["Junk", "Junk Email", "Spam", "Bulk", "Bulk Mail"],
    "archive": ["Archive"],
}
# Gmail label ids shown in X-GM-LABELS in Gmail's backslash form; UNREAD and CATEGORY_* are left out.
GMAIL_SYSTEM_LABELS = {"INBOX": "\\Inbox", "SENT": "\\Sent", "DRAFT": "\\Draft", "TRASH": "\\Trash",
                       "SPAM": "\\Spam", "STARRED": "\\Starred", "IMPORTANT": "\\Important"}


def hex_to_int(v):
    """Gmail ids are stored as hexadecimal text; IMAP shows them as decimal numbers."""
    try:
        return int(str(v).strip(), 16)
    except (ValueError, TypeError):
        return 0


class ArchiveBackend:
    def __init__(self, repo_dir, uidvalidity="auto", hide=(), special_use=None):
        self.repo_dir = repo_dir
        self.hide = list(hide)
        self.special_use_cfg = dict(special_use or {})
        meta_path = os.path.join(repo_dir, "repository.json")
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            raise SystemExit(f"cannot read {meta_path}: {e}")
        app, version = meta.get("application"), meta.get("schema_version")
        if app not in SUPPORTED_REPOSITORIES:
            raise SystemExit(f"{meta_path}: unrecognised repository application {app!r} "
                             f"(supported: {', '.join(sorted(SUPPORTED_REPOSITORIES))})")
        if version not in SUPPORTED_REPOSITORIES[app]:
            wanted = ", ".join(str(v) for v in sorted(SUPPORTED_REPOSITORIES[app]))
            raise SystemExit(f"{meta_path}: schema_version {version!r} is not supported "
                             f"for {app} (this server reads schema {wanted})")
        self.application = app
        self.meta = None            # a MetaCache when [server] metadata_cache is on
        # Gmail repositories record "mailbox"; IMAP repositories record "username" and "host".
        self.mailbox = meta.get("mailbox") or (
            f"{meta.get('username')} on {meta.get('host')}" if meta.get("username") else None)
        self.db_path = os.path.join(repo_dir, "repository.db")
        self.msg_root = os.path.join(repo_dir, "messages")
        for needed in (self.db_path, self.msg_root):
            if not os.path.exists(needed):
                raise SystemExit(f"repository incomplete, missing {needed}")
        if str(uidvalidity).lower() == "auto":
            created = _try_date(meta.get("created_at"))
            if not created:
                raise SystemExit("repository.json has no usable created_at; "
                                 "set uidvalidity explicitly in the .ini")
            self.uidvalidity = int(created.timestamp())
        else:
            self.uidvalidity = int(uidvalidity)
        self.delimiter = self._detect_delimiter()
        self.gmail_ext = self._detect_gmail_ext()
        self.has_sources = self._has_columns("imap_sources", {"folder_id", "message_id", "server_flags"})
        try:
            self._roles_at_start = self.special_roles(self.folders())
        except sqlite3.Error:
            self._roles_at_start = {}

    def _has_columns(self, table, needed):
        try:
            with closing(self._db()) as db:
                have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            return False
        return needed <= have

    def _detect_delimiter(self):
        """The hierarchy delimiter to report: the one the IMAP importer stored for the folders
        (often '/', sometimes '.'), or '/' for Gmail labels, when none is stored, or when the
        stored values disagree."""
        if self.application == "gmail-local-repository" or not self._has_columns("folders", {"delimiter"}):
            return "/"
        try:
            with closing(self._db()) as db:
                vals = {r[0] for r in db.execute(
                    "SELECT DISTINCT delimiter FROM folders WHERE delimiter IS NOT NULL AND delimiter <> ''")}
        except sqlite3.Error:
            return "/"
        if len(vals) > 1:
            log.warning("%s: the folders use several hierarchy delimiters %s; reporting '/'",
                        self.repo_dir, sorted(vals))
            return "/"
        d = next(iter(vals), "/")
        if len(d) != 1 or d in '"\\' or not d.isprintable():
            log.warning("%s: unusable hierarchy delimiter %r; reporting '/'", self.repo_dir, d)
            return "/"
        return d

    def _detect_gmail_ext(self):
        """Do the Gmail ids, thread ids and label tables that X-GM-* needs exist?"""
        return (self.application == "gmail-local-repository"
                and self._has_columns("messages", {"gm_id", "gmail_thread_id"})
                and self._has_columns("gmail_labels", {"label_id", "name", "label_type"})
                and self._has_columns("gmail_message_labels", {"message_id", "label_id"}))

    # ---- special-use folders ---------------------------------------------------------------
    def special_roles(self, names):
        """{folder name: [attribute, ...]} for the folders that have an RFC 6154 role."""
        out = {}
        defaults = GMAIL_ROLE_NAMES if self.application == "gmail-local-repository" else IMAP_ROLE_NAMES
        by_fold = {}
        for n in sorted(names):
            by_fold.setdefault(n.casefold(), n)
        for role, attr in SPECIAL_USE_ROLES.items():
            chosen = None
            explicit = self.special_use_cfg.get(role)
            if explicit:
                chosen = explicit if explicit in names else None
            else:
                for cand in defaults.get(role, ()):
                    if cand.casefold() in by_fold:
                        chosen = by_fold[cand.casefold()]
                        break
            if chosen:
                out.setdefault(chosen, []).append(attr)
        return out

    def has_special_use(self):
        return bool(self._roles_at_start)

    def _hidden(self, name):
        return any(fnmatch.fnmatchcase(name, pat) for pat in self.hide)

    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.execute("PRAGMA query_only=ON")
        return db

    def missing_columns(self):
        """['table.column', ...] the server needs but the database lacks ('table' if absent)."""
        missing = []
        with closing(self._db()) as db:
            for table, needed in sorted(REQUIRED_COLUMNS.items()):
                have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                if not have:
                    missing.append(table)
                else:
                    missing += [f"{table}.{c}" for c in sorted(needed - have)]
        return missing

    def folders(self):
        with closing(self._db()) as db:
            names = [r[0] for r in db.execute("SELECT name FROM folders ORDER BY name")]
        return [n for n in names if not self._hidden(n)]

    @staticmethod
    def _is_inbox_name(name):
        # ASCII only: str.upper() would also fold characters such as a dotless i into 'I'.
        return name.isascii() and name.lower() == "inbox"

    def _resolve_folder(self, db, name):
        """Map a requested mailbox name to the stored folder name.

        RFC 3501 6.3.1: INBOX is case-insensitive. Some servers (Yahoo, Outlook.com) call the
        folder 'Inbox', and the importer stores it that way. Every other name, and an INBOX that
        exists under exactly the requested spelling, must match exactly. If several spellings of
        INBOX are stored, the first in sort order wins.
        """
        if not self._is_inbox_name(name):
            return name
        stored = sorted(r[0] for r in db.execute("SELECT name FROM folders"))
        if name in stored:
            return name
        for candidate in stored:
            if self._is_inbox_name(candidate):
                return candidate
        return name

    def _find_folder(self, db, folder):
        """(folder_id, stored name) for a requested name; KeyError if it is hidden or unknown."""
        if self._hidden(folder) and not self._is_inbox_name(folder):
            raise KeyError(folder)
        folder = self._resolve_folder(db, folder)
        if self._hidden(folder):
            raise KeyError(folder)
        row = db.execute("SELECT folder_id FROM folders WHERE name=?", (folder,)).fetchone()
        if not row:
            raise KeyError(folder)
        return row[0], folder

    def load(self, folder):
        """Return (uidvalidity, [Msg sorted by uid]). Raise KeyError if no such folder."""
        with closing(self._db()) as db:
            folder_id, folder = self._find_folder(db, folder)
            gm = ", m.gm_id, m.gmail_thread_id" if self.gmail_ext else ""
            rows = db.execute(
                "SELECT m.message_id, s.directory_name, m.filename, m.message_size, m.sha256, "
                "       m.internal_date, m.imported_at, m.is_read, m.is_starred" + gm + " "
                "FROM folder_messages fm "
                "JOIN messages m ON m.message_id = fm.message_id "
                "JOIN message_shards s ON s.shard_id = m.shard_id "
                "WHERE fm.folder_id = ? ORDER BY m.message_id", (folder_id,)).fetchall()
            extra = self._server_flags(db, folder_id) if self.has_sources else {}
        msgs = []
        for row in rows:
            mid, shard, fn, size, sha, idate, imported, read, star = row[:9]
            flags = set(extra.get(mid, ()))
            if read:
                flags.add("\\Seen")
            if star:
                flags.add("\\Flagged")
            kw = dict(gm_id=hex_to_int(row[9]), gm_thr=hex_to_int(row[10])) if self.gmail_ext else {}
            msgs.append(Msg(mid, os.path.join(self.msg_root, shard, fn), size, sha,
                            parse_date(idate, imported), frozenset(flags), **kw))
        return self.uidvalidity, msgs

    @staticmethod
    def _server_flags(db, folder_id):
        """{message_id: {'\\Answered', '\\Draft'}} from the flags the IMAP importer recorded for this
        folder when it imported the message (it never updates them later). \\Deleted, \\Recent
        and keywords are not exposed."""
        want = {"\\answered": "\\Answered", "\\draft": "\\Draft"}
        out = {}
        for mid, flags in db.execute("SELECT message_id, server_flags FROM imap_sources "
                                     "WHERE folder_id = ? AND message_id IS NOT NULL "
                                     "AND server_flags IS NOT NULL", (folder_id,)):
            for tok in re.findall(r"\\[A-Za-z]+", str(flags).lower()):
                if tok in want:
                    out.setdefault(mid, set()).add(want[tok])
        return out

    def status(self, folder):
        """(uidvalidity, messages, uidnext, unseen, size) from SQL, without building Msg objects.
        Raise KeyError if there is no such folder. Agrees with what SELECT reports."""
        with closing(self._db()) as db:
            folder_id, _ = self._find_folder(db, folder)
            n, top, size, unseen = db.execute(
                "SELECT COUNT(*), COALESCE(MAX(m.message_id), 0), COALESCE(SUM(m.message_size), 0), "
                "       COALESCE(SUM(CASE WHEN m.is_read THEN 0 ELSE 1 END), 0) "
                "FROM folder_messages fm "
                "JOIN messages m ON m.message_id = fm.message_id "
                "JOIN message_shards s ON s.shard_id = m.shard_id "
                "WHERE fm.folder_id = ?", (folder_id,)).fetchone()
        return self.uidvalidity, n, (top + 1) if n else 1, unseen, size

    def all_labels(self):
        """{message_id: [X-GM-LABELS token, ...]} for every message (Gmail repositories only): system
        labels as \\Inbox, \\Sent, ...; user labels by name. UNREAD and CATEGORY_* are left out."""
        out = {}
        with closing(self._db()) as db:
            for mid, lid, name, ltype in db.execute(
                    "SELECT ml.message_id, l.label_id, l.name, l.label_type FROM gmail_message_labels ml "
                    "JOIN gmail_labels l ON l.label_id = ml.label_id ORDER BY ml.message_id, l.name"):
                if str(ltype).lower() == "system" or str(lid).upper() in GMAIL_SYSTEM_LABELS:
                    tok = GMAIL_SYSTEM_LABELS.get(str(lid).upper())
                    if tok is None:
                        continue
                    out.setdefault(mid, []).append(tok.encode())
                else:
                    out.setdefault(mid, []).append(q(utf7_encode(str(name))))
        return out

    def iter_messages(self):
        """Every message in the repository as a Msg without flags or dates (ignores
        hide_folders): for --build-cache."""
        with closing(self._db()) as db:
            for r in db.execute(
                    "SELECT m.message_id, s.directory_name, m.filename, m.message_size, m.sha256 "
                    "FROM messages m JOIN message_shards s ON s.shard_id = m.shard_id "
                    "ORDER BY m.message_id"):
                yield Msg(r[0], os.path.join(self.msg_root, r[1], r[2]), r[3], r[4], None)

    def all_messages(self):
        """Every message in the repository (ignores hide_folders; used by --verify).

        Yields (identifier, shard/filename, size, sha256). The identifier is only a label
        for reports: the Gmail ID for Gmail repositories, the SHA-256 for IMAP ones.
        """
        ident = "m.gm_id" if self.application == "gmail-local-repository" else "m.sha256"
        with closing(self._db()) as db:
            yield from db.execute(
                f"SELECT {ident}, s.directory_name || '/' || m.filename, m.message_size, m.sha256 "
                "FROM messages m JOIN message_shards s ON s.shard_id = m.shard_id "
                "ORDER BY m.message_id")


def verify(backend):
    checked = bad = 0
    for ident, rel, size, sha in backend.all_messages():
        checked += 1
        path = os.path.join(backend.msg_root, rel)
        try:
            raw = load_raw(path)
        except OSError as e:
            print(f"MISSING   {ident}  {path}: {e.strerror}")
            bad += 1
            continue
        if len(raw) != size:
            print(f"SIZE      {ident}  {path}: file {len(raw)} != db {size}")
            bad += 1
        elif hashlib.sha256(raw).hexdigest() != sha.lower():
            print(f"SHA256    {ident}  {path}: digest mismatch")
            bad += 1
    print(f"checked {checked} messages, {bad} problem(s)")
    return 1 if bad else 0


# ============================================================================
# Helpers
# ============================================================================
class Err(Exception):
    """A command failed. `tag` (when set) addresses the reply to a command whose line could not
    be fully read; `fatal` means the connection cannot continue in sync and must be closed."""

    def __init__(self, status, text, tag=None, fatal=False):
        self.status, self.text, self.tag, self.fatal = status, text, tag, fatal


# Work that touches disk, SQLite or the MIME parser runs on worker threads (see Session._run) so
# that one client's big FETCH, SEARCH or SELECT cannot stall every other connection. Long jobs
# are cut into slices of about this many seconds, so a client that disconnects (or a server
# that is shutting down) is noticed promptly and memory per slice stays small.
SEARCH_SLICE_SECONDS = 0.05
FETCH_SLICE_SECONDS = 0.05
FETCH_SLICE_BYTES = 1 << 20   # ... or this many bytes of FETCH output, whichever comes first
WORKER_THREADS = 4            # threads for disk/SQLite/MIME work (password hashing has its own)
MAX_LITERAL = 10_000_000      # largest single client literal
MAX_NESTING = 100             # deepest parenthesis / NOT / OR nesting a command may use
MAX_TOKENS = 10_000           # most items (atoms, strings, lists) in one command
MAX_COMMAND_BYTES = 10_000_000  # largest whole command, literals included
WRITE_TIMEOUT = 120           # drop a client that has not read what we sent for this long


class ClientGone(Exception):
    """The client disconnected while a long command was running; stop quietly."""


def command_label(line):
    """'TAG COMMAND' from a command line: safe to log. Never include the arguments; a LOGIN
    line carries the password."""
    return " ".join(line.split(None, 2)[:2])


def crlf(b):
    return re.sub(rb"\r?\n", b"\r\n", b)


def load_raw(path):
    with open(path, "rb") as f:
        return f.read()   # served exactly as stored


def utf7_encode(s):
    """Modified UTF-7 (RFC 3501 5.1.3) for non-ASCII mailbox names."""
    out, buf = [], []

    def flush():
        if buf:
            b = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(b).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()
    for c in s:
        if 0x20 <= ord(c) <= 0x7e:
            flush()
            out.append("&-" if c == "&" else c)
        else:
            buf.append(c)
    flush()
    return "".join(out)


def utf7_decode(s):
    def rep(m):
        t = m.group(1)
        if not t:
            return "&"
        t = t.replace(",", "/")
        t += "=" * (-len(t) % 4)
        return base64.b64decode(t).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", rep, s)


class Loaded:
    def __init__(self, raw, fold=None):
        self.raw = raw
        self._fold = fold or str.lower      # text rules' fold(); lower() when used on its own
        self._parsed = None
        self._text = None
        self._tree = None

    @property
    def tree(self):
        """The message's MIME structure as byte ranges (see MimePart)."""
        if self._tree is None:
            self._tree = scan_mime(self.raw)
        return self._tree

    @property
    def parsed(self):
        if self._parsed is None:
            self._parsed = email.message_from_bytes(self.raw)
        return self._parsed

    @property
    def text(self):
        if self._text is None:
            out = []
            for p in self.parsed.walk():
                if p.get_content_maintype() == "text":
                    try:
                        out.append((p.get_payload(decode=True) or b"").decode(
                            p.get_content_charset() or "utf-8", "replace"))
                    except Exception:
                        pass
            self._text = self._fold("\n".join(out))
        return self._text


def tobytes(x):
    if not isinstance(x, str):
        x = str(x)
    try:
        return x.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return x.encode("utf-8", "replace")


def q(x):
    """IMAP string: NIL, quoted, or literal."""
    if x is None:
        return b"NIL"
    b = tobytes(x)
    if re.fullmatch(rb"[\x20-\x7e]*", b) and b'"' not in b and b"\\" not in b:
        return b'"' + b + b'"'
    return b"{%d}\r\n%s" % (len(b), b)


def hdr(m, name):
    v = m.get(name)
    if v is None:
        return None
    return re.sub(r"\s*\r?\n\s*", " ", str(v)).strip()


def dec(s):
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return s


def addr_list(v):
    if not v:
        return b"NIL"
    out = []
    for name, a in getaddresses([v]):
        if not a and not name:
            continue
        mbox, host = a.rsplit("@", 1) if "@" in a else (a, None)
        out.append(b"(" + b" ".join([q(name or None), b"NIL", q(mbox), q(host)]) + b")")
    return b"(" + b"".join(out) + b")" if out else b"NIL"


def envelope(m):
    frm = hdr(m, "From")
    return b"(" + b" ".join([
        q(hdr(m, "Date")), q(hdr(m, "Subject")),
        addr_list(frm), addr_list(hdr(m, "Sender") or frm),
        addr_list(hdr(m, "Reply-To") or frm),
        addr_list(hdr(m, "To")), addr_list(hdr(m, "Cc")), addr_list(hdr(m, "Bcc")),
        q(hdr(m, "In-Reply-To")), q(hdr(m, "Message-ID")),
    ]) + b")"


MAX_MIME_DEPTH = 100          # deeper multipart/message nesting is treated as one opaque part
_HEADER_END = re.compile(rb"\r?\n\r?\n")


class MimePart:
    """One MIME entity (a whole message, a body part or an embedded message) located inside the
    stored message bytes. Every offset indexes `raw`, so nothing is ever regenerated: what
    BODY[n] returns is exactly what the importer stored.

        start .. hdr_end    the header block, including the blank line that ends it
        hdr_end .. end      the body; for a part inside a multipart it stops before the line
                            break that belongs to the next boundary delimiter (RFC 2046)
        msg                 email.message.Message parsed from the header block alone
        children            list of MimePart for a multipart with at least one delimiter, else None
        embedded            the MimePart of the message inside a message/rfc822 part, else None
    """
    __slots__ = ("raw", "start", "hdr_end", "end", "msg", "children", "embedded")

    def __init__(self, raw, start, hdr_end, end, msg):
        self.raw, self.start, self.hdr_end, self.end, self.msg = raw, start, hdr_end, end, msg
        self.children = self.embedded = None

    @property
    def header(self):
        return self.raw[self.start:self.hdr_end]

    @property
    def body(self):
        return self.raw[self.hdr_end:self.end]

    @property
    def size(self):
        return self.end - self.hdr_end

    @property
    def lines(self):
        return self.raw.count(b"\n", self.hdr_end, self.end)


def _strip_one_break(raw, end, floor):
    """`end` moved back over the single line break that belongs to the next delimiter."""
    if end - 2 >= floor and raw[end - 2:end] == b"\r\n":
        return end - 2
    if end - 1 >= floor and raw[end - 1:end] == b"\n":
        return end - 1
    return end


def scan_mime(raw, start=0, end=None, parent_subtype=None, depth=0):
    """Locate the MIME structure of raw[start:end] without copying or regenerating anything.

    Follows the same rules as Python's email parser for well-formed messages (boundary lines
    are `--boundary` or `--boundary--` followed only by blanks; text before the first delimiter
    and after the closing one is ignored; a part in a multipart/digest without a Content-Type is
    a message/rfc822) so that BODYSTRUCTURE is unchanged, but it records byte offsets instead of
    building payload copies. A multipart whose boundary never appears, and nesting deeper than
    MAX_MIME_DEPTH, are treated as a single part. Only \\n and \\r\\n are line breaks.
    """
    if end is None:
        end = len(raw)
    if raw[start:start + 1] == b"\n" and start < end:
        hdr_end = start + 1
    elif raw[start:start + 2] == b"\r\n" and start + 2 <= end:
        hdr_end = start + 2
    else:
        m = _HEADER_END.search(raw, start, end)
        hdr_end = m.end() if m else end
    msg = email.message_from_bytes(raw[start:hdr_end])
    if parent_subtype == "digest" and msg.get("Content-Type") is None:
        msg.set_default_type("message/rfc822")
    part = MimePart(raw, start, hdr_end, end, msg)
    maintype, subtype = msg.get_content_maintype(), msg.get_content_subtype()
    if depth >= MAX_MIME_DEPTH:
        return part
    if maintype == "multipart":
        boundary = msg.get_boundary()
        if boundary:
            try:
                bb = boundary.encode("ascii", "surrogateescape")
            except UnicodeEncodeError:
                bb = boundary.encode("utf-8", "replace")
            delim = re.compile(rb"^--" + re.escape(bb) + rb"(--)?[ \t]*(?:\r?\n|\Z)", re.M)
            found = list(delim.finditer(raw, hdr_end, end))
            if found:
                kids, part_start = [], None
                for m in found:
                    if part_start is not None:
                        kids.append(scan_mime(raw, part_start,
                                              _strip_one_break(raw, m.start(), part_start),
                                              subtype, depth + 1))
                        part_start = None
                    if m.group(1):          # the closing delimiter: the rest is epilogue
                        break
                    part_start = m.end()
                else:                       # no closing delimiter: the last part runs to the end
                    if part_start is not None:
                        kids.append(scan_mime(raw, part_start, end, subtype, depth + 1))
                if kids:                    # a multipart with no parts at all stays one opaque part
                    part.children = kids
    elif maintype == "message" and subtype == "rfc822":
        part.embedded = scan_mime(raw, hdr_end, end, None, depth + 1)
    return part


def message_parts(e):
    """The numbered parts of a message: a multipart's children, otherwise the message itself,
    which is its only part (number 1)."""
    return e.children if e.children is not None else [e]


def sub_parts(part):
    """The parts nested inside a numbered part: a multipart's children; for a message/rfc822 part
    the parts of the attached message (so 3.1 is the first part of the message attached as
    part 3); for anything else the part itself, as its only part."""
    if part.children is not None:
        return part.children
    if part.embedded is not None:
        return message_parts(part.embedded)
    return [part]


def find_part(root, path):
    """The MimePart that a part number such as [2, 1] refers to in a message, or None."""
    kids = message_parts(root)
    cur = None
    for i, n in enumerate(path):
        if i:
            kids = sub_parts(cur)
        if n < 1 or n > len(kids):
            return None
        cur = kids[n - 1]
    return cur


def params(part, header):
    ps = (part.get_params(header=header) or [])[1:]
    if not ps:
        return b"NIL"
    items = []
    for k, v in ps:
        if isinstance(v, tuple):
            v = collapse_rfc2231_value(v)
        items += [q(k.upper()), q(v)]
    return b"(" + b" ".join(items) + b")"


def disposition(p):
    d = p.get_content_disposition()
    if not d:
        return b"NIL"
    return b"(" + q(d.upper()) + b" " + params(p, "content-disposition") + b")"


def bodystructure(p, ext):
    """BODYSTRUCTURE (ext=True) or BODY (ext=False) of a MimePart; sizes and line counts are the
    sizes of the bytes BODY[n] returns."""
    msg = p.msg
    maintype, subtype = msg.get_content_maintype(), msg.get_content_subtype()
    if p.children is not None:
        out = b"".join(bodystructure(c, ext) for c in p.children)
        out += b" " + q(subtype.upper())
        if ext:
            out += b" " + params(msg, "content-type") + b" " + disposition(msg) + b" NIL NIL"
        return b"(" + out + b")"
    f = [q(maintype.upper()), q(subtype.upper()), params(msg, "content-type"),
         q(hdr(msg, "Content-ID")), q(hdr(msg, "Content-Description")),
         q((hdr(msg, "Content-Transfer-Encoding") or "7BIT").upper()),
         b"%d" % p.size]
    if p.embedded is not None:
        f += [envelope(p.embedded.msg), bodystructure(p.embedded, ext), b"%d" % p.lines]
    elif maintype == "text":
        f.append(b"%d" % p.lines)
    if ext:
        f += [b"NIL", disposition(msg), b"NIL", b"NIL"]
    return b"(" + b" ".join(f) + b")"


BINARYRE = re.compile(r"BINARY(\.PEEK|\.SIZE)?\[(\d+(?:\.\d+)*)?\](?:<(\d+)(?:\.(\d+))?>)?$", re.I)


def is_text_charset(name):
    """Is `name` a codec that turns bytes into text? ('hex', 'base64', 'zlib', 'rot13' and the like
    are codecs too, but not charsets.)"""
    try:
        codecs.lookup(name)
    except LookupError:
        return False
    try:
        return isinstance(b"a".decode(name), str)
    except UnicodeDecodeError:           # a real charset that just does not accept this byte (UTF-16)
        return True
    except Exception:                    # noqa: BLE001  binascii.Error, zlib.error, LookupError, ...
        return False


def decode_transfer_encoding(raw, cte):
    """The bytes of a part with its Content-Transfer-Encoding removed (RFC 3516 BINARY)."""
    cte = (cte or "7bit").strip().lower()
    if cte in ("7bit", "8bit", "binary"):
        return raw
    if cte == "base64":
        clean = re.sub(rb"[^A-Za-z0-9+/]", b"", raw.split(b"=", 1)[0])
        return base64.b64decode(clean + b"=" * (-len(clean) % 4))
    if cte == "quoted-printable":
        return quopri.decodestring(raw)
    raise Err("NO", f"[UNKNOWN-CTE] cannot decode Content-Transfer-Encoding {cte[:40]!r}")


SPEC = re.compile(
    r"^(?:(\d+(?:\.\d+)*)\.?)?(HEADER\.FIELDS\.NOT|HEADER\.FIELDS|HEADER|TEXT|MIME)?"
    r"(?:\s*\((.*)\))?$", re.I | re.S)
BODYRE = re.compile(r"BODY(?:\.PEEK)?\[(.*)\](?:<(\d+)(?:\.(\d+))?>)?$", re.I | re.S)


def filter_headers(head, names, negate):
    fields = re.split(rb"\r?\n(?=[^ \t])", head.rstrip(b"\r\n"))
    kept = [f for f in fields
            if f and ((f.split(b":", 1)[0].strip().decode("latin-1").upper() in names) != negate)]
    return (b"\r\n".join(f.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n") for f in kept)
            + b"\r\n\r\n") if kept else b"\r\n"


def section_data(L, spec):
    """The bytes for BODY[spec], cut straight out of the stored message (RFC 3501 6.4.5).

    n.MIME is the header of part n itself. HEADER, HEADER.FIELDS[.NOT] and TEXT apply to a whole
    message: the top-level one, or the message attached as a message/rfc822 part. For any other
    part they fall back to that part's own header and body, as before."""
    if spec == "":
        return L.raw
    m = SPEC.match(spec.strip())
    if not m:
        raise Err("BAD", "bad section specifier")
    path, kind, flist = m.groups()
    kind = kind.upper() if kind else None
    root = L.tree
    if path is None:
        target = root
    else:
        part = find_part(root, [int(x) for x in path.split(".")])
        if part is None:
            return b""
        if kind is None:
            return part.body
        target = part if kind == "MIME" else (part.embedded or part)
    if kind in ("HEADER", "MIME"):
        return target.header
    if kind == "TEXT":
        return target.body
    if kind and kind.startswith("HEADER.FIELDS"):
        names = {x.strip('"').upper() for x in (flist or "").split()}
        return filter_headers(target.header, names, kind.endswith("NOT"))
    raise Err("BAD", "bad section specifier")


def fmt_date(d):
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year} {d:%H:%M:%S} +0000"


def parse_set(s, maxval):
    """Parse '1:3,7,10:*' into sorted, merged, non-overlapping (lo, hi) ranges.

    The result is normalised so that in_set() can bisect: a set with thousands of elements
    costs O(log n) per message instead of O(n), which would otherwise let one long command
    stall the event loop.
    """
    out = []
    for part in s.split(","):
        a, _, b = part.partition(":")
        n = lambda x: maxval if x == "*" else int(x)
        lo = n(a)
        hi = n(b) if b else lo
        out.append((min(lo, hi), max(lo, hi)))
    out.sort()
    merged = []
    for lo, hi in out:
        if merged and lo <= merged[-1][1] + 1:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def in_set(v, ranges):
    """Is v inside ranges as returned by parse_set (sorted and disjoint)?"""
    i = bisect.bisect_right(ranges, (v, float("inf"))) - 1
    return i >= 0 and v <= ranges[i][1]


def parse_imap_date(s):
    d, mon, y = s.split("-")
    return datetime(int(y), MONTHS.index(mon.title()) + 1, int(d)).date()


def tokenize(s):
    stack, pos, n, count = [[]], 0, len(s), 0
    while pos < n:
        c = s[pos]
        if c in " \t":
            pos += 1
            continue
        count += 1
        if count > MAX_TOKENS:
            raise Err("BAD", f"command too complex (more than {MAX_TOKENS} items)")
        if c == "(":
            if len(stack) > MAX_NESTING:
                raise Err("BAD", f"parentheses nested too deeply (more than {MAX_NESTING} levels)")
            stack.append([])
            pos += 1
        elif c == ")":
            if len(stack) < 2:
                raise Err("BAD", "unbalanced parentheses")
            count -= 1                      # a closing parenthesis is not an item
            l = stack.pop()
            stack[-1].append(l)
            pos += 1
        elif c == '"':
            pos += 1
            buf = []
            while pos < n and s[pos] != '"':
                if s[pos] == "\\" and pos + 1 < n:
                    pos += 1
                buf.append(s[pos])
                pos += 1
            pos += 1
            stack[-1].append("".join(buf))
        else:
            start, depth = pos, 0
            while pos < n:
                ch = s[pos]
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                elif depth <= 0 and ch in " ()":
                    break
                pos += 1
            stack[-1].append(s[start:pos])
    if len(stack) != 1:
        raise Err("BAD", "unbalanced parentheses")
    return stack[0]


# ============================================================================
# Accounts and passwords
# ============================================================================
# Password file: one "login:hash" per line; blank lines and lines starting with # are
# ignored. Hash format (self-describing, so parameters can change later):
#     scrypt$N$r$p$salt$digest      (salt/digest: URL-safe base64, no padding)
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1     # ~32 MiB and a fraction of a second


@dataclass
class Account:
    name: str
    backend: object
    pw_hash: str = ""


def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(t):
    return base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))


def _maxmem(n, r, p):
    return 128 * n * r * 2 + 2 ** 20


def hash_password(pw, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                       maxmem=_maxmem(n, r, p), dklen=32)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(h)}"


def parse_hash(stored):
    """Validate a stored hash; return (n, r, p, salt, digest). Raises ValueError."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        n, r, p = int(n), int(r), int(p)
        salt, digest = _unb64(salt), _unb64(digest)
    except (ValueError, TypeError) as e:
        raise ValueError("malformed password hash") from e
    if scheme != "scrypt":
        raise ValueError(f"unsupported hash scheme {scheme!r}")
    if not (n >= 2 and n & (n - 1) == 0 and n <= 2 ** 20 and 1 <= r <= 32 and 1 <= p <= 16):
        raise ValueError("password hash has unreasonable scrypt parameters")
    if not salt or not digest:
        raise ValueError("malformed password hash")
    return n, r, p, salt, digest


def check_password(pw, stored):
    try:
        n, r, p, salt, digest = parse_hash(stored)
        got = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                             maxmem=_maxmem(n, r, p), dklen=len(digest))
    except (ValueError, UnicodeEncodeError):
        return False
    return hmac.compare_digest(got, digest)


def read_passwd(path):
    """Return {login(lowercase): hash}. Missing file -> {}."""
    users = {}
    if not os.path.exists(path):
        return users
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            user, sep, h = line.partition(":")
            user, h = user.strip().lower(), h.strip()
            if not sep or not user:
                raise SystemExit(f"{path}:{i}: expected 'login:hash'")
            try:
                parse_hash(h)
            except ValueError as e:
                raise SystemExit(f"{path}:{i}: {e}")
            if user in users:
                raise SystemExit(f"{path}:{i}: duplicate entry for {user!r}")
            users[user] = h
    return users


def set_passwd_entry(path, user, hashed):
    """Add or replace one user's line, keeping other lines/comments. Atomic, mode 600."""
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    out, found = [], False
    for line in lines:
        t = line.strip()
        if t and not t.startswith("#") and t.partition(":")[0].strip().lower() == user:
            if not found:
                out.append(f"{user}:{hashed}")
                found = True
            continue
        out.append(line)
    if not found:
        if not out:
            out.append("# imap_archive_server passwords (salted scrypt hashes). "
                       "Manage with: imap_archive_server.py --set-password LOGIN")
        out.append(f"{user}:{hashed}")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)


# ============================================================================
# Protocol session
# ============================================================================
ALL_FLAGS = "\\Seen \\Answered \\Flagged \\Deleted \\Draft"
FLAG_NAMES = {"SEEN": "\\Seen", "ANSWERED": "\\Answered", "FLAGGED": "\\Flagged",
              "DELETED": "\\Deleted", "DRAFT": "\\Draft"}
MACROS = {"ALL": ["FLAGS", "INTERNALDATE", "RFC822.SIZE", "ENVELOPE"],
          "FAST": ["FLAGS", "INTERNALDATE", "RFC822.SIZE"],
          "FULL": ["FLAGS", "INTERNALDATE", "RFC822.SIZE", "ENVELOPE", "BODY"]}


# ============================================================================
# Text rules: every case-folding / normalisation / base-subject decision lives here
# ============================================================================
SERVER_VERSION = "2026.12"


class TextRules:
    """How text is compared and sorted (RFC 3501 SEARCH, RFC 5256 SORT). English only for now.

    Everything that compares text goes through one rules object, chosen by `[server]
    search_language`, so that another language can be added as one more class (and one entry in
    TEXT_RULES) without touching the protocol code. Anything stored on disk keeps text unfolded and
    folds it when it is used, so changing the rules never invalidates the metadata cache.
    """
    name = "en"

    def fold(self, s):
        """Case-insensitive, canonical form for comparing: NFC, then Unicode case folding."""
        return unicodedata.normalize("NFC", s).casefold()

    _BLOB = r"\[[^\[\]]*\][ \t]*"
    _LEADER = re.compile(r"^(?:" + _BLOB + r")*(?:re|fwd?)[ \t]*(?:\[[^\[\]]*\])?[ \t]*:[ \t]*", re.I)
    _BLOB_START = re.compile(r"^" + _BLOB)
    _TRAILER = re.compile(r"[ \t]*\(fwd\)[ \t]*$", re.I)
    _FWD_WRAP = re.compile(r"^\[fwd:[ \t]*(.*)\][ \t]*$", re.I | re.S)

    def base_subject(self, subject):
        """RFC 5256 section 2.1: the subject without 'Re:', 'Fw:', 'Fwd:', '[tags]' and '(fwd)'."""
        s = re.sub(r"[ \t\r\n]+", " ", subject or "").strip()
        while True:
            before = s
            while self._TRAILER.search(s):
                s = self._TRAILER.sub("", s).rstrip()
            while True:                                  # leaders and blobs
                m = self._LEADER.match(s)
                if m and s[m.end():]:
                    s = s[m.end():]
                    continue
                m = self._BLOB_START.match(s)
                if m and s[m.end():]:
                    s = s[m.end():]
                    continue
                break
            m = self._FWD_WRAP.match(s)
            if m and m.group(1).strip():
                s = m.group(1).strip()
            if s == before:
                return s.strip()

    def sort_key(self, s):
        return self.fold(s)


TEXT_RULES = {"en": TextRules()}


# ============================================================================
# Metadata cache (optional, off by default): [server] metadata_cache = true
# ============================================================================
CACHE_FORMAT = 2               # bump when envelope()/bodystructure()/scan_mime() output changes
CACHE_COLUMNS = ("From", "To", "Cc", "Bcc", "Subject")   # headers the metadata searches look at
_COLUMN_NAMES = tuple(c.lower() for c in CACHE_COLUMNS)
MetaRow = namedtuple("MetaRow", "envelope bs bs_basic header cols sortf")


def first_mailbox(msg, name):
    """The mailbox (local part) of the first address in header `name`, or None (RFC 5256 sort key)."""
    v = hdr(msg, name)
    if v is None:
        return None
    for _, addr in getaddresses([v]):
        if addr:
            return addr.rsplit("@", 1)[0] if "@" in addr else addr
    return None


def sort_fields(msg):
    """(first From mailbox, first To mailbox, first Cc mailbox, sent time as a UTC timestamp, sent
    day as written) for SORT and the SENT* search keys. Unparseable or missing dates are None."""
    sent = day = None
    v = hdr(msg, "Date")
    pt = parsedate_tz(v) if v else None
    if pt:
        try:
            day = date(pt[0], pt[1], pt[2]).toordinal()
            sent = float(calendar.timegm(pt[:6]) - (pt[9] or 0))
        except (ValueError, OverflowError):
            day = sent = None
    return (first_mailbox(msg, "From"), first_mailbox(msg, "To"), first_mailbox(msg, "Cc"), sent, day)


def compute_meta(raw, tree=None):
    """Everything the cache stores for one message, computed from the message bytes.

    envelope / bs / bs_basic are the exact bytes FETCH sends for ENVELOPE, BODYSTRUCTURE and BODY;
    header is the zlib-compressed top-level header block (it answers BODY[HEADER],
    RFC822.HEADER and BODY[HEADER.FIELDS ...]); cols holds the decoded text of the headers in
    CACHE_COLUMNS (None when absent), which is what the FROM/TO/CC/BCC/SUBJECT searches compare.
    """
    tree = tree or scan_mime(raw)
    msg = tree.msg
    cols = []
    for name in CACHE_COLUMNS:
        v = hdr(msg, name)
        cols.append(None if v is None else dec(v))
    return MetaRow(envelope(msg), bodystructure(tree, True), bodystructure(tree, False),
                   zlib.compress(tree.header, 6), tuple(cols), sort_fields(msg))


class MetaCache:
    """A per-account SQLite file of derived message metadata, kept OUTSIDE the repository.

    It only ever holds data that can be recomputed from the repository, so it can be deleted at
    any time. An entry is valid only while the message's id, size and SHA-256 are the ones in
    the repository; anything else is ignored and replaced. The cache can never make a request
    fail: on a real error it switches itself off for the rest of the run (one warning) and the
    server carries on reading the message files. Thread-safe: every thread has its own SQLite
    connection (WAL mode, so readers and a writer run side by side) and its own write buffer.
    """
    FLUSH_AT = 200              # buffered rows that trigger a write

    def __init__(self, path, name):
        self.path, self.name = path, name
        self.local = threading.local()
        self.lock = threading.Lock()
        self.broken = False
        self.last_error = ""
        self.hits = self.misses = self.writes = self.errors = 0
        try:
            os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
            self._setup()
        except (OSError, sqlite3.Error) as e:
            self._fail(e)

    # ---- plumbing ------------------------------------------------------------------------
    def _connect(self):
        c = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def _conn(self):
        c = getattr(self.local, "conn", None)
        if c is None:
            c = self.local.conn = self._connect()
        return c

    def _setup(self):
        for attempt in (1, 2):
            try:
                c = self._connect()
                try:
                    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    stamp = f"{CACHE_FORMAT}/py{sys.version_info[0]}.{sys.version_info[1]}"
                    row = c.execute("SELECT value FROM meta WHERE key='stamp'").fetchone()
                    create = ("CREATE TABLE IF NOT EXISTS msg(message_id INTEGER PRIMARY KEY, "
                              "sha256 TEXT NOT NULL, size INTEGER NOT NULL, envelope BLOB NOT NULL, "
                              "bs BLOB NOT NULL, bs_basic BLOB NOT NULL, header BLOB NOT NULL, "
                              "c_from TEXT, c_to TEXT, c_cc TEXT, c_bcc TEXT, c_subject TEXT, "
                              "a_from TEXT, a_to TEXT, a_cc TEXT, d_sent REAL, d_day INTEGER)")
                    if row is None or row[0] != stamp:
                        if row is not None:
                            log.info("metadata cache for %s was built by another version (%s); "
                                     "starting empty", self.name, row[0])
                        c.execute("BEGIN IMMEDIATE")
                        c.execute("DROP TABLE IF EXISTS msg")
                        c.execute(create)
                        c.execute("INSERT OR REPLACE INTO meta VALUES('stamp', ?)", (stamp,))
                        c.execute("COMMIT")
                    else:
                        c.execute(create)
                finally:
                    c.close()
                return
            except sqlite3.DatabaseError as e:
                damaged = ("not a database" in str(e) or "malformed" in str(e)
                           or "corrupt" in str(e).lower())
                if not damaged or attempt == 2:
                    raise
                log.warning("metadata cache for %s is damaged (%s); recreating it", self.name, e)
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(self.path + suffix)
                    except OSError:
                        pass

    def _fail(self, e):
        transient = isinstance(e, sqlite3.OperationalError) and any(
            w in str(e).lower() for w in ("locked", "busy"))
        with self.lock:
            self.errors += 1
            self.last_error = str(e)
            if transient or self.broken:
                return
            self.broken = True
        log.warning("metadata cache for account %s is switched off for this run: %s "
                    "(the server keeps working from the message files)", self.name, e)

    # ---- use -----------------------------------------------------------------------------
    def get(self, m):
        """The cached MetaRow for message m, or None (not cached, stale, or cache off)."""
        if self.broken:
            return None
        try:
            r = self._conn().execute(
                "SELECT sha256, size, envelope, bs, bs_basic, header, c_from, c_to, c_cc, c_bcc, "
                "c_subject, a_from, a_to, a_cc, d_sent, d_day FROM msg WHERE message_id=?",
                (m.uid,)).fetchone()
        except (sqlite3.Error, OSError) as e:
            self._fail(e)
            return None
        if r is None or r[0] != m.sha256.lower() or r[1] != m.size:
            with self.lock:
                self.misses += 1
            return None
        with self.lock:
            self.hits += 1
        return MetaRow(r[2], r[3], r[4], r[5], tuple(r[6:11]), tuple(r[11:16]))

    def put(self, m, meta):
        """Queue an entry; it is written when FLUSH_AT rows are waiting or on flush()."""
        buf = getattr(self.local, "buf", None)
        if buf is None:
            buf = self.local.buf = []
        buf.append((m.uid, m.sha256.lower(), m.size, meta.envelope, meta.bs, meta.bs_basic,
                    meta.header, *meta.cols, *meta.sortf))
        if len(buf) >= self.FLUSH_AT:
            self.flush()

    def flush(self):
        rows = getattr(self.local, "buf", None)
        self.local.buf = []
        if not rows or self.broken:
            return
        try:
            c = self._conn()
            c.execute("BEGIN IMMEDIATE")
            c.executemany("INSERT OR REPLACE INTO msg VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            c.execute("COMMIT")
            with self.lock:
                self.writes += len(rows)
        except (sqlite3.Error, OSError) as e:
            try:
                self._conn().execute("ROLLBACK")
            except (sqlite3.Error, OSError):
                pass
            self._fail(e)

    def existing(self):
        """{message_id: (sha256, size)} for everything cached (used by --build-cache)."""
        try:
            return {r[0]: (r[1], r[2]) for r in
                    self._conn().execute("SELECT message_id, sha256, size FROM msg")}
        except (sqlite3.Error, OSError) as e:
            self._fail(e)
            return {}


class Stats:
    """Counters since the server started, for the periodic 'stats:' log line and SIGUSR1.

    Only the event-loop thread updates them, so there is no locking. They hold counts and
    command names only: never arguments, folder names, user names or message content.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.started = clock()
        self.connections = 0
        self.rejected = Counter()           # reason -> connections refused
        self.logins_ok = self.logins_failed = self.logins_throttled = 0
        self.commands = Counter()           # 'FETCH', 'UID SEARCH', ... -> times run
        self.slow_commands = 0
        self.bytes_sent = 0
        self.errors = Counter()             # kind -> times

    @staticmethod
    def _fmt(counter):
        return ",".join(f"{k.replace(' ', '_')}:{v}" for k, v in sorted(counter.items())) or "-"

    def line(self, open_connections=0):
        return (f"stats: uptime={int(self._clock() - self.started)}s connections={self.connections} "
                f"open={open_connections} rejected={self._fmt(self.rejected)} "
                f"logins_ok={self.logins_ok} logins_failed={self.logins_failed} "
                f"logins_throttled={self.logins_throttled} commands={self._fmt(self.commands)} "
                f"slow_commands={self.slow_commands} bytes_sent={self.bytes_sent} "
                f"errors={self._fmt(self.errors)}")


def stat_name(cmd, args=None):
    """Command name for the statistics. Only known names are used, so a client cannot make
    the counter table grow by sending garbage."""
    if not hasattr(Session, "cmd_" + cmd):
        return "(unknown)"
    name = cmd.upper()
    if cmd == "uid" and args and isinstance(args[0], str) \
            and args[0].upper() in ("FETCH", "SEARCH", "SORT", "STORE", "COPY", "EXPUNGE"):
        name += " " + args[0].upper()
    return name


class LoginThrottle:
    """Per-client-IP limiter for failed logins (in memory, event-loop thread only).

    `limit` failures within `window` seconds block the IP for `block_seconds`; a successful
    login clears the IP's count. There is deliberately no per-account lockout, which would let
    an attacker lock the real user out. limit = 0 disables everything. State is not persisted
    and is bounded: at most MAX_TRACKED addresses are remembered, the oldest are dropped first.
    Many users behind one NAT address share one counter.
    """
    MAX_TRACKED = 10_000

    def __init__(self, limit, window, block_seconds, exempt=(), clock=time.monotonic):
        self.limit, self.window, self.block_seconds = limit, window, block_seconds
        self.exempt = list(exempt)
        self.clock = clock
        self.failures = OrderedDict()       # ip -> deque of failure times
        self.blocked = OrderedDict()        # ip -> time the block ends (insertion order = expiry order)

    @staticmethod
    def _norm(ip):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        return str(getattr(a, "ipv4_mapped", None) or a)

    def _exempt(self, ip):
        a = ipaddress.ip_address(ip)
        return any(a in n for n in self.exempt)

    def applies(self, ip):
        ip = self._norm(ip)
        return bool(self.limit) and ip is not None and not self._exempt(ip)

    def blocked_for(self, ip):
        """Seconds left on this IP's block (0 = not blocked)."""
        if not self.applies(ip):
            return 0
        ip = self._norm(ip)
        until = self.blocked.get(ip)
        if until is None:
            return 0
        left = until - self.clock()
        if left <= 0:
            del self.blocked[ip]
            log.info("login block on %s has ended", ip)
            return 0
        return left

    def record_failure(self, ip):
        """Count a failed login; True if this one put the IP into a block."""
        if not self.applies(ip):
            return False
        ip = self._norm(ip)
        now = self.clock()
        times = self.failures.get(ip)
        if times is None:
            times = self.failures[ip] = deque()
        else:
            self.failures.move_to_end(ip)
        times.append(now)
        while times and now - times[0] > self.window:
            times.popleft()
        blocked_now = False
        if len(times) >= self.limit:
            self.blocked[ip] = now + self.block_seconds
            del self.failures[ip]
            blocked_now = True
            log.warning("blocking %s for %d s after %d failed logins within %d s",
                        ip, self.block_seconds, self.limit, self.window)
        while len(self.failures) > self.MAX_TRACKED:
            self.failures.popitem(last=False)
        while len(self.blocked) > self.MAX_TRACKED:
            self.blocked.popitem(last=False)
        return blocked_now

    def record_success(self, ip):
        if self.applies(ip):
            self.failures.pop(self._norm(ip), None)


class Session:
    def __init__(self, reader, writer, accounts, cfg, auth_gate, dummy_hash, executor=None,
                 stats=None, throttle=None):
        self.reader, self.writer = reader, writer
        self.accounts, self.cfg = accounts, cfg
        self.auth_gate, self.dummy_hash = auth_gate, dummy_hash
        self.executor = executor        # worker threads for blocking work; None = loop default
        self.stats = stats if stats is not None else Stats()
        self.throttle = throttle        # LoginThrottle or None (no throttling)
        self.rules = getattr(cfg, "text_rules", None) or TEXT_RULES["en"]
        self._labels = None             # X-GM-LABELS tokens per message id, loaded on first use
        self.tag = ""                   # tag of the command being run (ESEARCH replies carry it)
        self.peer = (writer.get_extra_info("peername") or ("?",))[0]
        self.account = self.backend = None   # bound at LOGIN: a session sees one account only
        self.failed_logins = 0
        self.state = "nonauth"          # nonauth -> auth -> selected
        self.msgs, self.folder = [], None
        self.cache = OrderedDict()
        self.closing = False

    # ---- I/O ---------------------------------------------------------------
    async def send(self, *parts):
        data = b"".join(p if isinstance(p, bytes) else p.encode() for p in parts)
        self.writer.write(data)
        self.stats.bytes_sent += len(data)
        try:
            await asyncio.wait_for(self.writer.drain(), WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            self.stats.errors["write_timeout"] += 1
            raise ConnectionError("client stopped reading")

    async def _run(self, fn, *args):
        """Run blocking work (SQLite, file reads, MIME parsing) on a worker thread.

        A session handles one command at a time, so its state (self.msgs, self.cache) is only
        ever touched by one thread at a time; sessions never share state with each other.
        """
        return await asyncio.get_running_loop().run_in_executor(self.executor, fn, *args)

    async def _bye(self, text):
        self.closing = True
        try:
            await self.send(f"* BYE {text}\r\n")
        except (ConnectionError, OSError):
            pass

    async def _discard_input(self, seconds=2.0, limit=1 << 20):
        """Read and drop what the client is still sending, so that closing does not reset the
        connection (a reset can destroy the BYE we just sent). Bounded in time and size."""
        end, got = time.monotonic() + seconds, 0
        try:
            while got < limit:
                left = end - time.monotonic()
                if left <= 0:
                    break
                chunk = await asyncio.wait_for(self.reader.read(65536), left)
                if not chunk:
                    break
                got += len(chunk)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass

    async def _readline(self):
        try:
            return await self.reader.readline()
        except (ValueError, asyncio.LimitOverrunError):     # line longer than the stream limit
            raise Err("BAD", "command line too long", fatal=True)

    async def read_command(self):
        line = await self._readline()
        if not line:
            return None
        line = line.decode("utf-8", "surrogateescape").rstrip("\r\n")
        total = len(line)
        while True:  # fold client literals into quoted strings
            m = re.search(r"\{(\d+)(\+?)\}$", line)
            if not m:
                return line
            n, nonsync = int(m.group(1)), bool(m.group(2))
            total += n
            if n > MAX_LITERAL or total > MAX_COMMAND_BYTES:
                # A synchronising literal has not been invited yet, so refusing it keeps the
                # connection in sync. A {n+} literal is already on its way: give up the connection.
                words = line.split(None, 1)
                raise Err("NO", "[TOOBIG] literal too large", tag=words[0] if words else "*",
                          fatal=nonsync)
            if not nonsync:
                await self.send(b"+ ready\r\n")
            data = (await self.reader.readexactly(n)).decode("utf-8", "surrogateescape")
            rest = (await self._readline()).decode("utf-8", "surrogateescape").rstrip("\r\n")
            line = line[:m.start()] + '"' + data.replace("\\", "\\\\").replace('"', '\\"') + '"' + rest

    def _read_timeout(self, started):
        """Seconds the next command may take to arrive; None = no limit.

        Before login this is one overall deadline for the whole login (so a client cannot
        hold a connection open by trickling NOOPs); afterwards it is an idle timeout.
        """
        if self.state == "nonauth":
            t = self.cfg.login_timeout
            return max(0.001, started + t - time.monotonic()) if t else None
        return self.cfg.idle_timeout or None

    async def run(self):
        started = time.monotonic()
        try:
            await self.send(f"* OK [CAPABILITY {self.capabilities()}] archive server ready\r\n")
            while not self.closing:
                try:
                    line = await asyncio.wait_for(self.read_command(), self._read_timeout(started))
                except asyncio.TimeoutError:
                    self.stats.errors["timeout_idle" if self.state != "nonauth"
                                      else "timeout_login"] += 1
                    await self._bye("Autologout; idle for too long" if self.state != "nonauth"
                                    else "Autologout; login timed out")
                    break
                except Err as e:
                    if e.fatal:
                        self.stats.errors["input_limit"] += 1
                        await self._bye(e.text)
                        await self._discard_input()
                        break
                    await self.send(f"{e.tag or '*'} {e.status} {e.text}\r\n")
                    continue
                if line is None:
                    break
                m = re.match(r"(\S+)(?:\s+(\S+))?(?:\s+(.*))?$", line, re.S)
                if not m or not m.group(2):
                    await self.send(f"{m.group(1) if m else '*'} BAD missing command\r\n")
                    continue
                tag, cmd = m.group(1), m.group(2).lower()
                self.tag = tag
                t0, stat = time.monotonic(), stat_name(cmd)
                try:
                    h = getattr(self, "cmd_" + cmd, None)
                    if h is None:
                        raise Err("BAD", "unknown command")
                    rest = m.group(3) or ""
                    if cmd not in ("search", "sort", "uid"):
                        # Only SEARCH/SORT can use a client's own charset; everywhere else bytes
                        # that are not UTF-8 are replaced, as they always were.
                        rest = rest.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                    args = tokenize(rest)
                    stat = stat_name(cmd, args)
                    text = await h(args)
                    await self.send(f"{tag} OK {text or cmd.upper() + ' completed'}\r\n")
                except ClientGone:
                    break
                except Err as e:
                    if "nested too deeply" in e.text or e.text.startswith("command too complex"):
                        self.stats.errors["parser_limit"] += 1
                    await self.send(f"{tag} {e.status} {e.text}\r\n")
                except (ValueError, IndexError):
                    await self.send(f"{tag} BAD invalid arguments\r\n")
                except ConnectionError:
                    break
                except OSError as e:
                    self.stats.errors["file"] += 1
                    log.warning("file error: %s", e)
                    await self.send(f"{tag} NO {e.strerror or 'file error'}\r\n")
                except Exception:
                    # Never log the command line itself: for LOGIN it contains the password.
                    self.stats.errors["internal"] += 1
                    log.exception("command failed: %s", command_label(line))
                    await self.send(f"{tag} NO internal error\r\n")
                finally:
                    self.stats.commands[stat] += 1
                    took = time.monotonic() - t0
                    limit = self.cfg.slow_command_seconds
                    if limit and took >= limit:
                        self.stats.slow_commands += 1
                        # Tag and command name only: arguments can hold passwords or folder names.
                        log.warning("slow command: %s %s took %.1f s (account %s, peer %s)",
                                    tag[:40], stat, took,
                                    self.account.name if self.account else "-", self.peer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("session from %s ended unexpectedly", self.peer)
        finally:
            self.writer.close()

    # ---- state guards ------------------------------------------------------
    def need_auth(self):
        if self.state == "nonauth":
            raise Err("NO", "login first")

    def need_sel(self):
        if self.state != "selected":
            raise Err("NO", "select a mailbox first")

    # ---- any state ---------------------------------------------------------
    # Capabilities every account has; the account-specific ones (SPECIAL-USE, X-GM-EXT-1) are
    # added after login, when the account is known. This is the one place that builds the list:
    # the greeting, CAPABILITY and the code in the reply to LOGIN all use it.
    BASE_CAPABILITIES = ("IMAP4rev1", "UNSELECT", "LITERAL+", "NAMESPACE", "ID", "CHILDREN",
                         "ESEARCH", "SORT", "WITHIN", "STATUS=SIZE", "BINARY", "LIST-EXTENDED",
                         "LIST-STATUS")

    def capabilities(self):
        caps = list(self.BASE_CAPABILITIES)
        if self.backend is not None:
            if self.backend.has_special_use():
                caps.append("SPECIAL-USE")
            if self.backend.gmail_ext:
                caps.append("X-GM-EXT-1")
        return " ".join(caps)

    async def cmd_capability(self, a):
        await self.send(f"* CAPABILITY {self.capabilities()}\r\n")

    async def cmd_namespace(self, a):
        self.need_auth()
        await self.send(f'* NAMESPACE (("" "{self.backend.delimiter}")) NIL NIL\r\n')

    async def cmd_id(self, a):
        # RFC 2971: any state. The client's identification is accepted and ignored (not logged).
        if len(a) != 1 or not (a[0] == [] or isinstance(a[0], list) or
                               (isinstance(a[0], str) and a[0].upper() == "NIL")):
            raise Err("BAD", "ID (field value ...) or NIL")
        await self.send(f'* ID ("name" "imap_archive_server" "version" "{SERVER_VERSION}")\r\n')

    async def cmd_noop(self, a):
        pass

    async def cmd_logout(self, a):
        await self.send(b"* BYE logging out\r\n")
        self.closing = True

    async def cmd_login(self, a):
        if self.state != "nonauth":
            raise Err("BAD", "already authenticated")
        if len(a) != 2 or not all(isinstance(x, str) for x in a):
            raise Err("BAD", "LOGIN user password")
        if self.throttle and self.throttle.blocked_for(self.peer):
            # Blocked address: refuse before any password hashing, so a guessing run costs us nothing.
            self.stats.logins_throttled += 1
            await self._bye("Too many failed logins; try again later")
            raise Err("NO", "too many failed logins")
        acct = self.accounts.get(a[0].strip().lower())
        # Unknown users are checked against a dummy hash so timing doesn't reveal them.
        stored = acct.pw_hash if acct else self.dummy_hash
        async with self.auth_gate:   # bound concurrent scrypt (CPU/memory)
            ok = await asyncio.get_running_loop().run_in_executor(
                None, check_password, a[1], stored)
        if not (ok and acct):
            self.failed_logins += 1
            self.stats.logins_failed += 1
            log.warning("failed login for %r from %s", a[0], self.peer)
            blocked_now = bool(self.throttle and self.throttle.record_failure(self.peer))
            await asyncio.sleep(1)
            if self.failed_logins >= 3 or blocked_now:
                await self.send(b"* BYE too many failed login attempts\r\n")
                self.closing = True
            raise Err("NO", "[AUTHENTICATIONFAILED] invalid credentials")
        self.account, self.backend = acct, acct.backend
        self.stats.logins_ok += 1
        if self.throttle:
            self.throttle.record_success(self.peer)
        self.state = "auth"
        log.info("login: %s from %s", acct.name, self.peer)
        return f"[CAPABILITY {self.capabilities()}] LOGIN completed"

    # ---- authenticated -----------------------------------------------------
    STATUS_ITEMS = ("MESSAGES", "UIDNEXT", "UIDVALIDITY", "UNSEEN", "RECENT", "SIZE")

    def status_text(self, st, items):
        """'MESSAGES 4 UNSEEN 1' for the items asked; st is ArchiveBackend.status()'s tuple."""
        uv, n, uidnext, unseen, size = st
        vals = {"MESSAGES": n, "UIDNEXT": uidnext, "UIDVALIDITY": uv, "UNSEEN": unseen,
                "RECENT": 0, "SIZE": size}
        out = []
        for it in items:
            u = str(it).upper()
            if u not in vals:
                raise Err("BAD", f"unknown status item {it}")
            out.append(f"{u} {vals[u]}")
        return " ".join(out)

    def _parse_list_args(self, a, kw):
        """LIST [(selection options)] reference (pattern ...) [RETURN (options)]  (RFC 5258)."""
        a = list(a)
        selection, status_items = [], None
        if kw == "LIST" and a and isinstance(a[0], list):
            selection = [str(x).upper() for x in a.pop(0)]
            for opt in selection:
                if opt != "SPECIAL-USE":
                    raise Err("BAD", f"unsupported LIST selection option {opt}")
        if len(a) < 2 or not isinstance(a[0], str) or not isinstance(a[1], (str, list)):
            raise Err("BAD", f"{kw} reference mailbox")
        ref, pats = a[0], a[1]
        patterns = pats if isinstance(pats, list) else [pats]
        if not all(isinstance(x, str) for x in patterns) or (isinstance(pats, list) and kw != "LIST"):
            raise Err("BAD", f"{kw} reference mailbox")
        rest = a[2:]
        if rest:
            if kw != "LIST" or len(rest) != 2 or str(rest[0]).upper() != "RETURN" \
                    or not isinstance(rest[1], list):
                raise Err("BAD", "LIST ... RETURN (options)")
            opts, k = rest[1], 0
            while k < len(opts):
                o = str(opts[k]).upper()
                if o in ("CHILDREN", "SPECIAL-USE"):           # always returned
                    k += 1
                elif o == "STATUS":
                    if k + 1 >= len(opts) or not isinstance(opts[k + 1], list):
                        raise Err("BAD", "RETURN STATUS (items)")
                    status_items = opts[k + 1]
                    for it in status_items:
                        if str(it).upper() not in self.STATUS_ITEMS:
                            raise Err("BAD", f"unknown status item {it}")
                    k += 2
                else:
                    raise Err("BAD", f"unsupported LIST return option {o}")
        return selection, ref, patterns, status_items

    async def _list(self, a, kw):
        self.need_auth()
        selection, ref, patterns, status_items = self._parse_list_args(a, kw)
        d = self.backend.delimiter
        if patterns == [""]:
            await self.send(f'* {kw} (\\Noselect) "{d}" ""\r\n')
            return
        names = await self._run(self.backend.folders)
        stored, synthesised = set(names), set()
        for n in names:                      # parents that exist only as part of a longer name
            parts = n.split(d)
            for k in range(1, len(parts)):
                parent = d.join(parts[:k])
                if parent and parent not in stored:
                    synthesised.add(parent)
        entries = sorted(stored | synthesised)
        has_children = set()
        for e in entries:
            parts = e.split(d)
            for k in range(1, len(parts)):
                has_children.add(d.join(parts[:k]))
        roles = self.backend.special_roles(names)
        wild = "[^" + re.escape(d) + "]*"
        matchers = []
        for pat in patterns:
            matchers.append((re.compile("^" + "".join(".*" if c == "*" else wild if c == "%" else re.escape(c)
                                                      for c in ref + pat) + "$"),
                             self.backend._is_inbox_name(ref + pat)))   # LIST "" "inbox" finds 'Inbox'
        for e in entries:
            enc = utf7_encode(e)
            if not any(rx.match(enc) or (inbox and self.backend._is_inbox_name(e)) for rx, inbox in matchers):
                continue
            if "SPECIAL-USE" in selection and e not in roles:
                continue
            if e in synthesised:
                attrs = ["\\Noselect", "\\HasChildren"]
            else:
                attrs = ["\\HasChildren" if e in has_children else "\\HasNoChildren"] + roles.get(e, [])
            await self.send(f'* {kw} ({" ".join(attrs)}) "{d}" '.encode() + q(enc) + b"\r\n")
            if status_items is not None and e not in synthesised:
                try:
                    st = await self._run(self.backend.status, e)
                except KeyError:
                    continue
                await self.send(b"* STATUS " + q(enc) + f" ({self.status_text(st, status_items)})\r\n".encode())

    async def cmd_list(self, a):
        await self._list(a, "LIST")

    async def cmd_lsub(self, a):
        await self._list(a, "LSUB")

    async def cmd_subscribe(self, a):
        self.need_auth()

    cmd_unsubscribe = cmd_subscribe

    async def cmd_status(self, a):
        self.need_auth()
        if len(a) != 2 or not isinstance(a[0], str) or not isinstance(a[1], list):
            raise Err("BAD", "STATUS mailbox (items)")
        name, items = a
        try:
            st = await self._run(self.backend.status, utf7_decode(name))
        except KeyError:
            raise Err("NO", "no such mailbox")
        await self.send(b"* STATUS " + q(name) + f" ({self.status_text(st, items)})\r\n".encode())

    async def _select(self, a, cmd):
        self.need_auth()
        if not a or not isinstance(a[0], str):
            raise Err("BAD", f"{cmd} mailbox")
        self.state, self.msgs, self.folder = "auth", [], None
        self.cache.clear()
        try:
            uv, msgs = await self._run(self.backend.load, utf7_decode(a[0]))
        except KeyError:
            raise Err("NO", "no such mailbox")
        self.state, self.msgs, self.folder = "selected", msgs, a[0]
        self._labels = None
        first_unseen = next((k for k, m in enumerate(msgs, 1) if "\\Seen" not in m.flags), None)
        unseen_line = f"* OK [UNSEEN {first_unseen}] first unseen message\r\n" if first_unseen else ""
        await self.send(
            f"* FLAGS ({ALL_FLAGS})\r\n* {len(msgs)} EXISTS\r\n* 0 RECENT\r\n" + unseen_line +
            f"* OK [UIDVALIDITY {uv}] UIDs valid\r\n"
            f"* OK [UIDNEXT {(msgs[-1].uid + 1) if msgs else 1}] predicted next UID\r\n"
            f"* OK [PERMANENTFLAGS ()] read-only\r\n")
        return f"[READ-ONLY] {cmd} completed"

    async def cmd_select(self, a):
        return await self._select(a, "SELECT")

    async def cmd_examine(self, a):
        return await self._select(a, "EXAMINE")

    async def cmd_close(self, a):
        self.need_sel()
        self.state, self.msgs, self.folder = "auth", [], None

    cmd_unselect = cmd_close

    async def cmd_check(self, a):
        self.need_sel()

    # ---- read-only refusals ------------------------------------------------
    async def _ro(self, a):
        raise Err("NO", "[READ-ONLY] this archive is read-only")

    cmd_store = cmd_copy = cmd_expunge = cmd_append = _ro
    cmd_create = cmd_delete = cmd_rename = _ro

    # ---- selected: FETCH / SEARCH -----------------------------------------
    def binary_item(self, m, bm):
        """BINARY[n], BINARY.PEEK[n] and BINARY.SIZE[n] (RFC 3516): the part with its
        Content-Transfer-Encoding removed. Multiparts and attached messages are returned as they are."""
        kind, path, origin, size = bm.groups()
        L = self.loaded(m)
        if path is None:
            data = L.raw
        else:
            part = find_part(L.tree, [int(x) for x in path.split(".")])
            if part is None:
                data = b""
            else:
                if part.size > getattr(self.cfg, "binary_max_bytes", 64 * 2 ** 20):
                    raise Err("NO", "[TOOBIG] the part is too large to decode")
                composite = part.children is not None or part.embedded is not None
                data = part.body if composite else decode_transfer_encoding(
                    part.body, hdr(part.msg, "Content-Transfer-Encoding"))
        if kind and kind.upper() == ".SIZE":
            return b"BINARY.SIZE[%s] %d" % ((path or "").encode(), len(data))
        label = b"BINARY[%s]" % (path or "").encode()
        if origin is not None:
            o = int(origin)
            data = data[o:o + int(size)] if size is not None else data[o:]
            label += b"<%d>" % o
        return label + b" ~{%d}\r\n" % len(data) + data

    def meta_for(self, m):
        """The cached metadata of message m (read from the message and cached on a miss), or None
        when the metadata cache is off or has switched itself off."""
        cache = self.backend.meta
        if cache is None or cache.broken:
            return None
        row = cache.get(m)
        if row is None:
            L = self.loaded(m)
            row = compute_meta(L.raw, L.tree)
            # Only a file that matches its recorded size and hash may be cached: entries are keyed
            # by those values, so a damaged file must not leave wrong metadata behind.
            if len(L.raw) == m.size and hashlib.sha256(L.raw).hexdigest() == m.sha256.lower():
                cache.put(m, row)
        return row

    def flush_cache(self):
        if self.backend is not None and self.backend.meta is not None:
            self.backend.meta.flush()

    def section_bytes(self, m, spec):
        """BODY[spec] for message m; top-level header sections come from the cache when it is on."""
        head = self._cached_header(m, spec)
        return head if head is not None else section_data(self.loaded(m), spec)

    def _cached_header(self, m, spec):
        if self.backend.meta is None:
            return None
        mm = SPEC.match(spec.strip())
        if not mm:
            return None
        path, kind, flist = mm.groups()
        kind = kind.upper() if kind else None
        if path is not None or kind not in ("HEADER", "MIME", "HEADER.FIELDS", "HEADER.FIELDS.NOT"):
            return None
        meta = self.meta_for(m)
        if meta is None:
            return None
        head = zlib.decompress(meta.header)
        if kind in ("HEADER", "MIME"):
            return head
        names = {x.strip('"').upper() for x in (flist or "").split()}
        return filter_headers(head, names, kind.endswith("NOT"))

    def header_text(self, m, name):
        """Decoded text of header `name` of message m (None if absent), cached when possible."""
        meta = self.meta_for(m)
        if meta is not None:
            low = name.lower()
            if low in _COLUMN_NAMES:
                return meta.cols[_COLUMN_NAMES.index(low)]
            v = hdr(email.message_from_bytes(zlib.decompress(meta.header)), name)
        else:
            v = hdr(self.loaded(m).tree.msg, name)
        return None if v is None else dec(v)

    def loaded(self, m):
        L = self.cache.get(m.uid)
        if L is not None:
            self.cache.move_to_end(m.uid)
        else:
            raw = load_raw(m.path)
            if self.cfg.verify_on_read and (len(raw) != m.size or
                    hashlib.sha256(raw).hexdigest() != m.sha256.lower()):
                log.error("INTEGRITY MISMATCH uid=%s %s (size/sha256 differ from database)",
                          m.uid, m.path)
            if b"\n" in raw and b"\r\n" not in raw:
                log.warning("uid=%s has LF-only line endings; IMAP clients may misbehave", m.uid)
            L = self.cache[m.uid] = Loaded(raw, self.rules.fold)
            if len(self.cache) > self.cfg.cache_messages:
                self.cache.popitem(last=False)
        return L

    def msg_size(self, m):
        return m.size

    def fetch_item(self, m, it):
        u = it.upper()
        if u == "UID":
            return b"UID %d" % m.uid
        if u == "FLAGS":
            return b"FLAGS (" + " ".join(sorted(m.flags)).encode() + b")"
        if u == "INTERNALDATE":
            return b'INTERNALDATE "' + fmt_date(m.internaldate).encode() + b'"'
        if u == "RFC822.SIZE":
            return b"RFC822.SIZE %d" % self.msg_size(m)
        if u in ("X-GM-MSGID", "X-GM-THRID", "X-GM-LABELS"):
            if not self.backend.gmail_ext:
                raise Err("BAD", f"unsupported fetch item {it}")
            if u == "X-GM-MSGID":
                return b"X-GM-MSGID %d" % m.gm_id
            if u == "X-GM-THRID":
                return b"X-GM-THRID %d" % m.gm_thr
            if self._labels is None:
                self._labels = self.backend.all_labels()
            return b"X-GM-LABELS (" + b" ".join(self._labels.get(m.uid, ())) + b")"
        bm = BINARYRE.match(it)
        if bm:
            return self.binary_item(m, bm)
        if u == "ENVELOPE":
            meta = self.meta_for(m)
            if meta is not None:
                return b"ENVELOPE " + meta.envelope
            return b"ENVELOPE " + envelope(self.loaded(m).tree.msg)
        if u in ("BODYSTRUCTURE", "BODY"):
            meta = self.meta_for(m)
            if meta is not None:
                return u.encode() + b" " + (meta.bs if u == "BODYSTRUCTURE" else meta.bs_basic)
            return u.encode() + b" " + bodystructure(self.loaded(m).tree, u == "BODYSTRUCTURE")
        legacy = {"RFC822": "", "RFC822.HEADER": "HEADER", "RFC822.TEXT": "TEXT"}
        if u in legacy:
            d = self.section_bytes(m, legacy[u])
            return u.encode() + b" {%d}\r\n" % len(d) + d
        mm = BODYRE.match(it)
        if not mm:
            raise Err("BAD", f"unsupported fetch item {it}")
        spec, origin, size = mm.groups()
        d = self.section_bytes(m, spec)
        label = f"BODY[{spec}]"
        if origin is not None:
            o = int(origin)
            d = d[o:o + int(size)] if size else d[o:]
            label += f"<{o}>"
        return label.encode() + b" {%d}\r\n" % len(d) + d

    # FETCH items answered from the database row alone: no file is read, no MIME parsing.
    LIGHT_ITEMS = frozenset({"UID", "FLAGS", "INTERNALDATE", "RFC822.SIZE"})

    def _fetch_chunk(self, targets, pos, items):
        """Build FETCH responses for targets[pos:] for about FETCH_SLICE_SECONDS.

        Returns (responses, next_pos, error). An error stops the chunk; the caller sends the
        responses built so far and then raises it, as a one-message-at-a-time loop would.
        """
        out, size, error = [], 0, None
        end = time.monotonic() + FETCH_SLICE_SECONDS
        try:
            while pos < len(targets):
                i, m = targets[pos]
                try:
                    parts = [self.fetch_item(m, it) for it in items]
                except Exception as e:  # re-raised by the caller, after the earlier responses
                    error = e
                    break
                resp = b"* %d FETCH (" % i + b" ".join(parts) + b")\r\n"
                out.append(resp)
                size += len(resp)
                pos += 1
                if time.monotonic() >= end or size >= FETCH_SLICE_BYTES:
                    break
        finally:
            self.flush_cache()
        return out, pos, error

    async def _fetch(self, a, uid_mode):
        self.need_sel()
        if len(a) < 2:
            raise Err("BAD", "FETCH set items")
        raw_items = a[1] if isinstance(a[1], list) else [a[1]]
        items = []
        for it in raw_items:
            if not isinstance(it, str):
                raise Err("BAD", "bad fetch item")
            items += MACROS.get(it.upper(), [it])
        if uid_mode and not any(i.upper() == "UID" for i in items):
            items.insert(0, "UID")
        n = len(self.msgs)
        ranges = parse_set(a[0], (self.msgs[-1].uid if uid_mode and n else n))
        targets = [(i, m) for i, m in enumerate(self.msgs, 1)
                   if in_set(m.uid if uid_mode else i, ranges)]
        # Anything beyond the database row means reading and parsing files: do that on a worker
        # thread, a slice at a time, so other connections keep being served.
        light = all(it.upper() in self.LIGHT_ITEMS for it in items)
        pos = 0
        while pos < len(targets):
            if light:
                out, pos, error = self._fetch_chunk(targets, pos, items)
            else:
                out, pos, error = await self._run(self._fetch_chunk, targets, pos, items)
            if out:
                await self.send(*out)
            if error is not None:
                raise error
            if light:
                await asyncio.sleep(0)

    async def cmd_fetch(self, a):
        await self._fetch(a, False)

    def parse_search(self, toks, depth=0):
        if depth > MAX_NESTING:
            raise Err("BAD", f"search nested too deeply (more than {MAX_NESTING} levels)")
        pos = [0]
        n = len(self.msgs)
        maxuid = self.msgs[-1].uid if n else 0

        def nxt():
            if pos[0] >= len(toks):
                raise Err("BAD", "search: missing argument")
            pos[0] += 1
            return toks[pos[0] - 1]

        fold = self.rules.fold

        def hsub(name, needle):
            needle = fold(needle)

            def pred(i, m):
                v = self.header_text(m, name)
                # RFC 3501: an empty string matches every message that has the header.
                return v is not None and needle in fold(v)
            return pred

        def one(d=0):
            # d counts NOT/OR chains such as 'NOT NOT NOT ...'; lists add to the depth as well,
            # so one limit bounds the Python recursion for every shape of nesting.
            if depth + d > MAX_NESTING:
                raise Err("BAD", f"search nested too deeply (more than {MAX_NESTING} levels)")
            t = nxt()
            if isinstance(t, list):
                return self.parse_search(t, depth + d + 1)
            u = t.upper()
            if u == "ALL":
                return lambda i, m: True
            if u in FLAG_NAMES:
                f = FLAG_NAMES[u]
                return lambda i, m: f in m.flags
            if u.startswith("UN") and u[2:] in FLAG_NAMES:
                f = FLAG_NAMES[u[2:]]
                return lambda i, m: f not in m.flags
            if u in ("RECENT", "NEW"):
                return lambda i, m: False
            if u == "OLD":
                return lambda i, m: True
            if u == "NOT":
                p = one(d + 1)
                return lambda i, m: not p(i, m)
            if u == "OR":
                p1, p2 = one(d + 1), one(d + 1)
                return lambda i, m: p1(i, m) or p2(i, m)
            if u == "UID":
                r = parse_set(nxt(), maxuid)
                return lambda i, m: in_set(m.uid, r)
            if u in ("KEYWORD", "UNKEYWORD"):              # no keywords are stored
                nxt()
                return (lambda i, m: False) if u == "KEYWORD" else (lambda i, m: True)
            if u in ("SENTBEFORE", "SENTON", "SENTSINCE"):
                day = parse_imap_date(nxt()).toordinal()   # the date as written, ignoring time and zone

                def sent_pred(i, m):
                    v = self.sent_day(m)
                    if v is None:                          # no or unreadable Date header: never matches
                        return False
                    return v < day if u == "SENTBEFORE" else v == day if u == "SENTON" else v >= day
                return sent_pred
            if u in ("OLDER", "YOUNGER"):                  # RFC 5032 WITHIN
                secs = int(nxt())
                if secs < 1:
                    raise Err("BAD", f"{u} needs a positive number of seconds")
                now = datetime.now(timezone.utc)

                def age_pred(i, m):
                    idate = m.internaldate if m.internaldate.tzinfo else m.internaldate.replace(tzinfo=timezone.utc)
                    age = (now - idate).total_seconds()
                    return age >= secs if u == "OLDER" else age <= secs
                return age_pred
            if u in ("X-GM-MSGID", "X-GM-THRID"):
                if not self.backend.gmail_ext:
                    raise Err("BAD", f"unsupported search key {t}")
                want = int(nxt())
                attr = "gm_id" if u == "X-GM-MSGID" else "gm_thr"
                return lambda i, m: getattr(m, attr) == want
            if re.fullmatch(r"[\d*:,]+", t):
                r = parse_set(t, n)
                return lambda i, m: in_set(i, r)
            if u in ("FROM", "TO", "CC", "BCC", "SUBJECT"):
                return hsub(u.title(), nxt())
            if u == "HEADER":
                name, val = nxt(), nxt()
                return hsub(name, val)
            if u in ("BODY", "TEXT"):
                given = nxt()
                needle = fold(given)
                if u == "BODY":
                    return lambda i, m: needle in self.loaded(m).text
                raw_needle = given.lower()      # the raw bytes are compared as before: lower-cased latin-1
                return lambda i, m: needle in self.loaded(m).text or \
                    raw_needle in self.loaded(m).raw.lower().decode("latin-1")
            if u in ("SINCE", "BEFORE", "ON"):
                d = parse_imap_date(nxt())
                if u == "SINCE":
                    return lambda i, m: m.internaldate.date() >= d
                if u == "BEFORE":
                    return lambda i, m: m.internaldate.date() < d
                return lambda i, m: m.internaldate.date() == d
            if u in ("LARGER", "SMALLER"):
                k = int(nxt())
                return (lambda i, m: self.msg_size(m) > k) if u == "LARGER" \
                    else (lambda i, m: self.msg_size(m) < k)
            raise Err("BAD", f"unsupported search key {t}")

        preds = []
        while pos[0] < len(toks):
            preds.append(one())
        return lambda i, m: all(p(i, m) for p in preds)

    BADCHARSET = "[BADCHARSET (UTF-8 US-ASCII ISO-8859-1)] unsupported charset"

    def prepare_search_tokens(self, toks):
        """Apply `CHARSET name` (if the criteria start with one): every string is decoded from the
        client's bytes with that charset. Without it, text is UTF-8 and bad bytes are replaced."""
        toks = list(toks)
        charset = None
        if toks and isinstance(toks[0], str) and toks[0].upper() == "CHARSET":
            if len(toks) < 2 or not isinstance(toks[1], str):
                raise Err("BAD", "SEARCH CHARSET name criteria")
            charset = toks[1]
            toks = toks[2:]
            if not is_text_charset(charset):
                raise Err("NO", self.BADCHARSET)
        errors = "replace" if charset is None else "strict"

        def conv(t):
            if isinstance(t, list):
                return [conv(x) for x in t]
            raw = t.encode("utf-8", "surrogateescape")
            try:
                return raw.decode(charset or "utf-8", errors)
            except (UnicodeError, ValueError):
                raise Err("BAD", f"the text is not valid {charset}")
        return conv(toks)

    def _search_chunk(self, pred, pos, hits):
        """Evaluate pred on self.msgs[pos:] for about SEARCH_SLICE_SECONDS, appending (sequence
        number, message) for each match; return the next pos."""
        msgs = self.msgs
        end = time.monotonic() + SEARCH_SLICE_SECONDS
        try:
            while pos < len(msgs):
                m = msgs[pos]
                pos += 1
                if pred(pos, m):
                    hits.append((pos, m))
                if time.monotonic() >= end:
                    break
        finally:
            self.flush_cache()
        return pos

    async def _matching(self, pred):
        # A text search reads and parses every message in the folder. That runs on a worker
        # thread in short slices; between slices this connection checks that the client is
        # still there, so a client that gives up does not leave the server grinding on.
        hits, pos = [], 0
        while pos < len(self.msgs):
            pos = await self._run(self._search_chunk, pred, pos, hits)
            if pos < len(self.msgs) and self.reader.at_eof():
                raise ClientGone()
        return hits

    @staticmethod
    def compress_set(nums):
        """[1, 2, 3, 5, 7, 8] -> '1:3,5,7:8' (nums ascending)."""
        out, k = [], 0
        while k < len(nums):
            j = k
            while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
                j += 1
            out.append(str(nums[k]) if j == k else f"{nums[k]}:{nums[j]}")
            k = j + 1
        return ",".join(out)

    async def _search(self, a, uid_mode):
        self.need_sel()
        a, ret = list(a), None
        if a and isinstance(a[0], str) and a[0].upper() == "RETURN":    # RFC 4731 ESEARCH
            if len(a) < 2 or not isinstance(a[1], list):
                raise Err("BAD", "SEARCH RETURN (options) criteria")
            ret = [str(x).upper() for x in a[1]] or ["ALL"]
            for o in ret:
                if o not in ("MIN", "MAX", "ALL", "COUNT"):
                    raise Err("BAD", f"unsupported search return option {o}")
            a = a[2:]
        pred = self.parse_search(self.prepare_search_tokens(a))
        pairs = await self._matching(pred)
        nums = [m.uid if uid_mode else seq for seq, m in pairs]
        if ret is None:
            await self.send("* SEARCH" + "".join(f" {h}" for h in nums) + "\r\n")
            return
        tag = self.tag.replace("\\", "\\\\").replace('"', '\\"')
        parts = [f'(TAG "{tag}")'] + (["UID"] if uid_mode else [])
        if nums and "MIN" in ret:
            parts.append(f"MIN {nums[0]}")
        if nums and "MAX" in ret:
            parts.append(f"MAX {nums[-1]}")
        if "COUNT" in ret:
            parts.append(f"COUNT {len(nums)}")
        if nums and "ALL" in ret:
            parts.append("ALL " + self.compress_set(nums))
        await self.send("* ESEARCH " + " ".join(parts) + "\r\n")

    async def cmd_search(self, a):
        await self._search(a, False)

    # ---- SORT (RFC 5256) ------------------------------------------------------------------------
    SORT_KEYS = ("ARRIVAL", "CC", "DATE", "FROM", "SIZE", "SUBJECT", "TO")

    def sent_day(self, m):
        """The day in m's Date header as written (ordinal), or None."""
        meta = self.meta_for(m)
        return (meta.sortf if meta is not None else sort_fields(self.loaded(m).tree.msg))[4]

    def _sort_keys_chunk(self, pairs, pos, spec, out):
        """Compute the sort key of every criterion for pairs[pos:] for about a slice; return next pos."""
        end = time.monotonic() + SEARCH_SLICE_SECONDS
        need_headers = any(c in ("CC", "DATE", "FROM", "SUBJECT", "TO") for c, _ in spec)
        rules = self.rules
        try:
            while pos < len(pairs):
                seq, m = pairs[pos]
                pos += 1
                f = subject = None
                if need_headers:
                    meta = self.meta_for(m)
                    if meta is not None:
                        f, subject = meta.sortf, meta.cols[4]
                    else:
                        msg = self.loaded(m).tree.msg
                        f = sort_fields(msg)
                        v = hdr(msg, "Subject")
                        subject = None if v is None else dec(v)
                keys = []
                for c, _ in spec:
                    if c == "ARRIVAL":
                        keys.append(m.internaldate.timestamp())
                    elif c == "SIZE":
                        keys.append(m.size)
                    elif c == "DATE":
                        keys.append(f[3] if f[3] is not None else m.internaldate.timestamp())
                    elif c == "SUBJECT":
                        keys.append(rules.sort_key(rules.base_subject(subject or "")))
                    else:
                        keys.append(rules.sort_key(f[("FROM", "TO", "CC").index(c)] or ""))
                out.append(tuple(keys))
                if time.monotonic() >= end:
                    break
        finally:
            self.flush_cache()
        return pos

    @staticmethod
    def _sorted_indexes(keys, spec):
        order = list(range(len(keys)))
        for k in range(len(spec) - 1, -1, -1):          # stable passes, last criterion first;
            order.sort(key=lambda idx, k=k: keys[idx][k], reverse=spec[k][1])   # ties keep sequence order
        return order

    async def _sort(self, a, uid_mode):
        self.need_sel()
        if len(a) < 3 or not isinstance(a[0], list) or not isinstance(a[1], str):
            raise Err("BAD", "SORT (criteria) charset search-criteria")
        spec, rev = [], False
        for c in a[0]:
            u = str(c).upper()
            if u == "REVERSE" and not rev:
                rev = True
            elif u in self.SORT_KEYS:
                spec.append((u, rev))
                rev = False
            else:
                raise Err("BAD", f"unsupported sort criterion {c}")
        if rev or not spec:
            raise Err("BAD", "SORT needs a criterion after REVERSE")
        pred = self.parse_search(self.prepare_search_tokens(["CHARSET", a[1]] + list(a[2:])))
        pairs = await self._matching(pred)
        keys, pos = [], 0
        while pos < len(pairs):
            pos = await self._run(self._sort_keys_chunk, pairs, pos, spec, keys)
            if pos < len(pairs) and self.reader.at_eof():
                raise ClientGone()
        order = await self._run(self._sorted_indexes, keys, spec)
        nums = [pairs[idx][1].uid if uid_mode else pairs[idx][0] for idx in order]
        await self.send("* SORT" + "".join(f" {n}" for n in nums) + "\r\n")

    async def cmd_sort(self, a):
        await self._sort(a, False)

    async def cmd_uid(self, a):
        self.need_sel()
        sub = a[0].upper() if a and isinstance(a[0], str) else ""
        if sub == "FETCH":
            await self._fetch(a[1:], True)
        elif sub == "SEARCH":
            await self._search(a[1:], True)
        elif sub == "SORT":
            await self._sort(a[1:], True)
        elif sub in ("STORE", "COPY", "EXPUNGE"):
            raise Err("NO", "[READ-ONLY] this archive is read-only")
        else:
            raise Err("BAD", "unknown UID command")
        return f"UID {sub} completed"


# ============================================================================
# ============================================================================
# Configuration (imap_archive_server.ini, next to this script)
# ============================================================================
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(SCRIPT_DIR, "imap_archive_server.ini")

# section -> option -> default (None = required). Documentation lives in the .ini.
GLOBAL_SCHEMA = {
    "server": {"host": "0.0.0.0", "port": "1143", "allow_networks": "",
               "cache_messages": "16", "verify_on_read": "true",
               "login_timeout": "120", "idle_timeout": "1800", "max_connections": "100",
               "metadata_cache": "false", "state_dir": "state",
               "search_language": "en", "binary_max_bytes": "67108864"},
    "tls": {"cert": "", "key": "", "port": "", "also_plain": "false"},
    "auth": {"password_file": "imap_archive_server.passwd", "login_fail_limit": "5",
             "login_fail_window": "300", "login_block_seconds": "600", "no_throttle_networks": ""},
    "logging": {"level": "INFO", "file": "", "stats_interval": "0", "slow_command_seconds": "5"},
}
ACCOUNT_PREFIX = "account:"
ACCOUNT_SCHEMA = {"path": None, "uidvalidity": "auto", "hide_folders": "",
                  **{f"special_use_{role}": "" for role in ("all", "archive", "drafts", "flagged",
                                                              "junk", "sent", "trash", "important")}}


@dataclass
class AccountCfg:
    name: str
    repo_path: str
    uidvalidity: str = "auto"
    hide_folders: list = field(default_factory=list)
    special_use: dict = field(default_factory=dict)     # role -> folder name chosen in the .ini


@dataclass
class Config:
    path: str = ""
    accounts: dict = field(default_factory=dict)
    host: str = "0.0.0.0"
    port: int = 1143
    allow_networks: list = field(default_factory=list)
    cache_messages: int = 16
    verify_on_read: bool = True
    login_timeout: int = 120    # seconds a client has to log in; 0 = no limit
    idle_timeout: int = 1800    # seconds a logged-in client may be silent; 0 = no limit
    max_connections: int = 100  # simultaneous connections; 0 = no limit
    metadata_cache: bool = False    # keep ENVELOPE/BODYSTRUCTURE/headers in state_dir
    state_dir: str = ""         # server-owned folder for derived data (never inside a repository)
    search_language: str = "en"     # which TextRules compare and sort text
    text_rules: object = None       # the TextRules object for search_language
    binary_max_bytes: int = 64 * 2 ** 20    # largest part BINARY[] will decode
    cert: str = ""
    key: str = ""
    tls_port: int = 0           # 0 = not set: [server] port itself carries TLS when a cert is set
    also_plain: bool = False    # with tls_port: also open the unencrypted [server] port
    password_file: str = ""
    login_fail_limit: int = 5       # failed logins from one IP ... ; 0 = no throttling
    login_fail_window: int = 300    # ... within this many seconds block that IP ...
    login_block_seconds: int = 600  # ... for this long
    no_throttle_networks: list = field(default_factory=list)   # never throttled (e.g. the LAN)
    log_level: str = "INFO"
    log_file: str = ""
    stats_interval: int = 0         # seconds between 'stats:' log lines; 0 = off
    slow_command_seconds: float = 5.0   # log commands slower than this; 0 = off


def load_config(path):
    if not os.path.isfile(path):
        raise SystemExit(f"config file not found: {path}")
    cp = configparser.ConfigParser(interpolation=None)  # no %-interpolation: paths contain %40
    try:
        cp.read(path, encoding="utf-8")
    except configparser.Error as e:
        raise SystemExit(f"{path}: {e}")
    if cp.has_section("repository") or cp.has_option("auth", "user") \
            or cp.has_option("auth", "password"):
        raise SystemExit(
            f"{path}: this is the old single-account format. Accounts are now [account:LOGIN] "
            "sections and passwords are stored hashed (see README: 'Migrating from the "
            "single-account config').")
    for sec in cp.sections():
        if sec in GLOBAL_SCHEMA:
            allowed = GLOBAL_SCHEMA[sec]
        elif sec.startswith(ACCOUNT_PREFIX):
            allowed = ACCOUNT_SCHEMA
        else:
            raise SystemExit(f"{path}: unknown section [{sec}] (valid: server, tls, auth, "
                             "logging, and [account:LOGIN])")
        for key in cp[sec]:
            if key not in allowed:
                raise SystemExit(f"{path}: unknown option '{key}' in [{sec}]")
    base = os.path.dirname(os.path.abspath(path))

    def get(sec, key):
        schema = GLOBAL_SCHEMA.get(sec, ACCOUNT_SCHEMA)
        v = cp.get(sec, key, fallback=schema[key])
        if v is None:
            raise SystemExit(f"{path}: [{sec}] {key} is required")
        return v.strip()

    def rpath(v):
        if not v:
            return ""
        v = os.path.expanduser(v)
        return v if os.path.isabs(v) else os.path.join(base, v)

    def hint(v):
        if "\n" in v:
            return (" (the value continues onto the next line: a line that starts with "
                    "spaces is treated as part of the previous option; remove the leading spaces)")
        if re.search(r"\s[#;]", v):
            return " (looks like a comment on the same line; comments must be on their own line)"
        return ""

    def as_int(sec, key, lo, hi):
        v = get(sec, key)
        try:
            n = int(v)
        except ValueError:
            raise SystemExit(f"{path}: [{sec}] {key} must be an integer, got {v!r}{hint(v)}")
        if not lo <= n <= hi:
            raise SystemExit(f"{path}: [{sec}] {key} must be between {lo} and {hi}")
        return n

    def as_float(sec, key, lo, hi):
        v = get(sec, key)
        try:
            n = float(v)
        except ValueError:
            raise SystemExit(f"{path}: [{sec}] {key} must be a number, got {v!r}{hint(v)}")
        if not lo <= n <= hi:
            raise SystemExit(f"{path}: [{sec}] {key} must be between {lo} and {hi}")
        return n

    def as_list(v):
        return [x.strip() for x in re.split(r"[,\n]", v) if x.strip()]

    cache_raw = get("server", "metadata_cache").lower()
    if cache_raw not in ("true", "false", "yes", "no", "on", "off", "1", "0"):
        raise SystemExit(f"{path}: [server] metadata_cache must be true or false, got {cache_raw!r}")
    lang = get("server", "search_language").lower()
    if lang not in TEXT_RULES:
        raise SystemExit(f"{path}: [server] search_language must be one of: "
                         f"{', '.join(sorted(TEXT_RULES))}; got {lang!r}")
    verify_raw = get("server", "verify_on_read").lower()
    if verify_raw not in ("true", "false", "yes", "no", "on", "off", "1", "0"):
        raise SystemExit(f"{path}: [server] verify_on_read must be true or false, "
                         f"got {verify_raw!r}{hint(verify_raw)}")
    nets = []
    for n in as_list(get("server", "allow_networks")):
        try:
            nets.append(ipaddress.ip_network(n, strict=False))
        except ValueError:
            raise SystemExit(f"{path}: [server] allow_networks: bad network {n!r}")
    exempt = []
    for n in as_list(get("auth", "no_throttle_networks")):
        try:
            exempt.append(ipaddress.ip_network(n, strict=False))
        except ValueError:
            raise SystemExit(f"{path}: [auth] no_throttle_networks: bad network {n!r}")
    level = get("logging", "level").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise SystemExit(f"{path}: [logging] level must be DEBUG, INFO, WARNING or ERROR, "
                         f"got {level!r}{hint(level)}")
    cert, key = rpath(get("tls", "cert")), rpath(get("tls", "key"))
    if key and not cert:
        raise SystemExit(f"{path}: [tls] key is set but cert is not")
    tls_port_raw = get("tls", "port")
    tls_port = 0
    if tls_port_raw:
        tls_port = as_int("tls", "port", 1, 65535)
        if not cert:
            raise SystemExit(f"{path}: [tls] port is set but cert is not; TLS needs a certificate")
    also_plain_raw = get("tls", "also_plain").lower()
    if also_plain_raw not in ("true", "false", "yes", "no", "on", "off", "1", "0"):
        raise SystemExit(f"{path}: [tls] also_plain must be true or false, "
                         f"got {also_plain_raw!r}{hint(also_plain_raw)}")
    also_plain = also_plain_raw in ("true", "yes", "on", "1")
    if also_plain and not tls_port:
        raise SystemExit(f"{path}: [tls] also_plain only applies when [tls] port is set")
    if tls_port and also_plain and tls_port == as_int("server", "port", 1, 65535):
        raise SystemExit(f"{path}: [tls] port and [server] port must differ when also_plain is true")

    accounts = {}
    for sec in cp.sections():
        if not sec.startswith(ACCOUNT_PREFIX):
            continue
        name = sec[len(ACCOUNT_PREFIX):].strip().lower()
        if not name or ":" in name or re.search(r"\s", name):
            raise SystemExit(f"{path}: [{sec}]: the login name must be non-empty and contain "
                             "no spaces or colons")
        if name in accounts:
            raise SystemExit(f"{path}: duplicate account {name!r} (logins are case-insensitive)")
        uidv = get(sec, "uidvalidity")
        if uidv.lower() != "auto" and not (uidv.isdigit() and 1 <= int(uidv) <= 0xFFFFFFFF):
            raise SystemExit(f"{path}: [{sec}] uidvalidity must be 'auto' or 1..4294967295, "
                             f"got {uidv!r}{hint(uidv)}")
        roles = {r: get(sec, f"special_use_{r}") for r in ("all", "archive", "drafts", "flagged",
                                                           "junk", "sent", "trash", "important")}
        accounts[name] = AccountCfg(name, rpath(get(sec, "path")), uidv,
                                    as_list(get(sec, "hide_folders")),
                                    {r: v for r, v in roles.items() if v})
    if not accounts:
        raise SystemExit(f"{path}: no accounts defined; add at least one [account:LOGIN] section")

    return Config(
        path=path, accounts=accounts,
        host=get("server", "host"),
        port=as_int("server", "port", 1, 65535),
        allow_networks=nets,
        cache_messages=as_int("server", "cache_messages", 1, 10000),
        login_timeout=as_int("server", "login_timeout", 0, 86400),
        idle_timeout=as_int("server", "idle_timeout", 0, 86400),
        max_connections=as_int("server", "max_connections", 0, 100000),
        verify_on_read=verify_raw in ("true", "yes", "on", "1"),
        metadata_cache=cache_raw in ("true", "yes", "on", "1"),
        state_dir=rpath(get("server", "state_dir")),
        search_language=lang, text_rules=TEXT_RULES[lang],
        binary_max_bytes=as_int("server", "binary_max_bytes", 1, 2 ** 31),
        cert=cert, key=key, tls_port=tls_port, also_plain=also_plain,
        password_file=rpath(get("auth", "password_file")),
        login_fail_limit=as_int("auth", "login_fail_limit", 0, 1000),
        login_fail_window=as_int("auth", "login_fail_window", 1, 86400),
        login_block_seconds=as_int("auth", "login_block_seconds", 1, 604800),
        no_throttle_networks=exempt,
        log_level=level,
        log_file=rpath(get("logging", "file")),
        stats_interval=as_int("logging", "stats_interval", 0, 86400),
        slow_command_seconds=as_float("logging", "slow_command_seconds", 0, 86400),
    )


def cache_path(cfg, name):
    return os.path.join(cfg.state_dir, urllib.parse.quote(name, safe="") + ".meta.sqlite")


def attach_caches(cfg, accounts):
    """Give every account its MetaCache when [server] metadata_cache is on."""
    if not cfg.metadata_cache:
        return
    for name, acct in accounts.items():
        acct.backend.meta = MetaCache(cache_path(cfg, name), name)
        if not acct.backend.meta.broken:
            log.info("metadata cache on for account %s: %s", name, cache_path(cfg, name))


def _say(text):
    print(text, flush=True)         # flushed: a long run must show progress even when piped


def build_cache_cmd(cfg, only=None, out=_say):
    """--build-cache: fill the metadata cache for every message, safe to run while the server
    runs and to interrupt (it resumes where it stopped). It works whether or not
    `metadata_cache` is switched on in the .ini (the server only *uses* the cache when it is on).
    Exit status 0; 1 if any message could not be cached or the cache cannot be written."""
    accounts = build_accounts(cfg, with_passwords=False)
    names = [only.strip().lower()] if only else list(accounts)
    for n in names:
        if n not in accounts:
            raise SystemExit(f"no such account {n!r}; configured: {', '.join(accounts)}")
    rc = 0
    for n in names:
        backend = accounts[n].backend
        cache = MetaCache(cache_path(cfg, n), n)
        out(f"== {n} ({backend.mailbox}) -> {cache.path} ==")
        if cache.broken:
            out(f"  cannot use this cache file: {cache.last_error}")
            out(f"  check that {cfg.state_dir} can be created and written by this user, or set "
                "'state_dir' in the .ini")
            rc = 1
            continue
        have = cache.existing()
        total = built = skipped = failed = 0
        started = last = time.monotonic()
        with closing(backend._db()) as db:
            expected = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        out(f"  {expected:,} messages in the repository, {len(have):,} already in the cache")
        for m in backend.iter_messages():
            total += 1
            if have.get(m.uid) == (m.sha256.lower(), m.size):
                skipped += 1
                continue
            try:
                raw = load_raw(m.path)
                if len(raw) != m.size or hashlib.sha256(raw).hexdigest() != m.sha256.lower():
                    raise ValueError("does not match its recorded size/SHA-256 (see --verify)")
                cache.put(m, compute_meta(raw))
                built += 1
            except (OSError, ValueError) as e:
                failed += 1
                out(f"  FAILED {m.path}: {getattr(e, 'strerror', None) or e}")
            if time.monotonic() - last >= 5:
                last = time.monotonic()
                out(f"  {total:,} of {expected:,} checked: {built:,} built, {skipped:,} already cached, "
                    f"{failed:,} failed")
        cache.flush()
        if cache.broken:
            out(f"  the cache could not be written: {cache.last_error}")
            rc = 1
        out(f"  done: {total:,} messages, {built:,} built, {skipped:,} already cached, "
            f"{failed:,} failed, {time.monotonic() - started:.1f} s")
        if failed:
            rc = 1
    if not cfg.metadata_cache:
        out("note: metadata_cache is off in " + cfg.path + ", so the server will not use this cache "
            "until you set 'metadata_cache = true' under [server]")
    return rc


def build_accounts(cfg, with_passwords):
    """Open every account's repository (validating it) and attach its password hash."""
    users = {}
    if with_passwords:
        users = read_passwd(cfg.password_file)
        if os.path.exists(cfg.password_file) and os.stat(cfg.password_file).st_mode & 0o077:
            log.warning("%s is readable by other users; run: chmod 600 %s",
                        cfg.password_file, cfg.password_file)
        missing = sorted(n for n in cfg.accounts if n not in users)
        if missing:
            raise SystemExit("no password set for: " + ", ".join(missing) +
                             "\nrun: imap_archive_server.py --set-password LOGIN")
        for extra in sorted(set(users) - set(cfg.accounts)):
            log.warning("password file has an entry for %r but no [account:%s] section", extra, extra)
    accounts = {}
    for name, ac in cfg.accounts.items():
        try:
            backend = ArchiveBackend(ac.repo_path, ac.uidvalidity, ac.hide_folders, ac.special_use)
        except SystemExit as e:
            raise SystemExit(f"[account:{name}] {e}")
        accounts[name] = Account(name, backend, users.get(name, ""))
    return accounts


def set_password_cmd(cfg, user, from_stdin=False):
    """Create or change an account's password. from_stdin (--password-stdin) reads one line from
    standard input without prompting, for scripts: getpass() would read from the terminal even
    when input is piped, so a script could not feed it."""
    user = user.strip().lower()
    if user not in cfg.accounts:
        raise SystemExit(f"no [account:{user}] section in {cfg.path}; configured accounts: "
                         + ", ".join(sorted(cfg.accounts)))
    if from_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
        if not pw:
            raise SystemExit("password must not be empty (--password-stdin reads one line from standard input)")
    else:
        pw = getpass.getpass(f"New password for {user}: ")
        if not pw:
            raise SystemExit("password must not be empty")
        if getpass.getpass("Repeat password: ") != pw:
            raise SystemExit("passwords do not match")
    if len(pw) < 8:
        print("warning: that password is short (under 8 characters)", file=sys.stderr)
    set_passwd_entry(cfg.password_file, user, hash_password(pw))
    print(f"saved hashed password for {user} in {cfg.password_file}")
    print("restart the server for the change to take effect")
    return 0


def peer_allowed(cfg, peer):
    if not cfg.allow_networks:
        return True
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in cfg.allow_networks)


def listeners_for(cfg):
    """[(port, uses_tls)] the server opens. Without [tls] port the old behaviour holds: one
    listener on [server] port, TLS if a certificate is set. With [tls] port, TLS listens there
    and the unencrypted [server] port is opened only if also_plain = true."""
    if cfg.tls_port:
        out = [(cfg.tls_port, True)]
        if cfg.also_plain:
            out.append((cfg.port, False))
        return out
    return [(cfg.port, bool(cfg.cert))]


# ============================================================================
# Configuration checks: --check-config, and the warnings/failures at startup
# ============================================================================
OK, WARN, FAIL = "OK", "WARN", "FAIL"
CERT_WARN_DAYS = 30


def _cert_not_after(path):
    """Expiry (UTC) of the first certificate in a PEM file, or None when this Python cannot
    read it. Python's public ssl module has no certificate parser, so this uses a private
    helper of CPython's ssl module and gives up quietly if it is missing."""
    try:
        info = ssl._ssl._test_decode_cert(path)
        return datetime.fromtimestamp(ssl.cert_time_to_seconds(info["notAfter"]), timezone.utc)
    except Exception:
        return None


def check_tls(cfg, startup=False, now=None):
    """Findings [(level, text)] about the listeners and the TLS certificate."""
    out = []
    loopback = cfg.host in ("127.0.0.1", "::1", "localhost")
    for port, tls in listeners_for(cfg):
        if tls:
            out.append((OK, f"TLS listener on {cfg.host}:{port}"))
        elif loopback:
            out.append((OK, f"plaintext listener on {cfg.host}:{port} (this machine only)"))
        elif not startup:       # serve() already warns about this at startup
            out.append((WARN, f"plaintext listener on {cfg.host}:{port}: passwords and mail "
                              "cross the network in clear text"))
    if not cfg.cert:
        return out
    for label, path in (("certificate", cfg.cert), ("key", cfg.key)):
        if path and not os.path.isfile(path):
            out.append((FAIL, f"TLS {label} file not found: {path}"))
    if any(level == FAIL for level, _ in out):
        return out
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cfg.cert, cfg.key or None)
    except (ssl.SSLError, OSError, ValueError) as e:
        out.append((FAIL, f"TLS certificate and key cannot be loaded: {e}"))
        return out
    not_after = _cert_not_after(cfg.cert)
    if not_after is None:
        out.append((OK, "TLS certificate and key load (expiry could not be read on this Python)"))
        return out
    days = ((not_after - (now or datetime.now(timezone.utc))).total_seconds()) / 86400
    when = f"{not_after:%Y-%m-%d}"
    if days < 0:
        out.append((WARN, f"TLS certificate EXPIRED on {when}: clients that verify it will refuse to connect"))
    elif days < CERT_WARN_DAYS:
        out.append((WARN, f"TLS certificate expires in {int(days)} days (on {when})"))
    else:
        out.append((OK, f"TLS certificate and key load; certificate valid until {when}"))
    return out


def check_passwords(cfg):
    out = []
    path = cfg.password_file
    if not os.path.isfile(path):
        return [(FAIL, f"password file not found: {path} (create entries with --set-password LOGIN)")]
    try:
        users = read_passwd(path)
    except (SystemExit, OSError) as e:
        return [(FAIL, f"password file cannot be read: {e}")]
    missing = sorted(n for n in cfg.accounts if n not in users)
    if missing:
        out.append((FAIL, "no password set for: " + ", ".join(missing) + " (use --set-password LOGIN)"))
    else:
        out.append((OK, f"password file has a valid hash for all {len(cfg.accounts)} account(s)"))
    for extra in sorted(set(users) - set(cfg.accounts)):
        out.append((WARN, f"password file has an entry for {extra!r} but there is no [account:{extra}]"))
    if os.stat(path).st_mode & 0o077:
        out.append((WARN, f"{path} is readable by other users; run: chmod 600 {path}"))
    return out


def check_accounts(cfg, startup=False):
    out = []
    for name, ac in cfg.accounts.items():
        tag = f"account {name}"
        try:
            backend = ArchiveBackend(ac.repo_path, ac.uidvalidity, ac.hide_folders, ac.special_use)
        except SystemExit as e:
            out.append((FAIL, f"{tag}: {e}"))
            continue
        if not os.access(backend.msg_root, os.R_OK | os.X_OK):
            out.append((FAIL, f"{tag}: cannot read {backend.msg_root}"))
            continue
        try:
            missing = backend.missing_columns()
            if missing:
                out.append((FAIL, f"{tag}: the database lacks what this server reads: "
                                  + ", ".join(missing)))
                continue
            with closing(backend._db()) as db:
                names = [r[0] for r in db.execute("SELECT name FROM folders")]
                n_msgs = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        except sqlite3.Error as e:
            out.append((WARN, f"{tag}: the database could not be read just now ({e}); is the "
                              "importer holding a lock?"))
            continue
        if not startup:
            out.append((OK, f"{tag}: {backend.application}, {len(names)} folder(s), "
                            f"{n_msgs:,} message(s), UIDVALIDITY {backend.uidvalidity}"))
        for pat in ac.hide_folders:
            if not any(fnmatch.fnmatchcase(n, pat) for n in names):
                out.append((WARN, f"{tag}: hide_folders pattern {pat!r} matches no folder (typo?)"))
        for role, folder in sorted(ac.special_use.items()):
            if folder not in names:
                out.append((WARN, f"{tag}: special_use_{role} = {folder!r} matches no folder"))
    return out


def check_state(cfg):
    """Findings about the folder for derived data (only when the metadata cache is on)."""
    if not cfg.metadata_cache:
        return []
    out, d = [], os.path.realpath(cfg.state_dir)
    for name, ac in cfg.accounts.items():
        repo = os.path.realpath(ac.repo_path)
        try:
            if os.path.commonpath([d, repo]) == repo:
                out.append((FAIL, f"state_dir {cfg.state_dir} is inside the repository of account "
                                  f"{name}: the server never writes into a repository"))
        except ValueError:
            pass
    ancestor = d
    while not os.path.exists(ancestor) and os.path.dirname(ancestor) != ancestor:
        ancestor = os.path.dirname(ancestor)
    if not os.access(ancestor, os.W_OK | os.X_OK):
        out.append((FAIL, f"metadata cache is on but {cfg.state_dir} cannot be created or written "
                          f"(no write access to {ancestor})"))
    else:
        free = shutil.disk_usage(ancestor).free
        present = [f for f in os.listdir(d) if f.endswith(".meta.sqlite")] if os.path.isdir(d) else []
        used = sum(os.path.getsize(os.path.join(d, f)) for f in present)
        out.append((OK, f"metadata cache is on: state_dir {cfg.state_dir} ({free / 2**30:.1f} GB free"
                        + (f", {used / 2**20:.1f} MB used by {len(present)} cache file(s)" if present else "")
                        + ")"))
    return out


def check_bind(cfg):
    out = []
    for port, tls in listeners_for(cfg):
        try:
            with socket.create_server((cfg.host, port)):
                pass
            out.append((OK, f"can listen on {cfg.host}:{port}"))
        except OSError as e:
            out.append((FAIL, f"cannot listen on {cfg.host}:{port}: {e.strerror or e} "
                              "(already in use, perhaps by the running server?)"))
    return out


def run_check_config(path, strict=False, bind=False, out=print):
    """--check-config: validate everything without starting the server or touching a repository.

    Exit status: 0 no failures (warnings allowed unless --strict), 1 failures (or warnings with
    --strict), 2 the configuration file could not be read.
    """
    try:
        cfg = load_config(path)
    except SystemExit as e:
        out(f"  {FAIL:<4}  configuration: {e.code}")
        out("0 checks passed; the configuration could not be read")
        return 2
    out(f"  {OK:<4}  configuration {path} is valid: {len(cfg.accounts)} account(s)")
    findings = check_tls(cfg) + check_passwords(cfg) + check_accounts(cfg) + check_state(cfg)
    if bind:
        findings += check_bind(cfg)
    for level, text in findings:
        out(f"  {level:<4}  {text}")
    counts = Counter(level for level, _ in findings)
    counts[OK] += 1                     # the configuration line above
    out(f"{sum(counts.values())} checks: {counts[OK]} OK, {counts[WARN]} WARN, {counts[FAIL]} FAIL")
    if counts[FAIL] or (strict and counts[WARN]):
        return 1
    return 0


def startup_checks(cfg):
    """Run at normal startup: warnings are logged, failures stop the server with a clear message.
    (Passwords are checked by build_accounts, so they are not repeated here.)"""
    failures = []
    for level, text in check_tls(cfg, startup=True) + check_accounts(cfg, startup=True):
        if level == WARN:
            log.warning("startup check: %s", text)
        elif level == FAIL:
            failures.append(text)
    for level, text in check_state(cfg):         # the cache never stops the server: warnings only
        if level in (WARN, FAIL):
            log.warning("startup check: %s", text)
    if failures:
        raise SystemExit("startup check failed:\n  " + "\n  ".join(failures))


async def serve(cfg, accounts):
    auth_gate = asyncio.Semaphore(2)        # at most 2 scrypt computations at once
    dummy_hash = hash_password(os.urandom(16).hex())
    writers = set()   # open client connections, closed on shutdown
    # Threads for blocking work (SQLite, file reads, MIME parsing), so that one client's big
    # FETCH or SEARCH does not stall the others. Separate from the default executor, which
    # password hashing uses, so a login flood cannot starve readers (or the other way round).
    executor = ThreadPoolExecutor(max_workers=WORKER_THREADS, thread_name_prefix="imapd")
    stats = Stats()
    caches = [a.backend.meta for a in accounts.values() if a.backend.meta is not None]

    def stats_line():
        line = stats.line(len(writers))
        if caches:
            line += (f" meta_hits={sum(c.hits for c in caches)} "
                     f"meta_misses={sum(c.misses for c in caches)} "
                     f"meta_writes={sum(c.writes for c in caches)} "
                     f"meta_errors={sum(c.errors for c in caches)}")
        return line
    throttle = LoginThrottle(cfg.login_fail_limit, cfg.login_fail_window, cfg.login_block_seconds,
                             cfg.no_throttle_networks)

    async def handle(r, w):
        peer = w.get_extra_info("peername")
        stats.connections += 1
        if not peer_allowed(cfg, peer[0]):
            stats.rejected["not_allowed"] += 1
            log.warning("rejected connection from %s (not in allow_networks)", peer[0])
            w.close()
            return
        if throttle.blocked_for(peer[0]):
            stats.rejected["throttled"] += 1
            log.debug("rejected connection from %s (blocked after failed logins)", peer[0])
            try:
                w.write(b"* BYE Too many failed logins; try again later\r\n")
                await asyncio.wait_for(w.drain(), 5)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                pass
            w.close()
            return
        if cfg.max_connections and len(writers) >= cfg.max_connections:
            stats.rejected["max_connections"] += 1
            log.warning("rejected connection from %s (max_connections = %d reached)",
                        peer[0], cfg.max_connections)
            try:
                w.write(b"* BYE Too many connections\r\n")
                await asyncio.wait_for(w.drain(), 5)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                pass
            w.close()
            return
        log.info("connection from %s", peer)
        writers.add(w)
        try:
            await Session(r, w, accounts, cfg, auth_gate, dummy_hash, executor,
                          stats, throttle).run()
        finally:
            writers.discard(w)

    ctx = None
    if cfg.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cfg.cert, cfg.key or None)

    listeners = [(port, ctx if tls else None) for port, tls in listeners_for(cfg)]
    servers = []
    for port, lctx in listeners:
        servers.append(await asyncio.start_server(handle, cfg.host, port, ssl=lctx))
        log.info("listening on %s:%d (%s), %d account(s)", cfg.host, port,
                 "TLS" if lctx else "plaintext", len(accounts))
        if not lctx:
            log.warning("port %d is unencrypted: passwords and mail cross the network in clear text",
                        port)
    for a in accounts.values():
        log.info("account %s: mailbox %s, UIDVALIDITY %d, %d hidden-folder pattern(s)",
                 a.name, a.backend.mailbox, a.backend.uidvalidity, len(a.backend.hide))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):   # Ctrl-C and `systemctl stop`
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:               # e.g. Windows
            pass
    if hasattr(signal, "SIGUSR1"):                 # `kill -USR1 <pid>` writes the statistics now
        try:
            loop.add_signal_handler(signal.SIGUSR1, lambda: log.info(stats_line()))
        except NotImplementedError:
            pass
    stats_task = None
    if cfg.stats_interval:
        async def stats_loop():
            while True:
                await asyncio.sleep(cfg.stats_interval)
                log.info(stats_line())
        stats_task = asyncio.ensure_future(stats_loop())
    await stop.wait()
    if stats_task:
        stats_task.cancel()
        log.info(stats_line())                     # final figures
    log.info("shutting down (%d open connection(s))", len(writers))
    for server in servers:
        server.close()
    for w in list(writers):
        w.close()
    try:
        await asyncio.wait_for(asyncio.gather(*(sv.wait_closed() for sv in servers)), 5)
    except asyncio.TimeoutError:
        log.warning("some connections did not close within 5 seconds")
    executor.shutdown(wait=False, cancel_futures=True)


def main():
    ap = argparse.ArgumentParser(description="Read-only multi-account IMAP server for "
                                             "local mail repositories (Gmail API or IMAP importer)")
    ap.add_argument("--config", default=DEFAULT_CONFIG,
                    help="path to the .ini file (default: imap_archive_server.ini beside the script)")
    ap.add_argument("--set-password", metavar="LOGIN",
                    help="create or change the password for an account, then exit")
    ap.add_argument("--password-stdin", action="store_true",
                    help="with --set-password: read the password from one line of standard input "
                         "instead of prompting (for scripts)")
    ap.add_argument("--verify", action="store_true",
                    help="check every message file against its recorded size/SHA-256, then exit")
    ap.add_argument("--build-cache", action="store_true",
                    help="fill the metadata cache for every message, then exit; resumable, safe while "
                         "the server runs (the server only uses it when [server] metadata_cache is on)")
    ap.add_argument("--account", metavar="LOGIN",
                    help="with --verify or --build-cache: only this account")
    ap.add_argument("--check-config", action="store_true",
                    help="validate the .ini, accounts, repositories, TLS and passwords, then exit "
                         "(exit 0: no failures, 1: failures, 2: configuration unreadable)")
    ap.add_argument("--strict", action="store_true", help="with --check-config: warnings fail too")
    ap.add_argument("--check-bind", action="store_true",
                    help="with --check-config: also try to open the listening ports (fails if the "
                         "server is already running on them)")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = ap.parse_args()
    if (args.strict or args.check_bind) and not args.check_config:
        ap.error("--strict and --check-bind only apply with --check-config")
    if args.password_stdin and not args.set_password:
        ap.error("--password-stdin only applies with --set-password")
    if args.check_config:
        sys.exit(run_check_config(args.config, args.strict, args.check_bind))
    cfg = load_config(args.config)
    logging.basicConfig(level=logging.DEBUG if args.verbose else getattr(logging, cfg.log_level),
                        filename=cfg.log_file or None,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.set_password:
        sys.exit(set_password_cmd(cfg, args.set_password, args.password_stdin))
    if args.verify:
        accounts = build_accounts(cfg, with_passwords=False)
        names = [args.account.strip().lower()] if args.account else list(accounts)
        for n in names:
            if n not in accounts:
                raise SystemExit(f"no such account {n!r}; configured: {', '.join(accounts)}")
        rc = 0
        for n in names:
            print(f"== {n} ({accounts[n].backend.mailbox}) ==")
            rc |= verify(accounts[n].backend)
        sys.exit(rc)
    if args.build_cache:
        sys.exit(build_cache_cmd(cfg, args.account))
    accounts = build_accounts(cfg, with_passwords=True)
    startup_checks(cfg)
    attach_caches(cfg, accounts)
    try:
        asyncio.run(serve(cfg, accounts))
    except KeyboardInterrupt:   # Ctrl-C before the signal handlers were installed
        pass


if __name__ == "__main__":
    main()
