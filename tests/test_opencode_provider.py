"""`opencode:` provider: the user's installed OpenCode CLI and its free models.

Every test here uses a fake OpenCode executable that replays JSONL events and
records its arguments. No real OpenCode CLI, model or OpenCode account is used.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall import cli
from freefall import config as config_mod
from freefall import server as server_mod
from freefall.config import Config, ConfigError
from freefall.providers import VENDORS, get_provider, opencode
from freefall.providers.base import Message, ProviderError, blip_delay, next_step
from freefall.safety import egress
from freefall.server.dispatch import VENDOR_NAMES
from freefall.types import Frame

MSGS = [
    Message("system", "SYSTEM PROMPT\nReply with command lines only."),
    Message("user", "Task: click the first button"),
]
PROMPT = opencode.build_prompt(MSGS)
FRAME1 = Frame(b"\xff\xd8one", 10, 10, 0.0)
FRAME2 = Frame(b"\xff\xd8two-two", 20, 20, 0.0)

SLEEPER_STUB = r'''
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import time

SETTINGS = __SETTINGS__
LOG = __LOG__

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _files_from_argv(argv):
    found = []
    index = 0
    while index < len(argv):
        if argv[index] in ("--file", "-f") and index + 1 < len(argv):
            path = argv[index + 1]
            item = {"path": path, "exists": os.path.exists(path)}
            if item["exists"]:
                data = pathlib.Path(path).read_bytes()
                item["size"] = len(data)
                item["sha256"] = hashlib.sha256(data).hexdigest()
                if path.lower().endswith(".txt"):
                    item["text"] = data.decode("utf-8", "replace")
            found.append(item)
            index += 2
        else:
            index += 1
    return found


def main():
    argv = sys.argv[1:]
    settings = json.loads(pathlib.Path(SETTINGS).read_text(encoding="utf-8"))
    if argv == ["--version"]:
        if settings.get("version_error"):
            sys.stderr.write("version failed\n")
            sys.exit(1)
        print(settings.get("version", "opencode test 1.0"))
        return
    try:
        stdin_bytes = sys.stdin.buffer.read() if sys.stdin is not None else b""
    except Exception:
        stdin_bytes = b""
    config_path = os.path.join(os.getcwd(), ".opencode", "opencode.json")
    record = {
        "argv": argv,
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "stdin": stdin_bytes.decode("utf-8", "replace"),
        "files": _files_from_argv(argv),
        "config": json.loads(pathlib.Path(config_path).read_text(encoding="utf-8"))
        if os.path.exists(config_path)
        else None,
    }
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    if settings.get("slow_pid_file"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pathlib.Path(settings["slow_pid_file"]).write_text(str(child.pid), encoding="utf-8")
        time.sleep(60)
    if settings.get("require_message_arg") and not any(
        "Use the attached prompt file" in arg for arg in argv
    ):
        sys.stderr.write("error: no message provided\n")
        sys.stderr.flush()
        sys.exit(2)
    if settings.get("sleep"):
        time.sleep(float(settings["sleep"]))
    if settings.get("stderr"):
        sys.stderr.write(settings["stderr"])
        sys.stderr.flush()
    for event in settings.get("events", []):
        if isinstance(event, str):
            sys.stdout.write(event + "\n")
        else:
            sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    if settings.get("exit"):
        sys.exit(int(settings["exit"]))


if __name__ == "__main__":
    main()
'''


def make_cli(tmp_path: Path, settings: dict | None = None, name: str = "fake opencode"):
    """A fake `opencode` executable (a .cmd shim on Windows) and its log."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings_path = tmp_path / "opencode-settings.json"
    log_path = tmp_path / "opencode-log.jsonl"
    settings_path.write_text(json.dumps(settings or {}), encoding="utf-8")
    stub = tmp_path / "opencode_stub.py"
    source = SLEEPER_STUB.replace("__SETTINGS__", json.dumps(str(settings_path))).replace(
        "__LOG__", json.dumps(str(log_path))
    )
    if sys.platform == "win32":
        stub.write_text(source, encoding="utf-8")
        exe = tmp_path / f"{name}.cmd"
        exe.write_text(
            f'@echo off\r\n"{sys.executable}" "{stub}" %*\r\n',
            encoding="utf-8",
        )
    else:
        exe = tmp_path / name
        exe.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    def update(**changes):
        current = json.loads(settings_path.read_text(encoding="utf-8"))
        current.update(changes)
        settings_path.write_text(json.dumps(current), encoding="utf-8")

    def entries():
        if not log_path.exists():
            return []
        return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    return SimpleNamespace(path=str(exe), settings=settings_path, log=log_path, update=update, entries=entries)


