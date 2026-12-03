"""Recoverable file removal on local and network Windows drives."""

from ctypes import (
    POINTER,
    byref,
    c_int,
    c_uint,
    c_ulong,
    c_void_p,
    c_wchar_p,
)
import ntpath
import os
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


_batch_probes = ContextVar('labelimg_recycle_batch_probes', default=None)


@contextmanager
def recycle_batch():
    """Reuse successful location probes only for this synchronous operation."""
    token = _batch_probes.set(set())
    try:
        yield
    finally:
        _batch_probes.reset(token)


CLSID_FILE_OPERATION = "{3AD05575-8857-4850-9277-11B85BDB8E09}"
IID_I_FILE_OPERATION = "{947AAB5F-0A5C-4C13-B4D6-4BF7836FC9F8}"
IID_I_FILE_OPERATION_PROGRESS_SINK = (
    "{04B0F1A7-9490-44BC-96E1-4296A31252E2}"
)
IID_I_SHELL_ITEM = "{43826D1E-E718-42EE-BC55-A1E261C37BFE}"

FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000
FOFX_RECYCLEONDELETE = 0x00080000
FOFX_ADDUNDORECORD = 0x20000000
SIGDN_FILESYSPATH = 0x80058000
DRIVE_REMOTE = 4


class WindowsTrashError(RuntimeError):
    pass


def is_network_path(path):
    """Recognize UNC shares and Windows drive letters mapped to a share."""
    drive, _tail = ntpath.splitdrive(path)
    drive = drive.replace("/", "\\")
    if not drive:
        return False
    if drive.casefold().startswith("\\\\?\\unc\\") or (
        drive.startswith("\\\\") and not drive.startswith(("\\\\?\\", "\\\\.\\"))
    ):
        return True
    from ctypes import windll

    return windll.kernel32.GetDriveTypeW(drive + "\\") == DRIVE_REMOTE


@dataclass(frozen=True)
class NetworkRecycleItem:
    staged_path: Path
    pidl: bytes


