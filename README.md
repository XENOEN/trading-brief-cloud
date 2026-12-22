# 트레이딩 시황 브리핑 — 100% 클라우드 자동 수집 (`trading-brief-cloud`)

**집 데스크탑 PC가 완전히 꺼져 있어도**, 무료 **GitHub Actions** 클라우드 서버가 매일 화~토 오전 **08:15 KST** *(1차)* 및 **08:40 KST** *(백업, 오전 9시 회원 전용 전환 전)*에 자동으로 유튜브 영상을 확인·요약하고 스마트폰 앱용 JSON 파일을 업데이트합니다.

---

## 전체 동작 구조 (유지비 0원)

```text
[GitHub 클라우드 서버 — 화~토 오전 08:15 / 08:40 KST 자동 실행]
  1) 한경 글로벌마켓 라이브(/streams) → 김현석의 월나우 무료 자막 수집
  2) Bloomberg Television → Bloomberg Surveillance 최신 본방송 자막·챕터 수집
  3) Gemini API(gemini-2.5-flash)로 한국어 트레이딩 시황 보고서 JSON 생성
  4) docs/trading_brief_feed.json 자동 커밋·푸시
        ↓
[내 스마트폰 앱 (트레이딩 시황 브리핑)]
  5) 앱 열기 또는 새로고침(↻) → GitHub Raw URL에서 최신 JSON 즉시 반영!
```

---

## 초기 1회 설정 방법 (3분 완료)

### 1단계: 무료 Gemini API 키 발급
1. [Google AI Studio API 키 페이지](https://aistudio.google.com/apikey)에 구글 계정으로 로그인합니다.
2. **Create API key(API 키 만들기)** 버튼을 눌러 발급된 키(`AIza...`)를 복사해 둡니다.

### 2단계: GitHub 저장소 생성 및 업로드
1. [GitHub](https://github.com)에 로그인하고 새 저장소(예: `trading-brief-cloud`, **Public** 선택 시 안드로이드 앱에서 별도 로그인 없이 바로 JSON 열람 가능)를 만듭니다.
2. 이 폴더(`trading-brief-cloud`)의 파일 전체를 업로드합니다.
3. 저장소 상단 **Settings(설정) → Secrets and variables → Actions → New repository secret**에서 아래 비밀키를 등록합니다.
   * Name: `GEMINI_API_KEY`
   * Secret: 1단계에서 복사한 Gemini API 키

### 3단계: 테스트 실행 및 스마트폰 앱 연결
1. GitHub 저장소 상단 **Actions** 탭 → **Daily Trading Brief Cloud Collector** → **Run workflow** 버튼을 눌러 바로 1회 테스트 실행합니다.
2. 안드로이드 앱 상단의 **구름 아이콘(동기화 설정)**에 아래 주소를 입력하고 **저장 후 지금 동기화**를 누르면 끝입니다!
   ```text
   https://raw.githubusercontent.com/<내_GitHub_아이디>/trading-brief-cloud/main/docs/trading_brief_feed.json
   ```
   *(원하시면 이 주소를 아예 앱 기본값으로 고정한 v1.2 APK도 바로 빌드해 드립니다!)*
