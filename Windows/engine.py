"""ParityKeeper backend: inventory, SHA-256/CRC-32, MultiPar CLI orchestration.

Only Python standard library. Designed for Windows NTFS backup volumes.
PAR2 encoding/repair is delegated entirely to Yutaka Sawada's MultiPar par2j64.exe.
"""
from __future__ import annotations

import collections
import functools
from contextlib import closing, contextmanager
import dataclasses
import datetime as dt
import hashlib
import json
import math
import progress as progresslib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import queue
import stat
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zlib
from typing import Callable, Iterable

META = '.paritykeeper'
CHUNK = 8 * 1024 * 1024
MIB = 1024 * 1024


class Cancelled(Exception):
    pass


class SafetyError(Exception):
    pass


@dataclasses.dataclass
class Item:
    kind: str
    path: str
    size: int = 0
    group: str = ''
    detail: str = ''
    selected: bool = True
    archive: tuple | None = None
    scan_mtime: int | None = None
    observed_sha: str | None = None


def fmt_size(n: int) -> str:
    n = float(n)
    for u in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if n < 1024 or u == 'TiB':
            return f'{n:.1f} {u}'
        n /= 1024
    return str(n)


def normalize(path: str) -> str:
    return path.replace(os.sep, '/')


def _linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def file_path(root: Path, rel: str, *, allow_metadata: bool = False) -> Path:
    """Only regular relative archive paths, no junction/symlink traversal.

    Test with path components, not a string prefix: /archive-other must never
    be confused with /archive. A hostile or corrupt inventory must fail closed.
    """
    if (not isinstance(rel, str) or not rel or any(c in rel for c in ('\x00', '\\', '\n', '\r', '*', '?')) or
            rel.startswith('/') or any(x in ('', '.', '..') for x in rel.split('/')) or
            (os.name == 'nt' and ':' in rel)):
        raise SafetyError(f'Unsafe inventory path: {rel!r}')
    if str(PurePosixPath(rel)) != rel:
        raise SafetyError(f'Non-canonical inventory path: {rel!r}')
    root_resolved = root.resolve()
    if not allow_metadata and (rel.split('/')[0].lower() == META.lower() if os.name == 'nt' else rel.split('/')[0] == META):
        raise SafetyError('Archive metadata folder is not a protected source path')
    candidate = root_resolved
    for component in rel.split('/'):
        candidate = candidate / component
        if os.name == 'nt' and (component.endswith((' ', '.')) or
                                (os.path.isreserved(component) if hasattr(os.path, 'isreserved') else
                                 PureWindowsPath(component).is_reserved())):
            raise SafetyError(f'Unsafe Windows filename: {rel!r}')
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            continue
        if _linked(st):
            raise SafetyError(f'Symlink/junction in protected path: {rel!r}')
    if not candidate.resolve(strict=False).is_relative_to(root_resolved):
        raise SafetyError(f'Protected path escapes selected archive: {rel!r}')
    return candidate


def par_index_file(root: Path, rel: str) -> Path:
    """Validate internal PAR index references; never trust database strings blindly."""
    components = rel.split('/')
    if len(components) != 4 or components[0] != META or components[1] != 'par2' or components[3] != 'data.par2':
        raise SafetyError(f'Unsafe recovery index path in inventory: {rel!r}')
    try:
        uuid.UUID(components[2])
    except (ValueError, AttributeError) as exc:
        raise SafetyError(f'Unexpected recovery set folder in inventory: {rel!r}') from exc
    return file_path(root, rel, allow_metadata=True)


def metadata(root, name=''):
    rel = META + ('/' + name if name else '')
    return file_path(root, rel, allow_metadata=True)


def archive_identity(root):
    inventory = metadata(root, 'inventory.sqlite3')
    st = inventory.stat()
    return (str(root.resolve()), st.st_dev, st.st_ino)


def require_origin(root, items):
    identity = archive_identity(root)
    if any(item.archive != identity for item in items):
        raise SafetyError('Results belong to a different archive or inventory. Scan again.')


def require_missing(root, rel):
    try:
        file_path(root, rel).lstat()
    except FileNotFoundError:
        return
    raise SafetyError(f'File has reappeared. Rescan before removing or restoring {rel}')


def open_db(root: Path, *, initialize: bool = True) -> sqlite3.Connection:
    meta = metadata(root)
    inventory = metadata(root, 'inventory.sqlite3')
    if initialize:
        meta.mkdir(exist_ok=True)
        for directory in ('par2', 'snapshots', 'quarantine'):
            metadata(root, directory).mkdir(exist_ok=True)
    for suffix in ('-wal', '-journal', '-shm'):
        metadata(root, 'inventory.sqlite3' + suffix)
    if not inventory.is_file() and (not initialize or any((meta / d).is_dir() and
            next((meta / d).iterdir(), None) is not None for d in ('par2', 'snapshots'))):
        raise SafetyError('Inventory missing. Check the drive and restore the inventory before continuing.')
    if inventory.is_file() and (inventory.stat().st_size == 0 or inventory.stat().st_nlink > 1):
        raise SafetyError('Inventory is empty or linked. Check the archive and its snapshots.')
    exists = inventory.is_file()
    mode = 'rwc' if initialize and not exists else ('rw' if initialize else 'ro')
    conn = sqlite3.connect(inventory.as_uri() + '?mode=' + mode, uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=60000')
    if exists:
        try:
            tables = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
        except sqlite3.Error:
            conn.close()
            raise
        if not {'files', 'sets'} <= tables.keys():
            conn.close()
            raise SafetyError('Missing inventory tables. Check the drive and inventory snapshots.')
        if not initialize and 'COLLATE NOCASE' in tables['files'].upper():
            conn.close()
            raise SafetyError('Legacy inventory schema. Run Scan first.')
    if not initialize:
        return conn
    conn.execute('PRAGMA journal_mode=DELETE')
    conn.execute('PRAGMA synchronous=FULL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS sets(
      id TEXT PRIMARY KEY,
      index_rel TEXT NOT NULL,
      created TEXT NOT NULL,
      kind TEXT NOT NULL,
      percent INTEGER NOT NULL,
      file_count INTEGER NOT NULL,
      total_bytes INTEGER NOT NULL,
      state TEXT NOT NULL DEFAULT 'active'
    );
    CREATE TABLE IF NOT EXISTS files(
      path TEXT PRIMARY KEY COLLATE BINARY,
      size INTEGER NOT NULL,
      mtime_ns INTEGER NOT NULL,
      sha256 TEXT NOT NULL,
      crc32 TEXT NOT NULL,
      set_id TEXT NOT NULL REFERENCES sets(id),
      verified_at TEXT
    );
    CREATE INDEX IF NOT EXISTS files_by_set ON files(set_id);
    CREATE TABLE IF NOT EXISTS recovery_files(
      set_id TEXT NOT NULL REFERENCES sets(id),
      name TEXT NOT NULL,
      size INTEGER NOT NULL,
      sha256 TEXT NOT NULL,
      PRIMARY KEY(set_id,name)
    );
    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      when_utc TEXT NOT NULL,
      action TEXT NOT NULL,
      description TEXT NOT NULL
    );
    ''')
    # v1.1 databases have NOCASE primary keys. Preserve an independent SQLite
    # backup before atomically changing the primary-key collation to BINARY.
    schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='files'").fetchone()[0]
    if 'COLLATE NOCASE' in schema.upper():
        snapshot_dir = meta / 'snapshots'
        snapshot_dir.mkdir(exist_ok=True)
        backup_path = snapshot_dir / f'inventory_before_case_migration_{uuid.uuid4().hex[:12]}.sqlite3'
        try:
            with closing(sqlite3.connect(backup_path)) as backup:
                conn.backup(backup)
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE files_case_sensitive(
              path TEXT PRIMARY KEY COLLATE BINARY,
              size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
              sha256 TEXT NOT NULL, crc32 TEXT NOT NULL,
              set_id TEXT NOT NULL REFERENCES sets(id), verified_at TEXT)''')
            conn.execute('INSERT INTO files_case_sensitive SELECT * FROM files')
            conn.execute('DROP TABLE files')
            conn.execute('ALTER TABLE files_case_sensitive RENAME TO files')
            conn.execute('CREATE INDEX files_by_set ON files(set_id)')
            conn.commit()
        except BaseException as exc:
            conn.rollback()
            conn.close()
            raise SafetyError(f'Inventory path migration failed; untouched backup: {backup_path}; '
                              f'error: {exc}') from exc
    return conn


