"""Own the ACP process tree, including descendants on Windows."""
import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time

import psutil

# Both launchers wait until the parent has durably registered the process identity.
# EOF before the gate means the Worker died; no Agent process is ever started.
_POSIX_LAUNCHER = (
    "import os, sys; "
    "sys.exit(1) if os.read(0, 1) != b'G' else os.execvpe(sys.argv[1], sys.argv[1:], os.environ)"
)
_WINDOWS_LAUNCHER = (
    "import os, subprocess, sys; "
    "os.setmode(0, os.O_BINARY) if hasattr(os, 'setmode') else None; "
    "sys.exit(subprocess.call(sys.argv[1:]) if os.read(0, 1) == b'G' else 1)"
)


class HostStopUnconfirmed(RuntimeError):
    """Process-tree termination could not be confirmed."""


class SessionPersistenceError(RuntimeError):
    """The process has stopped, but the ACP session may not be durable."""


class WindowsJob:
    def __init__(self, pid):
        import ctypes as c
        from ctypes import wintypes as w

        class BasicLimit(c.Structure):
            _fields_ = [("PerProcessUserTimeLimit", c.c_int64),
                        ("PerJobUserTimeLimit", c.c_int64), ("LimitFlags", w.DWORD),
                        ("MinimumWorkingSetSize", c.c_size_t), ("MaximumWorkingSetSize", c.c_size_t),
                        ("ActiveProcessLimit", w.DWORD), ("Affinity", c.c_size_t),
                        ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class IoCounters(c.Structure):
            _fields_ = [(name, c.c_uint64) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimit(c.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", c.c_size_t), ("JobMemoryLimit", c.c_size_t),
                        ("PeakProcessMemoryUsed", c.c_size_t), ("PeakJobMemoryUsed", c.c_size_t)]

        api = c.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
        api.CreateJobObjectW.restype = w.HANDLE
        api.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
        api.SetInformationJobObject.restype = w.BOOL
        api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        api.OpenProcess.restype = w.HANDLE
        api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        api.AssignProcessToJobObject.restype = w.BOOL
        api.CloseHandle.argtypes = [w.HANDLE]
        api.CloseHandle.restype = w.BOOL
        self.api = api
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            limit = ExtendedLimit()
            limit.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.handle, 9, c.byref(limit), c.sizeof(limit)):
                raise c.WinError(c.get_last_error())
            process = api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
            if not process:
                raise c.WinError(c.get_last_error())
            try:
                if not api.AssignProcessToJobObject(self.handle, process):
                    raise c.WinError(c.get_last_error())
            finally:
                api.CloseHandle(process)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            if not self.api.CloseHandle(self.handle):
                raise OSError("无法关闭 Windows Job Object")
            self.handle = None


class AgentProcess:
    def __init__(self, proc, job=None, process_start_time=None):
        self.proc = proc
        self.job = job
        self.process_start_time = process_start_time

    @classmethod
    async def start(cls, command, *, cwd, env, on_started=None, on_stopped=None):
        windows = os.name == "nt"
        gated = on_started is not None
        if windows:
            args = [sys.executable, "-c", _WINDOWS_LAUNCHER, *command]
        elif gated:
            args = [sys.executable, "-c", _POSIX_LAUNCHER, *command]
        else:
            args = command
        options = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if windows else {"process_group": 0}
        )
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=8 * 1024 * 1024, **options)
        owner = cls(proc)
        if windows:
            try:
                owner.job = WindowsJob(proc.pid)
            except BaseException:
                try:
                    await owner.stop()
                except Exception as error:
                    raise HostStopUnconfirmed("无法确认启动失败的 ACP 进程已停止") from error
                raise
        started_notified = False
        try:
            process = psutil.Process(proc.pid)
            owner.process_start_time = process.create_time()
            if on_started is not None:
                group_id = None if windows else os.getpgid(proc.pid)
                on_started(proc.pid, group_id, owner.process_start_time)
                started_notified = True
            if windows or gated:
                proc.stdin.write(b"G")
                await proc.stdin.drain()
        except BaseException:
            try:
                await owner.stop()
            except Exception as error:
                raise HostStopUnconfirmed("无法确认未授权启动的 ACP 进程已停止") from error
            if started_notified and on_stopped is not None:
                with contextlib.suppress(Exception):
                    on_stopped(proc.pid, owner.process_start_time)
            raise
        return owner

    async def stop(self, graceful=False):
        proc = self.proc
        clean = False
        try:
            if proc.stdin:
                proc.stdin.close()
            if graceful:
                # asyncio Process.wait may also wait for pipes held by descendants.
                # Observe leader exit independently of pipe EOF.
                deadline = time.monotonic() + 10
                while proc.returncode is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                clean = proc.returncode == 0
        finally:
            try:
                if self.job is not None:
                    self.job.close()
                elif os.name != "nt":
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGTERM)
                    await asyncio.sleep(0.2)
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                await asyncio.wait_for(proc.wait(), 5)
            finally:
                if self.job is not None:
                    self.job.close()
        if graceful and not clean:
            raise SessionPersistenceError("TRAE ACP 未正常退出，会话持久化无法保证")
