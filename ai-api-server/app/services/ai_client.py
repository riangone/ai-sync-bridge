"""
マルチAIプロバイダ抽象化層 (仕様 8.2: AiHttpClient)
OpenCode CLI / antigravity CLI / OpenAI / Gemini / Mock を単一インターフェースで吸収する。
呼び出し側 (chat_service, search_service) はプロバイダの違いを意識しない。
"""
import asyncio
import base64
import contextlib
import json
import os
import signal
import time
from abc import ABC, abstractmethod
from collections import deque
from pathlib import Path
import httpx
from app.config import Settings
from app.services.ai_guard import GUARDRAIL_SYSTEM_PROMPT, build_tool_flags, redact_output
from app.services.pii_redactor import redact_pii, redact_pii_in_messages
from app.services.rate_limit import SlidingWindowLimiter, current_client


class AIProviderError(Exception):
    """AIプロバイダ呼び出しの失敗(タイムアウト・HTTPエラー・上流モデル側エラー等)を表す専用例外。

    旧実装は失敗時に "[xxx-error-fallback] ..." という文字列を正常応答と同じ型(str)で
    returnしていたため、呼び出し側(chat/assistant/insight/nlsql/web_search の各service)が
    この文字列プレフィックスを個別に認識しない限り、エラー内容がそのまま「AIの回答」として
    ユーザーに表示されてしまっていた(サイレント破損)。例外に変えることで、キャッチし忘れた
    呼び出し側は握りつぶさずに例外を伝播させる(fail loud)。呼び出し側は業務要件に応じて
    (a) キャッチして構造化エラー/縮退応答を返すか、(b) キャッチせずFastAPIの例外処理層
    (app.main の exception_handler)に委ねて502として返すかを選べる。
    """

    def __init__(self, provider: str, original: Exception | str):
        self.provider = provider
        self.original = original
        # httpx のタイムアウト等は str() が空になるので、原因が消えないよう repr に倒す
        super().__init__(f"[{provider}] AIプロバイダ呼び出しに失敗しました: {str(original) or repr(original)}")


class AIRateLimitError(AIProviderError):
    """送信元ごとの回数上限に達した。縮退応答を持つ呼び出し側では通常の AI 失敗と同じ扱いになる。"""


def _prompt_with_history(prompt: str, history: list[dict] | None) -> str:
    """CLI 系プロバイダはセッションを使い捨てるため、履歴をプロンプト先頭に埋め込む。"""
    if not history:
        return prompt
    lines = [f"{h.get('role', 'user')}: {h.get('content', '')}" for h in history]
    lines.append(f"user: {prompt}")
    return "これまでの会話:\n" + "\n".join(lines)


class AiProvider(ABC):
    name: str
    # 埋め込みベクトルの互換性ID。これが変わるとブリッジは全文書を再埋め込みする。
    embedder_id: str = "unknown"
    supports_vision: bool = False
    # complete(tools={"websearch": True}) で実際にWeb検索できるか。
    supports_web_search: bool = False

    @abstractmethod
    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str: ...

    @abstractmethod
    async def embed(self, text: str) -> list[float]: ...

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        """画像を添付してAIに問い合わせる。既定は非対応(呼び出し側は supports_vision を
        先に確認する設計だが、直接呼ばれた場合も安全に倒せるようここで明示的に弾く)。"""
        raise NotImplementedError(f"{self.name} プロバイダは画像入力(vision)に対応していません")


class MockProvider(AiProvider):
    """デモモード/APIキー未設定時のフォールバック。決定論的な擬似応答を返す。"""
    name = "mock"
    embedder_id = "ngram-hash-64"

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        return f"[mock-ai] 「{prompt[:50]}」について回答します。これはデモ応答です。"

    async def embed(self, text: str) -> list[float]:
        # 3段階フォールバックの最終段: n-gram ハッシュベースの擬似埋め込み
        dim = 64
        vec = [0.0] * dim
        for i, ch in enumerate(text):
            vec[(ord(ch) + i) % dim] += 1.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        return [v / norm for v in vec]


class OpenAIProvider(AiProvider):
    name = "openai"
    embedder_id = "openai:text-embedding-3-small"

    def __init__(self, api_key: str):
        self.api_key = api_key

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        # OpenAI chat completions APIはopencodeの{"websearch": true}形式のtools指定と
        # 互換性が無いため、ここではtoolsを無視する(素のchat completionのみ対応)。
        # 安全ガード(ai_guard)の system を必ず先頭に置く。履歴側の system は業務文脈として後ろに続ける。
        if os.getenv("AISB_PII_REDACT_OUTBOUND", "false").lower() in ("1", "true", "yes"):
            prompt = redact_pii(prompt)
            history = redact_pii_in_messages(history)
        messages = [{"role": "system", "content": GUARDRAIL_SYSTEM_PROMPT}] + (history or []) + [{"role": "user", "content": prompt}]
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": "gpt-4o-mini", "messages": messages},
                )
                resp.raise_for_status()
                return redact_output(resp.json()["choices"][0]["message"]["content"])
            except Exception as exc:
                raise AIProviderError(self.name, exc) from exc

    async def embed(self, text: str) -> list[float]:
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/embeddings",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": "text-embedding-3-small", "input": text},
                )
                resp.raise_for_status()
                return resp.json()["data"][0]["embedding"]
            except Exception:
                return await MockProvider().embed(text)


