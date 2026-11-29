#!/usr/bin/env python3
"""Compare how two versions of imap_archive_server.py cut the MIME corpus into parts.

    python3 tests/compare_mime.py OLD_SERVER.py [NEW_SERVER.py] [--show N] [--only NAME]

For every message in tests/mime_corpus.py it asks both servers for BODYSTRUCTURE, BODY, ENVELOPE
and 88 BODY.PEEK[section] values and lists every reply that differs. Exit status 0 = identical.
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness                                              # noqa: E402
from harness import Client, ServerProc                      # noqa: E402
from mime_corpus import corpus, section_names               # noqa: E402
from repo_factory import build_repo                         # noqa: E402

PW = "pw-for-mime-compare"


def commands(n_messages):
    cmds = []
    for uid in range(1, n_messages + 1):
        for item in ("BODYSTRUCTURE", "BODY", "ENVELOPE", "RFC822.HEADER", "RFC822.TEXT"):
            cmds.append((uid, item, f"UID FETCH {uid} ({item})"))
        for sec in section_names():
            cmds.append((uid, f"BODY[{sec}]", f"UID FETCH {uid} (BODY.PEEK[{sec}])"))
    return cmds


def run(server_py, repo, cmds):
    harness.SERVER_PY = server_py
    srv = ServerProc({"me": (repo, PW, {})}, tmp=tempfile.mkdtemp(prefix="cmpmime-")).start()
    out = {}
    try:
        c = Client(srv.port, timeout=60)
        c.login("me", PW)
        c.cmd("EXAMINE INBOX")
        for uid, label, text in cmds:
            r = c.cmd(text)
            out[(uid, label)] = (r.status, r.text if r.status != "OK" else "", r.blob)
        c.close()
    finally:
        srv.stop()
        shutil.rmtree(srv.tmp, ignore_errors=True)
    return out


def main(argv):
    show, only, files = 3, None, []
    it = iter(argv)
    for a in it:
        if a == "--show":
            show = int(next(it))
        elif a == "--only":
            only = next(it)
        else:
            files.append(a)
    if not files:
        sys.exit(__doc__)
    old = os.path.abspath(files[0])
    new = os.path.abspath(files[1]) if len(files) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "imap_archive_server.py")
    msgs = [(n, r) for n, r in corpus() if only in (None, n)]
    tmp = tempfile.mkdtemp(prefix="cmpmime-repo-")
    try:
        repo = os.path.join(tmp, "repo")
        build_repo(repo, [dict(raw=r, folders=["INBOX"]) for _, r in msgs])
        cmds = commands(len(msgs))
        a, b = run(old, repo, cmds), run(new, repo, cmds)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    names = {i + 1: n for i, (n, _) in enumerate(msgs)}
    diffs = {}
    for key in a:
        if a[key] != b[key]:
            diffs.setdefault(names[key[0]], []).append(key[1])
    total = sum(len(v) for v in diffs.values())
    for name, labels in diffs.items():
        print(f"\n{name}: {len(labels)} differing item(s): {', '.join(labels[:12])}{' ...' if len(labels) > 12 else ''}")
        uid = [u for u, n in names.items() if n == name][0]
        for label in labels[:show]:
            for tag, res in (("old", a[(uid, label)]), ("new", b[(uid, label)])):
                blob = res[2].replace(b"\r\n", b"\\r\\n\n" if False else b"\\r\\n")
                print(f"   {label:<18} {tag}: {res[0]} {res[1][:40]}{blob[:150]!r}")
    print(f"\n{len(cmds)} requests on {len(msgs)} messages: {total} differing reply(ies) in {len(diffs)} message(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
