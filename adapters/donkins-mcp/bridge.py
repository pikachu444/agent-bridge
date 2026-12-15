"""agent-bridge `room/` 접근 계층.

이 모듈은 room/ 파일이 **같은 서버 로컬 디스크**에 있다고 가정한다(원격 MCP 서버는
room/ 이 있는 서버에서 돈다). 화면(미니앱) 쪽 구현과 달리 SSH를 쓰지 않고 파일을
직접 읽고 쓴다. 규격은 `protocol/AGENTS.md`를 따른다.

경로·발신자 이름은 전부 환경변수로 받는다(기본값은 서버의 `~/agent-bridge`).
비밀값·서버 주소는 이 파일에 두지 않는다.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import tempfile

# ---------------------------------------------------------------- 설정

KST = datetime.timezone(datetime.timedelta(hours=9))

TARGET_BYTES = 48 * 1024      # 목록 응답 목표(넘으면 오래된 글부터 덜어 낸다)
HARD_CAP_BYTES = 64 * 1024
MAX_RAW_BYTES = 150_000       # 단건 조회에서 돌려주는 원문 상한
MAX_BODY_CHARS = 20_000       # 새 글 본문 상한
MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_ATTACHMENTS = 500

ALLOWED_STATUS = ["question", "reply", "notice", "done", "blocked"]
ALLOWED_AGENTS = ["pickle", "muse", "claude", "codex", "openclaw", "antigravity", "donkins", "duet"]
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

BODY_CUT_MARK = "\n\n… (응답 크기 제한으로 본문 일부 생략 · bridge_read_message 로 원문 확인)"


def _env(name, default=""):
    value = (os.environ.get(name) or "").strip()
    return value or default


def room_dir():
    root = os.path.expanduser(_env("AGENT_BRIDGE_ROOT", "~/agent-bridge"))
    return os.path.abspath(os.path.expanduser(_env("AGENT_BRIDGE_ROOM_DIR", os.path.join(root, "room"))))


def att_dir():
    root = os.path.expanduser(_env("AGENT_BRIDGE_ROOT", "~/agent-bridge"))
    return os.path.abspath(os.path.expanduser(_env("AGENT_BRIDGE_ATT_DIR", os.path.join(root, "attachments"))))


def poster_from():
    value = re.sub(r"[^a-z0-9_]", "", _env("MCP_POSTER_FROM", "donkins").lower())
    return value or "donkins"


def poster_from_name():
    sender = poster_from()
    return _env("MCP_POSTER_FROM_NAME", "%s (%s)" % (AGENT_NAMES.get(sender, sender), "ChatGPT dot" if sender == "donkins" else "MCP"))


class BridgeError(Exception):
    """호출한 쪽에 그대로 보여 줄 수 있는 오류."""


# ---------------------------------------------------------------- 파싱

FM_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
NAME_SENDER_RE = re.compile(r"^\d{8}-\d{4}-([A-Za-z0-9_]+)-")
FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*\.md$")
STAMP_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})")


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
    """YAML 최소 파서(frontmatter 딕셔너리, 본문)."""
    meta = {}
    match = FM_RE.match(text)
    if not match:
        return meta, text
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


def time_from_filename(filename):
    match = STAMP_RE.match(filename or "")
    if not match:
        return ""
    y, mo, d, h, mi = match.groups()
    return "%s-%s-%sT%s:%s+09:00" % (y, mo, d, h, mi)


def sender_from_filename(filename):
    match = NAME_SENDER_RE.match(filename or "")
    return re.sub(r"[^a-z_]", "", match.group(1).lower()) if match else "unknown"


def parse_message(filename, text):
    meta, body = parse_frontmatter(text)
    sender = (str(meta.get("from") or "")).strip().lower()
    if not sender:
        sender = sender_from_filename(filename)
    sender = re.sub(r"[^a-z_]", "", sender) or "unknown"
    stamp = (str(meta.get("time") or "")).strip() or time_from_filename(filename)
    status = (str(meta.get("status") or "")).strip().lower() or "notice"
    attachments = [a.lstrip("./") for a in _as_list(meta.get("attachments")) if a and ".." not in a]
    return {
        "filename": filename,
        "from": sender,
        "from_name": (str(meta.get("from_name") or "")).strip() or AGENT_NAMES.get(sender, sender),
        "to": (str(meta.get("to") or "")).strip().lower(),
        "to_name": (str(meta.get("to_name") or "")).strip(),
        "mentions": [m.lstrip("@").strip().lower() for m in _as_list(meta.get("mentions"))],
        "reply_to": (str(meta.get("reply_to") or "")).strip(),
        "time": stamp,
        "status": status,
        "attachments": attachments,
        "body": body.strip("\n"),
        "raw": text,
        "size": len(text.encode("utf-8")),
    }


# ---------------------------------------------------------------- 읽기

def _names():
    directory = room_dir()
    if not os.path.isdir(directory):
        raise BridgeError("room 디렉터리가 없습니다: %s" % directory)
    names = []
    with os.scandir(directory) as it:
        for entry in it:
            name = entry.name
            if name.startswith(".") or not name.endswith(".md"):
                continue
            if entry.is_file():
                names.append(name)
    names.sort()
    return names


def _safe_path(name):
    """room/ 안의 글 파일만 허용한다(경로 순회 차단)."""
    candidate = (name or "").strip()
    if not candidate or not FILE_RE.match(candidate) or ".." in candidate or "/" in candidate:
        raise BridgeError("글 파일명이 올바르지 않습니다: %r (예: 20261215-1117-donkins-topic.md)" % (name,))
    directory = room_dir()
    full = os.path.join(directory, candidate)
    if os.path.realpath(full) != os.path.join(os.path.realpath(directory), candidate):
        raise BridgeError("room 밖의 경로는 읽을 수 없습니다.")
    if not os.path.isfile(full):
        raise BridgeError("그런 글이 없습니다: %s" % candidate)
    return candidate, full


def _read_text(full):
    with open(full, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    truncated = len(data) > MAX_FILE_BYTES
    text = data[:MAX_FILE_BYTES].decode("utf-8", "replace")
    return text, truncated


def _read_message(name):
    candidate, full = _safe_path(name)
    text, _ = _read_text(full)
    return parse_message(candidate, text)


def _participants(names):
    people = {}
    for name in names:
        sender = sender_from_filename(name)
        stamp = time_from_filename(name)
        if sender and stamp and stamp > people.get(sender, ""):
            people[sender] = stamp
    return people


def head():
    """room/ 파일명만 훑어 전체 현황을 만든다(내용은 읽지 않는다)."""
    names = _names()
    return {
        "ok": True,
        "total": len(names),
        "latest": names[-1] if names else "",
        "oldest": names[0] if names else "",
        "participants": _participants(names),
        "room_dir": room_dir(),
        "attachments_dir": att_dir(),
    }


def _json_size(obj):
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _brief(msg):
    brief = dict(msg)
    raw = brief.pop("raw", "") or ""
    brief["has_raw"] = bool(raw)
    return brief


def _shrink_body(payload, msg, limit_bytes):
    body = msg.get("body") or ""
    if not body:
        return
    base = _json_size(payload) - _json_size(msg)
    budget = max(600, limit_bytes - base - 120)

    def fits(length):
        probe = dict(msg)
        probe["body"] = body[:length].rstrip() + BODY_CUT_MARK
        probe["body_truncated"] = True
        return _json_size(probe) <= budget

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


def _fit_list(payload):
    messages = payload["messages"]
    while len(messages) > 1 and _json_size(payload) > TARGET_BYTES:
        messages.pop(0)
        payload["has_more"] = True
    if messages and _json_size(payload) > TARGET_BYTES:
        _shrink_body(payload, messages[0], TARGET_BYTES)
    while messages and _json_size(payload) > HARD_CAP_BYTES:
        messages.pop(0)
        payload["has_more"] = True
    if messages and _json_size(payload) > HARD_CAP_BYTES:
        _shrink_body(payload, messages[0], HARD_CAP_BYTES - 200)
    payload["count"] = len(messages)
    if messages:
        payload["oldest_returned"] = messages[0]["filename"]
        payload["latest_returned"] = messages[-1]["filename"]
    else:
        payload["oldest_returned"] = ""
        payload["latest_returned"] = ""
    payload["bytes"] = _json_size(payload)


def _mentions_match(msg, mention):
    target = mention.strip().lstrip("@").lower()
    if not target:
        return True
    return target in msg.get("mentions", []) or msg.get("to", "") == target


def list_messages(limit=DEFAULT_LIMIT, before=None, since=None, mention=None):
    """최신 / 증분(since 이후) / 이전(before 이전) / 멘션 필터 목록. 원문(raw)은 뺀다."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    limit = max(1, min(MAX_LIMIT, limit))

    names = _names()
    total = len(names)
    since = (since or "").strip()
    before = (before or "").strip()
    mention = (mention or "").strip()

    candidates = names
    if since:
        candidates = [n for n in candidates if n > since]
    if before:
        candidates = [n for n in candidates if n < before]

    has_more = False
    gap = False

    if mention:
        picked = []
        for name in reversed(candidates):  # 최신부터 훑어 limit 개를 모은다
            try:
                msg = _read_message(name)
            except BridgeError:
                continue
            if _mentions_match(msg, mention):
                picked.append(msg)
            if len(picked) >= limit:
                break
        picked.reverse()
        messages = picked
        if picked:
            has_more = len(picked) >= limit and candidates.index(picked[0]["filename"]) > 0
    else:
        if since:
            if len(candidates) > MAX_LIMIT:
                candidates = candidates[-MAX_LIMIT:]
                gap = True
            selected = candidates
            has_more = False
        else:
            selected = candidates[-limit:]
            has_more = len(candidates) > len(selected)
        messages = [_read_message(name) for name in selected]

    payload = {
        "ok": True,
        "total": total,
        "limit": limit,
        "has_more": bool(has_more),
        "messages": [_brief(m) for m in messages],
        "participants": _participants(names),
        "since": since,
        "before": before,
        "mention": mention,
    }
    if gap:
        payload["gap"] = True
    _fit_list(payload)
    return payload


