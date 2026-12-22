# SPDX-License-Identifier: GPL-2.0-or-later
"""The plan checker: static rules for a hardware test plan, read before any emulator time.

check(steps, ...) -> dict(errors, flags, proves). An error makes approve_plan refuse the plan
(and check_plan say it would); a flag is shown in check_plan and in the go request, for the
person to weigh. Nothing here talks to a unit or an emulator.

What a plan must carry (see docs/testing-practices.md, "Plan checker and templates"):

- **A start check.** The first section proves the state the plan starts from with at least
  one `expect-screen`, before any step that writes or changes a value.
- **What each section proves.** Every later section says so with a `say proves KIND: how`
  line. KIND is `setup` (builds state for later checks), `set-and-kept` (a setting is made
  and read back), `works` (the feature's effect is measured) or `evidence` (shots for a
  person to judge). A `set-and-kept` or `works` section needs a machine assertion.
- **A fixed listen format.** `listen WHAT TO HEAR allowed: WHAT THE PERSON MAY DO BY HAND
  needs: THE AUDIBLE PRECONDITION`, with an `expect-screen` earlier in the same section that
  proves the precondition on screen.
- **NO to "save before loading".** An `expect-screen` whose reference name contains
  `save-before-load` must be followed by a NO press.
- **A flash names what it flashes over.** A plan that flashes names the OS on the unit before
  it (`os = FILE`): its emulator pass is of that one transition, run on an emulator booted on
  that file.
- **Checks that can fail (contrast runs).** A section names the starts from which it must
  stop the run: `say contrast START[,START]: why`. START is `fresh` (a fresh emulator: the card
  as shipped) or one of the unit's built-in starts (elkbench's `starts/` folder, such as
  `dirty`, `testslot`, `occupied`). Where the unit has built-in starts, the first section needs
  one: a start check that has never been seen to fail is not yet a check. Each start is named
  in one section at most.
- **A readout after a failure (`[on fail ...]`).** Sections whose name starts with `on fail`
  come last and hold only read-only steps (dump, peek-set, stats, ping, shot, wait, say). The
  runner runs them only when an earlier section failed, at once, and they never change the
  verdict, so they need no `say proves` line. A passing emulator run never runs them: a failing control does.
- **Optional sections** (`[independent NAME]`, `[always NAME]`, `[recover NAME]`): plansections.py.
- **A scripted host in the emulator (`runtime-start SCRIPT [ARGS]` ... `runtime-wait SECS`).**
  elkbench runs SCRIPT (a .py file in the plan's folder or below it) as the host on the emulator's
  USB MIDI port, through a proxy that hands it the box's SysEx with the runtime head (F0 7D 45 58)
  and the plan's other steps everything else. `runtime-wait` passes when the script exits 0 within
  SECS s: a machine assertion. Emulator only: a hardware go or run refuses a plan with them, so a
  feature proved only this way is a named gap on the unit. Each start has its wait, with no power
  cycle, replug or mods step between; never in the setup or a (hardware) section.
- **A key that stops the firmware (`tap-noreply KEY`).** After it, until the next `power-cycle` or
  `replug-usb`, the unit is expected not to answer: only `try` readouts (`try ping`, `try dump ...`,
  `try shot ...`), `say`, `wait` and `listen` may follow. A `try` readout logs "no answer" instead of
  failing, so it is a readout, never a machine assertion. Rytm and A4 (analogrun) only.
"""
import os
import shlex

import modsteps
import plansections

PROVES = ('setup', 'set-and-kept', 'works', 'evidence')
# steps whose failure stops the run: machine assertions
ASSERT_OPS = ('expect-screen', 'audio-dropouts', 'audio-compare', 'stats', 'ping', 'expect-mods', 'expect-status',
              'drive-put-wait', 'mods-clear-refused', 'telos', 'mods-backup', 'expect-mods-file',
              'runtime-wait',         # runtime-wait: the scripted runtime's exit 0 (emulator only)
              'telos-read-loop-stop')  # the background TELOS READ loop's verdict (analogrun telosread.py)
