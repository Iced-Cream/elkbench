"""Offline tests of handovers (handover.py, the daemon's `handover` tool): what may be sent by hand, who
may send it, what a go has to say, and that a run which recovered is a pass to nothing. No unit and no
emulator: the runner is stood in for, with test_elkbench's fixtures and scratch lock.

    python -m unittest test_handover
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest

import handover
import test_elkbench as tb
from test_failure_wiring import Base, last_call, wait_end

daemon = tb.daemon
PLAN = ['tap YES', 'save-project 121 "~T A" GLOBAL,YES   # a note', 'keys GLOBAL,DOWN', 'cc 1 7 100', 'expect-screen a']


class Rules(unittest.TestCase):
    def ok(self, *parts, **kw):
        return handover.check_steps(list(parts), PLAN, daemon.read_step, **kw)

    def no(self, why, *parts, **kw):
        with self.assertRaisesRegex(handover.Refused, why):
            self.ok(*parts, **kw)

    def test_reads_need_no_test_project(self):
        self.assertFalse(self.ok('ping', 'stats', 'shot a.png', 'wait 2', 'version', 'data ls /projects', 'telos info'))
        self.assertFalse(self.ok('stats', reads_only='x'))

    def test_keys_need_one(self):
        self.assertTrue(self.ok('tap NO', 'keys UP,YES', 'turn A 10'))
        self.no('reads only in this handover: no stats', 'stats', 'tap NO', reads_only='no stats')

    def test_outside_the_go(self):
        self.assertTrue(self.ok('save-project 121 "~T A"  GLOBAL,YES'))      # the plan's own line
        self.no('outside the go', 'save-project 122 "~T A" GLOBAL,YES')
        self.no('outside the go', 'cc 1 7 101')
        self.assertTrue(self.ok('keys GLOBAL,DOWN'))
        self.no('GLOBAL menu', 'tap GLOBAL')
        self.no('GLOBAL menu', 'keys func(global),DOWN')
        for step in ('flash x.syx', 'send k.syx', 'power-cycle', 'mods-put a b', 'telos put x', 'dump 0 4 a', 'peek 0 4',
                     'capture a 1', 'tap-noreply YES', 'mods-active none', 'data clear /projects/1', 'reopen'):
            self.no('not allowed', step)

    def test_a_few_at_a_time(self):
        self.no('at most 12', *['tap NO'] * 13)
        self.no('at most 40', 'keys ' + ','.join(['UP'] * 41))
        self.no('at most 60 s', 'wait 61')
        self.no('waits', 'wait -5')
        self.no('waits', 'wait nan')
        self.no('bare file name', 'shot ../a.png')
        self.no('no steps')

    def test_what_proves_a_test_project(self):
        t = handover.test_project
        self.assertTrue(t("active project: kit 1 is '~T A' (a test project)"))
        self.assertFalse(t("active project: kit 1 is 'MINE' (not a test project)"))
        self.assertFalse(t("active project: kit 1 is '~T A'"))              # no policy: nobody vouches
        self.assertFalse(t("active project: kit 1 is '(a test project)'"))   # a name can't
        self.assertFalse(t('failed: TimeoutError: no dump arrived'))
        self.assertFalse(t(''))

    def test_the_limits_are_the_runners(self):
        root = os.environ.get('ELKBENCH_TEST_ANALOGHEALTH')
        if not root or not os.path.isfile(os.path.join(root, 'tools', 'runpause.py')):
            self.skipTest('no analoghealth with runpause.py')
        text = tb.read(os.path.join(root, 'tools', 'runpause.py'))
        for name in ('ENV', 'LIMIT_S', 'MOST', 'CPU_END', 'RECOVERED', 'RECOVERED_EXIT'):
            got = re.search(r'^%s = (\S+(?: \S+)*?)(?:  .*)?$' % name, text, re.M).group(1)
            self.assertEqual(eval(got), getattr(handover, name), name)


PAUSE = {'n': 1, 'section': 'start', 'line': 'expect-screen home', 'detail': 'AssertionError: screen differs from home',
         'failure': {'type': 'screen differs', 'actor': 'thread', 'sent': 'not known'}, 'feature_check': False}
RECOVERED = {'emulator': True, 'pass': False, 'verdict': 'PASS AFTER RECOVERY', 'failure': PAUSE['failure'],
             'steps': [{'step': 'start', 'result': 'recovered', 'detail': 'x'}, {'step': 'start', 'result': 'ok'}],
             'handovers': [dict(PAUSE, action='retried', cause='a popup', steps=[{'step': 'tap NO', 'ok': True}])]}


class Run(Base):
    """A run that ended after a handover, read by everything that reads a verdict."""

    def setUp(self):
        super().setUp()
        self.plan = os.path.join(tb.PLANS, 'menus.txt')
        self.info = self.d.plan_info(self.plan)
        self.on = daemon.HANDOVER_ON_UNITS
        self.addCleanup(setattr, daemon, 'HANDOVER_ON_UNITS', self.on)
        real = daemon.handover_refusal
        self.addCleanup(setattr, daemon, 'handover_refusal', real)
        daemon.handover_refusal = lambda t: real(t) if not str(real(t)).startswith('handover needs') else (
            None if t == 'emulator' or daemon.HANDOVER_ON_UNITS else 'handovers on a unit are switched off here')

    def folder(self, summary):
        d = os.path.join(tb.TMP, 'ho-%d' % len(os.listdir(tb.TMP)))
        daemon.write_json(os.path.join(d, 'summary.json'), summary)
        return d

    def emu(self):
        self.d.emu_ready = lambda *a, **k: ('tcp:127.0.0.1:7399', [])
        self.d.emulators[(self.s.sid, 'rytm')] = dict(
            proc=type('P', (), {'poll': lambda self: None, 'pid': 99})(), session=self.s.sid, build='x', sha='b' * 64,
            address='tcp:127.0.0.1:7399')
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:7399'

    def finish(self, summary=RECOVERED, rc=20, **args):
        self.stub_start()
        self.emu()
        self.d.t_run_plan(self.s, dict({'plan': self.plan, 'target': 'emulator', 'handover': True}, **args))
        job, _ = self.started[-1]
        d = self.folder(summary)
        word = 'PASS' if summary['pass'] else summary.get('verdict', 'FAIL')
        out = 'menus on the emulator: %s (2 steps, 9 s) - %s\n  ok   start 0\nhandover 1, start: retried; cause: a popup; ' \
              'home matched\nhandover 1 sent: tap NO\n' % (word, d)
        self.done(job, rc, out)
        return job, out

    def test_no_gate_pass(self):
        job, _ = self.finish()
        self.assertEqual(job.state, 'recovered')
        self.assertIsNone(self.d.plan_pass(self.info))
        said = '\n'.join(job.summary())
        self.assertTrue(said.startswith('recovered: '), said)
        self.assertNotIn('recorded as the emulator pass', said)
        for part in ('PASS AFTER RECOVERY', 'a popup', 'handover 1 sent: tap NO', 'counts as no pass',
                     'cannot tell what a key does', 'failure: screen differs'):
            self.assertIn(part, said)

    def test_a_plain_pass_of_the_same_run_is_one(self):
        job, _ = self.finish({'emulator': True, 'pass': True, 'steps': [{'step': 'start', 'result': 'ok'}]}, 0)
        self.assertEqual(job.state, 'pass')
        self.assertIsNotNone(self.d.plan_pass(self.info))

    def test_any_doubt_is_a_fail(self):
        for summary, rc in ((RECOVERED, 0), (RECOVERED, 1), (dict(RECOVERED, verdict='FAIL'), 20),
                            (dict(RECOVERED, handovers=[]), 20)):
            job, _ = self.finish(summary, rc)
            self.assertEqual(job.state, 'fail', (summary.get('verdict'), rc))
            self.assertIsNone(self.d.plan_pass(self.info))

    def test_the_other_readers(self):
        _, out = self.finish()
        self.assertFalse(self.d.plan_outcome(20, out)[0])
        self.assertFalse(self.d.plan_outcome(0, out)[0])
        d = self.d.plan_run_dir(out)
        self.assertTrue(os.path.isdir(d))
        self.assertFalse(daemon.start_verdict(None, 20, d)[0])
        self.assertFalse(daemon.start_verdict('start', 20, d)[0])
        self.assertFalse(daemon.start_run_verdict(None, False, [RECOVERED])[0])
        self.assertFalse(daemon.start_run_verdict('start', False, [RECOVERED])[0])
        self.assertIsNone(re.search(r': PASS \(', out))           # the setup snapshot's own check
        self.d.record_pass(self.info['key'], {'run_dir': d})       # even one recorded by mistake
        self.assertIsNone(self.d.find_pass(self.info['key']))

    def test_the_records_carry_it(self):
        self.stub_start()
        self.emu()
        self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'emulator', 'handover': True})
        job, _ = self.started[-1]
        del self.d.start                                           # the real one from here
        d = self.folder(RECOVERED)
        code = 'import sys; print(%r); sys.exit(20)' % (
            'menus on the emulator: PASS AFTER RECOVERY (2 steps, 9 s) - %s' % d)
        self.d.start(job, [[sys.executable, '-c', code], [sys.executable, '-c', 'print("next part ran")']],
                     tb.TMP, self.done)
        wait_end(job)
        self.assertEqual(job.state, 'recovered', job.lines)
        self.assertIn('next part ran', tb.read(job.log))
        rec = last_call(job=job.id, end='recovered')
        self.assertEqual(rec['handovers']['verdict'], 'PASS AFTER RECOVERY')
        self.assertIn('cause: a popup; sent: tap NO', rec['handovers']['story'])
        self.assertEqual(rec['failure']['type'], 'screen differs')
        self.d.save_jobs()
        kept = json.loads(tb.read(os.path.join(daemon.STATE, 'jobs', job.id + '.json')))
        self.assertEqual(kept['handovers']['handovers'][0]['steps'][0]['step'], 'tap NO')

    def test_a_later_failed_stage_is_a_fail(self):
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x')
        job.handover_on, got = True, []
        said = 'print("p on the emulator: PASS AFTER RECOVERY (2 steps, 1 s) - x"); raise SystemExit(20)'
        self.d.start(job, [[sys.executable, '-c', said], lambda rc, out: (got.append(rc), (1, 'no'))[1]],
                     tb.TMP, lambda job, rc, out: (got.append(rc), setattr(job, 'state', 'fail')))
        wait_end(job)
        self.assertEqual(got, [0, 1])

    def test_exit_20_without_a_handover_is_an_error_as_before(self):
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x')
        got = []
        self.d.start(job, [[sys.executable, '-c', 'raise SystemExit(20)'], lambda rc, out: got.append('ran')],
                     tb.TMP, lambda job, rc, out: (got.append(rc), setattr(job, 'state', 'fail')))
        wait_end(job)
        self.assertEqual(got, [20])

    def test_exit_20_without_the_runners_word_is_an_error(self):
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'x')
        job.handover_on, got = True, []
        self.d.start(job, [[sys.executable, '-c', 'raise SystemExit(20)'], lambda rc, out: got.append('ran')],
                     tb.TMP, lambda job, rc, out: (got.append(rc), setattr(job, 'state', 'fail')))
        wait_end(job)
        self.assertEqual(got, [20])

    def test_twice_on_one_build_is_a_finding(self):
        try:
            os.remove(os.path.join(daemon.STATE, 'recoveries.json'))
        except FileNotFoundError:
            pass
        one, _ = self.finish()
        two, _ = self.finish()
        self.info['name'], keep = 'another plan', self.info['name']      # another plan's stop is another matter
        self.assertEqual(self.d.repeat_offenders(one, self.info, handover.marks([RECOVERED]), 'b' * 64), [])
        self.info['name'] = keep
        self.assertNotIn('FINDING', '\n'.join(one.lines))
        self.assertIn('FINDING about this build', '\n'.join(two.lines))
        self.assertIn(one.id, '\n'.join(two.lines))

    # --- the go --------------------------------------------------------------------------

    def gated(self):
        d = self.folder({'emulator': True, 'pass': True})
        self.d.record_pass(self.info['key'], {'run_dir': d})

    def test_the_go_text(self):
        self.gated()
        items, body = self.d.go_request(self.s, {'plans': [self.plan]})
        self.assertNotIn('HANDOVER', body)
        self.assertEqual(set(items[0]), {'item', 'label', 'used'})
        daemon.HANDOVER_ON_UNITS = False
        with self.assertRaisesRegex(daemon.Refused, 'switched off'):
            self.d.go_request(self.s, {'plans': [self.plan], 'handover': True})
        daemon.HANDOVER_ON_UNITS = True
        self.assertEqual(self.d.go_request(self.s, {'plans': [self.plan]}), (items, body))    # still only when asked
        items, said = self.d.go_request(self.s, {'plans': [self.plan], 'handover': True})
        self.assertTrue(items[0]['handover'])
        line = [l for l in said.splitlines() if l.startswith('HANDOVER ALLOWED on rytm')]
        self.assertEqual(len(line), 1)
        self.assertIn('at most 3 times in a run, 15 min each', line[0])
        self.assertEqual(said.replace(line[0] + '\n\n', ''), body)

    def hardware(self, marked, on=True, **args):
        self.gated()
        self.stub_start()
        self.claim()
        daemon.HANDOVER_ON_UNITS = on
        self.d.check_connected = lambda unit, target: None
        self.d.approvals['ap-1'] = dict(session=self.s.sid, created=time.time(), expires=time.time() + 60, text='', items=[
            dict({'item': ['plan', self.info['key']], 'label': 'plan', 'used': False}, **({'handover': True} if marked else {}))])
        self.d.t_run_plan(self.s, dict({'plan': self.plan, 'target': 'hardware', 'approval': 'ap-1'}, **args))
        return self.started[-1][0]

    def test_a_unit_run_pauses_only_under_a_go_that_says_so(self):
        job = self.hardware(True)
        self.assertEqual(job.env()[handover.ENV], job.handover_file)
        for marked, on, args in ((False, True, {}), (True, False, {}), (True, True, {'handover': False})):
            job = self.hardware(marked, on, **args)
            self.assertFalse(job.handover_on, (marked, on, args))
            self.assertNotIn(handover.ENV, job.env())
        with self.assertRaisesRegex(daemon.Refused, 'no handover line'):
            self.hardware(False, True, handover=True)
        self.assertFalse(self.d.approvals['ap-1']['items'][0]['used'])

    def test_the_test_log_row(self):
        job = self.hardware(True)
        d = self.folder(dict(RECOVERED, emulator=False))
        self.done(job, 20, 'menus on rytm: PASS AFTER RECOVERY (2 steps, 9 s) - %s\n' % d)
        row = self.s.done['rytm'][-1]
        self.assertIn('PASS AFTER RECOVERY (', row)
        self.assertIn('[start], screen differs: retried; cause: a popup; sent: tap NO', row)

    def test_emulator_runs_pause_only_when_asked(self):
        self.stub_start()
        self.emu()
        self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'emulator'})
        self.assertNotIn(handover.ENV, self.started[-1][0].env())
        with self.assertRaisesRegex(daemon.Refused, 'references are recorded'):
            self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'emulator', 'handover': True, 'record_refs': True})

    def test_the_digitone_cannot(self):
        self.assertFalse(daemon.can_pause('digitone'))
        self.assertTrue(daemon.can_pause('rytm') and daemon.can_pause('a4'))


class Hands(Base):
    """The handover tool while a run is paused."""

    def setUp(self):
        super().setUp()
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:7399'
        self.job = j = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'plan x')
        j.handover_on, j.plan_info = True, {'steps': [('a', PLAN)]}
        self.d.jobs[j.id] = j
        self.run_dir = os.path.join(tb.TMP, 'hands-' + j.id)
        self.pause()
        self.sent, self.active, self.cpu, self.fail = [], '(a test project)', 50.0, None
        real = daemon.run_tree
        self.addCleanup(setattr, daemon, 'run_tree', real)
        daemon.run_tree = self.fake
        self.addCleanup(lambda: setattr(j, 'state', 'pass'))

    def pause(self, **kw):
        rec = dict(PAUSE, most=3, plan='x', wrote=False, reads_only=None, keys_released=True, run_dir=self.run_dir,
                   shot='handover-1.png', since=time.time(), until=time.time() + 300, next='b', retry_from='start')
        rec.update(kw)
        daemon.write_json(self.job.handover_file, rec)
        return rec

    def fake(self, cmd, timeout, cwd=None, env=None):
        """analogrun: `active`, `do STEPS --out DIR`; a step that is self.fail fails as a missed key."""
        said, rc, last = '', 0, 'ok'
        if 'active' in cmd:
            said = "active project: kit 1 is 'X' %s\n" % self.active
        elif 'do' in cmd:
            steps = cmd[cmd.index('do') + 1].split('; ')
            for n, st in enumerate(steps, 1):
                self.sent.append(st)
                said += '%3d  %s\n' % (n, st)
                if st == self.fail:
                    rc, last = 1, 'failed: RuntimeError: key action expired before the unit took it'
                    break
                if st == 'stats':
                    if self.cpu is None:
                        rc, last = 1, 'failed: RuntimeError: no stats'
                        break
                    said += '  second 1: CPU %.1f %%\n' % self.cpu
        with open(cmd[cmd.index('--log') + 1], 'a', encoding='utf-8') as fh:
            fh.write(said)
        r = subprocess.CompletedProcess(cmd, rc, last + '\n', '')
        r.timed_out = False
        return r

    def go(self, steps=None, sess=None, **kw):
        return self.d.t_handover(sess or self.s, dict({'run_id': self.job.id}, **dict(kw, **({'steps': steps} if steps else {}))))

    def kept(self):
        return daemon.read_json(self.job.handover_file + '.steps', [])

    def no(self, why, *a, **kw):
        with self.assertRaisesRegex(daemon.Refused, why):
            self.go(*a, **kw)

    def test_nothing_is_sent_while_the_runner_goes_on(self):
        self.pause(resuming=True)
        self.no('going on already', 'stats')
        self.no('going on already', action='skip', cause='x')
        self.pause()
        daemon.write_json(self.job.handover_file + '.answer', {'id': 'a', 'action': 'retry'})
        self.addCleanup(os.remove, self.job.handover_file + '.answer')
        self.no('going on already', 'stats')
        self.assertEqual(self.sent, [])

    def test_hand_steps_taint_the_emulator(self):
        e = self.d.emulators[(self.s.sid, 'rytm')] = {}
        self.addCleanup(self.d.emulators.pop, (self.s.sid, 'rytm'))
        real, self.d.emu_port = self.d.emu_port, lambda *a: 'tcp:x'
        self.addCleanup(setattr, self.d, 'emu_port', real)
        self.go('stats')
        self.assertFalse(e.get('history'))
        self.go('tap NO')
        self.assertTrue(e['history'][-1]['taints'])

    def test_status_shows_the_pause_at_once(self):
        t = time.time()
        out = '\n'.join(self.d.t_status(self.s, {'run_id': self.job.id, 'wait_s': 60}))
        self.assertLess(time.time() - t, 5)
        for part in ('handover: 1 of 3', 'expect-screen home', 'handover-1.png', 'first to act: thread', self.job.id):
            self.assertIn(part, out)

    def test_steps_answer_with_a_new_screenshot(self):
        out = self.go('tap NO; wait 1')
        self.assertTrue(out[0].startswith('ok: 2 step(s)'), out)
        self.assertIn('after-2.png', '\n'.join(out))
        self.assertEqual(self.sent, ['tap NO', 'wait 1', 'shot after-2.png'])
        self.assertEqual(self.kept(), [{'step': 'tap NO', 'ok': True}, {'step': 'wait 1', 'ok': True}])

    def test_only_the_session_that_started_it(self):
        self.no('only the session that started', 'stats', sess=daemon.Session('other', os.getpid(), tb.TMP))
        self.assertEqual(self.sent, [])

    def test_only_while_paused(self):
        self.pause(until=time.time() - 1)
        self.no('not paused', 'stats')
        os.remove(self.job.handover_file)
        self.no('not paused', 'stats')

    def test_without_proof_reads_only(self):
        for self.active in ('(not a test project)', ''):
            self.no('no proof that a test project is active', 'tap NO')
        self.assertEqual((self.sent, self.kept()), ([], []))
        self.assertTrue(self.go('stats')[0].startswith('ok'))

    def test_a_refused_step_sends_nothing(self):
        self.no('outside the go', 'tap NO; save-project 125 "~T B" YES')
        self.assertEqual((self.sent, self.kept()), ([], []))

    def test_missed_key_reads_the_cpu(self):
        self.fail = 'tap UP'
        out = self.go('tap NO; tap UP; tap YES')
        self.assertTrue(out[0].startswith('fail: failed: RuntimeError: key action expired'), out)
        self.assertIn('CPU 50.0 %', '\n'.join(out))
        self.assertEqual(self.kept(), [{'step': 'tap NO', 'ok': True}, {'step': 'tap UP', 'ok': False}])   # YES never went

    def test_missed_key_without_stats_leaves_reads(self):
        self.fail, self.cpu = 'tap UP', None
        self.go('tap UP')
        self.no('gives no stats', 'tap NO')
        self.assertTrue(self.go('ping')[0].startswith('ok'))

    def test_missed_key_on_a_full_cpu_ends_the_run(self):
        self.fail, self.cpu, ended = 'tap UP', 98.4, []

        def runner():
            while not ended:
                a = daemon.read_json(self.job.handover_file + '.answer', None)
                if a:
                    ended.append(a)
                    os.remove(self.job.handover_file)
                time.sleep(0.02)
        threading.Thread(target=runner, daemon=True).start()
        out = self.go('tap UP')
        self.assertIn('98 % or more ends the run', out[0])
        self.assertEqual(ended[0]['action'], 'end')

    def test_go_on_needs_the_cause_and_reports_a_refusal(self):
        self.no('say the cause', action='retry')
        self.no('give steps', action='retry', steps='stats', cause='x')
        self.no('give steps')

        def runner():
            while True:
                a = daemon.read_json(self.job.handover_file + '.answer', None)
                if a:
                    return self.pause(refused='not the screen [start] starts from', refused_id=a['id'])
                time.sleep(0.02)
        threading.Thread(target=runner, daemon=True).start()
        out = self.go(action='retry', cause='a popup')
        self.assertIn('not the screen', out[0])

    def test_one_call_at_a_time(self):
        with self.job.hand:
            self.no('another handover call', 'stats')

    def test_no_time_left_sends_nothing(self):
        self.pause(until=time.time() + 5)
        self.no('no time left', 'stats')
        self.assertEqual(self.sent, [])

    def test_hardware_needs_the_claim_still(self):
        self.job.target = 'hardware'
        self.no('claim rytm first', 'stats')
        self.claim()
        self.assertTrue(self.go('stats')[0].startswith('ok'))
        with self.assertRaises(daemon.Refused):          # the claim is not given back under a paused run
            self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})


class Lock(Base):
    def test_a_second_command_runs_beside_the_paused_one(self):
        """The paused runner stays an `elklock run`, which keeps the claim; the steps by hand are another."""
        self.claim()
        code = 'import time; time.sleep(4)'
        p = subprocess.Popen([sys.executable, daemon.ELKLOCK, 'run', 'rytm', '--', sys.executable, '-c', code],
                             env=self.s.env())
        time.sleep(1.5)
        r = subprocess.run([sys.executable, daemon.ELKLOCK, 'run', 'rytm', '--', sys.executable, '-c', 'print("hand")'],
                           env=self.s.env(), capture_output=True, text=True)
        self.assertIn('hand', r.stdout)
        runs = daemon.elklock.live_runs(daemon.elklock.holder('rytm'))
        self.assertEqual(len(runs), 1)                    # the first still counts: the claim can't end by idle time
        self.assertEqual(p.wait(20), 0)


if __name__ == '__main__':
    unittest.main()
