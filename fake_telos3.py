"""A TELOS protocol-3 loader for the offline tests (test_ownerclear.py), as drive-loader-ar2 0.24's TELOS.md
and elekloader e69a730's telos.c and tests/test_telos_backup.py describe it, and modsgate's command line over
it (its owner-clear companion patch's): FakeTelos3().call(*args) -> (exit, stdout), as Daemon.modsgate.

Modelled: the library (entries by name), /mods/active as ordered lines `.lib/NAME CRC`, folders and
pointers (`transfers/NAME` made by an upload of a name no pointer names), other files, .store/.units and
their pending .new (BEGIN of .store/.units: the header CRC checked, kept as NAME.new, put in place at the
next RESTART), DELETE refused IN_USE for a mod on or running since the last boot, and every pointer to a
deleted entry gone with it. ENTRY's CRC is /mods/active's for a file in it, else 0.
"""
import os
import struct
import zlib

STATUS = ['OK', 'BUSY', 'BAD', 'NO_STORE', 'EXISTS', 'DIR_FULL', 'NO_ROOM', 'ORDER', 'CRC', 'WRITE',
          'NOT_FOUND', 'NO_UPLOAD', 'NO_FIT', 'IN_USE', 'RUNNING']


def store_bytes(fields=(), parked=(), fmt=1, units=False, ccs=(), freed_ccs=(), knobs=None, machines=None):
    """A .store (drive_store format 1) holding `fields` and `parked`: [(mod, sym, scope 1..6, offset, bits)];
    with `ccs`/`freed_ccs` [(mod, sym, cc)] its CC records, and with `knobs` ([(mod, first, count)] live,
    [...] freed) format 4's knob runs after them (a .units the Rytm's boot writes); with `machines`
    ([(mod, slot, knobs)] live, [...] freed) the machine slots after the knob runs, header flags bit 1."""
    def pad(b):
        return b + bytes(-len(b) % 4)

    def rec(f):
        mod, sym, sc, off, bits = f
        return pad(struct.pack('>BBHIBBH', sc, bits, off, 0, len(mod.encode()), len(sym.encode()), 0) +
                   mod.encode() + sym.encode())
    if machines is not None and knobs is None:
        knobs = ([], [])
    if knobs is not None and fmt == 1:
        fmt = 4
    body = bytearray(b'DLST' + struct.pack('>HHII', fmt, 2 if machines is not None else 0, 0, 0))
    body += struct.pack('>II BB 6H BB', 0x1234, 0x5678 if not units else 0x9abc, 127, 0, len(fields), len(parked),
                        0, 0, len(ccs), len(freed_ccs), 0, 0)
    body += bytes(8 * 6)
    for f in list(fields) + list(parked):
        body += rec(f)
    for mod, sym, cc in list(ccs) + list(freed_ccs):
        body += pad(struct.pack('>BBBB', cc, len(mod.encode()), len(sym.encode()), 0) + mod.encode() + sym.encode())
    if knobs is not None:
        live, freed = knobs
        body += struct.pack('>HHI', len(live), len(freed), 0)
        for mod, first, count in list(live) + list(freed):
            body += pad(struct.pack('>IHBB', first, count, len(mod.encode()), 0) + mod.encode())
    if machines is not None:
        live, freed = machines
        body += struct.pack('>HH', len(live), len(freed))
        for i, (mod, slot, kn) in enumerate(list(live) + list(freed)):
            body += pad(struct.pack('>BBBB', slot, 0, kn, len(mod.encode())) + mod.encode())
    struct.pack_into('>I', body, 8, len(body))
    struct.pack_into('>I', body, 12, zlib.crc32(bytes(body[:12]) + bytes(4) + bytes(body[16:])) & 0xFFFFFFFF)
    return bytes(body)


