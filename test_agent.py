"""GiftDesk tests: approval gate, ledger chain, connector dry-run/failure."""
import importlib
import json
import os
import pathlib
import tempfile
import unittest


class GiftDeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        for var in ("GIFTDESK_OWNER_TOKEN", "GIFTDESK_ADD_LIMIT",
                    "GIFTDESK_APPROVE_LIMIT", "GIFTDESK_SEED_LIMIT",
                    "GIFTDESK_DEMO_GUARD", "GIFTDESK_RUN_LIMIT",
                    "GIFTDESK_DAILY_ISSUE_CAP", "GIFTDESK_RATE_WINDOW_SECONDS"):
            os.environ.pop(var, None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_dedupe_and_validation(self):
        a = self.agent
        rec = a.add_gift("Maya", "book", "box://receipts/maya.pdf")
        self.assertEqual(rec["person"], "Maya")
        with self.assertRaises(ValueError):
            a.add_gift("maya", "Book")          # duplicate, case-insensitive
        with self.assertRaises(ValueError):
            a.add_gift("", "book")              # required field
        with self.assertRaises(ValueError):
            a.add_gift("x" * 201, "book")       # bounded input

    def test_nothing_sends_without_approval(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])
        self.assertEqual(item["status"], "pending")
        self.assertIn("Sam", item["draft"])
        self.assertFalse(a.load_gifts()[0]["thanked"])   # not sent, not thanked
        with self.assertRaises(ValueError):
            a.request_approval(rec["id"])                 # no double queue

    def test_reject_sends_nothing(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])
        decided = a.decide_approval(item["id"], approve=False)
        self.assertEqual(decided["status"], "rejected")
        self.assertIsNone(decided["delivery"])
        self.assertFalse(a.load_gifts()[0]["thanked"])

    def test_approve_dry_run_is_honest(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])
        decided = a.decide_approval(item["id"], approve=True)
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(decided["delivery"]["mode"], "dry-run")
        self.assertIn("nothing was logged to GitHub", decided["delivery"]["note"])
        self.assertTrue(a.load_gifts()[0]["thanked"])
        with self.assertRaises(ValueError):
            a.decide_approval(item["id"], approve=True)   # no double decide

    def test_connector_failure_is_fail_closed(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])

        class Boom:
            def send_thank_you(self, person, message):
                raise RuntimeError("gateway down")

        with self.assertRaises(RuntimeError):
            a.decide_approval(item["id"], approve=True, connector=Boom())
        self.assertEqual(a.load_approvals()[0]["status"], "pending")
        self.assertFalse(a.load_gifts()[0]["thanked"])

    def test_ledger_chain_and_tamper_detection(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])
        a.decide_approval(item["id"], approve=False)
        self.assertTrue(a.ledger_verify())
        self.assertEqual(a.stats()["ledger_entries"], 3)
        lines = pathlib.Path(self.tmp.name, "ledger.jsonl").read_text().splitlines()
        row = json.loads(lines[0])
        row["payload"]["person"] = "Mallory"
        lines[0] = json.dumps(row)
        pathlib.Path(self.tmp.name, "ledger.jsonl").write_text("\n".join(lines) + "\n")
        self.assertFalse(a.ledger_verify())

    def test_connector_status_never_claims_key(self):
        status = self.agent.ConnectorClient().status()
        self.assertFalse(status["key_on_sprite"])
        self.assertEqual(status["mode"], "dry-run")
        live = self.agent.ConnectorClient(gateway_url="https://gw.example", name="box")
        self.assertEqual(live.status()["mode"], "live-gateway")
        self.assertEqual(live.status()["connector"], "box")


if __name__ == "__main__":
    unittest.main()


class GiftDeskConnectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_command(self):
        a = self.agent
        self.assertEqual(a.parse_command("Maya gave me a book"), ("Maya", "book"))
        self.assertEqual(a.parse_command("Sam gave me headphones."), ("Sam", "headphones"))
        with self.assertRaises(ValueError):
            a.parse_command("hello there")
        rec = a.add_gift_from_command("Maya gave me a book")
        self.assertEqual((rec["person"], rec["gift"]), ("Maya", "book"))

    def test_failure_writes_ledger_and_stays_pending(self):
        a = self.agent
        rec = a.add_gift("Sam", "scarf")
        item = a.request_approval(rec["id"])
        self.assertIn("lunoxzunox-svg/gift-desk", item["destination"])

        class Boom:
            def send_thank_you(self, person, message):
                raise RuntimeError("gateway down")

        with self.assertRaises(RuntimeError):
            a.decide_approval(item["id"], approve=True, connector=Boom())
        events = [e["event"] for e in a.ledger_read()]
        self.assertIn("approval.failed", events)
        self.assertTrue(a.ledger_read()[-1]["at_readable"])
        self.assertEqual(a.load_approvals()[0]["status"], "pending")

    def test_connector_posts_github_issue(self):
        a = self.agent
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"html_url": "https://github.com/x/y/issues/1",
                                   "number": 1}).encode()

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return Resp()

        original = a.urllib.request.urlopen
        a.urllib.request.urlopen = fake_urlopen
        try:
            client = a.ConnectorClient(gateway_url="http://sprite.internal/v1/gateway/github/abc")
            out = client.send_thank_you("Maya", "Thank you for the book.")
        finally:
            a.urllib.request.urlopen = original
        self.assertTrue(captured["url"].endswith(
            "/repos/lunoxzunox-svg/gift-desk/issues"))
        self.assertEqual(captured["body"]["title"], "Thank-you log: Maya")
        self.assertIn("book", captured["body"]["body"])
        self.assertEqual(out["issue_number"], 1)


class GiftDeskPolishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        self.tmp.cleanup()

    def test_edit_draft_before_approve(self):
        a = self.agent
        rec = a.add_gift("Maya", "book", "receipt-1")
        item = a.request_approval(rec["id"])
        edited = a.edit_approval_draft(item["id"], "Maya, the book was perfect. Thank you.")
        self.assertIn("perfect", edited["draft"])
        decided = a.decide_approval(item["id"], approve=True)
        self.assertIn("perfect", decided["draft"])
        with self.assertRaises(ValueError):
            a.edit_approval_draft(item["id"], "too late")
        events = a.ledger_read()
        self.assertIn("approval.edited", [e["event"] for e in events])
        self.assertTrue(all(e["target"] and e["result"] for e in events))

    def test_issue_url_in_ledger_and_impact(self):
        a = self.agent
        rec = a.add_gift("Rina", "candle", "receipt-2")
        item = a.request_approval(rec["id"])

        class Fake:
            def send_thank_you(self, person, message):
                return {"ok": True, "mode": "live-gateway", "connector": "github",
                        "issue_url": "https://github.com/lunoxzunox-svg/gift-desk/issues/9",
                        "issue_number": 9}

        a.decide_approval(item["id"], approve=True, connector=Fake())
        last = a.ledger_read()[-1]
        self.assertEqual(last["issue_url"],
                         "https://github.com/lunoxzunox-svg/gift-desk/issues/9")
        self.assertEqual(last["target"], "Rina")
        self.assertIn("issue #9", last["result"])
        impact = a.stats()["impact"]
        self.assertEqual(impact["thank_you_rate"], 100)
        self.assertEqual(impact["issues_logged"], 1)
        self.assertEqual(impact["receipts_kept"], 1)
        self.assertEqual(impact["sends_without_approval"], 0)


class GiftDeskGapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tone_variants_distinct_and_validated(self):
        a = self.agent
        rec = a.add_gift("Maya", "book")
        drafts = {t: a.draft_thank_you(rec, tone=t) for t in a.TONES}
        self.assertEqual(len(set(drafts.values())), 4)
        self.assertTrue(all("Maya" in d and "book" in d for d in drafts.values()))
        self.assertLess(len(drafts["brief"]), len(drafts["formal"]))
        with self.assertRaises(ValueError):
            a.draft_thank_you(rec, tone="shouty")

    def test_set_approval_tone_regenerates_and_ledgers(self):
        a = self.agent
        rec = a.add_gift("Rina", "candle")
        item = a.request_approval(rec["id"], tone="brief")
        self.assertEqual(item["tone"], "brief")
        changed = a.set_approval_tone(item["id"], "playful")
        self.assertEqual(changed["tone"], "playful")
        self.assertIn("highlight", changed["draft"])
        self.assertIn("approval.tone", [e["event"] for e in a.ledger_read()])
        a.decide_approval(item["id"], approve=False)
        with self.assertRaises(ValueError):
            a.set_approval_tone(item["id"], "warm")

    def test_giver_memory_repeat_giver(self):
        a = self.agent
        a.add_gift("Maya", "candle", "R-1")
        rec = a.add_gift("Maya", "book", "R-2")
        a.add_gift("Tom", "scarf")
        mem = a.giver_memory("maya")
        self.assertEqual(mem["count"], 2)
        self.assertTrue(mem["repeat"])
        self.assertIn("2nd gift from Maya", mem["summary"])
        self.assertIn("candle", mem["summary"])
        self.assertIsNone(a.giver_memory("Nobody"))
        # Draft remembers the earlier gift by name.
        self.assertIn("candle", a.draft_thank_you(rec))
        self.assertEqual(a.stats()["repeat_givers"], 1)

    def test_proactive_nudges_oldest_first(self):
        a = self.agent
        import datetime as dt
        old = a.add_gift("Rina", "candle")
        fresh = a.add_gift("Aisha", "plant")
        thanked = a.add_gift("Kenji", "tea set")
        item = a.request_approval(thanked["id"])
        a.decide_approval(item["id"], approve=True)
        pending = a.add_gift("Tom", "scarf")
        a.request_approval(pending["id"])
        # Backdate Rina by 9 days.
        gifts = a.load_gifts()
        for g in gifts:
            if g["id"] == old["id"]:
                g["at"] = (dt.datetime.now(dt.timezone.utc)
                           - dt.timedelta(days=9)).isoformat()
        a._save(a.GIFTS_FILE, gifts)
        nudges = a.proactive_nudges()
        self.assertEqual([n["person"] for n in nudges], ["Rina", "Aisha", "Tom"])
        self.assertEqual(nudges[0]["urgency"], "overdue")
        self.assertEqual(nudges[0]["action"], "draft")
        self.assertEqual(nudges[-1]["action"], "sign")
        self.assertNotIn("Kenji", [n["person"] for n in nudges])

    def test_seed_demo_richer_and_idempotent(self):
        a = self.agent
        first = a.seed_demo()
        self.assertEqual(len(first["created"]), 8)
        self.assertEqual(first["gifts"], 8)
        stats = a.stats()
        self.assertEqual(stats["thanked"], 4)
        self.assertEqual(stats["awaiting_thanks"], 4)
        self.assertEqual(stats["pending_approvals"], 1)
        self.assertGreaterEqual(stats["impact"]["receipts_kept"], 4)
        self.assertEqual(a.giver_memory("Maya")["count"], 2)
        self.assertTrue(a.proactive_nudges())
        self.assertTrue(a.ledger_verify())
        # Nothing was really sent: every delivery is labelled dry-run.
        for ap in a.load_approvals():
            if ap["delivery"]:
                self.assertEqual(ap["delivery"]["mode"], "dry-run")
        second = a.seed_demo()
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["skipped"]), 8)
        self.assertEqual(len(a.load_gifts()), 8)


    def test_memory_first_gift_has_no_memory_line(self):
        a = self.agent
        first = a.add_gift("Maya", "candle")
        second = a.add_gift("Maya", "book")
        self.assertEqual(a.gift_memory_summary(first), "")
        self.assertIn("2nd gift from Maya", a.gift_memory_summary(second))
        self.assertIn("candle", a.gift_memory_summary(second))
        self.assertNotIn("not forgotten", a.draft_thank_you(first))
        annotated = a.annotate_gifts(a.load_gifts())
        self.assertEqual(annotated[0]["memory_summary"], "")

    def test_memory_chronology_by_date_not_insertion(self):
        a = self.agent
        book = a.add_gift("Maya", "book")      # inserted first...
        candle = a.add_gift("Maya", "candle")  # ...but dated earlier
        gifts = a.load_gifts()
        for g in gifts:
            g["at"] = ("2026-12-21T00:00:00+00:00" if g["id"] == book["id"]
                       else "2026-12-09T00:00:00+00:00")
        a._save(a.GIFTS_FILE, gifts)
        by_id = {g["id"]: g for g in a.load_gifts()}
        self.assertEqual(a.gift_memory_summary(by_id[candle["id"]]), "")
        self.assertIn("before: candle",
                      a.gift_memory_summary(by_id[book["id"]]))
        self.assertIn("candle", a.draft_thank_you(by_id[book["id"]]))
        mem = a.giver_memory("Maya")
        self.assertEqual(mem["gifts"], ["candle", "book"])
        self.assertIn("before: candle", mem["summary"])

    def test_seed_ensures_draft_waiting_when_gift_exists(self):
        a = self.agent
        a.add_gift("Tom", "scarf")
        result = a.seed_demo()
        self.assertGreaterEqual(result["pending_drafts"], 1)
        pending = [x for x in a.load_approvals() if x["status"] == "pending"]
        self.assertTrue(any(x["person"] == "Tom" for x in pending))
        again = a.seed_demo()
        self.assertEqual(again["pending_drafts"], result["pending_drafts"])

    def test_seed_restores_waiting_draft_after_visitor_approves(self):
        a = self.agent
        a.seed_demo()
        tom = next(x for x in a.load_approvals() if x["status"] == "pending")
        a.decide_approval(tom["id"], approve=True)  # demo-guard approval
        self.assertEqual(
            sum(1 for x in a.load_approvals() if x["status"] == "pending"), 0)
        result = a.seed_demo()
        self.assertGreaterEqual(result["pending_drafts"], 1)
        again = a.seed_demo()
        self.assertEqual(again["pending_drafts"], result["pending_drafts"])

