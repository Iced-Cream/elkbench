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

    def test_refused_owner_mod_on_refuses_the_backup(self):
        f = owner_unit()
        f.refused['snare.elemod'] = 30                         # on, but the running build refused it
        with self.assertRaisesRegex(O.Fail, r'snare\.elemod \(state 2, code 30\) is on but not loaded'):
            O.backup(self.tel(f), self.dir, 'rytm')
        self.assertEqual(self.writes(f), [])

    def test_restore_of_an_untouched_store_writes_nothing(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')                 # a clear that then failed before any write
        said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [])
        self.assertTrue(any('reads as backed up' in x for x in said), said)
        self.assertEqual(self.writes(f), [])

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

    def dirs_case(self, folders):
        """Back up the owner unit, clear it, let the run make `folders` (no RMDIR), restore -> (diffs, expected)."""
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, tempfile.mkdtemp(dir=self.dir), 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.folders.update(folders)
        _said, diffs, expected = O.restore(tel, man, back=0, wait=5)
        return diffs, expected

    def test_t_only_nested_dirs_expected_and_listed(self):
        # the P3 run's mkdir "~T P3/~T a/~T b" (r-b23a23): its folders stay, as protocol 3 has no RMDIR
        diffs, expected = self.dirs_case({'~T P3/', '~T P3/~T a/', '~T P3/~T a/~T b/'})
        self.assertEqual(diffs, [])
        line = [x for x in expected if 'run\'s own' in x]
        self.assertEqual(len(line), 1, expected)
        for d in ('~T P3/', '~T P3/~T a/', '~T P3/~T a/~T b/'):
            self.assertIn(d, line[0])
        self.assertIn('3 folder(s)', line[0])
        self.assertTrue(any('transfers/' in x for x in expected), expected)    # still named apart

    def test_mixed_dir_path_fails(self):
        for bad in ('~T P3/owner/', 'drums/~T x/', 'plain/'):
            diffs, expected = self.dirs_case({'~T P3/', bad})
            self.assertEqual(diffs, [".tree: 'D %s' is new" % bad], bad)
            self.assertTrue(any('~T P3/' in x for x in expected), expected)

    def test_t_dir_with_a_file_still_fails(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.folders.add('~T P3/')
        f.files['~T P3/~T f.txt'] = 3                  # an F line is never waived, ~T or not
        _said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [".tree: 'F ~T P3/~T f.txt\\t3' is new"])

    def test_t_only_dir(self):
        self.assertTrue(O.t_only_dir('D ~T a/~T b/'))
        self.assertFalse(O.t_only_dir('D ~T a/b/'))
        self.assertFalse(O.t_only_dir('D transfers/'))
        self.assertFalse(O.t_only_dir('P ~T a/~T x.elemod\t~T x.elemod'))
        self.assertFalse(O.t_only_dir('F ~T a\t3'))

    def units_case(self, f, after):
        """Back up f, clear it, let the run's boots leave `after` as .units, restore -> (diffs, expected)."""
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.add('~T RUN.elemod', b'RUN', on=True, at='transfers/~T RUN.elemod')
        f.units = after
        _s, diffs, expected = O.restore(tel, man, back=0, wait=5)
        return diffs, expected

    def test_units_none_before_written_by_a_boot(self):
        f = FakeTelos3()                                     # no .store, no .units before the run
        empty = store_bytes(units=True, knobs=([], []))      # what a boot writes with no CCs or knob runs
        diffs, expected = self.units_case(f, empty)
        self.assertEqual(diffs, [])
        self.assertTrue(any(x.startswith('.units: %d bytes the run\'s boots wrote' % len(empty)) and
                            'nothing live' in x for x in expected), expected)
        self.assertEqual(f.units, empty)                     # nothing sent back over it: there was none

    def test_units_none_before_freed_records_are_the_runs(self):
        f = FakeTelos3()
        after = store_bytes(units=True, freed_ccs=[('~T', 'x', 20)], knobs=([], [('~T', 1, 2)]))
        diffs, expected = self.units_case(f, after)
        self.assertEqual(diffs, [])
        self.assertTrue(any('1 freed CC(s), 1 freed knob run(s) of mod ~T' in x for x in expected), expected)

    def test_units_none_before_freed_machines_are_the_runs(self):
        f = FakeTelos3()                                     # drive-loader-ar2 machine slots: header flags bit 1
        after = store_bytes(units=True, machines=([], [('ms-a', 34, 3), ('ms-a', 35, 8), ('ms-b', 36, 8)]))
        diffs, expected = self.units_case(f, after)
        self.assertEqual(diffs, [])
        self.assertTrue(any('3 freed machine slot(s) of mod ms-a, ms-b' in x for x in expected), expected)

    def test_units_none_before_live_machine_fails(self):
        f = FakeTelos3()
        diffs, _e = self.units_case(f, store_bytes(units=True, machines=([('kick', 35, 8)], [])))
        self.assertTrue(any('it holds 1 machine slot(s) (of kick)' in d for d in diffs), diffs)

    def test_store_with_machine_slots_reads(self):
        raw = store_bytes(fields=[('kick', 'tune', 1, 100, 7)], machines=([], [('ms-b', 36, 8)]))
        self.assertEqual(O.store_fields(raw)['kick']['present'], [(1, 'tune', 100, 7)])

    def test_units_none_before_live_records_fail(self):
        f = FakeTelos3()
        after = store_bytes(units=True, ccs=[('kick', 'tune', 21)], knobs=([('kick', 4, 2)], []))
        diffs, _e = self.units_case(f, after)
        self.assertTrue(any('.units there, and there was none: it holds 1 CC(s), 1 knob run(s) (of kick)' in d
                            for d in diffs), diffs)
        f = FakeTelos3()
        self.dir = tempfile.mkdtemp(dir=TE.TMP)
        diffs, _e = self.units_case(f, store_bytes(units=True, parked=[('kick', 'tune', 1, 100, 7)]))
        self.assertTrue(any('it holds 1 field(s) (of kick)' in d for d in diffs), diffs)

    def test_units_none_before_unreadable_fails(self):
        f = FakeTelos3()
        bad = bytearray(store_bytes(units=True))
        bad[-1] ^= 1                                         # the header CRC no longer matches
        diffs, _e = self.units_case(f, bytes(bad))
        self.assertTrue(any(d.startswith('.units there, and there was none: not a .units this reads') for d in diffs),
                        diffs)

    def test_units_present_before_and_changed_fails(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        real = f.restart

        def restart():                                       # a boot that writes its own .units over the one sent
            real()
            f.units = store_bytes(units=True, knobs=([], []))
        f.restart = restart
        _s, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertTrue(any(d.startswith('.units differs') for d in diffs), diffs)

    def test_units_present_before_and_gone_fails(self):
        f = owner_unit()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        real = f.restart

        def restart():
            real()
            f.units = None
        f.restart = restart
        _s, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertIn('.units missing', diffs)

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
        Base.setUp(self)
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
        self.assertIn('still cleared for the go by p', out)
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

    def test_mods_active_restore_keeps_the_owner_store_cleared(self):
        """Go scope: mods-active restore writes the ~T active back only; owner-mods put-back puts the
        owner's store back."""
        self.assertEqual(self.d.owner_clear_stage(self.s, 'rytm', 'emulator', dict(name='p'))(0, '')[0], 0)
        rc, out = self.d.mods_stage(self.s, 'rytm', 'emulator', 'mods-active restore', self.dir)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('stays cleared for the go', out)
        self.assertNotIn('kick.elemod', self.f.lib)
        rc, out = self.d.mods_stage(self.s, 'rytm', 'emulator', 'owner-mods put-back', self.dir)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok owner-mods put-back: owner store put back', out)
        self.assertIn('kick.elemod', self.f.lib)
        rc, out = self.d.mods_stage(self.s, 'rytm', 'emulator', 'owner-mods put-back', self.dir)(0, '')
        self.assertEqual(rc, 1, out)                             # nothing cleared any more
        self.assertIn('no clear-for-run record pending', out)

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

    def go_with_flash(self, order, flash_build=b'BUILD-024', pass_build=b'BUILD-024', proto=2):
        """go_request over a flash plan F1 and an owner-mods plan, in the order given, with the
        last hardware INFO at proto and the owner plan's emulator pass on pass_build."""
        builds = {}
        for name, data in (('f1', flash_build), ('pass', pass_build), ('base', b'BUILD-022')):
            path = os.path.join(self.dir, name + '.syx')
            with open(path, 'wb') as fh:
                fh.write(data)
            builds[name] = path
        paths = {'F1': os.path.join(self.dir, 'f1.txt'),
                 'OWN': self.plan('owner-mods = clear-for-run', '[start]\nwait 1\nowner-mods put-back\n')}
        with open(paths['F1'], 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = F1\nunit = rytm\nflash = %s\nos = %s\n\n[start]\nwait 1\n'
                     % (builds['f1'], builds['base']))
        pass_sha = daemon.sha256(builds['pass'])
        real = self.d.plan_info

        def plan_info(path):                 # the plan checker's start-check rules are not what is tested
            info = real(path)
            info['check']['errors'] = []
            return info
        self.d.plan_info = plan_info
        self.d.plan_pass = lambda info: ({'os': pass_sha, 'owner_protocol': 3, 'time': 0, 'run_dir': 'r'}
                                         if info.get('owner_clear') else {'os': None, 'time': 0, 'run_dir': 'r'})
        self.d.start_lines = lambda info, os_sha: ([], [])
        self.d.gate_line = lambda *a: ''
        s = daemon.Session('test-owner-go', os.getpid(), TE.TMP)
        p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(p, {'protocol': proto, 'time': 0})
        self.addCleanup(os.remove, p)
        return self.d.go_request(s, {'plans': [paths[n] for n in order]})[1], daemon.sha256(builds['f1'])

    def test_go_accepts_an_earlier_flash_of_the_pass_build(self):
        body, sha = self.go_with_flash(['F1', 'OWN'])
        self.assertIn('hardware INFO said 2; accepted because plan F1 flashes %s, run start re-asks INFO' % sha,
                      body)

    def test_go_refused_with_no_flash(self):
        with self.assertRaisesRegex(daemon.Refused, 'last answered TELOS protocol 2'):
            self.go_with_flash(['OWN'])

    def test_go_refused_when_the_flash_is_another_build(self):
        with self.assertRaisesRegex(daemon.Refused, 'last answered TELOS protocol 2'):
            self.go_with_flash(['F1', 'OWN'], flash_build=b'BUILD-023')

    def test_go_refused_when_the_flash_comes_after(self):
        with self.assertRaisesRegex(daemon.Refused, 'last answered TELOS protocol 2'):
            self.go_with_flash(['OWN', 'F1'])

    def test_go_gate_flash_needs_a_protocol3_pass(self):
        info = self.d.plan_info(self.plan('owner-mods = clear-for-run'))
        p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(p, {'protocol': 2, 'time': 0})
        self.addCleanup(os.remove, p)
        self.assertEqual(self.d.owner_clear_gate(info, {'os': 'abc', 'owner_protocol': 3}, ('F1', 'abc')), [])
        why = self.d.owner_clear_gate(info, {'os': 'abc', 'owner_protocol': 2}, ('F1', 'abc'))
        self.assertTrue(any('last answered TELOS protocol 2' in w for w in why), why)
        self.assertTrue(any('protocol-3 loader' in w for w in why), why)


class GoScopeWiring(Base):
    """Go scope (decided 2026-12-20): one clear per go and unit, the store kept cleared across the go's
    plans and hand steps with the run's ~T items as they were left, the put-back once (the last plan's
    owner-mods put-back, or release after a failure), and a crash's record."""
    setUp = DaemonWiring.setUp
    clean = DaemonWiring.clean
    daemon = DaemonWiring.daemon
    VH = '~T velocity-humanise-1.1.elemod'

    def stage(self, name, role, go='G1', tgt='hardware', d=None, s=None):
        info = dict(name=name, path=os.path.join(self.dir, name + '.txt'), owner_role=role, go=go)
        return (d or self.d).owner_clear_stage(s or self.s, 'rytm', tgt, info)(0, '')

    def owner_writes(self):
        return [c for c in self.writes(self.f) if '--owner' in c]

    def release(self, d=None, s=None):
        d, s = d or self.d, s or self.s
        d.check_connected = lambda u, t: None
        d.busy_port = lambda u, t, what=None: types_port()
        real_mine = daemon.elklock.mine
        daemon.elklock.mine = lambda h, session=None: True
        self.addCleanup(setattr, daemon.elklock, 'mine', real_mine)
        d.empty_test_slots = lambda s, u: (True, [])
        return d.t_release(s, {'unit': 'rytm', 'note': 'x', 'accept_drive_left': True, 'accept_slots_left': True})

    def test_multi_plan_go_clears_once_keeps_t_and_puts_back_once(self):
        rc, out = self.stage('S0', 'cleared')
        self.assertEqual(rc, 0, out)
        self.assertIn('ok owner-mods backup', out)
        rec = O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))
        self.assertEqual((rec['go'], rec['plan']), ('G1', 'S0'))
        restarts, owner_w = self.f.restarts, len(self.owner_writes())
        # D1's steps: ~T A sent on; then the owner's hand step in the shop view (outside elkbench)
        self.f.add(self.VH, b'VH-1.1', on=True, at='transfers/' + self.VH)
        for name in ('D1', 'D2'):
            rc, out = self.stage(name, 'found')
            self.assertEqual(rc, 0, out)
            self.assertIn('still cleared for the go by S0', out)
            self.assertEqual(self.s.owner_run[('rytm', 'hardware')],
                             {'start': 'found', 'cleared_by': os.path.join(self.dir, 'S0.txt')})
        self.assertEqual(self.f.restarts, restarts)              # no second clear: no restart, no owner write
        self.assertEqual(len(self.owner_writes()), owner_w)
        self.assertIn(self.VH, self.f.active)                    # the run's ~T item as D1 left it
        self.assertEqual(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))['manifest'], rec['manifest'])
        # D3 ends with owner-mods put-back: the one put-back
        rc, out = self.d.mods_stage(self.s, 'rytm', 'hardware', 'owner-mods put-back', self.dir)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertIn('read back the same', out)
        self.assertEqual([n for n in self.f.active if not n.startswith('~T ')], ['snare.elemod', LONG, 'kick.elemod'])
        self.assertNotIn(self.VH, self.f.active)                 # switched off by the put-back, deleted at release
        self.assertIsNone(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware')))
        n = len(self.owner_writes())
        out = self.release()
        self.assertFalse(any('owner store put back' in l for l in out), out)
        self.assertEqual(len(self.owner_writes()), n)            # release did not put it back a second time

    def test_failed_middle_plan_keeps_it_cleared_until_release(self):
        self.assertEqual(self.stage('S0', 'cleared')[0], 0)
        self.f.add(self.VH, b'VH-1.1', on=True, at='transfers/' + self.VH)
        self.assertEqual(self.stage('D1', 'found')[0], 0)
        # D2 fails: its pass cleared the store itself, so it does not run on this go's cleared store
        n = len(self.writes(self.f))
        rc, out = self.stage('D2', 'cleared')
        self.assertEqual(rc, 1, out)
        self.assertIn('S0 of this go has cleared it already', out)
        self.assertEqual(len(self.writes(self.f)), n)            # nothing written, nothing put back
        self.assertEqual(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware'))['status'], 'cleared')
        # the go's last plan never runs; release puts the store back, once, after the ~T cleanup
        out = self.release()
        self.assertTrue(any('owner store put back' in l and 'read back the same' in l for l in out), out)
        self.assertEqual([n for n in self.f.active if not n.startswith('~T ')], ['snare.elemod', LONG, 'kick.elemod'])
        self.assertIsNone(O.pending(self.d.owner_state(self.s, 'rytm', 'hardware')))

    def test_precondition_and_go_checks_write_nothing(self):
        n = len(self.writes(self.f))
        rc, out = self.stage('D1', 'found')                      # found, and nothing of this go cleared it
        self.assertEqual(rc, 1, out)
        self.assertIn('no plan of this go has cleared', out)
        self.assertEqual(len(self.writes(self.f)), n)
        self.assertEqual(self.stage('S0', 'cleared')[0], 0)
        n = len(self.writes(self.f))
        rc, out = self.stage('D1', 'found', go='G2')             # another go of the same session
        self.assertEqual(rc, 1, out)
        self.assertIn('another go', out)
        self.assertEqual(len(self.writes(self.f)), n)

    def test_crash_mid_go_restores_from_the_record(self):
        self.assertEqual(self.stage('S0', 'cleared')[0], 0)
        self.f.add(self.VH, b'VH-1.1', on=True, at='transfers/' + self.VH)
        self.assertEqual(self.stage('D1', 'found')[0], 0)
        d2 = self.daemon(self.f)                                 # the daemon went: a new one, a new session
        s2 = daemon.Session('test-goscope-after-crash', os.getpid(), TE.TMP)
        lines = d2.owner_pending_lines(['rytm'])
        self.assertTrue(lines and 'CLEARED and not back' in lines[0], lines)
        self.assertEqual(O.pending(d2.owner_state(s2, 'rytm', 'hardware'))['plan'], 'S0')
        ok, lines = d2.owner_restore(s2, 'rytm', 'hardware', [])
        self.assertTrue(ok, lines)
        self.assertEqual([n for n in self.f.active if not n.startswith('~T ')], ['snare.elemod', LONG, 'kick.elemod'])
        self.assertEqual(d2.owner_pending_lines(['rytm']), [])

    def test_emulator_chain_records_cleared_then_found(self):
        self.assertEqual(self.stage('S0', None, go=None, tgt='emulator')[0], 0)
        s0 = os.path.join(self.dir, 'S0.txt')
        self.assertEqual(self.s.owner_run[('rytm', 'emulator')], {'start': 'cleared', 'cleared_by': s0})
        self.f.add(self.VH, b'VH-1.1', on=True, at='transfers/' + self.VH)
        rc, out = self.stage('D1', None, go=None, tgt='emulator')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.s.owner_run[('rytm', 'emulator')], {'start': 'found', 'cleared_by': s0})
        self.assertIn(self.VH, self.f.active)                    # V1 finds it on
        rc, out = self.d.mods_stage(self.s, 'rytm', 'emulator', 'owner-mods put-back', self.dir)(0, '')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.stage('S0b', None, go=None, tgt='emulator')[0], 0)    # a new chain clears again
        self.assertEqual(self.s.owner_run[('rytm', 'emulator')]['start'], 'cleared')


