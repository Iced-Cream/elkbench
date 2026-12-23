"""Offline tests: what elkbench does after a flash that did not end cleanly (flashsettle.py and the daemon's
OS record). No unit and no emulator: a scripted clock and unit, or a stand-in flash tool in real processes.
All logs are made up.

    python -m unittest test_flashsettle
"""
import json
import os
import subprocess
import sys
import time
import unittest

import flashsettle as fs
import test_elkbench as tb
import test_failure_wiring as fw

daemon = tb.daemon
HEAD = ('device:   Analog Rytm (product id 0x10), OS 1.74, on Test Rytm\n'
        '      100/100 bytes  100.0%\nsent 100 bytes in 1 chunks, 1.0 s\n'
        'Committed: the device is erasing and writing its flash now and restarts by itself.\n'
        'waiting up to 90 s for the device to restart and answer (each reply up to 0.3 s) ...\n')
EARLY = HEAD + ('    2.0 s  left USB (restarting)\n    6.0 s  back on USB, settling before the port is opened\n'
                '    8.0 s  answering (Analog Rytm, OS 1.74)\nback after 9 s: Analog Rytm, OS 1.74\n')
GONE = HEAD + ('   15.0 s  left USB (restarting)\nthe port has not come back in 90 s: the device is still writing, '
               'switched off, or failed to boot\n')
HUNG = HEAD + ('   60.1 s  still on USB after 60 s: polling the MIDI port\n   60.7 s  port there, no answer\n'
               'no answer for 90 s and the USB port never went away: the device is most likely stuck\n')
ANSWERS = HEAD + ('   60.1 s  answering (Analog Rytm, OS 1.74)\n   70.0 s  port there, no answer (screen answers)\n'
                  '   71.0 s  answering (Analog Rytm, OS 1.74)\nthe device is still answering after 90 s and its '
                  'port never went away: it has not restarted (was the upgrade committed?)\n')


class Unit:
    """A unit on a clock of its own; times are s after the commit. off: [(from, to)] absent from USB;
    os: [(from, OS or None)] what it answers from then on."""

    def __init__(self, log, off=(), os=(), stuck=False):
        self.f = fs.facts(log)
        self.t = self.f['age']
        self.off, self.os, self.stuck, self.reads = off, os, stuck, []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def present(self):
        return not any(a <= self.t < b for a, b in self.off)

    def read(self):
        assert self.present(), 'a port was opened while the unit was off USB'
        self.reads.append(round(self.t))
        if self.stuck:
            raise fs.Stuck('midiInOpen')
        return [o for at, o in self.os if at <= self.t][-1]

    def settle(self, want='NEW1', watched=True):
        return fs.settle(self.f, want, self.read, self.present if watched else None, clock=self.clock,
                         sleep=self.sleep)


class Facts(unittest.TestCase):
    def test_what_the_log_says(self):
        f = fs.facts(EARLY)
        self.assertEqual((f['before'], f['age'], f['left_at'], f['back'], f['answering']), ('1.74', 9, 2.0, True, True))
        f = fs.facts(GONE)
        self.assertEqual((f['age'], f['left_at'], f['back']), (90, 15.0, False))
        f = fs.facts(HUNG)
        self.assertEqual((f['left_at'], f['back'], f['answering']), (None, True, False))
        self.assertTrue(fs.facts(ANSWERS)['answering'])
        self.assertTrue(fs.facts(HUNG + 'error: Windows MIDI did not return from midiOutClose in 10 s\n')['stuck'])
        self.assertEqual(fs.facts('')['age'], 0)


