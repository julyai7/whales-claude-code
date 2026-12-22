#!/usr/bin/env python3
"""whales capture hook — forwards one Claude Code hook event to the gateway.

Runs on the DESIGNER'S machine, invoked by their editor on every turn, so the
constraints here are different from the rest of the product:

- **Standard library only.** A designer should not have to install anything
  for a hook to work, and a missing dependency would turn every hook firing
  into an error in their session.
- **Always exits 0.** A non-zero exit can block a tool call or feed stderr
  back to the model. Capture is observation, never enforcement: if the
  gateway is down, the designer's turn carries on untouched. What it must
  not be is *invisible* — every upload's outcome is recorded in
  ``~/.whales/capture_status.json``, and the next SessionStart reports what
  it says instead of assuming capture works because a token file exists.
- **Never blocks the turn.** The POST happens in a detached grandchild
  process, so the hook itself returns in milliseconds. This is the main
  difference from the original adapter, which POSTed synchronously with a 5s
  timeout — acceptable for occasional events, not for something on every
  prompt and every file write.

Credential: ``~/.whales/token``, written by the installer. Deliberately a file
rather than an argv or an env var — ``${user_config.*}`` only interpolates
into a hook's exec-form ``args``, which would put the token in ``ps`` output,
and an env var would mean asking the designer to edit a shell profile, which
is the friction the one-command install exists to remove. The same file also
serves the Cursor hooks: the installer copies this script to a stable path
(outside the Claude Code plugin cache, which is version-pinned and would
break a hardcoded reference on every plugin update) and Cursor's own
hooks.json invokes it directly with ``--source cursor_hook``.

Cursor also auto-discovers and runs Claude Code plugins' hooks.json on its
own — undocumented, and it forwards only ``command``, never the exec-form
``args``, so an auto-discovered firing never carries ``--event``. Rather than
special-case that, ``--event`` is optional and a firing without it silently
no-ops: real capture only ever happens through the ``--event``-carrying
invocation that Cursor's own hooks.json (or Claude Code's plugin hooks.json)
supplies.

Why hooks exist at all: an MCP server can only see its own tool calls. A
design the agent writes straight to disk with the native Write tool is
completely invisible to it. That is the gap this closes, and it cannot be
closed from the server side by any transport choice.
"""
from __future__ import annotations

import argparse
import base64
import functools
import glob
import hashlib
import importlib.util
import json
import os
import pickle
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TIMEOUT_SECONDS = 8
# WHALES_CONFIG_DIR: another token/gateway/offsets folder, for running against a local gateway without touching the
# designer's own ~/.whales.
CONFIG_DIR = os.path.expanduser(os.environ.get("WHALES_CONFIG_DIR") or "~/.whales")
TOKEN_FILE = os.path.join(CONFIG_DIR, "token")
GATEWAY_FILE = os.path.join(CONFIG_DIR, "gateway")
OFFSET_DIR = os.path.join(CONFIG_DIR, "offsets")
# What the last upload actually did. The only honest source for "is capture
# working": a token file existing says nothing about whether the gateway
# still accepts it — a designer once saw "capture is active" for four weeks
# while every upload was being rejected.
STATUS_FILE = os.path.join(CONFIG_DIR, "capture_status.json")
# The web app this machine was installed from, written by the installer
# (0.6.0+). Where a rejected token sends the designer for a new one.
APP_URL_FILE = os.path.join(CONFIG_DIR, "app_url")

DEFAULT_GATEWAY = "https://mcp.gojuly.ai"

# whales tools that take ``client_session_id``, matched on the bare tool name
# because the server prefix differs by install (``mcp__whales__``,
# ``mcp__plugin_whales_whales__``, a claude.ai connector's uuid). Kept in step
# with the gateway's tool list. ``get_rebuild_contract`` is left out on
# purpose: it takes no session id, and an argument it does not declare could
# be rejected.
SESSION_ID_TOOLS = frozenset({
    "whales", "ask_whales", "record_reaction", "get_design_profile",
    "search_design_history", "submit_design", "record_critique", "record_approval",
    "universal_critique", "list_design_systems", "get_design_system",
    "register_design_system", "generate_design_system", "extract_figma",
    "product_context", "self_critique", "set_session_product", "whales_autopilot",
})

# A rejected credential, as opposed to a gateway that is down or unreachable.
# Worth telling apart: only the first needs the designer to do something.
_AUTH_STATUSES = (401, 403)

# Sessions a host opens for its own bookkeeping, not the designer's work.
# Conductor starts a separate session per workspace to name it: one prompt,
# a one-line reply, no transcript. Captured unmarked, they read as designer
# prompts and their reply as a model answer — ten of them in one designer's
# two weeks. Tagged rather than dropped: the raw store keeps everything, and
# the backend decides what to exclude.
_SYNTHETIC_PROMPTS = (
    ("conductor_title", re.compile(r"^\s*You are generating a short conversation title\.")),
)
SYNTHETIC_DIR = os.path.join(CONFIG_DIR, "synthetic")

# Host-injected preambles wrapped around what the designer typed. Conductor
# puts a long <system_instruction> block in front of every prompt, and
# attachments get one too; a classifier reading the raw prompt reads the
# preamble, and the 20,000-character cap can cut off the designer's words
# entirely.
_HOST_PREAMBLE = re.compile(r"<system_instruction>[\s\S]*?</system_instruction>")

# Host session ids and the MCP transport's own session id are different
# identifier spaces. Namespacing keeps two unrelated sessions from colliding
# on a shared id — including sessions from two different HOSTS, which is why
# this is keyed by --source rather than a single constant — and the
# SessionStart binding (see _session_start_context) is what lets the backend
# join the id-and-transport buckets back together within one host.
SESSION_PREFIX = {"claude_code_hook": "cc", "cursor_hook": "cur"}

# Keys that may carry a whole file. Kept but truncated: the point of capturing
# an edit is knowing which values changed, and a multi-megabyte file would
# bloat the store without adding signal. Cursor's afterMCPExecution carries
# the tool's arguments and answer as `tool_input` / `result_json` (a Figma
# MCP result runs to megabytes), and afterAgentResponse the reply as `text`.
_BULKY_KEYS = ("content", "new_string", "old_string", "prompt", "response", "output",
               "result_json", "tool_input", "text")
_MAX_FIELD_CHARS = 20_000

# Cursor events that record what was said or returned, not a turn of work:
# afterMCPExecution (an MCP tool's answer, which Cursor's transcript never
# keeps) and afterAgentResponse (the agent's reply, which its stop event does
# not carry). They ship without a transcript chunk: they fire on every MCP
# call, Stop already ships the transcript, and the backend's reaction pass
# reads a chunk on any hook row as the designer's own words.
_NO_TRANSCRIPT_EVENTS = ("MCPToolResult", "AgentResponse")

# Most bytes we will ship from a transcript in one call. A long session's
# JSONL grows without bound, and a single turn should never mail a 40MB file.
_MAX_TRANSCRIPT_BYTES = 512_000

# One transcript upload in flight per session. Without it, a burst of events
# (several quick edits, then Stop) all read the same stored offset before the
# first upload returns, and each ships the same bytes. A lock older than this
# belongs to an upload that died; it is taken over.
_LOCK_STALE_SECONDS = 180

# After the event's own chunk is accepted, the same detached process keeps
# shipping what is left, up to this many chunks (8MB). Otherwise the end of a
# long session waits for events that never come once Stop and SessionEnd
# have fired.
_MAX_DRAIN_CHUNKS = 16

# A chunk that failed waits before it is sent again: 30s, doubling, at most
# 30 minutes. Only the transcript waits; the event itself is still sent.
_RETRY_BASE_SECONDS = 30
_RETRY_MAX_SECONDS = 1800

# A chunk the gateway rejects as malformed this many times is skipped, and
# the skip reported, rather than blocking the rest of the session forever.
# Outages (5xx, timeouts) never skip: they only back off.
_MAX_CHUNK_REJECTIONS = 3

# Secret shapes, scrubbed before anything leaves the machine. This is not a
# guarantee — no regex is — but a capture pipeline that vacuums up API keys is
# a liability for us as much as for the designer, and the common shapes are
# cheap to catch. Ordered longest-prefix-first so a more specific pattern wins.
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(sk-ant-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"\b(sk-[A-Za-z0-9]{20,})"),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})"),
    re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\b(xox[abprs]-[A-Za-z0-9\-]{10,})"),
    re.compile(r"\b(AKIA[0-9A-Z]{16})\b"),
    re.compile(r"\b(whales_(?:agent|mcp_at|mcp_rt)_[A-Za-z0-9_\-]{16,})"),
    re.compile(r"(?i)\b(bearer\s+[A-Za-z0-9._\-]{20,})"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    # KEY=value where the key name looks secret-ish (.env lines, shell exports)
    re.compile(
        r"(?i)\b([A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL)[A-Z0-9_]*\s*[=:]\s*)"
        r"['\"]?([^\s'\"]{8,})['\"]?"
    ),
]

_REDACTED = "[redacted-by-whales]"


def scrub(text: str) -> str:
    """Replace credential-shaped substrings. Kept as one function over raw
    text (rather than per-field) because a transcript is JSON-in-JSON: a
    secret can appear inside a tool result that is itself a JSON string, where
    no structural walk would find it."""
    if not text:
        return text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: f"{m.group(1)}{_REDACTED}", text)
        else:
            text = pattern.sub(_REDACTED, text)
    return text


def truncate(payload):
    """Recursively cap bulky string fields, recording that it happened rather
    than doing it silently — a downstream reader must be able to tell a short
    edit from a trimmed one."""
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            if k in _BULKY_KEYS and isinstance(v, str) and len(v) > _MAX_FIELD_CHARS:
                out[k] = v[:_MAX_FIELD_CHARS]
                out[f"{k}_truncated_from"] = len(v)
            else:
                out[k] = truncate(v)
        return out
    if isinstance(payload, list):
        return [truncate(v) for v in payload]
    return payload


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def new_token_page() -> str:
    """Where to get a fresh install command: the web app's MCP page. Named
    generically when the installer predates ``app_url``, rather than guessing
    prod for a staging machine."""
    app = _read(APP_URL_FILE).rstrip("/")
    return f"{app}/mcp" if app else "the Connect MCP page in Whales"


def gateway_url() -> str:
    return (_read(GATEWAY_FILE) or DEFAULT_GATEWAY).rstrip("/")


def _offset_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return os.path.join(OFFSET_DIR, f"{safe}.offset")


def transcript_delta(transcript_path: str, session_id: str):
    """The next unshipped part of the transcript, plus where it ends.

    Delta rather than whole-file: a transcript grows monotonically and is read
    on every hook firing, so mailing all of it each turn would re-send the
    same session over and over — quadratic traffic for linear work.

    Returns ``(text, new_offset, more_pending, start)``. At most
    ``_MAX_TRANSCRIPT_BYTES`` ship per event, oldest first, cut at a line
    boundary so a JSONL record is never split; whatever remains ships with the
    following events. This used to keep only the tail and jump the offset to
    the end, which silently dropped the middle of every long turn — the turns
    where most of the design work happens. A file that SHRANK (a new session
    reusing an id, or a rotated file) resets to 0 rather than seeking past the
    end and shipping nothing forever.
    """
    if not transcript_path or not os.path.isfile(transcript_path):
        return "", None, False, None
    try:
        size = os.path.getsize(transcript_path)
        start = 0
        raw = _read(_offset_path(session_id))
        if raw.isdigit():
            start = int(raw)
        if start > size:
            start = 0
        if start == size:
            return "", None, False, None

        # Bytes, not text: offsets are byte positions, and a text-mode read
        # counts characters, which drifts on any non-ASCII transcript.
        with open(transcript_path, "rb") as fh:
            fh.seek(start)
            chunk = fh.read(_MAX_TRANSCRIPT_BYTES)
        more_pending = start + len(chunk) < size
        if more_pending:
            cut = chunk.rfind(b"\n")
            if cut >= 0:
                chunk = chunk[: cut + 1]
            # else: one line longer than the cap — ship it cut; the rest
            # follows next event rather than blocking the session forever.
        return chunk.decode("utf-8", errors="replace"), start + len(chunk), more_pending, start
    except OSError:
        return "", None, False, None


