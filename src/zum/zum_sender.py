"""Send the zum state to the Zabbix server with the trapper (zabbix_sender) protocol."""
import json
import re
import socket
import struct
import time

import zum_common as common

KEY = 'zum.raw'
HEADER = b'ZBXD\x01'
TIMEOUT = 10
LIMIT = 16 * 1024 * 1024


def packet(body):
    data = json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return HEADER + struct.pack('<II', len(data), 0) + data


def receive(sock):
    def exact(size):
        data = b''
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise common.ZumError('Zabbix server closed the connection')
            data += chunk
        return data
    head = exact(13)
    if head[:4] != b'ZBXD':
        raise common.ZumError('Not a Zabbix response')
    length = struct.unpack('<I', head[5:9])[0]
    if length > LIMIT:
        raise common.ZumError('Zabbix response too large')
    return json.loads(exact(length).decode('utf-8'))


def send(server, port, hostname, value, timeout=TIMEOUT):
    """Send one value of zum.raw; return the server's 'info' text or raise ZumError."""
    body = {'request': 'sender data', 'data': [{'host': hostname, 'key': KEY, 'value': value}]}
    try:
        with socket.create_connection((server, port), timeout=timeout) as sock:
            sock.sendall(packet(body))
            answer = receive(sock)
    except (OSError, ValueError) as exc:
        raise common.ZumError('Cannot send to %s:%s: %s' % (server, port, exc)) from None
    info = str(answer.get('info', ''))
    match = re.search(r'processed:\s*(\d+);\s*failed:\s*(\d+)', info)
    if answer.get('response') != 'success' or not match or match.group(1) != '1':
        raise common.ZumError('Zabbix did not accept the data (%s). Check that host "%s" exists and has the '
                              'zum-trap template linked.' % (info or answer, hostname))
    return info


def publish(state=None, config=None):
    """Send the current state when communication is trap; never raises. Returns (ok, message)."""
    config = common.effective(config or common.load_config())
    if config['communication'] != 'trap':
        return None, 'communication is zabbix-agent'
    if not config['server']:
        return False, 'Zabbix server IP is not set (zum set ip ...)'
    if state is None:
        state = common.read_json(common.STATE, {'valid': 0})
    try:
        info = send(config['server'], config['port'], config['hostname'],
                    json.dumps(state, separators=(',', ':'), ensure_ascii=False))
        ok, message = True, info
    except common.ZumError as exc:
        ok, message = False, str(exc)
    try:
        common.write_json(common.SENDER_STATUS, {'ok': int(ok), 'message': message, 'at': int(time.time()),
                                                 'server': '%s:%s' % (config['server'], config['port'])})
    except OSError:
        pass
    return ok, message
