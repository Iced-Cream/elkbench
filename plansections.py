# SPDX-License-Identifier: GPL-2.0-or-later
"""Optional plan sections: the rules, with no daemon in them. A section's name says what it is:

- `[independent NAME]`: a check whose failure changes nothing for later sections. The run records it and
  goes on with no handover; the plan still ends in FAIL.
- `[always NAME]`: cleanup at the end, after a pass or a failure (RECORD off, the run's own ~T files).
- `[recover NAME]`: written steps for a known case, sent by name in a handover, never by the plan itself.

analoghealth's runner (its runsections.py) runs them and says when each may start; here are the plan
checker's rules and the lines of a go. The file's order: every other section, then always and recover,
then [on fail ...]. Such a plan says `format = 2`, so that an elkbench without these rules refuses it
instead of running its sections one after another. Rytm and A4 only.

What the checker cannot know is what a key does on the screen the unit shows: an independent section's
keys are flagged, and the ones that open the settings menu, confirm or record are refused."""
import re
import shlex

import handover
import modsteps

FORMAT = '2'
UNITS = ('rytm', 'a4')
NAME = re.compile(r'^(independent|always|recover)\s+(\S.*)$', re.I)       # as in runsections.py
AFTER_ENV, CLAIM_ENV = 'ANALOGRUN_AFTER', 'ANALOGRUN_CLAIM_CHECK'          # likewise
WENT_ON_EXIT = 21

LOOK = ('say', 'wait', 'shot')                          # what may stand before a first screen check
READS = LOOK + ('expect-screen', 'stats', 'ping', 'dump', 'peek-set', 'try')
KEYS = ('tap', 'keys', 'hold', 'release')
# an independent section looks, listens and plays; it writes nothing and turns nothing
INDEPENDENT = READS + KEYS + ('key-wait', 'capture', 'note', 'pad', 'padplay', 'audio-record', 'audio-tone',
                              'audio-dropouts', 'audio-compare')
INDEPENDENT_KEYS = re.compile(r'\b(GLOBAL|YES|RECORD)\b', re.I)
# cleanup: keys, turns, values, and taking the run's own items out of /mods
ALWAYS = READS + KEYS + ('turn', 'cc', 'nrpn')
ALWAYS_MODS = ('mods-remove', 'mods-active', 'expect-mods', 'expect-status', 'expect-mods-file', 'telos')
ALWAYS_TELOS = ('info', 'list', 'read', 'tree', 'entries2', 'delete', 'unlink', 'set')
WRITES = ('turn', 'cc', 'nrpn', 'mods-remove', 'mods-active')
LOADS = re.compile(r'proceed-with-load|save-before-load', re.I)


def kind(name):
    m = NAME.match(name.strip())
    return m.group(1).lower() if m else None


def used(steps):
    return any(kind(n) for n, _ in steps)


def of(steps, *kinds):
    return [(n, ls) for n, ls in steps if kind(n) in kinds]


def flow(steps):
    """The sections a run goes through: all but recover, which the plan never runs."""
    return [(n, ls) for n, ls in steps if kind(n) != 'recover']


def before_cleanup(steps):
    """The sections before the always ones, and [on fail]: what the plan's own parts hold."""
    return [(n, ls) for n, ls in steps if kind(n) not in ('recover', 'always')]


def words(line):
    try:
        return shlex.split(line, comments=True)
    except ValueError:
        return line.split()


def body(lines):
    """A section's steps, comments and empty lines out."""
    return [l.split(' #')[0].strip() for l in lines if l.strip() and not l.strip().startswith('#')]


def first_screen(lines):
    """Whether a section starts with a screen check that sends nothing itself."""
    for l in lines:
        w = words(l)
        if not w or w[0].lower() in LOOK:
            continue
        return w[0].lower() == 'expect-screen' and not any(x.startswith('else-tap=') for x in w)
    return False


def cleans(lines):
    for l in lines:
        m = re.match(r'say\s+cleans\s*:?\s+(\S.*)$', l.strip(), re.I)
        if m:
            return m.group(1).strip()
    return ''


def on_fail(name):
    return bool(re.match(r'on fail\b', name, re.I))


def order_errors(steps, unit):
    errors, late = [], None
    for name, _ in steps:
        k = kind(name)
        if name.strip().lower() in ('independent', 'always', 'recover'):
            errors.append('[%s] needs a name after the word' % name)
        if k and unit not in UNITS:
            errors.append('[%s]: the %s runner has no independent, always or recover sections (Rytm and A4 only)'
                          % (name, unit))
        if k in ('always', 'recover'):
            late = name
        elif late and not on_fail(name):
            errors.append('[%s] comes after [%s]: always and recover sections come after every other one but [on fail]'
                          % (name, late))
        if k in ('always', 'recover') and name.endswith('(hardware)'):
            errors.append('[%s]: the emulator skips (hardware) sections, so no gate would have shown it work' % name)
    return errors


