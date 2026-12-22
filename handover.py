"""A stopped plan handed to the session that started it: the rules, with no daemon in them.

With a handover allowed, analoghealth's runner (its runpause.py) pauses a plan at an unexpected
state: keys let go, screenshot and failure type saved, port closed. The session looks, finds the
cause, sends a few steps by hand (the `handover` tool) and lets the plan go on. The result is then
PASS AFTER RECOVERY at best, which is no pass: no gate, start or go counts it.

What the code can hold a session to: the time (LIMIT_S a handover, MOST a run), the steps it may send
(check_steps), a test project read as active before every step that is not a read, the CPU after a
missed key. What it can't: tell what a key does on the screen the unit shows. KEYS_NOTE says so
wherever steps by hand are offered or reported."""
import re
import shlex

ENV = 'ANALOGRUN_HANDOVER_FILE'
LIMIT_S = 900                        # as in runpause.py, which enforces both
MOST = 3
CPU_END = 98.0
RECOVERED = 'PASS AFTER RECOVERY'
RECOVERED_EXIT = 20
VERDICT = re.compile(r': (PASS|PASS AFTER RECOVERY|FAIL) \(')      # a part's verdict line
STEPS_MOST, KEYS_MOST, WAIT_MOST = 12, 40, 60     # one set of steps: lines, keys, seconds of wait

READS = ('ping', 'stats', 'shot', 'wait', 'say')
KEYS = ('tap', 'keys', 'turn', 'hold', 'release')
# writes and MIDI to the unit: only as a line the plan itself holds, which the go listed
PLAN_ONLY = ('save-project', 'save-kit', 'cc', 'nrpn', 'note', 'bend', 'at', 'pc', 'spp', 'pad')
MENU_KEY = re.compile(r'\bGLOBAL\b', re.I)        # opens the menu with SETTINGS, SYSTEM and PROJECT

KEYS_NOTE = ('elkbench cannot tell what a key does on the screen the unit shows: that no key sent here loads '
             'another project, changes a setting or writes is the session\'s to see to, and is not prevented')
GO_LINE = ('HANDOVER ALLOWED on %s: at an unexpected state the run pauses instead of ending. All keys are let go, '
           'and the session that asks for this go may send steps by hand and go on: at most %d times in a run, %d min '
           'each. By hand it may read; with a test project read as active before each set of steps, also press keys '
           'and turn encoders, and save only as this plan does. No flash by hand; a failed flash still ends the run. '
           'Not prevented, as elkbench cannot tell what a key does on the screen shown: a key that changes a setting '
           'or loads a project (GLOBAL is refused unless the plan has that line). A failed check of what the plan '
           'tests stays FAIL; a run that recovered ends as PASS AFTER RECOVERY, not PASS.')


class Refused(Exception):
    pass