def chain_info(name, own=False, back=False, flash=None, unit='rytm'):
    return dict(name=name, path='/p/%s.txt' % name, unit=unit, owner_clear=own, owner_putback=back, flash=flash)


class GoChain(unittest.TestCase):
    """owner_chain: the go's order, per unit (the mixed setting refused), and owner_role_gate."""

    def setUp(self):
        self.d = daemon.Daemon()

    def chain(self, *infos):
        roles, errors = self.d.owner_chain(list(infos))
        return {infos[i]['name']: (r, f['name']) for i, (r, f) in roles.items()}, errors

    def test_the_shop_update_go(self):
        roles, errors = self.chain(chain_info('F1', flash='p24t'), chain_info('S0', True), chain_info('D1', True),
                                   chain_info('D2', True), chain_info('D3', True), chain_info('P3', True, True),
                                   chain_info('F2', flash='stock'))
        self.assertEqual(errors, [])
        self.assertEqual(roles, {'S0': ('clears', 'S0'), 'D1': ('finds', 'S0'), 'D2': ('finds', 'S0'),
                                 'D3': ('finds', 'S0'), 'P3': ('finds', 'S0')})

    def test_mixed_refused(self):
        _r, e = self.chain(chain_info('S0', True), chain_info('X'), chain_info('D3', True, True))
        self.assertTrue(any('X runs on the rytm while the owner store is cleared' in x for x in e), e)
        _r, e = self.chain(chain_info('S0', True), chain_info('F2', flash='stock'), chain_info('D3', True, True))
        self.assertTrue(any('F2' in x and 'it flashes' in x for x in e), e)
        _r, e = self.chain(chain_info('S0', True), chain_info('D3', True), chain_info('F2', flash='stock'))
        self.assertTrue(any('F2' in x and 'it flashes' in x for x in e), e)
        self.assertTrue(any('leaves the rytm\'s owner store cleared' in x for x in e), e)
        _r, e = self.chain(chain_info('S0', True, True), chain_info('D1', True, True))
        self.assertTrue(any('one clear per go' in x for x in e), e)
        # another unit's plan between is not this unit's; a plain plan before the clear is fine
        _r, e = self.chain(chain_info('X'), chain_info('S0', True), chain_info('A4', unit='a4'),
                           chain_info('D3', True, True))
        self.assertEqual(e, [])

    def test_role_gate(self):
        s0, d1 = chain_info('S0', True), chain_info('D1', True)
        g = self.d.owner_role_gate
        self.assertIsNone(g(s0, {'owner_start': 'cleared'}, 'clears', s0))
        self.assertIsNone(g(s0, {}, 'clears', s0))                # a pass from before go scope cleared itself
        self.assertIn('found the owner store already cleared', g(s0, {'owner_start': 'found'}, 'clears', s0))
        self.assertIsNone(g(d1, {'owner_start': 'found', 'owner_cleared_by': '/p/S0.txt'}, 'finds', s0))
        self.assertIn('cleared the owner store itself', g(d1, {'owner_start': 'cleared'}, 'finds', s0))
        self.assertIn('cleared the owner store itself', g(d1, {}, 'finds', s0))
        self.assertIn('run the chain from S0', g(d1, {'owner_start': 'found', 'owner_cleared_by': '/p/Z.txt'},
                                                 'finds', s0))


