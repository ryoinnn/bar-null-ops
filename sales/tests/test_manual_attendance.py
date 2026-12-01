"""管理者の勤怠の手動入力（Asana「Bar null 勤怠」に管理者がタスクを作り、「勤怠の手動上書き」を「時間を反映」にする）。
2026-12-02 本人の依頼（光の 11/28 の勤怠を手で入れる。LINE の入力は却下済みで、記録が無い）。名前・時給・金額はすべて架空。"""

from __future__ import annotations

from datetime import datetime

import pytest
from helpers import JST, approve_all, att, event, labor_deps, react, run_approvals, staff_texts, waiting

from barnull_sales import attendance, jobs, labor_hooks, payroll
from barnull_sales.process import handle_event
from barnull_sales.staff import StaffIndex


@pytest.fixture
def clock(monkeypatch):
    now = {"t": datetime(2026, 12, 2, 3, 30, tzinfo=JST)}
    monkeypatch.setattr(payroll, "_now", lambda deps: now["t"])
    monkeypatch.setattr(attendance, "_now", lambda deps: now["t"])
    return now


def ledger(deps, **values) -> str:
    gid, _ = deps.labor.upsert_staff(None, values.get("real_name", ""), values)
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    return gid


def hikaru(deps) -> str:
    """台帳: 本名こうた・LINE名 光（本番と同じ形。時給 2500・バック 10%）。スタッフID を返す。"""
    ledger(deps, real_name="こうた", line_name="光", staff_kind="スタッフ", joined="2026-10-27", wage=2500,
           wage_from="2026-10-27", back_rate=10)
    return StaffIndex.load(deps.store).by_name("光").staff_id


def manual_task(deps, **values) -> str:
    """管理者が Asana の勤怠にタスクを作った（システムの欄は空。勤怠の手動上書きは「時間を反映」）。"""
    gid, _ = deps.labor.upsert_attendance(None, values.pop("name", "光 11/28"), {"att_manual": "時間を反映", **values})
    deps.labor.tasks[gid]["url"] = f"https://asana.example/{gid}"
    return gid


def run_overrides(deps):
    return jobs.run_steps(deps, [("attendance_overrides", attendance.overrides)])


def att_tasks(deps) -> list[dict]:
    return [t for t in deps.labor.tasks.values() if t["project"] == "attendance"]


