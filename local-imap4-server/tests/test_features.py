"""Tests for the folder-list, capability and search/fetch features (hierarchy-aware LIST, special-use
folders, LIST-EXTENDED/LIST-STATUS, NAMESPACE/ID, UNSEEN, extra flags, search keys and CHARSET,
ESEARCH, SORT, BINARY, the Gmail extensions, text rules).

Run with the rest:  python3 -m unittest discover -s tests -v
"""
import hashlib
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import Client, ServerProc, SERVER_PY                       # noqa: E402
from repo_factory import (add_gmail_extensions, build_imap_importer_repo, build_repo,   # noqa: E402
                          simple_message)
from test_server import Base, PASSWORD, wait_for                         # noqa: E402
import mime_corpus                                                       # noqa: E402


def load_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("imapd_features", SERVER_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def entries(r, kw="LIST"):
    """[(attrs tuple, delimiter, name)] from the LIST/LSUB lines of a reply."""
    out = []
    for m in re.finditer(r'\* %s \(([^)]*)\) "(.)" "(.*)"\r\n' % kw, r.blob.decode()):
        out.append((tuple(m.group(1).split()), m.group(2), m.group(3)))
    return out


def names_of(r, kw="LIST"):
    return [n for _, _, n in entries(r, kw)]


def one(folders, subject=None, **kw):
    return dict(raw=simple_message(random.randint(1, 10 ** 9), subject), folders=folders, **kw)


# ---------------------------------------------------------------------------------------------
class ListHierarchyTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.tree = os.path.join(tmp, "tree")
        build_repo(cls.tree, [one(["INBOX"]), one(["Projects/Travel"]), one(["Projects/Travel/2024"]),
                              one(["Projects/Work"]), one(["Solo"]), one(["R\u00e9unions/2023"]),
                              one(["Docs", "Docs/Sub"]), one(["[Gmail]/Spam"])])
        cls.dot = os.path.join(tmp, "dot")
        build_imap_importer_repo(cls.dot, [one(["INBOX", "INBOX.Sent"]), one(["INBOX.Projects.Travel"]),
                                           one(["Archive.2023.Q1"]), one(["Plain"])], delimiter=".")
        cls.mixed = os.path.join(tmp, "mixed")
        build_imap_importer_repo(cls.mixed, [one(["INBOX"]), one(["A.B"])])
        db = sqlite3.connect(os.path.join(cls.mixed, "repository.db"))
        db.execute("UPDATE folders SET delimiter='.' WHERE name='A.B'")
        db.commit()
        db.close()
        cls.nulld = os.path.join(tmp, "nulld")
        build_imap_importer_repo(cls.nulld, [one(["INBOX"]), one(["X/Y"])])
        db = sqlite3.connect(os.path.join(cls.nulld, "repository.db"))
        db.execute("UPDATE folders SET delimiter=NULL")
        db.commit()
        db.close()
        cls.srv = cls.start({"me": (cls.tree, PASSWORD, {"hide_folders": "[[]Gmail]*"}),
                             "dot": (cls.dot, PASSWORD, {}), "mixed": (cls.mixed, PASSWORD, {}),
                             "nulld": (cls.nulld, PASSWORD, {}),
                             "hid": (cls.tree, PASSWORD, {"hide_folders": "Projects/Work*, Projects/Travel*, [[]Gmail]*"})})

    def test_every_folder_is_flagged_and_missing_parents_are_listed(self):
        c = self.client()
        got = entries(c.cmd('LIST "" "*"'))
        self.assertEqual([n for _, _, n in got], [
            "Docs", "Docs/Sub", "INBOX", "Projects", "Projects/Travel", "Projects/Travel/2024",
            "Projects/Work", "R&AOk-unions", "R&AOk-unions/2023", "Solo"])
        attrs = {n: a for a, _, n in got}
        self.assertEqual(attrs["Docs"], ("\\HasChildren",))                  # a real folder with a child
        self.assertEqual(attrs["Projects"], ("\\Noselect", "\\HasChildren"))  # exists only as a parent
        self.assertEqual(attrs["Projects/Travel"], ("\\HasChildren",))
        self.assertEqual(attrs["Projects/Travel/2024"], ("\\HasNoChildren",))
        self.assertEqual(attrs["R&AOk-unions"], ("\\Noselect", "\\HasChildren"))
        self.assertEqual(attrs["Solo"], ("\\HasNoChildren",))
        self.assertEqual({d for _, d, _ in got}, {"/"})
        self.assertNotIn("Spam", c.cmd('LIST "" "*"').blob.decode())          # hidden

    def test_percent_stops_at_the_delimiter_and_still_lists_missing_parents(self):
        c = self.client()
        self.assertEqual(names_of(c.cmd('LIST "" "%"')), ["Docs", "INBOX", "Projects", "R&AOk-unions", "Solo"])
        self.assertEqual(names_of(c.cmd('LIST "" "Projects/%"')), ["Projects/Travel", "Projects/Work"])
        self.assertEqual(names_of(c.cmd('LIST "Projects/" "%"')), ["Projects/Travel", "Projects/Work"])
        self.assertEqual(names_of(c.cmd('LIST "" "Projects/*"')),
                         ["Projects/Travel", "Projects/Travel/2024", "Projects/Work"])
        self.assertEqual(names_of(c.cmd('LIST "Projects/Travel/" "*"')), ["Projects/Travel/2024"])
        self.assertEqual(names_of(c.cmd('LIST "" "Pro%"')), ["Projects"])
        self.assertEqual(names_of(c.cmd('LIST "" "Projects"')), ["Projects"])
        self.assertEqual(names_of(c.cmd('LIST "" "nothing*"')), [])

    def test_lsub_gives_the_same_entries(self):
        c = self.client()
        self.assertEqual(entries(c.cmd('LSUB "" "*"'), "LSUB"), entries(c.cmd('LIST "" "*"')))

    def test_a_missing_parent_cannot_be_selected(self):
        c = self.client()
        for cmd in ("SELECT Projects", "EXAMINE Projects", "STATUS Projects (MESSAGES)", 'SELECT "R&AOk-unions"'):
            self.assertEqual(c.cmd(cmd).status, "NO", cmd)
        self.assertTrue(c.cmd("SELECT Docs").ok())                 # a real parent can

    def test_hidden_folders_do_not_leave_parents_behind(self):
        c = self.client(login="hid")
        got = entries(c.cmd('LIST "" "*"'))
        self.assertEqual([n for _, _, n in got], ["Docs", "Docs/Sub", "INBOX", "R&AOk-unions", "R&AOk-unions/2023", "Solo"])
        self.assertNotIn("Projects", [n for _, _, n in got])

    def test_empty_name_reports_the_delimiter(self):
        c = self.client()
        self.assertEqual(c.cmd('LIST "" ""').blob, b'* LIST (\\Noselect) "/" ""\r\n')
        self.assertEqual(self.client(login="dot").cmd('LIST "" ""').blob, b'* LIST (\\Noselect) "." ""\r\n')

    def test_the_importers_delimiter_is_reported(self):
        c = self.client(login="dot")
        got = entries(c.cmd('LIST "" "*"'))
        self.assertEqual({d for _, d, _ in got}, {"."})
        self.assertEqual([n for _, _, n in got],
                         ["Archive", "Archive.2023", "Archive.2023.Q1", "INBOX", "INBOX.Projects",
                          "INBOX.Projects.Travel", "INBOX.Sent", "Plain"])
        self.assertEqual(names_of(c.cmd('LIST "" "%"')), ["Archive", "INBOX", "Plain"])
        self.assertEqual(names_of(c.cmd('LIST "INBOX." "%"')), ["INBOX.Projects", "INBOX.Sent"])
        self.assertEqual(names_of(c.cmd('LIST "" "Archive.*"')), ["Archive.2023", "Archive.2023.Q1"])
        self.assertEqual(c.cmd("NAMESPACE").blob, b'* NAMESPACE (("" ".")) NIL NIL\r\n')

    def test_namespace_for_slash_accounts(self):
        self.assertEqual(self.client().cmd("NAMESPACE").blob, b'* NAMESPACE (("" "/")) NIL NIL\r\n')

    def test_disagreeing_or_missing_delimiters_fall_back_to_slash(self):
        self.assertEqual({d for _, d, _ in entries(self.client(login="mixed").cmd('LIST "" "*"'))}, {"/"})
        self.assertIn("several hierarchy delimiters", self.srv.log())
        c = self.client(login="nulld")
        self.assertEqual({d for _, d, _ in entries(c.cmd('LIST "" "*"'))}, {"/"})
        self.assertEqual(names_of(c.cmd('LIST "" "%"')), ["INBOX", "X"])


# ---------------------------------------------------------------------------------------------
class SpecialUseTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        def mk(name, folders, imap=False):
            (build_imap_importer_repo if imap else build_repo)(os.path.join(tmp, name),
                                                                [one([f]) for f in folders])
            return os.path.join(tmp, name)
        cls.gmail_api = mk("api", ["INBOX", "SENT", "DRAFT", "TRASH", "SPAM", "STARRED", "IMPORTANT",
                                   "CATEGORY_UPDATES", "Work"])
        cls.gmail_imap = mk("gimap", ["INBOX", "[Gmail]/All Mail", "[Gmail]/Sent Mail", "[Gmail]/Drafts",
                                      "[Gmail]/Trash", "[Gmail]/Spam", "[Gmail]/Starred", "[Gmail]/Important"])
        cls.outlook = mk("outlook", ["Inbox", "Archive", "Deleted Items", "Drafts", "Junk Email", "Notes",
                                     "Outbox", "Sent Items", "Sync Issues", "Sync Issues/Conflicts"], imap=True)
        cls.yahoo = mk("yahoo", ["Inbox", "Archive", "Bulk", "Draft", "Sent", "Trash"], imap=True)
        cls.lower = mk("lower", ["INBOX", "sent items", "TRASH"], imap=True)
        cls.plain = mk("plain", ["INBOX", "Work", "Family"], imap=True)
        cls.srv = cls.start({
            "api": (cls.gmail_api, PASSWORD, {}), "gimap": (cls.gmail_imap, PASSWORD, {}),
            "outlook": (cls.outlook, PASSWORD, {}), "yahoo": (cls.yahoo, PASSWORD, {}),
            "lower": (cls.lower, PASSWORD, {}), "plain": (cls.plain, PASSWORD, {}),
            "override": (cls.outlook, PASSWORD, {"special_use_sent": "Notes", "special_use_trash": "Nope",
                                                 "special_use_archive": "Sync Issues"}),
        })

    def roles(self, login):
        c = self.client(login=login)
        role = lambda attrs: tuple(a for a in attrs if not a.startswith("\\Has") and a != "\\Noselect")
        return {n: role(attrs) for attrs, _, n in entries(c.cmd('LIST "" "*"')) if role(attrs)}

    def test_gmail_api_label_names(self):
        self.assertEqual(self.roles("api"), {
            "SENT": ("\\Sent",), "DRAFT": ("\\Drafts",), "TRASH": ("\\Trash",), "SPAM": ("\\Junk",),
            "STARRED": ("\\Flagged",), "IMPORTANT": ("\\Important",)})

    def test_gmail_imap_style_names(self):
        self.assertEqual(self.roles("gimap"), {
            "[Gmail]/All Mail": ("\\All",), "[Gmail]/Sent Mail": ("\\Sent",), "[Gmail]/Drafts": ("\\Drafts",),
            "[Gmail]/Trash": ("\\Trash",), "[Gmail]/Spam": ("\\Junk",), "[Gmail]/Starred": ("\\Flagged",),
            "[Gmail]/Important": ("\\Important",)})

    def test_outlook_and_yahoo_names(self):
        self.assertEqual(self.roles("outlook"), {
            "Archive": ("\\Archive",), "Deleted Items": ("\\Trash",), "Drafts": ("\\Drafts",),
            "Junk Email": ("\\Junk",), "Sent Items": ("\\Sent",)})
        self.assertEqual(self.roles("yahoo"), {
            "Archive": ("\\Archive",), "Bulk": ("\\Junk",), "Draft": ("\\Drafts",), "Sent": ("\\Sent",),
            "Trash": ("\\Trash",)})

    def test_names_are_matched_ignoring_case_but_exactly(self):
        self.assertEqual(self.roles("lower"), {"sent items": ("\\Sent",), "TRASH": ("\\Trash",)})

    def test_an_explicit_choice_overrides_and_never_falls_back(self):
        got = self.roles("override")
        self.assertEqual(got["Notes"], ("\\Sent",))
        self.assertNotIn("Sent Items", got)                  # the default is replaced
        self.assertEqual(got["Sync Issues"], ("\\Archive",))
        self.assertNotIn("Deleted Items", got)               # special_use_trash names no folder: no trash role
        self.assertEqual(got["Drafts"], ("\\Drafts",))

    def test_unknown_explicit_folders_are_reported_by_the_checks(self):
        r = ServerProc({"o": (self.outlook, PASSWORD, {"special_use_trash": "Nope"})},
                       tmp=tempfile.mkdtemp(dir=self.tmp)).run("--check-config")
        self.assertIn("WARN  account o: special_use_trash = 'Nope' matches no folder", r.stdout)

    def test_capability_appears_after_login_and_only_when_a_role_exists(self):
        c = self.client(login="outlook")
        self.assertIn(b"SPECIAL-USE", c.cmd("CAPABILITY").blob)
        self.assertNotIn(b"SPECIAL-USE", self.client(login="plain").cmd("CAPABILITY").blob)
        raw = Client(self.srv.port)
        self.addCleanup(raw.close)
        self.assertNotIn(b"SPECIAL-USE", raw.cmd("CAPABILITY").blob)       # before login
        r = raw.cmd(f'LOGIN outlook "{PASSWORD}"')
        self.assertIn("[CAPABILITY ", r.text)
        self.assertIn("SPECIAL-USE", r.text)

    def test_selection_and_return_options(self):
        c = self.client(login="outlook")
        self.assertEqual(names_of(c.cmd('LIST (SPECIAL-USE) "" "*"')), ["Archive", "Deleted Items", "Drafts", "Junk Email", "Sent Items"])
        self.assertEqual(names_of(c.cmd('LIST "" "*" RETURN (SPECIAL-USE)')), names_of(c.cmd('LIST "" "*"')))
        self.assertEqual(names_of(c.cmd('LIST (SPECIAL-USE) "" "S%"')), ["Sent Items"])


# ---------------------------------------------------------------------------------------------
class ListExtendedTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "r")
        build_repo(cls.repo, [one(["INBOX"], read=True), one(["INBOX"]), one(["INBOX"]), one(["Archive/2023"], read=True),
                              one(["Sent"])])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})

    def test_multiple_patterns(self):
        c = self.client()
        self.assertEqual(names_of(c.cmd('LIST "" ("INBOX" "Sent")')), ["INBOX", "Sent"])
        self.assertEqual(names_of(c.cmd('LIST "" ("Arch*" "INB*" "Arch*")')), ["Archive", "Archive/2023", "INBOX"])   # once each
        self.assertEqual(names_of(c.cmd('LIST "Archive/" ("%" "nope")')), ["Archive/2023"])

    def test_return_status_follows_each_selectable_folder(self):
        c = self.client()
        r = c.cmd('LIST "" "*" RETURN (CHILDREN STATUS (MESSAGES UNSEEN UIDNEXT SIZE))')
        text = r.blob.decode()
        self.assertIn('* LIST (\\HasNoChildren) "/" "INBOX"\r\n* STATUS "INBOX" (MESSAGES 3 UNSEEN 2 UIDNEXT 4 SIZE ', text)
        self.assertIn('* LIST (\\Noselect \\HasChildren) "/" "Archive"\r\n* LIST (\\HasNoChildren) "/" "Archive/2023"\r\n'
                      '* STATUS "Archive/2023" (MESSAGES 1 UNSEEN 0', text)
        self.assertNotIn('STATUS "Archive"', text)                           # no STATUS for a missing parent
        for name in ("INBOX", "Sent", "Archive/2023"):
            st = c.cmd(f"STATUS {name} (MESSAGES UNSEEN UIDNEXT SIZE)").blob.decode()
            self.assertIn(st.split(" ", 2)[2].strip(), text)               # the same numbers as STATUS

    def test_status_items_inside_return_are_validated(self):
        c = self.client()
        self.assertEqual(c.cmd('LIST "" "*" RETURN (STATUS (MESSAGES BOGUS))').status, "BAD")
        self.assertEqual(c.cmd('LIST "" "*" RETURN (STATUS)').status, "BAD")
        self.assertTrue(c.cmd('LIST "" "*" RETURN (STATUS (RECENT UIDVALIDITY))').ok())

    def test_unsupported_options_are_refused_not_ignored(self):
        c = self.client()
        for cmd in ('LIST (SUBSCRIBED) "" "*"', 'LIST (REMOTE) "" "*"', 'LIST (RECURSIVEMATCH SUBSCRIBED) "" "*"',
                    'LIST "" "*" RETURN (SUBSCRIBED)', 'LIST "" "*" RETURN (MYRIGHTS)', 'LIST "" "*" BOGUS (X)',
                    'LIST "" ("a" ("b"))', 'LSUB "" ("INBOX")', "LIST", 'LIST ""'):
            self.assertEqual(c.cmd(cmd).status, "BAD", cmd)
        self.assertTrue(c.cmd('LIST () "" "*"').ok())

    def test_empty_name_with_a_pattern_list_still_gives_the_root(self):
        self.assertEqual(self.client().cmd('LIST "" ("")').blob, b'* LIST (\\Noselect) "/" ""\r\n')


