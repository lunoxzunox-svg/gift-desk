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
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import pathlib
import urllib.request
import urllib.error
import uuid

DATA_DIR = pathlib.Path(os.environ.get("GIFTDESK_DATA", "."))
GIFTS_FILE = DATA_DIR / "gifts.json"
LEDGER_FILE = DATA_DIR / "ledger.jsonl"
APPROVALS_FILE = DATA_DIR / "approvals.json"

MAX_FIELD = 200
ISSUE_REPO = "lunoxzunox-svg/gift-desk"
DESTINATION = f"GitHub issue in {ISSUE_REPO} (thank-you log)"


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
    return rows[-limit:]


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


def add_gift(person: str, gift: str, receipt: str = "", occasion: str = "Holiday") -> dict:
    person, gift = _clean(person, "person"), _clean(gift, "gift")
    receipt = str(receipt or "").strip()[:MAX_FIELD]
    occasion = _clean(occasion or "Holiday", "occasion")
    gifts = load_gifts()
    for g in gifts:  # dedupe: same person + gift is one record, not two
        if g["person"].lower() == person.lower() and g["gift"].lower() == gift.lower():
            raise ValueError(f"Duplicate: {person} / {gift} is already tracked")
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
    ledger_append("gift.added", {"id": record["id"], "person": person, "gift": gift})
    return record


def draft_thank_you(record: dict, sender: str = "Lunox") -> str:
    return (
        f"Hi {record['person']}, thank you so much for the {record['gift']}. "
        f"It was thoughtful and it genuinely meant a lot. "
        f"Hope your {record.get('occasion', 'holiday').lower()} season is as kind to you "
        f"as you were to me. — {sender}"
    )


def parse_command(text: str) -> tuple[str, str]:
    """Parse a plain command like 'Maya gave me a book' -> (person, gift)."""
    import re
    match = re.match(r"^\s*(.+?)\s+gave me\s+(?:a|an|the)?\s*(.+?)\s*\.?\s*$",
                     str(text or ""), re.IGNORECASE)
    if not match:
        raise ValueError("Try: Maya gave me a book")
    return _clean(match.group(1), "person"), _clean(match.group(2), "gift")


def add_gift_from_command(text: str) -> dict:
    person, gift = parse_command(text)
    return add_gift(person, gift)


# -------------------------------------------------------------- approvals
def load_approvals() -> list[dict]:
    return _load(APPROVALS_FILE, [])


def request_approval(gift_id: str, sender: str = "Lunox") -> dict:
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
        "draft": draft_thank_you(record, sender),
        "status": "pending",
        "created_at": _now(),
        "decided_at": None,
        "delivery": None,
        "destination": DESTINATION,
    }
    approvals.append(item)
    _save(APPROVALS_FILE, approvals)
    ledger_append("approval.requested", {"id": item["id"], "person": record["person"]})
    return item


def decide_approval(approval_id: str, approve: bool, connector=None) -> dict:
    """Approve (send via connector) or reject (send nothing). Fail-closed:
    any connector error leaves the item pending and the gift un-thanked."""
    approvals = load_approvals()
    item = next((a for a in approvals if a["id"] == approval_id), None)
    if item is None:
        raise ValueError("Approval not found")
    if item["status"] != "pending":
        raise ValueError(f"Approval already {item['status']}")
    if not approve:
        item.update(status="rejected", decided_at=_now())
        _save(APPROVALS_FILE, approvals)
        ledger_append("approval.rejected", {"id": item["id"], "person": item["person"]})
        return item
    connector = connector or ConnectorClient()
    try:
        delivery = connector.send_thank_you(item["person"], item["draft"])
    except Exception as exc:
        ledger_append("approval.failed",
                      {"id": item["id"], "person": item["person"], "error": str(exc)[:200]})
        raise
    item.update(status="approved", decided_at=_now(), delivery=delivery)
    _save(APPROVALS_FILE, approvals)
    gifts = load_gifts()
    for g in gifts:
        if g["id"] == item["gift_id"]:
            g["thanked"] = True
    _save(GIFTS_FILE, gifts)
    ledger_append(
        "approval.approved",
        {"id": item["id"], "person": item["person"], "delivery": delivery},
    )
    return item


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
                "note": "No gateway configured; nothing was sent. "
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


# ------------------------------------------------------------------ stats
def stats() -> dict:
    gifts, approvals = load_gifts(), load_approvals()
    return {
        "gifts": len(gifts),
        "thanked": sum(1 for g in gifts if g["thanked"]),
        "awaiting_thanks": sum(1 for g in gifts if not g["thanked"]),
        "pending_approvals": sum(1 for a in approvals if a["status"] == "pending"),
        "ledger_entries": len(ledger_read(limit=10**9)),
        "ledger_valid": ledger_verify(),
        "connector": ConnectorClient().status(),
    }


if __name__ == "__main__":
    demo = add_gift("Maya", "book", "github://receipts/maya.pdf")
    item = request_approval(demo["id"])
    print(json.dumps({"gift": demo, "approval": item, "stats": stats()}, indent=2))
    print("Nothing sent: approval is pending and the connector key stays off the Sprite.")
