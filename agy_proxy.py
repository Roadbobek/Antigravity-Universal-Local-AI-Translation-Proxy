#!/usr/bin/env python3
"""
Antigravity Universal Local AI Translation Proxy (agy_proxy.py)

A lightweight, multi-protocol translation proxy that routes requests from local
and containerized applications (CVEngine, OpenWebUI, Cursor, Continue, LangChain,
LM Studio clients, Ollama clients, Anthropic clients, OpenAI SDKs) to the local
authenticated Antigravity CLI (`agy`) session on the Windows/WSL host.

Key Features:
- Accurate Live Model & Reasoning Discovery (Read-Only):
  - Queries `agy models --output-format json` and `agy --output-format json --print=/model`
    using immediate stdout resolution (killing the child language server as soon as
    the JSON line is printed so it never times out waiting on teardown).
  - Populates `/v1/models` and `/api/tags` strictly from your account's real live
    `agy` models when available (no fake/unowned model bloat).
  - Supports selecting model + reasoning effort via `<model>@<effort>`, `<model>:<effort>`,
    or native `agy` slugs (e.g. `gemini-4-argon-high`, `gemini-4-argon@high`, `agy-default@medium`),
    as well as request-body fields (`reasoning_effort`, `reasoning.effort`, `thinking`, `think`).
- Multi-Layer Read-Only & Safety Isolation on Every `agy` Call:
  - `--disable-slash-commands`: Disables slash commands and skill expansions.
  - `--mode plan`: Enforces Antigravity's read-only Plan Mode at the CLI level,
    preventing file writes, edits, or workspace mutations.
  - `--sandbox`: Enforces OS-level terminal sandboxing inside `agy`.
  - Isolated empty working directory (`%TEMP%/agy_proxy_isolated_cwd`): Ensures
    `agy` does not run inside your project repository directory.
- Multi-Protocol Compatibility:
  - OpenAI / LM Studio / vLLM: `/v1/models`, `/v1/chat/completions`, `/v1/completions`,
    `/api/v0/models`, `/api/v0/chat/completions`
  - Ollama Native API: `/api/tags`, `/api/version`, `/api/chat`, `/api/generate`
  - Anthropic Messages API: `/v1/messages`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("AGY_PROXY_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("agy_proxy")

# ---------------------------------------------------------------------------
# Configuration & Safety Defaults
# ---------------------------------------------------------------------------
DEFAULT_HOST = os.environ.get("AGY_PROXY_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("AGY_PROXY_PORT", "8080"))
DEFAULT_TIMEOUT = float(os.environ.get("AGY_PROXY_TIMEOUT", "180"))
DEFAULT_MODEL = os.environ.get("AGY_MODEL", "")
DEFAULT_EFFORT = os.environ.get("AGY_EFFORT", "")
DEFAULT_AGY_MODE = os.environ.get("AGY_MODE", "plan")  # "plan" enforces read-only behavior in agy
ENABLE_AGY_SANDBOX = os.environ.get("AGY_SANDBOX", "1").strip().lower() not in ("0", "false", "no")
MAX_CONCURRENT_REQUESTS = int(os.environ.get("AGY_MAX_CONCURRENCY", "4"))

VALID_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_ALIASES = {
    "off": "low",
    "none": "low",
    "minimal": "low",
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "very_high": "xhigh",
    "max": "max",
    "maximum": "max",
}
EFFORT_SUFFIX_RE = re.compile(r"^(.*?)-(low|medium|high|xhigh|max)$", re.IGNORECASE)


def resolve_agy_binary() -> str:
    """Locate the Antigravity CLI (`agy` / `agy.exe`) executable on the host."""
    env_bin = os.environ.get("AGY_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin

    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found

    local_app_data = os.environ.get("LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local"))
    candidates = [
        os.path.join(local_app_data, "agy", "bin", "agy.exe"),
        os.path.expanduser(r"~\AppData\Local\agy\bin\agy.exe"),
        os.path.expanduser("~/.local/bin/agy"),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate

    return "agy"


def get_isolated_workdir() -> str:
    """Return an empty isolated temporary directory so `agy` never inspects host workspace files."""
    isolated = os.path.join(tempfile.gettempdir(), "agy_proxy_isolated_cwd")
    os.makedirs(isolated, exist_ok=True)
    return isolated


AGY_BINARY = resolve_agy_binary()
ISOLATED_WORKDIR = get_isolated_workdir()

# Minimal fallback used ONLY if live `agy models` discovery fails (e.g. offline/logged out)
MINIMAL_FALLBACK_MODELS = [
    "agy-default",
    "agy-default@low",
    "agy-default@medium",
    "agy-default@high",
    "gpt-4o",
]

# Standard OpenAI aliases mapped to the active Antigravity session default model
SESSION_DEFAULT_MODEL_NAMES = {
    "agy-default",
    "agy",
    "default",
    "local",
    "cvengine",
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-4-turbo",
    "gpt-4",
    "gpt-3.5-turbo",
    "o1",
    "o1-mini",
    "o3",
    "o3-mini",
}

_DISCOVERED_MODELS_CACHE: Optional[List[str]] = None
_DISCOVERED_MODELS_TS: float = 0.0
MODEL_CACHE_TTL = 300.0  # 5 minutes


_WIN32_CONSOLE_INITIALIZED = False


def _ensure_win32_parent_console() -> None:
    """
    Ensure the Python host process owns a console on Windows (hidden if newly allocated).
    Why this matters:
    When `agy.exe` is spawned with `CREATE_NO_WINDOW` (0x08000000), Windows detaches `agy.exe`
    from the parent console (`GetConsoleWindow() == NULL`). When `agy.exe` then spawns its own
    child processes (such as `language_server_windows_x64.exe`) without `CREATE_NO_WINDOW`,
    Windows sees a console child process with no parent console to inherit and pops open a
    brand-new visible console window.
    By ensuring the parent Python process has a console and letting `agy.exe` inherit it with
    `SW_HIDE` (without `CREATE_NO_WINDOW`), neither `agy.exe` nor its child processes ever
    create a new CLI window.
    """
    global _WIN32_CONSOLE_INITIALIZED
    if sys.platform != "win32" or _WIN32_CONSOLE_INITIALIZED:
        return
    _WIN32_CONSOLE_INITIALIZED = True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        if not kernel32.GetConsoleWindow():
            if kernel32.AllocConsole():
                hwnd = kernel32.GetConsoleWindow()
                if hwnd:
                    user32.ShowWindow(hwnd, 0)  # SW_HIDE = 0
    except Exception:
        pass


def _win32_hidden_startupinfo() -> Any:
    """Return a Windows `STARTUPINFO` configured with `SW_HIDE` so child processes never show a window."""
    if sys.platform != "win32":
        return None
    _ensure_win32_parent_console()
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    return si


def _kill_process_tree_sync(pid: int) -> None:
    """Terminate `agy.exe` and its child language server process cleanly without flashing a window."""
    try:
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=_win32_hidden_startupinfo(),
                creationflags=creationflags,
                check=False,
                timeout=5,
            )
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _run_readonly_agy_stdout_cmd(args: List[str], timeout: float = 20.0) -> str:
    """
    Run a read-only `agy` command (such as `agy models --output-format json`) and
    return its stdout as soon as output is emitted, without waiting for the 20s
    Windows language-server teardown delay or opening a new console window.
    """
    cmd = [AGY_BINARY] + args
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ISOLATED_WORKDIR,
        startupinfo=_win32_hidden_startupinfo(),
        creationflags=0,
    )
    lines: List[str] = []
    got_complete_payload = threading.Event()

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                decoded = raw_line.decode("utf-8", errors="replace")
                lines.append(decoded)
                joined = "".join(lines).strip()
                if joined.startswith("{") or joined.startswith("["):
                    try:
                        json.loads(joined)
                        got_complete_payload.set()
                        break
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            got_complete_payload.set()

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    got_complete_payload.wait(timeout=timeout)
    _kill_process_tree_sync(proc.pid)
    return "".join(lines).strip()


def _parse_models_and_efforts_from_output(raw_output: str) -> Tuple[List[str], Dict[str, List[str]]]:
    """
    Extract exact model IDs and any per-model supported effort levels from
    `agy models --output-format json`, `agy --output-format json --print=/model`,
    or plain-text `agy models` output.
    """
    discovered_ids: List[str] = []
    model_efforts: Dict[str, List[str]] = {}

    if not raw_output:
        return discovered_ids, model_efforts

    def _visit_json(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _visit_json(item)
        elif isinstance(node, dict):
            model_id: Optional[str] = None
            for key in ("id", "model", "slug", "model_id", "name"):
                val = node.get(key)
                if isinstance(val, str) and val.strip() and " " not in val.strip() and "/" not in val.strip():
                    # Ignore generic status fields like "SUCCESS"
                    if val.strip().upper() not in ("SUCCESS", "ERROR", "OK", "LIST", "MODEL"):
                        model_id = val.strip()
                        break

            if model_id:
                if model_id not in discovered_ids:
                    discovered_ids.append(model_id)
                effs = node.get("efforts") or node.get("supported_efforts") or node.get("thinking_levels")
                if isinstance(effs, list):
                    valid_effs = [
                        str(e).strip().lower()
                        for e in effs
                        if str(e).strip().lower() in VALID_EFFORT_LEVELS
                    ]
                    if valid_effs:
                        model_efforts[model_id] = valid_effs

            for subkey in ("models", "data", "items", "groups", "available", "available_models"):
                if subkey in node:
                    _visit_json(node[subkey])
        elif isinstance(node, str):
            token = node.strip()
            if token and " " not in token and "/" not in token and token.islower():
                if token not in discovered_ids:
                    discovered_ids.append(token)

    # Try full JSON parse first, then line-by-line JSON or tab-separated / text lines
    try:
        parsed = json.loads(raw_output)
        _visit_json(parsed)
    except Exception:
        for line in raw_output.splitlines():
            s = line.strip()
            if not s or s.startswith(("ERROR:", "I11", "E11", "W11", "Available", "---", "===")):
                continue
            if s.startswith("{") or s.startswith("["):
                try:
                    _visit_json(json.loads(s))
                    continue
                except Exception:
                    pass
            # Handle tab-separated or plain text output from `agy models` / `-p /model`
            first_col = s.split()[0].strip("*•-:")
            if (
                first_col
                and re.match(r"^[a-z0-9][a-z0-9._@-]+$", first_col)
                and any(p in first_col for p in ("gemini", "claude", "gpt", "argon", "flash", "pro", "sonnet", "opus"))
            ):
                if first_col not in discovered_ids:
                    discovered_ids.append(first_col)

    return discovered_ids, model_efforts


def discover_agy_models_sync() -> List[str]:
    """
    Query `agy` in read-only mode to discover the exact models available on this
    machine's account, and build an accurate dropdown list without unowned models.
    """
    global _DISCOVERED_MODELS_CACHE, _DISCOVERED_MODELS_TS
    now = time.monotonic()
    if _DISCOVERED_MODELS_CACHE is not None and (now - _DISCOVERED_MODELS_TS) < MODEL_CACHE_TTL:
        return _DISCOVERED_MODELS_CACHE

    live_models: List[str] = []
    per_model_efforts: Dict[str, List[str]] = {}

    # Try read-only `agy models --output-format json`, then `agy --output-format json --print=/model`, then plain `agy models`
    for args in (
        ["models", "--output-format", "json"],
        ["--output-format", "json", "--mode", "plan", "--sandbox", "--print=/model"],
        ["models"],
    ):
        try:
            out = _run_readonly_agy_stdout_cmd(args, timeout=18.0)
            ids, eff_map = _parse_models_and_efforts_from_output(out)
            for mid in ids:
                if mid not in live_models:
                    live_models.append(mid)
            per_model_efforts.update(eff_map)
            if live_models:
                break
        except Exception as exc:
            logger.debug("Read-only model discovery (%s) failed: %s", args, exc)

    if not live_models:
        logger.warning(
            "Could not read live model list from agy CLI; using minimal default list (%s).",
            MINIMAL_FALLBACK_MODELS,
        )
        _DISCOVERED_MODELS_CACHE = list(MINIMAL_FALLBACK_MODELS)
        _DISCOVERED_MODELS_TS = now
        return _DISCOVERED_MODELS_CACHE

    logger.info("Discovered %d live models from agy CLI: %s", len(live_models), ", ".join(live_models))

    # Derive default effort options from suffixes seen in `live_models` (or standard low/medium/high)
    default_efforts = ["low", "medium", "high"]
    for m in live_models:
        suff_match = EFFORT_SUFFIX_RE.match(m)
        if suff_match:
            eff_lvl = suff_match.group(2).lower()
            if eff_lvl not in default_efforts:
                default_efforts.append(eff_lvl)

    catalog: List[str] = ["agy-default"]
    for eff in default_efforts:
        catalog.append(f"agy-default@{eff}")

    for m in live_models:
        if m not in catalog:
            catalog.append(m)

    # Keep `gpt-4o` at the very end so standard OpenAI clients that hardcode `gpt-4o` pass validation
    if "gpt-4o" not in catalog:
        catalog.append("gpt-4o")

    _DISCOVERED_MODELS_CACHE = catalog
    _DISCOVERED_MODELS_TS = now
    return catalog


def parse_model_and_effort(
    requested_model: Optional[str],
    payload: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    """
    Resolve `(agy_model_arg, agy_effort_arg, display_model_name)` from:
      1. Model selector string with `@effort` or `:effort` suffix (e.g. `gemini-4-argon@high`).
      2. Native `agy` effort-suffixed model slugs (e.g. `gemini-4-argon-high` -> avoids
         passing a conflicting `--effort` flag).
      3. Request body fields (`reasoning_effort`, `reasoning.effort`, `thinking`, `think`).
      4. Server-level CLI defaults (`DEFAULT_MODEL`, `DEFAULT_EFFORT`).
    """
    raw_model = (requested_model or "agy-default").strip()
    display_model = raw_model
    extracted_effort: Optional[str] = None
    base_model = raw_model

    # 1. Check for <model>@<effort> or <model>:<effort>
    for sep in ("@", ":"):
        if sep in raw_model:
            left, right = raw_model.rsplit(sep, 1)
            norm_right = right.strip().lower()
            if norm_right in EFFORT_ALIASES:
                base_model = left.strip()
                extracted_effort = EFFORT_ALIASES[norm_right]
                break

    # Support parenthetical suffix like "gemini-4-argon (high)"
    if extracted_effort is None:
        paren_match = re.match(r"^(.*?)\s*\((low|medium|high|xhigh|max|off|none)\)\s*$", raw_model, re.IGNORECASE)
        if paren_match:
            base_model = paren_match.group(1).strip()
            extracted_effort = EFFORT_ALIASES.get(paren_match.group(2).lower())

    # 2. Check request payload for explicit reasoning effort fields if not in model string
    if extracted_effort is None and isinstance(payload, dict):
        re_val = payload.get("reasoning_effort")
        if isinstance(re_val, str) and re_val.strip().lower() in EFFORT_ALIASES:
            extracted_effort = EFFORT_ALIASES[re_val.strip().lower()]

        if extracted_effort is None and isinstance(payload.get("reasoning"), dict):
            r_eff = payload["reasoning"].get("effort")
            if isinstance(r_eff, str) and r_eff.strip().lower() in EFFORT_ALIASES:
                extracted_effort = EFFORT_ALIASES[r_eff.strip().lower()]

        if extracted_effort is None and isinstance(payload.get("thinking"), dict):
            t_type = str(payload["thinking"].get("type", "")).lower()
            if t_type == "enabled":
                budget = int(payload["thinking"].get("budget_tokens") or 0)
                if budget >= 16000:
                    extracted_effort = "high"
                elif budget >= 4000:
                    extracted_effort = "medium"
                else:
                    extracted_effort = "low"
            elif t_type == "disabled":
                extracted_effort = "low"

        if extracted_effort is None and "think" in payload:
            think_val = payload.get("think")
            if isinstance(think_val, bool):
                extracted_effort = "high" if think_val else "low"
            elif isinstance(think_val, str) and think_val.strip().lower() in EFFORT_ALIASES:
                extracted_effort = EFFORT_ALIASES[think_val.strip().lower()]

    final_effort = extracted_effort or (DEFAULT_EFFORT if DEFAULT_EFFORT else None)

    # 3. Resolve model argument for `agy --model`
    lowered_base = base_model.lower()
    if not base_model or lowered_base in SESSION_DEFAULT_MODEL_NAMES:
        final_model = DEFAULT_MODEL if DEFAULT_MODEL else None
    else:
        # Check if `base_model` already ends in an effort suffix (e.g. `gemini-4-argon-high`).
        # Remember `agy` raises "--model X conflicts with --effort=Y" if a full effort slug
        # is combined with `--effort`!
        suff_match = EFFORT_SUFFIX_RE.match(base_model)
        if suff_match:
            if final_effort is not None:
                # Strip the slug's suffix so `--model <base> --effort <final_effort>` never conflicts
                final_model = suff_match.group(1)
            else:
                final_model = base_model
        else:
            final_model = base_model

    return final_model, final_effort, display_model


# ---------------------------------------------------------------------------
# OpenAI / Ollama / Anthropic Payload Parsing & Prompt Translation
# ---------------------------------------------------------------------------
def extract_text_from_content(content: Any) -> str:
    """Extract plain text from a message `content` field (str, list of blocks, or None)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type", "text")
                if item_type in ("text", "input_text", "output_text"):
                    text_val = item.get("text")
                    if isinstance(text_val, str):
                        parts.append(text_val)
                    elif isinstance(text_val, dict) and "value" in text_val:
                        parts.append(str(text_val["value"]))
                elif "content" in item and isinstance(item["content"], str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def build_prompt_from_request(payload: Dict[str, Any]) -> Tuple[str, bool, Optional[str]]:
    """
    Convert an OpenAI, Ollama, or Anthropic request payload into:
      1. A structured prompt string for `agy`.
      2. `expects_json` (bool): Whether strict JSON output is requested.
      3. `json_schema_str` (Optional[str]): Optional JSON schema string for `agy --json-schema`.
    """
    messages = payload.get("messages")
    raw_prompt = payload.get("prompt") or payload.get("input")
    top_level_system = payload.get("system")

    response_format = payload.get("response_format") or {}
    rf_type = response_format.get("type", "text") if isinstance(response_format, dict) else "text"
    ollama_format = payload.get("format")

    expects_json = rf_type in ("json_object", "json_schema") or ollama_format is not None
    json_schema_str: Optional[str] = None

    if rf_type == "json_schema" and isinstance(response_format, dict):
        js_spec = response_format.get("json_schema") or {}
        schema_obj = js_spec.get("schema") if isinstance(js_spec, dict) else None
        if schema_obj:
            json_schema_str = json.dumps(schema_obj, ensure_ascii=False)
    elif isinstance(ollama_format, dict):
        json_schema_str = json.dumps(ollama_format, ensure_ascii=False)

    tools = payload.get("tools") or []
    functions = payload.get("functions") or []

    system_blocks: List[str] = [
        "You are operating as a direct stateless LLM completion engine behind an API proxy.",
        "IMPORTANT RULES:",
        "1. Do NOT invoke any workspace, file, terminal, browser, or subagent tools. Answer directly from the provided context.",
        "2. Do NOT include conversational preamble or meta-commentary about being a CLI agent.",
    ]

    if expects_json:
        system_blocks.append(
            "3. You MUST respond with ONLY a valid, raw JSON object (no markdown ```json fences, no extra text before or after)."
        )
        if json_schema_str:
            system_blocks.append(f"4. Your JSON output MUST conform to this JSON Schema:\n{json_schema_str}")

    if tools or functions:
        tool_defs = tools if tools else [{"type": "function", "function": f} for f in functions]
        system_blocks.append(
            "If you decide to invoke one or more provided tools/functions, respond ONLY with a raw JSON object in this exact format:\n"
            '{"tool_calls": [{"name": "<function_name>", "arguments": {<arguments_object>}}]}\n'
            f"Available Tools:\n{json.dumps(tool_defs, ensure_ascii=False)}"
        )

    if top_level_system:
        sys_text = extract_text_from_content(top_level_system).strip()
        if sys_text:
            system_blocks.append(f"[System Instruction]\n{sys_text}")

    conversation_blocks: List[str] = []

    if isinstance(messages, list) and messages:
        non_system_messages: List[Tuple[str, str]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", "user")).lower()
            text = extract_text_from_content(msg.get("content"))

            if role == "assistant" and msg.get("tool_calls"):
                tc_json = json.dumps(msg["tool_calls"], ensure_ascii=False)
                text = f"{text}\n[Tool Calls: {tc_json}]".strip()
            elif role in ("tool", "function"):
                name = msg.get("name") or msg.get("tool_call_id") or "tool"
                text = f"[Tool Result ({name})]: {text}"

            if role in ("system", "developer"):
                if text.strip():
                    system_blocks.append(f"[System Instruction]\n{text.strip()}")
            else:
                non_system_messages.append((role.upper(), text.strip()))

        if len(non_system_messages) == 1 and non_system_messages[0][0] == "USER":
            conversation_blocks.append(non_system_messages[0][1])
        else:
            for role_label, text in non_system_messages:
                if text:
                    conversation_blocks.append(f"[{role_label}]\n{text}")
    elif raw_prompt is not None:
        conversation_blocks.append(extract_text_from_content(raw_prompt))

    header = "\n".join(system_blocks)
    body = "\n\n".join(conversation_blocks).strip()
    if not body:
        body = "Hello"

    full_prompt = f"<system_context>\n{header}\n</system_context>\n\n<request>\n{body}\n</request>"
    return full_prompt, expects_json, json_schema_str


def clean_model_output(text: str, expects_json: bool) -> str:
    """Normalize model output and strip markdown code fences when JSON is requested."""
    cleaned = text.strip()
    if expects_json:
        fence_match = re.match(
            r"^```(?:json)?\s*\r?\n(.*?)\r?\n```\s*$",
            cleaned,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if fence_match:
            cleaned = fence_match.group(1).strip()
        else:
            first_brace = cleaned.find("{")
            last_brace = cleaned.rfind("}")
            if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
                candidate = cleaned[first_brace : last_brace + 1]
                try:
                    json.loads(candidate)
                    cleaned = candidate
                except Exception:
                    pass
    return cleaned


def try_parse_tool_calls(text: str, has_tools: bool) -> Optional[List[Dict[str, Any]]]:
    """Convert a JSON `tool_calls` model response into OpenAI's `message.tool_calls` array."""
    if not has_tools:
        return None
    candidate = clean_model_output(text, expects_json=True)
    if not candidate.startswith("{"):
        return None
    try:
        parsed = json.loads(candidate)
    except Exception:
        return None
    if not isinstance(parsed, dict) or "tool_calls" not in parsed:
        return None
    raw_calls = parsed.get("tool_calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        return None

    openai_calls: List[Dict[str, Any]] = []
    for call in raw_calls:
        if not isinstance(call, dict):
            continue
        fn_data = call.get("function") if isinstance(call.get("function"), dict) else call
        name = fn_data.get("name")
        if not name:
            continue
        args = fn_data.get("arguments", {})
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        openai_calls.append(
            {
                "id": call.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": str(name),
                    "arguments": args,
                },
            }
        )
    return openai_calls if openai_calls else None


# ---------------------------------------------------------------------------
# Antigravity CLI (`agy`) Execution Engine
# ---------------------------------------------------------------------------
async def terminate_process_bg(proc: asyncio.subprocess.Process) -> None:
    """Background coroutine to clean up an `agy` process without delaying the HTTP response."""
    try:
        if proc.returncode is None:
            pid = proc.pid
            try:
                proc.kill()
            except Exception:
                pass
            if pid:
                await asyncio.to_thread(_kill_process_tree_sync, pid)
    except Exception:
        pass


class AgyExecutionEngine:
    """
    Executes prompts against the local Antigravity CLI (`agy`) in locked-down
    read-only mode (`--disable-slash-commands --mode plan --sandbox`) inside an
    isolated empty working directory.
    """

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async def _run_agy_json(
        self,
        prompt: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        json_schema: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Dict[str, Any]:
        cmd = [
            AGY_BINARY,
            "--output-format",
            "json",
            "--disable-slash-commands",
        ]
        if DEFAULT_AGY_MODE:
            cmd.extend(["--mode", DEFAULT_AGY_MODE])
        if ENABLE_AGY_SANDBOX:
            cmd.append("--sandbox")
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if json_schema:
            cmd.extend(["--json-schema", json_schema])

        use_stdin = len(prompt) > 16000
        if use_stdin:
            cmd.append("--print=")
        else:
            cmd.append(f"--print={prompt}")

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if use_stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=ISOLATED_WORKDIR,
            startupinfo=_win32_hidden_startupinfo(),
            creationflags=0,
            limit=16 * 1024 * 1024,
        )
        try:
            if use_stdin and proc.stdin:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()

            assert proc.stdout is not None
            while True:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                    if isinstance(event, dict) and ("response" in event or event.get("type") == "result"):
                        return event
                except Exception:
                    continue

            stderr_bytes = await proc.stderr.read() if proc.stderr else b""
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"agy exited without JSON result (code={proc.returncode}): {stderr_text[:600]}"
            )
        finally:
            asyncio.create_task(terminate_process_bg(proc))

    async def run_completion(
        self,
        prompt: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        json_schema: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Dict[str, Any]:
        async with self._semaphore:
            start_time = time.monotonic()
            logger.info(
                "Routing request to agy CLI (model=%s, effort=%s, mode=%s, sandbox=%s, chars=%d)",
                model or "session-default",
                effort or "session-default",
                DEFAULT_AGY_MODE or "default",
                ENABLE_AGY_SANDBOX,
                len(prompt),
            )
            try:
                final_event = await self._run_agy_json(
                    prompt=prompt,
                    model=model,
                    effort=effort,
                    json_schema=json_schema,
                    timeout=timeout,
                )
            except Exception as first_exc:
                err_msg = str(first_exc)
                # If `--model X` conflicted with `--effort Y`, retry with `--model X` alone
                if model is not None and effort is not None and "conflicts with --effort" in err_msg:
                    logger.warning(
                        "Model %r already encodes effort; retrying without separate --effort flag.",
                        model,
                    )
                    final_event = await self._run_agy_json(
                        prompt=prompt,
                        model=model,
                        effort=None,
                        json_schema=json_schema,
                        timeout=timeout,
                    )
                elif model is not None:
                    logger.warning(
                        "Model %r failed (%s); retrying with session-default model (effort=%s).",
                        model,
                        first_exc,
                        effort or "session-default",
                    )
                    final_event = await self._run_agy_json(
                        prompt=prompt,
                        model=None,
                        effort=effort,
                        json_schema=json_schema,
                        timeout=timeout,
                    )
                else:
                    raise

            elapsed = time.monotonic() - start_time
            logger.info(
                "Completed agy turn in %.2fs (status=%s)",
                elapsed,
                final_event.get("status", "UNKNOWN"),
            )
            return final_event


ENGINE = AgyExecutionEngine()


# ---------------------------------------------------------------------------
# Response Builders (OpenAI, Ollama, Anthropic)
# ---------------------------------------------------------------------------
def build_openai_usage(agy_usage: Optional[Dict[str, Any]], prompt_text: str, completion_text: str) -> Dict[str, int]:
    usage = agy_usage if isinstance(agy_usage, dict) else {}
    prompt_tokens = int(usage.get("input_tokens") or max(1, len(prompt_text) // 4))
    completion_tokens = int(usage.get("output_tokens") or max(1, len(completion_text) // 4))
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


def format_chat_completion_response(
    completion_id: str,
    created: int,
    model_name: str,
    content_text: str,
    usage: Dict[str, int],
    tool_calls: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    message: Dict[str, Any] = {
        "role": "assistant",
        "content": None if tool_calls else content_text,
    }
    finish_reason = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish_reason = "tool_calls"

    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "system_fingerprint": "fp_agy_local_proxy",
        "choices": [
            {
                "index": 0,
                "message": message,
                "logprobs": None,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage,
    }


async def stream_chat_completion_chunks(
    completion_id: str,
    created: int,
    model_name: str,
    content_text: str,
    usage: Dict[str, int],
    tool_calls: Optional[List[Dict[str, Any]]] = None,
) -> AsyncGenerator[bytes, None]:
    """Generate OpenAI-compliant SSE `chat.completion.chunk` frames."""
    first_chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "system_fingerprint": "fp_agy_local_proxy",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": ""},
                "logprobs": None,
                "finish_reason": None,
            }
        ],
    }
    yield f"data: {json.dumps(first_chunk, ensure_ascii=False)}\n\n".encode("utf-8")

    if tool_calls:
        tc_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "system_fingerprint": "fp_agy_local_proxy",
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": tool_calls},
                    "logprobs": None,
                    "finish_reason": None,
                }
            ],
        }
        yield f"data: {json.dumps(tc_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        finish_reason = "tool_calls"
    else:
        chunk_size = 256
        for i in range(0, max(1, len(content_text)), chunk_size):
            piece = content_text[i : i + chunk_size]
            content_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_name,
                "system_fingerprint": "fp_agy_local_proxy",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": piece},
                        "logprobs": None,
                        "finish_reason": None,
                    }
                ],
            }
            yield f"data: {json.dumps(content_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
        finish_reason = "stop"

    final_chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "system_fingerprint": "fp_agy_local_proxy",
        "choices": [
            {
                "index": 0,
                "delta": {},
                "logprobs": None,
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage,
    }
    yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode("utf-8")
    yield b"data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# Core Request Handlers (OpenAI, LM Studio, Ollama, Anthropic)
# ---------------------------------------------------------------------------
async def get_models_payload_async() -> Dict[str, Any]:
    models = await asyncio.to_thread(discover_agy_models_sync)
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "type": "llm",
                "publisher": "antigravity-local",
                "arch": "agy",
                "compatibility_type": "openai",
                "quantization": "none",
                "state": "loaded",
                "max_context_length": 200000,
                "created": now,
                "owned_by": "antigravity-local",
            }
            for model_id in models
        ],
    }


