# AGENTS.md

Technical context for anyone (human or coding agent) modifying
`imap_archive_server.py`. It records things that are **not obvious from the
code**: why it exists, the decisions made, the reasoning, the constraints, and
what has and has not been tested. User-facing documentation is in `README.md`.

## 1. Purpose and context

- The owner has an email archive that is the **authoritative backup of a
  cloud-hosted Gmail/Workspace mailbox**. The sync is complete; Gmail is now
  only an acquisition source.
- Goal: a tiny server on a Raspberry Pi that lets a mail client on the **local
  network** view that archive, to check, read and verify mail.
- The owner tried Dovecot and found it too complicated and overkill. **Keep this
  project small, readable and dependency-free.** Do not turn it into a general
  IMAP server.
- The data folder can hold **several mailbox repositories** (the importer makes
  one directory per mailbox). All accounts belong to the same owner, so the
  deciding criterion for the design was **isolation**, giving one login and
  password per account (see section 4, "Multi-account design").
- Modification support (flags, moving, deleting) was explicitly deferred
  ("might add that later"). Today the server is strictly read-only.
- Deployment target: Raspberry Pi OS with system Python 3.13 (the owner's
  tracebacks show `/usr/lib/python3.13`), script run from `/home/pi/`.
  Development/testing was done on Python 3.12.
- Only Thunderbird has been used by the owner (it "works well"). Apple Mail,
  iOS Mail and others are untested.
- **Owner decision (2026-11-25): the only client that must work is the owner's
  own web client** ("OWC", a separate project that reads this archive). Every
  other client (iOS Mail, Outlook, Apple Mail, Thunderbird, Android) is "nice to
  have": compatibility work for them is lower priority than anything the web
  client needs. When in doubt about a protocol feature, ask what the web client
  sends; the planned statistics counters (commands by name) would show that.
- **Python 3.11 is the minimum version** (owner decision, 2026-11-25), which gives
  the simple `StreamWriter.start_tls` for a future STARTTLS. Only 3.12 has been
  used for testing here.

## 2. The data source (not part of this repo)

The archive is produced by separate importers. The details below about
import-time behavior, Gmail API acquisition, deletion policy, sharding and WAL
writer settings are historical context supplied by the owner; they are **not
verifiable from `imap_archive_server.py` alone**. The server-side compatibility
contract is documented separately below:

- One physical raw `.eml` per Gmail message (Gmail API `format="raw"`,
  base64url-decoded, **not** re-encoded). Google does not guarantee these bytes
  equal the original SMTP message. The importer records `message_size` and
  `sha256` for each file.
- Layout: `<DB_LOCATION>/<url-encoded-mailbox>/{repository.json, repository.db,
  messages/<shard>/<gmail-id>.eml}`. Shards hold at most 500 files; shard
  allocation is recorded in SQLite, not derived from the Gmail ID.
- `repository.json` (schema version 2):
  `{"application": "gmail-local-repository", "schema_version": 2, "mailbox": ...,
  "created_at": "2026-11-04T12:33:04.310412+00:00"}`.
- Gmail labels become local folders **only during the initial import**. Later
  label changes update `gmail_labels` / `gmail_message_labels` but never change
  `folder_messages`. So the folder list reflects the label set at import time
  and may include system labels (Spam, Trash, Starred, categories...).
- Remote deletions never delete local data. Local deletion is an internal helper
  (`delete_local_message()`) with no CLI; it removes the message and writes a
  tombstone to `deleted_messages`.
- The importer uses WAL mode (`synchronous=FULL`) and may be running while this
  server is.

### Schema columns this server uses

```
folders(folder_id, name)
folder_messages(folder_id, message_id)
messages(message_id INTEGER PRIMARY KEY, gm_id, shard_id, filename,
         message_size, sha256, internal_date TEXT, imported_at TEXT,
         is_read, is_starred)
message_shards(shard_id, directory_name)
```

Deliberately **not used**: `folders.uidvalidity` (probably a remnant of Gmail's
own IMAP values, not meaningful for this server), `folder_messages.gmail_uid`,
`messages.gmail_thread_id`, `gmail_labels`, `gmail_message_labels`,
`deleted_messages`, `repository_info`.

The exact format written to `internal_date` has **not been confirmed** (the
owner has not shown sample rows). `parse_date()` accepts epoch milliseconds,
epoch seconds, and ISO 8601, and falls back to `imported_at`, then to the epoch.
If dates look wrong in a client, this is the first place to look.

## 3. Architecture

Single file, standard library only, asyncio. Sections in order:

1. **Backend** (`Msg`, `parse_date`, `ArchiveBackend`, `verify`): the only code
   that knows the repository layout. Interface used by the protocol layer:
   `folders()`, `load(name) -> (uidvalidity, [Msg])` (raises `KeyError`),
   `all_messages()`. To support another layout, replace this class.
2. **Helpers**: IMAP string quoting (`q`), ENVELOPE/BODYSTRUCTURE builders,
   section extraction (`section_data`), sequence-set parsing, the argument
   tokenizer, modified UTF-7 codec.
3. **Accounts and passwords** (`Account`, scrypt helpers, `read_passwd`,
   `set_passwd_entry`).
4. **Session**: one instance per connection; a state machine
   (`nonauth` -> `auth` -> `selected`). `self.backend` is `None` until `LOGIN`
   binds the session to one account's backend. Commands are methods named
   `cmd_<lowercase imap command>`, found with `getattr` in `run()`. A handler
   returns optional completion text, or raises `Err(status, text)`. Adding a
   command means adding one `async def cmd_x(self, a)`.
5. **Config**: `GLOBAL_SCHEMA`, `ACCOUNT_SCHEMA`, `Config`, `AccountCfg`,
   `load_config`, `build_accounts`, `set_password_cmd`, `peer_allowed`.
6. **serve / main**: listener, signal handling, `--set-password`, `--verify`.

No third-party dependencies. Keep it that way (the owner values a copy-and-run
single file on a Pi).

## 4. Key decisions and reasoning

### Language: Python, not Go
Considered and rejected for now. The workload is a few LAN clients over an
immutable archive, which Python handles easily; the hot spot is disk I/O and
MIME parsing. A working Python version already existed and is easy to change
while the IMAP-to-backend mapping was still being discovered. Go (with
`emersion/go-imap` v2, which was still beta when last checked, and
`emersion/go-message`) would give a single static ARM binary and a ready-made
protocol layer, and is the preferred path **if** the owner wants single-binary
deployment or hits performance limits. Not requested so far.

### Hand-written protocol layer
The needed command subset is small and read-only, so a hand-rolled parser keeps
the code self-contained. The hard parts are FETCH (`BODY[...]` section grammar,
`BODYSTRUCTURE`) and SEARCH (recursive criteria).

### UID = `messages.message_id`
- It is an integer used directly as the IMAP UID. The current server does not
  validate that repository `message_id` values fit IMAP's 32-bit UID range;
  that is an importer/data invariant, not enforced here. No extra storage or
  sync logic is needed.
