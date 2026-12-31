"""GiftDesk web UI + JSON API. Standard library only, so it runs on a
bare Fly Sprite with `python3 server.py` and no installs.

Routes:
  GET  /                 dashboard (full English; see DESIGN.md)
  GET  /api/state        gifts, approvals, ledger, stats, connector status
  POST /api/gifts        {person, gift, receipt?, occasion?}
  POST /api/command      {text} six intents: record/thank/report/run/recall/digest
  POST /api/approvals    {gift_id, tone?}     queue a thank-you draft
  POST /api/approvals/edit {approval_id, draft}  edit a pending draft
  POST /api/approvals/tone {approval_id, tone}   regenerate draft in a tone
  POST /api/seed         {}                   load sample gifts
  POST /api/decide       {approval_id, approve: bool}
  POST /api/run          {limit?}             bounded agent loop (drafts only)
  POST /api/recall       {query, limit?}      local semantic recall (read-only)
  POST /api/morning-digest {tz_offset_minutes?} proactive morning digest
  GET  /thanks/<token>   shareable approved thank-you (capability link)
  GET  /favicon.svg, /og.svg  signed-gift mark and share card
  GET  /healthz          health check and connector mode

Demo guard is on by default: visitor approvals are recorded and log
nothing to GitHub. Real issues need X-GiftDesk-Owner matching
GIFTDESK_OWNER_TOKEN, or GIFTDESK_DEMO_GUARD=0 set explicitly.

Add/approve are per-client rate-limited and real connector issues are
capped per UTC day (see agent.guardrail_config); A blocked request gets
429 + Retry-After. Nothing is saved or logged.
"""
from __future__ import annotations

import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent

# S5131 (XSS) defence in depth: every response carries CSP + nosniff,
# JSON escapes <>& so a payload can never break out if a client ever
# embeds it in HTML, and user data reaches the DOM via textContent
# (see PAGE) or html.escape (see share_page), never innerHTML.
# Inline script/style are the app itself (single-file Sprite deploy),
# so 'unsafe-inline' is scoped to script/style; fonts are the only
# external origin. JSON/SVG get a deny-all policy instead.
CSP_HTML = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'; object-src 'none'")
CSP_STRICT = "default-src 'none'; sandbox"


def json_bytes(payload: dict) -> bytes:
    """JSON with <, > and & unicode-escaped (S5131): still valid JSON
    that parses back identically, but inert inside an HTML context."""
    return (json.dumps(payload)
            .replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .encode())


# Identity: "the signed gift" - a gift box signed with a check swoosh.
# Wordmark stays text-only in the header (owner pick); the signed mark
# lives on favicon, OG card and the share page, where a symbol is needed.
_MARK = ("<rect x='14' y='30' width='36' height='8' rx='2' fill='#fff'/>"
         "<rect x='17' y='40' width='30' height='14' rx='2' fill='#fff'/>"
         "<path d='M20 22 L29 29 L46 10' fill='none' stroke='#fff' "
         "stroke-width='7' stroke-linecap='round' stroke-linejoin='round'/>")
FAVICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"  # NOSONAR S5332: XML namespace identifier, never fetched
 "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
 "<stop offset='0' stop-color='#6d5cff'/><stop offset='.55' stop-color='#d84fd8'/>"
 "<stop offset='1' stop-color='#ff7a59'/></linearGradient></defs>"
 "<rect width='64' height='64' rx='16' fill='url(#g)'/>" + _MARK + "</svg>")
OG_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1200 630'>"  # NOSONAR S5332: XML namespace identifier, never fetched
 "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
 "<stop offset='0' stop-color='#6d5cff'/><stop offset='.55' stop-color='#d84fd8'/>"
 "<stop offset='1' stop-color='#ff7a59'/></linearGradient></defs>"
 "<rect width='1200' height='630' fill='#f5f6fb'/>"
 "<g transform='translate(80,70) scale(2.2)'><rect width='64' height='64' rx='16' fill='url(#g)'/>"
 + _MARK + "</g>"
 "<text x='80' y='330' font-family='Arial,Helvetica,sans-serif' font-size='96' font-weight='800' fill='#10122b'>Gift<tspan fill='#d84fd8'>Desk</tspan></text>"
 "<text x='80' y='420' font-family='Arial,Helvetica,sans-serif' font-size='42' fill='#555b7d'>The agent prepares. You approve. Nothing logs without you.</text>"
 "<g transform='rotate(-4 880 480)'><rect x='740' y='440' width='300' height='84' rx='14' fill='none' stroke='#0c7a4d' stroke-width='5'/>"
 "<text x='890' y='497' text-anchor='middle' font-family='Arial,Helvetica,sans-serif' font-size='40' font-weight='800' fill='#0c7a4d'>LOGGED ✓</text></g></svg>")

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GiftDesk: approve each thank-you before it is logged</title>
<meta name="description" content="GiftDesk runs on a Fly Sprite. It records gifts, writes thank-you drafts, and waits for your approval before logging anything to GitHub.">
<meta property="og:type" content="website">
<meta property="og:title" content="GiftDesk: approve each thank-you before it is logged">
<meta property="og:description" content="GiftDesk runs on a Fly Sprite. It records gifts, writes thank-you drafts, and logs to GitHub only after you approve.">
<meta property="og:url" content="https://gift-desk-catce.sprites.app/">
<meta property="og:image" content="https://gift-desk-catce.sprites.app/og.svg">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="GiftDesk: approve each thank-you before it is logged">
<meta name="twitter:description" content="A personal agent on a Fly Sprite. Nothing is logged to GitHub without your approval.">
<meta name="twitter:image" content="https://gift-desk-catce.sprites.app/og.svg">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="apple-touch-icon" href="/favicon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@800&family=Sora:wght@500;600;700;800&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500;600&display=swap" rel="stylesheet">
<style>
/* Light background, white cards, one indigo-to-coral gradient.
   Amber means a thank-you is still owed. Red means an error.
   Motion is 150-250ms for state changes, plus a slow background drift.
   Reduced-motion settings turn both off. */
