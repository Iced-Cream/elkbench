"""Offline tests for emuruntime.py (runtime-start / runtime-wait): the step rules, the MIDI
splitter, and the proxy against a stand-in emulator port on 127.0.0.1. No unit, no emulator.

    python test_emuruntime.py
"""
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

import emuruntime as er

TMP = tempfile.mkdtemp(prefix='elkbench-rt-test-')


def touch(path, text=''):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)
    return path


class Steps(unittest.TestCase):
    def setUp(self):
        self.here = os.path.join(TMP, 'plans')
        touch(os.path.join(self.here, 'rt', 'host.py'))
        touch(os.path.join(TMP, 'outside.py'))

    def test_parse(self):
        self.assertTrue(er.is_runtime_step('runtime-start rt/host.py --x 1'))
        self.assertTrue(er.is_runtime_step('runtime-wait 30  # done'))
        self.assertFalse(er.is_runtime_step('say runtime-start'))
        self.assertEqual(er.parse('runtime-start rt/host.py --expect a,b'), ('start', 'rt/host.py', ['--expect', 'a,b']))
        self.assertEqual(er.parse('runtime-wait 30 # x'), ('wait', 30))
        for bad in ('runtime-wait', 'runtime-wait 0', 'runtime-wait 601', 'runtime-wait x', 'runtime-start',
                    'runtime-start a.py --port tcp:1', 'runtime-start a.py --out=x', 'runtime-wait 3; ping'):
            with self.assertRaises(ValueError, msg=bad):
                er.parse(bad)

    def test_windows_paths_kept(self):
        """Backslashes are ordinary characters: a Windows path reaches the script as written;
        quotes still group and `#` still starts a comment."""
        line = r'runtime-start rt/xrt.py --root D:\Development\Projects\A4MKII\work\sidecar-core ' \
               r'--sim "D:\My Dir\expander-runtime" --box a4mk2  # the A4'
        self.assertEqual(er.parse(line), ('start', 'rt/xrt.py', [
            '--root', r'D:\Development\Projects\A4MKII\work\sidecar-core',
            '--sim', r'D:\My Dir\expander-runtime', '--box', 'a4mk2']))
        self.assertTrue(er.is_runtime_step(r'runtime-start rt\xrt.py --root D:\x'))
        self.assertEqual(er.parse(r'runtime-start rt\xrt.py')[1], r'rt\xrt.py')

    def test_script_path(self):
        self.assertEqual(er.script_path('rt/host.py', self.here),
                         os.path.realpath(os.path.join(self.here, 'rt', 'host.py')))
        for bad, why in (('../outside.py', 'plan\'s folder'), ('rt/missing.py', 'no such file'),
                         ('rt/host.txt', '.py file')):
            with self.assertRaisesRegex(ValueError, why):
                er.script_path(bad, self.here)

    def test_check(self):
        ok = [('a', ['expect-screen x 1']), ('b', ['runtime-start rt/host.py', 'tap NO', 'runtime-wait 20', 'ping'])]
        self.assertEqual(len(er.check(ok, self.here)), 1)
        for steps, setup, why in (
                ([('a', ['runtime-start rt/host.py'])], 0, 'no runtime-wait after it'),
                ([('a', ['runtime-wait 3'])], 0, 'no runtime-start before it'),
                ([('a', ['runtime-start rt/host.py', 'runtime-start rt/host.py', 'runtime-wait 3'])], 0, 'while the one'),
                ([('a', ['runtime-start rt/host.py', 'power-cycle', 'runtime-wait 3'])], 0, 'runtime-wait first'),
                ([('a', ['runtime-start rt/host.py', 'replug-usb', 'runtime-wait 3'])], 0, 'runtime-wait first'),
                ([('a (hardware)', ['runtime-start rt/host.py', 'runtime-wait 3'])], 0, 'emulator only'),
                ([('a', ['runtime-start rt/host.py', 'runtime-wait 3']), ('b', ['ping'])], 1, 'in the setup')):
            with self.assertRaisesRegex(ValueError, why, msg=why):
                er.check(steps, self.here, setup)


