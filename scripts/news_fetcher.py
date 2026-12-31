"""Daily Morning Brief · 261231 버전4

검색 → 한국시간 기준일 검사 → 기사 내용에 따른 분류 → 중복 제거 →
후보가 부족한 분야 보완 → 분야별 상위 후보 반환.
외부 호출은 fetch_news_for_date 실행 중에만 수행한다.
"""

from __future__ import annotations

import html
import json
import os
import re
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from http.client import HTTPException
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

SEOUL_TZ = ZoneInfo("Asia/Seoul")

# ---------------------------------------------------------------------------
# 출처 우선순위 (명세 3번: 공식기관 > 주요 언론 > 보조 언론)
# ---------------------------------------------------------------------------

OFFICIAL_SOURCES = [
    "금융위원회", "금융감독원", "한국은행", "기획재정부", "통계청",
    "저축은행중앙회", "BIS", "IMF", "OECD", "Federal Reserve", "연방준비제도", "ECB",
]

MAJOR_PRESS_SOURCES = [
    "연합뉴스", "한국경제", "매일경제", "서울경제", "이데일리",
    "조선비즈", "더벨", "연합인포맥스",
]

# 도메인 -> 표시용 출처명 매핑 (Tavily 등 검색 API가 언론사명을 직접 주지 않고
# URL만 주는 경우를 대비한 보정용. 필요에 따라 계속 추가 가능).
DOMAIN_SOURCE_MAP = {
    "yna.co.kr": "연합뉴스",
    "hankyung.com": "한국경제",
    "mk.co.kr": "매일경제",
    "sedaily.com": "서울경제",
    "edaily.co.kr": "이데일리",
    "chosun.com": "조선일보",
    "biz.chosun.com": "조선비즈",
    "thebell.co.kr": "더벨",
    "yonhapinfomax.co.kr": "연합인포맥스",
    "einfomax.co.kr": "연합인포맥스",
    "fsb.or.kr": "저축은행중앙회",
    "newsis.com": "뉴시스",
    "creditnews.kr": "한국신용신문",
    "fntimes.com": "한국금융신문",
    "newdaily.co.kr": "뉴데일리",
    "korea.kr": "정책브리핑",
    "news1.kr": "뉴스1",
    "seoul.co.kr": "서울신문",
    "mt.co.kr": "머니투데이",
    "fnnews.com": "파이낸셜뉴스",
    "asiae.co.kr": "아시아경제",
    "bizwatch.co.kr": "비즈워치",
    "reuters.com": "로이터",
    "fsc.go.kr": "금융위원회",
    "fss.or.kr": "금융감독원",
    "bok.or.kr": "한국은행",
    "moef.go.kr": "기획재정부",
    "kostat.go.kr": "통계청",
    "bis.org": "BIS",
    "imf.org": "IMF",
    "oecd.org": "OECD",
    "federalreserve.gov": "Federal Reserve",
    "ecb.europa.eu": "ECB",
}

# ---------------------------------------------------------------------------
# 카테고리별 검색어 (명세 2번 A~G 그대로 반영, D/E는 "금리"/"환율"로 분리 유지)
# ---------------------------------------------------------------------------

# 1차 46개. '경기'처럼 문맥에 따라 의미가 다른 단어는 분야를 함께 표기한다.
CATEGORY_QUERIES: dict[str, list[str]] = {
    "저축은행": [
        "저축은행", "저축은행 부동산 PF", "저축은행 브릿지론 토담대",
        "저축은행 연체율", "저축은행 고정이하여신 NPL", "저축은행 BIS 자기자본비율",
        "저축은행 유동성 예대율", "저축은행 예금금리", "저축은행 대출금리",
        "저축은행 인수 매각", "저축은행 금감원 검사 제재", "저축은행중앙회 업계 동향",
    ],
    "국내금융정책": [
        "금융위원회 금융정책", "금융감독원 금융감독", "한국은행 금융안정",
        "기획재정부 금융정책", "가계대출 규제", "금융당국 부동산 PF",
    ],
    "경제": [
        "한국 소비자물가 CPI", "한국 생산자물가 PPI", "한국 경제성장률 GDP",
        "국내 고용동향", "한국 소비 경기지표", "한국 수출입 무역수지", "국내 부동산 시장",
    ],
    "금리": [
        "한국은행 기준금리", "미국 연준 기준금리", "국고채 금리", "회사채 금리",
        "금융채 금리", "채권시장 시장금리",
    ],
    "환율": ["원달러 환율", "원엔 원위안 환율", "달러인덱스 외환시장"],
    "증시": [
        "코스피 마감", "코스닥 증시", "미국 뉴욕증시", "금융주 은행주 주가",
        "증시 외국인 순매수", "증시 기관 수급",
    ],
    "국제": [
        "미국 경제지표", "중국 경제 동향", "일본 경제 동향", "유럽 경제 동향",
        "중동 지정학 리스크 유가", "글로벌 금융시장",
    ],
}

# KST 00~09시 기사는 UTC로 전날이다. 새벽 기사를 위한 일부 검색만 전날부터 열고,
# 나머지는 기준일부터 검색한다. 모든 응답은 한국시간 [00:00, 다음날 00:00)으로 재검사한다.
OVERNIGHT_QUERIES = frozenset({
    "저축은행 유동성 예대율", "한국은행 금융안정", "한국 소비자물가 CPI",
    "한국 생산자물가 PPI", "채권시장 시장금리", "달러인덱스 외환시장",
    "미국 뉴욕증시", "미국 경제지표", "유럽 경제 동향",
})

