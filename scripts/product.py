#!/usr/bin/env python3
"""Product plan, independent B/C artifacts and approved acceptance contracts."""
import argparse
import fcntl
import hashlib
from html import escape, unescape
from html.parser import HTMLParser
import importlib.util
import math
import stat
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import timeline

from wf_common import (ERRORS, TEMPLATES, atomic_write_json, atomic_write_text, read_json,
                       STAGES, utc_timestamp)

HOLDS = ("design_blocked", "review_required")
LABEL = dict(todo="已计划", running="开发中", passed="待验收", blocked="开发受阻",
             blocked_env="环境受阻", disabled="已停用", design_blocked="设计受阻",
             review_required="待你决策")
STATES = ("待确认", "未实现", "部分实现", "待验证", "已实现", "明确不做")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SPEC = ("id", "title", "acceptance", "blackbox_entrypoint", "verify_cmd", "requires_target",
        "allowed_paths", "depends_on", "allow_empty_commit", "allow_full_repo")


def text_fields(row, *fields):
    for key in fields:
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError("产品设计缺少有效文本 " + key)


def rows(plan):
    for scene in plan["scenes"]:
        for case in scene["cases"]:
            yield scene, case


FILE_MODES = ("drop", "mention", "tab")
CHROME = ("browser", "desktop", "mobile", "handheld", "terminal", "ide")
FAULTS = ("normal", "delay", "disconnect", "split", "merge", "timeout")
ACTIONS = ("detail", "approve", "reject", "toggle", "delete")
COMMON = dict(title=str, chrome=CHROME, address=str)
EDITOR = dict(code="raw", suggestion=str, files=list)
STAGE_FIELDS = {
    "choice": {}, **dict.fromkeys(FILE_MODES, EDITOR), "code": EDITOR,
    "form": dict(fields=list, submit=str),
    "terminal": dict(prompt=str, logs="lines"),
    "screen": dict(elements=list, keys="names", screen=str),
    "table": dict(columns="names", rows=list, filter=str, actions=list),
    "flow": dict(nodes="names", requests="names", faults=list),
    "chat": dict(assistant=str, greeting=str),
    "workbench": dict(layout=("horizontal", "vertical"), panels=list),
}
RESPONSES = {
    "terminal": dict(output="lines", exit_code=int),
    "screen": dict(screen=str, popup=str),
    "chat": dict(reply=str, tool=dict),
    "flow": dict(steps="lines"),
}
TRIGGERS = {
    "form": dict(trigger=("valid", "invalid"), match="state"),
    "terminal": dict(command=str),
    "table": dict(trigger=(*ACTIONS, "select"), row=str),
    "flow": dict(input=str, fault=FAULTS),
    "chat": dict(input=str),
    "code": dict(input=str, trigger=("accept", "reject", "tab")),
}


def check_fields(obj, path, rules, required=()):
    """Only explicitly checked fields may be embedded wholesale in C."""
    if not isinstance(obj, dict):
        raise ValueError(path + " 必须是对象")
    for key in required:
        if key not in obj:
            raise ValueError(path + " 缺少 " + key)
    for key, value in obj.items():
        loc = path + "." + key
        if key not in rules:
            raise ValueError(loc + " 未知字段")
        rule = rules[key]
        if rule in ("state", "labels"):
            if not isinstance(value, dict):
                raise ValueError(loc + " 必须是对象")
            for name, item in value.items():
                if (not name.strip() or name in ("__proto__", "comparison", "evidence", "bind", "task")
                        or type(item) not in (str, int, float, bool)
                        or isinstance(item, float) and not math.isfinite(item)
                        or rule == "labels" and (not isinstance(item, str) or not item.strip())):
                    raise ValueError(loc + " 键名或值无效 " + name)
            continue
        if rule in ("names", "lines"):
            items = [value] if rule == "lines" and isinstance(value, str) else value
            if (not isinstance(items, list) or not items
                    or any(not isinstance(x, str) or not x.strip() for x in items)
                    or rule == "names" and len(items) != len(set(items))):
                raise ValueError(loc + " 需要非空文本列表，名称不可重复")
        elif isinstance(rule, tuple):
            if value not in rule:
                raise ValueError(loc + " 取值应为 " + "/".join(rule))
        elif rule == "raw":
            if not isinstance(value, str):
                raise ValueError(loc + " 必须是字符串")
        elif type(value) is not rule or rule in (str, list) and not (value.strip() if rule is str else value):
            raise ValueError(loc + " 需要有效的 " + rule.__name__)