- Gmail IDs (`gm_id`) are 64-bit hex strings and cannot be UIDs.
- Same message in two folders -> same UID in each (UIDs are per-folder
  namespaces, so this is legal).
- **Known weakness:** SQLite can reuse the highest rowid if that row is deleted.
  The importer's `delete_local_message()` is not exposed today, so this is
  latent. If it ever becomes a supported workflow, bump `uidvalidity` in the
  `.ini`.
- **Hard constraint for future work:** if write features are added (copy/move a
  message into a folder), UIDs within a folder would no longer be guaranteed
  ascending by assignment order, which IMAP requires. At that point replace
  this with a **sidecar table** (in a separate SQLite file, never in
  `repository.db`) mapping `(folder_id, message_id) -> uid` with a per-folder
  next-UID counter.

### UIDVALIDITY derived from `repository.json` `created_at`
Stable for the repository's life and fits 32 bits (a 2026 Unix timestamp is
~1.79e9; the limit is 4.29e9, i.e. until 2106). It is derived from the
whole-second Unix timestamp, so it is **not guaranteed unique** if two
repositories have the same `created_at` second. Can be overridden in the `.ini`. The server validates the repository's
application and schema against `SUPPORTED_REPOSITORIES` at startup, so
unsupported versions fail loudly instead of returning wrong data.

### Bytes served exactly as stored (no line-ending normalisation)
An early version converted LF to CRLF on read. That was **removed**: the database
stores `sha256` and `message_size`, and the owner's goal is verification, so
`BODY[]` must be byte-identical to the file and `RFC822.SIZE` must equal
`message_size`. Gmail raw output is normally CRLF already. If a file is LF-only,
the server logs a warning (some clients misparse it) but still serves it as is.

Consequence: `RFC822.SIZE` comes from the database with no file read, so listing
a folder does not touch every file for sizes.

Sub-parts are cut from the raw bytes too (since 2026-11-27): `scan_mime()` records byte offsets
(`MimePart`: `start`, `hdr_end`, `end`, children, embedded message) and `BODY[n]`, `BODY[n.MIME]`,
`BODY[n.HEADER]`, `BODY[n.TEXT]` and the sizes in `BODYSTRUCTURE` are all slices of `Loaded.raw`.
Nothing is regenerated through `email` any more. Python's `email` package is still used for two
things only: parsing each entity's *header block* (`MimePart.msg`, header-only) for Content-Type
parameters, Content-ID, ENVELOPE values and the digest default type, and decoding text parts for
`SEARCH BODY`/`TEXT` (`Loaded.parsed`). Don't reintroduce `as_bytes()` or `crlf()` for parts.

### Integrity checking
- `--verify`: standalone check of every message (existence, size, SHA-256),
  including folders hidden from clients; exit code 1 on any problem.
- `verify_on_read` (default true): the check runs when `loaded(m)` first loads
  the raw message bytes for a connection (then the parsed result is cached).
  Metadata-only FETCH items such as `UID`, `FLAGS`, `INTERNALDATE` and
  `RFC822.SIZE` do not by themselves load the file or trigger this check. On
  mismatch it **logs an ERROR but still serves the message**, so damaged mail
  can be inspected instead of disappearing.
- This verifies local files against what the importer recorded. It cannot show
  that Gmail's raw form equals the original SMTP message.

### Database access: `query_only`, not `mode=ro`
The importer's database is WAL mode. A `file:...?mode=ro` connection can fail on
a WAL database when `-shm`/`-wal` are absent and cannot be created. The server
therefore opens a normal connection and sets `PRAGMA query_only=ON`. It never
writes. Readers do not block the WAL writer, so the server may run during a
sync. Because of WAL, the process needs write permission on the repository
**directory** even though it writes no data. A fresh connection is made for each
`folders()`/`load()` call (cheap, and keeps results current).

### Repository lifetime assumption
The repository is **never replaced, rebuilt or restored while the server is
running** (owner confirmation, 2026-11-25). The importer may add or update rows
and files while the server runs (WAL), but `repository.json` (so UIDVALIDITY),
the identity of `repository.db` and the `messages/` tree are constant for a
server run. Several decisions rely on this: UID = `message_id`, a per-account
constant UIDVALIDITY, and any future live-update or change-log code, which does
**not** need to detect or survive a rebuild. This is also documented for users in
README.md ("Known limitations"). If the owner ever needs hot rebuilds, revisit
UIDVALIDITY handling first.

### Folder snapshot semantics
`SELECT` loads the folder once into `self.msgs` for the session. There is no
refresh on `NOOP`/`CHECK` and no `* n EXISTS` push, so mail imported mid-session
shows only after re-select. Acceptable because the sync is complete and the
archive is effectively static. Improvement path: reload in `NOOP`/`CHECK`, diff
UIDs, send `EXISTS`.

### Folder names
Passed through from `folders.name`; delimiter is `/`. Gmail labels may be
non-ASCII, so modified UTF-7 (RFC 3501 5.1.3) is implemented
(`utf7_encode`/`utf7_decode`); `LIST` patterns are matched against the
**encoded** names and `SELECT`/`STATUS` decode the client's name. Parent folders
of `A/B` are not synthesised (no `\Noselect` entries) and no special-use
attributes are sent. Hiding is by `fnmatch` patterns (`hide_folders`) applied in
the backend (so hidden folders are also unselectable), but not in `--verify`.

### Multi-account design
- **One `[account:LOGIN]` section per repository; the login name selects the
  repository.** Chosen over a single login exposing every account as top-level
  folders (`alice@x/INBOX`). That alternative needs only one password but gives
  no isolation, produces awkward folder names, and was rejected. If all accounts
  are the owner's, either would do, so isolation decided it.
- Isolation is **structural**: `LOGIN` sets `self.backend`; every other handler
  uses `self.backend`, and no code path holds two backends in one session. Do not
  add features that look across accounts (for example a combined search).
- Per-account settings are `path`, `uidvalidity`, `hide_folders`. Shared settings
  (server, TLS, logging, password file) stay global. Each account's
  `UIDVALIDITY` auto-derives from its own `repository.json`; values are usually
  distinct but can collide when repositories share the same creation timestamp
  to whole-second precision.
- All accounts are opened and validated at startup (`build_accounts`), so a bad
  path fails immediately with an error prefixed `[account:NAME]`, not at first
  login. Account names are lowercased; client logins are matched
  case-insensitively; names may not contain whitespace or `:` (the password-file
  delimiter).
- The earlier single-account format (`[repository]`, `[auth] user/password`,
  `IMAP_PASSWORD`) was **removed, not kept as an alias**, because plaintext
  passwords cannot coexist with the hashed-only policy. `load_config` detects
  the old format and prints a migration pointer. Keep that check as long as
  anyone might still hold an old config.
- Passwords come only from the password file; they are never in the `.ini` and
  there is no environment-variable path.

### Password storage
- Requirement from the owner: passwords must be **salted and hashed**, kept in a
  file separate from the `.ini`.
