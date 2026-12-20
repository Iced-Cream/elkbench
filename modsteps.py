# SPDX-License-Identifier: GPL-2.0-or-later
"""Plan steps for the Drive Loader (the Rytm's, and the A4 MKII's): mods tested on a fixed base build
instead of a flashed build per test (decided 2026-11-09).

    mods-put "~T NAME" FILE...     make the ~T folder below /mods if it is not there and upload the
                                   files into it (paths relative to the plan); release removes them.
                                   Each file is saved in place or the step fails: a file in use (a
                                   0.12 loader's .status `payload` line) is refused before the upload,
                                   and an upload the unit kept as .new for the next boot fails it
                                   (use --pending for that; decided 2026-11-22)
    mods-put "~T NAME" --new FILE...
                                   the folder must not be in /mods; no mkdir: the upload names it,
                                   and the loader makes it (an upload into a missing folder)
    mods-put "~T NAME" --pending FILE...
                                   an upload over files in use (drive-loader-ar2 0.12: a running
                                   mod's file whose payload the unit keeps): each FILE must already
                                   be in the folder with no FILE.new beside it, the route must keep
                                   the upload as FILE.new for the next boot (`pending restart:`;
                                   modsgate exits 0 on a 0.12 pin, 2 on an older one), and both
                                   FILE and FILE.new must be listed after. A put that saves in
                                   place fails this form; the plain form is unchanged
    mods-active PATH...            write /mods/active: the mods the next boot links, in this order
                                   (paths below /mods, in ~T folders). The first one in a session
                                   saves the active that was there; release writes it back
    mods-active none               an empty /mods/active: the next boot links nothing
    mods-active restore            write the saved active back now (before a stock flash, say); the
                                   ~T active only: an owner store cleared for the go stays cleared
    owner-mods put-back            in a plan with owner-mods = clear-for-run, as its last step: the
                                   go's last such plan of the unit puts the owner's store back here
                                   (the ~T active written back first, then the owner's mods from the
                                   backup manifest, a restart and the read back; ownerclear.py), so
                                   it is back before a later flash and its emulator pass covers it
    expect-mods N loaded [ID...] [others=refused]
                                   read /mods/.status: the last boot linked exactly N mods, all
                                   `loaded`, the IDs among them, nothing skipped, and a boot line.
                                   others=refused: records the boot refused, of IDs not named, are
                                   no failure (an owner's mod on that the build refuses).
                                   ID=K: that mod loaded with exactly K boot-linked sites applied
                                   (+Drive v2 `site` lines). A v2 `store:` line must not say
                                   `write failed`. Only `ID STATE CODE ARG [DETAIL]` lines are mod
                                   records; header, `boot:`, `store:`, `site`, the 0.12 payload
                                   lines and any line a later loader adds are not
    expect-status TEXT...          read /mods/.status: each TEXT is found inside one of its lines
                                   (a plain, case-sensitive substring; quote TEXT with spaces, e.g.
                                   expect-status "updates at boot: 1 applied" "pending /mods/~T PAY/x.elemod").
                                   not=TEXT: no line holds TEXT (expect-status not="PROJECT MODS NOT LOADED").
                                   On a failure the whole .status is shown
    mods-plant-armed               upload /mods/.armed, the loader's crash flag, through modsgate's
                                   plant-armed (the write policy asked first: .armed keeps its own
                                   path rule and stays out of the claim's manifest), then list /mods
                                   to show it there. Only a loader built with -DDL_TEST_ARMED takes
                                   it (the DLB2-era drive-loader 0.1 run build; no upstream loader
                                   has the #ifdef in route.c): every other route refuses dot names,
                                   and the step fails saying so. The next boot with mods skips them
                                   once and deletes .armed; a boot with mods also deletes it itself
                                   about 10 s in, so plant it later than that after a boot
    expect-mods-file PATH...       list /mods afresh (and each folder on the way): each PATH below
                                   /mods is listed (a file; PATH/ a folder; 3 folders deep at most).
                                   not=PATH: nothing of that name (any case, file or folder) is
                                   listed there. Any listing it needs that fails or holds 254+
                                   rows (maybe cut) fails the step. Dot files: only a DL_TEST_ARMED
                                   0.1 route lists them (later routes list only .build, .status and
                                   .store), so not=.NAME needs a dot file shown listed earlier in
                                   the session (a mods-plant-armed, or expect-mods-file .NAME)
    mods-remove "~T NAME"          remove a ~T folder this session's mods-put made, with the files
                                   it put there, and list /mods to show it gone: before a stock
                                   flash, so stock never boots with a run's .elemod on /mods
    mods-clear-refused "~T NAME" FILE
                                   a Data RPC Clear (USB delete, modsgate rm) of a file in use that
                                   this session's mods-put made: passes only when the unit refuses
                                   it as in use, the file is still listed at the same size after,
                                   and its `payload` line is still in /mods/.status (drive-loader
                                   0.12: a running mod's file whose payload the unit keeps)
    mods-backup                    read every file below /mods (3 folders deep; active, .store,
                                   .build and .status too) into the evidence folder's
                                   mods-backup-HHMMSS, each at its listed size: a copy of what
                                   the unit held before a step that may remove it (telos format)
    telos OP ...                   TELOS's SysEx transfer (drive-loader-ar2 0.13 and drive-loader-a4mk2
                                   0.3 telos.c, TELOS.md; on the A4 FORMAT empties its whole loader store)
                                   through modsgate's `telos` op; each passes only when the unit's
                                   answer is the expected status (expect=STATUS, OK by default: a
                                   name such as NO_FIT, IN_USE, RUNNING, or a number):
      telos info [expect=S]
      telos list [has=NAME]... [not=NAME]... [entry=NAME:FLAGS:STATE:CODE]...
                                   INFO then every ENTRY; NAME listed / not listed; an entry's
                                   flags (1 = in /mods/active), last boot state and code (* any)
      telos put FILE [on] [expect=S] [code=N]
                                   BEGIN/DATA/END of FILE (its name, a `~T ` .elemod, is the
                                   upload's: transfers/ or over the same name); `on` sets it too
      telos set NAME on|off [expect=S] [code=N]
                                   code=N: S_NO_FIT's first refusal code (docs/FORMAT.md)
      telos delete NAME [expect=S]
      telos abort FILE             BEGIN, one DATA, ABORT, then a DATA answered NO_UPLOAD
      telos format [expect=S]      expect=OK removes EVERYTHING under /mods, the owner's files
                                   too (flagged in the go request); expect=RUNNING its refusal
      telos restart [back=S]       RESTART answered OK, then /mods listed again within S seconds
                                   (90 by default): the unit rebooted through APPLY & RESTART
                                   (protocol 2: /mods/.status read again by READ instead)
      telos read NAME [save FILE] [expect=S]
                                   READ (protocol 2: drive-loader-ar2 0.21, drive-loader-a4mk2 0.9)
                                   of one file by name: .build, .status, .store, .units, active or a
                                   listed entry (any name: a read only), into the evidence folder as
                                   FILE (a bare file name; telos-read-NAME-HHMMSS.bin by default).
                                   expect=NOT_FOUND passes on a name that is not there.
                                   match=FILE (a file of the plan) or match=saved:NAME (an earlier
                                   read's save NAME): the bytes read have that file's sha256
    Protocol 3 (drive-loader-ar2 0.24, drive-loader-a4mk2 0.11; a plan with any of these needs an
    earlier `telos info protocol=3`, and each step asks INFO afresh and fails below 3):
      telos info protocol=N        INFO's protocol is N; from 3 its count at +26 is at least the
                                   u16 entry count at +2
      telos tree [has=SPEC]... [not=SPEC]... [save FILE]
                                   READ .tree whole (read only): no line deeper than 3 folders, no
                                   .lib, dot file or active line; SPEC is `D path/`, `F path`,
                                   `P path`, `P path -> entry` or `P -> entry`
      telos entries2 [has=NAME]... [not=NAME]...
                                   ENTRY2 to INFO's count and ENTRY's list (read only): ENTRY's
                                   short names first in its order, 32-63 byte names only past it
      telos mkdir PATH [expect=S]  MKDIR of a `~T ` folder (every part `~T `, 3 deep at most); an
                                   empty one stays after release (TELOS has no RMDIR)
      telos link PATH ENTRY [expect=S]
                                   LINK of a `~T ` pointer to a `~T ` entry (OK for the same one
                                   again, EXISTS for another, NOT_FOUND for no such entry)
      telos unlink PATH [expect=S] UNLINK of a `~T ` pointer or a transfers/`~T ` one (NOT_FOUND
                                   when gone, BAD for a path that is not a pointer)
      telos store-send saved:NAME  BEGIN .store of the bytes an earlier `telos read .store save
                                   NAME` of this run took; kept as .store.new for the next boot
                                   (read it back with telos read .store.new match=saved:NAME);
                                   release DELETEs one no restart put in place
      telos store-send junk FILE expect=BAD
                                   a file the loader's ds_decode refuses (BAD); nothing kept
      telos backup-restore-t       telos_unit's backup and restore on the `~T ` part only: read
                                   the `~T ` entries, their folders, pointers and active order,
                                   switch them off (a restart if one ran), delete, upload again,
                                   rebuild, on in order, then compare the `~T ` .tree lines,
                                   active order and bytes
                                   TELOS write names are `~T ` .elemod file names (63 bytes at most
                                   from protocol 3, 31 before); read's NAME is any name the loader
                                   reads. Reads cover the whole store, owner's too; writes never do

Protocol 2 (decided 2026-12-16): drive-loader-ar2 0.21 and drive-loader-a4mk2 0.9 have no /mods Data
route; TELOS INFO says protocol 2 and READ reads a file by name. Each mods step asks INFO first (no
cache: a flash or restart changes the loader) and on protocol 2 or later works over TELOS:
expect-mods and expect-status READ .status; expect-mods-file checks a top-level NAME against the
ENTRY list (.build, .status, .store, .units and active by READ; a path with folders is refused: the
library is flat); mods-backup READs .build, .status, .store, .units, active and every listed entry
(partial: no pointer folders, .new files or names over 31 bytes); mods-active restore sets the
session's `~T` entries back by SET and compares active by READ; telos put/set/format save active by
READ. mods-put, mods-remove, mods-active PATH/none, mods-clear-refused and mods-plant-armed have no
TELOS equivalent (folders, an ordered active, a Data RPC Clear, a dot file) and fail naming the
telos step to use. On protocol 1, or a loader that does not answer INFO, every step runs over the
route as before.

Both loaders serve /mods through the same Data RPC route, so the steps and modsgate are the same
on both units. The A4 has no +Drive file system: its loader keeps /mods (folders 3 deep, as the
Rytm's) in its own store in free +Drive sectors and writes an upload straight to them, so its file
limit is the mods' area in core_ddr rather than the Rytm loader's stage (MAX_FILE).

The loader links mods only at boot, so a new active takes effect after a reboot: a `power-cycle`
step, or the base build flashed over itself in a plan of its own. The steps run through
modsgate (the deployed write policy decides every write), on the unit under the claim or on the
session's emulator. testplan never sees them: elkbench runs the plan in parts, as at a power
cycle. Nothing here talks to a unit.
"""
import os
import re
import shlex

