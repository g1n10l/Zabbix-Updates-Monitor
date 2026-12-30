#!/usr/bin/env python3
"""Generate the two Zabbix templates: zum-agent (Zabbix agent) and zum-trap (trapper)."""
import json
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src' / 'zum'))
import zum_common as common  # noqa: E402

NAMESPACE = uuid.UUID('6b1c3f0e-8d55-4c3a-9a51-2f6f0d7e7a11')
GROUP = 'Templates/Operating systems'


def uid(*parts):
    """Stable UUIDv4-formatted identifier (Zabbix import requires version 4)."""
    return uuid.UUID(bytes=uuid.uuid5(NAMESPACE, '/'.join(parts)).bytes, version=4).hex


def dependent(template, key, name, path, value_type='UNSIGNED', units='', valuemap=None, history='30d',
              default=None):
    item = {
        'uuid': uid(template, key), 'name': name, 'type': 'DEPENDENT', 'key': key, 'delay': '0',
        'history': history, 'value_type': value_type,
        'preprocessing': [{'type': 'JSONPATH', 'parameters': [path]}],
        'master_item': {'key': 'zum.raw'},
        'tags': [{'tag': 'component', 'value': 'zum'}],
    }
    if default is not None:  # value when the field is missing (older zum)
        item['preprocessing'][0].update(error_handler='CUSTOM_VALUE', error_handler_params=default)
    if value_type in ('CHAR', 'TEXT'):
        item['trends'] = '0'
    if units:
        item['units'] = units
    if valuemap:
        item['valuemap'] = {'name': valuemap}
    return item


def trigger(template, ident, expression, name, priority, description, opdata='', manual_close=False, event_name=''):
    result = {'uuid': uid(template, 'trigger', ident), 'expression': expression, 'name': name,
              'priority': priority, 'description': description,
              'tags': [{'tag': 'component', 'value': 'zum'}, {'tag': 'zum', 'value': ident}]}
    if opdata:
        result['opdata'] = opdata
    if event_name:
        # Problem name with the number of packages; see waiting() for how it follows a change.
        result['event_name'] = event_name
    if manual_close:
        result['manual_close'] = 'YES'
    return result