@unittest.skipUnless(TE.ANALOGHEALTH, 'needs analoghealth (testplan reads the plans)')
class GoScopePlans(unittest.TestCase):
    """The go and check_plan over real plan files: put-back step rules, the chain's passes, the go text."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TE.TMP)
        self.d = daemon.Daemon()
        real = self.d.plan_info

        def plan_info(path):
            info = real(path)
            info['check']['errors'] = []
            return info
        self.d.plan_info = plan_info
        self.d.start_lines = lambda info, os_sha: ([], [])
        self.d.gate_line = lambda *a: ''
        p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(p, {'protocol': 3, 'time': 0})
        self.addCleanup(os.remove, p)
        self.passes = {}
        self.d.plan_pass = lambda info: self.passes.get(info['name'])

    def plan(self, name, extra='owner-mods = clear-for-run', body='[start]\nwait 1\n'):
        p = os.path.join(self.dir, name + '.txt')
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = %s\nunit = rytm\n%s\n%s' % (name, extra, body))
        return p

    def ep(self, start=None, by=None):
        e = {'os': None, 'owner_protocol': 3, 'time': 0, 'run_dir': 'r'}
        if start:
            e['owner_start'] = start
        if by:
            e['owner_cleared_by'] = by
        return e

    def go(self, plans):
        s = daemon.Session('test-goscope-go', os.getpid(), TE.TMP)
        return self.d.go_request(s, {'plans': plans})[1]

    def test_put_back_step_rules(self):
        with self.assertRaisesRegex(daemon.Refused, 'without owner-mods = clear-for-run'):
            daemon.Daemon().plan_info(self.plan('A', '', '[start]\nwait 1\nowner-mods put-back\n'))
        with self.assertRaisesRegex(daemon.Refused, 'last step, once'):
            daemon.Daemon().plan_info(self.plan('B', body='[start]\nowner-mods put-back\nwait 1\n'))
        with self.assertRaisesRegex(daemon.Refused, 'put-back'):
            daemon.Daemon().plan_info(self.plan('C', body='[start]\nwait 1\nowner-mods keep\n'))
        with self.assertRaisesRegex(daemon.Refused, r'\[on fail\] section'):
            daemon.Daemon().plan_info(self.plan('F', body='[start]\nwait 1\n\n[on fail]\nowner-mods put-back\n'))
        daemon.Daemon().plan_info(self.plan('G', body='[start]\nwait 1\nowner-mods put-back\n\n[on fail]\nshot x.png\n'))
        info = daemon.Daemon().plan_info(self.plan('D', body='[start]\nwait 1\nowner-mods put-back\n'))
        self.assertTrue(info['owner_putback'])
        plain = daemon.Daemon().plan_info(self.plan('E', body='[start]\nwait 1\n'))
        self.assertNotEqual(info['key'], plain['key'])           # the put-back is in what the pass vouches for

    def test_chain_go_accepted_with_its_text(self):
        s0, d1 = self.plan('S0'), self.plan('D1')
        d3 = self.plan('D3', body='[start]\nwait 1\nowner-mods put-back\n')
        self.passes = {'S0': self.ep('cleared', s0), 'D1': self.ep('found', s0), 'D3': self.ep('found', s0)}
        body = self.go([s0, d1, d3])
        self.assertIn('CLEARED ONCE FOR THE GO, PUT BACK AT ITS END', body)
        self.assertIn('owner store: this plan clears it for the go', body)
        self.assertEqual(body.count('finds it cleared by S0 of this go'), 2)
        self.assertIn('ENDS WITH owner-mods put-back', body)
        self.assertIn('the store stays cleared after it', body)

    def test_chain_go_refused_on_a_pass_from_the_wrong_start(self):
        s0, d1 = self.plan('S0'), self.plan('D1')
        d3 = self.plan('D3', body='[start]\nwait 1\nowner-mods put-back\n')
        self.passes = {'S0': self.ep('cleared', s0), 'D1': self.ep('cleared', d1), 'D3': self.ep('found', s0)}
        with self.assertRaisesRegex(daemon.Refused, 'D1.*cleared the owner store itself'):
            self.go([s0, d1, d3])
        self.passes['D1'] = self.ep('found', s0)
        self.passes['S0'] = self.ep('found', d1)
        with self.assertRaisesRegex(daemon.Refused, 'S0.*found the owner store already cleared'):
            self.go([s0, d1, d3])

    def test_mixed_go_and_check_plan_refused(self):
        s0, x = self.plan('S0'), self.plan('X', '')
        d3 = self.plan('D3', body='[start]\nwait 1\nowner-mods put-back\n')
        self.passes = {'S0': self.ep('cleared', s0), 'X': self.ep(), 'D3': self.ep('found', s0)}
        with self.assertRaisesRegex(daemon.Refused, 'X runs on the rytm while the owner store is cleared'):
            self.go([s0, x, d3])
        s = daemon.Session('test-goscope-check', os.getpid(), TE.TMP)
        out = self.d.t_check_plan(s, {'plans': [s0, x, d3]})
        self.assertTrue(out[0].startswith('refused'), out)
        self.assertTrue(any(l.startswith('refused: owner-mods = clear-for-run: X runs') for l in out), out)
        out = self.d.t_check_plan(s, {'plans': [s0, d3]})
        self.assertTrue(out[0].startswith('ok'), out)
        self.assertTrue(any('finds it cleared by S0' in l for l in out), out)


@TE.needs_runner
class GoScopeRunPlan(unittest.TestCase):
    """The chain through t_run_plan itself: the emulator's clear stage, the run's end (no put-back there),
    the pass it records (owner_start, owner_cleared_by), the go over those passes, the unit's run of the
    chain's second plan (owner_role and go from its pass and token), and the flash refused while cleared."""
    setUp_ip = TE.InProcess.setUp
    tearDown = TE.InProcess.tearDown
    approve = TE.InProcess.approve

    def setUp(self):
        self.setUp_ip()
        self.f = owner_unit()
        self.d.modsgate = lambda s, unit, tgt, log, *a, timeout=900: self.f.call(*a)
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:7399'
        self.restart = O.Telos.restart
        O.Telos.restart = lambda tel, back, folder, wait=60: self.restart(tel, 0, folder, 5)
        self.addCleanup(setattr, O.Telos, 'restart', self.restart)
        for t in ('hardware', 'emulator'):
            p = self.d.owner_state(self.s, 'rytm', t)
            if os.path.exists(p):
                os.remove(p)
            self.addCleanup(lambda p=p: os.path.exists(p) and os.remove(p))
        real = self.d.plan_info

        def plan_info(path):                 # the plan checker's start rules are not what is tested
            info = real(path)
            info['check']['errors'] = []
            return info
        self.d.plan_info = plan_info
        self.dir = tempfile.mkdtemp(dir=TE.TMP)
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        p = os.path.join(daemon.STATE, 'unit-state', 'rytm-telos.json')
        daemon.write_json(p, {'protocol': 3, 'time': 0})
        self.addCleanup(os.remove, p)

    def plan(self, name, body='[start]\nwait 1\n'):
        p = os.path.join(self.dir, name + '.txt')
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write('format = 1\nname = %s\nunit = rytm\nowner-mods = clear-for-run\n\n%s' % (name, body))
        return p

    def emu_run(self, plan, ok=True):
        """t_run_plan on the emulator; its stages: the clear stage and any owner-mods step run against the
        fake loader (the runner's parts are not run), then the run's end with a PASS or FAIL line."""
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'emulator'})
        job, stages = self.started[-1]
        names = [getattr(x, '__name__', '') for x in stages]
        for x in stages:
            if callable(x) and getattr(x, '__name__', '') in ('owner-mods clear-for-run', 'owner-mods put-back'):
                rc, out = x(0, '')
                self.assertEqual(rc, 0, out)
        run = tempfile.mkdtemp(dir=TE.TMP)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': ok}, fh)
        self.done(job, 0 if ok else 1, 'P on the emulator: %s (3 steps, 1 s) - %s' % ('PASS' if ok else 'FAIL', run))
        return job, names

    def test_chain_passes_go_and_unit_run(self):
        s0, d1 = self.plan('S0'), self.plan('D1', '[start]\nwait 2\n')    # keys differ by steps, not names
        d3 = self.plan('D3', '[start]\nwait 1\nowner-mods put-back\n')
        job, names = self.emu_run(s0)
        self.assertEqual(names.count('owner-mods clear-for-run'), 1, names)
        self.assertEqual(job.state, 'pass', job.lines)
        self.assertTrue(any('stays cleared for the go' in l for l in job.lines), job.lines)
        self.assertNotIn('kick.elemod', self.f.lib)               # the run's end put nothing back
        self.f.add('~T velocity-humanise-1.1.elemod', b'VH', on=True, at='transfers/~T velocity-humanise-1.1.elemod')
        self.emu_run(d1)
        self.assertIn('~T velocity-humanise-1.1.elemod', self.f.active)   # what V1 needs, kept
        self.emu_run(d3)
        self.assertIn('kick.elemod', self.f.lib)                  # D3's put-back step
        self.assertNotIn('~T velocity-humanise-1.1.elemod', self.f.active)
        ps = {n: self.d.plan_pass(self.d.plan_info(p)) for n, p in (('S0', s0), ('D1', d1), ('D3', d3))}
        self.assertEqual((ps['S0']['owner_start'], ps['S0']['owner_cleared_by']), ('cleared', s0))
        self.assertEqual((ps['D1']['owner_start'], ps['D1']['owner_cleared_by']), ('found', s0))
        self.assertEqual((ps['D3']['owner_start'], ps['D3']['owner_put_back']), ('found', True))
        body = self.d.go_request(self.s, {'plans': [s0, d1, d3]})[1]
        self.assertIn('OWNER MODS CLEARED ONCE FOR THE GO', body)
        self.assertEqual(body.count('OWNER MODS CLEARED ONCE'), 1)            # the full line on S0 only
        self.assertEqual(body.count('OWNER MODS: kept cleared for the go'), 2)
        with self.assertRaisesRegex(daemon.Refused, 'D1.*found the owner store already cleared'):
            self.d.go_request(self.s, {'plans': [d1, d3]})                # D1's pass found S0's clear
        # the unit: the go, a claim, S0 then D1 through t_run_plan hardware
        token = self.approve(plans=[s0, d1, d3])
        subprocess_claim(self.s)
        self.d.check_connected = lambda unit, target: None
        for name, plan in (('S0', s0), ('D1', d1)):
            self.d.t_run_plan(self.s, {'plan': plan, 'target': 'hardware', 'approval': token})
            job, stages = self.started[-1]
            st = [x for x in stages if getattr(x, '__name__', '') == 'owner-mods clear-for-run'][0]
            rc, out = st(0, '')
            self.assertEqual(rc, 0, out)
            self.assertIn('ok owner-mods backup' if name == 'S0' else 'still cleared for the go by S0', out)
            self.done(job, 1 if name == 'D1' else 0, 'P: %s (1 steps, 1 s) - %s' % (
                'FAIL' if name == 'D1' else 'PASS', tempfile.mkdtemp(dir=TE.TMP)))
        rec = O.pending(O.state_path(daemon.STATE, 'rytm', 'hardware'))
        self.assertEqual((rec['go'], rec['plan'], rec['status']), (token, 'S0', 'cleared'))   # D1 failed: kept
        self.assertTrue(any('release puts it back' in l for l in job.lines), job.lines)
        stock = os.path.join(self.dir, 'stock.syx')
        with open(stock, 'wb') as fh:
            fh.write(b'STOCK')
        with self.assertRaisesRegex(daemon.Refused, 'owner store is cleared and not back.*Release now'):
            self.d.t_flash(self.s, {'unit': 'rytm', 'target': 'hardware', 'image': stock, 'approval': token})


