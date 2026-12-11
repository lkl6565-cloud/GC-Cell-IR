"""뉴스 수집 모듈 (FastAPI 와 무관한 순수 함수 모음)

- 지씨셀 뉴스 : 네이버 API HUB('지씨셀' + '아티바') -> 실패 시 구글 뉴스 RSS
- NBI 뉴스    : 국문 기사(네이버 API HUB -> 구글 뉴스 RSS), 나스닥 바이오 시황 > NBI 대형주 순
- 마감시황  : 국내(코스피·코스닥 마감), 미국(뉴욕증시 마감) 각 1건씩 뉴스 카드 맨 아래에 붙인다
- 두 목록은 서로 완전히 독립적으로 가져오고, NBI 목록에서 지씨셀 기사와 겹치는 항목은 제거한다.
- 날짜는 항상 'YYYY-MM-DD'(한국시간) 문자열로 통일한다 (index.html 의 날짜 변환과 호환).
"""
import calendar
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote, urljoin, urlparse

import requests

KST = timezone(timedelta(hours=9))
_MIN_DT = datetime.min.replace(tzinfo=KST)


def _entry(dt, title, publisher, link):
    return dt, {
        "date": dt.strftime("%Y-%m-%d") if dt else "",
        "title": title,
        "publisher": publisher,
        "linkUrl": link,
    }


def _newest(pairs):
    return sorted(pairs, key=lambda x: x[0] or _MIN_DT, reverse=True)


def _http_ok(link):
    return urlparse(link or "").scheme in ("http", "https")


def _plain(fragment):
    fragment = re.sub(r"<!--.*?-->", "", fragment, flags=re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _norm_title(t):
    return re.sub(r"^\[[^\]]+\]\s*", "", t or "").lower().strip()


# ---------- 구글 뉴스 RSS (표준 라이브러리만 사용) ----------
def google_news(query, limit=3, days=2):
    url = f"https://news.google.com/rss/search?q={quote(f'{query} when:{days}d')}&hl=ko&gl=KR&ceid=KR:ko"
    r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        title, link = (it.findtext("title") or "").strip(), (it.findtext("link") or "").strip()
        publisher = (it.findtext("source") or "Google News").strip()
        if title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3]
        try:
            dt = parsedate_to_datetime(it.findtext("pubDate")).astimezone(KST)
        except Exception:  # noqa: BLE001
            dt = None
        if title and _http_ok(link):
            out.append(_entry(dt, title, publisher, link))
    return [x[1] for x in _newest(out)[:limit]]


# ---------- 네이버 API HUB (지씨셀 뉴스) ----------
COMPANY_QUERIES = ["지씨셀", "GC셀", "아티바", "Artiva", "gccell", "144510", "녹십자"]
_COMPANY_KEYS = ("지씨셀", "gc셀", "gccell", "gc cell", "아티바", "artiva", "144510", "녹십자")


def _is_company(title):
    """제목에 지씨셀 관련 키워드가 있는지 (대소문자 무시). 여러 회사를 묶은 '외' 기사 등을 걸러낸다."""
    t = (title or "").lower()
    return any(k in t for k in _COMPANY_KEYS)


