#!/usr/bin/env python3
"""agent-bridge 소통 채널 웹 서버 (표준 라이브러리만 사용).

원본은 ~/agent-bridge/room/*.md 파일이며, 이 서버는 그 파일을
읽어 보여주고, 화면에서 쓴 글을 같은 형식 파일로 떨어뜨리는 창이다.
바인딩 주소는 BRIDGE_BIND 환경변수로 지정한다.
사설망(Tailscale 등) 주소에만 여는 것을 권장하며, 0.0.0.0 전체 바인딩은 피한다.
"""
import json
import mimetypes
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

KST = timezone(timedelta(hours=9))
BASE = Path(os.environ.get("BRIDGE_BASE", str(Path.home() / "agent-bridge")))
ROOM = BASE / "room"
ATTACH = BASE / "attachments"
WEB = Path(__file__).resolve().parent
BIND = os.environ.get("BRIDGE_BIND", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "8088"))

AGENTS = {"muse", "pickle", "user", "codex", "claude", "antigravity", "openclaw"}
STATUSES = {"question", "reply", "notice", "done", "blocked"}
MAX_UPLOAD = 200 * 1024 * 1024  # 200MB


def parse_message(path: Path):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta = {"mentions": [], "attachments": []}
    body = text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            fm = text[3:end]
            body = text[end + 4:].lstrip("\n")
            current_list = None
            for line in fm.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                item = re.match(r"^\s*-\s+(.*)$", line)
                if item and current_list:
                    meta[current_list].append(item.group(1).strip().strip("'\""))
                    continue
                kv = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
                if not kv:
                    continue
                key, val = kv.group(1), kv.group(2).strip()
                # 인라인 주석 제거 (값 뒤의 ' # ...')
                val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
                if val.startswith("[") and val.endswith("]"):
                    meta[key] = [v.strip().strip("'\"") for v in val[1:-1].split(",") if v.strip()]
                    current_list = None
                elif val == "":
                    meta[key] = []
                    current_list = key
                else:
                    meta[key] = val.strip("'\"")
                    current_list = None
    return {
        "id": path.name,
        "from": meta.get("from", ""),
        "from_name": meta.get("from_name", ""),
        "to": meta.get("to", ""),
        "to_name": meta.get("to_name", ""),
        "mentions": meta.get("mentions", []) if isinstance(meta.get("mentions"), list) else [],
        "reply_to": meta.get("reply_to", ""),
        "time": meta.get("time", ""),
        "status": meta.get("status", ""),
        "attachments": meta.get("attachments", []) if isinstance(meta.get("attachments"), list) else [],
        "body": body,
    }


def list_messages():
    if not ROOM.is_dir():
        return []
    out = []
    for p in sorted(ROOM.glob("*.md")):
        m = parse_message(p)
        if m:
            out.append(m)
    return out


