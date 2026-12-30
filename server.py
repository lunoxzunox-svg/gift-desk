"""GiftDesk web UI + JSON API. Standard library only, so it runs on a
bare Fly Sprite with `python3 server.py` and no installs.

Routes:
  GET  /                 dashboard (full English; see DESIGN.md)
  GET  /api/state        gifts, approvals, ledger, stats, connector status
  POST /api/gifts        {person, gift, receipt?, occasion?}
  POST /api/approvals    {gift_id, tone?}     queue a thank-you draft
  POST /api/approvals/edit {approval_id, draft}  edit a pending draft
  POST /api/approvals/tone {approval_id, tone}   regenerate draft in a tone
  POST /api/seed         {}                   load sample gifts
  POST /api/decide       {approval_id, approve: bool}
  GET  /healthz          health check and connector mode

Add/approve are per-client rate-limited and real connector issues are
capped per UTC day (see agent.guardrail_config); A blocked request gets
429 + Retry-After. Nothing is saved or logged.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent

FAVICON_SVG = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#6d5cff'/><stop offset='.55' stop-color='#d84fd8'/><stop offset='1' stop-color='#ff7a59'/></linearGradient></defs><rect width='64' height='64' rx='16' fill='url(#g)'/><text x='31' y='46' text-anchor='middle' font-family='Arial,Helvetica,sans-serif' font-size='40' font-weight='800' fill='#ffffff'>G</text></svg>"""
OG_SVG = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1200 630'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#6d5cff'/><stop offset='.55' stop-color='#d84fd8'/><stop offset='1' stop-color='#ff7a59'/></linearGradient></defs><rect width='1200' height='630' fill='#f5f6fb'/><rect x='80' y='80' width='96' height='96' rx='24' fill='url(#g)'/><text x='128' y='150' text-anchor='middle' font-family='Arial,Helvetica,sans-serif' font-size='60' font-weight='800' fill='#ffffff'>G</text><text x='80' y='300' font-family='Arial,Helvetica,sans-serif' font-size='84' font-weight='800' fill='#10122b'>GiftDesk</text><text x='80' y='390' font-family='Arial,Helvetica,sans-serif' font-size='40' fill='#555b7d'>Approve each thank-you before it is logged.</text><text x='80' y='460' font-family='Arial,Helvetica,sans-serif' font-size='32' fill='#555b7d'>A personal agent on a Fly Sprite. Nothing logged without approval.</text></svg>"""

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
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%236d5cff'/%3E%3Cstop offset='.55' stop-color='%23d84fd8'/%3E%3Cstop offset='1' stop-color='%23ff7a59'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='64' height='64' rx='16' fill='url(%23g)'/%3E%3Ctext x='31' y='46' text-anchor='middle' font-family='Arial,Helvetica,sans-serif' font-size='40' font-weight='800' letter-spacing='-1' fill='%23ffffff'%3EG%3C/text%3E%3C/svg%3E">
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
#toast{min-height:22px;margin-top:12px;font-weight:600;color:var(--green)}
#toast:empty{min-height:0;margin-top:0}

/* nudge */
.nudge{display:none;align-items:center;gap:16px;margin-top:18px;border-radius:22px;
 background:linear-gradient(100deg,#fff7e0,#ffedd5);border:1.5px solid #f5c65c;padding:17px 20px;box-shadow:var(--shadow)}
.nudge.on{display:flex}
.nudge .label{color:var(--amber);flex:none}
.nudge p{flex:1;font-size:14.5px}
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
   draft. It logs the note to GitHub only after you approve it. The GitHub credential
   stays outside the Sprite.</p>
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
    <button class="btn" type="submit">Save gift</button>
   </div>
  </form>
  <p class="parse" id="parse" aria-live="polite">Use this format: Maya gave me a book.</p>
  <div class="chips" role="group" aria-label="Examples. Clicking one saves it right away">
   <button type="button" class="chip" data-say="Maya gave me a book">Maya: book</button>
   <button type="button" class="chip" data-say="Rina gave me a candle">Rina: candle</button>
   <button type="button" class="chip" data-say="Tom gave me a scarf">Tom: scarf</button>
   <span class="chips-note">Clicking an example saves it right away.</span>
  </div>
  <p id="toast" role="status" aria-live="polite"></p>
 </section>

 <div class="nudge" id="nudge" role="status" aria-live="polite"></div>

 <div class="work reveal">
  <section class="col-l" id="register" aria-labelledby="gifts-h">
   <div class="sec-head"><h2 id="gifts-h">Register</h2><span class="count" id="gifts-count"></span></div>
   <p class="sec-note">Gifts you have recorded. The tag on each gift shows whether you have approved a thank-you.</p>
   <input class="search" id="search" type="search" placeholder="Search the register…" aria-label="Search gifts">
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
  <p class="sec-note">1. You type who gave you what. 2. GiftDesk saves it on the Sprite and writes a draft.
  3. You edit or reject the draft, or approve it. 4. Only then does the Sprites GitHub connector
  log it as a GitHub issue. The GitHub credential is added outside the Sprite, so it never sits on the Sprite.
  Every step is written to the hash-chained ledger above.</p>
  <p class="sec-note"><a href="https://github.com/lunoxzunox-svg/gift-desk" target="_blank" rel="noopener">Read the code on GitHub</a></p>
 </section>

 <footer>
  <span><span class="word word-sm">Gift<span class="word-desk">Desk</span></span> runs on a Fly Sprite.</span>
  <span>Uses the Sprites GitHub connector. Python standard library only. <a href="https://github.com/lunoxzunox-svg/gift-desk" target="_blank" rel="noopener">Code on GitHub</a></span>
 </footer>
</main>

<script>
const $=id=>document.getElementById(id),
esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let STATE=null;
$('today').textContent=new Date().toLocaleDateString('en-GB',{weekday:'long',day:'numeric',month:'long',year:'numeric'});
async function api(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
 const d=await r.json();if(!r.ok)throw new Error(d.error||r.status);return d}
function renderGifts(){
 const q=($('search').value||'').toLowerCase(),s=STATE;
 const pending=new Set(s.approvals.filter(a=>a.status==='pending').map(a=>a.gift_id));
 const list=s.gifts.filter(g=>!q||(g.person+' '+g.gift).toLowerCase().includes(q));
 $('gifts').innerHTML=list.length?list.map((g,i)=>`<article class="gift" style="--d:${Math.min(i,8)*0.03}s">
  <span class="avatar" aria-hidden="true">${esc((g.person||'?').trim().charAt(0).toUpperCase())}</span>
  <div class="who"><b>${esc(g.person)}</b> <span class="what">: ${esc(g.gift)}</span>
  ${g.thanked?'<span class="tag done">Thanked</span>':'<span class="tag wait">Not thanked yet</span>'}
  <div class="meta">${esc(g.occasion)}${g.receipt?' · receipt '+esc(g.receipt):' · no receipt saved'}</div>
  ${g.memory_summary?`<div class="memory">${esc(g.memory_summary)}</div>`:''}</div>
  <span class="act">${g.thanked?'':pending.has(g.id)
   ?'<button class="btn ghost small" disabled>Draft ready</button>'
   :`<button class="btn small" onclick="queue('${g.id}')">Write draft</button>`}</span></article>`).join('')
 :`<div class="empty"><b>${q?'No gifts match that search.':'No gifts recorded yet.'}</b>
   <span>${q?'Try a different name or gift.':'Add the first gift with the box above.'}</span>
   ${q?'':'<div style="margin-top:16px"><button class="btn ghost" onclick="seed()">Load sample gifts</button></div>'}</div>`;
}
async function load(){const s=STATE=await api('/api/state'),c=s.stats.connector,im=s.stats.impact||{};
 $('mode').textContent=c.connector+' connector · '+c.mode+' · credential on Sprite: no';
 $('dot').className='dot'+(c.mode==='live-gateway'?' live':'');
 $('stats').innerHTML=[['Gifts recorded',s.stats.gifts],['Thanked',s.stats.thanked],
  ['Not thanked yet',s.stats.awaiting_thanks],['Drafts to review',s.stats.pending_approvals]]
  .map(([k,v],i)=>`<div class="bin" style="--d:${i*0.04}s"><span>${k}</span><b>${v}</b></div>`).join('');
 document.querySelectorAll('.bin b').forEach(el=>countUp(el,+el.textContent));
 $('bar').style.width=(im.thank_you_rate||0)+'%';
 const rc=im.receipts_kept||0;
 $('impact').innerHTML=`<b>${im.thank_you_rate||0}% thanked</b> · ${im.issues_logged||0} GitHub issues logged · ${rc?`<b>${rc} receipt${rc>1?'s':''} saved</b>`:'no receipts saved yet'} · ${im.decisions_made||0} decisions · <b>0 logged without approval</b>`;
 const nudges=s.nudges||[],top=nudges[0],nb=$('nudge');
 if(top){nb.className='nudge on';
  nb.innerHTML=`<span class="label">Reminder${top.urgency==='overdue'?' · overdue':''}</span>
   <p>You still need to thank <b>${esc(top.person)}</b> for the ${esc(top.gift)}. ${top.days_waiting===0?'Added today.':'Waiting '+top.days_waiting+' day'+(top.days_waiting>1?'s':'')+'.'} ${top.action==='sign'?'A draft is ready for you to review.':'No draft yet.'}</p>
   ${nudges.length>1?`<span class="more">+${nudges.length-1} more waiting</span>`:''}
   <button class="btn small" onclick="${top.action==='sign'?"document.getElementById('queue').scrollIntoView({behavior:'smooth'})":`queue('${top.gift_id}')`}">${top.action==='sign'?'Review draft':'Write draft'}</button>`}
 else{nb.className='nudge';nb.innerHTML=''}
 $('gifts-count').textContent=s.stats.gifts+' recorded';
 $('queue-count').textContent=s.stats.pending_approvals+' waiting';
 renderGifts();
 const p=s.approvals.filter(a=>a.status==='pending');
 $('approvals').innerHTML=p.length?p.map((a,i)=>`<article class="approval" style="--d:${i*0.05}s">
  <span class="awaiting">Waiting for approval</span>
  <p class="to">Dear ${esc(a.person)},</p>
  <label for="draft-${a.id}"><span>Draft. You can edit it.</span><span id="cc-${a.id}">${a.draft.length}/1000</span></label>
  <textarea id="draft-${a.id}" maxlength="1000" oninput="document.getElementById('cc-${a.id}').textContent=this.value.length+'/1000'">${esc(a.draft)}</textarea>
  <div class="tones" role="group" aria-label="Draft tone">${(s.tones||['warm','brief','formal','playful']).map(t=>
   `<button type="button" class="${(a.tone||'warm')===t?'on':''}" onclick="tone('${a.id}','${t}')">${t}</button>`).join('')}</div>
  <div class="dest"><b>Goes to:</b> ${esc(a.destination||'GitHub issue in lunoxzunox-svg/gift-desk (thank-you log)')}
   through the Sprites connector. The GitHub credential is added outside the Sprite.</div>
  <div class="actions">
   <button class="btn red" onclick="decide('${a.id}',true)">Approve &amp; log</button>
   <button class="btn ghost" onclick="saveDraft('${a.id}')">Save draft</button>
   <button class="btn ghost" onclick="decide('${a.id}',false)">Reject</button>
  </div></article>`).join('')
  :'<div class="empty"><b>No drafts waiting.</b><span>When you write a draft, it will show up here for approval.</span></div>';
 const valid=s.stats.ledger_valid;
 $('ledger-valid').textContent=valid?'Hash check passed':'Hash check failed';
 $('ledger-valid').className='chain'+(valid?'':' broken');
 const rows=s.ledger.slice(-8).reverse();
 $('ledger-table').innerHTML=rows.length?`<table><thead><tr>
  <th scope="col">Event</th><th scope="col">Record</th><th scope="col">Result</th><th scope="col">Hash</th></tr></thead>
  <tbody>${rows.map((e,i)=>`<tr class="row" style="--d:${i*0.03}s">
   <td><span class="ev">${esc(e.event)}</span><div class="when">${esc(e.at_readable||'')}</div></td>
   <td><b>${esc(e.target||'')}</b></td>
   <td>${esc(e.result||'')} ${e.issue_url?`<a href="${esc(e.issue_url)}" target="_blank" rel="noopener">view issue ↗</a>`:''}</td>
   <td><code title="SHA-256 chain hash">${esc(e.hash.slice(0,12))}…</code></td></tr>`).join('')}</tbody></table>`
  :'<div class="empty"><b>No entries yet.</b><span>Entries appear here after you save a gift.</span></div>';
}
async function act(fn,msg){try{const r=await fn();$('toast').innerHTML=typeof msg==='function'?msg(r):msg;await load()}
 catch(e){$('toast').textContent=e.message}}
window.saveDraft=id=>act(()=>api('/api/approvals/edit',{approval_id:id,draft:$('draft-'+id).value}),'Draft saved. Nothing has been logged to GitHub.');
window.queue=id=>act(()=>api('/api/approvals',{gift_id:id}),'Draft ready. Review it below before anything is logged.');
window.tone=(id,t)=>act(()=>api('/api/approvals/tone',{approval_id:id,tone:t}),'Draft rewritten in a '+t+' tone.');
window.seed=()=>act(()=>api('/api/seed',{}),r=>'Sample gifts loaded: '+r.created.length+' added, '+r.skipped.length+' already there.');
window.decide=(id,ok)=>act(async()=>{const ta=$('draft-'+id);
  if(ok&&ta.value!==ta.defaultValue)await api('/api/approvals/edit',{approval_id:id,draft:ta.value});
  return api('/api/decide',{approval_id:id,approve:ok})},
 r=>!ok?'Rejected. Nothing was logged to GitHub.':r.delivery&&r.delivery.issue_url
  ?`Approved and logged: <a href="${esc(r.delivery.issue_url)}" target="_blank" rel="noopener">GitHub issue #${esc(r.delivery.issue_number)}</a>.`
   :'Approved in dry-run mode. Nothing was logged.');
const PARSE_RE=/^\s*(.+?)\s+gave me\s+(?:a|an|the)?\s*(.+?)\s*\.?\s*$/i;
function parseError(msg){const f=$('command'),i=$('command-text'),p=$('parse');
 f.classList.add('invalid');i.setAttribute('aria-invalid','true');
 p.className='parse error';p.textContent=msg;i.focus();i.select()}
function parseClear(){const f=$('command'),i=$('command-text'),p=$('parse');
 f.classList.remove('invalid');i.removeAttribute('aria-invalid');p.className='parse'}
async function fileCommand(text){const chips=document.querySelectorAll('.chip'),btn=document.querySelector('#command .btn');
 chips.forEach(c=>c.disabled=true);btn.disabled=true;$('toast').textContent='Saving...';
 try{await api('/api/command',{text});parseClear();
  $('command-text').value='';$('parse').textContent='Use this format: Maya gave me a book.';
  $('toast').textContent='Gift saved.';await load()}
 catch(e){$('toast').textContent='';parseError(e.message+' Nothing was saved.')}
 finally{chips.forEach(c=>c.disabled=false);btn.disabled=false}}
document.querySelectorAll('.chip').forEach(ch=>ch.onclick=()=>{const i=$('command-text');
 i.value=ch.dataset.say;i.dispatchEvent(new Event('input'));fileCommand(ch.dataset.say)});
$('command-text').addEventListener('input',e=>{const v=e.target.value,m=v.match(PARSE_RE);
 if(m){parseClear();$('parse').innerHTML=`From <b>${esc(m[1])}</b> · gift: <b>${esc(m[2])}</b>`}
 else if(v.trim().length>2){$('command').classList.add('invalid');
  $('parse').className='parse error';
  $('parse').textContent='GiftDesk could not read that yet. Try: Maya gave me a book.'}
 else{parseClear();$('parse').textContent='Use this format: Maya gave me a book.'}});
$('search').addEventListener('input',()=>STATE&&renderGifts());
document.addEventListener('keydown',e=>{
 if(e.key==='/'&&!/INPUT|TEXTAREA/.test(document.activeElement.tagName)){
  e.preventDefault();$('command-text').focus();window.scrollTo({top:0,behavior:'smooth'})}});
$('command').onsubmit=e=>{e.preventDefault();const text=$('command-text').value;
 if(!PARSE_RE.test(text)){parseError('GiftDesk could not read that. Write who gave it first, then the gift. Example: Maya gave me a book.');return}
 fileCommand(text)};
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
load().catch(e=>{$('toast').textContent='Could not load GiftDesk: '+e.message});
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, payload: dict, headers: dict | None = None) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        self.wfile.write(body)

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
                                    "connector": agent.ConnectorClient().status()})
        if self.path == "/api/state":
            return self._json(200, {
                "gifts": agent.annotate_gifts(agent.load_gifts()),
                "approvals": agent.load_approvals(),
                "nudges": agent.proactive_nudges(),
                "givers": agent.giver_memory(),
                "tones": list(agent.TONES),
                "ledger": agent.ledger_read(),
                "stats": agent.stats(),
            })
        if self.path in ("/favicon.svg", "/og.svg"):
            og = self.path == "/og.svg"
            body = (OG_SVG if og else FAVICON_SVG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return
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
                    data.get("receipt", ""), data.get("occasion", "Holiday"),
                    client_id=self.client_id))
            if self.path == "/api/command":
                return self._json(201, agent.add_gift_from_command(
                    str(data.get("text", "")), client_id=self.client_id))
            if self.path == "/api/approvals":
                return self._json(201, agent.request_approval(
                    str(data.get("gift_id", "")), tone=str(data.get("tone", "warm"))))
            if self.path == "/api/approvals/tone":
                return self._json(200, agent.set_approval_tone(
                    str(data.get("approval_id", "")), str(data.get("tone", ""))))
            if self.path == "/api/seed":
                return self._json(200, agent.seed_demo())
            if self.path == "/api/approvals/edit":
                return self._json(200, agent.edit_approval_draft(
                    str(data.get("approval_id", "")), str(data.get("draft", ""))))
            if self.path == "/api/decide":
                return self._json(200, agent.decide_approval(
                    str(data.get("approval_id", "")), bool(data.get("approve")),
                    client_id=self.client_id))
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
    print(f"GiftDesk listening on http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