# 기본 검색 46개 + 부족한 분야에만 국내 경제지 RSS 최대 6개. 별도 키 불필요.
MAX_SEARCH_REQUESTS = 52
RSS_MINIMUM = {"저축은행": 3, "국내금융정책": 2, "경제": 2, "금리": 2, "환율": 2, "증시": 2, "국제": 2}
# 피드별로 보완할 분야. 실제 분류는 제목과 기사 요약으로 결정한다.
PUBLISHER_FEEDS = (
    ("경제", ("저축은행", "국내금융정책", "경제", "금리", "환율"), (
        ("매일경제", "https://www.mk.co.kr/rss/30100041/"),
        ("한국경제", "https://www.hankyung.com/feed/economy"),
    )),
    ("증시", ("증시", "금리", "환율"), (
        ("매일경제", "https://www.mk.co.kr/rss/50200011/"),
        ("한국경제", "https://www.hankyung.com/feed/finance"),
    )),
    ("국제", ("국제", "금리", "환율"), (
        ("매일경제", "https://www.mk.co.kr/rss/30300018/"),
        ("한국경제", "https://www.hankyung.com/feed/international"),
    )),
)

# "주요 뉴스 브리핑"의 6개 하위 카테고리와 위 CATEGORY_QUERIES 키의 매핑.
# (프롬프트 구성 단계 - generate_brief.py에서 이 매핑을 사용해 후보를 정리한다.)
CATEGORY_TO_REPORT_SECTION = {
    "저축은행": "저축은행 핵심 이슈",
    "국내금융정책": "국내 금융정책",
    "경제": "경제",
    "금리": "금리·환율",
    "환율": "금리·환율",
    "증시": "증시",
    "국제": "국제",
}

CATEGORY_PRIORITY_ORDER = ["저축은행", "국내금융정책", "경제", "금리", "환율", "증시", "국제"]

# 각 검색어당 요청할 결과 수.
RESULTS_PER_QUERY = 6
# 전일 필터 전에 두 분야의 검색 결과만 더 확보한다. 검색 횟수와 AI 전달 상한은 유지한다.
RESULTS_BY_CATEGORY = {"저축은행": 10, "국내금융정책": 10}

# ---------------------------------------------------------------------------
# 분야별 상한과 전체 상한(30건)은 버전2와 같다.
CATEGORY_CANDIDATE_CAPS: dict[str, int] = {
    "저축은행": 8,
    "국내금융정책": 5,
    "경제": 4,
    "금리": 3,
    "환율": 2,
    "증시": 4,
    "국제": 4,
}
TOTAL_CANDIDATE_CAP = sum(CATEGORY_CANDIDATE_CAPS.values())  # = 30

# 후보 풀(날짜 필터 + 중복 제거 이후, Python 축소 이전) 규모에 대한 참고용 기준값.
# AI에 넘기는 최종 건수가 아니라, "선택할 재료가 충분했는지"를 진단하기 위한
# 값이다 (혼동 방지를 위해 TOTAL_CANDIDATE_CAP과 분리해서 유지).
TARGET_MIN_POOL_SIZE = 20
TARGET_GOOD_POOL_SIZE = 30

DEFAULT_TAVILY_URL = "https://api.tavily.com/search"

# 금융시장/저축은행 영향도를 근사하기 위한 키워드 (Python 우선순위 평가 2/3단계에서 사용).
IMPACT_KEYWORDS = [
    "기준금리", "금융위", "금융감독원", "한국은행", "제재", "부실", "연체율",
    "PF", "M&A", "BIS", "규제", "정책", "충당금", "NPL", "유동성", "예대율",
]

class NewsFetchError(RuntimeError):
    """뉴스 수집 실패를 나타내는 예외."""

# ---------------------------------------------------------------------------
# 정규화 / 우선순위 유틸
# ---------------------------------------------------------------------------

def _source_priority(source_name: str) -> int:
    """숫자가 낮을수록 우선순위가 높다."""
    names = {s.strip() for s in source_name.removesuffix(" 등 종합").split(",")}
    if names.intersection(OFFICIAL_SOURCES):
        return 0
    if names.intersection(MAJOR_PRESS_SOURCES):
        return 1
    return 2

def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""

def _guess_source_from_url(url: str) -> str | None:
    # biz.chosun.com처럼 세부 도메인과 상위 도메인의 발행사가 다를 수 있다.
    host = _host(url)
    while host:
        if host in DOMAIN_SOURCE_MAP:
            return DOMAIN_SOURCE_MAP[host]
        host = host.partition(".")[2]
    return None

def _is_naver_blog_url(url: str) -> bool:
    """네이버 블로그(blog.naver.com) URL인지 확인한다."""
    host = _host(url)
    return host == "blog.naver.com" or host.endswith(".blog.naver.com")

def _normalize_title_key(title: str) -> str:
    """중복 제거용 제목 정규화: 공백/기호 제거 + 소문자화."""
    return re.sub(r"[\s\W]+", "", title).lower()

def _recency_hour(article: dict) -> int:
    """published_at("YYYY-MM-DD HH:MM")에서 시각(0~23)만 추출한다. 실패 시 0."""
    published_at = article.get("published_at", "")
    try:
        return int(published_at.split(" ")[1].split(":")[0])
    except (IndexError, ValueError):
        return 0

