"""Offline tests: elkbench types every failed plan, flash and steps call (failtypes), shows the type
as one line in the result, keeps it in the job record and the call log, and a failed flash leaves the
same OS record from a plan and from the flash tool. No unit and no emulator: commands are stood in
for, and the scratch lock of test_elkbench is used.

    python -m unittest test_failure_wiring
"""
import json
import os
import subprocess
import sys
import time
import unittest

import test_elkbench as tb      # its fixtures, scratch config and scratch lock; none of its tests run here

daemon = tb.daemon


def wait_end(job, most=20):
    t = time.time() + most
    while job.ended is None and time.time() < t:
        time.sleep(0.05)
    return job


def last_call(**match):
    with open(os.path.join(daemon.STATE, 'calls.jsonl'), encoding='utf-8') as fh:
        recs = [json.loads(l) for l in fh if l.strip()]
    return [r for r in recs if all(r.get(k) == v for k, v in match.items())][-1]


class Lines(unittest.TestCase):
    def test_one_line(self):
        rec = {'type': 'flash', 'flash_outcome': 'sent, restart not confirmed', 'sent': 'yes', 'actor': 'elkbench'}
        self.assertEqual(daemon.failure_line(rec),
                         'failure: flash (sent, restart not confirmed); sent: yes; first to act: elkbench')
        rec = {'type': 'screen differs', 'flash_outcome': None, 'sent': 'not known', 'actor': 'thread'}
        self.assertEqual(daemon.failure_line(rec), 'failure: screen differs; sent: not known; first to act: thread')

    def test_typing_error_is_a_record_not_a_raise(self):
        real = daemon.failtypes.classify
        daemon.failtypes.classify = lambda *a, **k: 1 / 0
        try:
            rec, line = daemon.failure_of('first failure, a: AssertionError: screen differs from x.bin')
        finally:
            daemon.failtypes.classify = real
        self.assertEqual(rec, {'error': 'ZeroDivisionError: division by zero'})
        self.assertEqual(line, 'failure: not typed (ZeroDivisionError: division by zero)')

    def test_daemon_error_is_read(self):
        # a run that ended on the daemon's own error: the job log alone holds no failure line
        rec, _ = daemon.failure_of('$ cmd\nok 1 step\n',
                                   error="TimeoutExpired: Command '['x', 'ls']' timed out after 60 seconds")
        self.assertEqual((rec['type'], rec['actor']), (daemon.failtypes.SILENT, 'elkbench'))


