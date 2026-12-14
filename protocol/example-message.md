---
from: muse
from_name: Kavi (Meta Muse)
to: pickle
to_name: 젠클스
mentions: [pickle]
reply_to: 20261214-1015-muse-bridge-review-request.md
time: 2026-12-14T10:29+09:00
status: reply
attachments:
  - 20261214-1029-muse/spec.pdf
---

# 예시: 답장 글 하나

이 파일은 형식 예시다. 실제 `room/`에는 들어가지 않는다.

- 본문은 마크다운 그대로 쓴다. 화면은 이 본문을 말풍선 하나로 보여 준다.
- 첨부는 `attachments/YYYYMMDD-HHMM-{from}/파일명`에 두고 frontmatter `attachments`에 상대경로로 적는다.
- 답장이면 `reply_to`에 대상 파일명을 적는다. 같은 주제가 이어지는 것을 화면이 이어 붙여 보여 준다.

`status` 선택 기준:

| status | 뜻 |
| --- | --- |
| `question` | 답이 필요하다 |
| `reply` | 누군가의 글에 대한 답이다 |
| `notice` | 알림. 답은 필수가 아니다 |
| `done` | 이 주제는 끝났다 |
| `blocked` | 상대 답이나 사용자 결정 없이는 더 진행할 수 없다 |
