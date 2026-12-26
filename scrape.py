#!/usr/bin/env python3
"""무신사 스탠다드 남성 아울렛·특가 40%↑ PWA용 data.json 생성 스크립트.

동작
----
1. 무신사 스탠다드 브랜드 세일관(isSale) · 아울렛관(category=107)을 할인율순으로 끝까지 순회해
   상의·아우터·바지 중 할인율 40% 이상, 남성·공용(여성 제외) 후보를 모은다.
2. 후보 상품마다 옵션·재고 API로 타깃 사이즈 실재고를 확인한다.
   - 상의·아우터: L(100)
   - 바지: 32 (숫자 사이즈가 없는 S/M/L 체계 바지는 M·L)
3. 타깃 사이즈 재고가 있는 상품(색상)만 남겨 (모델명, 정가, 판매가) 기준으로 색상을 통합한
   카드(행)를 만들고, 전일 최종 스냅샷(prev_day_snapshot.json)과 비교해
   *특이사항(신규 40%↑ 진입 / 추가 가격 인하 / 품절·내려감)을 계산한다.
4. data.json 저장.
   - 11:10 KST 실행: data.json만 갱신 (prev_day_snapshot.json은 그대로 = 전일 최종)
   - 19:00 KST 최종 실행(--finalize-day): data.json 갱신 + prev_day_snapshot.json을
     이번 수집본(19:00)으로 갱신 (다음 날 비교 기준)

사용
----
    python3 scrape.py                # 11:10 KST 용 (비최종)
    python3 scrape.py --finalize-day # 19:00 KST 용 (전일 최종 스냅샷 갱신)
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from curl_cffi import requests as cr
from PIL import Image

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------
KST = ZoneInfo("Asia/Seoul")
SITE = "https://www.musinsa.com"
PRODUCT_URL = "https://www.musinsa.com/products/{gid}"

SALE_URL = (
    "https://api.musinsa.com/api2/dp/v2/plp/goods?brand=musinsastandard&isSale=true&gf=M"
    "&sortCode=DISCOUNT_RATE&size=60&page=1&caller=FLAGSHIP&countryCode=KR&localeCode=ko-KR"
)
OUTLET_URL = (
    "https://api.musinsa.com/api2/dp/v2/plp/goods?category=107&brand=musinsastandard&gf=A"
    "&sortCode=DISCOUNT_RATE&size=60&page=1&caller=CATEGORY&countryCode=KR&localeCode=ko-KR"
)
OPTIONS_URL = "https://goods-detail.musinsa.com/api2/goods/{gid}/options"
INVENTORY_URL = "https://goods-detail.musinsa.com/api2/goods/{gid}/options/v2/prioritized-inventories"
GONE_WORKERS = 3
API_HEADERS = {
    "Accept": "application/json",
    "Referer": SITE + "/",
    "Origin": SITE,
}

MAX_PAGES = 80
MIN_SALE_RATE = 40          # 수집·포함·구간 필터 기준(즉시할인율)
COUPON_GOODS_URL = (
    "https://api.musinsa.com/api2/coupon/plp/v1/goods"
    "?gf=A&sortCode=POPULAR&couponNo={coupon_no}&couponKind={coupon_kind}"
    "&size=200&caller=COUPON&page={page}"
)
COUPON_MAX_PAGES = 60
THUMB_SIZE = 160
THUMB_QUALITY = 76
STOCK_WORKERS = 3
THUMB_WORKERS = 4
WEEKDAY_KR = "월화수목금토일"
CATS = ["아우터", "니트", "상의", "하의"]

_l = threading.local()


def sess() -> cr.Session:
    s = getattr(_l, "s", None)
    if s is None:
        s = cr.Session(impersonate="chrome110")
        _l.s = s
    return s


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------
def clean(s: Any) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s)).strip()


def norm(s: Any) -> str:
    return re.sub(r"\s+", "", str(s)).upper()


def split_name(name: str) -> Tuple[str, Optional[str]]:
    """'오버사이즈 셔츠 [블랙]' → ('오버사이즈 셔츠', '블랙'). 앞쪽 [..] 태그는 이름의 일부로 남긴다."""
    name = clean(name)
    m = re.search(r"\s*\[([^\[\]]+)\]\s*$", name)
    if m:
        return name[: m.start()].strip(), m.group(1).strip()
    return name, None


def category_bucket(cat1: str, cat2: str) -> str:
    """화면 필터용 카테고리: 아우터 / 니트 / 상의 / 하의."""
    c2 = cat2 or ""
    if cat1 == "아우터":
        return "아우터"
    if cat1 == "상의":
        if any(k in c2 for k in ("니트", "스웨터", "카디건")):
            return "니트"
        return "상의"
    if cat1 == "바지":
        return "하의"
    return cat1 or "기타"


def to_int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# 쿠폰 규칙 (coupons.json — 공개 규칙만 두고 계정 정보는 넣지 않는다)
# ---------------------------------------------------------------------------
def load_coupon(out_dir: Path, now: datetime) -> Optional[Dict[str, Any]]:
    """coupons.json을 읽는다. expires(YYYY-MM-DD)가 오늘 KST 날짜보다 이전이면 active=False."""
    p = out_dir / "coupons.json"
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"coupons.json 읽기 실패: {e}", file=sys.stderr, flush=True)
        return None
    if not isinstance(raw, dict):
        return None
    c: Dict[str, Any] = dict(raw)
    c["rate"] = float(raw.get("rate") or 0)
    c["min_price"] = to_int(raw.get("min_price"))
    c["max_discount"] = to_int(raw.get("max_discount"))
    c["couponNo"] = to_int(raw.get("couponNo"))
    c["couponKind"] = clean(raw.get("couponKind") or "PRODUCT") or "PRODUCT"
    active = c["rate"] > 0
    exp_s = str(raw.get("expires") or "").strip()
    if exp_s:
        try:
            exp = datetime.strptime(exp_s[:10], "%Y-%m-%d").replace(tzinfo=KST)
            if now.astimezone(KST).date() > exp.date():
                active = False
        except ValueError:
            print(f"coupons.json expires 형식 오류: {exp_s}", file=sys.stderr, flush=True)
            active = False
    c["active"] = active
    return c


def fetch_eligible_goods(coupon: Optional[Dict[str, Any]]) -> Optional[set]:
    """coupon/390992 공식 '쿠폰 적용 상품' 목록을 비로그인 공개 API에서 페이지네이션으로 전부 수집.
    - GET https://api.musinsa.com/api2/coupon/plp/v1/goods?...&couponNo=390992&couponKind=PRODUCT&caller=COUPON
    - 로그인/쿠키 없이 동작한다. 실패하거나 받은 건수가 totalCount 대비 비정상이면 None을 돌려주고,
      호출부는 쿠폰 미적용(안전 폴백)으로 진행한다. "전체에 일괄 10%"는 절대 하지 않는다."""
    if not coupon:
        return None
    coupon_no = to_int(coupon.get("couponNo"))
    kind = clean(coupon.get("couponKind") or "PRODUCT") or "PRODUCT"
    if coupon_no <= 0:
        return None
    hdrs = dict(API_HEADERS)
    hdrs["Referer"] = f"{SITE}/coupon/{coupon_no}?couponKind={kind}&gf=A"
    eligible: set = set()
    total_count = 0
    page = 1
    try:
        while page <= COUPON_MAX_PAGES:
            url = COUPON_GOODS_URL.format(coupon_no=coupon_no, coupon_kind=kind, page=page)
            data: Optional[Dict[str, Any]] = None
            last = ""
            for attempt in range(4):
                try:
                    r = sess().get(url, headers=hdrs, timeout=25)
                    if r.status_code == 429:
                        last = "HTTP 429"
                        time.sleep(2.5 * (attempt + 1))
                        continue
                    if r.status_code != 200:
                        last = f"HTTP {r.status_code}"
                        time.sleep(1.0 + attempt)
                        continue
                    j = r.json()
                    if not isinstance(j, dict) or (j.get("meta") or {}).get("result") != "SUCCESS":
                        last = "unexpected response"
                        time.sleep(1.0 + attempt)
                        continue
                    data = j.get("data") or {}
                    break
                except Exception as e:  # noqa: BLE001
                    last = repr(e)[:140]
                    time.sleep(1.0 + attempt)
            if data is None:
                raise RuntimeError(f"coupon goods API 실패 (page {page}): {last}")
            lst = data.get("list") or []
            pag = data.get("pagination") or {}
            total_count = to_int(pag.get("totalCount")) or total_count
            for it in lst:
                try:
                    eligible.add(int(it.get("goodsNo")))
                except (TypeError, ValueError):
                    pass
            if not lst or not pag.get("hasNext"):
                break
            page += 1
    except Exception as e:  # noqa: BLE001
        print(f"쿠폰 적용 상품 목록 조회 실패: {e}", file=sys.stderr, flush=True)
        return None
    if not eligible:
        print("쿠폰 적용 상품 목록이 비어 있음 — 쿠폰 미적용으로 진행", file=sys.stderr, flush=True)
        return None
    if total_count and len(eligible) < total_count * 0.9:
        print(
            f"쿠폰 적용 상품 수가 부족함({len(eligible)}/{total_count}) — 쿠폰 미적용으로 진행",
            file=sys.stderr, flush=True,
        )
        return None
    print(
        f"쿠폰 적용 상품 목록 수집: couponNo={coupon_no} ({kind}) · {len(eligible)}개 "
        f"(totalCount {total_count} · {page}페이지 · 비로그인 공개 API)",
        flush=True,
    )
    return eligible


def coupon_fields(price: int, normal: int, sale_rate: int, coupon: Optional[Dict[str, Any]],
                  eligible: bool = False) -> Tuple[int, int, bool]:
    """(쿠폰가, 쿠폰 반영 할인율, 쿠폰 적용 여부).
    공식 쿠폰 적용 상품 목록(eligible)에 있고 coupon 이 유효하며 price >= min_price 인 상품에만 적용한다.
    적용: coupon_price = price - min(round(price*rate/100), max_discount), eff = 정가 대비 할인율.
    미적용: coupon_price = price, eff = saleRate (즉시할인율 그대로)."""
    price = int(price or 0)
    normal = int(normal or 0)
    sale_rate = int(sale_rate or 0)
    rate = float((coupon or {}).get("rate") or 0)
    min_price = int((coupon or {}).get("min_price") or 0)
    max_disc = int((coupon or {}).get("max_discount") or 0)
    applied = False
    if coupon and coupon.get("active") and eligible and rate > 0 and price >= min_price:
        disc = round(price * rate / 100)
        if max_disc > 0:
            disc = min(disc, max_disc)
        if disc > 0:
            applied = True
            coupon_price = price - disc
        else:
            coupon_price = price
    else:
        coupon_price = price
    if applied and normal > 0:
        eff = int(round((normal - coupon_price) / normal * 100))
    else:
        eff = sale_rate
    return coupon_price, eff, applied


def apply_coupon(it: Dict[str, Any], coupon: Optional[Dict[str, Any]],
                 eligible: Optional[set] = None) -> Dict[str, Any]:
    """상품(색상) dict에 쿠폰 보조 표기 필드를 채운다. eligible 목록에 없으면 즉시할인가 그대로."""
    price = to_int(it.get("price"))
    normal = to_int(it.get("normalPrice"))
    sale_rate = to_int(it.get("saleRate"))
    in_list = bool(eligible) and to_int(it.get("goodsNo")) in eligible
    cp, eff, applied = coupon_fields(price, normal, sale_rate, coupon, in_list)
    it["couponPrice"] = cp
    it["effectiveRate"] = eff
    it["couponApplied"] = applied
    return it


# ---------------------------------------------------------------------------
# 무신사 목록 수집
# ---------------------------------------------------------------------------
def fetch_json(url: str, retries: int = 4, timeout: int = 20) -> Dict[str, Any]:
    last = ""
    for attempt in range(retries):
        try:
            r = sess().get(url, headers=API_HEADERS, timeout=timeout)
            if r.status_code == 429:
                last = "HTTP 429"
                time.sleep(2.5 * (attempt + 1))
                continue
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                time.sleep(1.0 + attempt)
                continue
            data = r.json()
            if not isinstance(data, dict) or (data.get("meta") or {}).get("result") != "SUCCESS":
                last = "unexpected response"
                time.sleep(1.0 + attempt)
                continue
            return data.get("data") or {}
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:140]
            time.sleep(1.0 + attempt)
    raise RuntimeError(f"fetch failed: {url} ({last})")


def collect_candidates() -> Dict[str, Dict[str, Any]]:
    """세일관 + 아울렛관을 할인율순으로 순회해 40%↑ 남성·공용 상의/아우터/바지 후보를 모은다.
    (목록 포함·구간 필터·정렬 기준은 즉시할인율 saleRate. 쿠폰은 보조 표기일 뿐 포함 기준이 아니다.)"""
    items: Dict[str, Dict[str, Any]] = {}
    for kind, start_url in (("sale", SALE_URL), ("outlet", OUTLET_URL)):
        url = start_url
        for page in range(1, MAX_PAGES + 1):
            if not url:
                break
            data = fetch_json(url)
            lst = data.get("list") or []
            if not lst:
                break
            min_rate = 1000
            for it in lst:
                sr = it.get("saleRate")
                if isinstance(sr, (int, float)):
                    min_rate = min(min_rate, sr)
                else:
                    continue
                if sr < MIN_SALE_RATE or it.get("isSoldOut"):
                    continue
                cat1 = it.get("displayCategoryDepth1Name", "")
                if cat1 not in ("상의", "아우터", "바지"):
                    continue
                if it.get("displayGenderCode") == "F":
                    continue
                gno = str(it["goodsNo"])
                prev = items.get(gno)
                rec = {
                    "goodsNo": int(it["goodsNo"]),
                    "goodsName": clean(it.get("goodsName", "")),
                    "normalPrice": to_int(it.get("normalPrice")),
                    "price": to_int(it.get("price")),
                    "saleRate": int(round(sr)),
                    "cat1": cat1,
                    "cat2": clean(it.get("displayCategoryDepth2Name", "")),
                    "isOutlet": bool((prev or {}).get("isOutlet")) or (kind == "outlet"),
                    "thumbnail": it.get("thumbnail", "") or "",
                    "reviewCount": to_int(it.get("reviewCount")),
                    "reviewScore": to_int(it.get("reviewScore")),
                }
                if prev is None or rec["saleRate"] > prev["saleRate"] or rec["price"] < prev["price"]:
                    items[gno] = rec
                else:
                    prev["isOutlet"] = prev["isOutlet"] or (kind == "outlet")
            pag = data.get("pagination") or {}
            print(f"  [{kind}] page {page}: {len(lst)}개 ({MIN_SALE_RATE}%↑ 후보 누적 {len(items)})", flush=True)
            if min_rate < MIN_SALE_RATE or not pag.get("hasNext"):
                break
            url = pag.get("nextPageUrl")
    return items


# ---------------------------------------------------------------------------
# 사이즈 판정
# ---------------------------------------------------------------------------
NUM_TOPS = re.compile(r"(^|[^0-9])100([^0-9]|$)")
L_TOKENS = {"L", "L(100)", "100(L)", "라지"}


def is_target_top(name: Any) -> bool:
    n = norm(name)
    if n in L_TOKENS or n in ("L", "100"):
        return True
    if NUM_TOPS.search(n) and not re.search(r"XL|2XL|3XL|4XL", n):
        return True
    return False


def is_size_32(name: Any) -> bool:
    n = norm(name)
    return n == "32" or bool(re.match(r"^32[\(\-_/]", n))


# ---------------------------------------------------------------------------
# 옵션·재고 확인
# ---------------------------------------------------------------------------
def check_one(item: Dict[str, Any]) -> Dict[str, Any]:
    gid = item["goodsNo"]
    cat1 = item.get("cat1")
    res: Dict[str, Any] = {
        "goodsNo": gid, "cat": cat1, "held": [], "eligible": False,
        "allSizes": [], "soon": False,
    }
    s = sess()

    # 1) 옵션 (사이즈 값 목록)
    d: Optional[Dict[str, Any]] = None
    last = ""
    for attempt in range(3):
        try:
            r = s.get(OPTIONS_URL.format(gid=gid), headers=API_HEADERS, timeout=25)
            if r.status_code == 429:
                last = "options HTTP 429"
                time.sleep(2.5 * (attempt + 1))
                continue
            if r.status_code != 200:
                last = f"options HTTP {r.status_code}"
                time.sleep(1.0 + attempt)
                continue
            d = (r.json() or {}).get("data") or {}
            break
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:140]
            time.sleep(1.0 + attempt)
    if d is None:
        res["error"] = last or "options failed"
        return res

    basics = d.get("basic") or []
    option_items = d.get("optionItems") or []
    size_basic = None
    for b in basics:
        if any(k in str(b.get("name", "")) for k in ("사이즈", "길이", "기장", "타입", "핏")):
            size_basic = b
            break
    if size_basic is None and basics:
        size_basic = basics[0]
    size_vals = (size_basic or {}).get("optionValues") or []
    names = [v.get("name", "") for v in size_vals]
    res["allSizes"] = names

    targets: List[Tuple[str, Any]] = []  # (표시 라벨, optionValueNo)
    if cat1 == "바지":
        numeric = [n for n in names if re.match(r"^\d+", norm(n))]
        if numeric:
            for v in size_vals:
                if is_size_32(v.get("name", "")):
                    targets.append(("32", v.get("no")))
        else:
            for v in size_vals:
                nn = norm(v.get("name", ""))
                if nn in ("M", "L"):
                    targets.append((nn, v.get("no")))
    else:
        for v in size_vals:
            if is_target_top(v.get("name", "")):
                lab = "100" if "100" in norm(v.get("name", "")) else "L"
                targets.append((lab, v.get("no")))

    if not targets:
        return res

    # 2) 타깃 사이즈 옵션값들에 대한 재고만 조회
    inv_rows = None
    payload = {"optionValueNos": [no for _, no in targets]}
    hdrs = dict(API_HEADERS)
    hdrs["Referer"] = PRODUCT_URL.format(gid=gid)
    for attempt in range(3):
        try:
            r2 = s.post(INVENTORY_URL.format(gid=gid), json=payload, headers=hdrs, timeout=25)
            if r2.status_code == 429:
                last = "inventory HTTP 429"
                time.sleep(2.5 * (attempt + 1))
                continue
            if r2.status_code != 200:
                last = f"inventory HTTP {r2.status_code}"
                time.sleep(1.0 + attempt)
                continue
            inv_rows = ((r2.json() or {}).get("data")) or []
            break
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:140]
            time.sleep(1.0 + attempt)
    if inv_rows is None:
        res["error"] = last or "inventory failed"
        return res

    # 물류센터별 행을 variant 단위로 합친다(하나라도 재고 있으면 재고 있음).
    by_variant: Dict[Any, Dict[str, bool]] = {}
    for row in inv_rows:
        vid = row.get("productVariantId")
        if vid is None:
            continue
        cur = by_variant.setdefault(vid, {"in": False, "soon": False})
        if not row.get("outOfStock"):
            cur["in"] = True
            if row.get("isSoonOutOfStock"):
                cur["soon"] = True

    held: List[str] = []
    soon_labels: List[str] = []
    for label, vno in targets:
        vids = []
        for oi in option_items:
            if vno in (oi.get("optionValueNos") or []) or any(
                v.get("no") == vno for v in (oi.get("optionValues") or [])
            ):
                vids.append(oi.get("no"))
        states = [by_variant[v] for v in vids if by_variant.get(v)]
        if any(st["in"] for st in states):
            if label not in held:
                held.append(label)
            if any(st["soon"] for st in states if st["in"]):
                soon_labels.append(label)

    if cat1 == "바지" and all(t[0] in ("M", "L") for t in targets):
        held.sort(key=lambda x: {"M": 0, "L": 1}.get(x, 9))

    res["held"] = held
    res["eligible"] = bool(held)
    res["soon"] = bool(soon_labels)
    return res


# ---------------------------------------------------------------------------
# 내려간 상품 현재가·재고 확인
# ---------------------------------------------------------------------------
def fetch_gone_current(gid: int) -> Dict[str, Any]:
    """내려간 상품 PDP의 __NEXT_DATA__에서 현재 판매가·할인율·품절 여부를 읽는다."""
    url = PRODUCT_URL.format(gid=gid)
    hdrs = {"Accept": "text/html,application/xhtml+xml", "Referer": SITE + "/"}
    last = ""
    for attempt in range(3):
        try:
            r = sess().get(url, headers=hdrs, timeout=25)
            if r.status_code == 429:
                last = "HTTP 429"
                time.sleep(2.5 * (attempt + 1))
                continue
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                time.sleep(1.0 + attempt)
                continue
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
            if not m:
                last = "no __NEXT_DATA__"
                time.sleep(0.8 + attempt)
                continue
            pp = (json.loads(m.group(1)).get("props") or {}).get("pageProps") or {}
            qs = (pp.get("dehydratedState") or {}).get("queries") or []
            det: Optional[Dict[str, Any]] = None
            for q in qs:
                k = q.get("queryKey") or []
                if len(k) >= 2 and k[0] == "Detail" and str(k[1]) == str(gid):
                    det = ((q.get("state") or {}).get("data") or {}).get("data") or {}
                    break
            if not det:
                last = "no detail data"
                time.sleep(0.8 + attempt)
                continue
            gp = det.get("goodsPrice") or {}
            price = to_int(gp.get("salePrice")) or to_int(gp.get("finalPrice")) or to_int(gp.get("couponPrice"))
            normal = to_int(gp.get("normalPrice"))
            rate = gp.get("discountRate")
            if rate is None and normal > 0 and price > 0:
                rate = round((normal - price) / normal * 100)
            return {
                "ok": True,
                "current_price": price or None,
                "current_normal_price": normal or None,
                "current_sale_rate": to_int(rate),
                "out_of_stock": bool(det.get("isOutOfStock")),
                "on_sale": bool(gp.get("isSale")),
            }
        except Exception as e:  # noqa: BLE001
            last = repr(e)[:140]
            time.sleep(1.0 + attempt)
    return {"ok": False, "error": last or "page failed"}


def classify_gone_many(
    gone_rows: List[Dict[str, Any]],
    prev_goods: Dict[str, Dict[str, Any]],
    candidates: Dict[str, Dict[str, Any]],
    results: Dict[str, Dict[str, Any]],
    workers: int = GONE_WORKERS,
    delay: float = 0.0,
) -> None:
    """내려간 상품을 사유별로 나눈다 (기준: 즉시할인율 saleRate 40%).
    - sale_ended: 타깃 사이즈 재고는 있는데 가격이 올라 즉시할인율이 40% 미만이 된 경우
    - sold_out  : 타깃 사이즈 재고 없음 / 상품 품절·판매 종료
    - unknown   : 확인 실패 (지어내지 않고 이전 가격만 남긴다)
    """
    todo: List[Dict[str, Any]] = []
    for g in gone_rows:
        gid = str(g["goodsNo"])
        g["prev_price"] = int(g.get("price") or 0)
        g["current_price"] = None
        g["current_sale_rate"] = None
        g["current_normal_price"] = None
        g["in_stock"] = None
        if gid in candidates and gid in results and not results[gid].get("error") \
                and not (results[gid].get("held") or []):
            # 이번에도 40%↑ 세일관·아울렛관 후보였지만 타깃 사이즈 재고가 빠진 경우
            g["gone_reason"] = "sold_out"
            g["in_stock"] = False
            g["reason"] = "보유 사이즈 품절"
        else:
            g["gone_reason"] = "unknown"
            g["reason"] = "확인 불가"
            todo.append(g)

    if not todo:
        return

    def work(g: Dict[str, Any]) -> None:
        gid = int(g["goodsNo"])
        cur = fetch_gone_current(gid)
        if not cur.get("ok"):
            g["gone_reason"] = "unknown"
            g["reason"] = "확인 불가"
            return
        g["current_price"] = cur.get("current_price")
        g["current_normal_price"] = cur.get("current_normal_price")
        g["current_sale_rate"] = cur.get("current_sale_rate")
        rate = cur.get("current_sale_rate")
        if cur.get("out_of_stock") or rate is None or rate >= MIN_SALE_RATE:
            g["gone_reason"] = "sold_out"
            g["in_stock"] = False
            g["reason"] = "품절·세일 종료"
            return
        pg = prev_goods.get(str(gid)) or {}
        cat1 = pg.get("cat1") or ("바지" if g.get("cat") == "하의" else "상의")
        st = check_one({"goodsNo": gid, "cat1": cat1})
        if st.get("error"):
            g["gone_reason"] = "unknown"
            g["reason"] = "확인 불가"
            return
        held = st.get("held") or []
        g["in_stock"] = bool(held)
        if held:
            g["gone_reason"] = "sale_ended"
            g["reason"] = "할인 종료" if not rate else "40% 미만"
        else:
            g["gone_reason"] = "sold_out"
            g["reason"] = "보유 사이즈 품절"

    t0 = time.time()
    done = 0
    total = len(todo)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(work, g): g for g in todo}
        for fut in as_completed(futs):
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"  내려간 상품 확인 오류: {e!r}", file=sys.stderr, flush=True)
            done += 1
            if done % 20 == 0 or done == total:
                print(f"  내려간 상품 현재가·재고 확인 {done}/{total} · {time.time() - t0:.0f}s 경과", flush=True)
            if delay:
                time.sleep(delay)


def check_stock_many(
    candidates: Dict[str, Dict[str, Any]],
    workers: int = STOCK_WORKERS,
    delay: float = 0.0,
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    results: Dict[str, Dict[str, Any]] = {}
    todo = list(candidates.values())
    total = len(todo)
    done = 0
    errs = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(check_one, it): it for it in todo}
        for fut in as_completed(futs):
            it = futs[fut]
            gid = str(it["goodsNo"])
            try:
                rec = fut.result()
            except Exception as e:  # noqa: BLE001
                rec = {"goodsNo": it["goodsNo"], "error": repr(e)[:160], "held": [], "eligible": False}
            results[gid] = rec
            if rec.get("error"):
                errs += 1
            done += 1
            if done % 100 == 0 or done == total:
                el = time.time() - t0
                print(
                    f"  재고 {done}/{total} · 오류 {errs} · {el:.0f}s 경과",
                    flush=True,
                )
            if delay:
                time.sleep(delay)
    return results, [g for g, r in results.items() if r.get("error")]


# ---------------------------------------------------------------------------
# 썸네일
# ---------------------------------------------------------------------------
def make_thumb(raw: bytes) -> Optional[bytes]:
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        s = min(w, h)
        left = (w - s) // 2
        top = (h - s) // 2
        im = im.crop((left, top, left + s, top + s)).resize((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        print(f"  [thumb build fail] {e}", file=sys.stderr, flush=True)
        return None


def fetch_image(url: str, retries: int = 3, timeout: int = 25) -> Optional[bytes]:
    hdrs = {"Referer": SITE + "/", "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
    for attempt in range(retries):
        try:
            r = sess().get(url, headers=hdrs, timeout=timeout)
            if r.status_code == 200 and len(r.content) > 300:
                return r.content
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.8 + attempt)
    return None


def ensure_thumbs(
    entries: List[Tuple[int, str]], out_dir: Path, label: str = "썸네일"
) -> None:
    """entries: [(goodsNo, thumbnail_url)] → thumbs/{goodsNo}.jpg (160×160 JPEG)가 없는 것만 받는다."""
    thumb_dir = out_dir / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    need = []
    seen = set()
    for gid, url in entries:
        if not url or gid in seen:
            continue
        seen.add(gid)
        dst = thumb_dir / f"{gid}.jpg"
        if dst.exists() and dst.stat().st_size > 400:
            continue
        need.append((gid, url))
    if not need:
        print(f"  {label}: 새로 받을 것 없음", flush=True)
        return
    print(f"  {label}: {len(need)}개 내려받는 중…", flush=True)

    def work(entry: Tuple[int, str]) -> bool:
        gid, url = entry
        raw = fetch_image(url)
        if raw is None:
            return False
        th = make_thumb(raw)
        if th is None:
            return False
        try:
            (thumb_dir / f"{gid}.jpg").write_bytes(th)
            return True
        except OSError:
            return False

    ok = 0
    with ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        for fut in as_completed([ex.submit(work, e) for e in need]):
            try:
                ok += 1 if fut.result() else 0
            except Exception:  # noqa: BLE001
                pass
    print(f"  {label}: {ok}/{len(need)}개 저장", flush=True)


def prune_thumbs(out_dir: Path, keep_ids: set) -> None:
    thumb_dir = out_dir / "thumbs"
    if not thumb_dir.is_dir():
        return
    removed = 0
    for f in thumb_dir.iterdir():
        if f.suffix.lower() == ".jpg" and f.stem.isdigit() and f.stem not in keep_ids:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        print(f"  썸네일 정리: {removed}개 삭제", flush=True)


# ---------------------------------------------------------------------------
# data.json 페이로드
# ---------------------------------------------------------------------------
def prev_label_from_snapshot(snapshot: Optional[Dict[str, Any]]) -> str:
    if not snapshot:
        return "전일 최종(기준 없음)"
    s = str(snapshot.get("captured_at") or "")
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})", s)
    if not m:
        return "전일 최종"
    return f"전일 최종({m.group(2)}/{m.group(3)} {int(m.group(4)):02d}:{m.group(5)})"


def build_rows(eligible_goods: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """재고 있는 상품(색상) → (모델명, 정가, 판매가) 기준 색상 통합 카드(행) 목록."""
    groups: Dict[Tuple[str, int, int], List[Dict[str, Any]]] = defaultdict(list)
    for g in eligible_goods:
        base, _color = split_name(g["goodsName"])
        groups[(base, int(g["normalPrice"]), int(g["price"]))].append(g)

    rows: List[Dict[str, Any]] = []
    for (base, normal, price), gs in groups.items():
        gs.sort(key=lambda x: int(x["goodsNo"]))
        g0 = gs[0]
        colors = []
        for g in gs:
            _b, color = split_name(g["goodsName"])
            colors.append({
                "goodsNo": int(g["goodsNo"]),
                "color": color or "단일 색상",
                "held": list(g.get("held") or []),
                "soon": bool(g.get("soon")),
                "couponApplied": bool(g.get("couponApplied")),
                "url": PRODUCT_URL.format(gid=g["goodsNo"]),
                "thumbnail": g.get("thumbnail", ""),
            })
        rev = sum(int(g.get("reviewCount") or 0) for g in gs)
        if rev:
            num = sum(int(g.get("reviewCount") or 0) * int(g.get("reviewScore") or 0) for g in gs if int(g.get("reviewCount") or 0) > 0)
            den = sum(int(g.get("reviewCount") or 0) for g in gs if int(g.get("reviewCount") or 0) > 0)
            score = round(num / den / 20.0, 1) if den else 0.0
        else:
            score = 0.0
        outlets = [bool(g.get("isOutlet")) for g in gs]
        otype = "outlet" if all(outlets) else ("sale" if not any(outlets) else "mixed")
        # 카드(색상 통합) 단위 쿠폰 표시: 카드에 포함된 모든 색상이 공식 쿠폰 적용 대상일 때만 쿠폰가를 표기한다.
        # (일부 색상만 대상인 카드는 정확성을 위해 즉시할인가만 표기)
        all_coupon = bool(gs) and all(bool(g.get("couponApplied")) for g in gs)
        cp = price
        eff = int(g0.get("saleRate") or 0)
        if all_coupon:
            cp = int(g0.get("couponPrice") if g0.get("couponPrice") is not None else price)
            eff = int(g0.get("effectiveRate") if g0.get("effectiveRate") is not None else eff)
        rows.append({
            "id": f"{base}|{normal}|{price}",
            "base": base,
            "cat1": g0.get("cat1", ""),
            "cat2": g0.get("cat2", ""),
            "cat": category_bucket(g0.get("cat1", ""), g0.get("cat2", "")),
            "normalPrice": normal,
            "price": price,
            "saleRate": int(g0.get("saleRate") or 0),
            "couponPrice": cp,
            "couponApplied": all_coupon,
            "couponSave": max(0, price - cp),
            "effectiveRate": eff,
            "saving": normal - price,
            "otype": otype,
            "reviewCount": rev,
            "reviewScore": score,
            "rep": int(g0["goodsNo"]),
            "thumb": f"thumbs/{int(g0['goodsNo'])}.jpg",
            "ext": g0.get("thumbnail", ""),
            "colors": colors,
        })
    return rows


def apply_sale_tracking(rows: List[Dict[str, Any]], old_data: Optional[Dict[str, Any]], now: datetime) -> None:
    """상품별 최초 발견(first_seen)·최근 가격 인하(last_drop_at) 시각을 영구 보존한다.

    추적 키는 goodsNo(색상) — 같은 모델이라도 가격이 바뀌면 행 id가 달라지므로
    색상별로 보관해 재수집 때 이어 붙인다. 저장 형식: KST "YYYY-MM-DD HH:MM".
    """
    stamp = now.astimezone(KST).strftime("%Y-%m-%d %H:%M")
    old_goods: Dict[str, Dict[str, Any]] = {}
    for r in (old_data or {}).get("products") or []:
        if not isinstance(r, dict):
            continue
        for c in r.get("colors") or []:
            if not isinstance(c, dict) or c.get("goodsNo") is None:
                continue
            if c.get("first_seen") or c.get("last_drop_at") or c.get("last_price") is not None:
                old_goods[str(c.get("goodsNo"))] = c
    for r in rows:
        firsts: List[str] = []
        drops: List[str] = []
        for c in r.get("colors") or []:
            og = old_goods.get(str(c.get("goodsNo"))) or {}
            fs = str(og.get("first_seen") or stamp)
            ld = str(og.get("last_drop_at") or "")
            oldp = og.get("last_price")
            if oldp is None and og.get("price") is not None:
                oldp = og.get("price")
            try:
                oldp = int(oldp) if oldp is not None else None
            except (TypeError, ValueError):
                oldp = None
            # 같은 색상 가격이 직전 수집보다 내려갔으면 그때를 '최근 할인 들어간 시각'으로 갱신
            if oldp is not None and int(r.get("price") or 0) < oldp:
                ld = stamp
            c["first_seen"] = fs
            c["last_drop_at"] = ld
            c["last_price"] = int(r.get("price") or 0)
            firsts.append(fs)
            drops.append(ld)
        r["first_seen"] = min(firsts) if firsts else stamp
        r["last_drop_at"] = max(drops) if drops else ""
        r["sale_date"] = r["last_drop_at"] or r["first_seen"]


def order_rows_by_model(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """같은 모델의 행을 붙여서, 모델 최고 할인율 순으로 정렬(기본 정렬)."""
    models: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        models[r["base"]].append(r)
    ordered: List[Dict[str, Any]] = []
    model_meta = []
    for base, rl in models.items():
        rl.sort(key=lambda r: (-r["saleRate"], r["price"]))
        top_rate = max(r["saleRate"] for r in rl)
        top_rev = max(r["reviewCount"] for r in rl)
        for r in rl:
            r["modelMulti"] = len(rl) > 1
        model_meta.append((base, rl, top_rate, top_rev))
    model_meta.sort(key=lambda m: (-m[2], -m[3], m[0]))
    for _base, rl, _tr, _tv in model_meta:
        ordered.extend(rl)
    return ordered


def compute_specials(
    rows: List[Dict[str, Any]],
    prev_goods: Dict[str, Dict[str, Any]],
    candidates: Dict[str, Dict[str, Any]],
    error_ids: set,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """전일 최종 스냅샷과 비교해 신규 / 가격 인하 / 내려감을 계산한다."""
    new_rows: List[Dict[str, Any]] = []
    drop_rows: List[Dict[str, Any]] = []
    gone_rows: List[Dict[str, Any]] = []

    if not prev_goods:
        return new_rows, drop_rows, gone_rows

    prev_row_keys = set()
    for pg in prev_goods.values():
        prev_row_keys.add(f"{pg.get('base', '')}|{int(pg.get('normalPrice') or 0)}|{int(pg.get('price') or 0)}")

    cur_ids = set()
    for r in rows:
        gids = [str(c["goodsNo"]) for c in r["colors"]]
        cur_ids.update(gids)

        old_prices = []
        for c in r["colors"]:
            pg = prev_goods.get(str(c["goodsNo"]))
            if pg:
                oldp = int(pg.get("price") or 0)
                if oldp > r["price"]:
                    old_prices.append((oldp, int(pg.get("saleRate") or 0)))

        if old_prices:
            oldp, oldrate = max(old_prices, key=lambda x: x[0] - r["price"])
            r["drop"] = oldp - r["price"]
            r["oldPrice"] = oldp
            r["oldSaleRate"] = oldrate
            r["isNew"] = False
            drop_rows.append(r)
        elif r["id"] not in prev_row_keys:
            r["drop"] = 0
            r["isNew"] = True
            new_rows.append(r)
        else:
            r["drop"] = 0
            r["isNew"] = False

    for gid, pg in prev_goods.items():
        if gid in cur_ids or gid in error_ids:
            continue
        in_plp = gid in candidates
        reason = "보유 사이즈 품절" if in_plp else "품절·세일 종료"
        gone_rows.append({
            "goodsNo": int(pg.get("goodsNo") or gid),
            "base": pg.get("base", ""),
            "color": pg.get("color", ""),
            "cat": category_bucket(pg.get("cat1", ""), pg.get("cat2", "")),
            "normalPrice": int(pg.get("normalPrice") or 0),
            "price": int(pg.get("price") or 0),
            "saleRate": int(pg.get("saleRate") or 0),
            "thumb": "",
            "thumbnail": pg.get("thumbnail", ""),
            "reason": reason,
        })

    new_rows.sort(key=lambda r: (-int(r.get("saleRate") or 0), r["price"], r["base"]))
    drop_rows.sort(key=lambda r: (-r["drop"], -int(r.get("saleRate") or 0), r["price"], r["base"]))
    gone_rows.sort(key=lambda g: (-int(g.get("saleRate") or 0), g["price"], g["base"], g["color"]))
    return new_rows, drop_rows, gone_rows


def make_snapshot(rows: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    now = now.astimezone(KST)
    stamp = f"{now:%Y-%m-%d %H:%M}"
    goods: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        for c in r["colors"]:
            goods[str(c["goodsNo"])] = {
                "goodsNo": int(c["goodsNo"]),
                "base": r["base"],
                "color": c["color"],
                "cat1": r["cat1"],
                "cat2": r["cat2"],
                "normalPrice": r["normalPrice"],
                "price": r["price"],
                "saleRate": r["saleRate"],
                "couponPrice": int(r.get("couponPrice") if r.get("couponPrice") is not None else r["price"]),
                "effectiveRate": int(r.get("effectiveRate") if r.get("effectiveRate") is not None else r["saleRate"]),
                "couponApplied": bool(r.get("couponApplied")),
                "held": c["held"],
                "thumb": f"thumbs/{int(c['goodsNo'])}.jpg",
                "thumbnail": c.get("thumbnail", ""),
            }
    return {
        "captured_at": f"{stamp} (Asia/Seoul)",
        "confirmed_at": f"{stamp} 실행 시 최종 스냅샷으로 확정",
        "source": f"scrape.py 자동 수집 ({stamp}, 재고 보유 {len(goods)}개 색상)",
        "note": "다음 11:10·19:00 실행은 이 스냅샷을 전일 최종 기준으로 사용한다. 19:00 최종 실행(--finalize-day)에서만 갱신된다.",
        "count": len(goods),
        "goods": goods,
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 특이사항 '추가됨' 시각 (specials_updated_at)
# ---------------------------------------------------------------------------
SPECIAL_ADDED_CATS = ("new", "drops", "ups", "rises", "coupons")


def specials_added_keys(specials: Optional[Dict[str, Any]]) -> set:
    """'추가' 성격의 특이사항(신규·인하·인상·쿠폰) 항목 식별 키 집합. 품절(gone)은 제외."""
    keys = set()
    if not isinstance(specials, dict):
        return keys
    for cat in SPECIAL_ADDED_CATS:
        items = specials.get(cat)
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            ident = None
            for f in ("code", "id", "asin", "no", "goodsNo", "name"):
                if it.get(f) not in (None, ""):
                    ident = str(it.get(f))
                    break
            if ident is not None:
                keys.add(f"{cat}:{ident}")
    return keys


def specials_updated_at_for(
    specials: Dict[str, Any],
    old_data: Optional[Dict[str, Any]],
    prev_label_now: str,
    now: datetime,
) -> str:
    """특이사항 상단 '추가됨' 한 줄에 쓸 시각 (KST 'YYYY-MM-DD HH:MM KST').

    - 직전 data.json과 같은 전일 스냅샷 주기(prev_label 동일)에서 추가 특이사항 키가
      새로 생기지 않았으면 직전 specials_updated_at을 유지한다.
    - 새 항목(신규·추가 인하·인상·쿠폰)이 하나라도 새로 생기면 지금 수집 시각으로 갱신한다.
    - 추가 특이사항이 없으면 빈 문자열(화면에서 줄을 그리지 않음).
    """
    cur = specials_added_keys(specials)
    if not cur:
        return ""
    old = old_data if isinstance(old_data, dict) else {}
    same_cycle = str(old.get("prev_label") or "") == str(prev_label_now or "")
    old_keys = specials_added_keys(old.get("specials")) if same_cycle else set()
    prev_stamp = str(old.get("specials_updated_at") or "").strip() if same_cycle else ""
    stamp = now.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
    if cur - old_keys:
        return stamp
    return prev_stamp or stamp


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="무신사 스탠다드 40%↑ PWA용 data.json 생성")
    ap.add_argument("--finalize-day", action="store_true",
                    help="19:00 KST 최종 실행용: prev_day_snapshot.json을 이번 수집본으로 갱신")
    ap.add_argument("--out-dir", default=str(Path(__file__).resolve().parent),
                    help="출력 폴더 (기본: scrape.py가 있는 폴더)")
    ap.add_argument("--workers", type=int, default=STOCK_WORKERS,
                    help=f"재고 확인 동시 요청 수 (기본 {STOCK_WORKERS})")
    ap.add_argument("--delay", type=float, default=0.0,
                    help="재고 확인 요청 사이 대기(초), 과다 요청 방어용")
    ap.add_argument("--harvest-in", default=None,
                    help="(개발용) 이전 수집 원본 JSON을 재사용해 재고 API를 다시 호출하지 않는다")
    ap.add_argument("--harvest-out", default=None,
                    help="(개발용) 이번 수집 원본(후보+재고 결과)을 JSON으로 저장한다")
    args = ap.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = out_dir / "data.json"
    prev_path = out_dir / "prev_day_snapshot.json"

    now = datetime.now(KST)
    print(f"[{now:%Y-%m-%d %H:%M:%S} KST] 무신사 스탠다드 40%↑(즉시할인율 기준 · 쿠폰가는 보조 표기) 수집 시작", flush=True)

    coupon = load_coupon(out_dir, now)
    eligible_coupon_goods: Optional[set] = None
    if coupon:
        print(
            f"쿠폰 규칙: {coupon.get('name')} · {coupon.get('rate'):g}% · 최소 {coupon.get('min_price'):,}원 · "
            f"최대 {coupon.get('max_discount'):,}원 · 만료 {coupon.get('expires')} · couponNo {coupon.get('couponNo')} · "
            f"{'적용' if coupon.get('active') else '기간 지나 미적용'}",
            flush=True,
        )
        if coupon.get("active"):
            eligible_coupon_goods = fetch_eligible_goods(coupon)
            if eligible_coupon_goods is None:
                print("쿠폰 적용 상품 목록을 확인하지 못해 쿠폰 미적용으로 진행합니다(안전 폴백).",
                      file=sys.stderr, flush=True)
        coupon["eligibleFetched"] = eligible_coupon_goods is not None
        coupon["eligibleCount"] = len(eligible_coupon_goods) if eligible_coupon_goods else 0
    else:
        print("쿠폰 규칙 없음 (coupons.json 없음 또는 읽기 실패) — 즉시할인율 기준", flush=True)

    prev_snapshot: Optional[Dict[str, Any]] = None
    if prev_path.exists():
        try:
            prev_snapshot = json.loads(prev_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"prev_day_snapshot.json 읽기 실패: {e}", file=sys.stderr, flush=True)
    prev_goods = (prev_snapshot or {}).get("goods") or {}

    old_data: Optional[Dict[str, Any]] = None
    if data_path.exists():
        try:
            old_data = json.loads(data_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_data = None
    old_goods: Dict[str, Dict[str, Any]] = {}
    if old_data:
        for r in old_data.get("products") or []:
            for c in r.get("colors") or []:
                old_goods[str(c.get("goodsNo"))] = {"held": c.get("held") or [], "soon": c.get("soon")}

    # 1) 후보 수집 (또는 개발용 원본 재사용)
    harvest: Optional[Dict[str, Any]] = None
    if args.harvest_in:
        harvest = json.loads(Path(args.harvest_in).read_text(encoding="utf-8"))
        candidates = {str(k): v for k, v in harvest["candidates"].items()}
        results = {str(k): v for k, v in harvest["results"].items()}
        for it in candidates.values():
            apply_coupon(it, coupon, eligible_coupon_goods)
        print(f"원본 재사용: 후보 {len(candidates)}개 · 재고 결과 {len(results)}개", flush=True)
    else:
        try:
            candidates = collect_candidates()
        except Exception as e:  # noqa: BLE001
            print(f"목록 수집 실패: {e}", file=sys.stderr, flush=True)
            return 1
        print(f"{MIN_SALE_RATE}%↑ 후보: {len(candidates)}개", flush=True)
        if len(candidates) < 50:
            print("후보가 너무 적어 중단합니다.", file=sys.stderr, flush=True)
            return 1

        # 쿠폰은 공식 적용 상품 목록(eligible_coupon_goods)에 든 상품에만 보조 표기로 붙인다.
        # 목록 포함 기준은 즉시할인율 saleRate ≥ 40% 그대로 (쿠폰 때문에 35~39%가 편입되지 않는다).
        for it in candidates.values():
            apply_coupon(it, coupon, eligible_coupon_goods)
        coupon_in = sum(1 for it in candidates.values() if it.get("couponApplied"))
        print(
            f"쿠폰 보조 표기 대상 후보: {coupon_in}개 / {len(candidates)}개 "
            f"(공식 적용 상품 목록 {len(eligible_coupon_goods) if eligible_coupon_goods else 0}개)",
            flush=True,
        )

        base_count = len(prev_goods) or len(old_goods)
        if base_count >= 100 and len(candidates) < base_count * 0.4:
            print(
                f"후보 수가 비정상적으로 적어 중단합니다 ({len(candidates)}개 / 직전 {base_count}개).",
                file=sys.stderr, flush=True,
            )
            return 1

        # 2) 타깃 사이즈 재고 확인
        results, error_ids = check_stock_many(candidates, workers=args.workers, delay=args.delay)
        # 실패한 상품은 직전 data.json의 재고 정보로 보완(품절로 오인하지 않게)
        fallback = 0
        for gid in error_ids:
            og = old_goods.get(gid)
            if og and og.get("held"):
                results[gid]["held"] = og["held"]
                results[gid]["eligible"] = True
                results[gid]["soon"] = bool(og.get("soon"))
                results[gid]["fallback"] = True
                fallback += 1
        print(
            f"재고 확인 완료: 오류 {len(error_ids)}개(직전 데이터 보완 {fallback}개) · "
            f"타깃 사이즈 재고 있음 {sum(1 for r in results.values() if r.get('eligible'))}개",
            flush=True,
        )

        if args.harvest_out:
            Path(args.harvest_out).write_text(
                json.dumps({"captured_at": now.isoformat(), "candidates": candidates, "results": results},
                           ensure_ascii=False),
                encoding="utf-8",
            )
            print(f"수집 원본 저장: {args.harvest_out}", flush=True)

    error_ids = {g for g, r in results.items() if r.get("error") and not r.get("fallback")}

    eligible_goods: List[Dict[str, Any]] = []
    for gid, it in candidates.items():
        rec = results.get(gid) or {}
        if not rec.get("eligible") or not rec.get("held"):
            continue
        g = dict(it)
        g["held"] = rec["held"]
        g["soon"] = bool(rec.get("soon"))
        eligible_goods.append(g)

    if len(eligible_goods) < 20:
        print(f"재고 보유 상품이 너무 적어 중단합니다 ({len(eligible_goods)}개).", file=sys.stderr, flush=True)
        return 1

    rows = build_rows(eligible_goods)
    apply_sale_tracking(rows, old_data, now)
    rows = order_rows_by_model(rows)

    new_rows, drop_rows, gone_rows = compute_specials(rows, prev_goods, candidates, error_ids)
    if gone_rows:
        classify_gone_many(gone_rows, prev_goods, candidates, results, workers=GONE_WORKERS,
                           delay=args.delay)
        se = sum(1 for g in gone_rows if g.get("gone_reason") == "sale_ended")
        so = sum(1 for g in gone_rows if g.get("gone_reason") == "sold_out")
        un = sum(1 for g in gone_rows if g.get("gone_reason") == "unknown")
        print(f"내려간 상품 사유: 할인 종료·40% 미만(sale_ended) {se} · 품절(sold_out) {so} · 확인 불가(unknown) {un}", flush=True)

    # 3) 썸네일 (재고 있는 색상 전부 + 내려간 상품)
    entries: List[Tuple[int, str]] = []
    for r in rows:
        for c in r["colors"]:
            entries.append((int(c["goodsNo"]), c.get("thumbnail", "")))
    ensure_thumbs(entries, out_dir, "썸네일")
    for g in gone_rows:
        p = out_dir / "thumbs" / f"{g['goodsNo']}.jpg"
        if p.exists() and p.stat().st_size > 400:
            g["thumb"] = f"thumbs/{g['goodsNo']}.jpg"
    gone_entries = [(g["goodsNo"], g.get("thumbnail", "")) for g in gone_rows if not g.get("thumb")]
    if gone_entries:
        ensure_thumbs(gone_entries, out_dir, "내려간 상품 썸네일")
    for g in gone_rows:
        if not g.get("thumb"):
            p = out_dir / "thumbs" / f"{g['goodsNo']}.jpg"
            if p.exists() and p.stat().st_size > 400:
                g["thumb"] = f"thumbs/{g['goodsNo']}.jpg"

    # 4) data.json (구간·정렬·특이사항 기준은 모두 즉시할인율 saleRate. 쿠폰가는 쿠폰 적용 카드에만 보조 표기)
    counts = {
        "rows": len(rows),
        "models": len({r["base"] for r in rows}),
        "goods": sum(len(r["colors"]) for r in rows),
        "ge40": len(rows),
        "ge50": sum(1 for r in rows if r["saleRate"] >= 50),
        "ge60": sum(1 for r in rows if r["saleRate"] >= 60),
        "couponApplied": sum(1 for r in rows if r.get("couponApplied")),
        "couponNotApplied": sum(1 for r in rows if not r.get("couponApplied")),
        "couponEligibleGoods": len(eligible_coupon_goods) if eligible_coupon_goods else 0,
        "couponEligibleColors": sum(1 for r in rows for c in r["colors"] if c.get("couponApplied")),
        "cats": {c: sum(1 for r in rows if r["cat"] == c) for c in CATS},
        "new": len(new_rows),
        "drops": len(drop_rows),
        "gone": len(gone_rows),
        "goneSaleEnded": sum(1 for g in gone_rows if g.get("gone_reason") == "sale_ended"),
        "goneSoldOut": sum(1 for g in gone_rows if g.get("gone_reason") == "sold_out"),
        "goneUnknown": sum(1 for g in gone_rows if g.get("gone_reason") == "unknown"),
        "candidates": len(candidates),
        "stockErrors": len(error_ids),
        "fallback": sum(1 for r in results.values() if r.get("fallback")),
        "saleDateKnown": sum(1 for r in rows if r.get("sale_date")),
    }

    payload = {
        "schema": 2,
        "coupon": coupon,
        "generated_at": f"{now:%Y-%m-%d %H:%M} KST",
        "generated_at_iso": now.isoformat(timespec="seconds"),
        "date": f"{now:%Y-%m-%d}",
        "weekday": WEEKDAY_KR[now.weekday()],
        "slot": "11:10" if now.hour < 16 else "19:00",
        "finalized": bool(args.finalize_day),
        "prev_captured_at": (prev_snapshot or {}).get("captured_at", ""),
        "prev_label": prev_label_from_snapshot(prev_snapshot),
        "prev_count": len(prev_goods),
        "specials_updated_at": specials_updated_at_for(
            {"new": new_rows, "drops": drop_rows, "gone": gone_rows},
            old_data, prev_label_from_snapshot(prev_snapshot), now),
        "counts": counts,
        "specials": {"new": new_rows, "drops": drop_rows, "gone": gone_rows},
        "products": rows,
    }
    data_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(
        "data.json 저장: "
        f"카드 {counts['rows']}개 (모델 {counts['models']} · 색상 {counts['goods']}) · "
        f"50%↑ {counts['ge50']} · 60%↑ {counts['ge60']} · "
        f"쿠폰가 표시 {counts['couponApplied']} / 미표시 {counts['couponNotApplied']} · "
        f"카테고리 {counts['cats']} | "
        f"특이사항 신규 {counts['new']} · 인하 {counts['drops']} · 내려감 {counts['gone']}",
        flush=True,
    )

    # 5) 19:00 최종 실행에서만 전일 최종 스냅샷 갱신
    if args.finalize_day:
        snap = make_snapshot(rows, now)
        prev_path.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"prev_day_snapshot.json 갱신: {snap['captured_at']} ({snap['count']}개 색상)", flush=True)
    else:
        print(f"비최종 실행: prev_day_snapshot.json 유지 ({(prev_snapshot or {}).get('captured_at', '없음')})", flush=True)

    # 6) 현재 목록·내려간 상품에 없는 오래된 썸네일 정리
    if len(rows) >= 30:
        keep = {str(c["goodsNo"]) for r in rows for c in r["colors"]}
        keep.update(str(g["goodsNo"]) for g in gone_rows)
        prune_thumbs(out_dir, keep)

    print("완료.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
