"""agent-bridge 미니앱 백엔드.

room/ 디렉터리를 두고 있는 서버에 SSH로 붙어 room/*.md 원본을 그대로 읽고 쓴다.
서버 주소·계정·키 경로는 모두 환경변수로 받는다(config.example.env 참고).
"""

from __future__ import annotations

import base64
import bisect
import datetime
import hashlib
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

LIST_LIMIT_DEFAULT = 20      # 처음 보여 줄 글 수
LIST_LIMIT_MAX = 100
TARGET_BYTES = 48 * 1024     # 목록 응답 목표(앱 initialData 64KB 안쪽 여유)
HARD_CAP_BYTES = 64 * 1024   # 절대 상한 — 앱이 첫 화면으로 받아 주는 크기
MAX_RAW_BYTES = 150000       # api/message 가 돌려주는 원문 상한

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
#
# room/ 파일명이 YYYYMMDD-HHMM- 로 시작하므로 이름 사전순 = 시간순이다.
# 그래서 목록(ls)만 먼저 받고, 화면에 필요한 파일만 골라 읽는다.

NAME_ARG_RE = re.compile(r"^[A-Za-z0-9._-]+\.md$")


def _arg_int(name, default, low=1, high=LIST_LIMIT_MAX):
    try:
        value = int(request.args.get(name, ""))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _json_size(obj):
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def names_sig(names):
    return hashlib.md5("\n".join(names).encode("utf-8")).hexdigest()[:16]


def names_script():
    """room/ 의 md 파일명만. 내용은 읽지 않는다."""
    return (
        "export LC_ALL=C\n"
        "cd %s || exit 9\n"
        "ls -1 -- *.md 2>/dev/null\n"
        "exit 0\n"
    ) % _remote_path(ROOM_DIR)


def list_names(remote):
    out, err, code = remote.run(names_script())
    if code != 0:
        raise BridgeError(
            "room/ 목록을 읽지 못했습니다 (exit %s): %s" % (code, (err or out).strip()[:300])
        )
    return sorted({line.strip() for line in out.splitlines() if line.strip().endswith(".md")})


def pick_command(mode, since, before, limit):
    """서버 쪽에서 고를 파일 범위. 파일명 사전순 = 시간순."""
    if mode == "since":
        return "awk -v s=" + shlex.quote(since) + " '$0 > s'"
    if mode == "before":
        return "awk -v b=" + shlex.quote(before) + " '$0 < b' | tail -n " + str(int(limit))
    return "tail -n " + str(int(limit))


def fetch_script(mode="latest", since="", before="", limit=LIST_LIMIT_DEFAULT):
    """한 번의 SSH 명령으로 ① 전체 파일명 ② 고른 파일의 내용(base64)을 같이 받는다."""
    listing = "ls -1 -- *.md 2>/dev/null"
    return (
        "export LC_ALL=C\n"
        "cd " + _remote_path(ROOM_DIR) + " || exit 9\n"
        "printf '@@@NAMES\\n'\n"
        + listing + "\n"
        "printf '@@@FILES\\n'\n"
        + listing + " | " + pick_command(mode, since, before, limit) + " | while IFS= read -r f; do\n"
        "  [ -f \"$f\" ] || continue\n"
        "  printf '@@@FILE %s\\n' \"$f\"\n"
        "  base64 -w0 -- \"$f\"\n"
        "  printf '\\n'\n"
        "done\n"
        "exit 0\n"
    )


def fetch_room(remote, mode="latest", since="", before="", limit=LIST_LIMIT_DEFAULT):
    """파일명 목록과 고른 파일들을 한 번에 받아 돌려준다."""
    out, err, code = remote.run(fetch_script(mode, since, before, limit))
    if code != 0:
        raise BridgeError("room/ 읽기 실패 (exit %s): %s" % (code, (err or out).strip()[:300]))
    names_part, _, files_part = out.partition("@@@FILES")
    names = sorted({line.strip() for line in names_part.splitlines() if line.strip().endswith(".md")})
    found = dict(_decode_files(files_part))
    messages = [parse_message(name, text) for name, text in found.items()]
    messages.sort(key=lambda m: m["filename"])
    return names, messages