# 검색된 분야는 복수의 주제가 실제로 확인될 때에만 동점 해소에 쓴다.
# 매체명, 검색어, 날짜 자체는 주제 판정 근거로 사용하지 않는다.
_NOT_NEWS = re.compile(
    r"Good\s*Judgment[® ]*\s*Open|Odds\s*(?:&|and)\s*Predictions|Prediction Market|"
    r"Sunrise and sunset times|Forex Factory|FXMacroData|"
    r"실질소득\s*계산|(?:금리|물가|대출|소득)\s*계산기|"
    r"오늘의\s*운세|별자리\s*운세|띠별|행운의\s*(?:색|컬러)|역사\s*속\s*오늘|오늘의\s*역사|"
    r"프로배구|배구단|배구\s*리그|V[- ]?리그|프로당구|당구단|세트\s*스코어|"
    r"(?:결승|\d+강|플레이오프)\s*진출|승점\s*\d|완승|완패|역전승|개막전|우승컵|"
    r"\d+연(?:승|패)|\d\s*[-:대]\s*\d\s*(?:승|패|완승|완패)|"
    r"티켓\s*(?:예매|오픈)|tickets?\s*(?:&|and)\s*event|economic calendar|"
    r"로또\s*당첨|광고문의|경기\s*일정|공연\s*(?:일정|안내)|(?:전국|오늘의?)\s*날씨|경제지표\s*일정|발표\s*일정표|(?:대출|광고).{0,10}상담\s*신청", re.I
)
_SAVINGS = re.compile(r"저축\s*(?:은행|銀)|상호저축금고|저축\s*뱅크")
_KOREA = re.compile(r"대한민국|한국(?!경제신문|은행)|국내(?!\s*총생산)|우리나라|우리\s*경제|통계청|\bKorea[n]?\b", re.I)
_FOREIGN = re.compile(
    r"미국|중국|일본|유럽|유로존|독일|영국|대만|태국|호주|브라질|인도네시아|베트남|중동|아시아|해외|글로벌|"
    r"(?:^|[\s\[])[美日中英獨미](?=\s|,|·)|"
    r"\b(?:U\.?S|China|Japan|Eurozone|Europe|European|global|world|UK)\b", re.I
)
_MACRO = re.compile(
    r"국내총생산|경제\s*(?:성장|전망|동향|지표|회복|위기|둔화|침체|연착륙|경착륙)|성장률|물가|인플레|"
    r"생산[·ㆍ,]소비|소비[·ㆍ,]투자|소비(?:자심리|심리|지출|동향|판매)|민간소비|소매판매|내수|산업생산|설비투자|제조업|서비스업|"
    r"경기\s*(?:지수|지표|선행|전망|회복|침체|둔화|동향|진단|부진|반등|부양)|"
    r"고용(?:률|동향|지표|시장|통계)|취업자|실업률|수출|수입액|무역수지|경상수지|"
    r"부동산|전셋값|전세가|집값|주택가격|아파트\s*(?:매매|가격|거래|값|시세)|"
    r"\b(?:inflation|economic growth|unemployment|payrolls|consumer prices)\b|"
    r"(?<![a-z])(?:GDP|CPI|PPI|PMI|PCE)(?![a-z])", re.I
)
_TOPIC = {
    "국내금융정책": re.compile(
        r"금융위(?!기|험)|금감원|금융감독원|금융당국|금융통화위원회|금통위|한국은행|(?<![가-힣])한은|기재부|기획재정부|재정경제부|재경부|"
        r"가계(?:대출|부채|빚|신용)|주택담보대출|주담대|부동산\s*PF|"
        r"금융(?:규제|정책|감독|개혁|지원|안정)|감독규정|대출\s*규제|정책금융|"
        r"(?<![a-z])(?:DSR|LTV|DTI)(?![a-z])|\b(?:Bank of Korea|Financial Services Commission)\b", re.I
    ),
    "금리": re.compile(
        r"금리|국고채|국채\s*(?:\d+년물|수익률|선물|가\s*(?:상승|하락|혼조|보합|강세|약세))|회사채|금융채|채권시장|채권\s*수익률|코픽스|"
        r"연방준비제도|연준|(?<![a-z])(?:Fed|FOMC|COFIX|SOFR)(?![a-z])|"
        r"interest rates?|rate (?:cuts?|hikes?|decision)|treasury yields?|federal reserve", re.I
    ),
    "환율": re.compile(
        r"환율|외환시장|원화\s*(?:가치|값|강세|약세|절상|절하)|달러당\s*원화|원[ㆍ·/-]?(?:달러|엔화|위안화)|원[ㆍ·/-](?:엔|위안)|"
        r"(?:달러|엔|위안)[ㆍ·/-]원|달러화?\s*(?:인덱스|지수|강세|약세|강보합|약보합|보합|혼조|가치)|강달러|약달러|"
        r"(?<![a-z])(?:DXY|USD/?KRW|KRW/?USD)(?![a-z])|dollar index|Korean won", re.I
    ),
    "증시": re.compile(
        r"증시|코스피|코스닥|나스닥|다우지수|다우존스|주식시장|주도주|금융주|은행주|"
        r"상장지수펀드|주가\s*(?:지수|상승|하락|급락|급등|폭등|폭락|반등)|외국인\s*(?:순매수|순매도|수급)|"
        r"기관\s*(?:순매수|순매도|수급)|KOSPI|KOSDAQ|NASDAQ|Dow Jones|S&P\s*500|stock market", re.I
    ),
    "국제": re.compile(
        r"지정학|국제유가|공습|무력충돌|휴전협상|경제제재|국제\s*금융|글로벌\s*(?:경제|시장|금융)|무역분쟁|무역전쟁|관세|"
        r"중동\s*(?:위기|사태|분쟁|긴장)|호르무즈|원유\s*(?:가격|공급)|중앙은행|일본은행|인민은행|"
        r"(?<![a-z])(?:ECB|BOJ|IMF|OPEC|WTI|PBOC)(?![a-z])|\b(?:geopolitical|tariffs?|central bank|crude oil)\b", re.I
    ),
}
_FINANCE = re.compile(
    r"여신|대출|수신|예금|적금|연체|부실|충당금|건전성|자본|유동성|예대|금리|금융|"
    r"당기순|순익|적자|흑자|실적|인수|매각|합병|증자|영업정지|제재|경영|대손|브릿지론|토담대|"
    r"(?<![a-z])(?:PF|BIS|NPL|NIM|M&A)(?![a-z])", re.I
)

# 요약에만 주제어가 있을 때는 실제 변동·조치나 수치 등 본문 근거를 함께 요구한다.
_REPORTING = re.compile(
    r"발표|시행|심의|의결|입법예고|만기|재편|출시|시작|추진|시정|권고|제재|규제|조정|강화|완화|도입|인수|매각|정리|공시|승인|"
    r"상승|하락|반등|급등|급락|인상|인하|동결|증가|감소|확대|축소|개선|악화|돌파|마감|"
    r"\d[\d,.]*\s*(?:%|bp|조원|억원|원|포인트)", re.I
)

