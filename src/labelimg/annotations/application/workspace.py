"""Directory-level annotation paths, status, and candidate labels."""

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
import hashlib
import os

from labelimg.annotations.domain.model import (
    AnnotationDocumentError,
    YoloClassMappingDeclined,
    AnnotationFormat,
    AnnotationStatus,
)
from labelimg.annotations.infrastructure.document import AnnotationDocument
from labelimg.annotations.infrastructure.formats.create_ml_collection import (
    CreateMLAnnotationCollection,
    CreateMLCollectionError,
    CreateMLCollectionFormatError,
    CreateMLRecordIdentity,
    is_absolute_image_reference,
    normalize_image_reference,
)
from labelimg.annotations.infrastructure.formats.yolo_classes import (
    is_yolo_class_table,
    resolve_yolo_classes,
    yolo_class_candidates,
    yolo_dataset_root,
)
from labelimg.annotations.infrastructure.formats.yolo import (
    decode_yolo_classes,
    parse_yolo,
)
from labelimg.annotations.infrastructure.formats.pascal_voc import parse_voc
from labelimg.annotations.infrastructure.storage import (
    AnnotationResource,
    AnnotationSaveRequest,
    AnnotationStorageCoordinator,
    AtomicAnnotationWriter,
    MISSING_FINGERPRINT,
    ResourceFingerprint,
    fingerprint_path,
)
from labelimg.annotations.application.yolo_vocabulary import YoloMappingIndex, plan_yolo_vocabulary, shared_yolo_classes_path


@dataclass(frozen=True)
class WorkspaceEntry:
    image_path: str
    paths: tuple
    status: AnnotationStatus

    def path_for(self, annotation_format):
        return self.paths[list(AnnotationFormat).index(annotation_format)]


@dataclass(frozen=True)
class WorkspaceDocument:
    annotation_path: str
    annotation_format: AnnotationFormat
    document: AnnotationDocument
    fingerprints: tuple = ()


@dataclass(frozen=True)
class WorkspaceDocumentChoice:
    annotation_path: str
    annotation_format: AnnotationFormat
    modified_ns: int


class AmbiguousAnnotationDocuments(AnnotationDocumentError):
    def __init__(self, image_path, choices):
        self.image_path = image_path
        self.choices = tuple(choices)
        super().__init__(
            "Multiple annotation formats exist for %s" % image_path
        )


@dataclass(frozen=True)
class WorkspaceSave:
    annotation_path: str
    document: AnnotationDocument | None
    removed: bool = False
    revision_id: int = 0
    fingerprints: tuple = ()


