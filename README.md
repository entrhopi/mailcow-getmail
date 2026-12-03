# Getmail

Getmail is a small Python script to retrieve emails from IMAP accounts (e.g. gmx.de, gmail.com) and deliver these emails to the Mailcow/Dovecot mailbox. 
I wrote to Getmail because I couldn't find any other solution with IMAP-IDLE in 2018 https://github.com/mailcow/mailcow-dockerized/issues/1554. 
Emails are retrieved using IMAP IDLE, so emails are retrieved immediately and not after a fixed interval (as with imapsync from Mailcow). 
The transfer to Mailcow is done via [LMTP interface (simplified SNMP) from Dovecot](https://doc.dovecot.org/configuration_manual/howto/postfix_dovecot_lmtp/), 
so you can also use the [sieve rules from Dovecoat](https://doc.dovecot.org/configuration_manual/sieve/examples/) (imapsync from Mailcow only allows a fixed folder). The goal of Getmail is to empty the entire INBOX. If the source IMAP account contains emails, 
you should copy/move them to another folder for testing (e.g. with an email programm or webmail).  

Install:
-  Clone getmail
   ```
   cd /opt
   git clone https://github.com/entrhopi/mailcow-getmail.git
   cd /opt/mailcow-getmail
   ```
- Copy the docker-compose.override.yml file to the mailcow-dockerized folder. Please check if there is already a docker-compose.override.yml in the mailcow directory!!
   ```
   cp /opt/mailcow-getmail/mailcow-dockerized_docker-compose.override.yml /opt/mailcow-dockerized/docker-compose.override.yml
   ```
- Config file must be customized
  ```
   cp /opt/mailcow-getmail/conf/settings.ini.example  /opt/mailcow-getmail/conf/settings.ini
   vi /opt/mailcow-getmail/conf/settings.ini
  ```
- Build the image and start mailcow and getmail.
  ```
   cd /opt/mailcow-getmail
   docker compose build getmail && docker compose up -d
   cd /opt/mailcow-dockerized
   docker compose  up -d
  ```
  The image can also be pulled instead of built - see [Releases and the image](#releases-and-the-image).
 - Now check the logs from getmail
   ```
   docker compose logs getmail-mailcow
   ```




# Config

Getmail is configured with the configuration file ./mailcow-getmail/conf/settings.ini. Everything under [DEFAULT] applies to all IMAP accounts. Mostly only imap_hostname:, imap_username:, imap_password: have to be customized. In the source IMAP account only one folder is monitored (default = imap_sync_folder: INBOX), if the junk folder should also be monitored, two accounts must be created. 

 ```
[INBOX_test_gmx.de]
imap_hostname:     imap.gmx.net
imap_username:     test@gmx.de
imap_password:     xxx
# INFO: "imap_sync_folder: INBOX" is default
[JUNK_test_gmx.de]
imap_hostname:     imap.gmx.net
imap_username:     test@gmx.de
imap_password:     xxx
imap_sync_folder:  Junk
```

Normally retrieved emails are deleted from the source IMAP account (imap_move_enable: False), the goal of the script is to completely empty the monitored folder (e.g. INBOX). 
It is also possible to move the emails to a folder in the IMAP source account; the emails are then available in both the IMAP source account and the IMAP target account. 
```
imap_move_enable: True
imap_move_folder: getmail
# "getmail" "getmail" is an existing folder in the IMAP source account
```

Reliability options (from the 2026 upstream updates):
- `imap_periodic_fetch_interval:` (default 60) — seconds between forced full fetches, even when the server sent no IDLE `EXISTS` notification. Some providers silently drop those notifications, then mail piles up on the server and is delivered late. Set to `0` for pure IDLE behaviour.
- A malformed `From:` header no longer blocks delivery: the SMTP/LMTP envelope sender is validated and falls back to `lmtp_recipient:` / `smtp_recipient:`; the visible `From:` header is left untouched. Before, Dovecot rejected such mail with `501 Invalid FROM` on every retry.
- A server-side IDLE timeout (`BYE timeout`) or a lost connection reconnects immediately instead of counting as an error and delaying the restart by counter² minutes.

With `lmtp_recipient:` you specify the destination mailbox in mailcow. Set it in the account's own
section, not in `[DEFAULT]`: a value in `[DEFAULT]` is inherited by every section, so one placeholder
there sends all external accounts into a single mailbox - and if that mailbox does not exist, Dovecot
refuses the mail and getmail retries it forever. A section with no recipient at all is refused at startup.

getmail does not run a virus scanner of its own. On the default `lmtp` path nothing scans the message;
if you want virus and spam checks, use the `smtp` path below and let mailcow's rspamd do it once, for
every mailbox, with the definitions mailcow already keeps up to date. See
*Choosing the delivery path*.

The config file holds one plaintext password per external account. Keep it `chmod 600` - it is
bind-mounted into the container and it ends up in your backups.



Sieve filter:
In every retrieved email, two header (X-getmail-retrieved-from-mailbox-user, X-getmail-retrieved-from-mailbox-folder) are added, with this information you can filter with sieve (Mailcow: Mail Setup -> Filters -> Add Filter)

Example:
```
require "fileinto";
require "regex";
require "body";
...
if header :contains ["X-getmail-retrieved-from-mailbox-user"] ["xxxtestxxx@gmx.de", "xxxtest2xxxx@gmx.de"]
{
    fileinto "INBOX/Getmail_GMX";
}
elsif header :contains ["X-getmail-retrieved-from-mailbox-user"] ["xxxtestxxx@outlook.de", "xxxtest2xxxx@outlook.de"]
{
    fileinto "INBOX/Getmail_Outlook";
}
else
{
  # The rest goes into INBOX
  # default is "implicit keep", we do it explicitly here
  keep;
}
```



TZ variable:

Both compose files use `TZ=${TZ:-Europe/Berlin}`, so the container gets a sane time zone even when
your host has none set. To use a different one, define TZ in the environment - I keep mine in
/etc/default/locale (reboot may be necessary afterwards):

```
# cat /etc/default/locale
LANG="en_US.UTF-8"
LANGUAGE="en_US:en"
TZ="Europe/Berlin"
```

In the mailcow setup the variable normally comes from `mailcow.conf` (mailcow generates `.env` from
it), so the fallback rarely applies there. Before the default existed, a missing variable produced
"WARNING: The TZ variable is not set. Defaulting to a blank string." and the container logged with
UTC timestamps while the rest of mailcow used local time.

# Generating the config from mailcow's imapsync table

If you already maintain the external accounts in the mailcow UI (Mail Setup -> Mailbox access -> External
accounts, i.e. the `imapsync` table), `generate_config.sh` writes the whole config for you:

```
cd /opt/mailcow-getmail
./generate_config.sh
# no restart needed - a running getmail picks the file up within 30 s, see below
```

It reads `/opt/mailcow-dockerized/mailcow.conf` for the mysql credentials and writes one section per job
where `active = 0`, with `lmtp_recipient:` (or `smtp_recipient:` when `SEND_PROTOCOL=smtp`) set to the
mailcow mailbox of that job. Only the recipient of the active protocol is written: the app reads just that
one, and a section that is missing it stops at startup with `no smtp_recipient configured, which
send_protocol: smtp requires` instead of quietly delivering somewhere else. The `[DEFAULT]` block it writes
is laid out exactly like
`conf/settings.ini.example` - same keys, same order, same comments - so a generated file and a hand-written
one can be compared line by line. Differences on purpose: the recipient line in `[DEFAULT]` stays
commented out (every `[JOB_...]` section gets its own), and with `SEND_PROTOCOL=smtp` the `smtp_*` block is
uncommented and points at `postfix-mailcow` instead of the `piler` example. The file is created
`chmod 600`. Re-running the script overwrites `conf/settings.ini`, so edit the mailcow UI rather than the file.
The new file is built next to the old one and moved into place with `mv`, which is atomic: a running
getmail either sees the complete old file or the complete new one, never a half-written one.

**Choosing the delivery path.** `send_protocol` decides what happens to a fetched message, and
`generate_config.sh` takes it as an environment variable:

```
SEND_PROTOCOL=smtp ./generate_config.sh     # default is lmtp
```

* `lmtp` injects the message into Dovecot's LMTP (`dovecot-mailcow:24`). That is mailcow's **last** hop, so
  the LDA plugins run - Sieve scripts, SOGo filters, out-of-office replies, quotas - but rspamd never sees
  the message: no ClamAV, no spam score, no `X-Spam-Flag` for the "move to Junk" rule, no quarantine, and no
  DKIM signing.
* `smtp` hands it to `postfix-mailcow:25` instead, so it walks the same chain as mail arriving from the
  internet - rspamd with ClamAV, the spam verdict, the quarantine - and Postfix then delivers it to that
  same LMTP hop, so everything the `lmtp` path does still happens on top.

Each generated section carries the recipient line of whichever protocol you chose, so switching paths means
re-running the script with the other value rather than editing one line by hand.

`smtp` is the only path where the mail is scanned for viruses. getmail deliberately has no clamd client of
its own: a second scanner inside the importer would be weaker than mailcow's (no updated definitions of
its own, no quarantine to put a finding in) and would have to be kept reachable and healthy by you.

The trade-off is what happens to a message rspamd rejects: Postfix answers `5xx`, and getmail treats a `5xx`
as a verdict, so the message stays on the source server and is logged once instead of being retried forever.
`SMTP_HOSTNAME` / `SMTP_PORT` override where the `smtp` variant points, if your Postfix is not reachable as
`postfix-mailcow:25`.

The mailcow override in `mailcow-dockerized_docker-compose.override.yml` also waits for `postfix-mailcow` to
start (`depends_on`), which matters for the `smtp` path and is harmless for `lmtp`.

**Why `active = 0`.** mailcow runs the jobs it stores with `active = 1` itself, through its own imapsync
runner. A job you want getmail to fetch has to stay switched off in the UI, otherwise both sides pull from
the same source account.

**Both mailcow layouts.** mailcow 2026-11 ("Moovember 2026") moved the server of a sync job out of the
`imapsync` row into a new `imapsync_source` table (the job only keeps `source_id`), and drops the old
columns once every job has been migrated. `generate_config.sh` asks the database which layout it is talking
to and works with either. On an older install you will see `mailcow schema up to 2026-10` on stderr, on a
current one `mailcow schema 2026-11 or newer`.

**What is left out, and why.** The script prints the jobs it skips to stderr instead of writing a section
that cannot work:

* the source is switched off in mailcow, or the job was not migrated to a source yet;
* the source authenticates with `XOAUTH2` or `CRAM-MD5` - the IMAP client used here logs in with a password
  only, and an OAuth source has no password to copy;
* the source connects with `TLS` (STARTTLS, usually port 143) or `PLAIN`: `getmail_imap2lmtp.py` speaks
  implicit TLS (`imap_ssl: True`) or nothing, so the section is written with `imap_ssl: False` plus a
  `# WARNING:` line saying the credentials and the mail travel unencrypted. Give the account an SSL port
  (993) in mailcow rather than ignoring that warning.

# Adding or changing accounts without restarting the container

The switch is `CONFIG_AUTOUPDATE`, and it is **off** both in the app and in both compose files - without it
the file is read once at startup and every change needs a container restart, as before. Set it to `true` in
the compose file you use and a running container follows settings.ini, which is what makes a cronjob around
`generate_config.sh` useful:

```
# /etc/cron.d/mailcow-getmail - accounts added in the mailcow UI are picked up within 10 minutes
# (needs CONFIG_AUTOUPDATE=true in the compose file, otherwise only a restart reads the new file)
*/10 * * * * root /opt/mailcow-getmail/generate_config.sh > /dev/null 2>&1
```

What happens per section on a reload:

| Change in settings.ini | Effect |
|---|---|
| new section | that account starts, the others keep their IDLE session |
| section removed | its thread is asked to stop; it finishes the message it is delivering, logs out and ends |
| any value changed (password, host, folder, `lmtp_recipient`) | that one account reconnects |
| comment, blank line or key order changed | nothing - the comparison is on the values an account actually reads |

Nothing is delivered twice and nothing is lost by stopping an account: the flag is checked between fetch
rounds, so a thread always finishes the message it is in the middle of handing over.

Three things a bad reload cannot do:

* **fail to parse** (a truncated file, a stray `[`) - the error is logged and the running accounts are left
  alone;
* **stop everything** - a file with no account section at all is refused with `settings.ini has no account
  section at all - keeping the N running account(s) as they are`;
* **be read half-written** - the content has to be identical across re-reads before it is applied. With
  `generate_config.sh` this is only a safety net (it writes a temp file and `mv`s it), but it protects a
  hand-edited file or a generator that still uses `>`.

Tunables (defaults shown):

| Variable | Meaning |
|---|---|
| `CONFIG_AUTOUPDATE=false` | `true` follows settings.ini at runtime; `false` (the default) reads it once at startup and ignores SIGHUP |
| `GETMAIL_CONFIG_RELOAD_INTERVAL=30` | seconds between re-reads; `0` means only SIGHUP reloads |
| `GETMAIL_CONFIG_SETTLE_WAIT=0.5` | re-read gap used to check the file is not still being written |
| `GETMAIL_CONFIG_FILE=/app/conf/settings.ini` | the script always uses that path; set the variable only to run it outside its container |

Apply a change immediately instead of waiting for the interval:

```
docker kill --signal=HUP getmail          # or: docker kill --signal=HUP getmail-mailcow
```

With `CONFIG_AUTOUPDATE=false` that signal is answered with `SIGHUP ignored` instead of a reload - the
handler exists so the signal cannot kill the container.

Two consequences of that, both already set in the compose files:

* the **whole `conf` directory** is mounted (`./conf:/app/conf:rw`), not the single file. A bind mount follows
  the inode, so with a file mount an `mv` on the host would be invisible to the running container forever.
  `rw` also leaves the door open for the container to rewrite the file itself.
* the file must be readable by uid 2999, the user the container runs as. `generate_config.sh` chowns it to
  `2999:2999` when run as root (mode stays 600, so it is readable by the container and by root only).

A section that cannot be started (missing `imap_password`, a `send_protocol` that is neither `lmtp` nor
`smtp`) is reported as
`account not started, unusable config section (...)`, makes the container unhealthy, and is retried when its
settings change - not every 30 seconds.

# Liveness and healthcheck

A watchdog thread rewrites `/tmp/heartbeat` every 30 seconds, but only while every account thread is
alive AND has made progress in the last 300 seconds. The `healthcheck` in `docker-compose.yml` (and in
the mailcow override) only looks at the age of that file:

```
test: ["CMD-SHELL", "find /tmp/heartbeat -mmin -2 | grep -q ."]
```

An account whose thread died (a server that does not offer IDLE, a config error) or is wedged in a
socket read therefore makes the container `unhealthy` instead of leaving it silently "Up" - `restart:
always` cannot detect that on its own. Status: `docker inspect --format '{{.State.Health.Status}}' <container>`.

Tunables (defaults shown), all environment variables:

| Variable | Meaning |
|---|---|
| `GETMAIL_HEARTBEAT_PATH=/tmp/heartbeat` | file the healthcheck looks at |
| `GETMAIL_WATCHDOG_INTERVAL=30` | seconds between watchdog passes |
| `GETMAIL_THREAD_STALE_AFTER=300` | seconds without progress before an account counts as stuck |
| `GETMAIL_EXIT_ON_UNHEALTHY=0` | if > 0: seconds unhealthy before the container sends itself SIGTERM so the restart policy can act. Both compose files set `60` |
| `GETMAIL_SHUTDOWN_TIMEOUT=35` | per-thread join budget on shutdown. It must be **larger than `GETMAIL_IDLE_CHECK_TIMEOUT`** (an in-flight `idle_check()` is a blocking read that nothing can interrupt) and **smaller than `stop_grace_period`** in the compose file, which is 45s |

Docker does not restart an unhealthy container by itself, so both compose files set
`GETMAIL_EXIT_ON_UNHEALTHY=60`: once the watchdog has seen the container unhealthy for 60 seconds it
sends itself SIGTERM, the main thread runs its normal shutdown, and `restart: always` brings it back.
No autoheal sidecar, no external watcher.

The value is **seconds, not a switch** (`true` is not accepted), and the watchdog counts in
`GETMAIL_WATCHDOG_INTERVAL` (30 s) steps - so `1`, `30` and `45` all mean "restart at the first
unhealthy pass", while `60` lets one pass clear on its own before committing to the restart. It is a
delay *after* detection: a dead thread is detected on the next pass, a wedged one only after
`GETMAIL_THREAD_STALE_AFTER` (300 s) without progress. Note Docker's own health status flips later
still (`retries: 3` x `interval: 30s`), so the container usually fixes itself before `docker inspect`
ever reports it unhealthy.

The restart is only requested for problems a restart can fix. A config section the script could not
use makes the container unhealthy but leaves the process alone, because restarting would just crash-loop
on the same typo; the fix there is the config file, and the log says which section.

# Timeouts, backoff and fail-closed behaviour

Every socket in the script now has an explicit timeout. This matters because both `imapclient` and
`smtplib` default to `timeout=None`: a provider or a Dovecot that accepts the connection and then says
nothing used to stop an account thread forever, with the container still reporting "Up".

| Variable | Meaning |
|---|---|
| `GETMAIL_IMAP_CONNECT_TIMEOUT=15` | seconds to establish the IMAP connection |
| `GETMAIL_IMAP_READ_TIMEOUT=120` | seconds to wait for an IMAP reply (`search`/`fetch`/`noop`); `idle_check` manages its own timeout and is unaffected |
| `GETMAIL_DELIVERY_TIMEOUT=30` | seconds for the LMTP/SMTP handover of one message |
| `GETMAIL_BACKOFF_STEP=60` / `GETMAIL_BACKOFF_MAX=900` | retry backoff grows `step * n^2` but is capped, with jitter so accounts do not retry in lockstep |
| `GETMAIL_LOGIN_RETRY_AFTER=900` | fixed slow retry while the server rejects the credentials |
| `GETMAIL_REJECTED_UIDS_MAX=1000` | how many UIDs per account are remembered as permanently rejected (5xx) so they are not fetched and re-attempted every round; oldest entries are dropped and simply get one more attempt |
| `GETMAIL_RECONNECT_DELAY=2` | pause after a benign IDLE reconnect, so a server that keeps dropping us is not a hot loop |
| `GETMAIL_IDLE_CHECK_TIMEOUT=30` | seconds one `idle_check()` waits before returning empty; also `imap_idle_check_interval` per account in settings.ini |

Three behaviour rules, all of them "fail closed but loudly":

- **A bad account section does not take the others down.** A section missing `imap_password` is logged,
  reported as unhealthy and skipped; the remaining accounts keep running. Fixing a typo does not need a
  restart of the others, and the container will not restart itself over it.
- **A refused message is told apart from an unreachable relay.** A `5xx` reply (`User unknown in virtual
  mailbox table`, over quota `5.2.2`, a rspamd reject) is a verdict: the message is left on the source
  server, logged once as `delivery permanently rejected, message left on the source server and not
  retried: <detail>`, and its UID is remembered so later rounds skip it. A `4xx` or any connection failure
  is a hiccup: it is logged as `delivery failed, will retry: <detail>`, the round reports
  `N message(s) could not be delivered to <protocol>` and the account backs off. Nothing is deleted until
  it is delivered, so a retry is always safe. Fix the cause at the source, then a config reload or a
  container restart forgets the remembered UIDs and the message is picked up again.

Note that a socket timeout cannot interrupt a DNS lookup (`getaddrinfo` is blocking): a wrong
`lmtp_hostname` still blocks until the resolver gives up. The watchdog catches that as "no progress".

The IDLE wait used to be 1 second (`self.idle_check_timeout = 1`), so every account thread woke up
once a second forever - one syscall per second per account, mostly to notice the shutdown flag. It is
30 seconds now, configurable with `GETMAIL_IDLE_CHECK_TIMEOUT` globally or `imap_idle_check_interval`
per account. `idle_check()` returns as soon as the server sends anything, so mail is still delivered
immediately; the only cost is that a shutdown or a periodic safety fetch can be up to 30 seconds late.
Do not set it near `GETMAIL_THREAD_STALE_AFTER` (the watchdog reads "no progress for N seconds" as
stuck), and do not set it below 1 - an `idle_check(0)` that comes back empty is read as a dead
connection, and the account reconnects in a loop. The one real cost is shutdown: a thread already
inside a 30 second `idle_check()` cannot be woken up, so `GETMAIL_SHUTDOWN_TIMEOUT` (35s) and
`stop_grace_period` (45s) were raised to cover one full wait. If you set a larger
`imap_idle_check_interval`, raise both with it, or the log ends with
`<account>: still running after N s, abandoning it` and Docker's SIGKILL does the logout.

# Which build is running?

Every start logs one line saying what is in the container:

```
2026-12-02 17:44:03,112 - MainThread - INFO: getmail-imap2lmtp build: v1.0.0-3-g1357e0c-dirty
```

That matters because the image is built locally (`pull_policy: never`), so the image and the compose
file are a matched pair and can drift apart silently - on 2026-12-02 a container ran an image built
before the config path moved to `/app/conf/settings.ini` while the compose file already mounted the
new location, and the only clue was a crash loop. The stamp is baked in as `ARG GETMAIL_BUILD` by the
[release workflow](.github/workflows/release.yml) (the tag, or the commit sha for an untagged build),
and read back from `/app/buildinfo` at startup.

For a local build, pass the stamp yourself so the log tells you which checkout is running:

```
cd /opt/mailcow-getmail && git pull
docker compose build --build-arg GETMAIL_BUILD="$(git describe --always --dirty --tags)" getmail
```

`--dirty` means the working tree had uncommitted changes, so a hand-patched container is visible from
the log. `docker compose build` cannot work that out on its own, because the build context is
`./Dockerfiles` and holds no `.git`.

If the line says `no stamp`, the image was built with a plain `docker compose build` and no
`--build-arg`. Override the path of the stamp file with `GETMAIL_BUILDINFO_PATH`, or set
`GETMAIL_BUILD` in the environment to stamp a running container without rebuilding the image.

# Releases and the image

[.github/workflows/release.yml](.github/workflows/release.yml) runs on every push to `main`. If the
subject line of the commit contains one of the keywords `#major`, `#minor` or `#patch`, the workflow
computes the next version from the highest tag in the repository, pushes that tag, and publishes the
image:

```
git commit -m 'Fall back to COPY + DELETE when the server lacks MOVE (#patch)'
git push
# -> tag v1.0.1 created, image ghcr.io/entrhopi/mailcow-getmail:1.0.1 and :latest pushed
```

A commit without a keyword is still built, but only as `:edge`, so there is always a current image
without pretending it is a release. Write `[skip release]` anywhere in the message to hold a commit
back from being tagged. Only the subject line is scanned, so the body may talk about the keywords in
prose. If several keywords appear in the subject, `#major` wins over `#minor` over `#patch`; if the
computed tag already exists the run fails rather than moving a published tag.

To run a published image instead of building one, replace the `build:` block of the service with an
`image:` line:

```
  image: ghcr.io/entrhopi/mailcow-getmail:1.0.1
```

Pin a version rather than `:latest` if you want to decide when the container changes.

# Credits

- https://github.com/christianbur/getmail (original author)
- https://github.com/mkrumbholz/getmail (further development)
