#!/usr/bin/env python3
"""유저 흐름 전수 감사 — 실행 중인 API 를 사람처럼 두드려 불변식을 검증한다.

pytest 가 아니다(실행 중인 서버가 필요하다). 로컬에서:

    python -m uvicorn api.main:app --port 8000   # 다른 셸
    python tests/userflow_audit.py --base http://127.0.0.1:8000

무엇을 보나 (화면에서 학생이 실제로 하는 흐름):
  1) 성적표 붙여넣기(web/lib/sample.ts 의 실데모 5종) → POST /api/transcript
  2) 직무·모드·공강·제외·다중직무 조합으로 POST /api/recommend
  3) 44 개 학과 전부 최소 성적표로 견고성(5xx 없음, 스키마 정상)
  4) 파서 엣지(빈 입력·쓰레기·잘못된 학과·범위 밖 학번) → 4xx 여야지 5xx 면 버그

불변식(깨지면 FINDING):
  - 유효 입력에 5xx 없음
  - Optimal 시간표: 슬롯 중복 0(시간충돌), L ≤ 총학점 ≤ U, 과목 중복 0
  - excludeCourses 로 뺀 과목은 결과에 다시 안 나옴
  - freeDays 로 막은 요일에 수업 없음
  - 응답 스키마 필수 키 존재, gap = max(0, rho-sigma)
  - 다중직무: job.ids == 보낸 직무들, job.id == 첫 직무
  - 잘못된 입력(min>max 등)은 4xx(500 금지)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_TS = ROOT / "web" / "lib" / "sample.ts"

findings: list[dict] = []


def finding(sev: str, where: str, msg: str, detail=None):
    findings.append({"sev": sev, "where": where, "msg": msg, "detail": detail})
    print(f"  [{sev}] [{where}] {msg}")


def load_samples() -> dict:
    """web/lib/sample.ts 에서 (dept, year) -> 성적표 텍스트 를 뽑는다."""
    src = SAMPLE_TS.read_text(encoding="utf-8")
    blocks = dict(re.findall(r"const (\w+) = `(.*?)`;", src, re.S))
    out = {}
    m = re.search(r"SAMPLE_TRANSCRIPTS[^=]*=\s*\{(.*?)\};", src, re.S)
    for dept, body in re.findall(r"(\w+):\s*\{([^}]*)\}", m.group(1)):
        for year, name in re.findall(r"(\d+):\s*(\w+)", body):
            if name in blocks:
                out[(dept, int(year))] = blocks[name]
    return out


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None, timeout=60):
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode()), time.time() - t0
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"raw": raw[:300]}
            return e.code, payload, time.time() - t0


def check_recommend(where: str, payload: dict, *, exclude=None, free_days=None,
                    jobs_sent=None):
    """추천 응답 하나의 불변식을 본다."""
    req_keys = ["student", "job", "fitByJob", "params", "diagnosis", "need",
                "timetables", "constraints"]
    for k in req_keys:
        if k not in payload:
            finding("BUG", where, f"응답에 필수 키 '{k}' 없음")
            return

    # 진단: gap == max(0, rho - sigma)
    diag = payload["diagnosis"]
    for comp, g in diag.get("gap", {}).items():
        exp = max(0.0, diag["rho"].get(comp, 0) - diag["sigma"].get(comp, 0))
        if abs(g - exp) > 0.01:
            finding("BUG", where, f"gap[{comp}]={g} != max(0,rho-sigma)={exp:.4f}")

    # 다중직무 반영
    if jobs_sent:
        ids = payload["job"].get("ids") or [payload["job"]["id"]]
        if list(ids) != list(jobs_sent):
            finding("BUG", where, f"job.ids={ids} != 보낸 jobs={jobs_sent}")
        if payload["job"]["id"] != jobs_sent[0]:
            finding("BUG", where, f"job.id={payload['job']['id']} != 첫 직무 {jobs_sent[0]}")

    U = payload["params"]["maxCredits"]
    L = payload["params"]["minCredits"]
    tts = payload["timetables"]
    if not isinstance(tts, list):
        finding("BUG", where, "timetables 가 리스트가 아님")
        return

    for tt in tts:
        if tt.get("status") != "Optimal":
            continue
        courses = tt["courses"]
        # 과목 중복
        ids = [c["courseId"] for c in courses]
        if len(ids) != len(set(ids)):
            finding("BUG", where, f"시간표에 과목 중복: {[x for x in ids if ids.count(x)>1]}")
        # 시간 충돌(슬롯 중복)
        seen = {}
        for c in courses:
            for s in c.get("slots") or []:
                if s in seen:
                    finding("BUG", where,
                            f"시간충돌: {c['courseId']}({c['name']}) ↔ {seen[s]} 슬롯 {s}")
                seen[s] = c["courseId"]
        # 학점 범위
        tot = tt.get("totalCredit", sum(c["credit"] for c in courses))
        if courses and not (L <= tot <= U):
            finding("BUG", where, f"총학점 {tot} 이 범위 [{L},{U}] 밖")
        # 공강 반영
        if free_days:
            for c in courses:
                for s in c.get("slots") or []:
                    if (s // 16) in free_days:
                        finding("BUG", where,
                                f"공강 요일 {s//16} 에 수업: {c['courseId']} 슬롯 {s}")
        # 제외 반영
        if exclude:
            for c in courses:
                if c["courseId"] in exclude:
                    finding("BUG", where, f"제외한 {c['courseId']} 가 결과에 다시 나옴")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    c = Client(args.base)

    print("== reference ==")
    st, ref, _ = c.call("GET", "/api/reference")
    if st != 200:
        print(f"reference {st} — 서버 미동작?"); return 2
    jobs = [j["id"] for j in ref["jobs"]]
    modes = [m["id"] for m in ref["modes"]]
    programs = ref["programs"]
    depts = sorted({p["dept"] for p in programs})
    print(f"  jobs={jobs} modes={modes} 학과={len(depts)}")

    samples = load_samples()
    print(f"== 실데모 성적표 {len(samples)}종 깊은 감사 ==")
    primary_sid = {}
    for (dept, year), text in sorted(samples.items()):
        w = f"{dept}{year}"
        st, tr, dt = c.call("POST", "/api/transcript",
                            {"text": text, "dept": dept, "admissionYear": year})
        if st != 200:
            finding("BUG", w, f"transcript {st}", tr); continue
        sid = tr["studentId"]
        primary_sid[w] = sid
        print(f"  {w}: sid={sid[:8]} grade추정 matched={tr.get('matchedCount')}/{tr.get('courseCount')} ({dt:.1f}s)")

        # 직무 × 모드
        for job in jobs:
            for mode in modes:
                ww = f"{w}/{job}/{mode}"
                st, rc, dt = c.call("POST", "/api/recommend",
                                    {"studentId": sid, "job": job, "mode": mode})
                if st >= 500:
                    finding("BUG", ww, f"recommend 5xx {st}", rc); continue
                if st != 200:
                    finding("WARN", ww, f"recommend {st}", rc); continue
                check_recommend(ww, rc)
                if dt > 10:
                    finding("WARN", ww, f"느림 {dt:.1f}s")

        # 공강 변형
        for fd in ([0], [0, 4], [0, 1, 2, 3, 4]):
            ww = f"{w}/freedays={fd}"
            st, rc, _ = c.call("POST", "/api/recommend",
                               {"studentId": sid, "job": jobs[0], "freeDays": fd})
            if st >= 500:
                finding("BUG", ww, f"5xx {st}", rc); continue
            if st == 200:
                check_recommend(ww, rc, free_days=set(fd))

        # 제외: 1순위 시간표 첫 과목을 빼고 재추천
        st, rc, _ = c.call("POST", "/api/recommend", {"studentId": sid, "job": jobs[0]})
        if st == 200 and rc["timetables"] and rc["timetables"][0]["courses"]:
            victim = rc["timetables"][0]["courses"][0]["courseId"]
            ww = f"{w}/exclude={victim}"
            st2, rc2, _ = c.call("POST", "/api/recommend",
                                 {"studentId": sid, "job": jobs[0],
                                  "excludeCourses": [victim]})
            if st2 >= 500:
                finding("BUG", ww, f"제외 재추천 5xx {st2}", rc2)
            elif st2 == 200:
                check_recommend(ww, rc2, exclude={victim})

        # 다중직무
        for combo in ([jobs[0], jobs[1]], jobs[:3], jobs):
            ww = f"{w}/jobs={combo}"
            st, rc, _ = c.call("POST", "/api/recommend",
                               {"studentId": sid, "jobs": combo})
            if st >= 500:
                finding("BUG", ww, f"다중직무 5xx {st}", rc); continue
            if st == 200:
                check_recommend(ww, rc, jobs_sent=combo)

    # 엣지: 잘못된 입력은 4xx 여야 한다(500 금지)
    print("== 파서·입력 엣지 ==")
    sid0 = next(iter(primary_sid.values()), None)
    edge = [
        ("빈 성적표", "POST", "/api/transcript", {"text": "", "dept": "BIZ", "admissionYear": 2022}),
        ("쓰레기 성적표", "POST", "/api/transcript", {"text": "asdf\nqwer", "dept": "BIZ", "admissionYear": 2022}),
        ("없는 학과", "POST", "/api/transcript", {"text": "x", "dept": "ZZZ", "admissionYear": 2022}),
        ("범위밖 학번", "POST", "/api/transcript", {"text": "x", "dept": "BIZ", "admissionYear": 1900}),
    ]
    for name, m, p, b in edge:
        st, resp, _ = c.call(m, p, b)
        if st >= 500:
            finding("BUG", f"edge/{name}", f"5xx {st} (4xx 여야 함)", resp)
        else:
            print(f"  [ok] edge/{name}: {st} (5xx 아님)")
    if sid0:
        for name, b in [
            ("min>max", {"studentId": sid0, "job": "DA", "minCredits": 20, "maxCredits": 12}),
            ("없는 직무", {"studentId": sid0, "job": "ZZ"}),
            ("없는 학생", {"studentId": "deadbeef", "job": "DA"}),
            ("topK=1", {"studentId": sid0, "job": "DA", "topK": 1}),
        ]:
            st, resp, _ = c.call("POST", "/api/recommend", b)
            if st >= 500:
                finding("BUG", f"edge/{name}", f"5xx {st} (4xx 여야 함)", resp)
            else:
                print(f"  [ok] edge/{name}: {st}")

    # 44 학과 견고성 — IDE 샘플 텍스트로 매칭 0 이어도 5xx·스키마 깨짐 없어야
    print(f"== {len(depts)} 학과 견고성 ==")
    probe_text = samples.get(("IDE", 2026)) or next(iter(samples.values()))
    year_by_dept = {p["dept"]: p["fromYear"] for p in programs}
    dept_bad = 0
    for dept in depts:
        yr = year_by_dept.get(dept, 2022)
        st, tr, _ = c.call("POST", "/api/transcript",
                           {"text": probe_text, "dept": dept, "admissionYear": yr})
        if st >= 500:
            finding("BUG", f"dept/{dept}", f"transcript 5xx {st}", tr); dept_bad += 1; continue
        if st != 200:
            continue
        st, rc, _ = c.call("POST", "/api/recommend",
                           {"studentId": tr["studentId"], "job": "DA"})
        if st >= 500:
            finding("BUG", f"dept/{dept}", f"recommend 5xx {st}", rc); dept_bad += 1
        elif st == 200:
            check_recommend(f"dept/{dept}", rc)
    print(f"  학과 {len(depts)}개 중 5xx {dept_bad}개")

    # 요약
    print("\n==== 요약 ====")
    bugs = [f for f in findings if f["sev"] == "BUG"]
    warns = [f for f in findings if f["sev"] == "WARN"]
    print(f"BUG {len(bugs)} · WARN {len(warns)}")
    out = ROOT / "tests" / "_userflow_findings.json"
    out.write_text(json.dumps(findings, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"→ {out}")
    return 1 if bugs else 0


if __name__ == "__main__":
    sys.exit(main())
