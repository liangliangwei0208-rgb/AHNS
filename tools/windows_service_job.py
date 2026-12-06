"""让运行器和监听器的子进程随父进程退出，避免留下仍在写缓存的进程。"""

from __future__ import annotations

import os
from typing import Callable


_job_handle: int | None = None


def keep_children_with_parent() -> None:
    global _job_handle
    if os.name != "nt" or _job_handle is not None:
        return

    import ctypes as ct
    from ctypes import wintypes as w

    class BasicLimit(ct.Structure):
        _fields_ = [
            ("process_time", w.LARGE_INTEGER), ("job_time", w.LARGE_INTEGER),
            ("flags", w.DWORD), ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t),
            ("active_processes", w.DWORD), ("affinity", ct.c_size_t),
            ("priority", w.DWORD), ("scheduling", w.DWORD),
        ]

    class ExtendedLimit(ct.Structure):
        _fields_ = [
            ("basic", BasicLimit), ("io_counters", ct.c_ulonglong * 6),
            ("memory_limits", ct.c_size_t * 4),
        ]

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ct.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ct.c_int, ct.c_void_p, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    limits = ExtendedLimit()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (
        kernel.SetInformationJobObject(job, 9, ct.byref(limits), ct.sizeof(limits))  # ExtendedLimitInformation
        and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())
    ):
        error = ct.WinError(ct.get_last_error())
        kernel.CloseHandle(job)
        raise error
    # 不继承也不手动关闭此句柄，由 Windows 在本进程结束时关闭并回收子进程树。
    _job_handle = job


def service_entrypoint(main: Callable[[list[str] | None], int], argv: list[str] | None = None) -> int:
    try:
        keep_children_with_parent()
    except OSError as exc:
        print(f"[AHNS-SERVICE] 无法初始化 Windows 服务进程保护：{exc}", flush=True)
        return 1
    return main(argv)
