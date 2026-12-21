# SPDX-License-Identifier: GPL-2.0-or-later
"""Sort a failed run by its failure type, from the messages the run printed.

classify() reads the text of a failed job (a plan run, a flash or a list of steps) and
returns a FailureType: what kind of failure stopped the run, for a flash what happened to
the flash, whether the failing operation sent anything to the unit, and who acts first.

Types: "screen differs", "flash", "unit silent or slower than the wait",
"key not taken in time", "PC MIDI error", "saved data or messages not as expected",
"audio check", "harness set-up missing", and "unknown" for anything else.

Flash outcomes: "nothing committed", "sent, restart not confirmed", "never restarted",
"other OS than expected", and "not known" when the messages do not settle it.

sent: "yes", "no" or "not known", for the failing call only (the one key action, send, write
or flash that failed), counting only what can change the unit: keys, turns, writes, flash
data. Earlier calls in the same plan section may have reached the unit either way, so "no"
never means the section can simply run again.
"no" needs proof in the messages (the flasher's opening ping went unanswered, every Windows
send try reported "nothing sent", the port was never found, the run was refused before it
started). Without that proof the answer is "not known", never "no".

actor: who acts first, as in "Recovery within a test" of the elkbench flexibility plan:
"elkbench" for a read or connection that failed with nothing sent and for a unit that is
silent after a restart, load or save; "thread" for wrong start or setup state, a key not
taken, an unexpected screen or message, and every unknown failure; "owner" for anything
that needs hands on the unit (a stuck Windows MIDI service, a flash that stopped before
the unit took the file, a flash that never restarted or came back on another OS).

Standard library only, and no device access: the module only reads text.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

SCREEN = "screen differs"
FLASH = "flash"
SILENT = "unit silent or slower than the wait"
KEY = "key not taken in time"
MIDI = "PC MIDI error"
DATA = "saved data or messages not as expected"
AUDIO = "audio check"
HARNESS = "harness set-up missing"
UNKNOWN = "unknown"
TYPES = (SCREEN, FLASH, SILENT, KEY, MIDI, DATA, AUDIO, HARNESS, UNKNOWN)

NOTHING_COMMITTED = "nothing committed"
NOT_CONFIRMED = "sent, restart not confirmed"
NEVER_RESTARTED = "never restarted"
OTHER_OS = "other OS than expected"
NOT_KNOWN = "not known"
FLASH_OUTCOMES = (NOTHING_COMMITTED, NOT_CONFIRMED, NEVER_RESTARTED, OTHER_OS, NOT_KNOWN)

YES, NO = "yes", "no"
ELKBENCH, THREAD, OWNER = "elkbench", "thread", "owner"

# Sections whose names start with these words build or tear down state (plan templates).
SETUP_WORDS = ("start", "setup", "cleanup")


@dataclass
class FailureType:
    type: str
    actor: str
    sent: str = NOT_KNOWN
    flash_outcome: str | None = None    # only for type "flash"
    section: str | None = None          # the failing plan section or step, if named
    in_start_setup_cleanup: bool = False
    message: str = ""                   # the failure line the type was read from
    reason: str = ""                    # one line on why: which rule matched

    def as_dict(self) -> dict:
        return asdict(self)


# --- finding the failure line --------------------------------------------------------

_FIRST = re.compile(r"^first failure, (.*)$")
# Lines that end a job or a step list with a failure, in the order the tools print them.
_FAIL_LINE = re.compile(
    r"^(?:failed \(exit \d+\):.*"
    r"|flash came back on OS .*"
    r"|error: .*"
    r"|fail \S.*"
    r"|FAIL: .*"
    r"|Command '.*' timed out after .*"
    r"|elklock: .*"
    r"|[A-Za-z_][\w.]*(?:Error|Exception|Refused|Expired): .*)$")
_FLASH_OK = re.compile(r"^ok: back after \d+ s: (?P<name>.+?), OS (?P<os>\S+)\s*$")
_FLASH_CMD = re.compile(r"-m elkflash upgrade\b")


def _lines(text: str) -> list[str]:
    return [l.rstrip("\r") for l in (text or "").splitlines()]


def _split_section(rest: str) -> tuple[str | None, str]:
    """'NAME: Message' -> (NAME, Message). The section name may itself hold ': ' (rare);
    the message starts at the first known error word, else at the first ': '."""
    m = re.search(r": ((?:[A-Za-z_][\w.]*(?:Error|Exception|Refused|Expired)|flash failed|flash came back"
                  r"|a hardware flash|failed \(exit)\b.*)$", rest)
    if m:
        return rest[:m.start()], m.group(1)
    if ": " in rest:
        name, msg = rest.split(": ", 1)
        return name, msg
    return None, rest


def find_failure(text: str) -> tuple[str | None, str]:
    """The failing section (or None) and the failure message of a job's text.

    "first failure, SECTION: MESSAGE" (the plan runner's own line) wins; otherwise the
    first line that reports a failure; otherwise a lone flash success line (a flash the
    caller judged failed after it came back). Returns (None, "") when nothing is found."""
    lines = _lines(text)
    for l in lines:
        m = _FIRST.match(l)
        if m:
            return _split_section(m.group(1))
    for l in lines:
        if l.startswith("$ ") or l.startswith("elkbench: "):
            continue
        if _FAIL_LINE.match(l.strip()):
            return None, l.strip()
    for l in lines:
        if _FLASH_OK.match(l.strip()):
            return None, l.strip()
    return None, ""


def _is_setup(section: str | None) -> bool:
    return bool(section) and section.strip().lower().startswith(SETUP_WORDS)


# --- flash -----------------------------------------------------------------------------

def _flash_from_log(flash_log: str) -> tuple[str, str] | None:
    """(outcome, sent) from the flasher's full log of one flash, when it settles them."""
    if not flash_log:
        return None
    t = flash_log
    committed = "Committed:" in t or re.search(r"^sent \d+ bytes in \d+ chunks", t, re.M)
    if committed:
        if re.search(r"^back after \d+ s:", t, re.M):
            return None                       # it came back: the OS check decides
        if "is still answering after" in t and "has not restarted" in t:
            return NEVER_RESTARTED, YES
        return NOT_CONFIRMED, YES
    progress = re.findall(r"(\d+)/(\d+) bytes", t)
    if progress and progress[-1][0] == progress[-1][1]:
        # Every byte went out but no summary followed: the last chunk's reply or the commit
        # (OsUpgradeEnd) went unanswered, so whether the unit took the file is not known.
        return NOT_KNOWN, YES
    if progress or re.search(r"^-> seq \d+ cmd 0x5[01]\b", t, re.M):
        return NOTHING_COMMITTED, YES         # upgrade data went out, the unit never took it all
    if re.search(r"no reply to command 0x01 \(seq 1\)", t) and "cmd 0x50" not in t:
        return NOTHING_COMMITTED, NO
    return None


def _flash(msg: str, text: str, expected_os: str | None, flash_log: str | None):
    """(outcome, sent, reason) for a flash failure message."""
    m = re.search(r"flash came back on OS (\S+), not (\S+?):", msg)
    if m:
        return OTHER_OS, YES, "the unit came back on another OS"
    m = _FLASH_OK.match(msg)
    if m:
        got = m.group("os")
        if expected_os and got != expected_os:
            return OTHER_OS, YES, f"the unit came back on {got}, expected {expected_os}"
        return NOT_KNOWN, YES, "the unit came back; the failure is not in the messages"
    if re.search(r"no reply to command 0x01 \(seq 1\)", msg):
        # elkflash's opening Ping: nothing of the upgrade was sent.
        return NOTHING_COMMITTED, NO, "the flasher's opening ping went unanswered"
    if re.search(r"no reply to command 0x5[01]\b", msg):
        return NOTHING_COMMITTED, YES, "the upgrade start or a chunk went unanswered"
    if "device stopped answering at offset" in msg or "device refused the upgrade" in msg \
            or "bad checksum at offset" in msg or "is not advancing" in msg \
            or "device error at offset" in msg:
        # The upgrade start was accepted and chunks went out; the unit never took the file.
        return NOTHING_COMMITTED, YES, "the upgrade started but the unit did not take the file"
    if "is still answering after" in msg and "has not restarted" in msg:
        return NEVER_RESTARTED, YES, "the unit kept answering and never restarted"
    if "the USB port never went away" in msg or "the port has not come back" in msg \
            or "the port came back but the device has not answered" in msg:
        return NOT_CONFIRMED, YES, "all data sent; the restart was not confirmed"
    # Exit 3 always follows a full send; with --quiet the last line may be only the screenshot.
    if re.search(r"failed \(exit 3\)", msg):
        got = _flash_from_log(flash_log or "")
        if got:
            return got[0], got[1], "all data sent (exit 3); outcome from the flasher's log"
        return NOT_KNOWN, YES, "all data sent (exit 3); the wait's result is not in the messages"
    # Exit 4 (Windows MIDI stuck) and a flasher that timed out can happen before, during
    # or after the send: only the flasher's own log tells.
    got = _flash_from_log(flash_log or "")
    if got:
        return got[0], got[1], "outcome from the flasher's log"
    return NOT_KNOWN, NOT_KNOWN, "the messages do not show how far the flash got"


def _flash_actor(outcome: str, sent: str) -> str:
    """Choice 4 of the plan: only a flash that sent nothing is tried again, and only one whose
    data all went in waits and reads the OS again; the rest end the run for the owner."""
    if outcome == NOTHING_COMMITTED:
        return ELKBENCH if sent == NO else OWNER     # choice 4: one more try only if nothing sent
    if outcome == NOT_CONFIRMED:
        return ELKBENCH                             # wait, read the OS again, then a power cycle
    return OWNER                                    # never restarted, other OS, not known


# --- the rules -------------------------------------------------------------------------

def _winmidi_nothing_sent(text: str, msg: str) -> bool:
    """True when every Windows send try of the failing call said 'nothing sent'.

    The failure names its tries, "midiOutX failed: N (midiOutX N; midiOutX N)", or only one,
    "midiOutX failed: N". The last block of "winmidi: SysEx send try K failed (CODE), nothing
    sent" lines must hold exactly those codes in that order, ending at the last try."""
    m = re.search(r"(midiOut\w+) failed: (\d+)(?: \((.*)\))?", msg)
    if not m:
        return False
    if m.group(3):
        tries = re.findall(r"(midiOut\w+ \d+)", m.group(3))
    else:
        tries = [f"{m.group(1)} {m.group(2)}"]
    said = re.compile(r"^winmidi: SysEx send try (\d+) failed \((midiOut\w+ \d+)\), nothing sent\s*$")
    block, prev = [], False
    for l in _lines(text):
        s = said.match(l.strip())
        if s:
            if not prev:
                block = []
            block.append((int(s.group(1)), s.group(2)))
        prev = bool(s) or (prev and not l.strip())
    tail = block[-len(tries):] if len(block) >= len(tries) else []
    return bool(tail) and [c for _, c in tail] == tries and \
        [k for k, _ in tail] == list(range(1, len(tries) + 1))


def classify(text: str, *, kind: str | None = None, expected_os: str | None = None,
             flash_log: str | None = None) -> FailureType:
    """The failure type of a failed run.

    text: everything the job printed (its log). kind: "flash" when the job was a flash
    (taken from the text when it holds the flasher's command line). expected_os: the OS the
    flash should have brought, if known. flash_log: the flasher's full log of this flash,
    which settles outcomes the job's last line cannot (Windows MIDI stuck, a timeout)."""
    section, msg = find_failure(text)
    setup = _is_setup(section)
    is_flash = kind == "flash" or bool(_FLASH_CMD.search(text or "")) or \
        (section or "").strip().lower() == "flash" or msg.startswith("flash failed")

    def out(t, actor, sent=NOT_KNOWN, reason="", outcome=None):
        return FailureType(t, actor, sent, outcome, section, setup, msg, reason)

    if not msg:
        return out(UNKNOWN, THREAD, reason="no failure line in the messages")
    low = msg.lower()

    # Set-up on the PC, before or around the unit work.
    if "needs emulator-run" in msg:
        return out(HARNESS, THREAD, NO, "the plan was refused before it ran: no emulator pass")
    if re.search(r"ModuleNotFoundError|No module named|FileNotFoundError|\[WinError 2\]", msg):
        return out(HARNESS, THREAD, reason="a program or module is missing on the PC")

    # Flashes, whatever the cause (a MIDI error during a flash is still a flash).
    if is_flash and not msg.startswith("elklock:"):
        outcome, sent, why = _flash(msg.split("flash failed: ", 1)[-1], text,
                                    expected_os, flash_log)
        return out(FLASH, _flash_actor(outcome, sent), sent, why, outcome)

    # Windows MIDI on the PC.
    if "did not return from midiout" in low or "midi service looks stuck" in low:
        return out(MIDI, OWNER, reason="the Windows MIDI service is stuck: a USB replug by hand")
    if re.search(r"midiOut\w+ failed", msg) or "midiOutLongMsg" in msg:
        if _winmidi_nothing_sent(text, msg):
            return out(MIDI, ELKBENCH, NO, "every send try said nothing was sent")
        return out(MIDI, THREAD, reason="a Windows MIDI send failed; whether it reached the unit is not shown")

    # Keys.
    if "key action expired" in low or "key cleanup or action still pending" in low:
        return out(KEY, THREAD, YES, "a key action was sent and not completed in time")
    if re.search(r"refused 0x12\b", msg):                 # 0x12 = the remote-keys ACTION request
        return out(KEY, THREAD, YES, "the mod refused a key action")

    # Screens.
    if "screen differs from" in low:
        return out(SCREEN, THREAD, reason="the screen did not match its reference")

    # Audio checks.
    if re.search(r"audio-(dropouts|compare|record)\b", msg):
        return out(AUDIO, THREAD, reason="an audio check failed")

    # The unit did not answer, or answered late.
    if re.search(r"no answer to RPC 0x[0-9A-Fa-f]+|TimeoutError: no answer"
                 r"|still empty \d+ s after the keys|no SysEx came back within"
                 r"|not listed again within|\.status not read", msg):
        sent = YES if "after the keys" in msg else NOT_KNOWN
        return out(SILENT, ELKBENCH, sent, "the unit did not answer within the wait")
    if re.search(r"TimeoutExpired: Command .* timed out after", msg):
        return out(SILENT, ELKBENCH, reason="a command to the unit did not finish within its time")
    if re.search(r"expected one .* MIDI port pair", msg):
        return out(SILENT, ELKBENCH, NO, "the unit's port is not on USB; nothing could be sent")

    # Saved mod data and the unit's own messages.
    if re.search(r"^fail (expect-mods|expect-status|owner-mods)\b|^FAIL: |no short message came"
                 r"|answered TELOS \w+ (NO_FIT|ERR|FAIL)", msg):
        return out(DATA, THREAD, reason="saved data or the unit's messages were not as expected")

    if msg.startswith("elklock:"):
        return out(UNKNOWN, THREAD, NO, "the claim was gone before the next part: nothing was sent")
    return out(UNKNOWN, THREAD, reason="no rule matched")


def classify_dict(text: str, **kw) -> dict:
    return classify(text, **kw).as_dict()
