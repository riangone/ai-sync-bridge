"""
レガシー側のソースを1行も変えずに AI サイドバーを載せるための起動ラッパー(外付けモード)。

ERP・CRM・物流のすべての導入先で使う。旧システムの起動コマンドだけを差し替える:

    # 旧システムの起動コマンド
    uvicorn main:app
    # ↓ main.py・テンプレートは無改造
    AISB_LEGACY_APP=main:app AISB_PROFILE_DIR=./aisb_profile \\
        uvicorn --factory aisb_embed.host:create_app

構成(旧システムのアプリには何も足さない。外側から包むだけ):

    HostApp ─┬─ /aisb-embed/*  → 外付け層自身のアプリ(管理画面・静的ファイル)
             └─ それ以外        → AisbEmbedMiddleware(HTML に </body> 直前でサイドバーを注入)
                                    └─ 外付けページ(profile.json の host.pages / root_redirect)
                                         └─ 旧システムの ASGI アプリ(そのまま)

/aisb-embed/* を旧システムの外で処理するので、旧システム側のログインゲートに
AI 用の例外パスを足す必要がない。lifespan は旧システムへそのまま渡す。

profile.json の "host" セクション(すべて任意):
    "identity": "identity.py:current"   aisb_profile/ 内のアダプタ。旧システムのセッションを読み、
                                        サイドバーに渡す現在の利用者(dict / None)を返す。
                                        window.AISB_DEMO_ROLE として注入する(表示の制御のみ)
    "pages": {"/ai-panel": {"template": "pages/ai_intro.html", "login": "/role"}}
                                        外付け層が配信するページ(Jinja2)。login を指定すると、
                                        利用者が決まっていない公開経路のアクセスはそこへ送る
    "root_redirect": "/ai-panel"        GET / の着地先を差し替える(旧システムの / は残る)

AISB_EMBED_ENABLED=0 または /aisb-embed/admin で無効化すると、注入と外付けページを止め、
応答は旧システム単体と同じになる。
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

from fastapi import FastAPI
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from . import _layered_static, config, routes
from .middleware import AisbEmbedMiddleware
from .profile import EmbedProfile

APP_ENV = "AISB_LEGACY_APP"
PROFILE_ENV = "AISB_PROFILE_DIR"

Identity = Callable[[Request], "dict | None"]


def load_legacy_app(spec: str) -> FastAPI:
    """"module:attr" 形式で旧システムのアプリを読み込む(uvicorn の指定と同じ書式)。"""
    module_name, _, attr = spec.partition(":")
    if not module_name or not attr:
        raise ValueError(f"{APP_ENV} は 'module:attr' 形式で指定してください: {spec!r}")
    # uvicorn --factory は作業ディレクトリを import パスに入れないことがある
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    app = getattr(importlib.import_module(module_name), attr)
    if not isinstance(app, FastAPI):
        # 外付けページ・静的配信の前提を揃えるため FastAPI に限る
        raise TypeError(f"{spec} は FastAPI アプリではありません: {type(app).__name__}")
    return app


def load_identity(profile: EmbedProfile) -> Identity | None:
    """profile.json host.identity("file.py:func")を aisb_profile/ から読み込む。"""
    spec = profile.host.get("identity")
    if not spec:
        return None
    file_name, _, func = spec.partition(":")
    path = (profile.profile_dir / file_name).resolve()
    if profile.profile_dir.resolve() not in path.parents or not func:
        raise ValueError(f"host.identity は aisb_profile/ 内の 'file.py:func' で指定してください: {spec!r}")
    mod_spec = importlib.util.spec_from_file_location(f"aisb_profile_{path.stem}_{id(profile)}", path)
    module = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(module)
    return getattr(module, func)


def _is_public(request: Request) -> bool:
    return not routes.is_local_direct(request)


class _HostPages:
    """外付け層が自分で返すページと / の着地先。該当しなければ旧システムへ素通しする。"""

    def __init__(self, legacy, profile: EmbedProfile, identity: Identity | None):
        self.legacy = legacy
        self.identity = identity
        self.pages: dict[str, dict] = dict(profile.host.get("pages") or {})
        self.root_redirect: str | None = profile.host.get("root_redirect")
        self.env = Environment(loader=FileSystemLoader(str(profile.profile_dir)), autoescape=select_autoescape())

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and config.is_enabled() and scope["method"] in ("GET", "HEAD"):
            response = self._handle(Request(scope))
            if response is not None:
                await response(scope, receive, send)
                return
        await self.legacy(scope, receive, send)

    def _handle(self, request: Request):
        path = request.url.path
        prefix = request.headers.get("x-forwarded-prefix", "")
        if path == "/" and self.root_redirect:
            target_page = self.pages.get(self.root_redirect)
            if target_page and target_page.get("login") and _is_public(request):
                role = self.identity(request) if self.identity else None
                if role is None:
                    return RedirectResponse(f"{prefix}{target_page['login']}?{urlencode({'next': '/'})}", status_code=303)
            return RedirectResponse(f"{prefix}{self.root_redirect}", status_code=302)
        page = self.pages.get(path)
        if page is None:
            return None
        role = self.identity(request) if self.identity else None
        if role is None and page.get("login") and _is_public(request):
            return RedirectResponse(f"{prefix}{page['login']}?{urlencode({'next': path})}", status_code=303)
        html = self.env.get_template(page["template"]).render(bp=prefix, role=role)
        return HTMLResponse(html)


class HostApp:
    def __init__(self, legacy: FastAPI, profile: EmbedProfile):
        self.legacy = legacy
        self.profile = profile
        identity = load_identity(profile)
        self.embed = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self.embed.include_router(routes.router)
        self.embed.mount("/aisb-embed/static", _layered_static(profile), name="aisb_embed_static")
        self.front = AisbEmbedMiddleware(_HostPages(legacy, profile, identity), profile=profile, identity=identity)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.legacy(scope, receive, send)
        elif scope.get("path", "").startswith("/aisb-embed/") or scope.get("path") == "/aisb-embed":
            await self.embed(scope, receive, send)
        else:
            await self.front(scope, receive, send)


def create_app() -> HostApp:
    spec = os.environ.get(APP_ENV, "main:app")
    profile_dir = Path(os.environ.get(PROFILE_ENV) or Path.cwd() / "aisb_profile")
    legacy = load_legacy_app(spec)
    profile = EmbedProfile.load(profile_dir)
    config.set_state_file(profile.state_file)
    routes.SYSTEM_LABEL = profile.system_label
    routes.ATTACH_MODE = "host"
    return HostApp(legacy, profile)