def naver_news(queries, limit=3, keep=None):
    kid = os.getenv("X-NCP-APIGW-API-KEY-ID") or os.getenv("NAVER_CLIENT_ID")
    key = os.getenv("X-NCP-APIGW-API-KEY") or os.getenv("NAVER_CLIENT_SECRET")
    if not kid or not key:
        raise RuntimeError("네이버 API HUB 키 미설정 (.env 의 X-NCP-APIGW-API-KEY-ID / X-NCP-APIGW-API-KEY)")
    out, seen = [], set()
    for q in queries:
        r = requests.get(
            "https://naverapihub.apigw.ntruss.com/search/v1/news",
            headers={"X-NCP-APIGW-API-KEY-ID": kid.strip(), "X-NCP-APIGW-API-KEY": key.strip()},
            params={"query": q, "display": 10, "start": 1, "sort": "date", "format": "json"},
            timeout=8,
        )
        if r.status_code != 200:
            raise RuntimeError(f"네이버 뉴스 API 실패(HTTP {r.status_code}): {r.text[:120]}")
        for it in r.json().get("items", []):
            title = unescape(re.sub(r"<[^>]+>", "", it.get("title", ""))).strip()
            link = it.get("link") or it.get("originallink") or ""
            if not title or title in seen or not _http_ok(link):
                continue
            if keep and not keep(title):
                continue
            seen.add(title)
            try:  # 네이버 pubDate 는 'Thu, 05 Nov 2026 14:00:00 +0900' 형식
                dt = parsedate_to_datetime(it["pubDate"]).astimezone(KST)
            except Exception:  # noqa: BLE001
                dt = None
            host = urlparse(it.get("originallink") or link).netloc.removeprefix("www.")
            e = _entry(dt, title, host or "네이버뉴스", link)
            e[1]["summary"] = unescape(re.sub(r"<[^>]+>", "", it.get("description", ""))).strip()  # 본문 요약용 (네이버 검색 결과 발췌)
            out.append(e)
    return [x[1] for x in _newest(out)[:limit]]


def naver_search(query, display=10, sort="date"):
    """네이버 뉴스 검색 원본 결과 (필터 없음). 대화·분석용 중계(/api/naver/news)에서 사용."""
    kid = os.getenv("X-NCP-APIGW-API-KEY-ID") or os.getenv("NAVER_CLIENT_ID")
    key = os.getenv("X-NCP-APIGW-API-KEY") or os.getenv("NAVER_CLIENT_SECRET")
    if not kid or not key:
        raise RuntimeError("네이버 API HUB 키 미설정")
    r = requests.get(
        "https://naverapihub.apigw.ntruss.com/search/v1/news",
        headers={"X-NCP-APIGW-API-KEY-ID": kid.strip(), "X-NCP-APIGW-API-KEY": key.strip()},
        params={"query": query, "display": display, "start": 1, "sort": sort, "format": "json"},
        timeout=8,
    )
    if r.status_code != 200:
        raise RuntimeError(f"네이버 뉴스 API 실패(HTTP {r.status_code})")
    out = []
    for it in r.json().get("items", []):
        try:
            dt = parsedate_to_datetime(it["pubDate"]).astimezone(KST).strftime("%Y-%m-%d %H:%M")
        except Exception:  # noqa: BLE001
            dt = ""
        orig = it.get("originallink") or ""
        out.append({
            "date": dt,
            "title": unescape(re.sub(r"<[^>]+>", "", it.get("title", ""))).strip(),
            "summary": unescape(re.sub(r"<[^>]+>", "", it.get("description", ""))).strip(),
            "publisher": urlparse(orig or it.get("link", "")).netloc.removeprefix("www."),
            "link": it.get("link", ""),
            "originallink": orig,
        })
    return out


def company_news(limit=3):
    """지씨셀 뉴스: 지씨셀·GC셀·아티바·Artiva·gccell·144510·녹십자 키워드, 제목에 키워드가 있는 기사만.
    네이버 실패 시 구글. 키워드가 제목에 든 기사가 하나도 없으면 필터 없이 검색 결과를 그대로 쓴다."""
    try:
        items = naver_news(COMPANY_QUERIES, limit, keep=_is_company)
        if items:
            return items
        items = naver_news(COMPANY_QUERIES[:3], limit)
        if items:
            return items
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 네이버 뉴스 실패 -> 구글 뉴스로 대체: {e}")
    g = google_news(" OR ".join(COMPANY_QUERIES), limit * 4)
    return [x for x in g if _is_company(x.get("title"))][:limit] or g[:limit]


