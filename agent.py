"""GiftDesk core: a personal holiday agent for a Fly.io Sprite.

Design rules (the whole pitch, enforced in code):
1. Nothing leaves without explicit human approval (fail-closed queue).
2. Service keys never enter the Sprite: outbound calls go through the
   Sprites connector gateway named by environment variables. This process
   holds no GitHub credential of its own.
3. Every state change is written to a hash-chained, append-only ledger,
   so the owner can audit exactly what the agent did and when.
4. Without a configured gateway the connector runs in clearly labelled
   dry-run mode. It never pretends a message was sent.
5. The public demo is abuse-bounded: per-client rate limits on adding
   gifts and approving sends, plus a daily cap on real connector
   issues. Tripping a guardrail sends and files nothing.
6. Demo guard is ON by default: a public visitor approval is recorded
   on the Sprite and logs nothing to GitHub. A real issue needs the
   owner token (GIFTDESK_OWNER_TOKEN, sent as X-GiftDesk-Owner), or an
   explicit GIFTDESK_DEMO_GUARD=0 opt-out for a judging window. The
   token is an owner secret for this app, not a service key; it is
   never returned by the API.
7. The agent does more than store rows: it parses intents (record a
   gift, draft a thank-you, report who is still owed), ranks the next
   actions, writes a plain digest, and can run a bounded plan-act-
   verify loop (agent_run) that prepares drafts and reports each step
   with ledger evidence. It still never acts outward without approval.
8. An approved thank-you can reach the giver: approval issues a
   capability share link (/thanks/<token>) the owner can copy or send
   through their own WhatsApp/email. The token is never written to
   the ledger or listed by the state API.
9. Recall, voice and the morning digest cost nothing and call nobody:
   semantic recall is local TF-IDF + synonym/fuzzy matching in this
   file (no embedding API, no key), voice capture is the browser's
   built-in Web Speech API (audio never reaches the Sprite; the
   transcript only fills the command box for the owner to confirm),
   and the morning digest is computed from the register on the
   Sprite and surfaced proactively by the page in the morning.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import pathlib
import secrets
import threading
import time
import urllib.request
import urllib.error
import uuid

DATA_DIR = pathlib.Path(os.environ.get("GIFTDESK_DATA", "."))
GIFTS_FILE = DATA_DIR / "gifts.json"
LEDGER_FILE = DATA_DIR / "ledger.jsonl"
APPROVALS_FILE = DATA_DIR / "approvals.json"

MAX_FIELD = 200
MAX_DRAFT = 1000
ISSUE_REPO = "lunoxzunox-svg/gift-desk"
DESTINATION = f"GitHub issue in {ISSUE_REPO} (thank-you log)"
TONES = ("warm", "brief", "formal", "playful")


# ------------------------------------------------------------- guardrails
class RateLimitError(ValueError):
    """Raised when a public-demo guardrail trips. Carries retry_after
    seconds so the HTTP layer can answer 429 + Retry-After."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def guardrail_config() -> dict:
    """Public-demo abuse limits, tunable on the Sprite without a deploy.

    Defaults are generous for a human judge (20 adds / 10 approvals per
    10 minutes per client, 20 connector issues per UTC day) and useless
    for a flood. Set any limit to 0 to disable that one guardrail.
    """
    return {
        "add_limit": _env_int("GIFTDESK_ADD_LIMIT", 20),
        "approve_limit": _env_int("GIFTDESK_APPROVE_LIMIT", 10),
        "seed_limit": _env_int("GIFTDESK_SEED_LIMIT", 5),
        "window_seconds": max(1, _env_int("GIFTDESK_RATE_WINDOW_SECONDS", 600)),
        "daily_issue_cap": _env_int("GIFTDESK_DAILY_ISSUE_CAP", 20),
        "run_limit": _env_int("GIFTDESK_RUN_LIMIT", 10),
        # Safe by default: visitor approvals log nothing outward.
        # Real issues need the owner token, or an explicit
        # GIFTDESK_DEMO_GUARD=0 opt-out (judging window). A configured
        # owner token always keeps the guard on. Token never exposed.
        "demo_guard": bool(os.environ.get("GIFTDESK_OWNER_TOKEN"))
        or os.environ.get("GIFTDESK_DEMO_GUARD", "1").strip().lower()
        not in ("0", "false", "off", "no"),
    }


_RATE_EVENTS: dict[tuple[str, str], list[float]] = {}
_RATE_LOCK = threading.Lock()
_DECIDE_LOCK = threading.RLock()


def _rate_check(action: str, client_id: str, limit: int, window: int) -> None:
    """Sliding-window check; only successful actions are recorded."""
    if limit <= 0:
        return
    now = time.monotonic()
    with _RATE_LOCK:
        events = [t for t in _RATE_EVENTS.get((action, client_id), [])
                  if now - t < window]
        _RATE_EVENTS[(action, client_id)] = events
        if len(events) >= limit:
            retry = int(window - (now - events[0])) + 1
            raise RateLimitError(
                f"Rate limit: too many {action} actions from this client. "
                f"Try again in about {retry} seconds — nothing was filed or sent.",
                retry_after=retry)


def _rate_record(action: str, client_id: str) -> None:
    with _RATE_LOCK:
        _RATE_EVENTS.setdefault((action, client_id), []).append(time.monotonic())


def issues_today() -> int:
    """Real connector issues logged today (UTC), from approval records."""
    today = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    count = 0
    for a in load_approvals():
        delivery = a.get("delivery") or {}
        if (delivery.get("issue_url") or delivery.get("issue_number")) \
                and str(a.get("decided_at") or "").startswith(today):
            count += 1
    return count


