"""elkbench daemon: the one owner of the Elektron units' test toolchain on this PC.

Every MCP client session reaches it through its own small launcher (launcher.py, an MCP stdio
server); the daemon runs once per PC, so one process owns each MIDI port, the Overbridge
connection and the audio interface at a time. It wraps the existing tools without changing
them: analogrun.py / testplan.py (analoghealth), elkflash, the bundled audio scripts (audio/:
asio_*, audiocheck.py), obtr.py and elklock.

Rules it enforces:
- every unit-touching tool refuses unless the calling session holds the unit's elklock claim
  (Overbridge Total Recall: all three units, since the Engine is shared); emulator and offline
  tools need none;
- writes on a unit go through analogrun, so a local write policy installed for analoghealth
  (writepolicy.py) applies; with require_write_policy, hardware tools refuse without one;
  files land in the unit's own evidence folder;
- emulator first: a hardware plan or flash needs a passing emulator run of the same steps,
  reference screens and OS file, recorded by this daemon;
- one go per run: a hardware plan, flash or recall restore needs an approval token, which only
  a click on a dialog on this PC's desktop creates (approve_plan); each item is used once;
- release writes the elklock handoff note and a row in the unit's runs\\test-log.md, and asks
  for the stock OS back first;
- never restarts Overbridge, never breaks a claim, never power-cycles a unit;
- keeps the PC from sleeping while a unit is claimed, a run or emulator is going or a go is
  being asked (keep_awake), so a run or a remote session isn't cut off halfway.

Stdlib only. Windows and Linux (no Overbridge Total Recall on Linux: there is no Engine).

    python daemon.py              (started by launcher.py; one per PC)
    python daemon.py --check      (exit 0: this code imports and reads the config)
"""
import base64
import ctypes as C
import hashlib
import itertools
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import batch
import handover
import plansections
import secondtry
import headroom
import plancheck
import modsteps
import ownerclear
import emuruntime
import failtypes
import flashsettle

WINDOWS = os.name == 'nt'
if WINDOWS:
    import ctypes.wintypes as W

VERSION = 1
HERE = os.path.dirname(os.path.abspath(__file__))
FLASHSETTLE = os.path.join(HERE, 'flashsettle.py')
FAILTYPES = os.path.join(HERE, 'failtypes.py')   # testplan types a failed plan with it (summary.json)
# Windows: %LOCALAPPDATA%\elkbench holds both; Linux: XDG state and config folders
STATE = os.environ.get('ELKBENCH_DIR') or os.path.join(
    os.environ.get('LOCALAPPDATA') if WINDOWS else
    os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state'), 'elkbench')
CONFIG = os.environ.get('ELKBENCH_CONFIG') or (os.path.join(STATE, 'config.toml') if WINDOWS else os.path.join(
    os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'), 'elkbench', 'config.toml'))
NOWIN = {'creationflags': 0x08000000} if WINDOWS else {}     # CREATE_NO_WINDOW
EXE = '.exe' if WINDOWS else ''
PLAN_FORMATS = ('1', plansections.FORMAT)   # `format = N` in a plan; none means 1, 2 has optional sections
APPROVAL_TTL = 2 * 3600
UNDRIVEN_LINE = 'nothing was sent to it under this claim (no step, plan, flash, data call or screenshot), so it is left as found'
# how a go request is put to the person in a chat (decided 2026-12-21): never the full text
SHORT_REQUEST = ('a short request (the unit, each flash with its build and sha256, the write targets, '
                 'SETTINGS changes, anything done by hand and the named gaps), with the full text at most '
                 'as a linked file saved unchanged in the run folder, never printed into the chat')
DIALOG_TIMEOUT = 30 * 60
SNAPSHOT_DAYS, SNAPSHOT_MAX = 7, 20             # setup snapshots: unused days, how many at most
OB_CHANNELS = ('Main L', 'Main R', 'Track 1 L', 'Track 1 R', 'Track 2 L', 'Track 2 R', 'Track 3 L',
               'Track 3 R', 'Track 4 L', 'Track 4 R', 'Input L', 'Input R')   # the Digitone's Overbridge order
DIGI_PARALLEL_MAX = 3                          # digiemu runs one batch may have going at once
# An emulator's working copies in a batch or session emulator folder (its SD card, ~0.9 GB, its
# flash, the snapshot it resumed or saved): they go once the emulator is done with them and, from a
# run that did not pass, after EMU_COPY_DAYS; logs, screenshots and recordings beside them stay
EMU_COPIES = ('card.img', 'card.img.bak', 'flash.img', 'start.snap', 'setup.snap', 'start.snap.tmp',
              'setup.snap.tmp')
EMU_COPY_DAYS = 2
# Session emulator folders (one per session and unit) go whole once no emulator runs in them and their
# session's client has exited, or when more than EMU_KEEP of them are idle (the newest stay, so a
# session can restart from its flash or card as left); emulator flash logs are copied to the evidence
EMU_KEEP = 4
EMU_SWEEP_SECS = 600                            # how often the daemon sweeps them
DIGI_SNAPSHOT_MAX = 10                          # digiemu setup snapshots kept (a machine and its +Drive)
DIGI_SAVE_WAIT = 180                            # s digiemu has to save and store a setup snapshot
AUDIO_WAIT_EMULATOR = 0.5                       # s an emulator twin waits for `wait N audio`
POWER_OFF_WAIT = 60                             # s analog-emu has to save and exit at a power-cycle
POWER_OFF_MARK = 'power off: working state saved'    # its log line after a power-off save
# in the binary of an analog-emu that has --power-off (the line above is put together at run time)
POWER_OFF_BUILD_MARK = b'power off: no --card, nothing kept'
# Emulator timing: analog-emu's DTEMU_TIMING (unit = sampled unit timing, exact = every block costed)
# and, on the Rytm, the Sidecar Pi's always-on Overbridge stream (rytm --usb-overbridge): the unit's
# CPU readings are all taken behind it, and core 0.10/0.11's memcpy/memset wrappers only cost what
# they cost on the unit with it on. Runs with timing on take analoghealth stats after boot settles
# and fail at cpu_fail % or more, pass with a risk warning above cpu_warn % ([emulator] in config.toml).
TIMING_MODES = ('off', 'unit', 'exact')
TIMING_OPTS = ('timing', 'stream', 'cpu_gate', 'cpu_warn', 'cpu_fail')
TIMING_DEFAULTS = dict(cpu_warn=90.0, cpu_fail=95.0, cpu_settle=90, cpu_readings=4, cpu_gap=5.0, cpu_quiet=10.0,
                       stream_at=9.0)
STREAM_MARK = 'usb overbridge: USB CONFIG = OVERBRIDGE'   # analog-emu's line at the switch
STREAM_WAIT = 60                                # s of emulated time it may take after stream_at
TIMING_BUILD_MARK = b'DTEMU_TIMING'             # in the binary of an analog-emu with unit timing
STATS_LINE = re.compile(r'second (\d+): CPU ([\d.]+) %, DSP ([\d.]+) %')


def truth(v, what):
    """A yes/no option from a call (bool), a plan setting or config.toml (yes, no, true, false, on, off)."""
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in ('yes', 'true', 'on', '1'):
        return True
    if t in ('no', 'false', 'off', '0'):
        return False
    raise Refused('%s is yes or no, not %r' % (what, v))


def emu_timing(unit, a, plan=None, conf=None):
    """The timing an emulator start runs with: the call's `timing` / `stream` / `cpu_gate` /
    `cpu_warn` / `cpu_fail`, else the plan's settings (timing =, stream =, cpu-gate =), else
    config.toml's [emulator] table. -> None when none of them names a timing: the emulator starts
    as it always did (DTEMU_TIMING left as the daemon's own environment has it). Else dict(mode,
    stream, gate, warn, fail, settle, readings, gap, stream_at). `off` runs without DTEMU_TIMING
    even when the daemon's environment sets it. The stream defaults on with timing on the Rytm
    (the unit's readings are taken behind the Sidecar's stream) and is the Rytm's only."""
    conf = EMU_CONF if conf is None else conf
    plan = plan or {}

    def pick(key, plan_key=None):
        """-> (value, named): named when the call or the plan gave it (config.toml's values are
        defaults: one that does not fit this unit or mode is left aside, never refused)."""
        if a.get(key) is not None:
            return a[key], True
        if plan.get(plan_key or key) is not None:
            return plan[plan_key or key], True
        return conf.get(key), False
    mode, named = pick('timing')
    if (UNITS.get(unit) or {}).get('emulator') in ('digiemu', 'fwcheck'):
        if named:
            raise Refused('timing is analog-emu\'s (Rytm, A4): the %s\'s emulator has none' % unit)
        return None                         # config.toml's timing is for the analog-emu units
    if mode is None:
        named = [k for k in ('stream', 'cpu_gate', 'cpu_warn', 'cpu_fail') if a.get(k) is not None]
        named += [k for k in ('stream', 'cpu-gate') if plan.get(k) is not None]
        if named:
            raise Refused('%s goes with timing (unit or exact): name timing too' % ', '.join(named))
        return None
    mode = str(mode).strip().lower()
    if mode not in TIMING_MODES:
        raise Refused('timing is %s, not %r' % (', '.join(TIMING_MODES), mode))
    stream, named = pick('stream')
    stream = truth(stream, 'stream') if stream is not None else True
    if named and stream and mode == 'off':
        raise Refused('stream = yes needs timing unit or exact: the stream is there for unit-like CPU readings')
    if named and stream and unit != 'rytm':
        raise Refused('the Overbridge stream (the Sidecar Pi\'s, rytm --usb-overbridge) is the Rytm\'s only: '
                      'stream = no for the %s' % unit)
    stream = stream and unit == 'rytm' and mode != 'off'
    gate, named = pick('cpu_gate', 'cpu-gate')
    gate = truth(gate, 'cpu_gate') if gate is not None else True
    if named and gate and mode == 'off':
        raise Refused('the CPU gate reads unit-like CPU: it needs timing unit or exact')
    gate = gate and mode != 'off'

    def num(k, f):
        v = pick(k)[0]
        return f(TIMING_DEFAULTS[k] if v is None else v)
    try:
        warn, fail = num('cpu_warn', float), num('cpu_fail', float)
        settle, readings, gap = num('cpu_settle', int), num('cpu_readings', int), num('cpu_gap', float)
        stream_at, quiet = num('stream_at', float), num('cpu_quiet', float)
    except (TypeError, ValueError) as e:
        raise Refused('a CPU gate number does not read: %s' % e)
    if not 0 < warn < fail <= 100:
        raise Refused('cpu_warn (%g) must be under cpu_fail (%g), both 0-100 %%' % (warn, fail))
    if readings < 1 or settle < 0 or gap < 0 or stream_at < 0 or quiet < 0:
        raise Refused('cpu_readings at least 1; cpu_settle, cpu_gap, cpu_quiet and stream_at not negative')
    return dict(mode=mode, stream=stream, gate=gate, warn=warn, fail=fail, settle=settle,
                readings=readings, gap=gap, quiet=quiet, stream_at=stream_at)


def timing_env(t, environ):
    """The environment an emulator with timing t starts in: None (inherit) without a timing."""
    if t is None:
        return None
    env = dict(environ)
    if t['mode'] == 'off':
        env.pop('DTEMU_TIMING', None)
    else:
        env['DTEMU_TIMING'] = t['mode']
    return env


def timing_args(t):
    """analog-emu arguments for timing t: the Sidecar's Overbridge stream from stream_at s on."""
    return ['--usb-overbridge', '%g' % t['stream_at']] if t and t['stream'] else []


def timing_same(t, u):
    """Whether two timings start the same emulator (mode and stream; the gate's numbers aside)."""
    pick = lambda x: (x['mode'], x['stream'], x['stream_at']) if x else None
    return pick(t) == pick(u)


def timing_label(t):
    if t is None:
        return 'timing not set (the daemon\'s environment)'
    return 'timing %s, %s' % (t['mode'], 'Overbridge stream on (the Sidecar\'s, from %g s)' % t['stream_at']
                              if t['stream'] else 'no Overbridge stream')


def stats_readings(text, settle=0):
    """analoghealth `stats` lines in text -> [(second, cpu, dsp)] at or after second `settle`."""
    return [(int(m.group(1)), float(m.group(2)), float(m.group(3))) for m in STATS_LINE.finditer(text)
            if int(m.group(1)) >= settle]


def cpu_verdict(readings, warn, fail):
    """The CPU gate on readings [(second, cpu, dsp)]: its highest CPU against the thresholds.
    -> (verdict, line): verdict 'pass', 'risk' (above warn, under fail: passes with a warning),
    'fail' (fail or more) or 'not read' (no readings: fails, never passes)."""
    if not readings:
        return 'not read', ('cpu gate: FAIL, not read: no analoghealth stats after boot settled '
                            '(a build without analoghealth cannot be gated; cpu_gate = no runs it without)')
    top = max(r[1] for r in readings)
    verdict = 'fail' if top >= fail else 'risk' if top > warn else 'pass'
    head = {'pass': 'PASS', 'risk': 'PASS with a margin risk', 'fail': 'FAIL'}[verdict]
    return verdict, 'cpu gate: %s, CPU max %.1f %% (fails at %g %% or more, risk above %g %%); readings: %s' % (
        head, top, fail, warn, ', '.join('s%d %.1f/%.1f' % r for r in readings))


DIGIEMU_OFF_WAIT = 60                            # s digiemu has for its power-off save
DIGIEMU_UP_WAIT = 300                            # s its boot on that card may take (cold boot, intro, settle)
GATE_PLANS_MAX = 16                             # plans one gate batch may take
KNOWN_STARTS = ('a fresh emulator', 'a setup snapshot')    # pass starts a gate batch may keep
# Built-in starts (proposal B): a hardware plan's go needs a run from each of these the unit has
# (in the starts folder), which passes or stops where the plan's `say contrast` says. A unit whose
# release empties its test slots (`clear_at_release`) is never found with them full, but always
# the way a release leaves it: its plans run from `testslot-cleared` instead of `occupied`.
REQUIRED_STARTS = ('dirty', 'occupied')
REQUIRED_STARTS_CLEARED = ('dirty', 'testslot-cleared')
STATUS_WAIT, STATUS_WAIT_MAX = 300, 600     # s that status run_id waits for a run to end
# s a flash job may take before elkbench kills it (and its elklock run): a backstop for a tool
# stuck in a MIDI call. A unit flashes in 22-70 s, digiemu's reboot wait is 400 s.
FLASH_JOB_LIMIT = {'hardware': 600, 'emulator': 900}
# A unit that stalled on its restart after a flash commit: elkflash exits 5 (it stayed on USB
# 45 s after the commit, and every MIDI call to it blocks; stock A4 1.56 can do this, 2 of ~30
# flashes it ran). The new OS is written. elklock marks the unit and refuses everything but
# elkflash usb-cycle; the flash's stall branch asks for a power cycle by hand, watches the unit
# leave USB and come back, and reads it back. Nothing is reflashed.
STALL_EXIT = 5
# s after the commit elkbench waits for a unit whose flash did not end cleanly, before it reads the OS at the
# end of the wait (flashsettle.py); the emulator restarts sooner
FLASH_SETTLE = {'hardware': flashsettle.LIMIT, 'emulator': 180.0}
STALL_SEEN_WAIT = 90        # s after the person's "done" for usb-cycle to see the unit back on USB
STALL_WATCH_LIMIT = 4 * 3600  # s usb-cycle watches at most (the person may be away)
STALL_STATS_GAP = 30        # s between the two stats reads of an analoghealth build (TSG 3c)
# Programs that open MIDI ports beside elkbench's tools (WQL LIKE patterns on the process image
# name); config.toml `midi_clients` replaces them. On 2026-11-05 a flash through the Sidecar Pi
# with Transfer open (and the Overbridge Engine running) left Windows MIDI stuck: every later
# open of the port hung until the Pi-to-PC cable was replugged.
MIDI_CLIENTS = ('Transfer.exe', 'Overbridge%')
MIDISRV = 'midisrv.exe'                     # the Windows MIDI Services service
IDLE_EXIT = 30 * 60
# What the units are; config.toml can override any key, and adds where evidence goes.
UNIT_FACTS = {
    'rytm': dict(port='Analog Rytm', emu='rytm-emu usb out,rytm-emu usb in', emu_exe='rytm' + EXE,
                 asio='Elektron Analog Rytm MKII', engine='Analog Rytm', runner=True, stock=[], no_stats=[],
                 din=None, drive=True, mods=True),  # drive: its +Drive sample store by samplegate (drive_items);
                                                     # mods: the Drive Loader's /mods route (modsgate, modsteps.py)
    'a4': dict(port='Analog Four', emu='a4-emu usb out,a4-emu usb in', emu_exe='a4' + EXE,
               asio='Elektron Analog Four MKII', engine='Analog Four', runner=True, stock=[], no_stats=[],
               din=None, mods=True),             # mods: no +Drive file system; the A4 Drive Loader keeps
                                                 # /mods in its own sector store, served by the same route
    'digitone': dict(port='Digitone', emu='digiemu', asio='Elektron Digitone', engine='Digitone',
                     runner='digirun', stock=[], no_stats=[], din=None,   # digirun: steps and screens, no plans
                     emulator='digiemu'),              # digiemu over TCP; without a build, emu.fwcheck
    # Untested on hardware. digirun drives it as it does the Digitone, and digiemu runs it over
    # TCP the same way (it needs a digiemu that resolves the Digitakt mk1 1.54 USB symbols).
    # flash_chunk: in digiemu, OS 1.54 halts during an upgrade sent in elkflash's default 30 KB
    # chunks (the OS stops before committing it) and finishes with 4 KB ones, so
    # every Digitakt flash, emulator and hardware, sends 4 KB chunks. digihealth turns encoders
    # on the Digitone only; no Overbridge audio name or Total Recall.
    'digitakt': dict(port='Digitakt', emu='digiemu', asio=None, engine=None, runner='digirun', stock=[],
                     no_stats=[], din=None, emulator='digiemu', no_steps=['turn'], flash_chunk=4096,
                     no_emu_audio='its digiemu stream was silent with notes playing, and its Overbridge '
                                  'channels are not the Digitone\'s twelve'),
}
DATA_OPS = ('ls', 'get', 'put', 'clear', 'roundtrip', 'text')
# Digitone (digirun) steps that do not exist: no key-driven kit save, as a test project there is
# marked by its pattern A01, not a kit. send and save-project ask the write policy as analogrun does.
# capture and ping need a digirun that has them (digihealth's runner-capture-ping, merged with the
# key-session reopen in branch digirun-reopen-capture-ping); an older one lacks them, and then they
# are refused here too. din is its --din option (send/capture ... din).
DIGI_NO_STEPS = {'save-kit', 'spp'}       # digirun has no spp
DIGI_NEWER_STEPS = {'capture': '    capture FILE', 'ping': '    ping ',    # step -> its line in digirun's help
                    'din': "'--din'"}                                       # option -> its argparse name


def digirun_lacks():
    """The DIGI_NEWER_STEPS this digihealth's digirun.py does not have (all, without one)."""
    try:
        with open(os.path.join(DIGIHEALTH or '', 'tools', 'digirun.py'), encoding='utf-8', errors='replace') as fh:
            text = fh.read()
    except OSError:
        return set(DIGI_NEWER_STEPS)
    return {k for k, line in DIGI_NEWER_STEPS.items() if line not in text}


def emulated_units():
    """The units the emulator tool can start: analog-emu's (emu_exe) and digiemu's."""
    return [n for n, u in UNITS.items() if u.get('emu_exe') or u.get('emulator') == 'digiemu']


def chunk_args(unit):
    """elkflash's --chunk-size for `unit`, when its facts set one (flash_chunk)."""
    n = (UNITS.get(unit) or {}).get('flash_chunk')
    return ['--chunk-size', str(int(n))] if n else []


def port_args(unit):
    """['--port', NAME] for analogrun/testplan on hardware when the unit's port is set (config or
    ELKBENCH_<UNIT>_PORT) to other than its built-in name; else [], so a plan's own `port =` and the
    runner's default stay as they were."""
    port = (UNITS.get(unit) or {}).get('port')
    return ['--port', port] if port and port != UNIT_FACTS[unit]['port'] else []


def unit_where(unit):
    """elkflash's port arguments for the unit on USB."""
    return ['--port', UNITS[unit]['port']]


def where_args(addr):
    """elkflash's port arguments for an emulator address: tcp:HOST:PORT, or its loopback pair 'in,out'."""
    if addr.startswith('tcp:') or ',' not in addr:
        return ['--port', addr]
    i, o = addr.split(',', 1)
    return ['--in-port', i.strip(), '--out-port', o.strip()]


def no_steps(unit):
    """The steps `unit`'s runner lacks: digirun's gaps, and any the unit's facts add."""
    u = UNITS.get(unit) or {}
    return (((DIGI_NO_STEPS | digirun_lacks()) & STEP_OPS if u.get('runner') == 'digirun' else set())
            | set(u.get('no_steps') or ()))


def need_dinprobe():
    if not DINPROBE or not os.path.isfile(DINPROBE):
        raise Refused('these steps use DIN MIDI, and this analoghealth has no tools/dinprobe.py: DIN steps need '
                      'an analoghealth whose analogrun probes the interfaces (--din-probe)')


def din_refusal(unit):
    """Why `unit`'s runner cannot take DIN steps (send/capture ... din), or None when it can:
    analogrun (Rytm, A4) always, digirun (Digitone, Digitakt) when its digirun.py has --din."""
    runner = (UNITS.get(unit) or {}).get('runner')
    if runner is True or runner == 'digirun' and 'din' not in digirun_lacks():
        return None
    if runner == 'digirun':
        return ('DIN steps (send/capture ... din) on the %s need a digirun.py with --din (tools.digihealth)'
                % unit)
    return 'DIN steps (send/capture ... din) have no runner on the %s' % unit


STEP_OPS = {'tap', 'hold', 'release', 'keys', 'turn', 'shot', 'cc', 'nrpn', 'note', 'bend', 'at', 'pc', 'spp',
            'wait', 'stats', 'dump', 'send', 'capture', 'ping', 'save-project', 'save-kit', 'say'}


SHORT_SEND_OPS = ('cc', 'nrpn', 'note', 'bend', 'at', 'pc')     # analogrun's short-message steps
# reads the steps tool runs besides analogrun's own steps (each read-only on the unit): `version` is
# analogrun's ping (product and OS), `data ls PATH` the data tool's ls, the rest Drive Loader steps
# (modsteps) run through modsgate as in a plan. Every other mods, telos or data step stays refused.
READ_TELOS = ('info', 'list')
READ_MODS_OPS = ('expect-mods', 'expect-status', 'expect-mods-file')
READ_STEPS = ('version', 'data ls PATH', 'telos info', 'telos list') + READ_MODS_OPS


def read_step(w):
    """A steps line's words -> 'version', 'data' or 'mods' when it is one of READ_STEPS, else None."""
    op = w[0].lower() if w else ''
    if op == 'version' and len(w) == 1:
        return 'version'
    if op == 'data' and len(w) == 3 and w[1].lower() == 'ls':
        return 'data'
    if op == 'telos' and len(w) > 1 and w[1].lower() in READ_TELOS:
        return 'mods'
    if op in READ_MODS_OPS:
        return 'mods'
    return None


def din_steps(lines):
    """The steps among `lines` that use the unit's DIN MIDI (a trailing din): send, capture, and
    analogrun's cc/nrpn/note/bend/at."""
    out = []
    for l in lines:
        w = shlex.split(l, comments=True)
        if w and w[-1].lower() == 'din' and (w[0].lower() == 'send' and len(w) > 2 or
                                             w[0].lower() == 'capture' and len(w) > 3 or
                                             w[0].lower() in SHORT_SEND_OPS and len(w) > 3):
            out.append(l)
    return out


def hand_steps(steps):
    """What an emulator run of a plan leaves untested: its `listen` and `replug-usb` steps (the
    person, by hand) and its `(hardware)` sections -> lines naming them, for run results and the
    go request."""
    out = []
    for name, lines in steps:
        if name.endswith('(hardware)'):
            out.append('[%s] (hardware section)' % name)
            continue
        for l in lines:
            w = shlex.split(l, comments=True)
            if w and w[0].lower() == 'listen':
                out.append('[%s] listen %s' % (name, ' '.join(w[1:])))
            elif is_replug_usb(l):
                out.append('[%s] replug-usb (%s)' % (name, REPLUG_EMULATOR))
    return out


def is_audio_wait(line):
    """`wait N audio`: a wait that only lets the unit make sound (a recording, a tone, a
    listening pause). The runner reads the first number and waits N s in full; an emulator
    twin shortens it, since the emulator makes no voice sound to wait for."""
    w = shlex.split(line, comments=True)
    return len(w) == 3 and w[0].lower() == 'wait' and w[2].lower() == 'audio'


def audio_waits(steps):
    """-> lines naming every `wait N audio` of a plan, for run results and the go request."""
    return ['[%s] %s' % (name, l.split('#')[0].strip()) for name, lines in steps for l in lines
            if is_audio_wait(l)]


def emulator_steps(steps):
    """The steps an emulator twin runs: each `wait N audio` becomes a short wait. The pass key
    is still made from the steps as written, so the hardware run waits in full."""
    short = lambda l: 'wait %g  # elkbench: %s, short in the emulator' % (
        AUDIO_WAIT_EMULATOR, l.split('#')[0].strip()) if is_audio_wait(l) else l
    return [(name, [short(l) for l in lines]) for name, lines in steps]


def is_power_cycle(line):
    """`power-cycle`: the unit is switched off and on again. In the emulator, elkbench quits
    analog-emu started with --power-off (the OS runs its power-fail save and the card image is
    written), then cold-boots it on that card; on the unit, the run waits until the person has
    done it by hand and said so. testplan never sees the step: elkbench runs the plan in parts."""
    w = shlex.split(line, comments=True)
    return bool(w) and w[0].lower() == 'power-cycle'


def power_cycles(steps):
    """-> lines naming every `power-cycle` step of a plan, for run results and the go request."""
    return ['[%s] power-cycle' % name for name, lines in steps for l in lines if is_power_cycle(l)]


# what an emulator run does at a `replug-usb` step (analog-emu has no USB detach while it runs)
REPLUG_EMULATOR = ('USB replug by hand; not tested in the emulator: its run only reconnects to the same '
                   'emulator, not restarted')


def is_replug_usb(line):
    """`replug-usb`: the person unplugs the unit's USB cable and plugs it in again, by hand; the
    unit keeps running (not a power cycle: nothing is assumed lost from its RAM). elkbench runs the
    plan in parts around it: the part before ends (its runner process, so the MIDI port is
    closed), the run waits until the person says it is done (listen_done), then waits for the
    port to answer a ping and starts the next part on a fresh connection. In the emulator there
    is no replug (analog-emu has no USB detach while it runs): the next part reconnects to the
    same emulator, which goes on running. testplan never sees the step. A line that starts with
    it and goes on after ';' counts too, so the plan check refuses it (not a line of its own)."""
    w = shlex.split(line.split(';')[0], comments=True)
    return bool(w) and w[0].lower() == 'replug-usb'


def replugs(steps):
    """-> lines naming every `replug-usb` step of a plan, for run results and the go request."""
    return ['[%s] replug-usb' % name for name, lines in steps for l in lines if is_replug_usb(l)]


USB_AUDIO_MAX = 600                     # s: the longest `usb-audio play`
USB_AUDIO_LOG = ('usb audio: play', 'usb audio: stop', 'usb audio: streaming', 'usb audio: not played')


def is_usb_audio_play(line):
    """`usb-audio play SECS`: a computer plays SECS s of audio to the unit's class-compliant USB
    audio device (USB CONFIG = USB AUDIO/MIDI; the Rytm's "Speakers", interface 1 alternate setting
    1, OUT 0x03 with feedback 0x82), then closes it (alternate setting 0). elkbench runs the plan in
    parts around it, as at a replug. In the emulator, analog-emu's class-compliant host plays silence
    for SECS s of emulated time (stdin `usb-audio play SECS`; the emulator starts with
    --usb-audio-idle, so nothing plays outside these steps); on the unit, the person plays audio from
    the computer by hand and says when it is done. The plan switches USB CONFIG itself (keys, as on
    the unit); the emulator's host follows the switch. A line that starts with it counts too, so the
    plan check refuses a malformed one."""
    w = shlex.split(line.split(';')[0], comments=True)
    return len(w) >= 2 and w[0].lower() == 'usb-audio' and w[1].lower() == 'play'


def usb_audio_secs(line):
    """`usb-audio play SECS` -> SECS (a number 1..USB_AUDIO_MAX), or None when it does not read so."""
    w = shlex.split(line, comments=True)
    try:
        v = float(w[2]) if len(w) == 3 else None
    except ValueError:
        return None
    return v if v is not None and 1 <= v <= USB_AUDIO_MAX else None


def usb_audio_plays(steps):
    """-> lines naming every `usb-audio play` step of a plan, for run results and the go request."""
    return ['[%s] %s' % (name, l.split('#')[0].strip()) for name, lines in steps for l in lines
            if is_usb_audio_play(l)]


def flash_expected_os(image):
    """The OS version `image` reports once it runs: the `version` an elekloader build writes
    beside it (X.syx.json), else the OSn.nn in a stock file's name; None when unknown."""
    try:
        with open(image + '.json', encoding='utf-8') as fh:
            v = json.load(fh).get('version')
        if v:
            return str(v)
    except (OSError, ValueError, AttributeError):
        pass
    m = re.search(r'OS[ _-]?(\d+\.\d+)', os.path.basename(image), re.I)
    return m.group(1) if m else None


def flash_os_check(lines, image):
    """After elkflash passed: its `back after N s: NAME, OS X` line against the version `image`
    should report. elkflash passes when the device answers again, on whatever OS, so a new OS
    that does not boot (an analog-emu that refuses the image keeps the old one) passed as a
    flash (URB1, 2026-11-23). -> (0 or 1, a line for the result)."""
    want = flash_expected_os(image)
    back = next((l for l in reversed(lines) if re.search(r'back after .*, OS \S+\s*$', l)), None)
    got = re.search(r', OS (\S+)\s*$', back).group(1) if back else None
    if not want:
        return 0, 'OS version not checked: no %s.json version or OSn.nn in its name' % os.path.basename(image)
    if got != want:
        return 1, 'fail: the flash came back on OS %s, not %s: the flashed OS is not running' % (
            got or '(none reported)', want)
    return 0, 'OS %s after the flash, as expected' % want


def boot_from_flash(e):
    """After a flash into an analog-emu: its command line drops the OS file it was started with.
    analog-emu boots a FIRMWARE it is given and the OS in --flash only when given none, so a
    power cycle on the start's command line cold-booted the old OS again, while the flash (and
    ping's version) said the new one: a DLA1 -> DLB2 flash, then a power cycle, ran DLA1's image
    (2026-11-06, drive-loader-run). -> True when the command line changed."""
    # 'boot_os', not 'firmware': a digiemu entry's 'firmware' is the folder its reboots read, and the
    # flash paths copy the flashed file into any entry that has one
    fw = e.get('boot_os')
    e['boot_os'] = None
    cmd = e.get('cmd')
    if not fw or not cmd or fw not in cmd[1:]:
        return False
    i = cmd.index(fw, 1)
    e['cmd'] = cmd[:i] + cmd[i + 1:]
    return True


def is_stage_step(line):
    """A step elkbench runs itself between parts of a plan: `power-cycle`, `replug-usb`,
    `usb-audio play SECS`, or a
    Drive Loader step (modsteps.py: mods-put, mods-active, expect-mods, expect-status, mods-remove,
    mods-clear-refused, mods-backup, telos, mods-plant-armed, expect-mods-file), or a scripted
    runtime step in the emulator (emuruntime.py: runtime-start, runtime-wait)."""
    return is_power_cycle(line) or is_replug_usb(line) or is_usb_audio_play(line) or \
        modsteps.is_mods_step(line) or emuruntime.is_runtime_step(line)


def stage_steps(steps):
    """-> the plan's stage steps (is_stage_step) in order, one per gap between its parts."""
    return [l for _, lines in steps for l in lines if is_stage_step(l)]


def stage_parts(steps):
    """power_cycle_parts, split at every stage step (power cycles, USB replugs and mods steps)."""
    return power_cycle_parts(steps, is_stage_step)


def power_cycle_parts(steps, split=None):
    """A plan's sections -> its parts between `power-cycle` steps (a list of section lists, one
    more than there are power cycles; the first may be empty). A section a power cycle splits
    goes on in the next part as 'NAME, after the power cycle'. `split` (stage_parts) splits at
    other steps too."""
    split = split or is_power_cycle
    parts, cur = [], []
    for name, lines in steps:
        body, piece = [], name
        for l in lines:
            if split(l):
                if any(x.strip() and not x.strip().startswith('#') for x in body):
                    cur.append((piece, body))
                parts.append(cur)
                cur, body, piece = [], [], name + (', after the power cycle' if is_power_cycle(l) else
                                                   ', after the USB replug' if is_replug_usb(l) else
                                                   ', after %s' % l.split('#')[0].strip()[:40])
            else:
                body.append(l)
        if any(x.strip() and not x.strip().startswith('#') for x in body) or piece == name:
            cur.append((piece, body))
    parts.append(cur)
    return parts


def saved_slots(steps):
    """The project slots a plan saves into (save-project N ...): the only saved projects an
    emulator run of it may change."""
    out = set()
    for _, lines in steps:
        for l in lines:
            w = shlex.split(l, comments=True)
            if len(w) > 1 and w[0].lower() == 'save-project' and w[1].isdigit():
                out.add(int(w[1]))
    return out


TEST_SLOTS = range(121, 129)            # the project slots tests may write (TSG 3)


def stock_write_slots(spec):
    """A plan's `writes = SLOTS` header (decided 2026-11-11) -> the set of test slots (121-128)
    stock itself may write during the plan, such as the slot a load job saves a new project
    into; ValueError for anything else."""
    out = set()
    for part in str(spec or '').split(','):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r'(\d+)(?:\s*-\s*(\d+))?', part)
        if not m:
            raise ValueError('writes = takes slot numbers or ranges such as 128 or 121-124, not %r' % part)
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if lo > hi or lo not in TEST_SLOTS or hi not in TEST_SLOTS:
            raise ValueError('writes = %s: only the test slots %d-%d' % (part, TEST_SLOTS[0], TEST_SLOTS[-1]))
        out.update(range(lo, hi + 1))
    return out


def plan_slots(info):
    """The saved projects an emulator run of a plan may change: the slots it saves into
    (save-project N) and the ones its `writes =` header lets stock write."""
    return saved_slots(info['steps']) | set(info.get('stock_writes') or ())


def guards_projects(unit):
    """Whether an emulator run of a plan on `unit` reads its saved projects before and after:
    every unit with a runner. The data store RPC is the same on the Rytm, A4, Digitone and
    Digitakt, so analogrun's `data ls` and `data get` read them all."""
    return bool(UNITS.get(unit, {}).get('runner'))


def slot_numbers(spec):
    """A unit's `clear_at_release` setting -> sorted project slot numbers: a list of numbers, or
    text such as '121-128' or '121-124, 127'."""
    if not spec:
        return []
    out = set()
    for part in ([spec] if isinstance(spec, int) else spec if isinstance(spec, list) else str(spec).split(',')):
        part = str(part).strip()
        m = re.fullmatch(r'(\d+)(?:\s*-\s*(\d+))?', part)
        if not m:
            raise SystemExit('config.toml: clear_at_release takes slot numbers or ranges such as 121-128, not %r'
                             % part)
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        out.update(range(lo, hi + 1))
    return sorted(out)


DRIVE_NAME = re.compile(r'~T [A-Z0-9 +\-=&/#@?%$~]{1,12}')   # a ~T name, at most 15 characters


MODS_DEPTH = 3                            # ~T folders below /mods the Drive Loader takes
MODS_FOLDER = re.compile(r'~T [A-Z0-9 +\-=&#@?%$~]{1,12}')            # a ~T folder below /mods
MODS_FILE = re.compile(r'~T [A-Za-z0-9 +\-=&#@?%$~._]{1,55}\.elemod')  # a ~T mod file below them


def mods_item(path):
    """A /mods item a run creates and its release removes (drive_items): `~T` folders 1 to 3 deep,
    the last of which may be a `~T ...elemod` file, as the write policy allows them
    (check_mods_path, check_mods_dir). -> its path below /mods, or None."""
    parts = path.split('/')
    if len(parts) < 3 or parts[:2] != ['', 'mods']:
        return None
    below = parts[2:]
    if below[-1].endswith('.elemod'):
        stem = below[-1][:-len('.elemod')]
        folders, ok = below[:-1], bool(MODS_FILE.fullmatch(below[-1])) and len(below) > 1 and \
            not stem[3:].startswith('.') and not stem.endswith('.') and '..' not in stem
    else:
        folders, ok = below, True
    if not ok or not folders or len(folders) > MODS_DEPTH or \
            not all(MODS_FOLDER.fullmatch(f) for f in folders):
        return None
    return '/'.join(below)


def clear_items(a):
    """approval_text / approve_plan `clear_slots` -> {unit: how many clears}: a unit named twice may have
    its test slots emptied twice. Refused for a unit whose config names no test slots."""
    out = {}
    for u in a.get('clear_slots') or []:
        if u not in UNITS:
            raise Refused('clear_slots: unknown unit %r' % (u,))
        if not clears_at_release(u):
            raise Refused('clear_slots: the %s has no clear_at_release slots in config.toml' % u)
        out[u] = out.get(u, 0) + 1
    return out


def drive_items(a):
    """approval_text / approve_plan `drive_items` -> {unit: [path, ...]}: the +Drive folders and
    files a run creates on each unit and its release removes (owner, 2026-11-07: no shared +Drive
    fixtures; a run uploads its own ~T items and its release removes them, as it clears the test
    slots). Each is `/~T NAME` at the sample store's root (samplegate), or a `~T` folder or file
    below /mods, 1 to 3 folders deep (modsgate; owner 2026-11-08). Refused for anything else."""
    out = {}
    for d in a.get('drive_items') or []:
        u, path = (d or {}).get('unit'), ((d or {}).get('path') or '').rstrip('/')
        if u not in UNITS:
            raise Refused('drive_items: unknown unit %r' % u)
        if path.startswith('/mods/') or path == '/mods':
            if not UNITS[u].get('mods'):
                raise Refused('drive_items: the %s has no Drive Loader /mods here (the Rytm and the A4 do)' % u)
            if not MODSGATE:
                raise Refused('drive_items: tools.modsgate is not set in config.toml, so the release '
                              'could not remove /mods items')
            if mods_item(path) is None:
                raise Refused('drive_items: %r is not a /mods test item: "~T NAME" folders 1 to %d deep '
                              '(A-Z, 0-9, space, at most 15 characters), the last one may be a '
                              '"~T name.elemod" file; the release removes it with the ~T items it holds'
                              % (path, MODS_DEPTH))
        else:
            if not UNITS[u].get('drive'):
                raise Refused('drive_items: %r: the %s has no +Drive sample tool here (only the Rytm); its '
                              'Drive Loader items are /mods items' % (path, u))
            if not SAMPLEGATE:
                raise Refused('drive_items: tools.samplegate is not set in config.toml, so the release '
                              'could not remove them')
            name = path[1:] if path.startswith('/') else ''
            if not DRIVE_NAME.fullmatch(name) or '/' in name:
                raise Refused('drive_items: %r is not a +Drive root item named "~T NAME" (one level, A-Z, '
                              '0-9, space, at most 15 characters): the release removes root items with all '
                              'they hold' % path)
        if path not in out.setdefault(u, []):
            out[u].append(path)
    return out


MODS_LIST_TRUST = 254                     # a /mods listing this long may be cut (the policy's)


def claim_mods_items(u):
    """What the current claim of `u` made in /mods and has not removed, from the write policy's
    manifest (<elklock DIR>\\manifests\\<claim nonce>.json, written by modsgate before each put):
    -> ([its top ~T folders, each removed with the ~T items it holds], [its files at the top])."""
    nonce = (elklock.holder(u) or {}).get('nonce')
    if not nonce:
        return [], []
    try:
        with open(os.path.join(elklock.DIR, 'manifests', '%s.json' % nonce), encoding='utf-8') as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return [], []
    live = lambda d: sorted(k for k, v in (d or {}).items() if not (v or {}).get('removed'))  # noqa: E731
    folders = ['/mods/' + k for k in live(m.get('folders')) if '/' not in k and mods_item('/mods/' + k)]
    files = ['/mods/' + k for k in live(m.get('files')) if '/' not in k]
    return folders, files


def mods_rows(ls_text):
    """modsgate `ls` output ('NAME/ SIZE' for a folder, 'NAME SIZE' for a file) -> [(name, is_folder)]."""
    out = []
    for line in ls_text.splitlines():
        w = line.rstrip().rsplit(' ', 1)
        if len(w) == 2 and w[1].isdigit() and w[0]:
            out.append((w[0][:-1], True) if w[0].endswith('/') else (w[0], False))
    return out


TELOS_ENTRY = re.compile(r'ENTRY \d+ flags=(\d+) state=(\d+) code=(\d+) size=(\d+) crc=\w+ name=(.*)\|title=')
# mods steps with no TELOS equivalent on a protocol-2 loader (no /mods route), and what to use instead
NO_TELOS = {
    'mods-put': 'telos put FILE [on] (the library is flat: no ~T folders)',
    'mods-remove': 'telos delete NAME',
    'mods-active': 'telos set NAME on|off (SET checks and writes /mods/active itself, in no order of yours)',
    'mods-clear-refused': 'telos delete NAME expect=IN_USE (there is no Data RPC Clear)',
    'mods-plant-armed': 'nothing: no TELOS command writes /mods/.armed',
}


def telos_rows(out):
    """modsgate `telos list` output -> {name: (flags, state, code, size)} (strings)."""
    ents = {}
    for l in (out or '').splitlines():
        m = TELOS_ENTRY.match(l.strip())
        if m:
            ents[m.group(5)] = m.group(1, 2, 3, 4)
    return ents


def active_lines(body):
    """/mods/active's mod lines (not blank, not a # comment), in order."""
    text = (body or b'').decode('latin-1')
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith('#')]


def active_name(line):
    """An active line's entry name: `<path> CRC` (LIBRARY.md: `.lib/<name>.elemod CRC`; a route-era line
    may name a pointer path) -> its last path part, the CRC dropped."""
    head = line.rsplit(' ', 1)[0] if re.search(r' [0-9A-Fa-f]{1,8}$', line) else line
    return head.rsplit('/', 1)[-1]


def route_saved(path):
    """A /mods/active saved over the route (a file, or None when there was none) -> the dict
    telos_restore takes: the ~T entries its lines name are the ones to have on; the owner's lines are
    kept to report against, never set."""
    body = b''
    if path:
        with open(path, 'rb') as fh:
            body = fh.read()
    names = [active_name(l) for l in active_lines(body)]
    return dict(active=path, on=[n for n in names if n.startswith('~T ')], route=True,
                owner_on=[n for n in names if not n.startswith('~T ')])


def route_saved_check(saved, now, back, set_text, missing, ents):
    """telos_restore's verdict for an active saved over the route, read now by TELOS READ: the ~T
    names in it, in order, must be the saved file's (no byte compare: the loader rewrites active on
    its move off ekFS and on each SET). The owner's lines may differ; they are reported, not failed.
    -> (ok, line)"""
    names = [active_name(l) for l in active_lines(now)]
    t_now = [n for n in names if n.startswith('~T ')]
    o_now = [n for n in names if not n.startswith('~T ')]
    t_want, o_want = saved.get('on') or [], saved.get('owner_on') or []
    head = ('/mods/active was saved over the route (%s) and set back over TELOS (protocol 2): %s'
            % (saved.get('active') or 'there was none', set_text))
    if t_now != t_want or missing:
        return False, ('%s, but its ~T lines read back %s, not %s%s (%s)' % (
            head, ', '.join(t_now) or 'none', ', '.join(t_want) or 'none',
            '; on before and no longer listed: %s' % ', '.join(missing) if missing else '', back))
    owner = ''
    if o_now != o_want:
        owner = ('; the owner\'s lines differ, left as the loader has them (never set by a run): saved %s, now %s'
                 % (', '.join(o_want) or 'none', ', '.join(o_now) or 'none'))
    return True, '%s; read back: ~T lines as saved (%s)%s (%s)' % (head, ', '.join(t_want) or 'none', owner, back)


def claim_mods_files_under(u, folder):
    """The live files the current claim's manifest holds below /mods/<folder> (rel paths)."""
    nonce = (elklock.holder(u) or {}).get('nonce')
    if not nonce:
        return []
    try:
        with open(os.path.join(elklock.DIR, 'manifests', '%s.json' % nonce), encoding='utf-8') as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return []
    return sorted(k for k, v in (m.get('files') or {}).items()
                  if k.startswith(folder + '/') and not (v or {}).get('removed'))


def modsgate_args(gate, u, port):
    """-> modsgate's command line up to the op: the unit's port and, for a unit other than the
    Rytm (modsgate's default), --unit, so the write policy records in the manifest of the claim of
    THAT unit (an A4 run's /mods items are released with the A4's claim)."""
    return [sys.executable, gate] + (['--unit', u] if u != 'rytm' else []) + ['--port', port]


def drive_put_args(w):
    """`drive-put WAV PATH [gap=MS]` (analogrun's background +Drive upload) -> (WAV, PATH)."""
    a = [x for x in w[1:] if '=' not in x]
    if len(a) != 2 or not a[1].startswith('/'):
        raise Refused('drive-put WAV PATH [gap=MS]: a WAV and an absolute +Drive file path, not %r'
                      % ' '.join(w))
    return a[0], a[1]


def drive_rows(ls_text):
    """samplegate `ls` output ('D NAME SIZE' / 'F NAME SIZE' rows) -> [(name, is_folder)]."""
    out = []
    for line in ls_text.splitlines():
        w = line.rstrip().split(' ')
        if len(w) >= 3 and len(w[0]) == 1 and w[0].isalpha() and w[-1].isdigit():
            out.append((' '.join(w[1:-1]), w[0].upper() == 'D'))
    return out


def clears_at_release(unit):
    """Release empties `unit`'s test slots: it sets clear_at_release and has a data store runner
    (analogrun on the Rytm and A4; digirun lists and analogrun's `data` erases on the Digitone and
    Digitakt, as the data tool does)."""
    u = UNITS.get(unit) or {}
    return bool(u.get('clear_at_release')) and u.get('runner') in (True, 'digirun')


def occupied_slots(ls_text):
    """`analogrun data ls /projects` (or digirun's, the same rows) output -> the slot numbers
    that hold a project."""
    return {int(m.group(2)) for m in re.finditer(r'^(.*?)\s+id\s+(\d+)\s+\d+ B(.*)$', ls_text, re.M)
            if 'no valid data' not in m.group(3)}


def slot_text(slots):
    """[121, 122, ..., 128, 130] -> '121-128, 130'."""
    out, run = [], []
    for n in sorted(slots):
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            out.append('%d-%d' % (run[0], run[-1]) if len(run) > 1 else str(run[0]))
        run = [n]
    if run:
        out.append('%d-%d' % (run[0], run[-1]) if len(run) > 1 else str(run[0]))
    return ', '.join(out)


def unit_starts(unit):
    """-> {start: its start plan, or None for `fresh`} that this unit's emulator runs from:
    `fresh` (a fresh emulator, the card as shipped) and the start plans in STARTS/<unit>/."""
    out = {'fresh': None}
    folder = os.path.join(STARTS, unit)
    if os.path.isdir(folder):
        for f in sorted(os.listdir(folder)):
            if f.endswith('.txt') and f[:-4] != 'fresh':
                out[f[:-4].lower()] = os.path.join(folder, f)
    return out


def start_data(text, here, start):
    """`data = OP PATH [FILE]; ...` in a start file -> [(op, path, file or None)]: data store
    steps run on the emulator before the start's own sections. `clear PATH` empties a slot,
    `put PATH FILE` writes an object saved by `data get` (FILE relative to the start file)."""
    out = []
    for part in text.split(';'):
        try:
            w = shlex.split(part)
        except ValueError as e:
            raise Refused('start %s: data step %r does not parse (%s)' % (start, part.strip(), e))
        if not w:
            continue
        op = w[0].lower()
        if op == 'clear' and len(w) == 2 and w[1].startswith('/'):
            out.append(('clear', w[1], None))
        elif op == 'put' and len(w) in (3, 4) and w[1].startswith('/'):
            f = os.path.normpath(w[2] if os.path.isabs(w[2]) else os.path.join(here, w[2]))
            if not os.path.isfile(f):
                raise Refused('start %s: data put %s: no file %s' % (start, w[1], f))
            # an optional fourth word names the slot: the write policy wants a `~T ` name on an empty slot
            out.append(('put', w[1], f, w[3]) if len(w) == 4 else ('put', w[1], f))
        else:
            raise Refused('start %s: data step %r is `clear PATH` or `put PATH FILE [NAME]` (PATH a data '
                          'store path starting with \'/\')' % (start, part.strip()))
    return out


def start_chain(unit, start, seen=()):
    """-> [(start, start file, data steps)] that build the built-in start `start`, its bases
    first. A start file may build on another start of the same unit (`base = START`: that start
    first, on the same emulator) and run data store steps (`data = ...`, see start_data) after
    its base and before its own sections, so a start can reach states the front panel cannot
    (a project loaded from a test slot that was then cleared, as a run's backup and clear leaves it)."""
    have = unit_starts(unit)
    if not have.get(start):
        raise Refused('the %s has no built-in start %r (starts: %s)' % (unit, start, ', '.join(sorted(have))))
    if start in seen:
        raise Refused('built-in start %s builds on itself (base = ... %s)' % (start, ' -> '.join(seen + (start,))))
    path = have[start]
    runner()
    try:
        settings, _ = testplan.parse(path)
    except (ValueError, OSError) as e:
        raise Refused('built-in start %s does not parse: %s' % (start, e))
    if settings.get('unit', 'rytm') != unit:
        raise Refused('built-in start %s is for unit %s, not %s' % (start, settings.get('unit', 'rytm'), unit))
    base = (settings.get('base') or '').strip().lower()
    chain = start_chain(unit, base, seen + (start,)) if base and base != 'fresh' else []
    return chain + [(start, path, start_data(settings.get('data') or '', os.path.dirname(path), start))]


def required_starts(unit):
    """The built-in starts every hardware plan of this unit runs from (where the unit has them)."""
    return REQUIRED_STARTS_CLEARED if UNITS.get(unit, {}).get('clear_at_release') else REQUIRED_STARTS


def starts_needed(info):
    """-> {start: the section a run from it must stop in, or None: it must pass} for a hardware
    plan: the required starts its unit has (not for a plan that flashes), and every start its
    contrasts name."""
    have = unit_starts(info['unit'])
    stops = plancheck.expected_stops(info['steps'])
    # a plan that flashes starts on the OS before its flash (often stock, with no remote keys to
    # build a start with), and the flash itself is gated as a transition: only its own contrasts
    want = {} if info.get('flash') else {st: stops.get(st) for st in required_starts(info['unit']) if st in have}
    want.update(stops)
    if info.get('home') and want.get(info['home'], 0) is None:
        del want[info['home']]           # the plan's own run starts there: its pass covers it
    return want


def screen_wait_lines(summs, most=20):
    """-> one line per timed expect-screen match in a plan run's summaries (analoghealth's
    summary.json `screen_waits`: ms from the check's start, and from the end of the step
    before it, such as a save's YES tap), at most `most`; none from an older analoghealth."""
    waits = [w for sm in summs for w in sm.get('screen_waits') or []]
    lines = ['screen wait [%s] %s: %d ms%s' % (
        w.get('step'), w.get('ref'), w.get('ms', 0), '' if w.get('since_step_before_ms') is None
        else ' (%d ms after the step before ended)' % w['since_step_before_ms']) for w in waits[:most]]
    if len(waits) > most:
        lines.append('(%d more screen waits in summary.json)' % (len(waits) - most))
    return lines


def start_verdict(expect, rc, run_dir):
    """-> (as expected, line) for a run from a start: it passes, or it stops in the section
    `expect` (its first failure there, not earlier)."""
    summ = read_json(os.path.join(run_dir, 'summary.json'), {}) if run_dir else {}
    first = next((x for x in summ.get('steps') or [] if x.get('result') == 'FAIL'), None)
    if not summ:
        return False, 'no verdict from the run (exit %d)' % rc
    if expect is None:
        if rc == 0 and summ.get('pass'):
            return True, 'passed'
        return False, 'stopped in [%s]: %s' % (first['step'], first.get('detail', '')) if first else 'failed'
    if not first:
        return False, 'passed, so [%s] cannot tell this start apart: its contrast is not seen to fail' % expect
    if first['step'] != expect:
        return False, 'stopped in [%s] before [%s] (%s): the contrast never reached its section' % (
            first['step'], expect, first.get('detail', ''))
    return True, 'stopped in [%s] as its contrast says: %s' % (expect, first.get('detail', ''))


def start_run_verdict(expect, passed, summs):
    """-> (as expected, line) for a run_plan start run in parts (summs: each part's summary, in
    order): it passes, or its first failure is in section `expect` (or that section's part after
    a power cycle or mods step)."""
    first = next((x for sm in summs for x in sm.get('steps') or [] if x.get('result') == 'FAIL'), None)
    if expect is None:
        if passed:
            return True, 'passed'
        return False, 'stopped in [%s]: %s' % (first['step'], first.get('detail', '')) if first else \
            'failed before any part gave a verdict (the start or a step between parts)'
    if not first:
        return False, ('passed, so [%s] cannot tell this start apart: its contrast is not seen to fail' % expect
                       if passed else 'failed with no step failure in a part: the start or a step between parts')
    name = first['step']
    if name != expect and not name.startswith(expect + ', after'):
        return False, 'stopped in [%s] before [%s] (%s): the contrast never reached its section' % (
            name, expect, first.get('detail', ''))
    return True, 'stopped in [%s] as its contrast says: %s' % (expect, first.get('detail', ''))


def project_changes(before, after, allowed):
    """{slot: (name, sha256)} before and after a run -> lines naming every saved project that
    was added, removed or changed outside `allowed`."""
    out = []
    for n in sorted(set(before) | set(after)):
        if n in allowed or before.get(n) == after.get(n):
            continue
        b, a = before.get(n), after.get(n)
        out.append('project %d %s' % (n, 'added (%r)' % a[0] if not b else 'removed (was %r)' % b[0]
                                      if not a else 'renamed %r -> %r' % (b[0], a[0]) if a[0] != b[0]
                                      else 'changed (%r)' % a[0]))
    return out


def run_files(run_dir, limit=24):
    """The screenshots and other pictures a run saved, by name, in the order they were saved."""
    try:
        names = [n for n in os.listdir(run_dir) if n.lower().endswith('.png')]
    except OSError:
        return []
    names.sort(key=lambda n: os.path.getmtime(os.path.join(run_dir, n)))
    return names[:limit] + (['(%d more)' % (len(names) - limit)] if len(names) > limit else [])


def load_config(path=CONFIG):
    """config.toml (see config.example.toml); every key is optional. Tools left out are off and
    their MCP tools say so; evidence defaults to Documents\\elkbench\\<unit>."""
    import tomllib
    try:
        with open(path, 'rb') as fh:
            c = tomllib.load(fh)
    except FileNotFoundError:
        c = {}
    t = c.get('tools', {})
    root = c.get('evidence_root') or os.path.join(os.path.expanduser('~'), 'Documents', 'elkbench')
    units = {}
    for name, facts in UNIT_FACTS.items():
        u = dict(facts, **c.get('units', {}).get(name, {}))
        # the unit's MIDI port on hardware: ELKBENCH_<UNIT>_PORT, else units.<unit>.port (a unit
        # reached through a MIDI host such as Sidecar has that host's port name)
        u['port'] = os.environ.get('ELKBENCH_%s_PORT' % name.upper()) or u['port']
        u.setdefault('evidence', os.path.join(root, name, 'runs'))
        u.setdefault('refs', os.path.join(root, name, 'refs'))
        # test slots the release empties (backed up first), so every run finds them empty
        u['clear_at_release'] = slot_numbers(u.get('clear_at_release'))
        units[name] = u
    # analoghealth's local write policy (its writepolicy.py): ANALOGHEALTH_POLICY, else policy.py
    # in its config folder
    policy = os.environ.get('ANALOGHEALTH_POLICY') if 'ANALOGHEALTH_POLICY' in os.environ else \
        os.path.join(os.environ.get('LOCALAPPDATA', '') if WINDOWS else
                     os.path.join(os.path.expanduser('~'), '.config'), 'analoghealth', 'policy.py')
    return dict(
        person=c.get('person') or 'the person at this PC',
        elklock=t.get('elklock') or os.path.join(HERE, 'elklock', 'elklock.py'),
        analoghealth=t.get('analoghealth'), digihealth=t.get('digihealth'), samplegate=t.get('samplegate'),
        modsgate=t.get('modsgate'), modsgate_elekloader=t.get('modsgate_elekloader'),
        analog_emu=t.get('analog_emu'), digiemu=t.get('digiemu'), digiemu_python=t.get('digiemu_python') or [sys.executable], elkflash=t.get('elkflash'), usb_audio=t.get('usb_audio') or os.path.join(HERE, 'audio'),
        obtr=os.path.join(HERE, 'obtr.py'), audio_python=t.get('audio_python') or [sys.executable],
        approval_fallback=c.get('approval_fallback') or 'popup',
        batch_slots=int(c.get('batch_max_emulators') or batch.SLOTS_DEFAULT),
        headroom=headroom.Limits.from_config(c),
        headroom_wait=float((c.get('emulator_headroom') or {}).get('start_wait_secs', 120)),
        write_policy=(policy or '(ANALOGHEALTH_POLICY is empty)') if c.get('require_write_policy') else None,
        handover_on_units=c.get('handover_on_units') is True,
        second_try_on_units=c.get('second_try_on_units') is True,
        plan_sections_on_units=c.get('plan_sections_on_units') is True,
        late_flash_passes=c.get('late_flash_passes', True) is not False,
        starts=c.get('starts') or os.path.join(HERE, 'starts'),
        keep_awake=c.get('keep_awake', True) is not False,
        midi_clients=tuple(c['midi_clients']) if 'midi_clients' in c else MIDI_CLIENTS,
        emulator=dict(c.get('emulator') or {}),
        # where the bulky folders go (the emulators' card copies, setup snapshots); default in STATE
        emulators_dir=c.get('emulators_dir') or os.path.join(STATE, 'emulators'),
        snapshots_dir=c.get('snapshots_dir') or os.path.join(STATE, 'snapshots'),
        emulator_keep=max(int(c['emulator_keep']), 0) if 'emulator_keep' in c else EMU_KEEP,
        units=units)


CFG = load_config()
UNITS = CFG['units']
EMUS, SNAPS = CFG['emulators_dir'], CFG['snapshots_dir']
PERSON = CFG['person']
HANDOVER_ON_UNITS = CFG['handover_on_units']     # a go may allow handovers (handover.py); off: a unit run stops as always
SECOND_TRY_ON_UNITS = CFG['second_try_on_units']   # second tries, holds and the rescue of failed flashes (secondtry.py)
PLAN_SECTIONS_ON_UNITS = CFG['plan_sections_on_units']   # independent, always and recover sections (plansections.py)
LATE_FLASH_PASSES = CFG['late_flash_passes']     # a flash that timed out passes once the flashed OS is read back twice
# what the person does at a hardware run's replug-usb step: unit, then ' (n of m)' or ''
REPLUG_HAND = ('replug the %s\'s USB cable by hand%s (a USB replug, not a power cycle: leave the unit '
               'switched on): unplug the USB cable, wait 5 s, plug it in again')
REPLUG_WAIT = 90                                # s for the port to answer a ping after a replug
# what the person does at a hardware run's power-cycle step: unit, then ' (n of m)' or ''
# what the person does at a hardware run's usb-audio play step: unit, seconds, then ' (n of m)' or ''
USB_AUDIO_HAND = ('on the computer the %s is cabled to by USB (USB CONFIG is USB AUDIO/MIDI now), play about %g s '
                  'of audio to its playback device (the Rytm\'s "Speakers" / Analog Rytm MKII output)%s, then stop '
                  'and close the player; touch nothing on the unit')
POWER_CYCLE_HAND = ('power cycle the %s%s by hand: switch it off, wait 10 s, switch it on, and let it '
                    'boot to its start screen; nothing is sent to it meanwhile')
# what the person does at a flash's stall branch: unit, then the file flashed
STALL_HAND = ('the %s stalled on its restart after flashing %s: the new OS is written, and nothing can read '
              'it over MIDI now. First read its screen by eye and say in the thread what it shows (expected: '
              'SUCCESS! REBOOTING) and the time. Then power cycle it by hand: switch it off, wait 10 s, switch '
              'it on, and let it boot to its start screen. Nothing is reflashed')
# what the person does after a flash that was sent whole, when the unit gives no OS: unit, then the file
CYCLE_HAND = ('the %s was sent all of %s and gives no OS since: power cycle it by hand (switch it off, wait 10 s, switch '
              'it on, let it boot to its start screen). Say in the thread what its screen showed before. Its OS is '
              'then read twice; nothing is reflashed')
FALLBACK = CFG['approval_fallback']       # when the client cannot show the prompt: popup, thread or both
if FALLBACK not in ('popup', 'thread', 'both'):
    raise SystemExit('config.toml: approval_fallback must be popup, thread or both, not %r' % FALLBACK)
ELKLOCK = CFG['elklock']
ANALOGHEALTH = CFG['analoghealth']
RUNNER = os.path.join(ANALOGHEALTH, 'tools', 'analogrun.py') if ANALOGHEALTH else None
# analoghealth's DIN probe (tools/dinprobe.py): analogrun --din-probe uses it at the first din step
DINPROBE = os.path.join(ANALOGHEALTH, 'tools', 'dinprobe.py') if ANALOGHEALTH else None
DIGIHEALTH = CFG['digihealth']            # a digihealth tree with tools/digirun.py (Digitone)
SAMPLEGATE = CFG['samplegate']            # samplegate.py: the Rytm's +Drive sample store (drive_items)
MODSGATE = CFG['modsgate']                # modsgate.py: the Drive Loader's /mods (Rytm, A4; drive_items)
MODSGATE_ELEKLOADER = CFG['modsgate_elekloader']   # the elekloader tree modsgate runs (ELEKLOADER)
EMU_CONF = CFG['emulator']                # [emulator]: timing, stream, the CPU gate's numbers
ANALOG_EMU = CFG['analog_emu']            # folder with analog-emu's rytm.exe and a4.exe
DIGIEMU = CFG['digiemu']                  # a digiemu checkout (emu.fwcheck)
DIGIEMU_PY = CFG['digiemu_python']        # its Python; ['wsl', '~/venv/bin/python'] runs it in WSL
ELKFLASH = CFG['elkflash']                # a checkout to run `-m elkflash` in, or None: installed
USB_AUDIO = CFG['usb_audio']
OBTR = CFG['obtr']
AUDIO_PY = CFG['audio_python']            # a Python with numpy + scipy
WRITE_POLICY = CFG['write_policy']      # must exist before hardware calls, or None
MIDI_CLIENT_NAMES = CFG['midi_clients']
STARTS = CFG['starts']                    # <folder>/<unit>/<start>.txt: the built-in emulator starts
batch.set_slots(CFG['batch_slots'])      # emulators all batches on this PC may run at once
HEADROOM = CFG['headroom']               # headroom.Limits, or None: no CPU/RAM check before starts
batch.HEADROOM = HEADROOM                # each batch run waits for it too

sys.path[:0] = [os.path.dirname(ELKLOCK)] + ([os.path.join(ANALOGHEALTH, 'tools')] if ANALOGHEALTH else [])
import elklock    # noqa: E402
testplan = None


class Path(str):
    """A local path in a command that may run in WSL (digiemu_cmd converts it)."""


def need(value, key, what):
    """A tool that is not configured turns its MCP tools off."""
    if not value or not os.path.exists(value):
        raise Refused('%s is off: set tools.%s in %s' % (what, key, CONFIG))
    return value


def runner():
    global testplan
    need(ANALOGHEALTH, 'analoghealth', 'the test runner (analoghealth)')
    if testplan is None:
        import testplan as tp
        testplan = tp
    return RUNNER


class Refused(Exception):
    """A call the rules do not allow; its text is the reason, shown to the session."""


def reply_id(mid):
    """A chat message's id or link as the client knows it (any chat), or '' when it is not one:
    empty, spaced, or a bare word like "yes", which is an answer, not the reply's id."""
    mid = (mid or '').strip()
    return '' if not mid or re.search(r'\s', mid) or re.fullmatch(r'[A-Za-z]+', mid) else mid


def can_pause(unit):
    """Whether the unit's plans run in analogrun's process with runpause.py (Rytm, A4). digirun has
    no pause: a Digitone or Digitakt plan stops at its first failure, as always."""
    return (UNITS.get(unit) or {}).get('runner') is True


def handover_refusal(target):
    """Why no run on `target` may hand over here, or None."""
    if not ANALOGHEALTH or not os.path.isfile(os.path.join(ANALOGHEALTH, 'tools', 'runpause.py')):
        return 'handover needs an analoghealth with tools/runpause.py'
    if target == 'hardware' and not HANDOVER_ON_UNITS:
        return 'handovers on a unit are switched off here (handover_on_units in config.toml): a run stops at its ' \
            'first failure'
    return None


def sections_refusal(info):
    """Why a plan with optional sections (plansections.py) may not run on a unit here, or None."""
    if not plansections.used(info['steps']) or PLAN_SECTIONS_ON_UNITS:
        return None
    return '%s has %s: these sections are switched off on units here (plan_sections_on_units in config.toml), and the ' \
        'plan would not run as its emulator pass did' % (info['name'], ', '.join(
            '[%s]' % n for n, _ in info['steps'] if plansections.kind(n)))


def reads_only(steps):
    """Whether every step of a `;` list only reads the unit."""
    ops = {(p.split() or [''])[0].lower() for p in re.split(r'[;\n]', steps)} - {''}
    return bool(ops) and ops <= {'ping', 'stats', 'shot', 'wait', 'say', 'expect-screen'}


def second_try_refusal():
    """Why no unit run gets a second try, a hold or a rescued flash here, or None."""
    return None if SECOND_TRY_ON_UNITS else (
        'second tries and holds on a unit are switched off here (second_try_on_units in config.toml): a stopped run '
        'ends as always')


def flash_key(unit, digest, over=None):
    """The emulator pass key of a flash: `digest` (sha256 of the OS file) flashed over the OS
    `over` (sha256). Without over, the key passes had before it carried the OS flashed over."""
    return 'flash:%s:%s' % (unit, digest) + (':over:%s' % over if over else '')


# The version of the flash and boot checks a cached flash gate stands on (elkflash's commit ack,
# the reboot on the expected version, how elkbench reads them). Raise it only when that code
# changes: it is not the git HEAD, which would throw every cached gate away on any commit.
FLASH_GATE = 1


def fixed_key(unit, plan, digest, over):
    """The key of a cached flash gate (proposed F3a): `digest` flashed over `over` (sha256s), both
    fixed OS files of the unit (stock or its `rest`), by the plan whose pass key is `plan` (None:
    a bare flash). The pass stored under it carries the gate environment it ran in (gate_env),
    which has to match the one now for it to count."""
    return 'fixed:%s:%s:%s:over:%s' % (unit, plan or 'flash', digest, over)


_memo = {}


def sha256_memo(path):
    """sha256 of a file, kept while its size and time do not change (emulator cards are large)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    k = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    if k not in _memo:
        _memo[k] = sha256(path)
    return _memo[k]


def tree_sha(folder):
    """sha256 over a Python package's .py files (relative names and contents, in order)."""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in ('__pycache__', '.git', 'tests', 'test'))
        for f in sorted(files):
            if f.endswith('.py'):
                full = os.path.join(root, f)
                h.update(os.path.relpath(full, folder).replace(os.sep, '/').encode() + b'\0')
                h.update((sha256_memo(full) or '').encode() + b'\0')
    return h.hexdigest()


def elkflash_sha():
    """sha256 of the elkflash that flashes (tools.elkflash's package, else the installed one), or None."""
    folder = None
    if ELKFLASH:
        folder = os.path.join(ELKFLASH, 'elkflash')
        if not os.path.isdir(folder):
            folder = ELKFLASH
    else:
        try:
            import importlib.util
            spec = importlib.util.find_spec('elkflash')
            folder = spec and spec.submodule_search_locations and list(spec.submodule_search_locations)[0]
        except (ImportError, ValueError):
            folder = None
    return tree_sha(folder) if folder and os.path.isdir(folder) else None


def take_name(name):
    """A recall_take name as its file is called: a bare file name, .bin added."""
    if not name or re.search(r'[\\/:]', name):
        raise Refused('name is a bare file name')
    return name if name.endswith('.bin') else name + '.bin'


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for block in iter(lambda: fh.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def git_head(repo):
    """The commit a git checkout (or worktree) is on, read from its files: None if unknown."""
    try:
        git = os.path.join(repo, '.git')
        if os.path.isfile(git):                       # a worktree: .git names its git dir
            with open(git, encoding='utf-8') as fh:
                git = os.path.join(repo, fh.read().split('gitdir:', 1)[1].strip())
        common = git
        if os.path.isfile(os.path.join(git, 'commondir')):
            with open(os.path.join(git, 'commondir'), encoding='utf-8') as fh:
                common = os.path.join(git, fh.read().strip())
        with open(os.path.join(git, 'HEAD'), encoding='utf-8') as fh:
            head = fh.read().strip()
        if not head.startswith('ref:'):
            return head
        ref = head[4:].strip()
        for d in (git, common):
            if os.path.isfile(os.path.join(d, ref)):
                with open(os.path.join(d, ref), encoding='utf-8') as fh:
                    return fh.read().strip()
        with open(os.path.join(common, 'packed-refs'), encoding='utf-8') as fh:
            for line in fh:
                if line.rstrip().endswith(' ' + ref):
                    return line.split()[0]
    except (OSError, IndexError, TypeError):
        pass
    return None


def save_snapshot_now(e, snap):
    """`save` on the stdin of emulator `e` (from emulators or batch_emulator), then wait for its
    log to say the setup snapshot is saved: analog-emu writes snap['live']; digiemu stores the
    pair under snap['key'] in its home. -> whether it did."""
    if snap.get('digi'):
        done, failed, wait = 'setup snapshot %s stored' % snap['key'], ('NOT stored', 'save failed'), DIGI_SAVE_WAIT
    else:
        done, failed, wait = 'saved ' + snap['live'], (), 30
    proc = e['proc'] if isinstance(e, dict) else e
    try:
        proc.stdin.write(b'save\n')
        proc.stdin.flush()
    except (OSError, AttributeError):
        return False
    log = e['log'] if isinstance(e, dict) else snap['log']
    end = time.time() + wait
    while time.time() < end:
        time.sleep(0.2)
        with open(log, encoding='utf-8', errors='replace') as fh:
            text = fh.read()
        if done in text:
            return True
        if any(f in text for f in failed) or proc.poll() is not None:
            return False
    return False


def fwd(p):
    """A path for analogrun's shlex-split steps: forward slashes, quoted."""
    return shlex.quote(p.replace('\\', '/'))


def read_json(p, default):
    try:
        with open(p, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, p)


def stamp(t=None):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(t or time.time()))


def drop_emu_copies(work, older_than=None):
    """Remove an emulator's working copies (EMU_COPIES) from its folder `work`, with older_than
    (seconds) only those last written longer ago than that; everything else in it stays.
    -> bytes freed. A file still open (Windows) stays for the next sweep."""
    freed = 0
    for f in EMU_COPIES:
        p = os.path.join(work, f)
        try:
            st = os.stat(p)
            if older_than is not None and st.st_mtime > time.time() - older_than:
                continue
            os.remove(p)
            freed += st.st_size
        except OSError:
            pass
    return freed


def folder_bytes_newest(work):
    """(bytes, newest mtime) of the files in folder `work` and its subfolders."""
    size, newest = 0, 0.0
    for root, _, files in os.walk(work):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            size, newest = size + st.st_size, max(newest, st.st_mtime)
    return size, newest or os.path.getmtime(work)


def drop_emu_folder(work):
    """Remove the emulator folder `work` whole -> bytes freed. A file still open (Windows) stays,
    with its folder, for the next sweep."""
    before = folder_bytes_newest(work)[0]
    shutil.rmtree(work, ignore_errors=True)
    return before - (folder_bytes_newest(work)[0] if os.path.isdir(work) else 0)


# ---- sessions, jobs, approvals ------------------------------------------------------------

class Session:
    def __init__(self, sid, pid, cwd):
        self.sid, self.pid, self.cwd = sid, pid, cwd
        self.purpose = {}                 # unit -> claim purpose
        self.done = {}                    # unit -> ['plan X PASS (dir)', ...] since the claim
        self.os_left = {}                 # unit -> (image name, stock?) after a hardware flash
        self.mods_saved = {}              # (unit, target) -> the /mods/active a mods-active step saved (file, or None:
                                          # there was none), until written back
        self.store_sent = set()           # (unit, target) where a telos store-send of this session answered OK
        self.owner_seen = {}              # (unit, target) -> TELOS protocol at this session's last owner-mods clear
        self.owner_run = {}               # (unit, target) -> {start: cleared|found, cleared_by: plan path} of the
                                          # last owner-mods clear stage (an emulator pass records it)
        self.mods_gone = {}               # unit -> {'/mods/~T X': (step no, time, /mods after)}: a hardware
                                          # mods-remove removed it and listed /mods without it
        self.mods_dots = set()            # (unit, target) where a /mods listing showed a dot file (.armed): only
                                          # a DL_TEST_ARMED 0.1 route lists them, so only then is not=.NAME shown
        self.flash_open = {}              # unit -> a failed hardware flash whose OS is not known yet (book_flash_os)
        self.flashed_at = {}              # unit -> step no of this session's last hardware flash
        self.telos_ev = {}                # unit -> hardware TELOS evidence for release (note_telos): {'writes':
                                          # {name: step no}, 'seen': {name: (step no, gone?, how)}, 'list':
                                          # (step no, {names}, how) of the last whole TELOS list}
        self.din_claims = {}              # DIN interface device (din-NAME) -> the unit it was claimed for
        self.din_pending = []             # hardware runs' DIN probes not read yet: {unit, devs, result}
        self.din_kept = set()             # interfaces a probe found a unit on (kept until its release)
        self.steps = itertools.count(1)   # orders the two above
        self.claimed = {}                 # unit -> the elklock claim's nonce, when this session's claim tool took it
        self.notes = []                   # what elkbench did by itself (a hold it ended), for status
        self.driven = set()               # units a hardware call of this session passed check_hardware for

    def folder(self, unit):
        """This session's evidence folder in the unit's evidence folder."""
        d = os.path.join(UNITS[unit]['evidence'], 'mcp-%s-%s' % (time.strftime('%Y%m%d'), self.sid[:8]))
        os.makedirs(d, exist_ok=True)
        return d

    def env(self):
        # Both names, so tools that read Claude Code's (and scripts written for it) still see them
        e = dict(os.environ, ELKBENCH_SESSION_ID=self.sid, CLAUDE_CODE_SESSION_ID=self.sid,
                 PYTHONIOENCODING='utf-8', ELKBENCH_FAILTYPES=FAILTYPES)
        for k in ('ELKBENCH_CLIENT_PID', 'CLAUDE_PID', handover.ENV, plansections.AFTER_ENV, plansections.CLAIM_ENV):   # not the daemon's own; a handover is per job
            e.pop(k, None)
        if self.pid:
            e['ELKBENCH_CLIENT_PID'] = e['CLAUDE_PID'] = str(self.pid)
        return e


class PortLock:
    """One user per port. It remembers when it was last let go and by what (`freed`, `what`),
    and busy_port keeps those of the user before the current one in `before`: a flash logs how
    long the port had been quiet when it began."""

    def __init__(self):
        self.lk = threading.Lock()
        self.holder = self.what = self.freed = None
        self.before = (None, None)

    def acquire(self, blocking=True):
        return self.lk.acquire(blocking)

    def locked(self):
        return self.lk.locked()

    def release(self):
        self.freed, self.what = time.time(), self.holder
        self.lk.release()


def flash_start_line(job, port, now=None):
    """The line a flash's log starts with: when, and how long the unit's port had been quiet
    (a reply lost right after a plan ended is easier to place with it)."""
    now = now or time.time()
    freed, what = port.before
    if freed is None:
        quiet = 'no earlier use of this port since the daemon started'
    else:
        quiet = '%.1f s after the last use of this port ended (%s)' % (now - freed, what or 'a short call')
    return 'elkbench: %s %s on %s starts %s, %s' % (job.id, job.desc, job.unit,
                                                   time.strftime('%H:%M:%S', time.localtime(now)), quiet)


def midi_query(clients):
    """The PowerShell command that lists midisrv and the processes named by `clients` (WQL LIKE
    patterns) as JSON: name, pid, start (local time, ISO)."""
    for c in clients:
        if "'" in c or '"' in c:
            raise SystemExit('config.toml: midi_clients entries cannot hold quotes: %r' % c)
    where = ' OR '.join(["Name='%s'" % MIDISRV] + ["Name LIKE '%s'" % c for c in clients])
    return ('@(Get-CimInstance Win32_Process -Filter "%s" | ForEach-Object { [pscustomobject]@{'
            'name=$_.Name; pid=$_.ProcessId; start=$_.CreationDate.ToString(\'s\')} }) | '
            'ConvertTo-Json -Compress' % where)


def parse_midi_processes(text):
    """PowerShell's JSON (midi_query) -> (midisrv entries, other clients), each a list of
    {'name', 'pid', 'start'}."""
    text = (text or '').strip()
    rows = json.loads(text) if text else []
    if isinstance(rows, dict):                 # ConvertTo-Json gives one object for one row
        rows = [rows]
    rows = [{'name': r.get('name'), 'pid': r.get('pid'), 'start': r.get('start')} for r in rows
            if isinstance(r, dict)]
    srv = [r for r in rows if (r['name'] or '').lower() == MIDISRV]
    return srv, [r for r in rows if (r['name'] or '').lower() != MIDISRV]


def midi_processes(clients=None, run=None):
    """-> (midisrv entries, other MIDI clients, error or None); on Windows only."""
    if not WINDOWS and run is None:
        return [], [], 'not Windows'
    run = run or subprocess.run
    try:
        query = midi_query(MIDI_CLIENT_NAMES if clients is None else clients)
        # -EncodedCommand (UTF-16LE base64): the query's quotes reach PowerShell untouched
        r = run(['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand',
                 base64.b64encode(query.encode('utf-16-le')).decode('ascii')],
                capture_output=True, text=True, timeout=20, **NOWIN)
        if r.returncode:
            return [], [], 'PowerShell exit %d: %s' % (r.returncode, (r.stderr or '').strip()[:200])
        srv, others = parse_midi_processes(r.stdout)
        return srv, others, None
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return [], [], '%s: %s' % (type(e).__name__, e)


def midi_lines(srv, others, error, last_srv=None, flash=False):
    """-> (warnings for the caller, the midisrv line for the logs)."""
    warn = []
    for c in others:
        warn.append('warning: %s (pid %s, running since %s) may hold MIDI ports: close it before %s. '
                    'A flash with Transfer open on 2026-11-05 left Windows MIDI stuck until a USB '
                    'replug.' % (c['name'], c['pid'], c['start'] or '?',
                                 'flashing' if flash else 'MIDI work'))
    if error:
        line = 'midisrv: unknown (%s)' % error
    elif not srv:
        line = 'midisrv: not running'
    else:
        line = 'midisrv: ' + ', '.join('pid %s, started %s' % (r['pid'], r['start']) for r in srv)
        pids = sorted(r['pid'] for r in srv)
        if last_srv is not None and last_srv != pids:
            line += ' (restarted since the last hardware run: was pid %s)' % (
                ', '.join(map(str, last_srv)) or 'none')
    return warn, line


def kill_tree(p):
    """Kills p with every process it started (an elklock run and the tool under it): taskkill /T on
    Windows, the process group elsewhere (p started with start_new_session)."""
    if WINDOWS:
        try:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(p.pid)], capture_output=True,
                           timeout=30, **NOWIN)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass


TIMED_OUT = 124             # run_tree's exit code for a command killed at its time limit
DRAIN = 30                  # s to wait for a killed command's output; a process that cannot be
                            # killed keeps the pipe, and its output is then given up


def stall_refusal(unit):
    """Why nothing may drive a unit elklock marks as stalled on its restart."""
    return ('%s. Its MIDI port must stay closed: no shot, steps, data, plan, flash or restore. Run '
            'stall_cycle (%s reads its screen and power cycles it by hand; elkbench watches it leave USB '
            'and reads it back)' % (elklock.stall_line(unit), PERSON))


def run_limited(cmd, cwd, env, limit):
    """-> (rc, output, killed): cmd run to its end, or killed with every process it started
    (an elklock run and the tool under it) after `limit` s."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding='utf-8', errors='replace',
                         **(NOWIN if WINDOWS else {'start_new_session': True}))
    try:
        out, _ = p.communicate(timeout=limit)
        return p.returncode, out, False
    except subprocess.TimeoutExpired:
        kill_tree(p)
        try:
            out, _ = p.communicate(timeout=DRAIN)
        except subprocess.TimeoutExpired:      # a process that cannot be killed keeps the pipe
            p.kill()
            out = ''
        return (p.returncode if p.returncode is not None else -9), out or '', True


def run_held(job, cmd, cwd, env):
    """-> (rc, output): a hardware plan's command run to its end, with job.proc set meanwhile so that
    cancel can end it, with every process it started, at a wait for the person."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding='utf-8', errors='replace',
                         **(NOWIN if WINDOWS else {'start_new_session': True}))
    job.proc = p
    try:
        out, _ = p.communicate()
    finally:
        job.proc = None
    return p.returncode, out or ''


def run_tree(cmd, timeout, cwd=None, env=None):
    """subprocess.run(cmd, capture_output=True, text=True, timeout=timeout) for a tool run under
    `elklock run`, without its two holes: on timeout it kills only the direct child (elklock), and
    then waits with no limit for the output pipe, which the tool under it still holds (2026-12-09:
    a modsgate stuck in a winmm call held the daemon's job until it was killed by hand). Here the
    whole tree is killed and the output waited for DRAIN s at most. -> a CompletedProcess; on
    timeout its returncode is TIMED_OUT, `timed_out` is True and stderr ends with a line saying so."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding='utf-8', errors='replace',
                         **(NOWIN if WINDOWS else {'start_new_session': True}))
    try:
        out, err = p.communicate(timeout=timeout)
        r = subprocess.CompletedProcess(cmd, p.returncode, out or '', err or '')
        r.timed_out = False
        return r
    except subprocess.TimeoutExpired:
        kill_tree(p)
        try:
            out, err = p.communicate(timeout=DRAIN)
            drained = True
        except subprocess.TimeoutExpired:
            p.kill()
            out, err, drained = '', '', False
        r = subprocess.CompletedProcess(cmd, TIMED_OUT, out or '', (err or '') + (
            'elkbench: no end in %g s: killed with every process it started%s\n'
            % (timeout, '' if drained else '; its output was given up (a process kept the pipe)')))
        r.timed_out = True
        return r


# what a tool's winmm watchdog says when a Windows MIDI call hung (analoghealth winmidi, elekloader
# winmm): the MIDI service is stuck for every program on the PC, and a retry only hangs again
MIDI_STUCK = 'Windows MIDI did not return from'


class Held:
    """Port locks taken together, released together (the unit's port and its DIN interface)."""

    def __init__(self, *locks, then=None):
        self.locks = locks
        self.then = then                  # called after: the DIN probe's outcome is read (din_settle)

    def release(self):
        for lk in self.locks:
            lk.release()
        if self.then:
            then, self.then = self.then, None
            then()


class Job:
    def __init__(self, sess, kind, unit, target, desc):
        self.id = 'r-' + secrets.token_hex(3)
        self.sess, self.kind, self.unit, self.target, self.desc = sess, kind, unit, target, desc
        self.state = 'running'            # running | pass | fail | recovered (no pass) | approved | refused
        self.lines = []
        self.started, self.ended = time.time(), None
        self.log = os.path.join(STATE, 'jobs', self.id + '.log')
        self.listen_file = os.path.join(STATE, 'jobs', self.id + '.listen.json')   # a plan's listen step
        self.listening = None             # what the person listens for while the plan waits
        self.power_cycle = False          # ... and whether it waits for a power cycle by hand
        self.replug = False               # ... or for a USB replug by hand
        self.usb_audio = False            # ... or for USB audio played by hand
        self.stall_wait = False           # ... or, inside a plan's flash, for the stall branch's power cycle
        self.handover_on = False          # whether this run may pause for its session (handover.py)
        self.handover_file = os.path.join(STATE, 'jobs', self.id + '.handover.json')
        self.plan_info = None             # ... the plan it runs, for the steps by hand
        self.reads_only = None            # ... why only reads may go by hand from now on, or None
        self.hand = threading.Lock()      # one handover call of this run at a time
        self.cancelled = None             # why, once cancel ended it at such a wait
        self.proc = None                  # the command a hardware plan runs now (cancel ends it), or None
        self.batch = None                 # a batch's batch.Batch: its progress while it runs
        self.limit = None                 # s before the job's commands are killed, or None
        self.midisrv = None               # the midisrv line logged when it started (hardware)
        self.fail = []                    # a failed run's failing part and first FAIL/refused line (fail_lines)
        self.stall = None                 # a flash's stall branch: {'dir', 'lines', 'cycled', ...}
        # what sort_failure needs to type a failure of this job ({'kind', 'expected_os', 'flash_log'}),
        # set only by the jobs it types (plans and flashes); None: not typed
        self.failure_ctx = None
        self.failure = None               # a failed run's type (failtypes.FailureType as a dict)
        self.cleanup = []                 # cleanups elkbench itself saw fail (always sections with mods steps)
        self.fail_at = None               # the section an emulator run fails on purpose (run_plan fail_on_purpose)
        self.handovers = None             # {'verdict', 'story', 'handovers', 'repeated_reads'} of a run that had any
        self.failure_line = None          # ... as the one line its result shows
        self.nonce = None                 # the claim it runs under (hardware)
        self.go_item = None               # the go's item it runs, when that has a second-try line
        self.token = None                 # ... and that go
        self.began = None                 # what the unit was like when it started (unit_left)
        self.second_of = None             # the first try's record, when this run is the second
        self.run_dir = None               # a plan's (last) run folder
        self.flash_after = None           # after_flash's result, when a stage of the run has it already
        self.went_on = None               # the line on a plan's flash settled after its runner gave up
        self.rescue = False               # whether it waits for the power cycle after a flash with no OS
        self.held = False                 # its stop has had its hold

    def env(self):
        """The environment of this run's commands: its session's, and where to pause, if it may."""
        env = dict(self.sess.env(), **({handover.ENV: self.handover_file} if self.handover_on else {}))
        if self.target == 'hardware' and plansections.used((self.plan_info or {}).get('steps') or []):
            env[plansections.CLAIM_ENV] = json.dumps([sys.executable, ELKLOCK, 'run', self.unit, '--', sys.executable,
                                                      '-c', 'pass'])    # exit 0: the claim is held
        if self.fail_at and self.target == 'emulator':
            env['ANALOGRUN_FAIL_ON_PURPOSE'] = self.fail_at
        return env

    def paused(self):
        """The handover this run waits in (runpause.py's record), or None."""
        rec = read_json(self.handover_file, None) if self.handover_on and self.state == 'running' else None
        return rec if rec and time.time() < rec['until'] else None

    def fail_shown(self):
        """The fail lines its summary does not hold already (a cap on the kept lines can cut them)."""
        return [l for l in self.fail if l not in self.lines] if self.state == 'fail' else []

    def summary(self):
        took = (self.ended or time.time()) - self.started
        again = bool(self.second_of) and self.state in ('pass', 'fail', 'recovered')
        head = '%s%s: %s %s (%s, %s) %.0f s' % (self.state, ' on the second try' if again else '', self.id, self.desc,
                                                self.unit, self.target, took)
        if self.batch and self.state == 'running':
            return [head, self.batch.progress()]
        typed = [self.failure_line] if self.state in ('fail', 'recovered') and self.failure_line else []
        return [head] + ([secondtry.first_line(self.second_of)] if again else []) + typed + self.fail_shown() + self.lines


FAIL_REASON = re.compile(r'(fail|FAIL|refused|REFUSED)\b')
FAIL_PART = re.compile(r': FAIL \(')


def fail_lines(out, most=600):
    """A failed run's output -> its failing part (the first `...: FAIL (` verdict line, its run folder
    cut) and its reason (the first line that starts with fail, FAIL or refused), each prefixed, for status:
    the reason otherwise stood only in jobs/<run>.log once the kept lines' cap cut it."""
    lines = [l.strip() for l in (out or '').splitlines() if l.strip()]
    part = next((l for l in lines if FAIL_PART.search(l)), None)
    why = next((l for l in lines if FAIL_REASON.match(l)), None)
    cut = lambda l: l if len(l) <= most else l[:most] + ' ...'
    res = []
    if part:
        res.append('failed at: ' + cut(re.sub(r' - \S.*$', '', part)))
    if why:
        res.append('fail line: ' + cut(why))
    return res


def failure_line(rec):
    """A failure type (failtypes.FailureType as a dict) as the one line a result shows."""
    if rec.get('error'):
        return 'failure: not typed (%s)' % rec['error']
    kind = rec['type'] + (' (%s)' % rec['flash_outcome'] if rec.get('flash_outcome') else '')
    return 'failure: %s; sent: %s; first to act: %s' % (kind, rec['sent'], rec['actor'])


def failure_of(text, kind=None, expected_os=None, flash_log=None, error=None):
    """The failure type of a failed run -> (record, line).

    text: everything the job printed, as its jobs/<run>.log holds it (the command line first);
    error: the daemon's own error, when the run ended on one; flash_log: the flasher's log of this
    flash only; expected_os: the OS the flash should bring. Never raises: an error in the typing
    becomes a record {'error': ...}, and the run's result stays as it is."""
    try:
        whole = (text or '') + ('\n' + error if error else '')
        rec = failtypes.classify(whole, kind=kind, expected_os=expected_os, flash_log=flash_log).as_dict()
    except Exception as e:                # noqa: BLE001 - typing must never fail or hide a run's result
        rec = {'error': '%s: %s' % (type(e).__name__, e)}
    try:
        return rec, failure_line(rec)
    except Exception as e:                # noqa: BLE001
        rec = {'error': '%s: %s' % (type(e).__name__, e)}
        return rec, failure_line(rec)


def plan_flash_booked(summ, run_dir):
    """How a hardware plan's flash leaves the OS on record, from the summary of the part that ran it:
    'ok', 'stalled' (not power cycled), 'failed' (the flasher ran and the flash step failed), or None
    (the flash never started: a claim or emulator-run refusal leaves the record as it was)."""
    step = next((st for st in summ.get('steps') or [] if st.get('step') == 'flash'), None)
    if not step:
        return None
    if summ.get('stall') and not summ['stall'].get('cycled'):
        return 'stalled'
    if step.get('result') == 'ok' and summ.get('flash_sha256'):
        return 'ok'
    if step.get('result') != 'FAIL':
        return None
    # testplan records whether it started the flasher; an older one does not, but then its log is there
    ran = summ['flash_ran'] if 'flash_ran' in summ else bool(run_dir) and os.path.isfile(
        os.path.join(run_dir, 'elkflash.log'))
    return 'failed' if ran else None


def read_from(path, at=0):
    """A text file from byte `at` on, or '' when it cannot be read."""
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            fh.seek(at)
            return fh.read()
    except (OSError, TypeError, ValueError):
        return ''


# The tool call running in this handler thread: what t_steps typed of its failure, for the call log.
CALL = threading.local()


class Daemon:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}
        self.jobs = {}
        # token -> dict, kept on disk: the daemon restarts for newer code at the first idle moment,
        # which can fall between the two flashes of one go
        self.approvals_path = os.path.join(STATE, 'approvals.json')
        self.approvals = read_json(self.approvals_path, {})
        # "<session> <text_id>" -> when approval_text gave that text: a typed yes to the posted text
        # (approve_plan reply) counts only for DIALOG_TIMEOUT after it; on disk for restarts
        self.texts_path = os.path.join(STATE, 'approval-texts.json')
        self.texts = read_json(self.texts_path, {})
        self.last_run = {}                # unit -> id of the last hardware run on it
        self.touched = {}                 # unit -> what else than reads was sent to it since that run
        self.ports = {}                   # (unit, target) -> PortLock: one user per port
        self.last_midisrv = None          # midisrv's pids at the last hardware job (midi_lines)
        self.emulators = {}               # (session, unit) -> dict(proc, session, build, address)
        self.runtimes = {}                # (session, unit) -> emuruntime.Runtime while one runs
        self.prune_guard = threading.Lock()   # one prune_emu_copies sweep at a time
        self.dialog = threading.Lock()
        self.passes_path = os.path.join(STATE, 'emulator-passes.json')
        self.starts_path = os.path.join(STATE, 'emulator-starts.json')
        self.emu_help_text = {}           # (exe, mtime) -> its --help output
        self.last_use = time.time()
        self.connections = 0
        self.restarting = False
        self.checked = {}                 # code mtime -> None (it starts) or why it does not
        self.din_probes_path = os.path.join(STATE, 'din-probes.json')   # interface -> its last probe

    # -- helpers --

    def session(self, hello):
        with self.lock:
            s = self.sessions.get(hello['session'])
            if s is None:
                s = self.sessions[hello['session']] = Session(hello['session'], hello.get('pid'),
                                                              hello.get('cwd', ''))
            elif hello.get('pid') and hello['pid'] != s.pid:
                # The session came back in a new client process (an app restart, a resume): its
                # claims watch that process, or they would end at once ("claiming session ended").
                s.pid = hello['pid']
            return s

    def port_lock(self, unit, target):
        with self.lock:
            return self.ports.setdefault((unit, 'emulator' if target == 'emulator' else 'hw'),
                                         PortLock())

    def busy_port(self, unit, target, what=None):
        lk = self.port_lock(unit, target)
        if not lk.acquire(blocking=False):
            running = [j.id + ' ' + j.desc for j in self.jobs.values()
                       if j.state == 'running' and j.unit == unit and
                       (j.target == 'emulator') == (target == 'emulator')]
            raise Refused('the %s %s port is in use (%s); try again when it ends'
                          % (unit, target, ', '.join(running) or 'a short call'))
        lk.before, lk.holder = (lk.freed, lk.what), what
        return lk

    def hold_din(self, din, port, then=None):
        """`port`, plus each candidate DIN interface's own lock when `din` (analogrun's
        ['--din', 'NAME;NAME', ...]) names them on hardware: no two runs share an interface,
        whichever unit it is cabled to. `then` runs when they are let go (din_settle)."""
        if not din or din[1].startswith('tcp:'):
            return port
        held = []
        for name in din[1].split(';'):
            lk = self.port_lock('din:' + name.lower(), 'hardware')
            if not lk.acquire(blocking=False):
                for h in held:
                    h.release()
                port.release()
                if then:
                    then()
                raise Refused('the DIN interface %r is in use by another run; try again when it ends' % name)
            held.append(lk)
        return Held(port, *held, then=then)

    def unit(self, name, need_runner=False):
        if name not in UNITS:
            raise Refused('unknown unit %r (%s)' % (name, ', '.join(UNITS)))
        have = UNITS[name]['runner']     # True: analogrun (plans too); 'digirun': steps and screens
        if need_runner is True and have is not True:
            raise Refused('test plans run on the Rytm and A4 only so far; use steps and '
                          'expect_screen on the %s' % name)
        if need_runner and not have:
            raise Refused('no runner for %s' % name)
        return UNITS[name]

    def check_hardware(self, s, units, restore=False, run=False):
        """The session holds every claim, the required write policy is there, the units are. restore: the call
        only reads, or puts a unit's rest OS back, which is all a claim under a restore lock is for. run: a
        plan, a flash or a slot clear, on record by itself; any other call that may write is noted (touched)."""
        if WRITE_POLICY and not os.path.isfile(WRITE_POLICY):
            raise Refused('require_write_policy is set but there is no analoghealth write policy '
                          '(%s); hardware tools stay off until it is back' % WRITE_POLICY)
        for u in units:
            h = elklock.holder(u)
            if not elklock.mine(h, session=s.sid):
                raise Refused('claim %s first (claim tool): %s' % (u, elklock.describe(u, h)))
            if h.get('listening'):
                raise Refused('%s is listening to the %s (%s): nothing may drive it until they say in '
                              'the thread that they have finished; then listen_done'
                              % (PERSON, u, h['listening'].get('what', '')))
            if elklock.stalled(u):
                raise Refused(stall_refusal(u))
            lock = elklock.restore_lock(u)
            if lock and lock.get('nonce') != h.get('nonce') and not restore:
                raise Refused('this claim is for the restore only (reads, and the flash of its rest OS): '
                              + elklock.restore_line(u, lock))
        if not restore and not run:
            self.touched.update((u, 'another call (%s)' % stamp()) for u in units)
        # from here a call may send to the units: release then does every check (undriven)
        s.driven.update(units)

    def undriven(self, s, u):
        """Whether `s` is known to have sent nothing to `u` under its claim: this session's claim tool
        took the claim (the same elklock nonce now), no hardware call of it passed check_hardware since,
        and elklock saw no device use of the claim (an `elklock run`, or a device command its hook let
        through, sets `used` past `since`). Anything unknown counts as driven."""
        nonce = s.claimed.get(u)
        h = elklock.holder(u) or {}
        if not nonce or h.get('nonce') != nonce or u in s.driven or u in s.os_left:
            return False
        since, used = h.get('since'), h.get('used')
        return since is not None and used is not None and used - since < 1

    def emulator_procs(self, unit):
        """PIDs of this unit's emulator processes, ours or started by hand (a window)."""
        exe = UNITS[unit].get('emu_exe')
        if not exe:
            return []
        if not WINDOWS:
            out = []
            for pid in filter(str.isdigit, os.listdir('/proc')):
                try:
                    with open('/proc/%s/comm' % pid) as fh:
                        if fh.read().strip() == exe[:15]:
                            out.append(int(pid))
                except OSError:
                    pass
            return out
        r = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq %s' % exe, '/FO', 'CSV', '/NH'],
                           capture_output=True, text=True, **NOWIN)
        return [int(l.split('","')[1]) for l in r.stdout.splitlines() if l.startswith('"')]

    def emu_running(self, s, unit):
        e = self.emulators.get((s.sid, unit))
        return bool(e) and e['proc'].poll() is None

    def emu_port(self, s, unit):
        """Where this session's own emulator of `unit` listens (`tcp:127.0.0.1:PORT`, from the
        emulator tool). Never the shared loopMIDI ports: an emulator found there belongs to
        someone else, and driving it would change their test."""
        e = self.emulators.get((s.sid, unit))
        if e and e['proc'].poll() is None:
            rt = self.runtimes.get((s.sid, unit))
            if rt and not rt.proxy.stopped:     # a runtime-start runs: the next parts go through its proxy
                return rt.proxy.analogrun_addr
            return e['address']
        if not UNITS[unit]['emu']:
            raise Refused('there is no %s emulator with USB MIDI' % unit)
        raise Refused('this session has no %s emulator: give build (the OS .syx to boot), or start '
                      'one with the emulator tool (emulators started by hand are not used)' % unit)

    def emu_ready(self, s, unit, build, snapshot=None, power_off=False, usb_audio=False, timing=None):
        """-> (address, lines): with `build`, a fresh emulator of this session boots it first
        (any it runs is stopped), saving the separate emulator calls; else the running one.
        power_off: it starts with --power-off, for a plan's power-cycle steps. usb_audio: with
        --usb-audio-idle, for a plan's usb-audio play steps. timing: the call's timing options
        (TIMING_OPTS) and the plan's settings, as {'call': {...}, 'plan': {...}}."""
        if not build:
            if power_off and not (self.emulators.get((s.sid, unit)) or {}).get('power_off'):
                raise Refused('this plan has power-cycle steps: give build, so that its emulator starts '
                              'with the power-off save (the running one did not)')
            if usb_audio and not (self.emulators.get((s.sid, unit)) or {}).get('usb_audio'):
                raise Refused('this plan has usb-audio play steps: give build, so that its emulator starts '
                              'with --usb-audio-idle (the running one did not)')
            return self.emu_port(s, unit), []
        mine = self.emulators.get((s.sid, unit))
        if mine and mine['proc'].poll() is None:
            self.stop_emulator(mine)
        lines = self.t_emulator(s, dict((timing or {}).get('call') or {}, action='start', unit=unit, build=build,
                                        _plan=(timing or {}).get('plan')), snapshot, power_off, usb_audio)
        addr = self.emu_port(s, unit)
        if UNITS[unit].get('emulator') != 'digiemu':   # digiemu_start waits for its OS itself
            exact = ((self.emulators.get((s.sid, unit)) or {}).get('timing') or {}).get('mode') == 'exact'
            self.wait_for_os(addr, 90 if exact else 30)     # exact runs at about 0.6x real time
        return addr, lines[:1]

    def wait_for_os(self, addr, tries=30):
        """analog-emu's port listens before the OS boots: a flash sent at once got no reply to
        its first command. -> whether the OS answered Ping within about `tries` s."""
        for _ in range(tries):
            try:
                r = subprocess.run([sys.executable, '-m', 'elkflash', 'info', '--port', addr,
                                    '--timeout', '1'], cwd=ELKFLASH, capture_output=True,
                                   timeout=10, **NOWIN)
                if r.returncode == 0:
                    return True
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        return False

    def power_cycle(self, s, unit, save=True):
        """A power cycle of this session's analog-emu (started with --power-off): `quit` on its
        stdin switches it off, so the OS runs its power-fail save and the card image is written;
        then a cold boot on that card and flash, without the snapshot it may have resumed (the
        power-off saves none), on new ports. save=False kills it instead, with no save: a
        contrast in which a check of what had to be kept must fail. -> (rc, report line)."""
        e = self.emulators.get((s.sid, unit))
        if not e or e['proc'].poll() is not None:
            return 1, 'fail: power-cycle: this session\'s %s emulator is not running\n' % unit
        if not e.get('power_off'):
            return 1, 'fail: power-cycle: the %s emulator did not start with --power-off\n' % unit
        if UNITS[unit].get('emulator') == 'digiemu':
            return self.digiemu_power_cycle(s, unit, e, save)
        with open(e['log'], encoding='utf-8', errors='replace') as fh:
            seen = len(fh.read())
        if save:
            try:
                e['proc'].stdin.write(b'quit\n')
                e['proc'].stdin.close()
            except (OSError, ValueError):
                pass
            try:
                e['proc'].wait(POWER_OFF_WAIT)
            except subprocess.TimeoutExpired:
                self.stop_emulator(e)
                return 1, 'fail: power-cycle: the emulator did not switch off within %d s (%s)\n' % (
                    POWER_OFF_WAIT, e['log'])
            with open(e['log'], encoding='utf-8', errors='replace') as fh:
                said = fh.read()[seen:]
            off = [l.strip() for l in said.splitlines() if l.startswith('power off:')]
            if POWER_OFF_MARK not in said or 'wrote card' not in said:
                return 1, 'fail: power-cycle: the OS did not finish its power-off save (%s; %s)\n' % (
                    '; '.join(off) or 'no power-off line', e['log'])
            how = off[0][len('power off: '):]
        else:
            self.stop_emulator(e)
            how = 'killed, no save'
        if e['proc'].stdin and not e['proc'].stdin.closed:
            e['proc'].stdin.close()
        cmd, n = list(e['cmd']), e.get('boots', 1) + 1
        if '--snapshot' in cmd:                # the power-off saves no snapshot: a cold boot
            i = cmd.index('--snapshot')
            del cmd[i:i + 2]
            if '--stdin-commands' not in cmd:
                cmd.append('--stdin-commands')
        ports = {}
        for flag in ('--usb-midi-tcp', '--din-midi-tcp'):
            if flag in cmd:
                with socket.socket() as probe:
                    probe.bind(('127.0.0.1', 0))
                    ports[flag] = probe.getsockname()[1]
                cmd[cmd.index(flag) + 1] = '127.0.0.1:%d' % ports[flag]
        log_path = os.path.join(e['work'], 'emulator-boot%d.log' % n)
        with open(log_path, 'w', encoding='utf-8') as log:
            proc = subprocess.Popen(cmd, cwd=e['work'], stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.PIPE, env=e.get('env'), **NOWIN)
        addr = 'tcp:127.0.0.1:%d' % ports['--usb-midi-tcp']
        e.update(proc=proc, cmd=cmd, log=log_path, snapshot=None, boots=n, address=addr,
                 din='tcp:127.0.0.1:%d' % ports['--din-midi-tcp'] if '--din-midi-tcp' in ports else None)
        din = '--din-midi-tcp' in ports
        for _ in range(50):
            time.sleep(0.2)
            with open(log_path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
            if ('usb midi tcp: listening' in text and (not din or 'din midi tcp: listening' in text)
                    or proc.poll() is not None):
                break
        if proc.poll() is not None or 'usb midi tcp: listening' not in text:
            return 1, 'fail: power-cycle: the cold boot did not open its USB MIDI port (%s)\n' % log_path
        why = self.wait_for_stream(proc, log_path, e.get('timing'))
        if why:
            return 1, 'fail: power-cycle: %s\n' % why
        if not self.wait_for_os(addr):
            return 1, 'fail: power-cycle: the OS did not answer after the cold boot (%s)\n' % log_path
        return 0, 'ok power-cycle: switched off (%s), cold boot on its card: up again at %s (%s)\n' % (
            how, addr, log_path)

    def digiemu_power_cycle(self, s, unit, e, save=True):
        """A power cycle of this session's digiemu (started with power_off): `power-off` on its
        stdin cuts the supply, the OS runs its own power-off save to the card, and digiemu boots
        the same flash again on that card (the boot an OS upgrade's reset gets), on the same link.
        save=False instead stops it and starts it again from its settled boot, on a fresh card
        copy: nothing of the run is kept. -> (rc, report line)."""
        if not save:
            self.stop_emulator(e)
            try:
                self.digiemu_start(s, unit, e['build_path'], e.get('minutes') or 60, power_off=True)
            except Refused as r:
                return 1, 'fail: power-cycle: the emulator did not start again (%s)\n' % r
            return 0, 'ok power-cycle: killed, no save; booted again from its settled boot on a fresh card\n'
        with open(e['log'], encoding='utf-8', errors='replace') as fh:
            seen = len(fh.read())
        try:
            e['proc'].stdin.write(b'power-off\n')
            e['proc'].stdin.flush()
        except (OSError, ValueError, AttributeError):
            return 1, 'fail: power-cycle: the emulator takes no commands (%s)\n' % e['log']

        def said():
            with open(e['log'], encoding='utf-8', errors='replace') as fh:
                return fh.read()[seen:]
        end, text = time.time() + DIGIEMU_OFF_WAIT, ''
        while time.time() < end and e['proc'].poll() is None:
            text = said()
            if '[usbrun] power off: wrote card' in text or 'not switched off' in text or 'HALTED' in text:
                break
            time.sleep(0.5)
        off = [l.split('power off: ', 1)[1].strip() for l in text.splitlines() if '[usbrun] power off: ' in l]
        saved = [o for o in off if o.startswith(('working state saved', 'the OS saved nothing'))]
        if not saved or '[usbrun] power off: wrote card' not in text:
            return 1, 'fail: power-cycle: the OS did not finish its power-off save (%s; %s)\n' % (
                '; '.join(off) or 'no power-off line', e['log'])
        end = time.time() + DIGIEMU_UP_WAIT
        while time.time() < end and e['proc'].poll() is None and '[usbrun] up again' not in text:
            time.sleep(1)
            text = said()
        if '[usbrun] up again' not in text:
            return 1, 'fail: power-cycle: the emulator did not boot again on its card within %d s (%s)\n' % (
                DIGIEMU_UP_WAIT, e['log'])
        if not self.digiemu_os_answers(e['address']):
            return 1, 'fail: power-cycle: the OS did not answer after the boot (%s)\n' % e['log']
        e['boots'] = e.get('boots', 1) + 1
        return 0, 'ok power-cycle: switched off (%s), boot on its card: up again at %s (%s)\n' % (
            saved[0], e['address'], e['log'])

    def on_usb(self, unit):
        """Whether the unit's MIDI port is there (check_connected, as a yes or no)."""
        try:
            self.check_connected(unit, 'hardware')
            return True
        except Refused:
            return False

    def check_connected(self, unit, target):
        try:
            ports = elklock.midi_inputs()
        except OSError:
            return
        if target == 'emulator':
            if not UNITS[unit]['emu']:
                raise Refused('there is no %s emulator with USB MIDI' % unit)
            if UNITS[unit].get('emu_exe') and not self.emulator_procs(unit):
                # the loopMIDI ports exist whether or not an emulator holds them
                raise Refused('no %s emulator is running: start one with the emulator tool' % unit)
            want = UNITS[unit]['emu'].split(',')[0].lower()
            if not any(want in p.lower() for p in ports):
                raise Refused('the %s emulator is not running (no %r MIDI port): start the analog-emu '
                              'window first' % (unit, want))
        elif not elklock.connected(unit, ports, UNITS[unit]['port']):
            raise Refused('%s is not on USB (no %r MIDI port)' % (unit, UNITS[unit]['port']))

    def target(self, t):
        if t not in ('emulator', 'hardware'):
            raise Refused("target is 'emulator' or 'hardware'")
        return t

    def is_stock(self, unit, digest):
        for p in UNITS[unit]['stock']:
            if os.path.exists(p) and sha256(p) == digest:
                return True
        return False

    def is_rest(self, unit, digest):
        """Whether `digest` (sha256) is one of the unit's `rest` files (config.toml): an OS
        besides stock that release accepts the unit being left on, such as the Rytm's base build
        for Drive Loader tests (decided 2026-11-09). Empty by default."""
        return bool(digest) and any(os.path.exists(p) and sha256(p) == digest
                                    for p in UNITS[unit].get('rest') or [])

    def os_label(self, unit, left):
        """An os_left entry -> 'stock', 'rest' or 'NOT STOCK'."""
        if left[1]:
            return 'stock'
        if len(left) > 2 and self.is_rest(unit, left[2]):
            return 'rest OS'
        return 'NOT STOCK'

    def check_stats(self, unit, digest, ops, where):
        """Refuses a `stats` step on an OS file listed in the unit's no_stats (builds whose
        channel answers "unknown command" to it)."""
        if digest and 'stats' in ops and any(
                os.path.exists(p) and sha256(p) == digest for p in UNITS[unit].get('no_stats', [])):
            raise Refused('%s has no stats command (no_stats in config.toml): leave the stats '
                          'step out' % where)

    # -- emulator passes --

    def passes(self):
        return read_json(self.passes_path, {})

    def record_pass(self, key, entry):
        with self.lock:
            p = self.passes()
            p[key] = dict(entry, time=time.time())
            write_json(self.passes_path, p)

    def find_pass(self, key, flash_sha=None):
        e = self.passes().get(key)
        if not e:
            return None
        if e.get('run_dir'):          # a plan pass: its summary must still say so
            s = read_json(os.path.join(e['run_dir'], 'summary.json'), {})
            if not (s.get('emulator') and s.get('pass')):
                return None
            if flash_sha and s.get('flash_sha256') != flash_sha:
                return None           # testplan's own gate would refuse it on the unit
        return e

    def plan_pass(self, info):
        """-> the emulator pass that vouches for a plan, or None. A plan that names its OS
        (`os = FILE`) is keyed with that file's sha256; a pass recorded before the key carried it
        still counts when the build it booted was that file."""
        ep = self.find_pass(info['key'], info['flash_sha'])
        if ep or not info['os_sha']:
            return ep
        old = self.find_pass(info['old_key'], info['flash_sha'])
        return old if old and old.get('os') == info['os_sha'] else None

    def flash_pass(self, unit, digest, over):
        """-> the emulator pass of one flash transition: `digest` flashed over the OS `over`
        (sha256s), or None. A plan pass recorded before flash keys carried the OS flashed over
        still counts when its run booted `over` and flashed `digest`; a Digitone/Digitakt
        firmware check (digiemu fwcheck, which flashes over no OS) counts whatever `over` is."""
        e = self.find_pass(flash_key(unit, digest, over))
        if e:
            return e
        old = self.find_pass(flash_key(unit, digest))
        if old and old.get('fwcheck'):
            return old
        for k, e in self.passes().items():
            if (not k.startswith('flash:') and e.get('unit') == unit and e.get('os') == over
                    and e.get('run_dir') and self.find_pass(k, digest)):
                return e
        return None

    # -- cached flash gates (proposed F3a) --

    def is_fixed(self, unit, digest):
        """Whether `digest` is one of the unit's fixed OS files: stock, or a `rest` file."""
        return bool(digest) and (self.is_stock(unit, digest) or self.is_rest(unit, digest))

    def gate_env(self, unit):
        """-> (env, None), or (None, why) when a part is unknown: what a cached flash gate ran
        on, which must be the same now for it to count: the emulator binary, elkflash, the
        emulator's card as config.toml names it, and FLASH_GATE."""
        u = UNITS[unit]
        if u.get('emulator') == 'digiemu':
            emulator = 'digiemu ' + (git_head(DIGIEMU) or 'unknown') if DIGIEMU else None
        else:
            exe = os.path.join(ANALOG_EMU or '', u.get('emu_exe') or '')
            emulator = sha256_memo(exe) if ANALOG_EMU and u.get('emu_exe') and os.path.isfile(exe) else None
        if not emulator:
            return None, 'the emulator binary is unknown'
        flasher = elkflash_sha()
        if not flasher:
            return None, 'elkflash is not found'
        card = u.get('emu_card')
        card_sha = sha256_memo(card) if card else 'none'
        if not card_sha:
            return None, 'the emulator card %s is missing' % card
        return dict(emulator=emulator, elkflash=flasher, card=card_sha, flash_gate=FLASH_GATE), None

    def record_fixed(self, unit, plan, digest, over, entry, clean, lines=None):
        """Records a passing flash of `digest` over `over` as a cached gate, when both are fixed OS
        files and it ran `clean`: on a fresh emulator booted on `over`, on a fresh copy of the
        card config.toml names, with nothing run on it before (no taint)."""
        if not (self.is_fixed(unit, digest) and self.is_fixed(unit, over)):
            return
        why = None if clean else 'it did not run on a fresh emulator and card with nothing before it'
        env = None
        if not why:
            env, why = self.gate_env(unit)
        if why:
            if lines is not None:
                lines.append('not recorded as a cached flash gate: %s' % why)
            return
        self.record_pass(fixed_key(unit, plan, digest, over), dict(entry, env=env))
        if lines is not None:
            lines.append('recorded as the cached flash gate of this transition (fixed OS files)')

    def fixed_pass(self, unit, plan, digest, over):
        """-> (pass, None) when a cached flash gate stands for this transition, else (None, why),
        or (None, None) when it is not between fixed OS files."""
        if not (self.is_fixed(unit, digest) and self.is_fixed(unit, over)):
            return None, None
        e = self.find_pass(fixed_key(unit, plan, digest, over), digest if plan else None)
        if not e:
            return None, 'no cached pass of this transition'
        env, why = self.gate_env(unit)
        if why:
            return None, why
        changed = [k for k in ('emulator', 'elkflash', 'card', 'flash_gate') if (e.get('env') or {}).get(k) != env[k]]
        if changed:
            return None, 'cached pass %s no longer counts: %s changed' % (
                e.get('run_dir') or stamp(e['time']), ', '.join(
                    {'emulator': 'the emulator binary', 'elkflash': 'elkflash', 'card': 'the emulator card',
                     'flash_gate': 'FLASH_GATE'}[k] for k in changed))
        return e, None

    def os_on_unit(self, s, unit, over=None):
        """-> sha256 of the OS on the unit now: the file `over` names, else what this session
        flashed last. Refused when neither says (or a flash of this session failed)."""
        if over:
            over = os.path.abspath(over)
            if not os.path.isfile(over):
                raise Refused('over names no file: %s' % over)
            return sha256(over)
        left = s.os_left.get(unit)
        if left and len(left) > 2:
            return left[2]
        if left:
            raise Refused('the OS on %s is %s: stop and check the unit' % (unit, left[0]))
        raise Refused('give over: the OS file on %s now (a flash\'s emulator pass is of one transition, '
                      'this file flashed over that OS)' % unit)

    def record_start(self, key, os_sha, start, entry):
        """A run of a hardware plan from a start (contrast or built-in), on the build os_sha."""
        with self.lock:
            p = read_json(self.starts_path, {})
            p['%s|%s|%s' % (key, os_sha, start)] = dict(entry, start=start, os=os_sha, time=time.time())
            write_json(self.starts_path, p)

    def find_start(self, key, os_sha, start, expect):
        """The run from `start` that went as `expect` says, on build os_sha (None: on any build,
        the newest), or None."""
        p = read_json(self.starts_path, {})
        if os_sha:
            e = p.get('%s|%s|%s' % (key, os_sha, start))
            got = [e] if e else []
        else:
            got = sorted((e for k, e in p.items() if k.startswith(key + '|') and k.endswith('|' + start)),
                         key=lambda e: e.get('time', 0), reverse=True)[:1]
        for e in got:
            if e.get('ok') and e.get('expect') == expect:
                return e
        return None

    def start_lines(self, info, os_sha):
        """-> (missing, lines): the start runs a go for this plan needs, and what each did."""
        missing, lines = [], []
        for st, expect in sorted(starts_needed(info).items()):
            e = self.find_start(info['key'], os_sha, st, expect)
            want = 'pass' if expect is None else 'stop in [%s]' % expect
            if e:
                lines.append('  start %s: %s (%s)' % (st, e.get('line') or want, e.get('run_dir') or stamp(e['time'])))
            else:
                missing.append('%s (must %s)' % (st, want))
        return missing, lines

    def note_emu(self, s, unit, what, taints):
        """Something done on this session's emulator, which a later pass on it ran after. taints:
        it wrote state outside any gated plan (an emulator-only plan, steps or data writes)."""
        e = self.emulators.get((s.sid, unit))
        if e is not None:
            e.setdefault('history', []).append(dict(what=what, taints=bool(taints)))

    # -- plans --

    def plan_info(self, path):
        """-> dict(settings, steps, unit, key, flash, flash_sha, os_sha, refs) for a plan file. The
        key names what an emulator pass vouches for: unit, steps, reference screens, the OS file
        it flashes and the OS it runs on (`os = FILE`, the build its emulator boots)."""
        runner()
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise Refused('no plan file %s' % path)
        try:
            settings, steps = testplan.parse(path)
        except (ValueError, OSError) as e:
            raise Refused('plan does not parse: %s' % e)
        for name, lines in steps:
            for l in lines:
                try:
                    shlex.split(l, comments=True)
                except ValueError as e:
                    raise Refused('[%s] %r does not parse (%s): quote or drop the stray quote mark' % (name, l, e))
        fmt = settings.get('format', '1')
        if fmt not in PLAN_FORMATS:
            raise Refused('plan format %s; this server reads format %s' % (fmt, ', '.join(PLAN_FORMATS)))
        if plansections.used(steps):
            if fmt != plansections.FORMAT:
                raise Refused('independent, always and recover sections need `format = %s` in the plan, so that an '
                              'elkbench that does not know them refuses it' % plansections.FORMAT)
            if not getattr(testplan, 'PLAN_SECTIONS', None):
                raise Refused('this analoghealth does not know independent, always and recover sections (no '
                              'tools/runsections.py): it would run them as any other section')
        here = os.path.dirname(path)
        rel = lambda p: os.path.normpath(p if os.path.isabs(p) else os.path.join(here, p))
        unit = settings.get('unit', 'rytm')
        self.unit(unit, need_runner='plan')
        if UNITS[unit]['runner'] == 'digirun':
            need(DIGIHEALTH, 'digihealth', 'the Digitone/Digitakt runner (digihealth)')
            bad = sorted({l.split()[0].lower() for _, lines in steps for l in lines if l.split()}
                         & no_steps(unit))
            if bad:
                raise Refused('a %s plan cannot %s (digirun has no such steps there)' % (unit, ', '.join(bad)))
        din = din_steps([l for _, lines in steps for l in lines])
        if din and din_refusal(unit):
            raise Refused('%s: %s' % (din[0], din_refusal(unit)))
        flash = rel(settings['flash']) if settings.get('flash') else None
        if flash and UNITS[unit].get('flash_chunk'):
            raise Refused('a %s plan cannot flash: testplan sends elkflash\'s default chunks, and the %s '
                          'needs %d-byte ones. Flash with the flash tool, then run the plan'
                          % (unit, unit, UNITS[unit]['flash_chunk']))
        if flash and not os.path.isfile(flash):
            raise Refused('the plan flashes %s, which does not exist' % flash)
        flash_sha = sha256(flash) if flash else None
        # os = FILE: the OS on the unit when the plan starts, so the build its emulator boots. A
        # flash plan names it (its pass is of one transition: this OS, then its flash).
        os_file = rel(settings['os']) if settings.get('os') else None
        if os_file and not os.path.isfile(os_file):
            raise Refused('the plan runs on %s (os =), which does not exist' % os_file)
        os_sha = sha256(os_file) if os_file else None
        # writes = SLOTS: test slots stock itself writes during the plan (no save-project step)
        try:
            stock_writes = stock_write_slots(settings.get('writes'))
        except ValueError as e:
            raise Refused(str(e))
        refs = rel(settings.get('refs', 'refs'))
        ref_files = sorted(f for f in os.listdir(refs) if f.endswith('.bin')) if os.path.isdir(refs) else []
        ref_sums = [(f, sha256(os.path.join(refs, f))) for f in ref_files]
        # send in a plan: a file an earlier capture step saved in the run folder, or an absolute
        # path, which must hold dumps only (as steps' send) and is part of what a pass vouches for
        captured, send_sums, drive_puts = set(), [], []
        for _, lines in steps:
            for l in lines:
                w = shlex.split(l, comments=True)
                if not w:
                    continue
                if w[0].lower() == 'capture' and len(w) > 1:
                    captured.add(w[1])
                elif w[0].lower() == 'send' and len(w) > 1 and w[1] not in captured:
                    if not os.path.isabs(w[1]):
                        raise Refused('send %s: a plan sends an absolute path, or a file an earlier '
                                      'capture step saved' % w[1])
                    self.check_dumps(w[1], here)
                    send_sums.append((w[1], sha256(w[1])))
                elif w[0].lower() == 'drive-put':
                    put = drive_put_args(w)
                    if not os.path.isabs(put[0]) or not os.path.isfile(put[0]):
                        raise Refused('drive-put %s: a plan uploads a WAV by its absolute path, and the '
                                      'file must exist' % put[0])
                    drive_puts.append((l.split('#')[0].strip(), put[0], sha256(put[0]),
                                       os.path.getsize(put[0]), put[1]))
        # start = START: the plan's own run starts from that built-in start, not a fresh emulator
        # (a plan for a state only a start leaves, such as a project loaded from a cleared slot)
        home = (settings.get('start') or '').strip().lower() or None
        if home == 'fresh':
            home = None
        if home:
            if settings.get('emulator', 'no').lower() == 'yes':
                raise Refused('start = %s is for hardware plans (an emulator plan runs where it is run)' % home)
            if flash:
                raise Refused('start = %s: a plan that flashes starts on the OS before its flash, where no '
                              'built-in start is built' % home)
            start_chain(unit, home)
            if home in plancheck.expected_stops(steps):
                raise Refused('start = %s, and a contrast says the run from %s stops: the plan\'s own run '
                              'must pass from its start' % (home, home))
        vouched = {'unit': unit, 'steps': steps, 'flash': flash_sha, 'refs': ref_sums}
        if send_sums:                 # left out otherwise, so earlier passes still count
            vouched['sends'] = send_sums
        if drive_puts:                # likewise: the WAVs a plan's drive-put steps upload
            vouched['drive_puts'] = [(f, d, path) for _l, f, d, _n, path in drive_puts]
        # mods-put: the files a plan uploads to /mods are part of what its pass vouches for
        mods_lines = [l for _, lines in steps for l in lines if modsteps.is_mods_step(l)]
        mods_files = []
        if mods_lines:
            try:
                mods_files = [(f, sha256(f), os.path.getsize(f)) for f in modsteps.put_files(steps, here, unit)]
            except ValueError as e:
                raise Refused(str(e))
            vouched['mods'] = [(os.path.basename(f), d) for f, d, _n in mods_files]
        # owner-mods = clear-for-run: the run starts from an empty owner store (ownerclear.py); the pass
        # vouches for the setting only, nothing of the unit's store
        try:
            owner_clear = ownerclear.setting(settings.get(ownerclear.SETTING))
        except ValueError as e:
            raise Refused(str(e))
        if owner_clear:               # left out otherwise, so earlier passes still count
            vouched['owner_mods'] = ownerclear.VALUE
        if home:
            vouched['start'] = home
        if stock_writes:              # left out otherwise, so earlier passes still count
            vouched['writes'] = sorted(stock_writes)
        # runtime-start: the scripts a plan runs as the emulator's host are part of what its pass vouches for
        try:
            runtimes = emuruntime.check(steps, here)
            names = [n for n, _ in steps]
            if runtimes and settings.get('snapshot-after') in names:
                emuruntime.check(steps, here, names.index(settings['snapshot-after']) + 1)
        except ValueError as e:
            raise Refused(str(e))
        if runtimes:
            if UNITS[unit].get('runner') is not True or not UNITS[unit].get('emu_exe'):
                raise Refused('runtime-start runs on the Rytm and A4 emulators (analog-emu); not on the %s' % unit)
            vouched['runtime'] = [(os.path.relpath(p, here), sha256(p), a) for p, a in runtimes]
        old_key = hashlib.sha256(json.dumps(vouched, sort_keys=True).encode()).hexdigest()
        if os_sha:                    # left out otherwise, so earlier passes still count
            vouched['os'] = os_sha
        key = hashlib.sha256(json.dumps(vouched, sort_keys=True).encode()).hexdigest()
        writes = [l for _, lines in steps for l in lines
                  if l.split()[0].lower() in ('save-project', 'save-kit', 'send')]
        self.check_stats(unit, flash_sha, {l.split()[0].lower() for _, lines in steps for l in lines
                                           if l.split()}, 'the OS this plan flashes')
        # snapshot-after = SECTION: the steps up to and including SECTION are setup, which an
        # emulator run may skip by resuming a snapshot taken after a passing run of them.
        after = settings.get('snapshot-after')
        setup = None
        if after:
            names = [n for n, _ in steps]
            if after not in names:
                raise Refused('snapshot-after names no section of the plan: %r' % after)
            setup = names.index(after) + 1
            odd = [n for n in names[:setup] if plansections.kind(n)]
            if odd:
                raise Refused('snapshot-after = %r: the setup holds [%s], and an independent, always or recover section '
                              'builds no state' % (after, odd[0]))
            # the emulator skips (hardware) sections: with nothing else after the setup, every
            # run that resumes the snapshot (and the setup run's second part) has no step and fails
            if not any(ls for n, ls in plansections.before_cleanup(steps[setup:]) if not n.endswith('(hardware)')):
                raise Refused('snapshot-after = %r leaves no section the emulator runs after it (only '
                              '(hardware) ones or none): name an earlier section, so steps the emulator '
                              'can check run after each resume' % after)
        cycles = power_cycles(steps)
        if cycles:
            self.check_power_cycles(unit, steps, flash, setup)
        plugs = replugs(steps)
        if plugs:
            self.check_replugs(unit, steps, flash, setup)
        plays = usb_audio_plays(steps)
        if plays:
            self.check_usb_audio(unit, steps, setup)
        if mods_lines:
            self.check_mods_steps(unit, steps, flash, setup, here)
        if owner_clear:
            self.check_owner_clear(unit, flash, setup, settings)
        owner_putback = self.check_owner_putback(steps, owner_clear)
        # the plan checker's rules (plancheck.py): errors refuse the go, flags go into it
        check = plancheck.check(steps, unit=unit, refs=refs, flash=flash,
                                stock=bool(flash_sha) and self.is_stock(unit, flash_sha), os_file=os_file,
                                emulator=settings.get('emulator', 'no').lower() == 'yes',
                                starts=tuple(unit_starts(unit)), here=here)
        return dict(path=path, here=here, settings=settings, steps=steps, unit=unit, key=key, check=check,
                    old_key=old_key, os_file=os_file, os_sha=os_sha, flash=flash, flash_sha=flash_sha, refs=refs, writes=writes, stock_writes=stock_writes, setup=setup, din=bool(din),
                    audio_waits=audio_waits(steps), power_cycles=cycles, replugs=plugs, usb_audio=plays, home=home,
                    mods_steps=mods_lines, mods_files=mods_files, stages=stage_steps(steps),
                    owner_clear=owner_clear, owner_putback=owner_putback, runtime=runtimes,
                    drive_puts=drive_puts,
                    name=settings.get('name') or os.path.splitext(os.path.basename(path))[0],
                    emulator=settings.get('emulator', 'no').lower() == 'yes', rel=rel)

    def check_power_cycles(self, unit, steps, flash, setup):
        """Refused unless this plan's `power-cycle` steps can run: on the Rytm and A4 (analog-emu's
        --power-off), alone on their line, outside (hardware) sections and the setup, in a plan
        that flashes nothing, and each followed by steps (the readback the power cycle is for)."""
        if UNITS[unit].get('emulator') == 'digiemu':
            if not self.digiemu_has_power_off():
                raise Refused('power-cycle on the %s needs a digiemu whose tools/usbrun.py has --power-off '
                              '(the power-off save); tools.digiemu has none' % unit)
        elif not UNITS[unit].get('emu_exe'):
            raise Refused('power-cycle runs on the Rytm, A4 and Digitone (an emulator with a power-off '
                          'save); the %s emulator has none' % unit)
        if flash:
            raise Refused('a plan with power-cycle cannot flash: flash in a plan of its own, then power cycle')
        for i, (name, lines) in enumerate(steps):
            for l in lines:
                if not is_power_cycle(l):
                    continue
                if len(shlex.split(l, comments=True)) > 1 or ';' in l:
                    raise Refused('[%s] %r: power-cycle takes nothing more, on a line of its own' % (name, l))
                if name.endswith('(hardware)'):
                    raise Refused('[%s] power-cycle in a (hardware) section: the emulator skips those, so its '
                                  'pass would not cover the power cycle' % name)
                if setup and i < setup:
                    raise Refused('[%s] power-cycle in the setup (snapshot-after): a setup snapshot cannot '
                                  'hold a power cycle; put it after the setup' % name)
        for n, part in enumerate(power_cycle_parts(plansections.before_cleanup(steps))[1:], 1):
            if not any(plancheck.is_assert(plancheck.words(l)) for _, ls in part for l in ls):
                raise Refused('power cycle %d has no machine assertion after it (an expect-screen of what it '
                              'had to keep, before the next power cycle or the end): a readback judged by eye '
                              'proves nothing about the card' % n)

    def check_replugs(self, unit, steps, flash, setup):
        """Refused unless this plan's `replug-usb` steps can run: on a unit analogrun drives (the
        Rytm and A4), alone on their line, outside (hardware) sections and the setup, in a plan
        that flashes nothing, and each followed by a machine assertion before the next stage step
        or the end (that the unit answers on the new connection: a ping, an expect-screen; a
        `try` readout checks nothing)."""
        if UNITS[unit].get('runner') is not True:
            raise Refused('replug-usb runs on the Rytm and A4 (analogrun plans); the %s has none' % unit)
        if flash:
            raise Refused('a plan with replug-usb cannot flash: flash in a plan of its own, then replug')
        for i, (name, lines) in enumerate(steps):
            for l in lines:
                if not is_replug_usb(l):
                    continue
                if len(shlex.split(l, comments=True)) > 1 or ';' in l:
                    raise Refused('[%s] %r: replug-usb takes nothing more, on a line of its own' % (name, l))
                if name.endswith('(hardware)'):
                    raise Refused('[%s] replug-usb in a (hardware) section: the emulator skips those, so its '
                                  'run would not cover the part boundary' % name)
                if setup and i < setup:
                    raise Refused('[%s] replug-usb in the setup (snapshot-after): a setup snapshot cannot '
                                  'hold a replug; put it after the setup' % name)
        between, n = stage_steps(steps), 0
        for i, part in enumerate(stage_parts(plansections.before_cleanup(steps))[1:]):
            if not is_replug_usb(between[i]):
                continue
            n += 1
            if not any(plancheck.is_assert(plancheck.words(l)) for _, ls in part for l in ls):
                raise Refused('USB replug %d has no machine assertion after it (a ping or an expect-screen '
                              'before the next power cycle, replug, mods step or the end): the run must see the '
                              'unit answer on the new connection; a try readout checks nothing' % n)

    def check_usb_audio(self, unit, steps, setup):
        """Refused unless this plan's `usb-audio play SECS` steps can run: on the Rytm (analog-emu's
        class-compliant host knows its USB AUDIO/MIDI mode), alone on their line with SECS 1..600,
        outside (hardware) sections and the setup (a snapshot cannot hold the host's state)."""
        if unit != 'rytm' or UNITS[unit].get('emulator') == 'digiemu':
            raise Refused('usb-audio play runs on the Rytm (analog-emu\'s USB AUDIO/MIDI host); not on the %s' % unit)
        for i, (name, lines) in enumerate(steps):
            for l in lines:
                if not is_usb_audio_play(l):
                    continue
                if ';' in l or usb_audio_secs(l) is None:
                    raise Refused('[%s] %r: usb-audio play takes the seconds to play (1-%d), on a line of its own'
                                  % (name, l, USB_AUDIO_MAX))
                if name.endswith('(hardware)'):
                    raise Refused('[%s] usb-audio play in a (hardware) section: the emulator skips those, so its '
                                  'pass would not cover it' % name)
                if setup and i < setup:
                    raise Refused('[%s] usb-audio play in the setup (snapshot-after): a setup snapshot cannot hold '
                                  'the USB host\'s state; put it after the setup' % name)

    def emu_usb_audio_args(self, unit, plays, switch=False):
        """analog-emu arguments for its class-compliant USB audio host: --usb-audio-idle (with
        --stdin-commands) when a plan has `usb-audio play` steps, so it plays only in them;
        --usb-audio when the emulator tool's call asks for the USB CONFIG switch at 9 s
        (usb_audio). Refused when this analog-emu has no such host."""
        if not plays and not switch:
            return []
        if UNITS[unit].get('emulator') == 'digiemu' or unit != 'rytm':
            raise Refused('the USB AUDIO/MIDI host is analog-emu\'s, for the Rytm; not on the %s' % unit)
        if '--usb-audio-idle' not in self.emu_help(unit):
            raise Refused('this analog-emu (%s) has no USB AUDIO/MIDI host (--usb-audio, --usb-audio-idle): build '
                          'one from analog-emu branch usb-audio-host' % ANALOG_EMU)
        return (['--usb-audio'] if switch else []) + (['--usb-audio-idle'] if plays else [])

    def usb_audio_stage(self, s, unit, job, tgt, line, n, of):
        """A stage for the plan's `usb-audio play SECS` n (of `of`). In the emulator: `usb-audio
        play SECS` on analog-emu's stdin; its log must then say the host streamed (it selected the
        audio alternate settings of a USB AUDIO/MIDI device) and stopped after SECS s of emulated
        time. On the unit, the run waits until the person has played audio from the computer and
        said so (listen_done)."""
        secs = usb_audio_secs(line)
        if tgt == 'emulator':
            def play(rc, out):
                e = self.emulators.get((s.sid, unit))
                if not e or e['proc'].poll() is not None:
                    return 1, 'fail: usb-audio play: this session\'s %s emulator is not running\n' % unit
                if not e.get('usb_audio'):
                    return 1, ('fail: usb-audio play: the emulator did not start with --usb-audio-idle '
                               '(give build, so a fresh one starts with it)\n')
                with open(e['log'], encoding='utf-8', errors='replace') as fh:
                    seen = len(fh.read())
                try:
                    e['proc'].stdin.write(b'usb-audio play %g\n' % secs)
                    e['proc'].stdin.flush()
                except (OSError, ValueError, AttributeError):
                    return 1, 'fail: usb-audio play: the emulator takes no commands (%s)\n' % e['log']
                limit = secs * 20 + 60
                end, text = time.time() + limit, ''
                while time.time() < end and e['proc'].poll() is None:
                    with open(e['log'], encoding='utf-8', errors='replace') as fh:
                        text = fh.read()[seen:]
                    if 'usb audio: stop' in text or 'usb audio: not played' in text:
                        break
                    time.sleep(0.5)
                said = [l for l in text.splitlines() if l.startswith(USB_AUDIO_LOG)]
                if 'usb audio: not played' in text:
                    return 1, ('fail: usb-audio play: no USB AUDIO/MIDI device enumerated (switch USB CONFIG '
                               'first): %s (%s)\n' % (said[-1], e['log']))
                if 'usb audio: streaming' not in text or 'usb audio: stop' not in text:
                    return 1, ('fail: usb-audio play: the host did not stream and stop within %d s: %s (%s)\n'
                               % (limit, '; '.join(said) or 'nothing said', e['log']))
                return 0, 'ok usb-audio play %g: %s\n' % (secs, '; '.join(said))
        else:
            def play(rc, out):
                what = USB_AUDIO_HAND % (unit, secs, ' (%d of %d)' % (n, of) if of > 1 else '')
                if self.wait_by_hand(job, {'what': what, 'usb_audio': True}):
                    return 1, 'cancelled at the USB audio play by hand\n'
                return 0, 'ok usb-audio play %g by hand: %s said it is done\n' % (secs, PERSON)
        play.__name__ = 'USB audio play %d (%g s%s)' % (n, secs, ', emulator: silence from its class-compliant host'
                                                       if tgt == 'emulator' else ', by hand, waits for the person')
        return play

    def check_mods_steps(self, unit, steps, flash, setup, here):
        """Refused unless this plan's Drive Loader steps (modsteps.py) can run: on a unit with a
        +Drive and modsgate set, alone on their line, outside (hardware) sections and the setup,
        in a plan that flashes nothing (the base is flashed, or reflashed for a reboot, in a plan
        of its own), each parsing."""
        if not UNITS[unit].get('mods'):
            raise Refused('mods steps run on the Rytm and the A4 (the Drive Loader\'s /mods); the %s has none' % unit)
        need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
        if flash:
            raise Refused('a plan with mods steps cannot flash: flash (or reflash the base to reboot) in a plan '
                          'of its own, then run the mods steps')
        for i, (name, lines) in enumerate(steps):
            for l in lines:
                if not modsteps.is_mods_step(l):
                    continue
                if ';' in l:
                    raise Refused('[%s] %r: a mods step goes on a line of its own' % (name, l))
                try:
                    modsteps.parse(l, here, unit)
                except ValueError as e:
                    raise Refused('[%s] %s' % (name, e))
                if name.endswith('(hardware)'):
                    raise Refused('[%s] %s in a (hardware) section: the emulator skips those, so its pass would '
                                  'not cover it' % (name, modsteps.op_of(l)))
                if setup and i < setup:
                    raise Refused('[%s] %s in the setup (snapshot-after): a setup snapshot holds no /mods state; '
                                  'put it after the setup' % (name, modsteps.op_of(l)))

    def check_owner_clear(self, unit, flash, setup, settings):
        """owner-mods = clear-for-run: on a unit with a Drive Loader and modsgate, in a plan that flashes
        nothing and has no setup snapshot (a snapshot holds no /mods state). Whether the loader answers
        TELOS protocol 3 is the unit's: run start asks INFO before any write, and the go refuses when the
        emulator pass or the unit's last recorded INFO says less (owner_clear_gate)."""
        if not UNITS[unit].get('mods'):
            raise Refused('owner-mods = clear-for-run: the %s has no Drive Loader /mods' % unit)
        need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
        if flash:
            raise Refused('owner-mods = clear-for-run: a plan that flashes cannot clear the owner\'s mods (the clear '
                          'runs on the loader the unit runs); flash in a plan of its own')
        if setup:
            raise Refused('owner-mods = clear-for-run with snapshot-after: a setup snapshot holds no /mods state, so a '
                          'resumed run would skip the clear; leave snapshot-after out')
        if settings.get('emulator', 'no').lower() == 'yes':
            raise Refused('owner-mods = clear-for-run is for hardware plans (their emulator twin clears too)')

    @staticmethod
    def check_owner_putback(steps, owner_clear):
        """`owner-mods put-back` (go scope, decided 2026-12-20): only in an owner-mods = clear-for-run
        plan, once, as its last step line, so nothing of the plan runs on the store it puts back.
        -> True when the plan has it."""
        bad = [n for n, ls in steps if plancheck.on_fail(n) for l in ls if modsteps.op_of(l) == 'owner-mods']
        if bad:
            raise Refused('[%s] owner-mods put-back in an [on fail] section: a readout after a failure changes '
                          'nothing (release puts the store back after a failed run)' % bad[0])
        lines = [(n, l) for n, ls in steps if not plancheck.on_fail(n) for l in ls if l.split('#')[0].strip()]
        at = [i for i, (_n, l) in enumerate(lines) if modsteps.op_of(l) == 'owner-mods']
        if not at:
            return False
        if not owner_clear:
            raise Refused('[%s] owner-mods put-back in a plan without owner-mods = clear-for-run: there is no '
                          'owner store cleared for it to put back' % lines[at[0]][0])
        if len(at) > 1 or at[0] != len(lines) - 1:
            raise Refused('[%s] owner-mods put-back is the plan\'s last step, once: nothing after it runs on '
                          'the store it puts back' % lines[at[0]][0])
        return True

    def owner_chain(self, infos):
        """Go scope of owner-mods = clear-for-run (decided 2026-12-20), over a go's plans in order ->
        ({plan index: (role, first plan info)}, [errors]). Per unit: the first plan that carries the
        setting clears the owner store for the go (role 'clears'); every later plan of the unit up to
        the one ending with `owner-mods put-back` carries it too and finds the store cleared ('finds');
        the put-back plan is the go's last that carries it. A plan of the unit between them without
        the setting (a flash too: the setting refuses flashing plans) is refused: it would run on a
        cleared store the go did not gate it on, and a stock flash would leave nothing to put it back
        with. A go that leaves the store cleared (no put-back) is refused."""
        roles, errors, at = {}, [], {}          # unit -> (state 'cleared' | 'back', first info, put-back info)
        for i, info in enumerate(infos):
            st, first, back = at.get(info['unit'], (None, None, None))
            if info.get('owner_clear'):
                if st == 'back':
                    errors.append('%s carries owner-mods = clear-for-run after %s put the %s\'s owner store back: '
                                  'one clear per go (put it back in the go\'s last such plan)'
                                  % (info['name'], back['name'], info['unit']))
                    continue
                roles[i] = ('finds' if st == 'cleared' else 'clears', first or info)
                at[info['unit']] = ('back', first or info, info) if info.get('owner_putback') else \
                    ('cleared', first or info, None)
            elif st == 'cleared':
                errors.append('%s runs on the %s while the owner store is cleared for the go (by %s) and does not '
                              'carry owner-mods = clear-for-run%s: every plan of the unit from the first that '
                              'clears to the one ending with owner-mods put-back carries it' % (
                                  info['name'], info['unit'], first['name'],
                                  ' (it flashes: put the store back in the plan before it)' if info['flash'] else ''))
        for u, (st, first, _b) in sorted(at.items()):
            if st == 'cleared':
                errors.append('the go leaves the %s\'s owner store cleared (by %s): its last owner-mods = '
                              'clear-for-run plan ends with owner-mods put-back, so the store is back before '
                              'anything later (a stock flash) and its emulator pass covers the put-back'
                              % (u, first['name']))
        return roles, errors

    @staticmethod
    def owner_role_gate(info, ep, role, first):
        """-> the reason a plan's emulator pass does not stand for its place in the go's clear, or None.
        A pass recorded before go scope cleared the store itself (no owner_start): it stands for 'clears'."""
        got = (ep or {}).get('owner_start') or 'cleared'
        if role == 'clears' and got != 'cleared':
            return ('its emulator pass found the owner store already cleared (by %s), and in this go it is the '
                    'first plan of the %s that carries the setting, so it clears: run it on the emulator from a '
                    'store it clears (a fresh build, or the chain from its start)'
                    % (ep.get('owner_cleared_by') or '?', info['unit']))
        if role == 'finds':
            if got != 'found':
                return ('its emulator pass cleared the owner store itself, and in this go %s clears it first: run '
                        'it on the emulator after %s in the chain, so its pass starts from the store %s cleared'
                        % (first['name'], first['name'], first['name']))
            if os.path.normcase(ep.get('owner_cleared_by') or '') != os.path.normcase(first['path']):
                return ('its emulator pass ran on a store %s cleared, and in this go %s clears it: run the chain '
                        'from %s on the emulator' % (ep.get('owner_cleared_by') or '?', first['name'], first['name']))
        return None

    @staticmethod
    def owner_role_line(role, first, info):
        what = ('clears it for the go (before its first step)' if role == 'clears' else
                'finds it cleared by %s of this go (no second clear)' % first['name'])
        return 'owner store: this plan %s%s' % (what, '; it ENDS WITH owner-mods put-back: ~T active written '
                                                'back first, then the owner\'s store from the backup manifest, '
                                                'restarted and read back' if info.get('owner_putback') else
                                                '; the store stays cleared after it (~T items as it leaves them)')

    def check_owner_not_cleared(self, unit, what):
        """A hardware flash while the unit's owner store is cleared (a failed plan of the go left it so)
        is refused: on another OS, stock above all, no protocol-3 loader would be there to put it back."""
        rec = ownerclear.pending(ownerclear.state_path(STATE, unit, 'hardware'))
        if rec:
            raise Refused('%s refused: the %s\'s owner store is cleared and not back (%s, by %s, backup %s), and '
                          'only the loader it was cleared on puts it back. Release now (accept_non_stock, the note '
                          'saying why) puts it back on this loader first; then claim again for the flash'
                          % (what, unit, rec.get('status'), rec.get('plan') or '?',
                             os.path.dirname(rec.get('manifest') or '?')))

    def owner_go_known(self, unit):
        proto, t = self.last_hardware_protocol(unit)
        return ('the %s\'s loader last answered TELOS protocol %d on hardware (%s)' % (unit, proto, stamp(t))
                if proto is not None else 'no hardware TELOS INFO of the %s recorded yet: run start asks it' % unit)

    def owner_state(self, s, unit, tgt):
        return ownerclear.state_path(STATE, unit, tgt, s.sid)

    def owner_telos(self, s, unit, tgt, log):
        return ownerclear.Telos(lambda *a: self.modsgate(s, unit, tgt, log, *a, timeout=900), log=log)

    def last_hardware_protocol(self, unit):
        """-> (protocol, time) the unit's loader last answered TELOS INFO with on hardware, or (None, None)."""
        r = read_json(os.path.join(STATE, 'unit-state', unit + '-telos.json'), {})
        return r.get('protocol'), r.get('time')

    def owner_flash_accepts(self, ep, flashed):
        """-> True when an earlier plan of the same go flashes the unit with the very build the
        clear-for-run plan's emulator pass ran on (ep['os'] and flash_sha are both the .syx's sha256),
        and that pass cleared the owner store on TELOS protocol 3. flashed: (plan name, sha) or None.
        Run start still asks INFO before any write (ownerclear.preflight)."""
        return bool(flashed and ep and ep.get('os') and ep.get('os') == flashed[1]
                    and (ep.get('owner_protocol') or 0) >= ownerclear.OWNER_PROTOCOL)

    def owner_flash_line(self, unit, flashed):
        proto, _t = self.last_hardware_protocol(unit)
        return ('hardware INFO said %d; accepted because plan %s flashes %s, run start re-asks INFO'
                % (proto, flashed[0], flashed[1]))

    def owner_clear_gate(self, info, ep, flashed=None):
        """-> the reasons a go for an owner-mods = clear-for-run plan is refused now ([] when none).
        flashed: (name, sha) of the last earlier plan in the same go that flashes this unit, or None;
        with owner_flash_accepts it stands in for a lower last hardware INFO."""
        out = []
        if ep and (ep.get('owner_protocol') or 0) < ownerclear.OWNER_PROTOCOL:
            out.append('its emulator pass did not clear the owner store on a TELOS protocol-3 loader (it saw %s): '
                       'run_plan target emulator on a drive-loader-ar2 0.24 / drive-loader-a4mk2 0.11 build'
                       % (ep.get('owner_protocol') if ep.get('owner_protocol') is not None else 'no clear'))
        proto, _t = self.last_hardware_protocol(info['unit'])
        if proto is not None and proto < ownerclear.OWNER_PROTOCOL and not self.owner_flash_accepts(ep, flashed):
            out.append('the %s\'s loader last answered TELOS protocol %d on hardware: owner-mods = clear-for-run '
                       'needs drive-loader-ar2 0.24 / drive-loader-a4mk2 0.11 (protocol 3) on the unit'
                       % (info['unit'], proto))
        rec = ownerclear.pending(ownerclear.state_path(STATE, info['unit'], 'hardware'))
        if rec:
            out.append('the %s\'s owner store is cleared and not yet back (backup %s, %s): release restores it '
                       'first' % (info['unit'], os.path.dirname(rec.get('manifest') or '?'), rec.get('status')))
        return out

    def owner_clear_stage(self, s, unit, tgt, info):
        """The first stage of an owner-mods = clear-for-run plan. Go scope (decided 2026-12-20): the
        go's first such plan of the unit clears, the later ones find the store cleared and keep it so.
        Clearing: TELOS protocol 3 and no pending .new (before any write), the owner's store backed up
        with its manifest on disk, then switched off, restarted, deleted and listed empty (ownerclear.py).
        The record on disk names the manifest, the session, the go and the plan that cleared; the go's
        owner-mods put-back step or release puts the store back from it.
        On the unit the plan's emulator pass says which it must be (info['owner_role']: 'cleared' or
        'found'): a plan whose pass cleared does not run on a store this go already cleared, and one whose
        pass found it cleared does not clear (precondition first). In the emulator it clears when no
        record of this session is pending, else finds; the pass records which (owner_run)."""
        folder = s.folder(unit) if tgt == 'hardware' else os.path.join(s.folder(unit), 'emulator')
        want = info.get('owner_role') if tgt == 'hardware' else None
        go = info.get('go') if tgt == 'hardware' else None

        def run(rc, out):
            os.makedirs(folder, exist_ok=True)
            log, path = [], self.owner_state(s, unit, tgt)
            tel = self.owner_telos(s, unit, tgt, log)
            s.owner_run.pop((unit, tgt), None)
            try:
                rec = ownerclear.pending(path)
                if rec and (rec.get('status') != 'cleared' or rec.get('session') != s.sid
                            or (tgt == 'hardware' and rec.get('go') != go)):
                    return 1, ('fail owner-mods clear-for-run: the owner store is already cleared and not back (%s, '
                               'backup %s, by session %s%s): nothing written; release puts it back first\n' % (
                                   rec.get('status'), os.path.dirname(rec.get('manifest') or '?'),
                                   (rec.get('session') or '?')[:8],
                                   ', another go' if rec.get('session') == s.sid and rec.get('status') == 'cleared'
                                   else ''))
                if want == 'found' and not rec:
                    return 1, ('fail owner-mods clear-for-run: this plan\'s emulator pass ran on a store an earlier '
                               'plan of the go cleared, and no plan of this go has cleared the %s\'s: nothing '
                               'written (run the go\'s plans in order)\n' % unit)
                if want == 'cleared' and rec:
                    return 1, ('fail owner-mods clear-for-run: this plan\'s emulator pass cleared the store itself, '
                               'and %s of this go has cleared it already (backup %s): nothing written\n'
                               % (rec.get('plan') or '?', os.path.dirname(rec['manifest'])))
                inf = ownerclear.preflight(tel)
                s.owner_seen[(unit, tgt)] = inf['protocol']
                if rec:
                    # cleared by an earlier plan of this go and kept cleared: the same backup stands
                    left = [e['name'] for e in tel.entries() if not ownerclear.is_test(e['name'])]
                    if left:
                        return 1, ('fail owner-mods clear-for-run: the store was cleared by %s (backup %s) '
                                   'and now lists %s: not cleared again over that backup\n'
                                   % (rec.get('plan') or 'an earlier plan', os.path.dirname(rec['manifest']),
                                      ', '.join(left)))
                    s.owner_run[(unit, tgt)] = dict(start='found', cleared_by=rec.get('plan_path'))
                    return 0, ('ok owner-mods clear-for-run: still cleared for the go by %s (backup %s); no owner '
                               'entry listed (TELOS protocol %d); the run\'s ~T items stay as earlier plans left '
                               'them\n' % (rec.get('plan') or 'an earlier plan', os.path.dirname(rec['manifest']),
                                           inf['protocol']))
                run_folder = os.path.join(folder, 'owner-clear-%s-%s' % (time.strftime('%Y%m%d-%H%M%S'),
                                                                         secrets.token_hex(2)))
                manifest = ownerclear.backup(tel, run_folder, unit, log)
                with open(manifest, encoding='utf-8') as fh:
                    m = json.load(fh)
                ownerclear.record(path, manifest=manifest, manifest_sha256=sha256(manifest), status='backing-up',
                                  session=s.sid, unit=unit, target=tgt, plan=info['name'],
                                  plan_path=info.get('path'), go=go)
                said = ['ok owner-mods backup: %d owner mod(s), active %s, .store %s, .units %s, .tree %d line(s) '
                        'into %s (manifest sha256 %s)' % (
                            len(m['entries']), 'yes' if m['active'] else 'none', 'yes' if m['store'] else 'none',
                            'yes' if m['units'] else 'none', len(m['tree']['lines']), os.path.dirname(manifest),
                            sha256(manifest))]
                said += ownerclear.clear(tel, manifest)
                ownerclear.record(path, status='cleared')
                s.owner_run[(unit, tgt)] = dict(start='cleared', cleared_by=info.get('path'))
                said.insert(1, 'ok owner-mods clear-for-run (TELOS protocol %d): the run starts from an empty owner '
                               'store, kept cleared for the go until its owner-mods put-back or release'
                            % inf['protocol'])
                return 0, '\n'.join(said) + '\n'
            except ownerclear.Fail as e:
                return 1, 'fail owner-mods clear-for-run: %s%s\n' % (e, '' if not ownerclear.pending(path) else
                                                                       '; release puts the owner store back')
            finally:
                with open(os.path.join(folder, 'owner-clear.log'), 'a', encoding='utf-8') as fh:
                    fh.write('\n'.join(log) + '\n')
        run.__name__ = 'owner-mods clear-for-run'
        return run

    def owner_restore(self, s, unit, tgt, log):
        """Puts a cleared owner store back from the record's manifest (ownerclear.restore), and reads it
        back. -> (ok, [lines]); (True, []) when nothing is cleared."""
        path = self.owner_state(s, unit, tgt)
        rec = ownerclear.pending(path)
        if not rec:
            return True, []
        man = rec.get('manifest') or ''
        if not os.path.isfile(man) or (rec.get('manifest_sha256') and sha256(man) != rec['manifest_sha256']):
            ownerclear.record(path, status='restore-failed', why='manifest missing or changed')
            return False, ['owner store NOT put back: its manifest %s is missing or not the one written (sha256)' % man]
        try:
            said, diffs, expected = ownerclear.restore(self.owner_telos(s, unit, tgt, log), man)
        except ownerclear.Fail as e:
            ownerclear.record(path, status='restore-failed', why=str(e))
            return False, ['owner store NOT put back from %s: %s' % (os.path.dirname(man), e)]
        if diffs:
            ownerclear.record(path, status='restore-failed', why='; '.join(diffs))
            return False, ['owner store put back from %s, and it reads back DIFFERENT: %s' % (
                os.path.dirname(man), '; '.join(diffs))] + said
        ownerclear.record(path, status='restored', expected=expected)
        return True, ['owner store put back from %s and read back the same (files, .tree, active order, .store '
                      'fields, .units)%s' % (os.path.dirname(man), ''.join('; expected: ' + x for x in expected))] + said

    def owner_restore_logged(self, s, unit, tgt):
        folder = s.folder(unit) if tgt == 'hardware' else os.path.join(s.folder(unit), 'emulator')
        os.makedirs(folder, exist_ok=True)
        log = []
        try:
            return self.owner_restore(s, unit, tgt, log)
        finally:
            with open(os.path.join(folder, 'owner-restore.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')

    def snapshot_key(self, info, build):
        """What a setup snapshot vouches for: the unit, the emulator binary, the build and the
        card it booted, and the setup steps with the reference screens they check."""
        u = UNITS[info['unit']]
        exe = os.path.join(ANALOG_EMU or '', u.get('emu_exe') or '')
        emulator = sha256(exe) if os.path.isfile(exe) else None
        if u.get('emulator') == 'digiemu':
            emulator = 'digiemu ' + (git_head(DIGIEMU) or 'unknown')
        setup = info['steps'][:info['setup']]
        refs = sorted({shlex.split(l)[1] for _, ls in setup for l in ls
                       if l.split()[0].lower() == 'expect-screen'})
        ref_sums = [(r, sha256(os.path.join(info['refs'], r if r.endswith('.bin') else r + '.bin')))
                    for r in refs if os.path.isfile(os.path.join(info['refs'], r if r.endswith('.bin') else r + '.bin'))]
        card = u.get('emu_card')
        return hashlib.sha256(json.dumps({
            'unit': info['unit'], 'emulator': emulator,
            'build': sha256(build), 'card': sha256(card) if card and os.path.isfile(card) else None,
            'setup': setup, 'refs': ref_sums}, sort_keys=True).encode()).hexdigest()

    def twin(self, info, record_refs, sid, emulator_run=None, sections=None, tag='', hardware=False, flash=True):
        """An emulator twin of a hardware plan, with every path setting made absolute. Its runs
        go in a folder of the session's own (emulator runs of several sessions may start in the
        same second, and testplan names a run folder by the second). With emulator_run, a
        hardware twin instead: the plan as written, plus the `emulator-run` its flash needs (the
        recorded emulator pass), so nobody has to add that line by hand. With hardware (and
        sections), a hardware twin of those sections only: one part of a plan with power-cycle."""
        g, rel = info['settings'].get, info['rel']
        hardware = hardware or bool(emulator_run)
        if hardware:
            lines = ['# written by elkbench for a hardware run of %s' % info['path'],
                     'include = %s' % info['path']] + (
                ['emulator-run = %s' % emulator_run] if emulator_run else []) + [
                     'refs = %s' % info['refs'], 'out = %s' % rel(g('out', 'runs'))]
        else:
            lines = ['# written by elkbench for an emulator run of %s' % info['path'],
                     'include = %s' % info['path'], 'emulator = yes',
                     'port = %s' % UNITS[info['unit']]['emu'],
                     'din =',                  # the unit's interface is not the emulator's
                     'record-refs = %s' % ('yes' if record_refs else 'no'),
                     'refs = %s' % info['refs'],
                     'out = %s' % os.path.join(rel(g('out', 'runs')), 'emu-%s' % sid[:8])]
        for k in ('flash', 'os', 'audio-tools', 'elkflash'):
            if g(k):
                lines.append('%s = %s' % (k, rel(g(k)) if flash or k != 'flash' else ''))
        if g('flash') and not g('elkflash') and ELKFLASH:       # the plan names none: config's checkout
            lines.append('elkflash = %s' % ELKFLASH)
        if not hardware:                               # `wait N audio` is short in the emulator
            if sections is None and info.get('audio_waits'):
                sections = info['steps']
            if sections is not None:
                sections = emulator_steps(sections)
        if sections is not None:                       # only these sections (setup / the rest)
            lines.append('name = %s%s' % (info['name'], tag))
            for name, body in sections:
                lines += ['', '[%s]' % name] + body
        os.makedirs(os.path.join(STATE, 'twins'), exist_ok=True)
        p = os.path.join(STATE, 'twins', '%s-%s-%s%s%s.txt' % (
            re.sub(r'\W+', '-', info['name']), info['key'][:8], sid[:8], '-hw' if hardware else '',
            re.sub(r'\W+', '-', tag)))
        with open(p, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        return p

    # -- approvals --

    def save_approvals(self):
        """An expired go is kept a day, so using it says it expired rather than unknown."""
        with self.lock:
            for t in [t for t, a in self.approvals.items() if time.time() > a['expires'] + 86400]:
                del self.approvals[t]
            write_json(self.approvals_path, self.approvals)

    def valid_go(self, s, token, label):
        """The go `token` names, while this session may use it. Call it with the lock held."""
        a = self.approvals.get(token or '')
        if not a and token:
            raise Refused('%s: approval %s is unknown (not a token approve_plan gave, or a day past '
                          'its expiry); ask %s again with approve_plan' % (label, token, PERSON))
        if not a:
            raise Refused('%s needs a go from %s: approve_plan, then pass its token' % (label, PERSON))
        if a['session'] != s.sid:
            raise Refused('that approval belongs to another session')
        if a.get('ended'):
            raise Refused('that go was ended at %s (end_go): %s' % (stamp(a['ended']), a.get('ended_why', '')))
        if time.time() > a['expires']:
            raise Refused('that approval expired at %s; ask again' % stamp(a['expires']))
        return a

    def use_approval(self, s, token, item, label, check=None):
        """Marks the go's item as used -> the item."""
        with self.lock:
            a = self.valid_go(s, token, label)
            # A go may list the same item more than once (one build flashed again): each
            # listing runs once, so take the first one not yet used.
            same = [it for it in a['items'] if tuple(it['item']) == item]   # lists once through the file
            if check and any(not it['used'] for it in same) and not any(check(it) for it in same):
                raise Refused('%s: the go covers the image recall_take writes under it, and this file is not '
                              'that one (no take under the go has passed yet, or the file changed since)' % label)
            for it in same:
                if not it['used'] and (check is None or check(it)):
                    it['used'] = True
                    self.save_approvals()
                    return it
            if same:
                raise Refused('%s was approved %s and has run; a new run needs a new go'
                              % (label, 'once' if len(same) == 1 else '%d times' % len(same)))
            raise Refused('the approval does not cover %s (it covers: %s)' % (
                label, '; '.join(it['label'] for it in a['items'])))

    def go_hands_over(self, token, item):
        """Whether the go lists `item` with the handover line (go_request)."""
        with self.lock:
            a = self.approvals.get(token or '') or {}
            return any(tuple(it['item']) == item and it.get('handover') for it in a.get('items') or [])

    def open_goes(self):
        """-> {token: go} for the gos still usable: not ended, not expired, an item not yet run."""
        with self.lock:
            return {t: a for t, a in self.approvals.items() if not a.get('ended')
                    and time.time() < a['expires'] and not all(it['used'] for it in a['items'])}

    def asking(self, s):
        """This session's go requests still waiting for an answer (client prompt, popup or thread)."""
        return [j for j in self.jobs.values()
                if j.kind == 'approval' and j.sess is s and j.state in ('asking', 'running')]

    def one_go_at_a_time(self, s, but=()):
        """A second go next to an unused one (a request asked twice, or answered both in the
        thread and on the popup) only holds off a restart: refuse while one is open or asked.
        but: the gos of stopped runs whose units are on hold (an addition is a go of its own)."""
        for j in self.asking(s):
            raise Refused('your go request %s is still waiting for %s\'s answer: status with run_id %s '
                          'gives it, or end_go with request %s withdraws it' % (j.id, PERSON, j.id, j.id))
        mine = sorted(t for t, a in self.open_goes().items() if a['session'] == s.sid and t not in but)
        if mine:
            raise Refused('you have an open go (%s): use it, or end_go it before asking for a new one'
                          % ', '.join(mine))

    def t_end_go(self, s, a):
        """End a go nobody will use, so it no longer holds off a restart for newer code. Ending only
        takes a go away, so any session may end any go, but never one whose session has a hardware
        run going. With `request`, withdraw this session's own go request still waiting for an
        answer. With neither, list the open gos and requests."""
        why = (a.get('note') or '').strip() or 'no reason given'
        rid, token = a.get('request'), a.get('approval')
        if rid:
            job = self.jobs.get(rid)
            if not job or job not in self.asking(s):
                raise Refused('no go request %s of this session is waiting for an answer' % rid)
            out = job.settle(False, 'end_go (withdrawn by the session: %s)' % why)
            note = ' (the popup on the PC stays up until it is answered or times out; its answer is ignored)' \
                if self.dialog.locked() else ''
            return ['ok: request %s withdrawn%s' % (rid, note)] + out[1:]
        if not token:
            with self.lock:
                goes = self.open_goes()
                asked = [j for j in self.jobs.values() if j.kind == 'approval' and j.state in ('asking', 'running')]
                lines = ['%s: session %s, covers %s, %d of %d run, expires %s' % (
                    t, g['session'][:8], '; '.join(it['label'] for it in g['items']),
                    sum(it['used'] for it in g['items']), len(g['items']), stamp(g['expires']))
                    for t, g in sorted(goes.items())]
                lines += ['%s: go request of session %s still waiting for an answer' % (j.id, j.sess.sid[:8])
                          for j in asked]
            return ['ok: %d open go(s), %d request(s) waiting' % (len(goes), len(asked))] + lines
        with self.lock:
            g = self.approvals.get(token)
            if not g:
                raise Refused('no go %s (unknown, or a day past its expiry)' % token)
            if g.get('ended'):
                raise Refused('go %s was already ended at %s' % (token, stamp(g['ended'])))
            if time.time() > g['expires']:
                raise Refused('go %s already expired at %s' % (token, stamp(g['expires'])))
            going = [j for j in self.running() if j.sess.sid == g['session'] and j.target == 'hardware'
                     and j.kind not in ('approval', 'heard')]
            if going:
                raise Refused('go %s has a run going (%s): let it end first' % (
                    token, ', '.join('%s %s' % (j.id, j.desc) for j in going)))
            g['ended'], g['ended_why'] = time.time(), why
            g['ended_by'] = s.sid
            self.save_approvals()
        self.log_line({'session': s.sid, 'end_go': token, 'of': g['session'], 'why': why,
                       'unused': [it['label'] for it in g['items'] if not it['used']]})
        return ['ok: go %s ended (%s); it no longer holds off a restart' % (
            token, 'your own' if g['session'] == s.sid else 'of session %s' % g['session'][:8])]

    def give_back(self, token, item):
        """A run that never started (refused after the approval was checked) keeps its go."""
        with self.lock:
            for it in reversed(self.approvals.get(token, {}).get('items', [])):
                if tuple(it['item']) == item and it['used']:      # the one use_approval took
                    it['used'] = False
                    self.save_approvals()
                    return

    # -- a second try, and a hold after a stop (secondtry.py) --

    def unit_left(self, s, u):
        """What this session has changed on `u` besides its projects, as a run finds it: the OS, its items in
        /mods, a changed /mods/active, the owner's mods cleared."""
        folders, files = claim_mods_items(u)
        return {'os': list(s.os_left.get(u) or []), 'mods': sorted(folders + files),
                'active': (u, 'hardware') in s.mods_saved,
                'owner': bool(ownerclear.pending(self.owner_state(s, u, 'hardware')))}

    def pinned(self, info, ep):
        """What a second try of a plan must find unchanged."""
        return {'unit': info['unit'], 'path': os.path.normcase(info['path']), 'file_sha': sha256(info['path']),
                'key': info['key'], 'pass': '%s, %s' % (ep.get('run_dir') or 'no run folder', stamp(ep['time']))}

    def second_try_lines(self, items, infos):
        """Marks the items of a go that may have a second try -> its lines in the go's text, or Refused."""
        why = second_try_refusal()
        if why:
            raise Refused(why)
        lines, flashing = [], []
        for it, info in zip(items, infos):        # the plans' items come first, in this order
            u = info['unit']
            it['second_try'] = self.pinned(info, self.plan_pass(info))
            if info['flash']:
                flashing.append(info['name'])
                continue
            if not clears_at_release(u):
                raise Refused('second_try: the %s has no clear_at_release slots in config.toml, so nothing says which '
                              'slots to empty before a second try' % u)
            lines.append(secondtry.PLAN_LINE % (info['name'], slot_text(UNITS[u]['clear_at_release'])))
        for it in items:
            if it['item'][0] == 'flash':
                it['second_try'] = {'unit': it['item'][1]}
                flashing.append(it['label'])
        if flashing:
            lines.append(secondtry.FLASH_LINE % '; '.join(flashing))
        if not lines:
            raise Refused('second_try: this go has no plan and no flash')
        return lines

    def last_ended(self, unit):
        """The last hardware run on `unit`, or None. Its verdict shows a moment before all of it is on record:
        waited for here."""
        job, until = self.jobs.get(self.last_run.get(unit)), time.time() + 5
        while job and job.state != 'running' and job.ended is None and time.time() < until:
            time.sleep(0.05)
        return job

    def second_item(self, s, token, item, what, unit):
        """The go's item a second try runs, with its first FAIL on record and the unit's claim, OS and last run
        as that left them, or Refused with what differs."""
        why = second_try_refusal()
        if why:
            raise Refused(why)
        self.last_ended(unit)
        with self.lock:
            a = self.valid_go(s, token, what)
            same = [it for it in a['items'] if tuple(it['item']) == item]
            if not same:
                raise Refused('the approval does not cover %s (it covers: %s)' % (
                    what, '; '.join(it['label'] for it in a['items'])))
            no = [secondtry.try_refusal(it, what) for it in same]
            if None not in no:
                raise Refused(no[0])
            it = same[no.index(None)]
        first = it['first']
        no = secondtry.unit_refusal(first, (elklock.holder(unit) or {}).get('nonce'),
                                    self.touched.get(unit) or self.last_run.get(unit),
                                    s.os_left.get(unit))
        if no:
            raise Refused('no second try of %s, the unit is not as this go assumed: %s. A new go is needed' % (what, no))
        return it

    def second_plan(self, s, token, item, info, ep):
        """second_item for a plan: the same file, references, build and pass, and nothing of the first run left
        that the second would meet, but the test slots (emptied before it)."""
        what, unit = 'plan ' + info['name'], info['unit']
        it = self.second_item(s, token, item, what, unit)
        if it['first'].get('cleanup'):
            raise Refused('no second try of %s: a cleanup of the first try failed, so the unit is not as this go assumed: '
                          '%s. A new go is needed' % (what, '; '.join(it['first']['cleanup'])))
        diff = secondtry.differences(it['second_try'], self.pinned(info, ep))
        if diff:
            raise Refused('no second try of %s, it is not what the go listed: %s. A new go is needed' % (
                what, '; '.join(diff)))
        if info['flash'] and it['first'].get('flash') != 'nothing sent':
            raise Refused('no second try of %s: it flashes, and the first try did not prove that nothing was sent (%s)'
                          % (what, it['first'].get('flash') or 'its flash ended well'))
        was, now = it['first'].get('left') or {}, self.unit_left(s, unit)
        diff = [n for k, n in (('mods', '~T items of the first try are still in /mods'),
                               ('active', '/mods/active is changed'), ('owner', 'the owner\'s mods are cleared'))
                if was.get(k) != now[k]] + (['its drive-put uploads may be on the +Drive'] if info.get('drive_puts') else [])
        if diff:
            raise Refused('no second try of %s, the unit is not as this go assumed: %s. A new go is needed' % (
                what, '; '.join(diff)))
        return it

    def take_second(self, it, job, token):
        with self.lock:
            it['second_used'] = job.id
            self.save_approvals()
        job.second_of, job.token = it['first'], token

    def give_back_second(self, it):
        with self.lock:
            it.pop('second_used', None)
            self.save_approvals()

    def note_first_fail(self, job):
        """A run that ended in FAIL under an item with a second-try line: put on record at the item."""
        it = job.go_item
        if not it or not it.get('second_try') or job.second_of or job.state != 'fail':
            return
        after = job.flash_after or (job.failure_ctx or {}).get('after_flash') or {}
        kind = after.get('kind')
        flashes = it['item'][0] == 'flash' or bool((job.plan_info or {}).get('flash'))
        with self.lock:
            it['first'] = {'run': job.id, 'type': (job.failure or {}).get('type'), 'line': job.failure_line,
                           'evidence': job.run_dir or job.log, 'nonce': job.nonce, 'time': time.time(),
                           'os_left': (job.began or {}).get('os'), 'left': job.began, 'flash': kind}
            if job.cleanup:
                it['first']['cleanup'] = [plansections.told(c) for c in job.cleanup]
            self.save_approvals()
        if job.cleanup:
            job.lines.append('no second try: a cleanup failed, so the unit is not as this go assumed')
        elif not flashes or kind == 'nothing sent':
            job.lines.append('the go allows one second try (second_try true with this approval), while the claim is held '
                             'and nothing else runs on the unit')

    def held_for(self, s, units):
        """{unit: go token of its stopped run} for this session's units on hold among `units`."""
        out = {}
        for u in units:
            h = elklock.holder(u)
            if elklock.mine(h, session=s.sid) and (h.get('hold') or {}).get('until', 0) > time.time():
                out[u] = h['hold'].get('go')
        return out

    @staticmethod
    def end_hold(u, nonce=None):
        """Takes the hold off `u`'s claim -> it, or None when there is none (each hold is taken once)."""
        got = []

        def fn(i):
            if i.get('hold') and nonce in (None, i.get('nonce')):
                got.append(i.pop('hold'))
                i.pop('end_note', None)
                i['used'] = time.time()
        if (elklock.read_json(elklock.path(u, '.json')) or {}).get('hold'):
            elklock.update_info(u, fn)
        return got[0] if got else None

    def t_hold(self, s, a):
        """After a stopped run: keep the claim for up to HOLD_S, so that the person can be asked for an addition."""
        u = a.get('unit')
        self.unit(u)
        why = second_try_refusal()
        if why:
            raise Refused(why)
        h = elklock.holder(u)
        if not elklock.mine(h, session=s.sid):
            raise Refused('claim %s first (claim tool): %s' % (u, elklock.describe(u, h)))
        if h.get('listening'):
            raise Refused('%s is listening to the %s: the claim cannot time out until listen_done, a hold adds nothing'
                          % (PERSON, u))
        if elklock.stalled(u):
            raise Refused(stall_refusal(u))
        job = self.last_ended(u)
        if any(j.unit == u and j.target == 'hardware' for j in self.running()):
            raise Refused('a hardware run on the %s is still going' % u)
        if not job or job.sess is not s or job.nonce != h.get('nonce') or job.state not in ('fail', 'cancelled'):
            raise Refused('a hold follows a stopped run: the last run on the %s under this claim did not end in FAIL '
                          'and was not cancelled' % u)
        if job.held:
            raise Refused('%s has had its hold: release the %s, or go on under a go you have' % (job.id, u))
        queued = elklock.waiting(u)
        if queued:
            raise Refused('%s waits for the %s: release it, no hold while a claim is queued' % (queued[0].get('who'), u))
        t = time.time()
        until = min(t + secondtry.HOLD_S, h.get('expires', t))
        end_note = 'run %s stopped (%s); OS: %s; test slots not emptied' % (
            job.id, job.failure_line or job.state, (s.os_left.get(u) or ('not flashed by this session',))[0])
        elklock.update_info(u, lambda i: i.update(hold={'since': t, 'until': until, 'run': job.id, 'go': job.token},
                                                  end_note=end_note))
        job.held = True
        threading.Thread(target=self.watch_hold, args=(s, u, h.get('nonce'), job), daemon=True).start()
        self.log_line({'session': s.sid, 'hold': u, 'run': job.id, 'until': stamp(until)})
        return ['ok: %s held until %s after %s stopped%s' % (
            u, stamp(until), job.id, '' if until - t >= secondtry.HOLD_S else ' (the claim\'s max time comes first)'),
            'ask for the addition now: approval_text and approve_plan work for this unit meanwhile, and the yes ends the '
            'hold. A queued claim, an emulator call or the end of the time releases the unit']

    def watch_hold(self, s, u, nonce, job):
        """Ends a hold in time, or as soon as another claim queues, with a release that says what is left."""
        while True:
            time.sleep(1)
            h = elklock.holder(u) or {}
            hold = h.get('hold')
            if h.get('nonce') != nonce or not hold or h.get('release'):
                return
            if h.get('listening') or elklock.stalled(u) or any(
                    j.unit == u and j.target == 'hardware' for j in self.running()):
                self.end_hold(u, nonce)
                return
            queued = elklock.waiting(u)
            if not queued and time.time() < hold['until'] - secondtry.HOLD_LEAD:
                continue
            if self.end_hold(u, nonce):
                self.release_held(s, u, job, '%s queued for it' % queued[0].get('who') if queued else 'its time passed')
            return

    def release_held(self, s, u, job, why):
        """The release at a hold's end: as t_release does it; what it cannot clean goes into the note."""
        note = 'released by elkbench: the hold after %s ended (%s); that run: %s' % (
            job.id, why, job.failure_line or job.state)
        try:
            try:
                out = self.t_release(s, {'unit': u, 'accept_non_stock': True, 'note': note})
            except Refused as e:
                out = self.t_release(s, {'unit': u, 'accept_non_stock': True, 'accept_slots_left': True,
                                         'accept_drive_left': True, 'accept_stock_cleared': True,
                                         'note': 'NOT CLEAN: %s; %s' % (str(e)[:300], note)})
            line = '%s: the hold ended (%s): %s' % (u, why, '; '.join(out[:3]))
        except Exception as e:            # noqa: BLE001 - the claim stays, under its usual idle end
            line = '%s: the hold ended (%s) and the release was refused, the claim is kept: %s' % (u, why, e)
            elklock.update_info(u, lambda i: i.update(end_note='%s; release refused: %s' % (note, str(e)[:300])))
        s.notes.append('%s %s' % (stamp(), line))
        self.log_line({'session': s.sid, 'hold_ended': u, 'why': why, 'line': line})

    # -- the restore lock: a unit left on another OS than its rest OS (elklock keeps the others off) --

    def sync_restore(self, s, u):
        """After a hardware flash was booked: the restore lock follows the OS on record. A stalled unit keeps it until
        it has been power cycled and its rest OS read back (decided 2026-12-22)."""
        if not elklock.RESTORE_LOCK:
            return
        left, lock = s.os_left.get(u), elklock.restore_lock(u)
        if left and not elklock.stalled(u) and self.os_label(u, left) != 'NOT STOCK':
            if lock:
                elklock.clear_restore_lock(u, 'its rest OS is back: %s' % left[0])
        elif not left:                    # nothing was flashed: only a mark made before the flash goes
            if lock and lock.get('flashing'):
                elklock.clear_restore_lock(u, 'the flash did not run')
        else:
            nonce = (elklock.holder(u) or {}).get('nonce')
            kept = lock if lock and not lock.get('flashing') else {}
            elklock.set_restore_lock(u, {
                'since': kept.get('since') or time.time(), 'os': left[0], 'session': s.sid,
                'nonce': kept.get('nonce') or nonce})

    def restore_before_flash(self, s, u, img):
        """Before a hardware flash: a mark, so a daemon that dies in it leaves the unit locked."""
        if elklock.RESTORE_LOCK and not elklock.restore_lock(u):
            elklock.set_restore_lock(u, {'since': time.time(), 'os': 'unknown, a flash of %s began and its end is not '
                                         'on record' % os.path.basename(img), 'session': s.sid, 'flashing': True,
                                         'nonce': (elklock.holder(u) or {}).get('nonce')})

    # -- jobs --

    def midi_check(self, job):
        """Before a hardware job: warnings for other MIDI programs that are running, and
        midisrv's pid and start time in the daemon log (a restart between runs shows)."""
        srv, others, error = midi_processes()
        warn, line = midi_lines(srv, others, error, self.last_midisrv, flash=job.kind == 'flash')
        if not error:
            self.last_midisrv = sorted(r['pid'] for r in srv)
        job.midisrv = line
        self.log_line({'session': job.sess.sid, 'job': job.id, 'midisrv': srv, 'midi_clients': others,
                       **({'midi_error': error} if error else {})})
        return warn

    def start(self, job, cmd, cwd, done, port=None):
        """Run cmd in the background; done(job, rc, output) sets the verdict lines."""
        os.makedirs(os.path.dirname(job.log), exist_ok=True)
        warn = self.midi_check(job) if job.target == 'hardware' else []
        if job.target == 'hardware':
            self.end_hold(job.unit)
            self.last_run[job.unit] = job.id
            self.touched.pop(job.unit, None)
        with self.lock:
            self.jobs[job.id] = job

        def work():
            try:
                with open(job.log, 'w', encoding='utf-8') as log:
                    log.write('$ %s\n(cwd %s)\n' % ('; '.join(
                        getattr(c, '__name__', None) or subprocess.list2cmdline(c)
                        for c in (cmd if isinstance(cmd[0], (list, tuple)) or callable(cmd[0]) else [cmd])), cwd))
                    for line in ([job.midisrv] if job.midisrv else []) + warn:
                        log.write('elkbench: %s\n' % line)
                    log.flush()
                    # A plan's `listen` step writes ANALOGRUN_LISTEN_FILE and waits until it is
                    # gone: listen_done removes it once the person has said they have finished.
                    env = dict(job.env(), ANALOGRUN_LISTEN_FILE=job.listen_file)
                    if DIGIHEALTH:                # testplan finds digirun.py for Digitone plans here
                        env['DIGIRUN_PATH'] = os.path.join(DIGIHEALTH, 'tools')
                    if job.target == 'hardware':
                        threading.Thread(target=self.watch_listen, args=(job,), daemon=True).start()
                    # cmd is one command, or stages: commands and callables (rc, out) -> (rc,
                    # out), run in order until one fails (a setup run, its snapshot, the rest)
                    # an always section's stage (plansections.py) runs whatever failed before it, but not
                    # after a cancel; kept: the exit code of a part in which only independent sections failed
                    rc, out, recovered, kept = 0, '', False, 0
                    for stage in (cmd if cmd and isinstance(cmd[0], (list, tuple)) or callable(cmd[0])
                                  else [cmd]):
                        late, was = getattr(stage, 'always', False), rc
                        if rc and not late or late and job.cancelled:
                            continue
                        if callable(stage):
                            rc, more = stage(rc or kept if late else rc, out)
                        elif job.limit:
                            rc, more, killed = run_limited(stage, cwd, env, job.limit)
                            if killed:
                                rc = rc or -9
                                more += ('\nelkbench: killed after %d s with the processes it started: '
                                         'it did not end (a call stuck in Windows MIDI does this; before '
                                         'calling the unit dead, read the Sidecar Pi /log `midi from` '
                                         'around one request)\n' % job.limit)
                        elif job.kind == 'plan' and job.target == 'hardware':
                            rc, more = run_held(job, stage, cwd, env)
                        else:
                            p = subprocess.run(stage, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                               stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                               errors='replace', **NOWIN)
                            rc, more = p.returncode, p.stdout
                        log.write(more)
                        log.flush()
                        out += more
                        if rc == handover.RECOVERED_EXIT and job.handover_on and handover.said_recovered(more):
                            rc, recovered = 0, True      # the plan goes on; its result stays "recovered"
                        elif rc == plansections.WENT_ON_EXIT and plansections.said_went_on(more):
                            rc, kept = 0, rc             # the plan goes on; its result stays FAIL
                        if job.cancelled:         # no later stage runs, whatever this one returned
                            rc = rc or 1
                        if late:
                            rc = was or rc
                    rc = rc or kept
                    if recovered and not rc:
                        rc = handover.RECOVERED_EXIT
                done(job, rc, out)
                if job.cancelled:                 # not a failure of the unit or the plan: not typed
                    job.state = 'cancelled'
                    job.lines = ['cancelled at its wait (%s): no later step ran' % job.cancelled] + job.lines
                if job.state == 'fail':
                    job.fail = fail_lines(out)
                    self.sort_failure(job)
                    self.note_first_fail(job)
            except Exception as e:                # noqa: BLE001 - becomes the job's verdict
                job.state, job.lines = 'fail', ['%s: %s (log %s)' % (type(e).__name__, e, job.log)]
                self.sort_failure(job, '%s: %s' % (type(e).__name__, e))
                self.note_first_fail(job)
            finally:
                job.ended = time.time()
                self.last_use = time.time()
                for x in ('', '.count', '.answer', '.steps') if job.handover_on else ():
                    if os.path.exists(job.handover_file + x):
                        os.remove(job.handover_file + x)
                self.stop_runtime(job.sess.sid, job.unit)     # a run that failed before its runtime-wait
                if port:
                    port.release()
                self.log_line(dict({'session': job.sess.sid, 'job': job.id, 'end': job.state,
                                    'lines': job.lines[:3]},
                                   **({'failure': job.failure} if job.state in ('fail', 'recovered') and job.failure else {}),
                                   **({'second_try_of': job.second_of} if job.second_of else {}),
                                   **({'handovers': job.handovers} if job.handovers else {})))
                if job.target == 'hardware' and job.state == 'fail':
                    self.midi_check(job)          # did midisrv restart, or a client appear, meanwhile?

        threading.Thread(target=work, daemon=True).start()
        return warn + ['running: %s %s; status with run_id %s waits for its end' % (job.id, job.desc, job.id)]

    def sort_failure(self, job, error=None):
        """Type a failed plan or flash (failtypes) from its job log, the flasher's log of its flash and
        the daemon's own error: job.failure and job.failure_line. Only for jobs that set failure_ctx; never
        raises, and changes nothing else of the job."""
        ctx = job.failure_ctx
        if ctx is None:
            return
        if ctx.get('record'):             # a run with handovers: the runner typed each failure as it happened
            job.failure, job.failure_line = ctx['record'], failure_line(ctx['record'])
            return
        try:
            fl = ctx.get('flash_log')
            fl = fl() if callable(fl) else fl
            # the daemon's own verdict on the run (ctx 'error', e.g. a flash's OS check) and its own exception
            said = '\n'.join(x for x in (ctx.get('error'), error) if x) or None
            job.failure, job.failure_line = failure_of(read_from(job.log), ctx.get('kind'), ctx.get('expected_os'),
                                                       fl or None, said)
            after = ctx.get('after_flash')
            if after and 'error' not in job.failure:
                # the outcome stays as the messages say; what reading the OS again found goes with it, and
                # whoever acts next has that done already
                job.failure = dict(job.failure, after_flash=after)
                if after['kind'] == 'sent' and after.get('read'):
                    job.failure['actor'] = failtypes.THREAD if after['read'].get('proven') else failtypes.OWNER
                    job.failure_line = failure_line(job.failure)
        except Exception as e:            # noqa: BLE001 - typing must never fail or hide a run's result
            job.failure = {'error': '%s: %s' % (type(e).__name__, e)}
            job.failure_line = failure_line(job.failure)

    def watch_listen(self, job):
        """While a hardware run goes on: when it stops at a `listen` step, mark the unit as
        listened to in elklock (nothing may drive it, the claim cannot time out)."""
        while job.state == 'running' and not job.ended:
            if job.listening is None and os.path.exists(job.listen_file):
                flag = read_json(job.listen_file, {})
                what = flag.get('what') or '(see the plan)'
                job.power_cycle = bool(flag.get('power_cycle'))
                job.replug = bool(flag.get('replug_usb'))
                job.usb_audio = bool(flag.get('usb_audio'))
                # elkbench's own power-cycle stage says so; one without comes from testplan's stall branch
                job.stall_wait = job.power_cycle and not flag.get('stage')
                job.listening = what
                subprocess.run([sys.executable, ELKLOCK, 'listen', job.unit, '--for', what],
                               env=job.sess.env(), capture_output=True, timeout=30, **NOWIN)
                self.log_line({'session': job.sess.sid, 'job': job.id, 'listen': what})
            time.sleep(0.5)

    def log_line(self, rec):
        rec = dict(rec, time=stamp(), t=round(time.time(), 1))
        with self.lock, open(os.path.join(STATE, 'calls.jsonl'), 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(rec) + '\n')

    def running(self):
        return [j for j in self.jobs.values() if j.state == 'running']

    # -- newer code on disk --

    def newer_code(self):
        """The newest mtime of the daemon's own code if it changed since this daemon started."""
        t = max(os.path.getmtime(f) for f in CODE)
        return t if t > STARTED else None

    def restart_waits_for(self):
        """What newer code on disk waits for: everything a restart would cut short or forget.
        Empty once elklock has every unit free (no claim, queued claim or listening), no go is
        open and this daemon has nothing going, so sessions can land elkbench code at any time
        without looking at claims themselves."""
        why = []
        with self.lock:
            if self.running():
                why.append('a run is going')
            if any(j.state == 'asking' for j in self.jobs.values()):
                why.append('a go is being asked')
            if any(e['proc'].poll() is None for e in self.emulators.values()):
                why.append('an emulator runs')      # keep stop working
            goes = self.open_goes()
            if goes:
                why.append('a go is open (until %s at the latest; end_go ends an unused one: %s)' % (
                    stamp(max(a['expires'] for a in goes.values())), ', '.join(sorted(goes))))
            if self.connections > 1:            # this call counts one
                why.append('another call is in progress')
        if self.dialog.locked():
            why.append('an approval dialog is open')
        for u in UNITS:
            if elklock.holder(u) is not None:
                why.append('%s is claimed' % u)
            elif elklock.tickets(u):
                why.append('%s has a claim queued' % u)
        return why

    def keeps_awake(self):
        """Why the PC must not sleep now (empty: it may): a unit claimed or queued for, a run, an
        emulator, a go being asked or its dialog open. Sleep would cut a flash or a listening test
        short and drop the client's remote session."""
        with self.lock:
            why = (['a run is going'] if self.running() else []) + \
                  (['a go is being asked'] if any(j.state == 'asking' for j in self.jobs.values()) else []) + \
                  (['an emulator runs'] if any(e['proc'].poll() is None for e in self.emulators.values()) else [])
        if self.dialog.locked():
            why.append('an approval dialog is open')
        why += ['%s is claimed' % u for u in UNITS if elklock.holder(u) is not None or elklock.tickets(u)]
        return why

    def code_starts(self, t):
        """None if the code on disk imports and loads the config, else why not (once per change):
        broken code stays on disk and this daemon keeps serving."""
        if t not in self.checked:
            try:
                r = subprocess.run([sys.executable, os.path.join(HERE, 'daemon.py'), '--check'], cwd=HERE,
                                   capture_output=True, text=True, timeout=60, **NOWIN)
                self.checked[t] = None if r.returncode == 0 else \
                    (r.stderr.strip().splitlines() or ['exit %d' % r.returncode])[-1]
            except (OSError, subprocess.TimeoutExpired) as e:
                self.checked[t] = str(e)
            if self.checked[t]:
                self.log_line({'session': 'daemon', 'daemon': 'newer code does not start',
                               'reason': self.checked[t]})
        return self.checked[t]

    def save_jobs(self):
        """Before a restart: each run's summary, so status run_id still answers afterwards."""
        os.makedirs(os.path.join(STATE, 'jobs'), exist_ok=True)
        with self.lock:
            for j in self.jobs.values():
                write_json(os.path.join(STATE, 'jobs', j.id + '.json'),
                           dict({'summary': j.summary()}, **({'failure': j.failure} if j.failure else {}),
                                **({'second_try_of': j.second_of} if j.second_of else {}),
                                **({'handovers': j.handovers} if j.handovers else {})))

    # ---- the tools ----------------------------------------------------------------------

    def units(self, a):
        try:
            out = elklock.devices([a['unit']] if isinstance(a.get('unit'), str) else a.get('unit') or [])
        except SystemExit as e:
            raise Refused(str(e).replace('elklock: ', ''))
        if any(elklock.is_din(u) for u in out):
            raise Refused('a DIN interface is claimed and released with its unit: a run with din steps claims '
                          'it when it finds the unit there (status shows it)')
        return out

    def t_claim(self, s, a):
        units = self.units(a)
        purpose = (a.get('purpose') or '').strip()
        if not purpose:
            raise Refused('say what the claim is for (purpose)')
        wait = min(int(a.get('wait_minutes') or 0), 10)
        said = a.get('clear_restore_lock')
        if said is not None:
            locked = [u for u in units if elklock.restore_lock(u)]
            if FALLBACK == 'popup' or not reply_id(said):
                raise Refused('clear_restore_lock takes the id of %s\'s message in the thread that clears it%s; or they '
                              'run `elklock unreserve` themselves' % (PERSON, ' (not here: approval_fallback is popup)'
                                                                      if FALLBACK == 'popup' else ''))
            if not locked:
                raise Refused('no restore lock on %s' % ', '.join(units))
            for u in locked:
                if elklock.stalled(u):
                    raise Refused(stall_refusal(u))
            for u in locked:
                line = elklock.restore_line(u)
                elklock.clear_restore_lock(u, '%s, in the thread (message %s)' % (PERSON, reply_id(said)))
                self.log_line({'session': s.sid, 'restore_lock_cleared': u, 'via': reply_id(said), 'was': line})
        cmd = [sys.executable, ELKLOCK, 'claim'] + units + ['--for', purpose]
        if wait:
            cmd += ['--wait', '--timeout', '%dm' % wait]
        r = subprocess.run(cmd, env=s.env(), capture_output=True, text=True, timeout=wait * 60 + 60,
                           **NOWIN)
        out = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        if r.returncode:
            locked = [l for l in out if l.startswith('LOCKED ')]
            if locked:
                raise Refused('nothing claimed: %s With their message, claim again with clear_restore_lock'
                              % ' | '.join(locked))
            raise Refused('BUSY, nothing claimed: ' + ' | '.join(out[:3]) +
                          ' (wait, or tell the person who holds it; never break it)')
        for u in units:
            s.purpose[u] = purpose
            s.done.setdefault(u, [])
            s.claimed[u] = (elklock.holder(u) or {}).get('nonce')
            s.driven.discard(u)
        handoff = [l for l in out if l.startswith(('last handoff', 'os:', 'active_project:'))]
        only = ['for the restore only: ' + elklock.restore_line(u) for u in units if elklock.restore_lock(u)]
        return ['ok: claimed %s for "%s"' % (', '.join(units), purpose)] + only + handoff[:3] + self.owner_pending_lines(units)

    def owner_pending_lines(self, units):
        """A unit whose owner store an owner-mods = clear-for-run run cleared and no restore put back (a
        crash, or a restore that failed): said wherever the unit is looked at."""
        out = []
        for u in units:
            rec = ownerclear.pending(ownerclear.state_path(STATE, u, 'hardware'))
            if rec:
                out.append('WARNING %s: the owner\'s mods are CLEARED and not back (%s, session %s, %s): backup %s; '
                           'the claim\'s release puts them back from its manifest' % (
                               u, rec.get('status'), (rec.get('session') or '?')[:8], stamp(rec.get('time')),
                               os.path.dirname(rec.get('manifest') or '?')))
        return out

    def t_release(self, s, a):
        units = self.units(a)
        note = (a.get('note') or '').strip()
        if not note:
            raise Refused('say what state you leave (note): OS, project, menus')
        mine = [u for u in units if elklock.mine(elklock.holder(u), session=s.sid)]
        if not mine:
            raise Refused('this session holds none of %s' % ', '.join(units))
        for u in mine:
            h = elklock.holder(u) or {}
            if h.get('listening'):
                raise Refused('%s is still listening to the %s (%s): release only after they say they '
                              'have finished (listen_done)' % (PERSON, u, h['listening'].get('what', '')))
            if elklock.stalled(u):
                raise Refused('the claim is kept: ' + stall_refusal(u) + '. %s decides what happens after '
                              'a stall (TSG 3a)' % PERSON)
        if any(j.sess is s and j.unit in mine and j.state == 'running' and j.target == 'hardware'
               for j in self.running()):
            raise Refused('a hardware run of yours is still going; release when it ends (status)')
        off = [u for u in mine if s.os_left.get(u) and not s.os_left[u][1]
               and not self.is_rest(u, s.os_left[u][2] if len(s.os_left[u]) > 2 else None)]
        if off and not a.get('accept_non_stock'):
            raise Refused('%s is left on %s, not stock%s: run the restore plan first, or say why '
                          'in the note and pass accept_non_stock' % (
                              off[0], s.os_left[off[0]][0],
                              ' or its rest OS' if UNITS[off[0]].get('rest') else ''))
        # A mods-active saved the owner's /mods/active: it goes back before anything else (E2b)
        restored = {}
        for u in mine:
            if (u, 'hardware') not in s.mods_saved:
                continue
            if self.left_stock(s, u):
                # stock has no TELOS and no /mods route to write it back by (decided 2026-12-21)
                line = ('/mods/active NOT written back: it was saved before the run\'s first write, and stock %s '
                        'has no TELOS or /mods route to set it back by' % s.os_left[u][0])
                if not (a.get('accept_stock_cleared') or a.get('accept_drive_left')):
                    raise Refused('%s: %s, so the claim is kept. Flash a loader build and release there, or check '
                                  'by hand and pass accept_stock_cleared, the note saying how you know' % (u, line))
                restored[u] = line + ' (accepted)'
                s.mods_saved.pop((u, 'hardware'), None)
                continue
            log = []
            try:
                self.check_connected(u, 'hardware')
                port = self.busy_port(u, 'hardware', 'release: write /mods/active back')
                try:
                    ok, line = self.mods_restore(s, u, 'hardware', log)
                finally:
                    port.release()
            except Refused as e:
                ok, line = False, '/mods/active NOT written back: %s' % e
            with open(os.path.join(s.folder(u), 'release-mods-active.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')
            if not ok and not a.get('accept_drive_left'):
                raise Refused('%s: %s, so the claim is kept. Write it back (mods-active restore on a loader OS) and '
                              'release again, or say why in the note and pass accept_drive_left' % (u, line))
            restored[u] = line
        # Every run leaves the test slots empty, so the next one finds them so (a plan still
        # checks): what they hold is backed up into the session's evidence folder, then erased.
        cleared = {}
        # a unit this session is known to have sent nothing to (undriven) is left as the last holder left
        # it: no slot clearing, and it need not be on USB; in doubt every check stays
        untouched = {u for u in mine if self.undriven(s, u)}
        for u in mine:
            if not clears_at_release(u) or u in untouched:
                continue
            ok, lines = self.empty_test_slots(s, u)
            if not ok and not a.get('accept_slots_left'):
                raise Refused('%s: the test slots are not empty, so the claim is kept: %s. Fix it and release '
                              'again, or say why in the note and pass accept_slots_left' % (u, '; '.join(lines)))
            cleared[u] = (ok, lines)
        # Every run removes the +Drive ~T items its go named, so no run finds another's there.
        drive = {}
        for u in mine:
            paths = self.drive_to_remove(s, u)
            # and what this claim made in /mods (the write policy's manifest), named in a go or not
            folders, files = claim_mods_items(u)
            paths += [p for p in folders if p not in paths]
            if not paths and not files:
                continue
            # on stock, a /mods folder this session's mods-remove showed gone before the stock flash
            # is proved gone by that record (stock cannot list /mods); without one, release still lists
            proved, lines = self.mods_gone_proof(s, u, paths)
            left = [p for p in paths if p not in proved]
            # a TELOS put (the manifest's top files) that this session's later TELOS list, READ or DELETE
            # showed gone, with no write to it after, is gone: nothing to delete (decided 2026-12-21)
            seen = [(f, self.telos_gone(s, u, f[len('/mods/'):])) for f in files]
            shown = [f for f, how in seen if how]
            lines += ['%s gone: %s of this session showed it gone after its last put' % (f, how)
                      for f, how in seen if how]
            files_left = [f for f in files if f not in shown]
            unproven = []
            if self.left_stock(s, u):
                # stock has no TELOS and no /mods route: what no evidence shows gone is judged, not asked
                unproven = [p for p in left if p.startswith('/mods/')] + files_left
                left = [p for p in left if p not in unproven]
                files_left = []
                why = dict(self.telos_unproven(s, u))
                lines += ['%s NOT shown gone: %s, and stock %s cannot delete or list it' % (
                    p, why.get(p) or 'no evidence of this session', s.os_left[u][0]) for p in unproven]
            ok, more = self.remove_drive_items(s, u, left) if left else (True, [])
            lines += more
            if files_left:
                k, more = self.remove_manifest_files(s, u, files_left)
                ok, lines = ok and k, lines + more
            paths = paths + files
            if not ok and not a.get('accept_drive_left'):
                raise Refused('%s: the run\'s +Drive items are not all removed, so the claim is kept: %s. Fix '
                              'it and release again, or say why in the note and pass accept_drive_left'
                              % (u, '; '.join(lines)))
            if unproven and not (a.get('accept_stock_cleared') or a.get('accept_drive_left')):
                raise Refused('%s: stock %s is on the unit (no TELOS, no /mods route), and this session has no '
                              'evidence that the run\'s items are gone, so the claim is kept: %s. Each would stay on the +Drive for the '
                              'next loader OS. Flash a loader build and release there, or check by hand and pass '
                              'accept_stock_cleared, the note saying how you know' % (
                                  u, s.os_left[u][0], '; '.join(l for l in lines if 'NOT shown gone' in l)))
            how = (['ls'] if len(proved) + len(shown) + len(unproven) < len(paths) else []) + \
                (['mods-remove listed gone before the stock flash'] if proved else []) + \
                (['TELOS read-back in the run'] if shown else [])
            drive[u] = (ok and not unproven, paths, lines, how)
        # telos store-send: a .store.new this session sent and no restart put in place is dropped (DELETE of
        # the pending file, never the live .store)
        dropped = {}
        for u in mine:
            if (u, 'hardware') not in s.store_sent:
                continue
            how = self.telos_gone(s, u, '.store.new')
            if how:                  # read back gone after the last write to it: nothing to drop
                s.store_sent.discard((u, 'hardware'))
                dropped[u] = 'no .store.new pending: %s after this session\'s last write to it' % how
                continue
            if self.left_stock(s, u):
                line = ('.store.new NOT shown gone: stock %s has no TELOS to DELETE or READ it, and no READ '
                        '.store.new NOT_FOUND or DELETE of this session came after its last store-send or .store '
                        'put' % s.os_left[u][0])
                if not a.get('accept_stock_cleared'):
                    raise Refused('%s: %s, so the claim is kept: the next loader boot would put it in place. Flash '
                                  'a loader build and release there, or check by hand and pass accept_stock_cleared, '
                                  'the note saying how you know' % (u, line))
                s.store_sent.discard((u, 'hardware'))
                dropped[u] = line + ' (accept_stock_cleared)'
                continue
            log = []
            try:
                self.check_connected(u, 'hardware')
                port = self.busy_port(u, 'hardware', 'release: drop a pending .store.new')
                try:
                    rc, o = self.modsgate(s, u, 'hardware', log, 'telos', 'delete', '.store.new', timeout=120)
                finally:
                    port.release()
                res = next((l.strip() for l in reversed((o or '').splitlines()) if l.startswith('TELOS DELETE ')), '')
                ok = not rc and res.split()[2:3] in (['OK'], ['NOT_FOUND'])
                line = ('a pending .store.new dropped (TELOS DELETE)' if res.split()[2:3] == ['OK'] else
                        'no .store.new pending (a restart put it in place)') if ok else \
                    '.store.new NOT dropped (%s)' % (res or 'modsgate exit %d' % rc)
            except Refused as e:
                ok, line = False, '.store.new NOT dropped: %s' % e
            if not ok:
                raise Refused('%s: %s, so the claim is kept: the next boot would put it in place' % (u, line))
            s.store_sent.discard((u, 'hardware'))
            dropped[u] = line
        # owner-mods = clear-for-run: the owner's store back from the record's manifest, after the run's ~T
        # items are gone, then read back; any difference keeps the claim (no accept_* waives it)
        owner = {}
        for u in mine:
            rec = ownerclear.pending(ownerclear.state_path(STATE, u, 'hardware'))
            if not rec:
                continue
            log = []
            try:
                self.check_connected(u, 'hardware')
                port = self.busy_port(u, 'hardware', 'release: put the owner\'s mods back')
                try:
                    ok, lines = self.owner_restore(s, u, 'hardware', log)
                finally:
                    port.release()
            except Refused as e:
                ok, lines = False, ['owner store NOT put back: %s' % e]
            with open(os.path.join(s.folder(u), 'release-owner-restore.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')
            if not ok:
                raise Refused('%s: %s. The claim is kept: the backup is %s; release again to retry from the same '
                              'manifest, or put the store back by hand from it' % (
                                  u, '; '.join(lines[:1]), os.path.dirname(rec.get('manifest') or '?')))
            owner[u] = lines[0]
        out = ['ok: released %s' % ', '.join(mine)]
        for u in mine:
            if u in cleared:
                ok, lines = cleared[u]
                out += ['%s: %s' % (u, l) for l in lines]
                note_u = '%s; test slots %s %s' % (note, slot_text(UNITS[u]['clear_at_release']),
                                                   'empty (data ls)' if ok else 'NOT EMPTY: ' + '; '.join(lines))
            elif u in untouched:
                line = UNDRIVEN_LINE + (('; test slots %s not checked' % slot_text(UNITS[u]['clear_at_release']))
                                        if clears_at_release(u) else '')
                last = read_json(elklock.path(u, '.handoff.json'), {})
                if last.get('os'):
                    line += '; OS at the last handoff (%s): %s' % (stamp(last.get('time')), last['os'])
                out.append('%s: %s' % (u, line))
                note_u = '%s; %s' % (note, line)
            else:
                note_u = note
            if u in restored:
                out.append('%s: %s' % (u, restored[u]))
                note_u += '; ' + restored[u]
            if u in dropped:
                out.append('%s: %s' % (u, dropped[u]))
                note_u += '; ' + dropped[u]
            if u in owner:
                out.append('%s: %s' % (u, owner[u]))
                note_u += '; ' + owner[u]
            if u in drive:
                ok, paths, lines, how = drive[u]
                out += ['%s: %s' % (u, l) for l in lines]
                how = '; '.join(how) or 'nothing left to remove'
                note_u += '; +Drive %s %s' % (', '.join(paths), 'removed (%s)' % how if ok else
                                              'NOT ALL REMOVED: ' + '; '.join(lines))
                self.drive_removed(s, u)
            done = s.done.get(u, [])
            os_text = ('%s (%s)' % (s.os_left[u][0], self.os_label(u, s.os_left[u]))
                       if u in s.os_left else 'not flashed by this session')
            locked = elklock.restore_line(u)
            if locked:
                out.append(locked + ' Ask for the restore go now')
                note_u = 'NOT ON REST OS; ' + note_u
            full = '%s; runs: %s; OS: %s' % (note_u, '; '.join(done) or 'none', os_text)
            # a scratch ELKLOCK_DIR is a test: no device reads for the snapshot then; nor for a unit this
            # session sent nothing to when it is not on USB (its note carries the last handoff's OS)
            snap = ['--no-snapshot'] if os.environ.get('ELKLOCK_DIR') or (
                u in untouched and not self.on_usb(u)) else port_args(u)
            r = subprocess.run([sys.executable, ELKLOCK, 'release', u, '--note', full[:900]] + snap, env=s.env(),
                               capture_output=True, text=True, timeout=180, **NOWIN)
            if r.returncode:
                out[0] = 'fail: elklock release %s: %s' % (u, (r.stdout + r.stderr).strip()[-200:])
                continue
            dins = sorted(d for d, unit in s.din_claims.items() if unit == u)
            s.din_kept -= set(dins)
            if dins:                      # the DIN interface(s) claimed for the unit's din steps
                self.din_release(s, dins)
                out.append('%s: released DIN interface %s' % (u, ', '.join(dins)))
            row = '| %s | %s | %s | %s | %s | %s |' % (
                stamp(), s.sid[:8], s.purpose.get(u, '?').replace('|', '/'),
                ('<br>'.join(done) or 'none').replace('|', '/'), os_text, note.replace('|', '/'))
            log = os.path.join(UNITS[u]['evidence'], 'test-log.md')
            os.makedirs(os.path.dirname(log), exist_ok=True)
            new = not os.path.exists(log)
            with open(log, 'a', encoding='utf-8') as fh:
                if new:
                    fh.write('# Test log (%s)\n\nWritten by elkbench on each release.\n\n'
                             '| released | session | purpose | runs | OS left | note |\n'
                             '|---|---|---|---|---|---|\n' % u)
                fh.write(row + '\n')
            out.append('%s: handoff note written, test log %s' % (u, log))
            s.done.pop(u, None)
            s.purpose.pop(u, None)
            s.os_left.pop(u, None)
            s.flash_open.pop(u, None)
            s.flashed_at.pop(u, None)
            s.mods_gone.pop(u, None)
            s.telos_ev.pop(u, None)
        return out

    def mods_gone_proof(self, s, u, paths):
        """The /mods items in `paths` that a hardware mods-remove of this session removed (the item, or
        the folder holding it) and then listed /mods without, before this session's last flash, when
        that flash left `u` on stock. Stock cannot list /mods, so release counts that record instead
        of a listing. -> ([proved paths], [lines])"""
        left = s.os_left.get(u)
        flashed = s.flashed_at.get(u)
        gone = s.mods_gone.get(u) or {}
        if not left or not left[1] or flashed is None or not gone:
            return [], []
        proved, lines = [], []
        for p in paths:
            for f, (n, at, after) in sorted(gone.items()):
                if n < flashed and (p == f or p.startswith(f + '/')):
                    proved.append(p)
                    lines.append('%s gone: removed by mods-remove %s at %s and /mods listed without it (%s) '
                                 'before the flash of %s; stock cannot list /mods, so not listed again'
                                 % (p, f, at, after, left[0]))
                    break
        return proved, lines

    def drive_to_remove(self, s, u):
        """The +Drive items this session's goes named on `u` (drive_items) that no release removed yet."""
        out = []
        with self.lock:
            for g in self.approvals.values():
                if g.get('session') == s.sid and not (g.get('drive_done') or {}).get(u):
                    out += [p for p in (g.get('drive') or {}).get(u, []) if p not in out]
        return out

    def drive_removed(self, s, u):
        with self.lock:
            for g in self.approvals.values():
                if g.get('session') == s.sid and (g.get('drive') or {}).get(u):
                    g.setdefault('drive_done', {})[u] = time.time()
        self.save_approvals()

    def remove_manifest_files(self, s, u, paths):
        """At release: remove the files at the top of /mods this claim created (claim_mods_items:
        the write policy's manifest; modsgate asks the policy again for each, which allows only
        this claim's), then list /mods and name any of them left behind. Nothing else in /mods is
        touched. -> (ok, lines)"""
        try:
            self.check_connected(u, 'hardware')
            gate = need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
        except Refused as e:
            return False, ['/mods files this claim created not removed: %s; left behind: %s'
                           % (e, ', '.join(paths))]
        folder = os.path.join(s.folder(u), 'release-mods-%s' % time.strftime('%H%M%S'))
        os.makedirs(folder, exist_ok=True)
        port = self.busy_port(u, 'hardware', 'release: remove the /mods files this claim created')
        log, lines = [], []
        env = dict(s.env())
        env.setdefault('ELKLOCK', ELKLOCK)
        if MODSGATE_ELEKLOADER:
            env['ELEKLOADER'] = MODSGATE_ELEKLOADER

        def run(*args):
            r = run_tree([sys.executable, ELKLOCK, 'run', u, '--'] + modsgate_args(gate, u, UNITS[u]['port'])
                         + list(args), 300, cwd=os.path.dirname(os.path.abspath(gate)), env=env)
            log.append('$ modsgate %s\n%s%s' % (' '.join(args), r.stdout, r.stderr))
            return r
        try:
            proto = self.mods_protocol(s, u, 'hardware', log)
            if proto < 0:
                return False, [self.protocol_unknown('/mods files this claim created not removed') +
                               '; left behind: %s' % ', '.join(paths)]
            if proto >= modsteps.READ_PROTOCOL:
                return self.telos_remove(s, u, log, [p[len('/mods/'):] for p in paths])
            for p in paths:
                r = run('rm', p[len('/mods/'):])
                lines.append('removed %s' % p if not r.returncode else '%s not removed (%s)' % (
                    p, 'the write policy refused' if r.returncode == 3 else 'exit %d' % r.returncode))
            r = run('ls')
            if r.returncode:
                return False, lines + ['modsgate ls /mods failed: cannot show %s gone; left behind '
                                       'unknown' % ', '.join(paths)]
            rows = mods_rows(r.stdout)
            names = {n for n, _d in rows}
            left = [p for p in paths if p[len('/mods/'):] in names]
            if left:
                return False, lines + ['/mods left behind: %s' % ', '.join(left)]
            if len(rows) >= MODS_LIST_TRUST:
                return False, lines + ['/mods lists %d entries, where a listing may be cut: cannot show '
                                       '%s gone; left behind unknown' % (len(rows), ', '.join(paths))]
            return True, lines + ['%s gone from /mods (ls)' % ', '.join(paths)]
        finally:
            port.release()
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')

    def remove_drive_items(self, s, u, paths):
        """At release: the sample store's root items (remove_sample_items: samplegate, then the
        +Drive root listed) and the /mods items (remove_mods_items: modsgate, then /mods listed by
        the Drive Loader; stock cannot list /mods) a go named. -> (ok, lines)"""
        mods = [p for p in paths if p.startswith('/mods/')]
        samples = [p for p in paths if p not in mods]
        ok, lines = True, []
        for part, fn in ((samples, self.remove_sample_items), (mods, self.remove_mods_items)):
            if part:
                k, more = fn(s, u, part)
                ok, lines = ok and k, lines + more
        return ok, lines

    def remove_mods_items(self, s, u, paths):
        """At release: remove each /mods item in `paths` (a ~T file, or a ~T folder with the ~T files
        and folders it holds, deepest first) through modsgate, which asks the local write policy
        for each; a non-~T item inside is never removed (its folder stays, and the release says
        so). Then list /mods to show them gone. Nothing else in /mods is entered or removed.
        -> (ok, lines)"""
        try:
            self.check_connected(u, 'hardware')
            gate = need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
        except Refused as e:
            return False, ['/mods items not removed: %s' % e]
        folder = os.path.join(s.folder(u), 'release-mods-%s' % time.strftime('%H%M%S'))
        os.makedirs(folder, exist_ok=True)
        port = self.busy_port(u, 'hardware', 'release: remove the run\'s /mods items')
        log, lines = [], []
        env = dict(s.env())
        if MODSGATE_ELEKLOADER:
            env['ELEKLOADER'] = MODSGATE_ELEKLOADER

        def run(*args):
            r = run_tree([sys.executable, ELKLOCK, 'run', u, '--'] + modsgate_args(gate, u, UNITS[u]['port'])
                         + list(args), 300, cwd=os.path.dirname(os.path.abspath(gate)), env=env)
            log.append('$ modsgate %s\n%s%s' % (' '.join(args), r.stdout, r.stderr))
            return r

        def listing(rel):
            r = run('ls', rel) if rel else run('ls')
            return None if r.returncode else mods_rows(r.stdout)

        proto = self.mods_protocol(s, u, 'hardware', log)
        if proto < 0:
            port.release()
            return False, [self.protocol_unknown('/mods items not removed')]
        if proto >= modsteps.READ_PROTOCOL:
            # no route (protocol 2): the library is flat, so a ~T folder is not visible. The files
            # the claim's manifest holds below it (a route-era put, before a migration) are
            # deleted by name; the folder itself cannot be shown gone, so the release says so.
            try:
                names, lines = [], []
                for p in paths:
                    rel = mods_item(p)
                    under = [f.rsplit('/', 1)[1] for f in claim_mods_files_under(u, rel)] \
                        if not rel.endswith('.elemod') else [rel.rsplit('/', 1)[1]]
                    names += [n for n in under if n not in names]
                    lines.append('%s: a protocol-2 loader shows no /mods folders over TELOS, so it cannot be shown '
                                 'gone%s' % (p, '; its files by the claim\'s manifest: %s' % ', '.join(under)
                                             if under else ''))
                _ok, more = self.telos_remove(s, u, log, names) if names else (True, [])
                return False, lines + more
            finally:
                port.release()
                with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                    fh.write('\n'.join(log) + '\n')

        def remove(rel, is_folder):
            """-> True when rel and everything below it is gone."""
            gone = True
            if is_folder:
                rows = listing(rel)
                if rows is None:
                    lines.append('/mods/%s not listed' % rel)
                    return False
                for name, sub in rows:
                    if not name.startswith('~T '):
                        lines.append('/mods/%s/%s is not a ~T item: kept, so /mods/%s stays'
                                     % (rel, name, rel))
                        gone = False
                    elif not remove(rel + '/' + name, sub):
                        gone = False
                if not gone:
                    return False
            r = run('rm', rel)
            if r.returncode:
                lines.append('/mods/%s not removed (%s)' % (
                    rel, 'the write policy refused' if r.returncode == 3 else 'exit %d' % r.returncode))
                return False
            lines.append('removed /mods/%s' % rel)
            return True
        try:
            for p in paths:
                rel = mods_item(p)
                parent, name = rel.rsplit('/', 1) if '/' in rel else ('', rel)
                rows = listing(parent)
                if rows is None:
                    lines.append('%s: its folder is not on the +Drive' % p)
                    continue
                here = dict(rows)
                if name in here:
                    remove(rel, here[name])
                else:
                    lines.append('%s was not on the +Drive' % p)
            left = []
            for p in paths:
                rel = mods_item(p)
                parent, name = rel.rsplit('/', 1) if '/' in rel else ('', rel)
                rows = listing(parent)
                if rows is not None and name in dict(rows):
                    left.append(p)
            top = listing('')
            if top is None:
                return False, lines + ['modsgate ls /mods after the removal failed']
            lines.append('/mods now: %s' % (', '.join(n + ('/' if d else '') for n, d in top) or 'empty'))
            if left:
                return False, lines + ['still in /mods: %s' % ', '.join(left)]
            return True, lines + ['%s gone from /mods (ls)' % ', '.join(paths)]
        finally:
            port.release()
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')

    def remove_sample_items(self, s, u, paths):
        """At release: remove each +Drive root item in `paths` with everything below it (samplegate
        rm and rmdir, which ask the local write policy), then list the root to show them gone.
        Nothing else on the +Drive is entered or removed. -> (ok, lines)"""
        try:
            self.check_connected(u, 'hardware')
            gate = need(SAMPLEGATE, 'samplegate', 'the +Drive sample tool (samplegate.py)')
        except Refused as e:
            return False, ['+Drive items not removed: %s' % e]
        folder = os.path.join(s.folder(u), 'release-drive-%s' % time.strftime('%H%M%S'))
        os.makedirs(folder, exist_ok=True)
        port = self.busy_port(u, 'hardware', 'release: remove the run\'s +Drive items')
        log, lines = [], []

        def run(*args):
            r = run_tree([sys.executable, ELKLOCK, 'run', u, '--', sys.executable, gate, '--port',
                          UNITS[u]['port']] + list(args), 300, cwd=os.path.dirname(os.path.abspath(gate)),
                         env=s.env())
            log.append('$ samplegate %s\n%s%s' % (' '.join(args), r.stdout, r.stderr))
            return r

        def remove(path, is_folder):
            if is_folder:
                r = run('ls', path)
                if r.returncode:
                    lines.append('%s not listed (exit %d)' % (path, r.returncode))
                    return
                for name, sub in drive_rows(r.stdout):
                    remove(path + '/' + name, sub)
            r = run('rmdir' if is_folder else 'rm', path)
            if r.returncode:
                lines.append('%s not removed (%s)' % (
                    path, 'the write policy refused' if r.returncode == 3 else 'exit %d' % r.returncode))
            else:
                lines.append('removed %s' % path)
        try:
            r = run('ls', '/')
            if r.returncode:
                return False, ['samplegate ls / failed: %s' % (r.stdout + r.stderr).strip()[-200:]]
            root = dict(drive_rows(r.stdout))
            for p in paths:
                if p[1:] in root:
                    remove(p, root[p[1:]])
                else:
                    lines.append('%s was not on the +Drive' % p)
            r = run('ls', '/')
            if r.returncode:
                return False, lines + ['samplegate ls / after the removal failed']
            names = [n for n, _ in drive_rows(r.stdout)]
            left = [p for p in paths if p[1:] in names]
            others = [n for n in names if n.startswith('~T ') and '/' + n not in paths]
            if others:                       # named, never removed: no go of this session covers them
                lines.append('other ~T items on the +Drive root, not this session\'s, kept: %s'
                             % ', '.join('/' + n for n in others))
            if left:
                return False, lines + ['still on the +Drive: %s' % ', '.join(left)]
            return True, lines + ['%s gone from the +Drive root (ls)' % ', '.join(paths)]
        finally:
            port.release()
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')

    def t_clear_slots(self, s, a):
        """Between two plans of a go: the unit's test slots copied to the run folder and emptied, as release
        does it, under a clear_slots item of the go (one item, one clear). Needs the claim."""
        u = a.get('unit')
        self.unit(u)
        if not clears_at_release(u):
            raise Refused('the %s has no clear_at_release slots in config.toml: nothing says which are test slots' % u)
        self.check_hardware(s, [u], run=True)
        self.check_connected(u, 'hardware')
        if any(j.sess is s and j.unit == u and j.target == 'hardware' for j in self.running()):
            raise Refused('a hardware run of yours on the %s is still going: clear the slots after it ends' % u)
        item = ('clear-slots', u)
        self.use_approval(s, a.get('approval'), item, 'clear test slots on %s' % u)
        try:
            ok, lines = self.empty_test_slots(s, u, 'between-plans')
        except Refused:                       # the port was in use: nothing was sent
            self.give_back(a.get('approval'), item)
            raise
        s.done.setdefault(u, []).append('test slots %s %s' % (
            slot_text(UNITS[u]['clear_at_release']), 'emptied' if ok else 'NOT ALL EMPTIED'))
        return ['%s: %s test slots %s' % ('ok' if ok else 'fail', u, 'copied to the run folder and emptied' if ok
                                          else 'NOT empty: stop here, the next plan expects them empty')] + lines

    def empty_test_slots(self, s, u, when='release'):
        """At release, and between plans (t_clear_slots): back up and erase every project in the unit's `clear_at_release` slots
        (analogrun `data clear`, which asks the local write policy and keeps the copy), then list
        the projects to show them empty. -> (ok, lines). On a digirun unit (Digitone, Digitakt)
        digirun lists and analogrun erases, as the data tool does there."""
        slots = UNITS[u]['clear_at_release']
        try:
            self.check_connected(u, 'hardware')
            writer = runner()
            lister = os.path.join(need(DIGIHEALTH, 'digihealth', 'the Digitone/Digitakt runner (digihealth)'),
                                  'tools', 'digirun.py') if UNITS[u]['runner'] == 'digirun' else writer
        except Refused as e:
            return False, ['not emptied: %s' % e]
        folder = os.path.join(s.folder(u), '%s-clear-%s' % (when, time.strftime('%H%M%S')))
        port = self.busy_port(u, 'hardware', '%s: empty the test slots' % when)
        try:
            def run(*args):
                script = lister if args[0] == 'ls' else writer
                return run_tree([sys.executable, ELKLOCK, 'run', u, '--', sys.executable, script, '--port',
                                 UNITS[u]['port'], 'data'] + list(args), 300,
                                cwd=os.path.dirname(os.path.dirname(script)), env=s.env())
            os.makedirs(folder, exist_ok=True)
            log, lines = [], []
            r = run('ls', '/projects')
            log.append('$ data ls /projects\n' + r.stdout + r.stderr)
            if r.returncode:
                return False, ['data ls /projects failed: %s' % (r.stdout + r.stderr).strip()[-200:]]
            for n in sorted(set(slots) & occupied_slots(r.stdout)):
                backup = os.path.join(folder, 'slot%d-backup.bin' % n)
                c = run('clear', '/projects/%d' % n, backup, '--yes')
                log.append('$ data clear /projects/%d %s\n%s%s' % (n, backup, c.stdout, c.stderr))
                if c.returncode:
                    lines.append('slot %d not cleared (%s)' % (
                        n, 'the write policy refused' if c.returncode == 2 else 'exit %d' % c.returncode))
                else:
                    lines.append('slot %d backed up (%s) and cleared' % (n, backup))
            r = run('ls', '/projects')
            log.append('$ data ls /projects\n' + r.stdout + r.stderr)
            if r.returncode:
                return False, lines + ['data ls /projects after the clear failed']
            left = sorted(set(slots) & occupied_slots(r.stdout))
            listing = [l.rstrip() for l in r.stdout.splitlines() if l.strip()]
            os.makedirs(os.path.join(STATE, 'unit-state'), exist_ok=True)       # for unit_state
            write_json(os.path.join(STATE, 'unit-state', u + '.json'),
                       {'time': time.time(), 'session': s.sid, 'projects': listing,
                        'listing': os.path.join(folder, 'steps.log')})
            if left:
                return False, lines + ['slot(s) %s still hold a project' % slot_text(left)]
            return True, lines + ['test slots %s empty (data ls)' % slot_text(slots)]
        finally:
            port.release()
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(log) + '\n')

    def t_status(self, s, a):
        rid = a.get('run_id')
        if rid:
            j = self.jobs.get(rid)
            if not j:
                kept = read_json(os.path.join(STATE, 'jobs', os.path.basename(rid) + '.json'), None)
                if kept:                          # it ended before a restart for newer code
                    return kept['summary']
                raise Refused('no run %s' % rid)
            # Wait here for the end rather than have the session poll: one call per run.
            deadline = time.time() + max(0, min(STATUS_WAIT_MAX, float(a.get('wait_s', STATUS_WAIT))))
            while j.state in ('running', 'asking') and time.time() < deadline and not j.listening \
                    and (j.paused() or {'resuming': 1}).get('resuming'):
                time.sleep(0.5)
            pause = j.paused()
            if pause and not pause.get('resuming'):
                return j.summary() + handover.lines(pause, j.id, max(0, int(pause['until'] - time.time()))) + [
                    'written for a known case, to send with recover: [%s]: %s' % (n, '; '.join(plansections.parts(ls)))
                    for n, ls in plansections.of((j.plan_info or {}).get('steps') or [], 'recover')]
            if j.state == 'running' and j.listening and j.usb_audio:
                return j.summary() + [
                    'USB audio play: the run waits for audio played by hand: %s. Ask %s in your thread to '
                    'do exactly that and to say when it is done, then wait for their reply, however long it '
                    'takes; send nothing to the unit. When they say it is done, call listen_done with the id of '
                    'that reply, then status again.' % (j.listening, PERSON)]
            if j.state == 'running' and j.listening and j.replug:
                return j.summary() + [
                    'USB replug: the run waits for a USB replug by hand: %s. Ask %s in your thread to '
                    'do exactly that (a USB replug, not a power cycle) and to say when it is done, then wait '
                    'for their reply, however long it takes; send nothing to the unit. When they say it is '
                    'done, call listen_done with the id of that reply, then status again.' % (j.listening, PERSON)]
            if j.state == 'running' and j.listening and j.power_cycle:
                return j.summary() + [
                    'power cycle: the run waits for a power cycle by hand: %s. Ask %s in your thread to '
                    'do exactly that and to say when it is done, then wait for their reply, however long it '
                    'takes; send nothing to the unit. When they say it is done, call listen_done with the '
                    'id of that reply, then status again.' % (j.listening, PERSON)]
            if j.state == 'running' and j.listening:
                return j.summary() + [
                    'listening: the run waits at a listen step: %s. Tell %s in your thread exactly what '
                    'to listen for, then wait for their reply, however long it takes; send nothing to '
                    'the unit. When they say they have finished, call listen_done with the id of that '
                    'reply, then status again.' % (j.listening, PERSON)]
            return j.summary()
        out = []
        for u in UNITS:
            h = elklock.holder(u)
            if elklock.mine(h, session=s.sid):
                hold = h.get('hold')
                out.append('held: %s for "%s"%s' % (u, h.get('purpose', ''), ', on hold until %s' % stamp(hold['until'])
                                                    if hold else ''))
        out += s.notes[-3:]
        probes = self.din_probes()
        for d, port in sorted(elklock.DIN.items()):
            h, r = elklock.holder(d), probes.get(d) or {}
            out.append('DIN interface %s (%s): %s; last probe: %s' % (
                d, port, 'held by you' if elklock.mine(h, session=s.sid) else
                'held by %s' % elklock.who_of(h) if h else 'free',
                '%s at %s' % ('answered ' + r['unit'] if r.get('unit') else r.get('error') or 'no answer',
                              stamp(r['time'])) if r else 'none'))
        mine = [j for j in self.jobs.values() if j.sess is s]
        out += [j.summary()[0] for j in mine if j.state == 'running']
        for j in [j for j in mine if j.state != 'running'][-3:]:
            out += [j.summary()[0]] + (['  ' + l for l in j.fail] if j.state == 'fail' else [])
        t = self.newer_code()
        if t and self.checked.get(t):
            out.append('newer elkbench code (%s) does not start, so this one keeps serving: %s'
                       % (stamp(t), self.checked[t]))
        elif t:
            why = self.restart_waits_for()
            out.append('newer elkbench code (%s) starts %s' % (
                stamp(t), 'with the next call' if not why else 'when nothing holds it: ' + '; '.join(why)))
        return ['ok: %d claim(s), %d run(s) going' % (
            sum(l.startswith('held') for l in out), sum(j.state == 'running' for j in mine))] + out

    def go_request(self, s, a):
        """-> (items, body): what approve_plan would ask for these plans, flashes and recall
        restores, exactly as it would show it, or Refused with the reason it would refuse. Asks nobody."""
        items, text, infos = [], [], []
        boot = {}                     # unit -> (what the plans so far leave changed for the next boot, by whom)
        flashed = {}                  # unit -> (name, sha256) of the last plan so far in this go that flashes it
        all_infos = [self.plan_info(p) for p in a.get('plans') or []]
        # owner-mods = clear-for-run is go-scoped: one clear per unit, kept across the go's plans, put back
        # by the last such plan's owner-mods put-back (owner_chain)
        roles, chain_errors = self.owner_chain(all_infos)
        if chain_errors:
            raise Refused('owner-mods = clear-for-run: ' + '; '.join(chain_errors))
        for idx, (p, info) in enumerate(zip(a.get('plans') or [], all_infos)):
            if info['emulator']:
                raise Refused('%s is an emulator plan; approve the hardware plan' % p)
            if info.get('runtime'):
                raise Refused('%s has runtime-start steps: a scripted runtime runs in the emulator only, '
                              'never on a unit; a hardware go needs a plan without them' % info['name'])
            if info['check']['errors']:
                raise Refused('%s is refused by the plan checker: %s' % (
                    info['name'], '; '.join(info['check']['errors'])))
            infos.append(info)
            ep = self.plan_pass(info)
            if not ep:
                raise Refused('%s has no passing emulator run of the same steps, refs and OS file: '
                              'run_plan target emulator first' % info['name'])
            missing, start_lines = self.start_lines(info, ep.get('os'))
            if missing:
                raise Refused('%s has no emulator run from start %s on the build of its pass: batch gate '
                              'true with this plan runs them' % (info['name'], ', '.join(missing)))
            owner_known = None
            if info.get('owner_clear'):
                fl = flashed.get(info['unit'])
                why = self.owner_clear_gate(info, ep, fl)
                role, first = roles[idx]
                bad = self.owner_role_gate(info, ep, role, first)
                if bad:
                    why.append(bad)
                if why:
                    raise Refused('%s (owner-mods = clear-for-run): %s' % (info['name'], '; '.join(why)))
                proto, _t = self.last_hardware_protocol(info['unit'])
                owner_known = (self.owner_flash_line(info['unit'], fl)
                               if proto is not None and proto < ownerclear.OWNER_PROTOCOL
                               else self.owner_go_known(info['unit'])) + '\n  ' + \
                    self.owner_role_line(role, first, info)
            if info['flash_sha']:
                flashed[info['unit']] = (info['name'], info['flash_sha'])
            gate_line = ''
            if info['flash_sha']:
                gate_line = self.gate_line(info['unit'], info['key'], info['flash_sha'], info['os_sha'],
                                           ep, boot, info['name'])
            why = sections_refusal(info)
            if why:
                raise Refused(why)
            left, by = boot.get(info['unit'], ([], None))
            now = plancheck.boot_state(info['steps'], left)
            boot[info['unit']] = (now, info['name'] if set(now) - set(left) else by if now else None)
            items.append(dict(item=('plan', info['key']), label='plan ' + info['name'], used=False))
            hand = hand_steps(info['steps'])
            text.append('PLAN %s on %s\n  %s\n  steps: %s%s%s\n  emulator pass: %s%s%s%s%s' % (
                info['name'], info['unit'], info['path'], ', '.join(n for n, _ in info['steps']),
                '\n  FLASH %s\n    sha256 %s%s' % (os.path.basename(info['flash']), info['flash_sha'],
                                                   ' (stock)' if self.is_stock(info['unit'], info['flash_sha'])
                                                   else '') if info['flash'] else '',
                ('\n  runs on %s (sha256 %s)' % (os.path.basename(info['os_file']), info['os_sha'])
                 if info['os_file'] else '') +
                ('\n  writes: ' + '; '.join(info['writes']) if info['writes'] else ''),
                ep.get('run_dir') or stamp(ep['time']),
                (' (from %s)' % ep['start'] if ep.get('start') else '') + gate_line,
                '\n  ran after: ' + ', '.join(ep['after']) if ep.get('after') else '',
                ''.join('\n' + l for l in start_lines + plancheck.go_lines(info['check']) +
                        self.section_lines(info, ep, bool(a.get('handover')))),
                ''.join('\n  NOT TESTED IN THE EMULATOR: ' + h for h in hand) +
                ('\n  ' + self.din_go_line(info['unit']) if info['din'] else '') +
                ''.join('\n  POWER CYCLE BY HAND (the run waits until you say it is done; the emulator pass '
                        'ran its power-off save and a cold boot): ' + c for c in info['power_cycles']) +
                ''.join('\n  USB REPLUG BY HAND, not a power cycle (the run waits until you say it is done, then '
                        'for the unit to answer a ping; not tested in the emulator, whose pass reconnected to '
                        'the same emulator): ' + c for c in info.get('replugs') or []) +
                ''.join('\n  USB AUDIO PLAY BY HAND (the run waits until you have played audio from the computer to the '
                        'Rytm and said so; the emulator pass played silence from its class-compliant host): ' + c
                        for c in info.get('usb_audio') or []) +
                ''.join('\n  SHORT IN THE EMULATOR, IN FULL ON THE UNIT: ' + w for w in info['audio_waits']) +
                ''.join('\n  MODS FILE %s\n    sha256 %s, %d bytes' % (os.path.basename(f), d, n)
                        for f, d, n in info['mods_files']) +
                ''.join('\n  MODS STEP (through modsgate and the write policy): ' + l.split('#')[0].strip() +
                        modsteps.go_note(l) for l in info['mods_steps']) +
                ('\n  ' + (ownerclear.GO_LINE if roles[idx][0] == 'clears' else
                            'OWNER MODS: kept cleared for the go (owner-mods = clear-for-run, as at %s above)'
                            % roles[idx][1]['name']) + '; ' + owner_known if info.get('owner_clear')
                 else '') +
                ''.join('\n  +DRIVE UPLOAD IN THE BACKGROUND (drive-put: Elektron\'s sample-store RPC over the '
                        'plan\'s own port, the write policy\'s sample path rule asked first; the next steps run '
                        'meanwhile): %s\n    writes %s; WAV %s, sha256 %s, %d bytes'
                        % (l, path, os.path.basename(f), d, n) for l, f, d, n, path in info.get('drive_puts') or []) +
                ''.join('\n  TELOS READ LOOP IN THE BACKGROUND (analogrun telosread.py: READ only, over the plan\'s own '
                        'port, while the next steps run; its stop step fails on any READ error, too few whole reads '
                        'or a long gap): ' + l.split('#')[0].strip()
                        for _, ls in info['steps'] for l in ls
                        if l.split('#')[0].strip().lower().startswith('telos-read-loop ')) +
                ('\n  /mods/active: saved to the run folder before the first mods-active, written back by '
                 'mods-active restore or at release' if any(modsteps.op_of(l) == 'mods-active'
                                                           for l in info['mods_steps']) else '') +
                ('\n  TELOS PUT names: on a loader answering TELOS protocol 2 (no /mods route) each is recorded in the '
                 'claim\'s /mods manifest before the upload, /mods/active is saved by READ before the first put or set, '
                 'and AT RELEASE the run\'s ~T entries are set back by TELOS SET, active read back, and each name '
                 'deleted by TELOS DELETE and shown gone in the TELOS list (protocol 2 and 3: modsgate asks INFO at '
                 'each put). A name, or a pending .store.new, that a later TELOS list, READ or DELETE of the run '
                 'showed gone, with no write to it after, needs no DELETE. A FLASH ONTO STOCK is refused while one is '
                 'not shown gone (stock has no TELOS), and on stock release judges them by that evidence' if any(
                     modsteps.op_of(l) == 'telos' and modsteps.words(l)[1:2] in (['put'], ['set'])
                     for l in info['mods_steps']) else '') +
                ('\n  /mods/.armed: planted by mods-plant-armed (a DL_TEST_ARMED loader build only); the next boot '
                 'with mods skips them once and deletes it; release does not remove it' if any(
                     modsteps.op_of(l) == 'mods-plant-armed' for l in info['mods_steps']) else '')))
        shared = plancheck.shared_refs(infos)
        if shared:
            raise Refused('; '.join(shared))
        for kind in ('flashes', 'recall_restores'):
            for f in a.get(kind) or []:
                self.unit(f.get('unit'))
                if kind == 'recall_restores' and f.get('take') is not None:
                    # The image this go's own recall_take writes: it has no bytes yet, so the item
                    # names the take, and the take binds its sha256 to it (note_take).
                    if f.get('image'):
                        raise Refused('a recall restore names an image or a take, not both')
                    name = take_name(f['take'])
                    items.append(dict(item=('restore-take', f['unit'], name), used=False,
                                      label='recall restore of take %s on %s' % (name, f['unit'])))
                    text.append('TOTAL RECALL RESTORE on %s (replaces the active project) of the image '
                                'recall_take %r writes in this run: %s in this session\'s run folder, as that '
                                'take wrote it (ungated: Total Recall can\'t run in the emulator)'
                                % (f['unit'], name[:-4], name))
                    continue
                img = os.path.abspath(f.get('image', ''))
                if not os.path.isfile(img):
                    raise Refused('no file %s' % img)
                d = sha256(img)
                if kind == 'flashes':
                    over = self.os_on_unit(s, f['unit'], f.get('over'))
                    fep = self.flash_pass(f['unit'], d, over)
                    if not fep:
                        raise Refused('%s has not flashed over %s and booted in the %s emulator: flash target '
                                      'emulator first, on an emulator booted on that OS' % (
                                          os.path.basename(img), os.path.basename(f['over']) if f.get('over')
                                          else 'the OS this session flashed last', f['unit']))
                    items.append(dict(item=('flash', f['unit'], d), used=False,
                                      label='flash %s on %s' % (os.path.basename(img), f['unit'])))
                    text.append('FLASH %s on %s\n  sha256 %s%s\n  over %s (sha256 %s)%s' % (
                        os.path.basename(img), f['unit'], d, ' (stock)' if self.is_stock(f['unit'], d) else '',
                        os.path.basename(f['over']) if f.get('over') else 'the OS this session flashed last',
                        over, self.gate_line(f['unit'], None, d, over, fep, boot, os.path.basename(img))))
                else:
                    items.append(dict(item=('restore', f['unit'], d), used=False,
                                      label='recall restore %s on %s' % (os.path.basename(img), f['unit'])))
                    text.append('TOTAL RECALL RESTORE %s on %s (replaces the active project)\n  sha256 %s'
                                % (os.path.basename(img), f['unit'], d))
        if not items:
            raise Refused('nothing to approve: give plans, flashes or recall_restores')
        clears = clear_items(a)
        for u, n in clears.items():
            items += [dict(item=('clear-slots', u), used=False, label='clear test slots on %s' % u) for _ in range(n)]
            text.append('CLEAR TEST SLOTS on %s, %s: project slots %s, whatever they hold, copied to the run '
                        'folder and erased (data clear), then listed to show them empty'
                        % (u, 'once between the plans' if n == 1 else '%d times between the plans' % n,
                           slot_text(UNITS[u]['clear_at_release'])))
        if a.get('flashes') or any(i['flash'] for i in infos):
            text.append('IF A FLASH STALLS ON ITS RESTART (the unit is still on USB %d s after the commit and never '
                        'left: stock A4 1.56 can, when it is the OS being replaced): the stall branch, no reflash. No '
                        'MIDI port is opened on it; you read its screen and power cycle it by hand, and say done in '
                        'the thread; elkbench watches it leave USB and come back (elkflash usb-cycle), then reads it '
                        'back (it answers and on which OS, a shot, stats twice %d s apart on an analoghealth build). '
                        'Kernel-PnP events and midisrv go to the evidence folder.' % (45, STALL_STATS_GAP))
        for u in sorted({i['unit'] for i in infos} | {f.get('unit') for f in a.get('flashes') or []}
                        | {f.get('unit') for f in a.get('recall_restores') or []} | set(clears)):
            if clears_at_release(u):
                text.append('AT RELEASE on %s, however the run ends: project slots %s, whatever they hold, '
                            'backed up to the run folder and erased (data clear), then listed to show them empty'
                            % (u, slot_text(UNITS[u]['clear_at_release'])))
        named = drive_items(a)
        for info in infos:
            for _l, _f, _d, _n, path in info.get('drive_puts') or []:
                top = '/' + path.strip('/').split('/')[0]
                if top not in named.get(info['unit'], []):
                    raise Refused('%s: drive-put writes %s; name %s in drive_items, so the release removes '
                                  'it however the run ends' % (info['name'], path, top))
        for u, paths in sorted(named.items()):
            mods = [p for p in paths if p.startswith('/mods/')]
            root = [p for p in paths if p not in mods]
            how = []
            if root:
                how.append('%s each removed with all it holds (samplegate rm/rmdir), then the +Drive root '
                           'listed to show them gone' % ', '.join(root))
            if mods:
                how.append('%s each removed with the ~T items it holds (modsgate rm, the write policy asked '
                           'for each), then /mods listed by the Drive Loader\'s own listing (modsgate ls) to '
                           'show them gone; stock cannot list /mods, so the run removes them before its '
                           'last flash (the stock restore). On a loader answering TELOS protocol 2 (no /mods '
                           'route) the files the claim\'s manifest holds below them go by TELOS DELETE and the '
                           'TELOS list shows them gone; a folder is not visible there, so release says so and '
                           'keeps the claim' % ', '.join(mods))
            text.append('+DRIVE on %s: the run creates %s (its own ~T items; nothing else on the +Drive is '
                        'used). AT RELEASE on %s, however the run ends: %s'
                        % (u, ', '.join(paths), u, '; '.join(how)))
        if a.get('handover'):
            pausing = sorted({i['unit'] for i in infos if can_pause(i['unit'])})
            why = handover_refusal('hardware') or (None if pausing else
                                                   'handover: none of these plans runs on a unit whose runner can pause')
            if why:
                raise Refused(why)
            for it, info in zip(items, infos):        # the plans' items come first, in this order
                if info['unit'] in pausing:
                    it['handover'] = True
            text.append(handover.go_line(pausing))
        if a.get('second_try'):
            text += self.second_try_lines(items, infos)
        purpose = (a.get('purpose') or '').strip() or '(no purpose given)'
        body = ('An AI session asks for one go for this hardware run.\n\nSession %s (%s)\n'
                'Purpose: %s\n\n%s\n\nEach item runs once%s; the go expires in %d h.\n'
                'Approve?' % (s.sid[:8], s.cwd, purpose, '\n\n'.join(text),
                              ', and once more only as said above' if a.get('second_try') else '', APPROVAL_TTL // 3600))
        return items, body

    def gate_line(self, unit, plan, digest, over, ep, boot, name):
        """The go request's line on how a flash between fixed OS files is gated ('' for any other
        flash, which gates in the run's order as before), or Refused. A cached pass counts at the
        run's first flash and after plans that put back all they changed for the next boot
        (/mods/active, ~T items in /mods, SETTINGS); after a plan that leaves any of it changed,
        the flash's own pass must have run after that plan (proposed F3a)."""
        if not (self.is_fixed(unit, digest) and self.is_fixed(unit, over)):
            return ''
        left, by = boot.get(unit, ([], None))
        if left:
            if 'plan ' + by not in (ep.get('after') or []):
                raise Refused('%s flashes after %s, which leaves %s changed for the next boot: a cached flash '
                              'gate does not count there; gate it in the run\'s order (run_plan target emulator '
                              'on the emulator that ran %s, then this)' % (name, by, '; '.join(left), by))
            return '\n  gate: gated in this run\'s order, after %s (it leaves %s changed)' % (by, '; '.join(left))
        fp, why = self.fixed_pass(unit, plan, digest, over)
        if fp:
            return '\n  gate: cached pass %s (%s), key matches' % (
                fp.get('run_dir') or fp.get('log') or 'of a bare flash', stamp(fp['time']))
        return '\n  gate: gated in this run\'s order (%s)' % why

    def idle_units(self, s):
        """Units this session holds with nothing going on them (no run, nobody listening)."""
        return [u for u in UNITS if elklock.mine(elklock.holder(u), session=s.sid)
                and not (elklock.holder(u) or {}).get('listening')
                and not any(j.sess is s and j.unit == u and j.target == 'hardware' for j in self.running())]

    def t_approval_text(self, s, a):
        """The go request approve_plan would make, exactly, with its text id: ask for it in the thread
        with SHORT_REQUEST, and after the person's yes call approve_plan with that text_id. Asks nobody."""
        items, body = self.go_request(s, a)
        tid = hashlib.sha256(body.encode()).hexdigest()[:12]
        with self.lock:
            now = time.time()
            self.texts = {k: v for k, v in self.texts.items() if now - v < DIALOG_TIMEOUT}
            self.texts['%s %s' % (s.sid, tid)] = now
            write_json(self.texts_path, self.texts)
        out = ['ok: approve_plan would ask for %d item(s); text_id %s' % (len(items), tid)]
        if FALLBACK != 'popup':
            out.append('ask for it once in your thread with %s; after %s\'s typed yes, approve_plan with this '
                       'text_id and reply (their message\'s id) records that yes with no second request (within %d min)'
                       % (SHORT_REQUEST, PERSON, DIALOG_TIMEOUT // 60))
        held = self.held_for(s, self.go_units(a))
        idle = [u for u in self.idle_units(s) if u not in held]
        if idle:
            out.append('note: approve_plan refuses while you hold %s idle: release first' % ', '.join(idle))
        try:
            self.one_go_at_a_time(s, held.values())
        except Refused as e:
            out.append('note: approve_plan refuses now: %s' % e)
        return out + ['', body]

    def go_units(self, a):
        """The units the plans, flashes, slot clears and recall restores of a go request are for."""
        return {self.plan_info(p)['unit'] for p in a.get('plans') or []} | set(a.get('clear_slots') or []) | {
            f.get('unit') for k in ('flashes', 'recall_restores') for f in a.get(k) or []}

    def t_check_plan(self, s, a):
        """The plan checker on each plan, and whether a go for it would be accepted now (its
        emulator pass, its OS file's flash pass, references shared with the other plans)."""
        plans = a.get('plans') or []
        if not plans:
            raise Refused('give plans: hardware plan files')
        out, infos, bad = [], [], 0
        flashed = {}                  # as go_request: an earlier plan here that flashes the unit
        loaded = []
        for p in plans:
            try:
                loaded.append((p, self.plan_info(p), None))
            except Refused as e:
                loaded.append((p, None, e))
        # owner-mods = clear-for-run's go scope over the plans as a go would take them (owner_chain)
        hw = [i for _p, i, _e in loaded if i and not i['emulator']]
        roles, chain_errors = self.owner_chain(hw)
        roles = {id(hw[k]): r for k, r in roles.items()}
        for p, info, e in loaded:
            if e is not None:
                out.append('refused: %s: %s' % (p, e))
                bad += 1
                continue
            c = info['check']
            gate = []
            if info['emulator']:
                gate.append('an emulator plan: check the hardware plan')
            else:
                ep = self.plan_pass(info)
                if not ep:
                    gate.append('no emulator pass of these steps, refs and OS file yet')
                missing, lines = self.start_lines(info, (ep or {}).get('os'))
                gate += ['no run from start %s yet (batch gate runs it)' % m for m in missing]
                if info.get('owner_clear'):
                    owner_why = self.owner_clear_gate(info, ep, flashed.get(info['unit']))
                    role, first = roles.get(id(info), ('clears', info))
                    bad_role = self.owner_role_gate(info, ep, role, first) if ep else None
                    if bad_role:
                        owner_why.append(bad_role)
                    gate += owner_why
                    if owner_why:
                        bad += 1
                    out_owner = '  owner-mods = clear-for-run: ' + self.owner_go_known(info['unit']) + \
                        '; run start asks INFO (protocol 3) and READ .store.new/.units.new before any write\n  ' + \
                        self.owner_role_line(role, first, info)
                else:
                    out_owner = None
                if info['flash_sha']:
                    flashed[info['unit']] = (info['name'], info['flash_sha'])
            infos.append(info)
            head = 'refused' if c['errors'] or info['emulator'] else 'ok'
            bad += head == 'refused'
            out.append('%s: %s (%s)%s' % (head, info['name'], info['path'],
                                          ': the plan checker would refuse it' if c['errors'] else ''))
            why = sections_refusal(info)
            out += ['  ERROR: ' + e for e in c['errors']] + plancheck.go_lines(c) + self.section_lines(
                info, None if info['emulator'] else ep, True) + ['  gate: ' + g for g in gate + ([why] if why else [])]
            if not info['emulator'] and out_owner:
                out.append(out_owner)
            if info['din'] and not info['emulator']:
                out.append('  ' + self.din_go_line(info['unit']))
        for e in plancheck.shared_refs(infos):
            out.append('refused: ' + e)
            bad += 1
        for e in chain_errors:
            out.append('refused: owner-mods = clear-for-run: ' + e)
            bad += 1
        return ['%s: %d plan(s) checked, %d refused' % ('ok' if not bad else 'refused', len(plans), bad)] + out

    def t_unit_state(self, s, a):
        """What is known about a unit without touching it, each with its age: the claim now, the
        last handoff note (OS, active project), the last project listing a hardware `data ls`
        saw, and the last test-log row."""
        u = a.get('unit')
        self.unit(u)
        def age(t):
            if not t:
                return 'time unknown'
            d = time.time() - t
            return '%s, %s ago' % (stamp(t), '%d min' % (d // 60) if d < 7200 else '%.1f h' % (d / 3600)
                                    if d < 172800 else '%d days' % (d // 86400))
        h = elklock.holder(u)
        out = ['ok: %s as known now (%s); nothing was read from the unit' % (u, stamp()),
               'claim: ' + elklock.describe(u, h).split(None, 1)[1]]
        ho = read_json(elklock.path(u, '.handoff.json'), {})
        if ho:
            out.append('last handoff (%s, %s): %s' % (age(ho.get('time')), ho.get('ended', '?'), ho.get('note', '')))
            out += ['  %s: %s' % (k, ho[k]) for k in ('os', 'active_project') if ho.get(k)]
        else:
            out.append('last handoff: none recorded')
        ls = read_json(os.path.join(STATE, 'unit-state', u + '.json'), {})
        if ls.get('projects'):
            out.append('projects (hardware data ls, %s):' % age(ls.get('time')))
            out += ['  ' + l for l in ls['projects'][:40]]
        else:
            out.append('projects: no hardware listing recorded yet (data ls /projects target hardware)')
        log = os.path.join(UNITS[u]['evidence'], 'test-log.md')
        try:
            with open(log, encoding='utf-8') as fh:
                rows = [l.strip() for l in fh if l.startswith('| 2')]
            out.append('last test-log row: ' + (rows[-1] if rows else 'none'))
        except OSError:
            out.append('last test-log row: no test log yet')
        proto, t = self.last_hardware_protocol(u)
        out.append('TELOS protocol (last hardware INFO): %s' % ('%d (%s)' % (proto, age(t)) if proto is not None
                                                               else 'none recorded'))
        out += self.owner_pending_lines([u])
        return out + ['A claim and a fresh look at the unit (OS, data ls) still come before any write.']

    def t_approve_plan(self, s, a):
        items, body = self.go_request(s, a)
        held = self.held_for(s, self.go_units(a))     # units on hold after a stop: an addition may be asked
        self.one_go_at_a_time(s, held.values())
        tid = a.get('text_id')
        if tid and hashlib.sha256(body.encode()).hexdigest()[:12] != tid:
            raise Refused('the go request changed since approval_text gave text_id %s (a plan, pass or file '
                          'changed): fetch it again, post the new text and ask again' % tid)
        reply = a.get('reply')
        if reply is not None:
            # The person typed their yes under the approval_text the session posted: that text is what
            # this request would show, so asking again would only make them answer twice. As weak as
            # answer_in_thread (the daemon cannot tell who wrote it), so only where that route is on.
            if FALLBACK == 'popup':
                raise Refused('approval_fallback is popup here: only the popup on the PC counts; call '
                              'approve_plan without reply')
            if not tid:
                raise Refused('reply needs the text_id of the approval_text you posted')
            given = self.texts.get('%s %s' % (s.sid, tid))
            if not given:
                raise Refused('this session was not given text_id %s by approval_text (or its yes was used): '
                              'fetch it, post it and ask again' % tid)
            if time.time() - given > DIALOG_TIMEOUT:
                raise Refused('text_id %s was given %d min ago; an unanswered request is a No after %d min: '
                              'fetch approval_text again, post it and ask again'
                              % (tid, (time.time() - given) // 60, DIALOG_TIMEOUT // 60))
            if not reply_id(reply):
                raise Refused('reply must name %s\'s message in the thread (its id or link), not its words'
                              % PERSON)
        # Ask first, claim after the yes (owner, 2026-10-24): a unit held while the person
        # decides is idle and blocks everyone queued for it. Held only for a run that is going
        # or a listening test, it may stay.
        idle = [u for u in self.idle_units(s) if u not in held]
        if idle:
            raise Refused('release %s first: ask for the go before claiming, then claim after the yes '
                          '(your go lasts %d h) and check the unit\'s state before writing'
                          % (', '.join(idle), APPROVAL_TTL // 3600))
        job = Job(s, 'approval', ', '.join(sorted({i['label'].split(' on ')[-1] for i in items})),
                  'hardware', 'approval request')
        job.body = body

        def settle(ok, how):
            if job.state in ('approved', 'refused'):   # answered already, the other way (popup or thread)
                return ['%s: %s' % ('ok' if job.state == 'approved' else 'refused', job.lines[0])]
            if ok:
                token = 'ap-' + secrets.token_hex(6)
                with self.lock:
                    self.approvals[token] = dict(session=s.sid, items=items, created=time.time(),
                                                 expires=time.time() + APPROVAL_TTL, text=body,
                                                 drive=drive_items(a))
                    self.save_approvals()
                for u in held:            # answered: the claim goes on under its usual end times
                    self.end_hold(u)
                job.state, job.lines = 'approved', ['token: %s (covers %s; expires %s)' % (
                    token, '; '.join(i['label'] for i in items), stamp(time.time() + APPROVAL_TTL))]
            else:
                job.state, job.lines = 'refused', ['%s said no in %s, or did not answer' % (PERSON, how)]
            job.ended = time.time()
            self.log_line({'session': s.sid, 'job': job.id, 'end': job.state, 'via': how,
                           'items': [i['label'] for i in items]})
            return ['%s: %s' % ('ok' if ok else 'refused', job.lines[0])]

        job.settle = settle
        with self.lock:
            self.jobs[job.id] = job
        if reply is not None:
            with self.lock:
                self.texts.pop('%s %s' % (s.sid, tid), None)     # one yes, one go
                write_json(self.texts_path, self.texts)
            return settle(True, 'the thread (message %s, a yes to approval_text %s)' % (reply_id(reply), tid))
        if a.get('_elicit'):
            # The launcher says its client can ask the person itself (MCP elicitation): it
            # shows `body` in the client and comes back with the answer (Handler, method 'answer').
            job.state = 'asking'
            return {'elicit': {'request': job.id, 'message': body},
                    'lines': ['asking: %s, the client asks %s to approve %d item(s)' % (job.id, PERSON, len(items))]}
        return self.popup(job)

    def popup(self, job):
        """The fallback: a dialog on this PC's desktop."""
        job.state = 'running'

        def ask():
            with self.dialog:
                ok = ask_person(getattr(job, 'title', 'Hardware test run: approve?'), job.body)
            job.settle(ok, 'the popup on the PC')

        threading.Thread(target=ask, daemon=True).start()
        out = ['waiting: %s, a dialog on the PC asks %s to approve; status with run_id %s waits for '
               'the token' % (job.id, PERSON, job.id)]
        if getattr(job, 'thread_ok', False):         # approval_fallback both
            out.append('%s may answer in your thread instead: ask there with %s, then answer_in_thread with '
                       'their reply; the first answer counts\n\n%s' % (PERSON, SHORT_REQUEST, job.body))
        return out

    def in_thread(self, job):
        """approval_fallback thread: no popup; the session asks in the chat it reports to (a
        thread, a channel) and passes the person's reply on with answer_in_thread. No answer in DIALOG_TIMEOUT is a No."""
        job.state = 'running'

        def expire():
            time.sleep(DIALOG_TIMEOUT)
            job.settle(False, 'the thread')

        threading.Thread(target=expire, daemon=True).start()
        return ['waiting: %s, the client could not show the prompt: ask in your thread with %s, then '
                'answer_in_thread with %s\'s reply (no answer in %d min is a No)\n\n%s'
                % (job.id, SHORT_REQUEST, PERSON, DIALOG_TIMEOUT // 60, job.body)]

    def answer(self, s, req):
        """The person's answer to an approval asked in the client, relayed by that session's launcher."""
        job = self.jobs.get(req.get('request'))
        if not job or job.kind not in ('approval', 'heard') or job.sess is not s or job.state != 'asking':
            raise Refused('no approval of this session is waiting for an answer')
        if req.get('fallback'):
            # the client could not show the prompt (Remote Control): approval_fallback decides
            job.thread_ok = FALLBACK in ('thread', 'both')
            return self.in_thread(job) if FALLBACK == 'thread' else self.popup(job)
        return job.settle(bool(req.get('accept')), 'the client')

    def t_answer_in_thread(self, s, a):
        """The person's answer in the session's chat thread, relayed by the session, for an approval its
        client could not show. Weaker than the popup: the daemon cannot tell who wrote it, so the
        log keeps the message id for the person to check."""
        job = self.jobs.get(a.get('request'))
        if not job or job.kind not in ('approval', 'heard') or job.sess is not s or job.state != 'running' \
                or not getattr(job, 'thread_ok', False):
            raise Refused('no approval of this session is waiting for an answer in the thread')
        mid = reply_id(a.get('message_id'))
        if not mid:
            raise Refused('message_id must name %s\'s reply in the thread (its id or link)' % PERSON)
        return job.settle(a.get('approve') is True, 'the thread (message %s)' % mid)

    def leave_hardware(self, s, name, a):
        """Emulator work while holding a unit gives the unit back (owner, 2026-10-24): a session
        that has to change a test and go back to the emulator must not keep the hardware from
        everyone meanwhile. Kept only while one of its hardware runs is going or the person is
        listening. -> lines for the reply."""
        if not (a.get('target') == 'emulator' or (name == 'emulator' and a.get('action') == 'start')
                or (name == 'batch' and not a.get('stop'))):
            return []
        out = []
        for u in UNITS:
            h = elklock.holder(u)
            if not elklock.mine(h, session=s.sid):
                continue
            if h.get('listening'):
                out.append('kept your %s claim: %s is listening to it' % (u, PERSON))
                continue
            if any(j.sess is s and j.unit == u and j.target == 'hardware' for j in self.running()):
                out.append('kept your %s claim: a hardware run of yours is still going' % u)
                continue
            r = self.t_release(s, {'unit': u, 'accept_non_stock': True,
                                   'note': 'released by elkbench: the session went back to emulator testing'})
            out.append('%s your %s claim, as emulator work while holding a unit gives it back; claim it again '
                       'for the next hardware run%s' % ('released' if r[0].startswith('ok') else 'could not release',
                                                         u, '' if r[0].startswith('ok') else ': ' + r[0]))
        return out

    # -- listening tests --

    def t_listen(self, s, a):
        """The person listens to a unit now (a listening test outside a plan): the claim cannot
        time out and nothing may drive the unit until listen_done."""
        u = a.get('unit')
        self.unit(u)
        what = (a.get('what') or '').strip()
        if not what:
            raise Refused('say what %s listens for (what)' % PERSON)
        self.check_hardware(s, [u])
        if any(j.sess is s and j.unit == u and j.target == 'hardware' for j in self.running()):
            raise Refused('a hardware run of yours on %s is still going; a listen step in its plan does '
                          'this' % u)
        r = subprocess.run([sys.executable, ELKLOCK, 'listen', u, '--for', what], env=s.env(),
                           capture_output=True, text=True, timeout=30, **NOWIN)
        if r.returncode:
            raise Refused('elklock listen %s: %s' % (u, (r.stdout + r.stderr).strip()[-200:]))
        self.log_line({'session': s.sid, 'listen': what, 'unit': u})
        return ['listening: the %s is held for %s and cannot time out; nothing may drive it now' % (u, PERSON),
                'tell them in your thread exactly what to listen for, then wait for their reply, however '
                'long it takes; when they say they have finished, call listen_done with the id of that reply']

    def listening_on(self, s, u):
        """-> (what, the paused plan job or None) if the person is listening to `u` for `s`."""
        for j in self.running():
            if j.sess is s and j.unit == u and j.listening:
                return j.listening, j
        h = elklock.holder(u) or {}
        if elklock.mine(h, session=s.sid) and h.get('listening'):
            return h['listening'].get('what', ''), None
        return None, None

    def t_listen_done(self, s, a):
        """End a listening test, only on the person's word: the id of their reply in the thread
        saying they have finished, or, without one, the same prompt as an approval."""
        u = a.get('unit')
        self.unit(u)
        what, plan_job = self.listening_on(s, u)
        if what is None:
            raise Refused('no listening test of yours is going on on %s' % u)
        job = Job(s, 'heard', u, 'hardware', 'listening confirmation')
        job.title = 'Listening test: finished?'
        job.body = ('An AI session holds the %s for your listening test:\n\n  %s\n\nHave you finished '
                    'listening? Yes gives the unit back to the session; No keeps it waiting.' % (u, what))
        if plan_job and plan_job.usb_audio:
            job.title = 'USB audio play: done?'
            job.body = ('An AI session\'s test plan waits for you to %s.\n\nHave you played it and closed the '
                        'player? Yes lets the plan go on; No keeps it waiting.' % what)
        if plan_job and plan_job.replug:
            job.title = 'USB replug: done?'
            job.body = ('An AI session\'s test plan waits for you to %s.\n\nHave you done it, with the '
                        'unit left switched on? Yes lets the plan go on (it waits for the unit\'s USB MIDI '
                        'port to answer); No keeps it waiting.' % what)
        if plan_job and plan_job.power_cycle:
            job.title = 'Power cycle: done?'
            job.body = ('An AI session\'s test plan waits for you to %s.\n\nHave you done it, and is the '
                        'unit on its start screen? Yes lets the plan go on; No keeps it waiting.' % what)

        def settle(ok, how):
            if job.state in ('approved', 'refused'):
                return ['%s: %s' % ('ok' if job.state == 'approved' else 'refused', job.lines[0])]
            if ok:
                subprocess.run([sys.executable, ELKLOCK, 'heard', u, '--by', how], env=s.env(),
                               capture_output=True, timeout=30, **NOWIN)
                with self.lock:                                   # or cancel, never both
                    on = plan_job if plan_job and not plan_job.cancelled else None
                    if on:
                        on.listening = None
                        try:
                            os.remove(on.listen_file)             # the plan's listen step goes on
                        except FileNotFoundError:
                            pass
                job.state, job.lines = 'approved', ['%s has finished listening (%s); %s' % (
                    PERSON, how, 'the plan goes on: status with run_id %s' % on.id if on
                    else 'the unit is yours again')]
            else:
                job.state, job.lines = 'refused', ['%s has not finished listening (%s): keep waiting, '
                                                   'send nothing to the unit' % (PERSON, how)]
            job.ended = time.time()
            self.log_line({'session': s.sid, 'job': job.id, 'heard': job.state, 'via': how, 'unit': u})
            return ['%s: %s' % ('ok' if ok else 'refused', job.lines[0])]

        job.settle = settle
        with self.lock:
            self.jobs[job.id] = job
        mid = (a.get('message_id') or '').strip()
        if mid:
            if not reply_id(mid):
                raise Refused('message_id must name %s\'s reply in the thread (its id or link)' % PERSON)
            return settle(True, 'the thread (message %s)' % mid)
        if a.get('_elicit'):
            job.state = 'asking'
            return {'elicit': {'request': job.id, 'message': job.body},
                    'lines': ['asking: %s, the client asks %s whether they have finished listening' % (job.id, PERSON)]}
        return self.popup(job)

    def t_cancel(self, s, a):
        """End this session's hardware plan while it waits for the person at a listen, power-cycle, USB
        replug or USB audio step, without its next step. Only there: at such a wait nothing is being sent
        (no flash, no step), and the runner let go of every key before it began to wait (analogrun's and
        digirun's listen step; the stages elkbench runs itself have no runner at all). The claim stays.
        The person may still be listening, or at the power switch: the unit stays held for them until
        their word, message_id here or listen_done later."""
        job = self.jobs.get(a.get('run_id'))
        if not job or job.sess is not s:
            raise Refused('no run %s of this session' % a.get('run_id'))
        if (job.kind != 'plan' and not job.rescue) or job.target != 'hardware':
            raise Refused('cancel ends a hardware plan that waits for %s; %s is a %s run (%s)' % (
                PERSON, job.id, job.kind, job.target))
        mid = (a.get('message_id') or '').strip()
        if mid and not reply_id(mid):
            raise Refused('message_id must name %s\'s message in the thread (its id or link)' % PERSON)
        u = job.unit
        # watch_listen sets job.listening just before it marks the unit in elklock: wait for the mark, so
        # that it cannot come after the end of the hold below
        deadline = time.time() + 10
        while job.state == 'running' and job.listening and time.time() < deadline \
                and not (elklock.holder(u) or {}).get('listening'):
            time.sleep(0.1)
        with self.lock:
            if job.cancelled:
                raise Refused('%s is already cancelled' % job.id)
            if job.state != 'running':
                raise Refused('%s has ended (%s)' % (job.id, job.state))
            if job.stall_wait or elklock.stalled(u):
                raise Refused('%s waits for the power cycle of a stalled flash: that is not cancelled. %s power '
                              'cycles the %s, then listen_done' % (job.id, PERSON, u))
            if not job.listening or not os.path.exists(job.listen_file):
                raise Refused('%s is not waiting at a listen, power-cycle, replug or USB audio step: cancel never '
                              'cuts into a step or a flash; status says when it waits' % job.id)
            what, proc = job.listening, job.proc
            job.cancelled = 'at %s, %s' % (time.strftime('%H:%M:%S'), (a.get('note') or '').strip() or 'no reason given')
        if proc:                              # a runner at its listen step: ended before the file goes, or
            kill_tree(proc)                   # it would take that as the person's word and go on
            try:
                proc.wait(DRAIN)
            except subprocess.TimeoutExpired:
                with self.lock:               # the file stays: the runner still waits, and sends nothing
                    job.cancelled = None
                return ['fail: the runner of %s could not be ended; it still waits, and the %s stays held'
                        % (job.id, u)]
        try:
            os.remove(job.listen_file)
        except FileNotFoundError:
            pass
        end = time.time() + DRAIN
        while not job.ended and time.time() < end:
            time.sleep(0.1)
        job.listening = None
        self.log_line({'session': s.sid, 'cancel': job.id, 'unit': u, 'at': what, 'why': job.cancelled})
        out = ['ok: %s cancelled at its wait (%s); no later step ran, no key is held, and the claim is kept'
               % (job.id, what)]
        if mid:
            subprocess.run([sys.executable, ELKLOCK, 'heard', u, '--by', 'the thread (message %s)' % reply_id(mid)],
                           env=s.env(), capture_output=True, timeout=30, **NOWIN)
        if (elklock.holder(u) or {}).get('listening'):
            out.append('the %s stays held for %s, who may still be listening or at the unit: when they say in the '
                       'thread that they have finished, listen_done with that message\'s id; until then nothing may '
                       'drive it' % (u, PERSON))
        else:
            out.append('the %s is yours again: look at its state before anything else' % u)
        return out + ['the plan\'s later steps, its cleanup too, did not run; its go item is used']

    def t_emulator(self, s, a, snapshot=None, power_off=False, usb_audio=False):
        """Start, stop or list the emulators: always headless (no window) and each session its
        own, its USB MIDI port on a TCP port of its own (analog-emu --usb-midi-tcp, digiemu's
        usbrun), so emulators need no loopMIDI and never queue for one another."""
        act = a.get('action') or 'status'
        if act == 'status':
            out = []
            for (sid, u), e in self.emulators.items():
                if e['proc'].poll() is None:
                    out.append('%s emulator of session %s on %s (%s)%s' % (
                        u, sid[:8], e['address'], e['build'], ' <- yours' if sid == s.sid else ''))
            ours = {e['proc'].pid for e in self.emulators.values()}
            for u in UNITS:
                for pid in set(self.emulator_procs(u)) - ours:
                    out.append('%s emulator pid %d started outside elkbench (loopMIDI ports)' % (u, pid))
            return ['ok: %d emulator(s) running' % len(out)] + out
        u = self.unit(a.get('unit'))
        if u.get('emulator') == 'fwcheck':
            raise Refused('there is no %s emulator with USB MIDI yet: flash target emulator (no build) '
                          'runs digiemu\'s emu.fwcheck as the gate' % a['unit'])
        if not u.get('emu_exe') and u.get('emulator') != 'digiemu':
            raise Refused('there is no %s emulator' % a['unit'])
        mine = self.emulators.get((s.sid, a['unit']))
        if act == 'stop':
            if not mine or mine['proc'].poll() is not None:
                # stopped already, or never started: what stop is for is true (36 calls were refused so)
                return ['ok: no %s emulator of yours was running; nothing to stop' % a['unit']]
            self.stop_emulator(mine)
            return ['ok: stopped your %s emulator' % a['unit']]
        if act != 'start':
            raise Refused("action is 'start', 'stop' or 'status'")
        replaced = []
        if mine and mine['proc'].poll() is None:
            if not truth(a.get('replace') or False, 'replace'):
                raise Refused('this session already runs a %s emulator on %s; stop it first, or start with '
                              'replace true' % (a['unit'], mine['address']))
            # only this session's own emulator of the unit: never one of another session or started by hand
            self.emu_in_use(s, a['unit'], 'replace')
            self.stop_emulator(mine)
            replaced = ['replaced: your %s emulator on %s (%s) was stopped first' % (
                a['unit'], mine['address'], mine['build'])]
        minutes = min(max(int(a.get('minutes') or 60), 1), 240)
        timing = emu_timing(a['unit'], a, a.get('_plan'))
        # power_off: started with --power-off, so that a later plan with power-cycle steps runs on
        # it as it is (after the plans that set up its state) instead of on a fresh boot
        power_off = power_off or bool(a.get('power_off'))
        if HEADROOM:                                 # room on the PC for one more emulator
            ok, r = headroom.acquire(HEADROOM, CFG['headroom_wait'])
            if not ok:
                raise Refused('no room on this PC for another emulator after %.0f s: %s (%s)'
                              % (CFG['headroom_wait'], r['why'], HEADROOM.text()))
        if u.get('emulator') == 'digiemu':           # snapshot: a setup snapshot's key
            if power_off and not self.digiemu_has_power_off():
                raise Refused('power_off needs a digiemu whose tools/usbrun.py has --power-off')
            return self.digiemu_start(s, a['unit'], a.get('build'), minutes, snapshot, power_off) + replaced
        exe =os.path.join(need(ANALOG_EMU, 'analog_emu', 'the analog-emu emulators'), u['emu_exe'])
        work =os.path.join(EMUS, '%s-%s' % (a['unit'], s.sid[:8]))
        os.makedirs(work, exist_ok=True)
        self.prune_emu_copies_soon()                 # room for this one's copies: idle folders go
        flash = os.path.join(work, 'flash.img')
        flashed = os.path.join(work, 'flash.json')   # which OS file the flash holds
        keep = bool(a.get('keep_flash'))
        if keep:
            # analog-emu boots a FIRMWARE it is given, and the OS in --flash only when given none
            if a.get('build'):
                raise Refused('keep_flash boots what an upgrade left in the flash: leave build out')
            if not os.path.isfile(flash):
                raise Refused('this session\'s %s emulator has no flash to keep: start it with build'
                              % a['unit'])
            build = None
            label = read_json(flashed, {}).get('image') or 'the OS in its flash'
            sha = read_json(flashed, {}).get('sha')
        else:
            build = os.path.abspath(a.get('build') or '')
            if not os.path.isfile(build):
                raise Refused('build is the OS .syx to boot (or keep_flash to boot what was flashed into it)')
            if os.path.exists(flash):
                os.remove(flash)                      # a new flash boots the build given
            label = os.path.basename(build)
            sha = sha256(build)
            write_json(flashed, {'image': label, 'sha': sha})
        card = os.path.join(work, 'card.img')
        src = a.get('card') or u.get('emu_card')
        card_clean = False                           # a fresh copy of the card config.toml names
        if src and (a.get('fresh_card', not keep) or not os.path.exists(card)):
            shutil.copyfile(src, card)               # a copy: the emulator writes to its card
            card_clean = not a.get('card') or (u.get('emu_card') and os.path.abspath(a['card']) ==
                                               os.path.abspath(u['emu_card']))
        with socket.socket() as probe:               # a free local port for its USB MIDI
            probe.bind(('127.0.0.1', 0))
            tcp = probe.getsockname()[1]
        cmd = [exe] + ([build] if build else []) + [
            '--flash', flash, '--no-audio', '--headless', '--no-midi',
            '--usb-midi-tcp', '127.0.0.1:%d' % tcp, '--after', str(minutes * 60)] + self.emu_usb_args(a['unit']) + \
            self.emu_usb_audio_args(a['unit'], usb_audio, bool(a.get('usb_audio'))) + \
            self.emu_timing_args(a['unit'], timing)
        env = timing_env(timing, os.environ)
        din = None
        if self.emu_has_din(a['unit']):              # and its DIN MIDI, for send/capture ... din
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                din = probe.getsockname()[1]
            cmd += ['--din-midi-tcp', '127.0.0.1:%d' % din]
        if os.path.exists(card):
            cmd[1:1] = ['--card', card]
        log_path = os.path.join(work, 'emulator.log')
        log = open(log_path, 'w', encoding='utf-8')
        if snapshot:                    # resume it if it exists; `save` on stdin writes it
            cmd += ['--snapshot', snapshot, '--stdin-commands']
        if power_off:                   # `quit` on stdin switches it off: the OS saves to the card
            cmd += ['--power-off'] + ([] if snapshot else ['--stdin-commands'])
        if usb_audio and not (snapshot or power_off):   # `usb-audio play SECS` on stdin
            cmd += ['--stdin-commands']
        proc = subprocess.Popen(cmd, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.PIPE if snapshot or power_off or usb_audio else None, env=env, **NOWIN)
        # what ran on this card before: nothing on a fresh copy; the old list on a card kept
        history = list((mine or {}).get('history') or []) if keep and not a.get('fresh_card') else []
        if keep:
            history.append(dict(what='a restart from its flash', taints=False))
        self.emulators[(s.sid, a['unit'])] = dict(proc=proc, session=s.sid, build=label, sha=sha, history=history,
                                                 address='tcp:127.0.0.1:%d' % tcp, flashed=flashed,
                                                 snapshot=snapshot, log=log_path,
                                                 din='tcp:127.0.0.1:%d' % din if din else None,
                                                 cmd=cmd, work=work, power_off=power_off, boots=1,
                                                 usb_audio=bool(usb_audio),
                                                 timing=timing, env=env,
                                                 boot_os=build, card_clean=bool(card_clean and not keep))
        for _ in range(30):                           # until it listens (an older build never does)
            time.sleep(0.2)
            with open(log_path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
            if ('usb midi tcp: listening' in text and (not din or 'din midi tcp: listening' in text)
                    or proc.poll() is not None):
                break
        if proc.poll() is not None or 'usb midi tcp: listening' not in text:
            proc.terminate()
            raise Refused('the emulator did not open its USB MIDI port (needs an analog-emu with '
                          '--usb-midi-tcp): see %s' % log_path)
        why = self.wait_for_stream(proc, log_path, timing)
        if why:
            self.stop_emulator(self.emulators[(s.sid, a['unit'])])
            raise Refused(why)
        return ['ok: %s emulator running headless on %s%s, USB MIDI at tcp:127.0.0.1:%d%s (%s), ends by itself '
                'after %d min' % (a['unit'], label, ' (from its flash)' if keep else '', tcp,
                                  ', DIN MIDI at tcp:127.0.0.1:%d' % din if din else '',
                                  ('its card as left' if keep and not a.get('fresh_card') else 'card copy')
                                  if os.path.exists(card) else 'blank card', minutes)] + (
                ['%s; CPU gate %s' % (timing_label(timing), 'on (run_plan)' if timing['gate'] else 'off')]
                if timing else []) + (
                [] if keep else ['its first boot shows two prompts (missing calibration): answer NO twice, '
                                 'as the plans do']) + replaced

    def emu_in_use(self, s, unit, what):
        """Refused while a run of this session goes on on its `unit` emulator (a plan, flash or steps call
        holding its port): `what` (replace) would cut it short."""
        going = [j for j in self.running() if j.sess is s and j.unit == unit and j.target == 'emulator']
        if going:
            raise Refused('%s: a run of yours goes on on this %s emulator (%s); let it end first' % (
                what, unit, ', '.join('%s %s' % (j.id, j.desc) for j in going)))
        e = self.emulators.get((s.sid, unit)) or {}
        lk = self.port_lock('%s@%s' % (unit, e.get('address')), 'emulator')
        if lk.locked():
            raise Refused('%s: a call of yours is using this %s emulator (%s); try again when it ends' % (
                what, unit, lk.holder or 'a short call'))

    def stop_emulator(self, e):
        if e.get('wsl_tag'):              # stop it inside WSL first, so it cleans up its work folder
            subprocess.run(['wsl', '-e', 'pkill', '-f', 'digiemu_usb.py .* %s( |$)' % e['wsl_tag']],
                           capture_output=True, timeout=20, **NOWIN)
            try:
                e['proc'].wait(20)
            except subprocess.TimeoutExpired:
                pass
        e['proc'].terminate()
        try:
            e['proc'].wait(10)
        except subprocess.TimeoutExpired:
            e['proc'].kill()

    def digiemu_cmd(self, args):
        """digiemu's Python running `args` in the digiemu checkout -> (command, path converter).
        digiemu_python = ['wsl', PY] runs it in WSL, with Windows paths as /mnt/<drive>/..."""
        repo = need(DIGIEMU, 'digiemu', 'the Digitone/Digitakt emulator (digiemu)')
        wsl = DIGIEMU_PY[:1] == ['wsl']
        conv = (lambda p: '/mnt/%s%s' % (p[0].lower(), p[2:].replace('\\', '/'))) if wsl else (lambda p: p)
        args = [conv(x) if isinstance(x, Path) else x for x in args]
        if wsl:
            return ['wsl', '-e', 'bash', '-lc', 'cd %s && %s %s' % (
                shlex.quote(conv(repo)), ' '.join(DIGIEMU_PY[1:]), ' '.join(shlex.quote(x) for x in args))]
        return DIGIEMU_PY + args

    def digiemu_start(self, s, unit, build, minutes, setup_key=None, power_off=False):
        """The Digitone or Digitakt emulator: digiemu boots `build` headless (digiemu_usb.py: set
        up once, then a work folder per session), its USB MIDI link on a TCP port of its own.
        setup_key: resume that setup snapshot if digiemu has it stored; `save` stores one."""
        need(DIGIEMU, 'digiemu', 'the Digitone/Digitakt emulator (digiemu)')
        build = os.path.abspath(build or '')
        if not os.path.isfile(build) or not build.lower().endswith('.syx'):
            raise Refused('build is the OS .syx to boot')
        tag = '%s-%s' % (unit, s.sid[:8])
        work = os.path.join(EMUS, tag)
        os.makedirs(work, exist_ok=True)
        # OS files flashed into it: its reboot boots one. In the evidence folder, not under STATE:
        # the Claude app's LocalAppData is virtualized, so WSL would not see them there
        firmware = os.path.join(s.folder(unit), 'firmware')
        e, text = self.digiemu_launch(build, minutes, tag, work, firmware,
                                      lambda e: self.emulators.__setitem__((s.sid, unit), dict(e, session=s.sid)),
                                      setup_key=setup_key, power_off=power_off)
        e = self.emulators[(s.sid, unit)]
        e['resumed'] = 'resuming setup snapshot' in text
        e.update(power_off=power_off, build_path=build, minutes=minutes)
        fresh = 'already set up' not in text
        return ['ok: %s emulator running headless on %s, USB MIDI at %s%s (%s), ends by '
                'itself after %d min' % (unit, os.path.basename(build), e['address'],
                                         ', DIN MIDI at %s' % e['din'] if e.get('din') else '',
                                         'a setup snapshot' if e['resumed'] else
                                         'first boot of this build' if fresh else 'its settled boot', minutes)]

    def digiemu_has(self, option):
        """Whether this digiemu's tools/usbrun.py takes `option` (--ob-audio-port, --din-port)."""
        try:
            with open(os.path.join(DIGIEMU, 'tools', 'usbrun.py'), encoding='utf-8', errors='replace') as fh:
                return option in fh.read()
        except OSError:
            return False

    def digiemu_has_ob_audio(self):
        """Whether this digiemu's usbrun serves Overbridge audio (--ob-audio-port)."""
        return self.digiemu_has('--ob-audio-port')

    def digiemu_has_power_off(self):
        """Whether this digiemu's usbrun can switch the Digitone off (--power-off)."""
        try:
            with open(os.path.join(DIGIEMU, 'tools', 'usbrun.py'), encoding='utf-8', errors='replace') as fh:
                return "'--power-off'" in fh.read()
        except (OSError, TypeError):
            return False

    def digiemu_os_answers(self, addr):
        """-> whether digiemu's OS answers digirun's info within about 12 s (or there is no digirun)."""
        if not (DIGIHEALTH and os.path.exists(DIGIHEALTH)):
            return True
        script = os.path.join(DIGIHEALTH, 'tools', 'digirun.py')
        for _ in range(12):                      # the OS answers its RPC a moment after the link
            try:
                r = subprocess.run([sys.executable, script, '--port', addr, 'info'],
                                   cwd=os.path.dirname(script), capture_output=True, text=True, timeout=5,
                                   **NOWIN)
                if r.returncode == 0:
                    return True
            except subprocess.TimeoutExpired:   # a first connection through WSL's forwarding can stall
                pass
            time.sleep(1)
        return False

    def digiemu_launch(self, build, minutes, tag, work, firmware, started=None, setup_key=None, require=False,
                       power_off=False):
        """digiemu_usb.py booting `build` (work folder `tag` in WSL), its link on a free port,
        until its OS answers -> (emulator dict, its log text). `firmware` (WSL must see it) gets
        the OS files flashed into it; started(e) runs as soon as the process is up. Its DIN MIDI
        gets a port of its own (e['din']) when this digiemu serves one, fresh or resumed. Refused,
        with the emulator stopped, when it does not come up. setup_key: resume that setup snapshot
        where digiemu has it stored (require: refused when it has not), and take `save` on stdin
        to store it."""
        with socket.socket() as probe:               # a free local port for its USB MIDI link
            probe.bind(('127.0.0.1', 0))
            tcp = probe.getsockname()[1]
        ob = None
        if self.digiemu_has_ob_audio():
            with socket.socket() as probe:           # and one for its Overbridge audio
                probe.bind(('127.0.0.1', 0))
                ob = probe.getsockname()[1]
        din = None
        if self.digiemu_has('--din-port'):
            with socket.socket() as probe:           # and one for its DIN MIDI
                probe.bind(('127.0.0.1', 0))
                din = probe.getsockname()[1]
        shutil.rmtree(firmware, ignore_errors=True)
        os.makedirs(firmware)
        cmd = self.digiemu_cmd([Path(os.path.join(HERE, 'digiemu_usb.py')), Path(DIGIEMU), Path(build),
                                str(tcp), str(minutes), tag, '--firmware-dir', Path(firmware)]
                               + (['--ob-audio-port', str(ob)] if ob else [])
                               + (['--din-port', str(din)] if din else [])
                               + (['--setup-key', setup_key, '--keep', str(DIGI_SNAPSHOT_MAX),
                                   '--days', str(SNAPSHOT_DAYS)] + (['--require-setup'] if require else [])
                                  if setup_key else [])
                               + (['--power-off'] if power_off else []))
        log_path = os.path.join(work, 'emulator.log')
        log = open(log_path, 'w', encoding='utf-8')
        proc = subprocess.Popen(cmd, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.PIPE if setup_key or power_off else None, **NOWIN)
        e = dict(proc=proc, build=os.path.basename(build), sha=sha256(build),
                 address='tcp:127.0.0.1:%d' % tcp, din='tcp:127.0.0.1:%d' % din if din else None,
                 log=log_path, setup_key=setup_key, work=work,
                 wsl_tag=tag if cmd[0] == 'wsl' else None, firmware=firmware, ob_audio=ob)
        if started:
            started(e)
        text, end = '', time.time() + 300            # a build seen for the first time boots first
        while proc.poll() is None and time.time() < end and '[usbrun] USB MIDI link on' not in text:
            time.sleep(0.5)
            with open(log_path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
        if '[usbrun] USB MIDI link on' in text:
            for port in [tcp] + ([din] if din else []):
                for _ in range(20):                  # WSL forwards the port to Windows a moment later
                    try:
                        socket.create_connection(('127.0.0.1', port), timeout=1).close()
                        break
                    except OSError:
                        time.sleep(0.5)
                else:
                    text = ''
        if text:
            self.digiemu_os_answers(e['address'])
        if proc.poll() is not None or '[usbrun] USB MIDI link on' not in text:
            self.stop_emulator(e)
            last = [l for l in text.splitlines() if l.strip()][-1:] or ['no output']
            raise Refused('the digiemu emulator did not start (%s): see %s' % (last[0].strip(), log_path))
        return e, text

    def setup_snapshot(self, s, info, a):
        """-> dict(key, store, live, have) when this emulator run can use a setup snapshot: a
        hardware plan with snapshot-after, booted from `build`, no flash in the plan, not
        recording references. `live` is the emulator's own copy (a stored one copied in to
        resume, or where `save` writes a new one)."""
        digi = UNITS[info['unit']].get('emulator') == 'digiemu'
        if not (info['setup'] and a.get('build') and not info['emulator'] and not info['flash']
                and not a.get('record_refs') and (UNITS[info['unit']].get('emu_exe') or digi)):
            return None
        if not self.emu_has_snapshots(info['unit']):
            return None
        if a.get('_timing'):            # set up under this run's own timing and stream, never resumed
            return None
        key = self.snapshot_key(info, os.path.abspath(a['build']))
        if digi:
            # digiemu keeps the pair (machine, +Drive) in its own home, where WSL sees it: `live`
            # is the key it is stored by, `have` is known once it has started (resumed or not),
            # and `store` here holds only what the snapshot's .json says
            return dict(key=key, store=os.path.join(SNAPS, key + '.digi'), live=key,
                        have=False, digi=True)
        store = os.path.join(SNAPS, key + '.snap')
        work = os.path.join(EMUS, '%s-%s' % (info['unit'], s.sid[:8]))
        os.makedirs(work, exist_ok=True)
        live = os.path.join(work, 'setup.snap')
        if os.path.exists(live):
            os.remove(live)
        have = os.path.isfile(store) and os.path.isfile(store + '.json')
        if have:
            shutil.copyfile(store, live)
            os.utime(store + '.json')                  # last use, for prune_snapshots
        self.prune_snapshots(keep=store)
        return dict(key=key, store=store, live=live, have=have)

    def prune_snapshots(self, keep=None):
        """Setup snapshots go when unused for SNAPSHOT_DAYS, and beyond SNAPSHOT_MAX the least
        recently used go first (about 13 MB each). A snapshot's .json is touched on every use."""
        folder = SNAPS
        if not os.path.isdir(folder):
            return
        snaps = []
        for f in os.listdir(folder):
            p = os.path.join(folder, f)
            if f.endswith(('.snap', '.digi.json')) and p != keep:
                meta = p + '.json'
                snaps.append((os.path.getmtime(meta if os.path.exists(meta) else p), p))
        snaps.sort(reverse=True)                       # most recently used first
        cutoff = time.time() - SNAPSHOT_DAYS * 86400
        room = SNAPSHOT_MAX - (1 if keep else 0)
        for n, (used, p) in enumerate(snaps):
            if used < cutoff or n >= room:
                for q in ((p,) if p.endswith('.json') else (p, p + '.json')):
                    try:
                        os.remove(q)
                    except OSError:
                        pass

    def prune_emu_copies(self):
        """Emulator working copies (EMU_COPIES) last written over EMU_COPY_DAYS ago go: from the
        work folders of batch and gate folders in each unit's evidence folder (mostly runs that
        did not pass, which keep theirs for a look at the emulator's state); logs, screenshots and
        recordings there stay. Session emulator folders (EMUS) no running emulator uses go whole
        when their session's client has exited, or when last written over EMU_COPY_DAYS ago; of
        those whose session has not been seen since the daemon started (a restart), the newest
        emulator_keep stay. A live session's idle folder keeps all but copies over EMU_COPY_DAYS.
        -> bytes freed. One sweep at a time; another call meanwhile returns 0 at once."""
        if not self.prune_guard.acquire(blocking=False):
            return 0
        try:
            freed, age = 0, EMU_COPY_DAYS * 86400
            for name, u in UNITS.items():
                ev = u.get('evidence')
                if not ev or not os.path.isdir(ev):
                    continue
                for sess in os.listdir(ev):
                    sdir = os.path.join(ev, sess)
                    if not sess.startswith('mcp-') or not os.path.isdir(sdir):
                        continue
                    for b in os.listdir(sdir):
                        bdir = os.path.join(sdir, b)
                        if not b.startswith(('gate-', 'batch-')) or not os.path.isdir(bdir):
                            continue
                        for w in os.listdir(bdir):
                            if os.path.isdir(os.path.join(bdir, w)):
                                freed += drop_emu_copies(os.path.join(bdir, w), age)
            emus = EMUS
            busy = {'%s-%s' % (unit, sid[:8]) for (sid, unit), e in list(self.emulators.items())
                    if e.get('proc') is not None and e['proc'].poll() is None}
            known = {sid[:8]: elklock.pid_alive(sess.pid) for sid, sess in list(self.sessions.items()) if sess.pid}
            unknown = []
            for w in (os.listdir(emus) if os.path.isdir(emus) else []):
                p = os.path.join(emus, w)
                if w in busy or not os.path.isdir(p):
                    continue
                newest = folder_bytes_newest(p)[1]
                alive = known.get(w.rsplit('-', 1)[-1])
                if newest < time.time() - age or alive is False:
                    freed += drop_emu_folder(p)
                elif alive:
                    freed += drop_emu_copies(p, age)
                else:
                    unknown.append((newest, p))
            for _, p in sorted(unknown, reverse=True)[CFG['emulator_keep']:]:
                freed += drop_emu_folder(p)
            if freed:
                self.log_line({'session': 'daemon', 'daemon': 'removed emulator copies and folders: %.1f GB'
                               % (freed / 1e9)})
            return freed
        except OSError:
            return 0
        finally:
            self.prune_guard.release()

    def prune_emu_copies_soon(self):
        """prune_emu_copies in a thread of its own: a sweep over the evidence folders takes a while."""
        threading.Thread(target=self.prune_emu_copies, daemon=True).start()

    def prune_emu_copies_every(self, secs=EMU_SWEEP_SECS):
        """prune_emu_copies every `secs`, from a thread of its own."""
        def loop():
            while True:
                time.sleep(secs)
                self.prune_emu_copies()
        threading.Thread(target=loop, daemon=True).start()

    def emu_help(self, unit):
        """This unit's analog-emu --help text ('' without one), read once per binary."""
        exe = os.path.join(ANALOG_EMU or '', UNITS[unit].get('emu_exe') or '')
        if not os.path.isfile(exe):
            return ''
        stamp = (exe, os.path.getmtime(exe))
        if stamp not in self.emu_help_text:
            try:
                r = subprocess.run([exe, '--help'], capture_output=True, text=True, timeout=20, **NOWIN)
                self.emu_help_text[stamp] = r.stdout + r.stderr
            except (OSError, subprocess.TimeoutExpired):
                self.emu_help_text[stamp] = ''
        return self.emu_help_text[stamp]

    def emu_has_snapshots(self, unit):
        """Whether this analog-emu build takes --stdin-commands (headless snapshot saves), or for
        the Digitone and Digitakt, whether digiemu's usbrun.py does (its `save`)."""
        if UNITS[unit].get('emulator') == 'digiemu':
            try:
                with open(os.path.join(DIGIEMU or '', 'tools', 'usbrun.py'), encoding='utf-8',
                          errors='replace') as fh:
                    return '--stdin-commands' in fh.read()
            except OSError:
                return False
        return '--stdin-commands' in self.emu_help(unit)

    def emu_has_power_off(self, unit):
        """Whether this analog-emu build has --power-off. Its --help does not list it, so this
        looks in the binary for a line only its power-off prints."""
        exe = os.path.join(ANALOG_EMU or '', UNITS[unit].get('emu_exe') or '')
        if not os.path.isfile(exe):
            return False
        stamp = ('power-off', exe, os.path.getmtime(exe))
        if stamp not in self.emu_help_text:
            try:
                with open(exe, 'rb') as fh:
                    self.emu_help_text[stamp] = POWER_OFF_BUILD_MARK in fh.read()
            except OSError:
                self.emu_help_text[stamp] = False
        return self.emu_help_text[stamp]

    def wait_for_stream(self, proc, log_path, timing, seen=0):
        """With the stream on: wait until analog-emu has switched USB CONFIG to OVERBRIDGE (its log
        line after `seen` characters) and the host has enumerated again, so that nothing elkbench
        sends meets the host's 0.2 s away (with --usb-midi-real the replies go through it). -> None,
        or why not (the emulator ended, or the OS's USB layout was not OS 1.74's)."""
        if not (timing and timing['stream']):
            return None
        slow = 3 if timing['mode'] == 'exact' else 1
        deadline = time.time() + (timing['stream_at'] + STREAM_WAIT) * slow + 30
        while time.time() < deadline:
            with open(log_path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()[seen:]
            if STREAM_MARK in text:
                time.sleep(2)                 # the host's 0.2 s away and its enumeration, with room
                return None
            if 'usb overbridge: not OS 1.74' in text or 'usb overbridge: only on the Rytm' in text:
                return 'the Overbridge stream did not start: %s (%s)' % (
                    [l for l in text.splitlines() if l.startswith('usb overbridge:')][-1], log_path)
            if proc.poll() is not None:
                return 'the emulator ended before the Overbridge stream started (%s)' % log_path
            time.sleep(0.5)
        return 'no Overbridge stream within %d s (%s)' % ((timing['stream_at'] + STREAM_WAIT) * slow + 30, log_path)

    def emu_timing_args(self, unit, timing):
        """analog-emu arguments for `timing` (emu_timing), refused when this analog-emu cannot run
        it: unit/exact need a build with DTEMU_TIMING, the stream one with --usb-overbridge."""
        if not timing:
            return []
        exe = os.path.join(ANALOG_EMU or '', UNITS[unit].get('emu_exe') or '')
        if timing['mode'] != 'off':
            stamp = ('timing', exe, os.path.getmtime(exe) if os.path.isfile(exe) else None)
            if stamp not in self.emu_help_text:
                try:
                    with open(exe, 'rb') as fh:
                        self.emu_help_text[stamp] = TIMING_BUILD_MARK in fh.read()
                except OSError:
                    self.emu_help_text[stamp] = False
            if not self.emu_help_text[stamp]:
                raise Refused('timing %s needs an analog-emu with unit timing (DTEMU_TIMING); %s has none'
                              % (timing['mode'], exe))
        if timing['stream'] and '--usb-overbridge' not in self.emu_help(unit):
            raise Refused('the Overbridge stream needs an analog-emu with --usb-overbridge (branch ob-stream-flag); '
                          '%s has none: build one, or stream = no' % exe)
        return timing_args(timing)

    def emu_usb_args(self, unit):
        """['--usb-midi-real'] when config.toml sets units.<unit>.emu_usb_midi_real (Rytm, A4):
        analog-emu runs the firmware's own USB MIDI sender, read by its simulated USB host, so a
        mod that checks the sender's state before sending (core-ar2's core_midi_try_send, the
        sidecar-check record reads) is answered over the USB MIDI TCP port. Without it analog-emu
        takes the sender's calls and such a mod sends nothing. Refused when this analog-emu lacks it."""
        args = self.emu_cv_args(unit)
        if not UNITS[unit].get('emu_usb_midi_real'):
            return args
        if '--usb-midi-real' not in self.emu_help(unit):
            raise Refused('units.%s.emu_usb_midi_real is set, but this analog-emu (%s) has no --usb-midi-real: '
                          'build one that has it, or leave the key out' % (unit, ANALOG_EMU))
        return ['--usb-midi-real'] + args

    def emu_cv_args(self, unit):
        """['--cv-in', SPEC] when config.toml sets units.<unit>.emu_cv_in (A4): what the emulator's
        CONTROL IN 1/2 see, e.g. "1=A" for a cable from CV OUT A into CONTROL IN 1 (the bench patch a
        CONTROL IN plan asks for), "2=2500" for a steady 2.5 V. An input whose CONTROL INPUT mode is OFF
        (the default) ignores it. Refused when this analog-emu lacks --cv-in."""
        spec = UNITS[unit].get('emu_cv_in')
        if not spec:
            return []
        if '--cv-in' not in self.emu_help(unit):
            raise Refused('units.%s.emu_cv_in is set, but this analog-emu (%s) has no --cv-in: '
                          'build one that has it, or leave the key out' % (unit, ANALOG_EMU))
        return ['--cv-in', str(spec)]

    def emu_has_din(self, unit):
        """Whether this unit's emulator serves its DIN MIDI over TCP: analog-emu's --din-midi-tcp,
        digiemu's usbrun.py --din-port."""
        if UNITS[unit].get('emulator') == 'digiemu':
            return self.digiemu_has('--din-port')
        return '--din-midi-tcp' in self.emu_help(unit)

    def din_args(self, s, unit, tgt, lines):
        """['--din', PORT] for analogrun or digirun when `lines` use the unit's DIN MIDI
        (send/capture ... din), else []: on hardware the interface where the unit answered a
        (send/capture ... din), else []: on hardware the candidate interfaces (din_candidates), of
        which analogrun's probe picks the one where the unit answers at the first din step; in the
        emulator, this session's emulator's DIN MIDI over TCP (probed the same way)."""
        if not din_steps(lines):
            return []
        if din_refusal(unit):
            raise Refused(din_refusal(unit))
        if tgt == 'hardware':
            devs = self.din_candidates(s, unit)
            result = os.path.join(s.folder(unit), 'din-probe-%s.json' % secrets.token_hex(3))
            s.din_pending.append({'unit': unit, 'devs': devs, 'result': result})
            return ['--din', ';'.join(elklock.DIN[d] for d in devs), '--din-probe', result]
        e = self.emulators.get((s.sid, unit)) or {}
        if e.get('din'):
            return ['--din', e['din']] + self.emu_din_probe(s, unit)
        raise Refused(self.no_emu_din(unit) if not self.emu_has_din(unit) else
                      'this session\'s %s emulator started without its DIN MIDI port: start it again '
                      '(emulator stop, then start or give build)' % unit)

    # -- DIN interfaces: config lists interfaces, a probe finds which unit each reaches --

    def din_probes(self):
        return read_json(self.din_probes_path, {})

    def din_last(self, unit):
        """The last probe in which `unit` answered on an interface -> (device, record) or (None, None)."""
        found = [(d, r) for d, r in self.din_probes().items() if r.get('unit') == unit and d in elklock.DIN]
        return max(found, key=lambda dr: dr[1].get('time', 0)) if found else (None, None)

    def din_go_line(self, unit):
        """The go request's DIN line for a plan with din steps: what the last probe found. The go
        is asked before any claim, so nothing is sent then; the run probes at its first din step."""
        if not elklock.DIN:
            return ('DIN: no interface in config ([din.NAME] port = ...): the din steps will be refused')
        dev, rec = self.din_last(unit)
        again = ('; at its first din step the run sends a working-kit dump request to each candidate '
                 'interface and uses the one where the %s answers (only the reply\'s device byte is kept), '
                 'else the step fails with nothing sent over DIN' % unit)
        if not dev:
            return 'DIN: no probe has found the %s on %s yet%s' % (
                unit, ', '.join('%s (%s)' % (d, p) for d, p in sorted(elklock.DIN.items())), again)
        return 'DIN: probe answered %s on %s (%s) at %s%s' % (
            unit, dev, elklock.DIN[dev], time.strftime('%H:%M', time.localtime(rec['time'])), again)

    def din_claim(self, s, dev, unit):
        """This session's claim on interface `dev` -> True, or why not (another holder) as a str."""
        h = elklock.holder(dev)
        if elklock.mine(h, session=s.sid):
            return True
        if h:
            return 'held: ' + elklock.describe(dev, h)
        r = subprocess.run([sys.executable, ELKLOCK, 'claim', dev, '--for', 'DIN steps for the %s (%s)'
                            % (unit, s.purpose.get(unit) or 'elkbench run')],
                           env=s.env(), capture_output=True, text=True, timeout=60, **NOWIN)
        if r.returncode:
            return 'busy: ' + ' | '.join(l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip())[:200]
        s.din_claims[dev] = unit
        return True

    def din_release(self, s, devs):
        for dev in devs:
            s.din_claims.pop(dev, None)
            if elklock.mine(elklock.holder(dev), session=s.sid):
                subprocess.run([sys.executable, ELKLOCK, 'release', dev, '--no-snapshot', '--note',
                                'DIN interface, nothing left on it'], env=s.env(), capture_output=True,
                               text=True, timeout=60, **NOWIN)

    def din_candidates(self, s, unit):
        """The DIN interfaces a hardware run of `unit` may use -> [device]: each configured one
        that is connected and that this session holds or could claim now (claimed here; the one
        the unit answered on last first). Which one reaches the unit, analogrun's probe finds at
        the first din step (din_settle reads it). Refused when there is none."""
        if not elklock.DIN:
            raise Refused('these steps use DIN MIDI, and no DIN interface is in config: [din.NAME] with '
                          'port = the MIDI interface\'s name, in %s' % CONFIG)
        need_dinprobe()
        if UNITS[unit].get('runner') != True:
            raise Refused('DIN steps on the %s on hardware need a runner that probes the interfaces at the first '
                          'din step (analogrun has it; digirun does not yet)' % unit)
        self.check_hardware(s, [unit], restore=True)
        try:
            ports = elklock.midi_inputs()
        except OSError:
            ports = None
        last, _ = self.din_last(unit)
        out, notes = [], []
        for dev in sorted(elklock.DIN, key=lambda d: (d != last, d)):
            port = elklock.DIN[dev]
            if ports is not None and not any(port.split(',')[0].strip().lower() in p.lower() for p in ports):
                notes.append('%s (%s): not connected' % (dev, port))
                continue
            ok = self.din_claim(s, dev, unit)
            if ok is not True:
                notes.append('%s: %s' % (dev, ok))
                continue
            out.append(dev)
        if not out:
            raise Refused('these steps use DIN MIDI, and no DIN interface can be used now: %s'
                          % '; '.join(notes or ['none configured']))
        return out

    def din_settle(self, s, unit):
        """After a hardware run with din steps: what each probe found (analogrun's --din-probe
        files) goes to din-probes.json and the run folder; the interface the unit answered on keeps
        its claim (until the unit's release), the other candidates' claims are given back."""
        pend = [p for p in s.din_pending if p['unit'] == unit]
        s.din_pending = [p for p in s.din_pending if p['unit'] != unit]
        if not pend:
            return
        keep = {d for d, u in s.din_claims.items() if u == unit and d in s.din_kept}   # found by earlier runs
        cands = set()
        for p in pend:
            cands |= set(p['devs'])
            r = read_json(p['result'], None)
            if not r:
                continue                       # the run never reached a din step
            by_port = {v: d for d, v in elklock.DIN.items()}
            chosen = by_port.get(r.get('port'))
            with self.lock:
                probes = self.din_probes()
                for d in p['devs']:
                    if d == chosen:
                        probes[d] = {'unit': unit, 'time': r.get('time'), 'port': elklock.DIN[d], 'session': s.sid[:8]}
                    elif any(t.startswith(elklock.DIN[d] + ':') for t in r.get('tried') or []):
                        probes[d] = {'unit': None, 'time': r.get('time'), 'port': elklock.DIN[d], 'session': s.sid[:8],
                                     'error': 'no answer as the %s' % unit}
                write_json(self.din_probes_path, probes)
            if chosen:
                keep.add(chosen)
            with open(os.path.join(s.folder(unit), 'din-probe.log'), 'a', encoding='utf-8') as fh:
                fh.write('%s DIN: %s; tried: %s\n' % (
                    stamp(r.get('time')), 'probe answered %s on %s (%s)' % (unit, chosen, r['port'])
                    if chosen else 'no interface answered as the %s' % unit, '; '.join(r.get('tried') or []) or '-'))
        s.din_kept |= keep
        self.din_release(s, sorted(d for d in cands if d not in keep and s.din_claims.get(d) == unit))

    def lock_devs(self, unit, din):
        """`elklock run` devices for a hardware command: the unit, and the DIN interfaces its
        --din names, so no claim can lapse while it runs."""
        names = din[1].split(';') if din else []
        return [unit] + [d for d, p in sorted(elklock.DIN.items()) if p in names]

    def emu_din_probe(self, s, unit, folder=None):
        """In the emulator, analogrun probes its one DIN port as on the unit (so the gate runs the
        probe too); the result stays in the run's folder. digirun has no probe."""
        if UNITS[unit].get('runner') != True:
            return []
        need_dinprobe()
        return ['--din-probe', os.path.join(folder or s.folder(unit), 'din-probe-emu-%s.json' % secrets.token_hex(3))]

    def no_emu_din(self, unit):
        if UNITS[unit].get('emulator') == 'digiemu':
            return ('these steps use DIN MIDI, and this digiemu\'s tools/usbrun.py has no --din-port: DIN '
                    'steps need a digiemu that serves its DIN MIDI over TCP (tools.digiemu)')
        return ('these steps use DIN MIDI, and this analog-emu %s has no --din-midi-tcp: DIN steps need '
                'an analog-emu that serves its DIN MIDI over TCP (tools.analog_emu)' % UNITS[unit]['emu_exe'])

    def saved_projects(self, addr, folder):
        """{slot: (name, sha256)} of every saved project on the emulator at `addr`, read with
        analogrun data ls / get (read only; on the Digitone and Digitakt too, as data writes)."""
        run = lambda *a: subprocess.run([sys.executable, RUNNER, '--port', addr, 'data'] + list(a),
                                        cwd=ANALOGHEALTH, capture_output=True, text=True, encoding='utf-8',
                                        errors='replace', timeout=120, **NOWIN)
        r = run('ls', '/projects')
        if r.returncode:
            raise RuntimeError('data ls /projects: %s' % (r.stdout + r.stderr).strip()[-200:])
        os.makedirs(folder, exist_ok=True)
        out = {}
        for m in re.finditer(r'^(.*?)\s+id\s+(\d+)\s+\d+ B(.*)$', r.stdout, re.M):
            if 'no valid data' in m.group(3):
                continue
            n, f = int(m.group(2)), os.path.join(folder, 'project-%d.bin' % int(m.group(2)))
            g = run('get', '/projects/%d' % n, f)
            if g.returncode:
                raise RuntimeError('data get /projects/%d: %s' % (n, (g.stdout + g.stderr).strip()[-200:]))
            out[n] = (m.group(1).strip(), sha256(f))
        return out

    def guard_projects(self, info, addr, cmd, folder):
        """`cmd` (one command or stages) between a read of the emulator's saved projects and a
        second read: a project outside the slots the plan saves into that was added, removed,
        renamed or changed fails the run (a write the plan did not ask for, such as one into
        the project that was active). `addr` may be a function giving it (a power cycle moves
        the emulator to new ports)."""
        where = addr if callable(addr) else (lambda: addr)
        stages = list(cmd) if cmd and (isinstance(cmd[0], (list, tuple)) or callable(cmd[0])) else [cmd]
        seen = {}
        allowed = plan_slots(info)

        def before(rc, out):
            try:
                seen['before'] = self.saved_projects(where(), os.path.join(folder, 'before'))
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                return 1, 'fail: could not read the saved projects before the run: %s\n' % e
            return 0, ''

        def after(rc, out):
            try:
                now = self.saved_projects(where(), os.path.join(folder, 'after'))
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                return 1, 'fail: could not read the saved projects after the run: %s\n' % e
            bad = project_changes(seen['before'], now, allowed)
            if bad:
                return 1, ''.join('fail: write outside the plan\'s slots: %s (copies in %s)\n' % (b, folder)
                                  for b in bad)
            return 0, 'saved projects outside slot(s) %s unchanged (%d checked)\n' % (
                ', '.join(map(str, sorted(allowed))) or '-', len(set(now) - allowed))
        before.__name__ = 'read the saved projects'
        after.__name__ = 'check no other saved project changed'
        return [before] + stages + [after]

    def repeat_offenders(self, job, info, marks, build):
        """Keep what this run recovered from, by build; -> a finding for each that another run of the
        same build needed too: twice is the build's (or the plan's), not chance."""
        if not marks or not build:
            return []
        path, out = os.path.join(STATE, 'recoveries.json'), []
        with self.lock:
            seen = read_json(path, {})
            for m in marks:
                runs = seen.setdefault('%s %s %s %s' % (info['unit'], build, info['name'], m), [])
                if runs:
                    out.append('FINDING about this build (sha256 %s): this plan needed the same recovery, %s, in %s too: '
                               'report it as a fault to look into, not as a recovered run'
                               % (build[:12], m, ', '.join(r['run'] for r in runs[-3:])))
                runs.append({'run': job.id, 'time': stamp()})
            write_json(path, seen)
        return out

    # -- a stopped plan handed to its session (handover.py; the runner's side is runpause.py) --

    def recover_runs(self):
        return os.path.join(STATE, 'recover-runs.json')

    def section_lines(self, info, ep, handed_over):
        """plansections.go_lines, with the emulator run that sent each recover section."""
        runs = read_json(self.recover_runs(), {}) if plansections.of(info['steps'], 'recover') else {}

        def ran(name):
            e = runs.get('%s|%s' % (info['key'], name))
            return e and '%s, %s%s' % (e['run'], stamp(e['time']), '' if not ep or e.get('os') == ep.get('os')
                                       else ' (on another build than the plan\'s pass)')
        on = lambda e: '' if not ep or e.get('os') == ep.get('os') else ', on another build than the plan\'s pass'
        e = read_json(self.cleanup_runs(), {}).get(info['key']) if plansections.of(info['steps'], 'always') else None
        return plansections.go_lines(info['steps'], handed_over, ran, e and '[%s] failed on purpose, %s, %s%s' % (
            e['section'], e['run'], stamp(e['time']), on(e)))

    def cleanup_runs(self):
        return os.path.join(STATE, 'cleanup-runs.json')

    def fail_on_purpose(self, info, name, a):
        """The section, as the runner of its last part knows it, that an emulator run fails on purpose to show
        the cleanup after a failure."""
        if self.target(a.get('target')) != 'emulator':
            raise Refused('fail_on_purpose is for emulator runs: a unit run never fails on purpose')
        for k in ('start', 'handover', 'record_refs'):
            if a.get(k):
                raise Refused('fail_on_purpose shows the cleanup after a failure: not together with %s' % k)
        if not plansections.of(info['steps'], 'always'):
            raise Refused('%s has no always section: there is no cleanup to show' % info['name'])
        if not getattr(sys.modules.get('testplan'), 'FAIL_ON_PURPOSE', None):
            raise Refused('this analoghealth cannot fail a section on purpose: it would run the plan as usual')
        at = next((i for i, (n, _) in enumerate(info['steps']) if n == name), None)
        if at is None or plansections.kind(name) or plancheck.on_fail(name) or name.endswith('(hardware)'):
            raise Refused('fail_on_purpose names one of the plan\'s own sections that run in the emulator: %s' % ', '.join(
                '[%s]' % n for n, _ in plansections.before_cleanup(info['steps'])
                if not plansections.kind(n) and not plancheck.on_fail(n) and not n.endswith('(hardware)')))
        if at < (info['setup'] or 0):
            raise Refused('[%s] is in the setup kept as a snapshot: no cleanup runs after a failure there' % name)
        lines = [l for l in info['steps'][at][1] if l.split('#')[0].strip()]
        if lines and is_stage_step(lines[-1]):
            raise Refused('[%s] ends with a step elkbench runs itself (%s): name a section that ends with a step of the '
                          'runner, such as a screen check' % (name, lines[-1].strip()))
        return stage_parts([info['steps'][at]])[-1][-1][0]

    def note_cleanup(self, job, info, summs, halfway, booted):
        """What a run that failed on purpose showed: kept for the go when clean; a cleanup that was not takes back
        what an earlier run showed. -> the line of its result."""
        clean, why = plansections.shown_clean(info['steps'], summs, halfway)
        with self.lock:
            runs = read_json(self.cleanup_runs(), {})
            if clean:
                runs[info['key']] = {'run': job.id, 'time': time.time(), 'section': job.fail_section, 'os': booted}
            elif clean is False:
                runs.pop(info['key'], None)
            write_json(self.cleanup_runs(), runs)
        return 'failed on purpose at [%s], so no emulator pass; cleanup after a failure: %s' % (
            job.fail_section, 'shown, and the go says so' if clean else 'NOT SHOWN: ' + why)

    def note_recover(self, job, name):
        """A recover section whose every step went through in an emulator handover: the go says so."""
        with self.lock:
            runs = read_json(self.recover_runs(), {})
            runs['%s|%s' % (job.plan_info['key'], name)] = {
                'run': job.id, 'time': time.time(),
                'os': (self.emulators.get((job.sess.sid, job.unit)) or {}).get('sha')}
            write_json(self.recover_runs(), runs)

    @staticmethod
    def recover_section(job, name):
        """-> (the section's full name, its lines) for the name a session gives, with or without `recover`."""
        have = plansections.of(job.plan_info['steps'], 'recover')
        for n, ls in have:
            if name.strip().strip('[]').lower() in (n.lower(), n.split(None, 1)[1].lower()):
                return n, ls
        raise Refused('this plan has no recover section %r (it has: %s)' % (
            name, ', '.join('[%s]' % n for n, _ in have) or 'none'))

    def t_handover(self, s, a):
        """Look, fix and go on, while a plan of this session is paused at an unexpected state."""
        job = self.jobs.get(a.get('run_id'))
        if not job or job.sess is not s:
            raise Refused('no run %s of this session: only the session that started a run may take its handover'
                          % a.get('run_id'))
        action, text, named = a.get('action'), a.get('steps') or '', a.get('recover') or ''
        if [bool(action), bool(text.strip()), bool(named.strip())].count(True) != 1:
            raise Refused('give steps (a few), or recover (a recover section of the plan), or an action (retry, skip, '
                          'end) with the cause')
        if not job.hand.acquire(blocking=False):
            raise Refused('another handover call of %s is still going' % job.id)
        try:
            rec = job.paused()
            if not rec:
                raise Refused('%s is not paused for a handover (%s); its time may have run out: status' % (
                    job.id, job.state))
            if rec.get('resuming') or os.path.exists(job.handover_file + '.answer'):
                raise Refused('%s is going on already, and its runner has the port: status says how it went' % job.id)
            if job.target == 'hardware':
                self.check_hardware(s, [job.unit], restore=True)
            if action:
                return self.handover_go_on(job, rec, action, (a.get('cause') or '').strip())
            if named:
                name, lines = self.recover_section(job, named)
                return self.handover_steps(job, rec, plansections.parts(lines), name)
            return self.handover_steps(job, rec, [p.strip() for l in text.splitlines() for p in l.split(';')
                                                  if p.strip() and not p.strip().startswith('#')])
        finally:
            job.hand.release()

    def handover_go_on(self, job, rec, action, cause):
        if not cause:
            raise Refused('say the cause: the result carries it')
        aid = secrets.token_hex(4)
        write_json(job.handover_file + '.answer', {'id': aid, 'action': action, 'cause': cause})
        end = time.time() + 90                # it opens the port and waits for the next section's screen
        while time.time() < end:
            now = read_json(job.handover_file, None)
            if job.state != 'running' or not now or now['n'] != rec['n']:
                return ['ok: %s: %s; status waits for its end or its next stop' % (
                    job.id, {'retry': 'going on from [%s]' % rec.get('retry_from'), 'end': 'ending the run',
                             'skip': 'going on with [%s]; [%s] stays FAIL' % (rec.get('next') or 'the end', rec['section'])
                             }[action])]
            if now.get('refused_id') == aid:
                return ['refused: the run did not go on and still waits: %s' % now['refused'],
                        '%d s left in this handover' % max(0, now['until'] - time.time())]
            time.sleep(0.2)
        return ['running: %s took no notice yet; status says where it is' % job.id]

    def handover_steps(self, job, rec, parts, name=None):
        """Send `parts` by hand. name: the recover section they are. A recover section's lines never count as
        the plan's own: it may save, or press GLOBAL, only as the plan itself does."""
        info = job.plan_info
        try:
            proof = handover.check_steps(parts, [l for _, ls in plansections.flow(info['steps']) for l in ls], read_step,
                                         job.reads_only or rec.get('reads_only'))
        except handover.Refused as e:
            raise Refused(str(e))
        s, unit, tgt = job.sess, job.unit, job.target
        folder = os.path.join(rec['run_dir'], 'handover-%d' % rec['n'])
        os.makedirs(folder, exist_ok=True)
        where = UNITS[unit]['port'] if tgt == 'hardware' else self.emu_port(s, unit)
        log = os.path.join(folder, 'steps.log')

        def run(*cmd):
            """-> (ok, what it said, its last line). It ends before the handover does."""
            left = rec['until'] - time.time() - 3
            if left < 5:
                raise Refused('no time left in this handover: the run ends now')
            at = os.path.getsize(log) if os.path.exists(log) else 0
            full = [sys.executable, RUNNER, '--port', where, '--quiet', '--log', log] + list(cmd)
            if tgt == 'hardware':
                full = [sys.executable, ELKLOCK, 'run', unit, '--'] + full
            r = run_tree(full, min(left, 150), cwd=ANALOGHEALTH, env=s.env())
            said = read_from(log, at)
            last = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
            return r.returncode == 0, said + '\n' + r.stdout, last[-1] if last else 'exit %d' % r.returncode

        if proof:
            ok, said, last = run('active')
            if not (ok and handover.test_project(said)):
                raise Refused('reads only: no proof that a test project is active (the write policy has to call the '
                              'stored kit 1 of the active project a test project; read now: %s)' % (
                                  next((l.strip() for l in said.splitlines() if 'active project:' in l), last)))
        sent = read_json(job.handover_file + '.steps', [])
        first, out, fail = len(sent), [], None
        sent += [dict({'step': p, 'ok': None}, **({'recover': name} if name else {})) for p in parts]          # None: not known to have run
        write_json(job.handover_file + '.steps', sent)
        if proof and tgt == 'emulator':           # state from outside any gated plan: no later pass on it counts
            self.note_emu(s, unit, 'steps by hand in a handover of %s' % info.get('name'), True)
        groups = []
        for i, p in enumerate(parts):
            kind = read_step(modsteps.words(p) if modsteps.is_mods_step(p) else shlex.split(p, comments=True))
            if kind in (None, 'version') and groups and groups[-1][0] == 'steps':
                groups[-1][1].append(i)
            else:
                groups.append(('steps' if kind in (None, 'version') else kind, [i]))
        for kind, idx in groups:
            if kind == 'steps':
                ok, said, last = run('do', '; '.join('ping' if parts[i].lower() == 'version' else parts[i] for i in idx),
                                     '--out', folder)
                nums = [int(n) for n in re.findall(r'^ *(\d+)  \S', said, re.M)]
                reached = idx[min(nums[-1], len(idx)) - 1] if nums else idx[0]
                out += [l for l in said.splitlines() if re.match(r'  \D', l)][-8:]
            elif kind == 'data':
                ok, said, last = run('data', 'ls', shlex.split(parts[idx[0]])[2])
                reached = idx[0]
                out += ['  ' + l for l in said.splitlines() if l.strip()][:40]
            else:
                rc, said = self.mods_stage(s, unit, tgt, parts[idx[0]], folder)(0, '')
                ok, last, reached = not rc, said.strip()[-300:], idx[0]
                out += ['  ' + l for l in said.splitlines() if l.strip()][:40]
            for i in idx:
                sent[first + i]['ok'] = True if ok or i < reached else False if i == reached else None
            if not ok:
                fail = last
                break
        # what did not run was not sent
        sent = [x for k, x in enumerate(sent) if k < first or x['ok'] is not None]
        write_json(job.handover_file + '.steps', sent)
        ended = None
        if fail and proof:
            typed, _ = failure_of(said, error=fail[len('failed: '):] if fail.startswith('failed: ') else fail)
            missed = parts[reached].split()[0].lower() in handover.KEYS    # also one that got no answer at all
            if missed or str(typed.get('type', '')).startswith('key'):     # a missed key: the CPU first
                _, st, _ = run('do', 'stats; wait 2; stats', '--out', folder)
                cpu = handover.cpu_of(st)
                if cpu is None:
                    job.reads_only = 'a key was missed and this build gives no stats, so the CPU is not known'
                    out.append('reads only from now on: ' + job.reads_only)
                elif cpu >= handover.CPU_END:
                    ended = 'CPU %.1f %% after a missed key' % cpu
                    self.handover_go_on(job, rec, 'end', ended)
                else:
                    out.append('  CPU %.1f %% after the missed key' % cpu)
        if name and tgt == 'emulator' and not fail:
            self.note_recover(job, name)
        if ended:
            return ['fail: %s (%g %% or more ends the run): the run ends' % (ended, handover.CPU_END)] + out
        shot = 'after-%d.png' % (len(sent) if len(sent) > first else first + 1)
        seen, _, last = run('do', 'shot ' + shot, '--out', folder)
        return ['fail: %s' % fail if fail else 'ok: %d step(s) sent%s' % (
            len(parts), ' from [%s]' % name if name else '')] + out + [
            'screenshot: %s' % (os.path.join(folder, shot) if seen else 'none: ' + last),
            '%d s left in this handover' % max(0, rec['until'] - time.time())]

    def snapshot_stages(self, s, info, snap, addr, started, din=(), job=None):
        """The runner stages of a snapshot run. Resuming: the steps after setup only. Fresh: the
        setup steps; when they pass, the emulator saves the snapshot (kept for later runs with
        the run that proved it); then the rest on the same emulator. A setup failure ends the
        run with the setup's own report, and no snapshot is kept."""
        cut = info['setup']
        run = lambda plan: [sys.executable, RUNNER, '--port', addr] + list(din) + ['--quiet', 'run', plan]
        # the rest in parts, elkbench's own step between each two (a power cycle, a replug, a mods
        # step): the runner knows none of them, so a rest run as one part fails at the first
        if info['stages']:
            rest = self.plan_stages(s, info, job, 'emulator', info['steps'][cut:], tag=' after setup')
        else:
            rest = [run(self.twin(info, False, s.sid, sections=info['steps'][cut:], tag=' after setup'))]
        if snap['have']:
            meta = read_json(snap['store'] + '.json', {})
            started.append('resumed a setup snapshot: %s passed in %s' % (
                info['steps'][cut - 1][0], meta.get('run_dir')))
            return rest
        setup = run(self.twin(info, False, s.sid, sections=info['steps'][:cut], tag=' setup'))
        e = self.emulators[(s.sid, info['unit'])]

        def setup_then_save(rc, out):
            env = dict(job.env() if job else s.env(), **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
            p = subprocess.run(setup, cwd=ANALOGHEALTH, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace', **NOWIN)
            if p.returncode:
                return p.returncode, p.stdout
            m = re.search(r': PASS \(.* - (.+)$', p.stdout, re.M)
            if not save_snapshot_now(e, snap):
                return 1, p.stdout + 'fail: the emulator did not save the setup snapshot (%s)\n' % e['log']
            os.makedirs(os.path.dirname(snap['store']), exist_ok=True)
            if not snap.get('digi'):
                shutil.copyfile(snap['live'], snap['store'] + '.tmp')
                os.replace(snap['store'] + '.tmp', snap['store'])
            write_json(snap['store'] + '.json', {'plan': info['path'], 'setup_until': info['steps'][cut - 1][0],
                                                 'run_dir': m.group(1).strip() if m else None,
                                                 'time': time.time()})
            return 0, ''
        setup_then_save.__name__ = 'setup, then save its snapshot'
        started.append('setup runs first; a pass is kept as a snapshot for later runs')
        return [setup_then_save] + rest

    def plan_stages(self, s, info, job, tgt, steps, record_refs=False, tag=''):
        """The stages that run `steps` (a plan's sections) in parts, a power cycle between
        each two: each part is a twin of its sections run on its own; in the emulator, the
        power cycle switches the emulator off with its power-off save and boots it on its card (each part
        then runs on the emulator's ports of that moment); on the unit, the run waits until the
        person has power cycled it by hand and said so (listen_done), as at a listen step. A
        `replug-usb` splits the same way (replug_stage); so do mods steps (mods_stage)."""
        unit, stages = info['unit'], []
        always, steps = plansections.of(steps, 'always'), plansections.before_cleanup(steps)
        if tgt == 'hardware' and any(emuruntime.is_runtime_step(l) for _, ls in steps for l in ls):
            raise Refused('runtime-start and runtime-wait run in the emulator only, never on a unit')
        parts = stage_parts(steps)
        between = stage_steps(steps)
        cycles = sum(1 for l in between if is_power_cycle(l))
        plugs = sum(1 for l in between if is_replug_usb(l))
        plays = sum(1 for l in between if is_usb_audio_play(l))
        here, c, r, u = os.path.dirname(info['path']), 0, 0, 0
        if info.get('owner_clear'):          # before the plan's first step (ownerclear.py)
            stages.append(self.owner_clear_stage(s, unit, tgt, info))
        for i, part in enumerate(parts):
            if i and is_power_cycle(between[i - 1]):
                c += 1
                stages.append(self.power_cycle_stage(s, unit, job, tgt, c, cycles))
            elif i and is_replug_usb(between[i - 1]):
                r += 1
                stages.append(self.replug_stage(s, unit, job, tgt, r, plugs))
            elif i and is_usb_audio_play(between[i - 1]):
                u += 1
                stages.append(self.usb_audio_stage(s, unit, job, tgt, between[i - 1], u, plays))
            elif i and emuruntime.is_runtime_step(between[i - 1]):
                stages.append(self.runtime_stage(s, unit, between[i - 1], here))
            elif i:
                stages.append(self.mods_stage(s, unit, tgt, between[i - 1], here))
            if not part:
                continue
            plan = self.twin(info, record_refs and tgt == 'emulator', s.sid, sections=part,
                             tag='%s part %d of %d' % (tag, i + 1, len(parts)), hardware=tgt == 'hardware')
            lines = [l for _, ls in part for l in ls]
            if tgt == 'hardware':
                din = self.din_args(s, unit, tgt, lines)
                stages.append([sys.executable, ELKLOCK, 'run'] + self.lock_devs(unit, din) + [
                    '--', sys.executable, RUNNER] + port_args(unit) + din + ['--quiet', 'run', plan])
            else:
                stages.append(self.emulator_part(s, unit, plan, lines, i + 1, job))
        return stages + [self.always_stage(s, info, job, tgt, name, ls, here, record_refs) for name, ls in always]

    def always_stage(self, s, info, job, tgt, name, lines, here, record_refs=False):
        """An always section (plansections.py) of a plan that runs in parts: a part of its own at the end, run
        after a failure too (start() looks for `.always`). analoghealth's runner says whether it may start; it
        is told what went before. Its mods steps run between its pieces, each of which starts with a screen
        check of its own. A section that stops halfway has failed."""
        unit, what = info['unit'], plansections.cleans(lines)
        pieces, between = stage_parts([(name, lines)]), stage_steps([(name, lines)])

        def always(rc, out):
            more, began = '', False
            told = json.dumps(self.went_before(rc, out))
            for i, piece in enumerate(pieces):
                if i:
                    rc2, said = self.mods_stage(s, unit, tgt, between[i - 1], here)(0, '')
                    more, began = more + said, True
                elif not piece:
                    continue
                if (not i or not rc2) and piece:
                    body = [(n, ['say cleans: ' + what] + [l for l in ls if not plansections.cleans([l])]) for n, ls in piece]
                    plan = self.twin(info, record_refs and tgt == 'emulator', s.sid, sections=body, hardware=tgt == 'hardware',
                                     tag=' cleanup %s %d' % (name.split(None, 1)[1], i + 1), flash=False)
                    env = dict(job.env(), **{plansections.AFTER_ENV: told})
                    env.pop(handover.ENV, None)
                    if tgt == 'hardware':
                        cmd = [sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, RUNNER] + port_args(unit)
                    else:
                        cmd = [sys.executable, RUNNER, '--port', self.emu_port(s, unit)]
                    rc2, said = run_held(job, cmd + ['--quiet', 'run', plan], ANALOGHEALTH, env)
                    more += said
                    # skipped after an earlier failure is no failure of its own, but nothing may follow it
                    if not rc2 and re.search(r'^cleanup \[.*\] skipped: ', said, re.M):
                        rc2 = 1
                if rc2:
                    if began:
                        why = next((l.strip() for l in reversed(said.splitlines()) if l.startswith(('fail', 'cleanup ['))),
                                   'exit %d' % rc2)
                        job.cleanup.append({'section': name, 'result': 'failed', 'why': 'stopped halfway: ' + why, 'cleans': what})
                        more += 'cleanup %s\n' % plansections.told(job.cleanup[-1])
                    return rc2, more
            return 0, more
        always.always, always.__name__ = True, 'cleanup [%s]' % name
        return always

    def went_before(self, rc, out):
        """What the runner of an always section has to know of the run so far, from its output."""
        dirs = [m.group(1).strip() for m in (re.search(r' - (.+)$', l) for l in out.splitlines()
                                             if handover.VERDICT.search(l)) if m]
        summs = [read_json(os.path.join(d, 'summary.json'), {}) for d in dirs]
        # a part without such sections does not say whether it sent anything: then it did, if it ran a step
        ran = lambda x: any(st.get('result') in ('ok', 'FAIL') for st in x.get('steps') or [])
        before = {'failed': bool(rc), 'sent': any(x.get('sent', ran(x)) for x in summs) or
                  bool(re.search(r'^(ok|fail) (mods-|telos )', out, re.M))}
        if rc:
            stop = next((x['stop'] for x in reversed(summs) if x.get('stop')), None)
            if not stop:
                typed, _ = failure_of(out)
                stop = {k: typed.get(k) for k in ('type', 'actor')}
            before.update(stop)
        return before

    def emulator_part(self, s, unit, plan, lines, n, job=None):
        """A stage running one part of a plan on this session's emulator where it is now."""
        def part(rc, out):
            cmd = [sys.executable, RUNNER, '--port', self.emu_port(s, unit)] + \
                self.din_args(s, unit, 'emulator', lines) + ['--quiet', 'run', plan]
            env = dict(job.env() if job else s.env(), **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
            p = subprocess.run(cmd, cwd=ANALOGHEALTH, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace', **NOWIN)
            return p.returncode, p.stdout
        part.__name__ = 'part %d of the plan' % n
        return part

    def runtime_stage(self, s, unit, line, here):
        """A stage for a runtime-start or runtime-wait (emuruntime.py), on this session's emulator
        only. runtime-start puts a proxy on the emulator's port and starts the script with --port
        (its side of the proxy) and --out (a folder in the session's emulator folder); the plan's
        next parts reach the emulator through the proxy's other side (emu_port). runtime-wait waits
        up to SECS s for the script's end: exit 0 passes (a machine assertion), anything else or no
        end fails; the proxy closes and later parts connect to the emulator directly again."""
        step = emuruntime.parse(line)
        key = (s.sid, unit)
        if step[0] == 'start':
            script, args = emuruntime.script_path(step[1], here), step[2]

            def start(rc, out):
                self.stop_runtime(*key)
                e = self.emulators.get(key)
                if not e or e['proc'].poll() is not None:
                    return 1, 'fail runtime-start: this session has no %s emulator running\n' % unit
                folder = os.path.join(s.folder(unit), 'emulator', 'runtime-%s-%s' % (
                    os.path.splitext(os.path.basename(script))[0], time.strftime('%H%M%S')))
                try:
                    rt = emuruntime.Runtime(e['address'], script, args, folder, env=dict(s.env()))
                except (OSError, ValueError) as x:
                    return 1, 'fail runtime-start: %s\n' % x
                self.runtimes[key] = rt
                time.sleep(1)
                if rt.proc.poll() is not None:
                    code, tail = rt.wait(0)
                    self.runtimes.pop(key, None)
                    return 1, 'fail runtime-start: %s ended at once (exit %s)\n%s\n' % (
                        os.path.basename(script), code, '\n'.join(tail))
                return 0, 'ok runtime-start %s (sha256 %s) on the emulator at %s; log %s\n' % (
                    os.path.basename(script), sha256(script), e['address'], folder)
            start.__name__ = 'runtime-start %s (emulator only)' % os.path.basename(script)
            return start

        def wait(rc, out):
            rt = self.runtimes.pop(key, None)
            if not rt:
                return 1, 'fail runtime-wait: no runtime runs\n'
            code, tail = rt.wait(step[1])
            said = '\n'.join('  ' + t for t in tail)
            counts = ', '.join('%s %d' % kv for kv in rt.proxy.counts.items())
            if code is None:
                return 1, 'fail runtime-wait %d: the runtime did not end in %d s (stopped); proxy %s\n%s\n' % (
                    step[1], step[1], counts, said)
            if code:
                return 1, 'fail runtime-wait: the runtime ended with exit %d; proxy %s; log %s\n%s\n' % (
                    code, counts, rt.folder, said)
            return 0, 'ok runtime-wait: the runtime passed (exit 0); proxy %s; log %s\n%s\n' % (
                counts, rt.folder, said)
        wait.__name__ = 'runtime-wait %d s' % step[1]
        return wait

    def stop_runtime(self, sid, unit):
        rt = self.runtimes.pop((sid, unit), None)
        if rt:
            rt.stop()

    def mods_cmd(self, s, unit, tgt, *args):
        """-> (command, env) running modsgate on the unit under the claim, or on this session's
        emulator. An emulator's writes go into a scratch lock folder, never into the unit
        claim's /mods manifest, which release removes items by."""
        gate = need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
        env = dict(s.env())
        env.setdefault('ELKLOCK', ELKLOCK)
        if MODSGATE_ELEKLOADER:
            env['ELEKLOADER'] = MODSGATE_ELEKLOADER
        if tgt == 'hardware':
            cmd = [sys.executable, ELKLOCK, 'run', unit, '--'] + modsgate_args(gate, unit, UNITS[unit]['port'])
        else:
            env['ELKLOCK_DIR'] = os.path.join(STATE, 'emulator-locks', s.sid[:8])
            os.makedirs(env['ELKLOCK_DIR'], exist_ok=True)
            cmd = modsgate_args(gate, unit, self.emu_port(s, unit))
        return cmd + list(args), env

    def modsgate(self, s, unit, tgt, log, *args, timeout=900):
        """One modsgate call -> (exit, stdout); the call and its output go into `log`."""
        cmd, env = self.mods_cmd(s, unit, tgt, *args)
        gate = cmd[cmd.index('--port') - 1]
        r = run_tree(cmd, timeout, cwd=os.path.dirname(os.path.abspath(gate)), env=env)
        log.append('$ modsgate %s -> exit %d\n%s%s' % (' '.join(os.path.basename(x) if os.path.isabs(x) else x
                                                               for x in args), r.returncode, r.stdout, r.stderr))
        if tgt == 'hardware' and args and args[0] == 'telos':
            self.note_telos(s, unit, list(args), r.returncode, r.stdout or '')
        return r.returncode, r.stdout + (r.stderr.splitlines()[-1] + '\n' if r.timed_out else '')

    def note_telos(self, s, unit, args, rc, out):
        """Every hardware TELOS call (a plan's telos steps, owner-mods clear and put-back, release) leaves
        evidence for release (decided 2026-12-21, after T735's release on stock): INFO's protocol goes to
        unit-state (run start's INFO too, so the go's owner gate sees it); a put, an abort or a store-send
        is a write to its name (a put --as .store, and every store-send, OK or not, to .store.new); a
        DELETE answered OK or NOT_FOUND, a READ answered OK or NOT_FOUND, and a whole TELOS list (OK, not
        --short, under MODS_LIST_TRUST entries) say whether a name is there. Emulator calls are never
        evidence."""
        op = args[1] if len(args) > 1 else ''
        ev = s.telos_ev.setdefault(unit, {'writes': {}, 'seen': {}, 'list': None})
        n, at = next(s.steps), time.strftime('%H:%M:%S')
        res = next((l.strip().split() for l in reversed(out.splitlines())
                    if l.startswith('TELOS %s ' % op.upper())), [])
        word = res[2] if len(res) > 2 and not rc else None
        if op == 'info':
            m = re.search(r'^TELOS INFO OK\b.*\bprotocol=(\d+)', out, re.M)
            if not rc and m:          # what the go of an owner-mods plan checks (owner_clear_gate)
                write_json(os.path.join(STATE, 'unit-state', unit + '-telos.json'),
                           {'protocol': int(m.group(1)), 'time': time.time()})
        elif op in ('put', 'abort') and len(args) > 2:
            rest = args[2:]
            name = rest[rest.index('--as') + 1] if '--as' in rest[:-1] else os.path.basename(rest[0])
            ev['writes']['.store.new' if name == '.store' else name] = n
        elif op == 'store-send':
            ev['writes']['.store.new'] = n
        elif op == 'format':          # FORMAT (OK or not) may have changed any name
            for k in list(ev['seen']) + (sorted(ev['list'][1]) if ev['list'] else []):
                ev['writes'][k] = n
            ev['list'] = None
        elif op in ('delete', 'read') and len(args) > 2 and word in ('OK', 'NOT_FOUND'):
            ev['seen'][args[2]] = (n, op == 'delete' or word == 'NOT_FOUND',
                                   'TELOS %s %s at %s' % (op.upper(), word, at))
        elif op == 'list' and '--short' not in args and word == 'OK':
            ents = telos_rows(out)
            if len(ents) < MODS_LIST_TRUST:
                ev['list'] = (n, set(ents), 'a whole TELOS list (%d entr%s) at %s' % (len(ents), 'y' if len(ents) == 1 else 'ies', at))

    def telos_gone(self, s, unit, name):
        """-> how this session's hardware TELOS evidence shows `name` gone (a ~T name, or .store.new), or
        None: the latest DELETE, READ or whole list that speaks of it, if it came after the last write to
        it, and says gone. A later write voids it; no evidence is no proof."""
        ev = s.telos_ev.get(unit) or {}
        w = (ev.get('writes') or {}).get(name, 0)
        cands = [c for c in [(ev.get('seen') or {}).get(name)] if c]
        if ev.get('list') and not name.startswith('.'):
            cands.append((ev['list'][0], name not in ev['list'][1], ev['list'][2]))
        cands = [c for c in cands if c[0] > w]
        if not cands:
            return None
        n, gone, how = max(cands)
        return how if gone else None

    def left_stock(self, s, unit):
        """-> True when this session's last hardware flash of `unit` left stock on it: no TELOS, no /mods
        route. (A TELOS INFO NOREPLY alone is not stock: a loader before TELOS answers so too.)"""
        left = s.os_left.get(unit)
        return bool(left and left[1] and s.flashed_at.get(unit) is not None)

    def telos_unproven(self, s, unit):
        """The run's TELOS and /mods items on `unit` a stock OS could not remove or show gone, with no
        evidence of this session that they are: [(item, why)]. The claim manifest's top files (TELOS puts)
        by telos_gone; a pending .store.new after an OK store-send by telos_gone; the /mods folders a go
        named or the manifest holds by a hardware mods-remove that listed them gone (s.mods_gone)."""
        out = []
        if (unit, 'hardware') in s.mods_saved:
            out.append(('/mods/active', 'saved before the run\'s first write and not written back yet '
                                        '(mods-active restore, or an owner-mods put-back)'))
        folders, files = claim_mods_items(unit)
        for f in files:
            if not self.telos_gone(s, unit, f[len('/mods/'):]):
                out.append((f, 'no TELOS LIST, READ or DELETE of this session after its last put shows it gone'))
        if (unit, 'hardware') in s.store_sent and not self.telos_gone(s, unit, '.store.new'):
            out.append(('.store.new', 'no READ .store.new NOT_FOUND or DELETE of this session after its last '
                                      'store-send or .store put'))
        gone = s.mods_gone.get(unit) or {}
        for p in self.drive_to_remove(s, unit) + [p for p in folders if p not in self.drive_to_remove(s, unit)]:
            if p.startswith('/mods/') and not any(p == g or p.startswith(g + '/') for g in gone):
                out.append((p, 'no mods-remove of this session listed it gone'))
        return out

    def check_telos_before_stock(self, s, unit, sha, what, accept):
        """A hardware flash onto stock while the run's TELOS or /mods items are not shown gone is
        refused (decided 2026-12-21): stock has no TELOS and no /mods route, so release could not remove
        or list them after it. accept_stock_cleared flashes anyway; release then judges the same items
        and needs accept_stock_cleared again."""
        if accept or not self.is_stock(unit, sha):
            return
        left = self.telos_unproven(s, unit)
        if left:
            raise Refused('%s refused: it puts stock on the %s, which has no TELOS and no /mods route, and the '
                          'run\'s items are not shown gone yet: %s. Remove them or show them gone first on this '
                          'loader (telos delete NAME, a whole telos list, telos read .store.new expect=NOT_FOUND, '
                          'mods-remove), or pass accept_stock_cleared to flash anyway (release then needs it too, '
                          'the note saying why)' % (what, unit, '; '.join('%s: %s' % x for x in left)))

    def mods_in_use(self, s, unit, tgt, log, folder, step):
        """-> the /mods paths of a mods-put step's files that the loader holds in use (drive-loader-ar2
        0.12: /mods/.status's `payload ID LEN PATH` lines), [] when none or .status can't be read."""
        got = os.path.join(folder, 'mods-status-put-%s.txt' % time.strftime('%H%M%S'))
        rc, _ = self.modsgate(s, unit, tgt, log, 'get', '.status', '--out', got, timeout=120)
        if rc or not os.path.isfile(got):
            return []
        with open(got, encoding='latin-1') as fh:
            held = {e[2] for e in modsteps.status(fh.read())['payloads']['entries'] if len(e) > 2}
        return sorted(p for p in ('/mods/%s/%s' % (step['folder'], os.path.basename(f)) for f in step['files'])
                      if p in held)

    def mods_restore(self, s, unit, tgt, log):
        """Writes back the /mods/active the session's first mods-active saved (or removes the
        one the run wrote, where there was none). -> (ok, line)"""
        if (unit, tgt) not in s.mods_saved:
            return True, 'no /mods/active saved: nothing to write back'
        saved = s.mods_saved[(unit, tgt)]
        proto = None if isinstance(saved, dict) else self.mods_protocol(s, unit, tgt, log)
        if proto is not None and proto < 0:
            return False, self.protocol_unknown('/mods/active NOT written back')
        if not isinstance(saved, dict) and proto >= modsteps.READ_PROTOCOL:
            # saved over the route (protocol 1, e.g. drive-loader-ar2 0.20), and the loader now has no
            # route (0.21 after its move off ekFS): the ~T entries go back by SET to the saved file's lines,
            # the owner's are left as the loader has them and only reported
            ok, line = self.telos_restore(s, unit, tgt, log, route_saved(saved))
            if ok:
                del s.mods_saved[(unit, tgt)]
            return ok, line
        if isinstance(saved, dict):
            ok, line = self.telos_restore(s, unit, tgt, log, saved)
            if ok:
                del s.mods_saved[(unit, tgt)]
            return ok, line
        if saved:
            rc, _ = self.modsgate(s, unit, tgt, log, 'restore-active', saved)
            if rc:
                return False, '/mods/active NOT written back from %s (exit %d)' % (saved, rc)
            back = saved + '.after'
            rc, _ = self.modsgate(s, unit, tgt, log, 'get', 'active', '--out', back)
            with open(saved, 'rb') as a:
                want = a.read()
            same = False
            if not rc and os.path.isfile(back):
                with open(back, 'rb') as b:
                    same = b.read() == want
            if not same:
                return False, '/mods/active written back, but its readback differs (%s)' % back
            line = '/mods/active written back, %d bytes, read back byte for byte' % len(want)
        else:
            rc, out = self.modsgate(s, unit, tgt, log, 'ls')
            if not rc and ('active', False) in mods_rows(out):
                rc, _ = self.modsgate(s, unit, tgt, log, 'rm', 'active')
                if rc:
                    return False, 'there was no /mods/active before the run, and the run\'s one was NOT removed'
            line = 'there was no /mods/active before the run: the run\'s one removed'
        del s.mods_saved[(unit, tgt)]
        return True, line

    def mods_save_active(self, s, unit, tgt, log, folder):
        """E2b: the /mods/active there was, saved once per session and target before a step writes it
        (release writes it back). -> (ok, line)"""
        if (unit, tgt) in s.mods_saved:
            return True, None
        proto = self.mods_protocol(s, unit, tgt, log)
        if proto < 0:
            return False, self.protocol_unknown('/mods/active not saved')
        if proto >= modsteps.READ_PROTOCOL:
            # no route: active by READ, and which entries are on by the TELOS list; release sets the
            # session's ~T entries back by SET (TELOS has no raw write of active)
            ents, why = self.telos_entries(s, unit, tgt, log)
            if ents is None:
                return False, '/mods/active not saved (%s): nothing written' % why
            keep = os.path.join(folder, 'mods-active-saved-%s.bin' % time.strftime('%H%M%S'))
            st, res = self.telos_read(s, unit, tgt, log, 'active', keep)
            if st not in ('OK', 'NOT_FOUND'):
                return False, '/mods/active not saved (%s): nothing written' % res
            on = sorted(n for n, e in ents.items() if int(e[0]) & 1)
            s.mods_saved[(unit, tgt)] = dict(active=keep if st == 'OK' else None, on=on)
            return True, '%s; entries on: %s (TELOS, protocol 2)' % (
                'saved /mods/active by READ (%d bytes) to %s' % (os.path.getsize(keep), keep) if st == 'OK'
                else 'no /mods/active before the run', ', '.join(on) or 'none')
        rc, out = self.modsgate(s, unit, tgt, log, 'ls')
        if rc:
            return False, 'modsgate ls /mods exit %d' % rc
        if ('active', False) in mods_rows(out):
            keep = os.path.join(folder, 'mods-active-saved-%s.bin' % time.strftime('%H%M%S'))
            rc, _ = self.modsgate(s, unit, tgt, log, 'get', 'active', '--out', keep)
            if rc or not os.path.isfile(keep):
                return False, '/mods/active not saved (exit %d): nothing written' % rc
            s.mods_saved[(unit, tgt)] = keep
            return True, 'saved /mods/active (%d bytes) to %s' % (os.path.getsize(keep), keep)
        s.mods_saved[(unit, tgt)] = None
        return True, 'no /mods/active before the run (release removes the one written now)'

    def mods_protocol(self, s, unit, tgt, log):
        """TELOS INFO's protocol on the loader now, asked afresh each time (a flash, a restart or a
        migration changes it): 2 or more = READ and no /mods route (drive-loader-ar2 0.21,
        drive-loader-a4mk2 0.9); 1 = the route; 0 = no TELOS answer (a loader before TELOS, stock,
        or a port that failed), so the route path as before."""
        rc, out = self.modsgate(s, unit, tgt, log, 'telos', 'info', timeout=60)
        m = re.search(r'^TELOS INFO OK\b.*\bprotocol=(\d+)', out or '', re.M)
        if not rc and m:                  # (modsgate's note_telos keeps the hardware answer in unit-state)
            return int(m.group(1))
        if re.search(r'^TELOS INFO NOREPLY\b', out or '', re.M) or (not rc and 'TELOS INFO' not in (out or '')):
            return 0                         # no TELOS answer: a loader before TELOS, or stock
        return -1                            # BUSY past the wait, a port that failed, a stuck call: unknown

    def protocol_unknown(self, what):
        return ('%s: TELOS INFO was not answered OK, so whether the loader still has a /mods route is not known; '
                'nothing done' % what)

    def telos_read(self, s, unit, tgt, log, name, out_path, timeout=120):
        """TELOS READ of `name` into out_path -> (status word, or None when there was no answer;
        the result line)."""
        rc, out = self.modsgate(s, unit, tgt, log, 'telos', 'read', name, '--out', out_path, timeout=timeout)
        res = next((l.strip() for l in reversed((out or '').splitlines()) if l.startswith('TELOS READ ')), None)
        if rc or res is None or len(res.split()) < 3:
            return None, res or 'modsgate exit %d' % rc
        return res.split()[2], res

    def telos_entries(self, s, unit, tgt, log):
        """The TELOS list (INFO, then each ENTRY) -> ({name: (flags, state, code, size)}, None), or
        (None, why) when it was not read, or holds MODS_LIST_TRUST entries or more (it may be cut:
        ENTRY's index is one byte)."""
        rc, out = self.modsgate(s, unit, tgt, log, 'telos', 'list', timeout=300)
        m = re.search(r'^TELOS LIST (\S+) (\d+)', out or '', re.M)
        if rc or not m or m.group(1) != 'OK':
            return None, 'telos list: %s' % (m.group(0) if m else 'modsgate exit %d' % rc)
        ents = telos_rows(out)
        if len(ents) >= MODS_LIST_TRUST:
            return None, 'telos list holds %d entries, where a list may be cut' % len(ents)
        return ents, None

    def mods_get(self, s, unit, tgt, log, rel, out_path, proto, timeout=120):
        """A file below /mods into out_path: READ on protocol 2 (a top-level name only), else the
        route's get. -> 0 when read."""
        if proto >= modsteps.READ_PROTOCOL:
            if '/' in rel:
                return 3
            st, _res = self.telos_read(s, unit, tgt, log, rel, out_path, timeout)
            return 0 if st == 'OK' and os.path.isfile(out_path) else 1
        rc, _ = self.modsgate(s, unit, tgt, log, 'get', rel, '--out', out_path, timeout=timeout)
        return rc

    def telos_restore(self, s, unit, tgt, log, saved):
        """Protocol 2: TELOS cannot write /mods/active itself, so the `~T` entries are set back by SET
        to whether they were on when it was saved (`saved`: dict(active=file or None, on=[names])),
        the owner's never touched; then active is READ and compared with the saved copy. -> (ok, line)"""
        proto = self.mods_protocol(s, unit, tgt, log)
        if proto < modsteps.READ_PROTOCOL:
            return False, (self.protocol_unknown('/mods/active NOT set back') if proto < 0 else
                           '/mods/active was saved over TELOS (protocol 2), and the loader now answers protocol %d: '
                           'not written back' % proto)
        ents, why = self.telos_entries(s, unit, tgt, log)
        if ents is None:
            return False, '/mods/active NOT set back: %s' % why
        was_on = set(saved.get('on') or [])
        done, other, offs, ons = [], [], [], []
        for n, e in sorted(ents.items()):
            now, want = bool(int(e[0]) & 1), n in was_on
            if now == want:
                continue
            if not n.startswith('~T '):
                other.append('%s %s' % (n, 'on' if now else 'off'))
                continue
            (ons if want else offs).append(n)
        back = (saved.get('active') or os.path.join(s.folder(unit) if tgt == 'hardware' else
                                                     os.path.join(s.folder(unit), 'emulator'),
                                                     'mods-active-none')) + '.after'
        os.makedirs(os.path.dirname(back), exist_ok=True)
        if offs:
            # off first, from the last line of /mods/active back: SET checks the set left after each, so a
            # mod another one requires goes after the mods that need it; on after, in the order it was
            st, res = self.telos_read(s, unit, tgt, log, 'active', back + '.before-off')
            if st not in ('OK', 'NOT_FOUND'):
                return False, '/mods/active NOT set back: it was not read for the switch-off order (%s)' % res
            order = []
            if st == 'OK':
                with open(back + '.before-off', 'rb') as fh:
                    order = ownerclear.active_names(fh.read())
            rank = {n: i for i, n in enumerate(order)}
            offs.sort(key=lambda n: rank.get(n, -1), reverse=True)
        if ons:
            order = list(saved.get('on') or [])
            if saved.get('active') and os.path.isfile(saved['active']):
                with open(saved['active'], 'rb') as fh:
                    order = ownerclear.active_names(fh.read())
            rank = {n: i for i, n in enumerate(order)}
            ons.sort(key=lambda n: rank.get(n, len(rank)))
        for i, (n, want) in enumerate([(n, False) for n in offs] + [(n, True) for n in ons]):
            rc, out = self.modsgate(s, unit, tgt, log, 'telos', 'set', n, 'on' if want else 'off', timeout=300)
            res = next((l.strip() for l in reversed((out or '').splitlines()) if l.startswith('TELOS SET ')), '')
            if rc or res.split()[2:3] != ['OK']:
                left = offs[i:]
                return False, ('/mods/active NOT set back: telos set %s %s answered %s (%s%s)' % (
                    n, 'on' if want else 'off', res or 'nothing (exit %d)' % rc,
                    'set before it: ' + ', '.join(done) if done else 'nothing set before it',
                    '; still on: ' + ', '.join(left) if left and not want else ''))
            done.append('%s %s' % (n, 'on' if want else 'off'))
        st, res = self.telos_read(s, unit, tgt, log, 'active', back)
        if st not in ('OK', 'NOT_FOUND'):
            return False, '/mods/active set back (%s) but not read back: %s' % (', '.join(done) or 'nothing to set', res)
        now = b''
        if st == 'OK':
            with open(back, 'rb') as fh:
                now = fh.read()
        set_text = 'set back by TELOS SET: %s' % (', '.join(done) or 'nothing to set')
        missing = sorted(n for n in was_on if n not in ents)
        if saved.get('route'):
            return route_saved_check(saved, now, back, set_text, missing, ents)
        if saved.get('active'):
            with open(saved['active'], 'rb') as fh:
                want = fh.read()
            if now == want:
                return True, '/mods/active %s; read back byte for byte (%d bytes)' % (set_text, len(want))
            if active_lines(now) == active_lines(want) and not other and not missing:
                return True, ('/mods/active %s; read back with the same mod lines in the same order (not byte for '
                              'byte: TELOS has no raw write, SET writes the file; %s)' % (set_text, back))
            return False, ('/mods/active %s, but it reads back different (%s)%s%s: TELOS cannot write it byte for byte'
                           % (set_text, back, '; the owner\'s entries not as saved, never set by a run: %s'
                              % ', '.join(other) if other else '',
                              '; on before and no longer listed: %s' % ', '.join(missing) if missing else ''))
        if not active_lines(now) and not other:
            return True, 'there was no /mods/active before the run; %s; it now lists no mods' % set_text
        return False, ('there was no /mods/active before the run; %s, but it now lists %s (%s)'
                       % (set_text, ', '.join(active_lines(now)) or 'the owner\'s entries ' + ', '.join(other), back))

    def telos_remove(self, s, u, log, names):
        """At release on a protocol-2 loader: TELOS DELETE of each name (modsgate deletes only `~T `
        names), an entry still in /mods/active set off first; then the TELOS list read to show them
        gone. -> (ok, lines)"""
        lines = []

        def result(out, op):
            return next((l.strip() for l in reversed((out or '').splitlines()) if l.startswith('TELOS %s ' % op)), '')
        # the names /mods/active holds off first, from its last line back: SET checks the set left after
        # each, so a mod another one requires goes after the mods that need it. One that did not go off
        # (NO_FIT) and those after it are not set off again below in another order
        stuck = []
        path = os.path.join(s.folder(u), 'release-active-before-off.bin')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        st, res = self.telos_read(s, u, 'hardware', log, 'active', path)
        if st == 'OK':
            with open(path, 'rb') as fh:
                todo = [n for n in reversed(ownerclear.active_names(fh.read())) if n in names]
            done = []
            for i, n in enumerate(todo):
                rc, out = self.modsgate(s, u, 'hardware', log, 'telos', 'set', n, 'off', timeout=300)
                res = result(out, 'SET')
                if rc or res.split()[2:3] != ['OK']:
                    lines.append('/mods/%s: telos set off answered %s (from the last line of /mods/active back: '
                                 '%s; still on: %s)' % (n, res or 'nothing (exit %d)' % rc,
                                                        'switched off before it: ' + ', '.join(done) if done
                                                        else 'nothing switched off before it', ', '.join(todo[i:])))
                    stuck = todo[i:]
                    break
                done.append(n)
            if done:
                lines.append('switched off, last line of /mods/active first: %s' % ', '.join(done))
        elif st != 'NOT_FOUND':
            lines.append('/mods/active not read for the switch-off order (%s): an entry in it is set off '
                         'when its DELETE answers IN_USE' % res)
        for n in names:
            rc, out = self.modsgate(s, u, 'hardware', log, 'telos', 'delete', n, timeout=300)
            res = result(out, 'DELETE')
            if not rc and res.split()[2:3] == ['IN_USE'] and n not in stuck:
                rc2, out2 = self.modsgate(s, u, 'hardware', log, 'telos', 'set', n, 'off', timeout=300)
                lines.append('/mods/%s was in /mods/active: telos set off answered %s'
                             % (n, result(out2, 'SET') or 'nothing (exit %d)' % rc2))
                rc, out = self.modsgate(s, u, 'hardware', log, 'telos', 'delete', n, timeout=300)
                res = result(out, 'DELETE')
            if rc == 3:
                lines.append('/mods/%s not removed (the write policy refused: TELOS deletes only `~T ` names)' % n)
            elif rc or len(res.split()) < 3:
                lines.append('/mods/%s not removed (no TELOS answer, exit %d)' % (n, rc))
            elif res.split()[2] == 'OK':
                lines.append('removed /mods/%s (TELOS DELETE)' % n)
            else:
                lines.append('/mods/%s: %s' % (n, res))
        ents, why = self.telos_entries(s, u, 'hardware', log)
        if ents is None:
            return False, lines + ['cannot show %s gone: %s' % (', '.join('/mods/' + n for n in names), why)]
        left = [n for n in names if n in ents]
        if left:
            return False, lines + ['still in the TELOS list: %s' % ', '.join(left)]
        return True, lines + ['%s gone from the TELOS list (protocol 2)' % ', '.join('/mods/' + n for n in names)]

    def telos_step(self, s, unit, tgt, log, folder, step):
        """A `telos ...` step (modsteps.parse_telos): modsgate's telos op, its answer against the
        step's expected status. -> (0, [lines]) or (1, fail text)."""
        top = step['telos']
        said = []
        if step.get('p3'):
            # protocol 3's steps and long names: INFO again first (the plan proved it with telos info
            # protocol=3 earlier; a flash or restart may have changed the loader since)
            proto = self.mods_protocol(s, unit, tgt, log)
            if proto < modsteps.OWNER_PROTOCOL:
                return 1, ('fail telos %s: the loader answers TELOS protocol %d, and this step needs protocol 3 '
                           '(drive-loader-ar2 0.24, drive-loader-a4mk2 0.11): nothing sent\n'
                           % (top, proto) if proto >= 0 else 'fail telos %s: %s\n' % (top, self.protocol_unknown(top)))
        if top in ('tree', 'entries2', 'backup-restore-t'):
            return self.telos_p3_step(s, unit, tgt, log, folder, step)
        if top in ('put', 'set', 'format', 'backup-restore-t'):          # these write /mods/active on the unit
            ok, line = self.mods_save_active(s, unit, tgt, log, folder)
            if not ok:
                return 1, 'fail telos %s: %s\n' % (top, line)
            if line:
                said.append(line)
        args = ['telos', top]
        if top in ('put', 'abort'):
            args.append(step['file'])
            if step['on']:
                args.append('--on')
        elif top == 'set':
            args += [step['name'], 'on' if step['on'] else 'off']
        elif top == 'delete':
            args.append(step['name'])
        elif top == 'format':
            args.append('--wipe')
        elif top in ('mkdir', 'unlink'):
            args.append(step['path'])
        elif top == 'link':
            args += [step['path'], step['entry']]
        elif top == 'store-send':
            src = step['junk'] or os.path.join(folder, step['saved'])
            if not os.path.isfile(src):
                return 1, 'fail telos store-send: %s is not in the run folder (an earlier read saves it)\n' % src
            args.append(src)
            said.append('sending %s (%d bytes, sha256 %s) as .store' % (src, os.path.getsize(src), sha256(src)))
        elif top == 'read':
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, step.get('save') or 'telos-read-%s-%s.bin' % (
                re.sub(r'[^\w-]+', '_', step['read']).strip('_') or 'name', time.strftime('%H%M%S')))
            args += [step['read'], '--out', dest]
        proto = self.mods_protocol(s, unit, tgt, log) if top == 'restart' else None
        if proto is not None and proto < 0:
            return 1, 'fail telos restart: %s\n' % self.protocol_unknown('no RESTART sent')
        rc, out = self.modsgate(s, unit, tgt, log, *args, timeout=300)
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        res = next((l for l in reversed(lines) if l.startswith('TELOS %s ' % top.upper())), None)
        if rc == 3:
            return 1, 'fail telos %s: the write policy refused (%s)\n' % (top, ' / '.join(lines[-2:]))
        if rc or res is None:
            return 1, 'fail telos %s: no answer (modsgate exit %d: %s)\n' % (top, rc, ' / '.join(lines[-2:]))
        got = res.split()[2]
        want = modsteps.TELOS_STATUS[step['expect']] if step['expect'] < len(modsteps.TELOS_STATUS) \
            else 'S%d' % step['expect']
        if got != want:
            return 1, 'fail telos %s: the unit answered %s, expected %s (%s)\n' % (
                top, got, want, ' / '.join(l for l in lines if l.startswith(('TELOS', 'NO_FIT'))))
        if step['code'] is not None:
            nf = next((l for l in lines if l.startswith('NO_FIT ')), '')
            m = re.search(r'code=(\d+)', nf)
            if not m or int(m.group(1)) != step['code']:
                return 1, 'fail telos %s: NO_FIT, but its refusal is %s, not code %d\n' % (
                    top, nf or 'not given', step['code'])
            said.append(nf)
        if top == 'list':
            ents = {}
            for l in lines:
                m = re.match(r'ENTRY \d+ flags=(\d+) state=(\d+) code=(\d+) size=\d+ crc=\w+ name=(.*)\|title=', l)
                if m:
                    ents[m.group(4)] = m.group(1, 2, 3)
            with open(os.path.join(folder, 'telos-list-%s.txt' % time.strftime('%H%M%S')), 'w',
                      encoding='utf-8') as fh:
                fh.write(out)
            for n in step['has']:
                if n not in ents:
                    return 1, 'fail telos list: %s not listed (listed: %s)\n' % (n, ', '.join(sorted(ents)) or 'none')
            for n in step['nothas']:
                if n in ents:
                    return 1, 'fail telos list: %s is listed\n' % n
            for n, *want3 in step['entries']:
                if n not in ents:
                    return 1, 'fail telos list: %s not listed\n' % n
                for what, w, g in zip(('flags', 'state', 'code'), want3, ents[n]):
                    if w != '*' and w != g:
                        return 1, 'fail telos list: %s %s=%s, expected %s\n' % (n, what, g, w)
            said.append('ok telos list: %d entries%s' % (len(ents), ''.join(
                '; %s %s' % (n, '/'.join(ents[n])) for n in sorted(ents) if n.startswith('~T '))))
        if top == 'format' and got == 'OK' and s.mods_saved.get((unit, tgt)):
            # FORMAT removed /mods/active with everything else: nothing to write back at release (the
            # copy stays in the evidence folder)
            said.append('/mods/active went with the FORMAT; the saved copy stays in %s and is not written back'
                        % s.mods_saved[(unit, tgt)])
            s.mods_saved[(unit, tgt)] = None
        if top == 'read' and got == 'OK':
            said.append('READ %s: %d bytes, sha256 %s, in %s' % (step['read'], os.path.getsize(dest), sha256(dest), dest))
            if step.get('match'):
                mf = os.path.join(folder, step['match'][6:]) if step['match'].startswith('saved:') else step['match']
                if not os.path.isfile(mf) or sha256(mf) != sha256(dest):
                    return 1, 'fail telos read %s: sha256 %s, and %s is %s\n' % (
                        step['read'], sha256(dest), mf, sha256(mf) if os.path.isfile(mf) else 'not there')
                said.append('sha256 the same as %s' % mf)
        if top == 'info' and step.get('protocol') is not None:
            kv = dict(re.findall(r'(\w+)=(\S*)', res))
            if kv.get('protocol') != str(step['protocol']):
                return 1, 'fail telos info: protocol=%s, expected %d (%s)\n' % (kv.get('protocol'), step['protocol'], res)
            if step['protocol'] >= modsteps.OWNER_PROTOCOL:
                if not kv.get('count', '').isdigit() or int(kv['count']) < int(kv.get('entries') or 0):
                    return 1, ('fail telos info: protocol 3\'s entry count at +26 (count=%s) is not at least the '
                               'u16 at +2 (entries=%s)\n' % (kv.get('count'), kv.get('entries')))
                said.append('protocol 3; count %s >= entries %s' % (kv['count'], kv.get('entries')))
        if top == 'store-send' and got == 'OK':
            s.store_sent.add((unit, tgt))           # release drops a .store.new this run left pending
        if top == 'restart':
            end = time.monotonic() + step['back']
            time.sleep(5)
            back_proto = proto is not None and proto >= modsteps.READ_PROTOCOL
            while True:
                if back_proto:              # no route: /mods/.status read again by READ
                    rc2, out2 = self.modsgate(s, unit, tgt, log, 'telos', 'read', '.status', '--out',
                                              os.path.join(folder, 'mods-status-restart-%s.txt' % time.strftime('%H%M%S')),
                                              timeout=60)
                    if not rc2 and re.search(r'^TELOS READ OK ', out2 or '', re.M):
                        break
                else:
                    rc2, out2 = self.modsgate(s, unit, tgt, log, 'ls', timeout=60)
                    if not rc2:
                        break
                if rc2 == TIMED_OUT or MIDI_STUCK in out2:
                    # a hung MIDI call right after a restart: the PC's MIDI service is stuck, and
                    # every retry would hang the same way (FINDINGS 2026-12-09)
                    why = next((l.strip() for l in out2.splitlines() if MIDI_STUCK in l or 'elkbench:' in l),
                               'modsgate ls ran over its time limit')
                    return 1, ('fail telos restart: /mods not listed again: %s; not retried (Windows MIDI looks '
                               'stuck; unplugging the USB of the hub or mirror the unit is behind clears it)\n' % why)
                if time.monotonic() > end:
                    return 1, 'fail telos restart: /mods %s again within %d s\n' % (
                        '.status not read (READ)' if back_proto else 'not listed', step['back'])
                time.sleep(3)
            said.append('/mods/.status read again (READ, protocol %d) after the restart' % proto if back_proto
                        else '/mods listed again after the restart')
        said.insert(0, 'ok %s' % res)
        return 0, said

    def telos_p3_step(self, s, unit, tgt, log, folder, step):
        """telos tree, entries2 and backup-restore-t (protocol 3). -> (0, [lines]) or (1, fail text)."""
        top = step['telos']
        os.makedirs(folder, exist_ok=True)
        tel = self.owner_telos(s, unit, tgt, log)
        try:
            if top == 'tree':
                dest = os.path.join(folder, step.get('save') or 'telos-tree-%s.txt' % time.strftime('%H%M%S'))
                if not tel.read('.tree', dest):
                    return 1, 'fail telos tree: READ .tree answered NOT_FOUND\n'
                with open(dest, 'rb') as fh:
                    lines = ownerclear.tree_lines(fh.read())
                bad = modsteps.tree_problems(lines)
                if bad:
                    return 1, 'fail telos tree: lines past 3 deep, or .lib, a dot file or active: %s\n' % '; '.join(bad)
                for v in step['has']:
                    if not modsteps.tree_has(lines, modsteps.tree_spec(v)):
                        return 1, 'fail telos tree: no line %r (%s)\n' % (v, dest)
                for v in step['nothas']:
                    if modsteps.tree_has(lines, modsteps.tree_spec(v)):
                        return 1, 'fail telos tree: a line %r is there (%s)\n' % (v, dest)
                return 0, ['ok telos tree: %d line(s), 3 deep at most, no .lib, dot file or active; sha256 %s, in %s'
                           % (len(lines), sha256(dest), dest)]
            if top == 'entries2':
                inf = tel.info()
                long_ = tel.entries()                               # protocol 3: ENTRY2 to the count at +26
                st, short_lines = tel.ask('list', '--short', want=None)
                short = [re.match(r'ENTRY \d+ .* name=(.*)\|title=', l).group(1) for l in short_lines
                         if re.match(r'ENTRY \d+ .* name=(.*)\|title=', l)]
                names = [e['name'] for e in long_]
                why = []
                if st != 'OK':
                    why.append('the ENTRY list answered %s' % st)
                if len(names) != inf.get('count'):
                    why.append('ENTRY2 gave %d entries, INFO\'s count is %s' % (len(names), inf.get('count')))
                if len(short) != inf.get('entries') or names[:len(short)] != short:
                    why.append('the first %d ENTRY2 names are not ENTRY\'s list in order (%s / %s)' % (
                        len(short), names[:len(short)], short))
                early = [n for n in names[:len(short)] if modsteps.long_name(n)]
                late = [n for n in names[len(short):] if not modsteps.long_name(n)]
                if early or late:
                    why.append('names of 32 to 63 bytes come only past ENTRY\'s count: %s' % ', '.join(early + late))
                why += ['%s not listed' % n for n in step['has'] if n not in names]
                why += ['%s is listed' % n for n in step['nothas'] if n in names]
                if why:
                    return 1, 'fail telos entries2: %s\n' % '; '.join(why)
                return 0, ['ok telos entries2: %d entries (%d short as ENTRY lists them, then %d long)'
                           % (len(names), len(short), len(names) - len(short))]
            ok, line = self.mods_save_active(s, unit, tgt, log, folder)    # backup-restore-t sets ~T on/off
            if not ok:
                return 1, 'fail telos backup-restore-t: %s\n' % line
            said, diffs = ownerclear.t_roundtrip(tel, os.path.join(folder, 'backup-restore-t-%s' %
                                                                    time.strftime('%H%M%S')))
            if diffs:
                return 1, 'fail telos backup-restore-t: %s (%s)\n' % ('; '.join(diffs), '; '.join(said))
            return 0, ['ok telos backup-restore-t: the `~T ` entries, .tree lines and active order came back'] + said
        except ownerclear.Fail as e:
            return 1, 'fail telos %s: %s\n' % (top, e)

    def mods_stage(self, s, unit, tgt, line, here):
        """A stage running one Drive Loader step (modsteps.py) through modsgate."""
        step = modsteps.parse(line, here, unit)
        folder = s.folder(unit) if tgt == 'hardware' else os.path.join(s.folder(unit), 'emulator')

        def run(rc, out):
            os.makedirs(folder, exist_ok=True)
            log, said = [], []
            try:
                # each step asks the loader's TELOS protocol afresh: 2 or more has no /mods route
                proto = 0 if step['op'] == 'telos' else self.mods_protocol(s, unit, tgt, log)
                if proto < 0:
                    return 1, 'fail %s\n' % self.protocol_unknown(step['op'])
                if proto >= modsteps.READ_PROTOCOL and step['op'] in NO_TELOS and \
                        not (step['op'] == 'mods-active' and step['what'] == 'restore'):
                    return 1, ('fail %s: the loader answers TELOS protocol %d (drive-loader-ar2 0.21 / '
                               'drive-loader-a4mk2 0.9 or later), which has no /mods route; use %s\n'
                               % (step['op'], proto, NO_TELOS[step['op']]))
                if step['op'] == 'mods-put':
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls')
                    if rc:
                        return 1, 'fail mods-put: modsgate ls /mods exit %d\n' % rc
                    there = (step['folder'], True) in mods_rows(out)
                    if step.get('new'):             # an upload into a missing folder: the loader makes it
                        if there or step['folder'] in {n for n, _d in mods_rows(out)}:
                            return 1, 'fail mods-put --new: /mods/%s is already there (ls)\n' % step['folder']
                        said.append('/mods lists no %s: the upload makes it (no mkdir)' % step['folder'])
                    elif step.get('pending'):       # an upload over files in use: they must be there
                        if not there:
                            return 1, 'fail mods-put --pending: /mods/%s is not there (ls)\n' % step['folder']
                        rc, out = self.modsgate(s, unit, tgt, log, 'ls', step['folder'])
                        before = {n for n, d in mods_rows(out) if not d}
                        want = {os.path.basename(f) for f in step['files']}
                        if rc or not want <= before or {w + '.new' for w in want} & before:
                            return 1, ('fail mods-put --pending: /mods/%s must list each of %s and no .new of '
                                       'them before the put; it lists %s\n' % (
                                           step['folder'], ', '.join(sorted(want)), ', '.join(sorted(before))))
                        said.append('/mods/%s lists %s, no .new yet' % (step['folder'], ', '.join(sorted(want))))
                    elif not there:
                        rc, _ = self.modsgate(s, unit, tgt, log, 'mkdir', step['folder'])
                        if rc:
                            return 1, 'fail mods-put: mkdir %s exit %d\n' % (step['folder'], rc)
                    plain_new = set()           # the plain form: the .new files listed before the put
                    if not step.get('new') and not step.get('pending') and there:
                        # a plain put saves in place or fails (decided 2026-11-22): a file in use (a 0.12
                        # loader's `payload` line names it) is refused before anything is sent
                        held = self.mods_in_use(s, unit, tgt, log, folder, step)
                        if held:
                            return 1, ('fail mods-put: %s in use (/mods/.status payload line): the unit would keep '
                                       'the upload as .new for the next boot; nothing sent. Use mods-put "%s" '
                                       '--pending to upload over it\n' % (', '.join(held), step['folder']))
                        rc, out = self.modsgate(s, unit, tgt, log, 'ls', step['folder'])
                        plain_new = {n for n, d in mods_rows(out) if not d and n.endswith('.new')}
                    rc, out = self.modsgate(s, unit, tgt, log, 'put', '--into', step['folder'], *step['files'])
                    if not step.get('new') and not step.get('pending') and (
                            (rc == 2 and 'pending restart:' in out) or (rc == 0 and 'in use, so it replaces' in out)):
                        return 1, ('fail mods-put: put into %s exit %d: the unit kept the upload as .new for the next '
                                   'boot instead of saving it (%s). A plain mods-put saves in place; use mods-put '
                                   '"%s" --pending to upload over a file in use\n' % (
                                       step['folder'], rc, ' / '.join(l.strip() for l in out.splitlines()
                                                                      if 'in use' in l or 'pending restart:' in l),
                                       step['folder']))
                    if step.get('pending'):
                        # drive-loader-ar2 0.12's route keeps an upload over a file in use as NAME.new and
                        # notes `pending restart: NAME`: a 0.12 modsgate pin (datarpc d25b5ba) says so and
                        # exits 0, an older one exits 2 with the note in its refusal
                        if not (rc == 0 or (rc == 2 and 'pending restart:' in out)):
                            return 1, 'fail mods-put --pending: put into %s exit %d\n' % (step['folder'], rc)
                        said.append('put into /mods/%s exit %d: %s' % (step['folder'], rc, ' / '.join(
                            l.strip() for l in out.splitlines() if 'in use' in l or 'pending restart:' in l)
                            or 'no pending note'))
                    elif rc:
                        return 1, 'fail mods-put: put into %s exit %d\n' % (step['folder'], rc)
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls', step['folder'])
                    have = {n for n, d in mods_rows(out) if not d}
                    want = {os.path.basename(f) for f in step['files']}
                    if step.get('pending'):
                        want |= {w + '.new' for w in want}
                    if rc or not want <= have:
                        return 1, 'fail mods-put%s: /mods/%s lists %s, not all of %s\n' % (
                            ' --pending' if step.get('pending') else '',
                            step['folder'], ', '.join(sorted(have)), ', '.join(sorted(want)))
                    kept = sorted(w + '.new' for w in want if w + '.new' in have and w + '.new' not in plain_new) \
                        if not step.get('new') and not step.get('pending') else []
                    if kept:                    # a .new the put made: kept for the next boot, not saved
                        return 1, ('fail mods-put: /mods/%s now lists %s: the unit kept the upload for the next '
                                   'boot instead of saving it. Use mods-put "%s" --pending to upload over a file '
                                   'in use\n' % (step['folder'], ', '.join(kept), step['folder']))
                    if step.get('pending'):
                        said.append('ok mods-put --pending %d files into /mods/%s: each kept as .new for the next '
                                    'boot (listed: %s)' % (len(want) // 2, step['folder'], ', '.join(sorted(want))))
                    else:
                        said.append('ok mods-put %d files into /mods/%s (listed)' % (len(want), step['folder']))
                    if tgt == 'hardware':           # on the unit again: an earlier removal proves nothing now
                        s.mods_gone.get(unit, {}).pop('/mods/' + step['folder'], None)
                elif step['op'] == 'mods-active' and step['what'] == 'restore':
                    ok, l = self.mods_restore(s, unit, tgt, log)
                    if not ok:
                        return 1, 'fail mods-active restore: %s\n' % l
                    said.append('ok mods-active restore: ' + l)
                    if ownerclear.pending(self.owner_state(s, unit, tgt)):
                        said.append('the owner store stays cleared for the go (owner-mods put-back or release '
                                    'puts it back)')
                elif step['op'] == 'owner-mods':
                    # go scope: the go's last owner-mods = clear-for-run plan of the unit ends here. The ~T
                    # active goes back first (its saved copy is the cleared store's), so the put-back's
                    # active order and read back see only the owner's lines; ownerclear.restore switches
                    # any ~T entry still on off and verify leaves ~T names out; release deletes them
                    if not ownerclear.pending(self.owner_state(s, unit, tgt)):
                        return 1, ('fail owner-mods put-back: no owner store of this session is cleared on the %s '
                                   '(no clear-for-run record pending)\n' % unit)
                    ok, l = self.mods_restore(s, unit, tgt, log)
                    if not ok:
                        return 1, 'fail owner-mods put-back: the ~T /mods/active first: %s\n' % l
                    said.append('ok ~T /mods/active first: ' + l)
                    ok, more = self.owner_restore(s, unit, tgt, log)
                    if not ok:
                        return 1, '\n'.join(said + ['fail owner-mods put-back: ' + more[0]] + more[1:]) + '\n'
                    said.append('ok owner-mods put-back: ' + more[0])
                    said += more[1:]
                elif step['op'] == 'mods-active':
                    if (unit, tgt) not in s.mods_saved:     # E2b: saved first, written back before release
                        rc, out = self.modsgate(s, unit, tgt, log, 'ls')
                        if rc:
                            return 1, 'fail mods-active: modsgate ls /mods exit %d\n' % rc
                        if ('active', False) in mods_rows(out):
                            keep = os.path.join(folder, 'mods-active-saved-%s.bin' % time.strftime('%H%M%S'))
                            rc, _ = self.modsgate(s, unit, tgt, log, 'get', 'active', '--out', keep)
                            if rc or not os.path.isfile(keep):
                                return 1, 'fail mods-active: /mods/active not saved (exit %d): nothing written\n' % rc
                            s.mods_saved[(unit, tgt)] = keep
                            said.append('saved /mods/active (%d bytes) to %s' % (os.path.getsize(keep), keep))
                        else:
                            s.mods_saved[(unit, tgt)] = None
                            said.append('no /mods/active before the run (release removes the one written now)')
                    rc, _ = self.modsgate(s, unit, tgt, log, 'active', *step['paths'])
                    if rc:
                        return 1, 'fail mods-active: exit %d\n' % rc
                    said.append('ok mods-active: %s (loads at the next boot)' % (
                        '%d mods' % len(step['paths']) if step['paths'] else 'none'))
                elif step['op'] == 'mods-remove':
                    # the files in it first (modsgate asks the write policy for each, which allows only
                    # what this claim, or this emulator's scratch claim, put there), then the folder
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls')
                    if rc:
                        return 1, 'fail mods-remove: modsgate ls /mods exit %d\n' % rc
                    if (step['folder'], True) not in mods_rows(out):
                        return 1, 'fail mods-remove: /mods/%s is not there (ls)\n' % step['folder']
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls', step['folder'])
                    if rc:
                        return 1, 'fail mods-remove: modsgate ls /mods/%s exit %d\n' % (step['folder'], rc)
                    rows = mods_rows(out)
                    removed = len(rows)
                    if any(d for _n, d in rows):
                        return 1, 'fail mods-remove: /mods/%s holds folders (%s): nothing removed\n' % (
                            step['folder'], ', '.join(n for n, d in rows if d))
                    for n, _d in rows:
                        rc, _ = self.modsgate(s, unit, tgt, log, 'rm', step['folder'] + '/' + n)
                        if rc:
                            return 1, 'fail mods-remove: /mods/%s/%s not removed (%s)\n' % (
                                step['folder'], n, 'the write policy refused' if rc == 3 else 'exit %d' % rc)
                    rc, _ = self.modsgate(s, unit, tgt, log, 'rm', step['folder'])
                    if rc:
                        return 1, 'fail mods-remove: /mods/%s not removed (%s)\n' % (
                            step['folder'], 'the write policy refused' if rc == 3 else 'exit %d' % rc)
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls')
                    rows = mods_rows(out) if not rc else None
                    if rows is None or step['folder'] in {n for n, _d in rows} or len(rows) >= MODS_LIST_TRUST:
                        return 1, 'fail mods-remove: /mods/%s not shown gone (%s)\n' % (
                            step['folder'], 'ls exit %d' % rc if rc else 'still listed' if rows is not None and
                            step['folder'] in {n for n, _d in rows} else 'the listing may be cut')
                    said.append('ok mods-remove /mods/%s: %d file(s) and the folder removed, gone from /mods (ls)'
                                % (step['folder'], removed))
                    if tgt == 'hardware':           # release's proof once stock, which cannot list /mods, is back
                        s.mods_gone.setdefault(unit, {})['/mods/' + step['folder']] = (
                            next(s.steps), time.strftime('%H:%M:%S'),
                            ', '.join(n + ('/' if d else '') for n, d in rows) or 'empty')
                elif step['op'] == 'mods-clear-refused':
                    # a USB delete (Data RPC Clear through modsgate rm, which the write policy allows only
                    # for a ~T file this claim put) of a file in use: refused, the file listed at the same
                    # size after, and its `payload` line still in .status (drive-loader 0.12)
                    rel = step['folder'] + '/' + step['file']
                    path = '/mods/' + rel
                    held = dict(folder=step['folder'], files=[step['file']])

                    def size_of():
                        rc, out = self.modsgate(s, unit, tgt, log, 'ls', step['folder'])
                        if rc:
                            return rc, None
                        for line in out.splitlines():
                            w = line.rstrip().rsplit(' ', 1)
                            if len(w) == 2 and w[1].isdigit() and w[0] == step['file']:
                                return 0, int(w[1])
                        return 0, None
                    rc, before = size_of()
                    if rc or before is None:
                        return 1, 'fail mods-clear-refused: %s not listed before (%s): nothing sent\n' % (
                            path, 'ls exit %d' % rc if rc else 'not in /mods/%s' % step['folder'])
                    if path not in self.mods_in_use(s, unit, tgt, log, folder, held):
                        return 1, ('fail mods-clear-refused: %s has no payload line in /mods/.status, so it is not '
                                   'in use and a Clear would delete it: nothing sent\n' % path)
                    rc, out = self.modsgate(s, unit, tgt, log, 'rm', rel)
                    why = ' / '.join(l.strip() for l in out.splitlines()
                                     if l.strip().startswith(('REFUSED', 'refused')))
                    if rc == 3:
                        return 1, 'fail mods-clear-refused: the write policy refused the Clear of %s (%s)\n' % (
                            path, why)
                    if rc != 2 or 'in use' not in out:
                        return 1, ('fail mods-clear-refused: the Clear of %s was not refused as in use (modsgate rm '
                                   'exit %d%s)\n' % (path, rc, ': ' + why if why else ''))
                    rc, after = size_of()
                    if rc or after != before:
                        return 1, 'fail mods-clear-refused: %s after the refused Clear: %s, before %d bytes\n' % (
                            path, 'ls exit %d' % rc if rc else 'not listed' if after is None else '%d bytes' % after,
                            before)
                    if path not in self.mods_in_use(s, unit, tgt, log, folder, held):
                        return 1, ('fail mods-clear-refused: %s lost its payload line in /mods/.status after the '
                                   'Clear\n' % path)
                    said.append('ok mods-clear-refused %s: the Clear was refused (%s); still listed at %d bytes, '
                                'its payload line still in /mods/.status' % (path, why, after))
                elif step['op'] == 'mods-backup' and proto >= modsteps.READ_PROTOCOL:
                    # no route: READ of the loader's own names and of every listed entry (a read only).
                    # Partial: pointer folders, .new files and names over 31 bytes are not reachable.
                    dest = os.path.join(folder, 'mods-backup-%s' % time.strftime('%H%M%S'))
                    ents, why = self.telos_entries(s, unit, tgt, log)
                    if ents is None:
                        return 1, 'fail mods-backup: %s\n' % why
                    os.makedirs(dest, exist_ok=True)
                    index, total, n = [], 0, 0
                    head = ('# PARTIAL (TELOS protocol %d, no /mods route): the loader\'s own files and the listed '
                            'library entries only; pointer folders, .new files and names over 31 bytes are not '
                            'reachable\nname\tlisted\tread\tsha256\n' % proto)
                    for name in list(modsteps.READ_NAMES) + sorted(ents):
                        out_path = os.path.join(dest, name)
                        st, res = self.telos_read(s, unit, tgt, log, name, out_path, timeout=900)
                        listed = int(ents[name][3]) if name in ents else None
                        got = os.path.getsize(out_path) if st == 'OK' and os.path.isfile(out_path) else -1
                        index.append('%s\t%s\t%s\t%s' % (name, '-' if listed is None else listed,
                                                         got if got >= 0 else st, sha256(out_path) if got >= 0 else '-'))
                        bad = st is None or (st != 'OK' and (name in ents or name in ('.build', '.status'))) or \
                            (listed is not None and got != listed)
                        if bad:
                            with open(os.path.join(dest, 'INDEX.tsv'), 'w', encoding='utf-8') as fh:
                                fh.write(head + '\n'.join(index) + '\n')
                            return 1, 'fail mods-backup: %s READ %s, %d bytes of %s\n' % (
                                name, res, got, '-' if listed is None else listed)
                        if got >= 0:
                            total, n = total + got, n + 1
                    with open(os.path.join(dest, 'INDEX.tsv'), 'w', encoding='utf-8') as fh:
                        fh.write(head + '\n'.join(index) + '\n')
                    said.append('ok mods-backup (PARTIAL, TELOS protocol %d): %d files, %d bytes by READ into %s '
                                '(INDEX.tsv; %d listed entries; no pointer folders or .new files)'
                                % (proto, n, total, dest, len(ents)))
                elif step['op'] == 'mods-backup':
                    # every file below /mods, read through the route into mods-backup-HHMMSS (a read only)
                    dest = os.path.join(folder, 'mods-backup-%s' % time.strftime('%H%M%S'))
                    todo, files, total = [''], [], 0
                    while todo:
                        rel = todo.pop(0)
                        rc, out = self.modsgate(s, unit, tgt, log, *(['ls', rel] if rel else ['ls']))
                        if rc:
                            return 1, 'fail mods-backup: modsgate ls /mods/%s exit %d\n' % (rel, rc)
                        rows = []
                        for line in out.splitlines():
                            w = line.rstrip().rsplit(' ', 1)
                            if len(w) == 2 and w[1].isdigit() and w[0]:
                                rows.append(w)
                        if len(rows) >= MODS_LIST_TRUST:
                            return 1, 'fail mods-backup: /mods/%s lists %d rows, maybe cut\n' % (rel, len(rows))
                        for n, size in rows:
                            if n.endswith('/'):
                                if rel.count('/') < 3:
                                    todo.append((rel + '/' if rel else '') + n[:-1])
                            else:
                                files.append(((rel + '/' if rel else '') + n, int(size)))
                    os.makedirs(dest, exist_ok=True)
                    index = []
                    for rel, size in files:
                        out_path = os.path.join(dest, *rel.split('/'))
                        os.makedirs(os.path.dirname(out_path), exist_ok=True)
                        rc, _ = self.modsgate(s, unit, tgt, log, 'get', rel, '--out', out_path, timeout=900)
                        got = os.path.getsize(out_path) if os.path.isfile(out_path) else -1
                        index.append('%s\t%d\t%d\t%s' % (rel, size, got, sha256(out_path) if got >= 0 else '-'))
                        if rc or (got != size and not rel.startswith('.')):
                            with open(os.path.join(dest, 'INDEX.tsv'), 'w', encoding='utf-8') as fh:
                                fh.write('\n'.join(index) + '\n')
                            return 1, 'fail mods-backup: /mods/%s read exit %d, %d bytes of %d\n' % (rel, rc, got, size)
                        total += max(got, 0)
                    with open(os.path.join(dest, 'INDEX.tsv'), 'w', encoding='utf-8') as fh:
                        fh.write('path\tlisted\tread\tsha256\n' + '\n'.join(index) + '\n')
                    said.append('ok mods-backup: %d files, %d bytes from /mods into %s (INDEX.tsv)'
                                % (len(files), total, dest))
                elif step['op'] == 'telos':
                    rc, out = self.telos_step(s, unit, tgt, log, folder, step)
                    if rc:
                        return 1, out
                    said += out
                elif step['op'] == 'mods-plant-armed':
                    # modsgate plant-armed asks the write policy (.armed: its own path rule, no manifest
                    # entry) and uploads it; only a DL_TEST_ARMED route takes it. Then /mods listed.
                    rc, out = self.modsgate(s, unit, tgt, log, 'plant-armed', timeout=120)
                    why = ' / '.join(l.strip() for l in out.splitlines()
                                     if l.strip().startswith(('REFUSED', 'refused')))
                    if rc == 3:
                        return 1, 'fail mods-plant-armed: the write policy refused /mods/.armed (%s): nothing sent\n' % why
                    if rc == 2:
                        return 1, ('fail mods-plant-armed: the unit refused /mods/.armed (%s): the loader is not a '
                                   'DL_TEST_ARMED build (only such a build\'s route takes .armed; every other one '
                                   'refuses dot names)\n' % (why or 'modsgate exit 2'))
                    if rc:
                        return 1, 'fail mods-plant-armed: modsgate plant-armed exit %d%s\n' % (rc, ': ' + why if why else '')
                    rc, out = self.modsgate(s, unit, tgt, log, 'ls')
                    rows = mods_rows(out) if not rc else None
                    if rows is None or len(rows) >= MODS_LIST_TRUST or ('.armed', False) not in rows:
                        return 1, 'fail mods-plant-armed: /mods/.armed not shown planted (%s)\n' % (
                            'ls exit %d' % rc if rows is None else 'the listing may be cut (%d rows)' % len(rows)
                            if len(rows) >= MODS_LIST_TRUST else 'uploaded, but /mods does not list it')
                    s.mods_dots.add((unit, tgt))
                    said.append('ok mods-plant-armed: /mods/.armed planted and listed (the next boot with mods skips '
                                'them once and deletes it)')
                elif step['op'] == 'expect-mods-file' and proto >= modsteps.READ_PROTOCOL:
                    need = [p for p in step['paths'] if not p[1] and not p[3] and p[2] not in modsteps.READ_NAMES]
                    listed, why = (self.telos_entries(s, unit, tgt, log) if need else ({}, None))

                    def read(name):
                        st, _res = self.telos_read(s, unit, tgt, log, name, os.path.join(
                            folder, 'expect-mods-file-%s-%s.bin' % (re.sub(r'[^\w-]+', '_', name).strip('_'),
                                                                    time.strftime('%H%M%S'))))
                        return st
                    ok, lines = modsteps.expect_entries(step['paths'], None if listed is None else sorted(listed), read)
                    if not ok:
                        return 1, '\n'.join(lines + ['fail expect-mods-file (TELOS protocol %d%s)'
                                                     % (proto, ': ' + why if why else '')]) + '\n'
                    said += lines
                elif step['op'] == 'expect-mods-file':
                    def ls(rel):
                        rc, out = self.modsgate(s, unit, tgt, log, *(['ls', rel] if rel else ['ls']), timeout=120)
                        return mods_rows(out) if not rc else None
                    ok, lines, dot = modsteps.expect_files(step['paths'], ls, (unit, tgt) in s.mods_dots)
                    if not ok:
                        return 1, '\n'.join(lines + ['fail expect-mods-file']) + '\n'
                    if dot:
                        s.mods_dots.add((unit, tgt))
                    said += lines
                elif step['op'] in ('expect-mods', 'expect-status'):
                    got = os.path.join(folder, 'mods-status-%s.txt' % time.strftime('%H%M%S'))
                    rc = self.mods_get(s, unit, tgt, log, '.status', got, proto)
                    if rc or not os.path.isfile(got):
                        return 1, 'fail %s: /mods/.status not read (%s)\n' % (
                            step['op'], 'TELOS READ, protocol %d' % proto if proto >= modsteps.READ_PROTOCOL
                            else 'exit %d' % rc)
                    with open(got, encoding='latin-1') as fh:     # the route's names are latin-1
                        text = fh.read()
                    if step['op'] == 'expect-status':
                        ok, lines = modsteps.expect_status(text, step['texts'])
                    else:
                        ok, lines = modsteps.expect(text, step['n'], step['ids'], step.get('others_refused'))
                    if not ok:
                        return 1, '\n'.join(lines + ['fail %s (%s)' % (step['op'], got)]) + '\n'
                    said += lines
                else:
                    return 1, 'fail %s: elkbench has no runner for this mods step\n' % step['op']
                return 0, '\n'.join(said) + '\n'
            finally:
                with open(os.path.join(folder, 'mods-steps.log'), 'a', encoding='utf-8') as fh:
                    fh.write('\n'.join(log) + '\n')
        run.__name__ = line.split('#')[0].strip()[:60]
        return run

    def start_stage(self, s, unit, st, job):
        """A stage building built-in start `st` on this session's fresh emulator (start_steps)."""
        work = os.path.join(s.folder(unit), 'emulator', 'start-%s-%s' % (st, job.id))

        def build(rc, out):
            why = self.start_steps(s, unit, dict(start=st, start_chain=start_chain(unit, st)),
                                   self.emu_port(s, unit), work, 20)
            if why:
                return 1, 'fail: %s\n' % why
            self.note_emu(s, unit, 'built-in start %s' % st, False)
            return 0, 'ok built-in start %s built (%s)\n' % (st, work)
        build.__name__ = 'build start %s' % st
        return build

    def wait_by_hand(self, job, flag):
        """A stage's wait for something done by hand: until listen_done, or cancel, removes the listen
        file. -> whether it was cancelled."""
        write_json(job.listen_file, dict(flag, since=time.time(), stage=True))
        while os.path.exists(job.listen_file):
            time.sleep(0.5)
        return bool(job.cancelled)

    def power_cycle_stage(self, s, unit, job, tgt, n, of):
        """A stage for the plan's power cycle n (of `of`)."""
        if tgt == 'emulator':
            def cycle(rc, out):
                return self.power_cycle(s, unit)
        else:
            def cycle(rc, out):
                what = POWER_CYCLE_HAND % (unit, ' (%d of %d)' % (n, of) if of > 1 else '')
                if self.wait_by_hand(job, {'what': what, 'power_cycle': True}):
                    return 1, 'cancelled at the power cycle by hand\n'
                return 0, 'ok power-cycle by hand: %s said it is done\n' % PERSON
        cycle.__name__ = 'power cycle %d%s' % (n, ' (emulator: power-off save, cold boot)' if tgt == 'emulator'
                                               else ' (by hand, waits for the person)')
        return cycle

    def replug_stage(self, s, unit, job, tgt, n, of):
        """A stage for the plan's USB replug n (of `of`). The part before it has ended, and with
        it its runner process, so the unit's MIDI port is closed. On the unit, the run waits until
        the person has replugged the USB cable by hand and said so (listen_done), then for the
        unit's port to answer a ping (a fresh runner process each try, under the claim, up to
        REPLUG_WAIT s); the next part opens its own connection. In the emulator there is no
        replug: the same emulator, not restarted, must still answer, and the next part
        reconnects to it."""
        if tgt == 'emulator':
            def plug(rc, out):
                addr = self.emu_port(s, unit)
                if not self.wait_for_os(addr, 10):
                    return 1, 'fail: replug-usb: the emulator did not answer at %s\n' % addr
                return 0, ('ok replug-usb: not tested in the emulator (no USB detach): reconnecting to the same '
                           'emulator at %s, not restarted\n' % addr)
        else:
            def plug(rc, out):
                what = REPLUG_HAND % (unit, ' (%d of %d)' % (n, of) if of > 1 else '')
                if self.wait_by_hand(job, {'what': what, 'replug_usb': True}):
                    return 1, 'cancelled at the USB replug by hand\n'
                ok, said = self.ping_after_replug(s, unit)
                if not ok:
                    return 1, ('fail: replug-usb: %s said it is done, but the %s did not answer a ping within '
                               '%d s (%s)\n' % (PERSON, unit, REPLUG_WAIT, said))
                return 0, 'ok replug-usb by hand: %s said it is done; the %s answered a ping again (%s)\n' % (
                    PERSON, unit, said)
        plug.__name__ = 'USB replug %d%s' % (n, ' (emulator: not tested, same emulator)' if tgt == 'emulator'
                                             else ' (by hand, waits for the person)')
        return plug

    def ping_after_replug(self, s, unit, wait=None):
        """After a USB replug by hand: ping the unit on its port, each try a new runner process
        under the claim (a port that has not come back yet fails to open), until it answers or
        `wait` (REPLUG_WAIT) s have passed. -> (answered, what the last try said)."""
        end, k, last = time.time() + (REPLUG_WAIT if wait is None else wait), 0, 'no try'
        cmd = [sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, RUNNER, '--port', UNITS[unit]['port'],
               '--quiet', 'do', 'ping']
        t0 = time.time()
        while True:
            k += 1
            try:
                r = subprocess.run(cmd, cwd=ANALOGHEALTH, env=dict(s.env()), capture_output=True, text=True,
                                   encoding='utf-8', errors='replace', timeout=60, **NOWIN)
                said = ((r.stdout or '') + (r.stderr or '')).strip().splitlines()
                last = (said[-1] if said else 'exit %d' % r.returncode)[:200]
                if r.returncode == 0:
                    return True, 'after %.0f s, try %d' % (time.time() - t0, k)
            except subprocess.TimeoutExpired:
                last = 'the ping did not end within 60 s'
            if time.time() >= end:
                return False, '%d tries, last: %s' % (k, last)
            time.sleep(2)

    def t_run_plan(self, s, a):
        tgt = self.target(a.get('target'))
        if a.get('second_try') and tgt != 'hardware':
            raise Refused('second_try is for a unit run under a go: an emulator run is free to repeat')
        info = self.plan_info(a.get('plan', ''))
        unit = info['unit']
        job = Job(s, 'plan', unit, tgt, 'plan ' + info['name'])
        job.plan_info = info
        if a.get('fail_on_purpose'):
            job.fail_section = a['fail_on_purpose'].strip().strip('[]')
            job.fail_at = self.fail_on_purpose(info, job.fail_section, a)
        cycles = info['power_cycles']
        # in parts, elkbench's own steps between (runtime-start / runtime-wait too: the runner knows none of them)
        staged = bool(cycles or info['replugs'] or info['usb_audio'] or info['mods_steps'] or info.get('runtime')
                      or info.get('owner_clear'))
        st, want = (a.get('start') or '').strip().lower() or None, None
        snap = None                         # the setup snapshot an emulator run resumes or saves
        # A plan with start = START and power-cycle, replug, usb-audio or mods steps: batches do not
        # run those steps, so its own pass comes from here. With build, a fresh emulator builds its
        # start first (as a gate batch would), then the plan runs in its parts, and the pass is
        # recorded as from that built-in start. The gate batch runs only its start runs.
        own = info.get('home') if staged and tgt == 'emulator' and not st and not info['emulator'] else None
        if own and not a.get('build'):
            raise Refused('%s has start = %s: its own run builds that start on a fresh emulator first: give build'
                          % (info['name'], own))
        if st:
            # A start run outside a gate batch (proposal A): batches do not run power-cycle or mods
            # steps, so a plan with them gets its start runs here. With build, a fresh emulator
            # builds the start and runs the plan; without, the plan runs on the emulator a start
            # run of the same start left (a sequence such as M1, the base over itself, M2).
            if tgt != 'emulator':
                raise Refused('start is for emulator runs: a start run is part of the gate')
            if info['emulator']:
                raise Refused('this is an emulator plan: start runs are of hardware plans')
            want = starts_needed(info)
            if st not in want:
                raise Refused('%s needs no run from start %s (its go needs: %s)' % (
                    info['name'], st, ', '.join(sorted(want)) or 'none'))
            if info.get('home'):
                raise Refused('%s has start = %s: a gate batch runs it' % (info['name'], info['home']))
            if a.get('record_refs'):
                raise Refused('references are recorded in a plain emulator run, not a start run')
            if not a.get('build'):
                e = self.emulators.get((s.sid, unit)) or {}
                if e.get('from_start') != st or not e.get('proc') or e['proc'].poll() is not None:
                    raise Refused('no emulator of this session built from start %s is running: give build, '
                                  'so a fresh emulator builds the start first' % st)
                if any(h['taints'] for h in e.get('history') or []):
                    raise Refused('the emulator built from start %s has since run steps outside any gated plan: '
                                  'give build to start again' % st)
        if a.get('handover'):
            why = handover_refusal(tgt) or (None if can_pause(unit) else
                                            'the %s runner cannot pause: its plans stop at their first failure' % unit)
            if not why and (st or a.get('record_refs')):
                why = 'handover is for a plain run: a start run is judged by where it stops, and references are ' \
                      'recorded, not compared'
            if why:
                raise Refused(why)
            job.handover_on = tgt == 'emulator'
        if tgt == 'hardware':
            if info['emulator']:
                raise Refused('this is an emulator plan; give the hardware plan')
            if info.get('runtime'):
                raise Refused('this plan has runtime-start steps: a scripted runtime runs in the emulator only')
            if a.get('record_refs'):
                raise Refused('references are recorded in the emulator only')
            why = sections_refusal(info)
            if why:
                raise Refused(why)
            self.check_hardware(s, [unit], restore=bool(info['flash']) and self.rests(unit, info['flash_sha']), run=True)
            ep = self.plan_pass(info)
            if not ep:
                raise Refused('no passing emulator run of these steps, refs and OS file: run_plan '
                              'target emulator first')
            if info['flash']:
                self.check_owner_not_cleared(unit, 'plan %s (it flashes)' % info['name'])
                self.check_telos_before_stock(s, unit, info['flash_sha'], 'plan %s (it flashes)' % info['name'],
                                              a.get('accept_stock_cleared'))
            if info.get('owner_clear'):     # go scope: the clear stage checks the store against the pass
                info['owner_role'] = ep.get('owner_start') or 'cleared'
                info['go'] = a.get('approval')
            left = s.os_left.get(unit)
            if info['os_sha'] and left and (len(left) < 3 or left[2] != info['os_sha']):
                raise Refused('this plan runs on %s (os =), and this session left %s on %s: stop and check '
                              'the run\'s order' % (os.path.basename(info['os_file']), left[0], unit))
            self.check_connected(unit, tgt)
            din = self.din_args(s, unit, tgt, [l for _, ls in info['steps'] for l in ls])
            item = ('plan', info['key'])
            allowed = self.go_hands_over(a.get('approval'), item)
            if a.get('handover') and not allowed:
                raise Refused('this go has no handover line: ask for it with approve_plan handover true, or run '
                              'without handover')
            job.handover_on = allowed and a.get('handover') is not False and not handover_refusal(tgt)
            job.nonce, job.began = (elklock.holder(unit) or {}).get('nonce'), self.unit_left(s, unit)
            again = self.second_plan(s, a.get('approval'), item, info, ep) if a.get('second_try') else None
            if again and not info['flash']:       # a flash that sent nothing was the plan's first step
                ok, cleared = self.empty_test_slots(s, unit, 'second-try')
                s.done.setdefault(unit, []).append('test slots %s before a second try' % (
                    'emptied' if ok else 'NOT ALL EMPTIED'))
                if not ok:
                    raise Refused('no second try yet: the test slots are not empty: ' + '; '.join(cleared))
            if again:
                self.take_second(again, job, a.get('approval'))
            else:
                job.go_item = self.use_approval(s, a.get('approval'), item, 'plan ' + info['name'])
                job.token = a.get('approval')
            try:
                port = self.hold_din(din, self.busy_port(unit, tgt, 'plan %s' % info['name']),
                                     then=lambda: self.din_settle(s, unit))
            except Refused:
                if again:
                    self.give_back_second(again)
                else:
                    self.give_back(a.get('approval'), item)
                raise
            if info['flash']:                   # its flash log is testplan's: the quiet time goes here
                self.log_line({'session': s.sid, 'job': job.id,
                               'flash_starts': flash_start_line(job, self.port_lock(unit, tgt))})
            # A plan that flashes needs `emulator-run` for testplan's gate: the recorded pass.
            plan = self.twin(info, False, s.sid, emulator_run=ep['run_dir']) \
                if info['flash'] and ep.get('run_dir') else info['path']
            cmd = self.plan_stages(s, info, job, tgt, info['steps']) if staged else [
                sys.executable, ELKLOCK, 'run'] + self.lock_devs(unit, din) + [
                '--', sys.executable, RUNNER] + port_args(unit) + din + ['--quiet', 'run', plan]
            if info['flash']:
                self.restore_before_flash(s, unit, info['flash'])
                if not staged and SECOND_TRY_ON_UNITS and (again or job.go_item or {}).get('second_try'):
                    cmd = [self.plan_flash_stage(s, info, job, cmd)]
            started = []
        else:
            if cycles and UNITS[unit].get('emulator') == 'digiemu':
                if not self.digiemu_has_power_off():
                    raise Refused('this plan has power-cycle steps, and tools.digiemu\'s usbrun has no '
                                  '--power-off (the Digitone\'s power-off save)')
            elif cycles:
                need(ANALOG_EMU, 'analog_emu', 'the analog-emu emulators')
                if not self.emu_has_power_off(unit):
                    raise Refused('this plan has power-cycle steps, and this analog-emu %s has no --power-off '
                                  '(tools.analog_emu needs a build with the power-off save)' % UNITS[unit]['emu_exe'])
            if info['din'] and not self.emu_has_din(unit):
                raise Refused(self.no_emu_din(unit))
            timing = emu_timing(unit, a, info['settings'])
            if not a.get('build'):          # the running emulator: it must have started with this timing
                e = self.emulators.get((s.sid, unit)) or {}
                if e and not timing_same(timing, e.get('timing')):
                    raise Refused('this run asks for %s, and the session\'s emulator runs with %s: give build'
                                  % (timing_label(timing), timing_label(e.get('timing'))))
            snap = None if st or own else self.setup_snapshot(s, info, dict(a, _timing=timing and timing['mode'] != 'off'))
            if a.get('build'):              # a fresh emulator: no /mods/active saved on it yet
                s.mods_saved.pop((unit, 'emulator'), None)
                try:                        # nor an owner store cleared on it
                    os.remove(self.owner_state(s, unit, 'emulator'))
                except OSError:
                    pass
            addr, started = self.emu_ready(s, unit, a.get('build'), snap and snap['live'], bool(cycles),
                                           bool(info['usb_audio']),
                                           {'call': {k: a[k] for k in TIMING_OPTS if a.get(k) is not None},
                                            'plan': info['settings']})
            timing = (self.emulators.get((s.sid, unit)) or {}).get('timing') if a.get('build') else timing
            if a.get('build'):
                (self.emulators.get((s.sid, unit)) or {})['from_start'] = st or own
            if snap and snap.get('digi'):           # digiemu says at its start whether it had it stored
                snap['have'] = bool((self.emulators.get((s.sid, unit)) or {}).get('resumed'))
            booted = (self.emulators.get((s.sid, unit)) or {}).get('sha')
            if info['os_sha'] and booted != info['os_sha']:
                raise Refused('this plan runs on %s (os =), and the emulator runs %s: start it on that file '
                              '(build)' % (os.path.basename(info['os_file']),
                                           (self.emulators.get((s.sid, unit)) or {}).get('build') or 'an unknown OS'))
            din = self.din_args(s, unit, tgt, [l for _, ls in info['steps'] for l in ls])
            port = self.busy_port('%s@%s' % (unit, addr), tgt, 'plan %s' % info['name'])
            emu = self.emulators.get((s.sid, unit)) or {}
            if info['flash'] and emu.get('firmware'):  # digiemu reboots from the file the flash was written from
                shutil.copyfile(info['flash'], os.path.join(emu['firmware'], os.path.basename(info['flash'])))
            began = 'a fresh emulator' if a.get('build') else 'the session\'s running emulator, as earlier calls left it'
            before = list((self.emulators.get((s.sid, unit)) or {}).get('history') or [])
            if snap:
                began = 'a setup snapshot' if snap['have'] else began
                cmd = self.snapshot_stages(s, info, snap, addr, started, din, job)
            elif staged:
                cmd = self.plan_stages(s, info, job, tgt, info['steps'], bool(a.get('record_refs')))
            else:
                plan = info['path'] if info['emulator'] else self.twin(info, bool(a.get('record_refs')), s.sid)
                cmd = [sys.executable, RUNNER, '--port', addr] + din + ['--quiet', 'run', plan]
            if guards_projects(unit):
                cmd = self.guard_projects(info, (lambda: self.emu_port(s, unit)) if staged else addr, cmd, os.path.join(
                    s.folder(unit), 'projects-%s' % time.strftime('%H%M%S')))
            if (st or own) and a.get('build') and unit_starts(unit).get(st or own):
                # the start first, on this fresh emulator (outside the project guard: building a
                # start writes projects, as a gate batch's start does before its run)
                cmd = [self.start_stage(s, unit, st or own, job)] + (
                    list(cmd) if cmd and (isinstance(cmd[0], (list, tuple)) or callable(cmd[0])) else [cmd])
            if st or own:
                began = 'built-in start %s' % (st or own) if unit_starts(unit).get(st or own) else 'a fresh emulator'
            if timing and timing['gate']:
                stages = list(cmd) if cmd and (isinstance(cmd[0], (list, tuple)) or callable(cmd[0])) else [cmd]
                cmd = stages + [self.cpu_gate_stage(s, unit, info, timing, job)]
        record = not info['emulator'] or info['settings'].get('record-refs', 'no') != 'yes'
        record = record and not a.get('record_refs') and not job.fail_at
        tainted = [h['what'] for h in before if h['taints']] if tgt == 'emulator' else []
        # a failure is typed from the job log and, for a plan's flash, the flasher log in its run folder
        job.failure_ctx = {'kind': None, 'flash_log': None,
                           'expected_os': (info['settings'].get('flash-os') or flash_expected_os(info['flash']))
                           if info['flash'] else None}
        booted = None if tgt == 'hardware' else booted
        fresh_card = tgt == 'emulator' and bool((self.emulators.get((s.sid, unit)) or {}).get('card_clean'))

        def done(job, rc, out):
            lines = [l.strip() for l in out.splitlines() if l.strip()]
            # one verdict line per part a plan with power-cycle runs in, else one
            ms = [re.search(r' - (.+)$', l) for l in lines if handover.VERDICT.search(l)]
            run_dirs = [m.group(1).strip() for m in ms if m]
            run_dir = job.run_dir = run_dirs[-1] if run_dirs else None
            summs = [read_json(os.path.join(d, 'summary.json'), {}) for d in run_dirs]
            summ = summs[-1] if summs else {}
            # the (last) part that ran the plan's flash: its run folder holds the flasher's log
            fpart = next((i for i, x in reversed(list(enumerate(summs)))
                          if any(st.get('step') == 'flash' for st in x.get('steps') or [])), None)
            if fpart is not None:
                job.failure_ctx['flash_log'] = lambda: read_from(os.path.join(run_dirs[fpart], 'elkflash.log'))
            # a snapshot run's parts are those of the steps after the setup (setup_then_save adds
            # no verdict line on a pass): counted on the whole plan, a rest that starts with a
            # stage step has one part fewer and its pass would read as a fail
            ran = info['steps'][info['setup']:] if snap else info['steps']
            parts = sum(1 for p in stage_parts(plansections.before_cleanup(ran)) if p) + sum(
                1 for sec in plansections.of(ran, 'always') for p in stage_parts([sec]) if p) if staged else 1
            ok = rc == 0 and len(summs) >= parts and all(x.get('pass') for x in summs)
            handed = handover.has(summs)           # such a run vouches for nothing, whatever its end
            recovered = not ok and handover.recovered(rc, summs, parts)
            # a plan's flash that failed: what is on it now. The plan stays failed: its steps did not run.
            # Before the state is set: `status` waits for the end, and until then no claim may go
            after = job.flash_after       # a stage of the run has looked already
            if after:
                job.failure_ctx['after_flash'] = after
            elif fpart is not None and info['flash'] and not job.cancelled and \
                    plan_flash_booked(summs[fpart], run_dirs[fpart]) in ('failed', 'stalled'):
                after = self.after_flash(
                    s, unit, tgt, unit_where(unit) if tgt == 'hardware' else where_args(addr), info['flash'],
                    os.path.join(run_dirs[fpart], 'elkflash.log'), 0, job,
                    cycled=bool((summs[fpart].get('stall') or {}).get('cycled')))
                job.failure_ctx['after_flash'] = after
            job.state = 'cancelled' if job.cancelled else 'pass' if ok else 'recovered' if recovered else 'fail'
            if handed:
                rec = next((x['failure'] for x in reversed(summs) if x.get('failure')), None)
                job.failure_ctx['record'] = rec
                if rec and recovered:
                    job.failure, job.failure_line = rec, failure_line(rec)
            elif plansections.used(info['steps']):    # the runner typed the first one before any cleanup
                job.failure_ctx['record'] = next((x['failure'] for x in summs if x.get('failure')), None)
            halfway = list(job.cleanup)       # between its parts: no summary has it
            job.cleanup += [c for x in summs for c in x.get('cleanup') or [] if c.get('result') == 'failed']
            kept = [l for l in lines if not l.startswith(('claimed', 'already yours', 'last handoff',
                                                          'released', 'not yours', '  os:', 'os:'))]
            # Verdict line, then only what did not pass: a cap on all lines once cut off the
            # FAIL line of a long plan. Passing steps become a count; the first failure's
            # screen-diff picture (+ lit only now, - lit only in the reference) stays, up to
            # 12 rows, as reading it costs less than opening the diff PNG.
            for d in run_dirs:                                    # the evidence line names them
                kept = [l[:-len(' - ' + d)] if l.endswith(' - ' + d) and handover.VERDICT.search(l)
                        else l for l in kept]
            oks = sum(l.startswith('ok ') for l in kept[1:])
            art = lambda l: re.fullmatch(r'[-+#.]+( \(saved .*)?', l)
            rest = [l for l in kept[1:] if not l.startswith('ok ') and not art(l)]
            pic = [l for l in kept[1:] if art(l)]
            pic = pic[:12] + (['(%d more rows)' % (len(pic) - 12)] if len(pic) > 12 else [])
            tale = [l for l in rest if l.startswith(('handover ', 'repeated by elkbench, ', 'not handed over: ',
                                                          'cleanup [', 'independent ['))]
            rest = [l for l in rest if l not in tale]
            job.lines = kept[:1] + (['%d step(s) ok' % oks] if oks else []) + rest[:12] + pic + tale
            job.lines += screen_wait_lines(summs)
            job.lines.append('evidence: %s' % (', '.join(run_dirs) or job.log))
            for d in run_dirs:
                job.lines.append('log: %s' % os.path.join(d, 'log.txt'))
                shots = run_files(d)
                if shots:
                    job.lines.append('shots: ' + ', '.join(shots))
            if cycles:
                job.lines += [('power cycled here (power-off save, cold boot on its card): ' if tgt == 'emulator'
                               else 'power cycled by hand: ') + c for c in cycles]
            if tgt == 'hardware':                     # the emulator's are among the hand steps below
                job.lines += ['USB replugged by hand (then pinged): ' + r for r in info['replugs']]
                job.lines += ['USB audio played by hand: ' + r for r in info['usb_audio']]
            if tgt == 'emulator':
                e_t = (self.emulators.get((s.sid, unit)) or {}).get('timing')
                if e_t:
                    job.lines.append(timing_label(e_t) + ('' if e_t['gate'] else '; CPU gate off'))
                gate = getattr(job, 'cpu_gate', None)
                if gate:
                    for l in (gate.get('info'), gate['line']):
                        if l and l not in job.lines:
                            job.lines.append(l)
                    ok = ok and gate['verdict'] in ('pass', 'risk')
                    recovered = recovered and gate['verdict'] in ('pass', 'risk')
                    job.state = 'pass' if ok else 'recovered' if recovered else 'fail'
                job.lines += ['not tested here (skipped in the emulator): ' + h for h in hand_steps(info['steps'])]
                job.lines += ['short here (%g s in the emulator, in full on the unit): %s' % (AUDIO_WAIT_EMULATOR, w)
                              for w in info['audio_waits']]
            word = 'CANCELLED' if job.cancelled else 'PASS' if ok else handover.RECOVERED if recovered else 'FAIL'
            if job.second_of and not job.cancelled:
                word = secondtry.PASSED if ok else secondtry.FAILED if word == 'FAIL' else word + ' ON THE SECOND TRY'
            verdict = '%s %s (%s)' % (info['name'], word, run_dir or job.log)
            if job.second_of:
                verdict += ', ' + secondtry.first_line(job.second_of)
            if job.went_on:
                verdict += ', its flash settled late'
                job.lines.insert(1, job.went_on)
            sections = plansections.story(summs + [{'cleanup': halfway}])
            if sections:
                verdict += '; ' + sections
            if handed:
                verdict += ': ' + handover.story(summs)
                job.handovers = {'verdict': word, 'story': handover.story(summs),
                                 'handovers': [h for x in summs for h in x.get('handovers') or []],
                                 'repeated_reads': [r for x in summs for r in x.get('repeated_reads') or []]}
                job.lines.append('verdict: %s; it counts as no pass: not for a gate, a start or a go' % word)
                if any(h.get('steps') for h in job.handovers['handovers']):
                    job.lines.append(handover.KEYS_NOTE)
                left = s.os_left.get(unit) or ()
                try:
                    job.lines += self.repeat_offenders(
                        job, info, handover.marks(summs), booted if tgt == 'emulator' else
                        info['flash_sha'] or info['os_sha'] or (left[2] if len(left) > 2 else None))
                except Exception as e:            # noqa: BLE001 - the run's own records below matter more
                    job.lines.append('not compared with earlier recoveries: %s: %s' % (type(e).__name__, e))
            if job.fail_at and not job.cancelled:
                job.lines.append(self.note_cleanup(job, info, summs, halfway, booted))
            if after:
                job.lines.insert(1, after['line'])
            runs_it = bool(after and (after.get('read') or {}).get('proven'))
            if tgt == 'emulator' and (runs_it or any(x.get('flash_sha256') for x in summs)):
                e = self.emulators.get((s.sid, unit)) or {}      # it runs the plan's flash now
                if e.get('flashed'):
                    write_json(e['flashed'], {'image': os.path.basename(info['flash']), 'sha': info['flash_sha']})
                    e['build'] = os.path.basename(info['flash'])
                    boot_from_flash(e)
                if e:
                    e['sha'] = info['flash_sha']
            if tgt == 'hardware':
                s.done.setdefault(unit, []).append('plan ' + verdict)
                how = plan_flash_booked(summs[fpart], run_dirs[fpart]) if info['flash'] and fpart is not None \
                    else None
                if how:                     # as the flash tool books it
                    prev = (os.path.basename(info['os_file']), self.is_stock(unit, info['os_sha']), info['os_sha']) \
                        if info['os_sha'] else self.os_before(s, unit)
                    self.book_flash_os(s, unit, info['flash'], summs[fpart].get('flash_sha256') or info['flash_sha'],
                                       how, after, prev)
                elif job.cancelled and info['flash']:
                    # cancelled at a step after the flash, which the runner had checked (a failed one ends
                    # the plan there); ended with it, the runner wrote no summary
                    self.book_flash_os(s, unit, info['flash'], info['flash_sha'], 'ok')
                if info['flash'] and (run_dirs or rc >= 0 and 'Traceback' not in out):   # else its flash is not known
                    self.sync_restore(s, unit)
            else:
                self.note_emu(s, unit, ('emulator plan ' if info['emulator'] else 'plan ') + info['name'],
                              info['emulator'] and info['writes'] or any(x.get('handovers') for x in summs))
            if tgt == 'hardware':
                pass
            elif st:
                ok_st, line = start_run_verdict(want[st], ok, summs)
                if handed:
                    ok_st, line = False, 'the run needed a handover'
                e = self.emulators.get((s.sid, unit)) or {}
                if ok_st and not any(h['taints'] for h in e.get('history') or []):
                    self.record_start(info['key'], booted, st, {
                        'plan': info['path'], 'expect': want[st], 'ok': True, 'line': line, 'run_dir': run_dir,
                        'via': 'run_plan start %s' % st, 'after': [h['what'] for h in before]})
                    job.lines.append('recorded as the run from start %s (%s)' % (st, line))
                else:
                    job.lines.append('not recorded as the run from start %s: %s' % (st, line if not ok_st else
                                     'the emulator ran steps outside any gated plan'))
                # as a start run, it went as expected: the job passes when the start run is recorded
                job.state = 'pass' if ok_st else 'fail'
            elif ok and record and own and began != 'built-in start %s' % own:
                job.lines.append('not recorded as the emulator pass: built-in start %s is not set up on this PC'
                                 % own)
            elif ok and record and not own and (self.emulators.get((s.sid, unit)) or {}).get('from_start'):
                fs = self.emulators[(s.sid, unit)]['from_start']
                job.lines.append('not recorded as the emulator pass: this emulator was built from start %s; '
                                 'give start = %s to record this plan\'s run from it, or build for a plain pass'
                                 % (fs, fs))
            elif ok and record and info.get('home') and not own:
                job.lines.append('not recorded as the emulator pass: the plan starts from built-in start %s '
                                 '(start = %s), which a gate batch builds; run it with batch gate true'
                                 % (info['home'], info['home']))
            elif ok and record and tainted:
                # proposal B.3: a pass may not stand on state an ungated step wrote
                job.lines.append('not recorded as the emulator pass: it ran after %s, which wrote state outside '
                                 'any gated plan; boot a fresh emulator (build) or use a gate batch'
                                 % ', '.join(tainted))
            elif ok and record:
                self.record_pass(info['key'], dict({'plan': info['path'], 'run_dir': run_dir, 'unit': unit,
                                                    'start': began, 'os': booted,
                                                    'after': [h['what'] for h in before]},
                                                   **({'owner_protocol': s.owner_seen.get((unit, 'emulator')),
                                                       'owner_start': (s.owner_run.get((unit, 'emulator')) or {}).get('start'),
                                                       'owner_cleared_by': (s.owner_run.get((unit, 'emulator')) or {}).get('cleared_by'),
                                                       'owner_put_back': bool(info.get('owner_putback'))}
                                                      if info.get('owner_clear') else {}),
                                                   **({'run_dirs': run_dirs} if cycles or info['replugs'] else {}),
                                                   **({'power_cycles': len(cycles)} if cycles else {}),
                                                   **({'replugs': len(info['replugs'])} if info['replugs'] else {})))
                if info['flash_sha'] and booted:
                    self.record_pass(flash_key(unit, info['flash_sha'], booted),
                                     {'image': info['flash'], 'unit': unit, 'run_dir': run_dir, 'over': booted})
                job.lines.append('recorded as the emulator pass for this plan')
                if info['flash_sha'] and booted:
                    self.record_fixed(unit, info['key'], info['flash_sha'], booted, {
                        'plan': info['path'], 'run_dir': run_dir, 'unit': unit, 'over': booted,
                        'via': 'run_plan'}, began == 'a fresh emulator' and not before and fresh_card, job.lines)
            elif ok:
                job.lines.append('references recorded; run again without record_refs for the pass')

        if info.get('owner_clear'):
            plain = done

            def done(job, rc, out):
                # go scope (decided 2026-12-20): no put-back at a plan's end, in the emulator or on the unit,
                # passed or failed; the go's owner-mods put-back step or release puts the store back
                plain(job, rc, out)
                rec = ownerclear.pending(self.owner_state(s, unit, tgt))
                if rec:
                    job.lines.append('the owner store stays cleared for the go (by %s, backup %s): %s' % (
                        rec.get('plan') or '?', os.path.dirname(rec.get('manifest') or '?'),
                        'release puts it back' if tgt == 'hardware' else
                        'the chain\'s next owner-mods plan on this emulator finds it so'))

        return started + self.start(job, cmd, ANALOGHEALTH, done, port)

    def cpu_gate_stage(self, s, unit, info, timing, job):
        """The CPU gate after an emulator run with timing on, as a stage (rc, out) -> (rc, out) that
        runs once the plan has passed: after cpu_quiet s with nothing sent, cpu_readings analoghealth
        stats of its own, cpu_gap s apart, from second cpu_settle on, on the emulator as the plan left
        it (waiting for the boot to settle when the plan ended earlier). Only those are judged; the
        plan's own readings from cpu_settle on are listed. Fails at cpu_fail % or more, when nothing
        could be read, and (stream on) when the OS running now never switched to the stream; passes
        with a risk line above cpu_warn %."""
        def gate(rc, out):
            ends_on = info['flash'] or info.get('os_file')
            if ends_on and os.path.isfile(ends_on) and any(
                    os.path.exists(p) and sha256(p) == sha256(ends_on)
                    for p in UNITS[unit].get('stock', []) + UNITS[unit].get('no_stats', [])):
                line = ('cpu gate: not taken, the plan leaves the emulator on %s (stock / no_stats: no analoghealth)'
                        % os.path.basename(ends_on))
                job.cpu_gate = dict(verdict='pass', readings=[], line=line)
                return 0, line + '\n'
            # the plan's own stats are shown, not judged: they may be taken under load (notes
            # playing) or, in a flash plan, on the OS before the flash
            plan_r = []
            for d in re.findall(r': (?:PASS|PASS AFTER RECOVERY|FAIL) \(.* - (.+)$', out, re.M):
                try:
                    with open(os.path.join(d.strip(), 'log.txt'), encoding='utf-8', errors='replace') as fh:
                        plan_r += stats_readings(fh.read(), timing['settle'])
                except OSError:
                    pass
            info_line = ('cpu gate: the plan\'s own readings (not judged): %s' % ', '.join(
                's%d %.1f/%.1f' % r for r in plan_r)) if plan_r else None
            if timing['stream']:
                # the stream must be on in the OS that runs now: after an upgrade's reboot (a
                # flash in the plan) analog-emu switches again; without that the CPU reads ~14 low
                e = self.emulators.get((s.sid, unit)) or {}
                try:
                    with open(e.get('log') or '', encoding='utf-8', errors='replace') as fh:
                        text = fh.read()
                except OSError:
                    text = ''
                if STREAM_MARK not in text[text.rfind('reset: booting'):] if 'reset: booting' in text \
                        else STREAM_MARK not in text:
                    line = ('cpu gate: FAIL, not read: no Overbridge stream in the OS the emulator runs now '
                            '(no "%s" line after its last boot in %s)' % (STREAM_MARK, e.get('log')))
                    job.cpu_gate = dict(verdict='not read', readings=[], line=line)
                    return 1, '\n'.join(filter(None, [info_line, line])) + '\n'
            own, misses, said = [], 0, []
            slow = 3 if timing['mode'] == 'exact' else 1
            # nothing sent for cpu_quiet s first: the run's last steps and elkbench's saved-project
            # check after it load the CPU (a project listing read 100 % at the next stats in C11N's
            # end-to-end run), and the gate is about the idle margin
            time.sleep(timing['quiet'] * slow)
            deadline = time.time() + (timing['settle'] + timing['readings'] * (timing['gap'] + 5) + 120) * slow
            while len(own) < timing['readings'] and time.time() < deadline and misses < 3:
                try:
                    r = subprocess.run([sys.executable, RUNNER, '--port', self.emu_port(s, unit), 'do', 'stats'],
                                       cwd=ANALOGHEALTH, env=s.env(), capture_output=True, text=True,
                                       encoding='utf-8', errors='replace', timeout=60, **NOWIN)
                    got = stats_readings(r.stdout)
                except (subprocess.TimeoutExpired, Refused) as e:
                    got, r = [], None
                    said.append(str(e))
                if not got:
                    misses += 1
                    said.append(((r.stdout + r.stderr).strip().splitlines() or ['no output'])[-1] if r else '')
                    time.sleep(2)
                    continue
                misses = 0
                if got[-1][0] < timing['settle']:
                    time.sleep(min(timing['settle'] - got[-1][0], 30))
                    continue
                own.append(got[-1])
                time.sleep(timing['gap'])
            verdict, line = cpu_verdict(own, timing['warn'], timing['fail'])
            if verdict == 'not read' and said:
                line += '; stats said: %s' % said[-1][:200]
            job.cpu_gate = dict(verdict=verdict, readings=own, plan_readings=plan_r, line=line, info=info_line)
            return (0 if verdict in ('pass', 'risk') else 1), '\n'.join(filter(None, [info_line, line])) + '\n'
        gate.__name__ = 'cpu-gate'
        return gate

    def t_flash(self, s, a):
        tgt = self.target(a.get('target'))
        if a.get('second_try') and tgt != 'hardware':
            raise Refused('second_try is for a unit flash under a go: an emulator flash is free to repeat')
        u = self.unit(a.get('unit'))
        img = os.path.abspath(a.get('image', ''))
        if not os.path.isfile(img) or not img.lower().endswith('.syx'):
            raise Refused('no OS .syx file %s' % img)
        d = sha256(img)
        over, ran_before, clean, stall, prev = None, [], False, False, None
        folder = s.folder(a['unit'])
        stamp = time.strftime('%H%M%S')
        # --verbose: every request and reply goes to the log too (--quiet sends all output there)
        tail = ['--yes', '--no-confirm', '--wait', '--quiet', '--verbose', '--log', os.path.join(folder, 'elkflash.log'),
                '--screenshot', os.path.join(folder, 'after-flash-%s.png' % stamp)]
        base = [sys.executable, '-m', 'elkflash', 'upgrade', img] + chunk_args(a['unit'])
        again = went = began = None
        if tgt == 'hardware':
            self.check_hardware(s, [a['unit']], restore=self.rests(a['unit'], d), run=True)
            self.check_owner_not_cleared(a['unit'], 'flash %s' % os.path.basename(img))
            self.check_telos_before_stock(s, a['unit'], d, 'flash %s' % os.path.basename(img),
                                          a.get('accept_stock_cleared'))
            prev = self.os_before(s, a['unit'], a.get('over'))
            if not self.flash_pass(a['unit'], d, self.os_on_unit(s, a['unit'], a.get('over'))):
                raise Refused('this file has not flashed over the OS on the unit and booted in the %s emulator: '
                              'flash target emulator first, on an emulator booted on that OS' % a['unit'])
            self.check_connected(a['unit'], tgt)
            item = ('flash', a['unit'], d)
            began = self.unit_left(s, a['unit'])
            if a.get('second_try'):
                what = 'flash %s' % os.path.basename(img)
                again = self.second_item(s, a.get('approval'), item, what, a['unit'])
                if again['first'].get('flash') != 'nothing sent':
                    raise Refused('no second try of %s: the first did not prove that nothing was sent (%s)' % (
                        what, again['first'].get('flash') or 'no flash result'))
            else:
                went = self.use_approval(s, a.get('approval'), item, 'flash %s' % os.path.basename(img))
            try:
                port = self.busy_port(a['unit'], tgt, 'flash %s' % os.path.basename(img))
            except Refused:
                if not again:
                    self.give_back(a.get('approval'), item)
                raise
            where = unit_where(a['unit'])
            cmd = [sys.executable, ELKLOCK, 'run', a['unit'], '--'] + base + where + tail
            stall = True
        elif (u.get('emulator') in ('digiemu', 'fwcheck') and not a.get('build')
              and not self.emu_running(s, a['unit'])):
            return self.digiemu_check(s, a['unit'], img, d, folder)
        else:
            addr, started = self.emu_ready(s, a['unit'], a.get('build'))
            port = self.busy_port('%s@%s' % (a['unit'], addr), tgt, 'flash %s' % os.path.basename(img))
            emu = self.emulators[(s.sid, a['unit'])]
            over = emu.get('sha')                   # what this flash goes over: its pass is of that transition
            ran_before = [h['what'] for h in emu.get('history') or []]
            clean = not ran_before and bool(emu.get('card_clean'))
            if emu.get('firmware'):                 # digiemu reboots from the file the flash was written from
                shutil.copyfile(img, os.path.join(emu['firmware'], os.path.basename(img)))
                tail = tail + ['--wait-timeout', '400']       # a reboot is a cold boot and a settle
            where = where_args(addr)
            cmd = base + where + tail
        job = Job(s, 'flash', a['unit'], tgt, 'flash ' + os.path.basename(img))
        job.limit = FLASH_JOB_LIMIT.get(tgt)
        if tgt == 'hardware':
            job.nonce, job.began = (elklock.holder(a['unit']) or {}).get('nonce'), began
            job.go_item, job.token = went, a.get('approval')
            if again:
                self.take_second(again, job, a.get('approval'))
            self.restore_before_flash(s, a['unit'], img)
        flog = os.path.join(folder, 'elkflash.log')
        if tgt == 'hardware' and stall:
            cmd = [self.flash_stage(s, a['unit'], job, cmd, img, folder, flog)]
        quiet = flash_start_line(job, port)
        self.log_line({'session': s.sid, 'job': job.id, 'flash_starts': quiet})
        os.makedirs(folder, exist_ok=True)
        with open(flog, 'a', encoding='utf-8') as fh:
            fh.write(quiet + '\n')
        at = os.path.getsize(flog)                                      # elkflash appends to it
        # a failure is typed from the job log and this flash's part of the shared flasher log
        job.failure_ctx = {'kind': 'flash', 'expected_os': flash_expected_os(img),
                           'flash_log': lambda: read_from(flog, at)}

        def done(job, rc, out):
            flasher_rc = rc
            lines = [l.strip() for l in out.splitlines() if l.strip()]
            # --quiet prints only the last line; the lines that say what happened are in the log
            try:
                with open(flog, encoding='utf-8', errors='replace') as fh:
                    fh.seek(at)
                    said = [l.strip() for l in fh.read().replace('\r', '\n').splitlines()
                            if re.match(r'\s*(sent \d|Committed|back after|note:|Press YES|SUCCESS|no reply to PING)', l)]
            except OSError:
                said = []
            os_note = None
            if rc == 0:
                # the `back after N s: NAME, OS X` line is in the log, not in --quiet's one line of output
                # after a stall branch the `back after` line is its readback's (in job.stall's lines)
                rc, os_note = flash_os_check(said + lines + list((job.stall or {}).get('lines') or []), img)
                if rc:                  # the daemon's own check failed it: the job log shows only a success
                    job.failure_ctx['error'] = re.sub(r'^fail: the ', '', os_note)
            # a flash that did not end cleanly, or whose good answer may be the old OS's: what is on it now
            after = None
            if rc or tgt == 'hardware' and not job.stall and self.answer_too_early(read_from(flog, at),
                                                                                  flash_expected_os(img)):
                after = self.after_flash(s, a['unit'], tgt, where, img, flog, at, job)
                if tgt == 'hardware' and SECOND_TRY_ON_UNITS and (again or went or {}).get('second_try'):
                    after = self.cycle_unknown(s, a['unit'], job, img, where, flog, at, after)
                job.failure_ctx['after_flash'] = after
                if after['kind'] == 'sent' and after.get('read'):
                    rc = 0 if after['read']['proven'] and (LATE_FLASH_PASSES or not flasher_rc) else rc or 1
                    if rc and after['read']['proven']:
                        after['line'] += '; still a failed flash: the flasher gave up before it (late_flash_passes)'
                    os_note = None if rc == 0 else os_note     # the first answer's verdict, now overtaken
            job.state = 'pass' if rc == 0 else 'fail'
            job.lines = [quiet] + ([job.midisrv] if job.midisrv else []) + \
                [l for l in said if not any(l in x for x in lines[-3:])] + lines[-3:] + ['log: %s' % flog] + \
                ([os_note] if os_note else [])
            if job.stall:
                st = job.stall
                job.lines = [quiet] + ([job.midisrv] if job.midisrv else []) + [l for l in said if l] + [
                    'STALL BRANCH: the %s stalled on its restart (on USB %s s after the commit, never left); '
                    'nothing was reflashed' % (a['unit'], st.get('after', '45'))] + \
                    ['  ' + l for l in st['lines']] + ['evidence: %s' % st['dir'], 'log: %s' % flog,
                                                        'record the stall in the KB hardware-tests row'] + \
                    ([os_note] if os_note else [])
            if after:
                job.lines.insert(1, after['line'])
            if tgt == 'hardware' and job.stall and not job.stall.get('cycled'):
                # still stalled: the OS on it is the new one, but nothing can be read or sent
                self.book_flash_os(s, a['unit'], img, d, 'stalled')
                s.done.setdefault(a['unit'], []).append('flash %s STALLED' % os.path.basename(img))
            elif tgt == 'hardware':
                self.book_flash_os(s, a['unit'], img, d, 'ok' if rc == 0 else 'failed', after, prev)
                s.done.setdefault(a['unit'], []).append('flash %s %s%s' % (
                    os.path.basename(img), job.state.upper() if not again else '%s, %s' % (
                        secondtry.PASSED if rc == 0 else secondtry.FAILED, secondtry.first_line(job.second_of)),
                    ' (OS read again)' if after and rc == 0 else
                    ' after a stall (power cycled by hand, read back)' if job.stall else ''))
            elif rc == 0 and after:
                job.lines.append('not recorded as an emulator pass: the flash was settled by reading the OS again')
            elif rc == 0 and over:
                self.record_pass(flash_key(a['unit'], d, over), {'image': img, 'unit': a['unit'], 'over': over,
                                                                 'after': ran_before})
                job.lines.append('recorded as the emulator pass for this file over the OS the emulator ran')
                self.record_fixed(a['unit'], None, d, over, {'image': img, 'unit': a['unit'], 'over': over,
                                                            'via': 'flash', 'log': flog}, clean, job.lines)
            elif rc == 0:
                job.lines.append('not recorded as an emulator pass: which OS the emulator ran before is unknown')
            if tgt == 'hardware':
                self.sync_restore(s, a['unit'])
            if tgt == 'emulator' and rc == 0:
                self.note_emu(s, a['unit'], 'flash ' + os.path.basename(img), False)
                e = self.emulators.get((s.sid, a['unit'])) or {}
                if e.get('flashed'):                  # a restart with keep_flash boots this
                    write_json(e['flashed'], {'image': os.path.basename(img), 'sha': d})
                    e['build'] = os.path.basename(img)
                    boot_from_flash(e)                # and so does its next power cycle
                e['sha'] = d
            elif tgt == 'emulator':
                # the next emulator start overwrites its log: keep this one with the evidence
                e = self.emulators.get((s.sid, a['unit'])) or {}
                src = os.path.join(os.path.dirname(e['flashed']), 'emulator.log') if e.get('flashed') else None
                if src and os.path.isfile(src):
                    kept = os.path.join(folder, 'emulator-flash-%s.log' % stamp)
                    shutil.copyfile(src, kept)
                    job.lines.append('emulator log: %s' % kept)

        return (started if tgt == 'emulator' else []) + self.start(job, cmd, ELKFLASH, done, port)

    def book_flash_os(self, s, unit, img, digest, how, after=None, prev=None):
        """The OS this session leaves on `unit` after a hardware flash of `img`, the same for the flash tool
        and a plan's flash: how is 'ok' (the flashed OS, checked), 'failed' (the flasher ran and failed) or
        'stalled' (written, but stalled on its restart and not yet power cycled). A failed one is unknown
        unless `after` (after_flash) says otherwise: nothing was sent (the record stays), or the OS was read
        again. prev: the os_left entry of the OS before the flash, when known."""
        name = os.path.basename(img)
        if how == 'failed' and after and after['kind'] == 'nothing sent':
            return
        s.flash_open.pop(unit, None)
        if how == 'ok':
            s.os_left[unit] = (name, self.is_stock(unit, digest), digest)
        elif how == 'stalled':
            s.os_left[unit] = ('%s written, STALLED on its restart (power cycle by hand, then stall_cycle)'
                               % name, False)
        else:
            read = (after or {}).get('read') or {}
            s.os_left[unit] = ('unknown after a failed flash of %s' % name, False)
            s.flash_open[unit] = {
                'name': name, 'digest': digest, 'want': flash_expected_os(img), 'prev': prev,
                'before': read.get('before') or (after or {}).get('before'),
                'left_at': read.get('left_at'), 'committed': time.time() - (read.get('age') or 0),
                'kind': (after or {}).get('kind'), 'nonce': (elklock.holder(unit) or {}).get('nonce')}
            if read.get('os'):
                self.settle_os(s, unit, read['os'])
        s.flashed_at[unit] = next(s.steps)

    def settle_os(self, s, unit, os_now, later=False):
        """Settle the record of a failed flash from the OS the unit reports: `later`, one a call of the same
        claim read after the run; else the one its own second look read twice. -> a line on what that
        rests on, or None when no flash is open. An answer that may still come from the old OS with the
        restart ahead leaves the record unknown."""
        p = s.flash_open.get(unit)
        if not p or p['nonce'] != (elklock.holder(unit) or {}).get('nonce'):
            return None
        age = time.time() - p['committed']
        seen = flashsettle.restarted(p['left_at'])
        basis = 'OS %s read %.0f s after the flash of %s' % (os_now, age, p['name'])
        same_file = bool(p['prev']) and len(p['prev']) > 2 and p['prev'][2] == p['digest']
        # nothing committed: no restart is ahead, so what answers is what was there
        ended = seen or p['kind'] == 'not committed' or later and age >= FLASH_SETTLE['hardware']
        if flashsettle.proven(os_now, p['want'], p['before'], p['left_at']) or same_file and os_now == p['want']:
            left = (p['name'], self.is_stock(unit, p['digest']), p['digest'])
        elif not ended:
            return ('OS record: still unknown (%s, but its restart was not seen: the old OS may be answering '
                    'with the restart still ahead)' % basis)
        elif os_now == p['before'] and p['want'] and p['want'] != os_now and p['prev']:
            left = p['prev']
        else:                           # a version alone does not tell which file it is
            left = ('OS %s, read after a failed flash of %s; which file that is was not shown' % (os_now, p['name']),
                    False)
        s.os_left[unit] = left
        s.flash_open.pop(unit, None)
        if later:
            self.sync_restore(s, unit)
        return 'OS record: %s (%s%s)' % (left[0], basis, '' if seen or os_now == p['want'] else
                                         ', restart not seen' if p['kind'] != 'not committed' else
                                         ', nothing was committed')

    def note_os_read(self, s, unit, text):
        """A hardware steps call that pinged the unit: its answer settles a failed flash's record. -> [line]"""
        got = re.findall(r"^\s*ping: product 0x[0-9A-Fa-f]+ .*, OS (\S+)\s*$", text or '', re.M)
        line = self.settle_os(s, unit, got[-1], later=True) if got else None
        return [line] if line else []

    def os_before(self, s, unit, over=None):
        """The os_left entry of the OS a hardware flash goes over: the file `over` names, else this session's
        record when it names a file; None when neither does."""
        if over and os.path.isfile(over):
            digest = sha256(over)
            return os.path.basename(over), self.is_stock(unit, digest), digest
        left = s.os_left.get(unit)
        return left if left and len(left) > 2 else None

    @staticmethod
    def answer_too_early(log, want):
        """A flash that ended well on an answer the old OS may have given: both report the same version, and
        the unit left USB too soon after the commit for its restart."""
        f = flashsettle.facts(log)
        return bool(want) and f['before'] == want and f['left_at'] is not None and \
            not flashsettle.restarted(f['left_at'])

    def after_flash(self, s, unit, tgt, where, img, flog, at, job, cycled=False, text=None):
        """What a flash that did not end cleanly left -> {'kind', 'line', ...}. kind: 'nothing sent' (proved by
        the messages: the OS on record stays), 'stalled' (the stall branch has it), 'sent' (all of it: waited for
        the restart and read the OS again, 'read' = flashsettle's result), 'not committed' (the upload
        stopped: not read, no restart is ahead) or 'not known'. No second flash, whatever it finds.
        text: what the run printed so far, when its log does not hold it yet."""
        log = read_from(flog, at)
        text = read_from(job.log) if text is None else text
        rec, _ = failure_of(text, job.failure_ctx.get('kind'), job.failure_ctx.get('expected_os'), log or None,
                            job.failure_ctx.get('error'))
        f = flashsettle.facts(log)
        res = {'before': f['before']}
        cycled = cycled or bool(job.stall and job.stall.get('cycled'))
        if job.stall and not cycled:
            return dict(res, kind='stalled', line='flash result: sent, and it STALLED on its restart: power cycle '
                                                  'by hand, then stall_cycle')
        if rec.get('sent') == failtypes.NO:
            return dict(res, kind='nothing sent', line='flash result: nothing was sent (%s); the OS on record '
                                                       'stays' % rec.get('reason'))
        if rec.get('flash_outcome') == failtypes.NOTHING_COMMITTED:
            return dict(res, kind='not committed', line='flash result: sent in part and not committed (%s); the '
                        'OS is unknown until `version` reads it' % rec.get('reason'))
        committed = 'Committed:' in log or rec.get('sent') == failtypes.YES
        if not committed:
            return dict(res, kind='not known', line='flash result: not known whether anything was sent; the OS is '
                                                    'unknown until `version` reads it')
        if not cycled and (f['stuck'] or re.search(r'failed \(exit 4\)|killed after \d+ s|timed out after \d', text)):
            return dict(res, kind='sent', line='flash result: sent, OS still unknown: the flasher hung on Windows '
                        'MIDI, so no port was opened again; `version` settles it once the port works')
        got = self.read_after_flash(s, unit, tgt, where, img, flog, at, job, cycled)
        if got.get('error'):
            return dict(res, kind='sent', line='flash result: sent, OS still unknown: %s' % got['error'])
        word = 'the flashed OS %s runs' % got['os'] if got['proven'] else \
            'OS still unknown' if not got['os'] else 'it answers as OS %s, which does not show the flashed OS' % got['os']
        return dict(res, kind='sent', read=got, line='flash result: sent, %s (%s)' % (word, got['why']))

    def read_after_flash(self, s, unit, tgt, where, img, flog, at, job, cycled):
        """flashsettle.py on the unit (under the claim) or its emulator -> its result, or {'error': why}."""
        limit = FLASH_SETTLE[tgt]
        want = job.failure_ctx.get('expected_os')
        cmd = [sys.executable, FLASHSETTLE] + where + ['--log', flog, '--at', str(at), '--limit', '%g' % limit] + \
            (['--want', want] if want else []) + (['--flasher', ELKFLASH] if ELKFLASH else []) + \
            (['--power-cycled'] if cycled else [])
        if tgt == 'hardware':
            cmd = [sys.executable, ELKLOCK, 'run', unit, '--'] + cmd
        try:
            rc, out, killed = run_limited(cmd, HERE, s.env(), limit + 180)
        except OSError as e:
            return {'error': 'the OS could not be read again (%s)' % e}
        try:
            with open(os.path.join(s.folder(unit), 'flash-settle.log'), 'a', encoding='utf-8') as fh:
                fh.write('%s, flash of %s (%s)\n%s\n' % (stamp(), os.path.basename(img), job.id, out))
        except OSError:
            pass
        last = next((l for l in reversed(out.splitlines()) if l.startswith('settled: ')), None)
        try:
            return json.loads(last[len('settled: '):])
        except (TypeError, ValueError):
            said = [l.strip() for l in out.splitlines() if l.strip()]
            return {'error': 'the OS could not be read again (%s)' % (
                'it did not end in time' if killed else said[-1] if said else 'exit %s' % rc)}

    def cycle_unknown(self, s, unit, job, img, where, flog, at, after, text=None):
        """All of a flash was sent and the unit gives no OS: the person power cycles it by hand, and its OS is read
        twice. -> after_flash's result then, or `after` with why nothing was read. Not for a unit that answers
        (its OS is known) or that went on answering without a restart (the hang on PREPARING, before the erase:
        the run ends), nor for a stalled one (the stall branch has it).
        The unit's USB is watched where it is on USB to begin with; a power cycle not seen there opens no port."""
        if after['kind'] != 'sent' or job.stall or (after.get('read') or {}).get('os') or \
                'has not restarted' in read_from(flog, at):
            return after
        ev = os.path.join(s.folder(unit), 'flash-cycle-%s' % time.strftime('%H%M%S'))
        os.makedirs(ev, exist_ok=True)
        stop, wlog = os.path.join(ev, 'usb-cycle.stop'), os.path.join(ev, 'usb-cycle.log')
        with open(wlog, 'w', encoding='utf-8') as fh:
            w = subprocess.Popen([sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, '-m', 'elkflash',
                                  'usb-cycle', '--port', UNITS[unit]['port'], '--timeout-total',
                                  str(STALL_WATCH_LIMIT), '--stop-file', stop],
                                 cwd=ELKFLASH, env=s.env(), stdout=fh, stderr=subprocess.STDOUT, **NOWIN)
        job.rescue = True
        cancelled = self.wait_by_hand(job, {'what': CYCLE_HAND % (unit, os.path.basename(img)), 'power_cycle': True})
        until = time.time() + (0 if cancelled else STALL_SEEN_WAIT)
        while w.poll() is None and time.time() < until:
            time.sleep(0.5)
        if w.poll() is None:
            open(stop, 'w').close()
            try:
                w.wait(timeout=30)
            except subprocess.TimeoutExpired:
                kill_tree(w)
        if cancelled:
            return after
        if w.returncode == 2:             # it was not on USB, or this elkflash cannot watch: their word, and its port
            until = time.time() + STALL_SEEN_WAIT
            while not self.on_usb(unit) and time.time() < until:
                time.sleep(1)
            how = 'not watched on USB, %s said it is done' % PERSON
            seen = self.on_usb(unit)
        else:
            how, seen = 'seen on USB', w.returncode == 0
        if not seen:
            return dict(after, line=after['line'] + '; the power cycle by hand was not seen on USB, so nothing was '
                                                    'read (%s)' % wlog)
        got = self.after_flash(s, unit, 'hardware', where, img, flog, at, job, cycled=True, text=text)
        return dict(got, by_hand=True, line='%s; after a power cycle by hand (%s)' % (got['line'], how))

    def plan_flash_stage(self, s, info, job, cmd):
        """A hardware plan that flashes, under a go with the flash line: when its flash did not end cleanly but the
        flashed OS then runs, the plan runs again with its flash marked as done, so nothing is flashed twice."""
        unit, img = info['unit'], info['flash']

        def run(rc, out):
            env = dict(job.env(), ANALOGRUN_LISTEN_FILE=job.listen_file,
                       **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
            rc, said = run_held(job, cmd, ANALOGHEALTH, env)
            dirs = [m.group(1).strip() for m in (re.search(r' - (.+)$', l) for l in said.splitlines()
                                                 if handover.VERDICT.search(l)) if m]
            d = dirs[-1] if dirs else None
            if not rc or job.cancelled or not d or \
                    plan_flash_booked(read_json(os.path.join(d, 'summary.json'), {}), d) != 'failed':
                return rc, said
            flog, where = os.path.join(d, 'elkflash.log'), unit_where(unit)
            after = self.after_flash(s, unit, 'hardware', where, img, flog, 0, job, text=said)
            after = job.flash_after = self.cycle_unknown(s, unit, job, img, where, flog, 0, after, said)
            if job.cancelled or not (after.get('read') or {}).get('proven') or not LATE_FLASH_PASSES:
                return rc, said
            mark = getattr(testplan, 'FLASH_DONE_ENV', None)
            if not mark:
                after['line'] += '; the plan does not go on: this analoghealth has no FLASH_DONE_ENV'
                return rc, said
            job.flash_after = None
            job.went_on = 'the plan\'s flash did not end cleanly (%s), then: %s. Its steps ran after that' % (
                d, after['line'])
            rc, more = run_held(job, cmd, ANALOGHEALTH, dict(env, **{mark: '%s %s' % (info['flash_sha'], after['line'])}))
            return rc, more
        run.__name__ = 'plan %s, its flash rescued once its OS is known' % info['name']
        return run

    def rests(self, unit, digest):
        """Whether the OS file `digest` is one the unit may be left on: stock, or its `rest`."""
        return self.is_stock(unit, digest) or self.is_rest(unit, digest)

    def flash_stage(self, s, unit, job, cmd, img, folder, flog):
        """The hardware flash as one stage: elkflash under the claim, killed after the job's limit;
        on its stall exit (5) the stall branch follows in the same run."""
        def flash(rc, out):
            env = dict(s.env(), ANALOGRUN_LISTEN_FILE=job.listen_file)
            rc, more, killed = run_limited(cmd, ELKFLASH, env, job.limit)
            if killed:
                rc = rc or -9
                more += ('\nelkbench: killed after %d s with the processes it started: it did not end '
                         '(a call stuck in Windows MIDI does this)\n' % job.limit)
            if rc != STALL_EXIT:
                return rc, more
            job.stall = {'image': os.path.basename(img), 'lines': []}
            rc2, said = self.stall_branch(s, unit, job, folder, img, flog)
            return rc2, more + said
        flash.__name__ = 'elkflash upgrade (stall branch on exit %d)' % STALL_EXIT
        return flash

    def stall_branch(self, s, unit, job, folder, img=None, flog=None):
        """A unit stalled on its restart (elkflash exit 5; elklock has marked it): no reflash, no
        port opened until it has been power cycled. Evidence is kept; the person reads its screen and
        power cycles it by hand (a power-cycle listen, so status and listen_done work as at a plan's
        power-cycle step) while elkflash usb-cycle watches its USB node; a seen power cycle clears
        elklock's mark; then the readback: elkflash wait (it answers, and its OS), a shot, and for an
        analoghealth build stats twice STALL_STATS_GAP s apart. -> (rc, output). job.stall gets the
        lines, the evidence folder and whether the power cycle was seen (cycled)."""
        st = job.stall if job.stall is not None else {}
        job.stall = st
        st.setdefault('lines', [])
        say = st['lines'].append
        ev = os.path.join(folder, 'stall-%s' % time.strftime('%H%M%S'))
        os.makedirs(ev, exist_ok=True)
        st['dir'] = ev
        # 4. evidence: elkflash's own record (its Plug and Play events, the Kernel-PnP log since before
        # the upload, midisrv), the MIDI processes now, and what the person is asked to read
        if flog and os.path.isfile(flog):
            shutil.copyfile(flog, os.path.join(ev, 'elkflash.log'))
        srv, others, error = midi_processes()
        write_json(os.path.join(ev, 'midi-processes.json'), {'midisrv': srv, 'clients': others, 'error': error,
                                                             'last_midisrv_pids': self.last_midisrv,
                                                             'time': stamp()})
        what = STALL_HAND % (unit, st.get('image') or 'its OS')
        with open(os.path.join(ev, 'README.txt'), 'w', encoding='utf-8') as fh:
            fh.write('Stall of the %s at %s.\n\nAsked of %s: %s.\n\nelkflash.log: the flash, its Plug and '
                     'Play events and the Kernel-PnP log; midi-processes.json: midisrv and MIDI clients; '
                     'usb-cycle.log: the power cycle as Plug and Play saw it; readback.log: after it.\n'
                     % (unit, stamp(), PERSON, what))
        say('evidence kept: elkflash log with the Kernel-PnP events, midisrv %s' % (
            ', '.join('pid %s' % r.get('pid') for r in srv) or error or 'not running'))
        # 3. the power cycle by hand, watched on USB; no MIDI port is opened meanwhile
        stop = os.path.join(ev, 'usb-cycle.stop')
        wlog = os.path.join(ev, 'usb-cycle.log')
        watch = [sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, '-m', 'elkflash', 'usb-cycle',
                 '--port', UNITS[unit]['port'], '--timeout-total', str(STALL_WATCH_LIMIT), '--stop-file', stop]
        with open(wlog, 'w', encoding='utf-8') as fh:
            w = subprocess.Popen(watch, cwd=ELKFLASH, env=s.env(), stdout=fh, stderr=subprocess.STDOUT,
                                 **NOWIN)
        write_json(job.listen_file, {'what': what, 'since': time.time(), 'power_cycle': True})
        while os.path.exists(job.listen_file) and w.poll() is None:
            time.sleep(0.5)
        if w.poll() is not None and os.path.exists(job.listen_file) and w.returncode == 0:
            # seen before the person said so: keep waiting for their word all the same
            while os.path.exists(job.listen_file):
                time.sleep(0.5)
        if not os.path.exists(job.listen_file):
            deadline = time.time() + STALL_SEEN_WAIT
            while w.poll() is None and time.time() < deadline:
                time.sleep(0.5)
        if w.poll() is None:
            open(stop, 'w').close()
            try:
                w.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass
        with open(wlog, encoding='utf-8', errors='replace') as fh:
            wsaid = [l.strip() for l in fh.read().splitlines() if l.strip()]
        if os.path.exists(job.listen_file):
            # usb-cycle ended without seeing it (or failed) while the person had not said done yet:
            # the run stops waiting, and the claim is no longer held for their listening
            try:
                os.remove(job.listen_file)
            except FileNotFoundError:
                pass
            time.sleep(1)                       # watch_listen may be marking it right now
            if job.listening:
                subprocess.run([sys.executable, ELKLOCK, 'heard', unit, '--by',
                                'elkbench: the stall branch ended, usb-cycle did not see the power cycle'],
                               env=s.env(), capture_output=True, timeout=30, **NOWIN)
            job.listening = None
        if w.returncode != 0 or elklock.stalled(unit):
            say('power cycle NOT seen on USB (usb-cycle exit %s: %s): the %s stays marked stalled, nothing '
                'was opened or reflashed' % (w.returncode, wsaid[-1] if wsaid else 'no output', unit))
            say('next: %s power cycles it by hand, then stall_cycle (or %s runs `elklock unstall %s` after a '
                'power cycle nobody watched)' % (PERSON, PERSON, unit))
            st['cycled'] = False
            return STALL_EXIT, '\n'.join(wsaid) + '\n'
        st['cycled'] = True
        say('power cycled by hand: %s' % next((l for l in reversed(wsaid) if l.startswith('power-cycled')),
                                               wsaid[-1] if wsaid else ''))
        # readback: it answers, on which OS; its screen; stats twice on an analoghealth build
        rlog = os.path.join(ev, 'readback.log')
        ok, out = self.stall_readback(s, unit, img, ev, rlog)
        for l in out:
            say(l)
        return (0 if ok else 1), ''

    def stall_readback(self, s, unit, img, ev, rlog):
        """After the power cycle of a stalled unit: -> (ok, lines)."""
        lines = []
        env = s.env()
        r = subprocess.run([sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, '-m', 'elkflash', 'wait',
                            '--port', UNITS[unit]['port'], '--timeout-total', '90'],
                           cwd=ELKFLASH, env=env, capture_output=True, text=True, timeout=300, **NOWIN)
        with open(rlog, 'a', encoding='utf-8') as fh:
            fh.write('$ elkflash wait\n%s%s\n' % (r.stdout, r.stderr))
        said = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        if r.returncode:
            return False, lines + ['readback FAILED: it does not answer after the power cycle (%s)'
                                   % (said[-1] if said else 'exit %d' % r.returncode)]
        lines.append('readback: ' + next((l for l in said if l.startswith('back after')), said[-1]))
        runner_kind = UNITS[unit].get('runner')
        if runner_kind is True and RUNNER:
            digest = sha256(img) if img and os.path.isfile(img) else None
            no_stats = digest is None or any(os.path.exists(p) and sha256(p) == digest
                                             for p in UNITS[unit].get('stock', []) + UNITS[unit].get('no_stats', []))
            steps = 'shot stall-readback.png' + ('' if no_stats else '; stats; wait %d; stats' % STALL_STATS_GAP)
            cmd = [sys.executable, ELKLOCK, 'run', unit, '--', sys.executable, RUNNER] + port_args(unit) + \
                ['--quiet', '--log', rlog, 'do', steps, '--out', ev]
            r = subprocess.run(cmd, cwd=ANALOGHEALTH, env=env, capture_output=True, text=True,
                               timeout=STALL_STATS_GAP + 180, **NOWIN)
            said = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
            if r.returncode:
                return False, lines + ['readback FAILED at its steps (%s): %s' % (
                    steps, said[-1] if said else 'exit %d' % r.returncode)]
            lines.append('readback: %s (%s)' % (steps, os.path.join(ev, 'stall-readback.png')))
            with open(rlog, encoding='utf-8', errors='replace') as fh:
                stats = [l.strip() for l in fh.read().splitlines() if 'cpu' in l.lower()]
            lines += ['  ' + l for l in stats[-2:]]
        else:
            lines.append('readback: no screen or stats on the %s (no analogrun): the answer above only' % unit)
        return True, lines

    def t_stall_cycle(self, s, a):
        """A unit elklock marks as stalled: the stall branch alone (the person power cycles it by
        hand while elkbench watches it on USB, then the readback), e.g. after a stall branch that
        did not see the power cycle."""
        u = a.get('unit')
        self.unit(u)
        h = elklock.holder(u)
        if not elklock.mine(h, session=s.sid):
            raise Refused('claim %s first (claim tool): %s' % (u, elklock.describe(u, h)))
        if not elklock.stalled(u):
            raise Refused('the %s is not marked as stalled: nothing to do' % u)
        if any(j.unit == u and j.target == 'hardware' for j in self.running()):
            raise Refused('a hardware run on the %s is still going' % u)
        img = os.path.abspath(a['image']) if a.get('image') else None
        port = self.busy_port(u, 'hardware', 'stall_cycle')
        job = Job(s, 'flash', u, 'hardware', 'stall cycle')
        job.stall = {'image': os.path.basename(img) if img else None, 'lines': []}
        folder = s.folder(u)

        def branch(rc, out):
            return self.stall_branch(s, u, job, folder, img)
        branch.__name__ = 'stall branch: power cycle by hand, watched on USB, then readback'

        def done(job, rc, out):
            job.state = 'pass' if rc == 0 else 'fail'
            job.lines = ['STALL BRANCH on the %s' % u] + ['  ' + l for l in job.stall['lines']] + \
                ['evidence: %s' % job.stall.get('dir')]
            if job.stall.get('cycled'):
                left = s.os_left.get(u)
                if left and 'STALLED' in left[0] and img:
                    read = any('readback: back after' in l for l in job.stall['lines'])
                    good = read and flash_os_check(job.stall['lines'], img)[0] == 0
                    got = [m.group('os') for m in map(flashsettle.BACK.search, job.stall['lines']) if m]
                    self.book_flash_os(s, u, img, sha256(img), 'ok' if good else 'failed', {
                        # after a power cycle by hand one answer is enough: nothing older can be running
                        'kind': 'sent', 'read': {'os': got[-1] if got else None, 'left_at': flashsettle.EARLY}})
                s.done.setdefault(u, []).append('stall cycle %s' % job.state.upper())
                self.sync_restore(s, u)
        return self.start(job, [branch], ELKFLASH, done, port)

    def digiemu_check(self, s, unit, img, digest, folder):
        """The Digitone's emulator gate: digiemu's own firmware check (emu.fwcheck: the
        container, the bootstrap finding and unpacking the OS from flash, a cold boot under
        strict mode, a scripted run), compared with the stock build, when the flash gives no
        build to upgrade from; a pass is recorded as this file's emulator pass. With a build
        (or a running Digitone emulator), elkflash upgrades the emulator over USB instead."""
        repo = need(DIGIEMU, 'digiemu', 'the Digitone/Digitakt emulator check (digiemu)')
        out = os.path.join(folder, 'fwcheck-%s-%s' % (os.path.splitext(os.path.basename(img))[0], digest[:8]))
        stock = next((p for p in UNITS[unit]['stock'] if os.path.isfile(p) and sha256(p) != digest), None)
        args = ['-m', 'emu.fwcheck', Path(img), '--out', Path(out), '--no-timing']
        if stock:
            args += ['--baseline', Path(stock)]
        cmd = self.digiemu_cmd(args)
        port = self.busy_port(unit, 'emulator', 'fwcheck %s' % os.path.basename(img))
        job = Job(s, 'flash', unit, 'emulator', 'fwcheck ' + os.path.basename(img))

        def done(job, rc, out_text):
            lines = [l.strip() for l in out_text.splitlines() if l.strip()]
            job.state = 'pass' if rc == 0 else 'fail'
            summary = read_json(os.path.join(out, 'report.json'), {}).get('summary') or lines[-6:]
            ref = next((i for i, l in enumerate(summary) if l.startswith('stock build')), len(summary))
            # the build's own verdict and the comparison; the stock build's run is only a reference
            job.lines = [l for l in summary[:ref] if not l.strip().startswith(('!', 'snap'))][:10]
            if ref < len(summary):
                job.lines.append(summary[ref] + ' (its quirks do not count against the build)')
            job.lines.append('report: %s' % os.path.join(out, 'report.json'))
            shutil.rmtree(os.path.join(out, 'work'), ignore_errors=True)    # over a gigabyte per build
            if rc == 0:
                self.record_pass('flash:%s:%s' % (unit, digest), {'image': img, 'unit': unit,
                                                                  'fwcheck': out})
                job.lines.append('recorded as the emulator pass for this file (digiemu fwcheck%s)'
                                 % (' against stock' if stock else ''))

        return self.start(job, cmd, repo, done, port)

    def device_do(self, s, unit, tgt, steps, timeout=180, need='steps'):
        """analogrun (or digirun) do STEPS on the unit or its emulator -> (ok, one line, folder)."""
        self.unit(unit, need_runner=need)
        if UNITS[unit]['runner'] == 'digirun':
            return self.digirun_do(s, unit, tgt, steps, timeout)
        runner()
        if tgt == 'hardware':
            self.check_hardware(s, [unit], restore=reads_only(steps))
            self.check_connected(unit, tgt)
            where = UNITS[unit]['port']
            din = self.din_args(s, unit, tgt, steps.split(';'))
            port = self.hold_din(din, self.busy_port(unit, tgt, need), then=lambda: self.din_settle(s, unit))
        else:
            where = self.emu_port(s, unit)
            din = self.din_args(s, unit, tgt, steps.split(';'))
            port = self.busy_port('%s@%s' % (unit, where), tgt, need)
        folder = s.folder(unit)
        try:
            log = os.path.join(folder, 'steps.log')
            at = os.path.getsize(log) if os.path.exists(log) else 0
            CALL.steps_log = (log, at)        # a failed steps call is typed from here on
            cmd = [sys.executable, RUNNER, '--port', where] + din + ['--quiet', '--log', log, 'do', steps,
                                                                     '--out', folder]
            if tgt == 'hardware':
                cmd = [sys.executable, ELKLOCK, 'run'] + self.lock_devs(unit, din) + ['--'] + cmd
            r = subprocess.run(cmd, cwd=ANALOGHEALTH, env=s.env(), capture_output=True, text=True,
                               timeout=timeout, **NOWIN)
            lines = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
            line = lines[-1] if lines else 'exit %d' % r.returncode
            if r.returncode == 0:
                # what the steps reported (stats, say, shot sizes), not the step echoes
                with open(log, encoding='utf-8', errors='replace') as fh:
                    fh.seek(at)
                    said = [l.strip() for l in fh.read().splitlines() if re.match(r'  \D', l)]
                line = '%d step(s) done%s' % (steps.count(';') + 1, ''.join('\n  ' + l for l in said[-4:]))
                if tgt == 'hardware':
                    line += ''.join('\n  ' + l for l in self.note_os_read(s, unit, '\n'.join(said)))
            return r.returncode == 0, line, folder
        finally:
            port.release()

    def digirun_do(self, s, unit, tgt, steps, timeout):
        """digihealth's digirun.py do STEPS (no quiet mode: its output goes to steps.log here)."""
        script = os.path.join(need(DIGIHEALTH, 'digihealth', 'the Digitone/Digitakt runner (digihealth)'),
                              'tools', 'digirun.py')
        if tgt == 'hardware':
            self.check_hardware(s, [unit], restore=reads_only(steps))
            self.check_connected(unit, tgt)
            where = UNITS[unit]['port']
            din = self.din_args(s, unit, tgt, steps.split(';'))
            port = self.hold_din(din, self.busy_port(unit, tgt, 'steps'), then=lambda: self.din_settle(s, unit))
        else:
            where = self.emu_port(s, unit)           # digiemu's USB MIDI link (digirun --port tcp:)
            din = self.din_args(s, unit, tgt, steps.split(';'))
            port = self.busy_port('%s@%s' % (unit, where), tgt, 'steps')
        folder = s.folder(unit)
        try:
            log = os.path.join(folder, 'steps.log')
            CALL.steps_log = (log, os.path.getsize(log) if os.path.exists(log) else 0)
            cmd = [sys.executable, script, '--port', where] + din + ['do', steps, '--out', folder]
            if tgt == 'hardware':
                cmd = [sys.executable, ELKLOCK, 'run'] + self.lock_devs(unit, din) + ['--'] + cmd
            r = subprocess.run(cmd, cwd=os.path.dirname(script), env=s.env(), capture_output=True,
                               text=True, timeout=timeout, **NOWIN)
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('$ digirun do %s\n%s%s' % (steps, r.stdout, r.stderr))
            lines = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
            if r.returncode:
                return False, lines[-1] if lines else 'exit %d' % r.returncode, folder
            said = [l.strip() for l in r.stdout.splitlines() if re.match(r'  \D', l)]
            return True, '%d step(s) done%s' % (steps.count(';') + 1,
                                                ''.join('\n  ' + l for l in said[-4:] + (
                                                    self.note_os_read(s, unit, r.stdout) if tgt == 'hardware' else []))), \
                folder
        finally:
            port.release()

    def t_steps(self, s, a):
        tgt = self.target(a.get('target'))
        text = a.get('steps', '')
        parts = [p.strip() for line in text.splitlines() for p in line.split(';')]
        parts = [p for p in parts if p and not p.startswith('#')]
        if not parts:
            raise Refused('no steps')
        total = 0.0
        reads = []                        # (index, kind) of the READ_STEPS lines, run by elkbench itself
        for i, p in enumerate(parts):
            w = modsteps.words(p) if modsteps.is_mods_step(p) else shlex.split(p, comments=True)
            if not w:
                continue
            op = w[0].lower()
            kind = read_step(w)
            if kind:
                reads.append((i, kind))
                continue
            allowed = STEP_OPS - no_steps(a.get('unit'))
            if op not in allowed:
                raise Refused('step %r is not allowed here (allowed: %s; reads: %s; screens: expect_screen)'
                              % (op, ', '.join(sorted(allowed)), ', '.join(READ_STEPS)))
            why = plancheck.arg_error(w)
            if why:
                raise Refused(why)
            if op in ('shot', 'dump', 'capture') and re.search(r'[\\/:]', w[1 if op == 'capture' else -1]):
                raise Refused('%s writes into this session\'s evidence folder: give a bare file name' % op)
            if op == 'capture':
                total += float(w[2])
            if op == 'send':
                self.check_dumps(w[1], s.folder(a.get('unit')) if a.get('unit') in UNITS else '.')
            if op == 'wait':
                total += float(w[1])
        if total > 120:
            raise Refused('steps longer than 2 min belong in a plan (run_plan)')
        if a.get('unit') in UNITS:
            if tgt == 'hardware':
                left = s.os_left.get(a['unit'])
                digest = left[2] if left and len(left) > 2 else None
            else:
                digest = (self.emulators.get((s.sid, a['unit'])) or {}).get('sha')
            self.check_stats(a['unit'], digest, {shlex.split(p, comments=True)[0].lower()
                                                 for p in parts if shlex.split(p, comments=True)},
                             'the OS on this %s' % tgt)
        if reads:
            return self.steps_with_reads(s, a, tgt, parts, dict(reads))
        # a failure is typed from this call's part of the runner's steps.log (device_do notes where it
        # starts in CALL.steps_log) and its last line
        CALL.steps_log = None
        try:
            ok, line, folder = self.device_do(s, a.get('unit'), tgt, '; '.join(parts))
        except Refused:
            raise
        except Exception as e:            # the handler's fail line; the type goes with it
            self.sort_steps_failure(getattr(CALL, 'steps_log', None), '%s: %s' % (type(e).__name__, e))
            raise
        if tgt == 'emulator' and a.get('unit') in UNITS:
            ops = {shlex.split(p, comments=True)[0].lower() for p in parts if shlex.split(p, comments=True)}
            self.note_emu(s, a['unit'], 'steps (%s)' % ', '.join(sorted(ops)), ops & set(plancheck.WRITE_OPS))
        if not ok:
            typed = self.sort_steps_failure(getattr(CALL, 'steps_log', None), line)
            return ['fail: %s' % line] + ([typed] if typed else []) + ['folder: %s' % folder]
        return ['%s: %s' % ('ok' if ok else 'fail', line), 'folder: %s' % folder]

    def steps_with_reads(self, s, a, tgt, parts, reads):
        """A steps call holding READ_STEPS lines: the runs of analogrun steps between them go through
        t_steps as before, each read runs here, in the order given; the first failure ends the call."""
        unit = a.get('unit')
        self.unit(unit)
        for i, kind in reads.items():
            if kind == 'mods':
                if not UNITS[unit].get('mods'):
                    raise Refused('%s: mods and telos reads run on the Rytm and the A4 (the Drive Loader)' % parts[i])
                need(MODSGATE, 'modsgate', 'the +Drive /mods tool (modsgate.py)')
                try:
                    modsteps.parse(parts[i], s.folder(unit), unit)
                except ValueError as e:
                    raise Refused(str(e))
            elif kind == 'version' and UNITS[unit].get('runner') == 'digirun' and 'ping' in no_steps(unit):
                raise Refused('version is a ping, which this %s runner lacks' % unit)
        out, group = [], []

        def flush():
            if group:
                res = self.t_steps(s, dict(a, steps='; '.join(group)))
                out.extend(res)
                del group[:]
                return res[0].startswith('ok')
            return True
        for i, p in enumerate(parts):
            kind = reads.get(i)
            if kind == 'version':
                group.append('ping')      # the unit's product and OS, read by the runner
                continue
            if not kind:
                group.append(p)
                continue
            if not flush():
                return ['fail: a step before `%s` failed; it was not run' % p] + out
            if kind == 'data':
                res = self.t_data(s, dict(unit=unit, target=tgt, op='ls', path=shlex.split(p)[2]))
                ok = res[0].startswith('ok')
            else:
                ok, res = self.read_mods_step(s, unit, tgt, p)
            out += res
            if not ok:
                return ['fail: %s' % p] + out
        if not flush():
            return ['fail: the last steps failed'] + out
        return ['ok: %d step(s), %d read(s) by elkbench' % (len(parts), len(reads))] + out

    def read_mods_step(self, s, unit, tgt, line):
        """One read-only Drive Loader step (telos info or list, expect-mods, expect-status,
        expect-mods-file) through modsgate, as a plan runs it, under this session's claim or on its
        emulator. -> (ok, lines)."""
        if tgt == 'hardware':
            self.check_hardware(s, [unit], restore=True)      # a read
            self.check_connected(unit, tgt)
            port = self.busy_port(unit, tgt, 'steps: %s' % line[:40])
        else:
            port = self.busy_port('%s@%s' % (unit, self.emu_port(s, unit)), tgt, 'steps: %s' % line[:40])
        try:
            rc, text = self.mods_stage(s, unit, tgt, line, s.folder(unit))(0, '')
        finally:
            port.release()
        lines = [l for l in text.splitlines() if l.strip()]
        return not rc, ['%s %s' % ('ok' if not rc else 'fail', line)] + ['  ' + l for l in lines]

    def sort_steps_failure(self, where, line):
        """Type a failed steps call from its part of steps.log (where: (path, offset), or None) and its
        fail line: kept for the call log (CALL.failure) -> the line its result shows. Never raises."""
        try:
            # analogrun do ends on `failed: TYPE: message`: the message is the failure line
            said = line[len('failed: '):] if line.startswith('failed: ') else line
            rec, shown = failure_of(read_from(*where) if where else '', error=said)
        except Exception as e:            # noqa: BLE001 - typing must never fail or hide a result
            rec = {'error': '%s: %s' % (type(e).__name__, e)}
            shown = failure_line(rec)
        CALL.failure = {'record': rec, 'line': shown}
        return shown

    def check_dumps(self, name, folder):
        """`send` only carries kit/sound/pattern dumps, never RPC traffic such as an OS upgrade."""
        runner()
        import analogrun
        path = name if os.path.isabs(name) else os.path.join(folder, name)
        if not os.path.isfile(path):
            raise Refused('no file %s' % path)
        msgs = analogrun.load_syx(path)
        # sidecar-check's own commands (F0 7D 53 43 ...) are not dumps either; the 0.11 unit run sends them
        # the Sidecar companion's 5F DIAG request (F0 7D 52 54 5F ...) only, not other companion commands (T158, 2026-11-07)
        if not msgs or not all(analogrun.is_dump(m) or bytes(m).startswith(b'\xf0\x7d\x53\x43')
                                    or bytes(m).startswith(b'\xf0\x7d\x52\x54\x5f') for m in msgs):
            raise Refused('%s holds messages other than Elektron dumps; send refuses it' % path)

    def t_shot(self, s, a):
        tgt = self.target(a.get('target'))
        name = a.get('name') or 'shot-%s.png' % time.strftime('%H%M%S')
        if re.search(r'[\\/:]', name) or not name.endswith(('.png', '.bin')):
            raise Refused('name is a bare .png or .bin file name')
        ok, line, folder = self.device_do(s, a.get('unit'), tgt, 'shot %s' % fwd(name), timeout=30, need='screen')
        return ['%s: %s' % ('ok' if ok else 'fail', os.path.join(folder, name) if ok else line)]

    def t_expect_screen(self, s, a):
        tgt = self.target(a.get('target'))
        u = self.unit(a.get('unit'), need_runner='screen')
        ref = a.get('ref', '')
        ref = ref if ref.endswith('.bin') else ref + '.bin'
        ref = ref if os.path.isabs(ref) else os.path.join(u['refs'], ref)
        wait = min(float(a.get('wait_s') or 0), 30)
        if a.get('record'):
            if tgt != 'emulator':
                raise Refused('references are recorded in the emulator only')
            os.makedirs(os.path.dirname(ref), exist_ok=True)
            ok, line, _ = self.device_do(s, a['unit'], tgt, 'shot %s; shot %s' % (
                fwd(ref), fwd(os.path.splitext(ref)[0] + '.png')), timeout=30, need='screen')
            return ['%s: %s' % ('ok' if ok else 'fail', 'recorded ' + ref if ok else line)]
        if not os.path.isfile(ref):
            raise Refused('no reference %s (record it in the emulator: record true)' % ref)
        ok, line, folder = self.device_do(s, a['unit'], tgt, 'expect-screen %s %g' % (fwd(ref), wait),
                                          timeout=wait + 30, need='screen')
        if ok:
            # analoghealth with screen-wait logs `matched REF after N ms (M ms after the step before ended)`
            m = re.search(r'matched \S+ after (\d+ ms)', line)
            return ['pass: the screen equals %s%s' % (os.path.basename(ref), ' after %s' % m.group(1) if m else '')]
        return ['fail: %s' % line.replace('failed: AssertionError: ', ''), 'folder: %s' % folder]

    def data_text(self, s, a, tgt, path):
        """`data text /mods/NAME`: a /mods file read through modsgate's `get` (elekloader's datarpc,
        which takes the route's container apart) into the evidence folder as plain bytes, and shown
        as text. `data get` gives the data store's TEXT object as stored (compressed), so .status
        reads only in part there. A read: no write policy, no emulator write noted."""
        unit = a.get('unit')
        if unit not in UNITS or not UNITS[unit].get('mods'):
            raise Refused('text reads /mods through the Drive Loader route (Rytm and A4)')
        rel = path[len('/mods/'):] if path.startswith('/mods/') else ''
        if not rel or rel.endswith('/') or '..' in rel.split('/'):
            raise Refused('text PATH: a file below /mods, such as /mods/.status or /mods/active')
        slug = re.sub(r'[^\w-]+', '_', rel)[:40]
        name = a.get('name') or 'data-text-%s-%s.txt' % (slug, time.strftime('%H%M%S'))
        if re.search(r'[\\/:]', name):
            raise Refused('name is a bare file name')
        folder = s.folder(unit)
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, name)
        if tgt == 'hardware':
            self.check_hardware(s, [unit], restore=True)      # a read
            self.check_connected(unit, tgt)
            port = self.busy_port(unit, tgt, 'data text')
        else:
            port = self.busy_port('%s@%s' % (unit, self.emu_port(s, unit)), tgt, 'data text')
        log = []
        try:
            proto = self.mods_protocol(s, unit, tgt, log)
            if proto < 0:
                return ['fail: ' + self.protocol_unknown('data text')]
            if proto >= modsteps.READ_PROTOCOL and '/' in rel:
                return ['fail: the loader answers TELOS protocol %d (no /mods route): READ reads a top-level name '
                        '(%s or a listed entry), not %s' % (proto, ', '.join(modsteps.READ_NAMES), path)]
            rc = self.mods_get(s, unit, tgt, log, rel, out, proto)
        finally:
            port.release()
            with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
                fh.write('$ data text %s\n%s\n' % (path, '\n'.join(log)))
        if rc or not os.path.isfile(out):
            return ['fail: modsgate get %s exit %d (log in %s)' % (rel, rc, os.path.join(folder, 'steps.log'))]
        with open(out, 'rb') as fh:
            body = fh.read()
        lines = body.decode('latin-1').splitlines()
        cut = len(lines) > 60
        return ['ok: %s, %d bytes, %d line(s)%s' % (out, len(body), len(lines), ', the first 60:' if cut else ':')] + \
            ['  ' + l for l in lines[:60]]

    def t_data(self, s, a):
        """The data store on the unit or its emulator, into or from the evidence folder: ls and
        get (analogrun, or digirun on the Digitone), and put, clear and roundtrip through
        analogrun's `data`, which asks the local write policy first (on the Digitone too: the
        data store RPC is the same) and keeps a copy of what it replaces."""
        tgt = self.target(a.get('target'))
        op = a.get('op')
        path = a.get('path') or ''
        if op not in DATA_OPS:
            raise Refused('op is one of %s' % ', '.join(DATA_OPS))
        if not path.startswith('/'):
            raise Refused("path is a data store path starting with '/' ('/' lists the roots)")
        if op == 'text':
            return self.data_text(s, a, tgt, path)
        u = self.unit(a.get('unit'), need_runner='data')
        write = op in ('put', 'clear', 'roundtrip')
        if a.get('to') and op != 'roundtrip':
            raise Refused('to is for roundtrip')
        if u['runner'] == 'digirun' and not write:
            script = os.path.join(need(DIGIHEALTH, 'digihealth', 'the Digitone/Digitakt runner (digihealth)'),
                                  'tools', 'digirun.py')
        else:
            script = runner()
        slug = re.sub(r'[^\w-]+', '_', path.strip('/'))[:40] or 'root'
        now = time.strftime('%H%M%S')
        folder = s.folder(a['unit'])
        args = [op, path]
        if not write:
            name = a.get('name') or 'data-%s-%s-%s.%s' % (op, slug, now, 'bin' if op == 'get' else 'txt')
            if re.search(r'[\\/:]', name):
                raise Refused('name is a bare file name')
            out = os.path.join(folder, name)
            args += [out] if op == 'get' else []
        else:
            if op == 'put':
                src = a.get('file') or ''
                src = src if os.path.isabs(src) else os.path.join(folder, src)
                if not os.path.isfile(src):
                    raise Refused('put needs file: an object from data get (a bare name in this session\'s '
                                  'evidence folder, or a full path); no file %s' % src)
                args += [src]
            elif op == 'clear':
                args += [os.path.join(folder, 'data-clear-%s-%s-before.bin' % (slug, now))]
            else:
                args += [os.path.join(folder, 'data-roundtrip-%s-%s' % (slug, now))]
                args += ['--to', a['to']] if a.get('to') else []
            args += (['--name', a['slot_name']] if a.get('slot_name') else []) + ['--yes']
        if tgt == 'hardware':
            self.check_hardware(s, [a['unit']], restore=op == 'ls')
            self.check_connected(a['unit'], tgt)
            where = u['port']
            port = self.busy_port(a['unit'], tgt, 'data %s' % op)
        else:
            where = self.emu_port(s, a['unit'])
            port = self.busy_port('%s@%s' % (a['unit'], where), tgt, 'data %s' % op)
        try:
            cmd = [sys.executable, script, '--port', where, 'data'] + args
            if tgt == 'hardware':
                cmd = [sys.executable, ELKLOCK, 'run', a['unit'], '--'] + cmd
            r = subprocess.run(cmd, cwd=os.path.dirname(os.path.dirname(script)), env=s.env(),
                               capture_output=True, text=True, timeout=300 if write else 120, **NOWIN)
        finally:
            port.release()
        if tgt == 'emulator' and write:
            self.note_emu(s, a['unit'], 'data %s %s' % (op, path), True)
        text = r.stdout + r.stderr
        with open(os.path.join(folder, 'steps.log'), 'a', encoding='utf-8') as fh:
            fh.write('$ data %s\n%s' % (' '.join(args), text))
        lines = [l.rstrip() for l in text.splitlines() if l.strip() and not re.fullmatch(r'\s*[\d.]+ %', l)]
        if r.returncode:
            last = lines[-1].strip() if lines else 'exit %d' % r.returncode
            # analogrun exits 2 when the write policy (or a data store rule) refuses
            return ['%s: %s' % ('refused' if r.returncode == 2 else 'fail', last), 'folder: %s' % folder]
        if op == 'get':
            return ['ok: %s (%d bytes)' % (out, os.path.getsize(out) if os.path.isfile(out) else 0)]
        if write:
            return ['ok: ' + l.strip() for l in lines[-2:]] + ['folder: %s' % folder]
        with open(out, 'w', encoding='utf-8') as fh:
            fh.write(text)
        if tgt == 'hardware' and path.rstrip('/') == '/projects':     # for unit_state
            os.makedirs(os.path.join(STATE, 'unit-state'), exist_ok=True)
            write_json(os.path.join(STATE, 'unit-state', a['unit'] + '.json'),
                       {'time': time.time(), 'session': s.sid, 'projects': lines, 'listing': out})
        cut = len(lines) > 40
        return ['ok: %d line(s) for %s%s' % (len(lines), path, ', the first 40:' if cut else ':')] + \
            ['  ' + l for l in lines[:40]] + ['listing: %s' % out]

    def emu_audio_record(self, s, a):
        """The Digitone emulator's twelve Overbridge channels (digiemu's --ob-audio-port:
        frames of 12 big-endian int32 at 48 kHz) into a 32-bit float WAV, as asio_rec
        writes one, with its .channels.txt."""
        unit = a.get('unit')
        if (UNITS.get(unit) or {}).get('no_emu_audio'):
            raise Refused('no emulator audio for %s: %s' % (unit, UNITS[unit]['no_emu_audio']))
        e = self.emulators.get((s.sid, unit)) or {}
        if not e or e['proc'].poll() is not None:
            raise Refused('no %s emulator of this session is running: emulator start first' % unit)
        if not e.get('ob_audio'):
            raise Refused('this %s emulator gives no audio (its digiemu has no --ob-audio-port)' % unit)
        if a.get('tone'):
            raise Refused('the emulator has no audio input to play a tone into')
        secs = float(a.get('seconds') or 0)
        if not 0 < secs <= 120:
            raise Refused('seconds is 1..120')
        name = a.get('name') or 'rec-%s' % time.strftime('%H%M%S')
        if re.search(r'[\\/:]', name):
            raise Refused('name is a bare file name')
        wav = os.path.join(s.folder(unit), name if name.endswith('.wav') else name + '.wav')
        frames, want = 12 * 4, int(secs * 48000)
        data = bytearray()
        try:
            with socket.create_connection(('127.0.0.1', e['ob_audio']), timeout=10) as sock:
                sock.settimeout(30)                  # the emulator may run slower than real time
                while len(data) < want * frames:
                    got = sock.recv(1 << 16)
                    if not got:
                        break
                    data += got
        except OSError as exc:
            raise Refused('the emulator\'s audio link: %s' % exc)
        n = min(len(data) // frames, want)
        samples = struct.unpack('>%di' % (n * 12), bytes(data[:n * frames]))
        body = struct.pack('<%df' % len(samples), *(v / 2147483648.0 for v in samples))
        with open(wav, 'wb') as fh:
            fh.write(b'RIFF' + struct.pack('<I', 36 + len(body)) + b'WAVEfmt ' +
                     struct.pack('<IHHIIHH', 16, 3, 12, 48000, 48000 * 48, 48, 32) +
                     b'data' + struct.pack('<I', len(body)) + body)
        with open(os.path.splitext(wav)[0] + '.channels.txt', 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(OB_CHANNELS) + '\n')
        peaks = [max((abs(v) for v in samples[c::12]), default=0) / 2147483648.0 for c in range(12)]
        loud = ['%s %.3f' % (OB_CHANNELS[c], p) for c, p in enumerate(peaks) if p > 0.001]
        return ['%s: %s (%.2f s, 12 channels)' % ('ok' if n == want else 'fail', wav, n / 48000.0),
                'peaks: %s' % (', '.join(loud) or 'all silent')]

    def t_audio_record(self, s, a):
        if self.target(a.get('target') or 'hardware') == 'emulator':
            return self.emu_audio_record(s, a)
        u = self.unit(a.get('unit'))
        need(USB_AUDIO, 'usb_audio', 'audio recording')
        if not u['asio']:
            raise Refused('no ASIO driver known for %s' % a.get('unit'))
        secs = float(a.get('seconds') or 0)
        if not 0 < secs <= 120:
            raise Refused('seconds is 1..120')
        name = a.get('name') or 'rec-%s' % time.strftime('%H%M%S')
        if re.search(r'[\\/:]', name):
            raise Refused('name is a bare file name')
        self.check_hardware(s, [a['unit']], restore=not a.get('tone'))
        folder = s.folder(a['unit'])
        wav = os.path.join(folder, name if name.endswith('.wav') else name + '.wav')
        tool = (['asio_tone.py', u['asio'], wav, '%g' % secs, '0'] if a.get('tone')
                else ['asio_rec.py', 'rec', u['asio'], '%g' % secs, wav])
        tool[0] = os.path.join(USB_AUDIO, tool[0])
        port = self.busy_port('asio', 'hardware')
        try:
            r = run_tree([sys.executable, ELKLOCK, 'run', a['unit'], '--'] + AUDIO_PY + tool, secs + 60,
                         cwd=USB_AUDIO, env=s.env())
        finally:
            port.release()
        lines = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        if r.returncode:
            return ['fail: %s' % (lines[-1] if lines else 'exit %d' % r.returncode)]
        return ['ok: %s (%g s%s)' % (wav, secs, ', 997 Hz tone into the unit' if a.get('tone') else '')]

    def t_audio_check(self, s, a):
        need(USB_AUDIO, 'usb_audio', 'audio checks')
        op = a.get('op')
        if op not in ('dropouts', 'compare'):
            raise Refused("op is 'dropouts' or 'compare'")
        base = a.get('folder') or os.getcwd()
        path = lambda p: p if os.path.isabs(p) else os.path.join(base, p)
        wav = path(a.get('wav', ''))
        cmd = AUDIO_PY + [os.path.join(USB_AUDIO, 'audiocheck.py'), op]
        if op == 'compare':
            cmd += [path(a.get('ref', '')), wav, '--png', os.path.splitext(wav)[0] + '-compare.png']
        else:
            cmd += [wav]
        cmd += ['--quiet', '--log', os.path.splitext(wav)[0] + '-%s.log' % op]
        if a.get('channels'):
            cmd += ['--ch', str(a['channels'])]
        r = subprocess.run(cmd, cwd=USB_AUDIO, capture_output=True, text=True, timeout=300,
                           **NOWIN)
        lines = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        verdict = lines[-1] if lines else 'exit %d' % r.returncode
        return ['%s: %s' % ('pass' if r.returncode == 0 else 'fail', verdict)]

    def engine_job(self, s, a, verb, extra, label, approval_item=None, check=None, after=None):
        if not WINDOWS and sys.platform != 'darwin':
            raise Refused('Total Recall needs the Overbridge Engine, which Elektron makes for Windows '
                          'and macOS only')
        need(OBTR, 'obtr', 'Overbridge Total Recall (obtr.py)')
        u = self.unit(a.get('unit'))
        if not u.get('engine'):
            raise Refused('no Total Recall for %s (obtr.py does not know its state types)' % a['unit'])
        self.check_hardware(s, list(UNITS))       # the Engine is shared by every unit
        if approval_item:
            self.use_approval(s, a.get('approval'), approval_item, label, check)
        try:
            port = self.busy_port('engine', 'hardware')
        except Refused:
            if approval_item:
                self.give_back(a.get('approval'), approval_item)
            raise
        cmd = [sys.executable, ELKLOCK, 'run'] + list(UNITS) + ['--', sys.executable, OBTR, verb] + extra + \
              ['--device', u['engine']]
        job = Job(s, 'recall', a['unit'], 'hardware', label)

        def done(job, rc, out):
            lines = [l.strip() for l in out.splitlines() if l.strip()]
            job.state = 'pass' if rc == 0 else 'fail'
            if any('refused' in l.lower() or '10061' in l for l in lines):
                lines.append('the Overbridge Engine is not answering; restarting it needs %s\'s OK' % PERSON)
            job.lines = lines[-4:]
            if after:
                job.lines += after(job, rc)
            s.done.setdefault(a['unit'], []).append('%s %s' % (label, job.state.upper()))

        return self.start(job, cmd, os.path.dirname(OBTR), done, port)

    def note_take(self, s, unit, out, began):
        """A take that passed binds the restore items naming it in this session's gos made before
        it began: the item then covers that file as it is now (its sha256), and nothing else."""
        d, name, bound = sha256(out), os.path.basename(out), []
        with self.lock:
            for t, g in self.approvals.items():
                if g['session'] != s.sid or g.get('ended') or time.time() > g['expires'] or g['created'] > began:
                    continue
                for it in g['items']:
                    if tuple(it['item']) == ('restore-take', unit, name) and not it['used'] and not it.get('taken'):
                        it['taken'], it['taken_path'], it['taken_at'] = d, out, time.time()
                        bound.append(t)
            if bound:
                self.save_approvals()
        return ['go %s: its restore of the take %s now covers this file (sha256 %s)' % (t, name, d)
                for t in bound]

    def bound_takes(self, s, unit, name):
        """This session's gos whose restore of the take `name` on `unit` a take already bound."""
        with self.lock:
            return sorted(t for t, g in self.approvals.items() if g['session'] == s.sid and any(
                tuple(it['item']) == ('restore-take', unit, name) and it.get('taken') for it in g['items']))

    def t_recall_take(self, s, a):
        name = take_name(a.get('name') or 'recall-%s.bin' % time.strftime('%H%M%S'))
        self.unit(a.get('unit'))
        out = os.path.join(s.folder(a['unit']), name)
        # obtr opens the image 'wb': a second take under a name would destroy the one a go's
        # restore is bound to, so refuse before obtr runs.
        bound = self.bound_takes(s, a['unit'], name)
        if bound:
            raise Refused('go %s already bound its restore to the take %s: a second take under that name '
                          'would overwrite it; take under another name' % (', '.join(bound), name))
        if os.path.exists(out):
            raise Refused('%s is already in this session\'s run folder: take under another name' % name)
        began = time.time()

        def after(job, rc):
            ok = rc == 0 and os.path.isfile(out) and os.path.isfile(os.path.splitext(out)[0] + '.json')
            return self.note_take(s, a['unit'], out, began) if ok else []
        return self.engine_job(s, a, 'take', [out], 'recall take ' + name, after=after)

    def t_recall_restore(self, s, a):
        self.unit(a.get('unit'))
        img = os.path.abspath(a.get('image', ''))
        if not os.path.isfile(img) or not os.path.isfile(os.path.splitext(img)[0] + '.json'):
            raise Refused('no image %s with its session .json beside it (from recall_take)' % img)
        d = sha256(img)
        item, check = ('restore', a['unit'], d), None
        # A go may name the image a take in the same go writes (it has no sha256 when the go is
        # asked for): that item covers only the file note_take bound to it, unchanged since.
        take = ('restore-take', a['unit'], os.path.basename(img))
        g = self.approvals.get(a.get('approval') or '') or {}
        if os.path.normcase(os.path.dirname(img)) == os.path.normcase(os.path.abspath(s.folder(a['unit']))) \
                and any(tuple(it['item']) == take for it in g.get('items', [])):
            item, check = take, (lambda it: it.get('taken') == d and
                                 os.path.normcase(it.get('taken_path') or '') == os.path.normcase(img))
        return self.engine_job(s, a, 'restore', [img, '--answer-timeout', '120'],
                               'recall restore ' + os.path.basename(img), item, check)

    # -- batches: one plan or flash run many times in the emulator, across variants --

    def t_batch(self, s, a):
        """Each run boots a fresh headless emulator of its own (not the session's emulator, which
        stays as it is), runs the plan or flash, and ends it; batch.py orders, caps and sums them
        up. A counting batch never records an emulator pass. A gate batch (gate) does: it runs
        each of several hardware plans once, side by side, each on a fresh emulator (resuming its
        setup snapshot where it has snapshot-after), and a run that passes is recorded like
        run_plan's. Plans whose pass still stands are left out (unless force)."""
        if any(a.get(k) is not None for k in TIMING_OPTS):
            raise Refused('batch runs have no timing option or CPU gate yet: run_plan with timing (one plan at a time)')
        if a.get('stop'):
            j = self.jobs.get(a['stop'])
            if not j or not j.batch or j.sess is not s:
                raise Refused('no batch %s of this session' % a['stop'])
            j.batch.stop()
            return ['ok: %s starts no more runs; the %s' % (j.id, j.batch.progress())]
        gate = bool(a.get('gate'))
        given = a.get('variants') or []
        if a.get('plans'):
            if not gate:
                raise Refused('plans (a list) is for a gate batch: add gate true, or give plan and variants')
            if given or a.get('plan'):
                raise Refused('give plans, or plan/variants, not both')
            if not isinstance(a['plans'], list) or not all(isinstance(p, str) for p in a['plans']):
                raise Refused('plans is a list of plan files')
            given = [{'plan': p} for p in a['plans']]
        if gate:
            if a.get('image') or any(isinstance(v, dict) and v.get('image') for v in given):
                raise Refused('a gate batch runs plans; a flash on its own is gated with flash target emulator')
            if a.get('runs') not in (None, 1):
                raise Refused('a gate batch runs each plan once: leave runs out')
            given = given or ([{}] if a.get('plan') else [])
            if not 1 <= len(given) <= GATE_PLANS_MAX or not all(isinstance(v, dict) for v in given):
                raise Refused('a gate batch takes plans: a list of 1-%d plan files (or variants with a plan '
                              'each), each run once' % GATE_PLANS_MAX)
            if not all(v.get('plan') or a.get('plan') for v in given):
                raise Refused('a gate batch takes plans: give plans, or a plan for every variant')
        else:
            if bool(a.get('plan')) == bool(a.get('image')):
                raise Refused('give plan (a plan file) or image (an OS .syx to flash), and variants')
            if not 1 <= len(given) <= 6 or not all(isinstance(v, dict) for v in given):
                raise Refused('variants is a list of 1-6 objects {name, build, image or plan}: each boots '
                              'build (else the batch\'s build), then flashes its image or runs its plan')
        runs = 1 if gate else int(a.get('runs') or 10)
        parallel = int(a.get('parallel') or batch.PARALLEL_DEFAULT)
        if not 1 <= runs <= 200 or not 1 <= parallel <= 8:
            raise Refused('runs (per variant) is 1-200, parallel 1-8')
        seed = int(a['seed']) if a.get('seed') is not None else secrets.randbelow(10 ** 6)
        flash = bool(a.get('image'))
        minutes = min(max(int(a.get('minutes') or (10 if flash else 20)), 1), 60)
        variants, units, notes = [], set(), []
        for i, v in enumerate(given):
            info = None if flash else self.plan_info(v.get('plan') or a['plan'])
            # a gate plan that names its OS (os = FILE) boots that file unless its variant gives a
            # build, so plans on different OS files gate in one batch
            build = v.get('build') or (gate and info['os_file']) or a.get('build') or ''
            build = os.path.abspath(build)
            if not os.path.isfile(build) or not build.lower().endswith('.syx'):
                raise Refused('%s %d: build is the OS .syx its emulator boots' % ('plan' if gate else 'variant', i + 1))
            x = dict(name=str(v.get('name') or chr(65 + i)), build=build)
            if flash:
                x['image'] = os.path.abspath(v.get('image') or a['image'])
                if not os.path.isfile(x['image']) or not x['image'].lower().endswith('.syx'):
                    raise Refused('variant %s: no OS .syx file %s' % (x['name'], x['image']))
                units.add(a.get('unit'))
            else:
                x['info'] = info
                if info.get('owner_clear'):
                    raise Refused('%s has owner-mods = clear-for-run: batches do not clear and restore the owner '
                                  'store; run it with run_plan target emulator' % info['name'])
                if info['stages'] and not gate:
                    raise Refused('%s has power-cycle, replug-usb, usb-audio or mods steps: batches do not run those yet, run it with '
                                  'run_plan target emulator (a gate batch runs only its start runs)'
                                  % info['name'])
                units.add(info['unit'])
            if gate:
                info = x['info']
                if info['emulator']:
                    raise Refused('%s is an emulator plan: a gate batch runs hardware plans (each run gets '
                                  'its emulator twin)' % info['path'])
                if not v.get('name'):
                    x['name'] = info['name']
                    while any(y['name'] == x['name'] for y in variants):
                        x['name'] += '+'
                x['gate'] = True
                x['os'] = sha256(build)
                if info['os_sha'] and x['os'] != info['os_sha']:
                    raise Refused('%s runs on %s (os =), and its gate run would boot %s: give that file as '
                                  'its build' % (info['name'], os.path.basename(info['os_file']),
                                                 os.path.basename(build)))
            variants.append(x)
        if len({v['name'] for v in variants}) < len(variants):
            raise Refused('variant names must differ')
        if gate and len({(v['info']['key'], v['os']) for v in variants}) < len(variants):
            raise Refused('the same plan twice on the same build: a gate batch runs each plan once')
        if gate:
            # proposal A and B: besides its own run, each plan runs from every start its go needs
            # (the unit's required built-in starts, and those its `say contrast` lines name),
            # each on a fresh emulator of its own; a plan whose contrast names `fresh` stops
            # there, so its own pass comes from run_plan after the plan that leaves its start
            # A plan with power-cycle steps: batches do not power cycle yet, so its own pass comes
            # from run_plan target emulator, and the gate runs only its start runs, each up to its
            # first power cycle: a start run that must stop in a section before it never reaches it.
            runs_of = []
            for v in variants:
                u_, home = v['info']['unit'], v['info'].get('home')
                want, have = starts_needed(v['info']), unit_starts(u_)
                if v['info']['stages']:
                    name = v['info']['name']
                    if home:             # its own pass: run_plan builds the start, then runs its parts
                        notes.append('%s: its own pass from start %s comes from run_plan target emulator with build '
                                     '(it builds the start on a fresh emulator first)' % (name, home))
                    before = set()          # the sections wholly before the first power cycle or mods step
                    for n, ls in v['info']['steps']:
                        if any(is_stage_step(l) for l in ls):
                            break
                        before.add(n)
                    late = {st for st, e in want.items() if e not in before}
                    if late:
                        notes.append('%s: its runs from start %s reach a power cycle or mods step, which batches do '
                                     'not run yet: run_plan target emulator with start = START and build runs each'
                                     % (name, ', '.join(sorted(late))))
                    if len(late) < len(want):
                        notes.append('%s: start runs %s only, each up to its first power cycle or mods step; its own '
                                     'pass comes from run_plan target emulator' % (
                                         name, ', '.join(sorted(set(want) - late))))
                    runs_of += [dict(v, name='%s @%s' % (v['name'], st), start=st, expect=expect, power_cut=True,
                                     start_plan=have.get(st),
                                     start_chain=start_chain(u_, st) if have.get(st) else None)
                                for st, expect in sorted(want.items()) if st not in late]
                    continue
                if home:                 # start = START: its own run (and pass) from that start
                    runs_of.append(dict(v, name='%s (from %s)' % (v['name'], home), home=home,
                                        start_plan=have[home], start_chain=start_chain(u_, home)))
                elif 'fresh' not in want:
                    runs_of.append(v)
                for st, expect in sorted(want.items()):
                    runs_of.append(dict(v, name='%s @%s' % (v['name'], st), start=st, expect=expect,
                                        start_plan=have.get(st),
                                        start_chain=start_chain(u_, st) if have.get(st) else None))
            variants = runs_of
        if len(units) != 1:
            raise Refused('every variant runs on one unit' if flash or len(units) > 1 else 'give unit')
        if gate and not variants:
            return ['ok: nothing to gate here: no start runs needed'] + notes
        unit = units.pop()
        u = self.unit(unit)
        digi = u.get('emulator') == 'digiemu'
        if digi:
            # each run copies a settled card (~300 MB) and boots digiemu in WSL: a few at a time
            need(DIGIEMU, 'digiemu', 'the Digitone/Digitakt emulator (digiemu)')
            if not a.get('parallel'):
                parallel = min(parallel, DIGI_PARALLEL_MAX)
            if parallel > DIGI_PARALLEL_MAX:
                raise Refused('%s batches run at most %d at a time (each digiemu copies ~300 MB '
                              'and takes a CPU core)' % (unit, DIGI_PARALLEL_MAX))
        elif not u.get('emu_exe'):
            raise Refused('no emulator for %s' % unit)
        else:
            need(ANALOG_EMU, 'analog_emu', 'the analog-emu emulators')
        need(ELKFLASH, 'elkflash', 'elkflash')
        flash or runner()
        if not flash and any(v['info']['din'] for v in variants) and not self.emu_has_din(unit):
            raise Refused(self.no_emu_din(unit))
        kept = []
        if gate and not a.get('force'):
            # Re-gate only what changed: a plan whose pass still stands (same steps, refs, OS file
            # it flashes, the same build booted, from a known start: a fresh emulator or a setup
            # snapshot) keeps it and is not run again.
            for v in list(variants):
                if v.get('start'):
                    e = self.find_start(v['info']['key'], v['os'], v['start'], v['expect'])
                    if e:
                        kept.append('kept: %s, unchanged since it %s (%s)' % (v['name'], e.get('line', 'ran'),
                                                                                e.get('run_dir')))
                        variants.remove(v)
                    continue
                ep = self.plan_pass(v['info'])
                known = ('built-in start ' + v['home'],) if v.get('home') else KNOWN_STARTS
                stale = None
                if v['info']['flash_sha'] and not v.get('home'):
                    # a flash between fixed OS files: kept only while its cached gate stands
                    _fp, stale = self.fixed_pass(v['info']['unit'], v['info']['key'], v['info']['flash_sha'], v['os'])
                if ep and ep.get('os') == v['os'] and ep.get('start') in known and not stale:
                    kept.append('kept: %s, unchanged since its pass (%s)' % (
                        v['name'], ep.get('run_dir') or stamp(ep['time'])))
                    variants.remove(v)
            if not variants:
                return ['ok: nothing to gate: every plan\'s pass still stands (force runs them again)'] + kept + notes
        snapshot = bool(a.get('snapshot'))
        if gate:
            # setup inside each plan (snapshot-after): its setup runs once per build and is
            # resumed, as run_plan does; plans with the same setup share one snapshot
            snap_ok = lambda v: v['info']['setup'] and not v['info']['flash'] and not v.get('start_plan')
            can_snap = self.emu_has_snapshots(unit)
            snapshot = a.get('snapshot') is not False and any(snap_ok(v) for v in variants) and can_snap
            for v in variants:
                v['snapshot'] = bool(snapshot and snap_ok(v))
                # a built-in start is built once per build and kept as a snapshot where it can be
                # (not yet on digiemu: its starts are built in each run)
                v['start_snap'] = bool(v.get('start_plan') and can_snap and not digi)
            if snapshot:
                self.prune_snapshots()
        elif snapshot:
            # Every resumed run starts at the same emulated moment: for steps whose timing does not
            # matter, never to measure something timing-dependent (that is why it is off by default)
            if flash:
                raise Refused('snapshot is for plan batches (a flash batch boots each run fresh)')
            for v in variants:
                i = v['info']
                if not i['setup'] or i['emulator'] or i['flash']:
                    raise Refused('variant %s: snapshot needs a hardware plan with snapshot-after and no '
                                  'flash (%s)' % (v['name'], i['name']))
                v['snapshot'] = True
            if not self.emu_has_snapshots(unit):
                raise Refused('this %s has no --stdin-commands, so no snapshots'
                              % ('digiemu\'s usbrun.py' if digi else 'analog-emu'))
            self.prune_snapshots()
        # each variant's label names only what differs between them
        parts = lambda v: [('build', os.path.basename(v['build'])),
                           ('what', os.path.basename(v['image']) if flash else v['info']['name'])]
        vary = {k for k, _ in parts(variants[0]) if len({dict(parts(v))[k] for v in variants}) > 1} or {'build'}
        for v in variants:
            v['label'] = ' + '.join(x for k, x in parts(v) if k in vary)
        if gate:
            n_plans = len({v['info']['path'] for v in variants})
            desc = 'gate %d plan(s)' % n_plans + (', %d run(s)' % len(variants) if len(variants) > n_plans else '')
        else:
            desc = 'batch %s x%d' % (os.path.basename(a['image']) if flash else variants[0]['info']['name'], runs)
        job = Job(s, 'batch', unit, 'emulator', desc)
        folder = os.path.join(s.folder(unit), ('gate-' if gate else 'batch-') + job.id)
        os.makedirs(folder)
        self.prune_emu_copies_soon()
        write_json(os.path.join(folder, 'batch.json'), dict(
            unit=unit, kind='gate' if gate else 'flash' if flash else 'plan', runs=runs, parallel=parallel,
            seed=seed, minutes=minutes, snapshot=snapshot, kept=kept,
            variants=[{k: (v[k] if k != 'info' else v[k]['path']) for k in v} for v in variants]))
        locks, locks_guard = {}, threading.Lock()

        def gate_one(n, v):
            # A gate run takes (or waits for) its setup snapshot itself, so plans without one
            # start at once instead of waiting for every setup; one setup run per snapshot key
            if v.get('start_snap'):
                with locks_guard:
                    lock = locks.setdefault('start:' + self.start_key(unit, v['build'], v['start_chain']),
                                            threading.Lock())
                with lock:
                    why = self.batch_start(s, unit, v, minutes, folder)
                if why:
                    return dict(outcome='error', line=why)
            if v.get('snapshot'):
                with locks_guard:
                    lock = locks.setdefault(self.snapshot_key(v['info'], v['build']), threading.Lock())
                with lock:
                    why = self.batch_snapshot(s, unit, v, minutes, folder)
                if why:
                    return dict(outcome='fail', line=why)
            return self.batch_run(s, unit, flash, minutes, folder, n, v)
        job.batch = b = batch.Batch(variants, runs, parallel, seed, folder, gate_one if gate else
                                    lambda n, v: self.batch_run(s, unit, flash, minutes, folder, n, v))
        with self.lock:
            self.jobs[job.id] = job

        def work():
            try:
                snaps = [v for v in variants if v.get('snapshot')]
                if snaps and not gate:
                    # each setup once, a few at a time: the first plan of each setup takes (or finds)
                    # the snapshot, the others with the same setup then find it stored
                    first, rest, seen = [], [], set()
                    for v in snaps:
                        k = self.snapshot_key(v['info'], v['build'])
                        (rest if k in seen else first).append(v)
                        seen.add(k)
                    why = []
                    for group in (first, rest):
                        with ThreadPoolExecutor(parallel) as ex:
                            why += [w for w in ex.map(lambda v: self.batch_snapshot(s, unit, v, minutes, folder),
                                                      group) if w]
                        if why:
                            break
                    if why:
                        job.state, job.lines = 'fail', why[:3] + ['no runs made: results %s' % folder]
                        return
                b.run()
                job.state = 'stopped' if b.stopped.is_set() else 'done'
                if gate:
                    job.lines = self.gate_lines(variants, b.results, parallel, len(snaps),
                                                b.stopped.is_set()) + kept + notes
                    if any(r['outcome'] != 'pass' for r in b.results) or b.stopped.is_set():
                        job.state = 'fail' if not b.stopped.is_set() else 'stopped'
                    job.lines.append('results: %s' % folder)
                else:
                    job.lines = ['%d runs, %d variant(s), %d at a time, seed %d%s%s' % (
                        len(b.results), len(variants), parallel, seed,
                        ', resumed from setup snapshots' if snapshot else '',
                        ' (stopped early: no p-value means much)' if b.stopped.is_set() else '')]
                    job.lines += batch.summarize(variants, b.results) + [
                        'results: %s (a run that did not pass keeps its rNN folder)' % folder]
                with open(os.path.join(folder, 'summary.txt'), 'w', encoding='utf-8') as fh:
                    fh.write('\n'.join(job.lines) + '\n')
            except Exception as e:                # noqa: BLE001 - becomes the batch's verdict
                job.state, job.lines = 'fail', ['%s: %s (results so far: %s)' % (type(e).__name__, e, folder)]
            finally:
                job.ended = time.time()
                self.last_use = time.time()
                self.log_line({'session': s.sid, 'job': job.id, 'end': job.state, 'lines': job.lines[:3]})

        threading.Thread(target=work, daemon=True).start()
        if gate:
            return ['running: %s, each once on a fresh emulator, %d at a time%s; status with run_id %s '
                    'waits for its end' % (job.desc, parallel, ', setups from snapshots' if snapshot else '',
                                           job.id)] + kept + notes
        return ['running: %s, %d runs (%d variant(s) x %d), %d at a time, seed %d%s; status with run_id %s '
                'waits for its end' % (job.desc, len(b.plan), len(variants), runs, parallel, seed,
                                       ', each variant\'s setup snapshot first' if snapshot else '', job.id)]

    def gate_lines(self, variants, results, parallel, snaps, stopped):
        """A gate batch's verdict: a line per plan (recorded, or why not), then what an emulator
        run leaves untested or shortens, as run_plan says it."""
        by = {r['variant']: r for r in results}
        main = [v for v in variants if not v.get('start')]
        starts = [v for v in variants if v.get('start')]
        good = lambda vs: sum((by.get(v['name']) or {}).get('outcome') == 'pass' for v in vs)
        lines = ['%d of %d plan(s) passed and recorded as their emulator pass%s, %d at a time%s%s' % (
            good(main), len(main), '; %d of %d start run(s) went as their plans say' % (good(starts), len(starts))
            if starts else '', parallel, ', %d resumed a setup snapshot' % snaps if snaps else '',
            ' (stopped early)' if stopped else '')]
        for v in variants:
            r = by.get(v['name'])
            if not r:
                lines.append('%s: not run' % v['name'])
            elif r['outcome'] == 'pass':
                lines.append('%s: %s, recorded (%s)' % (v['name'], 'PASS' if not v.get('start') else r.get('line'),
                                                       r.get('run_dir')))
            else:
                lines.append('%s: %s: %s (%s)' % (v['name'], r['outcome'].upper(), r.get('line') or '',
                                                   r.get('run_dir') or r.get('folder')))
        seen = set()
        for v in variants:
            if v['info']['path'] in seen:
                continue
            seen.add(v['info']['path'])
            lines += ['%s: not tested here (skipped in the emulator): %s' % (v['info']['name'], h)
                      for h in hand_steps(v['info']['steps'])]
            lines += ['%s: short here (%g s in the emulator, in full on the unit): %s' % (v['info']['name'], AUDIO_WAIT_EMULATOR, w)
                      for w in v['info']['audio_waits']]
        return lines

    def batch_emulator(self, unit, build, work, minutes, snapshot=None, din=False, setup_key=None,
                       require=False):
        """A fresh headless emulator of `build` for one batch run, in `work`, on a port of its own;
        with `snapshot`, resuming that file (or, if it does not exist, saving to it on `save`);
        with `din`, its DIN MIDI on a port of its own too. -> (proc, address, None, DIN address or
        None), or (proc or None, None, why, None) when it did not come up. For the Digitone, proc
        is digiemu's emulator dict (end_emulator stops either), and setup_key (require) its setup
        snapshot, as for digiemu_launch."""
        if UNITS[unit].get('emulator') == 'digiemu':
            try:
                e, text = self.digiemu_launch(build, minutes, 'b-%s' % hashlib.sha256(work.encode()).hexdigest()[:12],
                                              work, os.path.join(work, 'firmware'), setup_key=setup_key,
                                              require=require)
                e['resumed'] = 'resuming setup snapshot' in text
            except Refused as why:
                return None, None, str(why), None
            if din and not e.get('din'):
                self.end_emulator(e)
                return None, None, self.no_emu_din(unit), None
            return e, e['address'], None, e.get('din') if din else None
        exe = os.path.join(ANALOG_EMU, UNITS[unit]['emu_exe'])
        cmd = [exe, build, '--flash', os.path.join(work, 'flash.img'), '--no-audio', '--headless',
               '--no-midi', '--after', str(minutes * 60 + 120)]
        if UNITS[unit].get('emu_card'):
            shutil.copyfile(UNITS[unit]['emu_card'], os.path.join(work, 'card.img'))
            cmd[1:1] = ['--card', os.path.join(work, 'card.img')]
        if snapshot:
            cmd += ['--snapshot', snapshot, '--stdin-commands']
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            tcp = probe.getsockname()[1]
        try:
            cmd += ['--usb-midi-tcp', '127.0.0.1:%d' % tcp] + self.emu_usb_args(unit)
        except Refused as why:
            return None, None, str(why), None
        addr = 'tcp:127.0.0.1:%d' % tcp
        din_addr = None
        if din:
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                din_addr = 'tcp:127.0.0.1:%d' % probe.getsockname()[1]
            cmd += ['--din-midi-tcp', din_addr[len('tcp:'):]]
        log_path = os.path.join(work, 'emulator.log')
        with open(log_path, 'w', encoding='utf-8') as log:
            proc = subprocess.Popen(cmd, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.PIPE if snapshot else None, **NOWIN)
        for _ in range(50):                       # until its ports listen
            time.sleep(0.2)
            with open(log_path, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
            if ('usb midi tcp: listening' in text and (not din or 'din midi tcp: listening' in text)
                    or proc.poll() is not None):
                break
        if 'usb midi tcp: listening' not in text or din and 'din midi tcp: listening' not in text:
            return proc, None, 'the emulator did not open its port%s' % ('s' if din else ''), None
        for _ in range(30):                       # until the OS answers (the port listens first)
            try:
                if subprocess.run([sys.executable, '-m', 'elkflash', 'info', '--port', addr, '--timeout', '1'],
                                  cwd=ELKFLASH, capture_output=True, timeout=10, **NOWIN).returncode == 0:
                    return proc, addr, None, din_addr
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1)
        return proc, None, 'the emulator\'s OS never answered', None

    def end_emulator(self, proc):
        if isinstance(proc, dict):                # a Digitone emulator: stop it inside WSL too
            self.stop_emulator(proc)
        elif proc:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def batch_plan(self, info, work, title, sections=None, out=None):
        """A twin of the plan for one batch run (all of it, or only `sections`), its run folder in
        `work` (or `out`): runs going at once must not share testplan's per-second run folder
        names. `wait N audio` is short here, as in every emulator twin."""
        g = info['settings'].get
        lines = ['# written by elkbench for %s of %s' % (title, info['path']),
                 'include = %s' % info['path'], 'emulator = yes', 'din =', 'record-refs = no',
                 'refs = %s' % info['refs'], 'out = %s' % (out or work)]
        lines += ['%s = %s' % (k, info['rel'](g(k))) for k in ('flash', 'os', 'audio-tools', 'elkflash') if g(k)]
        if g('flash') and not g('elkflash') and ELKFLASH:
            lines.append('elkflash = %s' % ELKFLASH)
        if sections is None and info.get('audio_waits'):
            sections = info['steps']
        if sections is not None:
            sections = emulator_steps(sections)
            lines.append('name = %s (%s)' % (info['name'], title))
            for name, body in sections:
                lines += ['', '[%s]' % name] + body
        plan = os.path.join(work, 'plan.txt')
        with open(plan, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        return plan

    def plan_run_dir(self, out):
        """-> the run folder an analogrun run's verdict line names, or None."""
        m = next((re.search(r' - (.+)$', l) for l in out.splitlines() if handover.VERDICT.search(l)), None)
        return m.group(1).strip() if m else None

    def plan_outcome(self, rc, out):
        """-> (passed, line) of an analogrun run: its first failure, else its last line."""
        out = [l.strip() for l in out.splitlines() if l.strip()]
        m = next((re.search(r' - (.+)$', l) for l in out if handover.VERDICT.search(l)), None)
        summ = read_json(os.path.join(m.group(1).strip(), 'summary.json'), {}) if m else {}
        first = next((l[len('first failure, '):] for l in out if l.startswith('first failure, ')), None)
        return rc == 0 and bool(summ.get('pass')), first or next(
            (l for l in out if l.startswith('FAIL ')), None) or (out or ['exit %d' % rc])[-1]

    def batch_snapshot(self, s, unit, v, minutes, folder):
        """Before a snapshot batch's runs: v's setup snapshot, from the store when one of the
        same key is there, else taken now by a setup run that has to pass (kept like run_plan's,
        so later runs and batches reuse it). -> None, or why the batch cannot go on."""
        info, cut = v['info'], v['info']['setup']
        key = self.snapshot_key(info, v['build'])
        digi = UNITS[unit].get('emulator') == 'digiemu'
        # digiemu stores the pair (machine, +Drive) in its own home by key: here only its .json
        v['store'] = store = os.path.join(SNAPS, key + ('.digi' if digi else '.snap'))
        if digi:
            v['digi_key'] = key
        if (digi or os.path.isfile(store)) and os.path.isfile(store + '.json'):
            os.utime(store + '.json')                  # last use, for prune_snapshots
            return None
        work = os.path.join(folder, 'setup-%s' % re.sub(r'\W+', '-', v['name']))
        os.makedirs(work)
        live = os.path.join(work, 'setup.snap')
        stored = False
        proc, addr, why, din = self.batch_emulator(unit, v['build'], work, minutes, snapshot=None if digi else live,
                                                   din=info['din'], setup_key=key if digi else None)
        try:
            if why:
                return 'variant %s: %s (%s)' % (v['name'], why, work)
            if digi and proc.get('resumed'):           # digiemu had it, this daemon had lost its .json
                write_json(store + '.json', {'plan': info['path'], 'setup_until': info['steps'][cut - 1][0],
                                             'run_dir': None, 'time': time.time()})
                stored = True
                return None
            plan = self.batch_plan(info, work, 'its setup', sections=info['steps'][:cut])
            guard = v.get('gate') and guards_projects(unit)
            if guard:                    # a gate's setup may write only the plan's slots too
                before = self.saved_projects(addr, os.path.join(work, 'projects', 'before'))
            env = dict(s.env(), **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
            p = subprocess.run([sys.executable, RUNNER, '--port', addr] +
                               (['--din', din] + self.emu_din_probe(s, unit, work) if din else []) +
                               ['--quiet', 'run', plan], cwd=ANALOGHEALTH,
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding='utf-8', errors='replace', timeout=minutes * 60, **NOWIN)
            ok, line = self.plan_outcome(p.returncode, p.stdout)
            if not ok:
                return 'variant %s: its setup did not pass: %s (%s)' % (v['name'], line, work)
            if guard:
                bad = project_changes(before, self.saved_projects(addr, os.path.join(work, 'projects', 'after')),
                                      plan_slots(info))
                if bad:
                    return 'variant %s: its setup wrote outside the plan\'s slots: %s (%s)' % (
                        v['name'], '; '.join(bad), work)
            if not save_snapshot_now(proc, dict(digi=digi, key=key, live=live,
                                                log=os.path.join(work, 'emulator.log'))):
                return 'variant %s: the emulator did not save its setup snapshot (%s)' % (v['name'], work)
            m = re.search(r': PASS \(.* - (.+)$', p.stdout, re.M)
            os.makedirs(os.path.dirname(store), exist_ok=True)
            if not digi:
                shutil.copyfile(live, store + '.tmp')
                os.replace(store + '.tmp', store)
            write_json(store + '.json', {'plan': info['path'], 'setup_until': info['steps'][cut - 1][0],
                                         'run_dir': m.group(1).strip() if m else None, 'time': time.time()})
            stored = True
            return None
        except subprocess.TimeoutExpired:
            return 'variant %s: its setup had no end after %d min (%s)' % (v['name'], minutes, work)
        except (RuntimeError, OSError) as e:
            return 'variant %s: could not read its saved projects: %s (%s)' % (v['name'], e, work)
        finally:
            self.end_emulator(proc)
            if stored:                                 # the store has it: the work folder keeps its logs only
                drop_emu_copies(work)

    def start_key(self, unit, build, chain):
        """What a built-in start's snapshot vouches for: the unit, the emulator binary, the build
        and card it booted, and the text of the start file and of each base it builds on, with
        the files its data steps put."""
        u = UNITS[unit]
        exe = os.path.join(ANALOG_EMU or '', u.get('emu_exe') or '')
        card = u.get('emu_card')
        parts = []
        for name, path, data in chain:
            with open(path, 'rb') as fh:
                text = fh.read()
            parts.append([name, hashlib.sha256(text).hexdigest(),
                          [[st[0], st[1], sha256(st[2]) if st[2] else None] + list(st[3:]) for st in data]])
        start = parts[0][1] if len(parts) == 1 and not parts[0][2] else parts   # one plain start: as before
        return hashlib.sha256(json.dumps({
            'unit': unit, 'emulator': sha256(exe) if os.path.isfile(exe) else None, 'build': sha256(build),
            'card': sha256(card) if card and os.path.isfile(card) else None,
            'start': start}, sort_keys=True).encode()).hexdigest()

    def start_data_step(self, s, addr, op, path, src, work, name=None):
        """One data store step of a start on the emulator at addr, through analogrun's `data`
        (the local write policy is asked, as for the data tool). -> (ok, output)."""
        script = runner()
        slug = re.sub(r'[^\w-]+', '_', path.strip('/'))[:40] or 'root'
        args = [op, path, src if op == 'put' else os.path.join(work, 'data-clear-%s-before.bin' % slug), '--yes']
        if name:
            args += ['--name', name]
        r = subprocess.run([sys.executable, script, '--port', addr, 'data'] + args,
                           cwd=os.path.dirname(os.path.dirname(script)), env=s.env(), capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=300, **NOWIN)
        return r.returncode == 0, '$ data %s\n%s%s' % (' '.join(args), r.stdout, r.stderr)

    def start_steps(self, s, unit, v, addr, work, minutes):
        """Build v's built-in start on the emulator at addr: for each start of its chain, base
        first, its data steps, then its own sections. -> None, or why the start was not built."""
        chain = v.get('start_chain') or start_chain(unit, v.get('start') or v['home'])
        os.makedirs(work, exist_ok=True)
        log = []
        try:
            for name, path, data in chain:
                sub = work if len(chain) == 1 else os.path.join(work, name)
                os.makedirs(sub, exist_ok=True)
                for op, where, src, *nm in data:
                    ok, text = self.start_data_step(s, addr, op, where, src, sub, nm[0] if nm else None)
                    log.append(text)
                    if not ok:
                        last = [l for l in text.splitlines() if l.strip()][-1:] or ['failed']
                        return 'start %s was not built: data %s %s: %s (%s)' % (name, op, where, last[0].strip(), sub)
                sinfo = self.plan_info(path)
                plan = self.batch_plan(sinfo, sub, 'start %s' % name, out=sub)
                # analogrun hands a Digitone or Digitakt plan to digirun, as in batch_run
                env = dict(s.env(), **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
                p = subprocess.run([sys.executable, RUNNER, '--port', addr, '--quiet', 'run', plan], cwd=ANALOGHEALTH,
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding='utf-8', errors='replace', timeout=minutes * 60, **NOWIN)
                log.append(p.stdout)
                ok, line = self.plan_outcome(p.returncode, p.stdout)
                if not ok:
                    return 'start %s was not built: %s (%s)' % (name, line, sub)
            return None
        finally:
            with open(os.path.join(work, 'start.log'), 'w', encoding='utf-8') as fh:
                fh.write('\n'.join(log))

    def batch_start(self, s, unit, v, minutes, folder):
        """Before a run from a built-in start: its snapshot, from the store when one of the same
        key is there, else built now by its start plan on a fresh emulator and saved.
        -> None, or why the run cannot go on."""
        st = v.get('start') or v['home']
        v['start_chain'] = v.get('start_chain') or start_chain(unit, st)
        key = self.start_key(unit, v['build'], v['start_chain'])
        v['start_store'] = store = os.path.join(SNAPS, 'start-%s-%s.snap' % (st, key[:32]))
        if os.path.isfile(store) and os.path.isfile(store + '.json'):
            os.utime(store + '.json')
            return None
        work = os.path.join(folder, 'start-%s-%s' % (st, key[:8]))
        os.makedirs(work, exist_ok=True)
        live = os.path.join(work, 'start.snap')
        stored = False
        proc, addr, why, _ = self.batch_emulator(unit, v['build'], work, minutes, snapshot=live)
        try:
            if why:
                return 'start %s: %s (%s)' % (st, why, work)
            why = self.start_steps(s, unit, v, addr, work, minutes)
            if why:
                return why
            proc.stdin.write(b'save\n')
            proc.stdin.flush()
            for _ in range(150):
                time.sleep(0.2)
                with open(os.path.join(work, 'emulator.log'), encoding='utf-8', errors='replace') as fh:
                    if 'saved ' + live in fh.read():
                        break
            else:
                return 'start %s: the emulator did not save its snapshot (%s)' % (st, work)
            os.makedirs(os.path.dirname(store), exist_ok=True)
            shutil.copyfile(live, store + '.tmp')
            os.replace(store + '.tmp', store)
            write_json(store + '.json', {'start': st, 'plan': v['start_plan'], 'run_dir': work,
                                         'time': time.time()})
            stored = True
            return None
        except subprocess.TimeoutExpired:
            return 'start %s had no end after %d min (%s)' % (st, minutes, work)
        finally:
            self.end_emulator(proc)
            if stored:                                 # the store has it: the work folder keeps start.log
                drop_emu_copies(work)

    def batch_run(self, s, unit, flash, minutes, folder, n, v):
        """One run of a batch in its own folder: a fresh emulator of v['build'] on a port of its
        own (resuming v's setup snapshot in a snapshot batch), then the flash or plan (only its
        steps after setup when resumed), then the emulator ends. A passing run's folder goes."""
        work = os.path.join(folder, 'r%02d' % n)
        os.makedirs(work)
        snap = None
        if v.get('start_store'):                       # a built-in start, resumed
            snap = os.path.join(work, 'start.snap')
            shutil.copyfile(v['start_store'], snap)
        elif v.get('store') and not v.get('digi_key'):
            snap = os.path.join(work, 'setup.snap')
            shutil.copyfile(v['store'], snap)
        proc, addr, why, din = self.batch_emulator(unit, v['build'], work, minutes, snapshot=snap,
                                                   din=not flash and v['info']['din'],
                                                   setup_key=v.get('digi_key'), require=bool(v.get('digi_key')))
        resumed = bool(snap or v.get('digi_key'))
        out, before = None, None
        try:
            if why:
                if v.get('digi_key') and 'no setup snapshot' in why:
                    try:                               # digiemu pruned it: the next gate takes it again
                        os.remove(v['store'] + '.json')
                    except OSError:
                        pass
                return dict(outcome='error', line=why, folder=work)
            image = v['image'] if flash else v['info']['flash']
            if isinstance(proc, dict) and image:       # digiemu reboots from the file the flash was written from
                shutil.copyfile(image, os.path.join(proc['firmware'], os.path.basename(image)))
            if v.get('start_plan') and not v.get('start_store'):    # no snapshots: build the start here
                why = self.start_steps(s, unit, v, addr, os.path.join(work, 'start'), minutes)
                if why:
                    return dict(outcome='error', line=why, folder=work)
            if v.get('gate'):
                # a gate run's evidence goes where run_plan's would (the plan's runs folder), not
                # into the batch folder, which loses its passing runs; and, as run_plan, it fails
                # on a write to a saved project outside the plan's slots
                g = v['info']['settings'].get
                out = os.path.join(v['info']['rel'](g('out', 'runs')), 'emu-%s' % s.sid[:8],
                                   '%s-r%02d%s' % (os.path.basename(folder), n,
                                                   '-' + (v.get('start') or v['home']) if v.get('start_plan') else ''))
                if guards_projects(unit):
                    try:
                        before = self.saved_projects(addr, os.path.join(work, 'projects', 'before'))
                    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                        return dict(outcome='fail', line='could not read the saved projects before the run: %s' % e,
                                    folder=work)
            if flash:
                cmd, cwd = [sys.executable, '-m', 'elkflash', 'upgrade', v['image'], *chunk_args(unit), '--port', addr, '--yes',
                            '--no-confirm', '--wait', '--quiet', '--log', os.path.join(work, 'elkflash.log'),
                            '--screenshot', os.path.join(work, 'after.png')], ELKFLASH
                if isinstance(proc, dict):
                    cmd += ['--wait-timeout', '400']     # a reboot is a cold boot and a settle
            else:
                info = v['info']
                secs = None
                if v.get('power_cut'):             # a start run of a power-cycle plan: up to its first power cycle
                    secs = stage_parts(info['steps'])[0]
                if v.get('store') and resumed:     # resumed after its setup
                    secs = (secs or info['steps'])[info['setup']:]
                plan = self.batch_plan(info, work, '%s run %d' % ('gate' if v.get('gate') else 'batch', n),
                                       sections=secs, out=out)
                cmd, cwd = [sys.executable, RUNNER, '--port', addr] + (
                    ['--din', din] + self.emu_din_probe(s, unit, work) if din else []) + [
                    '--quiet', 'run', plan], ANALOGHEALTH
            env = dict(s.env(), **({'DIGIRUN_PATH': os.path.join(DIGIHEALTH, 'tools')} if DIGIHEALTH else {}))
            try:
                p = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding='utf-8', errors='replace', timeout=minutes * 60, **NOWIN)
            except subprocess.TimeoutExpired:
                return dict(outcome='hang', line='no end after %d min' % minutes, folder=work)
            with open(os.path.join(work, 'run.log'), 'w', encoding='utf-8') as fh:
                fh.write(p.stdout)
            if flash:
                out = [l.strip() for l in p.stdout.splitlines() if l.strip()]
                ok, line = p.returncode == 0, (out or ['exit %d' % p.returncode])[-1]
                if ok:
                    rc, note = flash_os_check(out, v['image'])
                    ok, line = rc == 0, '%s (%s)' % (line, note)
            elif v.get('start'):                       # passes, or stops where its contrast says
                ok, line = start_verdict(v['expect'], p.returncode, self.plan_run_dir(p.stdout))
            else:
                ok, line = self.plan_outcome(p.returncode, p.stdout)
            if ok and before is not None:
                try:
                    now = self.saved_projects(addr, os.path.join(work, 'projects', 'after'))
                    bad = project_changes(before, now, plan_slots(v['info']))
                except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                    bad = ['could not read the saved projects after the run: %s' % e]
                if bad:
                    ok, line = False, 'write outside the plan\'s slots: %s' % '; '.join(bad)
        finally:
            self.end_emulator(proc)
        run_dir = None if flash else self.plan_run_dir(p.stdout)
        if ok and v.get('start'):
            info = v['info']
            self.record_start(info['key'], v['os'], v['start'], {
                'plan': info['path'], 'expect': v['expect'], 'ok': True, 'line': line, 'run_dir': run_dir,
                'via': 'gate batch %s' % os.path.basename(folder)})
        elif ok and v.get('gate'):
            info = v['info']
            self.record_pass(info['key'], {'plan': info['path'], 'run_dir': run_dir, 'unit': unit, 'os': v['os'],
                                           'start': 'built-in start ' + v['home'] if v.get('home') else
                                                    'a setup snapshot' if snap else 'a fresh emulator',
                                           'via': 'gate batch %s' % os.path.basename(folder)})
            if info['flash_sha']:
                self.record_pass(flash_key(unit, info['flash_sha'], v['os']),
                                 {'image': info['flash'], 'unit': unit, 'run_dir': run_dir, 'over': v['os']})
                # a gate run boots a fresh emulator on a fresh copy of config.toml's card
                self.record_fixed(unit, info['key'], info['flash_sha'], v['os'], {
                    'plan': info['path'], 'run_dir': run_dir, 'unit': unit, 'over': v['os'],
                    'via': 'gate batch %s' % os.path.basename(folder)},
                    not snap and not v.get('home') and not isinstance(proc, dict))
        if ok:
            shutil.rmtree(work, ignore_errors=True)
            return dict(outcome='pass', line=line, run_dir=run_dir)
        return dict(outcome='fail', line=line, folder=work, run_dir=run_dir)

# ---- the person's go ----------------------------------------------------------------------

def ask_person(title, text):
    """A Yes/No dialog on this PC's desktop, No by default; True only on a click on Yes.
    A session cannot answer it: that is what makes the token the person's. Linux: zenity on the
    desktop session; with no zenity or no desktop the answer is No (approval_fallback = 'thread'
    suits a headless machine)."""
    if not WINDOWS:
        if not shutil.which('zenity') or not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
            return False
        try:
            r = subprocess.run(['zenity', '--question', '--default-cancel', '--title', title, '--text', text,
                                '--timeout', str(DIALOG_TIMEOUT)], capture_output=True,
                               timeout=DIALOG_TIMEOUT + 30)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0
    u = C.WinDLL('user32')
    flags = 0x4 | 0x20 | 0x100 | 0x1000 | 0x10000 | 0x40000   # YESNO QUESTION DEFBUTTON2 SYSTEMMODAL SETFOREGROUND TOPMOST
    try:
        fn = u.MessageBoxTimeoutW
        fn.argtypes = [W.HWND, W.LPCWSTR, W.LPCWSTR, W.UINT, W.WORD, W.DWORD]
        rc = fn(None, text, title, flags, 0, DIALOG_TIMEOUT * 1000)
    except AttributeError:
        rc = u.MessageBoxW(None, text, title, flags)
    return rc == 6                                    # IDYES


# ---- tool list -----------------------------------------------------------------------------

S = lambda **p: {'type': 'object', 'properties': p, 'required': [k for k, v in p.items() if v.pop('req', False)]}
UNIT = lambda: {'type': 'string', 'enum': list(UNITS), 'req': True}
TARGET = lambda: {'type': 'string', 'enum': ['emulator', 'hardware'], 'req': True,
                  'description': 'emulator (this session\'s headless emulator, no claim) or hardware (needs your claim)'}
OVER = lambda: {'type': 'string', 'description': 'hardware: the OS .syx on the unit when it is flashed '
                                            '(the flash\'s emulator pass is of that transition); left out, the '
                                            'file this session flashed last'}
RESTORES = lambda: {'type': 'array', 'items': {'type': 'object', 'properties': {
    'unit': {'type': 'string'}, 'image': {'type': 'string', 'description': 'an image that exists now'},
    'take': {'type': 'string', 'description': 'instead of image: the name a recall_take under this go '
                                              'writes (the session run folder\'s {take}.bin)'}}}}
CLEAR_SLOTS = lambda: {'type': 'array', 'items': {'type': 'string'}, 'description':
                       'units whose test slots (clear_at_release, 121-128) may be copied to the run folder and '
                       'emptied between plans with clear_slots, one clear per entry (a unit may be named twice)'}
TIMING = lambda: dict(
    timing={'type': 'string', 'enum': ['off', 'unit', 'exact'],
            'description': 'emulator: analog-emu DTEMU_TIMING for a fresh emulator (default: the plan\'s timing =, '
                           'else config.toml [emulator] timing, else not set). unit/exact on the Rytm also run the '
                           'Sidecar\'s Overbridge stream and the CPU gate'},
    stream={'type': 'boolean', 'description': 'with timing: the Sidecar\'s Overbridge stream (Rytm; default on)'},
    cpu_gate={'type': 'boolean', 'description': 'with timing: analoghealth stats after boot settles; fail at '
                                                'cpu_fail %, risk above cpu_warn % (default on)'},
    cpu_warn={'type': 'number', 'description': 'CPU % above which a run passes with a margin risk (default 90)'},
    cpu_fail={'type': 'number', 'description': 'CPU % at or above which a run fails (default 95)'})
EMU_BUILD = lambda: {'type': 'string', 'description': 'emulator only: boot a fresh emulator of this OS '
                                                     '.syx first (replaces yours), instead of an emulator call'}
SECOND_TRY = lambda: {'type': 'boolean', 'description': (     # noqa: E731
    'ask that a plan ending in FAIL may run once more under this go (test slots emptied first; the first FAIL stays on '
    'record), that a flash proven to have sent nothing is tried once more, and that a flash sent whole with no OS after '
    'it is settled by a power cycle by hand; adds its lines to the go. Without it each item runs once')}
AGAIN = lambda what: {'type': 'boolean', 'description': (     # noqa: E731
    'hardware: the second try of %s under the same approval, when the go has the second-try line' % what)}
TOOLS = [
    ('claim', 'Claim units through elklock before any hardware call (prints the last handoff). '
              'Overbridge Total Recall needs all three.',
     S(unit={'type': ['string', 'array'], 'items': {'type': 'string'}, 'req': True,
             'description': 'rytm, a4, digitone, digitakt, all, or a list'},
       purpose={'type': 'string', 'req': True}, wait_minutes={'type': 'integer', 'description': '0-10, queue for a busy unit'},
       clear_restore_lock={'type': 'string', 'description': 'the id or link of %s\'s own message that clears the restore '
                           'lock of a unit another session left off its rest OS. Never without their word' % PERSON})),
    ('release', 'Release units: writes the elklock handoff note and a test-log row in the unit\'s runs folder. '
                'Asks for the stock OS back first. Where the unit sets clear_at_release, backs up and erases '
                'those test slots first and lists them empty; removes the +Drive ~T items this session\'s '
                'goes named (drive_items): +Drive root items by samplegate, then the root listed; /mods items '
                'by modsgate, then /mods listed by the Drive Loader (stock cannot list /mods, so a run '
                'removes those before its stock restore: a /mods folder this session\'s mods-remove removed '
                'and listed gone before its last flash, onto stock, counts as removed without a new listing).',
     S(unit={'type': ['string', 'array'], 'items': {'type': 'string'}, 'req': True},
       note={'type': 'string', 'req': True, 'description': 'state left: OS, project, menus'},
       accept_non_stock={'type': 'boolean', 'description': 'leave a non-stock OS on purpose (say why in note)'},
       accept_slots_left={'type': 'boolean', 'description': 'release although the test slots could not be '
                                                             'emptied (say why in note)'},
       accept_drive_left={'type': 'boolean', 'description': 'release although the run\'s +Drive items could '
                                                             'not all be removed (say why in note)'},
       accept_stock_cleared={'type': 'boolean', 'description': 'on stock (no TELOS, no /mods route): release '
                                                                'although no evidence of this session shows a run '
                                                                'TELOS put, /mods folder or pending .store.new gone; '
                                                                'it waives the proof, it does not clear the +Drive '
                                                                '(say in note how you know)'})),
    ('status', 'This session\'s claims and runs, or one run (run_id): waits until that run ends '
               '(up to wait_s) and gives its verdict. Call it again if it still answers running.',
     S(run_id={'type': 'string'},
       wait_s={'type': 'number', 'description': 'how long to wait for the run to end, 0-600 (default 300)'})),
    ('approve_plan', 'Ask the person for one go covering a whole hardware run: plans, flashes, recall '
                     'restores. Each needs its emulator pass first. Returns the token, or with the popup '
                     'fallback a run_id whose status gives it. With text_id and reply, records the typed '
                     'yes the person already gave to the posted approval_text instead of asking again.',
     S(plans={'type': 'array', 'items': {'type': 'string'}}, purpose={'type': 'string', 'req': True},
       flashes={'type': 'array', 'items': {'type': 'object', 'properties': {
           'unit': {'type': 'string'}, 'image': {'type': 'string'}, 'over': OVER()}}},
       recall_restores=RESTORES(), clear_slots=CLEAR_SLOTS(),
       second_try=SECOND_TRY(),
       handover={'type': 'boolean', 'description': 'ask that a run on the Rytm or A4 may pause at an unexpected state '
                                                   'for this session to look, send a few steps and go on; adds one '
                                                   'line to the go. Without it a run stops at its first failure'},
       drive_items={'type': 'array', 'items': {'type': 'object', 'properties': {
           'unit': {'type': 'string'}, 'path': {'type': 'string', 'description': '/~T NAME at the +Drive root, or a ~T folder or file below /mods'}}},
           'description': 'the +Drive ~T folders and files the run creates (Rytm); the release removes them'},
       text_id={'type': 'string', 'description': 'from approval_text: refuse if the request changed since'},
       reply={'type': 'string', 'description': 'the id or link of %s\'s typed yes to the approval_text you '
              'posted (with its text_id): records that yes without asking again; only where '
              'approval_fallback is thread or both' % PERSON})),
    ('approval_text', 'The go request approve_plan would make for the same arguments, exactly, and '
                      'its text_id, without asking anyone: refuses now if approve_plan would. Ask once in '
                      'your thread with %s, and after %s\'s typed yes call approve_plan with the text_id '
                      'and reply (their message id): no second request.' % (SHORT_REQUEST, PERSON),
     S(plans={'type': 'array', 'items': {'type': 'string'}}, purpose={'type': 'string', 'req': True},
       flashes={'type': 'array', 'items': {'type': 'object', 'properties': {
           'unit': {'type': 'string'}, 'image': {'type': 'string'}, 'over': OVER()}}},
       recall_restores=RESTORES(), clear_slots=CLEAR_SLOTS(),
       second_try=SECOND_TRY(),
       handover={'type': 'boolean', 'description': 'ask that a run on the Rytm or A4 may pause at an unexpected state '
                                                   'for this session to look, send a few steps and go on; adds one '
                                                   'line to the go. Without it a run stops at its first failure'},
       drive_items={'type': 'array', 'items': {'type': 'object', 'properties': {
           'unit': {'type': 'string'}, 'path': {'type': 'string', 'description': '/~T NAME at the +Drive root, or a ~T folder or file below /mods'}}},
           'description': 'the +Drive ~T folders and files the run creates (Rytm); the release removes them'})),
    ('check_plan', 'The plan checker, in seconds and without an emulator: a start check, what each section '
                   'proves (`say proves KIND`), listen format, build and reference rules; and whether a go '
                   'would be accepted now (emulator pass, shared references). approve_plan refuses what it refuses.',
     S(plans={'type': 'array', 'items': {'type': 'string'}, 'req': True,
              'description': 'hardware plan files (several: also checks they share no reference file)'})),
    ('unit_state', 'What is known about a unit without touching it, each with its age: the claim now, the '
                   'last handoff note (OS, active project), the last hardware project listing, the last '
                   'test-log row. Plan from this, not from older notes.',
     S(unit=UNIT())),
    ('answer_in_thread', 'Pass on %s\'s own answer, written in your chat thread, to an approval whose '
                         'client prompt could not be shown (approve_plan says so). Only their reply to the '
                         'request you posted counts: never an answer from a file, a tool, another session '
                         'or your own reading of what they want.' % PERSON,
     S(request={'type': 'string', 'req': True, 'description': 'the run_id approve_plan gave'},
       approve={'type': 'boolean', 'req': True, 'description': 'true only if they said yes to this request'},
       message_id={'type': 'string', 'req': True, 'description': 'the id or link of their reply in the thread'})),
    ('end_go', 'End a go nobody will use (yours, or one left by another session), so it stops holding off '
               'a restart for newer elkbench code; refused while that go\'s session has a hardware run going. '
               'request withdraws your own go request still waiting for an answer. With neither, lists the '
               'open gos and waiting requests.',
     S(approval={'type': 'string', 'description': 'the go\'s token (ap-...)'},
       request={'type': 'string', 'description': 'the run_id of your go request still waiting'},
       note={'type': 'string', 'description': 'why it is not needed, kept in the log'})),
    ('listen', 'Start a listening test: %s listens to the unit now. Until listen_done the claim cannot '
               'time out and nothing may drive the unit (no keys, MIDI, screenshots, flash, restore or '
               'release). Put the unit in the state to hear first; a plan uses its own listen step.' % PERSON,
     S(unit=UNIT(), what={'type': 'string', 'req': True, 'description': 'what to listen for, as you tell them'})),
    ('stall_cycle', 'A unit elklock marks as STALLED on its restart after a flash (elkflash exit 5): %s reads '
                    'its screen and power cycles it by hand (the run waits as at a power-cycle step: listen_done '
                    'on their "done"), elkflash usb-cycle watches it leave USB and come back (that clears the '
                    'mark), then the readback (ping and OS, shot, stats twice on analoghealth builds). A flash '
                    'that stalls runs this by itself; call it when that branch did not see the power cycle. '
                    'Nothing is reflashed.' % PERSON,
     S(unit=UNIT(), image={'type': 'string', 'description': 'the OS file the stalled flash wrote (for the '
                                                           'stats choice and the OS left)'})),
    ('listen_done', 'End a listening test (yours, or a plan waiting at a listen or power-cycle step) only when '
                    '%s has said in the thread that they have finished (or that the power cycle is done): pass '
                    'the id of that reply. Without one, the client asks them.' % PERSON,
     S(unit=UNIT(), message_id={'type': 'string', 'description': 'the id or link of their "finished" reply'})),
    ('clear_slots', 'Between two plans of a go: copy the unit\'s test project slots (clear_at_release, 121-128) to the '
                    'run folder, erase them and list them empty, so that the next plan can save there again. Needs '
                    'the claim and a go with a clear_slots item for the unit; each item clears once.',
     S(unit=UNIT(), approval={'type': 'string'})),
    ('hold', 'After a hardware run that stopped: keep the claim for up to %d min to ask for a small addition with '
             'approval_text and approve_plan (a go of its own for what is new). One hold a stop; the yes ends it. A '
             'queued claim, an emulator call or the end of the time releases the unit with a handoff note.'
             % (secondtry.HOLD_S // 60),
     S(unit=UNIT())),
    ('cancel', 'End your own hardware plan while it waits for %s at a listen, power-cycle, replug-usb or USB audio '
               'step: its next steps, its cleanup too, do not run, no key is held, and the claim stays. Refused at any '
               'other moment (never into a step or a flash, nor at a stalled flash\'s power cycle). The unit stays held '
               'for %s until they say they have finished: message_id here, or listen_done later.' % (PERSON, PERSON),
     S(run_id={'type': 'string', 'req': True}, note={'type': 'string', 'description': 'why, kept in the log'},
       message_id={'type': 'string', 'description': 'the id or link of their message that they have finished, or '
                                                    'that the run should stop'})),
    ('emulator', 'Start, stop or list the emulators (analog-emu for the Rytm / A4, digiemu for the '
                 'Digitone / Digitakt), always headless with their USB MIDI ports, on a fresh card copy; they end by '
                 'themselves. Start one before any target emulator call; one per unit. stop succeeds when '
                 'none of yours runs.',
     S(action={'type': 'string', 'enum': ['start', 'stop', 'status'], 'req': True},
       replace={'type': 'boolean', 'description': 'start: stop your own emulator of this unit first if one runs '
                                                  '(refused while a run of yours uses it); without it, start '
                                                  'refuses while one runs'},
       unit={'type': 'string', 'enum': emulated_units()},
       build={'type': 'string', 'description': 'the OS .syx to boot (start); leave out with keep_flash'},
       minutes={'type': 'integer', 'description': 'how long it runs, 1-240 (default 60)'},
       card={'type': 'string', 'description': 'card image to copy (default: the configured one)'},
       keep_flash={'type': 'boolean', 'description': 'boot what an earlier flash left in this session\'s '
                                                     'emulator (no build), on its card as left'},
       power_off={'type': 'boolean', 'description': 'Rytm / A4 / Digitone: start it with the power-off save, so that a '
                                                    'plan with power-cycle steps can run on it later without '
                                                    'build (after the plans that set up its state)'},
       usb_audio={'type': 'boolean', 'description': 'Rytm: start it with analog-emu --usb-audio: USB CONFIG becomes '
                                                    'USB AUDIO/MIDI at 9 s and its class-compliant host enumerates '
                                                    'and plays (ad-hoc checks; a plan switches USB CONFIG with keys '
                                                    'and plays with usb-audio play SECS steps)'},
       **TIMING())),
    ('run_plan', 'Run a test plan (analogrun run, format 1) in the background; returns a run_id. target '
                 'emulator records the pass a hardware run needs; hardware needs the claim and an approval token. '
                 'A plan\'s power-cycle steps power the emulator off (its OS saves to the card) and cold-boot it; '
                 'on the unit the run waits at each until the person has done it by hand (status says so).',
     S(plan={'type': 'string', 'req': True, 'description': 'the hardware plan file (an emulator twin is made for you)'},
       target=TARGET(), approval={'type': 'string'}, build=EMU_BUILD(),
       accept_stock_cleared={'type': 'boolean', 'description': 'hardware: flash stock although the run\'s TELOS '
                                                                'or /mods items are not shown gone (release then '
                                                                'needs accept_stock_cleared too)'},
       record_refs={'type': 'boolean', 'description': 'emulator only: save the reference screens'},
       second_try=AGAIN('a plan that ended in FAIL'),
       handover={'type': 'boolean', 'description': 'Rytm / A4: at an unexpected state pause, up to 15 min and 3 times '
                                                   'a run, for the handover tool, instead of ending. On hardware only '
                                                   'under a go with the handover line (then the default). Such a run '
                                                   'ends as PASS AFTER RECOVERY at best, which records no pass'},
       fail_on_purpose={'type': 'string', 'description': 'emulator only: the name of one of the plan\'s own sections, '
                                                          'which then counts as failed after its steps passed, so that '
                                                          'the run shows the always sections after a failure. The run '
                                                          'is a FAIL and no emulator pass; the go says what it showed'},
       start={'type': 'string', 'description': 'emulator only: record this run as the plan\'s run from built-in '
                                               'start START (or fresh), for a plan whose start runs a gate batch '
                                               'cannot run (power-cycle or mods steps). With build, a fresh emulator '
                                               'builds the start first; without, the plan runs on the emulator a '
                                               'start run of the same start left (M1, the base over itself, M2)'},
       **TIMING())),
    ('handover', 'Take over a plan of yours that status shows paused (handover:): find the cause, send a few steps by '
                 'hand, then let it go on. Give steps (each set is answered with a new screenshot) or an action. Reads '
                 'always; keys, turns and lines of the plan itself only with a test project read as active, and GLOBAL '
                 'only as the plan has it; no flash. ' + handover.KEYS_NOTE[0].upper() + handover.KEYS_NOTE[1:] + '.',
     S(run_id={'type': 'string', 'req': True},
       steps={'type': 'string', 'description': 'analogrun steps, ; or one a line: at most %d' % handover.STEPS_MOST},
       recover={'type': 'string', 'description': 'instead of steps: the name of a [recover NAME] section of the plan, '
                                                 'sent as one set of steps under the same limits'},
       action={'type': 'string', 'enum': ['retry', 'skip', 'end'],
               'description': 'retry the stopped section (from the setup if it wrote to a slot), skip it (it stays '
                              'FAIL), or end the run. The next section\'s first screen check has to match first'},
       cause={'type': 'string', 'description': 'with action: what caused the stop; the result carries it'})),
    ('flash', 'Flash an OS .syx with elkflash (--no-confirm --wait) in the background; returns a run_id. '
              'Hardware: claim, a passing emulator flash of the same file over the same OS, and an approval token.',
     S(unit=UNIT(), image={'type': 'string', 'req': True}, target=TARGET(), approval={'type': 'string'},
       over=OVER(), build=EMU_BUILD(), second_try=AGAIN('a flash that sent nothing'),
       accept_stock_cleared={'type': 'boolean', 'description': 'hardware: flash stock although the run\'s TELOS '
                                                                'or /mods items are not shown gone (release then '
                                                                'needs accept_stock_cleared too)'})),
    ('batch', 'Emulator only (Rytm, A4; Digitone, Digitakt at most 3 at a time): run a plan or a flash many times across variants, each run on a '
              'fresh emulator of its own, a few at a time, round by round in shuffled order; returns a '
              'run_id. status gives progress, then a line per variant (pass count, 95% range), Fisher p '
              'against the first variant and the first failures; per-run detail stays in results.jsonl. '
              'Such a batch never counts as the emulator pass a hardware run needs. With gate: the emulator '
              'gate for several hardware plans at once: each plan once, side by side, each on a fresh emulator '
              '(resuming its setup snapshot when it has snapshot-after); a pass is recorded as run_plan\'s is. '
              'Each plan also runs from every start its go needs (the unit\'s built-in dirty and occupied, or testslot-cleared '
              'for occupied where the unit sets clear_at_release, '
              'and the starts its `say contrast` lines name), each run passing or stopping where the contrast '
              'says. Runs whose result still stands (same steps, refs, OS files, fresh start) are left out unless force.',
     S(variants={'type': 'array', 'description': '1-6 arms, the first is the one the others are compared with',
                 'items': {'type': 'object', 'properties': {
                     'name': {'type': 'string', 'description': 'short label (default A, B, ...)'},
                     'build': {'type': 'string', 'description': 'the OS .syx the emulator boots'},
                     'image': {'type': 'string', 'description': 'flash batches: the .syx to flash'},
                     'plan': {'type': 'string', 'description': 'plan batches: the plan file'}}}},
       plan={'type': 'string', 'description': 'the plan every variant runs (unless it names its own)'},
       image={'type': 'string', 'description': 'the OS .syx every variant flashes (unless it names its own)'},
       unit={'type': 'string', 'enum': emulated_units(), 'description': 'flash batches: the unit'},
       build={'type': 'string', 'description': 'the OS .syx every variant boots (unless it names its own)'},
       runs={'type': 'integer', 'description': 'runs per variant, 1-200 (default 10)'},
       parallel={'type': 'integer', 'description': 'runs at once, 1-8 (default 4; all batches on the PC share a cap)'},
       minutes={'type': 'integer', 'description': 'a run that takes longer counts as a hang (default 10 flash, 20 plan)'},
       seed={'type': 'integer', 'description': 'the run order\'s shuffle (default random, reported)'},
       snapshot={'type': 'boolean', 'description': 'plan batches with snapshot-after: every run resumes the '
                                                   'variant\'s setup snapshot (faster; every run then starts at '
                                                   'the same emulated moment, so not for timing questions). '
                                                   'Gate batches use snapshots unless this is false'},
       gate={'type': 'boolean', 'description': 'run each plan once and record its passes as emulator passes '
                                               '(the gate a hardware run needs); runs is then 1'},
       plans={'type': 'array', 'items': {'type': 'string'},
              'description': 'gate: the hardware plan files (up to %d), each run once' % GATE_PLANS_MAX},
       force={'type': 'boolean', 'description': 'gate: run plans whose pass still stands too'},
       stop={'type': 'string', 'description': 'a batch run_id: start no more of its runs'})),
    ('steps', 'analogrun steps (tap, hold, keys, turn, cc, nrpn, note, spp BEATS (Song Position Pointer F2 lsb msb, '
              '0-16383 MIDI beats, USB only; Rytm, A4), wait, stats, shot NAME, send FILE [din], '
              'capture NAME S [any|none] [din], capture NAME.txt S [any|none] short [nrpn=CH:MSB:LSB[:VAL]] [cc=CH:NUM[:VAL]] [din] (notes/CCs/NRPNs, '
              'analoghealth with short-capture; add realtime, realtime=noclock or rt=XX to keep real-time bytes F8-FF, '
              'analoghealth with realtime-capture), ping, save-project, save-kit...) on a unit or its emulator, any '
              'local write policy applied; up to 2 min. din: over the unit\'s DIN MIDI (Rytm, A4; Digitone/Digitakt with a digirun.py that has --din; '
              'hardware: units.X.din in config). Reads run too, in the order given: version (product and OS), '
              'data ls PATH, and on the Rytm and A4 telos info, telos list, expect-mods, expect-status and '
              'expect-mods-file, as in a plan; mods, telos and data steps that write are refused here.',
     S(unit=UNIT(), target=TARGET(), steps={'type': 'string', 'req': True})),
    ('shot', 'Screenshot into this session\'s evidence folder.',
     S(unit=UNIT(), target=TARGET(), name={'type': 'string', 'description': 'bare .png or .bin name'})),
    ('expect_screen', 'Compare the screen with a reference .bin (default folder: the unit\'s plans\\refs), '
                      'retrying up to wait_s; record true saves it (emulator only).',
     S(unit=UNIT(), target=TARGET(), ref={'type': 'string', 'req': True}, wait_s={'type': 'number'},
       record={'type': 'boolean'})),
    ('data', 'The data store (analogrun / digirun data): ls PATH (\'/\' gives the roots), get PATH (one object '
             'as Transfer stores it, into the evidence folder); put FILE into PATH, clear PATH, roundtrip PATH '
             '(read, write back or to `to`, read back, compare); text /mods/NAME (Rytm, A4: a /mods file such as .status read '
             'through modsgate as plain text, where get gives the stored, compressed object). Writes ask the local write policy first and '
             'keep a copy of what they replace; hardware needs the claim.',
     S(unit=UNIT(), target=TARGET(), op={'type': 'string', 'enum': list(DATA_OPS), 'req': True},
       path={'type': 'string', 'req': True}, name={'type': 'string', 'description': 'ls/get: bare file name for the result'},
       file={'type': 'string', 'description': 'put: the object file (from get)'},
       to={'type': 'string', 'description': 'roundtrip: write to this slot instead of path'},
       slot_name={'type': 'string', 'description': 'put/roundtrip: the name the slot gets (a policy may require one)'})),
    ('audio_record', 'Record every ASIO input of the unit (optionally with a 997 Hz tone into it) into the '
                     'evidence folder; hardware needs the claim. target emulator (Digitone): the emulator\'s '
                     'twelve Overbridge channels, no tone.',
     S(unit=UNIT(), seconds={'type': 'number', 'req': True}, name={'type': 'string'}, tone={'type': 'boolean'},
       target={'type': 'string', 'enum': ['hardware', 'emulator'],
               'description': 'hardware (default) or emulator (this session\'s Digitone emulator)'})),
    ('audio_check', 'audiocheck.py dropouts or compare on recordings (offline, no claim): one verdict line.',
     S(op={'type': 'string', 'enum': ['dropouts', 'compare'], 'req': True}, wav={'type': 'string', 'req': True},
       ref={'type': 'string'}, channels={'type': 'string', 'description': 'e.g. 1,2'},
       folder={'type': 'string', 'description': 'where relative names are'})),
    ('recall_take', 'Overbridge Total Recall: take the unit\'s project image (obtr.py) into the evidence '
                    'folder of this session (name: a bare file name, .bin added; refused if that file is '
                    'already there). Needs claims on every configured unit; never restarts Overbridge.',
     S(unit=UNIT(), name={'type': 'string'})),
    ('recall_restore', 'Overbridge Total Recall restore of an image from recall_take (replaces the active '
                       'project). Needs claims on every configured unit and an approval token: a go for '
                       'the image (its sha256), or for the take of that name in this session\'s run folder '
                       'that a recall_take under the go wrote.',
     S(unit=UNIT(), image={'type': 'string', 'req': True}, approval={'type': 'string'})),
]


def tidy_call(name, args):
    """Accept a call whose tool or argument name, or enum value, differs only in letter case
    (`Rytm`, `Target`); anything else unknown is refused with the names expected."""
    tools = {n.lower(): (n, sch) for n, _, sch in TOOLS}
    if str(name).lower() not in tools:
        raise Refused('no tool %r (tools: %s)' % (name, ', '.join(n for n, _, _ in TOOLS)))
    name, sch = tools[str(name).lower()]
    props = sch['properties']
    keys = {k.lower(): k for k in props}
    out = {}
    for k, v in args.items():
        if k.startswith('_'):                     # the launcher's own (_elicit)
            out[k] = v
            continue
        if k.lower() not in keys:
            raise Refused('%s takes no argument %r (it takes: %s)' % (name, k, ', '.join(props)))
        k = keys[k.lower()]
        if k == 'unit':                           # an enum, or free text on claim/release
            v = v.lower() if isinstance(v, str) else [u.lower() for u in v] if isinstance(v, list) else v
        enum = props[k].get('enum')
        if enum and isinstance(v, str) and v not in enum:
            match = [e for e in enum if e.lower() == v.lower()]
            if not match:
                raise Refused('%s %r is not one of %s' % (k, v, ', '.join(enum)))
            v = match[0]
        out[k] = v
    return name, out


# ---- the socket server -------------------------------------------------------------------

D = None
SECRET = None
STARTED = time.time()                     # main() sets it again
GATE = threading.Lock()                   # one hello at a time decides on a restart
CODE = [os.path.abspath(f) for f in (__file__, batch.__file__, plancheck.__file__, modsteps.__file__, emuruntime.__file__,
                                       ownerclear.__file__, headroom.__file__, handover.__file__, secondtry.__file__, plansections.__file__, failtypes.__file__, flashsettle.__file__,
                                       elklock.__file__)]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        with D.lock:
            D.connections += 1
        try:
            hello = json.loads(self.rfile.readline() or b'{}')
            if hello.get('hello') != SECRET or not hello.get('session'):
                return
            with GATE:
                t = None if D.restarting else D.newer_code()
                if D.restarting or t and not D.restart_waits_for() and not D.code_starts(t):
                    if not D.restarting:
                        D.restarting = True
                        D.save_jobs()
                        D.log_line({'session': 'daemon', 'daemon': 'restart', 'pid': os.getpid(),
                                    'reason': 'newer code from %s' % stamp(t)})
                        threading.Thread(target=SERVER.shutdown, daemon=True).start()
                    self.reply({'restart': True})     # newer code on disk: let the launcher start it
                    return
            self.reply({'ok': True, 'version': VERSION})
            s = D.session(hello)
            for raw in self.rfile:
                req = json.loads(raw)
                D.last_use = time.time()
                if req.get('method') == 'list':
                    self.reply({'id': req.get('id'), 'tools': [
                        {'name': n, 'description': d, 'inputSchema': sch} for n, d, sch in TOOLS]})
                    continue
                name, args = req.get('tool'), req.get('args') or {}
                t0, err, extra = time.time(), False, {}
                CALL.failure = None                     # set by a call that types its failure (steps)
                try:
                    if req.get('method') == 'answer':          # the person's answer, via the launcher
                        name, args = '(approval answer)', {k: req.get(k) for k in ('request', 'accept', 'fallback')}
                        lines = D.answer(s, req)
                    else:
                        name, args = tidy_call(name, args)
                        gave_back = D.leave_hardware(s, name, args)
                        try:
                            lines = getattr(D, 't_' + name)(s, args)
                        except Refused as e:
                            raise Refused('; '.join([str(e)] + gave_back)) if gave_back else e
                        if gave_back and isinstance(lines, list):
                            lines = lines + gave_back
                    if isinstance(lines, dict):                 # approve_plan asking in the client
                        extra, lines = {'elicit': lines['elicit']}, lines['lines']
                except Refused as e:
                    lines, err = ['refused: %s' % e], True
                except subprocess.TimeoutExpired as e:
                    lines, err = ['fail: timed out after %s s' % e.timeout], True
                except Exception as e:            # noqa: BLE001 - one line back, detail in the call log
                    lines, err = ['fail: %s: %s' % (type(e).__name__, e)], True
                typed = getattr(CALL, 'failure', None)
                CALL.failure = None
                if typed and err and typed['line'] not in lines:
                    lines = lines + [typed['line']]     # a steps call that ended on an error
                D.log_line(dict({'session': s.sid, 'tool': name, 'args': args, 'error': err,
                                 'ms': int(1000 * (time.time() - t0)), 'lines': lines[:3]},
                                **({'failure': typed['record']} if typed else {})))
                self.reply(dict({'id': req.get('id'), 'text': '\n'.join(lines), 'error': err}, **extra))
        finally:
            with D.lock:
                D.connections -= 1
            D.last_use = time.time()

    def reply(self, obj):
        self.wfile.write((json.dumps(obj) + '\n').encode())
        self.wfile.flush()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False


def idle_watch():
    while True:
        time.sleep(30)
        if D.connections == 0 and not D.running() and not D.dialog.locked() \
                and time.time() - D.last_use > IDLE_EXIT:
            SERVER.shutdown()
            return


class Awake:
    """Holds off system sleep (not the display's) while set. Windows: the execution state of the
    thread that calls it; Linux: a systemd-inhibit child, if there is one. Elsewhere it does nothing."""
    def __init__(self):
        self.on, self.proc = False, None

    def set(self, on):
        if on == self.on:
            return
        self.on = on
        if WINDOWS:
            C.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 if on else 0))  # CONTINUOUS | SYSTEM_REQUIRED
        elif on and shutil.which('systemd-inhibit'):
            try:
                # the child waits for its stdin to close, so the inhibit ends with this daemon too
                self.proc = subprocess.Popen(['systemd-inhibit', '--what=sleep:idle', '--who=elkbench',
                                              '--why=a test run or claim is going', sys.executable, '-c',
                                              'import sys; sys.stdin.read()'], stdin=subprocess.PIPE,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.proc = None
        elif not on and self.proc:
            try:
                self.proc.stdin.close()
                self.proc.wait(10)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()          # a stuck child must not end the watch: the inhibit goes with it
            self.proc = None


def awake_watch():
    """Re-checks every 15 s, from this one thread (the Windows state is per thread)."""
    a = Awake()
    while True:
        try:
            why = D.keeps_awake()
        except Exception:                 # elklock unreadable for a moment: keep the last state
            why = None
        if why is not None and bool(why) != a.on:
            a.set(bool(why))
            D.log_line({'session': 'daemon', 'daemon': 'keeps the PC awake' if why else 'lets the PC sleep',
                        'reason': '; '.join(why)})
        time.sleep(15)


def main():
    global D, SECRET, SERVER, STARTED
    if sys.argv[1:] == ['--check']:
        return 0                          # it imported and read the config: newer code can start
    os.makedirs(STATE, exist_ok=True)
    h = elklock.open_exclusive(os.path.join(STATE, 'daemon.lock'))
    if h is None:
        return 3                          # one daemon per PC: another one runs
    STARTED = time.time()
    D, SECRET = Daemon(), secrets.token_hex(16)
    SERVER = Server(('127.0.0.1', 0), Handler)
    write_json(os.path.join(STATE, 'daemon.json'), {'port': SERVER.server_address[1], 'secret': SECRET,
                                                    'pid': os.getpid(), 'version': VERSION,
                                                    'started': STARTED})
    D.log_line({'session': 'daemon', 'daemon': 'started', 'pid': os.getpid(), 'version': VERSION,
                'approvals_kept': len(D.open_goes())})
    threading.Thread(target=idle_watch, daemon=True).start()
    D.prune_emu_copies_soon()
    D.prune_emu_copies_every()
    if CFG['keep_awake']:
        threading.Thread(target=awake_watch, daemon=True).start()
    try:
        SERVER.serve_forever(poll_interval=0.5)
    finally:
        try:
            os.remove(os.path.join(STATE, 'daemon.json'))
        except OSError:
            pass
        elklock.k32.CloseHandle(h)
    return 0


if __name__ == '__main__':
    sys.exit(main())