def provider_for(fake, model="deepseek-v4.1-flash-free", **kw):
    spec = f"opencode:{model}"
    cfg = Config(provider=spec, opencode_bin=fake.path)
    provider = get_provider(spec, cfg)
    for key, value in kw.items():
        setattr(provider, key, value)
    return provider


def run_stream(provider, messages=MSGS, images=()):
    async def go():
        chunks = []
        async for delta in provider.stream(messages, images=images):
            chunks.append(delta)
        return "".join(chunks)

    return asyncio.run(go())


def text_event(part_id: str, text: str) -> dict:
    return {"type": "text", "part": {"id": part_id, "type": "text", "text": text}}


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def make_fake_executable(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@echo off\r\n" if sys.platform == "win32" else "#!/bin/sh\n", encoding="utf-8")
    if sys.platform != "win32":
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# ------------------------------------------------------------------ pure helpers
def test_model_normalization_and_provider_contract():
    assert opencode.normalize_model("deepseek-v4.1-flash-free") == "opencode/deepseek-v4.1-flash-free"
    assert opencode.normalize_model("  opencode/deepseek-v4.1-flash-free ") == "opencode/deepseek-v4.1-flash-free"
    assert opencode.normalize_model("anthropic/claude-haiku") == "anthropic/claude-haiku"
    with pytest.raises(ProviderError, match="no OpenCode model"):
        opencode.normalize_model("   ")

    cfg = Config(opencode_bin="C:/tools/opencode.cmd")
    provider = get_provider("opencode:deepseek-v4.1-flash-free", cfg)
    assert provider.model == "opencode/deepseek-v4.1-flash-free"
    assert provider.name == "opencode:opencode/deepseek-v4.1-flash-free"
    assert provider.supports_images is True
    assert provider.supports_audio_in is False
    assert provider.coordinate_space == "pixels"
    with pytest.raises(ConfigError):
        get_provider("opencode:", cfg)


def test_run_args_and_tool_less_agent_config():
    args = opencode.run_args("C:/tools/opencode.cmd", "deepseek-v4.1-flash-free", ["C:/a.jpg", "C:/b.jpg"])
    assert args == [
        "C:/tools/opencode.cmd",
        "run",
        "--standalone",
        "--model",
        "opencode/deepseek-v4.1-flash-free",
        "--format",
        "json",
        "--agent",
        "freefall",
        "--file",
        "C:/a.jpg",
        "--file",
        "C:/b.jpg",
    ]
    cfg = opencode.opencode_config()
    deny = [{"action": "*", "resource": "*", "effect": "deny"}]
    assert cfg["permissions"] == deny
    assert cfg["agents"][opencode.AGENT_NAME]["mode"] == "primary"
    assert cfg["agents"][opencode.AGENT_NAME]["permissions"] == deny


def test_child_env_keeps_opencode_needs_and_drops_unrelated_keys(tmp_path):
    tools = tmp_path / "tools"
    env = {
        "PATH": f".{os.pathsep}relative{os.pathsep}{tools}",
        "OPENAI_API_KEY": "sk-openai-secret",
        "OPENROUTER_API_KEY": "sk-or-secret",
        "FREEFALL_PROVIDER": "openrouter:x/y",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "OPENCODE_AUTH": "kept",
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "NPM_CONFIG_CACHE": str(tmp_path / "npm"),
        "HOME": str(tmp_path / "home"),
        "TEMP": str(tmp_path / "temp"),
        "HTTPS_PROXY": "http://proxy.example:8080",
        "LC_ALL": "C.UTF-8",
        "SystemRoot": r"C:\Windows",
    }
    child = opencode.child_env("opencode", env)
    assert child["PATH"] == str(tools)
    assert child["OPENCODE_AUTH"] == "kept"
    assert child["XDG_CONFIG_HOME"] == str(tmp_path / "xdg")
    assert child["NPM_CONFIG_CACHE"] == str(tmp_path / "npm")
    assert child["HOME"] == str(tmp_path / "home")
    assert child["TEMP"] == str(tmp_path / "temp")
    assert child["HTTPS_PROXY"] == "http://proxy.example:8080"
    assert child["LC_ALL"] == "C.UTF-8"
    assert child["SystemRoot"] == r"C:\Windows"
    for secret in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "FREEFALL_PROVIDER", "AWS_SECRET_ACCESS_KEY"):
        assert secret not in child