@contextmanager
def db(root: Path, *, initialize: bool = True):
    """Unlike sqlite3.Connection.__exit__, this closes the connection too."""
    conn = open_db(root, initialize=initialize)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def archive_lock(root: Path):
    """Cross-process exclusive access; never run two protection jobs on a disk."""
    directory = metadata(root)
    directory.mkdir(exist_ok=True)
    lock = metadata(root, 'operation.lock')
    if lock.exists() and lock.stat().st_nlink > 1:
        raise SafetyError('Archive lock has multiple links')
    with lock.open('a+b') as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b'0')
            fh.flush()
        fh.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SafetyError('Another ParityKeeper process is using this archive. Close it first.') from exc
        try:
            yield
        finally:
            fh.seek(0)
            if os.name == 'nt':
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def exclusive_archive(fn=None, *, allow_new=False):
    if fn is None:
        return functools.partial(exclusive_archive, allow_new=allow_new)
    @functools.wraps(fn)
    def wrapped(root, *args, **kwargs):
        root = root.resolve(strict=True)
        if not allow_new and not metadata(root, 'inventory.sqlite3').is_file():
            raise SafetyError('Missing inventory. Check the selected archive and run Scan first.')
        with archive_lock(root):
            return fn(root, *args, **kwargs)
    return wrapped


def timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def record_event(conn, action, description):
    conn.execute('INSERT INTO events(when_utc,action,description) VALUES(?,?,?)',
                 (timestamp(), action, description[:1000]))


def check_cancel(cancel: threading.Event):
    if cancel.is_set():
        raise Cancelled('Operation canceled by user')


def iterate_files(root: Path, cancel: threading.Event, emit: Callable) -> Iterable[tuple[str, int, int]]:
    stack = [root]
    errors = []
    while stack:
        check_cancel(cancel)
        here = stack.pop()
        try:
            with os.scandir(here) as scandir:
                for ent in scandir:
                    check_cancel(cancel)
                    if ent.name.lower() == META and here == root:
                        continue
                    try:
                        if ent.is_symlink() or (os.name == 'nt' and _linked(ent.stat(follow_symlinks=False))):
                            continue  # no junction/links, which can escape the root
                        if ent.is_dir(follow_symlinks=False):
                            stack.append(Path(ent.path))
                        elif ent.is_file(follow_symlinks=False):
                            st = ent.stat(follow_symlinks=False)
                            rel = normalize(os.path.relpath(ent.path, root))
                            if any(c in rel for c in ('\\', '\n', '\r', '*', '?')):
                                raise SafetyError(f'Unsupported PAR2 filename {rel!r}. Scan incomplete.')
                            yield rel, st.st_size, st.st_mtime_ns
                    except OSError as exc:
                        errors.append(f'{ent.path}: {exc}')
        except OSError as exc:
            errors.append(f'{here}: {exc}')
    if errors:
        for error in errors[:20]:
            emit('log', f'SCAN ERROR: {error}')
        raise SafetyError(f'{len(errors)} folder/file access error(s). Scan incomplete; no changes/deletions allowed.')


@exclusive_archive(allow_new=True)
def scan_changes(root: Path, cancel: threading.Event, emit: Callable) -> list[Item]:
    """Metadata-only scan. Intentionally NEVER trusts mtimes as integrity proof."""
    with db(root) as conn:
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('CREATE TEMP TABLE seen(path TEXT PRIMARY KEY COLLATE BINARY, size INTEGER, mtime_ns INTEGER)')
        batch = []
        count = 0
        for rel, size, mtime_ns in iterate_files(root, cancel, emit):
            batch.append((rel, size, mtime_ns))
            count += 1
            if len(batch) >= 1000:
                try:
                    conn.executemany('INSERT INTO seen VALUES(?,?,?)', batch)
                except sqlite3.IntegrityError as exc:
                    raise SafetyError('Duplicate path during scan (possibly case/Unicode collision). '
                                      'No inventory changes were applied.') from exc
                batch.clear()
            if count % 2000 == 0:
                emit('status', f'Scanned {count:,} files (metadata only)')
        if batch:
            try:
                conn.executemany('INSERT INTO seen VALUES(?,?,?)', batch)
            except sqlite3.IntegrityError as exc:
                raise SafetyError('Duplicate path during scan. No inventory changes were applied.') from exc
        check_cancel(cancel)
        changes = []
        identity = archive_identity(root)
        for row in conn.execute('''SELECT s.path, s.size, s.mtime_ns FROM seen s LEFT JOIN files f ON f.path=s.path
                    WHERE f.path IS NULL ORDER BY s.path'''):
            changes.append(Item('NEW', row['path'], row['size'], archive=identity, scan_mtime=row['mtime_ns']))
        for row in conn.execute('''SELECT s.path, s.size, s.mtime_ns, f.set_id FROM seen s JOIN files f ON f.path=s.path
                    WHERE s.size<>f.size OR s.mtime_ns<>f.mtime_ns ORDER BY s.path'''):
            changes.append(Item('CHANGED', row['path'], row['size'], row['set_id'],
                                'Review for corruption before accepting', selected=False, archive=identity, scan_mtime=row['mtime_ns']))
        for row in conn.execute('''SELECT f.path, f.size, f.set_id FROM files f LEFT JOIN seen s ON s.path=f.path
                    WHERE s.path IS NULL ORDER BY f.path'''):
            changes.append(Item('MISSING', row['path'], row['size'], row['set_id'],
                                'Remove from inventory only if intentional', selected=False, archive=identity))
        if os.name == 'nt':
            for item in changes:
                if item.kind == 'MISSING' and file_path(root, item.path).is_file():
                    raise SafetyError(f'Case-only rename or filename alias detected for {item.path}. '
                                      'Restore the original spelling, then rescan.')
        emit('status', f'Quick scan complete: {count:,} files; {len(changes):,} differences')
        return changes


