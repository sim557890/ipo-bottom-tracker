# 신규상장주 바닥 감시

최근 5개월(약 150일) 안에 상장한 국내 주식(코스피·코스닥, 스팩·리츠·ETF·우선주 제외)을 매 평일 장 마감 후
자동으로 훑어서, 신저가를 다시 깨지 않고 바닥을 다지는 종목과 반등 초입 종목을 보여 주는 정적 웹
대시보드입니다. 서버도 로그인도 없이 GitHub Pages로 열리고, GitHub Actions가 하루 한 번
`data/latest.json`을 새로 만들어 저장소에 커밋합니다.

- 웹: https://sim557890.github.io/ipo-bottom-tracker/
- 갱신: 평일 15:45(KST) — `.github/workflows/update-ipo.yml` (`cron: 45 6 * * 1-5` UTC)
- 데이터: 네이버 금융 일봉 (`stock.naver.com`, `fchart.stock.naver.com`)

## 보는 법

| 상태 | 조건 |
| --- | --- |
| 반등초입 | 5거래일 이상 신저가 미갱신 + 양봉 + 5일선 위 + 거래량 5일 평균의 1.5배 이상, 고점 대비 25% 이상 하락 |
| 바닥다지기 | 고점 대비 30% 이상 하락한 채 신저가 없이 버티는 중 |
| 하락중 | 상장 5거래일 미만이거나 5일선 아래로 계속 밀리는 중 |
| 상승/기타 | 그 밖 |

## 종목 손보기

`data/overrides.json` 한 파일로 감시 목록을 직접 고칠 수 있습니다. 저장하면 다음 자동 갱신부터 반영됩니다.

```json
{
  "added":    [{ "code": "005930", "name": "삼성전자", "market": "KOSPI" }],
  "excluded": [{ "code": "0010S0", "name": "와이즈플래닛컴퍼니" }]
}
```

- `added` — 상장 5개월이 지나 자동 목록에서 빠진 종목도 계속 보고 싶을 때 넣습니다(코드만 있으면 됩니다).
- `excluded` — 목록에서 빼고 싶은 종목. 자동 수집에서도 다시 들어오지 않습니다.

웹 화면에서 카드의 `×`는 이 브라우저에서만 숨기고(localStorage), 관심 목록의 `영구 추가`는 위 파일에
붙여 넣을 한 줄을 복사해 줍니다.

## 수동 실행

저장소의 **Actions → 신규상장주 바닥 감시 갱신 → Run workflow**, 또는 로컬에서:

```bash
python scripts/update.py     # 표준 라이브러리만 사용, 파이썬 3.9+
```

## 파일

- `index.html` — 대시보드(정적, `data/latest.json`만 읽음)
- `engine.py` — 신규상장 목록·일봉 수집과 지표 계산
- `scripts/update.py` — 하루 한 번 도는 갱신 스크립트
- `data/latest.json` — 화면이 읽는 시세 스냅샷
- `data/names.json` — 종목코드 → 이름 색인(주 1회 갱신)
- `data/overrides.json` — 손으로 고치는 추가·제외 목록

참고용 정보이며 투자 권유가 아닙니다.
