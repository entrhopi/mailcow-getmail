import ssl
import time
import os
import datetime
import email
import smtplib
import threading
import traceback
import re
import base64
import quopri
import signal
import logging
import sys
import socket
import struct
import random
import hashlib

import imapclient
import configparser
import humanfriendly
from email.utils import parseaddr

# --- liveness / heartbeat -----------------------------------------------------------
# The container healthcheck (see docker-compose.yml) only looks at the mtime of
# HEARTBEAT_PATH. The Watchdog below refreshes that file while every Getmail thread is
# alive AND has made progress recently, so a thread that died (sys.exit on a server
# without IDLE, a config error) or is stuck in a socket read (imapclient has no socket
# timeout by default) turns the container UNHEALTHY instead of leaving it silently "Up".
# Every value below is overridable per deployment without touching the code.
HEARTBEAT_PATH     = os.environ.get('GETMAIL_HEARTBEAT_PATH',     '/tmp/heartbeat')
WATCHDOG_INTERVAL  = int(os.environ.get('GETMAIL_WATCHDOG_INTERVAL',  '30'))  # seconds between checks
THREAD_STALE_AFTER = int(os.environ.get('GETMAIL_THREAD_STALE_AFTER', '300')) # seconds without progress -> stuck
EXIT_ON_UNHEALTHY  = int(os.environ.get('GETMAIL_EXIT_ON_UNHEALTHY',  '0'))   # seconds unhealthy before asking for a restart (0 = never)
SHUTDOWN_TIMEOUT   = int(os.environ.get('GETMAIL_SHUTDOWN_TIMEOUT',   '35'))  # per-thread join budget; must exceed GETMAIL_IDLE_CHECK_TIMEOUT (an in-flight idle_check() cannot be interrupted) and stay below compose's stop_grace_period

# --- connection timeouts and retry backoff -----------------------------------------
# imapclient's timeout defaults to None, i.e. a socket read that never returns. That is
# the single most likely way an account thread ends up wedged forever with the container
# looking healthy, so every connection gets explicit connect/read timeouts.
IMAP_CONNECT_TIMEOUT = float(os.environ.get('GETMAIL_IMAP_CONNECT_TIMEOUT', '15'))
IMAP_READ_TIMEOUT    = float(os.environ.get('GETMAIL_IMAP_READ_TIMEOUT',    '120'))
CLAMD_TIMEOUT        = float(os.environ.get('GETMAIL_CLAMD_TIMEOUT',         '30'))
CLAMD_RETRY_AFTER    = int(os.environ.get('GETMAIL_CLAMD_RETRY_AFTER',       '60'))   # scanner down: pause before refetching
# smtplib's default timeout is None as well, so a Dovecot that accepts the connection and
# says nothing stops the whole fetch round indefinitely. Note this cannot interrupt a DNS
# lookup (getaddrinfo is not covered by a socket timeout) - the watchdog catches that one.
DELIVERY_TIMEOUT     = float(os.environ.get('GETMAIL_DELIVERY_TIMEOUT',       '30'))
# Backoff was 60 * n * n with no ceiling: after ten failures an account stayed silent for
# over 100 minutes. Grow quadratically but cap it, and jitter so several accounts do not
# retry in lockstep against the same provider.
BACKOFF_STEP         = int(os.environ.get('GETMAIL_BACKOFF_STEP',           '60'))
BACKOFF_MAX          = int(os.environ.get('GETMAIL_BACKOFF_MAX',           '900'))
RECONNECT_DELAY      = float(os.environ.get('GETMAIL_RECONNECT_DELAY',       '2'))   # pause after a benign reconnect
LOGIN_RETRY_AFTER    = int(os.environ.get('GETMAIL_LOGIN_RETRY_AFTER',     '900'))   # rejected credentials: retry slowly
# Ceiling on the per-account set of UIDs a 5xx rejected for good. The set only has to live
# as long as the process, but an unbounded mailbox of permanently undeliverable mail would
# grow it without limit; oldest entries are dropped and simply get one more attempt.
REJECTED_UIDS_MAX    = int(os.environ.get('GETMAIL_REJECTED_UIDS_MAX',     '1000'))
# How long idle_check() waits for an IDLE notification before returning empty. It used to be
# 1 s, so every account thread woke up once a second forever - one syscall per second per
# account - mostly to notice the shutdown flag. idle_check() returns as soon as the server
# says anything, so a larger value costs nothing while mail arrives; it only delays shutdown
# and the periodic safety fetch by up to this many seconds. Keep it well below
# GETMAIL_THREAD_STALE_AFTER, which is how long a thread may go without marking progress
# before the watchdog calls it stuck.
IDLE_CHECK_TIMEOUT   = float(os.environ.get('GETMAIL_IDLE_CHECK_TIMEOUT',   '30'))

# --- build stamp ---------------------------------------------------------------------
# After a restart - by hand, by the restart policy, or by a watchdog SIGTERM - there is no way
# to tell which build is running, and "did my change land?" is the first question in every
# report. The Dockerfile bakes the version into this file at build time (the release workflow
# passes it, or `docker compose build --build-arg GETMAIL_BUILD="$(git describe --always --dirty --tags)"
# for a local build), and the script logs it once at startup. A missing file or the literal
# 'unknown' means the image was built without --build-arg GETMAIL_BUILD=..., which is not an error.
BUILDINFO_PATH       = os.environ.get('GETMAIL_BUILDINFO_PATH', '/app/buildinfo')

# --- config file and reload at runtime ----------------------------------------------
# conf/settings.ini is generated from mailcow's database, so it changes when an account is
# added in the mailcow UI. CONFIG_AUTOUPDATE=true follows it at runtime: a new account starts,
# a removed one stops and a changed one reconnects - without restarting the container and
# dropping every other IDLE session. It is off by default, and off in both compose files too: without
# it the file is read once at startup and any change needs a container restart, as it always was.
CONFIG_AUTOUPDATE      = os.environ.get('CONFIG_AUTOUPDATE', 'false').strip().lower() not in ('false', '0', 'no', 'off', '')
CONFIG_RELOAD_INTERVAL = int(os.environ.get('GETMAIL_CONFIG_RELOAD_INTERVAL', '30'))  # seconds; 0 = reload only on SIGHUP
CONFIG_SETTLE_WAIT     = float(os.environ.get('GETMAIL_CONFIG_SETTLE_WAIT',   '0.5')) # re-read gap, see read_config_stable()

# The config file is always /app/conf/settings.ini. The compose files mount the whole conf
# directory rather than the single file - a bind mount follows the inode, and generate_config.sh
# replaces the file with mv - so it sits one level deeper than the old './settings.ini'.
# GETMAIL_CONFIG_FILE exists only for running the script outside its container.
CONFIG_PATH            = os.environ.get('GETMAIL_CONFIG_FILE', '/app/conf/settings.ini')


