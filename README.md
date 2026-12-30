# GiftDesk

GiftDesk is a personal agent built for [Fly.io Hack-mas](https://fly.io/hackmas/). It runs inside a Fly.io Sprite (`gift-desk`) and uses the Sprites GitHub connector to work with GitHub on the owner's behalf.

## How it works

- **Runs in a Sprite** — a persistent, sandboxed Linux computer on Fly.io, so the agent can keep state and run tools between sessions.
- **GitHub connector** — the Sprite is granted access to GitHub (scopes: `repo`, `read:org`) through the Sprites connector gateway, so no GitHub tokens live inside the Sprite.
- **Approval-first** — GiftDesk proposes actions before taking them. Anything that changes the outside world (commits, issues, messages, spending) waits for the owner's explicit approval first.

## Status

Hack-mas prototype (26 December 2026 – 1 January 2027). The Sprite is private to its Fly.io organisation.
