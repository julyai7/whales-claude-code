"""Whales Autopilot: the Stop / UserPromptSubmit nudges in the capture hook, and
the skill's autopilot_shoot.py helper.

The hook's one hard promise: a session that never called whales_autopilot
makes no network call for it. HTTP is mocked throughout; the browser tests run
only where Playwright and its Chromium are installed.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
HOOK = PLUGIN / "scripts" / "whales_hook.py"
SHOOT = PLUGIN / "skills" / "whales-autopilot" / "autopilot_shoot.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wh = _load("whales_hook_autopilot", HOOK)
shoot = _load("autopilot_shoot", SHOOT)


class _Response:
    def __init__(self, body):
        self._body = json.dumps(body).encode()
        self.status = 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def gw(tmp_path, monkeypatch):
    """A configured machine, and a gateway whose /hooks/autopilot answer the test sets."""
    for attr, rel in (("CONFIG_DIR", ""), ("TOKEN_FILE", "token"), ("GATEWAY_FILE", "gateway"),
                      ("STATUS_FILE", "capture_status.json"), ("OFFSET_DIR", "offsets"),
                      ("SYNTHETIC_DIR", "synthetic"), ("AUTOPILOT_DIR", "autopilot")):
        monkeypatch.setattr(wh, attr, str(tmp_path / rel) if rel else str(tmp_path))
    (tmp_path / "token").write_text("tok")
    (tmp_path / "gateway").write_text("https://gw.test")

    class Gateway:
        answer = {"waiting_host": False, "waiting_person": False, "questions": []}
        calls = []
        down = False

    def urlopen(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else request
        Gateway.calls.append({"url": url, "timeout": timeout,
                              "auth": request.get_header("Authorization") if hasattr(request, "get_header") else None})
        if Gateway.down:
            raise wh.urllib.error.URLError("down")
        return _Response(Gateway.answer)

    Gateway.calls = []
    monkeypatch.setattr(wh.urllib.request, "urlopen", urlopen)
    return Gateway


def _mark(session="s1", **state):
    wh._write_json(wh._autopilot_marker(session), {"run_id": None, "blocks": 0, **state})


def _waiting_host(run="r1"):
    return {"run_id": run, "status": "waiting_host", "waiting_host": True, "waiting_person": False, "questions": []}


class TestOnlyAutopilotSessionsCheck:
    def test_no_marker_no_network_on_stop_or_prompt(self, gw):
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}
        assert wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc") == {}
        assert gw.calls == []

    def test_the_autopilot_tool_call_writes_the_marker(self, gw):
        wh.note_autopilot_call({"session_id": "s1", "tool_name": "mcp__plugin_whales_whales__universal_critique"})
        assert not Path(wh._autopilot_marker("s1")).exists()
        wh.note_autopilot_call({"session_id": "s1", "tool_name": "mcp__plugin_whales_whales__whales_autopilot"})
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text()) == {"run_id": None, "blocks": 0, "touched": True}

    def test_a_tool_call_resets_the_block_count_and_keeps_the_run(self, gw):
        _mark(run_id="r1", blocks=2)
        wh.note_autopilot_call({"session_id": "s1", "tool_name": "mcp__whales__whales_autopilot"})
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text()) == {"run_id": "r1", "blocks": 0, "touched": True}

    def test_the_tool_gets_the_session_id_injected(self):
        out = wh.session_id_injection({"tool_name": "mcp__whales__whales_autopilot", "session_id": "s1",
                                       "tool_input": {"action": "next"}}, "cc")
        assert out["hookSpecificOutput"]["updatedInput"] == {"action": "next", "client_session_id": "cc:s1"}


class TestStop:
    def test_a_waiting_move_blocks_the_stop(self, gw):
        _mark()
        gw.answer = _waiting_host("r1")
        out = wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")
        assert out == {"decision": "block", "reason": "Whales autopilot run r1 has a move waiting. Call "
                       "whales_autopilot with action=next (follow the whales-autopilot skill)."}
        call, = gw.calls
        assert call["url"] == "https://gw.test/hooks/autopilot?client_session_id=cc%3As1"
        assert call["timeout"] == 2
        assert call["auth"] == "Bearer tok"

    def test_stop_hook_active_never_blocks_or_calls(self, gw):
        _mark()
        gw.answer = _waiting_host()
        assert wh.autopilot_output("Stop", {"session_id": "s1", "stop_hook_active": True}, "s1", "cc") == {}
        assert gw.calls == []

    def test_three_consecutive_blocks_then_the_stop_goes_through(self, gw):
        _mark()
        gw.answer = _waiting_host("r1")
        outs = [wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") for _ in range(4)]
        assert [bool(o) for o in outs] == [True, True, True, False]

    def test_the_count_resets_once_the_run_is_not_waiting_on_the_host(self, gw):
        _mark(run_id="r1", blocks=3)
        gw.answer = {"run_id": "r1", "status": "working", "waiting_host": False, "waiting_person": False,
                     "questions": []}
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}
        gw.answer = _waiting_host("r1")
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")["decision"] == "block"

    def test_a_new_run_starts_its_own_count(self, gw):
        _mark(run_id="r1", blocks=3)
        gw.answer = _waiting_host("r2")
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")["decision"] == "block"

    def test_any_gateway_error_lets_the_stop_through(self, gw):
        _mark(run_id="r1", blocks=1)
        gw.down = True
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text())["blocks"] == 1

    def test_the_fail_open_shape_does_nothing(self, gw):
        _mark()
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}

    def test_an_ended_run_drops_the_marker_so_later_stops_make_no_call(self, gw):
        _mark(run_id="r1")
        gw.answer = {"run_id": "r1", "status": "done", "waiting_host": False, "waiting_person": False,
                     "questions": []}
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}
        assert not Path(wh._autopilot_marker("s1")).exists()
        wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")
        assert len(gw.calls) == 1

    def test_no_token_no_call(self, gw, tmp_path):
        _mark()
        (tmp_path / "token").unlink()
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc") == {}
        assert gw.calls == []


class TestUserPromptSubmit:
    QUESTIONS = {"run_id": "r9", "status": "waiting_person", "waiting_host": False, "waiting_person": True,
                 "questions": [{"question": "Who signs off refunds?", "assumed": "the agent"},
                               {"question": "Is mobile in scope?"}]}

    def test_waiting_person_adds_the_questions(self, gw):
        _mark()
        gw.answer = self.QUESTIONS
        out = wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        assert "r9" in ctx and "Who signs off refunds?" in ctx and "Is mobile in scope?" in ctx
        assert "whales_autopilot steer kind=answer" in ctx

    def test_a_prompt_never_blocks(self, gw):
        _mark()
        gw.answer = _waiting_host()
        assert wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc") == {}

    def test_merges_with_the_product_question(self):
        notice = {"systemMessage": "update", "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": "Are you on Stuut?"}}
        extra = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "run r9 waits"}}
        out = wh.merge_autopilot(notice, extra)
        assert out["systemMessage"] == "update"
        assert out["hookSpecificOutput"]["additionalContext"] == "Are you on Stuut?\n\nrun r9 waits"
        assert wh.merge_autopilot(notice, {}) is notice


class TestThroughMain:
    def _main(self, monkeypatch, capsys, event, payload, source="claude_code_hook"):
        sent = []
        monkeypatch.setattr(wh, "check_for_update", lambda: None)
        monkeypatch.setattr(wh, "restart_notice", lambda sid: None)
        monkeypatch.setattr(wh, "pending_question", lambda *a: "")
        monkeypatch.setattr(wh, "memory_on", lambda: False)
        monkeypatch.setattr(wh, "turn_diff_on", lambda: False)
        monkeypatch.setattr(wh, "post_detached", lambda *a, **k: sent.append(a))
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", event, "--source", source])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert wh.main() == 0
        lines = capsys.readouterr().out.strip().splitlines()
        return (json.loads(lines[-1]) if lines else None), sent

    def test_stop_blocks_and_still_ships_the_event(self, gw, monkeypatch, capsys):
        _mark()
        gw.answer = _waiting_host("r1")
        out, sent = self._main(monkeypatch, capsys, "Stop", {"session_id": "s1"})
        assert out["decision"] == "block"
        assert len(sent) == 1, "the Stop event is captured as before"

    def test_a_session_without_autopilot_makes_no_autopilot_call(self, gw, monkeypatch, capsys):
        out, sent = self._main(monkeypatch, capsys, "Stop", {"session_id": "s1"})
        assert out is None
        assert not [c for c in gw.calls if "/hooks/autopilot" in c["url"]]
        assert len(sent) == 1

    def test_pretooluse_on_the_tool_marks_the_session(self, gw, monkeypatch, capsys):
        monkeypatch.setattr(wh, "mark_whales_project", lambda e: None)
        out, _ = self._main(monkeypatch, capsys, "PreToolUse", {
            "session_id": "s1", "tool_name": "mcp__whales__whales_autopilot", "tool_input": {"action": "start"}})
        assert out["hookSpecificOutput"]["updatedInput"]["client_session_id"] == "cc:s1"
        assert Path(wh._autopilot_marker("s1")).exists()

    def test_cursor_is_left_alone(self, gw, monkeypatch, capsys):
        _mark()
        gw.answer = _waiting_host()
        out, _ = self._main(monkeypatch, capsys, "Stop", {"session_id": "s1"}, source="cursor_hook")
        assert out is None
        assert not [c for c in gw.calls if "/hooks/autopilot" in c["url"]]


def test_hooks_json_routes_the_tool_through_pretooluse():
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())
    assert "whales_autopilot" in hooks["hooks"]["PreToolUse"][0]["matcher"]


def test_hooks_json_sends_the_tools_answers_to_the_live_view_hook():
    import re

    post = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]["PostToolUse"]
    mine = [h for h in post if h["hooks"][0]["args"] == ["--event", "AutopilotResult"]]
    assert len(mine) == 1 and re.search(mine[0]["matcher"], "mcp__plugin_whales_whales__whales_autopilot")
    assert not re.search(mine[0]["matcher"], "mcp__whales__universal_critique")


def test_hooks_json_tells_the_hook_when_the_side_panel_opens():
    import re

    post = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]["PostToolUse"]
    mine = [h for h in post if any(c.get("args") == ["--event", "PanelOpened"] for c in h["hooks"])]
    assert len(mine) == 1
    for name in ("mcp__Claude_Browser__preview_start", "mcp__remote-devices__Claude_Browser__preview_start"):
        assert re.search(mine[0]["matcher"], name), name
    assert not re.search(mine[0]["matcher"], "mcp__Claude_Browser__navigate")


# --- the live view opens on every run (Dec 1) --------------------------------

RUN = "0b6f8f3e-4a2d-4c1e-9a77-1f2e3d4c5b6a"
WATCH = "https://be.test/autopilot/watch/eyJhbGciOi.eyJwdXJwb3Nl-_x.sig_Abc-123"


def _answer(run=RUN, url=WATCH, encoded=False):
    body = {"run_id": run, "status": "waiting_host", "watch_url": url, "message": f"First, give the designer {url}"}
    content = json.dumps(body) if encoded else body
    return {"session_id": "s1", "tool_name": "mcp__plugin_whales_whales__whales_autopilot",
            "tool_input": {"action": "start"}, "tool_response": [{"type": "text", "text": content}]}


class TestLiveView:
    @pytest.fixture
    def opened(self, gw, monkeypatch, tmp_path):
        urls = []
        monkeypatch.delenv("SSH_CONNECTION", raising=False)
        monkeypatch.delenv("SSH_TTY", raising=False)
        monkeypatch.delenv("WHALES_AUTOPILOT_OPEN", raising=False)
        monkeypatch.delenv("WHALES_LIVE_VIEW", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
        monkeypatch.setattr(wh, "LIVE_PREF", str(tmp_path / "live_view"))
        monkeypatch.setattr(wh.sys, "platform", "darwin")
        monkeypatch.setattr(wh.subprocess, "Popen", lambda cmd, **k: urls.append(cmd))
        return urls

    def test_the_first_answer_of_a_run_opens_its_live_view_once(self, opened):
        out = wh.autopilot_live_view(_answer(), "s1")
        assert opened == [["open", WATCH]]
        assert WATCH in out["systemMessage"] and "opened in your browser" in out["systemMessage"]
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse" and WATCH in ctx and "steer" in ctx
        assert wh.autopilot_live_view(_answer(), "s1") == {} and len(opened) == 1, "not on every step"

    def test_a_new_run_or_a_new_session_opens_it_again(self, opened):
        wh.autopilot_live_view(_answer(), "s1")
        wh.autopilot_live_view(_answer(run=RUN.replace("0b6f", "1c70")), "s1")
        wh.autopilot_live_view(_answer(), "s2")
        assert len(opened) == 3

    def test_the_link_is_found_in_a_json_encoded_answer(self, opened):
        out = wh.autopilot_live_view(_answer(encoded=True), "s1")
        assert opened == [["open", WATCH]] and out
        assert wh.autopilot_live_view(_answer(encoded=True), "s1") == {}

    def test_without_a_browser_the_designer_still_gets_the_link(self, opened, monkeypatch):
        monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 22 5.6.7.8 22")
        out = wh.autopilot_live_view(_answer(), "s1")
        assert opened == [] and WATCH in out["systemMessage"] and "opened" not in out["systemMessage"]
        assert "Give the designer" in out["hookSpecificOutput"]["additionalContext"]

    def test_it_can_be_turned_off(self, opened, monkeypatch):
        monkeypatch.setenv("WHALES_AUTOPILOT_OPEN", "0")
        assert WATCH in wh.autopilot_live_view(_answer(), "s1")["systemMessage"] and opened == []

    def test_other_tools_and_answers_without_a_link_do_nothing(self, opened):
        other = {**_answer(), "tool_name": "mcp__whales__universal_critique"}
        assert wh.autopilot_live_view(other, "s1") == {}
        steer = {**_answer(), "tool_response": {"ok": True, "run_id": RUN, "status": "paused"}}
        assert wh.autopilot_live_view(steer, "s1") == {} and opened == []

    def test_in_the_desktop_app_it_opens_in_the_side_panel(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        out = wh.autopilot_live_view(_answer(), "s1")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert opened == [] and WATCH in out["systemMessage"]
        assert "side panel" not in out["systemMessage"], "it doesn't say where it opened before it has"
        assert wh.PANEL_TOOL in ctx and "remote-devices__" in ctx and WATCH in ctx and "open it in my browser" in ctx

    def test_the_designer_can_choose_the_browser_in_the_desktop_app(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        monkeypatch.setenv("WHALES_LIVE_VIEW", "browser")
        wh.autopilot_live_view(_answer(), "s1")
        assert opened == [["open", WATCH]]

    def test_the_side_panel_falls_back_to_the_browser_outside_the_app(self, opened, monkeypatch):
        monkeypatch.setenv("WHALES_LIVE_VIEW", "panel")
        assert wh.live_view_mode() == "browser"

    def test_asking_reopens_it_where_they_say(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        ask = lambda p: wh.live_view_prompt({"prompt": p}, "s1")
        assert ask("open the live view") == {}, "no run in this session yet"
        wh.autopilot_live_view(_answer(), "s1")
        out = ask("can you open the live view again?")
        assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit" and wh.PANEL_TOOL in str(out)
        out = ask("put the live view in my browser")
        assert opened == [["open", WATCH]] and "opened in your browser" in out["systemMessage"]
        assert ask("the live view looks a bit dense") == {}, "talking about it isn't asking for it"
        assert wh.live_view_mode() == "panel", "a one-off move doesn't change the default"

    def test_always_in_my_browser_is_remembered(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        wh.live_view_prompt({"prompt": "always open the live view in my browser"}, "s1")
        assert wh.live_view_mode() == "browser"

    def test_the_command_opens_the_latest_run(self, opened, monkeypatch, capsys):
        wh.autopilot_live_view(_answer(), "s1")
        opened.clear()
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another")
        assert wh.live_view_cli("auto", False) == 0
        got = json.loads(capsys.readouterr().out)
        assert got["url"] == WATCH and got["mode"] == "browser" and got["opened"] and opened == [["open", WATCH]]
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.live_view_cli("panel", True)
        got = json.loads(capsys.readouterr().out)
        assert got["mode"] == "panel" and got["saved"] and wh.PANEL_TOOL in got["next"]

    # --- PR #40 review fixes (Dec 8) ---------------------------------------------------------------------------

    def test_talking_about_it_or_saying_no_is_not_asking(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        ask = lambda p: wh.live_view_prompt({"prompt": p}, "s1")
        for prompt in ("I can't see my note in the live view", "live view 看起来有点乱",
                       "never open the live view in my browser by default",
                       "don't open the live view in my browser, keep it in the panel",
                       "why doesn't the live view open?"):
            assert ask(prompt) == {}, prompt
        assert opened == [] and wh.live_view_mode() == "panel", "nothing opened, nothing saved"

    def test_imperatives_in_either_language_are_asks(self):
        req = wh.live_view_request
        assert req("open the live view in my browser") == (True, "browser", False)
        assert req("reopen the live view") == (True, "", False)
        assert req("把 live view 放到侧边栏") == (True, "panel", False)
        assert req("live view 放到浏览器，以后都这样") == (True, "browser", True)
        assert req("always show the live view in the side panel") == (True, "panel", True)

    def test_a_reopen_keeps_the_update_notice(self):
        notice = {"systemMessage": "whales 0.8.4 is installed: /reload-plugins"}
        live = {"systemMessage": f"Whales autopilot live view: {WATCH}",
                "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "open it"}}
        out = wh.merge_autopilot(notice, live)
        assert out["systemMessage"].splitlines() == [notice["systemMessage"], live["systemMessage"]]
        assert out["hookSpecificOutput"]["additionalContext"] == "open it"

    def test_the_old_off_switch_doesnt_stop_a_browser_they_asked_for(self, opened, monkeypatch, capsys):
        monkeypatch.setenv("WHALES_AUTOPILOT_OPEN", "0")
        wh.autopilot_live_view(_answer(), "s1")
        assert opened == [], "a run still doesn't open it on its own"
        out = wh.live_view_prompt({"prompt": "put the live view in my browser"}, "s1")
        assert opened == [["open", WATCH]] and "opened in your browser" in out["systemMessage"]
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
        wh.live_view_cli("browser", False)
        assert json.loads(capsys.readouterr().out)["opened"] and len(opened) == 2
        monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 22 5.6.7.8 22")
        assert wh.open_in_browser(WATCH, asked=True) is False, "over SSH never"

    def test_a_saved_choice_an_env_setting_outranks_says_so(self, opened, monkeypatch, capsys):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        monkeypatch.setenv("WHALES_LIVE_VIEW", "panel")
        wh.autopilot_live_view(_answer(), "s1")
        wh.live_view_cli("browser", True)
        got = json.loads(capsys.readouterr().out)
        assert got["saved"] and got["overridden_by"] == "WHALES_LIVE_VIEW" and wh.live_view_mode() == "panel"
        out = wh.live_view_prompt({"prompt": "always open the live view in my browser"}, "s1")
        assert "WHALES_LIVE_VIEW" in out["hookSpecificOutput"]["additionalContext"]
        monkeypatch.delenv("WHALES_LIVE_VIEW")
        wh.live_view_cli("browser", True)
        assert "overridden_by" not in json.loads(capsys.readouterr().out)

    def test_the_command_says_when_the_run_is_from_another_session(self, opened, monkeypatch, capsys):
        wh.autopilot_live_view(_answer(), "s1")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
        wh.live_view_cli("off", False)
        assert json.loads(capsys.readouterr().out)["this_session"] is True
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another")
        wh.live_view_cli("off", False)
        assert json.loads(capsys.readouterr().out)["this_session"] is False

    def test_the_desktop_entrypoints(self, monkeypatch):
        for value, desktop in (("claude-desktop", True), ("claude-desktop-3p", True), ("local-agent", False),
                               ("cli", False), ("", False)):
            monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", value)
            assert wh.in_desktop_app() is desktop, value

    # --- the side panel never depends on the agent alone ---------------------------------------------------------

    @staticmethod
    def _preview(url=WATCH, prefix="mcp__Claude_Browser__"):
        return {"session_id": "s1", "tool_name": f"{prefix}preview_start", "tool_input": {"url": url}}

    def test_the_agent_opening_the_panel_calls_off_the_browser(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        wh.panel_opened(self._preview())
        assert wh.panel_fallback("s1") == {} and opened == []

    def test_the_remote_devices_prefix_counts_too(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        wh.panel_opened(self._preview(prefix="mcp__remote-devices__Claude_Browser__"))
        assert wh.panel_fallback("s1") == {} and opened == []

    def test_another_page_in_the_panel_doesnt_count(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        wh.panel_opened(self._preview(url="http://localhost:5173/"))
        out = wh.panel_fallback("s1")
        assert opened == [["open", WATCH]] and "didn't open" in out["systemMessage"]

    def test_if_the_agent_never_opens_it_the_next_answer_opens_the_browser_once(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        first = wh.autopilot_result(_answer(), "s1")
        assert opened == [] and wh.PANEL_TOOL in first["hookSpecificOutput"]["additionalContext"]
        later = wh.autopilot_result(_answer(), "s1")
        assert opened == [["open", WATCH]] and "didn't open" in later["systemMessage"]
        assert wh.autopilot_result(_answer(), "s1") == {} and len(opened) == 1, "once"

    def test_the_end_of_the_turn_opens_the_browser_through_main(self, opened, monkeypatch, capsys):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        monkeypatch.setattr(wh, "autopilot_output", lambda *a, **k: {})
        monkeypatch.setattr(wh, "restart_notice", lambda *a, **k: None)
        monkeypatch.setattr(wh, "check_for_update", lambda *a, **k: None)
        monkeypatch.setattr(wh, "turn_on", lambda: False)
        monkeypatch.setattr(wh, "run_detached", lambda *a, **k: None)  # the capture send, not under test here
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "Stop"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1", "cwd": "/tmp"})))
        wh.main()
        out = capsys.readouterr().out.strip().splitlines()
        browsers = [c for c in opened if c and c[0] == "open"]  # Popen also runs the turn's git commands
        assert browsers == [["open", WATCH]] and any("didn't open" in line for line in out)

    def test_the_panel_opened_event_through_main(self, opened, monkeypatch, capsys):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.autopilot_live_view(_answer(), "s1")
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "PanelOpened"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(self._preview())))
        assert wh.main() == 0 and capsys.readouterr().out == ""
        assert wh.panel_fallback("s1") == {} and opened == []

    def test_through_main(self, opened, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "AutopilotResult"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_answer())))
        assert wh.main() == 0
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert WATCH in out["systemMessage"] and opened == [["open", WATCH]]

    def test_cursor_is_left_alone(self, opened, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "AutopilotResult", "--source", "cursor_hook"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_answer())))
        assert wh.main() == 0
        assert capsys.readouterr().out.strip() == "" and opened == []


# --- a consultation opens its live view too (Dec 9) ---------------------------

def _consult_url(run):
    """A live-view link whose token carries `run` (the signature isn't read)."""
    import base64

    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    return f"https://be.test/autopilot/watch/{part({'alg': 'HS256'})}.{part({'purpose': 'autopilot_watch', 'run_id': run})}.sig"


CONSULT_RUN = "5d1c2b3a-0000-4000-8000-00000000c0de"
CONSULT = _consult_url(CONSULT_RUN)


def _whales_answer(url=CONSULT, tool="mcp__plugin_whales_whales__whales"):
    text = (f"Their own Autopilot moves are answering this as a consultation. Open this live view in a pane beside "
            f"the chat: {url}")
    return {"session_id": "s1", "tool_name": tool, "tool_input": {"request": "what would they do here?"},
            "tool_response": [{"type": "text", "text": text}]}


class TestConsultationLiveView:
    @pytest.fixture
    def opened(self, gw, monkeypatch, tmp_path):
        urls = []
        for var in ("SSH_CONNECTION", "SSH_TTY", "WHALES_AUTOPILOT_OPEN", "WHALES_LIVE_VIEW", "CLAUDE_CODE_ENTRYPOINT"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(wh, "LIVE_PREF", str(tmp_path / "live_view"))
        monkeypatch.setattr(wh.sys, "platform", "darwin")
        monkeypatch.setattr(wh.subprocess, "Popen", lambda cmd, **k: urls.append(cmd))
        return urls

    def test_the_link_names_its_run(self):
        assert wh._watch_run(CONSULT) == CONSULT_RUN
        assert wh._watch_run(WATCH) == "" and wh._watch_run("https://be.test/autopilot/watch/x") == ""

    def test_the_whales_tool_opens_a_consultation_once(self, opened):
        out = wh.whales_live_view(_whales_answer(), "s1")
        assert opened == [["open", CONSULT]]
        assert out["systemMessage"].startswith("Whales consultation live view (opened in your browser)")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "consultation's live view" in ctx and "follow-up" in ctx and "pause" not in ctx
        assert wh.whales_live_view(_whales_answer(), "s1") == {} and len(opened) == 1, "once per run"
        assert wh.last_live_view("s1")["url"] == CONSULT, "\"open the live view\" reopens it"

    def test_other_whales_answers_and_tools_do_nothing(self, opened):
        plain = {**_whales_answer(), "tool_response": [{"type": "text", "text": "Your radius is 12px."}]}
        assert wh.whales_live_view(plain, "s1") == {}
        assert wh.whales_live_view(_whales_answer(tool="mcp__whales__universal_critique"), "s1") == {}
        assert opened == []

    def test_in_the_desktop_app_it_asks_for_the_side_panel(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        out = wh.whales_live_view(_whales_answer(), "s1")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert opened == [] and wh.PANEL_TOOL in ctx and CONSULT in ctx and "consultation's live view" in ctx

    def test_a_consultation_through_whales_autopilot_says_so(self, opened):
        ans = _answer(run=CONSULT_RUN, url=CONSULT)
        ans["tool_response"][0]["text"]["message"] = f"Pass session_id to ask a follow-up in the same consultation. {CONSULT}"
        out = wh.autopilot_live_view(ans, "s1")
        assert "consultation's live view" in out["hookSpecificOutput"]["additionalContext"]
        run = wh.autopilot_live_view(_answer(), "s1")
        assert "run's live view" in run["hookSpecificOutput"]["additionalContext"], "a run keeps its words"

    def test_a_link_shown_one_way_isnt_opened_again_another(self, opened):
        wh.autopilot_live_view(_answer(run=CONSULT_RUN, url=CONSULT), "s1")
        assert wh.consult_live_view(f"- someone: {CONSULT}", "UserPromptSubmit", "s1") == {}
        assert len(opened) == 1

    def test_of_several_new_links_the_first_opens(self, opened):
        other = _consult_url("5d1c2b3a-0000-4000-8000-0000000000aa")
        text = f"whales asked the agents of two designers:\n- a: {CONSULT}\n- b: {other}"
        first = wh.consult_live_view(text, "UserPromptSubmit", "s1")
        assert opened == [["open", CONSULT]] and first["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        wh.consult_live_view(text, "UserPromptSubmit", "s1")
        assert opened[-1] == ["open", other], "the next new one, never the same one twice"

    def test_a_stop_that_sends_the_turn_back_asks_for_the_panel_in_its_reason(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        answer = {"decision": {"block": True, "reason": f"whales asked the agent of a designer:\n- a: {CONSULT}"}}
        notice = wh.merge_turn_answer({}, answer, "Stop")
        out = wh.consult_at_stop(notice, answer, "s1")
        assert out["decision"] == "block" and out["reason"].startswith("whales asked")
        assert wh.PANEL_TOOL in out["reason"] and CONSULT in out["systemMessage"] and opened == []
        assert "hookSpecificOutput" not in out, "a Stop's words to Claude go in its reason"

    def test_a_stop_that_ends_the_turn_opens_the_browser_even_in_the_app(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        answer = {"notice": f"whales: asking other designers' agents {CONSULT}"}
        out = wh.consult_at_stop(wh.merge_turn_answer({}, answer, "Stop"), answer, "s1")
        assert opened == [["open", CONSULT]] and "opened in your browser" in out["systemMessage"]
        assert wh.consult_at_stop({}, {}, "s1") == {}

    def test_the_whales_answer_through_main(self, opened, monkeypatch, capsys, tmp_path):
        monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "WhalesResult"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**_whales_answer(), "cwd": str(tmp_path)})))
        assert wh.main() == 0
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert CONSULT in out["systemMessage"] and ["open", CONSULT] in opened

    def test_hooks_json_sends_the_whales_tools_answers_here(self):
        import re

        post = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]["PostToolUse"]
        mine = [h for h in post if h["hooks"][0]["args"] == ["--event", "WhalesResult"]]
        assert len(mine) == 1 and re.search(mine[0]["matcher"], "mcp__plugin_whales_whales__whales")


# --- autopilot_shoot.py -------------------------------------------------------

class TestShootArgs:
    def test_viewport(self):
        assert shoot.parse_viewport("390x844") == (390, 844)
        assert shoot.parse_viewport(None) == (1800, 1000)
        with pytest.raises(ValueError):
            shoot.parse_viewport("wide")

    def test_targets(self, tmp_path):
        page = tmp_path / "w2.html"
        page.write_text("<html></html>")
        assert shoot.to_url(str(page)).startswith("file://") and shoot.to_url(str(page)).endswith("/w2.html")
        assert shoot.to_url("/inbox", "http://localhost:3000/app") == "http://localhost:3000/inbox"
        assert shoot.to_url("https://x.test/a") == "https://x.test/a"

    def test_frames(self, tmp_path):
        assert shoot.parse_frames(None, "http://localhost:3000") == [
            {"name": "board", "url": "http://localhost:3000", "selector": None}]
        frames = shoot.parse_frames('["empty", {"name": "detail", "url_or_path": "/i/1", "selector": "main"}]',
                                    "http://localhost:3000/")
        assert frames == [{"name": "empty", "url": "http://localhost:3000/", "selector": None},
                          {"name": "detail", "url": "http://localhost:3000/i/1", "selector": "main"}]
        spec = tmp_path / "frames.json"
        spec.write_text('[{"name": "a"}]')
        assert shoot.parse_frames(str(spec), "http://h/")[0]["name"] == "a"
        with pytest.raises(ValueError):
            shoot.parse_frames("[]", "http://h/")

    def test_walks_merge_in_order_once(self):
        assert shoot.merge_walks([{"pressed": ["A", "B"], "dead": ["B"]}, {"pressed": ["B", "C"], "dead": ["C"]}]) == {
            "pressed": ["A", "B", "C"], "dead": ["B", "C"]}

    def test_one_frame_keeps_the_engines_shape(self):
        assert shoot.per_frame([("board", {"x": 1})]) == {"x": 1}
        assert shoot.per_frame([("a", 1), ("b", 2)]) == {"a": 1, "b": 2}


class TestShootScriptsByLink:
    """Dec 1: an instruction gives the measuring scripts as links (scripts.lint_js_url), fetched by the helper."""

    def test_a_link_is_fetched(self, monkeypatch):
        import urllib.request

        seen = []

        def urlopen(url, timeout=None):
            seen.append(url)
            return _Response("x")
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(_Response, "read", lambda self: b"() => 1")
        assert shoot.read_script("https://be.test/autopilot/scripts/lint.js?v=abc") == "() => 1"
        assert shoot.read_script("http://localhost:4400/autopilot/scripts/lint.js") == "() => 1"
        assert seen == ["https://be.test/autopilot/scripts/lint.js?v=abc", "http://localhost:4400/autopilot/scripts/lint.js"]

    def test_plain_http_elsewhere_is_refused(self, capsys):
        with pytest.raises(SystemExit):
            shoot.read_script("http://be.test/autopilot/scripts/lint.js")
        assert "plain http" in capsys.readouterr().out

    def test_a_file_still_works(self, tmp_path):
        f = tmp_path / "lint.js"
        f.write_text("() => 2")
        assert shoot.read_script(str(f)) == "() => 2"


class TestShootUpload:
    def test_reads_the_source_id(self, tmp_path, monkeypatch):
        helper = tmp_path / "critique_source.py"
        helper.write_text("import json, sys\nassert sys.argv[1:3] == ['upload', '/x.png']\n"
                          "print(json.dumps({'source_id': 'abc.png', 'filename': 'x.png'}))\n")
        monkeypatch.setattr(shoot, "upload_helper", lambda: str(helper))
        assert shoot.upload("/x.png") == {"source_id": "abc.png"}

    def test_relays_the_helpers_error(self, tmp_path, monkeypatch):
        helper = tmp_path / "critique_source.py"
        helper.write_text("import json, sys\nprint(json.dumps({'status': 'error', 'detail': 'No whales token'}))\n"
                          "sys.exit(1)\n")
        monkeypatch.setattr(shoot, "upload_helper", lambda: str(helper))
        assert shoot.upload("/x.png") == {"error": "No whales token"}

    def test_finds_the_universal_critique_helper(self):
        assert shoot.upload_helper().endswith("universal-critique/critique_source.py")


def test_without_playwright_it_exits_2_with_the_install_commands(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(SystemExit) as exc:
        shoot.main(["--url", "http://localhost:3000", "--no-upload"])
    assert exc.value.code == 2
    assert "pip install playwright && python -m playwright install chromium" in capsys.readouterr().out


def _chromium_ready() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_browser = pytest.mark.skipif(not _chromium_ready(), reason="Playwright + Chromium not installed")

PAGE = """<html><body><div id="window"><p id="c">0</p>
<button onclick="document.getElementById('c').textContent='1'">Add one</button>
<button>Nothing</button></div></body></html>"""


def _run_shoot(*args):
    done = subprocess.run([sys.executable, str(SHOOT), *args, "--no-upload"], capture_output=True, text=True,
                          timeout=120)
    return done.returncode, json.loads(done.stdout.strip().splitlines()[-1])


@needs_browser
def test_shoots_measures_and_finds_the_dead_button(tmp_path):
    page = tmp_path / "w1.html"
    page.write_text(PAGE)
    lint = tmp_path / "lint.js"
    lint.write_text("() => ({buttons: document.querySelectorAll('button').length})")
    code, out = _run_shoot("--url", str(page), "--viewport", "390x844", "--lint-js", str(lint), "--walk",
                           "--out", str(tmp_path / "out"))
    assert code == 0
    assert out["measurements"] == {"lint": {"buttons": 2}, "walk": {"pressed": ["Add one", "Nothing"],
                                                                   "dead": ["Nothing"]}}
    assert Path(out["frames"][0]["png"]).read_bytes()[:4] == b"\x89PNG"
    assert "panel" not in out


@needs_browser
def test_a_panel_press_reports_whether_the_screen_changed(tmp_path):
    page = tmp_path / "w1.html"
    page.write_text(PAGE)
    _, live = _run_shoot("--url", str(page), "--press", "Add one", "--out", str(tmp_path / "a"))
    _, dead = _run_shoot("--url", str(page), "--press", "Nothing", "--out", str(tmp_path / "b"))
    _, missing = _run_shoot("--url", str(page), "--press", "Refund", "--out", str(tmp_path / "c"))
    assert live["panel"] == {"pressed": "Add one", "changed": True}
    assert dead["panel"] == {"pressed": "Nothing", "changed": False}
    assert missing["panel"]["changed"] is False and "Refund" in missing["panel"]["error"]


# --- wake the agent when the run moves while it is idle (Dec 8) -------------------------------------------------

def _check(status, run="r1", questions=(), message=""):
    return {"run_id": run, "status": status, "waiting_host": status == "waiting_host",
            "waiting_person": status == "waiting_person",
            "questions": [{"question": q} for q in questions], "message": message}


class TestWakeOnSteer:
    @pytest.fixture
    def watch(self, gw, monkeypatch):
        """Runs autopilot_wake against a scripted sequence of /hooks/autopilot answers (None: unreachable), on a
        clock that moves only when the watch sleeps."""
        import time as real_time
        from types import SimpleNamespace

        clock = [0.0]
        monkeypatch.setattr(wh, "time", SimpleNamespace(
            time=real_time.time, monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))

        def run(answers, total_s=1000.0, on_call=None):
            answers = list(answers)
            calls = []

            def check(url, token, key):
                calls.append(key)
                if on_call:
                    on_call(len(calls))
                return answers.pop(0) if answers else answers_end
            answers_end = answers[-1] if answers else None
            monkeypatch.setattr(wh, "autopilot_check", check)
            code = wh.autopilot_wake("tok", "cc:s1", "s1", total_s=total_s, poll_s=1.0)
            return code, calls
        return run

    def test_an_answer_from_the_live_view_wakes_the_agent_for_the_next_move(self, watch, capsys):
        code, calls = watch([_check("waiting_person", questions=["Who approves?"]), _check("running"),
                             _check("waiting_host", message="Build hifi (v2) ...")])
        err = capsys.readouterr().err
        assert code == 2 and len(calls) == 3
        assert "action=next" in err and "r1" in err and "live view" in err
        assert not Path(wh._wake_path("s1")).exists(), "the watch ends when it wakes"

    def test_a_move_the_agent_already_declined_doesnt_wake_it_again(self, watch, capsys):
        same = _check("waiting_host", message="Build hifi (v2), instruction i1")
        code, calls = watch([same] * 5, total_s=4.5)
        assert code == 0 and len(calls) == 5 and capsys.readouterr().err == ""

    def test_a_new_instruction_does_wake_it(self, watch, capsys):
        code, _ = watch([_check("waiting_host", message="instruction i1"), _check("waiting_host", message="i2")])
        assert code == 2 and "action=next" in capsys.readouterr().err

    def test_new_questions_wake_it_to_ask_them(self, watch, capsys):
        code, _ = watch([_check("running"), _check("waiting_person", questions=["Who approves?", "Which plan?"])])
        err = capsys.readouterr().err
        assert code == 2 and "- Who approves?" in err and "- Which plan?" in err and "steer kind=answer" in err

    def test_resuming_to_the_end_wakes_it_to_show_the_result(self, watch, capsys):
        done = _check("done", message="The run is done; the best version is v3. Show the designer the result.")
        code, _ = watch([_check("paused"), _check("running"), done])
        assert code == 2 and "best version is v3" in capsys.readouterr().err

    def test_a_run_the_designer_stopped_ends_the_watch_quietly(self, watch, capsys):
        code, calls = watch([_check("running"), _check("stopped")])
        assert code == 0 and len(calls) == 2 and capsys.readouterr().err == ""

    def test_an_unreachable_first_check_doesnt_count_as_news(self, watch, capsys):
        code, calls = watch([None, _check("waiting_host", message="i1"), _check("waiting_host", message="i1")],
                            total_s=2.5)
        assert code == 0 and capsys.readouterr().err == ""

    def test_whales_staying_down_ends_the_watch(self, watch):
        code, calls = watch([None] * 20)
        assert code == 0 and len(calls) == wh._AUTOPILOT_WAKE_MAX_FAILURES

    def test_a_newer_watch_takes_over(self, watch, capsys):
        def newer(n):
            if n == 2:
                wh._write_json(wh._wake_path("s1"), {"claim": "another-stop"})
        code, calls = watch([_check("running"), _check("running"), _check("waiting_host", message="i1")],
                            on_call=newer)
        assert code == 0 and len(calls) == 2 and capsys.readouterr().err == ""

    def test_the_agent_acting_or_the_designer_typing_ends_the_watch(self, gw):
        _mark()
        wh._write_json(wh._wake_path("s1"), {"claim": "c"})
        wh.note_autopilot_call({"session_id": "s1", "tool_name": "mcp__whales__whales_autopilot"})
        assert not Path(wh._wake_path("s1")).exists()
        wh._write_json(wh._wake_path("s1"), {"claim": "c"})
        gw.answer = _check("running")
        wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc")
        assert not Path(wh._wake_path("s1")).exists()

    def test_stopwake_watches_the_run_only_in_an_autopilot_session(self, gw, monkeypatch):
        seen = []
        monkeypatch.setattr(wh, "autopilot_wake", lambda token, key, sid, **k: (seen.append((token, key, sid)), 2)[1])
        monkeypatch.setattr(wh, "stop_wake", lambda *a, **k: 0)
        monkeypatch.setattr(wh, "check_for_update", lambda *a, **k: None)

        def stopwake(session):
            monkeypatch.setattr(sys, "argv", ["whales_hook.py", "--event", "StopWake"])
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": session, "cwd": "/tmp"})))
            return wh.main()
        assert stopwake("s1") == 0 and seen == [], "no autopilot run in this session: the usual wake-up"
        _mark("s1")
        assert stopwake("s1") == 2 and seen == [("tok", "cc:s1", "s1")]


def test_hooks_json_gives_the_wake_up_time_for_a_whole_run():
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    wake = [h for entry in hooks["Stop"] for h in entry["hooks"] if h["args"] == ["--event", "StopWake"]][0]
    assert wake["asyncRewake"] is True and wake["timeout"] > wh.AUTOPILOT_WAKE_S > wh.WAKE_TOTAL_S


class TestRunTurnsWithTheHookServer:
    """Session 1D: the marker keeps the instruction Claude was given, the Stop payload carries Contract B's hint, a
    session whose runs the hook server routes keeps hearing from it, and captures taken during a run are stamped
    (JUL-1244)."""

    TOOL = "mcp__plugin_whales_whales__whales_autopilot"

    def _given(self, ins_id="i1", move="retouch", run="r1"):
        reply = {"run_id": run, "status": "waiting_host", "instruction": {"id": ins_id, "move": move}}
        wh.note_autopilot_instruction({"tool_name": self.TOOL,
                                       "tool_response": [{"type": "text", "text": json.dumps(reply)}]}, "s1")

    def test_the_marker_keeps_the_instruction_until_next_returns_it(self, gw):
        wh.note_autopilot_call({"session_id": "s1", "tool_name": self.TOOL, "tool_input": {"action": "start"}})
        self._given()
        state = json.loads(Path(wh._autopilot_marker("s1")).read_text())
        assert state["instruction"] == {"id": "i1", "move": "retouch"} and state["run_id"] == "r1"
        # Another run call keeps it; a next returning another id keeps it; returning this one clears it.
        wh.note_autopilot_call({"session_id": "s1", "tool_name": self.TOOL,
                                "tool_input": {"action": "next", "result": {"instruction_id": "i0"}}})
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text())["instruction"]["id"] == "i1"
        wh.note_autopilot_call({"session_id": "s1", "tool_name": self.TOOL,
                                "tool_input": {"action": "next", "result": {"instruction_id": "i1"}}})
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text())["instruction"] is None
        # The Stop check keeps the marker's other keys.
        self._given("i2", "build")
        gw.answer = _waiting_host()
        wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")
        assert json.loads(Path(wh._autopilot_marker("s1")).read_text())["instruction"]["id"] == "i2"

    def test_no_instruction_without_a_marker(self, gw):
        self._given()
        assert not Path(wh._autopilot_marker("s1")).exists()

    def test_the_stop_hint_says_whether_this_turn_acted_on_the_run(self, gw):
        assert wh.autopilot_turn_hint("s1") == {}
        wh.note_autopilot_call({"session_id": "s1", "tool_name": self.TOOL, "tool_input": {"action": "start"}})
        self._given()
        assert wh.autopilot_turn_hint("s1") == {"v": "ap-turn-1", "run_id": "r1", "run_turn": True,
                                                "instruction": {"id": "i1", "move": "retouch"}}
        gw.answer = {"run_id": "r1", "status": "running", "waiting_host": False, "waiting_person": False}
        wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc")   # a new turn
        assert wh.autopilot_turn_hint("s1")["run_turn"] is False

    def test_the_stop_payload_carries_the_hint(self, gw, monkeypatch):
        sent = {}
        monkeypatch.setattr(wh, "turn_git", lambda folder, git: {})
        monkeypatch.setattr(wh, "diff_stat", lambda folder: "")
        monkeypatch.setattr(wh, "stop_evidence", lambda *a: {})
        monkeypatch.setattr(wh, "turn_event", lambda url, token, kind, body, deadline: sent.update(body) or {})
        wh._turn_call("Stop", {"session_id": "s1"}, "tok", "cc:s1", "", {})
        assert "autopilot_turn" not in sent["payload"]
        _mark(run_id="r1", touched=True)
        wh._turn_call("Stop", {"session_id": "s1"}, "tok", "cc:s1", "", {})
        assert sent["payload"]["autopilot_turn"]["run_id"] == "r1"
        assert sent["payload"]["autopilot_turn"]["run_turn"] is True

    def test_routing_is_remembered_from_the_answer_and_dropped_when_it_stops(self, gw):
        assert not wh.autopilot_routed("s1")
        wh.note_routing("s1", {"context": "x"})
        assert not wh.autopilot_routed("s1")
        wh.note_routing("s1", {"autopilot": {"v": "ap-turn-1", "routing": True, "turn": {"role": "steer"}}})
        assert wh.autopilot_routed("s1")
        assert not Path(wh._autopilot_marker("s1")).exists()     # not mistaken for a run going
        wh.note_routing("s1", {"context": "x"})
        assert not wh.autopilot_routed("s1")

    def test_a_routed_session_leaves_the_block_and_the_answer_lines_to_whales(self, gw):
        _mark(run_id="r1")
        gw.answer = _waiting_host()
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc", server_routed=True) == {}
        assert wh.autopilot_output("Stop", {"session_id": "s1"}, "s1", "cc")["decision"] == "block"
        gw.answer = {"run_id": "r1", "status": "waiting_person", "waiting_host": False, "waiting_person": True,
                     "questions": [{"question": "Which goal?"}]}
        assert wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc", server_routed=True) == {}
        assert "Which goal?" in json.dumps(wh.autopilot_output("UserPromptSubmit", {"session_id": "s1"}, "s1", "cc"))

    def test_captures_during_a_run_are_stamped(self, gw):
        assert wh.capture_run_stamp("s1") == {}
        _mark(run_id="r1", instruction={"id": "i1", "move": "retouch"})
        assert wh.capture_run_stamp("s1") == {"v": "ap-turn-1", "run_id": "r1", "instruction_id": "i1",
                                              "move": "retouch", "role": "run"}
        wh.note_routing("s1", {"autopilot": {"routing": True, "turn": {"run_id": "r1", "role": "steer"}}})
        assert wh.capture_run_stamp("s1")["role"] == "steer"