def digest(path: Path, cancel: threading.Event, on_bytes=None, *, sink=None) -> tuple[int, int, str, str]:
    """SHA-256 and CRC32 in the same streaming read; detect writes during hashing."""
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise SafetyError(f'Not a regular file: {path}')
    sha = hashlib.sha256()
    crc = 0
    n = 0
    with path.open('rb', buffering=0) as stream:
        while True:
            check_cancel(cancel)
            b = stream.read(CHUNK)
            if not b:
                break
            if sink is not None:
                sink.write(b)
            sha.update(b)
            crc = zlib.crc32(b, crc)
            n += len(b)
            if on_bytes is not None:
                on_bytes(len(b))
    after = path.stat()
    if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
            or not os.path.samestat(before, after) or n != before.st_size):
        raise SafetyError(f'File changed during hashing: {path}')
    return after.st_size, after.st_mtime_ns, sha.hexdigest(), f'{crc & 0xffffffff:08X}'


def thread_count(kind: str, opts: dict | None) -> int:
    """Use the newest slider value at launch of each MultiPar subprocess."""
    opts = opts or {}
    provider = opts.get('thread_provider')
    count = provider(kind) if callable(provider) else opts.get(
        'small_threads' if kind == 'small' else 'large_threads', 4 if kind == 'small' else 2)
    count = int(count)
    if not (1 <= count <= 10):
        raise SafetyError('MultiPar CPU threads must be between 1 and 10')
    return count


def run_par(executable: str, args: list[str], cancel: threading.Event, emit: Callable,
            meter=None, phase: str = '', weight: int = 0) -> int:
    """Runs par2j directly, streams concise console log, supports Stop button."""
    exe = Path(executable)
    if not exe.is_file():
        raise SafetyError(f'Set MultiPar par2j64.exe path in Settings. Missing: {exe}')
    cmd = [str(exe)] + args
    if meter is not None:
        meter.begin(phase or ('MultiPar ' + args[0]), weight)
    emit('log', 'MultiPar: ' + ' '.join((c[:110] + '…' if len(c) > 110 else c) for c in args[:5]))
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=flags)
    chunks: queue.Queue = queue.Queue()

    def reader():
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read1(4096)
                if not chunk:
                    break
                chunks.put(chunk)
        finally:
            chunks.put(None)

    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    buf = b''
    last_line = ''
    while proc.poll() is None:
        if meter is not None:
            meter.heartbeat()
        if cancel.is_set():
            proc.kill()
            proc.wait()
            worker.join()
            proc.stdout.close()
            raise Cancelled('MultiPar was canceled')
        try:
            c = chunks.get(timeout=0.2)
            if c:
                buf += c
                # Both carriage return and newline can indicate progress.
                parts = buf.replace(b'\r', b'\n').split(b'\n')
                buf = parts.pop()
                for part in parts:
                    s = part.decode('utf-8', 'replace').strip()
                    if s and s != last_line:
                        emit('log', s[:300])
                        if meter is not None:
                            fraction = progresslib.parse_percentage(s)
                            if fraction is not None:
                                meter.fraction(fraction)
                        last_line = s
        except queue.Empty:
            pass
    worker.join(timeout=3)
    if proc.stdout is not None:
        proc.stdout.close()
    while not chunks.empty():
        c = chunks.get_nowait()
        if c:
            buf += c
    if buf:
        for line in buf.replace(b'\r', b'\n').split(b'\n')[-8:]:
            if line.strip():
                emit('log', line.decode('utf-8', 'replace')[:300])
    emit('log', f'MultiPar exit code: {proc.returncode}')
    if meter is not None:
        meter.finish()
    return proc.returncode


def active_set_members(conn, sid: str) -> list[sqlite3.Row]:
    return conn.execute('SELECT * FROM files WHERE set_id=? ORDER BY path', (sid,)).fetchall()


def index_path(root: Path, conn, sid: str) -> Path:
    row = conn.execute('SELECT index_rel FROM sets WHERE id=? AND state=?', (sid, 'active')).fetchone()
    if row is None:
        raise SafetyError(f'Unknown or inactive PAR set: {sid}')
    if row['index_rel'] != f'{META}/par2/{sid}/data.par2':
        raise SafetyError(f'PAR set ID and index do not match for {sid}')
    return par_index_file(root, row['index_rel'])


def checked_members(root, conn, sid):
    index_path(root, conn, sid)
    rec = conn.execute('SELECT * FROM sets WHERE id=?', (sid,)).fetchone()
    members = active_set_members(conn, sid)
    if (not members or len(members) != rec['file_count'] or
            sum(r['size'] for r in members) != rec['total_bytes']):
        raise SafetyError(f'Inconsistent membership in PAR set {sid}. Check inventory snapshots.')
    for row in members:
        file_path(root, row['path'])
    return members


def recovery_paths(root, index):
    paths = {}
    if index.parent.is_dir():
        for entry in index.parent.iterdir():
            if entry.suffix.lower() == '.par2':
                path = file_path(root, entry.relative_to(root).as_posix(), allow_metadata=True)
                if not stat.S_ISREG(path.stat().st_mode):
                    raise SafetyError(f'Invalid recovery file {path}')
                paths[entry.name] = path
    return paths


def recovery_problem(root, conn, rec, cancel, *, full=False):
    index = index_path(root, conn, rec['id'])
    if rec['total_bytes'] == 0:
        return None
    paths = recovery_paths(root, index)
    if index.name not in paths or not any('.vol' in name.lower() for name in paths):
        return 'Index or recovery volumes missing'
    # Older sets have no recorded manifest. Never bless their current contents automatically.
    for expected in conn.execute('SELECT * FROM recovery_files WHERE set_id=?', (rec['id'],)):
        p = paths.get(expected['name'])
        if not p or p.stat().st_size != expected['size']:
            return f'Missing or resized recovery file {expected["name"]}'
        if full and digest(p, cancel)[2] != expected['sha256']:
            return f'Recovery checksum mismatch {p.name}'
    return None