class ImapReconnect(Exception):
    """Benign signal: reconnect the IMAP IDLE session immediately, without backoff."""
    pass


class ClamdUnavailable(Exception):
    """The virus scanner cannot be reached or answered nonsense.

    Raised instead of the old silent 'return False': the message must be neither delivered
    (it is unscanned) nor deleted (it would be lost), so it stays on the server and run()
    backs off before trying the whole fetch round again.
    """
    pass


class DownstreamUnavailable(Exception):
    """At least one message could not be handed to Dovecot/LMTP (or SMTP) in this round.

    The messages stay on the source server, so nothing is lost - but a fetch round that
    delivered nothing must not look like a healthy idle loop, otherwise a broken LMTP is
    invisible until someone notices mail piling up. run() catches it as a normal error and
    applies the capped backoff.
    """
    pass


def classify_delivery_error(e):
    """Return (is_permanent, detail) for an smtplib failure on the LMTP or SMTP hand-over.

    A 5xx is a verdict, not a hiccup: 'User unknown in virtual mailbox table', a message
    over the recipient's quota (5.2.2) or a rspamd reject will not start working on the
    eleventh try. A 4xx - an milter tempfail, Dovecot answering 452 because the mailbox is
    temporarily over quota - and any connection or timeout failure ARE worth retrying.
    Without this split every failure collapsed into 'return False', so a permanently
    rejected message was retried forever and its account never stopped backing off (c-mtf9).
    """
    code = None
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        # {addr: (code, message)} - one reply per recipient; we deliver to exactly one.
        replies = list(e.recipients.values()) if getattr(e, 'recipients', None) else []
        code = replies[0][0] if replies and replies[0] else None
        detail = "; ".join("%s %s" % (c, m.decode() if isinstance(m, bytes) else m)
                          for c, m in replies if c) or str(e)
    elif isinstance(e, smtplib.SMTPHeloError):
        # subclass of SMTPResponseException, but its code is the HELO reply, not a verdict
        # about this message - never treat it as permanent
        return False, "%s: %s" % (type(e).__name__, e)
    elif isinstance(e, smtplib.SMTPResponseException):
        # rejected MAIL FROM / DATA, or a milter answering with a reply code
        code = e.smtp_code
        detail = e.smtp_error.decode() if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
    elif isinstance(e, smtplib.SMTPException):
        # SMTPServerDisconnected / SMTPHeloError / SMTPDataError without a code
        return False, "%s: %s" % (type(e).__name__, e)
    else:
        return False, "%s: %s" % (type(e).__name__, e)
    return (code is not None and 500 <= code < 600), "%s (%s)" % (type(e).__name__, detail)


class DeliveryResult(object):
    """Outcome of one hand-over: 'ok', 'permanent' (never retry) or 'transient' (retry).

    Replaces the boolean the delivery methods used to return. A boolean cannot tell a 550
    from a 451, and check_mail() has to know the difference: a transient failure must retry
    the round, a permanent one must be remembered and left alone (see rejected_uids).
    """
    __slots__ = ('status', 'detail')

    def __init__(self, status, detail=None):
        self.status = status
        self.detail = detail

    @property
    def ok(self):
        return self.status == 'ok'

    def __bool__(self):
        return self.status == 'ok'

    def __repr__(self):
        return "DeliveryResult(%r, %r)" % (self.status, self.detail)


def sanitize_envelope_from(email_message, fallback):
    """Return a syntactically valid envelope sender (MAIL FROM).

    smtplib otherwise derives MAIL FROM from the From: header; a malformed From:
    (newlines, missing '<>', extra text) then makes the (L)MTP server reject the
    mail with '501 Invalid FROM' on every retry, so it can never be delivered.
    The visible From: header is left untouched - only the SMTP envelope changes.
    """
    addr = parseaddr(email_message.get('From', ''))[1]
    if (not addr) or ('@' not in addr) or re.search(r'[\s<>,;]', addr):
        logging.warning("Malformed From header (%r); using fallback envelope sender %s"
                        % (email_message.get('From'), fallback))
        return fallback
    return addr