def validate_stage(kind, stage, path, panel=False):
    if not isinstance(kind, str) or kind not in STAGE_FIELDS:
        raise ValueError(path + " 未知交互方式")
    rules = {**COMMON, **STAGE_FIELDS[kind]}
    if panel:
        if kind == "workbench":
            raise ValueError(path + " 不支持嵌套工作台")
        rules.update(interaction=str, id=str)
    check_fields(stage, path, rules, ["panels"] if kind == "workbench" else [])
    panels = stage.get("panels", [])
    if panels and not 2 <= len(panels) <= 3:
        raise ValueError(path + ".panels 需要 2~3 个面板")
    for i, child in enumerate(panels):
        validate_stage(child.get("interaction") if isinstance(child, dict) else None, child,
                       f"{path}.panels[{i}]", True)
    for i, field in enumerate(stage.get("fields", [])):
        loc = f"{path}.fields[{i}]"
        check_fields(field, loc, dict(name=str, label=str, required=bool, placeholder=str,
                     type=("text", "email", "number", "select", "checkbox", "switch", "textarea"),
                     options="names", value=(bool if isinstance(field, dict) and
                     field.get("type") in ("checkbox", "switch") else "raw")), ["name"])
        if ((field.get("type") == "select") != ("options" in field)
                or "options" in field and field.get("value") and field["value"] not in field["options"]):
            raise ValueError(loc + " 仅 select 需要 options，初值须在选项中")
    for i, el in enumerate(stage.get("elements", [])):
        loc = f"{path}.elements[{i}]"
        if isinstance(el, str) and el.strip():
            continue
        check_fields(el, loc, dict(label=str, trigger=str, type=("button", "card", "text", "hotspot"),
                                    x=int, y=int), ["label"])
        if ("x" in el) != ("y" in el) or any(not 0 <= el.get(k, 0) <= 100 for k in ("x", "y")):
            raise ValueError(loc + " x/y 需成对提供 0~100 的百分比")
    for i, file in enumerate(stage.get("files", [])):
        loc = f"{path}.files[{i}]"
        check_fields(file, loc, dict(name=str, code="raw", suggestion=str, diff=dict), ["name"])
        if "diff" in file:
            diff = file["diff"]
            check_fields(diff, loc + ".diff", dict(before=str, after="raw"), ["before", "after"])
            if diff["before"] not in file.get("code", stage.get("code", "")):
                raise ValueError(loc + ".diff.before 不在代码中")
    for key in ("fields", "files", "panels"):
        names = [x.get("id", x.get("name")) for x in stage.get(key, [])]
        names = [x for x in names if x is not None]
        if len(names) != len(set(names)):
            raise ValueError(path + "." + key + " 名称重复")
    if "nodes" in stage and len(stage["nodes"]) < 2:
        raise ValueError(path + ".nodes 至少两个节点")
    for key, allowed in (("faults", FAULTS), ("actions", ACTIONS)):
        values = stage.get(key, [])
        if any(x not in allowed for x in values) or len(set(values)) != len(values):
            raise ValueError(path + "." + key + " 未知或重复选项")
    if kind == "table":
        cols = stage.get("columns", ["名称", "状态"])
        if stage.get("filter", cols[-1]) not in cols:
            raise ValueError(path + ".filter 必须为列名")
        for i, row in enumerate(stage.get("rows", [])):
            check_fields({"row": row}, f"{path}.rows[{i}]", dict(row="state"))
            if set(row) != set(cols):
                raise ValueError(path + ".rows 行字段须与 columns 一致")