def group_new_items(rows: list[tuple], opts: dict) -> list[tuple[str, list[tuple]]]:
    """Group small files from same directory in bounded, append-only groups."""
    small_cutoff = int(opts['small_mb']) * MIB
    max_group = int(opts['group_mb']) * MIB
    max_files = int(opts['max_files'])
    grouped = collections.defaultdict(list)
    output = []
    for row in rows:
        rel, sz = row[0], row[1]
        if sz >= small_cutoff:
            output.append(('large', [row]))
        else:
            parent = rel.rsplit('/', 1)[0] if '/' in rel else ''
            grouped[parent].append(row)
    for _, sub in sorted(grouped.items()):
        sub.sort(key=lambda x: x[0])
        batch, length = [], 0
        for row in sub:
            sz = row[1]
            if batch and (len(batch) >= max_files or length + sz > max_group):
                output.append(('small', batch))
                batch, length = [], 0
            batch.append(row)
            length += sz
        if batch:
            output.append(('small', batch))
    return output


def par_options(kind: str, rows: list[tuple], opts: dict) -> tuple[list[str], int]:
    pct = int(opts['small_pct'] if kind == 'small' else opts['large_pct'])
    if kind != 'small':
        return [f'/rr{pct}'], pct
    # Give groups enough PAR blocks to recover the largest ONE missing small file.
    # Still only guarantees recovery while no other files/blocks are damaged.
    total = sum(r[1] for r in rows)
    largest = max(r[1] for r in rows)
    slice_size = max(64 * 1024, 1 << max(0, math.ceil(math.log2(max(1, math.ceil(total / 2048))))))
    slices = sum(math.ceil(r[1] / slice_size) for r in rows)
    recovery = max(1, math.ceil(slices * pct / 100), math.ceil(largest / slice_size))
    return [f'/ss{slice_size}', f'/rn{recovery}'], pct


def check_space(root: Path, total: int, kind: str, opts: dict, emit: Callable, largest: int = 0):
    pct = int(opts['small_pct'] if kind == 'small' else opts['large_pct'])
    # Early warning; actual cost depends on PAR2 slice rounding and file count.
    expected = int(max(total * pct / 100, largest if kind == "small" else 0) * 1.25 + 8 * MIB)
    free = shutil.disk_usage(root).free
    if free < expected:
        raise SafetyError(f'Insufficient free space for recovery data: estimated {fmt_size(expected)}, '
                          f'available {fmt_size(free)} on {root}.')
    if free < expected * 2:
        emit('log', f'LOW SPACE: available {fmt_size(free)}, rough PAR requirement {fmt_size(expected)}')


def make_set(root: Path, conn, kind: str, incoming: list[tuple], old_sid: str | None,
             removed: set[str], opts: dict, exe: str, cancel: threading.Event, emit: Callable, meter=None):
    """One fully verified PAR2 set, then atomic SQLite switch, preserving retired sets.

    incoming are tuples (path,size,mtime_ns,sha256,crc32).
    """
    check_cancel(cancel)
    old_members = checked_members(root, conn, old_sid) if old_sid else []
    updates = {r[0]: r for r in incoming}
    new_rows = []
    for old in old_members:
        rel = old['path']
        if rel in removed:
            continue
        if rel in updates:
            new_rows.append(updates.pop(rel))
        else:
            # CRITICAL: Do not create new parity over a silently corrupted survivor.
            emit('status', f'Checking unaffected group member: {rel}')
            if meter is not None:
                meter.begin('Hashing protected group member', old['size'])
            try:
                candidate = digest(file_path(root, rel), cancel,
                                   meter.step if meter is not None else None)
            except OSError as exc:
                raise SafetyError(f'Unchanged member is missing/unreadable: {rel}: {exc}') from exc
            if meter is not None:
                meter.finish()
            if candidate[2] != old['sha256'] or candidate[3] != old['crc32']:
                raise SafetyError(f'Existing protected member differs from baseline: {rel}. '
                                  'Run CRC check/repair before updating this PAR set.')
            new_rows.append((rel, *candidate))
    new_rows.extend(updates.values())
    new_rows.sort(key=lambda x: x[0])
    # Preserve parity for already tracked files until switch has succeeded.
    new_sid = str(uuid.uuid4())
    groupdir = metadata(root, 'par2/' + new_sid)
    index = groupdir / 'data.par2'
    manifest = []
    nonempty = [row for row in new_rows if row[1]]
    pct = int(opts['small_pct'] if kind == 'small' else opts['large_pct'])
    if nonempty:
        check_space(root, sum(x[1] for x in new_rows), kind, opts, emit, max(x[1] for x in new_rows))
        groupdir.mkdir(exist_ok=False)
        opts_par, pct = par_options(kind, nonempty, opts)
        filelist = groupdir / 'input-utf8.txt'
        # PAR2 file-list path entries are relative to the selected data root.
        with filelist.open('w', encoding='utf-8', newline='\n') as fh:
            for rel, *_ in nonempty:
                if '\n' in rel or '\r' in rel:
                    raise SafetyError(f'Unsupported newline in filename: {rel!r}')
                fh.write(rel.replace('/', '\\') + '\n')
        emit('status', f'Creating {kind} PAR set: {len(new_rows)} files ({fmt_size(sum(x[1] for x in new_rows))})')
        threads = thread_count(kind, opts)
        args = ['c', *opts_par, f'/lc{threads}', '/fu', f'/d{root}', '/uo', str(index), str(filelist)]
        emit('log', f'Create: {kind} set using {threads} MultiPar CPU threads')
        code = run_par(exe, args, cancel, emit, meter, 'Creating PAR2 recovery data',
                       sum(x[1] for x in new_rows))
        if code != 0 or not index.is_file():
            raise SafetyError(f'MultiPar CREATE failed (exit {code}); no inventory changes made')
        if sum(x[1] for x in new_rows) > 0 and not list(groupdir.glob('*.vol*.par2')):
            raise SafetyError('MultiPar created no recovery volumes. Refusing to mark files protected.')
        # Input file-list must not be kept as source/parity artifact.
        filelist.unlink(missing_ok=True)
        # Detect file edits while MultiPar was producing protection.
        for rel, size, mtime, sha, crc in new_rows:
            st = file_path(root, rel).stat()
            if st.st_size != size or st.st_mtime_ns != mtime:
                raise SafetyError(f'Source changed while PAR set was built: {rel}; no changes committed')
        emit('status', 'Verifying newly-created PAR set')
        threads = thread_count(kind, opts)
        code = run_par(exe, ['v', f'/lc{threads}', f'/d{root}', '/uo', str(index)],
                       cancel, emit, meter, 'Verifying new PAR2 recovery data',
                       sum(x[1] for x in new_rows))
        if code != 0:
            raise SafetyError(f'New PAR set did not verify (exit {code}); no inventory changes made')
        for name, path in recovery_paths(root, index).items():
            size, _, sha, _ = digest(path, cancel)
            if not size:
                raise SafetyError(f'Empty PAR2 file {name}')
            manifest.append((new_sid, name, size, sha))
        if not any('.vol' in r[1].lower() for r in manifest) or not any(r[1] == index.name for r in manifest):
            raise SafetyError('Incomplete recovery set after verification')
    if meter:
        meter.begin('Rechecking source hashes', sum(r[1] for r in new_rows))
    for rel, size, mtime, sha, crc in new_rows:
        again = digest(file_path(root, rel), cancel, meter.step if meter else None)
        if again != (size, mtime, sha, crc):
            raise SafetyError(f'Source content changed during PAR creation: {rel}. Rescan.')
    if meter:
        meter.finish()
    for old in old_members:
        if old['path'] in removed:
            require_missing(root, old['path'])
    check_cancel(cancel)
    with conn:
        if new_rows:
            conn.execute('INSERT INTO sets VALUES(?,?,?,?,?,?,?,?)',
                         (new_sid, normalize(str(index.relative_to(root))), timestamp(),
                          kind, pct, len(new_rows), sum(x[1] for x in new_rows), 'active'))
        if old_sid:
            conn.execute('DELETE FROM files WHERE set_id=?', (old_sid,))
            conn.execute("UPDATE sets SET state='retired' WHERE id=?", (old_sid,))
        if new_rows:
            conn.executemany('''INSERT INTO files(path,size,mtime_ns,sha256,crc32,set_id,verified_at)
                              VALUES(?,?,?,?,?,?,?)''',
                             [(rel, size, mtime, sha, crc, new_sid, timestamp())
                              for rel, size, mtime, sha, crc in new_rows])
        record_event(conn, 'protect', f'{len(new_rows)} in new set {new_sid}; old set {old_sid or "none"}')
        conn.executemany('INSERT INTO recovery_files VALUES(?,?,?,?)', manifest)
    if old_sid:
        emit('log', f'Retired set {old_sid} retained for manual review')
    emit('log', f'COMMITTED: {len(new_rows)} files in inventory')


