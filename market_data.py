"""시장 데이터 수집 모듈 (키움증권 REST API 기준) - FastAPI 와 무관한 순수 함수 모음

- 키움: 지씨셀 시세(시간대 규칙: 장 시작 전=전일종가 / 장중=실시간 / 마감 후=금일종가), 투자자별 수급,
        코스피·코스닥·코스닥 제약(KQ26 = 업종코드 120)
- 코스닥 제약(KQ26): 키움 실패 시 Investing.com 으로 대체 (야후 사용 안 함)
- NBI 지수·원/달러: Yahoo Finance (NBI 는 실패 시 Investing.com)
- 분석 문구: 수집된 숫자로 만든 자동 문구, GEMINI_API_KEY 가 있으면 실제 데이터만 근거로 AI 요약
"""
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import urlparse

import requests

CODE, NAME = "144510", "지씨셀"
KST = timezone(timedelta(hours=9))

INVESTOR_UNIT_WON = 1_000_000

def safe(fn, default, label):
    """한 항목이 실패해도 전체 보고서는 계속 만든다."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        print(f"[경고] {label} 실패: {e}", file=sys.stderr)
        return default


def num(s):
    """키움 응답의 '+61300', '-2394.49', '--28837', '1,234' 같은 문자열을 float 로."""
    if s is None:
        return None
    t = str(s).replace(",", "").strip()
    if not t:
        return None
    neg = t.startswith("-")
    t = t.lstrip("+-")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def pct_str(v):
    return f"{v:+.2f}%"


def eok(won):
    v = won / 1e8
    # 1억 미만의 소액은 소수 둘째 자리까지 (0.02억이 '0.0억'으로 사라지지 않게)
    return f"{v:+,.2f}억" if 0 < abs(v) < 1 else f"{v:+,.1f}억"


def tone(s):
    """한국식: 상승 빨강 / 하락 파랑 / 0·없음 회색"""
    v = num(str(s or "").replace("억", "").replace("%", ""))
    if v is None or v == 0:
        return "#666"
    return "#d62728" if v > 0 else "#1f5fbf"

# ---------------------------------------------------------------------------
# 키움 요청 간격 제한 (대시보드·/api/kiwoom 중계 공통, 프로세스 전체에서 하나의 잠금 사용)
# 2026.12.09 키움 공지: 국내주식 시세/차트 카테고리 TR 유량이 일시적으로 '초당 3회'로 감축 (복구 시점 추후 공지)
#  -> 기본 0.4초 간격(초당 2.5건)으로 여유를 둠. 복구 공지 후 .env 에 KIWOOM_MIN_GAP=0.25 로 되돌리면 됨
# ---------------------------------------------------------------------------
KIWOOM_MIN_GAP = float(os.getenv("KIWOOM_MIN_GAP", "0.4") or 0.4)
_kw_rate_lock = threading.Lock()
_kw_last = [0.0]


def kiwoom_throttle():
    """직전 키움 요청 후 KIWOOM_MIN_GAP 초가 지나야 다음 요청을 보낸다 (스레드 안전)."""
    with _kw_rate_lock:
        wait = _kw_last[0] + KIWOOM_MIN_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _kw_last[0] = time.monotonic()


def is_rate_limited(status_code, d=None):
    """HTTP 429 또는 200 응답 안의 유량 초과 오류(1700 '허용된 요청 개수를 초과')를 판별."""
    if status_code == 429:
        return True
    d = d or {}
    msg = str(d.get("return_msg", ""))
    return str(d.get("return_code")) == "1700" or "요청 개수" in msg or ("초과" in msg and "요청" in msg)


class Kiwoom:
    def __init__(self, appkey, secretkey, mock=False):
        self.appkey, self.secretkey = appkey, secretkey
        self.host = "https://mockapi.kiwoom.com" if mock else "https://api.kiwoom.com"
        self.token = None

    def login(self):
        r = requests.post(
            f"{self.host}/oauth2/token",
            headers={"Content-Type": "application/json;charset=UTF-8"},
            json={"grant_type": "client_credentials", "appkey": self.appkey, "secretkey": self.secretkey},
            timeout=10,
        )
        d = r.json()
        if not d.get("token") or d.get("return_code") not in (None, 0, "0"):
            raise RuntimeError(
                f"토큰 발급 실패: {d.get('return_msg')} "
                "(키움 REST API 포털 > 계좌 APP Key 관리에서 현재 PC의 IP를 등록했는지 확인)"
            )
        self.token = d["token"]

    def post(self, path, api_id, body, retries=4):
        for i in range(retries):
            kiwoom_throttle()
            r = requests.post(
                self.host + path,
                headers={
                    "Content-Type": "application/json;charset=UTF-8",
                    "api-id": api_id,
                    "authorization": f"Bearer {self.token}",
                },
                json=body,
                timeout=15,
            )
            try:
                d = r.json()
            except ValueError:
                d = {}
            if is_rate_limited(r.status_code, d):  # 유량 제한: 잠시 쉬고 재시도
                time.sleep(1.0 * (i + 1))
                continue
            r.raise_for_status()
            # 업무 오류도 HTTP 200 으로 오므로 return_code 로 판별
            if d.get("return_code") not in (0, "0"):
                raise RuntimeError(f"{api_id} 오류: {d.get('return_msg')}")
            return d
        raise RuntimeError(f"{api_id}: 요청 제한(초당 호출 초과)이 계속됨")

    def revoke(self):
        if not self.token:
            return
        try:
            requests.post(
                f"{self.host}/oauth2/revoke",
                headers={"Content-Type": "application/json;charset=UTF-8"},
                json={"appkey": self.appkey, "secretkey": self.secretkey, "token": self.token},
                timeout=10,
            )
        except Exception:  # noqa: BLE001
            pass

def stock_block(kw, code=CODE):
    d = kw.post("/api/dostk/stkinfo", "ka10001", {"stk_cd": code})
    price, ratio, vol = num(d.get("cur_prc")), num(d.get("flu_rt")), num(d.get("trde_qty"))
    if price is None or ratio is None:
        raise RuntimeError(f"ka10001 응답 필드 확인 필요: {list(d)[:12]}")
    return {
        "price": f"{abs(price):,.0f}원",
        "ratio": pct_str(ratio),
        "volume": f"{abs(vol or 0):,.0f}주",
        "marketStatus": "정규장 마감",
    }


# 시세 기준: "unified" = KRX+NXT 통합(HTS 기본 화면, 기본값) / "krx" = KRX 정규장만
PRICE_BASIS = (os.getenv("PRICE_BASIS") or "unified").strip().lower()
_DAILY_APIS = {"ka10081": "stk_dt_pole_chart_qry",  # KRX+NXT 통합 일봉 (NXT 애프터마켓 20:00까지 반영)
               "ka11081": "result_list"}             # KRX 정규장 일봉


def daily_bars(kw, ymd, code=CODE):
    """일봉(최신순). PRICE_BASIS 에 맞는 API 를 먼저 쓰고, 실패하면 다른 쪽으로 대체."""
    order = ["ka11081", "ka10081"] if PRICE_BASIS == "krx" else ["ka10081", "ka11081"]
    body = {"stk_cd": code, "base_dt": ymd, "upd_stkpc_tp": "1"}
    d, last_err = {}, None
    for api in order:
        try:
            d = kw.post("/api/dostk/chart", api, body)
            rows = [r for r in (d.get(_DAILY_APIS[api]) or []) if r.get("dt") and num(r.get("cur_prc")) is not None]
            if rows:
                return sorted(rows, key=lambda r: r["dt"], reverse=True)
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"[경고] {api} 일봉 실패, 다른 일봉으로 대체: {e}", file=sys.stderr)
    raise RuntimeError(f"일봉 응답에 데이터가 없음: {last_err or list(d)[:8]}")


def _bar_quote(rows, i, status, kw=None, code=CODE):
    """i번째 일봉의 종가·전일대비·거래량 (전일대비는 바로 앞 영업일 종가 기준).
    최신 일봉(i==0)은 일봉 간 값이 어긋날 수 있어, 시세 조회(ka10001)의 기준가(base_pric=전일 종가)가
    있고 현재가가 일봉 종가와 같으면 그 기준가를 전일 종가로 쓴다 (HTS 등락률과 일치)."""
    close = abs(num(rows[i]["cur_prc"]))
    prev = abs(num(rows[i + 1]["cur_prc"])) if i + 1 < len(rows) else None
    # 1순위: 같은 일봉 행의 전일대비(pred_pre) — HTS 일별 시세의 등락과 같은 기준
    pp = num(rows[i].get("pred_pre"))
    if pp is not None:
        sig = str(rows[i].get("pred_pre_sig") or "")
        mag = abs(pp)
        neg = str(rows[i].get("pred_pre", "")).strip().startswith("-") or sig in ("4", "5")
        base = close + mag if neg else close - mag
        if base > 0:
            return {
                "price": f"{close:,.0f}원",
                "ratio": pct_str((close - base) / base * 100),
                "volume": f"{abs(num(rows[i].get('trde_qty')) or 0):,.0f}주",
                "marketStatus": status,
            }
    if i == 0 and kw is not None:
        try:
            q = kw.post("/api/dostk/stkinfo", "ka10001", {"stk_cd": code})
            base, cur = num(q.get("base_pric")), num(q.get("cur_prc"))
            if base and cur is not None and abs(abs(cur) - close) <= 0.5:
                prev = abs(base)
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 기준가 조회 실패, 일봉 전일 종가 사용: {e}")
    return {
        "price": f"{close:,.0f}원",
        "ratio": pct_str((close - prev) / prev * 100) if prev else "-",
        "volume": f"{abs(num(rows[i].get('trde_qty')) or 0):,.0f}주",
        "marketStatus": status,
    }


def _with_avg(q, rows, i):
    """i번째 일봉 기준 직전 20거래일 평균 거래량과 배수를 붙인다 (요약 각주용). 실패해도 시세는 그대로."""
    try:
        past = [abs(num(r.get("trde_qty")) or 0) for r in rows[i + 1:i + 21]]
        past = [v for v in past if v > 0]
        vol = num(str(q.get("volume", "")).replace("주", ""))
        if len(past) >= 5 and vol is not None:
            avg = sum(past) / len(past)
            q["avgVolume20"] = f"{avg:,.0f}주"
            q["volumeRatio"] = round(abs(vol) / avg, 1) if avg else None
        if i >= 0:  # 최근 5거래일 종가·거래량 (보고서 이메일 그래프용, 오래된 순)
            q["history"] = [
                {"date": r["dt"], "close": abs(num(r.get("cur_prc")) or 0), "volume": abs(num(r.get("trde_qty")) or 0)}
                for r in reversed(rows[i:i + 5])
            ]
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 20일 평균 거래량 계산 실패: {e}")
    return q


MARKET_OPEN, MARKET_CLOSE = 9 * 60, 15 * 60 + 30  # 한국시간 09:00 / 15:30 (분 단위)


def price_block(kw, now, code=CODE):
    """한국시간 기준 가격 규칙
      1) 00:00~09:00        : 전일 종가
      2) 09:00~15:30        : 당일 실시간 현재가
      3) 15:30~24:00        : 당일 종가 (기본: KRX+NXT 통합 = HTS 기본 화면, 20:00까지 변동 / PRICE_BASIS=krx 면 정규장)
    휴장일(오늘 일봉이 없음)에는 항상 직전 거래일 종가를 보여준다."""
    ymd = now.strftime("%Y%m%d")
    hm = now.hour * 60 + now.minute
    rows = daily_bars(kw, ymd, code)
    today_bar = rows[0]["dt"] == ymd

    if hm < MARKET_OPEN:
        i = 1 if today_bar else 0
        return _with_avg(_bar_quote(rows, i, "전일 종가 (장 시작 전)"), rows, i)
    if hm < MARKET_CLOSE:
        if today_bar:  # 당일 일봉 행 = 실시간 현재가 (PRICE_BASIS 기준)
            return _with_avg(_bar_quote(rows, 0, "장중 (실시간)"), rows, 0)
        if hm < MARKET_OPEN + 5:  # 개장 직후 몇 분은 일봉 생성 전일 수 있음
            st = stock_block(kw, code)
            st["marketStatus"] = "장중 (실시간)"
            return _with_avg(st, rows, -1)
        return _with_avg(_bar_quote(rows, 0, "전 거래일 종가 (휴장)", kw, code), rows, 0)
    if today_bar:
        closed = "정규장 마감" if PRICE_BASIS == "krx" else ("KRX+NXT 통합" if hm >= 20 * 60 else "KRX+NXT 통합, NXT 20시까지 변동")
        return _with_avg(_bar_quote(rows, 0, f"금일 종가 ({closed})", kw, code), rows, 0)
    return _with_avg(_bar_quote(rows, 0, "전 거래일 종가 (휴장 또는 집계 지연)", kw, code), rows, 0)


def investor_rows(kw, ymd, code=CODE):
    d = kw.post(
        "/api/dostk/stkinfo",
        "ka10059",
        {"dt": ymd, "stk_cd": code, "amt_qty_tp": "1", "trde_tp": "0", "unit_tp": "1000"},
    )
    rows = d.get("stk_invsr_orgn") or []
    if not rows:
        raise RuntimeError(f"ka10059 응답에 일별 데이터가 없음: {list(d)[:8]}")
    return sorted(rows, key=lambda r: r.get("dt", ""), reverse=True)


def investor_block(rows):
    cols = {"foreign": "frgnr_invsr", "organ": "orgn", "personal": "ind_invsr"}

    def total(sub, col):
        return sum((num(r.get(col)) or 0) for r in sub) * INVESTOR_UNIT_WON

    return {
        **{k: eok(total(rows[:1], c)) for k, c in cols.items()},
        "5d": {k: eok(total(rows[:5], c)) for k, c in cols.items()},
    }


def sector_index(kw, mrkt_tp, inds_cd):
    d = kw.post("/api/dostk/sect", "ka20001", {"mrkt_tp": mrkt_tp, "inds_cd": inds_cd})
    price, ratio = num(d.get("cur_prc")), num(d.get("flu_rt"))
    if price is None or ratio is None:
        raise RuntimeError(f"ka20001 응답 필드 확인 필요: {list(d)[:12]}")
    return {"value": f"{abs(price):,.2f}", "ratio": pct_str(ratio)}


_SECTOR_NAMES = {}  # 업종코드 목록은 거의 바뀌지 않으므로 프로세스 동안 캐시 (새로고침마다 재조회 방지)


def sector_names(kw, mrkt_tp):
    """ka10101(업종코드 리스트) -> {업종코드: 업종명}"""
    if mrkt_tp in _SECTOR_NAMES:
        return _SECTOR_NAMES[mrkt_tp]
    out = _sector_names_fetch(kw, mrkt_tp)
    if out:
        _SECTOR_NAMES[mrkt_tp] = out
    return out


def _sector_names_fetch(kw, mrkt_tp):
    d = kw.post("/api/dostk/stkinfo", "ka10101", {"mrkt_tp": mrkt_tp})
    out = {}
    for v in d.values():
        if not isinstance(v, list):
            continue
        for it in v:
            if isinstance(it, dict):
                code = it.get("code") or it.get("inds_cd")
                name = str(it.get("name") or it.get("inds_nm") or "").strip()
                if code and name:
                    out[str(code)] = name
    return out


def find_sector_code(names, keyword):
    """이름이 정확히 keyword 인 업종을 우선, 없으면 keyword 가 포함된 첫 업종."""
    exact = partial = None
    for code, name in names.items():
        if keyword not in name:
            continue
        if name.replace("코스닥", "").replace("KOSDAQ", "").strip() == keyword:
            exact = exact or (code, name)
        partial = partial or (code, name)
    return exact or partial


PHARMA_CODE_DEFAULT = "120"  # 키움 지수차트의 '제약 120' = 코스닥 제약(KQ26)


def kosdaq_pharma_kiwoom(kw):
    """KQ26(코스닥 제약). KQ26 은 Investing.com 표기이고 키움에서는 업종코드 120 이다."""
    code = os.environ.get("PHARMA_CODE") or PHARMA_CODE_DEFAULT
    # 업종명 대조는 참고용: 목록 조회가 안 돼도 120 으로 그대로 조회한다
    name = safe(lambda: sector_names(kw, "1"), {}, "업종코드 목록(ka10101)").get(code)
    if name and "제약" not in name:
        print(f"[경고] 업종코드 {code} 의 업종명은 '{name}' 입니다. 코스닥 제약이 맞는지 확인하세요.", file=sys.stderr)
    else:
        print(f"코스닥 제약 업종코드: {code}" + (f" ({name})" if name else ""))
    return sector_index(kw, "1", code)

def kq26_quote(kw):
    """코스닥 제약(KQ26): 키움(업종코드 120) 우선, 실패하거나 키움 연결이 없으면 Investing.com."""
    if kw is not None:
        try:
            return kosdaq_pharma_kiwoom(kw)
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 키움 KQ26 실패 -> Investing.com 으로 대체: {e}", file=sys.stderr)
    return investing_quote("kosdaq-pharmaceuticals")


# KRX 헬스케어: 키움 통합지수(KRX) 업종 목록에서 이름으로 코드를 찾아 조회 (코스닥 제약과 같은 ka20001 방식)
_KRX_HC = {}


def _krx_hc_target(kw):
    """(mrkt_tp, 업종코드, 업종명). .env 의 KRX_HC_MRKT/KRX_HC_CODE 가 있으면 그 값을 그대로 쓴다."""
    if os.environ.get("KRX_HC_CODE"):
        return os.environ.get("KRX_HC_MRKT") or "7", os.environ["KRX_HC_CODE"], None
    if _KRX_HC.get("code"):
        return _KRX_HC["mrkt"], _KRX_HC["code"], _KRX_HC["name"]
    for mrkt in ("7", "0", "2"):  # 7: 통합지수(KRX) 우선
        names = safe(lambda: sector_names(kw, mrkt), {}, f"업종코드 목록(ka10101 mrkt_tp={mrkt})")
        cands = [(c, n) for c, n in names.items()
                 if "헬스케어" in n and not any(x in n for x in ("200", "300", "150", "코스피", "코스닥"))]
        if cands:
            code, name = next(((c, n) for c, n in cands if n.replace(" ", "") == "KRX헬스케어"), cands[0])
            _KRX_HC.update(mrkt=mrkt, code=code, name=name)
            print(f"KRX 헬스케어 업종코드: mrkt_tp={mrkt}, {code} ({name})")
            return mrkt, code, name
    raise RuntimeError("키움 업종 목록에서 'KRX 헬스케어'를 찾지 못함 (.env 에 KRX_HC_MRKT·KRX_HC_CODE 지정 가능)")


def krx_healthcare_quote(kw):
    """KRX 헬스케어: 키움 우선, 실패하거나 키움 연결이 없으면 Investing.com (코스닥 제약과 동일한 방식)."""
    if kw is not None:
        try:
            mrkt, code, _ = _krx_hc_target(kw)
            return sector_index(kw, mrkt, code)
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 키움 KRX 헬스케어 실패 -> Investing.com 으로 대체: {e}", file=sys.stderr)
    return investing_quote(os.environ.get("KRX_HC_INVESTING_SLUG") or "krx-health-care")


def yf_pair(symbol):
    import yfinance as yf

    h = yf.Ticker(symbol).history(period="10d")["Close"].dropna()
    return float(h.iloc[-1]), float(h.iloc[-2])


def nbi_index():
    try:
        last, prev = yf_pair("^NBI")
        return {"value": f"{last:,.2f}", "ratio": pct_str((last - prev) / prev * 100)}
    except Exception as e:  # noqa: BLE001
        print(f"[경고] Yahoo ^NBI 실패 -> Investing.com 으로 대체: {e}", file=sys.stderr)
        return investing_quote("nasdaq-biotechnology")


def usd_krw():
    last, prev = yf_pair("KRW=X")
    return {"value": f"{last:,.2f}", "change": pct_str((last - prev) / prev * 100)}


def xbi_index():
    """SPDR S&P Biotech ETF(XBI): 중소형 바이오 흐름 (미국 전일 장 기준)."""
    last, prev = yf_pair("XBI")
    return {"value": f"{last:,.2f}", "ratio": pct_str((last - prev) / prev * 100)}


def us10y():
    """미국 10년물 국채금리(%). 변동은 %p. (^TNX 가 10배 값으로 오면 보정)"""
    last, prev = yf_pair("^TNX")
    if last > 20:
        last, prev = last / 10, prev / 10
    return {"value": f"{last:.3f}%", "change": f"{last - prev:+.3f}%p"}


# ---------- DART 공시 (선택: .env 에 DART_API_KEY 가 있을 때만) ----------
_DART = {"corp": None}


def _dart_corp_code(key):
    if os.environ.get("DART_CORP_CODE"):
        return os.environ["DART_CORP_CODE"].strip()
    if _DART["corp"]:
        return _DART["corp"]
    import io
    import zipfile

    r = requests.get("https://opendart.fss.or.kr/api/corpCode.xml", params={"crtfc_key": key}, timeout=20)
    r.raise_for_status()
    xml = zipfile.ZipFile(io.BytesIO(r.content)).read("CORPCODE.xml").decode("utf-8", "ignore")
    for m in re.finditer(r"<list>(.*?)</list>", xml, re.S):
        blk = m.group(1)
        sc = re.search(r"<stock_code>\s*(\d+)\s*</stock_code>", blk)
        if sc and sc.group(1) == CODE:
            cc = re.search(r"<corp_code>\s*(\d+)\s*</corp_code>", blk)
            if cc:
                _DART["corp"] = cc.group(1)
                return _DART["corp"]
    raise RuntimeError("DART 고유번호 조회 실패")


def dart_disclosures(now, days=7, limit=5):
    """최근 공시 제목. 키가 없으면 None(미연동), 공시가 없으면 [] ."""
    key = (os.environ.get("DART_API_KEY") or "").strip()
    if not key:
        return None
    end = now.strftime("%Y%m%d")
    bgn = (now - timedelta(days=days)).strftime("%Y%m%d")
    r = requests.get(
        "https://opendart.fss.or.kr/api/list.json",
        params={"crtfc_key": key, "corp_code": _dart_corp_code(key), "bgn_de": bgn, "end_de": end,
                "page_count": 20},
        timeout=15,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("status") == "013":  # 조회된 데이터 없음
        return []
    if j.get("status") != "000":
        raise RuntimeError(f"DART 응답 오류 {j.get('status')}")
    out = []
    for it in j.get("list", [])[:limit]:
        d = str(it.get("rcept_dt", ""))
        out.append({
            "date": f"{d[4:6]}/{d[6:8]}" if len(d) == 8 else d,
            "title": str(it.get("report_nm", "")).strip(),
            "link": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={it.get('rcept_no', '')}",
        })
    return out

INVESTING_HOSTS = ("www.investing.com", "uk.investing.com")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/126.0.0.0 Safari/537.36")


def _investing_get(path):
    hosts = [os.environ["INVESTING_HOST"]] if os.environ.get("INVESTING_HOST") else list(INVESTING_HOSTS)
    last = "알 수 없음"
    for host in hosts:
        try:
            r = requests.get(
                f"https://{host}{path}",
                headers={"User-Agent": _UA, "Accept": "text/html,application/xhtml+xml",
                         "Accept-Language": "en-US,en;q=0.9"},
                timeout=12,
            )
        except requests.RequestException as e:
            last = f"{host}: {e.__class__.__name__}"
            continue
        if r.status_code == 200 and len(r.text) > 5000:
            return host, r.text
        last = f"{host}: HTTP {r.status_code}"
    raise RuntimeError(f"Investing.com 접속 실패 ({last}) - 봇 차단일 수 있음")


def _plain(fragment):
    fragment = re.sub(r"<!--.*?-->", "", fragment, flags=re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def parse_investing_quote(html):
    """종가·등락률을 읽고, 값끼리 맞는지(전일가 대비 계산) 검증한 뒤 반환."""
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)

    def attr(name):
        m = re.search(rf'data-test="{name}"[^>]*>(.*?)</', html, re.S)
        return _plain(m.group(1)) if m else None

    last_s, chg_s, pct_s = attr("instrument-price-last"), attr("instrument-price-change"), attr("instrument-price-change-percent")
    if not (last_s and chg_s and pct_s):  # 속성 방식 실패 시: 화면 글자에서 '7,463.7 +197.3 (+2.72%)' 모양을 찾음
        m = re.search(
            r"([\d,]+(?:\.\d+)?)\s*([+\-\u2212]\s?[\d,]+(?:\.\d+)?)\s*\(\s*([+\-\u2212]?\s?[\d.]+)\s*%\s*\)",
            _plain(html),
        )
        if not m:
            raise RuntimeError("Investing.com 시세 위치를 찾지 못함 (페이지 구조 변경 가능)")
        last_s, chg_s, pct_s = m.groups()

    def clean(x):
        return str(x).replace("\u2212", "-").replace(" ", "").strip("()%")

    last, chg, pct = num(clean(last_s)), num(clean(chg_s)), num(clean(pct_s))
    if None in (last, chg, pct) or last <= 0:
        raise RuntimeError("Investing.com 시세 해석 실패")
    if chg < 0 < pct:
        pct = -pct
    prev = last - chg
    if prev <= 0 or abs(chg / prev * 100 - pct) > 0.06:
        raise RuntimeError(f"Investing.com 값 검증 실패 (현재 {last}, 변동 {chg}, 등락률 {pct}%)")
    dec = len(clean(last_s).split(".")[1]) if "." in clean(last_s) else 0
    return {"value": f"{last:,.{dec}f}", "ratio": pct_str(pct)}


def investing_quote(slug):
    host, html = _investing_get(f"/indices/{slug}")
    q = parse_investing_quote(html)
    print(f"Investing.com({host}) {slug}: {q['value']} ({q['ratio']})")
    return q

_AI_CACHE = {"prompt": None, "out": None, "fail_until": 0.0}
AI_COOLDOWN = 600  # 429 이후 10분간 AI 호출 중지
AI_LIVE_INTERVAL = 300  # 장중 AI 재호출 최소 간격(초)


GEMINI_MODEL_DEFAULT = "gemini-3.5-flash"
GEMINI_MODEL_FALLBACKS = ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-flash-latest")


def _gemini_generate(client, prompt):
    """요약은 짧은 정리 작업이라 '생각(thinking)' 단계를 끈다 → 응답 수 초 내 (켜져 있으면 시간 초과 504 발생).
    모델이 thinking 설정을 지원하지 않으면 설정 없이 다시 호출."""
    from google.genai import types

    first = os.environ.get("GEMINI_MODEL") or _AI_CACHE.get("model") or GEMINI_MODEL_DEFAULT
    models = [first] + [m for m in GEMINI_MODEL_FALLBACKS if m != first]
    last_err, slow_retried = None, False
    for model in models:
        print(f"AI 요약 호출: {model}")
        try:
            try:
                cfg = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=0), temperature=0.2)
                resp = client.models.generate_content(model=model, contents=prompt, config=cfg)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if not any(k in msg for k in ("400", "INVALID_ARGUMENT", "thinking", "Thinking")):
                    raise
                print(f"[경고] {model} thinking 끄기 미지원 -> 기본 설정으로 재호출: {msg[:120]}", file=sys.stderr)
                resp = client.models.generate_content(model=model, contents=prompt)
            _AI_CACHE["model"] = model  # 성공한 모델을 다음부터 먼저 사용
            return resp
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            # 모델 종료·미지원(404)이면 다음 모델로. 시간 초과(504)는 더 가벼운 다음 모델로 1회만 재시도. 한도 초과 등은 바로 올려보낸다.
            gone = any(k in msg for k in ("404", "NOT_FOUND", "no longer available", "not supported"))
            slow = any(k in msg for k in ("504", "DEADLINE", "timed out", "Timeout"))
            if not gone and not (slow and not slow_retried):
                raise
            if slow:
                slow_retried = True
            print(f"[경고] {model} 사용 불가 -> 다음 모델: {msg[:120]}", file=sys.stderr)
            last_err = e
    raise last_err


def ai_analysis(data):
    """실제 수집된 데이터만 근거로 3줄 요약. 키/라이브러리가 없으면 None (-> 숫자 기반 자동 문구)."""
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        return None
    from google import genai

    s, m = data["stock"], data["macroIndices"]

    def idx(k):  # 지수는 값·등락률만 전달
        v = m.get(k) or {}
        return {"지수": v.get("value"), "등락률": v.get("ratio")} if v else "데이터 없음"

    def pct(x):
        try:
            return num(str(x).replace("%", "").replace("−", "-"))
        except Exception:  # noqa: BLE001
            return None

    # 상대강도: 지씨셀 등락률 - 지수 등락률 (이미 수집한 숫자로 계산, 해석은 AI 가 하지 않도록 값만 전달)
    rel = {}
    me = pct(s.get("ratio"))
    for label, k in (("코스닥 대비", "kosdaq"), ("코스닥 제약(KQ26) 대비", "kq26")):
        o = pct((m.get(k) or {}).get("ratio"))
        if me is not None and o is not None:
            rel[label] = f"{me - o:+.2f}%p"
    peers = [{"종목": r.get("name"), "등락률": r.get("ratio")}
             for r in (data.get("peerTable") or []) if r.get("ratio") not in (None, "-")]
    fx = m.get("usdKrw") or {}
    ty = m.get("us10y") or {}
    disc = s.get("disclosures")

    # 항목별로 근거 데이터를 분리해서 넘긴다 (다른 항목 데이터가 섞여 들어가지 않도록)
    facts = {
        "1_회사": {
            "종가 기준 시세": {k: s.get(k) for k in ("price", "ratio", "volume", "marketStatus")},
            "주체별 수급(억원, 순매수, 당일/최근5일)": s.get("investor") or "데이터 없음",
            "최근 7일 공시(DART)": ("최근 7일 공시 없음" if disc == [] else
                                  [{"date": x["date"], "title": x["title"]} for x in disc]) if disc is not None
                                 else "데이터 없음",
            "지수 대비 상대강도(지씨셀 등락률 - 지수 등락률)": rel or "데이터 없음",
            "녹십자 계열 종목 등락률": peers or "데이터 없음",
            "지씨셀 기사(제목·날짜·매체)": [
                {k: n.get(k) for k in ("date", "title", "publisher")} for n in data["companyNews"]
            ] or "관련 기사 없음",
        },
        "2_업계": {
            "코스닥 제약(KQ26)": idx("kq26"),
            "KRX 헬스케어": idx("krxHc"),
            "나스닥 바이오(NBI, 미국 전일 장 기준)": idx("nbi"),
            "미국 XBI(중소형 바이오 ETF, 미국 전일 장 기준)": idx("xbi"),
            "NBI 관련 기사 제목": [n["title"] for n in data["nbiNews"]] or "관련 기사 없음",
        },
        "3_매크로": {
            "코스피": idx("kospi"),
            "코스닥": idx("kosdaq"),
            "원/달러 환율": {"환율": fx.get("value"), "전일 대비": fx.get("change")} if fx else "데이터 없음",
            "미국 10년물 국채금리(미국 전일 장 기준)": {"금리": ty.get("value"), "전일 대비": ty.get("change")} if ty else "데이터 없음",
            "종가 시황 기사(제목·날짜·매체)": [
                {k: n.get(k) for k in ("date", "title", "publisher")} for n in (data.get("marketNews") or [])
            ] or "시황 기사 없음",
        },
    }
    prompt = (
        "당신은 코스닥 상장사 지씨셀(144510)의 IR 담당자입니다. 경영진·주주에게 매일 공유하는 지씨셀 IR 일일보고의 "
        "'주가변동 3대 요인'을 간결한 개조식 문체로 작성하세요. 문장은 '~함', '~했음', '~임', '~있었음'처럼 명사형으로 끝맺고 "
        "'~습니다' 체는 쓰지 않습니다.\n"
        "문체 예시(숫자·내용은 절대 가져다 쓰지 말고 문체만 참고): "
        "'당사 금일 종가 OOO원(+O.OO%)으로 거래량 OOO주를 기록함. 외국인 O.O억원 순매수한 반면 기관(O.O억원)은 순매도했음. "
        "[관련 뉴스 \"OOO 핵심 요약\"] [관련 공시 \"OOO 요약\"]'\n"
        "뉴스·공시 표기 규칙: 기사나 공시를 언급할 때는 본문 문장으로 풀어 쓰지 말고, 해당 문장 끝에 대괄호로 "
        "[관련 뉴스 \"기사 제목의 핵심 요약\"] 또는 [관련 공시 \"공시 제목 요약\"] 형식으로만 붙입니다. "
        "따옴표 안 요약은 제목에 있는 내용만으로 20자 안팎으로 쓰고, 기사·공시가 여러 건이어도 항목당 가장 관련 있는 1건만 씁니다.\n"
        "작성 기준\n"
        "1) internal(회사): 종가 기준 주가·등락률과 주체별(외국인·기관·개인) 순매수를 먼저 쓰고, 이어서 수급의 배경으로 볼 수 있는 "
        "지씨셀 기사의 핵심 내용을 연결해 설명합니다. 회사는 '당사'로 칭하고, 시세의 marketStatus에 '장중'이 있으면 '현재가'(장중이므로 '마감'·'종가' 표현 금지), "
        "'금일 종가'가 있으면 '금일 종가', 그 외에는 '전 거래일 종가'로 씁니다. 장중이면 코스피·코스닥도 '마감'이라고 쓰지 않습니다. 수급은 값이 양수면 '순매수 N억원', 음수면 '순매도 N억원'(부호 없이 절댓값)으로 씁니다. "
        "기사 제목에 근거가 있는 내용만 쓰고, 기사가 수급과 직접 관련이 있는지 제목만으로 알 수 없으면 '원인이다'라고 단정하지 말고 "
        "[관련 뉴스 \"~\"] 표기로만 붙입니다. 지수 대비 상대강도가 제공되면 코스닥 대비 강/약을 한 구절로 덧붙이고, "
        "녹십자 계열 종목 등락률이 제공되면 계열 전반이 같은 방향인지 다른 방향인지만 사실대로 덧붙입니다. "
        "최근 7일 공시가 제공되면 [관련 공시 \"~\"] 표기로 한 번만 붙이고, 공시 내용·영향은 추정하지 않습니다.\n"
        "2) supply(업계): 코스닥 제약(KQ26)·KRX 헬스케어와 나스닥 바이오(NBI)·XBI의 등락률을 함께 짚어 업계 흐름을 요약하고, "
        "NBI 기사 제목에 근거가 있으면 [관련 뉴스 \"~\"] 표기로 덧붙입니다. 두 지수의 방향이 다르면 그 점을 그대로 씁니다. "
        "NBI는 미국 전일 장 기준이므로 '미국 전일 장 기준 NBI'처럼 시차를 밝힙니다.\n"
        "3) macro(매크로): 코스피·코스닥의 종가 지수와 등락률을 먼저 쓰고, 원/달러 환율(값·전일 대비)과 미국 10년물 금리(값·전일 대비, 미국 전일 장 기준)를 덧붙인 뒤, "
        "종가 시황 기사 제목의 핵심을 [관련 뉴스 \"~\"] 표기로 덧붙입니다. 제공되지 않은 지표는 쓰지 않습니다.\n"
        "공통 규칙: 각 항목은 1~2문장, 150자 이내. 제공된 숫자와 기사 제목에 있는 내용만 사용하고, 원인 추정·주가 전망·투자의견·"
        "목표가·임상/실적 등 제공되지 않은 사실은 쓰지 않습니다. 근거 데이터가 없으면 '관련 데이터 없음'이라고만 씁니다. "
        "숫자는 제공된 값 그대로(등락률은 부호 포함) 쓰고, 과장된 표현·이모지는 쓰지 않습니다.\n"
        '반드시 JSON 한 개로만 답하세요: {"internal": "...", "supply": "...", "macro": "..."} '
        '(값 안의 큰따옴표는 반드시 \\" 로 이스케이프)\n\n'
        + json.dumps(facts, ensure_ascii=False)
    )
    # 같은 데이터면 직전 AI 요약을 그대로 쓴다 (새로고침마다 Gemini 를 부르지 않도록)
    if _AI_CACHE["prompt"] == prompt and _AI_CACHE["out"]:
        return dict(_AI_CACHE["out"])
    # 장중에는 시세가 계속 바뀌어 위 캐시가 안 맞으므로, 5분 이내 재호출은 직전 요약을 재사용한다
    nowk = datetime.now(KST)
    hm = nowk.hour * 60 + nowk.minute
    if (MARKET_OPEN <= hm < MARKET_CLOSE and _AI_CACHE["out"]
            and time.time() - _AI_CACHE.get("ts", 0.0) < AI_LIVE_INTERVAL):
        return dict(_AI_CACHE["out"])
    # 한도 초과(429) 직후에는 잠시 호출을 멈춘다
    if time.time() < _AI_CACHE["fail_until"]:
        why = _AI_CACHE.get("fail_why") or "일시 오류"
        raise RuntimeError(f"AI 요약 {why}로 잠시 중지 중 (자동 문구 사용)")
    try:
        client = genai.Client(api_key=key, http_options={"timeout": int(os.environ.get("AI_TIMEOUT_MS") or 35000)})
    except Exception:  # noqa: BLE001
        client = genai.Client(api_key=key)
    try:
        resp = _gemini_generate(client, prompt)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        _AI_CACHE["last_error"] = f"{datetime.now(KST):%H:%M:%S} {msg[:300]}"
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
            _AI_CACHE["fail_until"], _AI_CACHE["fail_why"] = time.time() + AI_COOLDOWN, "한도 초과"
        elif any(k in msg for k in ("504", "DEADLINE", "503", "UNAVAILABLE", "timed out", "Timeout")):
            _AI_CACHE["fail_why"] = "응답 지연"
            _AI_CACHE["fail_until"] = time.time() + 120  # 시간 초과·일시 장애: 2분간 재호출 중지 (새로고침마다 대기 방지)
        raise
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resp.text or "").strip())
    try:
        cfgd = json.loads(text)
    except Exception:  # noqa: BLE001
        # 본문 안의 [관련 뉴스 "…"] 큰따옴표 때문에 JSON 이 깨진 경우: 키 경계로 직접 분리
        cfgd = {}
        mm = re.search(r'"internal"\s*:\s*"(.*?)"\s*,\s*"supply"\s*:\s*"(.*?)"\s*,\s*"macro"\s*:\s*"(.*)"\s*\}?\s*$', text, re.S)
        if mm:
            cfgd = {"internal": mm.group(1), "supply": mm.group(2), "macro": mm.group(3)}
        else:
            _AI_CACHE["fail_until"] = time.time() + 60  # 형식 오류 반복 시 새로고침마다 재호출 방지
    d = cfgd
    out = {k: str(d.get(k, "")).strip().replace('\\"', '"') for k in ("internal", "supply", "macro")}
    if not all(out.values()):
        raise RuntimeError("AI 응답 형식 오류")
    _AI_CACHE["prompt"], _AI_CACHE["out"], _AI_CACHE["ts"] = prompt, dict(out), time.time()
    return out


# ---------- 뉴스·증권사 리포트 기사별 한 줄 요약 (Gemini) ----------
_ONELINER = {}  # 제목 -> 한 줄 요약 (프로세스 동안 캐시)
_ONELINER_LOCK = threading.Lock()


def apply_oneliners(items):
    """캐시에 있는 한 줄 요약을 항목(aiSummary)에 붙인다."""
    for it in items:
        s = _ONELINER.get(it.get("title"))
        if s:
            it["aiSummary"] = s


def ai_oneliners(items):
    """items: 뉴스·리포트 dict 목록(title, summary/body, kind). 캐시에 없는 것만 Gemini 1회 호출로 한 줄씩 만든다.
    제공된 제목·본문 발췌에 있는 내용만 쓰도록 하며, 실패해도 예외를 올리지 않는다."""
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        return
    with _ONELINER_LOCK:
        todo = [it for it in items if it.get("title") and it["title"] not in _ONELINER][:12]
        if not todo:
            return
        if time.time() < _AI_CACHE["fail_until"]:
            return
        from google import genai

        payload = {str(i): {"구분": it.get("kind") or "뉴스", "제목": it["title"],
                            "본문 발췌": (it.get("body") or it.get("summary") or "")[:1200] or "없음"}
                   for i, it in enumerate(todo)}
        prompt = (
            "코스닥 상장사 IR 담당자가 경영진에게 보고하는 '업계 언론 보도 및 증권사 보고서 발간 동향'에 쓸 기사별 한 줄 요약을 작성하세요.\n"
            "규칙: 각 항목을 한국어 한 문장(60자 안팎, 최대 90자)으로 요약. 제공된 제목과 본문 발췌에 있는 내용만 사용하고, "
            "없는 사실(수치·전망·투자의견·목표가·원인)은 추측해 쓰지 않음. 제목을 그대로 반복하지 말고 핵심 내용·시사점을 압축. "
            "문체는 기존 IR 보고서 톤의 개조식으로, 문장을 '~함', '~했음', '~분석됨', '~로 보임', '~로 사료됨', '~전망됨', '~언급함'처럼 끝맺음 "
            "('~습니다', '~입니다', '~이다' 금지). 단정하기 어려운 해석은 '~로 보임/~로 사료됨'으로 표현. "
            "본문 발췌가 없으면 제목에서 읽히는 내용만 짧게 정리.\n"
            '반드시 JSON 한 개로만 답하세요: {"0": "요약", "1": "요약"} (키는 입력의 번호, 값 안의 큰따옴표는 \\" 로 이스케이프)\n\n'
            + json.dumps(payload, ensure_ascii=False)
        )
        try:
            try:
                client = genai.Client(api_key=key, http_options={"timeout": int(os.environ.get("AI_TIMEOUT_MS") or 35000)})
            except Exception:  # noqa: BLE001
                client = genai.Client(api_key=key)
            resp = _gemini_generate(client, prompt)
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (resp.text or "").strip())
            try:
                d = json.loads(text)
            except Exception:  # noqa: BLE001
                d = {k: v for k, v in re.findall(r'"(\d+)"\s*:\s*"(.*?)"\s*(?:,|\})', text, re.S)}
            for i, it in enumerate(todo):
                v = str(d.get(str(i), "")).strip().replace('\\"', '"')
                if v:
                    _ONELINER[it["title"]] = v[:120]
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            print(f"[경고] 기사별 한 줄 요약 실패: {msg[:160]}")
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                _AI_CACHE["fail_until"], _AI_CACHE["fail_why"] = time.time() + AI_COOLDOWN, "한도 초과"


# ---------- 분석 문구 / HTML / 메일 ----------
def analysis_block(data):
    """숫자 기반 자동 문구 (AI 요약을 쓰지 않을 때). 해석·전망 없이 수집된 값만 나열."""
    st, inv, m = data["stock"], data["stock"].get("investor"), data["macroIndices"]

    def g(k, f="ratio"):
        return (m.get(k) or {}).get(f, "-")

    ms = st.get("marketStatus") or ""
    label = "현재가" if "장중" in ms else ("금일 종가" if "금일" in ms else "전 거래일 종가")
    internal = f"당사 {label} {st['price']}({st['ratio']}), 거래량 {st['volume']}를 기록함."
    if inv:
        internal += f" 최근 거래일 순매수는 외국인 {inv['foreign']}, 기관 {inv['organ']}, 개인 {inv['personal']}임."
    first = (data.get("companyNews") or [{}])[0].get("title")
    internal += f' [관련 뉴스 "{first}"]' if first else " 최근 관련 기사 없음."
    dl = st.get("disclosures") or []
    if dl:
        internal += f' [관련 공시 "{dl[0].get("title", "")}"]'
    fx = m.get("usdKrw") or {}
    return {
        "internal": internal,
        "supply": f"코스닥 제약(KQ26) {g('kq26')}, KRX 헬스케어 {g('krxHc')}, 미국 전일 장 기준 나스닥 바이오(NBI) {g('nbi')}였음.",
        "macro": f"코스피 {g('kospi')}, 코스닥 {g('kosdaq')}였음."
        + (f" 원/달러 {fx.get('value')}원(전일 대비 {fx.get('change')})." if fx.get("value") else "")
        + (f' [관련 뉴스 "{data["marketNews"][0]["title"]}"]' if data.get("marketNews") else ""),
    }


# ── 종목별 주가·수급 표 (녹십자 계열) ─────────────────────────────
PEERS_DEFAULT = "녹십자홀딩스:005250,녹십자:006280,녹십자웰빙:234690,녹십자엠에스:142280,지씨지놈:340450,GC메디아이:032620"


def peer_list():
    """.env 의 PEER_STOCKS(이름:코드,이름:코드 ...)로 바꿀 수 있다. 지씨셀(144510)은 항상 맨 위 별도 행."""
    raw = os.environ.get("PEER_STOCKS") or PEERS_DEFAULT
    out = []
    for part in raw.split(","):
        if ":" in part:
            n, c = part.rsplit(":", 1)
            if n.strip() and c.strip().isdigit():
                out.append((n.strip(), c.strip()))
    return out


def peer_row(kw, now, name, code):
    ymd = now.strftime("%Y%m%d")
    q = price_block(kw, now, code)
    row = {"name": name, "code": code, "price": q["price"], "ratio": q["ratio"], "volume": q["volume"]}
    try:  # 수급 조회가 실패해도 시세 행은 보여준다
        inv = investor_block(investor_rows(kw, ymd, code))
        row["investor"] = {k: inv[k] for k in ("foreign", "organ", "personal")}
    except Exception as e:  # noqa: BLE001
        print(f"[경고] {name} 수급 실패: {e}", file=sys.stderr)
    return row


def peer_table(kw, now, warnings=None):
    """종목별로 따로 실패 처리: 한 종목이 실패하면 그 행만 '-' 로 남긴다."""
    rows = []
    for name, code in peer_list():
        try:
            rows.append(peer_row(kw, now, name, code))
        except Exception as e:  # noqa: BLE001
            print(f"[경고] {name}({code}) 조회 실패: {e}", file=sys.stderr)
            if warnings is not None:
                warnings.append(f"{name}({code}) 조회 실패: {str(e)[:100]}")
            rows.append({"name": name, "code": code, "price": "-", "ratio": "-", "volume": "-"})
    return rows


def collect_market(kw, now):
    """시세·수급·지수를 새로 수집. kw=None 이면 키움 항목은 건너뛰고(시세 '-'), 나머지는 계속 만든다.
    kw 가 있는데 시세 조회가 실패하면 예외를 던진다 -> 호출부가 토큰을 다시 받아 재시도."""
    ymd = now.strftime("%Y%m%d")
    # 키움을 쓰지 않는 조회는 별도 스레드에서 동시에 시작 (키움은 요청 제한 때문에 순서대로)
    pool = ThreadPoolExecutor(max_workers=5)
    side = {
        "dart": pool.submit(safe, lambda: dart_disclosures(now), None, "DART 공시"),
        "nbi": pool.submit(safe, nbi_index, None, "NBI"),
        "xbi": pool.submit(safe, xbi_index, None, "XBI"),
        "us10y": pool.submit(safe, us10y, None, "미국 10년물"),
        "usdKrw": pool.submit(safe, usd_krw, None, "원/달러"),
    }
    st = price_block(kw, now) if kw is not None else {
        "price": "-", "ratio": "-", "volume": "-", "marketStatus": "시세 조회 실패"}
    rows = safe(lambda: investor_rows(kw, ymd), None, "수급(ka10059)") if kw is not None else None
    inv = safe(lambda: investor_block(rows), None, "수급 집계") if rows else None
    if inv:
        st["investor"] = inv
    st["disclosures"] = side["dart"].result()

    macro = {
        "nbi": side["nbi"].result(),
        "xbi": side["xbi"].result(),
        "us10y": side["us10y"].result(),
        "kq26": safe(lambda: kq26_quote(kw), None, "코스닥 제약(KQ26)"),
        "krxHc": safe(lambda: krx_healthcare_quote(kw), None, "KRX 헬스케어"),
        "kospi": safe(lambda: sector_index(kw, "0", "001"), None, "코스피") if kw is not None else None,
        "kosdaq": safe(lambda: sector_index(kw, "1", "101"), None, "코스닥") if kw is not None else None,
        "usdKrw": side["usdKrw"].result(),
    }
    pool.shutdown(wait=False)
    day = rows[0]["dt"] if rows else ymd
    return {
        "tradingDate": f"{day[:4]}-{day[4:6]}-{day[6:]}",
        "stock": st,
        "macroIndices": {k: v for k, v in macro.items() if v},
    }
