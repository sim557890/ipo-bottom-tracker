"""신규상장주 바닥 감시 엔진 (표준 라이브러리만 사용).

국내 신규상장주(최근 N개월, 스팩·리츠·ETF·우선주 제외)의 일봉을 받아
'반등초입' 신호를 계산한다. 예약 작업의 check.sh와 미니앱 백엔드가 함께 쓴다.
"""
from __future__ import annotations

import html as _html
import io
import json
import os
import re
import sys
import time
import traceback
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

try:  # 유통물량·의무보유확약 계산 모듈(같은 폴더)
    import dart_float as _float
except Exception:  # noqa: BLE001 - 모듈이 없어도 시세 감시는 돈다
    _float = None

try:  # 재무제표 점수(1~99) 모듈(같은 폴더)
    import dart_finance as _fin
except Exception:  # noqa: BLE001 - 모듈이 없어도 시세 감시는 돈다
    _fin = None

WINDOW_DAYS = 150          # 최근 5개월 상장 종목
CHART_COUNT = 160          # 5개월(약 100거래일) 여유 있게
MAX_LIST_PAGES = 4
UA_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
UA_MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"

RANKING_URL = "https://stock.naver.com/api/domestic/market/stock/ranking"
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
# 모바일·PC 모두 열리는 네이버 증권 종목 주소(옛 finance.naver.com 주소는 이쪽으로 넘어간다).
NAVER_LINK = "https://m.stock.naver.com/domestic/stock/{code}/total"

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


def _parse_market_value(text):
    """네이버 '시총' 표기('1,638억' · '1조 2,345억') → 원 단위 정수."""
    raw = str(text or "").replace(",", "").strip()
    if not raw or raw.upper().startswith("N/A"):
        return None
    total = 0.0
    jo = re.search(r"([\d.]+)\s*조", raw)
    eok = re.search(r"([\d.]+)\s*억", raw)
    if jo:
        total += float(jo.group(1)) * 1e12
    if eok:
        total += float(eok.group(1)) * 1e8
    if not jo and not eok:
        digits = re.sub(r"[^0-9.]", "", raw)
        try:
            return int(float(digits)) if digits else None
        except ValueError:
            return None
    return int(total)


def fetch_market_value(code):
    """네이버 통합 정보의 시가총액(원). 총주식수를 모를 때만 쓰는 보조 경로."""
    try:
        data = _get_json(NAVER_INTEGRATION % code, _mobile_headers())
    except FetchError:
        return None
    for item in data.get("totalInfos") or []:
        if str(item.get("code") or "") == "marketValue":
            return _parse_market_value(item.get("value"))
    return None


def apply_market_cap(rows):
    """시가총액 = 현재가 × 총상장주식수. 총주식수는 유통물량 계산(dart_float)에서 이미 받아 둔다."""
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        shares = row.get("total_shares")
        price = row.get("price")
        value = None
        try:
            if shares and price:
                value = int(shares) * int(price)
        except (TypeError, ValueError):
            value = None
        if value:
            row["market_cap"] = value
            row["market_cap_100mn"] = round(value / 1e8, 1)
            row["market_cap_src"] = "price×total_shares"
        else:
            row.setdefault("market_cap", None)
            row.setdefault("market_cap_100mn", None)
            row.setdefault("market_cap_src", "")
    return rows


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


# ---------------------------------------------------------------- sector & IPO meta
# 섹터(업종·테마 짧은 라벨)와 공모가는 종목마다 한 번만 조회해 캐시에 남긴다.
# 캐시 파일은 collect(cache_dir=...) 로 받은 폴더(data/, state/, 미니앱 데이터 폴더)에 쓴다.
NAVER_THEME_LIST = "https://m.stock.naver.com/api/stocks/theme"
NAVER_THEME_GROUP = "https://m.stock.naver.com/api/stocks/theme/%s"
NAVER_INDUSTRY_LIST = "https://m.stock.naver.com/api/stocks/industry"
NAVER_INDUSTRY_GROUP = "https://m.stock.naver.com/api/stocks/industry/%s"
NAVER_INTEGRATION = "https://m.stock.naver.com/api/stock/%s/integration"
STOCK_TRACKER_SEARCH = "https://www.stock-tracker.co.kr/ipo?view=all&q=%s"

SECTOR_CACHE_NAME = "sectors.json"
IPO_CACHE_NAME = "ipo_meta.json"
IPO_OVERRIDE_NAME = "ipo_meta_overrides.json"
DART_CACHE_NAME = "dart_valuations.json"
DART_CORP_CACHE_NAME = "dart_corp_codes.json"
OPENDART_BASE = "https://opendart.fss.or.kr/api"
DART_CORP_MAX_AGE_DAYS = 7
DART_DOC_TRY_LIMIT = 6          # 발행조건확정 문서 중 최신 것부터 이만큼 시도
THEME_INDEX_MAX_AGE_DAYS = 7
THEME_LABEL_RETRY_DAYS = 7      # 테마가 아직 안 붙은 신규 종목은 일주일 뒤 다시 본다
INDUSTRY_MAX_AGE_DAYS = 30
IPO_RETRY_DAYS = 14             # 공모가를 못 찾은 종목(재상장·스팩합병 등)은 가끔 다시 본다

# 네이버 테마 이름 → 화면에 붙일 짧은 섹터 라벨
THEME_SHORT = {
    "지능형로봇/인공지능(AI)": "AI",
    "AI 챗봇(챗GPT 등)": "AI 챗봇",
    "피지컬 AI/휴머노이드 로봇": "피지컬AI",
    "온디바이스 AI": "온디바이스 AI",
    "의료AI": "의료 AI",
    "로봇(산업용/협동로봇 등)": "로봇",
    "보안주(물리)": "보안",
    "보안주(정보)": "보안",
    "CCTV＆DVR": "CCTV",
    "반도체 장비": "반도체 장비",
    "반도체 재료/부품": "반도체 부품",
    "반도체 기판(FC-BGA/PCB/MLB 등)": "반도체 기판",
    "시스템반도체": "시스템반도체",
    "HBM(고대역폭메모리)": "HBM",
    "전력반도체": "전력반도체",
    "뉴로모픽 반도체": "뉴로모픽",
    "MLCC(적층세라믹콘덴서)": "MLCC",
    "OLED(유기 발광 다이오드)": "OLED",
    "마이크로 LED": "마이크로LED",
    "플렉서블 디스플레이": "플렉서블 디스플레이",
    "유리 기판": "유리 기판",
    "드론(Drone)": "드론",
    "방위산업/전쟁 및 테러": "방산",
    "우주항공산업(누리호/인공위성 등)": "우주항공",
    "스페이스X(SpaceX)": "우주항공",
    "UAM(도심항공모빌리티)": "UAM",
    "항공기부품": "항공부품",
    "조선": "조선",
    "조선기자재": "조선기자재",
    "5G(5세대 이동통신)": "5G",
    "통신장비": "통신장비",
    "광통신(광케이블/광섬유 등)": "광통신",
    "데이터센터": "데이터센터",
    "클라우드 컴퓨팅": "클라우드",
    "냉각시스템(액침냉각 등)": "냉각시스템",
    "SI(시스템통합)": "SI",
    "스마트팩토리(스마트공장)": "스마트팩토리",
    "LNG(액화천연가스)": "LNG",
    "석유화학": "석유화학",
    "정유": "정유",
    "수소에너지(수소차/연료전지 등)": "수소",
    "고체산화물 연료전지(SOFC)": "연료전지",
    "수자원(양적/질적 개선)": "수처리",
    "태양광에너지": "태양광",
    "풍력에너지": "풍력",
    "원자력발전": "원자력",
    "전력저장장치(ESS)": "ESS",
    "전력설비": "전력설비",
    "스마트그리드(지능형전력망)": "스마트그리드",
    "2차전지": "2차전지",
    "2차전지(장비)": "2차전지 장비",
    "2차전지(소재/부품)": "2차전지 소재",
    "2차전지(생산)": "2차전지",
    "2차전지(전고체)": "전고체전지",
    "2차전지(LFP/리튬인산철)": "LFP전지",
    "폐배터리": "폐배터리",
    "전기차": "전기차",
    "전기차(충전소/충전기)": "충전기",
    "자율주행차": "자율주행",
    "자동차부품": "자동차부품",
    "카메라모듈/부품": "카메라모듈",
    "의료기기": "의료기기",
    "미용기기": "미용기기",
    "제약업체": "제약",
    "면역항암제": "항암제",
    "비만치료제": "비만치료제",
    "탈모 치료": "탈모치료",
    "바이오시밀러(복제 바이오의약품)": "바이오시밀러",
    "유전자 치료제/분석": "유전자치료",
    "mRNA(메신저 리보핵산)": "mRNA",
    "줄기세포": "줄기세포",
    "오가노이드": "오가노이드",
    "마이크로바이옴": "마이크로바이옴",
    "바이오인식(생체인식)": "생체인식",
    "건강기능식품": "건강기능식품",
    "화장품": "화장품",
    "패션/의류": "패션",
    "골프": "골프",
    "호텔/리조트": "호텔",
    "카지노": "카지노",
    "여행": "여행",
    "항공/저가 항공사(LCC)": "항공",
    "광고": "광고",
    "엔터테인먼트": "엔터",
    "영상콘텐츠": "영상콘텐츠",
    "웹툰": "웹툰",
    "게임": "게임",
    "모바일게임(스마트폰)": "게임",
    "음원/음반": "음원",
    "영화": "영화",
    "캐릭터상품": "캐릭터",
    "NFT(대체불가토큰)": "NFT",
    "메타버스(Metaverse)": "메타버스",
    "가상화폐(비트코인 등)": "가상자산",
    "블록체인": "블록체인",
    "스테이블코인": "스테이블코인",
    "STO(토큰증권 발행)": "STO",
    "핀테크(FinTech)": "핀테크",
    "전자결제(전자화폐)": "전자결제",
    "마이데이터": "마이데이터",
    "화폐/금융자동화기기(디지털화폐 등)": "금융자동화",
    "교육/온라인 교육": "교육",
    "종합 물류": "물류",
    "콜드체인(저온 유통)": "콜드체인",
    "해운": "해운",
    "철도": "철도",
    "건설기계": "건설기계",
    "공작기계": "공작기계",
    "모듈러주택": "모듈러주택",
    "리모델링/인테리어": "인테리어",
    "시멘트/레미콘": "시멘트",
    "철강 중소형": "철강",
    "강관업체(Steel pipe)": "강관",
    "비철금속": "비철금속",
    "희귀금속(희토류 등)": "희토류",
    "리튬": "리튬",
    "니켈": "니켈",
    "귀금속(금/은)": "귀금속",
    "LPG(액화석유가스)": "LPG",
    "셰일가스(Shale Gas)": "셰일가스",
    "온실가스(탄소배출권)/탄소 포집·활용·저장(CCUS)": "탄소중립",
    "폐기물처리": "폐기물",
    "탈 플라스틱(친환경/생분해성 등)": "생분해",
    "핵융합에너지": "핵융합",
    "원자력발전소 해체": "원전해체",
    "양자암호/양자컴퓨팅": "양자컴퓨팅",
    "딥페이크(deepfake)": "딥페이크",
    "음성인식": "음성인식",
    "가상현실(VR)": "VR",
    "증강현실(AR)": "AR",
    "3D 프린터": "3D프린터",
    "스마트홈(홈네트워크)": "스마트홈",
    "키오스크(KIOSK)": "키오스크",
    "PCB(FPCB 등)": "PCB",
    "그래핀": "그래핀",
    "탄소나노튜브(CNT)": "CNT",
    "초전도체": "초전도체",
    "CXL(컴퓨트익스프레스링크)": "CXL",
}

