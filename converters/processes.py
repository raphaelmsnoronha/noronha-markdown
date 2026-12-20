"""Processos de conversão com cancelamento e encerramento da árvore."""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from threading import Event
from typing import BinaryIO

from converters.common import check_cancel


def run_process(
    command: list[str], *, timeout: float, cancel: Event | None = None,
    env: dict[str, str] | None = None, stdout: int | BinaryIO = subprocess.DEVNULL,
    stderr: int | BinaryIO = subprocess.DEVNULL, on_wait: Callable[[float], None] | None = None,
    cwd: str | None = None,
) -> int:
    """Executa sem pipes pendentes e aguarda o encerramento antes de retornar."""
    check_cancel(cancel)
    started = time.monotonic()
    with _managed_process(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, env=env, cwd=cwd) as proc:
        while proc.poll() is None:
            check_cancel(cancel)
            elapsed = time.monotonic() - started
            if timeout and elapsed >= timeout:
                raise subprocess.TimeoutExpired(command, timeout)
            if on_wait is not None:
                on_wait(elapsed)
            if cancel is None:
                time.sleep(0.2)
            else:
                cancel.wait(0.2)
        check_cancel(cancel)
        return proc.returncode


@contextmanager
def _managed_process(command: list[str], **kwargs) -> Iterator[subprocess.Popen]:
    if os.name == "nt":
        with _windows_process(command, **kwargs) as proc:
            yield proc
        return

    proc = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        yield proc
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise


@contextmanager
def _windows_process(command: list[str], **kwargs) -> Iterator[subprocess.Popen]:
    import win32api
    import win32con
    import win32job
    import win32process

    job = win32job.CreateJobObject(None, "")
    proc = None
    assigned = False
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        proc = subprocess.Popen(
            command, creationflags=subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED, **kwargs,
        )
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
            assigned = True
        finally:
            handle.Close()
        _resume_initial_thread(proc.pid)
        yield proc
    finally:
        try:
            if assigned:
                _stop_windows_job(job)
            elif proc is not None:
                proc.kill()  # a associação falhou antes que o processo pudesse iniciar
        finally:
            job.Close()  # garante o encerramento dos filhos mesmo se a consulta falhar
            if proc is not None:
                proc.wait()


def _stop_windows_job(job) -> None:
    import pywintypes
    import win32api
    import win32con
    import win32event
    import win32job
    import winerror

    with ExitStack() as handles:
        children = []
        for pid in win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList):
            try:
                handle = win32api.OpenProcess(
                    win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
                )
            except pywintypes.error as exc:
                if exc.winerror == winerror.ERROR_INVALID_PARAMETER:  # o processo já saiu
                    continue
                raise
            handles.callback(handle.Close)
            if win32job.IsProcessInJob(handle, job):
                children.append(handle)
        accounting = win32job.JobObjectBasicAccountingInformation
        if win32job.QueryInformationJobObject(job, accounting)["ActiveProcesses"]:
            win32job.TerminateJobObject(job, 1)
        for handle in children:
            win32event.WaitForSingleObject(handle, win32event.INFINITE)
        while win32job.QueryInformationJobObject(job, accounting)["ActiveProcesses"]:
            time.sleep(0.05)


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("thread_id", wintypes.DWORD),
        ("owner_pid", wintypes.DWORD), ("base_priority", wintypes.LONG),
        ("delta_priority", wintypes.LONG), ("flags", wintypes.DWORD),
    ]


def _resume_initial_thread(pid: int) -> None:
    import win32api
    import win32con
    import win32process

    # Popen conserva a configuração de E/S e fecha o handle da thread inicial.
    # Com o processo suspenso, a única thread dele no snapshot é a inicial.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot_threads = kernel.CreateToolhelp32Snapshot
    snapshot_threads.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot_threads.restype = wintypes.HANDLE
    first, following = kernel.Thread32First, kernel.Thread32Next
    for function in (first, following):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
        function.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = snapshot_threads(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ThreadEntry(size=ctypes.sizeof(_ThreadEntry))
        found = first(snapshot, ctypes.byref(entry))
        while found:
            if entry.owner_pid == pid:
                thread = win32api.OpenThread(win32con.THREAD_SUSPEND_RESUME, False, entry.thread_id)
                try:
                    win32process.ResumeThread(thread)
                finally:
                    thread.Close()
                return
            found = following(snapshot, ctypes.byref(entry))
        raise RuntimeError("A thread inicial do processo de conversão não foi encontrada.")
    finally:
        kernel.CloseHandle(snapshot)
