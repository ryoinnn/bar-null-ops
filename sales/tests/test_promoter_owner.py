"""伝票の「プロモーターフラグ：」を、台帳のプロモーターの売上として数える（2026-12-02 本人の依頼）。

- 名前は台帳の区分「プロモーター」の人だけに合わせる（LINE名 → 本名。そのままで合わなければ、ひらがな・カタカナをそろえる）
- 合う人がいなければ誰の売上にもせず、Slack で知らせる（同じ伝票・同じ名前では一度だけ）
- [labor] promoter_since（本番 2026-12）より前の営業日の伝票は欄を数えず、送った人の売上のまま（11月は調整額で扱った）
名前・金額はすべて架空。
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from helpers import JST, event, labor_deps, slip_msg

from barnull_sales import jobs, labor_hooks, payroll
from barnull_sales.config import LaborConfig, load_settings
from barnull_sales.extract import Entry, Parsed
from barnull_sales.process import handle_event
from barnull_sales.staff import Staff, StaffIndex, staff_key

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/promoter_cases.json").read_text(encoding="utf-8"))
SINCE = LaborConfig(promoter_since=CASES["promoter_since"])


def _index() -> StaffIndex:
    return StaffIndex([Staff(staff_id=s["sid"], kind=s["kind"], line_name=s["line"], real_name=s["real"])
                       for s in CASES["staff"]])


@pytest.mark.parametrize("c", CASES["cases"], ids=lambda c: f"{c['promoter'] or '-'}/{c['sender'] or '-'}/{c['date']}")
def test_owner_cases_shared_with_portal(c):
    """ポータル（common.js の BN.slips.owners）も同じ事例で確かめる（tests/js/common.test.mjs）。"""
    index = _index()
    got = index.owner(c["promoter"], None, c["sender"], c["date"], SINCE)
    assert (got.staff_id if got else None) == c["sid"]
    if c["promoter"].strip() and SINCE.uses_promoter(c["date"]):
        assert index.promoter(c["promoter"])[1] == c["why"]


def test_kana_fold():
    assert staff_key("エリカ様") == staff_key("えりか") == "えりか"
    assert staff_key("ヴァ ヵヶ") == "ゔぁゕゖ" and staff_key("ラー") == "らー"


def test_without_promoter_since_flag_counts_any_month():
    """promoter_since が空なら、いつの伝票でも欄を数える（テスト・既定）。"""
    assert _index().owner("えりか", None, "たろう", "2026-10-05", LaborConfig()).staff_id == "P1"


@pytest.mark.parametrize("bad", ["2026-1", "2026/12", "202612", "2026-13", "2026-00", "12月"])
def test_bad_promoter_since_is_refused(bad):
    with pytest.raises(ValueError):
        LaborConfig(promoter_since=bad)


def test_production_config_starts_promoter_flag_in_december():
    assert load_settings(ROOT / "sales.toml").labor.promoter_since == "2026-12"


def test_portal_has_the_same_promoter_since_as_sales_toml():
    labor = tomllib.loads((ROOT / "sales.toml").read_text(encoding="utf-8"))["labor"]
    js = (ROOT / "report/portal/common.js").read_text(encoding="utf-8")
    assert re.search(r'const PROMOTER_SINCE = "(.*?)";', js).group(1) == labor["promoter_since"]


# ---------------------------------------------------------------- 伝票から給与まで
@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(payroll, "_now", lambda deps: datetime(2026, 12, 20, 12, 0, tzinfo=JST))


def _deps(entries, *corrections, promoter_line="えりか", promoter_kind="プロモーター"):
    """スタッフ（LINE名 たろう、U1）が伝票を送る。台帳にプロモーター（LINE名 promoter_line）がいる。"""
    deps = labor_deps([slip_msg(*entries), *corrections])
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, promoter_since="2026-12"))
    deps.labor.upsert_staff(None, "山田太郎", dict(real_name="山田太郎", line_name="たろう", staff_kind="スタッフ",
                                                  wage=1500, back_rate=10))
    if promoter_line:
        deps.labor.upsert_staff(None, "佐藤えりか", dict(real_name="佐藤えりか", line_name=promoter_line,
                                                      staff_kind=promoter_kind, back_rate=20))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    return deps


def _sid(deps, name):
    return StaffIndex.load(deps.store).by_name(name).staff_id


def _pay(deps, name, month="2026-12"):
    return deps.store.get_doc("payroll", f"{month}_{_sid(deps, name)}") or {}


def _notices(deps):
    return [p["text"] for p in deps.notifier.posts if "プロモーター" in p["text"] and "【" in p["text"]
            and ("分かりません" in p["text"] or "【プロモーターフラグ】" in p["text"])]


def _corr(**kw):
    c = {"target_customer_name": "顧客A", "new_amount": None, "new_customer_name": None, "new_promoter_name": None,
         "description": "訂正"}
    return Parsed(kind="correction", confidence=0.9, correction={**c, **kw})


def test_december_slip_with_katakana_name_counts_for_promoter_not_sender(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=296000, promoter_name="エリカ")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "えりか")["own_sales"] == 296000
    assert _pay(deps, "たろう").get("own_sales", 0) == 0              # 送ったスタッフの売上には入らない
    assert _notices(deps) == []


def test_flag_feeds_tiered_rate_of_the_month(clock):
    """段階制の人は、フラグで数えた月の売上の合計で率が決まる（えりか以外のプロモーターも、台帳の率で同じく数える）。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=200000, promoter_name="えりか"),
                  Entry(month=12, day=4, customer_name="顧客B", amount=100000, promoter_name="えりか")])
    sid = _sid(deps, "えりか")
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, back_tiers=((0, 10), (300000, 15)),
                                                         back_tier_staff=(sid,)))
    handle_event(event("2026-12-04 23:00", "S1", user="U1"), "message", deps)
    doc = _pay(deps, "えりか")
    assert (doc["own_sales"], doc["back_rate"], doc["back"]) == (300000, 15, 45000)


