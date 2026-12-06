# -*- coding: utf-8 -*-
"""进程取证（纯 ctypes，零依赖）：谁拉起了这个进程、它会不会随会话一起消失。

为什么 OwnMem 需要它
-------------------
审计台是常驻服务，但「谁拉起它」决定了它的寿命：
  · 由 agent 会话拉起（后台任务 / 普通子进程）→ 进程在会话的 Job 里，会话结束即被回收；
  · 由桌面 shell 拉起（explorer.exe 走 ShellExecute，或直接双击 .vbs）→ 不在会话 Job 里，长期存活。
因此启动时把父进程链记进日志，事后（中间层进程早已退出、进程表上已看不出关系时）仍能判断
这次启动到底能不能活过会话。
"""

from __future__ import annotations

import ctypes
import datetime
import os
from pathlib import Path
import subprocess
import sys

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_IS_WINDOWS = sys.platform == "win32"

# 由桌面 shell 托管的父进程名：链里出现它们，说明进程不是 agent 会话拉起的
SHELL_HOSTS = ("explorer.exe", "wscript.exe", "cscript.exe")


if _IS_WINDOWS:
    from ctypes import wintypes

    class _PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_char * 260),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    def _kernel32():
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32)]
        k.Process32First.restype = wintypes.BOOL
        k.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32)]
        k.Process32Next.restype = wintypes.BOOL
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ]
        k.GetProcessTimes.restype = wintypes.BOOL
        k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        k.IsProcessInJob.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        return k


def _snapshot() -> dict[int, tuple[int, str]]:
    """一次性抓全进程表：{pid: (ppid, exe名)}。非 Windows 安全返回空表。"""
    if not _IS_WINDOWS:
        return {}
    k = _kernel32()
    invalid = wintypes.HANDLE(-1).value
    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == invalid:
        return {}
    entry = _PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32)
    out: dict[int, tuple[int, str]] = {}
    ok = k.Process32First(snap, ctypes.byref(entry))
    while ok:
        out[entry.th32ProcessID] = (
            entry.th32ParentProcessID,
            entry.szExeFile.decode("mbcs", "replace"),
        )
        ok = k.Process32Next(snap, ctypes.byref(entry))
    k.CloseHandle(snap)
    return out


def chain(pid: int, depth: int = 6, procs: dict | None = None) -> list[str]:
    """祖先链，形如 ["python.exe(24644)", "cmd.exe(1234)", "explorer.exe(5678)"]。

    链在「父进程已退出、进程表里查不到」处自然截断——这正是常驻服务启动一段时间后的常态，
    所以判断能否活过会话要靠启动瞬间记录下来的链，而不是事后追溯。
    """
    procs = _snapshot() if procs is None else procs
    out: list[str] = []
    cur = pid
    for _ in range(depth):
        if cur not in procs:
            break
        ppid, name = procs[cur]
        out.append(f"{name}({cur})")
        cur = ppid
    return out


def host(chain_list: list[str]) -> str:
    """从父链里认出托管者：shell | agent | unknown。"""
    lowered = [n.lower() for n in chain_list]
    if any(n.startswith(SHELL_HOSTS) for n in lowered):
        return "shell"
    if any(n.startswith(("sandbox-cli.exe", "workbuddy.exe")) for n in lowered):
        return "agent"
    return "unknown"


def birth(pid: int) -> str:
    """进程创建时间（本机时区），查不到或非 Windows 返回空串。"""
    if not _IS_WINDOWS:
        return ""
    k = _kernel32()
    h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    created, _exit, _k, _u = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
    ok = k.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(_exit),
                           ctypes.byref(_k), ctypes.byref(_u))
    k.CloseHandle(h)
    if not ok:
        return ""
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    epoch = 116444736000000000  # 1601-01-01 → 1970-01-01 的 100ns 数
    t_utc = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(
        microseconds=(ticks - epoch) / 10
    )
    return t_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def in_job(pid: int) -> bool | None:
    """该进程是否属于某个 Job 对象（None = 查不到或非 Windows）。

    hJob 传 NULL 时回答的是「在任意 Job 里吗」，只能与自身对照，不能断言「在同一个 Job 里」；
    Windows 会给 explorer 等 shell 进程也挂 Job，所以这个值单独看不能判寿命。
    """
    if not _IS_WINDOWS:
        return None
    k = _kernel32()
    h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    res = wintypes.BOOL()
    ok = k.IsProcessInJob(h, None, ctypes.byref(res))
    k.CloseHandle(h)
    if not ok:
        return None
    return bool(res.value)


def self_chain() -> str:
    """本进程的父链，字符串形式（写日志用）。"""
    return " <- ".join(chain(os.getpid()))


def chat_host(agent: str) -> str:
    """Identity of a recognized chat host shared by its hook and MCP subprocesses."""
    names = {"claude-code": {"claude", "claude-code"}, "codex": {"codex", "codex-cli"}}.get(agent)
    if not names:
        return ""
    pid = os.getppid()
    snapshot = _snapshot() if _IS_WINDOWS else {}
    for _ in range(12):
        if pid <= 1:
            break
        try:
            if _IS_WINDOWS:
                parent, exe = snapshot[pid]
                started = birth(pid) if Path(exe.lower()).stem in names else ""
            elif sys.platform.startswith("linux"):
                stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
                prefix, fields = stat.rsplit(") ", 1)
                exe = prefix.split("(", 1)[1]
                info = fields.split()
                parent, started = int(info[1]), info[19]
            elif sys.platform == "darwin":
                line = subprocess.check_output(["ps", "-p", str(pid), "-o", "ppid=", "-o", "lstart=", "-o", "comm="],
                                               text=True, timeout=1, stderr=subprocess.DEVNULL).strip().split(maxsplit=6)
                parent, started, exe = int(line[0]), "-".join(line[1:6]), line[6]
            else:
                break
        except (KeyError, OSError, ValueError, IndexError, subprocess.SubprocessError):
            break
        if Path(exe.lower()).stem in names and started:
            return f"{pid}-{started}"
        pid = parent
    return ""