def _topics(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text)
    local = bool(_KOREA.search(text))
    foreign = bool(_FOREIGN.search(text))
    domestic = local or (not foreign and bool(re.search(r"[가-힣]", text)))
    found = {cat for cat, rule in _TOPIC.items() if rule.search(text) or rule.search(compact)}
    if _SAVINGS.search(text) or (local and re.search(r"\bsavings banks?\b", text, re.I)):
        found.add("저축은행")
    if foreign and not local and re.search(r"부동산\s*PF|가계대출|공습|무력충돌", text):
        found.add("국제")
    if not domestic and not re.search(r"금융위(?!기|험)|금감원|금융감독원|한국은행|한은|기재부|재경부", text):
        found.discard("국내금융정책")
    if _MACRO.search(text) or _MACRO.search(compact):
        if domestic:
            found.add("경제")
        elif foreign:
            found.add("국제")
    return found

def _headline(title: str) -> str:
    """구분자 뒤의 매체명은 한국 지표·금융 주제의 근거로 보지 않는다."""
    headline = re.split(r"\s*[|｜]\s*", title, maxsplit=1)[0]
    body, sep, tail = headline.rpartition(" - ")
    if sep and tail.strip() in DOMAIN_SOURCE_MAP.values():
        return body
    return headline

def _classify_article(article: dict) -> str | None:
    """제목 우선. 요약에서만 드러나는 업권 이슈도 살리고, 근거 없는 분류는 제외한다."""
    title = _headline(article["title"])
    # 제목이나 요약에 KOSPI·금리 등이 등장하는 예측 게임을 뉴스로 분류하지 않는다.
    host = _host(article.get("url", ""))
    if any(host == d or host.endswith("." + d) for d in ("gjopen.com", "polymarket.com", "kalshi.com")):
        return None
    if not title.strip() or _NOT_NEWS.search(article["title"]):
        return None
    if re.match(r"^\[표\]", title) and not re.search(r"\d", title + article["summary"]):
        return None
    if re.search(r"(?:발표|공시)\s*일정\s*$", title) and not _SAVINGS.search(title):
        return None
    summary = article["summary"]
    topics = _topics(title)
    if "저축은행" in topics:
        return "저축은행"
    if (_SAVINGS.search(summary) and _FINANCE.search(title)
            and (_REPORTING.search(summary) or _FINANCE.search(summary))):
        return "저축은행"
    if not topics:
        topics = _topics(summary)
        # 페이지 메뉴 등에 섞인 단일 키워드만으로 엉뚱한 제목을 통과시키지 않는다.
        if not topics or not (_FINANCE.search(title) or _REPORTING.search(summary)):
            return None
    if "저축은행" in topics:
        return "저축은행"
    if "국제" in topics and _FOREIGN.search(title) and not _KOREA.search(title) and re.search(r"부동산\s*PF|가계대출", title):
        return "국제"
    # 한국은행이 발표한 기준금리·시장지표는 해당 지표로 분류한다.
    if len(topics) > 1 and re.search(r"한국은행|한은|금통위|금융통화위원회", title):
        if "금리" in topics and re.search(r"기준\s*금리", title):
            return "금리"
        topics.discard("국내금융정책")
    if article["category"] in topics:
        return article["category"]
    return next((cat for cat in CATEGORY_PRIORITY_ORDER if cat in topics), None)

def _candidate_score(article: dict, category: str) -> float:
    """
    "Python 후보 축소" 단계에서 카테고리 내 우선순위를 매기는 점수 함수.
    점수가 높을수록 AI에 먼저 전달될 후보다. 아래 6가지 기준(요청 명세
    2번의 우선순위 순서)을 각각 독립된 가산 요소로 반영한다.
    """
    text = f"{article['title']} {article['summary']}"
    score = 0.0

    # 1) 공식기관 출처 최우선 (공식기관=0, 주요언론=1, 기타=2 -> 점수는 역순 가중)
    priority = _source_priority(article["source"])
    score += {0: 300.0, 1: 150.0, 2: 0.0}[priority]

    # 2) 실제 내용에서 확인한 관련성만 가산한다. 검색 분류만으로 점수를 주지 않는다.
    if category == "저축은행" and _SAVINGS.search(text):
        score += 120.0
    if category in _topics(_headline(article["title"])):
        score += 45.0
    if category != "국제" and re.search(r"[가-힣]", article["title"]):
        score += 25.0

    # 3) 금융시장 영향도 근사치: 정책/리스크 핵심 키워드 포함 개수만큼 가산.
    score += 15.0 * sum(1 for kw in IMPACT_KEYWORDS if kw in text)

    # 4) 최신성: 같은 "전일" 하루 안에서는 시각이 늦을수록(장 마감 후/저녁 발표 등
    #    최신 정보일 가능성) 소폭 가산. 하루 안의 미세 차이라 가중치는 작게 둔다.
    score += _recency_hour(article) * 1.0

    # 5) 제목/내용의 구체성: 구체적 수치·발표가 포함된 기사일수록 실제 브리핑에
    #    유용한 경우가 많다는 가정 하에, 숫자 포함 여부와 요약 길이를 반영한다.
    if re.search(r"\d", text):
        score += 20.0
    score += min(len(article["summary"]), 300) / 10.0

    # 6) 중복 가능성이 낮은 기사: 이 시점의 article은 이미 URL·제목 정규화
    #    기준 중복 제거를 마친 뒤이므로(아래 "중복 제거" 단계), 이 단계에서는
    #    추가 조치가 필요 없다. 다만 "N개 언론 종합"으로 병합된 기사(출처에
    #    " 등 종합"이 포함된 경우)는 여러 언론이 동시에 보도한 만큼 중요도가
    #    높은 이슈일 가능성이 크므로 소폭 가산한다.
    if "등 종합" in article["source"]:
        score += 25.0

    # 기사 요약이 있는 후보를 우선한다. 피드의 관련 기사 목록은 요약으로 쓰지 않는다.
    if article.get("headline_only"):
        score -= 100.0
    return score

