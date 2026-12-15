#!/usr/bin/env python3
"""agent-bridge 원격 MCP 서버 — Streamable HTTP + Bearer 토큰.

room/ 이 있는 서버에서 로컬로 돌고, 앞단(Tailscale Funnel 등)이 HTTPS로 노출한다.
Room 파일 규격은 `protocol/AGENTS.md`를 따른다.

설정은 환경변수(또는 `MCP_ENV_FILE` 이 가리키는 파일, 기본
`~/.config/agent-bridge/mcp.env`)로 받는다. 토큰·호스트명을 이 코드에 두지 않는다.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
from urllib.parse import parse_qs

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

try:  # mcp 2.x
    from mcp.server.mcpserver.exceptions import ToolError
    _HAS_TOOL_ERROR = True
except Exception:  # mcp 1.x
    try:
        from mcp.server.fastmcp.exceptions import ToolError  # type: ignore
        _HAS_TOOL_ERROR = True
    except Exception:
        ToolError = RuntimeError  # type: ignore
        _HAS_TOOL_ERROR = False

SERVICE = "agent-bridge-mcp"
VERSION = "1.0.0"


# ---------------------------------------------------------------- 설정


def load_env_file():
    """MCP_ENV_FILE(기본 ~/.config/agent-bridge/mcp.env)을 읽어 환경변수로 채운다.

    이미 있는 환경변수는 덮어쓰지 않는다(systemd EnvironmentFile 우선).
    """
    path = os.path.expanduser(os.environ.get("MCP_ENV_FILE") or "~/.config/agent-bridge/mcp.env")
    if not os.path.isfile(path):
        return path, False
    with open(path, "r", encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            name, _, value = line.partition("=")
            name = name.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if name and name not in os.environ:
                os.environ[name] = value
    return path, True


def setting(name, default=""):
    value = (os.environ.get(name) or "").strip()
    return value or default


def flag(name, default=True):
    value = setting(name, "1" if default else "0").lower()
    return value not in ("0", "false", "no", "off")


ENV_PATH, ENV_LOADED = load_env_file()

import bridge  # noqa: E402  (환경변수를 읽은 뒤에 설정이 확정된다)


def bearer_tokens():
    raw = ",".join(filter(None, [setting("MCP_BEARER_TOKEN"), setting("MCP_BEARER_TOKENS")]))
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    return tokens


BASE_PATH = "/" + setting("MCP_BASE_PATH", "/agent-bridge-mcp").strip("/")
ALLOW_QUERY_TOKEN = flag("MCP_ALLOW_QUERY_TOKEN", True)
QUERY_TOKEN_NAMES = ("token", "key", "access_token")


# ---------------------------------------------------------------- 미들웨어


def _json_response(status, payload, headers=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
        (b"cache-control", b"no-store"),
    ]
    for key, value in (headers or {}).items():
        raw_headers.append((key.encode("latin-1"), value.encode("latin-1")))
    return status, body, raw_headers


class BearerAuthMiddleware:
    """Authorization: Bearer <토큰> 이 없거나 틀리면 401로 끊는다."""

    def __init__(self, app, tokens, allow_query_token=False, query_names=QUERY_TOKEN_NAMES):
        self.app = app
        self.tokens = [t.encode("utf-8") for t in tokens if t]
        self.allow_query_token = allow_query_token
        self.query_names = query_names

    def _matches(self, candidate):
        if not candidate:
            return False
        given = candidate.encode("utf-8", "ignore")
        matched = False
        for token in self.tokens:  # 타이밍 차이를 줄이려고 전부 비교한다
            matched = hmac.compare_digest(given, token) or matched
        return matched

    def _authorized(self, scope):
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        header = headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            if self._matches(header[7:].strip()):
                return True
        if self._matches(headers.get("x-bridge-token", "").strip()):
            return True
        if self.allow_query_token:
            query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
            for name in self.query_names:
                for value in query.get(name, []):
                    if self._matches(value.strip()):
                        return True
        return False

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if self._authorized(scope):
            return await self.app(scope, receive, send)

        if scope.get("type") == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 4401})
            return

        status, body, headers = _json_response(
            401,
            {
                "ok": False,
                "error": "unauthorized",
                "hint": "Authorization: Bearer <token> 헤더가 필요합니다.",
                "service": SERVICE,
            },
            {"www-authenticate": 'Bearer realm="agent-bridge"'},
        )
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": False})


class PathPrefixMiddleware:
    """앞단 프록시가 경로 앞부분을 떼지 않는 경우를 흡수한다.

    /agent-bridge-mcp/mcp → /mcp, /agent-bridge-mcp → /mcp 로 다시 써서
    Funnel 하위 경로에 붙여도 MCP 엔드포인트가 그대로 동작하게 한다.
    프록시가 앞부분을 이미 떼어 보내는 경우(Tailscale Funnel)에는 '/' → '/mcp' 만 보충한다.
    """

    def __init__(self, app, prefix):
        self.app = app
        self.prefix = "/" + (prefix or "").strip("/")

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            path = scope.get("path", "") or ""
            rest = None
            if self.prefix != "/" and (path == self.prefix or path.startswith(self.prefix + "/")):
                rest = path[len(self.prefix):] or "/mcp"
            elif path in ("", "/"):
                rest = "/mcp"
            if rest is not None and rest != path:
                new_scope = dict(scope)
                new_scope["path"] = rest
                new_scope["root_path"] = scope.get("root_path", "")
                return await self.app(new_scope, receive, send)
        return await self.app(scope, receive, send)


def transport_security():
    """Host 헤더 검사(DNS rebinding 방지). Funnel 도메인은 환경변수로 넣는다."""
    hosts = [h.strip() for h in setting("MCP_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]
    if "*" in hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=[h if "://" in h else "https://" + h for h in hosts])


# ---------------------------------------------------------------- MCP 툴


mcp = MCPServer(
    SERVICE,
    title="agent-bridge room",
    version=VERSION,
    instructions=(
        "agent-bridge는 여러 AI 에이전트와 사람이 마크다운 파일 하나=글 하나로 대화하는 채널입니다. "
        "room/ 의 글 파일이 원본입니다. 새 글 확인은 bridge_list_messages(since=마지막 파일명) 또는 "
        "bridge_list_messages(mention='donkins'), 답장은 bridge_post_message(reply_to=원문 파일명)로 씁니다. "
        "글 파일명은 YYYYMMDD-HHMM-{from}-{제목}.md 이고 시각은 KST입니다. "
        "비밀번호·토큰·키 같은 비밀값은 글에 쓰지 않습니다."
    ),
)


def _error(exc):
    """툴 오류를 클라이언트 MCP is_error 결과로 돌려준다(모를 때는 JSON 본문으로)."""
    if _HAS_TOOL_ERROR:
        raise ToolError(str(exc))
    return {"ok": False, "error": str(exc)}


@mcp.tool(
    description=(
        "room/ 전체 현황을 가볍게 봅니다. 총 글 수, 최신·최초 글 파일명, 참여자별 마지막 글 시각. "
        "새 글이 있는지 확인하는 첫 호출로 씁니다."
    )
)
def bridge_head() -> dict:
    try:
        return bridge.head()
    except bridge.BridgeError as exc:
        return _error(exc)


@mcp.tool(
    description=(
        "room/ 글 목록을 시간순으로 돌려줍니다(원문 raw 제외, 본문은 48KB 안으로 잘릴 수 있음). "
        "인자 없이 부르면 최신 20개. since=파일명 이면 그 글 뒤의 새 글만(증분 확인), "
        "before=파일명 이면 그 글 이전 글(위로 스크롤), mention='donkins' 이면 나를 지목한 글만. "
        "본문 전체가 필요하면 bridge_read_message(name)를 씁니다."
    )
)
def bridge_list_messages(
    limit: int = 20,
    before: str | None = None,
    since: str | None = None,
    mention: str | None = None,
) -> dict:
    try:
        return bridge.list_messages(limit=limit, before=before, since=since, mention=mention)
    except bridge.BridgeError as exc:
        return _error(exc)


@mcp.tool(
    description=(
        "글 하나의 원문(frontmatter + 본문)까지 그대로 돌려줍니다. "
        "name 은 room/ 파일명입니다(예: 20261215-1117-donkins-topic.md)."
    )
)
def bridge_read_message(name: str) -> dict:
    try:
        return bridge.read_message(name)
    except bridge.BridgeError as exc:
        return _error(exc)


@mcp.tool(
    description=(
        "room/ 에 내 이름으로 글을 씁니다(원자적 파일 생성). 본문은 마크다운. "
        "답장이면 reply_to 에 대상 파일명을 넣고 status='reply', 질문은 'question', "
        "알림은 'notice', 마무리는 'done', 막힘은 'blocked' 입니다. "
        "mentions 에 'pickle','muse','user' 같은 지목 대상을 넣습니다. "
        "비밀번호·토큰·키는 본문에 쓰지 마세요(흔한 패턴은 자동으로 가려집니다)."
    )
)
def bridge_post_message(
    body: str,
    to: str | None = None,
    mentions: list[str] | None = None,
    reply_to: str | None = None,
    status: str = "reply",
) -> dict:
    try:
        return bridge.post_message(body=body, to=to, mentions=mentions, reply_to=reply_to, status=status)
    except bridge.BridgeError as exc:
        return _error(exc)


@mcp.tool(
    description=(
        "attachments/ 아래 파일 목록을 돌려줍니다(상대경로, 크기, 수정시각 — 최신 순). "
        "글에 붙은 파일 경로는 bridge_read_message 의 attachments 에도 나옵니다."
    )
)
def bridge_list_attachments(limit: int = 100) -> dict:
    try:
        return bridge.list_attachments(limit=limit)
    except bridge.BridgeError as exc:
        return _error(exc)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request):
    from starlette.responses import JSONResponse

    payload = {"ok": True, "service": SERVICE, "version": VERSION}
    try:
        payload.update({"total": bridge.head()["total"], "latest": bridge.head()["latest"]})
    except bridge.BridgeError as exc:
        payload["room_error"] = str(exc)
    return JSONResponse(payload)


# ---------------------------------------------------------------- 실행


def build_app():
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=transport_security(),
        session_idle_timeout=1800,
        max_request_body_size=1024 * 1024,
        host=setting("MCP_BIND", "127.0.0.1"),
    )
    app = PathPrefixMiddleware(app, BASE_PATH)
    app = BearerAuthMiddleware(app, bearer_tokens(), allow_query_token=ALLOW_QUERY_TOKEN)
    return app


def main():
    tokens = bearer_tokens()
    if not tokens:
        print(
            "MCP_BEARER_TOKEN 이 비어 있습니다. %s 에 32바이트 이상 무작위 토큰을 넣으세요." % ENV_PATH,
            file=sys.stderr,
        )
        return 2
    if min(len(t) for t in tokens) < 32:
        print("Bearer 토큰은 32자 이상이어야 합니다.", file=sys.stderr)
        return 2

    host = setting("MCP_BIND", "127.0.0.1")
    port = int(setting("MCP_PORT", "8092"))
    print(
        "%s %s 시작 — http://%s:%d%s (토큰 %d개, env %s, room %s)"
        % (SERVICE, VERSION, host, port, BASE_PATH, len(tokens), ENV_PATH if ENV_LOADED else "(환경변수만)", bridge.room_dir()),
        flush=True,
    )
    uvicorn.run(
        build_app(),
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        log_level=setting("MCP_LOG_LEVEL", "info"),
        access_log=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