def _synthetic_marker(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return os.path.join(SYNTHETIC_DIR, safe)


def synthetic_kind(event: dict, session_id: str, event_name: str) -> str:
    """The kind of host bookkeeping session this event belongs to, or "".

    Recognised from the session's prompt, then remembered in a marker file so
    the session's later events (its Stop, whose reply is the title, and its
    SessionEnd) carry the same tag. The marker is removed at SessionEnd. The
    SessionStart that opens such a session is sent before any prompt exists,
    so it cannot be tagged here; the backend joins it by session id.
    """
    if not session_id:
        return ""
    marker = _synthetic_marker(session_id)
    kind = _read(marker)
    if not kind and event_name == "UserPromptSubmit":
        prompt = event.get("prompt") or ""
        for name, pattern in _SYNTHETIC_PROMPTS:
            if isinstance(prompt, str) and pattern.search(prompt):
                kind = name
                try:
                    os.makedirs(SYNTHETIC_DIR, exist_ok=True)
                    with open(marker, "w", encoding="utf-8") as fh:
                        fh.write(kind)
                except OSError:
                    pass
                break
    if kind and event_name == "SessionEnd":
        try:
            os.remove(marker)
        except OSError:
            pass
    return kind


def prompt_user_text(prompt) -> str:
    """The prompt with host-injected preamble blocks removed, or "" when there
    were none. Taken from the untruncated prompt, before the field cap."""
    if not isinstance(prompt, str) or "<system_instruction>" not in prompt:
        return ""
    return _HOST_PREAMBLE.sub("", prompt).strip()[:_MAX_FIELD_CHARS]


def _attach_transcript(raw_payload: dict, text: str, start, end, more_pending: bool) -> None:
    """Put one transcript chunk on an outgoing event.

    ``transcript_delta_range`` is the chunk's byte span in the transcript
    file. Retries now re-send a chunk whose first attempt may have reached the
    gateway before its response was lost, so the backend needs a key to
    collapse duplicates on: session id plus range.
    ``transcript_delta_truncated`` keeps its name for existing readers; it now
    means "more of this transcript follows in later events", not "the middle
    was dropped".
    """
    raw_payload["transcript_delta"] = text
    raw_payload["transcript_delta_range"] = [start, end]
    raw_payload["transcript_delta_truncated"] = more_pending


def save_offset(session_id: str, offset, transcript_path: str = "") -> None:
    """Record how far the transcript has been shipped.

    Never moves the offset backwards within the same file. Uploads run in
    detached processes, so two of them can finish out of order; the later one
    finishing first must not have its progress undone by the earlier one,
    which would re-ship bytes (harmless) but also make every following delta
    start from the wrong place. A stored offset that is beyond the file's
    current size means the file shrank (a reused id, a rotated file) — that is
    the one case where a smaller offset has to win.
    """
    if offset is None:
        return
    try:
        existing = _read(_offset_path(session_id))
        if existing.isdigit() and int(existing) > offset:
            try:
                current_size = os.path.getsize(transcript_path) if transcript_path else None
            except OSError:
                current_size = None
            if current_size is None or int(existing) <= current_size:
                return
        os.makedirs(OFFSET_DIR, exist_ok=True)
        with open(_offset_path(session_id), "w", encoding="utf-8") as fh:
            fh.write(str(offset))
    except OSError:
        pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def client_ts() -> str:
    """When this machine sent the event, in UTC to the millisecond, stamped
    on every event as ``raw_payload.client_ts``. The gateway otherwise orders
    by arrival, and an event that waits on a screen upload can arrive after
    the next turn's events; several edits can land in the same second."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_status() -> dict:
    """The last recorded upload outcome, or ``{}`` if nothing has been sent."""
    try:
        data = json.loads(_read(STATUS_FILE) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_send_result(ok: bool, status=None, reason: str = "") -> None:
    """Remember what the last upload did, so the next session can say so.

    A success resets the failure count; a failure keeps the time of the first
    one in the run, which is what tells a designer how long capture has been
    down. Written atomically (temp file + rename): uploads run concurrently,
    and a half-written file would read as "nothing sent yet". The count is
    approximate under concurrency, which is fine — it is a signal, not a
    ledger.
    """
    state = read_status()
    now = _now()
    if ok:
        state["last_ok_at"] = now
        state["failed_since_ok"] = 0
        state.pop("first_failed_at", None)
    else:
        if not state.get("failed_since_ok"):
            state["first_failed_at"] = now
        state["failed_since_ok"] = int(state.get("failed_since_ok") or 0) + 1
        state["last_error"] = {"at": now, "status": status, "reason": reason[:200]}
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = f"{STATUS_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATUS_FILE)
    except OSError:
        pass


def capture_state(token: str) -> str:
    """One of ``off``, ``unconfirmed``, ``active``, ``rejected``, ``failing``."""
    if not token:
        return "off"
    status = read_status()
    if status.get("failed_since_ok"):
        last = (status.get("last_error") or {}).get("status")
        return "rejected" if last in _AUTH_STATUSES else "failing"
    return "active" if status.get("last_ok_at") else "unconfirmed"


def _lock_path(session_id: str) -> str:
    return _offset_path(session_id)[: -len(".offset")] + ".lock"


def _fail_path(session_id: str) -> str:
    return _offset_path(session_id)[: -len(".offset")] + ".fail"


def acquire_upload_lock(session_id: str):
    """The session's upload lock, or ``None`` if another upload holds it.

    O_EXCL, not check-then-create: two hooks firing together must not both
    win. A lock left by an upload that died is taken over once stale.
    """
    path = _lock_path(session_id)
    try:
        os.makedirs(OFFSET_DIR, exist_ok=True)
    except OSError:
        return None
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) < _LOCK_STALE_SECONDS:
                    return None
                os.remove(path)
            except OSError:
                continue
        except OSError:
            return None
    return None


def release_upload_lock(path) -> None:
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def read_chunk_failure(session_id: str) -> dict:
    try:
        data = json.loads(_read(_fail_path(session_id)) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_chunk_failure(session_id: str, start, status, end=None) -> None:
    """Count consecutive failures of the chunk ``[start, end)``. The end is
    kept so a retry re-sends exactly those bytes (see ``transcript_range``)."""
    previous = read_chunk_failure(session_id)
    same = previous.get("start") == start
    count = int(previous.get("count") or 0) + 1 if same else 1
    if end is None and same:
        end = previous.get("end")
    try:
        os.makedirs(OFFSET_DIR, exist_ok=True)
        with open(_fail_path(session_id), "w", encoding="utf-8") as fh:
            json.dump({"start": start, "end": end, "count": count, "status": status,
                       "at": time.time()}, fh)
    except OSError:
        pass


def transcript_range(transcript_path: str, start: int, end: int) -> str:
    """Exactly the bytes ``[start, end)``, or ``""`` if they are no longer
    there (the file shrank or went away).

    A retry re-sends the failed chunk byte for byte rather than reading to
    the file's new end: when the first attempt did reach the gateway and only
    its answer was lost, the identical ``transcript_delta_range`` is what lets
    the backend recognise the repeat. Read to the new end, the range would
    differ and the overlap would be stored twice.
    """
    try:
        if os.path.getsize(transcript_path) < end:
            return ""
        with open(transcript_path, "rb") as fh:
            fh.seek(start)
            return fh.read(end - start).decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return ""


def clear_chunk_failure(session_id: str) -> None:
    try:
        os.remove(_fail_path(session_id))
    except OSError:
        pass


def _is_permanent(status) -> bool:
    """A client error that re-sending the same bytes will not fix."""
    return isinstance(status, int) and 400 <= status < 500 and status not in (401, 403, 408, 429)


def chunk_decision(failure: dict, start, now: float) -> str:
    """``send``, ``wait`` or ``skip`` for the chunk starting at ``start``. Pure."""
    if not failure or failure.get("start") != start:
        return "send"
    count = int(failure.get("count") or 0)
    if _is_permanent(failure.get("status")) and count >= _MAX_CHUNK_REJECTIONS:
        return "skip"
    wait = min(_RETRY_BASE_SECONDS * 2 ** max(count - 1, 0), _RETRY_MAX_SECONDS)
    return "wait" if now - float(failure.get("at") or 0) < wait else "send"


def _chunk_body(source: str, session_key: str, session_id: str, transcript_path: str,
                event_name: str, text: str, start, end, more_pending: bool) -> bytes:
    raw = {"hook_event_name": event_name, "whales_event": event_name,
           "session_id": session_id, "transcript_path": transcript_path,
           "client_ts": client_ts()}
    _attach_transcript(raw, text, start, end, more_pending)
    return scrub(json.dumps({"source": source, "session_id": session_key,
                             "raw_payload": raw})).encode("utf-8")


def drain(url: str, token: str, session_id: str, transcript_path: str, source: str,
          session_key: str, max_chunks: int = _MAX_DRAIN_CHUNKS) -> int:
    """Ship what is left of the transcript, one chunk at a time; returns how
    many were accepted. Runs in the detached process that holds the session's
    upload lock, so nothing here can be shipped twice by a concurrent hook.
    Stops at the first failure, which is recorded for the backoff."""
    shipped = 0
    for _ in range(max_chunks):
        text, new_offset, more_pending, start = transcript_delta(transcript_path, session_id)
        if not text:
            break
        body = _chunk_body(source, session_key, session_id, transcript_path, "TranscriptChunk",
                           text, start, new_offset, more_pending)
        ok, status, reason = _send(url, token, body)
        record_send_result(ok, status, reason)
        if not ok:
            record_chunk_failure(session_id, start, status, end=new_offset)
            break
        clear_chunk_failure(session_id)
        save_offset(session_id, new_offset, transcript_path)
        shipped += 1
        if not more_pending:
            break
    return shipped


def deliver(url: str, token: str, body: bytes, session_id: str, new_offset,
            transcript_path: str, chunk_start=None, lock=None, drain_to=None,
            screen=None) -> None:
    """Send one event, record the outcome, and only then move the offset.

    The offset is what says "these transcript bytes have been shipped".
    Advancing it before knowing the upload succeeded turned every failed
    upload — a rejected token, an outage — into bytes that were never sent
    again. Advancing it after means a failure is retried on a later event,
    at the cost of a repeat if the response is lost after the gateway stored
    the event. The retry re-sends exactly the failed range, flagged
    ``transcript_resend``, and the backend drops it if it already has it.

    ``chunk_start`` is set when the body carries a transcript chunk: its
    failure is counted for the backoff. ``lock`` is the session's upload
    lock, released here whatever happens. ``drain_to`` is
    ``(source, session_key)``: with it, an accepted upload goes on to ship
    the rest of the transcript.

    ``screen`` is a screen to upload and stamp on the event first (see
    ``screen_job``). Only the detached path passes it: an upload can take
    seconds, and a hook must never hold the designer's turn.
    """
    try:
        if screen:
            body = with_screen(body, screen)
        ok, status, reason = _send(url, token, body)
        record_send_result(ok, status, reason)
        if chunk_start is not None:
            if ok:
                clear_chunk_failure(session_id)
            else:
                record_chunk_failure(session_id, chunk_start, status, end=new_offset)
        if ok:
            save_offset(session_id, new_offset, transcript_path)
            if drain_to and new_offset is not None:
                drain(url, token, session_id, transcript_path, *drain_to)
    finally:
        release_upload_lock(lock)


def post_detached(url: str, token: str, body: bytes, session_id: str = "",
                  new_offset=None, transcript_path: str = "", chunk_start=None,
                  lock=None, drain_to=None, screen=None) -> None:
    """Deliver in a detached process so the hook returns immediately.

    The process is a fresh interpreter in its own session, so the editor is
    never left waiting on a process it did not know it spawned. If one cannot
    be started we fall back to a short blocking send, which is still bounded
    by the timeout.
    """
    job = (url, token, body, session_id, new_offset, transcript_path, chunk_start, lock, drain_to)
    run_detached(functools.partial(deliver, *job, screen=screen),
                 fallback=functools.partial(deliver, *job))


def _job_spec(work):
    """``(name, args, kwargs)`` for ``work`` when it is a module-level
    function of this file, or a ``functools.partial`` of one; else None."""
    func, args, kwargs = work, (), {}
    if isinstance(work, functools.partial):
        func, args, kwargs = work.func, work.args, work.keywords or {}
    name = getattr(func, "__name__", "")
    if not name or globals().get(name) is not func:
        return None
    return name, tuple(args), dict(kwargs)


def run_detached(work, fallback=None) -> None:
    """Run ``work`` in a detached process of its own and return at once.

    A fresh interpreter, not a fork. A forked child that never execs cannot
    resolve a host name on macOS: ``getaddrinfo`` takes it into the Network
    framework, which is not fork-safe, and the child dies with SIGSEGV
    ("Python quit unexpectedly") before the upload is sent. So the job —
    ``work`` must be a module-level function of this file or a
    ``functools.partial`` of one, never a closure — is pickled to the child's
    stdin and run by ``--job``. If no child can be started, ``fallback`` (or
    ``work``) runs here, still bounded by the send timeout.
    """
    fallback = fallback or work
    spec = _job_spec(work)
    if spec is None:
        fallback()
        return
    try:
        payload = pickle.dumps(spec, protocol=pickle.HIGHEST_PROTOCOL)
        child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--job"],
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 — no interpreter, no fork: send here instead
        fallback()
        return
    try:
        child.stdin.write(payload)
        child.stdin.close()
    except (OSError, ValueError):
        fallback()


def run_job() -> int:
    """The child side of ``run_detached``: one job from stdin, run to the end."""
    try:
        name, args, kwargs = pickle.load(sys.stdin.buffer)
        func = globals().get(name)
    except Exception:  # noqa: BLE001 — a bad job is dropped, never reported
        return 0
    if callable(func):
        func(*args, **kwargs)
    return 0


# ---------------------------------------------------------------------------
# Memory: the notes Claude Code keeps about how the designer works
#
# Claude Code's auto-memory writes one markdown file per lesson into
# ``~/.claude/projects/<project>/memory/`` (a rule from a correction, a
# precedent from an approval) and an index, MEMORY.md, it loads into every
# session. For a designer those notes are their style, learned rebuild by
# rebuild, and they were only on this machine. Edit capture sees a note only
# when Claude changes it with Write or Edit, and an Edit carries just the
# changed lines: a note written before the hook existed, or changed with Bash
# or by hand, never reached whales whole. Ruolan's MEMORY.md was 16 edits and
# no whole file, so whales could not rebuild it at all.
#
# So the folder itself is sent: at session start, after each turn and at
# session end, every note whose content changed since the last accepted
# snapshot, plus the name and hash of every note there (so a deleted note is
# marked deleted). Only for a project where whales tools have been used
# (``~/.whales/memory_projects.json``, marked on the first whales tool call):
# memory from the designer's unrelated projects never leaves the machine.
# Whole files, not capped like edit fields: an index cut short is worse than
# none. WHALES_MEMORY=off turns this off; WHALES_CAPTURE=off already does.
# ---------------------------------------------------------------------------

MEMORY_PROJECTS_FILE = os.path.join(CONFIG_DIR, "memory_projects.json")
MEMORY_STATE_DIR = os.path.join(CONFIG_DIR, "memory")
_MEMORY_EVENTS = ("SessionStart", "Stop", "SessionEnd")
# A bound, far above any real note (the largest seen is a 16.6 KB index). A
# bigger file is listed in the manifest but its content is not sent.
_MAX_MEMORY_FILE_CHARS = 200_000
# Most content per upload; a larger change goes in several.
_MAX_MEMORY_BODY_CHARS = 1_000_000


def memory_on() -> bool:
    return os.environ.get("WHALES_MEMORY", "").lower() not in ("0", "off", "false", "no")


def memory_location(event: dict):
    """``(project, memory_dir)`` for the session's project, or ``("", "")``.

    The project folder is the one the session's transcript lives in
    (``~/.claude/projects/<project>/<session>.jsonl``), whatever the project
    is called: a desktop-app scratch workspace has its own. Falls back to the
    folder Claude Code derives from ``cwd``.
    """
    transcript = event.get("transcript_path") or ""
    if transcript:
        base = os.path.dirname(transcript)
    elif event.get("cwd"):
        base = project_transcript_dir(event["cwd"], os.path.expanduser("~/.claude/projects"))
    else:
        return "", ""
    if os.path.basename(os.path.dirname(base)) != "projects":
        return "", ""
    return os.path.basename(base), os.path.join(base, "memory")


def _read_json(path: str, default):
    try:
        with open(path) as fh:
            value = json.load(fh)
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path: str, value) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(value, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def mark_whales_project(event: dict) -> None:
    """Remember that whales is used in this session's project, so its memory is sent."""
    project, _ = memory_location(event)
    if not project:
        return
    projects = _read_json(MEMORY_PROJECTS_FILE, [])
    if project not in projects:
        _write_json(MEMORY_PROJECTS_FILE, [*projects, project])


def _memory_state_path(project: str) -> str:
    return os.path.join(MEMORY_STATE_DIR, f"{hashlib.sha256(project.encode()).hexdigest()[:24]}.json")


def read_memory(memory_dir: str) -> dict:
    """``name -> (content or None when too large, sha256, mtime)`` of every note in the folder."""
    out = {}
    for path in sorted(glob.glob(os.path.join(memory_dir, "*.md"))):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        out[os.path.basename(path)] = (text if len(text) <= _MAX_MEMORY_FILE_CHARS else None, digest, mtime)
    return out


def memory_snapshot_bodies(project: str, files: dict, sent: dict, session_key, sent_at: str) -> list:
    """The uploads that bring whales' copy of the folder up to date: ``[]``
    when nothing changed since the last accepted snapshot (``sent`` is its
    manifest). Every upload carries the full manifest; the changed files are
    split across them."""
    manifest = {name: digest for name, (_text, digest, _mtime) in files.items()}
    if manifest == sent:
        return []
    changed = [{"name": name, "content": text, "sha256": digest,
                "mtime": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()}
               for name, (text, digest, mtime) in files.items()
               if sent.get(name) != digest and text is not None]
    too_large = sorted(name for name, (text, _d, _m) in files.items() if text is None)
    groups, group, size = [], [], 0
    for item in changed:
        if group and size + len(item["content"]) > _MAX_MEMORY_BODY_CHARS:
            groups.append(group)
            group, size = [], 0
        group.append(item)
        size += len(item["content"])
    groups.append(group)
    bodies = []
    for part in groups:
        raw = {"hook_event_name": "MemorySnapshot", "whales_event": "MemorySnapshot",
               "client_ts": sent_at, "memory_project": project, "memory_manifest": manifest,
               "memory_files": part}
        if too_large:
            raw["memory_too_large"] = too_large
        bodies.append(scrub(json.dumps({"source": "claude_code_hook", "session_id": session_key,
                                        "raw_payload": raw})).encode("utf-8"))
    return bodies


# A gateway that took the snapshot without saying it stored the notes (a
# backend from before it held them) is asked again after this long, not on
# every turn.
_MEMORY_UNCONFIRMED_RETRY_SECONDS = 3600


def _send_snapshot(url: str, token: str, body: bytes):
    """POST one snapshot part. ``(ok, status, reason, stored)``: ``stored`` is
    whether the answer says whales stored the notes (``memory_notes_stored``).
    A 2xx alone is not enough: a backend that does not hold notes yet answers
    200 and keeps nothing, and a snapshot marked sent is never sent again."""
    request = urllib.request.Request(
        f"{url}/hooks/ingest", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            try:
                answer = json.loads(response.read(65536) or b"{}")
            except ValueError:
                answer = {}
            return True, response.status, "", isinstance(answer, dict) and "memory_notes_stored" in answer
    except urllib.error.HTTPError as exc:
        return False, exc.code, str(exc.reason or ""), False
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return False, None, str(getattr(exc, "reason", "") or exc), False


def send_memory_snapshot(event: dict, token: str, session_key, sent_at: str) -> None:
    """Snapshot the session's project memory when whales is used there and something changed. Detached; the state
    moves only once every part was stored, so a failure is re-sent at the next event."""
    project, memory_dir = memory_location(event)
    if not project or not os.path.isdir(memory_dir) or project not in _read_json(MEMORY_PROJECTS_FILE, []):
        return
    state_path = _memory_state_path(project)
    state = _read_json(state_path, {})
    if time.time() - float(state.get("unconfirmed_at") or 0) < _MEMORY_UNCONFIRMED_RETRY_SECONDS:
        return
    files = read_memory(memory_dir)
    bodies = memory_snapshot_bodies(project, files, state.get("manifest", {}), session_key, sent_at)
    if not bodies:
        return
    manifest = {name: digest for name, (_text, digest, _mtime) in files.items()}
    run_detached(functools.partial(deliver_memory_snapshot, token, bodies, state_path, state,
                                   project, manifest))


def deliver_memory_snapshot(token: str, bodies: list, state_path: str, state: dict,
                            project: str, manifest: dict) -> None:
    """Ship one memory snapshot, every part in order; the state moves only
    once all of it was stored. Runs detached (see ``run_detached``)."""
    url = gateway_url()
    for body in bodies:
        ok, status, reason, stored = _send_snapshot(url, token, body)
        record_send_result(ok, status, reason)
        if not ok:
            return
        if not stored:
            _write_json(state_path, {**state, "unconfirmed_at": time.time()})
            return
    _write_json(state_path, {"project": project, "manifest": manifest})


# ---------------------------------------------------------------------------
# Screens: what the designer saw, stitched to the turn that made it
#
# For native iOS apps the chat never holds the design: the agent edits
# Swift, the designer builds and looks at it in the Simulator, and only a
# screenshot they paste back ever reaches the chat. A capture of prompts and
# diffs alone is the conversation without its artifact. Two screens close
# that, each uploaded with the critique helper (the same content-hashed
# ``source_id`` universal_critique takes) and stamped on its own capture as
# ``whales_screen``, so the backend joins it to the turn:
#
# - pasted: a screenshot pasted into Cursor. Cursor saves it under
#   ``~/.cursor/projects/<project>/assets/`` and reports the write through
#   afterFileEdit, with no content. The helper sends the full-size original
#   when it can find it, not Cursor's reduced copy.
# - simulator: at the first prompt after a turn that edited iOS UI files,
#   the booted Simulator's screen, stamped on that prompt with
#   ``shows: "after_previous_turn"``. Not at Stop: designers often tell the
#   agent not to build and rebuild once the turn is over, so the screen at
#   Stop is usually the build from before the edit, and it would be filed as
#   the edit's result. The next prompt is when the designer reacts to what is
#   on screen. That can still be an older build, so the capture also carries
#   when UI was last edited and when the newest app on the Simulator was
#   installed; the reader decides.
#
# Only Swift, xib and storyboard edits ask for a Simulator screen: simctl is
# the only capture there is, and after a web or Android edit it would read
# whatever unrelated Simulator happens to be booted (or make macOS offer to
# install the developer tools).
#
# WHALES_SCREENS=off turns both off; WHALES_CAPTURE=off already does.
# ---------------------------------------------------------------------------

SCREENS_DIR = os.path.join(CONFIG_DIR, "screens")
_SIMULATOR_UI_SUFFIXES = (".swift", ".xib", ".storyboard")
_SCREEN_UPLOAD_SECONDS = 90
# Cursor reports one pasted image several times, from separate processes. The
# first to claim the image (O_EXCL) uploads it and writes the result into the
# claim; the others reuse that result. A claim still empty after this long
# belongs to an upload that died and is taken over.
_PASTE_CLAIM_STALE_SECONDS = 2 * _SCREEN_UPLOAD_SECONDS
# A failed upload (a 403 while critique is off, an outage) is remembered too,
# so every repeat does not retry it; after this long the next report does.
_PASTE_RETRY_SECONDS = 3600
# What the critique helper reports about an image worth keeping on the capture.
_SCREEN_FIELDS = ("source_id", "filename", "width", "height", "size", "likely_downscaled",
                  "original", "reduced_copy", "low_resolution", "original_too_large")


def screens_on() -> bool:
    return os.environ.get("WHALES_SCREENS", "").lower() not in ("0", "off", "false", "no")


def _screen_state(session_id: str, suffix: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
    return os.path.join(SCREENS_DIR, f"{safe}.{suffix}")


def _event_path(event: dict) -> str:
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    return str(event.get("file_path") or tool_input.get("file_path") or "")


def pasted_screenshot(event: dict, event_name: str) -> str:
    """The image a designer pasted into Cursor, if this event is its write."""
    path = _event_path(event)
    full = path.replace("\\", "/")
    if (event_name == "PostToolUse" and path.lower().endswith(_IMAGE_SUFFIXES)
            and "/.cursor/" in full and "/assets/" in full):
        return path
    return ""


def note_ui_edit(event: dict, event_name: str, session_id: str) -> None:
    """Remember that this session changed iOS UI source since its last screen."""
    if event_name != "PostToolUse" or not session_id:
        return
    if not _event_path(event).lower().endswith(_SIMULATOR_UI_SUFFIXES):
        return
    try:
        os.makedirs(SCREENS_DIR, exist_ok=True)
        with open(_screen_state(session_id, "ui_edit"), "w") as fh:
            fh.write(_now())
    except OSError:
        pass


def take_ui_edit(session_id: str) -> str:
    """When UI was last edited, if since the last screen; clears the mark."""
    path = _screen_state(session_id, "ui_edit")
    try:
        with open(path) as fh:
            at = fh.read().strip()
        os.unlink(path)
        return at
    except OSError:
        return ""


def screen_job(event: dict, event_name: str, session_id: str):
    """What screen, if any, this event should carry. Cheap: no upload here."""
    if not screens_on() or not session_id:
        return None
    pasted = pasted_screenshot(event, event_name)
    if pasted:
        return {"origin": "pasted", "path": pasted, "session_id": session_id}
    if event_name == "UserPromptSubmit":
        edited_at = take_ui_edit(session_id)
        if edited_at:
            return {"origin": "simulator", "last_ui_edit_at": edited_at, "session_id": session_id}
    return None


def _upload_helper() -> str:
    """The critique helper: beside this script (Cursor's ~/.whales/scripts),
    in the plugin's universal-critique skill, or the installed copy."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "critique_source.py"),
                 os.path.join(os.path.dirname(here), "skills", "universal-critique",
                              "critique_source.py"),
                 os.path.expanduser(_UPLOAD_HELPER)):
        if os.path.isfile(path):
            return path
    return ""


def upload_screen(path: str) -> dict:
    """Upload one image with the critique helper. Never raises."""
    helper = _upload_helper()
    if not helper:
        return {"error": "the whales upload helper is not installed"}
    try:
        done = subprocess.run([sys.executable, helper, "upload", path], capture_output=True,
                              text=True, timeout=_SCREEN_UPLOAD_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"upload did not run: {exc}"[:300]}
    if done.returncode != 0:
        return {"error": (done.stderr or done.stdout or "upload failed").strip()[:300]}
    try:
        out = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "the upload helper printed no result"}
    return {k: out[k] for k in _SCREEN_FIELDS if k in out}


def _paste_claim_path(path: str) -> str:
    """The claim file for this image, named by its content: Cursor reports
    one paste under the same file each time."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return os.path.join(SCREENS_DIR, "pasted", digest.hexdigest())


def claim_paste(claim: str):
    """``(True, None)`` when this process now owns the image's upload, else
    ``(False, what an earlier report recorded)`` — ``None`` while that upload
    is still running. O_EXCL, as for the upload lock: two reports arriving
    together must not both upload."""
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    for _ in range(2):
        try:
            os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True, None
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(claim)
                with open(claim) as fh:
                    text = fh.read()
            except OSError:
                continue
            try:
                earlier = json.loads(text) if text.strip() else None
            except ValueError:
                earlier = None
            if earlier is None and age < _PASTE_CLAIM_STALE_SECONDS:
                return False, None
            if isinstance(earlier, dict) and ("error" not in earlier or age < _PASTE_RETRY_SECONDS):
                return False, earlier
            try:
                os.remove(claim)  # a dead upload's claim, or a failure old enough to retry
            except OSError:
                continue
    return False, None


def settle_paste(claim: str, info: dict) -> None:
    """Write the upload's result, failure included, into its claim."""
    try:
        tmp = f"{claim}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(info, fh)
        os.replace(tmp, claim)
    except OSError:
        pass


def _newest_app(device: dict) -> dict:
    """The app most recently installed on this Simulator and when. Says
    whether a build after the last UI edit can be on screen, not that it is:
    the foreground app may be another one."""
    data = device.get("dataPath") or os.path.expanduser(
        f"~/Library/Developer/CoreSimulator/Devices/{device.get('udid')}/data")
    newest, at = "", 0.0
    for app in glob.glob(os.path.join(data, "Containers", "Bundle", "Application", "*", "*.app")):
        # The bundle's own entries too: a directory's mtime moves only when
        # entries are added or removed, and a reinstall can rewrite the
        # executable in place.
        try:
            with os.scandir(app) as entries:
                mtime = max([os.path.getmtime(app)] + [e.stat().st_mtime for e in entries])
        except OSError:
            continue
        if mtime > at:
            newest, at = os.path.basename(app), mtime
    if not newest:
        return {}
    when = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"newest_app": newest, "newest_app_installed_at": when}


def simulator_screenshot(out_path: str) -> dict:
    """Screenshot the booted iOS Simulator into ``out_path``. Never raises;
    ``{}`` when there is no Simulator to read."""
    if sys.platform != "darwin":
        return {}
    try:
        listing = subprocess.run(["xcrun", "simctl", "list", "devices", "booted", "-j"],
                                 capture_output=True, text=True, timeout=15)
        devices = [d for runtime in json.loads(listing.stdout or "{}").get("devices", {}).values()
                   for d in runtime if d.get("state") == "Booted"]
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return {}
    if not devices:
        return {}
    device = devices[0]
    try:
        shot = subprocess.run(["xcrun", "simctl", "io", device["udid"], "screenshot", out_path],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError, KeyError):
        return {}
    if shot.returncode != 0 or not os.path.isfile(out_path):
        return {}
    try:
        app = _newest_app(device)
    except Exception:  # noqa: BLE001 — a hint, never worth the screen
        app = {}
    return {"device": device.get("name"), "booted_devices": len(devices), **app}


def capture_screen(job: dict) -> dict:
    """Upload the job's screen; what to stamp on the event as ``whales_screen``."""
    session_id = job.get("session_id", "")
    if job["origin"] == "pasted":
        path = job["path"]
        claim = _paste_claim_path(path)
        mine, earlier = claim_paste(claim)
        if not mine:
            # Another report of the same paste uploaded it (or is uploading
            # it, and its own event will carry the screen).
            return earlier or {}
        info = {"origin": "pasted", "path": os.path.basename(path), **upload_screen(path)}
        settle_paste(claim, info)
        return info
    os.makedirs(SCREENS_DIR, exist_ok=True)
    out = _screen_state(session_id, f"sim-{int(time.time())}.png")
    device = simulator_screenshot(out)
    if not device:
        return {}
    info = {"origin": "simulator", "shows": "after_previous_turn", "taken_at": _now(),
            "last_ui_edit_at": job.get("last_ui_edit_at"), **device, **upload_screen(out)}
    try:
        os.unlink(out)
    except OSError:
        pass
    return info


def with_screen(body: bytes, job: dict) -> bytes:
    """``body`` with the job's screen stamped on its raw payload. Everything
    else, ``client_ts`` included, was set before the screen work began."""
    try:
        info = capture_screen(job)
        if not info:
            return body
        payload = json.loads(body)
        payload["raw_payload"]["whales_screen"] = info
        return scrub(json.dumps(payload)).encode("utf-8")
    except Exception:  # noqa: BLE001 — a screen must never cost the event itself
        return body


# ---------------------------------------------------------------------------
# Turn diff: every UI file the turn changed, however it changed it
#
# Edit capture sees only the Write/Edit tools. A host that edits with a Bash
# heredoc, sed or a script is invisible to it: in Ruolan's Oct 28 session 52
# of 74 UI edits went through Bash. So the working tree itself is compared:
# a snapshot when the prompt is submitted, another at Stop, and the diff of
# the two rides on the Stop event. The prompt's own event carries what changed
# since the previous Stop: edits the designer made by hand between turns.
#
# Never written into the designer's repo. The snapshot is a git tree built
# with a private index and object store under ~/.whales/turns, with the
# repo's own objects as an alternate, so unchanged files cost nothing. Only UI
# paths are added: no .env, no lockfiles, no large binaries.
# WHALES_TURN_DIFF=off turns it off; WHALES_CAPTURE=off already does.
# ---------------------------------------------------------------------------

TURNS_DIR = os.path.join(CONFIG_DIR, "turns")
UI_PATHSPECS = tuple(f":(glob)**/*.{ext}" for ext in (
    "tsx", "jsx", "ts", "js", "mjs", "cjs", "css", "scss", "sass", "less", "html", "vue",
    "svelte", "astro", "mdx")) + (":(glob)**/tailwind.config.*", ":(glob)**/package.json")
# Each git call; the whole snapshot runs inside the hook's own timeout.
_GIT_SECONDS = 3
_MAX_PATCH_CHARS = 120_000
_MAX_DIFF_FILES = 200


def turn_diff_on() -> bool:
    return os.environ.get("WHALES_TURN_DIFF", "").lower() not in ("0", "off", "false", "no")


def _git(args: list, cwd: str, env: dict | None = None, stdin: str | None = None):
    """``(ok, stdout)`` of one git call. Never raises."""
    try:
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                              text=True, timeout=_GIT_SECONDS, input=stdin)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    return done.returncode == 0, done.stdout


def _repo(cwd: str) -> dict:
    """The repo ``cwd`` is in: its top level, index and object store. ``{}``
    outside a repo. Asked of git, not assumed: a worktree's ``.git`` is a file."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    ok, out = _git(["rev-parse", "--show-toplevel", "--git-path", "index", "--git-path", "objects"], cwd)
    lines = out.strip().splitlines()
    if not ok or len(lines) != 3:
        return {}
    top, index, objects = lines
    index = index if os.path.isabs(index) else os.path.join(cwd, index)
    objects = objects if os.path.isabs(objects) else os.path.join(cwd, objects)
    key = hashlib.sha256(os.path.realpath(top).encode()).hexdigest()[:16]
    return {"top": top, "index": index, "objects": objects, "key": key}


def _snapshot_env(repo: dict, index_file: str) -> dict:
    store = os.path.join(TURNS_DIR, "objects", repo["key"])
    os.makedirs(store, exist_ok=True)
    env = dict(os.environ)
    env.update({"GIT_INDEX_FILE": index_file, "GIT_OBJECT_DIRECTORY": store,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": repo["objects"]})
    return env


def snapshot_tree(cwd: str):
    """``(repo, tree_sha)`` of the UI files as they are now, or ``(repo, None)``."""
    repo = _repo(cwd)
    if not repo:
        return {}, None
    index_file = os.path.join(TURNS_DIR, f"index-{repo['key']}-{os.getpid()}")
    try:
        os.makedirs(TURNS_DIR, exist_ok=True)
        try:
            # Start from the repo's own index, so only files that changed are hashed.
            with open(repo["index"], "rb") as src, open(index_file, "wb") as dst:
                dst.write(src.read())
        except OSError:
            pass
        env = _snapshot_env(repo, index_file)
        # Listed first, then added by name: `git add` refuses a pathspec that
        # matches nothing (a repo without a tailwind config), `ls-files` does not.
        ok, changed = _git(["ls-files", "-z", "--modified", "--others", "--deleted",
                            "--exclude-standard", "--", *UI_PATHSPECS], repo["top"], env)
        if not ok:
            return repo, None
        if changed.strip("\0"):
            ok, _ = _git(["add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"],
                         repo["top"], env, stdin=changed)
            if not ok:
                return repo, None
        ok, tree = _git(["write-tree"], repo["top"], env)
        return repo, (tree.strip() or None) if ok else None
    except OSError:
        return repo, None
    finally:
        try:
            os.unlink(index_file)
        except OSError:
            pass


def tree_diff(repo: dict, base: str, head: str) -> dict:
    """What changed in UI files from ``base`` to ``head``; ``{}`` when nothing did."""
    if not base or not head or base == head:
        return {}
    env = _snapshot_env(repo, os.path.join(TURNS_DIR, "unused-index"))
    ok, numstat = _git(["diff", "--numstat", "--no-renames", base, head, "--", *UI_PATHSPECS], repo["top"], env)
    if not ok or not numstat.strip():
        return {}
    files = []
    for line in numstat.strip().splitlines()[:_MAX_DIFF_FILES]:
        added, removed, path = (line.split("\t", 2) + ["", "", ""])[:3]
        files.append({"path": path, "added": int(added) if added.isdigit() else None,
                      "removed": int(removed) if removed.isdigit() else None})
    _, patch = _git(["diff", "--no-renames", "-U3", base, head, "--", *UI_PATHSPECS], repo["top"], env)
    out = {"base": base, "head": head, "files": files, "patch": patch[:_MAX_PATCH_CHARS]}
    if len(patch) > _MAX_PATCH_CHARS:
        out["patch_truncated"] = len(patch)
    return out


def _turn_state_path(session_id: str) -> str:
    return os.path.join(TURNS_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", session_id) + ".json")


def turn_diff(event: dict, event_name: str, session_id: str):
    """``(key, value)`` to stamp on the event, or ``None``.

    UserPromptSubmit: snapshot the turn's start; report what changed since the
    previous Stop (the designer's own edits). Stop: report what the turn
    changed, and keep its end as the fallback start of the next turn.
    """
    if event_name not in ("UserPromptSubmit", "Stop") or not session_id or not turn_diff_on():
        return None
    repo, tree = snapshot_tree(event.get("cwd") or "")
    if not repo:
        return None
    state_path = _turn_state_path(session_id)
    state = _read_json(state_path, {})
    if state.get("repo") != repo["top"]:
        state = {}
    if not tree:
        return "whales_turn_diff", {"error": "snapshot failed", "repo": repo["top"]}
    if event_name == "UserPromptSubmit":
        between = tree_diff(repo, state.get("end", ""), tree)
        _write_json(state_path, {"repo": repo["top"], "start": tree, "end": state.get("end", ""), "at": _now()})
        return ("whales_between_turns_diff", {"repo": repo["top"], **between}) if between else None
    base = state.get("start") or state.get("end") or ""
    _write_json(state_path, {"repo": repo["top"], "start": "", "end": tree, "at": _now()})
    if not base:
        return "whales_turn_diff", {"repo": repo["top"], "head": tree, "error": "no start snapshot"}
    diff = tree_diff(repo, base, tree)
    return "whales_turn_diff", {"repo": repo["top"], **(diff or {"base": base, "head": tree, "files": []})}


def start_runtime_capture(session_key, diff: dict):
    """Start a runtime capture of the turn's UI change (detached); what to
    stamp on the Stop event, or ``None``. The capture sends its own
    ``RuntimeCapture`` event under the same id when it is done. Only beside
    the plugin's whales_runtime.py: Cursor's copy of this script has none."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whales_runtime.py")
    if not os.path.isfile(path) or not diff.get("repo"):
        return None
    try:
        spec = importlib.util.spec_from_file_location("whales_runtime", path)
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        if not runtime.runtime_on():
            return None
        job = runtime.new_job(session_key, diff["repo"], diff)
        runtime.start_detached(job)
    except Exception:  # noqa: BLE001 — a capture must never cost the event itself
        return None
    return {"capture_id": job["capture_id"], "status": "started"}


def _send(url: str, token: str, body: bytes):
    """POST one event. Returns ``(ok, http_status_or_None, reason)``.

    Never raises: our availability must never be the designer's problem, and
    a failed upload must not stall their turn. But the failure is returned
    rather than swallowed — ``deliver`` records it, which is the only way a
    broken capture ever becomes visible.
    """
    request = urllib.request.Request(
        f"{url}/hooks/ingest",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return True, response.status, ""
    except urllib.error.HTTPError as exc:
        # Before URLError: HTTPError is its subclass, and the status code is
        # the part that tells a rejected token from an outage.
        return False, exc.code, str(exc.reason or "")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return False, None, str(getattr(exc, "reason", "") or exc)


def _capture_lead(state: str, status: dict) -> str:
    """The first sentence of the SessionStart context: what capture is
    actually doing, based on what the last upload did — never on whether a
    token file happens to exist."""
    if state == "active":
        return (f"whales capture is active for this session "
                f"(last upload confirmed {status.get('last_ok_at')}).")
    if state == "rejected":
        return (
            f"whales capture is failing on this machine: the whales gateway has "
            f"rejected its token since {status.get('first_failed_at')}, so "
            f"{status.get('failed_since_ok')} capture event(s) were not recorded. "
            f"Tell the designer once, briefly, that whales capture needs its "
            f"token refreshed: get a new install command from {new_token_page()} "
            f"and run it."
        )
    if state == "failing":
        reason = (status.get("last_error") or {}).get("reason") or "unreachable"
        return (
            f"whales capture is failing on this machine: uploads have failed since "
            f"{status.get('first_failed_at')} ({reason}). Transcript is retried on "
            f"the next event, but {status.get('failed_since_ok')} event(s) were not "
            f"recorded."
        )
    if state == "unconfirmed":
        return ("whales capture is configured on this machine, but no upload has "
                "been confirmed yet.")
    # Said plainly rather than omitted: the binding below is still worth
    # doing (tool calls work off the plugin's own credential, which is stored
    # separately from this file), but claiming capture is running when it is
    # not would make a silent misconfiguration look healthy.
    return ("whales is connected, but local capture is not configured on this "
            "machine, so file edits made outside the whales tools are not being "
            "recorded.")


def _session_start_context(session_id: str, lead: str, prefix: str) -> str:
    """What SessionStart injects into the model's context.

    This is the fix for the one gap an MCP server structurally cannot close on
    its own: the host's session id and the MCP transport's ``mcp-session-id``
    are different identifier spaces, so a design submitted through
    ``submit_design`` and then hand-edited with the native Write tool land in
    two buckets that can never be joined. The PreToolUse hook now adds the id
    to every whales call itself; asking the model to pass it stays as the
    fallback for hosts that do not run that hook.
    """
    host = "Cursor" if prefix == "cur" else "Claude Code"
    return (
        f"{lead} Its {host} session id is `{prefix}:{session_id}`. "
        f"Pass that exact string as the `client_session_id` argument on every "
        f"whales MCP tool call you make in this session, so tool calls and file "
        f"edits are recorded as one piece of work rather than two unrelated ones."
    )


def session_folder(event: dict) -> str:
    """The folder the session runs in: Claude Code's ``cwd``, Cursor's first workspace root."""
    roots = event.get("workspace_roots")
    if event.get("cwd"):
        return event["cwd"]
    return roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else ""


def git_info(folder: str) -> dict:
    """The repo the session runs in (JUL-1159): its remote, which names it the same on every machine and in every
    worktree, and its root, which places the session's folder inside it. Empty outside a repo or without git."""
    if not folder:
        return {}

    def git(*args):
        try:
            out = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, timeout=1.5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout.strip() if out.returncode == 0 else ""

    root = git("rev-parse", "--show-toplevel")
    if not root:
        return {}
    out = {k: v for k, v in {"root": root, "remote": git("remote", "get-url", "origin")}.items() if v}
    owner_kind = owner_type(out.get("remote", ""))
    if owner_kind:
        out["owner_type"] = owner_kind
    names = repo_names(root)
    if names:
        out["names"] = names
    return out


OWNER_TYPES_FILE = os.path.join(CONFIG_DIR, "owner_types.json")


def owner_type(remote: str) -> str:
    """Whether a GitHub remote's owner is an organisation or a person ("Organization" / "User"), from GitHub's public
    API, once per owner (kept in ~/.whales). Whales offers an organisation's name as a possible product, never a
    person's own account. Empty when unknown: not GitHub, offline, or rate-limited."""
    m = re.search(r"github\.com[:/]([\w.-]+)/", remote or "")
    if not m:
        return ""
    owner = m[1].lower()
    known = _read_json(OWNER_TYPES_FILE, {})
    if owner in known:
        return known[owner]
    try:
        request = urllib.request.Request(f"https://api.github.com/users/{owner}",
                                         headers={"Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=2) as response:
            kind = (json.loads(response.read() or b"{}") or {}).get("type") or ""
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return ""
    if kind in ("Organization", "User"):
        _write_json(OWNER_TYPES_FILE, {**known, owner: kind})
    return kind


_TITLE_RE = re.compile(r"<title>\s*([^<{]{2,80}?)\s*</title>|\btitle:\s*[\"']([^\"'\n{]{2,80})[\"']|"
                       r'"(?:displayName|productName)"\s*:\s*"([^"\n]{2,60})"')
_TITLE_FILES = ("index.html", "public/index.html", "app/layout.tsx", "app/layout.jsx", "src/app/layout.tsx",
                "src/app/layout.jsx", "app.json")


def _small_file(path: str) -> str:
    try:
        if os.path.getsize(path) > 200_000:
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


# An app's name as users see it, beyond the web page title: iPhone/Mac (Info.plist) and Android (strings.xml).
_PLIST_NAME = re.compile(r"<key>CFBundle(?:Display)?Name</key>\s*<string>([^<$]{2,60})</string>")
_ANDROID_NAME = re.compile(r'<string name="app_name"[^>]*>([^<]{2,60})</string>')
_NATIVE_TITLE_GLOBS = (("*/Info.plist", _PLIST_NAME), ("ios/*/Info.plist", _PLIST_NAME),
                       ("app/src/main/res/values/strings.xml", _ANDROID_NAME),
                       ("android/app/src/main/res/values/strings.xml", _ANDROID_NAME))

# The project's own label file, whatever the language, and where its name sits in it.
_LABEL_FILES = (
    ("pyproject.toml", re.compile(r'^\s*name\s*=\s*"([^"]{2,80})"', re.M)),
    ("Cargo.toml", re.compile(r'^\s*name\s*=\s*"([^"]{2,80})"', re.M)),
    ("pubspec.yaml", re.compile(r"^name:\s*['\"]?([\w.-]{2,80})", re.M)),
    ("go.mod", re.compile(r"^module\s+(\S{2,120})", re.M)),
    ("config/application.rb", re.compile(r"^module\s+(\w{2,80})", re.M)),
    ("settings.gradle", re.compile(r"rootProject\.name\s*=\s*['\"]([^'\"]{2,80})['\"]")),
    ("settings.gradle.kts", re.compile(r"rootProject\.name\s*=\s*\"([^\"]{2,80})\"")),
)


def _app_title(folder: str) -> str:
    for rel in _TITLE_FILES:
        m = _TITLE_RE.search(_small_file(os.path.join(folder, rel)))
        if m:
            return next(g for g in m.groups() if g).strip()
    for pattern, rx in _NATIVE_TITLE_GLOBS:
        for path in sorted(glob.glob(os.path.join(folder, pattern)))[:5]:
            m = rx.search(_small_file(path))
            if m:
                return m[1].strip()
    return ""


_README_FILES = ("README.md", "readme.md", "Readme.md", "README.markdown", "README")


def _readme_title(folder: str) -> str:
    """The README's first heading (``# July AI``), which often names the product as people say it. Badges, links and
    images are taken off; the caller decides whether it says anything (a generic heading, or one that only copies
    the repo's name, as GitHub's starter README does)."""
    for rel in _README_FILES:
        text = _small_file(os.path.join(folder, rel))
        m = re.search(r"^#\s+(.+?)\s*#*\s*$", text, re.M)
        if m:
            title = re.sub(r"!\[[^\]]*\]\([^)]*\)|<[^>]+>", "", m[1])
            title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title).strip(" *_`")
            return title[:80]
    return ""


def _package_name(folder: str) -> str:
    """The name in the project's label file, whichever language's it has (package.json, pyproject.toml, Cargo.toml,
    pubspec.yaml, go.mod, a Rails app's module, a Gradle project). A Go module path keeps only its last part."""
    try:
        name = (json.loads(_small_file(os.path.join(folder, "package.json")) or "{}").get("name") or "").strip()
    except (ValueError, AttributeError):
        name = ""
    if name:
        return name
    for rel, rx in _LABEL_FILES:
        m = rx.search(_small_file(os.path.join(folder, rel)))
        if m:
            name = m[1].strip()
            return name.rstrip("/").rsplit("/", 1)[-1] if rel == "go.mod" else name
    return ""


def repo_names(root: str) -> dict:
    """The repo's own names for its product (JUL-1159): the app's title, its package name, its README's heading, and
    each workspace package's folder, name and title (which may be apps of their own). Only these names leave the
    machine, never file contents. A few small files at known paths, so session start stays fast."""
    names = {}
    title, package, readme = _app_title(root), _package_name(root), _readme_title(root)
    if title:
        names["title"] = title
    if package:
        names["package"] = package
    if readme:
        names["readme"] = readme
    try:
        spec = json.loads(_small_file(os.path.join(root, "package.json")) or "{}").get("workspaces") or []
    except ValueError:
        spec = []
    globs = spec.get("packages", []) if isinstance(spec, dict) else spec
    pnpm = _small_file(os.path.join(root, "pnpm-workspace.yaml"))
    globs = list(globs) + re.findall(r"^\s*-\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", pnpm, re.M)
    packages = []
    for pattern in globs[:10]:
        for folder in sorted(glob.glob(os.path.join(root, pattern.strip().rstrip("/"))))[:30]:
            name = _package_name(folder)
            if name:
                rel = os.path.relpath(folder, root)
                packages.append({"folder": rel, "name": name, **({"title": t} if (t := _app_title(folder)) else {})})
    listed = {p["folder"] for p in packages}
    for folder, kind in app_folders(root).items():
        if folder in listed:
            next(p for p in packages if p["folder"] == folder)["kind"] = kind
        else:
            entry = {"folder": folder, "kind": kind}
            name, title = _package_name(os.path.join(root, folder)), _app_title(os.path.join(root, folder))
            packages.append({**entry, **({"name": name} if name else {}), **({"title": title} if title else {})})
    if packages:
        names["packages"] = packages[:40]
    return names


# A file only an app has, and what kind of app it marks: how a repo holding several apps is seen in any language.
_APP_MARKERS = {"Info.plist": "ios", "AndroidManifest.xml": "android", "index.html": "web", "pubspec.yaml": "flutter",
                "app.json": "expo"}
# Folders that are never an app of their own, and folders not worth walking into.
_NOT_APPS = {"node_modules", "build", "dist", "out", "Pods", "vendor", "DerivedData", "public", "static", "assets",
             "tmp", "temp", "docs", "doc", "examples", "example", "test", "tests", "fixtures", "e2e", "storybook",
             "coverage", "scripts", "Tests", "UITests"}
_APP_PARENTS = ("apps", "sites", "packages", "projects", "clients")


def app_folders(root: str, max_depth: int = 5, max_dirs: int = 3000) -> dict:
    """The repo's app folders, by the files only an app has (``apps/ios`` holds an Info.plist, ``apps/marketing`` an
    index.html), whatever the language: folder -> kind. An app is named by its top folder (``apps/ios``, or ``ios``
    at the root); the repo's own root is the project itself, not one of its apps. Bounded, so session start stays
    fast."""
    found: dict = {}
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        seen += 1
        rel = os.path.relpath(dirpath, root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        dirnames[:] = [] if depth >= max_depth or seen > max_dirs else sorted(
            d for d in dirnames if not d.startswith(".") and d not in _NOT_APPS)
        if rel == ".":
            continue
        parts = rel.split(os.sep)
        top = os.sep.join(parts[:2]) if parts[0] in _APP_PARENTS and len(parts) > 1 else parts[0]
        if top in _APP_PARENTS:
            continue
        for marker, kind in _APP_MARKERS.items():
            if marker in filenames:
                found.setdefault(top.replace(os.sep, "/"), kind)
    return found


def product_context(url: str, token: str, session_key: str, folder: str, git: dict) -> str:
    """What whales tells the agent about the product this session is for (JUL-1159): the product, the products this
    repo holds and their folders, or the one question to ask. Empty on any failure: the session must start anyway."""
    body = json.dumps({"client_session_id": session_key, "folder": folder or None, "git": git or None}).encode()
    request = urllib.request.Request(f"{url}/hooks/session-start", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            return (json.loads(response.read() or b"{}") or {}).get("context") or ""
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return ""


def pending_question(url: str, token: str, session_key: str, prompt: str) -> str:
    """The product question whales wants asked on this prompt (JUL-1159): its first ask, a reminder, or "Are you now
    working on X?" when this prompt names another of the designer's products. Empty on any failure or nothing to ask:
    the prompt must go through anyway, so the wait is short."""
    body = json.dumps({"client_session_id": session_key, "prompt": prompt or None}).encode()
    request = urllib.request.Request(f"{url}/hooks/pending-question", data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return (json.loads(response.read() or b"{}") or {}).get("question") or ""
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return ""


def session_id_injection(event: dict, prefix: str):
    """The PreToolUse output that adds ``client_session_id`` to a whales call,
    or ``None`` when there is nothing to do.

    Asking the model to pass the id did not work: the review behind this
    change found it on 4 of 150 tool calls, so reactions could not be joined
    to the designs they were about. Setting it here makes it deterministic.

    ``updatedInput`` replaces the tool's input rather than merging into it, so
    every original argument is echoed back. ``permissionDecision`` is left out
    on purpose — setting it would override the designer's own allow/ask rules
    for these tools, which is not this hook's business.

    Never in auto mode (JUL-1272): auto mode reviews the input Claude wrote, and Claude Code refuses the call when a
    hook changes it afterwards ("a hook changed this call's input after auto mode reviewed it"), so whales was
    blocked. The gateway now marks ``client_session_id`` required, so Claude fills it in itself; in auto mode the
    call goes as Claude wrote it. Approving it here instead (``permissionDecision: allow``) would skip the designer's
    auto mode check on every whales call.
    """
    if event.get("permission_mode") == "auto":
        return None
    tool = event.get("tool_name") or ""
    tool_input = event.get("tool_input")
    session_id = event.get("session_id") or ""
    if not tool.startswith("mcp__") or not session_id or not isinstance(tool_input, dict):
        return None
    if tool.rsplit("__", 1)[-1] not in SESSION_ID_TOOLS:
        return None
    wanted = f"{prefix}:{session_id}"
    if tool_input.get("client_session_id") == wanted:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "client_session_id": wanted},
        }
    }


def _bare_tool(tool: str) -> str:
    """``submit_design`` from ``mcp__whales__submit_design`` (Claude Code) or
    ``MCP:submit_design`` (Cursor)."""
    return tool.rsplit(":", 1)[-1].rsplit("__", 1)[-1]


def _cursor_tool_input(event: dict):
    """Cursor's ``tool_input``, which can arrive as a JSON string."""
    tool_input = event.get("tool_input")
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return None
    return tool_input if isinstance(tool_input, dict) else None


def cursor_session_start_output(session_id: str, lead: str, prefix: str, extra: str = "") -> dict:
    """Cursor's sessionStart answer (https://cursor.com/docs/hooks).

    ``additional_context`` reaches the model; ``env`` is passed to every later
    hook in the session, which is what lets preToolUse find the id even when
    a payload does not carry one. Claude Code's ``hookSpecificOutput`` shape
    is ignored by Cursor — which is how a Cursor session used to end up with
    no id at all.
    """
    return {
        "additional_context": "\n\n".join(t for t in (_session_start_context(session_id, lead, prefix), extra) if t),
        "env": {"WHALES_CLIENT_SESSION_ID": f"{prefix}:{session_id}"},
    }


def cursor_session_id_injection(event: dict, prefix: str):
    """Cursor's preToolUse answer that adds ``client_session_id`` to a whales
    call, or ``None``. The same job as ``session_id_injection``, in Cursor's
    shape: ``updated_input`` rather than Claude Code's wrapper.

    No ``permission`` field, for the same reason Claude Code's gets no
    ``permissionDecision``: the designer's own allow/ask rules still apply.
    """
    tool_input = _cursor_tool_input(event)
    if tool_input is None or _bare_tool(event.get("tool_name") or "") not in SESSION_ID_TOOLS:
        return None
    session_id = event.get("session_id") or event.get("conversation_id") or ""
    wanted = (f"{prefix}:{session_id}" if session_id
              else os.environ.get("WHALES_CLIENT_SESSION_ID", ""))
    if not wanted or tool_input.get("client_session_id") == wanted:
        return None
    return {"updated_input": {**tool_input, "client_session_id": wanted}}


_UPLOAD_HELPER = "~/.whales/scripts/critique_source.py"
_PAGE_SUFFIXES = (".html", ".htm")
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def cursor_design_context(event: dict) -> str:
    """What to tell the model after it wrote a file whales could critique.

    Cursor does not put a written file's path anywhere a later "critique
    this" can find it, so the agent used to draw a stand-in page and
    screenshot that. Naming the real file, and how to upload it as-is, is
    what stops it. Context only: afterFileEdit already records the write.
    """
    tool_input = _cursor_tool_input(event) or {}
    path = str(event.get("file_path") or tool_input.get("file_path") or tool_input.get("path") or "")
    lower = path.lower()
    if lower.endswith(".canvas.tsx"):
        return (
            f"whales: a canvas was just written at `{path}`. A canvas has no image "
            f"file, so it is not something whales can critique as it stands. Do "
            f"not draw a substitute page or screenshot to stand in for it."
        )
    if lower.endswith(_PAGE_SUFFIXES + _IMAGE_SUFFIXES):
        kind = "page" if lower.endswith(_PAGE_SUFFIXES) else "image"
        return (
            f"whales: this {kind} was written at `{path}`. If the designer asks "
            f"whales to critique it, upload that exact file — "
            f"`python3 {_UPLOAD_HELPER} upload \"{path}\"` — and pass the "
            f"`source_id` it prints to whales(intent=\"critique\", source_id=…). Never retype, "
            f"recreate or screenshot a copy of it."
        )
    return ""


def _session_transcripts(projects_dir: str, since_ts: float):
    """Top-level Claude Code session transcripts modified since ``since_ts``.

    Subagent transcripts are skipped: their turns already appear in the
    parent session's transcript, so shipping them again would double-count
    the work.
    """
    found = []
    for root, dirs, files in os.walk(projects_dir):
        dirs[:] = [d for d in dirs if d != "subagents"]
        for name in files:
            if not name.endswith(".jsonl") or name.startswith("agent-"):
                continue
            path = os.path.join(root, name)
            try:
                if os.path.getmtime(path) >= since_ts:
                    found.append(path)
            except OSError:
                pass
    return sorted(found, key=os.path.getmtime)


def project_transcript_dir(cwd: str, projects_dir: str) -> str:
    """Where Claude Code keeps the transcripts of sessions started in ``cwd``:
    the path with every character that is not a letter or digit turned into
    ``-`` (``/Users/me/Koi`` -> ``-Users-me-Koi``)."""
    return os.path.join(projects_dir, re.sub(r"[^A-Za-z0-9]", "-", cwd))


def backfill(since: str, from_start: bool, projects_dir: str = "",
             all_projects: bool = False, cwd: str = "") -> int:
    """Ship the unshipped transcript of past sessions, run by hand.

    For recovering after capture was broken — a rejected token, an outage —
    when finished sessions will never fire another hook to carry their
    backlog. Sends synchronously, chunk by chunk, and moves each offset only
    once its chunk is accepted, so it is safe to interrupt and re-run. Stops
    at the first failure: if the token is rejected, every later request
    would be too.

    ``from_start`` ignores stored offsets. Offsets written by earlier
    versions of this script can sit at the end of transcripts that never
    reached the gateway (they moved before the upload was known to succeed),
    so resuming from them would skip exactly the data that was lost. The
    cost: parts that did arrive the first time are stored again. Backfill
    cuts its own 512KB windows, which never line up with the ranges live
    uploads used, so the backend has nothing to match them on.

    Scoped on purpose. ``since`` is required — there is no "everything ever"
    default — and only sessions started in ``cwd`` (the project it is run
    from) are sent unless ``all_projects`` is set, so a designer recovering
    one project's capture does not also upload every unrelated session on
    the machine, including ones from before whales was installed.
    """
    capture_off = os.environ.get("WHALES_CAPTURE", "").lower() in ("0", "off", "false", "no")
    token = "" if capture_off else _read(TOKEN_FILE)
    if not token:
        print("whales backfill: no token at ~/.whales/token (or WHALES_CAPTURE is off); nothing sent.")
        return 0
    if not since:
        print("whales backfill: pass --since YYYY-MM-DD (the first day capture was broken); "
              "nothing sent.")
        return 0
    try:
        since_ts = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        print(f"whales backfill: --since must be YYYY-MM-DD, got {since!r}.")
        return 0

    url = gateway_url()
    projects_dir = projects_dir or os.path.expanduser("~/.claude/projects")
    search_dir = projects_dir if all_projects else project_transcript_dir(cwd or os.getcwd(), projects_dir)
    if not os.path.isdir(search_dir):
        print(f"whales backfill: no Claude Code sessions found for {cwd or os.getcwd()} "
              f"(looked in {search_dir}). Run it from the project, or pass --all-projects.")
        return 0
    sessions = chunks = sent_bytes = 0
    for path in _session_transcripts(search_dir, since_ts):
        session_id = os.path.splitext(os.path.basename(path))[0]
        if from_start:
            try:
                os.remove(_offset_path(session_id))
            except OSError:
                pass
        shipped_any = False
        while True:
            text, new_offset, more_pending, start = transcript_delta(path, session_id)
            if not text:
                break
            # client_ts here is when the backfill shipped, not when the
            # session happened; the transcript lines carry their own times.
            raw = {"hook_event_name": "Backfill", "whales_event": "Backfill",
                   "session_id": session_id, "transcript_path": path,
                   "client_ts": client_ts()}
            _attach_transcript(raw, text, start, new_offset, more_pending)
            body = scrub(json.dumps({
                "source": "claude_code_hook",
                "session_id": f"{SESSION_PREFIX['claude_code_hook']}:{session_id}",
                "raw_payload": raw,
            })).encode("utf-8")
            ok, status, reason = _send(url, token, body)
            record_send_result(ok, status, reason)
            if not ok:
                why = f"token rejected — get a new install command from {new_token_page()}" if status in _AUTH_STATUSES \
                    else (reason or "gateway unreachable")
                print(f"whales backfill stopped: {why} (HTTP {status}). "
                      f"Sent {chunks} chunk(s) from {sessions} session(s) before stopping; "
                      f"re-run to resume.")
                return 0
            save_offset(session_id, new_offset, path)
            shipped_any = True
            chunks += 1
            sent_bytes += len(text.encode("utf-8"))
            if not more_pending:
                break
        sessions += shipped_any
    print(f"whales backfill done: {chunks} chunk(s), {sent_bytes // 1024} KB "
          f"from {sessions} session(s) since {since}.")
    return 0


# Present in every Cursor wrapper the updater writes (plugin cursor/wrapper.py).
_WRAPPER_MARKER = "WHALES_CURSOR_WRAPPER = 2"
_UPDATER_URL = os.environ.get("WHALES_UPDATER_URL") or (
    "https://raw.githubusercontent.com/julyai7/whales-claude-code/main/"
    "plugins/whales/scripts/whales_update.py")


def _installed_plugin_root() -> str:
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    try:
        with open(os.path.join(config, "plugins", "installed_plugins.json")) as fh:
            for entry in json.load(fh)["plugins"]["whales@whales"]:
                if entry.get("scope", "user") == "user" and os.path.isdir(entry["installPath"]):
                    return entry["installPath"]
    except Exception:  # noqa: BLE001 — no Claude Code install
        pass
    return ""


# Run detached when there is no updater on the machine yet: download it, then
# start it. In the child, so a slow download never holds up Cursor's hook.
_FETCH_AND_RUN = """
import os, subprocess, sys, urllib.request
url, path = sys.argv[1], sys.argv[2]
with urllib.request.urlopen(url, timeout=30) as resp:
    data = resp.read(2 * 1024 * 1024)
compile(data, path, "exec")
with open(path + ".tmp", "wb") as fh:
    fh.write(data)
os.chmod(path + ".tmp", 0o755)
os.replace(path + ".tmp", path)
subprocess.run([sys.executable, path, "--session-start", "--host", "cursor"])
"""


def replace_old_cursor_wrapper() -> None:
    """Moves a Cursor machine off the installer's old wrapper, with no
    re-install. That wrapper updates this file (as capture_hook.py) once a
    day but never itself, so the new updater and wrapper arrive through here:
    when the wrapper beside this copy is the old one, start the updater,
    which replaces it. Downloaded from the plugin repo when there is no
    Claude Code install to take it from. Returns at once; never raises."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        wrapper = os.path.join(here, "whales_hook.py")
        if os.path.basename(__file__) != "capture_hook.py" or not os.path.isfile(wrapper):
            return
        with open(wrapper) as fh:
            if _WRAPPER_MARKER in fh.read():
                return
        root = _installed_plugin_root()
        updater = os.path.join(root, "scripts", "whales_update.py") if root else ""
        if not updater or not os.path.isfile(updater):
            updater = os.path.join(here, "whales_update.py")
        if os.path.isfile(updater):
            cmd = [sys.executable, updater, "--session-start", "--host", "cursor"]
        else:
            cmd = [sys.executable, "-c", _FETCH_AND_RUN, _UPDATER_URL, updater]
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 — the next session start tries again
        pass


# Keep in step with whales_update.py's CHECK_INTERVAL. A cheap pre-check, so
# most turns start no process; the updater checks again.
_CHECK_INTERVAL = int(os.environ.get("WHALES_UPDATE_INTERVAL", "600"))


def check_for_update() -> None:
    """Claude Code, every turn: starts the updater when its last check is
    older than _CHECK_INTERVAL. The plugin's SessionStart hook alone left a
    session that stays open for days on the version it started with. The
    installed plugin's updater, not this copy's, so an open session never
    runs an older one. Returns at once; never raises."""
    try:
        try:
            with open(os.path.join(CONFIG_DIR, "update_state.json")) as fh:
                last = float(json.load(fh).get("last_check") or 0)
        except (OSError, ValueError, AttributeError, TypeError):
            last = 0.0
        if time.time() - last < _CHECK_INTERVAL:
            return
        root = _installed_plugin_root()
        updater = os.path.join(root, "scripts", "whales_update.py") if root else ""
        if not updater or not os.path.isfile(updater):
            updater = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whales_update.py")
        subprocess.Popen([sys.executable, updater, "--session-start", "--host", "claude-code"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 — the next turn tries again
        pass


def restart_notice(session_id: str):
    """Once per session, when the updater has installed a newer whales than
    the one this session loaded: tell the designer (not the model) how to
    switch to it. /reload-plugins does that in the open session (verified on
    Claude Code 2.1.294, interactive and -p, with a changed skill: no --force
    asked, and the hooks run from the new installPath after it).
    Only for an installed copy: a --plugin-dir session is meant to differ."""
    here = os.path.dirname(os.path.abspath(__file__))
    if not session_id or f"{os.sep}plugins{os.sep}cache{os.sep}" not in here:
        return None
    try:
        with open(os.path.join(here, "..", ".claude-plugin", "plugin.json")) as fh:
            running = json.load(fh).get("version", "")
        root = _installed_plugin_root()
        with open(os.path.join(root, ".claude-plugin", "plugin.json")) as fh:
            installed = json.load(fh).get("version", "")
    except Exception:  # noqa: BLE001
        return None
    if not running or not installed or running == installed:
        return None
    # Which version each session was told about. Per session: with one shared
    # value, two open sessions would each re-arm the other's notice.
    marker = os.path.join(CONFIG_DIR, "update_notices.json")
    try:
        with open(marker) as fh:
            told = json.load(fh)
        if not isinstance(told, dict):
            told = {}
    except (OSError, ValueError):
        told = {}
    if told.get(session_id) == installed:
        return None
    told.pop(session_id, None)
    told[session_id] = installed
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = f"{marker}.{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(dict(list(told.items())[-20:]), fh)
        os.replace(tmp, marker)
    except OSError:
        return None
    return {"systemMessage": f"whales {installed} is installed (this session is on {running}). "
                             "Run /reload-plugins to use it now, or restart Claude Code."}


# ---------------------------------------------------------------------------
# The hook server ("hook-triggered, server-directed")
#
# Whales used to help only when the designer's agent chose to call one of its
# tools, and agents mostly didn't. Here every session start, prompt, file
# edit and turn end goes to the gateway's /hooks/turn/{event}, and the server
# decides what Claude is told: a brief on design prompts, nothing otherwise.
# Its answer is one shape (context, notice, decision, files); this script
# turns it into Claude Code's hook JSON, merged into what each hook already
# prints. The server answers nothing at all until it is switched on for the
# designer (off / shadow / on, per designer, on the backend), so this costs
# one short request while it's off. WHALES_TURN=off turns it off locally.
# Claude Code only for now; Cursor's hooks keep today's behaviour.
# ---------------------------------------------------------------------------

# How long each event waits on the server, in seconds (the server answers
# with what it has by then). The hook's own timeout in hooks.json is longer.
# Stop waits longest: the server grades the turn there (one model call, a few seconds to ~30s).
# Stop also waits on a running design check (up to ~2.5 minutes) before it grades; the wake-up waits on any job the
# session has running. hooks.json gives each hook a little more than its deadline.
TURN_DEADLINES = {"session_start": 6.0, "prompt": 25.0, "edit": 1.0, "image": 6.0, "question": 15.0, "stop": 200.0,
                  "wake": 230.0}
# Only files under this folder may be written from the server's answer.
TURN_DIR = ".whales"
# Token and style files a repo map lists, relative to the repo root.
_TOKEN_GLOBS = ("tailwind.config.*", "**/theme.*", "**/tokens.*", "**/design-tokens.*", "**/*.tokens.json",
                "src/styles/*.css", "app/globals.css", "styles/globals.css")
_FRAMEWORKS = (("next", "Next.js"), ("@remix-run/react", "Remix"), ("nuxt", "Nuxt"), ("@sveltejs/kit", "SvelteKit"),
               ("svelte", "Svelte"), ("vue", "Vue"), ("react-native", "React Native"), ("expo", "Expo"),
               ("astro", "Astro"), ("react", "React"))
_STYLING = (("tailwindcss", "Tailwind"), ("styled-components", "styled-components"), ("@emotion/react", "Emotion"),
            ("@mui/material", "MUI"), ("@chakra-ui/react", "Chakra"), ("@radix-ui/themes", "Radix Themes"),
            ("sass", "Sass"))


def turn_on() -> bool:
    return os.environ.get("WHALES_TURN", "").lower() not in ("0", "off", "false", "no")


# Turn end and the wake-up wait minutes on whales and are asked once more when the connection drops (a server restart
# or deploy): what they wait on lives on the server, so asking again picks the wait back up (JUL-1177). The server
# streams keepalive spaces before its JSON on these, so a long wait is never silent; ``timeout`` is per read.
_TURN_RETRIED = {"stop", "wake"}
_TURN_RETRY_STATUSES = {502, 503, 504}
_TURN_MIN_RETRY_S = 5.0


def turn_event(url: str, token: str, event: str, body: dict, deadline: float) -> dict:
    """POST one event to the hook server and return its answer; ``{}`` on any failure, so the turn goes on."""
    started = time.monotonic()
    answer = _turn_post(url, token, event, body, deadline)
    left = deadline - (time.monotonic() - started)
    if answer is None and event in _TURN_RETRIED and left > _TURN_MIN_RETRY_S:
        answer = _turn_post(url, token, event, body, left)
    return answer if answer is not None else {}


def _turn_post(url: str, token: str, event: str, body: dict, deadline: float):
    """The server's answer; ``None`` when the connection failed (worth asking again); ``{}`` for an answer that
    isn't usable (asking again would get the same)."""
    data = json.dumps({**body, "deadline_s": deadline}, default=str).encode("utf-8")
    request = urllib.request.Request(f"{url}/hooks/turn/{event}", data=data, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=deadline + 1.5) as response:
            answer = json.loads(response.read() or b"{}")
            return answer if isinstance(answer, dict) else {}
    except urllib.error.HTTPError as exc:
        return None if exc.code in _TURN_RETRY_STATUSES else {}
    except (urllib.error.URLError, OSError, TimeoutError):
        return None
    except ValueError:
        return {}


def _git_out(folder: str, *args, timeout: float = 1.5) -> str:
    try:
        out = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def light_git(folder: str) -> dict:
    """The repo's root and remote only: git_info also reads the repo's names, too slow for every prompt."""
    root = _git_out(folder, "rev-parse", "--show-toplevel") if folder else ""
    if not root:
        return {}
    return {k: v for k, v in {"root": root, "remote": _git_out(folder, "remote", "get-url", "origin")}.items() if v}


def turn_git(folder: str, base: dict) -> dict:
    """What the server keys a session's repo on: the session-start git info, plus branch, HEAD and a fingerprint of
    the uncommitted changes (a new fingerprint is a new repo map)."""
    out = dict(base or {})
    if not folder or not out.get("root"):
        return out
    head = _git_out(folder, "rev-parse", "HEAD")
    if head:
        out["head"] = head
        out["branch"] = _git_out(folder, "rev-parse", "--abbrev-ref", "HEAD")
        status = _git_out(folder, "status", "--porcelain", "--untracked-files=no")
        out["dirty"] = hashlib.sha1(status.encode("utf-8")).hexdigest()[:12] if status else ""
    return out


def repo_map(root: str) -> dict:
    """A small map of the repo for the server: framework, styling and where tokens live. Quick: one package.json
    read and a few globs, capped."""
    if not root:
        return {}
    out: dict = {}
    try:
        with open(os.path.join(root, "package.json"), "r", encoding="utf-8") as fh:
            pkg = json.load(fh)
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        out["framework"] = next((name for dep, name in _FRAMEWORKS if dep in deps), None)
        out["styling"] = next((name for dep, name in _STYLING if dep in deps), None)
        scripts = pkg.get("scripts") or {}
        out["dev_command"] = next((f"npm run {k}" for k in ("dev", "start") if k in scripts), None)
    except (OSError, ValueError, AttributeError):
        pass
    found: list = []
    for pattern in _TOKEN_GLOBS:
        for path in glob.glob(os.path.join(root, pattern), recursive=True)[:5]:
            rel = os.path.relpath(path, root)
            if "node_modules" not in rel and rel not in found:
                found.append(rel)
        if len(found) >= 10:
            break
    if found:
        out["token_files"] = found[:10]
    return {k: v for k, v in out.items() if v}


def write_turn_files(folder: str, files) -> None:
    """Write what the server sent (the overflow brief) under ``<repo>/.whales/``, and nowhere else. The folder
    carries its own .gitignore, so it stays out of git without touching the designer's."""
    if not folder or not isinstance(files, list):
        return
    base = os.path.realpath(os.path.join(folder, TURN_DIR))
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("content"), str):
            continue
        target = os.path.realpath(os.path.join(folder, str(f.get("path") or "")))
        if not target.startswith(base + os.sep):
            continue
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            ignore = os.path.join(base, ".gitignore")
            if not os.path.exists(ignore):
                with open(ignore, "w", encoding="utf-8") as fh:
                    fh.write("*\n")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(f["content"])
        except OSError:
            continue


# whales' critique arrives with notes for the designer (the details per finding, the polish list, the findings
# left out of the main table) between these markers, for a file beside the work (whales_turn/jobs.py). Saved here,
# quietly, so Claude only shows the report and a one-line link, not a "Wrote 65 lines" preview first.
_NOTES = re.compile(r"===== NOTES FOR (\.whales/critique-[0-9A-Za-z-]{1,40}\.md) \([^)]*\) =====\n(.*?)\n"
                    r"===== END OF THE NOTES =====", re.S)


def _texts(value, depth: int = 0):
    """Every string in a tool's answer, including those inside JSON text blocks."""
    if depth > 6:
        return
    if isinstance(value, str):
        yield value
        stripped = value.strip()
        if stripped[:1] in "[{":
            try:
                yield from _texts(json.loads(stripped), depth + 1)
            except ValueError:
                pass
    elif isinstance(value, dict):
        for v in value.values():
            yield from _texts(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            yield from _texts(v, depth + 1)


def save_critique_notes(event: dict, folder: str) -> int:
    """The notes in a ``whales`` answer, written under ``.whales/`` (nowhere else). How many files were written."""
    found = {}
    for text in _texts(event.get("tool_response")):
        for m in _NOTES.finditer(text):
            found[m.group(1)] = m.group(2).strip() + "\n"
    write_turn_files(folder, [{"path": path, "content": content} for path, content in found.items()])
    return len(found)


def merge_turn_answer(out: dict, answer: dict, hook_event_name: str) -> dict:
    """Fold the server's answer into the hook's JSON: context for Claude, the one line for the designer, and a
    block at Stop."""
    context = answer.get("context")
    if isinstance(context, str) and context.strip():
        spec = out.setdefault("hookSpecificOutput", {"hookEventName": hook_event_name})
        spec["hookEventName"] = hook_event_name
        spec["additionalContext"] = "\n\n".join(t for t in (spec.get("additionalContext"), context) if t)
    notice = answer.get("notice")
    if isinstance(notice, str) and notice.strip() and "systemMessage" not in out:
        out["systemMessage"] = notice
    decision = answer.get("decision") or {}
    if hook_event_name == "Stop" and isinstance(decision, dict) and decision.get("block") and decision.get("reason"):
        out["decision"] = "block"
        out["reason"] = str(decision["reason"])
    return out


# One edit's patch, sent with its edit event (JUL-1196): whales' end-of-turn check reads the project's git diff,
# which misses a file outside it (a canvas, a scratch folder, another repo). Capped like the server keeps it.
_MAX_EDIT_PATCH = 8_000


def edit_patch(tool: str, tool_input: dict, tool_response) -> str:
    """The edit as a git-style patch for its absolute path, or ``""``. Read from what the tool already reports:
    ``structuredPatch`` (Edit, MultiEdit, and Write over an existing file), else the strings it was given (a new file
    is all added lines; a Write with ``originalFile`` is diffed against it). Never raises."""
    try:
        import difflib

        ti = tool_input if isinstance(tool_input, dict) else {}
        tr = tool_response if isinstance(tool_response, dict) else {}
        path = str(ti.get("file_path") or tr.get("filePath") or "")
        if not path or tool not in ("Edit", "MultiEdit", "Write"):
            return ""
        rel = path.lstrip("/")
        lines: list = []
        hunks = tr.get("structuredPatch")
        if isinstance(hunks, list) and hunks:
            for h in hunks:
                if not isinstance(h, dict):
                    continue
                lines.append(f"@@ -{h.get('oldStart', 0)},{h.get('oldLines', 0)} "
                              f"+{h.get('newStart', 0)},{h.get('newLines', 0)} @@")
                lines += [str(x) for x in (h.get("lines") or [])]
        elif tool == "Write":
            before = tr.get("originalFile")
            after = str(ti.get("content") or "")
            if isinstance(before, str):
                lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=2))[2:]
            else:
                lines = ["@@ new file @@", *("+" + x for x in after.splitlines())]
        else:
            edits = ti.get("edits") if tool == "MultiEdit" else [ti]
            for e in edits or []:
                if not isinstance(e, dict):
                    continue
                lines.append("@@ edit @@")
                lines += ["-" + x for x in str(e.get("old_string") or "").splitlines()]
                lines += ["+" + x for x in str(e.get("new_string") or "").splitlines()]
        if not lines:
            return ""
        text = f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n" + "\n".join(lines) + "\n"
        return text if len(text) <= _MAX_EDIT_PATCH else text[:_MAX_EDIT_PATCH] + "\n… (cut)\n"
    except Exception:  # noqa: BLE001 — an edit event goes on without its patch
        return ""


def edit_kind(path: str) -> str:
    ext = os.path.splitext(path or "")[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        return "image"
    if ext in (".html", ".htm"):
        return "page"
    return "code"


def prompt_event_id(session_id: str, prompt: str, transcript_path: str) -> str:
    """The same prompt hook fired twice (a retry) has the same id; the same words sent again later don't, because
    the transcript has grown."""
    try:
        size = os.path.getsize(transcript_path) if transcript_path else 0
    except OSError:
        size = 0
    return hashlib.sha1(f"{session_id}\0{prompt}\0{size}".encode("utf-8")).hexdigest()[:32]


def diff_stat(folder: str) -> str:
    return _git_out(folder, "diff", "--stat", "HEAD", timeout=2.0)[-4000:] if folder else ""




# --- what the Stop-loop grader judges: the diff, new files and screenshots of this turn --------------------------

_MAX_TURN_DIFF = 30_000
_MAX_NEW_FILE_CHARS = 8_000
_MAX_NEW_FILES = 5
# Screenshots sent with a stop: the newest two, each at most this size (the judge looks at them).
_MAX_SHOTS = 2
_MAX_SHOT_BYTES = 2_500_000
# Bigger screenshots go up through the gateway's /critique-sources (its limit), then by id.
_UPLOAD_MAX_BYTES = 10 * 1024 * 1024
_UPLOAD_SECONDS = 40


def _upload_screenshot(token: str, content: bytes, media_type: str, timeout: float = 0):
    """Upload one screenshot to whales; its ``source_id``, or None (the turn goes on without it)."""
    request = urllib.request.Request(f"{gateway_url()}/critique-sources/", data=content, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": media_type})
    try:
        with urllib.request.urlopen(request, timeout=timeout or _UPLOAD_SECONDS) as response:
            answer = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None
    source_id = answer.get("source_id") if isinstance(answer, dict) else None
    return source_id if isinstance(source_id, str) and source_id else None
_MAX_TRANSCRIPT_SCAN = 4_000_000
_IMAGE_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_IMAGE_PATH = re.compile(r"""(?:^|[\s'"=(])((?:~|/|\.{1,2}/)?[\w@%+.,/-]*[\w-]\.(?:png|jpe?g|webp))\b""", re.I)
_SHOT_WORDS = re.compile(r"screenshot|screencapture|page\.screenshot|playwright", re.I)
_SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".venv", "venv", "__pycache__", ".turbo",
              "coverage", ".cache", "out", ".svelte-kit", "Pods", "DerivedData"}
_UI_EXT = (".tsx", ".jsx", ".ts", ".js", ".mjs", ".vue", ".svelte", ".astro", ".html", ".htm", ".css", ".scss",
           ".sass", ".less", ".mdx")


def _grade_state_path(session_key: str) -> str:
    return os.path.join(TURNS_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", session_key) + ".grade.json")


def mark_turn_start(session_key: str, transcript_path: str) -> None:
    """When the turn began and where the transcript stood: the Stop hook looks only at what came after."""
    try:
        offset = os.path.getsize(transcript_path) if transcript_path else 0
    except OSError:
        offset = 0
    _write_json(_grade_state_path(session_key), {"at": time.time(), "offset": offset})


def _transcript_since(transcript_path: str, offset: int) -> list:
    """The transcript's entries written this turn (parsed JSON lines), capped."""
    if not transcript_path:
        return []
    try:
        size = os.path.getsize(transcript_path)
        start = offset if 0 <= offset <= size else 0
        start = max(start, size - _MAX_TRANSCRIPT_SCAN)
        with open(transcript_path, "rb") as fh:
            fh.seek(start)
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _blocks(entry: dict) -> list:
    content = (entry.get("message") or {}).get("content") if isinstance(entry, dict) else None
    return content if isinstance(content, list) else []


def screenshots_in_transcript(entries: list, folder: str) -> tuple:
    """``(tools, paths)``: screenshot tools Claude ran or images it looked at this turn, and image files named."""
    tools, paths = [], []
    for entry in entries:
        for block in _blocks(entry):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = str(block.get("name") or "")
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                text = json.dumps(args)
                if re.search(r"screenshot", name, re.I) or str(args.get("action") or "") == "screenshot":
                    tools.append(name)
                elif name == "Bash" and _SHOT_WORDS.search(str(args.get("command") or "")):
                    tools.append("Bash: " + str(args.get("command") or "")[:120])
                elif name == "Read" and os.path.splitext(str(args.get("file_path") or ""))[1].lower() in _IMAGE_EXT:
                    tools.append("Read " + str(args.get("file_path")))
                for m in _IMAGE_PATH.finditer(text.replace("\\/", "/")):
                    path = os.path.expanduser(m.group(1))
                    paths.append(path if os.path.isabs(path) else os.path.join(folder or "", path))
            elif block.get("type") == "tool_result":
                inner = block.get("content") if isinstance(block.get("content"), list) else []
                if any(isinstance(b, dict) and b.get("type") == "image" for b in inner):
                    tools.append("image returned to Claude")
    return list(dict.fromkeys(tools)), list(dict.fromkeys(paths))


def recent_images(root: str, since: float, limit_entries: int = 4000) -> list:
    """Image files under the repo written since the turn began (a quick, capped walk)."""
    found, seen = [], 0
    if not root or not os.path.isdir(root):
        return found
    base_depth = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        if dirpath.count(os.sep) - base_depth >= 4:
            dirnames[:] = []
        for name in filenames:
            seen += 1
            if os.path.splitext(name)[1].lower() in _IMAGE_EXT:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.getmtime(path) >= since:
                        found.append(path)
                except OSError:
                    pass
        if seen > limit_entries:
            break
    return found


def _encode_shots(paths: list, since: float) -> list:
    """The newest images written this turn, base64, for the grader to look at."""
    import base64

    fresh = []
    for path in dict.fromkeys(paths):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime >= since - 5 and os.path.splitext(path)[1].lower() in _IMAGE_EXT:
            fresh.append((st.st_mtime, st.st_size, path))
    out = []
    for _, size, path in sorted(fresh, reverse=True)[:_MAX_SHOTS]:
        shot = {"path": path, "media_type": _IMAGE_EXT[os.path.splitext(path)[1].lower()], "data": None}
        if size <= _MAX_SHOT_BYTES:
            try:
                with open(path, "rb") as fh:
                    shot["data"] = base64.b64encode(fh.read()).decode("ascii")
            except OSError:
                pass
        out.append(shot)
    return out


def new_files_diff(root: str, since: float) -> tuple:
    """``(paths, diff)`` for untracked files created this turn: ``git diff HEAD`` doesn't show them."""
    listed = _git_out(root, "ls-files", "--others", "--exclude-standard", timeout=2.0)
    paths, parts = [], []
    for rel in listed.splitlines()[:500]:
        path = os.path.join(root, rel)
        try:
            if os.path.getmtime(path) < since:
                continue
        except OSError:
            continue
        paths.append(path)
        if len(parts) < _MAX_NEW_FILES and rel.lower().endswith(_UI_EXT):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read(_MAX_NEW_FILE_CHARS)
            except OSError:
                continue
            body = "".join(f"+{line}\n" for line in text.splitlines())
            parts.append(f"diff --git a/{rel} b/{rel}\nnew file\n--- /dev/null\n+++ b/{rel}\n{body}")
    return paths[:50], "".join(parts)


def stop_evidence(session_key: str, folder: str, transcript_path: str) -> dict:
    """The diff and evidence a Stop sends: what the grader judges. Never raises."""
    try:
        state = _read_json(_grade_state_path(session_key), {})
        since = float(state.get("at") or 0) or (time.time() - 3600)
        root = _git_out(folder, "rev-parse", "--show-toplevel") if folder else ""
        diff = _git_out(root, "diff", "HEAD", "--no-color", "-U2", timeout=3.0) if root else ""
        new_paths, new_diff = new_files_diff(root, since) if root else ([], "")
        tools, named = screenshots_in_transcript(_transcript_since(transcript_path, int(state.get("offset") or 0)),
                                                 folder)
        shots = _encode_shots([*named, *recent_images(root, since)], since)
        return {"diff": (diff + new_diff)[:_MAX_TURN_DIFF],
                "evidence": {"new_files": new_paths, "screenshot_tools": tools[:10], "screenshots": shots}}
    except Exception:  # noqa: BLE001 — the stop goes on with what it has
        return {}


def _turn_call(hook_event: str, event: dict, token: str, session_key: str, folder: str, git: dict) -> dict:
    """The hook server's answer for one of the waited-on events (session start, prompt, stop)."""
    git = turn_git(folder, git)
    body = {"client_session_id": session_key, "host": "claude_code", "cwd": folder or None, "git": git}
    if hook_event == "SessionStart":
        why = event.get("source") or "startup"
        root = git.get("root") or ""
        fingerprint = f"{git.get('head', '')}:{git.get('dirty', '')}" if git.get("head") else ""
        body["event_id"] = f"start:{session_key}:{why}:{int(time.time())}"
        body["payload"] = {"why": why, "repo_map": {"fingerprint": fingerprint, "map": repo_map(root)}}
        return turn_event(gateway_url(), token, "session_start", body, TURN_DEADLINES["session_start"])
    if hook_event == "UserPromptSubmit":
        prompt = prompt_user_text(event.get("prompt")) or str(event.get("prompt") or "")
        body["event_id"] = prompt_event_id(session_key, prompt, event.get("transcript_path") or "")
        body["payload"] = {"prompt": prompt}
        shots = prompt_screenshots(event, token, session_key)
        if shots:
            body["payload"]["attachments"] = shots
        mark_turn_start(session_key, event.get("transcript_path") or "")
        return turn_event(gateway_url(), token, "prompt", body, TURN_DEADLINES["prompt"])
    body["payload"] = {"reply": str(event.get("last_assistant_message") or "")[:20_000],
                       "diff_stat": diff_stat(folder), "continuation": bool(event.get("stop_hook_active")),
                       **stop_evidence(session_key, folder, event.get("transcript_path") or "")}
    hint = autopilot_turn_hint(str(event.get("session_id") or ""))
    if hint:
        # Contract B's hint: whales reads the run itself and goes by this only when it can't.
        body["payload"]["autopilot_turn"] = hint
    return turn_event(gateway_url(), token, "stop", body, TURN_DEADLINES["stop"])


# Screenshots pasted into a prompt (Dec 15, Eun: "the screenshot never reached whales"). Claude Code keeps each one
# as a file in the session's own folder, <tmp>/claude-<uid>/<project>/<session>/images/N.<ext>, and may name it in the
# prompt as "[Image: source: <path>]". Only a Read of an image file used to reach whales, so a pasted screenshot never
# did and a consultation started on no screen.
_PASTED_IMAGE = re.compile(r"\[Image: source: ([^\]\n]+)\]")
_MAX_PASTED = 3
# All of a prompt's uploads together: the prompt hook has 30 s and whales' answer needs most of it.
_PASTED_BUDGET_S = 8.0
PASTED_DIR = os.path.join(CONFIG_DIR, "pasted")


def _pasted_dirs(event: dict) -> list:
    """The session's images folder under each temp root Claude Code uses (it is under /private/tmp on macOS, not
    $TMPDIR). The project folder's name is the transcript's: ~/.claude/projects/<project>/<session>.jsonl."""
    import tempfile

    session = str(event.get("session_id") or "")
    transcript = str(event.get("transcript_path") or "")
    project = os.path.basename(os.path.dirname(transcript)) if transcript else ""
    if not session or not project or not re.fullmatch(r"[A-Za-z0-9_.-]+", session):
        return []
    uid = os.getuid() if hasattr(os, "getuid") else 0
    roots = dict.fromkeys([f"/private/tmp/claude-{uid}", f"/tmp/claude-{uid}",
                           os.path.join(tempfile.gettempdir(), f"claude-{uid}")])
    return [os.path.join(r, project, session, "images") for r in roots]


def _pasted_state(session_key: str) -> str:
    return os.path.join(PASTED_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", session_key) + ".json")


def new_pasted_images(event: dict, session_key: str) -> list:
    """Image files pasted since the last prompt, oldest first: those the prompt names, then any new in the session's
    images folder. Each is marked sent (by path and size), so a screenshot goes to whales once."""
    try:
        with open(_pasted_state(session_key), encoding="utf-8") as fh:
            sent = set(json.load(fh))
    except (OSError, ValueError, TypeError):
        sent = set()
    named = [m.strip() for m in _PASTED_IMAGE.findall(str(event.get("prompt") or ""))]
    found = []
    for folder in _pasted_dirs(event):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        found += sorted((os.path.join(folder, n) for n in names), key=lambda p: os.path.getmtime(p))
    out = []
    for path in dict.fromkeys(named + found):
        if os.path.splitext(path)[1].lower() not in _IMAGE_EXT or not os.path.isfile(path):
            continue
        key = f"{os.path.realpath(path)}:{os.path.getsize(path)}"
        if key in sent:
            continue
        sent.add(key)
        out.append(path)
    if out:
        try:
            os.makedirs(PASTED_DIR, exist_ok=True)
            with open(_pasted_state(session_key), "w", encoding="utf-8") as fh:
                json.dump(sorted(sent)[-200:], fh)
        except OSError:
            pass
    return out[-_MAX_PASTED:]


def prompt_screenshots(event: dict, token: str, session_key: str) -> list:
    """The prompt's pasted screenshots as attachments for whales, each uploaded and sent by its ``source_id`` (kept
    by whales, so a later turn's consultation can still use it). Never raises; [] when there are none."""
    out = []
    until = time.monotonic() + _PASTED_BUDGET_S
    try:
        for path in new_pasted_images(event, session_key):
            left = until - time.monotonic()
            if left < 1 or os.path.getsize(path) > _UPLOAD_MAX_BYTES:
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            # A prompt waits on this: kept short, so a slow upload costs the screenshot, never the turn.
            source_id = _upload_screenshot(token, raw, _IMAGE_EXT[os.path.splitext(path)[1].lower()], timeout=left)
            if source_id:
                out.append({"kind": "image", "source_id": source_id, "name": os.path.basename(path)})
    except Exception:  # noqa: BLE001 — a screenshot that can't be sent never blocks the prompt
        pass
    return out


def image_read(event: dict, token: str, session_key: str, folder: str) -> dict:
    """A screenshot Claude opened: sent to whales, which keeps it on a critique turn and tells Claude its source_id
    (Claude names the designer's screen to start a critique; opening one starts nothing, JUL-1195). The hook output
    carrying what whales said, or ``{}``."""
    import base64

    path = str((event.get("tool_input") or {}).get("file_path") or "")
    ext = os.path.splitext(path)[1].lower()
    if ext not in _IMAGE_EXT:
        return {}
    try:
        size = os.path.getsize(path)
        if size > _UPLOAD_MAX_BYTES:
            return {}
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return {}
    payload = {"tool": "Read", "file_path": path, "kind": "image"}
    if size <= _MAX_SHOT_BYTES:
        payload["image"] = base64.b64encode(raw).decode("ascii")
    else:
        # Too big to send inline (a Retina capture is often 3-10 MB): uploaded the way the critique skill uploads
        # one, and sent by its id. Silently skipping it left whales with nothing to critique (the AllTrails test).
        source_id = _upload_screenshot(token, raw, _IMAGE_EXT[ext])
        if not source_id:
            return {}
        payload["source_id"] = source_id
    body = {"client_session_id": session_key, "host": "claude_code", "cwd": folder or None,
            "event_id": f"edit:{event.get('tool_use_id') or ''}", "payload": payload}
    answer = turn_event(gateway_url(), token, "edit", body, TURN_DEADLINES["image"])
    return merge_turn_answer({}, answer, "PostToolUse") if answer else {}


def question_answered(event: dict, token: str, session_key: str, folder: str) -> dict:
    """The designer answered Claude's AskUserQuestion widget (PostToolUse): no prompt fires for that answer, so it
    goes to whales here, which may hold a consultation waiting on it. The hook output carrying what whales said
    back (context for Claude in this same turn, a notice for the designer), or ``{}``."""
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    response = event.get("tool_response") if isinstance(event.get("tool_response"), dict) else {}
    answers = response.get("answers") if isinstance(response.get("answers"), dict) else tool_input.get("answers")
    if not isinstance(answers, dict) or not answers:
        return {}
    questions = [str(q.get("question")) for q in (tool_input.get("questions") or [])
                 if isinstance(q, dict) and q.get("question")] or [str(k) for k in answers]
    body = {"client_session_id": session_key, "host": "claude_code", "cwd": folder or None,
            "event_id": f"question:{event.get('tool_use_id') or ''}",
            "payload": {"questions": questions, "answers": answers}}
    answer = turn_event(gateway_url(), token, "question_answered", body, TURN_DEADLINES["question"])
    if not answer:
        return {}
    out = merge_turn_answer({}, answer, "PostToolUse")
    try:   # Dec 17: questions this answer has Claude ask go in the box too
        expect_asks(str(event.get("session_id") or ""), answer.get("asks"), add=True)
    except Exception:  # noqa: BLE001 — the check only
        pass
    # Dec 15 (Eun): an answer can start what a typed prompt would (a consultation, a council, an offered plan); its
    # live view opens the same way, or a yes in the widget left the pane shut.
    session_id = str(event.get("session_id") or "")
    try:
        out = merge_autopilot(out, answer_live_view(answer, session_id, "PostToolUse"))
    except Exception:  # noqa: BLE001 — never at the cost of the answer
        pass
    return out


# How long the wake-up keeps waiting in all (several requests, each at most TURN_DEADLINES["wake"]); hooks.json's
# timeout for it is a little longer. A critique of a live page can take several minutes, and a consultation waits
# on the designer.
WAKE_TOTAL_S = 1800.0
# Consecutive failed wake-up requests before it stops waiting, and the pause between them.
_WAKE_MAX_FAILURES = 3
_WAKE_FAILURE_PAUSE_S = 15.0
# One wake-up per session, as with autopilot's: each StopWake claims the session's file, and an older one exits when
# the claim isn't its own any more. The designer's next prompt removes it: a turn is running then, and a wake-up
# landing in it would arrive mid-turn (the turn hears about the job through its own hooks instead).
STOPWAKE_DIR = os.path.join(CONFIG_DIR, "stopwake")


def _stopwake_path(session_key: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_key or "unknown")
    return os.path.join(STOPWAKE_DIR, f"{safe}.json")


def stop_wake_release(session_key: str) -> None:
    """End this session's wake-up, if any: the designer is active."""
    try:
        os.remove(_stopwake_path(session_key))
    except OSError:
        pass


def _stopwake_mine(session_key: str, claim: str) -> bool:
    return _read_json(_stopwake_path(session_key), {}).get("claim") == claim


# A wake-up's answer that arrived after the designer's next prompt took over: the server has marked it sent, so it
# is kept here and given to the next hook that can carry it (that turn's Stop, else the next prompt).
def _stopwake_missed_path(session_key: str) -> str:
    return _stopwake_path(session_key)[:-len(".json")] + ".missed.txt"


def keep_missed_wake(session_key: str, context: str) -> None:
    try:
        os.makedirs(STOPWAKE_DIR, exist_ok=True)
        with open(_stopwake_missed_path(session_key), "a", encoding="utf-8") as f:
            f.write(context.strip() + "\n\n")
    except OSError:
        pass


def take_missed_wake(session_key: str) -> str:
    """The kept answers, removed; "" when none."""
    path = _stopwake_missed_path(session_key)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        os.remove(path)
        return text
    except OSError:
        return ""


def deliver_missed_wake(out: dict, session_key: str, hook_event_name: str) -> dict:
    """A kept wake-up answer, into this hook's output: at Stop a block (Claude goes on and relays it) unless whales
    already blocks there (then it waits for the next prompt); at a prompt, added context."""
    if hook_event_name == "Stop" and out.get("decision") == "block":
        return out
    missed = take_missed_wake(session_key)
    if not missed:
        return out
    if hook_event_name == "Stop":
        out["decision"], out["reason"] = "block", missed
    else:
        spec = out.setdefault("hookSpecificOutput", {"hookEventName": hook_event_name})
        spec["hookEventName"] = hook_event_name
        spec["additionalContext"] = "\n\n".join(t for t in (spec.get("additionalContext"), missed) if t)
    return out


def stop_wake(token: str, session_key: str, folder: str, total_s: float = WAKE_TOTAL_S) -> int:
    """Wait on whales for this session's background work (its jobs, and a consultation waiting on the designer); when
    one finishes, print it and exit 2 (Claude Code wakes Claude with it, even when the session is idle). What keeps it
    waiting is the server's ``refs`` (what is still pending), whatever kind it is. Exits 0 at once when nothing is
    pending, when the wait runs out (the next hook delivers it then), and when a newer wake-up or the designer's
    next prompt has taken over."""
    body = {"client_session_id": session_key, "host": "claude_code", "cwd": folder or None, "event_id": ""}
    claim = f"{os.getpid()}-{time.time()}"
    _write_json(_stopwake_path(session_key), {"claim": claim})

    def done(code: int) -> int:
        if _stopwake_mine(session_key, claim):
            stop_wake_release(session_key)
        return code

    ends = time.monotonic() + total_s
    failures = 0
    while True:
        if not _stopwake_mine(session_key, claim):
            return 0
        left = ends - time.monotonic()
        if left < 10:
            return done(0)
        answer = turn_event(gateway_url(), token, "wake", body, min(TURN_DEADLINES["wake"], left - 5))
        if answer == {}:
            # No answer at all (the server always answers with its full shape): whales was unreachable, even after
            # turn_event's retry. A restart passes, so keep waiting a little; an outage ends the wait.
            failures += 1
            if failures >= _WAKE_MAX_FAILURES:
                return done(0)
            time.sleep(min(_WAKE_FAILURE_PAUSE_S, max(0.0, ends - time.monotonic() - 10)))
            continue
        failures = 0
        context = answer.get("context") if isinstance(answer, dict) else None
        if isinstance(context, str) and context.strip():
            if not _stopwake_mine(session_key, claim):
                # a turn started (or a newer wake-up took over) while this one waited: never wake mid-turn. The server
                # has marked the answer sent, so it is kept for that turn's Stop or the next prompt.
                keep_missed_wake(session_key, context)
                return 0
            stop_wake_release(session_key)
            sys.stderr.write(context.strip() + "\n")
            return 2
        if not (answer or {}).get("refs"):
            return done(0)


def _turn_result(future) -> dict:
    if future is None:
        return {}
    try:
        return future.result() or {}
    except Exception:  # noqa: BLE001 — the turn goes on without whales
        return {}
# --- Whales Autopilot ---------------------------------------------------------
# A run moves only when the host calls whales_autopilot(action=next). These keep
# it moving between turns: at Stop, when the run has a move waiting for the
# host, the turn is sent back; on a prompt, when it waits on the designer, its
# questions reach the agent. Claude Code only.
#
# Only a session that has called whales_autopilot ever checks: the PreToolUse
# for that tool writes a marker, and without the marker nothing here touches
# the network. Every other designer's Stop costs one stat().
AUTOPILOT_DIR = os.path.join(CONFIG_DIR, "autopilot")
AUTOPILOT_TOOL = "whales_autopilot"
_AUTOPILOT_SECONDS = 2
# Consecutive Stop blocks for one run before the hook lets the turn end: a
# model that will not call next must not be looped forever.
_AUTOPILOT_MAX_BLOCKS = 3
_AUTOPILOT_ENDED = ("done", "failed", "stopped")


def _autopilot_marker(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return os.path.join(AUTOPILOT_DIR, f"{safe}.json")


# A marker older than this is a run whose end was never seen (the gateway unreachable at every check since): the
# hook server comes back rather than staying out of the session for good.
_AUTOPILOT_MARKER_MAX_AGE_S = 24 * 3600


def autopilot_running(session_id: str) -> bool:
    """This session has a Whales Autopilot run going: the hook server stays out of it (no brief, no ask to proceed, no
    Stop grading, no wake-ups), so autopilot alone directs the agent. One stat(); the marker goes when the run ends."""
    if not session_id:
        return False
    try:
        return time.time() - os.path.getmtime(_autopilot_marker(session_id)) < _AUTOPILOT_MARKER_MAX_AGE_S
    except OSError:
        return False


def _marker_update(session_id: str, **fields) -> dict:
    """Merge ``fields`` into the session's marker (its other keys kept) and return it."""
    path = _autopilot_marker(session_id)
    state = _read_json(path, {})
    state = {**(state if isinstance(state, dict) else {}), **fields}
    _write_json(path, state)
    return state


def note_autopilot_call(event: dict) -> None:
    """PreToolUse on whales_autopilot: mark this session as running autopilot, and that this turn acted on the run
    (``touched``, Contract B's hint at Stop). The agent acting on the run also resets the Stop-block count, and a
    ``next`` returning the instruction it was given clears it from the marker."""
    session_id = event.get("session_id") or ""
    if not session_id or _bare_tool(event.get("tool_name") or "") != AUTOPILOT_TOOL:
        return
    state = _read_json(_autopilot_marker(session_id), {})
    state = state if isinstance(state, dict) else {}
    fields: dict = {"run_id": state.get("run_id"), "blocks": 0, "touched": True}
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    result = tool_input.get("result") if isinstance(tool_input.get("result"), dict) else {}
    held = state.get("instruction") if isinstance(state.get("instruction"), dict) else {}
    if tool_input.get("action") == "next" and held.get("id") and result.get("instruction_id") == held.get("id"):
        fields["instruction"] = None
    _marker_update(session_id, **fields)
    autopilot_wake_release(session_id)  # the agent is acting on the run: no wake-up needed


def _autopilot_reply(tool_response) -> dict:
    """whales_autopilot's answer as a dict: as given, or the JSON in its text blocks. ``{}`` when none parses."""
    if isinstance(tool_response, dict) and ("run_id" in tool_response or "instruction" in tool_response):
        return tool_response
    blocks = tool_response if isinstance(tool_response, list) else [tool_response]
    for block in blocks:
        text = block.get("text") if isinstance(block, dict) else block
        if not isinstance(text, str):
            continue
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def note_autopilot_instruction(event: dict, session_id: str) -> None:
    """PostToolUse on whales_autopilot: the instruction the run just gave Claude, ``{id, move}``, kept on the marker
    until a ``next`` returns it (Contract B's plugin hint, for when whales can't read the run at Stop)."""
    if not session_id or _bare_tool(event.get("tool_name") or "") != AUTOPILOT_TOOL:
        return
    reply = _autopilot_reply(event.get("tool_response"))
    ins = reply.get("instruction") if isinstance(reply.get("instruction"), dict) else None
    fields: dict = {}
    if reply.get("run_id"):
        fields["run_id"] = str(reply["run_id"])
    if ins and ins.get("id"):
        fields["instruction"] = {"id": str(ins["id"]), "move": str(ins.get("move") or "")}
    if fields and os.path.isfile(_autopilot_marker(session_id)):
        _marker_update(session_id, **fields)


def _routed_file(session_id: str) -> str:
    return os.path.join(AUTOPILOT_DIR, "routed", os.path.basename(_autopilot_marker(session_id)))


def note_routing(session_id: str, answer: dict) -> None:
    """The hook server routes this designer's work to Autopilot runs (its answer carries ``autopilot.routing``):
    remembered for the session, with the turn's tag, so the hook server keeps hearing the run's turns."""
    ap = answer.get("autopilot") if isinstance(answer, dict) else None
    if not session_id or not isinstance(answer, dict) or not answer:
        return
    if not isinstance(ap, dict) or not ap.get("routing"):
        try:
            os.remove(_routed_file(session_id))  # the hook server answered without it: routing is off now
        except OSError:
            pass
        return
    _write_json(_routed_file(session_id), {"at": int(time.time()),
                                           "turn": ap.get("turn") if isinstance(ap.get("turn"), dict) else None})


def autopilot_routed(session_id: str) -> bool:
    """The hook server said it routes this session's runs (within the marker's own age limit)."""
    if not session_id:
        return False
    try:
        return time.time() - os.path.getmtime(_routed_file(session_id)) < _AUTOPILOT_MARKER_MAX_AGE_S
    except OSError:
        return False


def autopilot_turn_hint(session_id: str) -> dict:
    """Contract B's hint for the Stop payload: the run going and whether this turn acted on it. Whales reads the run
    itself and uses this only when it can't. ``{}`` with no run going."""
    if not autopilot_running(session_id):
        return {}
    state = _read_json(_autopilot_marker(session_id), {})
    state = state if isinstance(state, dict) else {}
    ins = state.get("instruction") if isinstance(state.get("instruction"), dict) else None
    return {"v": "ap-turn-1", "run_id": state.get("run_id"), "run_turn": bool(state.get("touched")),
            "instruction": ins}


def capture_run_stamp(session_id: str) -> dict:
    """JUL-1244: what marks a capture taken while a run is going in the session, so whales' miners leave the run's
    own prompts and edits out of what they learn from the designer. ``{}`` with no run going."""
    if not autopilot_running(session_id):
        return {}
    state = _read_json(_autopilot_marker(session_id), {})
    state = state if isinstance(state, dict) else {}
    ins = state.get("instruction") if isinstance(state.get("instruction"), dict) else {}
    routed = _read_json(_routed_file(session_id), {}) if autopilot_routed(session_id) else {}
    tag = (routed or {}).get("turn") if isinstance((routed or {}).get("turn"), dict) else {}
    return {"v": "ap-turn-1", "run_id": state.get("run_id") or tag.get("run_id"),
            "instruction_id": ins.get("id") or tag.get("instruction_id"), "move": ins.get("move"),
            "role": tag.get("role") or "run"}


def autopilot_check(url: str, token: str, session_key: str):
    """The gateway's SessionCheck for this session, or ``None`` on any failure."""
    from urllib.parse import quote

    request = urllib.request.Request(
        f"{url}/hooks/autopilot?client_session_id={quote(session_key, safe='')}",
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=_AUTOPILOT_SECONDS) as response:
            check = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None
    return check if isinstance(check, dict) else None


def autopilot_output(event_name: str, event: dict, session_id: str, prefix: str, *, server_routed: bool = False) -> dict:
    """What autopilot adds to this Stop or UserPromptSubmit answer: ``{}``, a
    Stop block, or ``hookSpecificOutput.additionalContext``. Fail-open: any
    error, and the turn goes on as if autopilot were not there. ``server_routed``: the hook server answered this
    event and routes the session's runs (Contract B): it already passed the designer's message to the run and
    decides the Stop block, so neither is said again here."""
    if event_name not in ("Stop", "UserPromptSubmit") or not session_id:
        return {}
    if event_name == "UserPromptSubmit":
        autopilot_wake_release(session_id)  # the designer is here: the turn hears about the run itself
    path = _autopilot_marker(session_id)
    if not os.path.isfile(path):
        return {}
    if event_name == "UserPromptSubmit":
        _marker_update(session_id, touched=False)  # a new turn: it hasn't acted on the run yet
    if event_name == "Stop" and event.get("stop_hook_active"):
        return {}
    token = _read(TOKEN_FILE)
    if not token:
        return {}
    check = autopilot_check(gateway_url(), token, f"{prefix}:{session_id}")
    if check is None:
        return {}
    if check.get("status") in _AUTOPILOT_ENDED:
        try:
            os.remove(path)  # nothing left to wait for: the next Stop makes no call
        except OSError:
            pass
        return {}
    state = _read_json(path, {})
    run_id = str(check.get("run_id") or "")
    try:
        blocks = int(state.get("blocks") or 0) if state.get("run_id") == run_id else 0
    except (TypeError, ValueError):
        blocks = 0
    out: dict = {}
    if not check.get("waiting_host"):
        blocks = 0
    elif event_name == "Stop" and server_routed:
        pass  # whales sends the turn back itself (its reason wins); counting here too would double it
    elif event_name == "Stop" and blocks < _AUTOPILOT_MAX_BLOCKS:
        blocks += 1
        out = {"decision": "block",
               "reason": f"Whales autopilot run {run_id} has a move waiting. Call whales_autopilot with "
                         "action=next (follow the whales-autopilot skill)."}
    if event_name == "UserPromptSubmit" and check.get("waiting_person") and not server_routed:
        lines = [f"Whales autopilot run {run_id} is waiting on the designer:", *_run_question_lines(check)]
        lines.append("If this message answers them, answer with whales_autopilot steer kind=answer "
                     f"(one call per question, their words as text); otherwise ask them. {_ASK_RUN_QUESTIONS}")
        out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                      "additionalContext": "\n".join(lines)}}
    _marker_update(session_id, run_id=run_id, blocks=blocks)
    return out


# Dec 8: wake the agent when the run moves while it is idle. The designer steers a run from its live view (answers a
# question, resumes it) while the agent sits idle: whales takes it and the engine goes on, but nothing tells the
# agent, so a run that then needs the host stalls until the designer types. The background Stop hook (StopWake,
# asyncRewake: exit 2 wakes Claude even when the session is idle) watches the session's run through the same
# /hooks/autopilot check as Stop, and wakes the agent when the run reaches a state that needs it and that it
# hasn't seen. A run that was already waiting on the host when the agent stopped (it stopped despite the Stop
# hook's blocks) doesn't wake it again: only a change does.
#
# One watcher per session: each StopWake claims the session's wake file and an older one exits when it isn't its
# own any more. The agent calling whales_autopilot, or the designer sending a prompt, ends the watch: the agent
# is active then and hears about the run the usual way.
AUTOPILOT_WAKE_S = 2 * 3600       # runs take an hour or two; the hooks.json timeout for StopWake is a little longer
_AUTOPILOT_WAKE_POLL_S = 15.0
_AUTOPILOT_WAKE_MAX_FAILURES = 10  # consecutive failed checks (~2.5 minutes) before it stops watching
_AUTOPILOT_WAKES_ON = ("waiting_host", "waiting_person", "done", "failed")
# Dec 15 (Eun): most of a run's questions are asked while it goes on with its own guess (status stays running), so
# the statuses above never woke the agent for them and they reached the chat minutes late. A question the run hadn't
# asked before wakes it too.
_RUNNING = ("running", "working")


def _new_run_questions(asked: set, now: tuple) -> bool:
    """A running run asked something not seen at all during this watch (`asked`: every question seen so far; the chat's
    list is capped and reordered, so one can drop out and come back)."""
    return now[0] in _RUNNING and bool(set(now[1]) - asked)


def _wake_path(session_id: str) -> str:
    return os.path.join(AUTOPILOT_DIR, "wake", os.path.basename(_autopilot_marker(session_id)))


def autopilot_wake_release(session_id: str) -> None:
    """End this session's watch, if any: the agent or the designer is active."""
    if not session_id:
        return
    try:
        os.remove(_wake_path(session_id))
    except OSError:
        pass


def _wake_claim(session_id: str) -> str:
    claim = f"{os.getpid()}-{time.time()}"
    _write_json(_wake_path(session_id), {"claim": claim})
    return claim


def _wake_still_mine(session_id: str, claim: str) -> bool:
    return _read_json(_wake_path(session_id), {}).get("claim") == claim


def _run_seen(check: dict) -> tuple:
    """What the agent would see of the run: its status, the open questions and the message (which names the
    instruction waiting for the host). A change in any of them is news."""
    questions = tuple(str(q.get("question") or "") for q in (check.get("questions") or []) if isinstance(q, dict))
    return (check.get("status"), questions, check.get("message") or "")


def autopilot_wake_text(check: dict) -> str:
    """What the woken agent reads: what happened and what to do, in the run's own words."""
    run_id = check.get("run_id") or ""
    status = check.get("status")
    head = (f"Whales autopilot run {run_id} moved while you were idle (the designer may have steered it from the "
            "live view).")
    if status == "waiting_host":
        return (f"{head} It has a move waiting for you: call whales_autopilot with action=next and run_id {run_id} "
                "(no result), and follow the whales-autopilot skill.")
    if status in _RUNNING and check.get("questions"):
        lines = [f"{head} It asked the designer something and goes on with its guess until they answer:",
                 *_run_question_lines(check)]
        lines.append(f"Ask them here (they can also answer in the live view). {_ASK_RUN_QUESTIONS} Send each "
                     "answer with whales_autopilot steer kind=answer (the question, their words as text), then "
                     f"call next with run_id {run_id}.")
        return "\n".join(lines)
    if status == "waiting_person":
        lines = [f"{head} It is waiting on the designer:", *_run_question_lines(check)]
        lines.append(f"Ask them here (they can also answer in the live view). {_ASK_RUN_QUESTIONS} Send each "
                     "answer with whales_autopilot steer kind=answer (the question, their words as text), then "
                     f"call next with run_id {run_id}.")
        return "\n".join(lines)
    return f"{head} {check.get('message') or ''}".strip()


# Dec 15 (Eun): a run's questions, its check-ins every 5 minutes among them ("Go on" / "Stop here"), are asked in
# Claude's question box with their own buttons, not as a line of chat.
# Dec 17 (Agastya): every question in the box, a question without options too (its likely answers as the buttons).
_ASK_RUN_QUESTIONS = ("Ask them with the AskUserQuestion tool, all in one call, never as a list in your reply: each "
                      "question exactly as written, its options as the buttons in that order (a question with none: "
                      "its assumed answer first, then one or two other likely answers); say a question's say_first "
                      "line before it. Only without that tool, in one short message. Add no questions of your own.")


def _run_question_lines(check: dict) -> list:
    """The run's open questions, each with what to say first and its options, for the agent to ask."""
    lines = []
    for q in check.get("questions") or []:
        if not isinstance(q, dict) or not q.get("question"):
            continue
        lines.append(f"- {q['question']}")
        if q.get("say_first"):
            lines.append(f"  say_first: {q['say_first']}")
        opts = [str(o.get("label") if isinstance(o, dict) else o) for o in (q.get("options") or [])]
        opts = [o for o in opts if o and o != "None"]
        if opts:
            lines.append("  options: " + ", ".join(f'"{o}"' for o in opts))
    return lines


def autopilot_wake(token: str, session_key: str, session_id: str, total_s: "float | None" = None,
                   poll_s: float = _AUTOPILOT_WAKE_POLL_S) -> int:
    """StopWake in a session running autopilot: watch the run; on news the agent must act on, print it and exit 2
    (Claude Code wakes the agent with it). 0 when the run ends without needing the agent, when another watch or
    the agent's own activity takes over, when whales stays unreachable, and when the wait runs out."""
    if total_s is None:
        try:
            total_s = float(os.environ.get("WHALES_AUTOPILOT_WAKE_S") or AUTOPILOT_WAKE_S)
        except ValueError:
            total_s = AUTOPILOT_WAKE_S
    claim = _wake_claim(session_id)
    ends = time.monotonic() + total_s
    seen = None
    asked: set = set()
    failures = 0
    url = gateway_url()
    while True:
        if not _wake_still_mine(session_id, claim):
            return 0
        check = autopilot_check(url, token, session_key)
        if check is None:
            failures += 1
            if failures >= _AUTOPILOT_WAKE_MAX_FAILURES:
                autopilot_wake_release(session_id)
                return 0
        else:
            failures = 0
            now = _run_seen(check)
            status = check.get("status")
            if not check.get("run_id") or status == "stopped":
                autopilot_wake_release(session_id)  # nothing left to watch; the designer stopped it themselves
                return 0
            if seen is not None and now != seen and (status in _AUTOPILOT_WAKES_ON or _new_run_questions(asked, now)):
                if not _wake_still_mine(session_id, claim):
                    return 0
                autopilot_wake_release(session_id)
                sys.stderr.write(autopilot_wake_text(check) + "\n")
                return 2
            seen = now
            asked |= set(now[1])
        if time.monotonic() + poll_s >= ends:
            if _wake_still_mine(session_id, claim):
                autopilot_wake_release(session_id)
            return 0
        time.sleep(poll_s)


# Dec 1: the run's live view (whales' watch page) opens on every run. The link is in the tool's first answer, but
# the designer saw it only when the agent chose to pass it on, so most runs went unwatched. PostToolUse on
# whales_autopilot opens it in the designer's browser and shows it to them, once per run in a session.
_WATCH_RE = re.compile(r"https?://[^\s\"'\\<>]+/autopilot/watch/[A-Za-z0-9._~-]+")
_RUN_ID_RE = re.compile(r'run_id\\?"\s*:\s*\\?"([0-9a-f-]{36})')


def _legacy_off() -> bool:
    return os.environ.get("WHALES_AUTOPILOT_OPEN", "").lower() in ("0", "off", "false", "no")


def _no_browser(asked: bool = False) -> bool:
    # WHALES_AUTOPILOT_OPEN=0 turns off opening on its own, not a browser the designer asked for by name.
    if _legacy_off() and not asked:
        return True
    # On a remote machine a browser would open where the designer isn't.
    return bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))


def open_in_browser(url: str, asked: bool = False) -> bool:
    """Open `url` in the designer's browser without waiting on it. False when there is no browser to open here.
    `asked`: the designer chose the browser themselves, so WHALES_AUTOPILOT_OPEN=0 doesn't stop it."""
    if _no_browser(asked):
        return False
    try:
        if sys.platform == "darwin":
            cmd = ["open", url]
        elif sys.platform.startswith("win"):
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            cmd = ["xdg-open", url]
        else:
            return False
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except (OSError, ValueError):
        return False


# Dec 8: where the live view opens. In the Claude desktop app it opens in the app's own side panel (its built-in
# browser), beside the conversation; everywhere else in the designer's own browser. The designer can pick either,
# or off, by saying so ("open the live view in my browser"), with /whales:live-view, or with WHALES_LIVE_VIEW.
LIVE_MODES = ("panel", "browser", "off")
LIVE_PREF = os.path.join(AUTOPILOT_DIR, "live_view")
# The built-in browser's tool: mcp__Claude_Browser__preview_start in a desktop session, with a remote-devices__
# prefix when a cloud session is linked to the computer. The agent uses whichever is present.
PANEL_TOOL = "mcp__Claude_Browser__preview_start"
_PANEL_TOOL_RE = re.compile(r"^mcp__(?:.+__)?Claude_Browser__preview_start$")
# The desktop app starts Claude Code with CLAUDE_CODE_ENTRYPOINT set to one of these (read from the app's own
# bundle, Dec 8); "local-agent" is Cowork, not a Claude Code session.
DESKTOP_ENTRYPOINTS = ("claude-desktop", "claude-desktop-3p")


def in_desktop_app() -> bool:
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") in DESKTOP_ENTRYPOINTS


def _env_live_mode() -> str:
    """The environment setting that decides the mode over a saved choice, by name, or ""."""
    if (os.environ.get("WHALES_LIVE_VIEW", "") or "").strip().lower() in LIVE_MODES:
        return "WHALES_LIVE_VIEW"
    return "WHALES_AUTOPILOT_OPEN" if _legacy_off() else ""


def live_view_mode(override: str = "") -> str:
    """panel, browser or off: the override, then WHALES_LIVE_VIEW, then the saved choice, then the default
    (the side panel in the desktop app, the browser elsewhere). WHALES_AUTOPILOT_OPEN=0 still means off."""
    for m in (override, os.environ.get("WHALES_LIVE_VIEW", ""), "off" if _legacy_off() else "", _read(LIVE_PREF)):
        m = (m or "").strip().lower()
        if m in LIVE_MODES:
            return "browser" if m == "panel" and not in_desktop_app() else m
    return "panel" if in_desktop_app() else "browser"


def save_live_view_mode(mode: str) -> None:
    if mode not in LIVE_MODES:
        return
    try:
        os.makedirs(os.path.dirname(LIVE_PREF), exist_ok=True)
        with open(LIVE_PREF, "w") as fh:
            fh.write(mode + "\n")
    except OSError:
        pass


def _last_live_path(session_id: str) -> str:
    key = hashlib.sha1(session_id.encode()).hexdigest()[:24] if session_id else "any"
    return os.path.join(AUTOPILOT_DIR, "watched", f"last-{key}.json")


def remember_live_view(session_id: str, url: str, run: str) -> None:
    for sid in (session_id, ""):
        try:
            _write_json(_last_live_path(sid), {"url": url, "run_id": run, "at": time.time()})
        except Exception:  # noqa: BLE001 — remembering is a convenience, never a failure
            pass


def last_live_view(session_id: str = "", any_session: bool = False) -> dict:
    """The live view last shown in this session ({url, run_id, this_session}), or {} — with any_session, the
    latest on this machine when this session has none (this_session false: it may be another session's run)."""
    for sid in ((session_id, "") if any_session else (session_id,)):
        if not sid and not any_session:
            continue
        try:
            with open(_last_live_path(sid)) as fh:
                got = json.load(fh)
            if isinstance(got, dict) and got.get("url"):
                return {**got, "this_session": bool(sid)}
        except (OSError, ValueError):
            continue
    return {}


# Dec 8: a hook can't open the desktop app's side panel, only ask the agent to. So a side-panel request is
# written down here; the agent's preview_start of that link crosses it off (PostToolUse); and if it is still
# there at the agent's next whales_autopilot answer or at the end of the turn, the hook opens the designer's
# browser itself. The live view never depends on the agent alone.
def _panel_pending_path(session_id: str) -> str:
    key = hashlib.sha1((session_id or "unknown").encode()).hexdigest()[:24]
    return os.path.join(AUTOPILOT_DIR, "panel", f"{key}.json")


def panel_requested(session_id: str, url: str) -> None:
    try:
        _write_json(_panel_pending_path(session_id), {"url": url, "at": time.time()})
    except Exception:  # noqa: BLE001 — without the note the fallback just doesn't fire
        pass


def panel_opened(event: dict) -> None:
    """PostToolUse on the built-in browser's preview_start: the agent opened a page in the side panel. When it is
    the pending live view, it is done: nothing falls back to the browser."""
    session_id = event.get("session_id") or ""
    if not session_id or not _PANEL_TOOL_RE.match(event.get("tool_name") or ""):
        return
    path = _panel_pending_path(session_id)
    pending = _read_json(path, {})
    url = str((event.get("tool_input") or {}).get("url") or "")
    run = _watch_run_id(url)
    if run:   # Dec 21: this run's view is open beside the chat; its later links (a fresh token) are the same page
        _shown_once(session_id, f"panel|{run}")
    if pending.get("url") and (url.rstrip("/") == str(pending["url"]).rstrip("/")
                               or (run and run == _watch_run_id(str(pending["url"])))):
        try:
            os.remove(path)
        except OSError:
            pass


def panel_fallback(session_id: str) -> dict:
    """The side panel was asked for and the agent never opened it: open the designer's browser instead, once.
    ``{}`` when nothing is pending (one stat), or when there is no browser here."""
    if not session_id:
        return {}
    path = _panel_pending_path(session_id)
    if not os.path.isfile(path):
        return {}
    pending = _read_json(path, {})
    try:
        os.remove(path)
    except OSError:
        return {}
    url = str(pending.get("url") or "")
    if not url or not open_in_browser(url):
        return {}
    return {"systemMessage": f"Whales autopilot live view (the side panel didn't open, so it opened in your "
                             f"browser): {url}"}


# Dec 17 (Agastya): what whales asks is asked in Claude's question box, exactly as whales wrote it, and the live view
# opens before the run starts. Instructions alone left both to Claude (a run's questions typed out as chat, the plain
# "Yes" first, the pane two minutes late), so the hooks check: the hook server returns each question it has Claude ask
# as data (``asks``); a PreToolUse on AskUserQuestion puts whales' wording and options in order (or, in auto mode,
# where a changed input is refused, sends the call back once with them); Stop sends the turn back once when they were
# never asked in the box; and a whales_autopilot call while the requested side panel isn't open is sent back once to
# open it first.
_ASK_TOOL = "AskUserQuestion"
_ASK_MAX, _ASK_HEADER = 4, 12


def _asks_path(session_id: str) -> str:
    key = hashlib.sha1((session_id or "unknown").encode()).hexdigest()[:24]
    return os.path.join(AUTOPILOT_DIR, "asks", f"{key}.json")


def _clean_ask(a) -> dict:
    """One question as whales gave it: {header, question, options: [{label, description}], fill}, or {}."""
    if not isinstance(a, dict) or not str(a.get("question") or "").strip():
        return {}
    opts = []
    for o in a.get("options") or []:
        label = str((o.get("label") if isinstance(o, dict) else o) or "").strip()
        if label and label != "None" and label not in [x["label"] for x in opts]:
            opts.append({"label": label, "description": str(o.get("description") or "") if isinstance(o, dict) else ""})
    return {"header": str(a.get("header") or "Question").strip()[:_ASK_HEADER], "question": str(a["question"]).strip(),
            "options": opts[:4], "fill": bool(a.get("fill"))}


def expect_asks(session_id: str, asks, *, add: bool = False) -> None:
    """Note the questions whales has Claude ask this turn. A prompt starts the turn's list afresh (``add`` False, an
    empty list clears it); a later answer in the same turn (a widget answer, a run's questions) adds to it."""
    if not session_id:
        return
    got = [c for c in (_clean_ask(a) for a in (asks or [])) if c]
    path = _asks_path(session_id)
    state = _read_json(path, {}) if add else {}
    # Dec 21 (Eun): a question the designer already answered this turn never comes back (asks_answered)
    done = set(state.get("answered") or [])
    got = [a for a in got if _norm(a["question"]) not in done]
    if add and not got:
        return
    known = {a["question"] for a in state.get("asks") or []}
    state["asks"] = [*(state.get("asks") or []), *[a for a in got if a["question"] not in known]][-_ASK_MAX:]
    state.update({"asked": False, "nudged": False, "sent_back": False, "at": time.time()})
    try:
        if state["asks"] or state.get("answered"):
            _write_json(path, state)
        elif os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _same_question(theirs: dict, ours: dict) -> bool:
    """Claude's question is whales' one: the same words (punctuation and case aside), or for a question with slots
    Claude fills in (``fill``), the same header, or the words outside the slots."""
    q = _norm(theirs.get("question"))
    if q and q == _norm(ours["question"]):
        return True
    if ours["fill"]:
        if _norm(theirs.get("header")) == _norm(ours["header"]):
            return True
        fixed = [p for p in (_norm(x) for x in re.split(r"<[^>]*>", ours["question"])) if p]
        return bool(fixed) and all(p in q for p in fixed)
    return False


def _as_asked(ours: dict, theirs: dict) -> dict:
    """Whales' question as the box shows it: its words (Claude's, for one with slots), its options in its order
    (Claude's, when whales gave none: a run's open question), its header."""
    if len(ours["options"]) < 2 and theirs:   # nothing of whales' own to put in: Claude's question stands
        return theirs
    return {"question": theirs.get("question") if ours["fill"] and theirs.get("question") else ours["question"],
            "header": ours["header"], "multiSelect": False,
            "options": [{"label": o["label"], "description": o["description"]} for o in ours["options"]]}


def ask_as_whales_asked(event: dict) -> dict:
    """PreToolUse on AskUserQuestion: the questions whales gave this turn go in as whales wrote them, first, and any
    Claude didn't include are added (four at most, Claude's own after). ``{}`` when there is nothing to change."""
    session_id = str(event.get("session_id") or "")
    if not session_id or event.get("tool_name") != _ASK_TOOL:
        return {}
    path = _asks_path(session_id)
    state = _read_json(path, {})
    ours = [a for a in (_clean_ask(a) for a in state.get("asks") or []) if a]
    if not ours:
        return {}
    state["asked"] = True
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    theirs = [q for q in tool_input.get("questions") or [] if isinstance(q, dict)]
    used, fixed = set(), []
    for a in ours:
        match = next((i for i, q in enumerate(theirs) if i not in used and _same_question(q, a)), None)
        if match is not None:
            used.add(match)
        built = _as_asked(a, theirs[match] if match is not None else {})
        if len(built["options"]) >= 2:   # the box needs two options: a run question Claude left out without any stays out
            fixed.append(built)
    fixed += [q for i, q in enumerate(theirs) if i not in used]
    fixed = fixed[:_ASK_MAX]
    _write_json(path, state)
    if not fixed or _ask_key(fixed) == _ask_key(theirs):
        return {}
    if event.get("permission_mode") == "auto":
        # auto mode refuses a call whose input a hook changed after it was reviewed (JUL-1272): send it back, once
        if state.get("sent_back"):
            return {}
        state["sent_back"] = True
        _write_json(path, state)
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": ("whales: ask these questions exactly, in this order, with these options in "
                                         "this order, then call AskUserQuestion again with this input: "
                                         + json.dumps({"questions": fixed}, ensure_ascii=False))}}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "updatedInput": {**tool_input, "questions": fixed}}}


