"""Check pending package updates (APT or DNF) and whether the host needs a reboot."""
import fcntl
import os
from pathlib import Path
import re
import subprocess
import time

import zum_common as common

APT_LOCKS = (Path('/var/lib/apt/lists/lock'), Path('/var/lib/dpkg/lock-frontend'), Path('/var/lib/dpkg/lock'))
LOCK_WAIT = 600
DEB_KERNEL = re.compile(r'^linux-(image|headers|modules|modules-extra|signed-image|unsigned|tools|cloud-tools|kbuild|libc-dev|generic|virtual|aws|azure|gcp|kvm|oem|raspi|lowlatency|hwe)(-|$)')
RPM_KERNEL = re.compile(r'^kernel(?:-|$)')
RPM_PACKAGE = re.compile(r'^[A-Za-z0-9_+.-]+\.[A-Za-z0-9_]+$')
REBOOT_MARKER = Path('/run/reboot-required')
BOOT_DIR = Path('/boot')
DNF = Path('/usr/bin/dnf')
GROUPS = ('regular', 'security', 'kernel')
# What apt autoremove / dnf autoremove would remove: packages, and versions of old kernels.
REMOVALS = ('autoremove', 'old_kernels')
KERNEL_VERSION = re.compile(r'-(\d+(?:\.\d+)+(?:\+[A-Za-z0-9.]+)?(?:-\d+)?)(?=-|$)')


# --- APT (Debian, Ubuntu) -------------------------------------------------

def apt_locks_free():
    for path in APT_LOCKS:
        try:
            lock = path.open('r+')
        except (FileNotFoundError, PermissionError):
            continue
        with lock:
            try:
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                return False
    return True


def wait_for_apt(timeout=LOCK_WAIT):
    deadline = time.monotonic() + timeout
    while not apt_locks_free():
        if time.monotonic() >= deadline:
            raise common.ZumError('Another package manager is still holding the APT lock')
        time.sleep(5)


def classify_deb(name, archives):
    if DEB_KERNEL.match(name):
        return 'kernel'
    if any((archive or '').lower().endswith('-security') for archive in archives):
        return 'security'
    return 'regular'


def removals_deb(names):
    """Split the packages of apt autoremove: one kernel version is several packages (image,
    headers, modules, ...), so kernels are counted by version."""
    result = {group: set() for group in REMOVALS}
    for name in names:
        version = KERNEL_VERSION.search(name) if DEB_KERNEL.match(name) else None
        if version:
            result['old_kernels'].add(version.group(1))
        else:
            result['autoremove'].add(name)
    return {group: sorted(result[group]) for group in REMOVALS}


def removable_deb(cache, hold):
    """Names of the installed packages apt autoremove would remove (it leaves held ones)."""
    return [p.name for p in cache if p.is_installed and p.is_auto_removable and p._pkg.selected_state != hold]


def check_apt(refresh=True):
    env = dict(os.environ, LC_ALL='C', DEBIAN_FRONTEND='noninteractive')
    if refresh:
        wait_for_apt()
        subprocess.run(['apt-get', '-q', '-o', 'APT::Update::Error-Mode=any', '-o', 'Acquire::Retries=2',
                        '-o', 'DPkg::Lock::Timeout=%d' % LOCK_WAIT, 'update'],
                       check=True, timeout=900, env=env, stdout=subprocess.DEVNULL)
    wait_for_apt()
    import apt  # python3-apt; only on Debian-based systems
    import apt_pkg
    cache = apt.Cache()
    # Before the upgrade plan below, which changes what is needed.
    removals = removals_deb(removable_deb(cache, apt_pkg.SELSTATE_HOLD))
    # The full-upgrade plan includes new kernel packages; nothing is installed.
    cache.upgrade(dist_upgrade=True)
    result = {group: [] for group in GROUPS}
    for package in cache.get_changes():
        if package.candidate is None:
            continue
        if not (package.marked_upgrade or package.marked_install or getattr(package, 'marked_downgrade', False)):
            continue
        group = classify_deb(package.name, [o.archive for o in package.candidate.origins])
        result[group].append(package.name + ' ' + package.candidate.version)
    result.update(removals)
    return result


