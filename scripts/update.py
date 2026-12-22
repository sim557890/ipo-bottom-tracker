#!/usr/bin/env python3
"""data/latest.json 자동 갱신 (GitHub Actions).

네이버 금융에서 최근 6개월 신규상장주 일봉을 받아 지표·상태를 계산하고
data/latest.json 에 저장한다. 웹 페이지는 이 파일 하나만 읽는다.

실행: python scripts/update.py
종료 코드: 0 = 정상, 1 = 관측 실패(다음 실행에서 다시 시도)
"""
from __future__ import annotations

import os
import json
import sys
import time
import traceback
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
sys.path.insert(0, ROOT)

import engine  # noqa: E402  (레포 루트의 엔진)

LATEST = os.path.join(DATA, "latest.json")
OVERRIDES = os.path.join(DATA, "overrides.json")
NAMES = os.path.join(DATA, "names.json")
NAMES_MAX_AGE_DAYS = 7


def log(message):
    print(message, flush=True)


def build_names(payload):
    """종목코드 → 이름 색인. 일주일에 한 번만 새로 받는다."""
    cached = engine.read_json(NAMES, None)
    if isinstance(cached, dict) and isinstance(cached.get("items"), list) and cached["items"]:
        built_at = str(cached.get("built_at") or "")
        try:
            age = (datetime.now(engine.KST) - datetime.fromisoformat(built_at)).total_seconds()
        except (TypeError, ValueError):
            age = None
        if age is not None and age < NAMES_MAX_AGE_DAYS * 86400:
            return cached, False

    items = engine.fetch_all_listed()
    if not items and isinstance(cached, dict):
        return cached, False
    if not items:
        return None, False

    # 감시 중인 종목은 빠짐없이 넣는다(코드만 알던 직접 추가 종목 포함).
    by_code = {i["code"]: i for i in items}
    for row in payload.get("stocks", []):
        by_code.setdefault(
            row["code"],
            {
                "code": row["code"],
                "name": row.get("name") or row["code"],
                "market": row.get("market") or "",
                "listed_at": row.get("listed_at") or "",
            },
        )
    merged = sorted(by_code.values(), key=lambda i: i["code"])
    built = {
        "built_at": datetime.now(engine.KST).isoformat(timespec="seconds"),
        "items": merged,
    }
    engine.write_json(NAMES, built)
    return built, True