_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider(AiProvider):
    name = "gemini"
    # 埋め込みは実モデル。ID を擬似埋め込み(ngram-hash)と分けることで、切り替えた時点で
    # 全文書が再埋め込み対象になる(sync_engine が embedder_id の不一致を見る)。
    embedder_id = "gemini:gemini-embedding-2@768"
    _EMBED_MODEL = "gemini-embedding-2"
    _EMBED_DIM = 768

    def __init__(self, api_key: str):
        self.api_key = api_key

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        # Gemini generateContent APIも同様にopencode独自のtools形式とは非互換のため無視する。
        if os.getenv("AISB_PII_REDACT_OUTBOUND", "false").lower() in ("1", "true", "yes"):
            prompt = redact_pii(prompt)
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-1.5-flash:generateContent?key={self.api_key}"
        )
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                resp = await client.post(url, json={
                    "systemInstruction": {"parts": [{"text": GUARDRAIL_SYSTEM_PROMPT}]},
                    "contents": [{"parts": [{"text": prompt}]}],
                })
                resp.raise_for_status()
                data = resp.json()
                return redact_output(data["candidates"][0]["content"]["parts"][0]["text"])
            except Exception as exc:
                raise AIProviderError(self.name, exc) from exc

    async def embed_query(self, text: str) -> list[float]:
        return await self.embed(text, kind="query")

    async def embed(self, text: str, kind: str = "doc") -> list[float]:
        """埋め込みの失敗を擬似埋め込みで隠さない(fail loud)。

        kind: "doc"(文書の索引) or "query"(検索語)。Gemini Embedding 2 は task_type を
        受け付けないため、入力の体裁で非対称検索の向きを伝える。

        以前は MockProvider の n-gram ハッシュに黙って委譲していたため、埋め込みモデルを
        変えた直後もエラーが出ずに「静かに精度が落ちる」だけだった。gemini への委譲中は
        AIProviderError が同期の失敗として上がる(sync_engine は該当エンティティを失敗扱いし、
        既存の文書とベクトルは書き換えない)。
        """
        # Gemini Embedding 2 は task_type を受け付けず、非対称検索では入力の体裁で向きを示す:
        #   query:    "task: search result | query: {本文}"
        #   document: "title: {タイトル} | text: {本文}"
        # 呼び出し元(ベクトル索引の既存の約束)は "タイトル 本文" を連結して渡すので、
        # 文書側は title: none にまとめる。全件で同じ接頭辞にならないよう本文はそのまま残す。
        if kind == "query":
            payload_text = f"task: search result | query: {text}"
        else:
            payload_text = f"title: none | text: {text}"
        async with httpx.AsyncClient(timeout=30) as client:
            try:
                resp = await client.post(
                    f"{_GEMINI_BASE}/models/{self._EMBED_MODEL}:embedContent",
                    headers={"x-goog-api-key": self.api_key},
                    json={"content": {"parts": [{"text": payload_text}]},
                          "output_dimensionality": self._EMBED_DIM},
                )
                resp.raise_for_status()
                values = resp.json()["embedding"]["values"]
            except Exception as exc:
                raise AIProviderError(self.name, exc) from exc
        if not values:
            raise AIProviderError(self.name, RuntimeError("空の埋め込みが返されました"))
        # 3072 次元以外は自動正規化されるが、次元を自前で選ぶ可能性に備えて必ず正規化する
        norm = sum(v * v for v in values) ** 0.5 or 1.0
        return [v / norm for v in values]


