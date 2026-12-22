"""
트레이딩 시황 브리핑 클라우드 자동 수집기 (GitHub Actions 전용)

동작 방식 (PC 전원 꺼짐 상태에서도 100% 클라우드 자동 실행):
1. 한경 글로벌마켓 라이브 탭(/streams)에서 오늘 날짜 [김현석의 월나우-MM월DD일] 영상 확인
   - 오전 9시(KST) 무료 구간일 때 한국어 자막 수집 -> Gemini API로 구조화 보고서 생성
   - 이미 회원 전용이면 유료 벽을 우회하지 않고 공개 제목 메타데이터만 안전하게 기록
2. Bloomberg Television 공식 풀방송 재생목록 / 동영상 탭에서 최신 Bloomberg Surveillance 본방송(~2시간 24분) 확인
   - 챕터 목차 + 영어 자막 수집 -> Gemini API로 쉬운 한국어 트레이딩 시황 보고서 생성
3. docs/trading_brief_feed.json 병합 업데이트 + reports/daily/ 마크다운 아카이브 저장
   - 스마트폰 안드로이드 앱(v1.1+)이 이 JSON 주소를 자동으로 내려받아 매일 새 날짜를 표시합니다.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from youtube_transcript_api import YouTubeTranscriptApi

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent
FEED_PATH = ROOT_DIR / "docs" / "trading_brief_feed.json"
REPORTS_DIR = ROOT_DIR / "reports" / "daily"

BLOOMBERG_PLAYLIST_URL = (
    "https://www.youtube.com/playlist?list=PLGaYlBJIOoa-qaI1saEniG3cR9V0Mu-PE"
)
BLOOMBERG_VIDEOS_URL = "https://www.youtube.com/@markets/videos"
HANKYUNG_STREAMS_URL = (
    "https://www.youtube.com/@%ED%95%9C%EA%B2%BD%EA%B8%80%EB%A1%9C%EB%B2%8C%EB%A7%88%EC%BC%93/streams"
)

WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]


def format_korean_date(iso_date: str) -> tuple[str, str]:
    dt = datetime.strptime(iso_date, "%Y-%m-%d")
    return f"{dt.month}월 {dt.day:02d}일", WEEKDAYS_KO[dt.weekday()]


def format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "정보 없음"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def run_ytdlp_json(url: str, flat: bool = True, max_items: int = 8) -> list[dict[str, Any]]:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--dump-json",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end",
        str(max_items),
    ]
    if flat:
        cmd.append("--flat-playlist")
    cmd.append(url)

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


def fetch_video_metadata(video_url: str) -> dict[str, Any] | None:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--dump-single-json",
        "--no-warnings",
        "--skip-download",
        video_url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    stderr_lower = proc.stderr.lower()
    if proc.returncode != 0:
        if "members-only" in stderr_lower or "join this channel" in stderr_lower:
            return {"_members_only": True, "_error": proc.stderr.strip()}
        print(f"[WARN] yt-dlp metadata failed for {video_url}: {proc.stderr[:300]}")
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


def fetch_transcript_text(video_id: str, preferred_langs: list[str]) -> str:
    # 1차 시도: youtube-transcript-api
    try:
        api = YouTubeTranscriptApi()
        fetched = api.fetch(video_id, languages=preferred_langs)
        lines = [snippet.text.strip() for snippet in fetched if snippet.text and snippet.text.strip()]
        if lines:
            return " ".join(lines)
    except Exception as exc:
        print(f"[INFO] youtube-transcript-api fallback for {video_id}: {exc}")

    # 2차 시도: yt-dlp 자막 파일 추출 (자동 생성 자막 포함)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            lang_arg = ",".join(preferred_langs)
            cmd = [
                sys.executable,
                "-m",
                "yt_dlp",
                "--skip-download",
                "--write-sub",
                "--write-auto-sub",
                "--sub-lang",
                lang_arg,
                "--sub-format",
                "vtt/srv1/best",
                "--output",
                str(Path(tmpdir) / "%(id)s.%(ext)s"),
                f"https://www.youtube.com/watch?v={video_id}",
            ]
            subprocess.run(cmd, capture_output=True, text=True, check=False)
            for sub_file in sorted(Path(tmpdir).glob(f"{video_id}.*")):
                raw = sub_file.read_text(encoding="utf-8", errors="ignore")
                cleaned = re.sub(r"WEBVTT.*?\n\n", "", raw, flags=re.S)
                cleaned = re.sub(r"\d{2}:\d{2}:\d{2}\.\d{3}\s*-->.*?\n", "", cleaned)
                cleaned = re.sub(r"<[^>]+>", "", cleaned)
                lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
                dedup: list[str] = []
                for ln in lines:
                    if not dedup or dedup[-1] != ln:
                        dedup.append(ln)
                if dedup:
                    return " ".join(dedup)
    except Exception as exc:
        print(f"[WARN] yt-dlp subtitle fallback failed for {video_id}: {exc}")

    return ""


def parse_bloomberg_date(meta: dict[str, Any], fallback_iso: str) -> str:
    title = meta.get("title", "")
    m = re.search(r"(\d{1,2})/(\d{1,2})/(20\d{2})", title)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{year:04d}-{month:02d}-{day:02d}"
    upload_date = meta.get("upload_date", "")
    if re.fullmatch(r"\d{8}", str(upload_date)):
        s = str(upload_date)
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return fallback_iso


def parse_hankyung_date(title: str, fallback_iso: str) -> str:
    m = re.search(r"(\d{1,2})월\s*(\d{1,2})일", title)
    if m:
        now_kst = datetime.now(KST)
        month, day = int(m.group(1)), int(m.group(2))
        year = now_kst.year
        return f"{year:04d}-{month:02d}-{day:02d}"
    return fallback_iso


def summarize_with_gemini(
    *,
    channel_id: str,
    channel_label: str,
    report_id: str,
    iso_date: str,
    video_title: str,
    video_url: str,
    duration: str,
    description: str,
    transcript: str,
    is_members_only: bool,
) -> dict[str, Any]:
    display_date, weekday_ko = format_korean_date(iso_date)
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"

    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 환경 변수가 설정되지 않았습니다. GitHub Secrets에 추가해 주세요.")

    client = genai.Client(api_key=api_key)

    # 자막이 너무 길면 앞·중간·뒤 핵심 구간을 고르게 발췌 (최대 ~45,000자)
    trimmed_transcript = transcript
    if len(trimmed_transcript) > 45000:
        part = 15000
        mid = len(trimmed_transcript) // 2
        trimmed_transcript = (
            trimmed_transcript[:part]
            + "\n...[중간 생략]...\n"
            + trimmed_transcript[mid - part // 2 : mid + part // 2]
            + "\n...[후반부]...\n"
            + trimmed_transcript[-part:]
        )

    prompt = f"""
