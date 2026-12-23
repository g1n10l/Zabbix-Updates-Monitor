#!/usr/bin/env python3
"""Build install/zum.deb, zum-gui.deb, zum.rpm, zum-gui.rpm, install/SHA256SUMS and the Zabbix templates.

  python3 build/build.py            both packages
  python3 build/build.py deb|rpm    one package
"""
import gzip
import hashlib
import io
import os
from pathlib import Path
import py_compile
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / 'src'
OUT = ROOT / 'install'
sys.path.insert(0, str(SRC / 'zum'))
import zum_common as common  # noqa: E402

VERSION = common.VERSION
UPSTREAM, RELEASE = VERSION.split('-')
MODULES = sorted(p.name for p in (SRC / 'zum').glob('zum_*.py'))
def check_sources():
    with tempfile.TemporaryDirectory() as work:
        for name in MODULES:
            py_compile.compile(str(SRC / 'zum' / name), cfile=os.path.join(work, name + 'c'), doraise=True)
    for script in ('postinst', 'prerm', 'postrm'):
        subprocess.run(['sh', '-n', str(SRC / 'debian' / script)], check=True)


# Two installers with the same program: zum (silent; used by zum upgrade) and
# zum-gui (opens the configuration form while installing, on a terminal).
VARIANTS = {'zum': 'zum-gui', 'zum-gui': 'zum'}  # variant -> the other one
SUMMARY = {'zum': 'Zabbix Updates Monitor (zum), without graphical mode',
           'zum-gui': 'Zabbix Updates Monitor (zum) with the graphical configuration (zum -gui)'}
CONFIGURE = {'zum': 'zum set ...', 'zum-gui': 'zum -gui (or zum set ...)'}


def modules(variant):
    return [m for m in MODULES if variant == 'zum-gui' or m != 'zum_tui.py']


def script(text, variant):
    """Fill the placeholders; the zum variant drops the graphical block."""
    if variant == 'zum':
        text = re.sub(r'# begin gui\n.*?# end gui\n', '', text, flags=re.S)
    else:
        text = text.replace('# begin gui\n', '').replace('# end gui\n', '')
    for key, value in (('@NAME@', variant), ('@OTHER@', VARIANTS[variant]), ('@SUMMARY@', SUMMARY[variant]),
                       ('@CONFIGURE@', CONFIGURE[variant]), ('@VERSION@', VERSION),
                       ('@UPSTREAM@', UPSTREAM), ('@RELEASE@', RELEASE)):
        text = text.replace(key, value)
    assert '@' not in re.sub(r'[\w.+-]+@[\w.-]+', '', text), 'unfilled placeholder'
    return text


def templates():
    return runpy.run_path(str(ROOT / 'build' / 'templates.py'))['build']()


# --- DEB (built with the standard library: no dpkg-deb needed) ------------

def tar_gz(files):
    raw = io.BytesIO()
    dirs = set()
    for name in files:
        parent = Path(name).parent
        while str(parent) != '.':
            dirs.add(parent.as_posix())
            parent = parent.parent
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.GNU_FORMAT) as tar:
        for name in sorted(dirs, key=lambda d: (d.count('/'), d)):
            info = tarfile.TarInfo('./' + name)
            info.type, info.mode, info.mtime, info.uid, info.gid = tarfile.DIRTYPE, 0o755, 0, 0, 0
            tar.addfile(info)
        for name, (content, mode) in sorted(files.items()):
            info = tarfile.TarInfo('./' + name)
            info.mode, info.mtime, info.uid, info.gid, info.size = mode, 0, 0, 0, len(content)
            tar.addfile(info, io.BytesIO(content))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode='wb', mtime=0) as stream:
        stream.write(raw.getvalue())
    return out.getvalue()


def ar_member(name, data):
    header = ('%-16s%-12d%-6d%-6d%-8s%-10d`\n' % (name + '/', 0, 0, 0, '100644', len(data))).encode('ascii')
    assert len(header) == 60
    return header + data + (b'\n' if len(data) % 2 else b'')


def payload_files(kind, variant):
    read = lambda p: (SRC / p).read_bytes()
    units = '/usr/lib/systemd/system/'
    files = {'usr/bin/zum': (read('zum/zum'), 0o755)}
    for name in modules(variant):
        files['usr/lib/zum/' + name] = (read('zum/' + name), 0o644)
    files['usr/share/zum/variant-' + variant] = (variant.encode() + b'\n', 0o644)
    for path in templates():
        files['usr/share/zum/' + path.name] = (path.read_bytes(), 0o644)
    files[units.strip('/') + '/zum.service'] = (read('systemd/zum.service'), 0o644)
    return files


