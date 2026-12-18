"""신규상장주 유통물량·유통금액·의무보유확약 엔진 (표준 라이브러리만 사용).

OpenDART 문서 두 가지에서 종목별 유통물량 정보를 뽑아 캐시(dart_float.json)에 둔다.

1) [발행조건확정]증권신고서(지분증권·증권예탁증권)
   - 「상장 후 시점별 유통가능주식 현황」 표 → 상장일 유통가능물량과 시점별 누적 유통가능물량
   - 「상장 후 유통제한 및 유통가능주식수 현황」 표 → 주주별 매각제한물량·매각제한기간
   - 공모 후 상장예정주식수(총주식수)
2) 증권발행실적보고서
   - 「기관투자자 의무보유확약기간별 배정현황」 표 → 15일·1개월·3개월·6개월 확약 배정분

중복 계산 방지 원칙
  증권신고서의 '유통가능물량'은 공모주(기관 의무보유확약분 포함)를 이미 유통가능으로 센다.
  그래서 기관 확약분은 상장일 유통가능물량에서 빼 두고(initial_float_free_shares),
  해제일이 지날 때마다 다시 더해 현재 유통물량을 만든다. 보호예수(주주별 매각제한) 물량은
  신고서의 누적 유통가능물량 표에도 들어 있으므로 그 표의 증가분만 해제 물량으로 센다.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import time
import urllib.parse
import zipfile
import io
from datetime import date, datetime, timedelta

try:  # 같은 폴더의 엔진(HTTP·DART 원문 받기)을 그대로 쓴다.
    import engine  # noqa: F401
except Exception:  # pragma: no cover - 단독 실행 대비
    engine = None

CACHE_NAME = "dart_float.json"
PERF_LOOKBACK_DAYS = 500

_TABLE_RE = re.compile(r"<TABLE\b.*?</TABLE>", re.S | re.I)
_TR_RE = re.compile(r"<TR\b.*?</TR>", re.S | re.I)
_CELL_RE = re.compile(r"<(TD|TH|TE|TU)\b[^>]*>(.*?)</\1>", re.S | re.I)
_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")

_PERIOD_RE = re.compile(
    r"(?:상장\s*일(?:로부터)?\s*(?:기준)?\s*)?"
    r"(\d+)\s*(일|개월|년)"
    r"(?:\s*(\d+)\s*개월)?"
)
_SCHED_LABEL_RE = re.compile(
    r"상장\s*(?:당일|일|후?\s*\d+\s*(?:개월|년)|\d+\s*(?:개월|년))"
)
_TOTAL_TEXT_RE = re.compile(r"상장\s*예정\s*주식수[^\d]{0,40}([\d,]{5,})")
_INITIAL_TEXT_RE = re.compile(
    r"상장\s*(?:일|당일)\s*(?:기준\s*)?유통가능\s*(?:물량은|주식수는|물량)\s*([\d,]{5,})"
)


def _cell_text(raw):
    t = re.sub(r"<[^>]+>", "", raw or "")
    t = _html.unescape(t)
    t = t.replace("\xa0", " ").replace("\u3000", " ")
    return re.sub(r"\s+", " ", t).strip()


def tables(xml):
    """문서의 표를 행/셀 텍스트로 뽑는다(TD·TH·TE·TU 모두)."""
    out = []
    for tm in _TABLE_RE.finditer(xml):
        rows = []
        for rm in _TR_RE.finditer(tm.group(0)):
            rows.append([_cell_text(c[1]) for c in _CELL_RE.findall(rm.group(0))])
        out.append(rows)
    return out


def _nums(text):
    vals = []
    for x in _NUM_RE.findall(str(text or "").replace(",", "")):
        try:
            f = float(x)
        except ValueError:
            continue
        vals.append(int(f) if f.is_integer() else f)
    return vals


def _pct(text):
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", str(text or ""))
    return float(m.group(1)) if m else None


def parse_period(text):
    """'상장일로부터 2년 6개월' → ('2년 6개월', 30개월, 0일)."""
    s = str(text or "")
    m = _PERIOD_RE.search(s)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    months = 0
    days = 0
    if unit == "일":
        days = n
    elif unit == "개월":
        months = n
    else:
        months = n * 12
    if m.group(3):
        months += int(m.group(3))
    label = "%d%s" % (n, unit)
    if m.group(3):
        label += " %s개월" % m.group(3)
    return {"label": label, "months": months, "days": days}


def add_period(listed_at, months=0, days=0):
    try:
        base = datetime.strptime(listed_at, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if days:
        return (base + timedelta(days=days)).isoformat()
    y = base.year + (base.month - 1 + months) // 12
    m = (base.month - 1 + months) % 12 + 1
    d = base.day
    while True:  # 2월 31일 같은 날짜 보정
        try:
            return date(y, m, d).isoformat()
        except ValueError:
            d -= 1


# ------------------------------------------------------------------ 증권신고서
def _is_pct_cell(cell):
    s = str(cell or "")
    if "%" in s:
        return True
    m = re.fullmatch(r"\d{1,3}(?:\.\d+)?", s.replace(",", "").strip())
    if m and "." in s:
        return float(s.replace(",", "")) < 100
    return False


def parse_float_schedule(all_tables):
    """「상장 후 시점별 유통가능주식 현황」 표를 찾아 시점별 누적 유통가능물량을 돌려준다.

    표 모양 세 가지를 모두 받는다.
      A) 구분 | 유통가능 주식수 | 비율
      B) 구분 | 추가 출회가능(주식수, 지분율) | 누적 유통가능(주식수, 지분율)
      C) 구분 | 공모 후 기준(주식수, 비율) | 주식매수선택권 행사 시(주식수, 비율)
    A·C는 첫 주식수, B는 마지막(누적) 주식수가 그 시점의 유통가능물량이다.
    """
    best = None
    for rows in all_tables:
        head = " ".join(" ".join(r) for r in rows[:3])
        cumulative = "누적" in head and "추가" in head
        picked = []
        for row in rows:
            if not row:
                continue
            label = row[0]
            if not _SCHED_LABEL_RE.search(label):
                continue
            if "유통가능" not in label and "출회가능" not in label:
                continue
            shares_vals = [
                int(_nums(c)[0])
                for c in row[1:]
                if _nums(c) and not _is_pct_cell(c)
            ]
            if not shares_vals:
                continue
            shares = shares_vals[-1] if cumulative else shares_vals[0]
            pcts = [
                _pct(c) if _pct(c) is not None else _nums(c)[0]
                for c in row[1:]
                if _is_pct_cell(c) and _nums(c)
            ]
            pct = None
            if pcts:
                pct = pcts[-1] if cumulative else pcts[0]
            period = parse_period(label) if not re.match(r"^상장\s*(일|당일)", label) else None
            picked.append(
                {
                    "label": label,
                    "period": period,
                    "shares": int(shares),
                    "pct": pct,
                    "unit_dr": "DR" in " ".join(row),
                }
            )
        if len(picked) < 2:
            continue
        # 누적 유통가능물량은 단조 증가해야 한다(정상 표). 마지막(가장 최근 정정) 표를 쓴다.
        increasing = all(
            picked[i]["shares"] <= picked[i + 1]["shares"] for i in range(len(picked) - 1)
        )
        if not increasing:
            continue
        if best is None or len(picked) >= len(best):
            best = picked
    return best


HEADER_WORDS = {
    "보통주",
    "기명식보통주",
    "증권예탁증권",
    "최대주주등",
    "소계",
    "합계",
    "합 계",
    "공모주주",
    "공모",
    "의무인수",
    "타인",
    "벤처금융",
    "-",
}


def parse_holder_lockups(all_tables):
    """주주별 「상장 후 유통제한 및 유통가능주식수 현황」에서 매각제한기간별 물량을 뽑는다.

    표마다 '매각제한물량'과 '유통가능물량' 열 순서가 달라서, 머리글에서 어느 쪽이
    기간 칸에 가까운지 보고 고른다.
    """
    best = None
    for rows in all_tables:
        flat = " ".join(" ".join(r) for r in rows)
        if "매각제한" not in flat or "유통가능" not in flat:
            continue
        if len(rows) < 3:
            continue
        head = " ".join(" ".join(r) for r in rows[:4]).replace(" ", "")
        restricted_first = head.find("매각제한") <= head.find("유통가능")
        items = []
        for row in rows:
            if len(row) < 3:
                continue
            period_idx = None
            for idx, cell in enumerate(row):
                if _PERIOD_RE.search(cell) and ("상장" in cell or "기준" in cell or idx <= 2):
                    if any(ch in cell for ch in ("일", "개월", "년")):
                        period_idx = idx
                        break
            if period_idx is None:
                continue
            period = parse_period(row[period_idx])
            if not period:
                continue
            shares = None
            offset = 4 if restricted_first else 2
            if period_idx >= offset:
                cand = _nums(row[period_idx - offset])
                if cand:
                    shares = int(cand[0])
            if shares is None:
                prefix = [c for c in row[:period_idx] if _nums(c)]
                if prefix:
                    shares = int(_nums(prefix[0])[0])
            if shares is None:
                continue
            # 주주명: 숫자가 아닌 앞쪽 셀 중 가장 긴 것
            names = [
                c
                for c in row[: max(0, period_idx - 4)]
                if c and not _NUM_RE.fullmatch(c.replace("%", "").strip())
            ]
            holder = names[-1] if names else ""
            if holder and (_NUM_RE.fullmatch(holder) or holder in HEADER_WORDS):
                holder = ""
            items.append(
                {
                    "holder": holder,
                    "period": period["label"],
                    "months": period["months"],
                    "days": period["days"],
                    "shares": shares,
                }
            )
        if not items:
            continue
        if best is None or len(items) > len(best):
            best = items
    return best


def parse_inst_commitments(all_tables):
    """증권발행실적보고서 「기관투자자 의무보유확약기간별 배정현황」."""
    for rows in all_tables:
        flat = " ".join(" ".join(r) for r in rows)
        if "확약" not in flat or "배정" not in flat and "비중" not in flat:
            continue
        found = {}
        for row in rows:
            if not row:
                continue
            head = row[0]
            m = re.match(r"^\s*(\d+)\s*(일|개월|년)\s*(?:이상)?\s*(?:확약)?\s*$", head)
            if not m:
                continue
            n, unit = int(m.group(1)), m.group(2)
            label = "%d%s" % (n, unit)
            # 맨 끝 두 칸은 (합계 수량, 합계 비중)이다. 비중이 아닌 수량을 고른다.
            nums = _nums(row[-1]) if row[-1] else []
            if len(nums) >= 2:
                found[label] = int(nums[-2])
                continue
            tail = [c for c in row[1:] if _nums(c)]
            if len(tail) >= 2:
                found[label] = int(_nums(tail[-2])[0])
            elif tail:
                found[label] = int(_nums(tail[-1])[0])
        if found:
            return found
    return {}


def parse_total_shares(xml, all_tables):
    """공모 후 상장예정주식수(총주식수) 후보.

    본문 문장('상장예정주식수 10,260,882주')에서 먼저 찾고, 이어서 주주별 표의
    합계 행(공모 후 보유주식)을 모은다. 실제 선택은 build_entry에서 한다.
    """
    plain = re.sub(r"<[^>]+>", " ", xml or "")
    plain = _html.unescape(plain)
    text_vals = [
        int(m.group(1).replace(",", ""))
        for m in _TOTAL_TEXT_RE.finditer(plain)
        if m.group(1)
    ]
    cands = []
    if text_vals:
        cands.append(text_vals[-1])  # 문서 뒤쪽(최종 정정) 값
        cands.extend(text_vals)
    for rows in all_tables:
        flat = " ".join(" ".join(r) for r in rows)
        if "매각제한" not in flat and "유통가능" not in flat:
            continue
        for row in rows:
            if not row:
                continue
            label = row[0].replace(" ", "")
            if not (label.startswith("합계") or label.startswith("합계")):
                continue
            nums = _nums(" ".join(row[1:]))
            if len(nums) >= 8:
                cands.append(int(nums[2]))  # (공모전, 공모후, 제한/유통, 유통/제한)
            elif len(nums) >= 4:
                cands.append(int(nums[0]))
    return cands


# ------------------------------------------------------------------ 조회 도우미
def _clean(text):
    key = os.environ.get("OPENDART_API_KEY") or ""
    msg = str(text or "")
    if key:
        msg = msg.replace(key, "[secret]").replace(urllib.parse.quote(key), "[secret]")
    return msg


def _filings(corp_code, listed_at, log=print):
    end = datetime.now(engine.KST).date()
    try:
        start = datetime.strptime(listed_at, "%Y-%m-%d").date() - timedelta(days=PERF_LOOKBACK_DAYS)
    except (TypeError, ValueError):
        start = end - timedelta(days=PERF_LOOKBACK_DAYS)
    return engine._dart_list_filings(
        corp_code, start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    )


def _pick_declarations(filings, primary=None):
    """증권신고서 후보: 발행조건확정 → 최신 증권신고서(지분증권) 순."""
    fixed, plain = [], []
    for f in filings:
        rcp = str(f.get("rcept_no") or "")
        nm = str(f.get("report_nm") or "")
        if not rcp:
            continue
        if nm.startswith("[발행조건확정]증권신고서"):
            fixed.append(rcp)
        elif nm.endswith("증권신고서(지분증권)") or nm.endswith("증권신고서(증권예탁증권)"):
            plain.append(rcp)
    fixed.sort(reverse=True)
    plain.sort(reverse=True)
    order = []
    if primary:
        order.append(primary)
    for rcp in fixed + plain:
        if rcp not in order:
            order.append(rcp)
    return order[:6]


def _pick_perf(filings):
    perfs = []
    for f in filings:
        rcp = str(f.get("rcept_no") or "")
        if rcp and "증권발행실적보고서" in str(f.get("report_nm") or ""):
            perfs.append(rcp)
    perfs.sort(reverse=True)
    return perfs[0] if perfs else None


def _parse_document(xml):
    ts = tables(xml)
    parsed = {
        "schedule": parse_float_schedule(ts),
        "holders": parse_holder_lockups(ts),
        "total_cands": parse_total_shares(xml, ts),
    }
    plain = re.sub(r"<[^>]+>", " ", xml or "")
    plain = _html.unescape(plain)
    parsed["initial_text"] = [
        int(m.group(1).replace(",", "")) for m in _INITIAL_TEXT_RE.finditer(plain)
    ]
    return parsed


# ------------------------------------------------------------------ 종목 하나
def build_entry(row, corp_code, log=print):
    """종목 하나의 유통물량 항목을 만든다(네트워크 실패 시 None)."""
    code = str(row.get("code") or "")
    name = row.get("name") or code
    listed_at = str(row.get("listed_at") or "")
    if not corp_code:
        return None
    try:
        filings = _filings(corp_code, listed_at, log=log)
    except Exception as exc:  # noqa: BLE001
        log("유통물량: %s(%s) 공시목록 실패 %s" % (name, code, _clean(exc)))
        return None

    decl_cands = _pick_declarations(filings, primary=row.get("rcept_no"))
    perf_rcp = _pick_perf(filings)

    schedule = holders = None
    decl_used = None
    total_cands = []
    initial_text = []
    for rcp in decl_cands:
        xml = None
        for attempt in range(2):
            try:
                xml = engine._dart_document_xml(rcp)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    time.sleep(1.2)
                    continue
                log("유통물량: %s(%s) 신고서 원문 실패 %s %s" % (name, code, rcp, _clean(exc)))
        if not xml:
            continue
        parsed = _parse_document(xml)
        if parsed["schedule"] or parsed["holders"]:
            schedule, holders = parsed["schedule"], parsed["holders"]
            total_cands = parsed["total_cands"]
            initial_text = parsed["initial_text"]
            decl_used = rcp
            break
        time.sleep(0.1)

    inst = {}
    perf_used = None
    if perf_rcp:
        try:
            xml = engine._dart_document_xml(perf_rcp)
            inst = parse_inst_commitments(tables(xml)) or {}
            perf_used = perf_rcp
        except Exception as exc:  # noqa: BLE001
            log("유통물량: %s(%s) 실적보고서 원문 실패 %s" % (name, code, _clean(exc)))

    if not schedule and not holders:
        return {
            "name": name,
            "listed_at": listed_at,
            "total_shares": None,
            "initial_float_shares": None,
            "lockup_events": [],
            "note": "증권신고서에서 유통물량 표를 찾지 못했습니다(공모 없는 재상장·이전상장 등).",
            "decl_rcept_no": decl_used,
            "perf_rcept_no": perf_used,
            "checked_at": datetime.now(engine.KST).isoformat(timespec="seconds"),
        }

    # ---- 총주식수
    total = None
    total_source = ""
    if schedule:
        last = schedule[-1]
        if last.get("pct") is not None and last["pct"] >= 99.5:
            total = last["shares"]
            total_source = "신고서 시점별 유통가능표 마지막 행"
    if total is None and total_cands:
        ref = max([s["shares"] for s in (schedule or [])] or [0])
        good = [c for c in total_cands if not ref or c >= ref * 0.98]
        total = good[0] if good else total_cands[0]
        total_source = "신고서 본문·합계 행 총주식수"
    if total is None:
        known = [s["shares"] for s in (schedule or [])]
        if holders:
            known.append(sum(h["shares"] for h in holders))
        total = max(known) if known else None
        total_source = "유통가능표 최대값"

    # ---- 상장일 유통가능물량
    initial = None
    initial_pct = None
    if schedule and re.match(r"^상장\s*(?:일|당일)", schedule[0]["label"]):
        initial, initial_pct = schedule[0]["shares"], schedule[0]["pct"]
    if initial is None and initial_text:
        initial = initial_text[-1]
    if initial is None and holders and total:
        initial = total - sum(h["shares"] for h in holders)
    if initial_pct is None and total and initial is not None:
        initial_pct = round(initial / total * 100, 2)

    # ---- 보호예수 해제 일정(신고서 누적표의 증가분)
    events = []
    if schedule:
        prev = None
        for s in schedule:
            if prev is None:
                prev = s
                continue
            delta = s["shares"] - prev["shares"]
            if delta > 0:
                per = s.get("period") or {}
                when = add_period(listed_at, per.get("months", 0), per.get("days", 0))
                events.append(
                    {
                        "date": when,
                        "label": per.get("label") or s["label"],
                        "months": per.get("months", 0),
                        "days": per.get("days", 0),
                        "shares": int(delta),
                        "source": "보호예수",
                    }
                )
            prev = s
    elif holders:
        grouped = {}
        for h in holders:
            key = (h["months"], h["days"], h["period"])
            grouped[key] = grouped.get(key, 0) + h["shares"]
        for (months, days, label), shares in grouped.items():
            events.append(
                {
                    "date": add_period(listed_at, months, days),
                    "label": label,
                    "months": months,
                    "days": days,
                    "shares": int(shares),
                    "source": "보호예수",
                }
            )

    # 주주 이름 붙이기(같은 기간 합계가 표 증가분과 같을 때만)
    if holders and events:
        by_period = {}
        for h in holders:
            by_period.setdefault((h["months"], h["days"]), []).append(h)
        for ev in events:
            group = by_period.get((ev["months"], ev["days"])) or []
            ssum = sum(g["shares"] for g in group)
            if group and ssum == ev["shares"]:
                seen, names = set(), []
                for g in group:
                    if g["holder"] and g["holder"] not in seen:
                        seen.add(g["holder"])
                        names.append(g["holder"])
                if names:
                    ev["holders"] = names[:6]

    # ---- 기관 의무보유확약(실적보고서)
    inst_total = 0
    listed_periods = {"15일": (0, 15), "1개월": (1, 0), "3개월": (3, 0), "6개월": (6, 0)}
    inst_events = []
    for label, shares in (inst or {}).items():
        if label not in listed_periods or not shares:
            continue
        months, days = listed_periods[label]
        inst_total += int(shares)
        inst_events.append(
            {
                "date": add_period(listed_at, months, days),
                "label": label,
                "months": months,
                "days": days,
                "shares": int(shares),
                "source": "기관확약",
            }
        )

    events.extend(inst_events)
    events.sort(key=lambda e: (e.get("date") or "9999", e["source"]))

    # 같은 날짜 이벤트는 하나로 묶어 표시용 라벨을 만든다(원자료는 그대로 남긴다).
    initial_free = initial - inst_total if initial is not None else None
    if initial_free is not None and initial_free < 0:
        initial_free = initial
        inst_total = 0
        events = [e for e in events if e["source"] != "기관확약"]

    gap = None
    if total and initial_free is not None:
        gap = total - (initial_free + sum(e["shares"] for e in events))
    quality = "ok"
    if not perf_used:
        quality = "실적보고서 없음"
    if gap is not None and total and abs(gap) > total * 0.02:
        quality = "정합성 차이 %s주" % format(gap, ",")

    return {
        "name": name,
        "listed_at": listed_at,
        "total_shares": total,
        "total_shares_source": total_source,
        "initial_float_shares": initial,
        "initial_float_pct": initial_pct,
        "inst_lockup_shares": inst_total,
        "initial_float_free_shares": initial_free,
        "lockup_events": events,
        "float_schedule": [
            {
                "label": s["label"],
                "date": (
                    add_period(
                        listed_at,
                        (s.get("period") or {}).get("months", 0),
                        (s.get("period") or {}).get("days", 0),
                    )
                    if s.get("period")
                    else listed_at
                ),
                "float_shares": s["shares"],
                "float_pct": s["pct"],
            }
            for s in (schedule or [])
        ],
        "reconcile_gap": gap,
        "quality": quality,        "unit": "DR" if (schedule and any(s.get("unit_dr") for s in schedule)) else "주",
        "decl_rcept_no": decl_used,
        "perf_rcept_no": perf_used,
        "checked_at": datetime.now(engine.KST).isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ 캐시 갱신
def _cache_counts(items):
    ok = len([v for v in items.values() if v.get("total_shares") and v.get("initial_float_shares")])
    return {
        "total": len(items),
        "float": ok,
        "missing": len([v for v in items.values() if not v.get("total_shares")]),
        "with_inst": len([v for v in items.values() if v.get("inst_lockup_shares")]),
    }


def update_float_cache(rows, cache_dir, log=print, force=False):
    """캐시에 없는 종목만 OpenDART에서 유통물량을 받아 추가한다.

    OPENDART_API_KEY 가 없으면 조회하지 않고 캐시만 돌려준다.
    반환: (캐시 데이터, 새로 추가한 종목 수)
    """
    path = os.path.join(cache_dir, CACHE_NAME)
    data = engine.read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        data = {
            "updated_at": "",
            "source": "OpenDART [발행조건확정]증권신고서(지분증권·증권예탁증권) 유통물량 표 + 증권발행실적보고서 기관 의무보유확약 배정현황",
            "description": "종목별 상장 당시 유통가능물량·주주별 매각제한(보호예수)·기관 의무보유확약 해제 일정 캐시. 현재 유통물량·유통금액·다음 해제일은 engine.py가 날짜 기준으로 계산한다.",
            "items": {},
        }
    items = data["items"]
    added = 0
    if not os.environ.get("OPENDART_API_KEY"):
        log("OPENDART_API_KEY 환경변수가 없어 유통물량 재조회 없이 캐시만 사용합니다")
        return data, 0

    valuations = engine.read_json(os.path.join(cache_dir, "dart_valuations.json"), {}) or {}
    val_items = valuations.get("items") if isinstance(valuations.get("items"), dict) else {}
    targets = [
        r
        for r in rows or []
        if isinstance(r, dict) and r.get("code") and not r.get("manual")
        and (force or r["code"] not in items)
    ]
    if not targets:
        return data, 0

    corp_map = None
    for row in targets:
        code = row["code"]
        try:
            if corp_map is None:
                corp_map = engine.load_dart_corp_map(cache_dir, log=log)
            if code not in corp_map:
                corp_map = engine.load_dart_corp_map(cache_dir, force=True, log=log)
            meta = dict(row)
            meta["rcept_no"] = (val_items.get(code) or {}).get("rcept_no")
            if not meta.get("listed_at"):
                meta["listed_at"] = (val_items.get(code) or {}).get("listed_at") or row.get("listed_at") or ""
            entry = build_entry(meta, corp_map.get(code), log=log)
        except Exception as exc:  # noqa: BLE001 - 한 종목 실패가 전체를 막지 않게
            log("유통물량 조회 실패 %s(%s): %s" % (row.get("name"), code, _clean(exc)))
            continue
        if entry is None:
            continue
        items[code] = entry
        added += 1
        if entry.get("total_shares") and entry.get("initial_float_shares"):
            log(
                "유통물량 추가: %s(%s) 총 %s주 · 상장일 유통 %s주 · 해제일정 %d건"
                % (
                    row.get("name"),
                    code,
                    format(int(entry["total_shares"]), ","),
                    format(int(entry["initial_float_shares"]), ","),
                    len(entry.get("lockup_events") or []),
                )
            )
        else:
            log("유통물량 없음: %s(%s) — %s" % (row.get("name"), code, entry.get("note") or ""))
        time.sleep(0.2)

    if added:
        data["items"] = items
        data["updated_at"] = datetime.now(engine.KST).isoformat(timespec="seconds")
        data["counts"] = _cache_counts(items)
        try:
            engine.write_json(path, data)
        except OSError as exc:
            log("dart_float.json 저장 실패: %s" % exc)
    return data, added


def _month_later(iso, months):
    return add_period(iso, months, 0)


def float_view(item, price, as_of, lean=False):
    """캐시 항목 + 현재가 → 종목 행에 붙일 현재 유통물량·유통금액·다음 해제일 필드.

    필드 이름은 대시보드·미니앱이 그대로 쓰는 계약이다.
      total_shares            총 상장주식수
      current_float_shares    현재 유통물량(주) — 상장일 유통가능물량에서 기관 확약분을 빼고,
                              해제일이 지난 물량을 더한 값
      current_float_pct       총주식수 대비 %
      current_float_amount    현재 유통금액(원) = 현재가 × 현재 유통물량
      current_float_amount_100mn  같은 값(억원)
      next_lockup_date/label/shares/pct/dday  다음 의무보유 해제일과 그 물량·비율
      lockup_events           전체 해제 일정(날짜·라벨·물량·비율·종류·해제 여부)
    """
    empty = {
        "total_shares": None,
        "initial_float_shares": None,
        "initial_float_pct": None,
        "inst_lockup_shares": None,
        "current_float_shares": None,
        "current_float_pct": None,
        "current_float_amount": None,
        "current_float_amount_100mn": None,
        "next_lockup_date": None,
        "next_lockup_label": None,
        "next_lockup_shares": None,
        "next_lockup_pct": None,
        "next_lockup_dday": None,
        "next_lockup_sources": [],
        "lockup_events": [],
        "float_quality": "",
        "float_note": "",
        "float_unit": "주",
        "float_residual_shares": None,
    }
    if not isinstance(item, dict):
        return {"float_note": "증권신고서 유통물량 정보 없음"} if lean else empty
    total = item.get("total_shares")
    base = item.get("initial_float_free_shares")
    if base is None:
        base = item.get("initial_float_shares")
    today = as_of
    released = 0
    upcoming = []
    events = []
    for ev in item.get("lockup_events") or []:
        d = ev.get("date")
        shares = int(ev.get("shares") or 0)
        pct = round(shares / total * 100, 2) if total else None
        # 해제일 당일은 아직 '미해제'로 둔다(D-day 강조 유지). 다음 날부터 해제 완료.
        done = bool(d and d < today)
        if done:
            released += shares
        else:
            upcoming.append((d or "9999", ev))
        events.append(
            {
                "date": d,
                "label": ev.get("label"),
                "shares": shares,
                "pct": pct,
                "source": ev.get("source"),
                "released": done,
                "holders": ev.get("holders") or [],
            }
        )
    current = (base + released) if base is not None else None
    if lean:
        # 대시보드 payload 는 작게 유지한다. 해제 일정은 dart_float.json 을 따로 읽어 쓴다.
        lean_out = {
            "total_shares": total,
            "initial_float_pct": item.get("initial_float_pct"),
            "current_float_shares": current,
            "current_float_pct": (
                round(current / total * 100, 2) if (total and current is not None) else None
            ),
        }
        if current and price:
            lean_out["current_float_amount"] = int(current * price)
            lean_out["current_float_amount_100mn"] = round(current * price / 1e8, 1)
        for key in list(lean_out):
            if lean_out.get(key) is None:
                lean_out.pop(key, None)
        if upcoming:
            upcoming.sort(key=lambda x: (x[0], x[1].get("source") or ""))
            nd = upcoming[0][0]
            same = [ev for d, ev in upcoming if d == nd]
            shares = sum(int(ev.get("shares") or 0) for ev in same)
            labels = []
            for ev in same:
                if ev.get("label") not in labels:
                    labels.append(ev.get("label"))
            try:
                dday = (
                    datetime.strptime(nd, "%Y-%m-%d").date()
                    - datetime.strptime(today, "%Y-%m-%d").date()
                ).days
            except (TypeError, ValueError):
                dday = None
            lean_out.update(
                {
                    "next_lockup_date": nd,
                    "next_lockup_label": " · ".join(labels),
                    "next_lockup_shares": shares,
                    "next_lockup_pct": round(shares / total * 100, 2) if total else None,
                    "next_lockup_dday": dday,
                }
            )
        return lean_out

    out = dict(empty)
    out.update(
        {
            "total_shares": total,
            "initial_float_shares": item.get("initial_float_shares"),
            "initial_float_pct": item.get("initial_float_pct"),
            "inst_lockup_shares": item.get("inst_lockup_shares"),
            "current_float_shares": current,
            "current_float_pct": (
                round(current / total * 100, 2) if (total and current is not None) else None
            ),
            "lockup_events": sorted(events, key=lambda e: (e["date"] or "9999", e["source"] or "")),
            "float_quality": item.get("quality") or "",
            "float_note": item.get("note") or "",
            "float_unit": item.get("unit") or "주",
            "float_residual_shares": item.get("reconcile_gap"),
        }
    )
    amount = current * price if (current and price) else None
    out["current_float_amount"] = int(amount) if amount else None
    out["current_float_amount_100mn"] = round(amount / 1e8, 1) if amount else None

    if upcoming:
        upcoming.sort(key=lambda x: (x[0], x[1].get("source") or ""))
        nd = upcoming[0][0]
        same = [ev for d, ev in upcoming if d == nd]
        shares = sum(int(ev.get("shares") or 0) for ev in same)
        labels = []
        for ev in same:
            if ev.get("label") not in labels:
                labels.append(ev.get("label"))
        sources = []
        for ev in same:
            if ev.get("source") not in sources:
                sources.append(ev.get("source"))
        try:
            dday = (
                datetime.strptime(nd, "%Y-%m-%d").date()
                - datetime.strptime(today, "%Y-%m-%d").date()
            ).days
        except (TypeError, ValueError):
            dday = None
        out.update(
            {
                "next_lockup_date": nd,
                "next_lockup_label": " · ".join(labels),
                "next_lockup_shares": shares,
                "next_lockup_pct": round(shares / total * 100, 2) if total else None,
                "next_lockup_sources": sources,
                "next_lockup_dday": dday,
            }
        )
    return out


def apply_float(rows, cache, as_of=None, lean=True):
    """행마다 유통물량 필드를 붙인다. 캐시가 없으면 빈 필드."""
    items = cache.get("items", cache) if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        items = {}
    today = as_of or datetime.now(engine.KST).date().isoformat()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = items.get(row.get("code")) or {}
        if not item and row.get("current_float_shares") is not None:
            continue  # 이미 계산된 값이 있으면 빈 캐시로 덮어쓰지 않는다
        view = float_view(item, row.get("price"), today, lean=lean)
        if lean and item and not item.get("total_shares"):
            view.setdefault("float_note", item.get("note") or "유통물량 정보 없음")
        row.update(view)
    return rows


def events_view(cache, as_of=None):
    """해제 일정만 따로: {코드: [{date,label,shares,pct,source,released,holders}]}."""
    items = cache.get("items", cache) if isinstance(cache, dict) else {}
    if not isinstance(items, dict):
        return {}
    today = as_of or datetime.now(engine.KST).date().isoformat()
    out = {}
    for code, item in items.items():
        if not isinstance(item, dict) or not item.get("lockup_events"):
            continue
        view = float_view(item, None, today)
        out[code] = view.get("lockup_events") or []
    return out


if __name__ == "__main__":
    import sys

    state = sys.argv[1] if len(sys.argv) > 1 else "."
    latest = engine.read_json(os.path.join(state, "latest.json"), {}) or {}
    rows = latest.get("stocks") or []
    if not rows:
        # latest.json 이 없으면 valuations 항목으로 행을 만든다.
        val = engine.read_json(os.path.join(state, "dart_valuations.json"), {}) or {}
        rows = [
            {"code": c, "name": v.get("name"), "listed_at": v.get("listed_at")}
            for c, v in (val.get("items") or {}).items()
        ]
    data, added = update_float_cache(rows, state, log=print, force="--force" in sys.argv)
    print("추가 %d종목 · 캐시 %s" % (added, json.dumps(data.get("counts") or {}, ensure_ascii=False)))