def _daily_cap_check() -> None:
    cap = guardrail_config()["daily_issue_cap"]
    if cap > 0 and issues_today() >= cap:
        now = _dt.datetime.now(_dt.timezone.utc)
        midnight = (now + _dt.timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        raise RateLimitError(
            f"Daily connector cap reached ({cap} issues today). "
            "This approval stays pending and nothing was logged to GitHub; "
            "it can be approved tomorrow (UTC).",
            retry_after=int((midnight - now).total_seconds()) + 1)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _clean(value: object, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} is required")
    if len(text) > MAX_FIELD:
        raise ValueError(f"{field} must be {MAX_FIELD} characters or fewer")
    return text


# ---------------------------------------------------------------- ledger
def ledger_append(event: str, payload: dict) -> dict:
    """Append one hash-chained entry. Returns the entry."""
    prev = "0" * 64
    if LEDGER_FILE.exists():
        lines = [ln for ln in LEDGER_FILE.read_text().splitlines() if ln.strip()]
        if lines:
            prev = json.loads(lines[-1])["hash"]
    entry = {"at": _now(), "event": event, "payload": payload, "prev": prev}
    entry["hash"] = hashlib.sha256(
        json.dumps(entry, sort_keys=True).encode()
    ).hexdigest()
    with LEDGER_FILE.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry


def ledger_read(limit: int = 100) -> list[dict]:
    if not LEDGER_FILE.exists():
        return []
    rows = [json.loads(ln) for ln in LEDGER_FILE.read_text().splitlines() if ln.strip()]
    for row in rows:
        try:
            row["at_readable"] = _dt.datetime.fromisoformat(row["at"]).strftime("%d %b %Y, %H:%M UTC")
        except (KeyError, ValueError):
            row["at_readable"] = row.get("at", "")
        payload = row.get("payload", {})
        delivery = payload.get("delivery") or {}
        row.setdefault("target", payload.get("target") or (
            f"{payload['person']} — {payload['gift']}" if payload.get("gift")
            else payload.get("person") or DESTINATION))
        row.setdefault("result", payload.get("result") or {
            "gift.added": "Tracked; nothing logged to GitHub",
            "gift.edited": "Gift corrected; nothing logged to GitHub",
            "gift.deleted": "Gift removed; nothing logged to GitHub",
            "approval.requested": "Queued for approval; nothing logged to GitHub",
            "approval.edited": "Draft updated; nothing logged to GitHub",
            "approval.tone": "Draft tone changed; nothing logged to GitHub",
            "demo.seeded": "Sample data loaded; nothing logged to GitHub",
            "agent.run": "Agent loop ran; drafts prepared, nothing logged to GitHub",
            "approval.rejected": "Rejected; nothing logged to GitHub",
            "approval.failed": "Connector failed; still pending",
            "approval.approved": (
                f"Logged as GitHub issue #{delivery['issue_number']}"
                if delivery.get("issue_number") else "Approved"),
        }.get(row.get("event"), "Recorded"))
        row.setdefault("issue_url", payload.get("issue_url") or delivery.get("issue_url"))
        row["event_label"] = {
            "gift.added": "Gift recorded",
            "gift.edited": "Gift edited",
            "gift.deleted": "Gift deleted",
            "approval.requested": "Draft queued",
            "approval.edited": "Draft edited",
            "approval.tone": "Draft tone changed",
            "approval.approved": "Draft approved",
            "approval.rejected": "Draft rejected",
            "approval.failed": "Logging failed",
            "agent.run": "Agent run",
            "demo.seeded": "Sample data loaded",
        }.get(row.get("event"), str(row.get("event", "Recorded")).replace(".", " ").replace("_", " ").title())
        if row.get("event") in ("demo.seeded", "agent.run") and not payload.get("target"):
            row["target"] = "Sample register" if row["event"] == "demo.seeded" else "Agent loop"
    return rows[-limit:]


def ledger_head() -> str:
    """Hash of the newest ledger entry (the chain head), or zeros."""
    if not LEDGER_FILE.exists():
        return "0" * 64
    lines = [ln for ln in LEDGER_FILE.read_text().splitlines() if ln.strip()]
    return json.loads(lines[-1])["hash"] if lines else "0" * 64


def ledger_verify() -> bool:
    prev = "0" * 64
    for row in ledger_read(limit=10**9):
        body = {k: row[k] for k in ("at", "event", "payload", "prev")}
        if row["prev"] != prev:
            return False
        if hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() != row["hash"]:
            return False
        prev = row["hash"]
    return True


# ------------------------------------------------------------------ gifts
def _load(path: pathlib.Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def _save(path: pathlib.Path, value) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2))
    tmp.replace(path)


def load_gifts() -> list[dict]:
    return _load(GIFTS_FILE, [])


def add_gift(person: str, gift: str, receipt: str = "", occasion: str = "Holiday",
             client_id: str = "local", _rate_exempt: bool = False) -> dict:
    person, gift = _clean(person, "person"), _clean(gift, "gift")
    receipt = str(receipt or "").strip()[:MAX_FIELD]
    occasion = _clean(occasion or "Holiday", "occasion")
    gifts = load_gifts()
    for g in gifts:  # dedupe: same person + gift is one record, not two
        if g["person"].lower() == person.lower() and g["gift"].lower() == gift.lower():
            raise ValueError(f"Duplicate: {person} / {gift} is already tracked")
    cfg = guardrail_config()
    if not _rate_exempt:  # duplicates/invalid input never consume quota
        _rate_check("add", client_id, cfg["add_limit"], cfg["window_seconds"])
    record = {
        "id": uuid.uuid4().hex[:12],
        "person": person,
        "gift": gift,
        "receipt": receipt,
        "occasion": occasion,
        "thanked": False,
        "at": _now(),
    }
    gifts.append(record)
    _save(GIFTS_FILE, gifts)
    if not _rate_exempt:
        _rate_record("add", client_id)
    ledger_append("gift.added", {"id": record["id"], "person": person, "gift": gift,
        "target": f"{person} — {gift}", "result": "Tracked; nothing logged to GitHub"})
    return record


def edit_gift(gift_id: str, person: str, gift: str, receipt: str = "",
              occasion: str = "Holiday") -> dict:
    """Correct a register entry. Thanked gifts are locked so an approved
    note/share link can never silently point at different facts."""
    person, gift = _clean(person, "person"), _clean(gift, "gift")
    receipt = str(receipt or "").strip()[:MAX_FIELD]
    occasion = _clean(occasion or "Holiday", "occasion")
    gifts = load_gifts()
    record = next((g for g in gifts if g["id"] == gift_id), None)
    if record is None:
        raise ValueError("Gift not found")
    if record["thanked"]:
        raise ValueError("Thanked gifts are locked; the approved note already refers to them")
    if any(g["id"] != gift_id and g["person"].lower() == person.lower()
           and g["gift"].lower() == gift.lower() for g in gifts):
        raise ValueError(f"Duplicate: {person} / {gift} is already tracked")
    before = {k: record.get(k, "") for k in ("person", "gift", "receipt", "occasion")}
    record.update(person=person, gift=gift, receipt=receipt, occasion=occasion)
    _save(GIFTS_FILE, gifts)
    approvals = load_approvals()
    changed = False
    for item in approvals:
        if item["gift_id"] == gift_id and item["status"] == "pending":
            item["person"] = person
            item["draft"] = draft_thank_you(record, tone=item.get("tone", "warm"))
            changed = True
    if changed:
        _save(APPROVALS_FILE, approvals)
    ledger_append("gift.edited", {"id": gift_id, "person": person, "gift": gift,
        "before": before, "target": f"{person} — {gift}",
        "result": "Gift corrected; nothing logged to GitHub"})
    return record


