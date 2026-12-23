# SPDX-License-Identifier: GPL-2.0-or-later
"""Find out which OS a unit runs after a flash that did not end cleanly.

elkflash waits for the restart up to its own limit and takes the first answer after it as final.
Both can be wrong: a unit can restart later than that, and one was seen to leave USB 1.5 s after the
commit, come back, and answer with the old OS while the restart into the new one was still ahead.
So this waits on, and reads the OS again:

- While the unit restarts only its USB node is watched (Plug and Play); no MIDI port is opened, which
  can leave the Windows MIDI service stuck. After it has left USB and been back for a moment the OS is
  read twice, READ_GAP s apart, and only two equal answers count.
- The expected OS, when it is another than the one before the flash, proves the restart: that ends the
  wait. Any other answer may still come from the old OS with the restart ahead, so it only counts when it
  is read (twice again) at the end of the wait.
- A restart nobody saw is reported as not seen, never assumed.
- A unit that never left USB and had stopped answering gets no port opened: it hangs on its restart.

It lives in elkbench and not in elkflash's wait because only elkbench knows the expected OS and the OS
before the flash, because a plan's flash and the flash tool then share it, and because it works after a
flasher that ended in any way. Nothing here sends more than elkflash's `wait` does (ping, version).

    flashsettle.py --port NAME | --in-port A --out-port B  --log FLASHER_LOG [--at BYTE] [--want OS]
                   [--limit S] [--flasher DIR] [--power-cycled]

The last line printed is `settled: {json}`. The exit code is 0 whatever was found.
"""
import argparse
import json
import re
import subprocess
import sys
import time

LIMIT = 240.0        # s after the commit: how long the unit may take
MIN_WAIT = 60.0      # s waited at least, however long the flasher waited before
USB_SETTLE = 2.0     # s back on USB before its port is opened (elkflash's own value)
READ_GAP = 8.0       # s between the two reads: longer than the old OS's answer spells while it flashes (6 s)
RETRY = 20.0         # s before the next try after a read with no answer, or with another OS and no USB watch
READ_TIMEOUT = 6     # s one read may take
EARLY = 10.0         # s after the commit: a unit restarts 16-32 s after it, so leaving USB earlier is no restart

BACK = re.compile(r'back after \d+ s: (?P<name>.+?), OS (?P<os>\S+)\s*$')
EVENT = re.compile(r'^\s*(\d+\.\d) s  (.+?)\s*$')
STUCK = re.compile(r'did not return from midi|MIDI service looks stuck', re.I)


def facts(log):
    """What the flasher's log of one flash says of the unit after the commit:
    before (the OS that answered before the flash), age (s after the commit when the flasher ended),
    left_at (s after the commit when it last left USB or stopped being there, or None), back (it was there
    again), answering (the last thing seen was an answer), stuck (Windows MIDI hung)."""
    t = (log or '').replace('\r', '\n')
    m = re.search(r'^device: .*, OS (\S+), on ', t, re.M)
    f = {'before': m.group(1) if m and m.group(1) != '?' else None, 'age': 0.0, 'left_at': None,
         'back': True, 'answering': False, 'stuck': bool(STUCK.search(t))}
    at = t.rfind('Committed:')
    for l in t[at:].splitlines() if at >= 0 else ():
        e = EVENT.match(l)
        if e:
            s, what = float(e.group(1)), e.group(2)
            f['age'] = max(f['age'], s)
            f['answering'] = what.startswith('answering')
            if what.startswith(('left USB', 'port gone', 'port listed but cannot be opened')):
                f['left_at'], f['back'] = s, False
            elif what.startswith(('back on USB', 'answering', 'port there')):
                f['back'] = True
            continue
        e = BACK.search(l)
        if e:
            f['answering'] = f['back'] = True
        e = re.search(r'\b(?:after|for|in) (\d+) s\b', l)
        if e and not l.startswith(('waiting', 'the MIDI port stays')):
            f['age'] = max(f['age'], float(e.group(1)))
        if l.startswith('the port came back'):
            f['back'] = True
    return f


def restarted(left_at):
    """Whether leaving USB `left_at` s after the commit was the restart, not an early drop."""
    return left_at is not None and left_at >= EARLY


def proven(os, want, before, left_at):
    """Whether reading `os` shows that the flashed OS runs: it is the expected one, and either the unit ran
    another before the flash or its restart was seen."""
    return bool(want) and os == want and (bool(before) and before != want or restarted(left_at))


class Stuck(Exception):
    """The Windows MIDI service hangs: no further read is tried."""


