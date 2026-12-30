#!/usr/bin/env python3
"""Unit tests for zum. Run: python3 tests/test_zum.py"""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(tempfile.mkdtemp(prefix='zum-test-'))
os.environ.update(ZUM_ETC=str(WORK / 'etc'), ZUM_RUN=str(WORK / 'run'), ZUM_VAR=str(WORK / 'var'),
                  ZUM_HOSTNAME_FILE=str(WORK / 'hostname'), ZUM_ZABBIX_ETC=str(WORK / 'zabbix'))
(WORK / 'hostname').write_text('host-from-file\n')
sys.path.insert(0, str(ROOT / 'src' / 'zum'))

import zum_agent  # noqa: E402
import zum_check  # noqa: E402
# Checks in tests never ask GitHub; Check.test_github_version tests the real function.
REAL_GITHUB_VERSION = zum_check.github_version
zum_check.github_version = lambda previous: previous.get('github_version', '')
import zum_daemon  # noqa: E402
import zum_cli  # noqa: E402
import zum_common as common  # noqa: E402
import zum_sender  # noqa: E402
import zum_tui  # noqa: E402
import zum_upgrade  # noqa: E402
import zum_repo  # noqa: E402


def reset():
    import shutil
    for name in ('etc', 'run', 'var', 'cron.d', 'zabbix'):
        shutil.rmtree(WORK / name, ignore_errors=True)


class FakeTrapper:
    """Minimal Zabbix server trapper: answers processed/failed."""

    def __init__(self, accept=True):
        self.accept, self.received = accept, []
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        conn, _ = self.sock.accept()
        with conn:
            head = conn.recv(13)
            length = struct.unpack('<I', head[5:9])[0]
            data = b''
            while len(data) < length:
                data += conn.recv(length - len(data))
            self.received.append(json.loads(data))
            info = 'processed: 1; failed: 0; total: 1' if self.accept else 'processed: 0; failed: 1; total: 1'
            body = json.dumps({'response': 'success', 'info': info}).encode()
            conn.sendall(b'ZBXD\x01' + struct.pack('<II', len(body), 0) + body)
        self.sock.close()


class Common(unittest.TestCase):
    def setUp(self):
        reset()

    def test_version_code(self):
        self.assertEqual(common.version_code('0.1.0-1'), 10001)
        self.assertEqual(common.version_code('1.2.3-4'), 1020304)
        self.assertRaises(common.ZumError, common.version_code, '1.2')

    def test_validation(self):
        self.assertEqual(common.validate_ip('192.168.030.50'), '192.168.30.50')
        for bad in ('256.1.1.1', '1.2.3', 'a.b.c.d', '1.2.3.4.5', ''):
            self.assertRaises(common.ZumError, common.validate_ip, bad)
        self.assertEqual(common.validate_port('10051'), 10051)
        self.assertRaises(common.ZumError, common.validate_port, '0')
        self.assertRaises(common.ZumError, common.validate_port, '70000')
        self.assertEqual(common.normalize_communication('zabbix-agent'), 'agent')
        self.assertEqual(common.normalize_communication('Trap'), 'trap')
        self.assertRaises(common.ZumError, common.normalize_communication, 'snmp')
        self.assertRaises(common.ZumError, common.validate_hostname, 'bad;name')

    def test_config_defaults(self):
        config = common.effective(common.load_config())
        self.assertEqual(config['hostname'], 'host-from-file')
        self.assertEqual(config['port'], 10051)
        self.assertEqual(config['interval'], '1d')
        common.save_config(dict(common.DEFAULTS, communication='agent', server='10.0.0.1'))
        loaded = common.load_config()
        self.assertEqual(loaded['server'], '10.0.0.1')
        self.assertEqual(common.effective(loaded)['port'], 10050)

    def test_intervals(self):
        self.assertEqual(common.interval_seconds('6h'), 21600)
        self.assertEqual(common.interval_seconds('30d'), 30 * 86400)
        self.assertEqual(common.interval_seconds('bogus'), 86400)


