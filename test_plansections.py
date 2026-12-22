# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline tests of the optional plan sections (plansections.py and what the daemon does with them). No unit
and no emulator. analoghealth's own tests hold the runner's side (test_runsections.py).

    python -m unittest test_plansections
"""
import json
import os
import subprocess
import sys
import time
import unittest

import plancheck
import test_elkbench as tb
import test_handover as th
import test_secondtry as ts
from test_failure_wiring import Base, wait_end
from test_plancheck import GOOD, parse

daemon = tb.daemon
Refused = daemon.Refused
swap = ts.swap
needs_sections = unittest.skipUnless(
    tb.ANALOGHEALTH and os.path.isfile(os.path.join(tb.ANALOGHEALTH, 'tools', 'runsections.py')),
    'no analoghealth checkout with tools/runsections.py (ELKBENCH_TEST_ANALOGHEALTH)')

IND = '[independent look]\nsay proves works: the page draws\nexpect-screen page 1\ntap UP\nexpect-screen page2 1\n'
NEXT = '[after]\nsay proves works: it reads back\nexpect-screen home 1\ntap DOWN\nexpect-screen down 1\n'
ALW = '[always record off]\nsay cleans: RECORD\nexpect-screen rec-on 1\ntap RECORD\nexpect-screen rec-off 1\n'
REC = '[recover popup]\ntap NO\n'


def errors(text, unit='rytm', **kw):
    return plancheck.check(parse(GOOD + text), unit=unit, **kw)['errors']


class Checker(unittest.TestCase):
    def ok(self, text, **kw):
        base = errors('', **kw)
        self.assertEqual([e for e in errors(text, **kw) if e not in base], [])

    def no(self, why, text, **kw):
        self.assertRegex('\n'.join(errors(text, **kw)), why)

    def test_a_good_plan(self):
        self.ok(IND + NEXT + ALW + REC)
        self.ok(IND + NEXT + ALW + REC, unit='a4')

    def test_no_section_no_word(self):
        self.assertEqual(plancheck.plansections.check(parse(GOOD), 'digitone'), ([], []))
        self.assertEqual(plancheck.plansections.go_lines(parse(GOOD)), [])

    def test_other_units_and_order(self):
        self.no('Rytm and A4 only', IND + NEXT, unit='digitone')
        self.no('comes after \\[always', ALW + NEXT)
        self.no('needs a name', '[always]\ntap NO\n')
        self.no('no gate would have shown', ALW.replace('off]', 'off (hardware)]', 1))
        self.ok(NEXT + ALW + '[on fail]\nshot a.png\n')

    def test_independent_changes_nothing(self):
        for step in ('save-project 121 "~T A" GLOBAL,YES', 'save-kit 1 "~T A"', 'flash x.syx', 'cc 1 10 5', 'turn A 5',
                     'mods-put a.elemod', 'power-cycle', 'listen A TONE', 'telos-read-loop x 2'):
            self.no('writes, flashes, loads and sets up nothing', IND + step + '\n' + NEXT)
        for key in ('tap YES', 'keys UP,GLOBAL', 'tap RECORD'):
            self.no('presses (YES|GLOBAL|RECORD)', IND + key + '\n' + NEXT)
        self.no('proves setup', IND.replace('proves works', 'proves setup') + NEXT)
        self.no('cannot be independent', '[independent x]\nexpect-screen proceed-with-load 1\n' + NEXT)
        self.assertRegex('\n'.join(plancheck.check(parse(GOOD + IND + NEXT), unit='rytm')['flags']), 'not checked')

    def test_the_next_section_starts_with_a_check(self):
        self.no('\\[after\\] follows \\[independent look\\]', IND + '[after]\ntap UP\nexpect-screen home 1\n')
        self.no('without else-tap', IND + '[after]\nexpect-screen home 1 else-tap=NO\n')
        # the emulator skips a (hardware) section: the one after it is next there
        self.no('\\[later\\] follows', IND + '[a (hardware)]\nexpect-screen home 1\n[later]\ntap UP\n')

    def test_always(self):
        self.no('does not start with a screen check', ALW.replace('expect-screen rec-on 1\n', ''))
        self.no('does not say what it cleans', ALW.replace('say cleans: RECORD\n', ''))
        for step in ('save-kit 1 "~T A"', 'flash x.syx', 'listen A TONE', 'mods-put a.elemod', 'power-cycle'):
            self.no('an always section has no flash', ALW + step + '\n')
        self.no('no SETTINGS change', ALW + 'tap GLOBAL\n')
        self.no('mods-active restore', ALW + 'mods-active a.elemod\n')
        self.no('only takes away', ALW + 'telos put a b\n')
        self.no('goes on after mods-remove with no screen check', ALW + 'mods-remove "~T a.elemod"\ntap UP\n')
        self.no('say contrast', ALW + 'say contrast: x\n')
        flags = plancheck.check(parse(GOOD + ALW + 'tap UP\n'), unit='rytm')['flags']
        self.assertRegex('\n'.join(flags), 'no check that it worked')

    def test_recover_keeps_to_a_handovers_limits(self):
        for bad in ('expect-screen a 1', 'mods-remove "~T a.elemod"', 'wait 100', 'flash x.syx', '\n'.join(['tap NO'] * 13)):
            self.no('a handover could not send it', '[recover x]\n%s\n' % bad)

    def test_recover_is_no_part_of_the_flow(self):
        # a power cycle's readback, a boot state and so on follow the run, which never gets here
        with_it, without = errors(REC), errors('')
        self.assertEqual(with_it, without)


HEAD = 'name = sections\nunit = rytm\nrefs = refs/menus\n%s\n[start]\nsay proves setup: home\nexpect-screen home 1\n' \
       '[look]\nsay proves works: it draws\nexpect-screen home 1\ntap UP\nexpect-screen home 1\n'
TAIL = '[always record off]\nsay cleans: RECORD\nexpect-screen home 1\ntap RECORD\nexpect-screen home 1\n' \
       '[recover popup]\ntap NO\n'


@needs_sections
class Plan(Base):
    def setUp(self):
        super().setUp()
        self.plan = self.write()

    def write(self, fmt='format = 2', tail=TAIL):
        p = os.path.join(tb.PLANS, 'sec-%d.txt' % time.time_ns())
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write(HEAD % fmt + tail)
        self.addCleanup(os.remove, p)
        return p

    def job(self, target='emulator'):
        j = daemon.Job(self.s, 'plan', 'rytm', target, 'x')
        j.plan_info = self.d.plan_info(self.plan)
        self.d.jobs[j.id] = j
        return j


class Daemon(Plan):
    def test_the_format(self):
        with self.assertRaisesRegex(Refused, 'format = 2'):
            self.d.plan_info(self.write(''))
        self.d.plan_info(self.write('', ''))             # no such section: no format needed
        swap(self, daemon.load_testplan() if hasattr(daemon, 'load_testplan') else sys.modules['testplan'],
             'PLAN_SECTIONS', None)
        with self.assertRaisesRegex(Refused, 'runsections'):
            self.d.plan_info(self.plan)

    def test_none_in_a_kept_setup(self):
        with self.assertRaisesRegex(Refused, 'builds no state'):
            self.d.plan_info(self.write('format = 2\nsnapshot-after = independent a',
                                        '[independent a]\nexpect-screen home 1\n[b]\nexpect-screen home 1\n'))

    def test_off_on_units(self):
        info = self.d.plan_info(self.plan)
        self.assertFalse(daemon.load_config(os.devnull).get('plan_sections_on_units'))
        swap(self, daemon, 'PLAN_SECTIONS_ON_UNITS', False)
        self.assertIn('switched off on units', daemon.sections_refusal(info))
        self.d.plan_pass = lambda i: {'run_dir': None, 'time': 0}
        with self.assertRaisesRegex(Refused, 'switched off on units'):
            self.d.go_request(self.s, {'plans': [self.plan], 'purpose': 'p'})
        self.assertIn('switched off on units', '\n'.join(self.d.t_check_plan(self.s, {'plans': [self.plan]})))
        self.assertIsNone(daemon.sections_refusal(self.d.plan_info(self.write('', ''))))

    def test_the_go_names_them(self):
        swap(self, daemon, 'PLAN_SECTIONS_ON_UNITS', True)
        self.d.plan_pass = lambda i: {'run_dir': None, 'time': 0}
        body = self.d.go_request(self.s, {'plans': [self.plan], 'purpose': 'p'})[1]
        for part in ('ALWAYS [always record off]', 'tap RECORD. Cleans: RECORD', 'RECOVER [recover popup]', 'tap NO',
                     'this go allows none', 'NEVER RUN IN THE EMULATOR'):
            self.assertIn(part, body)
        j = self.job()
        self.d.note_recover(j, 'recover popup')
        self.addCleanup(os.remove, self.d.recover_runs())
        body = self.d.go_request(self.s, {'plans': [self.plan], 'purpose': 'p'})[1]
        self.assertIn('Ran in the emulator: ' + j.id, body)

    # --- a plan in parts --------------------------------------------------------------------

    def run_stages(self, stages, job=None):
        job, got = job or self.job(), []
        self.d.start(job, stages, tb.TMP, lambda j, rc, out: (got.append((rc, out)), setattr(j, 'state', 'fail')))
        wait_end(job)
        return got[0]

    @staticmethod
    def says(rc, text, always=False, ran=None):
        def stage(had, out):
            if ran is not None:
                ran.append(had)
            return rc, text
        stage.always = always
        return stage

    def test_cleanup_runs_after_a_failed_part(self):
        ran, late = [], []
        rc, _ = self.run_stages([self.says(1, 'no\n'), self.says(0, '', ran=ran), self.says(0, 'c\n', True, late)])
        self.assertEqual((rc, ran, late), (1, [], [1]))
        rc, _ = self.run_stages([self.says(0, 'ok\n'), self.says(1, 'c\n', True)])
        self.assertEqual(rc, 1)                          # a failed cleanup makes the run fail

    def test_no_cleanup_after_a_cancel(self):
        job, late = self.job(), []

        def cancel(rc, out):
            job.cancelled = True
            return 1, ''
        self.run_stages([cancel, self.says(0, '', True, late)], job)
        self.assertEqual(late, [])

    def test_the_run_goes_on_after_an_independent_failure(self):
        went, ran = 'independent [independent a] failed, the run went on: x\n', []
        rc, _ = self.run_stages([self.says(21, went), self.says(0, '', ran=ran)])
        self.assertEqual((rc, ran), (21, [0]))           # and is still no pass
        ran.clear()
        rc, _ = self.run_stages([self.says(21, 'another 21\n'), self.says(0, '', ran=ran)])
        self.assertEqual((rc, ran), (21, []))

    def stage(self, lines, answers, before=(1, ''), target='emulator'):
        """An always section's stage with a stand-in runner and mods step -> (rc, said, sent, envs, job)."""
        job, sent, envs = self.job(target), [], []

        def held(j, cmd, cwd, env):
            sent.append('runner')
            envs.append((cmd, env, tb.read(cmd[-1])))
            return answers.pop(0)
        swap(self, daemon, 'run_held', held)
        self.d.emu_port = lambda s, u: 'tcp:127.0.0.1:1'
        self.d.mods_stage = lambda s, u, t, step, here: lambda rc, out: (sent.append(step), answers.pop(0))[1]
        st = self.d.always_stage(self.s, job.plan_info, job, target, 'always x', lines, tb.TMP)
        self.assertTrue(st.always)
        rc, said = st(*before)
        return rc, said, sent, envs, job

    MODS = ['say cleans: the file', 'expect-screen home 1', 'mods-remove "~T a.elemod"', 'expect-screen home 1']

    def test_pieces(self):
        rc, _, sent, envs, _ = self.stage(self.MODS, [(0, ''), (0, ''), (0, '')])
        self.assertEqual((rc, sent), (0, ['runner', self.MODS[2], 'runner']))
        for cmd, env, twin in envs:
            self.assertTrue(json.loads(env['ANALOGRUN_AFTER'])['failed'])
            self.assertNotIn(daemon.handover.ENV, env)
            self.assertIn('say cleans: the file', twin)

    def test_a_skipped_start_sends_nothing_more(self):
        rc, _, sent, _, job = self.stage(self.MODS, [(0, 'cleanup [always x] skipped: not the screen\n')])
        self.assertEqual((rc, sent, job.cleanup), (1, ['runner'], []))

    def test_stopped_halfway_is_a_failed_cleanup(self):
        rc, said, sent, _, job = self.stage(self.MODS, [(0, ''), (1, 'fail mods-remove: no answer\n')])
        self.assertEqual((rc, len(sent)), (1, 2))
        self.assertEqual(job.cleanup[0]['result'], 'failed')
        self.assertIn('may be left as it was: the file', said)

    def test_what_went_before(self):
        def told(*summs, rc=1, more=''):
            out = ''
            for n, x in enumerate(summs):
                d = os.path.join(tb.TMP, 'went-%d-%d' % (time.time_ns(), n))
                daemon.write_json(os.path.join(d, 'summary.json'), x)
                out += 'p on the emulator: FAIL (1 steps, 1 s) - %s\n' % d
            return self.d.went_before(rc, out + more)
        ok, skip = {'steps': [{'step': 'a', 'result': 'ok'}]}, {'steps': [{'step': 'a', 'result': 'skip'}]}
        self.assertTrue(told(ok, skip)['sent'])          # a part with no such section does not say so itself
        self.assertFalse(told(skip)['sent'])
        self.assertFalse(told(dict(ok, sent=False))['sent'])
        self.assertTrue(told(skip, more='ok mods-remove x\n')['sent'])
        self.assertEqual(told(dict(ok, stop={'type': 'flash', 'actor': 'owner'}))['type'], 'flash')
        self.assertFalse(told(ok, rc=0)['failed'])

    def test_the_claim_check_on_a_unit(self):
        _, _, _, envs, _ = self.stage(self.MODS[:2], [(0, '')], target='hardware')
        cmd, env, _ = envs[0]
        self.assertIn(daemon.ELKLOCK, cmd)
        self.assertIn(daemon.ELKLOCK, json.loads(env['ANALOGRUN_CLAIM_CHECK']))
        _, _, _, envs, _ = self.stage(self.MODS[:2], [(0, '')])
        self.assertNotIn('ANALOGRUN_CLAIM_CHECK', envs[0][1])

    def test_the_parts_leave_them_out(self):
        info = self.d.plan_info(self.plan)
        stages = self.d.plan_stages(self.s, info, self.job(), 'emulator', info['steps'])
        self.assertEqual([getattr(x, 'always', False) for x in stages], [False, True])