def test_find_opencode_path_shims_and_untrusted_entries(tmp_path, monkeypatch):
    name = "opencode.cmd" if sys.platform == "win32" else "opencode"
    tools = make_fake_executable(tmp_path / "tools" / name)
    work = tmp_path / "work"
    planted = make_fake_executable(work / name)
    monkeypatch.chdir(work)
    pathext = {"PATHEXT": ".CMD;.EXE;.BAT"} if sys.platform == "win32" else {}

    # Relative and current-folder PATH entries never pick a planted file.
    for path in [".", "", str(work), f".{os.pathsep}{work}", f"{work}{os.pathsep}{work}"]:
        assert opencode.find_opencode(None, env={"PATH": path, **pathext}) is None, path
    assert planted.exists()
    assert opencode.find_opencode(None, env={"PATH": f".{os.pathsep}{tools.parent}", **pathext}) == str(tools)

    # Explicit absolute paths win; relative ones are refused.
    assert opencode.find_opencode(Config(opencode_bin=str(tools)), env={}) == str(tools)
    assert opencode.find_opencode(Config(opencode_bin=name), env={}) is None
    assert opencode.find_opencode(Config(opencode_bin=f".{os.sep}{name}"), env={}) is None
    assert opencode.find_opencode(None, env={"FREEFALL_OPENCODE_BIN": str(tools), **pathext}) == str(tools)
    assert opencode.find_opencode(None, env={"FREEFALL_OPENCODE_BIN": name}) is None
    assert opencode.find_opencode(Config(opencode_bin=str(tmp_path / "missing")), env={}) is None


def test_cli_version_uses_the_fake_cli(tmp_path):
    fake = make_cli(tmp_path, {"version": "opencode v9.9.9"})
    assert opencode.cli_version(fake.path) == "opencode v9.9.9"
    fake.update(version_error=True)
    assert opencode.cli_version(fake.path) == "version unknown"


def test_process_kwargs_hide_console_on_windows_and_use_own_group():
    kwargs = opencode._process_kwargs()
    if sys.platform == "win32":
        flags = kwargs["creationflags"]
        assert flags & subprocess.CREATE_NO_WINDOW
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs == {"start_new_session": True}


# ------------------------------------------------------------------ streaming and cleanup
def test_stream_attaches_screenshots_uses_stdin_and_restricts_tools(tmp_path, monkeypatch):
    fake = make_cli(
        tmp_path,
        {
            "events": [
                {"type": "step_start", "part": {"type": "step-start"}},
                text_event("p1", 'done "ok"\n'),
                {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 120, "output": 9}, "cost": 0.002}},
            ]
        },
    )
    parent = tmp_path / "temp dir \u975e"
    parent.mkdir()
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(suffix=None, prefix=None, dir=None):
        where = str(parent) if dir is None else dir
        path = real_mkdtemp(suffix=suffix, prefix=prefix, dir=where)
        created.append(Path(path))
        return path

    monkeypatch.setattr(
        opencode,
        "tempfile",
        SimpleNamespace(mkdtemp=mkdtemp, gettempdir=tempfile.gettempdir),
    )
    provider = provider_for(fake)
    result = run_stream(provider, images=[FRAME1, FRAME2])
    assert result == 'done "ok"\n'

    entries = fake.entries()
    assert len(entries) == 1
    record = entries[0]
    argv = record["argv"]
    assert argv[:8] == [
        "run",
        "--standalone",
        "--model",
        "opencode/deepseek-v4.1-flash-free",
        "--format",
        "json",
        "--agent",
        "freefall",
    ]
    assert "--file" in argv
    assert record["stdin"] == PROMPT
    assert all(PROMPT not in arg for arg in argv)
    assert all("SYSTEM PROMPT" not in arg and "click the first button" not in arg for arg in argv)
    assert record["config"] == opencode.opencode_config()
    assert os.path.normcase(record["cwd"]).startswith(os.path.normcase(str(parent)))

    files = record["files"]
    assert len(files) == 2
    assert [Path(item["path"]).name for item in files] == ["screen-1.jpg", "screen-2.jpg"]
    assert all(item["exists"] for item in files)
    assert files[0]["sha256"] == hashlib.sha256(FRAME1.jpeg).hexdigest()
    assert files[1]["size"] == len(FRAME2.jpeg)
    assert all("\u975e" in item["path"] for item in files)
    assert (provider.timing.input_tokens, provider.timing.output_tokens) == (120, 9)
    assert provider.timing.cost_usd == pytest.approx(0.002)
    assert provider.timing.first_token_at is not None and provider.timing.done_at is not None
    assert created and all(not path.exists() for path in created)


