# GiftDesk — design system

Direction: **Aurora Bento**. Light, modern, alive — a contemporary
personal-agent product, not a costume and not a dark console. Pearl
ground with a slow-drifting aurora mesh (indigo / pink / peach blobs,
blurred, behind everything), glass-white bento cards, one brand
gradient (indigo `#6d5cff` → fuchsia `#d84fd8` → coral `#ff7a59`) as
the signal: hero highlight, primary buttons, progress bar,
approval-card border. Sora display, Inter UI, JetBrains Mono data.
Retired directions (do not drift back): Swiss editorial, Night Desk,
Correspondence Console, Post Room, GiftDesk OS dark-lime.

## Tokens

- Ground `#f5f6fb` + aurora blobs; card `rgba(255,255,255,.82)` glass,
  solid white inputs; line `#e4e6f2`
- Ink `#10122b`, muted `#555b7d`, faint `#8a90b3`
- Gradient signal above; semantic only: green `#0c7a4d` thanked/live,
  amber `#b97a00` owed/awaiting, red `#d92d20` error
- Bento stat tiles are saturated gradient blocks (indigo, pink, coral,
  ink) with white tabular numbers — the one loud surface, by design
- Radius 28px panels / 22px cards / 999px pills and buttons; soft
  indigo-tinted shadows, never grey-black
- Type scale: 11 mono label / 13 meta / 15 body / 21 card title /
  28 section / clamp(44-76) hero, Sora 800, tracking -.035em

## Motion rules

State change 150-250ms ease-out `cubic-bezier(.23,1,.32,1)`; enter =
opacity + 10px rise staggered by `--d`; hover lift <=3px; press
`scale(.97)`; live dot pulses. The only ambient motion is the aurora
drift (26-38s alternate) — it is the brand, not decoration on content.
`prefers-reduced-motion` disables everything including the aurora.

## Logo

**Wordmark only, two-tone (owner's pick, refined).** The logo is just
the text **GiftDesk** — Plus Jakarta Sans ExtraBold (800), 28px,
optical tracking -.055em. "Gift" in deep ink `#0b0e24`; "Desk" in the
Aurora gradient (indigo → fuchsia → coral, 92deg) so the CamelCase
seam carries the identity. No tile, no icon, no tagline in the
header lockup. Footer reuses the wordmark at 17px. Do not re-add a
symbol mark or tile to the header logo.

Identity system ("the signed gift"): where a symbol is required, the
mark is a white gift box signed with a check swoosh on the Aurora
tile — favicon, OG card, and the giver-facing `/thanks/<token>` card
(wordmark + rotated THANKED stamp + ledger proof). The stamp motif
(Logged ✓ / THANKED ✓, rotated -3/-4deg, green) is the memorable
signature across approval moment, OG card and share card. The
gradient lives only on "Desk", the favicon/OG tile, and the signal
surfaces named above.

## 10-skill trace (GitHub skill principles applied; not installed locally)

1. impeccable (pbakaus) — anti-slop audit: generic outline gift icon
   flagged and retired; detector-style pass on the mark itself
2. anthropics/skills frontend-design — one gradient signal, type system
3. emilkowalski/skills — motion only on state change, 150-250ms, press .97
4. taste-skill (Leonxlnx) — named art direction "Aurora Bento", dials 6/4/6;
   logo judged against the direction, not in isolation
5. logo-design — simplicity, scalability, mono/greyscale survival,
   negative space, grid construction, 16px minimum-size test
6. ui-ux-pro-max — bento KPI tiles, spotlight command, focus rings
7. MengTo/Skills — design-first: mark prototyped and rendered at real
   sizes before touching production code
8. awesome-claude-design — DESIGN.md as the brand source of truth so
   future sessions reproduce the mark instead of drifting
9. zstvns/design-buddy — critique loop: three candidates rendered,
   weakest two rejected with reasons recorded above
10. product_publish_audit_loop — tests + screenshots + overflow check;
    deploy and live audit are the parent's step

## Hard rules

- Name stays **GiftDesk** (repo / X post / demo URL already public).
- Full English. No emoji UI. Colour encodes state or brand, never
  random decoration outside the bento tiles and avatars.
- Every claim on the page must be true of the running product
  (dry-run labelled, key custody, 0 sends without approval).

## Living interaction layer (10-skill principles)
ui-ux-pro-max hierarchy/scrollspy, frontend-design system, genjutsu/gsap-style
rAF pointer spotlight + tilt (transform only), lottie-style micro-feedback
(ripple, toast pop, token pop), motion/emil 150-550ms ease-out state change,
iart/remotion frame discipline (count-up 650ms, reveal stagger, progress bar
scaleX), machine/threejs restraint: no WebGL payload on a Sprite, depth via
perspective tilt + layered aurora. prefers-reduced-motion disables all.

## Agent surface (max pass)

- Command box is the agent: record / draft / report intents, parsed
  live in the preview line. Example chips fill the box only; saving
  always takes an explicit click.
- "Next actions, ranked by GiftDesk" strip sits under the reminder:
  sign waiting drafts before writing new ones, oldest debt first.
- Approval moment: buttons lock, a rotated Logged/Rejected stamp
  lands on the card (700ms, skipped under reduced-motion), then the
  queue refreshes and focus moves to the queue heading. Cmd/Ctrl+Enter
  in a draft approves it.
- Ledger collapses consecutive identical entries with a ×N count so
  test residue cannot dominate the record.

## Agent loop + share surface

- "run" intent / `POST /api/run`: observe → plan → act → verify
  report rendered under Next actions, proof line with ledger head
  hash, "logged to GitHub: 0 · approved by agent: 0". The loop
  prepares drafts only; it never approves.
- Approval card carries "Send it to <person> yourself": Copy note,
  WhatsApp, Email. Decide toast adds Copy share link + open link.
  Thanked register rows keep a Copy note button.
- Demo guard copy states the default plainly: visitor approval is
  recorded, logs nothing, real logging needs the owner token.