class Settle(unittest.TestCase):
    def test_early_answer_of_the_old_os_is_not_final(self):
        u = Unit(EARLY, off=[(40, 45)], os=[(0, '1.74'), (45, 'NEW1')])
        r = u.settle()
        self.assertEqual((r['os'], r['proven']), ('NEW1', True), r)
        self.assertTrue(all(t >= 47 for t in u.reads), u.reads)      # nothing opened before the restart
        self.assertEqual(len(u.reads), 2)
        self.assertLess(r['age'], 60)

    def test_restart_later_than_the_flashers_wait(self):
        u = Unit(GONE, off=[(15, 130)], os=[(0, '1.74'), (130, 'NEW1')])
        r = u.settle()
        self.assertEqual((r['os'], r['proven']), ('NEW1', True), r)
        self.assertIn('left USB 15 s after the commit and came back', r['why'])

    def test_the_old_os_counts_only_at_the_end_and_the_missed_restart_is_said(self):
        u = Unit(ANSWERS, os=[(0, '1.74')])
        r = u.settle()
        self.assertEqual((r['os'], r['proven']), ('1.74', False))
        self.assertIn('restart was not seen', r['why'])
        self.assertGreaterEqual(u.reads[0], fs.LIMIT - 1)

    def test_early_drop_only_is_no_restart(self):
        r = Unit(EARLY, os=[(0, '1.74')]).settle()
        self.assertEqual((r['os'], r['proven']), ('1.74', False))
        self.assertIn('too early for the restart, which was not seen', r['why'])
        self.assertFalse(Unit(EARLY, os=[(0, '1.74')]).settle(want='1.74')['proven'])     # same version: no proof

    def test_a_unit_that_never_answers(self):
        r = Unit(GONE, off=[(15, 9999)], os=[(0, None)]).settle()
        self.assertIsNone(r['os'])
        self.assertIn('was not back', r['why'])
        r = Unit(GONE, off=[(15, 100)], os=[(0, None)]).settle()     # back, but silent
        self.assertIsNone(r['os'])
        self.assertIn('no two equal answers', r['why'])

    def test_a_hang_on_the_restart_gets_no_port_opened(self):
        u = Unit(HUNG, os=[(0, None)])
        r = u.settle()
        self.assertIsNone(r['os'])
        self.assertEqual(u.reads, [])

    def test_two_different_answers_do_not_count(self):
        u = Unit(GONE, off=[(15, 236)], os=[(0, 'NEW1'), (240, '1.74'), (247, 'NEW1')])
        self.assertIsNone(u.settle()['os'])

    def test_usb_not_watched(self):
        u = Unit(GONE, os=[(0, None), (130, 'NEW1')])
        r = u.settle(watched=False)
        self.assertEqual((r['os'], r['proven'], r['watched']), ('NEW1', True, False))
        r = Unit(GONE, os=[(0, None)]).settle(watched=False)
        self.assertIn('last gave no answer', r['why'])               # not "came back": it never answered
        r = Unit(ANSWERS, os=[(0, '1.74')]).settle(watched=False)
        self.assertIn('could not be watched', r['why'])

    def test_a_stuck_midi_service_ends_it(self):
        u = Unit(GONE, off=[(15, 100)], os=[(0, 'NEW1')], stuck=True)
        r = u.settle()
        self.assertIsNone(r['os'])
        self.assertEqual(len(u.reads), 1)


STAND_IN = '''import json, os, sys, time
here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
plan = json.load(open(os.path.join(here, "unit.json")))
arg = lambda n: sys.argv[sys.argv.index(n) + 1]
if sys.argv[1] == "upgrade":
    open(os.path.join(here, "uploads"), "a").write("x")
    open(arg("--log"), "a").write(plan["log"])
    open(os.path.join(here, "t0"), "w").write(str(time.time()))
    print(plan["last"]); sys.exit(plan["rc"])
t0 = float(open(os.path.join(here, "t0")).read())
os_now = [o for at, o in plan["os"] if at <= time.time() - t0][-1]
if os_now is None:
    print("the port has not come back in 6 s"); sys.exit(3)
print("back after 0 s: Analog Rytm, OS " + os_now)
'''