class Getmail(threading.Thread):

    def __init__(self, configparser_file, config_name):
        threading.Thread.__init__(self)
        self.event = threading.Event()
        #self.configparser_file = configparser_file
        #self.config_name = config_name
        #self.setName("Thread-%s" % config_name)
        self.name = "Thread-%s" % config_name
        self.imap = None
        self.exit_imap_idle_loop = False
        self.exception_counter = 0
        self.print_lock = threading.Lock()
        self.last_renew_imap_idle_connection = time.monotonic()
        self.last_periodic_fetch = time.monotonic()
        self.last_activity = time.monotonic()   # read by Watchdog, written by mark_activity()
        self.in_backoff = False                 # waiting to retry is not the same as being stuck
        self.login_rejected = False             # set when the server refused our credentials
        # UIDs a 5xx rejected for good. search() asks for ALL, so a message we must not
        # deliver again would otherwise be re-fetched, re-attempted and re-logged every
        # round; it is skipped here instead. Cleared when the section is reloaded (a new
        # Getmail object), because the operator may well have fixed the cause by then.
        self.rejected_uids = set()

        self.imap_hostname        = configparser_file.get(       config_name, 'imap_hostname')
        self.imap_port            = configparser_file.getint(    config_name, 'imap_port')
        self.imap_ssl             = configparser_file.getboolean(config_name, 'imap_ssl', fallback=True)
        self.imap_username        = configparser_file.get(       config_name, 'imap_username')
        self.imap_password        = configparser_file.get(       config_name, 'imap_password')
        self.imap_move_folder     = configparser_file.get(       config_name, 'imap_move_folder', fallback="getmail")
        self.imap_sync_folder     = configparser_file.get(       config_name, 'imap_sync_folder', fallback="INBOX")
        self.imap_move_enable     = configparser_file.getboolean(config_name, 'imap_move_enable', fallback=False)
        self.imap_debug           = configparser_file.getboolean(config_name, 'imap_debug', fallback=False)
        # Safety net: force a full fetch every N seconds even if the server sent no
        # IDLE 'EXISTS' notification (some servers silently drop them -> mail piles up
        # on the server and is only delivered late). 0 disables it (pure IDLE behaviour).
        self.imap_periodic_fetch_interval = configparser_file.getint(config_name, 'imap_periodic_fetch_interval', fallback=60)
        # Seconds one idle_check() waits before returning empty (see IDLE_CHECK_TIMEOUT above).
        # Only set this per account for a server that is known to be slow with IDLE notifications.
        self.idle_check_timeout = configparser_file.getfloat(config_name, 'imap_idle_check_interval', fallback=IDLE_CHECK_TIMEOUT)
        if self.idle_check_timeout < 1:
            # idle_check(0) returns straight away, and check_imap_idle_response() reads an empty
            # round that fast as a dead connection - the account would reconnect in a hot loop.
            logging.warning("%s: imap_idle_check_interval %s is below 1 s, using 1 s" % (config_name, self.idle_check_timeout))
            self.idle_check_timeout = 1.0

        self.send_protocol        = configparser_file.get(       config_name, 'send_protocol', fallback="lmtp")

        self.lmtp_hostname        = configparser_file.get(       config_name, 'lmtp_hostname', fallback="localhost")
        self.lmtp_port            = configparser_file.getint(    config_name, 'lmtp_port', fallback=24)
        self.lmtp_recipient       = configparser_file.get(       config_name, 'lmtp_recipient', fallback=None)
        self.lmtp_debug           = configparser_file.getboolean(config_name, 'lmtp_debug', fallback=False)

        self.smtp_hostname        = configparser_file.get(       config_name, 'smtp_hostname', fallback="localhost")
        self.smtp_port            = configparser_file.getint(    config_name, 'smtp_port', fallback=25)
        self.smtp_recipient       = configparser_file.get(       config_name, 'smtp_recipient', fallback=None)
        self.smtp_debug           = configparser_file.getboolean(config_name, 'smtp_debug', fallback=False)

        # The delivery target is not optional.  It used to default to "local@localhost", so a
        # section that forgot lmtp_recipient handed every message to an address Dovecot rejects:
        # the mail stayed on the source server and the account retried it forever.  Raise here
        # instead - start_getmail() turns this into one clear "account not started" line.
        self.send_protocol = self.send_protocol.lower()
        if self.send_protocol not in ("lmtp", "smtp"):
            raise ValueError("send_protocol %r is neither 'lmtp' nor 'smtp'" % self.send_protocol)
        self.delivery_recipient = self.lmtp_recipient if self.send_protocol == "lmtp" else self.smtp_recipient
        if self.delivery_recipient is None:
            raise ValueError("no %s_recipient configured, which send_protocol: %s requires" % (self.send_protocol, self.send_protocol))
        if "@" not in self.delivery_recipient:
            raise ValueError("%s_recipient %r does not look like a mailbox address" % (self.send_protocol, self.delivery_recipient))

        self.clamd_active         = configparser_file.getboolean(config_name, 'clamd_active', fallback=False)
        self.clamd_hostname       = configparser_file.get(       config_name, 'clamd_hostname', fallback="clamd")
        self.clamd_port           = configparser_file.getint(    config_name, 'clamd_port', fallback=3310)
        self.clamd_max_chunk_size = humanfriendly.parse_size(configparser_file.get(config_name, 'clamd_max_chunk_size', fallback="10MB"), binary=True) # MUST be < StreamMaxLength in /etc/clamav/clamd.conf

    def run(self):
        while not self.exit_imap_idle_loop:
          try:
            self.event.wait(5)
            self.mark_activity()
            self.imap_idle()
          except ImapReconnect as e:
            # Routine server-side IDLE timeout etc. -> reconnect right away, no penalty.
            logging.info("%s" % (e))
            self.event.wait(RECONNECT_DELAY)   # without this a server that keeps dropping us is a hot loop
            continue
          except ClamdUnavailable as e:
            # Not the mail server's fault: no point in tearing down a working IMAP session
            # with escalating penalty, just give the scanner a minute and refetch.
            logging.error("%s - retrying this account in %d s" % (e, CLAMD_RETRY_AFTER))
            self.in_backoff = True
            self.mark_activity()
            self.event.wait(CLAMD_RETRY_AFTER)
            self.in_backoff = False
            continue
          except Exception as e:
            logging.error("%s" % (e))
            #traceback.print_exc()

          if not self.exit_imap_idle_loop:
            self.exception_counter += 1
            retry_in = self.retry_delay()
            logging.error("restart thread in %d s (counter: %d)" % (retry_in, self.exception_counter))
            self.in_backoff = True
            self.mark_activity()
            self.event.wait(retry_in)
            self.in_backoff = False
            self.mark_activity()

    def retry_delay(self):
        # A rejected password or an expired app password is not a network hiccup: it will
        # not start working on the eleventh try, and hammering the provider is how accounts
        # get locked and IPs throttled. Hold those at a fixed slow rate.
        if self.login_rejected:
            return LOGIN_RETRY_AFTER + random.uniform(0, 60)
        capped = min(BACKOFF_STEP * self.exception_counter * self.exception_counter, BACKOFF_MAX)
        return int(capped + random.uniform(0, BACKOFF_STEP / 2))

    def mark_activity(self):
        # Called by the worker whenever it makes progress; the Watchdog decides with it
        # whether this account is still working or wedged in a blocking call.
        self.last_activity = time.monotonic()

    def imap_idle_stop(self):
        logging.info("IMAP_IDLE_STOP %s" % self.name)
        self.exit_imap_idle_loop = True
        self.event.set()

    def imap_start_connection(self):
        logging.info("Start Getmail - server: %s:%s, username: %s, ssl: %s" % (self.imap_hostname, self.imap_port, self.imap_username, self.imap_ssl))

        # timeout= is essential: imapclient's default is None, so search()/fetch()/noop()
        # can block forever on a half-dead connection. idle_check() temporarily drops the
        # read timeout itself, so the IDLE loop is not affected by IMAP_READ_TIMEOUT.
        self.imap = imapclient.IMAPClient(self.imap_hostname, port=self.imap_port, ssl=self.imap_ssl,
                                          use_uid=True,
                                          timeout=imapclient.SocketTimeout(IMAP_CONNECT_TIMEOUT, IMAP_READ_TIMEOUT))
        self.login_rejected = False
        try:
            login_status = self.imap.login(self.imap_username, self.imap_password).decode("utf-8")
        except imapclient.exceptions.LoginError as e:
            self.login_rejected = True
            self.close_connection_quietly()
            raise Exception("IMAP login rejected for %s on %s (%s) - check password / app password / 2FA" % (self.imap_username, self.imap_hostname, e))
        except Exception:
            # A handshake that failed halfway still leaves a socket behind; leaking one per
            # retry eventually exhausts the file descriptors on the host.
            self.close_connection_quietly()
            raise
        logging.info("Login - status: %s" % login_status)

        if not self.imap.has_capability('IDLE'):
            # sys.exit() here only killed THIS thread: the process stayed in signal.pause(),
            # Docker reported the container as Up and no mail flowed. Raise instead, so run()
            # logs it and retries with backoff.
            raise Exception("IMAP server %s does not offer IDLE, cannot fetch" % self.imap_hostname)

