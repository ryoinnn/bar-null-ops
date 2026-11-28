"""出資者ポータル（docs/investor_portal.md）。金額・名前はすべて架空。

特に確かめること:
- 見せてはいけないもの（個人の給与・勤怠・顧客・伝票・内訳・内部の情報）が、月の JSON にも画面にも出ない
- URL の合言葉を知らない人には、何があるかも分からない（存在しないページと同じ 404）
"""

import json
import zipfile
from dataclasses import replace
from datetime import date, datetime
from xml.sax.saxutils import escape

import pytest
from fastapi.testclient import TestClient
from helpers import JST, make_deps
from test_investor_report import TODAY, pay, sources

from barnull_sales import investor_portal as ip
from barnull_sales import investor_report as ir
from barnull_sales.config import InvestorPortalConfig, InvestorReportConfig

TOKEN = "A" * 8 + "b" * 8 + "C-" * 4 + "d_" * 4 + "0123"   # 32 文字（試験用の架空の合言葉）


class FakeBucket:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.reads = 0
        self.writes: list[str] = []

    def get(self, obj):
        self.reads += 1
        return self.objects.get(obj)

    def put(self, obj, data, *, only_new):
        if only_new and obj in self.objects:
            return False
        self.objects[obj] = data
        self.writes.append(obj)
        return True

    def list(self, prefix):
        return sorted(k for k in self.objects if k.startswith(prefix))


def doc(month="2026-10", **kw):
    base = dict(month=month, period=(f"{month}-01", f"{month}-{ir.month_bounds(month)[1].day:02d}"),
                company="株式会社テスト", store="Bar null", sales=1000, cogs=200,
                sga=[("地代家賃", 300), ("決済手数料", 12.375)], dividend_per_million=20000, source="sheet",
                published="2026-11-28")
    base.update(kw)
    return ip.make_doc(**base)


# ---------- 月の JSON（見せてよいものだけ） ----------

def test_make_doc_computes_totals_and_keeps_only_allowed_keys():
    d = doc()
    assert set(d) == ip.DOC_KEYS
    assert d["gross"] == 800 and d["sga_total"] == 312.375 and d["operating"] == 487.625
    assert d["sga"] == [["地代家賃", 300], ["決済手数料", 12.375]]


@pytest.mark.parametrize("change, err", [
    (lambda d: d.update(detail={"labor_payroll": 1}), "見せない項目"),
    (lambda d: d.update(staff=["山田"]), "見せない項目"),
    (lambda d: d["sga"].append(["山田さんの給与", 1]), "販管費の行"),
    (lambda d: d["sga"].append(["地代家賃", 1]), "販管費の行"),           # 同じ行が2つ
    (lambda d: d.update(operating=1), "合計が合いません"),
    (lambda d: d.update(gross=1), "合計が合いません"),
    (lambda d: d.update(period=["2026-10-01", "2026-11-01"]), "期間"),
    (lambda d: d.update(month="2026-13"), "対象月"),
    (lambda d: d.update(sales="1000"), "数ではありません"),
    (lambda d: d.update(sales=float("nan")), "数ではありません"),
    (lambda d: d.update(source="asana"), "数字の元"),
    (lambda d: d.update(v=2), "形の版"),
])
def test_sanitize_rejects_anything_outside_the_allowed_shape(change, err):
    d = json.loads(json.dumps(doc()))
    change(d)
    with pytest.raises(ValueError, match=err):
        ip.sanitize(d)


