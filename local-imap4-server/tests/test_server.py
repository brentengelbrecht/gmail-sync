"""Black-box tests for imap_archive_server.py.  Run from the project directory:

    python3 -m unittest discover -s tests -v

Standard library only.  Each test class starts the real server as a subprocess against a
synthetic repository, so nothing outside a temporary directory is touched.
"""
import hashlib
import imaplib
import os
import random
import re
import shutil
import socket
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import Client, ServerProc, SERVER_PY          # noqa: E402
from repo_factory import (build_imap_importer_repo, build_repo, multipart_message,   # noqa: E402
                          simple_message)
import mime_corpus                                                    # noqa: E402

PASSWORD = "correct horse battery"


def basic_messages():
    return [
        # 1
        dict(raw=simple_message(1, "Hello world"), folders=["INBOX", "Archive"], read=True,
             date="2024-07-17T09:44:25+00:00"),
        # 2
        dict(raw=simple_message(2, "Quarterly report", "dave@example.com",
                                "the zebra crossed the road"),
             folders=["INBOX"], starred=True, date="2024-08-01T00:00:00+00:00"),
        # 3
        dict(raw=multipart_message(3), folders=["INBOX"], date="2023-01-15T10:00:00+00:00"),
        # 4: RFC 2047 subject, non-ASCII folder
        dict(raw=simple_message(4, "=?utf-8?q?Caf=C3=A9_au_lait?="),
             folders=["R\u00e9unions/2023"]),
        # 5: hidden by hide_folders
        dict(raw=simple_message(5, "spam"), folders=["[Gmail]/Spam"]),
    ]