def template(kind):
    name = 'zum-' + kind
    master = {'uuid': uid(name, 'zum.raw'), 'name': 'ZUM: raw state', 'key': 'zum.raw',
              'history': '1d', 'trends': '0', 'value_type': 'TEXT',
              'tags': [{'tag': 'component', 'value': 'zum'}]}
    if kind == 'trap':
        master.update(type='TRAP', allowed_hosts='{$ZUM.TRAPPER.HOSTS}')
        how = 'The host sends the state itself (zum set communication trap) to port 10051 of the Zabbix server.'
    else:
        master['delay'] = '5m'
        how = 'The Zabbix agent reads the state (zum set communication zabbix-agent, UserParameter zum.raw).'
    items = [master,
             dependent(name, 'zum.regular', 'ZUM: regular updates', '$.regular'),
             dependent(name, 'zum.security', 'ZUM: security updates', '$.security'),
             dependent(name, 'zum.kernel', 'ZUM: kernel updates', '$.kernel'),
             dependent(name, 'zum.autoremove', 'ZUM: unused packages to remove', '$.autoremove', default='0'),
             dependent(name, 'zum.old_kernels', 'ZUM: old kernel versions to remove', '$.old_kernels', default='0'),
             dependent(name, 'zum.reboot', 'ZUM: reboot required', '$.reboot_required', valuemap='ZUM reboot'),
             dependent(name, 'zum.reboot.reason', 'ZUM: reboot reason', '$.reboot_reason', 'CHAR', history='30d'),
             dependent(name, 'zum.version', 'ZUM: version on host', '$.zum_version', 'CHAR'),
             dependent(name, 'zum.version.code', 'ZUM: version code on host', '$.version_code'),
             dependent(name, 'zum.github.version', 'ZUM: latest version on GitHub', '$.github_version', 'CHAR',
                       default='{$ZUM.VERSION}'),
             dependent(name, 'zum.checked_at', 'ZUM: last check', '$.checked_at', units='unixtime'),
             dependent(name, 'zum.interval', 'ZUM: updates status interval', '$.interval_seconds', units='s'),
             dependent(name, 'zum.valid', 'ZUM: last check valid', '$.valid', valuemap='ZUM check'),
             dependent(name, 'zum.error', 'ZUM: last check error', '$.error', 'TEXT', history='30d')]
    t = '/' + name + '/'

    def waiting(key):
        """Packages are waiting. Zabbix fixes a problem name when the problem opens, so a changed
        number makes the expression false once (the old problem closes); nodata(), recalculated by
        Zabbix every 30 s, then makes it true again and a problem with the new number opens."""
        item = t + key
        return 'last(%s)>0 and (last(%s)=last(%s,#2) or nodata(%s,30s)=1)' % (item, item, item, item)

    triggers = [
        trigger(name, 'regular', waiting('zum.regular'), 'Regular updates to install',
                'INFO', 'Packages waiting to be installed (regular). See: zum status.', 'Packages: {ITEM.LASTVALUE1}',
                event_name='Regular updates to install {ITEM.LASTVALUE1}'),
        trigger(name, 'security', waiting('zum.security'), 'Security updates to install',
                'WARNING', 'Security updates waiting to be installed. See: zum status.', 'Packages: {ITEM.LASTVALUE1}',
                event_name='Security updates to install {ITEM.LASTVALUE1}'),
        trigger(name, 'kernel', waiting('zum.kernel'), 'Kernel updates to install',
                'AVERAGE', 'A new kernel is waiting to be installed. See: zum status.', 'Packages: {ITEM.LASTVALUE1}',
                event_name='Kernel updates to install {ITEM.LASTVALUE1}'),
        trigger(name, 'reboot', 'last(%szum.reboot)=1' % t, 'Reboot required',
                'HIGH', 'The package system asks for a reboot (/run/reboot-required, needs-restarting) or a newer '
                'kernel than the running one is installed.', 'Reason: {ITEM.LASTVALUE2}'),
        trigger(name, 'upgrade', 'last(%szum.version.code)<{$ZUM.VERSION.CODE}' % t,
                'Upgrade zum', 'WARNING',
                'The host runs an older zum than this template ({$ZUM.VERSION}). Run zum upgrade on the host '
                '(or zum enable auto-upgrade).', 'Host: {ITEM.LASTVALUE3}, template: {$ZUM.VERSION}',
                event_name='Upgrade zum to {ITEM.LASTVALUE2}'),
        trigger(name, 'template', 'last(%szum.version.code)>{$ZUM.VERSION.CODE}' % t,
                'Upgrade zum template', 'WARNING',
                'The host runs a newer zum than this template ({$ZUM.VERSION}). Import the template of the new '
                'release (template/zum-%s.json on GitHub, /usr/share/zum/ on the host).' % kind,
                'Host: {ITEM.LASTVALUE3}, template: {$ZUM.VERSION}',
                event_name='Upgrade zum template to {ITEM.LASTVALUE2}'),
        trigger(name, 'overdue', 'now()-last(%szum.checked_at)>last(%szum.interval)+{$ZUM.CHECK.GRACE}' % (t, t),
                'No updates check for longer than the interval + 24h', 'WARNING',
                'The last successful check is older than the updates status interval plus {$ZUM.CHECK.GRACE}s. '
                'Check systemctl status zum, zum status and journalctl -u zum.', 'Last check: {ITEM.LASTVALUE1}'),
        trigger(name, 'autoremove', waiting('zum.autoremove'), 'Unused packages to remove',
                'INFO', 'Packages installed as dependencies that nothing needs any more. Check the list, then run '
                'apt autoremove (dnf autoremove).', 'Packages: {ITEM.LASTVALUE1}',
                event_name='Unused packages to remove {ITEM.LASTVALUE1}'),
        trigger(name, 'old_kernels', waiting('zum.old_kernels'), 'Old kernel versions to remove',
                'INFO', 'Old kernel versions that the package system no longer keeps. Run apt autoremove '
                '(dnf autoremove).', 'Versions: {ITEM.LASTVALUE1}',
                event_name='Old kernel versions to remove {ITEM.LASTVALUE1}'),
    ]
    triggers[3]['expression'] = 'last(%szum.reboot)=1 and length(last(%szum.reboot.reason))>=0' % (t, t)
    # {ITEM.LASTVALUE2} = GitHub version, {ITEM.LASTVALUE3} = version on the host.
    for trig in triggers[4:6]:
        trig['expression'] += ' and length(last(%szum.github.version))>=0 and length(last(%szum.version))>=0' % (t, t)
    macros = [
        {'macro': '{$ZUM.VERSION}', 'value': common.VERSION, 'description': 'zum version of this template.'},
        {'macro': '{$ZUM.VERSION.CODE}', 'value': str(common.version_code()),
         'description': 'Numeric zum version of this template; compared with zum.version.code of the host.'},
        {'macro': '{$ZUM.CHECK.GRACE}', 'value': '86400',
         'description': 'Seconds allowed after the interval before the missing-check warning (24h).'},
    ]
    if kind == 'trap':
        macros.append({'macro': '{$ZUM.TRAPPER.HOSTS}', 'value': '0.0.0.0/0,::/0',
                       'description': 'Addresses allowed to send zum.raw. Never leave it empty: an empty '
                                      'value rejects every sender.'})
    return {'zabbix_export': {
        'version': '7.0',
        'template_groups': [{'uuid': uid('group', GROUP), 'name': GROUP}],
        'templates': [{
            'uuid': uid(name), 'template': name, 'name': 'Zabbix Updates Monitor (%s)' % (
                'Zabbix agent' if kind == 'agent' else 'trap'),
            'description': 'Pending package updates reported by zum %s. %s Do not link zum-agent and '
                           'zum-trap to the same host.' % (common.VERSION, how),
            'vendor': {'name': 'G1n10L', 'version': common.VERSION},
            'groups': [{'name': GROUP}],
            'items': items, 'macros': macros,
            'tags': [{'tag': 'class', 'value': 'os'}, {'tag': 'target', 'value': 'zum'}],
            'valuemaps': [
                {'uuid': uid(name, 'vm', 'reboot'), 'name': 'ZUM reboot',
                 'mappings': [{'value': '0', 'newvalue': 'No'}, {'value': '1', 'newvalue': 'Required'},
                              {'value': '2', 'newvalue': 'Unknown'}]},
                {'uuid': uid(name, 'vm', 'check'), 'name': 'ZUM check',
                 'mappings': [{'value': '0', 'newvalue': 'Error'}, {'value': '1', 'newvalue': 'OK'}]},
            ],
        }],
        'triggers': triggers,
    }}


def build(out=None):
    out = Path(out or ROOT / 'template')
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for kind in ('agent', 'trap'):
        path = out / ('zum-%s.json' % kind)
        path.write_text(json.dumps(template(kind), indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        paths.append(path)
    return paths


if __name__ == '__main__':
    for p in build(sys.argv[1] if len(sys.argv) > 1 else None):
        print(p)
