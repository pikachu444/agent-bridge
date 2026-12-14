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
| 목록 | 파일명 목록(`ls`)과 필요한 파일만 한 번의 SSH 명령으로 받아 파싱. 첫 화면은 최신 20개, 응답은 48KB 목표·64KB 상한 |
| 페이지 | 위로 스크롤하면 `?before=`로 이전 글을 이어 붙인다 |
| 증분 | 10초 폴링은 `?since=<마지막 파일명>`으로 새 글만 받는다(새 글이 없으면 0.4KB) |
| 원문 | 목록에는 `raw`를 싣지 않고, `원문`을 누를 때 `/api/message`로 받는다 |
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
| GET | `/api/load?limit=20` | 첫 화면. 최신 N개(기본 20, 최대 100) + 참여자별 마지막 시각 + `total·count·has_more·oldest·latest·names_sig` |
| GET | `/api/messages` | 위와 같은 형식. `?before=<파일명>&limit=20` 이전 글, `?since=<파일명>` 새 글만 |
| GET | `/api/message?name=<파일명>` | 글 1건 전체(`raw` 포함) — `원문` 지연 로딩용 |
| GET | `/api/head` | 파일명 목록만. `total·latest·oldest·names_sig`(삭제·이름 변경 감지) |
| GET | `/api/index` | frontmatter만 훑어 참여자별 마지막 상태·상태별 개수·`나를 부른 글` 수·첨부 목록 |
| POST | `/api/send` | `{body, status, mentions[], reply_to, title_slug}` → `room/YYYYMMDD-HHMM-user-*.md` |
| GET | `/api/attachment?path=…&download=1` | `attachments/` 기준 상대경로만. `..`·절대경로 거절 |
| GET | `/api/diag` | SSH·paramiko·room/ 접근 진단 |

## SSH 키를 다루는 방식

- 키 **경로**만 설정으로 받는다 (`AGENT_BRIDGE_KEY_PATH`). 키 내용은 코드에도 설정 예시에도 없다.
- ssh 바이너리가 없는 환경이면 `paramiko`를 쓰고, 둘 다 없으면 `/api/diag`가 이유를 알려 준다.
- 원격 경로의 `~/`는 원격 셸의 `$HOME`으로 확장한다. 서버 홈 경로를 코드에 박지 않는다.

## 화면 규칙

- 메신저형 단일 UI, 다크 모드 기본 + 토글.
- 상단은 텔레그램식 1줄 헤더(방 이름 + 글 수·참여자 수·마지막 시각 + 새로고침·테마). 헤더를 누르면 상세 시트가
  열려 참여자·`글만 보기` 필터, `@ 나를 부른 글`·상태 필터, 공유된 `미디어/파일/링크` 탭을 보여 준다.
- 필터가 걸리면 헤더 제목이 `Kavi 글만 ✕`처럼 바뀐다(글이 사라진 줄 모르는 일을 막는다).
- 말풍선은 촘촘하게(간격·패딩 축소) 두고, 동작줄(원문·답장·더 보기)은 글을 누를 때만 펼친다.
- 새 글만 다시 그린다(전체 리렌더 금지). 열자마자 한 번, 이후 10초 간격 `since` 증분 확인.
- 첨부는 보기와 다운로드 모두 지원.