def approved_digest(root, item, cancel, meter):
    actual = digest(file_path(root, item.path), cancel, meter.step)
    if actual[:2] != (item.size, item.scan_mtime):
        raise SafetyError(f'Changed since scan: {item.path}. Rescan and review again.')
    return (item.path, *actual)


@exclusive_archive
def apply_changes(root: Path, items: list[Item], opts: dict, exe: str,
                  cancel: threading.Event, emit: Callable) -> dict:
    additions = [x for x in items if x.kind in ('NEW', 'CHANGED') and x.selected]
    deletions = [x for x in items if x.kind == 'MISSING' and x.selected]
    if not additions and not deletions:
        return {'done': 0}
    require_origin(root, additions + deletions)
    approved = {x.path: x for x in additions}
    to_remove = {x.path for x in deletions}
    with db(root) as conn:
        affected: dict[str, list[Item]] = {}
        fresh: list[tuple[str, int]] = []
        for item in additions:
            check_cancel(cancel)
            old = conn.execute('SELECT set_id FROM files WHERE path=?', (item.path,)).fetchone()
            if item.kind == 'CHANGED' and (not old or old['set_id'] != item.group):
                raise SafetyError(f'Item no longer tracked: {item.path}. Rescan.')
            if item.kind == 'NEW' and old:
                raise SafetyError(f'Item already tracked: {item.path}. Rescan.')
            # A 7 TB first import must be incremental. Hash each small PAR group
            # only when ready to build it; never hash the ENTIRE drive up front.
            if old:
                affected.setdefault(old['set_id'], []).append(item)
            else:
                fresh.append((item.path, item.size))
        for item in deletions:
            old = conn.execute('SELECT set_id FROM files WHERE path=?', (item.path,)).fetchone()
            if not old or old['set_id'] != item.group or item.scan_mtime is not None:
                raise SafetyError(f'Deleted item no longer tracked: {item.path}. Rescan.')
            require_missing(root, item.path)
            affected.setdefault(old['set_id'], [])
        # Estimate hashing, PAR2 create/verify, and final source re-hash.
        # An existing set is re-read to validate unchanged members before updating.
        full_io = sum(x.size for x in additions)
        for sid, changed in affected.items():
            members = active_set_members(conn, sid)
            incoming = {x.path for x in changed}
            full_io += sum(m['size'] for m in members if m['path'] not in incoming
                           and m['path'] not in to_remove)
            resulting = (sum(m['size'] for m in members if m['path'] not in incoming
                             and m['path'] not in to_remove)
                         + sum(x.size for x in changed))
            full_io += 3 * resulting
        full_io += 3 * sum(x.size for x in additions if x.kind == 'NEW')
        meter = progresslib.WorkMeter(full_io, emit, 'Updating PAR2 protection')
        completed = 0
        checkpoint = root / META / 'last_apply_state.json'
        def write_checkpoint(state):
            # Atomic replace; diagnostic only, NEVER replay approvals automatically.
            tmp = checkpoint.with_name(f'checkpoint-{uuid.uuid4().hex}.tmp')
            try:
                tmp.write_text(json.dumps({'state': state, 'groups_committed': completed,
                             'updated_utc': timestamp(), 'requires_new_scan': True}, indent=2), encoding='utf-8')
                os.replace(tmp, checkpoint)
            except OSError as exc:
                emit('log', f'WARNING: could not save diagnostic checkpoint: {exc}')
        write_checkpoint('running')
        try:
            for sid, changed in affected.items():
                check_cancel(cancel)
                oldset = conn.execute('SELECT kind FROM sets WHERE id=?', (sid,)).fetchone()
                if oldset is None:
                    raise SafetyError(f'Old PAR group missing from inventory: {sid}')
                hashed = []
                for item in changed:
                    emit('status', f'Hashing approved modification: {item.path}')
                    meter.begin('Hashing approved modification', item.size)
                    hashed.append(approved_digest(root, item, cancel, meter))
                    meter.finish()
                make_set(root, conn, oldset['kind'], hashed, sid, to_remove,
                         opts, exe, cancel, emit, meter)
                completed += 1
                write_checkpoint('running')
            for kind, batch in group_new_items(fresh, opts):
                check_cancel(cancel)
                hashed = []
                for rel, _old_size in batch:
                    emit('status', f'Hashing new file: {rel}')
                    if conn.execute('SELECT 1 FROM files WHERE path=?', (rel,)).fetchone():
                        raise SafetyError(f'Already protected (rescan required): {rel}')
                    meter.begin('Hashing new file', _old_size)
                    hashed.append(approved_digest(root, approved[rel], cancel, meter))
                    meter.finish()
                # A file may have grown since Scan; prevent oversized small groups.
                if kind == 'small' and (sum(x[1] for x in hashed) > int(opts['group_mb']) * MIB
                                        or any(x[1] >= int(opts['small_mb']) * MIB for x in hashed)):
                    raise SafetyError('Files grew since Scan. Rescan before applying changes.')
                make_set(root, conn, kind, hashed, None, set(), opts, exe, cancel, emit, meter)
                completed += 1
                write_checkpoint('running')
        except BaseException:
            write_checkpoint('interrupted; scan again to continue safely')
            raise
        write_checkpoint('completed')
        snapshot_db(root, conn, emit)
        meter.done()
        return {'done': completed, 'files': len(additions), 'deleted': len(deletions)}


