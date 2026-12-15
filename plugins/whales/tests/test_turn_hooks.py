"""The hook server path (``/hooks/turn/{event}``): what the hook sends, how the server's answer is merged into the
hook's JSON, that only ``.whales/`` is ever written, and that any failure leaves the turn as it was."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "scripts" / "whales_hook.py"


def _load():
    spec = importlib.util.spec_from_file_location("whales_hook_turn", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wh = _load()


@pytest.fixture(autouse=True)
def _stopwake_dir(tmp_path, monkeypatch):
    # stop_wake called in-process claims a file: never under the real ~/.whales.
    monkeypatch.setattr(wh, "STOPWAKE_DIR", str(tmp_path / "stopwake"))


def test_merge_adds_context_notice_and_a_stop_block():
    out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "product question"}}
    wh.merge_turn_answer(out, {"context": "whales · rebuild", "notice": "whales: critique first"}, "UserPromptSubmit")
    assert out["hookSpecificOutput"]["additionalContext"] == "product question\n\nwhales · rebuild"
    assert out["systemMessage"] == "whales: critique first"
    stop = wh.merge_turn_answer({}, {"decision": {"block": True, "reason": "contrast on the button"}}, "Stop")
    assert stop == {"decision": "block", "reason": "contrast on the button"}
    # A block is only honoured at Stop, and a restart notice already shown is kept.
    out = wh.merge_turn_answer({"systemMessage": "restart"}, {"decision": {"block": True, "reason": "x"},
                                                              "notice": "n"}, "UserPromptSubmit")
    assert out == {"systemMessage": "restart"}


def test_an_empty_answer_changes_nothing():
    out = {"systemMessage": "x"}
    assert wh.merge_turn_answer(dict(out), {}, "UserPromptSubmit") == out


def test_files_are_written_only_under_dot_whales(tmp_path):
    wh.write_turn_files(str(tmp_path), [
        {"path": ".whales/brief.md", "content": "the full brief"},
        {"path": "../escape.md", "content": "no"},
        {"path": "src/App.tsx", "content": "no"},
        {"path": ".whales/../.env", "content": "no"},
    ])
    assert (tmp_path / ".whales" / "brief.md").read_text() == "the full brief"
    assert (tmp_path / ".whales" / ".gitignore").read_text() == "*\n"
    assert not (tmp_path.parent / "escape.md").exists()
    assert not (tmp_path / "src").exists() and not (tmp_path / ".env").exists()


def test_prompt_event_ids_repeat_for_a_retry_only(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("a")
    first = wh.prompt_event_id("cc:1", "ok", str(transcript))
    assert wh.prompt_event_id("cc:1", "ok", str(transcript)) == first
    transcript.write_text("a\nb")
    assert wh.prompt_event_id("cc:1", "ok", str(transcript)) != first


def test_repo_map_reads_framework_styling_and_token_files(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"next": "15", "react": "19"}, "devDependencies": {"tailwindcss": "4"},
        "scripts": {"dev": "next dev"}}))
    (tmp_path / "tailwind.config.ts").write_text("export default {}")
    m = wh.repo_map(str(tmp_path))
    assert m["framework"] == "Next.js" and m["styling"] == "Tailwind" and m["dev_command"] == "npm run dev"
    assert "tailwind.config.ts" in m["token_files"]
    assert wh.repo_map("") == {}


def test_turn_event_fails_open():
    assert wh.turn_event("http://127.0.0.1:9", "t", "prompt", {"client_session_id": "cc:1"}, 0.5) == {}


class _Server:
    """A fake gateway: answers /hooks/turn/{event} with a canned answer and records what it got."""

    def __init__(self, answers):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/critique-sources"):
                    # A screenshot upload: the bytes, and the id whales gives it.
                    seen.append((self.path, {"bytes": len(raw), "type": self.headers["Content-Type"],
                                             "auth": self.headers["Authorization"]}))
                    answer = {"source_id": "0123456789abcdef0123456789abcdef.png"}
                else:
                    body = json.loads(raw or b"{}")
                    seen.append((self.path, body))
                    answer = answers.get(self.path.rsplit("/", 1)[-1], {}) if self.path.startswith("/hooks/turn/") \
                        else {}
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()


def _home(tmp_path, url):
    home = tmp_path / "home"
    (home / ".whales").mkdir(parents=True)
    (home / ".whales" / "token").write_text("tok")
    (home / ".whales" / "gateway").write_text(url)
    return home


def _run(event, payload, home, env=None):
    e = dict(os.environ, HOME=str(home), WHALES_UPDATE="off", WHALES_TURN="on")
    e.update(env or {})
    return subprocess.run([sys.executable, str(HOOK), "--event", event], input=json.dumps(payload),
                          capture_output=True, text=True, env=e, timeout=30)


def test_a_prompt_gets_the_servers_brief_and_writes_the_overflow(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    server = _Server({"prompt": {"context": "whales · rebuild\n\nDo first:\n- Critique the current screen",
                                 "notice": "whales: critique first", "decision": None,
                                 "files": [{"path": ".whales/brief.md", "content": "full"}], "trace_id": "t"}})
    try:
        r = _run("UserPromptSubmit", {"session_id": "s1", "cwd": str(repo), "prompt": "redesign the rule editor"},
                 _home(tmp_path, server.url))
    finally:
        server.close()
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "Critique the current screen" in out["hookSpecificOutput"]["additionalContext"]
    assert out["systemMessage"] == "whales: critique first"
    assert (repo / ".whales" / "brief.md").read_text() == "full"
    turn = [b for p, b in server.seen if p == "/hooks/turn/prompt"]
    assert turn and turn[0]["client_session_id"] == "cc:s1" and turn[0]["payload"]["prompt"] == "redesign the rule editor"
    assert turn[0]["event_id"] and turn[0]["deadline_s"] == wh.TURN_DEADLINES["prompt"]


def test_shadow_or_off_answers_leave_the_prompt_untouched(tmp_path):
    server = _Server({"prompt": {"context": None, "notice": None, "shadow": True}})
    try:
        r = _run("UserPromptSubmit", {"session_id": "s1", "prompt": "hi"}, _home(tmp_path, server.url))
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout.strip() == ""


def test_whales_turn_off_sends_nothing(tmp_path):
    server = _Server({"prompt": {"context": "x"}})
    try:
        r = _run("UserPromptSubmit", {"session_id": "s1", "prompt": "hi"}, _home(tmp_path, server.url),
                 env={"WHALES_TURN": "off"})
    finally:
        server.close()
    assert "x" not in r.stdout
    assert not [p for p, _ in server.seen if p.startswith("/hooks/turn/")]


def test_session_start_merges_the_brief_after_the_binding(tmp_path):
    server = _Server({"session_start": {"context": "Where you left off: rebuild of the rule editor",
                                        "notice": "whales: picked up the rule editor rebuild"}})
    try:
        r = _run("SessionStart", {"session_id": "s2", "source": "compact"}, _home(tmp_path, server.url))
    finally:
        server.close()
    out = json.loads(r.stdout)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert ctx.index("cc:s2") < ctx.index("Where you left off")
    assert out["systemMessage"] == "whales: picked up the rule editor rebuild"
    start = [b for p, b in server.seen if p == "/hooks/turn/session_start"]
    assert start and start[0]["payload"]["why"] == "compact"


def test_stop_honours_a_block(tmp_path):
    server = _Server({"stop": {"decision": {"block": True, "reason": "You didn't address the contrast failure."}}})
    try:
        r = _run("Stop", {"session_id": "s3", "last_assistant_message": "Done."}, _home(tmp_path, server.url))
    finally:
        server.close()
    out = json.loads(r.stdout)
    assert out["decision"] == "block" and "contrast" in out["reason"]
    stop = [b for p, b in server.seen if p == "/hooks/turn/stop"]
    assert stop[0]["payload"]["reply"] == "Done."


def test_an_autopilot_run_keeps_the_hook_server_out_of_the_session(tmp_path):
    # Autopilot directs the agent itself: while its run is going (the marker its PreToolUse writes), no hook event
    # reaches the hook server, so nothing asks to proceed, briefs or grades the turn.
    server = _Server({"prompt": {"context": "whales · build new"}, "stop": {"decision": {"block": True, "reason": "x"}}})
    home = _home(tmp_path, server.url)
    (home / ".whales" / "autopilot").mkdir()
    (home / ".whales" / "autopilot" / "s4.json").write_text('{"run_id": "r1", "blocks": 0}')
    try:
        p = _run("UserPromptSubmit", {"session_id": "s4", "prompt": "the cards feel cramped"}, home)
        s = _run("Stop", {"session_id": "s4", "last_assistant_message": "Built it."}, home)
        other = _run("UserPromptSubmit", {"session_id": "s5", "prompt": "the cards feel cramped"}, home)
    finally:
        server.close()
    assert "build new" not in p.stdout and '"block"' not in s.stdout
    sessions = [b["client_session_id"] for path, b in server.seen if path.startswith("/hooks/turn/")]
    assert "cc:s4" not in sessions and "cc:s5" in sessions  # another session is unaffected
    assert "build new" in other.stdout


def test_a_routed_session_keeps_the_hook_server_through_its_run(tmp_path):
    # Session 1D: when the hook server routes this designer's runs (its answer says so), it keeps hearing the run's
    # turns (it leaves them ungraded itself), the Stop carries Contract B's hint, and its Stop block stands alone.
    routed = {"v": "ap-turn-1", "routing": True, "turn": None}
    server = _Server({"prompt": {"context": "whales · passed to the run", "autopilot": routed},
                      "stop": {"decision": {"block": True, "reason": "send the result of i1"}, "autopilot": routed}})
    home = _home(tmp_path, server.url)
    (home / ".whales" / "autopilot").mkdir()
    try:
        first = _run("UserPromptSubmit", {"session_id": "s7", "prompt": "retouch the pricing page"}, home)
        (home / ".whales" / "autopilot" / "s7.json").write_text(
            '{"run_id": "r1", "blocks": 0, "touched": true, "instruction": {"id": "i1", "move": "retouch"}}')
        s = _run("Stop", {"session_id": "s7", "last_assistant_message": "Started it."}, home)
    finally:
        server.close()
    assert "passed to the run" in first.stdout
    out = json.loads(s.stdout)
    assert out["decision"] == "block" and out["reason"] == "send the result of i1"
    stop = [b for p, b in server.seen if p == "/hooks/turn/stop"]
    assert stop and stop[0]["payload"]["autopilot_turn"]["instruction"] == {"id": "i1", "move": "retouch"}


def test_a_stale_autopilot_marker_lets_the_hook_server_back(tmp_path, monkeypatch):
    monkeypatch.setattr(wh, "AUTOPILOT_DIR", str(tmp_path))
    marker = tmp_path / "s6.json"
    marker.write_text("{}")
    assert wh.autopilot_running("s6") and not wh.autopilot_running("nope") and not wh.autopilot_running("")
    old = time.time() - wh._AUTOPILOT_MARKER_MAX_AGE_S - 60
    os.utime(marker, (old, old))
    assert not wh.autopilot_running("s6")


# --- what a Stop sends the grader --------------------------------------------------------------------------------

def _git_repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
                    "--allow-empty", "-m", "init"], check=True)
    return path


def test_screenshots_in_the_transcript():
    entries = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "npx playwright screenshot http://localhost:3000 shots/pricing.png"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/after.png"}},
            {"type": "tool_use", "name": "mcp__playwright__browser_take_screenshot", "input": {"filename": "x.jpeg"}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "/r/src/A.tsx"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "image", "source": {}}]}]}},
    ]
    tools, paths = wh.screenshots_in_transcript(entries, "/r")
    assert tools[0].startswith("Bash: npx playwright") and "Read /tmp/after.png" in tools
    assert "mcp__playwright__browser_take_screenshot" in tools and "image returned to Claude" in tools
    assert "/r/shots/pricing.png" in paths and "/tmp/after.png" in paths and "/r/x.jpeg" in paths
    assert wh.screenshots_in_transcript([{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "/r/a.tsx"}}]}}], "/r") == ([], [])


def test_stop_evidence_sends_the_diff_new_files_and_this_turns_screenshots(tmp_path, monkeypatch):
    monkeypatch.setattr(wh, "TURNS_DIR", str(tmp_path / "turns"))
    repo = _git_repo(tmp_path / "repo")
    (repo / "old.png").write_bytes(b"old")
    os.utime(repo / "old.png", (1, 1))
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/earlier-turn.png"}}]}}) + "\n")
    wh.mark_turn_start("cc:s9", str(transcript))
    with transcript.open("a") as fh:
        fh.write(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "screencapture shot.png"}}]}}) + "\n")
    (repo / "shot.png").write_bytes(b"\x89PNG fake")
    (repo / "src").mkdir()
    (repo / "src" / "Pricing.tsx").write_text("export const Pricing = () => <main />\n")
    out = wh.stop_evidence("cc:s9", str(repo), str(transcript))
    assert "diff --git a/src/Pricing.tsx b/src/Pricing.tsx" in out["diff"] and "+export const Pricing" in out["diff"]
    ev = out["evidence"]
    assert any(p.endswith("src/Pricing.tsx") for p in ev["new_files"])
    assert ev["screenshot_tools"] == ["Bash: screencapture shot.png"]
    assert [s["path"].rsplit("/", 1)[-1] for s in ev["screenshots"]] == ["shot.png"]
    assert ev["screenshots"][0]["media_type"] == "image/png" and ev["screenshots"][0]["data"]


def test_stop_evidence_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(wh, "TURNS_DIR", str(tmp_path / "turns"))
    out = wh.stop_evidence("cc:none", str(tmp_path / "missing"), "")
    assert out == {} or out["evidence"]["screenshots"] == []


def test_a_stop_posts_the_evidence(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    home = None
    server = _Server({"prompt": {}, "stop": {"notice": "whales: checked 3 items, all pass"}})
    try:
        home = _home(tmp_path, server.url)
        _run("UserPromptSubmit", {"session_id": "s4", "cwd": str(repo), "prompt": "build pricing"}, home)
        (repo / "Page.tsx").write_text("<main/>\n")
        r = _run("Stop", {"session_id": "s4", "cwd": str(repo), "last_assistant_message": "Built it."}, home)
    finally:
        server.close()
    assert json.loads(r.stdout)["systemMessage"] == "whales: checked 3 items, all pass"
    stop = [b for p, b in server.seen if p == "/hooks/turn/stop"][0]
    assert "Page.tsx" in stop["payload"]["diff"] and stop["deadline_s"] == wh.TURN_DEADLINES["stop"]
    assert "screenshots" in stop["payload"]["evidence"]


# --- background jobs: a screenshot Claude opens, and the wake-up -------------------------------------------------

def test_opening_a_screenshot_sends_it_and_relays_where_the_result_will_be(tmp_path):
    shot = tmp_path / "screen.png"
    shot.write_bytes(b"\x89PNG fake")
    server = _Server({"edit": {"context": 'whales is measuring this screen (ref cb_1). Call whales(ref="cb_1").'}})
    try:
        home = _home(tmp_path, server.url)
        r = _run("ImageRead", {"session_id": "s5", "tool_name": "Read", "tool_use_id": "t1",
                               "tool_input": {"file_path": str(shot)}}, home)
        none = _run("ImageRead", {"session_id": "s5", "tool_name": "Read",
                                  "tool_input": {"file_path": str(tmp_path / "notes.md")}}, home)
    finally:
        server.close()
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert 'whales(ref="cb_1")' in out["hookSpecificOutput"]["additionalContext"]
    sent = [b for p, b in server.seen if p == "/hooks/turn/edit"]
    assert len(sent) == 1 and sent[0]["payload"]["kind"] == "image" and sent[0]["payload"]["image"]
    # A file that isn't an image: nothing sent, nothing printed, and never a capture.
    assert none.returncode == 0 and none.stdout.strip() == ""
    assert not [p for p, _ in server.seen if p == "/hooks/ingest"]


def test_the_wake_up_exits_2_with_the_result_and_0_with_nothing(tmp_path):
    server = _Server({"wake": {"context": 'whales finished: call whales(ref="cb_1")'}})
    try:
        r = _run("StopWake", {"session_id": "s6"}, _home(tmp_path, server.url))
    finally:
        server.close()
    assert r.returncode == 2 and 'whales(ref="cb_1")' in r.stderr
    server = _Server({"wake": {"context": None}})
    try:
        quiet = _run("StopWake", {"session_id": "s6"}, _home(tmp_path / "b", server.url))
        off = _run("StopWake", {"session_id": "s6"}, _home(tmp_path / "c", server.url), env={"WHALES_TURN": "off"})
    finally:
        server.close()
    assert quiet.returncode == 0 and off.returncode == 0 and not quiet.stdout.strip()


def test_hooks_json_runs_the_wake_up_in_the_background_with_a_timeout():
    hooks = json.loads((HOOK.parents[1] / "hooks" / "hooks.json").read_text())["hooks"]
    stops = [h for entry in hooks["Stop"] for h in entry["hooks"]]
    wake = [h for h in stops if h["args"] == ["--event", "StopWake"]][0]
    assert wake["asyncRewake"] is True and wake["timeout"] > wh.WAKE_TOTAL_S
    stop = [h for h in stops if h["args"] == ["--event", "Stop"]][0]
    assert stop["timeout"] > wh.TURN_DEADLINES["stop"] and not stop.get("asyncRewake")
    reads = [e for e in hooks["PostToolUse"] if e.get("matcher") == "Read"]
    assert reads and reads[0]["hooks"][0]["args"] == ["--event", "ImageRead"]


def test_the_wake_up_keeps_asking_while_jobs_are_pending(monkeypatch):
    answers = [{"context": None, "refs": [{"handle": "cb_1", "state": "pending"}]},
               {"context": None, "refs": [{"handle": "cb_1", "state": "pending"}]},
               {"context": 'ready: whales(ref="cb_1")', "refs": []}]
    calls = []
    monkeypatch.setattr(wh, "turn_event", lambda url, token, event, body, deadline: (calls.append(deadline),
                                                                                     answers.pop(0))[1])
    assert wh.stop_wake("t", "cc:1", "") == 2 and len(calls) == 3
    monkeypatch.setattr(wh, "turn_event", lambda *a: {"context": None, "refs": []})
    assert wh.stop_wake("t", "cc:1", "") == 0


def test_the_wake_up_waits_on_a_pending_consultation_like_any_job(monkeypatch):
    """No critique job running, but the server lists a chat consultation waiting on the designer: the wake-up keeps
    asking, and wakes Claude when the answer comes."""
    answers = [{"context": None, "refs": [{"handle": "co_1", "kind": "consultation", "state": "pending"}]},
               {"context": "the designer answered your question: go with the dense table", "refs": []}]
    monkeypatch.setattr(wh, "turn_event", lambda *a: answers.pop(0))
    assert wh.stop_wake("t", "cc:1", "") == 2 and not answers
    assert not os.path.exists(wh._stopwake_path("cc:1")), "a wake-up that fired leaves no claim behind"


def test_the_wake_up_waits_up_to_half_an_hour():
    assert wh.WAKE_TOTAL_S == 1800.0


def test_a_prompt_during_the_wait_stops_the_wake_up_from_firing_mid_turn(monkeypatch, capsys):
    def answer(*a):
        wh.stop_wake_release("cc:1")  # the designer sent a prompt while the request was out
        return {"context": "whales finished: call whales(ref=\"cb_1\")", "refs": []}

    monkeypatch.setattr(wh, "turn_event", answer)
    assert wh.stop_wake("t", "cc:1", "") == 0
    assert capsys.readouterr().err == ""
    # The server marked it sent: kept for that turn's Stop (a block Claude relays) ...
    out = wh.deliver_missed_wake({}, "cc:1", "Stop")
    assert out == {"decision": "block", "reason": "whales finished: call whales(ref=\"cb_1\")"}
    assert wh.take_missed_wake("cc:1") == "", "given once"


def test_a_kept_wake_answer_waits_while_whales_blocks_the_stop_then_goes_with_the_next_prompt():
    wh.keep_missed_wake("cc:2", "whales: Tamsin's answer is in")
    blocked = {"decision": "block", "reason": "whales: check the design"}
    assert wh.deliver_missed_wake(dict(blocked), "cc:2", "Stop") == blocked
    out = wh.deliver_missed_wake({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                         "additionalContext": "brief"}}, "cc:2", "UserPromptSubmit")
    assert out["hookSpecificOutput"]["additionalContext"] == "brief\n\nwhales: Tamsin's answer is in"
    assert wh.deliver_missed_wake({}, "cc:2", "Stop") == {}


def test_a_newer_wake_up_takes_over_from_an_older_one(monkeypatch, capsys):
    calls = []

    def answer(*a):
        calls.append(1)
        wh._write_json(wh._stopwake_path("cc:1"), {"claim": "newer"})  # the next Stop's wake-up claimed the session
        return {"context": None, "refs": [{"handle": "cb_1", "state": "pending"}]}

    monkeypatch.setattr(wh, "turn_event", answer)
    assert wh.stop_wake("t", "cc:1", "") == 0 and len(calls) == 1
    assert wh._read_json(wh._stopwake_path("cc:1"), {}) == {"claim": "newer"}, "the newer claim is left alone"
    assert capsys.readouterr().err == ""


def test_a_prompt_releases_the_sessions_wake_up_claim(tmp_path):
    server = _Server({"prompt": {"context": None}})
    try:
        home = _home(tmp_path, server.url)
        claim = home / ".whales" / "stopwake" / "cc_s9.json"
        claim.parent.mkdir(parents=True)
        claim.write_text(json.dumps({"claim": "123-1.0"}))
        other = claim.parent / "cc_other.json"
        other.write_text(json.dumps({"claim": "x"}))
        r = _run("UserPromptSubmit", {"session_id": "s9", "prompt": "hi"}, home)
    finally:
        server.close()
    assert r.returncode == 0 and not claim.exists() and other.exists()


# --- AskUserQuestion widget answers --------------------------------------------------------------------------------

_WIDGET = {
    "session_id": "s10", "tool_name": "AskUserQuestion", "tool_use_id": "toolu_q1",
    "tool_input": {"questions": [{"question": "Which layout?", "header": "Layout", "multiSelect": False,
                                  "options": [{"label": "Dense table", "description": "more rows"},
                                              {"label": "Cards", "description": "roomier"}]}],
                   "answers": {"Which layout?": "Dense table"}},
    "tool_response": {"questions": [{"question": "Which layout?"}], "answers": {"Which layout?": "Dense table"},
                      "annotations": {}},
}


def test_a_widget_answer_goes_to_whales_and_its_answer_comes_back_this_turn(tmp_path):
    server = _Server({"question_answered": {"context": "The designer's answer resolves consultation co_1: dense table.",
                                            "notice": "whales: answer noted"}})
    try:
        r = _run("QuestionAnswered", _WIDGET, _home(tmp_path, server.url))
    finally:
        server.close()
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"] == {"hookEventName": "PostToolUse",
                                         "additionalContext": "The designer's answer resolves consultation co_1: "
                                                              "dense table."}
    assert out["systemMessage"] == "whales: answer noted"
    sent = [b for p, b in server.seen if p == "/hooks/turn/question_answered"]
    assert len(sent) == 1
    assert sent[0]["client_session_id"] == "cc:s10" and sent[0]["host"] == "claude_code"
    assert sent[0]["event_id"] == "question:toolu_q1"
    assert sent[0]["payload"] == {"questions": ["Which layout?"], "answers": {"Which layout?": "Dense table"}}
    assert sent[0]["deadline_s"] == wh.TURN_DEADLINES["question"]
    # Never a capture: the transcript already carries the answer.
    assert [p for p, _ in server.seen] == ["/hooks/turn/question_answered"]


def test_a_widget_answer_is_silent_without_an_answer_or_a_server(tmp_path):
    quiet = _Server({"question_answered": {"context": None, "notice": None}})
    try:
        r = _run("QuestionAnswered", _WIDGET, _home(tmp_path, quiet.url))
        unanswered = _run("QuestionAnswered", {**_WIDGET, "tool_input": {"questions": []}, "tool_response": {}},
                          _home(tmp_path / "b", quiet.url))
        off = _run("QuestionAnswered", _WIDGET, _home(tmp_path / "c", quiet.url), env={"WHALES_TURN": "off"})
    finally:
        quiet.close()
    down = _run("QuestionAnswered", _WIDGET, _home(tmp_path / "d", "http://127.0.0.1:9"))
    for result in (r, unanswered, off, down):
        assert result.returncode == 0 and result.stdout.strip() == ""
    paths = [p for p, _ in quiet.seen]
    assert paths == ["/hooks/turn/question_answered"], "only the answered widget, with the hook server on, is sent"


def test_widget_answers_fall_back_to_the_tool_input_and_the_answer_keys(monkeypatch):
    sent = []
    monkeypatch.setattr(wh, "turn_event", lambda url, token, event, body, deadline: (sent.append((event, body)),
                                                                                     {"context": "ok"})[1])
    out = wh.question_answered({"tool_use_id": "t", "tool_input": {"answers": {"Q?": "A"}}, "tool_response": "text"},
                               "tok", "cc:1", "")
    assert out["hookSpecificOutput"]["additionalContext"] == "ok"
    assert sent[0][0] == "question_answered" and sent[0][1]["payload"] == {"questions": ["Q?"], "answers": {"Q?": "A"}}


def test_a_widget_answer_that_starts_a_consultation_opens_its_live_view(monkeypatch, tmp_path):
    # Dec 15 (Eun): a yes in the widget started a consultation, and its live view never opened.
    watch = "https://gw.test/autopilot/watch/eyJ.abc_-1"
    monkeypatch.setattr(wh, "turn_event", lambda *a: {"context": "Asked Ruolan.", "live_view": watch,
                                                      "live_view_kind": "consult"})
    monkeypatch.setattr(wh, "AUTOPILOT_DIR", str(tmp_path / "autopilot"))
    monkeypatch.setattr(wh, "LIVE_PREF", str(tmp_path / "live_view"))
    for k in ("SSH_CONNECTION", "SSH_TTY", "WHALES_AUTOPILOT_OPEN", "WHALES_LIVE_VIEW"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
    event = {"session_id": "s1", "tool_use_id": "t", "tool_input": {"answers": {"Proceed?": "Yes"}}}
    out = wh.question_answered(event, "tok", "cc:s1", "")
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert ctx.startswith("Asked Ruolan.") and wh.PANEL_TOOL in ctx and watch in ctx
    assert wh.question_answered(event, "tok", "cc:s1", "")["hookSpecificOutput"]["additionalContext"] == \
        "Asked Ruolan.", "once per view"


def test_hooks_json_sends_widget_answers_after_the_tool():
    hooks = json.loads((HOOK.parents[1] / "hooks" / "hooks.json").read_text())["hooks"]
    entry = [e for e in hooks["PostToolUse"] if e.get("matcher") == "AskUserQuestion"]
    assert entry and entry[0]["hooks"][0]["args"] == ["--event", "QuestionAnswered"]
    assert entry[0]["hooks"][0]["timeout"] > wh.TURN_DEADLINES["question"]
    assert not entry[0]["hooks"][0].get("async")


# --- a dropped connection is asked once more (JUL-1177) ----------------------------------------------------------

class _Answer:
    def __init__(self, raw: bytes):
        self.raw = raw

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _urlopen(outcomes, calls):
    import urllib.error

    def fake(request, timeout):
        calls.append({"event": request.full_url.rsplit("/", 1)[-1], "timeout": timeout,
                      "deadline": json.loads(request.data)["deadline_s"]})
        item = outcomes.pop(0)
        if isinstance(item, int):
            raise urllib.error.HTTPError(request.full_url, item, "x", {}, None)
        if isinstance(item, Exception):
            raise item
        return _Answer(item)

    return fake


def test_a_dropped_stop_or_wake_is_asked_once_more(monkeypatch):
    import urllib.error

    for event in ("stop", "wake"):
        for first in (ConnectionResetError("reset"), urllib.error.URLError("refused"), 503):
            calls = []
            monkeypatch.setattr(wh.urllib.request, "urlopen",
                                _urlopen([first, b'   {"context": "graded"}'], calls))
            assert wh.turn_event("http://gw", "t", event, {"client_session_id": "cc:1"}, 200) == {"context": "graded"}
            assert len(calls) == 2 and calls[1]["deadline"] <= 200


def test_no_retry_for_fast_events_real_answers_or_an_exhausted_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(wh.urllib.request, "urlopen", _urlopen([ConnectionResetError("reset")], calls))
    assert wh.turn_event("http://gw", "t", "prompt", {"client_session_id": "cc:1"}, 25) == {} and len(calls) == 1
    calls = []
    monkeypatch.setattr(wh.urllib.request, "urlopen", _urlopen([401], calls))
    assert wh.turn_event("http://gw", "t", "stop", {"client_session_id": "cc:1"}, 200) == {} and len(calls) == 1
    calls = []
    monkeypatch.setattr(wh.urllib.request, "urlopen", _urlopen([ConnectionResetError("reset")], calls))
    assert wh.turn_event("http://gw", "t", "stop", {"client_session_id": "cc:1"}, 4) == {} and len(calls) == 1
    calls = []
    monkeypatch.setattr(wh.urllib.request, "urlopen", _urlopen([ConnectionResetError("a"), ConnectionResetError("b")], calls))
    assert wh.turn_event("http://gw", "t", "wake", {"client_session_id": "cc:1"}, 200) == {} and len(calls) == 2


def test_keepalive_spaces_before_the_json_parse():
    assert json.loads(b"          " + b'{"context": "x"}') == {"context": "x"}


def test_the_wake_up_waits_out_a_restart_but_not_an_outage(monkeypatch):
    monkeypatch.setattr(wh.time, "sleep", lambda s: None)
    answers = [{}, {"context": None, "refs": [{"handle": "cb_1", "state": "pending"}]},
               {"context": 'ready: whales(ref="cb_1")', "refs": []}]
    monkeypatch.setattr(wh, "turn_event", lambda *a: answers.pop(0))
    assert wh.stop_wake("t", "cc:1", "") == 2, "one failed request is a restart: keep waiting"
    calls = []
    monkeypatch.setattr(wh, "turn_event", lambda *a: (calls.append(1), {})[1])
    assert wh.stop_wake("t", "cc:1", "") == 0 and len(calls) == wh._WAKE_MAX_FAILURES


def test_a_screenshot_too_big_to_send_inline_is_uploaded_and_sent_by_id(tmp_path):
    """A Retina capture over 2.5 MB used to be skipped silently, leaving whales nothing to critique (the AllTrails
    test, Nov 30). It goes up through /critique-sources and the edit carries its id."""
    shot = tmp_path / "AllTrails-1.png"
    shot.write_bytes(b"\x89PNG" + b"\0" * 3_300_000)
    huge = tmp_path / "huge.png"
    huge.write_bytes(b"\x89PNG" + b"\0" * (11 * 1024 * 1024))
    server = _Server({"edit": {"context": 'whales is critiquing this screen (ref cb_1).'}})
    try:
        home = _home(tmp_path, server.url)
        r = _run("ImageRead", {"session_id": "s9", "tool_name": "Read", "tool_use_id": "t1",
                               "tool_input": {"file_path": str(shot)}}, home)
        _run("ImageRead", {"session_id": "s9", "tool_name": "Read", "tool_use_id": "t2",
                           "tool_input": {"file_path": str(huge)}}, home)
    finally:
        server.close()
    assert 'ref cb_1' in json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    uploads = [b for p, b in server.seen if p.startswith("/critique-sources")]
    assert uploads == [{"bytes": 3_300_004, "type": "image/png", "auth": "Bearer tok"}], "over 10 MB: not sent"
    edit = [b for p, b in server.seen if p == "/hooks/turn/edit"]
    assert len(edit) == 1 and edit[0]["payload"]["source_id"] == "0123456789abcdef0123456789abcdef.png"
    assert "image" not in edit[0]["payload"]


def test_the_image_hook_has_time_for_an_upload():
    hooks = json.loads((HOOK.parents[1] / "hooks" / "hooks.json").read_text())["hooks"]
    read = [e for e in hooks["PostToolUse"] if e.get("matcher") == "Read"][0]["hooks"][0]
    assert read["timeout"] > wh._UPLOAD_SECONDS + wh.TURN_DEADLINES["image"]


def test_the_skills_send_claude_only_to_whales():
    """With the hook server, `whales` is the one tool (JUL-1167); the design-system tools stay separate until
    JUL-1184, and autopilot has its own. A skill that names a hidden tool sends Claude to something it can't call."""
    import re

    retired = ("universal_critique", "self_critique", "get_rebuild_contract", "submit_design", "record_critique",
               "record_approval", "record_reaction", "get_design_profile", "search_design_history", "ask_whales",
               "set_session_product", "product_context")
    root = HOOK.parents[1]
    files = [root / "skills" / "universal-critique" / "SKILL.md", root / "skills" / "design-profile" / "SKILL.md",
             root / "agents" / "design-review.md"]
    for f in files:
        text = f.read_text()
        found = [t for t in retired if re.search(rf"\b{t}\b", text)]
        assert not found, f"{f.name}: {found}"
        assert "whales(" in text or "`whales`" in text, f.name


