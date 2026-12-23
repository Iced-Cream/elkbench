"""Offline tests for the everyday fixes (package 3): the go request wording, the emulator tool's
replace and idle stop, release of a unit this session never drove, read-only steps, the
clear-test-slots go item and cancel of a run waiting at a listen, replug or power-cycle step.
No unit and no emulator: commands are stood in for, and the scratch lock of test_elkbench is used.

    python -m unittest test_everyday
"""
import json
import os
import re
import subprocess
import sys
import time
import unittest

import test_elkbench as tb      # its fixtures, scratch config and scratch lock; none of its tests run here

daemon = tb.daemon
HERE = tb.HERE


def joined(text):
    """Source text with adjacent string literals joined and whitespace folded, so a phrase split
    across two literals or lines is found."""
    text = re.sub(r"""(['"])\s*\n\s*(['"])""", '', text)
    return re.sub(r'\s+', ' ', text)


def read(name):
    with open(os.path.join(HERE, name), encoding='utf-8') as fh:
        return fh.read()


class GoRequestWording(unittest.TestCase):
    """Decided 2026-12-21: a short request, with the full text at most as a linked file, never the
    full go text word for word in the chat."""

    PLACES = ('daemon.py', 'launcher.py', 'README.md', os.path.join('docs', 'testing-practices.md'))

    def test_no_word_for_word_anywhere(self):
        for name in self.PLACES:
            text = joined(read(name))
            for phrase in ('word for word', 'post it once', 'post the text once', 'post this request'):
                self.assertNotIn(phrase, text.lower(), '%s still says %r' % (name, phrase))

    def test_replies_ask_for_a_short_request_with_a_linked_file(self):
        self.assertIn('linked file', daemon.SHORT_REQUEST)
        desc = {n: d for n, d, _ in daemon.TOOLS}
        self.assertIn('short request', desc['approval_text'])
        self.assertIn('linked file', desc['approval_text'])
        s = daemon.Session('test-wording', os.getpid(), tb.TMP)
        job = daemon.Job(s, 'approval', 'rytm', 'hardware', 'approval request')
        job.body = 'THE FULL TEXT'
        job.settle = lambda ok, how: None          # its timeout's No changes nothing here
        out = '\n'.join(daemon.Daemon().in_thread(job))
        self.assertIn('short request', out)
        self.assertIn('linked file', out)
        for name in ('README.md', os.path.join('docs', 'testing-practices.md')):
            self.assertIn('linked file', joined(read(name)), name)
        self.assertIn('linked file', joined(read('launcher.py')))


class Base(unittest.TestCase):
    """test_elkbench's InProcess set-up, without its tests."""
    setUp = tb.InProcess.setUp
    tearDown = tb.InProcess.tearDown
    fake_power_off_emulator = tb.InProcess.fake_power_off_emulator

    def claim(self, unit='rytm', via_tool=False):
        if via_tool:
            return self.d.t_claim(self.s, {'unit': unit, 'purpose': 'elkbench test'})
        subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', unit, '--for', 'elkbench test'],
                       env=self.s.env(), capture_output=True)