# ---------------------------------------------------------------------------------------------
class CapabilityAndSelectTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "r")
        build_repo(cls.repo, [one(["INBOX"], read=True), one(["INBOX"], read=True), one(["INBOX"]), one(["INBOX"], read=False),
                              one(["Seen"], read=True), one(["Seen"], read=True)])
        db = sqlite3.connect(os.path.join(cls.repo, "repository.db"))
        db.execute("INSERT INTO folders(name) VALUES ('Empty')")
        db.commit()
        db.close()
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {"hide_folders": "Hidden*"})})

    def test_the_greeting_capability_and_login_agree(self):
        c = Client(self.srv.port)
        self.addCleanup(c.close)
        greeting = re.search(rb"\[CAPABILITY ([^\]]*)\]", c.greeting).group(1).decode()
        before = c.cmd("CAPABILITY").blob.decode().split(" ", 2)[2].strip()
        self.assertEqual(greeting, before)
        r = c.cmd(f'LOGIN me "{PASSWORD}"')
        after = re.search(r"\[CAPABILITY ([^\]]*)\]", r.text).group(1)
        self.assertEqual(after, c.cmd("CAPABILITY").blob.decode().split(" ", 2)[2].strip())
        self.assertEqual(set(before.split()), set(after.split()))        # nothing account-specific here

    def test_namespace_needs_login_and_id_works_anywhere(self):
        c = Client(self.srv.port)
        self.addCleanup(c.close)
        self.assertEqual(c.cmd("NAMESPACE").status, "NO")
        r = c.cmd('ID ("name" "Thunderbird" "version" "128")')
        self.assertTrue(r.ok())
        self.assertEqual(r.blob, b'* ID ("name" "imap_archive_server" "version" "2026.12")\r\n')
        self.assertTrue(c.cmd("ID NIL").ok())
        self.assertEqual(c.cmd("ID bogus").status, "BAD")
        self.assertNotIn("Thunderbird", self.srv.log())                      # the client's text is not logged

    def test_select_reports_the_first_unseen_message(self):
        c = self.client()
        r = c.cmd("SELECT INBOX")
        self.assertIn(b"* OK [UNSEEN 3] first unseen message\r\n", r.blob)
        self.assertLess(r.blob.index(b"[UNSEEN 3]"), r.blob.index(b"[UIDVALIDITY"))
        self.assertNotIn(b"[UNSEEN", c.cmd("SELECT Seen").blob)                  # everything read
        self.assertNotIn(b"[UNSEEN", c.cmd("EXAMINE Empty").blob)

    def test_status_agrees_with_select(self):
        c = self.client()
        for name in ("INBOX", "Seen", "Empty"):
            sel = c.cmd(f"SELECT {name}").blob.decode()
            st = c.cmd(f"STATUS {name} (MESSAGES UIDNEXT UIDVALIDITY UNSEEN RECENT)").blob.decode()
            exists = int(re.search(r"\* (\d+) EXISTS", sel).group(1))
            uidnext = int(re.search(r"UIDNEXT (\d+)", sel).group(1))
            uidv = int(re.search(r"UIDVALIDITY (\d+)", sel).group(1))
            self.assertIn(f"MESSAGES {exists}", st)
            self.assertIn(f"UIDNEXT {uidnext}", st)
            self.assertIn(f"UIDVALIDITY {uidv}", st)
            unseen = c.cmd("SEARCH UNSEEN").blob.decode().split()[2:]
            self.assertIn(f"UNSEEN {len(unseen)}", st)
            self.assertIn("RECENT 0", st)

    def test_status_size_is_the_sum_of_the_message_sizes(self):
        c = self.client()
        sizes = re.findall(r"RFC822.SIZE (\d+)", c.cmd("EXAMINE INBOX").blob.decode() + c.cmd("FETCH 1:* (RFC822.SIZE)").blob.decode())
        r = c.cmd("STATUS INBOX (SIZE MESSAGES)").blob.decode()
        self.assertIn(f"SIZE {sum(map(int, sizes))}", r)
        self.assertIn("(SIZE 0 MESSAGES 0)", c.cmd("STATUS Empty (SIZE MESSAGES)").blob.decode())

    def test_status_errors(self):
        c = self.client()
        self.assertEqual(c.cmd("STATUS Nope (MESSAGES)").status, "NO")
        self.assertEqual(c.cmd("STATUS INBOX (BOGUS)").status, "BAD")
        self.assertEqual(c.cmd("STATUS INBOX MESSAGES").status, "BAD")
        self.assertEqual(c.cmd("STATUS INBOX").status, "BAD")
        self.assertEqual(c.cmd("STATUS HiddenOne (MESSAGES)").status, "NO")