def delete_gift(gift_id: str) -> dict:
    """Remove an unthanked gift and any pending draft for it. Thanked
    gifts stay, preserving approved-note and share-link history."""
    gifts = load_gifts()
    record = next((g for g in gifts if g["id"] == gift_id), None)
    if record is None:
        raise ValueError("Gift not found")
    if record["thanked"]:
        raise ValueError("Thanked gifts cannot be deleted; their approved note is part of the ledger history")
    _save(GIFTS_FILE, [g for g in gifts if g["id"] != gift_id])
    approvals = load_approvals()
    kept = [a for a in approvals if not (
        a["gift_id"] == gift_id and a["status"] == "pending")]
    if len(kept) != len(approvals):
        _save(APPROVALS_FILE, kept)
    ledger_append("gift.deleted", {"id": gift_id, "person": record["person"],
        "gift": record["gift"], "target": f"{record['person']} — {record['gift']}",
        "result": "Gift removed; nothing logged to GitHub"})
    return {"deleted": record, "pending_drafts_removed": len(approvals) - len(kept)}


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def giver_memory(person: str | None = None) -> list[dict] | dict | None:
    """What the desk remembers about each giver, from past gifts.

    Repeat givers are the point: the register knows Maya's book was not
    her first kindness, and drafts/nudges can say so.
    """
    by_person: dict[str, dict] = {}
    # Chronology is by gift date, not insertion order: a backdated seed
    # gift (or a gift recorded late) must still read as the earlier one.
    for g in sorted(load_gifts(), key=lambda g: (g.get("at", ""), g["id"])):
        key = g["person"].lower()
        mem = by_person.setdefault(key, {
            "person": g["person"], "gifts": [], "occasions": [],
            "thanked": 0, "awaiting": 0, "receipts": 0, "last_at": g.get("at", ""),
        })
        mem["gifts"].append(g["gift"])
        if g.get("occasion") and g["occasion"] not in mem["occasions"]:
            mem["occasions"].append(g["occasion"])
        mem["thanked" if g["thanked"] else "awaiting"] += 1
        mem["receipts"] += 1 if g.get("receipt") else 0
        mem["last_at"] = max(mem["last_at"], g.get("at", ""))
    memories = []
    for mem in by_person.values():
        mem["count"] = len(mem["gifts"])
        mem["repeat"] = mem["count"] > 1
        mem["summary"] = (
            f"{_ordinal(mem['count'])} gift from {mem['person']}"
            + (f" · before: {', '.join(mem['gifts'][:-1])}" if mem["repeat"] else "")
        )
        memories.append(mem)
    memories.sort(key=lambda m: (-m["count"], m["person"].lower()))
    if person is not None:
        return next((m for m in memories if m["person"].lower() == person.lower()), None)
    return memories


def _past_gifts(record: dict) -> list[str]:
    """Gifts from this person recorded before this one, oldest first.

    The current gift is excluded by id, not by name, and later gifts
    never leak into an earlier gift's memory line or draft.
    """
    # Strictly by date: only gifts dated before this one count, even if
    # they were inserted later (backdated seed) or this record is not
    # in the store yet. A later-dated gift never leaks backwards.
    same = [g for g in load_gifts()
            if g["person"].lower() == record["person"].lower()
            and g["id"] != record.get("id")
            and g.get("at", "") < record.get("at", "")]
    same.sort(key=lambda g: (g.get("at", ""), g["id"]))
    return [g["gift"] for g in same]


def gift_memory_summary(record: dict) -> str:
    """Per-gift memory line. Empty for a person's first gift."""
    past = _past_gifts(record)
    if not past:
        return ""
    return (f"{_ordinal(len(past) + 1)} gift from {record['person']}"
            f" · before: {', '.join(past)}")


def annotate_gifts(gifts: list[dict]) -> list[dict]:
    return [{**g, "memory_summary": gift_memory_summary(g)} for g in gifts]


def draft_thank_you(record: dict, sender: str = "Lunox", tone: str = "warm") -> str:
    """Draft in one of four tones; repeat givers get remembered, by name."""
    if tone not in TONES:
        raise ValueError(f"tone must be one of: {', '.join(TONES)}")
    person, gift = record["person"], record["gift"]
    occasion = record.get("occasion", "holiday").lower()
    past = _past_gifts(record)
    remembered = f" — and I have not forgotten the {past[-1]} before it" if past else ""
    if tone == "brief":
        return f"{person} — thank you for the {gift}{remembered}. It meant a lot. — {sender}"
    if tone == "formal":
        return (
            f"Dear {person}, I am writing to thank you for the {gift}. "
            f"Your generosity this {occasion} season{remembered} is deeply appreciated, "
            f"and I hope the season returns your kindness in kind. With gratitude, {sender}"
        )
    if tone == "playful":
        return (
            f"{person}! The {gift} is officially a season highlight{remembered}. "
            f"Thank you for knowing exactly what would land. "
            f"May your {occasion} be as well-chosen as your gifts. — {sender}"
        )
    return (
        f"Hi {person}, thank you so much for the {gift}. "
        f"It was thoughtful and it genuinely meant a lot{remembered}. "
        f"Hope your {occasion} season is as kind to you "
        f"as you were to me. — {sender}"
    )