def subprocess_claim(s):
    import subprocess, sys
    subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'elkbench test'],
                   env=s.env(), capture_output=True)


class P3Steps(Base):
    """The protocol-3 plan steps (modsteps telos tree, entries2, mkdir, link, unlink, store-send,
    backup-restore-t, info protocol=, long names, read match=) against the fake loader."""

    def setUp(self):
        super().setUp()
        self.f = owner_unit()
        self.d = daemon.Daemon()
        self.d.modsgate = lambda s, unit, tgt, log, *a, timeout=900: self.f.call(*a)
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.s = daemon.Session('test-p3-%s' % os.path.basename(self.dir), os.getpid(), TE.TMP)
        self.restart = O.Telos.restart
        O.Telos.restart = lambda tel, back, folder, wait=60: self.restart(tel, 0, folder, 5)
        self.addCleanup(setattr, O.Telos, 'restart', self.restart)
        self.mod = self.file('~T A.elemod', b'TEST-A' * 10)
        self.longmod = self.file('~T ' + 'L' * 40 + '.elemod', b'LONG-T' * 20)

    def file(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, 'wb') as fh:
            fh.write(data)
        return p

    def step(self, line):
        return self.d.mods_stage(self.s, 'rytm', 'emulator', line, self.dir)(0, '')

    def ok(self, line):
        rc, out = self.step(line)
        self.assertEqual(rc, 0, '%s: %s' % (line, out))
        return out

    def no(self, line, why):
        rc, out = self.step(line)
        self.assertEqual(rc, 1, '%s: %s' % (line, out))
        self.assertIn(why, out)
        return out

    def test_info_protocol(self):
        self.assertIn('count 5 >= entries 4', self.ok('telos info protocol=3'))
        self.no('telos info protocol=2', 'expected 2')
        real = self.f.call
        self.d.modsgate = lambda s, u, t, log, *a, timeout=900: (0, 'TELOS INFO OK count=1 entries=5 protocol=3\n') \
            if a[:2] == ('telos', 'info') else real(*a)
        self.no('telos info protocol=3', 'count at +26')

    def test_tree(self):
        out = self.ok('telos tree "has=D empty/inner/" "has=P drums/alt.elemod -> k2.elemod" '
                      '"has=P -> snare.elemod" "has=F notes/readme.txt" "not=P drums/k2.elemod" save t.txt')
        self.assertTrue(os.path.isfile(os.path.join(self.s.folder('rytm'), 'emulator', 't.txt')), out)
        self.no('telos tree "has=P drums/alt.elemod -> kick.elemod"', 'no line')
        self.f.folders.add('a/b/c/d/')
        self.no('telos tree', 'past 3 deep')
        self.f.folders.discard('a/b/c/d/')
        self.f.folders.add('.lib/')
        self.no('telos tree', '.lib')

    def test_entries2(self):
        self.ok('telos entries2 "has=%s" "not=~T X.elemod"' % LONG)
        self.no('telos entries2 "has=~T X.elemod"', '~T X.elemod not listed')
        real = self.f.call

        def call(*a):                     # ENTRY2 with a long name ahead of the short ones
            rc, out = real(*a)
            if a[:2] == ('telos', 'list') and '--short' not in a:
                lines = out.splitlines()
                out = '\n'.join([lines[-2]] + lines[:-2] + lines[-1:]) + '\n'
            return rc, out
        self.d.modsgate = lambda s, u, t, log, *a, timeout=900: call(*a)
        self.no('telos entries2', 'not ENTRY\'s list in order')

    def test_folders_and_pointers(self):
        self.ok('telos put "%s"' % self.mod)
        self.ok('telos mkdir "~T dir/~T sub"')
        self.ok('telos link "~T dir/~T sub/~T A.elemod" "~T A.elemod"')
        self.ok('telos link "~T dir/~T sub/~T A.elemod" "~T A.elemod"')        # the same pointer: OK
        self.ok('telos link "~T dir/~T B.elemod" "~T NONE.elemod" expect=NOT_FOUND')
        self.ok('telos unlink "transfers/~T A.elemod"')
        self.ok('telos tree "has=P ~T dir/~T sub/~T A.elemod -> ~T A.elemod" "not=P transfers/~T A.elemod"')
        self.ok('telos unlink "~T dir/~T sub/~T A.elemod"')
        self.ok('telos unlink "~T dir/~T sub/~T A.elemod" expect=NOT_FOUND')
        for bad in ('telos mkdir drums/x', 'telos link "drums/~T A.elemod" "~T A.elemod"',
                    'telos link "~T A.elemod" kick.elemod', 'telos unlink snare.elemod', 'telos unlink transfers/x.elemod'):
            with self.assertRaises(ValueError, msg=bad):
                daemon.modsteps.parse(bad, self.dir, 'rytm')

    def test_long_name_put_read_match(self):
        n = os.path.basename(self.longmod)
        self.ok('telos put "%s"' % self.longmod)
        self.ok('telos read "%s" match="%s"' % (n, self.longmod))
        self.no('telos read "%s" match="%s"' % (n, self.mod), 'sha256')
        self.ok('telos set "%s" on' % n)
        self.ok('telos set "%s" off' % n)
        self.ok('telos delete "%s"' % n)

    def test_store_send(self):
        self.ok('telos read .store save st.bin')
        self.ok('telos store-send saved:st.bin')
        self.ok('telos read .store.new match=saved:st.bin')
        self.assertIn(('rytm', 'emulator'), self.s.store_sent)
        junk = self.file('junk.bin', b'not a store')
        self.ok('telos store-send junk "%s" expect=BAD' % junk)
        with self.assertRaises(ValueError):
            daemon.modsteps.parse('telos store-send junk "%s"' % junk, self.dir, 'rytm')     # junk only expect=BAD
        self.no('telos store-send saved:none.bin', 'not in the run folder')

    def test_backup_restore_t(self):
        self.ok('telos put "%s" on' % self.mod)
        self.ok('telos put "%s"' % self.longmod)
        self.ok('telos mkdir "~T dir"')
        self.ok('telos link "~T dir/~T A.elemod" "~T A.elemod"')
        self.ok('telos unlink "transfers/~T A.elemod"')              # so the restore's upload pointer must go
        before = self.f.tree()
        out = self.ok('telos backup-restore-t')
        self.assertIn('came back', out)
        self.assertEqual(self.f.tree(), before)
        self.assertEqual([n for n in self.f.active if n.startswith('~T ')], ['~T A.elemod'])
        self.f.no_unlink = True
        self.no('telos backup-restore-t', 'answered TELOS UNLINK BAD')
        owner = {e for e in self.f.lib if not e.startswith('~T ')}
        self.assertEqual(len(owner), 5)                              # the owner's untouched throughout

    def test_protocol_2_unit_refuses_before_writing(self):
        self.f.protocol = 2
        n = len(self.writes(self.f))
        self.no('telos mkdir "~T dir"', 'needs protocol 3')
        self.no('telos read "%s"' % os.path.basename(self.longmod), 'needs protocol 3')
        self.assertEqual(len(self.writes(self.f)), n)

    def test_plan_rules(self):
        rules = lambda lines: daemon.modsteps.plan_rules([('s', lines)], here=self.dir)
        e, _f = rules(['telos tree'])
        self.assertTrue(any('telos info protocol=3' in x for x in e), e)
        e, _f = rules(['telos read "%s"' % os.path.basename(self.longmod)])
        self.assertTrue(any('telos info protocol=3' in x for x in e), e)
        e, _f = rules(['telos info protocol=3', 'telos tree', 'telos entries2', 'telos backup-restore-t'])
        self.assertEqual(e, [])
        e, _f = rules(['telos info protocol=3', 'telos store-send saved:st.bin'])
        self.assertTrue(any('no earlier `telos read .store save st.bin`' in x for x in e), e)
        e, f = rules(['telos info protocol=3', 'telos read .store save st.bin', 'telos store-send saved:st.bin',
                      'telos read .store.new match=saved:st.bin'])
        self.assertEqual(e, [])
        self.assertTrue(any('SENDS' in x or 'writes the unit\'s .store back' in x for x in f), f)
        e, _f = rules(['telos info protocol=3', 'telos read .store.new match=saved:x.bin'])
        self.assertTrue(any('no earlier read of this plan saved' in x for x in e), e)
        self.assertIn('STAYS after release', daemon.modsteps.go_note('telos mkdir "~T d"'))
        self.assertIn('64-byte field', daemon.modsteps.go_note('telos read "%s"' % ('~T ' + 'x' * 40 + '.elemod')))
        self.assertEqual(daemon.modsteps.go_note('telos info'), '')