def snapshot_db(root: Path, conn: sqlite3.Connection, emit: Callable):
    """3 rotating SQLite snapshots; snapshots stay on this drive (not offsite backups)."""
    folder = metadata(root, 'snapshots')
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    target = folder / f'inventory_{stamp}.sqlite3'
    try:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            pending = Path(tmp.name)
        with closing(sqlite3.connect(pending)) as backup_conn:
            conn.backup(backup_conn, pages=256, sleep=0.1)
        if target.exists():
            raise FileExistsError(target)
        pending.rename(target)
    except (OSError, sqlite3.Error) as exc:
        raise SafetyError(f'Changes committed, but inventory snapshot failed: {exc}') from exc
    rotating = sorted(p for p in folder.iterdir() if re.fullmatch(
        r'inventory_\d{8}_\d{6}(?:_\d{6})?\.sqlite3', p.name))
    for old in rotating[:-3]:
        try:
            old.unlink()
        except OSError as ex:
            emit('log', f'Snapshot cleanup: {ex}')
    emit('log', 'Inventory snapshot saved')


@exclusive_archive
def crc_check(root: Path, cancel: threading.Event, emit: Callable) -> list[Item]:
    issues: list[Item] = []
    with db(root) as conn:
        identity = archive_identity(root)
        n = conn.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        if n == 0:
            raise SafetyError('No tracked files to verify. Run Scan and apply protection first.')
        bytes_to_check = conn.execute('SELECT COALESCE(SUM(size),0) FROM files').fetchone()[0]
        meter = progresslib.WorkMeter(bytes_to_check, emit, 'Checksum integrity check')
        ok = 0
        total = 0
        emit('log', f'Full integrity check for {n:,} protected files (reads every byte; no timestamp shortcuts)')
        for row in conn.execute('SELECT * FROM files ORDER BY path'):
            check_cancel(cancel)
            total += 1
            rel = row['path']
            meter.begin(f'Hashing {rel}', row['size'])
            try:
                size, mtime, sha, crc = digest(file_path(root, rel), cancel, meter.step)
                if sha != row['sha256'] or crc != row['crc32'] or size != row['size']:
                    issue = Item('CORRUPT', rel, size, row['set_id'],
                                 f'Expected SHA256 {row["sha256"][:16]}…; got {sha[:16]}…', True, archive=identity, observed_sha=sha)
                    issues.append(issue)
                    emit('issue', issue)
                else:
                    ok += 1
                    # Content identical; harmless timestamp metadata update is safe.
                    conn.execute('UPDATE files SET size=?,mtime_ns=?,verified_at=? WHERE path=?',
                                 (size, mtime, timestamp(), rel))
            except (OSError, SafetyError) as exc:
                issue = Item('UNREADABLE', rel, row['size'], row['set_id'], str(exc), False, archive=identity)
                if isinstance(exc, FileNotFoundError):
                    issue.kind = 'MISSING'
                    issue.selected = True
                issues.append(issue)
                emit('issue', issue)
            meter.finish()
            if total % 25 == 0 or total == n:
                emit('status', f'Integrity check: {total:,}/{n:,}; good {ok:,}; issues {len(issues):,}')
                if total % 250 == 0:
                    conn.commit()
        conn.commit()
        broken = conn.execute('''SELECT f.path FROM files f LEFT JOIN sets s ON f.set_id=s.id
                                 WHERE s.id IS NULL OR s.state<>'active' LIMIT 1''').fetchone()
        if broken:
            raise SafetyError(f'No active recovery set for {broken[0]}. Check inventory snapshots.')
        for rec in conn.execute("SELECT * FROM sets WHERE state='active'"):
            check_cancel(cancel)
            counts = conn.execute('SELECT COUNT(*),COALESCE(SUM(size),0) FROM files WHERE set_id=?',
                                  (rec['id'],)).fetchone()
            if tuple(counts) != (rec['file_count'], rec['total_bytes']) or not counts[0]:
                raise SafetyError(f'Inconsistent membership in set {rec["id"]}. Check inventory snapshots.')
            problem = recovery_problem(root, conn, rec, cancel)
            if problem:
                issue = Item('PAR_MISSING', f'[PAR set {rec["id"]}]', rec['total_bytes'], rec['id'],
                             problem, False, archive=identity)
                issues.append(issue)
                emit('issue', issue)
        record_event(conn, 'checksum', f'{total} checked; {len(issues)} issues')
        meter.done()
        emit('log', f'Checksum check finished: {ok:,} good files, {len(issues):,} issues')
        return issues


@exclusive_archive
def verify_all_par(root: Path, exe: str, cancel: threading.Event, emit: Callable, threads: dict | None = None) -> list[Item]:
    issues = []
    with db(root) as conn:
        identity = archive_identity(root)
        sets = conn.execute("SELECT * FROM sets WHERE state='active' ORDER BY created").fetchall()
        if not sets:
            raise SafetyError('No active recovery sets. Run Scan and apply protection first.')
        meter = progresslib.WorkMeter(sum(r['total_bytes'] for r in sets), emit, 'MultiPar recovery verification')
        for i, row in enumerate(sets, 1):
            check_cancel(cancel)
            emit('status', f'Checking PAR recovery set {i}/{len(sets)}')
            index = index_path(root, conn, row['id'])
            checked_members(root, conn, row['id'])
            if not row['total_bytes']:
                continue
            problem = recovery_problem(root, conn, row, cancel, full=True)
            if problem:
                status = 'PAR_VERIFY' if 'mismatch' in problem else 'PAR_MISSING'
                issue = Item(status, f'[PAR set {row["id"]}]', group=row['id'],
                             detail=problem, selected=False, archive=identity)
                issues.append(issue)
                emit('issue', issue)
                meter.begin('Missing recovery index', row['total_bytes'])
                meter.finish()
                continue
            nthreads = thread_count(row['kind'], threads)
            code = run_par(exe, ['v', f'/lc{nthreads}', f'/d{root}', '/uo', str(index)],
                           cancel, emit, meter, f'Verify PAR set {i}/{len(sets)}', row['total_bytes'])
            if code != 0:
                issue = Item('PAR_VERIFY', f'[PAR set {row["id"]}]', group=row['id'],
                             detail=f'MultiPar returned {code}; sources/parity need attention', selected=False, archive=identity)
                issues.append(issue)
                emit('issue', issue)
        meter.done()
    return issues