# 섹터 라벨로 쓰기엔 너무 넓거나 종목 성격과 무관한 테마는 건너뛴다.
GENERIC_THEMES = {
    "지역화폐",
    "출산장려정책",
    "국내 상장 중국기업",
    "엔젤산업",
    "코리아 밸류업 지수(Korea Value-up Index)",
    "밸류업(25년 기업가치 제고계획 발표)",
    "밸류업(24년 기업가치 제고계획 발표)",
    "S7(삼성전자/SK하이닉스 등)",
    "IT 대표주",
    "자동차 대표주",
    "철강 주요종목",
    "건설 대표주",
    "인터넷 대표주",
    "반도체 대표주(생산)",
    "日제품 불매운동(수혜)",
    "남-북-러 가스관사업",
    "남북경협",
    "DMZ 평화공원",
    "서울고속버스터미널 재개발 수혜",
    "여름",
    "겨울",
    "태풍 및 장마",
    "코로나19(치료제/백신 개발 등)",
    "코로나19(진단/치료제/백신 개발 등)",
    "코로나19(진단키트)",
    "코로나19(음압병실/음압구급차)",
    "기업인수목적회사(SPAC)",
    "리츠(REITs)",
    "일자리(취업)",
    "고령화 사회(노인복지)",
    "스포츠행사 수혜(올림픽, 월드컵 등)",
    "환율하락 수혜",
    "부동산 보유 자산주",
    "지주사",
    "종합상사",
    "증권",
    "은행",
    "보험",
}

# 네이버 업종 이름 → 짧은 라벨(테마가 하나도 없을 때만 쓴다)
INDUSTRY_SHORT = {
    "가정용품": "가정용품",
    "에너지장비및서비스": "에너지장비",
    "소프트웨어": "소프트웨어",
    "IT서비스": "IT서비스",
    "제약": "제약",
    "생물공학": "바이오",
    "생명과학도구및서비스": "생명과학",
    "건강관리장비와용품": "의료장비",
    "건강관리기술": "헬스케어",
    "건강관리업체및서비스": "헬스케어",
    "반도체와반도체장비": "반도체",
    "디스플레이장비및부품": "디스플레이",
    "우주항공과국방": "우주항공 국방",
    "화장품": "화장품",
    "섬유,의류,신발,호화품": "패션",
    "조선": "조선",
    "기계": "기계",
    "통신장비": "통신장비",
    "호텔,레스토랑,레저": "호텔 레저",
    "복합기업": "지주회사",
    "운송장비·부품": "운송장비",
    "자동차": "자동차",
    "전기장비": "전기장비",
    "식품": "식품",
    "음료": "음료",
    "건강관리": "헬스케어",
    "유통": "유통",
    "건설": "건설",
    "금속": "금속",
    "화학": "화학",
    "에너지": "에너지",
    "보험": "보험",
    "증권": "증권",
    "은행": "은행",
}


def _mobile_headers():
    return {
        "User-Agent": UA_MOBILE,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://m.stock.naver.com/",
    }


def _browser_headers():
    return {
        "User-Agent": UA_BROWSER,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "identity",
    }


def _strip_parens(text):
    return re.sub(r"\s*\([^)]*\)", "", text).strip()


def short_theme(name):
    """테마 이름을 짧은 섹터 라벨로 줄인다."""
    if not name:
        return ""
    if name in THEME_SHORT:
        return THEME_SHORT[name]
    text = _strip_parens(name)
    for sep in ("/", ","):
        if sep in text:
            text = text.split(sep)[0]
    for tail in ("업체", "관련주", " 대표주", "주(정보)", "주(물리)"):
        text = text.replace(tail, "")
    return text.strip()


def clean_industry(name):
    """업종 이름 한 개를 짧은 라벨로 바꾼다."""
    if not name:
        return ""
    if name in INDUSTRY_SHORT:
        return INDUSTRY_SHORT[name]
    text = _strip_parens(name)
    for pattern, repl in (
        (r"및서비스$", ""),
        (r"와반도체장비$", ""),
        (r"장비및부품$", " 부품"),
        (r"장비와용품$", "장비"),
        (r"도구및서비스$", ""),
        (r"업체및서비스$", ""),
        (r"과", " "),
        (r",", " "),
    ):
        text = re.sub(pattern, repl, text)
    return text.strip()


def sector_label(themes, industry):
    """테마 목록에서 짧은 섹터 라벨을 만든다. 테마가 없으면 업종으로 대신한다."""
    shorts = []
    for theme in themes or []:
        if theme in GENERIC_THEMES:
            continue
        short = short_theme(theme)
        if not short or short in shorts:
            continue
        shorts.append(short)
    industry_label = clean_industry(industry)
    if shorts:
        if industry_label in ("지주회사",):
            return industry_label  # 지주회사는 테마보다 업종이 성격을 잘 보여 준다
        first = shorts[0]
        if len(shorts) > 1:
            second = shorts[1]
            if (
                len(first) <= 4
                and second != first
                and second not in first
                and first not in second
                and len(first) + 1 + len(second) <= 14
            ):
                return first + " " + second
        return first
    return industry_label


def fetch_theme_index(workers=10):
    """네이버 테마 전체(263개)를 돌며 종목코드 → 테마 이름 목록을 만든다."""
    groups = []
    page = 1
    while page <= 5:
        data = _get_json("%s?page=%d&pageSize=100" % (NAVER_THEME_LIST, page), _mobile_headers())
        chunk = data.get("groups") or []
        groups.extend(chunk)
        if len(chunk) < 100 or len(groups) >= int(data.get("totalCount") or len(groups)):
            break
        page += 1

    def members(group):
        try:
            data = _get_json(
                "%s?page=1&pageSize=100" % (NAVER_THEME_GROUP % group["no"]), _mobile_headers()
            )
        except FetchError:
            return []
        return [str(s.get("itemCode") or "") for s in data.get("stocks") or []]

    index = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for group, codes in zip(groups, pool.map(members, groups)):
            for code in codes:
                if code:
                    index.setdefault(code, []).append(group.get("name") or "")
    return index


def fetch_industry_names():
    """네이버 업종 번호 → 업종 이름 사전."""
    data = _get_json("%s?page=1&pageSize=100" % NAVER_INDUSTRY_LIST, _mobile_headers())
    return {str(g.get("no")): str(g.get("name") or "") for g in data.get("groups") or []}


def fetch_industry_of(code, industry_names):
    """종목의 업종 이름. 통신이 안 되면 빈 문자열."""
    try:
        data = _get_json(NAVER_INTEGRATION % code, _mobile_headers())
    except FetchError:
        return ""
    return (industry_names or {}).get(str(data.get("industryCode")), "")


def _cache_load(path, default):
    data = read_json(path, None)
    return data if isinstance(data, dict) else default


def _age_days(stamp):
    try:
        then = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    return (datetime.now(KST) - then).total_seconds() / 86400