def test_manual_entry_records_business_day_and_after_midnight_times(clock):
    """「11/28 の 0:00〜6:30」は営業日 11/28 の夜（11/29 0:00〜6:30）。承認済みとして記録し、Slack・Asana・給与に出る。"""
    deps = labor_deps()
    sid = hikaru(deps)
    gid = manual_task(deps, staff_name="光", work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    rec = deps.store.get_doc("attendance", f"W-20261128-{sid}")
    assert rec["business_date"] == "2026-11-28" and rec["status"] == "記録済み" and rec["hours"] == 6.5
    assert rec["start"].startswith("2026-11-29T00:00") and rec["end"].startswith("2026-11-29T06:30")
    assert rec["wage_amount"] == 16250                                    # 6.5h × 2500
    assert rec["history"][-1]["reason"] == attendance.MANUAL_REASON
    # 管理者が作ったタスクをそのまま記録のタスクにする（二重にしない）。システムの欄が埋まり、上書きは「なし」に戻る
    assert len(att_tasks(deps)) == 1 and rec["asana"]["task_gid"] == gid
    t = deps.labor.tasks[gid]
    assert (t["att_manual"], t["record_id"], t["staff_id"], t["att_status"], t["hours"], t["wage_amount"]) == \
           ("なし", f"W-20261128-{sid}", sid, "記録済み", 6.5, 16250)
    assert t["name"] == "こうた 11/28（土）"
    texts = staff_texts(deps)
    assert any("こうた｜11/28（土）　00:00〜06:30　6.5h" in x for x in texts)
    assert any("管理者が Asana で入力した勤怠" in p["text"] and p["thread_ts"] for p in deps.notifier.posts)
    # 計算日の前なので、給与は「見込み」
    pay = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (pay["status"], pay["hours"], pay["wage_part"]) == ("見込み", 6.5, 16250)
    assert run_overrides(deps) and len(att_tasks(deps)) == 1             # もう一度回しても変わらない


def test_manual_entry_after_calculation_recalculates_payroll(clock):
    """17:00 の計算のあとに入れても、確定（10日 9:00）までは、その人の給与を計算し直す。"""
    deps = labor_deps()
    sid = hikaru(deps)
    clock["t"] = datetime(2026, 12, 2, 17, 10, tzinfo=JST)
    jobs.run_steps(deps, [("payroll", payroll.step)])
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["status"] == "計算済み"
    manual_task(deps, staff_name="こうた", work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    pay = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (pay["status"], pay["days"], pay["wage_part"], pay["pay"]) == ("計算済み", 1, 16250, 16250)
    assert any("11月分の給与を計算し直しました" in x for x in staff_texts(deps))


def test_manual_entry_supersedes_older_waiting_request(clock):
    """同じ日の承認待ちの LINE の入力があっても、管理者の手動入力のほうが新しいので、古い依頼は取り下げる。"""
    deps = labor_deps([att(11, 28, "23:50", "6:40")])
    handle_event(event("2026-11-29 06:41", "E1", user="U1"), "message", deps)      # 「たろう」（台帳に無い人として仮に作られる）
    sid = StaffIndex.load(deps.store).by_line_user("U1").staff_id
    assert len(waiting(deps)) == 1
    manual_task(deps, staff_id=sid, work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["hours"] == 6.5
    p = next(iter(waiting(deps).values()))
    react(deps, p)                                                       # 後から古い依頼に ✅ を付けても
    run_approvals(deps)
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["hours"] == 6.5    # 手動入力のまま
    assert not waiting(deps)


@pytest.mark.parametrize("values, why", [
    (dict(staff_name="だれか", work_date="2026-11-28", start="0:00", end="6:30"), "スタッフが分からない"),
    (dict(staff_name="光", start="0:00", end="6:30"), "稼働日が無い"),
    (dict(staff_name="光", work_date="2026-11-28", start="0:00", end=""), "読み取れない"),
    (dict(staff_name="光", work_date="2026-11-28", start="9:00", end="9:00"), "範囲外"),
    (dict(staff_name="光", work_date="2026-11-28", start="0:00", end="6:30", store="福岡"), "店舗"),
])
def test_manual_entry_problems_are_reported_and_reset(clock, values, why):
    deps = labor_deps()
    sid = hikaru(deps)
    gid = manual_task(deps, **values)
    run_overrides(deps)
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}") is None
    assert deps.labor.tasks[gid]["att_manual"] == "なし"
    msg = next(x for x in staff_texts(deps) if "【勤怠の手動入力を記録できませんでした】" in x)
    assert why in msg and f"https://asana.example/{gid}" in msg


def test_manual_entry_does_not_overwrite_existing_record_or_confirmed_month(clock):
    deps = labor_deps([att(11, 28, "23:00", "4:00")])
    handle_event(event("2026-11-29 05:00", "E1", user="U1"), "message", deps)
    approve_all(deps)
    sid = StaffIndex.load(deps.store).by_line_user("U1").staff_id
    gid = manual_task(deps, staff_id=sid, work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["hours"] == 5              # 前の記録のまま
    assert any("その日の記録がすでにある" in x for x in staff_texts(deps))
    assert deps.labor.tasks[gid]["att_manual"] == "なし"
    # 給与が確定した月には入れない
    deps.store.set_doc("payroll_runs", "2026-11", {"calculated_at": "x", "confirmed_at": "y"})
    manual_task(deps, staff_id=sid, work_date="2026-11-27", start="22:00", end="2:00")
    run_overrides(deps)
    assert deps.store.get_doc("attendance", f"W-20261127-{sid}") is None
    assert any("確定済み" in x for x in staff_texts(deps))


def test_manual_void_on_unknown_task_is_ignored(clock):
    """記録の無いタスクを「対象外」にしただけなら、何もしない（今までどおり「なし」に戻すだけ）。"""
    deps = labor_deps()
    hikaru(deps)
    gid = manual_task(deps, staff_name="光", work_date="2026-11-28", start="0:00", end="6:30")
    deps.labor.tasks[gid]["att_manual"] = "対象外"
    run_overrides(deps)
    assert deps.labor.tasks[gid]["att_manual"] == "なし"
    assert not deps.store.find_docs("attendance", "staff_id", ">=", "")
    assert not any("手動入力" in x for x in staff_texts(deps))


def test_manager_is_not_recorded(clock):
    deps = labor_deps()
    ledger(deps, real_name="桝本", staff_kind="管理者")
    gid = manual_task(deps, staff_name="桝本", work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    assert not deps.store.find_docs("attendance", "staff_id", ">=", "")
    assert any("管理者の勤怠は記録しない" in x for x in staff_texts(deps))
    assert deps.labor.tasks[gid]["att_manual"] == "なし"


# ---------------------------------------------------------------- 1回目のレビューの指摘（やり直し・投稿の失敗・同じ名前・時刻）
def test_rerun_after_reset_failure_only_resets(clock):
    """記録したあと「なし」に戻す前に落ちても、次の回は戻すだけ（「X → X」の上書きを出さず、給与も動かさない）。"""
    deps = labor_deps()
    sid = hikaru(deps)
    gid = manual_task(deps, staff_name="光", work_date="2026-11-28", start="0:00", end="6:30")
    orig, calls = deps.labor.reset_attendance_override, {"n": 0}

    def flaky(g):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Asana が落ちた")
        orig(g)
    deps.labor.reset_attendance_override = flaky
    assert not run_overrides(deps)                                       # 1回目は失敗（記録は済んでいる）
    assert deps.labor.tasks[gid]["att_manual"] == "時間を反映"
    posts, hist = len(deps.notifier.posts), len(deps.store.get_doc("attendance", f"W-20261128-{sid}")["history"])
    pay = deps.store.get_doc("payroll", f"2026-11_{sid}")["history"][:]
    assert run_overrides(deps)
    rec = deps.store.get_doc("attendance", f"W-20261128-{sid}")
    assert deps.labor.tasks[gid]["att_manual"] == "なし"
    assert len(deps.notifier.posts) == posts and len(rec["history"]) == hist
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["history"] == pay
    # その後に管理者が時刻を直して「時間を反映」にしたら、ふつうの手動上書きとして取り込む
    deps.labor.tasks[gid].update(att_manual="時間を反映", start="0:00", end="5:00")
    run_overrides(deps)
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["hours"] == 5


def test_manual_note_is_retried_when_slack_fails(clock):
    """記録の投稿が Slack に出せなかったら、「管理者が入力した勤怠」の一言も、やり直しの回で出す。"""
    deps = labor_deps()
    sid = hikaru(deps)
    orig = deps.notifier.post

    def down(*a, **k):
        raise RuntimeError("Slack が落ちた")
    manual_task(deps, staff_name="光", work_date="2026-11-28", start="0:00", end="6:30")
    deps.notifier.post = down
    run_overrides(deps)
    rec = deps.store.get_doc("attendance", f"W-20261128-{sid}")
    assert rec["sync_pending"] and rec["after_save_pending"]
    deps.notifier.post = orig
    jobs.run_steps(deps, [("attendance_resync", attendance.resync)])
    rec = deps.store.get_doc("attendance", f"W-20261128-{sid}")
    assert not rec["after_save_pending"] and not rec["sync_pending"]
    assert any("管理者が Asana で入力した勤怠" in p["text"] and p["thread_ts"] == rec["slack"]["ts"] for p in deps.notifier.posts)


def test_same_name_twice_asks_for_staff_id(clock):
    deps = labor_deps()
    ledger(deps, real_name="ひかる", line_name="光", staff_kind="スタッフ", wage=2000)
    ledger(deps, real_name="ひかり", line_name="光", staff_kind="スタッフ", wage=2000)
    manual_task(deps, staff_name="光", work_date="2026-11-28", start="0:00", end="6:30")
    run_overrides(deps)
    assert not deps.store.find_docs("attendance", "staff_id", ">=", "")
    assert any("同じ名前の人が台帳に2人以上いる" in x and "スタッフID" in x for x in staff_texts(deps))


def test_line_input_sent_after_admin_edit_is_newer(clock):
    """前後は、管理者がタスクを直した時刻（modified_at）で決める。その後（ジョブが動く前）に届いた LINE の入力は、新しい入力として承認できる。"""
    deps = labor_deps([att(11, 28, "1:00", "5:00")])
    handle_event(event("2026-12-02 03:10", "E1", user="U1"), "message", deps)          # 03:10 に LINE で送られた（承認待ち）
    sid = StaffIndex.load(deps.store).by_line_user("U1").staff_id
    gid = manual_task(deps, staff_id=sid, work_date="2026-11-28", start="0:00", end="6:30")
    deps.labor.tasks[gid]["modified_at"] = "2026-12-01T18:00:00.000Z"                 # 管理者が直したのは 03:00（LINE より前）
    run_overrides(deps)                                                                 # ジョブは 03:30
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["applied_sent_at"].startswith("2026-12-01T18:00")
    approve_all(deps)                                                                   # 後から送られた LINE の入力を承認
    assert deps.store.get_doc("attendance", f"W-20261128-{sid}")["hours"] == 4
