"""Backup and restore regressions exercised through both platform adapters."""
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from fake_cli import FakeCase, FAKE

base = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(base / 'src' if (base / 'src').is_dir() else base))
import engine as e

OPTIONS = dict(small_pct=12, large_pct=8, small_mb=1, group_mb=16, max_files=50)


class SafetyV13(FakeCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'data'
        self.root.mkdir()
        self.cancel = threading.Event()
        self.events = []
        self.args = (self.cancel, lambda k, v: self.events.append((k, v)))
        self.a = self.root / 'one'
        self.b = self.root / 'two'
        self.meta = self.root / e.META

    def scan(self):
        return e.scan_changes(self.root, *self.args)

    def apply(self, changes):
        return e.apply_changes(self.root, changes, OPTIONS, FAKE, *self.args)

    def check(self):
        return e.crc_check(self.root, *self.args)

    def repair(self, issues):
        return e.repair_selected(self.root, issues, FAKE, *self.args)

    def protect(self):
        self.a.write_bytes(b'original')
        self.b.write_bytes(b'other')
        self.apply(self.scan())

    def damaged(self):
        self.protect()
        self.a.write_bytes(b'damaged')
        return self.check()

    def test_sibling_edit_after_crc_is_never_overwritten(self):
        issues = self.damaged()
        self.b.write_bytes(b'my new revision')
        with patch.object(e, 'run_par', side_effect=AssertionError):
            self.assertEqual(self.repair(issues), issues)
        self.assertEqual(self.b.read_bytes(), b'my new revision')
        self.assertEqual(self.a.read_bytes(), b'damaged')

    def test_selected_file_changed_since_crc_even_if_size_and_time_match(self):
        issues = self.damaged()
        st = self.a.stat()
        self.a.write_bytes(b'an edit')
        os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertTrue(self.repair(issues))
        self.assertEqual(self.a.read_bytes(), b'an edit')

    def test_corrupt_output_cannot_replace_live_files_even_on_zero_exit(self):
        issues = self.damaged()
        with patch.object(e, 'run_par', return_value=0):
            self.assertTrue(self.repair(issues))
        self.assertEqual(self.a.read_bytes(), b'damaged')

    def test_repair_interrupted_in_engine_preserves_original(self):
        issues = self.damaged()
        with patch.object(e, 'run_par', side_effect=[0, e.Cancelled()]):
            with self.assertRaises(e.Cancelled):
                self.repair(issues)
        self.assertEqual(self.a.read_bytes(), b'damaged')

    def test_failed_quarantine_keeps_source_and_issue(self):
        issues = self.damaged()
        copy = e.copy_checked

        def fail(src, dest, *args):
            if 'quarantine' in dest.parts:
                raise OSError('disk full')
            return copy(src, dest, *args)

        with patch.object(e, 'copy_checked', fail):
            self.assertEqual(self.repair(issues), issues)
        self.assertEqual(self.a.read_bytes(), b'damaged')

    def test_two_repairs_keep_both_originals_and_numbered_siblings(self):
        issues = self.damaged()
        sibling = self.root / 'one.1'
        sibling.write_bytes(b'my file')
        self.assertFalse(self.repair(issues))
        self.a.write_bytes(b'damaged again')
        self.assertFalse(self.repair(self.check()))
        self.assertEqual(sibling.read_bytes(), b'my file')
        copies = (self.meta / 'quarantine').rglob('one.1')
        self.assertEqual({p.read_bytes() for p in copies}, {b'damaged', b'damaged again'})

    def test_file_reappears_while_repair_is_running(self):
        self.protect()
        self.a.unlink()
        issues = self.check()
        run = e.run_par

        def reappear(exe, args, *rest, **kw):
            code = run(exe, args, *rest, **kw)
            if args[0] == 'r':
                self.a.write_bytes(b'new')
            return code

        with patch.object(e, 'run_par', reappear):
            self.assertTrue(self.repair(issues))
        self.assertEqual(self.a.read_bytes(), b'new')

    def test_deleted_directory_restored(self):
        self.a = self.root / 'dir' / 'one'
        self.a.parent.mkdir()
        self.protect()
        self.a.unlink()
        self.a.parent.rmdir()
        self.assertFalse(self.repair(self.check()))
        self.assertEqual(self.a.read_bytes(), b'original')

    def test_empty_files_tracked_and_recovered_without_par(self):
        self.a.touch()
        with patch.object(e, 'run_par', side_effect=AssertionError):
            self.apply(self.scan())
            self.assertEqual(self.check(), [])
            self.a.unlink()
            self.assertFalse(self.repair(self.check()))
            self.assertEqual(self.a.read_bytes(), b'')

    def test_selection_cannot_move_to_mirror(self):
        self.a.write_bytes(b'primary')
        changes = self.scan()
        mirror = self.root.parent / 'mirror'
        mirror.mkdir()
        (mirror / 'one').write_bytes(b'mirror')
        e.scan_changes(mirror, *self.args)
        with self.assertRaisesRegex(e.SafetyError, 'different archive'):
            e.apply_changes(mirror, changes, OPTIONS, FAKE, *self.args)

    def test_stale_scan_cannot_bless_new_content(self):
        self.a.write_bytes(b'new')
        changes = self.scan()
        self.a.write_bytes(b'unreviewed edit')
        with self.assertRaisesRegex(e.SafetyError, 'Changed since scan'):
            self.apply(changes)
        self.assertEqual(self.scan()[0].kind, 'NEW')

    def test_reappeared_deletion_aborts_at_commit(self):
        self.protect()
        self.a.unlink()
        changes = self.scan()
        changes[0].selected = True
        run = e.run_par

        def reappear(*args, **kw):
            code = run(*args, **kw)
            self.a.write_bytes(b'original')
            return code

        with patch.object(e, 'run_par', reappear):
            with self.assertRaisesRegex(e.SafetyError, 'reappeared'):
                self.apply(changes)
        self.assertFalse(self.check())

    def test_retired_recovery_and_migration_snapshots_survive(self):
        self.protect()
        index = next(self.meta.rglob('data.par2'))
        marker = self.meta / 'snapshots' / 'inventory_before_case_migration_01.sqlite3'
        marker.write_bytes(b'example')
        self.a.write_bytes(b'approved change')
        changes = self.scan()
        changes[0].selected = True
        self.apply(changes)
        with self.assertRaises(e.SafetyError):
            self.apply(changes)
        self.assertTrue(index.exists())
        self.assertIn(index.parent.resolve(), e.list_orphan_par_dirs(self.root))
        with e.db(self.root) as db:
            for _ in range(4):
                e.snapshot_db(self.root, db, self.args[1])
        self.assertEqual(marker.read_bytes(), b'example')
        self.assertEqual(len(list(marker.parent.glob('inventory_*.sqlite3'))), 4)

    def test_bad_volume_hash_detected_despite_healthy_sources(self):
        self.protect()
        volume = next(self.meta.rglob('*.vol*.par2'))
        volume.write_bytes(b'x' * volume.stat().st_size)
        self.assertFalse(self.check())
        issues = e.verify_all_par(self.root, FAKE, *self.args)
        self.assertIn('checksum mismatch', issues[0].detail)
        issues[0].selected = True
        e.rebuild_par(self.root, issues, OPTIONS, FAKE, *self.args)
        self.assertFalse(e.verify_all_par(self.root, FAKE, *self.args))

    def test_one_missing_volume_detected_while_another_remains(self):
        self.protect()
        volume = next(self.meta.rglob('*.vol*.par2'))
        volume.rename(volume.with_name('data.vol999+1.par2'))
        self.assertEqual(self.check()[0].kind, 'PAR_MISSING')

    def test_missing_inventory_cannot_be_reinitialized_over_parity(self):
        self.protect()
        db = self.meta / 'inventory.sqlite3'
        db.rename(self.meta / 'old.sqlite3')
        with self.assertRaises(e.SafetyError):
            self.scan()
        self.assertFalse(db.exists())

    def test_read_only_inspection_rejects_writes(self):
        self.scan()
        with e.db(self.root, initialize=False) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('DELETE FROM files')
        with self.assertRaises(e.SafetyError):
            self.check()

    def test_wrong_par_index_cannot_be_used(self):
        issues = self.damaged()
        with e.db(self.root) as db:
            db.execute("UPDATE sets SET index_rel='.paritykeeper/par2/other/data.par2'")
        with self.assertRaises(e.SafetyError):
            self.repair(issues)
        self.assertEqual(self.a.read_bytes(), b'damaged')

    def test_partial_inventory_is_not_reported_as_healthy(self):
        self.protect()
        with e.db(self.root) as db:
            db.execute("DELETE FROM files WHERE path='two'")
        with self.assertRaisesRegex(e.SafetyError, 'membership'):
            self.check()

    def test_checkpoint_retains_only_successful_batches(self):
        self.a.write_bytes(b'a')
        self.b.write_bytes(b'b')
        run = e.run_par

        def interrupt(exe, args, *rest, **kw):
            if args[0] == 'c' and any(k == 'log' and str(v).startswith('COMMITTED') for k,v in self.events):
                raise e.Cancelled()
            return run(exe, args, *rest, **kw)

        with patch.object(e, 'run_par', interrupt):
            with self.assertRaises(e.Cancelled):
                e.apply_changes(self.root, self.scan(), dict(OPTIONS, max_files=1), FAKE, *self.args)
        self.assertEqual([i.path for i in self.scan()], ['two'])

    @unittest.skipIf(os.name == 'nt', 'POSIX filename semantics')
    def test_ambiguous_names_do_not_change_scan_targets(self):
        for name in ('a\\b', 'a*', 'a?'):
            p = self.root / name
            p.touch()
            with self.assertRaises(e.SafetyError):
                self.scan()
            p.unlink()

    @unittest.skipIf(os.name == 'nt', 'POSIX symlinks')
    def test_linked_metadata_rejected_before_lock(self):
        outside = self.root.parent / 'elsewhere'
        outside.mkdir()
        self.meta.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(e.SafetyError):
            self.scan()
        self.assertFalse(list(outside.iterdir()))