class Daemon(unittest.TestCase):
    """zum.service: the scheduler behind systemctl start/stop."""

    def setUp(self):
        reset()
        self.spread = {}  # salt -> place of this host
        patch = mock.patch.object(common, 'host_spread', side_effect=lambda modulo, salt='': self.spread.get(salt, 0) % modulo)
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, now, config=None, checked=0, databases=None, saved=0, answer=True):
        self.checks, self.upgrades = [], []
        self.config = common.effective(dict(common.DEFAULTS, **(config or {})))
        self.db = databases if databases is not None else {'/var/lib/dpkg/status': 1}
        return zum_daemon.Scheduler(self.checks.append, lambda install: self.upgrades.append(install) or answer, now=now,
                                    load=lambda: self.config, state=lambda: {'checked_at': checked},
                                    saved=lambda: {'checked_at': saved},
                                    databases=lambda: dict(self.db))

    def test_first_start_then_own_place(self):
        self.spread = {'new': 120, 'check': 5000}
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(1000)
            s.tick(1000)
            self.assertEqual(self.checks, [False], 'report at once')
            s.tick(1179)
            self.assertEqual(self.checks, [False])
            s.tick(1180)
            self.assertEqual(self.checks, [False, True], 'never checked: within minutes')
            s.tick(4999)
            self.assertEqual(self.checks, [False, True])
            s.tick(5000)
            self.assertEqual(self.checks, [False, True, True], "then at this host's place")
            s.tick(5000 + 86399)
            self.assertEqual(len(self.checks), 3)
            s.tick(5000 + 86400)
            self.assertEqual(len(self.checks), 4, 'every interval (1d)')

    def test_reboot_does_not_ask_the_repositories(self):
        """After a reboot the state is reported at once from local data; the full check keeps its place."""
        day = 86400
        self.spread = {'check': 5000, 'late': 900}
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(10 * day, saved=9 * day + 5000)
            s.tick(10 * day)
            s.tick(10 * day + 4999)
            self.assertEqual(self.checks, [False])
            s.tick(10 * day + 5000)
            self.assertEqual(self.checks, [False, True])
            s = self.make(10 * day, saved=5 * day)
            self.assertEqual(s.full_at, 10 * day + 60 + 900, 'off for days: spread over an hour')

    def test_hosts_do_not_run_together(self):
        """17 hosts started in the same second, with one public address, for two days."""
        full, looks, start = [], [], 1000 * 86400
        import hashlib
        for host in range(17):
            place = lambda modulo, salt='', host=host: int(hashlib.sha256(('%s-node%d' % (salt, host)).encode()).hexdigest(), 16) % modulo
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(common, 'host_spread', side_effect=place):
                s = self.make(start, saved=start - 600)
                now = start
                while now < start + 2 * 86400:
                    before = len(self.upgrades), self.checks.count(True)
                    s.tick(now)
                    looks += [now] * (len(self.upgrades) - before[0])
                    full += [now] * (self.checks.count(True) - before[1])
                    now += 60
        self.assertEqual((len(full), len(looks)), (17 * 2, 17 * 4), 'nothing skipped or doubled')
        for times, limit in ((full, 3), (looks, 4)):
            busiest = max(sum(t <= other < t + 600 for other in times) for t in times)
            self.assertLessEqual(busiest, limit, 'in any 10 minutes')

    def test_failed_send_is_repeated(self):
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(1000)
            sent, answers = [], [False, False, True]
            s.check = lambda refresh: self.checks.append(refresh) or False
            s.resend = lambda: sent.append(1) or answers.pop(0)
            s.tick(1000)
            self.assertEqual((self.checks, sent), ([False], []))
            for now in (1015, 1030, 1045):
                s.tick(now)
            self.assertEqual(self.checks, [False], 'only sent again, not checked again')
            self.assertEqual(len(sent), 3, 'at every tick until it is accepted')
            s.tick(1050)
            self.assertEqual(len(sent), 3)

    def test_failed_send_gives_up(self):
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(1000, checked=999)
            sent = []
            s.check = lambda refresh: False
            s.resend = lambda: sent.append(1) and False
            s.tick(1060)
            for now in range(1075, 1060 + zum_daemon.RESEND_TIME + 300, 15):
                s.tick(now)
            self.assertEqual(len(sent), zum_daemon.RESEND_TIME // 15)

    def test_run_check_and_resend_results(self):
        state = {'valid': 1, 'regular': 0, 'security': 0, 'kernel': 0, 'autoremove': 0,
                 'old_kernels': 0, 'reboot_required': 0}
        for result, sent, done in (((True, 'ok'), True, True), ((False, 'no route'), False, False),
                                   ((None, 'agent'), None, True)):
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(zum_check, 'run', return_value=state), \
                    mock.patch.object(zum_sender, 'publish', return_value=result):
                self.assertIs(zum_daemon.run_check(False), sent)
                self.assertIs(zum_daemon.resend(), done)

    def test_restart_refresh_and_interval_from_last_check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.spread = {'check': (100000 + 5 * 3600) % 21600}
            s = self.make(100000, {'interval': '6h'}, checked=100000 - 3600)
            s.tick(100061)
            self.assertEqual(self.checks, [False], 'service restarted: quick refresh after a minute, without apt-get update')
            s.tick(100000 + 5 * 3600 - 1)
            self.assertEqual(self.checks, [False])
            s.tick(100000 + 5 * 3600)
            self.assertEqual(self.checks, [False, True], 'full check 6h after the last one')

    def test_package_change_refresh(self):
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(0, checked=0 + 10)
            s.tick(61)
            self.checks.clear()
            self.db['/var/lib/dpkg/status'] = 2
            s.tick(100)
            self.assertEqual(self.checks, [])
            self.db['/var/lib/dpkg/status'] = 3
            s.tick(105)
            s.tick(110)
            self.assertEqual(self.checks, [], 'packages still changing')
            s.tick(115)
            self.assertEqual(self.checks, [False], 'refresh once they have not changed for 10 s')
            s.tick(200)
            self.assertEqual(self.checks, [False])

    def test_interval_change_reschedules(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(zum_daemon, 'mtime', side_effect=[1, 2, 2]):
            self.spread = {'check': 700}
            s = self.make(0, {'interval': '30d'}, checked=1)
            self.config = common.effective(dict(common.DEFAULTS, interval='1h'))
            s.tick(10)
        self.assertEqual(s.full_at, 700, 'its place in the new interval')

    def test_look_for_upgrade(self):
        self.spread = {'upgrade': 7200}
        half = 12 * 3600
        with contextlib.redirect_stdout(io.StringIO()):
            for choice in ('no', 'yes'):
                s = self.make(half, {'auto_upgrade': choice}, checked=10 ** 9)
                s.tick(half + 7199)
                self.assertEqual(self.upgrades, [])
                s.tick(half + 7200)
                s.tick(half + 7300)
                self.assertEqual(self.upgrades, [choice == 'yes'], 'always look, install only when enabled')
                s.tick(2 * half + 7200)
                self.assertEqual(len(self.upgrades), 2, 'every 12 hours')

    def test_update_check_interval(self):
        hour = 3600
        self.spread = {'upgrade': 100 * hour}
        with contextlib.redirect_stdout(io.StringIO()):
            for value, period, first in (('12h', 12, 4), ('24h', 24, 4), ('48h', 48, 4)):
                s = self.make(0, {'update_check': value}, checked=10 ** 9)
                self.assertEqual(s.upgrade_at, first * hour)
                s.tick(first * hour)
                self.assertEqual(s.upgrade_at, (first + period) * hour, value)
            with mock.patch.object(zum_daemon, 'mtime', side_effect=lambda path: self.changed):
                self.changed = 1
                s = self.make(0, checked=10 ** 9)
                s.tick(4 * hour)
                self.assertEqual(s.upgrade_at, 16 * hour)
                self.config = common.effective(dict(common.DEFAULTS, update_check='48h'))
                self.changed = 2
                s.tick(5 * hour)
                self.assertEqual(s.upgrade_at, 52 * hour, 'the new interval without a restart')

    def test_look_for_upgrade_after_a_refusal(self):
        self.spread = {'upgrade': 7200, 'retry 1': 100, 'retry 2': 200, 'retry 3': 300, 'retry 4': 400}
        with contextlib.redirect_stdout(io.StringIO()):
            s = self.make(0, checked=10 ** 9, answer=False)
            now, waits = 7200, []
            for _ in range(4):
                s.tick(now)
                waits.append(s.upgrade_at - now)
                now = s.upgrade_at
            self.assertEqual(waits, [3700, 7400, 14700, 14800], '1, 2, 4, 4 hours and a shift')
            s.upgrade = lambda install: True
            s.tick(now)
            self.assertEqual((s.upgrade_at - 7200) % (12 * 3600), 0, 'back to its place')

    def test_run_upgrade(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(zum_daemon.subprocess, 'run') as run:
            run.return_value.returncode = 0
            with mock.patch.object(zum_upgrade, 'newer_available', side_effect=common.ZumError('GitHub HTTP 429')):
                self.assertIs(zum_daemon.run_upgrade(True), False)
            with mock.patch.object(zum_upgrade, 'newer_available', return_value=('9.0.0-1', True)):
                self.assertIs(zum_daemon.run_upgrade(False), True)
                run.assert_not_called()
                self.assertIs(zum_daemon.run_upgrade(True), True)
                run.assert_called_once()

    def test_service_unit(self):
        unit = (ROOT / 'src' / 'systemd' / 'zum.service').read_text()
        self.assertIn('ExecStart=/usr/bin/zum daemon', unit)
        self.assertIn('WantedBy=multi-user.target', unit)


class Sender(unittest.TestCase):
    def setUp(self):
        reset()

    def test_send_ok(self):
        server = FakeTrapper()
        info = zum_sender.send('127.0.0.1', server.port, 'web01', '{"valid":1}')
        self.assertIn('processed: 1', info)
        self.assertEqual(server.received[0]['data'][0], {'host': 'web01', 'key': 'zum.raw', 'value': '{"valid":1}'})

    def test_send_rejected(self):
        server = FakeTrapper(accept=False)
        with self.assertRaises(common.ZumError) as error:
            zum_sender.send('127.0.0.1', server.port, 'web01', '{}')
        self.assertIn('zum-trap', str(error.exception))

    def test_publish_writes_status(self):
        server = FakeTrapper()
        ok, _ = zum_sender.publish({'valid': 1}, dict(common.DEFAULTS, server='127.0.0.1', port=str(server.port)))
        self.assertTrue(ok)
        self.assertEqual(common.read_json(common.SENDER_STATUS)['ok'], 1)
        self.assertIsNone(zum_sender.publish({}, dict(common.DEFAULTS, communication='agent'))[0])
        self.assertFalse(zum_sender.publish({}, dict(common.DEFAULTS))[0])


class Check(unittest.TestCase):
    def setUp(self):
        reset()

    def test_classify(self):
        self.assertEqual(zum_check.classify_deb('linux-image-amd64', ['trixie-security']), 'kernel')
        self.assertEqual(zum_check.classify_deb('openssl', ['trixie-security']), 'security')
        self.assertEqual(zum_check.classify_deb('vim', ['trixie']), 'regular')
        self.assertEqual(zum_check.rpm_names('\nbash.x86_64\nkernel.x86_64\n'), {'bash.x86_64', 'kernel.x86_64'})
        self.assertRaises(common.ZumError, zum_check.rpm_names, 'Last metadata expiration check')

    def test_removals_deb(self):
        """Old kernels are counted by version, not by package."""
        self.assertEqual(zum_check.removals_deb([
            'libnm0', 'linux-image-6.12.86+deb13-amd64', 'linux-headers-6.12.86+deb13-amd64',
            'linux-headers-6.12.86+deb13-common', 'linux-kbuild-6.12.86+deb13', 'linux-image-6.1.0-28-amd64',
            'linux-image-6.8.0-45-generic', 'linux-modules-6.8.0-45-generic', 'linux-headers-6.8.0-45',
            'linux-libc-dev']),
            {'autoremove': ['libnm0', 'linux-libc-dev'], 'old_kernels': ['6.1.0-28', '6.12.86+deb13', '6.8.0-45']})
        self.assertEqual(zum_check.removals_deb([]), {'autoremove': [], 'old_kernels': []})

    def test_removable_deb(self):
        def package(name, installed=True, auto=True, state=1):
            return mock.Mock(is_installed=installed, is_auto_removable=auto, _pkg=mock.Mock(selected_state=state)), name
        cache = []
        for item, name in (package('unused'), package('needed', auto=False), package('gone', installed=False),
                           package('held', state=2)):
            item.name = name
            cache.append(item)
        self.assertEqual(zum_check.removable_deb(cache, 2), ['unused'])

    def test_removals_rpm(self):
        output = ('\nlibfoo.x86_64 1.2-3.el10\nkernel-core.x86_64 6.12.0-55.el10\n'
                  'kernel-modules.x86_64 6.12.0-55.el10\n')
        self.assertEqual(zum_check.removals_rpm(output),
                         {'autoremove': ['libfoo.x86_64'], 'old_kernels': ['6.12.0-55.el10']})
        self.assertRaises(common.ZumError, zum_check.removals_rpm, 'Last metadata expiration check')

    def test_check_dnf(self):
        answers = {'--unneeded': 'libfoo.x86_64 1.2-3.el10\n', '--security': 'openssl.x86_64\n',
                   '--upgrades': 'openssl.x86_64\nvim.x86_64\n', 'makecache': ''}
        with mock.patch.object(zum_check, 'dnf', side_effect=lambda *args: next(
                value for key, value in answers.items() if key in args)):
            self.assertEqual(zum_check.check_dnf(), {
                'regular': ['vim.x86_64'], 'security': ['openssl.x86_64'], 'kernel': [],
                'autoremove': ['libfoo.x86_64'], 'old_kernels': []})

    def test_refresh_downloads_nothing(self):
        calls = []

        def dnf(*args):
            calls.append(args)
            if args[0] == '-C' and self.no_metadata:
                raise zum_check.subprocess.CalledProcessError(1, 'dnf')
            return ''
        with mock.patch.object(zum_check, 'dnf', side_effect=dnf):
            self.no_metadata = False
            zum_check.check_dnf(refresh=False)
            self.assertEqual([c[:2] for c in calls], [('-C', 'repoquery')] * 3)
            calls.clear()
            self.no_metadata = True
            zum_check.check_dnf(refresh=False)
            self.assertIn(('makecache', '--refresh'), calls, 'no metadata on this host yet')

    def test_github_version(self):
        newer, older = '9.0.0-10', '0.0.1-1'
        with mock.patch.object(zum_upgrade, 'latest', return_value=(newer, {})) as latest:
            self.assertEqual(REAL_GITHUB_VERSION({}), newer, 'nothing known yet: ask')
            latest.reset_mock()
            self.assertEqual(REAL_GITHUB_VERSION({'github_version': newer}), newer)
            common.write_json(common.LATEST, {'version': '9.0.0-9'})
            self.assertEqual(REAL_GITHUB_VERSION({'github_version': newer}), '9.0.0-9', 'what the service saw')
            common.write_json(common.LATEST, {'version': older})
            self.assertEqual(REAL_GITHUB_VERSION({}), common.VERSION, 'never older than the installed one')
            latest.assert_not_called()
        common.LATEST.unlink()
        with mock.patch.object(zum_upgrade, 'latest', side_effect=common.ZumError('offline')):
            self.assertEqual(REAL_GITHUB_VERSION({}), '')
        common.RUN.mkdir(parents=True)
        with mock.patch.object(common, 'package_kind', return_value='deb'), \
                mock.patch.object(zum_check, 'check_apt', return_value={'regular': [], 'security': [], 'kernel': [], 'autoremove': [], 'old_kernels': []}), \
                mock.patch.object(zum_check, 'reboot_status', return_value=(0, '')), \
                mock.patch.object(zum_check, 'github_version', return_value=''):
            self.assertNotIn('github_version', zum_check.run(config=dict(common.DEFAULTS)), 'unknown: left out')
            with mock.patch.object(zum_check, 'github_version', return_value='0.1.0-20'):
                self.assertEqual(zum_check.run(config=dict(common.DEFAULTS))['github_version'], '0.1.0-20')

    def test_run_success_and_error(self):
        packages = {'regular': ['vim 2'], 'security': ['openssl 3', 'curl 8'], 'kernel': ['linux-image-amd64 6'],
                   'autoremove': ['libnm0', 'python3-attr'], 'old_kernels': ['6.12.86+deb13']}
        with mock.patch.object(common, 'package_kind', return_value='deb'), \
                mock.patch.object(zum_check, 'check_apt', return_value=packages), \
                mock.patch.object(zum_check, 'reboot_status', return_value=(1, 'newer kernel installed')):
            state = zum_check.run(config=dict(common.DEFAULTS, interval='6h'))
        self.assertEqual((state['regular'], state['security'], state['kernel']), (1, 2, 1))
        self.assertEqual((state['valid'], state['reboot_required'], state['interval_seconds']), (1, 1, 21600))
        self.assertEqual(state['version_code'], common.version_code())
        self.assertEqual(common.read_json(common.PACKAGES), packages)
        line = common.STATE.read_text()
        self.assertEqual(line.count('\n'), 1, 'the agent reads one line')
        checked = state['checked_at']
        with mock.patch.object(common, 'package_kind', return_value='deb'), \
                mock.patch.object(zum_check, 'check_apt', side_effect=RuntimeError('apt broken')), \
                mock.patch.object(zum_check, 'reboot_status', return_value=(0, '')):
            failed = zum_check.run(config=dict(common.DEFAULTS))
        self.assertEqual((failed['valid'], failed['security'], failed['checked_at']), (0, 2, checked))
        self.assertEqual(failed['error'], 'apt broken')

    def test_after_reboot(self):
        """/run is empty after a reboot: 0 is reported only when the check really found nothing."""
        import shutil
        waiting = {'regular': ['vim 2'], 'security': ['openssl 3', 'curl 8'], 'kernel': ['linux-image-amd64 6'],
                   'autoremove': ['libnm0', 'python3-attr'], 'old_kernels': ['6.12.86+deb13']}
        nothing = {'regular': [], 'security': [], 'kernel': [], 'autoremove': [], 'old_kernels': []}
        numbers = lambda state: (state['valid'], state['regular'], state['security'], state['kernel'],
                                 state['autoremove'], state['old_kernels'], state['reboot_required'])
        config = dict(common.DEFAULTS)
        with mock.patch.object(common, 'package_kind', return_value='deb'), \
                mock.patch.object(zum_check, 'reboot_status', return_value=(0, '')), \
                mock.patch.object(zum_check, 'check_apt', return_value=waiting) as check:
            self.assertEqual(numbers(zum_check.run(config=config)), (1, 1, 2, 1, 2, 1, 0))
            shutil.rmtree(common.RUN)
            check.side_effect = RuntimeError('apt broken')
            failed = zum_check.run(refresh=False, config=config)
            self.assertEqual(numbers(failed), (0, 1, 2, 1, 2, 1, 0), 'failed check: the old numbers, problems stay')
            self.assertGreater(failed['checked_at'], 0, 'no false "No updates check" problem')
            shutil.rmtree(common.RUN)
            check.side_effect, check.return_value = None, nothing
            self.assertEqual(numbers(zum_check.run(refresh=False, config=config)), (1, 0, 0, 0, 0, 0, 0), 'all closed')
            shutil.rmtree(common.RUN)
            check.side_effect = RuntimeError('apt broken')
            self.assertEqual(numbers(zum_check.run(refresh=False, config=config)), (0, 0, 0, 0, 0, 0, 0))

    def test_reboot_status(self):
        with mock.patch.object(zum_check, 'reboot_marker', return_value=0), \
                mock.patch.object(zum_check, 'kernel_update_pending', return_value=1):
            self.assertEqual(zum_check.reboot_status('deb'), (1, 'newer kernel installed'))
        with mock.patch.object(zum_check, 'reboot_marker', return_value=1), \
                mock.patch.object(zum_check, 'kernel_update_pending', return_value=0):
            self.assertEqual(zum_check.reboot_status('deb')[0], 1)
        with mock.patch.object(zum_check, 'reboot_marker', return_value=0), \
                mock.patch.object(zum_check, 'kernel_update_pending', return_value=2):
            self.assertEqual(zum_check.reboot_status('rpm'), (0, ''))


class Agent(unittest.TestCase):
    def setUp(self):
        reset()
        (WORK / 'zabbix').mkdir()
        self.conf = WORK / 'zabbix' / 'zabbix_agent2.conf'
        self.conf.write_text('Server=127.0.0.1\nServerActive=127.0.0.1\n# Hostname=\nHostname=old\nHostname=dup\n')
        self.conf.chmod(0o640)

    def test_configure(self):
        config = dict(common.DEFAULTS, communication='agent', server='192.168.30.50', hostname='web01')
        with mock.patch.object(zum_agent, 'selinux_label'):
            zum_agent.configure(config, {'server', 'hostname', 'port'})
        text = self.conf.read_text()
        self.assertIn('Server=192.168.30.50\n', text)
        self.assertIn('ServerActive=192.168.30.50\n', text)
        self.assertEqual(re.findall(r'^Hostname=.*$', text, re.M), ['Hostname=web01'])
        self.assertIn('ListenPort=10050\n', text)
        self.assertIn('Include=' + str(zum_agent.INCLUDE_FILE), text)
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o640)
        self.assertTrue((WORK / 'zabbix' / 'zabbix_agent2.conf.zum-backup').exists())
        self.assertIn('UserParameter=zum.raw,', zum_agent.INCLUDE_FILE.read_text())
        # Only the include when nothing changed: an existing agent keeps its servers.
        self.conf.write_text('Server=10.1.1.1,10.1.1.2\n')
        with mock.patch.object(zum_agent, 'selinux_label'):
            zum_agent.configure(config, set())
        self.assertIn('Server=10.1.1.1,10.1.1.2\n', self.conf.read_text())
        zum_agent.remove_include()
        self.assertNotIn('Include=', self.conf.read_text())

    def test_user_parameter_shell(self):
        import subprocess
        command = zum_agent.USER_PARAMETER.splitlines()[1].split(',', 1)[1]
        out = subprocess.run(['sh', '-c', command.replace('/run/zum/', str(WORK / 'none') + '/')],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(json.loads(out), {'valid': 0, 'checked_at': 0})
        (WORK / 'run').mkdir(exist_ok=True)
        (WORK / 'run' / 'state.json').write_text('{"valid":1,"regular":3}\n')
        out = subprocess.run(['sh', '-c', command.replace('/run/zum/', str(WORK / 'run') + '/')],
                             stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(json.loads(out)['regular'], 3)


class Cli(unittest.TestCase):
    def setUp(self):
        reset()

    def run_cli(self, *args, publish=(True, 'processed: 1')):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(os, 'geteuid', return_value=0), contextlib.redirect_stdout(out), \
                mock.patch.object(zum_sender, 'publish', return_value=publish), \
                contextlib.redirect_stderr(err):
            code = zum_cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_set_commands(self):
        self.assertEqual(self.run_cli('set', 'ip', '192.168.30.50')[0], 0)
        self.assertEqual(self.run_cli('set', 'hostname')[0], 0)
        self.assertEqual(common.load_config()['hostname'], '', 'empty = automatic')
        self.assertEqual(common.effective(common.load_config())['hostname'], 'host-from-file')
        (WORK / 'hostname').write_text('renamed\n')
        self.assertEqual(common.effective(common.load_config())['hostname'], 'renamed', 'follows a rename')
        (WORK / 'hostname').write_text('host-from-file\n')
        self.assertEqual(self.run_cli('set', 'hostname', 'web01')[0], 0)
        self.assertEqual(self.run_cli('set', 'system', 'update', 'check', '6h')[0], 0)
        self.assertEqual(self.run_cli('set', 'system', 'update', 'check', '30d')[0], 0)
        self.assertEqual(self.run_cli('set', 'port', '20051')[0], 0)
        self.assertEqual(common.effective(common.load_config())['port'], 20051)
        self.assertEqual(self.run_cli('set', 'port')[0], 0)
        self.assertEqual(common.effective(common.load_config())['port'], 10051)
        self.assertEqual(self.run_cli('enable', 'auto-upgrade')[0], 0)
        self.assertEqual(common.load_config()['auto_upgrade'], 'yes')
        self.assertEqual(self.run_cli('disable')[0], 1, 'needs the word auto-upgrade')
        self.assertEqual(common.load_config()['auto_upgrade'], 'yes')
        self.assertEqual(self.run_cli('disable', 'auto-upgrade')[0], 0)
        self.assertEqual(common.load_config()['auto_upgrade'], 'no')
        config = common.load_config()
        self.assertEqual((config['server'], config['hostname'], config['interval']), ('192.168.30.50', 'web01', '30d'))
        self.assertEqual(self.run_cli('set', 'ip', '300.1.1.1')[0], 1)
        for old, new in (('interval 2d', 'system update check'), ('check update 24h', 'update check'),
                         ('check system updates 6h', 'system update check')):
            code, _, error = self.run_cli('set', *old.split())
            self.assertEqual(code, 1)
            self.assertIn('was replaced by "zum set %s"' % new, error)
        for words, stored in ((('update', 'check', '24h'), '24h'), (('update', 'check', '48', 'h'), '48h'),
                              (('Update', 'Check', '12'), '12h'), (('update', 'check', '24H'), '24h')):
            code, out = self.run_cli('set', *words)[:2]
            self.assertEqual((code, out), (0, 'ZUM update check: every %s\n' % stored))
            self.assertEqual(common.load_config()['update_check'], stored)
        for words, stored in ((('system', 'update', 'check', '6h'), '6h'), (('System', 'Update', 'Check', '5D'), '5d'),
                              (('system', 'update', 'check', '1d'), '1d')):
            code, out = self.run_cli('set', *words)[:2]
            self.assertEqual((code, out), (0, 'System update check: every %s\n' % stored))
            config = common.load_config()
            self.assertEqual((config['interval'], config['update_check']), (stored, '24h'), 'two separate settings')
        for wrong in (('update',), ('update', 'check'), ('update', 'check', '6h'), ('update', '24h'), ('system',),
                      ('system', 'update', '1d'), ('system', 'update', 'check'), ('system', 'update', 'check', '48h'),
                      ('update', 'check', '12h', '24h'), ('check', '12h'), ('interval',), ('interval', '6h'),
                      ('interwal', '6h'), ('check', 'update', '48h'), ('check', 'system', 'updates', '6h')):
            self.assertEqual(self.run_cli('set', *wrong)[0], 1, wrong)
        self.assertEqual(common.load_config()['interval'], '1d')
        self.assertEqual(common.load_config()['update_check'], '24h', 'a wrong value changes nothing')
        self.assertEqual(self.run_cli('bogus')[0], 2)

    def test_switch_to_agent_installs_and_sets_port(self):
        def fake_install():
            (WORK / 'zabbix').mkdir(exist_ok=True)
            (WORK / 'zabbix' / 'zabbix_agent2.conf').write_text('Server=127.0.0.1\n')
        self.run_cli('set', 'ip', '192.168.30.50')
        with mock.patch.object(zum_agent, 'install', side_effect=fake_install) as install, \
                mock.patch.object(zum_agent, 'selinux_label'):
            code, out, err = self.run_cli('set', 'communication', 'zabbix-agent')
        self.assertEqual(code, 0, err)
        install.assert_called_once()
        self.assertEqual(common.effective(common.load_config())['port'], 10050)
        self.assertIn('Server=192.168.30.50', (WORK / 'zabbix' / 'zabbix_agent2.conf').read_text())

    def test_init_from_agent(self):
        (WORK / 'zabbix').mkdir()
        (WORK / 'zabbix' / 'zabbix_agent2.conf').write_text('ServerActive=192.168.30.50:10051;192.168.30.51\n')
        self.assertEqual(self.run_cli('init')[0], 0)
        config = common.load_config()
        self.assertEqual((config['communication'], config['server']), ('agent', '192.168.30.50'))
        self.assertEqual(config['hostname'], '', 'installation: automatic host name')
        common.save_config(dict(config, interval='12h'))
        self.run_cli('init')
        self.assertEqual(common.load_config()['interval'], '12h', 'init never overwrites')

    def test_status_cached(self):
        common.RUN.mkdir(parents=True)
        common.write_json(common.STATE, {'valid': 1, 'checked_at': 1, 'regular': 1, 'security': 0, 'kernel': 0,
                                         'reboot_required': 1, 'reboot_reason': 'newer kernel installed'})
        common.write_json(common.PACKAGES, {'regular': ['vim 2'], 'security': [], 'kernel': [], 'autoremove': [], 'old_kernels': []})
        with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)):
            code, out, _ = self.run_cli('status', '--cached')
        self.assertEqual(code, 0)
        self.assertNotIn('vim 2', out, 'zum status shows counts only, no package list')
        self.assertNotIn('automatic', out, 'Hostname shows the name only')
        self.assertRegex(out, r'Regular updates:\s+1\n')
        self.assertIn('Reboot required:   YES', out)
        lines = out.splitlines()
        self.assertTrue(any(l.startswith('Interval:        ') for l in lines))
        self.assertTrue(any(l.startswith('ZUM auto update: ') for l in lines), 'own line below Interval')
        index = next(i for i, l in enumerate(lines) if l.startswith('Interval:'))
        self.assertTrue(lines[index + 1].startswith('ZUM auto update: '))
        common.save_config(dict(common.DEFAULTS, auto_upgrade='yes'))
        with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)):
            out = self.run_cli('status', '--cached')[1]
        self.assertIn('ZUM auto update: on (interval 12h)\n', out)
        for auto, line in (('yes', 'on (interval 48h)'), ('no', 'off (check every 48h)')):
            common.save_config(dict(common.DEFAULTS, auto_upgrade=auto, update_check='48h'))
            with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)):
                self.assertIn('ZUM auto update: %s\n' % line, self.run_cli('status', '--cached')[1])

    def test_status_removals(self):
        common.RUN.mkdir(parents=True)
        for packages, kernels in ((9, 1), (0, 0)):
            common.write_json(common.STATE, {'valid': 1, 'checked_at': 1, 'autoremove': packages,
                                             'old_kernels': kernels, 'reboot_required': 0})
            with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)):
                out = self.run_cli('status', '--cached')[1]
            suffix = ' to remove' if packages else ''
            self.assertIn('Unused packages:   %d%s\nOld kernels:       %d%s\n' % (packages, suffix, kernels, suffix), out)
            self.assertEqual('autoremove' in out, bool(packages), 'the command only when there is something')

    def test_status_check_line(self):
        """zum status: "Checking pending updates ... OK", no separate "Check OK: ..." summary."""
        common.RUN.mkdir(parents=True)
        state = {'valid': 1, 'checked_at': 1, 'regular': 2, 'security': 0, 'kernel': 0, 'autoremove': 0,
                 'old_kernels': 0, 'reboot_required': 0}
        with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)), \
                mock.patch.object(zum_check, 'run', return_value=state):
            out = self.run_cli('status', publish=(False, 'processed: 0; failed: 1'))[1]
        self.assertIn('Checking pending updates ... OK\nTrap send FAILED: processed: 0; failed: 1\n', out)
        self.assertNotIn('Check OK', out)
        self.assertTrue(out.startswith('Zabbix Updates Monitor - up to date\n'))
        with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-9', True)), \
                mock.patch.object(zum_check, 'run', return_value=state):
            out = self.run_cli('status')[1]
        self.assertTrue(out.startswith('Zabbix Updates Monitor - upgrade to 0.1.0-9\n'))
        failed = dict(state, valid=0, error='apt broken')
        with mock.patch.object(zum_upgrade, 'newer_available', return_value=('0.1.0-1', False)), \
                mock.patch.object(zum_check, 'run', return_value=failed):
            out = self.run_cli('status')[1]
        self.assertIn('Checking pending updates ... FAILED\n', out)
        self.assertIn('ERROR: apt broken', out)

    def test_needs_root(self):
        with mock.patch.object(os, 'geteuid', return_value=1000), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(zum_cli.main(['set', 'ip', '1.2.3.4']), 1)
        self.assertIn('root', err.getvalue())


