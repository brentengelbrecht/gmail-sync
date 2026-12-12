# imap_archive_server

A small, read-only IMAP server that lets you browse local mail archives using a
normal mail client, such as Thunderbird. It is designed for a Raspberry Pi or
another Linux computer on a trusted local network.

## What the server does

- **Makes archived mail available over IMAP.** Connect with a mail client and
  read messages and browse folders without running a full mail server such as
  Dovecot.
- **Supports multiple mailboxes.** Configure one account per repository. Each
  login is isolated and can see only its own mailbox.
- **Reads two repository types.** It supports Gmail API archives (schema
  versions 2 and 3) and archives created by the generic IMAP importer (schema
  version 1). You can use both types at the same time.
- **Does not change your mail.** The server opens the archive database in
  read-only query mode and refuses IMAP commands that would modify messages or
  folders.
- **Keeps message files intact.** It serves the stored message bytes rather
  than rewriting the original message. It uses the recorded size for
  `RFC822.SIZE`.
- **Checks archive integrity.** It can check every message file against the
  size and SHA-256 recorded in the repository. It can also check a message when
  its raw bytes are first loaded by a client.
- **Protects logins with password hashes.** Passwords are salted and hashed
  with scrypt in a separate file; they are not stored in the `.ini` file.
- **Can use encrypted connections.** Configure implicit TLS with a certificate
  and private key. STARTTLS is not supported.
- **Uses only Python's standard library.** There are no third-party packages
  to install.

Each repository is one account. You can mix repository types freely in one
configuration file.

