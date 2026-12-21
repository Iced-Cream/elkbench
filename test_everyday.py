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


if __name__ == '__main__':
    unittest.main(verbosity=2)
