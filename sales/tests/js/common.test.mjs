// ポータルの共通部品（report/portal/common.js）のテスト。実行: cd sales; node --test tests/js/common.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const SRC = readFileSync(fileURLToPath(new URL("../../report/portal/common.js", import.meta.url)), "utf8");
function load(stored = {}) {
  const events = [];
  const win = {
    localStorage: { getItem: (k) => (k in stored ? stored[k] : null), setItem: (k, v) => { stored[k] = v; } },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail; } },
    dispatchEvent: (e) => events.push(e),
    setTimeout, Date, Math,
  };
  win.window = win;
  vm.runInNewContext(SRC, win);
  return { BN: win.BN, events, stored };
}
const cf = (name, v) => typeof v === "number" ? { name, number_value: v } : v && v.enum ? { name, enum_value: { name: v.enum } } : { name, text_value: v };
const fixedTask = (name, o) => ({ name, custom_fields: [
  cf("金額（税込）", o.amount), cf("按分月数", o.months ?? 1), cf("適用開始月", o.start), cf("適用終了月", o.end ?? null),
  cf("固定費種別", { enum: o.kind || "通常" }), cf("固定費ステータス", { enum: o.status || "有効" }), cf("店舗", o.store ?? null), cf("固定費区分", { enum: o.cat || "その他" }) ] });
const mcpOf = (pages, log = []) => ({
  callTool: async (server, tool, input, opts) => { log.push({ tool, input, opts }); const r = pages.shift(); if (r instanceof Error || (r && r.code)) throw r; return r; },
  invalidate: async () => { log.push({ tool: "invalidate" }); },
});
const j = (x) => JSON.parse(JSON.stringify(x));   // vm の別の世界の配列・オブジェクトを、比べられる形にする
const page = (data, offset) => ({ payload: { data, next_page: offset ? { offset } : null } });

test("営業日: 6:00 より前は前日", () => {
  const { BN } = load();
  assert.equal(BN.todayBiz(Date.UTC(2026, 10, 14, 20, 59)), "2026-11-14");   // 11/15 05:59 JST
  assert.equal(BN.todayBiz(Date.UTC(2026, 10, 14, 21, 0)), "2026-11-15");    // 11/15 06:00 JST
  assert.equal(BN.todayBiz(Date.UTC(2026, 10, 30, 16, 0)), "2026-11-30");    // 12/1 01:00 JST は 11/30 の営業日
  assert.equal(BN.dayDiff("2026-11-28", "2026-12-02"), 4);
});

test("環境: 既定は本番、切り替えを保存して知らせる", () => {
  const a = load();
  assert.equal(a.BN.env.get(), "prod");
  a.BN.env.set("test");
  assert.equal(a.BN.env.get(), "test");
  assert.equal(a.stored["barnull-env"], "test");
  assert.equal(a.events.length, 1);
  a.BN.env.set("test");
  assert.equal(a.events.length, 1, "同じ値では知らせない");
  assert.equal(load({ "barnull-env": "test" }).BN.env.get(), "test");
  assert.equal(load({ "barnull-env": "x" }).BN.env.get(), "prod");
});

test("読み込みの世代: 新しい読み込みが始まると古いものは無効", () => {
  const { BN } = load();
  const a = BN.gen("p"); assert.equal(a(), true);
  const b = BN.gen("p"); assert.equal(a(), false); assert.equal(b(), true);
  assert.equal(BN.gen("q")(), true); assert.equal(b(), true, "別の名前は影響しない");
});

test("readAll: ページをつないで全件を返す", async () => {
  const { BN } = load(); const log = [];
  const out = await BN.readAll(mcpOf([page([{ gid: "1" }], "o1"), page([{ gid: "2" }])], log), "P");
  assert.deepEqual(j(out.map((t) => t.gid)), ["1", "2"]);
  assert.equal(log[1].input.offset, "o1");
  assert.equal(log[0].opts.cache.staleTime, 60000);
});

test("readAll: 形の違う応答は空にせずエラー", async () => {
  const { BN } = load();
  for (const bad of [{ payload: "Unauthorized" }, { payload: {} }, { payload: { data: "x" } }, {}, null])
    await assert.rejects(BN.readAll(mcpOf([bad]), "P"), (e) => e.code === "bad_response");
  // 2ページ目だけ壊れていても、途中までを返さない
  await assert.rejects(BN.readAll(mcpOf([page([{ gid: "1" }], "o1"), { payload: "x" }]), "P"), (e) => e.code === "bad_response");
});

test("readAll: 上限を超えたら打ち切らずにエラー", async () => {
  const { BN } = load();
  const pages = Array.from({ length: 101 }, () => page([{ gid: "x" }], "more"));
  await assert.rejects(BN.readAll(mcpOf(pages), "P"), (e) => e.code === "too_many");
});

test("readAll: 必須の項目が無ければエラー（タスクが 0 件なら通す）", async () => {
  const { BN } = load();
  const t = { custom_fields: [cf("営業日", null)] };
  await assert.rejects(BN.readAll(mcpOf([page([t])]), "P", { required: ["営業日", "伝票金額"] }), (e) => e.code === "missing_field" && e.message === "伝票金額");
  assert.equal((await BN.readAll(mcpOf([page([t])]), "P", { required: ["営業日"] })).length, 1);
  assert.equal((await BN.readAll(mcpOf([page([])]), "P", { required: ["営業日"] })).length, 0);
});

test("readAll: 再試行してよい失敗は1回だけやり直す。それ以外はそのまま失敗", async () => {
  const { BN } = load();
  const out = await BN.readAll(mcpOf([{ code: "server_unavailable", retryable: true, retryAfterMs: 1 }, page([{ gid: "1" }])]), "P");
  assert.equal(out.length, 1);
  await assert.rejects(BN.readAll(mcpOf([{ code: "needs_reauth" }, page([])]), "P"), (e) => e.code === "needs_reauth");
  await assert.rejects(BN.readAll(null, "P"), (e) => e.code === "not_granted");
});

test("writeTasks: 全件の成功だけを ok、確認できなければ uncertain、失敗は例外", async () => {
  const { BN } = load(); const tasks = [{ task: "1" }, { task: "2" }];
  assert.equal(await BN.writeTasks(mcpOf([{ payload: { succeeded: [{}, {}], failed: [] } }]), tasks, "prod"), "ok");
  assert.equal(await BN.writeTasks(mcpOf([{ payload: { succeeded: [{}] } }]), tasks, "prod"), "uncertain");
  assert.equal(await BN.writeTasks(mcpOf([{ payload: "done" }]), tasks, "prod"), "uncertain");
  await assert.rejects(BN.writeTasks(mcpOf([{ payload: { succeeded: [{}], failed: [{}] } }]), tasks, "prod"), (e) => e.code === "tool_error");
  await assert.rejects(BN.writeTasks(mcpOf([{ code: "tool_error" }]), tasks, "prod"), (e) => e.code === "tool_error");
});

