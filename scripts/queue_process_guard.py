"""Keep native Windows queue workers and their subprocesses in one lifetime."""

from __future__ import annotations

import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes
from threading import Event, Thread
from typing import Iterator

from pipeline_runtime import CancellationToken


@contextmanager
def queue_process_guard(parent_pid: int | None, token: CancellationToken) -> Iterator[None]:
    if os.name != "nt" or parent_pid is None:
        yield
        return

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
        ]

    native = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "GetCurrentProcess": ([], wintypes.HANDLE),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(native, name)
        function.argtypes = argtypes
        function.restype = restype

    parent = native.OpenProcess(0x00100000, False, parent_pid)
    if not parent:
        raise ctypes.WinError(ctypes.get_last_error())
    job = native.CreateJobObjectW(None, None)
    try:
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x00002000
        if not native.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not native.AssignProcessToJobObject(job, native.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())
        finished = Event()

        def watch_parent() -> None:
            while not finished.is_set():
                if native.WaitForSingleObject(parent, 200) == 0:
                    token.request()
                    if not finished.wait(10):
                        native.TerminateJobObject(job, 130)
                    return

        monitor = Thread(target=watch_parent, daemon=True)
        monitor.start()
        try:
            yield
        finally:
            finished.set()
            monitor.join()
            # Closing the final job handle would terminate this process too.
            # Clear the flag on orderly shutdown, after all stage children exit.
            limits.basic.flags = 0
            native.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    finally:
        if job:
            native.CloseHandle(job)
        native.CloseHandle(parent)