def proactive_nudges(now: _dt.datetime | None = None) -> list[dict]:
    """The desk speaks first: who is still owed thanks, oldest debt first.

    A nudge never sends anything — it only surfaces the debt and the next
    owner action (draft it, or sign the draft already waiting).
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    pending = {a["gift_id"]: a for a in load_approvals() if a["status"] == "pending"}
    nudges = []
    for g in load_gifts():
        if g["thanked"]:
            continue
        try:
            filed = _dt.datetime.fromisoformat(g["at"])
            if filed.tzinfo is None:
                filed = filed.replace(tzinfo=_dt.timezone.utc)
        except (KeyError, ValueError):
            filed = now
        days = max(0, (now - filed).days)
        waiting = g["id"] in pending
        urgency = "overdue" if days >= 7 else "due" if days >= 3 else "fresh"
        when = "today" if days == 0 else "1 day" if days == 1 else f"{days} days"
        nudges.append({
            "gift_id": g["id"], "person": g["person"], "gift": g["gift"],
            "days_waiting": days, "urgency": urgency,
            "action": "sign" if waiting else "draft",
            "approval_id": pending[g["id"]]["id"] if waiting else None,
            "message": (
                f"{g['person']} is still owed thanks for the {g['gift']} ({when}). "
                + ("A draft is waiting for your signature." if waiting
                   else "No draft yet — the desk can write one.")
            ),
        })
    nudges.sort(key=lambda n: (-n["days_waiting"], n["person"].lower()))
    return nudges


_OCCASIONS = ("birthday", "housewarming", "holiday", "christmas",
              "wedding", "anniversary")
_MAX_COMMAND = 500


def _strip_trailing_clause(raw: str, marker: str) -> tuple[str, str] | None:
    """Remove a trailing '<marker> <value>' clause without regex.

    Linear string scan only (Sonar S8786): the value is the final
    whitespace-separated token(s) after the last marker occurrence.
    Returns (remaining, value) or None.
    """
    low = raw.lower()
    idx = low.rfind(marker)
    if idx <= 0:
        return None
    value = raw[idx + len(marker):].strip().rstrip(".").strip()
    if not value:
        return None
    return raw[:idx].rstrip(" ,;"), value


def parse_command_full(text: str) -> dict:
    """Parse 'Maya gave me a book, receipt R-1041, for my birthday'.

    Receipt and occasion clauses are optional and can appear in either
    order. Returns person/gift/receipt/occasion ready for add_gift.
    Implemented with bounded string operations, no backtracking regex
    over user input (Sonar S8786).
    """
    raw = str(text or "").strip()
    if len(raw) > _MAX_COMMAND:
        raise ValueError("Try: Maya gave me a book")
    receipt, occasion = "", "Holiday"
    # Two passes so receipt/occasion clauses work in either order.
    for _ in range(2):
        stripped = _strip_trailing_clause(raw, " receipt ")
        if stripped and not receipt:
            candidate, value = stripped
            if value.lower().startswith("number "):
                value = value[7:].strip()
            if value and (value[0].isalnum()) and all(
                    ch.isalnum() or ch in "_-/" for ch in value):
                raw, receipt = candidate, value
                continue
        low = raw.lower().rstrip(".").rstrip()
        matched = False
        for name in _OCCASIONS:
            for prefix in (" for my ", " for the ", " for "):
                suffix = prefix + name
                if low.endswith(suffix):
                    raw = raw[:len(raw) - len(suffix)].rstrip(" ,;")
                    occasion = "Holiday" if name == "christmas" else name.capitalize()
                    matched = True
                    break
            if matched:
                break
        if not matched:
            break
    marker = " gave me "
    idx = raw.lower().find(marker)
    if idx <= 0:
        raise ValueError("Try: Maya gave me a book")
    person = raw[:idx].strip()
    gift = raw[idx + len(marker):].strip().rstrip(".").strip()
    for article in ("a ", "an ", "the "):
        if gift.lower().startswith(article):
            gift = gift[len(article):].strip()
            break
    if not person or not gift:
        raise ValueError("Try: Maya gave me a book")
    return {"person": _clean(person, "person"),
            "gift": _clean(gift, "gift"),
            "receipt": receipt[:MAX_FIELD], "occasion": occasion}


def parse_command(text: str) -> tuple[str, str]:
    """Parse a plain command like 'Maya gave me a book' -> (person, gift)."""
    parsed = parse_command_full(text)
    return parsed["person"], parsed["gift"]


def add_gift_from_command(text: str, client_id: str = "local") -> dict:
    parsed = parse_command_full(text)
    return add_gift(parsed["person"], parsed["gift"], parsed["receipt"],
                    parsed["occasion"], client_id=client_id)


def handle_command(text: str, client_id: str = "local") -> dict:
    """One box, three intents. The agent records, drafts, or reports.

    - "Maya gave me a book[, receipt R-1041][, for my birthday]" records.
    - "thank Maya" / "draft a thank-you for Maya" queues a draft for
      Maya's oldest unthanked gift (or returns the draft already waiting).
    - "who do I still need to thank?" / "status" reports, changing nothing.
    - "run" / "prepare my thank-yous" runs the bounded agent loop:
      observe, plan, prepare drafts, verify, report with evidence.
    - "recall <words>" / "find <words>" / "who gave me <words>"
      runs local semantic recall over the register; changes nothing.
    - "morning digest" / "good morning" returns the proactive digest.
    Drafting still sends nothing; approval remains a separate human act.
    """
    raw = str(text or "").strip()
    if len(raw) > _MAX_COMMAND:
        raise ValueError("Try: Maya gave me a book")
    low = raw.lower().rstrip(".?!").strip()
    words = low.split()
    first = words[0] if words else ""
    if first in ("run", "prepare") or low.startswith(
            ("do the next step", "agent run")):
        return agent_run(client_id=client_id)
    if low in ("morning digest", "good morning", "morning"):
        return {"intent": "morning", "morning_digest": morning_digest(),
                "digest": digest(), "plan": agent_plan()}
    recall_query = None
    for prefix in ("recall ", "find ", "search for ", "search ",
                   "who gave me "):
        if low.startswith(prefix):
            recall_query = raw[len(prefix):].strip().rstrip("?").strip()
            break
    if recall_query is None and low.startswith("what did ") and \
            " give me" in low:
        tail = raw[low.index(" give me") + len(" give me"):].strip()
        recall_query = tail[4:].strip() if tail.lower().startswith("for ") else tail
    if recall_query:
        query = _clean(recall_query, "query")
        return {"intent": "recall", "query": query,
                "results": semantic_recall(query)}
    if low in ("status", "summary", "digest") or (
            first == "who" and "thank" in words):
        return {"intent": "status", "digest": digest(),
                "nudges": proactive_nudges(), "plan": agent_plan()}
    thank_person = None
    body = raw[7:].strip() if low.startswith("please ") else raw
    body_low = body.lower()
    for prefix in ("thank ", "draft a thank-you for ",
                   "draft thank-you for ", "draft a thank you for ",
                   "draft thank you for "):
        if body_low.startswith(prefix):
            thank_person = body[len(prefix):].strip().rstrip(".").strip()
            break
    if thank_person:
        person = _clean(thank_person, "person")
        owed = [g for g in load_gifts()
                if g["person"].lower() == person.lower() and not g["thanked"]]
        if not owed:
            raise ValueError(f"No unthanked gift from {person} is recorded")
        owed.sort(key=lambda g: (g.get("at", ""), g["id"]))
        record = owed[0]
        waiting = next((a for a in load_approvals()
                        if a["gift_id"] == record["id"]
                        and a["status"] == "pending"), None)
        item = waiting or request_approval(record["id"])
        return {"intent": "draft", "approval": item, "gift": record,
                "already_waiting": bool(waiting)}
    record = add_gift_from_command(raw, client_id=client_id)
    return {"intent": "add", "gift": record, **record}


def agent_plan(limit: int = 5) -> list[dict]:
    """Ranked next actions, oldest debt first. Advice only: each step
    still needs the owner to click. Signing a waiting draft outranks
    writing a new one; overdue debts outrank fresh ones."""
    plan = []
    for n in proactive_nudges():
        plan.append({
            "kind": "sign" if n["action"] == "sign" else "draft",
            "person": n["person"], "gift": n["gift"],
            "gift_id": n["gift_id"], "approval_id": n["approval_id"],
            "urgency": n["urgency"], "days_waiting": n["days_waiting"],
            "reason": n["message"],
        })
    rank = {"sign": 0, "draft": 1}
    plan.sort(key=lambda p: (rank[p["kind"]], -p["days_waiting"],
                             p["person"].lower()))
    return plan[:limit]


def agent_run(limit: int = 3, client_id: str | None = None) -> dict:
    """Bounded plan-act-verify loop. This is the agent working, with
    receipts: observe the register, rank the debts, prepare drafts for
    the oldest ones that have none, then verify the ledger chain.

    Hard bounds: at most `limit` drafts per run (1-5), internal state
    only, never approves, never logs to GitHub, never sends. Every
    step is reported with evidence and the run itself is written to
    the hash-chained ledger, so a judge can audit what the agent did.
    """
    limit = max(1, min(5, int(limit or 3)))
    cfg = guardrail_config()
    if client_id is not None:
        _rate_check("run", client_id, cfg["run_limit"], cfg["window_seconds"])
    steps = []
    before = stats()
    steps.append({
        "step": "observe",
        "detail": (f"{before['gifts']} gifts, {before['awaiting_thanks']} "
                   f"still owed, {_plural(before['pending_approvals'], 'draft')} "
                   "already waiting"),
        "evidence": {"ledger_entries": before["ledger_entries"],
                     "ledger_valid": before["ledger_valid"]},
    })
    plan = agent_plan(limit=10)
    steps.append({
        "step": "plan",
        "detail": ("; ".join(
            f"{'review' if p['kind'] == 'sign' else 'draft'} "
            f"{p['person']} ({p['days_waiting']}d, {p['urgency']})"
            for p in plan[:5]) or "nothing owed"),
        "evidence": {"ranked_actions": len(plan)},
    })
    created = []
    for step in plan:
        if len(created) >= limit:
            break
        if step["kind"] != "draft":
            continue  # waiting drafts need the owner, not the agent
        item = request_approval(step["gift_id"])
        created.append({"approval_id": item["id"], "person": item["person"],
                        "gift": step["gift"]})
    steps.append({
        "step": "act",
        "detail": (f"prepared {_plural(len(created), 'draft')}: "
                   + (", ".join(c["person"] for c in created) or "none needed")
                   + "; approved nothing, logged nothing to GitHub"),
        "evidence": {"drafts_created": created},
    })
    entry = ledger_append("agent.run", {
        "target": "Agent loop",
        "result": (f"Prepared {_plural(len(created), 'draft')}; "
                   "nothing logged to GitHub"),
        "drafts_created": [c["approval_id"] for c in created],
        "owed_before": before["awaiting_thanks"],
    })
    valid = ledger_verify()
    steps.append({
        "step": "verify",
        "detail": (f"ledger hash chain {'valid' if valid else 'BROKEN'}; "
                   f"{_plural(stats()['pending_approvals'], 'draft')} now waiting "
                   "for owner approval"),
        "evidence": {"ledger_valid": valid, "head_hash": entry["hash"]},
    })
    if client_id is not None:
        _rate_record("run", client_id)
    return {"intent": "run", "steps": steps, "created_drafts": created,
            "plan": agent_plan(), "digest": digest(),
            "proof": {"ledger_valid": valid, "head_hash": entry["hash"],
                      "logged_to_github": 0, "approved_by_agent": 0}}


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def digest() -> str:
    """Plain-text season digest the owner can read or paste anywhere."""
    s = stats()
    lines = [
        f"GiftDesk digest: {s['gifts']} gifts from {s['givers']} people, "
        f"{s['thanked']} thanked ({s['impact']['thank_you_rate']}%), "
        f"{s['awaiting_thanks']} still owed, "
        f"{_plural(s['pending_approvals'], 'draft')} waiting for approval.",
        f"{_plural(s['impact']['issues_logged'], 'thank-you')} logged to GitHub, "
        f"{_plural(s['impact']['receipts_kept'], 'receipt')} saved, "
        "0 logged without approval.",
    ]
    for step in agent_plan(limit=3):
        verb = "Review the draft for" if step["kind"] == "sign" else "Write a draft for"
        lines.append(f"Next: {verb} {step['person']} ({step['gift']}, "
                     f"waiting {_plural(step['days_waiting'], 'day')}).")
    if s["repeat_givers"]:
        names = ", ".join(m["person"] for m in giver_memory() if m["repeat"])
        lines.append(f"Repeat givers remembered: {names}.")
    return "\n".join(lines)


# ------------------------------------------------- semantic recall (local)
# Free and private by construction: TF-IDF over the register plus a
# small synonym map and fuzzy token matching, all in this process.
# No embedding API, no key, no network. "something to read" finds the
# book; "warm winter clothing" finds the scarf; a typo still lands.
_SYNONYM_GROUPS = [
    ("book", "novel", "reading", "read", "literature", "story"),
    ("candle", "scent", "fragrance", "wax", "scented"),
    ("plant", "garden", "green", "flower", "herb", "succulent"),
    ("scarf", "clothing", "clothes", "warm", "winter", "wear", "knit"),
    ("tea", "drink", "beverage", "cup", "brew", "coffee"),
    ("vinyl", "music", "record", "album", "song", "audio"),
    ("notebook", "journal", "writing", "notes", "diary", "paper"),
    ("headphones", "audio", "music", "sound", "earbuds"),
    ("birthday", "bday"),
    ("holiday", "christmas", "festive", "season"),
    ("housewarming", "home", "house", "apartment"),
    ("receipt", "exchange", "return", "refund"),
    ("thanked", "thank", "thanks", "gratitude", "approved"),
    ("owed", "waiting", "pending", "unthanked"),
]
_SYNONYMS: dict[str, set[str]] = {}
for _group in _SYNONYM_GROUPS:
    for _word in _group:
        _SYNONYMS.setdefault(_word, set()).update(_group)
_STOPWORDS = {"the", "a", "an", "me", "my", "i", "who", "what", "did",
              "gave", "give", "for", "from", "that", "something", "thing",
              "with", "and", "of", "to", "in", "on", "is", "was"}


def _stem(token: str) -> str:
    for suffix in ("ing", "edly", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def _tokens(text: str) -> list[str]:
    import re
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", str(text).lower())
            if t not in _STOPWORDS and len(t) > 1]


def semantic_recall(query: str, limit: int = 5) -> list[dict]:
    """Rank register entries against a natural query, locally.

    Each result carries its score and why it matched (exact, synonym
    or fuzzy per query term) so the owner can see the reasoning.
    Read-only: recall never changes state and never logs anything.
    """
    import difflib
    import math
    query = _clean(query, "query")
    q_tokens = _tokens(query)
    if not q_tokens:
        raise ValueError("Recall needs a word to search for, e.g. recall reading")
    limit = max(1, min(20, int(limit or 5)))
    docs = []
    for g in load_gifts():
        status = "thanked approved" if g["thanked"] else "owed waiting pending"
        if not g["thanked"]:
            try:
                filed = _dt.datetime.fromisoformat(g["at"])
                if filed.tzinfo is None:
                    filed = filed.replace(tzinfo=_dt.timezone.utc)
                days = (_dt.datetime.now(_dt.timezone.utc) - filed).days
            except (KeyError, ValueError):
                days = 0
            status += " overdue" if days >= 7 else " due" if days >= 3 else " fresh"
        # Only register facts + status: draft/memory text caused false
        # positives (every draft says "thank you" and "gift").
        text = " ".join([g["person"], g["gift"], g.get("occasion", ""),
                         g.get("receipt", ""), status])
        docs.append((g, _tokens(text)))
    if not docs:
        return []
    doc_freq: dict[str, int] = {}
    for _, toks in docs:
        for tok in set(toks):
            doc_freq[tok] = doc_freq.get(tok, 0) + 1
    total = len(docs)

    def idf(tok: str) -> float:
        return math.log(1 + total / (1 + doc_freq.get(tok, 0))) + 0.1

    results = []
    for gift, toks in docs:
        tok_set = set(toks)
        gift_toks = set(_tokens(gift["gift"])) | set(_tokens(gift["person"]))
        score, matched = 0.0, []
        for q in q_tokens:
            if q in tok_set:  # exact; gift/giver fields weigh more
                score += (2.8 if q in gift_toks else 2.0) * idf(q)
                matched.append({"query": q, "matched": q, "how": "exact"})
                continue
            synonyms = _SYNONYMS.get(q, set()) | _SYNONYMS.get(
                next((w for w in _SYNONYMS if _stem(w) == q), ""), set())
            hit = next((s for s in sorted(synonyms)
                        if _stem(s) in tok_set and _stem(s) != q), None)
            if hit:  # synonym: "reading" -> book
                score += (2.0 if _stem(hit) in gift_toks else 1.4) * idf(_stem(hit))
                matched.append({"query": q, "matched": hit, "how": "synonym"})
                continue
            close = difflib.get_close_matches(q, tok_set, n=1, cutoff=0.82)
            if close:  # fuzzy: typo tolerance
                score += 1.0 * idf(close[0])
                matched.append({"query": q, "matched": close[0], "how": "fuzzy"})
        if gift["person"].lower() in query.lower():
            score += 2.0  # naming the giver is a strong signal
        if score > 0:
            results.append({**gift, "memory_summary": gift_memory_summary(gift),
                            "score": round(score, 3), "matched": matched,
                            "why": "; ".join(
                                f"{m['query']} → {m['matched']} ({m['how']})"
                                for m in matched) or "giver named in query"})
    results.sort(key=lambda r: (-r["score"], r["person"].lower()))
    return results[:limit]


def morning_digest(now: _dt.datetime | None = None,
                   tz_offset_minutes: int | None = None) -> dict:
    """Proactive morning digest, computed on the Sprite from the
    register. The page surfaces it on its own in the morning (and can
    raise a browser notification, with permission); typing
    "morning digest" asks for it any time. Sends nothing anywhere.

    tz_offset_minutes is the viewer's offset east of UTC (the page
    sends -Date.getTimezoneOffset()); greeting and date use local
    wall time, debt ages stay in UTC like the rest of the desk.
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    offset = max(-720, min(840, int(tz_offset_minutes or 0)))
    local = now + _dt.timedelta(minutes=offset)
    hour = local.hour
    greeting = ("Good morning" if 5 <= hour < 12 else
                "Good afternoon" if 12 <= hour < 18 else
                "Good evening" if 18 <= hour < 23 else "Good night")
    s, nudges, plan = stats(), proactive_nudges(now), agent_plan()
    # A gift with a waiting draft is counted once, in the draft line;
    # excluding it below prevents the same debt appearing twice.
    overdue = [n for n in nudges if n["urgency"] == "overdue"
               and n["action"] != "sign"]
    lines = []
    if s["pending_approvals"]:
        lines.append(f"{_plural(s['pending_approvals'], 'draft')} waiting for your "
                     "approval. Approving is the only step that logs anything.")
    if overdue:
        lines.append("Overdue: " + ", ".join(
            f"{n['person']} ({n['gift']}, {n['days_waiting']} days)"
            for n in overdue[:3]) + ".")
    fresh = [n for n in nudges if n["urgency"] != "overdue"
             and n["action"] != "sign"]
    if fresh:
        lines.append("Also owed (no draft yet): " + ", ".join(
            f"{n['person']} ({n['gift']})" for n in fresh[:3]) + ".")
    if not nudges and not s["pending_approvals"]:
        lines.append("Nobody is owed a thank-you. The register is clean.")
    lines.append(f"Season so far: {s['thanked']}/{s['gifts']} thanked "
                 f"({s['impact']['thank_you_rate']}%), "
                 f"{_plural(s['impact']['receipts_kept'], 'receipt')} saved, "
                 "0 logged without approval.")
    top = plan[0] if plan else None
    first_action = (
        f"{'Review the draft for' if top['kind'] == 'sign' else 'Write a draft for'} "
        f"{top['person']} ({top['gift']})." if top else
        "Nothing needs you right now.")
    headline = (f"{greeting}. {_plural(s['awaiting_thanks'], 'thank-you')} still owed, "
                f"{_plural(s['pending_approvals'], 'draft')} waiting.")
    text = "\n".join([f"GiftDesk morning digest — "
                      f"{local.strftime('%A %d %B %Y')}", headline,
                      *lines, f"First action: {first_action}"])
    return {"greeting": greeting, "is_morning": 5 <= hour < 12,
            "local_date": local.date().isoformat(),
            "headline": headline, "lines": lines,
            "first_action": first_action, "top_action": top,
            "overdue": overdue, "nudges": nudges, "plan": plan,
            "counts": {"gifts": s["gifts"], "thanked": s["thanked"],
                       "awaiting": s["awaiting_thanks"],
                       "pending_drafts": s["pending_approvals"]},
            "text": text}