# ---------------------------------------------------------------------------
# timezone 정보 없는(naive) published_date 처리 정책 (명세 5번)
#
# 근본 원인 분석: 기존 코드는 naive datetime(timezone 정보 없음)을 파싱해도
# 무조건 버렸다(바로 아래 "구 정책" 참고). 그런데 Tavily 뉴스 검색 결과의
# published_date는 소스마다 형식이 제각각이며, 특히 국내 언론사 페이지의
# 메타데이터를 그대로 긁어온 경우 다음과 같이 timezone 정보가 전혀 없는
# 형태(naive)로 오는 경우가 매우 흔하다:
#   - "2026-08-11 09:00:00"  (공백 구분 ISO 유사 포맷)
#   - "2026-08-11T09:00:00"  (T 구분이지만 오프셋 없음)
#   - "2026.08.11"           (국내식 점 구분 날짜)
# 이런 값들은 datetime.fromisoformat()으로는 "파싱"은 되지만 tzinfo가
# None이라서, 기존 코드의 "if dt.tzinfo is not None: return dt" 분기를
# 통과하지 못하고 이후 분기에서도 매칭되지 않아 결국 None으로 버려졌다.
# 이 프로젝트의 검색어 대부분이 국내(한국어) 뉴스를 대상으로 하기 때문에,
# 이런 naive 값들이 실제 검색 결과의 상당 부분(이번 이슈에서는 전부)을
# 차지할 수 있고, 그 결과 "검색 40건 → 날짜필터 0건"과 같은 증상이
# 발생한다.
#
# [정책] timezone 정보가 없는 published_date는 Asia/Seoul(KST) 로컬 시각으로
# 간주한다. 이 서비스가 한국 저축은행 대상 국내 금융/뉴스 브리핑이고 검색
# 대상도 대부분 국내 언론이므로, timezone이 누락된 값은 UTC보다 KST일
# 가능성이 훨씬 높다. UTC로 잘못 간주하면 야간 시간대 기사가 실제보다
# 9시간 이른 시각으로 밀려 날짜 경계에서 오탐(다음날로 인식)이 발생하므로,
# 국내 서비스 특성상 KST를 기본값으로 삼는 것이 더 안전하다.
# ---------------------------------------------------------------------------

_ISO_LIKE_DATE_ONLY_RE = re.compile(r"^(\d{4})[.\-/](\d{2})[.\-/](\d{2})$")
_UNIX_EPOCH_SECONDS_RE = re.compile(r"^\d{10}$")
_UNIX_EPOCH_MILLIS_RE = re.compile(r"^\d{13}$")

def _parse_published_at(raw: str) -> tuple[datetime | None, str]:
    """
    다양한 날짜 포맷을 timezone-aware datetime으로 파싱한다.

    반환값: (parsed_datetime 또는 None, reason)
      - reason == "ok"                : timezone 정보가 명시된 값을 정상 파싱.
      - reason == "ok_assumed_seoul"  : timezone 정보가 없어 위 정책에 따라
                                         Asia/Seoul로 간주하여 파싱.
      - reason == "no_raw"            : published_date 필드 자체가 없거나 빈 문자열.
      - reason == "parse_failed"      : 알려진 어떤 포맷으로도 파싱할 수 없음.

    이 함수는 절대 "임의로 오늘/내일 날짜"를 만들어내지 않는다 — 파싱 불가 시
    항상 None을 반환하고, 상위 로직이 그 사실을 로그로 남긴 뒤 해당 기사를
    후보에서 제외한다.
    """
    if not raw:
        return None, "no_raw"
    raw = raw.strip()
    if not raw:
        return None, "no_raw"

    # 0) Unix epoch 타임스탬프 (초/밀리초) - 일부 검색 API가 숫자 타임스탬프를
    #    문자열로 돌려주는 경우에 대비. epoch는 정의상 UTC이므로 그대로 UTC로 처리.
    if _UNIX_EPOCH_SECONDS_RE.fullmatch(raw):
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc), "ok"
        except (ValueError, OverflowError, OSError):
            pass
    if _UNIX_EPOCH_MILLIS_RE.fullmatch(raw):
        try:
            return datetime.fromtimestamp(int(raw) / 1000, tz=timezone.utc), "ok"
        except (ValueError, OverflowError, OSError):
            pass

    # 매일경제 RSS 등은 RFC 날짜의 오프셋을 +09:00으로 표기한다.
    # email.utils가 이를 naive로 해석하지 않도록 +0900 형식으로 바꾼다.
    raw = re.sub(r" ([+-]\d{2}):(\d{2})$", r" \1\2", raw)

    # 1) RFC 822/1123 (예: "Tue, 11 Aug 2026 09:00:00 GMT") - Tavily 뉴스 API
    #    문서에 나온 기본 형식이며 RSS/뉴스 API에서도 흔하다.
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        dt = None
    if dt is not None:
        if dt.tzinfo is not None:
            return dt, "ok"
        return dt.replace(tzinfo=SEOUL_TZ), "ok_assumed_seoul"

    # 2) ISO 8601 계열. "Z"는 UTC 오프셋으로 치환하고, 공백/"T" 구분자를 모두
    #    허용한다 (예: "2026-08-11T09:00:00+09:00", "2026-08-11 09:00:00Z",
    #    "2026-08-11T09:00:00", "2026-08-11 09:00:00").
    iso_candidate = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        dt = None
    if dt is not None:
        if dt.tzinfo is not None:
            return dt, "ok"
        return dt.replace(tzinfo=SEOUL_TZ), "ok_assumed_seoul"

    # 3) 날짜만 있는 경우 (예: "2026-08-11", "2026.08.11", "2026/08/11")
    #    -> 시각 정보가 전혀 없으므로 Asia/Seoul 자정으로 간주.
    m = _ISO_LIKE_DATE_ONLY_RE.match(raw)
    if m:
        year, month, day = (int(part) for part in m.groups())
        try:
            return datetime(year, month, day, tzinfo=SEOUL_TZ), "ok_assumed_seoul"
        except ValueError:
            pass

    return None, "parse_failed"