# steps that change what the unit holds or a value on it (keys only move through the UI)
WRITE_OPS = ('save-project', 'save-kit', 'send', 'cc', 'nrpn', 'note', 'bend', 'at', 'pc', 'spp', 'turn', 'pad',
             'padplay', 'mods-put', 'mods-active', 'mods-remove', 'tap-noreply', 'drive-put',
             'mods-clear-refused', 'telos', 'mods-plant-armed', 'runtime-start')
# steps that need a remote-key path in the OS (analoghealth, or a remote-only build)
KEY_OPS = ('tap', 'hold', 'release', 'keys', 'turn', 'pad', 'padplay', 'tap-noreply')
# steps that only move through menus or look: nothing between a save and a check but these
LOOK_OPS = ('tap', 'keys', 'wait', 'shot', 'hold', 'release', 'say')
# an [on fail] section's steps (analoghealth testplan's READOUT_OPS): they read and change nothing
READOUT_OPS = ('dump', 'peek-set', 'stats', 'ping', 'shot', 'wait', 'say', 'try')
# the readouts a `try` step may wrap (analogrun's TRY_OPS): a timeout is logged, not a failure
TRY_OPS = ('ping', 'dump', 'peek-set', 'stats', 'shot')
# what may follow a `tap-noreply` until the next power cycle or USB replug: the unit is expected dead
AFTER_NOREPLY = ('try', 'say', 'wait', 'listen', 'power-cycle', 'replug-usb')
# the steps that end a part of a plan where the unit's connection starts again
PART_ENDS = ('power-cycle', 'replug-usb')
# the units whose runner (analogrun) has tap-noreply and try
NOREPLY_UNITS = ('rytm', 'a4')


def on_fail(name):
    """An [on fail ...] section, run by testplan only after a failure."""
    w = name.lower()
    return w == 'on fail' or (w.startswith('on fail') and not (w[7].isalnum() or w[7] == '_'))


def words(line):
    try:
        return shlex.split(line, comments=True)
    except ValueError:
        return line.split()


def spp_error(w):
    """Why an `spp BEATS` step's words `w` are wrong, or None. BEATS is one integer 0..16383 (MIDI
    beats, 16th notes), read as the runner reads it (int(x, 0): 0x.. too); USB only, no din."""
    if len(w) < 2:
        return 'spp needs BEATS, a number 0..16383'
    if len(w) > 2:
        return 'spp takes one number, BEATS 0..16383 (USB only, no din): %r' % ' '.join(w)
    try:
        beats = int(w[1], 0)
    except ValueError:
        return 'spp BEATS is an integer 0..16383, not %r' % w[1]
    if not 0 <= beats <= 16383:
        return 'spp BEATS is 0..16383 (MIDI beats, 16th notes), not %d' % beats
    return None


def tap_noreply_error(w):
    """Why a `tap-noreply KEY [MS]` step's words are wrong, or None."""
    if not 2 <= len(w) <= 3:
        return 'tap-noreply KEY [MS]: one key, and the tap length in ms if not the default: %r' % ' '.join(w)
    if len(w) == 3:
        try:
            int(w[2], 0)
        except ValueError:
            return 'tap-noreply KEY [MS]: MS is a number, not %r' % w[2]
    return None


def try_error(w):
    """Why a `try STEP...` step's words are wrong, or None: STEP is a readout (TRY_OPS), whose own
    words must pass their check."""
    if len(w) < 2 or w[1].lower() not in TRY_OPS:
        return 'try STEP...: STEP is a readout (%s), not %r' % (', '.join(TRY_OPS), ' '.join(w[1:]) or 'nothing')
    return arg_error(w[1:])


# step -> its argument check: (words) -> why the runner would refuse them, or None
ARG_CHECKS = {'spp': spp_error, 'tap-noreply': tap_noreply_error, 'try': try_error}


def arg_error(w):
    """Why a step's words `w` are refused by its ARG_CHECKS entry, or None."""
    check = ARG_CHECKS.get(w[0].lower()) if w else None
    return check(w) if check else None


