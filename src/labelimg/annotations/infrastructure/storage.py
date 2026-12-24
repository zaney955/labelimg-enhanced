"""Physical annotation resource identity and save coordination."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import os
import shutil
import tempfile
import threading
import time
import uuid

from labelimg.annotations.domain.model import AnnotationDocumentError
from labelimg.annotations.infrastructure.document import save_document
from labelimg.annotations.infrastructure.formats.yolo_classes import (
    read_class_content,
    resolve_yolo_classes,
)
from labelimg.platform.recovery import MISSING_FINGERPRINT, RecoveryError, ResourceFingerprint


@dataclass(frozen=True)
class ImageFingerprint:
    exists: bool
    dimensions: tuple = (0, 0)
    size: int = 0
    modified_ns: int = 0
    sha256: str = ""


@dataclass(frozen=True)
class AnnotationResource:
    path: str
    expected_fingerprint: ResourceFingerprint | None = None


@dataclass(frozen=True)
class AnnotationSaveRequest:
    image_key: str
    revision_id: int
    target: str
    resources: tuple
    payload: object = None
    precommit: object = None

    def __post_init__(self):
        if not all(
            isinstance(resource, AnnotationResource)
            for resource in self.resources
        ):
            raise TypeError(
                "resources must contain AnnotationResource values"
            )


@dataclass(frozen=True)
class AnnotationSaveResult:
    image_key: str
    revision_id: int
    target: str
    fingerprints: tuple
    writer_result: object = None


class AnnotationStorageError(RuntimeError):
    pass


class AnnotationStorageConflict(AnnotationStorageError):
    def __init__(self, mismatches, *, backups=()):
        self.backups = tuple(backups)
        self.mismatches = tuple(mismatches)
        super().__init__(
            "annotation resources changed outside LabelImg: %s"
            % ", ".join(path for path, _expected, _actual in self.mismatches)
            + ("\nOriginal backups: " + ", ".join(self.backups) if self.backups else "")
        )


class AnnotationStorageCoordinator:
    """Serialize writes by every physical resource they touch."""

    def __init__(self):
        self._lock_guard = threading.Lock()
        self._resource_locks = {}

    def save(self, request, writer):
        return self.save_batch(
            (request,),
            lambda requests: writer(requests[0]),
        )[0]

    def save_batch(self, requests, writer):
        requests = tuple(requests)
        if not requests:
            return ()
        resources = tuple(
            sorted(
                {
                    _resource_key(resource.path)
                    for request in requests
                    for resource in request.resources
                }
            )
        )
        locks = self._locks_for(resources)
        for lock in locks:
            lock.acquire()
        try:
            self._verify_expected(requests)
            guarded_requests = tuple(
                replace(
                    request,
                    precommit=lambda: self._verify_expected(requests),
                )
                for request in requests
            )
            writer_result = writer(guarded_requests)
            results = []
            for request in requests:
                fingerprints = tuple(
                    (resource.path, fingerprint_path(resource.path))
                    for resource in request.resources
                )
                results.append(
                    AnnotationSaveResult(
                        image_key=request.image_key,
                        revision_id=request.revision_id,
                        target=request.target,
                        fingerprints=fingerprints,
                        writer_result=writer_result,
                    )
                )
            return tuple(results)
        finally:
            for lock in reversed(locks):
                lock.release()

    @staticmethod
    def _verify_expected(requests):
        expected_by_key = {}
        path_by_key = {}
        for request in requests:
            for resource in request.resources:
                key = _resource_key(resource.path)
                expected = resource.expected_fingerprint
                if (
                    key in expected_by_key
                    and expected_by_key[key] != expected
                ):
                    raise AnnotationStorageError(
                        "batch has inconsistent expected fingerprints for %s"
                        % resource.path
                    )
                expected_by_key[key] = expected
                path_by_key[key] = resource.path
        mismatches = []
        for key, expected in expected_by_key.items():
            if expected is None:
                continue
            path = path_by_key[key]
            actual = fingerprint_path(path)
            if actual != expected:
                mismatches.append((path, expected, actual))
        if mismatches:
            raise AnnotationStorageConflict(mismatches)

    def lease(self, resources):
        return _ResourceLease(
            self._locks_for(
                tuple(
                    sorted(
                        {_resource_key(path) for path in resources}
                    )
                )
            )
        )

    def _locks_for(self, resources):
        with self._lock_guard:
            return tuple(
                self._resource_locks.setdefault(
                    resource,
                    threading.RLock(),
                )
                for resource in resources
            )


class _ResourceLease:
    def __init__(self, locks):
        self._locks = locks

    def __enter__(self):
        for lock in self._locks:
            lock.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        for lock in reversed(self._locks):
            lock.release()
        return False


def fingerprint_path(path):
    """Return a content-sensitive identity, including explicit absence."""
    path = os.path.abspath(os.fspath(path))
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return MISSING_FINGERPRINT
    digest = hashlib.sha256()
    with open(path, "rb") as resource:
        for chunk in iter(lambda: resource.read(1024 * 1024), b""):
            digest.update(chunk)
    return ResourceFingerprint(
        exists=True,
        size=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        sha256=digest.hexdigest(),
    )


def fingerprint_image(path, dimensions):
    resource = fingerprint_path(path)
    return ImageFingerprint(
        exists=resource.exists,
        dimensions=tuple(int(value) for value in dimensions),
        size=resource.size,
        modified_ns=resource.modified_ns,
        sha256=resource.sha256,
    )


def _resource_key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


class AtomicAnnotationWriter:
    """Stage complete format outputs and commit peer resources atomically."""

    def write(
        self,
        document,
        annotation_format,
        target,
        base_resources=None,
        precommit=None,
        shared_classes_path=None,
    ):
        from dataclasses import replace

        from labelimg.annotations.domain.model import AnnotationFormat

        target = _target_with_extension(target, annotation_format.extension)
        base_resources = base_resources or {}
        os.makedirs(os.path.dirname(target) or os.curdir, exist_ok=True)
        if (
            annotation_format is AnnotationFormat.PASCAL_VOC
            and not document.boxes
            and not document.verified
            and not document.questioned
        ):
            removed = os.path.isfile(target)
            if removed:
                if precommit is not None:
                    precommit()
                _atomic_remove(target)
            return target, removed

        if annotation_format is AnnotationFormat.YOLO:
            staging_dir = tempfile.mkdtemp(
                prefix=".labelimg-yolo-",
                dir=os.path.dirname(target) or os.curdir,
            )
            try:
                staged_target = os.path.join(
                    staging_dir,
                    os.path.basename(target),
                )
                classes_target = os.path.join(
                    os.path.dirname(target),
                    "classes.txt",
                )
                existing_classes = list(
                    resolve_yolo_classes(
                        target,
                        read_content=lambda path: (
                            base_resources[path]
                            if path in base_resources else read_class_content(path)
                        ),
                        allow_missing=True,
                    ).names
                )
                stable_classes = _stable_labels(
                    existing_classes
                    + list(document.class_names)
                    + [box.label for box in document.boxes]
                )
                staged_document = replace(
                    document,
                    class_names=tuple(stable_classes),
                )
                staged_classes = os.path.join(staging_dir, "classes.txt")
                # Seed the staged pair with the target's authoritative mapping.
                # Otherwise a split-local vocabulary could fall back to a
                # different labels-root mapping while writing the temp file.
                try:
                    with open(staged_classes, "w", encoding="utf8") as classes_file:
                        classes_file.write("\n".join(stable_classes))
                except (OSError, UnicodeError) as error:
                    raise AnnotationDocumentError(str(error)) from error
                save_document(
                    staged_document,
                    staged_target,
                    annotation_format,
                )
                pairs = [(staged_target, target), (staged_classes, classes_target)]
                if shared_classes_path and _resource_key(shared_classes_path) != _resource_key(classes_target):
                    pairs.append((staged_classes, shared_classes_path))
                # Each destination needs its own staged file: os.replace
                # consumes the source on the first commit.
                if len(pairs) > 2:
                    staged_shared = os.path.join(staging_dir, "shared-classes.txt")
                    shutil.copyfile(staged_classes, staged_shared)
                    pairs[-1] = (staged_shared, shared_classes_path)
                if precommit is not None:
                    precommit()
                _atomic_commit_staged(pairs)
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
            return target, False

        staged = _peer_temp_path(target)
        try:
            if (
                annotation_format is AnnotationFormat.CREATE_ML
            ):
                if target in base_resources:
                    with open(staged, "wb") as staged_file:
                        staged_file.write(base_resources[target])
                elif os.path.isfile(target):
                    shutil.copy2(target, staged)
            save_document(document, staged, annotation_format)
            if precommit is not None:
                precommit()
            _atomic_commit_staged(((staged, target),))
        finally:
            if os.path.exists(staged):
                os.remove(staged)
        return target, False

    def write_createml_collection(
        self,
        documents,
        target,
        base_resources=None,
        precommit=None,
    ):
        from labelimg.annotations.domain.model import AnnotationFormat

        target = _target_with_extension(
            target, AnnotationFormat.CREATE_ML.extension
        )
        base_resources = base_resources or {}
        os.makedirs(os.path.dirname(target) or os.curdir, exist_ok=True)
        staged = _peer_temp_path(target)
        try:
            if target in base_resources:
                with open(staged, "wb") as staged_file:
                    staged_file.write(base_resources[target])
            elif os.path.isfile(target):
                shutil.copy2(target, staged)
            for document in documents:
                save_document(document, staged, AnnotationFormat.CREATE_ML)
            if precommit is not None:
                precommit()
            _atomic_commit_staged(((staged, target),))
        finally:
            if os.path.exists(staged):
                os.remove(staged)
        return target, False


def _target_with_extension(path, extension):
    path = os.path.abspath(os.fspath(path))
    return path if path.lower().endswith(extension) else path + extension


def _peer_temp_path(target):
    directory = os.path.dirname(target) or os.curdir
    stem, extension = os.path.splitext(os.path.basename(target))
    return os.path.join(
        directory,
        ".%s.%s.tmp%s" % (stem, uuid.uuid4().hex, extension),
    )


def _atomic_remove(target):
    backup = _peer_temp_path(target) + ".remove"
    os.replace(target, backup)
    try:
        os.remove(backup)
        log = _publication_log.get()
        if log is not None:
            log[target] = MISSING_FINGERPRINT
    except Exception:
        if not os.path.exists(target) and os.path.exists(backup):
            os.replace(backup, target)
        raise


_publication_log = ContextVar("annotation_publications", default=None)


@contextmanager
def track_publications():
    """Track only physically published files, excluding read-only dependencies."""
    published = {}
    token = _publication_log.set(published)
    try:
        yield published
    finally:
        _publication_log.reset(token)


def _atomic_commit_staged(staged_pairs, replace=os.replace):
    staged_pairs = tuple(
        (os.path.abspath(staged), os.path.abspath(target))
        for staged, target in staged_pairs
    )
    # Capture our own version before os.replace. Reading the destination
    # afterwards could give us a concurrent writer's version instead.
    log = _publication_log.get()
    if log is not None:
        identities = {target: fingerprint_path(staged) for staged, target in staged_pairs}
    if len(staged_pairs) == 1:
        staged, target = staged_pairs[0]
        replace(staged, target)
        if log is not None:
            log.update(identities)
        return

    backups = {}
    committed = []
    try:
        for _staged, target in staged_pairs:
            if os.path.exists(target):
                backup = _peer_temp_path(target) + ".backup"
                shutil.copy2(target, backup)
                backups[target] = backup
        for staged, target in staged_pairs:
            replace(staged, target)
            committed.append(target)
    except Exception:
        rollback_errors = []
        for target in reversed(committed):
            try:
                backup = backups.get(target)
                if backup is not None and os.path.exists(backup):
                    replace(backup, target)
                elif os.path.exists(target):
                    os.remove(target)
            except Exception as error:
                rollback_errors.append(error)
        for target, backup in reversed(tuple(backups.items())):
            try:
                if target not in committed and os.path.exists(backup):
                    os.remove(backup)
                elif os.path.exists(backup):
                    replace(backup, target)
            except Exception as error:
                rollback_errors.append(error)
        if rollback_errors:
            raise AnnotationStorageError(
                "atomic annotation rollback failed: %s"
                % rollback_errors[0]
            )
        raise
    else:
        if log is not None:
            log.update(identities)
        for backup in backups.values():
            try:
                if os.path.exists(backup):
                    os.remove(backup)
            except OSError:
                # The new resources are already committed. A locked backup
                # must not make callers retain a stale saved baseline.
                pass


_REPLACE_RETRY_DELAYS = (0.05, 0.10, 0.20, 0.40)


def _replace_with_retry(source, target, verify=None):
    """Retry transient Windows sharing failures around atomic replacement."""
    for delay in (*_REPLACE_RETRY_DELAYS, None):
        try:
            if verify is not None:
                verify()
            os.replace(source, target)
            return
        except OSError as error:
            transient = (
                isinstance(error, PermissionError)
                or getattr(error, 'winerror', None) in (5, 32, 33)
            )
            if delay is None or not transient:
                raise
            time.sleep(delay)


def restore_resources(contents, fingerprints=(), *, only_if=None, restored=None):
    """Restore owned versions only, rechecking after each sharing violation."""
    original = dict(fingerprints)
    errors, conflicts, backups = [], [], []
    for path, content in contents:
        def verify(path=path):
            if only_if is not None:
                actual = fingerprint_path(path)
                if actual != only_if[path]:
                    raise AnnotationStorageConflict(((path, only_if[path], actual),))

        try:
            if content is None:
                verify()
                if os.path.exists(path):
                    os.remove(path)
                if restored is not None:
                    restored[path] = MISSING_FINGERPRINT
                continue
            descriptor, staged = tempfile.mkstemp(prefix=".labelimg-relabel-", dir=os.path.dirname(path))
            try:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(content)
                prior = original.get(path)
                if prior is not None and prior.exists:
                    os.utime(staged, ns=(os.stat(staged).st_atime_ns, prior.modified_ns))
                identity = fingerprint_path(staged) if restored is not None else None
                try:
                    _replace_with_retry(staged, path, verify)
                except (AnnotationStorageConflict, OSError):
                    backups.append(staged)
                    raise
                if restored is not None:
                    restored[path] = identity
            finally:
                if staged not in backups and os.path.exists(staged):
                    os.remove(staged)
        except AnnotationStorageConflict as conflict:
            conflicts.extend(conflict.mismatches)
        except Exception as error:
            errors.append("%s: %s" % (path, error))
    if errors:
        raise RecoveryError("Annotation rollback failed: %s" % "; ".join((*errors, *backups)))
    if conflicts:
        raise AnnotationStorageConflict(conflicts, backups=backups)


def _stable_labels(labels):
    result = []
    seen = set()
    for label in labels:
        if label and label not in seen:
            seen.add(label)
            result.append(label)
    return result