class EmulatorTool(Base):
    BUILD = os.path.join(tb.TMP, 'os', 'test-build.syx')

    def test_stop_with_nothing_running_succeeds(self):
        self.fake_power_off_emulator('rytm')
        out = self.d.t_emulator(self.s, {'action': 'stop', 'unit': 'rytm'})
        self.assertEqual(out[0], 'ok: no rytm emulator of yours was running; nothing to stop')
        self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD})
        self.assertEqual(self.d.t_emulator(self.s, {'action': 'stop', 'unit': 'rytm'}),
                         ['ok: stopped your rytm emulator'])
        out = self.d.t_emulator(self.s, {'action': 'stop', 'unit': 'rytm'})     # twice: still fine
        self.assertTrue(out[0].startswith('ok: no rytm emulator'), out)

    def test_replace_stops_your_own_first(self):
        self.fake_power_off_emulator('rytm')
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        start = lambda **k: self.d.t_emulator(self.s, dict(k, action='start', unit='rytm', build=self.BUILD))
        start()
        first = self.d.emulators[(self.s.sid, 'rytm')]
        with self.assertRaisesRegex(daemon.Refused, 'already runs a rytm emulator .* replace true'):
            start()                                           # without replace: refused, as before
        self.assertIsNone(first['proc'].poll())
        out = start(replace=True)
        self.assertTrue(out[0].startswith('ok: rytm emulator running headless'), out)   # emu_ready reads [0]
        self.assertTrue(any(l.startswith('replaced: your rytm emulator on %s' % first['address']) for l in out), out)
        self.assertIsNotNone(first['proc'].poll())            # the old one is gone
        second = self.d.emulators[(self.s.sid, 'rytm')]
        self.assertIsNot(second, first)
        self.assertIsNone(second['proc'].poll())

    def test_replace_refused_while_a_run_uses_it(self):
        self.fake_power_off_emulator('rytm')
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD})
        e = self.d.emulators[(self.s.sid, 'rytm')]
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'plan x')
        self.d.jobs[job.id] = job
        try:
            with self.assertRaisesRegex(daemon.Refused, 'replace: a run of yours goes on'):
                self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD, 'replace': True})
            self.assertIsNone(e['proc'].poll())               # left running
        finally:
            job.state = 'pass'
        port = self.d.busy_port('rytm@%s' % e['address'], 'emulator', 'steps')
        try:
            with self.assertRaisesRegex(daemon.Refused, 'replace: a call of yours is using'):
                self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD, 'replace': True})
        finally:
            port.release()

    def test_replace_never_touches_another_sessions_emulator(self):
        self.fake_power_off_emulator('rytm')
        os.makedirs(os.environ['ELKBENCH_DIR'], exist_ok=True)
        other = daemon.Session('test-other-session', os.getpid(), tb.TMP)
        self.d.t_emulator(other, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD})
        theirs = self.d.emulators[(other.sid, 'rytm')]
        out = self.d.t_emulator(self.s, {'action': 'start', 'unit': 'rytm', 'build': self.BUILD, 'replace': True})
        self.assertFalse(any(l.startswith('replaced') for l in out), out)   # none of ours ran: nothing replaced
        self.assertIsNone(theirs['proc'].poll())
        self.assertEqual(self.d.t_emulator(self.s, {'action': 'stop', 'unit': 'rytm'}),
                         ['ok: stopped your rytm emulator'])
        self.assertIsNone(theirs['proc'].poll())


