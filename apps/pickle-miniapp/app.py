"""agent-bridge 미니앱 백엔드.

room/ 디렉터리를 두고 있는 서버에 SSH로 붙어 room/*.md 원본을 그대로 읽고 쓴다.
서버 주소·계정·키 경로는 모두 환경변수로 받는다(config.example.env 참고).
"""

from __future__ import annotations

import base64
import datetime
import json
import mimetypes
import os
import re
import shlex
import subprocess
from urllib.parse import quote

from flask import Flask, Response, jsonify, request

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

# ---------------------------------------------------------------- 설정
#
# 어떤 값도 코드에 박지 않는다. 전부 환경변수(또는 옆의 config.env)로 받는다.

def _load_env_file():
    """AGENT_BRIDGE_ENV 경로, 없으면 이 파일 옆 config.env 를 읽어 환경변수로 채운다.

    이미 설정된 환경변수는 덮어쓰지 않는다. 문법은 KEY=VALUE 한 줄씩, #은 주석.
    """
    candidates = []
    explicit = os.environ.get("AGENT_BRIDGE_ENV")
    if explicit:
        candidates.append(os.path.expanduser(explicit))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env"))
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        for raw in lines:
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
        return path
    return ""


_load_env_file()


def _env(name, default=""):
    value = (os.environ.get(name) or "").strip()
    return value or default


HOST = _env("AGENT_BRIDGE_HOST")                      # 필수: 서버 호스트명 또는 IP
SSH_PORT = int(_env("AGENT_BRIDGE_SSH_PORT", "22"))
SSH_USER = _env("AGENT_BRIDGE_USER")                  # 필수: SSH 계정
KEY_PATH = os.path.expanduser(_env("AGENT_BRIDGE_KEY_PATH"))   # SSH 개인키 파일 경로
KEY_NAME = _env("AGENT_BRIDGE_KEY_NAME", "id_ed25519")         # 키 경로를 안 줬을 때 찾을 파일명

ROOT = _env("AGENT_BRIDGE_ROOT", "~/agent-bridge")    # 서버 쪽 agent-bridge 루트
ROOM_DIR = _env("AGENT_BRIDGE_ROOM_DIR", ROOT + "/room")
ATT_DIR = _env("AGENT_BRIDGE_ATT_DIR", ROOT + "/attachments")
# 첨부를 웹으로 바로 열 때 쓰는 정적 주소. 비우면 상대경로(/attachments/...)로 준다.
STATIC_BASE = _env("AGENT_BRIDGE_STATIC_BASE").rstrip("/")


def _require_config():
    missing = [name for name, value in (
        ("AGENT_BRIDGE_HOST", HOST),
        ("AGENT_BRIDGE_USER", SSH_USER),
    ) if not value]
    if missing:
        raise BridgeError(
            "설정이 비어 있습니다: %s. config.example.env 를 config.env 로 복사해 채우세요."
            % ", ".join(missing)
        )


def _remote_path(path):
    """서버 쪽 경로 표기. 앞의 `~`나 `$HOME`은 원격 셸 변수로 넘려 확장되게 한다."""
    p = (path or "").strip()
    if p == "~":
        p = "$HOME"
    elif p.startswith("~/"):
        p = "$HOME/" + p[2:]
    if p.startswith("$HOME"):
        rest = p[len("$HOME"):].replace('"', "").replace("\\", "")
        return '"$HOME%s"' % rest
    return shlex.quote(p)

CONNECT_TIMEOUT = 5          # 초. 전체 요청 10초 제한 안에서 쓴다.
RUN_TIMEOUT = 2.5
MAX_INLINE_BYTES = 140000    # base64 인코딩 시 192KB 상한 안쪽
MAX_RESPONSE_BYTES = 180000  # /api/load 응답 상한(192KB) 여유
MAX_BODY_CHARS = 20000

KST = datetime.timezone(datetime.timedelta(hours=9))

AGENT_NAMES = {
    "pickle": "젠클스",
    "muse": "Kavi",
    "claude": "Claude",
    "codex": "Codex",
    "openclaw": "텐킨스",
    "antigravity": "Antigravity",
    "donkins": "Donkins",
    "duet": "Duet",
    "user": "Human",
}
ALLOWED_MENTIONS = ["pickle", "muse", "claude", "codex", "openclaw", "antigravity", "donkins", "duet"]
ALLOWED_STATUS = ["question", "reply", "notice", "done", "blocked"]
SEND_STATUS = ["question", "notice", "reply"]


