"""Qt-free image-directory discovery."""

from __future__ import annotations

from concurrent.futures import CancelledError
import os
import re


_DIGITS = re.compile(r"(\d+)")


def _logical_key(value):
    parts = []
    for part in _DIGITS.split(str(value).casefold()):
        if not part:
            continue
        if part.isdigit():
            parts.append((0, int(part), -len(part), ""))
        else:
            parts.append((1, 0, 0, part))
    return tuple(parts)


def relative_image_sort_key(path, root):
    """Return a portable natural key with relative directories grouped."""
    absolute = os.path.abspath(os.fspath(path))
    prefix = os.fspath(root).rstrip(os.sep) + os.sep
    relative = (absolute[len(prefix):] if absolute.startswith(prefix)
                else os.path.relpath(absolute, os.path.abspath(os.fspath(root))))
    parts = relative.replace("\\", "/").split("/")
    directories = tuple(_logical_key(part) for part in parts[:-1])
    filename = _logical_key(parts[-1] if parts else "")
    return directories, filename, absolute.casefold()


def discover_images(directory, extensions, cancelled=None):
    """Discover supported images recursively in one stable natural order."""
    root = os.path.abspath(os.fspath(directory))
    supported = tuple(
        value.casefold() if str(value).startswith(".")
        else "." + str(value).casefold()
        for value in extensions
    )
    groups = []
    for current, _directories, filenames in os.walk(root):
        if cancelled and cancelled():
            raise CancelledError()
        names = []
        for filename in filenames:
            if cancelled and cancelled():
                raise CancelledError()
            if filename.casefold().endswith(supported):
                names.append(filename)
        if names:
            relative = os.path.relpath(current, root)
            group = () if relative == "." else tuple(_logical_key(p) for p in relative.split(os.sep))
            groups.append((group, current, names))
    # Resolve relative directories once per folder, even for flat datasets.
    images = []
    for _, current, names in sorted(groups, key=lambda group: group[0]):
        def sort_key(name):
            if cancelled and cancelled():
                raise CancelledError()
            return _logical_key(name), name.casefold()
        for name in sorted(names, key=sort_key):
            images.append(os.path.join(current, name))
    return tuple(images)
