#!/usr/bin/env python3
"""data/dart_finance.json 생성 — 전 종목 재무제표를 받아 재무점수(1~99)를 매긴다.

OpenDART 재무제표 API(fnlttSinglAcntAll)에서 종목마다 최신 보고서(분기·반기·사업)를
받아 매출액·영업이익·당기순이익·부채·자본·현금성자산을 뽑고, 수익성 50 /
안정성 30 / 성장성 20 으로 점수를 계산해 `data/dart_finance.json` 에 저장한다.

실행: OPENDART_API_KEY=... python3 scripts/build_finance.py [--force]
  --force : 캐시에 있어도 전 종목을 다시 조회한다.
종료 코드: 0 = 정상, 1 = 실패
"""
from __future__ import annotations

import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
sys.path.insert(0, ROOT)

import engine  # noqa: E402
import dart_finance  # noqa: E402

LATEST = os.path.join(DATA, "latest.json")


def log(message):
    print(message, flush=True)


def main():
    parser = argparse.ArgumentParser(description="OpenDART 재무점수 캐시 생성")
    parser.add_argument("--force", action="store_true", help="캐시가 있어도 전 종목 재조회")
    parser.add_argument("--latest", default=LATEST, help="대상 종목이 담긴 latest.json 경로")
    args = parser.parse_args()

    if not os.environ.get("OPENDART_API_KEY"):
        print("OPENDART_API_KEY 환경변수가 없습니다.", file=sys.stderr)
        return 1

    started = time.time()
    payload = engine.read_json(args.latest, None)
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list):
        print("latest.json 을 읽지 못했습니다(%s). 먼저 scripts/update.py 를 실행하세요." % args.latest,
              file=sys.stderr)
        return 1
    rows = payload["stocks"]
    log("대상 %d종목 · 기준 %s" % (len(rows), payload.get("generated_at") or "-"))

    try:
        data, added = dart_finance.update_finance_cache(rows, DATA, log=log, force=args.force)
    except Exception as exc:  # noqa: BLE001
        print("재무제표 수집 실패: %s" % dart_finance._clean(exc), file=sys.stderr)
        return 1

    items = (data or {}).get("items") or {}
    scored = sorted(
        [(v.get("score"), k, v) for k, v in items.items() if isinstance(v.get("score"), int)],
        key=lambda t: t[0],
    )
    counts = (data or {}).get("counts") or dart_finance._counts(items)
    log("저장: %s · 이번 조회 %d종목 · 점수 있음 %d / 전체 %d (70↑ %d · 40~69 %d · 40↓ %d)"
        % (os.path.join(DATA, dart_finance.CACHE_NAME), added, counts.get("scored", 0),
           counts.get("total", 0), counts.get("good", 0), counts.get("mid", 0), counts.get("weak", 0)))
    if scored:
        log("상위: " + ", ".join("%s %d점" % (v.get("period") and k or k, s) for s, k, v in scored[-3:][::-1]))
        log("하위: " + ", ".join("%s %d점" % (k, s) for s, k, v in scored[:3]))
    log("%.1f초" % (time.time() - started))
    return 0


if __name__ == "__main__":
    sys.exit(main())
