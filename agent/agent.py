"""
Axel Agent Skeleton — identitás és logika injektálva, semmi hardkódolva.

Indítás:
    uvicorn agent:app --port 4110

Egy agent csomag betöltése:
    POST /api/load  →  agent package (name, system_prompt, llm, preamble, tools)

Ezután az agent tudja ki ő, mit tud, és melyik LLM-et használja.
"""
import asyncio
import json
import logging
import re
import threading
import time
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)
log = logging.getLogger("agent")

_DONE_RE = re.compile(r"<done\s*/>", re.IGNORECASE)

# ── In-memory state ────────────────────────────────────────────────────────────

_state: dict[str, Any] = {
    "name":           None,
    "system_prompt":  None,
    "llm":            None,
    "tools":          {},     # name → {definition: {...}, fn: callable}
    "preamble":       "",
    "base_ns":        {},     # preamble exec'd namespace (shared by all tools)
    "max_iterations": 20,
    "loaded_at":      None,
    "busy":           False,
    "current_task":   None,
}
_lock = threading.Lock()

# ── Pydantic modellek ──────────────────────────────────────────────────────────

class LLMConfig(BaseModel):
    url:         str
    model:       str
    api_key:     str
    temperature: float = 0.4
    max_tokens:  int   = 4096

class ToolDef(BaseModel):
    name:        str
    description: str
    parameters:  dict
    code:        str

class AgentPackage(BaseModel):
    name:           str
    system_prompt:  str
    llm:            LLMConfig
    tools:          list[ToolDef] = []
    preamble:       str = ""     # Python kód ami az exec namespace-t előkészíti
    max_iterations: int = 20

class TaskRequest(BaseModel):
    task:         str
    task_id:      str | None = None
    callback_url: str | None = None

# ── FastAPI app ────────────────────────────────────────────────────────────────

app = FastAPI(title="Axel Agent Skeleton")


@app.get("/health")
def health():
    return {"ok": True, "loaded": _state["name"] is not None}


@app.get("/api/whoami")
def whoami():
    if not _state["name"]:
        return {"loaded": False, "name": None}
    return {
        "loaded":     True,
        "name":       _state["name"],
        "model":      _state["llm"]["model"] if _state["llm"] else None,
        "tools":      list(_state["tools"].keys()),
        "loaded_at":  _state["loaded_at"],
        "busy":       _state["busy"],
    }


@app.get("/api/status")
def status():
    return {
        "name":         _state["name"],
        "loaded":       _state["name"] is not None,
        "busy":         _state["busy"],
        "current_task": _state["current_task"],
        "tools":        list(_state["tools"].keys()),
        "max_iter":     _state["max_iterations"],
    }


@app.post("/api/load")
def load_package(pkg: AgentPackage):
    """Agent csomag betöltése — felülírja a jelenlegit."""
    # Preamble exec → base namespace (minden toolnak elérhető)
    base_ns: dict[str, Any] = {"__builtins__": __builtins__}
    preamble_errors: list[str] = []
    if pkg.preamble.strip():
        try:
            exec(compile(pkg.preamble, "<preamble>", "exec"), base_ns)
            log.info("[LOAD] Preamble betöltve, namespace: %s",
                     [k for k in base_ns if not k.startswith("__")])
        except Exception as e:
            preamble_errors.append(f"preamble: {e}")
            log.warning("[LOAD] Preamble hiba: %s", e)

    # Toolok betöltése a base namespace felett
    compiled_tools: dict[str, Any] = {}
    errors: list[str] = list(preamble_errors)

    for t in pkg.tools:
        try:
            compile(t.code, f"<tool:{t.name}>", "exec")
            ns: dict = {**base_ns}
            exec(t.code, ns)
            fn = ns.get(t.name)
            if not callable(fn):
                errors.append(f"{t.name}: nincs hívható függvény a kódban")
                continue
            compiled_tools[t.name] = {
                "definition": {
                    "name":        t.name,
                    "description": t.description,
                    "parameters":  t.parameters,
                },
                "fn": fn,
            }
            log.info("[LOAD] tool OK: %s", t.name)
        except SyntaxError as e:
            errors.append(f"{t.name}: syntax error — {e}")
            log.warning("[LOAD] tool syntax hiba [%s]: %s", t.name, e)
        except Exception as e:
            errors.append(f"{t.name}: betöltési hiba — {e}")
            log.warning("[LOAD] tool betöltési hiba [%s]: %s", t.name, e)

    with _lock:
        _state.update({
            "name":           pkg.name.upper(),
            "system_prompt":  pkg.system_prompt,
            "llm":            pkg.llm.model_dump(),
            "tools":          compiled_tools,
            "preamble":       pkg.preamble,
            "base_ns":        base_ns,
            "max_iterations": pkg.max_iterations,
            "loaded_at":      time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "busy":           False,
            "current_task":   None,
        })

    log.info("[LOAD] Agent betöltve: %s | toolok: %d | hibák: %d",
             pkg.name.upper(), len(compiled_tools), len(errors))
    return {
        "ok":           True,
        "name":         pkg.name.upper(),
        "tools_loaded": list(compiled_tools.keys()),
        "errors":       errors,
    }


