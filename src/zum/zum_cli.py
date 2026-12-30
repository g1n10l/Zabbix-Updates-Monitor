"""zum command line."""
import os
from pathlib import Path
import sys
import time

import zum_common as common

USAGE = """Usage: zum COMMAND

Configuration:
  zum setup                                  configuration form (like nmtui)
  zum set communication zabbix-agent|trap    how the state reaches Zabbix
  zum set hostname [NAME]                    host name in Zabbix (none: /etc/hostname)
  zum set ip ADDRESS                         Zabbix server IPv4 address
  zum set port [PORT]                        port (none: 10050 agent / 10051 trap)
  zum set system update check 1h|6h|12h|1d|5d|15d|30d
                                             how often to check for system updates
  zum set update check 12h|24h|48h           how often to look for a new zum
  zum enable auto-upgrade                    install a new zum from GitHub when found
  zum disable auto-upgrade                   stop the automatic upgrade of zum

Use:
  zum status [--cached]   zum version and pending updates (fresh check as root)
  zum version             installed version and the latest one on GitHub
  zum upgrade             install the latest zum from GitHub
  zum check               check now (and send to Zabbix in trap mode)
  zum test                send the current state to Zabbix (trap mode)

Service (checks on the interval, logs in the journal):
  systemctl status zum            running? and the latest log lines
  systemctl stop|start zum        stop / start the checks
  systemctl disable|enable zum    start at boot off / on
  journalctl -u zum               the whole log
"""

COLORS = {'regular': '94', 'security': '93', 'kernel': '38;5;208', 'reboot': '91', 'ok': '92', 'dim': '2'}
TITLES = {'regular': 'Regular updates', 'security': 'Security updates', 'kernel': 'Kernel updates',
          'autoremove': 'Unused packages', 'old_kernels': 'Old kernels'}


def color(text, name):
    if not sys.stdout.isatty() or os.environ.get('TERM') == 'dumb' or os.environ.get('NO_COLOR'):
        return text
    return '\033[%sm%s\033[0m' % (COLORS[name], text)


def require_root():
    if os.geteuid() != 0:
        raise common.ZumError('Run as root (sudo zum ...)')


stamp = common.stamp


def service_state():
    """('active', 'enabled') of zum.service, or ('unknown', 'unknown') without systemd."""
    import subprocess
    try:
        get = lambda what: subprocess.run(['systemctl', what, common.SERVICE], stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, universal_newlines=True).stdout.strip()
        return get('is-active') or 'unknown', get('is-enabled') or 'unknown'
    except OSError:
        return 'unknown', 'unknown'


def log(cron, *args):
    if cron:
        print(time.strftime('%Y-%m-%d %H:%M:%S'), *args, flush=True)
    else:
        print(*args, flush=True)


# --- applying configuration -----------------------------------------------

def apply(old, new, package=False):
    """Save the configuration and bring the agent and the trapper in line with it."""
    common.save_config(new)  # zum.service notices the change within 15 s
    old_e, new_e = common.effective(old), common.effective(new)
    changed = {k for k in common.KEYS if old_e.get(k) != new_e.get(k)}
    if 'communication' in changed:  # switching mode applies every connection setting
        changed = set(common.KEYS)
    import zum_agent
    if new_e['communication'] == 'agent':
        if not zum_agent.installed():
            if package:
                if zum_agent.schedule_install():
                    print('Zabbix agent will be installed in a moment, after the package installation ends '
                          '(log: journalctl -u zum-agent-install).')
                else:
                    print('Zabbix agent is not installed: run "zum set communication zabbix-agent" afterwards.')
                return
            zum_agent.install()
            changed = set(common.KEYS)
        path, service = zum_agent.configure(new, changed)
        print('Zabbix agent: %s (%s). Link the host to the "zum-agent" template.' % (service, path))
    elif new_e['server'] and changed & {'communication', 'server', 'port', 'hostname'}:
        import zum_sender
        ok, message = zum_sender.publish(config=new)
        print(('Trap test: OK (%s)' if ok else 'Trap test FAILED: %s') % message)