_KR_CLOSE = re.compile(r"(코스피|코스닥).*마감|마감.*(코스피|코스닥)|마감\s?시황")
_US_CLOSE = re.compile(r"뉴욕\s?증시|뉴욕\s?마감|(美|미국)\s?증시.*마감|다우.*나스닥|나스닥.*다우|S&P\s?500.*(마감|상승|하락)")
_US_EXCLUDE = re.compile(r"코스피|코스닥|삼성|하이닉스|국내|국장|원·달러|원/달러")


def market_news(limit=3):
    """국내 마감시황: '코스피 마감' / '코스닥 마감' 기사 (제목에 코스피·코스닥+마감). 네이버 실패 시 구글 뉴스."""
    try:
        items = naver_news(["코스닥 마감", "코스피 마감", "마감시황"], limit, keep=lambda t: bool(_KR_CLOSE.search(t)))
        if items:
            return items
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 네이버 시황 뉴스 실패 -> 구글 뉴스로 대체: {e}")
    g = google_news("코스피 코스닥 마감 시황", limit * 3, 2)
    return [x for x in g if _KR_CLOSE.search(x["title"])][:limit] or g[:limit]


def _is_us_close(title):
    return bool(_US_CLOSE.search(title or "")) and not _US_EXCLUDE.search(title or "")


def us_market_news(limit=3):
    """뉴욕증시 마감시황 국문 기사 (제목에 뉴욕증시·나스닥·다우 등 + 마감·상승·하락). 네이버 실패 시 구글 뉴스."""
    try:
        items = naver_news(["뉴욕증시 마감", "뉴욕증시", "美증시 마감"], limit, keep=_is_us_close)
        if items:
            return items
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 네이버 뉴욕증시 뉴스 실패 -> 구글 뉴스로 대체: {e}")
    g = google_news("뉴욕증시 마감", limit * 3, 2)
    return [x for x in g if _is_us_close(x["title"])][:limit]


# ---------- Yahoo Finance (yfinance) ----------
NBI_YAHOO_SYMBOLS = "^NBI,IBB,IBBQ,AMGN,GILD,VRTX,REGN"  # 앞 3개: 지수·ETF, 나머지: 대형 구성종목


def _yahoo_item(raw):
    """yfinance 뉴스 1건. 신형식(content 중첩)과 구형식(title/link/publisher) 모두 처리."""
    if raw.get("ad"):
        return None
    c = raw.get("content") if isinstance(raw.get("content"), dict) else raw
    title = (c.get("title") or "").strip()
    if not title:
        return None
    prov = c.get("provider")
    publisher = prov.get("displayName") if isinstance(prov, dict) else c.get("publisher")
    link = ""
    for k in ("canonicalUrl", "clickThroughUrl"):
        u = c.get(k)
        if isinstance(u, dict) and u.get("url"):
            link = u["url"]
            break
    link = link or c.get("link") or ""
    if not _http_ok(link):
        return None
    dt = None
    try:
        if c.get("pubDate"):
            dt = datetime.fromisoformat(str(c["pubDate"]).replace("Z", "+00:00")).astimezone(KST)
        elif c.get("providerPublishTime"):
            dt = datetime.fromtimestamp(int(c["providerPublishTime"]), KST)
    except (ValueError, OSError):
        dt = None
    return _entry(dt, title, publisher or "Yahoo Finance", link)


def yahoo_news(limit=3):
    import yfinance as yf  # 미설치면 ImportError -> 다음 출처로 넘어감

    symbols = [s.strip() for s in (os.getenv("NBI_NEWS_SYMBOLS") or NBI_YAHOO_SYMBOLS).split(",") if s.strip()]
    broad, named, seen = [], {}, set()
    for i, sym in enumerate(symbols):
        try:
            raw = yf.Ticker(sym).news or []
        except Exception as e:  # noqa: BLE001
            print(f"[경고] Yahoo 뉴스({sym}) 실패: {e}")
            continue
        time.sleep(0.2)
        for r in raw:
            x = _yahoo_item(r)
            if not x or x[1]["linkUrl"] in seen:
                continue
            seen.add(x[1]["linkUrl"])
            if i < 3:
                broad.append(x)
            else:
                named.setdefault(sym, []).append((x[0], {**x[1], "title": f"[{sym}] {x[1]['title']}"}))
    chosen = _newest(broad)[:limit]
    if len(chosen) < limit:
        firsts = [_newest(v)[0] for v in named.values() if v]
        rest = [y for v in named.values() for y in _newest(v)[1:]]
        for pool in (firsts, rest):
            for x in _newest(pool):
                if len(chosen) < limit:
                    chosen.append(x)
    return [it for _, it in _newest(chosen)[:limit]]