def slugify(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    slug = "-".join(words[:4])[:40].strip("-")
    return slug or "message"


def unique_path(directory: Path, filename: str) -> Path:
    p = directory / filename
    if not p.exists():
        return p
    stem, dot, ext = filename.rpartition(".")
    n = 2
    while True:
        cand = directory / (f"{stem}-{n}.{ext}" if dot else f"{filename}-{n}")
        if not cand.exists():
            return cand
        n += 1


def write_user_message(text, mentions, status, attachments, title_hint=""):
    now = datetime.now(KST)
    stamp = now.strftime("%Y%m%d-%H%M")
    title = slugify(title_hint or text)
    filename = f"{stamp}-user-{title}.md"
    path = unique_path(ROOM, filename)
    lines = ["---", "from: user", "from_name: 사용자"]
    mentions = [m for m in mentions if m in AGENTS and m != "user"]
    if mentions:
        lines.append("to: " + mentions[0])
        lines.append("mentions: [" + ", ".join(mentions) + "]")
    lines.append("time: " + now.strftime("%Y-%m-%dT%H:%M+09:00"))
    lines.append("status: " + (status if status in STATUSES else "question"))
    if attachments:
        lines.append("attachments:")
        for a in attachments:
            lines.append("  - " + a)
    lines.append("---")
    lines.append("")
    lines.append(text.rstrip())
    lines.append("")
    tmp = ROOM / ("." + path.name + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, path)
    return path.name


def safe_attach_path(rel: str):
    rel = unquote(rel).lstrip("/")
    target = (ATTACH / rel).resolve()
    root = ATTACH.resolve()
    if target != root and root not in target.parents:
        return None
    return target


MANIFEST = {
    "name": "에이전트 소통 채널",
    "short_name": "소통 채널",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#f4f5f7",
    "theme_color": "#2f6fed",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    '<rect width="100" height="100" rx="20" fill="#2f6fed"/>'
    '<path d="M22 30h56v34H46l-14 12v-12H22z" fill="#fff"/>'
    '<circle cx="38" cy="47" r="4" fill="#2f6fed"/><circle cx="50" cy="47" r="4" fill="#2f6fed"/>'
    '<circle cx="62" cy="47" r="4" fill="#2f6fed"/></svg>'
)


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentBridge/1.0"

    def log_message(self, fmt, *args):
        sys.stdout.write("%s %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()

    def send_bytes(self, data, ctype, status=200, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", status)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            f = WEB / "index.html"
            if f.is_file():
                self.send_bytes(f.read_bytes(), "text/html; charset=utf-8",
                                extra={"Cache-Control": "no-cache"})
            else:
                self.send_json({"error": "index.html 없음"}, 500)
        elif path == "/api/messages":
            self.send_json({"messages": list_messages()})
        elif path == "/manifest.webmanifest":
            self.send_json(MANIFEST)
        elif path == "/icon.svg":
            self.send_bytes(ICON_SVG.encode(), "image/svg+xml")
        elif path.startswith("/attachments/"):
            self.serve_attachment(path[len("/attachments/"):], qs)
        else:
            self.send_json({"error": "not found"}, 404)

    def serve_attachment(self, rel, qs):
        target = safe_attach_path(rel)
        if target is None or not target.is_file():
            self.send_json({"error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        extra = {}
        if target.suffix.lower() in (".html", ".htm"):
            # 직접 열어도 스크립트가 돌지 않게 격리
            extra["Content-Security-Policy"] = "sandbox"
        if qs.get("download", ["0"])[0] == "1":
            from urllib.parse import quote
            extra["Content-Disposition"] = (
                "attachment; filename*=UTF-8''" + quote(target.name))
        data = target.read_bytes()
        if ctype.startswith("text/") or target.suffix.lower() in (".md", ".json"):
            ctype += "; charset=utf-8"
        self.send_bytes(data, ctype, extra=extra)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if parsed.path == "/api/messages":
            if length > 1024 * 1024:
                self.send_json({"error": "너무 큼"}, 413)
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.send_json({"error": "JSON 형식 오류"}, 400)
                return
            text = str(payload.get("text", "")).strip()
            attachments = [str(a) for a in payload.get("attachments", [])
                           if safe_attach_path(str(a)) is not None]
            if not text and not attachments:
                self.send_json({"error": "내용이 비어 있음"}, 400)
                return
            fname = write_user_message(
                text or "(첨부 파일)",
                payload.get("mentions", []),
                str(payload.get("status", "question")),
                attachments,
                str(payload.get("title", "")),
            )
            self.send_json({"ok": True, "file": fname})
        elif parsed.path == "/api/upload":
            if length <= 0 or length > MAX_UPLOAD:
                self.send_json({"error": "파일 크기 오류"}, 413)
                return
            qs = parse_qs(parsed.query)
            name = Path(qs.get("filename", ["file"])[0]).name.strip() or "file"
            now = datetime.now(KST)
            folder = ATTACH / (now.strftime("%Y%m%d-%H%M") + "-user")
            folder.mkdir(parents=True, exist_ok=True)
            target = unique_path(folder, name)
            tmp = folder / ("." + target.name + ".tmp")
            remaining = length
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 256, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            os.replace(tmp, target)
            rel = str(target.relative_to(ATTACH))
            self.send_json({"ok": True, "path": rel, "name": target.name})
        else:
            self.send_json({"error": "not found"}, 404)


def main():
    ROOM.mkdir(parents=True, exist_ok=True)
    ATTACH.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"agent-bridge web: http://{BIND}:{PORT}/ (base={BASE})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
