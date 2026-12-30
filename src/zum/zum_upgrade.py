"""Check GitHub for a newer zum release and install it (zum.deb or zum.rpm)."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import zum_common as common

API = 'https://api.github.com/repos/' + common.GITHUB_REPO  # only with a token (private repository)
WEB = 'https://github.com/' + common.GITHUB_REPO
SUMS = 'SHA256SUMS'
LIMIT = 64 * 1024 * 1024


def parse_version(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)-(\d+)', value.strip())
    if not match:
        raise common.ZumError('Invalid release version: ' + value)
    return tuple(int(x) for x in match.groups())


def token():
    value = os.environ.get('ZUM_GITHUB_TOKEN', '').strip()
    if value:
        return value
    path = common.TOKEN_FILE
    if path.exists():
        info = path.stat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o077:
            raise common.ZumError('%s must belong to root with mode 600' % path)
        return path.read_text().strip()
    return ''


class GitHubHTTPError(common.ZumError):
    def __init__(self, code):
        super().__init__('GitHub HTTP %s' % code)
        self.code = code


class Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != 'https':
            raise common.ZumError('Refused a redirect without HTTPS')
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:  # signed asset URLs must not receive the token
            new.remove_header('Authorization')
        return new


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def redirect_target(url, timeout=15):
    """Where a page redirects to, '' when it does not."""
    request = urllib.request.Request(url, headers={'User-Agent': 'zum/' + common.VERSION}, method='HEAD')
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout):
            return ''
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            return exc.headers.get('Location') or ''
        raise GitHubHTTPError(exc.code) from None
    except (OSError, ValueError) as exc:
        raise common.ZumError('Cannot reach GitHub: %s' % exc) from None


def fetch(url, binary=False, timeout=15):
    headers = {'User-Agent': 'zum/' + common.VERSION,
               'Accept': 'application/octet-stream' if binary else 'application/vnd.github+json'}
    secret = token()
    if secret:
        headers['Authorization'] = 'Bearer ' + secret
    try:
        with urllib.request.build_opener(Redirect()).open(urllib.request.Request(url, headers=headers),
                                                          timeout=60 if binary else timeout) as response:
            data = response.read(LIMIT + 1)
    except urllib.error.HTTPError as exc:
        raise GitHubHTTPError(exc.code) from None
    except (OSError, ValueError) as exc:
        raise common.ZumError('Cannot reach GitHub: %s' % exc) from None
    if len(data) > LIMIT:
        raise common.ZumError('GitHub response too large')
    return data


def latest_web():
    """The latest release from the redirect of the public release page. The GitHub API allows only
    60 anonymous requests an hour per public address, which many hosts behind one address exceed."""
    try:
        target = redirect_target(WEB + '/releases/latest')
    except GitHubHTTPError as exc:
        if exc.code != 404:
            raise
        raise common.ZumError('GitHub repository %s is not accessible (private repository: put a token '
                              'with Contents: read in %s)' % (common.GITHUB_REPO, common.TOKEN_FILE)) from None
    start = WEB + '/releases/tag/'
    if not target.startswith(start):
        raise common.ZumError('No zum release published on GitHub yet (%s/releases)' % WEB)
    tag = urllib.parse.unquote(target[len(start):])
    version = tag.lstrip('v')
    parse_version(version)
    return version, {name: '%s/releases/download/%s/%s' % (WEB, tag, name) for name in ('zum.deb', 'zum.rpm', SUMS)}


def latest():
    """Return (version, {asset name: URL}) of the latest GitHub release and remember the version."""
    version, assets = latest_api() if token() else latest_web()
    try:
        common.write_json(common.LATEST, {'version': version, 'at': int(time.time())})
    except OSError:  # not root, or a full disk
        pass
    return version, assets


def latest_api():
    try:
        release = json.loads(fetch(API + '/releases/latest').decode('utf-8'))
    except GitHubHTTPError as exc:
        if exc.code not in (401, 403, 404):
            raise
        # 404 has two causes: no release published yet, or a private repository without a token.
        try:
            fetch(API)
        except GitHubHTTPError:
            raise common.ZumError('GitHub repository %s is not accessible (private repository: put a token '
                                  'with Contents: read in %s)' % (common.GITHUB_REPO, common.TOKEN_FILE)) from None
        raise common.ZumError('No zum release published on GitHub yet (%s/releases)'
                              % ('https://github.com/' + common.GITHUB_REPO)) from None
    version = release.get('tag_name', '').lstrip('v')
    parse_version(version)
    assets = {a.get('name'): a.get('url') for a in release.get('assets', []) if a.get('url', '').startswith(API + '/')}
    return version, assets


def newer_available():
    """(latest version, True when newer than this one) or raises ZumError."""
    version, _ = latest()
    return version, parse_version(version) > parse_version(common.VERSION)


def package_version(path, kind):
    if kind == 'deb':
        fields = [subprocess.check_output(['dpkg-deb', '--field', str(path), f], universal_newlines=True).strip()
                  for f in ('Package', 'Version')]
    else:
        fields = subprocess.check_output(['rpm', '-qp', '--qf', '%{NAME}\n%{VERSION}-%{RELEASE}\n', str(path)],
                                         universal_newlines=True, stderr=subprocess.DEVNULL).split()
    return fields


def upgrade(force=False):
    """Install the latest release when it is newer. Returns the installed version or None."""
    kind = common.package_kind()
    version, assets = latest()
    if not force and parse_version(version) <= parse_version(common.VERSION):
        return None
    name = 'zum.' + kind
    if name not in assets or SUMS not in assets:
        raise common.ZumError('Release %s has no %s or %s' % (version, name, SUMS))
    sums = fetch(assets[SUMS], binary=True).decode('utf-8')
    expected = next((line.split()[0] for line in sums.splitlines()
                     if len(line.split()) == 2 and line.split()[1].lstrip('*') == name), '')
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise common.ZumError('%s has no checksum for %s' % (SUMS, name))
    data = fetch(assets[name], binary=True)
    if hashlib.sha256(data).hexdigest() != expected:
        raise common.ZumError('Checksum mismatch for ' + name)
    with tempfile.TemporaryDirectory(prefix='zum-upgrade-') as work:
        path = Path(work) / name
        path.write_bytes(data)
        if package_version(path, kind) != ['zum', version]:
            raise common.ZumError('Package name or version does not match release ' + version)
        command = ['dpkg', '-i', str(path)] if kind == 'deb' else ['rpm', '-U', '--replacepkgs', str(path)]
        subprocess.run(command, check=True)
    return version