class FakeTelos3:
    def __init__(self, protocol=3):
        self.protocol = protocol
        self.lib = {}             # entry name -> bytes
        self.active = []          # entry names in /mods/active, in order
        self.running = set()      # on at the last boot
        self.folders = set()      # 'a/', 'a/b/'
        self.pointers = {}        # path -> entry
        self.files = {}           # other files: path -> size
        self.store = self.units = None
        self.pending = {}         # '.store.new' -> bytes
        self.calls = []
        self.refused = {}         # name -> code: on, but the running build refused it (state 2)
        self.put_fail = set()     # names whose upload fails at END (CRC)
        self.crc_lie = set()      # names ENTRY gives a wrong CRC for
        self.drop_store_on_boot = False   # a boot that does not put .store.new in place (its fields lost)
        self.no_unlink = False
        self.restarts = 0
        self.requires = {}        # name -> names it requires (drive-loader's dependency check): SET
                                  # answers NO_FIT for an on whose requirement is off, and for an off
                                  # a mod left on requires; SET checks the set that is left. Its NO_FIT
                                  # line's code=99 is made up, not the loader's refusal code

    # ---- setup helpers ----
    def add(self, name, data, on=False, at=None):
        self.lib[name] = data
        if at is not None:
            for p in (at if isinstance(at, (list, tuple)) else [at]):
                self._point(p, name)
        if on:
            self.active.append(name)
            self.running.add(name)

    def _point(self, path, entry):
        self.pointers[path] = entry
        parts = path.split('/')[:-1]
        for i in range(1, len(parts) + 1):
            self.folders.add('/'.join(parts[:i]) + '/')

    # ---- what READ shows ----
    def tree(self):
        lines = ['D ' + f for f in self.folders]
        lines += ['P %s\t%s' % (p, e) for p, e in self.pointers.items()]
        lines += ['F %s\t%d' % (p, n) for p, n in self.files.items()]
        return ''.join(l + '\n' for l in sorted(lines)).encode('latin-1')

    def active_bytes(self):
        return ''.join('.lib/%s %08x\n' % (n, zlib.crc32(self.lib[n]) & 0xFFFFFFFF) for n in self.active).encode()

    def read(self, name):
        if name == 'active':
            return self.active_bytes()
        if name == '.tree':
            return self.tree()
        if name == '.status':
            return b'drive-loader 0.24\n'
        if name == '.store':
            return self.store
        if name == '.units':
            return self.units
        if name in self.pending:
            return self.pending[name]
        return self.lib.get(name)

    def restart(self):
        self.restarts += 1
        for k in ('.store', '.units'):
            if k + '.new' in self.pending:
                data = self.pending.pop(k + '.new')
                if k == '.store' and self.drop_store_on_boot:
                    continue
                setattr(self, k[1:], data)
        self.running = set(self.active)

    # ---- modsgate's command line ----
    def call(self, *args):
        a = list(args)
        self.calls.append(a)
        assert a[0] == 'telos'
        op, rest = a[1], a[2:]
        owner = '--owner' in rest
        manifest = None
        if '--manifest' in rest:
            i = rest.index('--manifest')
            manifest = rest[i + 1]
            rest = rest[:i] + rest[i + 2:]
        rest = [r for r in rest if r != '--owner']
        put_as = None
        if '--as' in rest:
            i = rest.index('--as')
            put_as = rest[i + 1]
            rest = rest[:i] + rest[i + 2:]
        on = '--on' in rest
        rest = [r for r in rest if r != '--on']
        if owner and not (manifest and os.path.isfile(manifest)):
            return 3, 'refused (write policy): --owner needs --manifest\n'

        def mine(n):
            return n.startswith('~T ') or owner
        if op == 'info':
            short = [n for n in self.lib if len(n.encode('latin-1')) < 32]
            extra = ' count=%d' % len(self.lib) if self.protocol >= 3 else ''
            return 0, 'TELOS INFO OK%s entries=%d protocol=%d version=0.24\n' % (extra, len(short), self.protocol)
        if op == 'list':
            short = sorted(n for n in self.lib if len(n.encode('latin-1')) < 32)
            # ENTRY2 (protocol 3): the short names in ENTRY's order, then the long ones; --short: ENTRY's
            names = short + sorted(n for n in self.lib if n not in short) \
                if self.protocol >= 3 and '--short' not in rest else short
            out = ''
            for i, n in enumerate(names):
                on_ = n in self.active
                crc = zlib.crc32(self.lib[n]) & 0xFFFFFFFF if on_ else 0
                if n in self.crc_lie:
                    crc ^= 0xFFFF if crc else 0x1234
                out += 'ENTRY %d flags=%d state=%d code=%d size=%d crc=%08x name=%s|title=x\n' % (
                    i, int(on_), 2 if n in self.refused else 1, self.refused.get(n, 0), len(self.lib[n]), crc, n)
            return 0, out + 'TELOS LIST OK %d\n' % len(names)
        if op == 'read':
            n = rest[0]
            outp = rest[rest.index('--out') + 1] if '--out' in rest else None
            body = self.read(n)
            if body is None:
                return 0, 'TELOS READ NOT_FOUND %s\n' % n
            if outp:
                with open(outp, 'wb') as fh:
                    fh.write(body)
            return 0, 'TELOS READ OK %s (%d bytes, crc %08x)\n' % (n, len(body), zlib.crc32(body) & 0xFFFFFFFF)
        if op == 'restart':
            self.restart()
            return 0, 'TELOS RESTART OK\n'
        if op == 'set':
            n, w = rest
            if not mine(n):
                return 3, 'refused (write policy): owner name\n'
            if n not in self.lib:
                return 0, 'TELOS SET NOT_FOUND %s %s\n' % (n, w)
            if w == 'on' and n not in self.active:
                lack = [r for r in self.requires.get(n, ()) if r not in self.active]
                if lack:
                    return 0, 'NO_FIT %s code=99 requires %s\nTELOS SET NO_FIT %s %s\n' % (n, lack[0], n, w)
                self.active.append(n)
            elif w == 'off' and n in self.active and any(
                    n in self.requires.get(m, ()) for m in self.active if m != n):
                by = next(m for m in self.active if m != n and n in self.requires.get(m, ()))
                return 0, 'NO_FIT %s code=99 required by %s\nTELOS SET NO_FIT %s %s\n' % (n, by, n, w)
            elif w == 'off' and n in self.active:
                self.active.remove(n)
            return 0, 'TELOS SET OK %s %s\n' % (n, w)
        if op == 'store-send':
            with open(rest[0], 'rb') as fh:
                data = fh.read()
            if self.protocol < 3 or data[:4] != b'DLST':
                return 0, 'TELOS STORE-SEND BAD .store\n'
            self.pending['.store.new'] = data
            return 0, 'TELOS STORE-SEND OK .store (%d bytes)\n' % len(data)
        if op == 'delete':
            n = rest[0]
            if not mine(n) and n not in ('.store.new', '.units.new'):
                return 3, 'refused (write policy): owner name\n'
            if n in self.pending:
                self.pending.pop(n)
                return 0, 'TELOS DELETE OK %s\n' % n
            if n not in self.lib:
                return 0, 'TELOS DELETE NOT_FOUND %s\n' % n
            if n in self.active or n in self.running:
                return 0, 'TELOS DELETE IN_USE %s\n' % n
            del self.lib[n]
            for p in [p for p, e in self.pointers.items() if e == n]:
                del self.pointers[p]
            return 0, 'TELOS DELETE OK %s\n' % n
        if op == 'put':
            f = rest[0]
            n = put_as or os.path.basename(f)
            if not mine(n):
                return 3, 'refused (write policy): owner name\n'
            with open(f, 'rb') as fh:
                data = fh.read()
            if n in self.put_fail:
                return 0, 'TELOS PUT CRC %s (%d bytes, crc %08x) at END\n' % (n, len(data), zlib.crc32(data))
            if n in ('.store', '.units'):
                if self.protocol < 3 or data[:4] != b'DLST':
                    return 0, 'TELOS PUT BAD %s\n' % n
                self.pending[n + '.new'] = data
                return 0, 'TELOS PUT OK %s (%d bytes)\n' % (n, len(data))
            self.lib[n] = data
            if n not in self.pointers.values():
                self._point('transfers/' + n, n)
            if on and n not in self.active:
                self.active.append(n)
            return 0, 'TELOS PUT OK %s%s (%d bytes, crc %08x)\n' % (n, ' on' if on else '', len(data),
                                                                    zlib.crc32(data) & 0xFFFFFFFF)
        if op in ('link', 'unlink', 'mkdir'):
            if self.protocol < 3:
                return 3, 'refused: telos %s needs a protocol-3 loader\n' % op
            path = rest[0]
            parts = path.rstrip('/').split('/')
            if parts[0] == 'transfers' and op == 'unlink':
                parts = parts[1:]
            if not owner and not all(x.startswith('~T ') for x in parts):
                return 3, 'refused (write policy): owner path\n'
            if op == 'mkdir':
                self._point(path.rstrip('/') + '/x', None)
                self.pointers.pop(path.rstrip('/') + '/x')
                return 0, 'TELOS MKDIR OK %s\n' % path
            if op == 'unlink':
                if self.no_unlink:
                    return 0, 'TELOS UNLINK BAD %s\n' % path
                if path not in self.pointers:              # telos.c: no such path -> NOT_FOUND
                    return 0, 'TELOS UNLINK %s %s\n' % ('BAD' if path in self.files else 'NOT_FOUND', path)
                del self.pointers[path]
                return 0, 'TELOS UNLINK OK %s\n' % path
            entry = rest[1]
            if entry not in self.lib:
                return 0, 'TELOS LINK NOT_FOUND %s -> %s\n' % (path, entry)
            if path in self.pointers and self.pointers[path] != entry or path in self.files:
                return 0, 'TELOS LINK EXISTS %s -> %s\n' % (path, entry)
            if len(path.split('/')) > 4 or not path.endswith('.elemod'):
                return 0, 'TELOS LINK BAD %s -> %s\n' % (path, entry)
            self._point(path, entry)
            return 0, 'TELOS LINK OK %s -> %s\n' % (path, entry)
        return 3, 'refused: telos %s\n' % op