def test_other_promoters_use_ledger_rate(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=100000, promoter_name="みく")], promoter_line="みく")
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    doc = _pay(deps, "みく")
    assert (doc["own_sales"], doc["back_rate"], doc["back"]) == (100000, 20, 20000)


def test_unknown_name_is_not_counted_and_notified_once_then_counted_after_ledger_fix(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="れいな")],
                 _corr(new_amount=60000))
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "たろう").get("own_sales", 0) == 0               # 送った人にも数えない（二重に払わない）
    (text,) = _notices(deps)
    assert "【プロモーターが分かりません】" in text and "「プロモーターフラグ：れいな」" in text and "台帳に無い名前" in text
    assert "顧客A" in text and "¥50,000" in text
    handle_event(event("2026-12-03 23:10", "S2", user="U1"), "message", deps)   # 金額の訂正で保存し直しても、もう知らせない
    assert len(_notices(deps)) == 1
    # 管理者が台帳にプロモーター「れいな」を足した → 30分ごとの staff_sync で、この人の今月の給与を計算し直す
    deps.labor.upsert_staff(None, "高橋れいな", dict(real_name="高橋れいな", line_name="レイナ", staff_kind="プロモーター",
                                                  back_rate=20))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert _pay(deps, "レイナ")["own_sales"] == 60000


def test_staff_name_in_flag_is_reported_as_not_promoter(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="たろう")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    (text,) = _notices(deps)
    assert "区分が「プロモーター」ではありません" in text
    assert _pay(deps, "たろう").get("own_sales", 0) == 0


