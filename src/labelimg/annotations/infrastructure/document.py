"""Physical annotation document readers and writers."""

from dataclasses import dataclass
import os
from xml.etree import ElementTree

from PyQt5.QtGui import QImage
from labelimg.platform.image_metadata import ImageMetadata

from labelimg.annotations.infrastructure.formats.create_ml import CreateMLReader, CreateMLWriter
from labelimg.annotations.infrastructure.formats.create_ml_collection import CreateMLAnnotationCollection
from labelimg.annotations.infrastructure.formats.pascal_voc import PascalVocReader, PascalVocWriter, parse_voc
from labelimg.annotations.domain.model import (
    AnnotationBox,
    AnnotationDocument as DomainAnnotationDocument,
    AnnotationDocumentError,
    AnnotationFormat,
    AnnotationStatus,
)
from labelimg.annotations.infrastructure.formats.yolo_classes import resolve_yolo_classes
from labelimg.annotations.infrastructure.formats.yolo import (
    YOLOWriter,
    YoloReader,
    decode_yolo_classes,
    parse_yolo,
)


@dataclass(frozen=True)
class _LoadedAnnotation:
    boxes: tuple
    verified: bool
    questioned: bool
    record_name: str | None = None
    class_names: tuple = ()


class AnnotationDocument(DomainAnnotationDocument):

    @classmethod
    def load(cls, annotation_path, image_path, image_data, *, yolo_classes=None, content=None):
        annotation_format = AnnotationFormat.from_path(annotation_path)
        try:
            loaded = _adapter_for(annotation_format).load(
                os.fspath(annotation_path),
                image_path,
                image_data,
                content=content,
                **({"class_mapping": yolo_classes} if annotation_format is AnnotationFormat.YOLO else {}),
            )
        except Exception as error:
            if isinstance(error, AnnotationDocumentError):
                raise
            raise AnnotationDocumentError(str(error)) from error

        return cls(
            image_path=os.fspath(image_path),
            image_data=image_data,
            boxes=loaded.boxes,
            class_names=loaded.class_names or tuple(
                _labels_in_order(
                    box.label for box in loaded.boxes
                )
            ),
            verified=loaded.verified,
            questioned=loaded.questioned,
            create_ml_record_name=loaded.record_name,
        )

    @classmethod
    def image_path_hint(cls, annotation_path):
        """Return an image path named by an annotation document, if any."""
        annotation_path = os.path.abspath(os.fspath(annotation_path))
        annotation_format = AnnotationFormat.from_path(annotation_path)
        try:
            return _adapter_for(annotation_format).image_path_hint(
                annotation_path
            )
        except (OSError, ValueError, LookupError, ElementTree.ParseError):
            return None

    @classmethod
    def inspect(cls, annotation_path, image_path=None, image_data=None):
        annotation_format = AnnotationFormat.from_path(annotation_path)
        try:
            return _adapter_for(annotation_format).inspect(
                os.fspath(annotation_path),
                image_path,
                image_data,
            )
        except (AnnotationDocumentError, OSError, ValueError, KeyError, ElementTree.ParseError):
            return AnnotationStatus(False, False, False, frozenset(), invalid=True)

    @classmethod
    def inspect_content(
        cls,
        annotation_path,
        content,
        *,
        related_content=None,
    ):
        """Inspect already-read bytes without reopening physical resources."""
        annotation_format = AnnotationFormat.from_path(annotation_path)
        try:
            if annotation_format is AnnotationFormat.PASCAL_VOC:
                review, shapes = parse_voc(content)
                return AnnotationStatus(
                    bool(shapes), review == "yes", review == "no",
                    frozenset(label.strip() for label, _, _ in shapes),
                )
            if annotation_format is AnnotationFormat.YOLO:
                classes = (related_content or {}).get("classes.txt", b"")
                return _inspect_yolo_content(content, classes)
            collection = CreateMLAnnotationCollection.read(
                annotation_path,
                content=content, strict=True,
            )
            return AnnotationStatus(
                collection.has_annotations,
                collection.verified,
                collection.questioned,
                frozenset(collection.labels),
            )
        except (
            AnnotationDocumentError,
            OSError,
            UnicodeError,
            ValueError,
            KeyError,
            ElementTree.ParseError,
        ):
            return AnnotationStatus(False, False, False, frozenset(), invalid=True)


    def save(self, annotation_path, annotation_format):
        target_path = _with_extension(
            annotation_path,
            annotation_format.extension,
        )
        image = _as_qimage(self.image_path, self.image_data)
        image_shape = [
            image.height(),
            image.width(),
            1 if image.isGrayscale() else 3,
        ]
        folder_name = os.path.basename(os.path.dirname(self.image_path))
        file_name = os.path.basename(self.image_path)

        try:
            _adapter_for(annotation_format).save(
                self,
                target_path,
                folder_name,
                file_name,
                image_shape,
            )
        except Exception as error:
            if isinstance(error, AnnotationDocumentError):
                raise
            raise AnnotationDocumentError(str(error)) from error

        return target_path