def _within_target_day(dt: datetime | None, target_date: datetime) -> bool:
    if dt is None:
        return False
    dt_seoul = dt.astimezone(SEOUL_TZ)
    day_start = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    return day_start <= dt_seoul < day_end

def _normalize_article(raw: dict, category: str) -> dict:
    title = html.unescape(str(raw.get("title") or "")).strip()
    url = str(raw.get("url") or "").strip()
    supplied = raw.get("source")
    if isinstance(supplied, dict):
        supplied = supplied.get("name")
    supplied = supplied.strip() if isinstance(supplied, str) else ""
    if supplied.lower() in {"출처 미상", "unknown"}:
        supplied = ""
    # 매체명을 확인할 수 없으면 임의로 추정하지 않고 실제 호스트명만 표시한다.
    source = _guess_source_from_url(url) or supplied or _host(url) or "출처 미상"
    published_raw = str(raw.get("published_date") or raw.get("published_at") or "").strip()
    summary = html.unescape(str(raw.get("content") or raw.get("summary") or "")).strip()

    return {
        "title": title,
        "url": url,
        "source": source,
        "published_at_raw": published_raw,
        "summary": summary[:600],  # 프롬프트 토큰 낭비 방지를 위한 상한.
        "category": category,
    }

# ---------------------------------------------------------------------------
# 검색 API 호출부 (Tavily 기본, 다른 서비스로 교체 가능하도록 함수만 분리)
# ---------------------------------------------------------------------------

def _call_search_api(
    query: str,
    timeout: int,
    target_date: datetime,
    max_results: int = RESULTS_PER_QUERY,
    *,
    category: str = "",
) -> list[dict]:
    """
    실제 검색 API 호출부.

    검색어에는 주제만 넣고 날짜는 발행일 필드로 제한한다.
    뉴스 검색 결과는 RSS 후보와 동일하게 KST 기준일과 관련성을 검사한다.

    다른 검색 API로 교체하려면 이 함수 내부만 수정하면 되고, 이후 파이프라인
    (정규화/날짜 필터/중복 제거/우선순위 정렬)은 그대로 재사용할 수 있다.
    SEARCH_API_URL 환경변수로 엔드포인트를, SEARCH_API_KEY(or TAVILY_API_KEY,
    NEWS_API_KEY)로 키를 설정한다.
    """
    api_key = (
        os.environ.get("TAVILY_API_KEY")
        or os.environ.get("SEARCH_API_KEY")
        or os.environ.get("NEWS_API_KEY")
    )
    if not api_key:
        raise NewsFetchError(
            "TAVILY_API_KEY(또는 SEARCH_API_KEY/NEWS_API_KEY) 환경변수가 설정되어 있지 "
            "않습니다. README.md의 '필수 설정' 항목을 확인하세요."
        )

    api_url = os.environ.get("SEARCH_API_URL") or DEFAULT_TAVILY_URL

    payload = {
        "api_key": api_key,
        "query": query,
        "topic": "news",
        "include_published_date": True,
        "filter_by_published_date": True,
        "start_date": (
            target_date - timedelta(days=int(query in OVERNIGHT_QUERIES))
        ).strftime("%Y-%m-%d"),
        "end_date": (
            target_date + timedelta(days=1)
        ).strftime("%Y-%m-%d"),
        "max_results": max_results,
        "include_answer": False,
        "include_raw_content": False,
    }
    # 매체·언어는 가중치로만 사용한다. 해외 원문과 목록 밖의 국내 언론도 허용한다.
    payload["include_domains"] = list(DOMAIN_SOURCE_MAP) if category == "국제" else [
        d for d in DOMAIN_SOURCE_MAP if d not in {
            "bis.org", "imf.org", "oecd.org", "federalreserve.gov", "ecb.europa.eu", "reuters.com"
        }
    ]
    payload["include_domains_mode"] = "prefer"
    if category != "국제":
        payload["language"] = "ko"
    body = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(
        api_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise NewsFetchError(f"검색 API HTTP 오류 (query='{query}'): {exc.code}") from exc
    except (OSError, HTTPException, UnicodeError, json.JSONDecodeError) as exc:
        raise NewsFetchError(f"검색 API 호출 실패 (query='{query}'): {exc}") from exc

    # Tavily 응답 스키마: {"results": [{"title","url","content","published_date","score"}, ...]}
    # 다른 서비스 사용 시 이 부분만 맞춰 수정하면 된다.
    if not isinstance(data, dict):
        raise NewsFetchError("검색 응답의 JSON 형식이 올바르지 않습니다.")
    results = data.get("results") or data.get("articles") or []
    return [r for r in results if isinstance(r, dict)]

# ---------------------------------------------------------------------------
# RSS는 고정된 공개 피드만 조회한다. API 키를 보내거나 개별 기사 링크를 따라가지 않는다.
def _feed_text(value: str) -> str:
    # XML 내부의 CDATA 또는 HTML 조각. 외부 리소스를 로드하지 않는다.
    return " ".join(html.unescape(re.sub(r"<[^>]{1,500}>", " ", value)).split())


def _parse_feed(data: bytes, publisher: str) -> list[dict]:
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("DTD 또는 엔티티 선언이 있는 피드")
    root = ET.fromstring(data)
    if root.tag.rsplit("}", 1)[-1].lower() not in {"rss", "rdf", "feed"}:
        raise ValueError("RSS/Atom 형식이 아님")
    results = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] not in {"item", "entry"}:
            continue
        nodes = {el.tag.rsplit("}", 1)[-1]: el for el in item}
        def field(name: str) -> str:
            return (nodes[name].text or "").strip() if name in nodes else ""

        title = _feed_text(field("title"))
        link = field("link") or (nodes["link"].get("href", "") if "link" in nodes else "")
        if not title or not link.startswith(("https://", "http://")) or not _host(link):
            continue
        # 게시 시각만 허용한다. 피드 갱신 시각이나 제목에 들어간 날짜로 대체하지 않는다.
        raw_date = field("pubDate") or field("published") or field("date")
        if _guess_source_from_url(link) != publisher:
            continue
        summary = _feed_text(field("description") or field("summary"))[:600]
        if not re.search(r"[가-힣]", title):
            continue
        if _normalize_title_key(summary) == _normalize_title_key(title):
            summary = ""
        results.append({"title": title, "source": publisher, "published_date": raw_date,
                        "url": link, "content": summary, "headline_only": not bool(summary)})
    return results