class ReverseOff(Base):
    """SET off checks the set that is left (drive-loader's requires): every switch-off of several mods
    goes from the last line of /mods/active back, every switch-on in the order it was."""

    def pair(self, f=None, t=''):
        """smpl-machines on, then temposlice, which requires it (the Rytm's NO_FIT of 2026-12-20)."""
        f = f or FakeTelos3()
        a, b = t + 'smpl-machines-0.6.elemod', t + 'temposlice-0.4.elemod'
        f.add(a, b'SMPL' * 9, on=True, at=a)
        f.add(b, b'TEMPO' * 7, on=True, at=b)
        f.requires[b] = {a}
        return f, a, b

    def test_forward_order_answers_no_fit(self):
        f, a, b = self.pair()
        rc, out = f.call('telos', 'set', a, 'off', '--owner', '--manifest', __file__)
        self.assertIn('TELOS SET NO_FIT %s off' % a, out)
        self.assertEqual(f.active, [a, b])
        with self.assertRaisesRegex(O.Fail, 'NO_FIT %s' % a):
            O.Telos(f.call, manifest=__file__).ask('set', a, 'off', owner=True)

    def test_clear_and_put_back_of_a_dependent_pair(self):
        f, a, b = self.pair()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        said = O.clear(tel, man, back=0, wait=5)
        self.assertEqual(said[:2], ['set off %s' % b, 'set off %s' % a])
        self.assertEqual(f.lib, {})
        # the run's own dependent pair, on, which the put-back switches off too
        _f, ta, tb = self.pair(f, '~T ')
        said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [], said)
        self.assertEqual(f.active, [a, b])                    # on in the order it was
        offs = [c[2] for c in f.calls if c[1] == 'set' and c[3] == 'off']
        self.assertEqual(offs, [b, a, tb, ta])
        ons = [c[2] for c in f.calls if c[1] == 'set' and c[3] == 'on']
        self.assertEqual(ons, [a, b])

    def test_put_back_reverse_with_owner_and_run_lines_mixed(self):
        f, a, b = self.pair()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        O.clear(tel, man, back=0, wait=5)
        f.add('~T X.elemod', b'XX', on=True, at='~T X.elemod')
        f.requires['~T X.elemod'] = set()
        # an upload the restore made itself is on too: both of the owner's and the run's go off by active
        f.active = ['~T X.elemod']
        said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [], said)

    def test_no_fit_in_reverse_order_fails_naming_the_mod(self):
        f, a, b = self.pair()
        f.add('~T NEEDS.elemod', b'N', on=True, at='~T NEEDS.elemod')
        f.requires['~T NEEDS.elemod'] = {b}                    # the run's mod, left on by the clear, needs b
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        with self.assertRaises(O.Fail) as c:
            O.clear(tel, man, back=0, wait=5)
        msg = str(c.exception)
        self.assertIn('telos set %s off answered TELOS SET NO_FIT %s off' % (b, b), msg)
        self.assertIn('nothing switched off before it', msg)
        self.assertIn('still on: %s, %s' % (b, a), msg)
        self.assertEqual(f.active, [a, b, '~T NEEDS.elemod'])
        # the store is as backed up: the put-back writes nothing
        said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [])
        self.assertTrue(any('reads as backed up' in x for x in said), said)

    def test_put_back_over_a_failed_clear_that_was_written_to(self):
        """The 2026-12-20 Rytm state: the clear's first SET off answered NO_FIT, then a put-back by older
        code put the files and links back before its own SET off failed. untouched() can not vouch for
        it, so the put-back runs whole, offs from the last line back, and the read-back decides."""
        f, a, b = self.pair()
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        f.requires[b] = {a}
        f.call('telos', 'set', a, 'off', '--owner', '--manifest', man)          # forward: NO_FIT, nothing changed
        self.assertEqual(f.active, [a, b])
        real = O.untouched
        O.untouched = lambda tel, m: False
        self.addCleanup(setattr, O, 'untouched', real)
        said, diffs, _e = O.restore(tel, man, back=0, wait=5)
        self.assertEqual(diffs, [], said)
        self.assertEqual(f.active, [a, b])
        self.assertEqual([c[2] for c in f.calls if c[1] == 'set' and c[3] == 'off'][1:], [b, a])

    def test_half_switched_is_said(self):
        f, a, b = self.pair()
        c3 = 'c-0.1.elemod'
        f.add(c3, b'C', on=True, at=c3)
        f.add('~T NEEDS.elemod', b'N', on=True, at='~T NEEDS.elemod')
        f.active = [a, b, c3, '~T NEEDS.elemod']
        f.requires['~T NEEDS.elemod'] = {b}
        tel = self.tel(f)
        man = O.backup(tel, self.dir, 'rytm')
        with self.assertRaisesRegex(O.Fail, 'switched off before it: %s; still on: %s, %s' % (c3, b, a)):
            O.clear(tel, man, back=0, wait=5)