class Tui(unittest.TestCase):
    def test_form(self):
        form = zum_tui.Form(dict(common.DEFAULTS))
        self.assertEqual(form.port, '10051')
        form.focus = 2
        for char in '192.168.30.50':
            form.type_char(char)
        self.assertEqual(form.ip, ['192', '168', '30', '50'])
        form.backspace()
        self.assertEqual(form.ip[3], '5')
        form.type_char('0')
        form.set_communication('agent')
        self.assertEqual(form.port, '10050', 'the default port follows the communication')
        form.port = '1234'
        form.set_communication('trap')
        self.assertEqual(form.port, '1234', 'a custom port stays')
        result = form.result()
        self.assertEqual((result['server'], result['hostname'], result['port']), ('192.168.30.50', '', '1234'))
        form.hostname = 'web01'
        self.assertEqual(form.result()['hostname'], 'web01')
        form.ip = ['', '', '', '']
        self.assertRaises(common.ZumError, form.result)

    def test_update_check(self):
        form = zum_tui.Form(dict(common.DEFAULTS, server='10.0.0.7'))
        self.assertEqual(form.result()['update_check'], '12h')
        form.focus = 6
        seen = []
        for _ in range(3):
            form.cycle(1)
            seen.append(form.result()['update_check'])
        self.assertEqual(seen, ['24h', '48h', '12h'])
        self.assertEqual(zum_tui.Form({'update_check': '48h'}).update_check, '48h')
        self.assertEqual(zum_tui.Form({'update_check': '7h'}).update_check, '12h')

    def test_curses_session(self):
        """Drive the real form in a pseudo-terminal: type an IP and press Save."""
        import pty
        import select
        import subprocess
        script = ('import sys,json; sys.path.insert(0, %r); import zum_tui, zum_common as c\n'
                  'r = zum_tui.run(dict(c.DEFAULTS)); print("RESULT=" + json.dumps(r))\n') % str(ROOT / 'src' / 'zum')
        master, slave = pty.openpty()
        import fcntl
        import termios
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
        env = dict(os.environ, TERM='xterm')
        proc = subprocess.Popen([sys.executable, '-c', script], stdin=slave, stdout=slave, stderr=slave, env=env)
        os.close(slave)
        output = b''

        def read(timeout=1.0):
            nonlocal output
            while True:
                ready, _, _ = select.select([master], [], [], timeout)
                if not ready:
                    return
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                output += chunk
                timeout = 0.2

        read(2)
        keys = [b'\t', b'\t', b'10', b'.', b'0', b'.', b'0', b'.', b'7', b'\t', b'\t', b'\t', b' ', b'\t', b' ', b'\t', b'\r',
                b'\t', b'\t', b'\r']
        for key in keys:
            os.write(master, key)
            read(0.3)
        proc.wait(timeout=10)
        read(0.5)
        os.close(master)
        text = output.decode('utf-8', 'replace')
        self.assertIn('Zabbix Server IP', text)
        result = json.loads(text.split('RESULT=')[1].split('\n')[0].strip())
        self.assertEqual(result['server'], '10.0.0.7')
        self.assertEqual(result['auto_upgrade'], 'yes')
        self.assertEqual(result['update_check'], '24h', 'picked from the list')
        self.assertIn('ZUM update check', text)
        self.assertIn('Specially for Iron Wolf :)', text)
        self.assertIn('System update check', text)