def settle(f, want, read, present=None, limit=LIMIT, min_wait=MIN_WAIT, clock=time.monotonic,
           sleep=time.sleep, say=lambda line: None, poll=0.2):
    """Wait for the unit and read its OS twice. f: facts(); read() -> the OS or None (raises Stuck);
    present() -> whether it is on USB, or None as `present` where that cannot be watched.
    -> {'os': the OS both final reads gave or None, 'proven': it is the flashed one for certain,
    'left_at', 'age' (s after the commit at the end), 'watched', 'why' (one line on what it rests on)}."""
    t0 = clock()
    age = lambda: f['age'] + clock() - t0
    end = max(limit - f['age'], min_wait)
    before = f['before']
    st = {'left_at': f['left_at'], 'away': present is not None and not f['back'], 'since': None}

    def look():
        """Watch the USB node once -> True while the unit is there and settled."""
        if present is None:
            return True
        if not present():
            if not st['away']:
                st['left_at'] = age()
                say('%.0f s after the commit: left USB' % age())
            st['away'], st['since'] = True, None
            return False
        if st['away']:
            if st['since'] is None:
                st['since'] = clock()
                say('%.0f s after the commit: back on USB' % age())
            if clock() - st['since'] < USB_SETTLE:
                return False
            st['away'] = False
            st['came_back'] = True
        return True

    def one():
        os = read()
        say('%.0f s after the commit: %s' % (age(), 'OS %s' % os if os else 'no answer'))
        if os is None and present is None:     # the only sign of a restart where USB is not watched
            st['left_at'] = age()
        return os

    def pair():
        """Two equal reads READ_GAP s apart, the unit there all the time -> the OS, or None."""
        a = one()
        if a is None:
            return None
        until = clock() + READ_GAP
        while clock() < until:
            if not look():
                return None
            sleep(poll)
        b = one()
        if b is not None and a != b:
            say('the two reads differ (%s, then %s): neither counts' % (a, b))
        return a if a == b else None

    def result(os, why):
        return {'os': os, 'proven': proven(os, want, before, st['left_at']), 'left_at': st['left_at'],
                'age': round(age(), 1), 'watched': present is not None, 'why': why}

    def restart(answers=True):
        n = st['left_at']
        if f.get('by_hand'):
            return 'it was power cycled by hand after the flash'
        if n is None:
            return 'its restart was not seen' + ('' if present else ' (USB could not be watched)')
        word = 'left USB' if present else 'stopped answering'
        if not restarted(n):
            return 'it %s %.0f s after the commit, too early for the restart, which was not seen' % (word, n)
        if not answers and present is None:
            return 'it last gave no answer %.0f s after the commit' % n
        return 'it %s %.0f s after the commit and came back' % (word, n)

    try:
        # a first read at once where USB is not watched, or when it was back and gave no answer
        due = t0 if present is None or f['back'] and f['left_at'] is not None and not f['answering'] else None
        while clock() - t0 < end:
            there = look()
            if st.pop('came_back', False):
                due = clock()
            if there and due is not None and clock() >= due:
                os = pair()
                if proven(os, want, before, st['left_at']):
                    return result(os, 'OS %s read twice; %s' % (os, restart()))
                due = clock() + RETRY if os is None or present is None else None
            sleep(poll)
        if st['away']:
            return result(None, 'it left USB %.0f s after the commit and was not back %.0f s after it'
                          % (st['left_at'], age()))
        if present is not None and st['left_at'] is None and not f['answering']:
            return result(None, 'it never left USB in %.0f s and had stopped answering, so its port was not '
                                'opened: it most likely hangs on its restart' % age())
        os = pair()
        if os is None:
            return result(None, 'no two equal answers up to %.0f s after the commit; %s' % (age(), restart(False)))
        return result(os, 'OS %s read twice at the end of the wait, %.0f s after the commit; %s'
                      % (os, age(), restart()))
    except Stuck as e:
        return result(None, 'Windows MIDI is stuck (%s)' % e)


# --- the real unit -----------------------------------------------------------------------

def reader(port_args, cwd):
    """read() for settle(): elkflash's `wait`, which pings and asks for the version, sending no more."""
    cmd = [sys.executable, '-m', 'elkflash', 'wait'] + port_args + ['--timeout-total', str(READ_TIMEOUT)]
    kw = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}

    def read():
        try:
            r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors='replace', timeout=60, **kw)
        except subprocess.TimeoutExpired:
            raise Stuck('a read did not end in 60 s')
        said = [l.strip() for l in (r.stdout + r.stderr).splitlines() if l.strip()]
        if r.returncode == 4 or STUCK.search(r.stdout + r.stderr):
            raise Stuck(next((l for l in said if STUCK.search(l)), said[-1] if said else 'exit 4'))
        if r.returncode:
            return None
        m = next((m for m in map(BACK.search, reversed(said)) if m), None)
        return m.group('os') if m and m.group('os') not in ('None', '?') else None
    return read


def usb_watch(port, cwd):
    """present() for settle(): whether a USB MIDI device named like `port` is there, asked of Plug and Play
    through elkflash's own module, never of the MIDI service. None when that is not possible: a tcp: port,
    not Windows, no such module, or more than one device of the name."""
    if not port or port.lower().startswith('tcp:') or sys.platform != 'win32':
        return None
    if cwd:
        sys.path.insert(0, cwd)
    try:
        from elkflash.transport import pnp
        nodes = lambda: [i for i, name in pnp._media_nodes() if port.lower() in name.lower()]
        return None if len(nodes()) > 1 else (lambda: bool(nodes()))
    except Exception:                 # noqa: BLE001 - another elkflash: not watched, and the result says so
        return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--port')
    ap.add_argument('--in-port')
    ap.add_argument('--out-port')
    ap.add_argument('--log', required=True)
    ap.add_argument('--at', type=int, default=0)
    ap.add_argument('--want')
    ap.add_argument('--limit', type=float, default=LIMIT)
    ap.add_argument('--flasher')
    ap.add_argument('--power-cycled', action='store_true',
                    help='it was power cycled by hand after the flash: what it answers now is what it booted')
    a = ap.parse_args(argv)
    with open(a.log, encoding='utf-8', errors='replace') as fh:
        fh.seek(a.at)
        f = facts(fh.read())
    ports = ['--in-port', a.in_port, '--out-port', a.out_port] if a.in_port else ['--port', a.port]
    say = lambda line: print(line, flush=True)
    limit, least = a.limit, MIN_WAIT
    if a.power_cycled:
        f.update(left_at=max(f['age'], EARLY), back=True, answering=True, by_hand=True)
        limit = least = 0
    res = settle(f, a.want, reader(ports, a.flasher), usb_watch(a.port, a.flasher), limit, least, say=say)
    say('settled: ' + json.dumps(dict(res, before=f['before'])))
    return 0


if __name__ == '__main__':
    sys.exit(main())
