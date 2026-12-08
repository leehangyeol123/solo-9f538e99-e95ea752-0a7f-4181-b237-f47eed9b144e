"""Flask 入口：单 AP DFS 换频演练页。"""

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


def create_app() -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            default=default_config(),
            total_beats=TOTAL_BEATS,
        )

    @app.get("/api/default")
    def api_default():
        return jsonify(default_config())

    @app.post("/api/plan")
    def api_plan():
        payload = request.get_json(silent=True)
        try:
            cfg = build_config(payload)
        except ValidationError as exc:
            return jsonify({"ok": False, "errors": exc.messages}), 400
        result = plan(cfg)
        return jsonify({"ok": True, "result": result_to_dict(result)})

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
