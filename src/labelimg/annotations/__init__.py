"""Public contracts for annotation documents and workflows."""

from importlib import import_module

__all__ = (
    "AnnotationBox",
    "AnnotationBoxState",
    "AnnotationDocument",
    "AnnotationDocumentError",
    "YoloClassMappingDeclined",
    "AnnotationEditingController",
    "AnnotationFormat",
    "AnnotationHistory",
    "AnnotationSaveCoordinator",
    "AnnotationSnapshot",
    "AnnotationStatus",
    "AnnotationWorkspace",
    "CreateMLRecordIdentity",
    "CreateMLAnnotationCollection",
    "CreateMLCollectionError",
    "CreateMLCollectionFormatError",
    "CreateMLCollectionParseError",
    "CreateMLRecordAmbiguous",
    "MISSING_FINGERPRINT",
    "RenamedAnnotationSessionMigrator",
    "ResourceFingerprint",
    "ReviewStateTransaction",
    "LabelReplacementTransaction",
    "annotation_resources",
    "annotation_stems_for_image",
    "ensure_annotation_owner",
    "is_yolo_class_table",
    "fingerprint_image",
    "fingerprint_path",
    "save_document",
    "parse_voc",
    "parse_yolo",
)

_EXPORT_MODULES = {
    "AnnotationBox": "labelimg.annotations.domain.model",
    "AnnotationBoxState": "labelimg.annotations.domain.history",
    "AnnotationDocument": "labelimg.annotations.domain.model",
    "AnnotationDocumentError": "labelimg.annotations.domain.model",
    "YoloClassMappingDeclined": "labelimg.annotations.domain.model",
    "AnnotationEditingController": "labelimg.annotations.application.editing",
    "AnnotationFormat": "labelimg.annotations.domain.model",
    "AnnotationHistory": "labelimg.annotations.domain.history",
    "AnnotationSaveCoordinator": "labelimg.annotations.application.persistence",
    "AnnotationSnapshot": "labelimg.annotations.domain.history",
    "AnnotationStatus": "labelimg.annotations.domain.model",
    "AnnotationWorkspace": "labelimg.annotations.application.workspace",
    "CreateMLRecordIdentity": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "CreateMLAnnotationCollection": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "CreateMLCollectionError": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "CreateMLCollectionFormatError": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "CreateMLCollectionParseError": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "CreateMLRecordAmbiguous": "labelimg.annotations.infrastructure.formats.create_ml_collection",
    "MISSING_FINGERPRINT": "labelimg.annotations.infrastructure.storage",
    "RenamedAnnotationSessionMigrator": "labelimg.annotations.application.session",
    "ResourceFingerprint": "labelimg.annotations.infrastructure.storage",
    "ReviewStateTransaction": "labelimg.annotations.application.review",
    "LabelReplacementTransaction": "labelimg.annotations.application.label_replace",
    "annotation_resources": "labelimg.annotations.application.workspace",
    "ensure_annotation_owner": "labelimg.annotations.application.workspace",
    "is_yolo_class_table": "labelimg.annotations.infrastructure.formats.yolo_classes",
    "annotation_stems_for_image": "labelimg.annotations.application.workspace",
    "fingerprint_image": "labelimg.annotations.infrastructure.storage",
    "fingerprint_path": "labelimg.annotations.infrastructure.storage",
    "parse_voc": "labelimg.annotations.infrastructure.formats.pascal_voc",
    "parse_yolo": "labelimg.annotations.infrastructure.formats.yolo",
    "save_document": "labelimg.annotations.infrastructure.document",
}


def __getattr__(name):
    try:
        module_name = _EXPORT_MODULES[name]
    except KeyError as error:
        raise AttributeError(name) from error
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