OPS = ('mods-put', 'mods-active', 'expect-mods', 'expect-status', 'mods-remove', 'mods-clear-refused', 'telos', 'mods-backup',
       'mods-plant-armed', 'expect-mods-file', 'owner-mods')
TELOS_OPS = ('info', 'list', 'put', 'set', 'delete', 'abort', 'format', 'restart', 'read', 'tree', 'entries2',
             'mkdir', 'link', 'unlink', 'store-send', 'backup-restore-t')
# protocol 3 (drive-loader-ar2 0.24, -a4mk2 0.11; elekloader e69a730): these steps, and a `~T ` name of 32 to 63
# bytes, need an earlier `telos info protocol=3` in the plan (precondition first), and ask INFO again when they run
P3_OPS = ('tree', 'entries2', 'mkdir', 'link', 'unlink', 'store-send', 'backup-restore-t')
OWNER_PROTOCOL = 3
READ_PROTOCOL = 2                     # TELOS INFO's protocol from which the loader has READ and no /mods route
READ_NAMES = ('.build', '.status', '.store', '.units', 'active')   # READ's own names (telos.c read_named)
READ_NAMES3 = READ_NAMES + ('.tree', '.store.new', '.units.new')     # and protocol 3's
BARE_FILE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,63}')         # telos read's save FILE
TELOS_STATUS = ('OK', 'BUSY', 'BAD', 'NO_STORE', 'EXISTS', 'DIR_FULL', 'NO_ROOM', 'ORDER', 'CRC', 'WRITE',
                'NOT_FOUND', 'NO_UPLOAD', 'NO_FIT', 'IN_USE', 'RUNNING')
# the largest .elemod a mods-put uploads, per unit with a Drive Loader
MAX_FILE = {
    'rytm': 4 * 1024 * 1024,          # under the loader's live stage after boot (drive-loader-ar2's
                                      # .status `stage:` line: 4,707,120 bytes, free tail, on PCK4 in
                                      # T480; the 64 KB DL_STAGING_SIZE is only the floor); 4 MB stays
                                      # under it (decided 2026-11-22)
    'a4': 0x47C00000 - 0x45650000,    # core-a4mk2's mods area in core_ddr (37.7 MB); uploads go
}                                     # straight to the loader's sector store, no stage
MAX_ACTIVE = 256                      # DL_MAX_MODS
MAX_DEPTH = 3                         # DL_DEPTH: folders below /mods the route reaches
LIST_TRUST = 254                      # a /mods listing this long may be cut (the write policy's)
ROUTE_DOTS = ('.build', '.status', '.store')   # the dot names every route lists or makes itself
NAME_CHARS = re.compile(r"[A-Z0-9 +\-=&/#@?%$~]*")


