"""OpenCode CLI provider: run the user's installed `opencode` with no API key.

Specs look like `opencode:opencode/deepseek-v4.1-flash-free`; a bare model name
is treated as an `opencode/` model. Each planner turn is one `opencode run`
process in a scratch project with a dedicated `freefall` agent whose permissions
deny every tool. Freefall stays the only code that acts on the computer.

The CLI uses OpenCode's own sign-in and free-model access. Screenshots are
attached with `--file`; the prompt goes through stdin so long prompts do not hit
Windows' command-line limit, with a prompt-file fallback for a CLI that rejects
stdin input. JSON events are turned into the plain text deltas the brain parses.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from .base import Delta, Frame, Message, ProviderError, StreamTiming, ToolSpec

AGENT_NAME = "freefall"
DEFAULT_TIMEOUT_S = 90.0
INSTALL_HINT = (
    "Install OpenCode (https://opencode.ai), run `opencode auth login` if OpenCode asks you to sign in, "
    "then use --provider opencode:opencode/<free-model>."
)
SIGN_IN_HINT = "Run `opencode auth login`, or see `opencode models` and pick another OpenCode model."
PROMPT_FILE_MESSAGE = "Use the attached prompt file as the full instructions for this turn."

# Environment OpenCode needs to start and reach its models. Unrelated API keys
# in the brain's environment are deliberately not passed to the child.
_ENV_KEEP = {
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "TERM",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "CURL_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "all_proxy",
}
_ENV_PREFIXES = ("LC_", "OPENCODE_", "XDG_", "NPM_CONFIG_")

# The Freefall agent has no tool authority. Both the root policy and the agent
# policy say so; OpenCode appends agent rules after global rules, so a global
# allow rule cannot reopen a tool here.
_DENY_ALL = [{"action": "*", "resource": "*", "effect": "deny"}]

# Event types or part types that mean OpenCode reached for a tool it must not
# use. Any of these stops the turn.
_TOOL_EVENT_TYPES = {
    "tool",
    "tool_use",
    "tool_call",
    "tool_use_start",
    "tool_result",
    "tool_invocation",
}
_PROMPT_USAGE_CLUES = (
    "stdin",
    "no message",
    "no prompt",
    "message required",
    "prompt required",
    "missing message",
    "missing prompt",
    "missing required",
    "required argument",
    "unexpected argument",
    "unknown argument",
    "usage:",
)


class _RetryPromptFile(Exception):
    """Internal signal: the CLI rejected stdin input before any model event."""


def opencode_config() -> dict[str, Any]:
    """The scratch project's OpenCode config: one tool-less planner agent."""
    return {
        "$schema": "https://opencode.ai/config.json",
        "permissions": _DENY_ALL,
        "agents": {
            AGENT_NAME: {
                "description": "Freefall planner: reply with command lines only, never use tools",
                "mode": "primary",
                "permissions": _DENY_ALL,
            }
        },
    }


def normalize_model(model: str) -> str:
    """`deepseek-v4.1-flash-free` -> `opencode/deepseek-v4.1-flash-free`."""
    value = (model or "").strip()
    if not value:
        raise ProviderError("no OpenCode model (use opencode:<provider/model>, e.g. opencode:opencode/deepseek-v4.1-flash-free)")
    return value if "/" in value else f"opencode/{value}"


def _path_value(env: dict[str, str]) -> str:
    for key, value in env.items():
        if key.upper() == "PATH":
            return value or ""
    return ""


