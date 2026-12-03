"""국립해양조사원(KHOA) 조석예보(고저조)를 data.go.kr에서 받아 관측소별 JSON으로 저장.

- 날짜 파라미터는 `reqDate`(공식 명세). 예전에 쓰던 `date`는 서버가 무시하고
  항상 '호출한 날'의 값을 돌려줘, 파일의 모든 날짜가 같은 값이 되는 문제가 있었다.
- 예측값은 날짜가 정해지면 바뀌지 않으므로, 이미 받은 날은 다시 받지 않고 쌓아 둔다.
  매일 새로 받는 것은 윈도우 끝에 새로 들어온 날(관측소당 1일 안팎)과 실패했던 날뿐이다.
  (처음 한 번은 62개소 × 68일 ≈ 4,200건 — data.go.kr 개발키 한도 10,000/일 이내)
- 파일 형식({station,name,generated,days})은 그대로라 구버전 앱도 그대로 읽는다.
  `v`(형식 버전) 키를 더했다 — 앱은 모르는 키를 무시한다.
- 물때 달력용 월 파일 `data/m/<관측소>/<yyyyMM>.json`: KHOA가 주는 기간
  (이번 달 1일 ~ 내년 12월 31일)을 받아 계속 쌓는다(지우지 않음). 지난 달은 받지 않는다.
  윈도우 → 이번 달 → 다음 달들 순으로, **한 달씩 받을 때마다 바로 저장**한다.
  KHOA가 아직 내주지 않는 달(예: 1월이 되면 내년 12월)은 1건 시험 호출로 알아채고 멈춘다.
  한도(MAX_CALLS)나 시간 제한(TIME_BUDGET_MIN)에 걸리면 거기서 멈추고 다음 실행이 잇는다.
  GitHub 러너↔data.go.kr은 시간 초과가 잦아, 처음 채우기는 국내 PC에서 돌리는 편이 빠르다.
  날짜가 아직 없는 월 파일은 앱이 그날만 KHOA에서 직접 받는다.

환경변수 KHOA_SERVICE_KEY 필요(GitHub Actions Secret).
"""
import datetime
import json
import os
import pathlib
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def log(*a):
    print(*a, flush=True)  # Actions 로그에 바로 보이도록


BASE = ("https://apis.data.go.kr/1192136/tideFcstHghLw/"
        "GetTideFcstHghLwApiService")
KEY = os.environ.get("KHOA_SERVICE_KEY", "")
ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIONS = json.loads(
    (ROOT / "scripts" / "stations.json").read_text(encoding="utf-8"))

PAST, FUTURE = 7, 60  # 새로 받는 윈도우: 오늘-7 ~ 오늘+60
KEEP_PAST = 40        # 이미 받은 지난 날은 오늘-40까지 보관
WORKERS = 6           # 동시 호출 수 (많으면 429 요청 과다가 난다)
RETRIES = 4           # 503·시간 초과는 잠깐 쉬었다 다시 시도
FORMAT_V = 2          # reqDate로 받은 파일 표시(이 값이 없으면 전부 다시 받음)
MAX_CALLS = int(os.environ.get("MAX_CALLS", "8000"))  # 실행당 호출 상한(개발키 10,000/일, 앱 폴백 몫 남김)
# 월 파일 채우기(대량 호출)를 할 한국 시간대, 예: "20-24". 비우면 언제든.
# 낮에는 개발·테스트용 호출 몫을 남기려고 Actions에서만 지정한다(한도는 자정 초기화).
FILL_HOURS = os.environ.get("FILL_HOURS", "")
QUOTA_429 = 30       # 재시도 끝에도 429인 건이 이만큼이면 하루 한도 초과로 보고 멈춤
TIME_BUDGET_MIN = float(os.environ.get("TIME_BUDGET_MIN", "40"))  # 넘으면 새 달을 시작하지 않음