def scene_panels(scene):
    stage = scene.get("stage", {})
    return stage.get("panels", [dict(stage, interaction=scene.get("interaction", "choice"))])


def validate_demo(demo, scene, path):
    if not isinstance(demo, dict):
        raise ValueError(path + " 必须是对象")
    panels = scene_panels(scene)
    if "panel" in demo:
        panels = [p for p in panels if p.get("id") == demo["panel"]]
        if not panels:
            raise ValueError(path + ".panel 引用不存在的面板")
    # An unscoped workbench case must fit at least one complete panel contract.
    errors = []
    for panel in panels:
        try:
            validate_panel_demo(demo, panel, path)
            return
        except ValueError as exc:
            errors.append(str(exc))
    raise ValueError(" / ".join(errors))


def validate_panel_demo(demo, panel, path):
    kind = panel["interaction"]
    current = demo.get("current")
    response = dict(receipt=str, state_patch="state", **RESPONSES.get(kind, {}))
    triggers = TRIGGERS.get(kind, {"trigger": str})
    check_fields(demo, path, dict(response, **triggers, panel=str,
                                  current=str if isinstance(current, str) else dict))
    if isinstance(current, dict):
        if not current:
            raise ValueError(path + ".current 缺少响应")
        check_fields(current, path + ".current", response)
    for obj, loc in ((demo, path), (current, path + ".current")):
        if isinstance(obj, dict) and "tool" in obj:
            check_fields(obj["tool"], loc + ".tool", dict(name=str, steps="lines",
                         approval=bool), ["name"])
    if kind == "form" and "match" in demo:
        fields = {f["name"]: f for f in panel.get("fields", [{"name": "name"}])}
        for name, value in demo["match"].items():
            field = fields.get(name)
            if not field:
                raise ValueError(path + ".match 未知字段 " + name)
            expected = bool if field.get("type") in ("checkbox", "switch") else str
            if type(value) is not expected or "options" in field and value and value not in field["options"]:
                raise ValueError(path + ".match 无效字段值 " + name)
    if kind == "flow" and demo.get("fault", "normal") not in ("normal", *panel.get("faults", FAULTS)):
        raise ValueError(path + ".fault 未启用")
    if kind == "table" and demo.get("trigger", "select") not in ("select", *panel.get("actions", ACTIONS)):
        raise ValueError(path + ".trigger 未启用")
    if kind == "code" and "input" in demo:
        if demo["input"] not in [f["name"] for f in panel.get("files", [{"name": "main.js"}])]:
            raise ValueError(path + ".input 未知文件")