def test_stream_dedupes_repeated_and_cumulative_text_and_sums_usage(tmp_path):
    unicode_line = 'type "caf\u00e9"\n'
    events = [
        {"type": "step_start", "part": {"type": "step-start"}},
        text_event("p1", 'click 1 2\n'),
        text_event("p1", 'click 1 2\n'),  # same cumulative part again
        text_event("p1", 'click 1 2\nsay "hi"\n'),
        text_event("p2", unicode_line),
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 100, "output": 20}, "cost": 0.0012}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 50, "output": 10}, "cost": 0.0003}},
    ]
    fake = make_cli(tmp_path, {"events": events})
    provider = provider_for(fake)

    async def go():
        chunks = []
        async for delta in provider.stream(MSGS):
            chunks.append(delta)
        return chunks

    chunks = asyncio.run(go())
    assert isinstance(chunks[0], str)
    assert "".join(chunks) == 'click 1 2\nsay "hi"\n' + unicode_line
    # Delta offsets follow the reply text so the brain's stream guard sees one copy.
    offsets = [getattr(chunk, "offset", None) for chunk in chunks]
    assert all(isinstance(offset, int) for offset in offsets)
    assert offsets == sorted(offsets)
    assert "".join(chunks).count("click 1 2") == 1
    assert (provider.timing.input_tokens, provider.timing.output_tokens) == (150, 30)
    assert provider.timing.cost_usd == pytest.approx(0.0015)


def test_prompt_file_fallback_when_cli_rejects_stdin(tmp_path):
    fake = make_cli(
        tmp_path,
        {
            "require_message_arg": True,
            "events": [text_event("p1", 'done "ok"\n')],
        },
    )
    provider = provider_for(fake)
    assert run_stream(provider) == 'done "ok"\n'
    entries = fake.entries()
    assert len(entries) == 2
    first, second = entries
    assert first["stdin"] == PROMPT
    assert all(not arg.endswith("prompt.txt") for arg in first["argv"])
    assert second["stdin"] == ""  # stdin is closed on the prompt-file attempt
    assert opencode.PROMPT_FILE_MESSAGE in second["argv"]
    assert all(PROMPT not in arg for arg in second["argv"])
    prompt_files = [item for item in second["files"] if item["path"].endswith("prompt.txt")]
    assert len(prompt_files) == 1 and prompt_files[0]["text"] == PROMPT


def test_cleanup_after_failure_and_missing_cli(tmp_path, monkeypatch):
    fake = make_cli(tmp_path, {"exit": 2, "stderr": "Error: model not found\n"})
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(suffix=None, prefix=None, dir=None):
        path = real_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
        created.append(Path(path))
        return path

    monkeypatch.setattr(
        opencode, "tempfile", SimpleNamespace(mkdtemp=mkdtemp, gettempdir=tempfile.gettempdir)
    )
    with pytest.raises(ProviderError, match="exited with status 2"):
        run_stream(provider_for(fake))
    assert created and all(not path.exists() for path in created)

    missing = Config(provider="opencode:opencode/x", opencode_bin=str(tmp_path / "missing.cmd"))
    with pytest.raises(ProviderError, match="OpenCode CLI not found"):
        run_stream(get_provider("opencode:opencode/x", missing))