class Upgrade(unittest.TestCase):
    def test_versions(self):
        self.assertGreater(zum_upgrade.parse_version('v0.1.0-2'), zum_upgrade.parse_version('0.1.0-1'))
        self.assertRaises(common.ZumError, zum_upgrade.parse_version, 'latest')

    def test_latest_without_the_api(self):
        reset()
        tag = zum_upgrade.WEB + '/releases/tag/v9.0.0-1'
        with mock.patch.object(zum_upgrade, 'token', return_value=''), \
                mock.patch.object(zum_upgrade, 'fetch') as fetch, \
                mock.patch.object(zum_upgrade, 'redirect_target', return_value=tag) as target:
            version, assets = zum_upgrade.latest()
            fetch.assert_not_called()
            self.assertEqual(version, '9.0.0-1')
            self.assertEqual(assets['zum.deb'], zum_upgrade.WEB + '/releases/download/v9.0.0-1/zum.deb')
            self.assertEqual(common.read_json(common.LATEST)['version'], '9.0.0-1')
            for wrong in ('https://example.com/releases/tag/v9.0.0-1', tag + '/../x'):
                target.return_value = wrong
                self.assertRaises(common.ZumError, zum_upgrade.latest)

    def test_404_messages(self):
        for answer, text in ((zum_upgrade.WEB + '/releases', 'No zum release published on GitHub yet'),
                             (zum_upgrade.GitHubHTTPError(404), 'github-token')):
            with mock.patch.object(zum_upgrade, 'token', return_value=''), \
                    mock.patch.object(zum_upgrade, 'redirect_target', side_effect=[answer]):
                with self.assertRaises(common.ZumError) as error:
                    zum_upgrade.latest()
            self.assertIn(text, str(error.exception))

    def test_404_messages_with_token(self):
        def no_release(url, binary=False, timeout=15):
            if url.endswith('/releases/latest'):
                raise zum_upgrade.GitHubHTTPError(404)
            return b'{}'

        def private(url, binary=False, timeout=15):
            raise zum_upgrade.GitHubHTTPError(404)
        for fetch, text in ((no_release, 'No zum release published on GitHub yet'), (private, 'not accessible')):
            with mock.patch.object(zum_upgrade, 'token', return_value='x'), \
                    mock.patch.object(zum_upgrade, 'fetch', side_effect=fetch):
                with self.assertRaises(common.ZumError) as error:
                    zum_upgrade.latest()
            self.assertIn(text, str(error.exception))

    def test_checksum_mismatch(self):
        patch = mock.patch.object(zum_upgrade, 'token', return_value='x')  # through the API
        patch.start()
        self.addCleanup(patch.stop)
        api = zum_upgrade.API
        release = {'tag_name': 'v9.0.0-1', 'assets': [{'name': 'zum.deb', 'url': api + '/releases/assets/1'},
                                                      {'name': 'SHA256SUMS', 'url': api + '/releases/assets/2'}]}

        def fetch(url, binary=False, timeout=15):
            if url.endswith('/latest'):
                return json.dumps(release).encode()
            if url.endswith('/2'):
                return ('0' * 64 + '  zum.deb\n').encode()
            return b'package'
        with mock.patch.object(zum_upgrade, 'fetch', side_effect=fetch), \
                mock.patch.object(common, 'package_kind', return_value='deb'):
            with self.assertRaises(common.ZumError) as error:
                zum_upgrade.upgrade()
        self.assertIn('Checksum mismatch', str(error.exception))
        with mock.patch.object(zum_upgrade, 'fetch', side_effect=fetch):
            self.assertEqual(zum_upgrade.newer_available(), ('9.0.0-1', True))