def words(line):
    try:
        return shlex.split(line, comments=True)
    except ValueError:
        return line.split()


def op_of(line):
    """-> the mods op of a step line, or None."""
    w = words(line)
    return w[0].lower() if w and w[0].lower() in OPS else None


def is_mods_step(line):
    return op_of(line) is not None


def tname_ok(name):
    """A ~T name (guidelines E1): `~T ` plus at most 15 characters of the editor set."""
    return name.startswith('~T ') and 0 < len(name) - 3 <= 15 and bool(NAME_CHARS.fullmatch(name[3:]))


def parse(line, here, unit='rytm'):
    """A mods step line -> dict(op, ...), or raises ValueError with the reason. `here` is the plan's
    folder, which relative file names are read from; `unit` the unit the plan runs on."""
    w = words(line)
    op = w[0].lower()
    if unit not in MAX_FILE:
        raise ValueError('%s: the %s has no Drive Loader (mods steps run on %s)'
                         % (op, unit, ' and '.join(sorted(MAX_FILE))))
    if op == 'mods-put':
        if len(w) < 3:
            raise ValueError('mods-put "~T NAME" FILE...: a ~T folder and at least one .elemod')
        folder = w[1].strip('/')
        flags = [x for x in w[2:] if x in ('--new', '--pending')]
        if len(flags) > 1 or any(x.startswith('--') and x not in ('--new', '--pending') for x in w[2:]):
            raise ValueError('mods-put "~T NAME" [--new | --pending] FILE...: one of --new or --pending at most')
        if flags and w[2] != flags[0]:
            raise ValueError('mods-put "~T NAME" %s FILE...: %s comes before the files' % (flags[0], flags[0]))
        new, pending = flags == ['--new'], flags == ['--pending']
        if flags:
            w = w[:2] + w[3:]
            if len(w) < 3:
                raise ValueError('mods-put "~T NAME" %s FILE...: at least one .elemod' % flags[0])
        if '/' in folder or not tname_ok(folder):
            raise ValueError('mods-put %r: the folder is one ~T name below /mods (`~T ` and at most 15 '
                             'characters A-Z 0-9 space + - = & / # @ ? %% $ ~)' % w[1])
        files = []
        for f in w[2:]:
            p = os.path.normpath(f if os.path.isabs(f) else os.path.join(here, f))
            if not p.lower().endswith('.elemod'):
                raise ValueError('mods-put %s: only .elemod files go into /mods' % f)
            if not os.path.isfile(p):
                raise ValueError('mods-put %s: no such file' % p)
            if os.path.getsize(p) > MAX_FILE[unit]:
                raise ValueError('mods-put %s: %d bytes, over the %s loader\'s %d-byte %s'
                                 % (f, os.path.getsize(p), unit, MAX_FILE[unit],
                                    'mods area' if unit == 'a4' else 'stage cap'))
            files.append(p)
        names = [os.path.basename(p) for p in files]
        if len(set(names)) != len(names):
            raise ValueError('mods-put: two files named the same: %s' % ', '.join(sorted(
                n for n in set(names) if names.count(n) > 1)))
        return dict(op=op, folder=folder, files=files, new=new, pending=pending)
    if op == 'mods-active':
        if len(w) == 2 and w[1].lower() in ('restore', 'none'):
            return dict(op=op, what=w[1].lower(), paths=[])
        if len(w) < 2:
            raise ValueError('mods-active PATH... | none | restore')
        paths = [p.strip('/') for p in w[1:]]
        if len(paths) > MAX_ACTIVE:
            raise ValueError('mods-active: %d mods, over the loader\'s %d' % (len(paths), MAX_ACTIVE))
        for p in paths:
            if not tname_ok(p.split('/')[0]) or '/' not in p or '..' in p.split('/'):
                raise ValueError('mods-active %s: a test names mods in its own ~T folders (~T NAME/FILE.elemod)'
                                 % p)
        return dict(op=op, what='set', paths=paths)
    if op == 'expect-mods':
        if len(w) < 3 or not w[1].isdigit() or w[2].lower() != 'loaded':
            raise ValueError('expect-mods N loaded [ID...]')
        others = 'others=refused' in w[3:]
        ids = [i for i in w[3:] if i != 'others=refused']
        for i in ids:
            name, eq, k = i.partition('=')
            if not name or (eq and not k.isdigit()):
                raise ValueError('expect-mods N loaded [ID...] [others=refused]: ID or ID=K (K sites applied)')
        return dict(op=op, n=int(w[1]), ids=ids, others_refused=others)
    if op == 'expect-status':
        if len(w) < 2 or not all(t.strip() and t.strip() != 'not=' for t in w[1:]):
            raise ValueError('expect-status TEXT...: at least one non-empty text that a /mods/.status line holds')
        return dict(op=op, texts=w[1:])
    if op == 'mods-remove':
        folder = w[1].strip('/') if len(w) == 2 else ''
        if not folder or '/' in folder or not tname_ok(folder):
            raise ValueError('mods-remove "~T NAME": one ~T folder below /mods that a mods-put made')
        return dict(op=op, folder=folder)
    if op == 'mods-clear-refused':
        folder = w[1].strip('/') if len(w) == 3 else ''
        name = w[2] if len(w) == 3 else ''
        if not folder or '/' in folder or not tname_ok(folder) or not name.lower().endswith('.elemod')                 or '/' in name or name.startswith('.'):
            raise ValueError('mods-clear-refused "~T NAME" FILE: one .elemod file (a bare name) in a ~T folder '
                             'below /mods that a mods-put made')
        return dict(op=op, folder=folder, file=name)
    if op == 'telos':
        return parse_telos(w, here, unit)
    if op == 'mods-backup':
        if len(w) != 1:
            raise ValueError('mods-backup takes no arguments')
        return dict(op=op)
    if op == 'mods-plant-armed':
        if len(w) != 1:
            raise ValueError('mods-plant-armed takes no arguments (it writes /mods/.armed only)')
        return dict(op=op)
    if op == 'owner-mods':
        if len(w) != 2 or w[1].lower() != 'put-back':
            raise ValueError('owner-mods put-back: the one owner-mods step (the go\'s last owner-mods = '
                             'clear-for-run plan of the unit ends with it)')
        return dict(op=op, what='put-back')
    if op == 'expect-mods-file':
        if len(w) < 2:
            raise ValueError('expect-mods-file PATH... | not=PATH...: at least one path below /mods')
        return dict(op=op, paths=[mods_file_arg(x) for x in w[1:]])
    raise ValueError('%s is not a mods step' % w[0])