# ---------------------------------------------------------------------------------------------
class ExtraFlagsTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "imap")
        build_imap_importer_repo(cls.repo, [
            one(["Inbox"], read=True, flags="\\seen"),
            one(["Inbox"], read=True, flags="\\Seen \\Answered"),
            one(["Inbox"], flags="(\\Draft \\SEEN)"),
            one(["Inbox"], read=True, flags="\\seen \\answered \\deleted \\recent $notjunk \\draft"),
            one(["Inbox", "Sent"], starred=True, flags="\\flagged"),
            one(["Inbox"], flags=""),
        ])
        db = sqlite3.connect(os.path.join(cls.repo, "repository.db"))
        db.execute("UPDATE imap_sources SET server_flags=NULL WHERE message_id=6")
        # message 5 sits in two folders: answered in Sent only
        db.execute("UPDATE imap_sources SET server_flags='\\answered' WHERE message_id=5 AND folder_id="
                   "(SELECT folder_id FROM folders WHERE name='Sent')")
        db.commit()
        db.close()
        cls.gmail = os.path.join(tmp, "gmail")
        build_repo(cls.gmail, [one(["INBOX"], read=True)])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {}), "g": (cls.gmail, PASSWORD, {})})

    def flags(self, c, folder):
        c.cmd(f"EXAMINE {folder}")
        out = {}
        for m in re.finditer(r"\* (\d+) FETCH \(FLAGS \(([^)]*)\)\)", c.cmd("FETCH 1:* (FLAGS)").blob.decode()):
            out[int(m.group(1))] = tuple(m.group(2).split())
        return out

    def test_answered_and_draft_come_from_the_recorded_server_flags(self):
        f = self.flags(self.client(), "Inbox")
        self.assertEqual(f[1], ("\\Seen",))
        self.assertEqual(f[2], ("\\Answered", "\\Seen"))                 # flags come out in sorted order
        self.assertEqual(f[3], ("\\Draft",))                        # not read in the repository: no \Seen
        self.assertEqual(f[4], ("\\Answered", "\\Draft", "\\Seen"))  # \deleted, \recent and keywords are not shown
        self.assertEqual(f[5], ("\\Flagged",))                       # starred in the repository
        self.assertEqual(f[6], ())

    def test_flags_belong_to_the_folder_copy(self):
        c = self.client()
        self.assertNotIn("\\Answered", self.flags(c, "Inbox")[5])
        self.assertEqual(self.flags(c, "Sent")[1], ("\\Answered", "\\Flagged"))

    def test_search_uses_them(self):
        c = self.client()
        c.cmd("EXAMINE Inbox")
        self.assertEqual(c.cmd("SEARCH ANSWERED").blob, b"* SEARCH 2 4\r\n")
        self.assertEqual(c.cmd("SEARCH UNANSWERED").blob, b"* SEARCH 1 3 5 6\r\n")
        self.assertEqual(c.cmd("SEARCH DRAFT").blob, b"* SEARCH 3 4\r\n")
        self.assertEqual(c.cmd("SEARCH DELETED").blob, b"* SEARCH\r\n")      # \Deleted is never shown

    def test_gmail_repositories_are_unchanged(self):
        self.assertEqual(self.flags(self.client(login="g"), "INBOX"), {1: ("\\Seen",)})


