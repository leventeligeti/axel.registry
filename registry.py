"""
Axel Agent Registry — pool manager + port registry

Indítás:
    uvicorn registry:app --host 0.0.0.0 --port 4000

Pool management (új):
    GET    /agent/{name}        ← get_or_spawn: ha fut: URL; ha nem: spawn+load → URL
    DELETE /agent/{name}        ← leállítja az agent process-t
    POST   /agent/{name}/reload ← kill + respawn (friss DB konfig)

Backward compat (megmarad):
    POST   /register            ← külső agent bejelentkezés (AXEL, REM)
    DELETE /register/{port}     ← kijelentkezés
    GET    /agents              ← összes agent (pool + external)
    GET    /discover?name=X     ← URL keresés
    GET    /health
"""
import logging
import os
import socket

from dotenv import load_dotenv
load_dotenv()
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

log = logging.getLogger("registry")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)

# ── Konfig ────────────────────────────────────────────────────────────────────

DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_NAME = os.environ.get("DB_NAME", "YOUR_DB_NAME")
DB_USER = os.environ.get("DB_USER", "axel")
DB_PASS = os.environ.get("DB_PASS", "axel")

AGENT_PY_DIR     = Path(os.environ.get("AGENT_PY_DIR", str(Path(__file__).parent / "agent")))
UVICORN_BIN      = str(Path(sys.executable).parent / "uvicorn")

PORT_RANGE_START = int(os.environ.get("PORT_RANGE_START", "4200"))
PORT_RANGE_END   = int(os.environ.get("PORT_RANGE_END",   "4299"))

HEALTH_INTERVAL  = int(os.environ.get("HEALTH_INTERVAL", "15"))
STALE_AFTER      = int(os.environ.get("STALE_AFTER",     "60"))
SPAWN_TIMEOUT    = int(os.environ.get("SPAWN_TIMEOUT",   "15"))

# ── State ─────────────────────────────────────────────────────────────────────

# Registry által kezelt process pool:
#   name → {port, pid, proc, url, spawned_at, last_used_at, busy, idle_timeout}
_pool: dict[str, dict] = {}

# Külsőleg regisztrált agentk (AXEL @ 8765, REM stb.):
#   port → {name, url, host, tools, model, registered_at, last_seen, alive}
_external: dict[int, dict] = {}

_lock = threading.Lock()

# ── DB ────────────────────────────────────────────────────────────────────────

def _db_conn():
    return psycopg2.connect(
        host=DB_HOST, port=DB_PORT,
        dbname=DB_NAME, user=DB_USER, password=DB_PASS,
    )


def _load_agent_config(name: str) -> dict:
    """Betölti az agent teljes konfigját DB-ből: system_prompt, tools, preamble, llm, env_vars."""
    c = _db_conn()
    cur = c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("SELECT * FROM axel_agent_config WHERE agent_name = %s", (name,))
    cfg = cur.fetchone()
    if not cfg:
        c.close()
        raise RuntimeError(f"Nincs axel_agent_config bejegyzés: {name}")

    cur.execute(
        "SELECT prompt_text FROM axel_system_prompts WHERE agent_name = %s AND active = true",
        (name,),
    )
    row = cur.fetchone()
    if not row:
        c.close()
        raise RuntimeError(f"Nincs aktív system prompt: {name}")
    system_prompt = row["prompt_text"]

    cur.execute(
        "SELECT prompt_text FROM axel_system_prompts WHERE agent_name = 'COMMON' AND active = true"
    )
    common_row = cur.fetchone()
    if common_row and common_row["prompt_text"]:
        system_prompt = common_row["prompt_text"] + "\n\n---\n\n" + system_prompt

    cur.execute(
        """SELECT at.tool_name, at.description, at.python_code, at.parameters
           FROM axel_agent_tools aat
           JOIN axel_tools at ON at.id = aat.tool_id
           WHERE aat.agent_name = %s AND aat.enabled = true
           ORDER BY at.tool_name""",
        (name,),
    )
    tools = [
        {
            "name":        r["tool_name"],
            "description": r["description"] or "",
            "parameters":  r["parameters"] or {"type": "object", "properties": {}},
            "code":        r["python_code"],
        }
        for r in cur.fetchall()
        if r["python_code"]
    ]
    c.close()

    if "{tools}" in system_prompt:
        lines = [f"- `{t['name']}` — {t['description'][:80]}" for t in tools]
        system_prompt = system_prompt.replace("{tools}", "\n".join(lines))

    return {
        "system_prompt":  system_prompt,
        "tools":          tools,
        "preamble":       cfg["preamble"] or "",
        "llm": {
            "url":         cfg["llm_url"],
            "model":       cfg["llm_model"],
            "api_key":     cfg["llm_api_key"],
            "temperature": float(cfg["llm_temp"]),
            "max_tokens":  int(cfg["llm_max_tokens"]),
        },
        "max_iterations": int(cfg["max_iterations"]),
        "idle_timeout":   int(cfg["idle_timeout"]),
        "env_vars":       cfg["env_vars"] or {},
    }


