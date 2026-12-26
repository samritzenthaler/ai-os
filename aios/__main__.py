"""Command-line entry point for AI OS.

Usage examples:
    aios chat                      interactive AI session (auto UI)
    aios web --port 8080           minimal graphical chat in the browser
    aios run "Build ..."           one non-interactive agent turn
    aios plan "Build ..."          print an installation plan (no execution)
    aios models list|download ID   manage local models
    aios recover --target-root /mnt/target [--apply]
    aios updater status            universal updater (no AI model needed)
    aios selfcheck                 environment readiness report
    aios benchmark --model ID      measure local inference speed
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from . import hardware as hardware_mod
from . import models as models_mod
from . import planner as planner_mod
from .executor import CommandExecutor
from .inference import (
    InferenceError, ScriptedBackend, backend_from_env, create_backend, detect_acceleration,
    find_llama_server,
)
from .memory import MemoryStore
from .orchestrator import Agent, AgentConfig
from .paths import memory_db, models_dir, state_dir
from .recovery import RecoveryController
from .research import Research
from .types import HardwareInventory
from .verifier import Verifier


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _load_script(path: str) -> list:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "responses" in data:
        return data["responses"]
    if not isinstance(data, list):
        raise ValueError("script file must contain a JSON list of responses or {'responses': [...]}")
    return data


def _ram_mb() -> int:
    try:
        return int(hardware_mod.inspect(use_external=False).ram_mb or 0) or 4096
    except Exception:
        return 4096


def _open_store(args) -> MemoryStore:
    path = getattr(args, "db", None) or os.environ.get("AIOS_MEMORY_DB") or str(memory_db())
    return MemoryStore(path)


def _get_session(store: MemoryStore, args, kind: str = "install") -> str:
    if getattr(args, "session", None):
        return args.session
    if getattr(args, "new_session", False):
        return store.create_session(kind=kind)
    return store.get_or_create_active_session(kind=kind)


def _make_backend(args, ram_mb: int):
    if getattr(args, "script", None):
        return ScriptedBackend(_load_script(args.script), context_size=getattr(args, "context_size", None) or 4096)
    if getattr(args, "llama_url", None):
        from .inference import LlamaServerBackend
        return LlamaServerBackend(url=args.llama_url)
    model_id = getattr(args, "model", None) or os.environ.get("AIOS_MODEL") or None
    directory = getattr(args, "models_dir", None) or None
    ctx = getattr(args, "context_size", None)
    return create_backend(model_id=model_id, model_dir=directory, ctx_size=ctx, ram_mb=ram_mb,
                          server_bin=getattr(args, "llama_server", None) or None,
                          gpu_layers=getattr(args, "gpu_layers", "auto"))


def _make_agent(args, store: MemoryStore, backend, session_id: str) -> Agent:
    research_enabled = not getattr(args, "no_research", False)
    cfg = AgentConfig(
        install_mode=getattr(args, "mode", "disk") or "disk",
        target_root=getattr(args, "target_root", "/mnt/aios-target") or "/mnt/aios-target",
        ram_mb=_ram_mb(),
        model_id=getattr(args, "model", None) or os.environ.get("AIOS_MODEL") or None,
        enable_research=research_enabled,
        stream=True,
    )
    researcher = Research(store=store, session_id=session_id) if research_enabled else None
    executor = CommandExecutor(store, session_id=session_id)
    inv = hardware_mod.inspect(use_external=True)
    return Agent(store, backend, session_id, executor=executor, researcher=researcher, config=cfg,
                 inventory=inv)


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _event_printer(event: dict) -> None:
    kind = event.get("type")
    if kind == "assistant_delta":
        sys.stdout.write(event.get("text", ""))
        sys.stdout.flush()
    elif kind == "assistant_message":
        text = event.get("text", "")
        # Avoid duplicating streamed text when deltas were already printed.
        sys.stdout.write("\n")
        if text:
            sys.stdout.write(f"{text}\n")
        sys.stdout.flush()
    elif kind == "status":
        op = event.get("operation", "")
        detail = event.get("detail", "")
        if op in ("tool", "command", "log", "inspect"):
            print(f"[{op}] {detail}", file=sys.stderr, flush=True)
    elif kind == "approval_required":
        print("\n" + "=" * 64, file=sys.stderr)
        print("APPROVAL REQUIRED", file=sys.stderr)
        print(event.get("question", ""), file=sys.stderr)
        print(f"approval_id: {event.get('approval_id', '')}", file=sys.stderr)
        print("=" * 64, file=sys.stderr, flush=True)
    elif kind == "error":
        print(f"[error] {event.get('message', '')}", file=sys.stderr, flush=True)
    elif kind == "rotation":
        print(f"[context] rotated (count {event.get('count')}); continuing automatically",
              file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_chat(args) -> int:
    store = _open_store(args)
    sid = _get_session(store, args)
    try:
        backend = _make_backend(args, _ram_mb())
    except InferenceError as exc:
        print(f"AI OS cannot start inference: {exc}", file=sys.stderr)
        print("Install a local model with: aios models download", file=sys.stderr)
        return 2
    agent = _make_agent(args, store, backend, sid)
    try:
        from .ui import run_terminal, run_tui, select_ui
        from .ui.web import serve
        choice = args.ui
        if choice == "auto":
            inv = hardware_mod.inspect(use_external=False)
            choice = select_ui(inv)
        print(f"AI OS {__version__} | model: {backend.model_name} | context: {backend.context_size} tokens | "
              f"acceleration: {backend.acceleration}", file=sys.stderr)
        if choice == "web":
            serve(agent, host=args.host, port=args.port)
            return 0
        if choice == "tui":
            return run_tui(agent)
        return run_terminal(agent, initial_prompt=args.prompt)
    finally:
        if hasattr(backend, "close"):
            backend.close()


def cmd_web(args) -> int:
    args.ui = "web"
    store = _open_store(args)
    sid = _get_session(store, args)
    try:
        backend = _make_backend(args, _ram_mb())
    except InferenceError as exc:
        print(f"AI OS cannot start inference: {exc}", file=sys.stderr)
        return 2
    agent = _make_agent(args, store, backend, sid)
    from .ui.web import serve
    print(f"AI OS {__version__} web interface at http://{args.host}:{args.port} "
          f"(model: {backend.model_name}, context: {backend.context_size})", flush=True)
    try:
        serve(agent, host=args.host, port=args.port)
    finally:
        if hasattr(backend, "close"):
            backend.close()
    return 0


def cmd_run(args) -> int:
    store = _open_store(args)
    sid = _get_session(store, args)
    try:
        backend = _make_backend(args, _ram_mb())
    except InferenceError as exc:
        print(f"AI OS cannot start inference: {exc}", file=sys.stderr)
        return 2
    agent = _make_agent(args, store, backend, sid)
    events: list[dict] = []
    printer = _print_json_events if args.json else None

    def on_event(ev: dict) -> None:
        events.append(ev)
        if not args.json:
            _event_printer(ev)

    try:
        if not args.no_message and not args.prompt:
            print("aios run: a prompt is required unless --no-message is used", file=sys.stderr)
            return 2
        if not args.no_message:
            agent.submit_user_message(args.prompt)
        result = agent.run(on_event=on_event)
        if result.reason == "approval_required" and args.approve_reply and result.approval_id:
            status = agent.resolve_approval(result.approval_id, args.approve_reply)
            print(f"[approval] {status}", file=sys.stderr, flush=True)
            result = agent.run(on_event=on_event)
        if args.json:
            _print_json({
                "reason": result.reason, "approval_id": result.approval_id,
                "iterations": result.iterations,
                "requirements": [r["text"] for r in store.list_requirements(sid)],
                "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"]} for t in agent.tasks.all()],
                "install_status": store.get_fact(sid, "install_status"),
                "rotations": store.get_fact(sid, "context_rotations", 0),
                "events": events,
            })
        code = 0 if result.reason in ("waiting_user", "cancelled") else 3 if result.reason == "approval_required" else 1
        return code
    finally:
        if hasattr(backend, "close"):
            backend.close()


def _print_json_events(ev: dict) -> None:
    print(json.dumps(ev, default=str), flush=True)


def cmd_status(args) -> int:
    store = _open_store(args)
    sid = _get_session(store, args)
    info = {
        "version": __version__,
        "session_id": sid,
        "session": store.get_session(sid),
        "requirements": [{"id": r["id"], "text": r["text"], "status": r["status"]}
                         for r in store.list_requirements(sid, status=None)],
        "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"],
                   "failure_count": t["failure_count"], "parent_id": t.get("parent_id")}
                  for t in store.list_tasks(sid)],
        "plan": store.get_fact(sid, "plan"),
        "install_status": store.get_fact(sid, "install_status"),
        "last_verification": store.get_fact(sid, "last_verification"),
        "rotations": store.get_fact(sid, "context_rotations", 0),
        "model": store.get_fact(sid, "model"),
        "pending_approvals": [{"id": a["id"], "operation": a["operation"], "status": a["status"]}
                              for a in store.list_approvals(sid, status="pending")],
        "decisions": store.list_decisions(sid, limit=10),
        "sources": store.list_sources(sid),
        "stats": store.stats(),
    }
    if args.json:
        _print_json(info)
    else:
        print(f"AI OS {__version__} | session {sid}")
        print(f"Requirements: {len(info['requirements'])}")
        for r in info["requirements"]:
            print(f"  - {r['text']}")
        print(f"Tasks: {sum(1 for t in info['tasks'])} total")
        for t in info["tasks"]:
            print(f"  - [{t['status']}] {t['title']} ({t['id']})")
        if info["plan"]:
            p = info["plan"]
            print(f"Plan: {p.get('os_name')} | {p.get('base')} | mode={p.get('mode')} | "
                  f"target={p.get('target_device') or p.get('target_root')}")
        if info["install_status"]:
            print(f"Install status: {info['install_status']}")
        print(f"Context rotations: {info['rotations']}")
        if info["model"]:
            print(f"Model: {info['model'].get('name')}")
        if info["pending_approvals"]:
            for a in info["pending_approvals"]:
                print(f"Pending approval: {a['id']} -> {a['operation']}")
        print(f"Memory: {info['stats']}")
    return 0


def cmd_sessions(args) -> int:
    store = _open_store(args)
    sessions = store.list_sessions()
    if args.json:
        _print_json(sessions)
    else:
        for s in sessions:
            print(f"{s['id']}  active={s['active']}  created={time.strftime('%Y-%m-%d %H:%M', time.localtime(s['created_at']))}  {s['title']}")
    return 0


def cmd_models(args) -> int:
    directory = Path(args.models_dir or models_dir())
    if args.models_cmd == "list":
        rows = []
        for spec in models_mod.list_models():
            installed = models_mod.is_installed(spec, directory)
            row = spec.to_dict()
            row["installed"] = installed
            row["path"] = str(models_mod.model_path(spec, directory))
            rows.append(row)
        if args.json:
            _print_json(rows)
        else:
            for r in rows:
                mark = "installed" if r["installed"] else "not installed"
                print(f"{r['id']:<28} {r['params_b']:>4}B {r['quant']:<6} {r['size_mb']:>7.0f} MB  "
                      f"RAM>={r['min_ram_mb']:<6} {r['license']:<12} [{mark}]")
                if r.get("default_bundle"):
                    print(f"    default bundle: {r['notes']}")
            print(f"Models directory: {directory}")
        return 0
    if args.models_cmd == "download":
        spec = models_mod.select_model(_ram_mb()) if args.id == "auto" else models_mod.get_model(args.id)
        fit = models_mod.hardware_fit(spec, _ram_mb())
        print(f"Downloading {spec.name} ({spec.size_mb:.0f} MB, {spec.license}) -> {directory}", file=sys.stderr)
        if not fit["fits"] and not args.force:
            print(f"Refused: {spec.name} needs {spec.min_ram_mb} MB RAM, machine reports {_ram_mb()} MB. Use --force to override.",
                  file=sys.stderr)
            return 1

        def progress(done: int, total: int) -> None:
            if total and (done // (64 * 1024 * 1024) != (done - 1) // (64 * 1024 * 1024) or done == total):
                print(f"  {done / total * 100:5.1f}%  {done // (1024 * 1024)} / {total // (1024 * 1024)} MB",
                      file=sys.stderr, flush=True)

        try:
            path = models_mod.download_model(spec, directory, progress_cb=progress)
            ok, msg = models_mod.verify_model_file(spec, path)
            print(f"Model ready: {path} ({msg})")
            return 0 if ok else 1
        except Exception as exc:
            print(f"Download failed: {exc}", file=sys.stderr)
            return 1
    if args.models_cmd == "verify":
        try:
            spec = models_mod.get_model(args.id)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        ok, msg = models_mod.verify_model_file(spec, models_mod.model_path(spec, directory))
        print(f"{spec.id}: {'OK' if ok else 'FAILED'} - {msg}")
        return 0 if ok else 1
    if args.models_cmd == "select":
        spec = models_mod.select_model(_ram_mb())
        stronger = models_mod.stronger_model(spec.id, _ram_mb())
        info = {"ram_mb": _ram_mb(), "selected": spec.to_dict(), "stronger_if_ram": stronger.to_dict() if stronger else None}
        if args.json:
            _print_json(info)
        else:
            print(f"Selected for {_ram_mb()} MB RAM: {spec.name} ({spec.size_mb:.0f} MB)")
            print(f"Next stronger model for this RAM: {stronger.name if stronger else 'none fits'}")
        return 0
    print("usage: aios models list|download ID|verify ID|select", file=sys.stderr)
    return 2


def cmd_scan(args) -> int:
    inv = hardware_mod.inspect(use_external=True)
    if args.json:
        _print_json(inv.to_dict())
    else:
        print(hardware_mod.summarize_hardware(inv))
    return 0


def cmd_plan(args) -> int:
    inv = hardware_mod.inspect(use_external=True)
    try:
        plan = planner_mod.build_plan(
            args.prompt, inv, base=args.base, target_device=args.target_device,
            target_root=args.target_root, mode=args.mode, os_name=args.os_name,
            encrypted=args.encrypted, updater_policy=args.updater_policy,
            approved_whole_disk=args.approved_whole_disk,
        )
    except Exception as exc:
        print(f"Planning failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _print_json(plan.to_dict())
    else:
        print(planner_mod.render_plan_summary(plan))
        print("\nVerification checks:")
        for c in plan.verify_checks:
            print(f"  - {c.get('type')}: {c.get('path') or c.get('name') or c.get('pattern') or ''} "
                  f"({'critical' if c.get('critical', True) else 'advisory'})")
    return 0


def cmd_recover(args) -> int:
    store = _open_store(args)
    sid = _get_session(store, args)
    executor = CommandExecutor(store, session_id=sid)
    controller = RecoveryController(store, executor, sid, target_device=args.target_device)
    report = controller.diagnose(args.target_root)
    actions = controller.plan_repair(report)
    results = []
    if args.apply:
        results = controller.execute_repair(actions, approvals=None, target_root=args.target_root)
        post = controller.diagnose(args.target_root)
        if args.json:
            _print_json({"report": report.to_dict(), "actions": [a.to_dict() for a in actions],
                         "results": [r.to_dict() for r in results], "post_repair": post.to_dict()})
            return 0
        for r in results:
            print(f"repair result: {r.status} exit={r.exit_code} {r.summary or r.errors}")
        print("\nPost-repair diagnosis:")
        report = post
        actions = controller.plan_repair(report)
    if args.json:
        _print_json({"report": report.to_dict(), "actions": [a.to_dict() for a in actions]})
        return 0
    d = report.to_dict()
    critical = [i for i in d.get("issues", []) if i.get("severity") == "critical"]
    print(f"Recovery diagnosis for {args.target_root}: {'OK' if not critical else str(len(critical)) + ' critical issue(s)'}")
    for issue in d.get("issues", []):
        print(f"  [{issue.get('severity')}] {issue.get('code')}: {issue.get('description')}")
    if actions:
        repair_label = " (applied)" if args.apply else " (not applied; use --apply)"
        print("\nRepair plan" + repair_label)
        for a in actions:
            print(f"  - {a.id}: {a.title} | requires_approval={a.requires_approval} destructive={a.destructive}")
    return 0


def cmd_updater(args) -> int:
    from .updater.cli import main as updater_main
    return updater_main(args.updater_args)


def cmd_selfcheck(args) -> int:
    store_path = memory_db()
    try:
        store = MemoryStore(store_path)
        store.stats()
        db_ok = True
    except Exception:
        db_ok = False
    inv = hardware_mod.inspect(use_external=True)
    server = find_llama_server()
    installed = models_mod.installed_models()
    selected = models_mod.select_model(inv.ram_mb or 0)
    checks = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "sqlite_fts5": db_ok,
        "arch": inv.arch,
        "is_x86_64": inv.arch in ("x86_64", "amd64"),
        "ram_mb": inv.ram_mb,
        "meets_installer_min_ram_8gb": inv.ram_mb >= 8192,
        "cpu": inv.cpu_model,
        "gpus": [g.to_dict() for g in inv.gpus],
        "firmware": inv.firmware,
        "secure_boot": inv.secure_boot,
        "llama_server": server,
        "acceleration": detect_acceleration(),
        "models_dir": str(models_dir()),
        "models_installed": [s.id for s in installed],
        "selected_model": selected.id,
        "selected_model_installed": models_mod.is_installed(selected),
        "state_dir": str(state_dir()),
        "aios_version": __version__,
    }
    if args.json:
        _print_json(checks)
    else:
        for key, value in checks.items():
            print(f"{key}: {value}")
    return 0


def cmd_benchmark(args) -> int:
    ram = _ram_mb()
    directory = Path(args.models_dir or models_dir())
    try:
        spec = models_mod.get_model(args.model) if args.model else models_mod.select_model(ram)
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    path = models_mod.model_path(spec, directory)
    if not path.is_file():
        print(f"Model {spec.id} is not installed at {path}. Run: aios models download {spec.id}", file=sys.stderr)
        return 2
    from .inference import LlamaServerBackend
    server_bin = args.llama_server or find_llama_server()
    try:
        t0 = time.time()
        backend = LlamaServerBackend(path, server_bin=server_bin, ctx_size=args.context_size or 2048,
                                     gpu_layers=args.gpu_layers, threads=args.threads)
        load_s = time.time() - t0
    except InferenceError as exc:
        print(f"Cannot start inference: {exc}", file=sys.stderr)
        return 1
    try:
        prompt = args.prompt or "Explain in three sentences how to configure GRUB for dual boot Linux."
        results = []
        for run in range(args.runs):
            chunks: list[str] = []
            t1 = time.time()
            out = backend.chat(
                [{"role": "system", "content": "You are a concise Linux systems engineer."},
                 {"role": "user", "content": prompt}],
                max_tokens=args.max_tokens, temperature=0.2, stream_cb=chunks.append,
            )
            dt = time.time() - t1
            comp = int(backend.last_usage.get("completion_tokens") or 0)
            ptok = int(backend.last_usage.get("prompt_tokens") or 0)
            results.append({
                "run": run + 1, "seconds": round(dt, 3), "completion_tokens": comp,
                "prompt_tokens": ptok, "completion_tokens_per_s": round(comp / dt, 2) if dt > 0 else None,
                "total_tokens_per_s": round((comp + ptok) / dt, 2) if dt > 0 else None,
                "streamed_chunks": len(chunks), "response_chars": len(out),
            })
        info = backend.info()
        token_count = backend.count_tokens(prompt)
        report = {
            "model": spec.to_dict(), "backend": info, "load_seconds": round(load_s, 2),
            "context_size": backend.context_size, "tokenizer_prompt_tokens": token_count,
            "runs": results,
            "measured_at": time.time(),
        }
        if args.json:
            _print_json(report)
        else:
            print(f"Model: {spec.name} | backend: {info['backend']} | acceleration: {info['acceleration']}")
            print(f"Context: {backend.context_size} tokens | load: {load_s:.2f}s | tokenizer check: {token_count} tokens")
            for r in results:
                print(f"run {r['run']}: {r['completion_tokens']} completion tokens in {r['seconds']}s = "
                      f"{r['completion_tokens_per_s']} tok/s (prompt {r['prompt_tokens']} tokens, "
                      f"{r['total_tokens_per_s']} total tok/s)")
            print("Sample response:\n" + out[:600])
        return 0
    finally:
        backend.close()


def cmd_shell(args) -> int:
    """Emergency recovery shell. The AI agent is the normal interface."""
    shell = args.shell_path or os.environ.get("AIOS_EMERGENCY_SHELL") or os.environ.get("SHELL") or "/bin/sh"
    if not (os.path.isfile(shell) and os.access(shell, os.X_OK)):
        shell = "/bin/sh"
    print("AI OS emergency shell. Use it only for manual recovery or diagnostics.", file=sys.stderr)
    print("Start the AI agent again with: aios chat", file=sys.stderr, flush=True)
    if args.command:
        return subprocess.call([shell, "-c", args.command])
    return subprocess.call([shell, "-i"])


def cmd_version(args) -> int:
    print(f"AI OS {__version__}")
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aios", description="AI OS - autonomous, AI-powered operating system constructor")
    p.add_argument("--version", action="version", version=f"AI OS {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add_agent_args(sp, prompt: bool = False):
        sp.add_argument("--model", help="model id (default: selected for this machine)")
        sp.add_argument("--models-dir", help="model directory (default: AIOS_MODELS_DIR)")
        sp.add_argument("--llama-server", help="path to llama-server")
        sp.add_argument("--llama-url", help="use an already running llama-server URL")
        sp.add_argument("--context-size", type=int, help="context window tokens")
        sp.add_argument("--gpu-layers", default="auto", help="gpu layers: auto, cpu, or an integer")
        sp.add_argument("--session", help="session id")
        sp.add_argument("--new-session", action="store_true")
        sp.add_argument("--db", help="memory database path")
        sp.add_argument("--mode", choices=["disk", "rootfs"], default="disk")
        sp.add_argument("--target-root", default="/mnt/aios-target")
        sp.add_argument("--no-research", action="store_true")
        sp.add_argument("--script", help="JSON file with scripted model responses (testing)")

    sp = sub.add_parser("chat", help="interactive AI session (auto-selects UI)")
    add_agent_args(sp)
    sp.add_argument("--ui", choices=["auto", "tui", "web", "terminal"], default="auto")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.add_argument("prompt", nargs="?", help="optional initial prompt")
    sp.set_defaults(func=cmd_chat)

    sp = sub.add_parser("web", help="serve the minimal graphical chat interface")
    add_agent_args(sp)
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8080)
    sp.set_defaults(func=cmd_web)

    sp = sub.add_parser("run", help="run one agent turn non-interactively")
    add_agent_args(sp)
    sp.add_argument("prompt", nargs="?", help="what operating system to build or fix")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--approve-reply", help="resolve a pending approval with this natural-language reply")
    sp.add_argument("--no-message", action="store_true", help="continue the session without a new user message")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("status", help="show persistent session state")
    sp.add_argument("--session")
    sp.add_argument("--new-session", action="store_true")
    sp.add_argument("--db")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("sessions", help="list sessions")
    sp.add_argument("--db")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_sessions)

    sp = sub.add_parser("models", help="manage local models")
    sp.add_argument("--models-dir")
    sp.add_argument("--json", action="store_true")
    msub = sp.add_subparsers(dest="models_cmd", required=True)

    def add_models_common(subparser):
        # Accept --json/--models-dir on either side of the subcommand.
        subparser.add_argument("--models-dir", default=argparse.SUPPRESS)
        subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    ml = msub.add_parser("list")
    add_models_common(ml)
    dl = msub.add_parser("download")
    add_models_common(dl)
    dl.add_argument("id", help="model id or 'auto'")
    dl.add_argument("--force", action="store_true")
    vf = msub.add_parser("verify")
    add_models_common(vf)
    vf.add_argument("id")
    msel = msub.add_parser("select")
    add_models_common(msel)
    sp.set_defaults(func=cmd_models)

    sp = sub.add_parser("scan", help="inspect hardware")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("plan", help="print an installation plan without executing it")
    sp.add_argument("prompt")
    sp.add_argument("--base", default="auto")
    sp.add_argument("--mode", choices=["disk", "rootfs"], default="disk")
    sp.add_argument("--target-device")
    sp.add_argument("--target-root", default="/mnt/aios-target")
    sp.add_argument("--os-name")
    sp.add_argument("--encrypted", action="store_true")
    sp.add_argument("--updater-policy", default="notify", choices=["notify", "manual", "auto", "security"])
    sp.add_argument("--approved-whole-disk", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("recover", help="diagnose and repair an existing Linux installation")
    sp.add_argument("--target-root", required=True)
    sp.add_argument("--target-device")
    sp.add_argument("--apply", action="store_true")
    sp.add_argument("--session")
    sp.add_argument("--db")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_recover)

    sp = sub.add_parser("updater", help="universal updater (runs without any AI model)")
    sp.add_argument("updater_args", nargs=argparse.REMAINDER)
    sp.set_defaults(func=cmd_updater)

    sp = sub.add_parser("selfcheck", help="environment readiness report")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_selfcheck)

    sp = sub.add_parser("benchmark", help="measure local inference speed")
    sp.add_argument("--model")
    sp.add_argument("--models-dir")
    sp.add_argument("--llama-server")
    sp.add_argument("--context-size", type=int)
    sp.add_argument("--gpu-layers", default="auto")
    sp.add_argument("--threads", type=int)
    sp.add_argument("--runs", type=int, default=1)
    sp.add_argument("--max-tokens", type=int, default=96)
    sp.add_argument("--prompt")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_benchmark)

    sp = sub.add_parser("shell", help="emergency recovery shell (the AI agent is the normal interface)")
    sp.add_argument("--shell", dest="shell_path", help="shell to start (default: $SHELL or /bin/sh)")
    sp.add_argument("--command", "-c", help="run one recovery command and exit")
    sp.set_defaults(func=cmd_shell)

    sp = sub.add_parser("version", help="print version")
    sp.set_defaults(func=cmd_version)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
