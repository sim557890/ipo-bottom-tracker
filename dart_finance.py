"""신규상장주 재무점수(1~99) 엔진 (표준 라이브러리만 사용).

OpenDART 재무제표 API(`fnlttSinglAcntAll`)에서 종목마다 **가장 최근에 나온 보고서**
(분기보고서 → 반기 → 1분기 → 사업보고서 순으로 있는 것 중 최신)를 받아

- 손익계산서: 매출액·영업이익·당기순이익
- 재무상태표: 자산·부채·자본·유동자산·유동부채·현금및현금성자산

를 뽑고, 전년 같은 보고서(없으면 전년 사업보고서)와 비교해 성장률을 낸 뒤
수익성 50점 + 안정성 30점 + 성장성 20점으로 점수를 매긴다.

점수는 자료가 있는 항목만으로 계산해 99점 만점으로 환산하고 1~99로 자른다.
(신규 상장주는 비교할 전년 실적이 없는 경우가 많아, 그때는 성장성 항목을 빼고
나머지로 환산한다. 자료가 하나도 없으면 점수를 내지 않고 note 에 이유를 남긴다.)

캐시 파일은 `dart_finance.json` 이고, 엔진(engine.py)이 이 파일을 읽어
latest.json 의 종목 행마다 `fin_score`·`fin_grade`·`fin_period`·`fin_note` 를 붙인다.
카드에는 `재무 {점수}점` 배지 하나만 보이고, 누르면 상세(매출·영업이익·이익률·부채비율·
현금성자산·점수 근거)를 연다.
"""
from __future__ import annotations

import os
import time
import urllib.parse
from datetime import datetime

try:  # 같은 폴더의 엔진(HTTP·DART 호출·JSON 입출력)을 그대로 쓴다.
    import engine  # noqa: F401
except Exception:  # pragma: no cover - 단독 실행 대비
    engine = None

CACHE_NAME = "dart_finance.json"
RECHECK_DAYS = 7            # 이 기간이 지나면 새 보고서가 나왔는지 다시 본다

# 보고서 코드: 11011 사업보고서, 11012 반기보고서, 11013 1분기, 11014 3분기
REPORT_LABELS = {
    "11011": "사업보고서",
    "11012": "반기보고서",
    "11013": "1분기보고서",
    "11014": "3분기보고서",
}
REPORT_SHORT = {"11011": "FY", "11012": "H1", "11013": "Q1", "11014": "Q3"}

REVENUE_NAMES = ("매출액", "수익(매출액)", "영업수익", "수익", "매출")
OPERATING_NAMES = ("영업이익", "영업손익")
NET_NAMES = ("당기순이익", "분기순이익", "반기순이익", "총당기순이익")
CASH_NAMES = ("현금및현금성자산", "현금성자산")


def _norm(name):
    """계정명 정규화 — '유동 자산'·'당기순이익(손실)' 같은 표기 차이를 없앤다."""
    text = str(name or "").replace(" ", "").replace("\u3000", "")
    for tail in ("(손실)", "(이익)", "(손실액)", "(이익액)"):
        if text.endswith(tail):
            text = text[: -len(tail)]
    return text


def _clean(text):
    key = os.environ.get("OPENDART_API_KEY") or ""
    msg = str(text or "")
    if key:
        msg = msg.replace(key, "[secret]").replace(urllib.parse.quote(key), "[secret]")
    return msg


