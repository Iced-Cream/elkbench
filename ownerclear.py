"""owner-mods = clear-for-run: a hardware plan runs from an empty owner store (decided 2026-12-19).

Before the plan's first step elkbench backs up every mod of the owner's (every entry not named `~T `),
/mods/active, .store, .units and .tree into the run folder's owner-backup/, with a manifest written
and fsynced before the first write; switches the owner's mods off, restarts the unit, deletes each and
lists the store to show none left. The plan then runs as any other: its steps name `~T ` files only.
Go scope (decided 2026-12-20): the clear is once per go and unit, before the go's first plan that
carries the setting; the store stays cleared across the go's later such plans and the hand steps
between them, and the `~T ` items stay as the plans leave them. The `owner-mods put-back` step that
ends the go's last such plan (or release, after a failed or stopped run, or a crash's record) puts
it back, after the run's `~T ` /mods/active is written back (so active order and the read back see
the owner's lines only). The store goes back from the manifest
alone, in elekloader telos_unit.restore()'s order (e69a730, drive-loader-ar2 0.24 / -a4mk2 0.11):
each mod uploaded again, the folders made, each pointer linked, the transfers/ pointers those uploads
made unlinked, every mod off and the owner's on in /mods/active's order, .store and .units sent as
<name>.new; then a restart, which puts them in place, and a read back compared with the backup:
each file (size, CRC-32, sha256), .tree, /mods/active's lines in order, .store's present and parked
fields per mod id, and .units byte for byte. Any difference fails it. Some differences are expected and
named, not failed: an empty transfers/ folder the uploads made, and the run's own folders (a D line
whose every part is `~T `-led: the run's plans made them, and TELOS has no RMDIR); where the backup had
no .store, the run's mods' parked fields in the one its boots wrote; where it had no .units, the one the
boots wrote with that .store, when nothing in it is live (freed CCs, knob runs and pool ids only).

TELOS protocol 3 (INFO protocol 3) is needed: LINK, UNLINK, MKDIR, ENTRY2, 64-byte names, READ .tree
and .store/.units sent back. Every call goes through modsgate (`telos ... --owner --manifest M` for the
owner's names: its companion patch), so this module speaks modsgate's command line, through `call`:
call(*args) -> (exit, stdout). Nothing here holds state between calls: the manifest is the record.
"""
import hashlib
import json
import os
import re
import struct
import time
import zlib

SETTING = 'owner-mods'
VALUE = 'clear-for-run'
OWNER_PROTOCOL = 3
PENDING = ('.store.new', '.units.new')
EXPECTED_TRANSFERS = 'D transfers/'
MANIFEST = 'manifest.json'
BACKUP = 'owner-backup'


class Fail(Exception):
    """A step that did not go as it must: the reason."""


def setting(value):
    """A plan's `owner-mods` setting -> True for clear-for-run, False when it is not set; ValueError else."""
    if value is None or not str(value).strip():
        return False
    if str(value).strip().lower() != VALUE:
        raise ValueError('owner-mods = %s: the one value is %s (back up the owner\'s mods, clear them for the '
                         'run, put them back at release)' % (value, VALUE))
    return True


def is_test(name):
    return name.startswith('~T ')


def t_only_dir(line):
    """A .tree folder line (`D a/b/`) whose every path part is `~T `-led: one the run made, which stays
    (protocol 3 has no RMDIR). A folder with any other part is not the run's."""
    if not line.startswith('D '):
        return False
    parts = line[2:].rstrip('/').split('/')
    return bool(parts) and all(is_test(p) for p in parts)


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha256_file(path):
    with open(path, 'rb') as fh:
        return sha256_bytes(fh.read())


def active_lines(raw):
    """/mods/active's bytes -> its mod lines in order (comments and blanks left out)."""
    out = []
    for l in (raw or b'').decode('latin-1').splitlines():
        l = l.strip()
        if l and not l.startswith('#'):
            out.append(l)
    return out


def active_names(raw):
    """-> the entry names /mods/active switches on, in its order: a line is `PATH CRC` (`.lib/NAME 1a2b3c4d`),
    and a name may hold spaces (every `~T ` name does), so the CRC is taken off the end, not the first word
    kept (telos_unit.backup's `split()[0]` cuts such a name at its space)."""
    out = []
    for l in active_lines(raw):
        m = re.match(r'^(.*\S)\s+([0-9A-Fa-f]{8})$', l)
        out.append((m.group(1) if m else l).rsplit('/', 1)[-1])
    return out


def tree_lines(raw):
    """READ .tree's bytes -> its lines (`D path/`, `P path<TAB>entry`, `F path<TAB>size`)."""
    return [l for l in (raw or b'').decode('latin-1').splitlines() if l.strip()]


def owner_tree(lines):
    """.tree's lines without the pointers to `~T ` entries (the run's own, never backed up)."""
    return [l for l in lines if not (l.startswith('P ') and '\t' in l and is_test(l.rsplit('\t', 1)[1]))]