test("writeTasks: 画面のデータの環境と今の環境が違えば書かない。書いたあとは読み直す", async () => {
  const { BN } = load(); const log = [];
  await assert.rejects(BN.writeTasks(mcpOf([], log), [{ task: "1" }], "test"), (e) => e.code === "env_changed");
  assert.equal(log.length, 0, "Asana を呼んでいない");
  const v = BN.version();
  await BN.writeTasks(mcpOf([{ payload: { succeeded: [{}] } }], log), [{ task: "1" }], "prod");
  assert.equal(BN.version(), v + 1);
  assert.ok(log.some((l) => l.tool === "invalidate"));
  const log2 = []; await BN.readAll(mcpOf([page([])], log2), "P");
  assert.equal(log2[0].opts.cache.refresh, true, "書き込みの直後はキャッシュを使わない");
});

test("固定費: 値上げ・実績・按分・終了・対象外・店舗（fixed.py の month_amounts と同じ規則）", () => {
  const { BN } = load();
  const tasks = [
    fixedTask("家賃", { amount: 300000, start: "2026-01" }),
    fixedTask("家賃", { amount: 330000, start: "2026-10" }),                         // 値上げ
    fixedTask("電気", { amount: 20000, start: "2026-01" }),
    fixedTask("電気", { amount: 26543, start: "2026-11", end: "2026-11", kind: "実績" }),
    fixedTask("保険", { amount: 100000, months: 12, start: "2026-04" }),              // 年払い: 8333 × 11 ＋ 8337
    fixedTask("リース", { amount: 5000, start: "2026-01", end: "2026-09" }),
    fixedTask("旧契約", { amount: 9999, start: "2026-01", status: "対象外" }),
    fixedTask("福岡家賃", { amount: 8888, start: "2026-01", store: "node" }),
    fixedTask("形式違い", { amount: 7777, start: "2026/01" }),
  ].map(BN.fixed.parse);
  const of = (m) => j(Object.fromEntries(BN.fixed.month(tasks, m).map((i) => [i.name, i.monthly])));
  assert.deepEqual(of("2026-09"), { 家賃: 300000, 電気: 20000, 保険: 8333, リース: 5000 });
  assert.deepEqual(of("2026-10"), { 家賃: 330000, 電気: 20000, 保険: 8333 });
  assert.deepEqual(of("2026-11"), { 家賃: 330000, 電気: 26543, 保険: 8333 });
  assert.deepEqual(of("2026-12"), { 家賃: 330000, 電気: 20000, 保険: 8333 });
  assert.equal(of("2027-03").保険, 8337, "区切りの最後の月に端数");
  assert.equal(of("2027-04").保険, 8333);
  assert.deepEqual(of("2025-12"), {}, "項目の無い月は未設定");
  let year = 0; for (let m = 4; m <= 15; m++) year += of(`${m > 12 ? 2027 : 2026}-${String(m > 12 ? m - 12 : m).padStart(2, "0")}`).保険;
  assert.equal(year, 100000, "12か月の合計は支払額と同じ");
});

test("固定費: 金額が空の項目は数えない。按分月数が空・0 は毎月", () => {
  const { BN } = load();
  const t = [fixedTask("A", { amount: null, start: "2026-01" }), fixedTask("B", { amount: 1000, months: 0, start: "2026-01" })].map(BN.fixed.parse);
  assert.deepEqual(j(BN.fixed.month(t, "2026-02").map((i) => [i.name, i.monthly])), [["B", 1000]]);
});

test("errText: コードごとに直し方の分かる文面", () => {
  const { BN } = load();
  assert.match(BN.errText({ code: "needs_reauth" }), /接続/);
  assert.match(BN.errText({ code: "not_granted" }), /許可/);
  assert.match(BN.errText({ code: "bad_response" }), /想定と違う応答/);
  assert.match(BN.errText({ code: "missing_field", message: "営業日" }), /「営業日」/);
  assert.match(BN.errText({ code: "too_many" }), /10000/);
  assert.match(BN.errText({ code: "zzz", message: "m" }), /読み込めませんでした/);
  assert.match(BN.errText({ code: "tool_error", message: "Forbidden" }, "Asana", "save"), /保存できませんでした.*Forbidden/);
  assert.match(BN.errText({ code: "not_granted" }, "Asana", "save"), /書き込みが許可されていません/);
});

test("readAll: 再試行は1回の読み込みにつき1回まで。待ち時間の指定が長いときは再試行しない", async () => {
  const { BN } = load();
  const again = () => ({ code: "server_unavailable", retryable: true, retryAfterMs: 1 });
  await assert.rejects(BN.readAll(mcpOf([again(), again(), page([])]), "P"), (e) => e.code === "server_unavailable", "2回目の失敗はそのまま失敗");
  // 1ページ目で再試行を使ったら、2ページ目の失敗はやり直さない
  await assert.rejects(BN.readAll(mcpOf([again(), page([{ gid: "1" }], "o1"), again(), page([])]), "P"), (e) => e.code === "server_unavailable");
  const log = [];
  await assert.rejects(BN.readAll(mcpOf([{ code: "server_unavailable", retryable: true, retryAfterMs: 60000 }, page([])], log), "P"), (e) => e.code === "server_unavailable");
  assert.equal(log.length, 1, "長く待つ指定のときは呼び直さない");
});

test("readAll: refresh と opt_fields を呼び出しに渡す", async () => {
  const { BN } = load(); const log = [];
  await BN.readAll(mcpOf([page([])], log), "P", { refresh: true, opt: "name,notes" });
  assert.equal(log[0].opts.cache.refresh, true);
  assert.equal(log[0].input.opt_fields, "name,notes");
  assert.equal(log[0].input.project, "P");
});

test("writeTasks: 失敗しても読み直しの印を付ける。0 件は何もしない", async () => {
  const { BN } = load(); const log = [], v = BN.version();
  await assert.rejects(BN.writeTasks(mcpOf([{ code: "tool_error" }], log), [{ task: "1" }], "prod"));
  assert.equal(BN.version(), v + 1);
  assert.ok(log.some((l) => l.tool === "invalidate"), "失敗しても、書けたかもしれないのでキャッシュを捨てる");
  const log2 = [];
  assert.equal(await BN.writeTasks(mcpOf([], log2), [], "prod"), "ok");
  assert.equal(log2.length, 0);
});