def mods_file_arg(arg):
    """One expect-mods-file argument -> (absent, [folder names], name, is_folder), or ValueError.
    PATH is below /mods (a leading /mods/ or / is dropped); PATH/ names a folder; not=PATH is absent."""
    absent = arg.startswith('not=')
    p = arg[4:] if absent else arg
    if p.startswith('/mods/'):
        p = p[len('/mods/'):]
    p = p.lstrip('/')
    folder = p.endswith('/')
    parts = p.rstrip('/').split('/') if p.rstrip('/') else []
    if not parts or any(not x or x in ('.', '..') or '\\' in x for x in parts):
        raise ValueError('expect-mods-file %r: a path below /mods (NAME, FOLDER/NAME, FOLDER/; not=PATH for '
                         'absent), no empty, . or .. parts' % arg)
    if len(parts) - (0 if folder else 1) > MAX_DEPTH:
        raise ValueError('expect-mods-file %r: the route reaches %d folders below /mods at most'
                         % (arg, MAX_DEPTH))
    return (absent, parts[:-1], parts[-1], folder)


def is_dot(name):
    """A dot name that only a DL_TEST_ARMED 0.1 route lists (not .build, .status or .store)."""
    return name.startswith('.') and name.lower() not in ROUTE_DOTS


def show_path(entry):
    absent, folders, name, folder = entry
    return ('not=' if absent else '') + '/mods/' + '/'.join(folders + [name]) + ('/' if folder else '')


def expect_files(entries, ls, dots_shown=False):
    """expect-mods-file's verdict -> (ok, lines, dot_listed). `entries` from mods_file_arg; `ls(rel)`
    -> the fresh listing of /mods/rel ('' for /mods) as [(name, is_folder)], or None when it could
    not be read. A folder is listed only when its parent lists it, so a missing folder is never
    asked for. Any listing needed that is missing or holds LIST_TRUST+ rows fails. `dots_shown`: a
    listing earlier in the session showed a dot file (only then can not=.NAME pass). dot_listed:
    this step saw a dot name listed where it asked for one."""
    seen = {}
    lines, ok, dot_listed = [], True, False

    def listing(rel):
        if rel not in seen:
            seen[rel] = ls(rel)
        return seen[rel]

    for e in entries:
        absent, folders, name, folder = e
        what = show_path(e)
        rel, bad, gone = '', None, False
        for f in folders:
            rows = listing(rel)
            if rows is None or len(rows) >= LIST_TRUST:
                bad = rel
                break
            hit = next((n for n, d in rows if d and n.lower() == f.lower()), None)
            if hit is None:
                gone = True
                break
            rel = (rel + '/' if rel else '') + hit
        if bad is None and not gone:
            rows = listing(rel)
            if rows is None or len(rows) >= LIST_TRUST:
                bad = rel
        if bad is not None:
            rows = seen.get(bad)
            lines.append('FAIL: %s: /mods%s %s, so nothing is judged from it' % (
                what, '/' + bad if bad else '',
                'could not be listed' if rows is None else 'lists %d rows, where a listing may be cut (%d)'
                % (len(rows), LIST_TRUST)))
            ok = False
            continue
        hidden = any(is_dot(x) for x in folders + [name])     # a dot name anywhere on the path
        if gone:
            if absent and hidden and not dots_shown:
                lines.append('FAIL: %s: a dot folder on its path is not listed, but a route lists dot names only on a '
                             'DL_TEST_ARMED 0.1 build, and no listing this session has shown one: absence not shown'
                             % what)
                ok = False
            elif absent:
                lines.append('absent, as expected: %s (its folder /mods/%s is not listed)' % (what, '/'.join(folders)))
            else:
                lines.append('FAIL: %s: its folder is not listed (/mods/%s)' % (what, '/'.join(folders)))
                ok = False
            continue
        exact = [(n, d) for n, d in rows if n == name and d == folder]
        alike = [(n, d) for n, d in rows if n.lower() == name.lower()]
        if absent:
            if alike:
                lines.append('FAIL: %s: listed as %s' % (what, ', '.join(n + ('/' if d else '') for n, d in alike)))
                ok = False
            elif hidden and not dots_shown:
                lines.append('FAIL: %s: not listed, but a route lists dot files only on a DL_TEST_ARMED 0.1 build, '
                             'and no listing this session has shown one (mods-plant-armed or expect-mods-file '
                             '%s first): absence not shown' % (what, name))
                ok = False
            else:
                lines.append('absent, as expected: %s (%d rows in /mods%s)' % (what, len(rows), '/' + rel if rel else ''))
        elif exact:
            lines.append('listed: %s' % what)
            dot_listed = dot_listed or is_dot(name)
        else:
            lines.append('FAIL: %s not listed%s' % (what, ' (listed as %s)' % ', '.join(
                n + ('/' if d else '') for n, d in alike) if alike else ''))
            if is_dot(name):
                lines.append('  (only a DL_TEST_ARMED 0.1 route lists dot files other than .build, .status, .store)')
            ok = False
    if ok:
        lines.append('ok expect-mods-file: %d path(s)' % len(entries))
    else:
        for rel in sorted(seen):
            rows = seen[rel]
            lines.append('/mods%s as listed: %s' % ('/' + rel if rel else '', 'unreadable' if rows is None else
                         '%d rows: %s' % (len(rows), ', '.join(n + ('/' if d else '') for n, d in rows[:40]) +
                                          (' ...' if len(rows) > 40 else ''))))
    return ok, lines, dot_listed


def telos_name_ok(name):
    """A TELOS name: the run's own `~T ` .elemod file name, 63 bytes at most (protocol 3's 64-byte field;
    over 31 bytes only on a protocol-3 loader, which plan_rules asks the plan to prove first)."""
    return name.startswith('~T ') and name.endswith('.elemod') and '/' not in name and len(name.encode('latin-1', 'replace')) <= 63


def long_name(name):
    return name is not None and len(name.encode('latin-1', 'replace')) > 31


def tpath_ok(path, transfers=False):
    """A /mods path a protocol-3 mkdir, link or unlink step may write: every part `~T `-led (the run's own
    folders and pointers), 127 bytes at most, no empty or dot part; with `transfers` (unlink) also
    transfers/`~T NAME`, the pointer an upload of the run's makes."""
    parts = path.rstrip('/').split('/')
    if transfers and len(parts) == 2 and parts[0] == 'transfers':
        parts = parts[1:]
    return bool(path) and not path.startswith('/') and len(path.encode('latin-1', 'replace')) <= 127 and \
        all(p.startswith('~T ') and p.strip() == p for p in parts)


TREE_SPEC = re.compile(r'(D) (.+/)$|(P) (.*?)(?: -> (.+))?$|(F) (.+)$')