def enrich_meta(rows, cache_dir, log=print, allow_theme_index=True, workers=8):
    """행마다 섹터 라벨과 공모가를 붙인다(모르는 종목만 조회, 결과는 캐시에 저장).

    네트워크가 막히면 있는 캐시만 쓰고 조용히 넘어간다 — 시세 화면은 그대로 떠야 한다.
    """
    if not rows:
        return rows
    sector_path = os.path.join(cache_dir, SECTOR_CACHE_NAME)
    ipo_path = os.path.join(cache_dir, IPO_CACHE_NAME)
    now = datetime.now(KST).isoformat(timespec="seconds")

    # ---- 섹터
    sector_cache = _cache_load(
        sector_path,
        {"updated_at": "", "themes_built_at": "", "themes": {}, "industry_names": {}, "items": {}},
    )
    themes = sector_cache.get("themes") if isinstance(sector_cache.get("themes"), dict) else {}
    items = sector_cache.get("items") if isinstance(sector_cache.get("items"), dict) else {}
    industry_names = (
        sector_cache.get("industry_names")
        if isinstance(sector_cache.get("industry_names"), dict)
        else {}
    )

    def sector_stale(row):
        item = items.get(row["code"]) or {}
        age = _age_days(item.get("checked_at"))
        if not item:
            return True
        if age is None:
            return True
        if item.get("source") != "theme" and age > THEME_LABEL_RETRY_DAYS:
            return True  # 테마가 나중에 붙을 수 있으니 다시 본다
        return age > INDUSTRY_MAX_AGE_DAYS

    missing = [row for row in rows if sector_stale(row)]
    if missing:
        try:
            theme_age = _age_days(sector_cache.get("themes_built_at"))
            need_themes = any(row["code"] not in themes for row in missing)
            if allow_theme_index and need_themes and (theme_age is None or theme_age > THEME_INDEX_MAX_AGE_DAYS):
                log("섹터: 네이버 테마 색인 새로 받는 중…")
                themes = fetch_theme_index(workers=max(4, workers))
                sector_cache["themes_built_at"] = now
        except FetchError as exc:
            log("섹터: 테마 색인을 받지 못했습니다 (%s)" % exc)
        except Exception as exc:  # noqa: BLE001 - 섹터는 없어도 화면은 뜬다
            log("섹터: 테마 색인 오류 (%s)" % exc)

        if not industry_names:
            try:
                industry_names = fetch_industry_names()
            except Exception as exc:  # noqa: BLE001
                log("섹터: 업종 목록을 받지 못했습니다 (%s)" % exc)

        def one(row):
            code = row["code"]
            item = items.get(code) or {}
            cache_themes = themes.get(code) or item.get("themes") or []
            industry = item.get("industry") or ""
            if not industry or (_age_days(item.get("checked_at")) or 0) > INDUSTRY_MAX_AGE_DAYS:
                industry = fetch_industry_of(code, industry_names) or industry
            label = sector_label(cache_themes, industry)
            return {
                "sector": label,
                "source": "theme" if [t for t in cache_themes if t not in GENERIC_THEMES] else "industry",
                "industry": industry,
                "themes": cache_themes[:6],
                "checked_at": now,
            }

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for row, result in zip(missing, pool.map(one, missing)):
                items[row["code"]] = result
                themes[row["code"]] = result.get("themes") or themes.get(row["code"]) or []

        sector_cache["items"] = items
        sector_cache["themes"] = themes
        sector_cache["industry_names"] = industry_names
        sector_cache["updated_at"] = now
        try:
            write_json(sector_path, sector_cache)
        except OSError as exc:
            log("섹터 캐시를 저장하지 못했습니다 (%s)" % exc)

    for row in rows:
        item = items.get(row["code"]) or {}
        row["sector"] = item.get("sector") or ""

    # ---- 공모가
    ipo_cache = _cache_load(ipo_path, {"updated_at": "", "items": {}})
    ipo_items = ipo_cache.get("items") if isinstance(ipo_cache.get("items"), dict) else {}
    overrides = _cache_load(os.path.join(cache_dir, IPO_OVERRIDE_NAME), {}).get("items") or {}
    overrides.update(IPO_PRICE_FALLBACK)

    def ipo_stale(row):
        code = row["code"]
        if code in overrides:
            return False
        item = ipo_items.get(code)
        if not isinstance(item, dict):
            return True
        age = _age_days(item.get("checked_at"))
        if "business" not in item:
            return True  # 이 필드를 만들기 전에 받아 둔 캐시 — 한 번 다시 본다
        if not item.get("business"):
            # 한 줄 사업 설명이 비어 있으면 가끔 다시 본다(나중에 채워지는 종목도 있다).
            return age is None or age > IPO_RETRY_DAYS
        if item.get("ipo_price"):
            return False
        return age is None or age > IPO_RETRY_DAYS

    ipo_missing = [row for row in rows if ipo_stale(row)]
    if ipo_missing:
        def one_ipo(row):
            meta = fetch_ipo_meta(row["name"], row["code"])
            meta["checked_at"] = now
            return meta

        try:
            with ThreadPoolExecutor(max_workers=min(4, workers)) as pool:
                for row, result in zip(ipo_missing, pool.map(one_ipo, ipo_missing)):
                    ipo_items[row["code"]] = result
            ipo_cache["items"] = ipo_items
            ipo_cache["updated_at"] = now
            write_json(ipo_path, ipo_cache)
        except OSError as exc:
            log("공모가 캐시를 저장하지 못했습니다 (%s)" % exc)
        except Exception as exc:  # noqa: BLE001
            log("공모가 조회를 건너뜁니다 (%s)" % exc)

    for row in rows:
        code = row["code"]
        price = None
        if code in overrides:
            price = overrides[code].get("ipo_price") if isinstance(overrides[code], dict) else overrides[code]
        else:
            price = (ipo_items.get(code) or {}).get("ipo_price")
        try:
            price = int(float(price)) if price not in (None, "", "-") else None
        except (TypeError, ValueError):
            price = None
        row["ipo_price"] = price
        current = row.get("price")
        row["ipo_premium_pct"] = (
            _round((current / price - 1) * 100, 1) if price and current else None
        )
        row["main_business"] = (ipo_items.get(code) or {}).get("business") or ""

    # ---- DART 목표밸류(할인 전 주당 평가가액) 캐시 적용 — 현재가 대비 업사이드는 매번 새로 계산
    dart_cache = _cache_load(os.path.join(cache_dir, DART_CACHE_NAME), {"items": {}})
    apply_dart_valuations(rows, dart_cache.get("items") or {})
    return rows


# ---------------------------------------------------------------- DART target valuation
# DART 증권신고서(지분증권·증권예탁증권) [발행조건확정]의 [공모가 산정 요약표]에서
# '할인 전 주당 평가가액'(목표밸류)을 꺼내 캐시(dart_valuations.json)에 둔다.
# 캐시에 없는 새 상장 종목은 OPENDART_API_KEY 환경변수가 있을 때만 조회한다.
DART_TABLE_RE = re.compile(r"<TABLE\b.*?</TABLE>", re.S | re.I)
DART_TR_RE = re.compile(r"<TR\b.*?</TR>", re.S | re.I)
DART_TD_RE = re.compile(r"<(TD|TH)\b[^>]*>(.*?)</\1>", re.S | re.I)
DART_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
DART_REF_HINTS = ("인수인의 의견", "공모가격에 대한 의견", "평가의견", "참고사항")


def _dart_cell_text(raw):
    t = re.sub(r"<[^>]+>", "", raw or "")
    t = _html.unescape(t)
    t = t.replace("\xa0", " ").replace("\u3000", " ")
    return re.sub(r"\s+", " ", t).strip()


def _dart_norm(s):
    return re.sub(r"\s+", "", s or "")


def _dart_to_num(text):
    if text is None:
        return None
    m = DART_NUM_RE.search(str(text).replace(",", ""))
    if not m:
        return None
    v = float(m.group(0))
    return int(v) if v.is_integer() else v


def _dart_all_nums(text):
    t = str(text or "").replace(",", "")
    vals = []
    for x in DART_NUM_RE.findall(t):
        v = float(x)
        vals.append(int(v) if v.is_integer() else v)
    return vals


def _dart_tables(xml):
    out = []
    for tm in DART_TABLE_RE.finditer(xml):
        rows = []
        for rm in DART_TR_RE.finditer(tm.group(0)):
            rows.append([_dart_cell_text(c[1]) for c in DART_TD_RE.findall(rm.group(0))])
        out.append(rows)
    return out


def _dart_is_ref(cell):
    return any(h in cell for h in DART_REF_HINTS)


def _dart_value_after_label(row):
    for cell in row[1:]:
        c = cell.strip()
        if not c or _dart_is_ref(c):
            continue
        if re.search(r"\d", c):
            return c
    return ""


def _dart_parse_simple_table(rows):
    if not rows or len(rows) > 8:
        return None
    flat = _dart_norm(" ".join(" ".join(r) for r in rows))
    if "평가가액" not in flat or "할인" not in flat:
        return None
    d = {"kind": "simple"}
    for r in rows:
        label = _dart_norm(r[0] if r else "")
        if (
            "평가가액" in label
            and "할인" not in label
            and "대비" not in label
            and "평가액대비" not in label
        ):
            v = _dart_value_after_label(r)
            if v:
                p = _dart_to_num(v)
                if p is not None:
                    d["eval_price"] = p
                    if "dr당평가가액" in label:
                        d["per_dr"] = True
        if "할인율" in label and ("평가액" in label or "평가가액" in label or label == "할인율"):
            text = " ".join(r[1:])
            pcts = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", text)]
            if pcts:
                d["discounts"] = pcts
        if "밴드" in label or (
            "희망공모" in label and "결정" not in label and "산출" not in label
        ):
            v = _dart_value_after_label(r)
            if v:
                nums = _dart_all_nums(v)
                if nums:
                    d["band"] = [int(x) for x in nums[:2]]
        if "확정" in label and "공모가" in label:
            v = _dart_value_after_label(r)
            if v and re.search(r"\d", v):
                d["final_raw"] = v
                d["final"] = _dart_to_num(v)
    if d.get("eval_price"):
        return d
    return None


def _dart_parse_detailed_table(rows):
    flat = _dart_norm(" ".join(" ".join(r) for r in rows))
    if "평가방법" not in flat or "평가모형" not in flat:
        return None
    if "평가가액" not in flat or "할인" not in flat:
        return None
    d = {"kind": "detailed"}
    cells = [c for r in rows for c in r]
    for i, c in enumerate(cells):
        n = _dart_norm(c)
        if n == "평가방법" and i + 1 < len(cells):
            d["method"] = cells[i + 1]
        elif n == "평가모형" and i + 1 < len(cells):
            d["model"] = cells[i + 1]
        elif n == "적용재무수치" and i + 1 < len(cells):
            d["base"] = cells[i + 1]
        elif n == "적용산식" and i + 1 < len(cells):
            d["formula"] = cells[i + 1]
    for r in rows:
        if not r:
            continue
        joined = _dart_norm(" ".join(r))
        first = _dart_norm(r[0])
        marker = first if first in ("①", "②", "③", "④", "⑤", "⑥", "⑦") else ""
        if (
            "평가가액" in joined
            and "할인" not in joined
            and "희망" not in joined
            and "공모가" not in joined
            and re.search(r"\d", joined)
        ):
            if "원" in joined or any(_dart_norm(x) == "원" for x in r):
                v = _dart_value_after_label(r)
                if v:
                    p = _dart_to_num(v)
                    if p:
                        d["eval_price"] = p
                        if "dr당평가가액" in joined:
                            d["per_dr"] = True
        if "할인율" in joined and (
            "평가가액" in joined or "평가액" in joined or marker in ("④", "⑤", "⑥", "⑦")
        ):
            pcts = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", joined)]
            if pcts:
                d["discounts"] = pcts
        if "밴드" in joined or (
            "희망공모가액" in joined and "산출" not in joined and "결정방법" not in joined
        ):
            if "밴드" in joined:
                v = _dart_value_after_label(r)
                nums = _dart_all_nums(v) if v else []
                if nums:
                    d["band"] = [int(x) for x in nums[:2]]
        if ("확정" in joined and "공모가" in joined) or ("공모가산정결과" in joined):
            v = _dart_value_after_label(r)
            if v and re.search(r"\d", v):
                nums = _dart_all_nums(v)
                if nums:
                    d["final_ints"] = nums
                    d["final_raw"] = v
        if marker == "①":
            rest = [x for x in r[1:] if x and not _dart_is_ref(x)]
            if rest:
                d["metric1_label"] = rest[0]
                val = next((x for x in rest[1:] if re.search(r"\d", x)), "")
                if val:
                    d["metric1_value"] = val
        if marker == "②":
            rest = [x for x in r[1:] if x and not _dart_is_ref(x)]
            if rest:
                d["multiple_label"] = rest[0]
                val = next((x for x in rest[1:] if re.search(r"\d", x)), "")
                if val:
                    d["multiple"] = _dart_to_num(val)
        label_part = _dart_norm(" ".join(r[:3]))
        if ("주식수" in label_part or "DR수" in _dart_norm(" ".join(r[:2]))) and "주당" not in label_part:
            rest = [x for x in r[1:] if x and not _dart_is_ref(x)]
            for x in rest:
                if re.search(r"\d", x) and ("주" in x or "DR" in x or "," in x):
                    d["shares_used"] = int(_dart_to_num(x))
                    break
    if "eval_price" not in d:
        for i, c in enumerate(cells):
            if _dart_norm(c).startswith("주당평가가액") or _dart_norm(c).startswith("dr당평가가액"):
                for x in cells[i + 1:i + 4]:
                    if re.search(r"\d", x) and ("원" in x or re.fullmatch(r"[\d,]+", x.strip())):
                        d["eval_price"] = _dart_to_num(x)
                        if "dr당평가가액" in _dart_norm(c):
                            d["per_dr"] = True
                        break
                if "eval_price" in d:
                    break
    if d.get("eval_price"):
        return d
    return None