class Templates(unittest.TestCase):
    def test_templates(self):
        import runpy
        build = runpy.run_path(str(ROOT / 'build' / 'templates.py'))
        uuids = []
        for kind in ('agent', 'trap'):
            data = build['template'](kind)['zabbix_export']
            template = data['templates'][0]
            keys = {item['key'] for item in template['items']}
            master = template['items'][0]
            self.assertEqual(master['key'], 'zum.raw')
            self.assertEqual(master.get('type'), 'TRAP' if kind == 'trap' else None)
            macros = {m['macro']: m['value'] for m in template['macros']}
            self.assertEqual(macros['{$ZUM.VERSION.CODE}'], str(common.version_code()))
            if kind == 'trap':
                self.assertTrue(macros['{$ZUM.TRAPPER.HOSTS}'])
            priorities = {}
            names = {trig['tags'][1]['value']: trig.get('event_name', '') for trig in data['triggers']}
            others = [trig['name'] for trig in data['triggers'] if trig['tags'][1]['value'] in ('reboot', 'template', 'overdue')]
            self.assertEqual(len(others), 3)
            self.assertFalse([n for n in others if '{HOST' in n], 'no host name in the other triggers')
            self.assertFalse([trig for trig in data['triggers'] if 'ZUM:' in trig['name'] + trig.get('event_name', '')],
                             'no "ZUM:" prefix in trigger names')
            for group in ('regular', 'security', 'kernel'):
                self.assertEqual(names[group], '%s updates to install {ITEM.LASTVALUE1}' % group.capitalize())
            for trig in data['triggers']:
                for ref in re.findall(r'/([^/]+)/([a-z_.]+)\)', trig['expression']):
                    self.assertEqual(ref[0], 'zum-' + kind)
                    self.assertIn(ref[1], keys)
                priorities[trig['tags'][1]['value']] = trig['priority']
            self.assertEqual(priorities, {'regular': 'INFO', 'security': 'WARNING', 'kernel': 'AVERAGE',
                                          'reboot': 'HIGH', 'upgrade': 'WARNING', 'template': 'WARNING',
                                          'overdue': 'WARNING', 'autoremove': 'INFO', 'old_kernels': 'INFO'})
            self.assertEqual(names['autoremove'], 'Unused packages to remove {ITEM.LASTVALUE1}')
            self.assertEqual(names['old_kernels'], 'Old kernel versions to remove {ITEM.LASTVALUE1}')
            for key in ('zum.autoremove', 'zum.old_kernels'):
                item = next(i for i in template['items'] if i['key'] == key)
                self.assertEqual(item['preprocessing'][0]['error_handler_params'], '0', 'older zum')
            self.assertEqual(names['upgrade'], 'Upgrade zum to {ITEM.LASTVALUE2}')
            self.assertEqual(names['template'], 'Upgrade zum template to {ITEM.LASTVALUE2}')
            by = {trig['tags'][1]['value']: trig for trig in data['triggers']}
            for ident, op in (('upgrade', '<'), ('template', '>')):
                refs = re.findall(r'/zum-%s/([a-z_.]+)\)' % kind, by[ident]['expression'])
                self.assertEqual(refs, ['zum.version.code', 'zum.github.version', 'zum.version'], 'ITEM.LASTVALUE2/3')
                self.assertIn('zum.version.code)%s{$ZUM.VERSION.CODE}' % op, by[ident]['expression'])
            github = next(i for i in template['items'] if i['key'] == 'zum.github.version')
            self.assertEqual(github['preprocessing'][0]['error_handler_params'], '{$ZUM.VERSION}', 'older zum')
            uuids += [template['uuid']] + [i['uuid'] for i in template['items']] + [t['uuid'] for t in data['triggers']]
        self.assertEqual(len(uuids), len(set(uuids)))
        for value in uuids:
            self.assertRegex(value, r'^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$')


    def test_problem_follows_the_number(self):
        """A changed number closes the problem and opens one with the new number (never two)."""
        import runpy
        build = runpy.run_path(str(ROOT / 'build' / 'templates.py'))
        for kind in ('agent', 'trap'):
            triggers = build['template'](kind)['zabbix_export']['triggers']
            for group in ('regular', 'security', 'kernel', 'autoremove', 'old_kernels'):
                expression = next(x['expression'] for x in triggers if x['tags'][1]['value'] == group)
                item = '/zum-%s/zum.%s' % (kind, group)
                match = re.fullmatch(r'last\(I\)>0 and \(last\(I\)=last\(I,#2\) or nodata\(I,30s\)=1\)'
                                     .replace('I', re.escape(item)), expression)
                self.assertTrue(match, expression)
                # Zabbix logic: None = unknown (no second value yet) keeps the trigger state.
                values, problems, opened = [], [], None

                def evaluate(quiet):
                    nonlocal opened
                    if values[-1] <= 0:
                        result = False
                    elif quiet or (len(values) > 1 and values[-1] == values[-2]):
                        result = True
                    else:
                        result = None if len(values) < 2 else False
                    if result is True and opened is None:
                        opened = values[-1]
                        problems.append(opened)
                    elif result is False:
                        opened = None

                seen = []
                for value in (2, 2, 5, 5, 5, 3, 0, 0, 4):
                    values.append(value)
                    evaluate(quiet=False)   # the value arrives
                    evaluate(quiet=True)    # 30 s later
                    seen.append(opened)
                self.assertEqual(seen, [2, 2, 5, 5, 5, 3, None, None, 4])
                self.assertEqual(problems, [2, 5, 3, 4], 'the same number keeps the problem')