#        if self.imap_debug:
#          self.imap.debug = True
#          logging.basicConfig(level=logging.DEBUG)
#        else:
#          self.imap.debug = False
#          logging.basicConfig(level=logging.INFO)

        if not self.imap.folder_exists(self.imap_sync_folder):
          status =  self.imap.create_folder(self.imap_sync_folder)
          logging.info("imap_sync_folder (%s) create status: %s " % (self.imap_sync_folder, status))

        self.imap.select_folder(self.imap_sync_folder)

        self.exception_counter = 0


    def imap_close_connection(self):
        if self.imap != None:
          try:
            status_logout = self.imap.logout()
            #logging.info("Close IMAP connection - status_logout: %s" % (status_logout))
          except Exception as e:
            # In most reconnect paths the connection is already gone; logging this as an
            # error would bury the reason we reconnected in the first place.
            logging.debug("IMAP logout failed (connection already gone): %s" % e)

    def close_connection_quietly(self):
        # Used when login or the handshake failed: drop the socket without pretending a
        # clean logout is possible.
        try:
            if self.imap != None:
                self.imap.logout()
        except Exception:
            pass

    def imap_idle(self):
        self.imap_start_connection()
        self.create_imap_move_folder()
        logging.info("IMAP fetch mail - initial")
        self.imap_fetch_mail()
        self.last_periodic_fetch = time.monotonic()

        # Start IDLE mode
        self.imap.idle()

        logging.info("Join infinite loop and wait for new mails, cancel with Ctrl-c")
        try:
            while not self.exit_imap_idle_loop:

                # Wait for up to x seconds for an IDLE response
                # https://imapclient.readthedocs.io/en/2.1.0/advanced.html
                # Once a shutdown was asked for, wait only a moment: idle_check() is a blocking
                # read that cannot be interrupted, so with a 30 s wait this thread would still be
                # inside it when the main thread gives up joining (SHUTDOWN_TIMEOUT) and Docker's
                # stop_grace_period would cut it off before it could idle_done() and logout().
                wait_now = 1 if self.exit_imap_idle_loop else self.idle_check_timeout
                self.mark_activity()
                start_time_idle_check = time.monotonic()
                responses = self.imap.idle_check(timeout=wait_now)
                execution_time_idle_check = time.monotonic() - start_time_idle_check

                self.check_imap_idle_response(responses, execution_time_idle_check)
                if self.exit_imap_idle_loop:
                    break
        finally:
            # Every reconnect used to leak a logged-in session: an exception out of the loop
            # skipped idle_done() and logout(), and providers cap the number of concurrent
            # sessions per account, so the retries eventually stop working altogether.
            try:
                self.imap.idle_done()
            except Exception as e:
                logging.debug("idle_done during teardown: %s" % e)
            self.imap_close_connection()

    def check_imap_idle_response(self, responses, execution_time_idle_check):
        #https://tools.ietf.org/html/rfc3501#page-71

        self.renew_imap_idle_connection()

        # Safety net: periodically force a fetch even without an EXISTS notification,
        # so mail can't get stuck on the server if an IDLE notification was missed
        # or the IDLE connection went silently stale.
        if self.imap_periodic_fetch_interval > 0 and \
           (time.monotonic() - self.last_periodic_fetch) > self.imap_periodic_fetch_interval:
            self.last_periodic_fetch = time.monotonic()
            logging.debug("periodic safety fetch")
            self.imap.idle_done()
            self.imap_fetch_mail()
            self.imap.idle()
            return

        if responses == []:
            if (execution_time_idle_check < self.idle_check_timeout / 2):
              # An idle_check that returns empty immediately means the connection is gone, not
              # that the server had nothing to tell us. ImapReconnect: no penalty counter, but
              # run() still pauses RECONNECT_DELAY so this cannot become a hot loop.
              raise ImapReconnect('idle_check responded too quickly, something is wrong with the IMAP Idle connection (execution_time_idle_check: %s' % execution_time_idle_check)
            else:
              # default action, when everything is ok
              return
        elif responses == None:
            return
        elif responses == [(b'OK', b'Still here')]:
            return
        elif responses == [(b'BYE', b'timeout')]:
            raise ImapReconnect('IMAP IDLE timeout (server closed the connection), reconnecting')

        logging.debug("IMAP IDLE response: %s " % responses)
        for item in responses:
            if len(item) == 2:
              if item[1] == b'EXISTS':
                self.imap.idle_done()
                self.imap_fetch_mail()
                self.imap.idle()


    def renew_imap_idle_connection(self):
        # https://tools.ietf.org/html/rfc2177
        # Because of that, clients using IDLE are advised to terminate the IDLE and
        # re-issue it at least every 29 minutes to avoid being logged off.
        # but 13 minutes are a sweet spot
        max_idle_time = 13*60

        if time.monotonic() - self.last_renew_imap_idle_connection > max_idle_time:
            self.last_renew_imap_idle_connection = time.monotonic()
            logging.debug("renew imap idle session")
            self.imap.idle_done()
            self.imap.idle()
            self.check_imap_idle_response_counter_between_renew = 0

    def clamd_scan_message(self, email_message):
        """Scan one message over clamd's INSTREAM protocol.

        Returns (virus_found, clamd_reply). Raises ClamdUnavailable when clamd cannot be
        reached or the stream breaks: the caller must then neither deliver nor delete the
        message. The old code returned False from inside the per-message loop, which
        silently aborted the whole fetch round - with clamd down nothing was delivered at
        all, and the IDLE loop carried on as if nothing had happened.
        """
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # Without a timeout a clamd that accepts the connection but never answers hangs
            # this account thread forever; the watchdog would blame the IMAP connection.
            s.settimeout(CLAMD_TIMEOUT)
            try:
                s.connect((self.clamd_hostname, self.clamd_port))
            except socket.gaierror as e:
                # A name that does not resolve is a configuration mistake, not a dead scanner, and the
                # two common hostnames differ: mailcow's service is clamd-mailcow, the optional
                # standalone service in docker-compose.yml is clamd.
                raise ClamdUnavailable("clamd %s:%s does not resolve (%s) - in the mailcow network the ClamAV service is clamd-mailcow, the optional standalone one in docker-compose.yml is clamd" % (self.clamd_hostname, self.clamd_port, e))
            except OSError as e:
                raise ClamdUnavailable("clamd %s:%s not reachable (%s: %s)" % (self.clamd_hostname, self.clamd_port, type(e).__name__, e))
            try:
                email_bytes = email_message.as_bytes()
                #Send start frame
                s.send(b'nINSTREAM\n')
                # Calculate total length
                total_length = len(email_bytes)
                # Loop through each chunk and send with its length
                for i in range(0, total_length, self.clamd_max_chunk_size):
                  chunk = email_bytes[i:i+self.clamd_max_chunk_size]
                  chunk_length = struct.pack(b'!L', len(chunk))
                  s.send(chunk_length + chunk)
                #Send end frame
                s.send(struct.pack(b'!L', 0))
                #Get result
                result = s.recv(4096).decode("utf-8").strip()
            except (socket.error, BrokenPipeError) as e:
                raise ClamdUnavailable("sending message to clamd failed (%s: %s)" % (type(e).__name__, e))
        virus_found = ("FOUND" in result)
        return virus_found, result

    def imap_fetch_mail(self):
        #check if connection is still active
        try:
            self.imap.noop()
        except Exception:
            raise ImapReconnect("IMAP connection lost during search")

        #https://github.com/mjs/imapclient/blob/011748fd687c43636a8ef2c3acb9fa85782b91bc/examples/email_parsing.py
        messages = self.imap.search(criteria=u'ALL')
        #https://stackoverflow.com/questions/75444763/python-imaplib-fetching-icloud-mail-rfc822-not-working
        parts = 'RFC822'
        if self.imap_hostname == 'imap.mail.me.com':
          parts = 'BODY[]'

        #for uid, message_data in self.imap.fetch(messages, 'RFC822').items():
        #  email_message = email.message_from_bytes(message_data[b'RFC822'])

        transient_failures = 0
        for uid, message_data in self.imap.fetch(messages, parts).items():
          self.mark_activity()
          delivered = False
          if uid in self.rejected_uids:
            # Already answered permanently by the receiving side. Logged once when it
            # happened; say nothing here or one rejected message becomes a log loop.
            continue
          email_message = email.message_from_bytes(message_data[bytes(parts, "utf-8")])
          #logging.info("%s,%s,%s" % (uid, email_message.get('From'), email_message.get('Subject')) )

          # Scan the attachments for viruses
          virus_found = False
          if self.clamd_active:
            virus_found, clamd_result = self.clamd_scan_message(email_message)
            if "OK" not in clamd_result and not virus_found:
                logging.error("%s,%s,%s, %s" % (uid, email_message.get('From'), email_message.get('Subject'), clamd_result) + " |Error ClamAV." )
                raise ClamdUnavailable("clamd answered %r instead of OK/FOUND" % clamd_result)
            if virus_found:
                logging.info("%s,%s,%s, %s" % (uid, email_message.get('From'), email_message.get('Subject'), clamd_result) + " |Email infected with virus, not sending." )

          # Send mail if ok
          if virus_found:
            self.imap_delete_mail(uid)
            delivered = True
          else:
            result = self.deliver_mail(email_message)
            if result.ok:
              if self.imap_move_enable:
                self.imap_move_mail(uid)
              else:
                self.imap_delete_mail(uid)
              delivered = True
            elif result.status == 'permanent':
              # Decided 2026-12-03: leave the message where it is and log the issue. Not
              # moved to imap_move_folder, not deleted - the operator fixes the cause at
              # the source (unknown mailbox, full mailbox, blocked sender) and the message
              # is picked up after a config reload or container restart.
              self.rejected_uids.add(uid)
              if len(self.rejected_uids) > REJECTED_UIDS_MAX:
                self.rejected_uids.discard(min(self.rejected_uids))
              logging.error("%s,%s,%s |%s delivery permanently rejected, message left on "
                            "the source server and not retried: %s" %
                            (uid, email_message.get('From'), email_message.get('Subject'),
                             self.send_protocol.upper(), result.detail))
              delivered = True
            else:
              # Transient: the message stays on the source and the round is retried, so log
              # the reason once per round - a relay that is down must be diagnosable.
              logging.warning("%s,%s,%s |%s delivery failed, will retry: %s" %
                              (uid, email_message.get('From'), email_message.get('Subject'),
                               self.send_protocol.upper(), result.detail))
              transient_failures += 1

        if transient_failures:
            # The failed messages are still on the source server, so retrying the round is
            # safe - but say so loudly instead of returning False and idling on.
            raise DownstreamUnavailable("%d message(s) could not be delivered to %s" %
                                        (transient_failures, self.send_protocol))

    def imap_delete_mail(self, uid):
        self.imap.delete_messages([uid])
        self.imap.expunge()
        logging.info('IMAP delete: delete email (uid: %s)' % str(uid) )

    def create_imap_move_folder(self):
        if self.imap_move_enable:
          if self.imap.folder_exists(self.imap_move_folder):
            logging.info("imap_move_folder (%s) already exists, nothing to do." % (self.imap_move_folder))
          else:
            status =  self.imap.create_folder(self.imap_move_folder)
            logging.info("imap_move_folder (%s) create status: %s " % (self.imap_move_folder, status))


    def imap_move_mail(self, uid):
        self.imap.move(uid, self.imap_move_folder)
        logging.info('IMAP move: move email to imap_move_folder (%s)' % (self.imap_move_folder) )

    def deliver_mail(self, email_message):
        # select deliver protocol
        if self.send_protocol == "lmtp":
          return self.lmtp_deliver_mail(email_message)
        elif self.send_protocol == "smtp":
          return self.smtp_deliver_mail(email_message)
        logging.error("Email deliver (Exception - send_message; no protocol selected)")
        return DeliveryResult('transient', 'no send_protocol selected')

    def lmtp_deliver_mail(self, email_message):
        logging.info("LMTP deliver: start -- LMTP host: %s:%s" % (self.lmtp_hostname, self.lmtp_port))
        try:
          try:
            lmtp = smtplib.LMTP(self.lmtp_hostname, self.lmtp_port, timeout=DELIVERY_TIMEOUT)
          except (ConnectionRefusedError, socket.gaierror, OSError) as e:
            # socket.timeout is an OSError since 3.10: Dovecot accepted us but stayed silent.
            # None of these is a verdict about the message, so all of them are retryable.
            logging.error("LMTP deliver (%s): %s" % (type(e).__name__, e))
            return DeliveryResult('transient', "%s: %s" % (type(e).__name__, e))

          if self.lmtp_debug:
            lmtp.set_debuglevel(1)

          email_message['X-getmail-retrieved-from-mailbox-user'] = self.imap_username
          email_message['X-getmail-retrieved-from-mailbox-folder'] = self.imap_sync_folder

          envelope_from = sanitize_envelope_from(email_message, self.lmtp_recipient)

          try:
            lmtp.send_message(email_message, from_addr=envelope_from, to_addrs=self.lmtp_recipient)
          except Exception as e:
            permanent, detail = classify_delivery_error(e)
            logging.error("LMTP deliver (%s): %s" % (
                'permanently rejected' if permanent else 'send_message', detail))
            if not permanent:
                traceback.print_exc()
            return DeliveryResult('permanent' if permanent else 'transient', detail)
          finally:
            try:
                lmtp.quit()
            except Exception:
                pass    # the connection is usually what failed; do not mask the real error

          try:
            email_from_decoded    = email.header.make_header(email.header.decode_header(email_message.get('From')))
            email_subject_decoded = email.header.make_header(email.header.decode_header(email_message.get('Subject')))
            #logging.info(u'LMTP deliver: new eMail from: [%s], subject: [%s] ----> LMTP recipient: %s' % (email_from_decoded, email_subject_decoded, self.lmtp_recipient))
            logging.info(u'LMTP deliver: new eMail from: [%s], subject: [%s]' % (email_from_decoded, email_subject_decoded))
          except Exception as e:
            logging.error("LMTP deliver (Exception - decode error): %s" % (e))
            #logging.info(u'LMTP deliver: new eMail ----> LMTP recipient: %s' % (self.lmtp_recipient))
            logging.info(u'LMTP deliver: new eMail')
          return DeliveryResult('ok')

        except Exception as e:
          logging.error("LMTP deliver (Exception): %s" % (e))
          logging.error(traceback.format_exc())
          return DeliveryResult('transient', "%s: %s" % (type(e).__name__, e))

    def smtp_connect(self):
        """Open and greet the SMTP relay. Returns (smtp, tls_ok) or (None, False)."""
        smtp = smtplib.SMTP(self.smtp_hostname, self.smtp_port, timeout=DELIVERY_TIMEOUT)
        if self.smtp_debug:
            smtp.set_debuglevel(1)
        smtp.ehlo()
        # Opportunistic STARTTLS. It used to be unconditional, which broke every delivery
        # against a relay that does not advertise it (smtplib raises SMTPException) and
        # against one that advertises it but cannot complete the handshake.
        # No certificate verification on purpose: this is an internal hop on the mailcow
        # network and mailcow's internal certificate is self-signed, so verifying it would
        # fail on every renewal. Encrypting the hop and trusting the cert are separate
        # questions; only the first is answered here.
        tls_ok = False
        if smtp.has_extn('starttls'):
            try:
                smtp.starttls()
                smtp.ehlo()
                tls_ok = True
            except smtplib.SMTPException as e:
                # The relay refused the STARTTLS command itself (502 etc.). The connection
                # is still perfectly usable in plaintext, so keep it and say nothing loud:
                # this is mailcow's own posture for a client inside mynetworks.
                logging.info("SMTP deliver: relay refused STARTTLS (%s), continuing without TLS" % (e))
            except (ssl.SSLError, OSError) as e:
                # A broken handshake (ssl.SSLError is an OSError: WRONG_VERSION_NUMBER,
                # alerts, connection dropped mid-handshake). The socket may be half-wrapped
                # or gone, so the caller reconnects rather than talking plaintext into it.
                logging.warning("SMTP deliver: STARTTLS failed (%s), reconnecting in "
                                "plaintext for this internal hop" % (e))
                try:
                    smtp.close()
                except Exception:
                    pass
                return None, False
        return smtp, tls_ok

    def smtp_deliver_mail(self, email_message):
        logging.info( "SMTP deliver: start -- SMTP host: %s:%s" % (self.smtp_hostname, self.smtp_port))
        try:

          try:
            # A failed STARTTLS can leave the socket unusable, so retry once with a fresh
            # plaintext connection; only if that second attempt also fails do we give up.
            for attempt in (1, 2):
                smtp, tls_ok = self.smtp_connect()
                if smtp is not None:
                    break
                logging.info("SMTP deliver: reconnecting after the failed TLS attempt")
            if smtp is None:
                return DeliveryResult('transient', 'STARTTLS failed twice, no usable connection')

          except (ConnectionRefusedError, socket.gaierror, OSError) as e:
            logging.error("SMTP deliver (%s): %s" % (type(e).__name__, e))
            return DeliveryResult('transient', "%s: %s" % (type(e).__name__, e))
          except smtplib.SMTPException as e:
            # EHLO rejected, or the second connect failed too
            logging.error("SMTP deliver (%s): %s" % (type(e).__name__, e))
            return DeliveryResult('transient', "%s: %s" % (type(e).__name__, e))

          if not tls_ok:
            logging.warning("SMTP deliver: delivering to %s:%s without TLS" %
                            (self.smtp_hostname, self.smtp_port))

          email_message['X-getmail-retrieved-from-mailbox-user'] = self.imap_username
          email_message['X-getmail-retrieved-from-mailbox-folder'] = self.imap_sync_folder

          envelope_from = sanitize_envelope_from(email_message, self.smtp_recipient)

          try:
            #https://docs.python.org/3/library/smtplib.html#smtplib.SMTP.send_message
            smtp.send_message(email_message, from_addr=envelope_from, to_addrs=self.smtp_recipient)
          except Exception as e:
            permanent, detail = classify_delivery_error(e)
            logging.error("SMTP deliver (%s): %s" % (
                'permanently rejected' if permanent else 'send_message', detail))
            if not permanent:
                traceback.print_exc()
            return DeliveryResult('permanent' if permanent else 'transient', detail)
          finally:
            try:
                smtp.quit()
            except Exception:
                pass

          try:
            email_from_decoded    = email.header.make_header(email.header.decode_header(email_message.get('From')))
            email_subject_decoded = email.header.make_header(email.header.decode_header(email_message.get('Subject')))
            #logging.info(u'SMTP deliver: new eMail from: [%s], subject: [%s] ----> SMTP recipient: %s' % (email_from_decoded, email_subject_decoded, self.smtp_recipient))
            logging.info(u'SMTP deliver: new eMail from: [%s], subject: [%s]' % (email_from_decoded, email_subject_decoded))
          except Exception as e:
            logging.error("SMTP deliver (Exception - decode error): %s" % (e))
            #logging.info(u'SMTP deliver: new eMail ----> SMTP recipient: %s' % (self.smtp_recipient))
            logging.info(u'SMTP deliver: new eMail')

          return DeliveryResult('ok')

        except Exception as e:
          logging.error("SMTP deliver (Exception): %s" % (e))
          logging.error(traceback.format_exc())
          return DeliveryResult('transient', "%s: %s" % (type(e).__name__, e))