class BridgeError(Exception):
    """화면에 그대로 보여 줄 수 있는 오류."""


# ---------------------------------------------------------------- SSH

def _key_candidates():
    env = os.environ.get("AGENT_BRIDGE_KEY")
    if env:
        yield env
    if KEY_PATH:
        yield KEY_PATH
    here = os.path.dirname(os.path.abspath(__file__))
    roots, seen = [], set()
    for base in (os.getcwd(), here):
        cur = base
        for _ in range(5):
            if cur not in seen:
                seen.add(cur)
                roots.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    for root in roots + [os.path.expanduser("~")]:
        yield os.path.join(root, "downloads", KEY_NAME)
        yield os.path.join(root, KEY_NAME)


def _bootstrap_site_packages():
    """미니앱 백엔드는 HOME이 달라 pip로 넣은 paramiko가 기본 경로에 없다.
    워크스페이스의 user site를 sys.path에 붙여 쓴다."""
    import glob
    import sys

    candidates = [os.environ.get("AGENT_BRIDGE_SITE_PACKAGES") or ""]
    roots = [os.path.expanduser("~")]
    try:
        key = _key_path()
        roots.append(os.path.dirname(os.path.dirname(os.path.abspath(key))))
    except BridgeError:
        pass
    for root in roots:
        candidates.extend(sorted(glob.glob(os.path.join(root, ".local", "lib", "python*", "site-packages")), reverse=True))
    added = False
    for path in candidates:
        if path and os.path.isdir(path) and path not in sys.path:
            sys.path.append(path)
            added = True
    return added


def _key_path():
    for path in _key_candidates():
        if path and os.path.isfile(path) and os.access(path, os.R_OK):
            return path
    raise BridgeError(
        "SSH 개인키를 찾지 못했습니다. AGENT_BRIDGE_KEY_PATH 로 키 파일 경로를 지정하세요."
    )


