"""
DB-alapú agent betöltő.

Lekéri a system promptot és a toolokat a DB-ből, majd POST-olja a skeleton agentnek.
Opcionálisan regisztrálja a registry-ben is.

Használat:
    python load_from_db.py ATLAS 4111
    python load_from_db.py FORGE 4110 --registry http://localhost:4000
    python load_from_db.py ATLAS 4111 --registry http://localhost:4000 --db-host 127.0.0.1

A PREAMBLE biztosítja hogy a DB tool kódok hozzáférjenek:
    config, models, log, httpx, subprocess, re, os, psycopg2,
    _result_conn(), _ensure_result_table()
"""
import argparse
import os
import sys

import httpx
import psycopg2

# ── Preamble-k: agent-specifikus exec namespace ───────────────────────────────

_PREAMBLE_BASE = """\
import os, sys, logging, httpx, subprocess, re, time, json, py_compile, tempfile
import psycopg2
import psycopg2.extras

log = logging.getLogger("agent_tools")

from axel_shared import config, models
from axel_shared.common_tools import _result_conn, _ensure_result_table
from axel_shared.memory_tools import _ax_memory_session, _get_redis_memory

_EMBED_URL = "http://192.168.0.160:8001/embed"

def _get_embedding(text: str):
    try:
        r = httpx.post(
            _EMBED_URL,
            json={"texts": ["query: " + text]},
            timeout=8.0,
        )
        r.raise_for_status()
        return r.json()["embeddings"][0]
    except Exception as e:
        log.warning("embedding hiba: %s", e)
        return None
"""

# ATLAS-specifikus: module-szintű konstansok amikre a tool kódok hivatkoznak
_PREAMBLE_ATLAS = _PREAMBLE_BASE + """\
from axel_shared.atlas_tools import (
    _SERVICE_URLS, _AXEL_SERVICES, _KNOWN_PORTS,
    _BASH_EXEC_BLOCKED, _DISK_ALERT_THRESHOLD, _FORGE_HTTP_URL,
)
"""

# FORGE-specifikus: module-szintű konstansok és helper függvények
_PREAMBLE_FORGE = _PREAMBLE_BASE + """\
from axel_shared.forge_tools import (
    _ALLOWED_PREFIXES, _FORBIDDEN_FILES, _CONFLICT_MARKERS,
    _AXEL_GROUP_DIR, _REPO_ALIASES, _get_repo,
    _DEPLOY_FAIL_KEYWORDS,
)
"""

# HERMES-specifikus: WordPress REST API helper (multi-site)
_PREAMBLE_HERMES = _PREAMBLE_BASE + """\
import os as _os, socket as _socket, re as _re_wp, base64 as _b64
import httpx as _hx

# Elsődleges site (zagyva.life)
_WP_URL    = _os.environ.get("WP_URL",    "https://zagyva.life")
_WP_DOMAIN = _os.environ.get("WP_DOMAIN", "")
_WP_USER   = _os.environ.get("WP_USER",   "axel")
_WP_PASS   = _os.environ.get("WP_PASS",   "")

# Másodlagos site (safron.zagyva.life)
_SAFRON_URL    = _os.environ.get("SAFRON_WP_URL",    "https://safron.zagyva.life")
_SAFRON_DOMAIN = _os.environ.get("SAFRON_WP_DOMAIN", "safron.zagyva.life")
_SAFRON_USER   = _os.environ.get("SAFRON_WP_USER",   "axel")
_SAFRON_PASS   = _os.environ.get("SAFRON_WP_PASS",   "")

# DNS override: minden ismert WP domain → valódi IP-re (SNI marad helyes)
_WP_DNS_MAP = {}
for _d, _u in [(_WP_DOMAIN, _WP_URL), (_SAFRON_DOMAIN, _SAFRON_URL)]:
    if _d and _u:
        _ip = _re_wp.sub(r'https?://', '', _u).rstrip('/')
        if _ip != _d:
            _WP_DNS_MAP[_d] = _ip

if _WP_DNS_MAP:
    _orig_getaddrinfo = _socket.getaddrinfo
    def _wp_dns_override(host, port, *a, **kw):
        return _orig_getaddrinfo(_WP_DNS_MAP.get(host, host), port, *a, **kw)
    _socket.getaddrinfo = _wp_dns_override

def _wp_request(endpoint: str, method: str = "GET", data: dict | None = None,
                params: dict | None = None, site: str = "zagyva") -> dict:
    if site == "safron":
        user, passwd, domain = _SAFRON_USER, _SAFRON_PASS, _SAFRON_DOMAIN
    else:
        user, passwd, domain = _WP_USER, _WP_PASS, (_WP_DOMAIN or _re_wp.sub(r'https?://', '', _WP_URL).rstrip('/'))
    base_url = f"https://{domain}/wp-json/wp/v2/{endpoint.lstrip('/')}"
    token = _b64.b64encode(f"{user}:{passwd}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    try:
        r = _hx.request(method.upper(), base_url, json=data, params=params,
                        headers=headers, timeout=30, verify=False)
        if r.status_code in (200, 201):
            return {"ok": True, "status": r.status_code, "data": r.json()}
        return {"ok": False, "status": r.status_code, "error": r.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}
"""

