"""Offline tests for elkbench: scratch lock, state and config, the sample plans in tests\\, no
unit is touched (anything that would reach a unit is either refused first or captured before it
starts).

    python test_elkbench.py

The plan tests need an analoghealth checkout (its testplan.py reads the plans): set
ELKBENCH_TEST_ANALOGHEALTH, or have tools.analoghealth in your own config.toml; without one they
are skipped.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix='elkbench-test-')
PLANS = os.path.join(TMP, 'plans')


def write_fixtures():
    """The sample plans, with stand-in reference screens (128x64, 1 bit per pixel) and OS files
    beside them: the tests only hash those, and none is kept in the repo."""
    shutil.copytree(os.path.join(HERE, 'tests', 'plans'), PLANS)
    os.makedirs(os.path.join(PLANS, 'refs', 'menus'))
    for name, mark in (('global-menu', 300), ('project-menu', 600)):
        screen = bytearray(1024)
        screen[:16] = screen[-16:] = b'\xff' * 16          # top and bottom rows
        screen[mark] = 0x81
        with open(os.path.join(PLANS, 'refs', 'menus', name + '.bin'), 'wb') as fh:
            fh.write(screen)
    os.makedirs(os.path.join(TMP, 'os'))
    for name, tag in (('stock', 1), ('test-build', 2), ('remote-only', 3)):
        with open(os.path.join(TMP, 'os', name + '.syx'), 'wb') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x7F, tag, 0xF7]))


write_fixtures()


def find_analoghealth():
    if os.environ.get('ELKBENCH_TEST_ANALOGHEALTH'):
        return os.environ['ELKBENCH_TEST_ANALOGHEALTH']
    own = os.environ.get('ELKBENCH_CONFIG') or os.path.join(
        os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'elkbench', 'config.toml')
    try:
        with open(own, 'rb') as fh:
            return tomllib.load(fh).get('tools', {}).get('analoghealth')
    except (OSError, ValueError):
        return None


ANALOGHEALTH = find_analoghealth()
if ANALOGHEALTH and not os.path.isfile(os.path.join(ANALOGHEALTH, 'tools', 'testplan.py')):
    ANALOGHEALTH = None
toml_str = lambda p: "'%s'" % p          # TOML literal string: backslashes stay as they are
with open(os.path.join(TMP, 'config.toml'), 'w', encoding='utf-8') as fh:
    # no built-in starts unless a test gives some (the repo's starts/ would apply to every plan)
    fh.write('person = "the tester"\nevidence_root = %s\nstarts = %s\n\n[tools]\n'
             % (toml_str(os.path.join(TMP, 'evidence')), toml_str(os.path.join(TMP, 'no-starts'))))
    if ANALOGHEALTH:
        fh.write('analoghealth = %s\n' % toml_str(ANALOGHEALTH))
    fh.write('modsgate = %s\n' % toml_str(os.path.join(TMP, 'fake-modsgate.py')))
    fh.write('\n[units.rytm]\nstock = [%s]\nno_stats = [%s]\nrest = [%s]\n' % (
        toml_str(os.path.join(TMP, 'os', 'stock.syx')), toml_str(os.path.join(TMP, 'os', 'remote-only.syx')),
        toml_str(os.path.join(TMP, 'os', 'test-build.syx'))))
# A stand-in for modsgate.py: /mods as a JSON file (FAKE_MODS), the loader's .status in FAKE_STATUS
with open(os.path.join(TMP, 'fake-modsgate.py'), 'w', encoding='utf-8') as fh:
    fh.write('''import json, os, sys
st = os.environ['FAKE_MODS']
m = json.load(open(st)) if os.path.exists(st) else {}
a = sys.argv[sys.argv.index('--port') + 2:]
op, rest = a[0], a[1:]
def save():
    json.dump(m, open(st, 'w'))
if op == 'telos':
    # TELOS as a protocol-2 loader answers it (FAKE_TELOS: {protocol, entries {name: {on, data hex}},
    # files {.status: text}, stuck [names a DELETE answers OK for and keeps]}); none: no TELOS answer
    tp = os.environ.get('FAKE_TELOS')
    if not tp:
        sys.exit(0)
    T = json.load(open(tp))
    ents = T.setdefault('entries', {})
    T.setdefault('calls', []).append(rest)
    sub = rest[0]
    if sub == 'info':
        print('TELOS INFO OK entries=%d protocol=%d version=0.6' % (len(ents), T['protocol']))
    elif sub == 'list':
        for i, n in enumerate(sorted(ents)):
            print('ENTRY %d flags=%d state=1 code=0 size=%d crc=00000000 name=%s|title=x'
                  % (i, ents[n]['on'], len(bytes.fromhex(ents[n]['data'])), n))
        print('TELOS LIST OK %d' % len(ents))
    elif sub == 'read':
        n = rest[1]
        out = rest[rest.index('--out') + 1] if '--out' in rest else None
        if n == 'active':
            body = ''.join(k + '\\n' for k in sorted(ents) if ents[k]['on']).encode()
        elif n.startswith('.'):
            body = T.get('files', {}).get(n)
            body = body.encode('latin-1') if body is not None else None
        else:
            body = bytes.fromhex(ents[n]['data']) if n in ents else None
        if body is None:
            print('TELOS READ NOT_FOUND %s' % n)
        else:
            if out:
                open(out, 'wb').write(body)
            print('TELOS READ OK %s (%d bytes, crc 00000000)' % (n, len(body)))
    elif sub in ('delete', 'set'):
        n = rest[1]
        if not n.startswith('~T '):
            print('refused (write policy): telos %s %r: only ~T names' % (sub, n)); sys.exit(3)
        if n not in ents:
            print('TELOS %s NOT_FOUND %s' % (sub.upper(), n))
        elif sub == 'set':
            ents[n]['on'] = int(rest[2] == 'on'); print('TELOS SET OK %s %s' % (n, rest[2]))
        elif ents[n]['on']:
            print('TELOS DELETE IN_USE %s' % n)
        else:
            if n not in T.get('stuck', []):
                ents.pop(n)
            print('TELOS DELETE OK %s' % n)
    elif sub == 'put':
        n = os.path.basename(rest[1])
        ents[n] = {'on': int('--on' in rest), 'data': open(rest[1], 'rb').read().hex()}
        print('TELOS PUT OK %s' % n)
    elif sub == 'store-send':                # protocol 3: kept as .store.new for the next boot
        T.setdefault('files', {})['.store.new'] = open(rest[1], 'rb').read().decode('latin-1')
        print('TELOS STORE-SEND OK .store')
    elif sub == 'restart':                   # the boot puts a pending .store.new in place
        T.setdefault('files', {}).pop('.store.new', None)
        print('TELOS RESTART OK')
    json.dump(T, open(tp, 'w'))
    sys.exit(0)
if op == 'ls':
    if os.environ.get('FAKE_LS_FAIL') in ('*', rest[0] if rest else ''):   # the listing cannot be read
        print('REFUSED: no answer'); sys.exit(2)
    pre = rest[0] + '/' if rest else ''
    names = sorted({k[len(pre):].split('/')[0] + ('/' if '/' in k[len(pre):] else '') for k in m if k.startswith(pre)})
    for n in names:
        if n != '.dir':
            print('%s %d' % (n, 0 if n.endswith('/') else len(m[pre + n])))
elif op == 'mkdir':
    m[rest[0] + '/.dir'] = ''; save()
elif op == 'put':
    into = rest[1]
    pend = os.environ.get('FAKE_PENDING')   # 'new': a 0.12 pin (exit 0), 'old': an older pin (exit 2)
    for f in rest[2:]:
        k = into + '/' + os.path.basename(f)
        if pend and k in m:                 # a file in use: the route keeps the upload as NAME.new
            m[k + '.new'] = open(f, 'rb').read().hex(); save()
            if pend == 'old':
                print('REFUSED: the unit did not save /mods/%s: pending restart: %s' % (k, k))
                sys.exit(2)
            print('UPLOADED /mods/%s (3 bytes, CRC-32 0); in use, so it replaces the running file at the next restart' % k)
        else:
            m[k] = open(f, 'rb').read().hex()
    save()
elif op == 'active':
    m['active'] = '\\n'.join(rest); save()
elif op == 'get':
    body = open(os.environ['FAKE_STATUS']).read() if rest[0] == '.status' else m[rest[0]]
    open(rest[2], 'w').write(body)
elif op == 'plant-armed':
    armed = os.environ.get('FAKE_ARMED', '')
    if armed == 'policy':
        print('refused (write policy): no'); sys.exit(3)
    if armed == 'route':                    # not a DL_TEST_ARMED build: the route refuses dot names
        print('REFUSED: /mods/.armed: Invalid name'); sys.exit(2)
    if armed != 'hidden':                   # hidden: taken but never listed (a route that hides dot files)
        m['.armed'] = '61726d65640a'
    save(); print('UPLOADED /mods/.armed')
elif op == 'restore-active':
    m['active'] = open(rest[0]).read(); save()
elif op == 'rm':
    if rest[0] in os.environ.get('FAKE_HELD', '').split('|'):   # a file in use: the unit refuses the Clear
        print('REFUSED: /mods/%s is in use (its mod runs with a payload the unit keeps): restart the unit first' % rest[0])
        sys.exit(2)
    if rest[0] in m:
        m.pop(rest[0])
    else:
        under = [k for k in m if k.startswith(rest[0] + '/')]
        if not under or any(k != rest[0] + '/.dir' for k in under):
            sys.exit(2)                 # no such item, or a folder that is not empty
        m.pop(rest[0] + '/.dir')
    save()
''')
os.environ['ELKBENCH_CONFIG'] = os.path.join(TMP, 'config.toml')
os.environ['ELKBENCH_DIR'] = os.path.join(TMP, 'state')
os.environ['ELKLOCK_DIR'] = os.path.join(TMP, 'locks')
os.makedirs(os.environ['ELKLOCK_DIR'])
sys.path.insert(0, HERE)
import daemon      # noqa: E402

RUN_TREE = daemon.run_tree


def run_tree_through_run(cmd, timeout, cwd=None, env=None):
    """The tests stand in for tools by replacing daemon.subprocess.run, so run_tree goes through it
    here and they still see each call; MidiStall tests the real run_tree (RUN_TREE)."""
    r = daemon.subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=timeout)
    r.timed_out = False
    return r


daemon.run_tree = run_tree_through_run

class ScreenWaits(unittest.TestCase):
    def test_lines_from_summaries(self):
        summs = [{'screen_waits': [{'step': 'save', 'ref': 'saved.bin', 'ms': 1830, 'since_step_before_ms': 1902}]},
                 {}, {'screen_waits': [{'step': 'boot', 'ref': 'home.bin', 'ms': 12, 'since_step_before_ms': None}]}]
        self.assertEqual(daemon.screen_wait_lines(summs), [
            'screen wait [save] saved.bin: 1830 ms (1902 ms after the step before ended)',
            'screen wait [boot] home.bin: 12 ms'])
        many = [{'screen_waits': [{'step': 's', 'ref': 'r.bin', 'ms': i, 'since_step_before_ms': i} for i in range(23)]}]
        out = daemon.screen_wait_lines(many)
        self.assertEqual((len(out), out[-1]), (21, '(3 more screen waits in summary.json)'))
        self.assertEqual(daemon.screen_wait_lines([{'steps': []}]), [])        # an older analoghealth


class ModsSteps(unittest.TestCase):
    """The Drive Loader steps elkbench runs between a plan's parts (modsteps.py), against a stand-in
    modsgate, and the rest OS release accepts."""

    def setUp(self):
        self.d = daemon.Daemon()
        self.s = daemon.Session('test-session-mods', os.getpid(), TMP)
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.dir = tempfile.mkdtemp(dir=TMP)
        os.environ.pop('FAKE_TELOS', None)
        self.addCleanup(os.environ.pop, 'FAKE_TELOS', None)
        os.environ['FAKE_MODS'] = os.path.join(self.dir, 'mods.json')
        os.environ['FAKE_STATUS'] = os.path.join(self.dir, 'status.txt')
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({'active': 'OWNER.elemod', 'OWNER.elemod': '00'}, fh)
        with open(os.path.join(self.dir, 'a.elemod'), 'wb') as fh:
            fh.write(b'mod')

    def run_step(self, line):
        return self.d.mods_stage(self.s, 'rytm', 'emulator', line, self.dir)(0, '')

    def mods(self):
        with open(os.environ['FAKE_MODS']) as fh:
            return json.load(fh)

    def telos(self, protocol=2, entries=None, files=None, stuck=()):
        os.environ['FAKE_TELOS'] = os.path.join(self.dir, 'telos.json')
        with open(os.environ['FAKE_TELOS'], 'w') as fh:
            json.dump(dict(protocol=protocol, entries=entries or {}, files=files or {}, stuck=list(stuck)), fh)

    def telos_state(self):
        with open(os.environ['FAKE_TELOS']) as fh:
            return json.load(fh)

    def test_protocol_2_status_by_read(self):
        """Protocol 2 (no /mods route): expect-status and expect-mods READ .status; no route call."""
        self.telos(files={'.status': 'drive-loader 0.21\nboot: 1 mods\ndl256-001 loaded 0 0\n'})
        os.environ['FAKE_STATUS'] = os.path.join(self.dir, 'no-such-status.txt')   # a route get would fail
        rc, out = self.run_step('expect-status "boot: 1 mods"')
        self.assertEqual(rc, 0, out)
        rc, out = self.run_step('expect-mods 1 loaded dl256-001')
        self.assertEqual(rc, 0, out)
        calls = [c[0] for c in self.telos_state()['calls']]
        self.assertEqual(calls, ['info', 'read', 'info', 'read'])

    def test_protocol_unknown_fails_the_step(self):
        """INFO answered, but not OK (BUSY past the wait, say): route or no route is not known, so the
        step fails without touching /mods."""
        self.telos(protocol=2)
        gate = os.path.join(self.dir, 'busy-gate.py')
        real = self.d.modsgate

        def busy(s, unit, tgt, log, *args, timeout=900):
            if args[:2] == ('telos', 'info'):
                return 0, 'TELOS INFO BUSY\n'
            return real(s, unit, tgt, log, *args, timeout=timeout)
        self.d.modsgate = busy
        try:
            rc, out = self.run_step('expect-status "boot"')
        finally:
            self.d.modsgate = real
        self.assertEqual(rc, 1, out)
        self.assertIn('TELOS INFO was not answered OK', out)
        self.assertEqual([c[0] for c in self.telos_state().get('calls', [])], [])

    def test_protocol_1_keeps_the_route(self):
        """A loader answering protocol 1 (or no TELOS at all) reads .status over the route as before."""
        self.telos(protocol=1)
        with open(os.environ['FAKE_STATUS'], 'w') as fh:
            fh.write('boot: 2 mods\n')
        rc, out = self.run_step('expect-status "boot: 2 mods"')
        self.assertEqual(rc, 0, out)
        self.assertEqual([c[0] for c in self.telos_state()['calls']], ['info'])

    def test_protocol_2_route_only_steps_fail_naming_telos(self):
        self.telos()
        for line, use in (('mods-put "~T BASE" a.elemod', 'telos put'),
                          ('mods-remove "~T BASE"', 'telos delete'),
                          ('mods-active "~T BASE/a.elemod"', 'telos set'),
                          ('mods-plant-armed', 'no TELOS command')):
            rc, out = self.run_step(line)
            self.assertEqual(rc, 1, line)
            self.assertIn('TELOS protocol 2', out)
            self.assertIn(use, out)
        self.assertNotIn('~T BASE/a.elemod', self.mods())

    def test_protocol_2_expect_mods_file(self):
        self.telos(entries={'~T a-0.1.elemod': {'on': 1, 'data': '00'}, 'hello-0.1.elemod': {'on': 0, 'data': '01'}},
                   files={'.status': 'x', '.build': 'b'})
        rc, out = self.run_step('expect-mods-file "~T a-0.1.elemod" not=".units" active not="~T B-0.1.elemod"')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok /mods/.units not there (READ NOT_FOUND)', out)
        rc, out = self.run_step('expect-mods-file not="~T A-0.1.ELEMOD"')       # any case, as the route's
        self.assertEqual(rc, 1, out)
        rc, out = self.run_step('expect-mods-file "~T BASE/a.elemod"')
        self.assertEqual(rc, 1, out)
        self.assertIn('no /mods folders over TELOS', out)

    def test_protocol_2_backup_and_read_step(self):
        self.telos(entries={'~T a-0.1.elemod': {'on': 1, 'data': '616263'}, 'hello-0.1.elemod': {'on': 0, 'data': '68'}},
                   files={'.status': 'boot: 1 mods\n', '.build': 'B', '.store': 'S'})
        rc, out = self.run_step('mods-backup')
        self.assertEqual(rc, 0, out)
        self.assertIn('PARTIAL, TELOS protocol 2', out)
        dest = re.search(r'into (\S+mods-backup-\d+)', out).group(1)
        with open(os.path.join(dest, '~T a-0.1.elemod'), 'rb') as fh:
            self.assertEqual(fh.read(), b'abc')
        with open(os.path.join(dest, 'INDEX.tsv'), encoding='utf-8') as fh:
            index = fh.read()
        self.assertIn('# PARTIAL', index)
        self.assertIn('.units\t-\tNOT_FOUND\t-', index)
        self.assertIn('hello-0.1.elemod\t1\t1\t', index)
        rc, out = self.run_step('telos read .status save st.txt')
        self.assertEqual(rc, 0, out)
        with open(os.path.join(self.s.folder('rytm'), 'emulator', 'st.txt')) as fh:
            self.assertEqual(fh.read(), 'boot: 1 mods\n')
        rc, out = self.run_step('telos read .units')
        self.assertEqual(rc, 1, out)
        self.assertIn('answered NOT_FOUND, expected OK', out)
        rc, out = self.run_step('telos read .units expect=NOT_FOUND')
        self.assertEqual(rc, 0, out)

    def test_protocol_2_active_saved_and_set_back(self):
        """telos put on saves active by READ (and which entries are on); mods-active restore sets the
        ~T entries back by SET and reads active back byte for byte."""
        self.telos(entries={'hello-0.1.elemod': {'on': 1, 'data': '68'}})
        with open(os.path.join(self.dir, '~T b-0.1.elemod'), 'wb') as fh:
            fh.write(b'mod')
        rc, out = self.run_step('telos put "~T b-0.1.elemod" on')
        self.assertEqual(rc, 0, out)
        self.assertIn('saved /mods/active by READ', out)
        self.assertEqual(self.telos_state()['entries']['~T b-0.1.elemod']['on'], 1)
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertIn('set back by TELOS SET: ~T b-0.1.elemod off; read back byte for byte', out)
        self.assertEqual(self.telos_state()['entries']['hello-0.1.elemod']['on'], 1)    # the owner's: untouched
        self.assertNotIn(('rytm', 'emulator'), self.s.mods_saved)

    def route_saved_active(self, body):
        """/mods/active as a protocol-1 (route) mods step saved it, before a flash onto protocol 2."""
        path = None
        if body is not None:
            path = os.path.join(self.dir, 'mods-active-saved-route.bin')
            with open(path, 'wb') as fh:
                fh.write(body)
        self.s.mods_saved[('rytm', 'emulator')] = path

    def test_route_saved_restored_on_protocol_2(self):
        """active saved over the route (0.20), the loader now protocol 2 (0.21): the ~T entries go back
        by SET to the saved lines, active read back; the owner's untouched; no route call."""
        self.route_saved_active(b'.lib/hello-0.1.elemod 1a2b3c4d\n.lib/~T a-0.1.elemod 00ff00ff\n')
        self.telos(entries={'hello-0.1.elemod': {'on': 1, 'data': '68'}, '~T a-0.1.elemod': {'on': 1, 'data': '61'},
                            '~T b-0.1.elemod': {'on': 1, 'data': '62'}})
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertIn('saved over the route', out)
        self.assertIn('set back by TELOS SET: ~T b-0.1.elemod off', out)
        self.assertIn('~T lines as saved (~T a-0.1.elemod)', out)
        self.assertNotIn('owner\'s lines differ', out)
        st = self.telos_state()
        self.assertEqual(st['entries']['hello-0.1.elemod']['on'], 1)
        self.assertFalse([c for c in st['calls'] if c[0] == 'set' and not c[1].startswith('~T ')])
        self.assertNotIn(('rytm', 'emulator'), self.s.mods_saved)

    def test_route_saved_owner_differs_reported(self):
        """The owner's lines changed (the move, the owner's own entries): reported, not failed."""
        self.route_saved_active(b'.lib/hello-0.1.elemod 1a2b3c4d\n')
        self.telos(entries={'hello-0.1.elemod': {'on': 0, 'data': '68'}, 'other-0.2.elemod': {'on': 1, 'data': '6f'},
                            '~T a-0.1.elemod': {'on': 1, 'data': '61'}})
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertIn('set back by TELOS SET: ~T a-0.1.elemod off', out)
        self.assertIn('owner\'s lines differ, left as the loader has them', out)
        self.assertIn('saved hello-0.1.elemod, now other-0.2.elemod', out)
        self.assertEqual(self.telos_state()['entries']['other-0.2.elemod']['on'], 1)

    def test_route_saved_none_on_protocol_2(self):
        """No active before the run (route), now protocol 2: the ~T entries set off, no route rm."""
        self.route_saved_active(None)
        self.telos(entries={'~T a-0.1.elemod': {'on': 1, 'data': '61'}})
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertIn('there was none', out)
        self.assertEqual(self.telos_state()['entries']['~T a-0.1.elemod']['on'], 0)

    def test_route_saved_t_entry_gone_fails(self):
        """A ~T entry on in the saved active and no longer listed: not as saved, so it fails (the
        claim is kept at release)."""
        self.route_saved_active(b'.lib/~T a-0.1.elemod 00ff00ff\n')
        self.telos(entries={})
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 1, out)
        self.assertIn('no longer listed: ~T a-0.1.elemod', out)
        self.assertIn(('rytm', 'emulator'), self.s.mods_saved)

    def test_put_active_expect_restore(self):
        rc, out = self.run_step('mods-put "~T BASE" a.elemod')
        self.assertEqual(rc, 0, out)
        self.assertIn('~T BASE/a.elemod', self.mods())
        rc, out = self.run_step('mods-active "~T BASE/a.elemod"')
        self.assertEqual(rc, 0, out)
        self.assertIn('saved /mods/active', out)
        self.assertEqual(self.mods()['active'], '~T BASE/a.elemod')
        rc, out = self.run_step('mods-active none')            # a second one saves nothing again
        self.assertNotIn('saved', out)
        with open(os.environ['FAKE_STATUS'], 'w') as fh:
            fh.write('drive-loader route\nboot: 1 us (checks 0, link 0, inits 0)\nmine loaded 0 0\n')
        self.assertEqual(self.run_step('expect-mods 1 loaded mine')[0], 0)
        rc, out = self.run_step('expect-mods 2 loaded')
        self.assertEqual(rc, 1)
        self.assertIn('expected 2', out)
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.mods()['active'], 'OWNER.elemod')
        self.assertNotIn(('rytm', 'emulator'), self.s.mods_saved)

    def test_remove(self):
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        rc, out = self.run_step('mods-remove "~T BASE"')
        self.assertEqual(rc, 0, out)
        self.assertIn('1 file(s)', out)
        self.assertFalse([k for k in self.mods() if k.startswith('~T BASE')])
        self.assertIn('OWNER.elemod', self.mods())             # nothing else touched
        rc, out = self.run_step('mods-remove "~T BASE"')         # gone: says so, removes nothing
        self.assertEqual(rc, 1)
        self.assertIn('not there', out)

    def test_clear_refused(self):
        """mods-clear-refused: a Clear of a file in use is refused, the file is listed at the same size
        and its payload line stays; a file not in use is never sent a Clear; a Clear that deletes fails."""
        self.addCleanup(os.environ.pop, 'FAKE_HELD', None)
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        with open(os.environ['FAKE_STATUS'], 'w') as fh:
            fh.write('payloads: 1 kept, 0 lost\npayload 163e1d60 3 /mods/~T BASE/a.elemod\n')
        os.environ['FAKE_HELD'] = '~T BASE/a.elemod'
        rc, out = self.run_step('mods-clear-refused "~T BASE" a.elemod')
        self.assertEqual(rc, 0, out)
        self.assertIn('the Clear was refused (REFUSED: /mods/~T BASE/a.elemod is in use', out)
        self.assertIn('still listed at 6 bytes', out)   # the stand-in keeps hex
        self.assertIn('~T BASE/a.elemod', self.mods())
        os.environ['FAKE_HELD'] = ''                            # the unit would delete it
        rc, out = self.run_step('mods-clear-refused "~T BASE" a.elemod')
        self.assertEqual(rc, 1)
        self.assertIn('not refused as in use', out)
        self.assertNotIn('~T BASE/a.elemod', self.mods())
        with open(os.environ['FAKE_STATUS'], 'w') as fh:        # not in use: nothing sent
            fh.write('payloads: 0 kept, 0 lost\n')
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        rc, out = self.run_step('mods-clear-refused "~T BASE" a.elemod')
        self.assertEqual(rc, 1)
        self.assertIn('not in use', out)
        self.assertIn('~T BASE/a.elemod', self.mods())
        rc, out = self.run_step('mods-clear-refused "~T BASE" b.elemod')
        self.assertEqual(rc, 1)
        self.assertIn('not listed before', out)

    def test_put_pending(self):
        """mods-put --pending: an upload over a file in use, kept as NAME.new (0.12 pin: exit 0; older
        pin: exit 2 with the route's pending restart note); both listed after."""
        self.addCleanup(os.environ.pop, 'FAKE_PENDING', None)
        rc, out = self.run_step('mods-put "~T BASE" --pending a.elemod')    # nothing there to be in use
        self.assertEqual(rc, 1)
        self.assertIn('is not there', out)
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        rc, out = self.run_step('mods-put "~T BASE" --pending a.elemod')    # saved in place: not pending
        self.assertEqual(rc, 1)
        self.assertIn('not all of a.elemod, a.elemod.new', out)
        for pin in ('new', 'old'):
            m = self.mods()
            m.pop('~T BASE/a.elemod.new', None)
            with open(os.environ['FAKE_MODS'], 'w') as fh:
                json.dump(m, fh)
            os.environ['FAKE_PENDING'] = pin
            rc, out = self.run_step('mods-put "~T BASE" --pending a.elemod')
            self.assertEqual(rc, 0, (pin, out))
            self.assertIn('kept as .new', out)
            self.assertIn('exit %d' % (0 if pin == 'new' else 2), out)
            self.assertIn('~T BASE/a.elemod.new', self.mods())
            rc, out = self.run_step('mods-put "~T BASE" --pending a.elemod')    # a .new already there
            self.assertEqual(rc, 1)
            self.assertIn('no .new of them before the put', out)
        os.environ['FAKE_PENDING'] = 'old'                    # the plain form still fails on exit 2
        rc, out = self.run_step('mods-put "~T BASE" a.elemod')
        self.assertEqual(rc, 1)
        self.assertIn('exit 2', out)

    def test_plain_put_refuses_a_file_in_use(self):
        """A plain mods-put saves in place or fails (decided 2026-11-22): over a file in use it is refused
        before the upload when .status names the file, else after it on either pin; --pending is the way."""
        self.addCleanup(os.environ.pop, 'FAKE_PENDING', None)
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        rc, out = self.run_step('mods-put "~T BASE" a.elemod')                # in place, again: still fine
        self.assertEqual(rc, 0, out)
        with open(os.environ['FAKE_STATUS'], 'w') as fh:                      # .status: the file is in use
            fh.write('drive-loader route\npayloads: 1 kept, 0 lost\npayload 163e1d60 3 /mods/~T BASE/a.elemod\n')
        os.environ['FAKE_PENDING'] = 'new'
        rc, out = self.run_step('mods-put "~T BASE" a.elemod')
        self.assertEqual(rc, 1)
        self.assertIn('/mods/~T BASE/a.elemod in use', out)
        self.assertIn('nothing sent', out)
        self.assertIn('--pending', out)
        self.assertNotIn('~T BASE/a.elemod.new', self.mods())                 # refused before the upload
        os.remove(os.environ['FAKE_STATUS'])                                   # no .status to go by: after it
        for pin, code in (('new', 0), ('old', 2)):
            m = self.mods()
            m.pop('~T BASE/a.elemod.new', None)
            with open(os.environ['FAKE_MODS'], 'w') as fh:
                json.dump(m, fh)
            os.environ['FAKE_PENDING'] = pin
            rc, out = self.run_step('mods-put "~T BASE" a.elemod')
            self.assertEqual(rc, 1, (pin, out))
            self.assertIn('exit %d: the unit kept the upload as .new' % code, out)
            self.assertIn('mods-put "~T BASE" --pending', out)
        m = self.mods()
        m.pop('~T BASE/a.elemod.new', None)
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump(m, fh)
        rc, out = self.run_step('mods-put "~T BASE" --pending a.elemod')      # --pending as before
        self.assertEqual(rc, 0, out)

    def test_expect_status(self):
        with open(os.environ['FAKE_STATUS'], 'w') as fh:
            fh.write('drive-loader route\nboot: 1 us (checks 0, link 0, inits 0)\npayloads: 1 kept, 0 lost\n'
                     'updates at boot: 1 applied, 0 failed\npending /mods/~T PAY/~T p-0.1.elemod\np loaded 0 0\n')
        rc, out = self.run_step('expect-status "updates at boot: 1 applied" "pending /mods/~T PAY/~T p-0.1.elemod"')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok expect-status: 2 text(s) found', out)
        rc, out = self.run_step('expect-status "updates at boot: 2 applied"')
        self.assertEqual(rc, 1)
        self.assertIn('/mods/.status as read:', out)
        self.assertIn('  | payloads: 1 kept, 0 lost', out)
        rc, out = self.run_step('expect-mods 2 loaded')                     # a failed expect-mods shows it too
        self.assertEqual(rc, 1)
        self.assertIn('  | p loaded 0 0', out)

    def test_plant_armed(self):
        """mods-plant-armed: modsgate plant-armed, then /mods listed with .armed in it; a policy refusal
        (exit 3), a route refusal (exit 2: not a DL_TEST_ARMED build) or no .armed listed after fails."""
        self.addCleanup(os.environ.pop, 'FAKE_ARMED', None)
        for armed, says in (('policy', 'the write policy refused /mods/.armed (refused (write policy): no)'),
                            ('route', 'not a DL_TEST_ARMED build'),
                            ('hidden', 'uploaded, but /mods does not list it')):
            os.environ['FAKE_ARMED'] = armed
            rc, out = self.run_step('mods-plant-armed')
            self.assertEqual(rc, 1, (armed, out))
            self.assertIn(says, out)
            self.assertNotIn('.armed', self.mods())
        self.assertNotIn(('rytm', 'emulator'), self.s.mods_dots)
        os.environ['FAKE_ARMED'] = ''
        rc, out = self.run_step('mods-plant-armed')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok mods-plant-armed: /mods/.armed planted and listed', out)
        self.assertIn('.armed', self.mods())
        self.assertIn(('rytm', 'emulator'), self.s.mods_dots)

    def test_plant_armed_cut_listing(self):
        """A /mods listing of 254+ rows after the plant may be cut: not shown planted."""
        m = self.mods()
        m.update({'~T F%03d.elemod' % i: '00' for i in range(260)})
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump(m, fh)
        rc, out = self.run_step('mods-plant-armed')
        self.assertEqual(rc, 1)
        self.assertIn('the listing may be cut', out)

    def test_expect_mods_file(self):
        """expect-mods-file: present and absent, in folders, from fresh listings; a folder not listed
        is never listed itself; an unreadable or cut listing fails either form."""
        self.assertEqual(self.run_step('mods-put "~T BASE" a.elemod')[0], 0)
        rc, out = self.run_step('expect-mods-file OWNER.elemod "~T BASE/a.elemod" "~T BASE/" '
                                '"not=~T BASE/b.elemod" "not=~T NONE/x.elemod" not=owner.elemod.new')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok expect-mods-file: 6 path(s)', out)
        self.assertIn('its folder /mods/~T NONE is not listed', out)
        with open(os.path.join(self.s.folder('rytm'), 'emulator', 'mods-steps.log'), encoding='utf-8') as fh:
            self.assertNotIn('ls ~T NONE', fh.read())               # never asked for a folder not listed
        for line, says in (('expect-mods-file "~T BASE/b.elemod"', 'FAIL: /mods/~T BASE/b.elemod not listed'),
                           ('expect-mods-file "~T BASE"', 'not listed (listed as ~T BASE/)'),   # a folder, not a file
                           ('expect-mods-file not=owner.ELEMOD', 'listed as OWNER.elemod'),       # any case
                           ('expect-mods-file "~T NONE/x.elemod"', 'its folder is not listed')):
            rc, out = self.run_step(line)
            self.assertEqual(rc, 1, (line, out))
            self.assertIn(says, out)
            self.assertIn('/mods as listed:', out)
        self.addCleanup(os.environ.pop, 'FAKE_LS_FAIL', None)
        os.environ['FAKE_LS_FAIL'] = '~T BASE'                       # the folder's listing fails
        rc, out = self.run_step('expect-mods-file "not=~T BASE/b.elemod"')
        self.assertEqual(rc, 1, out)
        self.assertIn('/mods/~T BASE could not be listed, so nothing is judged from it', out)
        os.environ['FAKE_LS_FAIL'] = '*'
        rc, out = self.run_step('expect-mods-file not=nothing.elemod')
        self.assertEqual(rc, 1, out)
        self.assertIn('FAIL: not=/mods/nothing.elemod: /mods could not be listed', out)

    def test_expect_mods_file_cut_listing(self):
        m = self.mods()
        m.update({'F%03d.elemod' % i: '00' for i in range(253)})     # 255 rows with OWNER and active
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump(m, fh)
        for line in ('expect-mods-file OWNER.elemod', 'expect-mods-file not=nothing.elemod'):
            rc, out = self.run_step(line)
            self.assertEqual(rc, 1, (line, out))
            self.assertIn('lists 255 rows, where a listing may be cut (254)', out)

    def test_expect_mods_file_dots(self):
        """not=.armed passes only after a listing this session showed a dot file (a DL_TEST_ARMED 0.1
        route): a route that hides dot files would show it absent whatever it holds."""
        rc, out = self.run_step('expect-mods-file not=.armed')
        self.assertEqual(rc, 1, out)
        self.assertIn('absence not shown', out)
        self.assertEqual(self.run_step('mods-plant-armed')[0], 0)
        rc, out = self.run_step('expect-mods-file .armed')
        self.assertEqual(rc, 0, out)
        m = self.mods()
        m.pop('.armed')                                     # the boot deleted it
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump(m, fh)
        rc, out = self.run_step('expect-mods-file not=.armed not=.status.bak')
        self.assertEqual(rc, 0, out)
        self.assertIn('absent, as expected: not=/mods/.armed', out)

    def test_data_text(self):
        """data text /mods/NAME: the file read through modsgate get, shown as plain text."""
        self.s.folder = lambda unit: self.dir
        rc = self.d.data_text(self.s, {'unit': 'rytm', 'name': 'act.txt'}, 'emulator', '/mods/active')
        self.assertTrue(rc[0].startswith('ok: '), rc)
        self.assertIn('  OWNER.elemod', rc)
        with open(os.path.join(self.dir, 'act.txt')) as fh:
            self.assertEqual(fh.read(), 'OWNER.elemod')
        with open(os.environ['FAKE_STATUS'], 'w') as fh:
            fh.write('drive-loader route\npayloads: 1 kept, 0 lost\n')
        rc = self.d.data_text(self.s, {'unit': 'rytm'}, 'emulator', '/mods/.status')
        self.assertIn('  payloads: 1 kept, 0 lost', rc)
        for bad in ('/mods/', '/projects/1', '/mods/../x'):
            with self.assertRaises(daemon.Refused):
                self.d.data_text(self.s, {'unit': 'rytm'}, 'emulator', bad)
        with self.assertRaises(daemon.Refused):
            self.d.data_text(self.s, {'unit': 'digitone'}, 'emulator', '/mods/.status')

    def test_emulator_backup_never_reaches_the_unit(self):
        self.assertEqual(self.run_step('mods-active none')[0], 0)
        self.assertIn(('rytm', 'emulator'), self.s.mods_saved)
        self.assertNotIn(('rytm', 'hardware'), self.s.mods_saved)
        log = []
        self.assertEqual(self.d.mods_restore(self.s, 'rytm', 'hardware', log),
                         (True, 'no /mods/active saved: nothing to write back'))
        self.assertEqual(log, [])

    def test_no_active_before_is_removed(self):
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({}, fh)
        self.run_step('mods-active none')
        self.assertIn('active', self.mods())
        rc, out = self.run_step('mods-active restore')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('active', self.mods())

    def test_a4_steps_name_the_unit(self):
        """On the A4, modsgate gets --unit a4 (the policy records in the A4 claim's manifest); the
        Rytm's calls stay as they were. The steps themselves run the same."""
        cmd, _env = self.d.mods_cmd(self.s, 'a4', 'emulator', 'ls')
        self.assertEqual(cmd[cmd.index(daemon.MODSGATE) + 1:], ['--unit', 'a4', '--port', 'tcp:127.0.0.1:1', 'ls'])
        cmd, _env = self.d.mods_cmd(self.s, 'rytm', 'emulator', 'ls')
        self.assertNotIn('--unit', cmd)
        cmd, _env = self.d.mods_cmd(self.s, 'a4', 'hardware', 'ls')
        self.assertEqual(cmd[cmd.index(daemon.MODSGATE) + 1:], ['--unit', 'a4', '--port', 'Analog Four', 'ls'])
        step = lambda line: self.d.mods_stage(self.s, 'a4', 'emulator', line, self.dir)(0, '')  # noqa: E731
        rc, out = step('mods-put "~T BASE" a.elemod')
        self.assertEqual(rc, 0, out)
        self.assertIn('~T BASE/a.elemod', self.mods())
        rc, out = step('mods-active "~T BASE/a.elemod"')
        self.assertEqual(rc, 0, out)
        self.assertIn(('a4', 'emulator'), self.s.mods_saved)
        self.assertEqual(step('mods-active restore')[0], 0)
        self.assertEqual(self.mods()['active'], 'OWNER.elemod')
        self.assertEqual(step('mods-remove "~T BASE"')[0], 0)

    def test_mods_steps_only_on_loader_units(self):
        plan = [('load', ['mods-put "~T BASE" a.elemod'])]
        self.d.check_mods_steps('a4', plan, None, 0, self.dir)
        with self.assertRaisesRegex(daemon.Refused, 'Rytm and the A4'):
            self.d.check_mods_steps('digitone', plan, None, 0, self.dir)

    def test_emulator_writes_use_scratch_locks(self):
        _cmd, env = self.d.mods_cmd(self.s, 'rytm', 'emulator', 'ls')
        self.assertNotEqual(env['ELKLOCK_DIR'], os.environ['ELKLOCK_DIR'])

    def test_rest_os(self):
        rest = daemon.sha256(os.path.join(TMP, 'os', 'test-build.syx'))
        other = daemon.sha256(os.path.join(TMP, 'os', 'remote-only.syx'))
        self.assertTrue(self.d.is_rest('rytm', rest))
        self.assertFalse(self.d.is_rest('rytm', other))
        self.assertEqual(self.d.os_label('rytm', ('test-build.syx', False, rest)), 'rest OS')
        self.assertEqual(self.d.os_label('rytm', ('remote-only.syx', False, other)), 'NOT STOCK')
        self.assertFalse(self.d.is_rest('a4', rest))

    def test_plan_with_mods_steps(self):
        plan = os.path.join(self.dir, 'p.txt')
        with open(plan, 'w') as fh:
            fh.write('format = 1\nname = m\nunit = rytm\n\n[start]\nexpect-screen s\n\n[load]\n'
                     'say proves setup: mods\nmods-put "~T BASE" a.elemod\nmods-active "~T BASE/a.elemod"\n'
                     'power-cycle\nexpect-mods 1 loaded\n')
        try:
            info = self.d.plan_info(plan)
        except daemon.Refused as e:
            self.skipTest('plan_info needs testplan here: %s' % e)
        self.assertEqual(len(info['mods_steps']), 3)
        self.assertEqual(len(info['stages']), 4)
        self.assertEqual([os.path.basename(f) for f, _d, _n in info['mods_files']], ['a.elemod'])
        self.assertEqual(len(daemon.stage_parts(info['steps'])), 5)

    def test_snapshot_rest_splits_at_mods_steps(self):
        """snapshot-after with mods steps after the setup: the rest runs in parts with a mods
        stage between (T488: it ran as one testplan part, which failed at 'unknown step mods-put')."""
        plan = os.path.join(self.dir, 'p.txt')
        with open(plan, 'w') as fh:
            fh.write('format = 1\nname = m\nunit = rytm\nsnapshot-after = setup\n\n[setup]\nexpect-screen s\n\n'
                     '[load]\nsay proves setup: mods\nmods-put "~T BASE" a.elemod\nexpect-screen t\n')
        try:
            info = self.d.plan_info(plan)
        except daemon.Refused as e:
            self.skipTest('plan_info needs testplan here: %s' % e)
        self.assertEqual(info['setup'], 1)
        self.assertFalse(info['power_cycles'] or info['replugs'])
        self.d.twin = lambda info, rec, sid, sections=None, tag='', **k: [n for n, _ in sections]
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.d.emulators[(self.s.sid, 'rytm')] = {}
        for have in (True, False):
            started = []
            st = self.d.snapshot_stages(self.s, info, {'have': have, 'store': os.path.join(self.dir, 'none')},
                                        'tcp:127.0.0.1:1', started)
            names = [getattr(x, '__name__', None) for x in st]
            rest = names[-3:]
            self.assertEqual(rest[0], 'part 1 of the plan', names)
            self.assertTrue(callable(st[-2]) and rest[1] != 'part 2 of the plan', names)   # the mods stage
            self.assertEqual(rest[2], 'part 2 of the plan', names)
            self.assertEqual(len(st), 3 if have else 4, names)


needs_runner = unittest.skipUnless(ANALOGHEALTH, 'no analoghealth checkout (ELKBENCH_TEST_ANALOGHEALTH)')


class Launcher:
    """launcher.py over stdio, as Claude Code drives it."""

    def __init__(self, session, code=HERE, **env):
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=session, CLAUDE_PID=str(os.getpid()), **env)
        self.p = subprocess.Popen([sys.executable, os.path.join(code, 'launcher.py')], env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.n = 0

    def rpc(self, method, params=None):
        self.n += 1
        self.p.stdin.write((json.dumps({'jsonrpc': '2.0', 'id': self.n, 'method': method,
                                        'params': params or {}}) + '\n').encode())
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def write(self, msg):
        self.p.stdin.write((json.dumps(msg) + '\n').encode())
        self.p.stdin.flush()

    def read(self):
        return json.loads(self.p.stdout.readline())

    def call(self, tool, **args):
        r = self.rpc('tools/call', {'name': tool, 'arguments': args})['result']
        return r['content'][0]['text'], r['isError']

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)
        self.p.stdout.close()


def forget_passes():
    try:
        os.remove(os.path.join(os.environ['ELKBENCH_DIR'], 'emulator-passes.json'))
    except OSError:
        pass


def read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


@needs_runner
class OverMcp(unittest.TestCase):
    def test_launcher_and_daemon(self):
        forget_passes()
        L = Launcher('test-session-a')
        try:
            init = L.rpc('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                        'clientInfo': {'name': 't', 'version': '0'}})
            self.assertEqual(init['result']['serverInfo']['name'], 'elkbench')
            names = [t['name'] for t in L.rpc('tools/list')['result']['tools']]
            self.assertIn('approve_plan', names)
            self.assertEqual(len(names), 28)
            self.assertTrue({'cancel', 'clear_slots'} <= set(names), names)
            self.assertIn('stall_cycle', names)
            text, err = L.call('status')
            self.assertTrue(text.startswith('ok: 0 claim'), text)
            text, err = L.call('run_plan', plan=os.path.join(PLANS, 'menus.txt'), target='hardware')
            self.assertTrue(err and 'claim rytm first' in text, text)
            text, err = L.call('claim', unit='rytm', purpose='elkbench selftest (scratch locks)')
            self.assertFalse(err, text)
            text, err = L.call('run_plan', plan=os.path.join(PLANS, 'menus.txt'), target='hardware')
            self.assertTrue(err and 'no passing emulator run' in text, text)
            text, err = L.call('steps', unit='rytm', target='hardware', steps='peek 0 4')
            self.assertTrue(err and 'not allowed' in text, text)
            text, err = L.call('claim', unit='syntakt', purpose='x')
            self.assertTrue(err and 'unknown device' in text, text)
            # a second session sees the unit busy and gets nothing
            M = Launcher('test-session-b')
            try:
                text, err = M.call('claim', unit='rytm', purpose='second session')
                self.assertTrue(err and 'BUSY' in text, text)
            finally:
                M.close()
            text, err = L.call('status')
            self.assertIn('held: rytm', text)
            log = os.path.join(os.environ['ELKBENCH_DIR'], 'calls.jsonl')
            rows = [json.loads(l) for l in read(log).splitlines()]
            self.assertTrue(all(r.get('session') for r in rows))
            self.assertIn('test-session-b', {r['session'] for r in rows})
        finally:
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                           env=dict(os.environ, CLAUDE_CODE_SESSION_ID='test-session-a'), capture_output=True)
            L.close()


class RestartForNewerCode(unittest.TestCase):
    """A copy of the code with its own daemon: newer code on disk waits for elklock, not for
    sessions to check claims."""

    def setUp(self):
        self.code = os.path.join(TMP, 'code')
        shutil.rmtree(self.code, ignore_errors=True)
        os.makedirs(self.code)
        for f in ('daemon.py', 'launcher.py', 'batch.py', 'plancheck.py', 'modsteps.py', 'emuruntime.py', 'ownerclear.py', 'headroom.py', 'handover.py',
                  'failtypes.py', 'flashsettle.py', 'secondtry.py', 'plansections.py'):
            shutil.copy(os.path.join(HERE, f), self.code)
        shutil.copytree(os.path.join(HERE, 'elklock'), os.path.join(self.code, 'elklock'),
                        ignore=shutil.ignore_patterns('__pycache__'))
        self.state = os.path.join(TMP, 'state-' + self._testMethodName)    # a daemon of its own
        self.L = Launcher('test-session-r', self.code, ELKBENCH_DIR=self.state)
        self.env = dict(os.environ, CLAUDE_CODE_SESSION_ID='test-session-r')

    def tearDown(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.env, capture_output=True)
        self.L.close()
        stop_daemon(self.state)                       # its daemon outlives the launcher

    def pid(self):
        return json.loads(read(os.path.join(self.state, 'daemon.json')))['pid']

    def newer(self, first_line=''):
        p = os.path.join(self.code, 'daemon.py')
        code = read(p)
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write(first_line + code)
        later = time.time() + 5
        os.utime(p, (later, later))

    def test_waits_for_claims_then_starts(self):
        text, err = self.L.call('status')
        self.assertFalse(err, text)
        first = self.pid()
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.env, capture_output=True)
        self.newer()
        text, err = self.L.call('status')
        self.assertIn('when nothing holds it: rytm is claimed', text)
        self.assertEqual(self.pid(), first)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.env, capture_output=True)
        text, err = self.L.call('status')
        self.assertFalse(err, text)
        self.assertNotIn('newer elkbench code', text)
        self.assertNotEqual(self.pid(), first)

    def test_broken_code_keeps_the_old_daemon(self):
        self.L.call('status')
        first = self.pid()
        self.newer('raise SystemExit("half-landed")\n')
        text, err = self.L.call('status')
        self.assertIn('does not start, so this one keeps serving: half-landed', text)
        self.assertEqual(self.pid(), first)


@needs_runner
class ApprovalInClaude(unittest.TestCase):
    """approve_plan through MCP elicitation: the client (here, this test) answers, never a dialog."""

    def setUp(self):
        forget_passes()
        info = daemon.Daemon().plan_info(os.path.join(PLANS, 'menus.txt'))
        run = os.path.join(TMP, 'emu-run-elicit')
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True}, fh)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        with open(os.path.join(os.environ['ELKBENCH_DIR'], 'emulator-passes.json'), 'w') as fh:
            json.dump({info['key']: {'run_dir': run, 'time': time.time()}}, fh)
        self.L = Launcher('test-session-e')
        self.L.write({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {'elicitation': {}},
            'clientInfo': {'name': 't', 'version': '0'}}})
        self.L.read()

    def tearDown(self):
        self.L.close()

    def ask(self, answer, after=0):
        self.L.write({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
            'name': 'approve_plan', 'arguments': {'plans': [os.path.join(PLANS, 'menus.txt')],
                                                  'purpose': 'elicitation test'}}})
        req = self.L.read()
        self.assertEqual(req['method'], 'elicitation/create')
        self.assertIn('PLAN menus on rytm', req['params']['message'])
        time.sleep(after)
        self.L.write({'jsonrpc': '2.0', 'id': req['id'], 'result': answer})
        r = self.L.read()
        self.assertEqual(r['id'], 2)
        return r['result']['content'][0]['text']

    def test_yes_gives_a_token(self):
        text = self.ask({'action': 'accept', 'content': {'approve': True}})
        self.assertTrue(text.startswith('ok: token: ap-'), text)

    def test_no_and_cancel_give_none(self):
        # (a No or cancel within 2 s means the client could not show the prompt: that opens
        # the popup on the PC, so a decline is answered after 2 s and the instant one not tried)
        for answer, after in (({'action': 'accept', 'content': {'approve': False}}, 0),
                              ({'action': 'decline'}, 2.2)):
            text = self.ask(answer, after)
            self.assertTrue(text.startswith('refused:'), text)

    def test_a_tool_argument_cannot_claim_the_client_asked(self):
        # `_elicit` from the caller is overwritten by the launcher; this client did say it can ask
        self.L.write({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
            'name': 'approve_plan', 'arguments': {'plans': [os.path.join(PLANS, 'menus.txt')],
                                                  'purpose': 't', '_elicit': False}}})
        req = self.L.read()
        self.assertEqual(req['method'], 'elicitation/create')
        # answer it (a No, not a fast one, which would open the popup): a request left waiting
        # would refuse this session's next approve_plan in the other tests (one go at a time)
        self.L.write({'jsonrpc': '2.0', 'id': req['id'], 'result': {'action': 'accept', 'content': {'approve': False}}})
        self.assertTrue(self.L.read()['result']['content'][0]['text'].startswith('refused:'))


class MidiGuard(unittest.TestCase):
    """The stale-MIDI-port guards (2026-11-05): other MIDI programs warned about, midisrv's pid
    and start time logged, a hung job killed with the processes it started."""

    def test_parse_one_row_many_rows_none(self):
        one = '{"name":"midisrv.exe","pid":4321,"start":"2026-11-05T18:52:29"}'
        self.assertEqual(daemon.parse_midi_processes(one),
                         ([{'name': 'midisrv.exe', 'pid': 4321, 'start': '2026-11-05T18:52:29'}], []))
        many = json.dumps([{'name': 'MIDISRV.EXE', 'pid': 1, 'start': 'a'},
                           {'name': 'Transfer.exe', 'pid': 2, 'start': 'b'}])
        srv, others = daemon.parse_midi_processes(many)
        self.assertEqual(([r['pid'] for r in srv], [r['name'] for r in others]), ([1], ['Transfer.exe']))
        self.assertEqual(daemon.parse_midi_processes(''), ([], []))

    def test_lines(self):
        srv = [{'name': 'midisrv.exe', 'pid': 7, 'start': '2026-11-05T18:52:29'}]
        transfer = [{'name': 'Transfer.exe', 'pid': 9, 'start': '2026-11-05T15:06:00'}]
        warn, line = daemon.midi_lines(srv, transfer, None, flash=True)
        self.assertEqual(line, 'midisrv: pid 7, started 2026-11-05T18:52:29')
        self.assertEqual(len(warn), 1)
        self.assertIn('Transfer.exe (pid 9, running since 2026-11-05T15:06:00)', warn[0])
        self.assertIn('close it before flashing', warn[0])
        self.assertEqual(daemon.midi_lines(srv, [], None, last_srv=[7])[0], [])
        self.assertIn('restarted since the last hardware run: was pid 5',
                      daemon.midi_lines(srv, [], None, last_srv=[5])[1])
        self.assertEqual(daemon.midi_lines([], [], None)[1], 'midisrv: not running')
        self.assertEqual(daemon.midi_lines([], [], 'not Windows')[1], 'midisrv: unknown (not Windows)')

    def test_query_goes_encoded_and_lists_the_clients(self):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout='[]', stderr='')
        self.assertEqual(daemon.midi_processes(['Transfer.exe', 'Overbridge%'], run=run), ([], [], None))
        cmd = seen[0]
        self.assertEqual(cmd[:4], ['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand'])
        import base64
        query = base64.b64decode(cmd[4]).decode('utf-16-le')
        self.assertIn("Name='midisrv.exe' OR Name LIKE 'Transfer.exe' OR Name LIKE 'Overbridge%'", query)
        with self.assertRaises(SystemExit):
            daemon.midi_query(["x' OR 1=1"])

    def test_a_failed_query_is_reported_not_raised(self):
        def run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 20)
        srv, others, error = daemon.midi_processes([], run=run)
        self.assertEqual((srv, others), ([], []))
        self.assertIn('TimeoutExpired', error)

    @unittest.skipIf(os.name == 'nt', 'the process-group kill is the POSIX path; Windows uses taskkill /T')
    def test_run_limited_kills_the_tree(self):
        marker = os.path.join(TMP, 'grandchild.pid')
        code = ('import subprocess, sys, time; p = subprocess.Popen([sys.executable, "-c", '
                '"import time; time.sleep(60)"]); open(%r, "w").write(str(p.pid)); print("started", '
                'flush=True); time.sleep(60)' % marker)
        t0 = time.monotonic()
        rc, out, killed = daemon.run_limited([sys.executable, '-c', code], TMP, dict(os.environ), 1.5)
        self.assertTrue(killed)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertIn('started', out)
        with open(marker) as fh:
            gpid = int(fh.read())
        for _ in range(50):                      # the grandchild (elkflash under elklock run) too
            try:
                os.kill(gpid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail('the grandchild was not killed')
        self.assertEqual(daemon.run_limited([sys.executable, '-c', 'print(1)'], TMP, dict(os.environ), 30),
                         (0, '1\n', False))

    def test_a_job_over_its_limit_fails_and_says_why(self):
        d = daemon.Daemon()
        s = daemon.Session('test-session-midi', os.getpid(), TMP)
        job = daemon.Job(s, 'flash', 'rytm', 'emulator', 'flash X.syx')
        job.limit = 1
        got = []
        d.start(job, [sys.executable, '-c', 'import time; time.sleep(60)'], TMP,
                lambda job, rc, out: got.append((rc, out)))
        for _ in range(200):
            if job.ended:
                break
            time.sleep(0.05)
        self.assertTrue(got, 'done was not called')
        rc, out = got[0]
        self.assertNotEqual(rc, 0)
        self.assertIn('killed after 1 s', out)


class MidiStall(unittest.TestCase):
    """A tool stuck in a MIDI call can't hold elkbench (2026-12-09: a modsgate stuck in winmm held a
    job until it was killed by hand): run_tree kills the whole tree and limits the wait for its
    output, `elklock run --timeout` kills its command, and a TELOS restart stops retrying once
    Windows MIDI looks stuck."""

    def grandchild(self, marker, escape=False):
        # a child that starts a grandchild holding stdout, as elklock run starts modsgate; with
        # escape the grandchild leaves the process group (a process that can't be killed)
        return ('import subprocess, sys, time; p = subprocess.Popen([sys.executable, "-c", '
                '"import time; time.sleep(60)"]%s); open(%r, "w").write(str(p.pid)); print("started", '
                'flush=True); time.sleep(60)' % (', start_new_session=True' if escape else '', marker))

    def gone(self, pid):
        for _ in range(50):
            if os.name == 'nt':                 # os.kill(pid, 0) would kill it there
                r = subprocess.run(['tasklist', '/FI', 'PID eq %d' % pid, '/NH'], capture_output=True,
                                   text=True, errors='replace')
                if str(pid) not in r.stdout:
                    return True
            else:
                try:
                    os.kill(pid, 0)
                except OSError:
                    return True
            time.sleep(0.1)
        return False

    def test_run_tree_kills_the_tree(self):
        marker = os.path.join(TMP, 'tree-grandchild.pid')
        t0 = time.monotonic()
        r = RUN_TREE([sys.executable, '-c', self.grandchild(marker)], 1.5, cwd=TMP)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertTrue(r.timed_out)
        self.assertEqual(r.returncode, daemon.TIMED_OUT)
        self.assertIn('started', r.stdout)
        self.assertIn('killed with every process it started', r.stderr)
        with open(marker) as fh:
            self.assertTrue(self.gone(int(fh.read())), 'the grandchild was not killed')
        r = RUN_TREE([sys.executable, '-c', 'import sys; print(1); print(2, file=sys.stderr)'], 30)
        self.assertEqual((r.returncode, r.stdout, r.stderr, r.timed_out), (0, '1\n', '2\n', False))

    @unittest.skipIf(os.name == 'nt', 'taskkill /T reaches a grandchild in a new session too')
    def test_run_tree_gives_up_a_pipe_held_by_a_survivor(self):
        marker = os.path.join(TMP, 'tree-survivor.pid')
        saved, daemon.DRAIN = daemon.DRAIN, 1
        try:
            t0 = time.monotonic()
            r = RUN_TREE([sys.executable, '-c', self.grandchild(marker, escape=True)], 1, cwd=TMP)
            self.assertLess(time.monotonic() - t0, 15)
        finally:
            daemon.DRAIN = saved
            with open(marker) as fh:
                os.kill(int(fh.read()), 9)
        self.assertTrue(r.timed_out)
        self.assertIn('output was given up', r.stderr)

    def test_elklock_run_timeout(self):
        marker = os.path.join(TMP, 'elklock-run-grandchild.pid')
        env = dict(os.environ, ELKBENCH_SESSION_ID='midi-stall-test')
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'digitone', '--for', 'elkbench test'],
                       env=env, capture_output=True, timeout=60)
        try:
            t0 = time.monotonic()
            r = subprocess.run([sys.executable, daemon.ELKLOCK, 'run', 'digitone', '--timeout', '2', '--',
                                sys.executable, '-c', self.grandchild(marker)],
                               env=env, capture_output=True, text=True, timeout=60)
            self.assertLess(time.monotonic() - t0, 30)
            self.assertEqual(r.returncode, 124, r.stdout + r.stderr)
            self.assertIn('ran over --timeout', r.stderr)
            with open(marker) as fh:
                self.assertTrue(self.gone(int(fh.read())), 'the grandchild was not killed')
            r = subprocess.run([sys.executable, daemon.ELKLOCK, 'run', 'digitone', '--', sys.executable, '-c',
                                'raise SystemExit(5)'], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        finally:
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'digitone', '--no-snapshot'],
                           env=env, capture_output=True, timeout=60)

    @unittest.skipUnless(os.name == 'nt', 'the job object is Windows only')
    def test_elklock_run_command_ends_with_elklock(self):
        # elklock killed on its own (not its tree): its job object ends the command with it
        marker = os.path.join(TMP, 'elklock-job-child.pid')
        env = dict(os.environ, ELKBENCH_SESSION_ID='midi-stall-test')
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'digitone', '--for', 'elkbench test'],
                       env=env, capture_output=True, timeout=60)
        try:
            p = subprocess.Popen([sys.executable, daemon.ELKLOCK, 'run', 'digitone', '--', sys.executable, '-c',
                                  'import os, time; open(%r, "w").write(str(os.getpid())); time.sleep(60)' % marker],
                                 env=env)
            for _ in range(100):
                if os.path.exists(marker) and os.path.getsize(marker):
                    break
                time.sleep(0.1)
            with open(marker) as fh:
                child = int(fh.read())
            subprocess.run(['taskkill', '/F', '/PID', str(p.pid)], capture_output=True, timeout=30)
            p.wait(timeout=30)
            self.assertTrue(self.gone(child), 'the command outlived elklock')
        finally:
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'digitone', '--no-snapshot'],
                           env=env, capture_output=True, timeout=60)

    def restart(self, answers, protocol=1):
        d = daemon.Daemon()
        calls = []

        def modsgate(s, unit, tgt, log, *args, timeout=900):
            if args[:2] == ('telos', 'info'):        # the protocol, asked before RESTART
                return 0, 'TELOS INFO OK entries=0 protocol=%d version=0.6\n' % protocol
            calls.append(args)
            return answers[min(len(calls) - 1, len(answers) - 1)]
        d.modsgate = modsgate
        step = dict(op='telos', telos='restart', expect=0, on=False, name=None, file=None, code=None,
                    back=600, has=[], nothas=[], entries=None)
        saved = daemon.time.sleep
        daemon.time.sleep = lambda s: None
        try:
            return d.telos_step(None, 'a4', 'hardware', [], TMP, step), calls
        finally:
            daemon.time.sleep = saved

    def test_restart_stops_on_a_stuck_midi_call(self):
        (rc, text), calls = self.restart([
            (0, 'TELOS RESTART OK\n'),
            (2, 'REFUSED: Windows MIDI did not return from midiInOpen in 20 s: the MIDI service looks stuck\n')])
        self.assertEqual(rc, 1)
        self.assertIn('not retried', text)
        self.assertIn('midiInOpen', text)
        self.assertEqual(len(calls), 2)

    def test_restart_stops_on_a_timed_out_ls(self):
        (rc, text), calls = self.restart([
            (0, 'TELOS RESTART OK\n'),
            (daemon.TIMED_OUT, 'elkbench: no end in 60 s: killed with every process it started\n')])
        self.assertEqual(rc, 1)
        self.assertIn('no end in 60 s', text)
        self.assertEqual(len(calls), 2)

    def test_restart_retries_while_the_unit_boots(self):
        (rc, said), calls = self.restart([
            (0, 'TELOS RESTART OK\n'), (2, 'REFUSED: no MIDI port named like \'Analog Four\'\n'),
            (2, 'REFUSED: no reply from the unit to command 0x01\n'), (0, '')])
        self.assertEqual(rc, 0, said)
        self.assertEqual(len(calls), 4)
        self.assertIn('/mods listed again after the restart', said)

    def test_restart_on_protocol_2_reads_status_again(self):
        (rc, said), calls = self.restart([
            (0, 'TELOS RESTART OK\n'), (2, 'TELOS READ NOREPLY no reply to READ (seq 3) within 10 s\n'),
            (0, 'boot: 0 mods\nTELOS READ OK .status (13 bytes, crc 00000000, to x)\n')], protocol=2)
        self.assertEqual(rc, 0, said)
        self.assertEqual([c[:3] for c in calls[1:]], [('telos', 'read', '.status')] * 2)   # never `ls`
        self.assertIn('/mods/.status read again (READ, protocol 2) after the restart', said)


class Timing(unittest.TestCase):
    """The emulator timing option (DTEMU_TIMING, the Sidecar's Overbridge stream) and the CPU gate's
    thresholds: pure functions, no emulator."""

    def test_not_set_is_none(self):
        self.assertIsNone(daemon.emu_timing('rytm', {}, {}, {}))
        with self.assertRaisesRegex(daemon.Refused, 'goes with timing'):
            daemon.emu_timing('rytm', {'stream': False}, {}, {})
        with self.assertRaisesRegex(daemon.Refused, 'goes with timing'):
            daemon.emu_timing('rytm', {}, {'cpu-gate': 'no'}, {})

    def test_defaults_and_order(self):
        t = daemon.emu_timing('rytm', {}, {}, {'timing': 'unit'})
        self.assertEqual((t['mode'], t['stream'], t['gate'], t['warn'], t['fail'], t['settle'], t['readings']),
                         ('unit', True, True, 90.0, 95.0, 90, 4))
        # the call over the plan over config.toml
        self.assertEqual(daemon.emu_timing('rytm', {}, {'timing': 'exact'}, {'timing': 'unit'})['mode'], 'exact')
        self.assertEqual(daemon.emu_timing('rytm', {'timing': 'off'}, {'timing': 'exact'}, {})['mode'], 'off')
        t = daemon.emu_timing('rytm', {'timing': 'UNIT'}, {'stream': 'no'}, {'cpu_warn': 85, 'cpu_fail': 97})
        self.assertEqual((t['mode'], t['stream'], t['warn'], t['fail']), ('unit', False, 85.0, 97.0))
        t = daemon.emu_timing('rytm', {'timing': 'unit', 'cpu_gate': False, 'cpu_fail': 99}, {}, {})
        self.assertEqual((t['gate'], t['fail']), (False, 99.0))
        t = daemon.emu_timing('rytm', {}, {}, {'timing': 'unit', 'cpu_settle': 120, 'cpu_readings': 6,
                                               'cpu_gap': 2, 'stream_at': 12})
        self.assertEqual((t['settle'], t['readings'], t['gap'], t['stream_at']), (120, 6, 2.0, 12.0))
        off = daemon.emu_timing('rytm', {'timing': 'off'}, {}, {})
        self.assertEqual((off['stream'], off['gate']), (False, False))
        # the A4 has no Sidecar: no stream unless asked, and refused when asked
        self.assertFalse(daemon.emu_timing('a4', {'timing': 'unit'}, {}, {})['stream'])
        # config.toml's values are defaults: one that does not fit the unit or the mode is left aside
        conf = {'timing': 'unit', 'stream': True, 'cpu_gate': True}
        t = daemon.emu_timing('a4', {}, {}, conf)
        self.assertEqual((t['mode'], t['stream'], t['gate']), ('unit', False, True))
        t = daemon.emu_timing('rytm', {'timing': 'off'}, {}, conf)
        self.assertEqual((t['mode'], t['stream'], t['gate']), ('off', False, False))
        self.assertTrue(daemon.emu_timing('rytm', {}, {}, conf)['stream'])
        # digiemu units have no timing: config.toml's is not theirs, a call's is refused
        self.assertIsNone(daemon.emu_timing('digitone', {}, {}, conf))
        with self.assertRaisesRegex(daemon.Refused, "analog-emu's"):
            daemon.emu_timing('digitone', {'timing': 'unit'}, {}, {})
        with self.assertRaisesRegex(daemon.Refused, "analog-emu's"):
            daemon.emu_timing('digitone', {}, {'timing': 'unit'}, {})

    def test_refusals(self):
        bad = [({'timing': 'fast'}, 'timing is off, unit, exact'),
               ({'timing': 'off', 'stream': True}, 'needs timing unit or exact'),
               ({'timing': 'off', 'cpu_gate': True}, 'needs timing unit or exact'),
               ({'timing': 'unit', 'stream': 'maybe'}, 'yes or no'),
               ({'timing': 'unit', 'cpu_warn': 95, 'cpu_fail': 95}, 'must be under'),
               ({'timing': 'unit', 'cpu_warn': 90, 'cpu_fail': 101}, 'must be under'),
               ({'timing': 'unit', 'cpu_fail': 'high'}, 'does not read')]
        for a, why in bad:
            with self.assertRaisesRegex(daemon.Refused, why, msg=a):
                daemon.emu_timing('rytm', a, {}, {})
        with self.assertRaisesRegex(daemon.Refused, "Rytm's only"):
            daemon.emu_timing('a4', {'timing': 'unit', 'stream': True}, {}, {})

    def test_launch_env_and_args(self):
        self.assertIsNone(daemon.timing_env(None, {'DTEMU_TIMING': 'exact'}))
        t = daemon.emu_timing('rytm', {'timing': 'unit'}, {}, {})
        env = daemon.timing_env(t, {'PATH': 'x', 'DTEMU_TIMING': 'exact'})
        self.assertEqual((env['DTEMU_TIMING'], env['PATH']), ('unit', 'x'))
        self.assertEqual(daemon.timing_args(t), ['--usb-overbridge', '9'])
        off = daemon.emu_timing('rytm', {'timing': 'off'}, {}, {})
        self.assertNotIn('DTEMU_TIMING', daemon.timing_env(off, {'DTEMU_TIMING': 'unit'}))
        self.assertEqual(daemon.timing_args(off), [])
        self.assertEqual(daemon.timing_args(daemon.emu_timing('rytm', {'timing': 'exact', 'stream': False}, {}, {})), [])
        self.assertEqual(daemon.timing_args(daemon.emu_timing('rytm', {'timing': 'unit'}, {}, {'stream_at': 12.5})),
                         ['--usb-overbridge', '12.5'])
        self.assertTrue(daemon.timing_same(t, daemon.emu_timing('rytm', {'timing': 'unit', 'cpu_fail': 99}, {}, {})))
        self.assertFalse(daemon.timing_same(t, None))
        self.assertFalse(daemon.timing_same(t, daemon.emu_timing('rytm', {'timing': 'unit', 'stream': False}, {}, {})))

    def test_cpu_verdict_thresholds(self):
        at = lambda *cpus: [(90 + 5 * i, c, c - 5) for i, c in enumerate(cpus)]
        self.assertEqual(daemon.cpu_verdict(at(81.0, 80.8), 90, 95)[0], 'pass')
        self.assertEqual(daemon.cpu_verdict(at(90.0), 90, 95)[0], 'pass')          # at warn: no risk yet
        self.assertEqual(daemon.cpu_verdict(at(88.0, 90.1), 90, 95)[0], 'risk')    # the highest reading counts
        self.assertEqual(daemon.cpu_verdict(at(94.9), 90, 95)[0], 'risk')
        self.assertEqual(daemon.cpu_verdict(at(89.0, 95.0), 90, 95)[0], 'fail')    # at fail: fails
        self.assertEqual(daemon.cpu_verdict(at(100.0), 90, 95)[0], 'fail')
        self.assertEqual(daemon.cpu_verdict(at(92.0), 85, 91)[0], 'fail')          # configured thresholds
        verdict, line = daemon.cpu_verdict([], 90, 95)
        self.assertEqual(verdict, 'not read')
        self.assertIn('FAIL, not read', line)
        line = daemon.cpu_verdict(at(88.6, 89.3), 90, 95)[1]
        self.assertIn('CPU max 89.3 %', line)
        self.assertIn('s90 88.6/83.6, s95 89.3/84.3', line)
        self.assertNotRegex(line, r': (PASS|FAIL) \(')     # never read as a plan's verdict line

    def test_stats_readings(self):
        text = ('  second 6: CPU 72.0 %, DSP 66.0 % (peak 80.0 %), heap free 1\n'
                '  second 96: CPU 81.2 %, DSP 75.9 % (peak 81.4 %), heap free 1\nok stats\n')
        self.assertEqual(daemon.stats_readings(text), [(6, 72.0, 66.0), (96, 81.2, 75.9)])
        self.assertEqual(daemon.stats_readings(text, 90), [(96, 81.2, 75.9)])


class InProcess(unittest.TestCase):
    def setUp(self):
        forget_passes()
        self.d = daemon.Daemon()
        self.d.approvals.clear()          # one go at a time: an earlier test's open go would refuse a new one
        self.d.save_approvals()
        self.s = daemon.Session('test-session-c', os.getpid(), TMP)
        self.folder = os.path.join(TMP, 'ARMKII')
        self.saved = dict(daemon.UNITS['rytm'])
        self.saved_a4 = dict(daemon.UNITS['a4'])
        daemon.UNITS['rytm']['evidence'] = os.path.join(self.folder, 'runs')
        daemon.UNITS['a4']['evidence'] = os.path.join(TMP, 'A4MKII', 'runs')
        self.started = []
        self.d.start = lambda job, cmd, cwd, done, port=None: (self.started.append((job, cmd)),
                                                               setattr(self, 'done', done),
                                                               port and port.release(), ['running'])[3]
        daemon.ask_person = lambda title, text: True

    def tearDown(self):
        daemon.UNITS['rytm'].update(self.saved)
        daemon.UNITS['a4'].update(self.saved_a4)
        for unit in ('rytm', 'a4'):
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', unit, '--no-snapshot'],
                           env=self.s.env(), capture_output=True)

    def fake_pass(self, info):
        run = os.path.join(TMP, 'emu-run-' + info['key'][:6])
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True, 'flash_sha256': info['flash_sha']}, fh)
        self.d.record_pass(info['key'], {'run_dir': run})

    def approve(self, **items):
        out = self.d.t_approve_plan(self.s, dict(purpose='test', **items))
        rid = out[0].split()[1].rstrip(',')
        for _ in range(50):
            if self.d.jobs[rid].state != 'running':
                break
            time.sleep(0.05)
        line = self.d.t_status(self.s, {'run_id': rid})[1]
        return line.split()[1]

    @needs_runner
    def test_twins_share_the_key(self):
        for hw, emu in (('menus.txt', 'menus-emu.txt'), ('menus-flash.txt', 'menus-flash-emu.txt')):
            a = self.d.plan_info(os.path.join(PLANS, hw))
            b = self.d.plan_info(os.path.join(PLANS, emu))
            self.assertEqual(a['key'], b['key'], hw)
            self.assertTrue(b['emulator'] and not a['emulator'])
            twin = self.d.twin(a, False, self.s.sid)
            self.assertEqual(self.d.plan_info(twin)['key'], a['key'])
        self.assertNotEqual(self.d.plan_info(os.path.join(PLANS, 'menus.txt'))['key'],
                            self.d.plan_info(os.path.join(PLANS, 'menus-flash.txt'))['key'])

    @needs_runner
    def test_thread_answer_only_when_claude_could_not_ask(self):
        plan = os.path.join(PLANS, 'menus.txt')
        self.fake_pass(self.d.plan_info(plan))
        popup, popups = threading.Event(), []
        daemon.ask_person = lambda title, text: popups.append(1) or popup.wait(10) and False   # unanswered
        asked = lambda: self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't', '_elicit': True})['elicit']['request']
        saved = daemon.FALLBACK
        try:
            daemon.FALLBACK = 'popup'                         # the default: no thread route
            rid = asked()
            self.assertNotIn('answer_in_thread', '\n'.join(self.d.answer(self.s, {'request': rid, 'fallback': True})))
            with self.assertRaisesRegex(daemon.Refused, 'waiting for an answer in the thread'):
                self.d.t_answer_in_thread(self.s, {'request': rid, 'approve': True, 'message_id': 'cmsg_x'})
            with self.assertRaisesRegex(daemon.Refused, 'still waiting'):
                asked()                                       # one request at a time
            self.d.t_end_go(self.s, {'request': rid})         # the popup is left unanswered
            daemon.FALLBACK = 'thread'                        # no popup at all
            n, rid = len(popups), asked()
            self.assertIn('answer_in_thread', '\n'.join(self.d.answer(self.s, {'request': rid, 'fallback': True})))
            self.assertTrue(self.d.t_answer_in_thread(self.s, {'request': rid, 'approve': False,
                                                               'message_id': 'cmsg_x'})[0].startswith('refused'))
            time.sleep(0.2)
            self.assertEqual(len(popups), n)
            daemon.FALLBACK = 'both'
            rid = asked()
            yes = {'request': rid, 'approve': True, 'message_id': 'cmsg_x'}
            with self.assertRaisesRegex(daemon.Refused, 'waiting for an answer in the thread'):
                self.d.t_answer_in_thread(self.s, yes)       # Claude is still asking: no thread route
            out = self.d.answer(self.s, {'request': rid, 'fallback': True})
            self.assertIn('answer_in_thread', '\n'.join(out))
            with self.assertRaisesRegex(daemon.Refused, 'id or link'):
                self.d.t_answer_in_thread(self.s, dict(yes, message_id='yes'))
            self.assertTrue(self.d.t_answer_in_thread(self.s, yes)[0].startswith('ok: token: ap-'))
            popup.set()                                       # the popup's later No changes nothing
            time.sleep(0.2)
            self.assertEqual(self.d.jobs[rid].state, 'approved')
            token = self.d.jobs[rid].lines[0].split()[1]
            self.assertEqual(len([t for t, g in self.d.open_goes().items() if g['session'] == self.s.sid]), 1)
            self.d.t_end_go(self.s, {'approval': token})
            # a session whose popup came first (no Claude prompt tried) has no thread route
            rid = self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't'})[0].split()[1].rstrip(',')
            with self.assertRaisesRegex(daemon.Refused, 'waiting for an answer in the thread'):
                self.d.t_answer_in_thread(self.s, dict(yes, request=rid))
        finally:
            daemon.FALLBACK = saved
            popup.set()

    def test_a_restart_keeps_the_go(self):
        # the daemon restarts for newer code at any idle moment, also between a go's two flashes
        item = ('flash', 'rytm', 'ab' * 32)
        with self.d.lock:
            self.d.approvals['ap-kept'] = dict(session=self.s.sid, created=time.time(),
                                               expires=time.time() + 60, text='t', items=[
                                                   dict(item=item, used=False, label='flash x on rytm')])
            self.d.save_approvals()
        again = daemon.Daemon()
        again.use_approval(self.s, 'ap-kept', item, 'flash x')
        with self.assertRaisesRegex(daemon.Refused, 'approved once'):
            daemon.Daemon().use_approval(self.s, 'ap-kept', item, 'flash x')
        again.give_back('ap-kept', item)
        daemon.Daemon().use_approval(self.s, 'ap-kept', item, 'flash x')
        with self.assertRaisesRegex(daemon.Refused, 'needs a go from'):
            again.use_approval(self.s, None, item, 'flash x')

    def test_restart_waits_for_elklock_and_goes(self):
        self.d.approvals.clear()                  # gos earlier tests left in the shared state
        self.assertEqual(self.d.restart_waits_for(), [])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.assertEqual(self.d.restart_waits_for(), ['rytm is claimed'])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)
        with self.d.lock:
            self.d.approvals['ap-open'] = dict(session=self.s.sid, created=time.time(),
                                               expires=time.time() + 60, text='t', items=[
                                                   dict(item=('flash', 'rytm', 'cd' * 32), used=False,
                                                        label='flash y on rytm')])
        self.assertTrue(self.d.restart_waits_for()[0].startswith('a go is open'))
        self.d.approvals['ap-open']['items'][0]['used'] = True
        self.assertEqual(self.d.restart_waits_for(), [])
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x.txt')
        self.d.jobs[job.id] = job
        self.assertEqual(self.d.restart_waits_for(), ['a run is going'])
        job.state, job.lines = 'pass', ['PASS x']
        self.d.save_jobs()
        self.assertEqual(daemon.Daemon().t_status(self.s, {'run_id': job.id})[1:], ['PASS x'])

    def test_status_shows_a_failed_runs_fail_line(self):
        # r-b23a23: the put-back's fail line came after a dozen kept lines, so status showed none of it
        why = ("fail owner-mods put-back: owner store put back from X, and it reads back DIFFERENT: "
               ".tree: 'D ~T P3/' is new")
        steps = [lambda rc, out: (0, ''.join('P%d part %d of 48 on the emulator: PASS (1 steps, 0 s) - D:\\r\\p%d\n'
                                             % (i, i, i) for i in range(20))),
                 lambda rc, out: (1, 'ok ~T /mods/active first\n%s\nuploaded 0 mod(s)\n' % why)]

        def done(job, rc, out):                    # the plan's cap: the first lines only
            job.state = 'fail'
            job.lines = [l for l in out.splitlines() if l][:12]
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'p3.txt')
        daemon.Daemon.start(self.d, job, steps, TMP, done)      # the real one: setUp captures it
        res = self.d.t_status(self.s, {'run_id': job.id, 'wait_s': 20})
        self.assertTrue(res[0].startswith('fail: ' + job.id), res)
        self.assertEqual(res[1], 'fail line: ' + why)
        self.assertNotIn(why, job.lines)
        listed = self.d.t_status(self.s, {})
        at = [i for i, l in enumerate(listed) if l.startswith('fail: ' + job.id)]
        self.assertEqual(len(at), 1, listed)
        self.assertEqual(listed[at[0] + 1], '  fail line: ' + why)
        self.d.save_jobs()                         # and after a restart for newer code
        self.assertEqual(daemon.Daemon().t_status(self.s, {'run_id': job.id})[1], 'fail line: ' + why)
        job.lines.append(why)                      # held already: not twice
        self.assertEqual(job.summary().count(why), 1)

    def test_fail_lines(self):
        out = ('$ cmd\nok a\nP part 1 of 2 on the emulator: PASS (1 steps, 0 s) - D:\\r\\1\n'
               '  FAIL STORE CHECK, after telos list\nP part 2 of 2 on the emulator: FAIL (2 steps, 4 s) - D:\\r\\2\n'
               'refused later\n')
        self.assertEqual(daemon.fail_lines(out), ['failed at: P part 2 of 2 on the emulator: FAIL (2 steps, 4 s)',
                                                  'fail line: FAIL STORE CHECK, after telos list'])
        self.assertEqual(daemon.fail_lines('refused: the owner store is cleared\n'),
                         ['fail line: refused: the owner store is cleared'])
        self.assertEqual(daemon.fail_lines('ok x\nfailed to say\nPASS\n'), [])
        self.assertTrue(daemon.fail_lines('fail ' + 'x' * 900)[0].endswith(' ...'))
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x')
        job.state, job.lines, job.fail = 'pass', ['PASS'], ['fail line: x']
        self.assertEqual(job.summary()[1:], ['PASS'])     # only a failed run shows them

    def test_keeps_the_pc_awake_while_a_unit_is_claimed_or_a_run_goes(self):
        self.assertEqual(self.d.keeps_awake(), [])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.assertEqual(self.d.keeps_awake(), ['rytm is claimed'])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)
        with self.d.lock:                         # an open go alone lets the PC sleep
            self.d.approvals['ap-awake'] = dict(session=self.s.sid, created=time.time(),
                                                expires=time.time() + 60, text='t', items=[
                                                    dict(item=('flash', 'rytm', 'ab' * 32), used=False,
                                                         label='flash z on rytm')])
        self.assertEqual(self.d.keeps_awake(), [])
        del self.d.approvals['ap-awake']
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x.txt')
        self.d.jobs[job.id] = job
        self.assertEqual(self.d.keeps_awake(), ['a run is going'])
        job.state = 'pass'
        self.assertEqual(self.d.keeps_awake(), [])

    @needs_runner
    def test_one_go_per_run(self):
        plan = os.path.join(PLANS, 'menus.txt')
        info = self.d.plan_info(plan)
        with self.assertRaisesRegex(daemon.Refused, 'no passing emulator run'):
            self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't'})
        self.fake_pass(info)
        token = self.approve(plans=[plan])
        self.assertTrue(token.startswith('ap-'), token)
        a = {'plan': plan, 'target': 'hardware', 'approval': token}
        saved = daemon.elklock.midi_inputs                  # this PC's ports are not the test's
        daemon.elklock.midi_inputs = lambda: ['Analog Rytm MKII']
        self.addCleanup(setattr, daemon.elklock, 'midi_inputs', saved)
        with self.assertRaisesRegex(daemon.Refused, 'claim rytm first'):
            self.d.t_run_plan(self.s, a)
        r = subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                           env=self.s.env(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        other = daemon.Session('other-session', os.getpid(), TMP)     # its own run folder
        with self.assertRaisesRegex(daemon.Refused, 'claim rytm first'):
            self.d.t_run_plan(other, a)
        self.d.t_run_plan(self.s, a)
        job, cmd = self.started[-1]
        self.assertEqual(cmd[2:5], ['run', 'rytm', '--'])
        self.assertEqual(cmd[-1], info['path'])
        with self.assertRaisesRegex(daemon.Refused, 'approved once'):
            self.d.t_run_plan(self.s, a)
        with self.assertRaisesRegex(daemon.Refused, 'is unknown'):
            self.d.t_run_plan(self.s, dict(a, approval='ap-forged'))
        # asking while holding the unit idle is refused: ask first, claim after the yes
        with self.assertRaisesRegex(daemon.Refused, 'release rytm first'):
            self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't'})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)
        token2 = self.approve(plans=[plan])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        # the approval does not stretch to another plan
        other_plan = os.path.join(PLANS, 'stock-restore.txt')
        self.fake_pass(self.d.plan_info(other_plan))
        with self.assertRaisesRegex(daemon.Refused, 'does not cover'):
            self.d.t_run_plan(self.s, {'plan': other_plan, 'target': 'hardware', 'approval': token2})

    def test_end_go(self):
        other = daemon.Session('test-session-o', os.getpid(), TMP)
        item = ('flash', 'rytm', 'ef' * 32)
        go = lambda sess: dict(session=sess.sid, created=time.time(), expires=time.time() + 60, text='t',
                               items=[dict(item=item, used=False, label='flash z on rytm')])
        with self.d.lock:
            self.d.approvals['ap-mine'], self.d.approvals['ap-left'] = go(self.s), go(other)
        self.assertIn('ap-left', self.d.restart_waits_for()[0])
        listed = '\n'.join(self.d.t_end_go(self.s, {}))
        self.assertIn('2 open go(s)', listed)
        self.assertIn('ap-left', listed)
        # one go at a time: a second while this session has one unused is refused
        with self.assertRaisesRegex(daemon.Refused, 'open go \\(ap-mine\\)'):
            self.d.one_go_at_a_time(self.s)
        # a go whose session has a hardware run going stays
        job = daemon.Job(other, 'plan', 'rytm', 'hardware', 'x.txt')
        self.d.jobs[job.id] = job
        with self.assertRaisesRegex(daemon.Refused, 'has a run going'):
            self.d.t_end_go(self.s, {'approval': 'ap-left'})
        job.state = 'pass'
        # another session's unused go may be ended (it only takes a go away), and stays ended on disk
        self.assertIn('of session', self.d.t_end_go(self.s, {'approval': 'ap-left', 'note': 'left over'})[0])
        self.d.t_end_go(self.s, {'approval': 'ap-mine'})
        self.assertEqual(self.d.restart_waits_for(), [])
        self.assertEqual(daemon.Daemon().open_goes(), {})
        with self.assertRaisesRegex(daemon.Refused, 'was ended at .*left over'):
            daemon.Daemon().use_approval(other, 'ap-left', item, 'flash z')
        with self.assertRaisesRegex(daemon.Refused, 'already ended'):
            self.d.t_end_go(self.s, {'approval': 'ap-left'})
        with self.assertRaisesRegex(daemon.Refused, 'no go ap-none'):
            self.d.t_end_go(self.s, {'approval': 'ap-none'})
        self.d.one_go_at_a_time(self.s)                   # nothing open: a new go may be asked
        # a request still waiting is withdrawn by its own session only, and settles as a No
        ask = daemon.Job(self.s, 'approval', 'rytm', 'hardware', 'approval request')
        ask.settle = lambda ok, how: (setattr(ask, 'state', 'approved' if ok else 'refused'), ['refused: x'])[1]
        self.d.jobs[ask.id] = ask
        with self.assertRaisesRegex(daemon.Refused, 'still waiting'):
            self.d.one_go_at_a_time(self.s)
        with self.assertRaisesRegex(daemon.Refused, 'no go request'):
            self.d.t_end_go(other, {'request': ask.id})
        self.assertTrue(self.d.t_end_go(self.s, {'request': ask.id})[0].startswith('ok: request'))
        self.assertEqual(ask.state, 'refused')
        self.d.one_go_at_a_time(self.s)

    def test_a_go_may_list_an_item_twice(self):
        # The same build flashed twice in one run: each listing runs once.
        item = ('flash', 'rytm', 'ab' * 32)
        listed = lambda: dict(item=list(item), used=False, label='flash X.syx on rytm')
        self.d.approvals['ap-twice'] = dict(session=self.s.sid, expires=time.time() + 60,
                                            items=[listed(), listed()])
        self.d.use_approval(self.s, 'ap-twice', item, 'flash X.syx')
        self.d.use_approval(self.s, 'ap-twice', item, 'flash X.syx')
        with self.assertRaisesRegex(daemon.Refused, 'approved 2 times and has run'):
            self.d.use_approval(self.s, 'ap-twice', item, 'flash X.syx')
        # a flash refused after the check gives back the one listing it took, not both
        self.d.give_back('ap-twice', item)
        self.assertEqual([it['used'] for it in self.d.approvals['ap-twice']['items']], [True, False])
        self.d.use_approval(self.s, 'ap-twice', item, 'flash X.syx')
        with self.assertRaisesRegex(daemon.Refused, 'approved 2 times'):
            self.d.use_approval(self.s, 'ap-twice', item, 'flash X.syx')

    def test_listening_blocks_the_unit(self):
        with self.assertRaisesRegex(daemon.Refused, 'claim rytm first'):
            self.d.t_listen(self.s, {'unit': 'rytm', 'what': 'the kick'})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        out = self.d.t_listen(self.s, {'unit': 'rytm', 'what': 'the kick'})
        self.assertTrue(out[0].startswith('listening:'), out)
        with self.assertRaisesRegex(daemon.Refused, 'listening'):
            self.d.check_hardware(self.s, ['rytm'])
        with self.assertRaisesRegex(daemon.Refused, 'still listening'):
            self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        with self.assertRaisesRegex(daemon.Refused, 'id or link'):
            self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'yes'})
        out = self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'cmsg_123'})
        self.assertTrue(out[0].startswith('ok: %s has finished' % daemon.PERSON), out)
        self.assertFalse(daemon.elklock.holder('rytm').get('listening'))
        self.d.check_hardware(self.s, ['rytm'])
        with self.assertRaisesRegex(daemon.Refused, 'no listening test'):
            self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'https://chat.example/m/124'})

    def test_keep_flash_names_no_build(self):
        saved = daemon.ANALOG_EMU
        daemon.ANALOG_EMU = TMP
        try:
            with self.assertRaisesRegex(daemon.Refused, 'no flash to keep'):
                self.d.t_emulator(self.s, {'action': 'start', 'unit': 'a4', 'keep_flash': True})
            with self.assertRaisesRegex(daemon.Refused, 'leave build out'):
                self.d.t_emulator(self.s, {'action': 'start', 'unit': 'a4', 'keep_flash': True, 'build': 'x.syx'})
        finally:
            daemon.ANALOG_EMU = saved

    def test_a_resumed_session_gets_its_new_pid(self):
        s = self.d.session({'session': 'resumed-1', 'pid': 111, 'cwd': TMP})
        self.assertIs(self.d.session({'session': 'resumed-1', 'pid': 222, 'cwd': TMP}), s)
        self.assertEqual((s.env()['ELKBENCH_CLIENT_PID'], s.env()['CLAUDE_PID']), ('222', '222'))

    def test_emulator_work_gives_the_unit_back(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.assertEqual(self.d.leave_hardware(self.s, 'shot', {'unit': 'rytm', 'target': 'hardware'}), [])
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))
        self.d.t_listen(self.s, {'unit': 'rytm', 'what': 'the kick'})
        out = self.d.leave_hardware(self.s, 'run_plan', {'plan': 'p', 'target': 'emulator'})
        self.assertEqual(out, ['kept your rytm claim: %s is listening to it' % daemon.PERSON])
        self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': '1729000100.000200'})
        out = self.d.leave_hardware(self.s, 'emulator', {'action': 'start', 'unit': 'a4'})
        self.assertTrue(out[0].startswith('released your rytm claim'), out)
        self.assertIsNone(daemon.elklock.holder('rytm'))
        self.assertIn('went back to emulator testing',
                      json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], 'rytm.handoff.json')))['note'])

    def test_plan_listen_step_waits_for_the_person(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        # a stand-in for analogrun at a listen step: write the file, wait until it is gone
        step = ('import json, os, time; f = os.environ["ANALOGRUN_LISTEN_FILE"]; '
                'json.dump({"what": "the kick"}, open(f, "w")); '
                '[time.sleep(0.1) for _ in iter(lambda: os.path.exists(f), False)]; print("went on")')
        job = daemon.Job(self.s, 'plan', 'rytm', 'hardware', 'plan listen')

        def done(job, rc, out):
            job.state, job.lines = ('pass' if rc == 0 else 'fail'), [out.strip()]
        daemon.Daemon.start(self.d, job, [sys.executable, '-c', step], TMP, done)
        out = self.d.t_status(self.s, {'run_id': job.id, 'wait_s': 20})
        self.assertTrue(out[-1].startswith('listening: the run waits at a listen step: the kick'), out)
        self.assertTrue(daemon.elklock.holder('rytm').get('listening'))
        with self.assertRaisesRegex(daemon.Refused, 'listening'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'say hi'})
        self.assertEqual(job.state, 'running')
        out = self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'cmsg_9'})
        self.assertIn('the plan goes on', out[0])
        out = self.d.t_status(self.s, {'run_id': job.id, 'wait_s': 20})
        self.assertEqual(out[0].split(':')[0], 'pass', out)
        self.assertEqual(out[1], 'went on')
        self.assertFalse(daemon.elklock.holder('rytm').get('listening'))

    @needs_runner
    def test_hardware_flash_plan_gets_emulator_run(self):
        plan = os.path.join(PLANS, 'stock-restore.txt')
        info = self.d.plan_info(plan)
        self.assertTrue(info['flash'])
        self.fake_pass(info)
        token = self.approve(plans=[plan])
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.d.check_connected = lambda unit, target: None
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'hardware', 'approval': token})
        twin = self.started[-1][1][-1]
        self.assertNotEqual(twin, info['path'])
        text = read(twin)
        self.assertIn('include = %s' % info['path'], text)
        self.assertIn('emulator-run = %s' % self.d.find_pass(info['key'])['run_dir'], text)
        self.assertNotIn('emulator = yes', text)

    @needs_runner
    def test_check_plan_says_what_a_go_would_refuse(self):
        weak = os.path.join(PLANS, 'weak.txt')
        with open(weak, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = weak\nunit = rytm\nrefs = refs/menus\n\n[start]\ntap NO\nshot a.png\n'
                     '[still set]\nsay proves set-and-kept: by eye\nshot b.png\n')
        out = self.d.t_check_plan(self.s, {'plans': [weak, os.path.join(PLANS, 'menus.txt')]})
        self.assertTrue(out[0].startswith('refused: 2 plan(s) checked, 1 refused'), out)
        text = '\n'.join(out)
        self.assertIn('ERROR: [start] has no start check', text)
        self.assertIn('[still set] says it proves set-and-kept but has no machine assertion', text)
        self.assertIn('ok: menus', text)
        self.assertIn('gate: no emulator pass', text)
        self.fake_pass(self.d.plan_info(weak))
        with self.assertRaisesRegex(daemon.Refused, 'weak is refused by the plan checker'):
            self.d.t_approve_plan(self.s, {'plans': [weak], 'purpose': 't'})

    def claim(self, unit):
        r = subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', unit, '--for', 'stall test'],
                           env=self.s.env(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_stalled_unit_refuses_every_hardware_call_and_release(self):
        self.claim('a4')
        daemon.elklock.mark_stalled('a4', 'test stall')
        self.addCleanup(daemon.elklock.clear_stalled, 'a4', 'test')
        with self.assertRaisesRegex(daemon.Refused, 'STALLED.*stall_cycle'):
            self.d.check_hardware(self.s, ['a4'])
        with self.assertRaisesRegex(daemon.Refused, 'the claim is kept: .*STALLED'):
            self.d.t_release(self.s, {'unit': 'a4', 'note': 'n'})
        with self.assertRaisesRegex(daemon.Refused, 'not marked as stalled'):
            daemon.elklock.clear_stalled('a4', 'test')
            self.d.t_stall_cycle(self.s, {'unit': 'a4'})

    def test_stall_branch_waits_for_the_power_cycle_then_reads_back(self):
        # a fake elkflash: usb-cycle sees the power cycle (exit 0), wait finds the unit back
        fake = os.path.join(TMP, 'fake-elkflash-stall')
        os.makedirs(os.path.join(fake, 'elkflash'), exist_ok=True)
        with open(os.path.join(fake, 'elkflash', '__init__.py'), 'w') as fh:
            fh.write('')
        with open(os.path.join(fake, 'elkflash', '__main__.py'), 'w') as fh:
            fh.write('import sys\n'
                     'if sys.argv[1] == "usb-cycle":\n'
                     '    print("power-cycled: left USB at 3.0 s, back at 8.0 s; its MIDI port may be opened now")\n'
                     'else:\n'
                     '    print("back after 2 s: Analog Four MKII, OS 1.56")\n')
        saved = daemon.ELKFLASH, daemon.RUNNER
        daemon.ELKFLASH, daemon.RUNNER = fake, None
        self.addCleanup(lambda: (setattr(daemon, 'ELKFLASH', saved[0]), setattr(daemon, 'RUNNER', saved[1])))
        self.claim('a4')
        daemon.elklock.mark_stalled('a4', 'test stall')
        self.addCleanup(daemon.elklock.clear_stalled, 'a4', 'test')
        job = daemon.Job(self.s, 'flash', 'a4', 'hardware', 'flash os.syx')
        job.stall = {'image': 'os.syx', 'lines': []}
        asked = []

        def person():                         # reads the screen, power cycles, says done
            for _ in range(400):
                if os.path.exists(job.listen_file):
                    asked.append(json.loads(read(job.listen_file)))
                    os.remove(job.listen_file)
                    return
                time.sleep(0.05)
        threading.Thread(target=person, daemon=True).start()
        folder = os.path.join(TMP, 'A4MKII', 'stall')
        os.makedirs(folder, exist_ok=True)
        rc, _ = self.d.stall_branch(self.s, 'a4', job, folder)
        self.assertEqual(rc, 0, job.stall['lines'])
        self.assertTrue(asked and asked[0]['power_cycle'])
        self.assertIn('SUCCESS! REBOOTING', asked[0]['what'])
        self.assertTrue(job.stall['cycled'])
        self.assertIsNone(daemon.elklock.stalled('a4'))           # usb-cycle under elklock run cleared it
        self.assertTrue(any(l.startswith('readback: back after 2 s') for l in job.stall['lines']), job.stall)
        for f in ('README.txt', 'midi-processes.json', 'usb-cycle.log', 'readback.log'):
            self.assertTrue(os.path.exists(os.path.join(job.stall['dir'], f)), f)

    def test_stall_branch_keeps_the_mark_when_the_power_cycle_is_not_seen(self):
        fake = os.path.join(TMP, 'fake-elkflash-nostall')
        os.makedirs(os.path.join(fake, 'elkflash'), exist_ok=True)
        with open(os.path.join(fake, 'elkflash', '__init__.py'), 'w') as fh:
            fh.write('')
        with open(os.path.join(fake, 'elkflash', '__main__.py'), 'w') as fh:
            fh.write('import sys\nprint("it never left USB in 1 s: not power-cycled yet")\nsys.exit(5)\n')
        saved = daemon.ELKFLASH
        daemon.ELKFLASH = fake
        self.addCleanup(setattr, daemon, 'ELKFLASH', saved)
        self.claim('a4')
        daemon.elklock.mark_stalled('a4', 'test stall')
        self.addCleanup(daemon.elklock.clear_stalled, 'a4', 'test')
        job = daemon.Job(self.s, 'flash', 'a4', 'hardware', 'flash os.syx')
        job.stall = {'image': 'os.syx', 'lines': []}
        folder = os.path.join(TMP, 'A4MKII', 'stall2')
        os.makedirs(folder, exist_ok=True)
        rc, _ = self.d.stall_branch(self.s, 'a4', job, folder)
        self.assertEqual(rc, daemon.STALL_EXIT)
        self.assertFalse(job.stall['cycled'])
        self.assertIsNotNone(daemon.elklock.stalled('a4'))
        self.assertIn('NOT seen', ' '.join(job.stall['lines']))
        self.assertFalse(os.path.exists(job.listen_file))

    @needs_runner
    def test_go_names_the_stall_branch_once(self):
        plan = os.path.join(PLANS, 'menus-flash.txt')
        self.fake_pass(self.d.plan_info(plan))
        try:
            body = '\n'.join(self.d.t_approval_text(self.s, {'plans': [plan], 'purpose': 't'})[2:])
        except daemon.Refused as e:
            self.skipTest('no go for the flash plan here: %s' % e)
        self.assertEqual(body.count('IF A FLASH STALLS ON ITS RESTART'), 1)
        other = os.path.join(PLANS, 'menus.txt')         # flashes nothing: no stall branch named
        self.fake_pass(self.d.plan_info(other))
        plain = '\n'.join(self.d.t_approval_text(self.s, {'plans': [other], 'purpose': 't'})[2:])
        self.assertNotIn('IF A FLASH STALLS', plain)

    @needs_runner
    def test_approval_text_is_what_approve_plan_asks(self):
        plan = os.path.join(PLANS, 'menus.txt')
        with self.assertRaisesRegex(daemon.Refused, 'no passing emulator run'):
            self.d.t_approval_text(self.s, {'plans': [plan], 'purpose': 't'})
        self.fake_pass(self.d.plan_info(plan))
        out = self.d.t_approval_text(self.s, {'plans': [plan], 'purpose': 't'})
        tid = re.search(r'text_id (\w+)', out[0]).group(1)
        body = '\n'.join(out[2:])
        self.assertIn('proves: start: [start]; works: [project menu]', body)
        self.assertFalse(any(j.kind == 'approval' for j in self.d.jobs.values() if j.sess is self.s
                             and j.state == 'running'))
        with self.assertRaisesRegex(daemon.Refused, 'changed since approval_text'):
            self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 'other', 'text_id': tid})
        seen = []
        daemon.ask_person = lambda title, text: (seen.append(text), True)[1]
        self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't', 'text_id': tid})
        for _ in range(50):
            if seen:
                break
            time.sleep(0.05)
        self.assertEqual(seen, [body])

    @needs_runner
    def test_one_post_one_yes(self):
        # the typed yes to the posted approval_text is the go: no second request (owner, 2026-11-30)
        plan = os.path.join(PLANS, 'menus.txt')
        self.fake_pass(self.d.plan_info(plan))
        go = {'plans': [plan], 'purpose': 't'}
        popups = []
        daemon.ask_person = lambda title, text: popups.append(text) or False
        saved = daemon.FALLBACK
        try:
            daemon.FALLBACK = 'popup'
            tid = re.search(r'text_id (\w+)', self.d.t_approval_text(self.s, go)[0]).group(1)
            with self.assertRaisesRegex(daemon.Refused, 'only the popup'):
                self.d.t_approve_plan(self.s, dict(go, text_id=tid, reply='cmsg_yes'))
            daemon.FALLBACK = 'thread'
            out = self.d.t_approval_text(self.s, go)
            self.assertIn('no second request', out[1])
            with self.assertRaisesRegex(daemon.Refused, 'needs the text_id'):
                self.d.t_approve_plan(self.s, dict(go, reply='cmsg_yes'))
            with self.assertRaisesRegex(daemon.Refused, 'not its words'):
                self.d.t_approve_plan(self.s, dict(go, text_id=tid, reply='yes'))
            with self.assertRaisesRegex(daemon.Refused, 'changed since approval_text'):
                self.d.t_approve_plan(self.s, dict(go, purpose='other', text_id=tid, reply='cmsg_yes'))
            other = daemon.Session('other-session', 1, self.s.cwd)   # its text names its own session
            with self.assertRaisesRegex(daemon.Refused, 'changed since approval_text'):
                self.d.t_approve_plan(other, dict(go, text_id=tid, reply='cmsg_yes'))
            self.d.texts['%s %s' % (self.s.sid, tid)] -= daemon.DIALOG_TIMEOUT + 1
            with self.assertRaisesRegex(daemon.Refused, 'is a No after'):
                self.d.t_approve_plan(self.s, dict(go, text_id=tid, reply='cmsg_yes'))
            self.d.t_approval_text(self.s, go)                # posted again: a fresh 30 min
            out = self.d.t_approve_plan(self.s, dict(go, text_id=tid, reply='cmsg_yes'))
            self.assertTrue(out[0].startswith('ok: token: ap-'), out)
            self.assertEqual(popups, [])                      # nobody was asked a second time
            token = out[0].split()[2]
            self.assertIn(token, self.d.approvals)
            self.d.t_end_go(self.s, {'approval': token})
            with self.assertRaisesRegex(daemon.Refused, 'not given text_id'):   # one yes, one go
                self.d.t_approve_plan(self.s, dict(go, text_id=tid, reply='cmsg_yes'))
        finally:
            daemon.FALLBACK = saved

    def test_unit_state_reads_nothing_from_the_unit(self):
        out = self.d.t_unit_state(self.s, {'unit': 'rytm'})
        self.assertTrue(out[0].startswith('ok: rytm as known now'), out)
        self.assertIn('projects: no hardware listing recorded yet', '\n'.join(out))
        os.makedirs(os.path.join(daemon.STATE, 'unit-state'), exist_ok=True)
        daemon.write_json(os.path.join(daemon.STATE, 'unit-state', 'rytm.json'),
                          {'time': time.time() - 120, 'projects': ['121 ~T SETUP']})
        out = '\n'.join(self.d.t_unit_state(self.s, {'unit': 'rytm'}))
        self.assertIn('  121 ~T SETUP', out)
        self.assertIn('2 min ago', out)

    @needs_runner
    def test_no_dialog_no_token(self):
        plan = os.path.join(PLANS, 'menus.txt')
        self.fake_pass(self.d.plan_info(plan))
        daemon.ask_person = lambda title, text: False
        out = self.d.t_approve_plan(self.s, {'plans': [plan], 'purpose': 't'})
        rid = out[0].split()[1].rstrip(',')
        time.sleep(0.2)
        self.assertEqual(self.d.jobs[rid].state, 'refused')

    def test_status_waits_for_the_end(self):
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'plan t')
        self.d.jobs[job.id] = job

        def finish():
            time.sleep(1.0)
            job.state, job.lines = 'pass', ['t: PASS']
        threading.Thread(target=finish, daemon=True).start()
        t0 = time.time()
        out = self.d.t_status(self.s, {'run_id': job.id, 'wait_s': 30})
        self.assertTrue(out[0].startswith('pass: ') and out[1] == 't: PASS', out)
        self.assertLess(time.time() - t0, 5)
        job.state = 'running'
        out = self.d.t_status(self.s, {'run_id': job.id, 'wait_s': 0})
        self.assertTrue(out[0].startswith('running: '), out)

    @needs_runner
    def test_emulator_run_needs_no_claim_and_uses_a_twin(self):
        with self.assertRaisesRegex(daemon.Refused, 'no rytm emulator is running'):
            daemon.Daemon.check_connected(type('D', (), {'emulator_procs': lambda self, u: []})(),
                                          'rytm', 'emulator')
        self.d.emulator_procs = lambda unit: [1234]       # someone else's: never used
        with self.assertRaisesRegex(daemon.Refused, 'this session has no rytm emulator'):
            self.d.t_run_plan(self.s, {'plan': os.path.join(PLANS, 'menus.txt'), 'target': 'emulator'})
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        self.d.t_run_plan(self.s, {'plan': os.path.join(PLANS, 'menus.txt'), 'target': 'emulator'})
        job, stages = self.started[-1]
        self.assertTrue(callable(stages[0]) and callable(stages[-1]))   # the saved-project check
        cmd = stages[1]
        self.assertIn('tcp:127.0.0.1:7399', cmd)
        self.assertTrue(cmd[-1].startswith(os.environ['ELKBENCH_DIR']))

    @needs_runner
    def test_failed_plan_keeps_its_failure_lines(self):
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        self.d.t_run_plan(self.s, {'plan': os.path.join(PLANS, 'menus.txt'), 'target': 'emulator'})
        job, _ = self.started[-1]
        out = '\n'.join(['P on the emulator: FAIL (9 steps, 137 s) - %s' % TMP] +
                        ['  ok   step %d' % i for i in range(1, 7)] +
                        ['  FAIL 6 euclid', '  skip 7 humanise',
                         'first failure, 6 euclid: AssertionError: screen differs',
                         '    ----.---.', '    #--.-----', '    ----.---. (saved s6-got.png, -diff.png)'])
        self.done(job, 1, out)
        self.assertEqual(job.state, 'fail')
        self.assertIn('6 step(s) ok', job.lines)
        self.assertIn('FAIL 6 euclid', job.lines)
        self.assertTrue(any(l.startswith('first failure, 6 euclid') for l in job.lines), job.lines)
        self.assertIn('#--.-----', job.lines)                  # the diff picture, after the lines
        ev = job.lines.index('evidence: %s' % TMP)
        self.assertEqual(job.lines[ev - 1], '----.---. (saved s6-got.png, -diff.png)')
        self.assertEqual(job.lines[0], 'P on the emulator: FAIL (9 steps, 137 s)')   # path once, in evidence
        self.assertEqual(job.lines[ev + 1], 'log: %s' % os.path.join(TMP, 'log.txt'))

    def test_flash_result_keeps_what_the_log_says(self):
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        os.makedirs(daemon.STATE, exist_ok=True)              # where a pass is recorded
        flog = os.path.join(self.s.folder('rytm'), 'elkflash.log')
        with open(flog, 'w', encoding='utf-8') as fh:
            fh.write('Committed: an earlier flash\n')             # elkflash appends: not this one's
        self.d.t_flash(self.s, {'unit': 'rytm', 'image': self.saved['stock'][0], 'target': 'emulator'})
        job, _ = self.started[-1]
        with open(flog, 'a', encoding='utf-8') as fh:
            fh.write('sending 30720-byte chunks\nsent 1048576 bytes in 35 chunks, 40.0 s (25.6 KiB/s), 0 resends\n'
                     'Committed: the device is erasing and writing its flash now and restarts by itself.\n'
                     'waiting\rback after 31 s: Analog Rytm MKII, OS 1.74\n')
        self.done(job, 0, 'ok: back after 31 s: Analog Rytm MKII, OS 1.74\n')
        self.assertRegex(job.lines[0], r'^elkbench: %s flash \S+ on rytm starts ' % job.id)
        self.assertEqual(job.lines[1:4], ['sent 1048576 bytes in 35 chunks, 40.0 s (25.6 KiB/s), 0 resends',
                                          'Committed: the device is erasing and writing its flash now and '
                                          'restarts by itself.',
                                          'ok: back after 31 s: Analog Rytm MKII, OS 1.74'])
        self.assertEqual(job.lines[4], 'log: %s' % flog)

    def test_flash_logs_every_request_and_the_quiet_time_before_it(self):
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        os.makedirs(daemon.STATE, exist_ok=True)
        port = self.d.busy_port('rytm@tcp:127.0.0.1:7399', 'emulator', 'plan setup test project in 121')
        port.release()
        port.freed -= 4.2                                     # the plan ended 4.2 s ago
        self.d.t_flash(self.s, {'unit': 'rytm', 'image': self.saved['stock'][0], 'target': 'emulator'})
        job, cmd = self.started[-1]
        self.assertIn('--verbose', cmd)                       # with --quiet: into elkflash.log
        self.assertEqual(cmd[cmd.index('--verbose') - 1], '--quiet')
        flog = os.path.join(self.s.folder('rytm'), 'elkflash.log')
        with open(flog, encoding='utf-8') as fh:
            first = fh.read().splitlines()[-1]                # written before elkflash appends
        self.assertRegex(first, r'^elkbench: %s flash \S+ on rytm starts \d\d:\d\d:\d\d, 4\.\d s after the '
                                r'last use of this port ended \(plan setup test project in 121\)$' % job.id)
        with open(flog, 'a', encoding='utf-8') as fh:
            fh.write('no reply to PING, retrying (2/3)\n')
        self.done(job, 1, 'failed (exit 1): error: no reply to command 0x01 (seq 1) in 9 s\n')
        self.assertEqual(job.lines[0], first)
        self.assertIn('no reply to PING, retrying (2/3)', job.lines)   # a resend shows in status

    def test_port_lock_remembers_the_user_before(self):
        lk = self.d.busy_port('rytm', 'hardware', 'data ls')
        self.assertEqual(lk.before, (None, None))
        self.assertIn('no earlier use of this port', daemon.flash_start_line(
            daemon.Job(self.s, 'flash', 'rytm', 'hardware', 'flash X.syx'), lk))
        lk.release()
        freed = lk.freed
        again = self.d.busy_port('rytm', 'hardware', 'flash X.syx')
        self.assertIs(again, lk)
        self.assertEqual(again.before, (freed, 'data ls'))
        line = daemon.flash_start_line(daemon.Job(self.s, 'flash', 'rytm', 'hardware', 'flash X.syx'), again,
                                       now=freed + 12.34)
        self.assertTrue(line.endswith('12.3 s after the last use of this port ended (data ls)'), line)
        with self.assertRaises(daemon.Refused):
            self.d.busy_port('rytm', 'hardware', 'steps')             # still one user per port
        again.release()

    def test_saved_project_changes(self):
        steps = [('save', ['save-project 126 "~T X" GLOBAL,YES']), ('more', ['keys YES', 'save-project 7'])]
        self.assertEqual(daemon.saved_slots(steps), {126, 7})
        before = {1: ('MINE', 'a'), 2: ('OTHER', 'b'), 126: ('~T OLD', 'c')}
        self.assertEqual(daemon.project_changes(before, {**before, 126: ('~T X', 'd')}, {126}), [])
        self.assertEqual(daemon.project_changes(before, {1: ('MINE', 'z'), 3: ('NEW', 'e'), 126: ('~T X', 'd')},
                                                {126}),
                         ["project 1 changed ('MINE')", "project 2 removed (was 'OTHER')", "project 3 added ('NEW')"])
        self.assertEqual(daemon.project_changes(before, {**before, 2: ('~T OTHER', 'b')}, set()),
                         ["project 2 renamed 'OTHER' -> '~T OTHER'"])

    def test_emulator_plan_fails_on_a_write_outside_its_slots(self):
        reads = [{1: ('MINE', 'a'), 126: ('~T OLD', 'c')}, {1: ('MINE', 'z'), 126: ('~T X', 'd')}]
        self.d.saved_projects = lambda addr, folder: reads.pop(0)
        info = {'steps': [('s', ['save-project 126 "~T X" YES'])]}
        before, run, after = self.d.guard_projects(info, 'tcp:127.0.0.1:7399', ['run'], TMP)
        self.assertEqual(run, ['run'])
        self.assertEqual(before(0, ''), (0, ''))
        rc, out = after(0, '')
        self.assertEqual(rc, 1)
        self.assertIn("project 1 changed ('MINE')", out)
        reads[:] = [{1: ('MINE', 'a')}, {1: ('MINE', 'a'), 126: ('~T X', 'd')}]
        before(0, '')
        self.assertEqual(after(0, '')[0], 0)

    def test_writes_header_lets_stock_write_listed_test_slots_only(self):
        # writes = 128 (decided 2026-11-11): stock's own write into 128 passes, one into 127 fails
        self.assertEqual(daemon.stock_write_slots('128'), {128})
        self.assertEqual(daemon.stock_write_slots('121-122, 128'), {121, 122, 128})
        self.assertEqual(daemon.stock_write_slots(None), set())
        for bad in ('5', '120-121', '129', 'all', '128-127'):
            with self.assertRaises(ValueError):
                daemon.stock_write_slots(bad)
        info = {'steps': [('s', ['save-project 121 "~T X" YES'])], 'stock_writes': {128}}
        self.assertEqual(daemon.plan_slots(info), {121, 128})
        reads = [{121: ('~T X', 'a')}, {121: ('~T X', 'b'), 128: ('NEW PROJECT', 'c')}]
        self.d.saved_projects = lambda addr, folder: reads.pop(0)
        before, run, after = self.d.guard_projects(info, 'tcp:127.0.0.1:7399', ['run'], TMP)
        before(0, '')
        self.assertEqual(after(0, '')[0], 0)
        reads[:] = [{121: ('~T X', 'a')}, {121: ('~T X', 'a'), 127: ('NEW PROJECT', 'c')}]
        before(0, '')
        rc, out = after(0, '')
        self.assertEqual(rc, 1)
        self.assertIn("project 127 added ('NEW PROJECT')", out)

    @needs_runner
    def test_plan_info_reads_the_writes_header(self):
        text = read(os.path.join(PLANS, 'menus.txt'))
        plan = os.path.join(PLANS, 'writes-hdr.txt')
        self.addCleanup(lambda: os.path.exists(plan) and os.remove(plan))
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('writes = 128' + chr(10) + text)
        info = self.d.plan_info(plan)
        self.assertEqual(info['stock_writes'], {128})
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('writes = 5' + chr(10) + text)
        with self.assertRaises(daemon.Refused) as e:
            self.d.plan_info(plan)
        self.assertIn('only the test slots 121-128', str(e.exception))

    def test_every_unit_with_a_runner_guards_its_saved_projects(self):
        for unit in ('rytm', 'a4', 'digitone', 'digitakt'):
            if unit in daemon.UNITS:
                self.assertTrue(daemon.guards_projects(unit), unit)
        self.assertFalse(daemon.guards_projects('no-such-unit'))

    @needs_runner
    def test_digitone_emulator_plan_guards_its_saved_projects(self):
        plan = os.path.join(TMP, 'dn-guard.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('unit = digitone\n[home]\nexpect-screen home 2\n')
        proc = type('P', (), {'poll': lambda self: None, 'pid': 97})()
        saved = daemon.DIGIHEALTH
        daemon.DIGIHEALTH = TMP
        guarded = []
        self.d.guard_projects = lambda info, addr, cmd, folder: (guarded.append(addr), ['guarded'])[1]
        self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                          address='tcp:127.0.0.1:7402')
        try:
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})
        finally:
            daemon.DIGIHEALTH = saved
            self.d.emulators.pop((self.s.sid, 'digitone'), None)
        self.assertEqual(guarded, ['tcp:127.0.0.1:7402'])
        self.assertEqual(self.started[-1][1], ['guarded'])

    def test_hand_steps_are_named(self):
        steps = [('setup', ['keys PLAY', 'listen the kick plays']), ('turn (hardware)', ['turn A 1']),
                 ('check', ['shot s1', 'listen  "the snare, then silence"  # by hand'])]
        self.assertEqual(daemon.hand_steps(steps), ['[setup] listen the kick plays',
                                                    '[turn (hardware)] (hardware section)',
                                                    '[check] listen the snare, then silence'])

    def test_run_files_in_saved_order(self):
        d = tempfile.mkdtemp(dir=TMP)
        for i, n in enumerate(['b.png', 'a.png', 'log.txt']):
            open(os.path.join(d, n), 'w').close()
            os.utime(os.path.join(d, n), (1000 + i, 1000 + i))
        self.assertEqual(daemon.run_files(d), ['b.png', 'a.png'])
        self.assertEqual(daemon.run_files(d, limit=1), ['b.png', '(1 more)'])
        self.assertEqual(daemon.run_files(os.path.join(d, 'none')), [])

    def test_near_miss_names(self):
        self.assertEqual(daemon.tidy_call('Run_Plan', {'Plan': 'p', 'target': 'Emulator', '_elicit': True}),
                         ('run_plan', {'plan': 'p', 'target': 'emulator', '_elicit': True}))
        self.assertEqual(daemon.tidy_call('shot', {'unit': 'Rytm', 'target': 'hardware'})[1]['unit'], 'rytm')
        self.assertEqual(daemon.tidy_call('claim', {'unit': ['A4', 'Rytm'], 'purpose': 'x'})[1]['unit'],
                         ['a4', 'rytm'])
        with self.assertRaisesRegex(daemon.Refused, "takes no argument 'run'.*run_id"):
            daemon.tidy_call('status', {'run': 'r-1'})
        with self.assertRaisesRegex(daemon.Refused, "not one of emulator, hardware"):
            daemon.tidy_call('flash', {'unit': 'rytm', 'image': 'x', 'target': 'emu'})
        with self.assertRaisesRegex(daemon.Refused, 'no tool'):
            daemon.tidy_call('plan', {})

    def test_build_boots_a_fresh_emulator(self):
        calls = []
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99, 'terminate': lambda self: calls.append('stop'),
                              'wait': lambda self, t: 0})()

        def start(s, a, snapshot=None, power_off=False, usb_audio=False):
            calls.append(('start', a['build']))
            self.d.emulators[(s.sid, a['unit'])] = dict(proc=proc, session=s.sid, build='b',
                                                        address='tcp:127.0.0.1:7400')
            return ['ok: rytm emulator running', 'its first boot shows two prompts']
        self.d.t_emulator = start
        self.assertEqual(self.d.emu_ready(self.s, 'rytm', 'B.syx'),
                         ('tcp:127.0.0.1:7400', ['ok: rytm emulator running']))
        self.assertEqual(self.d.emu_ready(self.s, 'rytm', 'B.syx')[0], 'tcp:127.0.0.1:7400')
        self.assertEqual(calls, [('start', 'B.syx'), 'stop', ('start', 'B.syx')])
        self.assertEqual(self.d.emu_ready(self.s, 'rytm', None), ('tcp:127.0.0.1:7400', []))

    @needs_runner
    def test_setup_snapshot_split(self):
        plan = os.path.join(TMP, 'snap-plan.txt')
        with open(os.path.join(PLANS, 'menus.txt'), encoding='utf-8') as fh:
            text = fh.read()
        first = re.search(r'^\[(.+)\]$', text, re.M).group(1)
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('format = 1', 'format = 1\nsnapshot-after = %s\nrefs = %s'
                                  % (first, os.path.join(PLANS, 'refs')), 1))
        info = self.d.plan_info(plan)
        self.assertEqual(info['setup'], 1)
        setup = self.d.twin(info, False, self.s.sid, sections=info['steps'][:1], tag=' setup')
        rest = self.d.twin(info, False, self.s.sid, sections=info['steps'][1:], tag=' after setup')
        import testplan
        self.assertEqual([n for n, _ in testplan.parse(setup)[1]], [first])
        self.assertEqual(testplan.parse(rest)[1], info['steps'][1:])
        self.assertEqual(testplan.parse(rest)[0]['name'], info['name'] + ' after setup')
        build = os.path.join(TMP, 'b.syx')
        with open(build, 'wb') as fh:
            fh.write(b'x')
        k = self.d.snapshot_key(info, build)
        with open(build, 'wb') as fh:
            fh.write(b'y')
        self.assertNotEqual(k, self.d.snapshot_key(info, build))     # another build, another snapshot
        bad = plan + '.bad'
        with open(bad, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('format = 1', 'format = 1\nsnapshot-after = nope', 1))
        with self.assertRaisesRegex(daemon.Refused, 'snapshot-after names no section'):
            self.d.plan_info(bad)
        # nothing the emulator runs after the setup: every resumed run would have no step
        last = re.findall(r'^\[(.+)\]$', text, re.M)[-1]
        with open(bad, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('format = 1', 'format = 1\nsnapshot-after = %s' % last, 1))
        with self.assertRaisesRegex(daemon.Refused, 'leaves no section the emulator runs after it'):
            self.d.plan_info(bad)

    def fake_power_off_emulator(self, unit='rytm'):
        """A stand-in analog-emu in TMP: it says its USB MIDI port listens and, given
        --power-off, prints the power-off save on `quit` or the end of stdin (FAKE_EMU_NO_SAVE:
        the lines of a power-off whose save did not finish)."""
        folder = os.path.join(TMP, 'fake-emu')
        os.makedirs(folder, exist_ok=True)
        script = os.path.join(folder, 'fake-rytm.py')
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('#!%s\n' % sys.executable + (
                '# power off: no --card, nothing kept (the mark elkbench looks for in a build)\n'
                'import os, sys\n'
                'a = sys.argv\n'
                'print("usb midi tcp: listening on", a[a.index("--usb-midi-tcp") + 1], flush=True)\n'
                'if "--din-midi-tcp" in a: print("din midi tcp: listening", flush=True)\n'
                'print("args", " ".join(a[1:]), flush=True)\n'
                'if "--stdin-commands" not in a:\n'
                '    import time; time.sleep(120)\n'
                'for line in sys.stdin:\n'
                '    if line.strip() == "quit": break\n'
                'if "--power-off" in a:\n'
                '    if os.environ.get("FAKE_EMU_NO_SAVE"):\n'
                '        print("power off: the firmware did not finish its power-fail handler")\n'
                '    else:\n'
                '        print("power off: working state saved")\n'
                '        print("wrote card", a[a.index("--card") + 1] if "--card" in a else "-")\n'))
        if os.name == 'nt':                  # Windows starts a .cmd, not a shebang script
            exe = 'rytm.cmd'
            with open(os.path.join(folder, exe), 'w', encoding='utf-8') as fh:
                fh.write('@"%s" "%s" %%*\r\n' % (sys.executable, script))
                fh.write('@rem power off: no --card, nothing kept\r\n')
        else:
            exe = os.path.basename(script)
            os.chmod(script, 0o755)
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU, daemon.ELKFLASH = folder, TMP
        daemon.UNITS[unit].update(emu_exe=exe, emu_card=None)
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        self.d.wait_for_os = lambda addr, tries=30: True
        self.addCleanup(lambda: [self.d.stop_emulator(e) for e in self.d.emulators.values()])
        return folder

    def test_power_cycle_parts(self):
        steps = [('a', ['tap NO', 'power-cycle', 'tap YES']), ('b', ['wait 1']),
                 ('c', ['say proves works: x', 'power-cycle  # by hand on the unit']), ('d', ['expect-screen x 1'])]
        parts = daemon.power_cycle_parts(steps)
        self.assertEqual(parts, [[('a', ['tap NO'])], [('a, after the power cycle', ['tap YES']), ('b', ['wait 1']),
                                                       ('c', ['say proves works: x'])], [('d', ['expect-screen x 1'])]])
        self.assertEqual(daemon.power_cycles(steps), ['[a] power-cycle', '[c] power-cycle'])
        self.assertEqual(daemon.power_cycle_parts([('a', ['power-cycle', 'tap NO'])]),
                         [[], [('a, after the power cycle', ['tap NO'])]])
        self.assertEqual(daemon.power_cycle_parts([('a', ['tap NO'])]), [[('a', ['tap NO'])]])

    @needs_runner
    def test_power_cycle_plans_refused(self, unit='rytm'):
        plan = self.sample('power-cycle.txt', unit)
        text = read(plan)
        info = self.d.plan_info(plan)
        self.assertEqual(info['power_cycles'], ['[kept] power-cycle'])
        for change, why in (
                (lambda t: t + 'power-cycle\n', 'power cycle 2 has no machine assertion'),
                (lambda t: t.replace('power-cycle', 'power-cycle now'), 'takes nothing more'),
                (lambda t: t.replace('[kept]', '[kept (hardware)]'), r'in a \(hardware\) section'),
                # a section after the setup, so the snapshot-after check itself passes
                (lambda t: t.replace('format = 1', 'format = 1\nsnapshot-after = kept') + '\n[after]\nsay done\n',
                 'in the setup'),
                (lambda t: t.replace('unit = %s' % unit, 'unit = digitone'), '(?i)Rytm and A4 only|digi'),
                (lambda t: t.replace('format = 1', 'format = 1\nflash = %s' % os.path.join(TMP, 'os', 'test-build.syx')),
                 'cannot flash')):
            bad = os.path.join(TMP, 'pc-bad.txt')
            with open(bad, 'w', encoding='utf-8') as fh:
                fh.write(change(text).replace('refs = refs/menus', 'refs = %s' % os.path.join(PLANS, 'refs', 'menus')))
            with self.assertRaisesRegex(daemon.Refused, why):
                self.d.plan_info(bad)
        noread = os.path.join(TMP, 'pc-noread.txt')
        with open(noread, 'w', encoding='utf-8') as fh:
            fh.write(text.rsplit('expect-screen', 1)[0].replace('refs = refs/menus', 'refs = %s' % os.path.join(
                PLANS, 'refs', 'menus')) + 'shot readback.png\n')
        with self.assertRaisesRegex(daemon.Refused, 'power cycle 1 has no machine assertion'):
            self.d.plan_info(noread)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        with self.assertRaisesRegex(daemon.Refused, 'batches do not run those yet'):
            self.d.t_batch(self.s, {'plan': plan, 'variants': [{}], 'build': build})
        self.d.emu_has_snapshots = lambda unit: False
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        # a gate runs only start runs that stop before the first power cycle: a run from a start
        # that must pass (no contrast for it) would reach the power cycle
        self.with_starts(unit)
        with self.assertRaisesRegex(daemon.Refused, r'start dirty \(must pass\).* would reach a power cycle or mods step'):
            self.d.t_batch(self.s, {'gate': True, 'plans': [plan], 'build': build})
        late = os.path.join(TMP, 'pc-late.txt')
        with open(late, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('refs = refs/menus', 'refs = %s' % os.path.join(PLANS, 'refs', 'menus')).replace(
                'power-cycle\n', 'power-cycle\nsay contrast fresh, dirty, occupied, testslot: x\n'))
        with self.assertRaisesRegex(daemon.Refused, r'stop in \[kept\]\).* would reach'):
            self.d.t_batch(self.s, {'gate': True, 'plans': [late], 'build': build})

    def fake_timing_emulator(self):
        """fake_power_off_emulator, plus what an analog-emu with unit timing and --usb-overbridge has."""
        folder = self.fake_power_off_emulator('rytm')
        with open(os.path.join(folder, daemon.UNITS['rytm']['emu_exe']), 'a', encoding='utf-8') as fh:
            fh.write('@rem DTEMU_TIMING\r\n' if os.name == 'nt' else '')
        script = os.path.join(folder, 'fake-rytm.py')
        with open(script, encoding='utf-8') as fh:
            text = fh.read()
        with open(script, 'w', encoding='utf-8') as fh:     # its switch line, as rytm --usb-overbridge prints it
            fh.write(text.replace('print("args", ', 'if "--usb-overbridge" in a: print("usb overbridge: USB CONFIG = '
                                  'OVERBRIDGE at 9.00 s; the host re-enumerates", flush=True)\nprint("args", ')
                     + '# DTEMU_TIMING\n')
        saved = self.d.emu_help
        self.addCleanup(lambda: setattr(self.d, 'emu_help', saved))
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR] [--usb-overbridge [SECS]]'
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        return folder

    def test_emulator_timing_launch(self):
        """timing unit: DTEMU_TIMING in the emulator's environment and, on the Rytm, the Sidecar's
        Overbridge stream (--usb-overbridge); nothing set: as before; refused by an analog-emu without them."""
        self.fake_timing_emulator()
        build = os.path.join(TMP, 'os', 'test-build.syx')
        start = lambda **a: self.d.t_emulator(self.s, dict(a, action='start', unit='rytm', build=build))
        start()
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertNotIn('--usb-overbridge', e['cmd'])
        self.assertIsNone(e['env'])                          # not set: the daemon's own environment
        self.d.stop_emulator(e)
        lines = start(timing='unit')
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertEqual(e['cmd'][e['cmd'].index('--usb-overbridge'):][:2], ['--usb-overbridge', '9'])
        self.assertEqual(e['env']['DTEMU_TIMING'], 'unit')
        self.assertTrue(any('timing unit, Overbridge stream on' in l for l in lines), lines)
        self.d.stop_emulator(e)
        os.environ['DTEMU_TIMING'] = 'exact'
        self.addCleanup(lambda: os.environ.pop('DTEMU_TIMING', None))
        start(timing='off')
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertNotIn('DTEMU_TIMING', e['env'])            # off is off, whatever the daemon has
        self.assertNotIn('--usb-overbridge', e['cmd'])
        self.d.stop_emulator(e)
        saved = daemon.EMU_CONF
        self.addCleanup(lambda: setattr(daemon, 'EMU_CONF', saved))
        daemon.EMU_CONF = {'timing': 'exact', 'stream': False}     # config.toml's [emulator]
        start()
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertEqual((e['env']['DTEMU_TIMING'], '--usb-overbridge' in e['cmd']), ('exact', False))
        self.d.stop_emulator(e)
        daemon.EMU_CONF = {}
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'has none: build one, or stream = no'):
            start(timing='unit')
        start(timing='unit', stream=False)                     # no stream: no --usb-overbridge needed
        self.d.stop_emulator(self.d.emulators[(self.s.sid, 'rytm')])
        self.d.emu_help_text.clear()
        exe = os.path.join(daemon.ANALOG_EMU, daemon.UNITS['rytm']['emu_exe'])
        with open(exe, encoding='utf-8') as fh:
            text = fh.read()
        with open(exe, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('DTEMU_TIMING', 'no timing'))
        with self.assertRaisesRegex(daemon.Refused, 'needs an analog-emu with unit timing'):
            start(timing='unit', stream=False)

    def test_wait_for_stream(self):
        """Nothing is sent before the stream has switched on; an OS whose USB layout is not 1.74's, or an
        emulator that ended, says why; without the stream there is nothing to wait for."""
        log = os.path.join(TMP, 'stream.log')
        proc = types.SimpleNamespace(poll=lambda: None)
        t = daemon.emu_timing('rytm', {'timing': 'unit'}, {}, {})
        for text, why in (('usb overbridge: USB CONFIG = OVERBRIDGE at 9.00 s; the host re-enumerates\n', None),
                          ('usb overbridge: not OS 1.74\'s USB mode layout (mode 0x0, table 0x0); left as it is\n',
                           'did not start: usb overbridge: not OS 1.74')):
            with open(log, 'w', encoding='utf-8') as fh:
                fh.write('usb midi tcp: listening\n' + text)
            got = self.d.wait_for_stream(proc, log, t)
            self.assertTrue(got is None if why is None else why in got, got)
        with open(log, 'w', encoding='utf-8') as fh:
            fh.write('usb midi tcp: listening\n')
        self.assertIn('ended before', self.d.wait_for_stream(types.SimpleNamespace(poll=lambda: 1), log, t))
        self.assertIsNone(self.d.wait_for_stream(proc, log, daemon.emu_timing('rytm', {'timing': 'unit', 'stream': False}, {}, {})))
        self.assertIsNone(self.d.wait_for_stream(proc, log, None))

    def test_cpu_gate_stage(self):
        """The gate after a passing run: the plan's own stats from second cpu_settle on, then readings of
        its own until it has cpu_readings; fails at cpu_fail, passes with a risk line above cpu_warn,
        and fails when nothing answers."""
        self.fake_timing_emulator()
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': build, 'timing': 'unit'})
        run = os.path.join(TMP, 'gate-run')
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'log.txt'), 'w', encoding='utf-8') as fh:
            fh.write('second 6: CPU 99.0 %, DSP 90.0 %\nsecond 92: CPU 88.0 %, DSP 82.0 %\n')
        out = 'x: PASS (3 steps) - %s\n' % run
        clock, calls = [1000.0], []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            second, cpu = replies.pop(0) if replies else (None, None)
            text = '' if second is None else '  second %d: CPU %.1f %%, DSP 80.0 %%\ndone\n' % (second, cpu)
            return types.SimpleNamespace(returncode=0 if text else 1, stdout=text, stderr='' if text else 'no answer')
        saved = daemon.subprocess, daemon.time
        self.addCleanup(lambda: (setattr(daemon, 'subprocess', saved[0]), setattr(daemon, 'time', saved[1])))
        daemon.subprocess = types.SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired)
        daemon.time = types.SimpleNamespace(time=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n),
                                            strftime=time.strftime)
        info = {'flash': None, 'os_file': None}
        t = daemon.emu_timing('rytm', {'timing': 'unit', 'cpu_readings': 3}, {}, {})
        self.assertEqual(t['quiet'], 10.0)
        job = types.SimpleNamespace()
        replies = [(80, 87.0), (95, 89.0), (100, 90.5), (105, 89.5)]   # s80: before boot settled, waits
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', info, t, job)(0, out)
        self.assertEqual((rc, job.cpu_gate['verdict']), (0, 'risk'))
        self.assertEqual([r[0] for r in job.cpu_gate['readings']], [95, 100, 105])   # its own, not s80
        self.assertEqual([r[0] for r in job.cpu_gate['plan_readings']], [92])           # shown: not s6
        self.assertIn('PASS with a margin risk, CPU max 90.5 %', line)
        self.assertIn("the plan's own readings (not judged): s92 88.0/82.0", line)
        self.assertEqual(calls[0][-2:], ['do', 'stats'])
        replies = [(95, 95.0), (100, 94.0), (105, 94.0)]
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', info, t, job)(0, out)
        self.assertEqual((rc, job.cpu_gate['verdict']), (1, 'fail'))
        replies = []                                                   # no analoghealth: never a pass
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', info, t, job)(0, 'x: PASS (1 steps) - %s\n' % TMP)
        self.assertEqual((rc, job.cpu_gate['verdict']), (1, 'not read'))
        self.assertIn('no answer', line)
        # an upgrade's reboot (a flash in the plan) without the stream's switch after it: never a pass
        log = self.d.emulators[(self.s.sid, 'rytm')]['log']
        with open(log, 'a', encoding='utf-8') as fh:
            fh.write('reset: booting C11N.syx from the flash\n')
        replies = [(95, 81.0), (100, 81.0), (105, 81.0)]
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', info, t, job)(0, out)
        self.assertEqual((rc, job.cpu_gate['verdict']), (1, 'not read'))
        self.assertIn('no Overbridge stream in the OS the emulator runs now', line)
        with open(log, 'a', encoding='utf-8') as fh:
            fh.write('usb overbridge: USB CONFIG = OVERBRIDGE at 9.10 s; the host re-enumerates\n')
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', info, t, job)(0, out)
        self.assertEqual((rc, job.cpu_gate['verdict']), (0, 'pass'))
        # a plan that leaves the emulator on stock: no stats there, the gate says so and lets it be
        stock = os.path.join(TMP, 'os', 'stock.syx')
        daemon.UNITS['rytm']['stock'] = [stock]
        rc, line = self.d.cpu_gate_stage(self.s, 'rytm', {'flash': stock, 'os_file': None}, t, job)(0, out)
        self.assertEqual(rc, 0)
        self.assertIn('not taken', line)

    @needs_runner
    def test_run_plan_timing(self):
        """run_plan with timing: the fresh emulator gets it, the CPU gate runs last, no setup snapshot;
        without build, a running emulator of another timing is refused."""
        self.fake_timing_emulator()
        plan = self.sample('menus.txt', 'rytm')
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'build': build, 'timing': 'unit'})
        job, cmd = self.started[-1]
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertEqual(e['env']['DTEMU_TIMING'], 'unit')
        self.assertIn('--usb-overbridge', e['cmd'])
        self.assertTrue(callable(cmd[-1]) and cmd[-1].__name__ == 'cpu-gate')
        with self.assertRaisesRegex(daemon.Refused, 'runs with timing unit.*give build'):
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'timing': 'unit', 'stream': False})
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'timing': 'unit', 'cpu_gate': False})
        job, cmd = self.started[-1]
        self.assertFalse(callable(cmd[-1]) and getattr(cmd[-1], '__name__', '') == 'cpu-gate')
        # the verdict: a failed gate fails the job and records no pass
        run = os.path.join(TMP, 'timing-run')
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True}, fh)
        job.cpu_gate = dict(verdict='risk', readings=[(96, 91.0, 85.0)], line='cpu gate: PASS with a margin risk')
        self.done(job, 0, 'menus: PASS (3 steps) - %s\n' % run)
        self.assertEqual(job.state, 'pass')                     # a risk passes, with its line
        self.assertIn('cpu gate: PASS with a margin risk', job.lines)
        forget_passes()
        job.cpu_gate = dict(verdict='fail', readings=[(96, 96.0, 85.0)], line='cpu gate: FAIL, CPU max 96.0 %')
        self.done(job, 0, 'menus: PASS (3 steps) - %s\n' % run)
        self.assertEqual(job.state, 'fail')
        self.assertIn('cpu gate: FAIL, CPU max 96.0 %', job.lines)
        self.assertFalse(any('recorded as the emulator pass' in l for l in job.lines), job.lines)
        with self.assertRaisesRegex(daemon.Refused, 'no timing option'):
            self.d.t_batch(self.s, {'plans': [plan], 'build': build, 'timing': 'unit'})

    def test_emulator_usb_midi_real(self):
        """units.rytm.emu_usb_midi_real: the emulator starts with --usb-midi-real (the firmware's own
        USB MIDI sender, so mod SysEx replies come back); refused by an analog-emu without it."""
        self.fake_power_off_emulator('rytm')
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': build})
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertNotIn('--usb-midi-real', e['cmd'])          # off unless config.toml sets it
        self.d.stop_emulator(e)
        daemon.UNITS['rytm']['emu_usb_midi_real'] = True
        self.addCleanup(lambda: daemon.UNITS['rytm'].pop('emu_usb_midi_real', None))
        saved = self.d.emu_help
        self.addCleanup(lambda: setattr(self.d, 'emu_help', saved))
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'has no --usb-midi-real'):
            self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': build})
        self.assertEqual(self.d.batch_emulator('rytm', build, TMP, 1)[2][:4], 'unit')
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR] [--usb-midi-real]'
        self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': build})
        e = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertIn('--usb-midi-real', e['cmd'])

    def test_power_cycle_emulator(self, unit='rytm'):
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        self.assertTrue(self.d.emu_has_power_off(unit))
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'build': build}, power_off=True)
        e = self.d.emulators[(self.s.sid, unit)]
        self.assertIn('--power-off', e['cmd'])
        self.assertIn('--stdin-commands', e['cmd'])
        first = e['address']
        rc, line = self.d.power_cycle(self.s, unit)
        self.assertEqual(rc, 0, line)
        self.assertIn('working state saved', line)
        self.assertNotEqual(e['address'], first)               # new ports, and the address follows
        self.assertEqual(e['boots'], 2)
        self.assertIsNone(e['proc'].poll())
        self.assertTrue(e['log'].endswith('emulator-boot2.log'))
        rc, line = self.d.power_cycle(self.s, unit, save=False)  # the no-save contrast: killed
        self.assertEqual(rc, 0, line)
        self.assertIn('killed, no save', line)
        os.environ['FAKE_EMU_NO_SAVE'] = '1'
        self.addCleanup(lambda: os.environ.pop('FAKE_EMU_NO_SAVE', None))
        self.d.stop_emulator(e)
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'build': build}, power_off=True)
        rc, line = self.d.power_cycle(self.s, unit)
        self.assertEqual(rc, 1)
        self.assertIn('did not finish its power-off save', line)
        self.assertIn('did not finish its power-fail handler', line)
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'build': build})   # without --power-off
        self.assertIn('did not start with --power-off', self.d.power_cycle(self.s, unit)[1])
        self.d.stop_emulator(self.d.emulators[(self.s.sid, unit)])
        # power_off on the emulator tool: a plan with power-cycle steps then runs on it without build
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'build': build, 'power_off': True})
        self.assertIn('--power-off', self.d.emulators[(self.s.sid, unit)]['cmd'])
        self.assertEqual(self.d.emu_ready(self.s, unit, None, power_off=True)[1], [])
        self.d.stop_emulator(self.d.emulators[(self.s.sid, unit)])

    def test_power_cycle_after_flash_boots_the_flash(self, unit='rytm'):
        """A flash into the emulator drops the start's OS file from its command line, so the next
        power cycle cold-boots what the flash holds (analog-emu boots a FIRMWARE it is given over
        --flash): before, it booted the old OS again while ping read the new version."""
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'build': build}, power_off=True)
        e = self.d.emulators[(self.s.sid, unit)]
        self.assertIn(os.path.abspath(build), e['cmd'])
        rc, line = self.d.power_cycle(self.s, unit)            # no flash yet: the start's OS again
        self.assertEqual(rc, 0, line)
        self.assertIn(os.path.abspath(build), e['cmd'])
        self.assertTrue(daemon.boot_from_flash(e))            # what a passing flash calls
        self.assertNotIn(os.path.abspath(build), e['cmd'])
        self.assertIn('--flash', e['cmd'])
        self.assertFalse(daemon.boot_from_flash(e))           # once
        rc, line = self.d.power_cycle(self.s, unit)
        self.assertEqual(rc, 0, line)
        self.assertNotIn(os.path.abspath(build), e['cmd'])
        self.assertIn('--flash', e['cmd'])
        self.d.stop_emulator(e)
        with open(os.path.join(e['work'], 'flash.img'), 'wb') as fh:   # what the fake's flash left
            fh.write(b'\0' * 16)
        self.d.t_emulator(self.s, {'action': 'start', 'unit': unit, 'keep_flash': True}, power_off=True)
        e = self.d.emulators[(self.s.sid, unit)]
        self.assertIsNone(e['boot_os'])                       # keep_flash boots the flash already
        self.assertFalse(daemon.boot_from_flash(e))
        self.d.stop_emulator(e)

    def test_digiemu_power_cycle(self):
        """digiemu's power cycle: `power-off` on its stdin, its save line, its boot on that card
        on the same link, then the OS's answer; a save that did not finish fails it."""
        tools = os.path.join(TMP, 'digiemu-po', 'tools')
        os.makedirs(tools, exist_ok=True)
        saved = daemon.DIGIEMU, daemon.DIGIHEALTH
        self.addCleanup(lambda: setattr(daemon, 'DIGIEMU', saved[0]) or setattr(daemon, 'DIGIHEALTH', saved[1]))
        daemon.DIGIEMU, daemon.DIGIHEALTH = os.path.dirname(tools), None
        with open(os.path.join(tools, 'usbrun.py'), 'w', encoding='utf-8') as fh:
            fh.write("ap.add_argument('--ob-audio-port')\n")
        self.assertFalse(self.d.digiemu_has_power_off())
        with open(os.path.join(tools, 'usbrun.py'), 'w', encoding='utf-8') as fh:
            fh.write("ap.add_argument('--power-off', action='store_true')\n")
        self.assertTrue(self.d.digiemu_has_power_off())
        daemon.DIGIEMU_UP_WAIT = 20
        script = os.path.join(TMP, 'fake-usbrun.py')
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('import os, sys, time\n'
                     'print("[usbrun] USB MIDI link on 127.0.0.1:7999", flush=True)\n'
                     'for line in sys.stdin:\n'
                     '    if line.strip() == "power-off":\n'
                     '        print("[usbrun] power off: supply cut", flush=True)\n'
                     '        if os.environ.get("FAKE_DIGIEMU_NO_SAVE"):\n'
                     '            print("[usbrun] power off: the OS did not finish its power-off save within 5 s"\n'
                     '                  " (0 blocks written)", flush=True)\n'
                     '            break\n'
                     '        print("[usbrun] power off: working state saved (5440 blocks written)", flush=True)\n'
                     '        print("[usbrun] power off: wrote card", flush=True)\n'
                     '        print("[usbrun] switching on again into X.syx", flush=True)\n'
                     '        time.sleep(1)\n'
                     '        print("[usbrun] up again after 61 s: gui.snap", flush=True)\n'
                     'time.sleep(30)\n')
        for no_save in (False, True):
            os.environ.pop('FAKE_DIGIEMU_NO_SAVE', None)
            if no_save:
                os.environ['FAKE_DIGIEMU_NO_SAVE'] = '1'
            self.addCleanup(lambda: os.environ.pop('FAKE_DIGIEMU_NO_SAVE', None))
            log_path = os.path.join(TMP, 'digiemu-po.log')
            log = open(log_path, 'w', encoding='utf-8')
            self.addCleanup(log.close)
            proc = subprocess.Popen([sys.executable, script], stdin=subprocess.PIPE, stdout=log,
                                    stderr=subprocess.STDOUT, env=dict(os.environ))
            self.addCleanup(proc.kill)
            e = dict(proc=proc, session=self.s.sid, build='X.syx', address='tcp:127.0.0.1:7999', log=log_path,
                     power_off=True, boots=1)
            self.d.emulators[(self.s.sid, 'digitone')] = e
            rc, line = self.d.power_cycle(self.s, 'digitone')
            if no_save:
                self.assertEqual(rc, 1, line)
                self.assertIn('did not finish its power-off save', line)
            else:
                self.assertEqual(rc, 0, line)
                self.assertIn('working state saved (5440 blocks written)', line)
                self.assertIn('up again at tcp:127.0.0.1:7999', line)
                self.assertEqual(e['boots'], 2)
            proc.kill()
            proc.wait()
        e['power_off'] = False
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(proc.kill)
        e['proc'] = proc
        self.assertIn('did not start with --power-off', self.d.power_cycle(self.s, 'digitone')[1])
        proc.kill()
        proc.wait()

    @needs_runner
    def test_power_cycle_run_plan(self, unit='rytm'):
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        plan = self.sample('power-cycle.txt', unit)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'build': build})
        job, cmd = self.started[-1]
        self.assertEqual([c.__name__ for c in cmd], ['part 1 of the plan',
                                                     'power cycle 1 (emulator: power-off save, cold boot)',
                                                     'part 2 of the plan'])
        self.assertEqual(cmd[1](0, '')[0], 0)                 # the power cycle itself
        info = self.d.plan_info(plan)
        import testplan
        hw = self.d.plan_stages(self.s, info, job, 'hardware', info['steps'])
        self.assertTrue(isinstance(hw[0], list) and callable(hw[1]) and isinstance(hw[2], list))
        part2 = testplan.parse(hw[2][-1])
        self.assertEqual([n for n, _ in part2[1]], ['kept, after the power cycle'])
        self.assertNotEqual(part2[0].get('emulator'), 'yes')
        self.assertNotIn('power-cycle', ''.join(l for _, ls in part2[1] for l in ls))
        res = []
        t = threading.Thread(target=lambda: res.append(hw[1](0, '')))
        t.start()
        for _ in range(50):
            if os.path.exists(job.listen_file):
                break
            time.sleep(0.1)
        flag = daemon.read_json(job.listen_file, {})
        self.assertTrue(flag['power_cycle'])
        self.assertIn('power cycle the %s by hand' % unit, flag['what'])
        os.remove(job.listen_file)                             # listen_done, on the person's word
        t.join(5)
        self.assertEqual(res[0][0], 0)
        self.fake_pass(info)
        _, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('POWER CYCLE BY HAND', body)
        self.assertIn('[kept] power-cycle', body)

    def test_replug_usb_parts(self):
        steps = [('a', ['tap NO', 'replug-usb', 'ping']), ('b', ['power-cycle']), ('c', ['expect-screen x 1'])]
        self.assertTrue(daemon.is_replug_usb('replug-usb  # by hand'))
        self.assertFalse(daemon.is_replug_usb('say replug-usb'))
        self.assertTrue(daemon.is_stage_step('replug-usb'))
        self.assertEqual(daemon.stage_parts(steps), [[('a', ['tap NO'])], [('a, after the USB replug', ['ping'])],
                                                     [('c', ['expect-screen x 1'])]])
        self.assertEqual(daemon.stage_steps(steps), ['replug-usb', 'power-cycle'])
        self.assertEqual(daemon.replugs(steps), ['[a] replug-usb'])
        self.assertEqual(daemon.power_cycles(steps), ['[b] power-cycle'])
        hand = daemon.hand_steps(steps)
        self.assertEqual(len(hand), 1)
        self.assertTrue(hand[0].startswith('[a] replug-usb (') and 'not tested in the emulator' in hand[0], hand)

    def test_usb_audio_play_parts(self):
        """`usb-audio play SECS` is a stage step: the plan runs in parts around it; it needs the
        seconds (1-600), a line of its own, the Rytm, and no (hardware) section or setup."""
        steps = [('a', ['tap NO', 'usb-audio play 4  # speakers', 'expect-screen x 1']), ('b', ['usb-audio play 4'])]
        self.assertTrue(daemon.is_usb_audio_play('usb-audio play 4'))
        self.assertFalse(daemon.is_usb_audio_play('say usb-audio play 4'))
        self.assertTrue(daemon.is_stage_step('usb-audio play 4'))
        self.assertEqual(daemon.usb_audio_secs('usb-audio play 4  # x'), 4)
        for bad in ('usb-audio play', 'usb-audio play 0', 'usb-audio play 601', 'usb-audio play x', 'usb-audio play 4 5'):
            self.assertIsNone(daemon.usb_audio_secs(bad), bad)
        self.assertEqual(daemon.stage_steps(steps), ['usb-audio play 4  # speakers', 'usb-audio play 4'])
        self.assertEqual(len(daemon.stage_parts(steps)), 3)
        self.assertEqual(daemon.usb_audio_plays(steps), ['[a] usb-audio play 4', '[b] usb-audio play 4'])
        self.d.check_usb_audio('rytm', steps, 0)
        for unit, st, setup, why in (
                ('a4', steps, 0, 'runs on the Rytm'),
                ('rytm', [('a', ['usb-audio play'])], 0, 'takes the seconds'),
                ('rytm', [('a', ['usb-audio play 4; wait 1'])], 0, 'on a line of its own'),
                ('rytm', [('a (hardware)', ['usb-audio play 4'])], 0, r'\(hardware\) section'),
                ('rytm', [('a', ['usb-audio play 4']), ('b', ['ping'])], 1, 'in the setup')):
            with self.assertRaisesRegex(daemon.Refused, why, msg=why):
                self.d.check_usb_audio(unit, st, setup)

    def test_usb_audio_emulator_args(self):
        """The plan's play steps start analog-emu idle (it plays only in them); the emulator tool's
        usb_audio switches USB CONFIG at 9 s; a build without the host is refused."""
        self.assertEqual(self.d.emu_usb_audio_args('rytm', False), [])
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-audio [SECS]] [--usb-audio-idle]'
        self.assertEqual(self.d.emu_usb_audio_args('rytm', True), ['--usb-audio-idle'])
        self.assertEqual(self.d.emu_usb_audio_args('rytm', False, True), ['--usb-audio'])
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-real]'
        with self.assertRaisesRegex(daemon.Refused, 'has no USB AUDIO/MIDI host'):
            self.d.emu_usb_audio_args('rytm', True)

    def replug_sample(self, unit='rytm'):
        """power-cycle.txt with its power-cycle step a USB replug, for `unit`."""
        path = os.path.join(PLANS, 'replug-usb-%s.txt' % unit)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(read(self.sample('power-cycle.txt', unit)).replace('power-cycle\n', 'replug-usb\n').replace(
                'after a power cycle', 'after a USB replug').replace('name = power cycle', 'name = replug usb').replace(
                'out = runs', 'out = runs-replug'))
        return path

    @needs_runner
    def test_replug_usb_plans_refused(self, unit='rytm'):
        plan = self.replug_sample(unit)
        text = read(plan)
        info = self.d.plan_info(plan)
        self.assertEqual(info['replugs'], ['[kept] replug-usb'])
        self.assertEqual(info['power_cycles'], [])
        self.assertEqual(info['stages'], ['replug-usb'])
        refs = 'refs = %s' % os.path.join(PLANS, 'refs', 'menus')
        for change, why in (
                (lambda t: t + 'replug-usb\n', 'USB replug 2 has no machine assertion'),
                (lambda t: t + 'replug-usb\ntry ping\n', 'USB replug 2 has no machine assertion.*try'),
                (lambda t: t.replace('replug-usb', 'replug-usb now'), 'takes nothing more'),
                (lambda t: t.replace('replug-usb', 'replug-usb; wait 1'), 'on a line of its own'),
                (lambda t: t.replace('[kept]', '[kept (hardware)]'), r'in a \(hardware\) section'),
                (lambda t: t.replace('format = 1', 'format = 1\nsnapshot-after = kept') + '\n[after]\nsay done\n',
                 'in the setup'),
                (lambda t: t.replace('unit = %s' % unit, 'unit = digitone'), 'Rytm and A4|digihealth'),
                (lambda t: t.replace('format = 1', 'format = 1\nflash = %s' % os.path.join(TMP, 'os', 'test-build.syx')),
                 'cannot flash')):
            bad = os.path.join(TMP, 'replug-bad.txt')
            with open(bad, 'w', encoding='utf-8') as fh:
                fh.write(change(text).replace('refs = refs/menus', refs))
            with self.assertRaisesRegex(daemon.Refused, why, msg=why):
                self.d.plan_info(bad)
        with self.assertRaisesRegex(daemon.Refused, 'replug-usb runs on the Rytm and A4'):
            self.d.check_replugs('digitone', info['steps'], None, 0)   # with digihealth set up too
        # a ping after the replug is the machine assertion it needs (no screen check)
        ping = os.path.join(TMP, 'replug-ping.txt')
        with open(ping, 'w', encoding='utf-8') as fh:
            fh.write(text.rsplit('replug-usb', 1)[0].replace('refs = refs/menus', refs) + 'replug-usb\nping\n')
        self.assertEqual(self.d.plan_info(ping)['replugs'], ['[kept] replug-usb'])
        # a power cycle after the replug: the replug's assertion must come before it
        early = os.path.join(TMP, 'replug-early.txt')
        with open(early, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('refs = refs/menus', refs).replace('replug-usb\n', 'replug-usb\npower-cycle\n'))
        with self.assertRaisesRegex(daemon.Refused, 'USB replug 1 has no machine assertion'):
            self.d.plan_info(early)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        with self.assertRaisesRegex(daemon.Refused, 'replug-usb, usb-audio or mods steps: batches do not run those yet'):
            self.d.t_batch(self.s, {'plan': plan, 'variants': [{}], 'build': build})

    def test_runtime_steps_are_stage_steps(self):
        steps = [('a', ['tap NO', 'runtime-start rt/host.py --x 1', 'expect-screen x 1', 'runtime-wait 20', 'ping'])]
        self.assertTrue(daemon.is_stage_step('runtime-start rt/host.py'))
        self.assertTrue(daemon.is_stage_step('runtime-wait 20'))
        self.assertEqual(daemon.stage_steps(steps), ['runtime-start rt/host.py --x 1', 'runtime-wait 20'])
        self.assertEqual(len(daemon.stage_parts(steps)), 3)

    @needs_runner
    def test_runtime_plan_emulator_only(self, unit='rytm'):
        """A plan with runtime-start / runtime-wait: its script's sha256 is part of the pass key;
        the go request, a hardware run_plan and a hardware stage list refuse it (emulator only);
        while a runtime runs, the next parts reach the emulator through its proxy."""
        script = os.path.join(PLANS, 'rt', 'host.py')
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('import sys\nsys.exit(0)\n')
        plan = os.path.join(PLANS, 'runtime-%s.txt' % unit)
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(self.sample('power-cycle.txt', unit)).replace(
                'power-cycle\n', 'runtime-start rt/host.py --expect session\nexpect-screen global-menu 2\nruntime-wait 20\n').replace(
                'name = power cycle', 'name = runtime').replace('out = runs', 'out = runs-runtime'))
        info = self.d.plan_info(plan)
        self.assertEqual([os.path.basename(p) for p, _a in info['runtime']], ['host.py'])
        self.assertEqual(info['stages'], ['runtime-start rt/host.py --expect session', 'runtime-wait 20'])
        key = info['key']
        with open(script, 'a', encoding='utf-8') as fh:
            fh.write('# changed\n')
        self.assertNotEqual(self.d.plan_info(plan)['key'], key)
        with self.assertRaisesRegex(daemon.Refused, 'emulator only'):
            self.d.go_request(self.s, {'plans': [plan]})
        with self.assertRaisesRegex(daemon.Refused, 'emulator only'):
            self.d.plan_stages(self.s, info, None, 'hardware', info['steps'])
        for change, why in ((lambda t: t.replace('runtime-wait 20\n', ''), 'no runtime-wait after it'),
                            (lambda t: t.replace('rt/host.py', '../host.py'), 'plan\'s folder|no such file'),
                            (lambda t: t.replace('--expect session', '--port tcp:127.0.0.1:1'), 'gives the script'),
                            (lambda t: t.replace('unit = %s' % unit, 'unit = digitone'), 'Rytm and A4|digihealth')):
            bad = os.path.join(PLANS, 'runtime-bad.txt')
            with open(bad, 'w', encoding='utf-8') as fh:
                fh.write(change(read(plan)))
            with self.assertRaisesRegex(daemon.Refused, why, msg=why):
                self.d.plan_info(bad)

        class Rt:                                   # a runtime of this session: emu_port gives its proxy
            proxy = types.SimpleNamespace(stopped=False, analogrun_addr='tcp:127.0.0.1:9')
        self.d.emulators[(self.s.sid, unit)] = {'proc': types.SimpleNamespace(poll=lambda: None),
                                                'address': 'tcp:127.0.0.1:8'}
        try:
            self.d.runtimes[(self.s.sid, unit)] = Rt()
            self.assertEqual(self.d.emu_port(self.s, unit), 'tcp:127.0.0.1:9')
            Rt.proxy.stopped = True
            self.assertEqual(self.d.emu_port(self.s, unit), 'tcp:127.0.0.1:8')
        finally:
            self.d.runtimes.pop((self.s.sid, unit), None)
            self.d.emulators.pop((self.s.sid, unit), None)

    @needs_runner
    def test_runtime_only_plan_runs_in_parts(self, unit='rytm'):
        """A plan whose only stage steps are runtime-start / runtime-wait runs in parts in the
        emulator: no part the runner gets holds a runtime step (it knows none: 'unknown step');
        run_plan target hardware still refuses it."""
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        script = os.path.join(PLANS, 'rt', 'host.py')
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('import sys\nsys.exit(0)\n')
        plan = os.path.join(PLANS, 'runtime-only-%s.txt' % unit)
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(self.sample('power-cycle.txt', unit)).replace(
                'power-cycle\n', 'runtime-start rt/host.py --root D:\\Development\\x\nexpect-screen global-menu 2\n'
                'runtime-wait 20\n').replace('name = power cycle', 'name = runtime only').replace(
                'out = runs', 'out = runs-runtime-only'))
        info = self.d.plan_info(plan)
        self.assertFalse(info['power_cycles'] or info['replugs'] or info['usb_audio'] or info['mods_steps'])
        self.assertEqual(info['runtime'][0][1], ['--root', 'D:\\Development\\x'])   # the Windows path as written
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        given, twin = [], self.d.twin
        self.d.twin = lambda info, *a, **k: given.append(k.get('sections')) or twin(info, *a, **k)
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'build': build})
        job, cmd = self.started[-1]
        names = [c.__name__ if callable(c) else 'runner' for c in cmd]
        self.assertIn('runtime-start host.py (emulator only)', names)
        self.assertIn('runtime-wait 20 s', names)
        self.assertLess(names.index('runtime-start host.py (emulator only)'), names.index('runtime-wait 20 s'))
        self.assertTrue(given and all(given), given)               # only parts, never the whole plan
        for sections in given:
            self.assertFalse([l for _, ls in sections for l in ls if l.startswith('runtime-')], sections)
        with self.assertRaisesRegex(daemon.Refused, 'emulator only'):
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'hardware'})

    @needs_runner
    def test_replug_usb_run_plan(self, unit='rytm'):
        """A replug-usb step splits the plan into parts. In the emulator: the same emulator goes on
        (no quit, no cold boot) and the next part reconnects; on the unit: the run waits for the
        person (listen_done), then for the port to answer a ping. Both name the step in the go
        request, the emulator's as not tested there."""
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        plan = self.replug_sample(unit)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'build': build})
        job, cmd = self.started[-1]
        self.assertEqual([c.__name__ for c in cmd], ['part 1 of the plan',
                                                     'USB replug 1 (emulator: not tested, same emulator)',
                                                     'part 2 of the plan'])
        e = self.d.emulators[(self.s.sid, unit)]
        self.assertNotIn('--power-off', e['cmd'])                # a replug needs no power-off build
        proc, boots, addr = e['proc'], e.get('boots'), e['address']
        rc, line = cmd[1](0, '')
        self.assertEqual(rc, 0, line)
        self.assertIn('not tested in the emulator', line)
        self.assertIn('reconnecting to the same emulator at %s' % addr, line)
        self.assertIs(e['proc'], proc)                            # not quit, not restarted
        self.assertIsNone(proc.poll())
        self.assertEqual((e.get('boots'), e['address']), (boots, addr))
        self.d.wait_for_os = lambda addr, tries=30: False         # an emulator that stopped answering
        rc, line = cmd[1](0, '')
        self.assertEqual(rc, 1)
        self.assertIn('the emulator did not answer', line)
        info = self.d.plan_info(plan)
        import testplan
        hw = self.d.plan_stages(self.s, info, job, 'hardware', info['steps'])
        self.assertTrue(isinstance(hw[0], list) and callable(hw[1]) and isinstance(hw[2], list))
        self.assertEqual(hw[1].__name__, 'USB replug 1 (by hand, waits for the person)')
        part2 = testplan.parse(hw[2][-1])
        self.assertEqual([n for n, _ in part2[1]], ['kept, after the USB replug'])
        self.assertNotIn('replug-usb', ''.join(l for _, ls in part2[1] for l in ls))
        pinged = []
        self.d.ping_after_replug = lambda s, u, wait=None: (
            pinged.append((u, os.path.exists(job.listen_file))) or (True, 'after 3 s, try 2'))
        res = []
        t = threading.Thread(target=lambda: res.append(hw[1](0, '')))
        t.start()
        for _ in range(50):
            if os.path.exists(job.listen_file):
                break
            time.sleep(0.1)
        flag = daemon.read_json(job.listen_file, {})
        self.assertTrue(flag['replug_usb'])
        self.assertFalse(flag.get('power_cycle'))
        self.assertIn("replug the %s's USB cable by hand" % unit, flag['what'])
        self.assertIn('not a power cycle', flag['what'])
        time.sleep(0.3)
        self.assertEqual(pinged, [])                              # no ping before the person's word
        os.remove(job.listen_file)                                # listen_done
        t.join(5)
        self.assertEqual(res[0][0], 0, res)
        self.assertIn('answered a ping again (after 3 s, try 2)', res[0][1])
        self.assertEqual(pinged, [(unit, False)])
        self.d.ping_after_replug = lambda s, u, wait=None: (False, '45 tries, last: no port')
        res = []
        t = threading.Thread(target=lambda: res.append(hw[1](0, '')))
        t.start()
        for _ in range(50):
            if os.path.exists(job.listen_file):
                break
            time.sleep(0.1)
        os.remove(job.listen_file)
        t.join(5)
        self.assertEqual(res[0][0], 1)
        self.assertIn('did not answer a ping within %d s' % daemon.REPLUG_WAIT, res[0][1])
        self.fake_pass(info)
        _, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('USB REPLUG BY HAND, not a power cycle', body)
        self.assertIn('not tested in the emulator', body)
        self.assertIn('NOT TESTED IN THE EMULATOR: [kept] replug-usb', body)
        self.assertNotIn('POWER CYCLE BY HAND', body)

    @needs_runner
    def test_replug_and_power_cycle_pass_is_recorded(self, unit='rytm'):
        """An emulator pass of a plan with a USB replug and a power cycle: one verdict per part,
        the pass recorded with both counts, and the replug named as not tested in the emulator."""
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        self.d.saved_projects = lambda addr, folder: {}
        plan = os.path.join(TMP, 'replug-and-cycle.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(self.replug_sample(unit)).replace('refs = refs/menus', 'refs = %s' % os.path.join(
                PLANS, 'refs', 'menus')) + 'power-cycle\nping\n')
        info = self.d.plan_info(plan)
        self.assertEqual((info['replugs'], info['power_cycles']), (['[kept] replug-usb'], ['[kept] power-cycle']))
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator',
                                   'build': os.path.join(TMP, 'os', 'test-build.syx')})
        job, cmd = self.started[-1]
        self.assertEqual([c.__name__ for c in cmd], [
            'part 1 of the plan', 'USB replug 1 (emulator: not tested, same emulator)', 'part 2 of the plan',
            'power cycle 1 (emulator: power-off save, cold boot)', 'part 3 of the plan'])
        out = ''
        for n in range(3):
            d = os.path.join(TMP, 'replug-cycle-run-%d' % n)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            out += 'replug usb on the emulator: PASS (4 steps, 1 s) - %s\n' % d
        self.done(job, 0, out)
        self.assertEqual(job.state, 'pass', job.lines)
        self.assertIn('recorded as the emulator pass for this plan', job.lines)
        self.assertTrue(any(l.startswith('not tested here (skipped in the emulator): [kept] replug-usb (')
                            and 'not tested in the emulator' in l for l in job.lines), job.lines)
        ep = self.d.find_pass(info['key'])
        self.assertEqual((ep['power_cycles'], ep['replugs'], len(ep['run_dirs'])), (1, 1, 3))

    @needs_runner
    def test_tap_noreply_plans(self):
        """A plan whose key stops the firmware: tap-noreply, try readouts after it, then a USB
        replug and the machine assertion that the unit answers again."""
        text = read(self.replug_sample('rytm')).replace('refs = refs/menus', 'refs = %s' % os.path.join(
            PLANS, 'refs', 'menus'))
        crash = text.replace('replug-usb\n', 'tap-noreply YES\nwait 4\ntry shot crash.png\ntry ping\n'
                             'try dump 0x4565fca8 348 k1.bin\nreplug-usb\n')
        path = os.path.join(TMP, 'noreply.txt')
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(crash)
        info = self.d.plan_info(path)
        self.assertEqual(info['replugs'], ['[kept] replug-usb'])
        self.assertTrue(any('tap-noreply YES: a key expected to stop the firmware' in f for f in info['check']['flags']),
                        info['check'])
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(crash.replace('try ping\n', 'ping\n'))
        self.assertEqual(info['check']['errors'], [])
        errors = self.d.plan_info(path)['check']['errors']        # the plan checker's errors refuse the go
        self.assertTrue(any('[kept] ping after tap-noreply in [kept]' in e for e in errors), errors)
        with open(path, 'w', encoding='utf-8') as fh:     # nothing ends the dead stretch before the readback
            fh.write(crash.replace('replug-usb\n', ''))
        errors = self.d.plan_info(path)['check']['errors']
        self.assertTrue(any('tap NO after tap-noreply' in e for e in errors), errors)

    def test_ping_after_replug(self):
        """The ping after a replug: a new runner process each try (under the claim) until one
        answers, or the wait is over."""
        count = os.path.join(TMP, 'replug-pings')
        if os.path.exists(count):
            os.remove(count)
        fake = os.path.join(TMP, 'fake-elklock-ping.py')
        with open(fake, 'w', encoding='utf-8') as fh:
            fh.write('import os, sys\n'
                     'p = %r\n'
                     'n = (int(open(p).read()) if os.path.exists(p) else 0) + 1\n'
                     'open(p, "w").write(str(n))\n'
                     'assert sys.argv[1:3] == ["run", "rytm"] and sys.argv[-2:] == ["do", "ping"], sys.argv\n'
                     'print("ping: product 0x10" if n >= int(os.environ.get("FAKE_PINGS", "3")) else "no port named X")\n'
                     'sys.exit(0 if n >= int(os.environ.get("FAKE_PINGS", "3")) else 1)\n' % count)
        saved = daemon.ELKLOCK
        daemon.ELKLOCK = fake
        self.addCleanup(setattr, daemon, 'ELKLOCK', saved)
        ok, said = self.d.ping_after_replug(self.s, 'rytm', wait=30)
        self.assertTrue(ok, said)
        self.assertIn('try 3', said)
        os.remove(count)
        os.environ['FAKE_PINGS'] = '99'
        self.addCleanup(lambda: os.environ.pop('FAKE_PINGS', None))
        ok, said = self.d.ping_after_replug(self.s, 'rytm', wait=0)
        self.assertFalse(ok)
        self.assertEqual(said, '1 tries, last: no port named X')

    @needs_runner
    def test_batch_snapshot(self):
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP              # configured: the runs are stand-ins
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        plain = os.path.join(PLANS, 'menus.txt')
        with self.assertRaisesRegex(daemon.Refused, 'snapshot is for plan batches'):
            self.d.t_batch(self.s, {'unit': 'rytm', 'image': build, 'build': build, 'snapshot': True,
                                    'variants': [{}]})
        with self.assertRaisesRegex(daemon.Refused, 'variant A: snapshot needs a hardware plan with snapshot-after'):
            self.d.t_batch(self.s, {'plan': plain, 'build': build, 'snapshot': True, 'variants': [{}]})
        plan = os.path.join(TMP, 'snap-batch.txt')
        text = read(plain)
        first = re.search(r'^\[(.+)\]$', text, re.M).group(1)
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('format = 1', 'format = 1\nsnapshot-after = %s\nrefs = %s'
                                  % (first, os.path.join(PLANS, 'refs')), 1))
        self.d.emu_has_snapshots = lambda unit: True
        prepared, got = [], []

        def snap(s, unit, v, minutes, folder):
            prepared.append(v['name'])
            v['store'] = os.path.join(TMP, 'stored-%s.snap' % v['name'])
        self.d.batch_snapshot = snap
        self.d.batch_run = lambda s, unit, flash, minutes, folder, n, v: (
            got.append(v.get('store')), dict(outcome='pass', line='ok'))[1]
        out = self.d.t_batch(self.s, {'plan': plan, 'build': build, 'snapshot': True, 'runs': 2,
                                      'variants': [{'name': 'one'}, {'name': 'two'}]})
        self.assertIn("each variant's setup snapshot first", out[0])
        res = self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        self.assertIn('resumed from setup snapshots', res[1])
        self.assertEqual(sorted(prepared), ['one', 'two'])           # each variant's setup once
        self.assertEqual(sorted(got), sorted([os.path.join(TMP, 'stored-%s.snap' % n) for n in
                                              ('one', 'one', 'two', 'two')]))
        info = self.d.plan_info(plan)                                # a resumed run: only the rest
        work = tempfile.mkdtemp(dir=TMP)
        import testplan
        rest = testplan.parse(self.d.batch_plan(info, work, 'batch run 1', sections=info['steps'][1:]))
        self.assertEqual(rest[1], info['steps'][1:])
        self.assertEqual(rest[0]['out'], work)

    def test_snapshots_are_pruned(self):
        folder = os.path.join(daemon.STATE, 'snapshots')
        os.makedirs(folder, exist_ok=True)
        now = time.time()

        def snap(name, age_days):
            p = os.path.join(folder, name + '.snap')
            for q in (p, p + '.json'):
                with open(q, 'w') as fh:
                    fh.write('x')
                os.utime(q, (now - age_days * 86400,) * 2)
            return p
        old = snap('old', daemon.SNAPSHOT_DAYS + 1)
        recent = [snap('r%02d' % i, i / 100) for i in range(daemon.SNAPSHOT_MAX + 2)]
        self.d.prune_snapshots(keep=recent[-1])
        left = sorted(f for f in os.listdir(folder) if f.endswith('.snap'))
        self.assertNotIn('old.snap', left)                                  # unused too long
        self.assertIn(os.path.basename(recent[-1]), left)                   # the one in use stays
        self.assertEqual(len(left), daemon.SNAPSHOT_MAX)                    # the least recent go
        self.assertNotIn(os.path.basename(recent[-2]), left)
        self.assertFalse(os.path.exists(old + '.json'))

    def test_old_emulator_copies_are_pruned(self):
        ev = daemon.UNITS['rytm']['evidence']
        now = time.time()
        old, new = now - (daemon.EMU_COPY_DAYS + 1) * 86400, now - 3600

        def put(folder, name, when):
            os.makedirs(folder, exist_ok=True)
            p = os.path.join(folder, name)
            with open(p, 'wb') as fh:
                fh.write(b'x' * 10)
            os.utime(p, (when, when))
            return p
        failed = os.path.join(ev, 'mcp-20261101-aaaaaaaa', 'gate-r-000001', 'r03')
        start = os.path.join(ev, 'mcp-20261101-aaaaaaaa', 'gate-r-000001', 'start-dirty-0123abcd')
        fresh = os.path.join(ev, 'mcp-20261108-bbbbbbbb', 'batch-r-000002', 'r01')
        other = os.path.join(ev, 'kept-by-hand', 'r01')
        gone = [put(failed, f, old) for f in ('card.img', 'flash.img', 'start.snap')] + [put(start, 'card.img', old)]
        stay = [put(failed, f, old) for f in ('run.log', 'emulator.log', 'after.png', 'take.wav')]
        stay += [put(fresh, 'card.img', new), put(other, 'card.img', old)]
        emus = os.path.join(daemon.STATE, 'emulators')
        idle = put(os.path.join(emus, 'rytm-idle0000'), 'card.img', old)
        busy = put(os.path.join(emus, 'rytm-%s' % self.s.sid[:8]), 'card.img', old)
        proc = type('P', (), {'poll': lambda self: None})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid)
        try:
            self.assertEqual(self.d.prune_emu_copies(), 50)
            self.assertEqual(self.d.prune_emu_copies(), 0)                  # nothing more to take
        finally:
            self.d.emulators.clear()
        for p in gone + [idle]:
            self.assertFalse(os.path.exists(p), p)
        for p in stay + [busy]:
            self.assertTrue(os.path.exists(p), p)

    def test_idle_emulator_folders_go(self):
        emus, now = tempfile.mkdtemp(dir=TMP), time.time()        # no other test's emulator folders
        self.addCleanup(setattr, daemon, 'EMUS', daemon.EMUS)
        daemon.EMUS = emus

        def folder(name, age_s, *files):
            d = os.path.join(emus, name)
            os.makedirs(d, exist_ok=True)
            for f in files:
                with open(os.path.join(d, f), 'wb') as fh:
                    fh.write(b'x' * 10)
                os.utime(os.path.join(d, f), (now - age_s,) * 2)
            return d
        ended = daemon.Session('e' * 36, 99999999, '')            # its client has exited
        alive = daemon.Session('f' * 36, os.getpid(), '')
        self.d.sessions.update({ended.sid: ended, alive.sid: alive})
        gone = folder('rytm-' + 'e' * 8, 60, 'card.img', 'card.img.bak', 'emulator.log')
        live = folder('a4-' + 'f' * 8, 60, 'card.img', 'flash.img', 'emulator.log')
        # sessions not seen since the daemon started: the newest emulator_keep stay
        unseen = [folder('rytm-%08d' % i, 60 * (i + 2), 'card.img') for i in range(daemon.CFG['emulator_keep'] + 2)]
        try:
            self.assertEqual(self.d.prune_emu_copies(), 50)
        finally:
            for sid in (ended.sid, alive.sid):
                self.d.sessions.pop(sid, None)
        self.assertFalse(os.path.exists(gone))
        self.assertTrue(os.path.isfile(os.path.join(live, 'flash.img')))    # it may restart from its flash
        self.assertTrue(all(os.path.isdir(d) for d in unseen[:daemon.CFG['emulator_keep']]))
        self.assertFalse(any(os.path.exists(d) for d in unseen[daemon.CFG['emulator_keep']:]))

    def test_a_saved_start_leaves_no_emulator_copies(self):
        folder = tempfile.mkdtemp(dir=TMP)
        saved = self.d.batch_emulator, self.d.start_steps, self.d.start_key, self.d.end_emulator
        store = os.path.join(daemon.STATE, 'snapshots', 'start-dirty-%s.snap' % ('f' * 32))
        for q in (store, store + '.json'):
            if os.path.exists(q):
                os.remove(q)

        def emulator(unit, build, work, minutes, snapshot=None, **kw):
            for f in ('card.img', 'flash.img'):
                with open(os.path.join(work, f), 'wb') as fh:
                    fh.write(b'x')

            class Stdin:
                def write(self, data):
                    with open(snapshot, 'wb') as fh:
                        fh.write(b'snap')
                    with open(os.path.join(work, 'emulator.log'), 'w') as fh:
                        fh.write('saved %s\n' % snapshot)

                def flush(self):
                    pass
            return type('P', (), {'stdin': Stdin()})(), 'tcp:x', None, None
        self.d.batch_emulator = emulator
        self.d.start_steps = lambda s, unit, v, addr, work, minutes: open(os.path.join(work, 'start.log'), 'w').close()
        self.d.start_key = lambda unit, build, chain: 'f' * 64
        self.d.end_emulator = lambda proc: None
        try:
            v = dict(start='dirty', home='dirty', start_chain=[('dirty', 'dirty.txt', [])], build='b.syx', start_plan='p.txt')
            self.assertIsNone(self.d.batch_start(self.s, 'rytm', v, 5, folder))
        finally:
            self.d.batch_emulator, self.d.start_steps, self.d.start_key, self.d.end_emulator = saved
        work = os.path.join(folder, 'start-dirty-ffffffff')
        self.assertTrue(os.path.isfile(store))                              # the store keeps the snapshot
        self.assertEqual(sorted(os.listdir(work)), ['emulator.log', 'start.log'])

    def test_digitone_emulator_steps_need_no_claim(self):
        proc = type('P', (), {'poll': lambda self: None, 'pid': 98})()
        ran = []
        saved = daemon.DIGIHEALTH, daemon.subprocess.run
        daemon.DIGIHEALTH = TMP
        daemon.subprocess.run = lambda cmd, **kw: (ran.append(cmd), subprocess.CompletedProcess(cmd, 0, '  hi\n', ''))[1]
        try:
            with self.assertRaisesRegex(daemon.Refused, 'no digitone emulator'):
                self.d.t_steps(self.s, {'unit': 'digitone', 'target': 'emulator', 'steps': 'say hi'})
            self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                              address='tcp:127.0.0.1:7401')
            out =self.d.t_steps(self.s, {'unit': 'digitone', 'target': 'emulator', 'steps': 'say hi'})
        finally:
            daemon.DIGIHEALTH, daemon.subprocess.run = saved
        self.assertEqual(out[0], 'ok: 1 step(s) done\n  hi')
        self.assertEqual(ran[0][2:5], ['--port', 'tcp:127.0.0.1:7401', 'do'])
        self.assertNotIn(daemon.ELKLOCK, ran[0])

    def test_digitone_emulator_audio(self):
        import socket, struct as st, threading
        srv = socket.socket()
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)

        def serve():
            c, _ = srv.accept()
            frame = st.pack('>12i', *([1 << 30, -(1 << 29)] + [0] * 10))
            try:
                c.sendall(frame * 48000)
            finally:
                c.close()
        threading.Thread(target=serve, daemon=True).start()
        proc = type('P', (), {'poll': lambda self: None, 'pid': 98})()
        with self.assertRaisesRegex(daemon.Refused, 'no digitone emulator'):
            self.d.t_audio_record(self.s, {'unit': 'digitone', 'target': 'emulator', 'seconds': 1})
        self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                          address='tcp:127.0.0.1:7401', ob_audio=None)
        with self.assertRaisesRegex(daemon.Refused, 'gives no audio'):
            self.d.t_audio_record(self.s, {'unit': 'digitone', 'target': 'emulator', 'seconds': 1})
        self.d.emulators[(self.s.sid, 'digitone')]['ob_audio'] = srv.getsockname()[1]
        out = self.d.t_audio_record(self.s, {'unit': 'digitone', 'target': 'emulator', 'seconds': 0.5,
                                             'name': 'emu'})
        srv.close()
        self.assertTrue(out[0].startswith('ok: ') and out[0].endswith('(0.50 s, 12 channels)'), out)
        self.assertEqual(out[1], 'peaks: Main L 0.500, Main R 0.250')
        wav = out[0][4:].split(' (')[0]
        with open(wav, 'rb') as fh:
            head = fh.read(44)
        self.assertEqual(st.unpack('<HHI', head[20:28]), (3, 12, 48000))
        self.assertEqual(st.unpack('<I', head[40:44])[0], 24000 * 48)

    @needs_runner
    def test_digitone_plans(self):
        plan = os.path.join(TMP, 'dn-plan.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('unit = digitone\n[home]\nexpect-screen home 2\n')
        saved = daemon.DIGIHEALTH
        try:
            daemon.DIGIHEALTH = None
            with self.assertRaisesRegex(daemon.Refused, 'tools.digihealth'):
                self.d.plan_info(plan)
            daemon.DIGIHEALTH = TMP
            self.assertEqual(self.d.plan_info(plan)['unit'], 'digitone')
            with open(plan, 'a', encoding='utf-8') as fh:
                fh.write('[save]\nsave-kit SAVE\n')
            with self.assertRaisesRegex(daemon.Refused, 'cannot save-kit'):
                self.d.plan_info(plan)
        finally:
            daemon.DIGIHEALTH = saved

    @needs_runner
    def test_data_writes_go_through_the_runner(self):
        proc = type('P', (), {'poll': lambda self: None, 'pid': 98})()
        ran = []
        saved = daemon.DIGIHEALTH, daemon.subprocess.run
        daemon.DIGIHEALTH = TMP
        self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                          address='tcp:127.0.0.1:7401')
        results = iter([subprocess.CompletedProcess([], 2, '\nrefused (write policy): slot 5 is not a test slot\n', ''),
                        subprocess.CompletedProcess([], 0, '  100.0 %\nwrote 232 bytes to /soundbanks/H/128, named '
                                                           "'~T SND'\n", '')])
        daemon.subprocess.run = lambda cmd, **kw: (ran.append(cmd), next(results))[1]
        obj = os.path.join(self.s.folder('digitone'), 'snd.bin')
        with open(obj, 'wb') as fh:
            fh.write(b'x')
        try:
            with self.assertRaisesRegex(daemon.Refused, 'to is for roundtrip'):
                self.d.t_data(self.s, {'unit': 'digitone', 'target': 'emulator', 'op': 'put', 'path': '/x', 'to': '/y'})
            out = self.d.t_data(self.s, {'unit': 'digitone', 'target': 'emulator', 'op': 'put',
                                         'path': '/projects/5', 'file': 'snd.bin', 'slot_name': '~T X'})
            self.assertEqual(out[0], 'refused: refused (write policy): slot 5 is not a test slot')
            out = self.d.t_data(self.s, {'unit': 'digitone', 'target': 'emulator', 'op': 'put',
                                         'path': '/soundbanks/H/128', 'file': 'snd.bin', 'slot_name': '~T SND'})
        finally:
            daemon.DIGIHEALTH, daemon.subprocess.run = saved
        self.assertEqual(out[0], "ok: wrote 232 bytes to /soundbanks/H/128, named '~T SND'")
        self.assertEqual(ran[1][1], daemon.RUNNER)               # analogrun applies the write policy
        self.assertEqual(ran[1][2:], ['--port', 'tcp:127.0.0.1:7401', 'data', 'put', '/soundbanks/H/128',
                                      obj, '--name', '~T SND', '--yes'])

    def test_data_store_listing(self):
        proc = type('P', (), {'poll': lambda self: None, 'pid': 98})()
        ran = []
        saved = daemon.DIGIHEALTH, daemon.subprocess.run
        daemon.DIGIHEALTH = TMP
        daemon.subprocess.run = lambda cmd, **kw: (ran.append(cmd), subprocess.CompletedProcess(
            cmd, 0, '/projects\n/sounds\n', ''))[1]
        try:
            with self.assertRaisesRegex(daemon.Refused, 'op is one of'):
                self.d.t_data(self.s, {'unit': 'digitone', 'target': 'emulator', 'op': 'move', 'path': '/x'})
            with self.assertRaisesRegex(daemon.Refused, 'claim digitone first'):
                self.d.t_data(self.s, {'unit': 'digitone', 'target': 'hardware', 'op': 'ls', 'path': '/'})
            self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                              address='tcp:127.0.0.1:7401')
            out = self.d.t_data(self.s, {'unit': 'digitone', 'target': 'emulator', 'op': 'ls', 'path': '/'})
        finally:
            daemon.DIGIHEALTH, daemon.subprocess.run = saved
        self.assertEqual(out[:3], ['ok: 2 line(s) for /:', '  /projects', '  /sounds'])
        self.assertEqual(ran[0][2:7], ['--port', 'tcp:127.0.0.1:7401', 'data', 'ls', '/'])
        self.assertTrue(os.path.isfile(out[-1].split(': ', 1)[1]))

    def test_digitakt_reuses_the_digitone_path(self):
        img = self.saved['stock'][0]
        with self.assertRaisesRegex(daemon.Refused, r'unknown unit .*digitakt'):
            self.d.unit('digitakt2')
        self.assertIn('digitakt', daemon.emulated_units())
        self.assertEqual(daemon.chunk_args('digitakt'), ['--chunk-size', '4096'])
        self.assertEqual(daemon.chunk_args('digitone'), [])
        saved = daemon.DIGIEMU
        daemon.DIGIEMU = TMP
        try:
            with self.assertRaisesRegex(daemon.Refused, 'build is the OS .syx to boot'):
                self.d.t_emulator(self.s, {'action': 'start', 'unit': 'digitakt'})
        finally:
            daemon.DIGIEMU = saved
        saved = daemon.DIGIHEALTH
        daemon.DIGIHEALTH = TMP
        try:
            with self.assertRaisesRegex(daemon.Refused, 'no digitakt emulator'):
                self.d.t_steps(self.s, {'unit': 'digitakt', 'target': 'emulator', 'steps': 'say hi'})
        finally:
            daemon.DIGIHEALTH = saved
        with self.assertRaisesRegex(daemon.Refused, "step 'turn' is not allowed"):
            self.d.t_steps(self.s, {'unit': 'digitakt', 'target': 'hardware', 'steps': 'turn A 3'})
        with self.assertRaisesRegex(daemon.Refused, "step 'save-kit' is not allowed"):
            self.d.t_steps(self.s, {'unit': 'digitakt', 'target': 'hardware', 'steps': 'save-kit'})
        # without a running emulator or a build the flash gate is digiemu's emu.fwcheck
        with self.assertRaisesRegex(daemon.Refused, 'emulator check \\(digiemu\\)'):
            self.d.t_flash(self.s, {'unit': 'digitakt', 'image': img, 'target': 'emulator'})
        with self.assertRaisesRegex(daemon.Refused, 'no ASIO driver known for digitakt'):
            self.d.t_audio_record(self.s, {'unit': 'digitakt', 'seconds': 1})
        with self.assertRaisesRegex(daemon.Refused, 'no emulator audio for digitakt'):
            self.d.t_audio_record(self.s, {'unit': 'digitakt', 'seconds': 1, 'target': 'emulator'})
        with self.assertRaisesRegex(daemon.Refused, 'no Total Recall for digitakt' if daemon.WINDOWS
                                    else 'Overbridge Engine'):
            self.d.t_recall_take(self.s, {'unit': 'digitakt'})

    def test_digitakt_flashes_in_small_chunks(self):
        img = self.saved['stock'][0]
        ran = []
        saved = daemon.DIGIEMU, daemon.ELKFLASH, self.d.emu_ready, self.d.start
        daemon.DIGIEMU, daemon.ELKFLASH = TMP, TMP
        self.d.emu_ready = lambda s, unit, build: ('tcp:127.0.0.1:7402', [])
        self.d.start = lambda job, cmd, cwd, *a, **k: ran.append(cmd) or ['ok: started']
        self.d.emulators[(self.s.sid, 'digitakt')] = dict(proc=None, session=self.s.sid, build='b',
                                                           address='tcp:127.0.0.1:7402', firmware=None)
        try:
            self.d.t_flash(self.s, {'unit': 'digitakt', 'image': img, 'target': 'emulator', 'build': img})
        finally:
            daemon.DIGIEMU, daemon.ELKFLASH, self.d.emu_ready, self.d.start = saved
            self.d.emulators.pop((self.s.sid, 'digitakt'), None)
        flat = [x for c in ran for x in (c if isinstance(c, list) else [])]
        self.assertIn('--chunk-size', flat)
        self.assertEqual(flat[flat.index('--chunk-size') + 1], '4096')

    @needs_runner
    def test_digitakt_plans_do_not_flash(self):
        img = self.saved['stock'][0]
        plan = os.path.join(TMP, 'dt-flash-plan.txt')
        with open(plan, 'w') as fh:
            fh.write('unit = digitakt\nflash = %s\n\n[one]\nsay hi\n' % img)
        saved = daemon.DIGIHEALTH
        daemon.DIGIHEALTH = TMP
        try:
            with self.assertRaisesRegex(daemon.Refused, 'a digitakt plan cannot flash'):
                self.d.plan_info(plan)
        finally:
            daemon.DIGIHEALTH = saved

    def test_digirun_capture_and_ping_need_a_digirun_with_them(self):
        old, new = os.path.join(TMP, 'dh-old'), os.path.join(TMP, 'dh-new')
        for root, text in ((old, '    send FILE  ...\n'), (new, '    capture FILE S [any|none]  ...\n    ping   ...\n')):
            os.makedirs(os.path.join(root, 'tools'), exist_ok=True)
            with open(os.path.join(root, 'tools', 'digirun.py'), 'w') as fh:
                fh.write('"""digirun\n%s"""\n' % text)
        saved = daemon.DIGIHEALTH
        try:
            daemon.DIGIHEALTH = old
            self.assertTrue({'capture', 'ping', 'save-kit'} <= daemon.no_steps('digitone'))
            with self.assertRaisesRegex(daemon.Refused, "step 'ping' is not allowed"):
                self.d.t_steps(self.s, {'unit': 'digitone', 'target': 'hardware', 'steps': 'ping'})
            daemon.DIGIHEALTH = new
            self.assertEqual(daemon.no_steps('digitone') & {'capture', 'ping'}, set())
            self.assertIn('save-kit', daemon.no_steps('digitone'))
            with self.assertRaisesRegex(daemon.Refused, 'claim digitone first'):
                self.d.t_steps(self.s, {'unit': 'digitone', 'target': 'hardware', 'steps': 'ping; capture got.syx 1 none'})
        finally:
            daemon.DIGIHEALTH = saved

    def test_digiemu_setup_snapshots_follow_its_usbrun(self):
        root = os.path.join(TMP, 'digiemu-snaps')
        os.makedirs(os.path.join(root, 'tools'), exist_ok=True)
        saved = daemon.DIGIEMU
        daemon.DIGIEMU = root
        try:
            with open(os.path.join(root, 'tools', 'usbrun.py'), 'w') as fh:
                fh.write("ap.add_argument('--save-on-exit')\n")
            self.assertFalse(self.d.emu_has_snapshots('digitone'))
            with open(os.path.join(root, 'tools', 'usbrun.py'), 'w') as fh:
                fh.write("ap.add_argument('--stdin-commands', action='store_true')\n")
            self.assertTrue(self.d.emu_has_snapshots('digitakt'))
            info = dict(unit='digitone', setup=1, emulator=False, flash=None, refs=TMP,
                        steps=[('setup', ['say set up']), ('check', ['say check'])])
            snap = self.d.setup_snapshot(self.s, info, {'build': self.saved['stock'][0]})
            self.assertTrue(snap['digi'])
            self.assertFalse(snap['have'])               # known once digiemu has started
            self.assertEqual(snap['live'], snap['key'])  # digiemu stores it by key, in its own home
            self.assertTrue(snap['store'].endswith(snap['key'] + '.digi'))
            # the key changes with the setup steps and with digiemu's checkout
            other = dict(info, steps=[('setup', ['say other']), ('check', ['say check'])])
            self.assertNotEqual(snap['key'], self.d.snapshot_key(other, self.saved['stock'][0]))
            with open(os.path.join(root, '.git'), 'w') as fh:
                fh.write('gitdir: .gitdir\n')
            os.makedirs(os.path.join(root, '.gitdir'), exist_ok=True)
            with open(os.path.join(root, '.gitdir', 'HEAD'), 'w') as fh:
                fh.write('a' * 40 + '\n')
            self.assertNotEqual(snap['key'], self.d.snapshot_key(info, self.saved['stock'][0]))
            # a plan that flashes, or records references, runs from the settled boot
            self.assertIsNone(self.d.setup_snapshot(self.s, dict(info, flash='x.syx'),
                                                    {'build': self.saved['stock'][0]}))
            self.assertIsNone(self.d.setup_snapshot(self.s, info, {'build': self.saved['stock'][0],
                                                                   'record_refs': True}))
        finally:
            daemon.DIGIEMU = saved

    def test_git_head_of_a_checkout_and_a_worktree(self):
        repo = os.path.join(TMP, 'gh-repo')
        os.makedirs(os.path.join(repo, '.git', 'refs', 'heads'), exist_ok=True)
        with open(os.path.join(repo, '.git', 'HEAD'), 'w') as fh:
            fh.write('ref: refs/heads/main\n')
        with open(os.path.join(repo, '.git', 'refs', 'heads', 'main'), 'w') as fh:
            fh.write('1' * 40 + '\n')
        self.assertEqual(daemon.git_head(repo), '1' * 40)
        wt = os.path.join(TMP, 'gh-wt')
        os.makedirs(os.path.join(repo, '.git', 'worktrees', 'wt'), exist_ok=True)
        os.makedirs(wt, exist_ok=True)
        with open(os.path.join(wt, '.git'), 'w') as fh:
            fh.write('gitdir: %s\n' % os.path.join(repo, '.git', 'worktrees', 'wt'))
        with open(os.path.join(repo, '.git', 'worktrees', 'wt', 'HEAD'), 'w') as fh:
            fh.write('ref: refs/heads/side\n')
        with open(os.path.join(repo, '.git', 'worktrees', 'wt', 'commondir'), 'w') as fh:
            fh.write('../..\n')
        with open(os.path.join(repo, '.git', 'packed-refs'), 'w') as fh:
            fh.write('# pack-refs\n%s refs/heads/side\n' % ('2' * 40))
        self.assertEqual(daemon.git_head(wt), '2' * 40)
        self.assertIsNone(daemon.git_head(os.path.join(TMP, 'no-such-repo')))

    def test_save_snapshot_now_waits_for_the_emulator_log(self):
        log = os.path.join(TMP, 'save-now.log')

        class Proc:
            def __init__(self, line):
                self.line, self.stdin = line, self

            def write(self, data):
                assert data == b'save\n'
                with open(log, 'a') as fh:
                    fh.write(self.line + '\n')

            def flush(self):
                pass

            def poll(self):
                return None
        open(log, 'w').close()
        e = dict(proc=Proc('[elkbench] setup snapshot K1 stored'), log=log)
        self.assertTrue(daemon.save_snapshot_now(e, dict(digi=True, key='K1', live='K1')))
        open(log, 'w').close()
        e = dict(proc=Proc('[usbrun] save failed: disk full'), log=log)
        self.assertFalse(daemon.save_snapshot_now(e, dict(digi=True, key='K1', live='K1')))
        open(log, 'w').close()
        self.assertTrue(daemon.save_snapshot_now(Proc('saved /w/setup.snap'),
                                                 dict(live='/w/setup.snap', log=log)))

    def test_digiemu_usb_stores_and_prunes_setup_snapshots(self):
        import digiemu_usb
        store = os.path.join(TMP, 'dusb-store')
        work = os.path.join(TMP, 'dusb-work')
        os.makedirs(work, exist_ok=True)
        saved = os.path.join(work, 'setup.snap')
        for data in (b'machine', b'card'):
            with open(saved + ('' if data == b'machine' else '.card'), 'wb') as fh:
                fh.write(data)
        seen = []
        out = digiemu_usb.Watch(types.SimpleNamespace(write=lambda t: len(t), flush=lambda: None),
                                '[usbrun] saved %s' % saved, lambda: seen.append(1))
        out.write('[usbrun] 1.0 s emulated\n[usbrun] sav')
        self.assertEqual(seen, [])
        out.write('ed %s\n' % saved)
        self.assertEqual(seen, [1])
        digiemu_usb.publish(saved, store, 'K1', 't1')
        with open(os.path.join(store, 'K1', 'setup.snap.card'), 'rb') as fh:
            self.assertEqual(fh.read(), b'card')
        # a second session saving the same setup keeps the one stored first
        for name, data in (('setup.snap', b'other'), ('setup.snap.card', b'other card')):
            with open(os.path.join(work, name), 'wb') as fh:
                fh.write(data)
        digiemu_usb.publish(saved, store, 'K1', 't2')
        with open(os.path.join(store, 'K1', 'setup.snap'), 'rb') as fh:
            self.assertEqual(fh.read(), b'machine')
        self.assertEqual(sorted(os.listdir(store)), ['K1'])
        for n, key in enumerate(('K2', 'K3', 'K4')):
            os.makedirs(os.path.join(store, key))
            os.utime(os.path.join(store, key), (time.time() - 100 + n, time.time() - 100 + n))
        os.utime(os.path.join(store, 'K1'), (time.time() - 9 * 86400,) * 2)
        digiemu_usb.prune(store, 'K4', keep=2, days=7)   # K4 in use; K1 too old; K3 the newest other
        self.assertEqual(sorted(os.listdir(store)), ['K3', 'K4'])

    def test_digiemu_paths_in_wsl(self):
        saved = daemon.DIGIEMU, daemon.DIGIEMU_PY
        daemon.DIGIEMU, daemon.DIGIEMU_PY = TMP, ['wsl', '~/py']
        try:
            cmd = self.d.digiemu_cmd([daemon.Path(r'D:\x\y.syx'), '7400'])
        finally:
            daemon.DIGIEMU, daemon.DIGIEMU_PY = saved
        self.assertEqual(cmd[:4], ['wsl', '-e', 'bash', '-lc'])
        self.assertTrue(cmd[4].endswith('~/py /mnt/d/x/y.syx 7400'), cmd[4])

    def test_release_empties_test_slots(self, unit='rytm'):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', unit, '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        saved, calls = daemon.UNITS[unit].get('clear_at_release'), []
        daemon.UNITS[unit]['clear_at_release'] = [121, 122]
        try:
            self.d.empty_test_slots = lambda s, u: (calls.append(u), (False, ['slot 122 still holds a project']))[1]
            with self.assertRaisesRegex(daemon.Refused, 'test slots are not empty, so the claim is kept'):
                self.d.t_release(self.s, {'unit': unit, 'note': 'menus closed'})
            self.assertTrue(daemon.elklock.mine(daemon.elklock.holder(unit), session=self.s.sid))
            out = self.d.t_release(self.s, {'unit': unit, 'note': 'cable out', 'accept_slots_left': True})
            self.assertTrue(out[0].startswith('ok: released'), out)
            handoff = json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], unit + '.handoff.json')))
            self.assertIn('test slots 121-122 NOT EMPTY: slot 122 still holds a project', handoff['note'])
            subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', unit, '--for', 'elkbench test'],
                           env=self.s.env(), capture_output=True)
            self.d.empty_test_slots = lambda s, u: (True, ['slot 121 backed up (x) and cleared',
                                                           'test slots 121-122 empty (data ls)'])
            out = self.d.t_release(self.s, {'unit': unit, 'note': 'menus closed'})
            self.assertIn('%s: slot 121 backed up (x) and cleared' % unit, out)
            handoff = json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], unit + '.handoff.json')))
            self.assertIn('test slots 121-122 empty (data ls)', handoff['note'])
        finally:
            del self.d.empty_test_slots
            daemon.UNITS[unit]['clear_at_release'] = saved or []
        self.assertEqual(calls, [unit, unit])

    def test_release_empties_digitone_test_slots(self):
        """On the Digitone, release lists with digirun and erases with analogrun's data clear
        (which asks the write policy), as the data tool does there."""
        ran = []
        saved = daemon.DIGIHEALTH, daemon.subprocess.run, daemon.UNITS['digitone'].get('clear_at_release')
        daemon.DIGIHEALTH = TMP
        daemon.UNITS['digitone']['clear_at_release'] = list(range(121, 129))
        self.d.check_connected = lambda unit, target: None
        # the Digitone lists only full slots: an empty one has no row at all
        full = ('PRESETS                  id    1   4194304 B  ops 0x0012  +metadata\n'
                '~T SETUP                 id  121   4194304 B  ops 0x007e  +metadata\n'
                '~T SETUP                 id  123   4194304 B  ops 0x007e  +metadata\n')
        empty = 'PRESETS                  id    1   4194304 B  ops 0x0012  +metadata\n'
        results = iter([subprocess.CompletedProcess([], 0, full, ''),
                        subprocess.CompletedProcess([], 0, 'cleared /projects/121\n', ''),
                        subprocess.CompletedProcess([], 0, 'cleared /projects/123\n', ''),
                        subprocess.CompletedProcess([], 0, empty, '')])
        daemon.subprocess.run = lambda cmd, **kw: (ran.append(cmd), next(results))[1]
        try:
            self.assertTrue(daemon.clears_at_release('digitone'))
            ok, lines = self.d.empty_test_slots(self.s, 'digitone')
        finally:
            daemon.DIGIHEALTH, daemon.subprocess.run = saved[:2]
            daemon.UNITS['digitone']['clear_at_release'] = saved[2] or []
            del self.d.check_connected
        self.assertTrue(ok, lines)
        self.assertEqual(lines[-1], 'test slots 121-128 empty (data ls)')
        digirun = os.path.join(TMP, 'tools', 'digirun.py')
        self.assertEqual([c[6] for c in ran], [digirun, daemon.RUNNER, daemon.RUNNER, digirun])
        self.assertEqual([c[10:12] for c in ran], [['ls', '/projects'], ['clear', '/projects/121'],
                                                 ['clear', '/projects/123'], ['ls', '/projects']])
        self.assertEqual(ran[1][-1], '--yes')
        self.assertFalse(daemon.clears_at_release('digitone'))   # unset again

    def test_clear_at_release_setting(self):
        self.assertEqual(daemon.slot_numbers('121-124, 127'), [121, 122, 123, 124, 127])
        self.assertEqual(daemon.slot_numbers([128, 121]), [121, 128])
        self.assertEqual(daemon.slot_numbers(None), [])
        with self.assertRaises(SystemExit):
            daemon.slot_numbers('121-x')
        self.assertEqual(daemon.slot_text([121, 122, 123, 124, 125, 126, 127, 128, 130]), '121-128, 130')
        ls = ('~T SETUP              id 121  54549 B\n'
              '                      id 122  0 B (no valid data)\n'
              'MY SONG               id 3  51200 B\n')
        self.assertEqual(daemon.occupied_slots(ls), {121, 3})

    def test_drive_items_rules(self):
        saved = daemon.SAMPLEGATE
        daemon.SAMPLEGATE = os.path.join(TMP, 'samplegate.py')
        try:
            self.assertEqual(daemon.drive_items({'drive_items': [{'unit': 'rytm', 'path': '/~T DL/'},
                                                                 {'unit': 'rytm', 'path': '/~T DL'}]}),
                             {'rytm': ['/~T DL']})
            for bad in ('/~T DL/~T BD', '/MY SAMPLES', '~T DL', '/~T dl', '/~T WAY TOO LONG X'):
                with self.assertRaisesRegex(daemon.Refused, r'not a \+Drive root item'):
                    daemon.drive_items({'drive_items': [{'unit': 'rytm', 'path': bad}]})
            with self.assertRaisesRegex(daemon.Refused, r'no \+Drive sample tool'):
                daemon.drive_items({'drive_items': [{'unit': 'a4', 'path': '/~T DL'}]})
            daemon.SAMPLEGATE = None
            with self.assertRaisesRegex(daemon.Refused, 'tools.samplegate is not set'):
                daemon.drive_items({'drive_items': [{'unit': 'rytm', 'path': '/~T DL'}]})
        finally:
            daemon.SAMPLEGATE = saved
        self.assertEqual(daemon.drive_rows('write policy: ok\nD ~T DL 0\nF ~T BD 1234\nD Drums 0\n'),
                         [('~T DL', True), ('~T BD', False), ('Drums', True)])

    def test_release_removes_drive_items(self):
        """Release removes the +Drive items the session's go named, with all they hold (files
        first, then the folder), lists the root, and names other ~T items without touching them."""
        tree = {'/': [('D', '~T DL'), ('D', '~T OLD'), ('D', 'Factory')],
                '/~T DL': [('F', '~T BD'), ('D', '~T SUB')], '/~T DL/~T SUB': [('F', '~T SD')]}
        ran = []

        def fake(cmd, **kw):
            op, path = cmd[-2], cmd[-1]
            ran.append((op, path))
            if op == 'ls':
                return subprocess.CompletedProcess(cmd, 0, ''.join('%s %s 0\n' % r for r in tree.get(path, [])), '')
            parent, name = path.rsplit('/', 1)
            parent = parent or '/'
            tree[parent] = [r for r in tree[parent] if r[1] != name]
            return subprocess.CompletedProcess(cmd, 0, 'DELETED %s\n' % path, '')
        saved = daemon.SAMPLEGATE, daemon.subprocess.run
        daemon.SAMPLEGATE = os.path.join(TMP, 'samplegate.py')
        with open(daemon.SAMPLEGATE, 'w') as fh:
            fh.write('# stand-in\n')
        self.d.check_connected = lambda unit, target: None
        self.d.approvals['ap-test'] = dict(session=self.s.sid, items=[], created=time.time(),
                                           expires=time.time() + 60, text='', drive={'rytm': ['/~T DL']})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        real_run = daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (fake(cmd, **kw) if daemon.SAMPLEGATE in cmd
                                                   else real_run(cmd, **kw))
        try:
            out = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'menus closed'})
        finally:
            daemon.SAMPLEGATE, daemon.subprocess.run = saved
            del self.d.check_connected
        self.assertTrue(out[0].startswith('ok: released'), out)
        self.assertEqual(ran, [('ls', '/'), ('ls', '/~T DL'), ('rm', '/~T DL/~T BD'), ('ls', '/~T DL/~T SUB'),
                               ('rm', '/~T DL/~T SUB/~T SD'), ('rmdir', '/~T DL/~T SUB'), ('rmdir', '/~T DL'),
                               ('ls', '/')])
        self.assertIn('rytm: other ~T items on the +Drive root, not this session\'s, kept: /~T OLD', out)
        handoff = json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], 'rytm.handoff.json')))
        self.assertIn('+Drive /~T DL removed (ls)', handoff['note'])
        self.assertEqual(self.d.drive_to_remove(self.s, 'rytm'), [])     # done: the next release skips it

    def test_release_keeps_claim_when_drive_items_left(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.d.approvals['ap-test'] = dict(session=self.s.sid, items=[], created=time.time(),
                                           expires=time.time() + 60, text='', drive={'rytm': ['/~T DL']})
        self.d.remove_drive_items = lambda s, u, paths: (False, ['/~T DL/~T BD not removed (exit 2)',
                                                                 'still on the +Drive: /~T DL'])
        try:
            with self.assertRaisesRegex(daemon.Refused, 'not all removed, so the claim is kept'):
                self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
            self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))
            out = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'cable out', 'accept_drive_left': True})
        finally:
            del self.d.remove_drive_items
        self.assertTrue(out[0].startswith('ok: released'), out)
        handoff = json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], 'rytm.handoff.json')))
        self.assertIn('+Drive /~T DL NOT ALL REMOVED', handoff['note'])

    def test_mods_items_rules(self):
        saved = daemon.MODSGATE
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        try:
            self.assertEqual(daemon.drive_items({'drive_items': [
                {'unit': 'rytm', 'path': '/mods/~T NAV/'}, {'unit': 'rytm', 'path': '/mods/~T NAV'},
                {'unit': 'rytm', 'path': '/mods/~T NAV/~T A/~T B'},
                {'unit': 'rytm', 'path': '/mods/~T NAV/~T x-0.1.elemod'}]}),
                {'rytm': ['/mods/~T NAV', '/mods/~T NAV/~T A/~T B', '/mods/~T NAV/~T x-0.1.elemod']})
            for bad in ('/mods', '/mods/~T NAV/~T A/~T B/~T C', '/mods/DRUMS', '/mods/~T NAV/FX',
                        '/mods/~T nav', '/mods/~T NAV/..', '/mods/..', '/mods/~T x-0.1.elemod',
                        '/mods/x-0.1.elemod', '/mods/~T NAV/x-0.1.elemod', '/mods/active',
                        '/mods//~T NAV', '/mods/~T WAY TOO LONG X', '/mods/~T NAV/~T ..elemod',
                        '/mods/~T NAV/~T x..elemod', '/mods/~T NAV/~T .x.elemod', '/mods/~T NAV/.build',
                        '/mods/~T NAV/.armed', '/mods/~T NAV/~T A/active', '/mods/~T .', '/mods/~T NAV/..'):
                with self.assertRaisesRegex(daemon.Refused, 'not a /mods test item|modsgate'):
                    daemon.drive_items({'drive_items': [{'unit': 'rytm', 'path': bad}]})
            self.assertEqual(daemon.drive_items({'drive_items': [{'unit': 'a4', 'path': '/mods/~T DL/'}]}),
                             {'a4': ['/mods/~T DL']})
            with self.assertRaisesRegex(daemon.Refused, 'no \\+Drive sample tool'):
                daemon.drive_items({'drive_items': [{'unit': 'a4', 'path': '/~T DL'}]})
            with self.assertRaisesRegex(daemon.Refused, 'not a /mods test item'):
                daemon.drive_items({'drive_items': [{'unit': 'a4', 'path': '/mods/DRUMS'}]})
            with self.assertRaisesRegex(daemon.Refused, 'no Drive Loader /mods'):
                daemon.drive_items({'drive_items': [{'unit': 'digitone', 'path': '/mods/~T DL'}]})
            daemon.MODSGATE = None
            with self.assertRaisesRegex(daemon.Refused, 'tools.modsgate is not set'):
                daemon.drive_items({'drive_items': [{'unit': 'rytm', 'path': '/mods/~T NAV'}]})
        finally:
            daemon.MODSGATE = saved
        self.assertEqual(daemon.mods_rows('~T NAV/ 0\ndrive-hello-0.1.elemod 1734\nactive 30\n'),
                         [('~T NAV', True), ('drive-hello-0.1.elemod', False), ('active', False)])

    def test_release_removes_mods_items(self):
        """Release removes the /mods items the session's go named, deepest first and only ~T items,
        keeps a folder that holds a non-~T item, and lists /mods."""
        tree = {'': [('~T NAV', True), ('~T KEEP', True), ('drive-hello-0.1.elemod', False)],
                '~T NAV': [('~T a-0.1.elemod', False), ('~T A', True), ('~T EMPTY', True)],
                '~T NAV/~T A': [('~T b-0.1.elemod', False), ('~T B', True)],
                '~T NAV/~T A/~T B': [('~T c-0.1.elemod', False)], '~T NAV/~T EMPTY': [],
                '~T KEEP': [('owner-0.1.elemod', False)]}
        ran = []

        def fake(cmd, **kw):
            args = cmd[cmd.index(daemon.MODSGATE) + 3:]
            ran.append(tuple(args))
            if args[0] == 'ls':
                rel = args[1] if len(args) > 1 else ''
                rows = tree.get(rel, [])
                return subprocess.CompletedProcess(cmd, 0, ''.join('%s%s 0\n' % (n, '/' if d else '')
                                                                   for n, d in rows), '')
            rel = args[1]
            parent, name = rel.rsplit('/', 1) if '/' in rel else ('', rel)
            tree[parent] = [r for r in tree[parent] if r[0] != name]
            return subprocess.CompletedProcess(cmd, 0, 'DELETED /mods/%s\n' % rel, '')
        saved = daemon.MODSGATE, daemon.subprocess.run
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        with open(daemon.MODSGATE, 'w') as fh:
            fh.write('# stand-in\n')
        self.d.check_connected = lambda unit, target: None
        self.d.approvals['ap-test'] = dict(session=self.s.sid, items=[], created=time.time(),
                                           expires=time.time() + 60, text='',
                                           drive={'rytm': ['/mods/~T NAV', '/mods/~T KEEP']})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        real_run = daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (fake(cmd, **kw) if daemon.MODSGATE in cmd
                                                   else real_run(cmd, **kw))
        try:
            with self.assertRaisesRegex(daemon.Refused, 'not all removed, so the claim is kept'):
                self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        finally:
            daemon.MODSGATE, daemon.subprocess.run = saved
            del self.d.check_connected
        removes = [a[1] for a in ran if a[0] == 'rm']
        self.assertEqual(removes, ['~T NAV/~T a-0.1.elemod', '~T NAV/~T A/~T b-0.1.elemod',
                                   '~T NAV/~T A/~T B/~T c-0.1.elemod', '~T NAV/~T A/~T B', '~T NAV/~T A',
                                   '~T NAV/~T EMPTY', '~T NAV'])
        self.assertNotIn('~T KEEP', removes)             # holds an owner file: kept
        self.assertNotIn('drive-hello-0.1.elemod', removes)
        self.assertEqual(tree[''], [('~T KEEP', True), ('drive-hello-0.1.elemod', False)])
        self.assertEqual(ran[-1], ('ls',))               # /mods listed last
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))

    def release_with_manifest(self, tree, manifest, refuse=(), unit='rytm'):
        """Claim, write `manifest` as the claim's (as the write policy would), release with a
        fake modsgate over `tree`; rm of a name in `refuse` exits 3 (the policy). -> (ran, result
        or the Refused text, the handoff note)."""
        ran, units = [], []

        def fake(cmd, **kw):
            at = cmd.index(daemon.MODSGATE)
            args = cmd[cmd.index('--port', at) + 2:]
            units.append(cmd[cmd.index('--unit', at) + 1] if '--unit' in cmd[at:] else 'rytm')
            ran.append(tuple(args))
            if args[0] == 'ls':
                rel = args[1] if len(args) > 1 else ''
                return subprocess.CompletedProcess(cmd, 0, ''.join('%s%s 0\n' % (n, '/' if d else '')
                                                                   for n, d in tree.get(rel, [])), '')
            rel = args[1]
            if rel in refuse:
                return subprocess.CompletedProcess(cmd, 3, 'refused (write policy): not this claim\'s\n', '')
            parent, name = rel.rsplit('/', 1) if '/' in rel else ('', rel)
            tree[parent] = [r for r in tree[parent] if r[0] != name]
            return subprocess.CompletedProcess(cmd, 0, 'DELETED /mods/%s\n' % rel, '')
        saved = daemon.MODSGATE, daemon.subprocess.run
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        with open(daemon.MODSGATE, 'w') as fh:
            fh.write('# stand-in\n')
        self.d.check_connected = lambda unit, target: None
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', unit, '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        nonce = daemon.elklock.holder(unit)['nonce']
        mpath = os.path.join(daemon.elklock.DIR, 'manifests', '%s.json' % nonce)
        os.makedirs(os.path.dirname(mpath), exist_ok=True)
        with open(mpath, 'w', encoding='utf-8') as fh:
            json.dump(dict(manifest, claim=nonce), fh)
        real_run = daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (fake(cmd, **kw) if daemon.MODSGATE in cmd
                                                   else real_run(cmd, **kw))
        try:
            try:
                res = self.d.t_release(self.s, {'unit': unit, 'note': 'x'})
            except daemon.Refused as e:
                res = str(e)
        finally:
            daemon.MODSGATE, daemon.subprocess.run = saved
            del self.d.check_connected
        try:
            note = json.loads(read(os.path.join(daemon.elklock.DIR, '%s.handoff.json' % unit)))['note']
        except (OSError, ValueError):
            note = ''
        self.assertEqual(set(units), {unit})            # modsgate asked about this unit's claim
        return ran, res, note

    def release_telos(self, telos, manifest, saved=None):
        """Claim the Rytm, write `manifest` as the claim's, release through the stand-in modsgate
        answering TELOS protocol 2 from `telos` (FAKE_TELOS). -> (result or Refused text, TELOS state,
        the stand-in's route calls)"""
        tp = os.path.join(TMP, 'release-telos.json')
        with open(tp, 'w') as fh:
            json.dump(telos, fh)
        route = os.path.join(TMP, 'release-telos-mods.json')
        with open(route, 'w') as fh:
            json.dump({}, fh)
        env = dict(FAKE_TELOS=tp, FAKE_MODS=route)
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        saved_gate, saved_clear = daemon.MODSGATE, daemon.clears_at_release
        daemon.MODSGATE = os.path.join(TMP, 'fake-modsgate.py')
        daemon.clears_at_release = lambda u: False
        self.d.check_connected = lambda unit, target: None
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        nonce = daemon.elklock.holder('rytm')['nonce']
        mpath = os.path.join(daemon.elklock.DIR, 'manifests', '%s.json' % nonce)
        os.makedirs(os.path.dirname(mpath), exist_ok=True)
        with open(mpath, 'w', encoding='utf-8') as fh:
            json.dump(dict(manifest, claim=nonce), fh)
        if saved is not None:
            self.s.mods_saved[('rytm', 'hardware')] = saved
        try:
            try:
                res = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
            except daemon.Refused as e:
                res = str(e)
        finally:
            daemon.MODSGATE, daemon.clears_at_release = saved_gate, saved_clear
            del self.d.check_connected
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        with open(tp) as fh:
            state = json.load(fh)
        with open(route) as fh:
            mods = json.load(fh)
        if daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid):
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                           env=self.s.env(), capture_output=True)
        return res, state, mods

    def test_release_on_protocol_2_sets_back_and_deletes_by_telos(self):
        """Protocol 2 (no /mods route): release sets the run's ~T entry back off (SET), reads active back
        as saved, deletes the claim's manifest names by TELOS DELETE and shows them gone in the TELOS
        list; the owner's entry is never set or deleted, and no route call is made."""
        keep = os.path.join(TMP, 'active-saved.bin')
        with open(keep, 'wb') as fh:
            fh.write(b'drive-hello-0.1.elemod\n')
        telos = dict(protocol=2, entries={'drive-hello-0.1.elemod': {'on': 1, 'data': '00'},
                                          '~T a-0.1.elemod': {'on': 1, 'data': '01'},
                                          '~T b-0.1.elemod': {'on': 0, 'data': '02'}})
        manifest = {'files': {'~T a-0.1.elemod': {'put': 't'}, '~T b-0.1.elemod': {'put': 't'}}, 'folders': {}}
        res, state, mods = self.release_telos(telos, manifest, saved=dict(active=keep, on=['drive-hello-0.1.elemod']))
        self.assertIn('ok: released rytm', res[0], res)
        self.assertEqual(sorted(state['entries']), ['drive-hello-0.1.elemod'])
        self.assertEqual(state['entries']['drive-hello-0.1.elemod']['on'], 1)
        touched = [c[1] for c in state['calls'] if c[0] in ('set', 'delete')]
        self.assertNotIn('drive-hello-0.1.elemod', touched)
        self.assertIn(['set', '~T a-0.1.elemod', 'off'], state['calls'])
        self.assertTrue(any('read back byte for byte' in l for l in res), res)
        self.assertTrue(any('gone from the TELOS list (protocol 2)' in l for l in res), res)
        self.assertEqual(mods, {})                  # the route's stand-in never ran (no ls, no rm)
        self.assertFalse(daemon.elklock.holder('rytm'))

    def test_release_on_protocol_2_keeps_claim_when_entry_stays(self):
        telos = dict(protocol=2, entries={'~T a-0.1.elemod': {'on': 0, 'data': '01'}}, stuck=['~T a-0.1.elemod'])
        res, state, _mods = self.release_telos(telos, {'files': {'~T a-0.1.elemod': {'put': 't'}}, 'folders': {}})
        self.assertIn('claim is kept', res)
        self.assertIn('still in the TELOS list: ~T a-0.1.elemod', res)

    def test_release_on_protocol_2_route_folder_not_shown_gone(self):
        """A route-era ~T folder in the manifest: its files go by TELOS DELETE, but the folder is not
        visible over TELOS, so the claim is kept and the release says why."""
        telos = dict(protocol=2, entries={'~T c-0.1.elemod': {'on': 0, 'data': '01'}})
        manifest = {'files': {'~T NAV/~T c-0.1.elemod': {'put': 't'}}, 'folders': {'~T NAV': {'first': 't'}}}
        res, state, _mods = self.release_telos(telos, manifest)
        self.assertIn('claim is kept', res)
        self.assertIn('no /mods folders over TELOS', res)
        self.assertEqual(state['entries'], {})

    def test_release_removes_claim_manifest(self):
        """With no drive_items in any go, release removes what the claim's manifest records: its
        files at the top and its ~T folders (nested, deepest first); the owner's hellos, an owner
        folder and an entry marked removed are never touched."""
        hellos = [('drive-hello-0.1.elemod', False), ('drive-hello-user-0.1.elemod', False)]
        tree = {'': hellos + [('dl256-001-0.1.elemod', False), ('~T NAV', True), ('DRUMS', True)],
                '~T NAV': [('~T A', True)], '~T NAV/~T A': [('~T c-0.1.elemod', False)],
                'DRUMS': [('kick-0.1.elemod', False)]}
        manifest = {'files': {'dl256-001-0.1.elemod': {'put': 't'}, '~T NAV/~T A/~T c-0.1.elemod': {'put': 't'},
                              'old-0.1.elemod': {'put': 't', 'removed': 't'}},
                    'folders': {'~T NAV': {'first': 't'}, '~T NAV/~T A': {'first': 't'}}}
        ran, res, note = self.release_with_manifest(tree, manifest)
        removes = [a[1] for a in ran if a[0] == 'rm']
        self.assertEqual(removes, ['~T NAV/~T A/~T c-0.1.elemod', '~T NAV/~T A', '~T NAV',
                                   'dl256-001-0.1.elemod'])
        self.assertEqual(tree[''], hellos + [('DRUMS', True)])
        self.assertEqual(tree['DRUMS'], [('kick-0.1.elemod', False)])
        self.assertIn('ok: released rytm', res[0])
        self.assertIn('/mods/dl256-001-0.1.elemod', note)
        self.assertFalse(daemon.elklock.holder('rytm'))
        # the manifest stays for audit after the release
        self.assertTrue(os.listdir(os.path.join(daemon.elklock.DIR, 'manifests')))

    def test_release_names_mods_left_behind(self):
        """A manifest file the rm could not remove keeps the claim and is named as left behind."""
        tree = {'': [('dl256-001-0.1.elemod', False), ('drive-hello-0.1.elemod', False)]}
        manifest = {'files': {'dl256-001-0.1.elemod': {'put': 't'}}, 'folders': {}}
        ran, res, _note = self.release_with_manifest(tree, manifest, refuse=('dl256-001-0.1.elemod',))
        self.assertIn('/mods left behind: /mods/dl256-001-0.1.elemod', res)
        self.assertIn('claim is kept', res)
        self.assertNotIn('drive-hello-0.1.elemod', [a[1] for a in ran if a[0] == 'rm'])
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)

    def test_release_removes_a4_claim_manifest(self):
        """On the A4 (its Drive Loader serves /mods through the same route), release removes what
        the A4 claim's manifest records through modsgate --unit a4, and leaves the owner's items."""
        tree = {'': [('drive-hello-0.1.elemod', False), ('dl-a4-0.1.elemod', False), ('~T A4', True)],
                '~T A4': [('~T x-0.1.elemod', False)]}
        manifest = {'files': {'dl-a4-0.1.elemod': {'put': 't', 'unit': 'a4'},
                              '~T A4/~T x-0.1.elemod': {'put': 't', 'unit': 'a4'}},
                    'folders': {'~T A4': {'first': 't', 'unit': 'a4'}}}
        saved = daemon.clears_at_release
        daemon.clears_at_release = lambda u: False      # the test slots: their own tests
        try:
            ran, res, note = self.release_with_manifest(tree, manifest, unit='a4')
        finally:
            daemon.clears_at_release = saved
        self.assertEqual([a[1] for a in ran if a[0] == 'rm'], ['~T A4/~T x-0.1.elemod', '~T A4',
                                                               'dl-a4-0.1.elemod'])
        self.assertEqual(tree[''], [('drive-hello-0.1.elemod', False)])
        self.assertIn('ok: released a4', res[0])
        self.assertIn('/mods/dl-a4-0.1.elemod', note)
        self.assertFalse(daemon.elklock.holder('a4'))

    def release_after_mods_remove(self, flash_after=True, put_again=False, stock=True):
        """A hardware mods-put and mods-remove of "~T BASE" through the stand-in modsgate (a go named
        it in drive_items), then a flash (onto stock, or the rest OS) before or after the removal,
        then release with a modsgate that cannot list /mods, as on stock. -> (release result or the
        Refused text, the modsgate calls release made, the handoff note)"""
        d = tempfile.mkdtemp(dir=TMP)
        os.environ['FAKE_MODS'] = os.path.join(d, 'mods.json')
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({'active': 'OWNER.elemod', 'OWNER.elemod': '00'}, fh)
        with open(os.path.join(d, 'a.elemod'), 'wb') as fh:
            fh.write(b'mod')
        real_cmd = self.d.mods_cmd
        self.d.mods_cmd = lambda s, unit, tgt, *args: real_cmd(s, unit, 'emulator', *args)  # the stand-in
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.d.approvals['ap-test'] = dict(session=self.s.sid, items=[], created=time.time(),
                                           expires=time.time() + 60, text='', drive={'rytm': ['/mods/~T BASE']})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        os_file = 'stock.syx' if stock else 'test-build.syx'
        sha = daemon.sha256(os.path.join(TMP, 'os', os_file))

        def flash():
            self.s.os_left['rytm'] = (os_file, stock, sha)
            self.s.flashed_at['rytm'] = next(self.s.steps)
        step = lambda line: self.d.mods_stage(self.s, 'rytm', 'hardware', line, d)(0, '')  # noqa: E731
        try:
            if not flash_after:
                flash()
            self.assertEqual(step('mods-put "~T BASE" a.elemod')[0], 0)
            rc, out = step('mods-remove "~T BASE"')
            self.assertEqual(rc, 0, out)
            if put_again:
                self.assertEqual(step('mods-put "~T BASE" a.elemod')[0], 0)
            if flash_after:
                flash()
        finally:
            self.d.mods_cmd = real_cmd
            del self.d.emu_port
        ran = []

        def fake(cmd, **kw):                    # stock: no Drive Loader to answer a /mods listing
            args = tuple(cmd[cmd.index(daemon.MODSGATE) + 3:])
            if args[:2] == ('telos', 'info'):    # nor TELOS: modsgate's NOREPLY, so the route path
                return subprocess.CompletedProcess(cmd, 2, 'TELOS INFO NOREPLY no reply to INFO (seq 1) within 5 s\n', '')
            ran.append(args)
            return subprocess.CompletedProcess(cmd, 1, '', 'no reply from the Drive Loader\n')
        saved = daemon.MODSGATE, daemon.subprocess.run
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        with open(daemon.MODSGATE, 'w') as fh:
            fh.write('# stand-in\n')
        self.d.check_connected = lambda unit, target: None
        real_run = daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (fake(cmd, **kw) if daemon.MODSGATE in cmd
                                                   else real_run(cmd, **kw))
        try:
            try:
                res = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
            except daemon.Refused as e:
                res = str(e)
        finally:
            daemon.MODSGATE, daemon.subprocess.run = saved
            del self.d.check_connected
        try:
            note = json.loads(read(os.path.join(daemon.elklock.DIR, 'rytm.handoff.json')))['note']
        except (OSError, ValueError):
            note = ''
        return res, ran, note

    def test_release_on_stock_counts_mods_remove(self):
        """On stock, which cannot list /mods, a hardware mods-remove that listed the folder gone
        before the stock flash is the release's proof: no new listing, the claim released."""
        res, ran, note = self.release_after_mods_remove()
        self.assertEqual(ran, [])
        self.assertTrue(res[0].startswith('ok: released rytm'), res)
        self.assertTrue(any('/mods/~T BASE gone: removed by mods-remove /mods/~T BASE' in l and
                            'before the flash of stock.syx' in l for l in res), res)
        self.assertIn('+Drive /mods/~T BASE removed (mods-remove listed gone before the stock flash)', note)
        self.assertEqual(self.d.drive_to_remove(self.s, 'rytm'), [])
        self.assertNotIn('rytm', self.s.mods_gone)

    def test_release_on_stock_without_record_refuses(self):
        """A removal before an earlier flash, not the last one, proves nothing: on stock, which cannot
        list /mods, release asks nothing of the unit, names the folder not shown gone and keeps the
        claim; accept_stock_cleared is the owner's choice it names."""
        res, ran, _note = self.release_after_mods_remove(flash_after=False)
        self.assertEqual(ran, [])
        self.assertIn('claim is kept', res)
        self.assertIn('/mods/~T BASE NOT shown gone', res)
        self.assertIn('accept_stock_cleared', res)
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)

    def test_release_mods_put_after_remove_voids_record(self):
        res, ran, _note = self.release_after_mods_remove(put_again=True)
        self.assertEqual(ran, [])
        self.assertIn('/mods/~T BASE NOT shown gone', res)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)

    def telos_run_then_stock(self, tgt='hardware', put_after=False, read_store=True, stock=True, accept=False):
        """T735 (2026-12-21) as it ran: the stored pre-go INFO says protocol 2, run start's INFO answers 3;
        two ~T puts (the write policy records them in the claim manifest), the Mod Shop view replaces them
        (not through modsgate), the successors deleted, a whole TELOS list with neither, a store-send, a
        restart, READ .store.new NOT_FOUND; then the flash onto stock and release, where nothing answers
        TELOS. tgt: whose calls those were (an emulator pass is no evidence). -> (pre-flash refusal or
        None, release result or Refused text, the modsgate calls release made, the handoff note)"""
        d = tempfile.mkdtemp(dir=TMP)
        tp = os.path.join(d, 'telos.json')
        with open(tp, 'w') as fh:
            json.dump(dict(protocol=3, entries={}, files={}), fh)
        a_, b_ = '~T comp-preview-1.0.elemod', '~T velocity-humanise-1.1.elemod'
        for n in (a_, b_, 'store-a'):
            with open(os.path.join(d, n), 'wb') as fh:
                fh.write(b'mod')
        saved_env = os.environ.get('FAKE_TELOS')
        os.environ['FAKE_TELOS'] = tp
        os.environ['FAKE_MODS'] = os.path.join(d, 'mods.json')    # the route's stand-in: never used here
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({}, fh)
        info_p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(info_p, {'protocol': 2, 'time': 0})       # the last hardware INFO before the go
        self.addCleanup(lambda: os.path.exists(info_p) and os.remove(info_p))
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        nonce = daemon.elklock.holder('rytm')['nonce']
        mpath = os.path.join(daemon.elklock.DIR, 'manifests', '%s.json' % nonce)
        os.makedirs(os.path.dirname(mpath), exist_ok=True)
        with open(mpath, 'w', encoding='utf-8') as fh:     # modsgate's put records these (INFO 3 >= 2)
            json.dump({'claim': nonce, 'files': {a_: {'put': 't'}, b_: {'put': 't'}}, 'folders': {}}, fh)
        real_cmd, real_gate = self.d.mods_cmd, daemon.MODSGATE
        self.d.mods_cmd = lambda s, unit, t, *args: real_cmd(s, unit, 'emulator', *args)  # the stand-in
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        daemon.MODSGATE = os.path.join(TMP, 'fake-modsgate.py')
        call = lambda *a: self.d.modsgate(self.s, 'rytm', tgt, [], *a)       # noqa: E731

        def shop_replaces():
            with open(tp) as fh:
                T = json.load(fh)
            for old, new in ((a_, '~T comp-preview-1.1.elemod'), (b_, '~T velocity-humanise-1.2.elemod')):
                T['entries'][new] = T['entries'].pop(old)
            with open(tp, 'w') as fh:
                json.dump(T, fh)
        try:
            call('telos', 'info')
            if tgt == 'hardware':
                self.assertEqual(daemon.read_json(info_p, {})['protocol'], 3)   # run start's INFO is kept
            call('telos', 'put', os.path.join(d, b_), '--on')
            call('telos', 'put', os.path.join(d, a_))
            shop_replaces()
            call('telos', 'delete', '~T comp-preview-1.1.elemod')
            call('telos', 'delete', '~T velocity-humanise-1.2.elemod')
            call('telos', 'list', '--short')                    # a short list is no proof
            call('telos', 'list')
            call('telos', 'store-send', os.path.join(d, 'store-a'))
            self.s.store_sent.add(('rytm', 'hardware')) if tgt == 'hardware' else None
            call('telos', 'restart')
            if read_store:
                call('telos', 'read', '.store.new', '--out', os.path.join(d, 'pending.bin'))
            if put_after:
                call('telos', 'put', os.path.join(d, a_))
        finally:
            self.d.mods_cmd, daemon.MODSGATE = real_cmd, real_gate
            del self.d.emu_port
            if saved_env is None:
                os.environ.pop('FAKE_TELOS', None)
            else:
                os.environ['FAKE_TELOS'] = saved_env
        if tgt != 'hardware':                    # the session's hardware store-send, for release
            self.s.store_sent.add(('rytm', 'hardware'))
        os_file = 'stock.syx' if stock else 'test-build.syx'
        sha = daemon.sha256(os.path.join(TMP, 'os', os_file))
        try:
            self.d.check_telos_before_stock(self.s, 'rytm', sha, 'plan F2 (it flashes)', False)
            pre = None
        except daemon.Refused as e:
            pre = str(e)
        self.s.os_left['rytm'] = (os_file, stock, sha)
        self.s.flashed_at['rytm'] = next(self.s.steps)
        ran = []

        def fake(cmd, **kw):                    # stock: no TELOS, no /mods route
            args = tuple(cmd[cmd.index(daemon.MODSGATE) + 3:])
            ran.append(args)
            if args[:1] == ('telos',):
                return subprocess.CompletedProcess(cmd, 2, 'TELOS %s NOREPLY no reply (seq 1) within 30 s\n'
                                                   % args[1].upper(), '')
            return subprocess.CompletedProcess(cmd, 2, 'REFUSED: the unit refused command 0x5c: Error: Could not '
                                                       'resolve path\n', '')
        saved = daemon.MODSGATE, daemon.subprocess.run, daemon.clears_at_release
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        with open(daemon.MODSGATE, 'w') as fh:
            fh.write('# stand-in\n')
        daemon.clears_at_release = lambda u: False
        self.d.check_connected = lambda unit, target: None
        real_run = daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (fake(cmd, **kw) if daemon.MODSGATE in cmd
                                                   else real_run(cmd, **kw))
        try:
            try:
                res = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x', 'accept_stock_cleared': accept})
            except daemon.Refused as e:
                res = str(e)
        finally:
            daemon.MODSGATE, daemon.subprocess.run, daemon.clears_at_release = saved
            del self.d.check_connected
        try:
            note = json.loads(read(os.path.join(daemon.elklock.DIR, 'rytm.handoff.json')))['note']
        except (OSError, ValueError):
            note = ''
        if daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid):
            self.addCleanup(subprocess.run, [sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test',
                                             '--no-snapshot'], env=self.s.env(), capture_output=True)
        self.s.store_sent.discard(('rytm', 'hardware'))
        self.s.telos_ev.pop('rytm', None)
        self.s.os_left.pop('rytm', None)
        self.s.flashed_at.pop('rytm', None)
        return pre, res, ran, note

    def test_release_after_stock_credits_telos_read_back(self):
        """The T735 sequence: the stock flash is allowed (every item was shown gone on the loader), and
        release asks nothing of stock, credits the whole TELOS list and READ .store.new NOT_FOUND, and
        releases with no flag."""
        pre, res, ran, note = self.telos_run_then_stock()
        self.assertIsNone(pre)
        self.assertEqual(ran, [])
        self.assertTrue(res[0].startswith('ok: released rytm'), res)
        self.assertTrue(any('/mods/~T comp-preview-1.0.elemod gone: a whole TELOS list (' in l
                            for l in res), res)
        self.assertTrue(any('no .store.new pending: TELOS READ NOT_FOUND' in l for l in res), res)
        self.assertIn('removed (TELOS read-back in the run)', note)
        self.assertFalse(daemon.elklock.holder('rytm'))

    def test_release_after_stock_put_after_evidence_refuses(self):
        """A put after the last list voids that list for the name: the stock flash is refused, and on
        stock release names it NOT shown gone and keeps the claim; accept_stock_cleared releases, the
        note naming what was not shown gone."""
        pre, res, ran, _note = self.telos_run_then_stock(put_after=True)
        self.assertIn('puts stock on the rytm', pre)
        self.assertIn('/mods/~T comp-preview-1.0.elemod: no TELOS LIST, READ or DELETE', pre)
        self.assertNotIn('velocity-humanise', pre)
        self.assertEqual(ran, [])
        self.assertIsInstance(res, str)
        self.assertIn('claim is kept', res)
        self.assertIn('/mods/~T comp-preview-1.0.elemod NOT shown gone', res)
        self.assertIn('accept_stock_cleared', res)
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)
        pre, res, ran, note = self.telos_run_then_stock(put_after=True, accept=True)
        self.assertEqual(ran, [])
        self.assertTrue(res[0].startswith('ok: released rytm'), res)
        self.assertIn('NOT ALL REMOVED', note)
        self.assertIn('~T comp-preview-1.0.elemod NOT shown gone', note)

    def test_release_after_stock_store_new_unread_refuses(self):
        """No READ .store.new after the store-send: on stock release cannot DELETE it, so it says so and
        keeps the claim, with accept_stock_cleared named (no waiting 30 s on a NOREPLY)."""
        pre, res, ran, _note = self.telos_run_then_stock(read_store=False)
        self.assertIn('.store.new: no READ .store.new NOT_FOUND', pre)
        self.assertEqual(ran, [])
        self.assertIn('.store.new NOT shown gone', res)
        self.assertIn('accept_stock_cleared', res)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)
        _pre, res, ran, note = self.telos_run_then_stock(read_store=False, accept=True)
        self.assertTrue(res[0].startswith('ok: released rytm'), res)
        self.assertIn('.store.new NOT shown gone', note)

    def test_release_after_stock_emulator_calls_are_no_evidence(self):
        """The same calls on the emulator prove nothing about the unit."""
        pre, res, ran, _note = self.telos_run_then_stock(tgt='emulator')
        self.assertIn('puts stock on the rytm', pre)
        self.assertEqual(ran, [])
        self.assertIn('NOT shown gone', res)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)

    def test_stock_flash_gate_on_hardware_flash(self):
        """t_flash onto stock with a TELOS put not shown gone and /mods/active saved by a real telos put
        step (never written back) is refused, naming both; accept_stock_cleared gets past the gate to
        the next check. Release on stock then names /mods/active too."""
        d = tempfile.mkdtemp(dir=TMP)
        tp = os.path.join(d, 'telos.json')
        with open(tp, 'w') as fh:
            json.dump(dict(protocol=3, entries={}, files={}), fh)
        with open(os.path.join(d, '~T x-0.1.elemod'), 'wb') as fh:
            fh.write(b'mod')
        env = dict(FAKE_TELOS=tp, FAKE_MODS=os.path.join(d, 'mods.json'))
        with open(env['FAKE_MODS'], 'w') as fh:
            json.dump({}, fh)
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.addCleanup(subprocess.run, [sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--note', 'test',
                                         '--no-snapshot'], env=self.s.env(), capture_output=True)
        nonce = daemon.elklock.holder('rytm')['nonce']
        mpath = os.path.join(daemon.elklock.DIR, 'manifests', '%s.json' % nonce)
        os.makedirs(os.path.dirname(mpath), exist_ok=True)
        with open(mpath, 'w', encoding='utf-8') as fh:
            json.dump({'claim': nonce, 'files': {'~T x-0.1.elemod': {'put': 't'}}, 'folders': {}}, fh)
        real_cmd, real_gate = self.d.mods_cmd, daemon.MODSGATE
        self.d.mods_cmd = lambda s, unit, t, *args: real_cmd(s, unit, 'emulator', *args)
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        daemon.MODSGATE = os.path.join(TMP, 'fake-modsgate.py')
        try:
            rc, out = self.d.mods_stage(self.s, 'rytm', 'hardware', 'telos put "~T x-0.1.elemod"', d)(0, '')
            self.assertEqual(rc, 0, out)
            self.assertIn(('rytm', 'hardware'), self.s.mods_saved)
        finally:
            self.d.mods_cmd, daemon.MODSGATE = real_cmd, real_gate
            del self.d.emu_port
            for k, v in saved_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        img = self.saved['stock'][0]
        with self.assertRaises(daemon.Refused) as e:
            self.d.t_flash(self.s, {'unit': 'rytm', 'image': img, 'target': 'hardware'})
        self.assertIn('puts stock on the rytm', str(e.exception))
        self.assertIn('/mods/~T x-0.1.elemod: no TELOS LIST', str(e.exception))
        self.assertIn('/mods/active: saved before', str(e.exception))
        with self.assertRaisesRegex(daemon.Refused, 'give over'):      # past the gate
            self.d.t_flash(self.s, {'unit': 'rytm', 'image': img, 'target': 'hardware',
                                    'accept_stock_cleared': True})
        sha = daemon.sha256(img)
        self.s.os_left['rytm'] = (os.path.basename(img), True, sha)
        self.s.flashed_at['rytm'] = next(self.s.steps)
        saved_clear = daemon.clears_at_release
        daemon.clears_at_release = lambda u: False
        try:
            with self.assertRaisesRegex(daemon.Refused, '/mods/active NOT written back.*stock'):
                self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        finally:
            daemon.clears_at_release = saved_clear
            for k in ('os_left', 'flashed_at', 'mods_saved', 'telos_ev'):
                getattr(self.s, k).clear()

    def test_release_on_loader_credits_telos_read_back(self):
        """Left on a loader build, the items the run showed gone need no DELETE either."""
        pre, res, ran, _note = self.telos_run_then_stock(stock=False)
        self.assertIsNone(pre)                   # not a stock flash: no gate
        self.assertEqual(ran, [])
        self.assertTrue(res[0].startswith('ok: released rytm'), res)

    def test_release_on_loader_os_still_lists(self):
        """Left on the rest OS (a loader build), release lists /mods itself as before."""
        res, ran, _note = self.release_after_mods_remove(stock=False)
        self.assertIn(('ls',), ran)
        self.assertIn('claim is kept', res)

    def test_emulator_mods_remove_is_no_record(self):
        d = tempfile.mkdtemp(dir=TMP)
        os.environ['FAKE_MODS'] = os.path.join(d, 'mods.json')
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({}, fh)
        with open(os.path.join(d, 'a.elemod'), 'wb') as fh:
            fh.write(b'mod')
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        try:
            for line in ('mods-put "~T BASE" a.elemod', 'mods-remove "~T BASE"'):
                self.assertEqual(self.d.mods_stage(self.s, 'rytm', 'emulator', line, d)(0, '')[0], 0)
        finally:
            del self.d.emu_port
        self.assertEqual(self.s.mods_gone, {})

    def test_claim_mods_items_without_claim(self):
        self.assertEqual(daemon.claim_mods_items('a4'), ([], []))

    @needs_runner
    def test_go_names_drive_items(self):
        plan = os.path.join(PLANS, 'menus.txt')
        self.fake_pass(self.d.plan_info(plan))
        saved = daemon.SAMPLEGATE
        daemon.SAMPLEGATE = os.path.join(TMP, 'samplegate.py')
        try:
            _, body = self.d.go_request(self.s, {'plans': [plan], 'drive_items': [{'unit': 'rytm', 'path': '/~T DL'}]})
        finally:
            daemon.SAMPLEGATE = saved
        self.assertIn('+DRIVE on rytm: the run creates /~T DL', body)
        self.assertIn('AT RELEASE on rytm, however the run ends: /~T DL each removed with all it holds '
                      '(samplegate rm/rmdir), then the +Drive root listed to show them gone', body)
        self.assertNotIn('modsgate', body)

    @needs_runner
    def test_go_names_mods_drive_items(self):
        """/mods items: modsgate and the loader's /mods listing, removed before the stock restore;
        +Drive root items keep the samplegate wording."""
        plan = os.path.join(PLANS, 'menus.txt')
        self.fake_pass(self.d.plan_info(plan))
        saved = daemon.SAMPLEGATE, daemon.MODSGATE
        daemon.SAMPLEGATE = os.path.join(TMP, 'samplegate.py')
        daemon.MODSGATE = os.path.join(TMP, 'modsgate.py')
        try:
            _, body = self.d.go_request(self.s, {'plans': [plan], 'drive_items': [
                {'unit': 'rytm', 'path': '/~T DL'}, {'unit': 'rytm', 'path': '/mods/~T NAV'}]})
            _, only = self.d.go_request(self.s, {'plans': [plan], 'drive_items': [
                {'unit': 'rytm', 'path': '/mods/~T NAV'}]})
        finally:
            daemon.SAMPLEGATE, daemon.MODSGATE = saved
        self.assertIn('+DRIVE on rytm: the run creates /~T DL, /mods/~T NAV', body)
        self.assertIn('/~T DL each removed with all it holds (samplegate rm/rmdir), then the +Drive root '
                      'listed to show them gone; /mods/~T NAV each removed with the ~T items it holds '
                      '(modsgate rm, the write policy asked for each), then /mods listed by the Drive '
                      'Loader\'s own listing (modsgate ls) to show them gone; stock cannot list /mods, so '
                      'the run removes them before its last flash (the stock restore)', body)
        self.assertNotIn('samplegate', only)
        self.assertNotIn('+Drive root listed', only)
        self.assertIn('/mods listed by the Drive Loader', only)

    def test_release_tool_text_names_mods(self):
        desc = dict((t[0], t[1]) for t in daemon.TOOLS)['release']
        self.assertIn('+Drive root items by samplegate, then the root listed', desc)
        self.assertIn('/mods items by modsgate, then /mods listed by the Drive Loader', desc)
        self.assertIn('stock cannot list /mods', desc)

    def test_release_asks_for_stock(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.s.os_left['rytm'] = ('test-build.syx', False)
        self.s.done['rytm'] = ['plan menus PASS (x)']
        with self.assertRaisesRegex(daemon.Refused, 'not stock'):
            self.d.t_release(self.s, {'unit': 'rytm', 'note': 'menus closed'})
        out = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'left on the test build on purpose',
                                        'accept_non_stock': True})
        self.assertTrue(out[0].startswith('ok: released'), out)
        log = read(os.path.join(self.folder, 'runs', 'test-log.md'))
        self.assertIn('test-build.syx (NOT STOCK)', log)
        handoff = json.loads(read(os.path.join(os.environ['ELKLOCK_DIR'], 'rytm.handoff.json')))
        self.assertIn('runs: plan menus PASS', handoff['note'])

    @needs_runner
    def test_steps_rules(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        with self.assertRaisesRegex(daemon.Refused, 'bare file name'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'shot ../x.png'})
        bad = os.path.join(TMP, 'os.syx')
        with open(bad, 'wb') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x10, 0x00, 1, 2, 0xF7]))
        with self.assertRaisesRegex(daemon.Refused, 'other than Elektron dumps'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'send ' + bad.replace('\\', '/')})
        with self.assertRaisesRegex(daemon.Refused, 'belong in a plan'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'wait 100; wait 30'})
        with self.assertRaisesRegex(daemon.Refused, 'bare file name'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'capture ../r.syx 5'})
        with self.assertRaisesRegex(daemon.Refused, 'belong in a plan'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'wait 100; capture r.syx 30'})

    @needs_runner
    def test_plan_send_files(self):
        with open(os.path.join(PLANS, 'menus.txt'), encoding='utf-8') as fh:
            text = fh.read()
        plan = os.path.join(PLANS, 'sends.txt')
        dump, rpc = os.path.join(TMP, 'kit.syx'), os.path.join(TMP, 'rpc.syx')
        with open(dump, 'wb') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x07, 0x00, 0x62, 1, 1, 0, 0, 0, 0, 5, 0xF7]))
        with open(rpc, 'wb') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x10, 0x00, 1, 2, 0xF7]))

        def info(steps):
            with open(plan, 'w', encoding='utf-8') as fh:
                fh.write(text + '\n[sysex]\n' + steps + '\n')
            return self.d.plan_info(plan)
        plain = info('say hi')['key']
        with self.assertRaisesRegex(daemon.Refused, 'absolute path, or a file an earlier capture'):
            info('send kit.syx')
        info('capture back.syx 1\nsend back.syx')                  # what this run captured
        with self.assertRaisesRegex(daemon.Refused, 'other than Elektron dumps'):
            info('send "%s"' % rpc.replace('\\', '/'))
        sc = os.path.join(TMP, 'sc.syx')              # sidecar-check's own command (0.8): accepted
        with open(sc, 'wb') as fh:
            fh.write(bytes([0xF0, 0x7D, 0x53, 0x43, 1, 7, 1, 0, 0, 0, 0, 0x4D, 0xF7]))
        info('send "%s"' % sc.replace('\\', '/'))
        sent = info('send "%s"' % dump.replace('\\', '/'))['key']
        with open(dump, 'ab') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x07, 0x00, 0x62, 1, 1, 1, 0, 0, 0, 5, 0xF7]))
        self.assertNotEqual(info('send "%s"' % dump.replace('\\', '/'))['key'], sent)
        self.assertNotEqual(plain, sent)

    def test_plan_drive_put(self):
        """drive-put: the WAV by absolute path, vouched for by the pass, listed in the go, and its
        +Drive folder named in drive_items."""
        import wave
        with open(os.path.join(PLANS, 'menus.txt'), encoding='utf-8') as fh:
            text = fh.read()
        plan = os.path.join(PLANS, 'drive-put.txt')
        wav = os.path.join(TMP, 'up.wav')
        with wave.open(wav, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(bytes(400))
        fwd = wav.replace('\\', '/')

        def info(steps):
            with open(plan, 'w', encoding='utf-8') as fh:
                fh.write(text + '\n[upload]\nsay proves works: it ends cut\n' + steps + '\n')
            return self.d.plan_info(plan)
        plain = info('expect-screen home 2')['key']
        with self.assertRaisesRegex(daemon.Refused, 'absolute path'):
            info('drive-put up.wav "/~T UP/~T A"\ndrive-put-wait 5 any')
        with self.assertRaisesRegex(daemon.Refused, 'absolute \\+Drive file path'):
            info('drive-put "%s" "~T A"\ndrive-put-wait 5 any' % fwd)
        one = info('drive-put "%s" "/~T UP/~T A" gap=20\ndrive-put-wait 5 cut' % fwd)
        self.assertNotEqual(one['key'], plain)
        self.assertEqual(one['drive_puts'][0][4], '/~T UP/~T A')
        self.assertEqual(one['check']['errors'], [])
        with wave.open(wav, 'wb') as w:            # another WAV: another key
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(bytes(402))
        self.assertNotEqual(info('drive-put "%s" "/~T UP/~T A" gap=20\ndrive-put-wait 5 cut' % fwd)['key'],
                            one['key'])
        self.assertTrue(info('drive-put "%s" "/~T UP/~T A"' % fwd)['check']['errors'])   # no wait

    def test_drive_put_args(self):
        self.assertEqual(daemon.drive_put_args(['drive-put', 'a.wav', '/~T X/~T Y', 'gap=5']), ('a.wav', '/~T X/~T Y'))
        for bad in (['drive-put', 'a.wav'], ['drive-put', 'a.wav', '~T X'], ['drive-put', 'a', 'b', 'c']):
            with self.subTest(bad=bad), self.assertRaises(daemon.Refused):
                daemon.drive_put_args(bad)

    def kit_request(self):
        req = os.path.join(TMP, 'kitreq.syx')
        with open(req, 'wb') as fh:
            fh.write(bytes([0xF0, 0x00, 0x20, 0x3C, 0x07, 0x00, 0x62, 1, 1, 0, 0, 0, 0, 5, 0xF7]))
        return req.replace('\\', '/')

    def capture_runs(self, rc=1):
        """Runs in daemon record the commands (rc 1: device_do reads no log)."""
        import types
        ran = []
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=lambda cmd, **kw: (
            ran.append(cmd), subprocess.CompletedProcess(cmd, rc, 'x', ''))[1]))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        return ran

    def test_din_steps(self):
        self.assertEqual(daemon.din_steps(['send a.syx din', 'capture k.syx 6 any din', 'capture k.syx 6 din',
                                           'capture din 5', 'send din', 'send a.syx', 'cc 1 2 3']),
                         ['send a.syx din', 'capture k.syx 6 any din', 'capture k.syx 6 din'])
        self.assertEqual(daemon.din_steps(['cc 1 2 3 din', 'nrpn 1 0 112 9856 din', 'note 1 60 100 din',
                                           'bend 1 0 din', 'at 1 70 din', 'at 1 din', 'bend 1 0',
                                           'pc 1 5 din', 'pc 1 5']),
                         ['cc 1 2 3 din', 'nrpn 1 0 112 9856 din', 'note 1 60 100 din', 'bend 1 0 din',
                          'at 1 70 din', 'pc 1 5 din'])
        self.assertTrue({'bend', 'at', 'pc'} <= daemon.STEP_OPS)
        self.assertIn('pc', daemon.plancheck.WRITE_OPS)

    def test_spp_step(self):
        """spp BEATS: a steps-tool step and a write; USB only (no DIN leg); refused with a bad BEATS
        before anything starts, and on the Digitone (digirun has no spp)."""
        self.assertIn('spp', daemon.STEP_OPS)
        self.assertIn('spp', daemon.plancheck.WRITE_OPS)
        self.assertEqual(daemon.din_steps(['spp 4', 'spp 4 din']), [])
        self.assertIn('spp', daemon.DIGI_NO_STEPS)
        for bad, why in (('spp -1', '0..16383'), ('spp 16384', '0..16383'), ('spp 1.5', 'an integer'),
                         ('spp', 'needs BEATS'), ('spp 4 din', 'USB only')):
            with self.assertRaisesRegex(daemon.Refused, re.escape(why)):
                self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'emulator', 'steps': 'wait 0.1; ' + bad})
        with self.assertRaisesRegex(daemon.Refused, "step 'spp' is not allowed"):
            self.d.t_steps(self.s, {'unit': 'digitone', 'target': 'emulator', 'steps': 'spp 4'})

    @needs_runner
    def test_din_on_hardware_goes_where_the_unit_answers(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        saved = daemon.elklock.midi_inputs, dict(daemon.elklock.DIN), daemon.DINPROBE
        self.addCleanup(lambda: (setattr(daemon.elklock, 'midi_inputs', saved[0]),
                                 daemon.elklock.DIN.clear(), daemon.elklock.DIN.update(saved[1]),
                                 setattr(daemon, 'DINPROBE', saved[2])))
        daemon.elklock.midi_inputs = lambda: ['Analog Rytm MKII', 'U2MIDI Pro']
        daemon.DINPROBE = os.path.join(TMP, 'dinprobe.py')
        open(daemon.DINPROBE, 'w').close()
        self.d.din_probes_path = os.path.join(TMP, 'din-probes-%s.json' % self.id().split('.')[-1])
        steps = 'send %s din; capture k.syx 1 any din' % self.kit_request()
        a = {'unit': 'rytm', 'target': 'hardware', 'steps': steps}
        daemon.elklock.DIN.clear()
        with self.assertRaisesRegex(daemon.Refused, r'no DIN interface is in config: \[din.NAME\]'):
            self.d.t_steps(self.s, a)
        daemon.elklock.DIN.update({'din-u2midi': 'U2MIDI Pro', 'din-midisport': 'MIDISPORT'})
        claims, released, cabled = [], [], {'U2MIDI Pro': 'a4', 'MIDISPORT': 'rytm'}
        self.d.din_claim = lambda s, dev, unit: claims.append(dev) or s.din_claims.update({dev: unit}) or True
        self.d.din_release = lambda s, devs: released.extend(devs) or [s.din_claims.pop(d, None) for d in devs]
        ran = []

        def run(cmd, **kw):
            # analogrun's probe, as it would end: the first candidate where the rytm answers
            ran.append(cmd)
            if '--din-probe' in cmd:
                names = cmd[cmd.index('--din') + 1].split(';')
                port = next((n for n in names if cabled.get(n) == 'rytm'), None)
                with open(cmd[cmd.index('--din-probe') + 1], 'w') as fh:
                    json.dump({'port': port, 'unit': 'rytm', 'time': time.time(),
                               'tried': ['%s: no answer as the rytm' % n for n in names if n != port]}, fh)
            return subprocess.CompletedProcess(cmd, 1, 'x', '')     # rc 1: device_do reads no log
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        # only the U2MIDI is connected, and it is on the A4: the run's probe finds no rytm
        self.d.t_steps(self.s, a)
        cmd = ran[-1]
        self.assertEqual(cmd[cmd.index('--din') + 1], 'U2MIDI Pro')               # connected ones only
        self.assertLess(cmd.index('--din-probe'), cmd.index('do'))                  # global options
        self.assertEqual(cmd[cmd.index('run') + 1:cmd.index('--')], ['rytm', 'din-u2midi'])   # claims kept meanwhile
        self.assertEqual(released, ['din-u2midi'])                                  # given back after
        self.assertEqual(self.d.din_probes()['din-u2midi']['error'], 'no answer as the rytm')
        self.assertIn('DIN: no probe has found the rytm', self.d.din_go_line('rytm'))
        # both connected: the probe picks the MIDISPORT, which keeps its claim; the U2MIDI goes back
        daemon.elklock.midi_inputs = lambda: ['Analog Rytm MKII', 'U2MIDI Pro', 'MIDISPORT']
        released.clear()
        self.d.t_steps(self.s, a)
        cmd = ran[-1]
        self.assertEqual(cmd[cmd.index('--din') + 1], 'MIDISPORT;U2MIDI Pro')
        self.assertEqual(released, ['din-u2midi'])
        self.assertEqual(self.s.din_claims, {'din-midisport': 'rytm'})
        self.assertIn('DIN: probe answered rytm on din-midisport (MIDISPORT) at', self.d.din_go_line('rytm'))
        # the cable moves to the Rytm: the last one found is tried first, nothing to edit
        cabled['U2MIDI Pro'] = 'rytm'
        self.d.t_steps(self.s, a)
        self.assertEqual(ran[-1][ran[-1].index('--din') + 1], 'MIDISPORT;U2MIDI Pro')
        self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'send %s' % self.kit_request()})
        self.assertNotIn('--din', ran[-1])                                           # only when a step uses it
        self.assertEqual(ran[-1][ran[-1].index('run') + 1:ran[-1].index('--')], ['rytm'])
        daemon.elklock.DEVICES['din-u2midi'] = ('U2MIDI', 'U2MIDI Pro')
        self.addCleanup(daemon.elklock.DEVICES.pop, 'din-u2midi')
        with self.assertRaisesRegex(daemon.Refused, 'claimed and released with its unit'):
            self.d.t_claim(self.s, {'unit': 'din-u2midi', 'purpose': 'x'})

    def test_din_interfaces_from_config(self):
        cfg = {'din': {'U2MIDI': {'port': 'U2MIDI Pro'}, 'second': {'port': 'MIDISPORT 2x2,MIDISPORT 2x2 Out'}},
               'units': {'a4': {'din': 'U2MIDI Pro'}, 'rytm': {'din': 'U2MIDI Pro'}}}
        self.assertEqual(daemon.elklock.din_interfaces(cfg),
                         {'din-u2midi': 'U2MIDI Pro', 'din-second': 'MIDISPORT 2x2,MIDISPORT 2x2 Out'})
        old = {'units': {'a4': {'din': 'U2MIDI Pro'}, 'rytm': {'din': 'U2MIDI Pro'}}}   # the old way: one interface
        self.assertEqual(daemon.elklock.din_interfaces(old), {'din-u2midi-pro': 'U2MIDI Pro'})

    def test_unit_port_through_a_midi_host(self):
        # units.<unit>.port (or ELKBENCH_<UNIT>_PORT): a Rytm behind Sidecar has its host's port name
        saved = daemon.elklock.midi_inputs, daemon.UNITS['rytm']['port']
        self.addCleanup(lambda: setattr(daemon.elklock, 'midi_inputs', saved[0]) or
                        daemon.UNITS['rytm'].update(port=saved[1]))
        daemon.elklock.midi_inputs = lambda: ['Sidecar | Expander (Pi)', 'USB MIDI Interface']
        self.assertEqual(daemon.port_args('rytm'), [])                    # built-in name: runner defaults
        with self.assertRaisesRegex(daemon.Refused, "rytm is not on USB \\(no 'Analog Rytm' MIDI port\\)"):
            self.d.check_connected('rytm', 'hardware')
        daemon.UNITS['rytm']['port'] = 'Sidecar | Expander (Pi)'
        self.assertEqual(daemon.port_args('rytm'), ['--port', 'Sidecar | Expander (Pi)'])
        self.d.check_connected('rytm', 'hardware')                         # found under the host's name
        daemon.elklock.midi_inputs = lambda: ['Analog Rytm MKII']
        with self.assertRaisesRegex(daemon.Refused, "no 'Sidecar \\| Expander \\(Pi\\)' MIDI port"):
            self.d.check_connected('rytm', 'hardware')                     # the setting, not the old name
        old = os.environ.get('ELKBENCH_RYTM_PORT')
        os.environ['ELKBENCH_RYTM_PORT'] = 'From Env'
        self.addCleanup(lambda: os.environ.pop('ELKBENCH_RYTM_PORT') if old is None else
                        os.environ.update(ELKBENCH_RYTM_PORT=old))
        cfg = daemon.load_config(os.path.join(TMP, 'no-such-config.toml'))
        self.assertEqual(cfg['units']['rytm']['port'], 'From Env')
        self.assertEqual(cfg['units']['a4']['port'], 'Analog Four')

    @needs_runner
    def test_hardware_runs_use_the_units_port(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        saved = daemon.elklock.midi_inputs, daemon.UNITS['rytm']['port']
        self.addCleanup(lambda: setattr(daemon.elklock, 'midi_inputs', saved[0]) or
                        daemon.UNITS['rytm'].update(port=saved[1]))
        daemon.elklock.midi_inputs = lambda: ['Sidecar | Expander (Pi)']
        daemon.UNITS['rytm']['port'] = 'Sidecar | Expander (Pi)'
        ran = self.capture_runs()
        self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'tap PLAY'})
        cmd = ran[-1]
        self.assertEqual(cmd[cmd.index('--port') + 1], 'Sidecar | Expander (Pi)')
        self.assertIn(daemon.ELKLOCK, cmd)                                 # still under the claim

    @needs_runner
    def test_din_in_the_emulator(self):
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        e = dict(proc=proc, session=self.s.sid, build='x', address='tcp:127.0.0.1:7399')
        self.d.emulators[(self.s.sid, 'rytm')] = e
        a = {'unit': 'rytm', 'target': 'emulator', 'steps': 'send %s din' % self.kit_request()}
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'has no --din-midi-tcp'):
            self.d.t_steps(self.s, a)
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR] [--din-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'started without its DIN MIDI port'):
            self.d.t_steps(self.s, a)
        e['din'] = 'tcp:127.0.0.1:7398'
        ran = self.capture_runs()
        self.d.t_steps(self.s, a)
        self.assertEqual(ran[-1][ran[-1].index('--port') + 1:ran[-1].index('--port') + 4],
                         ['tcp:127.0.0.1:7399', '--din', 'tcp:127.0.0.1:7398'])
        # a plan: the twin runs with the emulator's DIN port
        plan = os.path.join(TMP, 'din-plan.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nunit = rytm\n[kit over din]\nsend %s din\ncapture k.syx 6 any din\n'
                     % self.kit_request())
        self.assertTrue(self.d.plan_info(plan)['din'])
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})
        job, stages = self.started[-1]
        cmd = next(c for c in stages if isinstance(c, list))
        self.assertEqual(cmd[cmd.index('--din') + 1], 'tcp:127.0.0.1:7398')
        self.d.t_run_plan(self.s, {'plan': os.path.join(PLANS, 'menus.txt'), 'target': 'emulator'})
        self.assertNotIn('--din', self.started[-1][1])
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'has no --din-midi-tcp'):
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})

    @needs_runner
    def test_din_batches(self):
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP              # configured: the runs are stand-ins
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        plan = os.path.join(TMP, 'din-batch.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nunit = rytm\n[kit over din]\nsend %s din\ncapture k.syx 6 any din\n'
                     % self.kit_request())
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.emu_help = lambda unit: 'usage: rytm [--usb-midi-tcp ADDR]'
        with self.assertRaisesRegex(daemon.Refused, 'has no --din-midi-tcp'):
            self.d.t_batch(self.s, {'plan': plan, 'build': build, 'variants': [{}]})
        asked = []
        self.d.batch_emulator = lambda unit, build, work, minutes, snapshot=None, din=False, **kw: (
            asked.append(din), (None, 'tcp:127.0.0.1:7001', None, 'tcp:127.0.0.1:7002' if din else None))[1]
        ran = self.capture_runs()
        folder = tempfile.mkdtemp(dir=TMP)
        for p, want in ((plan, True), (os.path.join(PLANS, 'menus.txt'), False)):
            self.d.batch_run(self.s, 'rytm', False, 1, folder, len(asked), {'build': build, 'info': self.d.plan_info(p)})
            self.assertEqual((asked[-1], '--din' in ran[-1]), (want, want))
        self.assertEqual(ran[0][ran[0].index('--din') + 1], 'tcp:127.0.0.1:7002')

    def test_din_interface_lock(self):
        unit_a, unit_b = threading.Lock(), threading.Lock()
        unit_a.acquire()
        unit_b.acquire()
        held = self.d.hold_din(['--din', 'USB MIDI Interface'], unit_a)
        with self.assertRaisesRegex(daemon.Refused, "DIN interface 'usb midi interface' is in use"):
            self.d.hold_din(['--din', 'usb midi interface'], unit_b)       # one interface, any unit
        self.assertFalse(unit_b.locked())                                   # the refused run let go
        held.release()
        self.assertFalse(unit_a.locked())
        unit_b.acquire()
        self.d.hold_din(['--din', 'USB MIDI Interface'], unit_b).release()
        emu = threading.Lock()
        self.assertIs(self.d.hold_din(['--din', 'tcp:127.0.0.1:7398'], emu), emu)   # an emulator's own
        self.assertIs(self.d.hold_din([], emu), emu)

    @needs_runner
    def test_twins_blank_the_din_setting(self):
        plan = os.path.join(TMP, 'din-setting.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nunit = rytm\ndin = USB MIDI Interface\n[kit over din]\n'
                     'send %s din\ncapture k.syx 6 any din\n' % self.kit_request())
        info = self.d.plan_info(plan)
        import testplan
        self.assertEqual(testplan.parse(self.d.twin(info, False, self.s.sid))[0]['din'], '')
        work = tempfile.mkdtemp(dir=TMP)
        self.assertEqual(testplan.parse(self.d.batch_plan(info, work, 'batch run 1'))[0]['din'], '')
        self.assertEqual(testplan.parse(plan)[0]['din'], 'USB MIDI Interface')    # the plan itself keeps it

    def test_digitone_din(self):
        old, new, emu = (os.path.join(TMP, n) for n in ('dn-din-old', 'dn-din-new', 'dn-din-emu'))
        for root, text in ((old, "    send FILE\n'''\nap.add_argument('--port')\n"),
                           (new, "    send FILE [din]\n'''\nap.add_argument('--din', default=None)\n")):
            os.makedirs(os.path.join(root, 'tools'), exist_ok=True)
            with open(os.path.join(root, 'tools', 'digirun.py'), 'w') as fh:
                fh.write("'''digirun\n%s" % text)
        os.makedirs(os.path.join(emu, 'tools'), exist_ok=True)
        with open(os.path.join(emu, 'tools', 'usbrun.py'), 'w') as fh:
            fh.write("ap.add_argument('--port')\n")
        steps = 'send %s din; capture d.syx 2 any din' % self.kit_request()
        proc = type('P', (), {'poll': lambda self: None, 'pid': 98})()
        ran = []
        saved = daemon.DIGIHEALTH, daemon.DIGIEMU, daemon.subprocess.run
        daemon.subprocess.run = lambda cmd, **kw: (ran.append(cmd), subprocess.CompletedProcess(cmd, 0, '  ok\n', ''))[1]
        try:
            daemon.DIGIHEALTH, daemon.DIGIEMU = old, emu
            self.d.emulators[(self.s.sid, 'digitone')] = dict(proc=proc, session=self.s.sid, build='b',
                                                              address='tcp:127.0.0.1:7401')
            self.assertIn('need a digirun.py with --din', daemon.din_refusal('digitone'))
            self.assertIsNone(daemon.din_refusal('rytm'))
            self.assertNotIn('din', daemon.no_steps('digitone'))             # an option, not a step
            with self.assertRaisesRegex(daemon.Refused, 'need a digirun.py with --din'):
                self.d.device_do(self.s, 'digitone', 'emulator', steps)
            daemon.DIGIHEALTH = new
            self.assertIsNone(daemon.din_refusal('digitone'))
            self.assertIsNone(daemon.din_refusal('digitakt'))
            self.assertFalse(self.d.emu_has_din('digitone'))
            with self.assertRaisesRegex(daemon.Refused, "digiemu's tools/usbrun.py has no --din-port"):
                self.d.device_do(self.s, 'digitone', 'emulator', steps)
            with open(os.path.join(emu, 'tools', 'usbrun.py'), 'a') as fh:
                fh.write("ap.add_argument('--din-port', type=int)\n")
            self.assertTrue(self.d.emu_has_din('digitone'))
            with self.assertRaisesRegex(daemon.Refused, 'started without its DIN MIDI port'):
                self.d.device_do(self.s, 'digitone', 'emulator', steps)
            self.d.emulators[(self.s.sid, 'digitone')]['din'] = 'tcp:127.0.0.1:7402'
            ok, line, _ = self.d.device_do(self.s, 'digitone', 'emulator', steps)
            self.assertTrue(ok, line)
            self.assertEqual(ran[-1][2:7], ['--port', 'tcp:127.0.0.1:7401', '--din', 'tcp:127.0.0.1:7402', 'do'])
            ok, _, _ = self.d.device_do(self.s, 'digitone', 'emulator', 'send %s' % self.kit_request())
            self.assertNotIn('--din', ran[-1])                                # only when a step uses it
            with self.assertRaisesRegex(daemon.Refused, 'no DIN interface is in config'):
                self.d.din_args(self.s, 'digitone', 'hardware', ['send x.syx din'])
        finally:
            daemon.DIGIHEALTH, daemon.DIGIEMU, daemon.subprocess.run = saved
            self.d.emulators.pop((self.s.sid, 'digitone'), None)

    @needs_runner
    def test_digitone_din_plans_and_batches(self):
        old, new = os.path.join(TMP, 'dn-din-old'), os.path.join(TMP, 'dn-din-new')
        for root, text in ((old, "ap.add_argument('--port')\n"), (new, "ap.add_argument('--din', default=None)\n")):
            os.makedirs(os.path.join(root, 'tools'), exist_ok=True)
            with open(os.path.join(root, 'tools', 'digirun.py'), 'w') as fh:
                fh.write("'''digirun\n    send FILE\n    capture FILE S\n'''\n" + text)
        plan = os.path.join(TMP, 'dn-din-plan.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nunit = digitone\n[dumps over din]\nsend %s din\ncapture d.syx 2 any din\n'
                     % self.kit_request())
        saved, launch = daemon.DIGIHEALTH, self.d.digiemu_launch
        try:
            daemon.DIGIHEALTH = old
            with self.assertRaisesRegex(daemon.Refused, 'need a digirun.py with --din'):
                self.d.plan_info(plan)
            daemon.DIGIHEALTH = new
            self.assertTrue(self.d.plan_info(plan)['din'])
            ended = []
            self.d.end_emulator = ended.append
            self.d.digiemu_launch = lambda *a, **k: (dict(address='tcp:127.0.0.1:7401'), '')
            proc, addr, why, din = self.d.batch_emulator('digitone', 'b.syx', TMP, 1, din=True)
            self.assertIsNone(proc)
            self.assertIn('no --din-port', why)                              # this digiemu serves no DIN
            self.assertEqual(len(ended), 1)
            self.d.digiemu_launch = lambda *a, **k: (dict(address='tcp:127.0.0.1:7401', din='tcp:127.0.0.1:7402'), '')
            self.assertEqual(self.d.batch_emulator('digitone', 'b.syx', TMP, 1, din=True)[1:],
                             ('tcp:127.0.0.1:7401', None, 'tcp:127.0.0.1:7402'))
            self.assertIsNone(self.d.batch_emulator('digitone', 'b.syx', TMP, 1)[3])
        finally:
            daemon.DIGIHEALTH = saved
            self.d.digiemu_launch = launch
            self.d.__dict__.pop('end_emulator', None)

    def test_digiemu_din_port_on_a_resumed_setup(self):
        emu = os.path.join(TMP, 'dn-din-emu-resume')
        os.makedirs(os.path.join(emu, 'tools'), exist_ok=True)
        with open(os.path.join(emu, 'tools', 'usbrun.py'), 'w') as fh:
            fh.write("ap.add_argument('--din-port', type=int)\n")
        build = os.path.join(TMP, 'dn-resume.syx')
        with open(build, 'wb') as fh:
            fh.write(b'\xf0\xf7')
        work = tempfile.mkdtemp(dir=TMP)
        cmds = []
        proc = type('P', (), {'poll': lambda self: 1, 'pid': 98})()
        saved = daemon.DIGIEMU, daemon.subprocess.Popen
        daemon.DIGIEMU = emu
        daemon.subprocess.Popen = lambda cmd, **kw: (cmds.append(cmd), proc)[1]
        self.d.stop_emulator = lambda e: None
        try:
            with self.assertRaisesRegex(daemon.Refused, 'did not start'):    # the stub never comes up
                self.d.digiemu_launch(build, 1, 'resume-test', work, os.path.join(work, 'firmware'),
                                      started=lambda e: cmds.append(e), setup_key='k1')
        finally:
            daemon.DIGIEMU, daemon.subprocess.Popen = saved
            self.d.__dict__.pop('stop_emulator', None)
        cmd, e = [str(x) for x in cmds[0]], cmds[1]
        self.assertIn('--din-port', cmd)
        self.assertIn('--setup-key', cmd)                                   # resuming a setup snapshot
        self.assertEqual(e['din'], 'tcp:127.0.0.1:%s' % cmd[cmd.index('--din-port') + 1])

    def test_no_stats_build(self):
        build = daemon.sha256(os.path.join(TMP, 'os', 'remote-only.syx'))
        stock = daemon.sha256(os.path.join(TMP, 'os', 'stock.syx'))
        self.s.os_left['rytm'] = ('remote-only.syx', False, build)
        with self.assertRaisesRegex(daemon.Refused, 'no stats command'):
            self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'tap PLAY; stats'})
        self.d.emulators[(self.s.sid, 'rytm')] = {'sha': build}
        try:
            with self.assertRaisesRegex(daemon.Refused, 'no stats command'):
                self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'emulator', 'steps': 'stats'})
        finally:
            del self.d.emulators[(self.s.sid, 'rytm')]
        self.d.check_stats('rytm', build, {'tap', 'shot'}, 'x')         # no stats step: fine
        self.d.check_stats('rytm', stock, {'stats'}, 'x')               # not listed: fine
        self.d.check_stats('rytm', None, {'stats'}, 'x')                # OS unknown: fine

    def test_hardware_flash_needs_emulator_flash(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        img = self.saved['stock'][0]
        build = os.path.join(TMP, 'os', 'test-build.syx')
        with self.assertRaisesRegex(daemon.Refused, 'give over'):
            self.d.t_flash(self.s, {'unit': 'rytm', 'image': img, 'target': 'hardware'})
        with self.assertRaisesRegex(daemon.Refused, 'emulator first'):
            self.d.t_flash(self.s, {'unit': 'rytm', 'image': img, 'target': 'hardware', 'over': build})
        with self.assertRaisesRegex(daemon.Refused, 'emulator first'):
            self.d.t_approve_plan(self.s, {'flashes': [{'unit': 'rytm', 'image': img, 'over': build}],
                                           'purpose': 't'})

    def test_a_flash_pass_is_of_one_transition(self):
        os.makedirs(daemon.STATE, exist_ok=True)
        unit, img = 'rytm', self.saved['stock'][0]
        a, b = os.path.join(TMP, 'os', 'test-build.syx'), os.path.join(TMP, 'os', 'remote-only.syx')
        d, sa, sb = daemon.sha256(img), daemon.sha256(a), daemon.sha256(b)
        # an emulator flash records the OS the emulator ran before it
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, unit)] = dict(proc=proc, build='test-build.syx', sha=sa,
                                                    address='tcp:127.0.0.1:7399')
        self.addCleanup(self.d.emulators.pop, (self.s.sid, unit), None)
        self.d.t_flash(self.s, {'unit': unit, 'image': img, 'target': 'emulator'})
        self.done(self.started[-1][0], 0, 'ok\n')
        self.assertTrue(self.d.flash_pass(unit, d, sa))
        self.assertFalse(self.d.flash_pass(unit, d, sb))           # stock over another build: not gated
        self.assertEqual(self.d.emulators[(self.s.sid, unit)]['sha'], d)
        # on hardware the OS flashed over is `over`, else what this session flashed last
        self.s.os_left[unit] = ('remote-only.syx', False, sb)
        self.assertEqual(self.d.os_on_unit(self.s, unit), sb)
        self.assertEqual(self.d.os_on_unit(self.s, unit, a), sa)
        self.s.os_left[unit] = ('unknown after a failed flash of x.syx', False)
        with self.assertRaisesRegex(daemon.Refused, 'stop and check'):
            self.d.os_on_unit(self.s, unit)
        self.s.os_left.pop(unit)
        # a Digitone/Digitakt firmware check flashes over no OS: it counts whatever was on the unit
        self.d.record_pass(daemon.flash_key('digitone', d), {'image': img, 'unit': 'digitone', 'fwcheck': 'x'})
        self.assertTrue(self.d.flash_pass('digitone', d, sb))
        # a plan pass from before flash keys named the OS: found when its run booted that OS
        run = os.path.join(TMP, 'emu-run-old-flash')
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True, 'flash_sha256': daemon.sha256(b)}, fh)
        self.d.record_pass('oldplankey', {'run_dir': run, 'unit': unit, 'os': d})
        self.assertTrue(self.d.flash_pass(unit, sb, d))
        self.assertFalse(self.d.flash_pass(unit, sb, sa))

    def gate_tools(self):
        """A stand-in analog-emu binary, elkflash package and emulator card, so gate_env knows all
        of them; -> (exe, elkflash file, card)."""
        folder = os.path.join(TMP, 'gate-tools')
        os.makedirs(os.path.join(folder, 'elkflash'), exist_ok=True)
        exe, ef, card = (os.path.join(folder, 'rytm-emu'), os.path.join(folder, 'elkflash', '__init__.py'),
                         os.path.join(folder, 'card.img'))
        for f, body in ((exe, 'emu v1'), (ef, '# elkflash v1'), (card, 'card v1')):
            with open(f, 'w') as fh:
                fh.write(body)
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU, daemon.ELKFLASH = folder, folder
        before = {k: daemon.UNITS['rytm'][k] for k in ('emu_exe', 'emu_card') if k in daemon.UNITS['rytm']}
        daemon.UNITS['rytm'].update(emu_exe='rytm-emu', emu_card=card)

        def back():
            daemon.ANALOG_EMU, daemon.ELKFLASH = saved
            for k in ('emu_exe', 'emu_card'):
                daemon.UNITS['rytm'].pop(k, None)
            daemon.UNITS['rytm'].update(before)
        self.addCleanup(back)
        return exe, ef, card

    def test_a_cached_flash_gate_is_keyed_by_what_it_ran_on(self):
        os.makedirs(daemon.STATE, exist_ok=True)
        exe, ef, card = self.gate_tools()
        unit = 'rytm'
        stock = daemon.sha256(self.saved['stock'][0])
        base = daemon.sha256(os.path.join(TMP, 'os', 'test-build.syx'))           # the rest OS
        other = daemon.sha256(os.path.join(TMP, 'os', 'remote-only.syx'))
        # only between fixed OS files (stock, rest)
        self.assertEqual(self.d.fixed_pass(unit, None, stock, other), (None, None))
        self.assertEqual(self.d.fixed_pass(unit, None, stock, base), (None, 'no cached pass of this transition'))
        lines = []
        self.d.record_fixed(unit, None, stock, base, {'image': 'stock.syx'}, False, lines)
        self.assertIn('not recorded as a cached flash gate', lines[-1])
        self.assertEqual(self.d.fixed_pass(unit, None, stock, base)[0], None)
        self.d.record_fixed(unit, None, stock, base, {'image': 'stock.syx'}, True, lines)
        self.assertIn('recorded as the cached flash gate', lines[-1])
        self.assertTrue(self.d.fixed_pass(unit, None, stock, base)[0])
        self.assertEqual(self.d.fixed_pass(unit, None, base, stock), (None, 'no cached pass of this transition'))
        # each part of what it ran on: changed, the pass no longer counts
        for f, what in ((exe, 'the emulator binary'), (ef, 'elkflash'), (card, 'the emulator card')):
            with open(f, 'a') as fh:
                fh.write(' and a change')
            e, why = self.d.fixed_pass(unit, None, stock, base)
            self.assertIsNone(e)
            self.assertIn('no longer counts: %s changed' % what, why)
            self.d.record_fixed(unit, None, stock, base, {'image': 'stock.syx'}, True)
            self.assertTrue(self.d.fixed_pass(unit, None, stock, base)[0])
        saved = daemon.FLASH_GATE
        daemon.FLASH_GATE = saved + 1
        self.addCleanup(setattr, daemon, 'FLASH_GATE', saved)
        self.assertIn('FLASH_GATE changed', self.d.fixed_pass(unit, None, stock, base)[1])
        # with no elkflash to hash, nothing is cached
        daemon.ELKFLASH = os.path.join(TMP, 'no-such-elkflash')
        self.assertIn('elkflash is not found', self.d.fixed_pass(unit, None, stock, base)[1])

    def test_an_emulator_flash_is_cached_only_on_a_clean_emulator(self):
        os.makedirs(daemon.STATE, exist_ok=True)
        self.gate_tools()
        unit, img = 'rytm', self.saved['stock'][0]
        d, base = daemon.sha256(img), daemon.sha256(os.path.join(TMP, 'os', 'test-build.syx'))
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.addCleanup(self.d.emulators.pop, (self.s.sid, unit), None)
        for history, card_clean, cached in (([dict(what='plan M1', taints=False)], True, False),
                                            ([], False, False), ([], True, True)):
            forget_passes()
            ran = [h['what'] for h in history]
            self.d.emulators[(self.s.sid, unit)] = dict(proc=proc, build='test-build.syx', sha=base, history=history,
                                                        card_clean=card_clean, address='tcp:127.0.0.1:7399')
            self.d.t_flash(self.s, {'unit': unit, 'image': img, 'target': 'emulator'})
            self.done(self.started[-1][0], 0, 'ok\n')
            self.assertTrue(self.d.flash_pass(unit, d, base))                 # the plain pass, as before
            self.assertEqual(self.d.flash_pass(unit, d, base)['after'], ran)
            self.assertEqual(bool(self.d.fixed_pass(unit, None, d, base)[0]), cached, (history, card_clean))

    def test_the_go_says_how_each_fixed_flash_is_gated(self):
        os.makedirs(daemon.STATE, exist_ok=True)
        self.gate_tools()
        unit, img, build = 'rytm', self.saved['stock'][0], os.path.join(TMP, 'os', 'test-build.syx')
        d, base = daemon.sha256(img), daemon.sha256(build)
        self.d.record_pass(daemon.flash_key(unit, d, base), {'image': img, 'unit': unit, 'over': base, 'after': []})
        go = {'flashes': [{'unit': unit, 'image': img, 'over': build}], 'purpose': 't'}
        body = '\n'.join(self.d.t_approval_text(self.s, go))
        self.assertIn("gate: gated in this run's order (no cached pass of this transition)", body)
        self.d.record_fixed(unit, None, d, base, {'image': img, 'log': 'elkflash.log'}, True)
        body = '\n'.join(self.d.t_approval_text(self.s, go))
        self.assertRegex(body, r'gate: cached pass elkflash.log \(.+\), key matches')
        # a flash that is not between fixed OS files says nothing new
        other = os.path.join(TMP, 'os', 'remote-only.syx')
        self.d.record_pass(daemon.flash_key(unit, d, daemon.sha256(other)), {'image': img, 'unit': unit})
        body = '\n'.join(self.d.t_approval_text(self.s, {'flashes': [{'unit': unit, 'image': img, 'over': other}],
                                                         'purpose': 't'}))
        self.assertNotIn('gate:', body)
        # after a plan that leaves boot state changed, only a pass run after that plan counts
        boot = {unit: (['/mods/active'], 'M1')}
        with self.assertRaisesRegex(daemon.Refused, 'flashes after M1, which leaves /mods/active changed'):
            self.d.gate_line(unit, None, d, base, {'after': []}, boot, 'stock.syx')
        self.assertIn("gated in this run's order, after M1",
                      self.d.gate_line(unit, None, d, base, {'after': ['plan M1']}, boot, 'stock.syx'))
        self.assertIn('cached pass', self.d.gate_line(unit, None, d, base, {'after': []}, {unit: ([], None)}, 'x'))

    @needs_runner
    def test_a_fixed_flash_plan_after_a_mods_plan_gates_in_run_order(self):
        os.makedirs(daemon.STATE, exist_ok=True)
        self.gate_tools()
        folder = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(folder, 'a.elemod'), 'wb') as fh:
            fh.write(b'mod')
        m1, m2 = os.path.join(folder, 'm1.txt'), os.path.join(folder, 'm2.txt')
        for path, name, body in ((m1, 'M1', 'mods-put "~T BASE" a.elemod\nmods-active "~T BASE/a.elemod"\n'),
                                 (m2, 'M2', 'mods-active restore\nmods-remove "~T BASE"\n')):
            with open(path, 'w') as fh:
                fh.write('format = 1\nname = %s\nunit = rytm\nrefs = %s\n\n[start]\nexpect-screen %s-s\n\n'
                         '[mods]\nsay proves setup: mods\n%s' % (name, os.path.join(folder, name), name, body))
        flash = os.path.join(PLANS, 'menus-flash.txt')
        infos = [self.d.plan_info(p) for p in (m1, m2, flash)]
        for info in infos:
            self.fake_pass(info)
        fi = infos[2]
        with self.assertRaisesRegex(daemon.Refused, 'flashes after M1, which leaves /mods/active; ~T BASE in /mods'):
            self.d.go_request(self.s, {'plans': [m1, flash]})
        run = self.d.passes()[fi['key']]['run_dir']
        self.d.record_pass(fi['key'], {'run_dir': run, 'after': ['plan M1']})
        _items, body = self.d.go_request(self.s, {'plans': [m1, flash]})
        self.assertIn("gate: gated in this run's order, after M1", body)
        # M2 puts back what M1 changed: a cached pass counts again after it
        _items, body = self.d.go_request(self.s, {'plans': [m1, m2, flash]})
        self.assertIn("gate: gated in this run's order (no cached pass of this transition)", body)
        self.d.record_fixed('rytm', fi['key'], fi['flash_sha'], fi['os_sha'], {'run_dir': run}, True)
        _items, body = self.d.go_request(self.s, {'plans': [m1, m2, flash]})
        self.assertRegex(body, r'gate: cached pass %s \(.+\), key matches' % re.escape(run))

    @needs_runner
    def test_the_plan_key_names_the_os_it_runs_on(self):
        plan = os.path.join(PLANS, 'stock-restore.txt')
        other = os.path.join(PLANS, 'stock-restore-2.txt')
        with open(other, 'w', encoding='utf-8') as fh:
            fh.write(read(plan).replace('os = ../os/test-build.syx', 'os = ../os/remote-only.syx'))
        self.addCleanup(os.remove, other)
        a, b = self.d.plan_info(plan), self.d.plan_info(other)
        self.assertEqual(a['steps'], b['steps'])
        self.assertNotEqual(a['key'], b['key'])                    # same steps, stock back over two builds
        self.assertEqual(a['old_key'], b['old_key'])
        self.assertEqual(a['os_sha'], daemon.sha256(os.path.join(TMP, 'os', 'test-build.syx')))
        # a pass recorded before the key named the OS still counts, for the OS its run booted
        run = os.path.join(TMP, 'emu-run-old-key')
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True, 'flash_sha256': a['flash_sha']}, fh)
        self.d.record_pass(a['old_key'], {'run_dir': run, 'unit': 'rytm', 'os': a['os_sha']})
        self.assertTrue(self.d.plan_pass(a))
        self.assertFalse(self.d.plan_pass(b))
        # the twins carry the os setting with an absolute path, so they share the key
        twin = self.d.twin(a, False, self.s.sid)
        self.assertIn('os = %s' % a['os_file'], read(twin))
        self.assertEqual(self.d.plan_info(twin)['key'], a['key'])
        # on hardware, a session that left another OS on the unit is refused before the go is used
        self.fake_pass(b)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        self.s.os_left['rytm'] = ('test-build.syx', False, a['os_sha'])
        self.addCleanup(self.s.os_left.pop, 'rytm', None)
        with self.assertRaisesRegex(daemon.Refused, 'this session left test-build.syx'):
            self.d.t_run_plan(self.s, {'plan': other, 'target': 'hardware', 'approval': 'x'})

    def test_no_config_means_tools_off(self):
        cfg = daemon.load_config(os.path.join(TMP, 'none.toml'))
        self.assertIsNone(cfg['analoghealth'])
        self.assertTrue(os.path.isfile(cfg['obtr']))      # Total Recall is built in
        self.assertTrue(cfg['units']['rytm']['evidence'].endswith(os.path.join('elkbench', 'rytm', 'runs')))
        self.assertEqual(cfg['person'], 'the person at this PC')
        with self.assertRaisesRegex(daemon.Refused, 'set tools.obtr'):
            daemon.need(None, 'obtr', 'Total Recall')

    def test_engine_needs_all_three(self):
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)
        with self.assertRaisesRegex(daemon.Refused, 'claim a4 first' if daemon.WINDOWS else 'Overbridge Engine'):
            self.d.t_recall_take(self.s, {'unit': 'rytm'})

    def engine_stubs(self):
        """Total Recall without the Engine: obtr never runs (self.d.start is stubbed), claims are
        taken as held, and the platform check passes on Linux too."""
        saved = daemon.WINDOWS, daemon.OBTR
        daemon.WINDOWS, daemon.OBTR = True, os.path.abspath(__file__)
        self.d.check_hardware = lambda s, units: None
        self.addCleanup(lambda: setattr(daemon, 'WINDOWS', saved[0]) or setattr(daemon, 'OBTR', saved[1]))

    def take(self, s, unit, name, data=b'image'):
        """recall_take as obtr would end it: the image, its .json from save_meta, exit 0."""
        self.d.t_recall_take(s, {'unit': unit, 'name': name})
        job, cmd = self.started[-1]
        out = cmd[cmd.index('take') + 1]
        with open(out, 'wb') as fh:
            fh.write(data)
        with open(os.path.splitext(out)[0] + '.json', 'w') as fh:
            json.dump({'session': 12345, 'total': len(data), 'name': name}, fh)
        self.done(job, 0, 'ok: took %d bytes' % len(data))
        return out, job

    def restore(self, s, unit, img, token):
        return self.d.t_recall_restore(s, {'unit': unit, 'image': img, 'approval': token})

    def test_restore_of_this_runs_take(self):
        self.engine_stubs()
        args = dict(purpose='test', recall_restores=[{'unit': 'rytm', 'take': 'tr09'}])
        out = self.d.t_approval_text(self.s, args)
        body = '\n'.join(out)
        self.assertIn("of the image recall_take 'tr09' writes in this run: tr09.bin", body)
        self.assertIn("ungated: Total Recall can't run in the emulator", body)
        with self.assertRaisesRegex(daemon.Refused, 'bare file name'):
            self.d.t_approval_text(self.s, dict(args, recall_restores=[{'unit': 'rytm', 'take': 'a/b'}]))
        with self.assertRaisesRegex(daemon.Refused, 'image or a take, not both'):
            self.d.t_approval_text(self.s, dict(args, recall_restores=[
                {'unit': 'rytm', 'take': 'tr09', 'image': __file__}]))
        token = self.approve(recall_restores=[{'unit': 'rytm', 'take': 'tr09.bin'}])
        self.assertTrue(token.startswith('ap-'), token)
        img = os.path.join(self.s.folder('rytm'), 'tr09.bin')

        # before the take: no file, then a file nobody's take under the go wrote
        with self.assertRaisesRegex(daemon.Refused, 'no image'):
            self.restore(self.s, 'rytm', img, token)
        with open(img, 'wb') as fh:
            fh.write(b'planted')
        with open(img[:-4] + '.json', 'w') as fh:
            fh.write('{}')
        with self.assertRaisesRegex(daemon.Refused, 'not that one'):
            self.restore(self.s, 'rytm', img, token)
        # a take refuses to overwrite a file already there
        with self.assertRaisesRegex(daemon.Refused, 'already in this session'):
            self.d.t_recall_take(self.s, {'unit': 'rytm', 'name': 'tr09'})
        os.remove(img)
        os.remove(img[:-4] + '.json')

        out, job = self.take(self.s, 'rytm', 'tr09')
        self.assertEqual(os.path.normcase(out), os.path.normcase(img))
        self.assertTrue(any('now covers this file' in l for l in job.lines), job.lines)
        # a second take under the bound name is refused before obtr runs
        n = len(self.started)
        os.rename(img, img + '.away')       # even with the file gone, the binding refuses
        with self.assertRaisesRegex(daemon.Refused, 'already bound its restore'):
            self.d.t_recall_take(self.s, {'unit': 'rytm', 'name': 'tr09.bin'})
        self.assertEqual(len(self.started), n)
        os.rename(img + '.away', img)

        # altered after the take, then another unit
        with open(img, 'ab') as fh:
            fh.write(b'!')
        with self.assertRaisesRegex(daemon.Refused, 'not that one'):
            self.restore(self.s, 'rytm', img, token)
        with open(img, 'wb') as fh:
            fh.write(b'image')
        with self.assertRaisesRegex(daemon.Refused, 'does not cover'):
            self.restore(self.s, 'a4', img, token)
        # a copy elsewhere, same bytes: not the bound path
        other = os.path.join(TMP, 'tr09.bin')
        shutil.copy(img, other)
        shutil.copy(img[:-4] + '.json', other[:-4] + '.json')
        with self.assertRaisesRegex(daemon.Refused, 'does not cover'):
            self.restore(self.s, 'rytm', other, token)

        self.assertEqual(self.restore(self.s, 'rytm', img, token), ['running'])
        cmd = self.started[-1][1]
        self.assertEqual(cmd[cmd.index('restore') + 1], img)
        with self.assertRaisesRegex(daemon.Refused, 'has run; a new run needs a new go'):
            self.restore(self.s, 'rytm', img, token)

    def test_restore_take_is_this_sessions(self):
        self.engine_stubs()
        token = self.approve(recall_restores=[{'unit': 'rytm', 'take': 'mine'}])
        other = daemon.Session('other-session', os.getpid(), TMP)     # its own run folder
        theirs, job = self.take(other, 'rytm', 'mine')
        self.assertFalse(any('now covers' in l for l in job.lines), job.lines)   # their take binds no go of ours
        with self.assertRaisesRegex(daemon.Refused, 'does not cover'):
            self.restore(self.s, 'rytm', theirs, token)
        with self.assertRaisesRegex(daemon.Refused, 'another session'):
            self.restore(other, 'rytm', theirs, token)
        # a take made before the go does not bind it either
        self.d.approvals.clear()
        early, _ = self.take(self.s, 'rytm', 'early')
        token = self.approve(recall_restores=[{'unit': 'rytm', 'take': 'early'}])
        with self.assertRaisesRegex(daemon.Refused, 'not that one'):
            self.restore(self.s, 'rytm', early, token)

    def test_restore_by_sha_still_works(self):
        self.engine_stubs()
        img, _ = self.take(self.s, 'rytm', 'plain')
        self.assertIn('TOTAL RECALL RESTORE plain.bin on rytm', '\n'.join(self.d.t_approval_text(
            self.s, dict(purpose='test', recall_restores=[{'unit': 'rytm', 'image': img}]))))
        token = self.approve(recall_restores=[{'unit': 'rytm', 'image': img}])
        self.assertEqual(self.restore(self.s, 'rytm', img, token), ['running'])
        with self.assertRaisesRegex(daemon.Refused, 'has run'):
            self.restore(self.s, 'rytm', img, token)

    def test_batch_rules(self):
        img = self.saved['stock'][0]
        for a, why in (({'image': img, 'unit': 'rytm'}, 'variants is a list'),
                       ({'image': img, 'plan': 'p', 'variants': [{}]}, 'give plan .* or image'),
                       ({'image': img, 'unit': 'rytm', 'variants': [{}]}, 'variant 1: build'),
                       ({'image': img, 'unit': 'digitone', 'build': img, 'variants': [{}]}, 'tools.digiemu'),
                       ({'image': img, 'unit': 'rytm', 'build': img, 'variants': [{'name': 'x'}, {'name': 'x'}]},
                        'names must differ'),
                       ({'image': img, 'unit': 'rytm', 'build': img, 'variants': [{}], 'parallel': 9}, 'parallel 1-8')):
            with self.assertRaisesRegex(daemon.Refused, why):
                self.d.t_batch(self.s, a)

    def test_gate_batch_rules(self):
        img = self.saved['stock'][0]
        for a, why in (({'plans': ['p']}, 'plans .* is for a gate batch'),
                       ({'gate': True, 'plans': ['p'], 'plan': 'q'}, 'not both'),
                       ({'gate': True, 'plans': ['p'], 'runs': 3}, 'each plan once'),
                       ({'gate': True, 'image': img, 'unit': 'rytm'}, 'a gate batch runs plans'),
                       ({'gate': True, 'variants': [{}]}, 'a gate batch takes plans'),
                       ({'gate': True, 'plans': ['p'] * 17}, 'a gate batch takes plans: a list of 1-16')):
            with self.assertRaisesRegex(daemon.Refused, why):
                self.d.t_batch(self.s, a)

    def test_audio_waits(self):
        steps = [('play', ['tap PLAY', 'wait 30 audio  # hear the pattern', 'wait 2', 'tap STOP']),
                 ('quiet', ['wait 1'])]
        self.assertTrue(daemon.is_audio_wait('wait 8 AUDIO'))
        self.assertFalse(daemon.is_audio_wait('wait 8'))
        self.assertFalse(daemon.is_audio_wait('# wait 8 audio'))
        self.assertEqual(daemon.audio_waits(steps), ['[play] wait 30 audio'])
        short = daemon.emulator_steps(steps)
        self.assertEqual(short[0][1][1].split('#')[0].strip(), 'wait %g' % daemon.AUDIO_WAIT_EMULATOR)
        self.assertEqual(short[0][1][2:], ['wait 2', 'tap STOP'])
        self.assertEqual(short[1], steps[1])

    @needs_runner
    def test_audio_waits_short_in_emulator_twins_only(self):
        plan = os.path.join(PLANS, 'audio-wait.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(os.path.join(PLANS, 'menus.txt')).replace('[analoghealth answers]',
                                                                    '[listen]\ntap PLAY\nwait 30 audio\ntap STOP\n\n'
                                                                    '[analoghealth answers]'))
        info = self.d.plan_info(plan)
        self.assertEqual(info['audio_waits'], ['[listen] wait 30 audio'])
        import testplan
        waits = lambda p: [l.split('#')[0].strip() for n, ls in testplan.parse(p)[1] if n == 'listen'
                           for l in ls if l.startswith('wait')]
        self.assertEqual(waits(plan), ['wait 30 audio'])                       # the unit waits in full
        self.assertEqual(waits(self.d.twin(info, False, self.s.sid)), ['wait 0.5'])
        work = tempfile.mkdtemp(dir=TMP)
        self.assertEqual(waits(self.d.batch_plan(info, work, 'batch run 1')), ['wait 0.5'])
        self.assertEqual(self.d.plan_info(plan)['key'], info['key'])           # a pass vouches for the plan
        self.assertEqual(testplan.parse(self.d.twin(info, False, self.s.sid))[0]['name'], info['name'])

    @needs_runner
    def test_gate_batch(self):
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP              # configured: the runs are stand-ins
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        text = read(os.path.join(PLANS, 'menus.txt'))
        plans = []
        for name in ('gate-a', 'gate-b'):
            plans.append(os.path.join(PLANS, name + '.txt'))
            with open(plans[-1], 'w', encoding='utf-8') as fh:
                fh.write(text.replace('name = menus', 'name = ' + name).replace('out = runs', 'out = runs-' + name)
                         + '\n[%s]\nwait 0.1\n' % name)            # steps differ, so keys differ
        self.d.emu_has_snapshots = lambda unit: False
        self.d.batch_emulator = lambda unit, build, work, minutes, snapshot=None, din=False, **kw: (
            None, 'tcp:127.0.0.1:7001', None, None)
        projects = {'after': {121: ('~T A', 'a')}}
        self.d.saved_projects = lambda addr, folder: projects['after'] if folder.endswith('after') else {121: ('~T A', 'a')}
        ran = []

        def run(cmd, **kw):                 # analogrun run PLAN: a passing run in the plan's out folder
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            d = os.path.join(out, 'run-%d' % len(ran))
            os.makedirs(d)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            ran.append(twin)
            return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (3 steps, 1 s) - %s\n' % d, '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)

        def gate(**a):
            out = self.d.t_batch(self.s, {'gate': True, 'plans': plans, 'build': build, **a})
            if not out[0].startswith('running'):
                return out
            return self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        res = gate()
        self.assertTrue(res[0].startswith('done: '), res)
        self.assertIn('2 of 2 plan(s) passed and recorded', res[1])
        self.assertEqual(len(ran), 2)
        for p in plans:
            info = self.d.plan_info(p)
            ep = self.d.find_pass(info['key'])
            self.assertEqual((ep['os'], ep['start']), (daemon.sha256(build), 'a fresh emulator'))
            self.assertIn(os.path.join(os.path.dirname(p), 'runs-' + info['name'], 'emu-'), ep['run_dir'])
        # nothing changed: nothing runs again
        out = gate()
        self.assertTrue(out[0].startswith('ok: nothing to gate'), out)
        self.assertEqual(len([l for l in out if l.startswith('kept: ')]), 2)
        self.assertEqual(len(ran), 2)
        # one plan changed: only that one runs
        with open(plans[1], 'a', encoding='utf-8') as fh:
            fh.write('\n[one more]\nwait 1\n')
        res = gate()
        self.assertIn('1 of 1 plan(s) passed', res[1])
        self.assertTrue(any(l.startswith('kept: gate-a') for l in res), res)
        self.assertEqual(len(ran), 3)
        # another build: both run again
        res = gate(build=os.path.join(TMP, 'os', 'stock.syx'))
        self.assertIn('2 of 2', res[1])
        # a write outside the plan's slots fails the run and records nothing
        projects['after'] = {121: ('~T A', 'a'), 5: ('MINE', 'b')}
        forget_passes()
        res = gate()
        self.assertTrue(res[0].startswith('fail: '), res)
        self.assertIn("write outside the plan's slots: project 5 added", '\n'.join(res))
        self.assertIsNone(self.d.find_pass(self.d.plan_info(plans[0])['key']))

    def sample(self, name, unit='rytm'):
        """A sample plan in tests/plans for `unit`: the Rytm's as it is; another unit's a copy
        beside it with its own unit and out folder (runs-<unit>), so the two never share runs."""
        path = os.path.join(PLANS, name)
        if unit == 'rytm':
            return path
        copy = os.path.join(PLANS, '%s-%s.txt' % (name[:-4], unit))
        with open(copy, 'w', encoding='utf-8') as fh:
            fh.write(read(path).replace('unit = rytm\n', 'unit = %s\n' % unit, 1).replace(
                'out = runs\n', 'out = runs-%s\n' % unit, 1))
        return copy

    def with_starts(self, unit='rytm'):
        """Stand-in built-in starts (dirty, occupied, testslot, testslot-cleared) of `unit` for one test."""
        folder = os.path.join(TMP, 'starts-%d' % len(os.listdir(TMP)))
        os.makedirs(os.path.join(folder, unit))
        for name in ('dirty', 'occupied', 'testslot', 'testslot-cleared'):
            with open(os.path.join(folder, unit, name + '.txt'), 'w', encoding='utf-8') as fh:
                fh.write('format = 1\nname = start %s\nunit = %s\nemulator = yes\n\n[%s]\nwait 0.1\n'
                         % (name, unit, name))
        saved = daemon.STARTS
        daemon.STARTS = folder
        self.addCleanup(setattr, daemon, 'STARTS', saved)
        return folder

    @needs_runner
    def test_contrast_and_start_runs(self, unit='rytm'):
        """Proposal A and B: a gate runs each plan from the built-in starts too; a run from a start
        passes, or stops in the section its contrast names; the go needs them all."""
        self.with_starts(unit)
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        text = read(self.sample('menus.txt', unit)).replace('name = menus', 'name = contrasted').replace(
            'out = runs', 'out = runs-contrasted')
        plan = os.path.join(PLANS, 'contrasted.txt')
        # no contrast on the start check: refused where the unit has built-in starts
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text)
        out = self.d.t_check_plan(self.s, {'plans': [plan]})
        self.assertIn('[start] has no contrast', '\n'.join(out))
        self.assertIn('no run from start dirty (must pass) yet', '\n'.join(out))
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('tap GLOBAL\n', 'say contrast occupied, testslot: the global menu differs\ntap GLOBAL\n'))
        info = self.d.plan_info(plan)
        self.assertEqual(info['check']['errors'], [])
        self.assertEqual(daemon.starts_needed(info), {'dirty': None, 'occupied': 'start', 'testslot': 'start'})
        self.d.emu_has_snapshots = lambda unit: False          # each start is built in its run
        self.d.batch_emulator = lambda unit, build, work, minutes, snapshot=None, din=False, **kw: (
            None, 'tcp:127.0.0.1:7001', None, None)
        self.d.saved_projects = lambda addr, folder: {121: ('~T A', 'a')}
        ran, behave = [], {}

        def run(cmd, **kw):
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            if 'start ' in twin.splitlines()[0]:            # a start plan: builds its state
                ran.append(('start', out))
                os.makedirs(out, exist_ok=True)
                with open(os.path.join(out, 'summary.json'), 'w') as fh:
                    json.dump({'emulator': True, 'pass': True}, fh)
                return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % out, '')
            start = next((st for st in ('dirty', 'occupied', 'testslot') if out.endswith('-' + st)), 'main')
            stop = behave.get(start)
            d = os.path.join(out, 'run-%d' % len(ran))
            os.makedirs(d)
            steps = [{'step': 'start', 'result': 'FAIL' if stop == 'start' else 'ok', 'detail': 'differs'}]
            steps.append({'step': 'project menu', 'result': 'FAIL' if stop == 'project menu' else 'ok', 'detail': 'x'})
            ok = not stop
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': ok, 'steps': steps}, fh)
            ran.append((start, d))
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, 'x on the emulator: %s (3 steps, 1 s) - %s\n'
                                               % ('PASS' if ok else 'FAIL', d), '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)

        def gate():
            out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan], 'build': build})
            if not out[0].startswith('running'):
                return out
            return self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        # occupied passes too: its contrast is not seen to fail, so nothing about it is recorded
        behave.update(testslot='start', dirty=None, occupied=None)
        res = gate()
        text = '\n'.join(res)
        self.assertTrue(res[0].startswith('fail: '), res)
        self.assertIn('1 of 1 plan(s) passed and recorded as their emulator pass; 2 of 3 start run(s)', text)
        self.assertIn("contrasted @occupied: FAIL: passed, so [start] cannot tell this start apart", text)
        self.assertIn('contrasted @testslot: stopped in [start] as its contrast says: differs', text)
        with self.assertRaisesRegex(daemon.Refused, r'no emulator run from start occupied \(must stop in \[start\]\)'):
            self.d.go_request(self.s, {'plans': [plan]})
        # stopping earlier than its section does not count either
        behave.update(occupied='project menu')
        new = read(plan).replace('say contrast occupied, testslot:', 'say contrast testslot:').replace(
            'say proves works: YES', 'say contrast occupied: the menu differs\nsay proves works: YES')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(new)
        behave.update(occupied='start')
        res = gate()
        self.assertIn('stopped in [start] before [project menu]', '\n'.join(res))
        behave.update(occupied='project menu')
        res = gate()
        text = '\n'.join(res)
        self.assertTrue(res[0].startswith('done: '), res)
        items, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('start dirty: passed', body)
        self.assertIn('start occupied: stopped in [project menu] as its contrast says', body)
        self.assertIn('contrast: from occupied it stops in [project menu] (the menu differs)', body)
        # nothing changed: nothing runs again
        n = len(ran)
        out = gate()
        self.assertTrue(out[0].startswith('ok: nothing to gate'), out)
        self.assertEqual(len(ran), n)

    @needs_runner
    def test_gate_runs_a_power_cycle_plans_start_runs(self, unit='rytm'):
        """A gate batch runs a power-cycle plan's start runs, each up to its first power cycle, and
        records them; its own pass comes from run_plan, and the go then takes the plan."""
        self.with_starts(unit)
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        # the plan names its OS (os =): the gate boots that file, with no build given
        build = os.path.join(TMP, 'os', 'test-build.syx')
        plan = os.path.join(PLANS, 'pc-contrasted.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(self.sample('power-cycle.txt', unit)).replace(
                'name = power cycle', 'name = pc contrasted\nos = %s' % build).replace('out = runs', 'out = runs-pc').replace(
                'tap GLOBAL\nexpect-screen global-menu 2\ntap NO\n',
                'tap GLOBAL\nsay contrast fresh, dirty, occupied: the menu differs\nexpect-screen global-menu 2\ntap NO\n', 1))
        self.addCleanup(os.remove, plan)
        info = self.d.plan_info(plan)
        self.assertEqual(info['check']['errors'], [])
        self.assertEqual(daemon.starts_needed(info), {'dirty': 'start', 'occupied': 'start', 'fresh': 'start'})
        self.d.emu_has_snapshots = lambda unit: False
        booted = []

        def emu(unit, build, work, minutes, snapshot=None, din=False, **kw):
            booted.append(build)
            return None, 'tcp:127.0.0.1:7001', None, None
        self.d.batch_emulator = emu
        self.d.saved_projects = lambda addr, folder: {121: ('~T A', 'a')}
        twins = []

        def run(cmd, **kw):
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            os.makedirs(out, exist_ok=True)
            if 'start ' in twin.splitlines()[0]:
                with open(os.path.join(out, 'summary.json'), 'w') as fh:
                    json.dump({'emulator': True, 'pass': True}, fh)
                return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % out, '')
            twins.append(twin)
            d = os.path.join(out, 'run-%d' % len(twins))
            os.makedirs(d)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': False,
                           'steps': [{'step': 'start', 'result': 'FAIL', 'detail': 'differs'}]}, fh)
            return subprocess.CompletedProcess(cmd, 1, 'x on the emulator: FAIL (3 steps, 1 s) - %s\n' % d, '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan]})
        self.assertTrue(out[0].startswith('running'), out)
        self.assertIn('its own pass comes from run_plan target emulator', '\n'.join(out))
        res = self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        text = '\n'.join(res)
        self.assertTrue(res[0].startswith('done: '), res)
        self.assertIn('0 of 0 plan(s) passed and recorded as their emulator pass; 3 of 3 start run(s)', text)
        self.assertEqual(set(booted), {build})
        self.assertEqual(len(twins), 3)                        # no main run: it would power cycle
        for t in twins:
            self.assertNotIn('power-cycle', t)
            self.assertNotIn('after the power cycle', t)
            self.assertNotIn('expect-screen global-menu 2\n', t.split('[kept]')[1])
            self.assertIn('[start]', t)
        # the go wants the plan's own pass, which run_plan records
        with self.assertRaisesRegex(daemon.Refused, 'no passing emulator run'):
            self.d.go_request(self.s, {'plans': [plan]})
        self.fake_pass(self.d.plan_info(plan))
        _, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('start fresh: stopped in [start] as its contrast says', body)
        self.assertIn('POWER CYCLE BY HAND', body)
        # again: the start runs stand, nothing runs
        out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan]})
        self.assertTrue(out[0].startswith('ok: nothing to gate'), out)
        self.assertEqual(len(twins), 3)

    @needs_runner
    def test_a_start_snapshot_is_built_once(self, unit='rytm'):
        """With snapshots, a built-in start is built once per build and start plan, then resumed."""
        folder = self.with_starts(unit)
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        build = os.path.join(TMP, 'os', 'test-build.syx')
        booted = []

        class Stdin:
            def __init__(self, log, live):
                self.log, self.live = log, live

            def write(self, b):
                with open(self.live, 'wb') as fh:
                    fh.write(b'snapshot')
                with open(self.log, 'a') as fh:
                    fh.write('saved %s\n' % self.live)

            def flush(self):
                pass

        def emu(unit, build, work, minutes, snapshot=None, din=False, **kw):
            booted.append(snapshot)
            log = os.path.join(work, 'emulator.log')
            open(log, 'w').close()
            proc = type('P', (), {'stdin': Stdin(log, snapshot), 'terminate': lambda self: None,
                                  'wait': lambda self, t: 0})()
            return proc, 'tcp:127.0.0.1:7002', None, None
        self.d.batch_emulator = emu
        self.d.start_steps = lambda s, unit, v, addr, work, minutes: None
        out = os.path.join(TMP, 'start-snap')
        os.makedirs(out, exist_ok=True)
        v = dict(start='dirty', build=build, start_plan=os.path.join(folder, unit, 'dirty.txt'))
        self.assertIsNone(self.d.batch_start(self.s, unit, v, 5, out))
        self.assertTrue(os.path.isfile(v['start_store']) and len(booted) == 1)
        w = dict(v)
        del w['start_store']
        self.assertIsNone(self.d.batch_start(self.s, unit, w, 5, out))
        self.assertEqual((w['start_store'], len(booted)), (v['start_store'], 1))     # resumed, not rebuilt
        with open(v['start_plan'], 'a') as fh:                                          # a changed start: rebuilt
            fh.write('wait 0.2\n')
        x = dict(start='dirty', build=build, start_plan=v['start_plan'])
        self.assertIsNone(self.d.batch_start(self.s, unit, x, 5, out))
        self.assertNotEqual(x['start_store'], v['start_store'])
        self.assertEqual(len(booted), 2)

    def test_contrast_fresh_leaves_the_pass_to_run_plan(self):
        """A plan whose start check stops on a fresh emulator (a readback after another plan) gets
        no main run in a gate: only its starts."""
        self.with_starts()
        plan = os.path.join(PLANS, 'readback.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = readback\nunit = rytm\nrefs = refs/menus\n\n[start]\ntap GLOBAL\n'
                     'say contrast fresh, dirty, occupied: a default project has no kept value\n'
                     'expect-screen global-menu 2\n')
        info = self.d.plan_info(plan)
        self.assertEqual(info['check']['errors'], [])
        self.assertEqual(daemon.starts_needed(info), {'fresh': 'start', 'dirty': 'start', 'occupied': 'start'})

    @needs_runner
    def test_a_start_builds_on_a_base_with_data_steps(self, unit='rytm'):
        """A start file may build on another start (`base`) and run data store steps (`data`)
        between its base and its own sections; loops and bad steps are refused."""
        folder = self.with_starts(unit)
        here = os.path.join(folder, unit)
        with open(os.path.join(here, 'backup.bin'), 'wb') as fh:
            fh.write(b'project')
        cleared = os.path.join(here, 'cleared.txt')
        with open(cleared, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = start cleared\nunit = %s\nemulator = yes\nbase = testslot\n'
                     'data = clear /projects/121; put /projects/122 backup.bin\n\n[shot]\nshot x.png\n' % unit)
        chain = daemon.start_chain(unit, 'cleared')
        self.assertEqual([c[0] for c in chain], ['testslot', 'cleared'])
        self.assertEqual(chain[0][2], [])
        self.assertEqual(chain[1][2], [('clear', '/projects/121', None),
                                       ('put', '/projects/122', os.path.join(here, 'backup.bin'))])
        # the build: the base's plan, then the data steps, then the start's own sections
        calls = []

        def run(cmd, **kw):
            if 'data' in cmd:
                calls.append(('data', cmd[cmd.index('data') + 1], cmd[cmd.index('data') + 2]))
                return subprocess.CompletedProcess(cmd, 0, 'ok\n', '')
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            calls.append(('plan', re.search(r'^include = (.+)$', twin, re.M).group(1)))
            os.makedirs(out, exist_ok=True)
            with open(os.path.join(out, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % out, '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        work = os.path.join(TMP, 'start-chain')
        self.assertIsNone(self.d.start_steps(self.s, unit, dict(start='cleared', start_chain=chain),
                                             'tcp:127.0.0.1:7003', work, 5))
        self.assertEqual(calls, [('plan', os.path.join(here, 'testslot.txt')), ('data', 'clear', '/projects/121'),
                                 ('data', 'put', '/projects/122'), ('plan', cleared)])
        # the snapshot key follows the base's text too
        build = os.path.join(TMP, 'os', 'test-build.syx')
        k1 = self.d.start_key(unit, build, chain)
        with open(os.path.join(here, 'testslot.txt'), 'a') as fh:
            fh.write('wait 0.2\n')
        self.assertNotEqual(k1, self.d.start_key(unit, build, daemon.start_chain(unit, 'cleared')))
        # refused: a loop, an unknown base, a bad data step, a missing put file
        for setting, why in (('base = cleared', 'builds on itself'), ('base = nowhere', 'no built-in start'),
                             ('data = wipe /projects/121', 'is `clear PATH` or `put PATH FILE`'),
                             ('data = clear projects/121', 'is `clear PATH` or `put PATH FILE`'),
                             ('data = put /projects/122 gone.bin', 'no file')):
            with open(cleared, 'w', encoding='utf-8') as fh:
                fh.write('format = 1\nname = start cleared\nunit = %s\nemulator = yes\n%s\n\n[shot]\n'
                         'shot x.png\n' % (unit, setting))
            with self.assertRaisesRegex(daemon.Refused, re.escape(why)):
                daemon.start_chain(unit, 'cleared')

    @needs_runner
    def test_a_digitone_start_is_built_through_digirun(self):
        """A Digitone start plan goes through analogrun with DIGIRUN_PATH set, as a batch run does,
        so analogrun can hand it to digirun; its data steps still go through analogrun's `data`."""
        here = os.path.join(self.with_starts('digitone'), 'digitone')
        with open(os.path.join(here, 'testslot-cleared.txt'), 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = start testslot-cleared\nunit = digitone\nemulator = yes\n'
                     'base = testslot\ndata = clear /projects/121\n\n[shot]\nshot x.png\n')
        saved = daemon.DIGIHEALTH
        daemon.DIGIHEALTH = TMP
        self.addCleanup(setattr, daemon, 'DIGIHEALTH', saved)
        chain = daemon.start_chain('digitone', 'testslot-cleared')
        calls = []

        def run(cmd, **kw):
            path = kw.get('env', {}).get('DIGIRUN_PATH')
            if 'data' in cmd:
                calls.append(('data', cmd[cmd.index('data') + 1]))
                return subprocess.CompletedProcess(cmd, 0, 'ok\n', '')
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            calls.append(('plan', path))
            os.makedirs(out, exist_ok=True)
            with open(os.path.join(out, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % out, '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        work = os.path.join(TMP, 'start-digitone')
        self.assertIsNone(self.d.start_steps(self.s, 'digitone', dict(start='testslot-cleared', start_chain=chain),
                                             'tcp:127.0.0.1:7005', work, 5))
        tools = os.path.join(TMP, 'tools')
        self.assertEqual(calls, [('plan', tools), ('data', 'clear'), ('plan', tools)])

    def test_digitone_starts_ship(self):
        """The Digitone ships the four built-in starts, and its templates start from testslot-cleared."""
        self.assertEqual(sorted(f for f in os.listdir(os.path.join(HERE, 'starts', 'digitone'))),
                         ['dirty.txt', 'occupied.txt', 'testslot-cleared.txt', 'testslot.txt'])
        for name in ('setup-test-project', 'capture-with-level-check', 'listen'):
            text = read(os.path.join(HERE, 'templates', 'digitone', name + '.txt'))
            self.assertIn('\nstart = testslot-cleared\n', text, name)
            self.assertIn('say contrast occupied, testslot:', text, name)

    @needs_runner
    def test_required_starts_where_release_empties_the_test_slots(self, unit='rytm'):
        """A unit whose release empties its test slots (clear_at_release) is never found with them
        full: its plans run from testslot-cleared, the state every release leaves, not occupied."""
        self.with_starts(unit)
        text = read(self.sample('menus.txt', unit)).replace('name = menus', 'name = cleared').replace(
            'out = runs', 'out = runs-cleared').replace(
            'tap GLOBAL\n', 'say contrast testslot: the global menu differs\ntap GLOBAL\n', 1)
        plan = os.path.join(PLANS, 'cleared.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text)
        saved = daemon.UNITS[unit].get('clear_at_release')
        self.addCleanup(daemon.UNITS[unit].__setitem__, 'clear_at_release', saved or [])
        daemon.UNITS[unit]['clear_at_release'] = []
        self.assertEqual(daemon.required_starts(unit), ('dirty', 'occupied'))
        self.assertEqual(daemon.starts_needed(self.d.plan_info(plan)),
                         {'dirty': None, 'occupied': None, 'testslot': 'start'})
        daemon.UNITS[unit]['clear_at_release'] = list(range(121, 129))
        self.assertEqual(daemon.required_starts(unit), ('dirty', 'testslot-cleared'))
        self.assertEqual(daemon.starts_needed(self.d.plan_info(plan)),
                         {'dirty': None, 'testslot-cleared': None, 'testslot': 'start'})
        # a contrast may still name occupied: then its run is needed, and must stop
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('say contrast testslot:', 'say contrast occupied, testslot:'))
        self.assertEqual(daemon.starts_needed(self.d.plan_info(plan)),
                         {'dirty': None, 'testslot-cleared': None, 'occupied': 'start', 'testslot': 'start'})

    @needs_runner
    def test_a_plan_can_start_from_a_built_in_start(self, unit='rytm'):
        """`start = START` in a hardware plan: its own gate run (and pass) starts from that built-in
        start; run_plan does not record its pass, and the setting is part of what a pass vouches for."""
        self.with_starts(unit)
        text = read(self.sample('menus.txt', unit)).replace('name = menus', 'name = homed').replace(
            'out = runs', 'out = runs-homed').replace(
            'tap GLOBAL\n', 'say contrast occupied: the global menu differs\ntap GLOBAL\n', 1)
        plan = os.path.join(PLANS, 'homed.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text)
        plain = self.d.plan_info(plan)
        self.assertIsNone(plain['home'])
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('name = homed', 'name = homed\nstart = testslot'))
        info = self.d.plan_info(plan)
        self.assertEqual(info['home'], 'testslot')
        self.assertNotEqual(info['key'], plain['key'])
        self.assertEqual(daemon.starts_needed(info), {'dirty': None, 'occupied': 'start'})
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('name = homed', 'name = homed\nstart = dirty'))
        self.assertEqual(daemon.starts_needed(self.d.plan_info(plan)), {'occupied': 'start'})
        # a required start the plan's start check rejects is named in its contrast: it must stop
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('name = homed', 'name = homed\nstart = testslot').replace(
                'say contrast occupied:', 'say contrast dirty, occupied:'))
        self.assertEqual(daemon.starts_needed(self.d.plan_info(plan)), {'dirty': 'start', 'occupied': 'start'})
        for setting, why in (('start = nowhere', 'no built-in start'),
                             ('start = occupied', 'a contrast says the run from occupied stops')):
            with open(plan, 'w', encoding='utf-8') as fh:
                fh.write(text.replace('name = homed', 'name = homed\n' + setting))
            with self.assertRaisesRegex(daemon.Refused, re.escape(why)):
                self.d.plan_info(plan)
        # a gate: the plan's own run resumes the start and records the pass from it
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(text.replace('name = homed', 'name = homed\nstart = testslot'))
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        self.d.emu_has_snapshots = lambda unit: False
        self.d.batch_emulator = lambda unit, build, work, minutes, snapshot=None, din=False, **kw: (
            None, 'tcp:127.0.0.1:7004', None, None)
        self.d.saved_projects = lambda addr, folder: {121: ('~T A', 'a')}
        ran = []

        def run(cmd, **kw):
            twin = read(cmd[-1])
            out = re.search(r'^out = (.+)$', twin, re.M).group(1)
            first = twin.splitlines()[0]
            if 'start ' in first:
                ran.append(('build', re.search(r'start (\w+)', first).group(1)))
                os.makedirs(out, exist_ok=True)
                with open(os.path.join(out, 'summary.json'), 'w') as fh:
                    json.dump({'emulator': True, 'pass': True}, fh)
                return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % out, '')
            start = next((st for st in ('dirty', 'occupied', 'testslot') if out.endswith('-' + st)), 'main')
            stop = start == 'occupied'
            d = os.path.join(out, 'run-%d' % len(ran))
            os.makedirs(d)
            steps = [{'step': 'start', 'result': 'FAIL' if stop else 'ok', 'detail': 'differs'}]
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': not stop, 'steps': steps}, fh)
            ran.append((start, d))
            return subprocess.CompletedProcess(cmd, 1 if stop else 0, 'x on the emulator: %s (1 steps, 1 s) - %s\n'
                                               % ('FAIL' if stop else 'PASS', d), '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan], 'build': build})
        res = self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        self.assertTrue(res[0].startswith('done: '), res)
        self.assertNotIn('main', [r[0] for r in ran])                  # no run from a fresh emulator
        self.assertIn(('build', 'testslot'), ran)
        self.assertIn('testslot', [r[0] for r in ran])
        ep = self.d.find_pass(self.d.plan_info(plan)['key'])
        self.assertEqual(ep['start'], 'built-in start testslot')
        items, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('(from built-in start testslot)', body)
        n = len(ran)
        out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan], 'build': build})
        self.assertTrue(out[0].startswith('ok: nothing to gate'), out)
        self.assertEqual(len(ran), n)

    @needs_runner
    def test_run_plan_records_a_staged_plans_pass_from_its_start(self, unit='rytm'):
        """A plan with start = START and power-cycle (or mods) steps, which batches do not run:
        run_plan with build builds that start on a fresh emulator, runs the plan's parts, and
        records its pass as from the built-in start; a gate batch then runs only its start runs."""
        self.with_starts(unit)
        self.fake_power_off_emulator(unit)
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        self.d.guard_projects = lambda info, addr, cmd, folder: cmd
        built = []
        self.d.start_steps = lambda s, unit, v, addr, work, minutes: built.append(v['start'])
        plan = os.path.join(PLANS, 'pc-homed.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write(read(self.sample('power-cycle.txt', unit)).replace(
                'name = power cycle', 'name = pc homed\nstart = testslot').replace('out = runs', 'out = runs-pc-homed').replace(
                'tap GLOBAL\nexpect-screen global-menu 2\ntap NO\n',
                'tap GLOBAL\nsay contrast fresh, dirty, occupied, testslot-cleared: the menu differs\n'
                'expect-screen global-menu 2\ntap NO\n', 1))
        self.addCleanup(os.remove, plan)
        info = self.d.plan_info(plan)
        self.assertEqual(info['home'], 'testslot')
        build = os.path.join(TMP, 'os', 'test-build.syx')
        with self.assertRaisesRegex(daemon.Refused, 'builds that start on a fresh emulator first: give build'):
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator', 'build': build})
        job, cmd = self.started[-1]
        self.assertEqual([c.__name__ for c in cmd], ['build start testslot', 'part 1 of the plan',
                                                     'power cycle 1 (emulator: power-off save, cold boot)',
                                                     'part 2 of the plan'])
        self.assertEqual(cmd[0](0, '')[0], 0)
        self.assertEqual(built, ['testslot'])
        out = ''
        for n in range(2):
            d = os.path.join(TMP, 'pc-homed-run-%d' % n)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            out += 'pc homed on the emulator: PASS (4 steps, 1 s) - %s\n' % d
        self.done(job, 0, out)
        self.assertEqual(job.state, 'pass', job.lines)
        self.assertIn('recorded as the emulator pass for this plan', job.lines)
        ep = self.d.find_pass(info['key'])
        self.assertEqual((ep['start'], ep['power_cycles']), ('built-in start testslot', 1))
        # the gate batch no longer refuses it: it runs only its start runs, and names run_plan for its own pass
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        self.d.emu_has_snapshots = lambda unit: False
        self.d.batch_emulator = lambda unit, build, work, minutes, snapshot=None, din=False, **kw: (
            None, 'tcp:127.0.0.1:7005', None, None)
        self.d.saved_projects = lambda addr, folder: {121: ('~T A', 'a')}
        twins = []

        def run(cmd, **kw):
            twin = read(cmd[-1])
            o = re.search(r'^out = (.+)$', twin, re.M).group(1)
            os.makedirs(o, exist_ok=True)
            if 'start ' in twin.splitlines()[0]:
                with open(os.path.join(o, 'summary.json'), 'w') as fh:
                    json.dump({'emulator': True, 'pass': True}, fh)
                return subprocess.CompletedProcess(cmd, 0, 'x on the emulator: PASS (1 steps, 1 s) - %s\n' % o, '')
            twins.append(twin)
            d = os.path.join(o, 'run-%d' % len(twins))
            os.makedirs(d)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': False,
                           'steps': [{'step': 'start', 'result': 'FAIL', 'detail': 'differs'}]}, fh)
            return subprocess.CompletedProcess(cmd, 1, 'x on the emulator: FAIL (3 steps, 1 s) - %s\n' % d, '')
        import types
        daemon.subprocess = types.SimpleNamespace(**dict(vars(subprocess), run=run))
        self.addCleanup(setattr, daemon, 'subprocess', subprocess)
        out = self.d.t_batch(self.s, {'gate': True, 'plans': [plan], 'build': build})
        text = '\n'.join(out)
        self.assertIn('its own pass from start testslot comes from run_plan target emulator with build', text)
        res = self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        self.assertTrue(res[0].startswith('done: '), res)
        self.assertIn('0 of 0 plan(s) passed and recorded as their emulator pass; 4 of 4 start run(s)', '\n'.join(res))
        self.assertEqual(len(twins), 4)                        # no own run: run_plan recorded it
        for t in twins:
            self.assertNotIn('power-cycle', t)
        info = self.d.plan_info(plan)
        self.assertEqual(self.d.find_pass(info['key'])['start'], 'built-in start testslot')
        _, body = self.d.go_request(self.s, {'plans': [plan]})
        self.assertIn('(from built-in start testslot)', body)

    def test_a_flash_plan_needs_no_built_in_starts(self):
        """A plan that flashes boots the OS before its flash, often stock with no remote keys: the
        built-in starts cannot be built there, and the flash is gated as a transition."""
        self.with_starts()
        info = self.d.plan_info(os.path.join(PLANS, 'menus-flash.txt'))
        self.assertEqual(info['check']['errors'], [])
        self.assertEqual(daemon.starts_needed(info), {})

    def test_a_pass_after_ungated_writes_is_not_recorded(self):
        """Proposal B.3 and B.4: a pass records what ran before it on the session's emulator, and a
        pass that ran after an emulator-only write is not recorded."""
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x', sha='b',
                                                      address='tcp:127.0.0.1:7399', history=[])
        self.d.saved_projects = lambda addr, folder: {}
        plan = os.path.join(PLANS, 'menus.txt')

        def run_and_finish():
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})
            job, _ = self.started[-1]
            d = os.path.join(TMP, 'b3-run-%d' % len(self.started))
            os.makedirs(d)
            with open(os.path.join(d, 'summary.json'), 'w') as fh:
                json.dump({'emulator': True, 'pass': True}, fh)
            self.done(job, 0, 'menus on the emulator: PASS (4 steps, 1 s) - %s\n' % d)
            return job
        self.d.note_emu(self.s, 'rytm', 'plan C', False)
        job = run_and_finish()
        self.assertIn('recorded as the emulator pass for this plan', job.lines)
        ep = self.d.find_pass(self.d.plan_info(plan)['key'])
        self.assertEqual(ep['after'], ['plan C'])
        forget_passes()
        self.d.note_emu(self.s, 'rytm', 'data put /projects/122', True)
        job = run_and_finish()
        self.assertTrue(any(l.startswith('not recorded as the emulator pass: it ran after data put /projects/122')
                            for l in job.lines), job.lines)
        self.assertIsNone(self.d.find_pass(self.d.plan_info(plan)['key']))

    @needs_runner
    def test_gate_batch_shares_one_setup_snapshot(self):
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        build = os.path.join(TMP, 'os', 'test-build.syx')
        text = read(os.path.join(PLANS, 'menus.txt'))
        first = re.search(r'^\[(.+)\]$', text, re.M).group(1)
        plans = []
        for name in ('share-a', 'share-b', 'share-c'):
            plans.append(os.path.join(PLANS, name + '.txt'))
            with open(plans[-1], 'w', encoding='utf-8') as fh:
                fh.write(text.replace('format = 1', 'format = 1\nsnapshot-after = %s' % first, 1)
                         + '\n[%s]\nwait 0.1\n' % name)
        self.d.emu_has_snapshots = lambda unit: True
        taken, done = [], set()

        def snap(s, unit, v, minutes, folder):
            store = os.path.join(TMP, 'shared-%s.snap' % self.d.snapshot_key(v['info'], v['build'])[:8])
            v['store'] = store
            taken.append((v['name'], store in done))     # was the shared one there already?
            done.add(store)
        self.d.batch_snapshot = snap
        got = []
        self.d.batch_run = lambda s, unit, flash, minutes, folder, n, v: (
            got.append((v['name'], v.get('store'))), dict(outcome='pass', line='ok', run_dir='d'))[1]
        out = self.d.t_batch(self.s, {'gate': True, 'plans': plans, 'build': build})
        self.assertIn('setups from snapshots', out[0])
        res = self.d.t_status(self.s, {'run_id': out[0].split('run_id ')[1].split()[0], 'wait_s': 30})
        self.assertIn('3 of 3 plan(s) passed', res[1])
        self.assertIn('3 resumed a setup snapshot', res[1])
        self.assertEqual(sum(not there for _, there in taken), 1)     # one setup run for all three
        self.assertEqual(len({st for _, st in got}), 1)

    def test_batch_runs_interleaved_and_sums_up(self):
        saved = daemon.ANALOG_EMU, daemon.ELKFLASH
        daemon.ANALOG_EMU = daemon.ELKFLASH = TMP              # configured: batch_run is a stand-in
        self.addCleanup(lambda: setattr(daemon, 'ANALOG_EMU', saved[0]) or setattr(daemon, 'ELKFLASH', saved[1]))
        seen = []

        def run(s, unit, flash, minutes, folder, n, v):
            seen.append(v['name'])
            time.sleep(0.01)
            hang = v['name'] == 'nofix' and seen.count('nofix') % 3 == 1      # 5 of its 15
            return dict(outcome='hang' if hang else 'pass', line='stuck' if hang else 'ok',
                        folder=os.path.join(folder, 'r%02d' % n) if hang else None)
        self.d.batch_run = run
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)   # calls.jsonl
        os_ = os.path.join(TMP, 'os')
        out = self.d.t_batch(self.s, {'unit': 'rytm', 'image': os.path.join(os_, 'stock.syx'), 'runs': 15,
                                      'parallel': 1, 'seed': 7, 'variants': [
                                          {'name': 'fix', 'build': os.path.join(os_, 'test-build.syx')},
                                          {'name': 'nofix', 'build': os.path.join(os_, 'stock.syx')}]})
        self.assertTrue(out[0].startswith('running: batch stock.syx x15, 30 runs'), out)
        rid = out[0].split('run_id ')[1].split()[0]
        res = self.d.t_status(self.s, {'run_id': rid, 'wait_s': 30})
        self.assertTrue(res[0].startswith('done: '), res)
        self.assertEqual(sorted(seen[:2]), ['fix', 'nofix'])  # every round holds each variant once
        self.assertTrue(all(sorted(seen[i:i + 2]) == ['fix', 'nofix'] for i in range(0, 30, 2)))
        self.assertEqual(seen, [daemon.batch.order(['fix', 'nofix'], 15, 7)[i] for i in range(30)])
        self.assertIn('fix (test-build.syx): 15/15 pass', res[2])
        self.assertIn('nofix (stock.syx): 10/15 pass', res[3])
        self.assertIn('5 hang', res[3])
        self.assertIn('nofix vs fix: p = 0.042', res[4])
        self.assertTrue(res[-1].startswith('results: '), res)
        self.assertLessEqual(len(res), 14)                    # a few lines, however many runs
        folder = res[-1][len('results: '):].split(' (')[0]
        with open(os.path.join(folder, 'results.jsonl'), encoding='utf-8') as fh:
            self.assertEqual(len(fh.readlines()), 30)
        self.assertEqual(json.loads(read(os.path.join(folder, 'batch.json')))['seed'], 7)

    def test_batch_stats(self):
        b = daemon.batch
        self.assertAlmostEqual(b.fisher(15, 15, 10, 15), 0.0421, places=3)
        self.assertEqual(b.fisher(5, 10, 5, 10), 1.0)
        lo, hi = b.wilson(0, 15)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.204, places=2)
        self.assertEqual(b.holm([0.01, 0.04, 0.03]), [0.03, 0.06, 0.06])
        self.assertNotEqual(b.order('ABC', 20, 1), b.order('ABC', 20, 2))

    # The Analog Four MKII runs the same release, power-cycle and start-run code as the Rytm: each
    # test above that takes `unit` runs again for it (stand-in starts, sample plans with unit = a4).
    def test_power_cycle_plans_refused_a4(self):
        self.test_power_cycle_plans_refused('a4')

    def test_power_cycle_emulator_a4(self):
        self.test_power_cycle_emulator('a4')

    def test_power_cycle_run_plan_a4(self):
        self.test_power_cycle_run_plan('a4')

    def test_replug_usb_plans_refused_a4(self):
        self.test_replug_usb_plans_refused('a4')

    def test_replug_usb_run_plan_a4(self):
        self.test_replug_usb_run_plan('a4')

    def test_release_empties_test_slots_a4(self):
        self.test_release_empties_test_slots('a4')

    def test_contrast_and_start_runs_a4(self):
        self.test_contrast_and_start_runs('a4')

    def test_gate_runs_a_power_cycle_plans_start_runs_a4(self):
        self.test_gate_runs_a_power_cycle_plans_start_runs('a4')

    def test_a_start_snapshot_is_built_once_a4(self):
        self.test_a_start_snapshot_is_built_once('a4')

    def test_a_start_builds_on_a_base_with_data_steps_a4(self):
        self.test_a_start_builds_on_a_base_with_data_steps('a4')

    def test_required_starts_where_release_empties_the_test_slots_a4(self):
        self.test_required_starts_where_release_empties_the_test_slots('a4')

    def test_a_plan_can_start_from_a_built_in_start_a4(self):
        self.test_a_plan_can_start_from_a_built_in_start('a4')


def stop_daemon(state):
    """Stop the daemon a test started with this state folder, if it is still running."""
    d = os.path.join(state, 'daemon.json')
    if not os.path.exists(d):
        return
    with open(d) as fh:
        pid = json.load(fh)['pid']
    if daemon.WINDOWS:
        subprocess.run(['taskkill', '/F', '/PID', str(pid)], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def tearDownModule():
    stop_daemon(os.environ['ELKBENCH_DIR'])
    for _ in range(10):                               # Windows frees a killed daemon's files late
        shutil.rmtree(TMP, ignore_errors=True)
        if not os.path.exists(TMP):
            break
        time.sleep(0.5)

if __name__ == '__main__':
    unittest.main(verbosity=2)


class FlashOsCheck(unittest.TestCase):
    """elkflash passes when the device answers again; the flash passes only on the new OS."""

    def test_build_version_from_json(self):
        d = tempfile.mkdtemp(dir=TMP)
        img = os.path.join(d, 'URB1.syx')
        open(img, 'wb').close()
        with open(img + '.json', 'w') as fh:
            json.dump({'version': 'URB1'}, fh)
        self.assertEqual(daemon.flash_os_check(['back after 21 s: Unit, OS URB1'], img)[0], 0)
        rc, line = daemon.flash_os_check(['sent 52 messages', 'back after 12 s: Unit, OS URA1'], img)
        self.assertEqual(rc, 1)
        self.assertIn('OS URA1, not URB1', line)
        self.assertEqual(daemon.flash_os_check(['no answer'], img)[0], 1)

    def test_stock_version_from_name(self):
        img = os.path.join(TMP, 'Unit_MKII_OS1.56.syx')
        self.assertEqual(daemon.flash_os_check(['back after 13 s: Unit, OS 1.56'], img)[0], 0)
        self.assertEqual(daemon.flash_os_check(['back after 13 s: Unit, OS URB1'], img)[0], 1)

    def test_unknown_version_not_checked(self):
        rc, line = daemon.flash_os_check(['back after 13 s: Unit, OS X'], os.path.join(TMP, 'RK56.syx'))
        self.assertEqual(rc, 0)
        self.assertIn('not checked', line)