def move_to_network_trash(path):
    source = Path(path)
    root = Path(os.environ["LOCALAPPDATA"]) / "LabelImg" / "network-recovery"
    if is_network_path(os.path.realpath(root)):
        raise WindowsTrashError("Network recovery requires a local staging directory.")
    root.mkdir(parents=True, exist_ok=True)
    entry = Path(tempfile.mkdtemp(dir=root))
    staged = entry / "files" / source.name
    pidl = None
    try:
        staged.parent.mkdir()
        (entry / "original-path.txt").write_text(str(source), encoding="utf-8")
        with _open_network_file_for_removal(source) as stream:
            source_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(source_stat.st_mode) or (
                source_stat.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise WindowsTrashError("Only regular files can be recycled from a network drive.")
            with staged.open("xb") as output:
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fsync(output.fileno())
            if staged.stat().st_size != source_stat.st_size:
                raise WindowsTrashError("The local copy does not match the network file size.")
            os.utime(staged, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            # Only the disposable local copy is passed to the Shell.
            pidl = _delete_to_recycle_bin_raw(str(staged))
            if staged.exists() or not recycle_item_exists(pidl):
                raise WindowsTrashError("The local Recycle Bin copy could not be verified.")
            current = os.fstat(stream.fileno())
            if (current.st_size, current.st_mtime_ns) != (
                source_stat.st_size, source_stat.st_mtime_ns,
            ):
                raise WindowsTrashError("The network file changed during recycling.")
            _mark_network_file_for_deletion(stream)
        if os.path.lexists(source):
            raise WindowsTrashError("The network path is still occupied after deletion.")
    except Exception:
        if pidl is None:
            _discard_network_stage(staged)
        raise
    return NetworkRecycleItem(staged, pidl)


def network_trash_exists(token):
    return token.staged_path.is_file() or recycle_item_exists(token.pidl)


def restore_network_trash(token, destination):
    staged = token.staged_path
    if not staged.is_file():
        restore_recycle_item(token.pidl, str(staged))
    temporary = None
    try:
        with staged.open("rb") as stream, tempfile.NamedTemporaryFile(
            prefix=".labelimg-restore-", suffix=".tmp",
            dir=os.path.dirname(destination), delete=False,
        ) as output:
            temporary = Path(output.name)
            shutil.copyfileobj(stream, output)
            output.flush()
            os.fsync(output.fileno())
        shutil.copystat(staged, temporary)
        # Windows rename refuses to replace a file created since preflight.
        os.rename(temporary, destination)
    finally:
        if temporary is not None:
            _unlink_network_temp(temporary)
    _discard_network_stage(staged)


def _unlink_network_temp(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _discard_network_stage(staged):
    try:
        staged.unlink(missing_ok=True)
        entry = staged.parent.parent
        (entry / "original-path.txt").unlink(missing_ok=True)
        if staged.parent.exists():
            staged.parent.rmdir()
        entry.rmdir()
    except OSError:
        pass


@lru_cache(maxsize=1)
def _network_file_api():
    from ctypes import WinDLL
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE]
    kernel.CreateFileW.restype = HANDLE
    kernel.CloseHandle.argtypes = [HANDLE]
    kernel.CloseHandle.restype = BOOL
    kernel.SetFileInformationByHandle.argtypes = [HANDLE, c_int, LPVOID, DWORD]
    kernel.SetFileInformationByHandle.restype = BOOL
    return kernel


@contextmanager
def _open_network_file_for_removal(path):
    import msvcrt
    from ctypes import WinError

    kernel = _network_file_api()
    generic_read, delete = 0x80000000, 0x00010000
    open_existing, open_reparse_point = 3, 0x00200000
    handle = kernel.CreateFileW(
        str(path), generic_read | delete, 0, None,
        open_existing, open_reparse_point, None,
    )
    if handle == c_void_p(-1).value:
        raise WinError()
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(descriptor, "rb") as stream:
        yield stream


def _mark_network_file_for_deletion(stream):
    import msvcrt
    from ctypes import WinError, sizeof
    from ctypes.wintypes import BOOLEAN

    file_disposition_info = 4
    delete_on_close = BOOLEAN(True)
    if not _network_file_api().SetFileInformationByHandle(
        msvcrt.get_osfhandle(stream.fileno()), file_disposition_info,
        byref(delete_on_close), sizeof(delete_on_close),
    ):
        raise WinError()


@lru_cache(maxsize=1)
def _interfaces():
    from comtypes import (
        COMMETHOD,
        COMObject,
        GUID,
        HRESULT,
        IUnknown,
    )

    class IShellItem(IUnknown):
        _iid_ = GUID(IID_I_SHELL_ITEM)
        _methods_ = [
            COMMETHOD(
                [],
                HRESULT,
                "BindToHandler",
                (["in"], c_void_p, "pbc"),
                (["in"], POINTER(GUID), "bhid"),
                (["in"], POINTER(GUID), "riid"),
                (["out"], POINTER(c_void_p), "ppv"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetParent",
                (["out"], POINTER(c_void_p), "ppsi"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetDisplayName",
                (["in"], c_uint, "sigdnName"),
                (["out"], POINTER(c_wchar_p), "ppszName"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetAttributes",
                (["in"], c_uint, "sfgaoMask"),
                (["out"], POINTER(c_uint), "psfgaoAttribs"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "Compare",
                (["in"], c_void_p, "psi"),
                (["in"], c_uint, "hint"),
                (["out"], POINTER(c_int), "piOrder"),
            ),
        ]

    class IFileOperationProgressSink(IUnknown):
        _iid_ = GUID(IID_I_FILE_OPERATION_PROGRESS_SINK)
        _methods_ = [
            COMMETHOD([], HRESULT, "StartOperations"),
            COMMETHOD([], HRESULT, "FinishOperations", (["in"], HRESULT, "hrResult")),
            COMMETHOD([], HRESULT, "PreRenameItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_wchar_p, "name")),
            COMMETHOD([], HRESULT, "PostRenameItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_wchar_p, "name"), (["in"], HRESULT, "hr"), (["in"], c_void_p, "newItem")),
            COMMETHOD([], HRESULT, "PreMoveItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name")),
            COMMETHOD([], HRESULT, "PostMoveItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name"), (["in"], HRESULT, "hr"), (["in"], c_void_p, "newItem")),
            COMMETHOD([], HRESULT, "PreCopyItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name")),
            COMMETHOD([], HRESULT, "PostCopyItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name"), (["in"], HRESULT, "hr"), (["in"], c_void_p, "newItem")),
            COMMETHOD([], HRESULT, "PreDeleteItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item")),
            COMMETHOD([], HRESULT, "PostDeleteItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "item"), (["in"], HRESULT, "hr"), (["in"], POINTER(IShellItem), "newItem")),
            COMMETHOD([], HRESULT, "PreNewItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name")),
            COMMETHOD([], HRESULT, "PostNewItem", (["in"], c_uint, "flags"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name"), (["in"], c_wchar_p, "template"), (["in"], c_uint, "attributes"), (["in"], HRESULT, "hr"), (["in"], c_void_p, "newItem")),
            COMMETHOD([], HRESULT, "UpdateProgress", (["in"], c_uint, "total"), (["in"], c_uint, "completed")),
            COMMETHOD([], HRESULT, "ResetTimer"),
            COMMETHOD([], HRESULT, "PauseTimer"),
            COMMETHOD([], HRESULT, "ResumeTimer"),
        ]

    class IFileOperation(IUnknown):
        _iid_ = GUID(IID_I_FILE_OPERATION)
        _methods_ = [
            COMMETHOD([], HRESULT, "Advise", (["in"], POINTER(IFileOperationProgressSink), "sink"), (["out"], POINTER(c_ulong), "cookie")),
            COMMETHOD([], HRESULT, "Unadvise", (["in"], c_ulong, "cookie")),
            COMMETHOD([], HRESULT, "SetOperationFlags", (["in"], c_uint, "flags")),
            COMMETHOD([], HRESULT, "SetProgressMessage", (["in"], c_wchar_p, "message")),
            COMMETHOD([], HRESULT, "SetProgressDialog", (["in"], c_void_p, "dialog")),
            COMMETHOD([], HRESULT, "SetProperties", (["in"], c_void_p, "properties")),
            COMMETHOD([], HRESULT, "SetOwnerWindow", (["in"], c_void_p, "owner")),
            COMMETHOD([], HRESULT, "ApplyPropertiesToItem", (["in"], c_void_p, "item")),
            COMMETHOD([], HRESULT, "ApplyPropertiesToItems", (["in"], c_void_p, "items")),
            COMMETHOD([], HRESULT, "RenameItem", (["in"], c_void_p, "item"), (["in"], c_wchar_p, "name"), (["in"], c_void_p, "sink")),
            COMMETHOD([], HRESULT, "RenameItems", (["in"], c_void_p, "items"), (["in"], c_wchar_p, "name")),
            COMMETHOD([], HRESULT, "MoveItem", (["in"], POINTER(IShellItem), "item"), (["in"], POINTER(IShellItem), "destination"), (["in"], c_wchar_p, "name"), (["in"], c_void_p, "sink")),
            COMMETHOD([], HRESULT, "MoveItems", (["in"], c_void_p, "items"), (["in"], c_void_p, "destination")),
            COMMETHOD([], HRESULT, "CopyItem", (["in"], c_void_p, "item"), (["in"], c_void_p, "destination"), (["in"], c_wchar_p, "name"), (["in"], c_void_p, "sink")),
            COMMETHOD([], HRESULT, "CopyItems", (["in"], c_void_p, "items"), (["in"], c_void_p, "destination")),
            COMMETHOD([], HRESULT, "DeleteItem", (["in"], POINTER(IShellItem), "item"), (["in"], POINTER(IFileOperationProgressSink), "sink")),
            COMMETHOD([], HRESULT, "DeleteItems", (["in"], c_void_p, "items")),
            COMMETHOD([], HRESULT, "NewItem", (["in"], c_void_p, "destination"), (["in"], c_uint, "attributes"), (["in"], c_wchar_p, "name"), (["in"], c_wchar_p, "template"), (["in"], c_void_p, "sink")),
            COMMETHOD([], HRESULT, "PerformOperations"),
            COMMETHOD([], HRESULT, "GetAnyOperationsAborted", (["out"], POINTER(c_int), "aborted")),
        ]

    class ProgressSink(COMObject):
        _com_interfaces_ = [IFileOperationProgressSink]

        def __init__(self):
            super().__init__()
            self.deleted_item = None
            self.delete_hresult = None
            self.delete_flags = None
            self.delete_new_item_present = None
            self.delete_callbacks = []

        def StartOperations(self, this):
            return 0

        def FinishOperations(self, this, hrResult):
            return 0

        def PreRenameItem(self, this, *args):
            return 0

        def PostRenameItem(self, this, *args):
            return 0

        def PreMoveItem(self, this, *args):
            return 0

        def PostMoveItem(self, this, *args):
            return 0

        def PreCopyItem(self, this, *args):
            return 0

        def PostCopyItem(self, this, *args):
            return 0

        def PreDeleteItem(self, this, *args):
            return 0

        def PostDeleteItem(self, this, flags, item, hr, newItem):
            self.delete_flags = flags
            self.delete_hresult = hr
            self.delete_new_item_present = bool(newItem)
            self.delete_callbacks.append(
                (flags, hr, bool(newItem))
            )
            if newItem:
                self.deleted_item = _pidl_from_shell_item(newItem)
            return 0

        def PreNewItem(self, this, *args):
            return 0

        def PostNewItem(self, this, *args):
            return 0

        def UpdateProgress(self, this, *args):
            return 0

        def ResetTimer(self, this):
            return 0

        def PauseTimer(self, this):
            return 0

        def ResumeTimer(self, this):
            return 0

    return GUID, IShellItem, IFileOperation, ProgressSink


def _shell_item(path, guid_type, interface):
    import ctypes

    shell32 = ctypes.windll.shell32
    shell32.SHCreateItemFromParsingName.argtypes = (
        c_wchar_p,
        c_void_p,
        POINTER(guid_type),
        POINTER(POINTER(interface)),
    )
    shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
    item = POINTER(interface)()
    result = shell32.SHCreateItemFromParsingName(
        os.path.abspath(path),
        None,
        byref(interface._iid_),
        byref(item),
    )
    if result < 0:
        raise WindowsTrashError(
            "SHCreateItemFromParsingName failed: 0x%08X"
            % (result & 0xFFFFFFFF)
        )
    return item


def _pidl_from_shell_item(item):
    """Copy an absolute PIDL while the callback-owned item is valid."""
    import ctypes

    shell32 = ctypes.windll.shell32
    shell32.SHGetIDListFromObject.argtypes = (
        c_void_p,
        POINTER(c_void_p),
    )
    shell32.SHGetIDListFromObject.restype = ctypes.c_long
    shell32.ILGetSize.argtypes = (c_void_p,)
    shell32.ILGetSize.restype = c_uint
    ctypes.windll.ole32.CoTaskMemFree.argtypes = (c_void_p,)
    ctypes.windll.ole32.CoTaskMemFree.restype = None
    pidl = c_void_p()
    result = shell32.SHGetIDListFromObject(item, byref(pidl))
    if result < 0 or not pidl.value:
        raise WindowsTrashError(
            "SHGetIDListFromObject failed: 0x%08X"
            % (result & 0xFFFFFFFF)
        )
    try:
        size = shell32.ILGetSize(pidl)
        if not size:
            raise WindowsTrashError(
                "The Recycle Bin item returned an empty PIDL."
            )
        return ctypes.string_at(pidl, size)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(pidl)


def _shell_item_from_pidl(token, guid_type, interface):
    import ctypes

    if not isinstance(token, bytes) or not token:
        raise WindowsTrashError("The Recycle Bin identity is invalid.")
    shell32 = ctypes.windll.shell32
    shell32.SHCreateItemFromIDList.argtypes = (
        c_void_p,
        POINTER(guid_type),
        POINTER(POINTER(interface)),
    )
    shell32.SHCreateItemFromIDList.restype = ctypes.c_long
    buffer = ctypes.create_string_buffer(token)
    item = POINTER(interface)()
    result = shell32.SHCreateItemFromIDList(
        ctypes.cast(buffer, c_void_p),
        byref(interface._iid_),
        byref(item),
    )
    if result < 0:
        raise WindowsTrashError(
            "SHCreateItemFromIDList failed: 0x%08X"
            % (result & 0xFFFFFFFF)
        )
    return item


def _new_operation(interface):
    from comtypes import CLSCTX_INPROC_SERVER, CoCreateInstance, GUID

    operation = CoCreateInstance(
        GUID(CLSID_FILE_OPERATION),
        interface=interface,
        clsctx=CLSCTX_INPROC_SERVER,
    )
    operation.SetOperationFlags(
        FOFX_RECYCLEONDELETE
        | FOFX_ADDUNDORECORD
        | FOF_ALLOWUNDO
        | FOF_NOCONFIRMATION
        | FOF_SILENT
        | FOF_NOERRORUI
    )
    return operation


def delete_to_recycle_bin(path):
    path = os.path.abspath(os.fspath(path))
    if not os.path.isfile(path):
        raise WindowsTrashError(
            "Only regular files can be moved to the Recycle Bin."
        )
    probes = _batch_probes.get()
    directory = os.path.normcase(os.path.realpath(os.path.dirname(path)))
    stat = os.stat(directory)
    location = (directory, stat.st_dev, stat.st_ino)
    if probes is None or location not in probes:
        probe_recycle_support(path)
        if probes is not None:
            probes.add(location)
    return _delete_to_recycle_bin_raw(path)


def probe_recycle_support(path):
    """Fail before touching user data when this path would be nuked."""
    directory = os.path.dirname(path)
    probe = os.path.join(
        directory,
        ".labelimg-recycle-probe-%s.tmp" % uuid.uuid4().hex,
    )
    try:
        with open(probe, "xb") as output:
            output.write(b"labelimg-recycle-probe")
        token = _delete_to_recycle_bin_raw(probe)
        restore_recycle_item(token, probe)
    except Exception as error:
        raise WindowsTrashError(
            "This location cannot provide a restorable Recycle Bin "
            "identity; the original file was not changed."
        ) from error
    finally:
        if os.path.exists(probe):
            os.remove(probe)


def recycle_item_exists(token):
    """Resolve the live Recycle Bin filesystem identity, not a cached COM pointer."""
    if token is None:
        return False
    try:
        GUID, IShellItem, _IFileOperation, _ProgressSink = _interfaces()
        item = _shell_item_from_pidl(token, GUID, IShellItem)
        path = item.GetDisplayName(SIGDN_FILESYSPATH)
    except Exception:
        return False
    return bool(path and os.path.lexists(os.fspath(path)))


def _delete_to_recycle_bin_raw(path):
    GUID, IShellItem, IFileOperation, ProgressSink = _interfaces()
    item = _shell_item(path, GUID, IShellItem)
    operation = _new_operation(IFileOperation)
    sink = ProgressSink()
    operation.DeleteItem(item, sink)
    operation.PerformOperations()
    aborted = operation.GetAnyOperationsAborted()
    if aborted or sink.deleted_item is None:
        raise WindowsTrashError(
            "Windows did not return a restorable Recycle Bin item "
            "(aborted=%r, callback_hresult=%r)."
            % (
                aborted,
                (
                    sink.delete_flags,
                    sink.delete_hresult,
                    sink.delete_new_item_present,
                    tuple(sink.delete_callbacks),
                ),
            )
        )
    return sink.deleted_item


def restore_recycle_item(token, destination):
    GUID, IShellItem, IFileOperation, _ProgressSink = _interfaces()
    parent_path = os.path.dirname(os.path.abspath(destination))
    name = os.path.basename(destination)
    parent = _shell_item(parent_path, GUID, IShellItem)
    item = _shell_item_from_pidl(token, GUID, IShellItem)
    operation = _new_operation(IFileOperation)
    operation.MoveItem(item, parent, name, None)
    operation.PerformOperations()
    aborted = operation.GetAnyOperationsAborted()
    if aborted or not os.path.lexists(destination):
        raise WindowsTrashError(
            "Windows could not restore the Recycle Bin item."
        )
