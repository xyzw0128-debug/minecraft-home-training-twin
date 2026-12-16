"""실시간 oneM2M Resource Browser 웹 UI (OBS 4화면 데모 & Mobius 모니터링용).

표준 라이브러리만 사용하며 Mobius HTTP REST(기본 http://127.0.0.1:7579)를 주기적으로 조회해
oneM2M 리소스 트리(AE / CNT / SUB / 최신 CIN)와 JSON 페이로드를 브라우저에 표시한다.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_DEFAULT_CFG = Path(__file__).resolve().parent.parent / "config" / "settings.json"
_LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "exercise_adventure_twin.log"


def _parse_con(con: Any) -> Any:
    for _ in range(3):
        if isinstance(con, (dict, list)):
            return con
        if isinstance(con, (bytes, bytearray)):
            con = con.decode("utf-8", errors="replace")
        if isinstance(con, str):
            s = con.strip()
            if s.startswith("{") or s.startswith("[") or s.startswith('"'):
                try:
                    con = json.loads(s)
                    continue
                except ValueError:
                    return con
        break
    return con


class MobiusPoller:
    """Mobius /Mobius/<AE> 리소스 상태와 최신 CIN 이력을 0.5초마다 수집한다."""

    def __init__(self, base_url: str, cse_base: str, ae_name: str, origin: str,
                 exercise_cnt: str, status_cnt: str, sub_rn: str,
                 history_size: int = 8, poll_sec: float = 0.5):
        self.base_url = base_url.rstrip("/")
        self.cse_base = cse_base.strip("/")
        self.ae_name = ae_name
        self.origin = origin
        self.exercise_cnt = exercise_cnt
        self.status_cnt = status_cnt
        self.sub_rn = sub_rn
        self.poll_sec = poll_sec

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._history: dict[str, deque[dict]] = {
            exercise_cnt: deque(maxlen=history_size),
            status_cnt: deque(maxlen=history_size),
        }
        self._console_events: deque[str] = deque(maxlen=30)
        self._seen_ri: dict[str, set[str]] = {exercise_cnt: set(), status_cnt: set()}
        self._snapshot: dict[str, Any] = {
            "connected": False,
            "base_url": self.base_url,
            "cse_base": self.cse_base,
            "ae_name": self.ae_name,
            "updated_at": "-",
            "error": "initializing",
            "cb": None,
            "ae": None,
            "containers": {},
            "sub": None,
            "latest": {},
            "history": {exercise_cnt: [], status_cnt: []},
            "last_new_cnt": None,
            "last_new_ri": None,
        }

    def _get(self, path: str, timeout: float = 2.0) -> dict | None:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={
                "Accept": "application/json",
                "X-M2M-Origin": self.origin,
                "X-M2M-RI": f"rb-{int(time.time() * 1000)}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        except Exception:
            raise

    def poll_once(self) -> None:
        ae_path = f"/{self.cse_base}/{self.ae_name}"
        ex_path = f"{ae_path}/{self.exercise_cnt}"
        st_path = f"{ae_path}/{self.status_cnt}"
        try:
            cb_res = self._get(f"/{self.cse_base}")
            ae_res = self._get(ae_path)
            ex_cnt = self._get(ex_path)
            st_cnt = self._get(st_path)
            sub_res = self._get(f"{ex_path}/{self.sub_rn}")
            ex_la = self._get(f"{ex_path}/la")
            st_la = self._get(f"{st_path}/la")
        except Exception as exc:
            with self._lock:
                self._snapshot["connected"] = False
                self._snapshot["error"] = str(exc)
                self._snapshot["updated_at"] = time.strftime("%H:%M:%S")
            return

        new_cnt = None
        new_ri = None
        latest_parsed: dict[str, Any] = {}
        for name, raw in ((self.exercise_cnt, ex_la), (self.status_cnt, st_la)):
            cin = (raw or {}).get("m2m:cin")
            if not cin:
                continue
            parsed_con = _parse_con(cin.get("con"))
            item = {
                "rn": cin.get("rn", ""),
                "ri": cin.get("ri", ""),
                "ct": cin.get("ct", ""),
                "con": parsed_con,
            }
            latest_parsed[name] = item
            ri = item["ri"]
            if ri and ri not in self._seen_ri[name]:
                self._seen_ri[name].add(ri)
                self._history[name].appendleft(item)
                new_cnt, new_ri = name, ri
                ts = time.strftime("%H:%M:%S")
                if name == self.exercise_cnt and isinstance(parsed_con, dict):
                    self._console_events.append(
                        f"{ts} [POST 201] /{self.cse_base}/{self.ae_name}/{name} "
                        f"ex={parsed_con.get('exercise')} ev={parsed_con.get('event_type')} "
                        f"valid={parsed_con.get('valid')} score={parsed_con.get('score')}"
                    )
                    self._console_events.append(
                        f"{ts} [MQTT PUB] /oneM2M/req/Mobius2/S{self.ae_name}/json ri={ri[:18]}"
                    )
                elif name == self.status_cnt and isinstance(parsed_con, dict):
                    self._console_events.append(
                        f"{ts} [POST 201] /{self.cse_base}/{self.ae_name}/{name} "
                        f"stage={parsed_con.get('stage')} {parsed_con.get('stage_progress')}/{parsed_con.get('stage_goal')} "
                        f"diff={parsed_con.get('difficulty', 'normal')}"
                    )

        containers = {}
        for name, raw in ((self.exercise_cnt, ex_cnt), (self.status_cnt, st_cnt)):
            c = (raw or {}).get("m2m:cnt")
            if c:
                containers[name] = {
                    "rn": c.get("rn", name),
                    "ri": c.get("ri", ""),
                    "cni": c.get("cni", c.get("st", 0)),
                    "cbs": c.get("cbs", 0),
                    "lt": c.get("lt", ""),
                }

        cb_obj = (cb_res or {}).get("m2m:cb")
        ae_obj = (ae_res or {}).get("m2m:ae")
        sub_obj = (sub_res or {}).get("m2m:sub")

        with self._lock:
            self._snapshot = {
                "connected": True,
                "base_url": self.base_url,
                "cse_base": self.cse_base,
                "ae_name": self.ae_name,
                "updated_at": time.strftime("%H:%M:%S"),
                "error": None,
                "cb": {"rn": cb_obj.get("rn"), "csi": cb_obj.get("csi")} if cb_obj else None,
                "ae": {"rn": ae_obj.get("rn"), "ri": ae_obj.get("ri"), "aei": ae_obj.get("aei")} if ae_obj else None,
                "containers": containers,
                "sub": {
                    "rn": sub_obj.get("rn"),
                    "ri": sub_obj.get("ri"),
                    "nu": sub_obj.get("nu", []),
                } if sub_obj else None,
                "latest": latest_parsed,
                "history": {k: list(v) for k, v in self._history.items()},
                "last_new_cnt": new_cnt or self._snapshot.get("last_new_cnt"),
                "last_new_ri": new_ri or self._snapshot.get("last_new_ri"),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._snapshot)

    def start(self) -> None:
        self.poll_once()
        threading.Thread(target=self._loop, name="mobius-poller", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_sec):
            self.poll_once()


_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>oneM2M Resource Browser</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%; height: 100%; overflow: hidden;
    background: #0b1220; color: #e2e8f0;
    font-family: "Malgun Gothic", "Segoe UI", Consolas, sans-serif;
    font-size: 12px;
  }
  .app { display: flex; flex-direction: column; height: 100vh; }
  .topbar {
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 10px; background: #131c31; border-bottom: 1px solid #26344d;
    font-size: 11px;
  }
  .target { color: #93c5fd; font-family: Consolas, monospace; font-weight: 700; }
  .pill {
    display: inline-flex; align-items: center; gap: 5px;
    padding: 2px 8px; border-radius: 999px; font-weight: 700; font-size: 11px;
  }
  .pill.ok { background: rgba(16, 185, 129, 0.16); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.4); }
  .pill.err { background: rgba(239, 68, 68, 0.18); color: #f87171; border: 1px solid rgba(248, 113, 113, 0.4); }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  .main { display: grid; grid-template-columns: 44% 56%; flex: 1; min-height: 0; }
  .tree-pane {
    border-right: 1px solid #26344d; padding: 8px 10px; overflow: hidden;
    background: #0f172a; display: flex; flex-direction: column; gap: 5px;
  }
  .pane-title {
    font-size: 11px; font-weight: 700; color: #94a3b8; text-transform: uppercase;
    letter-spacing: 0.4px; margin-bottom: 2px; display: flex; justify-content: space-between;
  }
  .node {
    display: flex; align-items: center; gap: 6px; padding: 3px 6px; border-radius: 4px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .node.active { background: rgba(56, 189, 248, 0.16); border: 1px solid rgba(56, 189, 248, 0.35); }
  .node.flash { animation: flashNew 0.9s ease-out; }
  @keyframes flashNew {
    0% { background: rgba(34, 197, 94, 0.45); }
    100% { background: transparent; }
  }
  .indent-1 { margin-left: 12px; }
  .indent-2 { margin-left: 24px; }
  .indent-3 { margin-left: 36px; font-size: 11px; color: #cbd5e1; }
  .tag {
    font-size: 10px; font-weight: 700; padding: 1px 5px; border-radius: 3px;
    font-family: Consolas, monospace; flex-shrink: 0;
  }
  .t-cb { background: #1e3a8a; color: #93c5fd; }
  .t-ae { background: #3b0764; color: #e9d5ff; }
  .t-cnt { background: #065f46; color: #6ee7b7; }
  .t-sub { background: #92400e; color: #fde68a; }
  .t-cin { background: #1e293b; color: #38bdf8; border: 1px solid #334155; }
  .meta { color: #64748b; font-size: 10px; margin-left: auto; font-family: Consolas, monospace; }
  .detail-pane {
    padding: 8px 10px; display: flex; flex-direction: column; gap: 6px; min-height: 0;
    background: #0b1220;
  }
  .cards { display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; }
  .card {
    background: #131c31; border: 1px solid #24324a; border-radius: 6px; padding: 4px 6px;
  }
  .card .k { font-size: 9.5px; color: #94a3b8; }
  .card .v { font-size: 11px; font-weight: 700; color: #f8fafc; margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .card .v.ok { color: #34d399; }
  .card .v.warn { color: #fbbf24; }
  .card .v.bad { color: #f87171; }
  .json-box {
    flex: 1; min-height: 0; display: flex; flex-direction: column; gap: 5px;
  }
  .json-panel {
    flex: 1; min-height: 0; background: #0f172a; border: 1px solid #24324a;
    border-radius: 6px; padding: 5px 7px; display: flex; flex-direction: column;
  }
  .json-head {
    display: flex; justify-content: space-between; gap: 6px; font-size: 9.5px; font-weight: 700;
    color: #38bdf8; margin-bottom: 2px; font-family: Consolas, monospace;
    white-space: nowrap; overflow: hidden;
  }
  .json-head span:last-child { color: #94a3b8; text-overflow: ellipsis; overflow: hidden; }
  pre {
    margin: 0; flex: 1; overflow: hidden; white-space: pre-wrap; word-break: break-all;
    font-family: Consolas, monospace; font-size: 9.5px; line-height: 1.22; color: #cbd5e1;
  }
</style>
</head>
<body>
<div class="app">
  <div class="topbar">
    <div class="target" id="target-url">http://127.0.0.1:7579/Mobius/SOPHIE_DEMO</div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="updated-at" style="color:#94a3b8;font-family:Consolas,monospace;">--:--:--</span>
      <span class="pill ok" id="conn-pill"><span class="dot"></span>LIVE</span>
    </div>
  </div>
  <div class="main">
    <div class="tree-pane">
      <div class="pane-title"><span>oneM2M Resource Tree</span><span id="cnt-summary">-</span></div>
      <div id="tree"></div>
    </div>
    <div class="detail-pane">
      <div class="cards">
        <div class="card"><div class="k">Stage / Exercise</div><div class="v" id="c-stage">-</div></div>
        <div class="card"><div class="k">Progress / Rewards</div><div class="v" id="c-prog">-</div></div>
        <div class="card"><div class="k">Latest /exercise</div><div class="v" id="c-ex">-</div></div>
      </div>
      <div class="json-box">
        <div class="json-panel">
          <div class="json-head"><span>/Mobius/SOPHIE_DEMO/exercise/la</span><span id="ex-ri">-</span></div>
          <pre id="ex-json">-</pre>
        </div>
        <div class="json-panel">
          <div class="json-head"><span>/Mobius/SOPHIE_DEMO/exercise_status/la</span><span id="st-ri">-</span></div>
          <pre id="st-json">-</pre>
        </div>
      </div>
    </div>
  </div>
</div>
<script>
let lastSeenEx = "";
let lastSeenSt = "";

function shortRi(ri) {
  if (!ri) return "";
  return ri.length > 18 ? ri.slice(0, 18) : ri;
}

function fmtCon(item) {
  if (!item) return "(empty)";
  return JSON.stringify(item.con, null, 2);
}

async function refresh() {
  try {
    const res = await fetch('/api/tree', { cache: 'no-store' });
    const d = await res.json();
    document.getElementById('target-url').textContent = `${d.base_url}/${d.cse_base}/${d.ae_name}`;
    document.getElementById('updated-at').textContent = d.updated_at || '-';

    const pill = document.getElementById('conn-pill');
    if (d.connected) {
      pill.className = 'pill ok';
      pill.innerHTML = '<span class="dot"></span>LIVE 1Hz';
    } else {
      pill.className = 'pill err';
      pill.innerHTML = '<span class="dot"></span>OFFLINE';
    }

    const exCnt = d.containers.exercise || {};
    const stCnt = d.containers.exercise_status || {};
    document.getElementById('cnt-summary').textContent =
      `ex:${exCnt.cni ?? 0} st:${stCnt.cni ?? 0}`;

    const exLa = d.latest.exercise;
    const stLa = d.latest.exercise_status;
    const isNewEx = exLa && exLa.ri && exLa.ri !== lastSeenEx;
    const isNewSt = stLa && stLa.ri && stLa.ri !== lastSeenSt;
    if (exLa && exLa.ri) lastSeenEx = exLa.ri;
    if (stLa && stLa.ri) lastSeenSt = stLa.ri;

    const exHist = (d.history.exercise || []).slice(0, 4);
    const stHist = (d.history.exercise_status || []).slice(0, 4);

    const rows = [];
    rows.push(`<div class="node"><span class="tag t-cb">CB</span><span>${d.cse_base}</span><span class="meta">${(d.cb && d.cb.csi) || ''}</span></div>`);
    rows.push(`<div class="node indent-1"><span class="tag t-ae">AE</span><span>${d.ae_name}</span><span class="meta">${(d.ae && d.ae.ri) || ''}</span></div>`);
    rows.push(`<div class="node indent-2 ${isNewEx ? 'active flash' : ''}"><span class="tag t-cnt">CNT</span><span>exercise</span><span class="meta">cni:${exCnt.cni ?? 0}</span></div>`);
    if (d.sub) {
      rows.push(`<div class="node indent-3"><span class="tag t-sub">SUB</span><span>${d.sub.rn}</span><span class="meta">mqtt</span></div>`);
    }
    exHist.forEach((it, idx) => {
      const c = typeof it.con === 'object' && it.con ? it.con : {};
      const label = `${c.exercise || '?'} ${c.event_type || ''} ${c.valid === false ? '✖' : '✔'}`;
      rows.push(`<div class="node indent-3 ${idx === 0 && isNewEx ? 'active flash' : ''}"><span class="tag t-cin">CIN</span><span>${label}</span><span class="meta">${shortRi(it.ri)}</span></div>`);
    });
    rows.push(`<div class="node indent-2 ${isNewSt ? 'active flash' : ''}"><span class="tag t-cnt">CNT</span><span>exercise_status</span><span class="meta">cni:${stCnt.cni ?? 0}</span></div>`);
    stHist.forEach((it, idx) => {
      const c = typeof it.con === 'object' && it.con ? it.con : {};
      const label = `${c.stage || '?'} (${c.stage_progress ?? 0}/${c.stage_goal ?? 0})`;
      rows.push(`<div class="node indent-3 ${idx === 0 && isNewSt ? 'active flash' : ''}"><span class="tag t-cin">CIN</span><span>${label}</span><span class="meta">${shortRi(it.ri)}</span></div>`);
    });
    document.getElementById('tree').innerHTML = rows.join('');

    const stCon = (stLa && typeof stLa.con === 'object') ? stLa.con : null;
    const exCon = (exLa && typeof exLa.con === 'object') ? exLa.con : null;
    const cStage = document.getElementById('c-stage');
    const cProg = document.getElementById('c-prog');
    const cEx = document.getElementById('c-ex');

    if (stCon) {
      cStage.textContent = `${stCon.stage} → ${stCon.expected_exercise} (${stCon.difficulty || 'normal'})`;
      cStage.className = 'v ok';
      const rw = stCon.rewards || {};
      cProg.textContent = `${stCon.stage_progress}/${stCon.stage_goal} · C:${rw.coal||0} I:${rw.iron||0} D:${rw.diamond||0}`;
    }
    if (exCon) {
      cEx.textContent = `${exCon.exercise} ${exCon.valid ? 'OK' : exCon.feedback_code} (${exCon.score}pt)`;
      cEx.className = 'v ' + (exCon.valid ? 'ok' : 'bad');
    }

    document.getElementById('ex-ri').textContent = exLa ? shortRi(exLa.ri) : '-';
    document.getElementById('st-ri').textContent = stLa ? shortRi(stLa.ri) : '-';
    document.getElementById('ex-json').textContent = fmtCon(exLa);
    document.getElementById('st-json').textContent = fmtCon(stLa);
  } catch (err) {
    console.error(err);
  }
}

refresh();
setInterval(refresh, 600);
</script>
</body>
</html>
"""


