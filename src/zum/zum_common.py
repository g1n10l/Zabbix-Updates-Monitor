"""Shared constants, configuration and scheduling for Zabbix Updates Monitor (zum)."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile

VERSION = '0.1.0-20'
NAME = 'Zabbix Updates Monitor'
GITHUB_REPO = 'g1n10l/Zabbix-Updates-Monitor'

ETC = Path(os.environ.get('ZUM_ETC', '/etc/zum'))
CONFIG = ETC / 'zum.conf'
TOKEN_FILE = ETC / 'github-token'
RUN = Path(os.environ.get('ZUM_RUN', '/run/zum'))
STATE = RUN / 'state.json'
PACKAGES = RUN / 'packages.json'
SENDER_STATUS = RUN / 'sender.json'
# The last good state, kept over a reboot (/run is not).
SAVED = Path(os.environ.get('ZUM_VAR', '/var/lib/zum')) / 'state.json'
LATEST = SAVED.parent / 'github.json'  # the last zum version seen on GitHub
HOSTNAME_FILE = Path(os.environ.get('ZUM_HOSTNAME_FILE', '/etc/hostname'))
SERVICE = 'zum.service'
PACKAGE_DB = {'deb': (Path('/var/lib/dpkg/status'), Path('/var/lib/apt/extended_states')),
              'rpm': (Path('/var/lib/rpm/rpmdb.sqlite'), Path('/var/lib/rpm/Packages'))}
CLI = '/usr/bin/zum'

COMMUNICATIONS = ('agent', 'trap')
DEFAULT_PORTS = {'agent': 10050, 'trap': 10051}
# Updates status interval -> seconds; zum.service runs the checks.
INTERVALS = {'1h': 3600, '6h': 6 * 3600, '12h': 12 * 3600, '1d': 86400,
             '5d': 5 * 86400, '15d': 15 * 86400, '30d': 30 * 86400}
# How often zum looks for a new version of itself -> hours.
UPDATE_CHECKS = {'12h': 12, '24h': 24, '48h': 48}
DEFAULTS = {
    'communication': 'trap',
    'hostname': '',
    'server': '',
    'port': '',
    'interval': '1d',
    'auto_upgrade': 'no',
    'update_check': '12h',
}
KEYS = tuple(DEFAULTS)
HOSTNAME = re.compile(r'[A-Za-z0-9._ -]{1,128}')


class ZumError(Exception):
    """An error reported to the user without a traceback."""


def version_code(version=VERSION):
    """0.1.0-1 -> 10001; the Zabbix template carries the same number."""
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)-(\d+)', version.strip())
    if not match:
        raise ZumError('Invalid version: ' + version)
    major, minor, patch, revision = (int(x) for x in match.groups())
    return major * 1000000 + minor * 10000 + patch * 100 + revision


def atomic_write(path, text, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def restore_context(path):
    """Label a file for SELinux when the tools are present (the agent reads /run/zum)."""
    tool = Path('/usr/sbin/restorecon')
    if Path('/sys/fs/selinux/enforce').exists() and tool.exists():
        subprocess.run([str(tool), str(path)], check=False)


def write_json(path, value):
    atomic_write(path, json.dumps(value, separators=(',', ':'), ensure_ascii=False) + '\n')
    restore_context(path)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def system_hostname():
    try:
        name = HOSTNAME_FILE.read_text(encoding='utf-8').split()[0].strip()
    except (OSError, IndexError):
        name = ''
    return name or socket.gethostname()


def default_port(communication):
    return DEFAULT_PORTS.get(communication, DEFAULT_PORTS['trap'])


def validate_ip(value):
    """Accept exactly four decimal octets (IPv4)."""
    parts = value.strip().split('.')
    if len(parts) != 4 or not all(p.isdigit() and len(p) <= 3 and int(p) <= 255 for p in parts):
        raise ZumError('Invalid IPv4 address: ' + value)
    return str(ipaddress.IPv4Address('.'.join(str(int(p)) for p in parts)))


def validate_port(value):
    text = str(value).strip()
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise ZumError('Invalid port: ' + text + ' (1-65535)')
    return int(text)


def normalize_communication(value):
    value = value.strip().lower()
    aliases = {'zabbix-agent': 'agent', 'zabbix_agent': 'agent', 'agent': 'agent',
               'trap': 'trap', 'trapper': 'trap'}
    if value not in aliases:
        raise ZumError('Communication must be zabbix-agent or trap')
    return aliases[value]


def validate_update_check(value):
    """'24h', '24 h' or '24' -> '24h'."""
    text = ''.join(str(value).lower().split())
    if text.isdigit():
        text += 'h'
    if text not in UPDATE_CHECKS:
        raise ZumError('ZUM update check must be one of: ' + ', '.join(UPDATE_CHECKS))
    return text


def validate_hostname(value):
    value = value.strip()
    if not HOSTNAME.fullmatch(value):
        raise ZumError('Invalid hostname: ' + value)
    return value


def load_config(path=None):
    path = Path(path or CONFIG)
    data = dict(DEFAULTS)
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return data
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = (part.strip() for part in line.split('=', 1))
        if key in DEFAULTS:
            data[key] = value
    return data


def effective(config):
    """Values with defaults applied: port by communication; an empty hostname is the name
    of this host from /etc/hostname, read every time (it follows a rename)."""
    result = dict(config)
    result['communication'] = normalize_communication(config.get('communication') or 'trap')
    result['hostname'] = config.get('hostname') or system_hostname()
    result['port'] = int(config['port']) if str(config.get('port', '')).isdigit() else default_port(result['communication'])
    if result.get('interval') not in INTERVALS:
        result['interval'] = DEFAULTS['interval']
    if result.get('update_check') not in UPDATE_CHECKS:
        result['update_check'] = DEFAULTS['update_check']
    result['auto_upgrade'] = 'yes' if str(config.get('auto_upgrade', '')).lower() in ('yes', '1', 'true', 'on') else 'no'
    return result


def save_config(config, path=None):
    path = Path(path or CONFIG)
    lines = ['# Zabbix Updates Monitor (zum) configuration.',
             '# Change it with "zum set ..." or "zum setup"; package upgrades keep this file.']
    for key in KEYS:
        lines.append('%s=%s' % (key, config.get(key, DEFAULTS[key])))
    atomic_write(path, '\n'.join(lines) + '\n', 0o644)


def host_spread(modulo, salt=''):
    """A stable per-host number so that hosts do not all run at the same minute."""
    try:
        identity = Path('/etc/machine-id').read_text().strip()
    except OSError:
        identity = ''
    digest = hashlib.sha256((salt + socket.gethostname() + identity).encode()).hexdigest()
    return int(digest, 16) % modulo


def next_slot(after, period, salt):
    """The first time after `after` that belongs to this host. Every host has its own fixed place
    in the period, so that many hosts do not ask the repositories or GitHub together."""
    return after - (after - host_spread(period, salt)) % period + period


def interval_seconds(interval):
    return INTERVALS.get(interval, INTERVALS[DEFAULTS['interval']])


def stamp(value):
    import time
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(value)) if value else 'never'


def package_kind():
    """deb or rpm, from the package database of this system."""
    if Path('/var/lib/dpkg/status').is_file():
        return 'deb'
    if Path('/usr/bin/rpm').exists() or Path('/bin/rpm').exists():
        return 'rpm'
    raise ZumError('Unsupported system: neither dpkg nor rpm found')
