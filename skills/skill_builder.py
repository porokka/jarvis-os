# skills/skill_builder.py
"""
JARVIS Skill Builder — a meta-skill that creates and validates other skills.

It embeds the JARVIS skill contract (what a skill must contain and how the
loader uses it), so new skills are generated correct-by-construction — avoiding
the real bugs we hit: `lambda args:` executors, the legacy `SKILL = {}` format,
filenames that shadow stdlib, and missing TOOL_MAP.

Actions (single tool `skill_builder`, pick with `action`):
  guide          — return the skill contract + a template (the "how to")
  scaffold       — create a new skills/<name>.py from name+description+operations
  add_operation  — add a new operation (tool/action) to an existing skill
  validate       — check a skill file against the contract; report issues
  reload         — hot-reload skills into the ReAct server + plan runner
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import pprint
import re
import sys
import textwrap
import urllib.request
from pathlib import Path
from typing import Any

SKILL_NAME = "skill_builder"
SKILL_DESCRIPTION = "Create, extend, and validate JARVIS skills (scaffold new skills or add operations)."

SKILLS_DIR = Path(__file__).resolve().parent
_STDLIB = set(getattr(sys, "stdlib_module_names", set())) | {
    "email", "json", "time", "os", "sys", "csv", "io", "re", "ssl", "socket", "types"}

# ── The contract (embedded knowledge) ────────────────────────────────────────────
CONTRACT = """JARVIS SKILL CONTRACT
=====================
A skill is a Python file at skills/<name>.py. The loaders (scripts/plan_runner.py
::_load_skills and skills/loader.py) register it ONLY if it defines these
module-level names:

  SKILL_NAME        str   registry key, e.g. "weather"
  SKILL_DESCRIPTION str   one-line description
  TOOLS             list  OpenAI-style tool defs:
                          [{"type":"function","function":{"name","description","parameters":{
                            "type":"object","properties":{...},"required":[...] }}}]
  TOOL_MAP          dict  {tool_name: callable}  ← REQUIRED & non-empty, else skipped
  KEYWORDS          dict  {tool_name: [phrases]}  for the router
  SKILL_META        dict  {name, description, category, tags, route, entrypoint}

HARD RULES (each one caused a real bug):
  1. Executors are invoked as fn(**args). The executor signature MUST use keyword
     params whose names match the tool schema properties. A `lambda args: ...`
     single-dict wrapper raises "unexpected keyword argument". Map TOOL_MAP to the
     function directly (TOOL_MAP = {"x": exec_x}).
  2. The legacy `SKILL = {...}` dict format is IGNORED. Use TOOL_MAP.
  3. The FILENAME must NOT shadow a stdlib module (email, json, time, csv, ...):
     the runner loads by file stem into sys.modules[stem], clobbering stdlib.
     Use a suffix, e.g. email_skill.py.
  4. Executors return a str (or dict). Results are str()'d for plan tasks / chat.
  5. After creating/editing a skill: POST :7900/api/reload and :8766/reload-skills.

TEMPLATE
--------
SKILL_NAME = "<name>"
SKILL_DESCRIPTION = "<what it does>"

def exec_<op>(param_a: str = "", flag: bool = False, **_ignored) -> str:
    # implement
    return f"..."

TOOLS = [{"type":"function","function":{"name":"<op>","description":"...",
  "parameters":{"type":"object","properties":{
    "param_a":{"type":"string","description":"..."},
    "flag":{"type":"boolean","description":"..."}},"required":["param_a"],
    "additionalProperties": false}}}]
TOOL_MAP = {"<op>": exec_<op>}
KEYWORDS = {"<op>": ["...", "..."]}
SKILL_META = {"name": SKILL_NAME, "description": SKILL_DESCRIPTION,
              "category": "...", "tags": ["..."], "route": "reason", "entrypoint": "exec_<op>"}
