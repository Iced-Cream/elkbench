"""Offline tests for owner-mods = clear-for-run (ownerclear.py and its daemon wiring) against a fake
TELOS protocol-3 loader (fake_telos3.py) behind modsgate's command line. No unit is touched.

    python test_ownerclear.py
"""
import json
import os
import shutil
import tempfile
import unittest
import zlib

import test_elkbench as TE                       # its config, scratch state and lock folders, and daemon
from fake_telos3 import FakeTelos3, store_bytes
import ownerclear as O

daemon = TE.daemon
LONG = 'a-mod-name-well-past-thirty-one-bytes-long.elemod'     # 42 bytes: ENTRY2 only


def owner_unit():
    """Several owner mods on and off in nested folders, a long name, a pointer of another name, an empty
    folder, another file, a .store with fields and parked fields, a .units."""
    f = FakeTelos3()
    f.add('kick.elemod', b'KICKBYTES', on=True, at=['drums/kick.elemod', 'drums/kicks/909/kick.elemod'])
    f.add('snare.elemod', b'SNAREBYTES!', on=True, at='snare.elemod')
    f.add('hat.elemod', b'H' * 700, at='perc/hat.elemod')
    f.add('k2.elemod', b'K2', at='drums/alt.elemod')
    f.add(LONG, b'LONGNAME' * 50, on=True, at='perc/' + LONG)
    f.active = ['snare.elemod', LONG, 'kick.elemod']      # an order that is not the list's
    f.running = set(f.active)
    f.folders.update({'empty/', 'empty/inner/'})
    f.files['notes/readme.txt'] = 2
    f.folders.add('notes/')
    f.store = store_bytes(fields=[('kick', 'tune', 1, 100, 7), ('snare', 'snap', 2, 40, 3)],
                          parked=[('old', 'gone', 1, 10, 4)])
    f.units = store_bytes(units=True)
    return f


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TE.TMP)

    def tel(self, f):
        return O.Telos(f.call)

    def writes(self, f):
        return [c for c in f.calls if c[1] not in ('info', 'list', 'read')]


class Setting(unittest.TestCase):
    def test_values(self):
        self.assertFalse(O.setting(None))
        self.assertFalse(O.setting(' '))
        self.assertTrue(O.setting('clear-for-run'))
        self.assertTrue(O.setting(' Clear-For-Run '))
        with self.assertRaisesRegex(ValueError, 'the one value is clear-for-run'):
            O.setting('keep')

    def test_store_fields(self):
        raw = store_bytes(fields=[('m', 'a', 1, 8, 2), ('m', 'b', 3, 0, 1)], parked=[('n', 'z', 6, 4, 8)])
        self.assertEqual(O.store_fields(raw), {'m': {'present': [(1, 'a', 8, 2), (3, 'b', 0, 1)], 'parked': []},
                                               'n': {'present': [], 'parked': [(6, 'z', 4, 8)]}})
        self.assertEqual(O.store_fields(None), {})
        bad = bytearray(raw)
        bad[-1] ^= 1
        with self.assertRaisesRegex(ValueError, 'CRC'):
            O.store_fields(bytes(bad))
        unknown = bytearray(raw)
        unknown[5] = 9                                         # format 9: not known here, never skipped
        unknown[12:16] = (zlib.crc32(bytes(unknown[:12]) + bytes(4) + bytes(unknown[16:])) & 0xFFFFFFFF).to_bytes(4, 'big')
        with self.assertRaisesRegex(ValueError, 'format 9'):
            O.store_fields(bytes(unknown))