# CLIO-specifikus: MySQL CRUD specialist
_PREAMBLE_CLIO = _PREAMBLE_BASE + """\
import os as _os

_MYSQL_HOST = _os.environ.get("MYSQL_HOST", "localhost")
_MYSQL_PORT = int(_os.environ.get("MYSQL_PORT", "3306"))
_MYSQL_USER = _os.environ.get("MYSQL_USER", "")
_MYSQL_PASS = _os.environ.get("MYSQL_PASS", "")
_MYSQL_DB   = _os.environ.get("MYSQL_DB", "")

def _mysql_conn(db=None):
    import pymysql
    return pymysql.connect(
        host=_MYSQL_HOST,
        port=_MYSQL_PORT,
        user=_MYSQL_USER,
        password=_MYSQL_PASS,
        database=db or _MYSQL_DB,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
    )
"""

_PREAMBLES: dict[str, str] = {
    "ATLAS":  _PREAMBLE_ATLAS,
    "FORGE":  _PREAMBLE_FORGE,
    "HERMES": _PREAMBLE_HERMES,
    "CLIO":   _PREAMBLE_CLIO,
}


def _get_preamble(agent_name: str) -> str:
    return _PREAMBLES.get(agent_name.upper(), _PREAMBLE_BASE)

# ── LLM konfig ────────────────────────────────────────────────────────────────

def _llm_config() -> dict:
    return {
        "url":         os.environ.get("LLM_URL",     "http://zagyva.local:4100/v1"),
        "model":       os.environ.get("LLM_MODEL",   "deepseek-v3"),
        "api_key":     os.environ.get("LLM_API_KEY", "REDACTED_LLM_API_KEY"),
        "temperature": float(os.environ.get("LLM_TEMP", "0.4")),
        "max_tokens":  int(os.environ.get("LLM_MAX_TOKENS", "4096")),
    }


# ── DB lekérdezések ───────────────────────────────────────────────────────────

def _load_from_db(agent_name: str, db_host: str, db_port: int,
                  db_name: str, db_user: str, db_pass: str) -> dict:
    """System prompt + toolok betöltése DB-ből egy agenthez."""
    conn = psycopg2.connect(
        host=db_host, port=db_port,
        dbname=db_name, user=db_user, password=db_pass,
    )
    cur = conn.cursor()

    # System prompt
    cur.execute(
        "SELECT prompt_text FROM axel_system_prompts "
        "WHERE agent_name=%s AND active=true",
        (agent_name,),
    )
    row = cur.fetchone()
    if not row:
        conn.close()
        raise RuntimeError(f"Nincs aktív system prompt: {agent_name}")
    system_prompt = row[0]

    # Toolok
    cur.execute(
        """SELECT at.tool_name, at.description, at.python_code, at.parameters
           FROM axel_agent_tools aat
           JOIN axel_tools at ON at.id = aat.tool_id
           WHERE aat.agent_name = %s AND aat.enabled = true
           ORDER BY at.tool_name""",
        (agent_name,),
    )
    tools = []
    for tool_name, description, python_code, parameters in cur.fetchall():
        if not python_code:
            continue
        tools.append({
            "name":        tool_name,
            "description": description or "",
            "parameters":  parameters or {"type": "object", "properties": {}},
            "code":        python_code,
        })

    conn.close()
    return {"system_prompt": system_prompt, "tools": tools}