"""

_PY_DEFAULTS = {"string": '""', "boolean": "False", "integer": "0", "number": "0", "array": "None", "object": "None"}


# ── helpers ──────────────────────────────────────────────────────────────────────
def _ok_name(name: str) -> str | None:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name or ""):
        return f"Invalid skill name '{name}': use lowercase letters, digits, underscores."
    if name in _STDLIB:
        return f"'{name}' shadows a stdlib module — use '{name}_skill' instead."
    return None


def _pyliteral(obj: Any, indent: int = 0) -> str:
    """Valid Python source for pure-data structures (True/False/None, not JSON)."""
    return pprint.pformat(obj, indent=1, width=96, sort_dicts=False)


def _sig_str(op: dict) -> str:
    parts = []
    for p in op.get("params", []) or []:
        t = p.get("type", "string")
        parts.append("%s: %s = %s" % (p["name"], _pytype(t), _PY_DEFAULTS.get(t, chr(34) * 2)))
    sig = ", ".join(parts)
    return (sig + ", " if sig else "") + "**_ignored"


def _gen_executor(op: dict, body: str | None = None) -> str:
    opname = op["name"]
    doc = op.get("description", opname).replace('"', "'")
    header = ("def exec_%s(%s) -> str:\n" % (opname, _sig_str(op)) + '    """%s"""\n' % doc)
    if body:
        # Normalise: dedent to the model's own base, then indent the whole body
        # by exactly 4 spaces (avoids double-indent when the model already indented).
        body = textwrap.dedent(body).strip("\n")
        lines = ["    " + ln.rstrip() if ln.strip() else "" for ln in body.splitlines()]
        if not any(re.match(r"\s*return\b", ln) for ln in lines):
            lines.append('    return "%s: done"' % opname)
        return header + "\n".join(lines)
    params = op.get("params", []) or []
    shown = ", ".join("%s={%s!r}" % (p["name"], p["name"]) for p in params[:3])
    ret = ('    return f"%s (stub): %s"' % (opname, shown)) if shown else ('    return "%s (stub)"' % opname)
    return header + "    # TODO: implement this operation\n" + ret


def _pytype(t: str) -> str:
    return {"string": "str", "boolean": "bool", "integer": "int", "number": "float",
            "array": "list", "object": "dict"}.get(t, "str")


def _gen_tool(op: dict) -> dict:
    props = {}
    required = []
    for p in op.get("params", []) or []:
        d = {"type": p.get("type", "string"), "description": p.get("description", "")}
        if p.get("enum"):
            d["enum"] = p["enum"]
        props[p["name"]] = d
        if p.get("required"):
            required.append(p["name"])
    return {"type": "function", "function": {
        "name": op["name"], "description": op.get("description", ""),
        "parameters": {"type": "object", "properties": props,
                       "required": required, "additionalProperties": False}}}


def _render_skill(name: str, description: str, operations: list[dict],
                  functions: dict | None = None) -> str:
    functions = functions or {}
    execs = "\n\n\n".join(functions.get(op["name"]) or _gen_executor(op) for op in operations)
    tools = [_gen_tool(op) for op in operations]
    tool_map = "TOOL_MAP = {\n" + "\n".join(f'    "{op["name"]}": exec_{op["name"]},' for op in operations) + "\n}"
    keywords = {op["name"]: (op.get("keywords") or [op["name"].replace("_", " ")]) for op in operations}
    meta = {"name": name, "description": description, "category": "custom",
            "tags": [name], "route": "reason", "entrypoint": f"exec_{operations[0]['name']}"}
    return (
        f"# skills/{name}.py — generated by skill_builder\n"
        f'"""{description}"""\n'
        "from __future__ import annotations\n\n"
        f'SKILL_NAME = "{name}"\n'
        f'SKILL_DESCRIPTION = "{description}"\n\n\n'
        f"{execs}\n\n\n"
        f"TOOLS = {_pyliteral(tools)}\n\n"
        f"{tool_map}\n\n"
        f"KEYWORDS = {_pyliteral(keywords)}\n\n"
        f"SKILL_META = {_pyliteral(meta)}\n"
    )


def _validate_source(name: str, path: Path) -> list[str]:
    issues = []
    if (err := _ok_name(name)):
        issues.append(err)
    try:
        spec = importlib.util.spec_from_file_location(f"_probe_{name}", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"_probe_{name}"] = mod
        spec.loader.exec_module(mod)
    except Exception as e:
        return issues + [f"IMPORT FAILED: {e}"]

    if not getattr(mod, "SKILL_NAME", None):
        issues.append("missing SKILL_NAME")
    if hasattr(mod, "SKILL") and not hasattr(mod, "TOOL_MAP"):
        issues.append("uses legacy `SKILL = {}` format — the loader ignores it; use TOOL_MAP")
    tool_map = getattr(mod, "TOOL_MAP", None)
    if not tool_map:
        issues.append("missing/empty TOOL_MAP → skill will be SKIPPED by the loader")
        return issues
    tools = {t.get("function", {}).get("name") for t in getattr(mod, "TOOLS", []) if isinstance(t, dict)}
    for tname, fn in tool_map.items():
        if not callable(fn):
            issues.append(f"TOOL_MAP['{tname}'] is not callable")
            continue
        # lambda-args anti-pattern / signature check
        try:
            sig = inspect.signature(fn)
            pnames = [p.name for p in sig.parameters.values()]
            if pnames == ["args"]:
                issues.append(f"TOOL_MAP['{tname}'] looks like `lambda args:` — executors are called "
                              f"fn(**args); use keyword params matching the schema")
            # schema props must be acceptable kwargs
            schema = next((t["function"]["parameters"]["properties"]
                           for t in getattr(mod, "TOOLS", [])
                           if t.get("function", {}).get("name") == tname), {})
            has_kwargs = any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values())
            if not has_kwargs:
                for prop in schema:
                    if prop not in sig.parameters:
                        issues.append(f"TOOL_MAP['{tname}'] can't accept schema arg '{prop}' "
                                      f"(add it or **kwargs)")
        except (ValueError, TypeError):
            pass
        if tname not in tools:
            issues.append(f"TOOL_MAP tool '{tname}' has no matching TOOLS definition")
    return issues


# ── coding-model integration (plan operations, implement bodies) ────────────────
OLLAMA_URL = os.getenv("JARVIS_OLLAMA_URL", "http://localhost:11434")
PLANNER_MODEL = os.getenv("JARVIS_SKILL_PLANNER_MODEL", "qwen3:14b")
# Coder chain: try the strong 30B first, fall back to a lighter model that fits
# alongside resident models (the 30B can OOM the GPU — "llama runner terminated").
CODER_MODEL = os.getenv("JARVIS_CODER_MODEL", "qwen3.6:27b")
CODER_FALLBACK = os.getenv("JARVIS_CODER_FALLBACK", "qwen3:14b")


def _ollama(model: str, prompt: str, num_predict: int = 1200, timeout: int = 600) -> str:
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                          "stream": False, "think": False,
                          "options": {"temperature": 0, "num_predict": num_predict}}).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read()).get("message", {}).get("content", "").strip()


# VRAM management: the strong 30B coder OOMs alongside the gemma llama.cpp vision
# server. gpu_broker (shared with agent_loop.py/plan_runner.py — see
# scripts/gpu_broker.py) stops it (systemctl --user, no sudo) while coding, then
# restarts it — and here we also unload the coder itself afterward, since an
# autobuild is a one-off job and shouldn't keep the 30B resident.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import gpu_broker


def _ollama_code(prompt: str, num_predict: int = 1200, timeout: int = 600) -> tuple[str, str, str]:
    """Run a code-gen prompt through the coder chain (30B → fallback). Returns
    (output, model_used, error). error is set only if every model failed."""
    err = ""
    for model in [CODER_MODEL, CODER_FALLBACK]:
        if not model:
            continue
        try:
            out = _ollama(model, prompt, num_predict, timeout)
            if out.strip():
                return out, model, ""
            err = f"{model}: empty response"
        except Exception as e:
            err = f"{model}: {type(e).__name__} {str(e)[:80]}"
    return "", "", err


def _strip_fences(text: str) -> str:
    m = re.search(r"```(?:python|json)?\s*(.*?)```", text, re.S)
    return (m.group(1) if m else text).strip()


def _plan_operations(name: str, description: str) -> list[dict]:
    """Ask the planner model to design the skill's operations (like the code skill
    planning its steps) — returns a validated list of operation specs."""
    prompt = (
        "You are designing a JARVIS assistant skill.\n"
        f"Skill name: {name}\nWhat it should do: {description}\n\n"
        "Output ONLY a JSON array (no prose, no markdown) of 2-6 operations. Each:\n"
        '{"name":"snake_case_verb","description":"...",'
        '"params":[{"name":"...","type":"string|integer|boolean","description":"...","required":true|false}]}\n'
        "Keep them focused and implementable with Python stdlib / urllib / subprocess."
    )
    raw = _strip_fences(_ollama(PLANNER_MODEL, prompt, num_predict=800, timeout=300))
    m = re.search(r"\[.*\]", raw, re.S)
    if not m:
        return []
    try:
        ops = json.loads(m.group(0))
    except Exception:
        return []
    clean = []
    for op in ops if isinstance(ops, list) else []:
        if isinstance(op, dict) and re.fullmatch(r"[a-z][a-z0-9_]*", op.get("name", "")):
            clean.append({"name": op["name"], "description": op.get("description", op["name"]),
                          "params": [p for p in op.get("params", []) if isinstance(p, dict) and p.get("name")]})
    return clean


def _implement_body(name: str, description: str, op: dict) -> str | None:
    """Ask the coder model to implement ONE executor body (spliced into the
    deterministic skeleton so TOOLS/TOOL_MAP stay correct)."""
    prompt = (
        f"Write ONE complete Python function for a JARVIS skill '{name}' ({description}).\n"
        f"Use EXACTLY this signature:\n"
        f"def exec_{op['name']}({_sig_str(op)}) -> str:\n"
        f"Purpose: {op.get('description','')}\nParams: {json.dumps(op.get('params', []))}\n\n"
        "Rules: return a human-readable str. Use ONLY Python stdlib (os, json, urllib.request, "
        "subprocess, pathlib, datetime, re, random, math). No pip packages. Handle errors and return "
        "a message. Put any imports INSIDE the function. Output ONLY the complete function (def line "
        "included) as plain Python — no markdown fences, no explanation, no other text."
    )
    raw, model, err = _ollama_code(prompt, num_predict=1200, timeout=600)
    if not raw:
        return None, err
    fname = f"exec_{op['name']}"
    func = _extract_function(raw, fname)
    if not func:
        return None, "no valid function extracted"
    # Use the model's function VERBATIM (body is consistent with its own params).
    # Only accept it if its signature can actually receive the schema args, so the
    # fn(**args) call works — otherwise stub this op. No signature rewriting.
    if not _fn_accepts(func, fname, [p["name"] for p in op.get("params", [])]):
        return None, "function signature does not accept the schema params"
    return func, model


def _fn_accepts(func_src: str, fname: str, schema_params: list[str]) -> bool:
    import ast
    try:
        tree = ast.parse(func_src)
    except SyntaxError:
        return False
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fname), None)
    if not fn:
        return False
    names = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
    return fn.args.kwarg is not None or all(p in names for p in schema_params)


def _extract_function(text: str, fname: str) -> str | None:
    """Pull a complete, self-consistent function `def <fname>(...)` out of model
    output and AST-validate it. Returns dedented source (module-level) or None."""
    import ast
    text = _strip_fences(text)
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if re.match(rf"\s*def\s+{re.escape(fname)}\b", l)), None)
    if start is None:
        return None
    base = len(lines[start]) - len(lines[start].lstrip())
    func = [lines[start]]
    for l in lines[start + 1:]:
        if l.strip() == "":
            func.append(l)
            continue
        if (len(l) - len(l.lstrip())) <= base:   # dedented back to/над the def → function ended
            break
        func.append(l)
    src = textwrap.dedent("\n".join(func)).rstrip()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    if any(isinstance(n, ast.FunctionDef) and n.name == fname for n in tree.body):
        return src
    return None


def _example_args(op: dict) -> dict:
    """Type-appropriate placeholder args for a smoke-test call — the same kind
    of value each param's generated default already is, just non-empty so a
    function that indexes/parses its input actually exercises that path."""
    type_examples = {"string": "test", "boolean": False, "integer": 1,
                     "number": 1.0, "array": [], "object": {}}
    return {p["name"]: type_examples.get(p.get("type", "string"), "test")
            for p in (op.get("params", []) or [])}


def _smoke_test(name: str, ops: list[dict], functions: dict) -> tuple[dict, list[str]]:
    """Actually CALL each coded operation with example args before shipping.
    _validate_source only checks the file imports and signatures accept the
    right kwargs — it never runs the code. A function that raises on its very
    first real call is worse than a stub, so any op that crashes here is
    demoted back to the deterministic stub (not the whole file thrown away)."""
    if not functions:
        return functions, []
    candidate_src = _render_skill(name, "smoke test candidate", ops, functions)
    tmp = Path("/tmp") / f"{name}_smoketest.py"
    tmp.write_text(candidate_src, encoding="utf-8")

    try:
        spec = importlib.util.spec_from_file_location(f"_smoke_{name}", tmp)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"_smoke_{name}"] = mod
        spec.loader.exec_module(mod)
    except Exception as e:
        # Whole candidate failed to import — _validate_source (called by the
        # caller right after) will catch and report this properly.
        return functions, [f"smoke test skipped (candidate import failed): {e}"]

    kept = dict(functions)
    errs: list[str] = []
    for op in ops:
        opname = op["name"]
        if opname not in kept:
            continue
        fn = mod.TOOL_MAP.get(opname)
        if not callable(fn):
            continue
        try:
            _run_with_timeout(fn, _example_args(op), timeout=15)
        except Exception as e:
            errs.append(f"{opname}: smoke test raised {type(e).__name__}: "
                        f"{str(e)[:150]} — demoted to stub")
            kept.pop(opname, None)
    return kept, errs


def _run_with_timeout(fn, kwargs: dict, timeout: int) -> None:
    """Run fn(**kwargs), aborting with TimeoutError if it hangs (e.g. a
    generated function makes a real network call with no timeout of its own).
    SIGALRM — this always runs under WSL/Linux, never Windows directly."""
    import signal

    def _on_alarm(signum, frame):
        raise TimeoutError(f"smoke test exceeded {timeout}s (possible unbounded network/IO call)")

    old_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(timeout)
    try:
        fn(**kwargs)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)


def _autobuild(name: str, description: str, ops: list[dict], do_reload: bool) -> str:
    functions: dict = {}
    errs: list[str] = []
    recovery = gpu_broker.recover_for_model(CODER_MODEL, log_prefix="skill_builder")
    try:
        for op in ops:
            fsrc, info = _implement_body(name, description, op)
            if fsrc:
                functions[op["name"]] = fsrc
            elif info:
                errs.append(f"{op['name']}: {info}")
    finally:
        # One-off job — hand VRAM entirely back to vision, don't keep the coder warm.
        gpu_broker.restore_after(recovery, unload_model=CODER_MODEL)

    functions, smoke_errs = _smoke_test(name, ops, functions)
    errs.extend(smoke_errs)

    full = _render_skill(name, description, ops, functions)
    tmp = Path("/tmp") / f"{name}_candidate.py"
    tmp.write_text(full, encoding="utf-8")
    issues = _validate_source(name, tmp)
    target = SKILLS_DIR / f"{name}.py"
    if issues:  # generated code broke → write a guaranteed-valid stub skeleton
        target.write_text(_render_skill(name, description, ops), encoding="utf-8")
        return (f"Planned + coded {len(ops)} op(s) but generated code failed validation:\n- "
                + "\n- ".join(issues) + f"\nWrote a valid STUB skeleton to skills/{name}.py instead.")
    target.write_text(full, encoding="utf-8")
    coded = len(functions)
    msg = (f"Autobuilt skills/{name}.py — planned {len(ops)} op(s) "
           f"({', '.join(o['name'] for o in ops)}), {coded} coded by model, validated OK.")
    if errs:
        msg += "\ncoder notes: " + "; ".join(errs)[:200]
    if recovery.vision_stopped:
        msg += "\n(gemma vision server was stopped for coding and restarted)"
    return msg + ("\n" + _reload() if do_reload else "")


# ── install a staged skill ──────────────────────────────────────────────────────
# The plan_runner writes coded skills to /mnt/e/coding/staging/{dev,tested,approved}/
# <PLAN_ID>/<name>.py but never copies them into skills/. This bridges that last
# step: validate the staged file against the loader contract, then drop it in and
# hot-reload. Matches STAGING_ROOT in scripts/plan_runner.py + react_server.py
# (the ReAct server runs under WSL, so /mnt/e is the live path; the nt branch is
# only for invoking this skill from Windows Python).
_STAGING_ROOT = Path(os.getenv("JARVIS_STAGING_ROOT")
                     or ("E:/coding/staging" if os.name == "nt" else "/mnt/e/coding/staging"))


def _find_staged(name: str, plan_id: str = "", source: str = "auto") -> tuple[Path | None, str]:
    """Locate a staged <name>.py. Returns (path, note)."""
    tiers = [source] if source in ("dev", "tested", "approved") else ["approved", "tested", "dev"]
    for tier in tiers:
        root = _STAGING_ROOT / tier
        if not root.is_dir():
            continue
        if plan_id:
            cand = root / plan_id / f"{name}.py"
            if cand.is_file():
                return cand, f"{tier}/{plan_id}"
            continue
        plans = sorted((p for p in root.iterdir() if p.is_dir()),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for pdir in plans:
            cand = pdir / f"{name}.py"
            if cand.is_file():
                return cand, f"{tier}/{pdir.name}"
    return None, "not found in " + ", ".join(tiers)


def _set_enabled(name: str, value: bool = True) -> str:
    p = SKILLS_DIR.parent / "config" / "skills.json"
    try:
        cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        cfg = {}
    bucket = "enabled" if "enabled" in cfg else "skills"
    cfg.setdefault(bucket, {})[name] = value
    p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return f"config/skills.json: {name} = {value}"


def _install_staged(name: str, plan_id: str = "", source: str = "auto",
                    do_reload: bool = True, overwrite: bool = False) -> str:
    if (err := _ok_name(name)):
        return err
    target = SKILLS_DIR / f"{name}.py"
    if target.exists() and not overwrite:
        return (f"skills/{name}.py already exists. Re-run with overwrite=true to replace it "
                "(the current file is not backed up).")
    src, note = _find_staged(name, plan_id, source)
    if src is None:
        return f"No staged skills/{name}.py — {note}."
    issues = _validate_source(name, src)
    if issues:
        return (f"Refusing to install {note}/{name}.py — fails the loader contract:\n- "
                + "\n- ".join(issues))
    target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    enabled = _set_enabled(name, True)
    msg = f"Installed skills/{name}.py from staging/{note}. {enabled}."
    return msg + ("\n" + _reload() if do_reload
                  else "\n(reload skipped — restart the ReAct server to load it)")


# ── reload ───────────────────────────────────────────────────────────────────────
def _reload() -> str:
    out = []
    for url in ("http://127.0.0.1:7900/api/reload", "http://127.0.0.1:8766/reload-skills"):
        try:
            req = urllib.request.Request(url, method="POST" if "8766" in url else "GET")
            with urllib.request.urlopen(req, timeout=8) as r:
                out.append(f"{url.split('/')[2]} ok")
        except Exception as e:
            out.append(f"{url.split('/')[2]} {e}")
    return "reload: " + ", ".join(out)


# ── executor ─────────────────────────────────────────────────────────────────────
def exec_skill_builder(action: str = "guide", name: str = "", description: str = "",
                       operations: Any = None, operation: Any = None, implement: bool = False,
                       reload: bool = True, plan_id: str = "", source: str = "auto",
                       overwrite: bool = False, **_ignored) -> str:
    action = (action or "guide").lower().strip()

    if action == "guide":
        return CONTRACT

    # install: promote a plan_runner-staged skill file into skills/ and enable it.
    if action == "install":
        if not name:
            return "install needs `name` (the skill file stem, e.g. monitor_printer)."
        return _install_staged(name, plan_id=plan_id, source=source,
                               do_reload=reload, overwrite=overwrite)

    # autobuild: plan operations with the model, code each, assemble + validate.
    if action == "autobuild":
        if (err := _ok_name(name)):
            return err
        if (SKILLS_DIR / f"{name}.py").exists():
            return f"skills/{name}.py exists — use action=add_operation to extend it."
        ops = operations if isinstance(operations, list) and operations else _plan_operations(name, description or name)
        if not ops:
            return "Could not plan operations — give a clearer `description` of what the skill should do."
        return _autobuild(name, description or name, ops, reload)

    if action in ("scaffold", "create"):
        if (err := _ok_name(name)):
            return err
        ops = operations if isinstance(operations, list) else (json.loads(operations) if operations else [])
        if not ops:
            return "scaffold needs `operations`: a list of {name, description, params:[{name,type,description,required,enum}]}."
        for op in ops:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", op.get("name", "")):
                return f"operation name '{op.get('name')}' must be a lowercase identifier"
        path = SKILLS_DIR / f"{name}.py"
        if path.exists():
            return f"skills/{name}.py already exists — use action=add_operation to extend it."
        if implement:  # fill bodies with the coder model
            return _autobuild(name, description or name, ops, reload)
        path.write_text(_render_skill(name, description or name, ops), encoding="utf-8")
        issues = _validate_source(name, path)
        msg = f"Created skills/{name}.py with {len(ops)} operation(s): {', '.join(o['name'] for o in ops)}."
        if issues:
            return msg + "\n⚠ validation:\n- " + "\n- ".join(issues)
        return msg + ("\n" + _reload() if reload else "") + \
            "\nStubs written — fill in each exec_* body (or use the coding skill)."

    if action in ("add_operation", "add_op"):
        path = SKILLS_DIR / f"{name}.py"
        if not path.exists():
            return f"skills/{name}.py not found."
        op = operation if isinstance(operation, dict) else (json.loads(operation) if operation else None)
        if not op or not re.fullmatch(r"[a-z][a-z0-9_]*", op.get("name", "")):
            return "add_operation needs `operation`: {name, description, params:[...]}"
        src = path.read_text(encoding="utf-8")
        if f'"{op["name"]}"' in src and f"exec_{op['name']}" in src:
            return f"operation '{op['name']}' already present in {name}.py"
        exec_src = _gen_executor(op)
        tool_src = _pyliteral(_gen_tool(op))
        if "TOOLS = [" not in src or "TOOL_MAP = {" not in src:
            return f"{name}.py is not in the standard format (needs `TOOLS = [` and `TOOL_MAP = {{`)."
        src = src.replace("\nTOOLS = [", f"\n{exec_src}\n\n\nTOOLS = [", 1)
        src = src.replace("TOOLS = [", "TOOLS = [\n    " + tool_src.replace("\n", "\n    ") + ",\n    ", 1)
        src = src.replace("TOOL_MAP = {", f'TOOL_MAP = {{\n    "{op["name"]}": exec_{op["name"]},', 1)
        if "KEYWORDS = {" in src:
            kw = json.dumps(op.get("keywords") or [op["name"].replace("_", " ")])
            src = src.replace("KEYWORDS = {", f'KEYWORDS = {{\n    "{op["name"]}": {kw},\n    ', 1)
        path.write_text(src, encoding="utf-8")
        issues = _validate_source(name, path)
        msg = f"Added operation '{op['name']}' to skills/{name}.py."
        if issues:
            return msg + "\n⚠ validation:\n- " + "\n- ".join(issues)
        return msg + ("\n" + _reload() if reload else "") + "\nFill in exec_%s body." % op["name"]

    if action == "validate":
        path = SKILLS_DIR / f"{name}.py"
        if not path.exists():
            return f"skills/{name}.py not found."
        issues = _validate_source(name, path)
        return f"{name}.py: OK — contract compliant." if not issues else \
            f"{name}.py issues:\n- " + "\n- ".join(issues)

    if action == "reload":
        return _reload()

    return ("Unknown action '%s'. Use: guide, autobuild, scaffold, add_operation, "
            "install, validate, reload." % action)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "skill_builder",
            "description": (
                "Create, extend, or validate JARVIS skills. action=guide returns the skill "
                "contract; scaffold creates a new skills/<name>.py from operations; add_operation "
                "adds an action to an existing skill; validate checks a skill; reload hot-reloads. "
                "Generated skills follow the loader contract (TOOL_MAP with fn(**args), no stdlib "
                "filename shadowing, no legacy SKILL dict)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["guide", "autobuild", "scaffold", "add_operation", "install", "validate", "reload"],
                               "description": ("autobuild = plan operations with the model, code each, assemble a "
                                               "full working skill from just name+description. scaffold = from an "
                                               "explicit operations list (stubs, or set implement=true to code them). "
                                               "install = promote a plan_runner-staged skills/<name>.py from "
                                               "staging/{approved,tested,dev}/<PLAN_ID>/ into skills/, validate it, "
                                               "enable it in config/skills.json, and hot-reload.")},
                    "name": {"type": "string", "description": "Skill name / file stem (lowercase, no stdlib names)."},
                    "description": {"type": "string", "description": "What the skill should do (used to plan/code)."},
                    "plan_id": {"type": "string", "description": "install (optional): the PLAN-YYYYMMDD-NNN dir to take the file from; default = newest staged."},
                    "source": {"type": "string", "enum": ["auto", "approved", "tested", "dev"], "description": "install (optional): which staging tier; auto tries approved, then tested, then dev."},
                    "overwrite": {"type": "boolean", "description": "install (optional): replace an existing skills/<name>.py (not backed up). Default false."},
                    "operations": {"type": "array",
                                   "description": "scaffold/autobuild (optional): list of {name, description, params:[{name,type,description,required,enum}]}. If omitted for autobuild, the model plans them.",
                                   "items": {"type": "object"}},
                    "operation": {"type": "object",
                                  "description": "add_operation: a single {name, description, params:[...]}"},
                    "implement": {"type": "boolean",
                                  "description": "scaffold: use the coder model to fill executor bodies (default false)."},
                    "reload": {"type": "boolean", "description": "Hot-reload after writing (default true)."},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        # Short, literal trigger phrases for resolve_skill_command()'s fuzzy
        # string match (react_server.py) — that matcher scores mostly on
        # substring containment, so SHORT phrases beat a long description at
        # catching a rambling real request. Added 2026-07 after a "create a
        # skill" request got misrouted into the generic HTML/CSS-oriented
        # code-planning template instead of here (PLAN-20260712-002) — an
        # upstream ".py"/"modify" heuristic had already forced route="code",
        # which skipped this fuzzy match entirely; see the react_server.py fix
        # alongside this one for the other half.
        "commands": [
            "create a skill", "create skill", "make a skill", "make skill",
            "build a skill", "build skill", "new skill", "skill creation",
            "creating a skill", "write a skill", "add a skill", "scaffold a skill",
            "skill builder", "build me a skill", "python skill",
        ],
    },
]

TOOL_MAP = {"skill_builder": exec_skill_builder}

KEYWORDS = {
    "skill_builder": [
        "create skill", "new skill", "make a skill", "scaffold skill", "add operation",
        "add action to skill", "skill contract", "how to write a skill", "validate skill",
        "skill template", "build skill",
    ],
}

SKILL_META = {
    "name": SKILL_NAME,
    "description": SKILL_DESCRIPTION,
    "category": "meta",
    "tags": ["skills", "scaffold", "codegen", "meta"],
    "route": "reason",
    "entrypoint": "exec_skill_builder",
    "intent_aliases": [
        "create a skill", "make a skill", "build a skill", "new skill",
        "skill creation", "write a skill", "add a skill", "scaffold a skill",
        "add an operation to a skill", "validate a skill",
    ],
    "direct_match": ["create a skill", "make a skill", "build a skill", "skill creation"],
}
