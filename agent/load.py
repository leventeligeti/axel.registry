"""
Agent csomag betöltő.

Használat:
    python load.py packages/orion 4200
    python load.py packages/forge 4111
    python load.py packages/orion 4200 --registry http://localhost:4000

A package könyvtár struktúrája:
    packages/<name>/
        package.py      ← NAME, SYSTEM_PROMPT, LLM, MAX_ITERATIONS
        tools/
            tool_neve.py  ← DESCRIPTION, SCHEMA, def tool_neve(...)
"""
import sys
import importlib.util
import httpx
from pathlib import Path


def load_tool(tool_file: Path) -> dict | None:
    """Egy tool fájl betöltése — DESCRIPTION + SCHEMA + kód."""
    code = tool_file.read_text()
    ns: dict = {}
    try:
        exec(compile(code, str(tool_file), "exec"), ns)
    except SyntaxError as e:
        print(f"  [HIBA] {tool_file.name}: syntax error — {e}")
        return None

    fn_name = tool_file.stem
    if fn_name not in ns or not callable(ns[fn_name]):
        print(f"  [HIBA] {tool_file.name}: nincs {fn_name}() függvény")
        return None

    description = ns.get("DESCRIPTION", "")
    schema = ns.get("SCHEMA", {"type": "object", "properties": {}})

    return {
        "name":        fn_name,
        "description": description,
        "parameters":  schema,
        "code":        code,
    }


def load_package_module(package_py: Path):
    """package.py importálása."""
    spec = importlib.util.spec_from_file_location("package", package_py)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    if len(sys.argv) < 3:
        print("Használat: python load.py <package_dir> <port>")
        print("Példa:     python load.py packages/orion 4200")
        sys.exit(1)

    pkg_dir = Path(sys.argv[1])
    port    = int(sys.argv[2])

    if not pkg_dir.exists():
        print(f"Nem létezik: {pkg_dir}")
        sys.exit(1)

    # package.py betöltése
    mod = load_package_module(pkg_dir / "package.py")
    name = mod.NAME.upper()
    print(f"Csomag: {name} → port {port}")

    # toolok betöltése a tools/ könyvtárból
    tools = []
    tools_dir = pkg_dir / "tools"
    if tools_dir.exists():
        for tf in sorted(tools_dir.glob("*.py")):
            t = load_tool(tf)
            if t:
                tools.append(t)
                print(f"  tool: {t['name']}")
    else:
        print("  (nincs tools/ könyvtár)")

    payload = {
        "name":           name,
        "system_prompt":  mod.SYSTEM_PROMPT,
        "llm":            mod.LLM,
        "tools":          tools,
        "max_iterations": getattr(mod, "MAX_ITERATIONS", 20),
    }

    url = f"http://localhost:{port}/api/load"
    print(f"\nPOST {url} ...")

    try:
        r = httpx.post(url, json=payload, timeout=10)
        data = r.json()
    except Exception as e:
        print(f"Hiba: {e}")
        sys.exit(1)

    if data.get("ok"):
        print(f"OK — {data['name']} betöltve")
        if data.get("errors"):
            print(f"Figyelmeztetések: {data['errors']}")
    else:
        print(f"Betöltés sikertelen: {data}")


def register_with_registry(registry_url: str, port: int):
    """Bejelentkezés a port registry-be."""
    try:
        r = httpx.post(f"{registry_url}/register",
                       json={"port": port}, timeout=5)
        data = r.json()
        if r.status_code == 201:
            print(f"Registry: {data['name']} regisztrálva ({registry_url})")
        else:
            print(f"Registry figyelmeztetés: {data}")
    except Exception as e:
        print(f"Registry nem elérhető ({registry_url}): {e}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Agent csomag betöltő",
        usage="%(prog)s <package_dir> <port> [--registry URL]",
    )
    parser.add_argument("package_dir", help="Csomag könyvtár (pl. packages/orion)")
    parser.add_argument("port", type=int, help="Agent port (pl. 4200)")
    parser.add_argument("--registry", metavar="URL",
                        help="Port registry URL (pl. http://localhost:4000)")

    parsed = parser.parse_args()

    sys.argv = [sys.argv[0], parsed.package_dir, str(parsed.port)]
    main()

    if parsed.registry:
        register_with_registry(parsed.registry, parsed.port)