class OpenCodeProvider(AiProvider):
    """ローカル OpenCode CLI サーバー (`opencode serve` v2 API, 既定 localhost:4096) を叩くプロバイダ。

    opencode v2.2+ は Basic 認証 (`OPENCODE_SERVER_PASSWORD`) と v2 API を使う:
      POST /api/session                              -> {"data": {"id": "ses_..."}}
      POST /api/session/{sessionID}/prompt           -> {"data": {...}}
      POST /api/experimental/session/{sessionID}/wait -> 204
      GET  /api/session/{sessionID}/message?type=assistant -> {"data": [{"content": [...], "error": ...}]}
    呼び出しごとに使い捨てセッションを作成し、history をプロンプト先頭に文脈として埋め込む。
    """
    name = "opencode"
    embedder_id = "ngram-hash-64"  # embed() は MockProvider へ委譲している
    supports_web_search = True

    def __init__(
        self,
        endpoint: str,
        provider_id: str,
        model_id: str,
        vision_model_id: str | None = None,
        agent: str = "aisync-demo",
        username: str = "opencode",
        password: str | None = None,
    ):
        # 既定モデル(model_id)はテキスト専用のことが多いため vision_model_id を別枠で持つ。
        # 未指定(None)の場合は complete_vision() 自体を非サポート扱いにする(誤って
        # テキスト専用モデルに画像を送って静かに無視されるより、明示的に弾く方が安全)。
        self.endpoint = endpoint.rstrip("/")
        self.provider_id = provider_id
        self.model_id = model_id
        self.vision_model_id = vision_model_id
        self.supports_vision = bool(vision_model_id)
        # ops/opencode/aisync-opencode.json で定義した、ツール無し・安全プロンプト付きの専用エージェント。
        # 既定の build エージェント(bash等フル装備)を絶対に使わないよう常に明示する。
        # 設定が読み込まれていない opencode に繋いだ場合はエージェント不明で失敗する(fail closed)。
        self.agent = agent
        self._auth = (username, password) if password else None

    def _session_body(self, model_id: str, tools: dict[str, bool] | None = None) -> dict:
        flags = build_tool_flags(tools)
        permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
        if flags.get("websearch"):
            permissions.append({"action": "websearch", "resource": "*", "effect": "allow"})
        return {
            "title": "aisync-demo",
            "agent": self.agent,
            "model": {"providerID": self.provider_id, "id": model_id},
            "permissions": permissions,
        }

    def _assert_no_forbidden_tool_use(self, parts: list[dict]) -> None:
        """許可外ツールが1つでも実行されていたら応答ごと破棄する(設定が効いていない異常系の検知)。"""
        for p in parts:
            ptype = str(p.get("type") or "")
            if ptype == "tool" or ptype.startswith("tool-"):
                tool_name = p.get("tool") or p.get("name")
                if tool_name not in ("websearch",):
                    raise AIProviderError(self.name, f"許可されていないツール実行を検知したため応答を破棄しました: {tool_name}")

    async def _run_session(self, model_id: str, prompt_body: dict, tools: dict[str, bool] | None = None) -> str:
        try:
            async with httpx.AsyncClient(timeout=120, auth=self._auth) as client:
                session_resp = await client.post(
                    f"{self.endpoint}/api/session",
                    json=self._session_body(model_id, tools),
                )
                session_resp.raise_for_status()
                session_id = session_resp.json()["data"]["id"]

                prompt_resp = await client.post(
                    f"{self.endpoint}/api/session/{session_id}/prompt",
                    json=prompt_body,
                )
                prompt_resp.raise_for_status()

                wait_resp = await client.post(f"{self.endpoint}/api/experimental/session/{session_id}/wait")
                wait_resp.raise_for_status()

                msg_resp = await client.get(
                    f"{self.endpoint}/api/session/{session_id}/message",
                    params={"type": "assistant"},
                )
                msg_resp.raise_for_status()
                messages = msg_resp.json().get("data") or []
                if not messages:
                    raise AIProviderError(self.name, "assistant message not returned")

                msg = messages[0]
                error = msg.get("error")
                if error:
                    message = (error.get("message") if isinstance(error, dict) else None) or str(error)
                    raise AIProviderError(self.name, message)

                parts = msg.get("content") or []
                self._assert_no_forbidden_tool_use(parts)
                text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
                return redact_output(text) or "[opencode-empty-response]"
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        """tools: {"websearch": true} のように明示指定すると、そのツールだけを有効化する。
        ai_guard.ALLOWED_TOOLS 以外(bash/read/webfetch等)は要求されても常に無効。
        未指定時は全ツール無効(旧実装は「未指定=全ツール利用可」で、チャットから実サーバーの
        bash が実行された。2026-10-26 インシデント)。"""
        full_prompt = _prompt_with_history(prompt, history)
        return await self._run_session(self.model_id, {"text": full_prompt}, tools=tools)

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        """画像を FileAttachment(uri=data URL) として添付し、vision対応モデルに問い合わせる。"""
        if not self.vision_model_id:
            raise NotImplementedError(
                "OPENCODE_VISION_MODEL_ID が未設定のため画像入力に対応できません"
            )
        data_url = f"data:{mime};base64,{base64.b64encode(image_bytes).decode()}"
        return await self._run_session(
            self.vision_model_id,
            {"text": prompt, "files": [{"uri": data_url}]},
            tools=None,
        )

    async def embed(self, text: str) -> list[float]:
        # OpenCodeサーバーは埋め込み専用APIを公開していないため、
        # 3段階フォールバック(仕様8.2)の末端である n-gram 擬似埋め込みに委譲する。
        return await MockProvider().embed(text)