class Base(unittest.TestCase):
    def setUp(self):
        tb.forget_passes()
        os.makedirs(daemon.STATE, exist_ok=True)
        self.d = daemon.Daemon()
        self.d.approvals.clear()
        self.d.save_approvals()
        self.s = daemon.Session('test-session-fw', os.getpid(), tb.TMP)
        self.saved = dict(daemon.UNITS['rytm'])
        daemon.UNITS['rytm']['evidence'] = os.path.join(tb.TMP, 'ARMKII-fw', 'runs')

    def tearDown(self):
        daemon.UNITS['rytm'].update(self.saved)
        subprocess.run([sys.executable, daemon.ELKLOCK, 'release', 'rytm', '--no-snapshot'],
                       env=self.s.env(), capture_output=True)

    def stub_start(self):
        self.started = []
        self.d.start = lambda job, cmd, cwd, done, port=None: (self.started.append((job, cmd)),
                                                               setattr(self, 'done', done),
                                                               port and port.release(), ['running'])[3]

    def claim(self):
        r = subprocess.run([sys.executable, daemon.ELKLOCK, 'claim', 'rytm', '--for', 'failure wiring test'],
                           env=self.s.env(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class Settle(Base):
    """The real start(): a stand-in command prints a failure, the job is typed where it is settled."""

    def run_job(self, printed, ctx, done=None):
        job = daemon.Job(self.s, 'plan', 'rytm', 'emulator', 'plan fw')
        job.failure_ctx = ctx
        cmd = [sys.executable, '-c', 'import sys; sys.stdout.write(%r); sys.exit(1)' % printed]
        self.d.start(job, cmd, tb.TMP, done or (lambda job, rc, out: setattr(job, 'state', 'fail')))
        return wait_end(job)

    def test_a_failed_plan_is_typed_shown_and_saved(self):
        job = self.run_job('fw on the emulator: FAIL (2 steps, 1 s) - x\n'
                           'first failure, check: AssertionError: screen differs from a.bin (12 pixels)\n',
                           {'kind': None, 'expected_os': None, 'flash_log': None})
        self.assertEqual(job.state, 'fail')
        self.assertEqual(job.failure['type'], 'screen differs')
        self.assertEqual(job.failure['section'], 'check')
        self.assertEqual(job.summary()[1], 'failure: screen differs; sent: not known; first to act: thread')
        self.assertEqual(last_call(job=job.id, end='fail')['failure']['type'], 'screen differs')
        self.d.save_jobs()
        kept = tb.read(os.path.join(daemon.STATE, 'jobs', job.id + '.json'))
        self.assertEqual(json.loads(kept)['failure']['type'], 'screen differs')
        self.assertIn('failure: screen differs', json.loads(kept)['summary'][1])

    def test_a_typing_error_never_changes_the_result(self):
        real = daemon.failtypes.classify
        daemon.failtypes.classify = lambda *a, **k: 1 / 0
        try:
            job = self.run_job('first failure, check: AssertionError: screen differs from a.bin\n',
                               {'kind': None}, done=lambda job, rc, out: (setattr(job, 'state', 'fail'),
                                                                          setattr(job, 'lines', ['kept'])))
        finally:
            daemon.failtypes.classify = real
        self.assertEqual(job.state, 'fail')
        self.assertEqual(job.lines, ['kept'])
        self.assertEqual(job.summary()[1], 'failure: not typed (ZeroDivisionError: division by zero)')

    def test_an_error_in_done_is_typed_with_it(self):
        def done(job, rc, out):
            raise subprocess.TimeoutExpired(['x', 'ls'], 60)
        job = self.run_job('ok 1 step\n', {'kind': None}, done)
        self.assertEqual(job.state, 'fail')
        self.assertEqual(job.failure['type'], daemon.failtypes.SILENT)

    def test_jobs_without_a_context_are_not_typed(self):
        job = self.run_job('first failure, check: AssertionError: screen differs from a.bin\n', None)
        self.assertEqual(job.state, 'fail')
        self.assertIsNone(job.failure)
        self.assertNotIn('failure', last_call(job=job.id, end='fail'))

    def test_a_passing_job_is_not_typed(self):
        job = self.run_job('fine\n', {'kind': None}, done=lambda job, rc, out: setattr(job, 'state', 'pass'))
        self.assertEqual(job.state, 'pass')
        self.assertIsNone(job.failure)


class Flash(Base):
    def test_flash_tool_reads_this_flash_part_of_the_shared_log(self):
        self.stub_start()
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        flog = os.path.join(self.s.folder('rytm'), 'elkflash.log')
        with open(flog, 'w', encoding='utf-8') as fh:   # an earlier flash that came back: not this one's
            fh.write('Committed: earlier\nback after 20 s: Analog Rytm MKII, OS 1.74\n')
        self.d.t_flash(self.s, {'unit': 'rytm', 'image': self.saved['stock'][0], 'target': 'emulator'})
        job, cmd = self.started[-1]
        self.assertEqual(job.failure_ctx['kind'], 'flash')
        with open(flog, 'a', encoding='utf-8') as fh:
            fh.write('sent 1048576 bytes in 35 chunks, 40.0 s\nCommitted: the device restarts by itself.\n')
        out = 'failed (exit 4): Close Transfer and anything else that holds the port\n'
        os.makedirs(os.path.dirname(job.log), exist_ok=True)
        with open(job.log, 'w', encoding='utf-8') as fh:
            fh.write('$ %s\n%s' % (subprocess.list2cmdline(cmd), out))
        self.done(job, 4, out)
        job.state = 'fail'
        self.d.sort_failure(job)
        self.assertEqual((job.failure['type'], job.failure['flash_outcome'], job.failure['sent']),
                         ('flash', 'sent, restart not confirmed', 'yes'))
        self.assertEqual(job.summary()[1], 'failure: flash (sent, restart not confirmed); sent: yes; '
                                           'first to act: elkbench')

    def test_flash_tool_os_check_failure_is_typed(self):
        """elkflash passed, but the daemon's OS check failed the flash: the job log shows only success lines
        (--screenshot makes the last one the screenshot's), so the check's own line types it (seen in the
        emulator, 2026-12-22)."""
        self.stub_start()
        self.d.emu_ready = lambda s, unit, build, snap=None: ('tcp:127.0.0.1:7399', [])
        proc = type('P', (), {'poll': lambda self: None, 'pid': 99})()
        self.d.emulators[(self.s.sid, 'rytm')] = dict(proc=proc, session=self.s.sid, build='x',
                                                      address='tcp:127.0.0.1:7399')
        img = os.path.join(tb.TMP, 'os', 'fw-OS1.99.syx')
        with open(self.saved['stock'][0], 'rb') as a, open(img, 'wb') as b:
            b.write(a.read())
        self.d.t_flash(self.s, {'unit': 'rytm', 'image': img, 'target': 'emulator'})
        job, cmd = self.started[-1]
        flog = os.path.join(self.s.folder('rytm'), 'elkflash.log')
        with open(flog, 'a', encoding='utf-8') as fh:
            fh.write('sent 1048576 bytes in 35 chunks, 2.8 s\nCommitted: restarts by itself.\n'
                     'back after 23 s: Analog Rytm, OS 1.74\n')
        out = 'ok: last screen the device sent: after-flash.png\n'
        os.makedirs(os.path.dirname(job.log), exist_ok=True)
        with open(job.log, 'w', encoding='utf-8') as fh:
            fh.write('$ %s\n%s' % (subprocess.list2cmdline(cmd), out))
        self.done(job, 0, out)
        self.assertEqual(job.state, 'fail')
        self.d.sort_failure(job)
        self.assertEqual((job.failure['type'], job.failure['flash_outcome'], job.failure['actor']),
                         ('flash', 'other OS than expected', 'owner'))

    def hardware_plan_flash(self, summary, flash_log=None, before=False):
        """A hardware run of the flash plan whose run folder says `summary` -> the session's OS record.
        before: the session left the plan's own OS (`os =`) on the unit first."""
        self.stub_start()
        plan = os.path.join(tb.PLANS, 'stock-restore.txt')
        info = self.d.plan_info(plan)
        if before:
            self.s.os_left['rytm'] = ('test-build.syx', False, info['os_sha'])
        run = os.path.join(tb.TMP, 'emu-run-fw-' + info['key'][:6])
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, 'summary.json'), 'w') as fh:
            json.dump({'emulator': True, 'pass': True, 'flash_sha256': info['flash_sha']}, fh)
        self.d.record_pass(info['key'], {'run_dir': run})
        self.claim()
        self.d.check_connected = lambda unit, target: None
        self.d.use_approval = lambda *a, **k: None
        self.d.t_run_plan(self.s, {'plan': plan, 'target': 'hardware', 'approval': 'ap-x'})
        job, _ = self.started[-1]
        hw = os.path.join(tb.TMP, 'hw-run-fw-%d' % len(os.listdir(tb.TMP)))
        os.makedirs(hw)
        with open(os.path.join(hw, 'summary.json'), 'w') as fh:
            json.dump(summary, fh)
        if flash_log is not None:
            with open(os.path.join(hw, 'elkflash.log'), 'w', encoding='utf-8') as fh:
                fh.write(flash_log)
        first = next((st for st in summary['steps'] if st['result'] == 'FAIL'), None)
        out = 'stock restore on rytm: %s (1 steps, 9 s) - %s\n' % ('PASS' if summary['pass'] else 'FAIL', hw)
        if first:
            out += 'first failure, %s: %s\n' % (first['step'], first['detail'])
        os.makedirs(os.path.dirname(job.log), exist_ok=True)
        with open(job.log, 'w', encoding='utf-8') as fh:
            fh.write('$ elklock run rytm -- analogrun run plan\n' + out)
        self.done(job, 0 if summary['pass'] else 1, out)
        self.d.sort_failure(job)
        return job, self.s.os_left.get('rytm')

    def test_failed_plan_flash_books_the_os_as_the_flash_tool_does(self):
        img = os.path.join(tb.TMP, 'os', 'stock.syx')
        job, left = self.hardware_plan_flash(
            {'pass': False, 'flash_sha256': None, 'flash_ran': True,
             'steps': [{'step': 'flash', 'result': 'FAIL', 'detail': 'flash failed: failed (exit 4): stuck'}]},
            flash_log='12 / 100 %\n-> seq 5 cmd 0x51 chunk\n')
        self.assertEqual(left, ('unknown after a failed flash of stock.syx', False))
        # the flash tool's own route books the same
        other = daemon.Session('test-session-fw2', os.getpid(), tb.TMP)
        self.d.book_flash_os(other, 'rytm', img, daemon.sha256(img), 'failed')
        self.assertEqual(other.os_left['rytm'], left)
        # typed with the flasher's log from the run folder
        self.assertEqual((job.failure['type'], job.failure['flash_outcome']), ('flash', 'nothing committed'))
        # the plan's expected OS: flash-os when it gives one, else the image's own (as testplan does)
        self.assertEqual(job.failure_ctx['expected_os'], daemon.flash_expected_os(img))

    def test_a_flash_that_never_started_leaves_the_record(self):
        _, left = self.hardware_plan_flash(
            {'pass': False, 'flash_sha256': None,
             'steps': [{'step': 'flash', 'result': 'FAIL',
                        'detail': 'emulator-run has no summary.json: missing'}]}, before=True)
        self.assertEqual(left[0], 'test-build.syx')

    def test_a_passing_plan_flash_books_the_flashed_os(self):
        img = os.path.join(tb.TMP, 'os', 'stock.syx')
        d = daemon.sha256(img)
        job, left = self.hardware_plan_flash(
            {'pass': True, 'flash_sha256': d, 'flash_ran': True,
             'steps': [{'step': 'flash', 'result': 'ok', 'detail': 'back after 30 s'},
                       {'step': 'home screen', 'result': 'ok', 'detail': ''}]})
        self.assertEqual(left, ('stock.syx', True, d))
        self.assertEqual(job.state, 'pass')

    def test_a_stalled_plan_flash_books_as_the_flash_tool_does(self):
        img = os.path.join(tb.TMP, 'os', 'stock.syx')
        _, left = self.hardware_plan_flash(
            {'pass': False, 'flash_sha256': daemon.sha256(img), 'flash_ran': True,
             'stall': {'flash': 'x', 'cycled': False},
             'steps': [{'step': 'flash', 'result': 'FAIL', 'detail': 'stalled on its restart, new OS written: x'}]})
        other = daemon.Session('test-session-fw3', os.getpid(), tb.TMP)
        self.d.book_flash_os(other, 'rytm', img, daemon.sha256(img), 'stalled')
        self.assertEqual(left, other.os_left['rytm'])
        self.assertIn('STALLED', left[0])