def tree_spec(v):
    """A telos tree has=/not= value -> (kind, path or None, entry or None): `D path/`, `P path`,
    `P path -> entry`, `P -> entry` (a pointer to it anywhere), `F path`."""
    if v.startswith('P -> ') and v[5:]:
        return 'P', None, v[5:]
    m = TREE_SPEC.match(v)
    if not m:
        raise ValueError('telos tree has=/not=%r: `D path/`, `P path`, `P path -> entry`, `P -> entry` or `F path`' % v)
    if m.group(1):
        return 'D', m.group(2), None
    if m.group(3):
        path = m.group(4) or None
        if path is None and not m.group(5):
            raise ValueError('telos tree has=/not=%r: P needs a path, an entry or both' % v)
        return 'P', path, m.group(5)
    return 'F', m.group(7), None


def tree_has(lines, spec):
    kind, path, entry = spec
    for l in lines:
        if not l.startswith(kind + ' '):
            continue
        body = l[2:]
        p, _t, val = body.partition('\t') if kind != 'D' else (body, '', '')
        if (path is None or p == path) and (entry is None or val == entry):
            return True
    return False


def tree_problems(lines):
    """The loader's own rules for .tree (TELOS.md): 3 folders deep at most, no .lib, no dot part, no
    top-level active. -> [lines that break them]."""
    out = []
    for l in lines:
        body = l[2:].split('\t')[0]
        parts = body.rstrip('/').split('/')
        folders = len(parts) if l.startswith('D ') else len(parts) - 1
        if folders > MAX_DEPTH or any(x.startswith('.') for x in parts) or body == 'active' or '.lib' in parts:
            out.append(l)
    return out


def telos_status(word):
    w = word.upper()
    if w.isdigit() and int(w) < 128:
        return int(w)
    if w in TELOS_STATUS:
        return TELOS_STATUS.index(w)
    raise ValueError('telos expect=%s: a status name (%s) or a number' % (word, ', '.join(TELOS_STATUS)))


def parse_telos(w, here, unit):
    if unit not in ('rytm', 'a4'):
        raise ValueError('telos: drive-loader-ar2 (Rytm) and drive-loader-a4mk2 0.3 (A4) answer TELOS SysEx; '
                         'the %s loader does not' % unit)
    if len(w) < 2 or w[1].lower() not in TELOS_OPS:
        raise ValueError('telos %s: one of %s' % (' '.join(w[1:]), ', '.join(TELOS_OPS)))
    top = w[1].lower()
    opts = {}
    plain = []
    entries, has, nothas = [], [], []
    for x in w[2:]:
        k, eq, v = x.partition('=')
        if eq and k in ('expect', 'code', 'back', 'protocol', 'match'):
            opts[k] = v
        elif eq and k in ('has', 'not') and top in ('tree', 'entries2'):
            if top == 'tree':
                tree_spec(v)
            elif not telos_name_ok(v) and not (v and '/' not in v and len(v.encode('latin-1', 'replace')) <= 63):
                raise ValueError('telos entries2 %s=%r: an entry name, 63 bytes at most' % (k, v))
            (has if k == 'has' else nothas).append(v)
        elif eq and k in ('has', 'not', 'entry'):
            if top != 'list':
                raise ValueError('telos %s: %s= is a list check' % (top, k))
            if k == 'entry':
                parts = v.split(':')
                if len(parts) != 4 or not all(p == '*' or p.isdigit() for p in parts[1:]):
                    raise ValueError('telos list entry=NAME:FLAGS:STATE:CODE (numbers or *), not %r' % v)
                if not telos_name_ok(parts[0]):
                    raise ValueError('telos list entry=%s: a `~T ` .elemod name' % v)
                entries.append(tuple(parts))
            else:
                (has if k == 'has' else nothas).append(v)
        else:
            plain.append(x)
    step = dict(op='telos', telos=top, expect=telos_status(opts.get('expect', 'OK')), on=False, name=None,
                file=None, code=None, back=90, has=has, nothas=nothas, entries=entries, read=None, save=None,
                protocol=None, match=None, path=None, entry=None, saved=None, junk=None)
    if 'protocol' in opts:
        if top != 'info' or not opts['protocol'].isdigit():
            raise ValueError('telos info protocol=N: a number, on info only')
        step['protocol'] = int(opts['protocol'])
    if 'match' in opts:
        if top != 'read':
            raise ValueError('telos match=FILE is a read check (sha256 of what READ gave)')
        v = opts['match']
        if v.startswith('saved:'):
            if not BARE_FILE.fullmatch(v[6:]):
                raise ValueError('telos read match=saved:FILE: FILE is a save name of an earlier read')
            step['match'] = v
        else:
            mp = os.path.normpath(v if os.path.isabs(v) else os.path.join(here, v))
            if not os.path.isfile(mp):
                raise ValueError('telos read match=%s: no such file' % mp)
            step['match'] = mp
    if 'code' in opts:
        if not opts['code'].isdigit() or top not in ('put', 'set'):
            raise ValueError('telos code=N: a number, on put or set (S_NO_FIT\'s refusal code)')
        step['code'] = int(opts['code'])
        if step['expect'] != 12:
            raise ValueError('telos code=N goes with expect=NO_FIT')
    if 'back' in opts:
        if top != 'restart' or not opts['back'].isdigit() or not 10 <= int(opts['back']) <= 300:
            raise ValueError('telos restart back=S: 10..300 seconds')
        step['back'] = int(opts['back'])
    if top in ('put', 'abort'):
        if top == 'put' and plain[1:] == ['on']:
            step['on'], plain = True, plain[:1]
        if len(plain) != 1:
            raise ValueError('telos %s FILE%s' % (top, ' [on]' if top == 'put' else ''))
        p = os.path.normpath(plain[0] if os.path.isabs(plain[0]) else os.path.join(here, plain[0]))
        if not os.path.isfile(p):
            raise ValueError('telos %s %s: no such file' % (top, p))
        if os.path.getsize(p) > MAX_FILE[unit]:
            raise ValueError('telos %s %s: over the stage cap' % (top, p))
        step['file'], step['name'] = p, os.path.basename(p)
    elif top == 'set':
        if len(plain) != 2 or plain[1] not in ('on', 'off'):
            raise ValueError('telos set NAME on|off')
        step['name'], step['on'] = plain[0], plain[1] == 'on'
    elif top == 'delete':
        if len(plain) != 1:
            raise ValueError('telos delete NAME')
        step['name'] = plain[0]
    elif top == 'read':
        if len(plain) == 3 and plain[1].lower() == 'save':
            if not BARE_FILE.fullmatch(plain[2]) or '..' in plain[2]:
                raise ValueError('telos read NAME save FILE: FILE is a bare file name for the evidence folder '
                                 '(letters, digits, . _ + -), not %r' % plain[2])
            step['save'], plain = plain[2], plain[:1]
        if len(plain) != 1:
            raise ValueError('telos read NAME [save FILE]')
        n = plain[0]
        if not n or '/' in n or len(n.encode('latin-1', 'replace')) > 63:
            raise ValueError('telos read %r: one name the loader reads (%s or a listed entry), 63 bytes at '
                             'most (over 31 on protocol 3 only), no /' % (n, ', '.join(READ_NAMES3)))
        step['read'] = n
    elif top in ('tree', 'entries2'):
        if top == 'tree' and len(plain) == 2 and plain[0].lower() == 'save':
            if not BARE_FILE.fullmatch(plain[1]) or '..' in plain[1]:
                raise ValueError('telos tree save FILE: a bare file name for the evidence folder')
            step['save'], plain = plain[1], []
        if plain:
            raise ValueError('telos %s takes has=/not= checks%s, not %s' % (
                top, ' and save FILE' if top == 'tree' else '', ' '.join(plain)))
    elif top in ('mkdir', 'unlink', 'link'):
        want = 2 if top == 'link' else 1
        if len(plain) != want:
            raise ValueError('telos mkdir PATH / unlink PATH / link PATH ENTRY')
        if not tpath_ok(plain[0], top == 'unlink') or top != 'mkdir' and not plain[0].endswith('.elemod'):
            raise ValueError('telos %s %r: a path below /mods each of whose parts is the run\'s own (`~T `), '
                             '127 bytes at most%s' % (top, plain[0], '' if top == 'mkdir' else ', a .elemod pointer'))
        step['path'] = plain[0]
        if top == 'link':
            if not telos_name_ok(plain[1]):
                raise ValueError('telos link PATH %r: the entry is a `~T ` .elemod name, 63 bytes at most' % plain[1])
            step['entry'] = plain[1]
    elif top == 'store-send':
        if len(plain) == 1 and plain[0].startswith('saved:') and BARE_FILE.fullmatch(plain[0][6:]):
            step['saved'] = plain[0][6:]
        elif len(plain) == 2 and plain[0] == 'junk':
            jp = os.path.normpath(plain[1] if os.path.isabs(plain[1]) else os.path.join(here, plain[1]))
            if not os.path.isfile(jp):
                raise ValueError('telos store-send junk %s: no such file' % jp)
            if step['expect'] != TELOS_STATUS.index('BAD'):
                raise ValueError('telos store-send junk FILE: a junk file is sent only expected refused (expect=BAD)')
            step['junk'] = jp
        else:
            raise ValueError('telos store-send saved:FILE (bytes an earlier `telos read .store save FILE` of this '
                             'run read from this unit) or telos store-send junk FILE expect=BAD')
    elif top == 'backup-restore-t':
        if plain or step['expect'] != 0:
            raise ValueError('telos backup-restore-t takes no arguments and passes on its own compare')
    elif plain:
        raise ValueError('telos %s takes no %s' % (top, ' '.join(plain)))
    if step['name'] is not None and not telos_name_ok(step['name']):
        raise ValueError('telos %s %r: TELOS acts on a name wherever it sits below /mods, so only the run\'s '
                         'own `~T ` .elemod names, 31 bytes at most' % (top, step['name']))
    if top == 'abort' and step['expect'] != 0:
        raise ValueError('telos abort passes on its own sequence; no expect=')
    step['p3'] = top in P3_OPS or long_name(step['name']) or long_name(step['read']) or \
        (step['read'] or '') in ('.tree', '.store.new', '.units.new')
    return step