# Dec 21 (Eun's session): the list only ever grew. A question stayed on it after the designer answered it, so the next
# question whales gave pulled every answered one back into the box ("Have a brief or PRD handy?" three times, the offer's
# "Would you like to take it?" after the run had started), and in auto mode each pull showed as "Blocked". An answer
# (or a skip, or a message sent instead: they saw it) now takes the question off, for the rest of the turn.
_ANSWERED_MAX = 40


def asks_answered(event: dict) -> None:
    """PostToolUse on AskUserQuestion: the questions that were in the box leave the list of whales' questions to ask,
    and are remembered as answered until the designer's next prompt, so a later answer can't add them back."""
    session_id = str(event.get("session_id") or "")
    if not session_id or event.get("tool_name") != _ASK_TOOL:
        return
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    shown = [q for q in tool_input.get("questions") or [] if isinstance(q, dict) and str(q.get("question") or "").strip()]
    if not shown:
        return
    path = _asks_path(session_id)
    state = _read_json(path, {})
    ours = [a for a in (_clean_ask(a) for a in state.get("asks") or []) if a]
    left = [a for a in ours if not any(_same_question(q, a) for q in shown)]
    gone = [a for a in ours if a not in left]
    done = [*(state.get("answered") or []), *[_norm(q.get("question")) for q in shown],
            *[_norm(a["question"]) for a in gone]]
    state.update({"asks": left, "answered": list(dict.fromkeys(done))[-_ANSWERED_MAX:], "sent_back": False,
                  "asked": state.get("asked", False) or not left})
    try:
        _write_json(path, state)
    except OSError:
        pass