# --- DNF (Red Hat, AlmaLinux, Rocky Linux) --------------------------------

def dnf(*args):
    return subprocess.run([str(DNF), '-q', '--setopt=skip_if_unavailable=False', *args],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=900, env=dict(os.environ, LC_ALL='C')).stdout


def rpm_names(output):
    names = set()
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        if not RPM_PACKAGE.fullmatch(line):
            raise common.ZumError('Unexpected DNF output: ' + line[:200])
        names.add(line)
    return names


def removals_rpm(output):
    """Split 'name.arch version-release' lines of the packages dnf autoremove would remove."""
    result = {group: set() for group in REMOVALS}
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) != 2 or not RPM_PACKAGE.fullmatch(fields[0]):
            raise common.ZumError('Unexpected DNF output: ' + line.strip()[:200])
        if RPM_KERNEL.match(fields[0].rsplit('.', 1)[0]):
            result['old_kernels'].add(fields[1])
        else:
            result['autoremove'].add(fields[0])
    return {group: sorted(result[group]) for group in REMOVALS}


def check_dnf(refresh=True):
    if not refresh:
        try:  # -C: only the metadata already on this host, nothing is downloaded
            return query_dnf('-C')
        except subprocess.CalledProcessError:
            pass  # no metadata yet
    dnf('makecache', '--refresh')
    return query_dnf()


def query_dnf(*options):
    fmt = '%{name}.%{arch}\n'
    updates = rpm_names(dnf(*options, 'repoquery', '--upgrades', '--latest-limit=1', '--qf', fmt))
    security = rpm_names(dnf(*options, 'repoquery', '--upgrades', '--latest-limit=1', '--security', '--qf', fmt)) & updates
    kernel = {p for p in updates if RPM_KERNEL.match(p.rsplit('.', 1)[0])}
    removals = removals_rpm(dnf(*options, 'repoquery', '--unneeded', '--qf', '%{name}.%{arch} %{version}-%{release}\n'))
    return {'regular': sorted(updates - security - kernel), 'security': sorted(security - kernel),
            'kernel': sorted(kernel), **removals}


# --- Reboot ---------------------------------------------------------------

def kernel_update_pending():
    """1 when /boot holds a newer kernel of the running flavour, 0 when not, 2 unknown."""
    try:
        running = os.uname().release
        match = re.fullmatch(r'\d+(?:\.\d+)+(?:[+~.][0-9a-zA-Z.]+)?(?:-\d+)?(-[a-zA-Z][a-zA-Z0-9_-]*)', running)
        if match:
            suffix = match.group(1)
            same = lambda v: bool(re.fullmatch(r'\d+(?:\.\d+)+(?:[+~.][0-9a-zA-Z.]+)?(?:-\d+)?' + re.escape(suffix), v))
        else:
            match = re.fullmatch(r'\d+(?:\.\d+)+-\d+[a-zA-Z0-9_.+-]*\.(x86_64|aarch64|ppc64le|s390x)', running)
            if not match:
                return 2
            suffix = '.' + match.group(1)
            same = lambda v: v.endswith(suffix) and bool(re.fullmatch(r'\d[0-9a-zA-Z_.+-]*', v))
        images = [p.name[len('vmlinuz-'):] for p in BOOT_DIR.glob('vmlinuz-*') if p.is_file()]
        images = [v for v in images if same(v)]
        if not images:
            return 2
        versions = sorted(set(images + [running]))
        ordered = subprocess.run(['sort', '-V'], input='\n'.join(versions) + '\n', stdout=subprocess.PIPE,
                                 universal_newlines=True, check=True, timeout=10,
                                 env=dict(os.environ, LC_ALL='C')).stdout.split()
        return int(ordered[-1] != running)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 2