# ------------------------------------------------------------------ error handling
def test_quota_error_reports_reset_wait_and_is_not_retried(tmp_path):
    fake = make_cli(
        tmp_path,
        {
            "events": [
                {
                    "type": "error",
                    "error": {
                        "type": "provider.free-limit",
                        "message": "Free usage limit reached. Connect a provider or subscribe to OpenCode Go "
                        "to keep going, or switch models.",
                        "status": 429,
                        "response": {"body": "{}"},
                        "retryAfterMs": 3989000,
                    },
                }
            ]
        },
    )
    with pytest.raises(ProviderError) as caught:
        run_stream(provider_for(fake))
    exc = caught.value
    text = str(exc)
    assert "Free usage limit reached" in text
    assert "Wait about 1 h 6 min" in text
    assert "switch to another OpenCode model" in text
    assert exc.status == 429
    assert exc.retry_after == pytest.approx(3989.0)
    assert exc.no_retry is True
    assert blip_delay(exc) is None
    assert "reset" in (next_step(exc) or "")


@pytest.mark.parametrize(
    ("error", "words"),
    [
        ({"type": "auth", "message": "Not signed in", "status": 401}, "opencode auth login"),
        ({"type": "provider", "message": "Provider unavailable"}, "opencode auth login"),
        ({"type": "not-found", "message": "Model not found: opencode/nope", "status": 404}, "opencode models"),
    ],
)
def test_event_errors_have_actionable_hints(tmp_path, error, words):
    fake = make_cli(tmp_path, {"events": [{"type": "error", "error": error}]})
    with pytest.raises(ProviderError) as caught:
        run_stream(provider_for(fake))
    assert words in str(caught.value)


def test_nonzero_exit_malformed_and_empty_output_errors(tmp_path):
    failing = make_cli(tmp_path, {"exit": 2, "stderr": "Error: model not found: opencode/nope\n"})
    with pytest.raises(ProviderError) as caught:
        run_stream(provider_for(failing))
    assert "exited with status 2" in str(caught.value)
    assert "opencode models" in str(caught.value)

    malformed = make_cli(tmp_path / "malformed", {"events": ["not json at all", "{also bad"]})
    with pytest.raises(ProviderError, match="malformed output"):
        run_stream(provider_for(malformed))

    empty = make_cli(tmp_path / "empty", {"events": [{"type": "step_start", "part": {"type": "step-start"}}]})
    with pytest.raises(ProviderError, match="returned no text"):
        run_stream(provider_for(empty))

    quota = make_cli(
        tmp_path / "quota",
        {"exit": 1, "stderr": "Error: 429 Free usage limit reached; retryAfterMs 600000\n"},
    )
    with pytest.raises(ProviderError) as caught:
        run_stream(provider_for(quota))
    assert "switch to another OpenCode model" in str(caught.value)
    assert caught.value.no_retry is True


@pytest.mark.parametrize(
    "events",
    [
        [{"type": "tool", "part": {"type": "tool", "tool": "bash", "state": {"status": "running"}}}],
        [{"type": "tool-invocation", "part": {"type": "tool-invocation"}}],
        [text_event("p1", 'click 1 2\n'), {"type": "tool_use", "part": {"type": "tool_use"}}],
        [{"type": "step_finish", "part": {"reason": "tool-calls"}}],
    ],
)
def test_tool_activity_stops_the_turn(tmp_path, events):
    fake = make_cli(tmp_path, {"events": events})
    with pytest.raises(ProviderError, match="tried to use a tool"):
        run_stream(provider_for(fake))


def test_turn_timeout_stops_the_process(tmp_path):
    fake = make_cli(tmp_path, {"sleep": 30})
    provider = provider_for(fake, turn_timeout_s=0.3)
    started = time.monotonic()
    with pytest.raises(ProviderError, match="took longer than 0.3 s"):
        run_stream(provider)
    assert time.monotonic() - started < 8.0


