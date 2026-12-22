"""A stopped run that costs no new go: the rules, with no daemon in them.

Second try: a go may say that a plan which ended in FAIL runs once more under the same go, and that a
flash which provably sent nothing is tried once more. Everything the go assumed must still hold; what
does not is named. The first FAIL stays on record: the best result is PASS ON THE SECOND TRY.

Hold: after a stop the session may keep its claim for up to HOLD_S to ask for a small addition. The time
is kept in the claim itself (elklock's holder process); the daemon ends a hold with a proper release."""

HOLD_S = 1800
HOLD_LEAD = 20              # s before a hold's end at which the daemon releases, so the claim never idles out first
PASSED = 'PASS ON THE SECOND TRY'
FAILED = 'FAIL ON THE SECOND TRY TOO'

PLAN_LINE = ('SECOND TRY of %s: if it ends in FAIL, it may run once more under this go, with the same file, references, '
             'build and emulator pass and nothing else run in between, once project slots %s have been copied to the '
             'run folder and erased. The first FAIL stays on record. A plan that has flashed gets none')
FLASH_LINE = ('A FLASH THAT FAILS (%s): one more try only when its messages prove that nothing was sent. When all of '
              'it was sent and the unit gives no OS after the wait: you power cycle it by hand and say done in the '
              'thread, its OS is read twice, and the run goes on only on the flashed OS. Anything else ends the run')

KEPT = ('unit', 'path', 'file_sha', 'key', 'pass')     # what must be the same for a second try of a plan


def differences(was, now, keys=KEPT):
    """What a second try would run otherwise than the go listed: ['build: A, now B', ...]."""
    names = {'path': 'plan file', 'file_sha': 'contents of the plan file', 'key': 'steps, references or OS file',
             'pass': 'recorded emulator pass'}
    out = []
    for k in keys:
        if was.get(k) != now.get(k):
            out.append('%s: %s, now %s' % (names.get(k, k), short(was.get(k)), short(now.get(k))))
    return out


def short(v):
    v = 'none' if v is None else str(v)
    return v[:12] if len(v) == 64 and ' ' not in v else v


def try_refusal(item, what):
    """Why `item` of a go has no second try left to give, whatever the unit's state, or None."""
    if not item.get('second_try'):
        return 'this go has no second-try line for %s: it gives one run' % what
    if item.get('second_used'):
        return '%s has had its second try (%s): a third run needs a new go' % (what, item['second_used'])
    if not item.get('used'):
        return '%s has not run under this go yet: run it without second_try' % what
    if not item.get('first'):
        return ('the first run of %s did not end in FAIL (a pass, a recovery and a cancelled run get no second try), '
                'or has not ended' % what)
    return None


def unit_refusal(first, nonce, last_run, os_left):
    """Why the unit is not as the first try left it, or None. first: the record made at its FAIL; the others
    are the claim, the last hardware run on the unit and the OS on record now."""
    if first.get('nonce') != nonce or not nonce:
        return 'the claim it failed under has ended: another state may be on the unit'
    if last_run != first.get('run'):
        return '%s has run on the unit since %s failed' % (last_run, first.get('run'))
    if list(first.get('os_left') or []) != list(os_left or []):
        return 'the OS on record was %s, now %s' % (os_name(first.get('os_left')), os_name(os_left))
    return None


def os_name(left):
    return left[0] if left else 'as the claim found it'


def first_line(first):
    """The first try, as every result of the second one shows it."""
    return 'first try: FAIL, %s (%s, %s)' % (first.get('type') or 'not typed', first.get('run'),
                                            first.get('evidence') or 'no run folder')