- File: `login:scrypt$N$r$p$salt$hash` per line (`#` comments, blank lines
  allowed), default `imap_archive_server.passwd` beside the `.ini`. Salt = 16
  random bytes per password; digest = 32 bytes; base64 is URL-safe without
  padding so the line contains no `=` or `+/`. The format is self-describing,
  so cost can be raised later and old lines keep verifying.
- **scrypt via `hashlib`** (standard library, no dependency) rather than
  PBKDF2/bcrypt/argon2: stronger than PBKDF2 against GPUs, and avoids adding
  `bcrypt`/`argon2-cffi`. Parameters N=2^15, r=8, p=1 (~32 MiB, about 0.1 s on a
  desktop-class CPU; slower on a Pi, **not yet measured on the owner's Pi**).
  `maxmem` is set explicitly because OpenSSL's default 32 MiB cap would reject
  these parameters. `parse_hash` bounds N, r, p so a corrupt file cannot request
  absurd memory.
- Hash checks run in the default thread executor (`hashlib.scrypt` releases the
  GIL), so one login never blocks the event loop; an `asyncio.Semaphore(2)` caps
  concurrent hashes to bound CPU/memory under a login flood.
- **Unknown users** are checked against a dummy hash created at startup, so
  response time does not reveal whether a login exists. A failed login sleeps
  1 s, and the connection is closed (`* BYE`) after 3 failures. There is no
  per-address lockout (`allow_networks`/firewall cover that).
- `--set-password LOGIN` (via `getpass`, twice) rewrites one line atomically
  (temp file + `os.replace`, mode 600) and preserves all other lines and
  comments. It requires a matching `[account:LOGIN]`. When stdin is not a TTY,
  `getpass` reads stdin, which the tests use for scripting.
- The server refuses to start if an account lacks a password; it only *warns*
  for password-file entries without an account and for group/other-readable
  files. The file is read once at startup (no reload; restart to apply changes).
  A `SIGHUP` reload is a possible improvement.
- `LOGIN` is refused (`BAD`) on an already-authenticated session so a session
  can never switch accounts.

### TLS and the network
- Single-factor `LOGIN` over **plaintext by default**; the server does **not**
  advertise `LOGINDISABLED` or `STARTTLS`, so plaintext login always works.
- TLS is **implicit only** (an `ssl` context passed to `asyncio.start_server`,
  like port 993). STARTTLS is not implemented; adding it means upgrading the
  transport mid-connection and advertising `STARTTLS` / `LOGINDISABLED`.
- Plaintext by default is a conscious choice for a first LAN test; Thunderbird
  accepts it after a warning. Stricter clients may refuse it (untested).
- `allow_networks` is an app-level CIDR allow list (handles IPv4-mapped IPv6
  addresses). It supplements, not replaces, a firewall.

### Configuration design
The owner asked for configurable items in an `.ini` beside the script, each
documented with a sensible default.

- `GLOBAL_SCHEMA` / `ACCOUNT_SCHEMA` list every valid `section -> option ->
  default` (`None` = required). **Unknown sections/options are rejected** to
  catch typos. When adding an option: add it to the schema, `Config` or
  `AccountCfg`, `load_config`, and **document it in `imap_archive_server.ini` and
  `README.md`**.
- `ConfigParser(interpolation=None)`: no `%` interpolation (`%40` in repository
  paths would otherwise break).
- **No inline comments**, deliberately: values such as paths or future options
  may contain `#` or `;`. Comments must be on their own line.
- **Indentation pitfall (the owner hit this):** an indented option line is a
  continuation of the previous value, so a stray indented `allow_networks = ...`
  after `port = 1143` produced "port must be an integer". `load_config` now
  reports the offending value and has a `hint()` that detects a newline in the
  value (indented continuation) or a trailing comment. Keep these messages.
- Default port is 1143 so no privileges are needed. Ports below 1024 need root or
  `cap_net_bind_service` (which applies to all Python scripts, hence the
  documented preference for a firewall redirect).
- Relative paths resolve against the `.ini`'s folder, not the current directory.

### Shutdown
`serve()` installs `SIGINT`/`SIGTERM` handlers that set an `asyncio.Event`,
close the listener and every tracked client writer, then wait up to 5 s for
`wait_closed()`. Explicit writer closing is required: on Python 3.12+
`Server.wait_closed()` waits for all connections, so an open Thunderbird
session would otherwise hang shutdown. This was added after the owner saw a
`KeyboardInterrupt` traceback on Ctrl-C, and it also makes `systemctl stop`
(SIGTERM) behave.

### Concurrency model (event loop + worker threads)
- The protocol layer is asyncio, but everything that blocks (SQLite queries in `folders()`/`load()`,
  reading message files, `email` parsing, SEARCH predicates) runs on a dedicated
  `ThreadPoolExecutor(WORKER_THREADS=4)` through `Session._run()`. Before this, one client's
  `FETCH 1:* (ENVELOPE BODYSTRUCTURE)` froze every other connection for its whole duration
  (measured: 2.4 s worst-case NOOP latency for another client on 3,000 messages; now ~15 ms).
- Long jobs run in slices (`FETCH_SLICE_SECONDS`, `SEARCH_SLICE_SECONDS`, 50 ms; FETCH also stops a
  slice at `FETCH_SLICE_BYTES`). After each slice the results are sent from the event loop, so
  memory per slice stays small, back-pressure (`drain`) applies between slices, and a vanished
  client is noticed. Metadata-only FETCH (`UID FLAGS INTERNALDATE RFC822.SIZE`, `LIGHT_ITEMS`)
  needs no file and stays on the loop, yielding between slices.
- **Thread-safety rule:** a session processes one command at a time and never shares state with
  another session, so a session's `msgs`/`cache` are only touched by one thread at a time. Do not
  introduce shared mutable state between sessions, and do not start a second concurrent job in the
  same session (no pipelined execution of commands) without revisiting this. `ArchiveBackend` opens a
  fresh SQLite connection per call inside the worker thread, so it needs no locking.
- Password hashing keeps using the loop's default executor behind `auth_gate` (2 at a time). It is a
  separate pool on purpose, so a login flood cannot starve readers and vice versa.
- The GIL still serialises pure-Python parsing, so this gives fairness, not parallel speed-up. Real
  multi-core use would need processes, which is not worth it for this workload.
- A FETCH error (for example a missing file) stops the slice; responses built before the failing
  message are sent first and the error is raised afterwards, exactly as the old one-message loop behaved.

### Timeouts and resource limits
- `[server] login_timeout` (default 120 s) is one absolute deadline for logging in, measured from the
  connection. `idle_timeout` (default 1800 s, the RFC 3501 minimum) applies between commands once
  logged in. Both wrap `read_command()` in `asyncio.wait_for`, so a literal that never completes is
  covered as well. Time spent *executing* a command is never counted. 0 disables either.
- `send()` bounds `drain()` with `WRITE_TIMEOUT` (120 s) and raises `ConnectionError` for a client that
  stops reading. `max_connections` (default 100) rejects extra connections with `* BYE`.
- Input limits: command line up to the StreamReader limit (64 KiB); `MAX_LITERAL` / `MAX_COMMAND_BYTES`
  (10 MB). An over-long line or an oversized `{n+}` literal is fatal (`* BYE`, bounded
  `_discard_input()` so the close does not reset the connection and lose the BYE). An oversized
  synchronising `{n}` literal gets a tagged `NO [TOOBIG]` *without* sending `+`, which keeps the
  connection in sync.
- Logging: `command_label()` (tag and command name only) is the only part of a command line that may be
  logged, because a LOGIN line contains the password. Keep it that way.
- **Parser limits** (`MAX_NESTING` 100, `MAX_TOKENS` 10,000): `tokenize()` refuses deeper parenthesis nesting
  or more items with `BAD`; `parse_search()` counts depth too, including `NOT NOT NOT ...` and `OR` chains,
  which recurse without parentheses. Before this, nesting of about 500 levels hit Python's recursion limit
  and answered `NO internal error` with a traceback in the log. The tokenizer itself is iterative.
  `parse_set()` now returns sorted, merged, disjoint ranges and `in_set()` bisects them. The old linear scan
  made a 10,000-element set on a 20,000-message folder stall every client for about 8 s (now 0.1 s). Because
  of that no limit on the number of set elements was added (the spec suggested 10,000): the 64 KiB command
  line bounds the length and membership is O(log n). `in_set()` REQUIRES a `parse_set()` result.
- **Login throttling** (`LoginThrottle`): per client IP, in memory, event-loop thread only (no locks).
  `login_fail_limit` failures within `login_fail_window` block the IP for `login_block_seconds`. Blocked IPs
  are refused at accept time (`* BYE`) and, for connections already open, in `cmd_login` *before* any
  scrypt work. Success clears the count. No per-account lockout, on purpose (it would let an attacker lock
  the owner out). Bounded to `MAX_TRACKED` (10,000) addresses, oldest dropped first. IPv4-mapped IPv6 is
  normalised; `no_throttle_networks` is exempt. It applies to `LOGIN` only; add it to `AUTHENTICATE` when
  that exists. The clock is injectable for tests.

### Statistics and slow-command log
`Stats` (counters) is created in `serve()` and shared with every `Session`; only the event-loop thread
touches it. Command names come from `stat_name()`, which only returns names of real `cmd_*` handlers
(`(unknown)` otherwise) so a client cannot grow the table. Counters are updated in `Session.run()`'s
`finally:` (so every command is counted once, even on errors) and in `send()` (bytes). The slow-command
warning uses the same place and logs tag, command name, duration, account and peer, never arguments.
Output: periodic `stats:` line (`[logging] stats_interval`), `SIGUSR1`, and a final line at shutdown when
the interval is above 0. Nothing in a stats line may ever contain arguments, folder names, account names or
message content; `StatsAndSlowCommandTests` asserts that.

### Configuration checks and startup
`check_tls()`, `check_passwords()`, `check_accounts()` and `check_bind()` return `(level, text)` findings;
`run_check_config()` prints them and sets the exit status (0 ok, 1 failures or warnings with `--strict`, 2
config unreadable); `startup_checks()` runs the TLS and account checks at normal startup (failures abort,
warnings are logged; passwords are already checked by `build_accounts`). `REQUIRED_COLUMNS` lists the
tables and columns the server reads: update it whenever a query uses a new column, or `--check-config` and
the startup check will miss (or wrongly report) it. Certificate expiry uses `ssl._ssl._test_decode_cert`
(a private CPython helper, guarded; the expiry check is skipped if it is missing) because the standard
library has no public certificate parser. `listeners_for()` is the one place that decides which ports and
TLS modes are opened; `serve()` and `check_bind()` both use it. A database that is locked at startup is a
WARN, not a FAIL. The Python version check (`python_too_old()`, `MIN_PYTHON`) runs first thing at import.

### Read-only invariant
Every mutating command (`STORE`, `COPY`, `EXPUNGE`, `APPEND`, `CREATE`,
`DELETE`, `RENAME`, and the `UID` forms) returns `NO [READ-ONLY]`. `SELECT`
reports `[READ-ONLY]` and empty `PERMANENTFLAGS`. Do not weaken this without
revisiting the UID scheme (see above), flag storage (local `is_read` /
`is_starred` live in the importer's database, which this server must not
write), and the importer's concurrency model (it has no concurrent-run
protection).

