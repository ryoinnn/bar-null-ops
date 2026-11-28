"""Asana: 過去実績（1タスク = 1か月 × 資料の1行）。プロジェクト「Bar null 過去実績」（非公開）。

ID は asana_ids.json の "hist" に保存する（`barnull-sales hist-setup --env test|prod`）。契約は docs/profit/contract.md §3d。
"""

from __future__ import annotations

import json
from pathlib import Path

from .asana import AsanaAPI
from .hist import KINDS, STATUSES

SECTIONS = ("過去実績", "対象外")
PROJECT_NAME = "Bar null 過去実績"
# key: (表示名, 種類, enum の選択肢 or 数値の小数の桁)
FIELDS = {
    "record_id": ("過去実績ID", "text", None),
    "month": ("対象月", "text", None),
    "item": ("科目", "text", None),
    "kind": ("過去実績区分", "enum", KINDS),
    "amount": ("金額（資料）", "number", 3),     # 決済手数料（売上×2.5%）などの小数をそのまま持つ
    "period": ("資料の期間", "text", None),
    "source": ("出典", "text", None),
    "order": ("並び順", "number", 0),
    "status": ("過去実績ステータス", "enum", STATUSES),
    "store": ("店舗", "text", None),
}
_OPT = "name,notes,memberships.project.gid,memberships.section.gid,custom_fields.gid,custom_fields.name," \
       "custom_fields.resource_subtype,custom_fields.type,custom_fields.text_value,custom_fields.number_value," \
       "custom_fields.enum_value.name"


def _value(c: dict):
    t = c.get("resource_subtype") or c.get("type")
    if t == "enum":
        return (c.get("enum_value") or {}).get("name")
    if t == "number":
        n = c.get("number_value")
        return int(n) if isinstance(n, float) and n.is_integer() else n
    return c.get("text_value") or ""


def setup(api: AsanaAPI, *, workspace: str, team_name: str, env: str, ids_path: Path, dry_run: bool) -> dict:
    """プロジェクト・セクション・カスタムフィールドを冪等に作る（非公開）。同名・同種の欄が既にあれば使う（対象月・店舗など）。
    数値の欄は、既にある欄の小数の桁が足りなければ止める（金額の小数が切れるため）"""
    ids = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.exists() else {}
    hx = ids.setdefault("hist", {})
    fields = hx.setdefault("custom_fields", {})

    def act(desc: str, fn):
        print(("[dry-run] " if dry_run else "") + desc)
        return None if dry_run else fn()

    teams = api.list(f"/organizations/{workspace}/teams", {"opt_fields": "name"})
    team = next((t["gid"] for t in teams if t["name"] == team_name), None)
    if not team:
        raise SystemExit(f"チーム「{team_name}」が見つかりません")
    existing = {f["name"]: f for f in api.list(f"/workspaces/{workspace}/custom_fields",
                                                {"opt_fields": "name,resource_subtype,precision,enum_options.name"})}
    for key, (name, kind, opt) in FIELDS.items():
        if key in fields:
            continue
        ex = existing.get(name)
        if ex and ex.get("resource_subtype") == kind:
            if kind == "enum":
                options = {o["name"]: o["gid"] for o in ex.get("enum_options") or []}
                for o in opt:
                    if o not in options:
                        made = act(f"選択肢を追加: {name} に「{o}」", lambda g=ex["gid"], o=o: api.call(
                            "POST", f"/custom_fields/{g}/enum_options", {"name": o}))
                        if made:
                            options[o] = made["gid"]
                fields[key] = {"gid": ex["gid"], "options": options}
            else:
                if kind == "number" and (ex.get("precision") or 0) < opt:
                    raise SystemExit(f"既にある欄「{name}」の小数の桁（{ex.get('precision')}）が足りません")
                fields[key] = ex["gid"]
            print(f"既にある欄を使う: {name}")
            continue
        if ex:
            raise SystemExit(f"同じ名前の欄「{name}」が別の種類（{ex.get('resource_subtype')}）で既にあります")
        data: dict = {"workspace": workspace, "name": name, "resource_subtype": kind}
        if kind == "enum":
            data["enum_options"] = [{"name": o} for o in opt]
        elif kind == "number":
            data["precision"] = opt
        made = act(f"カスタムフィールドを作成: {name}（{kind}）", lambda d=data: api.call(
            "POST", "/custom_fields", d, params={"opt_fields": "gid,enum_options.name,enum_options.gid"}))
        if made:
            fields[key] = ({"gid": made["gid"], "options": {o["name"]: o["gid"] for o in made["enum_options"]}}
                           if kind == "enum" else made["gid"])

    env_ids = hx.setdefault(env, {})
    name = PROJECT_NAME + ("［テスト］" if env == "test" else "")
    if "project" not in env_ids:
        p = act(f"プロジェクトを作成: {name}（非公開）", lambda: api.call(
            "POST", "/projects", {"name": name, "team": team, "workspace": workspace, "privacy_setting": "private",
                                  "default_view": "list"}))
        if p:
            env_ids["project"] = p["gid"]
    project = env_ids.get("project")
    if project:
        attached = {s["custom_field"]["gid"] for s in api.list(f"/projects/{project}/custom_field_settings",
                                                                {"opt_fields": "custom_field.gid"})}
        for key, (fname, _, _) in FIELDS.items():
            f = fields.get(key)
            gid = f["gid"] if isinstance(f, dict) else f
            if gid and gid not in attached:
                act(f"欄をプロジェクトに追加: {fname}", lambda g=gid: api.call(
                    "POST", f"/projects/{project}/addCustomFieldSetting", {"custom_field": g}))
        secs = env_ids.setdefault("sections", {})
        have = {s["name"]: s["gid"] for s in api.list(f"/projects/{project}/sections", {"opt_fields": "name"})}
        for sname in SECTIONS:
            if sname in secs:
                continue
            if sname in have:
                secs[sname] = have[sname]
                continue
            s = act(f"セクションを作成: {sname}", lambda n=sname: api.call(
                "POST", f"/projects/{project}/sections", {"name": n}))
            if s:
                secs[sname] = s["gid"]
    if not dry_run:
        # 他のセッションが同時に asana_ids.json を書くことがあるので、書く直前に読み直して hist だけ差し替える
        cur = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.exists() else {}
        cur["hist"] = hx
        ids_path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        print("保存:", ids_path)
    return ids


