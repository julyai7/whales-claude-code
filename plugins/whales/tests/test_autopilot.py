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
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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

    @pytest.mark.parametrize("tool_input", [{"action": "next"}, {"action": "next", "client_session_id": "none"},
                                            {"action": "next", "client_session_id": "cc:s1"}])
    def test_in_auto_mode_the_call_is_never_changed(self, tool_input):
        """JUL-1272: auto mode reviews the input Claude wrote and refuses the call when a hook changes it, so the hook
        leaves it alone there, and never approves it on the designer's behalf."""
        out = wh.session_id_injection({"tool_name": "mcp__whales__whales_autopilot", "session_id": "s1",
                                       "permission_mode": "auto", "tool_input": tool_input}, "cc")
        assert out is None
        for mode in ("default", "acceptEdits", "plan", None):
            out = wh.session_id_injection({"tool_name": "mcp__whales__whales_autopilot", "session_id": "s1",
                                           "permission_mode": mode, "tool_input": tool_input}, "cc")
            assert out is None or (out["hookSpecificOutput"]["updatedInput"]["client_session_id"] == "cc:s1"
                                   and "permissionDecision" not in out["hookSpecificOutput"])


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
        assert "whales_autopilot steer kind=answer" in ctx and "AskUserQuestion" in ctx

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

    OFFER = "https://gw.test/autopilot/watch/eyJ.abc_-1"
    RUN = "0b5f1a2c-1111-4222-8333-444455556666"

    def test_an_offered_plan_opens_in_the_side_panel_as_the_offer_is_made(self, opened, monkeypatch):
        # Dec 14 (Eun): B-3 offered a designer's process and nothing rendered: only a run's start opened the pane.
        # The offer is whales' one canvas now (a proposed run), so it opens like any live view.
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        out = wh.answer_live_view({"context": "x", "live_view": self.OFFER, "live_view_kind": "offer",
                                   "live_view_run_id": self.RUN}, "s1")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit" and opened == []
        assert wh.PANEL_TOOL in ctx and self.OFFER in ctx and "offered plan" in ctx and "says yes" in ctx
        assert "steer" not in ctx, "no run to steer yet"
        assert wh.last_live_view("s1")["url"] == self.OFFER, "the session's live view: 'open it in my browser' works"

    def test_the_offers_run_starting_does_not_open_it_again(self, opened):
        wh.answer_live_view({"live_view": self.OFFER, "live_view_kind": "offer", "live_view_run_id": self.RUN}, "s1")
        assert opened == [["open", self.OFFER]]
        started = {"tool_name": "mcp__whales__whales_autopilot",
                   "tool_response": {"run_id": self.RUN, "watch_url": "https://gw.test/autopilot/watch/new.tok"}}
        assert wh.autopilot_live_view(started, "s1") == {} and opened == [["open", self.OFFER]]
        assert wh.last_live_view("s1")["url"] == "https://gw.test/autopilot/watch/new.tok"

    def test_in_the_side_panel_the_offers_yes_opens_the_run_once(self, opened, monkeypatch):
        # Dec 15 (Eun): the offer's panel opens only if the agent opens it, so the yes opens the run there.
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        wh.answer_live_view({"live_view": self.OFFER, "live_view_kind": "offer", "live_view_run_id": self.RUN}, "s1")
        started = {"tool_name": "mcp__whales__whales_autopilot",
                   "tool_response": {"run_id": self.RUN, "watch_url": "https://gw.test/autopilot/watch/new.tok"}}
        out = wh.autopilot_live_view(started, "s1")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse" and opened == []
        assert wh.PANEL_TOOL in ctx and "new.tok" in ctx and "steer" in ctx
        assert wh.autopilot_live_view(started, "s1") == {}, "not on every later answer"

    def test_the_link_is_always_given_in_the_reply_too(self, opened, monkeypatch):
        # Dec 15: opened or not, the designer gets the link to open elsewhere or by hand.
        for entry in ("claude-desktop", ""):
            monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entry)
            for kind in ("run", "offer", "consult", "council"):
                ctx = wh.show_live_view(WATCH, wh.live_view_mode(), "PostToolUse", "s1",
                                        kind=kind)["hookSpecificOutput"]["additionalContext"]
                assert "link in your reply as well" in ctx and ctx.rstrip().endswith(WATCH), (entry, kind)

    def test_a_run_without_an_offer_opens_once_in_the_side_panel(self, opened, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        assert wh.autopilot_live_view(_answer(), "s1")
        assert wh.autopilot_live_view(_answer(), "s1") == {}

    def test_a_council_opens_with_its_own_words(self, opened):
        url = self.OFFER + "/council"
        out = wh.answer_live_view({"live_view": url, "live_view_kind": "council"}, "s1")
        assert opened == [["open", url]] and "Whales council (opened in your browser)" in out["systemMessage"]
        assert "side by side" in out["hookSpecificOutput"]["additionalContext"]
        assert wh.answer_live_view({"live_view": url, "live_view_kind": "council"}, "s1") == {}, "once"

    def test_an_offered_plan_opens_in_the_browser_outside_the_app(self, opened):
        out = wh.answer_live_view({"live_view": self.OFFER}, "s1")
        assert opened == [["open", self.OFFER]] and "Whales plan (opened in your browser)" in out["systemMessage"]

    def test_no_live_view_or_a_strange_link_opens_nothing(self, opened):
        assert wh.answer_live_view({"context": "x"}, "s1") == {}
        assert wh.answer_live_view({"live_view": "https://evil.test/x"}, "s1") == {}
        assert wh.answer_live_view({"live_view": "http://gw.test/autopilot/watch/abc"}, "s1") == {}
        assert wh.answer_live_view({"live_view": "https://gw.test/autopilot/offer/abc"}, "s1") == {}
        assert wh.answer_live_view({"live_view": self.OFFER + "/x"}, "s1") == {}
        assert wh.answer_live_view({"live_view": self.OFFER}, "") == {} and opened == []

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


def _no_playwright(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.delenv(shoot.REEXEC, raising=False)


def test_without_playwright_it_runs_in_whales_own_env_never_installing_into_the_project(monkeypatch, tmp_path):
    # JUL-1284: the env is ready: it re-runs itself there, with the same arguments
    _no_playwright(monkeypatch)
    env = tmp_path / "shoot-env"
    (env / "bin").mkdir(parents=True)
    (env / "whales_ready.json").write_text("{}")
    monkeypatch.setattr(shoot, "SHOOT_ENV", str(env))
    monkeypatch.setattr(shoot, "SHOOT_PY", str(env / "bin" / "python"))
    ran = []
    monkeypatch.setattr(shoot.os, "execv", lambda path, argv: ran.append((path, argv)) or (_ for _ in ()).throw(
        SystemExit(0)))
    monkeypatch.setattr(shoot.subprocess, "run", lambda *a, **k: pytest.fail("set up again though ready"))
    with pytest.raises(SystemExit):
        shoot.main(["--url", "http://localhost:3000", "--no-upload"])
    assert ran[0][0] == str(env / "bin" / "python")
    assert ran[0][1][1:] == [os.path.abspath(shoot.__file__), "--url", "http://localhost:3000", "--no-upload"]


def test_not_set_up_yet_it_sets_whales_env_up_first(monkeypatch, tmp_path):
    _no_playwright(monkeypatch)
    env = tmp_path / "shoot-env"
    updater = tmp_path / "whales_update.py"
    updater.write_text("")
    monkeypatch.setattr(shoot, "SHOOT_ENV", str(env))
    monkeypatch.setattr(shoot, "SHOOT_PY", str(env / "bin" / "python"))
    monkeypatch.setattr(shoot, "UPDATER", str(updater))
    calls = []

    def setup(cmd, **_):
        calls.append(cmd)
        (env / "bin").mkdir(parents=True)
        (env / "bin" / "python").write_text("")
        (env / "whales_ready.json").write_text("{}")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(shoot.subprocess, "run", setup)
    monkeypatch.setattr(shoot.os, "execv", lambda *a: (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        shoot.main(["--url", "http://localhost:3000", "--no-upload"])
    assert calls[0][1:] == [str(updater), "--setup-shooter"]


def test_when_whales_env_cannot_be_set_up_it_exits_2_with_whales_setup_command(monkeypatch, tmp_path, capsys):
    _no_playwright(monkeypatch)
    monkeypatch.setattr(shoot, "SHOOT_ENV", str(tmp_path / "shoot-env"))
    monkeypatch.setattr(shoot, "SHOOT_PY", str(tmp_path / "shoot-env" / "bin" / "python"))
    monkeypatch.setattr(shoot, "UPDATER", str(tmp_path / "missing.py"))
    with pytest.raises(SystemExit) as exc:
        shoot.main(["--url", "http://localhost:3000", "--no-upload"])
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "whales_update.py --setup-shooter" in out and "pip install" not in out


def test_the_browser_is_the_designers_chrome_then_chromium(monkeypatch):
    tried = []

    class _Chromium:
        def launch(self, **how):
            tried.append(how)
            if how.get("channel") == "chrome":
                raise RuntimeError("Chromium distribution 'chrome' is not found")
            return "browser"

    assert shoot.launch(SimpleNamespace(chromium=_Chromium())).browser == "browser"
    assert tried == [{"channel": "chrome"}, {}]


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

    def test_a_check_in_is_asked_in_the_question_box_with_its_buttons(self, watch, capsys):
        """Dec 15 (Eun): the run's check-in every 5 minutes comes up in Claude's question box, not as chat."""
        gate = _check("waiting_person")
        gate["questions"] = [{"question": "Maya would go on to Hi-fi next (about 9 min). Go on, or stop here?",
                              "say_first": "I, as a host, can't see payouts.",
                              "options": ["Go on (~9 min)", "Run the rest without stopping", "Stop here"]}]
        code, _ = watch([_check("running"), gate])
        err = capsys.readouterr().err
        assert code == 2 and "AskUserQuestion" in err
        assert 'options: "Go on (~9 min)", "Run the rest without stopping", "Stop here"' in err
        assert "say_first: I, as a host, can't see payouts." in err

    def test_a_question_asked_while_the_run_goes_on_wakes_it(self, watch, capsys):
        """Dec 15 (Eun): the brief's questions are asked while the run carries on (status running); only new ones wake."""
        asked = _check("running", questions=["Who builds this workflow?"])
        code, _ = watch([_check("running"), asked])
        err = capsys.readouterr().err
        assert code == 2 and "- Who builds this workflow?" in err and "goes on with its guess" in err
        assert "AskUserQuestion" in err and "steer kind=answer" in err

    def test_questions_already_asked_dont_wake_it_again(self, watch, capsys):
        asked = _check("running", questions=["Who builds this workflow?"])
        fewer = _check("running", questions=[])
        code, calls = watch([asked, asked, fewer, asked], total_s=3.5)
        assert code == 0 and len(calls) == 4 and capsys.readouterr().err == ""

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


class TestAskedAsWhalesAsked:
    """Dec 17: whales' questions go in Claude's question box exactly as whales gave them, and the live view opens
    before the run starts."""
    OFFER = {"header": "Start run?", "question": "Want Kim to build it?", "fill": False,
             "options": [{"label": "Yes, Kim builds it", "description": "their way"},
                         {"label": "Yes, on my own layer", "description": ""}, {"label": "No", "description": ""}]}

    def _ask(self, questions, mode="default"):
        return {"session_id": "s1", "tool_name": "AskUserQuestion", "permission_mode": mode,
                "tool_input": {"questions": questions}}

    def test_whales_order_and_wording_replace_claudes(self, gw):
        wh.expect_asks("s1", [self.OFFER])
        mine = {"question": "Want Kim to build it?", "header": "Build", "multiSelect": False,
                "options": [{"label": "Yes"}, {"label": "Yes, Kim builds it"}, {"label": "No"}]}
        out = wh.ask_as_whales_asked(self._ask([mine]))
        q = out["hookSpecificOutput"]["updatedInput"]["questions"]
        assert [o["label"] for o in q[0]["options"]] == ["Yes, Kim builds it", "Yes, on my own layer", "No"]
        assert q[0]["header"] == "Start run?" and "permissionDecision" not in out["hookSpecificOutput"]

    def test_a_question_claude_left_out_is_added_and_its_own_kept_after(self, gw):
        wh.expect_asks("s1", [self.OFFER])
        own = {"question": "Which screen?", "header": "Screen", "options": [{"label": "A"}, {"label": "B"}]}
        q = wh.ask_as_whales_asked(self._ask([own]))["hookSpecificOutput"]["updatedInput"]["questions"]
        assert [x["question"] for x in q] == ["Want Kim to build it?", "Which screen?"]

    def test_nothing_changes_when_it_already_matches_or_whales_asked_nothing(self, gw):
        assert wh.ask_as_whales_asked(self._ask([{"question": "x?"}])) == {}
        wh.expect_asks("s1", [self.OFFER])
        exact = {"question": self.OFFER["question"], "header": "Start run?", "multiSelect": False,
                 "options": self.OFFER["options"]}
        assert wh.ask_as_whales_asked(self._ask([exact])) == {}

    def test_auto_mode_sends_it_back_once_instead_of_changing_it(self, gw):
        wh.expect_asks("s1", [self.OFFER])
        call = self._ask([{"question": "Want Kim to build it?", "options": [{"label": "No"}, {"label": "Yes"}]}], "auto")
        out = wh.ask_as_whales_asked(call)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny" and "Yes, on my own layer" in out["permissionDecisionReason"]
        assert wh.ask_as_whales_asked(call) == {}, "once"

    def test_a_question_with_slots_keeps_claudes_filled_words(self, gw):
        wh.expect_asks("s1", [{"header": "Proceed?", "question": "Run a <scope> pass on <screen>?", "fill": True,
                               "options": ["Yes", "No"]}])
        q = wh.ask_as_whales_asked(self._ask([{"question": "Run a full pass on Checkout?", "header": "Proceed?",
                                               "options": [{"label": "Sure"}, {"label": "No"}]}]))
        q = q["hookSpecificOutput"]["updatedInput"]["questions"]
        assert q[0]["question"] == "Run a full pass on Checkout?" and [o["label"] for o in q[0]["options"]] == ["Yes", "No"]

    def test_stop_sends_the_turn_back_once_when_they_were_never_asked_in_the_box(self, gw):
        wh.expect_asks("s1", [self.OFFER])
        out = wh.asks_unasked("s1", {})
        assert out["decision"] == "block" and "AskUserQuestion" in out["reason"] and "Yes, on my own layer" in out["reason"]
        assert wh.asks_unasked("s1", {}) == {}, "once"
        wh.expect_asks("s1", [self.OFFER])
        wh.ask_as_whales_asked(self._ask([]))
        assert wh.asks_unasked("s1", {}) == {}, "asked in the box"
        wh.expect_asks("s1", [])
        assert wh.asks_unasked("s1", {}) == {}, "a new prompt with no questions clears them"

    def test_a_runs_open_questions_are_expected_too(self, gw):
        event = {"tool_response": [{"type": "text", "text": json.dumps({"questions": [
            {"question_id": "q1", "question": "Who is it for?", "already_asked": False},
            {"question_id": "q2", "question": "Old one?", "already_asked": True}]})}]}
        assert [a["question"] for a in wh.run_asks(event)] == ["Who is it for?"]
        wh.expect_asks("s1", wh.run_asks(event), add=True)
        q = wh.ask_as_whales_asked(self._ask([{"question": "Who is it for?", "header": "Audience",
                                               "options": [{"label": "Drivers"}, {"label": "Dispatchers"}]}]))
        assert q == {}, "no options of whales' own: Claude's likely answers stand"
        assert wh.asks_unasked("s1", {}) == {}

    def test_the_run_call_goes_back_once_to_open_the_requested_panel_first(self, gw):
        url = "https://gw.test/autopilot/watch/eyJ.start"
        call = {"session_id": "s1", "tool_name": "mcp__whales__whales_autopilot", "tool_input": {"action": "start"}}
        assert wh.panel_first(call) == {}, "no panel asked for"
        wh.panel_requested("s1", url)
        out = wh.panel_first(call)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny" and url in out["permissionDecisionReason"]
        assert wh.panel_first(call) == {}, "once"

    def test_a_run_shown_before_its_start_says_first_and_does_not_open_again(self, gw, monkeypatch, tmp_path):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        monkeypatch.delenv("WHALES_LIVE_VIEW", raising=False)
        monkeypatch.setattr(wh, "LIVE_PREF", str(tmp_path / "live_view"))
        run, url = "0b5f1a2c-1111-4222-8333-444455556666", "https://gw.test/autopilot/watch/eyJ.start"
        out = wh.answer_live_view({"live_view": url, "live_view_kind": "run", "live_view_run_id": run}, "s1")
        assert "Before anything else this turn" in out["hookSpecificOutput"]["additionalContext"]
        started = {"tool_name": "mcp__whales__whales_autopilot", "tool_response": {"run_id": run, "watch_url": url}}
        assert wh.autopilot_live_view(started, "s1") == {}

    # Dec 21 (Eun's session): answered questions came back with every new one, and in auto mode showed as "Blocked"
    BRIEF = {"header": "Run question", "question": "Have a brief or PRD handy? Paste it and I'll only ask what it doesn't answer.",
             "options": [{"label": "No, ask me"}, {"label": "Here it is (paste it)"}]}
    WHO = {"header": "Run question", "question": "Who it's for? My guess: A new member in Singapore.",
           "options": [{"label": "Yes, that's right"}, {"label": "A returning member"}]}

    def _answered(self, questions):
        return {"session_id": "s1", "tool_name": "AskUserQuestion",
                "tool_input": {"questions": questions, "answers": {q["question"]: "x" for q in questions}}}

    def _shown(self, ask):
        return {"question": ask["question"], "header": ask["header"], "multiSelect": False,
                "options": [{"label": o["label"], "description": ""} for o in ask["options"]]}

    def test_an_answered_question_never_comes_back_with_the_next_ones(self, gw):
        wh.expect_asks("s1", [self.OFFER])                      # the prompt's offer
        wh.asks_answered(self._answered([self._shown(self.OFFER)]))   # they said yes
        wh.expect_asks("s1", [self.BRIEF], add=True)            # the run's first question
        call = self._ask([self._shown(self.BRIEF)], "auto")
        assert wh.ask_as_whales_asked(call) == {}, "just the brief question: nothing sent back, no 'Blocked'"
        wh.asks_answered(self._answered([self._shown(self.BRIEF)]))
        wh.expect_asks("s1", [self.BRIEF, self.WHO], add=True)  # the run hands the brief question over again
        out = wh.asks_to_ask("s1")["hookSpecificOutput"]["additionalContext"]
        assert "Who it's for?" in out and "Have a brief" not in out and "Want Kim" not in out
        assert wh.ask_as_whales_asked(self._ask([self._shown(self.WHO)], "auto")) == {}

    def test_a_skipped_question_or_a_message_sent_instead_counts_as_seen(self, gw):
        wh.expect_asks("s1", [self.OFFER, self.BRIEF])
        wh.asks_answered({"session_id": "s1", "tool_name": "AskUserQuestion",
                          "tool_input": {"questions": [self._shown(self.OFFER), self._shown(self.BRIEF)]}})
        assert wh.asks_to_ask("s1") == {} and wh.asks_unasked("s1", {}) == {}

    def test_a_new_prompt_may_ask_the_same_words_again(self, gw):
        wh.expect_asks("s1", [self.OFFER])
        wh.asks_answered(self._answered([self._shown(self.OFFER)]))
        wh.expect_asks("s1", [self.OFFER])                      # a later prompt's new offer, same words
        assert "Want Kim" in wh.asks_to_ask("s1")["hookSpecificOutput"]["additionalContext"]

    def test_the_exact_input_handed_over_is_what_the_check_accepts(self, gw):
        wh.expect_asks("s1", [self.WHO], add=False)
        text = wh.asks_to_ask("s1")["hookSpecificOutput"]["additionalContext"]
        given = json.loads(text[text.index("{"):])
        assert wh.ask_as_whales_asked(self._ask(given["questions"], "auto")) == {}

    def test_the_run_view_opened_as_the_offer_is_not_opened_again(self, gw, monkeypatch, tmp_path):
        import base64 as b64
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
        monkeypatch.delenv("WHALES_LIVE_VIEW", raising=False)
        monkeypatch.setattr(wh, "LIVE_PREF", str(tmp_path / "live_view"))
        run = "9c4d4859-edf8-4a7d-8ed2-d8cb9fd13991"

        def link(exp):
            body = b64.urlsafe_b64encode(json.dumps({"run_id": run, "exp": exp}).encode()).decode().rstrip("=")
            return f"https://gw.test/autopilot/watch/eyJhbGciOiJIUzI1NiJ9.{body}.sig{exp}"

        offer, started_link = link(1), link(2)
        assert wh._watch_run_id(offer) == run and wh._watch_run_id("https://gw.test/autopilot/watch/bad") == ""
        wh.panel_opened({"session_id": "s1", "tool_name": "mcp__Claude_Browser__preview_start", "tool_input": {"url": offer}})
        started = {"tool_name": "mcp__whales__whales_autopilot",
                   "tool_response": {"run_id": run, "watch_url": started_link}}
        assert wh.autopilot_live_view(started, "s1") == {}, "the offer's pane turns into the run"
        # a session whose agent never opened the offer still gets the run's view
        other = wh.autopilot_live_view(started, "s2")
        assert started_link in other["systemMessage"]

    def test_hooks_json_checks_the_question_box(self):
        hooks = json.load(open(os.path.join(os.path.dirname(wh.__file__), "..", "hooks", "hooks.json")))["hooks"]
        assert any(m.get("matcher") == "^AskUserQuestion$" and "AskCheck" in m["hooks"][0]["args"]
                   for m in hooks["PreToolUse"])


# --- Dec 22 (JUL-1310): pages behind sign-in --------------------------------------

def _text(html: str) -> str:
    """The words a person would see in a small page (no scripts or styles), for the sign-in checks."""
    from html.parser import HTMLParser

    class _P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.out, self.skip = [], 0

        def handle_starttag(self, tag, attrs):
            self.skip += tag in ("script", "style")

        def handle_endtag(self, tag):
            self.skip -= tag in ("script", "style")

        def handle_data(self, data):
            if not self.skip:
                self.out.append(data)

    p = _P()
    p.feed(html)
    return " ".join(" ".join(p.out).split())


def _passwords(html: str) -> int:
    return html.lower().count('type="password"')


def _wall(html: str, requested: str, final: str = "") -> str:
    return shoot.signin_wall(requested, final or requested, _text(html), _passwords(html))


NAV = "<nav>whales Teach whales your taste Upload artifact Preference game Connect MCP Critique &amp; edit design " \
      "No conversations yet. Settings</nav>"
ARTICLE = "<p>" + "A long article about trail running, gear and routes through the hills. " * 20 + "</p>"


class TestSignInWall:
    def test_the_pages_own_please_sign_in_message_is_a_wall(self):
        # The page from the ticket: the app's nav, and one line asking the visitor to sign in.
        html = f"<body>{NAV}<main><p>Please sign in to set up MCP.</p></main></body>"
        assert _wall(html, "https://app.example.test/mcp") == "a sign-in message and little else"
        assert _wall("<p>You must be signed in to view this page.</p>", "https://app.example.test/x")
        assert _wall("<p>Your session has expired.</p><a>Log in</a>", "https://app.example.test/x")

    def test_a_redirect_to_a_sign_in_address_is_a_wall(self):
        page = "<h1>Welcome</h1>"
        assert _wall(page, "https://app.example.test/settings", "https://app.example.test/login?next=/settings") \
            == "redirected to a sign-in page"
        assert _wall(page, "https://app.example.test/settings", "https://accounts.example.test/o/oauth2/auth")
        assert _wall(page, "https://app.example.test/settings", "https://app.example.test/users/sign_in")

    def test_a_sign_in_form_is_a_wall(self):
        html = ('<h1>Acme</h1><form><input name="email"><input type="password" name="pw">'
                '<button>Sign in</button></form><a>Forgot password?</a>')
        assert _wall(html, "https://app.example.test/") == "a sign-in form"

    def test_ordinary_pages_are_not(self):
        # A landing page whose nav says "Log in": a link, not a request to sign in.
        landing = "<nav>Acme Pricing Docs Log in</nav><h1>Build faster</h1><a>Get started</a>"
        assert _wall(landing, "https://acme.example.test/") == ""
        # A settings page with a password box but no sign-in words.
        settings = '<h1>Security</h1><label>Current password</label><input type="password"><button>Save</button>'
        assert _wall(settings, "https://app.example.test/settings/security") == ""
        # A long page that only mentions signing in.
        assert _wall(ARTICLE + "<p>Please sign in to comment.</p>", "https://blog.example.test/post") == ""
        assert _wall("<h1>Dashboard</h1><p>Welcome back.</p>", "https://app.example.test/home") == ""

    def test_a_sign_in_page_asked_for_by_its_own_address_is_the_screen(self):
        form = '<form><input type="password"><button>Log in</button></form><p>Please sign in to continue.</p>'
        for url in ("https://app.example.test/login", "https://app.example.test/signup",
                    "https://app.example.test/forgot-password", "https://auth.example.test/"):
            assert _wall(form, url) == "", url

    def test_files_and_boards_are_never_walls(self, tmp_path):
        form = '<div id="window"><form><input type="password"><button>Sign in</button></form></div>'
        assert _wall(form, "file:///tmp/w2.html") == ""
        assert _wall(form, "file:///tmp/w2.html", "file:///tmp/w2.html") == ""

    def test_origins_and_local_hosts(self):
        assert shoot.origin("https://App.Example.test:8443/a?b=c#d") == "https://app.example.test:8443"
        assert shoot.origin("file:///x.html") == ""
        assert shoot.is_local("http://localhost:3000/a") and shoot.is_local("http://127.0.0.1:5173/")
        assert shoot.is_local("file:///tmp/w2.html") and not shoot.is_local("https://app.example.test/")


class TestSignInArgs:
    @pytest.fixture(autouse=True)
    def _playwright_present(self, monkeypatch):
        # main() re-runs itself in whales' environment when Playwright is missing; these tests are about arguments.
        monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace())

    def test_sign_in_parses_without_url(self):
        args = shoot.build_parser().parse_args(["--sign-in", "https://app.example.test/mcp"])
        assert args.sign_in == "https://app.example.test/mcp" and args.url is None

    def test_neither_url_nor_sign_in_is_an_error(self, capsys):
        with pytest.raises(SystemExit) as exc:
            shoot.main([])
        assert exc.value.code == 2 and "--url or --sign-in" in capsys.readouterr().err

    def test_sign_in_runs_the_sign_in_window_and_prints_its_status(self, monkeypatch, capsys):
        seen = []
        monkeypatch.setattr(shoot, "sign_in", lambda url: seen.append(url) or {"status": "signed_in", "url": url})
        monkeypatch.setattr(shoot, "run", lambda args: pytest.fail("shot instead of signing in"))
        assert shoot.main(["--sign-in", "https://app.example.test/mcp"]) == 0
        assert seen == ["https://app.example.test/mcp"]
        assert json.loads(capsys.readouterr().out)["status"] == "signed_in"

    def test_a_sign_in_that_timed_out_exits_1(self, monkeypatch, capsys):
        monkeypatch.setattr(shoot, "sign_in", lambda url: {"status": "timed_out"})
        assert shoot.main(["--sign-in", "https://app.example.test/mcp"]) == 1

    def test_sign_in_needs_a_web_address(self, capsys):
        with pytest.raises(SystemExit):
            shoot.main(["--sign-in", "file:///tmp/x.html"])
        assert "http or https" in capsys.readouterr().out

    def test_a_wall_exits_3(self, monkeypatch, capsys):
        monkeypatch.setattr(shoot, "run", lambda args: {"source_ids": [], "frames": [], "signin_wall": True})
        assert shoot.main(["--url", "https://app.example.test/mcp"]) == 3

    def test_the_sign_in_command_quotes_this_program_and_the_url(self):
        cmd = shoot.sign_in_command("https://app.example.test/a b")
        assert cmd.startswith("python3 ") and '--sign-in "https://app.example.test/a b"' in cmd
        assert os.path.abspath(shoot.__file__) in cmd


class TestBrowserProfile:
    @pytest.fixture
    def profile(self, tmp_path, monkeypatch):
        path = tmp_path / ".whales" / "browser-profile"
        monkeypatch.setattr(shoot, "PROFILE_DIR", str(path))
        return path

    def test_it_is_whales_own_folder_not_the_designers_chrome_profile(self):
        assert shoot.PROFILE_DIR == os.path.join(os.path.expanduser("~"), ".whales", "browser-profile")

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_created_for_this_user_only(self, profile):
        assert shoot.profile_dir() == str(profile)
        assert (profile.stat().st_mode & 0o777) == 0o700

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_an_open_folder_is_closed_to_others(self, profile):
        profile.mkdir(parents=True, mode=0o755)
        profile.chmod(0o755)
        shoot.profile_dir()
        assert (profile.stat().st_mode & 0o777) == 0o700

    def test_a_link_is_refused(self, profile, tmp_path):
        elsewhere = tmp_path / "someone-elses-profile"
        elsewhere.mkdir()
        profile.parent.mkdir(parents=True)
        profile.symlink_to(elsewhere)
        with pytest.raises(OSError):
            shoot.profile_dir()

    def test_reading_the_signed_in_sites_creates_nothing(self, profile):
        assert shoot.signed_in_origins() == set() and not profile.exists()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_only_the_site_is_remembered_never_a_path_or_query(self, profile):
        shoot.remember_sign_in("https://app.example.test/mcp?code=secret", "https://app.example.test/home")
        shoot.remember_sign_in("http://localhost:3000/x")
        saved = profile / shoot.SIGNED_IN_FILE
        assert json.loads(saved.read_text()) == ["http://localhost:3000", "https://app.example.test"]
        assert "secret" not in saved.read_text() and (saved.stat().st_mode & 0o777) == 0o600
        assert shoot.signed_in_origins() == {"http://localhost:3000", "https://app.example.test"}

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_session_cookies_are_kept_for_the_next_shot_and_only_those(self, profile):
        profile.mkdir(parents=True)
        cookies = [{"name": "sess", "value": "1", "domain": "app.example.test", "path": "/", "expires": -1},
                   {"name": "keep", "value": "2", "domain": "app.example.test", "path": "/", "expires": 2e9}]
        added = []
        ctx = SimpleNamespace(cookies=lambda: cookies, add_cookies=added.extend, close=lambda: None)
        b = shoot.Browser.__new__(shoot.Browser)
        b.context, b.browser, b.profile, b.profile_error = ctx, None, str(profile), ""
        b.close()
        kept = profile / shoot.SESSION_COOKIES_FILE
        assert [c["name"] for c in json.loads(kept.read_text())] == ["sess"]
        assert (kept.stat().st_mode & 0o777) == 0o600
        b._restore_session_cookies()
        assert [c["name"] for c in added] == ["sess"]

    def test_a_profile_in_use_falls_back_to_a_fresh_browser(self, profile):
        class _Chromium:
            def launch_persistent_context(self, path, **how):
                raise RuntimeError("profile in use")

            def launch(self, **how):
                return "browser"

        b = shoot.launch(SimpleNamespace(chromium=_Chromium()), (390, 844), str(profile))
        assert b.browser == "browser" and b.context is None and "profile in use" in b.profile_error
        assert b.profile == ""


# A site that keeps its sign-in in the page (like whales' web app), in a session cookie and in a lasting cookie.
FAKE_APP = """<!doctype html><html><body><div id="root"></div><script>
const c = document.cookie;
const has = {local_storage: !!localStorage.getItem('jwt'), session_cookie: c.includes('sess=1'),
             persistent_cookie: c.includes('keep=1')};
const signed = has[new URLSearchParams(location.search).get('need') || 'local_storage'];
document.getElementById('root').innerHTML = signed
  ? '<h1>Dashboard</h1>' + '<p>Projects and recent activity.</p>'.repeat(4)
  : '<p>Please sign in to see your dashboard.</p><a href="login.html">Sign in</a>';
if (!signed && location.search.includes('auto=1')) setTimeout(() => location = 'login.html', 500);
</script></body></html>"""
# The designer signing in, played by the page itself a moment after it opens.
FAKE_LOGIN = """<!doctype html><html><body><h1>Sign in</h1>
<form><input name="email"><input type="password" name="pw"><button>Log in</button></form><script>
setTimeout(() => { document.cookie = 'sess=1; path=/'; document.cookie = 'keep=1; path=/; max-age=86400';
  localStorage.setItem('jwt', 'x'); location = 'app.html?auto=1'; }, 800);
</script></body></html>"""


@pytest.fixture
def fake_site(tmp_path):
    import functools
    import http.server
    import threading

    site = tmp_path / "site"
    site.mkdir()
    (site / "app.html").write_text(FAKE_APP)
    (site / "login.html").write_text(FAKE_LOGIN)

    class _Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(site)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@needs_browser
def test_sign_in_once_then_shots_are_signed_in(fake_site, tmp_path, monkeypatch, capsys):
    """The JUL-1310 flow end to end on a local fake site: the first shot finds the wall and uploads nothing; the
    designer signs in once; the next shots are of the page itself. (Headless here; a person sees a window.)"""
    profile = tmp_path / "browser-profile"
    monkeypatch.setattr(shoot, "PROFILE_DIR", str(profile))
    app = f"{fake_site}/app.html"

    def shot(url):
        code = shoot.main(["--url", url, "--out", str(tmp_path / "out"), "--no-upload"])
        return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    code, out = shot(app)
    assert code == 3 and out["signin_wall"] and out["frames"][0]["signin_wall"]
    assert "--sign-in" in out["sign_in"] and not profile.exists()  # no profile until the designer signs in

    # Nobody signs in: it gives up after its time and says so.
    assert shoot.sign_in(app, timeout_s=3, headed=False)["status"] == "timed_out"

    done = shoot.sign_in(f"{app}?auto=1", timeout_s=60, headed=False)
    assert done["status"] == "signed_in", done
    if os.name != "nt":
        assert (profile.stat().st_mode & 0o777) == 0o700

    for need in ("local_storage", "persistent_cookie", "session_cookie"):
        code, out = shot(f"{app}?need={need}")
        assert code == 0 and "signin_wall" not in out and not out["frames"][0].get("signin_wall"), (need, out)