:root{
 --bg:#f5f6fb;--card:rgba(255,255,255,.82);--solid:#fff;--line:#e4e6f2;--line2:#cfd3ea;
 --ink:#10122b;--muted:#555b7d;--faint:#8a90b3;
 --indigo:#6d5cff;--fuchsia:#d84fd8;--coral:#ff7a59;--amber:#b97a00;--amber-bg:#fff3d6;
 --green:#0c7a4d;--green-bg:#dcf5e8;--red:#d92d20;
 --grad:linear-gradient(100deg,var(--indigo),var(--fuchsia) 55%,var(--coral));
 --display:"Sora",-apple-system,"Segoe UI",sans-serif;
 --sans:"Inter",-apple-system,"Segoe UI",Helvetica,Arial,sans-serif;
 --mono:"JetBrains Mono",ui-monospace,Menlo,Consolas,monospace;
 --ease:cubic-bezier(.23,1,.32,1);--t-fast:150ms;--t:220ms;--t-bar:300ms;
 --shadow:0 18px 44px -18px rgba(60,50,160,.28),0 2px 8px rgba(60,50,160,.06);
 --shadow-lg:0 30px 70px -24px rgba(90,60,200,.38),0 4px 14px rgba(60,50,160,.08);
}
*{box-sizing:border-box;margin:0}
html{scroll-behavior:smooth}
body{background:var(--bg);color:var(--ink);font:400 15px/1.55 var(--sans);-webkit-font-smoothing:antialiased;overflow-x:hidden}
.aurora{position:fixed;inset:0;z-index:-1;overflow:hidden;pointer-events:none}
.aurora i{position:absolute;border-radius:50%;filter:blur(70px);opacity:.55;will-change:transform}
.aurora i:nth-child(1){width:56vw;height:56vw;left:-14vw;top:-24vw;background:radial-gradient(circle,#b9aeff,transparent 65%);animation:drift1 26s ease-in-out infinite alternate}
.aurora i:nth-child(2){width:44vw;height:44vw;right:-12vw;top:-8vw;background:radial-gradient(circle,#ffc2dd,transparent 65%);animation:drift2 32s ease-in-out infinite alternate}
.aurora i:nth-child(3){width:40vw;height:40vw;left:32vw;top:52vh;background:radial-gradient(circle,#ffd9b8,transparent 65%);opacity:.45;animation:drift1 38s ease-in-out infinite alternate-reverse}
@keyframes drift1{to{transform:translate(6vw,4vh) scale(1.12)}}
@keyframes drift2{to{transform:translate(-5vw,6vh) scale(.92)}}
::selection{background:var(--indigo);color:#fff}
a{color:var(--indigo);text-underline-offset:3px;font-weight:600}
button,input,textarea{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--indigo);outline-offset:2px;border-radius:8px}
.skip{position:absolute;left:-999px;top:0;background:var(--ink);color:#fff;padding:10px 16px;z-index:99;font-weight:700;border-radius:0 0 12px 0}
.skip:focus{left:0}
.label{font:600 11px var(--mono);letter-spacing:.13em;text-transform:uppercase;color:var(--muted)}
@keyframes enter{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(12,122,77,.45)}50%{box-shadow:0 0 0 6px rgba(12,122,77,0)}}
.gift,.approval,tr.row,.nudge.on,.bin{animation:enter var(--t) var(--ease) both;animation-delay:var(--d,0s)}

/* floating glass nav */
header{position:sticky;top:16px;z-index:50;padding:0 20px}
.bar-in{max-width:1180px;margin:0 auto;padding:11px 14px 11px 16px;display:flex;align-items:center;gap:16px;flex-wrap:wrap;
 background:rgba(255,255,255,.72);backdrop-filter:blur(18px) saturate(1.5);-webkit-backdrop-filter:blur(18px) saturate(1.5);
 border:1px solid rgba(255,255,255,.9);border-radius:20px;box-shadow:var(--shadow)}
.brand{display:flex;align-items:center;text-decoration:none;padding:2px 4px 2px 2px;border-radius:10px}
/* Logo: text only. "Gift" is dark ink. "Desk" uses the gradient.
   Plus Jakarta Sans ExtraBold, letter spacing -.055em. No icon. */
.word{font:800 28px/1 "Plus Jakarta Sans",var(--display);letter-spacing:-.055em;color:#0b0e24;white-space:nowrap}
.word .word-desk{background:linear-gradient(92deg,var(--indigo) 0%,var(--fuchsia) 58%,var(--coral) 115%);
 -webkit-background-clip:text;background-clip:text;color:transparent}
.brand:hover .word .word-desk{filter:saturate(1.25) brightness(1.06)}
.word-sm{font-size:17px;letter-spacing:-.05em}
nav{display:flex;gap:2px;margin-left:8px;background:rgba(16,18,43,.05);padding:4px;border-radius:999px}
nav a{color:var(--muted);text-decoration:none;font:600 12.5px var(--sans);padding:7px 15px;border-radius:999px;
 transition:color var(--t-fast),background var(--t-fast),box-shadow var(--t-fast)}
nav a:hover{color:var(--ink);background:#fff;box-shadow:0 2px 8px rgba(60,50,160,.14)}
.status{margin-left:auto;display:flex;align-items:center;gap:9px;font:600 11px var(--mono);letter-spacing:.04em;text-transform:uppercase;color:var(--muted);text-align:right}
.dot{width:9px;height:9px;border-radius:50%;background:#e8a13a;flex:none}
.dot.live{background:#12b76a;animation:pulse 2.4s var(--ease) infinite}

main{max-width:1180px;margin:0 auto;padding:64px 24px 72px}
section[id]{scroll-margin-top:118px}

/* hero */
.hero{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(340px,.85fr);gap:48px;align-items:center}
.kicker{display:inline-flex;align-items:center;gap:8px;font:600 11px var(--mono);letter-spacing:.13em;text-transform:uppercase;
 color:var(--indigo);background:rgba(255,255,255,.8);border:1px solid var(--line);border-radius:999px;padding:7px 15px;margin-bottom:24px;box-shadow:0 4px 14px rgba(60,50,160,.08)}
.kicker i{width:7px;height:7px;border-radius:50%;background:#12b76a;animation:pulse 2.4s var(--ease) infinite}
h1{font:800 clamp(44px,6.4vw,76px)/1.02 var(--display);letter-spacing:-.035em}
h1 .grad{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
h1 .dim{color:var(--faint)}
.lede{margin-top:24px;color:var(--muted);max-width:50ch;font-size:17px}
.lede strong{color:var(--ink);font-weight:600}
#today{display:block;margin-top:22px;color:var(--faint)}

/* bento console */
.console{background:var(--card);backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.95);
 border-radius:28px;padding:22px;box-shadow:var(--shadow-lg)}
.console-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
.console-head .label{color:var(--ink)}
.live-pill{font:600 10px var(--mono);letter-spacing:.14em;color:var(--green);background:var(--green-bg);padding:4px 11px;border-radius:999px}
#stats{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.bin{border-radius:20px;padding:18px;display:flex;flex-direction:column-reverse;gap:3px;color:#fff;min-height:112px;
 justify-content:space-between;transition:transform var(--t-fast) var(--ease),box-shadow var(--t-fast)}
.bin:nth-child(1){background:linear-gradient(135deg,#6d5cff,#8b5cf6)}
.bin:nth-child(2){background:linear-gradient(135deg,#d84fd8,#f0568f)}
.bin:nth-child(3){background:linear-gradient(135deg,#ff7a59,#ffa03d)}
.bin:nth-child(4){background:linear-gradient(135deg,#10122b,#2b2f5c)}
.bin:hover{transform:translateY(-3px);box-shadow:0 16px 30px -12px rgba(60,50,160,.5)}
.bin b{font:800 38px var(--display);letter-spacing:-.02em;font-variant-numeric:tabular-nums;line-height:1}
.bin span{font:600 10.5px var(--mono);letter-spacing:.11em;text-transform:uppercase;opacity:.85}
.impact{margin-top:18px}
.bar{height:10px;background:#e9ebf7;border-radius:999px;overflow:hidden;margin-bottom:11px}
.bar i{display:block;height:100%;background:var(--grad);border-radius:999px;transition:width var(--t-bar) var(--ease)}
.impact p{font-size:13.5px;color:var(--muted)}
.impact b{color:var(--ink)}

/* command */
.desk{margin-top:48px;background:var(--card);backdrop-filter:blur(16px);border:1px solid rgba(255,255,255,.95);
 border-radius:28px;padding:26px;box-shadow:var(--shadow-lg)}
.cmd-label{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
.cmd-label .label{color:var(--ink)}
kbd{font:600 11px var(--mono);border:1px solid var(--line2);border-bottom-width:2px;border-radius:6px;padding:1px 7px;color:var(--muted);background:#fff}
.command .field{display:flex;align-items:center;gap:12px;border:2px solid var(--line);border-radius:20px;
 padding:8px 8px 8px 22px;background:#fff;transition:border-color var(--t-fast),box-shadow var(--t-fast)}
.command .field:focus-within{border-color:var(--indigo);box-shadow:0 0 0 5px rgba(109,92,255,.16)}
.command input{flex:1;min-width:0;border:0;background:transparent;font:600 20px var(--display);padding:11px 0;color:var(--ink)}
.command input::placeholder{color:var(--faint)}
.command input:focus{outline:none}
.command.invalid .field{border-color:var(--red);box-shadow:0 0 0 5px rgba(217,45,32,.13)}
.parse{min-height:20px;margin-top:13px;font:500 13px var(--mono);color:var(--muted)}
.parse b{color:var(--indigo);font-weight:600}
.parse.error{color:var(--red);font-weight:600}
.btn{border:0;background:var(--grad);color:#fff;cursor:pointer;border-radius:999px;
 padding:12px 26px;font-weight:700;font-size:13.5px;white-space:nowrap;
 box-shadow:0 12px 26px -10px rgba(160,70,220,.7);
 transition:filter var(--t-fast),transform var(--t-fast) var(--ease),box-shadow var(--t-fast)}
.btn:hover{filter:brightness(1.08);box-shadow:0 16px 32px -10px rgba(160,70,220,.8)}
.btn:active{transform:scale(.97)}
.btn.ghost{background:#fff;color:var(--ink);border:1.5px solid var(--line2);box-shadow:none}
.btn.ghost:hover{border-color:var(--ink);filter:none;box-shadow:0 6px 16px rgba(60,50,160,.12)}
.btn.small{padding:9px 18px;font-size:12.5px}
.btn:disabled{opacity:.45;cursor:not-allowed;transform:none;filter:grayscale(.4)}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px;align-items:center}
.chip{border:1.5px solid var(--line2);background:#fff;border-radius:999px;padding:8px 16px;cursor:pointer;
 font:600 12px var(--mono);color:var(--muted);
 transition:color var(--t-fast),border-color var(--t-fast),background var(--t-fast),transform var(--t-fast) var(--ease)}
.chip:hover{color:#fff;background:var(--ink);border-color:var(--ink)}
.chip:active{transform:scale(.97)}
.chip:disabled{opacity:.45;cursor:wait}
.chips-note{font-size:12.5px;color:var(--faint)}
.mic{flex:none;width:46px;height:46px;border-radius:50%;border:1.5px solid var(--line2);
 background:#fff;cursor:pointer;display:grid;place-items:center;color:var(--indigo);
 transition:border-color var(--t-fast),background var(--t-fast),transform var(--t-fast) var(--ease)}
.mic:hover{border-color:var(--indigo)}
.mic:active{transform:scale(.95)}
.mic svg{width:20px;height:20px}
.mic.listening{background:var(--grad);color:#fff;border-color:transparent;animation:pulse 1.2s var(--ease) infinite}
.mic:disabled{opacity:.4;cursor:not-allowed}
.digest-card .lines{margin:10px 0 0;display:grid;gap:6px}
.digest-card .lines p{font-size:14.5px;color:var(--muted)}
.digest-card .lines b{color:var(--ink)}
.digest-card .row{display:flex;gap:8px;margin-top:14px;flex-wrap:wrap;align-items:center}
.recall-why{font-size:12.5px;color:var(--indigo);margin-top:3px;font-weight:500}
#toast{min-height:22px;margin-top:12px;font-weight:600;color:var(--green)}
#toast:empty{min-height:0;margin-top:0}

/* nudge */
.nudge{display:none;align-items:center;gap:16px;margin-top:18px;border-radius:22px;
 background:linear-gradient(100deg,#fff7e0,#ffedd5);border:1.5px solid #f5c65c;padding:17px 20px;box-shadow:var(--shadow)}
.nudge.on{display:flex}
.nudge .label{color:var(--amber);flex:none}
.nudge p{flex:1;font-size:14.5px}
.plan{display:none;margin-top:18px;border-radius:22px;background:rgba(255,255,255,.85);
 border:1px solid rgba(255,255,255,.95);padding:17px 20px;box-shadow:var(--shadow)}
.plan.on{display:block}
.plan .label{color:var(--indigo)}
.plan ol{margin:10px 0 0 18px;display:grid;gap:8px}
.plan li{font-size:14.5px;color:var(--muted)}
.plan li b{color:var(--ink)}
.plan li button{margin-left:10px}
.approval .stamp{position:absolute;inset:0;display:grid;place-items:center;border-radius:28px;
 background:rgba(255,255,255,.72);backdrop-filter:blur(2px);z-index:2;
 font:800 30px var(--display);letter-spacing:.04em;text-transform:uppercase;
 animation:stamp .45s var(--ease) both}
.approval .stamp.ok{color:var(--green)}
.approval .stamp.no{color:var(--muted)}
@keyframes stamp{from{opacity:0;transform:scale(1.35) rotate(-4deg)}to{opacity:1;transform:scale(1) rotate(-4deg)}}
.nudge .more{font:600 11px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--amber);flex:none}

/* work */
.work{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(370px,.85fr);gap:44px;margin-top:64px;align-items:start}
.col-r{position:sticky;top:118px}
.sec-head{display:flex;align-items:baseline;justify-content:space-between;gap:16px}
.sec-head h2{font:800 28px var(--display);letter-spacing:-.025em}
.count{font:600 11px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.sec-note{color:var(--muted);font-size:13.5px;margin:8px 0 18px;max-width:52ch}
.search{width:100%;border:2px solid transparent;background:rgba(255,255,255,.85);border-radius:16px;
 padding:13px 18px;font-size:14px;margin-bottom:12px;box-shadow:0 6px 18px rgba(60,50,160,.07);transition:border-color var(--t-fast)}
.search::placeholder{color:var(--faint)}
.search:focus{outline:none;border-color:var(--indigo)}
.gift{display:grid;grid-template-columns:50px minmax(0,1fr) auto;gap:16px;align-items:center;
 padding:17px;border:1px solid rgba(255,255,255,.95);border-radius:22px;background:var(--card);
 backdrop-filter:blur(12px);margin-bottom:12px;box-shadow:0 10px 26px -14px rgba(60,50,160,.25);
 transition:transform var(--t-fast) var(--ease),box-shadow var(--t-fast)}
.gift:hover{transform:translateY(-2px);box-shadow:var(--shadow)}
.avatar{width:50px;height:50px;display:grid;place-items:center;flex:none;border-radius:16px;
 font:800 19px var(--display);color:#fff;background:var(--grad)}
.gift:nth-child(4n+2) .avatar{background:linear-gradient(135deg,#0ea5e9,#6d5cff)}
.gift:nth-child(4n+3) .avatar{background:linear-gradient(135deg,#f0568f,#ff7a59)}
.gift:nth-child(4n+4) .avatar{background:linear-gradient(135deg,#12b76a,#0ea5e9)}
.gift .who b{font-size:16.5px;font-weight:600}
.gift .what{color:var(--muted)}
.meta{font:500 11px var(--mono);letter-spacing:.05em;text-transform:uppercase;color:var(--faint);margin-top:3px}
.tag{display:inline-block;font:600 10px var(--mono);letter-spacing:.1em;text-transform:uppercase;
 padding:3px 10px;margin-left:10px;vertical-align:2px;border-radius:999px}
.tag.done{color:var(--green);background:var(--green-bg)}
.tag.wait{color:var(--amber);background:var(--amber-bg)}
.memory{font-size:13px;color:var(--indigo);margin-top:3px;font-weight:500}
.empty{border:2px dashed var(--line2);border-radius:22px;padding:30px;background:rgba(255,255,255,.6)}
.empty b{display:block;font:700 17px var(--display);margin-bottom:4px}
.empty span{color:var(--muted);font-size:13.5px}
.addbox{margin-top:30px;border:1px solid rgba(255,255,255,.95);background:var(--card);backdrop-filter:blur(12px);
 border-radius:28px;padding:24px;box-shadow:var(--shadow)}
.addbox h3{font:700 17px var(--display)}
.addbox p{color:var(--muted);font-size:13px;margin:6px 0 16px}
.addbox form{display:grid;grid-template-columns:1fr 1fr auto;gap:10px}
.addbox input{border:2px solid var(--line);border-radius:14px;padding:11px 15px;min-width:0;width:100%;
 background:#fff;transition:border-color var(--t-fast)}
.addbox input::placeholder{color:var(--faint)}
.addbox input:focus{outline:none;border-color:var(--indigo)}
.addbox .wide{grid-column:1/3}

/* Approval card with a gradient border. */
.approval{position:relative;margin-bottom:16px;border-radius:28px;padding:24px;
 background:linear-gradient(#fff,#fff) padding-box,var(--grad) border-box;
 border:2.5px solid transparent;box-shadow:var(--shadow-lg)}
.approval .to{font:700 21px var(--display);letter-spacing:-.01em}
.approval .awaiting{float:right;font:600 10px var(--mono);letter-spacing:.12em;text-transform:uppercase;
 color:var(--amber);background:var(--amber-bg);padding:5px 11px;border-radius:999px}
.approval label{display:flex;justify-content:space-between;font:600 11px var(--mono);
 letter-spacing:.1em;text-transform:uppercase;color:var(--muted);margin:22px 0 8px}
.approval textarea{width:100%;min-height:114px;resize:vertical;border:2px solid var(--line);border-radius:16px;
 background:#fbfbff;padding:14px 16px;font-size:15px;line-height:1.65;transition:border-color var(--t-fast)}
.approval textarea:focus{outline:none;border-color:var(--indigo)}
.tones{display:flex;gap:6px;margin-top:13px;flex-wrap:wrap}
.tones button{border:1.5px solid var(--line2);background:#fff;border-radius:999px;padding:6px 15px;cursor:pointer;
 font:600 11px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
 transition:color var(--t-fast),background var(--t-fast),border-color var(--t-fast),transform var(--t-fast) var(--ease)}
.tones button:hover{color:var(--ink);border-color:var(--ink)}
.tones button:active{transform:scale(.97)}
.tones button.on{background:var(--ink);color:#fff;border-color:var(--ink)}
.dest{margin-top:17px;padding:13px 15px;border:1.5px dashed var(--line2);border-radius:14px;font-size:13px;color:var(--muted);line-height:1.55;background:#fbfbff}
.dest b{color:var(--ink)}
.actions{display:flex;gap:8px;margin-top:17px;flex-wrap:wrap}
.actions .btn.red{flex:1}

.ledger-sec{margin-top:68px}
.chain{font:600 11px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--green);
 background:var(--green-bg);padding:5px 12px;border-radius:999px}
.chain.broken{color:var(--red);background:#ffe4e0}
.table-wrap{border:1px solid rgba(255,255,255,.95);border-radius:28px;overflow:hidden;
 background:var(--card);backdrop-filter:blur(12px);box-shadow:var(--shadow)}
table{width:100%;border-collapse:collapse}
th{font:600 11px var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--faint);
 text-align:left;padding:15px 20px;border-bottom:1px solid var(--line);background:rgba(245,246,251,.7)}
td{padding:15px 20px;border-bottom:1px solid var(--line);vertical-align:top;font-size:14px;color:var(--muted)}
tr.row{transition:background var(--t-fast)}
tr.row:hover{background:#f7f7ff}
tr.row:last-child td{border-bottom:0}
.ev{font:600 11px var(--mono);letter-spacing:.05em;text-transform:uppercase;white-space:nowrap;color:var(--indigo)}
td .when{color:var(--faint);font-size:12px;margin-top:2px}
td b{color:var(--ink);font-weight:600}
td code{font:12px var(--mono);color:var(--faint)}
td a{white-space:nowrap}
footer{margin-top:68px;padding-top:22px;border-top:1px solid var(--line);
 display:flex;justify-content:space-between;gap:24px;flex-wrap:wrap;color:var(--muted);font-size:13px}
footer b{color:var(--ink);font-family:var(--display)}

@media (max-width:900px){
 nav{display:none}
 .hero{grid-template-columns:1fr;gap:36px}
 .work{grid-template-columns:1fr}
 .col-r{position:static;order:-1}
}
@media (max-width:600px){
 main{padding:40px 16px 52px}header{padding:0 12px;top:10px}
 .status{display:none}
 .command .field{flex-direction:column;align-items:stretch;padding:12px}
 .command .btn{width:100%}
 .gift{grid-template-columns:50px minmax(0,1fr)}.gift .act{grid-column:2}
 .addbox form{grid-template-columns:1fr}.addbox .wide{grid-column:auto}
 .actions .btn{flex:1 1 100%}
 th:nth-child(4),td:nth-child(4){display:none}
 .nudge{flex-wrap:wrap}
 .bin{min-height:96px}.bin b{font-size:30px}
}

/* Living interaction layer: scroll progress, spotlight, reveal, tilt,
   count-up, active nav. Frame-precise: transform/opacity only, rAF-throttled
   pointer, IntersectionObserver reveal. Reduced-motion kills all of it. */
#progress{position:fixed;inset:0 auto auto 0;height:3px;width:100%;z-index:80;transform-origin:0 50%;transform:scaleX(0);background:var(--grad)}
#spot{position:fixed;width:560px;height:560px;border-radius:50%;pointer-events:none;z-index:0;left:0;top:0;transform:translate(-50%,-50%);background:radial-gradient(circle,rgba(109,92,255,.14),rgba(216,79,216,.06) 42%,transparent 68%);mix-blend-mode:multiply;opacity:0;transition:opacity .3s}
body.spot-on #spot{opacity:1}
main,header{position:relative;z-index:1}
.reveal{opacity:0;transform:translateY(18px)}
.reveal.in{opacity:1;transform:none;transition:opacity .55s var(--ease),transform .55s var(--ease)}
nav a.on{color:#fff;background:var(--ink);box-shadow:0 6px 16px -6px rgba(16,18,43,.5)}
.console,.desk,.approval{transform-style:preserve-3d;will-change:transform}
.gift{position:relative;overflow:hidden}
.gift::after{content:"";position:absolute;inset:0;background:linear-gradient(105deg,transparent 40%,rgba(255,255,255,.55) 50%,transparent 60%);transform:translateX(-120%);transition:transform .7s var(--ease);pointer-events:none}
.gift:hover::after{transform:translateX(120%)}
.btn{position:relative;overflow:hidden}
.ripple{position:absolute;border-radius:50%;background:rgba(255,255,255,.55);transform:scale(0);animation:rip .55s var(--ease) forwards;pointer-events:none}
@keyframes rip{to{transform:scale(3.2);opacity:0}}
#toast.pop{animation:pop .35s var(--ease)}
@keyframes pop{0%{transform:translateY(4px);opacity:0}100%{transform:none;opacity:1}}
.parse b{display:inline-block;animation:tok .25s var(--ease)}
@keyframes tok{from{transform:translateY(3px);opacity:0}}
h1 .grad{background-size:180% 100%;animation:shine 7s ease-in-out infinite alternate}
@keyframes shine{to{background-position:100% 0}}
.bin b{font-variant-numeric:tabular-nums}
.approval{transition:transform var(--t) var(--ease),box-shadow var(--t)}
.approval:focus-within{box-shadow:var(--shadow-lg),0 0 0 4px rgba(109,92,255,.14)}
@media (prefers-reduced-motion:reduce){
 #spot,#progress{display:none}.reveal{opacity:1;transform:none}
 *,*::before,*::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}
}
</style></head><body>
<div id="progress" aria-hidden="true"></div><div id="spot" aria-hidden="true"></div>
<div class="aurora" aria-hidden="true"><i></i><i></i><i></i></div>
<a class="skip" href="#register">Skip to the register</a>

<header><div class="bar-in">
 <a class="brand" href="/" aria-label="GiftDesk home"><span class="word">Gift<span class="word-desk">Desk</span></span></a>
 <nav aria-label="Sections">
  <a href="#register">Register</a>
  <a href="#queue">Approvals</a>
  <a href="#ledger">Ledger</a>
  <a href="#how">How it works</a>
  <a href="https://github.com/lunoxzunox-svg/gift-desk" target="_blank" rel="noopener">Code</a>
 </nav>
 <p class="status" role="status"><span class="dot" id="dot"></span><span id="mode">checking connector...</span></p>
</div></header>

<main>
 <div class="hero">
  <div>
   <p class="kicker"><i></i>Live on a Fly Sprite · Hack-mas 2026</p>
   <h1>Keep track of gifts.<br><span class="grad">Approve each thank-you.</span></h1>
   <p class="lede">Type who gave you what. GiftDesk saves the gift and writes a thank-you
   draft. Run the agent and it prepares the next drafts itself, with a step-by-step
   report. It logs to GitHub only after you approve, and approval gives you a
   share link so the note can reach the giver. The GitHub credential stays outside the Sprite.</p>
   <span class="label" id="today"></span>
  </div>
  <section class="console" aria-label="Outcomes">
   <div class="console-head"><span class="label">This season</span><span class="live-pill">● Live</span></div>
   <div id="stats"></div>
   <div class="impact">
    <div class="bar" aria-hidden="true"><i id="bar" style="width:0%"></i></div>
    <p id="impact">Loading...</p>
   </div>
  </section>
 </div>

 <section class="desk reveal" aria-label="Tell the desk">
  <div class="cmd-label"><span class="label">Tell GiftDesk</span><span><kbd>/</kbd> <span class="label">to type</span></span></div>
  <form class="command" id="command">
   <div class="field">
    <input id="command-text" name="text" placeholder="Maya gave me a book" required maxlength="200"
     autocomplete="off" aria-label="Tell GiftDesk who gave you what">
    <button type="button" class="mic" id="mic" aria-pressed="false"
     aria-label="Voice capture: speak instead of typing. The transcript only fills the box; nothing saves until you confirm."
     title="Speak instead of typing (browser speech recognition, free). Transcript fills the box only.">
     <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0"/><path d="M12 19v3"/></svg>
    </button>
    <button class="btn" id="command-submit" type="submit">Save gift</button>
   </div>
  </form>
  <p class="parse" id="parse" aria-live="polite">Try: Maya gave me a book, receipt R-1041 · thank Maya · run · recall something to read · morning digest</p>
  <div class="chips" role="group" aria-label="Examples. Clicking one fills the box; nothing saves until you click Save gift">
   <button type="button" class="chip" data-say="Maya gave me a book, receipt R-1041">Maya: book + receipt</button>
   <button type="button" class="chip" data-say="thank Tom">thank Tom</button>
   <button type="button" class="chip" data-say="run">run the agent</button>
   <button type="button" class="chip" data-say="who do I still need to thank?">who is still owed?</button>
   <button type="button" class="chip" data-say="recall something to read">recall: reading</button>
   <button type="button" class="chip" data-say="morning digest">morning digest</button>
   <span class="chips-note">Examples only fill the box. Nothing saves until you click Save gift.</span>
  </div>
  <p id="toast" role="status" aria-live="polite"></p>
 </section>

 <section class="plan digest-card" id="morning" aria-label="Morning digest"></section>
 <div class="nudge" id="nudge" role="status" aria-live="polite"></div>
 <section class="plan" id="plan" aria-label="Next actions"></section>
 <section class="plan" id="run-report" aria-label="Agent run report"></section>

 <div class="work reveal">
  <section class="col-l" id="register" aria-labelledby="gifts-h">
   <div class="sec-head"><h2 id="gifts-h">Register</h2><span class="count" id="gifts-count"></span></div>
   <p class="sec-note">Gifts you have recorded. The tag on each gift shows whether you have approved a thank-you.</p>
   <input class="search" id="search" type="search" placeholder="Search or recall: reading, warm clothing, overdue…" aria-label="Search gifts by meaning">
   <div id="gifts"></div>
   <div class="addbox">
    <h3>Add a gift</h3>
    <p>Add the receipt number if you might need an exchange in January.</p>
    <form id="add">
     <input name="person" placeholder="From whom" aria-label="From whom" required maxlength="200">
     <input name="gift" placeholder="Gift" aria-label="Gift" required maxlength="200">
     <button class="btn" type="submit">Add</button>
     <input class="wide" name="receipt" placeholder="Receipt number (optional)" aria-label="Receipt number (optional)" maxlength="200">
    </form>
   </div>
  </section>

  <section class="col-r" id="queue" aria-labelledby="queue-h">
   <div class="sec-head"><h2 id="queue-h">Waiting for approval</h2><span class="count" id="queue-count"></span></div>
   <p class="sec-note">Read the draft and edit it if needed. Nothing goes to GitHub until you approve it.</p>
   <div id="approvals"></div>
  </section>
 </div>

 <section class="ledger-sec reveal" id="ledger" aria-labelledby="ledger-h">
  <div class="sec-head"><h2 id="ledger-h">Ledger</h2><span class="chain" id="ledger-valid">checking hashes...</span></div>
  <p class="sec-note">Each entry includes a SHA-256 hash of the entry before it. If an old entry changes, the hash check fails.</p>
  <div class="table-wrap" id="ledger-table"></div>
 </section>

 <section class="ledger-sec reveal" id="how" aria-labelledby="how-h">
  <div class="sec-head"><h2 id="how-h">How it works</h2></div>
  <p class="sec-note">1. You type who gave you what, or ask GiftDesk to draft a thank-you, or ask who is still owed.
  2. GiftDesk saves gifts on the Sprite, remembers repeat givers, and ranks the next actions above.
  3. You edit or reject each draft, or approve it. 4. Only then does the Sprites GitHub connector
  log it as a GitHub issue. The GitHub credential is added outside the Sprite, so it never sits on the Sprite.
  Every step is written to the hash-chained ledger above. <span id="guard-note">The demo guard is on
  by default: visitor approvals are recorded on the Sprite and log nothing to GitHub;
  real logging needs the owner token.</span> Approval also issues a share link (/thanks/…)
  so the owner can send the note to the giver through their own WhatsApp or email.</p>
  <p class="sec-note"><a href="https://github.com/lunoxzunox-svg/gift-desk" target="_blank" rel="noopener">Read the code on GitHub</a></p>
 </section>

 <footer>
  <span><span class="word word-sm">Gift<span class="word-desk">Desk</span></span> runs on a Fly Sprite.</span>
  <span>Uses the Sprites GitHub connector. Python standard library only. <a href="https://github.com/lunoxzunox-svg/gift-desk" target="_blank" rel="noopener">Code on GitHub</a></span>
 </footer>
</main>

<script>
const $=id=>document.getElementById(id);
/* S5131: build DOM with textContent only; user data never reaches
   innerHTML or inline handlers. Links are allow-listed to https. */
const h=(tag,cls,text)=>{const el=document.createElement(tag);
 if(cls)el.className=cls;if(text!=null)el.textContent=text;return el};
const mkBtn=(cls,text,fn)=>{const b=h('button',cls,text);b.type='button';
 b.addEventListener('click',fn);return b};
const safeUrl=u=>typeof u==='string'&&u.startsWith('https://github.com/')?u:null;
let STATE=null,RECALL=null;
async function copyText(t,msg){try{await navigator.clipboard.writeText(t)}
 catch(e){const ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);
  ta.select();document.execCommand('copy');ta.remove()}
 $('toast').textContent=msg||'Copied.'}
window.copyDraft=id=>copyText($('draft-'+id).value,'Note copied. Paste it wherever you talk to them.');
window.copyShare=path=>copyText(location.origin+path,'Share link copied. Send it to the giver.');
$('today').textContent=new Date().toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'long',year:'numeric'});
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
 const d=await r.json();if(!r.ok)throw new Error(d.error||r.status);return d}
function renderGifts(){
 const q=($('search').value||'').toLowerCase(),s=STATE,box=$('gifts');
 const pending=new Set(s.approvals.filter(a=>a.status==='pending').map(a=>a.gift_id));
 const list=RECALL?RECALL.map(r=>({...s.gifts.find(g=>g.id===r.id),recall_why:r.why,recall_score:r.score})).filter(g=>g.id)
  :s.gifts.filter(g=>!q||(g.person+' '+g.gift).toLowerCase().includes(q));
 box.replaceChildren();
 if(!list.length){const e=h('div','empty');
  e.append(h('b',null,q?'No gifts match that search.':'No gifts recorded yet.'),
   h('span',null,q?'Try a different name or gift.':'Add the first gift with the box above.'));
  if(!q){const w=h('div');w.style.marginTop='16px';
   w.append(mkBtn('btn ghost','Load sample gifts',()=>seed()));e.append(w)}
  box.append(e);return}
 list.forEach((g,i)=>{const card=h('article','gift');
  card.style.setProperty('--d',(Math.min(i,8)*0.03)+'s');
  const av=h('span','avatar',(g.person||'?').trim().charAt(0).toUpperCase());
  av.setAttribute('aria-hidden','true');
  const who=h('div','who'),head=h('div');
  head.append(h('b',null,g.person),h('span','what',': '+g.gift),
   h('span','tag '+(g.thanked?'done':'wait'),g.thanked?'Thanked':'Not thanked yet'));
  who.append(head,h('div','meta',g.occasion+(g.receipt?' \u00b7 receipt '+g.receipt:' \u00b7 no receipt saved')));
  if(g.memory_summary)who.append(h('div','memory',g.memory_summary));
  if(g.recall_why)who.append(h('div','recall-why','Recall match: '+g.recall_why));
  const act=h('span','act');
  if(g.thanked){const ap=s.approvals.find(a=>a.gift_id===g.id&&a.status==='approved');
   if(ap)act.append(mkBtn('btn ghost small','Copy note',()=>copyText(ap.draft,'Note copied.')))}
  else if(pending.has(g.id)){const b=mkBtn('btn ghost small','Draft ready',()=>{});b.disabled=true;act.append(b)}
  else act.append(mkBtn('btn small','Write draft',()=>queue(g.id)));
  card.append(av,who,act);box.append(card)});
}
async function load(){const s=STATE=await api('/api/state'),c=s.stats.connector,im=s.stats.impact||{};
 $('mode').textContent=c.connector+' connector · '+c.mode+' · credential on Sprite: no';
 const gn=$('guard-note');
 if(gn)gn.textContent=(s.stats.guardrails&&s.stats.guardrails.demo_guard)
  ?'The demo guard is on: visitor approvals are recorded on the Sprite and log nothing to GitHub; real logging needs the owner token.'
  :'For this judging window the demo guard is off, so an approval here can log a real GitHub issue, still rate-limited and capped per day. The code default is guard on.';
 $('dot').className='dot'+(c.mode==='live-gateway'?' live':'');
 const statsBox=$('stats');statsBox.replaceChildren();
 [['Gifts recorded',s.stats.gifts],['Thanked',s.stats.thanked],
  ['Not thanked yet',s.stats.awaiting_thanks],['Drafts to review',s.stats.pending_approvals]]
  .forEach(([k,v],i)=>{const d=h('div','bin');
   d.style.setProperty('--d',(i*0.04)+'s');
   d.append(h('span',null,k),h('b',null,String(v)));statsBox.append(d)});
 document.querySelectorAll('.bin b').forEach(el=>countUp(el,+el.textContent));
 $('bar').style.width=(im.thank_you_rate||0)+'%';
 const rc=im.receipts_kept||0,imp=$('impact');imp.replaceChildren();
 imp.append(h('b',null,(im.thank_you_rate||0)+'% thanked'),
  document.createTextNode(' \u00b7 '+(im.issues_logged||0)+' GitHub issues logged \u00b7 '));
 if(rc)imp.append(h('b',null,rc+' receipt'+(rc>1?'s':'')+' saved'));
 else imp.append(document.createTextNode('no receipts saved yet'));
 imp.append(document.createTextNode(' \u00b7 '+(im.decisions_made||0)+' decisions \u00b7 '),
  h('b',null,'0 logged without approval'));
 const nudges=s.nudges||[],top=nudges[0],nb=$('nudge');nb.replaceChildren();
 if(top){nb.className='nudge on';
  const para=h('p');para.append(document.createTextNode('You still need to thank '),
   h('b',null,top.person),document.createTextNode(' for the '+top.gift+'. '
   +(top.days_waiting===0?'Added today.':'Waiting '+top.days_waiting+' day'+(top.days_waiting>1?'s':'')+'.')
   +' '+(top.action==='sign'?'A draft is ready for you to review.':'No draft yet.')));
  nb.append(h('span','label','Reminder'+(top.urgency==='overdue'?' \u00b7 overdue':'')),para);
  if(nudges.length>1)nb.append(h('span','more','+'+(nudges.length-1)+' more waiting'));
  nb.append(mkBtn('btn small',top.action==='sign'?'Review draft':'Write draft',
   ()=>top.action==='sign'?document.getElementById('queue').scrollIntoView({behavior:'smooth'}):queue(top.gift_id)))}
 else nb.className='nudge';
 const plan=s.plan||[],pb=$('plan');pb.replaceChildren();
 if(plan.length){pb.className='plan on';
  const ol=h('ol');
  plan.slice(0,3).forEach(x=>{const li=h('li');
   li.append(h('b',null,(x.kind==='sign'?'Review draft':'Write draft')+': '+x.person),
    document.createTextNode(' ('+x.gift+', waiting '+x.days_waiting+' day'
     +(x.days_waiting===1?'':'s')+(x.urgency==='overdue'?', overdue':'')+')'),
    mkBtn('btn ghost small',x.kind==='sign'?'Review':'Draft',
     ()=>x.kind==='sign'?document.getElementById('queue').scrollIntoView({behavior:'smooth'}):queue(x.gift_id)));
   ol.append(li)});
  pb.append(h('span','label','Next actions, ranked by GiftDesk'),ol)}
 else pb.className='plan';
 $('gifts-count').textContent=s.stats.gifts+' recorded';
 $('queue-count').textContent=s.stats.pending_approvals+' waiting';
 renderGifts();
 const p=s.approvals.filter(a=>a.status==='pending'),abox=$('approvals');
 abox.replaceChildren();
 if(!p.length){const e=h('div','empty');
  e.append(h('b',null,'No drafts waiting.'),
   h('span',null,'When you write a draft, it will show up here for approval.'));
  abox.append(e)}
 p.forEach((a,i)=>{const card=h('article','approval');
  card.id='approval-'+a.id;card.style.setProperty('--d',(i*0.05)+'s');
  const label=h('label');label.htmlFor='draft-'+a.id;
  const cc=h('span',null,a.draft.length+'/1000');cc.id='cc-'+a.id;
  label.append(h('span',null,'Draft. You can edit it.'),cc);
  const ta=h('textarea');ta.id='draft-'+a.id;ta.maxLength=1000;ta.value=a.draft;
  ta.addEventListener('input',()=>cc.textContent=ta.value.length+'/1000');
  const tones=h('div','tones');tones.setAttribute('role','group');
  tones.setAttribute('aria-label','Draft tone');
  (s.tones||['warm','brief','formal','playful']).forEach(t=>{
   const b=mkBtn((a.tone||'warm')===t?'on':'',t,()=>tone(a.id,t));tones.append(b)});
  const dest=h('div','dest');
  dest.append(h('b',null,'Goes to:'),
   document.createTextNode(' '+(a.destination||'GitHub issue in lunoxzunox-svg/gift-desk (thank-you log)')
   +' through the Sprites connector. The GitHub credential is added outside the Sprite. '));
  if(s.stats.guardrails&&s.stats.guardrails.demo_guard)
   dest.append(h('b',null,'Demo guard is on (default):'),
    document.createTextNode(' this approval is recorded here and logs nothing to GitHub. Real logging needs the owner token. Approval still gives you a share link for the giver.'));
  const send=h('div','dest');
  const wa=h('a','btn ghost small','WhatsApp');
  wa.href='https://wa.me/?text='+encodeURIComponent(a.draft);
  wa.target='_blank';wa.rel='noopener';wa.style.textDecoration='none';
  const mail=h('a','btn ghost small','Email');
  mail.href='mailto:?subject='+encodeURIComponent('Thank you')+'&body='+encodeURIComponent(a.draft);
  mail.style.textDecoration='none';
  send.append(h('b',null,'Send it to '+a.person+' yourself:'),
   mkBtn('btn ghost small','Copy note',()=>copyDraft(a.id)),wa,mail,
   document.createTextNode(' GiftDesk never messages the giver for you.'));
  const actions=h('div','actions');
  actions.append(mkBtn('btn red','Approve & log',()=>decide(a.id,true)),
   mkBtn('btn ghost','Save draft',()=>saveDraft(a.id)),
   mkBtn('btn ghost','Reject',()=>decide(a.id,false)));
  card.append(h('span','awaiting','Waiting for approval'),
   h('p','to','Dear '+a.person+','),label,ta,tones,dest,send,actions);
  abox.append(card)});
 const valid=s.stats.ledger_valid;
 $('ledger-valid').textContent=valid?'Hash check passed':'Hash check failed';
 $('ledger-valid').className='chain'+(valid?'':' broken');
 const collapsed=[];
 for(const e of s.ledger){const last=collapsed[collapsed.length-1];
  if(last&&last.event===e.event&&last.target===e.target&&last.result===e.result){last.n=(last.n||1)+1;last.at_readable=e.at_readable;last.hash=e.hash}
  else collapsed.push({...e,n:1})}
 const rows=collapsed.slice(-8).reverse(),lbox=$('ledger-table');
 lbox.replaceChildren();
 if(!rows.length){const e=h('div','empty');
  e.append(h('b',null,'No entries yet.'),
   h('span',null,'Entries appear here after you save a gift.'));lbox.append(e)}
 else{const table=h('table'),thead=h('thead'),htr=h('tr');
  ['Event','Record','Result','Hash'].forEach(t=>{const th=h('th',null,t);
   th.scope='col';htr.append(th)});
  thead.append(htr);const tbody=h('tbody');
  rows.forEach((e,i)=>{const tr=h('tr','row');
   tr.style.setProperty('--d',(i*0.03)+'s');
   const c1=h('td');c1.append(h('span','ev',e.event_label||e.event),h('div','when',e.at_readable||''));
   const c2=h('td');c2.append(h('b',null,e.target||''));
   if(e.n>1)c2.append(document.createTextNode(' '),h('span','count','\u00d7'+e.n));
   const c3=h('td',null,(e.result||'')+' ');
   const url=safeUrl(e.issue_url);
   if(url){const a=h('a',null,'view issue \u2197');a.href=url;
    a.target='_blank';a.rel='noopener';c3.append(a)}
   const code=h('code',null,String(e.hash||'').slice(0,12)+'\u2026');
   code.title='SHA-256 chain hash';const c4=h('td');c4.append(code);
   tr.append(c1,c2,c3,c4);tbody.append(tr)});
  table.append(thead,tbody);lbox.append(table)}
}
async function act(fn,msg){try{const r=await fn();$('toast').textContent=typeof msg==='function'?msg(r):msg;await load()}
 catch(e){$('toast').textContent=e.message}}
window.saveDraft=id=>act(()=>api('/api/approvals/edit',{approval_id:id,draft:$('draft-'+id).value}),'Draft saved. Nothing has been logged to GitHub.');
window.queue=id=>act(()=>api('/api/approvals',{gift_id:id}),'Draft ready. Review it below before anything is logged.');
window.tone=(id,t)=>act(()=>api('/api/approvals/tone',{approval_id:id,tone:t}),'Draft rewritten in a '+t+' tone.');
window.seed=()=>act(()=>api('/api/seed',{}),r=>'Sample gifts loaded: '+r.created.length+' added, '+r.skipped.length+' already there.');
window.decide=async(id,ok)=>{const card=$('approval-'+id);
 if(card)card.querySelectorAll('button,textarea').forEach(el=>el.disabled=true);
 try{const ta=$('draft-'+id);
  if(ok&&ta&&ta.value!==ta.defaultValue)await api('/api/approvals/edit',{approval_id:id,draft:ta.value});
  const r=await api('/api/decide',{approval_id:id,approve:ok});
  if(card){const st=document.createElement('div');
   st.className='stamp '+(ok?'ok':'no');
   st.textContent=!ok?'Rejected':r.delivery&&r.delivery.issue_url?'Logged ✓':'Approved ✓';
   card.appendChild(st);
   if(!matchMedia('(prefers-reduced-motion: reduce)').matches)
    await new Promise(res=>setTimeout(res,700))}
  const toast=$('toast');toast.replaceChildren();
  if(!ok)toast.textContent='Rejected. Nothing was logged to GitHub.';
  else if(r.delivery&&safeUrl(r.delivery.issue_url)){
   const a=h('a',null,'GitHub issue #'+r.delivery.issue_number);
   a.href=safeUrl(r.delivery.issue_url);a.target='_blank';a.rel='noopener';
   toast.append(document.createTextNode('Approved and logged: '),a,
    document.createTextNode('.'))}
  else toast.textContent=r.delivery&&r.delivery.mode==='demo-guard'
   ?'Approved under the demo guard. Recorded on the Sprite; nothing was logged to GitHub.'
   :'Approved in dry-run mode. Nothing was logged.';
  await load();$('queue-h').setAttribute('tabindex','-1');$('queue-h').focus({preventScroll:true})}
 catch(e){$('toast').textContent=e.message;await load()}};
const PARSE_RE=/^\s*(\S[^]{0,199}?)\s+gave me\s+(?:a|an|the)?\s*(\S[^]{0,199}?)\s*\.?\s*$/i;
function parseError(msg){const f=$('command'),i=$('command-text'),p=$('parse');
 f.classList.add('invalid');i.setAttribute('aria-invalid','true');
 p.className='parse error';p.textContent=msg;i.focus();i.select()}
function parseClear(){const f=$('command'),i=$('command-text'),p=$('parse');
 f.classList.remove('invalid');i.removeAttribute('aria-invalid');p.className='parse'}
async function fileCommand(text){const chips=document.querySelectorAll('.chip'),btn=$('command-submit');
 chips.forEach(c=>c.disabled=true);btn.disabled=true;$('toast').textContent='Saving...';
 try{const r=await api('/api/command',{text});parseClear();
  $('command-text').value='';$('parse').textContent='Try: Maya gave me a book, receipt R-1041 · thank Maya · run · recall something to read · morning digest';
  if(r.intent==='run'){const rb=$('run-report');rb.className='plan on';
   rb.replaceChildren();const ol=h('ol');
   r.steps.forEach(x=>{const li=h('li');
    li.append(h('b',null,x.step),document.createTextNode(': '+x.detail));ol.append(li)});
   const proof=h('p');proof.style.marginTop='10px';proof.style.fontSize='13.5px';
   proof.style.color='var(--muted)';
   proof.append(document.createTextNode('Proof: ledger '+(r.proof.ledger_valid?'valid':'BROKEN')+' \u00b7 head '),
    h('code',null,String(r.proof.head_hash||'').slice(0,12)+'\u2026'),
    document.createTextNode(' \u00b7 logged to GitHub: 0 \u00b7 approved by agent: 0'));
   rb.append(h('span','label','Agent run report'),ol,proof);
   rb.scrollIntoView({behavior:'smooth'})}
  if(r.intent==='recall'){RECALL=r.results;$('search').value=r.query;
   document.getElementById('register').scrollIntoView({behavior:'smooth'})}
  if(r.intent==='morning')renderMorning(r.morning_digest,true);
  $('toast').textContent=r.intent==='recall'
   ?(r.results.length?'Recall found '+r.results.length+': '+r.results.map(x=>x.person+' ('+x.gift+')').join(', ')+'.':'Recall found nothing for that.')
   :r.intent==='morning'?r.morning_digest.headline
   :r.intent==='run'
   ?'Agent run done: '+r.created_drafts.length+' draft'+(r.created_drafts.length===1?'':'s')+' prepared. Nothing approved or logged.'
   :r.intent==='draft'
   ?(r.already_waiting?'A draft for '+r.gift.person+' is already waiting below.':'Draft for '+r.gift.person+' is ready below. Nothing logged yet.')
   :r.intent==='status'?(r.nudges.length?r.nudges.length+' thank-you'+(r.nudges.length===1?'':'s')+' still owed. See Next actions below.':'Nobody is owed a thank-you. All caught up.')
   :'Gift saved.';await load();
  if(r.intent==='draft')document.getElementById('queue').scrollIntoView({behavior:'smooth'})}
 catch(e){$('toast').textContent='';parseError(e.message+' Nothing was saved.')}
 finally{chips.forEach(c=>c.disabled=false);btn.disabled=false}}
document.querySelectorAll('.chip').forEach(ch=>ch.onclick=()=>{const i=$('command-text');
 i.value=ch.dataset.say;i.dispatchEvent(new Event('input'));i.focus()});
const INTENT_RE=/^(?:thank\s+(\S[^]{0,199})|who\b[^?]{0,200}\bthank\??|status|summary|digest|run|prepare[^]{0,200}|do the next steps?|recall\s+\S[^]{0,199}|find\s+\S[^]{0,199}|who gave me\s+\S[^]{0,199}|morning digest|good morning)$/i;
$('command-text').addEventListener('input',e=>{const v=e.target.value,m=v.match(PARSE_RE),im=v.trim().match(INTENT_RE);
 const parseBox=$('parse');
 if(m){parseClear();parseBox.replaceChildren(
   document.createTextNode('From '),h('b',null,m[1]),
   document.createTextNode(' \u00b7 gift: '),
   h('b',null,m[2].replace(/,?\s*receipt\s+\S+$/i,'')))}
 else if(im){parseClear();const low=v.trim().toLowerCase();
  if(im[1])parseBox.replaceChildren(
   document.createTextNode('Draft a thank-you for '),h('b',null,im[1]),
   document.createTextNode('. Nothing logs until you approve.'));
  else parseBox.textContent=/^(recall|find|who gave)/.test(low)?'Semantic recall over the register, computed locally on the Sprite. Changes nothing.'
  :/^(morning|good morning)/.test(low)?'Your morning digest: owed, drafts waiting, first action. Sends nothing.'
  :/^run|prepare|do the/.test(low)?'Run the agent loop: observe, plan, prepare drafts, verify. Approves nothing.'
  :'Report who is still owed a thank-you. Changes nothing.'}
 else if(v.trim().length>2){$('command').classList.add('invalid');
  $('parse').className='parse error';
  $('parse').textContent='GiftDesk could not read that yet. Try: Maya gave me a book.'}
 else{parseClear();$('parse').textContent='Try: Maya gave me a book, receipt R-1041 · thank Maya · run · recall something to read · morning digest'}});
let searchTimer=null;
$('search').addEventListener('input',e=>{const q=e.target.value.trim();
 clearTimeout(searchTimer);
 if(q.length<2){RECALL=null;STATE&&renderGifts();return}
 searchTimer=setTimeout(async()=>{try{const r=await api('/api/recall',{query:q,limit:10});
   RECALL=r.results;renderGifts()}
  catch(err){RECALL=null;renderGifts()}},220)});
document.addEventListener('keydown',e=>{
 if(e.key==='/'&&!/INPUT|TEXTAREA/.test(document.activeElement.tagName)){
  e.preventDefault();$('command-text').focus();window.scrollTo({top:0,behavior:'smooth'})}});
$('command').onsubmit=e=>{e.preventDefault();const text=$('command-text').value;
 if(!PARSE_RE.test(text)&&!INTENT_RE.test(text.trim())){parseError('GiftDesk could not read that. Try: Maya gave me a book, thank Maya, or recall reading.');return}
 fileCommand(text)};
document.addEventListener('keydown',e=>{
 if((e.metaKey||e.ctrlKey)&&e.key==='Enter'&&e.target.id&&e.target.id.startsWith('draft-')){
  e.preventDefault();decide(e.target.id.slice(6),true)}});
$('add').onsubmit=e=>{e.preventDefault();const f=new FormData(e.target);
 act(()=>api('/api/gifts',Object.fromEntries(f)),'Gift saved.');e.target.reset()};

/* Living layer */
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
if(!RM){
 const prog=$('progress'),spot=$('spot');let tick=false;
 addEventListener('scroll',()=>{if(tick)return;tick=true;requestAnimationFrame(()=>{
  const h=document.documentElement;prog.style.transform=`scaleX(${h.scrollTop/Math.max(1,h.scrollHeight-h.clientHeight)})`;tick=false})},{passive:true});
 let px=innerWidth/2,py=innerHeight/3,sx=px,sy=py;
 addEventListener('pointermove',e=>{px=e.clientX;py=e.clientY;document.body.classList.add('spot-on')},{passive:true});
 (function loop(){sx+=(px-sx)*.08;sy+=(py-sy)*.08;spot.style.transform=`translate(${sx-280}px,${sy-280}px)`;requestAnimationFrame(loop)})();
 const io=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in');io.unobserve(e.target)}}),{threshold:.12});
 document.querySelectorAll('.reveal').forEach(el=>io.observe(el));
 const spy=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting)
  document.querySelectorAll('nav a').forEach(a=>a.classList.toggle('on',a.hash==='#'+e.target.id))}),{rootMargin:'-35% 0px -55% 0px'});
 ['register','queue','ledger'].forEach(id=>spy.observe($(id)));
 document.querySelectorAll('.console,.approval').forEach(el=>{
  el.addEventListener('pointermove',e=>{const r=el.getBoundingClientRect(),
   x=(e.clientX-r.left)/r.width-.5,y=(e.clientY-r.top)/r.height-.5;
   el.style.transform=`perspective(900px) rotateX(${(-y*2.2).toFixed(2)}deg) rotateY(${(x*2.2).toFixed(2)}deg)`});
  el.addEventListener('pointerleave',()=>el.style.transform='')});
 document.addEventListener('click',e=>{const b=e.target.closest('.btn');if(!b)return;
  const r=b.getBoundingClientRect(),d=Math.max(r.width,r.height),sp=document.createElement('span');
  sp.className='ripple';sp.style.cssText=`width:${d}px;height:${d}px;left:${e.clientX-r.left-d/2}px;top:${e.clientY-r.top-d/2}px`;
  b.appendChild(sp);setTimeout(()=>sp.remove(),600)});
 new MutationObserver(()=>{const t=$('toast');t.classList.remove('pop');void t.offsetWidth;t.classList.add('pop')})
  .observe($('toast'),{childList:true});
}
function countUp(el,to){if(RM){el.textContent=to;return}const t0=performance.now(),dur=650;
 (function f(t){const k=Math.min(1,(t-t0)/dur),e=1-Math.pow(1-k,3);el.textContent=Math.round(to*e);
  if(k<1)requestAnimationFrame(f)})(t0)}
/* Voice capture: browser Web Speech API, free, no audio to the Sprite.
   The transcript only fills the box; the owner still confirms. */
(function(){const SR=window.SpeechRecognition||window.webkitSpeechRecognition,mic=$('mic');
 if(!SR){mic.disabled=true;mic.title='Voice capture needs a browser with speech recognition (Chrome/Edge). Typing still works.';return}
 const rec=new SR();rec.lang='en-US';rec.interimResults=true;rec.maxAlternatives=1;
 let listening=false;
 rec.onresult=e=>{let text='';for(const r of e.results)text+=r[0].transcript;
  const i=$('command-text');i.value=text.trim();
  i.dispatchEvent(new Event('input'));
  if(e.results[e.results.length-1].isFinal)
   $('toast').textContent='Heard: "'+text.trim()+'". Check it, then Save gift.'};
 rec.onerror=e=>{$('toast').textContent=e.error==='not-allowed'
  ?'Microphone permission was denied. Typing still works.'
  :'Voice capture stopped ('+e.error+'). Typing still works.'};
 rec.onend=()=>{listening=false;mic.classList.remove('listening');mic.setAttribute('aria-pressed','false')};
 mic.onclick=()=>{if(listening){rec.stop();return}
  try{rec.start();listening=true;mic.classList.add('listening');
   mic.setAttribute('aria-pressed','true');
   $('toast').textContent='Listening… say: Maya gave me a book'}
  catch(e){$('toast').textContent='Voice capture could not start. Typing still works.'}}})();

/* Morning digest: computed on the Sprite, surfaced proactively once
   each morning; optional browser notification only with permission. */
function renderMorning(d,scroll){const box=$('morning');if(!d)return;
 box.className='plan digest-card on';box.replaceChildren();
 const lines=h('div','lines'),head=h('p');
 head.append(h('b',null,d.headline));lines.append(head);
 (d.lines||[]).forEach(l=>lines.append(h('p',null,l)));
 const first=h('p');first.append(h('b',null,'First action:'),
  document.createTextNode(' '+d.first_action));lines.append(first);
 const row=h('div','row');
 row.append(mkBtn('btn ghost small','Copy digest',
  ()=>copyText(d.text,'Morning digest copied.')));
 if('Notification' in window&&Notification.permission==='default')
  row.append(mkBtn('btn ghost small','Notify me each morning',async()=>{
   const perm=await Notification.requestPermission();
   if(perm==='granted'){new Notification('GiftDesk morning digest',{body:d.headline});
    $('toast').textContent='Morning notifications on for this browser.'}
   else $('toast').textContent='Notifications stayed off. The digest still shows here each morning.'}));
 row.append(h('span','chips-note','Computed on the Sprite. Nothing is sent anywhere.'));
 box.append(h('span','label','Morning digest \u00b7 '+d.local_date),lines,row);
 if(scroll)box.scrollIntoView({behavior:'smooth'})}
async function morning(){try{const d=await api('/api/morning-digest',
   {tz_offset_minutes:-new Date().getTimezoneOffset()});
  renderMorning(d,false);
  const key='giftdesk-digest-'+d.local_date;
  if(d.is_morning&&!localStorage.getItem(key)){localStorage.setItem(key,'1');
   $('toast').textContent=d.headline+' First: '+d.first_action;
   if('Notification' in window&&Notification.permission==='granted')
    new Notification('GiftDesk morning digest',{body:d.headline})}}
 catch(e){/* digest is an enhancement; the desk works without it */}}
load().then(morning).catch(e=>{$('toast').textContent='Could not load GiftDesk: '+e.message});
</script>
</body></html>"""


def share_page(share: dict | None) -> str:
    """The giver-facing thank-you card. Capability link, noindex,
    wordmark + signed mark + ledger proof. Honest about delivery:
    GiftDesk recorded the note; the owner sent this link."""
    import html as _html
    if not share:
        title, body = "Link not found", (
            "<p>This thank-you link is not valid. Ask the sender to "
            "copy a fresh one from GiftDesk.</p>")
        proof = ""
    else:
        title = f"A thank-you for {share['person']}"
        when = str(share.get("decided_at") or "")[:10]
        body = (f"<p class='note'>{_html.escape(share['draft'])}</p>"
                f"<p class='meta'>For the {_html.escape(share['gift'])}"
                f"{' · ' + _html.escape(share['occasion']) if share['occasion'] else ''}"
                f"{' · approved ' + _html.escape(when) if when else ''}</p>")
        proof = (f"<p class='proof'>Recorded by GiftDesk on a Fly Sprite. "
                 f"Ledger {'hash check passed' if share['ledger_valid'] else 'hash check FAILED'}"
                 f" · head <code>{_html.escape(share['ledger_head'][:12])}…</code>"
                 + (f" · <a href='{_html.escape(share['issue_url'])}'>GitHub log</a>"
                    if str(share.get("issue_url") or "").startswith(
                        "https://github.com/") else
                    " · not logged to GitHub (demo guard or dry-run)")
                 + "</p>")
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{_html.escape(title)} · GiftDesk</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;
background:radial-gradient(60vw 60vw at 15% 0%,#ddd4ff,transparent 65%),
radial-gradient(50vw 50vw at 90% 10%,#ffd3e4,transparent 65%),#f5f6fb;
font:400 16px/1.6 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif;color:#10122b}}
.card{{max-width:560px;width:100%;background:rgba(255,255,255,.9);border-radius:28px;
padding:36px;box-shadow:0 30px 70px -24px rgba(90,60,200,.38)}}
.word{{font-weight:800;font-size:26px;letter-spacing:-.05em}}
.word span{{background:linear-gradient(92deg,#6d5cff,#d84fd8 58%,#ff7a59);
-webkit-background-clip:text;background-clip:text;color:transparent}}
.stamp{{display:inline-block;margin-top:18px;padding:5px 14px;border:2.5px solid #0c7a4d;
border-radius:10px;color:#0c7a4d;font-weight:800;letter-spacing:.05em;transform:rotate(-3deg)}}
.note{{font-size:19px;line-height:1.7;margin:22px 0 10px;white-space:pre-wrap}}
.meta,.proof{{color:#555b7d;font-size:13.5px}}a{{color:#6d5cff;font-weight:600}}</style>
</head><body><main class="card">
<div class="word">Gift<span>Desk</span></div>
<div class="stamp">THANKED ✓</div>
{body}{proof}
<p class="meta"><a href="/">What is GiftDesk?</a></p>
</main></body></html>"""
    # NOSONAR S5131: false positive - every user-controlled field above
    # (person/title, draft, gift, occasion, date, ledger head, issue URL
    # restricted to https://github.com/) passes through html.escape
    # before interpolation; body/proof contain no unescaped user data.
    return page


class Handler(BaseHTTPRequestHandler):
    def _security_headers(self, csp: str) -> None:
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send(self, code: int, body: bytes, content_type: str,
              csp: str = CSP_HTML,
              headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._security_headers(csp)
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(body)  # NOSONAR S5131: body is escaped JSON, static PAGE/SVG, or html.escape share page; CSP+nosniff set above

    def _json(self, code: int, payload: dict, headers: dict | None = None) -> None:
        self._send(code, json_bytes(payload), "application/json",
                   csp=CSP_STRICT, headers=headers)

    @property
    def client_id(self) -> str:
        """Rate-limit identity: first X-Forwarded-For hop (the Sprite
        proxy sets it) or the socket peer. This only limits repeated
        requests. It does not identify or authenticate the owner."""
        forwarded = self.headers.get("X-Forwarded-For", "")
        if forwarded.strip():
            return forwarded.split(",")[0].strip()[:64]
        return self.client_address[0] if self.client_address else "unknown"

    def do_GET(self):  # noqa: N802 - http.server API
        if self.path == "/healthz":
            return self._json(200, {"ok": True, "service": "giftdesk",
                                    "connector": agent.ConnectorClient().status(),
                                    "demo_guard": agent.guardrail_config()["demo_guard"]})
        if self.path == "/api/state":
            return self._json(200, {
                "gifts": agent.annotate_gifts(agent.load_gifts()),
                "approvals": agent.public_approvals(),
                "nudges": agent.proactive_nudges(),
                "givers": agent.giver_memory(),
                "tones": list(agent.TONES),
                "plan": agent.agent_plan(),
                "digest": agent.digest(),
                "morning_digest": agent.morning_digest(),
                "ledger": agent.ledger_read(),
                "stats": agent.stats(),
            })
        if self.path.startswith("/thanks/"):
            share = agent.get_share(self.path[len("/thanks/"):].split("?")[0])
            self._send(200 if share else 404,
                       share_page(share).encode(),
                       "text/html; charset=utf-8",
                       headers={"X-Robots-Tag": "noindex"})
            return
        if self.path in ("/favicon.svg", "/og.svg"):
            og = self.path == "/og.svg"
            self._send(200, (OG_SVG if og else FAVICON_SVG).encode(),
                       "image/svg+xml", csp=CSP_STRICT,
                       headers={"Cache-Control": "public, max-age=86400"})
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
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
                    data.get("receipt", ""), data.get("occasion", "Holiday"),
                    client_id=self.client_id))
            if self.path == "/api/command":
                result = agent.handle_command(
                    str(data.get("text", "")), client_id=self.client_id)
                return self._json(201 if result["intent"] == "add" else 200,
                                  result)
            if self.path == "/api/approvals":
                return self._json(201, agent.request_approval(
                    str(data.get("gift_id", "")), tone=str(data.get("tone", "warm"))))
            if self.path == "/api/approvals/tone":
                return self._json(200, agent.set_approval_tone(
                    str(data.get("approval_id", "")), str(data.get("tone", ""))))
            if self.path == "/api/run":
                return self._json(200, agent.agent_run(
                    limit=data.get("limit", 3), client_id=self.client_id))
            if self.path == "/api/recall":
                return self._json(200, {"query": str(data.get("query", "")),
                    "results": agent.semantic_recall(
                        str(data.get("query", "")), data.get("limit", 5)),
                    "mode": "local-tfidf-synonym-fuzzy", "cost": "free",
                    "network_calls": 0})
            if self.path == "/api/morning-digest":
                return self._json(200, agent.morning_digest(
                    tz_offset_minutes=data.get("tz_offset_minutes")))
            if self.path == "/api/seed":
                return self._json(200, agent.seed_demo(client_id=self.client_id))
            if self.path == "/api/approvals/edit":
                return self._json(200, agent.edit_approval_draft(
                    str(data.get("approval_id", "")), str(data.get("draft", ""))))
            if self.path == "/api/decide":
                token = os.environ.get("GIFTDESK_OWNER_TOKEN", "")
                # Safe by default: only the owner token, or an explicit
                # GIFTDESK_DEMO_GUARD=0 opt-out, allows a real log.
                authorized = bool(token) and hmac.compare_digest(
                    self.headers.get("X-GiftDesk-Owner", ""), token)
                if not agent.guardrail_config()["demo_guard"]:
                    authorized = True
                return self._json(200, agent.decide_approval(
                    str(data.get("approval_id", "")), bool(data.get("approve")),
                    client_id=self.client_id, owner_authorized=authorized))
            return self._json(404, {"error": "not found"})
        except agent.RateLimitError as exc:
            return self._json(429, {"error": str(exc),
                                    "retry_after": exc.retry_after},
                              headers={"Retry-After": exc.retry_after})
        except (ValueError, RuntimeError) as exc:
            return self._json(400, {"error": str(exc)})

    def log_message(self, *args):  # keep Sprite logs clean
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"GiftDesk listening on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()  # NOSONAR S5332: Sprite proxy terminates HTTPS; app binds local port only