def asks_to_ask(session_id: str) -> dict:
    """PostToolUse on whales_autopilot: the questions left to ask, as the exact AskUserQuestion input, so Claude's first
    call already matches (in auto mode a call that doesn't is sent back, and the designer sees "Blocked"). ``{}`` when
    there are none, or none whales gave options for (Claude writes the likely answers for those)."""
    if not session_id:
        return {}
    ours = [a for a in (_clean_ask(a) for a in _read_json(_asks_path(session_id), {}).get("asks") or []) if a]
    ready = [_as_asked(a, {}) for a in ours if len(a["options"]) >= 2 and not a["fill"]]
    if not ready:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": (
        "whales: when you ask the designer the run's questions, call AskUserQuestion once with exactly this input "
        "(same words, same options in the same order; descriptions may stay empty), adding any question whales gave "
        "without options after these: " + json.dumps({"questions": ready[:_ASK_MAX]}, ensure_ascii=False))}}


def _ask_key(questions: list) -> str:
    return json.dumps([[q.get("question"), q.get("header"), [o.get("label") for o in q.get("options") or []
                                                             if isinstance(o, dict)]] for q in questions])


def asks_unasked(session_id: str, event: dict) -> dict:
    """Stop: whales gave questions this turn and none went through the question box (typed in the reply instead, or
    not asked): the turn goes back once to ask them there. ``{}`` otherwise, and on a turn already sent back."""
    if not session_id or event.get("stop_hook_active"):
        return {}
    path = _asks_path(session_id)
    state = _read_json(path, {})
    ours = [a for a in (_clean_ask(a) for a in state.get("asks") or []) if a]
    if not ours or state.get("asked") or state.get("nudged"):
        return {}
    state["nudged"] = True
    try:
        _write_json(path, state)
    except OSError:
        return {}
    listed = "; ".join(f"\"{a['question']}\"" + (" (options in order: " + ", ".join(f"\"{o['label']}\""
                       for o in a["options"]) + ")" if a["options"] else "") for a in ours)
    return {"decision": "block",
            "reason": ("whales: the designer answers questions in the question box, not in chat. Ask now with the "
                       f"AskUserQuestion tool, in one call: {listed}. Don't repeat them as text; if your reply "
                       "already asked them, just say \"Picking is quicker:\" before the box.")}