def _read_feed(url: str, publisher: str, timeout: int) -> list[dict]:
    req = urllib.request.Request(url, headers={
        "User-Agent": "DailyMorningBrief/4.0 RSS Reader",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
    })
    try:
        limit = 2 * 1024 * 1024
        with urllib.request.urlopen(req, timeout=min(8, timeout)) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("RSS 크기 제한 초과")
        return _parse_feed(data, publisher)
    except (OSError, HTTPException, ET.ParseError, ValueError, LookupError) as exc:
        raise NewsFetchError(f"RSS 읽기 실패 ({_host(url)}): {type(exc).__name__}") from exc


# 메인 엔트리
# ---------------------------------------------------------------------------

def _unique_by_category(eligible: list[dict]) -> dict[str, list[dict]]:
    """먼저 검증한 후보만 중복 제거한다. 낮은 품질의 첫 검색 결과가 좋은 후보를 가리지 않게 한다."""
    groups = {cat: [] for cat in CATEGORY_PRIORITY_ORDER}
    seen_urls: set[str] = set()
    by_title: dict[str, dict] = {}
    sources: dict[str, list[str]] = {}
    for item in sorted(eligible, key=lambda a: (not a.get("headline_only", False),
                                                _candidate_score(a, a["category"])), reverse=True):
        url = item["url"].split("#", 1)[0]
        key = _normalize_title_key(_headline(item["title"]).split(" < ", 1)[0])
        if not key or (url and url in seen_urls):
            continue
        if url:
            seen_urls.add(url)
        if key in by_title:
            if item["source"] != "출처 미상" and item["source"] not in sources[key]:
                sources[key].append(item["source"])
            continue
        article = item.copy()
        by_title[key] = article
        sources[key] = [] if article["source"] == "출처 미상" else [article["source"]]
        groups[article["category"]].append(article)
    for key, names in sources.items():
        if names:
            by_title[key]["source"] = ", ".join(names) + (" 등 종합" if len(names) > 1 else "")
    return groups