class Packages(unittest.TestCase):
    """One package, zum (zum.deb / zum.rpm), with the zum setup form."""

    @staticmethod
    def deb_members(path):
        import tarfile
        data, pos, members = path.read_bytes(), 8, {}
        while pos < len(data):
            header = data[pos:pos + 60]
            size = int(header[48:58])
            members[header[:16].decode().strip().rstrip('/')] = data[pos + 60:pos + 60 + size]
            pos += 60 + size + size % 2
        control = tarfile.open(fileobj=io.BytesIO(members['control.tar.gz']))
        payload = tarfile.open(fileobj=io.BytesIO(members['data.tar.gz']))
        scripts = {m.name[2:]: control.extractfile(m).read().decode() for m in control.getmembers() if m.isfile()}
        return scripts, {m.name[2:]: payload.extractfile(m).read() for m in payload.getmembers() if m.isfile()}

    def test_deb_mtimes(self):
        """A constant mtime let old __pycache__ bytecode run instead of the upgraded module."""
        import runpy
        import tarfile
        build = runpy.run_path(str(ROOT / 'build' / 'build.py'))
        out = Path(tempfile.mkdtemp(prefix='zum-out-'))
        build['build_deb'].__globals__['OUT'] = out
        data, pos = build['build_deb']().read_bytes(), 8
        while pos < len(data):
            header = data[pos:pos + 60]
            size = int(header[48:58])
            if header[:16].decode().strip().rstrip('/') == 'data.tar.gz':
                payload = tarfile.open(fileobj=io.BytesIO(data[pos + 60:pos + 60 + size]))
                self.assertTrue(all(m.mtime > 1700000000 for m in payload.getmembers()))
            pos += 60 + size + size % 2

    def test_packages(self):
        import runpy
        import shutil
        import subprocess
        build = runpy.run_path(str(ROOT / 'build' / 'build.py'))
        out = Path(tempfile.mkdtemp(prefix='zum-out-'))
        build['build_deb'].__globals__['OUT'] = out
        scripts, files = self.deb_members(build['build_deb']())
        self.assertEqual(build['build_deb']().name, 'zum.deb')
        self.assertIn('usr/lib/zum/zum_tui.py', files)
        self.assertIn('usr/lib/systemd/system/zum.service', files)
        self.assertIn('Package: zum\n', scripts['control'])
        self.assertNotIn('Conflicts', scripts['control'])
        self.assertNotIn('zum-gui', ''.join(scripts.values()))
        self.assertNotIn('/dev/tty', scripts['postinst'], 'the installation never opens the form')
        self.assertIn('zum setup', scripts['postinst'])
        self.assertIn('systemctl enable --now zum.service', scripts['postinst'])
        self.assertIn('systemctl try-restart zum.service', scripts['postinst'])
        self.assertIn('systemctl disable --now zum.service', scripts['prerm'])
        self.assertIn('rm -rf /usr/lib/zum/__pycache__', scripts['postinst'])
        self.assertIn('/usr/lib/zum/__pycache__', scripts['postrm'])
        self.assertTrue(files['usr/bin/zum'].startswith(b'#!/usr/bin/python3 -IB\n'), 'no bytecode cache')
        for name in ('postinst', 'prerm', 'postrm'):
            self.assertNotIn('@', scripts[name])
            subprocess.run(['sh', '-n'], input=scripts[name].encode(), check=True)
        if shutil.which('rpmbuild'):
            path = build['build_rpm']()
            query = lambda *a: subprocess.run(['rpm', '-qp', *a, str(path)], stdout=subprocess.PIPE,
                                              universal_newlines=True, check=True).stdout
            self.assertEqual(path.name, 'zum.rpm')
            self.assertEqual(query('--qf', '%{NAME}'), 'zum')
            self.assertEqual(query('--conflicts').strip(), '')
            self.assertIn('/usr/lib/zum/zum_tui.py', query('-l'))
            self.assertNotIn('/dev/tty', query('--scripts'))
        shutil.rmtree(out)

    def test_setup_command(self):
        """zum setup opens the form; zum configure and zum -gui are gone."""
        self.assertIn('zum setup', zum_cli.USAGE)
        self.assertNotIn('configure', zum_cli.USAGE)
        self.assertNotIn('-gui', zum_cli.USAGE)
        with mock.patch.object(zum_cli, 'cmd_setup', return_value=0) as setup:
            self.assertEqual(zum_cli.main(['setup']), 0)
        setup.assert_called_once()
        for gone in ('configure', '-gui'):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(zum_cli.main([gone]), 2)


