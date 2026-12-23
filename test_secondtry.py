"""Offline tests: a second try under the same go, the hold after a stop, flashes that failed, and the restore
lock (secondtry.py, the daemon, elklock). No unit and no emulator: the runner and the flash tool are stand-ins in
real processes, elklock is the real one in a scratch folder.

    python -m unittest test_secondtry
"""
import json
import os
import subprocess
import sys
import threading
import time
import unittest

import test_elkbench as tb
import test_failure_wiring as fw
import test_flashsettle as tf

daemon = tb.daemon
elklock = daemon.elklock
Refused = daemon.Refused

# prints and writes what the real runner does, as outcomes.json says: one entry a run, the last one stays
RUNNER = '''import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
todo = json.load(open(os.path.join(here, "outcomes.json")))
now = todo.pop(0) if len(todo) > 1 else todo[0]
json.dump(todo, open(os.path.join(here, "outcomes.json"), "w"))
open(os.path.join(here, "runs"), "a").write("x")
time.sleep(now.get("takes", 0))
n = len(open(os.path.join(here, "runs")).read())
d = os.path.join(here, "run-%d" % n)
os.makedirs(d)
summ = {"pass": now["pass"], "flash_sha256": None, "steps": now.get("steps") or []}
summ.update(now.get("summary") or {})
mark = os.environ.get("ANALOGRUN_FLASH_DONE")
if now.get("flash"):
    if mark:
        summ.update(flash_sha256=mark.split()[0], flash_ran=True, steps=[{"step": "flash", "result": "ok"}])
    else:
        open(os.path.join(d, "elkflash.log"), "w").write(now["flash"])
        summ.update(flash_ran=True, steps=[{"step": "flash", "result": "FAIL", "detail": "flash failed: " + now["last"]}])
json.dump(summ, open(os.path.join(d, "summary.json"), "w"))
print("plan on rytm: %s (2 steps, 1 s) - %s" % ("PASS" if now["pass"] else "FAIL", d))
if not now["pass"]:
    print("first failure, %s" % (now.get("why") or "flash: RuntimeError: flash failed: " + now["last"]))
sys.exit(0 if now["pass"] else 1)
'''
FAIL = {'pass': False, 'why': 'check: AssertionError: screen differs from a.bin (12 pixels)'}
OTHER = {'pass': False, 'why': 'menu: AssertionError: screen differs from b.bin (3 pixels)'}
PASS = {'pass': True}


def swap(test, obj, name, value):
    test.addCleanup(setattr, obj, name, getattr(obj, name, None))
    setattr(obj, name, value)


class Go(fw.Base):
    def setUp(self):
        super().setUp()
        self.assertTrue(elklock.DIR.startswith(tb.TMP))        # never the real lock folder
        swap(self, daemon, 'FALLBACK', 'thread')
        swap(self, daemon, 'SECOND_TRY_ON_UNITS', True)
        swap(self, daemon, 'LATE_FLASH_PASSES', True)
        swap(self, elklock, 'RESTORE_LOCK', False)
        daemon.UNITS['rytm']['clear_at_release'] = list(range(121, 129))
        self.dir = os.path.join(tb.TMP, 'st-%s-%d' % (self._testMethodName[:30], time.time_ns() % 10 ** 6))
        os.makedirs(self.dir)
        self.addCleanup(self.clean)
        run = os.path.join(self.dir, 'runner.py')
        with open(run, 'w') as fh:
            fh.write(RUNNER)
        swap(self, daemon, 'RUNNER', run)
        self.d.check_connected = lambda unit, target: None
        self.cleared, self.can_clear = [], True
        self.d.empty_test_slots = lambda s, u, when='release': (
            self.cleared.append(when), (self.can_clear, ['test slots 121-128 empty (data ls)']))[1]
        self.d.on_usb = lambda unit: True
        self.plan = os.path.join(tb.PLANS, 'st-%d.txt' % time.time_ns())
        with open(os.path.join(tb.PLANS, 'menus.txt'), encoding='utf-8') as a, \
                open(self.plan, 'w', encoding='utf-8') as b:
            b.write(a.read())

    def clean(self):
        for x in ('.restore.json', '.restores.jsonl'):
            if os.path.exists(elklock.path('rytm', x)):
                os.remove(elklock.path('rytm', x))

    def outcomes(self, *todo):
        with open(os.path.join(self.dir, 'outcomes.json'), 'w') as fh:
            json.dump(todo, fh)

    def runs(self):
        p = os.path.join(self.dir, 'runs')
        return len(tb.read(p)) if os.path.exists(p) else 0

    def gate(self, plan=None, n=1):
        info = self.d.plan_info(plan or self.plan)
        d = os.path.join(self.dir, 'emu-%d' % n)
        daemon.write_json(os.path.join(d, 'summary.json'), {'emulator': True, 'pass': True,
                                                            'flash_sha256': info['flash_sha']})
        self.d.record_pass(info['key'], {'run_dir': d})

    def ask(self, **a):
        """approval_text, then the typed yes -> (token, text)."""
        a = dict({'purpose': 'test', 'plans': [self.plan], 'second_try': True}, **a)
        out = self.d.t_approval_text(self.s, a)
        body = '\n'.join(out[out.index('') + 1:])
        said = self.d.t_approve_plan(self.s, dict(a, text_id=out[0].split()[-1], reply='cmsg_01test'))
        token = next(t for t, g in reversed(list(self.d.approvals.items())) if g['session'] == self.s.sid)
        self.assertIn(token, '\n'.join(said) + '\n'.join(next(reversed(self.d.jobs.values())).lines))
        return token, body

    def run_plan(self, token, **a):
        self.d.t_run_plan(self.s, dict({'plan': self.plan, 'target': 'hardware', 'approval': token}, **a))
        job = fw.wait_end(next(reversed(self.d.jobs.values())), 60)
        until = time.time() + 5
        while job.ended is None and time.time() < until:
            time.sleep(0.05)
        return job

    def failed(self, *more, **a):
        """A go with the line, claimed, its plan failed once -> (token, job)."""
        self.gate()
        self.outcomes(FAIL, *(more or (PASS,)))
        token, _ = self.ask(**a)
        self.claim()
        job = self.run_plan(token)
        self.assertEqual(job.state, 'fail', job.lines)
        return token, job

    def no(self, why, token, **a):
        before = self.runs()
        with self.assertRaisesRegex(Refused, why):
            self.run_plan(token, second_try=True, **a)
        self.assertEqual(self.runs(), before)