@app.post("/api/run")
async def run_task(req: TaskRequest):
    """Task futtatása. Ha callback_url megadva: azonnal visszatér, aszinkron fut."""
    if not _state["name"]:
        raise HTTPException(status_code=503, detail="Nincs betöltött agent csomag")

    if _state["busy"]:
        raise HTTPException(status_code=409, detail=f"{_state['name']} éppen dolgozik")

    if req.callback_url:
        asyncio.create_task(_run_async(req))
        return JSONResponse({"ok": True, "accepted": True, "agent": _state["name"]},
                            status_code=202)
    else:
        result = await asyncio.to_thread(_run_sync, req.task)
        return {"ok": True, "agent": _state["name"], "result": result}


# ── LLM tool-call loop ─────────────────────────────────────────────────────────

def _run_sync(task: str) -> str:
    with _lock:
        if _state["busy"]:
            return "BUSY"
        _state["busy"] = True
        _state["current_task"] = task[:120]

    try:
        return _llm_loop(task)
    finally:
        with _lock:
            _state["busy"] = False
            _state["current_task"] = None


async def _run_async(req: TaskRequest):
    result = await asyncio.to_thread(_run_sync, req.task)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(req.callback_url, json={
                "ok":      True,
                "task_id": req.task_id,
                "agent":   _state["name"],
                "result":  result,
            })
    except Exception as e:
        log.warning("[RUN] Callback hiba [%s]: %s", req.callback_url, e)


def _llm_loop(task: str) -> str:
    llm  = _state["llm"]
    name = _state["name"]

    messages = [
        {"role": "system", "content": _state["system_prompt"]},
        {"role": "user",   "content": task},
    ]
    tool_defs = [
        {"type": "function", "function": t["definition"]}
        for t in _state["tools"].values()
    ]

    for iteration in range(_state["max_iterations"]):
        body: dict[str, Any] = {
            "model":       llm["model"],
            "messages":    messages,
            "temperature": llm["temperature"],
            "max_tokens":  llm["max_tokens"],
        }
        if tool_defs:
            body["tools"]       = tool_defs
            body["tool_choice"] = "auto"

        try:
            r = httpx.post(
                f"{llm['url']}/chat/completions",
                headers={"Authorization": f"Bearer {llm['api_key']}"},
                json=body,
                timeout=120,
            )
            r.raise_for_status()
        except Exception as e:
            log.error("[%s] LLM hiba (iter %d): %s", name, iteration, e)
            return f"LLM hiba: {e}"

        choice  = r.json()["choices"][0]
        msg     = choice["message"]
        reason  = choice.get("finish_reason")
        messages.append(msg)

        log.debug("[%s] iter=%d finish=%s", name, iteration, reason)

        content    = msg.get("content") or ""
        tool_calls = msg.get("tool_calls") or []

        # <done/> jelzi a befejezést (régi stílusú system prompt esetén)
        if _DONE_RE.search(content):
            summary = _DONE_RE.sub("", content).strip()
            log.info("[%s] <done/> detektálva — kész", name)
            return summary or "Kész."

        # Nincs tool call és nincs <done/> → természetes megállás
        if not tool_calls:
            return content

        # Tool call-ok végrehajtása
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError:
                args = {}

            entry = _state["tools"].get(fn_name)
            if entry:
                try:
                    result = entry["fn"](**args)
                    log.info("[%s] tool %s → %s", name, fn_name,
                             str(result)[:80])
                except Exception as e:
                    result = {"error": str(e)}
                    log.warning("[%s] tool %s hiba: %s", name, fn_name, e)
            else:
                result = {"error": f"Ismeretlen tool: {fn_name}"}
                log.warning("[%s] Ismeretlen tool: %s", name, fn_name)

            messages.append({
                "role":         "tool",
                "tool_call_id": tc["id"],
                "content":      json.dumps(result, ensure_ascii=False),
            })

    return "max_iterations elérve"
