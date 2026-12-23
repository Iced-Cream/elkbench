# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for modsteps.py (the Drive Loader plan steps) and their plan checker rules."""
import os
import tempfile
import unittest

import modsteps
import plancheck

STATUS = """drive-loader route
folder /mods
last: -
io: 1 6 1100399720 9761
check: 0/0 /mods
boot: 311705 us (checks 25127, link 279801, inits 6776)
dl256-001 loaded 0 0
dl256-002 loaded 0 0
"""


class Parse(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.f = os.path.join(self.d, 'a.elemod')
        with open(self.f, 'wb') as fh:
            fh.write(b'x' * 100)

    def test_put(self):
        st = modsteps.parse('mods-put "~T BASE" a.elemod', self.d)
        self.assertEqual(st['folder'], '~T BASE')
        self.assertEqual(st['files'], [self.f])
        self.assertEqual(modsteps.put_files([('s', ['mods-put "~T BASE" a.elemod'])], self.d), [self.f])

    def test_put_new(self):
        """--new: an upload into a folder that isn't there (the loader makes it); no mkdir."""
        st = modsteps.parse('mods-put "~T MF" --new a.elemod', self.d)
        self.assertEqual((st['folder'], st['files'], st['new']), ('~T MF', [self.f], True))
        self.assertFalse(modsteps.parse('mods-put "~T MF" a.elemod', self.d)['new'])
        self.assertEqual(modsteps.put_files([('s', ['mods-put "~T MF" --new a.elemod'])], self.d), [self.f])
        with self.assertRaises(ValueError):
            modsteps.parse('mods-put "~T MF" --new', self.d)

    def test_put_refusals(self):
        for line, why in [('mods-put BASE a.elemod', '~T'), ('mods-put "~T BASE" b.elemod', 'no such'),
                          ('mods-put "~T bad lower" a.elemod', '~T'), ('mods-put "~T X/Y" a.elemod', '~T'),
                          ('mods-put "~T BASE"', 'at least one')]:
            with self.assertRaises(ValueError, msg=line) as c:
                modsteps.parse(line, self.d)
            self.assertIn(why, str(c.exception))
        big = os.path.join(self.d, 'big.elemod')
        with open(big, 'wb') as fh:
            fh.write(b'x' * (modsteps.MAX_FILE['rytm'] + 1))
        with self.assertRaises(ValueError):
            modsteps.parse('mods-put "~T BASE" big.elemod', self.d)

    def test_put_limit_per_unit(self):
        """The Rytm's loader stages an upload in its live stage (capped at 4 MB); the A4's writes it straight to its sector
        store, so its limit is the mods area in core_ddr."""
        big = os.path.join(self.d, 'big.elemod')
        with open(big, 'wb') as fh:
            fh.write(b'x' * (modsteps.MAX_FILE['rytm'] + 1))
        with self.assertRaisesRegex(ValueError, 'stage cap'):
            modsteps.parse('mods-put "~T BASE" big.elemod', self.d, 'rytm')
        self.assertEqual(modsteps.parse('mods-put "~T BASE" big.elemod', self.d, 'a4')['files'], [big])
        e = plancheck.check([('s', ['mods-put "~T BASE" big.elemod'])], unit='rytm', here=self.d)['errors']
        self.assertTrue(any('stage cap' in x for x in e), e)
        e = plancheck.check([('s', ['mods-put "~T BASE" big.elemod'])], unit='a4', here=self.d)['errors']
        self.assertFalse([x for x in e if 'big.elemod:' in x], e)
        with open(big, 'r+b') as fh:
            fh.truncate(modsteps.MAX_FILE['a4'] + 1)
        with self.assertRaisesRegex(ValueError, 'mods area'):
            modsteps.parse('mods-put "~T BASE" big.elemod', self.d, 'a4')
        with self.assertRaisesRegex(ValueError, 'no Drive Loader'):
            modsteps.parse('mods-active none', self.d, 'digitone')
        e, _f = modsteps.plan_rules([('s', ['mods-active none'])], unit='digitone')
        self.assertTrue(e)

    def test_active(self):
        self.assertEqual(modsteps.parse('mods-active "~T BASE/a.elemod"', self.d)['paths'], ['~T BASE/a.elemod'])
        self.assertEqual(modsteps.parse('mods-active restore', self.d)['what'], 'restore')
        self.assertEqual(modsteps.parse('mods-active none', self.d)['paths'], [])
        for line in ('mods-active owner.elemod', 'mods-active "MINE/a.elemod"', 'mods-active "~T A/../x"'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)

    def test_expect_parse(self):
        st = modsteps.parse('expect-mods 2 loaded dl256-001', self.d)
        self.assertEqual((st['n'], st['ids']), (2, ['dl256-001']))
        with self.assertRaises(ValueError):
            modsteps.parse('expect-mods two loaded', self.d)

    def test_put_pending_parse(self):
        st = modsteps.parse('mods-put "~T PAY" --pending a.elemod', self.d)
        self.assertEqual((st['pending'], st['new'], st['files']), (True, False, [os.path.join(self.d, 'a.elemod')]))
        self.assertFalse(modsteps.parse('mods-put "~T PAY" a.elemod', self.d)['pending'])
        self.assertTrue(modsteps.parse('mods-put "~T PAY" --new a.elemod', self.d)['new'])
        for line in ('mods-put "~T PAY" --pending', 'mods-put "~T PAY" --new --pending a.elemod',
                     'mods-put "~T PAY" a.elemod --pending', 'mods-put "~T PAY" --later a.elemod'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)
        # its file is part of what an emulator pass vouches for, as with the plain form
        self.assertEqual(modsteps.put_files([('s', ['mods-put "~T PAY" --pending a.elemod'])], self.d),
                         [os.path.join(self.d, 'a.elemod')])

    def test_expect_status_parse(self):
        st = modsteps.parse('expect-status "updates at boot: 1 applied" "pending /mods/~T PAY/x.elemod"', self.d)
        self.assertEqual(st['texts'], ['updates at boot: 1 applied', 'pending /mods/~T PAY/x.elemod'])
        for line in ('expect-status', 'expect-status ""'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)
        e = plancheck.check([('s', ['say proves works: the boot swapped the update in',
                                    'expect-status "updates at boot: 1 applied"'])], unit='rytm', here=self.d)['errors']
        self.assertFalse([x for x in e if 'machine assertion' in x], e)

    def test_remove_parse(self):
        self.assertEqual(modsteps.parse('mods-remove "~T BASE"', self.d), dict(op='mods-remove', folder='~T BASE'))
        for line in ('mods-remove MINE', 'mods-remove "~T A/B"', 'mods-remove', 'mods-remove "~T A" "~T B"'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)


    def test_clear_refused_parse(self):
        self.assertEqual(modsteps.parse('mods-clear-refused "~T BASE" "~T x-0.1.elemod"', self.d),
                         dict(op='mods-clear-refused', folder='~T BASE', file='~T x-0.1.elemod'))
        for line in ('mods-clear-refused "~T BASE"', 'mods-clear-refused MINE x.elemod',
                     'mods-clear-refused "~T BASE" a/x.elemod', 'mods-clear-refused "~T BASE" active',
                     'mods-clear-refused "~T BASE" x.elemod y.elemod'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)
        e = plancheck.check([('s', ['say proves works: the Clear of a file in use is refused',
                                    'mods-clear-refused "~T BASE" x.elemod'])], unit='rytm', here=self.d)['errors']
        self.assertFalse([x for x in e if 'machine assertion' in x], e)


    def test_mods_backup_parse(self):
        self.assertEqual(modsteps.parse('mods-backup', self.d), dict(op='mods-backup'))
        with self.assertRaises(ValueError):
            modsteps.parse('mods-backup x', self.d)
        e = plancheck.check([('s', ['say proves evidence: /mods copied', 'mods-backup'])], unit='rytm',
                            here=self.d)['errors']
        self.assertFalse([x for x in e if 'machine assertion' in x], e)

    def test_telos_parse(self):
        f = os.path.join(self.d, '~T tl-a-0.1.elemod')
        with open(f, 'wb') as fh:
            fh.write(b'x' * 100)
        st = modsteps.parse('telos put "~T tl-a-0.1.elemod" on', self.d)
        self.assertEqual((st['telos'], st['name'], st['on'], st['expect']), ('put', '~T tl-a-0.1.elemod', True, 0))
        st = modsteps.parse('telos set "~T tl-a-0.1.elemod" on expect=NO_FIT code=33', self.d)
        self.assertEqual((st['expect'], st['code']), (12, 33))
        st = modsteps.parse('telos delete "~T tl-a-0.1.elemod" expect=IN_USE', self.d)
        self.assertEqual(st['expect'], 13)
        st = modsteps.parse('telos list has="~T tl-a-0.1.elemod" entry="~T tl-a-0.1.elemod:1:1:0"', self.d)
        self.assertEqual(st['entries'], [('~T tl-a-0.1.elemod', '1', '1', '0')])
        self.assertEqual(modsteps.parse('telos restart back=60', self.d)['back'], 60)
        self.assertEqual(modsteps.put_files([('s', ['telos put "~T tl-a-0.1.elemod"'])], self.d), [f])
        for line in ('telos', 'telos frob', 'telos set hello.elemod on', 'telos delete duck-1.0.elemod',
                     'telos set "~T tl-a-0.1.elemod" maybe', 'telos format code=3', 'telos info expect=WHAT',
                     'telos put missing.elemod', 'telos abort "~T tl-a-0.1.elemod" expect=CRC',
                     'telos restart back=5', 'telos info has=x', 'telos list entry=x:1:1'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)
        self.assertEqual(modsteps.parse('telos info', self.d, unit='a4')['telos'], 'info')   # drive-loader-a4mk2 0.3
        with self.assertRaises(ValueError):
            modsteps.parse_telos(['telos', 'info'], self.d, 'digitone')
        r = plancheck.check([('s', ['say proves works: FORMAT wipes', 'telos format'])], unit='rytm', here=self.d)
        self.assertFalse([x for x in r['errors'] if 'machine assertion' in x], r['errors'])
        self.assertTrue([x for x in r['flags'] if 'REMOVES EVERYTHING' in x], r['flags'])
        r = plancheck.check([('s', ['say proves works: refused', 'telos format expect=RUNNING'])], unit='rytm',
                            here=self.d)
        self.assertFalse([x for x in r['flags'] if 'REMOVES EVERYTHING' in x], r['flags'])

    def test_telos_read_parse(self):
        st = modsteps.parse('telos read .status', self.d)
        self.assertEqual((st['telos'], st['read'], st['save'], st['name'], st['expect']), ('read', '.status', None, None, 0))
        st = modsteps.parse('telos read hello-1.0.elemod save hello.bin', self.d, unit='a4')   # a read: any name
        self.assertEqual((st['read'], st['save']), ('hello-1.0.elemod', 'hello.bin'))
        self.assertEqual(modsteps.parse('telos read active expect=NOT_FOUND', self.d)['expect'], 10)
        for line in ('telos read', 'telos read a/b', 'telos read ' + 'x' * 64, 'telos read .status save',
                     'telos read .status save ../x', 'telos read .status save C:x', 'telos read .store .units',
                     'telos read .status has=x'):
            with self.assertRaises(ValueError, msg=line):
                modsteps.parse(line, self.d)

    def test_telos_read_in_a_plan(self):
        """telos read passes the plan checker and is no write (no FLAG, no machine-assertion error)."""
        r = plancheck.check([('start', ['expect-screen s']),
                             ('s', ['say proves works: status read', 'telos read .status save st.txt',
                                    'telos read active expect=NOT_FOUND'])], unit='a4', here=self.d)
        self.assertFalse(r['errors'], r['errors'])
        self.assertFalse([x for x in r['flags'] if 'telos read' in x], r['flags'])
        errors, flags = modsteps.plan_rules([('s', ['telos read .status'])], here=self.d, unit='rytm')
        self.assertEqual((errors, flags), ([], []))

    def test_plant_armed(self):
        self.assertEqual(modsteps.parse('mods-plant-armed', self.d), dict(op='mods-plant-armed'))
        with self.assertRaises(ValueError):
            modsteps.parse('mods-plant-armed .armed', self.d)

    def test_expect_mods_file(self):
        st = modsteps.parse('expect-mods-file .armed "/mods/~T A/~T B/x.elemod" "~T A/" "not=~T A/y.elemod" not=/z',
                            self.d)
        self.assertEqual(st['paths'], [(False, [], '.armed', False), (False, ['~T A', '~T B'], 'x.elemod', False),
                                       (False, [], '~T A', True), (True, ['~T A'], 'y.elemod', False),
                                       (True, [], 'z', False)])
        self.assertTrue(modsteps.is_mods_step('expect-mods-file x'))
        for bad in ('expect-mods-file', 'expect-mods-file not=', 'expect-mods-file "~T A//x"',
                    'expect-mods-file ../x', 'expect-mods-file "a/./b"', 'expect-mods-file a/b/c/d/e.elemod',
                    'expect-mods-file /mods/', 'expect-mods-file a\\\\b'):
            with self.assertRaises(ValueError, msg=bad):
                modsteps.parse(bad, self.d)
        modsteps.parse('expect-mods-file a/b/c/d.elemod a/b/c/', self.d)      # 3 folders deep: fine


class ExpectEntries(unittest.TestCase):
    """expect-mods-file on a protocol-2 loader (modsteps.expect_entries): the TELOS list and READ."""
    LISTED = ['~T a-0.1.elemod', 'hello-1.0.elemod']

    def run_(self, line, listed=LISTED, there=('.status', 'active')):
        asked = []

        def read(name):
            asked.append(name)
            return 'OK' if name in there else 'NOT_FOUND'
        ok, lines = modsteps.expect_entries(modsteps.parse(line, '.')['paths'], listed, read)
        return ok, lines, asked

    def test_names_and_reads(self):
        ok, lines, asked = self.run_('expect-mods-file "~T a-0.1.elemod" .status not=.units not="~T b-0.1.elemod"')
        self.assertTrue(ok, lines)
        self.assertEqual(asked, ['.status', '.units'])
        self.assertIn('ok /mods/.units not there (READ NOT_FOUND)', lines)

    def test_failures(self):
        self.assertFalse(self.run_('expect-mods-file "~T z-0.1.elemod"')[0])
        self.assertFalse(self.run_('expect-mods-file not="~T A-0.1.ELEMOD"')[0])     # any case, as the route
        self.assertFalse(self.run_('expect-mods-file .store')[0])
        ok, lines, _ = self.run_('expect-mods-file "~T F/~T a-0.1.elemod"')
        self.assertFalse(ok)
        self.assertIn('no /mods folders over TELOS', lines[-1])
        ok, lines, _ = self.run_('expect-mods-file "~T a-0.1.elemod"', listed=None)
        self.assertFalse(ok)
        ok, lines, _ = self.run_('expect-mods-file active', there=())
        self.assertFalse(ok)
        for line in ('expect-mods-file not=.armed', 'expect-mods-file "not=~T a-0.1.elemod.new"',
                     'expect-mods-file not=%s.elemod' % ('x' * 30)):
            ok, lines, asked = self.run_(line)          # nothing could show them: no vacuous pass
            self.assertFalse(ok, line)
            self.assertIn('neither READ nor the TELOS list', lines[-1])
            self.assertEqual(asked, [])
        ok, lines = modsteps.expect_entries([(False, [], '.status', False)], [], lambda n: None)
        self.assertFalse(ok)
        self.assertIn('no answer', lines[-1])


class ExpectFiles(unittest.TestCase):
    """expect-mods-file's verdict over listings (modsteps.expect_files)."""
    TREE = {'': [('active', False), ('OWNER.elemod', False), ('~T A', True), ('.build', False)],
            '~T A': [('x.elemod', False), ('~T B', True)], '~T A/~T B': [('y.elemod', False)]}

    def run_(self, line, tree=None, dots=False):
        asked = []
        tree = self.TREE if tree is None else tree

        def ls(rel):
            asked.append(rel)
            return tree.get(rel)
        ok, lines, dot = modsteps.expect_files(modsteps.parse(line, '.')['paths'], ls, dots)
        return ok, '\n'.join(lines), dot, asked

    def test_present_and_absent(self):
        ok, out, _, asked = self.run_('expect-mods-file OWNER.elemod "~T A/~T B/y.elemod" "~T A/~T B/" '
                                      '"not=~T A/z.elemod" "not=~T C/q.elemod" .build')
        self.assertTrue(ok, out)
        self.assertEqual(asked, ['', '~T A', '~T A/~T B'])           # each listing once; ~T C never asked
        ok, out, _, _ = self.run_('expect-mods-file "~T A/z.elemod" "not=~T A/X.ELEMOD"')
        self.assertFalse(ok)
        self.assertIn('FAIL: /mods/~T A/z.elemod not listed', out)
        self.assertIn('FAIL: not=/mods/~T A/X.ELEMOD: listed as x.elemod', out)
        self.assertIn('/mods/~T A as listed: 2 rows', out)

    def test_cut_or_missing_listing_fails(self):
        cut = dict(self.TREE, **{'~T A': [('f%d' % i, False) for i in range(254)]})
        for line in ('expect-mods-file "~T A/x.elemod"', 'expect-mods-file "not=~T A/none"',
                     'expect-mods-file "not=~T A/~T B/none"'):
            ok, out, _, asked = self.run_(line, cut)
            self.assertFalse(ok, line)
            self.assertIn('lists 254 rows, where a listing may be cut (254)', out)
            self.assertNotIn('~T A/~T B', asked)
        ok, out, _, _ = self.run_('expect-mods-file not=none', {})
        self.assertFalse(ok)
        self.assertIn('/mods could not be listed', out)
        ok, out, _, _ = self.run_('expect-mods-file "not=~T A/none"', dict(self.TREE, **{'~T A': None}))
        self.assertFalse(ok)
        self.assertIn('/mods/~T A could not be listed', out)
        ok, out, _, _ = self.run_('expect-mods-file "not=~T A/none"',
                                  dict(self.TREE, **{'~T A': [('f%d' % i, False) for i in range(253)]}))
        self.assertTrue(ok, out)                                       # 253 rows: trusted

    def test_dots(self):
        ok, out, dot, _ = self.run_('expect-mods-file not=.armed')
        self.assertFalse(ok)
        self.assertIn('absence not shown', out)
        ok, out, dot, _ = self.run_('expect-mods-file not=.armed not=.store', dots=True)
        self.assertTrue(ok, out)
        ok, out, dot, _ = self.run_('expect-mods-file "not=.hide/x.elemod"')   # a dot folder on the path
        self.assertFalse(ok)
        self.assertIn('absence not shown', out)
        ok, out, dot, _ = self.run_('expect-mods-file "not=.hide/x.elemod"', dots=True)
        self.assertTrue(ok, out)
        ok, out, dot, _ = self.run_('expect-mods-file not=.store')    # a route-made dot name: always listed
        self.assertTrue(ok, out)
        tree = dict(self.TREE, **{'': self.TREE[''] + [('.armed', False)]})
        ok, out, dot, _ = self.run_('expect-mods-file .armed', tree)
        self.assertTrue(ok and dot, out)
        ok, out, dot, _ = self.run_('expect-mods-file .build')
        self.assertTrue(ok and not dot, out)
        ok, out, dot, _ = self.run_('expect-mods-file .armed')
        self.assertFalse(ok)
        self.assertIn('only a DL_TEST_ARMED 0.1 route lists dot files', out)


class Expect(unittest.TestCase):
    def test_pass(self):
        ok, lines = modsteps.expect(STATUS, 2, ['dl256-002'])
        self.assertTrue(ok, lines)

    def test_count(self):
        self.assertFalse(modsteps.expect(STATUS, 3)[0])

    def test_others_refused(self):
        text = STATUS.replace('dl256-001 loaded', 'owner-a refused 30 0 core\nowner-b refused 10 0 owner-a\ndl256-001 loaded')
        self.assertFalse(modsteps.expect(text, 2, ['dl256-002'])[0])          # refused records fail by default
        ok, lines = modsteps.expect(text, 2, ['dl256-002'], True)
        self.assertTrue(ok, lines)
        self.assertIn('refused, not judged (others=refused): owner-a refused 30 0 core; owner-b refused 10 0 owner-a', lines)
        # a named ID refused still fails, and so does a record dropped
        self.assertFalse(modsteps.expect(text.replace('dl256-002 loaded 0 0', 'dl256-002 refused 35 0 x'), 1,
                                         ['dl256-002'], True)[0])
        self.assertFalse(modsteps.expect(text.replace('owner-b refused', 'owner-b dropped'), 2, [], True)[0])
        self.assertEqual(modsteps.parse('expect-mods 2 loaded a b others=refused', '.'),
                         dict(op='expect-mods', n=2, ids=['a', 'b'], others_refused=True))

    def test_missing_id(self):
        self.assertFalse(modsteps.expect(STATUS, 2, ['other'])[0])

    def test_skipped_after_a_crash(self):
        text = STATUS.replace('dl256-001 loaded 0 0\ndl256-002 loaded 0 0\n', 'skipped: after a failed start\n')
        ok, lines = modsteps.expect(text, 0)
        self.assertFalse(ok)
        self.assertTrue(any('failed start' in l for l in lines))

    def test_refused_record(self):
        text = STATUS.replace('dl256-002 loaded 0 0', 'dl256-002 refused 16 3 core_machines')
        self.assertFalse(modsteps.expect(text, 1)[0])

    def test_no_boot_line(self):
        self.assertFalse(modsteps.expect(STATUS.replace('boot:', 'xboot:'), 2)[0])

    def test_v2_store_and_sites(self):
        text = STATUS + 'store: id 0xf3ef8186, 5 fields, 0 parked, written\n' + \
            ''.join('site dl256-002 0x401c55%02x 4\n' % (i * 4) for i in range(3))
        ok, lines = modsteps.expect(text, 2, ['dl256-001', 'dl256-002=3'])
        self.assertTrue(ok, lines)
        self.assertTrue(any(l.startswith('store: id 0xf3ef8186') for l in lines))
        self.assertFalse(modsteps.expect(text, 2, ['dl256-002=4'])[0])
        self.assertFalse(modsteps.expect(text, 2, ['dl256-001=1'])[0])
        self.assertFalse(modsteps.expect(text.replace('written', 'write failed'), 2)[0])
        stray = text.replace('dl256-002 loaded 0 0', 'dl256-002 refused 7 0 sites')
        self.assertFalse(modsteps.expect(stray, 1)[0])

    def test_stage_line_is_not_a_record(self):
        # a top-staging loader's .status names its live stage; it is a header, not a mod
        for stage in ('stage: 4853760 bytes at 0x47b5e000, free tail\n',
                      'stage: 65536 bytes at 0x47ffe000, floor\n'):
            ok, lines = modsteps.expect(STATUS + stage, 2)
            self.assertTrue(ok, lines)
            self.assertEqual(len(modsteps.status(STATUS + stage)['records']),
                             len(modsteps.status(STATUS)['records']))

    def test_a4_status_head_is_not_a_record(self):
        # drive-loader-a4mk2's .status (seen in the emulator 2026-11-15): its own route line and a
        # room: line in place of stage:; neither is a mod
        a4 = ('drive-loader-a4mk2 route\nfolder /mods\nlast: -\nio: 0 0 0 0\ncheck: -\n'
              'boot: 20178 us (checks 20170, link 7, inits 0)\n'
              'room: 249229312 bytes in one run, 249229312 free; directory generation 0\n')
        ok, lines = modsteps.expect(a4, 0)
        self.assertTrue(ok, lines)
        self.assertEqual(modsteps.status(a4)['records'], [])
        two = a4 + 'drive-hello loaded 0 0\ndrive-pay loaded 0 0\n'
        self.assertTrue(modsteps.expect(two, 2, ['drive-hello', 'drive-pay'])[0])
        self.assertFalse(modsteps.expect(two, 1)[0])

    # drive-loader-ar2 0.11's .status as the boot writes it (route.c at fork 8f39aca: stage and store,
    # no payload lines)
    STATUS_011 = ('drive-loader route\nfolder /mods\nlast: -\nio: 0 6 1100399900 6\ncheck: -\n'
                  'boot: 311705 us (checks 25127, link 279801, inits 6776)\n'
                  'stage: 4853760 bytes at 0x47b5e000, free tail\n'
                  'store: id 0xf3ef8186, 5 fields, 0 parked, kept\n'
                  'dl256-001 loaded 0 0\nduck loaded 0 0\n'
                  'site duck 0x401c5500 4\nsite duck 0x401c5504 4\n')
    # drive-loader-ar2 0.12 (fork drive-v2 d25b5ba), read word for word from the PCK2 emulator gate
    # (Projects\ARMKII\work\drive-loader\payload-hooks\evidence\pck2\mods-status-112733.txt): the boot
    # after an upload over a file in use, which swapped the update in
    STATUS_012 = ('drive-loader route\nfolder /mods\nlast: -\nio: 0 6 1100399900 6\ncheck: -\n'
                  'boot: 227939 us (checks 25320, link 202618, inits 0)\n'
                  'stage: 4707120 bytes at 0x47b81cd0, free tail\n'
                  'store: id 0xf869f328, 0 fields, 0 parked, kept\n'
                  'payloads: 1 kept, 0 lost\n'
                  'updates at boot: 1 applied, 0 failed\n'
                  'payload 163e1d60 204800 /mods/~T PAY/~T payload-check-0.1.elemod\n'
                  'payload-check loaded 0 0\n')
    # ... and evidence\mods-status-110558.txt: an upload over the file waiting as <name>.new
    STATUS_012_PENDING = ('drive-loader route\nfolder /mods\n'
                          'last: pending restart: ~T PAY/~T payload-check-0.1.elemod\n'
                          'io: 1 1459 1099941272 427443\ncheck: 1/1 /mods/~T PAY\n'
                          'boot: 214538 us (checks 25329, link 189208, inits 0)\n'
                          'stage: 4711216 bytes at 0x47b80cd0, free tail\n'
                          'store: id 0xf869f328, 0 fields, 0 parked, written\n'
                          'payloads: 1 kept, 0 lost\n'
                          'payload 163e1d60 230400 /mods/~T PAY/~T payload-check-0.1.elemod\n'
                          'pending /mods/~T PAY/~T payload-check-0.1.elemod\n'
                          'payload-check loaded 0 0\n')

    def test_011_status(self):
        st = modsteps.status(self.STATUS_011)
        self.assertEqual([r[0] for r in st['records']], ['dl256-001', 'duck'])
        self.assertEqual(st['sites'], {'duck': 2})
        self.assertEqual(st['payloads'], dict(summary=None, updates=None, entries=[], pending=[]))
        self.assertEqual(st['unknown'], [])
        ok, lines = modsteps.expect(self.STATUS_011, 2, ['duck=2'])
        self.assertTrue(ok, lines)
        self.assertFalse(any(l.startswith('payload') for l in lines), lines)

    def test_012_payload_lines_are_not_records(self):
        st = modsteps.status(self.STATUS_012)
        self.assertEqual(st['records'], [('payload-check', 'loaded', '0', '0', '')])
        self.assertEqual(st['payloads'], dict(
            summary='1 kept, 0 lost', updates='1 applied, 0 failed',
            entries=[('163e1d60', '204800', '/mods/~T PAY/~T payload-check-0.1.elemod')], pending=[]))
        self.assertEqual(st['unknown'], [])
        ok, lines = modsteps.expect(self.STATUS_012, 1, ['payload-check'])
        self.assertTrue(ok, lines)
        self.assertIn('payloads: 1 kept, 0 lost', lines)
        self.assertIn('updates at boot: 1 applied, 0 failed', lines)
        self.assertIn('1 records, 1 loaded', lines)
        self.assertFalse(modsteps.expect(self.STATUS_012, 2)[0])
        self.assertFalse(modsteps.expect(self.STATUS_012, 1, ['other'])[0])

    def test_012_pending(self):
        st = modsteps.status(self.STATUS_012_PENDING)
        self.assertEqual(len(st['records']), 1)
        self.assertEqual(st['payloads']['pending'], ['/mods/~T PAY/~T payload-check-0.1.elemod'])
        self.assertIsNone(st['payloads']['updates'])
        ok, lines = modsteps.expect(self.STATUS_012_PENDING, 1, ['payload-check'])
        self.assertTrue(ok, lines)
        self.assertIn('pending /mods/~T PAY/~T payload-check-0.1.elemod', lines)

    def test_012_failures_still_fail(self):
        refused = self.STATUS_012.replace('payload-check loaded 0 0', 'payload-check refused 16 3 core_machines')
        self.assertFalse(modsteps.expect(refused, 0)[0])
        self.assertFalse(modsteps.expect(refused, 1)[0])
        skipped = self.STATUS_012.replace('payload-check loaded 0 0\n', 'skipped: after a failed start\n')
        self.assertFalse(modsteps.expect(skipped, 0)[0])
        self.assertFalse(modsteps.expect(self.STATUS_012.replace('kept\n', 'write failed\n', 1), 1)[0])
        self.assertFalse(modsteps.expect(self.STATUS_012.replace('loaded 0 0', '? 0 0'), 1)[0])

    def test_mod_named_like_a_metadata_word_is_a_record(self):
        # shape decides before the payload words: a mod with the id `payload` or `pending` is a mod
        text = self.STATUS_012 + 'payload loaded 0 0\npending refused 7 0 sites\n'
        st = modsteps.status(text)
        self.assertEqual([r[:2] for r in st['records']],
                         [('payload-check', 'loaded'), ('payload', 'loaded'), ('pending', 'refused')])
        self.assertEqual(len(st['payloads']['entries']), 1)
        self.assertFalse(modsteps.expect(text, 2)[0])

    def test_unknown_lines_kept_not_judged(self):
        text = self.STATUS_012 + 'reads: 14 since boot, 0 damaged\n'
        st = modsteps.status(text)
        self.assertEqual(st['unknown'], ['reads: 14 since boot, 0 damaged'])
        self.assertEqual(len(st['records']), 1)
        ok, lines = modsteps.expect(text, 1)
        self.assertTrue(ok, lines)
        self.assertTrue(any(l.startswith('not mod records, not judged: reads:') for l in lines), lines)

    def test_boot_and_store_lines_are_not_records(self):
        st = modsteps.status(self.STATUS_012)
        self.assertEqual(st['boot'], '227939 us (checks 25320, link 202618, inits 0)')
        self.assertEqual(st['store'], 'id 0xf869f328, 0 fields, 0 parked, kept')
        self.assertFalse([r for r in st['records'] if r[0] in ('boot:', 'store:')])
        self.assertEqual(st['unknown'], [])

    def test_failed_expect_shows_the_status(self):
        ok, lines = modsteps.expect(self.STATUS_012, 2)
        self.assertFalse(ok)
        self.assertIn('/mods/.status as read:', lines)
        self.assertIn('  | payloads: 1 kept, 0 lost', lines)
        ok, lines = modsteps.expect(self.STATUS_012, 1)
        self.assertNotIn('/mods/.status as read:', lines)

    def test_expect_status(self):
        ok, lines = modsteps.expect_status(self.STATUS_012, ['updates at boot: 1 applied',
                                                             'payload 163e1d60 204800 /mods/~T PAY/'])
        self.assertTrue(ok, lines)
        self.assertIn("found 'updates at boot: 1 applied': updates at boot: 1 applied, 0 failed", lines)
        ok, lines = modsteps.expect_status(self.STATUS_012_PENDING, ['pending /mods/~T PAY/~T payload-check-0.1.elemod'])
        self.assertTrue(ok, lines)
        ok, lines = modsteps.expect_status(self.STATUS_012_PENDING, ['updates at boot:', 'payloads: 1 kept'])
        self.assertFalse(ok)
        self.assertIn("FAIL: no /mods/.status line holds 'updates at boot:'", lines)
        self.assertIn('  | pending /mods/~T PAY/~T payload-check-0.1.elemod', lines)
        self.assertFalse(modsteps.expect_status(self.STATUS_012, ['Updates at boot'])[0])   # case-sensitive

    def test_expect_status_not(self):
        ok, lines = modsteps.expect_status(self.STATUS_012, ['updates at boot: 1 applied', 'not=PROJECT MODS NOT LOADED'])
        self.assertTrue(ok, lines)
        self.assertIn("not found, as expected: 'PROJECT MODS NOT LOADED'", lines)
        ok, lines = modsteps.expect_status(self.STATUS_012, ['not=updates at boot'])
        self.assertFalse(ok)
        self.assertIn("FAIL: a /mods/.status line holds 'updates at boot': updates at boot: 1 applied, 0 failed", lines)
        self.assertIn('/mods/.status as read:', lines)
        self.assertEqual(modsteps.parse('expect-status not="PROJECT MODS NOT LOADED"', '.')['texts'],
                         ['not=PROJECT MODS NOT LOADED'])
        with self.assertRaises(ValueError):
            modsteps.parse('expect-status not=', '.')

    def test_v2_expect_parse(self):
        self.assertEqual(modsteps.parse('expect-mods 2 loaded a duck=18', '.')['ids'], ['a', 'duck=18'])
        with self.assertRaises(ValueError):
            modsteps.parse('expect-mods 1 loaded duck=x', '.')


class Rules(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        with open(os.path.join(self.d, 'a.elemod'), 'wb') as fh:
            fh.write(b'x')

    def check(self, steps, **kw):
        return plancheck.check(steps, refs=os.path.join(self.d, 'refs'), here=self.d, **kw)

    def test_keys_after_reboot_need_expect_mods(self):
        steps = [('start', ['expect-screen s']),
                 ('load', ['say proves setup: mods', 'mods-put "~T T" a.elemod', 'mods-active "~T T/a.elemod"',
                           'power-cycle', 'tap PLAY'])]
        self.assertTrue(any('no expect-mods' in e for e in self.check(steps)['errors']))
        steps[1][1].insert(4, 'expect-mods 1 loaded')
        self.assertFalse(any('expect-mods' in e for e in self.check(steps)['errors']))

    def test_expect_mods_is_an_assertion(self):
        steps = [('start', ['expect-screen s']), ('works', ['say proves works: loaded', 'expect-mods 1 loaded'])]
        self.assertFalse(any('machine assertion' in e for e in self.check(steps)['errors']))

    def test_no_mods_after_stock(self):
        steps = [('after', ['expect-mods 0 loaded'])]
        r = self.check(steps, flash='stock.syx', stock=True, os_file='b.syx')
        self.assertTrue(any('stock has no /mods' in e for e in r['errors']))

    def test_active_before_start_check_is_a_write(self):
        steps = [('start', ['mods-active none', 'expect-screen s'])]
        self.assertTrue(any('before the first expect-screen' in e for e in self.check(steps)['errors']))

    def test_flag_without_reboot(self):
        steps = [('start', ['expect-screen s']),
                 ('set', ['say proves setup: x', 'mods-put "~T T" a.elemod', 'mods-active "~T T/a.elemod"'])]
        self.assertTrue(any('next boot' in f for f in self.check(steps)['flags']))

    def test_bad_step_is_an_error(self):
        steps = [('start', ['expect-screen s']), ('set', ['say proves setup: x', 'mods-put MINE a.elemod'])]
        self.assertTrue(any('~T' in e for e in self.check(steps)['errors']))

    def test_expect_mods_file_is_an_assertion(self):
        steps = [('start', ['expect-screen s']),
                 ('works', ['say proves works: the folder is there', 'expect-mods-file "~T T/"']),
                 ('kept', ['say proves set-and-kept: nothing there', 'expect-mods-file not=none.elemod'])]
        errors = self.check(steps)['errors']
        self.assertFalse(any('machine assertion' in e for e in errors), errors)
        steps = [('start', ['expect-screen s']), ('works', ['say proves works: planted', 'mods-plant-armed'])]
        self.assertTrue(any('machine assertion' in e for e in self.check(steps)['errors']))

    def test_plant_armed_is_a_write(self):
        steps = [('start', ['mods-plant-armed', 'expect-screen s'])]
        self.assertTrue(any('before the first expect-screen' in e for e in self.check(steps)['errors']))
        r = self.check([('after', ['mods-plant-armed'])], flash='stock.syx', stock=True, os_file='b.syx')
        self.assertTrue(any('stock has no /mods' in e for e in r['errors']))

    def test_plant_armed_flag_without_boot(self):
        steps = [('start', ['expect-screen s']),
                 ('plant', ['say proves works: planted', 'mods-plant-armed', 'expect-mods-file .armed'])]
        r = self.check(steps)
        self.assertTrue(any('mods-plant-armed [plant] with no power-cycle' in f for f in r['flags']), r['flags'])
        steps[1][1].append('power-cycle')
        self.assertFalse(any('mods-plant-armed' in f for f in self.check(steps)['flags']))

    def test_not_dot_needs_a_dot_listed_first(self):
        steps = [('start', ['expect-screen s']),
                 ('gone', ['say proves works: gone', 'expect-mods-file not=.armed'])]
        self.assertTrue(any('only a DL_TEST_ARMED 0.1 route lists dot files' in e for e in self.check(steps)['errors']))
        steps[1][1][1] = 'expect-mods-file "not=.d/x.elemod"'
        self.assertTrue(any('dot files' in e for e in self.check(steps)['errors']))
        steps[1][1][1] = 'expect-mods-file not=.armed'
        steps[1][1].insert(1, 'mods-plant-armed')
        self.assertFalse(any('dot files' in e for e in self.check(steps)['errors']))
        steps[1][1][1] = 'expect-mods-file .armed'
        self.assertFalse(any('dot files' in e for e in self.check(steps)['errors']))
        steps[1][1][2] = 'expect-mods-file not=.store'                      # the route's own: fine
        steps[1][1].pop(1)
        self.assertFalse(any('dot files' in e for e in self.check(steps)['errors']))

    def test_armed_boot_accepts_expect_status(self):
        """After a boot with .armed planted the loader skips mods, so expect-mods fails by design:
        expect-status (the skip line) shows the boot before keys instead."""
        steps = [('start', ['expect-screen s']),
                 ('load', ['say proves setup: mods', 'mods-put "~T T" a.elemod', 'mods-active "~T T/a.elemod"',
                           'mods-plant-armed', 'power-cycle', 'expect-status skipped:', 'tap PLAY'])]
        self.assertFalse(any('no expect-mods' in e for e in self.check(steps)['errors']))
        steps[1][1].remove('mods-plant-armed')                     # a plain boot: expect-mods still needed
        self.assertTrue(any('no expect-mods' in e for e in self.check(steps)['errors']))

    def test_flag_put_without_remove(self):
        steps = [('start', ['expect-screen s']), ('set', ['say proves setup: x', 'mods-put "~T T" a.elemod'])]
        self.assertTrue(any('no mods-remove' in f for f in self.check(steps)['flags']))
        steps[1][1].append('mods-remove "~T T"')
        self.assertFalse(any('no mods-remove' in f for f in self.check(steps)['flags']))

    def test_remove_while_active_names_it(self):
        steps = [('start', ['expect-screen s']),
                 ('end', ['say proves setup: x', 'mods-active "~T T/a.elemod"', 'mods-remove "~T T"'])]
        self.assertTrue(any('names it' in e for e in self.check(steps)['errors']))
        steps[1][1].insert(2, 'mods-active restore')
        self.assertFalse(any('names it' in e for e in self.check(steps)['errors']))

    def test_remove_is_a_write(self):
        steps = [('start', ['mods-remove "~T T"', 'expect-screen s'])]
        self.assertTrue(any('before the first expect-screen' in e for e in self.check(steps)['errors']))

    def test_no_remove_after_stock(self):
        r = self.check([('after', ['mods-remove "~T T"'])], flash='stock.syx', stock=True, os_file='b.syx')
        self.assertTrue(any('stock has no /mods' in e for e in r['errors']))


class StartRunVerdict(unittest.TestCase):
    """daemon.start_run_verdict: a run_plan start run in parts."""
    def setUp(self):
        import daemon
        self.v = daemon.start_run_verdict

    def test_must_pass(self):
        self.assertTrue(self.v(None, True, [{'steps': [{'step': 'a', 'result': 'PASS'}]}])[0])
        ok, line = self.v(None, False, [{'steps': [{'step': 'a', 'result': 'PASS'}]},
                                        {'steps': [{'step': 'b', 'result': 'FAIL', 'detail': 'x'}]}])
        self.assertFalse(ok)
        self.assertIn('[b]', line)
        self.assertFalse(self.v(None, False, [])[0])          # the start or a mods step failed

    def test_must_stop(self):
        stop = [{'steps': [{'step': 'a', 'result': 'PASS'}]},
                {'steps': [{'step': 'b, after the power cycle', 'result': 'FAIL'}]}]
        self.assertTrue(self.v('b', False, stop)[0])
        self.assertFalse(self.v('c', False, stop)[0])
        self.assertFalse(self.v('b', True, [{'steps': [{'step': 'b', 'result': 'PASS'}]}])[0])


if __name__ == '__main__':
    unittest.main()
