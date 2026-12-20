# Freefall: OpenCode CLI provider and Windows support

## Goal

Let Freefall use the locally installed `opencode` CLI and OpenCode's free models as its planner model, with no Freefall API key, and make that path work on Windows.

Example provider specs:

```text
opencode:opencode/deepseek-v4.1-flash-free
opencode:opencode/nemotron-3.5-super-vl-free
opencode:deepseek-v4.1-flash-free          # normalized to opencode/deepseek-v4.1-flash-free
```

The safety decider remains `local` by default when no API key is available.

## Non-goals and constraints

- Do not add a new Python dependency. The provider should use only the standard library plus existing Freefall helpers.
- Do not let OpenCode use its tools. Freefall must be the only component that executes mouse, keyboard, or shell actions, and every command must still pass Freefall's safety gate.
- Do not store API keys. Authentication stays inside OpenCode's own configuration.
- OpenCode's free models are hosted services. Screenshots and context leave the machine, so the Windows `--only-named-hosted` privacy rules must still apply.
- Free-model quotas still apply. A free-tier `429 Free usage limit reached` response must be reported clearly, with model switching or waiting as the remedy.

## Current architecture relevant to the change

- `src/freefall/providers/base.py` defines the `Provider` contract. The brain parses complete command lines from streamed text while the model is still writing.
- Each planner turn receives a complete system prompt and context. The provider receives messages, recent screenshot `Frame`s, and a token limit; it does not need an OpenCode conversation history.
- `src/freefall/providers/chatgpt.py` is the existing example of wrapping a local CLI as a provider, including subprocess environment trimming and cancellation.
- `src/freefall/providers/__init__.py` maps `vendor:model` specs to provider modules.
- `src/freefall/cli.py` checks which specs require API keys, runs `doctor`, and auto-selects the offline `local` decider when no key is present.
- The Windows client (`clients/windows`, `freefall-windows`) talks to the Python brain over a loopback WebSocket. The brain runs as `python -I -B -m freefall.cli serve ...`.
- `freefall-windows` can use an already-running brain via `--brain ws://127.0.0.1:8765/v1/session`. When no brain is listening, it can start its bundled brain.
- The Windows MSI bundles its own Python brain, so a new provider reaches the installed Start-menu flow only after rebuilding the MSI or running the modified source brain alongside the installed client.

## Design

### 1. Planner provider: `src/freefall/providers/opencode.py`

Implement a cross-platform provider with Windows-specific process handling.

#### Model and binary resolution

- Register vendor `opencode` in `VENDORS` as module `opencode`.
- Accept the full `provider/model` value after the Freefall vendor prefix. If the value has no `/`, prefix it with `opencode/` before passing it to `opencode run -m`.
- Find the CLI through:
  1. an explicit `opencode_bin` setting or `FREEFALL_OPENCODE_BIN`;
  2. `PATH`, resolving `.exe`, `.cmd`, or `.bat` shims on Windows.
- Never install or download OpenCode.

#### One turn per `stream()` call

For each `stream()` call:

1. Initialize `StreamTiming`.
2. Combine the system and user messages into a single prompt. Preserve Freefall's existing command grammar and instructions.
3. Write each screenshot's JPEG bytes to a uniquely named temporary file and attach it with repeated `--file` arguments.
4. Start `opencode run` with:
   - `-m <provider/model>`
   - `--format json`
   - `--agent freefall`
   - the attached screenshot files
   - the prompt supplied without placing long text on the Windows command line (stdin if supported by the installed version, otherwise a temporary prompt file attached to the message)
5. Read JSONL events from stdout as they arrive.
6. Yield only new model text as deltas. Account for text events that repeat or cumulatively extend earlier text so the brain never sees duplicated commands.
7. Read token usage and cost from finish events when available.
8. Mark completion and clean up temporary files in a `finally` block.

#### No-tools agent and isolation

Run OpenCode from a scratch working directory with a minimal project configuration that defines a dedicated agent named `freefall`.

- Deny every tool action, including read, edit, write/patch, glob, grep, shell, web fetch/search, skills, question, subagents, and MCP tools.
- Do not rely on a prompt asking the model not to use tools.
- Verify the exact configuration key and permission syntax against the installed OpenCode version (v2.6.5 here) before implementation.
- Keep the OpenCode authentication and provider configuration needed to reach free models. Do not isolate the CLI so heavily that it loses its logged-in OpenCode state.
- If an event indicates a disallowed tool call or unexpected tool activity, stop the process and raise a `ProviderError` instead of continuing the turn.

#### Streaming and error handling

- Parse OpenCode's `text`, `error`, `step_finish`, and terminal events without depending on undocumented fields where avoidable.
- Turn provider failures into useful errors:
  - missing CLI;
  - model not found;
  - not signed in or provider unavailable;
  - free usage limit / HTTP 429, including retry timing when supplied;
  - process exited without producing text;
  - turn timeout.
- Do not retry non-transient failures such as a missing model or exhausted free quota.
- Support cancellation. Stopping a turn must terminate the OpenCode process tree, not leave a Node child running.
- Set `supports_images = True` because screenshots are attached. Document that the selected model must support image input and verify which free models do.
- Set `supports_audio_in = False`. Pixel coordinates are the default unless testing shows the selected model needs otherwise.

### 2. Windows process support

Wrap process creation and termination behind helpers so tests can exercise them without launching the real CLI.

