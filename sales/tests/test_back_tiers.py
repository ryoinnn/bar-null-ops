"""段階制のバック率（[labor] back_tiers・back_tier_staff。2026-12-02 本人の表。月間アフター売上で決まる）。
その月の本人の売上の合計で率を1つ決め、売上の全額に掛ける。境目の金額は上の段。名前・金額は架空（表は本人のもの）。"""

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
from barnull_sales.extract import Entry
from barnull_sales.process import handle_event
from barnull_sales.staff import StaffIndex

TIERS = ((0, 10), (300000, 15), (400000, 20), (600000, 23), (1000000, 25))
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("sales, rate", [
    (0, 10), (296000, 10), (299999, 10), (300000, 15), (399999, 15), (400000, 20), (599999, 20),
    (600000, 23), (999999, 23), (1000000, 25), (5000000, 25),
])
def test_tier_rate_boundaries_go_to_upper_tier(sales, rate):
    cfg = LaborConfig(back_tiers=TIERS, back_tier_staff=("A1",))
    assert cfg.tier_rate(sales) == rate
    assert cfg.back_rate_of("A1", 12.5, sales) == rate          # 段階制の人は台帳の率を使わない
    assert cfg.back_rate_of("B2", 12.5, sales) == 12.5          # ほかの人は台帳の率
    assert cfg.back_rate_of("B2", None, sales) is None


@pytest.mark.parametrize("tiers, staff", [
    (((100, 10), (300000, 15)), ()),                  # 最初の下限が 0 でない
    (((0, 10), (300000, 15), (300000, 20)), ()),      # 下限が同じ・小さい順でない
    (((0, 10), (200000, 15), (100000, 20)), ()),
    (((0, 10), (300000, 150)), ()),                   # 率が 0〜100 の外
    (((0, 10, 1),), ()),                              # 2つ組でない
    ((), ("A1",)),                                    # 表が無いのに段階制の人がいる
])
def test_bad_tier_tables_are_refused(tiers, staff):
    with pytest.raises(ValueError):
        LaborConfig(back_tiers=tiers, back_tier_staff=staff)


def test_production_config_has_the_owners_table_for_erika():
    s = load_settings(ROOT / "sales.toml")
    assert s.labor.back_tiers == TIERS
    assert s.labor.back_tier_staff == ("A1220968282938116",)     # 本番の台帳のえりかのスタッフID
    hash(s.labor)                                                # 入れ子のリストもタプル（frozen のまま扱える）


def test_portal_has_the_same_table_as_sales_toml():
    """ポータル（common.js の BN.back）は sales.toml を読めないので、同じ値を持つ。ずれたらここで落とす。"""
    labor = tomllib.loads((ROOT / "sales.toml").read_text(encoding="utf-8"))["labor"]
    js = (ROOT / "report/portal/common.js").read_text(encoding="utf-8")
    tiers = re.search(r"const BACK_TIERS = (\[.*?\]\]);", js).group(1)
    staff = re.search(r"const BACK_TIER_STAFF = (\[.*?\]);", js).group(1)
    assert json.loads(tiers) == labor["back_tiers"]
    assert json.loads(staff) == labor["back_tier_staff"]


# ---------------------------------------------------------------- 給与の計算
@pytest.fixture
def clock(monkeypatch):
    now = {"t": datetime(2026, 12, 2, 17, 10, tzinfo=JST)}
    monkeypatch.setattr(payroll, "_now", lambda deps: now["t"])
    return now


def promoter_deps(amounts, tiered=True, ledger_rate=None, send=None):
    """プロモーター（LINE名 たろう）が11月に amounts の伝票を送った。段階制なら back_tier_staff に入れる。"""
    deps = labor_deps([slip_msg(Entry(month=11, day=10 + i, customer_name=f"顧客{i}", amount=a)) for i, a in enumerate(amounts)])
    values = dict(real_name="えりか", line_name="たろう", staff_kind="プロモーター")
    if ledger_rate is not None:
        values["back_rate"] = ledger_rate
    deps.labor.upsert_staff(None, "えりか", values)
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    sid = StaffIndex.load(deps.store).by_name("たろう").staff_id
    if tiered:
        deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, back_tiers=TIERS, back_tier_staff=(sid,)))
    for i, _ in enumerate(amounts[:send]):
        handle_event(event(f"2026-11-{10 + i} 23:00", f"S{i}", user="U1"), "message", deps)
    return deps, sid