## 5. Protocol implementation notes

- Argument parsing: `tokenize()` handles atoms, quoted strings, nested
  parentheses, and treats `[...]` as part of an atom (so `BODY.PEEK[HEADER.FIELDS
  (From To)]<0.100>` is one token). Quoted strings and atoms are
  indistinguishable after tokenizing (fine for this command subset).
- Client literals (`{n}` / `{n+}`) are read in `read_command()` and folded into
  quoted strings (max 10 MB). `LITERAL+` is **not** advertised though `{n+}` is
  tolerated.
- `section_data()` (regex `SPEC`) handles `HEADER`, `HEADER.FIELDS[.NOT] (...)`, `TEXT`, `MIME`,
  numeric paths and the empty section by slicing `Loaded.tree` (the `scan_mime()` result).
  Numbering is RFC 3501 6.4.5 (`message_parts()`, `sub_parts()`, `find_part()`): a message that is not a
  multipart has one part `1`; the parts of a `message/rfc822` part are the parts of the attached message,
  so `3.1` is the first part inside message 3, `3.HEADER`/`3.TEXT` are the attached message's header and
  body, `3.MIME` is part 3's own header. For a part that is not `message/rfc822`, `n.HEADER` and `n.TEXT`
  fall back to the part's own header and body (tolerant, as before). A top-level `message/rfc822` message
  has the attached message as its part `1`.
- `scan_mime()` follows the email parser's rules for well-formed messages (boundary lines are
  `--boundary[--]` plus blanks, text before the first and after the closing delimiter is ignored, a digest
  item without Content-Type is a `message/rfc822`) so BODYSTRUCTURE stays the same. A part ends before the
  line break that belongs to the next delimiter; with no closing delimiter the last part runs to the end of
  the message. Only `\n` and `\r\n` are line breaks. A multipart with no usable boundary or no parts, and
  nesting deeper than `MAX_MIME_DEPTH` (100), stay one opaque part. Only `message/rfc822` is descended
  into; other `message/*` types are leaves.
- `BODYSTRUCTURE` (`bodystructure(MimePart, ext)`) is built recursively; `message/rfc822` parts include the
  inner envelope and structure. Sizes are `end - hdr_end` and lines are `\n` counts of the same bytes.
  Extension data (disposition, language) is included for `BODYSTRUCTURE`, omitted for `BODY`.
- `ENVELOPE` header values are unfolded but left MIME-encoded (clients decode
  `=?utf-8?...?=` themselves). Non-ASCII/special strings are sent as literals.