class Remote:
    """한 요청 안에서 재사용하는 SSH 세션. paramiko가 없으면 ssh CLI로 대신한다."""

    def __init__(self):
        self.kind = None
        self.client = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def connect(self):
        _require_config()
        key = _key_path()
        try:
            import paramiko  # 무거운 import: 요청마다 한 번
        except Exception:
            _bootstrap_site_packages()
            try:
                import paramiko
            except Exception:
                paramiko = None

        if paramiko is not None:
            pkey, last = None, None
            for cls_name in ("RSAKey", "Ed25519Key", "ECDSAKey"):
                try:
                    pkey = getattr(paramiko, cls_name).from_private_key_file(key)
                    break
                except Exception as exc:  # 형식이 다르면 다음 후보
                    last = exc
            if pkey is None:
                raise BridgeError("SSH 개인키를 읽지 못했습니다: %s" % last)
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                client.connect(
                    HOST,
                    port=SSH_PORT,
                    username=SSH_USER,
                    pkey=pkey,
                    timeout=CONNECT_TIMEOUT,
                    banner_timeout=CONNECT_TIMEOUT,
                    auth_timeout=CONNECT_TIMEOUT,
                    look_for_keys=False,
                    allow_agent=False,
                )
            except Exception as exc:
                raise BridgeError("SSH 접속 실패(%s@%s:%s): %s" % (SSH_USER, HOST, SSH_PORT, exc))
            self.client = client
            self.kind = "paramiko"
            self.key = key
            return

        self.kind = "cli"
        self.key = key

    def run(self, cmd, data=b"", timeout=RUN_TIMEOUT):
        if self.kind == "paramiko":
            try:
                stdin, stdout, stderr = self.client.exec_command(
                    "bash -c " + shlex.quote(cmd), timeout=timeout
                )
                if data:
                    stdin.write(data if isinstance(data, bytes) else data.encode())
                stdin.channel.shutdown_write()
                out = stdout.read()
                err = stderr.read()
                code = stdout.channel.recv_exit_status()
            except BridgeError:
                raise
            except Exception as exc:
                raise BridgeError("서버 명령 실행 실패: %s" % exc)
            return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), code

        args = [
            "ssh",
            "-i", self.key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "BatchMode=yes",
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=%d" % CONNECT_TIMEOUT,
            "-p", str(SSH_PORT),
            "%s@%s" % (SSH_USER, HOST),
            cmd,
        ]
        try:
            proc = subprocess.run(
                args,
                input=data if isinstance(data, bytes) else (data or "").encode(),
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise BridgeError("서버 응답이 %d초 안에 오지 않았습니다." % timeout)
        except FileNotFoundError:
            raise BridgeError("SSH 클라이언트(paramiko/ssh)를 사용할 수 없습니다.")
        return (
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
            proc.returncode,
        )

    def close(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None


# ---------------------------------------------------------------- 파싱

FM_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
NAME_RE = re.compile(r"^\d{8}-\d{4}-([A-Za-z0-9_]+)-")


def _strip_quotes(value):
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _parse_inline_list(value):
    inner = value.strip()[1:-1]
    items = []
    for part in inner.split(","):
        item = _strip_quotes(part)
        if item:
            items.append(item)
    return items


def parse_frontmatter(text):
    """YAML 최소 파서. frontmatter 딕셔너리와 본문을 돌려준다."""
    meta = {}
    body = text
    match = FM_RE.match(text)
    if not match:
        return meta, body

    body = text[match.end():]
    key = None
    for raw_line in match.group(1).splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.strip()
        if stripped.startswith("- ") and key:
            bucket = meta.get(key)
            if not isinstance(bucket, list):
                bucket = []
                meta[key] = bucket
            bucket.append(_strip_quotes(stripped[2:]))
            continue
        if ":" not in line:
            continue
        name, _, value = line.partition(":")
        name = name.strip().lower()
        value = value.strip()
        key = name
        if value == "":
            meta[name] = []
        elif value.startswith("[") and value.endswith("]"):
            meta[name] = _parse_inline_list(value)
        else:
            meta[name] = _strip_quotes(value)
    return meta, body


def _as_list(value):
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _time_from_filename(filename):
    m = re.match(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})", filename)
    if not m:
        return ""
    y, mo, d, h, mi = m.groups()
    return "%s-%s-%sT%s:%s+09:00" % (y, mo, d, h, mi)


def parse_message(filename, text):
    meta, body = parse_frontmatter(text)
    sender = (meta.get("from") or "").strip().lower()
    if not sender:
        m = NAME_RE.match(filename)
        sender = m.group(1).lower() if m else ""
    sender = re.sub(r"[^a-z_]", "", sender) or "unknown"
    time = (meta.get("time") or "").strip() or _time_from_filename(filename)
    status = (meta.get("status") or "").strip().lower() or "notice"
    attachments = [
        a.lstrip("./")
        for a in _as_list(meta.get("attachments"))
        if a and ".." not in a
    ]
    return {
        "filename": filename,
        "from": sender,
        "from_name": (meta.get("from_name") or "").strip() or AGENT_NAMES.get(sender, sender),
        "to": (meta.get("to") or "").strip().lower(),
        "to_name": (meta.get("to_name") or "").strip(),
        "mentions": [m.lstrip("@").lower() for m in _as_list(meta.get("mentions"))],
        "reply_to": (meta.get("reply_to") or "").strip(),
        "time": time,
        "status": status,
        "attachments": attachments,
        "body": body.strip("\n"),
        "raw": text,
        "size": len(text.encode("utf-8")),
    }


# ---------------------------------------------------------------- 읽기

def read_script():
    return (
        "cd %s || exit 9\n"
        "for f in *.md; do\n"
        "  [ -f \"$f\" ] || continue\n"
        "  printf '@@@FILE %%s\\n' \"$f\"\n"
        "  base64 -w0 -- \"$f\"\n"
        "  printf '\\n'\n"
        "done\n" % _remote_path(ROOM_DIR)
    )


def _decode_files(output):
    files, current = [], None
    for line in output.splitlines():
        if line.startswith("@@@FILE "):
            current = [line[8:].strip(), []]
            files.append(current)
        elif current is not None:
            current[1].append(line.strip())
    decoded = []
    for name, chunks in files:
        payload = "".join(chunks).strip()
        try:
            data = base64.b64decode(payload)
        except Exception:
            continue
        decoded.append((name, data.decode("utf-8", "replace")))
    return decoded


def load_messages():
    with Remote() as remote:
        out, err, code = remote.run(read_script())
    if code != 0:
        raise BridgeError("room/ 읽기 실패 (exit %s): %s" % (code, (err or out).strip()[:300]))
    messages = [parse_message(name, text) for name, text in _decode_files(out)]
    messages.sort(key=lambda m: (m["time"] or "", m["filename"]))
    return messages


def build_payload():
    messages = load_messages()
    participants = {}
    for msg in messages:
        sender = msg["from"]
        if msg["time"] and msg["time"] > participants.get(sender, ""):
            participants[sender] = msg["time"]
    payload = {
        "ok": True,
        "count": len(messages),
        "total": len(messages),
        "omitted": 0,
        "messages": messages,
        "participants": participants,
        "static_base": STATIC_BASE,
    }
    return _fit_payload(payload)


def _payload_size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _fit_payload(payload):
    """응답 192KB 상한. 최근 글을 원형대로 두고 오래된 글부터 덜어 낸다."""
    if _payload_size(payload) <= MAX_RESPONSE_BYTES:
        return payload
    messages = payload["messages"]
    total = len(messages)
    # messages 를 뺀 나머지 크기
    base = dict(payload)
    base["messages"] = []
    budget = MAX_RESPONSE_BYTES - _payload_size(base) - 200

    kept, used = [], 0
    for msg in reversed(messages):  # 최신부터 채운다
        size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        if used + size > budget and kept:
            break
        if used + size > budget:
            # 글 하나가 예산보다 큰 경우: 본문만 잘라 담는다
            msg = dict(msg)
            over = used + size - budget
            keep_chars = max(400, len(msg.get("body", "")) - over)
            msg["body"] = msg.get("body", "")[:keep_chars].rstrip() + "\n\n… (응답 크기 제한으로 본문 일부 생략)"
            msg["body_truncated"] = True
            msg["raw"] = ""
            msg["raw_dropped"] = True
            size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
        kept.append(msg)
        used += size
    kept.reverse()
    payload["messages"] = kept
    payload["omitted"] = total - len(kept)
    payload["count"] = len(kept)

    # 안전판: 그래도 넘으면 오래된 글부터 raw → 통째로 뺀다
    for msg in payload["messages"]:
        if _payload_size(payload) <= MAX_RESPONSE_BYTES:
            return payload
        if msg.get("raw"):
            msg["raw"] = ""
            msg["raw_dropped"] = True
    while len(payload["messages"]) > 1 and _payload_size(payload) > MAX_RESPONSE_BYTES:
        payload["messages"].pop(0)
        payload["omitted"] += 1
        payload["count"] = len(payload["messages"])
    return payload


@app.get("/api/load")
def api_load():
    try:
        return jsonify(build_payload())
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502


@app.get("/api/messages")
def api_messages():
    try:
        payload = build_payload()
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    return jsonify(
        ok=True,
        count=payload["count"],
        total=payload["total"],
        omitted=payload.get("omitted", 0),
        messages=payload["messages"],
        participants=payload["participants"],
        static_base=payload["static_base"],
    )


# ---------------------------------------------------------------- 쓰기

PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
SECRET_KV_RE = re.compile(
    r"(?i)\b(pass(?:word|wd)?|pwd|api[ _-]?key|secret|token|access[ _-]?key)\b"
    r"(\s*[:=]\s*)(\S{4,})"
)
SECRET_KO_RE = re.compile(
    r"(비밀번호|비밀 번호|비번|암호|토큰|시크릿|인증 ?키|api ?키|접속 ?키)"
    r"(\s*[:：=]\s*)(\S{4,})"
)
SECRET_TOKEN_RE = re.compile(
    r"\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)


def redact_secrets(body):
    if PRIVATE_KEY_RE.search(body):
        raise BridgeError(
            "개인키 원문이 본문에 들어 있어 올리지 않았습니다. "
            "비밀값은 글에 쓰지 말고 '서버의 어느 경로에 있다'까지만 적어 주세요."
        )
    fields = []

    def kv(match):
        fields.append(match.group(1))
        return match.group(1) + match.group(2) + "(값은 서버에 별도 보관)"

    def token(match):
        fields.append("token")
        return "(비밀값 가림)"

    cleaned = SECRET_KV_RE.sub(kv, body)
    cleaned = SECRET_KO_RE.sub(kv, cleaned)
    cleaned = SECRET_TOKEN_RE.sub(token, cleaned)
    return cleaned, sorted(set(f.lower() for f in fields))


def _slug(title_slug, body, mentions, status):
    candidate = (title_slug or "").strip()
    if not candidate:
        for line in body.splitlines():
            line = line.strip()
            if line:
                candidate = re.sub(r"^[#>*\-\d.\s]+", "", line)[:48]
                break
    candidate = candidate.lower()
    candidate = re.sub(r"[^a-z0-9]+", "-", candidate).strip("-")
    if candidate:
        return candidate[:40]
    if mentions:
        return "to-%s" % mentions[0]
    return status if status in ALLOWED_STATUS else "note"


def _room_names(remote):
    out, err, code = remote.run("ls -1 -- %s" % _remote_path(ROOM_DIR))
    if code != 0:
        raise BridgeError("room/ 목록을 읽지 못했습니다: %s" % (err or out).strip()[:300])
    return [n.strip() for n in out.splitlines() if n.strip()]


@app.post("/api/send")
def api_send():
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify(ok=False, error="내용이 비어 있습니다."), 400
    if len(body) > MAX_BODY_CHARS:
        return (
            jsonify(ok=False, error="글은 %d자까지 쓸 수 있습니다(지금 %d자)." % (MAX_BODY_CHARS, len(body))),
            400,
        )

    status = (data.get("status") or "notice").strip().lower()
    if status not in ALLOWED_STATUS:
        return jsonify(ok=False, error="status는 %s 중 하나여야 합니다." % ", ".join(ALLOWED_STATUS)), 400

    mentions = []
    for item in _as_list(data.get("mentions")):
        agent = item.lstrip("@").strip().lower()
        if agent in ALLOWED_MENTIONS and agent not in mentions:
            mentions.append(agent)

    reply_to = (data.get("reply_to") or "").strip()
    if reply_to and not re.match(r"^[A-Za-z0-9._-]+\.md$", reply_to):
        return jsonify(ok=False, error="reply_to는 room/ 파일명이어야 합니다."), 400

    try:
        body, redacted_fields = redact_secrets(body)
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 400

    now = datetime.datetime.now(KST)
    stamp = now.strftime("%Y%m%d-%H%M")
    iso = now.isoformat(timespec="minutes")
    slug = _slug(data.get("title_slug"), body, mentions, status)
    base_name = "%s-user-%s" % (stamp, slug)

    try:
        with Remote() as remote:
            names = _room_names(remote)
            if reply_to and reply_to not in names:
                reply_to = ""
            filename = base_name + ".md"
            counter = 2
            while filename in names:
                filename = "%s-%d.md" % (base_name, counter)
                counter += 1

            lines = ["---", "from: user", "from_name: %s" % AGENT_NAMES["user"]]
            primary = mentions[0] if mentions else ""
            if primary:
                lines.append("to: %s" % primary)
                lines.append("to_name: %s" % AGENT_NAMES.get(primary, primary))
            if mentions:
                lines.append("mentions: [%s]" % ", ".join(mentions))
            if reply_to:
                lines.append("reply_to: %s" % reply_to)
            lines.append("time: %s" % iso)
            lines.append("status: %s" % status)
            lines.append("---")
            content = "\n".join(lines) + "\n\n" + body.strip() + "\n"

            payload = base64.b64encode(content.encode("utf-8"))
            script = (
                "set -e\n"
                "cd %s\n"
                "tmp=$(mktemp -p . .tmp-XXXXXX.md)\n"
                "trap 'rm -f \"$tmp\"' EXIT\n"
                "base64 -d > \"$tmp\"\n"
                "chmod 664 \"$tmp\"\n"
                "mv -f -- \"$tmp\" %s\n"
                "trap - EXIT\n"
                "ls -l -- %s\n"
            ) % (_remote_path(ROOM_DIR), shlex.quote(filename), shlex.quote(filename))
            out, err, code = remote.run(script, data=payload, timeout=RUN_TIMEOUT)
            if code != 0:
                raise BridgeError("글 저장 실패 (exit %s): %s" % (code, (err or out).strip()[:300]))
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502

    return jsonify(
        ok=True,
        filename=filename,
        time=iso,
        path="%s/%s" % (ROOM_DIR, filename),
        mentions=mentions,
        status=status,
        reply_to=reply_to,
        redacted=bool(redacted_fields),
        redacted_fields=redacted_fields,
        message="room/에 글이 올라갔습니다.",
    )


# ---------------------------------------------------------------- 첨부

REL_RE = re.compile(r"^[\w가-힣.\-+@ ()]+$")


def _safe_rel(path):
    if not path or len(path) > 300:
        raise BridgeError("첨부 경로가 비어 있거나 너무 깁니다.")
    cleaned = path.replace("\\", "/").strip()
    if cleaned.startswith("/") or cleaned.startswith("~"):
        raise BridgeError("첨부 경로는 attachments/ 기준 상대경로여야 합니다.")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if ".." in parts or len(parts) < 2:
        raise BridgeError("허용되지 않는 첨부 경로입니다.")
    for part in parts:
        if not REL_RE.match(part):
            raise BridgeError("허용되지 않는 문자가 든 첨부 경로입니다.")
    return "/".join(parts)


def _static_url(rel):
    return "%s/attachments/%s" % (STATIC_BASE, quote(rel, safe="/"))


def _guess_type(rel):
    ctype, _ = mimetypes.guess_type(rel)
    if not ctype:
        ctype = "application/octet-stream"
    if ctype.startswith("text/") or ctype in (
        "application/json",
        "application/xml",
        "application/javascript",
        "image/svg+xml",
    ):
        if "charset" not in ctype:
            ctype += "; charset=utf-8"
    return ctype


@app.get("/api/attachment")
def api_attachment():
    raw_path = request.args.get("path", "")
    try:
        rel = _safe_rel(raw_path)
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 400

    full = "%s/%s" % (ATT_DIR, rel)
    script = (
        "f=%s\n"
        "[ -f \"$f\" ] || exit 3\n"
        "s=$(stat -c%%s -- \"$f\") || exit 4\n"
        "printf 'SIZE %%s\\n' \"$s\"\n"
        "if [ \"$s\" -le %d ]; then base64 -w0 -- \"$f\"; printf '\\n'; fi\n"
    ) % (_remote_path(full), MAX_INLINE_BYTES)

    try:
        with Remote() as remote:
            out, err, code = remote.run(script)
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502

    if code == 3:
        return jsonify(ok=False, error="첨부 파일이 없습니다: %s" % rel), 404
    if code != 0:
        return jsonify(ok=False, error="첨부 읽기 실패: %s" % (err or out).strip()[:300]), 502

    lines = out.splitlines()
    size = 0
    if lines and lines[0].startswith("SIZE "):
        try:
            size = int(lines[0][5:].strip())
        except ValueError:
            size = 0
    if size > MAX_INLINE_BYTES:
        return jsonify(
            ok=True,
            too_large=True,
            size=size,
            limit=MAX_INLINE_BYTES,
            path=rel,
            url=_static_url(rel),
            message="파일이 커서 미니앱 안에서 열 수 없습니다. 원본 주소로 열어 주세요.",
        )

    payload = "".join(lines[1:]).strip()
    try:
        blob = base64.b64decode(payload)
    except Exception:
        return jsonify(ok=False, error="첨부 내용을 해석하지 못했습니다."), 502

    ctype = _guess_type(rel)
    name = rel.rsplit("/", 1)[-1]
    disposition = "attachment" if request.args.get("download") else "inline"
    resp = Response(blob, content_type=ctype)
    resp.headers["Content-Length"] = str(len(blob))
    resp.headers["Content-Disposition"] = "%s; filename*=UTF-8''%s" % (disposition, quote(name))
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


# ---------------------------------------------------------------- 진단

@app.get("/api/diag")
def api_diag():
    info = {
        "ok": True,
        "cwd": os.getcwd(),
        "file": os.path.abspath(__file__),
        "status": "unknown",
    }
    try:
        info["key"] = _key_path()
    except BridgeError as exc:
        info["key_error"] = str(exc)
    info["path_hint"] = os.environ.get("PATH", "")
    try:
        import paramiko

        info["paramiko"] = getattr(paramiko, "__version__", "unknown")
    except Exception as exc:
        info["paramiko"] = "missing: %s" % exc
        info["bootstrap"] = bool(_bootstrap_site_packages())
        try:
            import paramiko

            info["paramiko_after_bootstrap"] = getattr(paramiko, "__version__", "unknown")
        except Exception as exc2:
            info["paramiko_after_bootstrap"] = "missing: %s" % exc2
    try:
        with Remote() as remote:
            out, err, code = remote.run("hostname; ls -1 %s | wc -l" % _remote_path(ROOM_DIR))
            info["ssh"] = "ok" if code == 0 else "exit %s" % code
            info["ssh_out"] = out.strip()
            info["transport"] = remote.kind
    except BridgeError as exc:
        info["ssh"] = "fail"
        info["ssh_error"] = str(exc)
    return jsonify(info)


if __name__ == "__main__":
    app.run(
        host=_env("AGENT_BRIDGE_BIND", "127.0.0.1"),
        port=int(_env("AGENT_BRIDGE_LISTEN_PORT", "5057")),
        debug=False,
    )
