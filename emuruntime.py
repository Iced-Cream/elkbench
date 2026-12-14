"""Scripted runtimes on an emulator's USB MIDI port (`runtime-start` / `runtime-wait` plan steps).

A plan for a mod that talks to a host (the expander link: SysEx F0 7D 45 58) needs a host on the
emulator's port while analogrun drives the unit through the same port. analog-emu takes one TCP
client at a time, so elkbench puts a proxy in between while a runtime runs:

    emulator TCP port  <->  proxy  <->  runtime script   (box SysEx with the runtime's head)
                                   <->  analogrun parts  (everything else)

Box to host: a whole SysEx whose head is the runtime's (HEAD) goes to the script, every other
message to the analogrun connection of the moment (none connected: dropped). When the emulator
closes the proxy's connection the proxy stops; it never reconnects. Host to box: whole
messages from either side, one at a time, so neither ever splits the other's.

Emulator only: elkbench refuses the steps in a hardware run (daemon.py), and the proxy only ever
connects to an emulator's own 127.0.0.1 port. The send filter and write policy for units are not
touched: a runtime never reaches a unit.
"""
import os
import shlex
import socket
import subprocess
import sys
import threading
import time

HEAD = bytes([0xF0, 0x7D, 0x45, 0x58])      # the expander link's SysEx head
WAIT_MAX = 600                              # s: the longest runtime-wait
LIFE_MAX = 1800                             # s: a runtime still running then is stopped


def split_words(line):
    """A step line -> its words: quotes group as in a shell and `#` starts a comment, but a
    backslash is an ordinary character, so a Windows path (`--root D:\\Development\\...`)
    reaches the script as written (shlex.split would drop every backslash)."""
    lex = shlex.shlex(line, posix=True)
    lex.whitespace_split = True
    lex.escape = ''
    lex.commenters = '#'
    return list(lex)


def is_runtime_step(line):
    """`runtime-start SCRIPT [ARGS...]` or `runtime-wait SECS` (a line of its own)."""
    w = split_words(line.split(';')[0])
    return bool(w) and w[0].lower() in ('runtime-start', 'runtime-wait')


def parse(line):
    """-> ('start', script, args) or ('wait', secs); ValueError when malformed."""
    if ';' in line:
        raise ValueError('%r: a runtime step is a line of its own' % line)
    w = split_words(line)
    op = w[0].lower()
    if op == 'runtime-wait':
        if len(w) != 2 or not w[1].isdigit() or not 1 <= int(w[1]) <= WAIT_MAX:
            raise ValueError('%r: runtime-wait SECS, SECS 1..%d' % (line, WAIT_MAX))
        return ('wait', int(w[1]))
    if len(w) < 2:
        raise ValueError('%r: runtime-start SCRIPT [ARGS...]' % line)
    for a in w[2:]:
        if a.split('=')[0] in ('--port', '--out'):
            raise ValueError('%r: elkbench gives the script --port and --out itself' % line)
    return ('start', w[1], w[2:])


def script_path(script, here):
    """The script a runtime-start names: a .py file in the plan's folder or below it.
    -> its absolute path; ValueError otherwise."""
    p = os.path.realpath(os.path.join(here, script))
    root = os.path.realpath(here)
    if not p.lower().endswith('.py'):
        raise ValueError('runtime-start %s: the script is a .py file' % script)
    if os.path.commonpath([p.lower(), root.lower()]) != root.lower():
        raise ValueError('runtime-start %s: the script must be in the plan\'s folder or below it' % script)
    if not os.path.isfile(p):
        raise ValueError('runtime-start %s: no such file (%s)' % (script, p))
    return p