test("canManage: 持ち主か Editor だけ。Promise を待って判定し、分からないときは見せない", async () => {
  const { BN } = load();
  const u = (owner, edit) => ({ isOwner: async () => owner, canEdit: async () => edit });
  assert.equal(await BN.canManage(u(true, false)), true);
  assert.equal(await BN.canManage(u(false, true)), true);
  assert.equal(await BN.canManage(u(false, false)), false, "閲覧だけの人には見せない（Promise をそのまま真と見なさない）");
  assert.equal(await BN.canManage(null), false);
  assert.equal(await BN.canManage({ isOwner: async () => { throw new Error("x"); }, canEdit: async () => true }), false);
  assert.equal(await BN.canManage({ isOwner: async () => null, canEdit: async () => undefined }), false);
});

test("writeDenied: 書き込みが許可されていないコードを見分ける", () => {
  const { BN } = load();
  for (const code of ["not_granted", "not_in_manifest", "approval_required", "blocked_by_policy"]) assert.equal(BN.writeDenied({ code }), true, code);
  for (const code of ["tool_error", "server_unavailable", "env_changed"]) assert.equal(BN.writeDenied({ code }), false, code);
  assert.equal(BN.writeDenied(null), false);
});

test("項目の読み取り: テキスト・選択肢・数値・日付", () => {
  const { BN } = load();
  const f = BN.fieldsOf({ custom_fields: [cf("店舗", " node "), cf("状態", { enum: "対象外" }), cf("金額", 0), cf("空", null),
    { name: "営業日", date_value: { date: "2026-11-15" } }, { name: "日付なし", date_value: null }] });
  assert.equal(BN.txt(f["店舗"]), "node");
  assert.equal(BN.txt(f["状態"]), "対象外");
  assert.equal(BN.txt(f["空"]), ""); assert.equal(BN.txt(undefined), "");
  assert.equal(BN.num(f["金額"]), 0, "0 は 0（空ではない）");
  assert.equal(BN.num(f["空"]), null); assert.equal(BN.num(undefined), null);
  assert.equal(BN.dateOf(f["営業日"]), "2026-11-15"); assert.equal(BN.dateOf(f["日付なし"]), null);
});

test("環境: 不正な値は本番。localStorage が使えなくても動く", () => {
  const a = load(); a.BN.env.set("test"); a.BN.env.set("zzz");
  assert.equal(a.BN.env.get(), "prod");
  const win = { localStorage: { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } }, dispatchEvent() {},
    CustomEvent: class { constructor(t, i) { this.detail = i.detail; } }, setTimeout, Date, Math };
  win.window = win; vm.runInNewContext(SRC, win);
  assert.equal(win.BN.env.get(), "prod"); win.BN.env.set("test"); assert.equal(win.BN.env.get(), "test");
});

test("記録ありの判定（contract.md §5 の 1〜4）", () => {
  const { BN } = load(); const c = (...x) => j(BN.coverage(...x));
  // 1. 記録が無い・最初の記録が期間より後 → 未記録
  assert.equal(c("purchase", null, null, "2026-11-01", "2026-11-15").s, "none");
  assert.equal(c("purchase", "2026-12-01", "2026-12-01", "2026-11-01", "2026-11-15").s, "none");
  // 2. 取り込みの開始日（仕入 2025-11-01・備品 2026-08-01）より前から始まる期間で、最初の記録が期間の途中 → 一部のみ
  assert.deepEqual(c("purchase", "2025-11-06", "2026-11-12", "2025-10-27", "2025-11-09"), { s: "partial", from: "2025-11-06", last: "2026-11-12" });
  assert.deepEqual(c("supplies", "2026-08-06", "2026-11-12", "2026-07-27", "2026-08-09"), { s: "partial", from: "2026-08-06", last: "2026-11-12" });
  // 開始日以降に始まる期間は、最初の記録が途中でも記録済み（最初の月を「一部のみ」のままにしない）
  assert.equal(c("purchase", "2025-11-06", "2026-11-12", "2025-11-01", "2025-11-30").s, "full");
  assert.equal(c("purchase", "2026-08-06", "2026-11-12", "2026-08-01", "2026-08-31").s, "full");
  assert.equal(c("supplies", "2026-08-06", "2026-11-12", "2026-08-01", "2026-08-31").s, "full");
  // 3. いちばん新しい記録が、仕入 10 日・備品 14 日以上前 → 一部のみ（取り込みの遅れ）
  assert.equal(c("purchase", "2026-08-06", "2026-11-05", "2026-11-09", "2026-11-14").s, "full", "9 日前は記録済み");
  assert.deepEqual(c("purchase", "2026-08-06", "2026-11-05", "2026-11-09", "2026-11-15"), { s: "partial", lag: true, last: "2026-11-05" });
  assert.equal(c("supplies", "2026-08-05", "2026-11-02", "2026-11-09", "2026-11-15").s, "full", "備品は 13 日前まで記録済み");
  assert.equal(c("supplies", "2026-08-05", "2026-11-01", "2026-11-09", "2026-11-15").s, "partial");
  // 4. 期間内が 0 件でも、前後に記録があれば記録済み（過去の期間は、後の記録があるので遅れにならない）
  assert.equal(c("purchase", "2026-08-06", "2026-11-12", "2026-09-28", "2026-09-30").s, "full");
});

test("固定費: 同じ項目に実績が2つ・通常が同じ開始月で2つあっても、1つだけを数える", () => {
  const { BN } = load();
  const t = [fixedTask("電気", { amount: 100, start: "2026-01" }), fixedTask("電気", { amount: 200, start: "2026-01" }),
    fixedTask("ガス", { amount: 10, start: "2026-01" }), fixedTask("ガス", { amount: 30, start: "2026-03", kind: "実績" }), fixedTask("ガス", { amount: 50, start: "2026-05", kind: "実績" })].map(BN.fixed.parse);
  const of = (m) => j(Object.fromEntries(BN.fixed.month(t, m).map((i) => [i.name, i.monthly])));
  assert.deepEqual(of("2026-02"), { 電気: 100, ガス: 10 }, "同じ開始月なら先にあるもの");
  assert.deepEqual(of("2026-04"), { 電気: 100, ガス: 30 });
  assert.deepEqual(of("2026-06"), { 電気: 100, ガス: 50 }, "実績どうしは開始月が新しいもの");
});

/* ---------- 月ごとの売上・コスト（BN.ledger。コスト管理とホームのダッシュボード） ---------- */
const dt = (name, d) => ({ name, date_value: d ? { date: d } : null });
const slip = (id, d, amt, o = {}) => ({ custom_fields: [cf("伝票ID", id), dt("営業日", d), cf("伝票金額", amt), cf("伝票ステータス", { enum: o.status || "入金済み" }),
  cf("決済手数料", o.fee ?? 0), cf("入金予定額", o.payout ?? null)] });