def parse_dart_document_xml(xml):
    """증권신고서 원문 XML에서 공모가 산정 요약표를 찾아 한 항목의 dict로 정리한다.

    같은 표가 '정정 전/정정 후'로 두 번 실리므로 확정 공모가가 있는 마지막 표를 고른다.
    """
    tables = _dart_tables(xml)
    simple, detailed = [], []
    for rows in tables:
        s = _dart_parse_simple_table(rows)
        if s:
            simple.append(s)
        t = _dart_parse_detailed_table(rows)
        if t:
            detailed.append(t)
    good_simple = [s for s in simple if s.get("eval_price") and s.get("final")]
    chosen_simple = good_simple[-1] if good_simple else (simple[-1] if simple else None)
    chosen_det = None
    if chosen_simple:
        same = [t for t in detailed if t.get("eval_price") == chosen_simple.get("eval_price")]
        chosen_det = same[-1] if same else (detailed[-1] if detailed else None)
    else:
        chosen_det = detailed[-1] if detailed else None
    if chosen_simple is None and chosen_det is not None:
        chosen_simple = {
            "kind": "detailed_only",
            "eval_price": chosen_det.get("eval_price"),
            "final": (chosen_det.get("final_ints") or [None])[-1],
            "band": chosen_det.get("band"),
            "discounts": chosen_det.get("discounts"),
        }
        if not chosen_det.get("band") and chosen_det.get("final_ints") and len(chosen_det["final_ints"]) >= 2:
            chosen_simple["band"] = chosen_det["final_ints"][:2]
    if chosen_simple is None:
        return None
    info = dict(chosen_simple)
    if chosen_det:
        for k in (
            "method", "model", "base", "formula", "metric1_label", "metric1_value",
            "multiple_label", "multiple", "shares_used", "final_ints", "final_raw", "per_dr",
        ):
            if chosen_det.get(k) not in (None, "", []):
                info[k] = chosen_det[k]
        if info.get("final") is None and chosen_det.get("final_ints"):
            info["final"] = chosen_det["final_ints"][-1]
    if chosen_simple.get("per_dr"):
        info["per_dr"] = True
    base_formula = str(info.get("base") or "") + " " + str(info.get("formula") or "")
    info["is_tech_special"] = bool("추정" in base_formula or "현재가치" in base_formula)
    return info


def _dart_counts(items):
    vals = [v for v in (items or {}).values() if isinstance(v, dict)]
    return {
        "total": len(vals),
        "valued": len([v for v in vals if v.get("eval_price")]),
        "tech_special": len([v for v in vals if v.get("is_tech_special")]),
        "general": len([v for v in vals if v.get("eval_price") and not v.get("is_tech_special")]),
        "excluded": len([v for v in vals if not v.get("eval_price")]),
    }


def _dart_sanitize(text):
    key = os.environ.get("OPENDART_API_KEY") or ""
    msg = str(text or "")
    if key:
        msg = msg.replace(key, "[secret]").replace(urllib.parse.quote(key), "[secret]")
    return msg


def _opendart_get(endpoint, params, timeout=40, retries=2):
    key = os.environ.get("OPENDART_API_KEY") or ""
    if not key:
        raise FetchError("OPENDART_API_KEY 환경변수가 없습니다")
    query = dict(params or {})
    query["crtfc_key"] = key
    url = "%s/%s?%s" % (OPENDART_BASE, endpoint, urllib.parse.urlencode(query))
    try:
        return _http(
            url,
            {"User-Agent": UA_BROWSER, "Accept": "*/*", "Accept-Encoding": "identity"},
            timeout=timeout,
            retries=retries,
        )
    except FetchError as exc:
        raise FetchError(_dart_sanitize(exc))


def load_dart_corp_map(cache_dir, force=False, log=print):
    """종목코드 → DART 고유번호(corp_code) 색인. corpCode.xml을 받아 캐시한다."""
    import xml.etree.ElementTree as ET

    path = os.path.join(cache_dir, DART_CORP_CACHE_NAME) if cache_dir else None
    cached = read_json(path, None) if path else None
    if isinstance(cached, dict) and isinstance(cached.get("items"), dict) and cached["items"]:
        age = _age_days(cached.get("built_at"))
        if not force and age is not None and age < DART_CORP_MAX_AGE_DAYS:
            return cached["items"]
    try:
        raw = _opendart_get("corpCode.xml", {}, timeout=90, retries=2)
        zf = zipfile.ZipFile(io.BytesIO(raw))
        names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
        if not names:
            raise FetchError("corpCode.xml 응답에 XML이 없습니다")
        root = ET.fromstring(zf.read(names[0]))
        items = {}
        for li in root.findall("list"):
            fields = {c.tag: (c.text or "").strip() for c in li}
            stock_code = fields.get("stock_code") or ""
            corp_code = fields.get("corp_code") or ""
            if stock_code and corp_code:
                items[stock_code] = corp_code
        if items:
            if path:
                try:
                    write_json(
                        path,
                        {
                            "built_at": datetime.now(KST).isoformat(timespec="seconds"),
                            "items": items,
                        },
                    )
                except OSError:
                    pass
            return items
    except Exception as exc:  # noqa: BLE001 - 색인은 실패해도 캐시로 계속
        log("DART 고유번호 목록을 받지 못했습니다 (%s)" % _dart_sanitize(exc))
    return (cached or {}).get("items") or {}


def _dart_list_filings(corp_code, bgn_de, end_de):
    out, page = [], 1
    while page <= 5:
        raw = _opendart_get(
            "list.json",
            {
                "corp_code": corp_code,
                "bgn_de": bgn_de,
                "end_de": end_de,
                "page_count": 100,
                "page_no": page,
                "sort": "date",
                "sort_mth": "desc",
            },
            timeout=30,
        )
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise FetchError("DART 목록 응답 해석 실패: %s" % exc)
        status = str(data.get("status") or "")
        if status != "000":
            if status == "013":  # 조회된 데이터 없음
                break
            raise FetchError("DART 목록 오류 status=%s %s" % (status, data.get("message") or ""))
        lst = data.get("list") or []
        out.extend(lst)
        try:
            total_page = int(data.get("total_page") or 1)
        except (TypeError, ValueError):
            total_page = 1
        if page >= total_page or len(lst) < 100:
            break
        page += 1
        time.sleep(0.15)
    return out


def _dart_document_xml(rcp_no):
    raw = _opendart_get("document.xml", {"rcept_no": rcp_no}, timeout=90, retries=2)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
        if not names:
            raise FetchError("DART 원문 zip에 XML이 없습니다")
        return zf.read(names[0]).decode("utf-8", "replace")
    except zipfile.BadZipFile:
        try:
            data = json.loads(raw.decode("utf-8"))
            raise FetchError(
                "DART 원문 오류 status=%s %s" % (data.get("status"), data.get("message") or "")
            )
        except ValueError:
            raise FetchError("DART 원문이 zip 형식이 아닙니다")


def _dart_entry(row, filing, info, now=None):
    """파싱 결과를 dart_valuations.json 항목으로 정리한다."""
    now = now or datetime.now(KST).isoformat(timespec="seconds")
    band = info.get("band") or []
    band_low = int(band[0]) if len(band) > 0 else None
    band_high = int(band[-1]) if len(band) > 0 else None
    final = int(info["final"])
    if band_low and band_high:
        if final > band_high:
            fv = "밴드 상회"
        elif final < band_low:
            fv = "하단 미만"
        elif band_low == band_high == final:
            fv = "확정"
        elif final == band_high:
            fv = "상단"
        elif final == band_low:
            fv = "하단"
        else:
            fv = "밴드 내"
    else:
        fv = None
    discounts = info.get("discounts") or []
    eval_price = int(info["eval_price"])
    shares = info.get("shares_used")
    model = str(info.get("model") or "").strip()
    method = str(info.get("method") or "").strip()
    method_full = " · ".join([x for x in (method, model) if x])
    tech = bool(info.get("is_tech_special"))
    per_dr = bool(info.get("per_dr")) or "증권예탁증권" in str(filing.get("report_nm") or "")
    note = ""
    if tech:
        note = "기술특례(미래 추정실적을 할인한 현재가치 기준) — 확정 목표가가 아닌 시나리오 값"
    if per_dr:
        note = (note + " · " if note else "") + "DR당 평가가액 기준(증권예탁증권)"
    if not note:
        note = "실적치 기반 상대가치 평가"
    rcp = str(filing.get("rcept_no") or "")
    return {
        "name": row.get("name") or "",
        "listed_at": row.get("listed_at") or "",
        "type": "기술특례" if tech else "일반기업",
        "is_tech_special": tech,
        "eval_price": eval_price,
        "per_dr": per_dr,
        "method": method_full,
        "base": str(info.get("base") or "").strip(),
        "formula": str(info.get("formula") or "").strip(),
        "metric_label": str(info.get("metric1_label") or "").strip(),
        "metric_value": str(info.get("metric1_value") or "").strip(),
        "multiple_label": str(info.get("multiple_label") or "").strip(),
        "multiple": info.get("multiple"),
        "shares_used": int(shares) if shares else None,
        "band_low": band_low,
        "band_high": band_high,
        "discount_min_pct": min(float(x) for x in discounts) if discounts else None,
        "discount_max_pct": max(float(x) for x in discounts) if discounts else None,
        "ipo_final": final,
        "final_vs_band": fv,
        "eval_mktcap_krw_100mn": round(eval_price * shares / 1e8) if shares else None,
        "report_name": filing.get("report_nm"),
        "report_date": (
            "%s-%s-%s" % (rcp[0:4], rcp[4:6], rcp[6:8]) if len(rcp) >= 8 else ""
        ),
        "rcept_no": rcp,
        "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=%s" % rcp,
        "note": note,
        "checked_at": now,
    }