def read_script(names):
    quoted = " ".join(shlex.quote(n) for n in names)
    return (
        "cd %s || exit 9\n"
        "for f in %s; do\n"
        "  [ -f \"$f\" ] || continue\n"
        "  printf '@@@FILE %%s\\n' \"$f\"\n"
        "  base64 -w0 -- \"$f\"\n"
        "  printf '\\n'\n"
        "done\n"
        "exit 0\n"
    ) % (_remote_path(ROOM_DIR), quoted)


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


def read_messages(remote, names):
    """이름 목록에 든 파일만 한 번에 읽어 파싱한다. 오름차순으로 돌려준다."""
    if not names:
        return []
    out, err, code = remote.run(read_script(names))
    if code != 0:
        raise BridgeError("room/ 읽기 실패 (exit %s): %s" % (code, (err or out).strip()[:300]))
    found = dict(_decode_files(out))
    messages = []
    for name in names:
        text = found.get(name)
        if text is None:
            continue
        messages.append(parse_message(name, text))
    messages.sort(key=lambda m: (m["time"] or "", m["filename"]))
    return messages


def participants_from_names(names):
    """파일명만으로 참여자별 마지막 글 시각을 만든다(내용 안 읽고 전체 참여자 파악)."""
    people = {}
    for name in names:
        match = NAME_RE.match(name)
        sender = re.sub(r"[^a-z_]", "", match.group(1).lower()) if match else ""
        stamp = _time_from_filename(name)
        if sender and stamp and stamp > people.get(sender, ""):
            people[sender] = stamp
    return people


def _brief(msg):
    """목록용: 원문(raw)은 빼고, 필요하면 api/message 로 받게 표시만 남긴다."""
    brief = dict(msg)
    raw = brief.pop("raw", "") or ""
    brief["has_raw"] = bool(raw)
    return brief


def list_payload(names, messages, limit, has_more, latest_hint="", oldest_hint=""):
    people = participants_from_names(names)
    for msg in messages:
        sender, stamp = msg["from"], msg["time"]
        if stamp and stamp > people.get(sender, ""):
            people[sender] = stamp
    payload = {
        "ok": True,
        "messages": [_brief(m) for m in messages],
        "participants": people,
        "static_base": STATIC_BASE,
        "total": len(names),
        "limit": limit,
        "names_sig": names_sig(names),
    }
    _fit_list(payload, names, has_more, latest_hint, oldest_hint)
    return payload


BODY_CUT_MARK = "\n\n… (응답 크기 제한으로 본문 일부 생략 · 원문에서 전체 보기)"


def _shrink_body(payload, msg, limit_bytes):
    """글 하나의 본문을 limit_bytes 안쪽으로 자른다(원문은 api/message 로 다시 받는다)."""
    body = msg.get("body") or ""
    if not body:
        return
    base = _json_size(payload) - len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
    budget = max(600, limit_bytes - base - 120)

    def fits(length):
        probe = dict(msg)
        probe["body"] = body[:length].rstrip() + BODY_CUT_MARK
        probe["body_truncated"] = True
        return len(json.dumps(probe, ensure_ascii=False).encode("utf-8")) <= budget

    if fits(len(body)):
        return
    lo, hi, best = 0, len(body), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if fits(mid):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    msg["body"] = body[:best].rstrip() + BODY_CUT_MARK
    msg["body_truncated"] = True


def _fit_list(payload, names, has_more, latest_hint="", oldest_hint=""):
    """목록 응답을 48KB 목표·64KB 상한 안으로 줄이고, 메타를 다시 계산한다."""
    msgs = payload["messages"]
    while len(msgs) > 1 and _json_size(payload) > TARGET_BYTES:
        msgs.pop(0)
        has_more = True
    # 한 건만 남았는데도 목표를 넘으면 본문을 자른다(원문은 api/message 로).
    if msgs and _json_size(payload) > TARGET_BYTES:
        _shrink_body(payload, msgs[0], TARGET_BYTES)
    while msgs and _json_size(payload) > HARD_CAP_BYTES:
        msgs.pop(0)
        has_more = True
    if msgs and _json_size(payload) > HARD_CAP_BYTES:
        _shrink_body(payload, msgs[0], HARD_CAP_BYTES - 200)

    kept = payload["messages"]
    payload["count"] = len(kept)
    oldest = kept[0]["filename"] if kept else (oldest_hint or "")
    latest = kept[-1]["filename"] if kept else (latest_hint or "")
    payload["oldest"] = oldest
    payload["latest"] = latest
    if kept and names:
        has_more = has_more or bisect.bisect_left(names, oldest) > 0
    payload["has_more"] = bool(has_more)


