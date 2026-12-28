"""A stand-in for a large file: the size is real, the content is a hole that takes no disk.

Tests of the model packages need files of the pinned size (up to 9.3 GB), and only their size is read.
`truncate` alone leaves a hole on Linux and macOS. On Windows Python's `truncate` writes the zeros out,
even into a file marked sparse, and one full run took 81 GB of the system drive that way (2026-12-28);
there the file is marked sparse and its end is moved without a write.
"""

import os
import sys

FSCTL_SET_SPARSE = 0x000900C4


def _extend_without_writing(handle, size: int) -> None:
    """Windows: mark the open file sparse and move its end to `size`. A volume that has no sparse files
    (FAT, exFAT) raises: the test fails by name instead of filling the drive."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, wintypes.LPVOID, wintypes.DWORD]
    kernel32.SetEndOfFile.argtypes = [wintypes.HANDLE]
    file = msvcrt.get_osfhandle(handle.fileno())
    returned = wintypes.DWORD()
    if not (kernel32.DeviceIoControl(file, FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None)
            and kernel32.SetFilePointerEx(file, size, None, 0)
            and kernel32.SetEndOfFile(file)):
        raise ctypes.WinError(ctypes.get_last_error())


def put_stand_in(path, size: int) -> None:
    """Write `path` anew as `size` zero bytes that take no disk."""
    with open(path, "wb") as out:
        if sys.platform == "win32":
            _extend_without_writing(out, size)
        else:
            out.truncate(size)


def bytes_on_disk(path) -> int:
    """What the file takes on the drive, not the size it states."""
    if sys.platform != "win32":
        return os.stat(path).st_blocks * 512
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ask = kernel32.GetCompressedFileSizeW
    ask.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ask.restype = wintypes.DWORD
    high = wintypes.DWORD()
    ctypes.set_last_error(0)
    low = ask(str(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return (high.value << 32) + low