########################################################################################################################
########################################################################################################################
########################################################################################################################


class Watchdog(threading.Thread):
    # Liveness reporter only: it never touches an IMAP connection. It refreshes
    # HEARTBEAT_PATH while every Getmail thread looks healthy, and stays quiet
    # about the file otherwise so the container healthcheck can see the problem.

    def __init__(self, connections, broken_accounts=None):
        threading.Thread.__init__(self)
        self.name = "Thread-watchdog"
        self.connections = connections
        self.broken_accounts = broken_accounts if broken_accounts is not None else {}
        self.event = threading.Event()
        self.exit_watchdog_loop = False
        self.unhealthy_for = 0
        self.problems_reported = False

    def run(self):
        while not self.exit_watchdog_loop:
            problems, restartable = self.check()

            if problems:
                self.unhealthy_for += WATCHDOG_INTERVAL
                # shout once, then every 5 minutes, instead of every 30 seconds
                if not self.problems_reported or self.unhealthy_for % 300 == 0:
                    logging.error("UNHEALTHY for %d s: %s" % (self.unhealthy_for, "; ".join(problems)))
                    self.problems_reported = True
                if EXIT_ON_UNHEALTHY and restartable and self.unhealthy_for >= EXIT_ON_UNHEALTHY:
                    # SIGTERM, not a hard exit: the main thread then runs its shutdown
                    # path, and stop_grace_period covers the case where a hung thread
                    # makes the join() wait out the clock.
                    logging.error("unhealthy for %d s - sending SIGTERM so the restart policy can help" % self.unhealthy_for)
                    os.kill(os.getpid(), signal.SIGTERM)
                    self.unhealthy_for = 0
            else:
                if self.problems_reported:
                    logging.info("healthy again")
                self.unhealthy_for = 0
                self.problems_reported = False
                self.write_heartbeat()

            self.event.wait(WATCHDOG_INTERVAL)

    def check(self):
        # Returns (problems, restartable). "problems" is everything wrong, and any of it makes
        # the container unhealthy. "restartable" is the subset a restart could plausibly fix:
        # a bad config section never is, so restarting on that would only crash-loop.
        now = time.monotonic()
        problems = list(self.broken_accounts.values())
        restartable = False
        # list(): a config reload adds and removes entries from this dict concurrently.
        for config_name, getmail in list(self.connections.items()):
            if not getmail.is_alive():
                problems.append("%s: thread is dead" % config_name)
                restartable = True
            elif getmail.in_backoff:
                continue    # deliberately waiting before a retry, not stuck
            elif now - getmail.last_activity > THREAD_STALE_AFTER:
                problems.append("%s: no progress for %d s (stuck connection?)" % (config_name, now - getmail.last_activity))
                restartable = True
        if not self.connections:
            # Nothing running is not "healthy": the heartbeat would keep being refreshed and
            # the container would look fine while delivering nothing.
            problems.append("no account thread is running (settings.ini has no usable section?)")
        return problems, restartable

    def write_heartbeat(self):
        try:
            with open(HEARTBEAT_PATH, 'w') as heartbeat_file:
                heartbeat_file.write(datetime.datetime.now().isoformat(timespec='seconds') + "\n")
        except OSError as e:
            logging.error("heartbeat %s: %s" % (HEARTBEAT_PATH, e))

    def stop(self):
        self.exit_watchdog_loop = True
        self.event.set()