def arg_errors(steps):
    """-> ['[section] why'] for steps whose arguments their runner would refuse (ARG_CHECKS)."""
    out = []
    for name, lines in steps:
        for l in lines:
            why = arg_error(words(l))
            if why:
                out.append('[%s] %s' % (name, why))
    return out


def noreply_rules(steps, unit):
    """-> (errors, flags) for `tap-noreply` and `try`: only on the units analogrun drives, and after
    a tap-noreply only AFTER_NOREPLY steps until the next power cycle or USB replug (the unit is
    expected not to answer; [on fail] sections too)."""
    errors, flags, dead = [], [], None
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op in ('tap-noreply', 'try') and unit not in NOREPLY_UNITS:
                errors.append('[%s] %s: the %s runner has no tap-noreply or try (Rytm and A4 only)' % (name, op, unit))
            if op in PART_ENDS:
                dead = None
            elif dead and op not in AFTER_NOREPLY:
                errors.append('[%s] %s after tap-noreply in [%s]: the unit is expected not to answer until a '
                              'power-cycle or replug-usb; read it with try (%s) only'
                              % (name, ' '.join(w[:3]), dead, ', '.join('try ' + x for x in TRY_OPS)))
            if op == 'tap-noreply':
                dead = name
                flags.append('[%s] tap-noreply %s: a key expected to stop the firmware; after it only try '
                             'readouts, which log no answer instead of failing' % (name, ' '.join(w[1:])))
    return errors, flags


def drive_put_rules(steps):
    """-> errors for `drive-put` (a +Drive upload in the background, analogrun's driveput.py): each
    is followed by its `drive-put-wait` within the same part of the plan (the runner's process ends
    at a power-cycle, replug-usb or elkbench's own mods steps, and the upload with it), one at a
    time, and not in an [on fail] section; a drive-put-wait needs a drive-put before it."""
    errors, open_ = [], None
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op == 'drive-put':
                if on_fail(name):
                    errors.append('[%s] drive-put: an [on fail] section reads only' % name)
                if open_:
                    errors.append('[%s] drive-put while the one in [%s] runs: drive-put-wait first'
                                  % (name, open_))
                open_ = name
            elif op == 'drive-put-wait':
                if not open_:
                    errors.append('[%s] drive-put-wait with no drive-put before it' % name)
                open_ = None
            elif open_ and (op in PART_ENDS or op in modsteps.OPS):
                errors.append('[%s] %s while the drive-put in [%s] runs: the runner (and the upload) ends '
                              'there; drive-put-wait before it' % (name, op, open_))
                open_ = None
    if open_:
        errors.append('[%s] drive-put with no drive-put-wait after it: say how it must end '
                      '(drive-put-wait S completed|cut|error|any)' % open_)
    return errors


# Drive Loader steps that change which mods the next boot links (/mods/active), and the restarts after them
SET_CHANGES = ('put', 'set', 'delete', 'format', 'store-send', 'link', 'unlink')
LOADS = ('proceed-with-load', 'save-before-load')


def mods_set_save_flags(steps):
    """-> flags for a project saved under one mod set and loaded after a TELOS restart changed the
    set. Once /mods/.store exists (every unit after its first +Drive link: only FORMAT removes it)
    the Drive Loader records each save's mod list per slot, and LOAD FROM a slot whose list is not
    the running one asks LOAD PROJECT MODS AND RESTART? Y/N. A fresh emulator card has no .store,
    so it records nothing and never asks (KB Rytm T734, 2026-12-21). A plan cannot be seen to name
    the slot a LOAD FROM reads (raw keys), so this flags each slot saved (save-project N) before a
    set-changing restart, not saved again after it, when a project load (an expect-screen named
    proceed-with-load* or save-before-load*) follows that restart."""
    flags, gen, changed, saved, restart_at = [], 0, False, {}, None
    for name, lines in steps:
        if on_fail(name):
            continue
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            sub = w[1].lower() if len(w) > 1 else ''
            if op == 'telos' and sub in SET_CHANGES:
                changed = True
            elif op == 'mods-active':
                changed = True
            elif op == 'telos' and sub == 'restart':
                if changed:
                    gen, changed, restart_at = gen + 1, False, name
            elif op == 'save-project' and len(w) > 1:
                saved[w[1]] = (gen, name)
            elif op == 'expect-screen' and len(w) > 1 and any(k in w[1].lower() for k in LOADS) and gen:
                for slot, (g, where) in sorted(saved.items()):
                    if g < gen:
                        flags.append('[%s] loads a project after [%s] changed the mods by a TELOS restart, and slot '
                                     '%s was saved in [%s] under the set before: on a used +Drive (the unit, the '
                                     'used-drive emulator card) LOAD FROM %s asks LOAD PROJECT MODS AND RESTART? '
                                     'Y/N. Save %s again after the restart' % (name, restart_at, slot, where, slot,
                                                                              slot))
                        saved[slot] = (gen, where)       # once per slot and set
    return flags


