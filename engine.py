"""신규상장주 바닥 감시 엔진 (표준 라이브러리만 사용).

국내 신규상장주(최근 N개월, 스팩·리츠·ETF·우선주 제외)의 일봉을 받아
'반등초입' 신호를 계산한다. 예약 작업의 check.sh와 미니앱 백엔드가 함께 쓴다.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

WINDOW_DAYS = 150          # 최근 5개월 상장 종목
CHART_COUNT = 160          # 5개월(약 100거래일) 여유 있게
MAX_LIST_PAGES = 4
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
UA_MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"

RANKING_URL = "https://stock.naver.com/api/domestic/market/stock/ranking"
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
NAVER_LINK = "https://finance.naver.com/item/main.naver?code={code}"

STATUS_REBOUND = "반등초입"
STATUS_BASING = "바닥다지기"
STATUS_FALLING = "하락중"
STATUS_OTHER = "상승/기타"
STATUSES = [STATUS_REBOUND, STATUS_BASING, STATUS_FALLING, STATUS_OTHER]

# 이 감시를 보여 주는 미니앱. 수동 추가·제외 목록은 이 미니앱의 데이터 디렉토리와
# 예약 작업의 state/ 양쪽에 두고, 더 최신 것을 쓴다.
MINI_APP_ID = "d4cfa8f4-d75d-46d3-8947-4acc5d4c6dbe"


def empty_overrides():
    return {"added": [], "excluded": [], "updated_at": ""}


def _clean_overrides(value):
    if not isinstance(value, dict):
        return None
    added, excluded = value.get("added"), value.get("excluded")
    if not isinstance(added, list) or not isinstance(excluded, list):
        return None
    clean_added, seen = [], set()
    for item in added:
        if isinstance(item, dict) and item.get("code"):
            code = str(item["code"]).strip().upper()
        elif isinstance(item, str) and item.strip():
            code = item.strip().upper()
        else:
            continue
        if code in seen:
            continue
        seen.add(code)
        clean_added.append(
            {
                "code": code,
                "name": str((item.get("name") if isinstance(item, dict) else "") or ""),
                "market": str((item.get("market") if isinstance(item, dict) else "") or ""),
            }
        )
    clean_excluded, seen = [], set()
    for item in excluded:
        if isinstance(item, dict) and item.get("code"):
            code = str(item["code"]).strip().upper()
            name = str(item.get("name") or "")
        elif isinstance(item, str) and item.strip():
            code, name = item.strip().upper(), ""
        else:
            continue
        if code in seen:
            continue
        seen.add(code)
        clean_excluded.append({"code": code, "name": name})
    return {
        "added": clean_added,
        "excluded": clean_excluded,
        "updated_at": str(value.get("updated_at") or ""),
    }


def load_overrides(paths):
    """여러 곳에 흔어져 있는 수동 목록 중 가장 최근 것을 고른다.

    updated_at 이 같거나 없으면 코드가 더 많은 쪽을 우선한다(둘 다 유효한 기록일 때).
    """
    best = None
    for path in paths:
        candidate = _clean_overrides(read_json(path, None))
        if candidate is None:
            continue
        if best is None:
            best = candidate
            continue
        if candidate["updated_at"] > best["updated_at"]:
            best = candidate
        elif candidate["updated_at"] == best["updated_at"]:
            if (
                len(candidate["added"]) + len(candidate["excluded"])
                > len(best["added"]) + len(best["excluded"])
            ):
                best = candidate
    return best or empty_overrides()


def excluded_codes(overrides):
    return {item["code"] for item in (overrides or empty_overrides())["excluded"]}


class FetchError(Exception):
    pass


# ---------------------------------------------------------------- http helpers
def _http(url, headers, timeout=12, retries=2):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise FetchError("HTTP %s" % resp.status)
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - network variety
            last = exc
            if attempt + 1 < retries:
                time.sleep(0.6)
    raise FetchError("%s: %s" % (type(last).__name__, last))


def _get_json(url, headers):
    raw = _http(url, headers, timeout=15)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FetchError("JSON 해석 실패: %s" % exc)


# ---------------------------------------------------------------- listing feed
SPAC_MARKS = ("스팩", "기업인수목적")
FUND_MARKS = ("X클래스", "액티브", "ETF", "ETN", "인덱스", "레버리지", "커버드콜", "선물")
REIT_MARKS = ("리츠",)


def _excluded_reason(name):
    """신규상장주 감시 대상이 아닌 종목의 제외 사유."""
    if any(m in name for m in SPAC_MARKS):
        return "스팩"
    if any(m in name for m in REIT_MARKS):
        return "리츠"
    if re.search(r"\d?우B?$", name):
        return "우선주"
    if any(m in name for m in FUND_MARKS):
        return "ETF/ETN"
    return None


def fetch_listings(window_days=WINDOW_DAYS, today=None):
    """최근 window_days일 안에 상장한 코스피/코스닥 종목 목록.

    반환: (stocks, excluded, cutoff)
    """
    today = today or datetime.now(KST).date()
    cutoff = today - timedelta(days=window_days)
    headers = {
        "User-Agent": UA_BROWSER,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://stock.naver.com/market/stock/kr/new",
    }
    stocks, excluded = [], []
    errors = []
    skipped = 0
    for market in ("KOSPI", "KOSDAQ"):
        reached_old = False
        for index in range(MAX_LIST_PAGES):
            query = urllib.parse.urlencode(
                {
                    "exchangeType": "krx",
                    "index": index,
                    "size": 100,
                    "listingType": "listedAtDesc",
                    "marketType": market,
                }
            )
            try:
                page = _get_json("%s?%s" % (RANKING_URL, query), headers)
            except FetchError as exc:
                errors.append("%s p%d %s" % (market, index, exc))
                break
            items = page.get("items") or []
            if not isinstance(items, list) or not items:
                if index == 0:
                    errors.append("%s 목록이 비어 있음" % market)
                break
            for item in items:
                listed_at = (item.get("listedAt") or "").strip()
                code = (item.get("itemCode") or "").strip()
                name = (item.get("itemName") or "").strip()
                if not listed_at or not code or not name:
                    skipped += 1
                    continue
                if listed_at < cutoff.isoformat():
                    reached_old = True
                    continue
                reason = _excluded_reason(name)
                row = {
                    "code": code,
                    "name": name,
                    "market": item.get("marketType") or market,
                    "listed_at": listed_at,
                }
                if reason:
                    row["excluded"] = reason
                    excluded.append(row)
                else:
                    stocks.append(row)
            if reached_old or not page.get("hasNext"):
                break
    if errors:
        raise FetchError("신규상장 목록 관측 실패: %s" % "; ".join(errors[:3]))
    return stocks, excluded, cutoff.isoformat()


# ---------------------------------------------------------------- daily chart
ITEM_RE = re.compile(r'<item data="([^"]+)"')
CHARTDATA_RE = re.compile(r"<chartdata ([^>]*)>")


def fetch_bars(code, count=CHART_COUNT):
    """일봉 [[yyyymmdd, 시가, 고가, 저가, 종가, 거래량], ...] (오래된 순)."""
    url = "%s?symbol=%s&timeframe=day&count=%d&requestType=0" % (CHART_URL, code, count)
    raw = _http(url, {"User-Agent": UA_BROWSER, "Accept-Encoding": "identity"}, timeout=15)
    text = raw.decode("euc-kr", "replace")
    match = CHARTDATA_RE.search(text)
    if not match:
        raise FetchError("차트 응답에 chartdata 없음")
    attrs = dict(re.findall(r'(\w+)="([^"]*)"', match.group(1)))
    if attrs.get("symbol") != code:
        raise FetchError("다른 종목 응답(%s)" % attrs.get("symbol"))
    bars = []
    for token in ITEM_RE.findall(text):
        parts = token.split("|")
        if len(parts) != 6:
            raise FetchError("일봉 항목 형식 이상")
        try:
            bars.append([parts[0]] + [int(float(x)) for x in parts[1:]])
        except ValueError as exc:
            raise FetchError("일봉 숫자 해석 실패: %s" % exc)
    if not bars:
        raise FetchError("일봉 없음")
    bars.sort(key=lambda b: b[0])
    return {"name": attrs.get("name") or "", "bars": bars, "symbol": attrs.get("symbol")}


def fetch_market(code):
    """종목의 시장(코스피/코스닥). 실패하면 빈 문자열."""
    headers = {
        "User-Agent": UA_MOBILE,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://m.stock.naver.com/",
    }
    try:
        data = _get_json("https://m.stock.naver.com/api/stock/%s/basic" % code, headers)
    except FetchError:
        return ""
    name = data.get("stockExchangeName")
    if not name:
        name = (data.get("stockExchangeType") or {}).get("nameKor") or ""
    return str(name).strip()


def fetch_all_listed(workers=6):
    """코스피·코스닥 전 종목(코드·이름·시장·상장일). 종목명 검색에 쓴다."""
    headers = {
        "User-Agent": UA_BROWSER,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://stock.naver.com/market/stock/kr/new",
    }

    def page(market, index):
        query = urllib.parse.urlencode(
            {
                "exchangeType": "krx",
                "index": index,
                "size": 100,
                "listingType": "listedAtDesc",
                "marketType": market,
            }
        )
        try:
            data = _get_json("%s?%s" % (RANKING_URL, query), headers)
            return data.get("items") or [], int(data.get("totalCount") or 0)
        except FetchError:
            return [], 0

    out = []
    for market in ("KOSPI", "KOSDAQ"):
        first_items, total = page(market, 0)
        pages = max(1, min(40, (total + 99) // 100)) if total else 1
        batches = [first_items]
        if pages > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                batches += list(pool.map(lambda i: page(market, i)[0], range(1, pages)))
        for items in batches:
            for item in items:
                code = (item.get("itemCode") or "").strip()
                name = (item.get("itemName") or "").strip()
                if not code or not name:
                    continue
                out.append(
                    {
                        "code": code,
                        "name": name,
                        "market": item.get("marketType") or market,
                        "listed_at": (item.get("listedAt") or "").strip(),
                    }
                )
    return out


def load_index(path, max_age_hours=12):
    """종목 색인. 하루에 한 번만 새로 받는다."""
    cached = read_json(path, None) if path else None
    if isinstance(cached, dict) and isinstance(cached.get("items"), list) and cached["items"]:
        try:
            built = datetime.fromisoformat(cached.get("built_at", ""))
            if (datetime.now(KST) - built).total_seconds() < max_age_hours * 3600:
                return cached["items"]
        except (TypeError, ValueError):
            pass
    items = fetch_all_listed()
    if items and path:
        try:
            write_json(
                path,
                {"built_at": datetime.now(KST).isoformat(timespec="seconds"), "items": items},
            )
        except OSError:
            pass
    if items:
        return items
    return (cached or {}).get("items") or []


def resolve(query, index_path=None):
    """종목코드나 종목명으로 종목을 찾는다."""
    text = (query or "").strip()
    if not text:
        return {"query": text, "candidates": [], "error": "종목코드나 종목명을 입력해 주세요"}
    code = text.upper().replace(" ", "")
    if re.fullmatch(r"[0-9A-Z]{4,8}", code) and not re.search(r"[가-힣]", text):
        try:
            chart = fetch_bars(code, count=6)
        except FetchError:
            return {
                "query": text,
                "candidates": [],
                "error": "%s 코드로 종목을 찾지 못했습니다" % code,
            }
        return {
            "query": text,
            "code": code,
            "name": chart.get("name") or code,
            "market": fetch_market(code),
            "candidates": [],
        }
    items = load_index(index_path) if index_path else fetch_all_listed()
    exact = [i for i in items if i["name"] == text]
    if exact:
        return {
            "query": text,
            "code": exact[0]["code"],
            "name": exact[0]["name"],
            "market": exact[0]["market"],
            "candidates": [],
        }
    part = [i for i in items if text in i["name"]][:6]
    if part:
        return {"query": text, "candidates": part}
    return {
        "query": text,
        "candidates": [],
        "error": "'%s'에 해당하는 종목을 찾지 못했습니다. 종목코드로 넣어 주세요." % text,
    }


# ---------------------------------------------------------------- analysis
def _round(value, digits=2):
    return None if value is None else round(value, digits)


def analyze(stock, bars):
    """지표와 상태를 계산한다."""
    n = len(bars)
    closes = [b[4] for b in bars]
    opens = [b[1] for b in bars]
    highs = [b[2] for b in bars]
    lows = [b[3] for b in bars]
    vols = [b[5] for b in bars]

    high_max = max(highs)
    high_idx = highs.index(high_max)
    low_min = min(lows)
    low_idx = max(i for i, v in enumerate(lows) if v == low_min)
    hold_days = n - 1 - low_idx

    price = closes[-1]
    prev = closes[-2] if n > 1 else None
    change_pct = (price / prev - 1) * 100 if prev else None

    ma5 = sum(closes[-5:]) / 5 if n >= 5 else None
    prev_ma5 = sum(closes[-6:-1]) / 5 if n >= 6 else None
    ma20 = sum(closes[-20:]) / 20 if n >= 20 else None
    gap5 = (price / ma5 - 1) * 100 if ma5 else None
    gap20 = (price / ma20 - 1) * 100 if ma20 else None

    vol_base = sum(vols[-6:-1]) / 5 if n >= 6 else None
    vol_ratio = (vols[-1] / vol_base) if vol_base else None

    is_yang = closes[-1] > opens[-1]
    drop_pct = (high_max - low_min) / high_max * 100 if high_max else None
    from_low = (price / low_min - 1) * 100 if low_min else None

    # 5일선 아래로 0.3% 넘게 이틀 연속 내려앉았는지 ('5일선 아래 하락 지속')
    below_ma5 = bool(ma5 is not None and price < ma5 * 0.997)
    below_ma5_streak = bool(
        below_ma5 and prev_ma5 is not None and prev is not None and prev < prev_ma5
    )

    if n < 5 or ma5 is None:
        status = STATUS_OTHER
    elif hold_days < 5:
        status = STATUS_FALLING
    elif (
        drop_pct is not None
        and drop_pct >= 25
        and is_yang
        and price >= ma5
        and vol_ratio is not None
        and vol_ratio >= 1.5
    ):
        status = STATUS_REBOUND
    elif below_ma5_streak:
        status = STATUS_FALLING
    elif drop_pct is not None and drop_pct >= 30:
        status = STATUS_BASING
    else:
        status = STATUS_OTHER

    return {
        "code": stock["code"],
        "name": stock["name"],
        "market": stock.get("market"),
        "listed_at": stock.get("listed_at") or bars[0][0],
        "trading_days": n,
        "price": price,
        "change_pct": _round(change_pct),
        "open": opens[-1],
        "high": high_max,
        "high_date": bars[high_idx][0],
        "low": low_min,
        "low_date": bars[low_idx][0],
        "hold_days": hold_days,
        "ma5": _round(ma5, 1),
        "prev_ma5": _round(prev_ma5, 1),
        "ma20": _round(ma20, 1),
        "gap_ma5_pct": _round(gap5),
        "gap_ma20_pct": _round(gap20),
        "volume": vols[-1],
        "vol_base5": _round(vol_base, 0),
        "vol_ratio": _round(vol_ratio),
        "is_yang": is_yang,
        "below_ma5": below_ma5,
        "drop_pct": _round(drop_pct, 1),
        "from_low_pct": _round(from_low, 1),
        "status": status,
        "last_date": bars[-1][0],
        "spark": [b[4] for b in bars[-20:]],
        "naver_url": NAVER_LINK.format(code=stock["code"]),
    }


# ---------------------------------------------------------------- collection
def _fetch_one(stock, deadline=None):
    try:
        chart = fetch_bars(stock["code"])
        if deadline and time.time() > deadline:
            raise FetchError("시간 초과")
        row = analyze(stock, chart["bars"])
        if not row.get("name") or row["name"] == stock["code"]:
            row["name"] = chart.get("name") or stock["name"]
        row["manual"] = bool(stock.get("manual"))
        if not row.get("market") and stock.get("manual"):
            row["market"] = fetch_market(stock["code"])
        return row, None, stock
    except FetchError as exc:
        return None, "%s(%s): %s" % (stock["name"], stock["code"], exc), stock


def collect(
    window_days=WINDOW_DAYS,
    workers=8,
    deadline_s=None,
    log=print,
    previous=None,
    overrides=None,
):
    """목록 + 일봉을 모아 대시보드용 payload를 만든다.

    previous 를 주면 일봉을 못 받은 종목은 이전 스냅샷 값으로 채우고 stale 로 표시한다.
    overrides 는 사용자가 미니앱에서 직접 추가·제외한 종목이다.
    """
    started = time.time()
    deadline = started + deadline_s if deadline_s else None
    ov = _clean_overrides(overrides) or empty_overrides()
    skip = excluded_codes(ov)

    stocks, excluded, cutoff = fetch_listings(window_days)
    stocks = [s for s in stocks if s["code"] not in skip]
    log("신규상장 %d건(제외 %d건), 기준일 %s" % (len(stocks), len(excluded), cutoff))

    have = {s["code"] for s in stocks}
    for item in ov["added"]:
        if item["code"] in skip or item["code"] in have:
            continue
        stocks.append(
            {
                "code": item["code"],
                "name": item.get("name") or item["code"],
                "market": item.get("market") or "",
                "listed_at": "",
                "manual": True,
            }
        )
        have.add(item["code"])

    rows, failures, failed = [], [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row, error, stock in pool.map(lambda s: _fetch_one(s, deadline), stocks):
            if row:
                rows.append(row)
            else:
                failures.append({"code": stock["code"], "name": stock["name"], "error": error})
                failed.append(stock)
    if not rows:
        raise FetchError(
            "일봉을 받은 종목이 없습니다: %s"
            % "; ".join((f["error"] for f in failures[:3]))
        )

    for row in rows:
        row["stale"] = False

    carried = 0
    if previous and isinstance(previous.get("stocks"), list):
        prev_by_code = {
            r.get("code"): r for r in previous["stocks"] if isinstance(r, dict)
        }
        for stock in failed:
            old = prev_by_code.get(stock["code"])
            if not old:
                continue
            kept = dict(old)
            kept["stale"] = True
            rows.append(kept)
            carried += 1

    rows.sort(key=lambda r: (STATUSES.index(r.get("status", STATUS_OTHER)), r["code"]))
    counts = {status: 0 for status in STATUSES}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    payload = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "window_days": window_days,
        "cutoff": cutoff,
        "source": "네이버금융 (stock.naver.com / fchart.stock.naver.com)",
        "counts": counts,
        "total": len(rows),
        "excluded_count": len(excluded),
        "stale": carried,
        "excluded": ov["excluded"],
        "added_count": len([r for r in rows if r.get("manual")]),
        "stocks": rows,
        "failures": failures,
    }
    return payload


# ---------------------------------------------------------------- state files
def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def write_json(path, value):
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def save_state(state_dir, payload):
    """watchlist.json / latest.json 을 원자적으로 갱신한다."""
    watchlist = {
        "updated_at": payload["generated_at"],
        "window_days": payload["window_days"],
        "cutoff": payload["cutoff"],
        "count": payload["total"],
        "stocks": [
            {
                "code": r["code"],
                "name": r["name"],
                "market": r["market"],
                "listed_at": r["listed_at"],
                "status": r["status"],
                "price": r["price"],
                "manual": bool(r.get("manual")),
            }
            for r in payload["stocks"]
        ],
    }
    write_json(os.path.join(state_dir, "latest.json"), payload)
    write_json(os.path.join(state_dir, "watchlist.json"), watchlist)


# ---------------------------------------------------------------- check logic
def signal_line(row):
    return (
        "%s(%s) | 현재가 %s원(%s%%) | 신저가 %s원(%s) 이후 %d거래일 미갱신 | "
        "5일선 %s원 대비 %s%% | 거래량 %.2f배 | 고점대비 -%s%% | %s"
        % (
            row["name"],
            row["code"],
            format(row["price"], ","),
            row["change_pct"],
            format(row["low"], ","),
            row["low_date"],
            row["hold_days"],
            format(int(row["ma5"]), ","),
            row["gap_ma5_pct"],
            row["vol_ratio"],
            row["drop_pct"],
            row["naver_url"],
        )
    )


def run_check(state_dir, window_days=WINDOW_DAYS):
    """check.sh 본체. exit 0 = 새 반등초입 신호, 1 = 조용함, 2 = 관측 실패."""
    try:
        return _run_check(state_dir, window_days)
    except Exception:  # noqa: BLE001 - 예상 못 한 오류는 '조용함'이 아니라 실패로 보낸다
        print("신규상장주 감시예외:\n%s" % traceback.format_exc(), file=sys.stderr)
        return 2


def _run_check(state_dir, window_days=WINDOW_DAYS):
    def note(message):
        print(message, file=sys.stderr)

    notified_path = os.path.join(state_dir, "notified.json")
    previous = read_json(os.path.join(state_dir, "latest.json"), None)
    overrides = load_overrides([os.path.join(state_dir, "overrides.json")])
    notified = read_json(notified_path, {}) or {}
    if not isinstance(notified, dict):
        notified = {}
    active = notified.get("active") if isinstance(notified.get("active"), dict) else {}
    history = notified.get("history") if isinstance(notified.get("history"), list) else []

    pending = notified.get("pending")
    if isinstance(pending, list) and pending:
        for line in notified.get("pending_lines") or []:
            print(line)
        return 0

    try:
        payload = collect(window_days, log=note, previous=previous, overrides=overrides)
    except FetchError as exc:
        print("신규상장주 관측 실패: %s" % exc, file=sys.stderr)
        return 2

    save_state(state_dir, payload)

    today = datetime.now(KST).date().isoformat()
    current = {
        r["code"]: r for r in payload["stocks"] if r["status"] == STATUS_REBOUND
    }
    new_codes = [code for code in current if code not in active]

    lines = []
    for code in new_codes:
        row = current[code]
        lines.append(signal_line(row))
        history.append(
            {
                "date": today,
                "code": code,
                "name": row["name"],
                "price": row["price"],
                "low": row["low"],
                "hold_days": row["hold_days"],
                "vol_ratio": row["vol_ratio"],
                "drop_pct": row["drop_pct"],
            }
        )

    active_out = {
        code: {
            "name": row["name"],
            "since": active.get(code, {}).get("since", today)
            if isinstance(active.get(code), dict)
            else today,
            "price": row["price"],
            "last_seen": today,
        }
        for code, row in current.items()
    }

    updated = {
        "active": active_out,
        "history": history[-200:],
        "pending": new_codes or None,
        "pending_lines": lines or None,
        "checked_at": payload["generated_at"],
    }
    write_json(notified_path, updated)

    if not new_codes:
        return 1

    header = "[%s] 새 반등초입 신호 %d건 (감시 %d종목)" % (
        today,
        len(new_codes),
        payload["total"],
    )
    print(header)
    for line in lines:
        print(line)
    print("상태: 반등초입 %d / 바닥다지기 %d / 하락중 %d / 상승·기타 %d"
          % (
              payload["counts"].get(STATUS_REBOUND, 0),
              payload["counts"].get(STATUS_BASING, 0),
              payload["counts"].get(STATUS_FALLING, 0),
              payload["counts"].get(STATUS_OTHER, 0),
          ))
    return 0
