"""
DB-alapú agent betöltő.

Lekéri a system promptot, toolokat és preamble-t a DB-ből,
majd POST-olja a skeleton agentnek.
Opcionálisan regisztrálja a registry-ben is.

Használat:
    python load_from_db.py ATLAS 4111
    python load_from_db.py FORGE 4110 --registry http://localhost:4000
    python load_from_db.py ATLAS 4111 --registry http://localhost:4000 --db-host 127.0.0.1
"""
import argparse
import os
import sys

import httpx
import psycopg2


# ── LLM konfig ────────────────────────────────────────────────────────────────

def _llm_config() -> dict:
    return {
        "url":         os.environ.get("LLM_URL",     ""),
        "model":       os.environ.get("LLM_MODEL",   ""),
        "api_key":     os.environ.get("LLM_API_KEY", ""),
        "temperature": float(os.environ.get("LLM_TEMP", "0.4")),
        "max_tokens":  int(os.environ.get("LLM_MAX_TOKENS", "4096")),
    }


# ── DB lekérdezések ───────────────────────────────────────────────────────────

def _load_from_db(agent_name: str, db_host: str, db_port: int,
                  db_name: str, db_user: str, db_pass: str) -> dict:
    """System prompt, toolok és preamble betöltése DB-ből egy agenthez."""
    conn = psycopg2.connect(
        host=db_host, port=db_port,
        dbname=db_name, user=db_user, password=db_pass,
    )
    cur = conn.cursor()

    # Preamble az axel_agent_config-ból
    cur.execute(
        "SELECT preamble FROM axel_agent_config WHERE agent_name = %s",
        (agent_name,),
    )
    row = cur.fetchone()
    preamble = (row[0] or "") if row else ""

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
    return {"system_prompt": system_prompt, "tools": tools, "preamble": preamble}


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
    preamble = data["preamble"]
    print(f"  System prompt: {len(system_prompt)} karakter")
    print(f"  Preamble: {len(preamble)} karakter")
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
        "preamble":       preamble,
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
