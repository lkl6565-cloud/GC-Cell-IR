"""지씨셀 IR 대시보드 서버 (FastAPI)

- 시세·수급·지수: 키움증권 REST API (market_data.py)  / NBI·환율: Yahoo, KQ26 대체: Investing.com
- 뉴스: 지씨셀 = 네이버 API HUB('지씨셀'+'아티바'), NBI = Yahoo → Investing.com → Google (news_sources.py)
- 한 항목이 실패해도 전체 새로고침이 죽지 않고, 실패 사유는 응답의 "warnings" 에 담깁니다.
"""
import base64
import hmac
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

import market_data as md
import news_sources as ns
import law_sources as ls
import kiwoom_proxy as kp
from starlette.concurrency import run_in_threadpool

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env", override=True)

KST = timezone(timedelta(hours=9))  # 서버 시간대와 무관하게 한국시간 기준
app = FastAPI()

# ---------------------------------------------------------------------------
# 접근 보호 (선택): .env 에 DASHBOARD_PASSWORD(12자 이상)를 넣으면 모든 요청에 로그인이 필요합니다.
# 주의: http:// 로 접속하면 비밀번호가 평문으로 오갑니다. Nginx + SSL(https) 뒤에서 쓰세요.
# ---------------------------------------------------------------------------
DASH_USER = os.getenv("DASHBOARD_USER", "admin")
DASH_PASS = os.getenv("DASHBOARD_PASSWORD", "")
if len(DASH_PASS) < 12:
    DASH_PASS = ""
    print("[경고] DASHBOARD_PASSWORD(12자 이상)가 없어 로그인 없이 공개됩니다. .env 에 설정하세요.")


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if not DASH_PASS:
        return await call_next(request)
    h = request.headers.get("authorization", "")
    if h.lower().startswith("basic "):
        try:
            u, _, p = base64.b64decode(h[6:].strip()).decode("utf-8").partition(":")
            if hmac.compare_digest(u.encode(), DASH_USER.encode()) and hmac.compare_digest(p.encode(), DASH_PASS.encode()):
                return await call_next(request)
        except Exception:  # noqa: BLE001
            pass
    return Response("인증이 필요합니다", status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="gccell", charset="UTF-8"'})


# ---------------------------------------------------------------------------
# 키움 연결: 토큰은 한 번 받아 재사용, 만료/오류면 새로 받아 1회 재시도, 종료 시 폐기
# ---------------------------------------------------------------------------
_kw = None
_kw_lock = threading.Lock()


def _kiwoom():
    global _kw
    with _kw_lock:
        if _kw is None:
            appkey, secret = os.getenv("KIWOOM_APPKEY", "").strip(), os.getenv("KIWOOM_SECRETKEY", "").strip()
            if not appkey or not secret:
                raise RuntimeError("KIWOOM_APPKEY / KIWOOM_SECRETKEY 미설정 (.env 확인)")
            kw = md.Kiwoom(appkey, secret, mock=os.getenv("KIWOOM_MOCK") == "1")
            kw.login()
            _kw = kw
        return _kw


def _reset_kiwoom():
    global _kw
    with _kw_lock:
        old, _kw = _kw, None
    if old is not None:
        old.revoke()


def _market(now, warnings):
    for attempt in (1, 2):
        try:
            return md.collect_market(_kiwoom(), now)
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 키움 조회 실패({attempt}/2): {e}")
            warnings.append(f"키움 조회 실패: {str(e)[:160]}")
            _reset_kiwoom()
    return md.collect_market(None, now)  # 키움 없이 NBI·KQ26(Investing)·환율만이라도 채운다


def _safe(fn, default, label, warnings):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        print(f"[경고] {label} 실패: {e}")
        warnings.append(f"{label} 실패: {str(e)[:160]}")
        return default


# 종목별 표는 호출 수가 많아 따로 캐시한다 (장중 60초 / 그 외 5분). 전 종목이 성공한 결과만 저장.
_peer_cache = {"ts": 0.0, "rows": None}
PEER_TTL = 300
PEER_TTL_LIVE = 60


def _peers(now, warnings):
    hm = now.hour * 60 + now.minute
    ttl = PEER_TTL_LIVE if md.MARKET_OPEN <= hm < md.MARKET_CLOSE else PEER_TTL
    if _peer_cache["rows"] and time.time() - _peer_cache["ts"] < ttl:
        return _peer_cache["rows"]
    rows = md.peer_table(_kiwoom(), now, warnings)
    if rows and all(r.get("price") not in (None, "-") for r in rows):
        _peer_cache["ts"], _peer_cache["rows"] = time.time(), rows
    return rows


def build_payload():
    """시세·뉴스를 새로 수집한다. 한 항목이 실패해도 나머지는 계속 만든다."""
    now = datetime.now(KST)
    warnings = []

    # 뉴스(네이버·구글)는 키움 조회와 동시에 진행. 지씨셀 뉴스와 NBI 뉴스는 따로 가져오고, NBI 쪽에서 겹치는 기사는 제거
    def _news_pair():
        cn = _safe(ns.company_news, [], "지씨셀 뉴스", warnings)
        nb = _safe(lambda: ns.nbi_news(3, exclude=cn), [], "NBI 뉴스", warnings)
        extra = _safe(lambda: ns.bio_keyword_news(3, exclude=cn + nb), [], "업계 키워드 뉴스", warnings)
        return cn, (extra + nb)[:5]  # 당일 키워드 기사(세포치료제·CAR-T·NK세포·CDMO)를 앞에

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_news = pool.submit(_news_pair)
        f_mkt_news = pool.submit(_safe, ns.market_news, [], "시황 뉴스", warnings)
        f_us_news = pool.submit(_safe, ns.us_market_news, [], "뉴욕증시 시황 뉴스", warnings)
        f_broker = pool.submit(_safe, lambda: ns.broker_reports(5), [], "증권사 리포트", warnings)
        # 키움(시세·지수 → 종목별 표)은 요청 제한 때문에 이 스레드에서 순서대로
        market = _market(now, warnings)
        peers = _safe(lambda: _peers(now, warnings), [], "종목별 주가·수급", warnings)
        company_news, nbi_news = f_news.result()
        market_news, us_market_news = f_mkt_news.result(), f_us_news.result()
        broker_reports = f_broker.result()

    data = {
        "updatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
        "tradingDate": market["tradingDate"],
        "screenTitle": f"지씨셀 IR 일일보고 [{now.strftime('%Y-%m-%d')}]",
        "stock": market["stock"],
        "companyNews": company_news,
        "nbiNews": nbi_news,
        "marketNews": market_news,
        "usMarketNews": us_market_news,
        "brokerReports": broker_reports,
        "peerTable": peers,
        "macroIndices": market["macroIndices"],
    }
    # AI 요약은 화면을 기다리게 하지 않도록 백그라운드에서 만든다.
    # 우선 숫자 기반 자동 문구로 응답하고, AI 가 끝나면 캐시 데이터의 analysis 를 교체 → 화면이 잠시 뒤 다시 불러감
    data["analysis"] = {**md.analysis_block(data), "is_ai": False, "ai_pending": True}
    data["warnings"] = warnings
    _safe(lambda: ns.add_press_names((company_news or []) + (nbi_news or [])), None, "언론사명", warnings)
    _start_ai(data)
    _start_oneliners(data)
    return data


def _oneliner_items(data):
    out = []
    for key, kind in (("companyNews", "뉴스"), ("nbiNews", "뉴스"), ("brokerReports", "증권사 리포트")):
        for it in (data.get(key) or [])[:3]:
            it["kind"] = kind
            out.append(it)
    return out


def _start_oneliners(data):
    """뉴스·증권사 리포트 기사별 한 줄 요약(Gemini). 캐시분은 즉시 붙이고, 나머지는 백그라운드에서 만들어 붙인다."""
    items = _oneliner_items(data)
    md.apply_oneliners(items)
    if all(it.get("aiSummary") for it in items):
        return

    def run():
        try:
            md.ai_oneliners(items)
            md.apply_oneliners(items)
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 기사별 요약 스레드 실패: {e}")

    threading.Thread(target=run, daemon=True).start()


_ai_running = threading.Lock()


def _start_ai(data):
    if not _ai_running.acquire(blocking=False):  # 이미 요약 중이면 그 결과를 기다림 (중복 호출 방지)
        data["analysis"]["ai_pending"] = False
        return

    def run():
        t0 = time.time()
        try:
            ai = md.ai_analysis(data)
            if ai:
                data["analysis"] = {**ai, "is_ai": True, "ai_pending": False}
                print(f"AI 요약 완료 ({time.time() - t0:.1f}초)")
            else:
                data["analysis"]["ai_pending"] = False
        except Exception as e:  # noqa: BLE001
            msg = f"AI 요약 실패({time.time() - t0:.1f}초): {str(e)[:160]}"
            print(f"[경고] {msg}")
            data["warnings"].append(msg)
            data["analysis"]["ai_pending"] = False
        finally:
            _ai_running.release()

    threading.Thread(target=run, daemon=True).start()


# 방문할 때마다 외부 API 를 부르지 않도록 짧게 캐시
_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None}
DATA_TTL = 60       # /data.json: 60초 이내 재요청은 캐시
MIN_INTERVAL = 10   # 새로고침 버튼: 10초 이내 연속 클릭은 캐시


