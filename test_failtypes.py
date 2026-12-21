# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for failtypes.py (sorting a failed run by its failure type). All messages are made up."""
import unittest

import failtypes as ft


def plan(section, message, ok=("start",)):
    """A plan runner's output that failed in `section`."""
    lines = ["$ python run plan.txt", "demo plan on rytm: FAIL (3 steps, 9 s) - C:\\tmp\\runs\\demo"]
    lines += [f"  ok   {s}" for s in ok]
    lines += [f"  FAIL {section}", f"first failure, {section}: {message}"]
    return "\n".join(lines) + "\n"


FLASH_CMD = "$ python -m elkflash upgrade C:\\tmp\\X12.syx --port \"Analog Rytm\" --yes --no-confirm --wait --quiet\n"


class FindFailure(unittest.TestCase):
    def test_plan_line(self):
        sec, msg = ft.find_failure(plan("setup: SAVE PROJECT AS 121", "AssertionError: boom"))
        self.assertEqual(sec, "setup: SAVE PROJECT AS 121")
        self.assertEqual(msg, "AssertionError: boom")

    def test_steps_line(self):
        sec, msg = ft.find_failure("ok mods-put 1 files\nfail expect-mods: 0 loaded\n")
        self.assertIsNone(sec)
        self.assertEqual(msg, "fail expect-mods: 0 loaded")

    def test_nothing(self):
        self.assertEqual(ft.find_failure("ok one\nok two\n"), (None, ""))


class Types(unittest.TestCase):
    def check(self, text, type_, actor, sent=None, **kw):
        r = ft.classify(text, **kw)
        self.assertEqual(r.type, type_, r)
        self.assertEqual(r.actor, actor, r)
        if sent:
            self.assertEqual(r.sent, sent, r)
        self.assertIn(r.type, ft.TYPES)
        return r

    def test_screen(self):
        r = self.check(plan("setup: CREATE NEW", "AssertionError: screen differs from home.bin: 12 pixels "
                            "differ in rows 2-6, columns 1-5"), ft.SCREEN, ft.THREAD, ft.NOT_KNOWN)
        self.assertTrue(r.in_start_setup_cleanup)

    def test_screen_not_setup(self):
        r = self.check(plan("check 3: the page", "AssertionError: screen differs from p.bin: 4 pixels "
                            "differ in rows 1-2, columns 1-2"), ft.SCREEN, ft.THREAD)
        self.assertFalse(r.in_start_setup_cleanup)

    def test_key_expired(self):
        self.check(plan("check 1", "RuntimeError: key action expired: ok"), ft.KEY, ft.THREAD, ft.YES)

    def test_key_pending(self):
        self.check(plan("start", "TimeoutError: key cleanup or action still pending; not replayed"),
                   ft.KEY, ft.THREAD, ft.YES)

    def test_key_refused(self):
        self.check(plan("check 2", "_RequestRefused: the mod refused 0x12: stale session or operation"),
                   ft.KEY, ft.THREAD, ft.YES)

    def test_silent_rpc(self):
        self.check(plan("check d", "TimeoutError: no answer to RPC 0x04"), ft.SILENT, ft.ELKBENCH, ft.NOT_KNOWN)

    def test_silent_save(self):
        self.check(plan("setup: SAVE PROJECT AS 121",
                        "DataError: /projects/121 still empty 15 s after the keys: check the unit"),
                   ft.SILENT, ft.ELKBENCH, ft.YES)

    def test_silent_command_timeout(self):
        self.check("TimeoutExpired: Command '['run', 'ls']' timed out after 60 seconds\n", ft.SILENT, ft.ELKBENCH)

    def test_silent_restart(self):
        self.check("fail telos restart: /mods not listed again within 90 s\n", ft.SILENT, ft.ELKBENCH)

    def test_silent_no_sysex(self):
        # A reply to a request that never came: the unit is silent.
        self.check(plan("page", "AssertionError: no SysEx came back within 0.5 s"), ft.SILENT, ft.ELKBENCH)

    def test_port_missing(self):
        self.check("Traceback (most recent call last):\n  File \"x.py\", line 1\n"
                   "OSError: expected one Analog Rytm MIDI port pair (ports: none). Is it connected\n",
                   ft.SILENT, ft.ELKBENCH, ft.NO)

    def test_short_message_is_data(self):
        # The unit's own MIDI output is what such a check tests: not a silent unit.
        self.check(plan("check d1: a knob turn", "AssertionError: no short message came within 1 s"),
                   ft.DATA, ft.THREAD)

    def test_data(self):
        self.check("FAIL: 0 loaded, expected 1\nfail expect-mods (C:\\tmp\\s.txt)\n", ft.DATA, ft.THREAD)
        self.check("fail owner-mods clear-for-run: telos set m.elemod off answered TELOS SET NO_FIT "
                   "m.elemod off\n", ft.DATA, ft.THREAD)

    def test_audio(self):
        self.check(plan("take (hardware)", "AssertionError: audio-dropouts take 1,2: FAIL: 9 faults"),
                   ft.AUDIO, ft.THREAD)

    def test_harness(self):
        r = self.check(plan("flash", "a hardware flash needs emulator-run = a passing emulator run of "
                            "this plan", ok=()), ft.HARNESS, ft.THREAD, ft.NO)
        self.assertIsNone(r.flash_outcome)
        self.check(plan("take (hardware)", "AssertionError: audio-record 10 take: ModuleNotFoundError: "
                        "No module named 'numpy'"), ft.HARNESS, ft.THREAD)

    def test_unknown(self):
        self.check("ok one\n", ft.UNKNOWN, ft.THREAD, ft.NOT_KNOWN)
        self.check(plan("check", "ValueError: something new"), ft.UNKNOWN, ft.THREAD, ft.NOT_KNOWN)

    def test_claim_gone(self):
        self.check("demo part 1 of 2 on a4: PASS (1 steps, 9 s)\nelklock: claim a4 first: a4 free\n",
                   ft.UNKNOWN, ft.THREAD)