def expect_entries(paths, listed, read):
    """expect-mods-file on a protocol-2 loader (no route, a flat library): each path from
    mods_file_arg against the TELOS ENTRY list `listed` ([names], or None when it could not be read
    or may be cut) and, for READ's own names, `read(name)` -> 'OK', 'NOT_FOUND' or None (no answer).
    -> (ok, lines)"""
    lines = []
    for absent, folders, name, is_folder in paths:
        shown = '/mods/' + '/'.join(folders + [name]) + ('/' if is_folder else '')
        if folders or is_folder:
            return False, lines + ['%s: a protocol-2 loader has no /mods folders over TELOS (a flat library '
                                   'by file name): name the file alone, or use telos list has=/not=' % shown]
        if name not in READ_NAMES and (name.startswith('.') or name.endswith('.new') or
                                       len(name.encode('latin-1', 'replace')) > 31):
            # never in the TELOS list and not READ's: a not= would pass with nothing looked at
            return False, lines + ['%s: neither READ nor the TELOS list can show this name on a protocol-2 loader '
                                   '(a dot file other than %s, a .new file or a name over 31 bytes)'
                                   % (shown, ', '.join(READ_NAMES))]
        if name in READ_NAMES:
            got = read(name)
            if got not in ('OK', 'NOT_FOUND'):
                return False, lines + ['%s: READ gave no answer (%s)' % (shown, got)]
            there = got == 'OK'
            how = 'READ %s' % got
        else:
            if listed is None:
                return False, lines + ['%s: the TELOS list could not be read whole' % shown]
            there = name.lower() in {n.lower() for n in listed} if absent else name in listed
            how = 'TELOS list'
        if there == absent:
            return False, lines + ['%s %s (%s)' % (shown, 'is there' if absent else 'is not there', how)]
        lines.append('ok %s %s (%s)' % (shown, 'not there' if absent else 'there', how))
    return True, lines


def put_files(steps, here, unit='rytm'):
    """-> sorted [(file, None)] of every file a plan's mods-put steps upload (the caller adds
    sha256s): part of what an emulator pass vouches for."""
    out = set()
    for _, lines in steps:
        for l in lines:
            if op_of(l) == 'mods-put':
                out.update(parse(l, here, unit)['files'])
            elif op_of(l) == 'telos':
                f = parse(l, here, unit).get('file')
                if f:
                    out.add(f)
    return sorted(out)


# a boot linker record's state word (drive-loader route.c dl_state_names; '?' for a state past them)
RECORD_STATES = ('-', 'loaded', 'refused', 'dropped', '?')


def _record(l):
    """A boot linker record `ID STATE CODE ARG [DETAIL]` (CODE and ARG decimal) -> its 5 fields, else None."""
    p = l.split(None, 4)
    if len(p) >= 4 and p[1] in RECORD_STATES and p[2].isdigit() and p[3].isdigit():
        return (p[0], p[1], p[2], p[3], p[4] if len(p) > 4 else '')
    return None