class UndrivenRelease(Base):
    """A unit this session sent nothing to: release neither clears its test slots nor needs it on USB.
    In doubt (a claim taken outside the claim tool, a hardware call, device use elklock saw) every
    check stays."""

    def setUp(self):
        Base.setUp(self)
        self.calls = []
        saved = daemon.UNITS['rytm'].get('clear_at_release')
        daemon.UNITS['rytm']['clear_at_release'] = [121, 122]
        self.addCleanup(lambda: daemon.UNITS['rytm'].__setitem__('clear_at_release', saved or []))
        self.d.empty_test_slots = lambda s, u: (self.calls.append(u), (True, ['test slots 121-122 empty (data ls)']))[1]

        def off_usb(unit, target):
            raise daemon.Refused('%s is not on USB (no port)' % unit)
        self.d.check_connected = off_usb

    def handoff(self):
        return json.loads(tb.read(os.path.join(os.environ['ELKLOCK_DIR'], 'rytm.handoff.json')))

    def test_claimed_and_left_alone(self):
        self.claim(via_tool=True)
        out = self.d.t_release(self.s, {'unit': 'rytm', 'note': 'not used after all'})
        self.assertTrue(out[0].startswith('ok: released rytm'), out)
        self.assertEqual(self.calls, [])
        self.assertIn('rytm: ' + daemon.UNDRIVEN_LINE + '; test slots 121-122 not checked', out)
        note = self.handoff()['note']
        self.assertIn('test slots 121-122 not checked', note)
        self.assertNotIn('empty (data ls)', note)

    def test_a_hardware_call_makes_it_driven(self):
        self.claim(via_tool=True)
        self.d.check_hardware(self.s, ['rytm'])        # what every step, plan, flash, data call and shot passes
        with self.assertRaisesRegex(daemon.Refused, 'test slots are not empty'):
            self.d.empty_test_slots = lambda s, u: (self.calls.append(u), (False, ['not emptied: rytm is not on USB']))[1]
            self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        self.assertEqual(self.calls, ['rytm'])

    def test_a_claim_outside_the_claim_tool_keeps_the_checks(self):
        self.claim()                                   # elklock directly: this session can't know what was sent
        self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        self.assertEqual(self.calls, ['rytm'])

    def test_device_use_elklock_saw_keeps_the_checks(self):
        self.claim(via_tool=True)
        time.sleep(1.1)                                # `used` moves past `since`
        r = subprocess.run([sys.executable, daemon.ELKLOCK, 'run', 'rytm', '--', sys.executable, '-c', 'pass'],
                           env=self.s.env(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        self.assertEqual(self.calls, ['rytm'])

    def test_a_new_claim_after_another_session_is_driven(self):
        self.claim(via_tool=True)
        self.s.claimed['rytm'] = 'an older claim'      # the claim now is not the one the tool took
        self.d.t_release(self.s, {'unit': 'rytm', 'note': 'x'})
        self.assertEqual(self.calls, ['rytm'])


class ReadSteps(Base):
    """The steps tool runs the read-only steps too, in the order given; every write stays refused."""

    def setUp(self):
        Base.setUp(self)
        self.order = []
        self.fail = None                      # a step group device_do fails
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        self.d.check_connected = lambda unit, target: None

        def device_do(s, unit, tgt, steps, timeout=180, need='steps'):
            self.order.append(steps)
            return steps != self.fail, 'done %s' % steps, 'folder'
        self.d.device_do = device_do
        self.d.t_data = lambda s, a: self.order.append('data %s %s' % (a['op'], a['path'])) or [
            'ok: 1 line(s) for %s:' % a['path'], '  ~T X  id 121']
        folder = os.path.join(tb.TMP, 'read-steps')
        os.makedirs(folder, exist_ok=True)
        os.environ['FAKE_MODS'] = os.path.join(folder, 'mods.json')
        os.environ['FAKE_TELOS'] = os.path.join(folder, 'telos.json')
        self.addCleanup(os.environ.pop, 'FAKE_TELOS', None)
        with open(os.environ['FAKE_MODS'], 'w') as fh:
            json.dump({}, fh)
        with open(os.environ['FAKE_TELOS'], 'w') as fh:
            json.dump(dict(protocol=2, entries={'~T a.elemod': {'on': 1, 'data': '00'}},
                           files={'.status': 'drive-loader 0.21\nboot: 1 mods\ndl256-001 loaded 0 0\n'}), fh)

    def steps(self, text, target='emulator', unit='rytm'):
        return self.d.t_steps(self.s, {'unit': unit, 'target': target, 'steps': text})

    def telos_calls(self):
        with open(os.environ['FAKE_TELOS']) as fh:
            return [c[0] for c in json.load(fh).get('calls', [])]

    def test_reads_run_in_order(self):
        out = self.steps('tap NO; version\ndata ls /projects\ntelos info protocol=2\ntelos list has="~T a.elemod"\n'
                         'expect-status "boot: 1 mods"\nexpect-mods 1 loaded dl256-001\nshot a.png')
        self.assertTrue(out[0].startswith('ok: 8 step(s), 6 read(s)'), out)
        self.assertEqual(self.order, ['tap NO; ping', 'data ls /projects', 'shot a.png'])
        self.assertEqual(set(self.telos_calls()), {'info', 'list', 'read'})

    def test_writes_stay_refused_and_send_nothing(self):
        for bad in ('telos put x.elemod', 'telos set "~T a.elemod" off', 'telos delete "~T a.elemod"',
                    'telos restart', 'telos format', 'telos store-send x', 'mods-put "~T B" a.elemod',
                    'mods-active none', 'mods-active restore', 'mods-remove "~T B"', 'mods-plant-armed',
                    'owner-mods put-back', 'data clear /projects/121', 'data put /projects/121 x.bin',
                    'data roundtrip /projects/121', 'data ls'):
            with self.assertRaisesRegex(daemon.Refused, 'is not allowed here', msg=bad):
                self.steps('telos info; tap NO; ' + bad)
        self.assertEqual((self.order, self.telos_calls()), ([], []))

    def test_a_failure_ends_the_call(self):
        out = self.steps('expect-status "no such line"\ntap YES')
        self.assertTrue(out[0].startswith('fail: expect-status'), out)
        self.assertEqual(self.order, [])
        self.fail = 'tap NO'
        out = self.steps('tap NO\ndata ls /projects')
        self.assertTrue(out[0].startswith('fail: a step before `data ls /projects` failed'), out)
        self.assertEqual(self.order, ['tap NO'])

    def test_the_unit_needs_the_claim(self):
        with self.assertRaisesRegex(daemon.Refused, 'claim rytm first'):
            self.steps('telos info', target='hardware')
        self.assertEqual(self.telos_calls(), [])

    def test_no_loader_on_the_digitone(self):
        with self.assertRaisesRegex(daemon.Refused, 'run on the Rytm and the A4'):
            self.steps('telos list', unit='digitone')


class ClearSlots(Base):
    """clear_slots: a go item that copies the test slots to the run folder and empties them."""

    def setUp(self):
        Base.setUp(self)
        self.calls, self.result = [], (True, ['test slots 121-128 empty (data ls)'])
        saved = daemon.UNITS['rytm'].get('clear_at_release')
        daemon.UNITS['rytm']['clear_at_release'] = list(range(121, 129))
        self.addCleanup(lambda: daemon.UNITS['rytm'].__setitem__('clear_at_release', saved or []))
        self.d.check_connected = lambda unit, target: None

        def empty(s, u, when='release'):
            self.calls.append((u, when))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        self.d.empty_test_slots = empty

    def go(self, *units):
        items, text = self.d.go_request(self.s, {'clear_slots': list(units), 'recall_restores': [
            {'unit': 'rytm', 'take': 'before'}]})
        self.d.approvals['ap-clear'] = dict(session=self.s.sid, items=items, created=time.time(),
                                            expires=time.time() + 600)
        return text

    def clear(self):
        return self.d.t_clear_slots(self.s, {'unit': 'rytm', 'approval': 'ap-clear'})

    def test_the_go_text_lists_it(self):
        text = self.go('rytm')
        self.assertRegex(text, 'CLEAR TEST SLOTS on rytm, once between the plans: project slots 121-128, whatever '
                               'they hold, copied to the run folder and erased')
        self.assertIn('2 times between the plans', self.go('rytm', 'rytm'))
        with self.assertRaisesRegex(daemon.Refused, 'unknown unit'):
            self.go('piano')
        daemon.UNITS['rytm']['clear_at_release'] = []
        with self.assertRaisesRegex(daemon.Refused, 'no clear_at_release slots'):
            self.go('rytm')

    def test_both_go_tools_take_it(self):
        schema = {n: sc for n, _, sc in daemon.TOOLS}
        for name in ('approval_text', 'approve_plan'):
            self.assertIn('clear_slots', schema[name]['properties'])

    def test_needs_the_claim_and_an_item(self):
        self.go('rytm')
        with self.assertRaisesRegex(daemon.Refused, 'claim rytm first'):
            self.clear()
        self.claim()
        with self.assertRaises(daemon.Refused):
            self.d.t_clear_slots(self.s, {'unit': 'rytm'})
        self.assertEqual(self.calls, [])
        out = self.clear()
        self.assertTrue(out[0].startswith('ok: rytm test slots copied to the run folder and emptied'), out)
        self.assertEqual(self.calls, [('rytm', 'between-plans')])
        with self.assertRaises(daemon.Refused):        # one item, one clear
            self.clear()
        self.assertEqual(len(self.calls), 1)

    def test_slots_left_full_is_a_failure(self):
        self.go('rytm')
        self.claim()
        self.result = (False, ['slot 122 still holds a project'])
        out = self.clear()
        self.assertTrue(out[0].startswith('fail: rytm test slots NOT empty'), out)

    def test_refused_before_anything_was_sent_gives_the_item_back(self):
        self.go('rytm')
        self.claim()
        self.result = daemon.Refused('the port is in use')
        with self.assertRaisesRegex(daemon.Refused, 'port is in use'):
            self.clear()
        self.result = (True, [])
        self.assertTrue(self.clear()[0].startswith('ok'))


class Cancel(Base):
    """cancel ends a hardware plan at a wait for the person, and only there."""

    RUNNER = ('import json, os, sys, time; f = os.environ["ANALOGRUN_LISTEN_FILE"]; '
              'json.dump(%r, open(f, "w")); '
              '[time.sleep(0.05) for _ in iter(lambda: os.path.exists(f), False)]; open(%r, "w").close()')

    def setUp(self):
        Base.setUp(self)
        self.claim()
        self.went_on = os.path.join(tb.TMP, 'went-on-%s' % self.id().rsplit('.', 1)[-1])

    def start(self, stages, kind='plan', wait=True):
        job = daemon.Job(self.s, kind, 'rytm', 'hardware', 'plan cancel')

        def done(job, rc, out):
            job.state, job.lines = ('pass' if rc == 0 else 'fail'), [out.strip()]
        stages = [st(job) if getattr(st, 'makes_stage', False) else st for st in stages]
        daemon.Daemon.start(self.d, job, stages, tb.TMP, done)
        self.addCleanup(self.stop, job)
        end = time.time() + 20
        while wait and time.time() < end and not (daemon.elklock.holder('rytm') or {}).get('listening'):
            time.sleep(0.05)
        return job

    def stop(self, job):
        if job.proc:
            daemon.kill_tree(job.proc)
        if os.path.exists(job.listen_file):
            os.remove(job.listen_file)
        end = time.time() + 10
        while not job.ended and time.time() < end:
            time.sleep(0.05)
        if (daemon.elklock.holder('rytm') or {}).get('listening'):      # the scratch lock, for the next test
            self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'cmsg_end'})

    def runner(self, flag):
        return [sys.executable, '-c', self.RUNNER % (flag, self.went_on)]

    def after(self):
        return [sys.executable, '-c', 'open(%r, "w").close()' % self.went_on]

    def assertCancelled(self, job, out):
        self.assertTrue(out[0].startswith('ok: %s cancelled at its wait' % job.id), out)
        self.assertEqual(job.state, 'cancelled')
        self.assertIsNone(job.failure)
        time.sleep(0.3)
        self.assertFalse(os.path.exists(self.went_on), 'a later step ran')
        self.assertTrue(daemon.elklock.mine(daemon.elklock.holder('rytm'), session=self.s.sid))

    def test_at_a_listen_step(self):
        job = self.start([self.runner({'what': 'the kick'}), self.after()])
        out = self.d.t_cancel(self.s, {'run_id': job.id, 'note': 'wrong kit'})
        self.assertCancelled(job, out)
        self.assertIn('wrong kit', job.lines[0])
        # the person may still be listening: nothing drives the unit until their word
        with self.assertRaisesRegex(daemon.Refused, 'listening'):
            self.d.check_hardware(self.s, ['rytm'])
        with self.assertRaisesRegex(daemon.Refused, 'already cancelled'):
            self.d.t_cancel(self.s, {'run_id': job.id})
        out = self.d.t_listen_done(self.s, {'unit': 'rytm', 'message_id': 'cmsg_9'})
        self.assertNotIn('the plan goes on', out[0])
        self.d.check_hardware(self.s, ['rytm'])
        self.assertFalse(os.path.exists(self.went_on))

    def test_with_the_persons_message_the_unit_is_free_at_once(self):
        job = self.start([self.runner({'what': 'the kick'}), self.after()])
        with self.assertRaisesRegex(daemon.Refused, 'id or link'):
            self.d.t_cancel(self.s, {'run_id': job.id, 'message_id': 'yes'})
        self.assertEqual(job.state, 'running')
        self.assertCancelled(job, self.d.t_cancel(self.s, {'run_id': job.id, 'message_id': 'cmsg_9'}))
        self.d.check_hardware(self.s, ['rytm'])

    def by_hand(self, make):
        def st(job):
            return make(job)
        st.makes_stage = True
        return st

    def test_at_a_power_cycle_and_a_replug(self):
        for make in (lambda job: self.d.power_cycle_stage(self.s, 'rytm', job, 'hardware', 1, 1),
                     lambda job: self.d.replug_stage(self.s, 'rytm', job, 'hardware', 1, 1)):
            job = self.start([self.by_hand(make), self.after()])
            self.assertFalse(job.stall_wait)
            self.assertCancelled(job, self.d.t_cancel(self.s, {'run_id': job.id, 'message_id': 'cmsg_9'}))

    def test_never_at_a_stalled_flashs_power_cycle(self):
        # testplan's stall branch writes the flag itself, without elkbench's own mark
        job = self.start([self.runner({'what': 'read the screen', 'power_cycle': True})])
        with self.assertRaisesRegex(daemon.Refused, 'stalled flash'):
            self.d.t_cancel(self.s, {'run_id': job.id})
        self.assertEqual(job.state, 'running')
        self.assertTrue(os.path.exists(job.listen_file))

    def test_never_while_it_sends(self):
        busy = [sys.executable, '-c', 'import time; time.sleep(3)']
        job = self.start([busy], wait=False)           # a step, or the plan's flash
        with self.assertRaisesRegex(daemon.Refused, 'not waiting at'):
            self.d.t_cancel(self.s, {'run_id': job.id})
        flash = self.start([busy], kind='flash', wait=False)
        with self.assertRaisesRegex(daemon.Refused, 'cancel ends a hardware plan'):
            self.d.t_cancel(self.s, {'run_id': flash.id})
        self.assertIsNone(job.cancelled)

    def test_only_its_own_session(self):
        job = self.start([self.runner({'what': 'the kick'})])
        other = daemon.Session('another', os.getpid(), tb.TMP)
        with self.assertRaisesRegex(daemon.Refused, 'no run'):
            self.d.t_cancel(other, {'run_id': job.id})


if __name__ == '__main__':
    unittest.main(verbosity=2)