_CONSOLE_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>Mobius & Twin Console</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%; height: 100%; overflow: hidden;
    background: #090e17; color: #cbd5e1;
    font-family: Consolas, "Malgun Gothic", monospace; font-size: 11.5px;
  }
  .wrap { display: flex; flex-direction: column; height: 100vh; }
  .bar {
    display: flex; align-items: center; gap: 14px;
    padding: 5px 10px; background: #111927; border-bottom: 1px solid #24324a;
    font-size: 11px;
  }
  .badge {
    padding: 2px 7px; border-radius: 4px; font-weight: 700;
    background: rgba(16,185,129,0.16); color: #34d399; border: 1px solid rgba(52,211,153,0.4);
  }
  .badge.err { background: rgba(239,68,68,0.18); color: #f87171; border-color: rgba(248,113,113,0.4); }
  .grid { display: grid; grid-template-columns: 48% 52%; flex: 1; min-height: 0; }
  .col {
    padding: 7px 10px; display: flex; flex-direction: column; min-height: 0;
    border-right: 1px solid #1e293b;
  }
  .col:last-child { border-right: none; }
  .col-h {
    font-size: 10.5px; font-weight: 700; color: #38bdf8;
    margin-bottom: 5px; display: flex; justify-content: space-between;
  }
  .lines { flex: 1; overflow: hidden; display: flex; flex-direction: column; justify-content: flex-end; gap: 2px; }
  .line { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; line-height: 1.32; }
  .c-ok { color: #34d399; }
  .c-mqtt { color: #38bdf8; }
  .c-st { color: #c084fc; }
  .c-warn { color: #fbbf24; }
  .c-dim { color: #94a3b8; }
</style>
</head>
<body>
<div class="wrap">
  <div class="bar">
    <span class="badge" id="b-mobius">Mobius HTTP :7579 LIVE</span>
    <span class="badge">Mosquitto MQTT :1883 LIVE</span>
    <span class="badge">Spigot RCON :25575</span>
    <span id="c-meta" style="margin-left:auto;color:#94a3b8;">-</span>
  </div>
  <div class="grid">
    <div class="col">
      <div class="col-h"><span>Mobius Server Traffic (oneM2M HTTP / MQTT)</span><span id="cnt-info">-</span></div>
      <div class="lines" id="mobius-lines"></div>
    </div>
    <div class="col">
      <div class="col-h"><span>Digital Twin Controller (exercise_adventure_twin.log)</span><span>LIVE</span></div>
      <div class="lines" id="twin-lines"></div>
    </div>
  </div>
</div>
<script>
function clsFor(line) {
  if (line.includes('WARNING') || line.includes('실패') || line.includes('disconnected')) return 'c-warn';
  if (line.includes('[MQTT')) return 'c-mqtt';
  if (line.includes('[STATUS]') || line.includes('[SUB]')) return 'c-st';
  if (line.includes('[POST 201]') || line.includes('[EVENT]') || line.includes('connected')) return 'c-ok';
  return 'c-dim';
}
function renderLines(el, arr) {
  el.innerHTML = arr.map(s => `<div class="line ${clsFor(s)}">${s.replace(/</g,'&lt;')}</div>`).join('');
}
async function tick() {
  try {
    const r = await fetch('/api/console', { cache: 'no-store' });
    const d = await r.json();
    const b = document.getElementById('b-mobius');
    b.className = 'badge' + (d.connected ? '' : ' err');
    b.textContent = d.connected ? 'Mobius HTTP :7579 LIVE' : 'Mobius OFFLINE';
    document.getElementById('c-meta').textContent = `Updated ${d.updated_at}`;
    const ex = d.containers.exercise || {};
    const st = d.containers.exercise_status || {};
    document.getElementById('cnt-info').textContent = `ex:${ex.cni ?? 0} st:${st.cni ?? 0}`;
    renderLines(document.getElementById('mobius-lines'), d.mobius_events || []);
    renderLines(document.getElementById('twin-lines'), d.twin_logs || []);
  } catch (e) {}
}
tick();
setInterval(tick, 600);
</script>
</body>
</html>
"""


def make_server(host: str, port: int, poller: MobiusPoller) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/":
                body = _HTML.encode("utf-8")
                self._send(200, "text/html; charset=utf-8", body)
            elif path == "/api/tree":
                body = json.dumps(poller.snapshot(), ensure_ascii=False).encode("utf-8")
                self._send(200, "application/json; charset=utf-8", body)
            elif path == "/console":
                self._send(200, "text/html; charset=utf-8", _CONSOLE_HTML.encode("utf-8"))
            elif path == "/api/console":
                lines = []
                if _LOG_PATH.is_file():
                    try:
                        lines = _LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-16:]
                    except OSError:
                        lines = []
                snap = poller.snapshot()
                payload = {
                    "connected": snap.get("connected", False),
                    "updated_at": snap.get("updated_at", "-"),
                    "base_url": snap.get("base_url", ""),
                    "containers": snap.get("containers", {}),
                    "mobius_events": list(poller._console_events)[-16:],
                    "twin_logs": lines,
                }
                self._send(200, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            else:
                self._send(404, "text/plain; charset=utf-8", b"Not Found")

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    class _Server(ThreadingHTTPServer):
        daemon_threads = True

    return _Server((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="실시간 oneM2M Resource Browser 웹 UI")
    parser.add_argument("--config", default=str(_DEFAULT_CFG))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    mob = cfg["mobius"]
    poller = MobiusPoller(
        base_url=f"http://{mob['pc_host']}:{mob['http_port']}",
        cse_base=mob["cse_base"],
        ae_name=mob["ae_name"],
        origin=mob["origin"],
        exercise_cnt=mob["containers"]["exercise"],
        status_cnt=mob["containers"]["status"],
        sub_rn=cfg["subscription"]["rn"],
    )
    poller.start()
    server = make_server(args.host, args.port, poller)
    print(f"[ResourceBrowser] http://{args.host}:{args.port}/ (Mobius {poller.base_url})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