class SecondTry(Go):
    def test_the_go_says_it_and_only_when_asked(self):
        self.gate()
        items, plain = self.d.go_request(self.s, {'plans': [self.plan], 'purpose': 'p'})
        self.assertEqual(set(items[0]), {'item', 'label', 'used'})
        items, said = self.d.go_request(self.s, {'plans': [self.plan], 'purpose': 'p', 'second_try': True})
        line = [l for l in said.splitlines() if l.startswith('SECOND TRY of ')]
        self.assertEqual(len(line), 1)
        self.assertIn('project slots 121-128 have been copied to the run folder and erased', line[0])
        self.assertEqual(said.replace(line[0] + '\n\n', '').replace(', and once more only as said above', ''), plain)

    def test_a_fail_then_a_pass(self):
        token, first = self.failed()
        self.assertIn('the go allows one second try', '\n'.join(first.lines))
        self.assertEqual(self.cleared, [])
        job = self.run_plan(token, second_try=True)
        self.assertEqual((job.state, self.cleared, self.runs()), ('pass', ['second-try'], 2))
        said = job.summary()
        self.assertTrue(said[0].startswith('pass on the second try: '), said[0])
        self.assertIn('first try: FAIL, screen differs (%s' % first.id, said[1])
        row = self.s.done['rytm'][-1]
        self.assertIn('PASS ON THE SECOND TRY', row)
        self.assertIn('first try: FAIL, screen differs', row)
        self.assertEqual(first.state, 'fail')                  # the first result stays as it was
        end = fw.last_call(job=job.id, end='pass')
        self.assertEqual(end['second_try_of']['run'], first.id)
        self.d.save_jobs()
        kept = json.loads(tb.read(os.path.join(daemon.STATE, 'jobs', job.id + '.json')))
        self.assertEqual(kept['second_try_of']['type'], 'screen differs')

    def test_two_fails_are_reported_together_and_a_third_run_is_refused(self):
        token, first = self.failed(OTHER)
        job = self.run_plan(token, second_try=True)
        self.assertEqual(job.state, 'fail')
        said = '\n'.join(job.summary())
        self.assertIn('fail on the second try: ', said)
        self.assertIn(first.id, said)
        self.assertIn('section menu' if 'section menu' in said else 'b.bin', said)
        self.assertIn('FAIL ON THE SECOND TRY TOO', self.s.done['rytm'][-1])
        self.assertNotIn('allows one second try', said)
        self.no('has had its second try .*a third run needs a new go', token)
        with self.assertRaisesRegex(Refused, 'approved once'):      # nor as a first one
            self.run_plan(token)

    def test_refused_without_the_line(self):
        token, _ = self.failed(second_try=False)
        self.no('no second-try line', token)

    def test_refused_before_the_first_and_after_a_pass(self):
        self.gate()
        self.outcomes(PASS)
        token, _ = self.ask()
        self.claim()
        self.no('has not run under this go yet', token)
        self.assertEqual(self.run_plan(token).state, 'pass')
        self.no('did not end in FAIL', token)

    def test_refused_after_a_recovery_and_a_cancel(self):
        token, job = self.failed()
        item = self.d.approvals[token]['items'][0]
        first = item.pop('first')
        for state in ('recovered', 'cancelled'):
            job.state = state
            self.d.note_first_fail(job)
            self.no('did not end in FAIL', token)
        job.state = 'fail'
        self.d.note_first_fail(job)
        self.assertEqual(item['first']['run'], first['run'])

    def test_refused_when_the_go_ended_or_is_another_sessions(self):
        token, _ = self.failed()
        a = self.d.approvals[token]
        a['expires'] -= 10 ** 5
        self.no('expired', token)
        a['expires'] += 10 ** 5
        a['session'] = 'someone-else'
        self.no('belongs to another session', token)
        a['session'], a['ended'] = self.s.sid, time.time()
        self.no('was ended', token)
        a.pop('ended')
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')       # none of that used it up

    def test_refused_when_the_claim_was_let_go(self):
        token, _ = self.failed()
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'], env=self.s.env(),
                       capture_output=True)
        self.no('claim rytm first', token)
        self.claim()
        self.no('the claim it failed under has ended', token)

    def test_refused_when_the_plan_file_changed(self):
        token, _ = self.failed()
        with open(self.plan, 'a', encoding='utf-8') as fh:
            fh.write('\n# a note\n')                           # not even a comment
        self.no('contents of the plan file', token)

    def test_refused_when_the_pass_is_another(self):
        token, _ = self.failed()
        self.gate(n=2)
        self.no('recorded emulator pass', token)

    def test_refused_when_the_unit_is_not_as_the_go_assumed(self):
        token, job = self.failed()
        self.s.os_left['rytm'] = ('other.syx', False, 'b' * 64)
        self.no('the OS on record was as the claim found it, now other.syx', token)
        self.s.os_left.clear()
        self.d.last_run['rytm'] = 'r-other'
        self.no('r-other has run on the unit since', token)
        self.d.last_run['rytm'] = job.id
        self.d.check_hardware(self.s, ['rytm'], restore=True)       # a read changes nothing
        self.assertNotIn('rytm', self.d.touched)
        self.d.check_hardware(self.s, ['rytm'])                     # keys by hand might
        self.no('another call .* has run on the unit since', token)
        self.d.touched.clear()
        self.s.mods_saved[('rytm', 'hardware')] = {'x': 1}
        self.no('/mods/active is changed', token)
        self.s.mods_saved.clear()
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')

    def test_reads_through_the_tools_leave_the_second_try(self):
        token, _ = self.failed()
        reader = os.path.join(self.dir, 'reads.py')
        with open(reader, 'w') as fh:
            fh.write('import sys\nw = sys.argv\nif "--log" in w:\n    open(w[w.index("--log") + 1], "a").write("done\\n")\n'
                     'print("done")\n')
        plans, daemon.RUNNER = daemon.RUNNER, reader
        self.d.mods_stage = lambda *a: lambda rc, out: (0, '')
        daemon.UNITS['rytm']['mods'] = True
        swap(self, daemon, 'MODSGATE', reader)
        # reads also work under a claim that is for the restore only
        elklock.RESTORE_LOCK = True
        elklock.set_restore_lock('rytm', {'since': 1, 'os': 'X', 'session': self.s.sid, 'nonce': 'an earlier claim'})
        hw = {'unit': 'rytm', 'target': 'hardware'}
        for line in ('version', 'stats', 'data ls /projects', 'telos info', 'shot a.png'):
            out = self.d.t_steps(self.s, dict(hw, steps=line))
            self.assertTrue(out[0].startswith('ok'), (line, out))
            self.assertNotIn('rytm', self.d.touched, line)
        with self.assertRaisesRegex(Refused, 'for the restore only'):
            self.d.t_steps(self.s, dict(hw, steps='tap YES'))
        elklock.RESTORE_LOCK = False
        self.assertTrue(self.d.t_steps(self.s, dict(hw, steps='tap YES'))[0].startswith('ok'))
        daemon.RUNNER = plans
        self.no('another call .* has run on the unit since', token)
        self.d.touched.clear()
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')

    def test_slots_that_cannot_be_emptied_stop_it_and_do_not_use_it_up(self):
        token, _ = self.failed()
        self.can_clear = False
        self.no('the test slots are not empty', token)
        self.can_clear = True
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')

    def test_a_unit_without_test_slots_gets_none(self):
        self.gate()
        daemon.UNITS['rytm']['clear_at_release'] = []
        with self.assertRaisesRegex(Refused, 'no clear_at_release slots'):
            self.d.go_request(self.s, {'plans': [self.plan], 'second_try': True})

    def test_off_by_default_and_emulator_runs_need_none(self):
        token, _ = self.failed()
        with self.assertRaisesRegex(Refused, 'free to repeat'):
            self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'emulator', 'second_try': True})
        daemon.SECOND_TRY_ON_UNITS = False
        self.no('switched off here', token)
        with self.assertRaisesRegex(Refused, 'switched off here'):
            self.d.go_request(self.s, {'plans': [self.plan], 'second_try': True})
        with self.assertRaisesRegex(Refused, 'switched off here'):
            self.d.t_hold(self.s, {'unit': 'rytm'})
        self.assertIs(daemon.load_config()['second_try_on_units'], False)