def validate(plan, prd):
    if not isinstance(plan, dict) or type(plan.get("schema")) is not int or plan["schema"] != 1:
        raise ValueError("产品设计 schema 应为 1")
    text_fields(plan, "title", "version", "goal")
    if not ID.fullmatch(plan["version"]):
        raise ValueError("产品设计版本号无效")
    check_fields(plan.get("environment", {}), "environment",
                 dict(COMMON, initial_state="state", state_labels="labels"))
    tasks = {t["id"] for t in prd["tasks"]}
    ids, scenes = set(), set()
    if not isinstance(plan.get("scenes"), list) or not plan["scenes"]:
        raise ValueError("至少需要一个用户场景")
    for scene in plan["scenes"]:
        if not isinstance(scene, dict) or not isinstance(scene.get("cases"), list) or not scene["cases"]:
            raise ValueError("每个场景需要操作分支")
        text_fields(scene, "id", "action", "given")
        if not ID.fullmatch(scene["id"]) or scene["id"] in scenes:
            raise ValueError("场景 ID 无效或重复")
        scenes.add(scene["id"])
        validate_stage(scene.get("interaction", "choice"), scene.get("stage", {}), scene["id"] + ".stage")
    for scene, case in rows(plan):
        if not isinstance(case, dict):
            raise ValueError("分支应为对象")
        text_fields(case, "id", "when", "expect", "then", "state")
        if not ID.fullmatch(case["id"]) or case["id"] in ids or case["id"] in scenes:
            raise ValueError("分支 ID 无效或重复 " + case["id"])
        ids.add(case["id"])
        if case["state"] not in STATES:
            raise ValueError("分支状态无效 " + case["id"])
        for key in ("evidence", "release"):
            if key in case:
                text_fields(case, key)
        if case["state"] == "已实现":
            text_fields(case, "evidence")
        if "task" in case and (not isinstance(case["task"], str) or case["task"] not in tasks):
            raise ValueError("分支引用未知任务 " + case["id"])
        if "next" in case and (not isinstance(case["next"], str) or case["next"] not in scenes):
            raise ValueError("未知后续场景 " + case["id"])
        if not isinstance(case.get("bind", False), bool):
            raise ValueError("bind 必须是布尔值")
        if case.get("bind") and (not case.get("task") or case["state"] == "明确不做"):
            raise ValueError("验收分支必须绑定有效任务 " + case["id"])
        if "demo" in case:
            validate_demo(case["demo"], scene, case["id"] + ".demo")
    for scene in plan["scenes"]:
        for panel in scene_panels(scene):
            if panel["interaction"] not in FILE_MODES:
                continue
            names = set()
            for case in scene["cases"]:
                target = case.get("demo", {}).get("panel")
                if target and target != panel.get("id"):
                    continue
                text_fields(case, "file")
                if not isinstance(case.get("protected"), bool):
                    raise ValueError("文件原型需要 protected 布尔值")
                name = case["file"].casefold()
                if name in names:
                    raise ValueError("同一场景的示例文件名重复")
                names.add(name)
            if not names:
                raise ValueError("文件面板需要至少一个文件分支")
    if not isinstance(plan.get("comparison", []), list):
        raise ValueError("技术对照必须是数组")
    if "progress_title" in plan:
        text_fields(plan, "progress_title")
    if not isinstance(plan.get("milestones", {}), dict):
        raise ValueError("milestones 应按任务编号组织")
    for key, meta in plan.get("milestones", {}).items():
        if not isinstance(meta, dict):
            raise ValueError("进度节点格式无效 " + key)
        text_fields(meta, "name")
        for field in ("phase", "detail"):
            if field in meta:
                text_fields(meta, field)
    for item in plan.get("comparison", []):
        if not isinstance(item, dict):
            raise ValueError("技术对照行无效")
        text_fields(item, "name", "base", "current", "gap")
    if not isinstance(plan.get("glossary", []), list):
        raise ValueError("白话词典必须是数组")
    for item in plan.get("glossary", []):
        if not isinstance(item, dict):
            raise ValueError("白话词典条目无效")
        text_fields(item, "term", "plain")
    return plan


def digest(obj):
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def task_specs(prd, plan):
    bound = {c["task"] for _, c in rows(plan) if c.get("bind")}
    return {t["id"]: {k: t[k] for k in SPEC if k in t} for t in prd["tasks"] if t["id"] in bound}


def approved(wf, prd, verify_specs=True):
    if "product" not in prd:
        return None
    ref = prd["product"]
    if (not isinstance(ref, dict) or not isinstance(ref.get("version"), str)
            or not ID.fullmatch(ref["version"])):
        raise ValueError("无效的产品基线")
    path = wf / "product-history" / (ref["version"] + ".json")
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("产品基线不得使用符号链接")
    archive = read_json(path)
    if digest(archive) != ref["sha256"] or archive["plan"]["version"] != ref["version"]:
        raise ValueError("已确认设计摘要不匹配")
    plan = validate(archive["plan"], prd)
    if verify_specs and task_specs(prd, plan) != archive["tasks"]:
        raise ValueError("已冻结的任务范围或验收要求变化，请先评审设计变更")
    return plan


