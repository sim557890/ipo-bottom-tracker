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
    )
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
        "완료: %s · 감시 %d종목 · 반등초입 %d / 바닥다지기 %d / 하락중 %d / 상승·기타 %d · 누락 %d"
        % (
            payload["generated_at"],
            payload["total"],
            counts.get(engine.STATUS_REBOUND, 0),
            counts.get(engine.STATUS_BASING, 0),
            counts.get(engine.STATUS_FALLING, 0),
            counts.get(engine.STATUS_OTHER, 0),
            len(payload.get("failures", [])),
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