const payTask = (m, v, o = {}) => ({ custom_fields: [cf("対象月", m), cf("給与", v), cf("時給の分", o.hourly ?? 0), cf("給与ステータス", { enum: o.status || "確定" })] });
const purTask = (id, d, v, o = {}) => ({ custom_fields: [cf("仕入記録ID", id), dt("営業日", d), cf("仕入ステータス", { enum: o.status || "取り込み済み" }), cf("仕入金額（税込）", v), cf("店舗", o.store ?? null)] });
const supTask = (d, v, o = {}) => ({ custom_fields: [dt("営業日", d), cf("備品ステータス", { enum: o.status || "取り込み済み" }), cf("金額（税込）", v), cf("店舗", o.store ?? null), cf("備品区分", { enum: o.kind || "備品・消耗品" })] });

test("ledger: 売上・レンタル・費目を月ごとに集計し、そろった月だけ利益を出す", async () => {
  const { BN } = load(); const log = [];
  const pages = [
    page([slip("S1", "2026-10-03", 50000, { fee: 1500 }), slip("S2", "2026-10-03", 30000), slip("S3", "2026-10-10", 9999, { status: "対象外" }),
          slip("RS-IB-202610", "2026-10-31", 0, { payout: 40000 }), slip("S4", "2026-11-02", 20000)]),
    ...(BN.IDS.hist.prod ? [page([])] : []),   // 過去実績（空。本番の台帳があるときだけ読む）
    page([fixedTask("家賃", { amount: 60000, start: "2026-01" })]),
    page([payTask("2026-10", 20000), payTask("2026-11", 5000, { status: "見込み" })]),
    page([purTask("P-1", "2026-10-05", 10000), purTask("M-1", null, 0), purTask("P-2", "2026-10-20", 999, { status: "対象外" }), purTask("P-3", "2026-11-09", 3000)]),
    page([supTask("2026-08-03", 100), supTask("2026-10-07", 2000), supTask("2026-11-08", 500), supTask("2026-10-08", 777, { store: "node" })]),
  ];
  const L = BN.ledger.create("prod"); let steps = 0;
  assert.equal(await BN.ledger.load(mcpOf(pages, log), L, { step: () => steps++ }), true);
  assert.equal(steps, 6);
  assert.deepEqual(j(log.map((l) => l.input.project)), [BN.IDS.slips.prod, ...(BN.IDS.hist.prod ? [BN.IDS.hist.prod] : []), BN.IDS.fixed.prod, BN.IDS.payroll.prod, BN.IDS.purchase.prod, BN.IDS.supplies.prod]);
  const now = Date.UTC(2026, 10, 15, 3);   // 2026-11-15 12:00 JST
  const oct = j(BN.ledger.month(L, "2026-10", now));
  assert.equal(oct.sales, 80000); assert.equal(oct.rent, 40000); assert.equal(oct.revenue, 120000); assert.equal(oct.slipCount, 2);
  assert.equal(oct.c.fee.v, 1500); assert.equal(oct.c.labor.v, 20000); assert.equal(oct.c.purchase.v, 10000); assert.equal(oct.c.supplies.v, 2000); assert.equal(oct.fixed, 60000);
  assert.equal(oct.complete, true); assert.equal(oct.known, 93500); assert.equal(oct.profit, 26500);
  assert.deepEqual(j(L.daily["2026-10-03"]), { sales: 80000, n: 2 }, "日ごとの売上（レンタル・取消を除く）");
  const nov = j(BN.ledger.month(L, "2026-11", now));
  assert.equal(nov.c.labor.s, "est"); assert.equal(nov.est, true); assert.equal(nov.complete, true);
  assert.equal(nov.c.rent.s, "none", "レンタルの月次確定値がまだ無い月");
  assert.equal(nov.settled, false); assert.equal(nov.profit, null, "レンタルが未確定の月は利益を断定しない（§5）");
  assert.equal(nov.ref, 20000 - (5000 + 3000 + 500 + 0 + 60000), "参考値は出す");
  assert.equal(oct.c.rent.s, "ok"); assert.equal(oct.settled, true);
  const sep = j(BN.ledger.month(L, "2026-09", now));
  assert.equal(sep.c.labor.s, "none"); assert.equal(sep.c.rent.s, "ok", "後の月に確定値があれば、その月のレンタルは 0 円の確定"); assert.equal(sep.c.rent.v, 0); assert.equal(sep.complete, false); assert.equal(sep.profit, null, "給与の無い月は利益を断定しない");
  assert.equal(sep.c.purchase.s, "none", "最初の仕入より前の月は未記録");
  assert.equal(sep.c.supplies.s, "ok"); assert.equal(sep.c.supplies.v, 0, "前後に記録があれば 0 円の記録済み");
});

test("ledger: 読めなかった費目は null（0 円にしない）。伝票だけの読み込みは費用を読まない", async () => {
  const { BN } = load();
  const L = BN.ledger.create("test");
  await BN.ledger.load(mcpOf([page([slip("S1", "2026-11-02", 20000)]), page([]), { code: "not_granted" }, page([payTask("2026-11", 1000)]), page([]), page([])]), L);   // 2つ目は過去実績（空）
  const m = j(BN.ledger.month(L, "2026-11", Date.UTC(2026, 10, 15, 3)));
  assert.equal(m.c.fixed.s, "error"); assert.equal(m.fixed, null); assert.equal(m.complete, false); assert.equal(m.profit, null);
  assert.equal(L.fixedError.code, "not_granted");
  const V = BN.ledger.create("prod"); const log = [];
  await BN.ledger.load(mcpOf([page([slip("S1", "2026-11-02", 20000)])], log), V, { cost: false });
  assert.equal(log.length, 1, "閲覧だけの人は伝票だけを読む");
  const v = j(BN.ledger.month(V, "2026-11", Date.UTC(2026, 10, 15, 3)));
  assert.equal(v.revenue, 20000); assert.equal(v.c.labor.s, "off"); assert.equal(v.profit, null);
  // 新しい読み込みが始まったら、古い結果を書かない
  const S = BN.ledger.create("prod"); let alive = true;
  const mcp = { callTool: async () => { alive = false; return page([slip("S1", "2026-11-02", 1)]); } };
  assert.equal(await BN.ledger.load(mcp, S, { live: () => alive }), false);
  assert.equal(S.slips, null);
});

test("ポータルの版は X.Y.Z の形", () => {
  const { BN } = load();
  assert.match(BN.VERSION, /^\d+\.\d+\.\d+$/);
});