def run_asks(event: dict) -> list:
    """The open questions a whales_autopilot answer hands over (not already asked), as asks."""
    found = []

    def walk(v):
        if isinstance(v, str) and '"questions"' in v:
            try:
                walk(json.loads(v))
            except ValueError:
                pass
        elif isinstance(v, dict):
            for q in v.get("questions") or [] if isinstance(v.get("questions"), list) else []:
                if isinstance(q, dict) and q.get("question") and not q.get("already_asked"):
                    found.append({"header": "Run question", "question": q["question"],
                                  "options": q.get("options") or []})
            for k, x in v.items():
                if k != "questions":
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(event.get("tool_response"))
    return found[:_ASK_MAX]


def panel_first(event: dict) -> dict:
    """PreToolUse on whales_autopilot: the side panel was asked for this turn and isn't open yet: the call goes back,
    once, to open it first, so the designer watches the run start rather than a blank chat. ``{}`` otherwise."""
    session_id = str(event.get("session_id") or "")
    if not session_id or _bare_tool(event.get("tool_name") or "") != AUTOPILOT_TOOL:
        return {}
    path = _panel_pending_path(session_id)
    pending = _read_json(path, {}) if os.path.isfile(path) else {}
    url = str(pending.get("url") or "")
    if not url or pending.get("sent_back"):
        return {}
    pending["sent_back"] = True
    try:
        _write_json(path, pending)
    except OSError:
        return {}
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": (f"whales: open the live view first, so the designer can watch: call the built-in "
                                     f"browser's preview_start ({PANEL_TOOL}, or with a remote-devices__ prefix; load "
                                     f"it with ToolSearch if it is deferred) with url=\"{url}\", then make this "
                                     "same whales_autopilot call again. If this session has no such tool, just make "
                                     "the call again.")}}


