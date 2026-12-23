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

    def test_independent_neither_first_nor_during_an_upload(self):
        e = plancheck.check(parse(IND + NEXT), unit='rytm')['errors']
        self.assertRegex('\n'.join(e), 'start check cannot be independent')
        for start, end in (('drive-put a.wav /x', 'drive-put-wait'), ('telos-read-loop x 2', 'telos-read-loop-stop'),
                           ('runtime-start a.py', 'runtime-wait')):
            busy = NEXT + start + '\n' + IND + NEXT.replace('after', 'later')
            self.no('its failure would end that too', busy)
            self.assertNotIn('would end that too', '\n'.join(errors(busy.replace(IND, end + '\n' + IND))))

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
        self.no('a start run stops in a section of the plan itself', ALW + 'say contrast: x\n')
        flags = plancheck.check(parse(GOOD + ALW + 'tap UP\n'), unit='rytm')['flags']
        self.assertRegex('\n'.join(flags), 'no check that it worked')

    def test_recover_keeps_to_a_handovers_limits(self):
        for bad in ('expect-screen a 1', 'mods-remove "~T a.elemod"', 'wait 100', 'flash x.syx', 'tap GLOBAL', 'save-kit 1 "~T A" YES', 'cc 1 10 5', '\n'.join(['tap NO'] * 13)):
            self.no('a handover could not send it', '[recover x]\n%s\n' % bad)
        self.ok('[recover x]\ncc 1 10 64\n')            # the plan itself has that line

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

    def test_no_unit_run_while_off(self):
        swap(self, daemon, 'PLAN_SECTIONS_ON_UNITS', False)
        self.claim()
        self.stub_start()
        self.d.plan_pass = lambda i: {'run_dir': None, 'time': 0}
        with self.assertRaisesRegex(Refused, 'switched off on units'):
            self.d.t_run_plan(self.s, {'plan': self.plan, 'target': 'hardware', 'approval': 'ap-1'})
        self.assertEqual(self.started, [])

    def test_no_put_back_before_a_cleanup(self):
        steps = [('start', ['tap NO']), ('last', ['owner-mods put-back'])]
        with self.assertRaisesRegex(Refused, 'put-back is the plan.s last step'):
            self.d.check_owner_putback(steps + [('always x', ['say cleans: y'])], True)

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
        job.handover_on, job.handover_file = True, 'x'           # a cleanup never pauses, whatever the run does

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
class OnPurpose(th.Run):
    RAN = {'section': 'always record off', 'result': 'ran', 'why': '', 'cleans': 'RECORD'}

    def setUp(self):
        super().setUp()
        self.plan = Plan.write(self)
        self.info = self.d.plan_info(self.plan)
        self.stub_start()
        self.emu()
        self.addCleanup(lambda: os.path.exists(self.d.cleanup_runs()) and os.remove(self.d.cleanup_runs()))

    def forced(self, summ=None, **a):
        self.d.t_run_plan(self.s, dict({'plan': self.plan, 'target': 'emulator', 'fail_on_purpose': 'look'}, **a))
        job = self.started[-1][0]
        if summ is not None:
            d = self.folder(dict({'pass': False, 'on_purpose': 'look', 'cleanup': [self.RAN],
                                  'steps': [{'step': 'look', 'result': 'FAIL'}]}, **summ))
            self.done(job, 1, 'sections on the emulator: FAIL (2 steps, 1 s) - %s\n' % d)
        return job

    def go(self):
        return '\n'.join(self.d.section_lines(self.info, None, False))

    def test_the_go_says_what_it_showed(self):
        self.assertIn('After a failure: NOT SHOWN IN THE EMULATOR', self.go())
        job = self.forced({})
        self.assertEqual(job.env()['ANALOGRUN_FAIL_ON_PURPOSE'], 'look')
        self.assertEqual(job.state, 'fail')
        self.assertIsNone(self.d.plan_pass(self.info))
        self.assertIn('After a failure: shown in the emulator ([look] failed on purpose, ' + job.id, self.go())
        self.assertIn('shown, and the go says so', '\n'.join(job.lines))

    def test_only_a_clean_cleanup_counts(self):
        for summ in ({'cleanup': []}, {'cleanup': [dict(self.RAN, result='skipped', why='x')]},
                     {'cleanup': [dict(self.RAN, result='failed', why='x')]},
                     {'steps': [{'step': 'look', 'result': 'FAIL'}, {'step': 'b', 'result': 'FAIL'}]}):
            self.forced({})
            self.assertIn('NOT SHOWN: ', '\n'.join(self.forced(summ).lines))
            self.assertIn('NOT SHOWN IN THE EMULATOR', self.go(), summ)     # an earlier clean run counts no more
        self.forced({})
        self.assertIn('NOT SHOWN: the run did not get', '\n'.join(self.forced({'on_purpose': None}).lines))
        self.assertIn('shown in the emulator', self.go())     # that run says nothing about the cleanup

    def test_halfway_is_not_clean(self):
        job = self.forced()
        job.cleanup = [dict(self.RAN, result='failed', why='stopped halfway')]
        d = self.folder({'pass': False, 'on_purpose': 'look', 'cleanup': [self.RAN], 'steps': []})
        self.done(job, 1, 'sections on the emulator: FAIL (2 steps, 1 s) - %s\n' % d)
        self.assertIn('NOT SHOWN IN THE EMULATOR', self.go())

    def test_no_pass_even_from_a_runner_that_ignored_it(self):
        kept = []
        self.d.record_pass = lambda key, rec: kept.append(key)
        for name, n in (('look', 0), (None, 1)):         # the same run without it is recorded
            job = self.forced(fail_on_purpose=name)
            d = self.folder({'pass': True, 'steps': [{'step': 'look', 'result': 'ok'}]})
            self.done(job, 0, 'sections on the emulator: PASS (2 steps, 1 s) - %s\n' % d)
            self.assertEqual(len(kept), n, job.lines)

    def test_refused(self):
        def no(why, **a):
            with self.assertRaisesRegex(Refused, why):
                self.forced(**a)
        no('emulator runs', target='hardware')
        no('not together with handover', handover=True)
        no('not together with start', start='dirty')
        no('not together with record_refs', record_refs=True)
        for name in ('other', 'always record off', 'recover popup'):
            no('own sections that run in the emulator: .start., .look.', fail_on_purpose=name)
        no('no always section', plan=Plan.write(self, '', ''))
        swap(self, sys.modules['testplan'], 'FAIL_ON_PURPOSE', None)
        no('cannot fail a section on purpose')

    def test_the_section_in_parts(self):
        steps = [('up', ['expect-screen home 1', 'mods-put "~T A" "a.elemod"', 'expect-screen home 1']),
                 ('end', ['tap UP', 'power-cycle']), ('always x', ['tap NO'])]
        info, a = {'name': 'p', 'steps': steps, 'setup': 0}, {'target': 'emulator'}
        self.assertRegex(self.d.fail_on_purpose(info, 'up', a), '^up, after mods-put')
        with self.assertRaisesRegex(Refused, 'ends with a step elkbench runs itself'):
            self.d.fail_on_purpose(info, 'end', a)
        with self.assertRaisesRegex(Refused, 'kept as a snapshot'):
            self.d.fail_on_purpose(dict(info, setup=1), 'up', a)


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

    def test_the_test_log_row_has_all_of_it(self):
        swap(self, daemon, 'PLAN_SECTIONS_ON_UNITS', True)
        job = self.hardware(False)
        ran = {'section': 'always record off', 'result': 'ran', 'why': '', 'cleans': 'RECORD'}
        job.cleanup = [{'section': 'always x', 'result': 'failed', 'why': 'stopped halfway: y', 'cleans': 'a file'}]
        d = self.folder({'pass': False, 'steps': [], 'cleanup': [ran], 'independent': [{'section': 'independent a', 'went_on': True}]})
        self.done(job, 1, 'sections on rytm: FAIL (2 steps, 1 s) - %s\n%scleanup [always record off] ran\n' % (
            d, ''.join('skip s%d\n' % n for n in range(20))))
        row = self.s.done['rytm'][-1]
        for part in ('[independent a] failed, the run went on', '[always record off] ran',
                     '[always x] failed: stopped halfway: y; may be left as it was: a file'):
            self.assertIn(part, row)
        self.assertIn('cleanup [always record off] ran', job.lines)      # not cut off with the other lines


