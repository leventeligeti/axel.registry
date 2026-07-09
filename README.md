# axel.registry

**[EN]** Lazy-spawn agent pool manager for multi-agent AI systems. Manages agent processes on demand — spawns, loads, health-checks, and idles them out automatically.

**[HU]** Lazy-spawn pool manager többágenses AI rendszerekhez. Igény szerint indítja, tölti be, ellenőrzi és állítja le az agent process-eket.

---

## Architecture / Architektúra

```
GET /agent/{name}
      │
      ├─ agent running → return URL
      └─ agent not running → spawn uvicorn → POST /api/load (from DB) → URL

Monitor loop (15s)
  ├─ health check all pool agents
  ├─ crash detect → remove from pool
  └─ idle timeout → kill (config: axel_agent_config.idle_timeout)
```

**[EN]** The registry runs as a single process (or systemd service). Pool-managed agents are launched as child processes (uvicorn), loaded from a PostgreSQL database, and automatically killed after an idle period. External agents can register/unregister via the backward-compat endpoints.

**[HU]** A registry egyetlen process-ként (vagy systemd service-ként) fut. A pool-kezelt agenteket child process-ként (uvicorn) indítja, PostgreSQL DB-ből tölti be, és az idle timeout lejártával automatikusan leállítja. Külső agentk a backward-compat endpointokon regisztrálhatnak.

---

## Repository structure / Repo struktúra

```
registry/
  registry.py          — pool manager, FastAPI app (port 4000)
agent/
  agent.py             — agent skeleton worker (uvicorn, /api/load, /api/run)
  load.py              — package-based CLI loader
  load_from_db.py      — DB-based CLI loader with per-agent preambles
deploy/
  systemd/
    axel-registry.service   — systemd unit template
  env/
    axel-agent-*.env.template
  setup.sh             — first-time install (venv, dirs, systemd)
  reload.sh            — reload a running agent from DB
migrations/
  001_task_agent_routing.sql
requirements.txt
```

---

## API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/agent/{name}` | Get-or-spawn: returns URL, spawns if not running |
| `DELETE` | `/agent/{name}` | Stop a pool-managed agent |
| `POST` | `/agent/{name}/reload` | Kill + respawn (picks up fresh DB config) |
| `GET` | `/agents` | List all agents (pool + external) |
| `GET` | `/discover?name=X` | Find first live agent by name |
| `GET` | `/health` | Health check |
| `POST` | `/register` | External agent self-registration |
| `DELETE` | `/register/{port}` | External agent unregister |

---

## Database / Adatbázis

**[EN]** Agent configuration is stored in a PostgreSQL database. Required tables:

**[HU]** Az agent konfiguráció PostgreSQL adatbázisban tárolódik. Szükséges táblák:

| Table | Purpose |
|-------|---------|
| `axel_agent_config` | LLM config, preamble, idle timeout, env_vars per agent |
| `axel_system_prompts` | System prompt (agent-specific + COMMON prefix) |
| `axel_tools` | Tool definitions (Python code + JSON schema) |
| `axel_agent_tools` | Agent ↔ tool assignment with `enabled` flag |

---

## Port range / Port tartomány

**[EN]** Pool-managed agents get a dynamic port from `4200–4299`. The registry itself runs on port `4000`. Both ranges are configurable.

**[HU]** A pool-kezelt agentk `4200–4299` közötti dinamikus portot kapnak. Maga a registry a `4000`-es porton fut. Mindkét tartomány konfigurálható.

---

## Setup / Telepítés

```bash
# First-time setup: creates venv, directories, installs systemd unit
bash deploy/setup.sh

# Start
systemctl --user start axel-registry

# Health check
curl http://localhost:4000/health
curl http://localhost:4000/agents
```

**[EN]** Environment variables required (see `deploy/env/*.env.template`):

**[HU]** Szükséges környezeti változók (lásd `deploy/env/*.env.template`):

```
DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASS
```

---

## Agent skeleton / Agent skeleton

**[EN]** `agent/agent.py` is a generic FastAPI worker. It starts empty and receives its identity, system prompt, LLM config, and tools via `POST /api/load`. The registry calls this automatically after spawning. Tools are Python code snippets executed in a shared preamble namespace — no file system access required.

**[HU]** Az `agent/agent.py` egy generikus FastAPI worker. Üresen indul, az identitását, system promptját, LLM konfigját és tool-jait a `POST /api/load` híváson keresztül kapja. Ezt a registry automatikusan meghívja a spawn után. A toolok Python kódtöredékek, amelyek egy közös preamble namespace-ben futnak — nincs szükség fájlrendszer-hozzáférésre.

```
POST /api/load   → load agent package (identity, system prompt, tools)
POST /api/run    → run task (sync or async callback)
GET  /api/whoami → status, tool list
GET  /api/status → detailed state
GET  /health     → liveness check
```

---

## Requirements / Követelmények

- Python 3.10+
- PostgreSQL 14+ (with `axel_agent_config`, `axel_system_prompts`, `axel_tools` tables)
- See `requirements.txt` for Python dependencies