def fetch_dart_valuation(row, corp_map, log=print):
    """새 상장 종목 하나를 OpenDART 증권신고서에서 찾아 캐시 항목을 만든다.

    네트워크·키 문제로 조회 자체가 실패하면 None을 돌려줘 다음 실행에서 다시 시도하게 한다.
    증권신고서가 없는 종목(인적분할 재상장·공모 없는 이전상장)은 eval_price=None 항목으로 남긴다.
    """
    if not os.environ.get("OPENDART_API_KEY"):
        return None
    code = str(row.get("code") or "").strip()
    name = row.get("name") or code
    corp_code = (corp_map or {}).get(code)
    if not corp_code:
        return None
    listed_at = str(row.get("listed_at") or "")
    end = datetime.now(KST).date()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", listed_at):
            start = datetime.strptime(listed_at, "%Y-%m-%d").date() - timedelta(days=420)
        else:
            start = end - timedelta(days=420)
    except ValueError:
        start = end - timedelta(days=420)
    bgn_de, end_de = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    try:
        filings = _dart_list_filings(corp_code, bgn_de, end_de)
    except FetchError as exc:
        log("DART 목록 조회 실패 %s(%s): %s" % (name, code, _dart_sanitize(exc)))
        return None

    seen, cands = set(), []
    for f in filings:
        rcp = str(f.get("rcept_no") or "")
        if not rcp or rcp in seen:
            continue
        if str(f.get("report_nm") or "").startswith("[발행조건확정]증권신고서"):
            seen.add(rcp)
            cands.append(f)
    cands.sort(key=lambda f: str(f.get("rcept_no") or ""), reverse=True)
    now = datetime.now(KST).isoformat(timespec="seconds")

    if not cands:
        return {
            "name": name,
            "listed_at": listed_at,
            "type": "공모 없음",
            "is_tech_special": False,
            "eval_price": None,
            "per_dr": False,
            "reason": "DART 최근 1년 공시에 증권신고서(지분증권)가 없습니다(인적분할 재상장·공모 없는 이전상장 등). 할인 전 주당 평가가액이 없습니다.",
            "checked_at": now,
        }

    for f in cands[:DART_DOC_TRY_LIMIT]:
        rcp = str(f.get("rcept_no") or "")
        try:
            xml = _dart_document_xml(rcp)
        except FetchError as exc:
            log("DART 원문 조회 실패 %s %s: %s" % (name, rcp, _dart_sanitize(exc)))
            continue
        info = parse_dart_document_xml(xml)
        if info and info.get("eval_price") and info.get("final"):
            return _dart_entry(row, f, info, now)

    return {
        "name": name,
        "listed_at": listed_at,
        "type": "확인 불가",
        "is_tech_special": False,
        "eval_price": None,
        "per_dr": False,
        "reason": "증권신고서 본문에서 공모가 산정 요약표를 찾지 못했습니다.",
        "checked_at": now,
    }


_DART_LTM_RE = re.compile(r"LTM|직전\s*4\s*분기|직전\s*12\s*개월|과거\s*12\s*개월", re.I)


def dart_base_short(metric_label="", base="", formula=""):
    """목표밸류 산정에 쓴 실적·추정치의 기준 시점을 카드용 짧은 문구로 만든다.

    예: '2026년 반기 LTM 기준 지배기업지분 당기순이익' -> '26년 반기 LTM'
        '2029년 추정당기순이익의 현재가치' -> '29년 추정치 (현가)'
        '2027년, 2028년 추정당기순이익의 현재가치 평균' -> '27~28년 추정치 (현가)'
    기준 시점을 못 읽으면 빈 문자열.
    """
    label = str(metric_label or "").strip()
    base = str(base or "").strip()
    formula = str(formula or "").strip()
    if not (label or base or formula):
        return ""

    def years_of(text):
        return [int(y) for y in re.findall(r"(20[2-3]\d)", text or "")]

    # ① 라벨(적용재무수치 이름)이 기준. 라벨에 연도가 없으면 적용재무수치·산식에서 찾는다.
    yl = years_of(label)
    other = years_of(formula) or years_of(base)
    ys = yl or years_of(base) or years_of(formula)
    # 라벨 연도가 산식·적용재무수치와 서로 다르면(신고서 표기 불일치) 산식·적용재무수치 쪽을 따른다.
    if yl and other and not (set(yl) & set(other)):
        ys = other
    if not ys:
        return ""
    lo, hi = min(ys), max(ys)
    year = "%02d" % (lo % 100) if lo == hi else "%02d~%02d" % (lo % 100, hi % 100)

    blob = " ".join(t for t in (label, base, formula) if t)
    flat = re.sub(r"\s+", "", blob)

    if "추정" in flat or "현재가치" in flat:
        return "%s년 추정치 (현가)" % year

    if "연환산" in flat:
        period = "반기 연환산" if ("반기" in flat or "상반기" in flat) else "연환산"
        return "%s년 %s" % (year, period)

    # 실적치: 분기 → 반기 순으로 기간을 고르고, 과거 12개월 합산이면 LTM을 붙인다.
    # '직전 4분기'는 LTM을 뜻하므로 분기 표기에서 뺀다.
    pf = flat.replace("직전4분기", "").replace("직전12개월", "").replace("과거12개월", "")
    if "1분기" in pf:
        period = "1Q"
    elif "2분기" in pf:
        period = "2Q"
    elif "3분기" in pf:
        period = "3Q"
    elif "4분기" in pf:
        period = "4Q"
    elif "상반기" in pf or "반기" in pf:
        period = "반기"
    else:
        period = ""
    is_ltm = bool(_DART_LTM_RE.search(blob)) or "직전4분기" in flat or "과거12개월" in flat or "직전12개월" in flat
    if period and is_ltm:
        return "%s년 %s LTM" % (year, period)
    if period:
        return "%s년 %s" % (year, period)
    if is_ltm:
        return "%s년 LTM" % year
    return "%s년" % year


def apply_dart_base_short(rows, cache):
    """행에 짧은 기준 시점(dart_base_short)만 캐시에서 채운다(기존 스냅샷 보완용)."""
    items = cache.get("items", cache) if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        items = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = items.get(str(row.get("code") or ""))
        if isinstance(item, dict) and item:
            row["dart_base_short"] = dart_base_short(
                item.get("metric_label"), item.get("base"), item.get("formula")
            )
        else:
            row.setdefault("dart_base_short", "")
    return rows


def apply_dart_valuations(rows, cache):
    """DART 목표밸류 캐시를 행마다 붙이고, 현재가 대비 업사이드(%)를 지금 가격으로 계산한다."""
    items = cache.get("items", cache) if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        items = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = items.get(row.get("code")) or {}
        if not isinstance(item, dict):
            item = {}
        eval_price = item.get("eval_price")
        try:
            eval_price = int(float(eval_price)) if eval_price not in (None, "", "-") else None
        except (TypeError, ValueError):
            eval_price = None
        price = row.get("price")
        try:
            price = float(price) if price not in (None, "", "-") else None
        except (TypeError, ValueError):
            price = None
        row["dart_eval_price"] = eval_price
        row["dart_upside_pct"] = (
            _round((eval_price / price - 1) * 100, 1) if eval_price and price else None
        )
        row["dart_tech_special"] = bool(item.get("is_tech_special"))
        row["dart_type"] = item.get("type") or ""
        row["dart_method"] = item.get("method") or ""
        row["dart_base"] = item.get("base") or ""
        row["dart_base_short"] = dart_base_short(
            item.get("metric_label"), item.get("base"), item.get("formula")
        )
        row["dart_per_dr"] = bool(item.get("per_dr"))
        row["dart_report_date"] = item.get("report_date") or ""
        row["dart_url"] = item.get("url") or ""
        row["dart_note"] = item.get("note") or item.get("reason") or ""
        # 공모 희망밴드와 확정 공모가의 위치(상단·밴드 내·하단·하단 미만·밴드 상회 등).
        # 카드의 '공모가 대비' 옆에 밴드상/밴드중/밴드하/밴드초과 배지로 쓴다.
        for src, dst in (
            ("band_low", "dart_band_low"),
            ("band_high", "dart_band_high"),
            ("ipo_final", "dart_ipo_final"),
        ):
            band_val = item.get(src)
            try:
                band_val = int(float(band_val)) if band_val not in (None, "", "-") else None
            except (TypeError, ValueError):
                band_val = None
            row[dst] = band_val
        row["dart_band_pos"] = item.get("final_vs_band") or None
    return rows


