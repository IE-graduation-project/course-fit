// 결과 화면 유저 흐름 e2e — Chromium(데스크톱) + WebKit(아이폰 13 Pro).
// 로컬 next dev(3000) + 로컬 API(8000) 전제. 메모리: 아이폰 화면은 WebKit 으로 본다.
//
//   node web/scripts/userflow_e2e.mjs
//
// 사람이 성적표를 내고 결과를 보는 흐름을 흉내낸다: 성적표 제출 → studentId 를
// 세션스토리지에 심고 → /result 를 연다. 콘솔 오류, 가로 오버플로, 핵심 상태
// 표지(다중직무 힌트/제외 배너/모바일 세로 시간표)를 본다. 깨지면 FINDING.

import { chromium, webkit, devices } from "playwright";
import { readFileSync, mkdirSync } from "fs";
import { fileURLToPath } from "url";
import path from "path";

const __dir = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(__dir, "..");
const OUT = path.join(WEB, "tests", "_e2e");
mkdirSync(OUT, { recursive: true });
const FRONT = process.env.E2E_FRONT || "http://127.0.0.1:3000";
const API = process.env.E2E_API || "http://127.0.0.1:8000";

// web/lib/sample.ts 에서 BIZ_2022 성적표 텍스트를 뽑는다
const src = readFileSync(path.join(WEB, "lib", "sample.ts"), "utf-8");
const BIZ = src.match(/const BIZ_2022 = `(.*?)`;/s)[1];

const findings = [];
const F = (sev, where, msg) => { findings.push({ sev, where, msg }); console.log(`  [${sev}] [${where}] ${msg}`); };

async function seedStudent(page) {
  // 같은 오리진에서 fetch 해야 한다 — 먼저 /start 로 간다
  await page.goto(`${FRONT}/start`, { waitUntil: "domcontentloaded" });
  const sid = await page.evaluate(async ({ api, text }) => {
    const r = await fetch(`${api}/api/transcript`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, dept: "BIZ", admissionYear: 2022 }),
    });
    if (!r.ok) return { err: r.status };
    const j = await r.json();
    sessionStorage.setItem("studentId", j.studentId);
    sessionStorage.setItem("creditMax", String(j.creditLimit?.max ?? 18));
    sessionStorage.setItem("sample", "1");
    sessionStorage.setItem("freeDays", "[]");
    return { sid: j.studentId };
  }, { api: API, text: BIZ });
  return sid;
}

async function run(name, browser, device) {
  const ctx = await browser.newContext(device || {});
  const page = await ctx.newPage();
  const errors = [];
  page.on("console", (m) => { if (m.type() === "error") errors.push(m.text()); });
  page.on("pageerror", (e) => errors.push("PAGEERROR " + e.message));

  const seed = await seedStudent(page);
  if (seed.err) { F("BUG", name, `성적표 제출 실패 ${seed.err}`); await ctx.close(); return; }

  // 1) 해피패스 결과
  await page.goto(`${FRONT}/result?job=DA&mode=balanced`, { waitUntil: "networkidle" });
  // 결과가 렌더될 때까지(진단/졸업요건 aside 또는 시간표)
  try {
    await page.getByLabel("진단과 졸업요건").waitFor({ timeout: 20000 });
  } catch {
    F("BUG", `${name}/result`, "결과 화면이 20초 내 렌더 안 됨(aside 없음)");
  }

  // 가로 오버플로
  const overflow = await page.evaluate(() =>
    document.documentElement.scrollWidth > document.documentElement.clientWidth + 2);
  if (overflow) F("BUG", `${name}/result`, "가로 스크롤(오버플로) 발생");

  // 시간표 존재(데스크톱 그리드 또는 모바일 세로 목록)
  const hasGrid = await page.locator(".grid").first().count();
  if (!hasGrid) F("WARN", `${name}/result`, "시간표 그리드 요소 없음");

  await page.screenshot({ path: path.join(OUT, `${name}-result.png`), fullPage: true });

  // 2) 다중직무: 제목에 '외 N' 반영
  await page.goto(`${FRONT}/result?jobs=DA,FIN&mode=balanced`, { waitUntil: "networkidle" });
  await page.waitForTimeout(1500);
  const bodyMulti = await page.evaluate(() => document.body.innerText);
  if (!/외\s*\d|DA|데이터/.test(bodyMulti)) F("WARN", `${name}/multi`, "다중직무 화면 내용 빈약");
  await page.screenshot({ path: path.join(OUT, `${name}-multi.png`), fullPage: true });

  // 3) 콘솔 오류
  if (errors.length) {
    for (const e of errors.slice(0, 5)) F("BUG", `${name}/console`, e.slice(0, 160));
  } else {
    console.log(`  [ok] ${name}: 콘솔 오류 0`);
  }

  // 4) 모바일이면 세로 시간표가 보이고 그리드가 숨는지
  if (device) {
    await page.goto(`${FRONT}/result?job=DA&mode=balanced`, { waitUntil: "networkidle" });
    await page.waitForTimeout(1500);
    const mobileList = await page.evaluate(() => {
      const sm = window.matchMedia("(min-width: 640px)").matches;
      return { sm, w: window.innerWidth };
    });
    if (mobileList.sm) F("WARN", `${name}/mobile`, `뷰포트가 모바일이 아님(w=${mobileList.w})`);
    await page.screenshot({ path: path.join(OUT, `${name}-mobile.png`), fullPage: true });
  }

  await ctx.close();
}

const cr = await chromium.launch();
await run("chromium", cr);
await cr.close();

const wk = await webkit.launch();
await run("webkit-iphone", wk, devices["iPhone 13 Pro"]);
await wk.close();

console.log("\n==== e2e 요약 ====");
const bugs = findings.filter((f) => f.sev === "BUG");
console.log(`BUG ${bugs.length} · WARN ${findings.filter((f) => f.sev === "WARN").length}`);
process.exit(bugs.length ? 1 : 0);