def _clean_path(value: str) -> str:
    """Absolute PATH folders only: no empty or relative entry can pick a file from the current folder."""
    out: list[str] = []
    for folder in (value or "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        if folder not in out:
            out.append(folder)
    return os.pathsep.join(out)


def _executable_file(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    if sys.platform == "win32":
        return True
    return os.access(path, os.X_OK)


def find_opencode(config: Any = None, env: dict[str, str] | None = None) -> str | None:
    """Absolute path to the user's OpenCode CLI, or None. Looks only; never installs.

    An explicit `opencode_bin` / `FREEFALL_OPENCODE_BIN` must be an absolute
    path. Otherwise PATH is searched, skipping relative and current-folder
    entries, so a cloned repo cannot plant an `opencode.cmd`.
    """
    env = os.environ if env is None else env
    explicit = (getattr(config, "opencode_bin", "") or env.get("FREEFALL_OPENCODE_BIN") or "").strip()
    explicit = explicit.strip('"')
    if explicit:
        path = os.path.expanduser(explicit)
        if not os.path.isabs(path) or not _executable_file(path):
            return None
        return os.path.abspath(path)

    if sys.platform == "win32":
        pathext = env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        names = [f"opencode{ext.strip().lower()}" for ext in pathext.split(";") if ext.strip()]
        if "opencode" not in names:
            names.append("opencode")
    else:
        names = ["opencode"]

    cwd = os.path.normcase(os.path.abspath(os.getcwd()))
    for folder in _path_value(env).split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        if os.path.normcase(os.path.abspath(folder)) == cwd:
            continue
        for name in names:
            candidate = os.path.join(folder, name)
            if _executable_file(candidate):
                return os.path.abspath(candidate)
    return None


def child_env(opencode: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for the OpenCode CLI: enough to run and authenticate, no unrelated API keys."""
    env = os.environ if env is None else env
    out: dict[str, str] = {}
    for key, value in env.items():
        upper = key.upper()
        if upper == "PATH":
            continue
        if upper in _ENV_KEEP or upper.startswith(_ENV_PREFIXES):
            out[key] = value
    out["PATH"] = _clean_path(_path_value(env))
    return out


def cli_version(opencode: str, config: Any = None, run=None) -> str:
    """`opencode --version` as one short line, or `version unknown`."""
    if run is None:

        def run(argv: list[str]) -> subprocess.CompletedProcess | None:
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                return subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    stdin=subprocess.DEVNULL,
                    env=child_env(opencode),
                    cwd=tempfile.gettempdir(),
                    **kwargs,
                )
            except (OSError, subprocess.SubprocessError):
                return None

    result = run([opencode, "--version"])
    if result is None or result.returncode != 0:
        return "version unknown"
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line:
            return line[:80]
    return "version unknown"


def build_prompt(messages: Sequence[Message]) -> str:
    """Flatten one self-contained Freefall turn into the text OpenCode receives."""
    system = [m.content for m in messages if m.role == "system" and m.content]
    rest = [m.content for m in messages if m.role != "system" and m.content]
    return "\n\n".join([*system, *rest])


def run_args(opencode: str, model: str, files: Sequence[str], message: str | None = None) -> list[str]:
    args = [
        opencode,
        "run",
        "--standalone",
        "--model",
        normalize_model(model),
        "--format",
        "json",
        "--agent",
        AGENT_NAME,
    ]
    for path in files:
        args.extend(["--file", path])
    if message is not None:
        args.append(message)
    return args


def _next_text(seen: dict[str, str], part: str, text: str) -> str:
    """New text for one event part. OpenCode may repeat a cumulative text part."""
    previous = seen.get(part, "")
    if not previous:
        seen[part] = text
        return text
    if text == previous:
        return ""
    if text.startswith(previous):
        seen[part] = text
        return text[len(previous) :]
    if previous.startswith(text):
        return ""
    # A part changed in place without a shared prefix: pass on the new text once
    # rather than dropping a reply. The brain's stream guard still runs each line once.
    seen[part] = text
    return text


def _format_wait(seconds: float) -> str:
    secs = max(1, int(round(seconds)))
    if secs < 60:
        return f"{secs} s"
    mins = round(secs / 60)
    if mins < 60:
        return f"{mins} min"
    hours, rem = divmod(secs, 3600)
    minutes = round(rem / 60)
    if minutes == 60:
        hours += 1
        minutes = 0
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _error_status(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _is_quota_error(text: str, status: int | None) -> bool:
    lower = (text or "").lower()
    return (
        status == 429
        or re.search(r"(?<!\d)429(?!\d)", lower) is not None
        or any(
            clue in lower
            for clue in ("free-limit", "free usage limit", "free limit", "usage limit", "rate limit", "too many requests")
        )
    )


def _error_hint(err_type: str, message: str, status: int | None, retry_after: float | None) -> str:
    text = f"{err_type} {message}".lower()
    if _is_quota_error(text, status):
        wait = f"Wait about {_format_wait(retry_after)} or" if retry_after is not None else "Wait or"
        return f" {wait} switch to another OpenCode model."
    if status in (401, 403) or any(
        clue in text
        for clue in (
            "not signed in",
            "unauthorized",
            "authentication",
            "auth login",
            "credentials",
            "login required",
            "api key",
            "no provider",
            "provider unavailable",
        )
    ):
        return " " + SIGN_IN_HINT
    if status == 404 or ("model" in text and any(clue in text for clue in ("not found", "not exist", "unknown"))):
        return " Run `opencode models` to see models available to OpenCode and pick one."
    return ""


def _event_error(event: dict[str, Any], model: str) -> ProviderError:
    error = event.get("error")
    status: int | None = None
    retry_after: float | None = None
    err_type = ""
    if isinstance(error, str):
        message = error
    elif isinstance(error, dict):
        err_type = str(error.get("type") or error.get("code") or "")
        message = str(error.get("message") or error.get("type") or "unknown error")
        status = _error_status(error.get("status")) or _error_status(error.get("statusCode"))
        response = error.get("response") if isinstance(error.get("response"), dict) else None
        if status is None and response is not None:
            status = _error_status(response.get("status"))
        retry_ms: Any = None
        for source in (error, response, event):
            if isinstance(source, dict):
                if source.get("retryAfterMs") is not None:
                    retry_ms = source["retryAfterMs"]
                    break
                if source.get("retry_after_ms") is not None:
                    retry_ms = source["retry_after_ms"]
                    break
        if isinstance(retry_ms, (int, float)) and not isinstance(retry_ms, bool) and retry_ms >= 0:
            retry_after = float(retry_ms) / 1000.0
        else:
            for source in (error, response, event):
                if isinstance(source, dict) and source.get("retryAfter") is not None:
                    value = source["retryAfter"]
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                        retry_after = float(value)
                    break
    else:
        message = "unknown error"
    message = message.strip()[:800] or "unknown error"
    hint = _error_hint(err_type, message, status, retry_after)
    quota = _is_quota_error(f"{err_type} {message}", status)
    return ProviderError(
        f"OpenCode error for {model}: {message}{hint}",
        status=status,
        retry_after=retry_after,
        no_retry=quota,
    )


def _finish_usage(event: dict[str, Any], timing: StreamTiming) -> None:
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    tokens = part.get("tokens") or event.get("tokens") or {}
    if isinstance(tokens, dict):
        incoming = tokens.get("input", tokens.get("inputTokens"))
        outgoing = tokens.get("output", tokens.get("outputTokens"))
        if isinstance(incoming, int) and not isinstance(incoming, bool):
            timing.input_tokens = (timing.input_tokens or 0) + incoming
        if isinstance(outgoing, int) and not isinstance(outgoing, bool):
            timing.output_tokens = (timing.output_tokens or 0) + outgoing
    cost = part.get("cost", event.get("cost"))
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
        timing.cost_usd = (timing.cost_usd or 0.0) + float(cost)


def _is_tool_event(event: dict[str, Any]) -> bool:
    kind = str(event.get("type") or "").lower().replace("-", "_")
    if kind in _TOOL_EVENT_TYPES or kind.startswith("tool_") or kind.endswith("_tool"):
        return True
    part = event.get("part")
    if isinstance(part, dict):
        part_type = str(part.get("type") or "").lower().replace("-", "_")
        if part_type in _TOOL_EVENT_TYPES or part_type.startswith("tool_"):
            return True
    return False


def _tool_stopped() -> ProviderError:
    return ProviderError("OpenCode tried to use a tool, which Freefall does not allow; the step was stopped")


def _process_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return data


def _failure_text(stderr: str, extra: list[str]) -> str:
    text = " ".join((stderr or "").split())
    if not text and extra:
        text = " ".join(" ".join(extra).split())
    return text[-1200:]


def _prompt_fallback_needed(stderr: str, extra: list[str]) -> bool:
    text = " ".join([stderr or "", *extra]).lower()
    return any(clue in text for clue in _PROMPT_USAGE_CLUES)


def _taskkill_path() -> str:
    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    return taskkill if os.path.isfile(taskkill) else "taskkill"


def _force_kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Synchronous last resort used when the caller is being cancelled."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                [_taskkill_path(), "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Stop the OpenCode wrapper and all of its descendants."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        taskkill = _taskkill_path()
        try:
            killer = await asyncio.create_subprocess_exec(
                taskkill,
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            async with asyncio.timeout(5):
                await killer.wait()
        except (OSError, TimeoutError, ProcessLookupError):
            pass
        try:
            async with asyncio.timeout(5):
                await proc.wait()
        except (TimeoutError, ProcessLookupError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        async with asyncio.timeout(3):
            await proc.wait()
    except TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await proc.wait()


class OpenCodeProvider:
    name = "opencode"

    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(
        self,
        model: str,
        config: Any = None,
        *,
        opencode_bin: str | None = None,
        turn_timeout_s: float = DEFAULT_TIMEOUT_S,
        find: Any = None,
    ) -> None:
        self.model = normalize_model(model)
        self.name = f"opencode:{self.model}"
        self.config = config
        self.opencode_bin = opencode_bin
        self.turn_timeout_s = turn_timeout_s
        self._find = find
        self.timing = StreamTiming()

    def _cli(self) -> str:
        if self.opencode_bin:
            raw = os.path.expanduser(self.opencode_bin).strip('"')
            path = os.path.abspath(raw) if os.path.isabs(raw) and _executable_file(raw) else None
        else:
            path = (self._find or find_opencode)(self.config)
        if not path:
            raise ProviderError(
                "OpenCode CLI not found. Install OpenCode or set opencode_bin / FREEFALL_OPENCODE_BIN to its path."
            )
        return path

    async def _attempt(
        self,
        args: list[str],
        prompt_path: Path,
        workdir: Path,
        *,
        allow_prompt_fallback: bool,
        use_stdin: bool = True,
    ) -> AsyncIterator[Delta]:
        proc: asyncio.subprocess.Process | None = None
        stderr_task: asyncio.Task[bytes] | None = None
        emitted = 0
        saw_event = False
        extra_output: list[str] = []
        try:
            stdin_file = prompt_path.open("rb") if use_stdin else None
            try:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *args,
                        stdin=stdin_file if stdin_file is not None else asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=str(workdir),
                        env=child_env(args[0]),
                        limit=4 * 1024 * 1024,
                        **_process_kwargs(),
                    )
                except (OSError, ValueError) as exc:
                    raise ProviderError(f"could not start the OpenCode CLI: {exc}") from exc
            finally:
                if stdin_file is not None:
                    stdin_file.close()
            self.timing.mark_headers()
            stderr_task = asyncio.create_task(proc.stderr.read())
            deadline = asyncio.get_running_loop().time() + self.turn_timeout_s
            seen: dict[str, str] = {}

            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                try:
                    async with asyncio.timeout_at(deadline):
                        line = await proc.stdout.readline()
                except ValueError as exc:
                    raise ProviderError("OpenCode sent an event line larger than Freefall accepts") from exc
                if not line:
                    break
                text_line = _decode(line).strip()
                if not text_line:
                    continue
                try:
                    event = json.loads(text_line)
                except ValueError:
                    if len(extra_output) < 20:
                        extra_output.append(text_line[:1000])
                    continue
                if not isinstance(event, dict):
                    continue
                saw_event = True
                kind = str(event.get("type") or "")
                if kind == "text":
                    part = event.get("part") if isinstance(event.get("part"), dict) else {}
                    if part.get("type") not in (None, "text"):
                        continue
                    text = part.get("text")
                    if not isinstance(text, str) or not text:
                        continue
                    part_id = str(part.get("id") or event.get("id") or "text")
                    delta = _next_text(seen, part_id, text)
                    if delta:
                        self.timing.mark_token()
                        yield Delta(delta, emitted)
                        emitted += len(delta)
                elif kind == "error":
                    raise _event_error(event, self.model)
                elif _is_tool_event(event):
                    raise _tool_stopped()
                elif kind == "step_finish":
                    part = event.get("part") if isinstance(event.get("part"), dict) else {}
                    reason = str(part.get("reason") or event.get("reason") or event.get("finish_reason") or "")
                    if reason.lower().replace("_", "-") in {"tool-calls", "tool-call", "tool", "tool-use"}:
                        raise _tool_stopped()
                    _finish_usage(event, self.timing)

            remaining = max(0.1, deadline - asyncio.get_running_loop().time())
            async with asyncio.timeout_at(deadline):
                await proc.wait()
            stderr = ""
            if stderr_task is not None:
                try:
                    async with asyncio.timeout(remaining):
                        stderr = _decode(await asyncio.shield(stderr_task))
                except (TimeoutError, asyncio.CancelledError):
                    stderr = ""
            if proc.returncode != 0:
                if (
                    allow_prompt_fallback
                    and emitted == 0
                    and not saw_event
                    and _prompt_fallback_needed(stderr, extra_output)
                ):
                    raise _RetryPromptFile
                tail = _failure_text(stderr, extra_output)
                detail = f": {tail}" if tail else ""
                hint = _error_hint("", tail, None, None)
                quota = _is_quota_error(tail, None)
                raise ProviderError(
                    f"OpenCode exited with status {proc.returncode}{detail}{hint}",
                    status=proc.returncode,
                    no_retry=quota,
                )
            if emitted == 0:
                tail = _failure_text(stderr, extra_output)
                detail = f": {tail}" if tail else ""
                if not saw_event and extra_output:
                    raise ProviderError(f"OpenCode sent malformed output{detail}")
                hint = _error_hint("", tail, None, None)
                quota = _is_quota_error(tail, None)
                raise ProviderError(f"OpenCode returned no text{detail}{hint}", no_retry=quota)
        except TimeoutError as exc:
            raise ProviderError(f"the OpenCode turn took longer than {self.turn_timeout_s:g} s") from exc
        finally:
            try:
                if proc is not None and proc.returncode is None:
                    term = asyncio.ensure_future(_terminate_process(proc))
                    try:
                        await asyncio.shield(term)
                    except asyncio.CancelledError:
                        _force_kill_tree(proc)
                        term.cancel()
                        with contextlib.suppress(BaseException):
                            await term
                        raise
            finally:
                if stderr_task is not None and not stderr_task.done():
                    stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await stderr_task

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[Delta]:
        self.timing = StreamTiming()
        opencode = self._cli()
        prompt = build_prompt(messages)
        if not prompt.strip():
            raise ProviderError("no prompt text for OpenCode")
        scratch = Path(tempfile.mkdtemp(prefix="freefall-opencode-"))
        workdir = scratch / "project"
        attachments = workdir / "attachments"
        try:
            (workdir / ".opencode").mkdir(parents=True, exist_ok=True)
            attachments.mkdir(parents=True, exist_ok=True)
            (workdir / ".opencode" / "opencode.json").write_text(
                json.dumps(opencode_config(), indent=2), encoding="utf-8"
            )
            prompt_path = scratch / "prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8", newline="\n")
            files: list[str] = []
            for index, frame in enumerate(images, 1):
                image_path = attachments / f"screen-{index}.jpg"
                image_path.write_bytes(frame.jpeg)
                files.append(str(image_path))

            for via_prompt_file in (False, True):
                turn_files = [*files, str(prompt_path)] if via_prompt_file else files
                args = run_args(opencode, self.model, turn_files, PROMPT_FILE_MESSAGE if via_prompt_file else None)
                try:
                    async for delta in self._attempt(
                        args,
                        prompt_path,
                        workdir,
                        allow_prompt_fallback=not via_prompt_file,
                        use_stdin=not via_prompt_file,
                    ):
                        yield delta
                except _RetryPromptFile:
                    if via_prompt_file:
                        raise ProviderError("OpenCode rejected the prompt file fallback") from None
                    continue
                break
            self.timing.mark_done()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def create(model: str, config: Any = None) -> OpenCodeProvider:
    return OpenCodeProvider(model, config, opencode_bin=getattr(config, "opencode_bin", "") or None)
