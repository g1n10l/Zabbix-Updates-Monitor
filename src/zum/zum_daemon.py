"""zum.service: the background process (zum daemon) that schedules the checks.

systemctl status zum   shows whether it runs and its latest log lines (journal)
systemctl stop|start   stops / starts the checks
systemctl disable|enable  turns the start at boot off / on
"""
import signal
import subprocess
import sys
import time

import zum_common as common

TICK = 5                  # seconds between two looks at the clock, config and package database
BOOT_DELAY = 60           # refresh the state one minute after the service starts
RESEND_TIME = 600         # a state that could not be sent is sent again at every tick for this long
PACKAGE_DELAY = 10        # and once packages have not changed for 10 s (e.g. after apt autoremove)
UPGRADE_FIRST_DELAY = 300  # first auto update look a few minutes after the start


def log(*args):
    print(*args, flush=True)


def mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def package_databases():
    try:
        kind = common.package_kind()
    except common.ZumError:
        return []
    return list(common.PACKAGE_DB[kind])


def describe(config):
    if config['communication'] == 'trap':
        target = 'trap -> %s:%s as "%s"' % (config['server'] or '(no IP: zum set ip ...)', config['port'],
                                             config['hostname'])
    else:
        target = 'zabbix-agent (key zum.raw, port %s)' % config['port']
    return '%s, interval %s, auto update %s' % (target, config['interval'],
                                                'on' if config['auto_upgrade'] == 'yes' else 'off')


class Scheduler:
    """Decides what to do at each tick; the actions are injected so that tests can run it."""

    def __init__(self, check, upgrade, now=None, load=None, state=None, databases=None, resend=None):
        self.check, self.upgrade = check, upgrade  # check() returns False when the state was not sent
        self.resend = resend or (lambda: True)
        self.resend_until = None
        self.load = load or (lambda: common.effective(common.load_config()))
        self.state = state or (lambda: common.read_json(common.STATE, {}) or {})
        self.databases = databases or (lambda: {str(p): mtime(p) for p in package_databases()})
        now = time.time() if now is None else now
        self.config = self.load()
        self.config_stamp = mtime(common.CONFIG)
        self.packages = self.databases()
        # The state is lost at a reboot: report at once, so that "Reboot required" closes
        # without waiting for the full check.
        self.quick_at = now + BOOT_DELAY if self.state().get('checked_at') else now
        self.full_at = self.next_full(now)
        self.upgrade_at = now + UPGRADE_FIRST_DELAY + common.host_spread(600, 'upgrade')

    def next_full(self, now):
        """The next full check: one interval after the last successful one."""
        checked = self.state().get('checked_at') or 0
        if not checked:  # never checked (or the state was lost): soon
            return now + BOOT_DELAY
        due = checked + common.interval_seconds(self.config['interval'])
        return max(due, now + BOOT_DELAY)

    def run(self, refresh, now):
        self.resend_until = now + RESEND_TIME if self.check(refresh) is False else None

    def tick(self, now):
        ran = False
        stamp = mtime(common.CONFIG)
        if stamp != self.config_stamp:
            self.config_stamp = stamp
            old, self.config = self.config, self.load()
            if old != self.config:
                log('Configuration changed: ' + describe(self.config))
                self.full_at = self.next_full(now)
                if old['interval'] != self.config['interval']:
                    log('Next check: ' + common.stamp(self.full_at))
        packages = self.databases()
        if packages != self.packages:
            self.packages = packages
            self.quick_at = now + PACKAGE_DELAY
            log('Packages changed: refreshing the state in %d s.' % PACKAGE_DELAY)
        if now >= self.full_at:
            self.quick_at, ran = None, True
            self.run(True, now)
            self.full_at = now + common.interval_seconds(self.config['interval'])
            log('Next check: ' + common.stamp(self.full_at))
        elif self.quick_at is not None and now >= self.quick_at:
            self.quick_at, ran = None, True
            self.run(False, now)
        if self.resend_until is not None and not ran:
            if self.resend():
                self.resend_until = None
            elif now >= self.resend_until:
                self.resend_until = None
                log('Send to Zabbix: giving up until the next check.')
        if self.config['auto_upgrade'] == 'yes' and now >= self.upgrade_at:
            self.upgrade_at = now + common.AUTO_UPGRADE_HOURS * 3600
            self.upgrade()
        elif self.config['auto_upgrade'] != 'yes' and now >= self.upgrade_at:
            self.upgrade_at = now + common.AUTO_UPGRADE_HOURS * 3600


def run_check(refresh):
    """Check and send; False when the state could not be sent (the scheduler sends it again)."""
    import zum_check
    import zum_sender
    kind = 'Check' if refresh else 'Refresh'
    try:
        state = zum_check.run(refresh=refresh)
    except Exception as exc:  # the service must keep running
        log('%s FAILED: %s' % (kind, exc))
        return
    if state['valid']:
        reboot = {0: 'no', 1: 'YES (%s)' % state.get('reboot_reason', ''), 2: 'unknown'}[state['reboot_required']]
        log('%s OK: regular %d, security %d, kernel %d, to remove: packages %d, old kernels %d, reboot required %s'
            % (kind, state['regular'], state['security'], state['kernel'], state['autoremove'],
               state['old_kernels'], reboot))
    else:
        log('%s FAILED: %s' % (kind, state['error']))
    ok, message = zum_sender.publish(state)
    if ok is True:
        log('Sent to Zabbix: ' + message)
    elif ok is False:
        log('Send to Zabbix FAILED: %s (trying again every %d s)' % (message, TICK))
    return ok


def resend():
    """Send the last state again; True when there is nothing more to send."""
    import zum_sender
    ok, message = zum_sender.publish()
    if ok:
        log('Sent to Zabbix: ' + message)
    return ok is not False


def run_upgrade():
    """Run zum upgrade outside this service: installing the package restarts zum.service."""
    try:
        import zum_upgrade
        latest, newer = zum_upgrade.newer_available()
    except Exception as exc:
        log('Auto update: cannot check GitHub: %s' % exc)
        return
    if not newer:
        log('Auto update: zum %s is the latest version.' % common.VERSION)
        return
    unit = 'zum-upgrade-%d' % int(time.time())
    result = subprocess.run(['systemd-run', '--quiet', '--collect', '--unit=' + unit, common.CLI, 'upgrade', '--cron'],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    if result.returncode == 0:
        log('Auto update: installing zum %s (journalctl -u %s).' % (latest, unit))
    else:
        log('Auto update FAILED to start: ' + result.stdout.strip())


def main():
    stopping = []
    signal.signal(signal.SIGTERM, lambda *a: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *a: stopping.append(1))
    common.RUN.mkdir(mode=0o755, parents=True, exist_ok=True)
    scheduler = Scheduler(run_check, run_upgrade, resend=resend)
    log('%s (zum) %s started: %s' % (common.NAME, common.VERSION, describe(scheduler.config)))
    log('Next check: ' + common.stamp(scheduler.full_at))
    while not stopping:
        try:
            scheduler.tick(time.time())
        except Exception as exc:
            log('Error: %s' % exc)
        for _ in range(TICK):
            if stopping:
                break
            time.sleep(1)
    log('Stopped: no checks until "systemctl start zum".')
    return 0


if __name__ == '__main__':
    sys.exit(main())