def read_loop_rules(steps):
    """-> errors for `telos-read-loop NAME [every=MS]` (TELOS READ of a Drive Loader file in the
    background, analogrun's telosread.py, protocol-2 loaders): each is followed by its
    `telos-read-loop-stop [min=N] [max-gap=S]` (the machine assertion) within the same part of the
    plan (the runner's process ends at a power-cycle, replug-usb or elkbench's own mods steps, and
    the loop with it), one at a time, not beside a drive-put, not in an [on fail] section; a stop
    needs a loop before it."""
    errors, open_, put = [], None, None
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op == 'drive-put':
                if open_:
                    errors.append('[%s] drive-put while the telos-read-loop in [%s] runs: one background '
                                  'job on the port at a time' % (name, open_))
                put = name
            elif op == 'drive-put-wait':
                put = None
            elif op == 'telos-read-loop':
                if on_fail(name):
                    errors.append('[%s] telos-read-loop: an [on fail] section has no background jobs' % name)
                if open_:
                    errors.append('[%s] telos-read-loop while the one in [%s] runs: telos-read-loop-stop first'
                                  % (name, open_))
                if put:
                    errors.append('[%s] telos-read-loop while the drive-put in [%s] runs: drive-put-wait first'
                                  % (name, put))
                open_ = name
            elif op == 'telos-read-loop-stop':
                if not open_:
                    errors.append('[%s] telos-read-loop-stop with no telos-read-loop before it' % name)
                open_ = None
            elif open_ and (op in PART_ENDS or op in modsteps.OPS):
                errors.append('[%s] %s while the telos-read-loop in [%s] runs: the runner (and the loop) ends '
                              'there; telos-read-loop-stop before it' % (name, op, open_))
                open_ = None
    if open_:
        errors.append('[%s] telos-read-loop with no telos-read-loop-stop after it: the stop is what judges it '
                      '(telos-read-loop-stop [min=N] [max-gap=S])' % open_)
    return errors


def is_assert(w):
    if not w:
        return False
    op = w[0].lower()
    if op == 'capture':      # capture FILE S [any|none] [short] [realtime[=noclock]] [nrpn=..] [cc=..] [rt=XX] [din]
        return (len(w) > 3 and w[3].lower() in ('any', 'none')
                or any(x.lower().startswith(('nrpn=', 'cc=', 'rt=')) for x in w[3:]))
    return op in ASSERT_OPS


def proves_of(lines):
    """The KIND of a section's `say proves KIND: how` line, '' if it has none, or the bad word."""
    for l in lines:
        w = words(l)
        if len(w) >= 2 and w[0].lower() == 'say' and w[1].lower().rstrip(':') == 'proves':
            return w[2].lower().rstrip(':') if len(w) > 2 else '?'
    return ''


def contrasts_of(steps):
    """-> [(section, start, why)] from `say contrast START[,START]: why` lines, in plan order;
    a start written badly comes back as given, for check() to name."""
    out = []
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if len(w) >= 2 and w[0].lower() == 'say' and w[1].lower().rstrip(':') == 'contrast':
                text = l.strip()[len(w[0]):].strip()[len(w[1]):].strip()
                head, _, why = text.partition(':') if not w[1].endswith(':') else ('', '', text)
                for start in head.split(','):
                    out.append((name, start.strip().lower(), why.strip()))
    return out


