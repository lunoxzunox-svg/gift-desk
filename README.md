# GiftDesk

GiftDesk records gifts and writes thank-you drafts. You review each
draft before anything is logged to GitHub.

It runs on a Fly.io Sprite. The GitHub credential is added by the
Sprites connector gateway outside the Sprite, so this code never reads
or stores it.

Live demo: https://gift-desk-catce.sprites.app

The live demo runs with `GIFTDESK_DEMO_GUARD=0` for the judging
window, so a visitor approval there can create a real GitHub issue
(still rate-limited and capped at 20 issues per UTC day). The code
default is guard on; see "Demo guard" below.

Built for Fly.io Hack-mas 2026. The brief asked for a personal agent on
a Sprite with at least one Sprites connector. GiftDesk uses the GitHub
connector. AI helped build it. The demo video uses an assistant voice,
not the entrant's voice or face.

## What it does

- One command box, six intents. "Maya gave me a book, receipt
  R-1041, for my birthday" records the gift. "thank Maya" queues a
  draft for Maya's oldest unthanked gift. "who do I still need to
  thank?" reports who is owed and changes nothing. "run" starts the
  agent loop below. "recall something to read" finds gifts by meaning.
  "morning digest" returns the digest below. The data stays on the Sprite's disk when the
  Sprite sleeps.
- Agent loop with receipts: `POST /api/run` (or typing "run") makes
  GiftDesk observe the register, rank the debts, prepare drafts for
  the oldest ones that have none (at most 5 per run), then verify the
  ledger hash chain. The report lists each step with evidence. The
  loop never approves and never logs to GitHub; approval stays yours.
  Each run is written to the ledger as `agent.run`.
- GiftDesk ranks the next actions on the page: review a waiting draft
  first, then write drafts for the oldest debts. The same ranking and
  a plain-text digest are in `/api/state` as `plan` and `digest`.
- A gift recorded with a typo can be edited or deleted from the
  register (a waiting draft is rewritten on edit and removed on
  delete). Thanked gifts are locked, so an approved note never points
  at changed facts. Search shows "X of Y shown" with a clear button,
  the ledger can expand from the latest 8 entries to all of them, and
  the header shows when the page last refreshed (auto-refreshing, and
  flagging stale data instead of presenting it as current).
- It writes a thank-you draft. You can edit the text or switch between
  four tones: warm, brief, formal, and playful.
- If the same person gives you another gift, the register shows the
  earlier gift. The draft can mention it too. For example: "2nd gift
  from Maya, before: candle."
- A reminder at the top of the page names the person who has waited
  longest for a thank-you. It also says whether a draft is ready.
- Nothing is logged to GitHub until you click approve. The approval
  card shows where the note will go. If you reject the draft, nothing
  is sent. If the connector call fails, the draft stays in the queue
  and the gift stays unthanked.
- Each action goes into a ledger file. Every entry has a SHA-256 hash
  that covers the entry before it, so editing an old entry breaks the
  hash check.
- The demo page is public, so the code limits abuse. One client can
  add 20 gifts in 10 minutes, approve 10 notes in 10 minutes, and
  load the sample data 5 times in 10 minutes. At most 20 real GitHub
  issues can be created per UTC day. A blocked request gets HTTP 429
  with a Retry-After header. Rejecting a draft has no limit because
  it sends nothing. Duplicate gifts do not use quota. Example chips
  only fill the command box; nothing saves until Save gift is clicked.
- Demo guard is on by default. Visitor approvals run the full flow
  and are recorded in the ledger as demo approvals that logged
  nothing to GitHub. A real issue needs `GIFTDESK_OWNER_TOKEN` sent
  as the `X-GiftDesk-Owner` header, or an explicit
  `GIFTDESK_DEMO_GUARD=0` opt-out for a judging window. The token is
  never returned by the API.
- An approved note can reach the giver. Approval issues a share link
  (`/thanks/<token>`, noindex) showing the note and its ledger proof;
  copy it, or use the Copy note / WhatsApp / Email buttons on the
  approval card to send the text through your own accounts. GiftDesk
  itself never messages the giver. The token is not written to the
  ledger and is stripped from `/api/state`.
