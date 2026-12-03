import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from labelimg.annotations.infrastructure.storage import MISSING_FINGERPRINT, fingerprint_path
from labelimg.annotations.application.workspace import AnnotationWorkspace
from labelimg.files.application.operations import SystemTrashAdapter
from labelimg.files.application.transaction import FileOperationTransaction
from labelimg.files.application.recovery import FileRecoveryCenter, FileRecoveryConflict, FileRecoveryError, RecoveryStatus
from labelimg.platform.recovery import TrashIdentity, TrashedResource


class _Editing:
    @property
    def image_keys(self):
        return ()

    def has_image(self, _image_key):
        return False

    def dirty_views(self):
        return ()


class _Scene:
    def forget_image(self, _image_key):
        pass


class _Persistence:
    conflicts = {}

    def release(self, _view):
        pass

    def track(self, _view):
        pass

    def resource_keys_for(self, _view):
        return ()

    def replace_conflicts(self, _conflicts):
        pass


class _ReviewTransaction:
    def recover(self, _changes):
        raise AssertionError("review recovery was not expected")


def file_transaction(
    directory,
    center,
    trash,
    *,
    editing=None,
    persistence=None,
    review_transaction=None,
):
    return FileOperationTransaction(
        AnnotationWorkspace(save_dir=directory),
        editing or _Editing(),
        _Scene(),
        persistence or _Persistence(),
        review_transaction or _ReviewTransaction(),
        trash,
        recovery_center=center,
    )


class FakeTrashAdapter:
    def __init__(self, directory):
        self.directory = directory
        self.tokens = {}

    def move(self, path):
        token = str(len(self.tokens) + 1)
        destination = os.path.join(self.directory, token)
        shutil.move(path, destination)
        identity = TrashIdentity("fake", token, path)
        self.tokens[token] = destination
        return identity

    def exists(self, identity):
        return os.path.exists(self.tokens.get(identity.token, ""))

    def restore(self, identity, destination):
        shutil.move(self.tokens[identity.token], destination)


class FailSecondRestoreOnce(FakeTrashAdapter):
    def __init__(self, directory):
        super().__init__(directory)
        self.restore_calls = 0

    def restore(self, identity, destination):
        self.restore_calls += 1
        if self.restore_calls == 2:
            raise RuntimeError("restore failed once")
        super().restore(identity, destination)


class FileRecoveryCenterTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "requires Windows path semantics")
    def test_clear_annotations_on_network_drive_and_recover_exact_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            share = Path(root, "share")
            share.mkdir()
            image = share / "吊弦.png"
            annotation = image.with_suffix(".xml")
            image.write_bytes(b"image")
            content = b"<annotation><object><name>original</name></object></annotation>"
            annotation.write_bytes(content)
            center = FileRecoveryCenter()
            transaction = file_transaction(str(share), center, SystemTrashAdapter())

            bin_file = Path(root, "recycled")

            def recycle(path):
                staged = Path(path)
                self.assertFalse(staged.is_relative_to(share))
                self.assertTrue(annotation.exists())
                self.assertEqual(staged.name, annotation.name)
                staged.rename(bin_file)
                return b"local-recycle-pidl"

            def restore(_pidl, path):
                bin_file.rename(path)

            with (
                mock.patch.dict(os.environ, LOCALAPPDATA=root),
                mock.patch("labelimg.platform.trash.is_network_path", side_effect=lambda path: Path(path).is_relative_to(share)),
                mock.patch("labelimg.platform.trash._delete_to_recycle_bin_raw", side_effect=recycle) as windows_recycle,
                mock.patch("labelimg.platform.trash.recycle_item_exists", side_effect=lambda _pidl: bin_file.is_file()),
                mock.patch("labelimg.platform.trash.restore_recycle_item", side_effect=restore) as windows_restore,
            ):
                outcome = transaction.execute("clear", (str(image),))

                self.assertEqual(
                    outcome.file_result.succeeded_images, [str(image)],
                    outcome.file_result.failures,
                )
                self.assertFalse(annotation.exists())
                self.assertEqual(image.read_bytes(), b"image")
                self.assertEqual(outcome.recovery_entry.status, RecoveryStatus.RECOVERABLE)
                token = outcome.recovery_entry.payload[0].identity.token
                self.assertFalse(token.staged_path.exists())
                self.assertEqual(bin_file.read_bytes(), content)
                self.assertEqual((token.staged_path.parent.parent / "original-path.txt").read_text(encoding="utf-8"), str(annotation))
                annotation.write_bytes(b"new annotation")
                with self.assertRaises(FileRecoveryConflict):
                    transaction.recover(outcome.recovery_entry.entry_id)
                self.assertEqual(annotation.read_bytes(), b"new annotation")
                annotation.unlink()
                rename = os.rename

                def unavailable_destination(source, target, *args, **kwargs):
                    if Path(target) == annotation:
                        raise PermissionError("share unavailable")
                    return rename(source, target, *args, **kwargs)

                with mock.patch("labelimg.platform.trash.os.rename", side_effect=unavailable_destination):
                    with self.assertRaisesRegex(FileRecoveryError, "share unavailable"):
                        transaction.recover(outcome.recovery_entry.entry_id)
                self.assertEqual(token.staged_path.read_bytes(), content)
                self.assertFalse(annotation.exists())
                transaction.recover(outcome.recovery_entry.entry_id)
                windows_recycle.assert_called_once()
                windows_restore.assert_called_once()

            self.assertEqual(annotation.read_bytes(), content)
            self.assertEqual(set(share.iterdir()), {image, annotation})
            self.assertFalse(token.staged_path.parent.parent.exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows path semantics")
    def test_failed_local_recycling_keeps_the_network_annotation(self):
        with tempfile.TemporaryDirectory() as root:
            share = Path(root, "share")
            share.mkdir()
            image = share / "image.png"
            annotation = image.with_suffix(".xml")
            image.write_bytes(b"image")
            annotation.write_bytes(b"<annotation/>")
            transaction = file_transaction(str(share), FileRecoveryCenter(), SystemTrashAdapter())

            with (
                mock.patch.dict(os.environ, LOCALAPPDATA=root),
                mock.patch("labelimg.platform.trash.is_network_path", side_effect=lambda path: Path(path).is_relative_to(share)),
                mock.patch("labelimg.platform.trash._delete_to_recycle_bin_raw", side_effect=OSError("local Recycle Bin unavailable")),
                mock.patch("labelimg.platform.trash._mark_network_file_for_deletion") as mark_for_deletion,
            ):
                outcome = transaction.execute("clear", (str(image),))
                mark_for_deletion.assert_not_called()

            self.assertEqual(outcome.file_result.failed_images, [str(image)])
            self.assertIn("local Recycle Bin unavailable", outcome.file_result.failures[0].reason)
            self.assertIsNone(outcome.recovery_entry)
            self.assertEqual(annotation.read_bytes(), b"<annotation/>")
            self.assertEqual(set(share.iterdir()), {image, annotation})

    def test_review_recovery_dispatches_without_a_window_context(self):
        with tempfile.TemporaryDirectory() as directory:
            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            center = FileRecoveryCenter()
            entry = center.record_review(("change",))

            class ReviewTransaction:
                def __init__(self):
                    self.changes = None

                def recover(self, changes):
                    self.changes = tuple(changes)
                    return "review-result"

            review = ReviewTransaction()
            transaction = file_transaction(
                directory,
                center,
                FakeTrashAdapter(trash_dir),
                review_transaction=review,
            )

            outcome = transaction.recover(entry.entry_id)

            self.assertEqual(review.changes, ("change",))
            self.assertEqual(outcome.review_result, "review-result")
            self.assertEqual(entry.status, RecoveryStatus.RESTORED)

    def test_clear_recovery_is_blocked_by_dirty_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "labels.xml")
            view = SimpleNamespace(image_key="image.png")

            class DirtyEditing(_Editing):
                def dirty_views(self):
                    return (view,)

            class DirtyPersistence(_Persistence):
                def resource_keys_for(self, _view):
                    return (os.path.normcase(os.path.abspath(path)),)

            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            trash = FakeTrashAdapter(trash_dir)
            center = FileRecoveryCenter()
            entry = center.record_trash_operation(
                "clear",
                (
                    TrashedResource(
                        path,
                        TrashIdentity("fake", "missing", path),
                    ),
                ),
                target_count=1,
            )
            transaction = file_transaction(
                directory,
                center,
                trash,
                editing=DirtyEditing(),
                persistence=DirtyPersistence(),
            )

            with self.assertRaisesRegex(
                FileRecoveryConflict,
                "Unsaved annotation content",
            ):
                transaction.recover(entry.entry_id)

            self.assertEqual(entry.status, RecoveryStatus.CONFLICT)

    def test_committed_recovery_ignores_backup_cleanup_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            path = os.path.join(directory, "labels.xml")
            with open(path, "wb") as output:
                output.write(b"old")
            adapter = FakeTrashAdapter(trash_dir)
            identity = adapter.move(path)
            with open(path, "wb") as output:
                output.write(b"empty")
            center = FileRecoveryCenter()
            entry = center.record_trash_operation(
                "clear",
                (
                    TrashedResource(
                        path,
                        identity,
                        fingerprint_path(path),
                    ),
                ),
                1,
            )
            transaction = file_transaction(directory, center, adapter)
            real_remove = os.remove

            def fail_backup_cleanup(candidate):
                if ".labelimg-recovery-" in candidate:
                    raise PermissionError("locked backup")
                return real_remove(candidate)

            with mock.patch(
                "labelimg.files.application.transaction.os.remove",
                fail_backup_cleanup,
            ):
                transaction.recover(entry.entry_id)

            with open(path, "rb") as source:
                self.assertEqual(source.read(), b"old")
            self.assertEqual(entry.status, RecoveryStatus.RESTORED)

    def test_delete_recovery_is_strict_and_cannot_run_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            path = os.path.join(directory, "image.png")
            with open(path, "wb") as image:
                image.write(b"image")
            trash = FakeTrashAdapter(trash_dir)
            identity = trash.move(path)
            center = FileRecoveryCenter()
            entry = center.record_trash_operation(
                "delete",
                (
                    TrashedResource(
                        path,
                        identity,
                        MISSING_FINGERPRINT,
                    ),
                ),
                target_count=1,
            )
            transaction = file_transaction(directory, center, trash)

            transaction.recover(entry.entry_id)

            self.assertTrue(os.path.isfile(path))
            self.assertEqual(entry.status, RecoveryStatus.RESTORED)
            with self.assertRaises(Exception):
                transaction.recover(entry.entry_id)

    def test_collision_blocks_the_whole_entry_before_any_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            paths = [
                os.path.join(directory, name)
                for name in ("a.png", "b.png")
            ]
            trash = FakeTrashAdapter(trash_dir)
            resources = []
            for path in paths:
                with open(path, "wb") as image:
                    image.write(path.encode())
                identity = trash.move(path)
                resources.append(
                    TrashedResource(path, identity)
                )
            with open(paths[1], "wb") as collision:
                collision.write(b"new")
            center = FileRecoveryCenter()
            entry = center.record_trash_operation(
                "delete",
                resources,
                target_count=2,
            )
            transaction = file_transaction(directory, center, trash)

            with self.assertRaises(FileRecoveryConflict):
                transaction.recover(entry.entry_id)

            self.assertFalse(os.path.exists(paths[0]))
            self.assertEqual(entry.status, RecoveryStatus.CONFLICT)

            os.remove(paths[1])
            transaction.recover(entry.entry_id)
            self.assertTrue(all(os.path.isfile(path) for path in paths))
            self.assertEqual(entry.status, RecoveryStatus.RESTORED)

    def test_only_the_newest_twenty_entries_are_retained(self):
        center = FileRecoveryCenter()
        for index in range(21):
            center.record_rename({str(index): str(index + 1)})

        self.assertEqual(len(center.entries), 20)
        self.assertEqual(center.entries[0].payload, (("20", "21"),))
        self.assertEqual(center.entries[-1].payload, (("1", "2"),))

    def test_failed_recovery_rolls_back_with_retryable_new_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            trash_dir = os.path.join(directory, "trash")
            os.makedirs(trash_dir)
            trash = FailSecondRestoreOnce(trash_dir)
            resources = []
            paths = [
                os.path.join(directory, name)
                for name in ("a.png", "b.png")
            ]
            for path in paths:
                with open(path, "wb") as output:
                    output.write(path.encode())
                resources.append(
                    TrashedResource(path, trash.move(path))
                )
            center = FileRecoveryCenter()
            entry = center.record_trash_operation(
                "delete", resources, target_count=2
            )
            transaction = file_transaction(directory, center, trash)

            with self.assertRaises(Exception):
                transaction.recover(entry.entry_id)
            self.assertFalse(any(os.path.exists(path) for path in paths))

            transaction.recover(entry.entry_id)
            self.assertTrue(all(os.path.isfile(path) for path in paths))


if __name__ == "__main__":
    unittest.main()