def expected_stops(steps):
    """{start: the section a run from that start must stop in} from the plan's contrasts."""
    return {start: name for name, start, _ in contrasts_of(steps) if start}


def listen_parts(text):
    """`WHAT allowed: HAND needs: PRECONDITION` -> (what, allowed, needs); None for a part
    that is missing."""
    low = text.lower()
    a, n = low.find('allowed:'), low.find('needs:')
    if a < 0 or n < 0 or n < a:
        return None
    return text[:a].strip(), text[a + 8:n].strip(), text[n + 6:].strip()


def ref_path(refs, name):
    name = name if name.endswith('.bin') else name + '.bin'
    return name if os.path.isabs(name) else os.path.join(refs or '', name)


def blank_rows(path, span, cols=None):
    """True when a 128x64 1-bit reference has no lit pixel in rows span (inclusive), within
    columns cols when given. The framebuffer is 128 columns of 8 bytes, bit y of column x."""
    try:
        with open(path, 'rb') as fh:
            px = fh.read()
    except OSError:
        return False
    if len(px) != 1024:
        return False
    a, b = span or (0, 63)
    c0, c1 = cols or (0, 127)
    for x in range(c0, c1 + 1):
        col = int.from_bytes(px[x * 8:x * 8 + 8], 'big')
        if any(col >> y & 1 for y in range(a, b + 1)):
            return False
    return True


def span_of(w, key):
    """The A-B of an expect-screen's rows= or cols= option, or None."""
    for x in w[2:]:
        if x.startswith(key + '='):
            try:
                a, b = (int(v) for v in x[len(key) + 1:].split('-'))
                return a, b
            except ValueError:
                return None
    return None


def rows_of(w):
    return span_of(w, 'rows')