- `SEARCH` evaluates predicates over the in-memory message list; header searches
  decode RFC 2047; `BODY`/`TEXT` use decoded text parts (`Loaded.text`).
  Body searches read files, so they are slow over big folders. `CHARSET` is
  accepted and ignored. Unsupported keys return `BAD`.
- Unknown commands return `BAD`; a missing file during FETCH returns
  `NO <strerror>` and logs, rather than crashing the connection.
- `RECENT` is always 0; `UNSEEN` is not sent in the `SELECT` response.
- Per-connection cache: an `OrderedDict` of parsed messages (least recently used evicted), size
  `cache_messages`. `msg_size()` returns the DB value and never reads the file.

- `SEARCH` evaluates its predicate on a worker thread, `SEARCH_SLICE_SECONDS` (0.05 s) at a time (see
  "Concurrency model"). Between slices it checks `reader.at_eof()`; if the client disconnected during a
  long search, `ClientGone` stops processing quietly.
- `SEARCH HEADER name ""` (and `FROM`/`TO`/`SUBJECT ""`) matches only messages that *have* the header
  (RFC 3501); before, it matched every message.
- `SUBSCRIBE` and `UNSUBSCRIBE` are accepted after authentication but do not
  persist or alter anything. `LSUB` simply runs the same folder listing logic as
  `LIST`; there is no subscription store or subscription filtering.

## 6. Testing

Run `python3 -m unittest discover -s tests -v` (about 2 minutes; the throttle tests wait on the
one-second failed-login delay). Details:

- `tests/repo_factory.py` builds synthetic repositories from the importers' table layout (Gmail schema 2
  and generic-IMAP schema 1) in a temp directory. `tests/harness.py` starts the server as a subprocess
  from a generated `.ini` and provides a raw-socket IMAP client (literals included). Everything is
  black-box through the real command line, config and sockets. `ARCHIVE_SERVER=path` runs the suite
  against another copy of the script.
