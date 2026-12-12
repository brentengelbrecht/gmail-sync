#!/usr/bin/env python3
"""Benchmark imap_archive_server.py on a synthetic archive: metadata cache off, cold and warm.

    python3 bench.py [--messages 5000] [--avg-kb 30] [--server PATH] [--keep DIR]

This file is self-contained: copy it to the machine you want to measure (for example the
Raspberry Pi) together with imap_archive_server.py, or point --server at the script. By default it
looks for imap_archive_server.py next to itself, one folder up, and in the current folder.

It builds a repository of realistic-looking messages (long headers, text, and attachments in
about a third of them) in a temporary folder, starts the real server three times and times the
commands a mail client uses on a big folder, plus how long a second client waits for a NOOP while
the first one works. It also times `--build-cache`. Nothing outside the temporary folder is
touched (use --keep DIR to keep the generated repository for another run). Figures from another
machine only show the relative effect; run it on the Pi for numbers that mean something there.
Standard library only.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

PASSWORD = "bench-password-123"
WORDS = ("invoice meeting report quarterly budget travel receipt project update schedule order "
         "delivery account payment reminder holiday ticket booking review agenda notes draft").split()


# ---------------------------------------------------------------------------------------------
# A Gmail-layout repository (repository.json + repository.db + messages/<shard>/<file>)
# ---------------------------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE folders(folder_id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE message_shards(shard_id INTEGER PRIMARY KEY, directory_name TEXT NOT NULL);
CREATE TABLE messages(
    message_id INTEGER PRIMARY KEY, gm_id TEXT, shard_id INTEGER NOT NULL,
    filename TEXT NOT NULL, message_size INTEGER NOT NULL, sha256 TEXT NOT NULL,
    internal_date TEXT, imported_at TEXT, is_read INTEGER DEFAULT 0, is_starred INTEGER DEFAULT 0);
CREATE TABLE folder_messages(folder_id INTEGER NOT NULL, message_id INTEGER NOT NULL);
"""


def build_repo(path, raws, shard_size=500):
    os.makedirs(os.path.join(path, "messages"), exist_ok=True)
    with open(os.path.join(path, "repository.json"), "w", encoding="utf-8") as f:
        json.dump({"application": "gmail-local-repository", "schema_version": 2,
                   "mailbox": "bench@example.com", "created_at": "2026-11-04T12:33:04.310412+00:00"}, f)
    db = sqlite3.connect(os.path.join(path, "repository.db"))
    db.executescript(SCHEMA)
    db.execute("INSERT INTO folders(name) VALUES ('INBOX')")
    now = datetime.now(timezone.utc).isoformat()
    for i, raw in enumerate(raws, 1):
        shard_no = (i - 1) // shard_size + 1
        shard = f"{shard_no:06d}"
        if i == 1 or (i - 1) % shard_size == 0:
            db.execute("INSERT INTO message_shards(shard_id, directory_name) VALUES (?,?)", (shard_no, shard))
            os.makedirs(os.path.join(path, "messages", shard), exist_ok=True)
        fn = f"{i:08x}.eml"
        with open(os.path.join(path, "messages", shard, fn), "wb") as f:
            f.write(raw)
        db.execute("INSERT INTO messages(message_id, gm_id, shard_id, filename, message_size, sha256, "
                   "internal_date, imported_at, is_read, is_starred) VALUES (?,?,?,?,?,?,?,?,?,0)",
                   (i, f"{i:016x}", shard_no, fn, len(raw), hashlib.sha256(raw).hexdigest(),
                    "2024-07-17T09:44:25+00:00", now, int(i % 4 == 0)))
        db.execute("INSERT INTO folder_messages(folder_id, message_id) VALUES (1, ?)", (i,))
    db.commit()
    db.close()


