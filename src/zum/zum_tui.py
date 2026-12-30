"""Text user interface in the style of nmtui: zum setup."""
import curses

import zum_common as common

COMMUNICATIONS = [('agent', 'Zabbix agent'), ('trap', 'Trap')]
INTERVALS = list(common.INTERVALS)
UPDATE_CHECKS = list(common.UPDATE_CHECKS)
WIDTH, HEIGHT = 66, 19
LABEL = 27
HELP = 'Tab/arrows move   Enter/Space choose   Esc quit'
DEDICATION = 'Specially for Iron Wolf :)'


class Form:
    def __init__(self, config):
        config = dict(config)
        self.communication = common.normalize_communication(config.get('communication') or 'trap')
        self.hostname = config.get('hostname', '')
        octets = (config.get('server') or '').split('.')
        self.ip = octets if len(octets) == 4 and all(o.isdigit() for o in octets) else ['', '', '', '']
        self.port = str(config.get('port') or common.default_port(self.communication))
        self.interval = config.get('interval') if config.get('interval') in common.INTERVALS else '1d'
        self.auto_upgrade = config.get('auto_upgrade', 'no') == 'yes'
        self.update_check = config.get('update_check') if config.get('update_check') in UPDATE_CHECKS else '12h'
        self.focus = 0
        self.octet = 0
        self.message = ''

    # Field order: 0 communication, 1 hostname, 2 IP, 3 port, 4 interval, 5 auto update,
    # 6 update check, 7 Quit, 8 Save
    FIELDS = 9

    def set_communication(self, value):
        old_default = str(common.default_port(self.communication))
        if self.port in ('', old_default):
            self.port = str(common.default_port(value))
        self.communication = value

    def cycle(self, step):
        if self.focus == 0:
            keys = [k for k, _ in COMMUNICATIONS]
            self.set_communication(keys[(keys.index(self.communication) + step) % len(keys)])
        elif self.focus == 4:
            self.interval = INTERVALS[(INTERVALS.index(self.interval) + step) % len(INTERVALS)]
        elif self.focus == 6:
            self.update_check = UPDATE_CHECKS[(UPDATE_CHECKS.index(self.update_check) + step) % len(UPDATE_CHECKS)]

    def type_char(self, char):
        if self.focus == 1 and len(self.hostname) < 64 and (char.isalnum() or char in '.-_'):
            self.hostname += char
        elif self.focus == 2:
            if char == '.':
                # After three digits the cursor already moved on: a dot then stays put.
                if self.ip[self.octet]:
                    self.octet = min(3, self.octet + 1)
            elif char.isdigit():
                if len(self.ip[self.octet]) >= 3 and self.octet < 3:
                    self.octet += 1
                if len(self.ip[self.octet]) < 3:
                    self.ip[self.octet] += char
                if len(self.ip[self.octet]) == 3 and self.octet < 3:
                    self.octet += 1
        elif self.focus == 3 and char.isdigit() and len(self.port) < 5:
            self.port += char

    def backspace(self):
        if self.focus == 1:
            self.hostname = self.hostname[:-1]
        elif self.focus == 2:
            if not self.ip[self.octet] and self.octet > 0:
                self.octet -= 1
            self.ip[self.octet] = self.ip[self.octet][:-1]
        elif self.focus == 3:
            self.port = self.port[:-1]

    def result(self):
        """Validated configuration values or raises ZumError."""
        if not any(self.ip):
            raise common.ZumError('Zabbix Server IP is required')
        server = common.validate_ip('.'.join(self.ip))
        port = common.validate_port(self.port or common.default_port(self.communication))
        # Empty: the name of this host (/etc/hostname), read at every use.
        hostname = common.validate_hostname(self.hostname) if self.hostname.strip() else ''
        return {'communication': self.communication, 'hostname': hostname, 'server': server,
                'port': str(port), 'interval': self.interval,
                'auto_upgrade': 'yes' if self.auto_upgrade else 'no', 'update_check': self.update_check}


def colors():
    curses.start_color()
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLUE)   # screen
    curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_WHITE)  # window
    curses.init_pair(3, curses.COLOR_WHITE, curses.COLOR_BLUE)   # field
    curses.init_pair(4, curses.COLOR_WHITE, curses.COLOR_RED)    # focused field / button
    curses.init_pair(5, curses.COLOR_RED, curses.COLOR_WHITE)    # error text
    curses.init_pair(6, curses.COLOR_BLUE, curses.COLOR_WHITE)   # hints