class BackupClearRestore(Base):
    def roundtrip(self, f):
        tel = self.tel(f)
        tree0, active0, store0, units0 = f.tree(), f.active_bytes(), f.store, f.units
        man = O.backup(tel, self.dir, 'rytm')
        n_writes = len(self.writes(f))
        self.assertEqual(n_writes, 0, 'the backup writes nothing')
        said = O.clear(tel, man, back=0, wait=5)
        self.assertEqual([n for n in f.lib if not n.startswith('~T ')], [])
        self.assertEqual(f.restarts, 1)
        # the run: its own ~T mod, on, and a boot that re-places the store without the owner's mods
        f.add('~T RUN.elemod', b'RUN', on=True, at='transfers/~T RUN.elemod')
        f.store = store_bytes(parked=[('~T', 'x', 1, 0, 1), ('kick', 'tune', 1, 100, 7)])
        said, diffs, expected = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [], said)
        self.assertEqual(f.active_bytes(), active0)
        if store0 is not None:
            self.assertEqual(f.store, store0)
        self.assertEqual(f.units, units0)
        self.assertEqual(f.pending, {})
        return tree0, expected, said

    def test_none(self):
        f = FakeTelos3()
        tree0, expected, _ = self.roundtrip(f)
        self.assertEqual(f.lib, {'~T RUN.elemod': b'RUN'})
        self.assertTrue(any('parked field(s) of mod ~T' in x for x in expected), expected)

    def test_several_nested_long_names_and_order(self):
        f = owner_unit()
        tree0, expected, said = self.roundtrip(f)
        now = [l for l in f.tree().decode().splitlines() if '~T ' not in l]
        was = tree0.decode().splitlines()
        self.assertEqual(sorted(set(now) - set(was)), ['D transfers/'])    # the expected, named difference
        self.assertEqual(sorted(set(was) - set(now)), [])
        self.assertEqual(len(expected), 1)
        self.assertIn('transfers/', expected[0])
        self.assertEqual(f.active, ['snare.elemod', LONG, 'kick.elemod'])
        self.assertIn(LONG, f.lib)
        with open(O.manifest_path(self.dir), encoding='utf-8') as fh:
            m = json.load(fh)
        self.assertEqual(m['active']['on'], ['snare.elemod', LONG, 'kick.elemod'])
        self.assertEqual(len(m['entries']), 5)

    def test_manifest_on_disk_before_the_first_write(self):
        f = owner_unit()
        seen = []
        real = f.call

        def call(*a):
            if a[1] not in ('info', 'list', 'read'):
                seen.append(os.path.isfile(O.manifest_path(self.dir)))
            return real(*a)
        tel = O.Telos(call)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        self.assertTrue(seen and all(seen))

    def test_crc_mismatch_refuses_before_any_write(self):
        f = owner_unit()
        f.crc_lie.add('kick.elemod')
        with self.assertRaisesRegex(O.Fail, 'kick.elemod reads CRC-32'):
            O.backup(self.tel(f), self.dir, 'rytm')
        self.assertEqual(self.writes(f), [])
        self.assertFalse(os.path.exists(O.manifest_path(self.dir)))

    def test_protocol_2_refused(self):
        f = owner_unit()
        f.protocol = 2
        with self.assertRaisesRegex(O.Fail, 'protocol 2.*needs protocol 3'):
            O.backup(self.tel(f), self.dir, 'rytm')
        self.assertEqual(self.writes(f), [])

    def test_pending_new_refused(self):
        f = owner_unit()
        f.pending['.units.new'] = store_bytes(units=True)
        with self.assertRaisesRegex(O.Fail, r'\.units\.new'):
            O.backup(self.tel(f), self.dir, 'rytm')
        self.assertEqual(self.writes(f), [])

    def test_bad_store_header_refused(self):
        f = owner_unit()
        f.store = f.store[:-1] + bytes([f.store[-1] ^ 1])
        with self.assertRaisesRegex(O.Fail, 'header CRC'):
            O.backup(self.tel(f), self.dir, 'rytm')
        self.assertEqual(self.writes(f), [])

    def test_orphan_refused(self):
        f = owner_unit()
        f.add('lost.elemod', b'L')                             # no pointer, not in active
        with self.assertRaisesRegex(O.Fail, 'lost.elemod has no pointer'):
            O.backup(self.tel(f), self.dir, 'rytm')

    def test_a_backup_is_never_written_over(self):
        f = owner_unit()
        O.backup(self.tel(f), self.dir, 'rytm')
        with self.assertRaisesRegex(O.Fail, 'never written over'):
            O.backup(self.tel(f), self.dir, 'rytm')

    def test_put_failure(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.put_fail.add('hat.elemod')
        with self.assertRaisesRegex(O.Fail, 'hat.elemod answered TELOS PUT CRC'):
            O.restore(tel, man, back=0, wait=5)

    def test_store_loss_detected(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.store = store_bytes(parked=[('kick', 'tune', 1, 100, 7)])     # the run's boot moved the fields
        f.drop_store_on_boot = True                                      # and .store.new is not put in place
        _said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertTrue(any('.store present fields of kick' in d for d in diffs), diffs)
        self.assertTrue(any('.store present fields of snare' in d for d in diffs), diffs)
        self.assertTrue(any('.store parked fields of old' in d for d in diffs), diffs)

    def test_active_order_difference_detected(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        real = f.call

        def call(*a):                     # a loader that appends on SET in name order, say
            r = real(*a)
            if a[1] == 'set':
                f.active.sort()
            return r
        _s, diffs, _e = O.restore(O.Telos(call), man, back=0, wait=5)
        self.assertTrue(any(d.startswith('/mods/active lines') for d in diffs), diffs)

    def test_changed_backup_file_refuses_restore(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        with open(os.path.join(self.dir, O.BACKUP, 'entries', '000.bin'), 'ab') as fh:
            fh.write(b'x')
        n = len(self.writes(f))
        with self.assertRaisesRegex(O.Fail, 'not the one backed up'):
            O.restore(tel, man, back=0, wait=5)
        self.assertEqual(len(self.writes(f)), n)

    def test_a_mod_that_does_not_come_back(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        real = f.call

        def call(*a):                     # an upload the loader says OK to and keeps short
            r = real(*a)
            if a[1] == 'put' and '--as' in a and a[a.index('--as') + 1] == 'k2.elemod':
                f.lib['k2.elemod'] = b'K'
            return r
        _s, diffs, _e = O.restore(O.Telos(call), man, back=0, wait=5)
        self.assertTrue(any(d.startswith('k2.elemod reads back different') for d in diffs), diffs)

    def test_owner_calls_carry_the_manifest(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        O.restore(tel, man, back=0, wait=5)
        for c in self.writes(f):
            if c[1] in ('restart',) or c[2:3] and c[2].startswith('~T '):
                continue
            self.assertIn('--owner', c, c)
            self.assertEqual(c[c.index('--manifest') + 1], man)


class DaemonWiring(Base):
    """The clear stage, the restore at a failed run, at mods-active restore and at release (a crash: a
    new daemon and session, from the record and manifest alone), and the go's refusals."""

    def setUp(self):
        super().setUp()
        self.f = owner_unit()
        self.d = self.daemon(self.f)
        self.s = daemon.Session('test-owner-%s' % os.path.basename(self.dir), os.getpid(), TE.TMP)
        for t in ('hardware', 'emulator'):
            p = self.d.owner_state(self.s, 'rytm', t)
            if os.path.exists(p):
                os.remove(p)
        self.addCleanup(self.clean)
        self.restart = O.Telos.restart
        O.Telos.restart = lambda tel, back, folder, wait=60: self.restart(tel, 0, folder, 5)

    def clean(self):
        O.Telos.restart = self.restart
        for t in ('hardware', 'emulator'):
            p = ownerclear_state(self.s, t)
            if os.path.exists(p):
                os.remove(p)

    def daemon(self, f):
        d = daemon.Daemon()
        d.modsgate = lambda s, unit, tgt, log, *a, timeout=900: f.call(*a)
        d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        return d

    def test_clear_stage_then_restore_on_the_emulator(self):
        info = dict(name='p')
        rc, out = self.d.owner_clear_stage(self.s, 'rytm', 'emulator', info)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok owner-mods clear-for-run (TELOS protocol 3)', out)
        self.assertEqual(self.f.restarts, 1)                     # the restart at the clear point, as on the unit
        self.assertEqual(self.s.owner_seen[('rytm', 'emulator')], 3)
        self.assertEqual([n for n in self.f.lib if not n.startswith('~T ')], [])
        ok, lines = self.d.owner_restore_logged(self.s, 'rytm', 'emulator')
        self.assertTrue(ok, lines)
        self.assertIn('read back the same', lines[0])
        self.assertEqual(O.read_record(self.d.owner_state(self.s, 'rytm', 'emulator'))['status'], 'restored')

    def test_protocol_2_stops_before_any_write(self):
        self.f.protocol = 2
        rc, out = self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')
        self.assertEqual(rc, 1)
        self.assertIn('needs protocol 3', out)
        self.assertEqual(self.writes(self.f), [])
        self.assertIsNone(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware')))

    def test_pending_new_stops_before_any_write(self):
        self.f.pending['.store.new'] = store_bytes()
        rc, out = self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')
        self.assertEqual(rc, 1)
        self.assertIn('.store.new', out)
        self.assertEqual(self.writes(self.f), [])

    def test_second_run_of_the_claim_keeps_the_backup(self):
        st = self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))
        self.assertEqual(st(0, '')[0], 0)
        rec = O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))
        rc, out = self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p2'))(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('still cleared by an earlier run', out)
        self.assertEqual(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))['manifest'], rec['manifest'])

    def test_another_sessions_clear_refuses_the_run(self):
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')[0], 0)
        other = daemon.Session('test-owner-other', os.getpid(), TE.TMP)
        n = len(self.writes(self.f))
        rc, out = self.d.owner_clear_stage(other, 'rytm', 'hardware', dict(name='p'))(0, '')
        self.assertEqual(rc, 1)
        self.assertIn('already cleared and not back', out)
        self.assertEqual(len(self.writes(self.f)), n)

    def test_crash_mid_run_restore_from_the_manifest(self):
        """Clear on the unit, then the daemon goes (a crash): a new daemon and session restore from the
        record and manifest alone, at mods-active restore's path (owner_restore)."""
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')[0], 0)
        self.f.add('~T RUN.elemod', b'RUN', on=True, at='transfers/~T RUN.elemod')
        d2 = self.daemon(self.f)
        s2 = daemon.Session('test-owner-after-crash', os.getpid(), TE.TMP)
        lines = d2.owner_pending_lines(['rytm'])
        self.assertTrue(lines and 'CLEARED and not back' in lines[0], lines)
        ok, lines = d2.owner_restore(s2, 'rytm', 'hardware', [])
        self.assertTrue(ok, lines)
        self.assertEqual(self.f.active, ['snare.elemod', LONG, 'kick.elemod'])
        self.assertEqual(d2.owner_pending_lines(['rytm']), [])

    def test_failed_restore_keeps_the_record_for_release(self):
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')[0], 0)
        self.f.put_fail.add('kick.elemod')
        ok, lines = self.d.owner_restore(self.s, 'rytm', 'hardware', [])
        self.assertFalse(ok)
        self.assertIn('NOT put back', lines[0])
        rec = O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))
        self.assertEqual(rec['status'], 'restore-failed')
        self.f.put_fail.clear()                                  # release tries again from the same manifest
        ok, lines = self.d.owner_restore(self.s, 'rytm', 'hardware', [])
        self.assertTrue(ok, lines)

    def test_changed_manifest_is_not_used(self):
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')[0], 0)
        man = O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))['manifest']
        with open(man, 'a', encoding='utf-8') as fh:
            fh.write(' ')
        n = len(self.writes(self.f))
        ok, lines = self.d.owner_restore(self.s, 'rytm', 'hardware', [])
        self.assertFalse(ok)
        self.assertIn('not the one written', lines[0])
        self.assertEqual(len(self.writes(self.f)), n)

    def test_mods_active_restore_puts_the_owner_store_back(self):
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'emulator', dict(name='p'))(0, '')[0], 0)
        rc, out = self.d.mods_stage(self.s, 'rytm', 'emulator', 'mods-active restore', self.dir)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('owner store put back', out)
        self.assertIn('kick.elemod', self.f.lib)

    def test_release_restores_and_a_difference_keeps_the_claim(self):
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'hardware', dict(name='p'))(0, '')[0], 0)
        self.d.check_connected = lambda u, t: None
        self.d.busy_port = lambda u, t, what=None: types_port()
        real_mine = daemon.elklock.mine
        daemon.elklock.mine = lambda h, session=None: True
        self.addCleanup(setattr, daemon.elklock, 'mine', real_mine)
        self.d.empty_test_slots = lambda s, u: (True, [])
        self.f.store = store_bytes(parked=[('kick', 'tune', 1, 100, 7)])   # the run's boots moved the fields
        self.f.drop_store_on_boot = True                                   # and the .store sent back is lost
        with self.assertRaisesRegex(daemon.Refused, 'reads back DIFFERENT.*claim is kept.*owner-backup'):
            self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x', 'accept_drive_left': True,
                                      'accept_slots_left': True})
        self.f.drop_store_on_boot = False
        ok, lines = self.d.owner_restore(self.s, 'rytm', 'hardware', [])
        self.assertTrue(ok, lines)