# -------------------------------------------------------------- approvals
def load_approvals() -> list[dict]:
    return _load(APPROVALS_FILE, [])


def request_approval(gift_id: str, sender: str = "Lunox", tone: str = "warm") -> dict:
    """Queue a thank-you for human approval. Sends nothing."""
    gifts = load_gifts()
    record = next((g for g in gifts if g["id"] == gift_id), None)
    if record is None:
        raise ValueError("Gift not found")
    if record["thanked"]:
        raise ValueError(f"{record['person']} has already been thanked")
    approvals = load_approvals()
    if any(a["gift_id"] == gift_id and a["status"] == "pending" for a in approvals):
        raise ValueError("A thank-you for this gift is already waiting for approval")
    item = {
        "id": uuid.uuid4().hex[:12],
        "gift_id": gift_id,
        "person": record["person"],
        "draft": draft_thank_you(record, sender, tone),
        "tone": tone,
        "status": "pending",
        "created_at": _now(),
        "decided_at": None,
        "delivery": None,
        "destination": DESTINATION,
    }
    approvals.append(item)
    _save(APPROVALS_FILE, approvals)
    ledger_append("approval.requested", {"id": item["id"], "person": record["person"],
        "target": f"{record['person']} — {record['gift']}",
        "result": "Queued for approval; nothing logged to GitHub"})
    return item