# ── Port management ───────────────────────────────────────────────────────────

def _is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _next_free_port() -> int:
    with _lock:
        used = {e["port"] for e in _pool.values()} | set(_external.keys())
    for port in range(PORT_RANGE_START, PORT_RANGE_END + 1):
        if port not in used and _is_port_free(port):
            return port
    raise RuntimeError(f"Nincs szabad port {PORT_RANGE_START}–{PORT_RANGE_END} között")


# ── Spawner ───────────────────────────────────────────────────────────────────

def _spawn_agent(name: str) -> str:
    """
    Spawn + load egy agent process-t. Visszaadja az URL-t.
    Lock nélkül hívandó (httpx hívásokat tartalmaz).
    """
    log.info("[POOL] Spawning %s ...", name)

    cfg  = _load_agent_config(name)
    port = _next_free_port()
    url  = f"http://127.0.0.1:{port}"

    spawn_env = {**os.environ, **{k: str(v) for k, v in cfg["env_vars"].items()}}

    log_dir = Path("/opt/tools/servers/axel-group/axel-registry/logs/agents")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(log_dir / f"{name}.log", "a")

    proc = subprocess.Popen(
        [UVICORN_BIN, "agent:app", "--host", "0.0.0.0", "--port", str(port),
         "--log-level", "info"],
        cwd=str(AGENT_PY_DIR),
        env=spawn_env,
        stdout=log_file,
        stderr=log_file,
    )

    deadline = time.time() + SPAWN_TIMEOUT
    while time.time() < deadline:
        time.sleep(0.5)
        try:
            if httpx.get(f"{url}/health", timeout=2).status_code == 200:
                break
        except Exception:
            pass
    else:
        proc.kill()
        raise RuntimeError(f"{name} nem indult el {SPAWN_TIMEOUT}mp alatt (port {port})")

    try:
        r = httpx.post(f"{url}/api/load", json={
            "name":           name,
            "system_prompt":  cfg["system_prompt"],
            "llm":            cfg["llm"],
            "tools":          cfg["tools"],
            "preamble":       cfg["preamble"],
            "max_iterations": cfg["max_iterations"],
        }, timeout=30)
        result = r.json()
    except Exception as e:
        proc.kill()
        raise RuntimeError(f"{name} load hiba: {e}")

    if not result.get("ok"):
        proc.kill()
        raise RuntimeError(f"{name} load sikertelen: {result}")

    loaded = result.get("tools_loaded", [])
    errors = result.get("errors", [])
    log.info("[POOL] %s kész — port %d, %d tool, %d hiba", name, port, len(loaded), len(errors))
    if errors:
        log.warning("[POOL] %s load hibák: %s", name, errors[:3])

    now = time.time()
    with _lock:
        _pool[name] = {
            "port":         port,
            "pid":          proc.pid,
            "proc":         proc,
            "url":          url,
            "spawned_at":   now,
            "last_used_at": now,
            "busy":         False,
            "idle_timeout": cfg["idle_timeout"],
        }

    return url


def _kill_agent(name: str, reason: str = "manual"):
    with _lock:
        entry = _pool.pop(name, None)
    if not entry:
        return
    try:
        entry["proc"].kill()
        entry["proc"].wait(timeout=5)
    except Exception as e:
        log.warning("[POOL] Kill hiba (%s): %s", name, e)
    log.info("[POOL] %s leállítva (ok: %s, port: %d)", name, reason, entry["port"])


# ── Monitor loop ──────────────────────────────────────────────────────────────

def _monitor_loop():
    """Háttérszál: health check, idle kill, crash detect."""
    while True:
        time.sleep(HEALTH_INTERVAL)

        with _lock:
            pool_items = list(_pool.items())

        for name, entry in pool_items:
            if entry["proc"].poll() is not None:
                log.warning("[MONITOR] %s process meghalt — pool-ból kivesszük", name)
                with _lock:
                    _pool.pop(name, None)
                continue

            try:
                r = httpx.get(f"{entry['url']}/api/whoami", timeout=4)
                r.raise_for_status()
                busy = r.json().get("busy", False)
                with _lock:
                    if name in _pool:
                        if busy:
                            _pool[name]["last_used_at"] = time.time()
                        _pool[name]["busy"] = busy
            except Exception:
                log.warning("[MONITOR] %s nem válaszol", name)
                continue

            idle_sec = entry["idle_timeout"] * 60
            if idle_sec > 0:
                idle = time.time() - entry["last_used_at"]
                if idle > idle_sec and not entry.get("busy"):
                    log.info("[MONITOR] %s idle %.0f perc — leállítjuk", name, idle / 60)
                    _kill_agent(name, reason="idle")

        with _lock:
            ext_ports = list(_external.keys())

        for port in ext_ports:
            with _lock:
                entry = _external.get(port)
            if not entry:
                continue
            try:
                r = httpx.get(f"{entry['url']}/api/whoami", timeout=4)
                r.raise_for_status()
                with _lock:
                    if port in _external:
                        _external[port]["last_seen"] = time.time()
                        _external[port]["alive"]     = True
            except Exception:
                age = time.time() - entry["last_seen"]
                if age > STALE_AFTER:
                    with _lock:
                        if port in _external:
                            _external[port]["alive"] = False
                    log.warning("[MONITOR] external %s @ %d — stale", entry["name"], port)


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="Axel Agent Registry")