def test_kind_fix_in_ledger_recounts(clock):
    """台帳の区分が未設定だった → 管理者が「プロモーター」にした → 数え直す。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")], promoter_kind=None)
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert "区分が「プロモーター」ではありません" in _notices(deps)[0]
    gid = next(g for g, t in deps.labor.tasks.items() if t.get("line_name") == "えりか")
    deps.labor.tasks[gid]["staff_kind"] = "プロモーター"
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert _pay(deps, "えりか")["own_sales"] == 50000


def test_two_promoters_with_same_name_are_ambiguous(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")])
    deps.labor.upsert_staff(None, "川口えりか", dict(real_name="川口えりか", line_name="エリカ", staff_kind="プロモーター"))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "えりか").get("own_sales", 0) == 50000            # そのまま（ひらがな）で1人に合う → その人
    assert _notices(deps) == []


def test_november_slip_keeps_sender_and_says_so_once(clock):
    """11月の伝票は、欄があっても送った人の売上のまま（11月のプロモーターの売上は調整額で扱った。二重にしない）。"""
    deps = _deps([Entry(month=11, day=30, customer_name="顧客A", amount=40000, promoter_name="えりか")],
                 _corr(new_amount=45000))
    handle_event(event("2026-12-01 01:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "えりか", "2026-11").get("own_sales", 0) == 0
    assert _pay(deps, "たろう", "2026-11")["own_sales"] == 40000
    (text,) = _notices(deps)
    assert "【プロモーターフラグ】" in text and "12月分より前" in text and "@" not in text.split("【")[0]
    handle_event(event("2026-12-01 01:10", "S2", user="U1"), "message", deps)
    assert len(_notices(deps)) == 1 and _pay(deps, "たろう", "2026-11")["own_sales"] == 45000


def test_correction_adds_and_removes_flag(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000)],
                 _corr(new_promoter_name="エリカ"), _corr(new_promoter_name=""))
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "たろう")["own_sales"] == 50000
    handle_event(event("2026-12-03 23:10", "S2", user="U1"), "message", deps)   # 訂正でフラグを付けた → えりかへ
    assert (_pay(deps, "たろう")["own_sales"], _pay(deps, "えりか")["own_sales"]) == (0, 50000)
    handle_event(event("2026-12-03 23:20", "S3", user="U1"), "message", deps)   # 外した → 送った人に戻る
    assert (_pay(deps, "たろう")["own_sales"], _pay(deps, "えりか")["own_sales"]) == (50000, 0)
    assert _notices(deps) == []


def test_slip_without_flag_unchanged(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000)])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "たろう")["own_sales"] == 50000 and _notices(deps) == []


def test_redelivered_event_does_not_repeat_notice(clock):
    """LINE が同じイベントを送り直しても（起票の処理が2回呼ばれても）、知らせは一度だけ。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="だれか")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    slip = deps.store.find_slips("event_id", "==", "S1")[0]
    labor_hooks.on_slip_changed(deps, None, slip)
    assert len(_notices(deps)) == 1


# ---------------------------------------------------------------- 1回目のレビューの指摘（台帳・決まりの変更で、ほかの人の持ち主が変わる）
def test_ledger_change_of_another_person_moves_sales_without_double_count(clock):
    """フラグ「ゆう」がプロモーター ユウ に合っていた → スタッフ「ゆう」を区分プロモーターにした → ゆう に移り、ユウ から消える。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="ゆう")], promoter_line="ユウ")
    deps.labor.upsert_staff(None, "中村ゆう", dict(real_name="中村ゆう", line_name="ゆう", staff_kind="スタッフ", wage=1500))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    yu_kata, yu_hira = _sid(deps, "ユウ"), _sid(deps, "ゆう")
    assert _pay(deps, "ユウ")["own_sales"] == 50000
    gid = next(g for g, t in deps.labor.tasks.items() if t.get("real_name") == "中村ゆう")
    deps.labor.tasks[gid]["staff_kind"] = "プロモーター"
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    own = lambda sid: (deps.store.get_doc("payroll", f"2026-12_{sid}") or {}).get("own_sales", 0)   # noqa: E731
    assert (own(yu_kata), own(yu_hira)) == (0, 50000)


def test_new_same_name_promoter_makes_slip_ambiguous_removed_and_notified(clock):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    first = _sid(deps, "えりか")
    assert _pay(deps, "えりか")["own_sales"] == 50000 and _notices(deps) == []
    deps.labor.upsert_staff(None, "川口えりか", dict(real_name="川口えりか", line_name="えりか", staff_kind="プロモーター"))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert deps.store.get_doc("payroll", f"2026-12_{first}")["own_sales"] == 0        # 決まらない → 前の人の給与から消す
    (text,) = _notices(deps)
    assert "2人以上" in text and "空にすると" in text
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])                       # 何も変わらなければ、もう知らせない
    assert len(_notices(deps)) == 1


def test_rule_change_recounts_without_any_slip_or_ledger_change(clock):
    """promoter_since（や照合の決まり）を変えてデプロイしたら、次の staff_sync で今月・前月のフラグつき伝票を数え直す。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert (_pay(deps, "えりか")["own_sales"], _pay(deps, "たろう").get("own_sales", 0)) == (50000, 0)
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, promoter_since="2027-01"))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert (_pay(deps, "えりか")["own_sales"], _pay(deps, "たろう")["own_sales"]) == (0, 50000)
    assert deps.store.get_doc("meta", "promoter_rules") == {"since": "2027-01", "rules": "2026-12-02"}