class Base(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        for s in getattr(cls, "servers", []):
            s.stop()
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    @classmethod
    def make_tmp(cls):
        cls.tmp = tempfile.mkdtemp(prefix="imapd-tests-")
        cls.servers = []
        return cls.tmp

    @classmethod
    def start(cls, accounts, server_opts=None, **kw):
        """kw: auth_opts, logging_opts, tls_opts (see ServerProc)."""
        s = ServerProc(accounts, server_opts, tmp=tempfile.mkdtemp(dir=cls.tmp), **kw).start()
        cls.servers.append(s)
        return s

    def client(self, srv=None, login="me"):
        c = Client((srv or self.srv).port)
        self.addCleanup(c.close)
        if login:
            c.login(login, PASSWORD)
        return c


class ProtocolTests(Base):
    """Read-only IMAP behaviour that must not change."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        cls.ids = build_repo(cls.repo, basic_messages())
        cls.repo2 = os.path.join(tmp, "other")
        build_repo(cls.repo2, [dict(raw=simple_message(1, "other mailbox"), folders=["Other"])],
                   application="imap-local-repository", schema_version=1,
                   mailbox="other@example.org", created_at="2025-01-02T03:04:05+00:00")
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {"hide_folders": "[[]Gmail]*"}),
                             "other": (cls.repo2, PASSWORD, {})})

    def test_greeting_and_capability(self):
        c = self.client(login=None)
        self.assertTrue(c.greeting.startswith(b"* OK [CAPABILITY IMAP4rev1 "))
        r = c.cmd("CAPABILITY")
        self.assertIn(b"IMAP4rev1", r.blob)
        self.assertTrue(r.ok())
        caps = r.blob.decode().split()[2:]
        for token in ("UNSELECT", "LITERAL+", "NAMESPACE", "ID", "CHILDREN", "ESEARCH", "SORT", "WITHIN",
                      "STATUS=SIZE", "BINARY", "LIST-EXTENDED", "LIST-STATUS"):
            self.assertIn(token, caps)
        self.assertNotIn("SPECIAL-USE", caps)               # account-specific: only after login
        self.assertNotIn("X-GM-EXT-1", caps)

    def test_list_status_select(self):
        c = self.client()
        r = c.cmd('LIST "" "*"')
        names = r.blob.decode()
        for n in ("INBOX", "Archive", "&AFI-"[:0] + "R&AOk-unions/2023"):
            self.assertIn(n, names)
        self.assertNotIn("Spam", names, "hide_folders must hide [Gmail]/Spam")
        self.assertIn("(\\Noselect)", c.cmd('LIST "" ""').blob.decode())
        r = c.cmd("STATUS INBOX (MESSAGES UIDNEXT UNSEEN UIDVALIDITY)")
        self.assertIn(b"MESSAGES 3", r.blob)
        self.assertIn(b"UIDNEXT 4", r.blob)
        self.assertIn(b"UNSEEN 2", r.blob)
        r = c.cmd("SELECT INBOX")
        self.assertTrue(r.ok())
        self.assertIn("[READ-ONLY]", r.text)
        self.assertIn(b"3 EXISTS", r.blob)
        self.assertIn(b"UIDVALIDITY", r.blob)
        self.assertEqual(c.cmd("SELECT Nope").status, "NO")
        self.assertEqual(c.cmd("SELECT [Gmail]/Spam").status, "NO")

    def test_fetch_metadata(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        r = c.cmd("UID FETCH 1:* (FLAGS RFC822.SIZE INTERNALDATE)")
        text = r.blob.decode()
        self.assertIn("FLAGS (\\Seen)", text)
        self.assertIn("FLAGS (\\Flagged)", text)
        self.assertIn("FLAGS ()", text)
        self.assertIn('INTERNALDATE "17-Jul-2024 09:44:25 +0000"', text)
        size = len(simple_message(1, "Hello world"))
        self.assertIn(f"RFC822.SIZE {size}", text)

    def test_body_is_served_byte_for_byte(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        for uid, raw in ((1, simple_message(1, "Hello world")), (3, multipart_message(3))):
            r = c.cmd(f"UID FETCH {uid} (BODY.PEEK[])")
            got = r.literal("BODY[]")
            self.assertEqual(got, raw)
            self.assertEqual(hashlib.sha256(got).hexdigest(), hashlib.sha256(raw).hexdigest())
        r = c.cmd("UID FETCH 1 (RFC822)")
        self.assertEqual(r.literal("RFC822"), simple_message(1, "Hello world"))

    def test_header_sections_and_partial(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        raw = simple_message(2, "Quarterly report", "dave@example.com", "the zebra crossed the road")
        head, _, body = raw.partition(b"\r\n\r\n")
        r = c.cmd("UID FETCH 2 (BODY.PEEK[HEADER])")
        self.assertEqual(r.literal("BODY[HEADER]"), head + b"\r\n\r\n")
        r = c.cmd("UID FETCH 2 (BODY.PEEK[TEXT])")
        self.assertEqual(r.literal("BODY[TEXT]"), body + b"\r\n\r\n"[:0])
        r = c.cmd("UID FETCH 2 (BODY.PEEK[HEADER.FIELDS (From Subject)])")
        got = r.literal("BODY[HEADER.FIELDS (From Subject)]")
        self.assertIn(b"From: dave@example.com", got)
        self.assertIn(b"Subject: Quarterly report", got)
        self.assertNotIn(b"Message-ID", got)
        r = c.cmd("UID FETCH 2 (BODY.PEEK[HEADER.FIELDS.NOT (From Subject)])")
        got = r.literal("BODY[HEADER.FIELDS.NOT (From Subject)]")
        self.assertIn(b"Message-ID", got)
        self.assertNotIn(b"Subject:", got)
        r = c.cmd("UID FETCH 2 (BODY.PEEK[]<0.10>)")
        self.assertEqual(r.literal("BODY[]<0>"), raw[:10])

    def test_multipart_sections_and_structure(self):
        # Characterisation test: pins the current output for a simple multipart message so
        # that a future rewrite of the MIME code can be compared against it.
        c = self.client()
        c.cmd("EXAMINE INBOX")
        r = c.cmd("UID FETCH 3 (BODYSTRUCTURE ENVELOPE)")
        text = r.blob.decode()
        self.assertIn('"MIXED"', text)
        self.assertIn('("TEXT" "PLAIN"', text)
        self.assertIn('("APPLICATION" "OCTET-STREAM"', text)
        self.assertIn('"multipart 3"', text)
        self.assertEqual(c.cmd("UID FETCH 3 (BODY.PEEK[1])").literal("BODY[1]"), b"hello 3")
        att = c.cmd("UID FETCH 3 (BODY.PEEK[2])").literal("BODY[2]")
        self.assertTrue(att.startswith(b"QUJDREVG"))
        mime = c.cmd("UID FETCH 3 (BODY.PEEK[2.MIME])").literal("BODY[2.MIME]")
        self.assertIn(b"Content-Transfer-Encoding: base64", mime)
        self.assertEqual(c.cmd("UID FETCH 3 (BODY.PEEK[9])").literal("BODY[9]"), b"")

    def test_envelope_decodes_nothing_and_quotes_safely(self):
        c = self.client()
        c.cmd("SELECT \"R&AOk-unions/2023\"")
        r = c.cmd("UID FETCH 4 (ENVELOPE)")
        self.assertIn(b"=?utf-8?q?Caf=C3=A9_au_lait?=", r.blob)

    def test_search(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")

        def uids(crit):
            r = c.cmd(f"UID SEARCH {crit}")
            self.assertTrue(r.ok(), r.line)
            line = [x for x in r.blob.decode().splitlines() if x.startswith("* SEARCH")][0]
            return [int(x) for x in line.split()[2:]]
        self.assertEqual(uids("ALL"), [1, 2, 3])
        self.assertEqual(uids("SEEN"), [1])
        self.assertEqual(uids("UNSEEN"), [2, 3])
        self.assertEqual(uids("FLAGGED"), [2])
        self.assertEqual(uids("FROM dave"), [2])
        self.assertEqual(uids("SUBJECT hello"), [1])
        self.assertEqual(uids("BODY zebra"), [2])
        self.assertEqual(uids("TEXT zebra"), [2])
        self.assertEqual(uids("OR SEEN FLAGGED"), [1, 2])
        self.assertEqual(uids("NOT SEEN"), [2, 3])
        self.assertEqual(uids("(UNSEEN FROM carol)"), [3])
        self.assertEqual(uids("SINCE 1-Aug-2024"), [2])
        self.assertEqual(uids("BEFORE 1-Jan-2024"), [3])
        self.assertEqual(uids("ON 17-Jul-2024"), [1])
        self.assertEqual(uids("UID 2:3"), [2, 3])
        self.assertEqual(uids("LARGER 1500"), [3])
        self.assertEqual(uids("HEADER Message-ID <2@example.com>"), [2])
        self.assertEqual(uids("CHARSET UTF-8 SUBJECT report"), [2])
        r = c.cmd("SEARCH SUBJECT report")          # message numbers, not UIDs
        self.assertIn(b"* SEARCH 2", r.blob)
        self.assertEqual(c.cmd("SEARCH FROBNICATE").status, "BAD")

    def test_search_header_with_empty_string_requires_the_header(self):
        # RFC 3501: an empty string matches every message that *has* that header.
        c = self.client()
        c.cmd("EXAMINE INBOX")
        r = c.cmd('UID SEARCH HEADER X-No-Such-Header ""')
        self.assertIn(b"* SEARCH\r\n", r.blob)
        r = c.cmd('UID SEARCH HEADER Subject ""')
        self.assertIn(b"* SEARCH 1 2 3", r.blob)

    def test_write_commands_are_refused(self):
        c = self.client()
        c.cmd("SELECT INBOX")
        for text in ("STORE 1 +FLAGS (\\Seen)", "UID STORE 1 +FLAGS (\\Seen)", "COPY 1 Archive",
                     "EXPUNGE", "CREATE foo", "DELETE foo", "RENAME a b"):
            r = c.cmd(text)
            self.assertEqual(r.status, "NO", text)
            self.assertIn("READ-ONLY", r.text)

    def test_accounts_are_isolated(self):
        c = self.client(login="other")
        names = c.cmd('LIST "" "*"').blob.decode()
        self.assertIn("Other", names)
        self.assertNotIn("INBOX", names)
        self.assertEqual(c.cmd("SELECT INBOX").status, "NO")

    def test_state_machine(self):
        c = self.client(login=None)
        self.assertEqual(c.cmd("SELECT INBOX").status, "NO")
        self.assertEqual(c.cmd("FETCH 1 (FLAGS)").status, "NO")
        self.assertEqual(c.cmd("LIST \"\" \"*\"").status, "NO")
        self.assertEqual(c.cmd("XYZZY").status, "BAD")
        c.login("me", PASSWORD)
        self.assertEqual(c.cmd("FETCH 1 (FLAGS)").status, "NO")        # nothing selected
        self.assertEqual(c.cmd(f"LOGIN me {PASSWORD}").status, "BAD")  # no second login
        self.assertTrue(c.cmd("SELECT INBOX").ok())
        self.assertTrue(c.cmd("CLOSE").ok())
        self.assertEqual(c.cmd("FETCH 1 (FLAGS)").status, "NO")
        r = c.cmd("LOGOUT")
        self.assertIn(b"* BYE", r.blob)

    def test_login_with_literal_password(self):
        c = self.client(login=None)
        c.send(f"a LOGIN me {{{len(PASSWORD)}}}\r\n")
        self.assertTrue(c.f.readline().startswith(b"+"))
        c.send(PASSWORD + "\r\n")
        self.assertTrue(c.read_until("a").ok())

    def test_imaplib_end_to_end(self):
        m = imaplib.IMAP4("127.0.0.1", self.srv.port)
        m.login("me", PASSWORD)
        self.assertEqual(m.select("INBOX", readonly=True)[0], "OK")
        typ, data = m.uid("FETCH", "1", "(BODY.PEEK[])")
        self.assertEqual(data[0][1], simple_message(1, "Hello world"))
        typ, data = m.uid("SEARCH", None, "UNSEEN")
        self.assertEqual(data[0].split(), [b"2", b"3"])
        m.logout()


class GenericImapRepositoryTests(Base):
    """Repositories written by the generic IMAP importer (Yahoo, Dovecot, Outlook.com over OAuth...).

    The layout differs from the Gmail one: no gm_id, files named <sha256>.eml, a per-folder
    delimiter, and importer-only tables the server ignores.
    """

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        msgs = [
            dict(raw=simple_message(1, "Hello world"), folders=["INBOX", "Archive"], read=True),
            dict(raw=simple_message(2, "Quarterly report", "dave@example.com", "zebra"),
                 folders=["INBOX"], starred=True, flags="\\Answered"),
            dict(raw=multipart_message(3), folders=["Sent Items"]),
        ]
        cls.slash = os.path.join(tmp, "slash")
        build_imap_importer_repo(cls.slash, msgs)
        cls.dot = os.path.join(tmp, "dot")      # Dovecot-style namespace: '.' separates levels
        build_imap_importer_repo(cls.dot, [
            dict(raw=simple_message(1), folders=["INBOX", "INBOX.Sent"]),
            dict(raw=simple_message(2), folders=["INBOX.Projects.Travel"])], delimiter=".")
        cls.srv = cls.start({"me": (cls.slash, PASSWORD, {}), "dot": (cls.dot, PASSWORD, {})})

    def test_list_select_fetch_search(self):
        c = self.client()
        names = c.cmd('LIST "" "*"').blob.decode()
        for n in ("INBOX", "Archive", "Sent Items"):
            self.assertIn(n, names)
        self.assertIn(b"MESSAGES 2", c.cmd("STATUS INBOX (MESSAGES UNSEEN)").blob)
        self.assertTrue(c.cmd("EXAMINE INBOX").ok())
        r = c.cmd("UID FETCH 1:* (FLAGS INTERNALDATE RFC822.SIZE)")
        self.assertIn("FLAGS (\\Seen)", r.blob.decode())
        self.assertIn('INTERNALDATE "17-Jul-2024 09:44:25 +0000"', r.blob.decode())
        self.assertEqual(c.cmd("UID FETCH 1 (BODY.PEEK[])").literal("BODY[]"),
                         simple_message(1, "Hello world"))
        self.assertIn(b"* SEARCH 2", c.cmd("UID SEARCH BODY zebra").blob)
        self.assertIn(b"* SEARCH 2", c.cmd("UID SEARCH FLAGGED").blob)
        c.cmd('SELECT "Sent Items"')
        self.assertEqual(c.cmd("UID FETCH 3 (BODY.PEEK[1])").literal("BODY[1]"), b"hello 3")

    def test_verify_uses_sha256_for_generic_repositories(self):
        r = self.srv.run("--verify")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("0 problem(s)", r.stdout)

    def test_folder_with_dot_delimiter_is_listed_as_stored(self):
        # The delimiter the IMAP importer stored for the folders is reported, so the hierarchy is
        # visible to clients (it used to be listed with '/', which made 'INBOX.Sent' look flat).
        c = self.client(login="dot")
        names = c.cmd('LIST "" "*"').blob.decode()
        self.assertIn('(\\HasChildren) "." "INBOX"', names)
        self.assertIn('(\\HasNoChildren) "." "INBOX.Sent"', names)
        self.assertIn('(\\Noselect \\HasChildren) "." "INBOX.Projects"', names)
        self.assertTrue(c.cmd("SELECT INBOX.Sent").ok())


class InboxCaseTests(Base):
    """INBOX is case-insensitive (RFC 3501 6.3.1); every other folder name stays an exact match.

    Yahoo and Outlook.com archives store the folder as 'Inbox', so a standard client's
    'SELECT INBOX' used to answer 'NO no such mailbox'.
    """

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        five = [dict(raw=simple_message(i), folders=["Inbox"], read=True) for i in range(1, 6)]
        other = [dict(raw=simple_message(10), folders=["Sent"]),
                 dict(raw=simple_message(11), folders=["Inboxes"])]
        cls.mixed_case = os.path.join(tmp, "mixed")
        build_imap_importer_repo(cls.mixed_case, five + other)
        cls.both = os.path.join(tmp, "both")             # two spellings stored side by side
        build_imap_importer_repo(cls.both, [dict(raw=simple_message(1), folders=["INBOX"]),
                                            dict(raw=simple_message(2), folders=["INBOX"]),
                                            dict(raw=simple_message(3), folders=["Inbox"])])
        cls.upper = os.path.join(tmp, "upper")           # Gmail style, already 'INBOX'
        build_repo(cls.upper, basic_messages())
        cls.srv = cls.start({"mixed": (cls.mixed_case, PASSWORD, {}),
                             "both": (cls.both, PASSWORD, {}),
                             "upper": (cls.upper, PASSWORD, {}),
                             "hidden": (cls.mixed_case, PASSWORD, {"hide_folders": "Inbox"})})

    def test_every_spelling_of_inbox_opens_the_stored_folder(self):
        c = self.client(login="mixed")
        for name in ("INBOX", "inbox", "Inbox", "iNbOx"):
            for cmd in ("SELECT", "EXAMINE"):
                r = c.cmd(f"{cmd} {name}")
                self.assertTrue(r.ok(), f"{cmd} {name}: {r.line}")
                self.assertIn(b"5 EXISTS", r.blob)
        r = c.cmd("STATUS INBOX (MESSAGES UNSEEN)")
        self.assertIn(b'* STATUS "INBOX" (MESSAGES 5 UNSEEN 0)', r.blob)   # echoes the request
        self.assertEqual(c.cmd("UID FETCH 1 (BODY.PEEK[])").status, "OK")

    def test_list_shows_the_stored_name_and_finds_it_by_any_spelling(self):
        c = self.client(login="mixed")
        full = c.cmd('LIST "" "*"').blob.decode()
        self.assertIn('"Inbox"', full)              # reported as stored, not renamed
        self.assertNotIn('"INBOX"', full)
        for pat in ("INBOX", "inbox", "Inbox"):
            r = c.cmd(f'LIST "" "{pat}"').blob.decode()
            self.assertEqual(r.strip(), '* LIST (\\HasNoChildren) "/" "Inbox"', pat)
        self.assertEqual(c.cmd('LIST "" "Inb*"').blob.decode().count("LIST"), 2)   # Inbox, Inboxes
        self.assertEqual(c.cmd('LIST "" "INB*"').blob.decode().strip(), "")        # wildcards unchanged

    def test_other_names_stay_exact(self):
        c = self.client(login="mixed")
        for name in ("sent", "SENT", "Inbo", "Inboxes2", '"Inbox "', "inboxes"):
            self.assertEqual(c.cmd(f"SELECT {name}").status, "NO", name)
        self.assertTrue(c.cmd("SELECT Sent").ok())
        self.assertTrue(c.cmd("SELECT Inboxes").ok())
        self.assertEqual(c.cmd("SELECT \u0131nbox").status, "NO")      # dotless i is not an I

    def test_exact_spelling_wins_when_two_are_stored(self):
        c = self.client(login="both")
        self.assertIn(b"2 EXISTS", c.cmd("SELECT INBOX").blob)
        self.assertIn(b"1 EXISTS", c.cmd("SELECT Inbox").blob)
        self.assertIn(b"2 EXISTS", c.cmd("SELECT inbox").blob)          # first in sort order

    def test_inbox_unchanged_when_already_upper_case(self):
        c = self.client(login="upper")
        self.assertIn(b"3 EXISTS", c.cmd("SELECT INBOX").blob)
        self.assertIn(b"3 EXISTS", c.cmd("SELECT inbox").blob)

    def test_hide_folders_still_hides_the_resolved_folder(self):
        c = self.client(login="hidden")
        for name in ("INBOX", "Inbox", "inbox"):
            self.assertEqual(c.cmd(f"SELECT {name}").status, "NO", name)
        self.assertEqual(c.cmd('LIST "" "INBOX"').blob, b"")


class AuthTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        repo = os.path.join(tmp, "me")
        build_repo(repo, basic_messages())
        cls.srv = cls.start({"me": (repo, PASSWORD, {})})

    def test_bad_login_then_three_failures_close_the_connection(self):
        c = self.client(login=None)
        t0 = time.time()
        r = c.cmd("LOGIN me wrong")
        self.assertEqual(r.status, "NO")
        self.assertIn("AUTHENTICATIONFAILED", r.text)
        self.assertGreaterEqual(time.time() - t0, 0.9)         # failed logins are delayed
        c.cmd("LOGIN nobody wrong")
        r = c.cmd("LOGIN me wrong")
        self.assertIn(b"* BYE", r.blob)
        self.assertEqual(c.read_eof(5), b"")

    def test_login_is_case_insensitive_and_password_is_not_logged(self):
        c = self.client(login=None)
        self.assertTrue(c.cmd(f'LOGIN ME "{PASSWORD}"').ok())
        self.assertNotIn(PASSWORD, self.srv.log())


class RobustnessTests(Base):
    """Timeouts, limits and protocol abuse.  Needs the options added with this test suite."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        build_repo(cls.repo, basic_messages())

    def srv_with(self, **opts):
        return self.start({"me": (self.repo, PASSWORD, {})}, opts)

    def test_unauthenticated_connection_is_dropped_after_login_timeout(self):
        srv = self.srv_with(login_timeout=1, idle_timeout=30)
        c = self.client(srv, login=None)
        t0 = time.time()
        data = c.read_eof(10)
        self.assertIn(b"* BYE", data)
        self.assertLess(time.time() - t0, 5)

    def test_authenticated_connection_is_dropped_after_idle_timeout(self):
        srv = self.srv_with(login_timeout=30, idle_timeout=2)
        c = self.client(srv)
        t0 = time.time()
        data = c.read_eof(10)
        self.assertIn(b"* BYE", data)
        self.assertGreaterEqual(time.time() - t0, 1.5)
        self.assertLess(time.time() - t0, 6)

    def test_activity_resets_the_idle_timer(self):
        srv = self.srv_with(login_timeout=30, idle_timeout=2)
        c = self.client(srv)
        for _ in range(4):
            time.sleep(1.0)
            self.assertTrue(c.cmd("NOOP").ok())       # 4 s in total, never idle for 2 s

    def test_slow_literal_does_not_defeat_the_timeout(self):
        srv = self.srv_with(login_timeout=1, idle_timeout=30)
        c = self.client(srv, login=None)
        c.send("a LOGIN me {50}\r\n")
        self.assertTrue(c.f.readline().startswith(b"+"))
        c.send("only a few bytes")          # ...and then nothing
        self.assertIn(b"* BYE", c.read_eof(10))

    def test_connection_limit(self):
        srv = self.srv_with(max_connections=2)
        a, b = self.client(srv, login=None), self.client(srv, login=None)
        c = Client(srv.port)
        self.addCleanup(c.close)
        self.assertIn(b"BYE", c.greeting)
        self.assertEqual(c.read_eof(5), b"")
        a.close()
        time.sleep(0.5)
        d = Client(srv.port)
        self.addCleanup(d.close)
        self.assertTrue(d.greeting.startswith(b"* OK"))

    def test_overlong_command_line_closes_only_that_connection(self):
        srv = self.srv_with()
        c = self.client(srv, login=None)
        c.send(b"a NOOP " + b"x" * 200_000 + b"\r\n")
        self.assertIn(b"BYE", c.read_eof(10))
        self.assertTrue(self.client(srv).cmd("NOOP").ok())      # the server is still fine

    def test_oversized_synchronising_literal_is_refused_without_desync(self):
        srv = self.srv_with()
        c = self.client(srv, login=None)
        c.send("a LOGIN me {999999999}\r\n")
        r = c.read_until("a")
        self.assertEqual(r.status, "NO")                 # no "+" was sent, so no data follows
        self.assertTrue(c.cmd("NOOP").ok())              # the connection is still in sync

    def test_oversized_non_synchronising_literal_closes_the_connection(self):
        srv = self.srv_with()
        c = self.client(srv, login=None)
        c.send("a LOGIN me {999999999+}\r\n")
        self.assertIn(b"BYE", c.read_eof(10))

    def test_garbage_does_not_kill_the_server(self):
        srv = self.srv_with()
        c = self.client(srv, login=None)
        c.send(b"\xff\xfe\x00\x01 \x02\r\n)))\r\n\r\na\r\nb LOGIN\r\n")
        time.sleep(0.5)
        c.close()
        self.assertTrue(self.client(srv).cmd("NOOP").ok())

    def test_abrupt_disconnect_mid_fetch_is_harmless(self):
        srv = self.srv_with()
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        c.send("x FETCH 1:* (BODY.PEEK[])\r\n")
        c.s.shutdown(socket.SHUT_RDWR)
        c.close()
        self.assertTrue(self.client(srv).cmd("NOOP").ok())


class DamagedArchiveTests(Base):
    """Missing and corrupted message files are reported, not fatal."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        build_repo(cls.repo, [dict(raw=simple_message(n, body="needle"), folders=["INBOX"])
                              for n in (1, 2, 3)])
        shard = os.path.join(cls.repo, "messages", "000001")
        os.remove(os.path.join(shard, "00000002.eml"))                     # message 2: missing
        path = os.path.join(shard, "00000003.eml")                          # message 3: same size,
        with open(path, "rb") as f:                                         # one byte changed
            data = bytearray(f.read())
        data[-5] ^= 0x01
        with open(path, "wb") as f:
            f.write(bytes(data))
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})

    def test_missing_file_gives_NO_after_the_earlier_responses(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        r = c.cmd("FETCH 1:3 (BODY.PEEK[])")
        self.assertEqual(r.status, "NO")
        self.assertIn("No such file", r.text)
        self.assertEqual(r.blob.count(b" FETCH ("), 1)                      # message 1 was sent
        self.assertTrue(c.cmd("FETCH 1 (FLAGS)").ok())                      # session still fine
        self.assertEqual(c.cmd("SEARCH BODY needle").status, "NO")
        self.assertEqual(c.cmd("SEARCH SEEN").status, "OK")                 # metadata-only: fine

    def test_corrupt_file_is_logged_but_still_served(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        r = c.cmd("UID FETCH 3 (BODY.PEEK[])")
        self.assertTrue(r.ok())
        self.assertIn(b"Subject: message 3", r.blob)
        time.sleep(0.2)
        self.assertIn("INTEGRITY MISMATCH uid=3", self.srv.log())

    def test_verify_command_reports_problems(self):
        r = self.srv.run("--verify")
        self.assertEqual(r.returncode, 1)
        self.assertIn("MISSING", r.stdout)
        self.assertIn("SHA256", r.stdout)
        self.assertIn("checked 3 messages, 2 problem(s)", r.stdout)


class TlsTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.cert, cls.key = os.path.join(tmp, "c.pem"), os.path.join(tmp, "k.pem")
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-keyout", cls.key, "-out", cls.cert, "-days", "2", "-subj",
                            "/CN=localhost"], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            raise unittest.SkipTest("openssl command not available")
        repo = os.path.join(tmp, "me")
        build_repo(repo, [dict(raw=multipart_message(n, parts=3, part_size=200_000),
                               folders=["INBOX"]) for n in (1, 2, 3)])
        cls.srv = cls.start({"me": (repo, PASSWORD, {})}, tls_opts={"cert": cls.cert, "key": cls.key})

    @classmethod
    def start(cls, accounts, server_opts=None, tls_opts=None):
        s = ServerProc(accounts, server_opts, tmp=tempfile.mkdtemp(dir=cls.tmp),
                       tls_opts=tls_opts).start()
        cls.servers.append(s)
        return s

    def test_implicit_tls_login_and_large_fetch(self):
        c = Client(self.srv.port, tls=True)
        self.addCleanup(c.close)
        c.login("me", PASSWORD)
        c.cmd("EXAMINE INBOX")
        r = c.cmd("FETCH 1:3 (BODY.PEEK[])")
        self.assertTrue(r.ok())
        self.assertEqual(r.blob.count(b" FETCH ("), 3)
        self.assertGreater(len(r.blob), 1_000_000)

    def test_plaintext_client_on_tls_port_does_not_hurt(self):
        s = socket.create_connection(("127.0.0.1", self.srv.port))
        s.sendall(b"a1 NOOP\r\n")
        s.close()
        c = Client(self.srv.port, tls=True)
        self.addCleanup(c.close)
        self.assertTrue(c.cmd("NOOP").status in ("NO", "OK"))


class ShutdownTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "big")
        build_repo(cls.repo, [dict(raw=multipart_message(i, parts=4, part_size=3000),
                                   folders=["INBOX"]) for i in range(1, 2001)])

    def _terminated_while(self, work):
        srv = self.start({"me": (self.repo, PASSWORD, {})})
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        work(c)
        time.sleep(0.3)
        t0 = time.time()
        srv.proc.send_signal(signal.SIGTERM)
        rc = srv.proc.wait(15)
        self.assertLess(time.time() - t0, 10)
        return rc

    def test_sigterm_with_idle_client(self):
        self.assertEqual(self._terminated_while(lambda c: None), 0)

    def test_sigterm_during_a_big_fetch(self):
        rc = self._terminated_while(lambda c: c.send("x FETCH 1:* (ENVELOPE BODYSTRUCTURE)\r\n"))
        self.assertEqual(rc, 0)


def parse_stats(line):
    """'stats: uptime=3s commands=NOOP:3,UID_FETCH:2 ...' -> {'uptime': '3s', ...}; the
    comma-separated counters are turned into dicts of ints."""
    out = {}
    for tok in line.split()[1:]:
        k, _, v = tok.partition("=")
        out[k] = v
    for k in ("commands", "rejected", "errors"):
        out[k] = {} if out.get(k, "-") == "-" else {a: int(b) for a, b in
                                                   (x.rsplit(":", 1) for x in out[k].split(","))}
    return out


def stats_lines(srv):
    return [l for l in srv.log().splitlines() if " stats: uptime=" in l]


def wait_for(cond, timeout=8.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


class StatsAndSlowCommandTests(Base):
    """Counters ('stats:' log line, SIGUSR1) and the slow-command warning."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        build_repo(cls.repo, basic_messages())

    def srv_with(self, **logging_opts):
        return self.start({"me": (self.repo, PASSWORD, {})}, logging_opts=logging_opts)

    @unittest.skipUnless(hasattr(signal, "SIGUSR1"), "needs SIGUSR1")
    def test_sigusr1_writes_exact_counters_without_any_content(self):
        srv = self.srv_with(stats_interval=0)
        c = self.client(srv)                                    # LOGIN ok
        for _ in range(3):
            c.cmd("NOOP")
        c.cmd('SELECT "Secret Folder Name"')                    # fails: no such mailbox
        c.cmd("EXAMINE INBOX")
        c.cmd("UID FETCH 1:2 (FLAGS)")
        c.cmd("UID FETCH 1 (BODY.PEEK[])")
        c.cmd("XYZZY secret-argument")                          # unknown command
        c.cmd("SEARCH " + "(" * 150 + "ALL" + ")" * 150)        # parser limit
        before = len(stats_lines(srv))
        srv.proc.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: len(stats_lines(srv)) > before))
        line = stats_lines(srv)[-1]
        st = parse_stats(line[line.index("stats:"):])
        self.assertEqual(st["logins_ok"], "1")
        self.assertEqual(st["logins_failed"], "0")
        self.assertEqual(st["open"], "1")
        self.assertEqual(st["commands"], {"LOGIN": 1, "NOOP": 3, "SELECT": 1, "EXAMINE": 1,
                                          "UID_FETCH": 2, "(unknown)": 1, "SEARCH": 1})
        self.assertEqual(st["errors"], {"parser_limit": 1})
        self.assertGreater(int(st["bytes_sent"]), 300)
        for secret in ("Secret Folder Name", "secret-argument", PASSWORD, "127.0.0.1"):
            self.assertNotIn(secret, line.split("stats:")[1], secret)

    def test_periodic_stats_line_and_final_line_at_shutdown(self):
        srv = self.srv_with(stats_interval=1)
        c = self.client(srv)
        c.cmd("NOOP")
        self.assertTrue(wait_for(lambda: len(stats_lines(srv)) >= 2, 10))
        c.close()
        srv.stop()
        lines = stats_lines(srv)
        self.assertGreaterEqual(len(lines), 3)               # two periodic ones and the final one
        self.assertLess(srv.log().index(lines[-1]), srv.log().index("shutting down"))

    def test_no_stats_lines_by_default(self):
        srv = self.srv_with()
        self.client(srv).cmd("NOOP")
        time.sleep(1.2)
        srv.stop()
        self.assertEqual(stats_lines(srv), [])

    def test_failed_login_and_rejections_are_counted(self):
        srv = self.start({"me": (self.repo, PASSWORD, {})}, {"max_connections": 1},
                         logging_opts={"stats_interval": 0})
        time.sleep(0.5)             # let the server finish with the readiness probe's connection
        c = self.client(srv, login=None)
        self.assertEqual(c.cmd("LOGIN me wrong").status, "NO")
        extra = Client(srv.port)
        self.addCleanup(extra.close)
        self.assertIn(b"BYE", extra.greeting)
        srv.proc.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: stats_lines(srv)))
        line = stats_lines(srv)[-1]
        st = parse_stats(line[line.index("stats:"):])
        self.assertEqual((st["logins_failed"], st["rejected"]), ("1", {"max_connections": 1}))
        self.assertGreaterEqual(int(st["connections"]), 2)    # includes the startup readiness probe

    def test_slow_command_warning_has_tag_and_command_only(self):
        srv = self.srv_with(slow_command_seconds="0.0001")
        c = self.client(srv)
        c.cmd('SELECT "Secret Folder Name"')
        c.cmd("EXAMINE INBOX")
        c.cmd("UID FETCH 1 (BODY.PEEK[])")
        uid_fetch = r"WARNING slow command: t\d+ UID FETCH took [\d.]+ s \(account me, peer 127\.0\.0\.1\)"
        # the warning is written just after the reply is sent, so give the server a moment
        self.assertTrue(wait_for(lambda: re.search(uid_fetch, srv.log())), srv.log())
        log = srv.log()
        self.assertRegex(log, r"slow command: t\d+ LOGIN took")
        for secret in ("Secret Folder Name", PASSWORD):
            self.assertNotIn(secret, log)

    def test_no_slow_warning_for_fast_commands_by_default(self):
        srv = self.srv_with()
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        c.cmd("UID FETCH 1:3 (ENVELOPE)")
        self.assertNotIn("slow command", srv.log())

    def test_slow_command_can_be_switched_off(self):
        srv = self.srv_with(slow_command_seconds=0)
        self.client(srv).cmd("EXAMINE INBOX")
        self.assertNotIn("slow command", srv.log())