test("推移に出す月: 年は1〜12月、月・週はその月までの12か月。今月より先と記録の前は出さない", () => {
  const { BN } = load();
  const M = (m) => ({ kind: "month", start: m + "-01", end: m + "-28" });
  const t = "2026-11-17";
  assert.deepEqual(j(BN.trendMonths(M("2026-11"), t, "2025-01")), ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]);
  assert.deepEqual(j(BN.trendMonths(M("2026-11"), t, "2026-08")), ["2026-08", "2026-09", "2026-10", "2026-11"], "記録の始まりより前は出さない");
  assert.deepEqual(j(BN.trendMonths(M("2026-09"), t, "2026-08")), ["2026-08", "2026-09"], "選んだ月まで");
  assert.deepEqual(j(BN.trendMonths({ kind: "year", start: "2026-01-01", end: "2026-12-31" }, t, "2026-08")), ["2026-08", "2026-09", "2026-10", "2026-11"], "年は今月まで");
  assert.deepEqual(j(BN.trendMonths({ kind: "week", start: "2026-11-30", end: "2026-11-30" }, "2026-11-30", null, 3)), ["2026-09", "2026-10", "2026-11"]);
  assert.deepEqual(j(BN.trendMonths(M("2026-11"), t, "2026-12")), ["2026-11"], "1か月も残らなければ最後の月だけ");
  assert.deepEqual(j(BN.trendMonths(M("2027-01"), "2026-12-31", null, 2)), ["2026-11", "2026-12"], "今月より先は出さない（年をまたぐ）");
});

test("前月の行: 今月は差を出さない。費用は増えたら赤（neg）、売上は増えたら緑（pos）", () => {
  const { BN } = load();
  assert.equal(j(BN.prevRows(100, 80, "2026-10", true, true)).length, 1);
  const cost = j(BN.prevRows(100, 80, "2026-10", false, true)), sales = j(BN.prevRows(100, 80, "2026-10", false, false));
  assert.equal(cost[1][1], "+¥20"); assert.equal(cost[1][3].cls, "neg"); assert.equal(sales[1][3].cls, "pos");
  assert.equal(j(BN.prevRows(80, 80, "2026-10", false, true))[1][1], "±¥0");
});

/* ---------- 過去実績（BN.hist・BN.ledger。contract.md §3d）。金額は架空 ---------- */
const histTask = (m, code, item, kind, v, o = {}) => ({ name: `${m} ${item}`, custom_fields: [cf("過去実績ID", `H-${m.replace("-", "")}-${code}`), cf("対象月", m), cf("科目", item),
  cf("過去実績区分", { enum: kind }), cf("金額（資料）", v), cf("資料の期間", o.period ?? `${m}-01〜${m}-28`), cf("出典", `${m.replace("-", "")}_月次損益計算書.xlsx`),
  cf("並び順", o.order ?? 1), cf("過去実績ステータス", { enum: o.status || "有効" }), cf("店舗", o.store ?? null)] });
/* 1か月分の資料（2026-07 以降の形）。売上 1000、原価 200、販管費 = 地代 300 + 店長 100 + バイト 50 + 広告 20 + 手数料 25.5 + 通信 4.5 = 500、営業利益 300 */
const histMonthTasks = (m, o = {}) => [
  histTask(m, "sales_null", "売上高（Bar null）", "売上高", 1000, { order: 1 }),
  histTask(m, "cogs_null", "売上原価（Bar null）", "売上原価", 200, { order: 2 }),
  histTask(m, "gross", "売上総利益", "合計", 800, { order: 3 }),
  histTask(m, "rent", "地代家賃", "販管費", 300, { order: 4 }),
  histTask(m, "labor_owner", "人件費(店長)", "販管費", 100, { order: 5 }),
  histTask(m, "labor_staff", "人件費(バイト)", "販管費", 50, { order: 6 }),
  histTask(m, "ad", "広告宣伝費", "販管費", 20, { order: 7 }),
  histTask(m, "fee", "決済手数料", "販管費", o.fee ?? 25.5, { order: 8 }),
  histTask(m, "comm", "通信費", "販管費", 4.5, { order: 9 }),
  histTask(m, "sga_total", "販管費合計", "合計", 500, { order: 10 }),
  histTask(m, "operating", "営業利益", "合計", o.operating ?? 300, { order: 11 }),
  histTask(m, "dividend", "配当金（出資百万円あたり）", "配当", 20000, { order: 12 }),
];
const NOW = Date.UTC(2026, 10, 15, 3);   // 2026-11-15 12:00 JST
async function histLedger(histRows, extra = {}) {
  const { BN } = load(), log = [];
  const pages = [page([slip("S1", "2026-09-05", 7777), slip("S2", "2026-10-03", 50000, { fee: 1500 })]), page(histRows),
    page([fixedTask("家賃", { amount: 60000, start: "2026-01" })]), page([payTask("2026-10", 20000)]),
    page([purTask("P-1", "2026-08-05", 10000), purTask("P-2", "2026-10-05", 10000)]), page([supTask("2026-08-03", 100), supTask("2026-10-07", 2000)])];
  if (extra.histError) pages[1] = extra.histError;
  const L = BN.ledger.create("test");
  await BN.ledger.load(mcpOf(pages, log), L);
  return { BN, L, log };
}

test("過去実績: 資料の行を月ごとにまとめ、対象外・月の無い行を除く。店舗のある行（別の店）は other に分ける", () => {
  const { BN } = load();
  const rows = [...histMonthTasks("2026-07"), histTask("2026-07", "comm", "通信費", "販管費", 9, { status: "対象外", order: 99 }),
    histTask("2026-07", "rent", "地代家賃", "販管費", 9, { store: "node" }), histTask("2026-7", "rent", "地代家賃", "販管費", 9)].map(BN.hist.parse);
  assert.equal(rows[0].code, "sales_null"); assert.equal(rows[0].amount, 1000); assert.equal(rows[7].amount, 25.5);
  const by = j(BN.hist.byMonth(rows));
  assert.deepEqual(Object.keys(by), ["2026-07"]);
  assert.equal(by["2026-07"].rows.length, 12); assert.equal(by["2026-07"].rows[11].code, "dividend", "並び順のとおり");
  assert.deepEqual(by["2026-07"].other.map((r) => [r.code, r.store]), [["rent", "node"]]);
  assert.equal(by["2026-07"].source, "202607_月次損益計算書.xlsx");
});