# ---------------------------------------------------------------------------------------------
class TextRulesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()
        cls.rules = cls.mod.TEXT_RULES["en"]

    def test_base_subject(self):
        b = self.rules.base_subject
        cases = {
            "hello": "hello", "Re: hello": "hello", "RE: Re: re: hello": "hello", "Fw: hello": "hello",
            "Fwd: hello": "hello", "fwd:hello": "hello", "Re[2]: hello": "hello", "Re: Fwd: Re: hello": "hello",
            "[list] hello": "hello", "Re: [list] hello": "hello", "[a][b] Re: hello": "hello",
            "Fwd: [list] Re: hello (fwd)": "hello", "hello (fwd)": "hello", "[FWD: hello]": "hello",
            "  Re:   spaced \t out  ": "spaced out", "Re:": "Re:", "[tag]": "[tag]", "Re: ": "Re:",
            "": "", "reply to me": "reply to me", "Review: x": "Review: x", "Refund": "Refund",
            "Re: Re: ": "Re:",
        }
        for subject, want in cases.items():
            self.assertEqual(b(subject), want, repr(subject))

    def test_fold_ignores_case_and_composition(self):
        f = self.rules.fold
        self.assertEqual(f("Stra\u00dfe"), f("STRASSE"))
        self.assertEqual(f("caf\u00e9"), f("cafe\u0301"))                 # composed and decomposed
        self.assertEqual(f("\u0130stanbul".replace("\u0130", "I")), "istanbul")
        self.assertNotEqual(f("cafe"), f("caf\u00e9"))                    # accents still matter
        self.assertEqual(self.rules.sort_key("Hello"), "hello")

    def test_only_english_for_now_and_the_choice_is_validated(self):
        self.assertEqual(sorted(self.mod.TEXT_RULES), ["en"])
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = os.path.join(tmp, "r")
        build_repo(repo, [one(["INBOX"])])
        srv = ServerProc({"me": (repo, PASSWORD, {})}, {"search_language": "en"}, tmp=tmp)
        self.assertEqual(srv.run("--check-config").returncode, 0)
        with open(srv.ini, encoding="utf-8") as f:
            text = f.read().replace("search_language = en", "search_language = fr")
        with open(srv.ini, "w", encoding="utf-8") as f:
            f.write(text)
        r = srv.run("--check-config")
        self.assertEqual(r.returncode, 2)
        self.assertIn("search_language must be one of: en", r.stdout + r.stderr)


# ---------------------------------------------------------------------------------------------
def dated(subject, date_header, frm="a@example.com", extra=()):
    hs = [f"From: {frm}", "To: b@example.com", f"Subject: {subject}"] + ([f"Date: {date_header}"] if date_header else []) + list(extra)
    return mime_corpus.msg(hs + ["Content-Type: text/plain"], b"body\r\n")


def raw_command(c, text, literal=None):
    """Send `text` (which ends with a {n} literal marker when literal is given), then the literal."""
    c.n += 1
    tag = f"t{c.n}"
    c.send(f"{tag} {text}\r\n".encode())
    if literal is not None:
        assert c.f.readline().startswith(b"+")
        c.send(literal + b"\r\n")
    return c.read_until(tag)


class SearchKeyTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        now = datetime.now(timezone.utc)
        iso = lambda delta: (now - delta).isoformat()
        cls.dates = os.path.join(tmp, "dates")
        build_repo(cls.dates, [
            dict(raw=dated("one", "Mon, 01 Jul 2024 23:30:00 -0700"), folders=["INBOX"], date=iso(timedelta(seconds=10))),
            dict(raw=dated("two", "Tue, 02 Jul 2024 00:30:00 +0900"), folders=["INBOX"], date=iso(timedelta(hours=2))),
            dict(raw=dated("three", "Wed, 03 Jul 2024 12:00:00 +0000"), folders=["INBOX"], date=iso(timedelta(days=3))),
            dict(raw=dated("four", None), folders=["INBOX"], date=iso(timedelta(days=30))),
            dict(raw=dated("five", "not a date at all"), folders=["INBOX"], date=iso(timedelta(days=400))),
        ])
        cls.text = os.path.join(tmp, "text")
        subj = lambda s: mime_corpus.msg(["From: a@example.com", "Subject: " + s, "Content-Type: text/plain"], b"x\r\n")
        build_repo(cls.text, [dict(raw=subj(s), folders=["INBOX"]) for s in (
            "=?utf-8?q?caf=C3=A9?=", "=?iso-8859-1?q?caf=E9?=", "=?utf-8?q?Stra=C3=9Fe?=", "cafe", "plain ascii")])
        cls.srv = cls.start({"d": (cls.dates, PASSWORD, {}), "t": (cls.text, PASSWORD, {})})

    def search(self, c, crit):
        r = c.cmd("SEARCH " + crit)
        self.assertTrue(r.ok(), (crit, r.line))
        return [int(x) for x in r.blob.decode().split()[2:]]

    def test_sent_keys_use_the_date_as_written_and_skip_unreadable_dates(self):
        c = self.client(login="d")
        c.cmd("EXAMINE INBOX")
        self.assertEqual(self.search(c, "SENTON 1-Jul-2024"), [1])           # 23:30 -0700 is still the 1st
        self.assertEqual(self.search(c, "SENTON 2-Jul-2024"), [2])           # 00:30 +0900 is the 2nd (1 Jul in UTC)
        self.assertEqual(self.search(c, "SENTSINCE 2-Jul-2024"), [2, 3])
        self.assertEqual(self.search(c, "SENTBEFORE 3-Jul-2024"), [1, 2])
        self.assertEqual(self.search(c, "SENTSINCE 1-Jan-2000"), [1, 2, 3])   # 4 (no Date) and 5 (garbage) never match
        self.assertEqual(self.search(c, "SENTBEFORE 1-Jan-2030"), [1, 2, 3])
        self.assertEqual(self.search(c, "NOT SENTSINCE 1-Jan-2000"), [4, 5])
        self.assertEqual(c.cmd("SEARCH SENTON notadate").status, "BAD")
        self.assertEqual(c.cmd("SEARCH SENTSINCE").status, "BAD")

    def test_within_older_and_younger(self):
        c = self.client(login="d")
        c.cmd("EXAMINE INBOX")
        self.assertEqual(self.search(c, "YOUNGER 3600"), [1])
        self.assertEqual(self.search(c, "OLDER 3600"), [2, 3, 4, 5])
        self.assertEqual(self.search(c, "OLDER 86400"), [3, 4, 5])
        self.assertEqual(self.search(c, "YOUNGER 86400 OLDER 60"), [2])
        self.assertEqual(self.search(c, "YOUNGER 999999999"), [1, 2, 3, 4, 5])
        for bad in ("YOUNGER 0", "OLDER -5", "OLDER abc", "YOUNGER"):
            self.assertEqual(c.cmd("SEARCH " + bad).status, "BAD", bad)

    def test_keyword_keys_match_nothing_because_none_are_stored(self):
        c = self.client(login="d")
        c.cmd("EXAMINE INBOX")
        self.assertEqual(self.search(c, "KEYWORD $Forwarded"), [])
        self.assertEqual(self.search(c, "UNKEYWORD $Forwarded"), [1, 2, 3, 4, 5])
        self.assertEqual(c.cmd("SEARCH KEYWORD").status, "BAD")

    def test_charset_decodes_the_clients_bytes(self):
        c = self.client(login="t")
        c.cmd("EXAMINE INBOX")
        cafe_utf8, cafe_latin1 = "caf\u00e9".encode(), b"caf\xe9"
        r = raw_command(c, "SEARCH CHARSET UTF-8 SUBJECT {5}", cafe_utf8)
        self.assertEqual(r.blob, b"* SEARCH 1 2\r\n")
        r = raw_command(c, "SEARCH CHARSET ISO-8859-1 SUBJECT {4}", cafe_latin1)
        self.assertEqual(r.blob, b"* SEARCH 1 2\r\n")
        r = raw_command(c, "SEARCH CHARSET ISO-8859-1 SUBJECT {5}", cafe_utf8)       # UTF-8 bytes read as latin-1
        self.assertEqual(r.blob, b"* SEARCH\r\n")
        self.assertEqual(self.search(c, 'CHARSET UTF-8 SUBJECT "caf\u00e9"'), [1, 2])
        self.assertEqual(self.search(c, "CHARSET US-ASCII SUBJECT cafe"), [4])
        r = raw_command(c, "SEARCH CHARSET US-ASCII SUBJECT {4}", cafe_latin1)
        self.assertEqual(r.status, "BAD")                                              # not valid in that charset
        r = raw_command(c, "SEARCH SUBJECT {4}", cafe_latin1)                          # no CHARSET: UTF-8, bad bytes replaced
        self.assertTrue(r.ok())

    def test_unknown_or_non_text_charsets_are_refused(self):
        c = self.client(login="t")
        c.cmd("EXAMINE INBOX")
        for cs in ("KLINGON", "hex", "rot13", "base64"):
            r = c.cmd(f"SEARCH CHARSET {cs} ALL")
            self.assertEqual(r.status, "NO", cs)
            self.assertIn("[BADCHARSET (UTF-8 US-ASCII ISO-8859-1)]", r.text)
        self.assertEqual(c.cmd("SEARCH CHARSET").status, "BAD")
        self.assertTrue(c.cmd("SEARCH CHARSET windows-1252 ALL").ok())            # any Python text codec works

    def test_matching_ignores_case_and_composition_but_not_accents(self):
        c = self.client(login="t")
        c.cmd("EXAMINE INBOX")
        self.assertEqual(self.search(c, "SUBJECT STRASSE"), [3])
        self.assertEqual(self.search(c, 'SUBJECT "CAF\u00c9"'), [1, 2])
        self.assertEqual(self.search(c, 'SUBJECT "cafe\u0301"'), [1, 2])             # decomposed é
        self.assertEqual(self.search(c, "SUBJECT cafe"), [4])


class EsearchTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.repo = os.path.join(tmp, "r")
        build_repo(cls.repo, [one(["INBOX"], subject=f"msg {i}", read=(i in (1, 3, 7, 8, 9, 10))) for i in range(1, 11)]
                   + [one(["Other"], subject="other")])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})

    def esearch(self, c, text):
        tag = f"t{c.n + 1}"
        r = c.cmd(text)
        self.assertTrue(r.ok(), r.line)
        return tag, r.blob.decode()

    def test_all_the_return_options(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        tag, out = self.esearch(c, "SEARCH RETURN (MIN MAX COUNT ALL) ALL")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") MIN 1 MAX 10 COUNT 10 ALL 1:10\r\n')
        tag, out = self.esearch(c, "SEARCH RETURN (ALL) UNSEEN")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") ALL 2,4:6\r\n')
        tag, out = self.esearch(c, "SEARCH RETURN (MIN) UNSEEN")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") MIN 2\r\n')
        tag, out = self.esearch(c, "SEARCH RETURN (COUNT MAX) UNSEEN")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") MAX 6 COUNT 4\r\n')
        tag, out = self.esearch(c, "SEARCH RETURN () SEEN")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") ALL 1,3,7:10\r\n')                   # () means ALL

    def test_no_match_and_uid_form(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        tag, out = self.esearch(c, "SEARCH RETURN (MIN MAX ALL) SUBJECT nothing")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}")\r\n')
        tag, out = self.esearch(c, "SEARCH RETURN (COUNT ALL) SUBJECT nothing")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") COUNT 0\r\n')
        c.cmd("EXAMINE Other")
        tag, out = self.esearch(c, "UID SEARCH RETURN (MIN COUNT ALL) ALL")
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") UID MIN 11 COUNT 1 ALL 11\r\n')

    def test_charset_and_criteria_follow_return(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        tag, out = self.esearch(c, 'SEARCH RETURN (COUNT) CHARSET UTF-8 SUBJECT "msg 1"')
        self.assertEqual(out, f'* ESEARCH (TAG "{tag}") COUNT 2\r\n')                        # "msg 1" and "msg 10"

    def test_options_that_are_not_supported_are_refused(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        for cmd in ("SEARCH RETURN (SAVE) ALL", "SEARCH RETURN (SAVE MIN) ALL", "SEARCH RETURN (BOGUS) ALL",
                    "SEARCH RETURN ALL", "SEARCH RETURN"):
            self.assertEqual(c.cmd(cmd).status, "BAD", cmd)

    def test_plain_search_is_unchanged(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        self.assertEqual(c.cmd("SEARCH UNSEEN").blob, b"* SEARCH 2 4 5 6\r\n")
        self.assertEqual(c.cmd("UID SEARCH 2:3").blob, b"* SEARCH 2 3\r\n")

    def test_compress_set(self):
        mod = load_module()
        f = mod.Session.compress_set
        self.assertEqual(f([]), "")
        self.assertEqual(f([5]), "5")
        self.assertEqual(f([1, 2, 3, 5, 7, 8, 10]), "1:3,5,7:8,10")
        self.assertEqual(f(list(range(1, 1001))), "1:1000")


# ---------------------------------------------------------------------------------------------
class SortTests(Base):
    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        mk = lambda frm, to, cc, subj, date, body: mime_corpus.msg(
            ([f"From: {frm}"] if frm else []) + ([f"To: {to}"] if to else []) + ([f"Cc: {cc}"] if cc else [])
            + ([f"Subject: {subj}"] if subj else []) + ([f"Date: {date}"] if date else []) + ["Content-Type: text/plain"],
            body + b"\r\n")
        cls.repo = os.path.join(tmp, "sort")
        build_repo(cls.repo, [
            dict(raw=mk('"Zed" <zed@x.org>', "alice@x.org", None, "Re: banana", "Wed, 03 Jul 2024 12:00:00 +0000", b"a" * 10),
                 folders=["INBOX"], date="2024-07-05T00:00:00+00:00"),
            dict(raw=mk("alice@x.org", "Bob <bob@x.org>", "carol@x.org", "Apple", "Mon, 01 Jul 2024 12:00:00 +0000", b"b" * 500),
                 folders=["INBOX", "Part"], date="2024-07-04T00:00:00+00:00"),
            dict(raw=mk("Bob <bob@x.org>", "alice@x.org", None, "Fwd: Apple", "Tue, 02 Jul 2024 12:00:00 +0000", b"c" * 100),
                 folders=["INBOX"], date="2024-07-03T00:00:00+00:00"),
            dict(raw=mk(None, None, None, None, None, b"d" * 50), folders=["INBOX", "Part"], date="2024-07-02T00:00:00+00:00"),
            dict(raw=mk("carol@x.org", "bob@x.org", "alice@x.org", "[list] Cherry", "Sun, 30 Jun 2024 12:00:00 +0000", b"e"),
                 folders=["INBOX"], date="2024-07-01T00:00:00+00:00"),
            dict(raw=mk("Alice <ALICE@x.org>", "dave@x.org", None, "cherry (fwd)", "Mon, 01 Jul 2024 12:00:00 +0000", b"f" * 100),
                 folders=["INBOX", "Part"], date="2024-07-06T00:00:00+00:00"),
        ])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})
        cls.cached = cls.start({"me": (cls.repo, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(tmp, "st")})

    def sort(self, c, text):
        r = c.cmd(text)
        self.assertTrue(r.ok(), (text, r.line))
        return " ".join(r.blob.decode().split()[2:])

    def test_each_criterion(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        sizes = {int(m.group(1)): int(m.group(2)) for m in re.finditer(r"\* (\d+) FETCH \(RFC822.SIZE (\d+)\)", c.cmd("FETCH 1:* (RFC822.SIZE)").blob.decode())}
        by_size = " ".join(str(s) for s in sorted(sizes, key=lambda s: (sizes[s], s)))
        for crit, want in [
            ("ARRIVAL", "5 4 3 2 1 6"), ("REVERSE ARRIVAL", "6 1 2 3 4 5"), ("SIZE", by_size),
            ("DATE", "5 2 6 4 3 1"),           # 4 has no Date: its arrival time stands in for it; 2 and 6 tie, so 2 comes first
            ("FROM", "4 2 6 3 5 1"), ("TO", "4 1 3 2 5 6"), ("CC", "1 3 4 6 5 2"),
            ("SUBJECT", "4 2 3 1 5 6"),        # base subjects: '', apple, apple, banana, cherry, cherry
        ]:
            self.assertEqual(self.sort(c, f"SORT ({crit}) UTF-8 ALL"), want, crit)

    def test_several_criteria_and_reverse(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        for crit, want in [
            ("SUBJECT DATE", "4 2 3 1 5 6"), ("SUBJECT REVERSE DATE", "4 3 2 1 6 5"),
            ("REVERSE SUBJECT", "5 6 1 2 3 4"),     # ties stay in sequence order: REVERSE does not flip them
            ("REVERSE FROM TO", "1 5 3 2 6 4"),     # alice (2 and 6) tie on FROM; TO breaks it: bob before dave
            ("CC REVERSE ARRIVAL", "6 1 3 4 5 2"),   # empty Cc first (newest arrival first), then alice, carol
        ]:
            self.assertEqual(self.sort(c, f"SORT ({crit}) UTF-8 ALL"), want, crit)

    def test_with_search_criteria_uids_and_empty_results(self):
        c = self.client()
        c.cmd("EXAMINE INBOX")
        self.assertEqual(self.sort(c, "SORT (SUBJECT) UTF-8 FROM alice"), "2 6")
        self.assertEqual(self.sort(c, "SORT (SUBJECT) US-ASCII UNSEEN FROM alice"), "2 6")
        self.assertEqual(c.cmd("SORT (DATE) UTF-8 SUBJECT nomatch").blob, b"* SORT\r\n")
        c.cmd("EXAMINE Part")                                           # sequence numbers 1..3 are UIDs 2, 4, 6
        self.assertEqual(self.sort(c, "SORT (ARRIVAL) UTF-8 ALL"), "2 1 3")
        self.assertEqual(self.sort(c, "UID SORT (ARRIVAL) UTF-8 ALL"), "4 2 6")
        self.assertEqual(self.sort(c, "UID SORT (REVERSE SIZE) UTF-8 UID 4:6"), "6 4")

    def test_errors(self):
        c = self.client()
        self.assertEqual(c.cmd("SORT (DATE) UTF-8 ALL").status, "NO")                 # nothing selected
        c.cmd("EXAMINE INBOX")
        for bad in ("SORT (BOGUS) UTF-8 ALL", "SORT (REVERSE) UTF-8 ALL", "SORT (REVERSE REVERSE DATE) UTF-8 ALL", "SORT () UTF-8 ALL",
                    "SORT (DATE) ALL", "SORT DATE UTF-8 ALL", "SORT (DISPLAYFROM) UTF-8 ALL", "SORT (DATE) UTF-8", "SORT (DATE) UTF-8 NOTAKEY"):
            self.assertEqual(c.cmd(bad).status, "BAD", bad)
        r = c.cmd("SORT (DATE) KLINGON ALL")
        self.assertEqual(r.status, "NO")
        self.assertIn("[BADCHARSET", r.text)

    def test_the_cache_gives_the_same_answers_cold_and_warm(self):
        cmds = ["SORT (ARRIVAL) UTF-8 ALL", "SORT (DATE) UTF-8 ALL", "SORT (FROM) UTF-8 ALL", "SORT (TO) UTF-8 ALL", "SORT (CC) UTF-8 ALL",
                "SORT (SUBJECT) UTF-8 ALL", "SORT (REVERSE SUBJECT DATE) UTF-8 FROM alice", "UID SORT (SIZE) UTF-8 ALL",
                "SEARCH SENTSINCE 1-Jul-2024", "SEARCH SENTON 1-Jul-2024", "SEARCH SENTBEFORE 1-Jul-2024"]
        plain = self.client(self.srv)
        plain.cmd("EXAMINE INBOX")
        want = [plain.cmd(x).blob for x in cmds]
        for round_ in ("cold", "warm"):
            c = self.client(self.cached)
            c.cmd("EXAMINE INBOX")
            self.assertEqual([c.cmd(x).blob for x in cmds], want, round_)

    def test_a_hundred_and_fifty_random_messages_against_a_reference_sort(self):
        import functools
        mod = load_module()
        rules = mod.TEXT_RULES["en"]
        rnd = random.Random(99)
        tmp = tempfile.mkdtemp(dir=self.tmp)
        zones = [timedelta(0), timedelta(hours=9), timedelta(hours=-7), timedelta(hours=5, minutes=30)]
        pool = ["alice", "Bob", "carol", "DAVE", "eve", "Zed"]
        subjects = ["apple", "Apple pie", "banana", "Cherry", "zebra", "Mango", "kiwi", ""]
        prefixes = ["", "Re: ", "RE: Re: ", "Fwd: ", "[list] ", "Re: [x] ", "Fw: Re: "]
        base = datetime(2024, 6, 1, tzinfo=timezone.utc)
        recs, specs = [], []
        for i in range(150):
            r = dict(frm=rnd.choice(pool + [None]), to=rnd.choice(pool + [None]), cc=rnd.choice(pool + [None, None]),
                     subject=rnd.choice(prefixes) + rnd.choice(subjects) + rnd.choice(["", "", " (fwd)"]),
                     has_date=rnd.random() < 0.85, body=b"x" * rnd.randint(0, 300))
            tz = timezone(rnd.choice(zones))
            r["sent"] = (base + timedelta(minutes=rnd.randint(0, 20000))).astimezone(tz)
            r["arrival"] = base + timedelta(minutes=rnd.randint(0, 20000), seconds=i)
            lines = ([f"From: {r['frm']}@x.org"] if r["frm"] else []) + ([f"To: {r['to']}@x.org"] if r["to"] else []) \
                + ([f"Cc: {r['cc']}@x.org"] if r["cc"] else []) + ([f"Subject: {r['subject']}"] if r["subject"] else []) \
                + ([f"Date: {r['sent'].strftime('%a, %d %b %Y %H:%M:%S %z')}"] if r["has_date"] else [])
            recs.append(r)
            specs.append(dict(raw=mime_corpus.msg(lines + ["Content-Type: text/plain"], r["body"] + b"\r\n"), folders=["INBOX"],
                              date=r["arrival"].isoformat()))
        repo = os.path.join(tmp, "r")
        build_repo(repo, specs)
        srv = self.start({"me": (repo, PASSWORD, {})}, {"metadata_cache": "true", "state_dir": os.path.join(tmp, "st")})
        c = self.client(srv)
        c.cmd("EXAMINE INBOX")
        sizes = {int(m.group(1)): int(m.group(2)) for m in re.finditer(r"\* (\d+) FETCH \(RFC822.SIZE (\d+)\)", c.cmd("FETCH 1:* (RFC822.SIZE)").blob.decode())}

        def value(i, crit):
            r = recs[i - 1]
            if crit == "ARRIVAL":
                return r["arrival"].timestamp()
            if crit == "SIZE":
                return sizes[i]
            if crit == "DATE":
                return r["sent"].timestamp() if r["has_date"] else r["arrival"].timestamp()
            if crit == "SUBJECT":
                return rules.sort_key(rules.base_subject(r["subject"]))
            return (r[{"FROM": "frm", "TO": "to", "CC": "cc"}[crit]] or "").casefold()

        def reference(spec):
            def cmp(a, b):
                for crit, rev in spec:
                    va, vb = value(a, crit), value(b, crit)
                    if va != vb:
                        return (1 if va > vb else -1) * (-1 if rev else 1)
                return -1 if a < b else 1 if a > b else 0                  # ties: sequence order, never reversed
            return sorted(range(1, 151), key=functools.cmp_to_key(cmp))
        names = ["ARRIVAL", "CC", "DATE", "FROM", "SIZE", "SUBJECT", "TO"]
        for _ in range(40):
            spec = [(rnd.choice(names), rnd.random() < 0.4) for _ in range(rnd.randint(1, 3))]
            text = " ".join(("REVERSE " if rev else "") + crit for crit, rev in spec)
            expected = " ".join(map(str, reference(spec)))
            self.assertEqual(self.sort(c, f"SORT ({text}) UTF-8 ALL"), expected, text)
        self.assertEqual(self.sort(c, "SORT (SUBJECT DATE) UTF-8 ALL"),                  # and again from a warm cache
                         " ".join(map(str, reference([("SUBJECT", False), ("DATE", False)]))))


# ---------------------------------------------------------------------------------------------
class BinaryTests(Base):
    @classmethod
    def setUpClass(cls):
        import base64 as b64, quopri
        tmp = cls.make_tmp()
        rnd = random.Random(5)
        cls.blob = bytes(rnd.randrange(256) for _ in range(5000)) + b"\x00\x00end"      # NULs and high bytes
        wrapped = b64.encodebytes(cls.blob).replace(b"\n", b"\r\n")
        lf_text = "caf\u00e9 \u00fcber long line ".encode() + b"x" * 90 + "\u2713\nsecond line\n".encode()
        cls.qp_text = lf_text.replace(b"\n", b"\r\n")
        part = lambda cte, body, extra=(): mime_corpus.msg(["Content-Type: application/octet-stream", f"Content-Transfer-Encoding: {cte}", *extra], body)
        inner = mime_corpus.multipart("alternative", "IN", [mime_corpus.text(b"inner\r\n"), mime_corpus.part("text/html", b"<p>x</p>")])
        cls.raw = mime_corpus.multipart("mixed", "OUT", [
            part("7bit", b"plain seven bit\r\n"),                                    # 1
            part("base64", wrapped),                                                  # 2
            part("quoted-printable", quopri.encodestring(lf_text).replace(b"\n", b"\r\n")),       # 3
            part("x-uuencode", b"begin 644 f\r\n"),                                  # 4
            mime_corpus.msg(["Content-Type: message/rfc822"], inner),                # 5: attached message
            mime_corpus.msg(['Content-Type: multipart/mixed; boundary="N"'],         # 6: nested multipart
                            mime_corpus.body_of("mixed", "N", [part("base64", b"SGVsbG8gd29ybGQ=\r\n"), part("8bit", b"caf\xe9\r\n")])),
            part("base64", b"SGVs\r\nbG8g d29y\r\nbGQ"),                              # 7: sloppy base64 (spaces, no padding)
        ])
        cls.repo = os.path.join(tmp, "r")
        build_repo(cls.repo, [dict(raw=cls.raw, folders=["INBOX"])])
        cls.srv = cls.start({"me": (cls.repo, PASSWORD, {})})
        cls.small = cls.start({"me": (cls.repo, PASSWORD, {})}, {"binary_max_bytes": 1000})
        cls.tree = load_module().scan_mime(cls.raw)

    def fetch(self, c, item, srv=None):
        c.cmd("EXAMINE INBOX")
        return c.cmd(f"FETCH 1 ({item})")

    def body_of(self, r, label):
        m = re.search(re.escape(label.encode()) + rb" ~?\{(\d+)\}\r\n", r.blob)       # BINARY uses ~{n}, BODY {n}
        self.assertIsNotNone(m, (label, r.blob[:80]))
        return r.blob[m.end():m.end() + int(m.group(1))]

    def test_transfer_encodings_are_removed_and_the_response_is_a_literal8(self):
        c = self.client()
        r = self.fetch(c, "BINARY.PEEK[2]")
        self.assertTrue(r.ok())
        self.assertEqual(self.body_of(r, "BINARY[2]"), self.blob)
        self.assertIn(b"BINARY[2] ~{%d}\r\n" % len(self.blob), r.blob)
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[3]"), "BINARY[3]"), self.qp_text)
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[1]"), "BINARY[1]"), b"plain seven bit\r\n")
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[7]"), "BINARY[7]"), b"Hello world")
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[6.1]"), "BINARY[6.1]"), b"Hello world")
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[6.2]"), "BINARY[6.2]"), b"caf\xe9\r\n")

    def test_size_is_the_decoded_size(self):
        c = self.client()
        r = self.fetch(c, "BINARY.SIZE[2] BODY[2]")
        self.assertIn(b"BINARY.SIZE[2] %d" % len(self.blob), r.blob)
        self.assertGreater(len(self.body_of(r, "BODY[2]")), len(self.blob))      # the encoded form is bigger
        self.assertIn(b"BINARY.SIZE[9] 0", self.fetch(c, "BINARY.SIZE[9]").blob)
        self.assertIn(b"BINARY.SIZE[3] %d" % len(self.qp_text), self.fetch(c, "BINARY.SIZE[3]").blob)

    def test_partial_ranges_apply_to_the_decoded_bytes(self):
        c = self.client()
        r = self.fetch(c, "BINARY.PEEK[2]<10.20>")
        self.assertEqual(self.body_of(r, "BINARY[2]<10>"), self.blob[10:30])
        self.assertEqual(self.body_of(self.fetch(c, "BINARY.PEEK[2]<4990>"), "BINARY[2]<4990>"), self.blob[4990:])
        self.assertEqual(self.body_of(self.fetch(c, "BINARY.PEEK[2]<99999.5>"), "BINARY[2]<99999>"), b"")

    def test_attached_messages_multiparts_and_the_whole_message_are_not_decoded(self):
        c = self.client()
        both = self.fetch(c, "BINARY.PEEK[5] BODY.PEEK[5] BINARY.PEEK[6] BODY.PEEK[6] BINARY.PEEK[] BODY.PEEK[]")
        self.assertEqual(self.body_of(both, "BINARY[5]"), self.body_of(both, "BODY[5]"))
        self.assertEqual(self.body_of(both, "BINARY[6]"), self.body_of(both, "BODY[6]"))
        self.assertEqual(self.body_of(both, "BINARY[]"), self.raw)
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[5.1]"), "BINARY[5.1]"), b"inner\r\n")

    def test_unknown_encodings_and_missing_parts(self):
        c = self.client()
        r = self.fetch(c, "BINARY[4]")
        self.assertEqual(r.status, "NO")
        self.assertIn("[UNKNOWN-CTE]", r.text)
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[9]"), "BINARY[9]"), b"")
        self.assertEqual(self.fetch(c, "BINARY[1.HEADER]").status, "BAD")          # only numbers are allowed
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[0]"), "BINARY[0]"), b"")

    def test_big_parts_are_refused_rather_than_decoded(self):
        c = self.client(self.small)
        r = self.fetch(c, "BINARY[2]")
        self.assertEqual(r.status, "NO")
        self.assertIn("[TOOBIG]", r.text)
        self.assertEqual(self.body_of(self.fetch(c, "BINARY[1]"), "BINARY[1]"), b"plain seven bit\r\n")

    def test_random_data_round_trips_through_both_encodings(self):
        import base64 as b64, quopri
        mod = load_module()
        rnd = random.Random(8)
        for n in list(range(0, 80)) + [1000, 4097]:
            data = bytes(rnd.randrange(256) for _ in range(n))
            for line_len in (None, 76, 64):
                enc = b64.b64encode(data) if line_len is None else b"\r\n".join(
                    b64.b64encode(data)[k:k + line_len] for k in range(0, len(b64.b64encode(data)), line_len))
                self.assertEqual(mod.decode_transfer_encoding(enc, "BASE64"), data, (n, line_len))
            qp = quopri.encodestring(data, quotetabs=True)
            self.assertEqual(mod.decode_transfer_encoding(qp, "Quoted-Printable"), quopri.decodestring(qp))
            self.assertEqual(mod.decode_transfer_encoding(data, "binary"), data)
            self.assertEqual(mod.decode_transfer_encoding(data, None), data)
        with self.assertRaises(mod.Err):
            mod.decode_transfer_encoding(b"x", "uuencode")


# ---------------------------------------------------------------------------------------------
class GmailExtensionTests(Base):
    IDS = {1: "1972ac42298303e9", 2: "ffffffffffffffff", 3: "0000000000000010", 4: "15d2a89777f75a17"}
    THREADS = {1: "1972ac42298303e9", 2: "ffffffffffffffff", 3: "ffffffffffffffff", 4: "15d2a89777f75a17"}

    @classmethod
    def setUpClass(cls):
        tmp = cls.make_tmp()
        cls.gmail = os.path.join(tmp, "g")
        build_repo(cls.gmail, [one(["INBOX"]) for _ in range(4)])
        db = sqlite3.connect(os.path.join(cls.gmail, "repository.db"))
        for mid, gm in cls.IDS.items():
            db.execute("UPDATE messages SET gm_id=? WHERE message_id=?", (gm, mid))
        db.commit()
        db.close()
        add_gmail_extensions(cls.gmail, cls.THREADS, {
            1: ["INBOX", "UNREAD", "CATEGORY_UPDATES", "Label_5"],
            2: ["STARRED", "IMPORTANT", "SENT"],
            4: ["Name:R\u00e9unions", "DRAFT", "TRASH", "SPAM"]})
        cls.plain_gmail = os.path.join(tmp, "pg")                   # a Gmail repository without the extension data
        build_repo(cls.plain_gmail, [one(["INBOX"])])
        cls.imap = os.path.join(tmp, "imap")
        build_imap_importer_repo(cls.imap, [one(["Inbox"])])
        cls.srv = cls.start({"g": (cls.gmail, PASSWORD, {}), "pg": (cls.plain_gmail, PASSWORD, {}), "imap": (cls.imap, PASSWORD, {})})

    def test_capability_is_account_specific_and_comes_after_login(self):
        self.assertIn(b"X-GM-EXT-1", self.client(login="g").cmd("CAPABILITY").blob)
        self.assertNotIn(b"X-GM-EXT-1", self.client(login="pg").cmd("CAPABILITY").blob)
        self.assertNotIn(b"X-GM-EXT-1", self.client(login="imap").cmd("CAPABILITY").blob)
        raw = Client(self.srv.port)
        self.addCleanup(raw.close)
        self.assertNotIn(b"X-GM-EXT-1", raw.cmd("CAPABILITY").blob)
        self.assertIn("X-GM-EXT-1", raw.cmd(f'LOGIN g "{PASSWORD}"').text)

    def test_ids_are_decimal_numbers(self):
        c = self.client(login="g")
        c.cmd("EXAMINE INBOX")
        out = c.cmd("FETCH 1:4 (X-GM-MSGID X-GM-THRID)").blob.decode()
        for mid in (1, 2, 3, 4):
            self.assertIn(f"* {mid} FETCH (X-GM-MSGID {int(self.IDS[mid], 16)} X-GM-THRID {int(self.THREADS[mid], 16)})", out)
        self.assertIn("X-GM-MSGID 18446744073709551615", out)                  # the largest 64-bit id fits
        self.assertIn("X-GM-MSGID 16 ", out)

    def test_labels(self):
        c = self.client(login="g")
        c.cmd("EXAMINE INBOX")
        out = c.cmd("FETCH 1:4 (X-GM-LABELS)").blob.decode()
        self.assertIn('* 1 FETCH (X-GM-LABELS (\\Inbox "User Label_5"))', out)       # UNREAD and CATEGORY_* are left out
        self.assertIn("* 2 FETCH (X-GM-LABELS (\\Important \\Sent \\Starred))", out)
        self.assertIn("* 3 FETCH (X-GM-LABELS ())", out)
        self.assertIn('* 4 FETCH (X-GM-LABELS (\\Draft "R&AOk-unions" \\Spam \\Trash))', out)      # ordered by label name

    def test_search_by_id_and_thread(self):
        c = self.client(login="g")
        c.cmd("EXAMINE INBOX")
        self.assertEqual(c.cmd(f"SEARCH X-GM-MSGID {int(self.IDS[1], 16)}").blob, b"* SEARCH 1\r\n")
        self.assertEqual(c.cmd(f"SEARCH X-GM-THRID {int(self.THREADS[2], 16)}").blob, b"* SEARCH 2 3\r\n")
        self.assertEqual(c.cmd("SEARCH X-GM-MSGID 12345").blob, b"* SEARCH\r\n")
        self.assertEqual(c.cmd("SEARCH NOT X-GM-THRID 18446744073709551615").blob, b"* SEARCH 1 4\r\n")
        self.assertEqual(c.cmd("SEARCH X-GM-MSGID notanumber").status, "BAD")

    def test_what_is_not_supported_is_refused(self):
        c = self.client(login="g")
        c.cmd("EXAMINE INBOX")
        for cmd in ("SEARCH X-GM-RAW has:attachment", "SEARCH X-GM-LABELS foo", "FETCH 1 (X-GM-RAWFOO)"):
            self.assertEqual(c.cmd(cmd).status, "BAD", cmd)

    def test_other_repositories_refuse_the_extension_items(self):
        for login, folder in (("pg", "INBOX"), ("imap", "Inbox")):
            c = self.client(login=login)
            c.cmd(f"EXAMINE {folder}")
            for cmd in ("FETCH 1 (X-GM-MSGID)", "FETCH 1 (X-GM-THRID)", "FETCH 1 (X-GM-LABELS)", "SEARCH X-GM-MSGID 1", "SEARCH X-GM-THRID 1"):
                self.assertEqual(c.cmd(cmd).status, "BAD", (login, cmd))
