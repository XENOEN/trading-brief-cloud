"""
트레이딩 시황 브리핑 클라우드 자동 수집기 (GitHub Actions 전용)

클라우드 IP 차단 및 무료 Gemini API 할당량 최적화 파이프라인:
1. Bloomberg Surveillance:
   - 공식 YouTube Atom RSS 피드(풀방송 재생목록)로 최신 본방송 URL·제목·전체 챕터/게스트 설명 추출
   - Gemini API(무료 티어 호환 모드)로 한국어 트레이딩 시황 보고서 JSON 생성
2. 한경 글로벌마켓 (김현석의 월나우):
   - 채널 라이브 탭(/streams)에서 가장 최신 날짜의 '[김현석의 월나우-MM월DD일]' 영상 탐지
   - 오전 9시(KST) 이전 무료 구간에는 Gemini API의 공식 YouTube URL 직접 분석(Part.from_uri) 시도
   - 이미 회원 전용 전환 시 유료 벽을 우회하지 않고 공개 제목 기반 안전 메타데이터 생성
3. docs/trading_brief_feed.json 병합 저장 + reports/daily/ 마크다운 아카이브 저장
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from google import genai
from google.genai import types

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent
FEED_PATH = ROOT_DIR / "docs" / "trading_brief_feed.json"
REPORTS_DIR = ROOT_DIR / "reports" / "daily"

BLOOMBERG_PLAYLIST_ID = "PLGaYlBJIOoa-qaI1saEniG3cR9V0Mu-PE"
BLOOMBERG_RSS_URL = f"https://www.youtube.com/feeds/videos.xml?playlist_id={BLOOMBERG_PLAYLIST_ID}"
BLOOMBERG_PLAYLIST_URL = f"https://www.youtube.com/playlist?list={BLOOMBERG_PLAYLIST_ID}"
HANKYUNG_STREAMS_URL = (
    "https://www.youtube.com/@%ED%95%9C%EA%B2%BD%EA%B8%80%EB%A1%9C%EB%B2%8C%EB%A7%88%EC%BC%93/streams"
)

WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]
DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash",
]


def format_korean_date(iso_date: str) -> tuple[str, str]:
    dt = datetime.strptime(iso_date, "%Y-%m-%d")
    return f"{dt.month}월 {dt.day:02d}일", WEEKDAYS_KO[dt.weekday()]


def format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "2:24:00"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def run_ytdlp_flat(url: str, max_items: int = 20) -> list[dict[str, Any]]:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--flat-playlist",
        "--dump-json",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end",
        str(max_items),
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    items: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return items


def fetch_bloomberg_from_rss() -> list[dict[str, Any]]:
    resp = requests.get(
        BLOOMBERG_RSS_URL,
        headers={"User-Agent": "TradingBriefCloud/1.2"},
        timeout=20,
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    entries: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns):
        vid = entry.findtext("yt:videoId", default="", namespaces=ns).strip()
        title = entry.findtext("atom:title", default="", namespaces=ns).strip()
        published = entry.findtext("atom:published", default="", namespaces=ns).strip()
        desc_el = entry.find("media:group/media:description", ns)
        description = desc_el.text.strip() if desc_el is not None and desc_el.text else ""
        if vid:
            entries.append(
                {
                    "id": vid,
                    "title": title,
                    "published": published,
                    "description": description,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                }
            )
    return entries


def parse_bloomberg_date(title: str, published: str, fallback_iso: str) -> str:
    m = re.search(r"(\d{1,2})/(\d{1,2})/(20\d{2})", title)
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    if published and len(published) >= 10:
        return published[:10]
    return fallback_iso


def parse_hankyung_date(title: str, fallback_iso: str) -> str:
    m = re.search(r"(\d{1,2})월\s*(\d{1,2})일", title)
    if m:
        now_kst = datetime.now(KST)
        month, day = int(m.group(1)), int(m.group(2))
        year = now_kst.year
        if now_kst.month == 1 and month == 12:
            year -= 1
        return f"{year:04d}-{month:02d}-{day:02d}"
    return fallback_iso


def extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fenced:
        text = fenced.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def build_report_prompt(
    *,
    channel_id: str,
    channel_label: str,
    iso_date: str,
    display_date: str,
    weekday_ko: str,
    video_title: str,
    video_url: str,
    duration: str,
    description: str,
    is_members_only: bool,
    used_native_video: bool,
) -> str:
    mode_note = (
        "첨부된 유튜브 영상을 직접 분석하여 한국어로 정확하게 정리하세요."
        if used_native_video
        else (
            "이 방송은 현재 회원 전용(Members only) 상태이므로 유료 본문을 추측하지 말고, 공개된 제목을 바탕으로 핵심 키워드와 관전 포인트를 보수적으로 정리하세요. summaryPoints 첫 항목에 오전 9시 이후 회원 전용 전환으로 제목 기반 요약임을 명시하세요."
            if is_members_only
            else "아래 영상의 공식 챕터·게스트 목차와 제목 정보를 충실히 해석하여 한국 개인 투자자가 한눈에 이해할 수 있는 일간 트레이딩 시황 보고서를 작성하세요. 설명란에 없는 가짜 수치는 절대 지어내지 마세요."
        )
    )

    return f"""