class OpenCodeCliProvider(AiProvider):
    """ローカルの `opencode run --standalone` CLI をヘッドレス実行するプロバイダ。

    `OPENCODE_CONFIG` でツール無し・安全プロンプト付きの専用エージェント設定(aisync-opencode.json)を
    読み込み、`--agent aisync-demo` を明示する。プロンプトは stdin 経由で渡し、
    JSON イベントストリームで許可外ツール実行を検知したら即座に打ち切る。
    """
    name = "opencode-cli"
    embedder_id = "ngram-hash-64"
    supports_web_search = True
    _ENV_KEYS = ("HOME", "USER", "PATH", "LANG")
    _STREAM_LINE_LIMIT = 8 * 1024 * 1024

    def __init__(
        self,
        binary: str,
        config_path: str,
        provider_id: str,
        model_id: str,
        vision_model_id: str | None = None,
        agent: str = "aisync-demo",
        workdir: str = "~/.cache/aisync-opencode-cli",
        timeout: float = 90,
        max_concurrency: int = 2,
        max_calls_per_hour: int = 120,
    ):
        self.binary = binary
        self.config_path = config_path
        self.provider_id = provider_id
        self.model_id = model_id
        self.vision_model_id = vision_model_id
        self.supports_vision = bool(vision_model_id)
        self.agent = agent
        self.workdir = os.path.expanduser(workdir)
        self.timeout = timeout
        self.max_calls_per_hour = max_calls_per_hour
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._recent_calls: deque[float] = deque()
        Path(self.workdir).mkdir(parents=True, exist_ok=True, mode=0o700)

    def _reserve_call(self) -> None:
        now = time.monotonic()
        while self._recent_calls and now - self._recent_calls[0] > 3600:
            self._recent_calls.popleft()
        if len(self._recent_calls) >= self.max_calls_per_hour:
            raise AIProviderError(self.name, "1時間あたりの呼び出し上限に達しました")
        self._recent_calls.append(now)

    async def _read_events(self, stdout: asyncio.StreamReader, allowed_tools: frozenset[str]) -> tuple[str, str | None]:
        chunks: list[str] = []
        error_msg: str | None = None
        async for line in stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            etype = str(event.get("type") or "")
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            ptype = str(part.get("type") or "")
            if etype == "text" and isinstance(part.get("text"), str):
                chunks.append(part["text"])
            elif etype == "error":
                err = event.get("error") or event.get("message") or part
                error_msg = (err.get("message") if isinstance(err, dict) else None) or str(err)
            elif etype.startswith("tool") or ptype == "tool" or ptype.startswith("tool-"):
                tool_name = part.get("tool") or part.get("name") or event.get("tool") or "unknown"
                if tool_name not in allowed_tools:
                    raise AIProviderError(
                        self.name,
                        f"許可されていないツール実行を検知したため応答を破棄しました: {tool_name}",
                    )
        return "".join(chunks), error_msg

    async def _run(
        self,
        prompt: str,
        model_id: str,
        allow_web: bool = False,
        attach_file: Path | None = None,
    ) -> str:
        if not os.path.isfile(self.config_path):
            raise AIProviderError(self.name, f"OPENCODE_CLI_CONFIG が見つかりません: {self.config_path}")

        cmd = [
            self.binary,
            "run",
            "--standalone",
            "--format", "json",
            "--archived",
            "--agent", self.agent,
            "--model", f"{self.provider_id}/{model_id}",
        ]
        if attach_file is not None:
            cmd.extend(["--file", str(attach_file)])

        env = {k: os.environ[k] for k in self._ENV_KEYS if k in os.environ}
        env["OPENCODE_CONFIG"] = self.config_path

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.workdir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._STREAM_LINE_LIMIT,
            start_new_session=True,
        )
        allowed_tools = frozenset({"websearch"}) if allow_web else frozenset()

        async def communicate() -> tuple[str, str | None, bytes]:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            stderr_task = asyncio.create_task(proc.stderr.read())
            try:
                text, error_msg = await self._read_events(proc.stdout, allowed_tools)
                await proc.wait()
                return text, error_msg, await stderr_task
            finally:
                stderr_task.cancel()

        try:
            text, error_msg, stderr = await asyncio.wait_for(communicate(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            raise AIProviderError(self.name, f"{self.timeout:.0f}秒以内に応答がありませんでした") from exc
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()

        if error_msg:
            raise AIProviderError(self.name, redact_output(error_msg)[:500])
        if proc.returncode != 0 or not text.strip():
            detail = stderr.decode("utf-8", "replace").strip() or f"exit={proc.returncode}"
            raise AIProviderError(self.name, redact_output(detail)[:500])
        return redact_output(text)

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        self._reserve_call()
        allow_web = build_tool_flags(tools)["websearch"]
        try:
            async with self._semaphore:
                return await self._run(_prompt_with_history(prompt, history), self.model_id, allow_web=allow_web)
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        if not self.vision_model_id:
            raise NotImplementedError("OPENCODE_VISION_MODEL_ID が未設定のため画像入力に対応できません")
        self._reserve_call()
        ext = ".png"
        if mime in ("image/jpeg", "image/jpg"):
            ext = ".jpg"
        elif mime == "image/webp":
            ext = ".webp"
        elif mime == "image/gif":
            ext = ".gif"
        tmp_dir = Path(self.workdir) / ".tmp_ocr"
        tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_file = tmp_dir / f"ocr_{os.getpid()}_{time.time_ns()}{ext}"
        try:
            tmp_file.write_bytes(image_bytes)
            async with self._semaphore:
                return await self._run(prompt, self.vision_model_id, allow_web=False, attach_file=tmp_file)
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc
        finally:
            with contextlib.suppress(OSError):
                if tmp_file.exists():
                    tmp_file.unlink()

    async def embed(self, text: str) -> list[float]:
        return await MockProvider().embed(text)


class OpenCodeCliProvider(AiProvider):
    """`opencode run` CLI を呼び出しごとにヘッドレス実行するプロバイダ (opencode v2.2+)。

    `opencode serve`(aisync-ai 沙盒ユーザー)の Zen 無料枠が冷却中でも、API サーバーと同じ
    ユーザーの CLI 状態で無料枠を使えるようにするためのもの。OS レベルの隔離が無い分、次を必ず重ねる:
      1. XDG_CONFIG_HOME/OPENCODE_CONFIG を専用ディレクトリに向け、ユーザーのグローバル設定
         (フル装備の build エージェント・MCP・プラグイン)を一切読ませない。プロジェクト設定も無効化。
      2. ツール無しの専用エージェント(websearch 要求時のみ websearch だけ許可)を --agent で常に明示する。
         エージェントが無ければ CLI はエラー終了する(fail closed)。
      3. --standalone で私設サーバーを使う(ユーザーの常駐 `opencode serve --service` には繋がない)。
      4. JSON イベントで許可外ツールを検知した時点でプロセスグループごと止めて応答を破棄する。
      5. 環境変数は最小限、cwd は空の作業ディレクトリ、プロンプトは stdin で渡す。
    --auto(権限の自動承認)は絶対に付けないこと。
    """
    name = "opencode-cli"
    embedder_id = "ngram-hash-64"  # opencode(serve) と同じ。切り替えても再埋め込み不要
    supports_web_search = True

    _AGENT = "aisync-demo"
    _WEB_AGENT = "aisync-demo-web"
    _WEB_TOOL = "websearch"
    _ENV_KEYS = ("HOME", "USER", "PATH", "LANG")
    _STREAM_LINE_LIMIT = 8 * 1024 * 1024
    _BASE_CONFIG = Path(__file__).resolve().parents[3] / "ops" / "opencode" / "aisync-opencode.json"

    def __init__(self, binary: str, provider_id: str, model_id: str, vision_model_id: str | None,
                 workdir: str, timeout: float = 120, max_concurrency: int = 2, max_calls_per_hour: int = 120):
        self.binary = binary
        self.provider_id = provider_id
        self.model_id = model_id
        self.vision_model_id = vision_model_id
        self.supports_vision = bool(vision_model_id)
        self.workdir = Path(workdir)
        self.timeout = timeout
        self.max_calls_per_hour = max_calls_per_hour
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._recent_calls: deque[float] = deque()
        self._config_home = self.workdir / "config"
        self._config_file = self._config_home / "opencode" / "opencode.json"
        self._cwd = self.workdir / "work"
        self._write_config()

    def _write_config(self) -> None:
        """ops/opencode/aisync-opencode.json を元に、websearch 無し/有りの2エージェントを生成する。"""
        config = json.loads(self._BASE_CONFIG.read_text(encoding="utf-8"))
        base_agent = config["agent"][self._AGENT]
        no_web = json.loads(json.dumps(base_agent))
        no_web["tools"] = {k: False for k in no_web.get("tools", {})} | {self._WEB_TOOL: False}
        no_web["permission"] = dict(no_web.get("permission", {}), websearch="deny")
        web = json.loads(json.dumps(base_agent))
        web["tools"] = {k: False for k in web.get("tools", {})} | {self._WEB_TOOL: True}
        web["permission"] = dict(web.get("permission", {}), websearch="allow")
        config["agent"][self._AGENT] = no_web
        config["agent"][self._WEB_AGENT] = web
        for name in ("build", "plan", "general", "explore"):
            config["agent"][name] = {"disable": True}
        config["default_agent"] = self._AGENT

        self.workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self._config_file.with_name(f".opencode.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self._config_file)

    def _env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in self._ENV_KEYS if k in os.environ}
        env.update({
            "XDG_CONFIG_HOME": str(self._config_home),
            "OPENCODE_CONFIG": str(self._config_file),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
        })
        return env

    def _reserve_call(self) -> None:
        now = time.monotonic()
        while self._recent_calls and now - self._recent_calls[0] > 3600:
            self._recent_calls.popleft()
        if len(self._recent_calls) >= self.max_calls_per_hour:
            raise AIProviderError(self.name, "1時間あたりの呼び出し上限に達しました")
        self._recent_calls.append(now)

    async def _read_events(self, stdout: asyncio.StreamReader, allowed_tools: frozenset[str]) -> tuple[str, str | None]:
        """JSON イベントを順に読み、テキストを連結する。許可外ツールを見つけた時点で打ち切る。"""
        texts: list[str] = []
        error: str | None = None
        async for line in stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            etype = str(event.get("type") or "")
            part = event.get("part") or {}
            ptype = str(part.get("type") or "")
            if etype.startswith("tool") or ptype == "tool" or ptype.startswith("tool-"):
                tool_name = part.get("tool") or part.get("name")
                if tool_name not in allowed_tools:
                    raise AIProviderError(
                        self.name, f"許可されていないツール実行を検知したため応答を破棄しました: {tool_name}"
                    )
            elif etype == "text" and ptype == "text":
                texts.append(part.get("text") or "")
            elif etype == "error":
                err = event.get("error") or {}
                error = (err.get("message") if isinstance(err, dict) else None) or str(err)
        return "".join(texts), error

    async def _run(self, prompt: str, model_id: str, agent: str, allowed_tools: frozenset[str],
                   files: list[str] | None = None) -> str:
        args = [
            self.binary, "run", "--standalone", "--format", "json",
            "--agent", agent,
            "--model", f"{self.provider_id}/{model_id}",
            "--archived", "--title", "aisync-demo",
        ]
        for f in files or []:
            args += ["--file", f]
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(self._cwd),
            env=self._env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._STREAM_LINE_LIMIT,
            start_new_session=True,
        )

        async def communicate() -> tuple[str, str | None, bytes]:
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            stderr_task = asyncio.create_task(proc.stderr.read())
            try:
                text, error = await self._read_events(proc.stdout, allowed_tools)
                await proc.wait()
                return text, error, await stderr_task
            finally:
                stderr_task.cancel()

        try:
            text, error, stderr = await asyncio.wait_for(communicate(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            raise AIProviderError(self.name, f"{self.timeout:.0f}秒以内に応答がありませんでした") from exc
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()

        if error or proc.returncode != 0 or not text.strip():
            detail = error or stderr.decode("utf-8", "replace").strip() or f"exit={proc.returncode}"
            raise AIProviderError(self.name, redact_output(detail)[:500])
        return redact_output(text)

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        """tools に {"websearch": true} を明示した場合のみ Web 検索を許可する。他は常に無効。"""
        self._reserve_call()
        allow_web = build_tool_flags(tools)["websearch"]
        try:
            async with self._semaphore:
                return await self._run(
                    _prompt_with_history(prompt, history),
                    self.model_id,
                    self._WEB_AGENT if allow_web else self._AGENT,
                    frozenset({self._WEB_TOOL}) if allow_web else frozenset(),
                )
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        """画像を作業ディレクトリ内の一時ファイルに書き出し --file で添付する(ツールは使わせない)。"""
        if not self.vision_model_id:
            raise NotImplementedError("OPENCODE_VISION_MODEL_ID が未設定のため画像入力に対応できません")
        self._reserve_call()
        ext = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")
        tmp_dir = self.workdir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_file = tmp_dir / f"img_{os.getpid()}_{time.time_ns()}{ext}"
        try:
            tmp_file.write_bytes(image_bytes)
            async with self._semaphore:
                return await self._run(prompt, self.vision_model_id, self._AGENT, frozenset(), [str(tmp_file)])
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc
        finally:
            with contextlib.suppress(OSError):
                tmp_file.unlink()

    async def embed(self, text: str) -> list[float]:
        return await MockProvider().embed(text)


class AntigravityProvider(AiProvider):
    """ローカルの antigravity CLI をヘッドレス実行するプロバイダ。

    CLI はファイル読取やシェルを持つエージェントで、既定エージェントは ~/.gemini 側の allow
    ルール(cat 等)をヘッドレスでも適用する。公開デモの入力をそのまま渡すと 2026-10-26 の
    リモートコマンド実行が再発するため(canary で実地確認)、次を必ず重ねる:
      1. ツール無しの専用エージェントを --agent で常に明示する(本命)。
         エージェント定義が見つからなければ CLI はエラー終了する(fail closed)。
      2. ストリームで許可外ツールの実行を検知したらプロセスを止めて応答を破棄する。
      3. --settings で永続 allow ルールを無効化する。ただし command を塞ぐだけで read_file 等は
         止まらないため、これ単体を防御として頼らないこと。
      4. 環境変数は最小限に絞り、プロンプトは stdin で渡す(ps に業務データを出さない)。
    --dangerously-skip-permissions は絶対に付けないこと。

    画像は stream-json 入力が受け付けず(text のみ)のため、一時ファイルに画像を書き出し、
    read_file ツールを明示的に許可した vision 専用エージェントで読み取らせることで
    complete_vision() を実現する。
    """
    name = "antigravity"
    embedder_id = "ngram-hash-64"  # embed() は MockProvider へ委譲している
    supports_vision = True
    supports_web_search = True

    _AGENT = "aisync-demo"
    _WEB_AGENT = "aisync-demo-web"
    _VISION_AGENT = "aisync-demo-vision"
    _WEB_TOOL = "search_web"
    _READ_FILE_TOOL = "read_file"
    _SESSION_SETTINGS = json.dumps({
        "permissions": {"allow": [], "deny": ["command(*)"]},
        "allowNonWorkspaceAccess": False,
    })
    _VISION_SESSION_SETTINGS = json.dumps({
        "permissions": {"allow": ["read_file(*)"], "deny": ["command(*)"]},
        "allowNonWorkspaceAccess": False,
    })
    _ENV_KEYS = ("HOME", "USER", "PATH", "LANG")
    _STREAM_LINE_LIMIT = 8 * 1024 * 1024

    def __init__(self, binary: str, model: str, workdir: str, timeout: float = 90,
                 max_concurrency: int = 2, max_calls_per_hour: int = 120):
        self.binary = binary
        self.model = model
        self.workdir = workdir
        self.timeout = timeout
        self.max_calls_per_hour = max_calls_per_hour
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._recent_calls: deque[float] = deque()
        self._write_agents()

    def _write_agents(self) -> None:
        """エージェント定義を生成する。リポジトリ外に置くのは CLAUDE.md 等を読ませないため。"""
        agents_dir = Path(self.workdir) / ".agents" / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        web_note = (
            "\n例外: Web検索(search_web)だけは使えます。指示文の websearch は search_web を指します。\n"
        )
        vision_system_prompt = (
            "あなたは画像・文書解析専用のアシスタントです。\n"
            "与えられた画像ファイルを read_file ツールで読み取り、ユーザーの指示に従って正確に内容を抽出してください。\n"
            "指示されたJSONフォーマット以外の余計な解説は出力しないでください。"
        )
        for agent, tools, system_prompt in (
            (self._AGENT, "[]", f"# AI-Sync Bridge\n{GUARDRAIL_SYSTEM_PROMPT}"),
            (self._WEB_AGENT, f"[{self._WEB_TOOL}]", f"# AI-Sync Bridge\n{GUARDRAIL_SYSTEM_PROMPT}{web_note}"),
            (self._VISION_AGENT, f"[{self._READ_FILE_TOOL}]", vision_system_prompt),
        ):
            text = (
                f"---\nname: {agent}\n"
                "description: AI-Sync assistant\n"
                "mainAgent: true\nsubagent: false\nexcludeDefaultComponents: true\n"
                f"inheritMcp: false\ntools: {tools}\nskills: []\nrules: []\nagents: []\n"
                f"---\n{system_prompt}"
            )
            # 複数インスタンスが同時に起動しても読み手が書きかけを見ないよう一時ファイル経由で置く。
            tmp = agents_dir / f".{agent}.{os.getpid()}.tmp"
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, agents_dir / f"{agent}.md")

    def _reserve_call(self) -> None:
        """公開デモから利用者の AI クレジットを使い切られないよう、呼び出し回数に上限を設ける。"""
        now = time.monotonic()
        while self._recent_calls and now - self._recent_calls[0] > 3600:
            self._recent_calls.popleft()
        if len(self._recent_calls) >= self.max_calls_per_hour:
            raise AIProviderError(self.name, "1時間あたりの呼び出し上限に達しました")
        self._recent_calls.append(now)

    async def _read_result(self, stdout: asyncio.StreamReader, allowed_tools: frozenset[str]) -> dict:
        """イベントを順に読み、許可外ツールを見つけた時点で打ち切る。"""
        result: dict = {}
        async for line in stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "result":
                result = event.get("result") or {}
                continue
            step = event.get("step_update") or {}
            if step.get("step_type") == "tool" and step.get("tool_name") not in allowed_tools:
                raise AIProviderError(
                    self.name, f"許可されていないツール実行を検知したため応答を破棄しました: {step.get('tool_name')}"
                )
        return result

    async def _run(self, prompt: str, allow_web: bool) -> str:
        message = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}})
        proc = await asyncio.create_subprocess_exec(
            self.binary,
            "--print", "",
            "--agent", self._WEB_AGENT if allow_web else self._AGENT,
            "--model", self.model,
            "--disable-slash-commands",
            "--sandbox",
            "--settings", self._SESSION_SETTINGS,
            "--print-timeout", f"{int(self.timeout)}s",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            cwd=self.workdir,
            env={k: os.environ[k] for k in self._ENV_KEYS if k in os.environ},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=self._STREAM_LINE_LIMIT,
            start_new_session=True,
        )
        allowed_tools = frozenset({self._WEB_TOOL}) if allow_web else frozenset()

        async def communicate() -> tuple[dict, bytes]:
            proc.stdin.write(message.encode("utf-8") + b"\n")
            await proc.stdin.drain()
            proc.stdin.close()
            stderr_task = asyncio.create_task(proc.stderr.read())
            try:
                result = await self._read_result(proc.stdout, allowed_tools)
                await proc.wait()
                return result, await stderr_task
            finally:
                stderr_task.cancel()

        try:
            result, stderr = await asyncio.wait_for(communicate(), timeout=self.timeout + 5)
        except asyncio.TimeoutError as exc:
            raise AIProviderError(self.name, f"{self.timeout:.0f}秒以内に応答がありませんでした") from exc
        finally:
            # 打ち切り時に CLI の子プロセスごと確実に止める(正常終了後は既に居ない)。
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()

        # 許可された操作だけを通すため、CLI に拒否された操作が1つでもあれば応答ごと破棄する。
        if result.get("denied_actions"):
            actions = [a.get("action") for a in result["denied_actions"]]
            raise AIProviderError(self.name, f"許可されていない操作の要求を検知したため応答を破棄しました: {actions}")
        response = result.get("response") or ""
        if proc.returncode != 0 or result.get("status") != "SUCCESS" or not response.strip():
            # 上流のエラー(クレジット切れ等)の原因が空にならないよう stderr まで見る。
            detail = result.get("error") or stderr.decode("utf-8", "replace").strip() or f"exit={proc.returncode}"
            raise AIProviderError(self.name, redact_output(detail)[:500])
        return redact_output(response)

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        """tools に {"websearch": true} を明示した場合のみ Web 検索を許可する。他は常に無効。"""
        self._reserve_call()
        allow_web = build_tool_flags(tools)["websearch"]
        try:
            async with self._semaphore:
                return await self._run(_prompt_with_history(prompt, history), allow_web)
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        """画像を一時ファイルに書き出し、read_file ツール経由で vision 解析を実行する。"""
        self._reserve_call()
        ext = ".png"
        if mime == "image/jpeg" or mime == "image/jpg":
            ext = ".jpg"
        elif mime == "image/webp":
            ext = ".webp"
        elif mime == "image/gif":
            ext = ".gif"

        # 一時ファイルは workdir 内の .tmp_ocr 配下に配置し、CLI のワークスペース境界内に収める
        tmp_dir = Path(self.workdir) / ".tmp_ocr"
        tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_file = tmp_dir / f"ocr_{os.getpid()}_{time.time_ns()}{ext}"

        try:
            tmp_file.write_bytes(image_bytes)
            vision_prompt = (
                f"Please inspect and read the image file at: {tmp_file.resolve()}\n\n"
                f"{prompt}"
            )
            message = json.dumps({"event": "user", "message": {"role": "user", "content": vision_prompt}})
            async with self._semaphore:
                proc = await asyncio.create_subprocess_exec(
                    self.binary,
                    "--print", "",
                    "--agent", self._VISION_AGENT,
                    "--model", self.model,
                    "--disable-slash-commands",
                    "--sandbox",
                    "--settings", self._VISION_SESSION_SETTINGS,
                    "--print-timeout", f"{int(self.timeout)}s",
                    "--input-format", "stream-json",
                    "--output-format", "stream-json",
                    cwd=self.workdir,
                    env={k: os.environ[k] for k in self._ENV_KEYS if k in os.environ},
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=self._STREAM_LINE_LIMIT,
                    start_new_session=True,
                )
                allowed_tools = frozenset({self._READ_FILE_TOOL})

                async def communicate() -> tuple[dict, bytes]:
                    proc.stdin.write(message.encode("utf-8") + b"\n")
                    await proc.stdin.drain()
                    proc.stdin.close()
                    stderr_task = asyncio.create_task(proc.stderr.read())
                    try:
                        result = await self._read_result(proc.stdout, allowed_tools)
                        await proc.wait()
                        return result, await stderr_task
                    finally:
                        stderr_task.cancel()

                try:
                    result, stderr = await asyncio.wait_for(communicate(), timeout=self.timeout + 5)
                except asyncio.TimeoutError as exc:
                    raise AIProviderError(self.name, f"{self.timeout:.0f}秒以内に応答がありませんでした") from exc
                finally:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        await proc.wait()

                if result.get("denied_actions"):
                    actions = [a.get("action") for a in result["denied_actions"]]
                    raise AIProviderError(self.name, f"許可されていない操作の要求を検知したため応答を破棄しました: {actions}")
                response = result.get("response") or ""
                if proc.returncode != 0 or result.get("status") != "SUCCESS" or not response.strip():
                    detail = result.get("error") or stderr.decode("utf-8", "replace").strip() or f"exit={proc.returncode}"
                    raise AIProviderError(self.name, redact_output(detail)[:500])
                return redact_output(response)
        except AIProviderError:
            raise
        except Exception as exc:
            raise AIProviderError(self.name, exc) from exc
        finally:
            with contextlib.suppress(OSError):
                if tmp_file.exists():
                    tmp_file.unlink()

    async def embed(self, text: str) -> list[float]:
        # CLI は埋め込みを公開していないため n-gram 擬似埋め込みに委譲する。opencode と同じ
        # embedder_id なので、プロバイダを切り替えても再埋め込みは発生しない。
        return await MockProvider().embed(text)