def update(**values):
    require_root()
    old = common.load_config()
    new = dict(old, **{k: str(v) for k, v in values.items()})
    apply(old, new)
    return new


def set_update_check(rest):
    """How often zum looks for a new version of the zum package."""
    if not rest:
        raise common.ZumError('zum set update check ' + '|'.join(common.UPDATE_CHECKS))
    value = common.validate_update_check(' '.join(rest))
    update(update_check=value)
    print('ZUM update check: every ' + value)


def set_system_update_check(rest):
    """How often the updates of the system are checked."""
    value = ''.join(rest).lower()
    if value not in common.INTERVALS:
        raise common.ZumError('System update check must be one of: ' + ', '.join(common.INTERVALS))
    update(interval=value)
    print('System update check: every ' + value)


UPDATE_CHECKS = (
    (['update', 'check'], set_update_check),
    (['system', 'update', 'check'], set_system_update_check),
)
# Names used before 0.1.0-19 -> the command that replaced them.
REPLACED = (
    (['interval'], 'zum set system update check'),
    (['interwal'], 'zum set system update check'),
    (['check', 'system'], 'zum set system update check'),
    (['check', 'update'], 'zum set update check'),
)


def cmd_set(args):
    if not args:
        raise common.ZumError('zum set communication|hostname|ip|port|update check|system update check VALUE')
    what, rest = args[0].lower(), args[1:]
    words = [word.lower() for word in args]
    for name, setter in UPDATE_CHECKS:
        if words[:len(name)] == name:
            return setter(args[len(name):])
    for name, command in REPLACED:
        if words[:len(name)] == name:
            raise common.ZumError('"zum set %s" was replaced by "%s"' % (' '.join(name), command))
    value = rest[0] if rest else None
    if len(rest) > 1:
        raise common.ZumError('Too many arguments')
    if what == 'communication':
        if value is None:
            raise common.ZumError('zum set communication zabbix-agent|trap')
        communication = common.normalize_communication(value)
        old = common.load_config()
        values = {'communication': communication}
        # The port follows the communication unless it was set to something else.
        if old.get('port') in ('', str(common.default_port(common.effective(old)['communication']))):
            values['port'] = ''
        update(**values)
        print('Communication: ' + ('zabbix-agent' if communication == 'agent' else 'trap'))
    elif what == 'hostname':
        # Without a name: empty = always the name of this host (/etc/hostname).
        name = common.validate_hostname(value) if value else ''
        update(hostname=name)
        print('Hostname: ' + (name or common.system_hostname()))
    elif what == 'ip':
        if value is None:
            raise common.ZumError('zum set ip ADDRESS')
        address = common.validate_ip(value)
        update(server=address)
        print('Zabbix server IP: ' + address)
    elif what == 'port':
        port = str(common.validate_port(value)) if value else ''
        config = update(port=port)
        print('Zabbix server port: %s' % common.effective(config)['port'])
    else:
        raise common.ZumError('Unknown setting: ' + what)


def auto_update(config):
    return ('on (interval %s)' if config['auto_upgrade'] == 'yes' else 'off (check every %s)') % config['update_check']


def cmd_auto_upgrade(enable, args):
    if not args or args[0].lower() not in ('auto-upgrade', 'autoupgrade', 'auto-update'):
        raise common.ZumError('usage: zum %s auto-upgrade' % ('enable' if enable else 'disable'))
    config = common.effective(update(auto_upgrade='yes' if enable else 'no'))
    print('ZUM auto update: ' + auto_update(config))