당신은 한국 개인 투자자를 위한 전문 매크로·미국증시 트레이딩 애널리스트입니다.
{mode_note}

필수 작성 규칙:
- 모든 텍스트는 자연스럽고 쉬운 **한국어**로 작성하세요.
- 영어 금융 용어(PPI, CPI, FOMC, ECB, Multiple, CapEx, Hyperscaler 등)가 나오면 괄호 안에 쉬운 한국어 풀이를 함께 적으세요.
- 설명란·제목·영상에 없는 가짜 수치를 지어내지 마세요.
- 반드시 아래 JSON 형식 **하나만** 출력하세요.

[방송 정보]
- 채널: {channel_label} ({channel_id})
- 날짜: {iso_date} ({display_date}, {weekday_ko}요일)
- 영상 제목: {video_title}
- 영상 주소: {video_url}
- 길이: {duration}

[영상 공식 설명 / 챕터 목차]
{description[:9000] if description else "(설명란 정보 없음)"}

출력 JSON 스키마:
{{
  "sentiment": "짧은 한국어 시장 심리 표현 (예: 강세·반등, 혼조·경계, 매파경계·조정, 회원 전용 (제목만 기록))",
  "sentimentType": "BULLISH | CAUTIOUS | BEARISH | INFO 중 정확히 하나",
  "keywords": ["키워드1", "키워드2", "키워드3", "키워드4", "키워드5"],
  "summaryPoints": ["핵심 요약 1", "핵심 요약 2", "핵심 요약 3"],
  "macroIndicators": [
    {{"name": "핵심 주제 또는 이벤트명", "actual": "방송 제목/챕터에서 확인된 핵심 사실", "impact": "시장 해석 및 트레이딩 관전 포인트"}}
  ],
  "bullPoints": ["강세/긍정 논리 1", "강세/긍정 논리 2"],
  "bearPoints": ["신중/리스크 논리 1", "신중/리스크 논리 2"],
  "guestHighlights": [
    {{"timestamp": "00:00:00", "guest": "게스트 이름 (소속)", "summary": "다룬 주제 1줄 한국어 설명"}}
  ],
  "checkpoints": ["트레이딩 실전 체크포인트 1", "트레이딩 실전 체크포인트 2"]
}}
""".strip()


def build_deterministic_fallback_report(
    *,
    channel_id: str,
    report_id: str,
    iso_date: str,
    display_date: str,
    weekday_ko: str,
    video_title: str,
    video_url: str,
    duration: str,
    description: str,
    is_members_only: bool,
) -> dict[str, Any]:
    """Gemini API 일시적 할당량 소진 시에도 공식 챕터/제목 메타데이터를 손실 없이 구조화해 저장합니다."""
    chapters: list[dict[str, str]] = []
    for line in description.splitlines():
        m = re.match(r"^\s*(\d{2}:\d{2}:\d{2})\s*[-–]\s*(.+?)\s*$", line)
        if m:
            chapters.append({"timestamp": m.group(1), "guest": m.group(2), "summary": "공식 방송 챕터"})

    summary = [
        f"원본 영상 '{video_title}'의 공식 메타데이터 및 챕터({len(chapters)}개)를 자동 수집했습니다."
    ]
    if is_members_only:
        summary.insert(0, "오전 9시 이후 회원 전용 전환 상태여서 공개 제목 메타데이터만 안전하게 기록했습니다.")
    else:
        summary.append("Gemini API 할당량 제한으로 자동 AI 요약 대신 공식 챕터 목차를 우선 저장했습니다. (Google AI Studio 할당량 확인 후 재실행 가능)")

    return {
        "id": report_id,
        "channelId": channel_id,
        "date": iso_date,
        "weekdayKo": weekday_ko,
        "displayDate": display_date,
        "videoTitle": video_title,
        "videoUrl": video_url,
        "duration": duration,
        "sentiment": "회원 전용 (제목만 기록)" if is_members_only else "자동수집 (챕터 목차)",
        "sentimentType": "INFO",
        "keywords": ["자동수집", "공식챕터", display_date.replace(" ", "")],
        "summaryPoints": summary,
        "macroIndicators": [
            {
                "name": "방송 핵심 헤드라인",
                "actual": video_title,
                "impact": "상단 '유튜브 원본 영상 바로 보기' 버튼에서 전체 방송을 확인하세요.",
            }
        ],
        "bullPoints": [],
        "bearPoints": [],
        "guestHighlights": chapters[:10],
        "checkpoints": ["Google AI Studio에서 Gemini API 무료/유료 할당량 상태를 확인하면 AI 한국어 요약이 자동 활성화됩니다."],
        "isMembersOnly": is_members_only,
        "isUserAdded": False,
    }


def generate_report_via_gemini(
    *,
    channel_id: str,
    channel_label: str,
    report_id: str,
    iso_date: str,
    video_title: str,
    video_url: str,
    duration: str,
    description: str,
    try_native_video: bool,
) -> dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    configured_model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    display_date, weekday_ko = format_korean_date(iso_date)

    if not api_key:
        print(f"[WARN] GEMINI_API_KEY 미설정 — {report_id} 챕터 메타데이터 폴백 저장")
        return build_deterministic_fallback_report(
            channel_id=channel_id,
            report_id=report_id,
            iso_date=iso_date,
            display_date=display_date,
            weekday_ko=weekday_ko,
            video_title=video_title,
            video_url=video_url,
            duration=duration,
            description=description,
            is_members_only=False,
        )

    client = genai.Client(api_key=api_key)
    candidate_models = list(dict.fromkeys([configured_model] + FALLBACK_MODELS))

    is_members_only = False
    raw_text = ""

    # 1) 한경 월나우 무료 구간: Gemini 공식 YouTube URL 직접 분석 우선 시도
    if try_native_video:
        try:
            prompt = build_report_prompt(
                channel_id=channel_id,
                channel_label=channel_label,
                iso_date=iso_date,
                display_date=display_date,
                weekday_ko=weekday_ko,
                video_title=video_title,
                video_url=video_url,
                duration=duration,
                description=description,
                is_members_only=False,
                used_native_video=True,
            )
            resp = client.models.generate_content(
                model=candidate_models[0],
                contents=[
                    types.Part.from_uri(file_uri=video_url, mime_type="video/mp4"),
                    prompt,
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                ),
            )
            if resp.text and resp.text.strip():
                raw_text = resp.text
                print(f"[INFO] {report_id}: Gemini 공식 YouTube 영상 직접 분석 성공 ({candidate_models[0]})")
        except Exception as exc:
            print(f"[INFO] {report_id}: YouTube 직접 분석 불가(회원 전용 전환 등): {str(exc)[:180]}")
            is_members_only = True

    # 2) 무료 티어 호환 텍스트 JSON 생성 (Google Search 그라운딩 미사용 -> 무료 할당량 호환!)
    if not raw_text:
        prompt = build_report_prompt(
            channel_id=channel_id,
            channel_label=channel_label,
            iso_date=iso_date,
            display_date=display_date,
            weekday_ko=weekday_ko,
            video_title=video_title,
            video_url=video_url,
            duration=duration,
            description=description,
            is_members_only=is_members_only,
            used_native_video=False,
        )
        for model_name in candidate_models:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                if resp.text and resp.text.strip():
                    raw_text = resp.text
                    print(f"[SUCCESS] {report_id}: Gemini 한국어 보고서 생성 완료 (모델: {model_name}, {len(raw_text)}자)")
                    break
            except Exception as exc:
                print(f"[WARN] {report_id}: 모델 {model_name} 호출 실패: {str(exc)[:220]}")

    if not raw_text:
        print(f"[WARN] {report_id}: 모든 Gemini 모델 호출 실패 — 공식 챕터/제목 폴백 보고서로 안전 저장합니다.")
        return build_deterministic_fallback_report(
            channel_id=channel_id,
            report_id=report_id,
            iso_date=iso_date,
            display_date=display_date,
            weekday_ko=weekday_ko,
            video_title=video_title,
            video_url=video_url,
            duration=duration,
            description=description,
            is_members_only=is_members_only,
        )

    parsed = extract_json_object(raw_text)
    sentiment_type = str(parsed.get("sentimentType", "INFO" if is_members_only else "CAUTIOUS")).upper()
    if sentiment_type not in {"BULLISH", "CAUTIOUS", "BEARISH", "INFO"}:
        sentiment_type = "INFO" if is_members_only else "CAUTIOUS"

    return {
        "id": report_id,
        "channelId": channel_id,
        "date": iso_date,
        "weekdayKo": weekday_ko,
        "displayDate": display_date,
        "videoTitle": video_title,
        "videoUrl": video_url,
        "duration": duration,
        "sentiment": parsed.get("sentiment", "회원 전용 (제목만 기록)" if is_members_only else "혼조·관찰"),
        "sentimentType": sentiment_type,
        "keywords": list(parsed.get("keywords", []))[:6],
        "summaryPoints": list(parsed.get("summaryPoints", [])),
        "macroIndicators": list(parsed.get("macroIndicators", [])),
        "bullPoints": list(parsed.get("bullPoints", [])),
        "bearPoints": list(parsed.get("bearPoints", [])),
        "guestHighlights": list(parsed.get("guestHighlights", []))[:8],
        "checkpoints": list(parsed.get("checkpoints", [])),
        "isMembersOnly": is_members_only,
        "isUserAdded": False,
    }


def write_markdown_report(report: dict[str, Any]) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "bloomberg" if report["channelId"] == "bloomberg_surveillance" else "wallnow"
    out_path = REPORTS_DIR / f"{report['date']}_{suffix}.md"

    lines = [
        f"# [일간 시황 보고서] {report['date']} ({report['weekdayKo']}) — {report['channelId']}",
        "",
        f"* **출처 영상:** [{report['videoTitle']}]({report['videoUrl']})",
        f"* **영상 길이:** {report['duration']} | **시장 심리:** `{report['sentiment']}`",
        f"* **핵심 키워드:** " + " ".join(f"`#{k}`" for k in report.get("keywords", [])),
        "",
        "## 1. 오늘의 핵심 요약",
    ]
    for idx, pt in enumerate(report.get("summaryPoints", []), start=1):
        lines.append(f"{idx}. {pt}")

    if report.get("macroIndicators"):
        lines.extend(["", "## 2. 주요 경제지표 및 정책 이슈", "| 지표 / 이벤트 | 내용 | 시장 영향 |", "| :--- | :--- | :--- |"])
        for m in report["macroIndicators"]:
            lines.append(f"| {m.get('name','')} | {m.get('actual','')} | {m.get('impact','')} |")

    if report.get("bullPoints") or report.get("bearPoints"):
        lines.extend(["", "## 3. 강세(Bull) vs 신중/리스크(Bear)"])
        for b in report.get("bullPoints", []):
            lines.append(f"* **[강세]** {b}")
        for b in report.get("bearPoints", []):
            lines.append(f"* **[리스크]** {b}")

    if report.get("checkpoints"):
        lines.extend(["", "## 4. 트레이딩 체크포인트"])
        for c in report["checkpoints"]:
            lines.append(f"* {c}")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def collect_latest_bloomberg(existing_reports: dict[str, dict[str, Any]], force_refresh: bool) -> dict[str, Any] | None:
    print("[1/2] Bloomberg Surveillance 최신 본방송 확인 중 (공식 RSS)...")
    rss_entries: list[dict[str, Any]] = []
    try:
        rss_entries = fetch_bloomberg_from_rss()
    except Exception as exc:
        print(f"[WARN] RSS 조회 실패, yt-dlp flat-playlist 폴백: {exc}")

    latest = rss_entries[0] if rss_entries else None
    duration_str = "2:24:00"

    if latest is None:
        flat_items = run_ytdlp_flat(BLOOMBERG_PLAYLIST_URL, max_items=5)
        if not flat_items:
            print("[INFO] Bloomberg 본방송을 찾지 못했습니다.")
            return None
        first = flat_items[0]
        latest = {
            "id": first.get("id", ""),
            "title": first.get("title", ""),
            "published": "",
            "description": "",
            "url": f"https://www.youtube.com/watch?v={first.get('id', '')}",
        }
        duration_str = format_duration(first.get("duration"))
    else:
        flat_items = run_ytdlp_flat(BLOOMBERG_PLAYLIST_URL, max_items=3)
        for fi in flat_items:
            if fi.get("id") == latest["id"] and fi.get("duration"):
                duration_str = format_duration(fi.get("duration"))
                break

    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    iso_date = parse_bloomberg_date(latest["title"], latest["published"], today_kst)
    report_id = f"bbg_{iso_date.replace('-', '_')}"

    if not force_refresh and report_id in existing_reports and not existing_reports[report_id].get("isMembersOnly"):
        print(f"[SKIP] Bloomberg {iso_date} ({report_id}) 이미 수집 완료되어 건너뜁니다.")
        return None

    print(f"[INFO] Bloomberg {iso_date} ({latest['id']}) 설명란 길이: {len(latest['description'])}자")
    return generate_report_via_gemini(
        channel_id="bloomberg_surveillance",
        channel_label="Bloomberg Television — Bloomberg Surveillance",
        report_id=report_id,
        iso_date=iso_date,
        video_title=latest["title"],
        video_url=latest["url"],
        duration=duration_str,
        description=latest["description"],
        try_native_video=False,
    )


def collect_today_hankyung(existing_reports: dict[str, dict[str, Any]], force_refresh: bool) -> dict[str, Any] | None:
    print("[2/2] 한경 글로벌마켓 '김현석의 월나우' 최신 방송 확인 중...")
    entries = run_ytdlp_flat(HANKYUNG_STREAMS_URL, max_items=20)
    today_kst = datetime.now(KST).strftime("%Y-%m-%d")

    wallnow_candidates: list[tuple[str, dict[str, Any]]] = []
    for item in entries:
        title = item.get("title") or ""
        if "월나우" in title:
            iso_date = parse_hankyung_date(title, today_kst)
            wallnow_candidates.append((iso_date, item))

    if not wallnow_candidates:
        print("[INFO] 한경 글로벌마켓 라이브 탭에서 월나우 영상을 찾지 못했습니다.")
        return None

    wallnow_candidates.sort(key=lambda pair: pair[0], reverse=True)
    iso_date, target = wallnow_candidates[0]
    vid = target.get("id", "")
    title = target.get("title", "")
    video_url = f"https://www.youtube.com/watch?v={vid}"
    duration_str = format_duration(target.get("duration") or 2200)
    report_id = f"hk_{iso_date.replace('-', '_')}"

    existing = existing_reports.get(report_id)
    if not force_refresh and existing and not existing.get("isMembersOnly"):
        print(f"[SKIP] 한경 월나우 {iso_date} ({report_id}) 이미 무료 구간 본문 수집 완료되어 건너뜁니다.")
        return None

    print(f"[INFO] 한경 월나우 최신 회차 발견: {iso_date} ({vid}) — {title}")
    return generate_report_via_gemini(
        channel_id="hankyung_wallnow",
        channel_label="한경 글로벌마켓 — 김현석의 월나우",
        report_id=report_id,
        iso_date=iso_date,
        video_title=title,
        video_url=video_url,
        duration=duration_str,
        description="",
        try_native_video=True,
    )


def main() -> None:
    if not FEED_PATH.exists():
        raise FileNotFoundError(f"마스터 피드 파일이 없습니다: {FEED_PATH}")

    feed_data = json.loads(FEED_PATH.read_text(encoding="utf-8"))
    existing_reports: dict[str, dict[str, Any]] = {
        r["id"]: r for r in feed_data.get("reports", []) if "id" in r
    }
    force_refresh = os.environ.get("FORCE_REFRESH", "false").lower() == "true"

    new_reports: list[dict[str, Any]] = []

    try:
        bbg = collect_latest_bloomberg(existing_reports, force_refresh)
        if bbg:
            new_reports.append(bbg)
    except Exception as exc:
        print(f"[ERROR] Bloomberg 수집 실패: {exc}")

    try:
        hk = collect_today_hankyung(existing_reports, force_refresh)
        if hk:
            new_reports.append(hk)
    except Exception as exc:
        print(f"[ERROR] 한경 월나우 수집 실패: {exc}")

    if not new_reports:
        print("[DONE] 새로 추가·갱신된 보고서가 없습니다.")
        return

    for rep in new_reports:
        existing_reports[rep["id"]] = rep
        write_markdown_report(rep)
        print(f"[SAVED] {rep['id']} — {rep['displayDate']} ({rep['channelId']})")

    merged_list = sorted(
        existing_reports.values(),
        key=lambda r: (r.get("date", ""), r.get("channelId", "")),
        reverse=True,
    )
    feed_data["reports"] = merged_list

    FEED_PATH.write_text(
        json.dumps(feed_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[DONE] 총 {len(merged_list)}편 보고서를 {FEED_PATH}에 반영했습니다.")


if __name__ == "__main__":
    main()