class Hold(Go):
    def setUp(self):
        super().setUp()
        self.token, self.job = self.failed(second_try=False)
        self.other = os.path.join(tb.PLANS, 'st-more-%d.txt' % time.time_ns())
        with open(self.plan, encoding='utf-8') as a, open(self.other, 'w', encoding='utf-8') as b:
            b.write(a.read() + '\n[more]\nsay proves setup: a key\ntap YES\n')
        self.gate(self.other, 3)

    def held(self):
        return (elklock.holder('rytm') or {}).get('hold')

    def gone(self, seconds):
        until = time.time() + seconds
        while elklock.holder('rytm') and time.time() < until:
            time.sleep(0.2)
        return not elklock.holder('rytm')

    def test_an_addition_during_a_hold(self):
        with self.assertRaisesRegex(Refused, 'release rytm first'):      # as always without a hold
            self.ask(plans=[self.other], second_try=False)
        out = self.d.t_hold(self.s, {'unit': 'rytm'})
        self.assertIn('held until', out[0])
        self.assertAlmostEqual(self.held()['until'], time.time() + 1800, delta=20)
        self.assertIn('on hold until', '\n'.join(self.d.t_status(self.s, {})))
        first = json.dumps(self.d.approvals[self.token])
        token, body = self.ask(plans=[self.other], second_try=False)
        self.assertNotEqual(token, self.token)
        self.assertNotIn(os.path.basename(self.plan), body)              # only what is new
        self.assertEqual(json.dumps(self.d.approvals[self.token]), first)     # used items stay used
        self.assertIsNone(self.held())                                    # the yes ends the hold
        self.assertTrue(elklock.mine(elklock.holder('rytm'), session=self.s.sid))
        job = self.run_plan(token, plan=self.other)
        self.assertEqual(job.state, 'pass')

    def test_an_addition_for_another_unit_is_refused(self):
        self.d.t_hold(self.s, {'unit': 'rytm'})
        self.d.go_request = lambda s, a: ([{'item': ('flash', 'a4', 'x'), 'label': 'flash x on a4', 'used': False}], 'b')
        with self.assertRaisesRegex(Refused, 'release rytm first'):
            self.d.t_approve_plan(self.s, {'flashes': [{'unit': 'a4', 'image': 'x'}], 'purpose': 'p'})

    def test_one_hold_a_stop_and_only_after_a_stop(self):
        self.d.t_hold(self.s, {'unit': 'rytm'})
        self.d.end_hold('rytm')
        with self.assertRaisesRegex(Refused, 'has had its hold'):
            self.d.t_hold(self.s, {'unit': 'rytm'})
        self.job.held, self.job.state = False, 'pass'
        with self.assertRaisesRegex(Refused, 'did not end in FAIL'):
            self.d.t_hold(self.s, {'unit': 'rytm'})

    def test_it_ends_at_its_time_with_a_note_of_the_true_state(self):
        swap(self, daemon.secondtry, 'HOLD_S', 6)
        swap(self, daemon.secondtry, 'HOLD_LEAD', 3)
        self.s.os_left['rytm'] = ('build-x.syx', False, 'c' * 64)
        self.d.t_hold(self.s, {'unit': 'rytm'})
        time.sleep(1)
        self.assertIsNotNone(self.held())
        self.assertTrue(self.gone(30))
        note = elklock.read_json(elklock.path('rytm', '.handoff.json'))['note']
        self.assertIn('the hold after %s ended (its time passed)' % self.job.id, note)
        self.assertIn('screen differs', note)
        self.assertIn('build-x.syx', note)
        self.assertEqual(self.cleared, ['release'])
        until = time.time() + 5                  # written just after the claim is let go
        while not self.s.notes and time.time() < until:
            time.sleep(0.05)
        self.assertIn('the hold ended', self.s.notes[-1])

    def test_what_the_release_could_not_clean_is_in_its_note(self):
        swap(self, daemon.secondtry, 'HOLD_LEAD', 1799)
        self.can_clear = False
        self.d.t_hold(self.s, {'unit': 'rytm'})
        self.assertTrue(self.gone(30))
        self.assertIn('NOT CLEAN', elklock.read_json(elklock.path('rytm', '.handoff.json'))['note'])

    def test_a_queued_claim_ends_it(self):
        self.d.t_hold(self.s, {'unit': 'rytm'})
        env = dict(self.s.env(), CLAUDE_CODE_SESSION_ID='test-session-queued',
                   ELKBENCH_SESSION_ID='test-session-queued')
        p = subprocess.Popen([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'next', '--wait', '--timeout',
                              '40s'], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, out)
            self.assertIn('queued for it', out)                 # the handoff note the next holder reads
            with self.assertRaisesRegex(Refused, 'claim rytm first'):
                self.d.t_hold(self.s, {'unit': 'rytm'})
        finally:
            p.kill()
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'], env=env,
                           capture_output=True)

    def test_never_over_listening_or_a_stall(self):
        elklock.mark_stalled('rytm', 'test')
        self.addCleanup(elklock.clear_stalled, 'rytm', 'test')
        with self.assertRaisesRegex(Refused, 'STALLED'):
            self.d.t_hold(self.s, {'unit': 'rytm'})
        elklock.clear_stalled('rytm', 'test')
        elklock.update_info('rytm', lambda i: i.update(listening={'what': 'x', 'since': time.time()}))
        with self.assertRaisesRegex(Refused, 'is listening'):
            self.d.t_hold(self.s, {'unit': 'rytm'})
        elklock.update_info('rytm', lambda i: i.pop('listening'))
        self.d.t_hold(self.s, {'unit': 'rytm'})
        elklock.update_info('rytm', lambda i: i.update(listening={'what': 'x', 'since': time.time()}))
        time.sleep(2.5)                          # the listening test has the unit now: no release under it
        self.assertIsNone(self.held())
        self.assertIsNotNone(elklock.holder('rytm'))
        elklock.update_info('rytm', lambda i: i.pop('listening'))

    def test_an_emulator_call_still_releases_first(self):
        self.d.t_hold(self.s, {'unit': 'rytm'})
        self.d.leave_hardware(self.s, 'emulator', {'action': 'start', 'unit': 'rytm'})
        self.assertTrue(self.gone(10))


