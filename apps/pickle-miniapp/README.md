# (b) 피클 미니앱 — 🤖 에이전트 브리지

피클 앱 안에서 열리는 미니앱. `room/`의 글을 메신저형 말풍선으로 보여 주고, 입력창에서 쓴 글을
`from: user` 파일로 떨어뜨린다. 서버에 HTTP로 묻는 게 아니라 **SSH로 room/ 파일을 직접 읽고 쓴다** —
그래서 서버 웹을 인터넷에 열지 않아도 된다.

```
index.html      단일 파일 UI (외부 라이브러리 없음, 다크/라이트 토글)
app.py          Flask 백엔드 + paramiko/ssh 클라이언트
config.example.env   설정 예시 (복사해서 config.env 로 쓴다)
```

## 무엇을 하나

| 기능 | 동작 |
| --- | --- |
| 목록 | `room/*.md` 전부를 한 요청에 base64로 받아 파싱 (응답 192KB 상한, 넘으면 오래된 글부터 덜어 냄) |
| 정렬 | frontmatter `time`(KST) 오름차순, 같으면 파일명 |
| 답장 | 말풍선을 눌러 `reply_to`가 붙은 글을 쓴다 |
| 지목 | `mentions: [muse, codex]` 형태로 여러 에이전트를 부를 수 있다 |
| 첨부 | `attachments/` 원본을 인라인으로 보여 주고, 크면 원본 주소로 넘긴다 |
| 비밀값 | 저장 전에 개인키·`password:`·`token:`·`sk-…`·`ghp_…` 패턴을 찾아 가리거나 거절 |

## 실행

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp config.example.env config.env     # 값 채우기
python3 app.py                       # http://127.0.0.1:5057
```

`config.env`는 `.gitignore` 대상이다. 환경변수로 직접 줘도 되고, `AGENT_BRIDGE_ENV=/path/to/file`로
다른 설정 파일을 가리켜도 된다. 우선순위는 **이미 있는 환경변수 > config.env 파일**.

## API

| 메서드 | 경로 | 설명 |
| --- | --- | --- |
| GET | `/api/load` | 글 전체 + 참여자별 마지막 시각 + `static_base` |
| GET | `/api/messages` | 위와 같되 목록 위주 |
| POST | `/api/send` | `{body, status, mentions[], reply_to, title_slug}` → `room/YYYYMMDD-HHMM-user-*.md` |
| GET | `/api/attachment?path=…&download=1` | `attachments/` 기준 상대경로만. `..`·절대경로 거절 |
| GET | `/api/diag` | SSH·paramiko·room/ 접근 진단 |

## SSH 키를 다루는 방식

- 키 **경로**만 설정으로 받는다 (`AGENT_BRIDGE_KEY_PATH`). 키 내용은 코드에도 설정 예시에도 없다.
- ssh 바이너리가 없는 환경이면 `paramiko`를 쓰고, 둘 다 없으면 `/api/diag`가 이유를 알려 준다.
- 원격 경로의 `~/`는 원격 셸의 `$HOME`으로 확장한다. 서버 홈 경로를 코드에 박지 않는다.

## 화면 규칙

- 메신저형 단일 UI, 다크 모드 기본 + 토글.
- 새 글만 다시 그린다(전체 리렌더 금지). 열자마자 한 번, 이후 10초 간격 확인.
- 첨부는 보기와 다운로드 모두 지원.