- Semantic recall is local and free: TF-IDF over the register plus a
  synonym map and fuzzy token matching, all in `agent.py`. No
  embedding API, no key, no network call. "something to read" finds
  the book, "warm winter clothing" finds the scarf, "overdue" finds
  debts older than a week, and each result says why it matched. The
  register search box uses the same recall.
- Voice capture uses the browser's built-in Web Speech API (free, no
  install). The microphone button fills the command box with the
  transcript; nothing saves until you check it and click Save gift.
  Audio never reaches the Sprite. Browsers without speech recognition
  disable the button and typing still works. Note: some browsers
  process speech in their own cloud service; GiftDesk itself sends
  no audio anywhere.
- Morning digest is proactive: computed on the Sprite from the
  register, shown on the page, and surfaced once each morning in
  your local time with the first action that needs you. Copy it, or
  opt in to a browser notification (permission-gated). It sends
  nothing to any server or person.
- It uses only the Python 3 standard library. There is nothing to
  install on the Sprite.

## How it is put together

```mermaid
flowchart LR
    Owner["Owner"] -->|"Maya gave me a book"| Sprite
    subgraph Sprite["Fly Sprite: gift-desk"]
        UI["server.py: page and JSON API"]
        Core["agent.py: gifts, drafts, approvals, ledger, limits"]
        Data[("gifts.json, approvals.json, ledger.jsonl")]
        UI --> Core --> Data
    end
    Core -->|"only after approval"| Gateway["Sprites connector gateway"]
    Gateway --> GitHub["GitHub issue with the thank-you text"]
```

The gateway adds the GitHub credential outside the Sprite. After a
successful approval, GiftDesk saves the issue link in the ledger and
shows it on the page.

The rate limit and daily cap are checked under the same lock that
records the decision. Two approvals sent at the same time cannot both
slip past the daily cap.

## Numbers on the page

The top panel shows how many gifts are recorded, how many people have
been thanked, how many still need a thank-you, and how many drafts are
waiting. Below that, one line gives the thank-you percentage, the
number of GitHub issues logged, the number of receipts saved, and the
number of decisions made.