test("過去実績: 境目までの月は資料の値。費目はシステムの分け方で、売上 − 費用 ＝ 資料の営業利益", async () => {
  const { BN, L, log } = await histLedger([...histMonthTasks("2026-07"), ...histMonthTasks("2026-09"), ...histMonthTasks("2026-10", { operating: 300 })]);
  assert.equal(log[1].input.project, BN.IDS.hist.test, "伝票の次に過去実績を読む");
  assert.equal(L.histState, "ok");
  const jul = j(BN.ledger.month(L, "2026-07", NOW));
  assert.equal(jul.hist.s, "ok"); assert.equal(jul.revenue, 1000); assert.equal(jul.sales, 1000); assert.equal(jul.rent, 0);
  assert.equal(jul.c.purchase.v, 200); assert.equal(jul.c.labor.v, 70, "人件費 ＝ バイト ＋ 広告宣伝費（バック）"); assert.equal(jul.c.fee.v, 25.5); assert.equal(jul.c.supplies.v, 0, "行の無い費目は 0 円");
  assert.equal(jul.fixed, 404.5, "固定費 ＝ 地代家賃 ＋ 人件費(店長) ＋ 通信費");
  assert.deepEqual(jul.c.fixed.f.items.map((i) => [i.name, i.category, i.kind]), [["地代家賃", "家賃・共益費", "過去実績"], ["人件費(店長)", "その他", "過去実績"], ["通信費", "契約・サービス", "過去実績"]]);
  assert.equal(jul.known, 700); assert.equal(jul.profit, 300); assert.equal(jul.hist.operating, 300); assert.equal(jul.hist.mismatch, false);
  assert.equal(jul.complete, true); assert.equal(jul.settled, true);
  ["labor", "purchase", "supplies", "fee", "fixed", "rent"].forEach((k) => assert.equal(jul.c[k].s, "ok", k));
  // 9月はシステムの伝票（7,777）や仕入があっても、資料の値だけ（混ぜない）
  const sep = j(BN.ledger.month(L, "2026-09", NOW));
  assert.equal(sep.revenue, 1000); assert.equal(sep.c.purchase.v, 200);
  // 10月（境目の後）はシステムの値。資料の値は比べるために残る
  const oct = j(BN.ledger.month(L, "2026-10", NOW));
  assert.equal(oct.hist, undefined); assert.equal(oct.revenue, 50000); assert.equal(oct.c.labor.v, 20000);
  const cmp = j(BN.hist.compare(L, "2026-10"));
  assert.equal(cmp.revenue, 1000); assert.equal(cmp.profit, 300);
  assert.equal(BN.hist.compare(L, "2026-09"), null, "境目までの月は比べる相手ではない（そのまま出している）");
  // 資料の無い境目までの月（8月）はシステムの記録
  const aug = j(BN.ledger.month(L, "2026-08", NOW));
  assert.equal(aug.hist, undefined); assert.equal(aug.c.purchase.v, 10000);
});

test("過去実績: 営業利益が内訳と合わない月・金額が空の行のある月を知らせる", async () => {
  const blank = histMonthTasks("2026-06"); blank[7] = histTask("2026-06", "fee", "決済手数料", "販管費", null, { order: 8 });
  const { BN, L } = await histLedger([...histMonthTasks("2026-07", { operating: 299 }), ...blank]);
  const jul = j(BN.ledger.month(L, "2026-07", NOW));
  assert.equal(jul.hist.mismatch, true); assert.equal(jul.profit, 300, "利益は内訳から計算した値");
  const jun = j(BN.ledger.month(L, "2026-06", NOW));
  assert.equal(jun.c.fee.s, "partial"); assert.equal(jun.c.labor.s, "ok"); assert.equal(jun.complete, false); assert.equal(jun.profit, null);
  assert.deepEqual(jun.hist.blank, ["決済手数料"]);
});

test("過去実績: 読み込み中・読めなかったときは、境目までの月に 0 円を出さない。閲覧だけの人・台帳の無い環境はこれまでどおり", async () => {
  const { BN, L } = await histLedger([], { histError: { code: "not_granted" } });
  assert.equal(L.histState, "error");
  const jul = j(BN.ledger.month(L, "2026-07", NOW));
  assert.equal(jul.hist.s, "error"); assert.equal(jul.revenue, null); assert.equal(jul.c.labor.s, "error"); assert.equal(jul.profit, null);
  const oct = j(BN.ledger.month(L, "2026-10", NOW));
  assert.equal(oct.revenue, 50000, "境目の後は影響しない");
  const W = BN.ledger.create("test");
  assert.equal(j(BN.ledger.month(W, "2026-07", NOW)).hist.s, "wait", "読み込みの前");
  const V = BN.ledger.create("test");
  await BN.ledger.load(mcpOf([page([slip("S1", "2026-07-02", 20000)])]), V, { cost: false });
  const v = j(BN.ledger.month(V, "2026-07", NOW));
  assert.equal(v.hist, undefined); assert.equal(v.revenue, 20000, "閲覧だけの人は過去実績を読まない");
  const { BN: B2 } = load();
  const P = B2.ledger.create("prod"); B2.IDS.hist.prod = "";
  await B2.ledger.load(mcpOf([page([]), page([]), page([]), page([]), page([])]), P);
  assert.equal(P.histState, "none"); assert.equal(j(B2.ledger.month(P, "2026-07", NOW)).hist, undefined);
  assert.equal(BN.hist.UNTIL, "2026-09");
});

test("過去実績: 別の店（SPICE DRINK）の行は数えず、営業利益はその分を除いて突き合わせる", async () => {
  // 2026-01: Bar null 売上 1000・原価 200、SPICE 売上 99・原価 9。資料の営業利益 ＝ (1099 − 209) − 500 ＝ 390。Bar null の分 ＝ 390 − 99 + 9 ＝ 300
  const m = "2026-01", base = histMonthTasks(m, { operating: 390 });
  const spice = [histTask(m, "sales_spice", "売上高（SPICE DRINK by//nu）", "売上高", 99, { order: 1.5, store: "SPICE DRINK by//nu" }),
    histTask(m, "sales_total", "売上高合計", "合計", 1099, { order: 1.6 }),
    histTask(m, "cogs_spice", "売上原価（SPICE DRINK by//nu）", "売上原価", 9, { order: 2.5, store: "SPICE DRINK by//nu" })];
  const { BN, L } = await histLedger([...base, ...spice]);
  const jan = j(BN.ledger.month(L, m, NOW));
  assert.equal(jan.revenue, 1000, "SPICE の売上・売上高合計は数えない"); assert.equal(jan.c.purchase.v, 200);
  assert.equal(jan.profit, 300); assert.equal(jan.hist.operating, 300); assert.equal(jan.hist.sheetOperating, 390); assert.equal(jan.hist.calc, 300);
  assert.equal(jan.hist.mismatch, false); assert.equal(jan.hist.other.length, 2);
});

