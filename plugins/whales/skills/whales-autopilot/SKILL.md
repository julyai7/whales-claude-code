---
name: whales-autopilot
description: Run Whales Autopilot — whales plans, directs and judges a redesign while you build each version in this repo. Use ONLY when the designer explicitly asks for whales autopilot ("run whales autopilot on…", "start autopilot"). Not for ordinary design or critique requests.
---

# Whales Autopilot

whales runs the design process; you are its hands. Every move comes back from
the `whales_autopilot` tool as an **Instruction**. You build exactly what it
says, shoot it, and send the **HostResult** back with `action=next`. whales
judges every version — **never grade, rank or critique your own work**, and
never decide for it whether a version is kept.

`autopilot_shoot.py` sits beside this skill. `critique_source.py` is in the
`universal-critique` skill beside it. Below, both mean those paths.

## Start

1. Read the repo enough to write the `codebase_summary`:
   `{app_url, routes_in_scope: [str], components: [{name, path, what}], tokens: {colors, type, spacing}, notes}`.
   `tokens` are the values you actually find (theme file, CSS variables, Tailwind config). Start the dev server if it is not running; `app_url` is where it serves.
2. Today's screens, by what there is:
   - **An app that runs** (this codebase on localhost, or a live page): shoot the screens in scope with whales' program and upload them:
     ```bash
     python3 autopilot_shoot.py --url <app_url> --frames '[{"name":"<screen>","url_or_path":"<route>"}, ...]' --viewport <WxH> --out .whales/autopilot/start
     ```
     Its `source_ids` are the run's `source_ids`. whales sees and measures these, so use this program, not your own browser tools. A page behind sign-in: see [A page behind sign-in](#a-page-behind-sign-in).
   - **Nothing built yet** (a new page or product): no screens. A `flow` run (the default shape) starts from the brief alone.
   - **Screenshots the designer gave you**: upload those with `critique_source.py upload "<path>"`.
   - Ask the designer for a screen only when the run works on an existing screen and none of the above gets you one.
3. Make sure `.whales/` is ignored without touching tracked files: add a `.whales/` line to `.git/info/exclude` if it is not there.
4. Call `whales_autopilot` with `action=start`, `mode=repo`, the designer's brief (`core` at least: their words), `source_ids` (when there are screens) and `codebase_summary`. Set `brief.canvas` to the screen the brief designs for (e.g. "a 1440px-wide desktop screen (1440x900)"); left out, whales reads it from the brief and today's screens.
5. The run's live view opens on the first answer: in the side panel in the Claude desktop app (the hook tells you to open it with the built-in browser's `preview_start`; do it before anything else, or the plugin opens their browser instead), in the designer's browser elsewhere. Tell them in one line that they can watch and steer the run there, and that /whales:live-view reopens it or moves it to their browser.

## Every response

Read `status`, relay `summary` to the designer in a sentence, then:

| status | do |
| --- | --- |
| `waiting_host` | carry out `instruction` (below), then `action=next` with the HostResult |
| `working` / `running` | call `action=next` again with only `run_id` |
| `waiting_person` | ask the designer each of `questions` (say what whales assumed, if given). Pass each answer with `action=steer`, `kind=answer`, `question`, `text` = their words exactly. Then `action=next` |
| `paused` | tell the designer; resume only when they say so (`steer kind=resume`) |
| `done` | report the best version (`best.tag`, `best.commit_sha`) and the branch; stop |
| `failed` / `stopped` | say so plainly with `message`; stop |

Follow `message` when it says more. The designer can steer any time: their note goes in `steer kind=note` with their words; "pause"/"stop" are `kind=pause`/`kind=stop`.

## Carry out a build Instruction (`kind: build`)