NOTHING = 'failed (exit 1): error: no reply to command 0x01 (seq 1) in 10 s'
NOTHING_LOG = 'error: no reply to command 0x01 (seq 1) in 10 s\n'
NO_ANSWER = 'failed (exit 3): the port has not come back in 90 s'


class Flashes(Go):
    """The flash tool and a plan's flash with a stand-in elkflash; the waits are cut short."""

    def setUp(self):
        super().setUp()
        pkg = os.path.join(self.dir, 'elkflash')
        os.makedirs(pkg)
        open(os.path.join(pkg, '__init__.py'), 'w').close()
        with open(os.path.join(pkg, '__main__.py'), 'w') as fh:       # usb-cycle: what the test says, once `go` is there
            fh.write(tf.STAND_IN.replace('if sys.argv[1] == "upgrade":', '''if sys.argv[1] == "usb-cycle":
    if plan["cycle"] != 2:
        while not os.path.exists(os.path.join(here, "go")) and not os.path.exists(arg("--stop-file")):
            time.sleep(0.1)
        open(os.path.join(here, "t0"), "w").write(str(time.time() - 100))
    sys.exit(plan["cycle"])
if sys.argv[1] == "upgrade":''', 1))
        short = os.path.join(self.dir, 'short.py')
        with open(short, 'w') as fh:
            fh.write('import sys\nsys.path.insert(0, %r)\nimport flashsettle as f\n'
                     'f.MIN_WAIT, f.READ_GAP, f.RETRY = 3, 1, 1\nf.settle.__defaults__ = (None, f.LIMIT, 3) + '
                     'f.settle.__defaults__[3:]\nsys.exit(f.main())\n' % tb.HERE)
        swap(self, daemon, 'ELKFLASH', self.dir)
        swap(self, daemon, 'FLASHSETTLE', short)
        swap(self, daemon, 'FLASH_SETTLE', {'hardware': 0, 'emulator': 0})
        swap(self, daemon, 'STALL_SEEN_WAIT', 3)
        self.d.check_telos_before_stock = lambda *a, **k: None
        self.d.flash_pass = lambda *a: {'run_dir': None, 'time': 0}
        self.img = os.path.join(tb.TMP, 'os', 'st-OS1.99.syx')
        with open(self.saved['stock'][0], 'rb') as a, open(self.img, 'wb') as b:
            b.write(a.read() + b' ')
        self.new = ('st-OS1.99.syx', False, daemon.sha256(self.img))
        self.old = ('old.syx', False, 'a' * 64)

    def unit(self, log, last, rc, answers, cycle=0):
        with open(os.path.join(self.dir, 'unit.json'), 'w') as fh:
            json.dump({'log': log, 'last': last, 'rc': rc, 'os': answers, 'cycle': cycle}, fh)

    def go(self, second_try=True):
        self.s.os_left['rytm'] = self.old
        token, body = self.ask(plans=[], flashes=[{'unit': 'rytm', 'image': self.img}], second_try=second_try)
        self.claim()
        return token, body

    def flash(self, token, by_hand=None, **a):
        """by_hand: called once the run waits for the power cycle, after the USB watch is told to go on."""
        self.waited = None
        t = threading.Thread(target=self.hand, args=(by_hand,), daemon=True)
        self.d.t_flash(self.s, dict({'unit': 'rytm', 'image': self.img, 'target': 'hardware', 'approval': token}, **a))
        self.now = next(reversed(self.d.jobs.values()))
        t.start()
        job = fw.wait_end(self.now, 90)
        t.join(10)
        return job

    def hand(self, act):
        job = self.now
        while job.state == 'running' and not job.listening:
            time.sleep(0.1)
        if not job.listening:
            return
        self.waited = (job.listening, job.power_cycle, job.state)
        if act == 'cancel':
            self.d.t_cancel(self.s, {'run_id': job.id, 'note': 'no', 'message_id': 'cmsg_01x'})
            return
        if act != 'nothing':
            open(os.path.join(self.dir, 'go'), 'w').close()
            if act == 'unseen':                  # the stand-in unit restarts with no USB watch on it
                with open(os.path.join(self.dir, 't0'), 'w') as fh:
                    fh.write(str(time.time() - 100))
            time.sleep(0.5)
        while not (elklock.holder('rytm') or {}).get('listening'):
            time.sleep(0.1)
        self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'cmsg_01x'})

    def uploads(self):
        return len(tb.read(os.path.join(self.dir, 'uploads')))

    def test_nothing_sent_gets_one_more_try(self):
        self.unit(NOTHING_LOG, NOTHING, 1, [(0, '1.74')])
        token, body = self.go()
        self.assertIn('A FLASH THAT FAILS (', body)
        self.assertEqual((self.flash(token).state, self.waited), ('fail', None))
        self.unit(tf.HEAD + '   18.0 s  left USB (restarting)\nback after 24 s: Analog Rytm, OS 1.99\n',
                  'ok: back after 24 s: Analog Rytm, OS 1.99', 0, [(0, '1.99')])
        job = self.flash(token, second_try=True)
        self.assertEqual((job.state, self.uploads()), ('pass', 2), job.lines)
        self.assertTrue(job.summary()[0].startswith('pass on the second try: '))
        self.assertIn('PASS ON THE SECOND TRY, first try: FAIL', self.s.done['rytm'][-1])
        with self.assertRaisesRegex(Refused, 'has had its second try'):
            self.flash(token, second_try=True)

    def test_no_retry_without_the_line_or_without_proof(self):
        self.unit(NOTHING_LOG, NOTHING, 1, [(0, '1.74')])
        token, _ = self.go(second_try=False)
        self.flash(token)
        with self.assertRaisesRegex(Refused, 'no second-try line'):
            self.flash(token, second_try=True)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'], env=self.s.env(),
                       capture_output=True)
        self.unit('', 'failed (exit 4): Close Transfer and other MIDI programs.', 4, [(0, '1.74')])
        token, _ = self.go()
        job = self.flash(token)
        self.assertEqual((job.state, self.waited), ('fail', None))
        with self.assertRaisesRegex(Refused, 'unknown after a failed flash|did not prove'):
            self.flash(token, second_try=True)
        self.assertEqual(self.uploads(), 2)

    def test_a_stopped_upload_ends_the_run(self):
        self.unit('device:   Analog Rytm (product id 0x10), OS 1.74, on T\n    10/100 bytes\n',
                  'failed (exit 1): upgrade failed: device stopped answering at offset 0 of 100', 1, [(0, '1.74')])
        token, body = self.go()
        self.assertIn('Anything else ends the run', body)
        self.assertEqual((self.flash(token).state, self.waited), ('fail', None))
        with self.assertRaisesRegex(Refused, 'unknown after a failed flash|did not prove'):
            self.flash(token, second_try=True)

    def test_another_os_ends_the_run_without_a_power_cycle(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (2, '1.74')])
        token, _ = self.go()
        self.assertEqual((self.flash(token).state, self.waited), ('fail', None))
        with self.assertRaisesRegex(Refused, 'did not prove that nothing was sent'):
            self.flash(token, second_try=True, over=self.saved['stock'][0])

    def test_a_hang_on_preparing_ends_the_run(self):
        last = 'failed (exit 3): the device is still answering after 90 s and its port never went away: it has not restarted'
        for answers in ([(0, '1.74')], [(0, None)]):             # it answers as the old OS, or no longer
            self.unit(tf.ANSWERS, last, 3, answers)
            token, _ = self.go()
            job = self.flash(token)
            self.assertEqual((job.state, self.waited, job.failure['flash_outcome']), ('fail', None, 'never restarted'))
            with self.assertRaisesRegex(Refused, 'did not prove that nothing was sent|the OS on record'):
                self.flash(token, second_try=True, over=self.saved['stock'][0])
            subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'], env=self.s.env(),
                           capture_output=True)

    def test_sent_but_unknown_is_settled_by_a_power_cycle(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (100, '1.99')])
        token, _ = self.go()
        job = self.flash(token)
        self.assertEqual(self.waited[1:], (True, 'running'))
        self.assertIn('power cycle it by hand', self.waited[0])
        self.assertEqual((job.state, self.s.os_left['rytm'], self.uploads()), ('pass', self.new, 1), job.lines)
        self.assertIn('after a power cycle by hand (seen on USB)', '\n'.join(job.lines))

    def test_a_late_flash_can_be_kept_failed(self):
        daemon.LATE_FLASH_PASSES = False
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (2, '1.99')])
        token, _ = self.go()
        job = self.flash(token)
        self.assertEqual((job.state, self.s.os_left['rytm']), ('fail', self.new), job.lines)
        self.assertIn('late_flash_passes', '\n'.join(job.lines))

    def test_after_the_power_cycle_another_os_ends_it(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (100, '1.74')])
        token, _ = self.go()
        job = self.flash(token)
        self.assertIsNotNone(self.waited)
        self.assertEqual(job.state, 'fail', job.lines)
        self.assertNotEqual(self.s.os_left['rytm'], self.new)

    def test_a_power_cycle_not_seen_reads_nothing(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (100, '1.99')], cycle=5)
        token, _ = self.go()
        job = self.flash(token, 'nothing')
        self.assertEqual((job.state, self.s.os_left['rytm'][0][:7]), ('fail', 'unknown'), job.lines)
        self.assertIn('was not seen on USB', '\n'.join(job.lines))

    def test_a_unit_off_usb_goes_by_the_persons_word(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None), (100, '1.99')], cycle=2)
        token, _ = self.go()
        job = self.flash(token, 'unseen')
        self.assertEqual(job.state, 'pass', job.lines)
        self.assertIn('not watched on USB', '\n'.join(job.lines))

    def test_cancel_at_the_power_cycle(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None)])
        token, _ = self.go()
        job = self.flash(token, 'cancel')
        self.assertEqual((job.state, self.s.os_left['rytm'][0][:7]), ('cancelled', 'unknown'), job.lines)

    def test_no_power_cycle_is_asked_without_the_line(self):
        self.unit(tf.GONE, NO_ANSWER, 3, [(0, None)])
        token, _ = self.go(second_try=False)
        self.assertEqual((self.flash(token).state, self.waited), ('fail', None))
        self.assertIn('held until', self.d.t_hold(self.s, {'unit': 'rytm'})[0])      # a hold needs no line

    # -- a plan's flash --

    def plan_go(self, *outcomes):
        self.plan = os.path.join(tb.PLANS, 'stock-restore.txt')
        swap(self, daemon, 'flash_expected_os', lambda img: '1.99')
        self.d.check_owner_not_cleared = lambda *a, **k: None
        self.gate()
        self.outcomes(*outcomes)
        token, body = self.ask()
        self.claim()
        return token, body

    def test_a_plan_goes_on_after_its_late_flash(self):
        open(os.path.join(self.dir, 't0'), 'w').write(str(time.time()))
        self.unit('', '', 0, [(0, '1.99')])
        token, body = self.plan_go({'pass': False, 'flash': tf.GONE, 'last': NO_ANSWER}, {'pass': True, 'flash': 'x'})
        self.assertIn('A FLASH THAT FAILS (', body)
        self.assertNotIn('SECOND TRY of', body)
        job = self.run_plan(token)
        said = '\n'.join(job.lines)
        self.assertEqual((job.state, self.runs()), ('pass', 2), said)
        self.assertIn('did not end cleanly', said)
        self.assertIn('its flash settled late', self.s.done['rytm'][-1])
        self.assertTrue(self.s.os_left['rytm'][1])
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'uploads')))     # the plan's flash is its runner's

    def test_a_plan_stays_failed_on_another_os(self):
        open(os.path.join(self.dir, 't0'), 'w').write(str(time.time()))
        self.unit('', '', 0, [(0, '1.74')])
        token, _ = self.plan_go({'pass': False, 'flash': tf.GONE, 'last': NO_ANSWER}, PASS)
        job = self.run_plan(token)
        self.assertEqual((job.state, self.runs()), ('fail', 1), job.lines)
        self.no('is not as this go assumed: the OS on record', token)

    def test_a_plan_whose_flash_sent_nothing_runs_once_more(self):
        self.unit('', '', 0, [(0, '1.99')])
        token, _ = self.plan_go({'pass': False, 'flash': NOTHING_LOG, 'last': NOTHING}, FAIL)
        self.assertEqual(self.run_plan(token).state, 'fail')
        job = self.run_plan(token, second_try=True)
        self.assertEqual((job.state, self.runs(), self.cleared), ('fail', 2, []), job.lines)
        self.no('has had its second try', token)