def test_from_statement_has_no_personal_or_internal_data():
    st = ir.build(sources(), "2026-10", TODAY)
    assert not st.problems
    d = ip.from_statement(st, company="株式会社テスト", store="Bar null", dividend_per_million=20000,
                          published=date(2026, 11, 10))
    assert set(d) == ip.DOC_KEYS
    text = json.dumps(d, ensure_ascii=False)
    for word in ("給与", "時給", "スタッフ", "伝票", "detail", "problems", "notes", "出資者配当金", "銀行借入", "返済",
                 "payroll", "promoter", "fixed"):
        assert word not in text
    assert d["sales"] == st.sales and d["cogs"] == st.cogs and d["operating"] == st.operating
    assert [k for k, _ in d["sga"]] == [k for k, _ in st.sga_lines]
    assert d["period"] == ["2026-10-01", "2026-10-31"] and d["source"] == "portal"


# ---------- 過去のシート（xlsx） ----------

def make_xlsx(path, rows, shared=True):
    """rows: {"A1": 値}。文字列は共有文字列（shared=False ならセルの中の文字列）。"""
    strings: list[str] = []
    cells_by_row: dict[int, list[str]] = {}
    for ref, v in rows.items():
        r = int("".join(ch for ch in ref if ch.isdigit()))
        if isinstance(v, str):
            if shared:
                strings.append(v)
                xml = f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>'
            else:
                xml = f'<c r="{ref}" t="inlineStr"><is><t>{escape(v)}</t></is></c>'
        else:
            xml = f'<c r="{ref}"><v>{v}</v></c>'
        cells_by_row.setdefault(r, []).append(xml)
    sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
             + "".join(f'<row r="{r}">{"".join(c)}</row>' for r, c in sorted(cells_by_row.items()))
             + "</sheetData></worksheet>")
    sst = ('<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           + "".join(f"<si><t>{escape(s)}</t></si>" for s in strings) + "</sst>")
    wb = ('<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          '<sheets><sheet name="月次損益計算書" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        if shared:
            z.writestr("xl/sharedStrings.xml", sst)
    return path


def old_sheet(**over):
    """2025-11〜2026-06 の形（ほかの店の行あり）。"""
    rows = {"A1": "月次損益計算書", "A3": "株式会社テスト", "C3": "（期間：令和7年11月20日～令和7年11月30日）",
            "A4": "勘定科目", "C4": "金額",
            "A5": "売上高", "B5": "売上高（Bar null）", "C5": 1000, "B6": "売上高（ほかの店）", "C6": 50, "B7": "売上高合計", "C7": 1050,
            "A8": "売上原価", "B8": "売上原価（Bar null）", "C8": 300, "B9": "売上原価（ほかの店）", "C9": 5, "B10": "売上原価合計", "C10": 305,
            "A11": "売上総利益", "C11": 745,
            "A12": "販売費及び一般管理費", "B12": "地代家賃", "C12": 400, "B13": "人件費(店長)", "C13": 100,
            "B14": "人件費(バイト)", "C14": 50, "B15": "決済手数料", "C15": 27.225, "B16": "販管費計", "C16": 577.225,
            "A17": "営業利益", "C17": 167.775, "A19": "配当金（出資百万円あたり）", "C19": 20000}
    rows.update(over)
    return rows


def test_parse_sheet_keeps_only_bar_null_and_recomputes_totals(tmp_path):
    cells = ip.read_xlsx(make_xlsx(tmp_path / "202511_月次損益計算書.xlsx", old_sheet()))
    vals, notes = ip.parse_sheet(cells, "2025-11")
    d = ip.make_doc(**vals, store="Bar null", source="sheet", published="2026-11-28")
    assert d["period"] == ["2025-11-20", "2025-11-30"] and d["company"] == "株式会社テスト"
    assert d["sales"] == 1000 and d["cogs"] == 300 and d["gross"] == 700           # ほかの店の行は除いた
    assert d["sga_total"] == 577.225 and d["operating"] == 122.775
    assert d["dividend_per_million"] == 20000
    assert len(notes) == 2 and "ほかの店" not in json.dumps(d, ensure_ascii=False)


def test_parse_sheet_new_layout_with_inline_strings(tmp_path):
    rows = {"A3": "株式会社テスト", "C3": "（期間：令和8年10月1日～令和8年10月31日）",
            "A5": "売上高", "B5": "売上高（Bar null）", "C5": 900, "A6": "売上原価", "B6": "売上原価（Bar null）", "C6": 100,
            "A7": "売上総利益", "C7": 800, "A8": "販売費及び一般管理費", "B8": "地代家賃", "C8": 300, "B9": "広告宣伝費", "C9": 10,
            "B10": "販管費計", "C10": 310, "A11": "営業利益", "C11": 490}
    vals, notes = ip.parse_sheet(ip.read_xlsx(make_xlsx(tmp_path / "x.xlsx", rows, shared=False)), "2026-10")
    assert vals["sga"] == [("地代家賃", 300), ("広告宣伝費", 10)] and vals["dividend_per_million"] is None and not notes


@pytest.mark.parametrize("over, err", [
    ({"C16": 999}, "販管費計と合いません"),                         # 読み違い（行のずれ）に気づく
    ({"C11": 1}, "売上総利益がシートと合いません"),
    ({"B13": "山田さんへの謝礼"}, "項目にありません"),               # 知らない行は取り込まない
    ({"C3": "（期間：令和7年10月1日～令和7年10月31日）"}, "対象月"),
    ({"B5": "売上高（別の店）"}, "読めません"),
])
def test_parse_sheet_refuses_unexpected_sheets(tmp_path, over, err):
    cells = ip.read_xlsx(make_xlsx(tmp_path / "x.xlsx", old_sheet(**over)))
    with pytest.raises(ValueError, match=err):
        ip.parse_sheet(cells, "2025-11")


def test_furigana_is_not_read_as_text(tmp_path):
    """Excel が日本語に付けるふりがな（rPh）を、項目名・会社名に混ぜない。"""
    path = make_xlsx(tmp_path / "x.xlsx", old_sheet())
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}
    sst = files["xl/sharedStrings.xml"].decode()
    sst = sst.replace("<si><t>株式会社テスト</t></si>",
                      "<si><t>株式会社テスト</t><rPh sb=\"0\" eb=\"2\"><t>カブシキガイシャ</t></rPh></si>")
    sst = sst.replace("<si><t>地代家賃</t></si>", "<si><r><t>地代</t></r><r><t>家賃</t></r><rPh sb=\"0\" eb=\"2\"><t>チダイ</t></rPh></si>")
    files["xl/sharedStrings.xml"] = sst.encode()
    with zipfile.ZipFile(path, "w") as z:
        for n, b in files.items():
            z.writestr(n, b)
    vals, _ = ip.parse_sheet(ip.read_xlsx(path), "2025-11")
    assert vals["company"] == "株式会社テスト" and vals["sga"][0][0] == "地代家賃"


@pytest.mark.parametrize("missing", ["C16", "C11"])
def test_sheet_without_saved_totals_is_refused(tmp_path, missing):
    rows = old_sheet()
    del rows[missing]
    with pytest.raises(ValueError, match="値が読めません"):
        ip.parse_sheet(ip.read_xlsx(make_xlsx(tmp_path / "x.xlsx", rows)), "2025-11")


def test_bad_rows_do_not_put_amounts_in_error_messages():
    d = json.loads(json.dumps(doc()))
    d["sga"].append(["山田さんの給与", 123456])
    with pytest.raises(ValueError) as e:
        ip.sanitize(d)
    assert "123456" not in str(e.value)


def test_sheet_month_from_file_name(tmp_path):
    assert ip.sheet_month(tmp_path / "202604_月次損益計算書.xlsx") == "2026-04"
    assert ip.sheet_month(tmp_path / "月次損益計算書.xlsx") is None
    assert ip.sheet_month(tmp_path / "202613_x.xlsx") is None


# ---------- 合言葉 ----------

def test_token_check():
    access = ip.access_doc(TOKEN, datetime(2026, 11, 28, tzinfo=JST))
    assert TOKEN not in json.dumps(access)                    # 合言葉そのものは置かない
    assert ip.token_ok(TOKEN, access)
    assert not ip.token_ok(TOKEN[:-1] + "x", access)
    assert not ip.token_ok(TOKEN, {})
    assert not ip.token_ok(TOKEN, None)
    assert not ip.token_ok("short", access)
    assert not ip.token_ok(TOKEN + "/../x", access)
    t = ip.new_token()
    assert ip.TOKEN_RE.match(t) and len(t) == 32 and t != ip.new_token()


def test_read_months_skips_broken_or_misnamed_objects():
    good = json.dumps(doc("2026-09")).encode()
    b = FakeBucket({"months/2026-09.json": good, "months/2026-08.json": good,          # 名前と中身が違う
                    "months/2026-07.json": b'{"v":1,"month":"2026-07","secret":1}', "months/note.txt": b"x",
                    ip.ACCESS_OBJECT: b"{}"})
    assert [d["month"] for d in ip.read_months(b)] == ["2026-09"]


def test_write_month_never_overwrites_unless_forced():
    b = FakeBucket()
    assert ip.write_month(b, doc())
    assert not ip.write_month(b, doc(sales=5000))
    assert json.loads(b.objects["months/2026-10.json"])["sales"] == 1000
    assert ip.write_month(b, doc(sales=5000), force=True)
    with pytest.raises(ValueError):
        ip.write_month(b, {**doc(), "detail": {}})


# ---------- 毎日のジョブのステップ ----------

def portal_deps(**kw):
    cfg = InvestorPortalConfig(enabled=True, bucket="test-bucket", start_month="2026-10", dividend_per_million=20000,
                               **kw)
    return make_deps(investor_portal=cfg, investor_report=InvestorReportConfig(enabled=False), dry_run=False)


def at(d):
    return datetime(d.year, d.month, d.day, 10, 5, tzinfo=JST)


def test_step_skips_when_disabled_before_the_10th_and_before_the_start_month():
    b = FakeBucket()
    d = make_deps()
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "skipped"
    d = portal_deps()
    assert ip.step(d, at(date(2026, 11, 9)), loader=lambda: sources(), bucket=b) == "not-yet"
    d = portal_deps()
    d = replace(d, settings=replace(d.settings, investor_portal=replace(d.settings.investor_portal, start_month="2026-11")))
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "before-start"
    assert not b.writes


def test_step_publishes_once_and_says_so_without_amounts_or_url():
    b, d = FakeBucket(), portal_deps()
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "published-now"
    saved = json.loads(b.objects["months/2026-10.json"])
    assert saved["source"] == "portal" and saved["dividend_per_million"] == 20000 and set(saved) == ip.DOC_KEYS
    text = d.notifier.posts[-1]["text"]
    assert "載せました" in text and "¥" not in text and "/r/" not in text and "<@" not in text
    loads = []
    assert ip.step(d, at(date(2026, 11, 11)), loader=lambda: loads.append(1) or sources(), bucket=b) == "nothing-to-do"
    assert not loads and len(b.writes) == 1                                # 載せた月は読み直さない・書き換えない


def test_step_waits_for_missing_data_and_notifies_only_when_pdf_is_off():
    b = FakeBucket()
    missing = lambda: sources(payroll=[pay("2026-10", 30000, status="計算済み")])   # noqa: E731
    d = portal_deps()
    assert ip.step(d, at(TODAY), loader=missing, bucket=b) == "waiting"
    assert not b.writes and len(d.notifier.posts) == 1 and "確定していません" in d.notifier.posts[0]["text"]
    assert "¥" not in d.notifier.posts[0]["text"]
    ip.step(d, at(date(2026, 11, 11)), loader=missing, bucket=b)
    assert len(d.notifier.posts) == 1                                      # 同じ理由は3日おき
    ip.step(d, at(date(2026, 11, 13)), loader=missing, bucket=b)
    assert len(d.notifier.posts) == 2
    # 月次 PDF が有効なら、同じ理由はそちらが知らせるので、ここでは知らせない
    d2 = portal_deps()
    d2 = replace(d2, settings=replace(d2.settings, investor_report=InvestorReportConfig(enabled=True, drive_folder_id="F")))
    assert ip.step(d2, at(TODAY), loader=missing, bucket=b) == "waiting"
    assert not d2.notifier.posts


def test_step_still_notifies_when_the_pdf_is_already_issued_or_has_no_folder():
    b = FakeBucket()
    missing = lambda: sources(payroll=[pay("2026-10", 30000, status="計算済み")])   # noqa: E731
    d = portal_deps()
    d = replace(d, settings=replace(d.settings, investor_report=InvestorReportConfig(enabled=True, drive_folder_id="F")))
    d.store.set_doc(ir.COLLECTION, "2026-10", {"status": "issued"})   # PDF のステップはもう何も言わない
    assert ip.step(d, at(TODAY), loader=missing, bucket=b) == "waiting" and len(d.notifier.posts) == 1
    d = portal_deps()
    d = replace(d, settings=replace(d.settings, investor_report=InvestorReportConfig(enabled=True, drive_folder_id="")))
    assert ip.step(d, at(TODAY), loader=missing, bucket=b) == "waiting" and len(d.notifier.posts) == 1


def test_step_never_writes_test_data_to_the_investor_bucket():
    b = FakeBucket()
    d = portal_deps()
    d = replace(d, settings=replace(d.settings, dry_run=True))
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "skipped-dry-run" and not b.writes


def with_portal(d, **kw):
    return replace(d, settings=replace(d.settings, investor_portal=replace(d.settings.investor_portal, **kw)))


def with_pdf(d):
    return replace(d, settings=replace(d.settings, investor_report=InvestorReportConfig(enabled=True, drive_folder_id="F")))


def test_manual_months_are_never_published_automatically():
    b, d = FakeBucket(), with_portal(portal_deps(), manual_months=("2026-10",))
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "nothing-to-do"
    assert not b.writes and not d.notifier.posts


def test_step_fills_in_earlier_missing_months_too():
    """前月より前で、まだ載せていない月（manual_months を除く）も載せる。載せた月は読み直さない。"""
    b, d = FakeBucket(), with_portal(portal_deps(), start_month="2026-09")
    src = lambda: sources(payroll=[pay("2026-10", 30000), pay("2026-10", 8000, "プロモーター"),   # noqa: E731
                                   pay("2026-09", 99999)])
    loads = []
    r = ip.step(d, at(TODAY), loader=lambda: loads.append(1) or src(), bucket=b)
    assert r == "waiting,published-now" and len(loads) == 1                  # 9月は伝票が無く待ち、10月は載る（Asana は1回だけ読む）
    assert b.writes == ["months/2026-10.json"]
    assert "2026年9月分をまだ載せられません" in d.notifier.posts[0]["text"]
    assert ip.months_between("2026-11", "2027-02") == ["2026-11", "2026-12", "2027-01", "2027-02"]


def test_with_the_pdf_on_only_months_whose_pdf_is_issued_with_the_same_totals_are_published():
    b, d = FakeBucket(), with_pdf(portal_deps())
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "waiting-pdf"   # PDF が未発行
    assert not b.writes and not d.notifier.posts
    st = ir.build(sources(), "2026-10", TODAY)
    d.store.set_doc(ir.COLLECTION, "2026-10", {"status": "issued", "totals": {**st.totals(), "sales": st.sales + 1}})
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "waiting"       # PDF と合計が違う
    assert not b.writes and "月次 PDF と合計が違います" in d.notifier.posts[-1]["text"]
    assert "¥" not in d.notifier.posts[-1]["text"]
    d.store.set_doc(ir.COLLECTION, "2026-10", {"status": "issued", "totals": st.totals()})
    assert ip.step(d, at(TODAY), loader=lambda: sources(), bucket=b) == "published-now"
    assert json.loads(b.objects["months/2026-10.json"])["operating"] == st.operating


def test_with_the_pdf_on_an_older_month_without_a_pdf_is_reported_not_left_silent():
    """PDF のステップは前月分しか扱わないので、それより前の月で PDF が無ければ、ここで知らせる（自動では載せない）。"""
    b, d = FakeBucket(), with_pdf(portal_deps())
    assert ip.step(d, at(date(2026, 12, 10)), loader=lambda: sources(), bucket=b) == "waiting"
    assert not b.writes
    text = d.notifier.posts[0]["text"]
    assert "2026年10月分" in text and "PDF が発行されていません" in text and "¥" not in text


def test_note_is_shown_only_for_portal_months(client):
    """レンタルを含めた注記は、ポータルのデータの月だけ（シートの月の数字にはレンタルが入っていないため）。"""
    r = client.get(f"/r/{TOKEN}/")
    assert 'd.source === "portal" && d.month >= n.from' in r.text


def test_daily_job_runs_the_portal_step_after_the_pdf_step():
    from barnull_sales.jobs import DAILY_STEPS

    names = [n for n, _ in DAILY_STEPS]
    assert names.index("investor_portal") == names.index("investor_report") + 1


# ---------- 画面（investor-portal） ----------

@pytest.fixture
def client(monkeypatch):
    from barnull_sales import app_investor as app_mod

    months = {f"months/{m}.json": json.dumps(doc(m, company="株式会社テスト</script><script>alert(1)</script>")).encode()
              for m in ("2026-09", "2026-10")}
    b = FakeBucket({**months, ip.ACCESS_OBJECT: json.dumps(ip.access_doc(TOKEN, datetime(2026, 11, 28))).encode()})
    monkeypatch.setattr(app_mod, "_bucket", b)
    monkeypatch.setattr(app_mod, "_cache", {"access": (0.0, None), "months": (0.0, None)})
    c = TestClient(app_mod.app)
    c.bucket = b
    return c


def test_page_opens_only_with_the_right_token(client):
    r = client.get(f"/r/{TOKEN}/")
    assert r.status_code == 200 and "月次損益計算書" in r.text
    assert "2026-09" in r.text and "2026-10" in r.text
    h = r.headers
    assert "noindex" in h["x-robots-tag"] and h["referrer-policy"] == "no-referrer" and h["cache-control"] == "no-store"
    assert "default-src 'none'" in h["content-security-policy"] and "frame-ancestors 'none'" in h["content-security-policy"]
    nonce = h["content-security-policy"].split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in r.text and "{{" not in r.text
    assert "http://" not in r.text and "https://" not in r.text            # 外部のものを読まない（URL を渡さない）


@pytest.mark.parametrize("path", [
    f"/r/{TOKEN[:-1]}x/", "/r/", "/r", "/", "/index.html", "/months/2026-10.json", "/config/access.json",
    f"/r/{TOKEN}/../", f"/r/{TOKEN}/api", "/r/" + "A" * 32 + "/", "/docs", "/openapi.json",
])
def test_wrong_or_missing_token_looks_like_nothing_is_there(client, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}
    assert "月次損益計算書" not in r.text and "noindex" in r.headers["x-robots-tag"]


def test_other_methods_are_refused(client):
    for m in ("post", "put", "delete", "patch"):
        assert getattr(client, m)(f"/r/{TOKEN}/").status_code == 404


def test_no_slash_redirects_only_with_the_right_token(client):
    r = client.get(f"/r/{TOKEN}", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == f"/r/{TOKEN}/"
    assert client.get(f"/r/{TOKEN[:-1]}x", follow_redirects=False).status_code == 404


def test_embedded_data_is_text_and_only_allowed_fields(client):
    r = client.get(f"/r/{TOKEN}/")
    assert "</script><script>alert(1)" not in r.text                         # データは HTML として入らない
    raw = r.text.split('<script type="application/json" id="data">')[1].split("</script>")[0]
    data = json.loads(raw)
    assert set(data) == {"months", "version", "notes"}
    assert data["notes"] == [{"from": "2026-10", "text": "2026年10月分から、レンタルスペースの収益を売上高に含めています。"}]
    for m in data["months"]:
        assert set(m) == ip.DOC_KEYS
    assert TOKEN not in r.text                                               # 合言葉をページに書かない


def test_health_does_not_touch_the_data(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True and client.bucket.reads == 0


def test_wrong_tokens_do_not_hammer_the_bucket(client):
    for i in range(20):
        client.get(f"/r/{'Z' * 31}{i % 10}/")
    assert client.bucket.reads <= 1                                          # 合言葉の設定は覚えておく


def test_bucket_failures_are_remembered_and_not_retried_every_request(client, monkeypatch):
    from barnull_sales import app_investor as app_mod

    calls = []

    def broken(_):
        calls.append(1)
        raise RuntimeError("503")

    monkeypatch.setattr(ip, "read_months", broken)
    for _ in range(5):
        r = client.get(f"/r/{TOKEN}/")
        assert r.status_code == 503 and "月次損益計算書" in r.text and "2026-10" not in r.text
    assert len(calls) == 1                                                   # 1分は問い合わせない
    assert app_mod.FAIL_CACHE_SEC <= 60 and app_mod.CACHE_SEC >= 3600


def test_failed_refresh_keeps_showing_the_last_good_data(client, monkeypatch):
    from barnull_sales import app_investor as app_mod

    assert client.get(f"/r/{TOKEN}/").status_code == 200
    at, value = app_mod._cache["months"]
    app_mod._cache["months"] = (at - app_mod.CACHE_SEC - 1, value)          # 6時間たった
    monkeypatch.setattr(ip, "read_months", lambda _: (_ for _ in ()).throw(RuntimeError("503")))
    r = client.get(f"/r/{TOKEN}/")
    assert r.status_code == 200 and "2026-10" in r.text


def test_failed_token_refresh_never_keeps_the_old_token(client, monkeypatch):
    """合言葉を作り直したあと、バケットを読めなくても、古い URL は見られ続けない（404 になる）。"""
    from barnull_sales import app_investor as app_mod

    assert client.get(f"/r/{TOKEN}/").status_code == 200
    at, value = app_mod._cache["access"]
    app_mod._cache["access"] = (at - app_mod.ACCESS_CACHE_SEC - 1, value)
    client.bucket.get = lambda obj: (_ for _ in ()).throw(RuntimeError("503"))
    assert client.get(f"/r/{TOKEN}/").status_code == 404


def test_bucket_put_without_delete_permission_treats_403_on_existing_object_as_exists(monkeypatch):
    import httpx

    from barnull_sales import http

    existing = {"months/2026-10.json"}

    def fake(api, method, url, **kw):
        if method == "POST":
            return httpx.Response(403, text="denied")
        name = url.rsplit("/o/", 1)[1].replace("%2F", "/")
        return httpx.Response(200 if name in existing else 404, content=b"{}")

    monkeypatch.setattr(http, "request", fake)
    b = ip.Bucket("test-bucket", lambda: "t")
    assert b.put("months/2026-10.json", b"{}", only_new=True) is False
    with pytest.raises(http.ExternalAPIError):
        b.put("months/2026-11.json", b"{}", only_new=True)


def test_page_when_nothing_is_published_yet(client):
    client.bucket.objects = {ip.ACCESS_OBJECT: client.bucket.objects[ip.ACCESS_OBJECT]}
    r = client.get(f"/r/{TOKEN}/")
    assert r.status_code == 200 and '"months": []' in r.text