당신은 한국 개인 투자자를 위한 전문 매크로·미국증시 트레이딩 애널리스트입니다.
아래 유튜브 방송 정보를 분석하여 **반드시 한국어**로 구조화된 일간 트레이딩 시황 JSON을 생성하세요.
영어 금융 용어(PPI, CPI, FOMC, Multiple, CapEx, Hyperscaler 등)가 나오면 괄호 안에 알기 쉬운 한국어 풀이를 함께 적으세요.
방송 내용에 없는 수치를 지어내지 마세요.

[방송 메타데이터]
- 채널: {channel_label} ({channel_id})
- 날짜: {iso_date} ({display_date}, {weekday_ko}요일)
- 영상 제목: {video_title}
- 영상 주소: {video_url}
- 길이: {duration}
- 회원 전용 여부: {is_members_only}

[영상 설명란 / 챕터]
{description[:8000]}

[방송 자막 발췌]
{trimmed_transcript if trimmed_transcript else "(자막 없음 — 제목과 설명란 정보만으로 보수적으로 정리하고, 자막 미수집 사실을 명시하세요.)"}

아래 JSON 스키마를 정확히 지켜서 반환하세요:
{{
  "sentiment": "짧은 한국어 시장 심리 표현 (예: 강세·반등, 혼조·경계, 매파경계·조정, 회원 전용(제목만 기록))",
  "sentimentType": "BULLISH | CAUTIOUS | BEARISH | INFO 중 정확히 하나",
  "keywords": ["핵심키워드1", "핵심키워드2", "핵심키워드3", "핵심키워드4", "핵심키워드5"],
  "summaryPoints": ["핵심 요약 1", "핵심 요약 2", "핵심 요약 3"],
  "macroIndicators": [
    {{"name": "지표 또는 핵심 이벤트명", "actual": "발표 수치 또는 핵심 사실", "impact": "시장 해석 및 영향"}}
  ],
  "bullPoints": ["강세/긍정 논리 1", "강세/긍정 논리 2"],
  "bearPoints": ["신중/리스크 논리 1", "신중/리스크 논리 2"],
  "guestHighlights": [
    {{"timestamp": "00:00:00 또는 시간대", "guest": "게스트 이름(소속)", "summary": "핵심 발언 1줄 요약"}}
  ],
  "checkpoints": ["트레이딩 실전 체크포인트 1", "트레이딩 실전 체크포인트 2"]
}}
""".strip()

    resp = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
        ),
    )

    parsed = json.loads(resp.text)
    sentiment_type = str(parsed.get("sentimentType", "CAUTIOUS")).upper()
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
        "sentiment": parsed.get("sentiment", "혼조·관찰"),
        "sentimentType": sentiment_type,
        "keywords": parsed.get("keywords", [])[:6],
        "summaryPoints": parsed.get("summaryPoints", []),
        "macroIndicators": parsed.get("macroIndicators", []),
        "bullPoints": parsed.get("bullPoints", []),
        "bearPoints": parsed.get("bearPoints", []),
        "guestHighlights": parsed.get("guestHighlights", [])[:8],
        "checkpoints": parsed.get("checkpoints", []),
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
    print("[1/2] Bloomberg Surveillance 최신 본방송 확인 중...")
    candidates = run_ytdlp_json(BLOOMBERG_PLAYLIST_URL, flat=True, max_items=5)
    if not candidates:
        candidates = run_ytdlp_json(BLOOMBERG_VIDEOS_URL, flat=True, max_items=15)

    target_entry = None
    for item in candidates:
        duration = item.get("duration") or 0
        title = item.get("title") or ""
        if duration >= 6000 or "Bloomberg Surveillance" in title:
            target_entry = item
            break

    if not target_entry:
        print("[INFO] 적합한 Bloomberg Surveillance 본방송을 찾지 못했습니다.")
        return None

    vid = target_entry.get("id")
    video_url = f"https://www.youtube.com/watch?v={vid}"
    meta = fetch_video_metadata(video_url) or target_entry

    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    iso_date = parse_bloomberg_date(meta, today_kst)
    report_id = f"bbg_{iso_date.replace('-', '_')}"

    if not force_refresh and report_id in existing_reports and not existing_reports[report_id].get("isMembersOnly"):
        print(f"[SKIP] Bloomberg {iso_date} ({report_id}) 이미 수집 완료되어 건너뜁니다.")
        return None

    transcript = fetch_transcript_text(vid, preferred_langs=["en", "en-US", "en-GB"])
    print(f"[INFO] Bloomberg {iso_date} ({vid}) 자막 길이: {len(transcript)}자")

    return summarize_with_gemini(
        channel_id="bloomberg_surveillance",
        channel_label="Bloomberg Television — Bloomberg Surveillance",
        report_id=report_id,
        iso_date=iso_date,
        video_title=meta.get("title") or target_entry.get("title") or f"Bloomberg Surveillance {iso_date}",
        video_url=video_url,
        duration=format_duration(meta.get("duration") or target_entry.get("duration")),
        description=meta.get("description") or "",
        transcript=transcript,
        is_members_only=False,
    )


def collect_today_hankyung(existing_reports: dict[str, dict[str, Any]], force_refresh: bool) -> dict[str, Any] | None:
    print("[2/2] 한경 글로벌마켓 '김현석의 월나우' 최신 방송 확인 중...")
    entries = run_ytdlp_json(HANKYUNG_STREAMS_URL, flat=True, max_items=10)

    target = None
    for item in entries:
        title = item.get("title") or ""
        if "월나우" in title:
            target = item
            break

    if not target:
        print("[INFO] 한경 글로벌마켓 라이브 탭에서 월나우 영상을 찾지 못했습니다.")
        return None

    vid = target.get("id")
    title = target.get("title") or ""
    video_url = f"https://www.youtube.com/watch?v={vid}"
    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    iso_date = parse_hankyung_date(title, today_kst)
    report_id = f"hk_{iso_date.replace('-', '_')}"

    # 이미 무료 구간 본문까지 정상 수집된 날짜라면 08:40 백업 실행에서 건너뜀
    existing = existing_reports.get(report_id)
    if not force_refresh and existing and not existing.get("isMembersOnly"):
        print(f"[SKIP] 한경 월나우 {iso_date} ({report_id}) 이미 본문 수집 완료되어 건너뜁니다.")
        return None

    meta = fetch_video_metadata(video_url)
    is_members_only = False
    description = ""
    duration_sec = target.get("duration")

    if meta is None or meta.get("_members_only"):
        is_members_only = True
        print(f"[INFO] 한경 월나우 {iso_date} ({vid}) 현재 회원 전용 상태 — 제목 메타데이터만 안전 기록.")
        transcript = ""
    else:
        availability = str(meta.get("availability") or "").lower()
        if "subscriber" in availability or "member" in availability:
            is_members_only = True
            transcript = ""
        else:
            description = meta.get("description") or ""
            duration_sec = meta.get("duration") or duration_sec
            transcript = fetch_transcript_text(vid, preferred_langs=["ko", "ko-KR"])
            print(f"[INFO] 한경 월나우 {iso_date} ({vid}) 자막 길이: {len(transcript)}자")

    # 이미 회원 전용으로 기록돼 있는데 지금도 여전히 회원 전용이면 중복 커밋 방지
    if not force_refresh and existing and existing.get("isMembersOnly") and is_members_only:
        print(f"[SKIP] 한경 월나우 {iso_date} 이미 회원 전용 메타데이터가 기록되어 있습니다.")
        return None

    return summarize_with_gemini(
        channel_id="hankyung_wallnow",
        channel_label="한경 글로벌마켓 — 김현석의 월나우",
        report_id=report_id,
        iso_date=iso_date,
        video_title=title,
        video_url=video_url,
        duration=format_duration(duration_sec),
        description=description,
        transcript=transcript,
        is_members_only=is_members_only,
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