def fetch_day(code, yyyymmdd):
    q = urllib.parse.urlencode({
        "serviceKey": KEY,
        "obsCode": code,
        "reqDate": yyyymmdd,
        "numOfRows": "20",
        "pageNo": "1",
        "type": "json",
    })
    last = None
    for i in range(RETRIES):
        try:
            with urllib.request.urlopen(f"{BASE}?{q}", timeout=20) as r:
                body = json.loads(r.read().decode("utf-8", "replace"))
            break
        except Exception as ex:  # noqa: BLE001 - 일시 오류는 재시도
            last = ex
            time.sleep(3 + i * 5)  # 429는 잠깐 쉬어도 바로 풀리지 않아 넉넉히
    else:
        raise last
    items = (body.get("body") or {}).get("items", {})
    item = items.get("item") if isinstance(items, dict) else None
    if item is None:
        return []
    if isinstance(item, dict):
        item = [item]
    out = []
    for e in item:
        dt = str(e.get("predcDt", ""))  # "YYYY-MM-DD HH:MM"
        if len(dt) < 16:
            continue
        extr = str(e.get("extrSe", ""))
        try:
            level = round(float(e.get("predcTdlvVl", 0)))
        except (TypeError, ValueError):
            level = None
        out.append({
            "t": "H" if extr in ("1", "3") else "L",
            "time": dt[11:16],
            "level": level,
        })
    out.sort(key=lambda x: x["time"])
    return out


def clean(days):
    """만조·간조는 번갈아 나와야 한다. 같은 종류가 연달아 나오면(서버가 가끔 엉터리 극값을
    끼워 보냄, 예: 인천 2027-01-02의 2·12·21cm) 그 관측소의 보통 만조/간조 높이에서
    더 먼 쪽을 버린다. 날짜 경계를 넘는 경우도 있어 전체를 한 줄로 이어서 본다."""
    seq = sorted(((ymd, e) for ymd, evs in days.items() for e in evs),
                 key=lambda x: (x[0], x[1]["time"]))
    hs = [e["level"] for _, e in seq if e["t"] == "H" and e["level"] is not None]
    ls = [e["level"] for _, e in seq if e["t"] == "L" and e["level"] is not None]
    if not hs or not ls:
        return days
    med = {"H": statistics.median(hs), "L": statistics.median(ls)}

    def off(e):
        return abs(e["level"] - med[e["t"]]) if e["level"] is not None else 0

    changed = True
    while changed:
        changed = False
        for i in range(len(seq) - 1):
            a, b = seq[i][1], seq[i + 1][1]
            if a["t"] == b["t"]:
                seq.pop(i if off(a) > off(b) else i + 1)
                changed = True
                break
    out = {}
    for ymd, e in seq:
        out.setdefault(ymd, []).append(e)
    return out


def load_existing(path):
    try:
        j = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 없거나 깨졌으면 새로 받음
        return {}
    if j.get("v") != FORMAT_V:  # 예전 `date` 방식 파일: 값이 틀려 버린다
        return {}
    days = j.get("days")
    return days if isinstance(days, dict) else {}