@app.get("/api/load")
def api_load():
    """첫 화면: 최신 limit개, 원문 제외."""
    limit = _arg_int("limit", LIST_LIMIT_DEFAULT)
    try:
        with Remote() as remote:
            names, messages = fetch_room(remote, "latest", limit=limit)
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    payload = list_payload(
        names,
        messages,
        limit,
        False,
        latest_hint=names[-1] if names else "",
        oldest_hint=messages[0]["filename"] if messages else "",
    )
    payload["kind"] = "latest"
    return jsonify(payload)


@app.get("/api/messages")
def api_messages():
    """?before= 위로 스크롤 · ?since= 증분 폴링 · 없으면 최신 limit개."""
    since = (request.args.get("since") or "").strip()
    before = (request.args.get("before") or "").strip()
    limit = _arg_int("limit", LIST_LIMIT_DEFAULT)
    gap = False
    try:
        with Remote() as remote:
            if since:
                names, messages = fetch_room(remote, "since", since=since)
                kind = "since"
                if len(messages) > LIST_LIMIT_MAX:
                    messages = messages[-LIST_LIMIT_MAX:]
                    gap = True
                latest_hint = names[-1] if names else ""
                oldest_hint = messages[0]["filename"] if messages else ""
            elif before:
                names, messages = fetch_room(remote, "before", before=before, limit=limit)
                kind = "before"
                idx = bisect.bisect_left(names, before)
                latest_hint = names[idx - 1] if idx > 0 else ""
                oldest_hint = messages[0]["filename"] if messages else ""
            else:
                names, messages = fetch_room(remote, "latest", limit=limit)
                kind = "latest"
                latest_hint = names[-1] if names else ""
                oldest_hint = messages[0]["filename"] if messages else ""
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    payload = list_payload(
        names, messages, limit, False, latest_hint=latest_hint, oldest_hint=oldest_hint
    )
    payload["kind"] = kind
    if kind == "since":
        payload["has_more"] = False
    if gap:
        payload["gap"] = True
    return jsonify(payload)