def go_line(units):
    return GO_LINE % (', '.join(units), MOST, LIMIT_S // 60)


def words(line):
    try:
        return shlex.split(line, comments=True)
    except ValueError as e:
        raise Refused('%r: %s' % (line, e))


def same(line):
    return ' '.join(words(line)).lower()


def check_steps(parts, plan_lines, extra_read=lambda w: False, reads_only=None):
    """Refuse a set of steps by hand the go does not cover. -> whether it needs the test project
    proven active (any step that is not a read). reads_only: why only reads may go, or None."""
    if not parts:
        raise Refused('no steps')
    if len(parts) > STEPS_MOST:
        raise Refused('%d steps: at most %d at a time, then look at the new screenshot' % (len(parts), STEPS_MOST))
    listed = {same(l) for l in plan_lines if l.split('#')[0].strip()}
    keys, wait, proof = 0, 0.0, False
    for p in parts:
        w = words(p)
        op = w[0].lower() if w else ''
        if op in READS or extra_read(w):
            if op == 'shot' and (len(w) != 2 or not re.fullmatch(r'[\w.-]+\.png', w[1])):
                raise Refused('shot NAME.png: a bare file name')
            if op == 'wait':
                try:
                    wait += float(w[1])
                except (IndexError, ValueError):
                    raise Refused('wait SECONDS, not %r' % p)
            continue
        if op not in KEYS + PLAN_ONLY:
            raise Refused('step %r is not allowed in a handover (keys: %s; reads: %s, version, data ls PATH, telos info '
                          'and list; only as the plan has the line: %s)' % (
                              op, ', '.join(KEYS), ', '.join(READS), ', '.join(PLAN_ONLY)))
        if reads_only:
            raise Refused('reads only in this handover: %s' % reads_only)
        if op in PLAN_ONLY and same(p) not in listed:
            raise Refused('%r is outside the go: in a handover %s goes only as a line of the plan itself' % (p, op))
        if op in KEYS and MENU_KEY.search(p) and same(p) not in listed:
            raise Refused('%r opens the GLOBAL menu (SETTINGS, SYSTEM, PROJECT), which this plan\'s go does not list: '
                          'only a line of the plan itself may' % p)
        keys += len(p.split(',')) if op == 'keys' else 1
        proof = True
    if keys > KEYS_MOST:
        raise Refused('%d keys: at most %d at a time, then look at the new screenshot' % (keys, KEYS_MOST))
    if not 0 <= wait <= WAIT_MOST:
        raise Refused('waits of %g s: at most %d s at a time' % (wait, WAIT_MOST))
    return proof


def test_project(said):
    """Whether `analogrun active` read a test project: the local write policy's own word for stored
    kit 1 of the active project ("a test project"). No policy, no word, no answer: no proof."""
    m = re.search(r'^\s*active project: .*\((.*)\)\s*$', said or '', re.M)
    return bool(m) and m.group(1).strip() == 'a test project'


def cpu_of(said):
    got = [float(x) for x in re.findall(r'CPU (\d+(?:\.\d+)?) %', said or '')]
    return max(got) if got else None


def has(summs):
    """Whether any part of a run paused or had a read repeated: it then vouches for nothing."""
    return any(x.get('handovers') or x.get('repeated_reads') for x in summs)


def said_recovered(said):
    """Whether a stage's output has the runner's own recovered verdict: its exit code alone could be
    another program's."""
    return any(m.group(1) == RECOVERED for m in VERDICT.finditer(said or ''))


def recovered(rc, summs, parts):
    """A run whose every part passed or passed after recovery, at least one of them the latter."""
    return rc == RECOVERED_EXIT and len(summs) >= parts and has(summs) and all(
        x.get('pass') or x.get('verdict') == RECOVERED for x in summs)


def story(summs):
    """What a run's handovers were, in one line for the test log."""
    out = ['read repeated in [%s]: %s' % (r['section'], r['line']) for x in summs for r in x.get('repeated_reads') or []]
    for x in summs:
        for h in x.get('handovers') or []:
            sent = '; '.join(s.get('step', '') + (' (from [%s])' % s['recover'] if s.get('recover') else '')
                             for s in h.get('steps') or [])
            out.append('handover %d in [%s], %s: %s; cause: %s; sent: %s' % (
                h['n'], h['section'], (h.get('failure') or {}).get('type', '?'), h.get('action', 'ended'),
                h.get('cause') or 'not said', sent or 'nothing'))
    return '; '.join(out)


def marks(summs):
    """What makes a recovery the same as one in another run of the plan: the step it stopped at and
    the failure's type."""
    got = [r for x in summs for r in x.get('repeated_reads') or []] + [
        h for x in summs for h in x.get('handovers') or [] if h.get('action') in ('retried', 'skipped')]
    return sorted({'[%s] %s: %s' % (g['section'], g['line'], (g.get('failure') or {}).get('type')) for g in got})


def lines(rec, run_id, left):
    """The status text of a paused run."""
    f = rec.get('failure') or {}
    out = ['handover: %d of %d, %d min %d s left: the run is paused and waits for the session that started it (a '
           'subagent: stop here, report this as it stands and make no more calls)' % (
               rec['n'], rec['most'], left // 60, left % 60),
           'stopped in [%s] at: %s' % (rec['section'], rec['line']),
           'why: %s' % rec['detail'],
           'failure: %s; sent: %s; first to act: %s' % (f.get('type'), f.get('sent'), f.get('actor')),
           'screenshot: %s' % (rec['run_dir'].rstrip('\\/') + '/' + rec['shot'] if rec.get('shot') else 'none (no answer)'),
           'log: %s/log.txt' % rec['run_dir'].rstrip('\\/')]
    if not rec.get('keys_released'):
        out.append('the key session did not confirm that every key was let go')
    if rec.get('feature_check'):
        out.append('this is a check of what the plan tests: the run ends as FAIL whatever is recovered')
    if rec.get('reads_only'):
        out.append('reads only: ' + rec['reads_only'])
    if rec.get('refused'):
        out.append('not resumed: ' + rec['refused'])
    out += ['find the cause, then call handover with run_id %s and steps (a few at a time, each answered with a new '
            'screenshot), or with action and cause: retry (from [%s]), skip (on to [%s]; a skipped section never '
            'passes) or end' % (run_id, rec.get('retry_from') or 'nowhere: it wrote to a slot and there is no setup',
                                rec.get('next') or 'the end'),
            KEYS_NOTE]
    return out