class AccountRegistry:
    # Owns the running account threads and keeps them in step with settings.ini. The two
    # dicts the Watchdog was handed are mutated in place, so a reload never has to touch the
    # Watchdog: a section that disappears stops its thread and drops out of "connections",
    # a section that appears is started and added.

    def __init__(self):
        self.connections = {}      # config_name -> Getmail thread
        self.broken_accounts = {}  # config_name -> reason; unhealthy, but a restart cannot fix it
        self.settings = {}         # config_name -> effective values, the fingerprint of what runs
        self.applied_stamp = None  # sha256 of the settings.ini content currently applied

    def wanted_settings(self, configparser_file):
        # dict(section) already contains everything inherited from [DEFAULT], which is what
        # Getmail.__init__ reads. So the fingerprint changes exactly when a value an account
        # uses changes, and not when a comment or the key order changes.
        return {config_name: dict(configparser_file[config_name]) for config_name in configparser_file.sections()}

    def apply(self, configparser_file):
        """Start what is new, stop what is gone, reconnect what changed. Returns a summary, or
        None when the change was refused or there was nothing to do."""
        wanted = self.wanted_settings(configparser_file)
        if not wanted:
            # A regenerated file that lost every section (half-written, or a WHERE clause that
            # matched nothing) must not stop working accounts. Refuse the change instead.
            logging.error("settings.ini has no account section at all - keeping the %d running account(s) as they are" % len(self.connections))
            return None

        added     = [n for n in wanted if n not in self.settings]
        gone      = [n for n in self.settings if n not in wanted]
        # "not in self.broken_accounts" keeps the two lists disjoint: a broken section whose
        # settings changed belongs to "repaired", and starting it twice would leave two threads
        # fetching the same account.
        changed   = [n for n in wanted if n in self.settings and n not in self.broken_accounts and wanted[n] != self.settings[n]]
        repaired  = [n for n in self.broken_accounts if n in wanted and wanted[n] != self.settings.get(n)]
        forgotten = [n for n in self.broken_accounts if n not in wanted]

        if not (added or gone or changed or repaired or forgotten):
            return None

        for config_name in gone:
            self.stop_account(config_name, "section removed from settings.ini")
        for config_name in changed:
            # A changed password, host or folder needs a fresh connection; there is no way to
            # re-login in place without racing the thread that owns the socket.
            self.stop_account(config_name, "settings changed")
        for config_name in forgotten:
            del self.broken_accounts[config_name]

        for config_name in added + changed + repaired:
            # A stopped-but-wedged thread may still be alive here. It cannot deliver twice:
            # its exit_imap_idle_loop is set, so it never starts another fetch round.
            self.start_account(configparser_file, config_name)

        # Broken sections are remembered by fingerprint as well, so an unchanged typo is not
        # retried (and logged) every 30 seconds.
        self.settings = wanted
        return "%d started, %d reconnected, %d removed, %d running, %d broken" % (
            len(added) + len(repaired), len(changed), len(gone), len(self.connections), len(self.broken_accounts))

    def start_account(self, configparser_file, config_name):
        try:
            # The config keys are read here, in the calling thread. A section missing
            # imap_hostname or imap_password (or a bad clamd_max_chunk_size) must not take the
            # other accounts down with it - restart: always turns one typo into a crash loop.
            getmail = Getmail(configparser_file, config_name)
        except Exception as e:
            self.broken_accounts[config_name] = "%s: account not started, unusable config section (%s: %s)" % (config_name, type(e).__name__, e)
            logging.error(self.broken_accounts[config_name])
            return False
        self.broken_accounts.pop(config_name, None)
        self.connections[config_name] = getmail
        getmail.daemon = True   # a thread wedged in a blocking read must never keep the process alive
        getmail.start()
        return True

    def stop_account(self, config_name, reason):
        getmail = self.connections.pop(config_name, None)
        if getmail is None:
            return
        logging.info("%s: stopping account thread (%s)" % (config_name, reason))
        getmail.imap_idle_stop()   # sets the flag and wakes any backoff wait
        # The thread leaves run() after the message it is in the middle of delivering, so
        # nothing is lost and nothing is delivered twice. Joining here would block the reload
        # loop for SHUTDOWN_TIMEOUT per account, so a short-lived thread does it instead.
        threading.Thread(target=self.join_stopped, args=(config_name, getmail), daemon=True).start()

    def join_stopped(self, config_name, getmail):
        getmail.join(timeout=SHUTDOWN_TIMEOUT)
        if getmail.is_alive():
            logging.error("%s: account thread still running %d s after being stopped, abandoning it (daemon thread, dies with the process)" % (config_name, SHUTDOWN_TIMEOUT))