class Midi(unittest.TestCase):
    def test_send_failed_not_known(self):
        r = ft.classify(plan("SAVE PROJECT AS 122", "OSError: midiOutLongMsg failed: 64"))
        self.assertEqual((r.type, r.sent, r.actor), (ft.MIDI, ft.NOT_KNOWN, ft.THREAD))

    def test_nothing_sent_proved(self):
        text = ("winmidi: SysEx send try 1 failed (midiOutPrepareHeader 6), nothing sent\n"
                "winmidi: SysEx send try 2 failed (midiOutPrepareHeader 6), nothing sent\n"
                + plan("check", "OSError: midiOutPrepareHeader failed: 6 (midiOutPrepareHeader 6; "
                       "midiOutPrepareHeader 6)"))
        r = ft.classify(text)
        self.assertEqual((r.type, r.sent, r.actor), (ft.MIDI, ft.NO, ft.ELKBENCH))

    def test_nothing_sent_needs_every_try(self):
        # Only one of two tries said "nothing sent": not proof.
        text = ("winmidi: SysEx send try 1 failed (midiOutPrepareHeader 6), nothing sent\n"
                + plan("check", "OSError: midiOutPrepareHeader failed: 6 (midiOutPrepareHeader 6; "
                       "midiOutPrepareHeader 6)"))
        self.assertEqual(ft.classify(text).sent, ft.NOT_KNOWN)

    def test_other_code_is_not_proof(self):
        text = ("winmidi: SysEx send try 1 failed (midiOutLongMsg 1), nothing sent\n"
                + plan("check", "OSError: midiOutLongMsg failed: 64"))
        self.assertEqual(ft.classify(text).sent, ft.NOT_KNOWN)

    def test_nothing_sent_is_for_the_failing_call_only(self):
        # Keys went out earlier in the section: "no" covers only the failed send.
        text = ("winmidi: SysEx send try 1 failed (midiOutLongMsg 1), nothing sent\n"
                + plan("cleanup: DELETE project 121", "OSError: midiOutLongMsg failed: 1 (midiOutLongMsg 1)"))
        r = ft.classify(text)
        self.assertEqual(r.sent, ft.NO)
        self.assertTrue(r.in_start_setup_cleanup)
        self.assertIn("failing call", ft.__doc__)

    def test_service_stuck(self):
        r = ft.classify("error: Windows MIDI did not return from midiOutClose in 10 s: the MIDI service "
                        "looks stuck; close other MIDI programs\n")
        self.assertEqual((r.type, r.actor), (ft.MIDI, ft.OWNER))