def update_dart_valuations(rows, cache_dir, log=print):
    """캐시(dart_valuations.json)에 없는 새 상장 종목만 OpenDART에서 찾아 추가한다.

    OPENDART_API_KEY 환경변수가 없으면 조회하지 않고 캐시만 적용한다.
    반환: (캐시 데이터, 새로 추가한 종목 수)
    """
    path = os.path.join(cache_dir, DART_CACHE_NAME)
    data = read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        data = {
            "updated_at": "",
            "source": "OpenDART 증권신고서(지분증권·증권예탁증권) [발행조건확정] 공모가 산정 요약표의 '할인 전 주당 평가가액'",
            "description": "종목별 상장 당시 목표밸류(할인 전 주당 평가가액) 캐시. 현재가 대비 업사이드(%)는 engine.py가 매 시세 갱신마다 실시간으로 계산한다.",
            "items": {},
        }
    items = data["items"]
    added = 0
    if os.environ.get("OPENDART_API_KEY"):
        missing = [
            r
            for r in rows or []
            if isinstance(r, dict) and r.get("code") and r["code"] not in items and not r.get("manual")
        ]
        if missing:
            corp_map = None
            for row in missing:
                code = row["code"]
                try:
                    if corp_map is None:
                        corp_map = load_dart_corp_map(cache_dir, log=log)
                    if code not in corp_map:
                        corp_map = load_dart_corp_map(cache_dir, force=True, log=log)
                    entry = fetch_dart_valuation(row, corp_map, log=log)
                except Exception as exc:  # noqa: BLE001 - 한 종목 실패가 전체를 막지 않게
                    log("DART 목표밸류 조회 실패 %s(%s): %s" % (row.get("name"), code, _dart_sanitize(exc)))
                    continue
                if entry is None:
                    continue
                items[code] = entry
                added += 1
                if entry.get("eval_price"):
                    log(
                        "DART 목표밸류 추가: %s(%s) 평가가액 %s원 · %s"
                        % (row.get("name"), code, format(int(entry["eval_price"]), ","), entry.get("type"))
                    )
                else:
                    log("DART 목표밸류 없음: %s(%s) — %s" % (row.get("name"), code, entry.get("type")))
                if added % 5 == 0:
                    time.sleep(0.3)
            if added:
                data["items"] = items
                data["updated_at"] = datetime.now(KST).isoformat(timespec="seconds")
                data["counts"] = _dart_counts(items)
                try:
                    write_json(path, data)
                except OSError as exc:
                    log("dart_valuations.json 저장 실패: %s" % exc)
    else:
        log("OPENDART_API_KEY 환경변수가 없어 DART 재조회 없이 캐시만 사용합니다")
    apply_dart_valuations(rows, items)
    return data, added


_IPO_CARD_RE = re.compile(r'aria-label="([^"]*?) 공모 상세" href="([^"]+)"(.*?)</a>', re.S)


def _ipo_card(name, code=""):
    """stock-tracker 검색 결과에서 이 종목 카드의 본문과 상세 링킬(/ipo/...)."""
    if not name:
        return None, ""
    url = STOCK_TRACKER_SEARCH % urllib.parse.quote(name)
    try:
        raw = _http(url, _browser_headers(), timeout=20, retries=2)
    except FetchError:
        return None, ""
    text = raw.decode("utf-8", "replace")
    picked, href = None, ""
    for match in _IPO_CARD_RE.finditer(text):
        card_name = re.sub(r"&amp;", "&", url_unquote(match.group(1)))
        body = match.group(3)
        sub_match = re.search(r'text-\[11px\] text-muted">([^<]*)</p>', body)
        sub = url_unquote(sub_match.group(1)) if sub_match else ""
        if code and code in sub:
            picked, href = body, match.group(2)
            break
        if not code and card_name == name:
            picked, href = body, match.group(2)
            break
        if picked is None and card_name == name:
            picked, href = body, match.group(2)
    return picked, href


def fetch_ipo_price(name, code=""):
    """공모가(확정공모가). 재상장·스팩합병처럼 공모가가 없는 종목은 (None, "")."""
    picked, _ = _ipo_card(name, code)
    if picked is None:
        return None, ""
    price_match = re.search(r">확정공모가</dt><dd[^>]*>([^<]*)</dd>", picked)
    if not price_match:
        return None, ""
    digits = re.sub(r"[^0-9]", "", price_match.group(1) or "")
    if not digits:
        return None, ""
    return int(digits), "stock-tracker.co.kr"


BUSINESS_MARKERS = ("사업의 개요", "사업개요")


BUSINESS_NOUNS = (
    "전문업체", "업체", "전문기업", "기업", "회사", "사업부", "사업", "제품군", "제품",
    "솔루션", "플랫폼", "장비", "부품", "소재", "의료기기", "시스템", "서비스",
)


def condense_business(text, limit=42):
    """사업의 개요·사업 설명 문장 → 카드에 넣을 짧은 한 줄."""
    s = re.sub(r"\s+", " ", text or "").strip()
    for _ in range(6):
        before = s
        s = re.sub(r"^(?:요|접기|사업\s*설명|더\s*보기|가\.|나\.|다\.|·|-)\s*", "", s)
        s = re.sub(r"^(?:당사가|당사는|당사의|당사와|당사|회사는|회사의|회사가|저희\s*회사는)\s*", "", s)
        s = re.sub(
            r"^(?:주요\s*제품\s*및\s*솔루션은|주요\s*제품은|주요\s*제품군은|제품군(?:\([^)]*\))?은|"
            r"핵심\s*사업은|주요\s*사업은|사업은)\s*",
            "",
            s,
        )
        s = re.sub(r"^\d{4}년\s*(\d{1,2}월\s*)?(설립되어|설립된|설립한|창립된|출시한)?\s*", "", s)
        s = re.sub(r"^(?:영위하는|영위하고\s*있는|운영하는|제공하는)\s*", "", s)
        if s == before:
            break
    # 영문 표기는 짧게 걷어낸다: '커프리스(Cuffless) 24시간' → '커프리스 24시간'
    s = re.sub(r"\(([A-Za-z0-9 ,.&/'\-]{1,40})\)", "", s)
    s = re.sub(r"\s+", " ", s).strip()

    def finish(value):
        out = value.strip(" .,·-—:;")
        out = re.sub(r"(입니다|입니다\.|으로|이며|하고)$", "", out).strip(" .,·-—:;")
        out = re.sub(r"(을|를|의|와|과|이|가|은|는)$", "", out).strip()
        if len(out) > limit:
            out = out[:limit].rstrip() + "…"
        return out

    # 명사로 끝나는 가장 짧은 구를 고른다. 괄호가 그보다 앞에 있으면 괄호 앞까지만 쓴다.
    nouns = sorted(
        i + len(noun)
        for noun in BUSINESS_NOUNS
        for i in [s.find(noun)]
        if i >= 0 and 6 <= i + len(noun) <= limit
    )
    paren = s.find("(")
    if 5 <= paren <= limit and (not nouns or paren < nouns[0]):
        return finish(s[:paren])
    if nouns:
        return finish(s[: nouns[0]])

    # 없으면 어미·쉼표에서 자른다.
    for marker in ("입니다", "으로,", "으로 ", "이며", "하고,", "영위하고", "영위하는",
                   "로,", ",", "하는", "되는", "하여", "하고", "하며"):
        idx = s.find(marker)
        if 6 <= idx <= limit + 12:
            return finish(s[:idx])
    return finish(s)


def fetch_business_summary(href):
    """공모 상세 페이지의 ‘사업의 개요’·‘사업 설명’ → 짧은 한 줄(주매출·주력 사업)."""
    if not href:
        return ""
    url = href if href.startswith("http") else ("https://www.stock-tracker.co.kr" + href)
    try:
        raw = _http(url, _browser_headers(), timeout=20, retries=1)
    except FetchError:
        return ""
    text = raw.decode("utf-8", "replace")
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = _html.unescape(plain).replace("\xa0", " ").replace("\u3000", " ")
    plain = re.sub(r"\s+", " ", plain)

    candidates = []
    for marker, span in (("사업의 개요", 260), ("사업 설명", 260)):
        idx = plain.find(marker)
        if idx >= 0:
            candidates.append(plain[idx + len(marker): idx + len(marker) + span])
    if not candidates:
        return ""

    def score(phrase):
        if not phrase:
            return -99
        weight = 0
        if re.match(r"^(의|가|은|는|을|를|와|과|이|요)\s", phrase):
            weight -= 4
        if any(bad in phrase for bad in ("한계를", "목표로", "위하여", "경우", "다음과")):
            weight -= 3
        if any(word in phrase for word in (
            "제품", "솔루션", "플랫폼", "부품", "장비", "소재", "의료기기", "반도체",
            "시스템", "서비스", "업체", "기업", "개발", "제조", "공급",
        )):
            weight += 2
        if 8 <= len(phrase) <= 36:
            weight += 1
        if len(phrase) < 6:
            weight -= 3
        return weight

    best, best_score = "", -99
    for candidate in candidates:
        phrase = condense_business(candidate)
        value = score(phrase)
        if value > best_score:  # 같은 점수면 먼저 본 ‘사업의 개요’를 남긴다
            best, best_score = phrase, value
    return best


def fetch_ipo_meta(name, code=""):
    """공모가와 한 줄 사업 설명을 한 번에 — 검색 페이지는 한 번만 받는다."""
    picked, href = _ipo_card(name, code)
    price, source = None, ""
    if picked is not None:
        price_match = re.search(r">확정공모가</dt><dd[^>]*>([^<]*)</dd>", picked)
        if price_match:
            digits = re.sub(r"[^0-9]", "", price_match.group(1) or "")
            if digits:
                price, source = int(digits), "stock-tracker.co.kr"
    business = fetch_business_summary(href)
    return {
        "ipo_price": price,
        "source": source,
        "business": business,
        "business_source": "stock-tracker.co.kr 공모 상세(사업의 개요)" if business else "",
    }


def url_unquote(text):
    import html as _html

    return _html.unescape(text or "")


# 공개 출처(연합뉴스·뉴스핌 등)에서 확인한 예외 종목. 크롤링으로 안 잡히는 경우만 둔다.
IPO_PRICE_FALLBACK = {
    # 미국 기업 DR 상장 — 연합뉴스 2026-07-28 / 뉴스핌 2026-08-13 (확정공모가 12,000원)
    "950260": {"ipo_price": 12000, "source": "연합뉴스 2026-07-28"},
}