def main():
    started = time.time()
    os.makedirs(DATA, exist_ok=True)

    if os.path.isfile(OVERRIDES):
        try:
            with open(OVERRIDES, "r", encoding="utf-8") as handle:
                json.load(handle)
        except ValueError as exc:
            log("주의: data/overrides.json 형식이 올바르지 않아 이번에는 무시합니다 (%s)" % exc)

    overrides = engine.load_overrides([OVERRIDES])
    previous = engine.read_json(LATEST, None)
    log(
        "수동 목록: 추가 %d건 / 제외 %d건"
        % (len(overrides["added"]), len(overrides["excluded"]))
    )

    payload = engine.collect(
        engine.WINDOW_DAYS,
        workers=8,
        log=log,
        previous=previous,
        overrides=overrides,
        cache_dir=DATA,  # 섹터·공모가 캐시(data/sectors.json, data/ipo_meta.json)
    )

    # DART 목표밸류: data/dart_valuations.json에 없는 새 상장 종목만 OpenDART에서 추가 조회.
    # OPENDART_API_KEY 환경변수(로컬 또는 GitHub Actions Secret)가 있을 때만 조회하고,
    # 없으면 저장된 캐시를 그대로 써서 현재가 대비 업사이드만 새로 계산한다.
    try:
        dart_data, dart_added = engine.update_dart_valuations(payload["stocks"], DATA, log=log)
        payload["dart_count"] = len([r for r in payload["stocks"] if r.get("dart_eval_price")])
        payload["dart_tech_count"] = len([r for r in payload["stocks"] if r.get("dart_tech_special")])
        if dart_added:
            log("DART 목표밸류 캐시 갱신: +%d종목 (평가가액 %d · 기술특례 %d)" % (
                dart_added, payload["dart_count"], payload["dart_tech_count"]))
    except Exception as exc:  # noqa: BLE001 - DART 조회가 실패해도 시세 갱신은 계속한다
        log("DART 목표밸류 갱신을 건너뜁니다: %s" % exc)

    # 유통물량·유통금액·의무보유확약: data/dart_float.json에 없는 새 상장 종목만 조회한다.
    # OPENDART_API_KEY(로컬 또는 GitHub Actions Secret)가 있을 때만 네트워크를 쓰고,
    # 없으면 저장된 캐시로 현재 유통물량·다음 해제일만 다시 계산한다.
    try:
        _, float_added = engine.update_float(payload["stocks"], DATA, log=log)
        payload["float_count"] = len([r for r in payload["stocks"] if r.get("current_float_shares")])
        if float_added:
            log("유통물량 캐시 갱신: +%d종목 (유통물량 %d)" % (float_added, payload["float_count"]))
    except Exception as exc:  # noqa: BLE001 - 유통물량 조회가 실패해도 시세 갱신은 계속한다
        log("유통물량 갱신을 건너뜁니다: %s" % exc)

    # 재무점수(1~99): data/dart_finance.json 에 없는(또는 오래된) 종목만 OpenDART 재무제표를 받는다.
    # OPENDART_API_KEY(로컬 또는 GitHub Actions Secret)가 있을 때만 네트워크를 쓰고,
    # 없으면 저장된 캐시로 점수만 다시 붙인다.
    try:
        _, fin_added = engine.update_finance(payload["stocks"], DATA, log=log)
        payload["fin_count"] = len([r for r in payload["stocks"] if isinstance(r.get("fin_score"), int)])
        if fin_added:
            log("재무점수 캐시 갱신: %d종목 (점수 있음 %d)" % (fin_added, payload["fin_count"]))
    except Exception as exc:  # noqa: BLE001 - 재무점수 조회가 실패해도 시세 갱신은 계속한다
        log("재무점수 갱신을 건너뜁니다: %s" % exc)

    engine.write_json(LATEST, payload)

    try:
        names, rebuilt = build_names(payload)
        if rebuilt:
            log("종목 이름 색인 갱신: %d건" % len(names["items"]))
        elif names:
            log("종목 이름 색인 유지: %d건" % len(names["items"]))
    except engine.FetchError as exc:
        # 이름 색인은 없어도 대시보드는 돈다.
        log("종목 이름 색인은 건너뜀: %s" % exc)

    counts = payload.get("counts", {})
    log(
        "완료: %s · 감시 %d종목 · 반등초입 %d / 바닥다지기 %d / 하락중 %d / 상승·기타 %d · 누락 %d · 섹터 %d · 공모가 %d · 목표밸류 %d(기술특례 %d) · 유통물량 %d · 재무점수 %d · 수급 %d"
        % (
            payload["generated_at"],
            payload["total"],
            counts.get(engine.STATUS_REBOUND, 0),
            counts.get(engine.STATUS_BASING, 0),
            counts.get(engine.STATUS_FALLING, 0),
            counts.get(engine.STATUS_OTHER, 0),
            len(payload.get("failures", [])),
            payload.get("sector_count", 0),
            payload.get("ipo_count", 0),
            payload.get("dart_count", 0),
            payload.get("dart_tech_count", 0),
            payload.get("float_count", 0),
            payload.get("fin_count", 0),
            payload.get("trend_count", 0),
        )
    )
    for line in [engine.signal_line(r) for r in payload.get("stocks", []) if r.get("status") == engine.STATUS_REBOUND]:
        log("반등초입 · " + line)
    log("%.1f초" % (time.time() - started))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except engine.FetchError as exc:
        print("관측 실패: %s" % exc, file=sys.stderr, flush=True)
        sys.exit(1)
    except Exception:  # noqa: BLE001 - 예상 못 한 오류도 워크플로를 실패로 보이게 한다
        print("갱신 예외:\n%s" % traceback.format_exc(), file=sys.stderr, flush=True)
        sys.exit(1)