def _truncate_utf8(text, max_bytes):
    """UTF-8 바이트 기준으로 자른다(문자 중간에서 끊기지 않게)."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, False
    return data[:max_bytes].decode("utf-8", "ignore"), True

@app.get("/api/message")
def api_message():
    """글 1건의 전체 상세(raw 포함) — '원문'을 누를 때 지연 로딩."""
    name = (request.args.get("name") or "").strip()
    if not NAME_ARG_RE.match(name) or ".." in name:
        return jsonify(ok=False, error="name은 room/ 글 파일명이어야 합니다."), 400
    try:
        with Remote() as remote:
            messages = read_messages(remote, [name])
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    if not messages:
        return jsonify(ok=False, error="그런 글이 없습니다: %s" % name), 404
    msg = messages[0]
    raw, cut = _truncate_utf8(msg["raw"], MAX_RAW_BYTES)
    if cut:
        msg["raw"] = raw + "\n\n… (원문이 길어 일부만 표시)"
        msg["raw_truncated"] = True
    # 앱이 받는 본문 한도(192KB)에 닿지 않게 본문을 더 줄인다
    base = _json_size({"ok": True, "message": dict(msg, body="")})
    room_for = MAX_RESPONSE_BYTES - base - 200
    if len(msg["body"].encode("utf-8")) > room_for:
        body, cut_body = _truncate_utf8(msg["body"], max(2000, room_for))
        msg["body"] = body.rstrip() + "\n\n… (본문이 길어 일부만 표시)"
        msg["body_truncated"] = True
    return jsonify(ok=True, message=msg)


@app.get("/api/head")
def api_head():
    """가벼운 메타만(파일명 목록). 삭제·이름 변경 감지용."""
    try:
        with Remote() as remote:
            names = list_names(remote)
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    return jsonify(
        ok=True,
        total=len(names),
        latest=names[-1] if names else "",
        oldest=names[0] if names else "",
        names_sig=names_sig(names),
        participants=participants_from_names(names),
        static_base=STATIC_BASE,
    )


def index_script():
    """모든 글의 frontmatter만 + 첨부 파일 크기. 본문은 읽지 않는다."""
    return (
        "cd " + _remote_path(ROOM_DIR) + " || exit 9\n"
        "for f in *.md; do\n"
        '  [ -f "$f" ] || continue\n'
        "  printf '@@@FILE %s\\n' \"$f\"\n"
        "  awk 'NR==1{ if ($0 !~ /^---/) exit; next } /^---/{ exit } { print }' \"$f\"\n"
        "done\n"
        "printf '@@@ATTACH\\n'\n"
        "find " + _remote_path(ATT_DIR) + " -type f -printf '%s\\t%P\\n' 2>/dev/null || true\n"
        "exit 0\n"
    )


def _decode_index(output):
    blocks, attach_lines, bucket = [], [], None
    for line in output.splitlines():
        if line.startswith("@@@FILE "):
            bucket = [line[8:].strip(), []]
            blocks.append(bucket)
            continue
        if line.strip() == "@@@ATTACH":
            bucket = None
            continue
        if bucket is not None:
            bucket[1].append(line)
        else:
            attach_lines.append(line)
    return blocks, attach_lines


@app.get("/api/index")
def api_index():
    """시트의 참여자 상태·상태별 개수·첨부 목록. frontmatter만 훑어 만든다."""
    try:
        with Remote() as remote:
            out, err, code = remote.run(index_script())
    except BridgeError as exc:
        return jsonify(ok=False, error=str(exc)), 502
    if code != 0:
        return jsonify(ok=False, error="room/ 색인 실패: %s" % (err or out).strip()[:300]), 502
    blocks, attach_lines = _decode_index(out)

    status_counts = {}
    last_status = {}
    need_me = 0
    refs = {}
    for name, lines in blocks:
        meta, _body = parse_frontmatter("---\n" + "\n".join(lines) + "\n---\n")
        sender = re.sub(r"[^a-z_]", "", str(meta.get("from") or "").strip().lower())
        if not sender:
            match = NAME_RE.match(name)
            sender = match.group(1).lower() if match else "unknown"
        stamp = str(meta.get("time") or "").strip() or _time_from_filename(name)
        status = str(meta.get("status") or "").strip().lower() or "notice"
        mentions = [m.lstrip("@").strip().lower() for m in _as_list(meta.get("mentions"))]
        to = str(meta.get("to") or "").strip().lower()
        if "user" in mentions or to == "user":
            need_me += 1
        status_counts[status] = status_counts.get(status, 0) + 1
        last_status[sender] = status
        for rel in _as_list(meta.get("attachments")):
            rel = rel.strip().lstrip("./")
            if rel and ".." not in rel and rel not in refs:
                refs[rel] = {"filename": name, "from": sender, "time": stamp, "status": status}

    sizes = {}
    for line in attach_lines:
        if "\t" not in line:
            continue
        size_text, rel = line.split("\t", 1)
        rel = rel.strip()
        if not rel:
            continue
        try:
            sizes[rel] = int(size_text.strip())
        except ValueError:
            sizes[rel] = 0

    attachments = []
    for rel, info in refs.items():
        item = {"path": rel, "size": sizes.get(rel, 0), "referenced": True}
        item.update(info)
        attachments.append(item)
    for rel, size in sizes.items():
        if rel not in refs:
            attachments.append(
                {"path": rel, "size": size, "referenced": False, "filename": "", "from": "", "time": "", "status": ""}
            )
    attachments.sort(key=lambda a: ((a.get("time") or ""), a.get("path") or ""), reverse=True)

    return jsonify(
        ok=True,
        total=len(blocks),
        names_sig=names_sig([b[0] for b in blocks]),
        participants=participants_from_names([b[0] for b in blocks]),
        status_counts=status_counts,
        last_status=last_status,
        need_me=need_me,
        attachments=attachments,
        static_base=STATIC_BASE,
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
