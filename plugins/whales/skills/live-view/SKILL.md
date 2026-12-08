---
name: live-view
description: Open the whales autopilot run's live view, in the Claude desktop app's side panel or in the designer's own browser. Use when the designer asks to open, show or reopen the live view, to move it between the side panel and their browser, or types /whales:live-view (optionally with panel, browser or off).
---

# Live view

The live view is the page where the designer watches an autopilot run and steers it (notes, answers, pause, stop).
It opens on its own when a run starts: in the side panel in the Claude desktop app, and in the designer's browser
everywhere else. This skill opens it again, or somewhere else.

1. Pick where, from the designer's words: `panel` (side panel), `browser` (their own browser), `off`, or `auto`
   when they didn't say. Add `--remember` when they want it that way from now on ("always", "by default").
2. Run the plugin's hook script, `scripts/whales_hook.py`, two folders up from this skill's base directory:

   ```
   python3 "<skill base directory>/../../scripts/whales_hook.py" --live-view <panel|browser|off|auto> [--remember]
   ```

   It prints `{mode, url, run_id, this_session, opened, saved, next}`, and `overridden_by` when an environment
   setting outranks the saved choice.
3. Finish it by `mode`:
   - `panel`: call the built-in browser's `preview_start` with `url`: `mcp__Claude_Browser__preview_start`, or the
     same tool with a `mcp__remote-devices__` prefix, whichever this session has (load it with ToolSearch if it's
     deferred). If neither is here, give the designer the link: the plugin opens it in their browser when this turn
     ends.
   - `browser`: `opened` true means it's open in their browser; otherwise give them the link.
   - `off`: give them the link only.
   - no `url`: say no autopilot run has opened a live view yet; it opens when they start one.
4. Tell them in one line where it opened, and, if `saved`, that later runs open there too. If `this_session` is
   false, say it's the latest run on this computer, which may be from another session. If `overridden_by` is set,
   say that setting decides where later runs open until they remove it.