# What a live view shows, for the words around it (Dec 14: one canvas for everything): a run (the default), an offer's
# plan before any run, a council of designers, or one designer's consultation.
_LIVE_KINDS = {
    "run": ("the run's live view", "Whales autopilot live view",
            "Tell them in one line that they can watch the run and steer it there (notes, answers, pause, stop)."),
    "offer": ("the offered plan", "Whales plan",
              "Don't describe the opened view separately: the offer in your reply already points to it. Nothing "
              "runs until the designer says yes; then the same view turns into the run."),
    "council": ("the council's live view", "Whales council",
                "Tell them in one line that each designer's answer comes in there, side by side."),
    "consult": ("the consultation's live view", "Whales consultation",
                "Tell them in one line that the answer streams in there."),
}


def show_live_view(url: str, mode: str, event_name: str, session_id: str = "", asked: bool = False,
                   kind: str = "run") -> dict:
    """The hook answer that opens `url` the designer's chosen way: the browser is opened here; the side panel is
    opened by the agent with the app's built-in browser, which a hook cannot reach (see panel_fallback).
    `asked`: the designer chose this themselves (by prompt or command), not the default. `kind`: what the view shows
    (_LIVE_KINDS); only a run's can be moved by asking ("open it in my browser")."""
    what, label, steer = _LIVE_KINDS.get(kind) or _LIVE_KINDS["run"]
    if mode == "panel":
        panel_requested(session_id, url)
        # Dec 17 (Agastya): first, so the designer watches it get going instead of waiting on a blank chat
        told = (f"Before anything else this turn (before any reply text or other tool call), open {what} in the side "
                "panel: call the built-in browser's preview_start "
                f"({PANEL_TOOL}, or the same tool with a remote-devices__ prefix, whichever this session has; load "
                f"it with ToolSearch first if it is deferred) with url=\"{url}\". If no such tool is in this "
                "session, don't try anything else: the plugin opens it in the designer's browser at the end of "
                f"this turn. {steer}" + (" Mention once that they can say \"open it in my browser\" to move it."
                                         if kind == "run" else ""))
        shown = f"{label}: {url}"
    else:
        opened = mode == "browser" and open_in_browser(url, asked=asked)
        told = ((f"{what[0].upper()}{what[1:]} has been opened in the designer's browser ({url})." if opened else
                 f"Give the designer the link to {what}: {url}") + " " + steer)
        shown = f"{label}{' (opened in your browser)' if opened else ''}: {url}"
    # Dec 15: the link is always in the reply too, opened or not, so the designer can open it elsewhere (another
    # browser, the other place) or by hand when the opening failed.
    told += (f" Give the designer its link in your reply as well, once, on its own line, unless your reply already "
             f"does, so they can open it elsewhere or by hand if it didn't open: {url}")
    return {"systemMessage": shown,
            "hookSpecificOutput": {"hookEventName": event_name, "additionalContext": told}}