def check(steps, unit='rytm', refs=None, flash=None, stock=False, emulator=False, starts=('fresh',),
          os_file=None, here=None):
    """steps: [(section name, [step lines])]. flash: the OS file the plan flashes, or None;
    stock: whether that file is the unit's stock OS; starts: the starts this unit's emulator
    runs (`fresh` and its built-in ones); os_file: the OS the plan runs on (`os =`).
    -> dict(errors=[...], flags=[...], proves=[(section, kind)], contrasts=[(section, start, why)])."""
    errors, flags, proves = [], [], []
    contrasts = contrasts_of(steps)
    errors += arg_errors(steps)
    e, f = plansections.check(steps, unit, here)
    errors += e
    flags += f
    steps = plansections.flow(steps)     # the rules below follow a run, and recover sections are no part of one
    errors += drive_put_rules(steps)
    errors += read_loop_rules(steps)
    e, f = noreply_rules(steps, unit)
    errors += e
    flags += f
    flags += mods_set_save_flags(steps)
    if emulator:
        return dict(errors=errors, flags=flags, proves=proves, contrasts=contrasts)
    left = boot_state(steps)
    if left:
        flags.append('leaves boot state changed (%s): a flash after this plan gates in the run\'s order, '
                     'not from a cached pass' % '; '.join(left))
    all_words = [(name, words(l)) for name, lines in steps for l in lines]
    asserts = [w for _, w in all_words if is_assert(w)]
    writes = [w for _, w in all_words if w and w[0].lower() in WRITE_OPS]
    # a flash plan: writes nothing after the flash and checks at most that the unit answers
    flash_only = flash and not writes and all(w[0].lower() in ('ping', 'stats') for w in asserts)

    # 1. the start check
    if flash_only:
        flags.append('flash only: nothing checked after the flash but that the unit answers (the flash itself '
                     'is gated as a transition)')
    elif steps:
        first, lines = steps[0]
        if not any(words(l)[:1] == ['expect-screen'] for l in lines):
            errors.append('[%s] has no start check: the first section proves the state the plan starts '
                          'from with an expect-screen' % first)
        for _, w in all_words:
            if not w:
                continue
            if w[0].lower() == 'expect-screen':
                break
            if w[0].lower() in WRITE_OPS:
                errors.append('%s comes before the first expect-screen: prove the start state before '
                              'anything is written' % ' '.join(w[:3]))
                break

    # real-time capture words (analoghealth realtime-capture): caught here, not mid-run
    for name, w in all_words:
        if not w or w[0].lower() != 'capture':
            continue
        for x in w[2:]:
            lx = x.lower()
            if lx.startswith('realtime') and lx not in ('realtime', 'realtime=noclock'):
                errors.append('[%s] %s: give realtime or realtime=noclock' % (name, x))
            elif lx.startswith('rt='):
                try:
                    b = int(lx[3:], 16)
                except ValueError:
                    b = -1
                if not 0xF8 <= b <= 0xFF:
                    errors.append('[%s] %s: give rt=XX, a real-time byte F8-FF in hex (FA start, FB continue, '
                                  'FC stop)' % (name, x))
                elif b == 0xF8 and 'realtime=noclock' in [y.lower() for y in w[2:]]:
                    errors.append('[%s] rt=F8 asks for clock, which realtime=noclock drops' % name)

    # 2. what each section proves; [on fail] sections come last and only read
    readouts = [i for i, (name, _) in enumerate(steps) if on_fail(name)]
    if readouts and readouts != list(range(len(steps) - len(readouts), len(steps))):
        errors.append('[%s] comes after an [on fail] section: those come last' % next(
            steps[i][0] for i in range(readouts[0], len(steps)) if i not in readouts))
    if readouts and readouts[0] == 0:
        errors.append('[%s] is the first section: an [on fail] section reads after the steps before it'
                      % steps[0][0])
    for i in readouts:
        name, lines = steps[i]
        bad = sorted({words(l)[0].lower() for l in lines if words(l) and words(l)[0].lower() not in READOUT_OPS})
        if bad:
            errors.append('[%s] has %s: an [on fail] section reads only (%s)'
                          % (name, ', '.join(bad), ', '.join(READOUT_OPS)))
    if readouts and readouts[0] > 0:
        flags.append('%s run only after a failure: a passing emulator run never runs them, so a control that '
                     'fails before them shows they work' % ', '.join('[%s]' % steps[i][0] for i in readouts))
    for i, (name, lines) in enumerate(steps):
        if i == 0:
            proves.append((name, 'start'))
            continue
        if i in readouts:
            proves.append((name, 'readout'))
            continue
        if plansections.kind(name) == 'always':
            proves.append((name, 'cleanup'))
            continue
        kind = proves_of(lines)
        if flash_only and not kind:
            kind = 'evidence'
        proves.append((name, kind or '?'))
        has = any(is_assert(words(l)) for l in lines)
        if not kind:
            errors.append('[%s] says nothing about what it proves: add `say proves KIND: how` (KIND is '
                          '%s)' % (name, ', '.join(PROVES)))
        elif kind not in PROVES:
            errors.append('[%s] proves %r: KIND is one of %s' % (name, kind, ', '.join(PROVES)))
        elif kind in ('set-and-kept', 'works') and not has:
            errors.append('[%s] says it proves %s but has no machine assertion (expect-screen, '
                          'capture any/none, audio-compare, audio-dropouts, stats, ping, expect-mods, expect-status, '
                          'expect-mods-file): a shot alone is '
                          'judged by eye, so mark it evidence or add a check' % (name, kind))
        elif kind == 'evidence' and not flash_only:
            flags.append('[%s] judged by eye (evidence: shots only)' % name)

    # 3. a check right after the plan's own save
    for name, lines in steps:
        saved = None
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op == 'save-project' and len(w) > 2:
                saved = w[2]
            elif op == 'expect-screen' and saved:
                flags.append('[%s] expect-screen %s follows save-project %r with only menu steps between: '
                             'if its rows show that name, it passes on a copy of any project; prove content '
                             'the setup produced (e.g. a new project\'s title row)' % (name, w[1], saved))
                saved = None
            elif op not in LOOK_OPS:
                saved = None

    # 4. references: missing, or comparing blank rows
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if len(w) > 1 and w[0].lower() == 'expect-screen':
                p = ref_path(refs, w[1])
                span, cols = rows_of(w), span_of(w, 'cols')
                if not os.path.isfile(p):
                    flags.append('[%s] reference %s not recorded yet (record_refs in the emulator)'
                                 % (name, os.path.basename(p)))
                elif (span or cols) and blank_rows(p, span, cols):
                    flags.append('[%s] expect-screen %s %s compares a blank area: it passes on any '
                                 'screen that is blank there' % (name, w[1], ' '.join(
                                     x for x in w[2:] if x.startswith(('rows=', 'cols=')))))

    # 5. the build: a flash names the OS it goes over; remote keys need a remote-key path; Rytm hits
    if flash and not os_file:
        errors.append('the plan flashes %s and names no OS it flashes over: add os = FILE (the OS on the unit '
                      'before the flash; its emulator pass is of that transition, booted on that file)'
                      % os.path.basename(flash))
    if flash and stock:
        bad = sorted({w[0].lower() for _, w in all_words if w and w[0].lower() in KEY_OPS + ('dump', 'peek-set', 'stats')})
        if bad:
            errors.append('the plan flashes the stock OS and then uses %s: stock has no remote keys or '
                          'reads; flash a build with analoghealth, or a remote-only build' % ', '.join(bad))
    # 5b. Drive Loader steps (modsteps.py): parse, none after a stock flash, expect-mods after a reboot
    if any(w and w[0].lower() in modsteps.OPS for _, w in all_words):
        e, f = modsteps.plan_rules(steps, stock_flash=bool(flash and stock),
                                   here=here or (os.path.dirname(refs) if refs else '.'), unit=unit)
        errors += e
        flags += f
    if not flash and any(w and w[0].lower() in KEY_OPS + ('dump', 'peek-set') for _, w in all_words):
        flags.append('key or dump steps on the OS the unit has: check with unit_state that it has a '
                     'remote-key path (analoghealth or a remote-only build)')
    if unit == 'rytm':
        for name, w in all_words:
            if len(w) > 2 and w[0].lower() == 'note':
                try:
                    n = int(w[2], 0)
                except ValueError:
                    continue
                if not 0 <= n <= 11:
                    flags.append('[%s] note %s: the Rytm starts a track only from notes 0-11 on its auto '
                                 'channel, so this plays nothing' % (name, w[2]))

    # 6. contrasts: each names a start the unit has, once; the start check has one
    seen = {}
    for name, start, why in contrasts:
        if not start or start not in starts:
            errors.append('[%s] say contrast %s: the %s emulator starts are %s' % (
                name, start or '(none named)', unit, ', '.join(starts)))
        elif start in seen and seen[start] != name:
            errors.append('[%s] and [%s] both name contrast %s: a run from one start stops in one section'
                          % (seen[start], name, start))
        else:
            seen.setdefault(start, name)
        if start and not why:
            errors.append('[%s] say contrast %s: say why it stops there (`say contrast %s: why`)'
                          % (name, start, start))
    if steps and not flash:                  # a flash plan starts on the OS before its flash
        first = steps[0][0]
        if not any(n == first for n, _, _ in contrasts):
            if len(starts) > 1:
                errors.append('[%s] has no contrast: name a start from which the start check stops the run '
                              '(`say contrast START: why`; starts: %s), so it is seen to fail'
                              % (first, ', '.join(starts)))
            else:
                flags.append('[%s] start check never seen to fail (no contrast; the %s emulator has only '
                             'the fresh start)' % (first, unit))
        for (name, kind) in proves[1:]:
            if kind in ('set-and-kept', 'works') and not any(n == name for n, _, _ in contrasts):
                flags.append('[%s] never seen to fail: no `say contrast` start stops the run there' % name)

    # 7. listening steps
    for name, lines in steps:
        seen_check = False
        for l in lines:
            w = words(l)
            if not w:
                continue
            if w[0].lower() == 'expect-screen':
                seen_check = True
            elif w[0].lower() == 'listen':
                text = l.strip()[len(w[0]):].strip()
                if not listen_parts(text):
                    errors.append('[%s] listen needs three parts: what to hear, then `allowed:` what %s may '
                                  'do by hand (or nothing), then `needs:` the audible precondition'
                                  % (name, 'the person'))
                if not seen_check:
                    errors.append('[%s] listen has no expect-screen before it in its section: prove its '
                                  'precondition (e.g. the play indicator) on screen first' % name)
    # 8. "SAVE ... BEFORE LOADING?" is always answered NO: a plan names that check save-before-load*
    for name, lines in steps:
        pending = None
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op == 'expect-screen' and len(w) > 1 and 'save-before-load' in w[1].lower():
                pending = w[1]
            elif pending and op in ('tap', 'keys'):
                first = (w[1].split(',')[0] if len(w) > 1 else '').upper()
                if first != 'NO':
                    errors.append('[%s] after expect-screen %s the plan presses %s: "SAVE ... BEFORE LOADING?" '
                                  'is always answered NO' % (name, pending, first or '?'))
                pending = None
    return dict(errors=errors, flags=flags, proves=proves, contrasts=contrasts)