def fetch_news_for_date(target_date: datetime, timeout: int = 20) -> list[dict]:
    """기준일(KST) 기사 후보를 분야별 상한 안에서 반환한다. 모든 요청이 실패하면 예외를 낸다."""
    if target_date.tzinfo is None:
        raise NewsFetchError("target_date는 timezone-aware 이어야 합니다 (naive datetime 금지).")
    target_date = target_date.astimezone(SEOUL_TZ)
    eligible: list[dict] = []
    received: Counter[str] = Counter()
    on_date: Counter[str] = Counter()
    date_counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    rejected: Counter[str] = Counter()
    moved: Counter[tuple[str, str]] = Counter()
    attempted = failed = 0
    stop_tavily = False
    stopped_feeds: set[str] = set()

    def collect(category: str, query: str, *, feed_url: str = "", publisher: str = "") -> None:
        nonlocal attempted, failed, stop_tavily
        if attempted >= MAX_SEARCH_REQUESTS:
            return
        if (not feed_url and stop_tavily) or (feed_url and _host(feed_url) in stopped_feeds):
            return
        attempted += 1
        try:
            if feed_url:
                results = _read_feed(feed_url, publisher, timeout)
            else:
                results = _call_search_api(
                    query, timeout=timeout, target_date=target_date,
                    max_results=RESULTS_BY_CATEGORY.get(category, RESULTS_PER_QUERY), category=category,
                )
        except NewsFetchError as exc:
            failed += 1
            print(f"[news_fetcher] 경고: {query!r} 검색 실패 - {exc}")
            err = exc.__cause__
            if feed_url:
                if not isinstance(err, urllib.error.HTTPError) or err.code in {401, 403, 429}:
                    stopped_feeds.add(_host(feed_url))
            elif isinstance(err, urllib.error.HTTPError) and err.code in {401, 402, 429, 432}:
                stop_tavily = True
                print("[news_fetcher] 인증 또는 사용량 제한으로 남은 Tavily 검색을 중지합니다.")
            return

        for result in results:
            article = _normalize_article(result, category)
            if result.get("headline_only"):
                article["headline_only"] = True
            if _is_naver_blog_url(article["url"]):
                reasons["네이버 블로그"] += 1
                continue
            received[category] += 1
            raw = article["published_at_raw"]
            if not feed_url:
                print(f"[news_fetcher]   - [{category}] {article['title'][:60]!r} / {raw!r}")
            dt, reason = _parse_published_at(raw)
            if dt is None:
                reasons["published_date 없음" if reason == "no_raw" else "날짜 파싱 실패"] += 1
                continue
            local = dt.astimezone(SEOUL_TZ)
            date_counts[local.date().isoformat()] += 1
            if not _within_target_day(local, target_date):
                reasons["날짜 범위 밖"] += 1
                continue
            on_date[category] += 1
            actual = _classify_article(article)
            if not actual:
                rejected[category] += 1
                continue
            if actual != category:
                moved[category, actual] += 1
            article["category"] = actual
            article["published_at"] = local.strftime("%Y-%m-%d %H:%M")
            if reason == "ok_assumed_seoul":
                article["published_at_tz_assumed"] = True
            eligible.append(article)

    print("[news_fetcher] 1차 검색 (검색 분야 / 제목 / 발행일 원본)")
    for category, queries in CATEGORY_QUERIES.items():
        for query in queries:
            collect(category, query)

    groups = _unique_by_category(eligible)
    first_count = attempted
    all_tavily_failed = (first_count == failed)
    print(f"[news_fetcher] Tavily 1차 결과 {received.total()}건 / 기준일 {on_date.total()}건 / "
          f"재분류·중복 제거 후 {sum(map(len, groups.values()))}건")
    # '후보 개수'만으로는 장 마감·오후 보도를 놓칠 수 있으므로 시각 분포도 확인한다.
    def needs_more(category: str) -> bool:
        items = groups[category]
        return (len(items) < RSS_MINIMUM[category]
                or not any(_recency_hour(a) >= 9 for a in items))

    def supplement(category: str, label: str, url: str, publisher: str = "") -> None:
        nonlocal groups
        start = attempted
        before = on_date.total()
        old = sum(map(len, groups.values()))
        collect(category, label, feed_url=url, publisher=publisher)
        if start == attempted:
            return
        groups = _unique_by_category(eligible)
        print(f"[news_fetcher] 보완 검색 [{label}] 기준일 {on_date.total()-before}건 / "
              f"중복 제거 후 전체 순증 {sum(map(len, groups.values()))-old}건")

    # 피드 1개를 읽을 때마다 분야별 건수와 시각을 다시 검사한다.
    for section, categories, feeds in PUBLISHER_FEEDS:
        for publisher, url in feeds:
            if not any(needs_more(cat) for cat in categories):
                break
            supplement(section, publisher + " " + section, url, publisher)

    print(f"[news_fetcher] 검색 요청 {attempted}회 (Tavily {first_count}회, RSS {attempted-first_count}회, 실패 {failed}회)")
    if failed == attempted:
        raise NewsFetchError("모든 뉴스 검색 요청이 실패했습니다. 검색 API 설정 및 사용량을 확인하세요.")

    if all_tavily_failed and not eligible:
        raise NewsFetchError("Tavily 요청 전면 실패 후 RSS에서도 기준일 후보를 확보하지 못했습니다.")
    date_counts.setdefault(target_date.date().isoformat(), 0)
    print(f"[news_fetcher] 기준일 후보 (중복 제거 후) KST 00~09시 미만 "
          f"{sum(_recency_hour(a) < 9 for items in groups.values() for a in items)}건 / "
          f"09~24시 미만 {sum(_recency_hour(a) >= 9 for items in groups.values() for a in items)}건")
    print(
        "[news_fetcher] 날짜별 수집 건수 (KST, 날짜필터·중복제거 전): "
        + ", ".join(f"{day} {count}건" for day, count in sorted(date_counts.items()))
    )
    print(f"[news_fetcher] 날짜필터 후: 실제 전일({target_date:%Y-%m-%d}) 뉴스 {on_date.total()}건 (검색결과 {received.total()}건 중)")
    print("[news_fetcher] 제외 이유별 집계: " + ", ".join(
        f"{reason} {reasons[reason]}건" for reason in ("네이버 블로그", "published_date 없음", "날짜 파싱 실패", "날짜 범위 밖")
    ))
    if moved:
        print("[news_fetcher] 분야 재분류 (중복 제거 전): " + ", ".join(
            f"{src}→{dst} {count}건" for (src, dst), count in sorted(moved.items())
        ))
    for cat in CATEGORY_PRIORITY_ORDER:
        print(f"[news_fetcher] [{cat}] 날짜필터 {received[cat]}건 → {on_date[cat]}건 / "
              f"관련성 제외 {rejected[cat]}건 / 재분류·중복 제거 후 {len(groups[cat])}건")
    deduped_total = sum(map(len, groups.values()))
    print(f"[news_fetcher] 관련성 통과 {len(eligible)}건 → 중복제거 후 {deduped_total}건")
    if deduped_total < TARGET_MIN_POOL_SIZE:
        print(f"[news_fetcher] 참고: 유효 후보가 {TARGET_MIN_POOL_SIZE}건 미만입니다. 검색 실패 및 제외 집계를 확인하세요.")
    elif deduped_total < TARGET_GOOD_POOL_SIZE:
        print(f"[news_fetcher] 참고: 중복제거 후 후보 풀 {deduped_total}건 (권장 {TARGET_GOOD_POOL_SIZE}건).")

    final_candidates: list[dict] = []
    for category in CATEGORY_PRIORITY_ORDER:
        articles = groups[category]
        cap = CATEGORY_CANDIDATE_CAPS.get(category, 0)
        articles.sort(key=lambda a: _candidate_score(a, category), reverse=True)
        selected = articles[:cap]
        final_candidates.extend(selected)
        if articles:
            print(
                f"[news_fetcher]   Python 후보 축소 - {category}: "
                f"{len(articles)}건 중 상위 {len(selected)}건 선정 (카테고리 캡 {cap}건)"
            )

    total = len(final_candidates)
    assert total <= TOTAL_CANDIDATE_CAP, (
        f"카테고리별 캡의 합({TOTAL_CANDIDATE_CAP})을 초과했습니다 - 캡 설정을 확인하세요 (실제 {total}건)."
    )
    print(f"[news_fetcher] AI 전달 후보: {total}건 (카테고리 캡 합계 {TOTAL_CANDIDATE_CAP}건 이내)")

    for cat in CATEGORY_PRIORITY_ORDER:
        count = sum(1 for a in final_candidates if a["category"] == cat)
        print(f"[news_fetcher]   - {cat}: {count}건")

    print(f"[news_fetcher] RSS 제목만 확보된 후보: {sum(bool(a.get('headline_only')) for a in final_candidates)}건")
    for article in final_candidates:
        print(
            f"[news_fetcher] AI 전달 [{article['category']}] {article['published_at']} / "
            f"{article['source']!r} / {article['title']!r}"
        )
    return final_candidates