- `tests/test_server.py` groups: `ProtocolTests` (LIST/STATUS/SELECT/FETCH sections/SEARCH keys/refusals,
  byte-exact `BODY[]`, characterisation of multipart sub-parts), `GenericImapRepositoryTests` (repository written by the generic IMAP importer: sha256 file names, dot-delimited folders, `--verify`), `AuthTests`, `RobustnessTests`
  (login/idle timeouts, connection limit, over-long lines, oversized literals, garbage, abrupt
  disconnects), `DamagedArchiveTests` (missing/corrupt files, `--verify`), `TlsTests` (implicit TLS,
  needs the `openssl` command), `ShutdownTests` (SIGTERM idle and mid-FETCH), `ConcurrencyTests`
  (another client's NOOP latency while a big FETCH/SEARCH runs, 3,000 messages), `StatsAndSlowCommandTests`
  (exact counters via SIGUSR1, periodic and final lines, no content in the line, slow-command warning),
  `ParserLimitTests` (nesting/NOT/OR/item limits, no traceback, long message sets), `LoginThrottleTests`
  (block, expiry, reset on success, exempt network, window, off switch), `CheckConfigTests`
  (`--check-config` outcomes and exit codes, TLS, bind, startup refusal/warnings), `InboxCaseTests`,
  `MimeScannerTests` (offsets consistent on the corpus, scanner output equals what 300 random messages were
  built from, shape agrees with the email parser, sizes equal the bytes fetch returns, 2,500 damaged-message
  mutations never crash, the RFC 3501 6.4.5 numbering example, 8-bit parts, LF-only, digests, depth limit),
  `MimeServerTests`, `MetaCacheTests` (cache off/cold/warm identical on 100 messages and two repository layouts,
  restart, no files needed for cached metadata, stale and damaged entries, unusable and damaged cache files,
  `state_dir` rules), `BuildCacheTests`, `UnitTests` (including the throttle logic with a fake clock,
  `parse_set`/`in_set` against a naive scan, `python_too_old`, `MetaCache` behaviour and thread safety).
  The harness passes `auth_opts`, `logging_opts` and `tls_opts` through to the generated `.ini`.
- `tests/compare_servers.py OLD.py [NEW.py]` sends ~130 commands to two versions of the script over the
  same repository and prints every reply that differs. Run it before and after any refactoring of the
  protocol or MIME code; it is the main safety net for "don't change behaviour" work. Against the version
  before the MIME scanner it reports 11 differences, all of them in the list of intended differences below;
  against the current version it must report none.
- `tests/compare_mime.py OLD.py [NEW.py] [--only NAME] [--show N]` does the same for the MIME corpus
  (`tests/mime_corpus.py`: 45 awkward messages x `BODYSTRUCTURE`, `BODY`, `ENVELOPE`, `RFC822.HEADER`,
  `RFC822.TEXT` and 88 section specifiers). Use it before changing `scan_mime()` or the section code, and
  read every difference. `mime_corpus.generate(rnd)` builds random well-formed messages whose part
  boundaries are known, which `MimeScannerTests` checks the scanner against; add new awkward cases to the
  corpus, not just to a test.
- Setting a password from a script: use `--set-password LOGIN --password-stdin`, never piped input to the
  prompting form. `getpass.getpass()` reads the real terminal (`/dev/tty`) when one exists and ignores a pipe, so
  piped input only works without a terminal. The harness uses `--password-stdin`; `tests/bench.py` (standalone)
  writes the hash with the server's own `hash_password`/`set_passwd_entry`. This was found when `bench.py` was
  run from an interactive shell on the Pi and silently set the wrong password.
- `tests/bench.py` (not in the normal run) times whole-folder commands with the cache off/cold/warm and
  `--build-cache`; run it on the Pi before deciding the cache default. It is deliberately a single
  self-contained file (its own repository builder, server launcher and client, `--server PATH`), because the
  owner copies single files to the Pi; do not make it import from `tests/`.
- `tests/test_features.py` (2026-12): `ListHierarchyTests`, `SpecialUseTests`, `ListExtendedTests`,
  `CapabilityAndSelectTests`, `ExtraFlagsTests`, `TextRulesTests`, `SearchKeyTests`, `EsearchTests`, `SortTests`
  (including 40 random criterion combinations on 150 random messages checked against an independent comparison-function
  sort), `BinaryTests`, `GmailExtensionTests`. The cache-equivalence battery in `MetaCacheTests` also runs SORT, SENT*
  and ESEARCH with the cache off, cold and warm. Mutation-checked: eleven deliberately broken versions of the new code
  are all caught.
- **Intended differences, points 5 and 6 release (2026-12)** against the previous version (the 10 differences
  `compare_servers.py` shows): the greeting and `CAPABILITY` list more tokens; `LIST`/`LSUB` lines gain
  `\HasChildren`/`\HasNoChildren` (and special-use) attributes and list missing parents as `\Noselect`; for generic IMAP
  repositories the importer's delimiter is reported instead of `/`; `SELECT`/`EXAMINE` gain `* OK [UNSEEN n]`;
  `\Answered`/`\Draft` appear in FLAGS for generic IMAP repositories; text matching uses `casefold()` and NFC instead
  of `lower()`; `STATUS` and `LIST` now come from SQL.
- **Intended differences, MIME scanner release (2026-11-27)** against the version before it (each was
  checked in `compare_mime.py` output): (1) `BODY[n.HEADER]`, `n.TEXT`, `n.k` for attached `message/rfc822`
  parts follow RFC 3501 numbering (old: the part's own header, the whole attached message, an extra level);
  (2) sub-parts are the exact stored bytes, so the old regeneration artifacts are gone: 8-bit text in a
  non-UTF-8 charset was re-encoded as UTF-8 (wrong bytes and size), bare LF in a part became CRLF (and sizes
  counted it), the final line break after a nested multipart was added back, a header block without a blank
  line got one, a part without headers returned its body as its MIME header, digest items had a bogus size,
  an empty attached message had size 2; (3) the last part of a multipart with no closing delimiter keeps its
  final line break; (4) top-level `BODY[HEADER]`/`BODY[TEXT]` of an LF-only message are cut at the first blank
  line (old: whole message / empty); a message that starts with a blank line has an empty header; (5) a
  top-level `message/rfc822` message has the attached message as part `1`; (6) a multipart with no parts is one
  opaque part with its exact body; (7) nesting deeper than 100 is cut off. Earlier release: empty-string
  `HEADER` search needs the header to exist.
- The latency tests assert generous bounds (worst NOOP latency under 0.5 s) so they should not be flaky
  on a Pi, but they are timing-based; if one fails on slow hardware, look at the printed numbers first.
- `run_server_test.py` (older) needs the importer modules and a fake IMAP server that are not in this
  repository; it is kept as an end-to-end smoke test for the owner's full tool chain.

Still not covered: Apple/iOS/Outlook clients, STARTTLS (not implemented), very large repositories (100k+
messages), running against a live importer, and non-CPython interpreters. Only Python 3.12 has been used
for testing; Python 3.11 is the required minimum (section 1) and the server now refuses to start on an
older version (the check is unit-tested with fake version numbers, not on a real older interpreter).

Gotchas for writing tests:

- `imaplib.IMAP4.select()` raises when the server returns `[READ-ONLY]`; call
  `select(name, readonly=True)`. `imaplib` is much more forgiving than real clients, which is why the
  suite mostly uses the raw client.
- Use a real Thunderbird session for anything client-specific.

## 7. Known gaps / backlog (rough priority)

1. **systemd unit** (agreed, deliberately deferred until bugs/changes settle):
   dedicated or `pi` user, `Restart=on-failure`, restrictive sandboxing, read
   access to every account's repository directory (plus write on those
   directories for SQLite WAL files) and to the password file. SIGTERM is
   already handled.
2. Persisted ENVELOPE/BODYSTRUCTURE cache (sidecar SQLite, never in
   `repository.db`) if first-open of large folders is slow on the Pi.
2b. Measure `hash_password` cost on the Pi and tune `SCRYPT_N` if logins are
   slow (Thunderbird opens several connections at once; two hashes run at a
   time).
2c. Optional `SIGHUP` reload of the password file and account list.
3. Refresh on `NOOP`/`CHECK` with `EXISTS` for live-sync visibility.
3b. (done 2026-11-27: byte-offset MIME scanner, see section 4 and "Intended differences" in section 6.)
4. Confirm the `internal_date` format against real data and simplify
   `parse_date()`.
5. STARTTLS, `NAMESPACE`, `IDLE` (only if some client needs them).
6. Folder polish: parent `\Noselect` entries, special-use attributes
   (`\Sent`, `\Trash`, `\Junk`, `\All`), a rename map for Gmail system labels.
7. `SENTSINCE`/`KEYWORD` search keys. (Descending into `message/rfc822` parts is done.)
8. If write features are ever added: sidecar UID table (see section 4), and a
   design for where local flags/folder changes are stored without fighting the
   importer.

### Done from the spec doc (2026-11-27)
Statistics and slow-command logging (H4), login throttling (H1), parser limits (H2, parser part only: the
per-IP connection cap, a command-rate limit and a configurable literal size are not done), `--check-config`
and startup checks (H3), the Python 3.11 startup check, the offset-based MIME scanner (Q8) and the
metadata cache (P1) with `--build-cache`. Notes on each are in section 4.

Then (2026-12): hierarchy-aware LIST with the importer's delimiter and synthesised parents (C2), special-use
folder roles (C3), LIST-EXTENDED/LIST-STATUS subset (C3), `capabilities()`/NAMESPACE/ID/UNSELECT/LITERAL+/CHILDREN
(C4), `[UNSEEN n]` and SQL `STATUS` incl. `SIZE` (C5, Q3), `\Answered`/`\Draft` for generic IMAP repositories (C6),
the search keys `KEYWORD`/`UNKEYWORD`/`SENT*`/`OLDER`/`YOUNGER`/`CHARSET` (Q1), ESEARCH (Q2), SORT (Q4), BINARY
(Q6), the Gmail extensions (Q7) and `TextRules` (`search_language`). **Not done, by the owner's choice: THREAD
(Q5)** ("I don't want threaded conversations (yet)"). Also not done: IDLE and live updates (L1-L4), STARTTLS and
AUTHENTICATE (C1), `ENABLE`, CONDSTORE/QRESYNC (P3), the full-text index (P2), `DISPLAYFROM`/`DISPLAYTO`, `X-GM-RAW`,
the per-IP connection cap and command-rate limit (H2), H5. Design notes for the 2026-12 work:

### Folder list, capabilities, text handling (2026-12)
- **`Session.capabilities()`** is the only place the capability list is built (greeting, CAPABILITY, the
  `[CAPABILITY ...]` code in the reply to LOGIN). Account-specific tokens (`SPECIAL-USE`, `X-GM-EXT-1`) are added
  once `self.backend` exists. Never advertise a token the code does not fully implement.
- **LIST** (`_parse_list_args`, `_list`): entries = stored visible folders plus *synthesised parents* (every prefix of
  a name at the delimiter that is not itself a folder; `\Noselect \HasChildren`; `SELECT`/`STATUS` on them is `NO`
  because they are not in `folders`). `\HasChildren` means some entry starts with `name + delimiter`. `%` is
  `[^<delimiter>]*`. Matching is done on the UTF-7 encoded name; `LIST "" "inbox"` finds `Inbox`. The special
  forms: `LIST "" ""` (root; also for a list of patterns `("")`), selection option `SPECIAL-USE` only, return
  options `CHILDREN`, `SPECIAL-USE`, `STATUS (...)`; anything else is `BAD`, never ignored. LSUB uses the same code
  but takes no extended syntax.
- **Delimiter** (`ArchiveBackend._detect_delimiter`): Gmail `/`; generic IMAP the single value in
  `folders.delimiter`, else `/` (mixed values log a warning). It is used by LIST, NAMESPACE and parent synthesis.
- **Special-use** (`SPECIAL_USE_ROLES`, `GMAIL_ROLE_NAMES`, `IMAP_ROLE_NAMES`, `ArchiveBackend.special_roles()`):
  explicit `special_use_<role>` wins and never falls back; otherwise the first default name that matches exactly,
  ignoring case (sorted folder order). The Gmail table has both `[Gmail]/...` names and the label ids the Gmail API
  importer stores (`SENT`, `TRASH`, ...). `has_special_use()` is decided at start-up (it only controls whether the
  token is advertised); the attributes themselves are computed at every LIST.
- **`ArchiveBackend.status()`** is plain SQL (no `Msg` objects), so STATUS and LIST-STATUS are cheap; it must stay in
  agreement with `load()` (same joins; UIDNEXT = highest id + 1; UNSEEN = rows with `is_read` false); a test checks
  STATUS against SELECT and SEARCH UNSEEN.
- **`load()`** adds, for generic IMAP repositories (`has_sources`), `\Answered`/`\Draft` from
  `imap_sources.server_flags` of *this folder's* rows (lower-case in the database; matched with a regex), and for
  Gmail repositories with the extension tables (`gmail_ext`) `Msg.gm_id`/`gm_thr` (hex text -> int). Labels are
  loaded on first use per session (`all_labels()`, `Session._labels`, reset on SELECT).
- **Text rules** (`TextRules`, `TEXT_RULES`, `[server] search_language`): `fold()` is NFC + `casefold()`;
  `base_subject()` implements RFC 5256 2.1; `sort_key()` is `fold`. Everything that compares text (header/BODY/TEXT
  search, SORT) goes through `Session.rules`; `Loaded` takes the fold function. Stored data stays unfolded. Add a
  language by adding a class to `TEXT_RULES`. TEXT searches still compare the raw bytes with `lower()` as before.
- **Charset handling:** `read_command` decodes the command line and literals with `surrogateescape`, so no bytes are
  lost. `run()` converts back to the old "replace" behaviour for every command except SEARCH, SORT and UID; those
  go through `prepare_search_tokens()`, which re-encodes each string to the client's bytes and decodes it with the
  given `CHARSET` (strict) or as UTF-8 with replacement (no CHARSET). `is_text_charset()` rejects bytes-to-bytes
  and str-to-str codecs (`hex`, `rot13`, `zlib`, ...), which `codecs.lookup` accepts. Unknown -> `NO [BADCHARSET ...]`.
- **Search keys:** `SENT*` use the day as written (`parsedate_tz`; `sort_fields()[4]`, cached as `d_day`); missing or
  unparseable Date never matches. `OLDER/YOUNGER` use `now` taken when the search is parsed. `KEYWORD` matches nothing.
- **ESEARCH:** `_search` recognises a leading `RETURN (...)`; the reply needs the command tag, so `run()` sets
  `Session.tag`. **SORT:** `_sort` runs the search (`_matching`), computes every criterion's key in worker-thread slices
  (`_sort_keys_chunk`) and sorts with one stable pass per criterion, last first (`reverse=` keeps the order of equal
  keys, so ties stay in sequence order as RFC 5256 requires). Sort inputs come from the metadata cache (`sortf`,
  `cols[4]`) or are computed from the header block by the same `sort_fields()`.
- **BINARY** (`binary_item`, `decode_transfer_encoding`): numeric part paths only; composites and attached messages
  and `BINARY[]` are returned undecoded; unknown CTE `NO [UNKNOWN-CTE]`; `binary_max_bytes` `NO [TOOBIG]`; the data is
  a `~{n}` literal8. **Gmail extensions:** only when `backend.gmail_ext`; other repositories get `BAD` and no token.
- **Cache format 2** adds `a_from`, `a_to`, `a_cc`, `d_sent`, `d_day` (first-address mailboxes, sent time, sent day);
  `_setup()` drops and recreates the table when the stamp differs, so an older cache is emptied on first start.

### Metadata cache (P1; `[server] metadata_cache`, default off; `[server] state_dir`)
`MetaCache` (one SQLite file per account, `state_dir/<url-quoted login>.meta.sqlite`, WAL +
`synchronous=NORMAL`) stores per message: ENVELOPE bytes, BODYSTRUCTURE and BODY bytes, the zlib-compressed
top-level header block, and the decoded text of `CACHE_COLUMNS` (From, To, Cc, Bcc, Subject). `compute_meta()`
builds a `MetaRow` from the message bytes; the cache-off paths compute the same things with the same functions,
which is what makes cached and uncached replies identical. Rules to keep:
- **Validity key:** `message_id` + `sha256` + `size` from the repository. Anything else is a miss and is
  overwritten. Only messages whose file matches its recorded size and SHA-256 are ever stored (`meta_for()`).
- **Derived data only, outside the repository.** `check_state()` refuses a `state_dir` inside a repository.
- **Never fails a request.** `MetaCache._fail()` switches it off for the run with one warning (lock/busy errors
  are transient and only counted). A damaged file is deleted and recreated. `broken` makes every call return
  None, so callers fall back to the message files.
- **Format stamp:** `CACHE_FORMAT` + Python major.minor; a mismatch empties the cache. BUMP `CACHE_FORMAT` when
  `envelope()`, `bodystructure()` or `scan_mime()` output changes, or stale entries will be served.
- **Threads:** a connection and a write buffer per thread (`threading.local`); `put()` buffers, `flush()` writes
  (called at the end of every `_fetch_chunk`/`_search_chunk`, or at 200 rows). Counters are updated under a lock.
- **Served from the cache:** ENVELOPE, BODYSTRUCTURE, BODY, `RFC822.HEADER`, top-level `BODY[HEADER]`,
  `BODY[MIME]`, `BODY[HEADER.FIELDS[.NOT] ...]`, and the FROM/TO/CC/BCC/SUBJECT/HEADER search keys
  (`Session.header_text()`; other header names are parsed from the cached header block). Everything else reads the
  file. `fetch_item()` no longer loads the file up front, so a cache hit opens nothing.
- **Deviation from the spec doc:** the search columns are stored decoded but NOT case-folded; the query folds
  (`.lower()`, as before), so the cache has no dependency on the future `TextRules` object. When Q1 introduces
  `TextRules`, cached text is still valid; only comparisons change.
- `--build-cache` (`build_cache_cmd`): resumable (skips valid entries), reports missing/mismatching files, safe
  while the server runs. It deliberately works even when `metadata_cache` is off (an explicit command should not
  refuse; it prints a note that the server will not use the cache until the option is on), flushes every line
  (output may be piped) and prints why a cache file cannot be used (`MetaCache.last_error`). `Stats`' line gets `meta_*` fields only when a cache is on.
- Measured on a development machine, 4,000 messages / 170 MB: ENVELOPE pass 2.4 s off, 3.5 s cold, 0.2 s warm;
  header searches 1.6 s off, 0.04 s warm; about 1.4 KB per message on disk (synthetic short headers; real
  headers compress to 2-4 KB). `tests/bench.py` produces these figures; run it on the Pi.

### Decisions already made about the backlog (owner, 2026-11-25)
- The web client is the only required client; priorities follow from that
  (performance, correct MIME parts and robustness before compatibility).
- Python 3.11 minimum.
- Text matching (SEARCH, and later SORT/THREAD and any full-text index) may be
  **English-only for now**, but must be written so other languages can be added:
  route every case-folding, normalisation and base-subject (`Re:`/`Fwd:`) decision
  through one small "text rules" object selected by a `search_language` option
  (only `en` accepted today), instead of scattering `.lower()` calls. Anything
  persisted (metadata cache, full-text index) must record which rules built it so
  a language change forces a rebuild.
- Live updates (`NOOP`/`IDLE` refresh) are **off by default**; when enabled the
  refresh interval is configurable in the `.ini`.
- A future `state_dir` may live on an SD card or an SSD; use
  `tools/inspect_repository.py` to estimate its size for a real archive.
- **No THREAD (owner, 2026-12):** "I don't want threaded conversations (yet)". Do not add `THREAD` or conversation
  grouping without being asked. (`X-GM-THRID` is plain data for Gmail repositories, not threading.)
- The owner has switched the metadata cache on for their server (2026-12) and reports good results. Whether the
  *shipped* default should become on is still open. The cache exists (default off);
  decide after running `tests/bench.py` on the Pi. Measured so far (development machine): first pass 1.5x slower,
  later passes 10-40x faster, 1.4 KB per message on synthetic mail.
- **Repository types (owner, 2026-11-25):** archives will not all be Gmail; some will be generic IMAP
  (`imap-local-repository`) and some Outlook (either archived over IMAP through the generic importer, or
  through a new importer type that is not defined yet). Every feature must work on every supported type
  unless it is explicitly Gmail-only. Gmail-only things (`gm_id`, `gmail_thread_id`, the label tables,
  `X-GM-*`) belong behind capability flags on a per-repository "profile" in the backend, not behind scattered
  `application == ...` checks. Conversation grouping therefore needs two sources: Gmail thread IDs for Gmail
  repositories, RFC 5256 header-based threading for the others (see the spec doc, Q5 and G11). Folder-role
  detection (SPECIAL-USE) needs a built-in table of common folder names for generic IMAP and Outlook
  archives. Run `tools/inspect_repository.py` on a generic IMAP or Outlook archive to see whether the stored
  files keep `In-Reply-To`/`References`.
- **INBOX is case-insensitive (fixed 2026-11-26).** Yahoo and Outlook.com archives store the inbox as
  `Inbox`, and `SELECT INBOX` used to fail for them (the owner's web client recovered by finding the folder in
  the `LIST` reply). `ArchiveBackend._resolve_folder()` now maps any ASCII spelling of `INBOX` to the stored
  folder (an exactly matching spelling wins; with several spellings stored the first in sort order wins);
  `LIST "" "inbox"` finds it too. Wildcard patterns and every other folder name are unchanged (exact,
  case-sensitive). **Decision:** `LIST` keeps reporting the stored name (`Inbox`) rather than renaming it to
  `INBOX`, so nothing a client already shows or remembers changes. `hide_folders` is applied to the
  resolved stored name. The check is ASCII-only on purpose (`str.upper()` would fold a dotless i into `I`).
  Tests: `InboxCaseTests`.
- **Outlook archives are generic IMAP repositories** (owner, 2026-11-25): `imap_local_repository.py` has a
  `microsoft-oauth2` mode for personal Outlook.com accounts; regular IMAP servers (Yahoo, Dovecot, ...) use
  its password mode. Both write `imap-local-repository` (schema_version 1). What that layout adds beyond the
  common columns, and what the server does not use yet: `messages.rfc822_message_id` (Message-ID header),
  `folders.delimiter` and `folders.imap_name` (the server always reports `/`; names with another
  delimiter such as `INBOX.Sent` are listed as stored, pinned by a characterisation test), and
  `imap_sources.server_flags` (raw flags per folder copy, set at import and never updated). The importer
  reads LIST attributes (`\Sent`, ...) but does not store them. The importer never mirrors later flag changes
  or deletions. The test factory has `build_imap_importer_repo()`, a verbatim copy of the importer's tables.
- Checked with `tools/inspect_repository.py` on the owner's real Gmail archive (schema_version 3,
  2026-11-25; 1,749 messages, 47.7 MB): `messages.gm_id` is 16-character hexadecimal text;
  `messages.gmail_thread_id` is populated in the same format (1,375 distinct values); `gmail_labels` and
  `gmail_message_labels` exist. So `X-GM-MSGID`, `X-GM-THRID` (hex converted to a decimal 64-bit number)
  and `X-GM-LABELS` are possible. None of 300 sampled messages had `In-Reply-To` or `References`; of 300 sampled
  messages taken from the 486 that sit in multi-message Gmail threads, only 2 had either. So
  RFC 5256 `THREAD=REFERENCES` would find few relationships (whether the importer drops these headers
  or the threads are mostly automated mail is not established); prefer `X-GM-THRID` for conversation
  grouping. Estimated state-file sizes for this archive: metadata cache about 5-7 MB, full-text index
  about 142 MB (3.9x the text), change log about 70 KB (see the spec doc, section 7).