def test_a_critiques_notes_are_saved_quietly_beside_the_work(tmp_path):
    """whales' answer carries the notes the designer doesn't need on screen; the hook on the whales tool saves them
    under .whales/ so Claude shows only the report and a one-line link (Nov 30)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    notes = "**Other findings**\n\n| x | y |\n\n**Polish: 7 small inconsistencies**"
    result = ("REPORT…\n===== NOTES FOR .whales/critique-b52d996b.md (the whales plugin saves these to that file; "
              f"don't write or show them) =====\n{notes}\n===== END OF THE NOTES =====")
    sneaky = result.replace(".whales/critique-b52d996b.md", ".whales/../../evil.md")
    server = _Server({})
    try:
        home = _home(tmp_path, server.url)
        r = _run("WhalesResult", {"session_id": "s7", "cwd": str(repo), "tool_name": "mcp__whales__whales",
                                  "tool_response": [{"type": "text", "text": json.dumps(
                                      {"status": "ok", "ref": "cb_1", "result": result})}]}, home)
        _run("WhalesResult", {"session_id": "s7", "cwd": str(repo), "tool_name": "mcp__whales__whales",
                              "tool_response": {"result": sneaky}}, home)
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout.strip() == "", "nothing shown"
    saved = repo / ".whales" / "critique-b52d996b.md"
    assert saved.read_text() == notes + "\n"
    assert (repo / ".whales" / ".gitignore").read_text() == "*\n"
    assert not (tmp_path / "evil.md").exists() and not list(tmp_path.glob("**/evil.md"))
    assert server.seen == [], "local only: nothing is posted"


def test_the_whales_tool_has_a_notes_hook():
    hooks = json.loads((HOOK.parents[1] / "hooks" / "hooks.json").read_text())["hooks"]
    entry = [e for e in hooks["PostToolUse"] if e.get("matcher") == "^mcp__.+__whales$"][0]["hooks"][0]
    assert entry["args"] == ["--event", "WhalesResult"]


# --- JUL-1196: each edit carries its patch ------------------------------------------------------------------------

def test_edit_patch_reads_what_the_tool_reports():
    canvas = "/private/var/folders/x/T/claude-canvas/settings.dc.html"
    hunk = {"oldStart": 3, "oldLines": 1, "newStart": 3, "newLines": 1,
            "lines": ["-  h1 { font: 700 34px Inter }", "+  h1 { font: 600 32px Inter }"]}
    p = wh.edit_patch("Edit", {"file_path": canvas, "old_string": "700 34px", "new_string": "600 32px"},
                      {"filePath": canvas, "structuredPatch": [hunk], "originalFile": None})
    assert p.startswith(f"diff --git a{canvas} b{canvas}\n") and "@@ -3,1 +3,1 @@" in p
    assert "+  h1 { font: 600 32px Inter }" in p
    # No structuredPatch: the strings the edit was given.
    p = wh.edit_patch("Edit", {"file_path": "/x/a.css", "old_string": "a {}", "new_string": "b {}"}, None)
    assert "-a {}" in p and "+b {}" in p
    # A full rewrite is diffed against the file before it; a new file is all added lines.
    p = wh.edit_patch("Write", {"file_path": "/x/p.html", "content": "<h1>New</h1>\n<p>same</p>"},
                      {"type": "update", "originalFile": "<h1>Old</h1>\n<p>same</p>", "structuredPatch": []})
    assert "-<h1>Old</h1>" in p and "+<h1>New</h1>" in p
    p = wh.edit_patch("Write", {"file_path": "/x/n.html", "content": "<p>hi</p>"},
                      {"type": "create", "originalFile": None})
    assert "+<p>hi</p>" in p
    assert wh.edit_patch("Read", {"file_path": "/x"}, {}) == "" and wh.edit_patch("Edit", None, None) == ""
    big = wh.edit_patch("Write", {"file_path": "/x/b.html", "content": "x\n" * 10_000}, {"originalFile": None})
    assert len(big) <= wh._MAX_EDIT_PATCH + 20 and big.endswith("(cut)\n")


def test_an_edit_event_sends_its_patch(tmp_path):
    server = _Server({"edit": {}})
    try:
        home = _home(tmp_path, server.url)
        hunk = {"oldStart": 1, "oldLines": 1, "newStart": 1, "newLines": 1, "lines": ["-old", "+new"]}
        _run("PostToolUse", {"session_id": "s9", "cwd": str(tmp_path), "tool_name": "Edit", "tool_use_id": "tu1",
                             "tool_input": {"file_path": "/tmp/canvas/a.html", "old_string": "old",
                                            "new_string": "new"},
                             "tool_response": {"structuredPatch": [hunk]}}, home)
        for _ in range(50):
            edits = [b for path, b in server.seen if path.endswith("/hooks/turn/edit")]
            if edits:
                break
            time.sleep(0.1)
        payload = edits[0]["payload"]
        assert payload["file_path"] == "/tmp/canvas/a.html" and payload["kind"] == "page"
        assert "+new" in payload["patch"] and "diff --git a/tmp/canvas/a.html" in payload["patch"]
    finally:
        server.close()


def _pasted_session(tmp_path, monkeypatch):
    """A Claude Code session whose pasted screenshots sit in its own images folder (as on macOS: under the temp
    root's claude-<uid>/<project>/<session>/images)."""
    import tempfile

    monkeypatch.setattr(wh, "PASTED_DIR", str(tmp_path / "pasted"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(wh.os, "getuid", lambda: 4242)
    images = tmp_path / "tmp" / "claude-4242" / "-Users-x-proj" / "sess-1" / "images"
    images.mkdir(parents=True)
    event = {"session_id": "sess-1", "transcript_path": str(tmp_path / "projects" / "-Users-x-proj" / "sess-1.jsonl"),
             "prompt": "what would Mira do here?"}
    return images, event


def test_a_pasted_screenshot_goes_to_whales_once(tmp_path, monkeypatch):
    images, event = _pasted_session(tmp_path, monkeypatch)
    (images / "1.webp").write_bytes(b"RIFF....WEBP")
    (images / "notes.txt").write_text("not an image")
    uploads = []
    monkeypatch.setattr(wh, "_upload_screenshot", lambda token, raw, media, timeout=0: (
        uploads.append((raw, media)), "a" * 32)[1])
    assert wh.prompt_screenshots(event, "tok", "cc:sess-1") == [
        {"kind": "image", "source_id": "a" * 32, "name": "1.webp"}]
    assert uploads == [(b"RIFF....WEBP", "image/webp")]
    # The next prompt has nothing new: the same screenshot is never sent twice.
    assert wh.prompt_screenshots(event, "tok", "cc:sess-1") == []
    (images / "2.png").write_bytes(b"\x89PNG")
    assert [a["name"] for a in wh.prompt_screenshots(event, "tok", "cc:sess-1")] == ["2.png"]


def test_a_screenshot_the_prompt_names_is_sent_and_a_failed_upload_sends_nothing(tmp_path, monkeypatch):
    _, event = _pasted_session(tmp_path, monkeypatch)
    shot = tmp_path / "elsewhere.png"
    shot.write_bytes(b"\x89PNG")
    event["prompt"] = f"look [Image: source: {shot}] here"
    monkeypatch.setattr(wh, "_upload_screenshot", lambda *a, **k: None)
    assert wh.prompt_screenshots(event, "tok", "cc:sess-1") == []
    monkeypatch.setattr(wh, "_upload_screenshot", lambda *a, **k: "b" * 32)
    assert wh.prompt_screenshots(event, "tok", "cc:sess-1") == []   # marked sent once tried


def test_the_prompt_carries_its_pasted_screenshots(tmp_path, monkeypatch):
    images, event = _pasted_session(tmp_path, monkeypatch)
    (images / "1.png").write_bytes(b"\x89PNG")
    monkeypatch.setattr(wh, "_upload_screenshot", lambda *a, **k: "c" * 32)
    monkeypatch.setattr(wh, "TURNS_DIR", str(tmp_path / "turns"))
    sent = []
    monkeypatch.setattr(wh, "turn_event", lambda url, token, kind, body, deadline: (sent.append(body), {})[1])
    monkeypatch.setattr(wh, "turn_git", lambda folder, git: {})
    wh._turn_call("UserPromptSubmit", event, "tok", "cc:sess-1", str(tmp_path), {})
    assert sent[0]["payload"]["attachments"] == [{"kind": "image", "source_id": "c" * 32, "name": "1.png"}]