class Daemon(fw.Base):
    """The daemon's flash tool with a stand-in flash tool, in real processes; the waits are cut short."""

    def setUp(self):
        super().setUp()
        self.tool = os.path.join(tb.TMP, 'stand-in-%s' % self._testMethodName)
        pkg = os.path.join(self.tool, 'elkflash')
        os.makedirs(pkg)
        open(os.path.join(pkg, '__init__.py'), 'w').close()
        with open(os.path.join(pkg, '__main__.py'), 'w') as fh:
            fh.write(STAND_IN)
        # the settle script with its times cut: 240 s -> 12, 60 -> 6, 8 -> 1, 20 -> 1
        short = os.path.join(self.tool, 'short.py')
        with open(short, 'w') as fh:
            fh.write('import sys\nsys.path.insert(0, %r)\nimport flashsettle as f\n'
                     'f.MIN_WAIT, f.READ_GAP, f.RETRY = 6, 1, 1\nf.settle.__defaults__ = (None, f.LIMIT, 6) + '
                     'f.settle.__defaults__[3:]\nsys.exit(f.main())\n' % tb.HERE)
        for name, value in (('ELKFLASH', self.tool), ('FLASHSETTLE', short),
                            ('FLASH_SETTLE', {'hardware': 0, 'emulator': 0})):
            self.addCleanup(setattr, daemon, name, getattr(daemon, name, None))
            setattr(daemon, name, value)
        nothing = lambda *a, **k: None
        self.d.check_hardware = self.d.check_connected = self.d.use_approval = nothing
        self.d.check_telos_before_stock = nothing
        self.d.flash_pass = lambda *a: True
        self.claim()
        self.img = os.path.join(tb.TMP, 'os', 'new-OS1.99.syx')
        with open(self.saved['stock'][0], 'rb') as a, open(self.img, 'wb') as b:
            b.write(a.read() + b' ')
        self.new = ('new-OS1.99.syx', False, daemon.sha256(self.img))
        self.old = ('old.syx', False, 'a' * 64)
        self.s.os_left['rytm'] = self.old

    def flash(self, log, last, rc, answers):
        with open(os.path.join(self.tool, 'unit.json'), 'w') as fh:
            json.dump({'log': log, 'last': last, 'rc': rc, 'os': answers}, fh)
        self.d.t_flash(self.s, {'unit': 'rytm', 'image': self.img, 'target': 'hardware'})
        job = fw.wait_end(next(reversed(self.d.jobs.values())), 60)
        self.assertEqual(tb.read(os.path.join(self.tool, 'uploads')), 'x')       # never a second flash
        return job, self.s.os_left['rytm'], '\n'.join(job.lines)

    def test_early_old_answer_then_the_new_os_passes_as_read_again(self):
        job, left, said = self.flash(EARLY, 'ok: back after 9 s: Analog Rytm, OS 1.74', 0, [(0, '1.74'), (4, '1.99')])
        self.assertEqual((job.state, left), ('pass', self.new), said)
        self.assertIn('flash result: sent, the flashed OS 1.99 runs', said)
        self.assertNotIn('came back on OS 1.74', said)

    def test_late_restart(self):
        job, left, said = self.flash(GONE, 'failed (exit 3): the port has not come back in 90 s', 3,
                                     [(0, None), (3, '1.99')])
        self.assertEqual((job.state, left), ('pass', self.new), said)

    def test_never_answers_then_a_later_read_settles_it(self):
        job, left, said = self.flash(GONE, 'failed (exit 3): the port has not come back in 90 s', 3, [(0, None)])
        self.assertEqual((job.state, left), ('fail', ('unknown after a failed flash of new-OS1.99.syx', False)), said)
        self.assertIn('flash result: sent, OS still unknown', said)
        self.assertEqual((job.failure['flash_outcome'], job.failure['actor']), ('sent, restart not confirmed', 'owner'))
        lines = self.d.note_os_read(self.s, 'rytm', "  ping: product 0x10 'Analog Rytm', OS 1.99\n")
        self.assertEqual(self.s.os_left['rytm'], self.new)
        self.assertIn('OS record: new-OS1.99.syx (OS 1.99 read', lines[0])
        self.assertEqual(self.d.note_os_read(self.s, 'rytm', "ping: product 0x10 'x', OS 1.99\n"), [])

    def test_the_old_os_without_a_restart_stays_unknown(self):
        job, left, said = self.flash(ANSWERS, 'failed (exit 3): the device is still answering after 90 s and its port '
                                     'never went away: it has not restarted', 3, [(0, '1.74')])
        self.assertEqual((job.state, left[0][:7]), ('fail', 'unknown'), said)
        self.assertIn('it answers as OS 1.74', said)
        self.assertEqual(job.failure['flash_outcome'], 'never restarted')

    def test_the_old_os_after_a_seen_restart_is_the_old_file(self):
        job, left, said = self.flash(GONE, 'failed (exit 3): the port has not come back in 90 s', 3,
                                     [(0, None), (2, '1.74')])
        self.assertEqual((job.state, left), ('fail', self.old), said)

    def test_nothing_sent_leaves_the_record(self):
        why = 'failed (exit 1): error: no reply to command 0x01 (seq 1) in 10 s'
        job, left, said = self.flash('error: no reply to command 0x01 (seq 1) in 10 s\n', why, 1, [(0, '1.74')])
        self.assertEqual((job.state, left), ('fail', self.old), said)
        self.assertIn('flash result: nothing was sent', said)

    def test_no_proof_is_not_nothing_sent(self):
        job, left, said = self.flash('', 'failed (exit 4): Close Transfer and other MIDI programs.', 4, [(0, '1.74')])
        self.assertEqual(left[0][:7], 'unknown', said)
        self.assertIn('not known whether anything was sent', said)

    def test_stopped_upload_is_not_read_and_a_later_read_gives_the_old_file(self):
        job, left, said = self.flash('device:   Analog Rytm (product id 0x10), OS 1.74, on T\n    10/100 bytes\n',
                                     'failed (exit 1): upgrade failed: device stopped answering at offset 0 of 100', 1,
                                     [(0, '1.74')])
        self.assertIn('not committed', said)
        self.assertEqual(left[0][:7], 'unknown')
        self.d.note_os_read(self.s, 'rytm', "ping: product 0x10 'Analog Rytm', OS 1.74\n")
        self.assertEqual(self.s.os_left['rytm'], self.old)

    def test_another_claim_does_not_settle_it(self):
        self.flash('', 'failed (exit 4): Close Transfer', 4, [(0, '1.74')])
        self.s.flash_open['rytm']['nonce'] = 'another'
        self.assertEqual(self.d.note_os_read(self.s, 'rytm', "ping: product 0x10 'x', OS 1.99\n"), [])

    def test_a_later_old_answer_too_soon_does_not_settle(self):
        daemon.FLASH_SETTLE = {'hardware': 240.0}
        self.s.flash_open['rytm'] = {
            'name': 'n.syx', 'digest': 'b', 'want': '1.99', 'prev': self.old, 'before': '1.74', 'left_at': None,
            'committed': time.time() - 30, 'kind': 'sent', 'nonce': daemon.elklock.holder('rytm')['nonce']}
        self.assertIn('still unknown', self.d.settle_os(self.s, 'rytm', '1.74', later=True))
        self.s.flash_open['rytm']['committed'] -= 300
        self.assertIn('restart not seen', self.d.settle_os(self.s, 'rytm', '1.74', later=True))
        self.assertEqual(self.s.os_left['rytm'], self.old)

    def test_a_good_answer_too_early_on_the_same_version_is_read_again(self):
        # the same version before and after, and it left USB too soon for its restart: the old OS may be answering
        log = EARLY.replace('1.74', '1.99')
        job, left, said = self.flash(log, 'ok: back after 9 s: Analog Rytm, OS 1.99', 0, [(0, '1.99')])
        self.assertEqual((job.state, left[0][:7]), ('fail', 'unknown'), said)
        self.assertIn('which was not seen', said)

    def test_a_good_answer_too_early_passes_once_the_restart_is_seen(self):
        log = EARLY.replace('1.74', '1.99')
        job, left, said = self.flash(log, 'ok: back after 9 s: Analog Rytm, OS 1.99', 0,
                                     [(0, '1.99'), (2, None), (4, '1.99')])
        self.assertEqual((job.state, left), ('pass', self.new), said)

    def stall_cycle(self, *lines):
        """stall_cycle on a unit marked as stalled, its power cycle seen and `lines` read back -> the OS on record."""
        def branch(s, u, job, folder, img=None, flog=None):
            daemon.elklock.clear_stalled('rytm', 'test')
            job.stall['cycled'] = True
            job.stall['lines'] += lines
            return (0 if lines else 1), ''
        self.d.stall_branch = branch
        self.s.os_left['rytm'] = ('new-OS1.99.syx, STALLED on its restart', False)
        daemon.elklock.mark_stalled('rytm', 'test')
        self.addCleanup(daemon.elklock.clear_stalled, 'rytm', 'test')
        self.d.t_stall_cycle(self.s, {'unit': 'rytm', 'image': self.img})
        fw.wait_end(next(reversed(self.d.jobs.values())), 30)
        return self.s.os_left['rytm']

    def test_a_stall_cycle_books_the_flashed_os_only_when_it_was_read_back(self):
        self.assertEqual(self.stall_cycle('readback: back after 2 s: Analog Rytm, OS 1.99'), self.new)

    def test_a_stall_cycle_with_no_readback_stays_unknown(self):
        self.assertEqual(self.stall_cycle()[0][:7], 'unknown')

    def test_a_stall_cycle_that_reads_another_os_does_not_book_the_flashed_one(self):
        left = self.stall_cycle('readback: back after 2 s: Analog Rytm, OS 1.74')
        self.assertNotEqual(left[0], 'new-OS1.99.syx')
        self.assertIn('OS 1.74', left[0])

    def test_a_version_step_settles_the_record(self):
        # the whole steps route with a stand-in runner that logs what analogrun logs for a ping
        self.flash(GONE, 'failed (exit 3): the port has not come back in 90 s', 3, [(0, None)])
        self.assertEqual(self.s.os_left['rytm'][0][:7], 'unknown')
        run = os.path.join(self.tool, 'runner.py')
        with open(run, 'w') as fh:
            fh.write("import sys\nw = sys.argv\nassert w[w.index('do') + 1] == 'ping', w\n"
                     "open(w[w.index('--log') + 1], 'a').write(\"$ do ping\\n"
                     "  ping: product 0x10 'Analog Rytm', OS 1.99\\n\")\n")
        self.addCleanup(setattr, daemon, 'RUNNER', daemon.RUNNER)
        daemon.RUNNER = run
        out = '\n'.join(self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'hardware', 'steps': 'version'}))
        self.assertIn('OS record: new-OS1.99.syx', out)
        self.assertEqual(self.s.os_left['rytm'], self.new)

    def test_a_clean_flash_is_not_read_again(self):
        log = HEAD + '   18.0 s  left USB (restarting)\nback after 24 s: Analog Rytm, OS 1.99\n'
        job, left, said = self.flash(log, 'ok: back after 24 s: Analog Rytm, OS 1.99', 0, [(0, None)])
        self.assertEqual((job.state, left), ('pass', self.new), said)
        self.assertNotIn('flash result', said)


