"""Shell 工具（M-SHELL）：argv 单层传参、UTF-8 前缀、taskkill + Job Object 双保险、超长输出落盘。

设计依据：契约 §7.2、设计文档 §7.3/§7.3.1/§7.3.4/§7.5.1。
本模块对外只暴露契约规定的工厂 `build_shell_tools`，以及 M-WORKER 复用的
`stub_text` 与后台命令占位接口。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool, tool

from config import settings
from contracts import ToolProfile, ulid
from tools import winjob
from tools.errors import (
    HINT_CWD_FORBIDDEN,
    HINT_NOT_FOUND_PATH,
    ErrorInfo,
    RetryTracker,
    classify_error,
    clean_text,
    fingerprint,
    normalize_command_for_fingerprint,
    summarize_error,
)
from tools.rules import RuleHit, check_command_rules, is_cwd_forbidden
from tools.shell_backend import (
    ShellInfo,
    argv_chars,
    build_command,
    build_file_command,
    decode_bytes,
    find_shell,
    minimal_env,
    padded_script,
)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_ROUTER_TIMEOUT_MS = 30000
_MAX_WORKER_TIMEOUT_MS = 600000
_DEFAULT_WORKER_TIMEOUT_MS = 120000
# Windows CreateProcess 命令行上限约 32767 字符，留余量给环境与参数。
_MAX_ARGV_CHARS = 28000

_DEFAULT_STUB_HINT = (
    "[hint] 输出未截断到不可用：完整内容在上面的绝对路径。\n"
    "用 Grep 按关键字定位（如 `error|failed|Exception`），\n"
    "或 Read 该文件并带 offset/limit 分段读取。"
)

_RETRY = RetryTracker()

_BG_LOCK = threading.Lock()
_BACKGROUND: dict[str, tuple[subprocess.Popen, int | None]] = {}
_BG_META: dict[str, dict[str, Any]] = {}
_BG_COMPLETED: list[dict[str, Any]] = []
_BG_COND = threading.Condition(threading.Lock())
_BG_NOTIFY: Any = None
_BG_MONITOR: threading.Thread | None = None
_BG_COMPLETED_MAX = 100


def reset_retry_state() -> None:
    """仅供验收脚本/新轮次重置进程内计数；不改变执行语义。"""
    _RETRY.reset()


# ----------------------------------------------------------------------------- 输出统计 / stub
def format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}"
    return f"{size}B"


def count_lines(text: str) -> int:
    return len(text.splitlines())


def needs_artifact(text: str, *, max_lines: int, max_bytes: int) -> bool:
    """契约 §7.3.4：行数 > 2000 或字节 > 64 KB（任一命中）。"""
    return count_lines(text) > max_lines or len(text.encode("utf-8")) > max_bytes


def stub_text(
    text: str,
    artifact: str,
    *,
    head_lines: int = 30,
    tail_lines: int = 60,
    header: str = "",
    hint: str = "",
) -> str:
    """超长输出替身：头 N + 尾 M + 统计由 header 提供 + 绝对路径 + 读取提示。

    WebFetch/read_session 等工具复用同一段格式化逻辑（契约 §7.5）。
    """
    lines = text.splitlines()
    total = len(lines)
    head = lines[:head_lines]
    tail_start = max(head_lines, total - tail_lines)
    tail = lines[tail_start:]

    parts: list[str] = []
    if header:
        parts.append(header)
    parts.append(f"[artifact] {artifact}")
    parts.append("")
    parts.append(f"--- head (1-{len(head)}) ---")
    parts.extend(head)
    parts.append("")
    parts.append(f"--- tail (last {len(tail)}) ---")
    parts.extend(tail)
    parts.append("")
    parts.append(hint or _DEFAULT_STUB_HINT)
    return "\n".join(parts)


# ----------------------------------------------------------------------------- 后台命令
def _bg_tail(log_path: str, lines: int = 40) -> str:
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except OSError:
        return ""


def _make_bg_event(command_id: str, status: str, proc: subprocess.Popen, meta: dict[str, Any]) -> dict[str, Any]:
    started = float(meta.get("started") or time.perf_counter())
    return {
        "command_id": command_id,
        "status": status,
        "exit_code": proc.poll(),
        "pid": proc.pid,
        "log_path": str(meta.get("log_path") or ""),
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "tail": _bg_tail(str(meta.get("log_path") or "")),
    }


def _ensure_bg_monitor() -> None:
    global _BG_MONITOR
    if _BG_MONITOR is not None and _BG_MONITOR.is_alive():
        return
    _BG_MONITOR = threading.Thread(target=_bg_monitor_loop, name="shell-background-monitor", daemon=True)
    _BG_MONITOR.start()


def _bg_monitor_loop() -> None:
    while True:
        with _BG_LOCK:
            active = list(_BACKGROUND.items())
        if not active:
            with _BG_COND:
                _BG_COND.wait(0.5)
            continue

        finished: list[tuple[str, str, subprocess.Popen, int | None, dict[str, Any]]] = []
        with _BG_LOCK:
            for command_id, (proc, job) in active:
                meta = dict(_BG_META.get(command_id) or {})
                deadline = meta.get("deadline")
                status = ""
                if proc.poll() is not None:
                    status = "done"
                elif deadline and time.monotonic() >= float(deadline):
                    status = "timeout"
                    _kill_tree(job, proc)
                if status:
                    finished.append((command_id, status, proc, job, meta))

        for command_id, status, proc, job, meta in finished:
            with _BG_LOCK:
                if command_id not in _BACKGROUND:
                    continue
                _BACKGROUND.pop(command_id, None)
                _BG_META.pop(command_id, None)
            if job:
                try:
                    winjob.close_job(job)
                except OSError:
                    pass
            event = _make_bg_event(command_id, status, proc, meta)
            with _BG_COND:
                _BG_COMPLETED.append(event)
                if len(_BG_COMPLETED) > _BG_COMPLETED_MAX:
                    _BG_COMPLETED[:] = _BG_COMPLETED[-_BG_COMPLETED_MAX:]
                _BG_COND.notify_all()
            callback = _BG_NOTIFY
            if callback is not None:
                try:
                    callback(event)
                except Exception:
                    pass

        time.sleep(0.2)


def configure_background_notifier(callback: Any) -> None:
    """worker_runner 注册完成回调：后台任务结束时由 monitor 立即通知 router。"""
    global _BG_NOTIFY
    _BG_NOTIFY = callback


def register_background_command(
    command_id: str,
    proc: subprocess.Popen,
    job: int | None = None,
    *,
    log_path: str = "",
    timeout_ms: int = 0,
    started: float | None = None,
) -> None:
    """登记本进程内启动的后台命令，并启动完成监视线程。"""
    meta = {
        "log_path": log_path,
        "started": started if started is not None else time.perf_counter(),
        "deadline": (time.monotonic() + timeout_ms / 1000) if timeout_ms > 0 else None,
    }
    with _BG_LOCK:
        _BACKGROUND[command_id] = (proc, job)
        _BG_META[command_id] = meta
    _ensure_bg_monitor()
    with _BG_COND:
        _BG_COND.notify_all()


def pending_background_jobs() -> list[str]:
    with _BG_LOCK:
        return list(_BACKGROUND)


def take_background_events() -> list[dict[str, Any]]:
    with _BG_COND:
        events = list(_BG_COMPLETED)
        _BG_COMPLETED.clear()
    return events


def wait_background_event(timeout_s: float = 1.0) -> dict[str, Any] | None:
    """等待下一条后台完成事件；超时返回 None。供 worker_runner 的续跑循环使用。"""
    with _BG_COND:
        if _BG_COMPLETED:
            return _BG_COMPLETED.pop(0)
        if not _BACKGROUND:
            return None
        _BG_COND.wait(max(0.05, float(timeout_s)))
        return _BG_COMPLETED.pop(0) if _BG_COMPLETED else None


def background_status(command_id: str) -> dict[str, Any] | None:
    with _BG_LOCK:
        entry = _BACKGROUND.get(command_id)
        meta = dict(_BG_META.get(command_id) or {}) if entry else {}
    if entry is None:
        return None
    proc, _job = entry
    return {
        "command_id": command_id,
        "running": proc.poll() is None,
        "exit_code": proc.poll(),
        "pid": proc.pid,
        "log_path": str(meta.get("log_path") or ""),
        "tail": _bg_tail(str(meta.get("log_path") or "")),
    }


def stop_all_background() -> int:
    """停止本进程登记的全部后台命令，返回成功停止的数量。"""
    with _BG_LOCK:
        command_ids = list(_BACKGROUND)
    count = 0
    for command_id in command_ids:
        if stop_background_command(command_id):
            count += 1
    return count


def stop_background_command(command_id: str) -> bool:
    """停止已登记的后台命令；未登记返回 False。"""
    with _BG_LOCK:
        entry = _BACKGROUND.pop(command_id, None)
        meta = _BG_META.pop(command_id, {}) or {}
    if entry is None:
        return False
    proc, job = entry
    _kill_tree(job, proc)
    if job:
        try:
            winjob.close_job(job)
        except OSError:
            pass
    event = _make_bg_event(command_id, "stopped", proc, meta)
    with _BG_COND:
        _BG_COMPLETED.append(event)
        _BG_COND.notify_all()
    callback = _BG_NOTIFY
    if callback is not None:
        try:
            callback(event)
        except Exception:
            pass
    return True


# ----------------------------------------------------------------------------- 进程执行
def _kill_tree(job: int | None, proc: subprocess.Popen) -> None:
    """杀整棵树：先 taskkill /T 覆盖 breakaway 子进程，再 TerminateJobObject。

    某些宿主（沙箱/嵌套 Job）会把 PowerShell 派生的原生进程移出 Job，单独
    TerminateJobObject 会漏杀孙进程；taskkill /T 按当时仍存在的父子关系兜底。
    """
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=minimal_env(),
            creationflags=_CREATE_NO_WINDOW,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    if job:
        try:
            winjob.terminate_job(job)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _reap_after_timeout(proc: subprocess.Popen) -> tuple[bytes, bytes]:
    """杀树后回收管道，全程有上限；残留孙进程占着句柄也不无限等待。

    之前这里在第二轮 communicate 超时后又调用了一次无超时的
    `proc.communicate()`：只要还有后代进程持有 stdout/stderr 管道，调用就会
    一直阻塞（实测 30 秒超时拖到近 2 分钟）。现在最多再等 3 秒，仍收不到 EOF
    就放弃剩余输出并关闭本端管道。
    """
    try:
        raw_out, raw_err = proc.communicate(timeout=3)
        return raw_out or b"", raw_err or b""
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass
    return b"", b""


def _spawn_and_wait(
    argv: list[str],
    *,
    cwd: Path,
    timeout_ms: int,
) -> tuple[bytes, bytes, int | None, bool]:
    """返回 (raw_stdout, raw_stderr, exit_code, timed_out)。"""
    job: int | None = None
    try:
        job = winjob.create_kill_on_close_job()
    except OSError:
        job = None

    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            cwd=str(cwd),
            env=minimal_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
        )
    except BaseException:
        if job:
            try:
                winjob.close_job(job)
            except OSError:
                pass
        raise

    if job:
        try:
            winjob.assign_process(job, proc)
        except OSError:
            pass

    timed_out = False
    try:
        try:
            raw_out, raw_err = proc.communicate(timeout=timeout_ms / 1000)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(job, proc)
            raw_out, raw_err = _reap_after_timeout(proc)
    finally:
        if job:
            try:
                winjob.close_job(job)
            except OSError:
                pass

    return raw_out, raw_err, (None if timed_out else proc.returncode), timed_out


# ----------------------------------------------------------------------------- 返回体
def _combine(stdout: str, stderr: str) -> str:
    if not stderr:
        return stdout
    if not stdout:
        return "--- stderr ---\n" + stderr
    separator = "" if stdout.endswith("\n") else "\n"
    return stdout + separator + "--- stderr ---\n" + stderr


def _base_body(shell_name: str) -> dict[str, Any]:
    return {
        "ok": False,
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "total_lines": 0,
        "total_bytes": 0,
        "artifact": None,
        "duration_ms": 0,
        "shell": shell_name,
        "truncated": False,
    }


def _early_failure(
    *,
    command: str,
    shell_name: str,
    error_class: str,
    message: str,
    hint: str,
    hint_key: str | None = None,
    retryable: bool = False,
    started: float,
) -> dict[str, Any]:
    """参数/环境校验失败（命令未执行）：不更新进程内计数。"""
    fp = fingerprint(shell_name or "unknown", command, error_class, hint_key or error_class)
    body = _base_body(shell_name)
    body.update(
        {
            "ok": False,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "error_class": error_class,
            "fingerprint": fp,
            "hint": hint,
            "retryable": retryable,
            "attempt": 1,
            "same_fp_count": 1,
            "message": message,
        }
    )
    return body


def _policy_failure(
    *,
    command: str,
    shell_name: str,
    hit: RuleHit,
    started: float,
) -> dict[str, Any]:
    """规则层命中（命令未执行）：不重试，返回 denied_by_rule + 固定 hint。"""
    hint = hit.hint
    if hit.action == "need_confirm":
        hint = hint + "\n[hint] 未经用户同意不要自行带 confirmed=true 重试。"
    body = _early_failure(
        command=command,
        shell_name=shell_name,
        error_class="policy_denied" if hit.action == "deny" else "policy_need_confirm",
        message=hit.message,
        hint=hint,
        hint_key=hit.rule,
        retryable=False,
        started=started,
    )
    body["denied_by_rule"] = hit.rule
    body["audit_id"] = ulid()
    body["need_confirm"] = hit.action == "need_confirm"
    if hit.rule == "R7":
        _audit_security_event(body["audit_id"], hit.rule, command)
    return body


def _audit_security_event(audit_id: str, rule: str, command: str) -> None:
    """R7（凭据外泄）留痕到 logs/security.log；写失败不影响拒绝结果。"""
    try:
        from datetime import datetime, timezone

        directory = Path(settings.logs_dir)
        directory.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "audit_id": audit_id,
            "rule": rule,
            "command": command[:2000],
        }
        with (directory / "security.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except (OSError, ValueError):
        pass


def _write_artifact(directory: Path, text: str) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    path = (directory / f"sh_{ulid()}.txt").resolve()
    path.write_text(text, encoding="utf-8", newline="\n")
    return str(path)


# ----------------------------------------------------------------------------- 主流程
def _execute(
    *,
    command: str,
    cwd: str | None,
    timeout_ms: int | None,
    shell: str,
    profile: ToolProfile,
    default_cwd: Path,
    max_timeout_ms: int,
    default_timeout_ms: int,
    tool_outputs_dir: Path,
    workspace_root: Path,
    write_roots: list[Path] | None = None,
    confirmed: bool = False,
    background: bool = False,
) -> dict[str, Any]:
    started = time.perf_counter()

    if not isinstance(command, str) or not command.strip():
        return _early_failure(
            command=command if isinstance(command, str) else "",
            shell_name=shell or "auto",
            error_class="parse_error",
            message="command 不能为空",
            hint="传入完整脚本（可含换行）作为单个字符串；多条语句用 ';' 串联",
            started=started,
        )

    if timeout_ms is None:
        # 后台任务默认不设硬超时：由 ShellStatus/StopBackground 管理；
        # 显式传 timeout_ms 才按毫秒上限杀进程。
        timeout_ms = 0 if background else default_timeout_ms
    try:
        timeout_ms = int(timeout_ms)
    except (TypeError, ValueError):
        return _early_failure(
            command=command,
            shell_name=shell or "auto",
            error_class="parse_error",
            message="timeout_ms 必须是整数（毫秒）",
            hint=f"worker 默认 {default_timeout_ms}，上限 {max_timeout_ms}",
            started=started,
        )

    if timeout_ms < 0:
        return _early_failure(
            command=command,
            shell_name=shell or "auto",
            error_class="parse_error",
            message="timeout_ms 不能为负数",
            hint=f"0 表示后台任务不设硬超时；同步任务默认 {default_timeout_ms}，上限 {max_timeout_ms}",
            started=started,
        )
    if timeout_ms == 0 and not background:
        return _early_failure(
            command=command,
            shell_name=shell or "auto",
            error_class="parse_error",
            message="同步 Shell 的 timeout_ms 必须大于 0",
            hint=f"同步任务默认 {default_timeout_ms}，上限 {max_timeout_ms}",
            started=started,
        )

    if timeout_ms > max_timeout_ms:
        if profile == "router":
            return _early_failure(
                command=command,
                shell_name=shell or "auto",
                error_class="router_long_command",
                message=f"router 侧 Shell 超时上限 {max_timeout_ms} ms，收到 {timeout_ms} ms",
                hint="router 不跑长命令：改用 create_session 派 worker，然后本轮结束",
                hint_key="router_long_command",
                started=started,
            )
        return _early_failure(
            command=command,
            shell_name=shell or "auto",
            error_class="parse_error",
            message=f"worker 侧 Shell 超时上限 {max_timeout_ms} ms，收到 {timeout_ms} ms",
            hint="拆成更小的步骤；长任务用 Shell(background=True)，或把 WORKER_SHELL_TIMEOUT_MS 调大",
            started=started,
        )

    requested_shell = (shell or "auto").lower()
    try:
        info = find_shell(requested_shell)
    except ValueError:
        return _early_failure(
            command=command,
            shell_name=requested_shell,
            error_class="command_not_found",
            message=f"不支持的 shell: {requested_shell}",
            hint="shell 只能是 auto / pwsh / powershell / cmd / wsl",
            started=started,
        )
    except RuntimeError as exc:
        return _early_failure(
            command=command,
            shell_name=requested_shell,
            error_class="command_not_found",
            message=str(exc),
            hint="确认已安装 PowerShell 7（或 5.1），或显式传 shell='cmd'",
            started=started,
        )
    if info is None:
        return _early_failure(
            command=command,
            shell_name=requested_shell,
            error_class="command_not_found",
            message=f"未找到可用的 shell: {requested_shell}",
            hint="确认已安装 PowerShell 7（或 5.1），或显式传 shell='cmd'",
            started=started,
        )

    base_cwd = Path(default_cwd).expanduser()
    candidate = Path(cwd).expanduser() if cwd else base_cwd
    if not candidate.is_absolute():
        candidate = base_cwd / candidate
    try:
        run_cwd = candidate.resolve()
    except OSError:
        run_cwd = candidate.absolute()
    if not run_cwd.is_dir():
        return _early_failure(
            command=command,
            shell_name=info.name,
            error_class="not_found_path",
            message=f"cwd 不存在或不是目录: {run_cwd}",
            hint=HINT_NOT_FOUND_PATH,
            started=started,
        )
    # P1-5：cwd 不能落在**系统目录**（Windows / Program Files / AppData / ProgramData）。
    # 原先只校验 is_dir()，于是 `Shell(cwd="C:/Windows/System32")` 可以合法起进程——
    # fs 工具写不进的地方，Shell 却能以它为工作目录跑命令，且 R8 的相对路径判断
    # 也以这个 cwd 为基准。
    # 口径（is_cwd_forbidden）刻意比 is_forbidden 窄两档：
    #   · 盘符根放行 —— PLAY_ROOT 默认就是 `D:\`，它是合法的默认 cwd；
    #   · 助手源码目录放行 —— 在仓库根跑 git / pytest 是正常用法，
    #     源码的**写入**保护由 fs 工具与 R8 负责，不该在 cwd 这层顺手挡掉。
    if is_cwd_forbidden(run_cwd):
        return _early_failure(
            command=command,
            shell_name=info.name,
            error_class="cwd_forbidden",
            message=f"cwd 落在系统目录（不允许作为工作目录起进程）: {run_cwd}",
            hint=HINT_CWD_FORBIDDEN,
            hint_key="cwd_forbidden",
            started=started,
        )

    # §12.3.1 L3 规则层：确定性判断挡在执行之前（拒绝类优先于确认类）。
    hit = check_command_rules(
        command,
        workspace_root=Path(workspace_root),
        base_dir=run_cwd,
        write_roots=write_roots,
    )
    if hit is not None and not (confirmed and hit.action == "need_confirm"):
        return _policy_failure(
            command=command,
            shell_name=info.name,
            hit=hit,
            started=started,
        )

    temp_path: Path | None = None
    argv: list[str]
    try:
        argv = build_command(info, command)
        if argv_chars(argv) > _MAX_ARGV_CHARS:
            if info.name in ("pwsh", "powershell"):
                fd, name = tempfile.mkstemp(prefix="asst_shell_", suffix=".ps1")
                os.close(fd)
                temp_path = Path(name)
                temp_path.write_text(
                    padded_script(command), encoding="utf-8-sig", newline="\r\n"
                )
                argv = build_file_command(info, temp_path)
            else:
                return _early_failure(
                    command=command,
                    shell_name=info.name,
                    error_class="parse_error",
                    message=f"命令过长（{len(command)} 字符），{info.name} 不支持超长脚本兜底",
                    hint="把脚本写入文件，再用解释器/脚本路径执行",
                    started=started,
                )
    except OSError as exc:
        return _early_failure(
            command=command,
            shell_name=info.name,
            error_class="permission",
            message=f"准备执行失败：{exc}",
            hint="检查临时目录/工作目录权限",
            started=started,
        )

    if background:
        if profile == "router":
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="router_background_not_allowed",
                message="router 不允许启动后台命令",
                hint="改用 create_session 派 worker，由 worker 启动后台任务",
                started=started,
            )
        command_id = ulid()
        log_path = Path(tool_outputs_dir) / f"sh_bg_{command_id}.log"
        job: int | None = None
        log_file = None
        try:
            job = winjob.create_kill_on_close_job()
        except OSError:
            job = None
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "ab")
            proc = subprocess.Popen(
                argv,
                shell=False,
                cwd=str(run_cwd),
                env=minimal_env(),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as exc:
            if log_file is not None:
                log_file.close()
            if job:
                try:
                    winjob.close_job(job)
                except OSError:
                    pass
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="command_not_found",
                message=f"启动后台 shell 失败：{exc}",
                started=started,
            )
        finally:
            if log_file is not None:
                log_file.close()
        if job:
            try:
                winjob.assign_process(job, proc)
            except OSError:
                pass
        register_background_command(
            command_id,
            proc,
            job,
            log_path=str(log_path.resolve()),
            timeout_ms=int(timeout_ms),
            started=started,
        )
        body = _base_body(info.name)
        body.update(
            {
                "ok": True,
                "background": True,
                "command_id": command_id,
                "pid": proc.pid,
                "log_path": str(log_path.resolve()),
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "note": (
                    "后台命令已启动，立即返回；完成后会通过完成事件唤醒 worker/router。"
                    "可用 ShellStatus(command_id) 查看状态，StopBackground(command_id) 停止。"
                ),
            }
        )
        return body

    try:
        try:
            raw_out, raw_err, exit_code, timed_out = _spawn_and_wait(
                argv, cwd=run_cwd, timeout_ms=timeout_ms
            )
        except FileNotFoundError as exc:
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="command_not_found",
                message=f"无法启动 shell：{exc}",
                hint="确认 shell 路径存在；Get-Command pwsh",
                started=started,
            )
        except PermissionError as exc:
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="permission",
                message=f"启动 shell 被拒绝：{exc}",
                hint="不要提权；检查执行策略与文件权限",
                started=started,
            )
        except OSError as exc:
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="command_not_found",
                message=f"启动 shell 失败：{exc}",
                hint="确认 shell 路径存在；或显式传 shell='cmd'",
                started=started,
            )
        except ValueError as exc:
            return _early_failure(
                command=command,
                shell_name=info.name,
                error_class="parse_error",
                message=f"命令包含无法传给进程的参数：{exc}",
                hint="检查命令里是否含空字符等非法参数",
                started=started,
            )
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass

    duration_ms = int((time.perf_counter() - started) * 1000)
    stdout = clean_text(decode_bytes(raw_out, info.name))
    stderr = clean_text(decode_bytes(raw_err, info.name))
    combined = _combine(stdout, stderr)
    total_lines = count_lines(combined)
    total_bytes = len(combined.encode("utf-8"))
    truncated = needs_artifact(
        combined,
        max_lines=settings.tool_output_max_lines,
        max_bytes=settings.tool_output_max_bytes,
    )

    artifact: str | None = None
    stdout_out, stderr_out = stdout, stderr
    if truncated:
        try:
            artifact = _write_artifact(tool_outputs_dir, combined)
            header = (
                f"[shell] exit={exit_code if exit_code is not None else 'None'}  "
                f"total_lines={total_lines}  total_bytes={format_bytes(total_bytes)}  "
                f"time={duration_ms / 1000:.1f}s"
            )
            stdout_out = stub_text(
                combined,
                artifact=artifact,
                head_lines=settings.tool_output_head_lines,
                tail_lines=settings.tool_output_tail_lines,
                header=header,
            )
            stderr_out = ""
        except OSError as exc:
            # 落盘失败时宁可回完整输出，也不要静默丢数据。
            truncated = False
            artifact = None
            stderr_out = (stderr + f"\n[warning] 超长输出落盘失败: {exc}").strip()

    body = _base_body(info.name)
    body.update(
        {
            "exit_code": exit_code,
            "stdout": stdout_out,
            "stderr": stderr_out,
            "total_lines": total_lines,
            "total_bytes": total_bytes,
            "artifact": artifact,
            "duration_ms": duration_ms,
            "truncated": truncated,
        }
    )

    error = classify_error(
        exit_code,
        combined,
        timed_out=timed_out,
        command=command,
        shell_name=info.name,
    )
    if error is None:
        # 空输出：exit_code 0 但 stdout/stderr 都没有实质内容。
        # 模型看到「成功但无信息」时无法判断这条路是否已走到头，
        # 会换参数反复重试直到撞 recursion_limit（见 11-26 / 11-30 两次事故）。
        # 这里给明确 error_class，让模型知道「换方法或收尾」。
        if not combined.strip():
            body["ok"] = False
            fp = fingerprint(info.name, command, "empty_output", "empty_output")
            same_fp_count, attempt = _RETRY.record_failure(
                normalize_command_for_fingerprint(command), fp
            )
            body.update(
                {
                    "error_class": "empty_output",
                    "fingerprint": fp,
                    "hint": "这条命令没有任何输出（exit_code 0 但 stdout/stderr 为空）。"
                    "不要换参数重试同一件事，换方法或直接收尾。",
                    "retryable": False,
                    "attempt": attempt,
                    "same_fp_count": same_fp_count,
                    "message": "命令执行成功但没有产生任何输出",
                }
            )
            return body
        body["ok"] = True
        _RETRY.record_success(normalize_command_for_fingerprint(command))
        return body

    body["ok"] = False
    fp = fingerprint(info.name, command, error.error_class, error.hint_key)
    same_fp_count, attempt = _RETRY.record_failure(
        normalize_command_for_fingerprint(command), fp
    )
    body.update(
        {
            "error_class": error.error_class,
            "fingerprint": fp,
            "hint": error.hint,
            "retryable": error.retryable,
            "attempt": attempt,
            "same_fp_count": same_fp_count,
            "message": summarize_error(
                error,
                combined,
                exit_code=exit_code,
                timeout_ms=timeout_ms,
            ),
        }
    )
    return body


# ----------------------------------------------------------------------------- 工厂
def build_shell_tools(
    *,
    profile: ToolProfile,
    workspace_root: Path,
    tool_outputs_dir: Path,
    default_cwd: Path,
    write_roots: list[Path] | None = None,
) -> list[BaseTool]:
    """按 profile 注入超时上限，返回 [Shell]。

    `write_roots` 是 R8 的可写根，默认只认 `workspace_root`。装配器统一传
    `settings.write_root_paths`（D 盘 + C 盘工具链 scratch），与 fs 工具的写根同源，
    避免同一路径 fs 能写、Shell 却要确认。仓库目录的 deny 由 `is_forbidden` 负责，
    优先于这里放行。
    """
    if profile not in ("router", "worker"):
        raise ValueError(f"未知 profile: {profile}")

    max_timeout_ms = (
        int(settings.router_shell_timeout_ms)
        if profile == "router"
        else int(settings.worker_shell_timeout_ms)
    )
    default_timeout_ms = (
        max_timeout_ms
        if profile == "router"
        else int(settings.worker_shell_default_timeout_ms)
    )

    fallback_cwd = Path(default_cwd).expanduser()
    if not fallback_cwd.is_dir():
        fallback_cwd = Path(workspace_root).expanduser()
    if not fallback_cwd.is_dir():
        fallback_cwd = Path.cwd()
    outputs_dir = Path(tool_outputs_dir).expanduser()

    @tool
    def Shell(
        command: str,
        cwd: str | None = None,
        timeout_ms: int | None = None,
        shell: str = "auto",
        confirmed: bool = False,
        background: bool = False,
    ) -> dict[str, Any]:
        """在 Windows 上执行一条命令（无状态：每次新进程 + 独立 Job，cwd/env 不继承）。

        每次调用会启动一个全新的独立进程，并建立一个独立的 Windows Job Object。
        cwd 与 env 不会从上一次调用继承——上一次的 cd、$env:XXX=...、Set-Location、
        别名/函数定义，下一次全部消失。需要连续状态时：(1) 在同一次调用的脚本里用
        ';' 串起来；(2) 用绝对路径；(3) 预计超过默认超时的长任务用 `background=True`，
        工具会立即返回 command_id/log_path；完成后由运行时唤醒 worker 与 router，
        也可用 ShellStatus(command_id) 查看日志，用 StopBackground(command_id) 停止。

        边界：
        - shell="auto" 按 pwsh(7) → powershell(5.1) → cmd 顺序探测；
          也可显式传 pwsh / powershell / cmd / wsl。
        - router profile 的 timeout_ms 上限 30000；worker 上限由 WORKER_SHELL_TIMEOUT_MS 配置（默认 600000）。
        - `background=True` 时立即返回；timeout_ms 省略表示不设硬超时，
          长任务默认由完成事件驱动，不再阻塞 worker。
        - cwd 不存在直接返回 not_found_path，不执行命令。
        - cwd 落在系统目录（Windows / Program Files / AppData / ProgramData）返回
          cwd_forbidden，不执行命令；盘符根与助手仓库目录仍允许作为 cwd。
        - 规则层（§12.3.1）：磁盘级破坏、递归删除根/用户目录、提权、下载|执行、
          凭据外泄 → 直接拒绝，返回 denied_by_rule（R1/R2/R5/R6/R7），不重试；
          写入助手仓库目录 → 直接拒绝（R8）；关机重启、注册表/服务/计划任务、
          可写根（D 盘 + C 盘工具链 scratch）之外的写删 → 返回 need_confirm
          （R3/R4/R8）；只有在用户明确同意后，才可带 confirmed=true 重试一次。
        - 超时用 `taskkill /F /T` + `TerminateJobObject` 双保险杀整棵进程树，不会留下后台进程。
        - 输出超过 2000 行或 64 KB（任一）时，完整内容写
          tool_outputs/sh_<ulid>.txt，stdout 只保留头 30 + 尾 60 行 +
          统计 + 绝对路径 + Grep/Read 提示。

        返回：
        {ok, exit_code, stdout, stderr, total_lines, total_bytes, artifact,
         duration_ms, shell, truncated}；失败时追加 error_class / fingerprint /
         hint / retryable / attempt / same_fp_count / message。
        """
        return _execute(
            command=command,
            cwd=cwd,
            timeout_ms=timeout_ms,
            shell=shell,
            profile=profile,
            default_cwd=fallback_cwd,
            max_timeout_ms=max_timeout_ms,
            default_timeout_ms=default_timeout_ms,
            tool_outputs_dir=outputs_dir,
            workspace_root=Path(workspace_root).expanduser(),
            write_roots=write_roots,
            confirmed=bool(confirmed),
            background=bool(background),
        )

    @tool
    def ShellStatus(command_id: str, tail_lines: int = 40) -> dict[str, Any]:
        """查看后台命令状态和日志尾部。没有完成事件时也不阻塞 worker。"""
        status = background_status(command_id)
        if status is None:
            return {
                "ok": False,
                "error_class": "background_not_found",
                "message": f"没有正在运行的后台命令: {command_id}",
                "hint": "它可能已经完成；完成事件会作为系统消息唤醒 worker。",
            }
        tail = str(status.get("tail") or "").splitlines()[-max(1, min(int(tail_lines), 200)):]
        return {
            "ok": True,
            "command_id": command_id,
            "running": status.get("running"),
            "exit_code": status.get("exit_code"),
            "pid": status.get("pid"),
            "log_path": status.get("log_path"),
            "tail": "\n".join(tail),
        }

    @tool
    def StopBackground(command_id: str) -> dict[str, Any]:
        """停止一个后台命令并杀掉其进程树。"""
        stopped = stop_background_command(command_id)
        return {
            "ok": stopped,
            "command_id": command_id,
            "message": "已停止" if stopped else "未找到该后台命令",
        }

    return [Shell, ShellStatus, StopBackground]