def test_cancellation_terminates_the_process_tree(tmp_path, monkeypatch):
    pid_file = tmp_path / "child.pid"
    fake = make_cli(tmp_path, {"slow_pid_file": str(pid_file)})
    created = []
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(suffix=None, prefix=None, dir=None):
        path = real_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
        created.append(Path(path))
        return path

    monkeypatch.setattr(
        opencode, "tempfile", SimpleNamespace(mkdtemp=mkdtemp, gettempdir=tempfile.gettempdir)
    )
    provider = provider_for(fake, turn_timeout_s=30)

    async def go():
        stream = provider.stream(MSGS)
        task = asyncio.create_task(stream.__anext__())
        deadline = asyncio.get_running_loop().time() + 8
        while not pid_file.exists():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stream.aclose()
        return child_pid

    child_pid = asyncio.run(go())
    assert wait_until(lambda: not pid_alive(child_pid), timeout=8.0)
    assert created and all(not path.exists() for path in created)


# ------------------------------------------------------------------ config, doctor, CLI, privacy
def test_opencode_requires_no_key_and_is_registered():
    assert VENDORS["opencode"] == "opencode"
    assert VENDOR_NAMES["opencode"] == "OpenCode"
    assert cli._key_vendor("opencode:opencode/deepseek-v4.1-flash-free") is None
    cfg = Config()
    assert cli._key_vendor("opencode:deepseek-v4.1-flash-free") is None
    assert cli._vendor_has_key(cfg, "opencode:opencode/deepseek-v4.1-flash-free")


def test_opencode_bin_cannot_come_from_a_cloned_repo(tmp_path, monkeypatch, capsys):
    planted = make_fake_executable(tmp_path / "repo" / ("opencode.cmd" if sys.platform == "win32" else "opencode"))
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "none.toml", config_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path / "repo")
    (tmp_path / "repo" / "freefall.toml").write_text(
        f"opencode_bin = {json.dumps(str(planted))}\n", encoding="utf-8"
    )
    cfg = config_mod.load_config()
    assert cfg.opencode_bin == ""
    assert "opencode_bin" in capsys.readouterr().err
    assert config_mod.load_config(tmp_path / "repo" / "freefall.toml").opencode_bin == str(planted)


def test_doctor_reports_opencode_and_the_no_key_path(monkeypatch):
    cfg = Config(provider="opencode:opencode/deepseek-v4.1-flash-free")

    line, fix = cli.opencode_plan_check(cfg, find=lambda c: None, version=lambda p, c: "unused")
    assert "OpenCode CLI not found" in line
    assert fix and "Install OpenCode" in fix
    optional_line, optional_fix = cli.opencode_plan_check(
        Config(provider="fake:demo"), find=lambda c: None, version=lambda p, c: "unused"
    )
    assert "not found" in optional_line and optional_fix is None

    ok_line, ok_fix = cli.opencode_plan_check(
        cfg, find=lambda c: "C:/tools/opencode.cmd", version=lambda p, c: "opencode v2.6.5"
    )
    assert "C:/tools/opencode.cmd" in ok_line and "opencode v2.6.5" in ok_line
    assert "; selected" in ok_line and ok_fix is None

    bad_line, bad_fix = cli.opencode_plan_check(
        cfg, find=lambda c: "C:/tools/opencode.cmd", version=lambda p, c: "version unknown"
    )
    assert "version check failed" in bad_line
    assert bad_fix and "OpenCode" in bad_fix

    assert cli.opencode_plan_check(
        Config(provider="fake:demo"),
        find=lambda c: "C:/tools/opencode.cmd",
        version=lambda p, c: "version unknown",
    )[1] is None

    fixes = []
    cli._model_fixes(fixes, set(), set(), cfg, (None, None))
    assert fixes and "OpenCode" in " ".join(fixes)
    fixes = []
    cli._model_fixes(fixes, set(), {"opencode"}, cfg, (None, None))
    assert fixes == []