def make_message(i, rnd, avg_kb):
    w = lambda n: " ".join(rnd.choice(WORDS) for _ in range(n))
    headers = [
        f"Return-Path: <bounce{i}@mail.example.net>",
        *[f"Received: from relay{k}.example.net (relay{k}.example.net [10.0.{k}.{i % 250}]) by mx.example.org "
          f"with ESMTPS id X{i}{k}; Wed, 17 Jul 2024 02:44:2{k} -0700" for k in range(4)],
        "DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=example.net; s=sel; h=from:to:subject:date; "
        "bh=" + "A" * 44 + "; b=" + "B" * 170,
        f"From: Sender {i % 300} <sender{i % 300}@example{i % 17}.com>",
        f"To: Reader <reader@example.org>, other{i % 9}@example.org",
        f"Subject: {w(5)} #{i}",
        f"Message-ID: <msg{i}.{rnd.randrange(10**8)}@example.net>",
        "Date: Wed, 17 Jul 2024 02:44:25 -0700", "MIME-Version: 1.0",
    ]
    text = "\r\n".join(w(rnd.randint(8, 14)) for _ in range(rnd.randint(10, 30))) + "\r\n"
    if rnd.random() < 0.34:
        att = base64.encodebytes(rnd.randbytes(int(avg_kb * 1024 * 3 * 0.75))).replace(b"\n", b"\r\n")
        head = "\r\n".join(headers + ['Content-Type: multipart/mixed; boundary="BB"', "", "--BB",
                                      "Content-Type: text/plain; charset=utf-8", "", text + "--BB",
                                      'Content-Type: application/octet-stream; name="f.bin"',
                                      'Content-Disposition: attachment; filename="f.bin"',
                                      "Content-Transfer-Encoding: base64", ""]).encode()
        return head + b"\r\n" + att + b"--BB--\r\n"
    return "\r\n".join(headers + ["Content-Type: text/plain; charset=utf-8", "", text]).encode()