class AnnotationWorkspace:
    """Keep annotation workspace policies and derived state consistent."""

    def __init__(
        self,
        save_dir=None,
        writer=None,
        storage_coordinator=None,
        image_dir=None,
        confirm_yolo_mapping=None,
    ):
        self._save_dir = (
            os.path.abspath(os.fspath(save_dir))
            if save_dir
            else None
        )
        self._image_dir = os.path.abspath(os.fspath(image_dir)) if image_dir else None
        self.confirm_yolo_mapping = confirm_yolo_mapping
        self._approved_yolo_mappings = set()
        self._indexed_yolo_mappings = {}
        self._labels_by_path = {}
        self._status_by_path = {}
        self._modified_ns_by_path = {}
        self._writer = writer or AtomicAnnotationWriter()
        self._storage = (
            storage_coordinator or AnnotationStorageCoordinator()
        )
        self._resource_fingerprints = {}
        self._resource_bytes = {}
        self._active_paths = {}
        self._confirmed_paths = {}
        self._ambiguous_annotation_paths = set()
        self._held_resources = {}
        self._create_ml_paths_by_image_name = {}
        self._create_ml_paths_by_match_key = {}
        self._create_ml_resource_keys = set()
        self._sources_by_match = {}
        self._paths_by_stem = {}
        self._yolo_stems_by_mapping = {}
        self._sources_by_stem = {}
        self._records_by_collection = {}
        self._candidate_counts = None
        self._create_ml_labels_by_record = {}
        self._create_ml_status_by_record = {}
        self._ambiguous_create_ml_records = set()
        self._in_memory_labels_by_image = {}
        self._mapping_index = YoloMappingIndex()
        self._yolo_vocabulary = []
        self._scanned_directory = None

    @property
    def image_dir(self):
        return self._image_dir

    @property
    def save_dir(self):
        return self._save_dir

    @property
    def storage_coordinator(self):
        return self._storage

    @property
    def yolo_vocabulary(self):
        return tuple(self._yolo_vocabulary)

    def reserve_yolo_labels(self, labels):
        for label in labels:
            label = str(label).strip()
            if label and label not in self._yolo_vocabulary:
                self._yolo_vocabulary.append(label)
        return self.yolo_vocabulary

    @property
    def candidate_labels(self):
        # Count each unambiguous stored source once. Activating another image
        # only changes the small overlay of selected and retained documents.
        if self._candidate_counts is None:
            base = Counter()
            for key, labels in self._labels_by_path.items():
                if key not in self._create_ml_resource_keys and key not in self._ambiguous_annotation_paths:
                    base.update(labels)
            for source, labels in self._create_ml_labels_by_record.items():
                if (source not in self._ambiguous_create_ml_records
                        and source[0] not in self._ambiguous_annotation_paths):
                    base.update(labels)
            self._candidate_counts = base
        counts = self._candidate_counts.copy()
        memory = self._in_memory_labels_by_image.values()
        hidden = {path for path, _, _ in memory}
        hidden_records = {(path, name) for path, name, _ in memory}
        selected = {_cache_key(path) for path in self._active_paths.values()}
        selected_records = set()
        for key in selected:
            stem = os.path.splitext(key)[0]
            for fmt in AnnotationFormat:
                sibling = stem + fmt.extension
                if sibling not in selected and sibling in self._labels_by_path:
                    hidden.add(sibling)
        for key in hidden - self._create_ml_resource_keys - self._ambiguous_annotation_paths:
            counts.subtract(self._labels_by_path.get(key, ()))
        for key in (selected & self._ambiguous_annotation_paths) - hidden:
            if key not in self._create_ml_resource_keys:
                counts.update(self._labels_by_path.get(key, ()))
        for image, path in self._active_paths.items():
            key = _cache_key(path)
            if key in self._create_ml_resource_keys:
                selected_records.update(self._matching_sources(key, image))
        for source in hidden_records:
            if (source not in self._ambiguous_create_ml_records
                    and source[0] not in self._ambiguous_annotation_paths):
                counts.subtract(self._create_ml_labels_by_record.get(source, ()))
        for key in selected & self._ambiguous_annotation_paths:
            selected_records.update(
                (key, name) for name, _ in self._records_by_collection.get(key, ())
                if (key, name) not in self._ambiguous_create_ml_records
            )
        for source in selected_records - hidden_records:
            if (source in self._ambiguous_create_ml_records
                    or source[0] in self._ambiguous_annotation_paths):
                counts.update(self._create_ml_labels_by_record.get(source, ()))
        for _, _, labels in memory:
            counts.update(labels)
        return tuple(sorted(+counts, key=lambda label: (label.casefold(), label)))

    def _matching_sources(self, path_key, image):
        return {
            source for key in _image_match_keys(image)
            for source in self._sources_by_match.get((path_key, key), ())
        }

    def set_image_dir(self, image_dir):
        new_value = os.path.abspath(os.fspath(image_dir)) if image_dir else None
        if new_value != self._image_dir:
            self._approved_yolo_mappings.clear()
        self._image_dir = new_value

    def set_save_dir(self, save_dir):
        new_value = (
            os.path.abspath(os.fspath(save_dir))
            if save_dir
            else None
        )
        if new_value != self._save_dir:
            self._approved_yolo_mappings.clear()
            self._candidate_counts = None
            self._active_paths.clear()
            self._confirmed_paths.clear()
            self._ambiguous_annotation_paths.clear()
            self._ambiguous_create_ml_records.clear()
            self._in_memory_labels_by_image.clear()
            self._yolo_vocabulary.clear()
        self._save_dir = new_value

    def entry(self, image_path):
        image_path = os.path.abspath(os.fspath(image_path))
        paths = self._paths_for_image(image_path)
        statuses = []
        for annotation_path in self._document_paths_for_image(image_path):
            path_key = _cache_key(annotation_path)
            cached = self._status_by_path.get(path_key)
            if cached is not None and cached.invalid:
                statuses.append(cached)
                continue
            if (
                annotation_path.lower().endswith(
                    AnnotationFormat.CREATE_ML.extension
                )
                and path_key in self._create_ml_resource_keys
            ):
                status = self._create_ml_status_for_image(
                    annotation_path, image_path
                )
                if status is not None:
                    statuses.append(status)
                continue
            if cached is not None:
                statuses.append(cached)
                continue
            if self._path_covered_by_scan(annotation_path):
                continue
            if not os.path.isfile(annotation_path):
                continue
            statuses.append(
                AnnotationDocument.inspect(
                    annotation_path,
                    image_path=image_path,
                )
            )
        status = _merge_statuses(statuses)
        return WorkspaceEntry(image_path, paths, status)

    def inherit_mapping_approvals(self, workspace):
        """Retain approved sources when refreshing the same workspace session."""
        self._approved_yolo_mappings.update(workspace._approved_yolo_mappings)

    def row_details(self, image_path):
        """Read a single consistent row from the directory index."""
        choices = self.document_choices(image_path)
        if not self._path_covered_by_scan(self._save_dir or image_path):
            stored = self.entry(image_path).status
        else:
            statuses = []
            for choice in choices:
                path = choice.annotation_path
                key = _cache_key(path)
                status = self._status_by_path.get(key)
                if key in self._create_ml_resource_keys and not (status and status.invalid):
                    status = self._create_ml_status_for_image(path, image_path)
                if status is not None:
                    statuses.append(status)
            stored = statuses[0] if len(statuses) == 1 else _merge_statuses(statuses)
        return stored, choices, self.labels_for_image(image_path, choices)

    def labels_for_image(self, image_path, choices=None):
        """Labels in the retained/active document, never a union of formats."""
        image_key = _cache_key(image_path)
        retained = self._in_memory_labels_by_image.get(image_key)
        if retained is not None:
            return retained[2]
        path = self.active_document_path(image_path)
        if path is None:
            if choices is None:
                choices = self.document_choices(image_path)
            if len(choices) != 1:
                return frozenset()
            path = choices[0].annotation_path
        path_key = _cache_key(path)
        if path_key in self._create_ml_resource_keys:
            status = self._create_ml_status_for_image(path, image_path)
        else:
            status = self._status_by_path.get(path_key)
        return status.labels if status is not None else frozenset()

    def confirm_class_mapping(self, mapping):
        """UI-owned approval; workers only collect potential mapping sources."""
        token = (mapping.source, mapping.content_digest)
        root = self._save_dir or self._image_dir
        workspace_classes = (
            mapping.source and root
            and _cache_key(mapping.source) == _cache_key(os.path.join(root, "classes.txt"))
        )
        if (
            mapping.requires_confirmation
            and self.confirm_yolo_mapping is not None
            and token not in self._approved_yolo_mappings
            and not workspace_classes
        ):
            if not self.confirm_yolo_mapping(mapping):
                raise YoloClassMappingDeclined(mapping.source)
            self._approved_yolo_mappings.add(token)

    def confirm_image_class_mapping(self, image_path):
        choices = self.document_choices(image_path)
        path = self.active_document_path(image_path)
        if path is None and len(choices) == 1:
            path = choices[0].annotation_path
        if path is not None and AnnotationFormat.from_path(path) is AnnotationFormat.YOLO:
            self.confirm_class_mapping(resolve_yolo_classes(
                path, allow_missing=True,
                dataset_root=yolo_dataset_root(path, self._save_dir or self._image_dir),
            ))

    def confirm_index_mappings(self):
        for mapping in self._indexed_yolo_mappings.values():
            self.confirm_class_mapping(mapping)

    def load(self, annotation_path, image_path, image_data):
        annotation_path = os.path.abspath(os.fspath(annotation_path))
        annotation_format = AnnotationFormat.from_path(annotation_path)
        if is_yolo_class_table(annotation_path):
            raise AnnotationDocumentError("Class table: %s" % annotation_path)
        # Parse exactly the bytes whose identities will guard the next write.
        snapshots = {}

        def read(path):
            if path not in snapshots:
                try:
                    with open(path, "rb") as source:
                        stat = os.fstat(source.fileno())
                        data = source.read()
                except FileNotFoundError:
                    snapshots[path] = (None, MISSING_FINGERPRINT)
                else:
                    snapshots[path] = (data, ResourceFingerprint(
                        exists=True, size=len(data), modified_ns=stat.st_mtime_ns,
                        sha256=hashlib.sha256(data).hexdigest(),
                    ))
            return snapshots[path][0]

        try:
            content = read(annotation_path)
            if content is None:
                raise FileNotFoundError(annotation_path)
            mapping = None
            if annotation_format is AnnotationFormat.YOLO:
                mapping = resolve_yolo_classes(
                    annotation_path, allow_missing=True, read_content=read,
                    dataset_root=yolo_dataset_root(annotation_path, self._save_dir or self._image_dir),
                )
                read(shared_yolo_classes_path(annotation_path, self._save_dir, self._image_dir))
                self.confirm_class_mapping(mapping)
            document = AnnotationDocument.load(
                annotation_path, image_path, image_data, yolo_classes=mapping, content=content,
            )
            fingerprints = tuple((path, fp) for path, (_, fp) in snapshots.items())
            for path, fingerprint in fingerprints:
                if fingerprint_path(path) != fingerprint:
                    raise AnnotationDocumentError("Resource changed while reading: %s" % path)
        except OSError as error:
            raise AnnotationDocumentError(str(error)) from error
        if mapping is not None:
            self.reserve_yolo_labels(document.class_names)
        self._confirmed_paths[_cache_key(image_path)] = annotation_path
        for path, (data, fingerprint) in snapshots.items():
            key = _cache_key(path)
            if key not in self._held_resources:
                self._resource_fingerprints[key] = fingerprint
                self._resource_bytes[key] = data
        return WorkspaceDocument(annotation_path, annotation_format, document, fingerprints)

    @staticmethod
    def validate_annotation_resource(annotation_path):
        """Use the same whole-document checks as the editor."""
        path = os.path.abspath(os.fspath(annotation_path))
        annotation_format = AnnotationFormat.from_path(path)
        try:
            if annotation_format is AnnotationFormat.CREATE_ML:
                AnnotationWorkspace.validate_create_ml_resource(path)
                return
            with open(path, "rb") as source:
                parser = parse_voc if annotation_format is AnnotationFormat.PASCAL_VOC else parse_yolo
                parser(source.read())
        except Exception as error:
            raise AnnotationDocumentError("%s: %s" % (path, error)) from error

    def load_for_image(self, image_path, image_data):
        image_key = _cache_key(image_path)
        choices = self.document_choices(image_path)
        if not choices:
            return None
        active = self._active_paths.get(image_key)
        if active is None:
            if len(choices) > 1:
                raise AmbiguousAnnotationDocuments(
                    image_path,
                    choices,
                )
            active = choices[0].annotation_path
            self._active_paths[image_key] = active
        if not any(
            _cache_key(choice.annotation_path) == _cache_key(active)
            for choice in choices
        ):
            self._active_paths.pop(image_key, None)
            return self.load_for_image(image_path, image_data)
        try:
            return self.load(active, image_path, image_data)
        except YoloClassMappingDeclined:
            raise
        except AnnotationDocumentError as error:
            raise AnnotationDocumentError(
                "%s: %s" % (active, error)
            ) from error

    def document_choices(self, image_path):
        choices = []
        for annotation_path in self._document_paths_for_image(image_path):
            path_key = _cache_key(annotation_path)
            modified_ns = self._modified_ns_by_path.get(path_key)
            if modified_ns is None:
                if self._path_covered_by_scan(annotation_path):
                    continue
                try:
                    modified_ns = os.stat(annotation_path).st_mtime_ns
                except FileNotFoundError:
                    continue
            choices.append(WorkspaceDocumentChoice(
                annotation_path=annotation_path,
                annotation_format=AnnotationFormat.from_path(annotation_path),
                modified_ns=modified_ns,
            ))
        return tuple(choices)

    def yolo_stems_for_mapping(self, path):
        return frozenset(self._yolo_stems_by_mapping.get(_cache_key(path), ()))

    def _index_yolo_sources(self, path, candidates):
        stem = _filename_stem(path)
        for candidate in candidates:
            self._yolo_stems_by_mapping.setdefault(_cache_key(candidate), set()).add(stem)

    def refresh_collection(self, path):
        """Return old and new image references, including removed records."""
        names = set(self.collection_references(path))
        key = _cache_key(path)
        try:
            modified = os.stat(path).st_mtime_ns
        except FileNotFoundError:
            self._forget_path(path)
        else:
            status = AnnotationDocument.inspect(path)
            self._modified_ns_by_path[key] = modified
            self._status_by_path[key] = status
            self._replace_labels(key, status.labels)
            self._record_create_ml_resource(path)
            names.update(self.collection_references(path))
        return names

    def refresh_document_choices(self, image_path, *, refreshed=None):
        """Refresh only the document paths relevant to one image."""
        image_path = os.path.abspath(os.fspath(image_path))
        paths = set(self._document_paths_for_image(image_path))
        active = self._active_paths.get(_cache_key(image_path))
        if active:
            paths.add(active)
        for match_key in _image_match_keys(image_path):
            paths.update(self._create_ml_paths_by_match_key.get(match_key, ()))
        for annotation_path in paths:
            path_key = _cache_key(annotation_path)
            if refreshed is not None:
                if path_key in refreshed:
                    continue
                refreshed.add(path_key)
            try:
                stat = os.stat(annotation_path)
            except FileNotFoundError:
                self._forget_path(annotation_path)
                continue
            self.validate_annotation_resource(annotation_path)
            status = AnnotationDocument.inspect(
                annotation_path,
                image_path=image_path,
            )
            self._modified_ns_by_path[path_key] = stat.st_mtime_ns
            self._status_by_path[path_key] = status
            self._replace_labels(path_key, status.labels)
            if annotation_path.lower().endswith(AnnotationFormat.YOLO.extension):
                root = yolo_dataset_root(annotation_path, self._save_dir or self._image_dir)
                self._index_yolo_sources(annotation_path, yolo_class_candidates(annotation_path, root))
            if annotation_path.lower().endswith(
                AnnotationFormat.CREATE_ML.extension
            ):
                self._record_create_ml_resource(annotation_path)
        return self.document_choices(image_path)

    def _path_covered_by_scan(self, path):
        if not self._scanned_directory:
            return False
        key = _cache_key(path)
        root = self._scanned_directory
        return key == root or key.startswith(root.rstrip(os.sep) + os.sep)

    def select_active_document(self, image_path, annotation_path):
        choices = self.document_choices(image_path)
        selected = next(
            (
                choice.annotation_path
                for choice in choices
                if _cache_key(choice.annotation_path)
                == _cache_key(annotation_path)
            ),
            None,
        )
        if selected is None:
            raise AnnotationDocumentError(
                "Annotation choice does not belong to this image"
            )
        self._active_paths[_cache_key(image_path)] = selected
        self._confirmed_paths[_cache_key(image_path)] = selected
        return selected

    def active_document_path(self, image_path):
        return self._active_paths.get(_cache_key(image_path))

    def confirm_save_target(self, image_path, target, annotation_format):
        target = os.path.abspath(os.fspath(target))
        if not target.lower().endswith(annotation_format.extension):
            target += annotation_format.extension
        self._confirmed_paths[_cache_key(image_path)] = target

    def needs_target_selection(self, image_path, target):
        """Require an explicit destination when no directory mapping is known."""
        image_path = os.path.abspath(os.fspath(image_path))
        confirmed = self._confirmed_paths.get(_cache_key(image_path))
        if confirmed and _cache_key(confirmed) == _cache_key(target):
            return False
        if os.path.isfile(target):
            # Also protect a destination created after an empty directory scan.
            return True
        if not self._save_dir:
            return False
        if _cache_key(os.path.dirname(image_path)) == _cache_key(self._save_dir):
            return False
        if self._image_dir:
            try:
                if os.path.commonpath((image_path, self._image_dir)) == self._image_dir:
                    return False
            except ValueError:
                pass
        if len(self._annotation_stems_for_image(image_path)) > 1:
            return False  # Conventional images/<split> -> labels/<split>.
        return confirmed is None

    def resources_for(self, annotation_format, annotation_path):
        if annotation_format is AnnotationFormat.YOLO:
            resources = annotation_resources(
                annotation_format, annotation_path,
                dataset_root=yolo_dataset_root(annotation_path, self._save_dir or self._image_dir),
            )
            shared = shared_yolo_classes_path(annotation_path, self._save_dir, self._image_dir)
            if not any(_cache_key(path) == _cache_key(shared) for path in resources):
                resources = (*resources, shared)
            return resources
        return annotation_resources(annotation_format, annotation_path)

    def _expected_resource_fingerprint(self, resource, fallback=None):
        key = _cache_key(resource)
        fingerprint = self._resource_fingerprints.get(key)
        if fingerprint is None:
            fingerprint = fallback if fallback is not None else fingerprint_path(resource)
            self._resource_fingerprints[key] = fingerprint
            self._remember_resource_bytes(resource)
        return fingerprint

    def migrate_images(self, path_mapping, target_mapping=None):
        target_mapping = target_mapping or {}
        for source, destination in path_mapping.items():
            source_key = _cache_key(source)
            active = self._active_paths.pop(source_key, None)
            confirmed = self._confirmed_paths.pop(source_key, None)
            if confirmed is not None:
                self._confirmed_paths[_cache_key(destination)] = target_mapping.get(source, confirmed)
            if active is not None:
                active = target_mapping.get(source, active)
                self._active_paths[_cache_key(destination)] = active
            memory = self._in_memory_labels_by_image.pop(
                source_key, None
            )
            if memory is not None:
                path_key, _image_name, labels = memory
                new_target = target_mapping.get(source)
                if new_target is not None:
                    path_key = _cache_key(new_target)
                self._in_memory_labels_by_image[
                    _cache_key(destination)
                ] = (
                    path_key,
                    normalize_image_reference(
                        os.path.basename(destination)
                    ),
                    labels,
                )

    def save(
        self,
        document,
        annotation_format,
        annotation_path=None,
        revision_id=0,
    ):
        if annotation_path is None:
            annotation_path = self.entry(
                document.image_path
            ).path_for(annotation_format)
        annotation_path = os.path.abspath(os.fspath(annotation_path))
        if not annotation_path.lower().endswith(
            annotation_format.extension
        ):
            annotation_path += annotation_format.extension
        ensure_annotation_owner(document.image_path, annotation_path, self._save_dir, self._image_dir)
        if annotation_format is AnnotationFormat.CREATE_ML:
            document = self._bind_create_ml_record(
                document, annotation_path
            )
        vocabulary = None
        if annotation_format is AnnotationFormat.YOLO:
            vocabulary = plan_yolo_vocabulary(
                annotation_path, index=self._mapping_index, save_dir=self._save_dir, image_dir=self._image_dir,
                reserved=(*self.yolo_vocabulary, *document.class_names),
                labels=tuple(box.label for box in document.boxes),
            )
            document = replace(document, class_names=vocabulary.names)

        empty_pascal = (
            annotation_format is AnnotationFormat.PASCAL_VOC
            and not document.boxes
            and not document.verified
            and not document.questioned
        )
        resources = self.resources_for(
            annotation_format,
            annotation_path,
        )
        expected = dict(vocabulary.fingerprints) if vocabulary else {}
        resources = tuple(dict.fromkeys((*resources, *expected)))
        resource_bindings = tuple(
            AnnotationResource(
                resource,
                self._expected_resource_fingerprint(resource, expected.get(resource)),
            )
            for resource in resources
        )
        request = AnnotationSaveRequest(
            image_key=document.image_path,
            revision_id=revision_id,
            target=annotation_path,
            resources=resource_bindings,
            payload=document,
        )
        def validate_sources(precommit):
            if precommit is not None:
                precommit()
            if vocabulary:
                root = os.path.dirname(vocabulary.shared_path)
                known = {_cache_key(path) for path in expected}
                for path in self._mapping_index.discover(root):
                    if _cache_key(path) not in known:
                        raise AnnotationDocumentError("New class mapping: %s" % path)

        storage_result = self._storage.save(
            request,
            lambda _request: self._writer.write(
                document,
                annotation_format,
                annotation_path,
                base_resources={
                    resource: self._resource_bytes[
                        _cache_key(resource)
                    ]
                    for resource in resources
                    if self._resource_bytes.get(
                        _cache_key(resource)
                    ) is not None
                },
                precommit=(lambda: validate_sources(_request.precommit)) if vocabulary else _request.precommit,
                **({"shared_classes_path": vocabulary.shared_path} if vocabulary else {}),
            ),
        )
        saved_path, removed = storage_result.writer_result
        self._active_paths[_cache_key(document.image_path)] = saved_path
        self._confirmed_paths[_cache_key(document.image_path)] = saved_path
        if vocabulary:
            self.reserve_yolo_labels(vocabulary.names)
        saved_key = _cache_key(saved_path)
        for resource, fingerprint in storage_result.fingerprints:
            self._resource_fingerprints[_cache_key(resource)] = fingerprint
            self._remember_resource_bytes(resource)
            if _cache_key(resource) == saved_key:
                if fingerprint.exists:
                    self._modified_ns_by_path[saved_key] = fingerprint.modified_ns
                else:
                    self._modified_ns_by_path.pop(saved_key, None)
        if empty_pascal:
            self.record(annotation_path, ())
            self._status_by_path[_cache_key(annotation_path)] = (
                AnnotationStatus(False, False, False, frozenset())
            )
            self._in_memory_labels_by_image.pop(
                _cache_key(document.image_path), None
            )
            return WorkspaceSave(
                annotation_path,
                None,
                removed=removed,
                revision_id=storage_result.revision_id,
                fingerprints=storage_result.fingerprints,
            )

        labels = (box.label for box in document.boxes if box.label)
        self.record(saved_path, labels)
        self._status_by_path[_cache_key(saved_path)] = AnnotationStatus(
            bool(document.boxes),
            document.verified,
            document.questioned,
            frozenset(box.label for box in document.boxes if box.label),
        )
        self._in_memory_labels_by_image.pop(
            _cache_key(document.image_path), None
        )
        return WorkspaceSave(
            saved_path,
            document,
            revision_id=storage_result.revision_id,
            fingerprints=storage_result.fingerprints,
        )

    def save_createml_batch(self, revision_documents, annotation_path):
        """Atomically save the latest immutable revision for many images."""
        annotation_path = os.path.abspath(os.fspath(annotation_path))
        if not annotation_path.lower().endswith(
            AnnotationFormat.CREATE_ML.extension
        ):
            annotation_path += AnnotationFormat.CREATE_ML.extension
        resources = annotation_resources(
            AnnotationFormat.CREATE_ML, annotation_path
        )
        bindings = tuple(
            AnnotationResource(
                resource,
                self._expected_resource_fingerprint(resource),
            )
            for resource in resources
        )
        revision_documents = tuple(
            (
                revision_id,
                self._bind_create_ml_record(document, annotation_path),
            )
            for revision_id, document in revision_documents
        )
        requests = tuple(
            AnnotationSaveRequest(
                image_key=document.image_path,
                revision_id=revision_id,
                target=annotation_path,
                resources=bindings,
                payload=document,
            )
            for revision_id, document in revision_documents
        )
        storage_results = self._storage.save_batch(
            requests,
            lambda _requests: self._writer.write_createml_collection(
                tuple(document for _revision, document in revision_documents),
                annotation_path,
                base_resources={
                    resource: self._resource_bytes[
                        _cache_key(resource)
                    ]
                    for resource in resources
                    if self._resource_bytes.get(
                        _cache_key(resource)
                    ) is not None
                },
                precommit=_requests[0].precommit,
            ),
        )
        for resource, fingerprint in storage_results[0].fingerprints:
            self._modified_ns_by_path[_cache_key(resource)] = fingerprint.modified_ns
            self._resource_fingerprints[_cache_key(resource)] = fingerprint
            self._remember_resource_bytes(resource)
        saves = []
        for storage_result, (_revision, document) in zip(
            storage_results, revision_documents
        ):
            self._active_paths[_cache_key(document.image_path)] = (
                annotation_path
            )
            self._confirmed_paths[_cache_key(document.image_path)] = annotation_path
            saves.append(
                WorkspaceSave(
                    annotation_path,
                    document,
                    revision_id=storage_result.revision_id,
                    fingerprints=storage_result.fingerprints,
                )
            )
        self.record(
            annotation_path,
            (
                box.label
                for _revision, document in revision_documents
                for box in document.boxes
                if box.label
            ),
        )
        for _revision, document in revision_documents:
            self._in_memory_labels_by_image.pop(
                _cache_key(document.image_path), None
            )
        return tuple(saves)

    def scan(self, directory, force=True, progress=None, onerror=None):
        directory = os.path.abspath(os.fspath(directory))
        if (
            not force
            and self._scanned_directory == _cache_key(directory)
        ):
            return self.candidate_labels
        held_fingerprints = {
            key: value
            for key, value in self._resource_fingerprints.items()
            if key in self._held_resources
        }
        held_bytes = {
            key: value
            for key, value in self._resource_bytes.items()
            if key in self._held_resources
        }
        self._candidate_counts = None
        self._records_by_collection.clear()
        self._sources_by_match.clear()
        self._paths_by_stem.clear()
        self._yolo_stems_by_mapping.clear()
        self._sources_by_stem.clear()
        self._labels_by_path.clear()
        self._indexed_yolo_mappings.clear()
        self._status_by_path.clear()
        self._modified_ns_by_path.clear()
        self._resource_fingerprints.clear()
        self._resource_bytes.clear()
        self._resource_fingerprints.update(held_fingerprints)
        self._resource_bytes.update(held_bytes)
        self._ambiguous_annotation_paths.clear()
        self._ambiguous_create_ml_records.clear()
        self._create_ml_paths_by_image_name.clear()
        self._create_ml_paths_by_match_key.clear()
        self._create_ml_resource_keys.clear()
        self._create_ml_labels_by_record.clear()
        self._create_ml_status_by_record.clear()
        format_paths_by_stem = {}
        annotation_paths_by_filename_stem = self._paths_by_stem
        annotation_paths = []
        resource_paths = set()
        class_candidates_by_directory = {}
        for root, _directories, filenames in os.walk(directory, onerror=onerror):
            if progress is not None:
                progress()
            for filename in filenames:
                if progress is not None:
                    progress()
                path = os.path.join(root, filename)
                if is_yolo_class_table(path):
                    resource_paths.add(path)
                    continue
                try:
                    annotation_format = AnnotationFormat.from_path(path)
                except AnnotationDocumentError:
                    continue
                annotation_paths.append((path, annotation_format))
                if annotation_format is AnnotationFormat.YOLO:
                    resource_paths.add(path)
                    if root not in class_candidates_by_directory:
                        class_candidates_by_directory[root] = yolo_class_candidates(
                            path, yolo_dataset_root(path, self._save_dir or self._image_dir)
                        )
                    resource_paths.update(class_candidates_by_directory[root])
                    self._index_yolo_sources(path, class_candidates_by_directory[root])
                else:
                    resource_paths.add(path)

        contents = {}
        for resource in resource_paths:
            if progress is not None:
                progress()
            key = _cache_key(resource)
            try:
                with open(resource, "rb") as source:
                    stat = os.fstat(source.fileno())
                    content = source.read()
            except FileNotFoundError:
                contents[key] = None
                if key not in self._held_resources:
                    self._resource_fingerprints[key] = MISSING_FINGERPRINT
                    self._resource_bytes[key] = None
                continue
            contents[key] = content
            self._modified_ns_by_path[key] = stat.st_mtime_ns
            if key not in self._held_resources:
                self._resource_fingerprints[key] = ResourceFingerprint(
                    exists=True,
                    size=stat.st_size,
                    modified_ns=stat.st_mtime_ns,
                    sha256=hashlib.sha256(content).hexdigest(),
                )
                self._resource_bytes[key] = content

        for resource in resource_paths:
            if progress is not None:
                progress()
            if os.path.basename(resource).casefold() != "classes.txt":
                continue
            content = contents.get(_cache_key(resource))
            if content is not None:
                try:
                    self.reserve_yolo_labels(
                        decode_yolo_classes(content)
                    )
                except UnicodeError:
                    pass

        classes_by_directory = {}
        for annotation_path, annotation_format in annotation_paths:
            if progress is not None:
                progress()
            path_key = _cache_key(annotation_path)
            content = contents.get(path_key)
            if content is None:
                continue
            related = {}
            if annotation_format is AnnotationFormat.YOLO:
                try:
                    label_dir = os.path.dirname(annotation_path)
                    if label_dir not in classes_by_directory:
                        mapping = resolve_yolo_classes(
                            annotation_path,
                            candidates=class_candidates_by_directory[label_dir],
                            dataset_root=yolo_dataset_root(annotation_path, self._save_dir or self._image_dir),
                            read_content=lambda path: contents.get(_cache_key(path)),
                            allow_missing=True,
                        )
                        classes_by_directory[label_dir] = mapping.names
                        if mapping.requires_confirmation:
                            self._indexed_yolo_mappings[(mapping.source, mapping.content_digest)] = mapping
                    classes = classes_by_directory[label_dir]
                    self.reserve_yolo_labels(classes)
                    related["classes.txt"] = "\n".join(classes).encode("utf8")
                except AnnotationDocumentError:
                    related["classes.txt"] = b""
            status = AnnotationDocument.inspect_content(
                annotation_path,
                content,
                related_content=related,
            )
            path_key = _cache_key(annotation_path)
            self._status_by_path[path_key] = status
            self._labels_by_path[path_key] = set(
                status.labels
            )
            if annotation_format is AnnotationFormat.CREATE_ML:
                self._record_create_ml_resource(
                    annotation_path, content=content
                )
            stem_key = _cache_key(
                os.path.splitext(annotation_path)[0]
            )
            format_paths_by_stem.setdefault(
                stem_key,
                set(),
            ).add(path_key)
            annotation_paths_by_filename_stem.setdefault(
                os.path.splitext(
                    os.path.basename(annotation_path)
                )[0].casefold(),
                set(),
            ).add(path_key)
        for paths in format_paths_by_stem.values():
            if len(paths) > 1:
                self._ambiguous_annotation_paths.update(paths)
        for source in self._create_ml_labels_by_record:
            if progress is not None:
                progress()
            source_path, image_name = source
            image_stem = _filename_stem(image_name)
            competing_paths = {
                path
                for path in annotation_paths_by_filename_stem.get(
                    image_stem, ()
                )
                if path != source_path
            }
            if competing_paths:
                self._ambiguous_create_ml_records.add(source)
                self._ambiguous_annotation_paths.update(competing_paths)
        self._scanned_directory = _cache_key(directory)
        return self.candidate_labels

    def adopt_index(self, indexed_workspace, *, take_ownership=False):
        """Adopt a completed session index without replacing live edit state."""
        for mapping in indexed_workspace._indexed_yolo_mappings.values():
            self.confirm_class_mapping(mapping)

        held_fingerprints = {
            key: self._resource_fingerprints.get(key)
            for key in self._held_resources
        }
        held_bytes = {
            key: self._resource_bytes.get(key)
            for key in self._held_resources
        }
        for name in (
            "_paths_by_stem",
            "_yolo_stems_by_mapping",
            "_sources_by_stem",
            "_sources_by_match",
            "_records_by_collection",
            "_candidate_counts",
            "_labels_by_path",
            "_status_by_path",
            "_modified_ns_by_path",
            "_resource_fingerprints",
            "_resource_bytes",
            "_ambiguous_annotation_paths",
            "_create_ml_paths_by_image_name",
            "_create_ml_paths_by_match_key",
            "_create_ml_resource_keys",
            "_create_ml_labels_by_record",
            "_create_ml_status_by_record",
            "_ambiguous_create_ml_records",
            "_yolo_vocabulary",
            "_scanned_directory",
        ):
            value = getattr(indexed_workspace, name)
            if take_ownership:
                # The worker has finished building this snapshot and will never
                # publish or mutate it again. Detach it without a GUI-thread copy.
                setattr(indexed_workspace, name, type(value)() if isinstance(value, (dict, set, list)) else None)
            elif isinstance(value, Counter):
                value = value.copy()
            elif isinstance(value, dict):
                value = {
                    key: item.copy() if isinstance(item, (set, list)) else item
                    for key, item in value.items()
                }
            elif isinstance(value, set):
                value = set(value)
            elif isinstance(value, list):
                value = list(value)
            setattr(self, name, value)
        self._resource_fingerprints.update(
            (key, value) for key, value in held_fingerprints.items()
            if value is not None
        )
        self._resource_bytes.update(held_bytes)
        return self.candidate_labels

    def _refresh_ambiguity(self, stem):
        """Reconsider only competing documents with the affected image name."""
        paths = self._paths_by_stem.get(stem, set())
        sources = self._sources_by_stem.get(stem, set())
        self._ambiguous_annotation_paths.difference_update(paths)
        self._ambiguous_create_ml_records.difference_update(sources)
        if len(paths) > 1:
            counts = Counter(os.path.splitext(path)[0] for path in paths)
            self._ambiguous_annotation_paths.update(
                path for path in paths if counts[os.path.splitext(path)[0]] > 1
            )
        for source in sources:
            competing = paths - {source[0]}
            if competing:
                self._ambiguous_create_ml_records.add(source)
                self._ambiguous_annotation_paths.update(competing)
        self._candidate_counts = None

    def _replace_labels(self, key, labels):
        stem = _filename_stem(key)
        paths = self._paths_by_stem.setdefault(stem, set())
        if key not in paths:
            paths.add(key)
            if len(paths) > 1 or stem in self._sources_by_stem:
                self._refresh_ambiguity(stem)
        if (self._candidate_counts is not None and key not in self._create_ml_resource_keys
                and key not in self._ambiguous_annotation_paths):
            self._candidate_counts.subtract(self._labels_by_path.get(key, ()))
            self._candidate_counts.update(labels)
        self._labels_by_path[key] = set(labels)

    def record(self, annotation_path, labels):
        if str(annotation_path).lower().endswith(
            AnnotationFormat.CREATE_ML.extension
        ) and os.path.isfile(annotation_path):
            self._status_by_path.pop(_cache_key(annotation_path), None)
            self._record_create_ml_resource(annotation_path)
            return self.candidate_labels
        self._replace_labels(_cache_key(annotation_path), {
            label.strip()
            for label in labels
            if label and label.strip()
        })
        return self.candidate_labels

    def record_document(self, image_path, annotation_path, labels):
        image_key = _cache_key(image_path)
        annotation_path = os.path.abspath(
            os.fspath(annotation_path)
        )
        self._active_paths[image_key] = annotation_path
        labels = frozenset(
            label.strip()
            for label in labels
            if label and label.strip()
        )
        if not annotation_path.lower().endswith(
            AnnotationFormat.CREATE_ML.extension
        ):
            self._status_by_path[_cache_key(annotation_path)] = (
                AnnotationStatus(bool(labels), False, False, labels)
            )
        if annotation_path.lower().endswith(
            AnnotationFormat.CREATE_ML.extension
        ):
            path_key = _cache_key(annotation_path)
            matching_sources = tuple(self._matching_sources(path_key, image_path))
            record_key = (
                matching_sources[0][1]
                if len(matching_sources) == 1
                else normalize_image_reference(
                    os.path.basename(image_path)
                )
            )
            self._in_memory_labels_by_image[image_key] = (
                path_key,
                record_key,
                labels,
            )
            return self.candidate_labels
        self._in_memory_labels_by_image[image_key] = (
            _cache_key(annotation_path),
            normalize_image_reference(os.path.basename(image_path)),
            labels,
        )
        return self.candidate_labels

    def collection_references(self, path):
        return tuple(name for name, _ in self._records_by_collection.get(_cache_key(path), ()))

    def _forget_path(self, path):
        key = _cache_key(path)
        if key in self._create_ml_resource_keys:
            self._forget_collection(path)
        if key in self._labels_by_path:
            self._replace_labels(key, ())
            self._labels_by_path.pop(key)
        stem = _filename_stem(key)
        paths = self._paths_by_stem.get(stem)
        if paths and key in paths:
            paths.remove(key)
            self._ambiguous_annotation_paths.discard(key)
            if paths or stem in self._sources_by_stem:
                self._refresh_ambiguity(stem)
            if not paths:
                self._paths_by_stem.pop(stem)
        self._status_by_path.pop(key, None)
        self._modified_ns_by_path.pop(key, None)

    def _forget_collection(self, path):
        key = _cache_key(path)
        self._candidate_counts = None
        self._create_ml_resource_keys.discard(key)
        for name, matches in self._records_by_collection.pop(key, ()):
            source = (key, name)
            self._create_ml_labels_by_record.pop(source, None)
            self._create_ml_status_by_record.pop(source, None)
            self._ambiguous_create_ml_records.discard(source)
            stem = _filename_stem(name)
            sources = self._sources_by_stem.get(stem)
            if sources:
                sources.discard(source)
                if not sources:
                    self._sources_by_stem.pop(stem)
                if stem in self._paths_by_stem:
                    self._refresh_ambiguity(stem)
            for match in matches:
                self._sources_by_match.pop((key, match), None)
                self._create_ml_status_by_record.pop((key, match), None)
            for index, keys in (
                (self._create_ml_paths_by_image_name, (name,)),
                (self._create_ml_paths_by_match_key, matches),
            ):
                for lookup in keys:
                    paths = index.get(lookup)
                    if paths:
                        paths.difference_update({p for p in paths if _cache_key(p) == key})
                        if not paths:
                            index.pop(lookup)

    def _record_create_ml_resource(self, annotation_path, content=None):
        path = os.path.abspath(os.fspath(annotation_path))
        path_key = _cache_key(path)
        self._forget_collection(path)
        self._create_ml_resource_keys.add(path_key)
        records = self._records_by_collection[path_key] = []
        try:
            # Even an invalid collection may identify images by reference.
            # Keep those links so opening them reports the validation error.
            collection = (
                CreateMLAnnotationCollection.read(path, content=content)
                if content is not None else CreateMLAnnotationCollection.read(path)
            )
        except (OSError, CreateMLCollectionError):
            return
        for record in collection.records:
            image_name_key = record.identity.reference_key
            matches = _create_ml_match_keys(path, record.reference)
            records.append((image_name_key, matches))
            stem = _filename_stem(image_name_key)
            self._sources_by_stem.setdefault(stem, set()).add((path_key, image_name_key))
            if stem in self._paths_by_stem:
                self._refresh_ambiguity(stem)
            for match in matches:
                self._sources_by_match.setdefault((path_key, match), set()).add(
                    (path_key, image_name_key)
                )
            self._create_ml_paths_by_image_name.setdefault(
                image_name_key, set()
            ).add(path)
            # A single-record a.json referring to a.png is a per-image
            # document. Resolve it through the workspace's directory mapping,
            # rather than offering it to every a.png in other subdirectories.
            sidecar = (
                len(collection.records) == 1
                and "\\" not in image_name_key
                and os.path.splitext(image_name_key)[0]
                == os.path.splitext(os.path.basename(path))[0].casefold()
            )
            if not sidecar:
                for match_key in matches:
                    self._create_ml_paths_by_match_key.setdefault(
                        match_key, set()
                    ).add(path)
            status = self._status_by_path.get(path_key)
            if status is not None and status.invalid:
                self._create_ml_labels_by_record[(path_key, image_name_key)] = set()
                continue
            self._create_ml_labels_by_record[
                (path_key, image_name_key)
            ] = set(record.labels)
            self._create_ml_status_by_record[
                (path_key, image_name_key)
            ] = AnnotationStatus(
                record.has_annotations,
                record.verified,
                record.questioned,
                frozenset(record.labels),
            )
            for match_key in matches:
                self._create_ml_status_by_record[
                    (path_key, match_key)
                ] = self._create_ml_status_by_record[
                    (path_key, image_name_key)
                ]

    def _bind_create_ml_record(self, document, annotation_path):
        if document.create_ml_record_name:
            return document
        path = os.path.abspath(os.fspath(annotation_path))
        content = self._resource_bytes.get(_cache_key(path))
        try:
            collection = (
                CreateMLAnnotationCollection.read(
                    path, content=content
                )
                if content is not None
                else CreateMLAnnotationCollection.read(
                    path, missing_ok=True
                )
            )
        except FileNotFoundError:
            return document
        except CreateMLCollectionFormatError:
            return document
        except (OSError, CreateMLCollectionError) as error:
            raise AnnotationDocumentError(
                "Could not resolve CreateML record identity: %s" % error
            ) from error
        if not len(collection):
            return document
        try:
            record = collection.resolve(document.image_path)
        except CreateMLCollectionError as error:
            raise AnnotationDocumentError(
                str(error)
            ) from error
        return replace(
            document, create_ml_record_name=record.reference
        )

    def _document_paths_for_image(self, image_path):
        paths = [
            stem + fmt.extension
            for stem in self._annotation_stems_for_image(image_path)
            for fmt in AnnotationFormat
            if fmt is not AnnotationFormat.YOLO or not is_yolo_class_table(stem + fmt.extension)
        ]
        if not self._create_ml_paths_by_match_key:
            return tuple(paths)
        matched = set()
        for key in _image_match_keys(image_path):
            matched.update(self._create_ml_paths_by_match_key.get(key, ()))
        for path in sorted(matched, key=lambda value: value.casefold()):
            if path not in paths:
                paths.append(path)
        return tuple(paths)

    def _create_ml_status_for_image(self, annotation_path, image_path):
        path_key = _cache_key(annotation_path)
        matches = []
        for key in _image_match_keys(image_path):
            status = self._create_ml_status_by_record.get((path_key, key))
            if status is not None and status not in matches:
                matches.append(status)
        return _merge_statuses(matches) if matches else None

    def accept_resource_fingerprints(self, resources):
        """Adopt verified external identities for an explicit overwrite."""
        for resource in resources:
            self._resource_fingerprints[_cache_key(resource)] = (
                fingerprint_path(resource)
            )

    def create_ml_image_count(self, annotation_path):
        """Count the complete retained/current collection, including unopened images."""
        return len(self.create_ml_image_names(annotation_path))

    def create_ml_image_names(
        self, annotation_path, include_external=True
    ):
        path = os.path.abspath(os.fspath(annotation_path))
        content = self._resource_bytes.get(_cache_key(path))
        names = []
        if content is not None:
            try:
                names.extend(
                    CreateMLAnnotationCollection.read(
                        path, content=content
                    ).normalized_references
                )
            except CreateMLCollectionError:
                pass
        if include_external or content is None:
            try:
                names.extend(
                    CreateMLAnnotationCollection.read(
                        path
                    ).normalized_references
                )
            except (OSError, CreateMLCollectionError):
                pass
        return tuple(dict.fromkeys(names))

    def create_ml_image_keys(self, annotation_path, image_keys):
        identities = tuple(
            CreateMLRecordIdentity(annotation_path, reference)
            for reference in self.create_ml_image_names(annotation_path)
        )
        return tuple(
            image_key
            for image_key in image_keys
            if any(identity.matches(image_key) for identity in identities)
        )

    @staticmethod
    def validate_create_ml_resource(annotation_path):
        try:
            collection = CreateMLAnnotationCollection.read(
                annotation_path,
                strict=True,
            )
        except (OSError, CreateMLCollectionError) as error:
            raise AnnotationDocumentError(
                str(error)
            ) from error
        return collection.records

    def hold_resource(self, path, owner=None):
        key = _cache_key(path)
        if owner is None:
            owner = ("anonymous", key)
        self._held_resources.setdefault(key, set()).add(owner)

    def release_resource(self, path, owner=None):
        key = _cache_key(path)
        owners = self._held_resources.get(key)
        if not owners:
            return
        if owner is None:
            owner = ("anonymous", key)
        owners.discard(owner)
        if not owners:
            self._held_resources.pop(key, None)

    def refresh_resource(self, path):
        key = _cache_key(path)
        self._resource_fingerprints[key] = fingerprint_path(path)
        self._remember_resource_bytes(path)

    def apply_transaction_resources(self, fingerprints, contents):
        for key, fingerprint in fingerprints.items():
            self._resource_fingerprints[key] = fingerprint
        for key, content in contents.items():
            self._resource_bytes[key] = content

    def _remember_resource_bytes(self, resource):
        key = _cache_key(resource)
        try:
            with open(resource, "rb") as source:
                self._resource_bytes[key] = source.read()
        except FileNotFoundError:
            self._resource_bytes[key] = None

    def delete(self, image_path, remover=None):
        """Remove active-location annotations and update label discovery.

        File-list operations use AnnotationFileService for the broader
        both-location and shared-CreateML policy. This method remains as the
        recoverable compatibility boundary for workspace callers.
        """
        if remover is None:
            raise ValueError(
                "annotation deletion requires a recoverable remover"
            )
        removed = []
        for annotation_path in self._paths_for_image(image_path):
            if is_yolo_class_table(annotation_path):
                continue
            if os.path.isfile(annotation_path):
                ensure_annotation_owner(image_path, annotation_path, self._save_dir, self._image_dir)
                remover(annotation_path)
                removed.append(annotation_path)
            self._forget_path(annotation_path)
        return tuple(removed)

    def _paths_for_image(self, image_path):
        stems = self._annotation_stems_for_image(image_path)
        if len(stems) == 1:
            return tuple(stems[0] + fmt.extension for fmt in AnnotationFormat)
        return tuple(
            next(
                (stem + annotation_format.extension for stem in stems
                 if os.path.isfile(stem + annotation_format.extension)),
                stems[0] + annotation_format.extension,
            )
            for annotation_format in AnnotationFormat
        )

    def _annotation_stems_for_image(self, image_path):
        return annotation_stems_for_image(image_path, self._save_dir, self._image_dir)