def image_path_hint(annotation_path):
    return AnnotationDocument.image_path_hint(annotation_path)


def save_document(document, annotation_path, annotation_format):
    return AnnotationDocument.save(document, annotation_path, annotation_format)


class _AnnotationFormatAdapter:
    def image_path_hint(self, annotation_path):
        return None

    def inspect(self, annotation_path, image_path, image_data):
        loaded = self.load(annotation_path, image_path, image_data)
        return _status_for_loaded(loaded)


class _PascalVocAdapter(_AnnotationFormatAdapter):
    def load(self, annotation_path, image_path, image_data, *, content=None):
        reader = PascalVocReader(annotation_path, content=content)
        return _loaded_from_reader(reader)

    def image_path_hint(self, annotation_path):
        root = ElementTree.parse(annotation_path).getroot()
        return _first_existing_image_path(
            annotation_path,
            (
                root.findtext("path"),
                root.findtext("filename"),
            ),
        )

    def save(
        self,
        document,
        target_path,
        folder_name,
        file_name,
        image_shape,
    ):
        writer = PascalVocWriter(
            folder_name,
            file_name,
            image_shape,
            local_img_path=document.image_path,
        )
        _add_boxes(writer, document.boxes)
        _set_writer_status(writer, document)
        writer.save(target_file=target_path)


class _YoloAdapter(_AnnotationFormatAdapter):
    def load(self, annotation_path, image_path, image_data, *, class_mapping=None, content=None):
        reader = YoloReader(
            annotation_path,
            _as_qimage(image_path, image_data),
            class_mapping=class_mapping, content=content,
        )
        return _loaded_from_reader(reader)

    def inspect(self, annotation_path, image_path, image_data):
        if image_data is not None:
            return super().inspect(
                annotation_path,
                image_path,
                image_data,
            )
        labels, has_annotations, verified, questioned = _inspect_yolo(
            annotation_path
        )
        return AnnotationStatus(
            has_annotations=has_annotations,
            verified=verified,
            questioned=questioned,
            labels=frozenset(labels),
        )

    def save(
        self,
        document,
        target_path,
        folder_name,
        file_name,
        image_shape,
    ):
        writer = YOLOWriter(
            folder_name,
            file_name,
            image_shape,
            local_img_path=document.image_path,
        )
        _add_boxes(writer, document.boxes, yolo=True)
        _set_writer_status(writer, document)
        writer.save(
            target_file=target_path,
            class_list=list(
                _labels_in_order(
                    list(resolve_yolo_classes(target_path, allow_missing=True).names)
                    + list(document.class_names)
                    + [box.label for box in document.boxes]
                )
            ),
        )


class _CreateMLAdapter(_AnnotationFormatAdapter):
    def load(self, annotation_path, image_path, image_data, *, content=None):
        reader = CreateMLReader(
            annotation_path,
            os.fspath(image_path), content=content,
        )
        return _loaded_from_reader(reader)

    def image_path_hint(self, annotation_path):
        collection = CreateMLAnnotationCollection.read(annotation_path)
        return _first_existing_image_path(
            annotation_path,
            collection.references,
        )

    def inspect(self, annotation_path, image_path, image_data):
        if image_path is not None:
            return super().inspect(
                annotation_path,
                image_path,
                image_data,
            )
        (
            labels,
            has_annotations,
            verified,
            questioned,
        ) = _inspect_create_ml(annotation_path)
        return AnnotationStatus(
            has_annotations=has_annotations,
            verified=verified,
            questioned=questioned,
            labels=frozenset(labels),
        )

    def save(
        self,
        document,
        target_path,
        folder_name,
        file_name,
        image_shape,
    ):
        writer = CreateMLWriter(
            folder_name,
            document.create_ml_record_name or file_name,
            image_shape,
            [box.to_writer_shape() for box in document.boxes],
            target_path,
            local_img_path=document.image_path,
        )
        _set_writer_status(writer, document)
        writer.write()