def _format_tools_list(tools: list[dict]) -> str:
    """Tool lista a {tools} placeholder helyére (rövid, csak nevek + leírások)."""
    lines = []
    for t in tools:
        desc = t["description"][:80] if t["description"] else ""
        lines.append(f"- `{t['name']}` — {desc}")
    return "\n".join(lines)


# ── Betöltés a skeleton agentbe ───────────────────────────────────────────────

def load_agent(agent_name: str, port: int, registry_url: str | None,
               db_host: str, db_port: int, db_name: str,
               db_user: str, db_pass: str) -> bool:
    agent_url = f"http://localhost:{port}"
    print(f"Agent: {agent_name} → {agent_url}")

    # DB-ből betöltés
    try:
        data = _load_from_db(agent_name, db_host, db_port, db_name, db_user, db_pass)
    except Exception as e:
        print(f"DB hiba: {e}")
        return False

    system_prompt = data["system_prompt"]
    tools = data["tools"]
    print(f"  System prompt: {len(system_prompt)} karakter")
    print(f"  Toolok: {len(tools)} db")

    # {tools} placeholder feltöltése ha van
    if "{tools}" in system_prompt:
        tools_text = _format_tools_list(tools)
        system_prompt = system_prompt.replace("{tools}", tools_text)

    # POST /api/load
    payload = {
        "name":           agent_name,
        "system_prompt":  system_prompt,
        "llm":            _llm_config(),
        "tools":          tools,
        "preamble":       _get_preamble(agent_name),
        "max_iterations": int(os.environ.get("AGENT_MAX_ITERATIONS", "30")),
    }

    try:
        r = httpx.post(f"{agent_url}/api/load", json=payload, timeout=30)
        result = r.json()
    except Exception as e:
        print(f"Skeleton elérési hiba ({agent_url}): {e}")
        return False

    if result.get("ok"):
        loaded = result.get("tools_loaded", [])
        errors = result.get("errors", [])
        print(f"  OK — {len(loaded)} tool betöltve")
        if errors:
            print(f"  Figyelmeztetések ({len(errors)}):")
            for err in errors[:5]:
                print(f"    - {err}")
        if len(errors) > 5:
            print(f"    ... és még {len(errors) - 5} hiba")
    else:
        print(f"  Betöltés sikertelen: {result}")
        return False

    # Registry regisztráció
    if registry_url:
        try:
            r2 = httpx.post(f"{registry_url}/register",
                            json={"port": port}, timeout=10)
            if r2.status_code == 201:
                d = r2.json()
                print(f"  Registry: {d['name']} regisztrálva @ {d['url']}")
            else:
                print(f"  Registry figyelmeztetés: {r2.json()}")
        except Exception as e:
            print(f"  Registry nem elérhető: {e}")

    return True


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Agent betöltő DB-ből a skeleton agentbe",
    )
    parser.add_argument("agent",    help="Agent neve (pl. ATLAS, FORGE)")
    parser.add_argument("port",     type=int, help="Skeleton agent port (pl. 4111)")
    parser.add_argument("--registry", metavar="URL", default=None,
                        help="Registry URL (pl. http://localhost:4000)")
    parser.add_argument("--db-host", default=os.environ.get("DB_HOST", "127.0.0.1"))
    parser.add_argument("--db-port", type=int, default=int(os.environ.get("DB_PORT", "5432")))
    parser.add_argument("--db-name", default=os.environ.get("DB_NAME", "YOUR_DB_NAME"))
    parser.add_argument("--db-user", default=os.environ.get("DB_USER", "axel"))
    parser.add_argument("--db-pass", default=os.environ.get("DB_PASS", "axel"))

    args = parser.parse_args()

    ok = load_agent(
        agent_name=args.agent.upper(),
        port=args.port,
        registry_url=args.registry,
        db_host=args.db_host,
        db_port=args.db_port,
        db_name=args.db_name,
        db_user=args.db_user,
        db_pass=args.db_pass,
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