async def get_ollama_tags_payload_async() -> Dict[str, Any]:
    models = await asyncio.to_thread(discover_agy_models_sync)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "models": [
            {
                "name": model_id,
                "model": model_id,
                "modified_at": now_iso,
                "size": 0,
                "digest": "agy-local",
                "details": {
                    "format": "agy",
                    "family": "antigravity",
                    "parameter_size": "cloud",
                    "quantization_level": "none",
                },
            }
            for model_id in models
        ]
    }


def get_health_payload() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "antigravity-universal-ai-proxy",
        "agy_binary": AGY_BINARY,
        "isolated_workdir": ISOLATED_WORKDIR,
        "agy_mode": DEFAULT_AGY_MODE,
        "sandbox_enabled": ENABLE_AGY_SANDBOX,
        "default_model": DEFAULT_MODEL or "session-default",
        "default_effort": DEFAULT_EFFORT or "session-default",
        "supported_efforts": list(VALID_EFFORT_LEVELS),
        "endpoints": [
            "/v1/chat/completions",
            "/v1/completions",
            "/v1/models",
            "/api/v0/models",
            "/api/v0/chat/completions",
            "/api/tags",
            "/api/chat",
            "/api/generate",
            "/v1/messages",
            "/health",
        ],
    }


async def process_openai_completion_request(
    payload: Dict[str, Any],
    is_legacy_completion: bool = False,
) -> Tuple[int, Dict[str, Any], bool]:
    requested_model = str(payload.get("model") or "agy-default")
    agy_model, agy_effort, display_model = parse_model_and_effort(requested_model, payload)
    is_stream = bool(payload.get("stream", False))

    prompt, expects_json, json_schema_str = build_prompt_from_request(payload)
    has_tools = bool(payload.get("tools") or payload.get("functions"))

    result_event = await ENGINE.run_completion(
        prompt=prompt,
        model=agy_model,
        effort=agy_effort,
        json_schema=json_schema_str,
    )

    raw_response = str(result_event.get("response") or "")
    cleaned_response = clean_model_output(raw_response, expects_json=expects_json)
    tool_calls = try_parse_tool_calls(cleaned_response, has_tools=has_tools)
    usage = build_openai_usage(result_event.get("usage"), prompt, cleaned_response)

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if is_legacy_completion and not is_stream:
        return (
            200,
            {
                "id": f"cmpl-{uuid.uuid4().hex[:24]}",
                "object": "text_completion",
                "created": created,
                "model": display_model,
                "choices": [
                    {
                        "text": cleaned_response,
                        "index": 0,
                        "logprobs": None,
                        "finish_reason": "stop",
                    }
                ],
                "usage": usage,
            },
            False,
        )

    if is_stream:
        return (
            200,
            {
                "completion_id": completion_id,
                "created": created,
                "model_name": display_model,
                "content_text": cleaned_response,
                "usage": usage,
                "tool_calls": tool_calls,
            },
            True,
        )

    response_obj = format_chat_completion_response(
        completion_id=completion_id,
        created=created,
        model_name=display_model,
        content_text=cleaned_response,
        usage=usage,
        tool_calls=tool_calls,
    )
    return 200, response_obj, False