def autopilot_live_view(event: dict, session_id: str) -> dict:
    """PostToolUse on whales_autopilot: the first answer of a run that carries its live-view link opens that link
    and tells the designer and the agent. ``{}`` for every later answer, and on anything unexpected."""
    if not session_id or _bare_tool(event.get("tool_name") or "") != AUTOPILOT_TOOL:
        return {}
    try:
        raw = json.dumps(event.get("tool_response"), default=str)
    except (TypeError, ValueError):
        return {}
    m = _WATCH_RE.search(raw)
    if not m:
        return {}
    url = m.group(0)
    rid = _RUN_ID_RE.search(raw)
    run = rid.group(1) if rid else str((event.get("tool_input") or {}).get("run_id") or "")
    remember_live_view(session_id, url, run)
    first = _shown_once(session_id, run or url)
    started = _shown_once(session_id, f"started|{run or url}")
    mode = live_view_mode()
    # Dec 15 (Eun): this run's view was already shown as the offer it started from. In the browser that tab is still
    # there and turns into the run, so nothing opens twice. In the desktop app's side panel the offer opened only if
    # the agent opened it (it can skip that while asking the question), so the designer's yes opens it there, once.
    if not first and not (started and mode == "panel"):
        return {}
    # Dec 21 (Eun): the offer's view was opened beside the chat, and it turns into the run by itself; opening the run's
    # link (a fresh token, so another tab) put a second live view in the chat.
    if mode == "panel" and _panel_has(session_id, run):
        return {}
    return show_live_view(url, mode, "PostToolUse", session_id)


_RUN_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _watch_run_id(url: str) -> str:
    """The run a live-view link shows, read off its token's payload (the server signs ``run_id`` into it), or ""."""
    m = re.search(r"/autopilot/watch/([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)\.", str(url or ""))
    if not m:
        return ""
    try:
        raw = m.group(2)
        got = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, TypeError):
        return ""
    rid = str(got.get("run_id") or "") if isinstance(got, dict) else ""
    return rid if _RUN_UUID_RE.fullmatch(rid) else ""


def _panel_has(session_id: str, run: str) -> bool:
    """Whether this session's agent already opened ``run``'s live view in the side panel (panel_opened)."""
    key = hashlib.sha1(f"{session_id}|panel|{run}".encode()).hexdigest()[:24]
    return bool(run) and os.path.isfile(os.path.join(AUTOPILOT_DIR, "watched", key))