@needs_sections
class Hands(th.Hands):
    def setUp(self):
        super().setUp()
        self.job.plan_info = {'key': 'k' * 64, 'steps': [('a', ['tap YES', 'cc 1 10 5']), ('recover popup', ['tap NO; wait 1', 'cc 1 10 5'])]}

    def test_a_recover_section_by_name(self):
        out = self.go(recover='popup')
        self.assertIn('3 step(s) sent from [recover popup]', out[0])
        self.assertEqual([x.get('recover') for x in self.kept()], ['recover popup'] * 3)
        self.assertIn('k' * 64 + '|recover popup', daemon.read_json(self.d.recover_runs(), {}))
        os.remove(self.d.recover_runs())
        self.no('no recover section', recover='other')
        self.no('give steps', steps='tap NO', recover='popup')

    def test_its_lines_are_not_the_plans(self):
        self.job.plan_info['steps'][0] = ('a', ['tap YES'])
        self.no('outside the go', 'cc 1 10 5')
        self.no('outside the go', recover='popup')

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


for cls, base in ((OnPurpose, th.Run), (Handover, th.Run), (Hands, th.Hands)):      # their helpers, not their tests again
    for name in dir(base):
        if name.startswith('test'):
            setattr(cls, name, None)
del base, cls


@needs_sections
class SecondTry(ts.Go):
    def after(self, cleanup):
        self.gate()
        self.outcomes(dict(ts.FAIL, summary={'cleanup': cleanup}), ts.PASS)      # the runner's own summary
        token, _ = self.ask()
        self.claim()
        self.first = self.run_plan(token)
        self.assertEqual(self.first.state, 'fail')
        return token

    def test_a_failed_cleanup_blocks_it(self):
        token = self.after([{'section': 'always x', 'result': 'failed', 'why': 'boom', 'cleans': 'RECORD'}])
        self.assertIn('no second try: a cleanup failed', '\n'.join(self.first.lines))
        self.no('a cleanup of the first try failed', token)

    def test_a_clean_one_does_not(self):
        token = self.after([{'section': 'always x', 'result': 'ran', 'why': '', 'cleans': 'RECORD'}])
        self.assertIn('allows one second try', '\n'.join(self.first.lines))
        self.assertEqual(self.run_plan(token, second_try=True).state, 'pass')


if __name__ == '__main__':
    unittest.main()