def annotation_stems_for_image(image_path, save_dir=None, image_dir=None):
    image_path = os.path.abspath(os.fspath(image_path))
    stem = os.path.splitext(image_path)[0]
    if not save_dir:
        return (stem,)
    save_dir = os.path.abspath(os.fspath(save_dir))
    flat = os.path.join(save_dir, os.path.basename(stem))
    image_dir = _mapping_root(image_path, save_dir, image_dir)
    if image_dir:
        try:
            relative = os.path.relpath(stem, image_dir)
        except ValueError:
            relative = os.pardir
        if relative != os.pardir and not relative.startswith(os.pardir + os.sep):
            mapped = os.path.join(save_dir, relative)
            if _cache_key(mapped) != _cache_key(flat):
                return (mapped, flat)
    return (flat,)


def _mapping_root(image_path, save_dir, image_dir):
    # Opening images/train against labels still uses the entire images root.
    if save_dir and Path(save_dir).name.casefold() == "labels":
        for parent in Path(image_path).parents:
            if parent.name.casefold() == "images":
                return str(parent)
    return image_dir


_IMAGE_SUFFIXES = frozenset({
    ".bmp", ".cur", ".gif", ".icns", ".ico", ".jpeg", ".jpg", ".pbm", ".pgm",
    ".png", ".ppm", ".svg", ".svgz", ".tga", ".tif", ".tiff", ".wbmp", ".webp",
    ".xbm", ".xpm", ".jfif", ".avif",
})


