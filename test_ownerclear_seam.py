# SPDX-License-Identifier: GPL-2.0-or-later
"""owner-mods = clear-for-run end to end: ownerclear.py through modsgate (with the owner-mods-clear companion
patch) onto drive-loader-ar2's own telos.c and lib.c, built for the computer by elekloader's
tests/drive_telos_host.c and run in WSL. No fake on either side of modsgate: ownerclear's manifest goes through
modsgate's owner checks, and modsgate's output lines are what ownerclear reads.

The harness has no boot: RESTART ends its program. A restart here starts it again over the files the last
one held, doing what the loader's boot does to them: .store.new/.units.new replace .store/.units, and an
entry no pointer and no active line names is dropped. Its files are text (`file REL TEXT`), so the store
has no .store or .units (a no-.store backup; the .store path is test_ownerclear's, against fake_telos3).

    OWNERCLEAR_SEAM_MODSGATE=<folder with the patched modsgate.py, telosrpc.py>
    OWNERCLEAR_SEAM_HOST=<the harness, built in WSL: a path WSL runs>
    python test_ownerclear_seam.py
Skipped when either is not given."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest

import ownerclear

GATE = os.environ.get('OWNERCLEAR_SEAM_MODSGATE')
HOST = os.environ.get('OWNERCLEAR_SEAM_HOST')
if GATE:
    os.environ['ELKLOCK_DIR'] = tempfile.mkdtemp(prefix='test-seam-locks-')       # no manifest in the PC's state
    if os.path.isfile(os.path.join(GATE, 'analoghealth_policy.py')):
        os.environ['ANALOGHEALTH_POLICY'] = os.path.join(GATE, 'analoghealth_policy.py')
    sys.path.insert(0, GATE)
    import modsgate       # noqa: E402

LONG = 'long' * 12 + '.elemod'
SETUP = ['file .lib/kick.elemod KICKBYTES', 'file .lib/snare.elemod SNAREBYTES!', 'file .lib/hat.elemod H',
         'file .lib/%s LONGNAME' % LONG, 'file .lib/k2.elemod K2',
         'file drums/kick.elemod LIB:', 'file drums/kicks/909/kick.elemod LIB:', 'file snare.elemod LIB:',
         'file drums/alt.elemod LIB:k2.elemod', 'file perc/hat.elemod LIB:', 'file perc/%s LIB:' % LONG,
         'dir empty/inner', 'file notes/readme.txt hi']


def crc(text):
    import zlib
    return zlib.crc32(text.encode())


class Harness:
    """The loader's TELOS over the harness; reboot() starts it again over its files, as a boot would leave them."""

    def __init__(self, setup):
        self.start(setup)

    def start(self, setup):
        self.p = subprocess.Popen(['wsl', '-e', 'stdbuf', '-oL', HOST], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, bufsize=1, encoding='latin-1')
        self.pending, self.ended = [], False
        for line in setup:
            self.cmd(line)

    def cmd(self, line):
        self.p.stdin.write(line + '\n' + 'cat ~sentinel\n')
        self.p.stdin.flush()
        out = []
        while True:
            got = self.p.stdout.readline()
            if not got:
                self.ended = True
                return out
            got = got.rstrip('\n')
            if got.endswith('CAT none'):
                if got[:-8]:
                    out.append(got[:-8])
                return out
            out.append(got)

    def send(self, raw):
        out = self.cmd('sx ' + bytes(raw).hex())
        self.pending += [o for o in out if o.startswith('OUT ')]
        if any(o.startswith('RESTART') for o in out):
            self.ended = True

    def receive(self, timeout):
        for _ in range(200):
            if self.pending:
                return bytes.fromhex(self.pending.pop(0).split()[1])
            if self.ended:
                return None
            out = self.cmd('tick 1')
            self.pending += [o for o in out if o.startswith('OUT ')]
            if any(o.startswith('RESTART') for o in out):
                self.ended = True
        return None

    def files(self, p=None):
        """-> {rel: text}, [empty folder rels]."""
        p = p or self
        tree = p.cmd('tree')[0].split()[1:]
        files, dirs = {}, []
        for w in tree:
            if w.endswith('/'):
                dirs.append(w[:-1])
            else:
                rel = w.rsplit('=', 1)[0]
                text = p.cmd('cat ' + rel)[0]
                files[rel] = text[4:] if text.startswith('CAT ') else ''
        return files, [d for d in dirs if not any(r.startswith(d + '/') for r in list(files) + dirs if r != d)]

    def snapshot(self):
        return self.files()

    def boot(self, files, dirs):
        for n in ('.store', '.units'):
            if n + '.new' in files:
                files[n] = files.pop(n + '.new')
        pointed = set()
        for rel, text in files.items():
            if not rel.startswith('.lib/') and text.startswith('LIB:'):
                pointed.add(text[4:] or rel.rsplit('/', 1)[-1])
        active = {a[5:] for a in (l.rsplit(' ', 1)[0] for l in files.get('active', '').split('|') if l.strip())}
        for rel in [r for r in files if r.startswith('.lib/')]:
            if rel[5:] not in pointed and rel[5:] not in active:
                del files[rel]
        try:
            self.p.stdin.close()
        except OSError:
            pass
        self.p.wait()
        self.p.stdout.close()
        setup = ['dir ' + d for d in dirs] + ['file %s %s' % (r, t) for r, t in sorted(files.items())]
        self.start(setup)

    def close(self):
        pass                                             # modsgate closes its port after each call

    def shutdown(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        self.p.wait()
        self.p.stdout.close()


@unittest.skipUnless(GATE and HOST, 'OWNERCLEAR_SEAM_MODSGATE and OWNERCLEAR_SEAM_HOST not given')
class Seam(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        active = 'file active .lib/snare.elemod %08x|.lib/kick.elemod %08x' % (crc('SNAREBYTES!'), crc('KICKBYTES'))
        self.h = Harness(SETUP + [active])
        self.addCleanup(lambda: self.h.shutdown())
        self.calls = []

    def call(self, *args):
        if args[:2] == ('telos', 'restart'):
            files, dirs = self.h.snapshot()             # what the loader held when RESTART came
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = modsgate.telos_main(['--unit', 'rytm'], list(args[1:]), port=self.h)
        self.calls.append((args, rc, out.getvalue()))
        if args[:2] == ('telos', 'restart') and rc == 0:
            self.h.boot(files, dirs)
        return rc, out.getvalue()

    def test_backup_clear_restore_through_modsgate_onto_telos_c(self):
        run = os.path.join(self.tmp.name, 'run')
        tel = ownerclear.Telos(self.call)
        before, dirs0 = self.h.files()
        man = ownerclear.backup(tel, run, 'rytm')
        _folder, m = ownerclear.load(man)
        names = sorted(e['name'] for e in m['entries'])
        self.assertEqual(names, sorted(['hat.elemod', 'k2.elemod', 'kick.elemod', LONG, 'snare.elemod']))
        tel = ownerclear.Telos(self.call, manifest=man)
        ownerclear.clear(tel, man, back=0, wait=30)
        self.assertEqual([r for r in self.h.files()[0] if r.startswith('.lib/')], [])
        said, diffs, expected = ownerclear.restore(tel, man, back=0, wait=30)
        self.assertEqual(diffs, [], said)
        self.assertEqual(len(expected), 1, expected)            # the empty transfers/ folder, named
        self.assertIn('empty transfers/ folder', expected[0])
        after, dirs1 = self.h.files()
        keep = lambda fs: {r: t for r, t in fs.items() if not r.startswith(('transfers/', '.status', '.build', 'active'))}
        self.assertEqual(keep(after), keep(before), said)         # every entry and pointer, byte for byte
        lines = lambda t: [l for l in t.split('|') if l.strip() and not l.startswith('#')]
        self.assertEqual(lines(after['active']), lines(before['active']))   # SET writes a `#` header line
        self.assertEqual(sorted(dirs1), sorted(set(dirs0) | {'transfers'}), said)
        owner = [a for a, _rc, _o in self.calls if '--owner' in a]
        self.assertTrue(owner and all('--manifest' in a for a in owner))
        self.assertTrue(any('TELOS DELETE OK' in o for _a, _rc, o in self.calls))

    def test_modsgate_refuses_what_the_manifest_does_not_hold(self):
        run = os.path.join(self.tmp.name, 'run')
        man = ownerclear.backup(ownerclear.Telos(self.call), run, 'rytm')
        rc, out = self.call('telos', 'delete', 'notthere.elemod', '--owner', '--manifest', man)
        self.assertEqual(rc, 3, out)
        rc, out = self.call('telos', 'format', '--owner', '--manifest', man)
        self.assertEqual(rc, 3, out)


if __name__ == '__main__':
    unittest.main()
