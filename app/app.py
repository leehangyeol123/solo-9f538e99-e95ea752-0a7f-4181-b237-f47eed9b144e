"""Flask 入口：单 AP DFS 换频演练页 + 终端跟频演练。"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from engine import (
    TOTAL_BEATS,
    ValidationError,
    build_config,
    default_config,
    plan,
    result_to_dict,
)
from terminal import (
    build_terminal_params,
    default_terminal_config,
    simulate_terminal,
    terminal_to_dict,
)


def create_app() -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            default=default_config(),
            term_default=default_terminal_config(),
            total_beats=TOTAL_BEATS,
        )

    @app.get("/api/default")
    def api_default():
        data = default_config()
        data["terminal"] = default_terminal_config()
        return jsonify(data)

    @app.post("/api/plan")
    def api_plan():
        payload = request.get_json(silent=True)
        try:
            cfg = build_config(payload)
        except ValidationError as exc:
            return jsonify({"ok": False, "errors": exc.messages}), 400
        result = plan(cfg)
        return jsonify({"ok": True, "result": result_to_dict(result)})

    @app.post("/api/terminal")
    def api_terminal():
        """沿用同一套 AP 参数重新生成安排（确定性搜索），叠加终端跟频演练。"""
        payload = request.get_json(silent=True)
        try:
            cfg = build_config(payload)
            params = build_terminal_params(payload)
        except ValidationError as exc:
            return jsonify({"ok": False, "errors": exc.messages}), 400
        ap_result = plan(cfg)
        if not ap_result.feasible:
            return jsonify({
                "ok": False,
                "errors": ["AP 安排无解，无法叠加终端跟频演练："
                           + "；".join(ap_result.reasons[:3])],
            }), 409
        term = simulate_terminal(cfg, ap_result, params)
        return jsonify({"ok": True, "terminal": terminal_to_dict(term)})

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