@needs_sections
class Handover(th.Run):
    def setUp(self):
        super().setUp()
        self.plan = Plan.write(self)
        self.info = self.d.plan_info(self.plan)

    def test_the_verdict_tells_it(self):
        clean = {'section': 'always record off', 'result': 'skipped', 'why': 'not the screen', 'cleans': 'RECORD'}
        fail = {'type': 'screen differs', 'sent': 'yes', 'actor': 'thread'}
        self.stub_start()
        self.emu()
        self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'emulator'})
        job, _ = self.started[-1]
        d = self.folder({'pass': False, 'steps': [], 'failure': fail, 'cleanup': [clean], 'independent': [
            {'section': 'independent a', 'went_on': True}]})
        self.done(job, 1, 'sections on the emulator: FAIL (2 steps, 1 s) - %s\ncleanup [always record off] skipped: '
                          'not the screen\n' % d)
        said = '\n'.join(job.summary())
        self.assertEqual(job.state, 'fail')
        self.assertIn('cleanup [always record off] skipped', said)
        self.assertEqual(job.failure_ctx['record'], fail)
        self.assertEqual(job.cleanup, [])
        self.assertIsNone(self.d.plan_pass(self.info))


@needs_sections
class Hands(th.Hands):
    def setUp(self):
        super().setUp()
        self.job.plan_info = {'key': 'k' * 64, 'steps': [('a', ['tap YES']), ('recover popup', ['tap NO; wait 1', 'cc 1 10 5'])]}

    def test_a_recover_section_by_name(self):
        out = self.go(recover='popup')
        self.assertIn('3 step(s) sent from [recover popup]', out[0])
        self.assertEqual([x.get('recover') for x in self.kept()], ['recover popup'] * 3)
        self.assertIn('k' * 64 + '|recover popup', daemon.read_json(self.d.recover_runs(), {}))
        os.remove(self.d.recover_runs())
        self.no('no recover section', recover='other')
        self.no('give steps', steps='tap NO', recover='popup')

    def test_its_lines_are_no_free_steps(self):
        self.no('outside the go', 'cc 1 10 5')

    def test_a_failed_one_is_not_noted(self):
        self.fail = 'tap NO'
        self.assertIn('fail', self.go(recover='popup')[0])
        self.assertEqual(daemon.read_json(self.d.recover_runs(), {}), {})

    def test_it_needs_the_test_project(self):
        self.active = '(another project)'
        self.no('no proof that a test project', recover='popup')

    def test_the_result_names_it(self):
        summ = {'handovers': [dict(n=1, section='a', reason='x', action='retry', cause='c', ended='x',
                                   steps=[{'step': 'tap NO', 'ok': True, 'recover': 'recover popup'}])]}
        self.assertIn('tap NO (from [recover popup])', daemon.handover.story([summ]))


for cls, base in ((Handover, th.Run), (Hands, th.Hands)):      # their helpers, not their tests again
    for name in dir(base):
        if name.startswith('test'):
            setattr(cls, name, None)
del base, cls


@needs_sections
class SecondTry(ts.Go):
    def after(self, cleanup):
        self.gate()
        self.outcomes(ts.FAIL, ts.PASS)
        token, _ = self.ask()
        self.claim()
        real = self.d.note_first_fail

        def first(job):
            job.cleanup = cleanup
            real(job)
        self.d.note_first_fail = first
        self.assertEqual(self.run_plan(token).state, 'fail')
        return token

    def test_a_failed_cleanup_blocks_it(self):
        token = self.after([{'section': 'always x', 'result': 'failed', 'why': 'boom', 'cleans': 'RECORD'}])
        self.no('a cleanup of the first try failed', token)

    def test_a_clean_one_does_not(self):
        token = self.after([])
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')


if __name__ == '__main__':
    unittest.main()
