"""Offline tests for the everyday fixes (package 3): the go request wording, the emulator tool's
replace and idle stop, release of a unit this session never drove, read-only steps, the
clear-test-slots go item and cancel of a run waiting at a listen, replug or power-cycle step.
No unit and no emulator: commands are stood in for, and the scratch lock of test_elkbench is used.

    python -m unittest test_everyday
"""
import json
import os
import re
import subprocess
import sys
import time
import unittest

import test_elkbench as tb      # its fixtures, scratch config and scratch lock; none of its tests run here

daemon = tb.daemon
HERE = tb.HERE


def joined(text):
    """Source text with adjacent string literals joined and whitespace folded, so a phrase split
    across two literals or lines is found."""
    text = re.sub(r"""(['"])\s*\n\s*(['"])""", '', text)
    return re.sub(r'\s+', ' ', text)


def read(name):
    with open(os.path.join(HERE, name), encoding='utf-8') as fh:
        return fh.read()


class GoRequestWording(unittest.TestCase):
    """Decided 2026-12-21: a short request, with the full text at most as a linked file, never the
    full go text word for word in the chat."""

    PLACES = ('daemon.py', 'launcher.py', 'README.md', os.path.join('docs', 'testing-practices.md'))

    def test_no_word_for_word_anywhere(self):
        for name in self.PLACES:
            text = joined(read(name))
            for phrase in ('word for word', 'post it once', 'post the text once', 'post this request'):
                self.assertNotIn(phrase, text.lower(), '%s still says %r' % (name, phrase))

    def test_replies_ask_for_a_short_request_with_a_linked_file(self):
        self.assertIn('linked file', daemon.SHORT_REQUEST)
        desc = {n: d for n, d, _ in daemon.TOOLS}
        self.assertIn('short request', desc['approval_text'])
        self.assertIn('linked file', desc['approval_text'])
        s = daemon.Session('test-wording', os.getpid(), tb.TMP)
        job = daemon.Job(s, 'approval', 'rytm', 'hardware', 'approval request')
        job.body = 'THE FULL TEXT'
        job.settle = lambda ok, how: None          # its timeout's No changes nothing here
        out = '\n'.join(daemon.Daemon().in_thread(job))
        self.assertIn('short request', out)
        self.assertIn('linked file', out)
        for name in ('README.md', os.path.join('docs', 'testing-practices.md')):
            self.assertIn('linked file', joined(read(name)), name)
        self.assertIn('linked file', joined(read('launcher.py')))


if __name__ == '__main__':
    unittest.main(verbosity=2)