def header_crc_ok(raw):
    """.store's and .units' header CRC (drive_store: CRC-32 of the file with +0x0c zero, at +0x0c)."""
    if raw is None or len(raw) < 0x10 or raw[:4] != b'DLST':
        return False
    size, crc = struct.unpack_from('>II', raw, 8)
    return size == len(raw) and zlib.crc32(raw[:0x0c] + bytes(4) + raw[0x10:]) & 0xFFFFFFFF == crc


# .store's formats (elekloader drive_store.py): which add the extension scopes and which the cold ones
EXT_FORMATS, COLD_FORMATS, FORMATS = (5, 6, 7, 8), (6, 8), (1, 2, 3, 4, 5, 6, 7, 8)
FLAG_POOLS, FLAG_MACHINES = 1, 2   # the header's flags: id pools (bit 0), the Rytm's machine slots (bit 1, drive-loader-ar2's machine_knobs)


def store_fields(raw):
    """.store's present and parked fields by mod id -> {mod: {'present': [...], 'parked': [...]}}, each
    field (scope number, symbol, offset, bits); {} for no file. Only the header, the scope records, the
    IDs, the fields and the parked fields are read (drive_store.decode's start). Raises ValueError for a
    file of a format or flag not known here, or a wrong CRC: a difference, never a skip."""
    if raw is None:
        return {}
    if not header_crc_ok(raw):
        raise ValueError('not a .store this reads (magic, size or CRC)')
    _m, fmt, flags = struct.unpack_from('>4sHH', raw, 0)
    if fmt not in FORMATS or flags & ~(FLAG_POOLS | FLAG_MACHINES):
        raise ValueError('.store format %d flags %d: not known here' % (fmt, flags))
    nids = raw[0x19]
    nf, npk = struct.unpack_from('>HH', raw, 0x1a)
    scopes = 6 + (6 if fmt in EXT_FORMATS else 0) + (2 if fmt in COLD_FORMATS else 0)
    at = 0x28 + 8 * scopes + 4 * nids
    out = {}
    for kind, n in (('present', nf), ('parked', npk)):
        for _i in range(n):
            if fmt in EXT_FORMATS:
                sn, bits, _k, _kn, off, _init, _more, lm, ls, _z = struct.unpack_from('>BBBBIIIBBH', raw, at)
                at += 20
            else:
                sn, bits, off, _init, lm, ls, _z = struct.unpack_from('>BBHIBBH', raw, at)
                at += 12
            mod, sym = raw[at:at + lm].decode('utf-8'), raw[at + lm:at + lm + ls].decode('utf-8')
            if len(mod.encode()) != lm or len(sym.encode()) != ls:
                raise ValueError('.store cut short in its fields')
            at += -(-(lm + ls) // 4) * 4
            out.setdefault(mod, {'present': [], 'parked': []})[kind].append((sn, sym, off, bits))
    for v in out.values():
        v['present'].sort()
        v['parked'].sort()
    return out


UNIT_KNOB_FORMATS = (3, 4, 5, 6, 7, 8)       # drive_store: the formats with knob runs after the CCs
UNIT_KINDS = {'fields': 'field(s)', 'codes': 'lock code(s)', 'ccs': 'CC(s)', 'knobs': 'knob run(s)',
              'pool_ids': 'pool id(s)', 'freed_ccs': 'freed CC(s)', 'freed_knobs': 'freed knob run(s)',
              'freed_pool_ids': 'freed pool id(s)', 'machines': 'machine slot(s)',
              'freed_machines': 'freed machine slot(s)'}


def units_entries(raw):
    """.units' records by kind -> {'fields': [mod...], 'codes': [mod...], 'ccs': [(mod, sym, cc)],
    'freed_ccs': [...], 'knobs': [(mod, first, count)], 'freed_knobs': [...], 'pool_ids': [(mod, pool, id)],
    'freed_pool_ids': [...], 'machines': [(mod, slot, knobs)], 'freed_machines': [...]} (drive_store.decode's walk; split_units leaves fields and codes empty). Raises
    ValueError for a file of a format or flag not known here, a wrong CRC or a record cut short."""
    if not header_crc_ok(raw):
        raise ValueError('not a .units this reads (magic, size or CRC)')
    _m, fmt, flags = struct.unpack_from('>4sHH', raw, 0)
    if fmt not in FORMATS or flags & ~(FLAG_POOLS | FLAG_MACHINES):
        raise ValueError('.units format %d flags %d: not known here' % (fmt, flags))
    try:
        nids = raw[0x19]
        nf, npk, ncd, nfc, ncc, nfcc = struct.unpack_from('>6H', raw, 0x1a)
        scopes = 6 + (6 if fmt in EXT_FORMATS else 0) + (2 if fmt in COLD_FORMATS else 0)
        at = 0x28 + 8 * scopes + 4 * nids
        out = {k: [] for k in ('fields', 'codes', 'ccs', 'freed_ccs', 'knobs', 'freed_knobs', 'pool_ids',
                               'freed_pool_ids', 'machines', 'freed_machines')}

        def names(at, la, lb):
            a, b = raw[at:at + la], raw[at + la:at + la + lb]
            if len(a) != la or len(b) != lb:
                raise ValueError
            return a.decode('utf-8'), b.decode('utf-8'), at + -(-(la + lb) // 4) * 4
        for _i in range(nf + npk):
            if fmt in EXT_FORMATS:
                lm, ls = struct.unpack_from('>BB', raw, at + 16)
                mod, _s, at = names(at + 20, lm, ls)
            else:
                lm, ls = struct.unpack_from('>BB', raw, at + 8)
                mod, _s, at = names(at + 12, lm, ls)
            out['fields'].append(mod)
        for k, n in (('codes', ncd + nfc), ('ccs', ncc), ('freed_ccs', nfcc)):
            for _i in range(n):
                c, lm, ls, _kn = struct.unpack_from('>BBBB', raw, at)
                mod, sym, at = names(at + 4, lm, ls)
                out[k].append(mod if k == 'codes' else (mod, sym, c))
        if fmt in UNIT_KNOB_FORMATS:
            nk, nfk, _nxt = struct.unpack_from('>HHI', raw, at)
            at += 8
            for k, n in (('knobs', nk), ('freed_knobs', nfk)):
                for _i in range(n):
                    first, count, lm, _z = struct.unpack_from('>IHBB', raw, at)
                    mod, _e, at = names(at + 8, lm, 0)
                    out[k].append((mod, first, count))
        if flags & 1:
            nh, nfr = struct.unpack_from('>HH', raw, at)
            at += 4
            for k, n in (('pool_ids', nh), ('freed_pool_ids', nfr)):
                for _i in range(n):
                    v, _idx, lp, lm, _z = struct.unpack_from('>HHBBH', raw, at)
                    pool, mod, at = names(at + 8, lp, lm)
                    out[k].append((mod, pool, v))
        if flags & FLAG_MACHINES:
            nh, nfr = struct.unpack_from('>HH', raw, at)
            at += 4
            for k, n in (('machines', nh), ('freed_machines', nfr)):
                for _i in range(n):
                    slot, _idx, kn, lm = struct.unpack_from('>BBBB', raw, at)
                    mod, _e, at = names(at + 4, lm, 0)
                    out[k].append((mod, slot, kn))
    except (struct.error, ValueError, UnicodeDecodeError):
        raise ValueError('.units cut short in its records')
    if at != len(raw):
        raise ValueError('.units: %d byte(s) past its records' % (len(raw) - at))
    return out


def units_written_by_boot(raw):
    """A .units there after the restart where the backup had none: the loader's boot writes it with each
    .store it writes (boot.c write_store: ds_units_split, each file when its bytes changed), so the run's
    own boots leave one. Taken as theirs, as .store's parked fields are, only when it holds nothing live:
    no field, code, CC, knob run or pool id; the freed ones are the run's mods', freed when deleted.
    -> (expected text, None) or (None, the difference)."""
    try:
        u = units_entries(raw)
    except ValueError as e:
        return None, '.units there, and there was none: %s' % e
    live = [k for k in ('fields', 'codes', 'ccs', 'knobs', 'pool_ids', 'machines') if u[k]]
    if live:
        mods = sorted({(x if isinstance(x, str) else x[0]) for k in live for x in u[k]})
        return None, '.units there, and there was none: it holds %s (of %s), which the run\'s boots do not ' \
                     'leave' % (', '.join('%d %s' % (len(u[k]), UNIT_KINDS[k]) for k in live), ', '.join(mods))
    freed_kinds = ('freed_ccs', 'freed_knobs', 'freed_pool_ids', 'freed_machines')
    freed = ['%d %s' % (len(u[k]), UNIT_KINDS[k]) for k in freed_kinds if u[k]]
    mods = sorted({x[0] for k in freed_kinds for x in u[k]})
    return ('.units: %d bytes the run\'s boots wrote (the backup had none), nothing live in it%s' % (
        len(raw), '; %s of mod %s (the run\'s, freed when deleted)' % (', '.join(freed), ', '.join(mods))
        if freed else '')), None


class Telos:
    """TELOS through modsgate: call(*args) -> (exit, stdout). Every answer is checked; a failure is a Fail."""

    def __init__(self, call, manifest=None, log=None):
        self.call = call
        self.manifest = manifest           # owner-backup/manifest.json, for --owner calls
        self.log = log if log is not None else []

    def _res(self, op, args, out, rc):
        lines = [l.strip() for l in (out or '').splitlines() if l.strip()]
        res = next((l for l in reversed(lines) if l.startswith('TELOS %s ' % op.upper())), None)
        if rc == 3:
            raise Fail('telos %s %s: the write policy refused (%s)' % (op, ' '.join(args), ' / '.join(lines[-2:])))
        if rc or res is None or len(res.split()) < 3:
            raise Fail('telos %s %s: no answer (modsgate exit %d: %s)' % (op, ' '.join(args), rc, ' / '.join(lines[-2:])))
        return res.split()[2], res, lines

    def ask(self, op, *args, owner=False, want=('OK',)):
        extra = ('--owner', '--manifest', self.manifest) if owner else ()
        if owner and not self.manifest:
            raise Fail('telos %s --owner with no manifest' % op)
        rc, out = self.call('telos', op, *(args + extra))
        st, res, lines = self._res(op, args, out, rc)
        if want and st not in want:
            raise Fail('telos %s %s answered %s' % (op, ' '.join(args), res))
        return st, lines

    def info(self):
        st, lines = self.ask('info', want=None)
        if st != 'OK':
            raise Fail('TELOS INFO answered %s' % st)
        m = next((l for l in reversed(lines) if l.startswith('TELOS INFO ')), '')
        kv = dict(re.findall(r'(\w+)=(\S*)', m))
        try:
            inf = {k: int(v) for k, v in kv.items() if k != 'version'}
        except ValueError:
            raise Fail('TELOS INFO not read: %s' % m)
        inf['version'] = kv.get('version', '')
        return inf

    def entries(self):
        st, lines = self.ask('list', want=None)
        out = []
        for l in lines:
            m = re.match(r'ENTRY (\d+) flags=(\d+) state=(\d+) code=(\d+) size=(\d+) crc=([0-9a-f]+) name=(.*)\|title=', l)
            if m:
                out.append(dict(index=int(m.group(1)), flags=int(m.group(2)), on=bool(int(m.group(2)) & 1),
                                state=int(m.group(3)), code=int(m.group(4)), size=int(m.group(5)),
                                crc=int(m.group(6), 16), name=m.group(7)))
        if st != 'OK':
            raise Fail('the TELOS list was not read whole (%s, %d entries)' % (st, len(out)))
        return out

    def read(self, name, path):
        """READ into path -> True, or False for NOT_FOUND."""
        st, _l = self.ask('read', name, '--out', path, want=('OK', 'NOT_FOUND'))
        return st == 'OK'

    def read_bytes(self, name, path):
        if not self.read(name, path):
            return None
        with open(path, 'rb') as fh:
            return fh.read()

    def restart(self, back, folder, wait=60):
        """RESTART, then READ .status until it answers (the loader is up again)."""
        self.ask('restart')
        end = time.monotonic() + wait
        time.sleep(back)
        while True:
            try:
                if self.read('.status', os.path.join(folder, 'owner-status-after-restart.txt')):
                    return
            except Fail:
                pass
            if time.monotonic() > end:
                raise Fail('the loader did not answer READ .status within %d s of the restart' % wait)
            time.sleep(3)


def manifest_path(folder):
    return os.path.join(folder, BACKUP, MANIFEST)


def _write(folder, rel, data):
    p = os.path.join(folder, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'wb') as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return rel


def preflight(tel):
    """Before anything is written: protocol 3 and no pending .store.new or .units.new. -> INFO."""
    inf = tel.info()
    if inf.get('protocol', 0) < OWNER_PROTOCOL:
        raise Fail('the loader answers TELOS protocol %d; owner-mods = clear-for-run needs protocol 3 '
                   '(drive-loader-ar2 0.24, drive-loader-a4mk2 0.11): nothing written' % inf.get('protocol', 0))
    return inf


def pending_new(tel, scratch):
    """-> the pending <name>.new the loader holds (READ .store.new, .units.new)."""
    return [n for n in PENDING if tel.read(n, os.path.join(scratch, 'pending-check.bin'))]


def backup(tel, run_folder, unit, log=None):
    """Back up the owner's store into run_folder/owner-backup/ -> the manifest path. Refuses (Fail) on
    protocol < 3, a pending .new, an entry whose read does not match the list (size; CRC where listed),
    a .store or .units the loader would refuse back (header CRC), or a list whose count is not INFO's;
    the manifest is written (fsync) only once all is read, and nothing is written to the unit."""
    folder = os.path.join(run_folder, BACKUP)
    if os.path.exists(manifest_path(run_folder)):
        raise Fail('%s holds a manifest already: a backup is never written over' % folder)
    os.makedirs(folder, exist_ok=True)
    inf = preflight(tel)
    pend = pending_new(tel, folder)
    if pend:
        raise Fail('the loader holds %s, sent and not yet put in place by a boot (someone else\'s, not this '
                   'run\'s): nothing written; restart the unit or drop it first' % ', '.join(pend))
    ents = tel.entries()
    count = inf.get('count', inf.get('entries'))
    if count is not None and count != len(ents):
        raise Fail('INFO says %d entries and the list gave %d: not read whole' % (count, len(ents)))
    files, entries = {}, []
    os.makedirs(os.path.join(folder, 'entries'), exist_ok=True)
    for i, e in enumerate(x for x in ents if not is_test(x['name'])):
        rel = 'entries/%03d.bin' % i
        data = tel.read_bytes(e['name'], os.path.join(folder, rel + '.part'))
        os.remove(os.path.join(folder, rel + '.part')) if os.path.exists(os.path.join(folder, rel + '.part')) else None
        if data is None:
            raise Fail('backup: %s is listed and READ says NOT_FOUND' % e['name'])
        if len(data) != e['size']:
            raise Fail('backup: %s read %d bytes, the list says %d' % (e['name'], len(data), e['size']))
        crc = zlib.crc32(data) & 0xFFFFFFFF
        if e['crc'] and crc != e['crc']:
            raise Fail('backup: %s reads CRC-32 %08x, the list says %08x' % (e['name'], crc, e['crc']))
        _write(folder, rel, data)
        files[rel] = sha256_bytes(data)
        entries.append(dict(name=e['name'], on=e['on'], flags=e['flags'], state=e['state'], code=e['code'],
                            size=e['size'], crc=crc, listed_crc=e['crc'], file=rel, sha256=files[rel]))
    tests = [e['name'] for e in ents if is_test(e['name'])]
    refused = ['%s (state %d, code %d)' % (e['name'], e['state'], e['code']) for e in entries
               if e['on'] and (e['state'] != LOADED or e['code'])]
    if refused:
        # on in /mods/active but refused by the running build: TELOS SET off answers NO_FIT for it, and the
        # put-back's SET on can never fit it on this build, so the store could not come back as it was
        raise Fail('backup: %s %s on but not loaded by the running build, so it could not be switched off '
                   'or put back on here: nothing written; run without owner-mods = clear-for-run (a refused '
                   'mod links nothing, so expect-mods does not count it)' % (
                       ', '.join(refused), 'is' if len(refused) == 1 else 'are'))

    def keep(name, rel, check_header=False):
        raw = tel.read_bytes(name, os.path.join(folder, rel + '.part'))
        if os.path.exists(os.path.join(folder, rel + '.part')):
            os.remove(os.path.join(folder, rel + '.part'))
        if raw is None:
            return None, None
        if check_header and not header_crc_ok(raw):
            raise Fail('backup: %s fails its header CRC, so the loader would refuse it back: nothing written' % name)
        _write(folder, rel, raw)
        files[rel] = sha256_bytes(raw)
        return dict(file=rel, sha256=files[rel], size=len(raw), crc=zlib.crc32(raw) & 0xFFFFFFFF), raw

    active, active_raw = keep('active', 'active.bin')
    store, store_raw = keep('.store', 'store.bin', True)
    units, units_raw = keep('.units', 'units.bin', True)
    tree, tree_raw = keep('.tree', 'tree.txt')
    if tree is None:
        raise Fail('backup: READ .tree answered NOT_FOUND on a protocol-3 loader')
    try:
        fields = store_fields(store_raw)
    except ValueError as e:
        raise Fail('backup: .store: %s' % e)
    names = {e['name'] for e in entries}
    on_order = active_names(active_raw)
    missing = [n for n in on_order if n not in names and not is_test(n)]
    if missing:
        raise Fail('backup: /mods/active names %s, which the list does not hold' % ', '.join(missing))
    lines = owner_tree(tree_lines(tree_raw))
    bad = [l for l in lines if l.startswith('P ') and l.rsplit('\t', 1)[-1] not in names]
    if bad:
        raise Fail('backup: .tree points at entries the list does not hold: %s' % '; '.join(bad))
    pointed = {l.rsplit('\t', 1)[-1] for l in lines if l.startswith('P ')}
    orphans = sorted(n for n in names if n not in pointed and n not in on_order)
    if orphans:
        # restore unlinks the transfers/ pointer its upload makes, and the next boot drops an entry no
        # pointer and no line of active names (LIBRARY.md): it would not come back as it was
        raise Fail('backup: %s %s no pointer and %s not in /mods/active, so the next boot drops it anyway: restart '
                   'the unit (it drops it) and run again; nothing written' % (
                       ', '.join(orphans), 'has' if len(orphans) == 1 else 'have', 'is' if len(orphans) == 1 else 'are'))
    m = dict(format=1, unit=unit, made=time.strftime('%Y-%m-%d %H:%M:%S'), protocol=inf['protocol'],
             version=inf.get('version'), info=inf, entries=entries, tests_at_backup=tests,
             active=dict(active, lines=active_lines(active_raw), on=[n for n in on_order if not is_test(n)])
             if active else None,
             store=dict(store, fields={k: v for k, v in sorted(fields.items())}) if store else None,
             units=units, tree=dict(tree, lines=lines), files=files)
    p = manifest_path(run_folder)
    with open(p + '.part', 'w', encoding='utf-8') as fh:
        json.dump(m, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(p + '.part', p)
    return p


LOADED = 1          # an ENTRY's state for a mod the running build linked (flags:state:code 1:1:0)


def load(manifest):
    """The manifest, each file checked against its sha256 -> (folder, manifest); Fail when any differs."""
    folder = os.path.dirname(os.path.abspath(manifest))
    with open(manifest, encoding='utf-8') as fh:
        m = json.load(fh)
    if m.get('format') != 1:
        raise Fail('%s: not an owner-backup manifest (format 1)' % manifest)
    for rel, d in sorted(m['files'].items()):
        p = os.path.join(folder, rel)
        if not os.path.isfile(p) or sha256_file(p) != d:
            raise Fail('owner backup %s: %s is missing or not the one backed up (sha256)' % (folder, rel))
    return folder, m


def switch_off(tel, names, path, owner=lambda n: not is_test(n)):
    """SET off each of names, from the last line of /mods/active back (READ into path): SET checks the
    set that is left after each, so a mod another one requires (smpl-machines under temposlice) goes
    after the mods that need it. A name on and not in active goes last. A SET that answers anything
    but OK (NO_FIT: a mod still on requires it) is a Fail naming the mod, what was switched off before
    it and what is still on. -> the names switched off, in the order sent."""
    order = active_names(tel.read_bytes('active', path) or b'')
    rank = {n: i for i, n in enumerate(order)}
    todo = sorted(names, key=lambda n: rank.get(n, -1), reverse=True)
    done = []
    for i, n in enumerate(todo):
        try:
            tel.ask('set', n, 'off', owner=owner(n))
        except Fail as e:
            raise Fail('%s (SET off from the last line of /mods/active back: %s; still on: %s)' % (
                e, 'switched off before it: ' + ', '.join(done) if done else 'nothing switched off before it',
                ', '.join(todo[i:])))
        done.append(n)
    return done


def clear(tel, manifest, back=5, wait=90):
    """The owner's mods off (SET), a restart, each DELETEd, then the list shows none. -> lines."""
    folder, m = load(manifest)
    tel.manifest = manifest
    said = []
    on = [e['name'] for e in tel.entries() if e['on'] and not is_test(e['name'])]
    for n in switch_off(tel, on, os.path.join(folder, 'active-before-clear.bin'), owner=lambda n: True):
        said.append('set off %s' % n)
    tel.restart(back, folder, wait)
    said.append('restarted (the owner\'s mods off)')
    backed = {e['name'] for e in m['entries']}
    for e in tel.entries():
        if is_test(e['name']):
            continue
        if e['name'] not in backed:
            raise Fail('%s is listed and was not backed up: not deleted' % e['name'])
        tel.ask('delete', e['name'], owner=True)
    left = [e['name'] for e in tel.entries() if not is_test(e['name'])]
    if left:
        raise Fail('after the deletes the list still holds %s' % ', '.join(left))
    said.append('deleted %d owner mod(s); the TELOS list holds no owner entry' % len(m['entries']))
    return said


def restore(tel, manifest, back=5, wait=90):
    """Put the owner's store back from the manifest alone (telos_unit.restore's order), restart, read
    back. -> (lines, differences, expected): ok when differences is []."""
    folder, m = load(manifest)
    tel.manifest = manifest
    said = []
    scratch = os.path.join(folder, 'after')
    os.makedirs(scratch, exist_ok=True)
    if untouched(tel, m):
        # a clear that failed before its first write (a SET off refused): the store is as backed up, so
        # nothing is put back; verify reads it all back as for a restore
        diffs, expected = verify(tel, folder, m, scratch)
        if not diffs:
            return ['the owner store reads as backed up (the clear wrote nothing): nothing put back'], [], expected
    for e in m['entries']:
        tel.ask('put', os.path.join(folder, e['file']), '--as', e['name'], owner=True)
    said.append('uploaded %d mod(s) from %s' % (len(m['entries']), folder))
    lines = m['tree']['lines']
    for l in lines:
        if l.startswith('D '):
            tel.ask('mkdir', l[2:].rstrip('/'), owner=True)
    want = sorted(tuple(l[2:].rsplit('\t', 1)) for l in lines if l.startswith('P '))
    for path, entry in want:
        tel.ask('link', path, entry, owner=True)
    # a transfers/ pointer to an owner entry the backup's .tree does not have is an upload's (this restore's,
    # or an earlier try's): unlinked; one to a `~T ` entry is the run's own, and goes with it at release
    paths = {p for p, _e in want}
    for l in tree_lines(tel.read_bytes('.tree', os.path.join(scratch, 'tree-linked.txt'))):
        if l.startswith('P '):
            p, entry = l[2:].rsplit('\t', 1)
            if p.startswith('transfers/') and p not in paths and not is_test(entry):
                tel.ask('unlink', p, owner=True)
    said.append('%d folder(s) made, %d pointer(s) linked' % (sum(l.startswith('D ') for l in lines), len(want)))
    switch_off(tel, [e['name'] for e in tel.entries() if e['on']], os.path.join(scratch, 'active-before-off.bin'))
    on = (m.get('active') or {}).get('on') or []
    for n in on:
        tel.ask('set', n, 'on', owner=True)
    said.append('on in /mods/active\'s order: %s' % (', '.join(on) or 'none'))
    for key, name in (('store', '.store'), ('units', '.units')):
        if m.get(key):
            tel.ask('put', os.path.join(folder, m[key]['file']), '--as', name, owner=True)
            said.append('%s sent back (waits as %s.new for the boot)' % (name, name))
    tel.restart(back, folder, wait)
    said.append('restarted')
    diffs, expected = verify(tel, folder, m, scratch)
    return said, diffs, expected


def untouched(tel, m):
    """The TELOS list's owner entries are the backup's: the same names, sizes, CRCs and on flags."""
    now = sorted((e['name'], e['size'], e['crc'], bool(e['on'])) for e in tel.entries() if not is_test(e['name']))
    was = sorted((e['name'], e['size'], e['listed_crc'], bool(e['on'])) for e in m['entries'])
    return bool(was) and now == was


def verify(tel, folder, m, scratch):
    """The store now against the backup -> (differences, expected differences)."""
    diffs, expected = [], []
    for n in pending_new(tel, scratch):
        diffs.append('%s is still pending after the restart (not put in place)' % n)
    now = {e['name']: e for e in tel.entries()}
    for e in m['entries']:
        g = now.get(e['name'])
        if not g:
            diffs.append('%s is not listed' % e['name'])
            continue
        data = tel.read_bytes(e['name'], os.path.join(scratch, 'entry.bin'))
        if data is None or len(data) != e['size'] or sha256_bytes(data) != e['sha256']:
            diffs.append('%s reads back different (%s)' % (e['name'], 'not found' if data is None else
                                                          '%d bytes, CRC-32 %08x, was %d bytes, %08x' % (
                                                              len(data), zlib.crc32(data) & 0xFFFFFFFF,
                                                              e['size'], e['crc'])))
    extra = sorted(n for n in now if not is_test(n) and n not in {e['name'] for e in m['entries']})
    if extra:
        diffs.append('listed and not in the backup: %s' % ', '.join(extra))
    t_now = owner_tree(tree_lines(tel.read_bytes('.tree', os.path.join(scratch, 'tree-after.txt'))))
    t_was = m['tree']['lines']
    for l in sorted(set(t_was) - set(t_now)):
        diffs.append('.tree: missing %r' % l)
    t_dirs = []
    for l in sorted(set(t_now) - set(t_was)):
        if l == EXPECTED_TRANSFERS:
            expected.append('.tree: an empty transfers/ folder the uploads made (TELOS has no RMDIR); it was not '
                            'there before the run')
        elif t_only_dir(l):
            t_dirs.append(l[2:])
        else:
            diffs.append('.tree: %r is new' % l)
    if t_dirs:
        expected.append('.tree: %d folder(s) of the run\'s own (every part ~T-led) stay, as TELOS has no RMDIR: %s'
                        % (len(t_dirs), ', '.join(t_dirs)))
    a_now = tel.read_bytes('active', os.path.join(scratch, 'active-after.bin'))
    a_was = (m.get('active') or {}).get('lines')
    if a_was is None:
        if a_now is not None and active_lines(a_now):
            diffs.append('/mods/active holds %s, and there was none' % active_lines(a_now))
    elif active_lines(a_now) != a_was:
        diffs.append('/mods/active lines %s, were %s' % (active_lines(a_now), a_was))
    s_now = tel.read_bytes('.store', os.path.join(scratch, 'store-after.bin'))
    try:
        f_now = store_fields(s_now)
    except ValueError as e:
        diffs.append('.store after: %s' % e)
        f_now = None
    if f_now is not None:
        f_was = {k: {kk: [tuple(x) for x in vv] for kk, vv in v.items()}
                 for k, v in ((m.get('store') or {}).get('fields') or {}).items()}
        for mod in sorted(set(f_was) | set(f_now)):
            if mod not in f_was and m.get('store') is None and not f_now[mod]['present']:
                # no .store before the run, so none to send back: the run's own mods' fields stay parked
                # in the one its boots wrote (a mod id, not a file name: not told apart from the owner's)
                expected.append('.store: %d parked field(s) of mod %s, which the backup had no .store for '
                                '(the run\'s, parked when deleted)' % (len(f_now[mod]['parked']), mod))
                continue
            for kind in ('present', 'parked'):
                a, b = (f_was.get(mod) or {}).get(kind, []), (f_now.get(mod) or {}).get(kind, [])
                if a != b:
                    diffs.append('.store %s fields of %s: %d now, %d before%s' % (
                        kind, mod, len(b), len(a), '' if len(a) != len(b) else ' (placed differently)'))
    u_now = tel.read_bytes('.units', os.path.join(scratch, 'units-after.bin'))
    u_was = m.get('units')
    if u_was is None and u_now is not None:
        ok, bad = units_written_by_boot(u_now)
        if ok:
            expected.append(ok)
        else:
            diffs.append(bad)
    elif (u_now is None) != (u_was is None) or (u_now is not None and sha256_bytes(u_now) != u_was['sha256']):
        diffs.append('.units %s' % ('missing' if u_now is None else 'there, and there was none' if u_was is None
                                    else 'differs (%d bytes, was %d)' % (len(u_now), u_was['size'])))
    return diffs, expected


# ---- the record on disk, which release reads (a crash loses the session, not this) ----

def state_path(state_dir, unit, target, sid=None):
    tag = unit if target == 'hardware' else '%s-emulator-%s' % (unit, (sid or 'x')[:8])
    return os.path.join(state_dir, 'owner-clear', tag + '.json')


def record(path, **kw):
    """Write (merge) the record: manifest, status (backing-up, cleared, restored, restore-failed), ..."""
    old = read_record(path) or {}
    old.update(kw, time=time.time())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.part', 'w', encoding='utf-8') as fh:
        json.dump(old, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(path + '.part', path)
    return old


def read_record(path):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def pending(path):
    """The record when the owner's store is cleared and not yet back (a backup made, no restore that
    passed), else None."""
    r = read_record(path)
    return r if r and r.get('status') in ('backing-up', 'cleared', 'restore-failed') else None


GO_LINE = ('OWNER MODS CLEARED ONCE FOR THE GO, PUT BACK AT ITS END (owner-mods = clear-for-run; needs '
           'drive-loader-ar2 0.24 / drive-loader-a4mk2 0.11, TELOS protocol 3, checked before any write): before '
           'the first step of the go\'s first such plan of the unit every owner mod (each non-~T entry, long names '
           'too), /mods/active, .store, .units and .tree are backed up into the run folder\'s owner-backup/ with a '
           'sha256 manifest, then the owner\'s mods are switched off, the unit restarted and each DELETEd; the store '
           'STAYS CLEARED across the go\'s later plans and the hand steps between them (each later plan checks it '
           'finds no owner entry; the run\'s ~T items stay as the plans leave them); the owner-mods put-back step '
           'that ends the go\'s last such plan (or RELEASE, after a failed or stopped run, on the loader it was '
           'cleared on: a hardware flash of the unit is refused while it is cleared) writes the ~T '
           '/mods/active back first, then re-uploads the owner\'s mods, rebuilds folders and pointers, switches '
           'them on in /mods/active\'s order, sends .store and .units back, restarts the unit and reads back: files '
           '(CRC-32, sha256), .tree, active order, .store fields per mod, .units; any difference keeps the claim; an '
           'empty transfers/ folder and the run\'s own ~T folders may stay (no RMDIR), named in the report')


# ---- telos backup-restore-t: telos_unit's backup and restore on the run's own `~T ` part only ----

def t_line(l):
    """A .tree line of the run's own: a pointer to a `~T ` entry, or a folder whose last part is `~T `-led."""
    if l.startswith('P ') and '\t' in l:
        return is_test(l.rsplit('\t', 1)[1])
    if l.startswith('D '):
        return l[2:].rstrip('/').split('/')[-1].startswith('~T ')
    return False


def t_roundtrip(tel, folder, back=5, wait=90):
    """Back up the `~T ` entries, their .tree lines and their order in /mods/active; switch them off
    (a restart when any ran), delete them; upload them again, make the `~T ` folders, link the `~T `
    pointers (a transfers/ one comes back with its upload), unlink the transfers/ pointers the uploads
    made that the backup did not have, switch them on in order; then compare the `~T ` lines and
    order. Writes only `~T ` names. -> (lines, differences)."""
    os.makedirs(folder, exist_ok=True)
    tree0 = [l for l in tree_lines(tel.read_bytes('.tree', os.path.join(folder, 'tree-before.txt'))) if t_line(l)]
    active0 = [n for n in active_names(tel.read_bytes('active', os.path.join(folder, 'active-before.bin')))
               if is_test(n)]
    ents = [e for e in tel.entries() if is_test(e['name'])]
    if not ents:
        raise Fail('telos backup-restore-t: no `~T ` entry listed to back up (put one first)')
    data = {}
    for i, e in enumerate(ents):
        d = tel.read_bytes(e['name'], os.path.join(folder, 't%03d.bin' % i))
        if d is None or len(d) != e['size']:
            raise Fail('telos backup-restore-t: %s did not read whole' % e['name'])
        data[e['name']] = (os.path.join(folder, 't%03d.bin' % i), d)
    said = ['backed up %d `~T ` entr%s, %d .tree line(s), active order %s' % (
        len(ents), 'y' if len(ents) == 1 else 'ies', len(tree0), ', '.join(active0) or 'none')]
    ran = [e['name'] for e in ents if e['on']]          # on: in the build since a boot, so DELETE says IN_USE
    switch_off(tel, ran, os.path.join(folder, 'active-before-off.bin'))
    if ran:
        tel.restart(back, folder, wait)
        said.append('switched off and restarted')
    for e in ents:
        tel.ask('delete', e['name'])
    left = [e['name'] for e in tel.entries() if is_test(e['name'])]
    if left:
        raise Fail('telos backup-restore-t: still listed after the deletes: %s' % ', '.join(left))
    said.append('deleted, the list holds no `~T ` entry')
    for n, (p, _d) in data.items():
        tel.ask('put', p, '--as', n)
    for l in tree0:
        if l.startswith('D '):
            tel.ask('mkdir', l[2:].rstrip('/'))
    want = sorted(tuple(l[2:].rsplit('\t', 1)) for l in tree0 if l.startswith('P '))
    for path, entry in want:
        if not path.startswith('transfers/'):
            tel.ask('link', path, entry)
    paths = {p for p, _e in want}
    for l in tree_lines(tel.read_bytes('.tree', os.path.join(folder, 'tree-linked.txt'))):
        if l.startswith('P ') and t_line(l):
            p = l[2:].rsplit('\t', 1)[0]
            if p.startswith('transfers/') and p not in paths:
                tel.ask('unlink', p)
    for n in active0:
        tel.ask('set', n, 'on')
    said.append('uploaded, %d pointer(s) linked, on in order' % len(want))
    diffs = []
    tree1 = [l for l in tree_lines(tel.read_bytes('.tree', os.path.join(folder, 'tree-after.txt'))) if t_line(l)]
    diffs += ['.tree: missing %r' % l for l in sorted(set(tree0) - set(tree1))]
    diffs += ['.tree: %r is new' % l for l in sorted(set(tree1) - set(tree0))]
    active1 = [n for n in active_names(tel.read_bytes('active', os.path.join(folder, 'active-after.bin')))
               if is_test(n)]
    if active1 != active0:
        diffs.append('active `~T ` order %s, was %s' % (active1, active0))
    for n, (_p, d) in data.items():
        got = tel.read_bytes(n, os.path.join(folder, 'readback.bin'))
        if got != d:
            diffs.append('%s reads back different' % n)
    return said, diffs