def status(text):
    """/mods/.status -> dict(records=[(id, state, code, arg, detail)], boot=str|None,
    skipped=str|None, check=str|None, store=str|None, sites={id: n}, payloads=dict, unknown=[line])."""
    out = dict(records=[], boot=None, skipped=None, check=None, store=None, sites={},
               payloads=dict(summary=None, updates=None, entries=[], pending=[]), unknown=[])
    # `stage:` (top-staging loaders): the live stage, `stage: N bytes at 0xADDR, free tail|floor`;
    # the A4 MKII's loader names itself `drive-loader-a4mk2 route` and gives its sector store's
    # `room: N bytes in one run, M free; directory generation G` in place of a stage
    head = ('drive-loader route', 'drive-loader-a4mk2 route', 'folder ', 'last:', 'io:', 'stage:', 'room:')
    pay = out['payloads']
    for l in text.splitlines():
        l = l.rstrip()
        if not l or l.startswith(head):
            continue
        # a record's shape decides first, so a mod whose id is a metadata word (`payload`, `pending`)
        # still counts as a mod; no metadata line has a state word second and two numbers after it
        r = _record(l)
        if r:
            out['records'].append(r)
            continue
        if l.startswith('check:'):
            out['check'] = l[6:].strip()
        elif l.startswith('boot:'):
            out['boot'] = l[5:].strip()
        elif l.startswith('skipped:'):
            out['skipped'] = l[8:].strip()
        elif l.startswith('store:'):              # +Drive v2 storage: id, fields, parked, kept|written|write failed
            out['store'] = l[6:].strip()
        elif l.startswith('site ') and len(l.split()) == 4:   # +Drive v2: site ID 0xADDR LEN, one per applied site
            sid = l.split()[1]
            out['sites'][sid] = out['sites'].get(sid, 0) + 1
        # drive-loader-ar2 0.12's payload table (payload.c dl_payload_status): `payloads: N kept, M lost`,
        # `updates at boot: A applied, B failed` (only after a boot that swapped a <name>.new in),
        # `payload ID8 LEN PATH` per entry and `pending PATH` per upload waiting for the next boot
        elif l.startswith('payloads:'):
            pay['summary'] = l[9:].strip()
        elif l.startswith('updates at boot:'):
            pay['updates'] = l[16:].strip()
        elif l.startswith('payload '):
            p = l.split(None, 3)
            pay['entries'].append(tuple(p[1:]))
        elif l.startswith('pending '):
            pay['pending'].append(l[8:].strip())
        else:                                     # a later loader's line: kept and shown, never a mod
            out['unknown'].append(l)
    return out


def expect_status(text, texts):
    """expect-status's verdict on /mods/.status text -> (ok, lines): each of `texts` inside one line
    (a plain, case-sensitive substring), and for each `not=TEXT` no line holding TEXT. A failure shows
    the whole .status."""
    have = [l.rstrip() for l in text.splitlines()]
    lines, ok = [], True
    for t in texts:
        if t.startswith('not='):
            hit = next((l for l in have if t[4:] in l), None)
            if hit is None:
                lines.append('not found, as expected: %r' % t[4:])
            else:
                lines.append('FAIL: a /mods/.status line holds %r: %s' % (t[4:], hit))
                ok = False
            continue
        hit = next((l for l in have if t in l), None)
        if hit is None:
            lines.append('FAIL: no /mods/.status line holds %r' % t)
            ok = False
        else:
            lines.append('found %r: %s' % (t, hit))
    if ok:
        lines.append('ok expect-status: %d text(s) found' % len(texts))
    else:
        lines += full_status(text)
    return ok, lines


def full_status(text):
    """-> the whole .status, indented, for a failed step's output."""
    return ['/mods/.status as read:'] + ['  | ' + l.rstrip() for l in text.splitlines()]


def expect(text, n, ids=(), others_refused=False):
    """expect-mods's verdict on /mods/.status text -> (ok, lines). others_refused: a record the boot
    refused, of an ID not in ids, is no failure (a mod the owner keeps on that the running build
    refuses links nothing; decided 2026-12-20)."""
    st = status(text)
    want_sites = {}
    plain = []
    for i in ids:
        name, eq, k = i.partition('=')
        if eq:
            want_sites[name] = int(k)
        plain.append(name)
    ids = plain
    loaded = [r[0] for r in st['records'] if r[1] == 'loaded']
    left = [r for r in st['records'] if r[1] == 'refused' and r[0] not in ids] if others_refused else []
    other = ['%s %s %s %s %s' % r for r in st['records'] if r[1] != 'loaded' and r not in left]
    lines = ['boot: %s' % (st['boot'] or 'none'), '%d records, %d loaded' % (len(st['records']), len(loaded))]
    if st['store']:
        lines.append('store: %s' % st['store'])
    if st['sites']:
        lines.append('sites applied: %s' % ', '.join('%s %d' % kv for kv in sorted(st['sites'].items())))
    pay = st['payloads']
    if pay['summary'] is not None:
        lines.append('payloads: %s' % pay['summary'])
    if pay['updates'] is not None:
        lines.append('updates at boot: %s' % pay['updates'])
    for e in pay['entries']:
        lines.append('payload %s' % ' '.join(e))
    for p in pay['pending']:
        lines.append('pending %s' % p)
    if st['unknown']:
        lines.append('not mod records, not judged: %s' % '; '.join(st['unknown'][:8]))
    ok = True
    if st['store'] and st['store'].endswith('write failed'):
        lines.append('FAIL: /mods/.store write failed')
        ok = False
    stray = sorted(i for i in st['sites'] if i not in loaded)
    if stray:
        lines.append('FAIL: sites applied for a mod not loaded: %s' % ', '.join(stray))
        ok = False
    for i, k in sorted(want_sites.items()):
        if st['sites'].get(i, 0) != k:
            lines.append('FAIL: %s has %d sites applied, expected %d' % (i, st['sites'].get(i, 0), k))
            ok = False
    if st['skipped']:
        lines.append('FAIL: the boot skipped every mod: %s' % st['skipped'])
        ok = False
    if not st['boot']:
        lines.append('FAIL: no boot line: the loader did not run at this boot')
        ok = False
    if left:
        lines.append('refused, not judged (others=refused): %s' % '; '.join('%s %s %s %s %s' % r for r in left[:8]))
    if other:
        lines.append('FAIL: not loaded: %s' % '; '.join(other[:8]))
        ok = False
    if len(loaded) != n:
        lines.append('FAIL: %d loaded, expected %d' % (len(loaded), n))
        ok = False
    missing = [i for i in ids if i not in loaded]
    if missing:
        lines.append('FAIL: not among the loaded: %s' % ', '.join(missing))
        ok = False
    if ok:
        lines.append('ok expect-mods %d loaded%s' % (n, (' (' + ', '.join(ids) + ')') if ids else ''))
    else:
        lines += full_status(text)
    return ok, lines