def build_deb(variant='zum'):
    files = payload_files('deb', variant)
    control = script((SRC / 'debian' / 'control').read_text(), variant)
    size = sum(len(c) for c, _ in files.values()) // 1024 + 1
    control = control.replace('Depends:', 'Installed-Size: %d\nDepends:' % size, 1)
    meta = {'control': (control.encode(), 0o644)}
    for name in ('postinst', 'prerm', 'postrm'):
        meta[name] = (script((SRC / 'debian' / name).read_text(), variant).encode(), 0o755)
    package = b'!<arch>\n' + ar_member('debian-binary', b'2.0\n') + \
        ar_member('control.tar.gz', tar_gz(meta)) + ar_member('data.tar.gz', tar_gz(files))
    target = OUT / (variant + '.deb')
    target.write_bytes(package)
    return target


# --- RPM ------------------------------------------------------------------------

def build_rpm(variant='zum'):
    if not shutil.which('rpmbuild'):
        raise SystemExit('rpmbuild not found (brew install rpm, or dnf install rpm-build)')
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        for d in ('BUILD', 'RPMS', 'SOURCES', 'SPECS', 'SRPMS', 'payload'):
            (work / d).mkdir()
        payload = work / 'payload'
        shutil.copy(SRC / 'zum' / 'zum', payload / 'zum')
        for name in modules(variant):
            shutil.copy(SRC / 'zum' / name, payload / name)
        (payload / ('variant-' + variant)).write_text(variant + '\n')
        for path in templates():
            shutil.copy(path, payload / path.name)
        shutil.copy(SRC / 'systemd' / 'zum.service', payload / 'zum.service')
        with tarfile.open(work / 'SOURCES' / 'zum-payload.tar.gz', 'w:gz') as tar:
            for item in sorted(payload.iterdir()):
                tar.add(str(item), arcname=item.name)
        spec = script((SRC / 'redhat' / 'zum.spec').read_text(), variant)
        (work / 'SPECS' / 'zum.spec').write_text(spec)
        env = dict(os.environ, LC_ALL='C')
        if sys.platform == 'darwin' and shutil.which('brew'):  # GNU tools for rpmbuild on macOS
            gnubin = subprocess.run(['brew', '--prefix', 'coreutils'], stdout=subprocess.PIPE,
                                    universal_newlines=True).stdout.strip() + '/libexec/gnubin'
            if Path(gnubin).is_dir():
                env['PATH'] = gnubin + ':' + env['PATH']
        result = subprocess.run(['rpmbuild', '--define', '_topdir ' + str(work), '--define', '_tmppath ' + str(work),
                        '--define', '_unitdir /usr/lib/systemd/system', '--define', '_rpmformat 4',
                        '--define', '_binary_payload w9.gzdio', '--define', 'dist %{nil}',
                        '--define', '__brp_python_bytecompile %{nil}', '--define', '__os_install_post %{nil}',
                        '--target', 'noarch-linux', '-bb', str(work / 'SPECS' / 'zum.spec')],
                       env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if result.returncode:
            raise SystemExit(result.stdout[-4000:] + '\nrpmbuild failed')
        built = work / 'RPMS' / 'noarch' / ('%s-%s.noarch.rpm' % (variant, VERSION))
        target = OUT / (variant + '.rpm')
        shutil.copy(built, target)
    return target


def checksums():
    lines = []
    for name in ('zum.deb', 'zum-gui.deb', 'zum.rpm', 'zum-gui.rpm'):
        path = OUT / name
        if path.exists():
            lines.append('%s  %s' % (hashlib.sha256(path.read_bytes()).hexdigest(), name))
    (OUT / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
    return lines


def main(argv):
    kinds = argv or ['deb', 'rpm']
    check_sources()
    OUT.mkdir(exist_ok=True)
    for kind in kinds:
        if kind not in ('deb', 'rpm'):
            raise SystemExit('Unknown package kind: ' + kind)
        for variant in VARIANTS:
            path = build_deb(variant) if kind == 'deb' else build_rpm(variant)
            print('%s  %s (%d bytes)' % (VERSION, path, path.stat().st_size))
    for line in checksums():
        print(line)


if __name__ == '__main__':
    main(sys.argv[1:])