The sample data has 8 gifts from 7 people. Maya appears twice (candle
and book, both thanked). Four gifts are marked thanked (Maya twice,
Kenji, Leo), four are not (Rina, Sari, Aisha, Tom), five receipts are
saved, and one draft (Tom's scarf) is waiting for approval. On the live demo, real visitor
gifts and approvals add to these numbers, so the page may show more.

| Check | Where to see it |
|---|---|
| Thank-you percentage | Top panel |
| Longest wait | Reminder above the register |
| Earlier gifts from the same person | Line under the gift in the register |
| Ledger integrity | Hash check next to the Ledger heading |
| Credential location | `key_on_sprite: false` from `/healthz` |
| Abuse limits | `stats.guardrails` from `/api/state` |
| Sent without approval | Always 0, because approval is required first |

## Run it locally

```bash
python3 server.py            # page and API on http://0.0.0.0:8080
./run.sh                     # supervised: restart on crash, backoff 2s-60s
python3 agent.py             # short demo in the terminal
python3 -m unittest -v       # 48 tests
```

On the Sprite, run `./run.sh` instead of bare `python3 server.py` so a
crash restarts the server with backoff and logs to `server.log`. Set
`GIFTDESK_HEALTH_URL=http://localhost:8080/healthz` for a start-up
health check in the log.

## Connector settings on the Sprite

Connect the GitHub connector in the Fly.io dashboard and grant it to
the `gift-desk` Sprite. Then set these variables on the Sprite:

```bash
export SPRITES_CONNECTOR_GATEWAY_URL="<gateway URL from Sprites>"
export SPRITES_CONNECTOR_NAME="github"
export SPRITES_CONNECTOR_TIMEOUT="10"
export GIFTDESK_DATA="/data"
export PORT="8080"
# Optional. These are the defaults. Set one to 0 to turn it off.
export GIFTDESK_ADD_LIMIT="20"
export GIFTDESK_APPROVE_LIMIT="10"
export GIFTDESK_RATE_WINDOW_SECONDS="600"
export GIFTDESK_DAILY_ISSUE_CAP="20"
export GIFTDESK_SEED_LIMIT="5"
export GIFTDESK_RUN_LIMIT="10"
# Supervisor only: GIFTDESK_HEALTH_URL, GIFTDESK_LOG,
# GIFTDESK_RESTART_DELAY, GIFTDESK_MAX_RESTARTS, GIFTDESK_CMD.
# Demo guard is on by default. Set an owner token so only requests
# with it in the X-GiftDesk-Owner header create real GitHub issues,
# or GIFTDESK_DEMO_GUARD=0 to opt out explicitly for judging.
# export GIFTDESK_OWNER_TOKEN="<choose a long random value>"
./run.sh
```

See `.env.example`. Do not put an API key or token in these variables.

## API

| Route | What it does |
|---|---|
| `GET /` | The GiftDesk page |
| `GET /api/state` | Gifts, drafts, reminders, ranked next actions (`plan`), text `digest`, giver history, ledger, stats |
| `POST /api/gifts` | Save a gift: `person`, `gift`, optional `receipt`, `occasion` |
| `POST /api/gifts/edit` | Correct an unthanked gift (waiting draft is rewritten); thanked gifts are locked |
| `POST /api/gifts/delete` | Delete an unthanked gift and its waiting draft; thanked gifts are kept |
| `POST /api/command` | One box, six intents: record ("Maya gave me a book, receipt R-1041"), draft ("thank Maya"), report ("who do I still need to thank?"), run the agent loop ("run"), recall ("recall something to read"), morning digest ("morning digest") |
| `POST /api/approvals` | Create a thank-you draft, with an optional `tone` |
| `POST /api/approvals/edit` | Change the text of a draft that is still waiting |
| `POST /api/approvals/tone` | Rewrite a waiting draft: warm, brief, formal, or playful |
| `POST /api/seed` | Load the sample gifts. Safe to call twice, restores one waiting draft if the queue is empty. Sends nothing. |
| `POST /api/decide` | Approve a draft (returns a `/thanks/<token>` share link) or reject it |
| `POST /api/run` | Agent loop: observe, plan, prepare up to 5 drafts, verify; approves and logs nothing |
| `POST /api/recall` | Local semantic recall: `query`, optional `limit`; ranked results with match reasons; read-only, no network |
| `POST /api/morning-digest` | Proactive digest; optional `tz_offset_minutes` for local greeting/date |
| `GET /thanks/<token>` | Shareable approved thank-you card with ledger proof (noindex) |
| `GET /favicon.svg`, `GET /og.svg`, `GET /og.png` | Signed-gift mark and share card (PNG 1200×630 for social previews) |
| `GET /healthz` | Health check and connector mode |

Adding gifts and approving drafts are rate-limited per client. Going
over a limit returns `429 {"error": ..., "retry_after": ...}` with a
Retry-After header. The request is not saved or sent.

## Limits of this demo

- If no gateway URL is set, GiftDesk runs in dry-run mode. It says so
  on the page and in the API, and approvals do not create GitHub
  issues.
- GiftDesk does not email or message the person who gave the gift.
  Approval gives the owner a share link and copy/WhatsApp/email
  buttons; sending the note is the owner's own action. With the demo
  guard on (the default), approval also does not create a GitHub
  issue; the ledger and share card are the record.
- The sample names and gifts are made up.
- The rate limits slow down abuse. They do not check who you are.
  Anyone with the demo link can add gifts and approve drafts within
  the limits, but with the demo guard on by default those approvals
  create no GitHub issues. Only the owner token (or an explicit
  `GIFTDESK_DEMO_GUARD=0`) allows real logging, still capped at 20
  issues per day.
