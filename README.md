# axel.registry

**[EN]** Lazy-spawn agent pool manager for the Axel Group AI agent system. Manages agent processes on demand — spawns, loads, health-checks, and idles them out automatically.

**[HU]** Az Axel Group AI agent rendszer lazy-spawn pool managere. Igény szerint indítja, tölti be, ellenőrzi és állítja le az agent process-eket.

---

## Architecture / Architektúra

```
GET /agent/{name}
      │
      ├─ agent fut → visszaadja URL-t
      └─ agent nem fut → spawn uvicorn → POST /api/load (DB-ből) → URL

Monitor loop (15s)
  ├─ health check minden pool-beli agentre
  ├─ crash detect → pool-ból kiveszi
  └─ idle timeout → kill (konfiguráció: axel_agent_config.idle_timeout)
```

**[EN]** The registry runs as a single systemd service. Pool-managed agents are launched as child processes (uvicorn), loaded from the database (`axel_agent_config`, `axel_system_prompts`, `axel_tools`), and automatically killed after an idle period. External agents (e.g. AXEL itself) can register/unregister via the backward-compat endpoints.

**[HU]** A registry egyetlen systemd service-ként fut. A pool-kezelt agenteket child process-ként (uvicorn) indítja, DB-ből tölti be (`axel_agent_config`, `axel_system_prompts`, `axel_tools`), és az idle timeout lejártával automatikusan leállítja. Külső agentk (pl. maga az AXEL) a backward-compat endpointokon regisztrálhatnak.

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
    axel-registry.service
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

**[EN]** Agent configuration is stored in `YOUR_DB_NAME`:

**[HU]** Az agent konfiguráció az `YOUR_DB_NAME` DB-ben van:

| Table | Purpose |
|-------|---------|
| `axel_agent_config` | LLM config, preamble, idle timeout, env_vars per agent |
| `axel_system_prompts` | System prompt (agent-specific + COMMON prefix) |
| `axel_tools` | Tool definitions (Python code + JSON schema) |
| `axel_agent_tools` | Agent ↔ tool assignment with `enabled` flag |

---

## Port range / Port tartomány

**[EN]** Pool-managed agents get a dynamic port from `4200–4299`. The registry itself runs on port `4000`.

**[HU]** A pool-kezelt agentk `4200–4299` közötti dinamikus portot kapnak. Maga a registry a `4000`-es porton fut.

---

## Deploy

**[EN]** Deployment is automatic via crontab (`*/2 * * * *`):

**[HU]** A deploy automatikus, crontab (`*/2 * * * *`) vezérli:

```
git push origin develop
  → deploy-all.sh detects change in axel.registry or axel.shared
  → pip install -r requirements.txt
  → pip install -e axel.shared
  → systemctl --user restart axel-registry
```

Deploy log: `/opt/tools/servers/axel-group/axel-registry/deploy.log`  
Runtime log: `/opt/tools/servers/axel-group/axel-registry/logs/registry.log`  
Agent logs: `/opt/tools/servers/axel-group/axel-registry/logs/agents/{NAME}.log`

### First-time setup / Első telepítés

```bash
bash deploy/setup.sh
```

---

## Agent skeleton / Agent skeleton

**[EN]** `agent/agent.py` is a generic FastAPI worker. It starts empty and receives its identity, system prompt, LLM config, and tools via `POST /api/load`. The registry calls this automatically after spawning. Tools are Python code snippets executed in a shared preamble namespace — no file system access required.

**[HU]** Az `agent/agent.py` egy generikus FastAPI worker. Üresen indul, az identitását, system promptját, LLM konfigját és toolait a `POST /api/load` híváson keresztül kapja. Ezt a registry automatikusan meghívja a spawn után. A toolok Python kódtöredékek, amelyek egy közös preamble namespace-ben futnak — nincs szükség fájlrendszer-hozzáférésre.

```
POST /api/load   → betölti az agent csomagot
POST /api/run    → task futtatás (sync vagy async callback)
GET  /api/whoami → státusz, tool lista
GET  /api/status → részletes állapot
GET  /health     → liveness check
```

---

## Server / Szerver

**[EN]** Runs on `zagyva.local` (192.168.0.50) as a user systemd service.

**[HU]** `zagyva.local` (192.168.0.50) gépen fut, user systemd service-ként.

```bash
systemctl --user status axel-registry
curl http://localhost:4000/health
curl http://localhost:4000/agents
```
