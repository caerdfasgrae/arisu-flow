"""Localhost-only (127.0.0.1) Starlette Web Wizard & Control Panel for Arisu Flow."""

from __future__ import annotations

import hmac
import secrets as py_secrets
import webbrowser
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from arisu_flow.env_manager import (
    apply_env_update,
    default_user_env_path,
    get_channel_config_status,
    preview_env_update,
)
from arisu_flow.runtime import (
    build_engine,
    discover_flows,
    dispatch_one_off,
    run_doctor,
    validate_flow_file,
)
from arisu_flow.schema import load_flow

UI_TEMPLATE_PATH = Path(__file__).resolve().parent / "ui_static" / "index.html"
TOKEN_PLACEHOLDER = "__ARISU_SESSION_TOKEN__"


def _default_flows_dir() -> Path:
    pkg_examples = Path(__file__).resolve().parents[2] / "examples"
    if pkg_examples.exists():
        return pkg_examples
    return Path.cwd()


def create_ui_app(
    *,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    flows_dir: Path | str | None = None,
    session_token: str | None = None,
) -> tuple[Starlette, str]:
    """Create the localhost-only Starlette app and return `(app, session_token)`."""
    token = session_token or py_secrets.token_urlsafe(24)
    target_env = Path(env_path) if env_path else default_user_env_path()
    target_flows = Path(flows_dir) if flows_dir else _default_flows_dir()

    def _check_token(request: Request) -> JSONResponse | None:
        supplied = (request.headers.get("X-Arisu-Token") or "").strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            return JSONResponse(
                {"ok": False, "error": "Invalid or missing session token (X-Arisu-Token)."},
                status_code=403,
            )
        return None

    async def index(_request: Request) -> HTMLResponse:
        raw_html = UI_TEMPLATE_PATH.read_text(encoding="utf-8")
        return HTMLResponse(raw_html.replace(TOKEN_PLACEHOLDER, token))

    async def api_overview(_request: Request) -> JSONResponse:
        eng = build_engine(state_dir=state_dir, dotenv_path=target_env)
        doctor = run_doctor(state_dir=state_dir, dotenv_path=target_env)
        channels = get_channel_config_status(target_env)
        flows = discover_flows(target_flows, ledger=eng.ledger)
        runs = eng.ledger.list_runs(limit=15)
        return JSONResponse(
            {
                "ok": True,
                "doctor": doctor,
                "config": channels,
                "flows_dir": str(target_flows),
                "flows": flows,
                "runs": runs,
            }
        )

    async def api_env_preview(request: Request) -> JSONResponse:
        if denied := _check_token(request):
            return denied
        try:
            body = await request.json()
            updates = body.get("updates") or {}
            remove_keys = body.get("remove_keys") or []
            res = preview_env_update(target_env, updates, remove_keys=remove_keys)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=400
            )

    async def api_env_save(request: Request) -> JSONResponse:
        if denied := _check_token(request):
            return denied
        try:
            body = await request.json()
            updates = body.get("updates") or {}
            remove_keys = body.get("remove_keys") or []
            res = apply_env_update(target_env, updates, remove_keys=remove_keys)
            res["config"] = get_channel_config_status(target_env)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=400
            )

    async def api_flow_validate(request: Request) -> JSONResponse:
        if denied := _check_token(request):
            return denied
        try:
            body = await request.json()
            flow_path = str(body.get("flow_path") or "").strip()
            if not flow_path:
                return JSONResponse(
                    {"ok": False, "error": "flow_path is required"}, status_code=400
                )
            eng = build_engine(state_dir=state_dir, dotenv_path=target_env)
            res = validate_flow_file(flow_path, registry=eng.registry, secrets=eng.secrets)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=400
            )

    async def api_flow_run(request: Request) -> JSONResponse:
        if denied := _check_token(request):
            return denied
        eng = build_engine(state_dir=state_dir, dotenv_path=target_env)
        try:
            body = await request.json()
            flow_path = str(body.get("flow_path") or "").strip()
            dry_run = bool(body.get("dry_run", True))
            vars_override = body.get("vars_override") or None
            if not flow_path:
                return JSONResponse(
                    {"ok": False, "error": "flow_path is required"}, status_code=400
                )
            flow = load_flow(flow_path)
            res = await eng.run_flow(flow, dry_run=dry_run, vars_override=vars_override)
            return JSONResponse(res)
        except Exception as exc:
            safe_err = eng.secrets.redactor.redact_str(f"{type(exc).__name__}: {exc}")
            return JSONResponse({"ok": False, "error": safe_err}, status_code=400)

    async def api_dispatch(request: Request) -> JSONResponse:
        if denied := _check_token(request):
            return denied
        eng = build_engine(state_dir=state_dir, dotenv_path=target_env)
        try:
            body = await request.json()
            channel = str(body.get("channel") or "").strip()
            payload: dict[str, Any] = body.get("payload") or {}
            dry_run = bool(body.get("dry_run", True))
            res = await dispatch_one_off(channel, payload, dry_run=dry_run, engine=eng)
            return JSONResponse(res)
        except Exception as exc:
            safe_err = eng.secrets.redactor.redact_str(f"{type(exc).__name__}: {exc}")
            return JSONResponse({"ok": False, "error": safe_err}, status_code=400)

    async def api_run_detail(request: Request) -> JSONResponse:
        run_id = request.path_params["run_id"]
        eng = build_engine(state_dir=state_dir, dotenv_path=target_env)
        steps = eng.ledger.get_run_steps(run_id)
        return JSONResponse({"ok": True, "run_id": run_id, "steps": steps})

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/api/overview", api_overview, methods=["GET"]),
        Route("/api/env/preview", api_env_preview, methods=["POST"]),
        Route("/api/env/save", api_env_save, methods=["POST"]),
        Route("/api/flows/validate", api_flow_validate, methods=["POST"]),
        Route("/api/flows/run", api_flow_run, methods=["POST"]),
        Route("/api/dispatch", api_dispatch, methods=["POST"]),
        Route("/api/runs/{run_id}", api_run_detail, methods=["GET"]),
    ]
    return Starlette(routes=routes), token


def serve_ui(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    state_dir: Path | str | None = None,
    env_path: Path | str | None = None,
    flows_dir: Path | str | None = None,
    open_browser: bool = True,
) -> int:
    """Run the localhost-only Arisu Flow Web Wizard via uvicorn."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Refusing to bind Arisu Flow UI to non-loopback host {host!r} for local safety."
        )
    import uvicorn

    app, _token = create_ui_app(
        state_dir=state_dir,
        env_path=env_path,
        flows_dir=flows_dir,
    )
    url = f"http://{host}:{port}"
    print(f"Arisu Flow Studio berjalan di {url} (khusus localhost, tekan Ctrl+C untuk berhenti)")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