def check(steps, here, setup=None):
    """A plan's runtime steps -> [(script path, args)] in order; ValueError where they cannot run:
    each runtime-start followed by its runtime-wait with no other stage step between (no power
    cycle, replug or mods step while a runtime runs), none in (hardware) sections or the setup."""
    out, open_ = [], None
    for i, (name, lines) in enumerate(steps):
        for l in lines:
            if not is_runtime_step(l):
                if open_ and _other_stage(l):
                    raise ValueError('[%s] %s while the runtime from [%s] runs: runtime-wait first'
                                     % (name, l.split()[0], open_))
                continue
            if name.endswith('(hardware)'):
                raise ValueError('[%s] runtime steps in a (hardware) section: they run in the emulator only' % name)
            if setup and i < setup:
                raise ValueError('[%s] runtime steps in the setup (snapshot-after): a snapshot cannot hold a '
                                 'runtime; put them after the setup' % name)
            p = parse(l)
            if p[0] == 'start':
                if open_:
                    raise ValueError('[%s] runtime-start while the one from [%s] runs' % (name, open_))
                out.append((script_path(p[1], here), p[2]))
                open_ = name
            else:
                if not open_:
                    raise ValueError('[%s] runtime-wait with no runtime-start before it' % name)
                open_ = None
    if open_:
        raise ValueError('[%s] runtime-start with no runtime-wait after it: say how long it may take' % open_)
    return out


def _other_stage(line):
    w = split_words(line.split(';')[0])
    return bool(w) and (w[0].lower() in ('power-cycle', 'replug-usb', 'usb-audio')
                        or w[0].lower().startswith('mods-') or w[0].lower() in ('expect-mods', 'expect-status',
                                                                                 'telos', 'expect-mods-file'))


class Splitter:
    """A MIDI byte stream -> whole messages (running status expanded; real-time bytes alone)."""

    def __init__(self):
        self.buf, self.status, self.need = bytearray(), None, 0

    def feed(self, data):
        out = []
        for b in data:
            if b >= 0xF8:                       # real-time: anywhere, alone
                out.append(bytes([b]))
            elif b == 0xF0:
                self.buf, self.status, self.need = bytearray([b]), 0xF0, -1
            elif b == 0xF7:
                if self.status == 0xF0:
                    self.buf.append(b)
                    out.append(bytes(self.buf))
                self.buf, self.status, self.need = bytearray(), None, 0
            elif b & 0x80:
                n = _length(b)
                self.status = b if b < 0xF0 else None   # system common cancels running status
                if n == 1:
                    out.append(bytes([b]))
                    self.buf, self.need = bytearray(), 0
                else:
                    self.buf, self.need = bytearray([b]), n - 1
            elif self.status == 0xF0:
                self.buf.append(b)
            elif self.need > 0:
                self.buf.append(b)
                self.need -= 1
                if self.need == 0:
                    out.append(bytes(self.buf))
                    self.buf = bytearray()
            elif self.status is not None and self.status < 0xF0:   # running status
                n = _length(self.status)
                self.buf, self.need = bytearray([self.status, b]), n - 2
                if self.need == 0:
                    out.append(bytes(self.buf))
                    self.buf = bytearray()
        return out


def _length(status):
    hi = status & 0xF0
    if hi in (0xC0, 0xD0):
        return 2
    if hi < 0xF0:
        return 3
    return {0xF1: 2, 0xF2: 3, 0xF3: 2}.get(status, 1)


def _listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('127.0.0.1', 0))
    s.listen(4)
    return s


def _connect(addr, wait=10):
    host, port = addr.split(':')[-2:]
    end = time.time() + wait
    while True:
        try:
            return socket.create_connection((host, int(port)), timeout=2)
        except OSError:
            if time.time() > end:
                raise
            time.sleep(0.3)