# ---------------------------------------------------------------- collection
def _fetch_one(stock, deadline=None):
    try:
        chart = fetch_bars(stock["code"])
        if deadline and time.time() > deadline:
            raise FetchError("시간 초과")
        row = analyze(stock, chart["bars"])
        row["_bars"] = chart["bars"][-CHART_MAX_BARS:]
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
    cache_dir=None,
    allow_theme_index=True,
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
    bars_map = {}
    # 외인·기관·개인 수급은 일봉을 받는 동안 같이 받아 둔다(응답 시간을 늘리지 않으려고).
    trend_pool = None
    trend_future = None
    if cache_dir:
        try:
            trend_pool = ThreadPoolExecutor(max_workers=1)
            trend_future = trend_pool.submit(
                fetch_trend_map,
                [str(s["code"]) for s in stocks],
                max(1, min(workers, 8)),
                5.0,
            )
        except Exception:  # noqa: BLE001 - 수급은 덤이다
            trend_pool, trend_future = None, None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for row, error, stock in pool.map(lambda s: _fetch_one(s, deadline), stocks):
            if row:
                bars = row.pop("_bars", None)
                if bars:
                    bars_map[row["code"]] = bars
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

    if cache_dir:
        try:
            enrich_meta(
                rows,
                cache_dir,
                log=log,
                allow_theme_index=allow_theme_index,
                workers=workers,
            )
        except Exception as exc:  # noqa: BLE001 - 섹터·공모가는 덤이다
            log("섹터·공모가 붙이기를 건너뜁니다: %s" % exc)
    else:
        for row in rows:
            row.setdefault("sector", "")
            row.setdefault("main_business", "")
            row.setdefault("ipo_price", None)
            row.setdefault("ipo_premium_pct", None)
            row.setdefault("dart_eval_price", None)
            row.setdefault("dart_upside_pct", None)
            row.setdefault("dart_tech_special", False)
            row.setdefault("dart_type", "")
            row.setdefault("dart_method", "")
            row.setdefault("dart_base", "")
            row.setdefault("dart_base_short", "")
            row.setdefault("dart_per_dr", False)
            row.setdefault("dart_report_date", "")
            row.setdefault("dart_url", "")
            row.setdefault("dart_note", "")

    # 유통물량·유통금액·다음 의무보유 해제일은 캐시(dart_float.json)로 붙인다.
    if cache_dir:
        apply_float_cache(rows, cache_dir)
        # 재무점수(1~99)는 캐시(dart_finance.json)로 붙인다.
        try:
            apply_finance_cache(rows, cache_dir)
        except Exception:  # noqa: BLE001 - 재무점수는 덤이다
            pass
        # 6개월 차트용 일봉은 latest.json 을 무겁게 하지 않으려고 따로 보관한다.
        try:
            save_charts(cache_dir, bars_map)
        except Exception as exc:  # noqa: BLE001
            log("차트 일봉을 저장하지 못했습니다: %s" % exc)
        # 외인·기관·개인 수급(최근 1일·5거래일 순매수, 외인 지분율): 위에서 같이 받아 둔 결과를 붙인다.
        # 못 받은 종목은 캐시(trend.json)의 이전 값으로, 그것도 없으면 tr 없이 둔다.
        try:
            summaries = trend_future.result(timeout=8) if trend_future else {}
        except Exception as exc:  # noqa: BLE001 - 수급은 덤이다
            summaries = {}
            log("수급 조회를 건너뜁니다: %s" % exc)
        if trend_pool:
            trend_pool.shutdown(wait=False)
        try:
            apply_trend_rows(rows, merge_trend_cache(cache_dir, summaries))
            # 이번에 못 받은 종목은 직전 스냅샷의 수급을 그대로 둔다(태그가 깜빡이지 않게).
            if previous and isinstance(previous.get("stocks"), list):
                prev_tr = {
                    str(r.get("code")): r.get("tr")
                    for r in previous["stocks"]
                    if isinstance(r, dict) and r.get("tr")
                }
                for row in rows:
                    old = prev_tr.get(str(row.get("code")))
                    cur = row.get("tr")
                    if old and (not cur or str(old.get("d", "")) > str(cur.get("d", ""))):
                        row["tr"] = old
        except Exception as exc:  # noqa: BLE001
            log("수급을 붙이지 못했습니다: %s" % exc)

    # 시가총액 = 현재가 × 총상장주식수(유통물량 계산 때 받아 둔 값).
    apply_market_cap(rows)
    missing_cap = [r for r in rows if not r.get("market_cap")][:10]
    if missing_cap:
        with ThreadPoolExecutor(max_workers=min(4, workers)) as pool:
            for row, value in zip(
                missing_cap, pool.map(lambda r: fetch_market_value(r["code"]), missing_cap)
            ):
                if value:
                    row["market_cap"] = value
                    row["market_cap_100mn"] = round(value / 1e8, 1)
                    row["market_cap_src"] = "naver"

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
        "ipo_count": len([r for r in rows if r.get("ipo_price")]),
        "sector_count": len([r for r in rows if r.get("sector")]),
        "dart_count": len([r for r in rows if r.get("dart_eval_price")]),
        "dart_tech_count": len([r for r in rows if r.get("dart_tech_special")]),
        "float_count": len([r for r in rows if r.get("current_float_shares")]),
        "fin_count": len([r for r in rows if isinstance(r.get("fin_score"), int)]),
        "trend_count": len([r for r in rows if r.get("tr")]),
        "market_cap_count": len([r for r in rows if r.get("market_cap")]),
        "business_count": len([r for r in rows if r.get("main_business")]),
        "stocks": rows,
        "failures": failures,
    }
    return payload


# ---------------------------------------------------------------- 유통물량·의무보유
FLOAT_CACHE_NAME = "dart_float.json"
FINANCE_CACHE_NAME = "dart_finance.json"
CHARTS_CACHE_NAME = "charts.json"     # 6개월 차트용 일봉(최대 160거래일) 보관
CHART_MAX_BARS = 160


def _apply_float_rows(rows, cache, as_of=None):
    if _float is None:
        return rows
    try:
        return _float.apply_float(rows, cache, as_of=as_of)
    except Exception:  # noqa: BLE001 - 유통물량은 덤이다
        return rows


def apply_float_data(rows, cache, as_of=None):
    """이미 읽어 둔 유통물량 캐시(dict)로 행을 채운다."""
    return _apply_float_rows(rows, cache or {}, as_of=as_of)


def apply_float_cache(rows, cache_dir, as_of=None):
    """저장된 dart_float.json 만으로 행마다 유통물량 필드를 채운다(네트워크 없음)."""
    if not cache_dir or _float is None:
        return rows
    cache = read_json(os.path.join(cache_dir, FLOAT_CACHE_NAME), None)
    return _apply_float_rows(rows, cache or {}, as_of=as_of)


def float_events_map(cache, as_of=None):
    """캐시 → {코드: [해제 일정]}. 카드의 일정 목록이 이걸 읽는다."""
    if _float is None:
        return {}
    try:
        return _float.events_view(cache or {}, as_of=as_of)
    except Exception:  # noqa: BLE001
        return {}


def update_float(rows, cache_dir, log=print, as_of=None):
    """새 상장 종목만 OpenDART에서 유통물량을 받아 캐시를 채우고, 행에 필드를 붙인다.

    OPENDART_API_KEY 가 없으면 캐시만 쓴다. 반환: (캐시, 새로 추가한 종목 수)
    """
    if _float is None:
        return {}, 0
    data, added = _float.update_float_cache(rows, cache_dir, log=log)
    _apply_float_rows(rows, data or {}, as_of=as_of)
    return data or {}, added


# ---------------------------------------------------------------- finance score
def read_finance_cache(cache_dir):
    """저장된 dart_finance.json (없으면 빈 캐시)."""
    if not cache_dir:
        return {}
    data = read_json(os.path.join(cache_dir, FINANCE_CACHE_NAME), None)
    return data if isinstance(data, dict) else {}


def apply_finance_cache(rows, cache_dir):
    """저장된 dart_finance.json 만으로 행마다 재무점수 배지를 붙인다(네트워크 없음)."""
    if not cache_dir:
        return rows
    if _fin is not None:
        return _fin.apply_finance(rows, read_finance_cache(cache_dir))
    return rows


def update_finance(rows, cache_dir, log=print, force=False):
    """캐시에 없는(또는 오래된) 종목만 OpenDART 재무제표를 받아 점수를 갱신한다.

    OPENDART_API_KEY 가 없으면 캐시만 쓴다. 반환: (캐시, 새로 조회한 종목 수)
    """
    if _fin is None:
        return {}, 0
    data, added = _fin.update_finance_cache(rows, cache_dir, log=log, force=force)
    _fin.apply_finance(rows, data or {})
    return data or {}, added


# ---------------------------------------------------------------- 투자자별 수급(외인·기관·개인)
# 네이버 증권 공개 API 의 투자자별 매매동향(최근 10거래일). 로그인 없이 전 종목 조회된다.
# 카드에는 짧은 태그 하나만, 자세한 수량은 종목을 눌렀을 때 연다(요약만 latest.json 에 싣는다).
TREND_URL = "https://m.stock.naver.com/api/stock/%s/trend?page=1&pageSize=10"
TREND_CACHE_NAME = "trend.json"
TREND_PAGE_DAYS = 5          # 누적 순매수 기간(거래일)


def _trend_headers():
    return {
        "User-Agent": UA_MOBILE,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Referer": "https://m.stock.naver.com/",
    }