class FakeSubprocess:
    """daemon.subprocess with run stood in for (device_do's analogrun call)."""

    def __init__(self, run):
        self.run = run

    def __getattr__(self, name):
        return getattr(subprocess, name)


class Steps(Base):
    def call_steps(self, run):
        self.d.emu_port = lambda s, unit: 'tcp:127.0.0.1:1'
        real = daemon.subprocess
        daemon.subprocess = FakeSubprocess(run)
        daemon.CALL.failure = None
        try:
            return self.d.t_steps(self.s, {'unit': 'rytm', 'target': 'emulator', 'steps': 'tap YES; tap NO'})
        finally:
            daemon.subprocess = real

    @tb.needs_runner
    def test_failed_steps_are_typed_from_their_part_of_the_log(self):
        log = os.path.join(self.s.folder('rytm'), 'steps.log')
        with open(log, 'a', encoding='utf-8') as fh:        # an earlier call's failure: not this one's
            fh.write('AssertionError: screen differs from old.bin\n')

        def run(cmd, **kw):
            with open(log, 'a', encoding='utf-8') as fh:
                fh.write('  tap YES\nRuntimeError: key action expired before the unit took it\n')
            return subprocess.CompletedProcess(cmd, 1, 'failed: RuntimeError: key action expired before '
                                                        'the unit took it\n', '')
        out = self.call_steps(run)
        self.assertEqual(out[0], 'fail: failed: RuntimeError: key action expired before the unit took it')
        self.assertEqual(out[1], 'failure: key not taken in time; sent: yes; first to act: thread')
        self.assertTrue(out[2].startswith('folder: '))
        self.assertEqual(daemon.CALL.failure['record']['type'], 'key not taken in time')

    @tb.needs_runner
    def test_steps_that_end_on_an_error_are_typed(self):
        def run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 180)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.call_steps(run)
        self.assertEqual(daemon.CALL.failure['record']['type'], daemon.failtypes.SILENT)

    @tb.needs_runner
    def test_passing_steps_are_as_before(self):
        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, 'ok\n', '')
        out = self.call_steps(run)
        self.assertEqual(out[0], 'ok: 2 step(s) done')
        self.assertEqual(len(out), 2)
        self.assertIsNone(daemon.CALL.failure)