def shared_refs(infos):
    """Plans given together that compare the same reference file -> error lines. Recording one
    plan's references would change the other's, and its pass would no longer count."""
    seen, out = {}, []
    for info in infos:
        for _, lines in info['steps']:
            for l in lines:
                w = words(l)
                if len(w) > 1 and w[0].lower() == 'expect-screen':
                    p = os.path.normcase(os.path.abspath(ref_path(info['refs'], w[1])))
                    other = seen.setdefault(p, info['name'])
                    if other != info['name']:
                        out.append('%s and %s both compare %s: give each plan its own references'
                                   % (other, info['name'], os.path.basename(p)))
    return sorted(set(out))


def boot_state(steps, left=()):
    """What a plan leaves changed that the next boot reads, folded over its steps from `left`
    (what earlier plans of the same run left): '/mods/active' after a mods-active until a
    `mods-active restore`; '~T NAME in /mods' after a mods-put until its mods-remove; and
    'SETTINGS: WHAT' after a `say settings-changed: WHAT` until a `say settings-back` (SETTINGS
    are changed by keys, which say nothing a checker can read, so the plan says so). -> sorted
    list. A cached flash gate counts only where this is empty (proposed F3a)."""
    state = set(left)
    for _, lines in steps:
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            if op == 'mods-active':
                if len(w) == 2 and w[1].lower() == 'restore':
                    state.discard('/mods/active')
                else:
                    state.add('/mods/active')
            elif op == 'mods-put' and len(w) > 1:
                state.add('%s in /mods' % w[1].strip('/'))
            elif op == 'mods-remove' and len(w) > 1:
                state.discard('%s in /mods' % w[1].strip('/'))
            elif op == 'say' and len(w) > 1:
                kind = w[1].lower().rstrip(':')
                if kind == 'settings-changed':
                    what = l.split(':', 1)[1].strip() if ':' in l else ' '.join(w[2:])
                    state.add('SETTINGS: %s' % (what or 'changed'))
                elif kind == 'settings-back':
                    state = {x for x in state if not x.startswith('SETTINGS:')}
    return sorted(state)


def go_lines(result):
    """What a go request says about a plan's checks: the sections by kind, and the flags."""
    by = {}
    for name, kind in result['proves']:
        by.setdefault(kind, []).append(name)
    out = ['  proves: ' + '; '.join('%s: %s' % (k, ', '.join('[%s]' % n for n in by[k]))
                                    for k in ('start',) + PROVES + ('readout',) if k in by)] if by else []
    out += ['  contrast: from %s it stops in [%s] (%s)' % (start, name, why)
            for name, start, why in result.get('contrasts') or []]
    return out + ['  CHECK: ' + f for f in result['flags']]