def types_port():
    class P:
        def release(self):
            pass
    return P()


def ownerclear_state(s, t):
    return O.state_path(daemon.STATE, 'rytm', t, s.sid)


@unittest.skipUnless(TE.ANALOGHEALTH, 'needs analoghealth (testplan reads the plans)')
class Plans(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TE.TMP)
        self.d = daemon.Daemon()

    def plan(self, extra='', body='[start]\nwait 1\n'):
        p = os.path.join(self.dir, 'p%d.txt' % len(os.listdir(self.dir)))
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = owner\nunit = rytm\n%s\n%s' % (extra, body))
        return p

    def test_setting_and_pass_key(self):
        plain = self.d.plan_info(self.plan())
        info = self.d.plan_info(self.plan('owner-mods = clear-for-run'))
        self.assertTrue(info['owner_clear'])
        self.assertFalse(plain['owner_clear'])
        self.assertNotEqual(info['key'], plain['key'])          # the pass vouches for the setting
        with self.assertRaisesRegex(daemon.Refused, 'the one value is clear-for-run'):
            self.d.plan_info(self.plan('owner-mods = keep'))

    def test_refusals(self):
        with self.assertRaisesRegex(daemon.Refused, 'snapshot-after'):
            self.d.plan_info(self.plan('owner-mods = clear-for-run\nsnapshot-after = start',
                                       '[start]\nwait 1\n\n[more]\nwait 1\n'))
        with self.assertRaisesRegex(daemon.Refused, 'is for hardware plans'):
            self.d.plan_info(self.plan('owner-mods = clear-for-run\nemulator = yes'))
        with self.assertRaisesRegex(daemon.Refused, 'telos set.*~T'):  # steps still name ~T files only
            self.d.plan_info(self.plan('owner-mods = clear-for-run', '[start]\ntelos set kick.elemod off\n'))

    def test_stages_start_with_the_clear(self):
        info = self.d.plan_info(self.plan('owner-mods = clear-for-run'))
        s = daemon.Session('test-owner-plans', os.getpid(), TE.TMP)
        job = daemon.Job(s, 'plan', 'rytm', 'emulator', 'plan owner')
        stages = self.d.plan_stages(s, info, job, 'emulator', info['steps'])
        self.assertEqual(stages[0].__name__, 'owner-mods clear-for-run')

    def test_go_gate(self):
        info = self.d.plan_info(self.plan('owner-mods = clear-for-run'))
        why = self.d.owner_clear_gate(info, {'owner_protocol': 2})
        self.assertTrue(any('protocol-3 loader' in w for w in why), why)
        p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(p, {'protocol': 2, 'time': 0})
        try:
            why = self.d.owner_clear_gate(info, {'owner_protocol': 3})
            self.assertTrue(any('last answered TELOS protocol 2' in w for w in why), why)
            daemon.write_json(p, {'protocol': 3, 'time': 0})
            self.assertEqual(self.d.owner_clear_gate(info, {'owner_protocol': 3}), [])
        finally:
            os.remove(p)
        self.assertIn('drive-loader-ar2 0.24', O.GO_LINE)


if __name__ == '__main__':
    unittest.main()