def list_orphan_par_dirs(root: Path) -> list[Path]:
    """Report retired or unknown PAR2 directories for manual review.

    Uncommitted directories can be useful for recovery after power failure.
    """
    par = metadata(root, 'par2')
    if not par.is_dir() or not (root / META / 'inventory.sqlite3').is_file():
        return []
    with db(root, initialize=False) as conn:
        ids = {r[0] for r in conn.execute("SELECT id FROM sets WHERE state='active'")}
    return sorted(p for p in par.iterdir() if p.is_dir() and p.name not in ids)


def multipar_can_attempt_repair(code: int) -> bool:
    """MultiPar verify returns bit flags, not Linux par2 numeric statuses."""
    # par2j documents 140 (128 | 8 | 4) as 'repair may be possible'.
    if code == 0:
        return True
    if code < 0 or code > 255 or code & (1 | 2 | 16) or not code & 4:
        return False
    if code & 8:
        return bool(code & 128)
    return bool(code & (32 | 64 | 128))


def multipar_repair_command_ok(code: int) -> bool:
    return code in (0, 16)


def copy_checked(source, dest, cancel, on_bytes=None):
    """Create exclusively. A failed copy can never replace an existing file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open('xb') as out:
        result = digest(source, cancel, on_bytes, sink=out)
        out.flush()
        os.fsync(out.fileno())
    return result


def require_observation(root, row, issue, cancel, dest=None, meter=None):
    rel = row['path']
    if issue and issue.kind == 'MISSING':
        require_missing(root, rel)
        return
    path = file_path(root, rel)
    expected = issue.observed_sha if issue else row['sha256']
    if not expected:
        raise SafetyError(f'No readable checksum for {rel}. Resolve read errors and run CRC again.')
    if issue and path.stat().st_nlink != 1:
        raise SafetyError(f'Repair would break a hard link for {rel}. Inspect manually.')
    if dest is not None:
        actual = copy_checked(path, dest, cancel, meter.step)
    else:
        actual = digest(path, cancel)
    if actual[2] != expected:
        raise SafetyError(f'File changed since checksum check: {rel}. Run CRC again.')


def require_baseline(path, row, cancel, meter):
    size, mtime, sha, crc = digest(path, cancel, meter.step)
    if (size, sha, crc) != (row['size'], row['sha256'], row['crc32']):
        raise SafetyError(f'Repair checksum mismatch for {row["path"]}. Check the group again.')
    return mtime


def install_repairs(root, stage, members, chosen, cancel, emit, meter):
    # Verify the entire set before changing any live path, including good siblings.
    for row in members:
        require_baseline(file_path(stage, row['path']), row, cancel, meter)
    originals = metadata(root, 'quarantine/' + uuid.uuid4().hex)
    for row in members:
        rel = row['path']
        issue = chosen.get(rel)
        if issue and issue.kind == 'CORRUPT':
            backup = originals.joinpath(*rel.split('/'))
            backup = backup.with_name(backup.name + '.1')
            copy_checked(file_path(root, rel), backup, cancel)
            if digest(backup, cancel)[2] != issue.observed_sha:
                raise SafetyError(f'Quarantine verification failed for {rel}. Run CRC again.')
            emit('log', f'Damaged original preserved in quarantine: {backup}')
    for row in members:
        require_observation(root, row, chosen.get(row['path']), cancel)
    check_cancel(cancel)
    for row in members:
        rel = row['path']
        if rel not in chosen:
            continue
        issue = chosen[rel]
        recovered = file_path(stage, rel)
        target = file_path(root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if issue.kind == 'MISSING':
            # No-clobber even if another program created this file after our check.
            if os.name == 'nt':
                recovered.rename(target)
            else:
                os.link(recovered, target)
        else:
            require_observation(root, row, issue, cancel)
            os.replace(recovered, target)
        emit('log', f'Installed verified repair for {rel}')
    return [(require_baseline(file_path(root, r['path']), r, cancel, meter),
             timestamp(), r['path']) for r in members]


def stage_repair(root, stage, members, chosen, rec, index, exe, cancel, emit, threads, meter):
    size = rec['total_bytes']
    meter.begin('Copying and checking group before repair', size)
    for row in members:
        check_cancel(cancel)
        rel = row['path']
        dest = file_path(stage, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        issue = chosen.get(rel)
        require_observation(root, row, issue, cancel, dest, meter)
        if not row['size'] and issue:
            dest.write_bytes(b'')
    meter.finish()
    if any(r['size'] and r['path'] in chosen for r in members):
        recovery_paths(root, index)  # Reject linked parity before invoking the engine.
        if not index.is_file():
            raise SafetyError('Missing PAR index')
        for mode, phase in [('v', 'Verifying staged files'), ('r', 'Repairing staged files')]:
            check_cancel(cancel)
            n = thread_count(rec['kind'], threads)
            args = [mode, f'/lc{n}', f'/d{stage}', '/uo', str(index)]
            code = run_par(exe, args, cancel, emit, meter, phase, size)
            ok = multipar_can_attempt_repair(code) if mode == 'v' else multipar_repair_command_ok(code)
            if not ok:
                raise SafetyError(f'PAR {mode} returned {code}. Recovery incomplete.')
    else:
        meter.begin('Restoring empty files from inventory', 2 * size)
        meter.finish()
    meter.begin('Checking staged and installed files', 2 * size)
    return install_repairs(root, stage, members, chosen, cancel, emit, meter)


@exclusive_archive
def repair_selected(root: Path, issues: list[Item], exe: str,
                    cancel: threading.Event, emit: Callable, threads: dict | None = None) -> list[Item]:
    """The PAR engine writes to disposable copies. Publish only approved, verified files."""
    chosen = collections.defaultdict(dict)
    damaged = [x for x in issues if x.kind in ('CORRUPT', 'MISSING', 'UNREADABLE')]
    require_origin(root, [x for x in damaged if x.selected])
    for item in damaged:
        if item.selected:
            if item.kind == 'UNREADABLE' or item.scan_mtime is not None:
                raise SafetyError('Run a full checksum check and resolve any read errors first.')
            chosen[item.group][item.path] = item
    for item in damaged:
        if item.group in chosen and not item.selected:
            raise SafetyError(f'Unchecked bad file in selected group: {item.path}')
    repaired = set()
    with db(root) as conn:
        records = {}
        for sid, approved in chosen.items():
            members = checked_members(root, conn, sid)
            if set(approved).difference(r['path'] for r in members):
                raise SafetyError('Stale repair selection. Run CRC again.')
            records[sid] = conn.execute('SELECT * FROM sets WHERE id=?', (sid,)).fetchone()
        meter = progresslib.WorkMeter(sum(5 * r['total_bytes'] for r in records.values()), emit, 'Repair')
        for sid, rec in records.items():
            check_cancel(cancel)
            members = checked_members(root, conn, sid)
            start = meter.completed
            try:
                # The working tree must be on the destination volume for atomic installation.
                with tempfile.TemporaryDirectory(prefix='repair-', dir=metadata(root)) as tmp:
                    updates = stage_repair(root, Path(tmp), members, chosen[sid], rec,
                                           index_path(root, conn, sid), exe, cancel, emit, threads, meter)
                with conn:
                    conn.executemany('UPDATE files SET mtime_ns=?,verified_at=? WHERE path=?', updates)
                    record_event(conn, 'repair', f'Repaired/verified set {sid}')
                repaired.add(sid)
                emit('log', f'REPAIRED and SHA256 verified all files in set {sid}')
            except (OSError, SafetyError) as exc:
                emit('log', f'REPAIR INCOMPLETE for {sid}. {exc} Check files and run CRC again.')
                meter.begin('Skipped remaining work', 5 * rec['total_bytes'] - (meter.completed - start))
            meter.finish()
        meter.done()
    return [x for x in issues if x.group not in repaired or x.kind.startswith('PAR_')]


@exclusive_archive
def rebuild_par(root: Path, issues: list[Item], opts: dict, exe: str,
                cancel: threading.Event, emit: Callable) -> dict:
    """Recreates missing/bad parity ONLY if every member matches approved SHA256.

    Retain the original baseline and retired parity.
    """
    groups = {x.group for x in issues if x.selected and x.kind.startswith('PAR_')}
    if not groups:
        return {'done': 0}
    require_origin(root, [x for x in issues if x.selected and x.group in groups])
    with db(root) as conn:
        for sid in groups:
            checked_members(root, conn, sid)
        sizes = {sid: conn.execute('SELECT total_bytes FROM sets WHERE id=?', (sid,)).fetchone()['total_bytes']
                 for sid in groups}
        meter = progresslib.WorkMeter(sum(4 * size for size in sizes.values()), emit, 'Rebuilding recovery data')
        n = 0
        for sid in sorted(groups):
            check_cancel(cancel)
            setrow = conn.execute("SELECT kind FROM sets WHERE id=? AND state='active'", (sid,)).fetchone()
            if setrow is None:
                raise SafetyError(f'Cannot rebuild: missing active set {sid}')
            emit('status', f'Rebuilding PAR set {sid}; checking baseline hashes first')
            make_set(root, conn, setrow['kind'], [], sid, set(), opts, exe, cancel, emit, meter)
            n += 1
        snapshot_db(root, conn, emit)
        meter.done()
        return {'done': n}




def selftest(exe: str, cancel: threading.Event, emit: Callable) -> dict:
    """Non-destructive real MultiPar compatibility test in temporary Windows directory."""
    opts = dict(small_pct=20, large_pct=10, small_mb=1, group_mb=16, max_files=16)
    with tempfile.TemporaryDirectory(prefix='ParityKeeper_Selftest_') as folder:
        root = Path(folder)
        rel = 'slovenské obrázky/žltý test.txt'
        src = file_path(root, rel)
        src.parent.mkdir(parents=True, exist_ok=True)
        expected = ('Žltý text + príloha\n' * 3000).encode('utf-8')
        src.write_bytes(expected)
        (src.parent / 'another text.txt').write_bytes(b'second file' * 1000)
        emit('log', 'SELF-TEST: Create a multi-file PAR set with Unicode filenames')
        changes = scan_changes(root, cancel, emit)
        apply_changes(root, changes, opts, exe, cancel, emit)
        problems = crc_check(root, cancel, emit)
        if problems:
            raise SafetyError(f'Self-test: healthy sources reported {len(problems)} issues')
        emit('log', 'SELF-TEST: Deliberately corrupt the test file, then repair it')
        src.write_bytes(b'CORRUPTED' * 1000)
        problems = crc_check(root, cancel, emit)
        if not any(x.kind == 'CORRUPT' and x.path == rel for x in problems):
            raise SafetyError('Self-test failed to detect deliberate corruption')
        remaining = repair_selected(root, problems, exe, cancel, emit)
        if remaining or src.read_bytes() != expected:
            raise SafetyError('Self-test: MultiPar did not correctly restore original bytes')
        if crc_check(root, cancel, emit):
            raise SafetyError('Self-test: integrity still damaged after repair')
        emit('log', 'SELF-TEST: Restore a missing file from the same group')
        src.unlink()
        missing = crc_check(root, cancel, emit)
        if not any(x.kind == 'MISSING' and x.path == rel for x in missing):
            raise SafetyError('Self-test failed to detect a missing file')
        if repair_selected(root, missing, exe, cancel, emit) or src.read_bytes() != expected:
            raise SafetyError('Self-test failed to recover a missing file')
        if verify_all_par(root, exe, cancel, emit) or crc_check(root, cancel, emit):
            raise SafetyError('Self-test failed final parity or checksum verification')
        emit('log', 'SELF-TEST PASSED: create / verify / UTF-8 / corruption / missing file / hash verify')
        return {'passed': True}


def compare_inventories(root_a: Path, root_b: Path, cancel: threading.Event,
                        emit: Callable) -> list[Item]:
    """Read-only comparison of last approved baselines on independently managed drives."""
    if root_a.resolve() == root_b.resolve():
        raise SafetyError('Choose two different folders/drives to compare.')
    for label, folder in [('primary', root_a), ('mirror', root_b)]:
        if not metadata(folder, 'inventory.sqlite3').is_file():
            raise SafetyError(f'No inventory in {label}: {folder}. Scan/protect that archive first.')
    with db(root_a, initialize=False) as a, db(root_b, initialize=False):
        a.execute('ATTACH DATABASE ? AS other', (metadata(root_b, 'inventory.sqlite3').as_uri() + '?mode=ro',))
        rows = a.execute('''SELECT a.path AS p1, b.path AS p2, a.sha256 AS h1, b.sha256 AS h2,
                       a.size AS s1, b.size AS s2
                       FROM main.files a LEFT JOIN other.files b ON a.path=b.path
                       WHERE b.path IS NULL OR a.sha256<>b.sha256 OR a.size<>b.size
                       UNION ALL
                       SELECT NULL AS p1, b.path AS p2, NULL AS h1, b.sha256 AS h2,
                       NULL AS s1, b.size AS s2
                       FROM other.files b LEFT JOIN main.files a ON a.path=b.path
                       WHERE a.path IS NULL''')
        diff = []
        for row in rows:
            check_cancel(cancel)
            if row['p1'] is None:
                diff.append(Item('ONLY MIRROR', row['p2'], row['s2'], detail='Absent from first inventory', selected=False))
            elif row['p2'] is None:
                diff.append(Item('ONLY PRIMARY', row['p1'], row['s1'], detail='Absent from mirror inventory', selected=False))
            else:
                diff.append(Item('DIFFERENT', row['p1'], row['s1'], detail='Stored SHA256/size differ', selected=False))
        emit('log', f'Baseline comparison: {len(diff):,} differences. No files were copied or modified.')
        return diff