def test_first_deploy_recounts_slips_counted_by_the_old_rule(clock):
    """前の決まり（区分を問わず名前で照合）でスタッフに数えていたフラグつき伝票は、デプロイ後の最初の staff_sync で外す。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="はなこ")])
    deps.labor.upsert_staff(None, "鈴木花子", dict(real_name="鈴木花子", line_name="はなこ", staff_kind="スタッフ", wage=1500))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    sid = _sid(deps, "はなこ")
    deps.store.set_doc("payroll", f"2026-12_{sid}", {**_pay(deps, "はなこ"), "own_sales": 50000})   # 前の決まりで数えた記録
    deps.store.set_doc("meta", "promoter_rules", {"since": "", "rules": "2026-11-14"})
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert _pay(deps, "はなこ")["own_sales"] == 0


def test_no_recount_when_nothing_relevant_changed(clock, monkeypatch):
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    calls = []
    monkeypatch.setattr(payroll, "on_change", lambda *a: calls.append(a))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    gid = next(g for g, t in deps.labor.tasks.items() if t.get("line_name") == "えりか")
    deps.labor.tasks[gid]["joined"] = "2026-12-01"                                       # 名前・区分以外の変更
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert calls == []


def test_correction_on_boundary_slips(clock):
    """11/30 の伝票の欄を訂正しても11月は送った人のまま。12/1 の伝票は訂正で えりか に移る。"""
    deps = _deps([Entry(month=11, day=30, customer_name="顧客A", amount=40000),
                  Entry(month=12, day=1, customer_name="顧客B", amount=30000)],
                 _corr(new_promoter_name="えりか"),
                 _corr(target_customer_name="顧客B", new_promoter_name="エリカ"))
    handle_event(event("2026-12-01 23:00", "S1", user="U1"), "message", deps)
    handle_event(event("2026-12-01 23:10", "S2", user="U1"), "message", deps)
    handle_event(event("2026-12-01 23:20", "S3", user="U1"), "message", deps)
    assert _pay(deps, "たろう", "2026-11")["own_sales"] == 40000
    assert _pay(deps, "えりか", "2026-11").get("own_sales", 0) == 0
    assert (_pay(deps, "たろう")["own_sales"], _pay(deps, "えりか")["own_sales"]) == (0, 30000)


# ---------------------------------------------------------------- 2回目のレビューの指摘
def test_rule_change_with_katakana_flag_removes_from_promoter(clock):
    """今の決まり（かなをそろえる）で えりか に数えていた「エリカ」の伝票も、決まりの変更で外す（二重にしない）。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="エリカ")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    assert _pay(deps, "えりか")["own_sales"] == 50000
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, promoter_since="2027-01"))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert (_pay(deps, "えりか")["own_sales"], _pay(deps, "たろう")["own_sales"]) == (0, 50000)


def test_failed_notice_is_retried_and_payroll_is_fixed_first(clock, monkeypatch):
    """同じ名前のプロモーターを足した回に Slack が落ちていても、給与は直し、次の回に知らせをやり直す。"""
    deps = _deps([Entry(month=12, day=3, customer_name="顧客A", amount=50000, promoter_name="えりか")])
    handle_event(event("2026-12-03 23:00", "S1", user="U1"), "message", deps)
    first = _sid(deps, "えりか")
    deps.labor.upsert_staff(None, "川口えりか", dict(real_name="川口えりか", line_name="えりか", staff_kind="プロモーター"))
    real = labor_hooks._promoter_notice

    def down(*a):
        raise RuntimeError("Slack down")
    monkeypatch.setattr(labor_hooks, "_promoter_notice", down)
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])                       # 失敗はステップの失敗として記録される
    assert deps.store.get_doc("payroll", f"2026-12_{first}")["own_sales"] == 0
    assert deps.store.get_doc("meta", "promoter_rules")["rules"] == ""
    monkeypatch.setattr(labor_hooks, "_promoter_notice", real)
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert len(_notices(deps)) == 1
    assert deps.store.get_doc("meta", "promoter_rules")["rules"] == "2026-12-02"