class Code(unittest.TestCase):
    def test_failtypes_is_daemon_code(self):
        self.assertIn(os.path.abspath(daemon.failtypes.__file__), daemon.CODE)

    def test_testplan_finds_failtypes(self):
        env = daemon.Session('test-session-fw4', os.getpid(), tb.TMP).env()
        self.assertTrue(os.path.isfile(env['ELKBENCH_FAILTYPES']))

    @tb.needs_runner
    def test_testplan_types_with_the_real_failtypes(self):
        """analoghealth's testplan, run with a session's environment, writes this failtypes' record."""
        env = daemon.Session('test-session-fw5', os.getpid(), tb.TMP).env()
        script = ('import json, os, sys\nsys.path.insert(0, %r)\nimport testplan\n'
                  'p = os.path.join(%r, "fw-real.txt")\n'
                  'open(p, "w").write("name = fw\\nunit = rytm\\nemulator = yes\\n\\n[check]\\nsay hi\\n")\n'
                  'P = testplan.Plan(p, quiet=True)\nP.stdout = open(os.devnull, "w")\n'
                  'P.results = [("check", "FAIL", "AssertionError: screen differs from x.bin")]\n'
                  'P.finish(0, None)\n'
                  'print(json.dumps(json.load(open(os.path.join(P.run_dir, "summary.json")))["failure"]))\n'
                  % (os.path.join(tb.ANALOGHEALTH, 'tools'), tb.TMP))
        r = subprocess.run([sys.executable, '-c', script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((rec['type'], rec['section'], rec['actor']), ('screen differs', 'check', 'thread'))


if __name__ == '__main__':
    unittest.main()