def test_doctor_prints_the_opencode_line_without_running_real_clis(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))

    async def no_local(cfg):
        return []

    monkeypatch.setattr(cli, "_local_servers", no_local)
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    monkeypatch.setattr(cli, "pointer_check", lambda cfg: ("off", None))
    monkeypatch.setattr(cli, "voice_check", lambda cfg: ("off", None))
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda cfg: ("not used", None))
    monkeypatch.setattr(cli, "agent_accounts_check", lambda: [])
    monkeypatch.setattr(
        cli, "opencode_plan_check", lambda cfg: ("OpenCode CLI at C:/tools/opencode.cmd, opencode v2.6.5; selected", None)
    )
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: Config(provider="opencode:opencode/x", decider="local"))
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "OpenCode:" in out and "opencode v2.6.5; selected" in out


def test_opencode_is_a_named_hosted_planner_and_explicit_only():
    cfg = Config(provider="fake:demo", decider="local")
    assert not egress.is_local("provider", "opencode:opencode/deepseek-v4.1-flash-free", cfg)
    with pytest.raises(ValueError, match="not allowed"):
        egress.check("provider", "opencode:opencode/deepseek-v4.1-flash-free", cfg)
    assert "opencode" not in egress.OFFLINE_PROVIDERS and "opencode" not in egress.SELF_HOSTED

    selected = Config(provider="opencode:opencode/deepseek-v4.1-flash-free", decider="local")
    assert egress.check("provider", "opencode:opencode/deepseek-v4.1-flash-free", selected)
    assert egress.keep_local(selected) == []

    allowed = Config(provider="fake:demo", decider="local", allowed_providers=["opencode"])
    assert egress.check("provider", "opencode:opencode/other-free", allowed)
    exact = Config(
        provider="fake:demo",
        decider="local",
        allowed_providers=["opencode:opencode/deepseek-v4.1-flash-free"],
    )
    assert egress.check("provider", "opencode:opencode/deepseek-v4.1-flash-free", exact)
    with pytest.raises(ValueError, match="not allowed"):
        egress.check("provider", "opencode:opencode/other-free", exact)


def test_no_keys_opencode_planner_keeps_local_decider_and_no_missing_key_note(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    spec = "opencode:opencode/deepseek-v4.1-flash-free"
    cfg = Config(provider=spec, decider="openai:gpt-6-luna", stt="openai:gpt-4o-mini-transcribe")
    notes = cli.serve_notes(cfg)
    assert cfg.provider == spec  # no key needed, so no missing-key rewrite
    assert cfg.decider == "local"  # no OpenAI key: offline safety checker
    assert cfg.stt == "off"
    assert not any(f"model {spec} needs" in note for note in notes)
    assert any("using the offline 'local' checker" in note for note in notes)

    fixes = []
    cli._model_fixes(fixes, set(), {"opencode"}, cfg, (None, None))
    assert fixes == []


def test_only_named_hosted_uses_explicit_opencode_with_local_decider(tmp_path, monkeypatch, capsys):
    for name in list(os.environ):
        if name.startswith("FREEFALL_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "none.toml"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("FREEFALL_PROVIDER", "opencode:opencode/deepseek-v4.1-flash-free")
    seen = {}

    async def fake_serve(host, port, cfg):
        seen["cfg"] = cfg

    monkeypatch.setattr(server_mod, "serve", fake_serve)
    args = cli.build_parser().parse_args(["serve", "--only-named-hosted"])
    assert args.func(args) in (None, 0)
    cfg = seen["cfg"]
    assert cfg.provider == "opencode:opencode/deepseek-v4.1-flash-free"
    assert cfg.decider == "local" and cfg.stt == "off"
    out = capsys.readouterr().out
    assert "offline 'local' checker" in out
    assert "push to talk does not send your voice" in out
    assert "opencode" in cfg.provider and "opencode" not in {"fake"}


def test_session_created_names_the_opencode_provider_spec():
    from freefall.server.session import Session

    class WS:
        def __init__(self):
            self.sent = []

        async def send(self, msg):
            self.sent.append(json.loads(msg))

    async def created():
        ws = WS()
        cfg = Config(
            provider="opencode:opencode/deepseek-v4.1-flash-free",
            decider="local",
            stt="off",
        )
        await Session(cfg, ws=ws).create({"mode": "dry-run", "modes": ["dry-run"]})
        return next(event for event in ws.sent if event["type"] == "session.created")

    event = asyncio.run(created())
    assert event["data"]["provider"] == "opencode:opencode/deepseek-v4.1-flash-free"
    assert event["data"]["decider"] == "local"