def contract(plan, task_id):
    if not plan:
        return []
    return [dict(id=c["id"], scene=s["action"], given=s["given"], when=c["when"],
                 expect=c["expect"], then=c["then"], version=plan["version"])
            for s, c in rows(plan) if c.get("bind") and c["task"] == task_id]


def check_cases(result, expected):
    if not expected or result["status"] != "pass":
        return
    actual = [c["name"] for c in result["cases"] if c["result"] == "pass" and c["detail"].strip()]
    missing = [case["id"] for case in expected if actual.count(case["id"]) != 1]
    if missing:
        raise ValueError("缺少或重复的产品验收用例 " + ", ".join(missing))


def freeze(wf, prd, plan, decision, resume=None):
    if any(t["status"] == "running" for t in prd["tasks"]):
        raise ValueError("有运行中任务，先核对现场")
    validate(plan, prd)
    if not decision.strip():
        raise ValueError("请记录实际批准依据")
    old = prd.get("product")
    specs = task_specs(prd, plan)
    if old:
        previous = approved(wf, prd, verify_specs=False)
        for task in prd["tasks"]:
            key = task["id"]
            if (task["status"] not in ("passed", "disabled") and contract(previous, key)
                    and key not in specs):
                raise ValueError("不能移除仍在执行的任务的全部验收分支 " + key)
    if not specs:
        raise ValueError("未指定 bind=true 的验收分支")
    path = wf / "product-history" / (plan["version"] + ".json")
    if path.parent.is_symlink() or path.exists() or path.is_symlink():
        raise ValueError("拒绝覆盖历史设计，请使用新版本")
    if resume:
        task = next((t for t in prd["tasks"] if t["id"] == resume), None)
        if not task or task["status"] not in HOLDS or resume not in specs:
            raise ValueError("只能恢复已重新确认设计的受阻任务")
        task.update(status="todo", current_stage="", last_error="", log_path="",
                    stages=dict.fromkeys(STAGES, "pending"))
    archive = dict(plan=plan, tasks=specs, decision=decision, approved_at=utc_timestamp(),
                   previous=old, resumed=resume)
    path.parent.mkdir(exist_ok=True)
    atomic_write_json(path, archive)
    prd["product"] = dict(version=plan["version"], sha256=digest(archive))
    prd["updated_at"] = utc_timestamp()
    atomic_write_json(wf / "prd.json", prd)


def ready(wf, prd):
    base = approved(wf, prd)
    draft = wf / "product.json"
    if draft.is_symlink():
        raise ValueError("产品设计不得使用符号链接")
    if draft.exists():
        plan = validate(read_json(draft), prd)
        for t in prd["tasks"]:
            if (t["status"] == "todo" and contract(plan, t["id"]) and
                    not contract(base, t["id"])):
                raise ValueError(t["id"] + " 有未冻结的产品验收，请先确认或保持 disabled")
    return base


PROGRESS_LINK = "[总进度图](PROGRESS.html)"


def product_links():
    return (PROGRESS_LINK + " · [B · 用户流程](B-wireflow.html) · [C · 交互原型](C-prototype.html) · "
            "[功能全景、版本和技术对照](PRODUCT.md)")