class ParserLimitTests(Base):
    """Deep nesting and huge commands get a protocol error, never a traceback or a stall."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        build_repo(cls.repo, [dict(raw=simple_message(i), folders=["INBOX"], read=bool(i % 2))
                              for i in range(1, 3001)])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})

    def sel(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        return c

    def test_nesting_up_to_the_limit_works_and_beyond_is_refused(self):
        c = self.sel()
        ok = c.cmd("SEARCH " + "(" * 100 + "SEEN" + ")" * 100)
        self.assertTrue(ok.ok(), ok.line)
        self.assertTrue(ok.blob.startswith(b"* SEARCH 1 3 5 7"))
        for depth in (101, 500, 30000):
            r = c.cmd("SEARCH " + "(" * depth + "SEEN" + ")" * depth)
            self.assertEqual(r.status, "BAD", depth)
            self.assertIn("nested too deeply", r.text)
        self.assertTrue(c.cmd("NOOP").ok())

    def test_not_and_or_chains_are_limited_too(self):
        c = self.sel()
        self.assertTrue(c.cmd("SEARCH " + "NOT " * 100 + "SEEN").ok())
        r = c.cmd("SEARCH " + "NOT " * 101 + "SEEN")
        self.assertEqual((r.status, "nested too deeply" in r.text), ("BAD", True))
        r = c.cmd("SEARCH " + "NOT " * 15000 + "SEEN")
        self.assertEqual(r.status, "BAD")
        r = c.cmd("SEARCH " + "OR " * 5000 + "SEEN " * 5001)
        self.assertEqual(r.status, "BAD")
        self.assertTrue(c.cmd("NOOP").ok())

    def test_too_many_items(self):
        c = self.sel()
        r = c.cmd("SEARCH " + "ALL " * 10001)
        self.assertEqual((r.status, r.text.startswith("command too complex")), ("BAD", True))
        r = c.cmd("SEARCH " + "ALL " * 9000)           # large but within the limit: just works
        self.assertTrue(r.ok(), r.line)

    def test_fetch_items_nesting(self):
        c = self.sel()
        r = c.cmd("FETCH 1 " + "(" * 30000 + "FLAGS" + ")" * 30000)
        self.assertEqual(r.status, "BAD")

    def test_no_traceback_in_the_log(self):
        c = self.sel()
        c.cmd("SEARCH " + "(" * 5000 + "ALL" + ")" * 5000)
        c.cmd("SEARCH " + "NOT " * 5000 + "ALL")
        time.sleep(0.2)
        self.assertNotIn("Traceback", self.srv.log())
        self.assertNotIn("RecursionError", self.srv.log())

    def test_a_long_message_set_is_answered_quickly_and_correctly(self):
        c = self.sel()
        uids = list(range(2, 6001, 2))                  # 3000 non-adjacent elements, about 17 KB
        t0 = time.time()
        r = c.cmd("UID FETCH " + ",".join(map(str, uids)) + " (FLAGS)")
        self.assertTrue(r.ok(), r.line)
        self.assertEqual(r.blob.count(b" FETCH ("), 1500)       # only even UIDs up to 3000 exist
        self.assertLess(time.time() - t0, 3)
        r = c.cmd("UID FETCH 5:3,1,2:2,10:* (UID)")             # reversed, repeated, open-ended
        got = sorted(int(m) for m in re.findall(rb"UID (\d+)", r.blob))
        self.assertEqual(got, [1, 2, 3, 4, 5] + list(range(10, 3001)))


class LoginThrottleTests(Base):
    """Per-IP blocking after repeated failed logins. Each failed login takes about a second."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "me")
        build_repo(cls.repo, basic_messages())

    def srv_with(self, **auth):
        return self.start({"me": (self.repo, PASSWORD, {})}, auth_opts=auth,
                          logging_opts={"stats_interval": 0})

    def fail(self, c, n=1):
        for _ in range(n):
            self.assertEqual(c.cmd("LOGIN me wrong").status, "NO")

    def test_ip_is_blocked_after_the_limit_across_connections(self):
        srv = self.srv_with(login_fail_limit=3, login_fail_window=60, login_block_seconds=60)
        a = self.client(srv, login=None)
        self.fail(a, 2)
        b = self.client(srv, login=None)                  # a second connection counts too
        r = b.cmd("LOGIN me wrong")
        self.assertIn(b"* BYE", r.blob)                    # third failure: the IP is now blocked
        c = Client(srv.port)                               # new connection from the same IP
        self.addCleanup(c.close)
        t0 = time.time()
        self.assertIn(b"BYE Too many failed logins", c.greeting)
        self.assertEqual(c.read_eof(5), b"")
        self.assertLess(time.time() - t0, 1)
        self.assertIn("blocking 127.0.0.1 for 60 s after 3 failed logins within 60 s", srv.log())

    def test_a_connection_already_open_cannot_log_in_once_blocked(self):
        srv = self.srv_with(login_fail_limit=2, login_fail_window=60, login_block_seconds=60)
        open_early = self.client(srv, login=None)
        a = self.client(srv, login=None)
        self.fail(a, 1)
        b = self.client(srv, login=None)
        self.assertIn(b"* BYE", b.cmd("LOGIN me wrong").blob)   # second failure blocks the IP
        t0 = time.time()
        r = open_early.cmd(f'LOGIN me "{PASSWORD}"')            # even the right password: refused
        self.assertEqual(r.status, "NO")
        self.assertIn(b"BYE", r.blob)
        self.assertLess(time.time() - t0, 1)                    # and without any hashing delay

    def test_block_expires(self):
        srv = self.srv_with(login_fail_limit=2, login_fail_window=60, login_block_seconds=2)
        a = self.client(srv, login=None)
        self.fail(a, 2)
        self.assertIn(b"BYE", Client(srv.port).greeting)
        time.sleep(2.2)
        c = self.client(srv)                                    # logs in normally again
        self.assertTrue(c.cmd("NOOP").ok())
        self.assertIn("login block on 127.0.0.1 has ended", srv.log())

    def test_success_resets_the_count(self):
        srv = self.srv_with(login_fail_limit=3, login_fail_window=60, login_block_seconds=60)
        a = self.client(srv, login=None)
        self.fail(a, 2)
        a.login("me", PASSWORD)                                 # success clears the two failures
        b = self.client(srv, login=None)
        self.fail(b, 2)                                         # would be the 4th without the reset
        self.assertTrue(self.client(srv).cmd("NOOP").ok())      # still not blocked

    def test_exempt_network_is_never_blocked(self):
        srv = self.srv_with(login_fail_limit=2, login_fail_window=60, login_block_seconds=60,
                            no_throttle_networks="127.0.0.0/8")
        a = self.client(srv, login=None)
        self.fail(a, 2)
        b = self.client(srv, login=None)
        self.fail(b, 1)
        self.assertTrue(self.client(srv).cmd("NOOP").ok())

    def test_limit_zero_switches_throttling_off(self):
        srv = self.srv_with(login_fail_limit=0)
        a = self.client(srv, login=None)
        self.fail(a, 2)
        b = self.client(srv, login=None)
        self.fail(b, 2)
        self.assertTrue(self.client(srv).cmd("NOOP").ok())

    def test_failures_outside_the_window_do_not_count(self):
        srv = self.srv_with(login_fail_limit=2, login_fail_window=1, login_block_seconds=60)
        a = self.client(srv, login=None)
        self.fail(a, 1)
        time.sleep(1.5)
        b = self.client(srv, login=None)
        self.fail(b, 1)                                         # the first one has aged out
        self.assertTrue(self.client(srv).cmd("NOOP").ok())

    @unittest.skipUnless(hasattr(signal, "SIGUSR1"), "needs SIGUSR1")
    def test_throttled_connections_are_counted(self):
        srv = self.srv_with(login_fail_limit=2, login_fail_window=60, login_block_seconds=60)
        a = self.client(srv, login=None)
        self.fail(a, 1)
        b = self.client(srv, login=None)
        b.cmd("LOGIN me wrong")
        Client(srv.port).close()
        srv.proc.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: stats_lines(srv)))
        line = stats_lines(srv)[-1]
        st = parse_stats(line[line.index("stats:"):])
        self.assertEqual(st["rejected"], {"throttled": 1})
        self.assertEqual(st["logins_failed"], "2")
        self.assertNotIn(PASSWORD, srv.log())


