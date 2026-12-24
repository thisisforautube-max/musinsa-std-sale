# 🖤 디그샷(무탠다드) PWA (무신사 스탠다드 40%↑)

무신사 스탠다드(MUSINSA STANDARD) **남성 아울렛·특가 40% 이상** 상품 중 상의·아우터 **L(100)**, 하의 **32** 실재고가 있는 상품만 모아, 안드로이드 폰 홈 화면에 앱처럼 설치해 보는 웹앱(PWA)입니다.

- 상단 고정 헤더: 맨 왼쪽 위 **`🖤 디그샷(무탠다드)` 제목을 누르면 필터·정렬 초기화 + 맨 위로**
- **필터**: 카테고리(전체 · 아우터 · 니트 · 상의 · 하의) + 할인율 구간(전체 40%↑ · 50%↑ · 60%↑) + 모델명 검색
- **정렬 토글**: `할인율 높은순 ↕` ↔ `가격 낮은순 ↕` ↔ `가격 높은순 ↕` (기본 할인율 높은순, `sessionStorage`에 기억)
- 맨 위 **`*특이사항`**(전일 최종 스냅샷 대비 신규 40%↑ 진입 · 추가 가격 인하 · 품절·내려감, 작은 썸네일 포함)
- 카드: 사진·제목·카드 전체를 누르면 `https://www.musinsa.com/products/{goodsNo}` 바로 이동(별도 `상품 보기` 버튼 없음). 색상 옆 괄호에는 **보유 사이즈만** 표시하고, 색상 칩을 누르면 그 색상 상품 페이지로 바로 이동합니다.
- 같은 상품명·같은 정가·같은 판매가의 다른 색상은 **한 카드로 통합**, 같은 모델이라도 가격이 다르면 **별도 카드로 분리하되 정렬 안에서 같은 모델끼리 붙여서** 표시
- 라이트/다크 모드 자동 대응, 오프라인에서도 마지막 데이터 표시(Service Worker, `CACHE_NAME = 'musinsa-pwa-v6'`)

## 파일 구성

| 파일 | 설명 |
|---|---|
| `index.html` | PWA 본체 (화면·필터·정렬·렌더링) |
| `manifest.json` | 앱 이름/아이콘/standalone 설정 |
| `sw.js` | Service Worker (`data.json` 네트워크 우선, 정적 파일·썸네일 캐시) |
| `icon-192.png` · `icon-512.png` | 앱 아이콘 (🖤 + 40%↑) |
| `data.json` | 현재 40%↑ 재고 보유 카드 목록 + `*특이사항` |
| `prev_day_snapshot.json` | 전일 최종 기준 스냅샷 (19:00 최종 실행에서만 갱신) |
| `thumbs/` | 상품 썸네일 (160×160 JPEG, `{goodsNo}.jpg`) |
| `scrape.py` · `requirements.txt` | 수집 스크립트와 의존성 |
| `.github/workflows/update.yml` | 11:10·19:00 KST 자동 수집 → 커밋 → GitHub Pages 배포 |

## 수집 범위

- 무신사 스탠다드 브랜드 세일관(`isSale=true`) + 아울렛관(`category=107`)을 할인율순으로 순회
- 상의·아우터·바지 중 **할인율 40% 이상**, 남성·공용(**여성 제외**) — 무신사 스탠다드 자체 브랜드만(중소 브랜드 없음)
- 상품 옵션·재고 API로 타깃 사이즈 실재고 확인
  - 상의·아우터: **L(100)**
  - 바지: **32** (숫자 사이즈가 없는 S/M/L 체계 바지는 **M·L**)
- 재고가 없는 상품은 목록에서 빠지고, 전일 스냅샷에 있었다면 `*특이사항`의 **품절·내려감**에 올라갑니다.

## GitHub Pages로 배포하기

1. GitHub에 새 저장소(Public 권장, 예: `musinsa-std-sale`)를 만들고 **이 폴더의 내용을 전부 업로드**합니다. (웹에서 Add file → Upload files 또는 `git push`)
2. 저장소의 **Settings → Pages → Build and deployment → Source**를 **GitHub Actions**로 선택합니다.
3. 저장소의 **Actions** 탭 → `무신사 스탠다드 40%↑ 자동 갱신` → **Run workflow**를 한 번 실행합니다. (3~6분)
   - 끝나면 `https://<GitHub아이디>.github.io/<저장소이름>/` 주소로 열립니다. (Pages 설정 화면에도 주소가 표시됩니다)
4. Actions 실행 중 `git push`가 권한 오류로 실패하면 **Settings → Actions → General → Workflow permissions**를 **Read and write permissions**로 바꿔 주세요.
5. `.github/workflows/update.yml`은 GitHub App(`workflows` 권한 없음)으로 푸시되지 않으므로, 저장소 웹 UI에서 **Add file → Create new file** → 경로 `.github/workflows/update.yml`에 내용을 붙여 넣고 커밋합니다.

이후에는 매일 **11:10 · 19:00 KST**에 자동으로 돌아갑니다. (GitHub Actions 스케줄은 몇 분 늦게 시작될 수 있습니다)
- 11:10 실행: `data.json`만 갱신 (전일 최종 스냅샷은 어제 19:00 기준 유지)
- 19:00 실행: `data.json` 갱신 + `--finalize-day`로 `prev_day_snapshot.json`을 오늘 19:00 수집본으로 갱신
- 수동 실행 시 `finalize_day`를 켜면 19시 최종 실행처럼 스냅샷까지 갱신합니다.

## 안드로이드 '홈 화면에 추가' (3줄)

1. 크롬에서 배포 주소를 엽니다.
2. 오른쪽 위 **⋮ 메뉴 → 홈 화면에 추가**(또는 **앱 설치**) → **설치**를 누릅니다.
3. 홈 화면의 **디그샷(무탠다드)** 아이콘을 눌러 앱처럼 엽니다.

## 로컬에서 테스트하기

```bash
cd musinsa-pwa
python3 -m http.server 8000
# 브라우저에서 http://localhost:8000 열기
```

> `index.html`을 파일로 직접 열면(`file://`) 브라우저 보안 때문에 `data.json`을 못 읽습니다. 위처럼 간단한 정적 서버로 열어 주세요.

## 수동으로 수집하기

```bash
pip install -r requirements.txt
python3 scrape.py                # 11:10용: data.json만 갱신
python3 scrape.py --finalize-day # 19:00 최종용: data.json + prev_day_snapshot.json 갱신
```

- 후보(약 1,100여 개)의 옵션·재고를 상품별 2회 요청(동시 3개, 재시도 포함)으로 확인하므로 3~5분 정도 걸립니다. timeout-minutes는 30분으로 잡아 두었습니다.
- `thumbs/{goodsNo}.jpg`가 없는 새 상품은 이미지를 내려받아 160×160 JPEG로 저장하고, 목록·내려간 상품에 없는 오래된 썸네일은 정리합니다.
- 재고 확인이 일시적으로 실패한 상품은 직전 `data.json`의 재고 정보로 보완해 품절로 오인하지 않습니다.

## GitHub 없이 쓰기

이 폴더를 그대로 정적 호스팅(또는 로컬 서버)에 올려도 앱은 똑같이 동작합니다. 다만 자동 갱신은 GitHub Actions가 하므로, GitHub에 올리지 않으면 데이터 갱신은 `python3 scrape.py`를 직접 실행해야 합니다.
