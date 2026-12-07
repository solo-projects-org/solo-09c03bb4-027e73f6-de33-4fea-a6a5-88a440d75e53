"""Flask 应用工厂。"""

from __future__ import annotations

import re

from flask import Flask
from markupsafe import Markup, escape

from .db import close_db, init_db
from .routes import bp


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 256 * 1024 * 1024  # 单文件上限 256MB
    app.config["JSON_AS_ASCII"] = False
    app.json.ensure_ascii = False  # Flask 2.2+ JSON 直接输出中文
    if config:
        app.config.update(config)

    init_db()
    # 恢复上一进程遗留的 running 核查（线程已随进程退出）
    from .services import recover_interrupted_checks

    recover_interrupted_checks()
    app.teardown_appcontext(close_db)
    app.register_blueprint(bp)

    @app.template_filter("ws")
    def visualize_ws(value) -> Markup:
        """转义并把文本末尾的 ASCII 空格渲染为可见标记 ␠。

        仅用于展示“原值”；核对归一化仍由 ``reconcile.norm_text`` 完成。
        """
        if value is None:
            return Markup("")
        text = str(value)
        escaped = str(escape(text))
        # 行尾或字符串结尾的 ASCII 空格逐个替换为可见符号
        highlighted = re.sub(
            r" +(?=\n|$)",
            lambda m: "".join(
                f'<span class="ws" title="末尾 ASCII 空格（核对时忽略）">␠</span>'
                for _ in m.group(0)
            ),
            escaped,
        )
        return Markup(highlighted)

    @app.template_filter("short")
    def short_sha(value, n: int = 12) -> str:
        return (value or "")[:n]

    return app