class LocalOpenAICompatProvider(AiProvider):
    """Ollama / vLLM 等の OpenAI 互換ローカル LLM サーバー向けプロバイダ(完全閉域対応)。

    エンドポイント仕様:
      - POST {base_url}/chat/completions  (OpenAI Chat Completions 互換)
      - POST {base_url}/embeddings        (embed_model 指定時のみ。未指定時は MockProvider に委譲)
      - GET  {base_url}/models            (ヘルスチェック / 疎通確認用)
    """
    name = "local-llm"
    supports_vision = False
    supports_web_search = False

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434/v1",
        model: str = "qwen2.5:7b",
        embed_model: str = "",
        api_key: str | None = None,
        timeout: float = 120.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.embed_model = (embed_model or "").strip()
        self.api_key = api_key or None
        self.timeout = timeout
        self.embedder_id = f"local-llm:{self.embed_model}" if self.embed_model else "ngram-hash-64"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        # 閉域運用であっても安全ガードの system プロンプトを先頭に固定する。
        # AISB_PII_REDACT_OUTBOUND=true なら送信前に PII を脱敏する。
        if os.getenv("AISB_PII_REDACT_OUTBOUND", "false").lower() in ("1", "true", "yes"):
            prompt = redact_pii(prompt)
            history = redact_pii_in_messages(history)
        messages = (
            [{"role": "system", "content": GUARDRAIL_SYSTEM_PROMPT}]
            + (history or [])
            + [{"role": "user", "content": prompt}]
        )
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json={"model": self.model, "messages": messages, "stream": False},
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                if not isinstance(content, str) or not content.strip():
                    raise AIProviderError(self.name, "ローカルLLMから空の応答が返されました")
                return redact_output(content)
            except AIProviderError:
                raise
            except Exception as exc:
                raise AIProviderError(self.name, exc) from exc

    async def embed(self, text: str) -> list[float]:
        if not self.embed_model:
            return await MockProvider().embed(text)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                resp = await client.post(
                    f"{self.base_url}/embeddings",
                    headers=self._headers(),
                    json={"model": self.embed_model, "input": text},
                )
                resp.raise_for_status()
                values = resp.json()["data"][0]["embedding"]
            except Exception as exc:
                raise AIProviderError(self.name, exc) from exc
        if not values:
            raise AIProviderError(self.name, RuntimeError("空の埋め込みが返されました"))
        norm = sum(v * v for v in values) ** 0.5 or 1.0
        return [v / norm for v in values]

    async def health_check(self) -> dict:
        """ローカル LLM サーバーの /models へ疎通確認を行う。"""
        async with httpx.AsyncClient(timeout=min(self.timeout, 10.0)) as client:
            try:
                resp = await client.get(f"{self.base_url}/models", headers=self._headers())
                resp.raise_for_status()
                data = resp.json()
                models = [m.get("id") for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
                return {"ok": True, "base_url": self.base_url, "model": self.model, "available_models": models}
            except Exception as exc:
                return {"ok": False, "base_url": self.base_url, "model": self.model, "error": str(exc) or repr(exc)}


class PerClientLimitedProvider(AiProvider):
    """LLM を呼ぶ前に送信元ごとの回数を数えるラッパー。送信元のない呼び出しは数えない。
    埋め込みは数えない(CLI 系はローカル処理で、呼び出し回数が LLM 消費に対応しないため)。"""

    def __init__(self, inner: AiProvider, per_hour: int):
        self.inner = inner
        self._limiter = SlidingWindowLimiter(per_hour, 3600)

    name = property(lambda self: self.inner.name)
    embedder_id = property(lambda self: self.inner.embedder_id)
    supports_vision = property(lambda self: self.inner.supports_vision)
    supports_web_search = property(lambda self: self.inner.supports_web_search)

    def __getattr__(self, item):
        return getattr(self.inner, item)

    def _check(self) -> None:
        client = current_client.get()
        if client is not None and not self._limiter.allow(client):
            raise AIRateLimitError(self.inner.name, f"送信元ごとの上限に達しました: {client}")

    async def complete(self, prompt: str, history: list[dict] | None = None, tools: dict[str, bool] | None = None) -> str:
        self._check()
        return await self.inner.complete(prompt, history, tools)

    async def complete_vision(self, prompt: str, image_bytes: bytes, mime: str) -> str:
        self._check()
        return await self.inner.complete_vision(prompt, image_bytes, mime)

    async def embed(self, text: str) -> list[float]:
        return await self.inner.embed(text)


def build_ai_provider(settings: Settings) -> AiProvider:
    """設定に応じてプロバイダを選択。キー未設定/接続失敗は呼び出し側でMockにフォールバック可。"""
    if settings.ai_provider in ("local-llm", "ollama", "vllm", "openai-compatible"):
        return LocalOpenAICompatProvider(
            base_url=settings.local_llm_base_url,
            model=settings.local_llm_model,
            embed_model=settings.local_llm_embed_model,
            api_key=settings.local_llm_api_key,
            timeout=settings.local_llm_timeout,
        )
    if settings.ai_provider == "antigravity":
        return AntigravityProvider(
            settings.antigravity_binary,
            settings.antigravity_model,
            settings.antigravity_workdir,
            settings.antigravity_timeout,
            settings.antigravity_max_concurrency,
            settings.antigravity_max_calls_per_hour,
        )
    if settings.ai_provider == "openai" and settings.openai_api_key:
        return OpenAIProvider(settings.openai_api_key)
    if settings.ai_provider == "gemini" and settings.gemini_api_key:
        return GeminiProvider(settings.gemini_api_key)
    if settings.ai_provider == "opencode-cli":
        return OpenCodeCliProvider(
            settings.opencode_binary,
            settings.opencode_provider_id,
            settings.opencode_model_id,
            settings.opencode_vision_model_id,
            settings.opencode_cli_workdir,
            settings.opencode_cli_timeout,
            settings.antigravity_max_concurrency,
            settings.antigravity_max_calls_per_hour,
        )
    if settings.ai_provider == "opencode-cli":
        return OpenCodeCliProvider(
            settings.opencode_cli_binary,
            settings.opencode_cli_config,
            settings.opencode_provider_id,
            settings.opencode_model_id,
            settings.opencode_vision_model_id,
            settings.opencode_agent,
            settings.opencode_cli_workdir,
            settings.opencode_cli_timeout,
            settings.opencode_cli_max_concurrency,
            settings.opencode_cli_max_calls_per_hour,
        )
    if settings.ai_provider == "opencode":
        return OpenCodeProvider(
            settings.opencode_endpoint,
            settings.opencode_provider_id,
            settings.opencode_model_id,
            settings.opencode_vision_model_id,
            settings.opencode_agent,
            settings.opencode_username,
            settings.opencode_password,
        )
    return MockProvider()
