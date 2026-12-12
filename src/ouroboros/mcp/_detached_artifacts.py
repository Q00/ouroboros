"""Directory-bound access to private detached-worker artifacts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
import errno
import json
import os
from pathlib import Path
import secrets
import stat
from typing import Any

from ouroboros.core.file_lock import _windows_directory_lease
from ouroboros.core.filesystem_capability import (
    HeldPathChanged,
    NoFollowDirectoryChain,
    RegularFile,
    nofollow_directory_capabilities_available,
    open_nofollow_directory_chain,
)

_mkdir = os.mkdir


class _DirectoryLeaseRefusal(OSError):
    """The native directory lease refused an unsafe directory at acquisition."""


def _enter_windows_lease(held: ExitStack, path: Path) -> None:
    try:
        held.enter_context(_windows_directory_lease(path))
    except PermissionError as exc:
        if exc.errno != errno.EPERM:
            raise
        raise _DirectoryLeaseRefusal("Detached artifact directory lease refused") from exc


def _validate(chain: NoFollowDirectoryChain | None) -> None:
    if chain is not None and not chain.postvalidate():
        raise HeldPathChanged("Detached artifact directory changed during access")


@contextmanager
def _directory(path: Path, *, create: bool) -> Iterator[NoFollowDirectoryChain | None]:
    absolute = Path(os.path.abspath(path))
    with ExitStack() as held:
        if os.name == "nt":
            current = Path(absolute.anchor)
            _enter_windows_lease(held, current)
            for component in absolute.parts[1:]:
                current /= component
                if create:
                    current.mkdir(exist_ok=True, mode=0o700)
                _enter_windows_lease(held, current)
            yield None
            return
        if not nofollow_directory_capabilities_available() or not all(
            function in os.supports_dir_fd for function in (os.mkdir, os.unlink, os.rename)
        ):
            raise OSError("Safe detached artifact directory access is unavailable")
        chain = open_nofollow_directory_chain(absolute.anchor)
        held.callback(chain.close)
        for component in absolute.parts[1:]:
            if create:
                try:
                    _mkdir(component, 0o700, dir_fd=chain.leaf_fd)
                except FileExistsError:
                    pass
            chain = chain.descend(component)
            held.callback(chain.close)
        _validate(chain)
        yield chain
        _validate(chain)


def ensure_private_directory(path: Path) -> None:
    with _directory(path, create=True) as chain:
        if chain is not None:
            os.fchmod(chain.leaf_fd, 0o700)
        else:
            path.chmod(0o700)


def _status(chain: NoFollowDirectoryChain | None, path: Path) -> os.stat_result:
    return chain.status(path.name) if chain is not None else path.stat(follow_symlinks=False)


def _unlink(chain: NoFollowDirectoryChain | None, path: Path) -> None:
    if chain is not None:
        os.unlink(path.name, dir_fd=chain.leaf_fd)
    else:
        path.unlink()


def _unlink_owned(
    chain: NoFollowDirectoryChain | None, path: Path, identity: tuple[int, int]
) -> None:
    with suppress(OSError):
        current = _status(chain, path)
        if (current.st_dev, current.st_ino) == identity:
            _unlink(chain, path)


def write(
    path: Path, data: bytes, *, exclusive: bool, write_all: Callable[[int, bytes], None]
) -> None:
    with _directory(path.parent, create=True) as chain:
        target = (
            path
            if exclusive
            else path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
        )
        _validate(chain)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(
            target.name if chain is not None else target,
            flags,
            0o600,
            **({"dir_fd": chain.leaf_fd} if chain is not None else {}),
        )
        identity = None
        published = False
        try:
            try:
                opened = os.fstat(fd)
                identity = (opened.st_dev, opened.st_ino)
                if not stat.S_ISREG(opened.st_mode):
                    raise OSError("Detached artifact must be a regular file")
                write_all(fd, data)
                os.fsync(fd)
                current = _status(chain, target)
                if (current.st_dev, current.st_ino) != identity:
                    raise HeldPathChanged("Detached artifact changed during publication")
                _validate(chain)
            finally:
                os.close(fd)
            if not exclusive:
                if chain is not None:
                    os.replace(
                        target.name, path.name, src_dir_fd=chain.leaf_fd, dst_dir_fd=chain.leaf_fd
                    )
                else:
                    os.replace(target, path)
            published = True
            _validate(chain)
        except BaseException:
            if identity is not None:
                _unlink_owned(chain, path if published else target, identity)
            raise


def _read_windows_regular(path: Path) -> RegularFile:
    # The surrounding directory leases prevent replacement of every ancestor.
    # OPEN_REPARSE_POINT and the non-delete-sharing handle bind the leaf itself.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME),
            ("written", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x3, None, 3, 0x00200000, None)
    fd = -1
    invalid = ctypes.c_void_p(-1).value
    if handle in {None, invalid}:
        raise OSError(ctypes.get_last_error(), "Cannot open private detached artifact")
    try:
        information = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(information)) or (
            information.attributes & (0x00000400 | 0x00000010)
        ):
            raise OSError("Detached artifact must be a regular non-reparse file")
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        handle = None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read()
            opened = os.fstat(stream.fileno())
            named = path.stat(follow_symlinks=False)
            if (
                not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(named.st_mode)
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
            ):
                raise HeldPathChanged("Detached artifact changed during read")
            return RegularFile(opened.st_dev, opened.st_ino, opened.st_size, data)
    finally:
        if fd >= 0:
            os.close(fd)
        if handle not in {None, invalid}:
            kernel.CloseHandle(handle)


def read_json(
    path: Path, *, consume: bool = False, validate: Callable[[Any], Any] | None = None
) -> Any:
    with _directory(path.parent, create=False) as chain:
        if chain is not None:
            record = chain.read_regular_file(path.name)
        else:
            record = _read_windows_regular(path)
        payload = json.loads(record.data.decode("utf-8"))
        if validate is not None:
            payload = validate(payload)
        _validate(chain)
        if consume:
            current = _status(chain, path)
            if (current.st_dev, current.st_ino) != (record.device, record.inode):
                raise HeldPathChanged("Detached artifact changed before consumption")
            _unlink(chain, path)
        return payload


def remove(path: Path) -> None:
    with _directory(path.parent, create=False) as chain:
        _validate(chain)
        _unlink(chain, path)