class Flash(unittest.TestCase):
    def check(self, text, outcome, sent, actor, **kw):
        r = ft.classify(text, **kw)
        self.assertEqual(r.type, ft.FLASH, r)
        self.assertEqual((r.flash_outcome, r.sent, r.actor), (outcome, sent, actor), r)
        self.assertIn(r.flash_outcome, ft.FLASH_OUTCOMES)

    def test_ping_unanswered(self):
        self.check(FLASH_CMD + "failed (exit 1): error: no reply to command 0x01 (seq 1) in 10 s\n",
                   ft.NOTHING_COMMITTED, ft.NO, ft.ELKBENCH)

    def test_ping_unanswered_in_plan(self):
        self.check(plan("flash", "flash failed: failed (exit 1): error: no reply to command 0x01 (seq 1) "
                        "in 10 s", ok=()), ft.NOTHING_COMMITTED, ft.NO, ft.ELKBENCH)

    def test_stopped_at_offset(self):
        self.check(plan("flash", "flash failed: failed (exit 1): upgrade failed: device stopped answering "
                        "at offset 0 of 1000", ok=()), ft.NOTHING_COMMITTED, ft.YES, ft.OWNER)

    def test_stuck_after_send(self):
        self.check(plan("flash", "flash failed: failed (exit 3): no answer for 90 s and the USB port never "
                        "went away: the device is most likely stuck", ok=()),
                   ft.NOT_CONFIRMED, ft.YES, ft.ELKBENCH)

    def test_port_gone(self):
        self.check(FLASH_CMD + "failed (exit 3): the port has not come back in 90 s: the device is still "
                   "writing\n", ft.NOT_CONFIRMED, ft.YES, ft.ELKBENCH)

    def test_no_restart(self):
        self.check(FLASH_CMD + "failed (exit 3): the device is still answering after 90 s and its port "
                   "never went away: it has not restarted (was the upgrade committed?)\n",
                   ft.NEVER_RESTARTED, ft.YES, ft.OWNER)

    def test_exit3_screenshot_only(self):
        self.check(FLASH_CMD + "failed (exit 3): last screen the device sent: C:\\tmp\\a.png\n",
                   ft.NOT_KNOWN, ft.YES, ft.OWNER)

    def test_other_os(self):
        self.check(plan("flash", "flash came back on OS 1.00, not X12: the flashed OS is not running "
                        "(ok: back after 9 s: Analog Rytm, OS 1.00)", ok=()), ft.OTHER_OS, ft.YES, ft.OWNER)

    def test_back_needs_expected(self):
        text = FLASH_CMD + "ok: back after 20 s: Analog Rytm, OS Y34\n"
        self.check(text, ft.OTHER_OS, ft.YES, ft.OWNER, expected_os="X12")
        self.check(text, ft.NOT_KNOWN, ft.YES, ft.OWNER)

    def test_midi_stuck_not_known(self):
        text = plan("flash", "flash failed: failed (exit 4): Close Transfer and other MIDI programs.", ok=())
        self.check(text, ft.NOT_KNOWN, ft.NOT_KNOWN, ft.OWNER)

    def test_midi_stuck_after_commit(self):
        log = ("device:   Analog Rytm, OS 1.00\nsent 1000 bytes in 2 chunks, 1.0 s\n"
               "Committed: the device is erasing and writing its flash now\n"
               "waiting up to 90 s for the device to restart\n"
               "error: Windows MIDI did not return from midiOutClose in 10 s\n")
        text = plan("flash", "flash failed: failed (exit 4): Close Transfer and other MIDI programs.", ok=())
        self.check(text, ft.NOT_CONFIRMED, ft.YES, ft.ELKBENCH, flash_log=log)

    def test_midi_stuck_mid_send(self):
        log = ("device:   Analog Rytm, OS 1.00\n-> seq 5 cmd 0x50 (11 bytes)\n<- reply to 5\n"
               "-> seq 6 cmd 0x51 (300 bytes)\n   300/1000 bytes   30.0%"
               "error: Windows MIDI did not return from midiOutClose in 10 s\n")
        self.check(FLASH_CMD + "failed (exit 4): Close Transfer and other MIDI programs.\n",
                   ft.NOTHING_COMMITTED, ft.YES, ft.OWNER, flash_log=log)

    def test_timeout_all_sent(self):
        log = "device:   Analog Rytm, OS 1.00\n   500/1000 bytes   50.0%   1000/1000 bytes  100.0%"
        text = plan("flash", "Command '['python', '-m', 'elkflash', 'upgrade', 'x.syx']' timed out after "
                    "900 seconds", ok=())
        self.check(text, ft.NOT_KNOWN, ft.NOT_KNOWN, ft.OWNER)
        self.check(text, ft.NOT_KNOWN, ft.YES, ft.OWNER, flash_log=log)

    def test_midi_error_inside_flash_is_flash(self):
        r = ft.classify(FLASH_CMD + "error: Windows MIDI did not return from midiOutClose in 10 s: the MIDI "
                        "service looks stuck\n")
        self.assertEqual(r.type, ft.FLASH)

    def test_as_dict(self):
        d = ft.classify_dict(FLASH_CMD + "failed (exit 1): error: no reply to command 0x01 (seq 1) in 10 s\n")
        self.assertEqual(d["type"], "flash")
        self.assertEqual(d["flash_outcome"], "nothing committed")


if __name__ == "__main__":
    unittest.main()
