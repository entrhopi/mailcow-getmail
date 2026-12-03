# Getmail

Getmail is a small Python script to retrieve emails from IMAP accounts (e.g. gmx.de, gmail.com) and deliver these emails to the Mailcow/Dovecot mailbox. 
I wrote to Getmail because I couldn't find any other solution with IMAP-IDLE in 2018 https://github.com/mailcow/mailcow-dockerized/issues/1554. 
Emails are retrieved using IMAP IDLE, so emails are retrieved immediately and not after a fixed interval (as with imapsync from Mailcow). 
The transfer to Mailcow is done via [LMTP interface (simplified SNMP) from Dovecot](https://doc.dovecot.org/configuration_manual/howto/postfix_dovecot_lmtp/), 
so you can also use the [sieve rules from Dovecoat](https://doc.dovecot.org/configuration_manual/sieve/examples/) (imapsync from Mailcow only allows a fixed folder). The goal of Getmail is to empty the entire INBOX. If the source IMAP account contains emails, 
you should copy/move them to another folder for testing (e.g. with an email programm or webmail).

**Jump to** — [Quick start](#quick-start) · [Config file](#config-file) ·
[Generate the config from mailcow](#generate-the-config-from-mailcow) ·
[Change accounts without a restart](#change-accounts-without-a-restart) ·
[Liveness and healthcheck](#liveness-and-healthcheck) ·
[Timeouts and fail-closed](#timeouts-and-fail-closed)

## Quick start

```bash
cd /opt && git clone https://github.com/entrhopi/mailcow-getmail.git && cd mailcow-getmail

# 1. hook into mailcow — CHECK first whether mailcow already has a docker-compose.override.yml
cp mailcow-dockerized_docker-compose.override.yml /opt/mailcow-dockerized/docker-compose.override.yml

# 2. write your config
cp conf/settings.ini.example conf/settings.ini && vi conf/settings.ini

# 3. build and start
docker compose build getmail && docker compose up -d
cd /opt/mailcow-dockerized && docker compose up -d

# 4. watch the log
docker compose logs -f getmail-mailcow
```

Prebuilt images instead of building: `image: ghcr.io/entrhopi/mailcow-getmail:latest` (both compose files mark
the two lines to replace). The [release workflow](.github/workflows/release.yml) publishes a version tag for
any `main` commit whose subject says `#major` / `#minor` / `#patch`, and `:edge` for every other commit.

## Config file

`conf/settings.ini`. Everything under `[DEFAULT]` applies to every account; usually only `imap_hostname`,
`imap_username` and `imap_password` need changing. **One folder per section** — to watch `Junk` as well as
`INBOX`, add a second section for the same account.

```ini
[INBOX_test_gmx.de]
imap_hostname:     imap.gmx.net
imap_username:     test@gmx.de
imap_password:     xxx
# imap_sync_folder: INBOX        <- the default

[JUNK_test_gmx.de]
imap_hostname:     imap.gmx.net
imap_username:     test@gmx.de
imap_password:     xxx
imap_sync_folder:  Junk
```

**Delete or keep on the source.** By default a fetched message is **deleted** (`imap_move_enable: False`) —
emptying the folder is the point. To keep a copy on the source instead:

```ini
imap_move_enable: True
imap_move_folder: getmail      # this folder must already exist on the source
```

**Reliability knobs** (from the 2026 upstream updates):

| setting | what it fixes |
|---|---|
| `imap_periodic_fetch_interval:` (default 60) | forced full fetch every N seconds even when the server never sent an IDLE `EXISTS` — some providers drop those silently and mail arrives late. `0` = pure IDLE |
| malformed `From:` | no longer blocks delivery: the envelope sender is validated and falls back to `lmtp_recipient:` / `smtp_recipient:`; the visible `From:` is left alone. Used to fail as `501 Invalid FROM` on every retry |
| `BYE timeout`, lost connection | reconnects immediately instead of counting an error and delaying the retry by counter² minutes |

**Three things to get right:**

1. **`lmtp_recipient:` goes in the account section, never in `[DEFAULT]`.** A `[DEFAULT]` value is inherited by
   every section, so one placeholder routes *all* external accounts into one mailbox — and if that mailbox does
   not exist Dovecot refuses the mail and getmail retries forever. A section with no recipient at all is
   refused at startup.
2. **getmail has no virus scanner.** On the default `lmtp` path nothing scans the message. For virus and spam
   checks use the `smtp` path below and let mailcow's rspamd do it once, for every mailbox, with the
   definitions mailcow keeps current.
3. **One plaintext password per account.** Keep the file `chmod 600` — it is bind-mounted into the container
   and it ends up in your backups.

**Sieve.** Every retrieved message gets two headers, `X-getmail-retrieved-from-mailbox-user` and
`X-getmail-retrieved-from-mailbox-folder`. Filter on them in mailcow (Mail Setup → Filters → Add Filter):

```sieve
require ["fileinto", "keep"];
if header :contains "X-getmail-retrieved-from-mailbox-user" ["test@gmx.de", "test2@gmx.de"] {
    fileinto "INBOX/Getmail_GMX";
} else {
    keep;                        # the rest goes to INBOX
}
```

**Time zone.** Both compose files use `TZ=${TZ:-Europe/Berlin}`, so the container has a sane zone even when the
host has none. In mailcow, TZ normally comes from `mailcow.conf` (mailcow generates `.env` from it), so the
fallback rarely applies there.

## Generate the config from mailcow

If the external accounts already live in the mailcow UI (Mail Setup → Mailbox access → External accounts, i.e.
the `imapsync` table), `generate_config.sh` writes the whole config for you:

```bash
cd /opt/mailcow-getmail
./generate_config.sh        # no restart needed - a running getmail picks it up within 30 s, see below
```

- Reads the mysql credentials from `/opt/mailcow-dockerized/mailcow.conf`.
- One section per job with `active = 0`, recipient set to that job's mailcow mailbox — and only for the
  **active** protocol, because a section missing it stops at startup with
  `no smtp_recipient configured, which send_protocol: smtp requires` instead of delivering somewhere else.
- The `[DEFAULT]` block it writes is laid out exactly like `conf/settings.ini.example` (same keys, order,
  comments) so generated and hand-written files diff cleanly — except that the recipient line in `[DEFAULT]`
  stays commented out (each `[JOB_…]` gets its own) and, with `SEND_PROTOCOL=smtp`, the `smtp_*` block is
  uncommented and points at `postfix-mailcow` rather than the `piler` example in the file.
- Written `chmod 600`, built next to the old file and `mv`'d into place — atomic, so a running getmail sees
  either the complete old file or the complete new one, never a half-written one.
- **Re-running overwrites `conf/settings.ini`: edit the mailcow UI, not the file.**

**Why `active = 0`:** mailcow runs its `active = 1` jobs itself through imapsync. A job getmail should fetch
has to stay switched off in the UI, otherwise both sides pull the same source account.

**Choosing the delivery path** — `send_protocol`, taken from the environment:

```bash
SEND_PROTOCOL=smtp ./generate_config.sh      # default is lmtp
```

| path | where it injects | what runs | what you lose |
|---|---|---|---|
| `lmtp` (default) | Dovecot LMTP, `dovecot-mailcow:24` — mailcow's **last** hop | LDA plugins: Sieve, SOGo filters, out-of-office, quotas | rspamd never sees the message: no ClamAV, no spam score, no `X-Spam-Flag` for a "move to Junk" rule, no quarantine, no DKIM |
| `smtp` | `postfix-mailcow:25` (elsewhere: `SMTP_HOSTNAME` / `SMTP_PORT`), which then delivers to that same LMTP hop | the whole inbound chain: rspamd + ClamAV, spam verdict, quarantine — **plus** everything in the `lmtp` row | a rspamd reject comes back as `5xx`, so that message **stays on the source server** and is logged once instead of retried forever |

## Change accounts without a restart

`CONFIG_AUTOUPDATE` is **off** by default — in the app and in both compose files — so the file is read once at
startup and every change needs a restart. Set it to `true` in the compose file you use and a running container
follows `settings.ini`, which is what makes a cron around `generate_config.sh` useful:

```
# /etc/cron.d/mailcow-getmail - accounts added in the mailcow UI are picked up within 10 minutes
# (needs CONFIG_AUTOUPDATE=true, otherwise only a restart reads the new file)
*/10 * * * * root /opt/mailcow-getmail/generate_config.sh > /dev/null 2>&1
```

| tunable | default |
|---|---|
| `CONFIG_AUTOUPDATE` | `false` — `true` follows the file at runtime (`docker kill --signal=HUP getmail-mailcow` reloads it immediately); `false` reads it once at startup and ignores SIGHUP |
| `GETMAIL_CONFIG_RELOAD_INTERVAL` | `30` seconds between re-reads; `0` = only SIGHUP reloads |
| `GETMAIL_CONFIG_SETTLE_WAIT` | `0.5` — re-read gap used to prove the file is not still being written |
| `GETMAIL_CONFIG_FILE` | `/app/conf/settings.ini` — the script always uses that path; set it only to run outside its container |

## Liveness and healthcheck

A watchdog thread rewrites `/tmp/heartbeat` every 30 seconds, **only while every account thread that started
is alive and has made progress in the last 300 seconds**. The `healthcheck` in both compose files only looks at
the age of that file:

```
test: ["CMD-SHELL", "find /tmp/heartbeat -mmin -2 | grep -q ."]
```

So a thread that died (a server without IDLE) or is wedged in a socket read makes the container `unhealthy`
instead of silently "Up" — which `restart: always` cannot detect on its own. A `settings.ini` section that failed
to start is **logged by name but does not make the container unhealthy**: the other accounts keep delivering, and
no restart fixes a typo. Status: `docker inspect --format '{{.State.Health.Status}}' <container>`. Which account
is at fault: `docker exec <container> ls -l /tmp/heartbeat.d` — one file per account, mtime plus what it thinks.

| tunable | default |
|---|---|
| `GETMAIL_HEARTBEAT_PATH` | `/tmp/heartbeat` — the file the healthcheck looks at |
| `GETMAIL_HEARTBEAT_DIR` | `/tmp/heartbeat.d` — one status file per account, so `ls -l` names the one that went quiet. Diagnostics only: the healthcheck never reads this directory. `''` turns the files off |
| `GETMAIL_WATCHDOG_INTERVAL` | `30` seconds between watchdog passes |
| `GETMAIL_THREAD_STALE_AFTER` | `300` seconds without progress before an account counts as stuck |
| `GETMAIL_EXIT_ON_UNHEALTHY` | `0` = never; otherwise **seconds** unhealthy before the process sends itself SIGTERM — Docker never restarts an unhealthy container on its own. Seconds, not a switch (`true` is not accepted), counted in `GETMAIL_WATCHDOG_INTERVAL` steps, so `1`/`30`/`45` all mean “restart at the first unhealthy pass”. Both compose files set `60`. Only a dead or wedged thread triggers it, never a bad config section |
| `GETMAIL_SHUTDOWN_TIMEOUT` | `35` — per-thread join budget on shutdown. Must be **larger than `GETMAIL_IDLE_CHECK_TIMEOUT`** (an in-flight `idle_check()` is an uninterruptible blocking read) and **smaller than `stop_grace_period`**, which is 45s |

## Timeouts and fail-closed

Every socket has an explicit timeout, because both `imapclient` and `smtplib` default to `timeout=None`: a
provider or a Dovecot that accepts the connection and then says nothing used to stop an account thread forever
while the container still reported "Up".

| tunable | default |
|---|---|
| `GETMAIL_IMAP_CONNECT_TIMEOUT` | 15 s to establish the IMAP connection |
| `GETMAIL_IMAP_READ_TIMEOUT` | 120 s for an IMAP reply (`search`/`fetch`/`noop`); `idle_check` manages its own timeout |
| `GETMAIL_DELIVERY_TIMEOUT` | 30 s for the LMTP/SMTP handover of one message |
| `GETMAIL_BACKOFF_STEP` / `GETMAIL_BACKOFF_MAX` | 60 / 900 — backoff grows `step * n²`, capped, with jitter so accounts do not retry in lockstep |
| `GETMAIL_LOGIN_RETRY_AFTER` | 900 — fixed slow retry while the server rejects the credentials |
| `GETMAIL_REJECTED_UIDS_MAX` | 1000 UIDs per account remembered as permanently rejected (5xx) so they are not re-fetched every round; the oldest are dropped and simply get one more attempt |
| `GETMAIL_RECONNECT_DELAY` | 2 s pause after a benign IDLE reconnect, so a server that keeps dropping us is not a hot loop |
| `GETMAIL_IDLE_CHECK_TIMEOUT` | 30 s one `idle_check()` waits before returning empty; per account: `imap_idle_check_interval`. `idle_check()` returns as soon as the server sends anything, so mail is still delivered immediately. Keep it below `GETMAIL_THREAD_STALE_AFTER` and never below 1 — an `idle_check(0)` that comes back empty reads as a dead connection and the account reconnects in a loop |

# Credits

- https://github.com/christianbur/getmail (original author)
- https://github.com/mkrumbholz/getmail (further development)