class PlanFlash(fw.Flash):
    """A plan's failed flash: read again by the daemon, the plan stays failed. (Not fw.Flash's own tests.)"""

    def settled(self, read):
        def reading(*a):
            self.states.append(self.started[-1][0].state)      # what `status` sees while the OS is read
            return read
        self.states = []
        self.d.read_after_flash = reading
        return self.hardware_plan_flash(
            {'pass': False, 'flash_sha256': None, 'flash_ran': True,
             'steps': [{'step': 'flash', 'result': 'FAIL', 'detail': 'flash failed: failed (exit 3): the port has '
                                                                     'not come back in 90 s'}]}, flash_log=GONE)

    def test_the_plan_stays_failed_with_its_record_settled(self):
        want = '1.74'
        real = daemon.flash_expected_os
        self.addCleanup(setattr, daemon, 'flash_expected_os', real)
        daemon.flash_expected_os = lambda img: want
        job, left = self.settled({'os': want, 'proven': True, 'left_at': 15.0, 'age': 120, 'before': 'TB',
                                  'why': 'read twice'})
        img = os.path.join(tb.TMP, 'os', 'stock.syx')
        self.assertEqual(job.state, 'fail')
        self.assertEqual(left, ('stock.syx', True, daemon.sha256(img)))
        self.assertIn('flash result: sent, the flashed OS 1.74 runs', '\n'.join(job.lines))
        self.assertEqual(self.states, ['running'])             # no release or new step meets the reading

    def test_unknown_stays_unknown(self):
        job, left = self.settled({'os': None, 'proven': False, 'left_at': 15.0, 'age': 240, 'before': 'TB', 'why': 'x'})
        self.assertEqual(left, ('unknown after a failed flash of stock.syx', False))


for _n in [n for n in dir(fw.Flash) if n.startswith('test_')]:
    setattr(PlanFlash, _n, None)            # they run in test_failure_wiring


if __name__ == '__main__':
    unittest.main()