class ReverseOffDaemon(Base):
    """backup-restore-t, the protocol-2 mods-active restore and the release's removal, on a dependent
    `~T ` pair."""
    step, ok = P3Steps.step, P3Steps.ok

    def setUp(self):
        super().setUp()
        self.d = daemon.Daemon()
        self.d.modsgate = lambda s, unit, tgt, log, *a, timeout=900: self.f.call(*a)
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.s = daemon.Session('test-ro-%s' % os.path.basename(self.dir), os.getpid(), TE.TMP)
        self.restart = O.Telos.restart
        O.Telos.restart = lambda tel, back, folder, wait=60: self.restart(tel, 0, folder, 5)
        self.addCleanup(setattr, O.Telos, 'restart', self.restart)
        self.f = FakeTelos3()
        self.f.add('~T A.elemod', b'A' * 9, on=True, at='~T A.elemod')
        self.f.add('~T B.elemod', b'B' * 9, on=True, at='~T B.elemod')
        self.f.requires['~T B.elemod'] = {'~T A.elemod'}

    def offs(self):
        return [c[2] for c in self.f.calls if c[1] == 'set' and c[3] == 'off']

    def test_backup_restore_t(self):
        out = self.ok('telos backup-restore-t')
        self.assertIn('came back', out)
        self.assertEqual(self.offs(), ['~T B.elemod', '~T A.elemod'])
        self.assertEqual(self.f.active, ['~T A.elemod', '~T B.elemod'])

    def test_mods_active_restore(self):
        ok, line = self.d.telos_restore(self.s, 'rytm', 'emulator', [], dict(active=None, on=[]))
        self.assertTrue(ok, line)
        self.assertEqual(self.offs(), ['~T B.elemod', '~T A.elemod'])
        self.assertEqual(self.f.active, [])

    def test_mods_active_restore_no_fit_names_the_mod(self):
        self.f.add('~T C.elemod', b'C', on=True, at='~T C.elemod')
        self.f.requires['~T C.elemod'] = {'~T B.elemod'}
        ok, line = self.d.telos_restore(self.s, 'rytm', 'emulator', [], dict(active=None, on=['~T C.elemod']))
        self.assertFalse(ok)
        self.assertIn('telos set ~T B.elemod off answered TELOS SET NO_FIT', line)
        self.assertIn('still on: ~T B.elemod, ~T A.elemod', line)

    def test_release_remove_no_fit_sets_nothing_off_forwards(self):
        self.f.running = set()
        self.f.add('~T C.elemod', b'C', on=True, at='~T C.elemod')   # not the release's: it stays, and needs B
        self.f.requires['~T C.elemod'] = {'~T B.elemod'}
        ok, lines = self.d.telos_remove(self.s, 'rytm', [], ['~T A.elemod', '~T B.elemod'])
        self.assertFalse(ok)
        text = ' / '.join(lines)
        self.assertIn('/mods/~T B.elemod: telos set off answered TELOS SET NO_FIT', text)
        self.assertIn('still on: ~T B.elemod, ~T A.elemod', text)
        self.assertEqual(self.offs(), ['~T B.elemod'])                 # A not then set off in another order
        self.assertEqual(self.f.active, ['~T A.elemod', '~T B.elemod', '~T C.elemod'])

    def test_mods_active_restore_switches_on_in_the_saved_order(self):
        self.f.active, self.f.running = [], set()
        self.f.requires = {'~T A.elemod': {'~T B.elemod'}}             # A, sorted first, needs B
        keep = os.path.join(self.dir, 'saved-active.bin')
        with open(keep, 'wb') as fh:
            fh.write(b'.lib/~T B.elemod 00000000\n.lib/~T A.elemod 00000000\n')
        ok, line = self.d.telos_restore(self.s, 'rytm', 'emulator', [],
                                        dict(active=keep, on=['~T A.elemod', '~T B.elemod']))
        self.assertEqual(self.f.active, ['~T B.elemod', '~T A.elemod'], line)

    def test_release_remove(self):
        self.f.running = set()                                 # on since the last boot: DELETE takes it once off
        ok, lines = self.d.telos_remove(self.s, 'rytm', [], ['~T A.elemod', '~T B.elemod'])
        self.assertTrue(ok, lines)
        self.assertEqual(self.offs(), ['~T B.elemod', '~T A.elemod'])
        self.assertEqual(self.f.lib, {})


if __name__ == '__main__':
    unittest.main()
