"""過去実績（出資者向けの月次損益計算書 xlsx → Asana「Bar null 過去実績」）。

システムで記録を始める前（2025-11〜）の月を、ポータルで見られるようにするための写し。資料の1行を1タスクにする。
「SPICE DRINK by//nu」は別の店（requirements.md の Square の店舗。必ず除外）なので、その行は「店舗」に店の名前を入れて写す。
ポータルは店舗が空の行（Bar null）だけを数え、資料の営業利益から SPICE の分を引いた値と突き合わせる（2026-11-28 本人回答。decisions.md）。
いまの台帳（伝票・仕入・備品消耗品・固定費・給与）には書かない（二重に数えない・給与や出資者 PDF の計算を変えない）。
契約は docs/profit/contract.md §3d。xlsx は標準ライブラリだけで読む（Excel が保存した式の結果の値を使う）。
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

KINDS = ("売上高", "売上原価", "販管費", "合計", "配当")
SPICE_STORE = "SPICE DRINK by//nu"   # 別の店。この店舗の行は Bar null に数えない
STATUSES = ("有効", "対象外")
SOURCE_MARK = "写し元: 月次損益計算書"

# 資料の科目名（空白・全角半角をそろえたもの）→ (行コード, 区分)。知らない科目は取り込まずに止める（黙って落とさない）
ITEMS = {
    "売上高(Barnull)": ("sales_null", "売上高"),
    "売上高(SPICEDRINKby//nu)": ("sales_spice", "売上高"),
    "売上高合計": ("sales_total", "合計"),
    "売上原価(Barnull)": ("cogs_null", "売上原価"),
    "売上原価(SPICEDRINKby//nu)": ("cogs_spice", "売上原価"),
    "売上原価合計": ("cogs_total", "合計"),
    "売上総利益": ("gross", "合計"),
    "地代家賃": ("rent", "販管費"),
    "水道光熱費": ("utility", "販管費"),
    "人件費(店長)": ("labor_owner", "販管費"),
    "人件費(バイト)": ("labor_staff", "販管費"),
    "広告宣伝費": ("ad", "販管費"),
    "リース費": ("lease", "販管費"),
    "カラオケ費": ("karaoke", "販管費"),
    "備品・消耗品費": ("supplies", "販管費"),
    "決済手数料": ("fee", "販管費"),
    "ゴミ回収費": ("garbage", "販管費"),
    "通信費": ("comm", "販管費"),
    "販管費合計": ("sga_total", "合計"),
    "販管費計": ("sga_total", "合計"),
    "その他": ("other", "販管費"),
    "営業利益": ("operating", "合計"),
    "配当金(出資百万円あたり)": ("dividend", "配当"),
}
STORE_OF = {"sales_spice": SPICE_STORE, "cogs_spice": SPICE_STORE}   # 行コード → 店舗（空 ＝ Bar null）
_SECTIONS = {"売上高", "売上原価", "売上総利益", "販売費及び一般管理費", "営業利益", "配当金(出資百万円あたり)"}


def norm(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


# ---------- xlsx（標準ライブラリで読む） ----------

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _text(node) -> str:
    """文字列の要素（si・is）の文字だけ。ふりがな（rPh）は読まない（日本語の Excel はふりがなを付けて保存することがある）"""
    return "".join(t.text or "" for t in [*node.findall("m:t", _NS), *node.findall("m:r/m:t", _NS)])


def read_sheet(path: Path) -> dict[str, object]:
    """最初のシートのセル → 値（{"C5": 1000.0, "A5": "売上高"}）。式のセルは Excel が保存した結果の値。結果が無い式は "=式" の文字列"""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        first = wb.find("m:sheets/m:sheet", _NS)
        if first is None:
            raise ValueError(f"{path.name}: シートがありません")
        rid = first.get(f"{{{_NS['r']}}}id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = next(r.get("Target") for r in rels.findall("pr:Relationship", _NS) if r.get("Id") == rid)
        sheet = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append(_text(si))
        cells: dict[str, object] = {}
        for c in ET.fromstring(z.read(sheet)).iter(f"{{{_NS['m']}}}c"):
            ref, t = c.get("r"), c.get("t")
            if not ref:   # 位置の無いセル（Excel は必ず付ける）は読まない
                continue
            v, f = c.find("m:v", _NS), c.find("m:f", _NS)
            if t == "inlineStr":
                is_ = c.find("m:is", _NS)
                val: object = _text(is_) if is_ is not None else ""
            elif v is None or v.text is None:
                if f is None:
                    continue
                val = "=" + (f.text or "")
            elif t == "s":
                val = shared[int(v.text)]
            elif t in ("str", "e", "d"):
                val = v.text
            elif t == "b":
                val = v.text == "1"
            else:
                val = float(v.text)
            if isinstance(val, str) and not val.strip():   # 空の文字は空のセルと同じ
                continue
            cells[ref] = val
        return cells


# ---------- 資料 → 記録 ----------

_ERA = {"令和": 2018, "平成": 1988}


def parse_period(text: str) -> tuple[str, str] | None:
    """「（期間：令和7年11月20日～令和7年11月30日）」→ ("2025-11-20", "2025-11-30")"""
    t = unicodedata.normalize("NFKC", text or "")
    got = re.findall(r"(令和|平成)(\d+|元)年(\d+)月(\d+)日", t)
    if len(got) != 2:
        return None
    out = []
    for era, y, m, d in got:
        out.append(f"{_ERA[era] + (1 if y == '元' else int(y)):04d}-{int(m):02d}-{int(d):02d}")
    return out[0], out[1]


def _num(v) -> float | int:
    x = round(float(v), 3)   # Asana の欄（金額（資料））の小数3桁にそろえる（取り込み直しで毎回「更新」にならないように）
    return int(x) if x.is_integer() else x


@dataclass
class Statement:
    month: str
    source: str
    period: tuple[str, str] | None
    rows: list[dict] = field(default_factory=list)   # {code, item, kind, amount, order}

    def get(self, code: str):
        return next((r["amount"] for r in self.rows if r["code"] == code), None)


def parse_statement(path: Path) -> Statement:
    """月次損益計算書の xlsx を読む。月はファイル名の頭（YYYYMM）。期間の月と合わなければ止める"""
    m = re.match(r"(\d{4})(\d{2})", path.name)
    if not m:
        raise ValueError(f"{path.name}: ファイル名の頭に年月（YYYYMM）がありません")
    month = f"{m[1]}-{m[2]}"
    cells = read_sheet(path)
    period = next((parse_period(str(v)) for k, v in cells.items() if isinstance(v, str) and "期間" in v), None)
    if period and (period[0][:7] != month or period[1][:7] != month):
        raise ValueError(f"{path.name}: ファイル名の月 {month} と期間 {period[0]}〜{period[1]} が合いません")
    st = Statement(month=month, source=path.name, period=period)
    max_row = max((int(re.sub(r"\D", "", k)) for k in cells), default=0)
    started, seen = False, set()
    for r in range(1, max_row + 1):
        a, b, c = cells.get(f"A{r}"), cells.get(f"B{r}"), cells.get(f"C{r}")
        if norm(str(a or "")) == "勘定科目":
            started = True
            continue
        if not started or (a is None and b is None):
            continue
        if a is not None and norm(str(a)) not in {norm(s) for s in _SECTIONS}:
            raise ValueError(f"{path.name}: 知らない区分「{a}」（{r}行目）")
        label = str(b if b is not None else a)
        key = norm(label)
        if key not in ITEMS:
            raise ValueError(f"{path.name}: 知らない科目「{label}」（{r}行目）。hist.py の ITEMS に足してください")
        if not isinstance(c, (int, float)) or isinstance(c, bool):
            raise ValueError(f"{path.name}: 「{label}」の金額が読めません（{c!r}。Excel で開いて保存し直すと式の結果が入ります）")
        code, kind = ITEMS[key]
        if code in seen:
            raise ValueError(f"{path.name}: 「{label}」が2回あります")
        seen.add(code)
        st.rows.append({"code": code, "item": label.strip(), "kind": kind, "amount": _num(c), "order": len(st.rows) + 1})
    if not st.rows:
        raise ValueError(f"{path.name}: 科目の行がありません")
    return st


def check(st: Statement) -> list[str]:
    """合計の行が内訳の足し算と合うか。合わないものを文で返す（小数の誤差 0.01 円未満は合っているとする）"""
    g = st.get
    parts = lambda kind: [r["amount"] for r in st.rows if r["kind"] == kind]   # noqa: E731
    sales = g("sales_total") if g("sales_total") is not None else sum(parts("売上高"))
    cogs = g("cogs_total") if g("cogs_total") is not None else sum(parts("売上原価"))
    want = {"sales_total": sum(parts("売上高")), "cogs_total": sum(parts("売上原価")), "gross": sales - cogs,
            "sga_total": sum(parts("販管費"))}
    if g("gross") is not None and g("sga_total") is not None:
        want["operating"] = g("gross") - g("sga_total")
    out = []
    for code, w in want.items():
        have = g(code)
        if have is not None and abs(have - w) >= 0.01:
            name = next(r["item"] for r in st.rows if r["code"] == code)
            out.append(f"{st.month} {name}: 資料 {have:,} / 内訳の計算 {w:,}")
    for code in ("gross", "operating"):
        if g(code) is None:
            out.append(f"{st.month} {code} の行がありません")
    return out


def records(st: Statement) -> list[dict]:
    period = f"{st.period[0]}〜{st.period[1]}" if st.period else ""
    return [{"record_id": f"H-{st.month.replace('-', '')}-{r['code']}", "name": f"{st.month} {r['item']}",
             "month": st.month, "item": r["item"], "kind": r["kind"], "amount": r["amount"], "period": period,
             "source": st.source, "order": r["order"], "status": "有効", "store": STORE_OF.get(r["code"], ""),
             "notes": f"{SOURCE_MARK}（{st.source}）"} for r in st.rows]


# ---------- Asana に合わせる（冪等） ----------

@dataclass
class SyncStats:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    excluded: int = 0


_COMPARE = ("name", "month", "item", "kind", "amount", "period", "source", "order", "status", "store")
VALUE_KEYS = ("record_id", "month", "item", "kind", "amount", "period", "source", "order", "status", "store")


def _same(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(a - b) < 1e-6
    return ("" if a is None else a) == ("" if b is None else b)


def sync(tracker, recs: list[dict], *, dry_run: bool = False, log_fn=print) -> SyncStats:
    """過去実績ID で突き合わせて作る・直す。今回取り込んだ月にあって資料から消えた行（写し元の印があるもの）は「対象外」にする。
    取り込まなかった月・手入力のタスクには触らない"""
    st = SyncStats()
    have = {t.get("record_id"): t for t in tracker.list_tasks() if t.get("record_id")}
    want = {r["record_id"] for r in recs}
    months = {r["month"] for r in recs}
    for r in recs:
        cur = have.get(r["record_id"])
        if cur and all(_same(cur.get(k), r.get(k)) for k in _COMPARE) and cur.get("section") == "過去実績":
            st.unchanged += 1
            continue
        log_fn(f"{'[dry-run] ' if dry_run else ''}{'更新' if cur else '作成'}: {r['record_id']} {r['name']}")
        if not dry_run:
            tracker.upsert(cur["gid"] if cur else None, r["name"], {k: r[k] for k in VALUE_KEYS}, r["notes"], "過去実績")
        if cur:
            st.updated += 1
        else:
            st.created += 1
    for rid, cur in have.items():
        if (rid in want or cur.get("month") not in months or SOURCE_MARK not in (cur.get("notes") or "")
                or cur.get("status") == "対象外"):
            continue
        log_fn(f"{'[dry-run] ' if dry_run else ''}対象外: {rid} {cur.get('name')}（資料から消えた）")
        if not dry_run:
            tracker.upsert(cur["gid"], cur.get("name", ""), {"status": "対象外"}, None, "対象外")
        st.excluded += 1
    return st


def load_dir(folder: Path) -> tuple[list[Statement], list[str]]:
    """フォルダの *.xlsx をすべて読む（月の順）。同じ月が2つあれば止める"""
    stmts = [parse_statement(p) for p in sorted(folder.glob("*.xlsx")) if not p.name.startswith("~$")]
    months = [s.month for s in stmts]
    dup = sorted({m for m in months if months.count(m) > 1})
    if dup:
        raise ValueError(f"同じ月の資料が2つあります: {', '.join(dup)}")
    problems = [p for s in stmts for p in check(s)]
    return sorted(stmts, key=lambda s: s.month), problems