class Repository(unittest.TestCase):
    LISTING = b'<a href="6.5/">6.5/</a> <a href="7.0/">7.0/</a> <a href="7.4/">7.4/</a> <a href="8.0/">8.0/</a> <a href="8.1/">8.1/</a>'

    def system(self, ident, version):
        path = WORK / 'os-release'
        path.write_text('ID=%s\nVERSION_ID="%s"\n' % (ident, version))
        return mock.patch.object(zum_repo, 'OS_RELEASE', path)

    def test_newest_skips_versions_without_release(self):
        seen = []
        exists = lambda url: seen.append(url) or '/8.0/' in url
        with self.system('debian', '13'), mock.patch.object(zum_repo, 'fetch', return_value=self.LISTING), \
                mock.patch.object(zum_repo, 'exists', side_effect=exists):
            zabbix, url = zum_repo.newest()
        self.assertEqual(zabbix, '8.0')
        self.assertTrue(seen[0].startswith(zum_repo.BASE + '8.1/'), 'newest version is tried first')
        self.assertEqual(url, zum_repo.BASE + '8.0/release/debian/pool/main/z/zabbix-release/'
                              'zabbix-release_latest_8.0%2Bdebian13_all.deb')

    def test_urls(self):
        cases = {('ubuntu', '24.04'): 'release/ubuntu/pool/main/z/zabbix-release/zabbix-release_latest_8.0%2Bubuntu24.04_all.deb',
                 ('almalinux', '10.1'): 'release/alma/10/noarch/zabbix-release-latest-8.0.el10.noarch.rpm',
                 ('rocky', '9.6'): 'release/rocky/9/noarch/zabbix-release-latest-8.0.el9.noarch.rpm',
                 ('rhel', '8.10'): 'release/rhel/8/noarch/zabbix-release-latest-8.0.el8.noarch.rpm'}
        for (ident, version), tail in cases.items():
            with self.system(ident, version):
                self.assertEqual(zum_repo.release_url('8.0', *zum_repo.system()), zum_repo.BASE + '8.0/' + tail)
        with self.system('arch', ''):
            self.assertRaises(common.ZumError, zum_repo.system)

    def test_existing_repository_is_kept(self):
        with mock.patch.object(zum_repo, 'installed_release', return_value='1:8.0-1'), \
                mock.patch.object(zum_repo, 'newest') as newest, contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(zum_repo.ensure())
        newest.assert_not_called()

    def test_agent_install_adds_repository_first(self):
        reset()
        calls = []

        def run(command, **kwargs):
            calls.append(command[:2])
            (WORK / 'zabbix').mkdir(exist_ok=True)
            (WORK / 'zabbix' / 'zabbix_agent2.conf').write_text('Server=127.0.0.1\n')
            return mock.Mock(returncode=0)
        with mock.patch.object(common, 'package_kind', return_value='deb'), \
                mock.patch.object(zum_repo, 'ensure', side_effect=lambda: calls.append('repo')), \
                mock.patch.object(zum_agent.subprocess, 'run', side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()):
            zum_agent.install()
        self.assertEqual(calls[0], 'repo')
        self.assertEqual(calls[1], ['apt-get', 'install'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
