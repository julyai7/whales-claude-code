---
name: universal-critique
description: Have whales critique a screen the designer shares — a screenshot (pasted or dragged in), an HTML page, a live web page, or a Figma file — the same critique the whales web app gives, through the `whales` tool. Use when the designer asks for a critique, review or feedback on a screen or design ("critique this", "what's wrong with this page", "review my Figma file", "give me feedback on this screenshot"). This is whales critiquing THEIR screen; recording how the designer reacts to it is `whales(intent="feedback")` with the critique's id, a different thing.
---

# Universal critique

whales writes the critique; you get the screen to it, wait for it, and relay
it. Everything goes through the `whales` tool. Pass `client_session_id` on
every call.

Critique only when the designer asks for one. A screenshot on its own is not a
request.

whales asks once before a critique starts, and you write that message: look at
the screen and fill in whales' read of its goal and its product, e.g. "This
will take about 8 minutes. My read of the goal: help hikers decide whether
this trail fits them. Product: AllTrails. Reply **proceed with whales**, or
correct either." whales keeps the screenshots you opened. **Send that message
and stop**: don't call whales or critique the screen in that turn. When the
designer goes ahead, whales lists the screenshots it kept: name the
designer's screen among them with `whales(intent="critique", source_id=…)`.
It runs with the goal and product they confirmed or corrected; don't ask for
them again.

**Only the designer's own screen**: one they shared or named, or one you just
built for them. Never a reference, an example or a comparison shot, even one
you opened yourself ("real Felt, for side by side"), and never a link they
gave as an example ("refer to this page") unless they ask for it to be
critiqued. Opening a screenshot starts nothing by itself.

**The rule behind every step: whales gets the real file.** Never retype a page
into a tool call, never recreate a screen to stand in for it, and never
screenshot a copy.

## 1. Get the screen to whales

**A screenshot or image on disk** (pasted, dragged in from Finder, or one you
took): open it with Read. whales keeps it — even a large one — and tells you
its `source_id`. If it is the designer's screen, call
`whales(intent="critique", source_id=…, client_session_id=…)`: it waits until
the critique is done, often several minutes.

- **A pasted screenshot** — Claude Code saved it to disk and gave you its path
  beside the image, as `[Image: source: <path>]`. Open that path.

**An HTML page on disk** (the designer's, or one you wrote this session) —
upload that file, then start the critique with its id:

```bash
python3 "<this skill's base directory>/critique_source.py" upload "<path>"
```

It prints JSON with a `source_id`; call
`whales(intent="critique", source_id=…, client_session_id=…)`. The page goes
with everything it loads from this machine bundled in; if the result lists
anything under `missing`, tell the designer once. HTML the designer pasted:
save it to a file once, exactly as pasted, then upload that file.

**A live web page or a Figma link** — `whales(intent="critique", url=…,
client_session_id=…)`. A Figma link critiques every screen in the file.

**A live page behind sign-in** — whales' own browser isn't signed in, so a
`url=` critique of it comes back as the sign-in page ("Please sign in…", a
login form). When that happens, or you know the page needs sign-in, don't
critique the sign-in page. Offer the designer first, in one line: "This page
needs you signed in. Sign in here and I'll take it from there (or paste a
screenshot)." When they agree:

```bash
python3 "<this skill's base directory>/../whales-autopilot/autopilot_shoot.py" --sign-in "<url>"
python3 "<this skill's base directory>/../whales-autopilot/autopilot_shoot.py" --url "<url>"
```

The first opens a whales browser window and waits until they've signed in
(give it a 6-minute timeout). The second shoots the page signed in and uploads
it: critique its `source_ids[0]` with `whales(intent="critique",
source_id=…)`, not `url=`. If the shot still reports `signin_wall`, ask for a
screenshot. The sign-in stays in whales' own browser on this machine; nothing
of it is uploaded.

**While whales works, don't write a critique or findings of your own**, even
though you can see the screen. A second analysis the designer can't tell apart
from whales' is worse than waiting.

## 2. Show the critique

whales reviews its own critique against the goal and the designer's
conventions before handing it over, so what you get is the final version.
Show the report between its markers exactly as written, once — at most one
short line of your own before it, no findings of your own — and end with the
one-line link to the notes file. The whales plugin saves the notes for you:
don't write, show or summarize them. Then offer, in one line, to build an updated
version, and don't build unless they ask.

If it instead says whales couldn't settle the screen's goal, ask the designer
what the screen should achieve, then call `whales(intent="critique",
critique_id=…, request=<their words, exactly as written>)`.

## 3. Their reactions

- They agree with, reject or qualify a finding ("👎 the contrast looks fine",
  "1 is right but 3 doesn't matter here") → `whales(intent="feedback",
  request=<their words exactly>, critique_id=…, finding_ref=…)`, with
  `finding_ref` (the row number, "A1" for an "Also noticed" item) when it is
  about one finding.
- They accept the critique, or the rebuild made from it →
  `whales(intent="approve", critique_id=…)`.

Their own decisions about how the product should work, and plans or lists of
proposed changes, are not reactions to the critique: don't record them.

## 4. Build — only when asked

1. Call `whales(intent="rebuild", critique_id=…, mode=…)` before writing
   anything, and follow what it returns. `mode` is "rethink" for a drastic
   change in their words (start over, rethink or restructure the screen),
   "redesign" for a new look that keeps every part, otherwise "repair".
   whales' critique is the only analysis: don't run measurements of your own
   to overrule a finding. If one looks wrong, ask the designer before building
   it, marked "My read, not whales'", and do what they decide.
2. Rebuild from the critiqued screen itself: the designer's own file for an
   HTML page (never a recreation of it); the file you opened for a screenshot;
   for a web page or Figma file, the exact images that were critiqued:
   ```bash
   python3 "<this skill's base directory>/critique_source.py" fetch <critique_id> <index>
   ```
   Don't take a fresh screenshot — a live page can have changed since.
3. Write the rebuild as **new files** beside the original (for example
   `index.whales.html`). Never modify the designer's own files unless they ask
   you to in so many words.
4. When it renders, take a screenshot at the critiqued screen's size and open
   it. whales checks the rebuild against the critique at the end of the turn
   and sends back anything still wrong; fix what it reports.
5. Show the designer the critiqued screen and the rebuild side by side:
   ```bash
   python3 "<this skill's base directory>/critique_source.py" compare "<before>" "<rebuilt file>"
   ```
   Open the `png` it prints (if it's null, open the PNG of the rebuilt page and
   give the comparison's `html` path).

## Other results

- `empty` — the source had no screens (a component library, a moodboard). Say
  what it holds.
- `failed` — say so plainly. Any read of your own is yours, not whales'.
- Critique isn't enabled for this account — say so.
- An upload error — relay it. A missing token means re-running the installer.