1. **Branch.** `git checkout <branch>` (create it from `base_commit`, or the current HEAD, if missing). If `reset_to` is set: `git reset --hard <reset_to>` before anything else — the last version was not kept.
2. **Context.** Save every `context` item that has `text` to `.whales/autopilot/<run name>/context/<key>.md`. An item marked `unchanged` comes without text: it is word for word what an earlier build sent, so read `context/<key>.md`. If a saved file is missing, call `action=next` with only `run_id`: it returns this instruction in full.
3. **Build** what `task` says, using `context` (read every item), `images` (open each url; they expire, fetch them now), `reuse` (use these components and files, don't re-create them) and `step_note` (the designer's instruction for this step; it wins over your own taste). Produce one screen state per item in `frames`, in order.
4. **Where:**
   - `where: repo` — edit the codebase. Commit only the files you changed, message `autopilot <version>: <move>` (e.g. `autopilot v3: refine`). Note the commit sha and changed files.
   - `where: scratch` (wireframes) — write ONE throwaway HTML file at `.whales/autopilot/<run name>/<version>.html` (never a tracked file, never commit it). Put every frame inside one `<div id="window">`, side by side, labelled with its frame name. No commit.
5. **Shoot.** Pass `scripts.lint_js_url` and `scripts.conv_js_url` exactly as given (the helper fetches them):
   ```bash
   # repo: one frame per item in `frames`, each at the route/state that shows it
   python3 autopilot_shoot.py --url <app_url> --frames '[{"name":"<frame>","url_or_path":"<route>","selector":"<optional>"}, ...]' \
     --viewport <viewport WxH> --lint-js <scripts.lint_js_url> --conv-js <scripts.conv_js_url> [--walk if scripts.walk] --out .whales/autopilot/<run name>/<version>
   # scratch: the board
   python3 autopilot_shoot.py --url file://<abs path to version.html> --viewport <WxH> --lint-js ... --conv-js ... [--walk] --out ...
   ```
   (A full instruction carries the code itself, `scripts.lint_js` / `scripts.conv_js`: write each to a file and pass the file.)
   It runs in whales' own environment with the designer's Chrome and sets that up itself the first time (a minute or two); never install Playwright into the project. Exit 2 means that setup failed: run the command it prints, then shoot again. Exit 3 means a frame showed a sign-in page (below). Any `upload_errors`: fix and re-run; never send a HostResult without screenshots.
6. **Send back** with `action=next`, `run_id`, and `result` = HostResult, exactly as `send_back` says — never drop a field it names:
   `{instruction_id, source_ids (frame order), measurements: {lint, conv, walk}, commit_sha, changed_files, note, html}`.
   `html` is the scratch file's full text (wireframes only). `note` is one plain line on anything you could not build as asked — not a judgement of quality.

## Carry out a panel step (`kind: panel_step`)

whales plays a test user; you drive the browser. `panel.press` is what they press (none on step 1: just shoot the screen).

```bash
python3 autopilot_shoot.py --url <app_url or the page panel.screen_hint names> --viewport <WxH> \
  --press "<earlier presses of this task, in order>" ... --press "<panel.press>" --out .whales/autopilot/<run name>/panel-<step>
```

Each run starts a fresh browser, so repeat this task's earlier presses before the new one. Send back `{instruction_id, source_ids, panel: {pressed, changed, error?}}` from its output. Don't interpret what the user would think — whales does.

## A page behind sign-in

When `autopilot_shoot.py` marks a frame `signin_wall` (exit 3), the page showed its sign-in screen, and that frame was not uploaded. Never build from, send or critique the sign-in screen. Offer the designer first, in one line: "This page needs you signed in. Sign in here and I'll take it from there (or paste a screenshot)." When they agree, run the `sign_in` command it printed (`python3 autopilot_shoot.py --sign-in "<url>"`) with a 6-minute timeout: a whales browser window opens, they sign in, and it closes by itself. Then shoot again and carry on with the new `source_ids`; there is no paste step. If it still shows sign-in, or they'd rather not, ask for a screenshot and upload it with `critique_source.py upload`.

The sign-in stays in whales' own browser profile on this machine (never uploaded); later shots of that site are signed in. On a live site they're signed in to, it presses no buttons (`presses_held_back`): say so in `note`. If the sign-in page *is* the screen in scope, shoot with `--keep-sign-in-page`.

## Rules

- Never grade your own work, never skip a move, never reorder `frames`.
- Never send a HostResult missing a field `send_back` asks for; if you truly cannot produce one, say why in `note`.
- One commit per repo version; never push, never touch `main`.
- Keep the designer posted in one line per move; don't paste instructions or JSON at them.
