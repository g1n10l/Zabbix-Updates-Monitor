"""Zabbix agent mode: install the agent when missing and configure it for zum."""
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import zum_common as common

ZABBIX_ETC = Path(os.environ.get('ZUM_ZABBIX_ETC', '/etc/zabbix'))
AGENTS = (('zabbix-agent2', 'zabbix_agent2.conf', 'zabbix-agent2.service'),
          ('zabbix-agent', 'zabbix_agentd.conf', 'zabbix-agent.service'))
INCLUDE_FILE = ZABBIX_ETC / 'zum-agent.conf'
# Shell builtins only: under SELinux the agent may not run other programs.
USER_PARAMETER = ('# Installed by zum (Zabbix Updates Monitor); removed with the package.\n'
                  'UserParameter=zum.raw,if [ -r /run/zum/state.json ]; then IFS= read -r data < /run/zum/state.json; '
                  "printf '%s\\n' \"$data\"; else printf '%s\\n' '{\"valid\":0,\"checked_at\":0}'; fi\n")
SELINUX_PATH = '/run/zum(/.*)?'


def selinux_label():
    """Give /run/zum the label of /run/zabbix so the confined agent can read it (RHEL)."""
    if not Path('/sys/fs/selinux/enforce').exists() or not shutil.which('semanage'):
        return
    result = subprocess.run(['matchpathcon', '-n', '/run/zabbix'], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, universal_newlines=True, check=False)
    parts = result.stdout.strip().split(':')
    label = parts[2] if len(parts) > 2 else ''
    if label and label != 'var_run_t':
        listed = subprocess.run(['semanage', 'fcontext', '-l', '-C'], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, universal_newlines=True, check=False).stdout
        action = '-m' if SELINUX_PATH in listed else '-a'
        subprocess.run(['semanage', 'fcontext', action, '-t', label, SELINUX_PATH], check=False)
    subprocess.run(['restorecon', '-RF', '/run/zum'], check=False)
RPM_LOCK = Path('/var/lib/rpm/.rpm.lock')


def find_agent():
    """(package, config path, service) of the installed agent, agent2 first, or None."""
    for package, config, service in AGENTS:
        path = ZABBIX_ETC / config
        if path.is_file():
            return package, path, service
    return None


def installed():
    return find_agent() is not None


def wait_for_package_manager(kind, timeout=900):
    """Wait until the package installation that started us (dpkg/rpm) has finished."""
    deadline = time.monotonic() + timeout
    if kind == 'deb':
        import zum_check
        while not zum_check.apt_locks_free():
            if time.monotonic() > deadline:
                raise common.ZumError('The package manager is still busy')
            time.sleep(5)
        return
    while RPM_LOCK.exists():
        with RPM_LOCK.open('r') as lock:
            try:
                fcntl.lockf(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return
            except OSError:
                pass
        if time.monotonic() > deadline:
            raise common.ZumError('The package manager is still busy')
        time.sleep(5)


def install(wait=False):
    """Add the newest Zabbix repository, then install zabbix-agent2 (or zabbix-agent)."""
    if installed():
        return find_agent()
    kind = common.package_kind()
    if wait:
        wait_for_package_manager(kind)
    import zum_repo
    try:  # the newest official repository first; on failure try the configured ones
        zum_repo.ensure()
    except (common.ZumError, OSError, subprocess.SubprocessError) as exc:
        print('Warning: cannot add the Zabbix repository (%s); trying the configured repositories.' % exc,
              flush=True)
    errors = []
    for package, _, service in AGENTS:
        if kind == 'deb':
            command = ['apt-get', 'install', '-y', '-q', '-o', 'DPkg::Lock::Timeout=600', package]
            env = dict(os.environ, DEBIAN_FRONTEND='noninteractive')
        else:
            command = ['dnf', 'install', '-y', '-q', package]
            env = dict(os.environ)
        print('Installing %s ...' % package, flush=True)
        result = subprocess.run(command, env=env)
        if result.returncode == 0 and installed():
            subprocess.run(['systemctl', 'enable', service], check=False)
            return find_agent()
        errors.append(package)
    raise common.ZumError('Cannot install %s. Add the Zabbix repository (repo.zabbix.com) and run '
                          '"zum set communication zabbix-agent" again.' % ' / '.join(errors))


def schedule_install():
    """Called from a package script: dpkg/rpm still hold their lock, so install after they finish."""
    if shutil.which('systemd-run') and Path('/run/systemd/system').exists():
        result = subprocess.run(['systemd-run', '--quiet', '--unit=zum-agent-install', '--on-active=20',
                                 common.CLI, 'agent-install', '--wait'], check=False,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            return True
    return False


def read_option(path, name):
    value = None
    for line in Path(path).read_text(encoding='utf-8', errors='replace').splitlines():
        match = re.match(r'^\s*' + re.escape(name) + r'\s*=(.*)$', line)
        if match:
            value = match.group(1).strip()
    return value


def set_options(path, options):
    """Set Key=Value lines in place (keeps owner and mode); a backup is kept once."""
    path = Path(path)
    text = path.read_text(encoding='utf-8', errors='replace')
    backup = path.with_name(path.name + '.zum-backup')
    if not backup.exists():
        shutil.copy2(str(path), str(backup))
    lines = text.splitlines()
    for name, value in options.items():
        pattern = re.compile(r'^\s*' + re.escape(name) + r'\s*=')
        found = False
        result = []
        for line in lines:
            if pattern.match(line):
                if not found:
                    result.append('%s=%s' % (name, value))
                    found = True
                continue  # duplicates would make the agent refuse to start
            result.append(line)
        if not found:
            result.append('%s=%s' % (name, value))
        lines = result
    new = '\n'.join(lines) + '\n'
    if new != text:
        with path.open('w', encoding='utf-8') as stream:  # same inode: owner/mode stay
            stream.write(new)
        return True
    return False


def ensure_include(path):
    common.atomic_write(INCLUDE_FILE, USER_PARAMETER, 0o644)
    line = 'Include=' + str(INCLUDE_FILE)
    text = Path(path).read_text(encoding='utf-8', errors='replace')
    if line not in text.splitlines():
        with Path(path).open('a', encoding='utf-8') as stream:
            stream.write(('' if text.endswith('\n') or not text else '\n') + line + '\n')
        return True
    return False


def remove_include():
    for _, config, _ in AGENTS:
        path = ZABBIX_ETC / config
        if not path.is_file():
            continue
        line = 'Include=' + str(INCLUDE_FILE)
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        if line in lines:
            with path.open('w', encoding='utf-8') as stream:
                stream.write('\n'.join(l for l in lines if l != line) + '\n')
    if INCLUDE_FILE.exists():
        INCLUDE_FILE.unlink()


def configure(config, changed):
    """Write the UserParameter and the changed connection options; restart the agent."""
    agent = find_agent()
    if agent is None:
        raise common.ZumError('Zabbix agent is not installed')
    _, path, service = agent
    config = common.effective(config)
    options = {}
    if 'server' in changed and config['server']:
        options['Server'] = config['server']
        options['ServerActive'] = config['server']
    if 'hostname' in changed:
        options['Hostname'] = config['hostname']
    if 'port' in changed:
        options['ListenPort'] = str(config['port'])
    modified = ensure_include(path)
    selinux_label()
    if options:
        modified = set_options(path, options) or modified
    if modified and Path('/run/systemd/system').exists():
        subprocess.run(['systemctl', 'restart', service], check=False)
    return path, service