def ensure_annotation_owner(image_path, annotation_path, save_dir=None, image_dir=None):
    """Refuse ambiguous implicit single-image targets. JSON owns individual records."""
    if is_yolo_class_table(annotation_path):
        raise AnnotationDocumentError("Class table: %s" % annotation_path)
    target = Path(annotation_path).absolute()
    image = Path(image_path).absolute()
    if (target.suffix.casefold() not in {".xml", ".txt"}
            or os.path.normcase(target.stem) != os.path.normcase(image.stem)):
        return

    # A legacy flat annotation may be referenced by images in several splits.
    root = _mapping_root(image, save_dir, image_dir)
    recursive = (root and save_dir and target.parent == Path(save_dir).absolute()
                 and image.is_relative_to(Path(root).absolute()))
    def raise_error(error):
        raise error

    if recursive:
        locations = ((directory, names) for directory, _, names in os.walk(root, onerror=raise_error))
    elif image.parent.is_dir():
        locations = ((image.parent, os.listdir(image.parent)),)
    else:
        return
    owners = [str(image)]
    prefix = image.stem.casefold() + "."
    for directory, names in locations:
        for name in names:
            if not name.casefold().startswith(prefix):
                continue
            candidate = Path(directory) / name
            if (candidate != image and os.path.normcase(candidate.stem) == os.path.normcase(image.stem)
                    and candidate.suffix.casefold() in _IMAGE_SUFFIXES and candidate.is_file()):
                owners.append(str(candidate))
    if len(owners) > 1:
        raise AnnotationDocumentError("Ambiguous annotation %s: %s" % (target, ", ".join(owners)))


