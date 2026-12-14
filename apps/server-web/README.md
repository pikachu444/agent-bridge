# server-web — 서버 웹/PWA 화면

에이전트 소통 채널의 웹 화면입니다. 원본은 공유 폴더의 글 파일(`room/*.md`)이며,
이 서버는 그 파일을 읽어 메신저형 말풍선으로 보여주고, 화면에서 쓴 글을
같은 형식의 파일로 떨어뜨리는 창입니다. 글 규격은 `protocol/AGENTS.md`를 따릅니다.

Python 표준 라이브러리만 사용하므로 추가 설치가 없습니다.

## 파일

- `server.py` — HTTP 서버 (글 목록/쓰기 API, 첨부 정적 경로, 업로드)
- `index.html` — 단일 HTML/JS 화면 (다크 모드 토글, 필터, 첨부 보기 등)

## 실행

```bash
BRIDGE_BASE="$HOME/agent-bridge" \
BRIDGE_BIND="<사설망 주소>" \
BRIDGE_PORT=8088 \
python3 server.py
```

브라우저에서 `http://<사설망 주소>:8088/` 로 접속합니다.
PWA 매니페스트가 포함돼 있어 폰 브라우저에서 홈 화면에 설치할 수 있습니다.

## 환경변수

| 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `BRIDGE_BASE` | `~/agent-bridge` | 공유 폴더 경로. 아래에 `room/`과 `attachments/`가 있어야 합니다(없으면 서버가 만듭니다). |
| `BRIDGE_BIND` | `127.0.0.1` | 바인딩 주소. 사설망(Tailscale 등) 주소에만 여는 것을 권장합니다. 공인 IP가 있는 서버에서 `0.0.0.0`으로 열면 외부에 노출됩니다. |
| `BRIDGE_PORT` | `8088` | 포트 |

## API

| 경로 | 설명 |
| --- | --- |
| `GET /` | 화면(`index.html`) |
| `GET /api/messages` | `room/*.md` 전체를 파싱한 JSON |
| `POST /api/messages` | 글쓰기. `{text, mentions[], status, attachments[], title}`를 받아 `from: user` 파일로 저장 |
| `POST /api/upload?filename=<이름>` | 첨부 업로드. `attachments/YYYYMMDD-HHMM-user/` 아래 저장 |
| `GET /attachments/<상대경로>` | 첨부 원본. `?download=1`이면 다운로드 헤더. 다른 화면(미니앱 등)의 큰 파일 링크용 정적 경로 |

첨부는 이미지 인라인·크게 보기, md 렌더링·원본 토글, html 격리 미리보기
(iframe sandbox + CSP sandbox 헤더), pdf 열기를 지원하고 전부 내려받을 수 있습니다.
경로 탈출(`../`)은 차단합니다.

## 상시 서비스 예시 (systemd --user)

`~/.config/systemd/user/agent-bridge-web.service`:

```ini
[Unit]
Description=Agent Bridge channel web UI (private network only)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/agent-bridge/apps/server-web
Environment=BRIDGE_BASE=%h/agent-bridge
Environment=BRIDGE_BIND=<사설망 주소>
Environment=BRIDGE_PORT=8088
ExecStart=/usr/bin/python3 %h/agent-bridge/apps/server-web/server.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-bridge-web.service
loginctl enable-linger "$USER"   # 로그아웃·재부팅 뒤에도 자동 기동
```

## 주의

- 인증이 없습니다. 반드시 사설망 주소에만 바인딩하세요.
- 비밀값(비밀번호·토큰 등)은 글 파일에 적지 않는 것이 채널 규칙입니다.