def get_payload(force=False):
    with _lock:
        age = time.time() - _cache["ts"]
        if _cache["data"] is not None and age < (MIN_INTERVAL if force else DATA_TTL):
            return _cache["data"]
        data = build_payload()
        _cache["ts"], _cache["data"] = time.time(), data
        return data


@app.get("/api/stock")
def api_stock():
    return JSONResponse(content=get_payload()["stock"])


@app.get("/api/news")
def api_news():
    try:
        return JSONResponse(content=ns.company_news())
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:200]}, status_code=502)


@app.get("/api/nbi-news")
def api_nbi_news():
    try:
        return JSONResponse(content=ns.nbi_news(3, exclude=_safe(ns.company_news, [], "지씨셀 뉴스", [])))
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:200]}, status_code=502)


@app.get("/api/refresh")
@app.post("/api/refresh")
def api_refresh():
    return JSONResponse(content=get_payload(force=True))


@app.get("/api/analysis")
def api_analysis():
    """AI 요약 대기용: 새로 수집하지 않고 현재 캐시의 요약 상태만 돌려준다 (폴링이 전체 새로고침을 유발하지 않도록)."""
    d = _cache["data"] or {}
    return JSONResponse(content={
        "updatedAt": d.get("updatedAt"),
        "analysis": d.get("analysis"),
        "warnings": d.get("warnings", []),
        "aiModel": md._AI_CACHE.get("model"),
        "aiLastError": md._AI_CACHE.get("last_error"),
    })