def _int_or_none(text):
    """'+273,962' -> 273962, '-171' -> -171, 빈 값·'-' -> None."""
    s = str(text if text is not None else "").replace(",", "").strip()
    if not s or s in ("-", "--"):
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _ratio_or_none(text):
    """'1.97%' -> 1.97."""
    s = str(text if text is not None else "").replace("%", "").replace(",", "").strip()
    if not s or s in ("-", "--"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fetch_trend(code):
    """네이버 증권 투자자별 매매동향(최신순 10거래일).

    각 행: {"d": 영업일(YYYYMMDD), "i": 개인, "f": 외국인, "o": 기관, "v": 거래량, "fr": 외인 지분율(%)}
    수량은 순매수 주식수(양수=순매수, 음수=순매도)다.
    """
    raw = _http(TREND_URL % code, _trend_headers(), timeout=5, retries=1)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FetchError("수급 JSON 해석 실패: %s" % exc)
    if isinstance(data, dict):
        data = data.get("items") or []
    if not isinstance(data, list):
        raise FetchError("수급 응답 형식이 다릅니다")
    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        day = str(item.get("bizdate") or "")
        if len(day) != 8 or not day.isdigit():
            continue
        rows.append(
            {
                "d": day,
                "i": _int_or_none(item.get("individualPureBuyQuant")),
                "f": _int_or_none(item.get("foreignerPureBuyQuant")),
                "o": _int_or_none(item.get("organPureBuyQuant")),
                "v": _int_or_none(item.get("accumulatedTradingVolume")),
                "fr": _ratio_or_none(item.get("foreignerHoldRatio")),
            }
        )
    if not rows:
        raise FetchError("수급 데이터가 비어 있습니다")
    rows.sort(key=lambda r: r["d"], reverse=True)
    return rows


def trend_tag(i1, f1, o1, i5, f5, o5, volume=None):
    """당일 순매수에서 카드에 붙일 짧은 수급 태그 하나를 고른다.

    - 거래량의 0.5% 미만인 흐름은 잡음으로 보고 0으로 똠다.
    - 외인·기관이 둘 다 순매수면 '외인·기관 매수'.
    - 그 외에는 가장 크게 움직인 주체가 기준(외인 매수/이탈, 기관 매수, 개인 위주).
    - 5거래일 누적도 외인(기관)이 순매도면 '이탈', 아니면 '매도'.
    """
    i1, f1, o1 = i1 or 0, f1 or 0, o1 or 0
    f5, o5 = f5 or 0, o5 or 0
    if volume:
        floor = volume * 0.005
        if abs(i1) < floor:
            i1 = 0
        if abs(f1) < floor:
            f1 = 0
        if abs(o1) < floor:
            o1 = 0
    if f1 > 0 and o1 > 0:
        return "외인·기관 매수"
    flows = (("i", i1), ("f", f1), ("o", o1))
    who, value = max(flows, key=lambda kv: abs(kv[1]))
    if value == 0:
        return "수급 중립"
    if who == "i":
        if value > 0:
            return "개인 위주"
        if f1 > 0:
            return "외인 매수"
        if o1 > 0:
            return "기관 매수"
        return "개인 매도"
    if who == "f":
        if value > 0:
            return "외인 매수"
        return "외인 이탈" if f5 < 0 else "외인 매도"
    if value > 0:
        return "기관 매수"
    return "기관 이탈" if o5 < 0 else "기관 매도"


def trend_from_rows(rows):
    """fetch_trend() 결과(최신순) -> 최근 1일·5거래일 순매수·외인 지분율 요약.

    api/load 64KB 제한을 아끼려고 키를 짧게 쓴다.
      d=기준일(YYYYMMDD), i1/f1/o1=개인/외인/기관 1일 순매수 주식수,
      i5/f5/o5=최근 5거래일 누적, fr=외인 지분율(%), fd=전일 대비(%p),
      n=5거래일이 안 되는 신규 상장의 실제 합산 일수, tg=수급 태그
    """
    if not rows:
        return None
    latest = rows[0]
    days = rows[:TREND_PAGE_DAYS]

    def total(key):
        vals = [r.get(key) for r in days if r.get(key) is not None]
        return sum(vals) if vals else None

    i1, f1, o1 = latest.get("i"), latest.get("f"), latest.get("o")
    i5, f5, o5 = total("i"), total("f"), total("o")
    out = {"d": latest["d"], "i1": i1, "f1": f1, "o1": o1, "i5": i5, "f5": f5, "o5": o5}
    fr = latest.get("fr")
    if fr is not None:
        out["fr"] = round(fr, 2)
        prev = rows[1].get("fr") if len(rows) > 1 else None
        if prev is not None:
            out["fd"] = round(fr - prev, 2)
    if len(days) < TREND_PAGE_DAYS:
        out["n"] = len(days)
    out["tg"] = trend_tag(i1, f1, o1, i5, f5, o5, latest.get("v"))
    return out


def fetch_trend_map(codes, workers=8, deadline_s=5.0):
    """코드마다 수급 요약을 병렬로 받는다. 실패한 코드는 빠지고 예외를 올리지 않는다."""
    started = time.time()
    out = {}

    def one(code):
        if deadline_s and time.time() - started > deadline_s:
            return code, None
        try:
            return code, trend_from_rows(fetch_trend(code))
        except Exception:  # noqa: BLE001 - 한 종목 실패로 수급 전체를 멈추지 않는다
            return code, None

    if not codes:
        return out
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for code, summary in pool.map(one, codes):
            if summary:
                out[str(code)] = summary
    return out


def read_trend_cache(cache_dir):
    if not cache_dir:
        return {}
    data = read_json(os.path.join(cache_dir, TREND_CACHE_NAME), None)
    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        return data
    return {}


def merge_trend_cache(cache_dir, summaries):
    """새 수급 요약을 trend.json 캐시에 합치고 전체 items 를 돌려준다."""
    if not cache_dir:
        return dict(summaries or {})
    cache = read_trend_cache(cache_dir)
    items = dict(cache.get("items") or {})
    if summaries:
        items.update(summaries)
    payload = {
        "updated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "count": len(items),
        "description": (
            "종목별 투자자별 매매동향 요약(d=기준일, i/f/o=개인/외인/기관 순매수 주식수, "
            "1=1일·5=5거래일 누적, fr=외인 지분율 %, fd=전일 대비 %p, n=5일 미만 신규 상장 합산 일수, "
            "tg=수급 태그) — 카드 태그와 상세 팝업이 이 값을 쓴다."
        ),
        "items": items,
    }
    path = os.path.join(cache_dir, TREND_CACHE_NAME)
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        pass
    return items


def apply_trend_rows(rows, items):
    """캐시 items -> 각 행의 tr 필드."""
    n = 0
    for row in rows:
        item = (items or {}).get(str(row.get("code")))
        if item:
            row["tr"] = item
            n += 1
    return n


def update_trend(rows, cache_dir, log=print, workers=8, deadline_s=5.0):
    """종목마다 수급을 받아 행에 tr 로 붙이고 캐시에 남긴다. 실패한 종목은 캐시 값 유지."""
    codes = [str(r.get("code")) for r in rows if r.get("code")]
    try:
        summaries = fetch_trend_map(codes, workers=workers, deadline_s=deadline_s)
    except Exception as exc:  # noqa: BLE001 - 수급은 덤이다
        if log:
            log("수급 조회를 건너뜁니다: %s" % exc)
        summaries = {}
    items = merge_trend_cache(cache_dir, summaries) if cache_dir else summaries
    apply_trend_rows(rows, items)
    return items, len(summaries)


# ---------------------------------------------------------------- daily bars
# 6개월 차트(최대 160거래일)는 latest.json 에 넣으면 무거워지므로 charts.json 에 따로 둔다.
def save_charts(cache_dir, bars_map):
    """이번 수집에서 받은 일봉을 charts.json 에 합쳐 저장한다(못 받은 종목은 이전 값 유지)."""
    if not cache_dir:
        return {}
    path = os.path.join(cache_dir, CHARTS_CACHE_NAME)
    data = read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        data = {"updated_at": "", "items": {}}
    items = data["items"]
    for code, bars in (bars_map or {}).items():
        if not bars:
            continue
        items[str(code)] = [[str(b[0])] + [int(x) for x in b[1:6]] for b in bars if b]
    data["updated_at"] = datetime.now(KST).isoformat(timespec="seconds")
    data["count"] = len(items)
    data["description"] = (
        "종목별 일봉(최대 %d거래일, [날짜, 시가, 고가, 저가, 종가, 거래량]) — "
        "카드의 6개월 차트가 이 파일을 읽는다." % CHART_MAX_BARS
    )
    tmp = path + ".tmp"
    try:
        folder = os.path.dirname(os.path.abspath(path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        pass
    return data


def load_chart(cache_dir, code):
    """저장된 charts.json 에서 종목 하나의 일봉. 없으면 None."""
    if not cache_dir or not code:
        return None
    data = read_json(os.path.join(cache_dir, CHARTS_CACHE_NAME), None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        return None
    bars = data["items"].get(str(code))
    return bars if isinstance(bars, list) and bars else None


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
                "sector": r.get("sector") or "",
                "ipo_price": r.get("ipo_price"),
                "manual": bool(r.get("manual")),
            }
            for r in payload["stocks"]
        ],
    }
    write_json(os.path.join(state_dir, "latest.json"), payload)
    write_json(os.path.join(state_dir, "watchlist.json"), watchlist)


# ---------------------------------------------------------------- check logic
def signal_line(row):
    sector = row.get("sector") or ""
    return (
        "%s(%s) | 현재가 %s원(%s%%) | 신저가 %s원(%s) 이후 %d거래일 미갱신 | "
        "5일선 %s원 대비 %s%% | 거래량 %.2f배 | 고점대비 -%s%% | %s"
        % (
            row["name"],
            "%s · %s" % (row["code"], sector) if sector else row["code"],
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
        payload = collect(
            window_days,
            log=note,
            previous=previous,
            overrides=overrides,
            cache_dir=state_dir,  # 섹터·공모가 캐시(state/sectors.json, state/ipo_meta.json)
        )
    except FetchError as exc:
        print("신규상장주 관측 실패: %s" % exc, file=sys.stderr)
        return 2

    # 새 상장 종목이 생겼으면 DART 목표밸류 캐시도 함께 갱신한다(키가 있을 때만 조회).
    try:
        update_dart_valuations(payload["stocks"], state_dir, log=note)
        payload["dart_count"] = len([r for r in payload["stocks"] if r.get("dart_eval_price")])
        payload["dart_tech_count"] = len([r for r in payload["stocks"] if r.get("dart_tech_special")])
    except Exception as exc:  # noqa: BLE001 - DART 갱신이 실패해도 시세 감시는 계속
        note("DART 목표밸류 갱신을 건너뜁니다: %s" % exc)

    # 유통물량·의무보유확약도 새 종목만 받아 캐시를 채운다(키가 있을 때만 조회).
    try:
        _, float_added = update_float(payload["stocks"], state_dir, log=note)
        payload["float_count"] = len([r for r in payload["stocks"] if r.get("current_float_shares")])
        if float_added:
            note("유통물량 캐시 갱신: +%d종목" % float_added)
    except Exception as exc:  # noqa: BLE001 - 유통물량이 실패해도 시세 감시는 계속
        note("유통물량 갱신을 건너뜁니다: %s" % exc)

    # 재무점수(1~99): 캐시에 없는(또는 오래된) 종목만 받아 캐시를 채운다(키가 있을 때만 조회).
    try:
        _, fin_added = update_finance(payload["stocks"], state_dir, log=note)
        payload["fin_count"] = len([r for r in payload["stocks"] if isinstance(r.get("fin_score"), int)])
        if fin_added:
            note("재무점수 캐시 갱신: %d종목" % fin_added)
    except Exception as exc:  # noqa: BLE001 - 재무점수가 실패해도 시세 감시는 계속
        note("재무점수 갱신을 건너뜁니다: %s" % exc)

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