class GiftDeskGuardrailTest(unittest.TestCase):
    """Public-demo abuse bounds: rate limit add/approve, daily issue cap."""

    GUARD_ENV = ("GIFTDESK_ADD_LIMIT", "GIFTDESK_APPROVE_LIMIT",
                 "GIFTDESK_RATE_WINDOW_SECONDS", "GIFTDESK_DAILY_ISSUE_CAP")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        for name in self.GUARD_ENV:
            os.environ.pop(name, None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        for name in self.GUARD_ENV:
            os.environ.pop(name, None)
        self.tmp.cleanup()

    def test_add_rate_limit_per_client(self):
        a = self.agent
        os.environ["GIFTDESK_ADD_LIMIT"] = "3"
        for i in range(3):
            a.add_gift(f"Person{i}", f"gift{i}", client_id="1.2.3.4")
        with self.assertRaises(a.RateLimitError) as ctx:
            a.add_gift("Person4", "gift4", client_id="1.2.3.4")
        self.assertGreater(ctx.exception.retry_after, 0)
        self.assertEqual(len(a.load_gifts()), 3)          # nothing filed
        a.add_gift("Person4", "gift4", client_id="5.6.7.8")  # other client fine
        # Duplicates/invalid input never consume quota.
        with self.assertRaises(ValueError):
            a.add_gift("person0", "gift0", client_id="9.9.9.9")
        for i in range(3):
            a.add_gift(f"Other{i}", f"thing{i}", client_id="9.9.9.9")

    def test_add_rate_limit_window_expires(self):
        a = self.agent
        os.environ["GIFTDESK_ADD_LIMIT"] = "1"
        os.environ["GIFTDESK_RATE_WINDOW_SECONDS"] = "60"
        a.add_gift("Maya", "book", client_id="1.1.1.1")
        with self.assertRaises(a.RateLimitError):
            a.add_gift("Rina", "candle", client_id="1.1.1.1")
        # Age the recorded event past the window; the desk accepts again.
        key = ("add", "1.1.1.1")
        a._RATE_EVENTS[key] = [t - 61 for t in a._RATE_EVENTS[key]]
        a.add_gift("Rina", "candle", client_id="1.1.1.1")

    def test_approve_rate_limit_fail_closed_reject_free(self):
        a = self.agent
        os.environ["GIFTDESK_APPROVE_LIMIT"] = "1"
        items = []
        for person, gift in (("Maya", "book"), ("Rina", "candle"), ("Tom", "scarf")):
            rec = a.add_gift(person, gift)
            items.append(a.request_approval(rec["id"]))
        a.decide_approval(items[0]["id"], approve=True, client_id="2.2.2.2")
        with self.assertRaises(a.RateLimitError):
            a.decide_approval(items[1]["id"], approve=True, client_id="2.2.2.2")
        states = {x["id"]: x["status"] for x in a.load_approvals()}
        self.assertEqual(states[items[1]["id"]], "pending")   # fail-closed
        self.assertFalse([g for g in a.load_gifts()
                          if g["person"] == "Rina"][0]["thanked"])
        # Rejecting sends nothing, so it is never rate-limited.
        a.decide_approval(items[2]["id"], approve=False, client_id="2.2.2.2")
        # A different client can still approve.
        a.decide_approval(items[1]["id"], approve=True, client_id="3.3.3.3")

    def test_daily_issue_cap_blocks_real_issues_only(self):
        a = self.agent
        os.environ["GIFTDESK_DAILY_ISSUE_CAP"] = "1"
        calls = []

        class Fake:
            live = True

            def send_thank_you(self, person, message):
                calls.append(person)
                return {"ok": True, "mode": "live-gateway", "connector": "github",
                        "issue_url": f"https://github.com/lunoxzunox-svg/gift-desk/issues/{len(calls)}",
                        "issue_number": len(calls)}

        items = []
        for person, gift in (("Maya", "book"), ("Rina", "candle")):
            rec = a.add_gift(person, gift)
            items.append(a.request_approval(rec["id"]))
        a.decide_approval(items[0]["id"], approve=True, connector=Fake())
        with self.assertRaises(a.RateLimitError):
            a.decide_approval(items[1]["id"], approve=True, connector=Fake())
        self.assertEqual(calls, ["Maya"])                     # connector untouched
        self.assertEqual([x["status"] for x in a.load_approvals()],
                         ["approved", "pending"])
        guard = a.stats()["guardrails"]
        self.assertEqual(guard["issues_today"], 1)
        self.assertEqual(guard["issues_remaining_today"], 0)
        # Dry-run sends nothing, so the cap never blocks it.
        a.decide_approval(items[1]["id"], approve=True)       # dry-run default
        self.assertEqual(a.stats()["guardrails"]["issues_today"], 1)

    def test_seed_exempt_from_guardrails(self):
        a = self.agent
        os.environ["GIFTDESK_ADD_LIMIT"] = "1"
        os.environ["GIFTDESK_APPROVE_LIMIT"] = "1"
        os.environ["GIFTDESK_DAILY_ISSUE_CAP"] = "1"
        result = a.seed_demo()
        self.assertEqual(len(result["created"]), 8)
        # Seed consumed no visitor quota.
        a.add_gift("Zoe", "plant", client_id="4.4.4.4")

    def test_parse_command_receipt_and_occasion(self):
        a = self.agent
        parsed = a.parse_command_full("Maya gave me a book, receipt R-1041, for my birthday")
        self.assertEqual(parsed, {"person": "Maya", "gift": "book",
                                  "receipt": "R-1041", "occasion": "Birthday"})
        rec = a.add_gift_from_command("Leo gave me a plant for my housewarming, receipt R-9")
        self.assertEqual((rec["occasion"], rec["receipt"]), ("Housewarming", "R-9"))

    def test_handle_command_thank_and_status_intents(self):
        a = self.agent
        a.add_gift("Maya", "book")
        a.add_gift("Maya", "candle")
        out = a.handle_command("thank Maya")
        self.assertEqual(out["intent"], "draft")
        self.assertEqual(out["gift"]["gift"], "book")  # oldest owed first
        self.assertFalse(out["already_waiting"])
        again = a.handle_command("thank Maya")
        self.assertTrue(again["already_waiting"])
        self.assertEqual(len(a.load_approvals()), 1)  # no duplicate draft
        status = a.handle_command("who do I still need to thank?")
        self.assertEqual(status["intent"], "status")
        self.assertEqual(len(status["nudges"]), 2)
        self.assertIn("still owed", status["digest"])
        with self.assertRaises(ValueError):
            a.handle_command("thank Nobody")

    def test_agent_plan_signs_before_drafting(self):
        a = self.agent
        a.seed_demo()
        plan = a.agent_plan()
        self.assertTrue(plan)
        self.assertEqual(plan[0]["kind"], "sign")  # Tom's waiting draft first
        self.assertEqual(plan[0]["person"], "Tom")
        self.assertIn("Next:", a.digest())

    def test_demo_guard_records_without_logging(self):
        a = self.agent
        os.environ["GIFTDESK_OWNER_TOKEN"] = "owner-secret"
        os.environ["SPRITES_CONNECTOR_GATEWAY_URL"] = "http://gateway.invalid"
        a = importlib.reload(a)
        self.agent = a
        self.assertTrue(a.guardrail_config()["demo_guard"])
        rec = a.add_gift("Maya", "book")
        item = a.request_approval(rec["id"])
        # Anonymous approval: recorded, labelled, no gateway call attempted.
        decided = a.decide_approval(item["id"], approve=True,
                                    owner_authorized=False)
        self.assertEqual(decided["delivery"]["mode"], "demo-guard")
        self.assertNotIn("issue_url", decided["delivery"])
        self.assertIn("demo guard", a.ledger_read()[-1]["result"])
        self.assertTrue(a.load_gifts()[0]["thanked"])

    def test_seed_rate_limited_over_http_identity(self):
        a = self.agent
        os.environ["GIFTDESK_SEED_LIMIT"] = "1"
        a.seed_demo(client_id="7.7.7.7")
        with self.assertRaises(a.RateLimitError):
            a.seed_demo(client_id="7.7.7.7")
        a.seed_demo()  # local call without identity stays exempt

    def test_http_429_with_retry_after(self):
        import threading
        import urllib.error
        import urllib.request
        os.environ["GIFTDESK_ADD_LIMIT"] = "2"
        import server
        server = importlib.reload(server)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(person, gift):
            req = urllib.request.Request(
                base + "/api/gifts",
                data=json.dumps({"person": person, "gift": gift}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.headers, json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return exc.code, exc.headers, json.loads(exc.read())

        try:
            self.assertEqual(post("Maya", "book")[0], 201)
            self.assertEqual(post("Rina", "candle")[0], 201)
            code, headers, body = post("Tom", "scarf")
            self.assertEqual(code, 429)
            self.assertGreater(int(headers["Retry-After"]), 0)
            self.assertIn("nothing was filed", body["error"])
            self.assertEqual(len(self.agent.load_gifts()), 2)
        finally:
            httpd.shutdown()
            httpd.server_close()


class AgentLoopShareGuardTest(unittest.TestCase):
    setUp = GiftDeskTest.setUp
    tearDown = GiftDeskTest.tearDown
    def test_demo_guard_on_by_default(self):
        a = self.agent
        self.assertTrue(a.guardrail_config()["demo_guard"])
        os.environ["GIFTDESK_DEMO_GUARD"] = "0"
        self.assertFalse(a.guardrail_config()["demo_guard"])
        os.environ["GIFTDESK_OWNER_TOKEN"] = "owner-secret"
        self.assertTrue(a.guardrail_config()["demo_guard"])  # token wins

    def test_agent_run_plan_act_verify_no_outward(self):
        a = self.agent
        a.seed_demo()
        out = a.agent_run(limit=2)
        self.assertEqual(out["intent"], "run")
        self.assertEqual([s["step"] for s in out["steps"]],
                         ["observe", "plan", "act", "verify"])
        # Seed owes Rina/Sari/Aisha with no draft; Tom already waiting.
        self.assertEqual([c["person"] for c in out["created_drafts"]],
                         ["Rina", "Sari"])
        self.assertEqual(out["proof"]["logged_to_github"], 0)
        self.assertEqual(out["proof"]["approved_by_agent"], 0)
        self.assertTrue(out["proof"]["ledger_valid"])
        self.assertEqual(a.stats()["agent_runs"], 1)
        # Second run prepares only the remaining debt, no duplicates.
        again = a.agent_run(limit=5)
        self.assertEqual([c["person"] for c in again["created_drafts"]],
                         ["Aisha"])
        third = a.handle_command("run")
        self.assertEqual(third["created_drafts"], [])
        self.assertTrue(a.ledger_verify())

    def test_share_link_issued_and_token_kept_private(self):
        a = self.agent
        rec = a.add_gift("Maya", "book")
        item = a.request_approval(rec["id"])
        decided = a.decide_approval(item["id"], approve=True,
                                    owner_authorized=False)
        self.assertEqual(decided["delivery"]["mode"], "demo-guard")
        token = decided["share_token"]
        self.assertEqual(decided["share_path"], f"/thanks/{token}")
        share = a.get_share(token)
        self.assertEqual(share["person"], "Maya")
        self.assertEqual(share["gift"], "book")
        self.assertTrue(share["ledger_valid"])
        self.assertIsNone(a.get_share("0" * 32))
        self.assertIsNone(a.get_share("short"))
        # Token never leaks into the ledger or the public listing.
        ledger_text = (pathlib.Path(self.tmp.name) / "ledger.jsonl").read_text()
        self.assertNotIn(token, ledger_text)
        self.assertNotIn("share_token", json.dumps(a.public_approvals()))
        self.assertNotIn(token, json.dumps(a.public_approvals()))

    def test_http_run_share_and_guard_default(self):
        import threading
        import urllib.error
        import urllib.request
        import server
        server = importlib.reload(server)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(path, body=None):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"},
                method="POST" if body is not None else "GET")
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode()

        try:
            self.assertEqual(call("/api/seed", {})[0], 200)
            code, body = call("/api/run", {"limit": 2})
            run = json.loads(body)
            self.assertEqual(code, 200)
            self.assertEqual(len(run["created_drafts"]), 2)
            code, body = call("/api/state")
            state = json.loads(body)
            self.assertTrue(state["stats"]["guardrails"]["demo_guard"])
            self.assertNotIn("share_token", body)
            pending = next(x for x in state["approvals"]
                           if x["status"] == "pending")
            code, body = call("/api/decide", {
                "approval_id": pending["id"], "approve": True})
            decided = json.loads(body)
            self.assertEqual(decided["delivery"]["mode"], "demo-guard")
            # The token goes to the approver once; state must strip it
            # (and its path) even after approval created it.
            code, body = call("/api/state")
            self.assertEqual(code, 200)
            self.assertNotIn("share_token", body)
            self.assertNotIn("share_path", body)
            self.assertNotIn(decided["share_token"], body)
            code, page = call(decided["share_path"])
            self.assertEqual(code, 200)
            self.assertIn("THANKED", page)
            self.assertIn(pending["person"], page)
            self.assertEqual(call("/thanks/" + "0" * 32)[0], 404)
            code, health = call("/healthz")
            self.assertTrue(json.loads(health)["demo_guard"])
        finally:
            httpd.shutdown()
            httpd.server_close()


class RecallVoiceMorningTest(unittest.TestCase):
    setUp = GiftDeskTest.setUp
    tearDown = GiftDeskTest.tearDown

    def test_semantic_recall_synonym_fuzzy_and_why(self):
        a = self.agent
        a.seed_demo()
        reading = a.semantic_recall("something to read")
        self.assertEqual((reading[0]["person"], reading[0]["gift"]),
                         ("Maya", "book"))
        self.assertIn("synonym", reading[0]["why"])
        warm = a.semantic_recall("warm winter clothing")
        self.assertEqual(warm[0]["gift"], "scarf")
        typo = a.semantic_recall("bok")
        self.assertEqual(typo[0]["gift"], "book")
        self.assertIn("fuzzy", typo[0]["why"])
        overdue = a.semantic_recall("overdue")
        self.assertEqual([r["person"] for r in overdue], ["Rina"])
        self.assertEqual(a.semantic_recall("spaceship"), [])
        with self.assertRaises(ValueError):
            a.semantic_recall("the a an")
        # Recall is read-only.
        before = len(a.ledger_read(limit=10**9))
        a.semantic_recall("music")
        self.assertEqual(len(a.ledger_read(limit=10**9)), before)

    def test_recall_and_morning_command_intents(self):
        a = self.agent
        a.seed_demo()
        out = a.handle_command("recall something to read")
        self.assertEqual(out["intent"], "recall")
        self.assertEqual(out["results"][0]["gift"], "book")
        out = a.handle_command("who gave me music")
        self.assertEqual(out["results"][0]["person"], "Leo")
        out = a.handle_command("morning digest")
        self.assertEqual(out["intent"], "morning")
        self.assertIn("still owed", out["morning_digest"]["headline"])

    def test_morning_digest_greeting_counts_and_first_action(self):
        a = self.agent
        import datetime as dt
        a.seed_demo()
        morning_utc = dt.datetime(2026, 12, 31, 1, 0,
                                  tzinfo=dt.timezone.utc)  # 08:00 at +07
        d = a.morning_digest(now=morning_utc, tz_offset_minutes=420)
        self.assertEqual(d["greeting"], "Good morning")
        self.assertTrue(d["is_morning"])
        self.assertEqual(d["local_date"], "2026-12-31")
        self.assertEqual(d["counts"]["awaiting"], 4)
        self.assertEqual(d["counts"]["pending_drafts"], 1)
        self.assertIn("Tom", d["first_action"])  # waiting draft first
        self.assertIn("Overdue: Rina", d["text"])
        night = a.morning_digest(
            now=dt.datetime(2026, 12, 31, 18, 0, tzinfo=dt.timezone.utc),
            tz_offset_minutes=420)
        self.assertFalse(night["is_morning"])

    def test_http_recall_morning_and_voice_page(self):
        import threading
        import urllib.request
        import server
        server = importlib.reload(server)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(path, body=None):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"},
                method="POST" if body is not None else "GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()

        try:
            self.assertEqual(call("/api/seed", {})[0], 200)
            code, body = call("/api/recall", {"query": "something to read"})
            recall = json.loads(body)
            self.assertEqual(code, 200)
            self.assertEqual(recall["results"][0]["gift"], "book")
            self.assertEqual(recall["network_calls"], 0)
            code, body = call("/api/morning-digest",
                              {"tz_offset_minutes": 420})
            self.assertEqual(code, 200)
            self.assertIn("headline", json.loads(body))
            code, body = call("/api/state")
            self.assertIn("morning_digest", json.loads(body))
            code, page = call("/")
            self.assertEqual(code, 200)
            self.assertIn("SpeechRecognition", page)   # voice capture
            self.assertIn('id="mic"', page)
            self.assertIn('id="morning"', page)        # digest card
            self.assertIn("recall something to read", page)
        finally:
            httpd.shutdown()
            httpd.server_close()


class SonarFixTest(unittest.TestCase):
    """S8786 regex-DoS, S5131 XSS, S5332 cleartext-HTTP regressions."""

    def test_parse_bounded_and_linear(self):
        import time
        import agent as a
        parsed = a.parse_command_full(
            "Ana gave me the scarf, receipt number R/2, for my wedding")
        self.assertEqual((parsed["receipt"], parsed["occasion"]),
                         ("R/2", "Wedding"))
        hostile = "Maya gave me " + "a " * 400 + "receipt " + "!" * 200
        start = time.monotonic()
        with self.assertRaises(ValueError):
            a.parse_command_full(hostile)
        self.assertLess(time.monotonic() - start, 1.0)
        with self.assertRaises(ValueError):
            a.handle_command("thank " + "x" * 600)

    def test_page_has_no_innerhtml_or_inline_handlers(self):
        import server
        self.assertNotIn(".innerHTML", server.PAGE)
        self.assertNotIn('onclick="', server.PAGE)
        self.assertIn("textContent", server.PAGE)
        self.assertIn("safeUrl", server.PAGE)
        # S5332: no cleartext URL in the startup print; the only http
        # strings left are SVG namespace identifiers.
        src = pathlib.Path(server.__file__).read_text()
        for line in src.splitlines():
            if "http://" in line:
                self.assertIn("www.w3.org/2000/svg", line)

    def test_json_escape_and_security_headers(self):
        import threading
        import urllib.error
        import urllib.request
        import server
        # JSON escape: inert in HTML, parses back identically.
        payload = {"x": "<script>alert(1)</script> & </script>"}
        raw = server.json_bytes(payload).decode()
        self.assertNotIn("<script>", raw)
        self.assertNotIn("&", raw)
        self.assertIn("\\u003cscript\\u003e", raw)
        self.assertEqual(json.loads(raw), payload)
        # Share page escapes every user field.
        page = server.share_page({
            "person": "<img src=x onerror=alert(1)>",
            "draft": "<script>alert(1)</script>", "gift": "<b>book</b>",
            "occasion": '"><svg onload=alert(1)>',
            "decided_at": "2026-12-31", "ledger_valid": True,
            "ledger_head": "abc<def", "issue_url": "javascript:alert(1)"})
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img src=x", page)
        self.assertNotIn("javascript:", page)
        self.assertIn("&lt;script&gt;", page)
        # Live headers on HTML, JSON and SVG responses.
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            for path, csp_part in (("/", "default-src 'self'"),
                                   ("/healthz", "default-src 'none'"),
                                   ("/favicon.svg", "default-src 'none'"),
                                   ("/thanks/" + "0" * 32,
                                    "default-src 'self'")):
                try:
                    resp = urllib.request.urlopen(base + path, timeout=5)
                except urllib.error.HTTPError as exc:
                    resp = exc
                with resp:
                    headers = resp.headers
                    resp.read()
                self.assertEqual(
                    headers["X-Content-Type-Options"], "nosniff", path)
                self.assertIn(csp_part, headers["Content-Security-Policy"],
                              path)
                if csp_part == "default-src 'self'":
                    self.assertIn("frame-ancestors 'none'",
                                  headers["Content-Security-Policy"], path)
                self.assertEqual(headers["X-Frame-Options"], "DENY", path)
        finally:
            httpd.shutdown()
            httpd.server_close()


class CopyRecallLedgerFixTest(unittest.TestCase):
    def setUp(self):
        GiftDeskTest.setUp(self)

    def tearDown(self):
        GiftDeskTest.tearDown(self)

    def test_recall_no_draft_false_positives(self):
        a = self.agent
        a.seed_demo()
        # Draft text ("thank you", "gift") must not match the register.
        self.assertEqual(a.semantic_recall("gift"), [])
        self.assertEqual(a.semantic_recall("present"), [])
        thanked = {r["person"] for r in a.semantic_recall("thanked")}
        self.assertNotIn("Tom", thanked)  # Tom only has a pending draft
        self.assertEqual(a.semantic_recall("button"), [])

    def test_digest_plural_greeting_and_ledger_labels(self):
        import datetime as dt
        a = self.agent
        a.seed_demo()
        night = a.morning_digest(
            now=dt.datetime(2026, 12, 31, 23, 30,
                            tzinfo=dt.timezone.utc))
        self.assertEqual(night["greeting"], "Good night")
        self.assertIn("4 thank-yous still owed, 1 draft waiting",
                      night["headline"])
        self.assertNotIn("(s)", night["text"])
        self.assertNotIn("(s)", a.digest())
        labels = {e["event_label"] for e in a.ledger_read()}
        self.assertIn("Gift recorded", labels)
        self.assertIn("Sample data loaded", labels)
        seeded = [e for e in a.ledger_read()
                  if e["event"] == "demo.seeded"]
        self.assertTrue(all(e["target"] == "Sample register"
                            for e in seeded))


class GiftDeskFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GIFTDESK_DATA"] = self.tmp.name
        os.environ.pop("SPRITES_CONNECTOR_GATEWAY_URL", None)
        import agent
        self.agent = importlib.reload(agent)

    def tearDown(self):
        self.tmp.cleanup()

    def test_edit_and_delete_gift_locked_when_thanked(self):
        a = self.agent
        rec = a.add_gift("Maya", "bok", "R-1")
        item = a.request_approval(rec["id"])
        edited = a.edit_gift(rec["id"], "Maya", "book", "R-2")
        self.assertEqual(edited["gift"], "book")
        pending = a.load_approvals()[0]
        self.assertIn("book", pending["draft"])  # draft rewritten
        self.assertTrue(a.ledger_verify())
        out = a.delete_gift(rec["id"])
        self.assertEqual(out["pending_drafts_removed"], 1)
        self.assertEqual(a.load_gifts(), [])
        self.assertEqual(a.load_approvals(), [])
        rec2 = a.add_gift("Sam", "scarf")
        item2 = a.request_approval(rec2["id"])
        a.decide_approval(item2["id"], approve=True)
        with self.assertRaises(ValueError):
            a.edit_gift(rec2["id"], "Sam", "hat")
        with self.assertRaises(ValueError):
            a.delete_gift(rec2["id"])

    def test_morning_digest_no_double_count_pending(self):
        a = self.agent
        a.seed_demo()  # Tom has the waiting draft
        d = a.morning_digest()
        self.assertIn("1 draft waiting", d["text"])
        body = "\n".join(d["lines"])
        self.assertNotIn("Tom", body)  # counted once, in draft line only

    def test_http_og_png_404_and_gift_edit_delete(self):
        import threading
        import urllib.error
        import urllib.request
        import server
        importlib.reload(server)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/og.png") as r:
                self.assertEqual(r.headers.get_content_type(), "image/png")
                self.assertTrue(r.read().startswith(b"\x89PNG"))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                page = r.read().decode()
            self.assertIn("/og.png", page)
            self.assertIn("search-clear", page)
            self.assertIn("ledger-toggle", page)
            self.assertIn("Show all entries", page)
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/nope")
                self.fail("404 expected")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404)
                self.assertIn("not on the desk", e.read().decode())
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/nope")
                self.fail("404 expected")
            except urllib.error.HTTPError as e:
                self.assertIn("application/json", e.headers["Content-Type"])
            rec = self.agent.add_gift("Maya", "bok")
            for path, payload in (
                    ("/api/gifts/edit", {"gift_id": rec["id"], "person": "Maya",
                                         "gift": "book"}),
                    ("/api/gifts/delete", {"gift_id": rec["id"]})):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req) as r:
                    self.assertEqual(r.status, 200)
            self.assertEqual(self.agent.load_gifts(), [])
        finally:
            httpd.shutdown()
