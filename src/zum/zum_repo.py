"""Add the newest official Zabbix repository (repo.zabbix.com) before installing the agent."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import urllib.error
import urllib.request

import zum_common as common

BASE = 'https://repo.zabbix.com/zabbix/'
OS_RELEASE = Path(os.environ.get('ZUM_OS_RELEASE', '/etc/os-release'))
# os-release ID -> directory name in repo.zabbix.com
DISTROS = {'debian': 'debian', 'ubuntu': 'ubuntu', 'rhel': 'rhel', 'almalinux': 'alma',
           'rocky': 'rocky', 'ol': 'oracle', 'centos': 'centos'}
TIMEOUT = 20


def os_release():
    values = {}
    for line in OS_RELEASE.read_text(encoding='utf-8').splitlines():
        if '=' in line and not line.startswith('#'):
            key, value = line.split('=', 1)
            words = shlex.split(value)
            values[key] = words[0] if words else ''
    return values


def system():
    """(directory in repo.zabbix.com, version as used in package names, package kind)."""
    release = os_release()
    distro = DISTROS.get(release.get('ID', ''))
    if not distro:
        for like in release.get('ID_LIKE', '').split():
            if like in ('rhel', 'centos', 'fedora'):
                distro = 'rhel'
                break
    version = release.get('VERSION_ID', '')
    if not distro or not re.fullmatch(r'\d+(\.\d+)?', version):
        raise common.ZumError('No Zabbix repository for this system (%s %s)'
                              % (release.get('ID', '?'), version or '?'))
    if distro in ('debian', 'ubuntu'):
        return distro, version.split('.')[0] if distro == 'debian' else version, 'deb'
    return distro, version.split('.')[0], 'rpm'


def fetch(url, limit=1024 * 1024):
    request = urllib.request.Request(url, headers={'User-Agent': 'zum/' + common.VERSION})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.read(limit)


def exists(url):
    request = urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'zum/' + common.VERSION})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status == 200
    except urllib.error.HTTPError:
        return False


def versions():
    """Zabbix versions listed on repo.zabbix.com, newest first."""
    try:
        text = fetch(BASE).decode('utf-8', 'replace')
    except (OSError, ValueError) as exc:
        raise common.ZumError('Cannot reach repo.zabbix.com: %s' % exc) from None
    found = {tuple(int(x) for x in v.split('.')) for v in re.findall(r'href="(\d+\.\d+)/"', text)}
    return ['%d.%d' % v for v in sorted(found, reverse=True)]


def release_url(zabbix, distro, version, kind):
    root = '%s%s/release/%s/' % (BASE, zabbix, distro)
    if kind == 'deb':
        return root + 'pool/main/z/zabbix-release/zabbix-release_latest_%s%%2B%s%s_all.deb' % (zabbix, distro, version)
    return root + '%s/noarch/zabbix-release-latest-%s.el%s.noarch.rpm' % (version, zabbix, version)


def newest():
    """(Zabbix version, URL of its zabbix-release package) for this system."""
    distro, version, kind = system()
    for zabbix in versions():
        # Development versions have no release directory, so they are skipped here.
        url = release_url(zabbix, distro, version, kind)
        if exists(url):
            return zabbix, url
    raise common.ZumError('repo.zabbix.com has no zabbix-release package for %s %s' % (distro, version))


def installed_release():
    """Version of the installed zabbix-release package, or '' when none."""
    kind = common.package_kind()
    if kind == 'deb':
        command = ['dpkg-query', '-W', '-f', '${db:Status-Abbrev} ${Version}', 'zabbix-release']
    else:
        command = ['rpm', '-q', '--qf', 'ii %{VERSION}-%{RELEASE}', 'zabbix-release']
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
    words = result.stdout.split()
    return words[-1] if result.returncode == 0 and words and words[0].startswith('ii') else ''


def exclude_epel():
    """Zabbix documents excluding zabbix* from EPEL, whose packages would replace the official ones."""
    repo = Path('/etc/yum.repos.d/epel.repo')
    if repo.exists() and 'zabbix' not in repo.read_text(errors='replace'):
        subprocess.run(['dnf', 'config-manager', '--save', '--setopt=epel.excludepkgs=zabbix*'], check=False)


def ensure():
    """Install the newest zabbix-release unless a Zabbix repository is already configured."""
    current = installed_release()
    if current:
        print('Zabbix repository already configured (zabbix-release %s).' % current, flush=True)
        return None
    zabbix, url = newest()
    print('Adding the Zabbix %s repository: %s' % (zabbix, url.replace('%2B', '+')), flush=True)
    kind = common.package_kind()
    with tempfile.TemporaryDirectory(prefix='zum-repo-') as work:
        path = Path(work) / url.rsplit('/', 1)[1].replace('%2B', '+')
        try:
            path.write_bytes(fetch(url, 16 * 1024 * 1024))
        except (OSError, ValueError) as exc:
            raise common.ZumError('Cannot download %s: %s' % (url, exc)) from None
        if kind == 'deb':
            subprocess.run(['dpkg', '-i', str(path)], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['apt-get', '-q', '-o', 'DPkg::Lock::Timeout=600', 'update'], check=True,
                           stdout=subprocess.DEVNULL, env=dict(os.environ, DEBIAN_FRONTEND='noninteractive'))
        else:
            subprocess.run(['rpm', '-U', '--quiet', str(path)], check=True)
            exclude_epel()
            subprocess.run(['dnf', '-q', 'makecache'], check=False)
    return zabbix