def edit_approval_draft(approval_id: str, draft: str) -> dict:
    """Edit a pending draft before approval. Sends nothing."""
    text = str(draft or "").strip()
    if not text:
        raise ValueError("draft is required")
    if len(text) > MAX_DRAFT:
        raise ValueError(f"draft must be {MAX_DRAFT} characters or fewer")
    approvals = load_approvals()
    item = next((a for a in approvals if a["id"] == approval_id), None)
    if item is None:
        raise ValueError("Approval not found")
    if item["status"] != "pending":
        raise ValueError(f"Approval already {item['status']}; draft is locked")
    item["draft"] = text
    item["edited_at"] = _now()
    _save(APPROVALS_FILE, approvals)
    ledger_append("approval.edited", {"id": item["id"], "person": item["person"],
        "target": item["person"], "result": "Draft updated; nothing logged to GitHub"})
    return item


def set_approval_tone(approval_id: str, tone: str, sender: str = "Lunox") -> dict:
    """Regenerate a pending draft in another tone. Sends nothing."""
    if tone not in TONES:
        raise ValueError(f"tone must be one of: {', '.join(TONES)}")
    approvals = load_approvals()
    item = next((a for a in approvals if a["id"] == approval_id), None)
    if item is None:
        raise ValueError("Approval not found")
    if item["status"] != "pending":
        raise ValueError(f"Approval already {item['status']}; draft is locked")
    record = next((g for g in load_gifts() if g["id"] == item["gift_id"]), None)
    if record is None:
        raise ValueError("Gift not found")
    item["draft"] = draft_thank_you(record, sender, tone)
    item["tone"] = tone
    item["edited_at"] = _now()
    _save(APPROVALS_FILE, approvals)
    ledger_append("approval.tone", {"id": item["id"], "person": item["person"],
        "target": item["person"], "result": f"Draft tone set to {tone}; nothing logged to GitHub"})
    return item