async def process_ollama_request(payload: Dict[str, Any], is_generate: bool = False) -> Dict[str, Any]:
    """Handle Ollama `/api/chat` and `/api/generate` requests."""
    requested_model = str(payload.get("model") or "agy-default")
    agy_model, agy_effort, display_model = parse_model_and_effort(requested_model, payload)
    prompt, expects_json, json_schema_str = build_prompt_from_request(payload)

    result_event = await ENGINE.run_completion(
        prompt=prompt,
        model=agy_model,
        effort=agy_effort,
        json_schema=json_schema_str,
    )
    raw_response = str(result_event.get("response") or "")
    cleaned_response = clean_model_output(raw_response, expects_json=expects_json)
    usage = build_openai_usage(result_event.get("usage"), prompt, cleaned_response)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    base_resp = {
        "model": display_model,
        "created_at": now_iso,
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": usage["prompt_tokens"],
        "eval_count": usage["completion_tokens"],
    }
    if is_generate:
        base_resp["response"] = cleaned_response
    else:
        base_resp["message"] = {"role": "assistant", "content": cleaned_response}
    return base_resp


async def process_anthropic_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Handle Anthropic `/v1/messages` requests."""
    requested_model = str(payload.get("model") or "agy-default")
    agy_model, agy_effort, display_model = parse_model_and_effort(requested_model, payload)
    prompt, expects_json, json_schema_str = build_prompt_from_request(payload)

    result_event = await ENGINE.run_completion(
        prompt=prompt,
        model=agy_model,
        effort=agy_effort,
        json_schema=json_schema_str,
    )
    raw_response = str(result_event.get("response") or "")
    cleaned_response = clean_model_output(raw_response, expects_json=expects_json)
    usage = build_openai_usage(result_event.get("usage"), prompt, cleaned_response)

    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": display_model,
        "content": [{"type": "text", "text": cleaned_response}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage["prompt_tokens"],
            "output_tokens": usage["completion_tokens"],
        },
    }


# ---------------------------------------------------------------------------
# FastAPI App (if installed) + Built-in Asyncio HTTP Server Fallback
# ---------------------------------------------------------------------------
try:
    from contextlib import asynccontextmanager
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse, StreamingResponse
    import uvicorn

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False


if FASTAPI_AVAILABLE:

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(discover_agy_models_sync)
        yield

    app = FastAPI(
        title="Antigravity Universal Local AI Proxy",
        description="Translates OpenAI, LM Studio, Ollama, and Anthropic API requests to the local Antigravity CLI.",
        version="2.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/")
    @app.get("/health")
    @app.get("/v1/health")
    async def health_endpoint():
        return JSONResponse(get_health_payload())

    @app.get("/v1/models")
    @app.get("/models")
    @app.get("/api/v0/models")
    async def models_endpoint():
        return JSONResponse(await get_models_payload_async())

    @app.get("/api/tags")
    async def ollama_tags_endpoint():
        return JSONResponse(await get_ollama_tags_payload_async())

    @app.get("/api/version")
    async def ollama_version_endpoint():
        return JSONResponse({"version": "0.6.0-agy-proxy"})

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    @app.post("/api/v0/chat/completions")
    async def chat_completions_endpoint(request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": f"Invalid JSON payload: {exc}",
                        "type": "invalid_request_error",
                        "param": None,
                        "code": "invalid_json",
                    }
                },
            )

        try:
            status_code, data, is_stream = await process_openai_completion_request(payload, is_legacy_completion=False)
            if is_stream:
                return StreamingResponse(
                    stream_chat_completion_chunks(**data),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
                )
            return JSONResponse(status_code=status_code, content=data)
        except Exception as exc:
            logger.exception("Error processing /v1/chat/completions request")
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "message": str(exc),
                        "type": "server_error",
                        "param": None,
                        "code": "agy_execution_error",
                    }
                },
            )

    @app.post("/v1/completions")
    @app.post("/completions")
    @app.post("/api/v0/completions")
    async def completions_endpoint(request: Request):
        try:
            payload = await request.json()
            status_code, data, is_stream = await process_openai_completion_request(payload, is_legacy_completion=True)
            if is_stream:
                return StreamingResponse(
                    stream_chat_completion_chunks(**data),
                    media_type="text/event-stream",
                )
            return JSONResponse(status_code=status_code, content=data)
        except Exception as exc:
            logger.exception("Error processing /v1/completions request")
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "message": str(exc),
                        "type": "server_error",
                        "param": None,
                        "code": "agy_execution_error",
                    }
                },
            )

    @app.post("/api/chat")
    async def ollama_chat_endpoint(request: Request):
        try:
            payload = await request.json()
            return JSONResponse(status_code=200, content=await process_ollama_request(payload, is_generate=False))
        except Exception as exc:
            logger.exception("Error processing /api/chat request")
            return JSONResponse(status_code=500, content={"error": str(exc)})

    @app.post("/api/generate")
    async def ollama_generate_endpoint(request: Request):
        try:
            payload = await request.json()
            return JSONResponse(status_code=200, content=await process_ollama_request(payload, is_generate=True))
        except Exception as exc:
            logger.exception("Error processing /api/generate request")
            return JSONResponse(status_code=500, content={"error": str(exc)})

    @app.post("/v1/messages")
    @app.post("/messages")
    async def anthropic_messages_endpoint(request: Request):
        try:
            payload = await request.json()
            return JSONResponse(status_code=200, content=await process_anthropic_request(payload))
        except Exception as exc:
            logger.exception("Error processing /v1/messages request")
            return JSONResponse(
                status_code=500,
                content={"type": "error", "error": {"type": "api_error", "message": str(exc)}},
            )


# ---------------------------------------------------------------------------
# Built-in Zero-Dependency Asyncio HTTP/1.1 Server Fallback
# ---------------------------------------------------------------------------
async def _handle_raw_http_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Zero-dependency HTTP/1.1 server handler for environments without FastAPI/Uvicorn installed."""
    try:
        request_line_bytes = await asyncio.wait_for(reader.readline(), timeout=30.0)
        if not request_line_bytes:
            return
        request_line = request_line_bytes.decode("latin-1", errors="replace").strip()
        parts = request_line.split(" ")
        if len(parts) < 2:
            return
        method, raw_path = parts[0].upper(), parts[1]
        path = raw_path.split("?", 1)[0].rstrip("/") or "/"

        headers: Dict[str, str] = {}
        while True:
            hdr_line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not hdr_line or hdr_line in (b"\r\n", b"\n"):
                break
            decoded = hdr_line.decode("latin-1", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if headers.get("expect", "").lower() == "100-continue":
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()

        body_bytes = b""
        if "chunked" in headers.get("transfer-encoding", "").lower():
            chunks: List[bytes] = []
            while True:
                size_line = await reader.readline()
                if not size_line:
                    break
                size_str = size_line.decode("latin-1").strip().split(";", 1)[0]
                chunk_len = int(size_str, 16)
                if chunk_len == 0:
                    await reader.readline()
                    break
                chunk_data = await reader.readexactly(chunk_len)
                chunks.append(chunk_data)
                await reader.readline()
            body_bytes = b"".join(chunks)
        else:
            content_length = int(headers.get("content-length", "0"))
            if content_length > 0:
                body_bytes = await reader.readexactly(content_length)

        def _send_json(status: int, status_text: str, obj: Dict[str, Any]) -> None:
            payload_bytes = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            resp_headers = (
                f"HTTP/1.1 {status} {status_text}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(payload_bytes)}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Access-Control-Allow-Headers: *\r\n"
                "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(resp_headers + payload_bytes)

        if method == "OPTIONS":
            writer.write(
                b"HTTP/1.1 204 No Content\r\n"
                b"Access-Control-Allow-Origin: *\r\n"
                b"Access-Control-Allow-Headers: *\r\n"
                b"Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            return

        if method == "GET" and path in ("/", "/health", "/v1/health"):
            _send_json(200, "OK", get_health_payload())
            await writer.drain()
            return

        if method == "GET" and path in ("/v1/models", "/models", "/api/v0/models"):
            _send_json(200, "OK", await get_models_payload_async())
            await writer.drain()
            return

        if method == "GET" and path == "/api/tags":
            _send_json(200, "OK", await get_ollama_tags_payload_async())
            await writer.drain()
            return

        if method == "GET" and path == "/api/version":
            _send_json(200, "OK", {"version": "0.6.0-agy-proxy"})
            await writer.drain()
            return

        if method == "POST":
            try:
                payload = json.loads(body_bytes.decode("utf-8", errors="replace")) if body_bytes else {}
            except Exception as exc:
                _send_json(
                    400,
                    "Bad Request",
                    {
                        "error": {
                            "message": f"Invalid JSON payload: {exc}",
                            "type": "invalid_request_error",
                            "param": None,
                            "code": "invalid_json",
                        }
                    },
                )
                await writer.drain()
                return

            try:
                if path in (
                    "/v1/chat/completions",
                    "/chat/completions",
                    "/api/v0/chat/completions",
                    "/v1/completions",
                    "/completions",
                    "/api/v0/completions",
                ):
                    is_legacy = path.endswith("/completions") and not path.endswith("/chat/completions")
                    status_code, data, is_stream = await process_openai_completion_request(
                        payload, is_legacy_completion=is_legacy
                    )
                    if is_stream:
                        sse_headers = (
                            "HTTP/1.1 200 OK\r\n"
                            "Content-Type: text/event-stream; charset=utf-8\r\n"
                            "Cache-Control: no-cache\r\n"
                            "Access-Control-Allow-Origin: *\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("latin-1")
                        writer.write(sse_headers)
                        await writer.drain()
                        async for frame in stream_chat_completion_chunks(**data):
                            writer.write(frame)
                            await writer.drain()
                    else:
                        _send_json(status_code, "OK", data)
                        await writer.drain()
                    return

                if path in ("/api/chat", "/api/generate"):
                    resp_obj = await process_ollama_request(payload, is_generate=(path == "/api/generate"))
                    _send_json(200, "OK", resp_obj)
                    await writer.drain()
                    return

                if path in ("/v1/messages", "/messages"):
                    resp_obj = await process_anthropic_request(payload)
                    _send_json(200, "OK", resp_obj)
                    await writer.drain()
                    return

            except Exception as exc:
                logger.exception("Error processing %s request", path)
                _send_json(
                    500,
                    "Internal Server Error",
                    {
                        "error": {
                            "message": str(exc),
                            "type": "server_error",
                            "param": None,
                            "code": "agy_execution_error",
                        }
                    },
                )
                await writer.drain()
                return

        _send_json(
            404,
            "Not Found",
            {
                "error": {
                    "message": f"Unknown endpoint: {method} {path}",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "unknown_url",
                }
            },
        )
        await writer.drain()
    except Exception as exc:
        logger.debug("Client connection error: %s", exc)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def run_builtin_async_server(host: str, port: int) -> None:
    models = await asyncio.to_thread(discover_agy_models_sync)
    logger.info("Advertised %d model/effort selectors in /v1/models and /api/tags", len(models))
    server = await asyncio.start_server(_handle_raw_http_client, host=host, port=port)
    addrs = ", ".join(str(sock.getsockname()) for sock in (server.sockets or []))
    logger.info("Antigravity Universal AI Proxy listening on %s (built-in asyncio server)", addrs)
    async with server:
        await server.serve_forever()


def get_host_network_ips() -> List[str]:
    ips: List[str] = ["127.0.0.1", "host.docker.internal"]
    try:
        _, _, addr_list = socket.gethostbyname_ex(socket.gethostname())
        for ip in addr_list:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


def main() -> None:
    global DEFAULT_MODEL, DEFAULT_EFFORT, DEFAULT_AGY_MODE, ENABLE_AGY_SANDBOX
    parser = argparse.ArgumentParser(description="Antigravity Universal Local AI Translation Proxy")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Optional fallback Antigravity model override")
    parser.add_argument(
        "--effort",
        default=DEFAULT_EFFORT,
        help="Optional fallback reasoning effort (low|medium|high|xhigh|max)",
    )
    parser.add_argument(
        "--agy-mode",
        default=DEFAULT_AGY_MODE,
        choices=["plan", "accept-edits", "auto", ""],
        help="Antigravity CLI execution mode; 'plan' (default) enforces read-only behavior.",
    )
    parser.add_argument(
        "--no-sandbox",
        action="store_true",
        help="Disable the --sandbox flag when invoking agy",
    )
    args = parser.parse_args()

    if args.model:
        DEFAULT_MODEL = args.model
    if args.effort:
        DEFAULT_EFFORT = args.effort
    DEFAULT_AGY_MODE = args.agy_mode
    if args.no_sandbox:
        ENABLE_AGY_SANDBOX = False

    reachable_ips = get_host_network_ips()
    logger.info("Using Antigravity CLI binary: %s", AGY_BINARY)
    logger.info(
        "Safety isolation active: --disable-slash-commands, --mode=%s, --sandbox=%s, cwd=%s",
        DEFAULT_AGY_MODE or "default",
        ENABLE_AGY_SANDBOX,
        ISOLATED_WORKDIR,
    )
    logger.info("Binding Universal AI Proxy to http://%s:%d", args.host, args.port)
    logger.info(
        "Accessible from Docker/WSL at: %s",
        ", ".join(f"http://{ip}:{args.port}/v1" for ip in reachable_ips),
    )

    if FASTAPI_AVAILABLE:
        logger.info("Starting server with FastAPI + Uvicorn")
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    else:
        logger.info("FastAPI/Uvicorn not installed in current environment; using built-in asyncio HTTP/1.1 engine.")
        try:
            asyncio.run(run_builtin_async_server(args.host, args.port))
        except KeyboardInterrupt:
            logger.info("Proxy stopped.")


if __name__ == "__main__":
    main()