test("過去実績: 金額が空の行がある月は「合わない」にしない。境目をまたぐ比べ方に使う印", async () => {
  const blank = histMonthTasks("2026-06"); blank[0] = histTask("2026-06", "sales_null", "売上高（Bar null）", "売上高", null, { order: 1 });
  const { BN, L } = await histLedger(blank);
  const jun = j(BN.ledger.month(L, "2026-06", NOW));
  assert.equal(jun.revenue, null); assert.equal(jun.hist.mismatch, false, "空の行があれば突き合わせない"); assert.deepEqual(jun.hist.blank, ["売上高（Bar null）"]);
  assert.equal(jun.profit, null);
});

test("過去実績: SPICE 以外の店舗の行は営業利益の突き合わせに使わず、Bar null の行が無い月は資料の月にしない", async () => {
  const m = "2026-07", rows = [...histMonthTasks(m), histTask(m, "x", "福岡の売上", "売上高", 5000, { store: "node", order: 99 }),
    histTask("2026-08", "x", "福岡の売上", "売上高", 5000, { store: "node" }),
    histTask(m, "sales_spice", "売上高（SPICE DRINK by//nu）", "売上高", null, { store: "SPICE DRINK by//nu", order: 1.5 })];
  const { BN, L } = await histLedger(rows);
  const jul = j(BN.ledger.month(L, m, NOW));
  assert.equal(jul.hist.operating, 300, "node の行は営業利益を変えない"); assert.equal(jul.hist.mismatch, false);
  assert.deepEqual(jul.hist.blank, ["売上高（SPICE DRINK by//nu）"], "SPICE の金額が空なら一部のみ"); assert.equal(jul.complete, false);
  const aug = j(BN.ledger.month(L, "2026-08", NOW));
  assert.equal(aug.hist, undefined, "ほかの店の行だけの月はシステムの記録"); assert.equal(aug.c.purchase.v, 10000);
});

/* ---------- 2026-12-02 本人の指摘「スタッフ管理で時給等を入力しても反映されない。人件費が正しく出ず、ダッシュボードで見れない」 ---------- */
// 本番の 11 月（光）の形。台帳を入れる前は、給与の見込みはバック率・時給が空で 0 円、勤怠の時給の額も空だった
const hikaruLedger = { kind: "スタッフ", wage: 2500, wageFrom: "2026-10-27", rate: 10 };
const hikaruAtt = (amt) => [["2026-11-03", 1], ["2026-11-04", 7.5], ["2026-11-07", 7.83], ["2026-11-21", 3.75]]
  .map(([date, hours]) => ({ date, hours, wageAmt: amt ? Math.trunc(hours * 2500) : null }));

test("反映待ち: 台帳を保存した直後（worker が計算し直す前）は、前の条件の給与を「反映待ち」と見分ける（不具合の再現）", () => {
  const { BN } = load();
  const before = { status: "見込み", rate: null, kind: "スタッフ", wagePart: 0 };
  assert.equal(BN.laborStale(hikaruLedger, before, hikaruAtt(false)), true, "勤怠の時給の額が空のまま");
  assert.equal(BN.laborStale(hikaruLedger, before, hikaruAtt(true)), true, "勤怠は直ったが、給与の記録がまだ");
  const after = { status: "見込み", rate: 10, kind: "スタッフ", wagePart: 50200 };
  assert.equal(BN.laborStale(hikaruLedger, after, hikaruAtt(true)), false, "worker が計算し直したあと（本番の 12/01 19:00 以降の値）");
  assert.equal(hikaruAtt(true).reduce((x, r) => x + r.wageAmt, 0), 50200, "時給の額は worker と同じ切り捨て（7.83h × 2500 = 19575）");
});

test("反映待ち: バック率・区分・時給の変更、プロモーター、確定した月、適用開始日より前の勤務", () => {
  const { BN } = load();
  const doc = { status: "計算済み", rate: 10, kind: "スタッフ", wagePart: 50200 };
  assert.equal(BN.laborStale({ ...hikaruLedger, rate: 12 }, doc, hikaruAtt(true)), true, "バック率を変えた");
  assert.equal(BN.laborStale({ ...hikaruLedger, kind: "プロモーター" }, doc, hikaruAtt(true)), true, "プロモーターにした（時給の額が残っている）");
  assert.equal(BN.laborStale({ ...hikaruLedger, wage: 3000, wageFrom: "2026-11-05" }, doc, hikaruAtt(true)), true, "11/5 からの時給を変えた（11/7・11/21 が前の額）");
  assert.equal(BN.laborStale({ ...hikaruLedger, wage: 3000, wageFrom: "2026-12-01" }, doc, hikaruAtt(true)), false, "来月からの時給は、この月の勤務に関係ない");
  assert.equal(BN.laborStale(hikaruLedger, { ...doc, status: "確定" }, hikaruAtt(false)), false, "確定した月は見ない");
  assert.equal(BN.laborStale({ kind: "プロモーター", wage: null, wageFrom: "", rate: null }, { status: "見込み", rate: null, kind: "プロモーター", wagePart: 0 }, []), false, "えりか（プロモーター・バック率なし）");
  assert.equal(BN.laborStale({ kind: "", wage: null, wageFrom: "", rate: null }, null, [{ date: "2026-11-03", hours: 1, wageAmt: null }]), false, "時給が無い人は、時給の額が空でも反映待ちではない（時給未設定）");
  assert.equal(BN.laborStale(hikaruLedger, null, hikaruAtt(true)), false, "給与の記録が無い月（勤怠は今の時給）");
});

test("今月の人件費: 給与の記録が1件も無い今月（自動計算の月）は「見込み ¥0」にして、利益を出す。過去の月は記録なしのまま", async () => {
  const { BN } = load();
  const pages = [
    page([slip("S1", "2026-12-01", 30000), slip("S2", "2026-11-20", 10000)]),
    ...(BN.IDS.hist.prod ? [page([])] : []),
    page([fixedTask("家賃", { amount: 60000, start: "2026-01" })]),
    page([payTask("2026-11", 146125, { status: "見込み" })]),
    page([purTask("P-1", "2026-11-25", 1000), purTask("P-2", "2026-12-01", 2000)]),
    page([supTask("2026-11-20", 100), supTask("2026-12-01", 300)]),
  ];
  const L = BN.ledger.create("prod");
  await BN.ledger.load(mcpOf(pages), L);
  const now = Date.UTC(2026, 11, 1, 18);   // 2026-12-02 03:00 JST（営業日は 12/01）
  const dec = j(BN.ledger.month(L, "2026-12", now));
  assert.deepEqual(dec.c.labor, { s: "est", v: 0 }, "以前は「記録なし」で、ダッシュボードに人件費と利益が出なかった");
  assert.equal(dec.complete, true); assert.equal(dec.est, true);
  assert.equal(dec.ref, 30000 - (0 + 2000 + 300 + 0 + 60000));
  const nov = j(BN.ledger.month(L, "2026-11", now));
  assert.deepEqual(nov.c.labor, { s: "est", v: 146125 }, "11 月は給与の見込みの合計");
  const oct = j(BN.ledger.month(L, "2026-10", now));
  assert.equal(oct.c.labor.s, "none", "過去の月で記録が無いのは「記録なし」（0 円にしない）");
  const L2 = BN.ledger.create("prod");
  await BN.ledger.load(mcpOf([page([]), ...(BN.IDS.hist.prod ? [page([])] : []), page([]), { code: "not_granted" }, page([]), page([])]), L2);
  assert.equal(j(BN.ledger.month(L2, "2026-12", now)).c.labor.s, "error", "給与を読めないときは 0 円にしない");
});