@pytest.mark.parametrize("amounts, rate, back", [
    ([296000], 10, 29600),                 # 本人の11月の例（30万円未満 → 10%）
    ([150000, 149999], 10, 29999),         # 合計 299,999 → 10%
    ([150000, 150000], 15, 45000),         # 合計 300,000 ちょうど → 15%（全額に 15%。超えた分だけではない）
    ([400000], 20, 80000),
    ([600000], 23, 138000),
    ([999999], 23, 229999),                # 切り捨て
    ([1000000], 25, 250000),
])
def test_payroll_uses_tier_of_the_months_total(clock, amounts, rate, back):
    deps, sid = promoter_deps(amounts, ledger_rate=5)               # 台帳に率が入っていても段階制が優先
    payroll.step(deps)
    doc = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (doc["own_sales"], doc["back_rate"], doc["back"], doc["pay"]) == (sum(amounts), rate, back, back)
    task = deps.labor.tasks[doc["asana"]["task_gid"]]
    assert (task["back_rate"], task["back"]) == (rate, back)          # Asana の給与にその月の率が出る


def test_rate_changes_when_a_late_slip_crosses_the_boundary(clock):
    """計算のあとに伝票が遅れて入り、30万円を超えたら、率も上の段になって計算し直す（確定まで）。"""
    deps, sid = promoter_deps([296000, 4000], send=1)
    payroll.step(deps)
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["back"] == 29600
    handle_event(event("2026-12-03 12:00", "SZ", user="U1"), "message", deps)            # 11/11 の伝票（4,000円）が遅れて入った
    doc = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (doc["own_sales"], doc["back_rate"], doc["back"]) == (300000, 15, 45000)


def test_people_not_in_tier_list_keep_ledger_rate(clock):
    deps, sid = promoter_deps([300000], tiered=False, ledger_rate=12)
    payroll.step(deps)
    doc = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (doc["back_rate"], doc["back"]) == (12, 36000)


class _Fixed(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 2, 17, 30, tzinfo=tz or JST)


def test_tier_change_uses_calendar_month_not_attendance_cycle(clock, monkeypatch):
    """1日 9:00 より前（勤怠サイクルは前日）に設定が変わっても、新しい月と前月を計算し直す。"""
    class Early(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 3, 0, tzinfo=tz or JST)
    monkeypatch.setattr(labor_hooks, "datetime", Early)
    deps, sid = promoter_deps([300000])
    seen = []
    monkeypatch.setattr(payroll, "on_change", lambda d, s, m, why: seen.append((s, m)))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])
    assert seen == [(sid, "2026-11"), (sid, "2026-12")]


# ---------------------------------------------------------------- 2回目のレビューの指摘（設定の変更で計算し直す・書き間違い・負の売上）
@pytest.mark.parametrize("kw", [
    dict(back_tiers=TIERS, back_tier_staff="A1"),          # 配列にし忘れ（1文字ずつのタプルになって黙って効かない）
    dict(back_tiers=((0, "10"),)),                          # 数でない
    dict(back_tiers=((),)),                                 # 空の組
    dict(back_tiers=((0, True),)),
])
def test_config_typos_are_refused(kw):
    with pytest.raises(ValueError):
        LaborConfig(**kw)


def test_negative_month_sales_use_first_tier():
    cfg = LaborConfig(back_tiers=TIERS, back_tier_staff=("A1",))
    assert cfg.tier_rate(-5000) == 10 and LaborConfig().tier_rate(100) is None


def test_changing_tier_config_recalculates_affected_people(clock, monkeypatch):
    """表や人を変えて（デプロイして）も、台帳・伝票の変化を待たずに、次の staff_sync で今月と前月の給与を計算し直す。"""
    monkeypatch.setattr(labor_hooks, "datetime", _Fixed)                      # 実行日に依らず「今」は 2026-12-02
    deps, sid = promoter_deps([300000], tiered=False, ledger_rate=12)
    payroll.step(deps)                                                     # 11月を計算（台帳の 12%）
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["back"] == 36000
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])           # 設定はまだ同じ → 何もしない
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["back"] == 36000
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, back_tiers=TIERS, back_tier_staff=(sid,)))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])           # 段階制にした
    doc = deps.store.get_doc("payroll", f"2026-11_{sid}")
    assert (doc["back_rate"], doc["back"], doc["status"]) == (15, 45000, "計算済み")
    assert any("バック率の設定の変更" in p["text"] for p in deps.notifier.posts)
    saved = deps.store.get_doc("meta", "back_tiers")                          # Firestore は配列の中に配列を保存できない
    assert not any(isinstance(x, (list, tuple)) for v in saved.values() for x in v)
    assert saved["tiers"][1] == {"low": 300000, "rate": 15}
    n = len(deps.notifier.posts)
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])           # 同じ設定ではもう計算し直さない
    assert len(deps.notifier.posts) == n
    t2 = ((0, 10), (300000, 18))
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, back_tiers=t2))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])           # 表を変えた
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["back"] == 54000
    deps.settings = replace(deps.settings, labor=replace(deps.settings.labor, back_tier_staff=()))
    jobs.run_steps(deps, [("staff_sync", labor_hooks.staff_sync)])           # 段階制から外した → 台帳の率に戻る
    assert deps.store.get_doc("payroll", f"2026-11_{sid}")["back"] == 36000