@app.get("/api/broker-debug")
def api_broker_debug(q: str = "", w: int = 700):
    return JSONResponse(content=ns.broker_debug(q, min(w, 3000)))


@app.get("/api/broker-debug2")
def api_broker_debug2():
    return JSONResponse(content=ns.broker_debug2())


@app.get("/data.json")
def api_data():
    return JSONResponse(content=get_payload(force=False))


# ---------------------------------------------------------------------------
# 법령 조회 (국가법령정보센터 Open API, LAW_OC 필요)
# ---------------------------------------------------------------------------
@app.get("/api/law/presets")
def api_law_presets():
    return JSONResponse(content=ls.PRESETS)


@app.get("/api/law/search")
def api_law_search(q: str, target: str = "law"):
    try:
        return JSONResponse(content=ls.search(q, "admrul" if target == "admrul" else "law"))
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:200]}, status_code=502)


@app.get("/api/law/article")
def api_law_article(law: str = "", jo: str = "", keyword: str = "", target: str = "", id: str = ""):
    try:
        return JSONResponse(content=ls.article(law, jo=jo or None, target=target or None,
                                               id_=id or None, keyword=keyword or None))
    except (LookupError, ValueError) as e:
        return JSONResponse(content={"error": str(e)}, status_code=404)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:200]}, status_code=502)


# ---------------------------------------------------------------------------
# 키움 조회 전용 중계 (주문·계좌 차단, kiwoom_proxy.py / kiwoom_api.md 참고)
# ---------------------------------------------------------------------------
@app.post("/api/kiwoom")
async def api_kiwoom(request: Request):
    if not kp.check_token(request.headers.get("x-proxy-token")):
        return JSONResponse(content={"error": "X-Proxy-Token 불일치"}, status_code=403)
    try:
        p = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse(content={"error": "JSON 본문 필요"}, status_code=400)
    try:
        res = await run_in_threadpool(
            kp.call, _kiwoom, _reset_kiwoom, str(p.get("group", "dostk")), str(p.get("category", "")),
            str(p.get("api_id", "")), p.get("body") or {}, str(p.get("cont_yn", "N")), str(p.get("next_key", "")))
        return JSONResponse(content=res)
    except ValueError as e:
        return JSONResponse(content={"error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:300]}, status_code=502)


# ---------------------------------------------------------------------------
# 네이버 뉴스 검색 중계 (조회 전용, 60초 캐시, 초당 2건 제한)
# ---------------------------------------------------------------------------
_naver_cache = {}
_naver_lock = threading.Lock()
_naver_last = [0.0]


@app.get("/api/naver/news")
def api_naver_news(q: str, display: int = 10, sort: str = "date"):
    q = (q or "").strip()[:100]
    if not q:
        return JSONResponse(content={"error": "q(검색어) 필요"}, status_code=400)
    display = max(1, min(int(display), 100))
    sort = "sim" if sort == "sim" else "date"
    key = (q, display, sort)
    with _naver_lock:
        hit = _naver_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return JSONResponse(content=hit[1])
        wait = _naver_last[0] + 0.5 - time.time()
        if wait > 0:
            time.sleep(wait)
        _naver_last[0] = time.time()
    try:
        items = ns.naver_search(q, display, sort)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(content={"error": str(e)[:200]}, status_code=502)
    res = {"query": q, "sort": sort, "count": len(items), "items": items}
    with _naver_lock:
        if len(_naver_cache) > 200:
            _naver_cache.clear()
        _naver_cache[key] = (time.time(), res)
    return JSONResponse(content=res)


@app.get("/law")
@app.get("/law.html")
def law_page():
    return FileResponse(BASE_DIR / "law.html")


@app.get("/healthz")
def healthz():
    return JSONResponse(content={"ok": True})


# 폴더 전체를 공개하던 StaticFiles(directory=".") 는 제거했습니다 (.env, serve.py 가 내려받아질 수 있었음).
# 화면 파일 하나만 명시적으로 제공합니다.
@app.get("/")
@app.get("/index.html")
def index():
    # 배포 직후에도 예전 화면이 브라우저 캐시로 뜨지 않도록 매번 새로 받게 한다
    return FileResponse(BASE_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.on_event("shutdown")
def _shutdown():
    _reset_kiwoom()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("serve:app", host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")), reload=False)