- On Windows, launch `.cmd` and `.bat` files through `cmd.exe` with strict argument quoting, or resolve the underlying executable from the npm shim when reliably possible.
- Use `CREATE_NO_WINDOW` so no console window flashes on every planner turn.
- Start the child in a new process group.
- On cancellation, timeout, or error, terminate the whole process tree (for example with Windows process-tree termination) and wait for it to exit.
- Keep an environment sufficient for the CLI to work:
  - `PATH`, `PATHEXT`, `ComSpec`, `SystemRoot`;
  - user profile and app-data directories;
  - proxy and certificate variables;
  - OpenCode configuration/authentication variables.
- Remove unrelated Freefall provider API keys from the child environment where practical.
- Avoid POSIX-only APIs such as `os.getuid()`, POSIX signals, `/tmp`, or shell launch assumptions.
- Handle temp paths, screenshot filenames, and working directories containing spaces and non-ASCII characters.

### 3. Configuration, CLI, doctor, and privacy

- Add an optional config field `opencode_bin` for an explicit CLI path. Treat it like `codex_bin`: it must not be settable from an untrusted working-directory config file.
- Add `opencode` to the no-key vendor handling in `src/freefall/cli.py` so Freefall does not ask for an API key.
- Update `doctor` to:
  - find and report the OpenCode CLI and version;
  - count a working OpenCode CLI as an available planner path;
  - show the absence of a planner API key as informational, not fatal, when OpenCode is usable;
  - give a Windows/PowerShell-appropriate fix hint.
- Keep the default decider behavior: use the offline `local` decider when no decider key exists, and support explicit `--decider local`.
- Update hosted-service naming and egress checks so an explicitly selected OpenCode provider is treated as a named hosted planner. It must appear in Windows `session.created` hosted-service reporting.
- Do not add `opencode` to default allowed MCP/client provider lists. An MCP caller must still be explicitly allowed to select it.

### 4. Running with the Windows client

Support two paths.

#### Source brain with the installed client

This is the quickest way to use the modified code without rebuilding the Rust client:

```powershell
.venv\Scripts\freefall.exe serve `
  --provider opencode:opencode/nemotron-3.5-super-vl-free `
  --decider local --port 8765
```

Then in another terminal:

```powershell
freefall-windows --brain ws://127.0.0.1:8765/v1/session --text "Open Notepad and type hello"
```

#### Installed or Start-menu Freefall

- Make the provider selectable without a Windows UI change by persisting the planner and decider in the user's Freefall config or environment.
- Ensure the Windows client's brain launch inherits a PATH that can find OpenCode, including npm global installs.
- Rebuild the MSI so the bundled Python brain includes the new provider. The provider requires no additional packages.
- Document the MSI rebuild prerequisite (Rust/MSVC and WiX). This machine currently lacks `cargo` on PATH, so that step may require installing the toolchain.

### 5. Tests

Add focused unit tests and Windows integration checks.

#### Provider unit tests

Use a fake OpenCode executable/script that replays JSONL events and records its arguments.

- Validates model normalization and `-m`.
- Confirms the dedicated no-tools agent is selected.
- Confirms every screenshot is written and attached.
- Confirms prompt text is not passed through the Windows command line.
- Handles streamed, repeated, and cumulative text events without duplicates.
- Handles token/cost finish events.
- Raises useful errors for malformed output, tool activity, missing model, quota errors, non-zero exit, and timeout.
- Cleans up temporary files on success, error, and cancellation.

#### Windows process tests

- Resolves an npm-style `.cmd` shim.
- Launches arguments and file paths containing spaces and non-ASCII text.
- Does not create a visible console window.
- Cancellation terminates the child and its descendants.
- Environment trimming keeps what OpenCode needs and drops unrelated API keys.

#### CLI and privacy tests

- `opencode` specs are recognized as requiring no API key.
- `doctor` reports a missing CLI, a working CLI, and free-tier errors correctly.
- Explicitly selected OpenCode is treated as a named hosted planner.
- Windows `--only-named-hosted` does not silently use an unnamed OpenCode provider.

#### Live verification

1. Run a dry-run planning turn with the source brain and OpenCode free model.
2. Check that returned commands target the intended app and that no OpenCode tool ran.
3. Start the source brain on port 8765 and connect with `freefall-windows --fake` or the fixture backend for the first end-to-end check.
4. Run a real dry-run task against a simple app such as Notepad.
5. Only then test real input with the local safety decider.

## Implementation order

1. Add the provider and pure parsing helpers.
2. Add Windows process launch and termination helpers with tests.
3. Register the vendor, config field, no-key handling, doctor output, and egress naming.
4. Run fake-CLI tests on Windows.
5. Do a live dry run through `freefall run`.
6. Verify the source brain with `freefall-windows --brain`.
7. Update documentation and, if requested, rebuild and check the MSI.

## Acceptance criteria

- A user with no LLM API key can run Freefall with an OpenCode free model through `freefall run` and `freefall serve`.
- The provider works on Windows with the installed npm `.cmd` shim, paths containing spaces, and no flashing console windows.
- OpenCode cannot use read, edit, shell, web, subagent, or MCP tools during a Freefall turn.
- Cancelling a turn leaves no OpenCode child processes behind.
- Screenshots are sent as image attachments, and the documented example model accepts them.
- The offline local decider works without a key.
- Windows reports OpenCode as the hosted planner, and explicit user selection is required before screen data is sent to it.
- Free-tier quota errors are clear and actionable.
- Source-brain use with the Windows client is documented, including how to rebuild the MSI for installed use.