@app.on_event("startup")
def startup():
    t = threading.Thread(target=_monitor_loop, daemon=True, name="monitor")
    t.start()
    log.info("Registry indult — pool manager aktív, health interval: %ds", HEALTH_INTERVAL)


# ── Pool endpoints ─────────────────────────────────────────────────────────────

@app.get("/agent/{name}")
def get_agent(name: str):
    """Get-or-spawn: ha fut visszaadja URL-t, ha nem: spawn+load → URL."""
    n = name.upper()

    with _lock:
        entry = _pool.get(n)

    if entry and entry["proc"].poll() is None:
        with _lock:
            if n in _pool:
                _pool[n]["last_used_at"] = time.time()
        return {"name": n, "url": entry["url"], "port": entry["port"], "spawned": False}

    if entry:
        log.warning("[POOL] %s process halott — respawn", n)
        with _lock:
            _pool.pop(n, None)

    try:
        url = _spawn_agent(n)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))

    with _lock:
        port = _pool[n]["port"]

    return {"name": n, "url": url, "port": port, "spawned": True}


@app.delete("/agent/{name}")
def stop_agent(name: str):
    n = name.upper()
    with _lock:
        exists = n in _pool
    if not exists:
        raise HTTPException(status_code=404, detail=f"Nem fut: {n}")
    _kill_agent(n, reason="api_request")
    return {"ok": True, "stopped": n}


@app.post("/agent/{name}/reload")
def reload_agent(name: str):
    n = name.upper()
    _kill_agent(n, reason="reload")
    try:
        url = _spawn_agent(n)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))
    with _lock:
        port = _pool[n]["port"]
    return {"ok": True, "name": n, "url": url, "port": port}


# ── Backward compat endpoints ──────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    port: int
    host: str = "localhost"


@app.get("/health")
def health():
    with _lock:
        pool_count = len(_pool)
        ext_alive  = sum(1 for e in _external.values() if e.get("alive"))
    return {"ok": True, "pool": pool_count, "external": ext_alive}


@app.post("/register", status_code=201)
def register(req: RegisterRequest):
    """Külső agent (AXEL, REM) bejelentkezés."""
    url = f"http://{req.host}:{req.port}"
    try:
        r = httpx.get(f"{url}/api/whoami", timeout=5)
        r.raise_for_status()
        info = r.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Agent nem elérhető ({url}): {e}")

    if not info.get("loaded"):
        raise HTTPException(status_code=409, detail=f"Agent betöltetlen ({url})")

    name = info["name"]
    with _lock:
        _external[req.port] = {
            "name":          name,
            "url":           url,
            "host":          req.host,
            "port":          req.port,
            "tools":         info.get("tools", []),
            "model":         info.get("model"),
            "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "last_seen":     time.time(),
            "alive":         True,
        }
    log.info("[EXTERNAL] %s @ %s regisztrálva", name, url)
    return {"ok": True, "name": name, "url": url}


@app.delete("/register/{port}")
def unregister(port: int):
    with _lock:
        entry = _external.pop(port, None)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Port {port} nem ismert")
    log.info("[EXTERNAL] %s @ %d kijelentkezve", entry["name"], port)
    return {"ok": True, "removed": entry["name"]}


@app.get("/agents")
def list_agents():
    """Összes agent: pool (managed) + external."""
    now = time.time()
    result = []
    with _lock:
        for name, e in _pool.items():
            result.append({
                "name":     name,
                "url":      e["url"],
                "managed":  True,
                "alive":    e["proc"].poll() is None,
                "busy":     e["busy"],
                "idle_min": round((now - e["last_used_at"]) / 60, 1),
            })
        for e in _external.values():
            result.append({
                "name":     e["name"],
                "url":      e["url"],
                "managed":  False,
                "alive":    e.get("alive", False),
                "busy":     None,
                "idle_min": None,
            })
    return {"count": len(result), "agents": result}


@app.get("/discover")
def discover(name: str):
    """Visszaadja az első élő agent URL-jét (pool + external)."""
    n = name.upper()

    with _lock:
        entry = _pool.get(n)
    if entry and entry["proc"].poll() is None:
        return {"name": n, "url": entry["url"]}

    with _lock:
        matches = [e for e in _external.values() if e["name"] == n and e.get("alive")]
    if matches:
        return {"name": n, "url": matches[0]["url"]}

    raise HTTPException(status_code=404, detail=f"Nincs élő agent: {n}")
