/* Bar null ポータルの共通部品（window.BN）。
   index.html が shared.css と一緒に読み込み、各ページ（pages/*.html）より先に実行する。
   ここに置くもの: 読むプロジェクトの ID、環境（本番／テスト）、Asana の読み書き、固定費の計算、営業日。
   各ページは、これらを自分で持たずに BN を使う（同じものを複数のページに書かない）。
   約束は sales/docs/profit/contract.md。ID は sales/asana_ids.json と同じ値。テストは sales/tests/js/。 */
(function (root) {
  "use strict";

  /* ---------- 読むプロジェクト（Asana）。ID を変えるときはここだけ直す ---------- */
  const IDS = {
    slips:      { prod: "1219600211224482", test: "1219599891506891" },   // 伝票（売上）
    attendance: { prod: "1220540459660621", test: "1220538844505828" },   // 勤怠（contract.md §2-1）
    ledger:     { prod: "1220540292450542", test: "1220538673010390" },   // スタッフ台帳（§2-2）
    payroll:    { prod: "1220540272766453", test: "1220538739321087" },   // 給与（§2-3）
    purchase:   { prod: "1220540183336163", test: "1220538960472686" },   // 仕入（§3）
    supplies:   { prod: "1220539775332256", test: "1220539120594121" },   // 備品・消耗品（§3b）
    fixed:      { prod: "1220539995299165", test: "1220539920443902" },   // 固定費（§3c）
    hist:       { prod: "1220968561157674", test: "1220968339301535" },   // 過去実績（§3d。月次の資料の写し）。空 ＝ まだ無い（過去実績を出さない）
  };
  const SERVER = "Asana";
  const OPT = "name,permalink_url,custom_fields.name,custom_fields.number_value,custom_fields.date_value,custom_fields.enum_value.name,custom_fields.text_value";
  const PAGE_SIZE = 100, MAX_PAGES = 100;   // 1プロジェクト 10,000 件まで。超えたら黙って切らずにエラーにする

  /* ---------- 環境（本番／テスト）。全ページで1つ ---------- */
  const ENV_KEY = "barnull-env";
  const ls = {
    get(k) { try { return root.localStorage.getItem(k); } catch (_) { return null; } },
    set(k, v) { try { root.localStorage.setItem(k, v); } catch (_) {} },
  };
  let envNow = ls.get(ENV_KEY) === "test" ? "test" : "prod";
  const env = {
    get: () => envNow,
    set(v) {
      const next = v === "test" ? "test" : "prod";
      if (next === envNow) return;
      envNow = next; ls.set(ENV_KEY, next);
      if (root.dispatchEvent && root.CustomEvent) root.dispatchEvent(new root.CustomEvent("portal:env", { detail: { env: next } }));
    },
  };

  /* ---------- 日付 ---------- */
  /* 営業日（6:00〜翌6:00、日本時間）の今日。YYYY-MM-DD */
  function todayBiz(now) {
    const j = new Date((now == null ? Date.now() : now) + 9 * 3600e3);
    if (j.getUTCHours() < 6) j.setUTCDate(j.getUTCDate() - 1);
    return j.toISOString().slice(0, 10);
  }
  const dayDiff = (a, b) => Math.round((Date.parse(b + "T00:00:00Z") - Date.parse(a + "T00:00:00Z")) / 864e5);

  /* ---------- エラー ---------- */
  const fail = (code, message) => ({ code, message: message || code });
  /* 画面に出す文面。コードごとに、直し方が分かるように書く。action: "save" なら保存の失敗の文面 */
  function errText(err, what, action) {
    const code = (err && err.code) || "", w = what || "Asana", save = action === "save";
    if (code === "not_granted" || code === "consent_required" || code === "consent_denied" || code === "not_in_manifest" || code === "approval_required")
      return `${w} の${save ? "書き込み" : "読み取り"}が許可されていません。ページの権限メニューから許可してください。`;
    if (code === "server_not_connected" || code === "needs_reauth" || code === "selection_required" || code === "server_not_found")
      return `claude.ai の設定で ${w} を接続（または再接続）してください。`;
    if (code === "blocked_by_policy") return `${w} の利用が組織の設定で止められています。`;
    if (code === "bad_response") return `${w} から想定と違う応答が返りました。数字は表示していません。時間をおいて読み込み直してください。`;
    if (code === "too_many") return `記録が ${PAGE_SIZE * MAX_PAGES} 件を超えたため、読み込みを止めました（途中までの数字は表示しません）。`;
    if (code === "missing_field") return `Asana の項目「${(err && err.message) || ""}」が見つかりません。項目名が変わっていないか確認してください。`;
    if (code === "env_changed") return "本番／テストを切り替えたため、保存を止めました。もう一度やり直してください。";
    if (save) return `${w} に保存できませんでした。読み直した内容を確かめてから、やり直してください。（${(err && err.message) || code || "不明なエラー"}）`;
    return `${w} を読み込めませんでした。時間をおいて開き直してください。（${(err && err.message) || code || "不明なエラー"}）`;
  }

  /* コスト管理・利益を見せてよい人か（持ち主か Editor）。isOwner・canEdit は Promise を返すので、必ず待つ（待たないと常に真になる） */
  async function canManage(user) {
    try { return !!user && ((await user.isOwner()) === true || (await user.canEdit()) === true); } catch (_) { return false; }
  }

  /* 書き込みがこのページ・この人に許可されていないときのコード（保存ボタンを止めて、Asana での編集を案内する） */
  const WRITE_DENIED = ["not_granted", "not_in_manifest", "approval_required", "consent_required", "blocked_by_policy", "capability_disabled", "capability_removed"];
  const writeDenied = (err) => WRITE_DENIED.includes(err && err.code);

  /* ---------- 読み込みの世代（古い読み込みの結果を捨てるため） ----------
     const live = BN.gen("staff"); … await …; if (!live()) return;
     同じ名前で次の gen() が呼ばれると、前の live() は false になる。 */
  const gens = {};
  function gen(name) { const n = gens[name] = (gens[name] || 0) + 1; return () => gens[name] === n; }

  /* ---------- Asana の読み込み ---------- */
  const fieldsOf = (t) => { const f = {}; ((t && t.custom_fields) || []).forEach((c) => { f[c.name] = c; }); return f; };
  const txt = (c) => String((c && (c.text_value != null ? c.text_value : (c.enum_value && c.enum_value.name))) || "").trim();
  const num = (c) => (c && typeof c.number_value === "number") ? c.number_value : null;
  const dateOf = (c) => { const d = c && c.date_value && c.date_value.date; return d ? String(d).slice(0, 10) : null; };

  let lastWrite = 0, version = 0;   // 書き込みのあとは、キャッシュを使わずに読み直す
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  /* once ＝ { used }。再試行は、1回の readAll（1プロジェクトの読み込み）につき1回まで */
  async function callRead(mcp, input, refresh, once) {
    const opts = { cache: refresh ? { refresh: true } : { staleTime: 60000 } };
    try { return await mcp.callTool(SERVER, "get_tasks", input, opts); }
    catch (err) {
      // 再試行してよいと印の付いた失敗だけ、やり直す。待ち時間の指定が長いとき（5 秒超）は、待たずに失敗として知らせる
      if (!err || !err.retryable || once.used || err.retryAfterMs > 5000) throw err;
      once.used = true;
      await sleep(err.retryAfterMs || 600 + Math.random() * 600);
      return mcp.callTool(SERVER, "get_tasks", input, opts);
    }
  }
  /* プロジェクトの全タスクを読む。
     opts.refresh: キャッシュを使わない／opts.required: 無ければエラーにする項目名／opts.opt: opt_fields（既定は OPT）
     応答の形が違う・件数が上限を超えた・必須の項目が無いときは、空として返さずに例外にする（0 円と表示させない）。 */
  async function readAll(mcp, project, opts) {
    const o = opts || {};
    if (!mcp) throw fail("not_granted");
    if (!project) throw fail("bad_response", "プロジェクトの ID がありません");
    const refresh = !!o.refresh || Date.now() - lastWrite < 120000;
    const out = [], once = { used: false }; let offset = null;
    for (let i = 0; ; i++) {
      if (i >= MAX_PAGES) throw fail("too_many");
      const input = { project, limit: PAGE_SIZE, opt_fields: o.opt || OPT };
      if (offset) input.offset = offset;
      const res = await callRead(mcp, input, refresh, once);
      const p = res && res.payload;
      if (!p || typeof p !== "object" || !Array.isArray(p.data)) throw fail("bad_response");
      out.push(...p.data);
      offset = p.next_page && p.next_page.offset;
      if (!offset) break;
    }
    if (o.required && out.length) {
      const have = new Set(); out.slice(0, 20).forEach((t) => (t.custom_fields || []).forEach((c) => have.add(c.name)));
      const miss = o.required.filter((n) => !have.has(n));
      if (miss.length) throw fail("missing_field", miss.join("・"));
    }
    return out;
  }

  /* ---------- Asana への書き込み（update_tasks） ----------
     tasks: [{task: gid, …}]（1回 50 件まで）。env: 画面のデータを読んだときの環境（今の環境と違えば書かない）。
     返り値 "ok" ＝ 全件の成功を確認／"uncertain" ＝ 結果を確認できない（読み直して確かめる）。失敗は例外。
     どの場合も、呼んだ側は読み直して実際の状態を表示する。 */
  async function writeTasks(mcp, tasks, dataEnv) {
    if (dataEnv && dataEnv !== envNow) throw fail("env_changed");
    if (!mcp) throw fail("not_granted");
    if (!tasks.length) return "ok";
    lastWrite = Date.now(); version++;
    let res;
    try { res = await mcp.callTool(SERVER, "update_tasks", { tasks }, { cache: false }); }
    finally {
      lastWrite = Date.now();
      try { if (mcp.invalidate) await mcp.invalidate(SERVER, "get_tasks"); } catch (_) {}
    }
    const p = res && res.payload;
    if (p && typeof p === "object") {
      if (Array.isArray(p.failed) && p.failed.length) throw fail("tool_error", `${p.failed.length}件を保存できませんでした`);
      if (Array.isArray(p.succeeded) && p.succeeded.length === tasks.length) return "ok";
    }
    return "uncertain";
  }

  /* ---------- 仕入・備品消耗品の「記録あり」の判定（contract.md §5 の 1〜4） ----------
     kind: "purchase" | "supplies"。first・last ＝ その種類の最初・いちばん新しい記録の営業日（無ければ null）。
     a ＝ 期間の開始日、b ＝ 期間の終了日と今日の早いほう。
     返り値 s: "none"（未記録）／"partial"（一部のみ。from ＝ 記録の始まり、または lag ＝ 取り込みの遅れ）／"full"（記録済み。期間内が 0 件でも 0 円の記録済み） */
  const COST_SINCE = { purchase: "2025-11-01", supplies: "2026-08-01" };   // 取り込みを始めた日（仕入は 2026-11-28 に NOS の 2025-11 からの分を取り込んだ）
  const COST_LAG = { purchase: 10, supplies: 14 };   // いちばん新しい記録が、この日数以上前なら取り込みが止まっているおそれ
  function coverage(kind, first, last, a, b) {
    if (!first || first > b) return { s: "none", last: last || null };
    if (first > a && a < COST_SINCE[kind]) return { s: "partial", from: first, last };
    if (dayDiff(last, b) >= COST_LAG[kind]) return { s: "partial", lag: true, last };
    return { s: "full", last };
  }

  /* ---------- 固定費（contract.md §3c。sales/src/barnull_sales/fixed.py の month_amounts と同じ結果にする） ---------- */
  const YM = /^\d{4}-\d{2}$/;
  const monthsBetween = (a, b) => (Number(b.slice(0, 4)) - Number(a.slice(0, 4))) * 12 + Number(b.slice(5, 7)) - Number(a.slice(5, 7));
  function parseFixed(t) {
    const f = fieldsOf(t);
    return { name: String(t.name || "").trim(), url: t.permalink_url || "", category: txt(f["固定費区分"]) || "その他", amount: num(f["金額（税込）"]),
             months: num(f["按分月数"]), start: txt(f["適用開始月"]), end: txt(f["適用終了月"]) || null,
             kind: txt(f["固定費種別"]) || "通常", status: txt(f["固定費ステータス"]) || "有効", store: txt(f["店舗"]) };
  }
  const fixedActive = (t, m) => t.status !== "対象外" && !t.store && YM.test(t.start) && t.start <= m && (!t.end || m <= t.end) && t.amount != null;
  function fixedItemMonth(t, m) {   // 月額 ＝ 金額 ÷ 按分月数（切り捨て）。区切りの最後の月に端数を足す
    const n = Math.max(Math.trunc(Number(t.months) || 1), 1), total = Math.trunc(t.amount), base = Math.floor(total / n), k = monthsBetween(t.start, m) % n;
    return base + (k === n - 1 ? total - base * n : 0);
  }
  /* 月 m（YYYY-MM）の固定費。[{name, monthly, category, kind, task}]。空 ＝ 未設定（0 円ではない） */
  function fixedMonth(tasks, m) {
    const picked = {};
    tasks.forEach((t) => {
      if (!fixedActive(t, m)) return;
      const cur = picked[t.name];
      if (!cur) picked[t.name] = t;
      else if (cur.kind !== "実績" && t.kind === "実績") picked[t.name] = t;                 // 実績があれば実績
      else if (cur.kind === t.kind && t.start > cur.start) picked[t.name] = t;               // 同じ種別なら適用開始月が新しいもの
    });
    return Object.values(picked).map((t) => ({ name: t.name, monthly: fixedItemMonth(t, m), category: t.category, kind: t.kind, task: t }));
  }
  const FIXED_FIELDS = ["金額（税込）", "適用開始月", "固定費ステータス"];

  /* ---------- 過去実績（contract.md §3d。出資者向けの月次損益計算書の写し。1タスク ＝ 1か月 × 資料の1行） ----------
     HIST_UNTIL までの月は過去実績、次の月からはシステムの記録で表示する（月の途中で混ぜない。重なる月の過去実績は比べるために残す）。
     費目はシステムの分け方にそろえる: 人件費(店長)＝役員報酬は固定費、広告宣伝費（プロモーターのバック）は人件費。
     「SPICE DRINK by//nu」は別の店なので、店舗の入った行（other）は数えない（2026-11-28 本人回答。decisions.md）。
     これで「売上 − 費用 ＝ 資料の営業利益 − SPICE の売上高 ＋ SPICE の売上原価」になる。知らない行コードは区分で当てる（売上高→売上、売上原価→仕入、販管費→固定費のその他） */
  const HIST_UNTIL = "2026-09";
  const HIST_FIELDS = ["過去実績ID", "対象月", "科目", "過去実績区分", "金額（資料）", "過去実績ステータス"];
  const HIST_MAP = {
    sales_null: ["rev"], cogs_null: ["purchase"],
    labor_staff: ["labor"], ad: ["labor"], supplies: ["supplies"], fee: ["fee"],
    rent: ["fixed", "家賃・共益費"], utility: ["fixed", "光熱・設備"], labor_owner: ["fixed", "その他"],
    lease: ["fixed", "契約・サービス"], karaoke: ["fixed", "契約・サービス"], garbage: ["fixed", "契約・サービス"], comm: ["fixed", "契約・サービス"],
  };
  const HIST_OTHER_STORE = "SPICE DRINK by//nu";   // 資料に入っている別の店（営業利益から除く）。ほかの店舗の行は数えも突き合わせもしない
  const HIST_BY_KIND = { "売上高": ["rev"], "売上原価": ["purchase"], "販管費": ["fixed", "その他"] };   // 合計・配当は計算に使わない（表示と確かめだけ）
  function parseHist(t) {
    const f = fieldsOf(t), id = txt(f["過去実績ID"]), m = id.match(/^H-\d{6}-(.+)$/);
    return { id, code: m ? m[1] : "", month: txt(f["対象月"]), item: txt(f["科目"]) || String(t.name || "").trim(), kind: txt(f["過去実績区分"]),
             amount: num(f["金額（資料）"]), period: txt(f["資料の期間"]), source: txt(f["出典"]), order: num(f["並び順"]),
             status: txt(f["過去実績ステータス"]) || "有効", store: txt(f["店舗"]), url: t.permalink_url || "" };
  }
  /* 月ごとにまとめる。{ "YYYY-MM": { rows（Bar null。並び順）, other（ほかの店の行）, period, source } }。対象外・月の無いものは除く */
  function histByMonth(rows) {
    const out = {}, byOrder = (a, b) => (a.order == null ? 1e9 : a.order) - (b.order == null ? 1e9 : b.order);
    rows.forEach((r) => {
      if (r.status === "対象外" || !YM.test(r.month)) return;
      const x = out[r.month] = out[r.month] || { month: r.month, rows: [], other: [], period: "", source: "" };
      (r.store ? x.other : x.rows).push(r); if (!x.period && r.period) x.period = r.period; if (!x.source && r.source) x.source = r.source;
    });
    Object.values(out).forEach((x) => { x.rows.sort(byOrder); x.other.sort(byOrder); });
    return out;
  }
  /* 1か月の過去実績を、ledger の費目に当てはめる。operating ＝ 資料の営業利益から、ほかの店（SPICE）の売上高を引き売上原価を足した値（Bar null の分）。
     profit ＝ 内訳から計算した利益。金額が空の行が無い月で、2つが 0.01 円以上違えば mismatch */
  function histSplit(h) {
    const v = { rev: 0, labor: 0, purchase: 0, supplies: 0, fee: 0, fixed: 0 }, seen = {}, items = [], blank = [];
    let operating = null;
    h.rows.forEach((r) => {
      if (r.code === "operating") { operating = r.amount; return; }
      const to = HIST_MAP[r.code] || HIST_BY_KIND[r.kind]; if (!to) return;
      if (r.amount == null) { blank.push({ item: r.item, key: to[0] }); return; }
      v[to[0]] += r.amount; seen[to[0]] = true;
      if (to[0] === "fixed") items.push({ name: r.item, monthly: r.amount, category: to[1], kind: "過去実績", task: { months: 1, start: h.month, end: h.month, amount: r.amount, hist: true } });
    });
    const known = v.labor + v.purchase + v.supplies + v.fee + v.fixed, profit = v.rev - known;
    const spice = (h.other || []).filter((r) => r.store === HIST_OTHER_STORE && (r.kind === "売上高" || r.kind === "売上原価"));
    spice.forEach((r) => { if (r.amount == null) blank.push({ item: r.item, key: "other" }); });
    const other = spice.reduce((x, r) => x + (r.amount || 0) * (r.kind === "売上高" ? -1 : 1), 0);
    if (operating != null) operating += other;
    const mismatch = operating != null && !blank.length && Math.abs(profit - operating) >= 0.01;
    return { v, seen, items, blank, known, profit, operating, mismatch, sheetOperating: operating == null ? null : operating - other };
  }

  /* ---------- 月ごとの売上・コスト（contract.md §1b・§4・§5。コスト管理とホームのダッシュボードが同じものを使う） ----------
     const L = BN.ledger.create(env); await BN.ledger.load(mcp, L, { live, step, cost });
     cost: true なら費用（固定費・給与・仕入・備品消耗品）も読む（持ち主・Editor だけ）。false なら伝票だけ（閲覧だけの人）。
     BN.ledger.month(L, "YYYY-MM") → その月の売上・費目ごとの値と状態。読めなかった費目は値を null にする（0 円にしない） */
  const VAR_KEYS = ["labor", "purchase", "supplies", "fee"];
  const COST_KINDS = ["fixed", "payroll", "purchase", "supplies", "hist"];
  const daysIn = (m) => new Date(Date.UTC(+m.slice(0, 4), +m.slice(5, 7), 0)).getUTCDate();
  function ledgerCreate(env) {
    const L = { env, slips: null, rentals: null, daily: null, lastSlip: null, error: null, hist: null,
      payroll: null, purchase: null, supplies: null, fixedTasks: null, purchaseFirst: null, purchaseLast: null, suppliesFirst: null, suppliesLast: null };
    COST_KINDS.forEach((k) => { L[k + "State"] = "wait"; L[k + "Error"] = null; });
    return L;
  }
  async function ledgerLoad(mcp, L, o) {
    const live = (o && o.live) || (() => true), step = (o && o.step) || (() => {}), withCost = !(o && o.cost === false);
    if (!withCost) COST_KINDS.forEach((k) => { L[k + "State"] = "off"; });
    const read = (key, required) => readAll(mcp, IDS[key][L.env], { required });
    try {   // 伝票: 通常営業は伝票金額（取消＝対象外を除き、未収を含む）、レンタルは RS- の「入金予定額」（月次確定値）
      const tasks = await read("slips", ["営業日", "伝票金額", "伝票ステータス", "伝票ID", "決済手数料", "入金予定額"]);
      if (!live()) return false;
      const slips = {}, rentals = {}, daily = {}; let last = null;
      tasks.forEach((t) => {
        const f = fieldsOf(t), date = dateOf(f["営業日"]); if (!date) return;
        if (txt(f["伝票ステータス"]) === "対象外") return;
        const m = date.slice(0, 7);
        if (txt(f["伝票ID"]).startsWith("RS-")) { rentals[m] = (rentals[m] || 0) + (num(f["入金予定額"]) || 0); return; }
        if (!last || date > last) last = date;
        const amt = num(f["伝票金額"]); if (amt == null) return;
        const x = slips[m] = slips[m] || { sales: 0, fee: 0, n: 0 }; x.sales += amt; x.fee += num(f["決済手数料"]) || 0; x.n++;
        const d = daily[date] = daily[date] || { sales: 0, n: 0 }; d.sales += amt; d.n++;
      });
      L.slips = slips; L.rentals = rentals; L.daily = daily; L.lastSlip = last;
    } catch (e) { if (!live()) return false; L.error = e; }
    step();
    if (!withCost) return true;
    if (!IDS.hist[L.env]) L.histState = "none";   // 過去実績の台帳がまだ無い環境
    else try {   // 過去実績（§3d）。伝票の次に読む（過去の月を早く出す）
      const tasks = await read("hist", HIST_FIELDS);
      if (!live()) return false;
      L.hist = histByMonth(tasks.map(parseHist)); L.histState = "ok";
    } catch (e) { if (!live()) return false; L.histState = "error"; L.histError = e; }
    step();
    try {   // 固定費（§3c）
      const tasks = await read("fixed", FIXED_FIELDS);
      if (!live()) return false;
      L.fixedTasks = tasks.map(parseFixed); L.fixedState = "ok";
    } catch (e) { if (!live()) return false; L.fixedState = "error"; L.fixedError = e; }
    step();
    try {   // 人件費 ＝ 給与の合計（§2-5）。「給与」が空の記録は時給の分を数え、その月は「一部のみ」にする
      const tasks = await read("payroll", ["対象月", "給与", "時給の分"]);
      if (!live()) return false;
      const pay = {};
      tasks.forEach((t) => {
        const f = fieldsOf(t), m = txt(f["対象月"]); if (!YM.test(m)) return;
        const x = pay[m] = pay[m] || { total: 0, n: 0, est: false, partial: false }, v = num(f["給与"]);
        if (v == null) x.partial = true;
        x.total += v != null ? v : (num(f["時給の分"]) || 0); x.n++;
        if (txt(f["給与ステータス"]) === "見込み") x.est = true;
      });
      L.payroll = pay; L.payrollState = "ok";
    } catch (e) { if (!live()) return false; L.payrollState = "error"; L.payrollError = e; }
    step();
    try {   // 仕入（§3）: 仕入記録ID が P- の伝票。対象外を除き、店舗が空のもの。金額は「仕入金額（税込）」（返品はマイナス）
      const tasks = await read("purchase", ["仕入記録ID", "営業日", "仕入ステータス", "仕入金額（税込）", "店舗"]);
      if (!live()) return false;
      const pur = {}; let first = null, last = null;
      tasks.forEach((t) => {
        const f = fieldsOf(t), date = dateOf(f["営業日"]);
        if (!txt(f["仕入記録ID"]).startsWith("P-") || !date || txt(f["仕入ステータス"]) === "対象外" || txt(f["店舗"])) return;
        const x = pur[date.slice(0, 7)] = pur[date.slice(0, 7)] || { total: 0, partial: false }, v = num(f["仕入金額（税込）"]);
        if (v == null) x.partial = true; else x.total += v;
        if (!last || date > last) last = date;
        if (!first || date < first) first = date;
      });
      L.purchase = pur; L.purchaseFirst = first; L.purchaseLast = last; L.purchaseState = "ok";
    } catch (e) { if (!live()) return false; L.purchaseState = "error"; L.purchaseError = e; }
    step();
    try {   // 備品・消耗品（§3b）: 営業日がある、備品ステータスが対象外でない、店舗が空。金額は「金額（税込）」（返金はマイナス）
      const tasks = await read("supplies", ["営業日", "備品ステータス", "金額（税込）", "店舗"]);
      if (!live()) return false;
      const sup = {}; let first = null, last = null;
      tasks.forEach((t) => {
        const f = fieldsOf(t), date = dateOf(f["営業日"]);
        if (!date || txt(f["備品ステータス"]) === "対象外" || txt(f["店舗"])) return;
        const m = date.slice(0, 7), x = sup[m] = sup[m] || { total: 0, kinds: {}, partial: false }, v = num(f["金額（税込）"]), k = txt(f["備品区分"]) || "備品・消耗品";
        if (v == null) x.partial = true; else { x.total += v; x.kinds[k] = (x.kinds[k] || 0) + v; }
        if (!last || date > last) last = date;
        if (!first || date < first) first = date;
      });
      L.supplies = sup; L.suppliesFirst = first; L.suppliesLast = last; L.suppliesState = "ok";
    } catch (e) { if (!live()) return false; L.suppliesState = "error"; L.suppliesError = e; }
    step();
    return true;
  }
  /* 月 m の固定費。s: ok／none（項目が無い＝未設定）／wait／error／off */
  function ledgerFixed(L, m) {
    if (L.fixedState !== "ok") return { s: L.fixedState, total: null, items: [] };
    const items = fixedMonth(L.fixedTasks, m);
    if (!items.length) return { s: "none", total: null, items: [] };
    return { s: "ok", total: items.reduce((x, i) => x + i.monthly, 0), items };
  }
  /* 仕入・備品消耗品の月の状態（§5 の 1〜4）。金額が空の記録がある月は「一部のみ」 */
  function ledgerRecorded(L, kind, m, rec, today) {
    const end = `${m}-${String(daysIn(m)).padStart(2, "0")}`;
    const cov = coverage(kind, L[kind + "First"], L[kind + "Last"], `${m}-01`, end < today ? end : today);
    if (cov.s === "none") return { s: "none", v: null };
    return { s: cov.s === "partial" || (rec && rec.partial) ? "partial" : "ok", v: rec ? rec.total : 0, kinds: rec && rec.kinds };
  }
  /* 月 m の売上・コスト。c[費目] = { s: ok／est（見込み）／partial／none／wait／error／off, v: 金額 or null }。c.rent はレンタルの確定の状態。
     complete ＝ 変動費の全費目と固定費がそろった（見込みを含む）。settled ＝ さらにレンタルも確定。
     profit は settled の月だけ（§5。そろわない月は利益を断定しない）。ref ＝ 費用がそろい、レンタルだけ未確定の月の参考値 */
  /* 月 m を過去実績で出すか。HIST_UNTIL までの月で、費用を読む人（off でない）。台帳が無い環境（none）と、読めたのにその月の資料が無い月はシステムの記録 */
  function useHist(L, m) {
    if (m > HIST_UNTIL || L.histState === "off" || L.histState === "none") return false;
    return L.histState !== "ok" || !!(L.hist && L.hist[m] && L.hist[m].rows.length);   // Bar null の行が無い月（ほかの店の行だけ）は資料の月にしない
  }
  /* 過去実績の月。形は ledgerMonth と同じ。hist ＝ { s, period, source, rows, other（ほかの店の行）, operating（Bar null の営業利益）, sheetOperating（資料の値）, calc（内訳から計算した利益）, mismatch, blank }。
     読み込み中・読めなかったときは、システムの数字（その月は記録が無いので 0 円になる）を出さずに、すべて wait／error にする */
  function histMonth(L, m) {
    const s = L.histState;
    if (s !== "ok") {
      const c = {}; [...VAR_KEYS, "rent"].forEach((k) => { c[k] = { s, v: null }; }); c.fixed = { s, v: null, f: { s, total: null, items: [] } };
      return { m, c, hist: { s }, sales: null, slipCount: null, rent: undefined, revenue: null, varKnown: null, fixed: null, known: null,
               complete: false, settled: false, est: false, profit: null, ref: null };
    }
    const h = L.hist[m], sp = histSplit(h), part = new Set(sp.blank.map((b) => b.key)), st = (k) => part.has(k) ? "partial" : "ok";
    const c = {}; VAR_KEYS.forEach((k) => { c[k] = { s: st(k), v: sp.v[k] }; });   // 資料に行が無い費目は 0 円（その月はその費用が無かった）
    const fx = sp.items.length > 0;
    c.fixed = { s: fx ? st("fixed") : "none", v: fx ? sp.v.fixed : null, f: { s: fx ? "ok" : "none", total: fx ? sp.v.fixed : null, items: sp.items } };
    c.rent = { s: "ok", v: 0 };   // 資料にレンタルの行は無い（売上高にまとめてある）
    const revenue = sp.seen.rev && !part.has("rev") ? sp.v.rev : null, complete = !part.size && fx;
    return { m, c, hist: { s: "ok", period: h.period, source: h.source, rows: h.rows, other: h.other || [], operating: sp.operating, sheetOperating: sp.sheetOperating,
               calc: sp.profit, mismatch: sp.mismatch, blank: sp.blank.map((b) => b.item) },
             sales: revenue, slipCount: null, rent: 0, revenue, varKnown: sp.v.labor + sp.v.purchase + sp.v.supplies + sp.v.fee, fixed: c.fixed.v, known: sp.known,
             complete, settled: complete, est: false, profit: complete && revenue != null ? revenue - sp.known : null, ref: complete && revenue != null ? revenue - sp.known : null };
  }
  /* 給与の自動計算を始めた月（sales.toml の [labor] payroll_since と同じ値）。これより前の月は手で入れた給与の記録だけ */
  const PAYROLL_SINCE = "2026-11";
  /* 給与の記録が1件も無い今月（自動計算の月）は、人件費を「見込み ¥0」にする。
     worker は承認した勤怠・本人の売上ができた人から「見込み」を作るので、記録が無い ＝ まだ給与になる勤務・売上が無い。
     「記録なし」にすると、月初めのダッシュボードで利益が出なくなる（2026-12-02 本人の指摘）。過去の月は「記録なし」のまま */
  const laborZero = (m, today) => m === today.slice(0, 7) && m >= PAYROLL_SINCE;
  function ledgerMonth(L, m, now) {
    if (useHist(L, m)) return histMonth(L, m);
    const today = todayBiz(now);
    const sl = L.slips ? (L.slips[m] || { sales: 0, fee: 0, n: 0 }) : null, rent = L.rentals ? L.rentals[m] : undefined;
    const pay = L.payroll ? L.payroll[m] : null, pur = L.purchase ? L.purchase[m] : null, sup = L.supplies ? L.supplies[m] : null;
    const fx = ledgerFixed(L, m);
    const c = {
      labor: L.payrollState === "ok" ? (pay ? { s: pay.partial ? "partial" : pay.est ? "est" : "ok", v: pay.total }
        : laborZero(m, today) ? { s: "est", v: 0 } : { s: "none", v: null }) : { s: L.payrollState, v: null },
      purchase: L.purchaseState === "ok" ? ledgerRecorded(L, "purchase", m, pur, today) : { s: L.purchaseState, v: null },
      supplies: L.suppliesState === "ok" ? ledgerRecorded(L, "supplies", m, sup, today) : { s: L.suppliesState, v: null },
      fee: sl ? { s: "ok", v: sl.fee } : { s: L.error ? "error" : "wait", v: null },
      fixed: { s: fx.s, v: fx.total, f: fx },
    };
    const okS = (s) => s === "ok" || s === "est";
    const anyVar = VAR_KEYS.some((k) => c[k].v != null), any = anyVar || c.fixed.v != null;
    const varKnown = VAR_KEYS.reduce((x, k) => x + (c[k].v || 0), 0), known = varKnown + (c.fixed.v || 0);
    const complete = VAR_KEYS.every((k) => okS(c[k].s)) && okS(c.fixed.s);
    const revenue = sl ? sl.sales + (rent || 0) : null;
    /* レンタルの店舗収益の状態（§5）。その月の確定値がある・より後の月に確定値がある（その月はレンタル無し＝0円）なら ok。
       いちばん新しい確定月より後の月は「未確定」で、利益を断定しない（参考値だけ） */
    const rentMonths = L.rentals ? Object.keys(L.rentals) : [];
    const rentS = !L.rentals ? (L.error ? "error" : "wait") : rent != null || rentMonths.some((x) => x > m) ? "ok" : "none";
    c.rent = { s: rentS, v: rentS === "ok" ? (rent || 0) : null };
    const settled = complete && rentS === "ok";
    return { m, c, sales: sl ? sl.sales : null, slipCount: sl ? sl.n : null, rent, revenue,
      varKnown: anyVar ? varKnown : null, fixed: c.fixed.v, known: any ? known : null, complete, settled, est: c.labor.s === "est",
      profit: settled && revenue != null ? revenue - known : null,
      ref: complete && revenue != null ? revenue - known : null };   // 費用はそろい、レンタルだけ未確定の月の参考値（費用が欠けた月は大きく出て誤解を招くので出さない）
  }
  /* ---------- 段階制のバック率（sales.toml の [labor] back_tiers・back_tier_staff と同じ値。テストで確かめる。2026-12-02 本人の表） ----------
     その月の本人の売上の合計で率を1つ決め、売上の全額に掛ける（超えた分だけ高い率にする方式ではない）。境目の金額は上の段。
     段階制の人は、台帳の「バック率（%）」を使わない（worker の LaborConfig.back_rate_of と同じ） */
  const BACK_TIERS = [[0, 10], [300000, 15], [400000, 20], [600000, 23], [1000000, 25]];   // [月の売上の下限（円）, 率（%）]
  const BACK_TIER_STAFF = ["A1220968282938116"];   // 段階制を使う人のスタッフID（えりか）
  const isTiered = (sid) => BACK_TIER_STAFF.includes(sid);
  /* その月の売上の合計で決まる率。売上が負（返金など）でも最初の段（worker の tier_rate と同じ） */
  function tierRate(sales) { let r = BACK_TIERS.length ? BACK_TIERS[0][1] : null; BACK_TIERS.forEach(([low, rate]) => { if (sales >= low) r = rate; }); return r; }
  /* その人のその月の率（worker の LaborConfig.back_rate_of と同じ）。段階制の人は月の売上の合計から、ほかの人は台帳の率 */
  const rateFor = (sid, ledgerRate, monthSales) => isTiered(sid) ? tierRate(monthSales || 0) : ledgerRate;
  /* バックの見出し（「バック（10%）」「バック（段階制 10%）」。率が月で違う期間（rate が undefined）は「バック（段階制）」） */
  const backLabel = (sid, rate) => `バック（${isTiered(sid) ? "段階制" + (rate != null ? " " + rate + "%" : "") : rate != null ? rate + "%" : "—"}）`;
  /* 段階の表の文（「30万円未満 10%・30万円〜 15%・…」） */
  const man_ = (v) => `${(v / 10000).toLocaleString("ja-JP")}万円`;
  const tierText = () => BACK_TIERS.map(([low, r], i) => i + 1 < BACK_TIERS.length && low === 0 ? `${man_(BACK_TIERS[1][0])}未満 ${r}%` : `${man_(low)}〜 ${r}%`).join("・");

  /* ---------- 伝票の持ち主（スタッフ管理。worker の StaffIndex.owner と同じ規則。2026-12-02 本人の依頼） ----------
     「プロモーターフラグ：」に名前があれば、台帳の区分「プロモーター」の人（LINE名、合わなければ本名。そのままで合わなければ
     ひらがな・カタカナをそろえて照合する。えりか＝エリカ）。合う人がいなければ誰の売上にもしない（lost。worker は Slack で知らせる）。
     フラグは PROMOTER_SINCE（sales.toml の [labor] promoter_since と同じ値。テストで確かめる）の月の伝票から。より前は欄を数えず、欄の無い伝票と同じく送った人の売上。
     フラグが無ければ送った人（担当（LINE）の表示名を台帳の LINE名、無ければ本名で照合。LINE名が2人以上に合えば決めない） */
  const PROMOTER_SINCE = "2026-12";
  const normPerson = (s) => (s || "").normalize("NFKC").replace(/\s/g, "").replace(/(様|さま|さん)/gu, "");
  const staffKey = (s) => normPerson(s).replace(/[ァ-ヶ]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0x60));
  const usesPromoter = (date) => !PROMOTER_SINCE || (date || "").slice(0, 7) >= PROMOTER_SINCE;
  /* 名前 → { sid, why }。why: "" ＝ 合った／空、"ambiguous" ＝ 2人以上、"not_promoter" ＝ 区分がプロモーターでない、"not_found" ＝ 台帳に無い */
  function promoterOf(staff, name) {
    if (!normPerson(name)) return { sid: null, why: "" };
    const pros = staff.filter((s) => s.kind === "プロモーター");
    for (const key of [normPerson, staffKey]) {
      const want = key(name);
      for (const attr of ["line", "real"]) {
        const hits = pros.filter((s) => key(s[attr]) === want);
        if (hits.length === 1) return { sid: hits[0].sid, why: "" };
        if (hits.length > 1) return { sid: null, why: "ambiguous" };
      }
    }
    const want = staffKey(name);
    const other = staff.some((s) => s.kind !== "プロモーター" && (staffKey(s.line) === want || staffKey(s.real) === want));
    return { sid: null, why: other ? "not_promoter" : "not_found" };
  }
  /* 伝票 [{ date, promoter, sender }] に sid（持ち主）・lost（照合できない）・byPromoter（フラグで決めた）を付ける。staff: [{ sid, kind, line, real }] */
  function slipOwners(staff, slips) {
    const index = (attr) => { const m = new Map(); staff.forEach((s) => { const k = normPerson(s[attr]); if (k) m.set(k, m.has(k) ? null : s.sid); }); return m; };
    const byLine = index("line"), byReal = index("real");
    const sender = (k) => byLine.has(k) ? byLine.get(k) : (byReal.get(k) || null);
    slips.forEach((s) => {
      s.byPromoter = !!normPerson(s.promoter) && usesPromoter(s.date);
      if (s.byPromoter) { s.sid = promoterOf(staff, s.promoter).sid; s.lost = !s.sid; return; }
      const k = normPerson(s.sender);
      s.sid = sender(k); s.lost = !!k && !s.sid;
    });
    return slips;
  }

  /* ---------- 台帳の変更の「反映待ち」（スタッフ管理。2026-12-02 本人の指摘: 時給等を入れても反映されないように見えた） ----------
     ポータルで保存した台帳の値は Asana にすぐ入るが、worker が読んで勤怠の「時給の額」と給与を計算し直すのは30分ごと（staff_sync）。
     そのあいだは前の条件の数字のままなので、黙って出さずに「反映待ち」と知らせる。
     p: 台帳の人 { sid, kind, wage, wageFrom, rate }（段階制の人は rate の代わりに、記録の売上で決まる率と比べる）／doc: その月の給与の記録 { status, rate, kind, wagePart, sales }（無ければ null）／
     att: その人のその月の勤怠 [{ date, hours, wageAmt }]。確定した月は見ない（確定後は自動で計算し直さない）。
     時給の額は worker と同じく 稼働時間 × 時給 の切り捨て（attendance._fill_derived）。適用開始日より前の勤務は前の時給なので比べない */
  function laborStale(p, doc, att) {
    if ((doc && doc.status === "確定") || p.kind === "管理者") return false;   // 管理者は給与の対象外（worker は計算し直さない）
    const wageP = p.kind !== "プロモーター", list = att || [];
    if (!wageP && list.some((r) => r.wageAmt != null)) return true;
    if (wageP && p.wage != null && list.some((r) => r.wageAmt == null || ((!p.wageFrom || r.date >= p.wageFrom) && r.wageAmt !== Math.trunc(r.hours * p.wage)))) return true;
    if (!doc) return false;
    const want = isTiered(p.sid) ? tierRate(doc.sales || 0) : p.rate;   // 段階制の人は、その月の売上で決まる率と比べる
    if ((want == null ? null : want) !== (doc.rate == null ? null : doc.rate)) return true;
    if (p.kind && doc.kind && p.kind !== doc.kind) return true;
    return wageP && (doc.wagePart || 0) !== list.reduce((x, r) => x + (r.wageAmt || 0), 0);
  }

  const LEDGER_STATE = { ok: "記録済み", est: "見込み", partial: "一部のみ", none: "記録なし", wait: "読み込み中", error: "読めませんでした", off: "—" };
  const HIST_MARK = "過去実績（月次の資料から）";   // 過去実績の月に付ける印（全ページ共通）
  /* 重なる月（システムの記録がある月）の過去実績。比べるために残したもの。無ければ null */
  const histCompare = (L, m) => (m > HIST_UNTIL && L.histState === "ok" && L.hist && L.hist[m] && L.hist[m].rows.length) ? histMonth({ histState: "ok", hist: L.hist }, m) : null;

  /* ポータルの版（X.Y.Z。2026-11-16 本人指定。契約 §1b）。公開のたびに上げる。
     X: 画面の構成・見た目を大きく変える、契約の互換が崩れる／Y: 画面・機能を足す／Z: 修正・文言・小さな見た目。
     version()（書き込みの回数）とは別のもの */
  const PORTAL_VERSION = "3.4.0";

  /* ---------- 月ごとの推移に出す月（契約 §1b。2026-11-17 全ページでそろえた） ----------
     年を選んだとき: その年の1〜12月。月・週を選んだとき: その月までの n か月（既定 12）。
     今月（営業日の今日の月）より先と、first（記録の始まりの月）より前は出さない。1か月も残らなければ最後の月だけ */
  const addMonth = (m, k) => { const d = new Date(Date.UTC(+m.slice(0, 4), +m.slice(5, 7) - 1 + k, 1)); return d.toISOString().slice(0, 7); };
  function trendMonths(sel, today, first, n) {
    const now = today.slice(0, 7), endM = sel.end.slice(0, 7), last = endM < now ? endM : now;
    let from = sel.kind === "year" ? sel.start.slice(0, 7) : addMonth(last, -((n || 12) - 1));
    if (first && from < first) from = first;
    const out = [];
    for (let m = from; m <= last; m = addMonth(m, 1)) out.push(m);
    return out.length ? out : [last];
  }
  const yenOf = (v) => v == null ? "—" : "¥" + Math.round(v).toLocaleString("ja-JP");
  const CUR_MARK = "（途中）";   // 今月の見出しに付ける（全ページ共通）
  /* 前月の行。今月は途中までの値なので、前月の1か月分だけを出して差は出さない。cost: 費用なら増えたら赤、売上なら増えたら緑 */
  function prevRows(v, pv, pm, isCur, cost) {
    const pmS = `${+pm.slice(5, 7)}月`;
    if (isCur) return [[`前月（${pmS}・1か月分）`, yenOf(pv)]];
    const dv = v - pv;
    return [[`前月（${pmS}）`, yenOf(pv)], ["前月との差", (dv > 0 ? "+" : dv < 0 ? "−" : "±") + yenOf(Math.abs(dv)), null, { cls: dv === 0 ? "" : (dv > 0) === !cost ? "pos" : "neg" }]];
  }

  /* ---------- ポップアップ（グラフに触れると出る。全ページ共通。契約 §1b） ----------
     マウス: 載せると出て、離すと消える（ポップアップの上に移れば残る）。
     押す・指で触れる: onPick（その月を選ぶなど）を呼び、その場に留める（× か外側か Esc で閉じる）。
     キーボード: フォーカスで出る。Enter・Space で押したのと同じ。Esc で閉じる。
     描き直す前に reset()。押した（onPick）ことによる描き直しのときだけ、留めた key を覚えていて、描き直したあとの attach で出し直す。
     ほかの理由（サイドバー・タブ・読み込み）の描き直しでは忘れる（前に押した月が、あとで勝手に出ないように）。
     ほかのページへ移ったとき（portal:route）は閉じる。見た目は shared.css の .bn-pop */
  function popup(rootId) {
    const S = { el: null, timer: 0, pinned: false, anchor: null, pin: null, focus: false, picking: false };
    const host = () => document.getElementById(rootId);
    const mk = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
    function elOf() {
      if (S.el && S.el.isConnected) return S.el;
      const p = mk("div", "bn-pop"); p.hidden = true; p.setAttribute("role", "dialog");
      p.addEventListener("pointerenter", () => clearTimeout(S.timer));
      p.addEventListener("pointerleave", () => { if (!S.pinned) hideLater(); });
      p.addEventListener("focusin", () => clearTimeout(S.timer));
      p.addEventListener("focusout", (e) => { if (!S.pinned && !p.contains(e.relatedTarget)) hideLater(); });
      host().append(p); S.el = p; return p;
    }
    function show(anchor, content, pinned) {
      clearTimeout(S.timer);
      const p = elOf(), keep = S.focus || p.contains(document.activeElement);   // キーボードで留めた・中にフォーカスがあった
      p.textContent = "";
      if (pinned) { const x = mk("button", "bn-pop-x", "×"); x.type = "button"; x.setAttribute("aria-label", "閉じる"); x.addEventListener("click", () => hide(true)); p.append(x); }
      p.append(...content); p.hidden = false; S.pinned = !!pinned; S.anchor = anchor;
      if (pinned && keep) { S.focus = false; const x = p.querySelector(".bn-pop-x"); if (x) x.focus({ preventScroll: true }); }
      p.setAttribute("aria-label", (content[0] && content[0].textContent) || "詳細");
      const root = host().getBoundingClientRect(), r = anchor.getBoundingClientRect(), pw = p.offsetWidth, ph = p.offsetHeight;
      const left = Math.max(0, Math.min(r.left - root.left + r.width / 2 - pw / 2, root.width - pw));
      const shell = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--shell-h")) || 48;
      const above = r.top - ph - 8 > shell + 4;
      p.style.left = `${left}px`; p.style.top = `${above ? r.top - root.top - ph - 8 : r.bottom - root.top + 8}px`;
    }
    function hideLater() { clearTimeout(S.timer); S.timer = setTimeout(() => hide(false), 250); }
    function hide(force) { if (S.pinned && !force) return; clearTimeout(S.timer); if (S.el) S.el.hidden = true; S.pinned = false; S.anchor = null; if (force) forget(); }
    function forget() { S.pin = null; S.focus = false; }
    function reset() { clearTimeout(S.timer); if (S.el) S.el.hidden = true; S.pinned = false; S.anchor = null; if (!S.picking) forget(); }   // 描き直す前
    document.addEventListener("pointerdown", (e) => {
      if (!S.el || S.el.hidden || !S.pinned) return;
      if (S.el.contains(e.target) || (S.anchor && S.anchor.contains(e.target))) return;
      hide(true);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !S.el || S.el.hidden) return;
      const a = S.anchor; hide(true); if (a && a.isConnected && a.focus) a.focus();
    });
    window.addEventListener("portal:route", () => hide(true));
    function attach(node, key, build, onPick) {
      node.setAttribute("tabindex", "0"); node.setAttribute("role", "button");
      // 指で触れたときは、スクロールのつもりで触れただけで開かないよう、pointerenter では何もしない（押した＝click で開いて留める）
      node.addEventListener("pointerenter", (e) => { if (S.pinned || e.pointerType === "touch") return; show(node, build(), false); });
      node.addEventListener("pointerleave", (e) => { if (e.pointerType !== "touch") hideLater(); });
      node.addEventListener("focus", () => { if (!S.pinned) show(node, build(), false); });
      node.addEventListener("blur", () => { if (!S.pinned) hideLater(); });
      // onPick が描き直したときは、新しい要素の attach が出し直す。描き直さなかったときは、ここで留める
      const pick = () => {
        S.pin = key; S.picking = true;
        try { if (onPick) onPick(); } finally { S.picking = false; }
        if (node.isConnected && S.pin === key) show(node, build(), true);
      };
      node.addEventListener("click", pick);
      node.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); S.focus = true; pick(); } });
      if (S.pin === key) setTimeout(() => {
        if (!node.isConnected || S.pin !== key || (S.pinned && S.anchor && S.anchor.isConnected)) return;
        const a = document.activeElement; if (!S.focus && (!a || a === document.body || !a.isConnected)) node.focus({ preventScroll: true });   // 描き直しで消えたフォーカスを戻す
        show(node, build(), true);
      });
    }
    /* 中身: 見出しと、行 [名前, 値, リンク先 or null, {color, cls, tot}] か "sep"。hint は下の小さな注記 */
    function body(title, rows, hint) {
      const out = [mk("h3", "", title)], dl = mk("dl");
      rows.forEach((r) => {
        if (r === "sep") { dl.append(mk("div", "sep")); return; }
        const [label, value, href, o] = r, opt = o || {}, dt = mk("dt"), dd = mk("dd", opt.cls || "");
        if (opt.color) { const s = mk("i", "sw"); s.style.background = opt.color; dt.append(s); }
        dt.append(label); if (opt.tot) { dt.classList.add("tot"); dd.classList.add("tot"); }
        if (href && value !== "—") { const a = mk("a", "", value); a.href = href; dd.append(a); } else dd.append(value);
        dl.append(dt, dd);
      });
      out.push(dl); if (hint) out.push(mk("p", "hint", hint));
      return out;
    }
    return { attach, body, show, hide, reset, forget };
  }

  root.BN = Object.freeze({
    VERSION: PORTAL_VERSION,
    IDS, SERVER, OPT, env, todayBiz, dayDiff, fail, errText, writeDenied, canManage, gen,
    fieldsOf, txt, num, dateOf, readAll, writeTasks, coverage, laborStale,
    slips: Object.freeze({ owners: slipOwners, promoter: promoterOf, key: staffKey, uses: usesPromoter, PROMOTER_SINCE }),
    back: Object.freeze({ TIERS: BACK_TIERS, STAFF: BACK_TIER_STAFF, tiered: isTiered, rate: tierRate, text: tierText, rateFor, label: backLabel }),
    version: () => version,
    trendMonths, addMonth, prevRows, popup, CUR_MARK,
    fixed: Object.freeze({ parse: parseFixed, month: fixedMonth, FIELDS: FIXED_FIELDS }),
    ledger: Object.freeze({ create: ledgerCreate, load: ledgerLoad, month: ledgerMonth, fixed: ledgerFixed, VAR: VAR_KEYS, STATE: LEDGER_STATE, daysIn, PAYROLL_SINCE }),
    hist: Object.freeze({ UNTIL: HIST_UNTIL, FIELDS: HIST_FIELDS, MAP: HIST_MAP, MARK: HIST_MARK, parse: parseHist, byMonth: histByMonth, split: histSplit,
                          compare: histCompare, use: useHist }),
  });
})(typeof window !== "undefined" ? window : globalThis);