def main():
    if not KEY:
        print("ERROR: KHOA_SERVICE_KEY not set", file=sys.stderr)
        return 1
    started = time.time()

    today = datetime.date.today()
    dates = [(today + datetime.timedelta(days=d)).strftime("%Y%m%d")
             for d in range(-PAST, FUTURE + 1)]
    keep_from = (today - datetime.timedelta(days=KEEP_PAST)).strftime("%Y%m%d")
    gen = datetime.datetime.now(
        datetime.timezone.utc).isoformat(timespec="seconds")
    data_dir = ROOT / "data"
    month_dir = data_dir / "m"

    # 받을 달: 이번 달 → 내년 12월까지 (지난 달은 받지 않음)
    cur = today.year * 12 + today.month - 1
    end = (today.year + 1) * 12 + 11
    order = list(range(cur, end + 1))
    months = [f"{m // 12}{m % 12 + 1:02d}" for m in order]

    def month_days(ym):
        y, mo = int(ym[:4]), int(ym[4:])
        d = datetime.date(y, mo, 1)
        out = []
        while d.month == mo:
            out.append(d.strftime("%Y%m%d"))
            d += datetime.timedelta(days=1)
        return out

    existing = {}
    month_old = {}  # (code, yyyyMM) → 파일에 있던 days (바뀐 달만 다시 쓰려고)
    for s in STATIONS:
        days = load_existing(data_dir / f"{s['code']}.json")
        for f in sorted((month_dir / s["code"]).glob("*.json")):
            md = load_existing(f)
            month_old[(s["code"], f.stem)] = md
            days.update(md)
        existing[s["code"]] = days

    # 429는 초당 제한이면 재시도로 풀리지만, 하루 한도를 다 쓰면 계속 429다.
    # 재시도 끝에도 429인 건이 쌓이면 한도 초과로 보고 남은 호출을 건너뛴다.
    quota = {"429": 0}

    def task(code, ymd):
        if quota["429"] >= QUOTA_429:
            return code, ymd, []
        try:
            return code, ymd, fetch_day(code, ymd)
        except Exception as ex:  # noqa: BLE001 - 부분 실패 허용(다음 실행 때 다시 받음)
            if getattr(ex, "code", None) == 429:
                quota["429"] += 1
            log(f"WARN {code} {ymd}: {ex}")
            return code, ymd, []

    def save_months(yms):
        n = 0
        for s in STATIONS:
            code = s["code"]
            alldays = clean(existing[code])
            for ym in yms:
                mdays = {d: alldays[d] for d in sorted(alldays) if d[:6] == ym}
                if not mdays or month_old.get((code, ym)) == mdays:
                    continue  # 그대로면 다시 쓰지 않음(커밋·CDN 변경 최소화)
                f = month_dir / code / f"{ym}.json"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps({
                    "station": code,
                    "name": s["name"],
                    "month": ym,
                    "generated": gen,
                    "v": FORMAT_V,
                    "days": mdays,
                }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                month_old[(code, ym)] = mdays
                n += 1
        return n

    # 묶음마다 받고 바로 저장: 윈도우 먼저(구버전 앱용), 그다음 달 단위
    batches = [("window", dates)] + [(ym, month_days(ym)) for ym in months]
    if FILL_HOURS:
        h0, h1 = (int(x) for x in FILL_HOURS.split("-"))
        kst_hour = (datetime.datetime.now(datetime.timezone.utc).hour + 9) % 24
        if not h0 <= kst_hour < h1:
            log(f"한국 시간 {kst_hour}시 — 월 파일 채우기는 {FILL_HOURS}시에만, 윈도우만 받음")
            batches = batches[:1]
    calls = fails = written = 0
    stop = None
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for name, ymds in batches:
            if calls >= MAX_CALLS:
                stop = f"호출 상한 {MAX_CALLS}"
                break
            if time.time() - started > TIME_BUDGET_MIN * 60:
                stop = f"시간 제한 {TIME_BUDGET_MIN:g}분"
                break
            jobs = [(s["code"], d) for d in ymds for s in STATIONS
                    if d not in existing[s["code"]]][:MAX_CALLS - calls]
            if not jobs:
                continue
            if name != "window" and len(jobs) == len(ymds) * len(STATIONS):
                try:  # 처음 받는 달: KHOA가 아직 안 내준 달이면 한도 낭비 없이 멈춤
                    probe = fetch_day(*jobs[0])
                except Exception:  # noqa: BLE001 - 일시 오류면 그냥 진행
                    probe = None
                calls += 1
                if probe == []:
                    stop = f"{name}: KHOA 데이터 아직 없음"
                    break
            t0 = time.time()
            bad = 0
            for code, ymd, ev in ex.map(lambda j: task(*j), jobs):
                if ev:
                    existing[code][ymd] = ev
                else:
                    bad += 1
            calls += len(jobs)
            fails += bad
            n = save_months(sorted({d[:6] for d in ymds}))
            written += n
            log(f"{name}: {len(jobs)}건, 실패 {bad}, 월 파일 {n}개 저장, "
                f"{time.time() - t0:.0f}초 (누적 {calls}건)")
            if quota["429"] >= QUOTA_429:
                stop = "하루 호출 한도 초과(429 계속)"
                break
            if bad > len(jobs) / 2:  # 서버 장애로 보임 → 다음 실행에 다시
                stop = "실패가 절반 넘음(서버 장애)"
                break

    total_days = 0
    for s in STATIONS:
        alldays = clean(existing[s["code"]])
        days = {ymd: ev for ymd, ev in alldays.items()
                if keep_from <= ymd <= dates[-1]}
        (data_dir / f"{s['code']}.json").write_text(
            json.dumps({
                "station": s["code"],
                "name": s["name"],
                "generated": gen,
                "v": FORMAT_V,
                "days": days,
            }, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
        total_days += len(days)

    (data_dir / "manifest.json").write_text(
        json.dumps({
            "generated": gen,
            "window": [dates[0], dates[-1]],
            "months": [months[0], months[-1]],
            "stations": [s["code"] for s in STATIONS],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8")
    log(f"DONE {len(STATIONS)} stations, window {total_days} station-days, "
        f"{calls} calls, {fails} failed, {written} month files written"
        + (f" — 멈춤: {stop}" if stop else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