def next_check_errors(steps, i):
    """After an independent section the next one's first screen check has to match, on the unit and in the
    emulator, which skips (hardware) sections."""
    name, out = steps[i][0], []
    rest = [(n, ls) for n, ls in steps[i + 1:] if not on_fail(n) and kind(n) != 'recover']
    after = rest[:1] + [x for x in rest if not x[0].endswith('(hardware)')][:1]
    for n, ls in dict((n, (n, ls)) for n, ls in after).values():
        if not first_screen(ls):
            out.append('[%s] follows [%s], which may fail without stopping the run: start it with an expect-screen '
                       '(without else-tap=), before any key' % (n, name))
    return out


def independent_errors(steps, i, busy):
    name, lines = steps[i]
    errors, flags = [], []
    if i == 0:
        errors.append('[%s] is the first section: the start check cannot be independent' % name)
    if busy:
        errors.append('[%s] runs while the %s does: its failure would end that too' % (name, busy))
    if any(re.match(r'say\s+proves\s*:?\s+setup\b', l.strip(), re.I) for l in lines):
        errors.append('[%s] says it proves setup: later sections build on it, so it cannot be independent' % name)
    keys = False
    for l in lines:
        w = words(l)
        if not w:
            continue
        op = w[0].lower()
        if op not in INDEPENDENT:
            errors.append('[%s] has %s: an independent section writes, flashes, loads and sets up nothing (its steps: '
                          '%s)' % (name, op, ', '.join(INDEPENDENT)))
        elif op in KEYS:
            keys = True
            m = INDEPENDENT_KEYS.search(l.split(' #')[0])
            if m:
                errors.append('[%s] presses %s: it opens the settings menu, confirms or records, so what follows may '
                              'depend on it; an independent section cannot' % (name, m.group(1).upper()))
        elif op == 'expect-screen' and len(w) > 1 and LOADS.search(w[1]):
            errors.append('[%s] expects %s: a project load cannot be independent' % (name, w[1]))
    if keys:
        flags.append('[%s] is independent and presses keys: that they change nothing later sections need is the plan\'s '
                     'word, not checked' % name)
    return errors + next_check_errors(steps, i), flags


def always_errors(name, lines, unit, here):
    errors, flags = [], []
    if not first_screen(lines):
        errors.append('[%s] does not start with a screen check: cleanup starts only on the screen it knows (an '
                      'expect-screen without else-tap=, before any key)' % name)
    if not cleans(lines):
        errors.append('[%s] does not say what it cleans: add `say cleans: WHAT`, which the result shows when the cleanup '
                      'could not run' % name)
    last, checked = None, True
    piece, need = [], False                 # the steps since the last mods step; whether they need a check
    for l in lines + [None]:
        w = words(l) if l is not None else []
        op = w[0].lower() if w else ''
        if l is None or op in modsteps.OPS:
            if need and body(piece) and not first_screen(piece):
                errors.append('[%s] goes on after %s with no screen check: start again with an expect-screen' % (name, last))
            piece = []
            if l is None:
                break
            need, last = True, op
        else:
            piece.append(l)
        if not op:
            continue
        if op == 'mods-active' and [x.lower() for x in w[1:]] != ['restore']:
            errors.append('[%s] has %s: cleanup only puts /mods/active back (mods-active restore)' % (name, ' '.join(w[:3])))
        elif op == 'telos' and (len(w) < 2 or w[1].lower() not in ALWAYS_TELOS or w[1].lower() == 'set' and
                                (len(w) < 4 or w[3].lower() != 'off')):
            errors.append('[%s] has %s: cleanup only takes away (telos delete, unlink, set NAME off) and reads'
                          % (name, ' '.join(w[:3])))
        elif op not in ALWAYS + ALWAYS_MODS:
            errors.append('[%s] has %s: an always section has no flash, no save, no upload, no restart and no step for '
                          'the person (its steps: %s)' % (name, op, ', '.join(ALWAYS + ALWAYS_MODS)))
        if op == 'say' and len(w) > 1 and w[1].lower().startswith('settings-') or \
                op in KEYS and handover.MENU_KEY.search(l.split(' #')[0]):
            errors.append('[%s] has %r: no SETTINGS change in an always section, and no GLOBAL key, which opens that menu'
                          % (name, l.split(' #')[0].strip()))
        if op in KEYS + WRITES or op == 'telos' and w[1:2] and w[1].lower() in ('delete', 'unlink', 'set'):
            checked = op in ('mods-remove', 'telos')         # these prove themselves
        elif op.startswith('expect-') or op == 'peek-set':
            checked = True
    if not checked:
        flags.append('[%s] ends with no check that it worked: end it with an expect-screen' % name)
    return errors, flags


