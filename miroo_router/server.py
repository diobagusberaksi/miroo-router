"""
Miroo Router — server + dashboard v2
CRUD providers via REST + web UI + systemd-ready.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Union

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from miroo_router.core import MirooRouter, ProviderConfig, ModelConfig, RouterConfig

LOG_FMT = "%(asctime)s %(levelname)s %(name)s %(message)s"
CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"
router: MirooRouter | None = None
logger = logging.getLogger("miroo_router")

# ── request models ──
class ProviderCreate(BaseModel):
    name: str
    base_url: str
    api_key: Union[str, list[str]]
    weight: int = 100
    timeout: int = 60
    credit_check: bool = False
    models: list[dict]

class ProviderUpdate(BaseModel):
    base_url: str | None = None
    api_key: Union[str, list[str], None] = None
    weight: int | None = None
    timeout: int | None = None
    credit_check: bool | None = None
    models: list[dict] | None = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global router
    cfg = RouterConfig.from_yaml(CONFIG_PATH)
    logging.basicConfig(level=getattr(logging, cfg.settings.log_level.upper(), logging.INFO), format=LOG_FMT)
    router = MirooRouter(cfg)
    await router.start_queue_worker()
    logger.info("Miroo Router v2 start — %d providers", len(cfg.providers))

    async def _health_loop():
        while True:
            await asyncio.sleep(cfg.settings.health_check_interval)
            await router.health_check_all()

    task = asyncio.create_task(_health_loop())
    await router.health_check_all()

    yield

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await router.stop_queue_worker()
    logger.info("Miroo Router shutdown")


app = FastAPI(title="Miroo Router", version="3.0", lifespan=lifespan)

# ── helpers ──
async def _sse_proxy(stream: AsyncIterator[str]) -> AsyncIterator[str]:
    async for chunk in stream:
        if chunk:
            yield chunk

# ── API: models ──
@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": router.list_all_models()}

# ── API: chat completions ──
@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    stream = body.get("stream", False)
    preferred = body.get("model")
    try:
        if stream:
            gen = await router.chat(body, stream=True, preferred_alias=preferred)
            return StreamingResponse(
                _sse_proxy(gen),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache"},
            )
        else:
            resp = await router.chat(body, stream=False, preferred_alias=preferred)
            return resp
    except Exception as exc:
        logger.error("Chat error: %s", exc)
        return Response(
            content=json.dumps({"error": {"message": str(exc), "type": "router_error"}}),
            status_code=503,
            media_type="application/json",
        )

# ── API: embeddings ──
@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    for state in router.providers.values():
        if not state.healthy or not state.circuit.tick(router.cfg.settings.circuit_halfopen_after):
            continue
        url = f"{state.cfg.base_url.rstrip('/')}/embeddings"
        headers = {"Authorization": f"Bearer {state.cfg.api_key}", "Content-Type": "application/json"}
        import httpx
        async with httpx.AsyncClient(timeout=state.cfg.timeout) as client:
            r = await client.post(url, headers=headers, json=body)
            return Response(content=r.text, status_code=r.status_code, media_type="application/json")
    return Response(content=json.dumps({"error": "No healthy provider"}), status_code=503, media_type="application/json")

# ── CRUD providers ──
@app.get("/api/providers")
def api_providers():
    return {
        name: {
            "name": s.cfg.name,
            "base_url": s.cfg.base_url,
            "keys": len(s.cfg.all_keys()),
            "banned": s.rotator.banned_count,
            "weight": s.cfg.weight,
            "timeout": s.cfg.timeout,
            "auto_discover": s.cfg.auto_discover,
            "credit_check": s.cfg.credit_check,
            "models": [{"name": m.name, "alias": m.alias, "rpm": m.rpm, "tpm": m.tpm} for m in s.cfg.models],
            "discovered": len(s.discovered_models),
            "healthy": s.healthy,
            "circuit": s.circuit.state.value,
            "latency": round(s.last_latency, 3),
            "score": round(s.score, 3),
        }
        for name, s in router.providers.items()
    }

@app.post("/api/providers")
async def create_provider(data: ProviderCreate):
    if data.name in router.providers:
        return Response(content=json.dumps({"error": "Provider exists"}), status_code=409, media_type="application/json")
    models = [ModelConfig.model_validate(m) for m in data.models]
    cfg_prov = ProviderConfig(
        name=data.name, base_url=data.base_url, api_key=data.api_key,
        weight=data.weight, timeout=data.timeout, credit_check=data.credit_check,
        models=models,
    )
    router.providers[data.name] = router.__class__(router.cfg).providers.get(data.name) or router.__class__(RouterConfig(providers=[cfg_prov], settings=router.cfg.settings)).providers[data.name]
    # simpler: rebuild router
    router.cfg.providers.append(cfg_prov)
    await _save_and_reload()
    return {"ok": True, "name": data.name}

@app.patch("/api/providers/{name}")
async def update_provider(name: str, data: ProviderUpdate):
    if name not in router.providers:
        return Response(content=json.dumps({"error": "Not found"}), status_code=404, media_type="application/json")
    prov = router.providers[name].cfg
    if data.base_url is not None:
        prov.base_url = data.base_url
    if data.api_key is not None:
        prov.api_key = data.api_key
    if data.weight is not None:
        prov.weight = data.weight
    if data.timeout is not None:
        prov.timeout = data.timeout
    if data.credit_check is not None:
        prov.credit_check = data.credit_check
    if data.models is not None:
        prov.models = [ModelConfig.model_validate(m) for m in data.models]
    await _save_and_reload()
    return {"ok": True}

@app.delete("/api/providers/{name}")
async def delete_provider(name: str):
    if name not in router.providers:
        return Response(content=json.dumps({"error": "Not found"}), status_code=404, media_type="application/json")
    router.cfg.providers = [p for p in router.cfg.providers if p.name != name]
    del router.providers[name]
    await _save_and_reload()
    return {"ok": True, "deleted": name}

async def _save_and_reload():
    router.cfg.to_yaml(CONFIG_PATH)
    # rebuild alias map
    router.alias_map.clear()
    for p in router.cfg.providers:
        for m in p.models:
            alias = m.alias or m.name
            router.alias_map.setdefault(alias, []).append(p.name)
    # re-check
    await router.health_check_all()

@app.post("/api/reload")
async def reload():
    global router
    cfg = RouterConfig.from_yaml(CONFIG_PATH)
    router = MirooRouter(cfg)
    await router.start_queue_worker()
    await router.health_check_all()
    return {"ok": True, "providers": list(router.providers.keys())}

# ── stats ──
@app.get("/api/stats")
def api_stats():
    return router.stats()

@app.get("/api/config")
def api_config():
    return Response(content=open(CONFIG_PATH).read(), media_type="text/yaml")

# ── Dashboard (inline editor) ──
DASH_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Miroo Router</title>
<style>
  :root{--bg:#0b0c10;--card:#1f2833;--border:#45a29e;--accent:#66fcf1;--good:#21a179;--bad:#c0392b;--text:#c5c6c7}
  *{box-sizing:border-box}
  body{font-family:system-ui;background:var(--bg);color:var(--text);padding:20px;line-height:1.45}
  h1{color:var(--accent);margin:0} h2{color:var(--border);margin-top:24px}
  table{width:100%;border-collapse:collapse;margin-top:10px;font-size:13px}
  th,td{border:1px solid var(--border);padding:8px}
  th{background:var(--card)}
  .badge{padding:3px 10px;border-radius:12px;font-size:12px;font-weight:700}
  .ok{background:var(--good)} .bad{background:var(--bad)} .warn{background:#f39c12}
  .lat{color:var(--accent);font-weight:700}
  .btn{background:var(--border);color:#fff;border:0;padding:6px 14px;border-radius:6px;cursor:pointer;margin-right:6px}
  .btn:hover{background:var(--accent);color:#000}
  input,select,textarea{background:var(--card);color:var(--text);border:1px solid var(--border);padding:6px;border-radius:4px;width:100%;font-family:inherit}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .modal{position:fixed;inset:0;background:rgba(0,0,0,.7);display:none;justify-content:center;align-items:center}
  .modal.on{display:flex}
  .modal>div{background:var(--card);padding:20px;border-radius:8px;width:600px;max-width:92vw;max-height:92vh;overflow:auto;border:1px solid var(--border)}
  .mono{font-family:monospace;font-size:12px}
  .small{font-size:12px;color:#888}
  #toast{position:fixed;bottom:20px;right:20px;background:var(--good);color:#fff;padding:10px 16px;border-radius:6px;display:none}
</style>
</head>
<body>
<h1>🔗 Miroo Router</h1>
<p class="small">Local AI Gateway — auto failover, circuit breaker, adaptive retry, multi-key</p>

<h2>Providers <button class="btn" onclick="openAdd()">+ Add Provider</button></h2>
<table id="ptable">
  <tr><th>Name</th><th>Status</th><th>Circuit</th><th>Latency</th><th>Keys</th><th>Ban</th><th>Fixed</th><th>Discov</th><th>Models</th><th>Actions</th></tr>
</table>

<h2>System Stats</h2>
<pre id="stats" class="mono"></pre>

<!-- Add/Edit Modal -->
<div class="modal" id="modal">
<div>
  <h3 id="mtitle">Add Provider</h3>
  <div class="grid">
    <div>Name<br><input id="m_name" placeholder="openrouter"></div>
    <div>Base URL<br><input id="m_url" placeholder="https://api.openai.com/v1"></div>
  </div>
  <div>
    API Keys (1 per line untuk multi-key rotator)<br>
    <textarea id="m_keys" rows="4" placeholder="sk-or-key1...\nsk-or-key2...\nsk-or-key3..."></textarea>
  </div>
  <div class="grid">
    <div>Weight<br><input id="m_weight" type="number" value="100"></div>
    <div>Timeout (sec)<br><input id="m_timeout" type="number" value="60"></div>
    <div>Credit Check<br><select id="m_credit"><option value="false">No</option><option value="true">Yes</option></select></div>
    <div>Auto Discover<br><select id="m_discover"><option value="true" selected>Yes</option><option value="false">No</option></select></div>
  </div>
  <p>Models (JSON array):</p>
  <textarea id="m_models" rows="4">[{&quot;name&quot;:&quot;gpt-4o&quot;,&quot;alias&quot;:&quot;gpt4o&quot;,&quot;rpm&quot;:20,&quot;tpm&quot;:100000}]</textarea>
  <br><br>
  <button class="btn" onclick="saveProv()">Save</button>
  <button class="btn" onclick="closeModal()">Cancel</button>
</div>
</div>

<div id="toast"></div>

<script>
let provs={};
async function load(){
  const r=await fetch('/api/providers'); provs=await r.json();
  const t=document.getElementById('ptable');
  t.innerHTML='<tr><th>Name</th><th>Status</th><th>Circuit</th><th>Latency</th><th>Keys</th><th>Ban</th><th>Fixed</th><th>Discov</th><th>Models</th><th>Actions</th></tr>';
  for(const [k,v] of Object.entries(provs)){
    const healthy=v.healthy?'<span class="badge ok">UP</span>':'<span class="badge bad">DOWN</span>';
    let circ=v.circuit;
    let circBadge=circ==='closed'?'<span class="badge ok">CLOSED</span>':circ==='open'?'<span class="badge bad">OPEN</span>':'<span class="badge warn">HALF</span>';
    const models=v.models.map(m=>m.alias||m.name).join(', ');
    const row=document.createElement('tr');
    row.innerHTML=`<td><b>${k}</b></td><td>${healthy}</td><td>${circBadge}</td><td class="lat">${v.latency}s</td><td>${v.keys}</td><td>${v.banned}</td><td>${v.models.length}</td><td>${v.discovered}</td><td>${models}</td><td><button class="btn" onclick="editProv('${k}')">Edit</button><button class="btn" onclick="delProv('${k}')">Del</button></td>`;
    t.appendChild(row);
  }
  const sr=await fetch('/api/stats');
  document.getElementById('stats').textContent=JSON.stringify(await sr.json(),null,2);
}
function toast(msg){const t=document.getElementById('toast');t.textContent=msg;t.style.display='block';setTimeout(()=>t.style.display='none',3000);}
function openAdd(){document.getElementById('mtitle').textContent='Add Provider';document.getElementById('m_name').value='';document.getElementById('m_url').value='';document.getElementById('m_keys').value='';document.getElementById('m_weight').value=100;document.getElementById('m_timeout').value=60;document.getElementById('m_credit').value='false';document.getElementById('m_discover').value='true';document.getElementById('m_models').value='[{"name":"gpt-4o","alias":"gpt4o","rpm":20,"tpm":100000}]';document.getElementById('modal').classList.add('on');}
function closeModal(){document.getElementById('modal').classList.remove('on');}
function editProv(name){const v=provs[name];document.getElementById('mtitle').textContent='Edit '+name;document.getElementById('m_name').value=name;document.getElementById('m_url').value=v.base_url;document.getElementById('m_keys').value='';document.getElementById('m_weight').value=v.weight;document.getElementById('m_timeout').value=v.timeout;document.getElementById('m_credit').value=v.credit_check?'true':'false';document.getElementById('m_discover').value=v.auto_discover?'true':'false';document.getElementById('m_models').value=JSON.stringify(v.models,null,2);document.getElementById('modal').classList.add('on');}
async function saveProv(){
  const name=document.getElementById('m_name').value;
  const rawKeys=document.getElementById('m_keys').value.trim().split(/\n+/).filter(x=>x.trim());
  const apiKey=rawKeys.length===1?rawKeys[0]:rawKeys.length>1?rawKeys:'';
  const body={name,base_url:document.getElementById('m_url').value,api_key:apiKey,weight:+document.getElementById('m_weight').value,timeout:+document.getElementById('m_timeout').value,credit_check:document.getElementById('m_credit').value==='true',auto_discover:document.getElementById('m_discover').value==='true',models:JSON.parse(document.getElementById('m_models').value)};
  const exists=name in provs;
  const r=await fetch(exists?`/api/providers/${name}`:'/api/providers',{method:exists?'PATCH':'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(r.ok){toast('Saved!');closeModal();load();}else{toast('Error: '+(await r.json()).error);}
}
async function delProv(name){if(!confirm('Delete '+name+'?'))return;const r=await fetch(`/api/providers/${name}`,{method:'DELETE'});if(r.ok){toast('Deleted');load();}else{toast('Error');}}
load();
setInterval(load,8000);
</script>
</body>
</html>"""

@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASH_HTML