def read_config():
    """Read the config file once and return (parser, sha256 of its bytes), or (None, None).

    The bytes are read a single time and parsed from that buffer, so the hash describes
    exactly what was parsed: no window where the file is replaced between hashing and parse.
    """
    try:
        with open(CONFIG_PATH, 'rb') as config_file:
            raw = config_file.read()
    except OSError as e:
        logging.error("cannot read %s: %s" % (CONFIG_PATH, e))
        return None, None
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as e:
        logging.error("%s is not valid utf-8: %s" % (CONFIG_PATH, e))
        return None, None
    configparser_file = configparser.ConfigParser(interpolation=None)
    try:
        configparser_file.read_string(text)
    except configparser.Error as e:
        logging.error("%s could not be parsed (%s: %s)" % (CONFIG_PATH, type(e).__name__, e))
        return None, None
    return configparser_file, hashlib.sha256(raw).hexdigest()


def read_config_stable(configparser_file, stamp):
    """Re-read until the content stops moving; (None, None) if it never settles.

    generate_config.sh writes a temp file and mv-s it, which is atomic, so a reader sees
    either the old file or the new one. A host that still regenerates with '>' truncation can
    leave a half-written file for a moment, and acting on that would stop accounts whose
    sections simply had not been written yet.
    """
    for _ in range(3):
        time.sleep(CONFIG_SETTLE_WAIT)
        next_parser, next_stamp = read_config()
        if next_parser is None:
            return None, None
        if next_stamp == stamp:
            return next_parser, next_stamp
        configparser_file, stamp = next_parser, next_stamp
    logging.error("%s is still being written after 3 re-reads, trying again next round" % CONFIG_PATH)
    return None, None


