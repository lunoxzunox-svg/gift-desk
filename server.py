"""GiftDesk web UI + JSON API. Standard library only, so it runs on a
bare Fly Sprite with `python3 server.py` and no installs.

Routes:
  GET  /                 dashboard (full English, no external assets)
  GET  /api/state        gifts, approvals, ledger, stats, connector status
  POST /api/gifts        {person, gift, receipt?, occasion?}
  POST /api/approvals    {gift_id}            queue a thank-you draft
  POST /api/decide       {approval_id, approve: bool}
  GET  /healthz          liveness for the Sprite / judges
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GiftDesk — your holiday personal agent</title>
<style>
:root{--bg:#0b1026;--card:#141b3d;--ink:#eef1ff;--mut:#a5b4fc;--lime:#bef264;--line:#2a3566}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:960px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:44px;margin:0}.tag{color:var(--mut);font-size:19px;margin:6px 0 4px}
.pill{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:2px 12px;color:var(--lime);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:24px 0}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px}
.stat b{font-size:30px;display:block}.stat span{color:var(--mut);font-size:13px}
section{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px;margin:16px 0}
h2{margin:0 0 12px;font-size:21px}input,button{font:inherit;border-radius:10px;padding:10px 14px}
input{background:#0b1026;color:var(--ink);border:1px solid var(--line);margin:0 8px 8px 0}
button{background:var(--lime);color:#16210a;border:0;font-weight:700;cursor:pointer}
button.ghost{background:transparent;color:var(--ink);border:1px solid var(--line)}
button:disabled{opacity:.45;cursor:not-allowed}.dest{color:var(--lime);font-size:14px}
.row{display:flex;justify-content:space-between;gap:12px;align-items:center;border-top:1px solid var(--line);padding:12px 0}
.mut{color:var(--mut)}code{color:var(--lime)}#toast{min-height:24px;color:var(--lime)}
</style></head><body><main>
<span class="pill" id="mode">connector: checking…</span>
<h1>GiftDesk</h1>
<p class="tag">Your holiday personal agent, living on a Fly Sprite.
It tracks gifts and receipts, drafts thank-yous, and sends nothing without your approval.
The connector key never enters the Sprite.</p>
<div class="grid" id="stats"></div>
<p id="toast" role="status"></p>
<section><h2>Tell GiftDesk</h2>
<form id="command"><input name="text" size="42" placeholder="Maya gave me a book" required maxlength="200">
<button>Track it</button></form>
<p class="mut">Plain words in, tracked gift out. Nothing is sent.</p></section>
<section><h2>Add a gift</h2>
<form id="add">
<input name="person" placeholder="From whom" required maxlength="200">
<input name="gift" placeholder="Gift" required maxlength="200">
<input name="receipt" placeholder="Receipt ref (optional)" maxlength="200">
<button>Add gift</button></form></section>
<section><h2>Gifts</h2><div id="gifts"></div></section>
<section><h2>Approval queue</h2><p class="mut">Drafts wait here. Approve sends through the
Sprites connector gateway; reject sends nothing.</p><div id="approvals"></div></section>
<section><h2>Ledger</h2><p class="mut">Hash-chained and append-only:
<span id="ledger-valid"></span></p><div id="ledger"></div></section>
</main><script>
const $=id=>document.getElementById(id), esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});const d=await r.json();if(!r.ok)throw new Error(d.error||r.status);return d}
async function load(){const s=await api('/api/state');
 $('mode').textContent='connector: '+s.stats.connector.connector+' · '+s.stats.connector.mode+' · key on Sprite: no';
 $('stats').innerHTML=[['Gifts tracked',s.stats.gifts],['Thanked',s.stats.thanked],['Awaiting thanks',s.stats.awaiting_thanks],['Pending approvals',s.stats.pending_approvals]]
  .map(([k,v])=>`<div class="stat"><b>${v}</b><span>${k}</span></div>`).join('');
 const pendingIds=new Set(s.approvals.filter(a=>a.status==='pending').map(a=>a.gift_id));
 $('gifts').innerHTML=s.gifts.length?s.gifts.map(g=>`<div class="row"><div><b>${esc(g.person)}</b> — ${esc(g.gift)}
  <div class="mut">${esc(g.occasion)}${g.receipt?' · receipt '+esc(g.receipt):''} · ${g.thanked?'thanked':'not thanked yet'}</div></div>
  ${g.thanked?'':pendingIds.has(g.id)?'<button disabled>Draft pending approval</button>':`<button onclick="queue('${g.id}')">Draft thank-you</button>`}</div>`).join(''):'<p class="mut">No gifts yet.</p>';
 const p=s.approvals.filter(a=>a.status==='pending');
 $('approvals').innerHTML=p.length?p.map(a=>`<div class="row"><div><b>${esc(a.person)}</b><div class="mut">${esc(a.draft)}</div>
  <div class="dest">On approve: creates a ${esc(a.destination||'GitHub issue in lunoxzunox-svg/gift-desk (thank-you log)')}.</div></div>
  <div><button onclick="decide('${a.id}',true)">Approve &amp; send</button>
  <button class="ghost" onclick="decide('${a.id}',false)">Reject</button></div></div>`).join(''):'<p class="mut">Queue is empty. Nothing is waiting, nothing was sent.</p>';
 $('ledger-valid').textContent=s.stats.ledger_valid?'chain valid':'CHAIN BROKEN';
 $('ledger').innerHTML=s.ledger.slice(-8).reverse().map(e=>`<div class="row"><span>${esc(e.event)} <span class="mut">${esc(e.at_readable||new Date(e.at).toLocaleString())}</span></span><code>${esc(e.hash.slice(0,12))}…</code></div>`).join('')||'<p class="mut">No entries yet.</p>';}
async function act(fn,msg){try{await fn();$('toast').textContent=msg;load()}catch(e){$('toast').textContent=e.message}}
window.queue=id=>act(()=>api('/api/approvals',{gift_id:id}),'Draft queued for your approval. Nothing sent.');
window.decide=(id,ok)=>act(()=>api('/api/decide',{approval_id:id,approve:ok}),ok?'Approved and handed to the connector.':'Rejected. Nothing was sent.');
$('command').onsubmit=e=>{e.preventDefault();const f=new FormData(e.target);
 act(()=>api('/api/command',Object.fromEntries(f)),'Gift tracked from your words.');e.target.reset()};
$('add').onsubmit=e=>{e.preventDefault();const f=new FormData(e.target);
 act(()=>api('/api/gifts',Object.fromEntries(f)),'Gift tracked.');e.target.reset()};
load();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - http.server API
        if self.path == "/healthz":
            return self._json(200, {"ok": True, "service": "giftdesk",
                                    "connector": agent.ConnectorClient().status()})
        if self.path == "/api/state":
            return self._json(200, {
                "gifts": agent.load_gifts(),
                "approvals": agent.load_approvals(),
                "ledger": agent.ledger_read(),
                "stats": agent.stats(),
            })
        if self.path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > 64_000:
                return self._json(413, {"error": "body too large"})
            data = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/gifts":
                return self._json(201, agent.add_gift(
                    data.get("person", ""), data.get("gift", ""),
                    data.get("receipt", ""), data.get("occasion", "Holiday")))
            if self.path == "/api/command":
                return self._json(201, agent.add_gift_from_command(str(data.get("text", ""))))
            if self.path == "/api/approvals":
                return self._json(201, agent.request_approval(str(data.get("gift_id", ""))))
            if self.path == "/api/decide":
                return self._json(200, agent.decide_approval(
                    str(data.get("approval_id", "")), bool(data.get("approve"))))
            return self._json(404, {"error": "not found"})
        except (ValueError, RuntimeError) as exc:
            return self._json(400, {"error": str(exc)})

    def log_message(self, *args):  # keep Sprite logs clean
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"GiftDesk listening on http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