class Proxy:
    """Between an emulator's port (`tcp:127.0.0.1:P`) and two sides: the runtime (`runtime_addr`,
    one client) and analogrun (`analogrun_addr`, the newest client). log: a list of lines."""

    def __init__(self, upstream, head=HEAD):
        if not upstream.startswith('tcp:127.0.0.1:'):
            raise ValueError('a runtime proxy connects to an emulator\'s own port only, not %r' % upstream)
        self.upstream_addr, self.head = upstream, head
        self.up = _connect(upstream)
        self.up.settimeout(None)
        self.lrt, self.lar = _listener(), _listener()
        self.runtime_addr = 'tcp:127.0.0.1:%d' % self.lrt.getsockname()[1]
        self.analogrun_addr = 'tcp:127.0.0.1:%d' % self.lar.getsockname()[1]
        self.rt = self.ar = None
        self.wlock = threading.Lock()
        self.alock = threading.Lock()
        self.stopped = False
        self.counts = dict(to_runtime=0, to_analogrun=0, dropped=0, from_runtime=0, from_analogrun=0)
        self.threads = [threading.Thread(target=f, daemon=True) for f in
                        (self._up_loop, self._accept_rt, self._accept_ar)]
        for t in self.threads:
            t.start()

    # box -> host
    def _up_loop(self):
        sp = Splitter()
        while not self.stopped:
            try:
                data = self.up.recv(4096)
            except OSError:
                data = b''
            if not data:                    # the emulator closed it (or another client took it): no
                self.stopped = True         # reconnect, which would take the port back from its new client
                return
            for m in sp.feed(data):
                if m[:len(self.head)] == self.head:
                    self._send_to('rt', m)
                else:
                    self._send_to('ar', m)

    def _send_to(self, side, m):
        with self.alock:
            c = self.rt if side == 'rt' else self.ar
        if c is None:
            self.counts['dropped'] += 1
            return
        try:
            c.sendall(m)
            self.counts['to_runtime' if side == 'rt' else 'to_analogrun'] += 1
        except OSError:
            self.counts['dropped'] += 1

    # host -> box
    def _accept_rt(self):
        self._accept(self.lrt, 'rt')

    def _accept_ar(self):
        self._accept(self.lar, 'ar')

    def _accept(self, ls, side):
        while not self.stopped:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            with self.alock:
                old = self.rt if side == 'rt' else self.ar
                if side == 'rt':
                    self.rt = c
                else:
                    self.ar = c
            if old:
                try:
                    old.close()
                except OSError:
                    pass
            threading.Thread(target=self._client_loop, args=(c, side), daemon=True).start()

    def _client_loop(self, c, side):
        sp = Splitter()
        while not self.stopped:
            try:
                data = c.recv(4096)
            except OSError:
                data = b''
            if not data:
                with self.alock:
                    if side == 'rt' and self.rt is c:
                        self.rt = None
                    elif side == 'ar' and self.ar is c:
                        self.ar = None
                return
            for m in sp.feed(data):
                with self.wlock:
                    try:
                        self.up.sendall(m)
                    except OSError:
                        pass
                self.counts['from_runtime' if side == 'rt' else 'from_analogrun'] += 1

    def stop(self):
        self.stopped = True
        for s in (self.lrt, self.lar, self.rt, self.ar, self.up):
            if s:
                try:
                    s.close()
                except OSError:
                    pass


class Runtime:
    """One runtime-start: the proxy plus the script's process. folder: where its log goes."""

    def __init__(self, upstream, script, args, folder, env=None):
        folder = os.path.abspath(folder)         # the script runs in its own folder
        os.makedirs(folder, exist_ok=True)
        self.folder, self.script, self.args = folder, script, list(args)
        self.proxy = Proxy(upstream)
        self.log_path = os.path.join(folder, 'runtime-stdout.txt')
        self.cmd = [sys.executable, script, '--port', self.proxy.runtime_addr, '--out', folder] + self.args
        self.log = open(self.log_path, 'w', encoding='utf-8')
        self.proc = subprocess.Popen(self.cmd, cwd=os.path.dirname(script), stdout=self.log,
                                     stderr=subprocess.STDOUT, env=env,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.started = time.time()
        self.timer = threading.Timer(LIFE_MAX, self.stop)
        self.timer.daemon = True
        self.timer.start()

    def wait(self, secs):
        """-> (exit code or None on timeout, the log's last lines)."""
        try:
            rc = self.proc.wait(secs)
        except subprocess.TimeoutExpired:
            rc = None
        self.stop()
        with open(self.log_path, encoding='utf-8', errors='replace') as fh:
            tail = fh.read().splitlines()[-20:]
        return rc, tail

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proxy.stop()
        self.timer.cancel()
        try:
            self.log.close()
        except OSError:
            pass