test("給与の自動計算を始めた月は sales.toml の payroll_since と同じ", () => {
  const { BN } = load();
  const toml = readFileSync(fileURLToPath(new URL("../../sales.toml", import.meta.url)), "utf8");
  const m = toml.match(/^payroll_since\s*=\s*"(\d{4}-\d{2})"/m);
  assert.ok(m, "sales.toml に payroll_since がある");
  assert.equal(BN.ledger.PAYROLL_SINCE, m[1]);
});

test("反映待ち: 管理者にした人は見ない（給与の対象外で、worker は計算し直さない）", () => {
  const { BN } = load();
  assert.equal(BN.laborStale({ ...hikaruLedger, kind: "管理者" }, { status: "計算済み", rate: 10, kind: "スタッフ", wagePart: 50200 }, hikaruAtt(true)), false);
});

/* ---------- 段階制のバック率（2026-12-02 本人の表。sales.toml の [labor] back_tiers・back_tier_staff と同じ値） ---------- */
test("段階制のバック率: 月の売上の合計で率を1つ決める。境目の金額は上の段", () => {
  const { BN } = load();
  const cases = [[0, 10], [296000, 10], [299999, 10], [300000, 15], [399999, 15], [400000, 20], [599999, 20], [600000, 23], [999999, 23], [1000000, 25], [3e6, 25]];
  cases.forEach(([sales, rate]) => assert.equal(BN.back.rate(sales), rate, `${sales}円`));
  assert.equal(BN.back.tiered("A1220968282938116"), true, "えりか");
  assert.equal(BN.back.tiered("L7b3287038d"), false, "光は台帳の率");
  assert.equal(BN.back.text(), "30万円未満 10%・30万円〜 15%・40万円〜 20%・60万円〜 23%・100万円〜 25%");
});

test("段階制のバック率: sales.toml と同じ表・同じ人", () => {
  const { BN } = load();
  const toml = readFileSync(fileURLToPath(new URL("../../sales.toml", import.meta.url)), "utf8");
  const arr = (key) => JSON.parse(toml.match(new RegExp(String.raw`^${key}\s*=\s*(\[.*\])\s*(#.*)?$`, "m"))[1]);
  assert.deepEqual(j(BN.back.TIERS), arr("back_tiers"));
  assert.deepEqual(j(BN.back.STAFF), arr("back_tier_staff"));
});

test("反映待ち: 段階制の人は、給与の記録の売上で決まる率と比べる（台帳の率は空のまま）", () => {
  const { BN } = load();
  const erika = { sid: "A1220968282938116", kind: "プロモーター", wage: null, wageFrom: "", rate: null };
  assert.equal(BN.laborStale(erika, { status: "計算済み", rate: 10, kind: "プロモーター", wagePart: 0, sales: 296000 }, []), false);
  assert.equal(BN.laborStale(erika, { status: "計算済み", rate: 10, kind: "プロモーター", wagePart: 0, sales: 300000 }, []), true, "30万円になったのに 10% のまま");
  assert.equal(BN.laborStale(erika, { status: "見込み", rate: null, kind: "プロモーター", wagePart: 0, sales: 0 }, []), true, "段階制にする前の記録（率が空）");
});

test("段階制のバック率: 人ごとの率・見出し・負の売上（スタッフ管理が使う）", () => {
  const { BN } = load(), E = "A1220968282938116", K = "L7b3287038d";
  assert.equal(BN.back.rateFor(E, 50, 300000), 15, "段階制の人は台帳の率を使わない");
  assert.equal(BN.back.rateFor(K, 10, 5000000), 10, "ほかの人は台帳の率");
  assert.equal(BN.back.rateFor(K, null, 0), null);
  assert.equal(BN.back.rate(-5000), 10, "返金で月の合計が負でも最初の段");
  assert.equal(BN.back.label(E, 15), "バック（段階制 15%）");
  assert.equal(BN.back.label(E, undefined), "バック（段階制）", "月で率が違う期間");
  assert.equal(BN.back.label(K, 10), "バック（10%）");
  assert.equal(BN.back.label(K, null), "バック（—）");
});

/* ---------- 伝票の持ち主（プロモーターフラグ。2026-12-02 本人の依頼）。事例は worker のテストと同じファイル ---------- */
const CASES = JSON.parse(readFileSync(fileURLToPath(new URL("../promoter_cases.json", import.meta.url)), "utf8"));

test("伝票の持ち主: worker（test_promoter_owner.py）と同じ事例で同じ答え", () => {
  const { BN } = load();
  assert.equal(BN.slips.PROMOTER_SINCE, CASES.promoter_since);
  const slips = BN.slips.owners(CASES.staff, CASES.cases.map((c) => ({ date: c.date, promoter: c.promoter, sender: c.sender })));
  CASES.cases.forEach((c, i) => {
    const label = `${c.promoter || "-"}/${c.sender || "-"}/${c.date}`;
    assert.equal(slips[i].sid, c.sid, label);
    assert.equal(slips[i].lost, c.lost ?? (c.sid == null), label + "（lost）");
    if (c.promoter.trim() && BN.slips.uses(c.date)) {
      assert.equal(slips[i].byPromoter, true, label);
      assert.equal(BN.slips.promoter(CASES.staff, c.promoter).why, c.why, label + "（理由）");
    }
  });
});

test("伝票の持ち主: カタカナをひらがなにそろえる・月の境目", () => {
  const { BN } = load();
  assert.equal(BN.slips.key("エリカ様"), "えりか");
  assert.equal(BN.slips.key("ヴァ ヵヶ"), "ゔぁゕゖ");
  assert.equal(BN.slips.uses("2026-11-30"), false);
  assert.equal(BN.slips.uses("2026-12-01"), true);
  assert.equal(BN.slips.uses(""), false);
});