class AsanaHistTracker:
    """values は {欄の key: 値}（enum は選択肢の名前、None は空）。"""

    def __init__(self, token: str, ids: dict, env: str) -> None:
        self.api = AsanaAPI(token)
        p = ids["hist"]
        self.fields = p["custom_fields"]
        self.project = p[env]["project"]
        self.sections = p[env]["sections"]

    def _gid(self, key: str) -> str:
        f = self.fields[key]
        return f["gid"] if isinstance(f, dict) else f

    def _encode(self, values: dict) -> dict:
        out = {}
        for key, v in values.items():
            f = self.fields.get(key)
            if f is None:
                continue
            kind = FIELDS[key][1]
            if kind == "enum":
                out[f["gid"]] = f["options"].get(v) if v else None
            elif kind == "text":
                out[f] = v or ""
            else:
                out[f] = v
        return out

    def list_tasks(self) -> list[dict]:
        by_gid = {self._gid(k): k for k in self.fields}
        sec_by_gid = {g: n for n, g in self.sections.items()}
        out = []
        for t in self.api.list("/tasks", {"project": self.project, "opt_fields": _OPT}):
            section = next((sec_by_gid.get((m.get("section") or {}).get("gid")) for m in t.get("memberships") or []
                            if (m.get("project") or {}).get("gid") == self.project), None)
            d = {"gid": t["gid"], "name": t.get("name", ""), "notes": t.get("notes", ""), "section": section}
            for c in t.get("custom_fields") or []:
                key = by_gid.get(c.get("gid"))
                if key:
                    d[key] = _value(c)
            out.append(d)
        return out

    def upsert(self, gid, name, values, notes, section):
        data: dict = {"name": name, "custom_fields": self._encode(values)}
        if notes is not None:
            data["notes"] = notes
        if gid:
            self.api.call("PUT", f"/tasks/{gid}", data)
            self.api.call("POST", f"/sections/{self.sections[section]}/addTask", {"task": gid}, idempotent=True)
            return gid
        task = self.api.call("POST", "/tasks", {
            **data, "projects": [self.project],
            "memberships": [{"project": self.project, "section": self.sections[section]}]},
            params={"opt_fields": "gid"})
        return task["gid"]
