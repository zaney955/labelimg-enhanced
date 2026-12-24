"""Prevent partial loads, stale read baselines and changes to edge geometry."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtGui import QImage

from labelimg.annotations.application.workspace import AnnotationWorkspace
from labelimg.annotations.domain.model import AnnotationDocumentError, AnnotationFormat
from labelimg.annotations.infrastructure.document import AnnotationDocument


def box(label, x="1"):
    return (f"<object><name>{label}</name><bndbox><xmin>{x}</xmin><ymin>1</ymin>"
            "<xmax>10</xmax><ymax>20</ymax></bndbox></object>")


class SafeAnnotationIOTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.image = QImage(100, 100, QImage.Format_RGB32)
        self.image.fill(0)
        self.path = self.root / "sample.png"
        self.assertTrue(self.image.save(str(self.path)))
        self.xml = self.path.with_suffix(".xml")
        self.yolo = self.path.with_suffix(".txt")
        self.classes = self.root / "classes.txt"
        self.workspace = AnnotationWorkspace(image_dir=self.root)

    def test_partial_voc_never_becomes_a_document(self):
        for invalid in (box("broken", "?"), box("broken", "nan"), box("broken", "inf"),
                        box(" "), "<object><name>bad</name></object>",
                        box("bad").replace("</object>", "<difficult>maybe</difficult></object>")):
            for index in range(3):
                items = [box("first"), box("last")]
                items.insert(index, invalid)
                content = ("<annotation>" + "".join(items) + "</annotation>").encode()
                self.xml.write_bytes(content)
                with self.subTest(index=index, invalid=invalid):
                    with self.assertRaisesRegex(AnnotationDocumentError, f"object {index+1}"):
                        self.workspace.load(self.xml, self.path, self.image)
                    with self.assertRaises(AnnotationDocumentError):
                        self.workspace.refresh_document_choices(self.path)
                    self.assertFalse(AnnotationDocument.inspect_content(self.xml, content).has_annotations)
                    self.assertEqual(self.xml.read_bytes(), content)

    def test_uppercase_and_spaces_round_trip(self):
        xml = self.xml.with_suffix(".XML")
        xml.write_text("<annotation>" + box("a  b") + "</annotation>")
        doc = self.workspace.load(xml, self.path, self.image).document
        self.assertEqual(doc.boxes[0].label, "a  b")
        self.workspace.save(doc, AnnotationFormat.PASCAL_VOC, xml)
        self.assertIn("<name>a  b</name>", xml.read_text())

    def test_yolo_border_round_trip(self):
        self.classes.write_text("cat\n")
        for coords in ((.005,.5,.01,.2), (.05,.5,.1,.2), (.5,.005,.2,.01),
                       (.5,.5,1,1), (.995,.995,.01,.01), (.12345,.76543,.011,.0321),
                       (.5,.5,.001,.001)):
            self.yolo.write_text("0 " + " ".join(map(str, coords)))
            doc = self.workspace.load(self.yolo, self.path, self.image).document
            doc.verified = True
            self.workspace.save(doc, AnnotationFormat.YOLO, self.yolo)
            saved = self.yolo.read_text().splitlines()[-1].split()[1:]
            self.assertEqual(tuple(map(float, saved)), coords)

    def test_yolo_validation_agrees_with_index(self):
        self.classes.write_text("cat\n")
        for bad in ("0 .5 .5 -.2 .2", "0 .5 .5 0 .2", "0 2 .5 .2 .2", "0 nan .5 .2 .2",
                    "0 .5 .5 inf .1", "0 .06 .5 .2 .2", "0 .5 .5 .2 2"):
            self.yolo.write_text(bad)
            with self.subTest(bad=bad):
                self.assertFalse(AnnotationDocument.inspect(self.yolo).has_annotations)
                with self.assertRaises(AnnotationDocumentError):
                    self.workspace.load(self.yolo, self.path, self.image)
                with self.assertRaises(AnnotationDocumentError):
                    self.workspace.validate_annotation_resource(self.yolo)

    def test_target_appearing_after_scan_needs_confirmation(self):
        self.workspace.scan(self.root)
        self.assertFalse(self.workspace.needs_target_selection(self.path, self.xml))
        self.xml.write_bytes(b"<annotation/>")
        self.assertTrue(self.workspace.needs_target_selection(self.path, self.xml))
        self.workspace.load(self.xml, self.path, self.image)
        self.assertFalse(self.workspace.needs_target_selection(self.path, self.xml))

    def test_malformed_shared_collection_stays_visible_as_invalid(self):
        target = self.root / "shared.json"
        target.write_text('[{"image":"sample.png","annotations":[{"label":"x","coordinates":{}}]}]')
        self.workspace.scan(self.root)
        self.assertTrue(self.workspace.entry(self.path).status.invalid)
        self.assertFalse(self.workspace.candidate_labels)
        with self.assertRaises(AnnotationDocumentError):
            self.workspace.load_for_image(self.path, self.image)

    def test_reserved_names_and_ambiguous_stems_block_writes(self):
        doc = AnnotationDocument(str(self.path), self.image, verified=True)
        for name in ("classes.txt", "Predefined_Classes.txt"):
            path = self.root / name
            path.write_bytes(b"cat")
            with self.assertRaises(AnnotationDocumentError):
                self.workspace.save(doc, AnnotationFormat.YOLO, path)
            self.assertEqual(path.read_bytes(), b"cat")
            self.assertFalse(self.workspace.document_choices(path.with_suffix(".png")))
        self.path.with_suffix(".jpg").touch()
        with self.assertRaisesRegex(AnnotationDocumentError, "sample.jpg"):
            self.workspace.save(doc, AnnotationFormat.PASCAL_VOC)
        self.assertFalse(self.xml.exists())

    def test_changed_during_parse_cannot_be_accepted_as_saved_baseline(self):
        self.xml.write_text("<annotation>" + box("old") + "</annotation>")
        self.yolo.write_text("0 .5 .5 .1 .1")
        self.classes.write_text("old\n")
        load = AnnotationDocument.load
        for target, changed in ((self.xml, self.xml), (self.yolo, self.classes)):
            def replace_after_parse(*args, **kwargs):
                document = load(*args, **kwargs)
                changed.write_bytes(changed.read_bytes().replace(b"old", b"external"))
                return document
            with self.subTest(changed=changed), patch.object(AnnotationDocument, "load", replace_after_parse):
                with self.assertRaises(AnnotationDocumentError):
                    self.workspace.load(target, self.path, self.image)
                self.assertIn(b"external", changed.read_bytes())