_FORMAT_ADAPTERS = {
    AnnotationFormat.PASCAL_VOC: _PascalVocAdapter(),
    AnnotationFormat.YOLO: _YoloAdapter(),
    AnnotationFormat.CREATE_ML: _CreateMLAdapter(),
}


def _adapter_for(annotation_format):
    try:
        return _FORMAT_ADAPTERS[annotation_format]
    except (KeyError, TypeError) as error:
        raise AnnotationDocumentError(
            "Unsupported annotation format: %r"
            % (annotation_format,)
        ) from error


def _loaded_from_reader(reader):
    boxes = tuple(
        AnnotationBox.from_reader_shape(shape)
        for shape in reader.get_shapes()
    )
    return _LoadedAnnotation(
        boxes=boxes,
        verified=bool(reader.verified),
        questioned=bool(reader.questioned),
        record_name=getattr(reader, "record_name", None),
        class_names=tuple(getattr(reader, "classes", ())),
    )


def _status_for_loaded(loaded):
    return AnnotationStatus(
        has_annotations=bool(loaded.boxes),
        verified=loaded.verified,
        questioned=loaded.questioned,
        labels=frozenset(
            box.label for box in loaded.boxes if box.label
        ),
    )


def _set_writer_status(writer, document):
    writer.verified = document.verified
    writer.questioned = document.questioned


def _first_existing_image_path(annotation_path, candidates):
    directory = os.path.dirname(os.path.abspath(annotation_path))
    for candidate in candidates:
        if not candidate:
            continue
        candidate = os.fspath(candidate)
        if not os.path.isabs(candidate):
            candidate = os.path.join(directory, candidate)
        candidate = os.path.abspath(candidate)
        if os.path.isfile(candidate):
            return candidate
    return None


def _as_qimage(image_path, image_data):
    if isinstance(image_data, (QImage, ImageMetadata)):
        return image_data
    image = QImage()
    if image_data:
        image = QImage.fromData(image_data)
    if image.isNull() and image_path:
        image.load(os.fspath(image_path))
    if image.isNull():
        raise AnnotationDocumentError(
            "Unable to read image data for annotation document"
        )
    return image


def _with_extension(path, extension):
    path = os.fspath(path)
    if path.lower().endswith(extension):
        return path
    return path + extension


def _points_to_bnd_box(points, *, yolo=False):
    x_values = [point[0] for point in points]
    y_values = [point[1] for point in points]
    if yolo:
        return min(x_values), min(y_values), max(x_values), max(y_values)
    return (
        max(1, int(min(x_values))),
        max(1, int(min(y_values))),
        int(max(x_values)),
        int(max(y_values)),
    )


def _add_boxes(writer, boxes, *, yolo=False):
    for box in boxes:
        x_min, y_min, x_max, y_max = _points_to_bnd_box(box.points, yolo=yolo)
        writer.add_bnd_box(
            x_min,
            y_min,
            x_max,
            y_max,
            box.label,
            int(box.difficult),
        )


def _labels_in_order(labels):
    seen = set()
    ordered = []
    for label in labels:
        if label and label not in seen:
            seen.add(label)
            ordered.append(label)
    return ordered


def _inspect_yolo(annotation_path):
    classes = resolve_yolo_classes(annotation_path, allow_missing=True).names
    with open(annotation_path, "rb") as source:
        status = _yolo_status(source.read(), classes)
    return status.labels, status.has_annotations, status.verified, status.questioned


def _inspect_yolo_content(annotation_content, classes_content):
    return _yolo_status(annotation_content, decode_yolo_classes(classes_content))


def _yolo_status(content, classes):
    review, rows = parse_yolo(content)
    labels = set()
    for number, index, *_ in rows:
        if index >= len(classes):
            raise ValueError(f"Unknown YOLO class at line {number}")
        labels.add(classes[index])
    return AnnotationStatus(bool(rows), review == "verified", review == "questioned", frozenset(labels))


def _inspect_create_ml(annotation_path):
    collection = CreateMLAnnotationCollection.read(annotation_path, strict=True)
    return (
        _labels_in_order(collection.labels),
        collection.has_annotations,
        collection.verified,
        collection.questioned,
    )