class _DemoGuardConnector:
    """Demo guard: full approval flow, zero outward effect.

    Used when an owner token is configured and the request does not
    carry it. The approval is recorded and labelled demo-guard in the
    ledger; no GitHub issue is created for an anonymous visitor.
    """

    live = False

    def send_thank_you(self, person: str, message: str) -> dict:
        return {"ok": True, "mode": "demo-guard", "connector": "demo-guard",
                "destination": DESTINATION, "title": f"Thank-you log: {person}",
                "note": "Demo guard: approval recorded on the Sprite; "
                        "nothing was logged to GitHub. Real logging needs "
                        "the owner token."}


def decide_approval(approval_id: str, approve: bool, connector=None,
                    client_id: str = "local", _rate_exempt: bool = False,
                    owner_authorized: bool = True) -> dict:
    """Approve (send via connector) or reject (send nothing). Fail-closed:
    any connector error — or a tripped rate limit / daily issue cap —
    leaves the item pending and the gift un-thanked. Rejecting is never
    rate-limited: it logs nothing. The decide lock makes the daily-cap
    check and the connector call atomic against concurrent approvals.
    With the demo guard on and no owner token, approval is recorded
    locally and logs nothing outward."""
    with _DECIDE_LOCK:
        return _decide_approval(approval_id, approve, connector,
                                client_id, _rate_exempt, owner_authorized)


def _decide_approval(approval_id, approve, connector, client_id,
                     _rate_exempt, owner_authorized=True):

    approvals = load_approvals()
    item = next((a for a in approvals if a["id"] == approval_id), None)
    if item is None:
        raise ValueError("Approval not found")
    if item["status"] != "pending":
        raise ValueError(f"Approval already {item['status']}")
    if not approve:
        item.update(status="rejected", decided_at=_now())
        _save(APPROVALS_FILE, approvals)
        ledger_append("approval.rejected", {"id": item["id"], "person": item["person"],
            "target": item["person"], "result": "Rejected; nothing logged to GitHub"})
        return item
    connector = connector or ConnectorClient()
    cfg = guardrail_config()
    if cfg["demo_guard"] and not owner_authorized:
        connector = _DemoGuardConnector()
    if not _rate_exempt:
        _rate_check("approve", client_id,
                    cfg["approve_limit"], cfg["window_seconds"])
        # Daily cap guards real connector issues only; dry-run sends
        # nothing, so it is never blocked by the cap.
        if getattr(connector, "live", True):
            _daily_cap_check()
    try:
        delivery = connector.send_thank_you(item["person"], item["draft"])
    except Exception as exc:
        ledger_append("approval.failed",
                      {"id": item["id"], "person": item["person"],
                       "target": item["person"],
                       "result": "Connector failed; still pending",
                       "error": str(exc)[:200]})
        raise
    # Capability link so the note can reach the giver: the owner copies
    # it or sends it through their own WhatsApp/email. The token lives
    # only on this record and in this response; never in the ledger,
    # never in the state API listing.
    item.update(status="approved", decided_at=_now(), delivery=delivery,
                share_token=secrets.token_hex(16))
    item["share_path"] = f"/thanks/{item['share_token']}"
    _save(APPROVALS_FILE, approvals)
    if not _rate_exempt:
        _rate_record("approve", client_id)
    gifts = load_gifts()
    for g in gifts:
        if g["id"] == item["gift_id"]:
            g["thanked"] = True
    _save(GIFTS_FILE, gifts)
    result = (f"Logged as GitHub issue #{delivery['issue_number']}"
              if delivery.get("issue_number")
              else "Approved under demo guard; nothing was logged to GitHub"
              if delivery.get("mode") == "demo-guard"
              else "Approved in dry-run; nothing was logged to GitHub")
    ledger_append(
        "approval.approved",
        {"id": item["id"], "person": item["person"], "delivery": delivery,
         "target": item["person"], "result": result,
         "issue_url": delivery.get("issue_url")},
    )
    return item


def public_approvals() -> list[dict]:
    """Approvals safe to list publicly: share tokens stripped.

    The capability token (and its path) is returned exactly once, in
    the decide response to the approver. State listings strip it at
    the top level and inside any nested dict, so a future field
    cannot leak it by accident.
    """
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items()
                    if k not in ("share_token", "share_path")}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value
    return [strip(a) for a in load_approvals()]


def get_share(token: str) -> dict | None:
    """Resolve a thank-you share link. Constant-time token compare;
    only approved notes are shareable. Returns the note plus ledger
    proof (chain head), never internal ids beyond the gift itself."""
    token = str(token or "").strip()
    if len(token) < 16 or len(token) > 128:
        return None
    for a in load_approvals():
        stored = a.get("share_token") or ""
        if stored and secrets.compare_digest(stored, token) \
                and a["status"] == "approved":
            gift = next((g for g in load_gifts()
                         if g["id"] == a["gift_id"]), {})
            return {"person": a["person"], "draft": a["draft"],
                    "gift": gift.get("gift", ""),
                    "occasion": gift.get("occasion", ""),
                    "decided_at": a.get("decided_at"),
                    "delivery_mode": (a.get("delivery") or {}).get("mode"),
                    "issue_url": (a.get("delivery") or {}).get("issue_url"),
                    "ledger_head": ledger_head(),
                    "ledger_valid": ledger_verify()}
    return None