def plan_rules(steps, stock_flash=False, here='.', unit='rytm'):
    """The plan checker's rules for mods steps -> (errors, flags). steps: [(section, [lines])]."""
    errors, flags = [], []
    seen_active, rebooted, expected = False, False, True
    put, active = {}, set()          # ~T folders put and not removed (-> section); folders the active names
    armed, armed_boot, dots = None, False, False   # section of a plant not booted yet; the boot after
                                                   # one skips mods; a dot file shown listed earlier
    p3_proved, saved = False, set()   # a `telos info protocol=3` seen (expect OK); save names of reads so far
    store_saves = set()               # save names of `telos read .store`
    for name, lines in steps:
        for l in lines:
            w = words(l)
            if not w:
                continue
            op = w[0].lower()
            step = None
            if op in OPS:
                try:
                    step = parse(l, here, unit)
                except ValueError as e:
                    errors.append('[%s] %s' % (name, e))
            if step and step['op'] == 'telos':
                if step.get('p3') and not p3_proved:
                    errors.append('[%s] telos %s needs TELOS protocol 3 (drive-loader-ar2 0.24, -a4mk2 0.11): '
                                  'prove it first with `telos info protocol=3` earlier in the plan' % (name, step['telos']))
                if step['telos'] == 'info' and step.get('protocol') is not None and step['expect'] == 0:
                    p3_proved = step['protocol'] >= OWNER_PROTOCOL
                if step['telos'] == 'store-send' and step.get('saved') and step['saved'] not in store_saves:
                    errors.append('[%s] telos store-send saved:%s: no earlier `telos read .store save %s` in this '
                                  'plan read those bytes from this unit' % (name, step['saved'], step['saved']))
                if step['telos'] == 'store-send':
                    flags.append('[%s] telos store-send: writes the unit\'s .store back (it waits as .store.new for '
                                 'the next boot; release drops one this run left pending)' % name)
                if (step.get('match') or '').startswith('saved:') and step['match'][6:] not in saved:
                    errors.append('[%s] telos read match=%s: no earlier read of this plan saved that file'
                                  % (name, step['match']))
                if step['telos'] in ('read', 'tree') and step.get('save'):
                    saved.add(step['save'])
                    if step['telos'] == 'read' and step['read'] == '.store':
                        store_saves.add(step['save'])
            if op in OPS and stock_flash:
                errors.append('[%s] %s after a stock flash: stock has no /mods route' % (name, op))
            if op == 'mods-active' and len(w) > 1 and w[1].lower() != 'restore':
                seen_active = True
            if step and step['op'] == 'mods-put':
                put.setdefault(step['folder'], name)
            elif step and step['op'] == 'mods-active':
                active = set() if step['what'] in ('restore', 'none') else {p.split('/')[0] for p in step['paths']}
            elif step and step['op'] == 'mods-remove':
                if step['folder'] in active:
                    errors.append('[%s] mods-remove %s while /mods/active names it: mods-active restore (or none) '
                                  'first, so the next boot does not look for a removed mod' % (name, step['folder']))
                put.pop(step['folder'], None)
            if step and step['op'] == 'telos':
                if step['telos'] in ('set', 'put', 'format'):
                    seen_active = True              # TELOS writes /mods/active itself (SET, END on, FORMAT)
                if step['telos'] == 'format' and step['expect'] == 0:
                    flags.append('[%s] telos format expect=OK: REMOVES EVERYTHING under /mods on the unit, the '
                                 'owner\'s files, /mods/active and .store too' % name)
            if step and step['op'] == 'mods-plant-armed':
                armed, dots = name, True
            elif step and step['op'] == 'expect-mods-file':
                for e in step['paths']:
                    if e[0] and any(is_dot(x) for x in e[1] + [e[2]]) and not dots:
                        errors.append('[%s] expect-mods-file %s: only a DL_TEST_ARMED 0.1 route lists dot files, so '
                                      'their absence shows only after this plan has seen one listed (a '
                                      'mods-plant-armed, or expect-mods-file %s, before it)' % (name, show_path(e), e[2]))
                    elif not e[0] and is_dot(e[2]):
                        dots = True
            restart = bool(step and step['op'] == 'telos' and step['telos'] == 'restart')
            if op == 'power-cycle' or restart:
                armed_boot, armed = armed is not None, None
            if (op == 'power-cycle' or restart) and seen_active:
                rebooted, expected = True, False
            elif op == 'expect-mods' or (op == 'expect-status' and armed_boot):
                expected = True             # after a planted .armed the boot skips mods: .status says so
            elif op in ('tap', 'hold', 'release', 'keys', 'turn', 'pad', 'padplay') and rebooted and not expected:
                errors.append('[%s] %s after a power cycle that loads a new /mods/active, with no expect-mods '
                              'before it: a mod the boot skipped would go unseen' % (name, op))
                expected = True
    if seen_active and not rebooted:
        flags.append('mods-active with no power-cycle after it in this plan: the new active loads at the next '
                     'boot (the base flashed over itself in its own plan), and the plan after that boot starts '
                     'with expect-mods')
    if armed is not None:
        flags.append('mods-plant-armed [%s] with no power-cycle after it in this plan: /mods/.armed stays until '
                     'a boot with mods, which then skips them once (a stock flash leaves it for the base\'s next '
                     'boot)' % armed)
    for folder, name in sorted(put.items()):
        flags.append('mods-put %s [%s] with no mods-remove after it in this plan: a later plan removes it '
                     '(mods-remove "%s") before the stock flash, or stock boots with the .elemod on /mods'
                     % (folder, name, folder))
    return errors, flags


P3_GO = {
    'info': 'TELOS INFO, read only: the protocol must be the one named, and from 3 the entry count at +26 at least '
            'the u16 at +2',
    'tree': 'READ .tree whole, read only (64-byte name field): 3 folders deep at most, no .lib, dot file or active; '
            'the has/not lines',
    'entries2': 'ENTRY2 for every index to INFO\'s count, and ENTRY\'s list, read only: the short names in ENTRY\'s '
                'order, names of 32 to 63 bytes only past ENTRY\'s count',
    'mkdir': 'MKDIR of a `~T ` folder (protocol 3); it STAYS after release, empty: TELOS has no RMDIR',
    'link': 'LINK of a `~T ` pointer to a `~T ` entry (protocol 3); it goes with the entry at release',
    'unlink': 'UNLINK of a `~T ` pointer (protocol 3), never an entry',
    'store-send': 'SENDS .store BACK (BEGIN .store, protocol 3): only bytes an earlier read of this run took from this '
                  'unit, or a junk file expected BAD; it waits as .store.new for the next boot, and release drops one '
                  'no restart put in place',
    'backup-restore-t': 'telos_unit\'s backup and restore on the `~T ` part only: the `~T ` entries read, switched off '
                        '(a restart if any ran), deleted, uploaded again, `~T ` folders and pointers rebuilt, on in '
                        'their order, then the `~T ` .tree lines, order and bytes compared',
}


def go_note(line):
    """The go request's words for a protocol-3 telos step or a long `~T ` name ('' for others)."""
    w = words(line)
    if not w or w[0].lower() != 'telos' or len(w) < 2:
        return ''
    top = w[1].lower()
    note = P3_GO.get(top, '') if top != 'info' or any(x.startswith('protocol=') for x in w) else ''
    if top in ('put', 'set', 'delete', 'read') and any(long_name(x if top != 'put' else os.path.basename(x))
                                                       for x in w[2:3]):
        note = (note + '; ' if note else '') + 'a `~T ` name of 32 to 63 bytes (protocol 3\'s 64-byte field)'
    return ' -- ' + note if note else ''