def recover_errors(name, lines, own):
    """own: the lines of the plan itself, the only ones that may save or press GLOBAL in a handover."""
    try:
        handover.check_steps(parts(lines), own)
    except handover.Refused as e:
        return ['[%s]: a handover could not send it: %s' % (name, e)]
    return []


def parts(lines):
    """A recover section's steps, as the handover tool sends them."""
    return [p.strip() for l in body(lines) for p in l.split(';') if p.strip()]


def check(steps, unit, here=None):
    """-> (errors, flags) of a plan's optional sections; nothing for a plan without any."""
    errors, flags, busy = order_errors(steps, unit), [], None
    if not used(steps):
        return errors, flags
    for i, (name, lines) in enumerate(steps):
        k = kind(name)
        if k == 'independent':
            e, f = independent_errors(steps, i, busy)
        elif k == 'always':
            e, f = always_errors(name, lines, unit, here)
        elif k == 'recover':
            e, f = recover_errors(name, lines, [l for _, ls in flow(steps) for l in ls]), []
        else:
            e, f = [], []
        errors += e
        flags += f
        if k in ('always', 'recover') and any(words(l)[:2] == ['say', 'contrast'] or
                                              words(l)[:2] == ['say', 'contrast:'] for l in lines):
            errors.append('[%s] say contrast: a start run stops in a section of the plan itself, not in this one' % name)
        for l in lines:
            op = (words(l) or [''])[0].lower()
            busy = {'drive-put': 'drive-put', 'telos-read-loop': 'telos-read-loop', 'runtime-start': 'scripted runtime',
                    'drive-put-wait': None, 'telos-read-loop-stop': None, 'runtime-wait': None}.get(op, busy)
    return errors, flags


def go_lines(steps, handed_over=False, ran=lambda name: None, shown=None):
    """What a go says of a plan's optional sections. ran(name): the emulator run that sent a recover
    section, or None; shown: the one that showed the cleanup after a failure made on purpose, or None."""
    out = []
    names = ['[%s]' % n for n, _ in of(steps, 'independent')]
    if names:
        out.append('  INDEPENDENT %s: a failure there is recorded and makes the plan FAIL, and the run goes on after every '
                   'key was let go, if the unit answers and the next section\'s first screen matches' % ', '.join(names))
    for n, ls in of(steps, 'always'):
        does = [l for l in body(ls) if words(l)[0].lower() not in READS]
        out.append('  ALWAYS [%s], at the end of the run, after a failure too: %s. Cleans: %s. Only with a test project read '
                   'as active, on its first screen, under 98 %% CPU, with the claim held; not after a failed flash or a '
                   'cancel. Skipped or failed, it is reported and the run is no pass. After a failure: %s' % (
                       n, '; '.join(does) or 'sends nothing', cleans(ls),
                       'shown in the emulator (%s)' % shown if shown else 'NOT SHOWN IN THE EMULATOR (its pass shows it after '
                       'a pass only)'))
    for n, ls in of(steps, 'recover'):
        run = ran(n)
        out.append('  RECOVER [%s], only if the session sends it by name in a handover%s: %s. %s' % (
            n, '' if handed_over else ' (this go allows none, so it is not used)', '; '.join(parts(ls)),
            'Ran in the emulator: %s' % run if run else 'NEVER RUN IN THE EMULATOR'))
    return out


def shown_clean(steps, summs, halfway):
    """What a run that failed on purpose shows of the cleanup, from its parts' summaries and the cleanups that
    stopped between parts. -> (True or False, or None when it never got there; why not)."""
    at = next((x['on_purpose'] for x in summs if x.get('on_purpose')), None)
    if not at:
        return None, 'the run did not get to the end of that section'
    bad = [t['step'] for x in summs for t in x.get('steps') or [] if t.get('result') == 'FAIL' and t['step'] != at]
    did = [c for x in summs for c in x.get('cleanup') or []] + list(halfway)
    for c in did:
        if c['result'] != 'ran':
            return False, 'cleanup %s' % told(c)
    if bad:
        return False, '[%s] failed too' % bad[0]
    for n, _ in of(steps, 'always'):
        if not any(c['section'] == n for c in did):
            return False, '[%s] did not run' % n
    return True, ''


def said_went_on(said):
    """Whether a part's output has the runner's own word for it: its exit code alone could be another
    program's."""
    return bool(re.search(r'^independent \[.*\] failed, the run went on: ', said or '', re.M))


def told(c):
    return '[%s] %s: %s; may be left as it was: %s' % (c['section'], c['result'], c.get('why'), c.get('cleans') or 'not said')


def story(summs):
    """One line for the verdict and the test log, or ''."""
    out = ['[%s] failed%s' % (r['section'], ', the run went on' if r.get('went_on') else '')
           for x in summs for r in x.get('independent') or []]
    out += [told(c) if c['result'] != 'ran' else '[%s] ran' % c['section'] for x in summs for c in x.get('cleanup') or []]
    return '; '.join(out)