## Contents

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Accounts and passwords](#accounts-and-passwords)
- [Configuration](#configuration)
- [Migrating from the older single-account configuration](#migrating-from-the-older-single-account-configuration)
- [Command-line options](#command-line-options)
- [Checking archive integrity](#checking-archive-integrity)
- [Connecting a mail client](#connecting-a-mail-client)
- [Enabling TLS](#enabling-tls)
- [How folders and messages appear in IMAP](#how-folders-and-messages-appear-in-imap)
- [Supported IMAP features](#supported-imap-features)
- [Security recommendations](#security-recommendations)
- [Troubleshooting](#troubleshooting)
- [Metadata cache (optional)](#metadata-cache-optional)
- [Known limitations](#known-limitations)
- [Tests](#tests)
- [Files](#files)

## Requirements

- Python 3.11 or later. The server has been developed with Python 3.12 and run
  with Python 3.13. On an older Python it stops at once with a message saying so.
- Python built with OpenSSL support, which provides `hashlib.scrypt` for
  password hashing (standard on Raspberry Pi OS).
- One or more repository directories containing `repository.json`,
  `repository.db` and `messages/`:
  - `gmail_local_repository_api.py` — application
    `gmail-local-repository`, schema versions **2 and 3**.
  - `imap_local_repository.py` — application `imap-local-repository`, schema
    version **1**.
- Read access to the repository files. Because the database uses SQLite WAL
  mode, SQLite may need to create or update `repository.db-shm` and
  `repository.db-wal` helper files. The server does not write mail or database
  records, but the user running it will normally need write permission on the
  repository directory for SQLite to manage those helper files.

## Quick start

1. Copy `imap_archive_server.py` and `imap_archive_server.ini` into the same
   directory, for example `/home/pi/`.
2. Edit the `.ini` file and add one `[account:LOGIN]` section for each mailbox.
   For one mailbox:

   ```ini
   [account:me]
   path = /home/pi/mail-data/you%40yourdomain.com
   ```

   `LOGIN` is the username you will enter in your mail client. It does not
   have to be the mailbox's email address.
3. Set a password for that account. You will be prompted twice; the password is
   not echoed:

   ```bash
   python3 imap_archive_server.py --set-password me
   ```

   This creates `imap_archive_server.passwd` beside the `.ini` file (unless
   configured otherwise). It contains a salted hash, not the password. This is
   a password for this server; it is unrelated to your Gmail or Workspace
   password.
4. Check the archive:

   ```bash
   python3 imap_archive_server.py --verify
   ```
5. Start the server:

   ```bash
   python3 imap_archive_server.py
   ```

   Typical startup messages look like this:

   ```text
   INFO listening on 0.0.0.0:1143 (plaintext), 1 account(s)
   INFO account me: mailbox you@yourdomain.com, UIDVALIDITY 1793795584, 0 hidden-folder pattern(s)
   ```
6. Configure your mail client as described in [Connecting a mail client](#connecting-a-mail-client).

Stop the server with Ctrl-C or SIGTERM. It closes open connections and exits
cleanly.

## Accounts and passwords

### Accounts

Each `[account:LOGIN]` section represents one mailbox repository. The login
selects the repository, and the session stays bound to that account for its
lifetime. A session cannot browse another account's folders or messages.

- Logins are case-insensitive.
- Logins may not contain spaces or colons.
- Each account has one login and one password.
- The server reads all configured accounts and validates their repositories at
  startup. A bad account path or unsupported repository schema prevents startup
  and identifies the account in the error.
- The server refuses to start if a configured account has no password.

### Password storage

Passwords are stored in a separate file, never in the `.ini`. The default file
is `imap_archive_server.passwd`, with one line per account. For example:

```text
# comments and blank lines are ignored
alice:scrypt$32768$8$1$mLSK4xg0V_D-KlVdu3zstQ$HUGbr86lRbzuvmCX3Gq9vlqc...
work:scrypt$32768$8$1$p__And7a0o5lJl1iV1Flzmw$NzWKy8ymkDhvt-eHAdJC_2ec...
```

The format is `login:scrypt$N$r$p$salt$hash`:

- `scrypt` is a deliberately slow, memory-intensive password hash provided by
  Python's standard library.
- New hashes use `N=32768`, `r=8`, `p=1` (roughly 32 MiB of memory per check).
  The parameters are stored with each hash, so they can be changed for new
  passwords without invalidating existing hashes.
- Each password gets a fresh 16-byte random salt and a 32-byte hash. Both are
  URL-safe base64 without padding.

Use the command below to create or replace a password; do not edit hash lines
by hand:

```bash
python3 imap_archive_server.py --set-password LOGIN
```

The login must already have a matching `[account:LOGIN]` section. The command
prompts twice, then adds or replaces that login's line while keeping other
lines and comments. It writes through a temporary file; ensure the resulting
password file is protected with mode `600`:

```bash
chmod 600 imap_archive_server.passwd
```

For scripting, add `--password-stdin`: the password is read from one line of
standard input and nothing is prompted for.

```bash
printf '%s\n' 'the-password' | python3 imap_archive_server.py --set-password work --password-stdin
```

(Without `--password-stdin` the program asks through the terminal even when input
is piped, so a script run from an interactive shell would wait for you to type.
Older versions of this program documented piping two lines instead; that only
works when there is no terminal at all, for example under cron.)

Typing a password literally in a shell command can leave it in shell history,
so use the interactive prompt unless you are scripting in a suitably protected
environment.

Other password notes:

- Restart the server after adding an account or changing a password. The
  password file is read at startup.
- The server warns if the password file is readable by other users, or if it
  contains entries for accounts that are no longer configured.
- To change a forgotten password, run `--set-password` again. The original
  password cannot be recovered because only its hash is stored.
- To remove an account, delete its `[account:...]` section and, optionally,
  its line in the password file.
- Password checks run away from the main event loop, with at most two checks
  running at once. This prevents slow password hashing from stalling other
  clients and limits memory use during bursts of login attempts.
- Unknown usernames go through the same password-hashing work as known users,
  reducing the information exposed by login timing.

## Configuration

The default configuration file is `imap_archive_server.ini` beside the script.
Use `--config PATH` to select another file. The shipped `.ini` documents the
settings inline; the tables below summarise them.

### Shared settings

| Section | Option | Default | Meaning |
|---|---|---:|---|
| `[server]` | `host` | `0.0.0.0` | Listen address. Use `127.0.0.1` for this computer only; `::` for IPv6. |
| | `port` | `1143` | TCP port, from 1 to 65535. Ports below 1024 need extra privileges. |
| | `allow_networks` | empty | Comma-separated CIDR ranges allowed to connect, e.g. `192.168.0.0/16, 127.0.0.1/32`. Empty means no network restriction. |
| | `cache_messages` | `16` | Parsed messages cached per connection (1–10000). |
| | `verify_on_read` | `true` | Check file size and SHA-256 when raw message bytes are first loaded. Mismatches are logged but the message is still served. |
| | `login_timeout` | `120` | Seconds a new connection has to log in, counted from when it connects (0 to 86400; 0 = no limit). |
| | `idle_timeout` | `1800` | Seconds a logged-in client may send nothing before it is disconnected with `* BYE Autologout` (0 to 86400; 0 = no limit). |
| | `max_connections` | `100` | Most simultaneous connections (0 to 100000; 0 = no limit). Extra connections receive `* BYE Too many connections`. |
| | `metadata_cache` | `false` | Keep ENVELOPE, BODYSTRUCTURE, header blocks and search text in `state_dir` so big folders open fast. See [Metadata cache](#metadata-cache-optional). |
| | `state_dir` | `state` | Folder for the cache files; relative paths are resolved against the `.ini`. Must not be inside a repository. |
| | `search_language` | `en` | Rules for comparing and sorting text in `SEARCH` and `SORT`. Only `en` exists for now. |
| | `binary_max_bytes` | `67108864` | Largest message part `BINARY[n]` will decode; bigger ones get `NO [TOOBIG]`. |
| `[tls]` | `cert` | empty | PEM certificate. Setting it enables implicit TLS. Empty means no TLS. |
| | `key` | empty | PEM private key; may be empty if the key is included in the certificate file. |
| | `port` | empty | Dedicated TLS port, e.g. `1993`. Requires `cert`. If empty, TLS (when enabled) uses `[server] port`. |
| | `also_plain` | `false` | With `[tls] port` set, also open the unencrypted `[server] port`. |
| `[auth]` | `password_file` | `imap_archive_server.passwd` | Password-hash file. Relative paths are resolved against the `.ini` file. |
| | `login_fail_limit` | `5` | Failed logins from one IP address that trigger a block (0 to 1000; 0 = no throttling). |
| | `login_fail_window` | `300` | Seconds over which failed logins are counted (1 to 86400). |
| | `login_block_seconds` | `600` | How long a blocked address stays blocked (1 to 604800). |
| | `no_throttle_networks` | empty | Comma-separated CIDR ranges that are never throttled, e.g. your home network. |
| `[logging]` | `level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| | `file` | empty | Write logs to this file instead of the terminal. |
| | `stats_interval` | `0` | Seconds between `stats:` log lines (0 to 86400; 0 = off). `kill -USR1` writes one on demand. |
| | `slow_command_seconds` | `5` | Log a warning for commands slower than this (decimals allowed; 0 = never). |

### Per-account settings

Add one `[account:LOGIN]` section per repository.

| Option | Default | Meaning |
|---|---|---|
| `path` | required | Repository directory containing `repository.json`, `repository.db` and `messages/`. |
| `uidvalidity` | `auto` | Derive from `created_at` in `repository.json`, or set a fixed integer from 1 to 4294967295. |
| `hide_folders` | empty | Case-sensitive shell-style folder patterns (`*`, `?`, `[seq]`), separated by commas or newlines. Example: `CATEGORY_*, CHAT`. |
| `special_use_all`, `special_use_archive`, `special_use_drafts`, `special_use_flagged`, `special_use_junk`, `special_use_sent`, `special_use_trash`, `special_use_important` | empty | The folder that has this role (RFC 6154), by its exact decoded name. Replaces the built-in guess for that role. See [Folder roles](#folder-roles-special-use). |

Example with one Gmail API repository and one generic IMAP repository:

```ini
[account:alice]
path = /home/pi/mail-data/alice%40example.com
hide_folders = CATEGORY_*

[account:work]
path = /home/pi/mail-data/work%40example.org
```

For a repository created by `imap_local_repository.py`, `path` is the repository
directory under its `DB_LOCATION` (the URL-encoded username, or the
`IMAP_REPOSITORY_NAME` you configured).

`hide_folders` uses shell-style patterns, where `[` starts a character class.
To hide Gmail folders such as `[Gmail]/All Mail` or `[Gmail]/Spam`, escape the
opening bracket with `[[]`:

```ini
hide_folders = [[]Gmail]/All Mail, [[]Gmail]/Spam
```

### `.ini` file rules

- Relative paths are resolved against the `.ini` file's directory; `~` is
  expanded.
- Comments must be on their own line, starting with `#` or `;`. A comment after
  a setting becomes part of that setting's value.
- Setting lines must start in column 1. An indented line is treated as a
  continuation of the previous setting's value.
- Unknown sections or option names stop startup, helping catch typos.
- Invalid values produce an error naming the option and the value found.

### Port choices

The standard IMAP ports are 143 (plain) and 993 (implicit TLS), but binding a
port below 1024 requires root or special capabilities. The default port 1143
and an example TLS port 1993 avoid that requirement. If you want to use 993, a
firewall redirect to a higher port is safer than giving Python
`cap_net_bind_service`, which would apply to every Python script.

## Migrating from the older single-account configuration

Earlier versions used one `[repository]` section, `[auth] user`, and an
optional plaintext password (`password`, `password_file` or the
`IMAP_PASSWORD` environment variable). That configuration is no longer
accepted. The server reports that the old format was found and points to this
migration.

Replace the old settings with an account section and a hashed password file.
For example:

```ini
# before
[repository]
path = /home/pi/mail-data/you%40yourdomain.com
hide_folders = CATEGORY_*
uidvalidity = auto
[auth]
user = me
password_file = /home/pi/.imap_password

# after
[account:me]
path = /home/pi/mail-data/you%40yourdomain.com
hide_folders = CATEGORY_*
uidvalidity = auto
[auth]
password_file = imap_archive_server.passwd
```

Then:

1. Run `python3 imap_archive_server.py --set-password me` and enter the
   password. You may reuse the old password.
2. Delete the old plaintext password file and stop setting `IMAP_PASSWORD`;
   neither is read by the current server.
3. Restart the server.

The account's UIDs and folders are unchanged. `UIDVALIDITY` is unchanged if
you retain the same repository and setting, so existing client caches should
remain valid.

## Command-line options

```text
imap_archive_server.py [--config PATH] [--set-password LOGIN]
                       [--password-stdin] [--verify [--account LOGIN]]
                       [--check-config [--strict] [--check-bind]] [-v]
```

| Option | Meaning |
|---|---|
| `--config PATH` | Use a different `.ini` file. The default is `imap_archive_server.ini` beside the script. |
| `--set-password LOGIN` | Create or change an account password, then exit. |
| `--password-stdin` | With `--set-password`: read the password from one line of standard input instead of prompting (for scripts). |
| `--verify` | Check every message file in every configured account, print any problems, then exit. |
| `--build-cache` | Fill the [metadata cache](#metadata-cache-optional) for every message, then exit. Works whether or not `metadata_cache` is on (the server only uses the cache when it is), prints progress as it goes, is resumable, and is safe while the server runs. |
| `--account LOGIN` | With `--verify` or `--build-cache`: only this account. |
| `--account LOGIN` | With `--verify`, check only this account. |
| `--check-config` | Check the `.ini`, every account's repository, TLS and passwords, print one line per check, then exit. Starts nothing and writes nothing. |
| `--strict` | With `--check-config`: warnings count as failures too. |
| `--check-bind` | With `--check-config`: also try to open the listening ports. This fails if the server is already running on them. |
| `-v`, `--verbose` | Enable debug logging, overriding `level` in the `.ini`. |

For `--verify`, exit status is 0 if all checked files pass and 1 if any
problem is found. Configuration and repository errors also exit non-zero.

### Checking the configuration

`--check-config` is the quick way to find a mistake before (re)starting:

```text
$ ./imap_archive_server.py --check-config --check-bind
  OK    configuration /home/pi/imap_archive_server.ini is valid: 2 account(s)
  OK    plaintext listener on 127.0.0.1:1143 (this machine only)
  OK    password file has a valid hash for all 2 account(s)
  OK    account gmail: gmail-local-repository, 21 folder(s), 1,749 message(s), UIDVALIDITY 1795291171
  WARN  account yahoo: hide_folders pattern 'Spam*' matches no folder (typo?)
  OK    can listen on 127.0.0.1:1143
6 checks: 5 OK, 1 WARN, 0 FAIL
```

It checks that the `.ini` is valid; that each repository is a supported one, its
database has every table and column the server reads and its `messages` folder is
readable; that `hide_folders` patterns match something; that the password file
exists, holds a valid hash for every account and is not readable by other users;
that the TLS certificate and key load together and the certificate is not about
to expire (a warning within 30 days, or once it has expired); and, with
`--check-bind`, that the ports can be opened. A plaintext listener on a
non-loopback address is a warning.

Exit status: **0** no failures (warnings are allowed unless `--strict`), **1** at
least one failure (or a warning with `--strict`), **2** the `.ini` could not be
read at all.

The same repository and TLS checks run every time the server starts: failures
stop it with a clear message (`startup check failed: ...`), warnings are logged as
`startup check: ...`.

## Checking archive integrity

Run:

```bash
python3 imap_archive_server.py --verify
```

The check covers every message in every configured repository, including
messages in folders hidden from mail clients. For each message it checks that:

- The message file exists.
- Its size matches `message_size` in the database.
- Its SHA-256 matches `sha256` in the database.

Example output:

```text
== alice (alice@example.com) ==
SIZE      18c0a1  /home/pi/mail-data/.../messages/000001/18c0a1.eml: file 208 != db 206
MISSING   18c0a3  /home/pi/mail-data/.../messages/000001/18c0a3.eml: No such file or directory
checked 3 messages, 2 problem(s)
== work (work@example.org) ==
checked 1204 messages, 0 problem(s)
```

Use `--account LOGIN` to check one account only. In the report, Gmail
repositories identify messages by Gmail ID; generic IMAP repositories identify
them by SHA-256.

This is a file-level check against the values recorded by the importer. It
cannot establish whether Gmail's stored raw representation is identical to the
original SMTP message; Google does not guarantee that. It tells you whether the
local files still match what the importer recorded.

### Checks while the server is running

With `verify_on_read = true` (the default), the server checks a message's size
and SHA-256 when it first loads that message's raw bytes for a connection. A
metadata-only request, such as fetching `UID`, `FLAGS`, `INTERNALDATE` or
`RFC822.SIZE`, does not by itself load the file and therefore may not trigger
the check. Once loaded, the parsed message is cached for that connection.

If a mismatch is found, the server logs `INTEGRITY MISMATCH` but still serves
the message. This lets you inspect a damaged message rather than having it
hidden from the mail client.

## Connecting a mail client

Thunderbird cannot automatically discover a private server, so choose
**Configure manually** and enter:

| Field | Value |
|---|---|
| Protocol | IMAP |
| Server | The Pi's IP address or hostname, e.g. `192.168.1.50` |
| Port | `1143`, or the port you configured |
| Connection security | None for plaintext, or SSL/TLS if you enabled TLS |
| Authentication | Normal password |
| Username / password | The account's `LOGIN` and the password set with `--set-password` |

Use a separate mail-client account for each server login; each one displays
only its own mailbox. The email address entered in the client is only a label
and does not have to match the login. This server cannot send mail. If the
setup wizard insists on an outgoing SMTP server, enter a placeholder such as
`localhost` on port 25; you can remove it afterwards.

With connection security set to None, Thunderbird displays an unencrypted
connection warning that you must acknowledge.

You can test a plaintext connection from another machine with:

```bash
nc -v 192.168.1.50 1143
# Expect: * OK [CAPABILITY IMAP4rev1] archive server ready
# Then type: a1 LOGOUT
```

Thunderbird is the client used with this server. Apple Mail, iOS Mail and
Outlook have not been tested. Some clients are stricter about unencrypted
logins, so TLS is recommended for them.

## Enabling TLS

A self-signed certificate is suitable for a trusted home LAN. For example:

```bash
openssl req -x509 -newkey rsa:3072 -nodes -days 3650 \
  -keyout imap.key -out imap.crt -subj "/CN=pi.local" \
  -addext "subjectAltName=DNS:pi.local,IP:192.168.1.50"
chmod 600 imap.key
```

Add the certificate and key to the `.ini`:

```ini
[tls]
cert = /home/pi/imap.crt
key = /home/pi/imap.key
```

By default, the `[server] port` now carries implicit TLS. To use a separate
TLS port (for example, 1993), configure:

```ini
[tls]
cert = /home/pi/imap.crt
key = /home/pi/imap.key
port = 1993
```

With this configuration, the server listens for TLS on port 1993 and does not
open the unencrypted `[server] port`. To run both listeners, add:

```ini
also_plain = true
```

When `also_plain = true`, the TLS listener uses `[tls] port` and the plaintext
listener uses `[server] port`. The two ports must be different.

This is **implicit TLS**, like standard IMAP port 993. In your mail client,
choose **SSL/TLS**, not STARTTLS. STARTTLS is not implemented. Thunderbird may
ask you to accept the self-signed certificate the first time it connects.

## How folders and messages appear in IMAP

The server reads repository metadata and message files and presents them using
these mappings:

| IMAP item | Repository source |
|---|---|
| Account | `[account:LOGIN]` section; the login selects the repository |
| Folder list | `folders.name`, except names matched by `hide_folders` |
| Folder contents | `folder_messages` joined to `messages` |
| Message UID | `messages.message_id` |
| UIDVALIDITY | `created_at` in `repository.json` as a Unix timestamp, or the configured `uidvalidity` value |
| `\Seen` | `messages.is_read` |
| `\Flagged` | `messages.is_starred` |
| Internal date | `messages.internal_date` (epoch milliseconds, epoch seconds or ISO 8601), falling back to `imported_at` |
| `RFC822.SIZE` | `messages.message_size` |
| Message bytes | `messages/<shard directory>/<filename>` |

Additional details:

- In Gmail repositories, folders reflect the folders created from Gmail labels.
  A message with several labels is stored once but appears in each matching
  folder. Depending on the archive, folders may include system labels such as
  Spam, Trash, Starred or category labels; use `hide_folders` to hide unwanted
  ones.
- In generic IMAP repositories, folders are the IMAP folders copied by the
  importer (for example `INBOX`, `Sent` or `Spam`), shown using their decoded
  names.
- **Hierarchy.** The server reports the repository's hierarchy delimiter: the one
  the IMAP importer stored for the folders (usually `/`, `.` on some servers), or
  `/` for Gmail labels, when none is stored, or when the stored ones disagree (a
  warning is logged). `LIST` marks every folder `\HasChildren` or `\HasNoChildren`,
  and lists a parent that exists only as part of longer names (`Projects`, when
  only `Projects/Travel` exists) as `\Noselect \HasChildren`; such a parent cannot
  be selected. `%` matches within one level and `*` across levels (RFC 3501), and
  `LIST "Projects/" "%"` lists the children. Parents of hidden folders are not
  listed. Non-ASCII names are encoded as IMAP modified UTF-7 for clients.
- Folder contents are read from the database whenever a client selects the
  folder. Mail imported while a client is connected appears after it
  re-selects the folder or reconnects.
- `UIDVALIDITY` is automatically derived from the whole-second timestamp in
  `created_at`. Two repositories created in the same second can therefore have
  the same value; it is not guaranteed to be globally unique. You can set an
  explicit value per account if needed.
- Message IDs are used directly as IMAP UIDs. The server does not validate
  that repository IDs fit IMAP's 32-bit UID range; compatible repository data
  is expected to satisfy that requirement.

## Supported IMAP features

### Commands

The server supports:

`CAPABILITY`, `NOOP`, `LOGOUT`, `LOGIN`, `NAMESPACE`, `ID`, `LIST`, `LSUB`,
`SUBSCRIBE`, `UNSUBSCRIBE`, `STATUS`, `SELECT`, `EXAMINE`, `CLOSE`, `UNSELECT`,
`CHECK`, `FETCH`, `SEARCH`, `SORT`, `UID FETCH`, `UID SEARCH` and `UID SORT`.

`SELECT` and `EXAMINE` both open folders read-only; they report
`[UNSEEN n]` (the first unseen message) when there is one. `SUBSCRIBE` and
`UNSUBSCRIBE` are accepted but have no effect; there is no stored subscription
list. `LSUB` simply returns the same folder listing as `LIST`.

#### Capabilities

Every client sees `IMAP4rev1 UNSELECT LITERAL+ NAMESPACE ID CHILDREN ESEARCH
SORT WITHIN STATUS=SIZE BINARY LIST-EXTENDED LIST-STATUS`. After login the list
also contains `SPECIAL-USE` if the account has folders with roles, and
`X-GM-EXT-1` for a Gmail repository that has the Gmail ids and label tables. The
list is sent in the greeting, in reply to `CAPABILITY`, and in the reply to
`LOGIN`.

#### Folder roles (special-use)

Clients such as Thunderbird use RFC 6154 roles (`\Sent`, `\Trash`, `\Junk`,
`\Drafts`, `\Archive`, `\All`, `\Flagged`, `\Important`) to find the standard
folders. The roles appear as attributes in `LIST`. The server picks a folder for
a role by name, matching exactly but ignoring case:

| Role | Gmail repositories | Generic IMAP repositories (Yahoo, Outlook, Dovecot, ...) |
|---|---|---|
| `\Sent` | `[Gmail]/Sent Mail`, `SENT` | `Sent`, `Sent Items`, `Sent Messages` |
| `\Drafts` | `[Gmail]/Drafts`, `DRAFT` | `Drafts`, `Draft` |
| `\Trash` | `[Gmail]/Trash`, `TRASH` | `Trash`, `Deleted`, `Deleted Items`, `Deleted Messages` |
| `\Junk` | `[Gmail]/Spam`, `SPAM` | `Junk`, `Junk Email`, `Spam`, `Bulk`, `Bulk Mail` |
| `\Flagged` | `[Gmail]/Starred`, `STARRED` | |
| `\Important` | `[Gmail]/Important`, `IMPORTANT` | |
| `\All` | `[Gmail]/All Mail` | |
| `\Archive` | | `Archive` |

A role goes to at most one folder (the first match in name order). Set
`special_use_sent = Name` (and so on) in the account section to choose the folder
yourself; that replaces the guess for that role and never falls back to it.
`--check-config` warns about a name that matches no folder. A folder hidden with
`hide_folders` takes its role with it.

#### Listing folders: LIST-EXTENDED and LIST-STATUS

Beyond plain `LIST reference pattern`, the server accepts:

- several patterns: `LIST "" ("INBOX" "Archive/*")`;
- the selection option `SPECIAL-USE`: `LIST (SPECIAL-USE) "" "*"` lists only the
  folders that have a role;
- return options `CHILDREN` and `SPECIAL-USE` (always given) and
  `STATUS (items)`: `LIST "" "*" RETURN (STATUS (MESSAGES UNSEEN))` sends a
  `STATUS` line after each folder, which saves a mail client one `STATUS` command
  per folder.

Other selection and return options (`SUBSCRIBED`, `REMOTE`, `RECURSIVEMATCH`,
`MYRIGHTS`, ...) get `BAD` rather than being ignored. `STATUS` items are
`MESSAGES`, `UIDNEXT`, `UIDVALIDITY`, `UNSEEN`, `RECENT` (always 0) and `SIZE`
(total size of the folder's messages).

### FETCH data

Supported items include `UID`, `FLAGS`, `INTERNALDATE`, `RFC822.SIZE`,
`ENVELOPE`, `BODYSTRUCTURE`, `BODY`, `RFC822`, `RFC822.HEADER`, `RFC822.TEXT`
and `BODY[...]` / `BODY.PEEK[...]` sections, including:

- `HEADER`
- `HEADER.FIELDS` and `HEADER.FIELDS.NOT`
- `TEXT` and `MIME`
- Numbered parts such as `1.2`
- Partial ranges such as `<0.2048>`
- The `ALL`, `FAST` and `FULL` macros
- `BINARY[n]`, `BINARY.PEEK[n]` and `BINARY.SIZE[n]` ([see below](#binary-decoded-parts))
- `X-GM-MSGID`, `X-GM-THRID` and `X-GM-LABELS` on Gmail repositories
  ([see below](#gmail-extensions))

`FLAGS` are `\Seen` (read) and `\Flagged` (starred) for every repository. For
generic IMAP repositories `\Answered` and `\Draft` are added from the flags the
importer recorded when it imported the message (it does not update them later;
`\Deleted`, `\Recent` and keywords are not shown).

#### BINARY (decoded parts)

`FETCH 1 (BINARY.PEEK[2])` returns part 2 with its Content-Transfer-Encoding
removed (base64 and quoted-printable are decoded; `7bit`, `8bit` and `binary` are
returned as they are), as a `~{n}` literal. `BINARY.SIZE[2]` gives the decoded size
without sending it, and a range such as `<0.1000>` applies to the decoded bytes. A
multipart, an attached message and `BINARY[]` (the whole message) are returned
undecoded, as `BODY[...]` would; an unknown encoding gets `NO [UNKNOWN-CTE]`; a
part larger than `binary_max_bytes` gets `NO [TOOBIG]`; a part that does not exist
gives an empty result. Only part numbers are allowed (`BINARY[1.HEADER]` is `BAD`).
A web client can use this to show attachments without decoding them itself.

#### Gmail extensions

For a Gmail repository whose database has the Gmail ids, thread ids and label
tables (the Gmail API importer's layout), `X-GM-EXT-1` is advertised after login and
these items work. Other repositories answer `BAD` and do not advertise it.

- `X-GM-MSGID` and `X-GM-THRID`: the message id and thread id as decimal numbers
  (the hexadecimal ids the importer stores, converted), in `FETCH` and as `SEARCH`
  keys: `SEARCH X-GM-THRID 1823647182736`.
- `X-GM-LABELS` (`FETCH` only): the message's labels, system labels as `\Inbox`,
  `\Sent`, `\Draft`, `\Trash`, `\Spam`, `\Starred`, `\Important` and your own
  labels by name (quoted, in IMAP modified UTF-7), ordered by label name. `UNREAD`
  and the `CATEGORY_*` labels are left out.
- `X-GM-RAW` (Gmail's own search syntax) is not supported and answers `BAD`.

The server does not implement `THREAD`; `X-GM-THRID` gives the conversation of a
message on Gmail repositories.

#### How parts are cut and numbered

Every part is cut straight out of the stored message bytes, so `BODY[2]` is
exactly what the importer saved, byte for byte (nothing is re-encoded, re-folded
or changed to CRLF), and the sizes in `BODYSTRUCTURE` are the lengths of the bytes
`BODY[n]` returns. A part inside a multipart ends before the line break that
belongs to the next boundary line (RFC 2046). Numbering follows RFC 3501 section
6.4.5:

- `BODY[n]` is the body of part n; `BODY[n.MIME]` is part n's own header.
- A `message/rfc822` part is a message attached to a message. `BODY[3]` is the
  attached message (header and body), `BODY[3.HEADER]` and
  `BODY[3.HEADER.FIELDS (...)]` are *its* header, `BODY[3.TEXT]` is *its* body, and
  `BODY[3.1]`, `BODY[3.2]` are the parts inside it.
- A message that is not a multipart has one part, `1`.
- Items in a `multipart/digest` that have no `Content-Type` are attached messages.
- A multipart whose boundary never appears, or that is nested more than 100
  levels deep, is treated as a single part.

### SEARCH keys

Supported search keys include:

`ALL`, `SEEN` / `UNSEEN`, `ANSWERED` / `UNANSWERED`, `FLAGGED` /
`UNFLAGGED`, `DELETED` / `UNDELETED`, `DRAFT` / `UNDRAFT`, `FROM`, `TO`,
`CC`, `BCC`, `SUBJECT`, `HEADER`, `BODY`, `TEXT`, `SINCE`, `BEFORE`, `ON`,
`LARGER`, `SMALLER`, `UID`, message-number sets, `NOT`, `OR` and parenthesised
groups, plus:

- `SENTBEFORE`, `SENTON`, `SENTSINCE`: the day in the message's `Date` header as
  it is written there, ignoring the time and the time zone. A message with no
  `Date`, or one that cannot be read, never matches any of the three (not even
  `SENTBEFORE`).
- `OLDER n` and `YOUNGER n` (RFC 5032 `WITHIN`): the message's internal date is at
  least / at most `n` seconds ago.
- `KEYWORD x` and `UNKEYWORD x`: no keywords are stored, so the first matches
  nothing and the second everything.
- `X-GM-MSGID n` and `X-GM-THRID n` on Gmail repositories.
- `CHARSET name` in front of the keys: the text of the search is read in that
  charset (`UTF-8`, `US-ASCII`, `ISO-8859-1` and every other text charset Python
  knows; an unknown one gets `NO [BADCHARSET (UTF-8 US-ASCII ISO-8859-1)]`). Text
  that is not valid in the charset gets `BAD`. Without `CHARSET` the text is UTF-8.

Header searches match decoded (MIME-decoded) text. `BODY` and `TEXT` search
decoded text parts. `SINCE`, `BEFORE` and `ON` use the internal date.

Text is compared with English rules (`search_language = en`): case is ignored the
way Unicode does it (`straße` matches `STRASSE`) and composed and decomposed
accents are the same, but `cafe` does not match `café`.

#### ESEARCH: counting and ranges

`SEARCH RETURN (MIN MAX COUNT ALL) criteria` (also as `UID SEARCH`) returns one
`* ESEARCH (TAG "t5") MIN 1 MAX 90 COUNT 12 ALL 1:5,90` line instead of the whole
list, so a client can show "12 results" without receiving them. `RETURN ()` means
`ALL`, a search with no match has no `MIN`/`MAX`/`ALL` (and `COUNT 0` if
requested), and `SAVE` gets `BAD`. A plain `SEARCH` is unchanged.

#### SORT

`SORT (criteria) charset search-criteria` and `UID SORT` return the matching
messages in the order asked for, as `* SORT 3 1 2`. The criteria are `ARRIVAL`
(internal date), `DATE` (the `Date` header; the internal date when it is missing or
unreadable), `SIZE`, `FROM`, `TO` and `CC` (the mailbox name, the part before the
`@`, of the first address; a message with none sorts first), and `SUBJECT` (the
subject without `Re:`, `Fwd:`, `[tags]` and `(fwd)`, per RFC 5256). `REVERSE` in
front of a criterion reverses just that one. Ties go to the next criterion and
finally to the message's position in the folder, which `REVERSE` does not change.
Text is compared with the same English rules as `SEARCH`. `DISPLAYFROM` and
`DISPLAYTO` are not supported (`BAD`). The charset is required, as in the RFC.

Searches that need to inspect message content process messages in short time
slices, allowing other client connections to run between slices. If a client
disconnects during a long search, the server stops work for that search.

### Commands refused or not implemented

The server refuses commands that would change mail or folders, returning
`NO [READ-ONLY]`. These include `STORE`, `COPY`, `EXPUNGE`, `APPEND`, `CREATE`,
`DELETE`, `RENAME` and their `UID` forms.

Not implemented: `STARTTLS`, `AUTHENTICATE`, `IDLE`, `THREAD` (deliberately: this
server does not group messages into conversations; Gmail repositories have
`X-GM-THRID`), `ENABLE`, `UIDPLUS`, `CONDSTORE`/`QRESYNC`, `DISPLAYFROM`/`DISPLAYTO`
sorting, `SEARCHRES` (`RETURN (SAVE)`), `X-GM-RAW`, and live updates to a folder that
is already open (re-select it to see new mail).

## Security recommendations

- **Keep it on a trusted network.** By default, the server listens on all
  interfaces and uses plaintext IMAP. Do not expose it directly to the
  internet. Use `allow_networks`, a firewall, or both to restrict access.
- **Enable TLS when needed.** Without TLS, passwords and mail cross the network
  unencrypted. The server supports implicit TLS, not STARTTLS.
- **Protect the password file and private key.** Use file permissions such as
  `chmod 600 imap_archive_server.passwd` and `chmod 600 imap.key`.
- **Protect the archive directory.** The repository contains personal mail.
- **Remember the server is read-only, not a backup tool.** It does not modify
  repository content, but it also does not replace a separate backup.

The server opens each repository database with `PRAGMA query_only=ON`. It does
not issue database writes. Passwords are compared in constant time; unknown
logins perform equivalent hashing work. Failed logins are delayed by about one
second, a connection is closed after three failed attempts, and an IP address that
keeps failing is blocked for a while (see `login_fail_limit`). There is no
per-account lockout, and a block is per address, so network restrictions and
firewall rules are still important.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `[server] port must be an integer, got '1143   # ...'` | A comment follows the value. Move the comment to its own line. |
| `... got '1143\n\nallow_networks = ...'` | The next option line is indented. Remove leading spaces so it starts in column 1. |
| `unknown option 'xxx' in [server]` | The option name is misspelled. Compare it with the shipped `.ini`. |
| `cannot read .../repository.json` | The account's `path` is wrong. It must point to the mailbox repository directory itself. |
| `unrecognised repository application` / `schema_version ... is not supported` | The directory is not a supported Gmail schema 2 or 3 repository, or generic IMAP schema 1 repository, or it was created by a newer importer. |
| Thunderbird: “failed to find the settings” | Expected for a private server. Choose **Configure manually**. |
| Connection refused or times out | The server may not be running; `host` may be `127.0.0.1`; the port may be wrong; or a firewall may block it. |
| Connects, then drops immediately | Check the log for `rejected connection ... (not in allow_networks)`. Add the client's network to `allow_networks`. |
| Login rejected | Check the `[account:...]` login and password. The login is not necessarily the email address. Look for `failed login for ...` in the log. |
| `no password set for: ...` at startup | Run `--set-password LOGIN` for each listed account. |
| `this is the old single-account format` | Follow [the migration instructions](#migrating-from-the-older-single-account-configuration). |
| `password file ... malformed password hash` / `expected 'login:hash'` | The password file contains an invalid line or an old plaintext password. Replace it using `--set-password`. |
| Password change has no effect | The password file is read at startup. Restart the server. |
| `too many failed login attempts` | The client sent three incorrect logins on one connection. Correct the saved password in the client. |
| `* BYE Too many failed logins; try again later` | The client's IP address was blocked after repeated failed logins (see `login_fail_limit`). Correct the password; the block ends after `login_block_seconds`, or add the network to `no_throttle_networks`, or restart the server. |
| `startup check failed: ...` | `--check-config` shows the same checks one line at a time. The message names the account and what is missing (a table or column, a certificate file, ...). |
| Log: `slow command: ...` | A command took longer than `slow_command_seconds`. Tag, command name and account tell you which; raise the setting if it is noise. |
| Binding a port fails with a permission error | Ports below 1024 need privileges. Use 1143 or a firewall redirect. |
| Log: `INTEGRITY MISMATCH` | A message file differs from the recorded size or SHA-256. Run `--verify` and compare with a backup. |
| Log: `LF-only line endings` | A stored message has LF-only line endings. Some clients may misparse it; the server still serves the original bytes. |
| Message dates look like the import date | `internal_date` may be in an unrecognised format, so the server fell back to `imported_at`. |
| SQLite errors mention `-shm` or `-wal` | The server user needs write permission on the repository directory so SQLite can manage WAL helper files. |

Run with `-v` to enable connection and debugging details.

### Limits and timeouts

The server protects itself against clients that stall, misbehave or flood it:

- **Login deadline.** A connection that has not logged in within `login_timeout`
  seconds receives `* BYE Autologout; login timed out` and is closed.
- **Idle timeout.** A logged-in client that sends no command for `idle_timeout`
  seconds receives `* BYE Autologout; idle for too long`. Only time spent waiting
  for the client counts; a long-running `SEARCH` or `FETCH` never trips it. This
  also applies while the server waits for the rest of a command, such as a
  literal that never arrives.
- **Slow readers.** A client that stops reading the server's replies for two
  minutes is disconnected, so a stuck client cannot hold a connection (and the
  data queued for it) forever.
- **Connection limit.** When `max_connections` is reached, new connections are
  refused with `* BYE Too many connections`; existing ones are unaffected.
- **Oversized input.** A command line longer than 64 KiB closes that connection
  (`* BYE command line too long`). A client literal larger than 10 MB is
  refused: a normal `{n}` literal gets a tagged `NO [TOOBIG]` and the connection
  carries on; a `{n+}` literal, which the client is already sending, closes it.
  Other connections are never affected.
- **Over-complex commands.** More than 100 levels of nested parentheses (or of
  `NOT`/`OR` in a `SEARCH`) or more than 10,000 items in one command get a
  `BAD` reply (`parentheses nested too deeply`, `command too complex`). Ordinary
  clients never come near these limits. Message sets such as
  `UID FETCH 5,9,12,...` can be as long as the 64 KiB command line allows; they
  are matched efficiently, so a long set no longer slows the server down.
- **Failed-login throttling.** An IP address that makes `login_fail_limit` failed
  logins within `login_fail_window` seconds is blocked for `login_block_seconds`:
  its connections are answered `* BYE Too many failed logins; try again later`
  and no password is checked. A successful login clears the count; addresses in
  `no_throttle_networks` are never blocked. The counts are kept in memory only
  (a restart clears them), per address and not per account, so nobody can lock
  you out of your own account by guessing at its name. Many users behind one
  shared (NAT) address share one count.

### Seeing what happens: statistics and slow commands

Set `stats_interval = 3600` (or any number of seconds) in `[logging]` and the log
gets a line like this every hour, and one more at shutdown:

```text
stats: uptime=3600s connections=48 open=3 rejected=throttled:2 logins_ok=40 logins_failed=3 logins_throttled=1 commands=EXAMINE:12,FETCH:310,LIST:40,LOGIN:43,NOOP:25,UID_FETCH:90,UID_SEARCH:7 slow_commands=1 bytes_sent=91827364 errors=-
```

`kill -USR1 <pid>` writes the same line immediately (on systems that have
`SIGUSR1`), even when `stats_interval` is 0. The command counts show what your
mail clients and web client actually send, which is the best guide to which
protocol features matter. The line has counts and command names only; it never
contains arguments, folder names, account names or message content.

A command that takes longer than `slow_command_seconds` (default 5) is logged as a
warning, for example `slow command: t7 UID SEARCH took 8.2 s (account me, peer
192.168.1.20)`. The time includes sending the reply, so a client on a slow link
counts too. Set it to 0 to switch this off.

### One busy client does not slow the others

Reading message files, parsing them and querying SQLite happen on a small pool
of worker threads, in slices of about 50 ms, and results are sent after each
slice. A client that fetches thousands of envelopes, or runs a body search over
a big folder, therefore does not stop other clients (or other accounts) from
being served. On a Raspberry Pi the total work is of course still limited by its
CPU, so a heavy request may make everything somewhat slower, but not unresponsive.

Log files do not contain command arguments. If a command fails unexpectedly,
only its tag and command name are logged, never a password.

## Metadata cache (optional)

Off by default. With `metadata_cache = true` the server keeps, for every message it
has had to read, the results that are slow to produce and are asked for again and
again: `ENVELOPE`, `BODYSTRUCTURE` and `BODY`, the header block (which answers
`BODY[HEADER]`, `RFC822.HEADER` and `BODY[HEADER.FIELDS ...]`) and the decoded
From/To/Cc/Bcc/Subject text that `FROM`, `TO`, `CC`, `BCC`, `SUBJECT` and `HEADER`
searches compare. Message bodies, `BODY[1]`, `SEARCH BODY` and `SEARCH TEXT` still
read the message files.

It lives in one small SQLite file per account in `state_dir` (`state/` beside the
`.ini` by default), never inside a repository. What to know:

- **It cannot change an answer.** Each entry is tied to the message's id, size and
  SHA-256 from the repository and is ignored (and replaced) if any of them changes;
  a message whose file does not match its recorded size and hash is never cached.
  The test suite runs the same commands with the cache off, cold and warm, on a
  corpus of awkward messages, and requires identical replies.
- **It cannot make a request fail.** If the file cannot be opened or written (disk
  full, read-only folder, damaged file) the server logs one warning, switches the
  cache off for that run and keeps serving from the message files. A damaged cache
  file is deleted and recreated on start-up.
- **It is disposable.** Delete `state_dir` whenever you like; it is rebuilt as
  messages are used. The server also starts empty if the cache was written by a
  different cache format or Python version.
- **Format changes.** The cache stores a format number. When a new version of the
  server changes what it stores (the SORT and `SENT*` support did), the first start
  empties the old cache; it then refills as messages are used, or run
  `--build-cache` once.
- **Filling it.** It fills as messages are used: the first pass over a folder is
  about 1.5 times slower than without the cache, later passes are much faster, also
  after a restart. To pay that cost up front, run
  `./imap_archive_server.py --build-cache` (optionally `--account LOGIN`). It prints
  progress, skips what is already cached, reports files that are missing or do not
  match their record, and can be interrupted and run again. It is safe while the
  server is running.
- **Disk use** is about the compressed header block (2-4 KB for real mail; about
  1 KB for short headers) plus roughly 0.5 KB per message. For the three archives
  this was built for (about 3,700 messages) that is around 15 MB.
  `tools/inspect_repository.py` estimates it for your own mail.
- **Writes.** While it fills, the cache writes many small transactions. That is
  kinder to an SSD than to an SD card, but fine on either.
- **Statistics.** With the cache on, the `stats:` line gains `meta_hits`,
  `meta_misses`, `meta_writes` and `meta_errors`.

Measured on a development machine with a synthetic archive of 4,000 messages
(170 MB, about a third with attachments), time in seconds for a whole-folder
command, cache off / cold (first pass) / warm:

| Command | Off | Cold | Warm |
|---|---:|---:|---:|
| `FETCH 1:* (ENVELOPE)` | 2.4 | 3.5 | 0.2 |
| `FETCH 1:* (BODYSTRUCTURE)` | 1.9 | 0.1 | 0.1 |
| `UID FETCH 1:* (BODY.PEEK[HEADER.FIELDS (From Subject Date)])` | 1.7 | 0.2 | 0.2 |
| `SEARCH FROM ...` | 1.6 | 0.04 | 0.04 |
| `SEARCH SUBJECT ...` | 1.5 | 0.04 | 0.04 |
| `SEARCH BODY ...` | 3.3 | 3.2 | 3.3 |

(`BODYSTRUCTURE` and the others are fast on the first pass here because the
`ENVELOPE` pass before them had already filled the cache.) A Raspberry Pi will be
slower in absolute terms. To get your own figures before deciding whether to switch the
cache on, copy `tests/bench.py` (it is a single self-contained file) to the Pi next to
`imap_archive_server.py` and run `python3 bench.py --messages 20000`; use
`--server PATH` if the server script is elsewhere. It works in a temporary folder and
touches nothing else.

## Known limitations

- **The inbox name is reported as stored.** `INBOX` is matched case-insensitively in `SELECT`, `EXAMINE`,
  `STATUS` and `LIST` (RFC 3501), so `SELECT INBOX` works on Yahoo and Outlook.com archives, which store
  the folder as `Inbox`. `LIST` still shows the stored name (`Inbox`). Every other folder name is matched
  exactly, case included.
- **The repository must not be replaced or rebuilt while the server is running.**
  The importer may keep adding or updating messages (new mail appears after a
  client re-selects the folder), but `repository.json`, `repository.db` and the
  `messages/` tree must stay the same repository for as long as the server runs.
  The server relies on message ids staying valid as UIDs and on the repository's
  creation time staying constant (it is the source of UIDVALIDITY). If you
  rebuild, restore from backup or swap in a different copy, stop the server
  first, then start it again.
- New messages imported while a client is connected appear only after the
  client re-selects the folder or reconnects. There are no push updates and no
  `IDLE` support.
- Python's global interpreter lock means the worker threads share one CPU core
  for parsing. Other clients stay responsive, but heavy parsing is not
  parallelised across cores.
- Opening a very large folder for the first time can be slow. Mail clients
  commonly request `ENVELOPE` and `BODYSTRUCTURE` for every message, and the
  server reads those from the message files. Parsed results are kept per
  connection; the optional [metadata cache](#metadata-cache-optional) keeps them
  between connections and restarts.
- Only `\n` and `\r\n` are recognised as line breaks when cutting MIME parts; a
  message that uses a bare `\r` as a line break is not split into parts.
- A `message/*` part other than `message/rfc822` (for example
  `message/delivery-status`) is one opaque part.
- Gmail labels containing `/` appear as slash-delimited folder names, but
  parent folders are not synthesised. Some clients may display the hierarchy
  oddly.
- There is no persistent subscription list. `SUBSCRIBE` and `UNSUBSCRIBE` do
  nothing, and `LSUB` mirrors `LIST`.
- Each account has exactly one login and one password. Password changes take
  effect after a server restart.
- Only Thunderbird has been used with this server so far; other clients have
  not been tested.

## Tests

The `tests/` folder holds an automated test suite (Python standard library only,
plus the `openssl` command for the TLS tests, which are skipped if it is missing).
It builds small synthetic repositories in a temporary directory, starts the real
server as a subprocess and talks to it over real sockets. Nothing outside the
temporary directory is touched.

```bash
python3 -m unittest discover -s tests -v     # about 2 minutes
python3 -m unittest tests.test_server.ProtocolTests    # one group only
```

The suite covers the read-only protocol (LIST, STATUS, SELECT, FETCH sections,
SEARCH keys, refusals), authentication, account isolation, timeouts and limits,
oversized or garbage input, damaged archives (`--verify`, `INTEGRITY MISMATCH`),
implicit TLS, clean shutdown, and responsiveness of other clients while one
client runs a heavy FETCH or SEARCH. It also covers the MIME scanner (including
random well-formed messages with known part boundaries, damaged-message fuzzing
and the RFC 3501 numbering example), the metadata cache (replies identical with it
off, cold and warm; failure handling; `--build-cache`), and the `stats:` counters and
slow-command log, the parser limits, failed-login throttling and `--check-config`
(and the startup checks). The login-throttling tests take a few seconds each
because every failed login is delayed by one second; the whole suite takes about
two minutes.

To check that a change did not alter any reply, compare the new script with an
earlier copy. Both servers receive the same ~130 commands and every difference
is printed:

```bash
python3 tests/compare_servers.py /path/to/old/imap_archive_server.py
python3 tests/compare_mime.py /path/to/old/imap_archive_server.py   # how messages are cut into parts
python3 tests/bench.py --messages 20000                              # timings, cache off/cold/warm (a single file: it can be copied to the Pi on its own)
```

`compare_mime.py` asks both servers for `BODYSTRUCTURE`, `BODY`, `ENVELOPE` and 88
section specifiers on each of 45 awkward messages (missing or odd boundaries, bare
LF, 8-bit parts, digests, attached messages inside attached messages, hundreds of
parts, ...) and lists every reply that differs.

Set `ARCHIVE_SERVER=/path/to/imap_archive_server.py` to run the test suite against
a different copy of the script.

## Files

| File | Purpose |
|---|---|
| `imap_archive_server.py` | The server (one Python file, standard library only). |
| `imap_archive_server.ini` | Configuration file, with settings documented inline. |
| `imap_archive_server.passwd` | Created by `--set-password`; stores salted password hashes, one line per account. Protect it with `chmod 600`. |
| `tests/bench.py`, `tests/compare_mime.py`, `tests/mime_corpus.py` | Benchmark (cache off/cold/warm), MIME-cutting comparison between two versions, and the corpus of awkward messages they use. |
| `tools/inspect_repository.py` | Read-only report on a repository: how Gmail IDs and thread IDs are stored, and an estimate of disk space for optional future state files. |
| `tests/` | Automated tests (`test_server.py`), the synthetic-repository builder, and `compare_servers.py`. |
| `README.md` | This user guide. |
| `AGENTS.md` | Developer notes, implementation details and design decisions. |