def cmd_setup():
    require_root()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise common.ZumError('zum setup needs a terminal')
    import zum_tui
    old = common.load_config()
    form = dict(common.effective(old))
    form['hostname'] = old.get('hostname', '')
    result = zum_tui.run(form)
    if result is None:
        print('Configuration not saved.')
        return 0
    apply(old, dict(old, **result), package=os.environ.get('ZUM_IN_PACKAGE') == '1')
    print('Configuration saved to %s.' % common.CONFIG)
    return 0


# --- use ------------------------------------------------------------------

def run_check(refresh=True, cron=False, quiet=False):
    """quiet (zum status): no summary line, the counts follow below anyway."""
    import zum_check
    import zum_sender
    state = zum_check.run(refresh=refresh)
    if quiet:
        pass
    elif state['valid']:
        log(cron, 'Check OK: regular %(regular)s, security %(security)s, kernel %(kernel)s, '
                  'unused packages %(autoremove)s, old kernels %(old_kernels)s, reboot %(reboot_required)s' % state)
    else:
        log(cron, 'Check FAILED: ' + state['error'])
    ok, message = zum_sender.publish(state)
    failed = 'Trap send FAILED: ' + message if ok is False else ''
    if quiet:
        return state, failed
    if failed:
        log(cron, failed)
    return state


def github_line():
    import zum_upgrade
    try:
        latest, newer = zum_upgrade.newer_available()
    except common.ZumError as exc:
        return color('cannot check GitHub: %s' % exc, 'dim')
    if newer:
        return color('newer version %s on GitHub: zum upgrade' % latest, 'security')
    return color('up to date (GitHub: %s)' % latest, 'ok')


def status_upgrade():
    """Header of zum status: "up to date" or "upgrade to X" (zum version shows the numbers)."""
    import zum_upgrade
    try:
        latest, newer = zum_upgrade.newer_available()
    except common.ZumError as exc:
        return color('cannot check GitHub: %s' % exc, 'dim')
    if newer:
        return color('upgrade to %s' % latest, 'security')
    return color('up to date', 'ok')


def cmd_status(args):
    cached = '--cached' in args
    config = common.effective(common.load_config())
    print('%s - %s' % (common.NAME, status_upgrade()))
    if os.geteuid() == 0 and not cached:
        print('Checking pending updates ... ', end='', flush=True)
        state, failed = run_check(quiet=True)
        print(color('OK', 'ok') if state.get('valid') else color('FAILED', 'reboot'), flush=True)
        if failed:
            print(failed, flush=True)
    else:
        state = common.read_json(common.STATE, {}) or {}
        if not cached:
            print(color('Not root: showing the last saved state.', 'dim'))
    if config['communication'] == 'agent':
        import zum_agent
        agent = zum_agent.find_agent()
        comm = 'zabbix-agent (%s, port %s)' % (agent[0] if agent else 'NOT INSTALLED', config['port'])
    else:
        sender = common.read_json(common.SENDER_STATUS, {}) or {}
        last = ''
        if sender:
            last = ', last send %s %s' % ('OK' if sender.get('ok') else 'FAILED', stamp(sender.get('at')))
        comm = 'trap -> %s:%s%s' % (config['server'] or '(no IP: zum set ip ...)', config['port'], last)
    active, enabled = service_state()
    service = '%s, start at boot %s' % (active, enabled)
    print('Service:         ' + (color(service, 'ok') if active == 'active' else color(service + ' (systemctl start zum)', 'reboot')))
    print('Communication:   ' + comm)
    print('Hostname:        ' + config['hostname'])
    print('Interval:        ' + config['interval'])
    print('ZUM auto update: ' + auto_update(config))
    valid = 'OK' if state.get('valid') else 'ERROR: ' + state.get('error', 'no data yet')
    print('Last check:      %s (%s)' % (stamp(state.get('checked_at')), valid))
    print()
    total = 0
    for group in ('regular', 'security', 'kernel'):  # counts only, no package lists
        count = state.get(group, 0)
        total += count or 0
        print(color('%-18s %d' % (TITLES[group] + ':', count or 0), group))
    removals = 0
    for group in ('autoremove', 'old_kernels'):
        count = state.get(group, 0) or 0
        removals += count
        line = '%-18s %d' % (TITLES[group] + ':', count)
        print(color(line + ' to remove', 'regular') if count else line)
    if removals:
        print(color('Remove them with:  %s autoremove' % ('apt' if Path('/usr/bin/apt-get').exists() else 'dnf'), 'dim'))
    reboot = state.get('reboot_required', 2)
    if reboot == 1:
        print(color('Reboot required:   YES (%s)' % state.get('reboot_reason', ''), 'reboot'))
    elif reboot == 0:
        print('Reboot required:   no')
    else:
        print('Reboot required:   unknown')
    if not total and reboot != 1 and state.get('valid'):
        print(color('System is up to date.', 'ok'))
    return 0