def put(win, y, x, text, attr=0):
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def draw(screen, form):
    screen.bkgd(' ', curses.color_pair(1))
    screen.erase()
    rows, cols = screen.getmaxyx()
    if rows < HEIGHT + 2 or cols < WIDTH + 2:
        put(screen, 0, 0, 'Terminal too small: need %dx%d' % (WIDTH + 2, HEIGHT + 2))
        screen.refresh()
        return None
    put(screen, rows - 1, 1, HELP, curses.color_pair(1))
    in_corner = cols >= len(HELP) + len(DEDICATION) + 4
    if in_corner:
        put(screen, rows - 1, cols - len(DEDICATION) - 1, DEDICATION, curses.color_pair(1))
    screen.refresh()
    win = curses.newwin(HEIGHT, WIDTH, (rows - HEIGHT) // 2, (cols - WIDTH) // 2)
    win.bkgd(' ', curses.color_pair(2))
    win.erase()
    win.box()
    title = ' %s (zum) %s ' % (common.NAME, common.VERSION)
    put(win, 0, (WIDTH - len(title)) // 2, title, curses.color_pair(2) | curses.A_BOLD)
    if not in_corner:  # narrow terminal: on the frame, not over the help
        put(win, HEIGHT - 1, WIDTH - len(DEDICATION) - 3, ' ' + DEDICATION + ' ', curses.color_pair(2))
    field = lambda i: curses.color_pair(4) | curses.A_BOLD if form.focus == i else curses.color_pair(3)
    x = 2 + LABEL
    y = 2
    labels = ['Communication', 'Hostname', 'Zabbix Server IP', 'Zabbix Server Port',
              'System update check', 'ZUM Auto update', 'ZUM update check']
    rows_y = [y + i * 2 for i in range(len(labels))]
    for row, label in zip(rows_y, labels):
        put(win, row, 2, label, curses.color_pair(2))
    name = dict(COMMUNICATIONS)[form.communication]
    put(win, rows_y[0], x, ' %-14s v ' % name, field(0))
    hostname = form.hostname
    hint = ''
    if not hostname:
        hint = '(automatic: ' + common.system_hostname()[:16] + ')'
    put(win, rows_y[1], x, ' %-28s ' % hostname[-28:], field(1))
    if hint and form.focus != 1:
        put(win, rows_y[1], x + 1, hint[:28], field(1) | curses.A_DIM)
    for n in range(4):
        attr = curses.color_pair(4) | curses.A_BOLD if form.focus == 2 and form.octet == n else curses.color_pair(3)
        put(win, rows_y[2], x + n * 6, ' %3s ' % form.ip[n], attr)
        if n < 3:
            put(win, rows_y[2], x + n * 6 + 5, '.', curses.color_pair(2))
    put(win, rows_y[3], x, ' %-6s ' % form.port, field(3))
    put(win, rows_y[3], x + 9, 'default %d' % common.default_port(form.communication), curses.color_pair(6))
    put(win, rows_y[4], x, ' %-6s v ' % form.interval, field(4))
    put(win, rows_y[5], x, '[%s]' % ('X' if form.auto_upgrade else ' '), field(5))
    put(win, rows_y[5], x + 4, 'install new versions', curses.color_pair(2))
    put(win, rows_y[6], x, ' %-6s v ' % form.update_check, field(6))
    if form.message:
        put(win, HEIGHT - 4, 2, form.message[:WIDTH - 4], curses.color_pair(5) | curses.A_BOLD)
    put(win, HEIGHT - 2, 3, ' <Quit> ', field(7))
    put(win, HEIGHT - 2, WIDTH - 11, ' <Save> ', field(8))
    # Cursor position for text entry.
    cursor = None
    if form.focus == 1:
        cursor = (rows_y[1], x + 1 + min(len(form.hostname), 28))
    elif form.focus == 2:
        cursor = (rows_y[2], x + form.octet * 6 + 4)
    elif form.focus == 3:
        cursor = (rows_y[3], x + 1 + len(form.port))
    try:
        curses.curs_set(1 if cursor else 0)
    except curses.error:
        pass
    if cursor:
        win.move(*cursor)
    win.refresh()
    return win


def choose(screen, title, options, current):
    """Drop-down list; returns the chosen index or None."""
    rows, cols = screen.getmaxyx()
    width = max(len(title), max(len(o) for o in options)) + 8
    height = len(options) + 2
    win = curses.newwin(height, width, max(0, (rows - height) // 2), max(0, (cols - width) // 2))
    win.keypad(True)
    index = current
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    while True:
        win.bkgd(' ', curses.color_pair(2))
        win.erase()
        win.box()
        put(win, 0, 2, ' ' + title + ' ', curses.color_pair(2) | curses.A_BOLD)
        for i, option in enumerate(options):
            put(win, i + 1, 2, ' %-*s ' % (width - 6, option),
                curses.color_pair(4) | curses.A_BOLD if i == index else curses.color_pair(2))
        win.refresh()
        key = win.getch()
        if key in (curses.KEY_UP, curses.KEY_BTAB):
            index = (index - 1) % len(options)
        elif key in (curses.KEY_DOWN, 9):
            index = (index + 1) % len(options)
        elif key in (10, 13, curses.KEY_ENTER, 32):
            return index
        elif key == 27:
            return None


def confirm(screen, question):
    """Yes/No dialog; returns True, False, or None (Esc: back to the form)."""
    rows, cols = screen.getmaxyx()
    width, height = max(36, len(question) + 6), 7
    win = curses.newwin(height, width, (rows - height) // 2, (cols - width) // 2)
    win.keypad(True)
    yes = True
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    while True:
        win.bkgd(' ', curses.color_pair(2))
        win.erase()
        win.box()
        put(win, 2, (width - len(question)) // 2, question, curses.color_pair(2))
        put(win, 4, 4, ' <Yes> ', curses.color_pair(4) | curses.A_BOLD if yes else curses.color_pair(3))
        put(win, 4, width - 11, ' <No> ', curses.color_pair(4) | curses.A_BOLD if not yes else curses.color_pair(3))
        win.refresh()
        key = win.getch()
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT, 9, curses.KEY_BTAB):
            yes = not yes
        elif key in (ord('y'), ord('Y')):
            return True
        elif key in (ord('n'), ord('N')):
            return False
        elif key in (10, 13, curses.KEY_ENTER, 32):
            return yes
        elif key == 27:
            return None


def loop(screen, form):
    colors()
    screen.keypad(True)
    if hasattr(curses, 'set_escdelay'):
        curses.set_escdelay(25)
    while True:
        win = draw(screen, form)
        if win is None:  # terminal too small: wait for a resize or Esc
            if screen.getch() == 27:
                return None
            continue
        win.keypad(True)
        key = win.getch()
        if key == curses.KEY_RESIZE:
            continue
        form.message = ''
        action = None
        if key in (9, curses.KEY_DOWN):
            form.focus = (form.focus + 1) % Form.FIELDS
        elif key in (curses.KEY_BTAB, curses.KEY_UP):
            form.focus = (form.focus - 1) % Form.FIELDS
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            step = 1 if key == curses.KEY_RIGHT else -1
            if form.focus in (0, 4, 6):
                form.cycle(step)
            elif form.focus == 2:
                form.octet = max(0, min(3, form.octet + step))
            elif form.focus in (7, 8):
                form.focus = 8 if form.focus == 7 else 7
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            form.backspace()
        elif key in (10, 13, curses.KEY_ENTER, 32):
            if form.focus == 0:
                keys = [k for k, _ in COMMUNICATIONS]
                picked = choose(screen, 'Communication', [n for _, n in COMMUNICATIONS], keys.index(form.communication))
                if picked is not None:
                    form.set_communication(keys[picked])
            elif form.focus == 4:
                picked = choose(screen, 'System update check', INTERVALS, INTERVALS.index(form.interval))
                if picked is not None:
                    form.interval = INTERVALS[picked]
            elif form.focus == 5:
                form.auto_upgrade = not form.auto_upgrade
            elif form.focus == 6:
                picked = choose(screen, 'ZUM update check', UPDATE_CHECKS, UPDATE_CHECKS.index(form.update_check))
                if picked is not None:
                    form.update_check = UPDATE_CHECKS[picked]
            elif form.focus == 7:
                action = 'quit'
            elif form.focus == 8:
                action = 'save'
            elif key in (10, 13, curses.KEY_ENTER):  # Enter in a text field: next field
                form.focus = (form.focus + 1) % Form.FIELDS
        elif key == 27:
            action = 'quit'
        elif 32 < key < 127:
            form.type_char(chr(key))
        if action == 'quit':
            answer = confirm(screen, 'Save configuration?')
            if answer is None:
                continue
            if not answer:
                return None
            action = 'save'
        if action == 'save':
            try:
                return form.result()
            except common.ZumError as exc:
                form.message = str(exc)


def run(config):
    """Show the form; returns the new configuration or None when quitting without saving."""
    form = Form(config)
    return curses.wrapper(loop, form)
