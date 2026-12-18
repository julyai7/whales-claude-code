---
name: design-profile
description: Apply the designer's own established design conventions — their colours, type, spacing, radii — when they want UI built or checked in their own style, through the `whales` tool. Use when the designer asks for their conventions or style, asks whether something matches their design system, asks what they did before, or reacts to a design. Triggers on "use my conventions", "in my style", "restyle this in my style", "does this match my design system", "how did I handle this last time". Also when they ask by the designer's name, as in "what would [designer name] do here" or "how would [designer name] approach this problem". Not for rebuilding a screen whales critiqued — that rebuild follows the critiqued screen.
---

# Designing with this designer's own conventions

whales holds this designer's established conventions, derived from their real
past work — Figma files, live sites, and designs they have already accepted or
rejected. The point of this skill is that you stop guessing at values they have
already decided. Everything goes through the `whales` tool; pass
`client_session_id` on every call.

## When they want their own conventions

Not a step for every piece of UI: use it when the designer wants the work in
their own style, or asks whether something matches their conventions. Then,
**before you write**, ask whales with their words, e.g.
`whales(request="their conventions for building a pricing page")`. A draft
built on invented values has to be thrown away rather than nudged.

Pass `product` only when you know it exactly. Their products can genuinely
disagree, and an average of two products' palettes is a palette neither uses.

**Use what it returns literally.** If it states a spacing base unit, use
multiples of it. If it names six colours, use those six. A value that isn't in
it is one you are inventing on the designer's behalf — sometimes right, but
say so; never silently.

If whales has no conventions yet, say so plainly and design from first
principles. Don't pad the gap with generic defaults presented as theirs.

## When you need to know what they did before

Ask `whales` rather than reasoning from this conversation. "How did I handle
nav hierarchy last time?" has an actual recorded answer; an inferred one reads
exactly like a real memory and isn't. Call it again for each follow-up.

## When they ask by name

"What would Maya do here?" and "How would Maya approach this problem?" are the
same question as "what would I do", when Maya is the designer whose whales
account this is. The person asking may be the designer or someone working with
them. Ask whales with their words, e.g.
`whales(request="how would Maya approach this empty state")`, and answer from
what it returns: what they did in this situation before, and the conventions
that apply. Where whales has nothing on it, say so; don't guess what they
would do and present it as theirs.

A name that isn't theirs (a well-known designer, a teammate) is not a whales
question: whales only knows the signed-in designer. If you can't tell whose
name it is, ask once.

## After you produce or revise a design

whales checks the turn against their conventions at the end of it and sends
back what falls outside them. Fix what it reports, and tell the designer which
values are ones they haven't used before — the out-of-convention list is the
useful half.

## After you build something that only shows when someone acts

After a turn that changes UI, whales opens the running dev server in a hidden
browser and records the motion, hover, focus and scroll it can reach on its
own. It cannot open a modal, step through a flow or submit a form. When you
built one of those, write a recipe so the next capture reaches it:
`.whales/recipes/<name>.json` with a `route` and `steps`. Each step has `do`
(`click`, `hover`, `fill` with `text`, `press` with `key`, `scroll` with `y`,
`wait` with `ms`, or `goto` with `route`), a `selector`, an optional short
`label`, and `"frames": true` on a step whose transition matters.

```json
{"route": "/book", "steps": [
  {"do": "click", "selector": "[data-test=next]", "label": "next", "frames": true},
  {"do": "fill", "selector": "input[name=email]", "text": "a@example.com"},
  {"do": "click", "selector": "button[type=submit]", "label": "submit", "frames": true}
]}
```

Use selectors that survive a restyle (roles, labels, `data-` attributes), not
utility classes. Tell the designer in one line that you added it.

## When they react

- To a whales critique → `whales(intent="feedback", request=<their words>,
  critique_id=…)`, or `whales(intent="approve", critique_id=…)` when they
  accept it (see the universal-critique skill).
- To a design you built → whales reads their reaction from the conversation;
  there's nothing to call. Don't paraphrase it back to them as a rule.

## Don't

- When the designer wants their conventions, don't generate UI first and
  reconcile afterwards.
- Don't apply their conventions to a rebuild of a screen whales critiqued — the
  critiqued screen is the reference there.
- Don't merge conventions across products, or present one product's palette as
  the designer's general taste.
- Don't invent values to fill a gap without saying that's what you're doing.