class OfflineTemplate(HTMLParser):
    """Require a real, early CSP meta. Treat project scripts as trusted local code."""
    protected = False

    def handle_endtag(self, tag):
        if not self.protected and tag in ("head", "html", "body"):
            raise ValueError("C-template.html 必须在 head 内声明离线 CSP")

    def handle_data(self, data):
        if not self.protected and data.strip("\ufeff \t\r\n"):
            raise ValueError("C-template.html 必须先声明离线 CSP")

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        equiv = (fields.get("http-equiv") or "").lower()
        if tag == "meta" and equiv == "content-security-policy":
            if len(fields) != len(attrs):
                raise ValueError("C-template.html CSP 属性重复")
            policy = {}
            content = fields.get("content") or ""
            if not content.isascii():
                raise ValueError("C-template.html CSP 需要 ASCII 指令")
            for directive in content.lower().split(";"):
                tokens = directive.split()
                if not tokens:
                    continue
                name, sources = tokens[0], tokens[1:]
                allowed = {"'none'"}
                if name in ("style-src", "script-src"):
                    allowed.add("'unsafe-inline'")
                if name == "img-src":
                    allowed.add("data:")
                if name in policy or not sources or not set(sources) <= allowed:
                    raise ValueError("C-template.html 需要严格离线 CSP")
                policy[name] = sources
            if policy.get("default-src") != ["'none'"]:
                raise ValueError("C-template.html CSP 缺少 default-src 'none'")
            self.protected = True
        if not self.protected and tag not in ("html", "head", "meta"):
            raise ValueError("C-template.html 必须先声明离线 CSP")
        if tag == "base" or equiv == "refresh":
            raise ValueError("C-template.html 禁止重定向")
        for key, value in attrs:
            if key in ("src", "href", "xlink:href", "srcset", "action", "formaction", "poster", "data"):
                url = re.sub(r"\s+", "", value or "").replace("\\", "/")
                if url.startswith("//") or re.match(r"(?i)(?!data:)[a-z][\w+.-]*:", url):
                    raise ValueError("C-template.html 禁止外链资源")


def prototype_template(wf):
    path = wf / "C-template.html"
    if path.is_symlink():
        raise ValueError("C-template.html 不得使用符号链接")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return (TEMPLATES / "C-prototype.html").read_text(encoding="utf-8")
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("C-template.html 必须是普通文件")
        html = stream.read()
    if "/*PLAN*/" not in html:
        raise ValueError("C-template.html 缺少 /*PLAN*/ 占位符")
    if re.search(r"""(?i)https?://|(?:["'(=,]|@import)\s*//[^\s/]""", unescape(html)):
        raise ValueError("C-template.html 禁止外链资源")
    parser = OfflineTemplate()
    parser.feed(html)
    parser.close()
    if not parser.protected:
        raise ValueError("C-template.html 缺少离线 CSP")
    return html


def inject_plan(template, public):
    payload = json.dumps(public, ensure_ascii=False, allow_nan=False)
    return template.replace("/*PLAN*/", payload.replace("<", "\\u003c").replace(">", "\\u003e"))