# ---------------------------------------------------------------------------------------------
# Starting the server and talking to it
# ---------------------------------------------------------------------------------------------
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, server_py, repo, tmp, opts=None):
        self.server_py, self.tmp = server_py, tmp
        self.port = free_port()
        self.ini = os.path.join(tmp, "bench.ini")
        pw = os.path.join(tmp, "bench.passwd")
        lines = ["[server]", "host = 127.0.0.1", f"port = {self.port}"]
        lines += [f"{k} = {v}" for k, v in (opts or {}).items()]
        lines += ["[auth]", f"password_file = {pw}", "[logging]", "level = WARNING",
                  f"file = {os.path.join(tmp, 'bench.log')}", "[account:me]", f"path = {repo}"]
        with open(self.ini, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        # Write the password hash with the server's own functions. (`--set-password` prompts with
        # getpass, which reads the real terminal even when input is piped, so a script cannot feed it.)
        spec = importlib.util.spec_from_file_location("imapd_for_bench", server_py)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.set_passwd_entry(pw, "me", mod.hash_password(PASSWORD))
        self.proc = None

    def run(self, *args, **kw):
        return subprocess.run([sys.executable, self.server_py, "--config", self.ini, *args],
                              capture_output=True, text=True, **kw)

    def start(self):
        self.proc = subprocess.Popen([sys.executable, self.server_py, "--config", self.ini],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                sys.exit("the server exited: " + self.proc.stderr.read().decode())
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
                return self
            except OSError:
                time.sleep(0.1)
        sys.exit("the server did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proc and self.proc.stderr:
            self.proc.stderr.close()


class Client:
    def __init__(self, port, timeout=3600):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.f = self.s.makefile("rb")
        self.n = 0
        self.f.readline()                                   # greeting

    def cmd(self, text):
        self.n += 1
        tag = f"t{self.n}"
        self.s.sendall(f"{tag} {text}\r\n".encode())
        while True:
            line = self.f.readline()
            if not line:
                raise EOFError("the server closed the connection")
            m = re.search(rb"\{(\d+)\}\r\n$", line)
            while m:                                        # skip a literal, then the rest of the line
                self.f.read(int(m.group(1)))
                line = self.f.readline()
                m = re.search(rb"\{(\d+)\}\r\n$", line)
            if line.startswith(tag.encode() + b" "):
                return line.decode("utf-8", "replace").rstrip("\r\n")

    def login(self):
        r = self.cmd(f'LOGIN me "{PASSWORD}"')
        assert " OK " in r, r

    def close(self):
        try:
            self.f.close()
            self.s.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------------------------
# The measurements
# ---------------------------------------------------------------------------------------------
def timed(c, cmd):
    t0 = time.time()
    r = c.cmd(cmd)
    assert " OK " in r, r
    return time.time() - t0


def worst_noop(srv, c, cmd):
    other = Client(srv.port)
    other.login()
    stop, lat = threading.Event(), []

    def probe():
        while not stop.is_set():
            t0 = time.time()
            other.cmd("NOOP")
            lat.append(time.time() - t0)
            time.sleep(0.02)
    th = threading.Thread(target=probe)
    th.start()
    time.sleep(0.1)
    d = timed(c, cmd)
    stop.set()
    th.join()
    other.close()
    return d, max(lat)


def scenario(label, server_py, repo, tmp, opts, results, runs=1):
    srv = Server(server_py, repo, tempfile.mkdtemp(dir=tmp), opts).start()
    try:
        for run in range(runs):
            name = label if runs == 1 else f"{label} {run + 1}"
            c = Client(srv.port)
            c.login()
            row = {}
            row["SELECT"] = timed(c, "SELECT INBOX")
            row["FETCH FLAGS"] = timed(c, "FETCH 1:* (FLAGS)")
            row["FETCH ENVELOPE"], row["(NOOP wait)"] = worst_noop(srv, c, "FETCH 1:* (ENVELOPE)")
            row["FETCH BODYSTRUCTURE"] = timed(c, "FETCH 1:* (BODYSTRUCTURE)")
            row["FETCH HEADER.FIELDS"] = timed(c, "UID FETCH 1:* (BODY.PEEK[HEADER.FIELDS (From Subject Date)])")
            row["SEARCH FROM"] = timed(c, "SEARCH FROM sender42")
            row["SEARCH SUBJECT"] = timed(c, "SEARCH SUBJECT invoice")
            row["SEARCH SENTSINCE"] = timed(c, "SEARCH SENTSINCE 1-Jan-2020")
            row["SORT (FROM SUBJECT)"] = timed(c, "SORT (FROM SUBJECT) UTF-8 ALL")
            row["SORT (REVERSE DATE)"] = timed(c, "SORT (REVERSE DATE) UTF-8 ALL")
            row["SEARCH BODY"], row["(NOOP wait) "] = worst_noop(srv, c, "SEARCH BODY zebra")
            results[name] = row
            c.close()
    finally:
        srv.stop()


def find_server(arg):
    if arg:
        if not os.path.isfile(arg):
            sys.exit(f"--server: no such file: {arg}")
        return os.path.abspath(arg)
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "imap_archive_server.py"),
                 os.path.join(os.path.dirname(here), "imap_archive_server.py"),
                 os.path.join(os.getcwd(), "imap_archive_server.py")):
        if os.path.isfile(cand):
            return cand
    sys.exit("Cannot find imap_archive_server.py. Put it next to bench.py, run this from its folder, "
             "or pass --server /path/to/imap_archive_server.py")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--messages", type=int, default=5000)
    ap.add_argument("--avg-kb", type=float, default=30,
                    help="size of an attachment-carrying message's attachment, KB (default 30)")
    ap.add_argument("--server", help="path to imap_archive_server.py (default: look next to this file)")
    ap.add_argument("--keep", help="build (or reuse) the repository in this folder instead of a temporary one")
    args = ap.parse_args()
    server_py = find_server(args.server)
    print(f"server: {server_py}", flush=True)
    tmp = tempfile.mkdtemp(prefix="bench-")
    try:
        repo = os.path.join(args.keep or tmp, "repo")
        if not os.path.exists(os.path.join(repo, "repository.db")):
            print(f"building {args.messages:,} messages ...", flush=True)
            rnd = random.Random(1)
            t0 = time.time()
            build_repo(repo, [make_message(i, rnd, args.avg_kb) for i in range(1, args.messages + 1)])
            print(f"  built in {time.time() - t0:.0f} s", flush=True)
        size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(os.path.join(repo, "messages")) for f in fs)
        print(f"repository: {args.messages:,} messages, {size / 2**20:.0f} MB\n", flush=True)
        results = {}
        print("cache off ...", flush=True)
        scenario("cache off", server_py, repo, tmp, {}, results)
        state = os.path.join(tmp, "state")
        on = {"metadata_cache": "true", "state_dir": state}
        print("cache on, first pass (fills as it goes), then second pass ...", flush=True)
        scenario("cache on", server_py, repo, tmp, on, results, runs=2)
        shutil.rmtree(state, ignore_errors=True)
        srv = Server(server_py, repo, tempfile.mkdtemp(dir=tmp), on)
        t0 = time.time()
        r = srv.run("--build-cache")
        built = time.time() - t0
        if r.returncode != 0:
            print("--build-cache failed:\n" + r.stdout + r.stderr)
        else:
            cache_mb = sum(os.path.getsize(os.path.join(state, f)) for f in os.listdir(state)) / 2**20
            print(f"--build-cache: {built:.1f} s, cache file {cache_mb:.1f} MB "
                  f"({cache_mb * 1024 / args.messages:.1f} KB per message)\n")
        names = list(results)
        print(f"{'seconds':<22}" + "".join(f"{n:>14}" for n in names))
        for k in results[names[0]]:
            print(f"{k:<22}" + "".join(f"{results[n][k]:>14.2f}" for n in names))
        print("\n'(NOOP wait)' = the longest a second client waited for a NOOP reply during the command above it.")
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