def reload_config(registry):
    """Apply the config file if its content changed. A bad read never disturbs running accounts."""
    configparser_file, stamp = read_config()
    if configparser_file is None:
        logging.error("config reload failed, keeping the accounts as they are")
        return
    if stamp == registry.applied_stamp:
        return
    configparser_file, stamp = read_config_stable(configparser_file, stamp)
    if configparser_file is None:
        return
    summary = registry.apply(configparser_file)
    if summary is None:
        return
    registry.applied_stamp = stamp
    logging.info("config reload: %s" % summary)


def config_reload_handler(reload_requested):
    def handler(signum, frame):
        if not CONFIG_AUTOUPDATE:
            # Installed on purpose: SIGHUP's default action is to terminate the process, so
            # without a handler 'docker kill --signal=HUP getmail' would kill a container that
            # only meant to reload its config.
            logging.warning("SIGHUP ignored: config autoupdate is off (set CONFIG_AUTOUPDATE=true to follow %s at runtime), restart the container to reread it" % CONFIG_PATH)
            return
        logging.info("SIGHUP: rereading %s" % CONFIG_PATH)
        reload_requested.set()
    return handler


def read_build_version():
    """Return the build stamp baked into the image, or None if there is none."""
    version = os.environ.get('GETMAIL_BUILD', '')
    if not version:
        try:
            with open(BUILDINFO_PATH, 'r') as buildinfo:
                version = buildinfo.read().strip()
        except OSError:
            return None
    return version or None


def start_getmail():

  configparser_file, stamp = read_config()
  if configparser_file is None:
    # No config, nothing to fetch and nothing to watch. Exit with a clear message instead of
    # an AttributeError on .sections() further down.
    logging.error("no usable settings.ini, exiting")
    sys.exit(1)

  if CONFIG_AUTOUPDATE:
    logging.info("use config file: %s (rechecked every %s s, SIGHUP reloads immediately)" % (CONFIG_PATH, CONFIG_RELOAD_INTERVAL))
  else:
    logging.info("use config file: %s (config autoupdate is off - CONFIG_AUTOUPDATE=true rereads it at runtime)" % CONFIG_PATH)

  registry = AccountRegistry()
  registry.apply(configparser_file)
  registry.applied_stamp = stamp

  if not registry.connections:
    logging.error("no account in settings.ini could be started, exiting")
    sys.exit(1)

  watchdog = Watchdog(registry.connections, registry.broken_accounts)
  watchdog.daemon = True
  watchdog.start()

  # SIGHUP reloads on demand ('docker kill --signal=HUP getmail'); the interval covers the
  # usual case, where a cronjob regenerates the file and nobody sends a signal. With
  # CONFIG_AUTOUPDATE off neither of them reloads: the file is read once, as it always was.
  reload_requested = threading.Event()
  signal.signal(signal.SIGHUP, config_reload_handler(reload_requested))

  try:
    exit_program = False
    while not exit_program:
      try:
        if CONFIG_AUTOUPDATE and CONFIG_RELOAD_INTERVAL > 0:
          reload_requested.wait(CONFIG_RELOAD_INTERVAL)
        else:
          reload_requested.wait()
        reload_requested.clear()
        if not exit_program and CONFIG_AUTOUPDATE:
          reload_config(registry)
      except KeyboardInterrupt:
        exit_program = True
      except Exception as e:
        logging.error("%s" % (e))
        traceback.print_exc()
  finally:
    watchdog.stop()   # stop refreshing /tmp/heartbeat the moment we begin shutting down
    logging.info("START: shutdown all IMAP connections")
    for config_name, getmail in list(registry.connections.items()):
      getmail.imap_idle_stop()
    for config_name, getmail in list(registry.connections.items()):
      # Bounded join: without a timeout a thread stuck in a blocking socket read hangs here,
      # and Python would wait for that non-daemon thread again at interpreter exit - the
      # container would never exit on its own and only Docker's SIGKILL would end it.
      getmail.join(timeout=SHUTDOWN_TIMEOUT)
      if getmail.is_alive():
        logging.error("%s: still running after %d s, abandoning it (daemon thread, dies with the process)" % (config_name, SHUTDOWN_TIMEOUT))
    logging.info("END: shutdown all IMAP connections")

def exit_gracefully(signum, frame):
    logging.info("Caught signal %d" % signum)
    raise KeyboardInterrupt

if __name__ == "__main__":
    signal.signal(signal.SIGINT,  exit_gracefully)
    signal.signal(signal.SIGTERM, exit_gracefully)

    logging.basicConfig(
      format='%(asctime)s - %(threadName)s - %(levelname)s: %(message)s',
      level=logging.INFO
    )

    version = read_build_version()
    if version and version != 'unknown':
        logging.info("getmail-imap2lmtp build: %s" % version)
    else:
        logging.info("getmail-imap2lmtp build: no stamp (build with --build-arg GETMAIL_BUILD=... to get one)")

    start_getmail()