def reboot_marker(kind):
    """1 when the package system asks for a reboot, 0 when not, 2 unknown."""
    if kind == 'deb':
        return int(REBOOT_MARKER.is_file())
    if not DNF.exists():
        return 2
    try:
        result = subprocess.run([str(DNF), '-q', '--disablerepo=*', 'needs-restarting', '-r'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                                timeout=60, env=dict(os.environ, LC_ALL='C'))
    except (OSError, subprocess.SubprocessError):
        return 2
    if result.returncode == 0:
        return 0
    if result.returncode == 1 and 'reboot is required' in result.stdout.lower():
        return 1
    return 2


def reboot_status(kind):
    marker = reboot_marker(kind)
    kernel = kernel_update_pending()
    reasons = []
    if marker == 1:
        reasons.append('/run/reboot-required' if kind == 'deb' else 'needs-restarting')
    if kernel == 1:
        reasons.append('newer kernel installed')
    if reasons:
        return 1, ', '.join(reasons)
    if marker == 2 and kernel == 2:
        return 2, 'unknown'
    return 0, ''


# --- State ----------------------------------------------------------------

def version_key(value):
    return [int(x) for x in re.findall(r'\d+', value)]


def github_version(previous):
    """Latest zum release on GitHub (for the Zabbix upgrade triggers), '' if never known. The
    service looks every 12, 24 or 48 hours; a check asks GitHub only when no version is known yet."""
    known = (common.read_json(common.LATEST) or {}).get('version') or previous.get('github_version')
    if known:
        return max(known, common.VERSION, key=version_key)
    try:
        import zum_upgrade
        return zum_upgrade.latest()[0]
    except Exception:
        return ''


def run(refresh=True, config=None):
    """Run a check, write /run/zum/state.json and packages.json, return the state."""
    config = common.effective(config or common.load_config())
    # After a reboot only the saved copy is left. Without it a failed check would report 0 updates
    # and close problems of packages that are still waiting.
    previous = common.read_json(common.STATE) or common.read_json(common.SAVED) or {}
    state = {
        'zum_version': common.VERSION, 'version_code': common.version_code(),
        'communication': config['communication'], 'interval': config['interval'],
        'interval_seconds': common.interval_seconds(config['interval']),
        'regular': previous.get('regular', 0), 'security': previous.get('security', 0),
        'kernel': previous.get('kernel', 0), 'autoremove': previous.get('autoremove', 0),
        'old_kernels': previous.get('old_kernels', 0), 'reboot_required': 2, 'reboot_reason': '',
        'checked_at': previous.get('checked_at', 0), 'valid': 0, 'error': '',
        # The last check that also refreshed the repository metadata.
        'full_checked_at': previous.get('full_checked_at', previous.get('checked_at', 0)),
    }
    try:
        kind = common.package_kind()
        packages = check_apt(refresh) if kind == 'deb' else check_dnf(refresh)
        state.update({group: len(packages[group]) for group in GROUPS + REMOVALS})
        state['reboot_required'], state['reboot_reason'] = reboot_status(kind)
        state.update(valid=1, checked_at=int(time.time()))
        if refresh:
            state['full_checked_at'] = state['checked_at']
        common.write_json(common.PACKAGES, packages)
    except Exception as exc:  # keep the previous counts; checked_at stays old
        state['error'] = (str(exc) or exc.__class__.__name__)[:400]
        try:
            state['reboot_required'], state['reboot_reason'] = reboot_status(common.package_kind())
        except common.ZumError:
            pass
    latest = github_version(previous)
    if latest:  # left out when unknown: the template then shows its own version
        state['github_version'] = latest
    common.RUN.mkdir(mode=0o755, parents=True, exist_ok=True)
    common.write_json(common.STATE, state)
    if state['valid']:
        try:
            common.SAVED.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            common.write_json(common.SAVED, state)
        except OSError:  # e.g. a full disk: the report itself must still go out
            pass
    return state