def _filename_stem(path):
    return os.path.splitext(os.path.basename(path.replace("\\", "/")))[0].casefold()


def _cache_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _create_ml_match_keys(collection_path, reference):
    reference_key = normalize_image_reference(reference)
    if is_absolute_image_reference(reference):
        return (("absolute", reference_key),)
    if "\\" not in reference_key:
        return (("basename", reference_key),)
    resolved = normalize_image_reference(os.path.abspath(os.path.join(
        os.path.dirname(collection_path),
        *reference_key.split("\\"),
    )))
    return (
        ("suffix", reference_key),
        ("absolute", resolved),
    )


def _image_match_keys(image_path):
    normalized = normalize_image_reference(os.path.abspath(os.fspath(image_path)))
    parts = normalized.split("\\")
    keys = [
        ("absolute", normalized),
        ("basename", parts[-1]),
    ]
    keys.extend(
        ("suffix", "\\".join(parts[index:]))
        for index in range(1, len(parts) - 1)
    )
    return tuple(keys)


def _merge_statuses(statuses):
    labels = set()
    for status in statuses:
        labels.update(status.labels)
    questioned = any(status.questioned for status in statuses)
    return AnnotationStatus(
        has_annotations=any(
            status.has_annotations for status in statuses
        ),
        verified=(
            not questioned
            and any(status.verified for status in statuses)
        ),
        questioned=questioned,
        labels=frozenset(labels),
        invalid=any(status.invalid for status in statuses),
    )


def annotation_resources(annotation_format, annotation_path, *, dataset_root=None):
    annotation_path = os.path.abspath(os.fspath(annotation_path))
    if annotation_format is AnnotationFormat.YOLO:
        try:
            resources = resolve_yolo_classes(
                annotation_path, allow_missing=True, dataset_root=dataset_root
            ).resources
        except AnnotationDocumentError:
            resources = yolo_class_candidates(annotation_path, dataset_root)
        return (annotation_path, *resources)
    return (annotation_path,)