class Split(unittest.TestCase):
    def test_messages(self):
        sp = er.Splitter()
        data = bytes([0x90, 60, 100, 62, 90, 0xF0, 0x7D, 0x45, 0xF8, 0x58, 1, 0xF7, 0xB0, 7, 1, 0xC0, 5, 6,
                      0xF6, 0xF7, 0x01])
        out = []
        for k in range(0, len(data), 3):          # arbitrary chunking
            out += sp.feed(data[k:k + 3])
        self.assertEqual(out, [bytes([0x90, 60, 100]), bytes([0x90, 62, 90]), bytes([0xF8]),
                               bytes([0xF0, 0x7D, 0x45, 0x58, 1, 0xF7]), bytes([0xB0, 7, 1]),
                               bytes([0xC0, 5]), bytes([0xC0, 6]), bytes([0xF6])])


class FakeEmu:
    """A stand-in for analog-emu's USB MIDI TCP port: one client, records what it gets."""

    def __init__(self):
        self.ls = socket.socket()
        self.ls.bind(('127.0.0.1', 0))
        self.ls.listen(1)
        self.addr = 'tcp:127.0.0.1:%d' % self.ls.getsockname()[1]
        self.got, self.conn = bytearray(), None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self.conn, _ = self.ls.accept()
        while True:
            try:
                b = self.conn.recv(4096)
            except OSError:
                return
            if not b:
                return
            self.got += b

    def send(self, b):
        while self.conn is None:
            time.sleep(0.01)
        self.conn.sendall(b)


def recv_until(c, n, secs=3):
    c.settimeout(secs)
    buf = bytearray()
    while len(buf) < n:
        b = c.recv(4096)
        if not b:
            break
        buf += b
    return bytes(buf)


class ProxyRoutes(unittest.TestCase):
    def test_refuses_other_hosts(self):
        with self.assertRaisesRegex(ValueError, 'own port only'):
            er.Proxy('tcp:192.168.1.5:7321')

    def test_routes(self):
        emu = FakeEmu()
        p = er.Proxy(emu.addr)
        try:
            rt = er._connect(p.runtime_addr)
            ar = er._connect(p.analogrun_addr)
            time.sleep(0.2)
            link = bytes([0xF0, 0x7D, 0x45, 0x58, 0x10, 0x01, 0xF7])
            health = bytes([0xF0, 0x7D, 0x52, 0x54, 0x5F, 0x02, 0xF7])
            emu.send(health + link + bytes([0xF8]))
            self.assertEqual(recv_until(rt, len(link)), link)
            self.assertEqual(recv_until(ar, len(health) + 1), health + bytes([0xF8]))
            rt.sendall(link[:3])                   # half a message, then the other side's whole one
            ar.sendall(health)
            time.sleep(0.2)
            rt.sendall(link[3:])
            time.sleep(0.3)
            self.assertEqual(bytes(emu.got), health + link)    # never interleaved
        finally:
            p.stop()


class RuntimeProcess(unittest.TestCase):
    def test_exit_code_and_log(self):
        emu = FakeEmu()
        script = touch(os.path.join(TMP, 'plans', 'rt', 'echo.py'), (
            'import socket, sys\n'
            'a = sys.argv[sys.argv.index("--port") + 1].split(":")\n'
            'out = sys.argv[sys.argv.index("--out") + 1]\n'
            's = socket.create_connection((a[1], int(a[2])))\n'
            's.sendall(bytes([0xF0, 0x7D, 0x45, 0x58, 0x7F, 0xF7]))\n'
            'print("sent; out", out)\n'
            'sys.exit(int(sys.argv[-1]))\n'))
        for code in (0, 3):
            emu = FakeEmu()
            r = er.Runtime(emu.addr, script, ['x', str(code)], os.path.join(TMP, 'out%d' % code))
            got, tail = r.wait(20)
            self.assertEqual(got, code)
            self.assertTrue(any('sent; out' in t for t in tail), tail)
            self.assertTrue(r.proxy.stopped)
        time.sleep(0.2)
        self.assertEqual(bytes(emu.got), bytes([0xF0, 0x7D, 0x45, 0x58, 0x7F, 0xF7]))

    def test_timeout_stops_it(self):
        emu = FakeEmu()
        script = touch(os.path.join(TMP, 'plans', 'rt', 'sleep.py'), 'import time\ntime.sleep(60)\n')
        r = er.Runtime(emu.addr, script, [], os.path.join(TMP, 'outs'))
        got, _ = r.wait(1)
        self.assertIsNone(got)
        self.assertIsNotNone(r.proc.poll())


if __name__ == '__main__':
    unittest.main(verbosity=1, argv=sys.argv[:1])
