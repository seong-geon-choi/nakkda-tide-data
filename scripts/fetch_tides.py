"""국립해양조사원(KHOA) 조석예보(고저조)를 data.go.kr에서 받아 관측소별 JSON으로 저장.

- 날짜 파라미터는 `reqDate`(공식 명세). 예전에 쓰던 `date`는 서버가 무시하고
  항상 '호출한 날'의 값을 돌려줘, 파일의 모든 날짜가 같은 값이 되는 문제가 있었다.
- 예측값은 날짜가 정해지면 바뀌지 않으므로, 이미 받은 날은 다시 받지 않고 쌓아 둔다.
  매일 새로 받는 것은 윈도우 끝에 새로 들어온 날(관측소당 1일 안팎)과 실패했던 날뿐이다.
  (처음 한 번은 62개소 × 68일 ≈ 4,200건 — data.go.kr 개발키 한도 10,000/일 이내)
- 파일 형식({station,name,generated,days})은 그대로라 구버전 앱도 그대로 읽는다.
  `v`(형식 버전) 키를 더했다 — 앱은 모르는 키를 무시한다.
- 물때 달력용 월 파일 `data/m/<관측소>/<yyyyMM>.json`: KHOA가 주는 기간
  (MONTHS_BACK개월 전 1일 ~ 내년 12월 31일)을 미리 받아 둔다. 한 번에 다 받으면 한도를
  넘으므로 하루 MAX_CALLS건씩, 윈도우 → 가까운 미래 → 가까운 과거 순으로 채운다.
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
MONTHS_BACK = 12      # 월 파일: 이만큼 지난 달 1일부터 (KHOA는 약 1년 반 전까지 줌)
MAX_CALLS = 8000      # 한 번 실행에 KHOA 호출 상한 (개발키 10,000/일, 앱 폴백 몫 남김)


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

    today = datetime.date.today()
    day = datetime.timedelta(days=1)
    dates = [(today + datetime.timedelta(days=d)).strftime("%Y%m%d")
             for d in range(-PAST, FUTURE + 1)]
    m = today.year * 12 + today.month - 1 - MONTHS_BACK
    first = datetime.date(m // 12, m % 12 + 1, 1)
    last = datetime.date(today.year + 1, 12, 31)
    future = [(today + datetime.timedelta(days=FUTURE) + day * i)
              .strftime("%Y%m%d")
              for i in range(1, (last - today).days - FUTURE + 1)]
    past = [(today - datetime.timedelta(days=PAST) - day * i)
            .strftime("%Y%m%d")
            for i in range(1, (today - first).days - PAST + 1)]
    keep_from = (today - datetime.timedelta(days=KEEP_PAST)).strftime("%Y%m%d")
    gen = datetime.datetime.now(
        datetime.timezone.utc).isoformat(timespec="seconds")
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)

    month_dir = data_dir / "m"
    existing = {}
    month_old = {}  # (code, yyyyMM) → 파일에 있던 days (바뀐 달만 다시 쓰려고)
    for s in STATIONS:
        days = load_existing(data_dir / f"{s['code']}.json")
        for f in sorted((month_dir / s["code"]).glob("*.json")):
            md = load_existing(f)
            month_old[(s["code"], f.stem)] = md
            days.update(md)
        existing[s["code"]] = days
    # 날짜 순(가까운 날 먼저)으로, 같은 날은 관측소를 돌아가며
    jobs = [(s["code"], ymd) for ymd in dates + future + past
            for s in STATIONS if ymd not in existing[s["code"]]]
    print(f"missing {len(jobs)} station-days, fetch {min(len(jobs), MAX_CALLS)}")
    jobs = jobs[:MAX_CALLS]

    # (station_code, ymd) 작업을 병렬로 호출. 러너↔data.go.kr 왕복지연이 커서
    # 직렬로 돌리면 오래 걸리므로 동시 호출로 단축한다.
    def task(code, ymd):
        try:
            return code, ymd, fetch_day(code, ymd)
        except Exception as ex:  # noqa: BLE001 - 부분 실패 허용(다음 실행 때 다시 받음)
            print(f"WARN {code} {ymd}: {ex}", file=sys.stderr)
            return code, ymd, []

    fails = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for code, ymd, ev in ex.map(lambda j: task(*j), jobs):
            if ev:
                existing[code][ymd] = ev
            else:
                fails += 1

    total_days = 0
    months_written = 0
    for s in STATIONS:
        code = s["code"]
        alldays = clean(existing[code])
        by_month = {}
        for ymd in sorted(alldays):
            by_month.setdefault(ymd[:6], {})[ymd] = alldays[ymd]
        for ym, mdays in by_month.items():
            if month_old.get((code, ym)) == mdays:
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
            months_written += 1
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
        print(f"OK {s['code']} {s['name']} ({len(days)} days)")

    (data_dir / "manifest.json").write_text(
        json.dumps({
            "generated": gen,
            "window": [dates[0], dates[-1]],
            "months": [first.strftime("%Y%m"), last.strftime("%Y%m")],
            "stations": [s["code"] for s in STATIONS],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"DONE {len(STATIONS)} stations, {total_days} station-days, "
          f"{months_written} month files written, {fails} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