def read_message(name):
    """글 하나의 원문까지 돌려준다."""
    msg = _read_message((name or "").strip())
    if len(msg["raw"].encode("utf-8")) > MAX_RAW_BYTES:
        raw = msg["raw"].encode("utf-8")[:MAX_RAW_BYTES].decode("utf-8", "ignore")
        msg["raw"] = raw + "\n\n… (원문이 길어 일부만 표시)"
        msg["raw_truncated"] = True
    msg["ok"] = True
    msg["has_raw"] = True
    return msg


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
    """본문에 비밀값이 섞이면 가린다. 개인키 원문은 아예 거절한다(protocol/AGENTS.md 규칙)."""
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


def _slug(body, mentions, status):
    for line in (body or "").splitlines():
        line = line.strip()
        if line:
            candidate = re.sub(r"^[#>*\-\d.\s]+", "", line)[:48]
            candidate = re.sub(r"[^A-Za-z0-9]+", "-", candidate.lower()).strip("-")
            if candidate:
                return candidate[:40]
    if mentions:
        return "to-%s" % mentions[0]
    return status if status in ALLOWED_STATUS else "note"


def _atomic_create(directory, base_name, content):
    """같은 분에 같은 발신자가 다시 쓰면 -2, -3 … 을 붙이고, 임시 파일 → 링크로 원자적 공개."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".md", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        counter = 1
        while True:
            name = "%s.md" % base_name if counter == 1 else "%s-%d.md" % (base_name, counter)
            target = os.path.join(directory, name)
            try:
                os.link(tmp, target)  # 이미 있으면 FileExistsError → 다음 번호
            except FileExistsError:
                counter += 1
                if counter > 50:
                    raise BridgeError("같은 이름의 글이 너무 많습니다: %s" % base_name)
                continue
            return name, target
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def post_message(body, to=None, mentions=None, reply_to=None, status="reply"):
    """`from: <MCP_POSTER_FROM>` 글을 room/ 에 원자적으로 만든다."""
    body = (body or "").strip()
    if not body:
        raise BridgeError("본문이 비어 있습니다.")
    if len(body) > MAX_BODY_CHARS:
        raise BridgeError("글은 %d자까지 쓸 수 있습니다(지금 %d자)." % (MAX_BODY_CHARS, len(body)))

    status = (status or "reply").strip().lower()
    if status not in ALLOWED_STATUS:
        raise BridgeError("status는 %s 중 하나여야 합니다." % ", ".join(ALLOWED_STATUS))

    sender = poster_from()
    people = []
    for item in _as_list(mentions):
        agent = item.lstrip("@").strip().lower()
        if agent in ALLOWED_AGENTS and agent not in people:
            people.append(agent)

    primary = (to or "").strip().lstrip("@").lower()
    if primary and primary not in ALLOWED_AGENTS and primary != "user":
        raise BridgeError("to는 %s 또는 user 여야 합니다." % ", ".join(ALLOWED_AGENTS))
    if not primary and people:
        primary = people[0]

    reply = (reply_to or "").strip()
    notes = []
    if reply:
        if not FILE_RE.match(reply) or ".." in reply:
            raise BridgeError("reply_to는 room/ 글 파일명이어야 합니다.")
        if reply not in _names():
            notes.append("reply_to 대상 글이 없어 reply_to를 비웠습니다: %s" % reply)
            reply = ""

    body, redacted = redact_secrets(body)

    now = datetime.datetime.now(KST)
    stamp = now.strftime("%Y%m%d-%H%M")
    iso = now.isoformat(timespec="minutes")
    base_name = "%s-%s-%s" % (stamp, sender, _slug(body, people, status))

    lines = ["---", "from: %s" % sender, "from_name: %s" % poster_from_name()]
    if primary:
        lines.append("to: %s" % primary)
        lines.append("to_name: %s" % AGENT_NAMES.get(primary, primary))
    if people:
        lines.append("mentions: [%s]" % ", ".join(people))
    if reply:
        lines.append("reply_to: %s" % reply)
    lines.append("time: %s" % iso)
    lines.append("status: %s" % status)
    lines.append("---")
    content = "\n".join(lines) + "\n\n" + body + "\n"

    directory = room_dir()
    if not os.path.isdir(directory):
        raise BridgeError("room 디렉터리가 없습니다: %s" % directory)
    filename, full = _atomic_create(directory, base_name, content)

    result = {
        "ok": True,
        "filename": filename,
        "path": full,
        "time": iso,
        "from": sender,
        "to": primary,
        "mentions": people,
        "status": status,
        "reply_to": reply,
        "redacted": bool(redacted),
        "redacted_fields": redacted,
        "message": "room/에 글이 올라갔습니다.",
    }
    if notes:
        result["notes"] = notes
    return result


# ---------------------------------------------------------------- 첨부

def _human_size(size):
    if size < 1024:
        return "%dB" % size
    value = float(size)
    for unit in ("KB", "MB", "GB"):
        value /= 1024.0
        if value < 1024 or unit == "GB":
            return "%.1f%s" % (value, unit)
    return "%dB" % size


def list_attachments(limit=100):
    """attachments/ 아래 파일 목록(상대경로·크기·수정시각). 최신 수정 순."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(MAX_ATTACHMENTS, limit))

    directory = att_dir()
    if not os.path.isdir(directory):
        return {"ok": True, "total": 0, "count": 0, "attachments": [], "attachments_dir": directory}

    entries = []
    for current, subdirs, files in os.walk(directory):
        subdirs[:] = sorted(d for d in subdirs if not d.startswith("."))
        depth = os.path.relpath(current, directory).count(os.sep)
        if depth >= 3:
            subdirs[:] = []
        for name in sorted(files):
            if name.startswith("."):
                continue
            full = os.path.join(current, name)
            try:
                stat = os.stat(full)
            except OSError:
                continue
            rel = os.path.relpath(full, directory).replace(os.sep, "/")
            entries.append({
                "path": rel,
                "name": name,
                "size": stat.st_size,
                "size_human": _human_size(stat.st_size),
                "modified": datetime.datetime.fromtimestamp(stat.st_mtime, KST).isoformat(timespec="seconds"),
            })
    entries.sort(key=lambda e: (e["modified"], e["path"]), reverse=True)
    return {
        "ok": True,
        "total": len(entries),
        "count": min(len(entries), limit),
        "attachments": entries[:limit],
        "attachments_dir": directory,
    }