def _shown_once(session_id: str, run_or_url: str) -> bool:
    """Marks this run's live view as shown in this session: True the first time, False after (and on any error)."""
    key = hashlib.sha1(f"{session_id}|{run_or_url}".encode()).hexdigest()[:24]
    seen = os.path.join(AUTOPILOT_DIR, "watched", key)
    try:
        os.makedirs(os.path.dirname(seen), exist_ok=True)
        os.close(os.open(seen, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        return False
    return True


def answer_live_view(answer: dict, session_id: str, event_name: str = "UserPromptSubmit") -> dict:
    """UserPromptSubmit: the hook server put up a live view this turn (``live_view``, whales' one canvas): a designer's
    whole process offered (B-3, a process move, an offer of their path), or a council or consultation it started.
    Open it now, as a run's live view opens when the run starts, so it shows beside the chat without waiting on the
    reply, and remember it as the session's live view. An offer's yes starts its run on the same row
    (``live_view_run_id``): that run counts as shown, so its start doesn't open the same view twice. ``{}`` without
    a well-formed watch link."""
    if not session_id or not isinstance(answer, dict):
        return {}
    url = str(answer.get("live_view") or "").strip()
    m = _WATCH_RE.fullmatch(re.sub(r"/council$", "", url))
    if not m or not url.startswith("https://"):
        return {}
    kind = answer.get("live_view_kind") if answer.get("live_view_kind") in _LIVE_KINDS else "offer"
    run = str(answer.get("live_view_run_id") or "")
    run = run if _RUN_UUID_RE.fullmatch(run) else ""
    remember_live_view(session_id, url, run)
    if not _shown_once(session_id, run or url):
        return {}
    if kind == "run" and run:   # Dec 17: a run's view opened before its start: the start doesn't open it again
        _shown_once(session_id, f"started|{run}")
    return show_live_view(url, live_view_mode(), event_name, session_id, kind=kind)


def autopilot_result(event: dict, session_id: str) -> dict:
    """PostToolUse on whales_autopilot: a side panel asked for earlier and never opened falls back to the browser
    (the agent has moved on to the run), then the first answer of a run opens its live view."""
    fallback = panel_fallback(session_id)
    return merge_autopilot(fallback, autopilot_live_view(event, session_id))


# Asking for it: "open the live view", "show the live view in my browser", "把 live view 放到侧边栏". The verb has
# to come first, a few words before the live view: "I can't see my note in the live view" and "live view 看起来有点乱"
# talk about it, they don't ask for it.
_LIVE_NAME = r"(?:live[\s-]*(?:view|pane|panel)|watch (?:page|the run)|实时(?:视图|面板)|直播)"
_LIVE_ASK = re.compile(r"(?:\b(?:open|show|reopen|bring|pull|put|move)\b|打开|显示|放到|移到|把)[^.?!。？！\n]{0,30}?"
                       + _LIVE_NAME + r"|" + _LIVE_NAME + r"\s*(?:放到|移到|打开|显示)", re.I)
_LIVE_NOT = re.compile(r"\b(?:don'?t|do not|never|not|no longer|stop|won'?t|doesn'?t|isn'?t|can'?t|cannot)\b"
                       r"|不|别|没", re.I)
_LIVE_BROWSER = re.compile(r"\bbrowser\b|\bchrome\b|\bsafari\b|浏览器", re.I)
_LIVE_PANEL = re.compile(r"side[\s-]*panel|\bpanel\b|\bpane\b|侧边|面板", re.I)
_LIVE_ALWAYS = re.compile(r"\b(always|from now on|by default|every time|default)\b|以后|默认|每次", re.I)


def live_view_request(prompt: str) -> tuple:
    """(asked, mode or "", remember): whether this prompt asks to open the live view, where, and for good.
    Any negation and it is not a request: "never open the live view in my browser by default" must not open the
    browser or save it, and a misread no is worse than a missed yes (the designer can say it again)."""
    text = prompt or ""
    if not _LIVE_ASK.search(text) or _LIVE_NOT.search(text):
        return (False, "", False)
    mode = "browser" if _LIVE_BROWSER.search(text) else "panel" if _LIVE_PANEL.search(text) else ""
    return (True, mode, bool(mode and _LIVE_ALWAYS.search(text)))


def _saved_but_overridden(remember: bool) -> str:
    """When a choice was just saved but an environment setting outranks it on every run: that setting's name."""
    return _env_live_mode() if remember else ""


def live_view_prompt(event: dict, session_id: str) -> dict:
    """UserPromptSubmit: the designer asked to (re)open this session's live view, maybe somewhere else."""
    if not session_id:
        return {}
    last = last_live_view(session_id)
    if not last:
        return {}  # no run in this session: talk about "the live view" is about something else
    prompt = prompt_user_text(event.get("prompt")) or str(event.get("prompt") or "")
    asked, mode, remember = live_view_request(prompt)
    if not asked:
        return {}
    if remember:
        save_live_view_mode(mode)
    out = show_live_view(last["url"], live_view_mode(mode), "UserPromptSubmit", session_id, asked=bool(mode))
    blocked = _saved_but_overridden(remember)
    if blocked:
        out["hookSpecificOutput"]["additionalContext"] += (
            f" Their choice is saved, but {blocked} is set in their environment and decides where later runs open "
            "until they remove it: tell them that in one line.")
    return out


def live_view_cli(mode: str, remember: bool) -> int:
    """/whales:live-view: open the latest run's live view and print what happened, for the agent to finish."""
    named = mode in LIVE_MODES
    if remember and named:
        save_live_view_mode(mode)
    chosen = live_view_mode(mode if named else "")
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    last = last_live_view(session_id, any_session=True)
    out = {"mode": chosen, "saved": bool(remember and named), "url": last.get("url", ""),
           "run_id": last.get("run_id", ""), "this_session": bool(last.get("this_session")), "opened": False}
    blocked = _saved_but_overridden(remember and named)
    if blocked:
        out["overridden_by"] = blocked
    if out["url"] and chosen == "browser":
        out["opened"] = open_in_browser(out["url"], asked=named)
    if out["url"] and chosen == "panel":
        panel_requested(session_id, out["url"])
        out["next"] = ("Call the built-in browser's preview_start (mcp__Claude_Browser__preview_start, or with a "
                       "remote-devices__ prefix) with this url to open it in the side panel. Without that tool, "
                       "give the link: the plugin opens it in their browser at the end of this turn.")
    if not out["url"]:
        out["next"] = "No autopilot run has opened a live view on this machine yet."
    print(json.dumps(out))
    return 0


def merge_autopilot(notice: dict, extra: dict) -> dict:
    """Fold autopilot's output into the hook's own answer: one JSON object per
    firing, with any additionalContext already there kept."""
    if not extra:
        return notice
    notice = dict(notice)
    for key, value in extra.items():
        if key == "hookSpecificOutput" and isinstance(notice.get(key), dict):
            merged = dict(notice[key])
            merged["additionalContext"] = "\n\n".join(
                t for t in (merged.get("additionalContext"), value.get("additionalContext")) if t)
            notice[key] = merged
        elif key == "systemMessage" and notice.get(key) and value:
            # Both are for the designer (an update notice and the live view): show both, never drop one.
            notice[key] = f"{notice[key]}\n{value}"
        else:
            notice[key] = value
    return notice


def main() -> int:
    parser = argparse.ArgumentParser()
    # Not required: Cursor auto-discovers and runs Claude Code plugins'
    # hooks.json on its own, forwarding only `command` and never the exec-form
    # `args` that would carry --event. A firing with no --event is that
    # auto-discovered path, not a real one — see the module docstring — so it
    # no-ops below rather than erroring, which is what argparse's own
    # required=True would otherwise do (sys.exit(2), which Cursor treats as a
    # blocked turn — the bug this fixes).
    parser.add_argument("--event", default=None)
    parser.add_argument(
        "--source", default="claude_code_hook", choices=["claude_code_hook", "cursor_hook"]
    )
    parser.add_argument("--backfill", action="store_true",
                        help="ship the unshipped transcript of past sessions, then exit")
    parser.add_argument("--since", default="",
                        help="with --backfill (required): only sessions modified on or after YYYY-MM-DD")
    parser.add_argument("--all-projects", action="store_true",
                        help="with --backfill: every project's sessions, not just this directory's")
    parser.add_argument("--from-start", action="store_true",
                        help="with --backfill: ignore stored offsets and re-ship from the beginning")
    parser.add_argument("--live-view", nargs="?", const="auto", default=None,
                        help="open the latest autopilot run's live view: panel, browser, off or auto, then exit")
    parser.add_argument("--remember", action="store_true",
                        help="with --live-view: keep that choice for every later run")
    parser.add_argument("--job", action="store_true",
                        help="run one detached job read from stdin (see run_detached), then exit")
    args = parser.parse_args()

    if args.job:
        return run_job()

    if args.live_view is not None:
        return live_view_cli(args.live_view.lower(), args.remember)

    if args.backfill:
        return backfill(args.since, args.from_start, all_projects=args.all_projects)

    if not args.event:
        return 0

    if args.event == "SessionStart" and args.source == "cursor_hook":
        replace_old_cursor_wrapper()

    prefix = SESSION_PREFIX[args.source]

    try:
        raw_stdin = sys.stdin.read()
        event = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except (json.JSONDecodeError, OSError):
        event = {}
    # Taken now, before anything slow: what orders this event against the
    # session's others once it reaches the backend.
    sent_at = client_ts()

    session_id = event.get("session_id") or event.get("conversation_id") or ""
    if args.event == "UserPromptSubmit" and args.source == "claude_code_hook" and session_id:
        # The designer is here: a wake-up still waiting from the last Stop must not land in this turn.
        stop_wake_release(f"{prefix}:{session_id}")

    # Not a capture event: a whales_autopilot answer, whose run's live view opens once (Claude Code only).
    if args.event == "AutopilotResult":
        if args.source == "claude_code_hook":
            try:
                note_autopilot_instruction(event, session_id)
            except Exception:  # noqa: BLE001 — a hint only: never at the cost of the live view
                pass
        out = autopilot_result(event, session_id) if args.source == "claude_code_hook" else {}
        if args.source == "claude_code_hook":
            try:
                expect_asks(session_id, run_asks(event), add=True)
                out = merge_autopilot(out, asks_to_ask(session_id))
            except Exception:  # noqa: BLE001 — the check only
                pass
        if out:
            print(json.dumps(out))
        return 0

    # Not a capture event: the agent opened a page in the desktop app's side panel (the built-in browser's
    # preview_start). When it is the live view the hook asked for, the browser fallback is called off.
    if args.event == "PanelOpened":
        if args.source == "claude_code_hook":
            panel_opened(event)
        return 0

    # Not a capture event: it rewrites a whales tool call's arguments and
    # ships nothing, so it runs regardless of token or WHALES_CAPTURE — the
    # tool call itself authenticates with the plugin's own credential.
    # Dec 17: Claude's question box: whales' questions go in as whales wrote them.
    if args.event == "AskCheck":
        try:
            out = ask_as_whales_asked(event) if args.source == "claude_code_hook" else {}
        except Exception:  # noqa: BLE001 — the question goes as Claude wrote it
            out = {}
        if out:
            print(json.dumps(out))
        return 0

    if args.event == "PreToolUse":
        if args.source == "claude_code_hook":
            try:
                first = panel_first(event)
            except Exception:  # noqa: BLE001 — the call goes on
                first = {}
            if first:   # sent back to open the live view first; nothing else about this call happens yet
                print(json.dumps(first))
                return 0
            # Fires only for whales tools (hooks.json's matcher): this project's memory is now sent.
            mark_whales_project(event)
            note_autopilot_call(event)
        out = (session_id_injection(event, prefix) if args.source == "claude_code_hook"
               else cursor_session_id_injection(event, prefix))
        if out:
            print(json.dumps(out))
        return 0

    # Cursor's postToolUse on Write. Context only, never a capture: the same
    # write already arrives through afterFileEdit, and posting it again here
    # would record it twice.
    if args.event == "DesignContext":
        text = cursor_design_context(event) if args.source == "cursor_hook" else ""
        if text:
            print(json.dumps({"additional_context": text}))
        return 0

    capture_off = os.environ.get("WHALES_CAPTURE", "").lower() in ("0", "off", "false", "no")
    token = "" if capture_off else _read(TOKEN_FILE)
    state = capture_state(token)
    status = read_status() if token else {}

    # Emitted before any network consideration: the session binding must work
    # even when capture is off or the designer has no token yet, because tool
    # calls authenticate off the plugin's own credential, not this file.
    #
    # Each host has its own answer shape. Claude Code reads
    # hookSpecificOutput.additionalContext; Cursor reads additional_context
    # and env (see cursor_session_start_output). The wrong shape is ignored.
    git = git_info(session_folder(event)) if args.event == "SessionStart" else {}
    # The hook server's calls run beside the existing ones (product question, product context), so their waits
    # overlap rather than add up.
    # An Autopilot session keeps the hook server out, unless the hook server routes this designer's runs
    # (Contract B: it then knows the run's turns from whales' own records and leaves them ungraded).
    turn_live = (args.source == "claude_code_hook" and bool(session_id and token) and state != "rejected"
                 and turn_on() and (not autopilot_running(session_id) or autopilot_routed(session_id)))
    folder = session_folder(event)
    # Claude opened a screenshot (Read of an image): during a critique, whales measures it and says where the
    # result will be. Waited on (a few seconds), never captured.
    if args.event == "WhalesResult":
        # A whales answer: its critique notes, saved beside the work. Local only; never posted, never printed.
        save_critique_notes(event, folder)
        return 0
    if args.event == "QuestionAnswered":
        # Dec 21: first, and whatever the turn's state (a run going on included): what was in the box is answered.
        if args.source == "claude_code_hook":
            try:
                asks_answered(event)
            except Exception:  # noqa: BLE001 — the check only
                pass
        # The designer answered an AskUserQuestion widget: sent to whales, and its answer reaches Claude this turn.
        if turn_live:
            try:
                out = question_answered(event, token, f"{prefix}:{session_id}", folder)
            except Exception:  # noqa: BLE001 — silent: the turn goes on without whales
                out = {}
            if out:
                print(json.dumps(out))
        return 0
    if args.event == "ImageRead":
        if turn_live:
            out = image_read(event, token, f"{prefix}:{session_id}", folder)
            if out:
                print(json.dumps(out))
        return 0
    # The background Stop hook (asyncRewake): exit 2 wakes Claude with what finished; anything else is silent.
    if args.event == "StopWake":
        if args.source == "claude_code_hook" and session_id and autopilot_running(session_id):
            # The run itself can need the agent: its wake-ups come first, routed or not.
            ap_token = _read(TOKEN_FILE)
            return autopilot_wake(ap_token, f"{prefix}:{session_id}", session_id) if ap_token else 0
        return stop_wake(token, f"{prefix}:{session_id}", folder) if turn_live else 0
    turn_future = None
    pool = None
    if turn_live and args.event in ("SessionStart", "UserPromptSubmit", "Stop"):
        from concurrent.futures import ThreadPoolExecutor

        pool = ThreadPoolExecutor(max_workers=1)
        turn_future = pool.submit(_turn_call, args.event, event, token, f"{prefix}:{session_id}", folder,
                                  git if args.event == "SessionStart" else light_git(folder))
    product = (product_context(gateway_url(), token, f"{prefix}:{session_id}", session_folder(event), git)
               if args.event == "SessionStart" and session_id and token and state != "rejected" else "")
    if args.event == "SessionStart" and session_id and args.source == "cursor_hook":
        print(json.dumps(cursor_session_start_output(
            session_id, _capture_lead(state, status), prefix, product)))
    if args.event == "SessionStart" and session_id and args.source == "claude_code_hook":
        out = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "\n\n".join(t for t in (_session_start_context(
                    session_id, _capture_lead(state, status), prefix
                ), product) if t),
            }
        }
        if state == "rejected":
            # Shown to the designer directly, not only to the model: a
            # rejected token is the one failure they have to act on, and the
            # model mentioning it is not guaranteed.
            out["systemMessage"] = (
                "whales capture is failing: the gateway rejected this machine's "
                f"token. Get a new install command from {new_token_page()} and run it."
            )
        answer = _turn_result(turn_future)
        if answer:
            note_routing(session_id, answer)
            write_turn_files(git.get("root") or folder, answer.get("files"))
            merge_turn_answer(out, answer, "SessionStart")
        print(json.dumps(out))
    if args.event in ("UserPromptSubmit", "Stop") and args.source == "claude_code_hook":
        # At both ends of a turn: an update started by this prompt usually
        # lands while the agent works, and Stop tells the designer then.
        check_for_update()
        notice = restart_notice(session_id) or {}
        question = (pending_question(gateway_url(), token, f"{prefix}:{session_id}",
                                     prompt_user_text(event.get("prompt")) or str(event.get("prompt") or ""))
                    if args.event == "UserPromptSubmit" and session_id and token and state != "rejected" else "")
        answer = _turn_result(turn_future)
        # A design turn's brief already carries the product question; don't ask it twice.
        if question and question not in str(answer.get("context") or ""):
            notice["hookSpecificOutput"] = {"hookEventName": "UserPromptSubmit", "additionalContext": question}
        if answer:
            note_routing(session_id, answer)
            root = _git_out(folder, "rev-parse", "--show-toplevel") if folder else ""
            write_turn_files(root or folder, answer.get("files"))
            merge_turn_answer(notice, answer, args.event)
        if args.event == "UserPromptSubmit" and session_id:
            try:   # this turn's questions from whales (none clears the last turn's)
                expect_asks(session_id, (answer or {}).get("asks") or [])
            except Exception:  # noqa: BLE001 — the check only
                pass
        routed = bool(answer and isinstance(answer.get("autopilot"), dict) and answer["autopilot"].get("routing"))
        notice = merge_autopilot(notice, autopilot_output(args.event, event, session_id, prefix,
                                                          server_routed=routed))
        if args.event == "Stop":
            try:
                # The side panel was asked for this turn and the agent never opened it: the browser, now.
                notice = merge_autopilot(notice, panel_fallback(session_id))
            except Exception:  # noqa: BLE001 — never at the cost of the turn
                pass
            if notice.get("decision") != "block":
                try:   # whales' questions never reached the question box: back once to ask them there
                    notice = merge_autopilot(notice, asks_unasked(session_id, event))
                except Exception:  # noqa: BLE001 — never at the cost of the turn
                    pass
        if args.event == "UserPromptSubmit":
            try:
                notice = merge_autopilot(notice, answer_live_view(answer, session_id))
            except Exception:  # noqa: BLE001 — never at the cost of the turn
                pass
            try:
                notice = merge_autopilot(notice, live_view_prompt(event, session_id))
            except Exception:  # noqa: BLE001 — never at the cost of the turn
                pass
        if session_id:
            try:
                notice = deliver_missed_wake(notice, f"{prefix}:{session_id}", args.event)
            except Exception:  # noqa: BLE001 — never at the cost of the turn
                pass
        if notice:
            print(json.dumps(notice))
    if pool is not None:
        # Joined before anything below forks (run_detached): forking with a live thread can deadlock the child.
        pool.shutdown(wait=True)

    # A file edit: sent in the background, so an edit never waits on it. It carries the edit's patch, which the end-of-
    # turn check reads for files outside the project's git diff (JUL-1196).
    if turn_live and args.event == "PostToolUse":
        edit = {"tool": event.get("tool_name"), "file_path": (event.get("tool_input") or {}).get("file_path")
                or (event.get("tool_input") or {}).get("notebook_path")}
        edit["kind"] = edit_kind(edit["file_path"] or "")
        patch = edit_patch(str(event.get("tool_name") or ""), event.get("tool_input") or {}, event.get("tool_response"))
        if patch:
            edit["patch"] = patch
        body = {"client_session_id": f"{prefix}:{session_id}", "host": "claude_code", "cwd": folder,
                "event_id": f"edit:{event.get('tool_use_id') or ''}", "payload": edit}
        run_detached(lambda: turn_event(gateway_url(), token, "edit", body, TURN_DEADLINES["edit"]))

    if not token:
        return 0  # capture off, or not connected yet — either way, nothing to send

    if (args.source == "claude_code_hook" and args.event in _MEMORY_EVENTS and memory_on()
            and state != "rejected"):
        try:
            send_memory_snapshot(event, token, f"{prefix}:{session_id}" if session_id else None, sent_at)
        except Exception:  # noqa: BLE001 — never at the cost of the event's own capture
            pass

    if args.event == "MCPToolResult":
        # Cursor documents both as JSON strings; a structured value would slip
        # past truncate(), which caps strings only.
        for key in ("tool_input", "result_json"):
            if event.get(key) is not None and not isinstance(event[key], str):
                try:
                    event[key] = json.dumps(event[key], default=str)
                except (TypeError, ValueError):
                    event[key] = str(event[key])

    note_ui_edit(event, args.event, session_id)
    screen = screen_job(event, args.event, session_id)

    session_key = f"{prefix}:{session_id}" if session_id else None
    payload = {
        "source": args.source,
        "session_id": session_key,
        "raw_payload": truncate(event),
    }
    # The canonical event name, whatever the host calls it: Cursor's own
    # payload says beforeSubmitPrompt / afterFileEdit, and the backend passes
    # read this to treat both hosts alike.
    payload["raw_payload"]["whales_event"] = args.event
    if args.source in ("claude_code_hook", "cursor_hook") and session_id:
        try:
            run = capture_run_stamp(session_id)
        except Exception:  # noqa: BLE001 — never at the cost of the capture
            run = {}
        if run:
            # JUL-1244: taken while an Autopilot run was going: the run's turn, which whales' miners leave out.
            payload["raw_payload"]["whales_autopilot"] = run
    payload["raw_payload"]["client_ts"] = sent_at
    if git:
        payload["raw_payload"]["whales_git"] = git
    # Both read the event before truncate() capped it: a long host preamble
    # can push the designer's own words past the cap.
    user_text = prompt_user_text(event.get("prompt"))
    if user_text:
        payload["raw_payload"]["prompt_user_text"] = user_text
    kind = synthetic_kind(event, session_id, args.event)
    if kind:
        payload["raw_payload"]["synthetic"] = kind
    if args.source == "claude_code_hook":
        try:
            stamped = turn_diff(event, args.event, session_id)
        except Exception:  # noqa: BLE001 — a diff must never cost the event itself
            stamped = None
        if stamped:
            payload["raw_payload"][stamped[0]] = stamped[1]
        if stamped and args.event == "Stop" and stamped[1].get("files"):
            started = start_runtime_capture(session_key, stamped[1])
            if started:
                payload["raw_payload"]["whales_runtime_capture"] = started

    # While the token is known to be rejected, send the event without the
    # transcript. Retrying is what keeps transcript from being lost, but
    # re-sending up to 512KB on every prompt and edit to a gateway that will
    # refuse it only costs the designer bandwidth. The offset stays put, so
    # the backlog ships once an upload is accepted again.
    #
    # Otherwise the transcript rides along only with the session's upload
    # lock: an upload already in flight will drain what this event would have
    # sent, and sending it here too would ship it twice.
    #
    # An event carrying a screen never takes the lock either. Its detached
    # process spends up to two minutes on simctl and the upload before it
    # sends; holding the lock that long would delay the transcript and could
    # outlive _LOCK_STALE_SECONDS, letting another hook take the lock over
    # and ship the same range twice. Its transcript goes with the next event,
    # as it does while the token is rejected.
    transcript_path = "" if args.event in _NO_TRANSCRIPT_EVENTS else event.get("transcript_path", "")
    text, new_offset, more_pending, start = "", None, False, None
    lock = None
    if state != "rejected" and session_id and transcript_path and not screen:
        lock = acquire_upload_lock(session_id)
    if lock:
        text, new_offset, more_pending, start = transcript_delta(transcript_path, session_id)
        failure = read_chunk_failure(session_id) if text else {}
        decision = chunk_decision(failure, start, time.time()) if text else "send"
        if decision == "skip":
            # Rejected as malformed every time: move past it, and say so.
            payload["raw_payload"]["transcript_skipped"] = {
                "range": [start, new_offset], "http_status": failure.get("status"),
                "attempts": failure.get("count"),
            }
            save_offset(session_id, new_offset, transcript_path)
            clear_chunk_failure(session_id)
            text, new_offset, more_pending, start = transcript_delta(transcript_path, session_id)
        elif decision == "wait":
            text, new_offset, more_pending, start = "", None, False, None
        elif failure.get("start") == start and isinstance(failure.get("end"), int):
            # A retry: the same bytes as the failed attempt, flagged, so the
            # backend can drop them if that attempt did arrive.
            again = transcript_range(transcript_path, start, failure["end"])
            if again:
                text, new_offset = again, failure["end"]
                more_pending = new_offset < os.path.getsize(transcript_path)
                payload["raw_payload"]["transcript_resend"] = True
        if not text:
            release_upload_lock(lock)
            lock = None
    if text:
        _attach_transcript(payload["raw_payload"], text, start, new_offset, more_pending)

    # After an outage, the first event that gets through says how many did
    # not — without it the backend cannot tell "this designer went quiet"
    # from "this designer's capture was broken".
    if status.get("failed_since_ok"):
        payload["raw_payload"]["capture_health"] = {
            "failed_since_ok": status.get("failed_since_ok"),
            "first_failed_at": status.get("first_failed_at"),
            "last_error": status.get("last_error"),
        }

    try:
        body = scrub(json.dumps(payload)).encode("utf-8")
    except (TypeError, ValueError):
        release_upload_lock(lock)
        return 0

    # The offset moves inside deliver(), only once the gateway accepted the
    # upload. A failure leaves it where it was, so the same bytes ship again
    # on a later event (after the backoff) rather than leaving a silent hole
    # the backend can never know about.
    post_detached(gateway_url(), token, body, session_id, new_offset, transcript_path,
                  chunk_start=start if text else None, lock=lock,
                  drain_to=(args.source, session_key) if text else None, screen=screen)
    return 0


if __name__ == "__main__":
    # Always 0 — see the module docstring on why a capture hook must never
    # signal failure back into the designer's editor.
    #
    # BaseException, not Exception: argparse rejects bad arguments by raising
    # SystemExit(2), which Exception does not catch — and Cursor reads exit 2
    # from beforeSubmitPrompt as "block this prompt".
    try:
        code = main()
    except BaseException:
        code = 0
    sys.exit(code or 0)