def publish(wf, prd):
    draft = wf / "product.json"
    base = approved(wf, prd)
    if not draft.exists() and not base:
        publish_files(wf, {"PROGRESS.html": timeline.render(wf, prd)})
        return [PROGRESS_LINK, ""]
    if draft.is_symlink():
        raise ValueError("产品设计不得使用符号链接")
    plan = validate(read_json(draft), prd) if draft.exists() else base
    scope = "已冻结" if base == plan else "讨论稿"
    label = scope + " " + plan["version"] + " · 执行基线 " + (base["version"] if base else "原任务单")
    tasks = {t["id"]: t for t in prd["tasks"]}
    lines = ["# " + plan["title"], "", label, "", product_links(), "", plan["goal"], "",
             "## 功能全景与用户故事地图", "",
             "| 场景 | 用户操作 | 期望效果 | 后续 | 版本 | 任务 | 状态 |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    def row(*values):
        lines.append("| " + " | ".join(escape(str(v)).replace("|", "&#124;").replace(
            "\n", " ").replace("\r", " ") for v in values) + " |")
    for s, c in rows(plan):
        task = tasks.get(c.get("task"))
        state = c["state"]
        if task:
            status = task["status"]
            if status in HOLDS or status in ("running", "blocked", "blocked_env", "disabled"):
                state = LABEL[status]
            elif status == "todo" and state == "未实现":
                state = "已计划"
            elif status == "passed" and state == "未实现":
                state = "待验收"
        c["display"] = state
        row(s["action"], c["id"] + " · " + c["when"], c["expect"], c["then"],
            c.get("release", "待定"), c.get("task", "—"), state)
    lines += ["", "## 技术对照", "", "| 能力 | 参考版本 | 当前版本 | 差异 |",
              "| --- | --- | --- | --- |"]
    for item in plan.get("comparison", []):
        row(*(item[k] for k in ("name", "base", "current", "gap")))
    lines += ["", "## 验收依据", ""]
    for s, c in rows(plan):
        if c.get("evidence"):
            lines.append("- " + c["id"] + " · " + escape(c["evidence"]))
    lines += ["", "任务完成只表明相应研发门禁通过。产品验收另看场景证据。"]
    outputs = {"PRODUCT.md": "\n".join(lines) + "\n"}
    visible = ("id", "when", "expect", "then", "next", "display")
    scenes = [dict(id=s["id"], action=s["action"], given=s["given"],
                   interaction=s.get("interaction", "choice"),
                   cases=[{k: c[k] for k in visible if k in c} for c in s["cases"]])
              for s in plan["scenes"]]
    public = dict(title=plan["title"], label=label, goal=plan["goal"], scenes=scenes)
    if plan.get("glossary"):
        public["glossary"] = [dict(term=g["term"], plain=g["plain"]) for g in plan["glossary"]]
    outputs["B-wireflow.html"] = inject_plan(
        (TEMPLATES / "B-wireflow.html").read_text(encoding="utf-8"), public)
    if "environment" in plan:
        public["environment"] = plan["environment"]
    for source, target in zip(plan["scenes"], scenes):
        if "stage" in source:
            target["stage"] = source["stage"]
        for case, view in zip(source["cases"], target["cases"]):
            if isinstance(case.get("file"), str) and isinstance(case.get("protected"), bool):
                view.update(file=case["file"], protected=case["protected"])
            if "demo" in case:
                view["demo"] = dict(case["demo"])
                if case["state"] == "已实现":
                    view["demo"].pop("current", None)
    outputs["C-prototype.html"] = inject_plan(prototype_template(wf), public)
    outputs["PROGRESS.html"] = timeline.render(wf, prd, plan)
    publish_files(wf, outputs)
    return [product_links(), "- 产品设计 " + label, ""]


def publish_files(wf, outputs):
    for name, content in outputs.items():
        path = wf / name
        if path.is_symlink():
            raise ValueError("拒绝写入符号链接 " + name)
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            atomic_write_text(path, content)


_STE_MOD = None
_STE_FALLBACK_WEAK = re.compile(
    r"(进行|作出|做出|加以|予以|给予|开展)(一[下个次些])?[^,，。;；、:：\s|「」]{0,6}?"
    r"(分析|检查|处理|优化|验证|评估|讨论|说明|调整|改造|升级|计算|统计|测试|梳理|比对|排查|确认|审核|"
    r"维护|修复|部署|设计|规划|调研|尝试|编译|烧录|烧写|调试|修改|配置|适配|移植|签名|验签|校验|"
    r"评审|回归|重启|备份|还原|合并|提交|同步|下载|更新|替换|初始化|格式化|加密|解密|打包|归档|"
    r"对比|区分|判断|定位|追踪|记录|解释|拆分|清理|分类)")
_STE_CJK = re.compile(r"[㐀-鿿豈-﫿]")
_STE_ASCII = re.compile(r"[A-Za-z0-9_][\w./:+#-]*")
_STE_ZH_SPLIT = re.compile(r"(?<=[。!?\uff01\uff1f])")


def _load_ste_checker():
    global _STE_MOD
    if _STE_MOD is not None:
        return _STE_MOD
    env_path = os.environ.get("SKY_EXPLAIN_LADDER_STE")
    candidate = Path(env_path) if env_path else Path.home() / ".agents/skills/explain-ladder/scripts/check_ste.py"
    if candidate.is_file():
        spec = importlib.util.spec_from_file_location("sky_check_ste", candidate)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _STE_MOD = mod
            return mod
    _STE_MOD = False
    return False


def _check_ste_text(text, label, howto=False):
    mod = _load_ste_checker()
    if mod:
        ns = SimpleNamespace(howto=howto, zh_max=0, en_max=0, cols=80)
        return [(label, code, msg) for _, _, code, msg in mod.check_lines([text], label, ns)]
    zh_max = 30 if howto else 50
    en_max = 20 if howto else 25
    found = []
    for m in _STE_FALLBACK_WEAK.finditer(text):
        found.append((label, "S2", f"虚动词「{m.group(0)}」:直接写动词「{m.group(3)}」"))
    for sent in _STE_ZH_SPLIT.split(text):
        sent = sent.strip()
        if not sent:
            continue
        if _STE_CJK.search(sent):
            n = len(_STE_CJK.findall(_STE_ASCII.sub("", sent))) + len(_STE_ASCII.findall(sent))
            if n > zh_max:
                found.append((label, "S1", f"句子 {n} 字,超过 {zh_max}"))
        else:
            n = len(re.findall(r"[A-Za-z0-9][\w'’-]*", sent))
            if n > en_max:
                found.append((label, "S1", f"句子 {n} 词,超过 {en_max}"))
    return found


def ste_findings(plan):
    """Run Sky Skills explain-ladder STE checks on all user-facing product.json copy."""
    items = [("goal", plan.get("goal", ""), False)]
    for scene in plan.get("scenes", []):
        sid = scene["id"]
        items.append((f"{sid}.action", scene.get("action", ""), True))
        items.append((f"{sid}.given", scene.get("given", ""), False))
        for case in scene.get("cases", []):
            cid = case["id"]
            items.append((f"{cid}.when", case.get("when", ""), True))
            items.append((f"{cid}.expect", case.get("expect", ""), False))
            items.append((f"{cid}.then", case.get("then", ""), True))
    for tid, meta in (plan.get("milestones") or {}).items():
        if isinstance(meta, dict) and meta.get("detail"):
            items.append((f"milestones.{tid}.detail", meta["detail"], False))
    for i, item in enumerate(plan.get("glossary") or []):
        if isinstance(item, dict) and item.get("plain"):
            items.append((f"glossary[{i}].plain", item["plain"], False))
    found = []
    for label, text, howto in items:
        if isinstance(text, str) and text.strip():
            found.extend(_check_ste_text(text.strip(), label, howto=howto))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("action", choices=("init", "render", "freeze", "check", "ste"))
    parser.add_argument("--decision", default="")
    parser.add_argument("--resume")
    args = parser.parse_args()
    wf = args.repo.resolve() / ".workflow"
    fd = os.open(wf, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prd = read_json(wf / "prd.json")
        draft = wf / "product.json"
        if draft.is_symlink():
            raise ValueError("产品设计不得使用符号链接")
        if args.action == "init":
            if draft.exists() or draft.is_symlink():
                raise ValueError("已存在产品草案")
            atomic_write_json(draft, read_json(TEMPLATES / "product.json.tmpl"))
        plan = validate(read_json(draft), prd)
        if args.action == "ste":
            issues = ste_findings(plan)
            for label, code, msg in issues:
                print(f"{label}  {code}  {msg}")
            if issues:
                print(f"STE 共发现 {len(issues)} 处待简化文案")
                sys.exit(1)
            print(f"{wf} ste OK ({plan['version']})")
            return
        if args.action == "freeze":
            from wf_common import config_files
            config_files(args.repo.resolve())
            freeze(wf, prd, plan, args.decision, args.resume)
        else:
            approved(wf, prd)
        if args.action == "check":
            ready(wf, prd)
        else:
            from render_tasks import render_tasks
            render_tasks(args.repo, prd)
        if args.action in ("render", "check"):
            issues = ste_findings(plan)
            if issues:
                print(f"STE 提示：发现 {len(issues)} 处待简化的用户文案，运行 `product.py {args.repo} ste` 查看详情",
                      file=sys.stderr)
        print(wf, args.action, plan["version"])
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except ERRORS as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