# ---------- Investing.com 뉴스 ----------
INVESTING_HOSTS = ("www.investing.com", "uk.investing.com")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/126.0.0.0 Safari/537.36")
_DATE_RE = re.compile(
    r"(\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}|[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}|\d+\s+(?:minute|hour|day)s?\s+ago)"
)
_ARTICLE_RE = re.compile(r"/news/[^/]+/.+-\d{5,}$")


def _inv_date(text, now):
    for fmt in ("%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=KST)
        except ValueError:
            pass
    m = re.match(r"(\d+)\s+(minute|hour|day)s?\s+ago", text)
    if m:
        n = int(m.group(1))
        return now - {"minute": timedelta(minutes=n), "hour": timedelta(hours=n), "day": timedelta(days=n)}[m.group(2)]
    return None


def parse_investing_news(html, host="www.investing.com", now=None):
    now = now or datetime.now(KST)
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    anchors = [m for m in re.finditer(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)
               if _ARTICLE_RE.search(urlparse(m.group(1)).path)]
    out, seen = [], set()
    for i, m in enumerate(anchors):
        href, title = m.group(1), _plain(m.group(2))
        if len(title) < 12 or href in seen:
            continue
        seen.add(href)
        end = next((a.start() for a in anchors[i + 1:] if a.start() > m.end()), m.end() + 2500)
        dm = _DATE_RE.search(_plain(html[m.end():min(end, m.end() + 2500)]))
        out.append(_entry(_inv_date(dm.group(1), now) if dm else None, title, "Investing.com",
                          urljoin(f"https://{host}", href)))
    return out


def investing_news(limit=3):
    hosts = [os.getenv("INVESTING_HOST")] if os.getenv("INVESTING_HOST") else list(INVESTING_HOSTS)
    last = "알 수 없음"
    for host in hosts:
        try:
            r = requests.get(f"https://{host}/indices/nasdaq-biotechnology-news", timeout=12,
                             headers={"User-Agent": _UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"})
        except requests.RequestException as e:
            last = f"{host}: {e.__class__.__name__}"
            continue
        if r.status_code == 200 and len(r.text) > 5000:
            items = parse_investing_news(r.text, host)
            if items:
                return [x[1] for x in _newest(items)[:limit]]
            last = f"{host}: 기사 목록을 찾지 못함"
        else:
            last = f"{host}: HTTP {r.status_code}"
    raise RuntimeError(f"Investing.com 뉴스 실패 ({last})")


# ---------- NBI 국문 뉴스 (네이버 -> 구글, 한국어 기사) ----------
NBI_KO_QUERIES = ["나스닥 바이오", "미국 바이오주", "美 바이오", "바이오 ETF",
                  "암젠", "길리어드", "버텍스", "리제네론", "모더나"]
_NBI_MARKET = re.compile(r"NBI|IBB|XBI|미국\s?바이오|美\s?바이오|바이오\s?ETF", re.I)
_NASDAQ = re.compile(r"나스닥|NASDAQ", re.I)
_NBI_NAMES = re.compile(r"암젠|길리어드|버텍스|리제네론|모더나|바이오젠|알닐람|바이오엔테크|인스메드|일루미나|아스트라제네카")
_NBI_EVENT = re.compile(r"주가|증시|마감|상승|하락|급등|급락|인수|M&A|FDA|임상|승인|실적|매출|매각|매도|매수|가이던스|목표가")


def _nbi_tier(title):
    """1: 나스닥 바이오·미국 바이오 시황, 2: NBI 대형주 + 주가·인수·임상 등 이슈, 3: NBI 대형주 기타, 0: 제외.
    '암젠코리아' 같은 국내 법인 행사 기사는 제외한다."""
    t = title or ""
    if "코리아" in t:
        return 0
    if _NBI_MARKET.search(t) or (_NASDAQ.search(t) and "바이오" in t):
        return 1
    if _NBI_NAMES.search(t):
        return 2 if _NBI_EVENT.search(t) else 3
    return 0


def nbi_ko_news(limit=3):
    """NBI 관련 국문 기사: 시황 기사 우선, 대형주 기사는 회사당 1건씩. 네이버 실패 시 구글 뉴스(한국어)."""
    try:
        pool = naver_news(NBI_KO_QUERIES, 60, keep=lambda t: _nbi_tier(t) > 0)
    except Exception as e:  # noqa: BLE001
        print(f"[경고] NBI 국문 뉴스(네이버) 실패 -> 구글 뉴스로 대체: {e}")
        pool = []
        for q in NBI_KO_QUERIES:
            try:
                pool += [x for x in google_news(q, 10, 3) if _nbi_tier(x["title"]) > 0]
            except Exception as ge:  # noqa: BLE001
                print(f"[경고] 구글 뉴스({q}) 실패: {ge}")
    out, titles, names = [], set(), set()
    for tier in (1, 2, 3):
        cands = sorted((x for x in pool if _nbi_tier(x["title"]) == tier),
                       key=lambda x: x.get("date", ""), reverse=True)
        for x in cands:
            nt = _norm_title(x["title"])
            m = _NBI_NAMES.search(x["title"])
            if nt in titles or (tier > 1 and m and m.group(0) in names):
                continue
            titles.add(nt)
            if m:
                names.add(m.group(0))
            out.append(x)
            if len(out) >= limit:
                return out
    return out


# ---------- NBI 뉴스 (출처 체인 + 지씨셀 목록과 분리) ----------
def nbi_news(limit=3, exclude=None):
    """기본: 국문 기사(네이버 -> 구글). NBI_NEWS_ORDER 로 yahoo·investing(영문) 순서를 바꿀 수 있다.
    exclude(지씨셀 기사 목록)와 겹치는 기사는 제외한다."""
    ex_titles = {_norm_title(x.get("title")) for x in (exclude or [])}
    ex_links = {x.get("linkUrl") for x in (exclude or [])}
    sources = {
        "korean": ("국문(네이버/구글)", lambda: nbi_ko_news(limit + 3)),
        "yahoo": ("Yahoo Finance", lambda: yahoo_news(limit + 3)),
        "investing": ("Investing.com", lambda: investing_news(limit + 3)),
    }
    order = [x.strip() for x in (os.getenv("NBI_NEWS_ORDER") or "korean").split(",") if x.strip() in sources]
    if "korean" not in order:  # 예전 .env 설정(yahoo,investing,google)이 남아 있어도 국문 기사를 먼저 쓴다
        order.insert(0, "korean")
    out, titles = [], set()
    for key in order:
        label, fn = sources[key]
        try:
            items = fn()
        except Exception as e:  # noqa: BLE001
            print(f"[경고] NBI 뉴스({label}) 실패: {e}")
            continue
        for it in items:
            t = _norm_title(it["title"])
            if t in titles or t in ex_titles or it["linkUrl"] in ex_links:
                continue
            titles.add(t)
            if len(out) < limit:
                out.append(it)
        if len(out) >= limit:
            break
    return out


# ---------- 업계 키워드 당일 뉴스 (세포치료제·CAR-T·NK세포·CDMO) ----------
BIO_KEY_QUERIES = ["세포치료제", "CAR-T", "NK세포", "CDMO"]
_BIO_KEY_RE = re.compile(r"세포\s?치료|CAR[-\s]?T|카티|NK\s?세포|CDMO", re.I)


def bio_keyword_news(limit=3, exclude=None):
    """세포치료제·CAR-T·NK세포·CDMO 키워드가 제목에 있는 '오늘(KST) 날짜' 기사만. 당일 기사가 없으면 빈 목록."""
    today = datetime.now(KST).strftime("%Y-%m-%d")
    ex = {_norm_title(x.get("title")) for x in (exclude or [])}
    try:
        pool = naver_news(BIO_KEY_QUERIES, 40, keep=lambda t: bool(_BIO_KEY_RE.search(t)))
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 업계 키워드 뉴스 실패: {e}")
        return []
    out, seen = [], set()
    for x in pool:
        t = _norm_title(x["title"])
        head = re.split(r"[\s,·'\"‘’“”]+", t)[0]  # 같은 회사 소식의 중복 기사(첫 단어 동일)는 1건만
        if x.get("date") != today or t in ex or t in seen or head in seen:
            continue
        seen.update((t, head))
        out.append(x)
        if len(out) >= limit:
            break
    return out


# ---------- 언론사 국문명 (도메인 -> 사이트 이름, 홈페이지 og:site_name/<title> 에서 읽고 캐시) ----------
_PRESS_NAME = {}


def resolve_press(host):
    host = (host or "").strip().lower().removeprefix("www.")
    if not host or re.search(r"[가-힣]", host) or "." not in host:
        return host
    if host in _PRESS_NAME:
        return _PRESS_NAME[host]
    name = ""
    try:
        r = requests.get(f"https://{host}/", timeout=4, headers={"User-Agent": "Mozilla/5.0"})
        r.encoding = r.apparent_encoding or r.encoding
        t = r.text[:60000]
        m = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)', t, re.I) or \
            re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name', t, re.I)
        if m:
            name = unescape(m.group(1)).strip()
        else:
            m = re.search(r"<title[^>]*>([^<]+)", t, re.I)
            if m:
                name = re.split(r"\s[-|:·]\s|[-|:·]\s", unescape(m.group(1)).strip())[0].strip()
    except Exception as e:  # noqa: BLE001
        print(f"[경고] 언론사명 조회 실패({host}): {e}")
    if not re.search(r"[가-힣]", name) or len(name) > 20:
        name = ""
    _PRESS_NAME[host] = name
    return name


def add_press_names(items):
    """뉴스 항목에 pressKo(국문 언론사명)를 붙인다. 병렬·캐시, 실패하면 비워 둔다."""
    from concurrent.futures import ThreadPoolExecutor
    hosts = {it.get("publisher") for it in items if it.get("publisher")}
    with ThreadPoolExecutor(max_workers=6) as pool:
        names = dict(zip(hosts, pool.map(resolve_press, hosts)))
    for it in items:
        it["pressKo"] = names.get(it.get("publisher")) or ""


# ---------- 증권사 리포트 (네이버 증권 리서치 = FnGuide·각 증권사 공개 리포트) ----------
# 지씨셀 종목 리포트 + 제약·바이오 산업 리포트. 서버 렌더링 HTML 을 읽는다 (로그인 불필요).
# 사이트 개편으로 CSS 클래스 접두어가 바뀌어도 되도록 접미어(_title, _date ...)만 보고 찾는다.
BROKER_COMPANY_URL = "https://stock.naver.com/domestic/stock/144510/research"
BROKER_INDUSTRY_URL = "https://stock.naver.com/research/industry"
_INDUSTRY_TYPES = ("제약", "바이오", "헬스케어", "의료")
_INDUSTRY_TITLE_KEYS = ("제약", "바이오", "헬스케어", "신약", "세포치료", "CDMO")
_broker_cache = {"ts": 0.0, "items": None}
BROKER_TTL = 1800


def _cls(html_part, suffix):
    m = re.search(r'class="(?:[^"]*[_ ])?%s"[^>]*>(.*?)</(?:div|span|h\d)>' % re.escape(suffix), html_part, re.S)
    return unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""


def parse_research_list(html, base="https://stock.naver.com"):
    """네이버 리서치 목록 HTML -> [{date,title,press,analyst,summary,industry,linkUrl}]"""
    out = []
    for li in re.findall(r"<li>(.*?)</li>", html, re.S):
        href = re.search(r'href="([^"]*/research/(?:industry/)?\d+)"', li)
        title = _cls(li, "title")
        d = re.search(r"(\d{4})\.\s*(\d{2})\.\s*(\d{2})\.", li)
        if not (href and title and d):
            continue
        press = _cls(li, "broker") or _cls(li, "press")
        out.append({
            "date": f"{d.group(1)}-{d.group(2)}-{d.group(3)}",
            "title": title,
            "press": press,
            "analyst": _cls(li, "analyst"),
            "summary": _cls(li, "lead") or _cls(li, "leadtext"),
            "industry": _cls(li, "industry-type"),
            "linkUrl": urljoin(base, href.group(1)),
        })
    return out


def _fetch_html(url):
    r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"})
    r.raise_for_status()
    return r.text


BROKER_API = "https://m.stock.naver.com/api/research/{kind}?page={page}&pageSize={size}"
BROKER_CODE = "144510"


def _broker_rows(kind, page, size=100):
    """네이버 증권 리서치 JSON(모바일 API). 목록 화면은 JS로 그려져 HTML에는 없으므로 이 API를 쓴다."""
    r = requests.get(BROKER_API.format(kind=kind, page=page, size=size), timeout=12,
                     headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"})
    r.raise_for_status()
    d = r.json()
    return d if isinstance(d, list) else []


def _broker_item(x, kind):
    rid = x.get("researchId")
    return {
        "date": x.get("writeDate") or "",
        "title": x.get("title") or "",
        "press": x.get("brokerName") or "",
        "analyst": "",
        "summary": "",
        "industry": x.get("category") or "",
        "linkUrl": f"https://stock.naver.com/research/{kind}/{rid}" if rid else "",
        "kind": "종목" if kind == "company" else "산업",
    }


def broker_reports(limit=5, company_days=60, industry_days=7, max_pages=12):
    """증권사 리포트: 지씨셀 종목 리포트(최근 company_days일) + 제약·바이오 산업 리포트(최근 industry_days일), 최신순.
    네이버 리서치 JSON API 사용(종목 필터가 없어 전체 목록을 최신순으로 넘기며 지씨셀만 추림). 한쪽이 실패해도 다른 쪽은 돌려준다. 30분 캐시."""
    if _broker_cache["items"] is not None and time.time() - _broker_cache["ts"] < BROKER_TTL:
        return _broker_cache["items"][:limit]
    today = datetime.now(KST).date()

    def age(it):
        try:
            return (today - datetime.strptime(it["date"], "%Y-%m-%d").date()).days
        except ValueError:
            return 9999

    items, errors = [], []
    try:  # 종목: 최신순 목록을 company_days 보다 오래된 날짜가 나올 때까지(최대 max_pages 쪽)
        for page in range(1, max_pages + 1):
            rows = _broker_rows("company", page)
            if not rows:
                break
            for x in rows:
                it = _broker_item(x, "company")
                if str(x.get("itemCode")) == BROKER_CODE and age(it) <= company_days:
                    items.append(it)
            if age(_broker_item(rows[-1], "company")) > company_days:
                break
    except Exception as e:  # noqa: BLE001
        errors.append(f"종목 리포트: {e}")
    try:  # 산업: 제약·바이오 관련만
        for page in range(1, 4):
            rows = _broker_rows("industry", page)
            if not rows:
                break
            for x in rows:
                it = _broker_item(x, "industry")
                is_bio = any(k in it["industry"] for k in _INDUSTRY_TYPES) or any(k in it["title"] for k in _INDUSTRY_TITLE_KEYS)
                if is_bio and age(it) <= industry_days:
                    items.append(it)
            if age(_broker_item(rows[-1], "industry")) > industry_days:
                break
    except Exception as e:  # noqa: BLE001
        errors.append(f"산업 리포트: {e}")
    if not items and errors:
        raise RuntimeError("; ".join(errors))
    items.sort(key=lambda x: x["date"], reverse=True)
    items = items[:max(limit, 4)]
    _broker_fill_summary(items)
    _broker_cache["ts"], _broker_cache["items"] = time.time(), items
    return items[:limit]


def _broker_fill_summary(items):
    """상세 JSON 의 본문 앞부분을 summary 로 채운다 (실패해도 무시)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(it):
        try:
            rid = it["linkUrl"].rstrip("/").split("/")[-1]
            kind = "company" if "/company/" in it["linkUrl"] else "industry"
            r = requests.get(f"https://m.stock.naver.com/api/research/{kind}/{rid}", timeout=10,
                             headers={"User-Agent": "Mozilla/5.0"})
            c = (r.json().get("researchContent") or {}).get("content") or ""
            c = unescape(re.sub(r"<[^>]+>", " ", c)).replace("\xa0", " ")
            c = re.sub(r"^(Part \d+|Intro|Summary|▶)\s+", "", re.sub(r"\s+", " ", c).strip())
            it["summary"] = c[:300]
            it["body"] = c[:1500]
        except Exception as e:  # noqa: BLE001
            print(f"[경고] 리포트 요지 조회 실패: {e}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one, items))


def broker_debug(q="", w=700):
    """진단: JSON API 응답 확인."""
    out = {}
    for kind in ("company", "industry"):
        try:
            rows = _broker_rows(kind, 1)
            out[kind] = {"n": len(rows), "first": rows[:1], "last": rows[-1:] if rows else []}
        except Exception as e:  # noqa: BLE001
            out[kind] = {"error": str(e)}
    out["inds"] = sorted(_INDUSTRY_TYPES)
    return out


def _broker_debug_old(q="", w=700):
    """증권사 리포트 수집 진단: 각 페이지의 HTTP 상태·길이·파싱 건수·앞부분을 돌려준다 (/api/broker-debug)."""
    out = {}
    for name, url in (("company", BROKER_COMPANY_URL), ("industry", BROKER_INDUSTRY_URL)):
        try:
            r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"})
            rows = parse_research_list(r.text)
            out[name] = {"status": r.status_code, "finalUrl": r.url, "len": len(r.text), "rows": len(rows),
                         "sample": rows[:2], "head": r.text[:300],
                         "scripts": re.findall(r"<script[^>]*id=\"([^\"]+)\"", r.text)[:10],
                         "ctx": [r.text[max(0, m.start() - w):m.start() + w] for m in list(re.finditer(re.escape(q), r.text))[:1]] if q else []}
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": str(e)}
    return out


def broker_debug2():
    """네이버 증권 구(舊) 리서치 페이지(서버 렌더링) 접근 진단 (/api/broker-debug2)."""
    urls = {
        "company_legacy": "https://finance.naver.com/research/company_list.naver?searchType=itemCode&itemName=%C1%F6%BE%BE%BC%BF&itemCode=144510",
        "industry_legacy": "https://finance.naver.com/research/industry_list.naver",
    }
    out = {}
    for name, url in urls.items():
        try:
            r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ko-KR,ko;q=0.9"}, allow_redirects=True)
            r.encoding = "euc-kr"
            t = r.text
            i = t.find('class="type_1"')
            out[name] = {"status": r.status_code, "finalUrl": r.url, "len": len(t), "hasTable": i >= 0,
                         "tableHead": re.sub(r"\s+", " ", t[i:i + 1800]) if i >= 0 else t[:300]}
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": str(e)}
    return out