def _amount(value):
    """'1,234,567' · '-12,345' · '-' → int 또는 None."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace(" ", "")
    if not text or text in ("-", "–"):
        return None
    try:
        return int(round(float(text)))
    except (TypeError, ValueError):
        return None


def _pick_named(items, names, sj_prefer=None):
    """계정명 후보 중 첫 번째로 값이 있는 것. sj_prefer(예: 'IS')를 먼저 본다."""
    wanted = [_norm(n) for n in names]
    buckets = []
    if sj_prefer:
        buckets.append([i for i in items if i.get("sj_div") == sj_prefer])
    buckets.append(items)
    for bucket in buckets:
        for name in wanted:
            for item in bucket:
                if _norm(item.get("account_nm")) != name:
                    continue
                value = _amount(item.get("thstrm_amount"))
                if value is not None:
                    return value
    return None


def _metrics_from(items):
    """fnlttSinglAcntAll 응답 목록 → 지표 dict."""
    return {
        "revenue": _pick_named(items, REVENUE_NAMES, "IS") or _pick_named(items, REVENUE_NAMES, "CIS"),
        "operating": _pick_named(items, OPERATING_NAMES, "IS"),
        "net": _pick_named(items, NET_NAMES, "IS"),
        "assets": _pick_named(items, ("자산총계",), "BS"),
        "liabilities": _pick_named(items, ("부채총계",), "BS"),
        "equity": _pick_named(items, ("자본총계",), "BS"),
        "current_assets": _pick_named(items, ("유동자산",), "BS"),
        "current_liab": _pick_named(items, ("유동부채",), "BS"),
        "cash": _pick_named(items, CASH_NAMES, "BS"),
    }


def _fetch_report(corp_code, year, report_code, fs_div, log=print):
    """한 보고서의 계정 목록. 자료가 없으면 None."""
    try:
        raw = engine._opendart_get(
            "fnlttSinglAcntAll.json",
            {
                "corp_code": corp_code,
                "bsns_year": str(year),
                "reprt_code": report_code,
                "fs_div": fs_div,
            },
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - 한 번 실패는 '자료 없음'과 같게 다룬다
        log("재무: %s %s %s 조회 실패 %s" % (corp_code, year, report_code, _clean(exc)))
        return None
    try:
        data = engine.json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if str(data.get("status") or "") != "000":
        return None
    items = data.get("list") or []
    return items or None


def _candidate_reports(now=None):
    """(연도, 보고서코드) 후보 — 최신 순. 12월 중순 기준 3분기보고서까지 나온다."""
    now = now or datetime.now(engine.KST)
    year = now.year
    out = []
    for y in (year, year - 1, year - 2):
        for code in ("11014", "11012", "11013", "11011"):
            out.append((y, code))
    return out


def _fetch_latest(corp_code, log=print):
    """가장 최근 보고서의 계정 목록과 그 보고서 정보(연도·코드·연결/별도)."""
    for year, code in _candidate_reports():
        for fs_div in ("CFS", "OFS"):
            items = _fetch_report(corp_code, year, code, fs_div, log=log)
            if items:
                return {
                    "items": items,
                    "year": year,
                    "report_code": code,
                    "fs_div": fs_div,
                }
            time.sleep(0.12)
    return None


def _fetch_previous(corp_code, year, report_code, fs_div, log=print):
    """전년 같은 보고서 → 전년 사업보고서 순으로 시도."""
    tries = [(year - 1, report_code), (year - 1, "11011")]
    seen = set()
    for y, code in tries:
        if (y, code) in seen:
            continue
        seen.add((y, code))
        for div in (fs_div, "OFS" if fs_div == "CFS" else "CFS"):
            items = _fetch_report(corp_code, y, code, div, log=log)
            if items:
                return _metrics_from(items)
            time.sleep(0.12)
    return {}


def _ratio(part, whole, digits=1):
    if part is None or whole in (None, 0):
        return None
    return round(part / whole * 100, digits)


def ratios_of(metrics):
    revenue = metrics.get("revenue")
    liabilities = metrics.get("liabilities")
    equity = metrics.get("equity")
    out = {
        "op_margin": _ratio(metrics.get("operating"), revenue),
        "net_margin": _ratio(metrics.get("net"), revenue),
        "debt_ratio": _ratio(liabilities, equity),
        "cash_to_debt": (round(metrics["cash"] / liabilities, 2)
                         if metrics.get("cash") is not None and liabilities else None),
        "current_ratio": _ratio(metrics.get("current_assets"), metrics.get("current_liab")),
    }
    prev = metrics.get("revenue_prev")
    out["revenue_growth"] = (round((revenue / prev - 1) * 100, 1)
                             if revenue is not None and prev not in (None, 0) else None)
    prev_op = metrics.get("operating_prev")
    out["operating_growth"] = (round((metrics["operating"] / prev_op - 1) * 100, 1)
                               if metrics.get("operating") is not None and prev_op not in (None, 0)
                               else None)
    return out


def _step(value, table):
    for limit, points in table:
        if value >= limit:
            return points
    return table[-1][1]


def score_metrics(metrics, ratios):
    """수익성 50 + 안정성 30 + 성장성 20 → 1~99점. (점수, 등급, 근거 목록)"""
    earned = 0.0
    avail = 0.0
    basis = []

    def add(label, max_points, points):
        nonlocal earned, avail
        avail += max_points
        earned += points
        basis.append("%s %s (%d/%d)" % (label, ("+%d" % points) if points else "0", points, max_points))

    op = metrics.get("operating")
    if op is not None:
        add("영업이익 흑자" if op > 0 else "영업이익 적자", 14, 14 if op > 0 else 0)
    net = metrics.get("net")
    if net is not None:
        add("당기순이익 흑자" if net > 0 else "당기순이익 적자", 10, 10 if net > 0 else 0)

    opm = ratios.get("op_margin")
    if opm is not None:
        add("영업이익률 %.1f%%" % opm, 10,
            _step(opm, [(20, 10), (10, 8), (5, 5), (0, 3), (-1e9, 0)]))
    nm = ratios.get("net_margin")
    if nm is not None:
        add("순이익률 %.1f%%" % nm, 8,
            _step(nm, [(10, 8), (5, 5), (0, 2), (-1e9, 0)]))

    prev_op = metrics.get("operating_prev")
    if op is not None and prev_op is not None:
        improved = op > prev_op
        growth = ratios.get("operating_growth")
        add("영업이익 전년 대비 %s%s" % ("개선" if improved else "감소",
                                       " (%.1f%%)" % growth if growth is not None else ""),
            8, 8 if improved else 0)

    debt = ratios.get("debt_ratio")
    if debt is not None:
        add("부채비율 %.1f%%" % debt, 15,
            _step(-debt, [(-50, 15), (-100, 12), (-200, 8), (-300, 4), (-1e9, 0)]))
    cash_ratio = ratios.get("cash_to_debt")
    if cash_ratio is not None:
        add("현금성자산/부채 %.2f" % cash_ratio, 8,
            _step(cash_ratio, [(0.5, 8), (0.3, 6), (0.15, 4), (0.05, 2), (-1e9, 0)]))
    current = ratios.get("current_ratio")
    if current is not None:
        add("유동비율 %.1f%%" % current, 7,
            _step(current, [(150, 7), (100, 5), (70, 3), (-1e9, 0)]))

    growth = ratios.get("revenue_growth")
    if growth is not None:
        add("매출 성장률 %.1f%%" % growth, 20,
            _step(growth, [(50, 20), (30, 16), (15, 12), (5, 8), (0, 5), (-1e9, 1)]))

    if avail <= 0:
        return None, "", basis
    score = int(round(earned / avail * 99))
    score = max(1, min(99, score))
    grade = "good" if score >= 70 else ("mid" if score >= 40 else "weak")
    return score, grade, basis


def build_entry(row, corp_code, log=print):
    """종목 하나의 재무 항목. 자료가 없으면 note 만 담은 항목."""
    code = str(row.get("code") or "")
    name = row.get("name") or code
    entry = {
        "score": None,
        "grade": "",
        "period": "",
        "period_label": "",
        "fs_div": "",
        "fs_label": "",
        "metrics": {},
        "ratios": {},
        "basis": [],
        "note": "",
        "checked_at": datetime.now(engine.KST).isoformat(timespec="seconds"),
        "corp_code": corp_code or "",
    }
    if not corp_code:
        entry["note"] = "DART 고유번호 없음 — 금융감독원 공시 대상이 아닙니다"
        return entry

    found = _fetch_latest(corp_code, log=log)
    if not found:
        entry["note"] = "공시 재무제표 없음(상장 전 재무 공시 미비)"
        return entry

    metrics = _metrics_from(found["items"])
    previous = _fetch_previous(corp_code, found["year"], found["report_code"],
                               found["fs_div"], log=log)
    metrics["revenue_prev"] = previous.get("revenue")
    metrics["operating_prev"] = previous.get("operating")
    metrics["net_prev"] = previous.get("net")

    ratios = ratios_of(metrics)
    score, grade, basis = score_metrics(metrics, ratios)
    if score is not None and metrics.get("revenue") is None:
        # 매출액이 없는 종목(금융업·지주회사 등)은 이익과 재무상태만으로 나온 값이라
        # 실제보다 높게 보이므로 79점을 넘지 않게 누른다.
        score = min(score, 79)
        grade = "good" if score >= 70 else ("mid" if score >= 40 else "weak")

    entry.update({
        "score": score,
        "grade": grade,
        "period": "%d.%s" % (found["year"], REPORT_SHORT.get(found["report_code"], "")),
        "period_label": "%d년 %s" % (found["year"], REPORT_LABELS.get(found["report_code"], "")),
        "fs_div": found["fs_div"],
        "fs_label": "연결" if found["fs_div"] == "CFS" else "별도",
        "metrics": {k: v for k, v in metrics.items()},
        "ratios": ratios,
        "basis": basis,
    })
    if metrics.get("revenue") is None:
        entry["note"] = "매출액 계정이 없어(금융업 등) 이익·재무상태만으로 계산한 참고 점수입니다"
    elif ratios.get("revenue_growth") is None:
        entry["note"] = "전년 같은 기간 실적 없음 — 성장성 항목 제외하고 계산"
    if score is not None:
        log(
            "재무점수: %s(%s) %d점 · %s %s · 매출 %s · 영업이익 %s"
            % (
                name,
                code,
                score,
                entry["period_label"],
                entry["fs_label"],
                _eok(metrics.get("revenue")),
                _eok(metrics.get("operating")),
            )
        )
    else:
        log("재무점수 없음: %s(%s) — %s" % (name, code, entry["note"]))
    return entry


def _eok(value):
    if value is None:
        return "–"
    eok = value / 1e8
    if abs(eok) >= 10000:
        return "%.1f조원" % (eok / 10000)
    return "%.1f억원" % eok


# ------------------------------------------------------------------ 캐시 갱신
def _counts(items):
    scored = [v for v in items.values() if isinstance(v.get("score"), int)]
    return {
        "total": len(items),
        "scored": len(scored),
        "good": len([v for v in scored if v.get("score", 0) >= 70]),
        "mid": len([v for v in scored if 40 <= v.get("score", 0) < 70]),
        "weak": len([v for v in scored if v.get("score", 0) < 40]),
        "unscored": len(items) - len(scored),
    }


def _stale(entry, now=None):
    try:
        stamped = datetime.fromisoformat(str(entry.get("checked_at") or ""))
    except (TypeError, ValueError):
        return True
    now = now or datetime.now(engine.KST)
    return (now - stamped).days >= RECHECK_DAYS


def update_finance_cache(rows, cache_dir, log=print, force=False):
    """캐시에 없는 종목과 오래된 종목만 OpenDART에서 재무제표를 받아 갱신한다.

    OPENDART_API_KEY 가 없으면 조회하지 않고 캐시만 돌려준다.
    반환: (캐시 데이터, 새로 조회한 종목 수)
    """
    path = os.path.join(cache_dir, CACHE_NAME)
    data = engine.read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        data = {
            "updated_at": "",
            "source": "OpenDART 재무제표(fnlttSinglAcntAll) — 종목별 최신 보고서",
            "description": "종목별 매출액·영업이익·당기순이익·부채·자본·현금성자산과 재무점수(1~99) 캐시. 화면에는 '재무 N점' 배지로만 보이고 누르면 상세를 연다.",
            "items": {},
        }
    items = data["items"]
    if not os.environ.get("OPENDART_API_KEY"):
        log("OPENDART_API_KEY 환경변수가 없어 재무제표 재조회 없이 캐시만 사용합니다")
        return data, 0

    targets = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("code"):
            continue
        entry = items.get(row["code"])
        if force or entry is None or _stale(entry):
            targets.append(row)
    if not targets:
        return data, 0

    corp_map = None
    added = 0
    for row in targets:
        code = row["code"]
        try:
            if corp_map is None:
                corp_map = engine.load_dart_corp_map(cache_dir, log=log)
            if code not in corp_map:
                corp_map = engine.load_dart_corp_map(cache_dir, force=True, log=log)
            entry = build_entry(row, corp_map.get(code), log=log)
        except Exception as exc:  # noqa: BLE001 - 한 종목 실패가 전체를 막지 않게
            log("재무제표 조회 실패 %s(%s): %s" % (row.get("name"), code, _clean(exc)))
            continue
        items[code] = entry
        added += 1
        time.sleep(0.2)

    if added:
        data["items"] = items
        data["updated_at"] = datetime.now(engine.KST).isoformat(timespec="seconds")
        data["counts"] = _counts(items)
        try:
            engine.write_json(path, data)
        except OSError as exc:
            log("dart_finance.json 저장 실패: %s" % exc)
    return data, added


def apply_finance(rows, cache):
    """캐시를 종목 행에 붙인다(카드 배지가 읽는 값)."""
    items = cache.get("items", cache) if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        items = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = items.get(row.get("code")) or {}
        if not isinstance(item, dict):
            item = {}
        score = item.get("score")
        row["fin_score"] = score if isinstance(score, int) else None
        row["fin_grade"] = item.get("grade") or ""
        row["fin_period"] = item.get("period") or ""
        row["fin_note"] = item.get("note") or ""
    return rows


if __name__ == "__main__":  # 간단한 단독 확인용
    import json
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    payload = engine.read_json(os.path.join(here, "data", "latest.json"), {}) or {}
    corp = engine.load_dart_corp_map(os.path.join(here, "data"), log=print)
    for row in (payload.get("stocks") or [])[:3]:
        entry = build_entry(row, corp.get(row["code"]))
        print(json.dumps(entry, ensure_ascii=False)[:400])
    sys.exit(0)
