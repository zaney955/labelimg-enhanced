import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from xml.etree import ElementTree

from PyQt5.QtGui import QColor, QImage

from labelimg.annotations.application.workspace import AnnotationWorkspace
from labelimg.files.application.transaction import FileOperationTransaction
from labelimg.files.application.operations import (
    AnnotationFileService,
    FileOperationError,
    SynchronizedRenamer,
)


class _NoEditing:
    @property
    def image_keys(self):
        return ()

    def has_image(self, _image_key):
        return False

    def dirty_views(self):
        return ()


class _NoScene:
    def forget_image(self, _image_key):
        pass


class _NoPersistence:
    conflicts = {}


class _NoReviewTransaction:
    pass


class FakeTrash:
    def __init__(self, directory):
        self.directory = directory
        self.paths = []

    def __call__(self, path):
        destination = os.path.join(
            self.directory,
            "%03d-%s" % (len(self.paths), os.path.basename(path)),
        )
        shutil.move(path, destination)
        self.paths.append(destination)
        return destination

    def restore(self, identity, destination):
        shutil.move(identity.token, destination)

    def move(self, path):
        return self(path)

    @staticmethod
    def exists(identity):
        return os.path.lexists(identity.token)


def save_image(path, color):
    image = QImage(20, 20, QImage.Format_RGB32)
    image.fill(QColor(color))
    if not image.save(path):
        raise AssertionError("could not save test image")


def write_xml(path, image_path):
    root = ElementTree.Element("annotation")
    ElementTree.SubElement(root, "filename").text = os.path.basename(
        image_path
    )
    ElementTree.SubElement(root, "path").text = image_path
    ElementTree.ElementTree(root).write(
        path,
        encoding="utf-8",
        xml_declaration=True,
    )


class FileOperationsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = self.temporary.name
        self.images = os.path.join(self.root, "images")
        self.annotations = os.path.join(self.root, "annotations")
        self.trash_directory = os.path.join(self.root, "trash")
        os.makedirs(self.images)
        os.makedirs(self.annotations)
        os.makedirs(self.trash_directory)
        self.trash = FakeTrash(self.trash_directory)

    def tearDown(self):
        self.temporary.cleanup()

    def test_associated_resources_include_both_locations_and_shared_files(self):
        first = os.path.join(self.images, "first.png")
        second = os.path.join(self.images, "second.png")
        third = os.path.join(self.images, "third.png")
        for path, color in (
            (first, "white"),
            (second, "black"),
            (third, "red"),
        ):
            save_image(path, color)

        first_xml = os.path.join(self.images, "first.xml")
        write_xml(first_xml, first)
        second_yolo = os.path.join(self.annotations, "second.txt")
        with open(second_yolo, "w", encoding="utf8") as output:
            output.write("0 0.5 0.5 0.2 0.2\n")
        classes = os.path.join(self.annotations, "classes.txt")
        with open(classes, "w", encoding="utf8") as output:
            output.write("object\n")
        shared = os.path.join(self.annotations, "annotations.json")
        with open(shared, "w", encoding="utf8") as output:
            json.dump(
                [
                    {"image": "first.png", "annotations": []},
                    {"image": "second.png", "annotations": []},
                    {"image": "unselected.png", "annotations": []},
                ],
                output,
            )
        unrelated = os.path.join(self.annotations, "unrelated.json")
        with open(unrelated, "w", encoding="utf8") as output:
            json.dump(
                [{"image": "other.png", "annotations": []}],
                output,
            )

        selection = AnnotationFileService(
            save_dir=self.annotations
        ).associated_annotation_resources((first, second, third))

        self.assertEqual(
            selection.resources,
            (first_xml, shared, second_yolo, classes),
        )
        self.assertEqual(selection.images_without_resources, (third,))

    def test_clear_shared_create_ml_preserves_other_record_and_backup(self):
        first = os.path.join(self.images, "first.png")
        second = os.path.join(self.images, "second.png")
        save_image(first, "white")
        save_image(second, "black")
        collection = os.path.join(self.images, "first.json")
        original = [
            {"image": "first.png", "annotations": []},
            {"image": "second.png", "annotations": []},
        ]
        with open(collection, "w", encoding="utf8") as target:
            json.dump(original, target)

        result = AnnotationFileService(
            trash=self.trash
        ).clear_annotations([first])

        self.assertEqual(result.failed_images, [])
        with open(collection, "r", encoding="utf8") as source:
            self.assertEqual(
                json.load(source),
                [{"image": "second.png", "annotations": []}],
            )
        self.assertEqual(len(self.trash.paths), 1)
        with open(self.trash.paths[0], "r", encoding="utf8") as source:
            self.assertEqual(json.load(source), original)

    def test_clear_two_records_in_one_collection_has_one_recoverable_resource(self):
        first = os.path.join(self.images, "first.png")
        second = os.path.join(self.images, "second.png")
        save_image(first, "white")
        save_image(second, "black")
        collection = os.path.join(self.images, "annotations.json")
        original = [
            {"image": "first.png", "annotations": []},
            {"image": "second.png", "annotations": []},
        ]
        with open(collection, "w", encoding="utf8") as output:
            json.dump(original, output)

        transaction = FileOperationTransaction(
            AnnotationWorkspace(),
            _NoEditing(),
            _NoScene(),
            _NoPersistence(),
            _NoReviewTransaction(),
            self.trash,
        )
        outcome = transaction.execute("clear", (first, second))
        result = outcome.file_result

        self.assertEqual(result.failed_images, [])
        self.assertEqual(len(result.trashed_resources), 1)
        transaction.recover(outcome.recovery_entry.entry_id)
        with open(collection, "r", encoding="utf8") as source:
            self.assertEqual(json.load(source), original)

    def test_delete_clears_annotations_from_both_locations(self):
        image_path = os.path.join(self.images, "sample.png")
        save_image(image_path, "white")
        expected = [image_path]
        for directory in (self.images, self.annotations):
            for extension in (".xml", ".txt"):
                path = os.path.join(directory, "sample" + extension)
                with open(path, "w", encoding="utf8") as target:
                    target.write("annotation")
                expected.append(path)
            json_path = os.path.join(directory, "sample.json")
            with open(json_path, "w", encoding="utf8") as target:
                json.dump(
                    [{"image": "sample.png", "annotations": []}],
                    target,
                )
            expected.append(json_path)

        result = AnnotationFileService(
            save_dir=self.annotations,
            trash=self.trash,
        ).delete_images([image_path])

        self.assertEqual(result.failed_images, [])
        self.assertEqual(len(self.trash.paths), len(expected))
        for path in expected:
            self.assertFalse(os.path.exists(path))

    def test_cleanup_failure_after_rename_does_not_destroy_committed_xml(self):
        root = Path(self.images)
        mapping = {root / f"{n}.jpg": root / f"new-{n}.jpg" for n in ("a", "b")}
        for path in mapping:
            save_image(str(path), "white")
            write_xml(str(path.with_suffix(".xml")), str(path))
        remove = os.remove

        def busy(path):
            if ".b.xml.labelimg-rename-" in str(path):
                raise PermissionError("test busy")
            remove(path)

        with patch("os.remove", side_effect=busy), self.assertLogs(level="WARNING"):
            SynchronizedRenamer().rename(mapping)
        for target in mapping.values():
            self.assertTrue(target.is_file())
            self.assertEqual(ElementTree.parse(target.with_suffix(".xml")).findtext("filename"), target.name)

    def test_rename_preserves_rewritten_xml_if_rollback_backup_disappears(self):
        target = Path(self.annotations) / "new.xml"
        target.write_bytes(b"rewritten")
        original = str(target.with_name("old.xml"))
        failures = SynchronizedRenamer._rollback(
            {original: original + ".missing"}, [str(target)], {},
        )
        self.assertTrue(failures)
        self.assertIn(b"rewritten", [path.read_bytes() for path in target.parent.iterdir()])

    def test_rename_and_clear_never_take_class_tables(self):
        root = Path(self.images)
        classes = root / "classes.txt"
        classes.write_text("cat")
        source = root / "classes.jpg"
        save_image(str(source), "white")
        AnnotationFileService(trash=self.trash).clear_annotations([source])
        self.assertTrue(classes.is_file())
        SynchronizedRenamer().rename({source: root / "first.jpg"})
        self.assertEqual(classes.read_text(), "cat")
        self.assertFalse((root / "first.txt").exists())

    def test_delete_ambiguous_stem_leaves_both_images_and_xml_intact(self):
        root = Path(self.images)
        for name in ("sample.png", "sample.jpg"):
            save_image(str(root / name), "white")
        write_xml(str(root / "sample.xml"), str(root / "sample.png"))
        result = AnnotationFileService(trash=self.trash).delete_images([root / "sample.jpg"])
        self.assertTrue(result.failed_images)
        self.assertFalse(self.trash.paths)

    def test_legacy_flat_conflict_blocks_copy_clear_and_rename_before_any_changes(self):
        root, labels = Path(self.images), Path(self.annotations)
        first, second = root / "train/a.jpg", root / "val/a.png"
        for path in (first, second):
            path.parent.mkdir()
            save_image(str(path), "white")
        local = first.with_suffix(".xml")
        write_xml(str(local), str(first))
        flat = labels / "a.xml"
        write_xml(str(flat), str(second))
        service = AnnotationFileService(save_dir=labels, image_dir=root, trash=self.trash)
        with self.assertRaisesRegex(FileOperationError, "a.png"):
            service.associated_annotation_resources([first])
        self.assertTrue(service.clear_annotations([first]).failed_images)
        with self.assertRaisesRegex(FileOperationError, "a.png"):
            SynchronizedRenamer(save_dir=labels, image_dir=root).rename({first: first.with_name("b.jpg")})
        self.assertFalse(self.trash.paths)
        self.assertTrue(all(path.exists() for path in (first, second, flat, local)))

    def test_renaming_an_annotation_to_a_class_table_is_rejected(self):
        image = Path(self.images) / "a.jpg"
        save_image(str(image), "white")
        image.with_suffix(".txt").write_text("0 .5 .5 .1 .1")
        with self.assertRaises(FileOperationError):
            SynchronizedRenamer().rename({image: image.with_name("predefined_classes.jpg")})
        self.assertTrue(image.exists())
        self.assertTrue(image.with_suffix(".txt").exists())

    def test_synchronized_rename_updates_all_annotation_formats(self):
        source = os.path.join(self.images, "cat.png")
        target = os.path.join(self.images, "Cat-renamed.png")
        save_image(source, "white")
        xml_path = os.path.join(self.images, "cat.xml")
        write_xml(xml_path, source)
        text_path = os.path.join(self.annotations, "cat.txt")
        with open(text_path, "w", encoding="utf8") as target_file:
            target_file.write("0 0.5 0.5 1 1")
        json_path = os.path.join(self.annotations, "cat.json")
        with open(json_path, "w", encoding="utf8") as target_file:
            json.dump(
                [{"image": "cat.png", "annotations": []}],
                target_file,
            )

        SynchronizedRenamer(
            save_dir=self.annotations
        ).rename({source: target})

        self.assertTrue(os.path.isfile(target))
        self.assertFalse(os.path.exists(source))
        renamed_xml = os.path.join(self.images, "Cat-renamed.xml")
        root = ElementTree.parse(renamed_xml).getroot()
        self.assertEqual(root.findtext("filename"), "Cat-renamed.png")
        self.assertEqual(
            root.findtext("path"),
            os.path.abspath(target),
        )
        self.assertTrue(os.path.isfile(
            os.path.join(self.annotations, "Cat-renamed.txt")
        ))
        renamed_json = os.path.join(
            self.annotations,
            "Cat-renamed.json",
        )
        with open(renamed_json, "r", encoding="utf8") as source_file:
            self.assertEqual(
                json.load(source_file)[0]["image"],
                "Cat-renamed.png",
            )

    def test_batch_rename_refuses_two_new_images_with_one_xml_destination(self):
        root = Path(self.images)
        mapping = {root / "a.jpg": root / "new.jpg", root / "b.png": root / "new.png"}
        for path in mapping:
            save_image(str(path), "white")
            write_xml(str(path.with_suffix(".xml")), str(path))
        before = {path: path.read_bytes() for path in root.iterdir()}
        with self.assertRaises(FileOperationError):
            SynchronizedRenamer().rename(mapping)
        self.assertEqual({path: path.read_bytes() for path in root.iterdir()}, before)

    def test_batch_rename_scans_once_per_lease_phase_and_retains_no_pixels(self):
        root = Path(self.images)
        mapping = {root / f"{i}.jpg": root / f"new-{i}.jpg" for i in range(8)}
        for path in mapping:
            path.write_bytes(b"x" * 8192)
        renamer = SynchronizedRenamer()
        with patch("os.listdir", wraps=os.listdir) as listed:
            renamer.rename(mapping)
        self.assertEqual(listed.call_count, 2)
        self.assertFalse(any(renamer.last_resource_bytes.values()))
        self.assertTrue(all(path.stat().st_size == 8192 for path in mapping.values()))

    def test_batch_rename_can_swap_names(self):
        first = os.path.join(self.images, "a.png")
        second = os.path.join(self.images, "b.png")
        with open(first, "wb") as target:
            target.write(b"first")
        with open(second, "wb") as target:
            target.write(b"second")

        SynchronizedRenamer().rename(
            {first: second, second: first}
        )

        with open(first, "rb") as source:
            self.assertEqual(source.read(), b"second")
        with open(second, "rb") as source:
            self.assertEqual(source.read(), b"first")

    def test_rename_splits_matching_record_from_shared_collection(self):
        source = os.path.join(self.images, "a.png")
        target = os.path.join(self.images, "c.png")
        save_image(source, "white")
        collection = os.path.join(self.images, "a.json")
        with open(collection, "w", encoding="utf8") as target_file:
            json.dump(
                [
                    {"image": "a.png", "annotations": []},
                    {"image": "b.png", "annotations": []},
                ],
                target_file,
            )

        SynchronizedRenamer().rename({source: target})

        with open(collection, "r", encoding="utf8") as source_file:
            self.assertEqual(
                json.load(source_file),
                [{"image": "b.png", "annotations": []}],
            )
        with open(
            os.path.join(self.images, "c.json"),
            "r",
            encoding="utf8",
        ) as source_file:
            self.assertEqual(
                json.load(source_file),
                [{"image": "c.png", "annotations": []}],
            )

    def test_failed_logical_target_rolls_back_already_trashed_resources(self):
        image = os.path.join(self.images, "sample.png")
        save_image(image, "red")
        xml = os.path.join(self.annotations, "sample.xml")
        yolo = os.path.join(self.annotations, "sample.txt")
        write_xml(xml, image)
        with open(yolo, "w", encoding="utf8") as output:
            output.write("0 0.5 0.5 0.2 0.2\n")

        class FailSecondTrash(FakeTrash):
            def __call__(self, path):
                if len(self.paths) == 1:
                    raise RuntimeError("second trash failure")
                return super().__call__(path)

        result = AnnotationFileService(
            save_dir=self.annotations,
            trash=FailSecondTrash(self.trash_directory),
        ).clear_annotations((image,))

        self.assertEqual(result.succeeded_images, [])
        self.assertEqual(result.trashed_resources, [])
        self.assertTrue(os.path.isfile(xml))
        self.assertTrue(os.path.isfile(yolo))

    def test_failed_image_delete_restores_its_trashed_annotations(self):
        image = os.path.join(self.images, "sample.png")
        save_image(image, "red")
        xml = os.path.join(self.annotations, "sample.xml")
        write_xml(xml, image)

        class FailImageTrash(FakeTrash):
            def __call__(self, path):
                if path == image:
                    raise RuntimeError("image trash failure")
                return super().__call__(path)

        result = AnnotationFileService(
            save_dir=self.annotations,
            trash=FailImageTrash(self.trash_directory),
        ).delete_images((image,))

        self.assertEqual(result.succeeded_images, [])
        self.assertEqual(result.trashed_resources, [])
        self.assertTrue(os.path.isfile(image))
        self.assertTrue(os.path.isfile(xml))

    def test_partial_rollback_retains_only_still_trashed_resources(self):
        image = os.path.join(self.images, "sample.png")
        save_image(image, "red")
        xml = os.path.join(self.annotations, "sample.xml")
        yolo = os.path.join(self.annotations, "sample.txt")
        invalid_json = os.path.join(self.annotations, "sample.json")
        write_xml(xml, image)
        with open(yolo, "w", encoding="utf8") as output:
            output.write("0 0.5 0.5 0.2 0.2\n")
        with open(invalid_json, "w", encoding="utf8") as output:
            json.dump({"not": "createml"}, output)

        class FailYoloRestore(FakeTrash):
            def restore(self, identity, destination):
                if identity.original_path == yolo:
                    raise RuntimeError("yolo restore failure")
                super().restore(identity, destination)

        trash = FailYoloRestore(self.trash_directory)
        result = AnnotationFileService(
            save_dir=self.annotations,
            trash=trash,
        ).clear_annotations((image,))

        self.assertEqual(len(result.trashed_resources), 1)
        self.assertEqual(
            result.trashed_resources[0].original_path, yolo
        )
        self.assertTrue(os.path.isfile(xml))
        self.assertFalse(os.path.exists(yolo))


if __name__ == "__main__":
    unittest.main()