def cmd_version():
    print('%s (zum) %s' % (common.NAME, common.VERSION))
    print(github_line())
    return 0


def cmd_upgrade(args):
    require_root()
    import zum_upgrade
    cron = '--cron' in args
    installed = zum_upgrade.upgrade(force='--force' in args)
    log(cron, 'Upgraded zum to %s.' % installed if installed else 'zum %s is the latest version.' % common.VERSION)
    return 0


def cmd_test():
    import zum_sender
    ok, message = zum_sender.publish()
    if ok is None:
        print('Communication is zabbix-agent: Zabbix reads the state from the agent (key zum.raw).')
        return 0
    print(('Trap test: OK (%s)' if ok else 'Trap test FAILED: %s') % message)
    return 0 if ok else 1


# --- package scripts --------------------------------------------------------

def cmd_init():
    """Create the configuration at the first installation (never overwrites it)."""
    require_root()
    if common.CONFIG.exists():
        return 0
    import zum_agent
    config = dict(common.DEFAULTS)  # hostname empty: the name of this host, read at every use
    agent = zum_agent.find_agent()
    if agent:
        config['communication'] = 'agent'
        active = (zum_agent.read_option(agent[1], 'ServerActive') or zum_agent.read_option(agent[1], 'Server') or '')
        first = active.replace(';', ',').split(',')[0].strip().rsplit(':', 1)[0]
        try:
            config['server'] = common.validate_ip(first)
        except common.ZumError:
            pass
    common.save_config(config)
    return 0


def cmd_agent_install(args):
    require_root()
    import zum_agent
    zum_agent.install(wait='--wait' in args)
    zum_agent.configure(common.load_config(), set(common.KEYS))
    run_check(refresh=False)
    print('Zabbix agent installed and configured for zum.')
    return 0


def main(argv):
    try:
        if not argv or argv[0] in ('-h', '--help', 'help'):
            print(USAGE, end='')
            return 0 if argv else 2
        command, args = argv[0].lower(), argv[1:]
        if command == 'setup':
            return cmd_setup()
        if command == 'set':
            cmd_set(args)
            return 0
        if command in ('enable', 'disable'):
            cmd_auto_upgrade(command == 'enable', args)
            return 0
        if command == 'status':
            return cmd_status(args)
        if command in ('version', '--version', '-v'):
            return cmd_version()
        if command == 'upgrade':
            return cmd_upgrade(args)
        if command == 'check':
            require_root()
            state = run_check(refresh='--no-refresh' not in args, cron='--cron' in args)
            return 0 if state['valid'] else 1
        if command == 'test':
            return cmd_test()
        if command == 'init':
            return cmd_init()
        if command == 'apply':
            require_root()
            config = common.load_config()
            previous = dict(config)
            apply(previous, config, package='--package' in args)
            return 0
        if command == 'daemon':
            require_root()
            import zum_daemon
            return zum_daemon.main()
        if command == 'agent-install':
            return cmd_agent_install(args)
        print('Unknown command: %s\n\n%s' % (argv[0], USAGE), end='', file=sys.stderr)
        return 2
    except common.ZumError as exc:
        print('zum: ' + str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
