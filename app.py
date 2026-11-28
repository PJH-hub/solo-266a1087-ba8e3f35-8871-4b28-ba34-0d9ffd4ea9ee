"""Flask web UI and JSON API for generation-aware local log rotation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_file

from log_rotation import (
    DEFAULT_LOG_NAME,
    MAX_READ_LINES,
    ConflictError,
    CursorError,
    LogRotationError,
    LogRotationService,
    NotFoundError,
    ValidationError,
)
from sealing import SEAL_MAX_BYTES, SealStore


def create_app(log_dir: str | os.PathLike[str] | None = None) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False
    root = Path(
        log_dir
        or os.environ.get("LOG_DIR")
        or (Path(__file__).resolve().parent / "logs")
    )
    service = LogRotationService(root)
    seal_store = SealStore(service)
    app.extensions["log_rotation_service"] = service
    app.extensions["seal_store"] = seal_store

    def get_service() -> LogRotationService:
        return service

    def get_seal_store() -> SealStore:
        return seal_store

    def request_data() -> dict[str, Any]:
        data: dict[str, Any] = {}
        if request.args:
            data.update(request.args.to_dict(flat=True))
        if request.form:
            data.update(request.form.to_dict(flat=True))
        if request.is_json:
            json_data = request.get_json(silent=True) or {}
            if isinstance(json_data, dict):
                data.update(json_data)
        return data

    def pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
        for key in keys:
            value = data.get(key)
            if value not in (None, ""):
                return value
        return default

    def manager_for(data: dict[str, Any]):
        requested = pick(
            data,
            "file",
            "filename",
            "path",
            "name",
            "log",
            "log_name",
            "logName",
            default=DEFAULT_LOG_NAME,
        )
        return get_service().manager(requested)

    def wants_json_response() -> bool:
        if request.path.startswith("/api/"):
            return True
        if request.is_json:
            return True
        if request.headers.get("X-Requested-With", "").lower() == "xmlhttprequest":
            return True
        accept = request.headers.get("Accept", "")
        return "application/json" in accept and "text/html" not in accept

    def form_redirect(endpoint: str, **kwargs: Any):
        from flask import redirect, url_for

        data = request_data()
        kwargs.setdefault("file", pick(data, "file", "name", "log", default=DEFAULT_LOG_NAME))
        return redirect(url_for(endpoint, **kwargs))

    @app.after_request
    def add_local_api_headers(response):
        response.headers["X-Log-Rotator"] = "generation-aware"
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Requested-With"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"

        if response.is_json:
            payload = response.get_json(silent=True)
            if isinstance(payload, dict):
                changed = False
                if "success" not in payload:
                    payload["success"] = bool(payload.get("ok", response.status_code < 400))
                    changed = True
                if "next_cursor" in payload and "nextCursor" not in payload:
                    payload["nextCursor"] = payload["next_cursor"]
                    changed = True
                if "has_more" in payload and "hasMore" not in payload:
                    payload["hasMore"] = payload["has_more"]
                    changed = True
                if changed:
                    response.set_data(json.dumps(payload, ensure_ascii=False))
        return response

    @app.errorhandler(LogRotationError)
    def handle_rotation_error(error: LogRotationError):
        payload = {
            "ok": False,
            "error": error.message,
            "message": error.message,
            "code": error.code,
        }
        payload.update(error.extra)
        if request.path.startswith("/api/") or wants_json_response():
            return jsonify(payload), error.status_code
        from flask import flash, redirect, url_for

        flash(error.message, "error")
        data = request_data()
        file_name = pick(data, "file", "name", "log", default=DEFAULT_LOG_NAME)
        return redirect(url_for("index", file=file_name, error=error.message))

    @app.errorhandler(404)
    def handle_not_found(error):
        if request.path.startswith("/api/"):
            return (
                jsonify({"ok": False, "error": "接口不存在", "code": "NOT_FOUND"}),
                404,
            )
        return "<h1>404</h1><p>页面或接口不存在。</p>", 404

    @app.errorhandler(405)
    def handle_method_not_allowed(error):
        if request.path.startswith("/api/"):
            return (
                jsonify({"ok": False, "error": "请求方法不允许", "code": "METHOD_NOT_ALLOWED"}),
                405,
            )
        return "<h1>405</h1><p>请求方法不允许。</p>", 405

    @app.get("/healthz")
    @app.get("/health")
    def healthz():
        return jsonify({"ok": True, "status": "healthy", "max_read_lines": MAX_READ_LINES})

    @app.get("/")
    def index():
        file_name = request.args.get("file", DEFAULT_LOG_NAME)
        error = request.args.get("error")
        notice = request.args.get("notice")
        initial_state = None
        initial_read = None
        initial_seal = None
        load_error = None
        try:
            manager = get_service().manager(file_name)
            initial_state = manager.snapshot()
            initial_seal = get_seal_store().status(file_name)
            if "cursor" in request.args or request.args.get("read") == "1":
                initial_read = manager.read(
                    request.args.get("cursor"),
                    request.args.get("limit", MAX_READ_LINES),
                )
        except LogRotationError as exc:
            load_error = exc.message
        return render_template(
            "index.html",
            default_file=file_name,
            initial_state=initial_state,
            initial_read=initial_read,
            initial_seal=initial_seal,
            seal_max_bytes=SEAL_MAX_BYTES,
            load_error=load_error or error,
            notice=notice,
            max_lines=MAX_READ_LINES,
        )

    @app.route("/api/state", methods=["GET", "POST"])
    @app.route("/state", methods=["GET", "POST"])
    def state():
        data = request_data()
        manager = manager_for(data)
        return jsonify(manager.snapshot())

    def do_append():
        data = request_data()
        manager = manager_for(data)
        return manager.append_line(
            codename=pick(
                data,
                "codename",
                "codeName",
                "code",
                "alias",
                "marker",
                "writer_name",
                "writerName",
                "nickname",
            ),
            message=pick(data, "message", "content", "text", "msg"),
            line=pick(data, "line", "raw_line"),
            target=pick(data, "target", "to", "endpoint", "generation", "gen"),
            writer_id=pick(data, "writer_id", "writer", "writerId"),
        )

    @app.post("/api/append")
    @app.post("/append")
    @app.post("/api/log")
    @app.post("/log")
    @app.post("/api/write")
    @app.post("/write")
    @app.post("/api/logs/append")
    @app.post("/logs/append")
    def append():
        result = do_append()
        if wants_json_response():
            return jsonify(result), 201
        return form_redirect("index", notice="append")

    @app.post("/api/logs/<path:log_name>/append")
    def append_named(log_name: str):
        data = request_data()
        data.setdefault("file", log_name)
        manager = manager_for(data)
        result = manager.append_line(
            codename=pick(data, "codename", "codeName", "code", "alias", "marker", "writerName"),
            message=pick(data, "message", "content", "text", "msg"),
            line=pick(data, "line", "raw_line"),
            target=pick(data, "target", "to", "endpoint", "generation", "gen"),
            writer_id=pick(data, "writer_id", "writer", "writerId"),
        )
        return jsonify(result), 201

    def do_rotate():
        data = request_data()
        return manager_for(data).rotate()

    @app.post("/api/rotate")
    @app.post("/rotate")
    @app.post("/api/rotation")
    @app.post("/rotation")
    @app.post("/api/logs/rotate")
    @app.post("/logs/rotate")
    def rotate():
        result = do_rotate()
        if wants_json_response():
            return jsonify(result)
        return form_redirect("index", notice="rotated")

    @app.post("/api/logs/<path:log_name>/rotate")
    def rotate_named(log_name: str):
        return jsonify(get_service().manager(log_name).rotate())

    def do_close():
        data = request_data()
        manager = manager_for(data)
        return manager.close_old_writer(
            target=pick(data, "target", "generation", "gen"),
            writer_id=pick(data, "writer_id", "writer", "writerId"),
            codename=pick(data, "codename", "codeName", "code", "alias", "marker", "writerName"),
        )

    @app.post("/api/close-old-writer")
    @app.post("/close-old-writer")
    @app.post("/api/close")
    @app.post("/close")
    @app.post("/api/writers/close-old")
    @app.post("/api/writer/close")
    @app.post("/writer/close")
    @app.post("/api/old-writer/close")
    @app.post("/api/logs/close")
    @app.post("/logs/close")
    def close_old_writer():
        result = do_close()
        if wants_json_response():
            return jsonify(result)
        return form_redirect("index", notice="closed")

    @app.post("/api/logs/<path:log_name>/close-old-writer")
    def close_named(log_name: str):
        data = request_data()
        return jsonify(
            get_service()
            .manager(log_name)
            .close_old_writer(
                target=pick(data, "target", "generation", "gen"),
                writer_id=pick(data, "writer_id", "writer"),
                codename=pick(data, "codename", "code"),
            )
        )

    def do_read():
        data = request_data()
        manager = manager_for(data)
        return manager.read(
            cursor=pick(data, "cursor", "bookmark", "after", "page_token"),
            limit=pick(data, "limit", "max", "page_size", "count", default=MAX_READ_LINES),
        )

    @app.get("/api/read")
    @app.post("/api/read")
    @app.get("/read")
    @app.post("/read")
    @app.get("/api/fetch")
    @app.post("/api/fetch")
    @app.get("/api/logs/read")
    @app.post("/api/logs/read")
    def read():
        result = do_read()
        return jsonify(result)

    @app.get("/api/logs/<path:log_name>/read")
    @app.post("/api/logs/<path:log_name>/read")
    def read_named(log_name: str):
        data = request_data()
        return jsonify(
            get_service()
            .manager(log_name)
            .read(
                cursor=pick(data, "cursor", "bookmark", "after"),
                limit=pick(data, "limit", "max", "page_size", default=MAX_READ_LINES),
            )
        )

    @app.route("/api/logs", methods=["GET", "POST"])
    @app.get("/api/files")
    def list_files():
        if request.method == "POST":
            return jsonify(do_append()), 201

        with service.lock:
            items = []
            for rel_path, state in service.state.get("logs", {}).items():
                items.append(
                    {
                        "name": rel_path,
                        "file": rel_path,
                        "next_id": state.get("next_id"),
                        "generations": state.get("generations", []),
                    }
                )
            return jsonify(
                {
                    "ok": True,
                    "success": True,
                    "root": str(service.root),
                    "files": items,
                    "logs": items,
                }
            )

    # ---------- sealing / evidence preservation ----------

    def do_seal():
        data = request_data()
        manager = manager_for(data)
        marker = pick(data, "marker", "token", "keyword", "needle", "query", "q")
        return get_seal_store().seal(manager, marker)

    @app.post("/api/seal")
    @app.post("/seal")
    @app.post("/api/seals")
    @app.post("/api/archive")
    @app.post("/archive")
    @app.post("/api/logs/seal")
    def seal_log():
        result = do_seal()
        if wants_json_response():
            return jsonify(result)
        return form_redirect("index", notice="sealed")

    @app.post("/api/logs/<path:log_name>/seal")
    def seal_named(log_name: str):
        data = request_data()
        data.setdefault("file", log_name)
        marker = pick(data, "marker", "token", "keyword", "needle", "query", "q")
        return jsonify(get_seal_store().seal(manager_for(data), marker))

    @app.get("/api/seal/status")
    @app.get("/seal/status")
    @app.get("/api/seals/latest")
    @app.get("/api/logs/seal")
    def seal_status():
        data = request_data()
        return jsonify(get_seal_store().status(pick(data, "file", "name", "log", default=DEFAULT_LOG_NAME)))

    @app.get("/api/seal/download")
    @app.get("/seal/download")
    @app.get("/api/seals/download")
    def seal_download():
        data = request_data()
        rel_path = pick(data, "file", "name", "log", default=DEFAULT_LOG_NAME)
        fragment = get_seal_store().latest_fragment_path(rel_path)
        download_name = f"seal-{Path(str(rel_path)).name}.txt"
        return send_file(
            fragment,
            mimetype="text/plain; charset=utf-8",
            as_attachment=True,
            download_name=download_name,
        )

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