# -------------------------------------------------------------- connector
class ConnectorClient:
    """Client for the Sprites connector gateway.

    Environment:
      SPRITES_CONNECTOR_GATEWAY_URL  gateway base URL injected on the Sprite
      SPRITES_CONNECTOR_NAME         connector to call (default: github)
      SPRITES_CONNECTOR_TIMEOUT      seconds (default: 10)

    No service API key is read or stored here: the gateway holds it and
    injects it outside the Sprite, which is the point of Sprites connectors.
    """

    def __init__(self, gateway_url: str | None = None, name: str | None = None):
        self.gateway_url = (gateway_url or os.environ.get("SPRITES_CONNECTOR_GATEWAY_URL", "")).rstrip("/")
        self.name = name or os.environ.get("SPRITES_CONNECTOR_NAME", "github")
        self.timeout = float(os.environ.get("SPRITES_CONNECTOR_TIMEOUT", "10"))

    @property
    def live(self) -> bool:
        return bool(self.gateway_url)

    def status(self) -> dict:
        return {
            "connector": self.name,
            "mode": "live-gateway" if self.live else "dry-run",
            "gateway_configured": self.live,
            "key_on_sprite": False,
        }

    def send_thank_you(self, person: str, message: str) -> dict:
        """Log the approved thank-you as a GitHub issue via the gateway.

        POST {gateway}/repos/lunoxzunox-svg/gift-desk/issues {title, body}.
        The gateway injects the GitHub credential outside the Sprite.
        """
        title = f"Thank-you log: {person}"
        if not self.live:
            return {
                "ok": True, "mode": "dry-run", "connector": self.name,
                "destination": DESTINATION, "title": title,
                "note": "No gateway configured; nothing was logged to GitHub. "
                        "Set SPRITES_CONNECTOR_GATEWAY_URL on the Sprite to go live.",
            }
        body = json.dumps({"title": title, "body": message}).encode()
        req = urllib.request.Request(
            f"{self.gateway_url}/repos/{ISSUE_REPO}/issues",
            data=body,
            headers={"Content-Type": "application/json",
                     "Accept": "application/vnd.github+json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                result = json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"GitHub connector returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Connector gateway call failed: {exc}") from exc
        return {"ok": True, "mode": "live-gateway", "connector": self.name,
                "destination": DESTINATION, "title": title,
                "issue_url": result.get("html_url"), "issue_number": result.get("number")}

    def store_receipt(self, person: str, receipt_ref: str) -> dict:
        return {"ok": True, "mode": self.status()["mode"], "connector": self.name,
                "note": "Receipt reference kept on the gift record; no file uploaded."}


# ------------------------------------------------------------------- seed
# A richer demo register: repeat givers (memory), receipts, mixed ages so
# nudges have something honest to rank, one draft already awaiting a
# signature. Seeding is idempotent and never sends: thanked entries are
# decided through a dry-run connector, labelled as such in the ledger.
_DEMO_REGISTER = [
    # person, gift, receipt, occasion, days_ago, state
    ("Maya", "candle", "R-1041", "Holiday", 21, "thanked"),
    ("Maya", "book", "R-1042", "Holiday", 9, "thanked"),
    ("Kenji", "tea set", "", "Holiday", 14, "thanked"),
    ("Leo", "vinyl record", "R-1057", "Birthday", 11, "thanked"),
    ("Rina", "candle", "R-1063", "Holiday", 8, "owes"),
    ("Sari", "notebook", "R-1070", "Holiday", 4, "owes"),
    ("Aisha", "plant", "", "Housewarming", 2, "owes"),
    ("Tom", "scarf", "", "Holiday", 1, "pending"),
]


class _SeedConnector:
    """Dry-run only: seeding must never log a real issue."""

    def send_thank_you(self, person: str, message: str) -> dict:
        return {"ok": True, "mode": "dry-run", "connector": "seed",
                "destination": DESTINATION, "title": f"Thank-you log: {person}",
                "note": "Demo seed; nothing was logged to GitHub."}


def seed_demo(client_id: str | None = None) -> dict:
    """Load the sample register. Idempotent, sends nothing. When called
    over HTTP the caller passes client_id and seeding is rate-limited
    like any other public write; direct local calls stay exempt."""
    cfg = guardrail_config()
    if client_id is not None:
        _rate_check("seed", client_id, cfg["seed_limit"],
                    cfg["window_seconds"])
        _rate_record("seed", client_id)
    created, skipped = [], []
    for person, gift, receipt, occasion, days_ago, state in _DEMO_REGISTER:
        try:
            record = add_gift(person, gift, receipt, occasion, _rate_exempt=True)
        except ValueError:
            skipped.append(f"{person} — {gift}")
            # Idempotent seed must still leave the demo draft waiting,
            # even when the gift already existed from an earlier run.
            record = next((g for g in load_gifts()
                           if g["person"].lower() == person.lower()
                           and g["gift"].lower() == gift.lower()), None)
            if state == "pending" and record and not record["thanked"]:
                try:
                    request_approval(record["id"])
                except ValueError:
                    pass  # a draft is already waiting
            continue
        # Backdate so nudge ages and giver memory read like a real season.
        gifts = load_gifts()
        for g in gifts:
            if g["id"] == record["id"]:
                g["at"] = (_dt.datetime.now(_dt.timezone.utc)
                           - _dt.timedelta(days=days_ago)).isoformat()
                record = g
        _save(GIFTS_FILE, gifts)
        if state in ("thanked", "pending"):
            item = request_approval(record["id"])
            if state == "thanked":
                decide_approval(item["id"], approve=True,
                                connector=_SeedConnector(), _rate_exempt=True)
        created.append(f"{person} — {gift}")
    # Guarantee a waiting draft for judges: if the seeded pending gift
    # was already approved/rejected by a visitor, queue a draft for the
    # oldest still-unthanked gift instead of leaving the queue empty.
    if not any(a["status"] == "pending" for a in load_approvals()):
        owed = sorted((g for g in load_gifts() if not g["thanked"]),
                      key=lambda g: (g.get("at", ""), g["id"]))
        if owed:
            try:
                request_approval(owed[0]["id"])
            except ValueError:
                pass
    if created:
        ledger_append("demo.seeded", {
            "target": "Sample register",
            "result": f"Loaded {_plural(len(created), 'sample gift')}; nothing logged to GitHub"})
    return {"created": created, "skipped": skipped,
            "gifts": len(load_gifts()), "nudges": proactive_nudges(),
            "pending_drafts": sum(1 for a in load_approvals() if a["status"] == "pending")}


# ------------------------------------------------------------------ stats
def stats() -> dict:
    gifts, approvals = load_gifts(), load_approvals()
    return {
        "gifts": len(gifts),
        "thanked": sum(1 for g in gifts if g["thanked"]),
        "awaiting_thanks": sum(1 for g in gifts if not g["thanked"]),
        "pending_approvals": sum(1 for a in approvals if a["status"] == "pending"),
        "nudges": len(proactive_nudges()),
        "givers": len(giver_memory()),
        "repeat_givers": sum(1 for m in giver_memory() if m["repeat"]),
        "ledger_entries": len(ledger_read(limit=10**9)),
        "ledger_valid": ledger_verify(),
        "agent_runs": sum(1 for e in ledger_read(limit=10**9)
                          if e.get("event") == "agent.run"),
        "connector": ConnectorClient().status(),
        "guardrails": {
            **guardrail_config(),
            "issues_today": issues_today(),
            "issues_remaining_today": (
                max(0, guardrail_config()["daily_issue_cap"] - issues_today())
                if guardrail_config()["daily_issue_cap"] > 0 else None),
        },
        "impact": {
            "thank_you_rate": round(100 * sum(1 for g in gifts if g["thanked"]) / len(gifts)) if gifts else 0,
            "receipts_kept": sum(1 for g in gifts if g.get("receipt")),
            "decisions_made": sum(1 for a in approvals if a["status"] in ("approved", "rejected")),
            "issues_logged": sum(1 for a in approvals
                                 if (a.get("delivery") or {}).get("issue_url")),
            "sends_without_approval": 0,
            "logged_without_approval": 0,
        },
    }


if __name__ == "__main__":
    demo = add_gift("Maya", "book", "github://receipts/maya.pdf")
    item = request_approval(demo["id"])
    print(json.dumps({"gift": demo, "approval": item, "stats": stats()}, indent=2))
    print("Nothing logged to GitHub: approval is pending and the connector key stays off the Sprite.")