class CheckConfigTests(Base):
    """--check-config, and the checks that run at startup."""

    @classmethod
    def setUpClass(cls):
        cls.make_tmp()

    def setup_repo(self, name="me", **kw):
        path = os.path.join(self.tmp, f"{name}-{time.time_ns()}")
        build_repo(path, basic_messages(), **kw)
        return path

    def conf(self, accounts=None, server_opts=None, **kw):
        accounts = accounts or {"me": (self.setup_repo(), PASSWORD, {})}
        return ServerProc(accounts, server_opts, tmp=tempfile.mkdtemp(dir=self.tmp), **kw)

    def check(self, srv, *flags):
        r = srv.run("--check-config", *flags)
        return r.returncode, r.stdout

    def test_good_configuration(self):
        rc, out = self.check(self.conf())
        self.assertEqual(rc, 0, out)
        self.assertIn("OK    account me: gmail-local-repository, 4 folder(s), 5 message(s)", out)
        self.assertIn("password file has a valid hash for all 1 account(s)", out)
        self.assertIn("0 FAIL", out)
        self.assertNotIn("FAIL  ", out)

    def test_two_repository_types_side_by_side(self):
        imap = os.path.join(self.tmp, "imap-repo")
        build_imap_importer_repo(imap, [dict(raw=simple_message(1), folders=["Inbox"])])
        srv = self.conf({"me": (self.setup_repo(), PASSWORD, {}), "yahoo": (imap, PASSWORD, {})})
        rc, out = self.check(srv)
        self.assertEqual(rc, 0, out)
        self.assertIn("account yahoo: imap-local-repository, 1 folder(s), 1 message(s)", out)

    def test_nothing_is_started_or_written(self):
        srv = self.conf()
        repo = srv.ini and os.path.dirname(srv.ini)
        before = sorted(os.listdir(repo))
        self.check(srv, "--check-bind")
        self.assertEqual(sorted(os.listdir(repo)), before)

    def test_missing_repository_fails(self):
        srv = self.conf({"me": (os.path.join(self.tmp, "no-such-repo"), PASSWORD, {})})
        rc, out = self.check(srv)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  account me:", out)

    def test_unsupported_repository_fails(self):
        repo = self.setup_repo()
        with open(os.path.join(repo, "repository.json"), "w") as f:
            f.write('{"application": "something-else", "schema_version": 1}')
        rc, out = self.check(self.conf({"me": (repo, PASSWORD, {})}))
        self.assertEqual(rc, 1)
        self.assertIn("unrecognised repository application", out)

    def test_database_missing_something_the_server_reads_fails(self):
        repo = self.setup_repo()
        db = sqlite3.connect(os.path.join(repo, "repository.db"))
        db.execute("ALTER TABLE folder_messages RENAME TO folder_messages_old")
        db.execute("ALTER TABLE messages RENAME COLUMN is_starred TO starred")
        db.commit()
        db.close()
        rc, out = self.check(self.conf({"me": (repo, PASSWORD, {})}))
        self.assertEqual(rc, 1)
        self.assertIn("folder_messages", out)
        self.assertIn("messages.is_starred", out)

    def test_password_problems(self):
        srv = self.conf({"me": (self.setup_repo(), PASSWORD, {}),
                         "other": (self.setup_repo(), PASSWORD, {})})
        with open(srv.pw, encoding="utf-8") as f:
            lines = [l for l in f if not l.startswith("other:")]
        with open(srv.pw, "w", encoding="utf-8") as f:
            f.writelines(lines)
        rc, out = self.check(srv)
        self.assertEqual(rc, 1)
        self.assertIn("no password set for: other", out)
        os.remove(srv.pw)
        rc, out = self.check(srv)
        self.assertEqual(rc, 1)
        self.assertIn("password file not found", out)

    def test_warnings_pass_unless_strict(self):
        srv = self.conf({"me": (self.setup_repo(), PASSWORD, {"hide_folders": "No*Such"})})
        os.chmod(srv.pw, 0o644)
        rc, out = self.check(srv)
        self.assertEqual(rc, 0, out)
        self.assertIn("WARN  account me: hide_folders pattern 'No*Such' matches no folder", out)
        self.assertIn("is readable by other users", out)
        rc, out = self.check(srv, "--strict")
        self.assertEqual(rc, 1)

    def test_plaintext_on_the_network_is_a_warning_loopback_is_not(self):
        rc, out = self.check(self.conf(server_opts={"host": "0.0.0.0"}))
        self.assertIn("WARN  plaintext listener on 0.0.0.0:", out)
        rc, out = self.check(self.conf())
        self.assertIn("OK    plaintext listener on 127.0.0.1:", out)

    def test_unreadable_configuration_exits_with_2(self):
        srv = self.conf()
        with open(srv.ini, "a", encoding="utf-8") as f:
            f.write("\n[no_such_section]\nbogus_option = 1\n")
        r = srv.run("--check-config")
        self.assertIn("unknown section [no_such_section]", r.stdout + r.stderr)
        self.assertEqual(r.returncode, 2)
        r = subprocess.run([sys.executable, SERVER_PY, "--config", "/no/such.ini", "--check-config"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("config file not found", r.stdout)

    def test_password_stdin_sets_a_password_without_prompting(self):
        srv = self.conf()
        r = srv.run("--set-password", "me", "--password-stdin", input="a brand new password\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("saved hashed password for me", r.stdout)
        srv.start()
        self.addCleanup(srv.stop)
        c = Client(srv.port)
        self.addCleanup(c.close)
        self.assertTrue(c.cmd('LOGIN me "a brand new password"').ok())
        c2 = Client(srv.port)
        self.addCleanup(c2.close)
        self.assertEqual(c2.cmd(f'LOGIN me "{PASSWORD}"').status, "NO")           # the old one is gone

    def test_password_stdin_refuses_an_empty_line_and_misuse(self):
        srv = self.conf()
        r = srv.run("--set-password", "me", "--password-stdin", input="\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("password must not be empty", r.stderr + r.stdout)
        r = srv.run("--password-stdin")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only applies with --set-password", r.stderr)

    def test_flags_without_check_config_are_rejected(self):
        r = self.conf().run("--strict")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only apply with --check-config", r.stderr)

    def test_check_bind_reports_a_port_in_use(self):
        srv = self.conf()
        self.assertEqual(self.check(srv, "--check-bind")[0], 0)      # free: fine
        srv.start()
        self.addCleanup(srv.stop)
        rc, out = self.check(srv, "--check-bind")                    # now the server holds it
        self.assertEqual(rc, 1)
        self.assertIn("FAIL  cannot listen on", out)

    def _make_cert(self, name, days=365):
        cert, key = os.path.join(self.tmp, f"{name}.pem"), os.path.join(self.tmp, f"{name}.key")
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                            "-out", cert, "-days", str(days), "-subj", "/CN=localhost"],
                           check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("openssl command not available")
        return cert, key

    def test_tls_certificate_checks(self):
        cert, key = self._make_cert("good")
        other_cert, other_key = self._make_cert("other")
        srv = self.conf(tls_opts={"cert": cert, "key": key})
        rc, out = self.check(srv)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"OK    TLS certificate and key load; certificate valid until 20\d\d-")
        srv = self.conf(tls_opts={"cert": cert, "key": other_key})          # key of another cert
        rc, out = self.check(srv)
        self.assertEqual(rc, 1)
        self.assertIn("TLS certificate and key cannot be loaded", out)
        srv = self.conf(tls_opts={"cert": os.path.join(self.tmp, "gone.pem"), "key": key})
        rc, out = self.check(srv)
        self.assertEqual(rc, 1)
        self.assertIn("TLS certificate file not found", out)

    def test_certificate_expiry_warning_and_expired_message(self):
        cert, key = self._make_cert("soon", days=10)
        srv = self.conf(tls_opts={"cert": cert, "key": key})
        rc, out = self.check(srv)
        self.assertEqual(rc, 0)                                             # a warning, not a failure
        self.assertRegex(out, r"WARN  TLS certificate expires in \d+ days")
        import importlib.util
        spec = importlib.util.spec_from_file_location("imapd_for_check", SERVER_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cfg = mod.load_config(srv.ini)
        from datetime import datetime, timedelta, timezone
        later = datetime.now(timezone.utc) + timedelta(days=400)
        self.assertTrue(any("EXPIRED" in t for lvl, t in mod.check_tls(cfg, now=later) if lvl == "WARN"))

    def test_startup_refuses_a_repository_the_server_cannot_read(self):
        repo = self.setup_repo()
        db = sqlite3.connect(os.path.join(repo, "repository.db"))
        db.execute("ALTER TABLE folder_messages RENAME TO folder_messages_old")
        db.commit()
        db.close()
        srv = self.conf({"me": (repo, PASSWORD, {})})
        r = subprocess.run([sys.executable, SERVER_PY, "--config", srv.ini], capture_output=True,
                           text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("startup check failed", r.stderr)
        self.assertIn("folder_messages", r.stderr)

    def test_startup_logs_warnings_and_still_starts(self):
        srv = self.conf({"me": (self.setup_repo(), PASSWORD, {"hide_folders": "No*Such"})})
        srv.start()
        self.addCleanup(srv.stop)
        self.assertIn("startup check: account me: hide_folders pattern 'No*Such' matches no folder",
                      srv.log())
        self.assertTrue(Client(srv.port).greeting.startswith(b"* OK"))


class MimeScannerTests(unittest.TestCase):
    """The offset-based MIME scanner (scan_mime) and the part numbering built on it."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("imapd_for_mime", SERVER_PY)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.corpus = mime_corpus.corpus()

    # ---- helpers ------------------------------------------------------------------------
    def paths(self, root):
        out = []

        def rec(parts, prefix):
            for i, p in enumerate(parts, 1):
                out.append((prefix + [i], p))
                if p.children is not None or p.embedded is not None:
                    rec(self.mod.sub_parts(p), prefix + [i])
        rec(self.mod.message_parts(root), [])
        return out

    def check_tree(self, raw, e, lo, hi, where="root"):
        self.assertTrue(lo <= e.start <= e.hdr_end <= e.end <= hi, (where, lo, e.start, e.hdr_end, e.end, hi))
        self.assertIs(e.raw, raw)
        if e.children is not None:
            prev = e.hdr_end
            for k, c in enumerate(e.children):
                self.assertGreaterEqual(c.start, prev, f"{where}/{k} overlaps the previous part")
                self.check_tree(raw, c, e.hdr_end, e.end, f"{where}/{k}")
                prev = c.end
        if e.embedded is not None:
            self.assertEqual((e.embedded.start, e.embedded.end), (e.hdr_end, e.end))
            self.check_tree(raw, e.embedded, e.hdr_end, e.end, where + "/msg")

    def check_expected(self, raw, e, exp, where="root"):
        self.assertEqual(raw[e.start:e.hdr_end], exp["header"], where + " header")
        self.assertEqual(raw[e.hdr_end:e.end], exp["body"], where + " body")
        if exp["children"] is None:
            self.assertIsNone(e.children, where)
        else:
            self.assertEqual(len(e.children or []), len(exp["children"]), where + " part count")
            for k, (c, ce) in enumerate(zip(e.children, exp["children"])):
                self.check_expected(raw, c, ce, f"{where}/{k}")
        if exp["embedded"] is None:
            self.assertIsNone(e.embedded, where)
        else:
            self.check_expected(raw, e.embedded, exp["embedded"], where + "/msg")

    def flatten(self, e):
        out = [(e.msg.get_content_maintype(), e.msg.get_content_subtype())]
        for c in e.children or []:
            out += self.flatten(c)
        if e.embedded is not None:
            out += self.flatten(e.embedded)
        return out

    # ---- tests --------------------------------------------------------------------------
    def test_offsets_are_consistent_on_every_corpus_message(self):
        for name, raw in self.corpus:
            with self.subTest(name):
                self.check_tree(raw, self.mod.scan_mime(raw), 0, len(raw))

    def test_scanner_reports_exactly_what_was_built(self):
        for seed in range(300):
            raw, exp = mime_corpus.generate(random.Random(seed))
            with self.subTest(seed=seed):
                root = self.mod.scan_mime(raw)
                self.check_tree(raw, root, 0, len(raw))
                self.check_expected(raw, root, exp)

    def test_scanner_agrees_with_the_email_parser_on_the_shape(self):
        import email
        for seed in range(300):
            raw, _ = mime_corpus.generate(random.Random(seed))
            theirs = [(p.get_content_maintype(), p.get_content_subtype())
                      for p in email.message_from_bytes(raw).walk()]
            self.assertEqual(self.flatten(self.mod.scan_mime(raw)), theirs, f"seed {seed}")

    def test_part_sizes_equal_the_bytes_that_fetch_returns(self):
        mod = self.mod
        for name, raw in self.corpus + [(f"gen{n}",) + (mime_corpus.generate(random.Random(n))[0],) for n in range(60)]:
            L = mod.Loaded(raw)
            for path, part in self.paths(L.tree):
                spec = ".".join(map(str, path))
                got = mod.section_data(L, spec)
                self.assertEqual(len(got), part.size, (name, spec))
                self.assertEqual(got.count(b"\n"), part.lines, (name, spec))
                self.assertEqual(got, raw[part.hdr_end:part.end], (name, spec))
                self.assertEqual(mod.section_data(L, spec + ".MIME"), raw[part.start:part.hdr_end], (name, spec))

    def test_damaged_messages_never_crash_the_scanner_or_the_fetch_code(self):
        mod = self.mod
        rnd = random.Random(2026)
        seeds = [raw for _, raw in self.corpus] + [mime_corpus.generate(random.Random(n))[0] for n in range(40)]
        for i in range(2500):
            raw = rnd.choice(seeds)
            for _ in range(rnd.randint(1, 4)):
                op = rnd.randrange(7)
                a = rnd.randrange(len(raw) + 1)
                b = min(len(raw), a + rnd.randint(0, 80))
                if op == 0:
                    raw = raw[:a]
                elif op == 1:
                    raw = raw[:a] + raw[b:]
                elif op == 2:
                    raw = raw[:a] + bytes(rnd.randrange(256) for _ in range(rnd.randint(1, 6))) + raw[a:]
                elif op == 3:
                    raw = raw[:b] + raw[a:b] + raw[b:]
                elif op == 4:
                    raw = raw.replace(b"\r\n", b"\n")
                elif op == 5:
                    raw = raw[:a] + rnd.choice([b"\r\n--BND--\r\n", b"\n--B\n", b"\r--BND\r", b"\r\n\r\n"]) + raw[a:]
                else:
                    raw = raw.replace(b"boundary=", b"boundary=x", 1)
            try:
                L = mod.Loaded(raw)
                self.check_tree(raw, L.tree, 0, len(raw))
                mod.envelope(L.tree.msg)
                mod.bodystructure(L.tree, True)
                mod.bodystructure(L.tree, False)
                for spec in ("", "HEADER", "TEXT", "1", "1.MIME", "2", "2.HEADER", "2.TEXT", "1.1", "2.1.2",
                             "HEADER.FIELDS (Subject From)", "1.HEADER.FIELDS.NOT (Subject)"):
                    mod.section_data(L, spec)
            except AssertionError:
                raise
            except Exception as e:      # noqa: BLE001
                self.fail(f"mutation {i} raised {e!r} for {raw[:200]!r}")

    def test_numbering_follows_the_rfc_3501_example(self):
        mod, C = self.mod, b"\r\n"
        leaf = lambda ct, body: mime_corpus.msg(["Content-Type: " + ct], body)
        inner_alt = mime_corpus.msg(["From: x@example.com", "Subject: inner alt", 'Content-Type: multipart/alternative; boundary="ALT"'],
                                    mime_corpus.body_of("alternative", "ALT", [leaf("text/plain", b"ALT-ONE"), leaf("text/richtext", b"ALT-TWO")]))
        inner42 = mime_corpus.msg(["From: y@example.com", "Subject: message 4.2", 'Content-Type: multipart/mixed; boundary="I42"'],
                                  mime_corpus.body_of("mixed", "I42", [leaf("text/plain", b"FOUR-TWO-ONE"),
                                                                       mime_corpus.msg(['Content-Type: multipart/alternative; boundary="ALT2"'],
                                                                                       mime_corpus.body_of("alternative", "ALT2", [leaf("text/plain", b"ALT-ONE"), leaf("text/richtext", b"ALT-TWO")]))]))
        inner3 = mime_corpus.msg(["From: z@example.com", "Subject: message 3", 'Content-Type: multipart/mixed; boundary="I3"'],
                                 mime_corpus.body_of("mixed", "I3", [leaf("text/plain", b"THREE-ONE"), leaf("application/octet-stream", b"THREE-TWO")]))
        part4 = mime_corpus.msg(['Content-Type: multipart/mixed; boundary="P4"'],
                                mime_corpus.body_of("mixed", "P4", [leaf("image/gif", b"FOUR-ONE"), mime_corpus.msg(["Content-Type: message/rfc822"], inner42)]))
        raw = mime_corpus.multipart("mixed", "TOP", [leaf("text/plain", b"ONE"), leaf("application/octet-stream", b"TWO"),
                                                     mime_corpus.msg(["Content-Type: message/rfc822"], inner3), part4])
        L = mod.Loaded(raw)
        sd = lambda spec: mod.section_data(L, spec)
        head3, body3 = inner3.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n", inner3.split(b"\r\n\r\n", 1)[1]
        head42, body42 = inner42.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n", inner42.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(sd("1"), b"ONE")
        self.assertEqual(sd("2"), b"TWO")
        self.assertEqual(sd("3"), inner3)                          # the attached message, header and all
        self.assertEqual(sd("3.HEADER"), head3)                    # RFC: header of the attached message
        self.assertEqual(sd("3.TEXT"), body3)                      # RFC: text body of the attached message
        self.assertEqual(sd("3.MIME"), b"Content-Type: message/rfc822\r\n\r\n")
        self.assertEqual(sd("3.1"), b"THREE-ONE")                  # first part INSIDE the attached message
        self.assertEqual(sd("3.2"), b"THREE-TWO")
        self.assertEqual(sd("4.1"), b"FOUR-ONE")
        self.assertEqual(sd("4.1.MIME"), b"Content-Type: image/gif\r\n\r\n")
        self.assertEqual(sd("4.2"), inner42)
        self.assertEqual(sd("4.2.HEADER"), head42)
        self.assertEqual(sd("4.2.TEXT"), body42)
        self.assertEqual(sd("4.2.1"), b"FOUR-TWO-ONE")
        self.assertEqual(sd("4.2.2.1"), b"ALT-ONE")
        self.assertEqual(sd("4.2.2.2"), b"ALT-TWO")
        self.assertTrue(sd("4.2.2.MIME").startswith(b"Content-Type: multipart/alternative"))
        self.assertEqual(sd("3.3"), b"")                          # no such part
        self.assertEqual(sd("5"), b"")
        self.assertEqual(sd("3.HEADER.FIELDS (Subject)"), b"Subject: message 3\r\n\r\n")
        self.assertEqual(sd("4.2.HEADER.FIELDS.NOT (Subject)"),
                         b"From: y@example.com\r\nContent-Type: multipart/mixed; boundary=\"I42\"\r\n\r\n")

    def test_top_level_message_rfc822_has_the_attached_message_as_part_1(self):
        mod = self.mod
        inner = mime_corpus.multipart("alternative", "IN", [mime_corpus.text(b"inner plain\r\n"), mime_corpus.part("text/html", b"<p>x</p>")])
        raw = mime_corpus.msg(["From: w@example.com", "Content-Type: message/rfc822"], inner)
        L = mod.Loaded(raw)
        self.assertEqual(mod.section_data(L, "1"), inner)
        self.assertEqual(mod.section_data(L, "1.1"), b"inner plain\r\n")
        self.assertEqual(mod.section_data(L, "1.HEADER"), inner.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")
        self.assertEqual(mod.section_data(L, "1.MIME"), L.tree.header)

    def test_eight_bit_parts_are_returned_byte_for_byte(self):
        mod = self.mod
        body = b"caf\xe9 d\xe9j\xe0\r\n"
        raw = mime_corpus.multipart("mixed", "B", [mime_corpus.msg(["Content-Type: text/plain; charset=iso-8859-1",
                                                                    "Content-Transfer-Encoding: 8bit"], body)])
        L = mod.Loaded(raw)
        self.assertEqual(mod.section_data(L, "1"), body)           # used to come back re-encoded as UTF-8
        self.assertIn(b'"8BIT" %d 1' % len(body), mod.bodystructure(L.tree, False))

    def test_lf_only_messages_are_cut_correctly(self):
        mod = self.mod
        raw = mime_corpus.simple(eol=b"\n")
        L = mod.Loaded(raw)
        head, body = raw.split(b"\n\n", 1)
        self.assertEqual(mod.section_data(L, "HEADER"), head + b"\n\n")      # used to be the whole message
        self.assertEqual(mod.section_data(L, "TEXT"), body)
        self.assertIn(b'"7BIT" %d 1' % len(body), mod.bodystructure(L.tree, False))
        self.assertEqual(mod.filter_headers(head + b"\n\n", {"SUBJECT"}, False), b"Subject: simple\r\n\r\n")

    def test_boundary_lookalikes_do_not_split_parts(self):
        mod = self.mod
        raw = dict(self.corpus)["boundary-prefix-trap"]
        L = mod.Loaded(raw)
        self.assertEqual(len(L.tree.children), 2)
        self.assertIn(b"--BB is not a delimiter", mod.section_data(L, "1"))

    def test_digest_items_without_a_content_type_are_attached_messages(self):
        mod = self.mod
        raw = dict(self.corpus)["digest-default-rfc822"]
        L = mod.Loaded(raw)
        first = L.tree.children[0]
        self.assertIsNotNone(first.embedded)
        self.assertEqual(mod.section_data(L, "1.HEADER"), first.embedded.header)
        self.assertIn(b"From: a@example.com", mod.section_data(L, "1.HEADER"))
        self.assertEqual(mod.section_data(L, "1.TEXT"), b"inner text")
        self.assertIn(b'("MESSAGE" "RFC822"', mod.bodystructure(L.tree, False))
        explicit = mod.Loaded(dict(self.corpus)["digest-explicit-text"])
        self.assertIsNone(explicit.tree.children[0].embedded)          # an explicit type wins

    def test_degenerate_multiparts_stay_one_part(self):
        mod = self.mod
        for name in ("multipart-without-boundary-parameter", "multipart-boundary-never-appears", "only-closing-delimiter"):
            L = mod.Loaded(dict(self.corpus)[name])
            self.assertIsNone(L.tree.children, name)
            self.assertTrue(mod.bodystructure(L.tree, True).startswith(b'("MULTIPART"'), name)

    def test_very_deep_nesting_is_cut_off_instead_of_recursing(self):
        mod = self.mod
        L = mod.Loaded(dict(self.corpus)["nested-deeper-than-the-limit"])
        depth, e = 0, L.tree
        while e.children:
            e, depth = e.children[0], depth + 1
        self.assertEqual(depth, mod.MAX_MIME_DEPTH)
        self.assertGreater(len(mod.bodystructure(L.tree, True)), 100)


class MimeServerTests(Base):
    """MIME sections and BODYSTRUCTURE over the wire, including a message with a deep corpus."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.corpus = mime_corpus.corpus()
        cls.repo = os.path.join(tmp, "mime")
        build_repo(cls.repo, [dict(raw=raw, folders=["INBOX"]) for _, raw in cls.corpus])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})
        cls.uid = {name: i + 1 for i, (name, _) in enumerate(cls.corpus)}

    def test_every_corpus_message_answers_every_section_without_errors(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        for name, uid in self.uid.items():
            for sec in ("", "HEADER", "TEXT", "1", "1.MIME", "2.HEADER", "2.TEXT", "1.1", "2.1.1.MIME"):
                r = c.cmd(f"UID FETCH {uid} (BODY.PEEK[{sec}])")
                self.assertEqual(r.status, "OK", (name, sec, r.line))
            for item in ("BODYSTRUCTURE", "BODY", "ENVELOPE"):
                self.assertEqual(c.cmd(f"UID FETCH {uid} ({item})").status, "OK", (name, item))
        self.assertNotIn("Traceback", self.srv.log())

    def test_attached_message_sections_over_imap(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        uid = self.uid["rfc822-attachment-multipart-inside"]
        raw = dict(self.corpus)["rfc822-attachment-multipart-inside"]
        inner = raw[raw.index(b"\r\n\r\n--BND\r\nContent-Type: message/rfc822") + 4:]
        inner = inner.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--BND--", 1)[0]
        head, body = inner.split(b"\r\n\r\n", 1)
        self.assertEqual(c.cmd(f"UID FETCH {uid} (BODY.PEEK[2.HEADER])").literal("BODY[2.HEADER]"), head + b"\r\n\r\n")
        self.assertEqual(c.cmd(f"UID FETCH {uid} (BODY.PEEK[2.TEXT])").literal("BODY[2.TEXT]"), body)
        self.assertEqual(c.cmd(f"UID FETCH {uid} (BODY.PEEK[2.1])").literal("BODY[2.1]"), b"inner plain\r\n")
        self.assertEqual(c.cmd(f"UID FETCH {uid} (BODY.PEEK[2.2])").literal("BODY[2.2]"), b"<p>inner</p>")
        self.assertEqual(c.cmd(f"UID FETCH {uid} (BODY.PEEK[2.HEADER.FIELDS (Subject)])").literal(
            "BODY[2.HEADER.FIELDS (Subject)]"), b"Subject: mp alternative\r\n\r\n")

    def test_bodystructure_size_matches_the_body_returned(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        for name in ("plain-lf-only", "8bit-parts", "mixed-lf-only", "digest-default-rfc822", "rfc822-empty-body"):
            uid = self.uid[name]
            bs = c.cmd(f"UID FETCH {uid} (BODYSTRUCTURE)").blob
            body1 = c.cmd(f"UID FETCH {uid} (BODY.PEEK[1])").literal("BODY[1]")
            self.assertIn(b" %d " % len(body1), bs, name)


def meta_repo_messages():
    """A varied set of messages for the cache tests: the MIME corpus, random messages, some with
    Cc/Bcc/encoded headers, and the basic ones."""
    extra = [
        mime_corpus.msg(["From: =?utf-8?q?J=C3=BCrgen_M=C3=BCller?= <jm@example.org>", "To: a@example.com, B <b@example.com>",
                         "Cc: carol@example.com", "Bcc: hidden@example.com", "Subject: =?utf-8?q?Caf=C3=A9_au_lait?=",
                         "Message-ID: <x1@example.com>", "Content-Type: text/plain"], b"body one\r\n"),
        mime_corpus.msg(["From: alice@example.com", "To: bob@example.com", "Subject: Re: quarterly report",
                         "In-Reply-To: <x1@example.com>", "References: <x1@example.com>", "X-Custom: Hello World",
                         "X-Custom: second value", "Content-Type: text/plain"], b"body two\r\n"),
        mime_corpus.msg(["Subject: no from header at all", "Content-Type: text/plain"], b"x\r\n"),
        mime_corpus.msg(["From: broken header", "garbage without colon", "To: after-garbage@example.com"], b"y\r\n"),
        mime_corpus.msg(["From: lf@example.com", "Subject: lf only"], b"z\n", eol=b"\n"),
        mime_corpus.msg(["From: long@example.com", "Subject: a very long subject that is folded\r\n across two lines",
                         "To: t@example.com"], b"folded\r\n"),
    ]
    raws = [raw for _, raw in mime_corpus.corpus()] + [mime_corpus.generate(random.Random(n))[0] for n in range(30)] + extra
    raws += [m["raw"] for m in basic_messages()]
    return raws


META_COMMANDS = [
    "FETCH 1:* (ENVELOPE)", "FETCH 1:* (BODYSTRUCTURE)", "FETCH 1:* (BODY)", "FETCH 1:* (RFC822.HEADER)",
    "FETCH 1:* (BODY.PEEK[HEADER])", "FETCH 1:* (BODY.PEEK[MIME])",
    "FETCH 1:* (BODY.PEEK[HEADER.FIELDS (From To Subject)])", "FETCH 1:* (BODY.PEEK[HEADER.FIELDS.NOT (Message-ID Date)])",
    "FETCH 1:* (BODY.PEEK[HEADER.FIELDS (x-custom)])",
    "FETCH 1:* (ENVELOPE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (Subject)] BODY.PEEK[1] FLAGS)",
    "FETCH 1:* (BODY.PEEK[TEXT])", "FETCH 1:* (RFC822.TEXT)", "FETCH 1:* (BODY.PEEK[HEADER]<0.40>)",
    "FETCH 3:20 (BODY.PEEK[2.HEADER] BODY.PEEK[1.1])", "UID FETCH 5:60 (UID ENVELOPE)",
]
META_SEARCHES = ["ALL", "FROM alice", "FROM example.com", "FROM jurgen", "FROM \"J\u00fcrgen\"", "FROM \"\"", "FROM zzz-none",
                 "TO bob", "TO \"b@example.com\"", "CC carol", "BCC hidden", "SUBJECT report", "SUBJECT \"caf\u00e9\"",
                 "SUBJECT \"two lines\"", "SUBJECT mp", "HEADER Message-ID <x1@", "HEADER X-Custom \"hello\"",
                 "HEADER X-Custom \"\"", "HEADER X-No-Such \"\"", "HEADER Content-Type multipart", "HEADER X-Id 1",
                 "HEADER To after-garbage", "NOT FROM alice", "OR FROM alice TO bob", "(FROM example.com SUBJECT generated)",
                 "FROM alice BODY zebra", "UNSEEN SUBJECT report", "UID SEARCH FROM alice"]


META_MORE = ["SORT (FROM) UTF-8 ALL", "SORT (REVERSE DATE) UTF-8 ALL", "SORT (SUBJECT) UTF-8 ALL", "SORT (TO CC) UTF-8 ALL",
             "SORT (ARRIVAL SIZE) UTF-8 FROM alice", "UID SORT (SUBJECT DATE) UTF-8 ALL", "SEARCH SENTSINCE 1-Jan-2000",
             "SEARCH SENTBEFORE 1-Jan-2030", "SEARCH SENTON 17-Jul-2024", "SEARCH NOT SENTSINCE 1-Jan-2000",
             "SEARCH RETURN (MIN MAX COUNT ALL) FROM alice", "SEARCH SUBJECT STRASSE", "SEARCH BODY zebra"]


def run_battery(c):
    out = {}
    c.cmd("EXAMINE INBOX")
    for cmd in META_MORE:
        r = c.cmd(cmd)
        out[cmd] = (r.status, r.blob.replace(b'(TAG "t', b'(TAG "T'))
    for cmd in META_COMMANDS:
        r = c.cmd(cmd)
        out[cmd] = (r.status, r.blob)
    for crit in META_SEARCHES:
        cmd = crit if crit.startswith("UID") else "SEARCH " + crit
        r = c.cmd(cmd)
        out[cmd] = (r.status, r.blob)
    return out


class MetaCacheTests(Base):
    """The metadata cache: replies must be identical with it off, cold and warm."""

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        raws = meta_repo_messages()
        cls.n = len(raws)
        cls.gmail = os.path.join(tmp, "gmail")
        build_repo(cls.gmail, [dict(raw=r, folders=["INBOX"], read=bool(i % 3)) for i, r in enumerate(raws)])
        cls.imap = os.path.join(tmp, "imap")
        build_imap_importer_repo(cls.imap, [dict(raw=r, folders=["Inbox"], read=bool(i % 3)) for i, r in enumerate(raws)])
        cls.off = cls.start({"me": (cls.gmail, PASSWORD, {}), "yahoo": (cls.imap, PASSWORD, {})})
        cls.state = os.path.join(tmp, "state")
        cls.on = cls.start({"me": (cls.gmail, PASSWORD, {}), "yahoo": (cls.imap, PASSWORD, {})},
                           {"metadata_cache": "true", "state_dir": cls.state}, logging_opts={"stats_interval": 0})

    def battery(self, srv, login="me"):
        c = self.client(srv, login=login)
        if login == "yahoo":
            self.assertTrue(c.cmd("EXAMINE Inbox").ok())
        try:
            return run_battery(c) if login == "me" else self._battery_imap(c)
        finally:
            c.close()

    def _battery_imap(self, c):
        out = {}
        for cmd in META_COMMANDS:
            r = c.cmd(cmd)
            out[cmd] = (r.status, r.blob)
        for crit in META_SEARCHES[:12]:
            r = c.cmd("SEARCH " + crit)
            out[crit] = (r.status, r.blob)
        return out

    def counters(self, srv):
        before = len(stats_lines(srv))
        srv.proc.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: len(stats_lines(srv)) > before))
        line = stats_lines(srv)[-1]
        return parse_stats(line[line.index("stats:"):])

    def assertSameReplies(self, a, b, label):
        self.assertEqual(a.keys(), b.keys())
        for k in a:
            self.assertEqual(a[k], b[k], f"{label}: {k}")

    def test_cold_and_warm_replies_equal_the_uncached_replies(self):
        expected = self.battery(self.off)
        cold = self.battery(self.on)
        self.assertSameReplies(expected, cold, "cold")
        mid = self.counters(self.on)
        warm = self.battery(self.on)
        self.assertSameReplies(expected, warm, "warm")
        end = self.counters(self.on)
        self.assertGreater(int(end["meta_hits"]), int(mid["meta_hits"]))
        self.assertEqual(end["meta_misses"], mid["meta_misses"], "a warm run must not miss")
        self.assertEqual(end["meta_errors"], "0")
        self.assertTrue(os.path.exists(os.path.join(self.state, "me.meta.sqlite")))
        self.assertNotIn("Traceback", self.on.log())

    def test_generic_imap_repository_gives_the_same_replies(self):
        expected = self.battery(self.off, "yahoo")
        cold = self.battery(self.on, "yahoo")
        warm = self.battery(self.on, "yahoo")
        self.assertSameReplies(expected, cold, "cold")
        self.assertSameReplies(expected, warm, "warm")

    def test_the_stats_line_only_has_cache_figures_when_the_cache_is_on(self):
        self.assertIn("meta_hits", self.counters(self.on))
        self.assertNotIn("meta_hits", self.counters(self.off))

    def test_cached_entries_survive_a_restart(self):
        state = os.path.join(self.tmp, "state-restart")
        opts = {"metadata_cache": "true", "state_dir": state}
        accounts = {"me": (self.gmail, PASSWORD, {})}
        first = self.start(accounts, opts, logging_opts={"stats_interval": 0})
        c = self.client(first)
        c.cmd("EXAMINE INBOX")
        for cmd in META_COMMANDS[:3]:
            c.cmd(cmd)
        c.close()
        first.stop()
        second = self.start(accounts, opts, logging_opts={"stats_interval": 0})
        c = self.client(second)
        c.cmd("EXAMINE INBOX")
        for cmd in META_COMMANDS[:3]:
            c.cmd(cmd)
        st = self.counters(second)
        self.assertEqual(st["meta_misses"], "0")
        self.assertEqual(int(st["meta_hits"]), 3 * self.n)

    def test_metadata_is_served_from_the_cache_without_the_message_files(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        repo = os.path.join(tmp, "repo")
        build_repo(repo, [dict(raw=r, folders=["INBOX"]) for r in meta_repo_messages()[:12]])
        srv = self.start({"me": (repo, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(tmp, "st")})
        cmds = ["FETCH 1:* (ENVELOPE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (Subject)])", "SEARCH SUBJECT mp", "SEARCH FROM alice"]
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        warm = [c.cmd(x) for x in cmds]
        os.rename(os.path.join(repo, "messages"), os.path.join(tmp, "messages-gone"))
        os.makedirs(os.path.join(repo, "messages"))
        c2 = self.client(srv)
        c2.cmd("EXAMINE INBOX")
        again = [c2.cmd(x) for x in cmds]
        for a, b in zip(warm, again):
            self.assertEqual((a.status, a.blob), (b.status, b.blob))
        self.assertEqual(c2.cmd("FETCH 1 (BODY.PEEK[1])").status, "NO")     # the body still needs the file

    def test_an_entry_for_a_replaced_message_is_ignored(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        repo = os.path.join(tmp, "repo")
        build_repo(repo, [dict(raw=mime_corpus.simple(), folders=["INBOX"])])
        srv = self.start({"me": (repo, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(tmp, "st")})
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        self.assertIn(b"simple", c.cmd("FETCH 1 (ENVELOPE)").blob)          # cached now
        new = mime_corpus.simple().replace(b"Subject: simple", b"Subject: replaced")
        shard = os.path.join(repo, "messages", "000001")
        with open(os.path.join(shard, "00000001.eml"), "wb") as f:
            f.write(new)
        db = sqlite3.connect(os.path.join(repo, "repository.db"))
        db.execute("UPDATE messages SET sha256=?, message_size=?", (hashlib.sha256(new).hexdigest(), len(new)))
        db.commit()
        db.close()
        c2 = self.client(srv)
        c2.cmd("EXAMINE INBOX")
        r = c2.cmd("FETCH 1 (ENVELOPE)")
        self.assertIn(b"replaced", r.blob)
        self.assertNotIn(b"simple", r.blob)
        self.assertIn(b"replaced", c2.cmd("SEARCH SUBJECT replaced").blob + c2.cmd("FETCH 1 (BODY.PEEK[HEADER])").blob)
        self.assertEqual(c2.cmd("SEARCH SUBJECT replaced").blob.strip(), b"* SEARCH 1")

    def test_a_damaged_message_file_is_never_cached(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        repo = os.path.join(tmp, "repo")
        build_repo(repo, [dict(raw=mime_corpus.simple(), folders=["INBOX"]), dict(raw=mime_corpus.simple(body=b"two"), folders=["INBOX"])])
        path = os.path.join(repo, "messages", "000001", "00000001.eml")
        with open(path, "rb") as f:
            data = bytearray(f.read())
        data[data.index(b"simple")] ^= 0x20                          # same size, different content
        with open(path, "wb") as f:
            f.write(bytes(data))
        state = os.path.join(tmp, "st")
        srv = self.start({"me": (repo, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": state})
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        self.assertTrue(c.cmd("FETCH 1:2 (ENVELOPE BODYSTRUCTURE)").ok())
        time.sleep(0.3)
        db = sqlite3.connect(os.path.join(state, "me.meta.sqlite"))
        ids = [r[0] for r in db.execute("SELECT message_id FROM msg")]
        db.close()
        self.assertEqual(ids, [2])                                   # only the intact message

    def test_a_cache_that_cannot_be_used_never_breaks_requests(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        blocker = os.path.join(tmp, "a-file")
        open(blocker, "w").close()
        srv = self.start({"me": (self.gmail, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(blocker, "state")})
        expected = self.battery(self.off)
        self.assertSameReplies(expected, self.battery(srv), "broken cache")
        self.assertIn("metadata cache for account me is switched off for this run", srv.log())

    def test_a_damaged_cache_file_is_recreated(self):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        state = os.path.join(tmp, "st")
        os.makedirs(state)
        with open(os.path.join(state, "me.meta.sqlite"), "wb") as f:
            f.write(b"this is not an sqlite database" * 100)
        srv = self.start({"me": (self.gmail, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": state},
                         logging_opts={"stats_interval": 0})
        self.assertIn("is damaged", srv.log())
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        self.assertTrue(c.cmd("FETCH 1:5 (ENVELOPE)").ok())
        self.assertEqual(self.counters(srv)["meta_errors"], "0")

    def test_state_dir_must_not_be_inside_a_repository(self):
        srv = ServerProc({"me": (self.gmail, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(self.gmail, "state")},
                         tmp=tempfile.mkdtemp(dir=self.tmp))
        r = srv.run("--check-config")
        self.assertEqual(r.returncode, 1)
        self.assertIn("is inside the repository of account me", r.stdout)

    def test_check_config_reports_the_cache(self):
        r = ServerProc({"me": (self.gmail, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(self.tmp, "st-chk")},
                       tmp=tempfile.mkdtemp(dir=self.tmp)).run("--check-config")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"OK    metadata cache is on: state_dir .* GB free")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "st-chk")))      # checking writes nothing
        r = ServerProc({"me": (self.gmail, PASSWORD, {})}, tmp=tempfile.mkdtemp(dir=self.tmp)).run("--check-config")
        self.assertNotIn("metadata cache", r.stdout)

    def test_invalid_option_value_is_refused(self):
        srv = ServerProc({"me": (self.gmail, PASSWORD, {})}, {"metadata_cache": "false"}, tmp=tempfile.mkdtemp(dir=self.tmp))
        with open(srv.ini, encoding="utf-8") as f:
            text = f.read().replace("metadata_cache = false", "metadata_cache = maybe")
        with open(srv.ini, "w", encoding="utf-8") as f:
            f.write(text)
        r = srv.run("--check-config")
        self.assertEqual(r.returncode, 2)
        self.assertIn("metadata_cache must be true or false", r.stdout + r.stderr)


class BuildCacheTests(Base):
    @classmethod
    def setUpClass(cls):
        cls.make_tmp()

    def setup(self, n=30, **opts):
        tmp = tempfile.mkdtemp(dir=self.tmp)
        repo = os.path.join(tmp, "repo")
        build_repo(repo, [dict(raw=r, folders=["INBOX"]) for r in meta_repo_messages()[:n]])
        o = {"metadata_cache": "true", "state_dir": os.path.join(tmp, "state")}
        o.update(opts)
        return repo, ServerProc({"me": (repo, PASSWORD, {})}, o, tmp=tmp), o["state_dir"]

    def rows(self, state):
        db = sqlite3.connect(os.path.join(state, "me.meta.sqlite"))
        try:
            return db.execute("SELECT COUNT(*) FROM msg").fetchone()[0]
        finally:
            db.close()

    def test_builds_everything_then_skips_what_is_already_there(self):
        repo, srv, state = self.setup(30)
        r = srv.run("--build-cache")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("done: 30 messages, 30 built, 0 already cached, 0 failed", r.stdout)
        self.assertEqual(self.rows(state), 30)
        r = srv.run("--build-cache")
        self.assertIn("done: 30 messages, 0 built, 30 already cached, 0 failed", r.stdout)

    def test_it_is_resumable_and_picks_up_new_messages(self):
        repo, srv, state = self.setup(20)
        srv.run("--build-cache")
        db = sqlite3.connect(os.path.join(state, "me.meta.sqlite"))
        db.execute("DELETE FROM msg WHERE message_id > 12")            # as if it had been interrupted
        db.commit()
        db.close()
        r = srv.run("--build-cache")
        self.assertIn("20 messages, 8 built, 12 already cached", r.stdout)

    def test_unreadable_and_damaged_files_are_reported_and_skipped(self):
        repo, srv, state = self.setup(10)
        os.remove(os.path.join(repo, "messages", "000001", "00000003.eml"))
        path = os.path.join(repo, "messages", "000001", "00000005.eml")
        with open(path, "ab") as f:
            f.write(b"x")                                              # size no longer matches
        r = srv.run("--build-cache")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAILED", r.stdout)
        self.assertIn("00000003.eml", r.stdout)
        self.assertIn("does not match its recorded size/SHA-256", r.stdout)
        self.assertIn("10 messages, 8 built", r.stdout)
        self.assertEqual(self.rows(state), 8)

    def test_it_also_works_while_the_cache_is_switched_off_and_says_so(self):
        repo, srv, state = self.setup(5, metadata_cache="false")
        r = srv.run("--build-cache")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("5 built", r.stdout)
        self.assertIn("note: metadata_cache is off", r.stdout)
        self.assertEqual(self.rows(state), 5)

    def test_progress_is_flushed_when_the_output_is_piped(self):
        repo, srv, state = self.setup(5)
        p = subprocess.Popen([sys.executable, SERVER_PY, "--config", srv.ini, "--build-cache"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        first = p.stdout.readline()                          # arrives before the run is over
        self.assertTrue(first.startswith("== me"), first)
        p.communicate(timeout=30)

    def test_an_unusable_state_dir_is_explained(self):
        repo, srv, state = self.setup(3)
        blocker = os.path.join(srv.tmp, "a-file")
        open(blocker, "w").close()
        with open(srv.ini, encoding="utf-8") as f:
            text = f.read().replace(state, os.path.join(blocker, "state"))
        with open(srv.ini, "w", encoding="utf-8") as f:
            f.write(text)
        r = srv.run("--build-cache")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot use this cache file:", r.stdout)
        self.assertIn("can be created and written by this user", r.stdout)

    def test_one_account_only_and_unknown_account(self):
        repo, srv, state = self.setup(5)
        self.assertEqual(srv.run("--build-cache", "--account", "me").returncode, 0)
        r = srv.run("--build-cache", "--account", "nobody")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no such account", r.stderr)

    def test_a_prebuilt_cache_is_used_by_the_server_at_once(self):
        repo, srv, state = self.setup(30)
        srv.run("--build-cache")
        srv.start()
        self.addCleanup(srv.stop)
        c = Client(srv.port)
        self.addCleanup(c.close)
        c.login("me", PASSWORD)
        c.cmd("EXAMINE INBOX")
        self.assertTrue(c.cmd("FETCH 1:30 (ENVELOPE BODYSTRUCTURE)").ok())
        before = len(stats_lines(srv))
        srv.proc.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: len(stats_lines(srv)) > before))
        line = stats_lines(srv)[-1]
        st = parse_stats(line[line.index("stats:"):])
        self.assertEqual((st["meta_hits"], st["meta_misses"]), ("60", "0"))


class ConcurrencyTests(Base):
    """One client doing heavy work must not stall everybody else."""

    N = 3000

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "big")
        msgs = [dict(raw=multipart_message(i, parts=4, part_size=3000), folders=["INBOX"])
                for i in range(1, cls.N + 1)]
        build_repo(cls.repo, msgs)
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})}, {"cache_messages": 16})

    def _max_noop_latency_while(self, heavy_command):
        heavy = self.client()
        heavy.cmd("EXAMINE INBOX")
        other = self.client()
        stop, lat, started = threading.Event(), [], threading.Event()

        def probe():
            started.set()
            while not stop.is_set():
                t0 = time.time()
                other.cmd("NOOP")
                lat.append(time.time() - t0)
                time.sleep(0.02)
        th = threading.Thread(target=probe)
        th.start()
        started.wait()
        t0 = time.time()
        r = heavy.cmd(heavy_command)
        duration = time.time() - t0
        stop.set()
        th.join()
        self.assertTrue(r.ok(), r.line)
        return max(lat), duration, r

    def test_big_fetch_does_not_block_other_connections(self):
        worst, duration, r = self._max_noop_latency_while(
            "FETCH 1:* (ENVELOPE BODYSTRUCTURE BODY.PEEK[HEADER])")
        print(f"\n  FETCH took {duration:.1f}s; worst NOOP latency on another connection: "
              f"{worst * 1000:.0f} ms", file=sys.stderr)
        self.assertEqual(r.blob.count(b" FETCH ("), self.N)
        self.assertLess(worst, 0.5)

    def test_big_body_search_does_not_block_other_connections(self):
        worst, duration, r = self._max_noop_latency_while("SEARCH BODY needle-not-present")
        print(f"\n  SEARCH took {duration:.1f}s; worst NOOP latency: {worst * 1000:.0f} ms",
              file=sys.stderr)
        self.assertLess(worst, 0.5)

    def test_big_select_and_list_do_not_block_other_connections(self):
        worst, duration, r = self._max_noop_latency_while("STATUS INBOX (MESSAGES UNSEEN)")
        self.assertLess(worst, 0.5)

    def test_parallel_clients_get_consistent_answers(self):
        results, errors = [], []

        def work():
            try:
                c = self.client()
                c.cmd("EXAMINE INBOX")
                r = c.cmd("UID FETCH 1:200 (BODY.PEEK[1])")
                results.append(r.blob.count(b"hello "))
            except Exception as e:           # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=work) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(results, [200] * 6)


class UnitTests(unittest.TestCase):
    """Functions imported directly from the module."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("imap_archive_server_under_test", SERVER_PY)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_utf7_round_trip(self):
        for s in ("INBOX", "R\u00e9unions/2023", "a&b", "\u65e5\u672c\u8a9e", "[Gmail]/Sent Mail"):
            self.assertEqual(self.mod.utf7_decode(self.mod.utf7_encode(s)), s)
        self.assertEqual(self.mod.utf7_encode("R\u00e9unions"), "R&AOk-unions")

    def test_parse_set_and_in_set(self):
        r = self.mod.parse_set("1:3,7,10:*", 20)
        self.assertTrue(self.mod.in_set(2, r) and self.mod.in_set(7, r) and self.mod.in_set(20, r))
        self.assertFalse(self.mod.in_set(5, r))
        self.assertTrue(self.mod.in_set(4, self.mod.parse_set("5:3", 9)))   # 5:3 means 3:5

    def test_tokenize(self):
        t = self.mod.tokenize('1:* (FLAGS BODY.PEEK[HEADER.FIELDS (From To)]<0.100>) "a b"')
        self.assertEqual(t[0], "1:*")
        self.assertEqual(t[1], ["FLAGS", "BODY.PEEK[HEADER.FIELDS (From To)]<0.100>"])
        self.assertEqual(t[2], "a b")
        with self.assertRaises(self.mod.Err):
            self.mod.tokenize("(unbalanced")

    def test_password_hash_round_trip(self):
        h = self.mod.hash_password("s3cret")
        self.assertTrue(self.mod.check_password("s3cret", h))
        self.assertFalse(self.mod.check_password("other", h))
        self.assertFalse(self.mod.check_password("s3cret", "garbage"))

    def test_command_label_never_contains_arguments(self):
        label = getattr(self.mod, "command_label", None)
        self.assertIsNotNone(label, "module must provide command_label() for safe logging")
        self.assertEqual(label("a1 LOGIN bob hunter2"), "a1 LOGIN")
        self.assertEqual(label('a1 LOGIN bob "hunter2"'), "a1 LOGIN")
        self.assertNotIn("hunter2", label('a1 UID FETCH 1 (BODY[])'))
        self.assertEqual(label("x"), "x")
        self.assertEqual(label(""), "")

    def test_metacache_unit_behaviour(self):
        mod = self.mod
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "sub", "x.meta.sqlite")
        cache = mod.MetaCache(path, "x")
        self.assertFalse(cache.broken)
        raw = mime_corpus.simple()
        m = mod.Msg(7, "unused", len(raw), hashlib.sha256(raw).hexdigest().upper(), None)
        self.assertIsNone(cache.get(m))
        meta = mod.compute_meta(raw)
        cache.put(m, meta)
        self.assertIsNone(cache.get(m))                     # buffered until flush
        cache.flush()
        got = cache.get(m)
        self.assertEqual(got, meta)                         # sha256 compared case-insensitively
        self.assertEqual(got.cols[mod._COLUMN_NAMES.index("subject")], "simple")
        self.assertEqual(mod.zlib.decompress(got.header), raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n")
        other = mod.Msg(7, "unused", len(raw) + 1, m.sha256, None)       # a different size: stale
        self.assertIsNone(cache.get(other))
        self.assertEqual(cache.existing(), {7: (m.sha256.lower(), len(raw))})
        self.assertEqual((cache.hits, cache.writes), (1, 1))
        # another version of the cache format or of Python starts empty
        c = sqlite3.connect(path)
        c.execute("UPDATE meta SET value='0/py0.0' WHERE key='stamp'")
        c.commit()
        c.close()
        again = mod.MetaCache(path, "x")
        self.assertEqual(again.existing(), {})

    def test_metacache_is_safe_with_many_threads(self):
        mod = self.mod
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cache = mod.MetaCache(os.path.join(tmp, "t.meta.sqlite"), "t")
        msgs = []
        for i in range(120):
            raw = mime_corpus.simple(body=b"body %d" % i)
            msgs.append((mod.Msg(i + 1, "p", len(raw), hashlib.sha256(raw).hexdigest(), None), mod.compute_meta(raw)))
        errors = []

        def work(k):
            try:
                for rep in range(3):
                    for m, meta in msgs[k::6]:
                        cache.put(m, meta)
                        cache.flush()
                        self.assertEqual(cache.get(m), meta)
            except Exception as e:          # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertFalse(cache.broken)
        self.assertEqual(len(cache.existing()), 120)

    def test_python_version_check(self):
        too_old = self.mod.python_too_old
        self.assertIsNone(too_old((3, 11, 0)))
        self.assertIsNone(too_old((3, 12, 7, "final", 0)))
        self.assertIsNone(too_old((4, 0)))
        for old in ((3, 10, 14), (3, 9), (2, 7, 18)):
            msg = too_old(old)
            self.assertIn("Python 3.11", msg)
            self.assertIn(f"this is Python {old[0]}.{old[1]}", msg)
        self.assertEqual(self.mod.MIN_PYTHON, (3, 11))

    def test_server_refuses_to_start_on_an_old_python(self):
        # Fake the interpreter version before the module's first statement runs.
        code = ("import sys, runpy; sys.version_info = (3, 10, 14, 'final', 0); "
                f"runpy.run_path({SERVER_PY!r}, run_name='__main__')")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("needs Python 3.11 or later (this is Python 3.10)", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_parse_set_normalises_and_in_set_agrees_with_a_naive_scan(self):
        m = self.mod
        self.assertEqual(m.parse_set("5:3,1,2:2,10:*,9", 20), [(1, 5), (9, 20)])   # adjacent ranges merge
        self.assertEqual(m.parse_set("*", 7), [(7, 7)])
        rnd = random.Random(7)
        for _ in range(300):
            spec = ",".join(rnd.choice([str(rnd.randint(1, 60)), f"{rnd.randint(1, 60)}:{rnd.randint(1, 60)}", "*"])
                            for _ in range(rnd.randint(1, 12)))
            ranges = m.parse_set(spec, 50)
            naive = []
            for part in spec.split(","):
                a, _, b = part.partition(":")
                lo = 50 if a == "*" else int(a)
                hi = (50 if b == "*" else int(b)) if b else lo
                naive.append((min(lo, hi), max(lo, hi)))
            for v in range(0, 70):
                self.assertEqual(m.in_set(v, ranges), any(lo <= v <= hi for lo, hi in naive), (spec, v))

    def test_a_huge_message_set_is_cheap(self):
        m = self.mod
        spec = ",".join(str(i) for i in range(2, 60000, 2))          # 30,000 separate elements
        ranges = m.parse_set(spec, 100000)
        t0 = time.time()
        hits = sum(1 for v in range(1, 100001) if m.in_set(v, ranges))   # 100,000 messages
        self.assertEqual(hits, 29999)
        self.assertLess(time.time() - t0, 2)

    def test_tokenize_limits(self):
        m = self.mod
        t, depth = m.tokenize("(" * 100 + "x" + ")" * 100), 0
        while isinstance(t[0], list):
            t, depth = t[0], depth + 1
        self.assertEqual((depth, t), (100, ["x"]))
        with self.assertRaises(m.Err):
            m.tokenize("(" * 101 + "x" + ")" * 101)
        self.assertEqual(len(m.tokenize(" ".join(["a"] * 10000))), 10000)
        with self.assertRaises(m.Err):
            m.tokenize(" ".join(["a"] * 10001))
        self.assertEqual(len(m.tokenize("(a) " * 4000)), 4000)         # parentheses are not items
        self.assertEqual(m.tokenize('1 (A "b c" BODY[HEADER.FIELDS (X Y)])'),
                         ["1", ["A", "b c", "BODY[HEADER.FIELDS (X Y)]"]])

    def test_stat_name_only_uses_known_commands(self):
        n = self.mod.stat_name
        self.assertEqual(n("noop"), "NOOP")
        self.assertEqual(n("uid", ["fetch", "1"]), "UID FETCH")
        self.assertEqual(n("uid", ["bogus"]), "UID")
        self.assertEqual(n("xyzzy"), "(unknown)")
        self.assertEqual(n("__init__"), "(unknown)")

    def test_stats_line_format(self):
        st = self.mod.Stats(clock=lambda: 100.0)
        st.started = 40.0
        st.connections, st.logins_ok, st.bytes_sent = 5, 3, 1234
        st.commands.update({"UID FETCH": 2, "NOOP": 7})
        st.errors["internal"] += 1
        self.assertEqual(st.line(2),
                         "stats: uptime=60s connections=5 open=2 rejected=- logins_ok=3 logins_failed=0 "
                         "logins_throttled=0 commands=NOOP:7,UID_FETCH:2 slow_commands=0 bytes_sent=1234 "
                         "errors=internal:1")

    def test_throttle_logic_with_a_fake_clock(self):
        import ipaddress
        now = [1000.0]
        T = lambda **kw: self.mod.LoginThrottle(**{"limit": 3, "window": 60, "block_seconds": 100, **kw},
                                                clock=lambda: now[0])
        t = T()
        self.assertEqual(t.blocked_for("10.0.0.1"), 0)
        self.assertFalse(t.record_failure("10.0.0.1"))
        now[0] += 10
        self.assertFalse(t.record_failure("10.0.0.1"))
        self.assertTrue(t.record_failure("10.0.0.1"))                      # third within 60 s
        self.assertAlmostEqual(t.blocked_for("10.0.0.1"), 100, delta=1)
        self.assertEqual(t.blocked_for("10.0.0.2"), 0)                      # other IPs unaffected
        now[0] += 101
        self.assertEqual(t.blocked_for("10.0.0.1"), 0)                      # block ended
        now[0] += 1000
        t.record_failure("10.0.0.3"); now[0] += 61; t.record_failure("10.0.0.3")
        self.assertFalse(t.record_failure("10.0.0.3"))                      # first one aged out of the window
        t.record_success("10.0.0.3")
        self.assertFalse(t.record_failure("10.0.0.3"))                      # success cleared the count
        ex = T(exempt=[ipaddress.ip_network("192.168.0.0/16")])
        for _ in range(10):
            self.assertFalse(ex.record_failure("192.168.1.5"))
        self.assertEqual(ex.blocked_for("192.168.1.5"), 0)
        off = T(limit=0)
        for _ in range(10):
            self.assertFalse(off.record_failure("10.9.9.9"))
        self.assertEqual(off.blocked_for("10.9.9.9"), 0)
        m = T()                                                             # IPv4-mapped IPv6 is the same address
        m.record_failure("::ffff:10.1.1.1"); m.record_failure("10.1.1.1")
        self.assertTrue(m.record_failure("::ffff:10.1.1.1"))
        self.assertGreater(m.blocked_for("10.1.1.1"), 0)
        self.assertEqual(m.blocked_for("not an ip"), 0)                     # garbage is never blocked

    def test_throttle_memory_is_bounded(self):
        t = self.mod.LoginThrottle(limit=5, window=60, block_seconds=60)
        t.MAX_TRACKED = 100
        for i in range(1000):
            t.record_failure(f"10.{i // 250}.{i % 250}.1")
        self.assertLessEqual(len(t.failures), 100)
        blocker = self.mod.LoginThrottle(limit=1, window=60, block_seconds=60)
        blocker.MAX_TRACKED = 50
        for i in range(500):
            blocker.record_failure(f"10.1.{i // 250}.{i % 250}")
        self.assertLessEqual(len(blocker.blocked), 50)

    def test_send_gives_up_on_a_client_that_never_reads(self):
        mod = self.mod

        class Reader:
            pass

        class Writer:
            def get_extra_info(self, name):
                return ("203.0.113.9", 1234)

            def write(self, data):
                pass

            async def drain(self):
                await asyncio.sleep(3600)          # the client's buffer is full and stays full

            def close(self):
                pass
        import asyncio
        old = mod.WRITE_TIMEOUT
        mod.WRITE_TIMEOUT = 0.2
        try:
            ses = mod.Session(Reader(), Writer(), {}, None, None, None)
            t0 = time.time()
            with self.assertRaises(ConnectionError):
                asyncio.run(ses.send(b"* OK\r\n"))
            self.assertLess(time.time() - t0, 3)
        finally:
            mod.WRITE_TIMEOUT = old


if __name__ == "__main__":
    unittest.main()