class RestoreLock(Flashes):
    """What the daemon does with elklock's restore lock."""

    def setUp(self):
        super().setUp()
        elklock.RESTORE_LOCK = True
        cfg = os.path.join(self.dir, 'config.toml')              # for the elklock processes
        with open(cfg, 'w') as fh:
            fh.write('restore_lock = true\n')
        self.d.t_claim_env = None
        real = self.s.env
        self.s.env = lambda *a, **k: dict(real(*a, **k), ELKBENCH_CONFIG=cfg)

    def left_off_rest(self):
        self.unit(tf.HEAD + '   18.0 s  left USB (restarting)\nback after 24 s: Analog Rytm, OS 1.99\n',
                  'ok: back after 24 s: Analog Rytm, OS 1.99', 0, [(0, '1.99')])
        token, _ = self.go(second_try=False)
        self.assertEqual(self.flash(token).state, 'pass')

    def test_it_follows_the_os_on_record(self):
        self.assertIsNone(elklock.restore_lock('rytm'))
        self.left_off_rest()
        rec = elklock.restore_lock('rytm')
        self.assertEqual((rec['os'], rec['session']), ('st-OS1.99.syx', self.s.sid))
        self.d.check_hardware(self.s, ['rytm'])                  # the run that left it goes on as it was
        out = '\n'.join(self.d.t_release(self.s, {'unit': 'rytm', 'note': 'left', 'accept_non_stock': True}))
        self.assertIn('Ask for the restore go now', out)
        self.assertTrue(elklock.read_json(elklock.path('rytm', '.handoff.json'))['note'].startswith('NOT ON REST OS'))
        # the session's next claim is for the restore only
        out = self.d.t_claim(self.s, {'unit': 'rytm', 'purpose': 'restore'})
        self.assertIn('for the restore only', '\n'.join(out))
        with self.assertRaisesRegex(Refused, 'for the restore only'):
            self.d.check_hardware(self.s, ['rytm'], run=True)
        self.d.check_hardware(self.s, ['rytm'], restore=True)
        self.assertTrue(self.d.rests('rytm', daemon.sha256(self.saved['stock'][0])))
        self.assertFalse(self.d.rests('rytm', self.new[2]))
        self.s.os_left['rytm'] = ('stock.syx', True, 'd' * 64)   # way out 1: the rest OS is proven back
        self.d.sync_restore(self.s, 'rytm')
        self.assertIsNone(elklock.restore_lock('rytm'))
        self.d.check_hardware(self.s, ['rytm'], run=True)

    def test_another_session_needs_the_persons_message(self):
        elklock.set_restore_lock('rytm', {'since': 1, 'os': 'X', 'session': 'someone', 'nonce': 'n'})
        with self.assertRaisesRegex(Refused, 'NOT ON REST OS.*Who can clear this'):
            self.d.t_claim(self.s, {'unit': 'rytm', 'purpose': 'x'})
        with self.assertRaisesRegex(Refused, 'takes the id of'):
            self.d.t_claim(self.s, {'unit': 'rytm', 'purpose': 'x', 'clear_restore_lock': 'they said so'})
        self.assertIsNotNone(elklock.restore_lock('rytm'))
        self.d.t_claim(self.s, {'unit': 'rytm', 'purpose': 'x', 'clear_restore_lock': 'cmsg_01abc'})
        self.assertIsNone(elklock.restore_lock('rytm'))
        self.assertIn('restore_lock_cleared', tb.read(os.path.join(daemon.STATE, 'calls.jsonl')))

    def test_after_a_stall_it_ends_once_the_rest_os_is_read_back(self):
        self.claim()
        elklock.mark_stalled('rytm', 'test')
        self.addCleanup(elklock.clear_stalled, 'rytm', 'test')
        self.s.os_left['rytm'] = ('stock.syx written, STALLED on its restart', False)
        self.d.sync_restore(self.s, 'rytm')
        self.assertIn('STALLED on its restart', elklock.restore_line('rytm'))
        self.s.os_left['rytm'] = ('new.syx', False, 'c' * 64)       # power cycled, but not on its rest OS
        elklock.clear_stalled('rytm', 'test')
        self.d.sync_restore(self.s, 'rytm')
        self.assertIn('new.syx', elklock.restore_line('rytm'))
        elklock.mark_stalled('rytm', 'test')
        self.s.os_left['rytm'] = ('stock.syx', True, 'd' * 64)
        self.d.sync_restore(self.s, 'rytm')
        self.assertIsNotNone(elklock.restore_lock('rytm'))          # not power cycled yet
        elklock.clear_stalled('rytm', 'test')
        self.d.sync_restore(self.s, 'rytm')
        self.assertIsNone(elklock.restore_lock('rytm'))

    def test_the_stall_cycle_of_a_stock_restore_ends_it(self):
        stock = self.saved['stock'][0]
        self.claim()

        def branch(s, u, job, folder, img=None, flog=None):
            elklock.clear_stalled('rytm', 'test')
            job.stall['cycled'] = True
            job.stall['lines'] += self.read
            return (0 if self.read else 1), ''
        self.d.stall_branch = branch
        for self.read, locked in ([], True), (['readback: back after 2 s: Analog Rytm, OS 1.74'], False):
            elklock.mark_stalled('rytm', 'test')
            self.addCleanup(elklock.clear_stalled, 'rytm', 'test')
            self.s.os_left['rytm'] = ('stock written, STALLED on its restart', False)
            self.d.sync_restore(self.s, 'rytm')
            self.assertIsNotNone(elklock.restore_lock('rytm'))
            self.d.t_stall_cycle(self.s, {'unit': 'rytm', 'image': stock})
            fw.wait_end(next(reversed(self.d.jobs.values())), 30)
            self.assertEqual(elklock.restore_lock('rytm') is not None, locked, self.s.os_left)

    def test_a_flash_that_dies_or_sends_nothing(self):
        self.claim()
        self.d.restore_before_flash(self.s, 'rytm', self.img)    # the daemon dies here: the mark stays
        self.assertIn('its end is not on record', elklock.restore_lock('rytm')['os'])
        self.d.sync_restore(self.s, 'rytm')                      # it came back and nothing had been sent
        self.assertIsNone(elklock.restore_lock('rytm'))

    def test_off_writes_nothing(self):
        elklock.RESTORE_LOCK = False
        self.left_off_rest()
        self.assertFalse(os.path.exists(elklock.path('rytm', '.restore.json')))
        elklock.RESTORE_LOCK = True
        self.d.sync_restore(self.s, 'rytm')
        self.assertTrue(os.path.exists(elklock.path('rytm', '.restore.json')))


for name in [n for n in dir(Flashes) if n.startswith('test_')]:       # RestoreLock has Flashes' fixtures, not its tests
    setattr(RestoreLock, name, None)


if __name__ == '__main__':
    unittest.main()
