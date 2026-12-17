"""실적 미반영 보고서 탐지.

사용법
  python scripts/stale_reports.py check          # data/stale_reports.json 갱신 (일일 Actions)
  python scripts/stale_reports.py mark TK [TK..]  # 보고서를 새로 만든 뒤 '반영 완료' 표시
  python scripts/stale_reports.py init            # 최초 1회: 지금 달력에 있는 발표를 모두 반영 완료로 표시

원리: data/calendar.json 의 실적 달력에서 실제 EPS가 채워진(발표 끝난) 항목을 찾고,
data/report_status.json 에 적힌 '이 보고서가 반영한 마지막 발표일'보다 늦으면 미반영으로 본다.
SEC 10-Q/10-K 공시가 올라와 있으면 GAAP 분기 숫자 초안(매출·순이익·희석 EPS)을 함께 저장한다.
조정 EPS·가이던스·서술은 자동으로 채우지 못한다(사람 또는 Claude 작업이 필요).
"""
import json, os, re, sys, datetime

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DATA = os.path.join(ROOT, "data")
CAL = os.path.join(DATA, "calendar.json")
STATUS = os.path.join(DATA, "report_status.json")
OUT = os.path.join(DATA, "stale_reports.json")


def report_map():
    """build_site.py 의 REPORTS 에서 티커 → 콘텐츠 폴더. 필드 순서: 파일, 폴더, [본문 경로], 제목, 티커."""
    q = re.compile(r"""(["'])((?:\\.|(?!\1).)*)\1""")
    out = {}
    for line in open(os.path.join(ROOT, "scripts", "build_site.py"), encoding="utf-8"):
        if "body.html" not in line or not line.lstrip().startswith("("):
            continue
        f = [m.group(2) for m in q.finditer(line)]
        if len(f) >= 5 and f[0].endswith(".html") and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]*", f[4]):
            out[f[4]] = f[1]
    return out


def reported(cal):
    """티커 → 발표 끝난 항목 리스트(날짜 오름차순)."""
    d = {}
    for e in cal.get("earn", []):
        if (e.get("eps") or "").strip():
            d.setdefault(e["tk"], []).append(e)
    for v in d.values():
        v.sort(key=lambda x: x["day"])
    return d


def load(p, default):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return default


def save(p, obj):
    json.dump(obj, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1, sort_keys=True)


def sec_draft(tk, since_day):
    """SEC companyfacts 에서 발표일 이후 끝난 분기의 GAAP 숫자. 실패하거나 아직 공시가 없으면 None."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from update_data import _sec_get
        co = _sec_get("https://www.sec.gov/files/company_tickers.json").json()
        cik = next((v["cik_str"] for v in co.values() if v["ticker"] == tk.replace(".", "-")), None)
        if not cik:
            return None
        facts = _sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(cik):010d}.json").json()["facts"].get("us-gaap", {})
        lim = (datetime.date.fromisoformat(since_day) - datetime.timedelta(days=130)).isoformat()

        def last_quarter(names, unit):
            best = None
            for n in names:
                for f in facts.get(n, {}).get("units", {}).get(unit, []):
                    if not f.get("start") or f["end"] < lim:
                        continue
                    days = (datetime.date.fromisoformat(f["end"]) - datetime.date.fromisoformat(f["start"])).days
                    if 80 <= days <= 100 and (best is None or f["end"] > best["end"]):
                        best = f
            return best

        rev = last_quarter(["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"], "USD")
        ni = last_quarter(["NetIncomeLoss"], "USD")
        eps = last_quarter(["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"], "USD/shares")
        if not (rev or ni or eps):
            return None
        end = max(x["end"] for x in (rev, ni, eps) if x)
        return {"period_end": end, "revenue": rev and rev["val"], "net_income": ni and ni["val"], "eps_diluted": eps and eps["val"],
                "filed": max(x["filed"] for x in (rev, ni, eps) if x), "note": "SEC GAAP 초안, 조정 EPS·가이던스 없음"}
    except Exception as ex:
        return {"error": str(ex)[:120]}


def check():
    cal = load(CAL, {})
    status = load(STATUS, {})
    rmap = report_map()
    rep = reported(cal)
    stale = []
    for tk, folder in sorted(rmap.items()):
        ents = rep.get(tk)
        if not ents:
            continue
        last = ents[-1]
        if last["day"] > status.get(tk, ""):
            stale.append({"tk": tk, "folder": folder, "reported_day": last["day"], "period": last.get("fq", ""),
                          "eps_reported": last.get("eps", ""), "eps_est": last.get("est", ""), "included_up_to": status.get(tk, "없음")})
    prev = {x["tk"]: x for x in load(OUT, {}).get("stale", [])}
    for x in stale:
        old = prev.get(x["tk"], {})
        # SEC 공시는 발표 며칠 뒤 올라오므로, 초안이 비어 있으면 매번 다시 시도한다
        d = old.get("sec") if old.get("reported_day") == x["reported_day"] and old.get("sec") and "error" not in old["sec"] else None
        x["sec"] = d or (sec_draft(x["tk"], x["reported_day"]) if os.environ.get("SEC_CONTACT") else None)
    save(OUT, {"asof": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "count": len(stale), "stale": stale})
    print(f"미반영 {len(stale)}곳: " + ", ".join(f"{x['tk']}({x['reported_day']})" for x in stale))


def mark(tks=None, cutoff=None):
    cal = load(CAL, {})
    status = load(STATUS, {})
    rep = reported(cal)
    rmap = report_map()
    targets = [t.upper() for t in tks] if tks else list(rmap)
    for tk in targets:
        ents = [e for e in rep.get(tk, []) if not cutoff or e["day"] <= cutoff]
        if ents:
            status[tk] = ents[-1]["day"]
    save(STATUS, status)
    print("표시:", ", ".join(f"{t}={status.get(t,'-')}" for t in targets[:12]), "..." if len(targets) > 12 else "")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        check()
    elif cmd == "mark":
        mark(sys.argv[2:])
    elif cmd == "init":
        mark(None, cutoff=sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        sys.exit(__doc__)