## 8. Conventions for changes

- Run the test suite, and `tests/compare_servers.py` against the previous copy of the script, before
  and after a change. New behaviour needs a test; a deliberate change to a reply needs an entry in
  section 6's "intended differences".
- Blocking work (disk, SQLite, MIME parsing) must go through `Session._run()`; never call it directly
  from a `cmd_*` handler.

- Keep standard library only and a single file unless there is a strong reason.
- Never open `repository.db` writable and never modify repository files.
- Never log or echo passwords, never put them in the `.ini`, and never weaken
  account isolation (a session holds exactly one backend).
- Anything added to the config must be documented in the `.ini` and `README.md`,
  with a default, and be validated with a clear message that echoes the bad
  value.
- Keep user-facing error text specific (option, value found, how to fix); real
  mistakes in this project were configuration slips, not protocol bugs.
- Update `README.md` (features, config table, limitations) and this file when
  behaviour or decisions change.


## Supporting both importers (added)

The backend accepts two repository applications, listed in
`SUPPORTED_REPOSITORIES` (`application` -> allowed `schema_version` values):

- `gmail-local-repository`, schema **2 or 3** (Gmail API importer; messages
  identified in verification output by `gm_id`)
- `imap-local-repository`, schema **1** (generic IMAP importer; messages
  identified in verification output by SHA-256, with no `gm_id`)

Both provide the columns the server reads: `folders.name`, `folder_messages`,
`messages(message_id, filename, message_size, sha256, internal_date,
imported_at, is_read, is_starred)` and `message_shards.directory_name`. The only
importer-specific column the server touched was `messages.gm_id` (used to label
`--verify` output); `all_messages()` now uses `gm_id` for Gmail repositories and
`sha256` for IMAP ones. `repository.json` records `mailbox` for Gmail and
`username` + `host` for IMAP; `ArchiveBackend.mailbox` is a display label only.

Adding another repository type means adding it to `SUPPORTED_REPOSITORIES` and
making sure it provides the columns above.
