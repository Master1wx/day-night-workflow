#!/usr/bin/env python3
"""Exercise workflow contracts in temporary repositories."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import daytime_rescue
import init_workflow
import l0_preflight
import morning_report
import nightly_loop
import render_tasks
import wf_common
from wf_common import (
    SCHEMAS, STATUSES, TEMPLATES, append_log, atomic_write_json, audit_permission, check_allowed_paths,
    classify_permission, current_branch, ensure_nightly_branch, git, jsonl_records, list_changed_files,
    read_json, validate_no_claude, validate_schema,
)

DEV_DONE = dict(status="done", summary="implemented", changed_files=[], verify_commands=[], notes="")
REVIEW_PASS = dict(verdict="pass", summary="reviewed", issues=[])
TEST_PASS = dict(status="pass", summary="tested",
                 cases=[dict(name="nominal", result="pass", detail="ran test")], failures=[])
DAEMON_A = {"connectedDaemon": "reachable", "serverId": "srv_A"}
QUOTA_NOW = datetime(2026, 12, 8, 1, tzinfo=timezone.utc)
QUOTA_RESET = "2026-12-08T01:01:30.000Z"


def quota_sample(codex_5h=80, codex_weekly=82, gemini_5h=71, gemini_weekly=75,
                 codex_reset=QUOTA_RESET, gemini_reset=QUOTA_RESET, cursor_plan=None):
    """Sanitized Paseo usage rows, including unrelated exhausted 3p windows."""
    def window(window_id, duration, remaining, resets):
        return dict(id=window_id, durationSeconds=duration, remainingPct=remaining,
                    usedPct=100 - remaining, resetsAt=resets)

    sample = [
        {"sourceId": "antigravity", "report": {"status": "available", "windows": [
            window("3p-5h", 18000, 0, None),
            window("gemini-5h", 18000, gemini_5h, gemini_reset),
            window("3p-weekly", 604800, 0, None),
            window("gemini-weekly", 604800, gemini_weekly, None),
        ]}},
        {"sourceId": "codex", "report": {"status": "available", "windows": [
            window("five_hour", 18000, codex_5h, codex_reset),
            window("weekly", 604800, codex_weekly, None),
        ]}},
    ]
    if cursor_plan is not None:
        sample.append({"sourceId": "cursor", "report": {"status": "available", "windows": [
            window("cursor_usage", 604800, 95, None),
            window("plan_usage", 604800, cursor_plan, QUOTA_RESET),
        ]}})
    return sample


def passing_agent(_batch, _task, stage, _role, _retries):
    return {"dev_selftest": DEV_DONE, "code_review": REVIEW_PASS}.get(stage, TEST_PASS)


def prototype_sample():
    """Shared sample for publishing and interactive browser smoke checks."""
    plan = read_json(TEMPLATES / "product.json.tmpl")

    def scene(kind, stage=None, demos=({},)):
        cases = [dict(id=f"{kind}-{i}", when=f"操作 {i}", expect=f"结果 {i}",
                      then="继续", state="未实现", **extra) for i, extra in enumerate(demos)]
        item = dict(id=kind, action=kind, given="示例", interaction=kind, cases=cases)
        if stage is not None:
            item["stage"] = stage
        plan["scenes"].append(item)

    scene("terminal", dict(chrome="terminal", prompt="dev $", logs=["DEBUG boot", "INFO ready"]),
          [dict(demo=dict(command="status", output=["INFO online", "WARN busy"], exit_code=0,
                          current=dict(output="ERROR down", exit_code=1), state_patch=dict(link="up")))])
    scene("screen", dict(chrome="handheld", elements=[dict(type="card", label="扫码", trigger="scan"),
          dict(label="设置", type="hotspot", x=70, y=75)], keys=["返回"]),
          [dict(demo=dict(trigger="scan", screen="已扫码", popup="确认扫码")),
           dict(demo=dict(trigger="返回", screen="主页"))])
    scene("table", dict(columns=["名称", "状态"], rows=[{"名称": "demo", "状态": "待审"},
          {"名称": "test", "状态": "停用"}]), [dict(demo=dict(trigger="approve", receipt="审批完成"))])
    scene("flow", dict(nodes=["AP", "SP", "Host"], requests=["PING"]),
          [dict(demo=dict(input="PING", fault="normal", steps=["ACK"], receipt="成功"))])
    scene("chat", dict(assistant="小助手", greeting="你好"),
          [dict(demo=dict(input="/run", reply="正在申请", tool=dict(name="build", steps=["编译"], approval=True)))])
    scene("code", dict(chrome="ide", files=[dict(name="app.py", code="ok = False", suggestion=" # done",
          diff=dict(before="False", after="True")), dict(name="log.py", code="print(1)")]),
          [dict(demo=dict(trigger=action, input="app.py")) for action in ("accept", "reject", "tab")])
    scene("workbench", dict(layout="horizontal", panels=[
        dict(id="shell", interaction="terminal", chrome="terminal"),
        dict(id="device", interaction="screen", chrome="mobile", screen="设备 {{link}}", elements=["刷新"])]),
        [dict(demo=dict(panel="shell", command="connect", output="OK", state_patch=dict(link="已连接"))),
         dict(demo=dict(panel="device", trigger="刷新", screen="在线"))])
    scene("choice")
    for kind in ("drop", "mention", "tab"):
        scene(kind, demos=[dict(file="public.c", protected=False), dict(file="private.c", protected=True)])
    return plan


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.sandbox = Path(temporary.name)
        self.repo = self.sandbox / "repo"
        self.repo.mkdir()
        environment = patch.dict(os.environ, {
            "HOME": str(self.sandbox),
            "USERPROFILE": str(self.sandbox),
            "APPDATA": str(self.sandbox),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            os.environ.pop(key, None)
        git(self.repo, "init")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.repo, "config", "user.name", "Workflow Test")
        git(self.repo, "config", "user.email", "workflow@example.invalid")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "base.txt")
        git(self.repo, "commit", "-m", "base")
        self.wf = self.repo / ".workflow"

    def cli(self, script, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / script), str(self.repo), *args],
                              cwd=self.sandbox, capture_output=True, text=True, timeout=20)

    def init(self, quota=False, cursor=False):
        init_workflow.init_workflow(self.repo)
        cfg = read_json(self.wf / "workflow.json")
        cfg["sandbox_root_prefix"] = str(self.sandbox / "wf-run-")
        cfg["limits"]["target_retry_wait_seconds"] = 0
        cfg["quota"]["enabled"] = quota
        if not cursor:
            cfg["model_fallbacks"] = {}
        atomic_write_json(self.wf / "workflow.json", cfg)
        return cfg

    def tasks(self, *specs):
        prd = read_json(TEMPLATES / "prd.json.tmpl")
        example = prd["tasks"][0]
        example.update(verify_cmd="true", allowed_paths=["base.txt"], status="todo",
                       blackbox_entrypoint="service --help")
        prd["tasks"] = [dict(example, **spec) for spec in specs]
        atomic_write_json(self.wf / "prd.json", prd)
        return prd

    def test_init_cli_preserves_agents_and_updates_exclude_idempotently(self):
        agents = self.repo / "AGENTS.md"
        agents.write_text("existing instructions\n", encoding="utf-8")
        exclude = self.repo / ".git/info/exclude"
        exclude.write_text("*.local\n", encoding="utf-8")
        first = self.cli("init_workflow.py", "--project-name", 'a "quoted" 项目')
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("保留", first.stdout)
        self.assertEqual(read_json(self.wf / "workflow.json")["project_name"], 'a "quoted" 项目')
        self.assertEqual(agents.read_text(encoding="utf-8"), "existing instructions\n")
        original = exclude.read_bytes()
        self.assertIn(b".workflow/\nAGENTS.md\n", original)
        self.assertEqual(self.cli("init_workflow.py").returncode, 0)
        self.assertEqual(exclude.read_bytes(), original)
        self.assertTrue((self.wf / "logs").is_dir())
        self.assertTrue((self.wf / "progress.txt").exists())
        self.assertTrue((self.wf / "TASKS.md").exists())
        git(self.repo, "add", "-f", "AGENTS.md")
        git(self.repo, "commit", "-m", "track agents")
        init_workflow.init_workflow(self.repo)
        updated = exclude.read_text(encoding="utf-8")
        self.assertNotIn("AGENTS.md", updated)
        self.assertEqual(updated.count("# >>> day-night-workflow"), 1)

    def test_no_exclude_and_force(self):
        exclude = self.repo / ".git/info/exclude"
        original = exclude.read_bytes()
        self.assertEqual(self.cli("init_workflow.py", "--no-exclude-local").returncode, 0)
        self.assertEqual(exclude.read_bytes(), original)
        (self.repo / "AGENTS.md").write_text("old", encoding="utf-8")
        self.assertEqual(self.cli("init_workflow.py", "--force").returncode, 0)
        self.assertEqual((self.repo / "AGENTS.md").read_bytes(), (TEMPLATES / "AGENTS.md.tmpl").read_bytes())

    def test_product_baseline_and_views(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A"))
        plan = read_json(TEMPLATES / "product.json.tmpl")
        plan["title"] = "demo </script>"
        plan["comparison"] = [dict(name="internal", base="secret", current="after", gap="diff")]
        case = plan["scenes"][0]["cases"][0]
        case.update(task="A", bind=True)
        atomic_write_json(self.wf / "product.json", plan)
        with self.assertRaises(ValueError):
            product.ready(self.wf, prd)
        self.assertEqual(self.cli("product.py", "freeze", "--decision", "fixture approval").returncode, 0)
        _, prd = wf_common.config_files(self.repo)
        frozen = product.ready(self.wf, prd)
        public = product.contract(frozen, "A")
        self.assertEqual(public[0]["id"], "S01-OK")
        for view in ("B-wireflow.html", "C-prototype.html"):
            html = (self.wf / view).read_text()
            self.assertNotIn("demo </script>", html)
            self.assertNotIn("secret", html)
            self.assertIn("S01-OK", html)
        prompt = nightly_loop.task_prompt("blackbox_test", prd["tasks"][0], "", {}, experience=public)
        self.assertNotIn("secret", prompt)
        self.assertIn("S01-OK", prompt)
        self.assertNotIn("allowed_paths", prompt)
        with self.assertRaises(ValueError):
            product.check_cases(TEST_PASS, public)
        good = dict(name="S01-OK", result="pass", detail="observed")
        product.check_cases(dict(TEST_PASS, cases=[good]), public)
        with self.assertRaises(ValueError):
            product.check_cases(dict(TEST_PASS, cases=[good, good]), public)
        case.update(expect="new draft")
        atomic_write_json(self.wf / "product.json", plan)
        self.assertNotEqual(product.ready(self.wf, prd), plan)
        prd["tasks"][0]["acceptance"] = ["weaker"]
        with self.assertRaises(ValueError):
            product.approved(self.wf, prd)
        with self.assertRaises(ValueError):
            product.freeze(self.wf, prd, plan, "same version")
        atomic_write_json(self.wf / "product-history/v1.json", {})
        with self.assertRaises(ValueError):
            product.approved(self.wf, prd)

    def test_product_prototype_stages_and_public_payload(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A"))
        plan = prototype_sample()
        self.assertIs(product.validate(plan, prd), plan)
        attack = '</script><script>window.injected=true</script>'
        plan["environment"]["title"] = attack
        plan["scenes"][0]["stage"]["fields"][0]["placeholder"] = attack
        plan["scenes"][0]["cases"][0]["demo"]["current"]["receipt"] = attack
        plan["scenes"][0]["cases"][0].update(task="A", evidence="hidden-evidence",
                                              file={"comparison": "hidden-comparison"})
        plan["comparison"] = [dict(name="private", base="hidden-comparison", current="after", gap="gap")]
        atomic_write_json(self.wf / "product.json", plan)
        product.publish(self.wf, prd)
        for name in ("B-wireflow", "C-prototype"):
            page = (self.wf / (name + ".html")).read_text()
            self.assertEqual(page.count("</script>"), 1)
            self.assertNotIn(attack, page)
            self.assertNotIn("hidden-evidence", page)
            self.assertNotIn("hidden-comparison", page)
            payload = page.split("const plan=", 1)[1].split(";\n", 1)[0]
            self.assertNotIn("<", payload)
            self.assertNotIn(">", payload)
            self.assertNotIn('"comparison"', payload)
            data = json.loads(payload)
            if name.startswith("C"):
                self.assertNotIn("innerHTML", page)
                self.assertEqual(data["environment"]["title"], attack)
                self.assertEqual(data["scenes"][0]["stage"]["fields"][0]["placeholder"], attack)
                self.assertEqual(data["scenes"][0]["cases"][0]["demo"]["current"]["receipt"], attack)
            else:
                self.assertNotIn("stage", data["scenes"][0])
                self.assertNotIn("demo", data["scenes"][0]["cases"][0])
        self.assertIn('"branches": ["S01-OK"]', (self.wf / "PROGRESS.html").read_text())
        plan["scenes"][0]["cases"][0].update(state="已实现")
        atomic_write_json(self.wf / "product.json", plan)
        product.publish(self.wf, prd)
        html = (self.wf / "C-prototype.html").read_text()
        data = json.loads(html.split("const plan=", 1)[1].split(";\n", 1)[0])
        self.assertNotIn("current", data["scenes"][0]["cases"][0]["demo"])
        self.assertIn("current", data["scenes"][2]["cases"][0]["demo"])

    def test_product_invalid_prototype_fields(self):
        import product
        plan = prototype_sample()
        prd = dict(tasks=[])
        for value in (None, [], {"chrome": "unknown"}, {"state_labels": {"a": 1}},
                      {"initial_state": {"a": []}}, {"initial_state": {"comparison": "leak"}},
                      {"initial_state": {"a": float("inf")}}, {"title": " "}, {"other": 1}):
            with self.subTest(environment=value), self.assertRaisesRegex(ValueError, "environment"):
                product.validate(dict(plan, environment=value), prd)
        scene = plan["scenes"][0]
        for kind, stage in (
            ("form", []), ("form", {"fields": [None]}),
            ("form", dict(fields=[dict(name="a", type="select")])),
            ("form", dict(fields=[dict(name="a", required=1)])),
            ("form", dict(fields=[dict(name="a"), dict(name="a")])),
            ("terminal", dict(logs=[{}])), ("terminal", dict(prompt=10)),
            ("screen", dict(keys="abc")), ("screen", dict(chrome="phone")),
            ("screen", dict(elements=[dict(label="A", x=101, y=20)])),
            ("table", dict(rows=[["A"]])), ("table", dict(columns=["a"], rows=[dict(b="x")])),
            ("table", dict(actions=["upload"])), ("flow", dict(faults=["corrupt"])),
            ("flow", dict(nodes=["A"])), ("chat", dict(assistant=None)),
            ("code", dict(files=[dict(name="f", code="a", diff=dict(before="b", after="c"))])),
            ("code", dict(files=[dict(name="f", comparison="leak")])),
            ("workbench", {}), ("workbench", dict(panels=[dict(interaction="form")])),
            ("workbench", dict(panels=[dict(interaction="chat")]*4)),
            ("workbench", dict(panels=[dict(interaction="form"), dict(interaction="workbench")])),
            ("workbench", dict(panels=[dict(interaction="chat"), dict(interaction="form", fields=1)])),
            ("unknown", {}),
        ):
            with self.subTest(kind=kind, stage=stage), self.assertRaisesRegex(ValueError, "stage"):
                product.validate(dict(plan, scenes=[dict(scene, interaction=kind, stage=stage)]), prd)
        for value in ([], False, dict(command=123), dict(output=[""]), dict(exit_code=True),
                      dict(current={"current": "nested"}), dict(current=[]), dict(screen={}),
                      dict(tool=dict(name="run", approval=1)), dict(state_patch=dict(x=None)),
                      dict(steps=[1]), dict(fault="crash"), dict(comparison="secret"),
                      dict(panel="missing"), dict(match=[]), dict(reply=False)):
            scene["cases"][0]["demo"] = value
            with self.subTest(demo=value), self.assertRaisesRegex(ValueError, "demo"):
                product.validate(plan, prd)

    def test_product_demo_matches_stage(self):
        import product
        for kind, demo in (
            ("form", dict(trigger="submit")), ("form", dict(match={"unknown": "x"})),
            ("form", dict(match={"item": "missing"})), ("form", dict(match={"agree": "true"})),
            ("terminal", dict(exit_code=True)), ("terminal", dict(current=dict(output=[1]))),
            ("table", dict(trigger="approve")), ("screen", dict(screen=[])),
            ("flow", dict(fault="invalid")), ("chat", dict(tool={"approval": True})),
            ("chat", dict(current={"tool": {"name": "ok", "approval": 1}})),
            ("code", dict(input="missing.py")), ("code", dict(trigger="send")),
            ("workbench", dict(panel="shell", screen="wrong panel")),
        ):
            plan = prototype_sample()
            scene = next(s for s in plan["scenes"] if s["interaction"] == kind)
            scene["cases"][0]["demo"] = demo
            with self.subTest(kind=kind, demo=demo), self.assertRaisesRegex(ValueError, "demo"):
                product.validate(plan, dict(tasks=[]))
        plan = prototype_sample()
        bench = next(s for s in plan["scenes"] if s["interaction"] == "workbench")
        bench["stage"]["layout"] = "vertical"
        bench["stage"]["panels"].append(dict(id="editor", interaction="drop", code="sample"))
        bench["cases"].append(dict(bench["cases"][0], id="dropfile", file="a.txt",
                                   protected=False, demo={"panel": "editor"}))
        product.validate(plan, dict(tasks=[]))

    def test_product_legacy_interactions(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A"))
        plan = prototype_sample()
        del plan["environment"]
        plan["scenes"] = plan["scenes"][-4:]
        del plan["scenes"][0]["interaction"]
        atomic_write_json(self.wf / "product.json", plan)
        product.publish(self.wf, prd)
        self.assertIn("private.c", (self.wf / "C-prototype.html").read_text())
        for scene in plan["scenes"][1:]:
            case = scene["cases"][1]
            for edit in (dict(protected=1), dict(file="PUBLIC.C"), dict(file="")):
                with self.subTest(kind=scene["interaction"], edit=edit), self.assertRaises(ValueError):
                    product.validate(dict(plan, scenes=[dict(scene, cases=[
                        scene["cases"][0], dict(case, **edit)])]), prd)

    def test_product_offline_template(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A"))
        path = self.wf / "C-template.html"
        csp = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'">"""
        script = "<script>const custom=/*PLAN*/;</script>"
        path.write_text((TEMPLATES / "C-prototype.html").read_text())
        product.publish(self.wf, prd)
        path.write_text(csp + script)
        product.publish(self.wf, prd)
        output = self.wf / "C-prototype.html"
        valid = output.read_text()
        self.assertIn("const custom=", valid)
        self.assertIn("S01-OK", valid)
        self.assertNotIn("/*PLAN*/", valid)
        self.assertNotIn("const custom=", (self.wf / "B-wireflow.html").read_text())
        for invalid in (csp, script, "<!--" + csp + "-->" + script, script + csp,
                        csp.replace("'none'", "'none' *") + script,
                        csp.replace("script-src 'unsafe-inline'", "connect-src *") + script,
                        csp + '<script src="//host/x"></script>' + script,
                        csp + '<img src=https://host/img>' + script,
                        csp + '<img src="&#47;&#47;host/img">' + script,
                        csp + '<link href="http://host/x">' + script,
                        csp + '<style>@import url(//host/x)</style>' + script):
            path.write_text(invalid)
            with self.subTest(template=invalid), self.assertRaisesRegex(ValueError, "C-template"):
                product.publish(self.wf, prd)
            self.assertEqual(output.read_text(), valid)
        path.unlink()
        path.symlink_to(output)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            product.publish(self.wf, prd)
        path.unlink()
        product.publish(self.wf, prd)
        self.assertNotIn("const custom=", output.read_text())

    def test_product_ste_and_graphite_templates(self):
        import product
        self.init()
        self.tasks(dict(id="A"))
        self.assertEqual(self.cli("product.py", "ste").returncode, 0)
        b_html = (self.wf / "B-wireflow.html").read_text()
        c_html = (self.wf / "C-prototype.html").read_text()
        self.assertIn("id=\"gboard\"", b_html)
        self.assertIn("--g-paper:#f6efe2", b_html)
        self.assertIn("id=\"gstory\"", c_html)
        self.assertIn("id=\"guidePanel\"", c_html)
        self.assertIn("id=\"diffBox\"", c_html)
        self.assertIn("id=\"glossaryBar\"", c_html)
        self.assertIn("--g-paper:#f6efe2", c_html)
        self.assertNotIn("innerHTML", c_html)
        plan = read_json(self.wf / "product.json")
        plan["glossary"] = [dict(term="快照", plain="提前扫好的敏感文件缓存名单。")]
        atomic_write_json(self.wf / "product.json", plan)
        self.assertEqual(self.cli("product.py", "render").returncode, 0)
        self.assertIn("提前扫好的敏感文件缓存名单", (self.wf / "C-prototype.html").read_text())
        self.assertIn("提前扫好的敏感文件缓存名单", (self.wf / "B-wireflow.html").read_text())
        plan["goal"] = "先对申请记录进行检查，然后把全部设备借用状态以及审批人详情和领取说明一起写在这一条超过五十字的长句子里面用于触发告警。"
        atomic_write_json(self.wf / "product.json", plan)
        res = self.cli("product.py", "ste")
        self.assertEqual(res.returncode, 1)
        self.assertIn("S1", res.stdout)
        self.assertIn("S2", res.stdout)

    def test_design_decision_skips_dependents_and_can_resume(self):
        import product
        self.init()
        self.tasks(dict(id="A"), dict(id="B", depends_on=["A"]), dict(id="C", allow_empty_commit=True))
        def agent(batch, task, stage, role, retries):
            if task["id"] == "A":
                if stage == "dev_selftest":
                    (self.repo / "base.txt").write_text("partial")
                    return dict(DEV_DONE, status="design_blocked", notes="failure")
                self.assertEqual((stage, role), ("design_review", "arch_review"))
                self.assertIn("failure", retries)
                return dict(verdict="review_required", summary="limit", impact="risk",
                            alternative="fallback", evidence="evidence")
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        _, prd = wf_common.config_files(self.repo)
        self.assertEqual([t["status"] for t in prd["tasks"]], ["review_required", "todo", "passed"])
        self.assertEqual(prd["tasks"][0]["rounds_used"], 0)
        self.assertIn("fallback", (self.wf / "MORNING_REPORT.md").read_text())
        self.assertIn("B", wf_common.dependency_blockers(prd))
        self.assertEqual((self.repo / "base.txt").read_text(), "base\n")
        self.assertTrue(git(self.repo, "stash", "list").stdout)
        plan = read_json(TEMPLATES / "product.json.tmpl")
        plan["scenes"][0]["cases"][0].update(task="A", bind=True)
        with self.assertRaises(ValueError):
            product.freeze(self.wf, prd, plan, "", "A")
        product.freeze(self.wf, prd, plan, "fixture approval", "A")
        self.assertEqual(nightly_loop.next_task(prd)["id"], "A")
        self.assertEqual(set(prd["tasks"][0]["stages"].values()), {"pending"})

    def test_design_retry_and_branch_gate(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A", allow_empty_commit=True, max_rounds=3))
        plan = read_json(TEMPLATES / "product.json.tmpl")
        plan["scenes"][0]["cases"][0].update(task="A", bind=True)
        product.freeze(self.wf, prd, plan, "fixture approval")
        calls = []
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                calls.append(role)
                if len(calls) == 1:
                    return dict(DEV_DONE, status="design_blocked")
                self.assertIn("retry plan" if len(calls) == 2 else "S01-OK", retries)
            if stage == "design_review":
                return dict(verdict="retry", summary="possible", evidence="test",
                            alternative="retry plan", impact="none")
            if stage.endswith("_test") and (len(calls) == 3 or stage == "blackbox_test"):
                return dict(TEST_PASS, cases=[dict(name="S01-OK", result="pass", detail="observed")])
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        self.assertEqual(calls, ["dev_primary", "dev_escalated", "dev_escalated"])

    def test_design_blocked_report_from_blackbox(self):
        self.init()
        self.tasks(dict(id="A", allow_empty_commit=True))
        def agent(batch, task, stage, role, retries):
            if stage == "blackbox_test":
                return dict(TEST_PASS, status="design_blocked", summary="host limit")
            if stage == "design_review":
                self.assertIn("host limit", retries)
                return dict(verdict="design_blocked", summary="limit", evidence="observed",
                            impact="unavailable", alternative="none")
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        _, prd = wf_common.config_files(self.repo)
        self.assertEqual(prd["tasks"][0]["status"], "design_blocked")
        self.assertFalse(prd["tasks"][0]["commit"])
        self.assertIn("observed", (self.wf / "MORNING_REPORT.md").read_text())
        self.assertNotIn("daytime_rescue.py", (self.wf / "MORNING_REPORT.md").read_text())

    def test_product_missing_target_and_dry_run(self):
        import product
        self.init()
        prd = self.tasks(dict(id="A"))
        plan = read_json(self.wf / "product.json")
        before = (self.wf / "B-wireflow.html").read_bytes()
        plan["scenes"][0]["cases"][0].update(next="missing")
        with self.assertRaises(ValueError):
            product.validate(plan, prd)
        plan["scenes"][0]["cases"][0].update(next="S02", state="已实现")
        with self.assertRaises(ValueError):
            product.validate(plan, prd)
        plan["scenes"][0]["cases"][0].update(evidence="test")
        atomic_write_json(self.wf / "product.json", plan)
        render_tasks.render_tasks(self.repo, prd, dry_run=True)
        self.assertEqual(before, (self.wf / "B-wireflow.html").read_bytes())

    def test_progress_timestamps_and_states(self):
        import timeline
        self.init()
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        prd = self.tasks(dict(id="A", status="passed", commit=head),
                         dict(id="B", status="disabled"),
                         dict(id="C", depends_on=["A"]),
                         dict(id="D", status="design_blocked"),
                         dict(id="E", status="passed", commit="no-time"))
        path = self.wf / "logs/attempts.jsonl"
        rows = [dict(task_id="A", commit="0"*40, outcome="passed", timestamp="2026-01-01T00:00:00Z"),
                dict(task_id="A", commit=head, outcome="recovered_passed", timestamp="2026-01-02T01:02:03Z")]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        first = timeline.data(self.wf, prd)
        self.assertEqual(first["done"], 2)
        self.assertEqual(first["points"][0]["source"], "提交时间")
        self.assertEqual(first["points"][0]["stamp"],
                         timeline.local_time(git(self.repo, "show", "-s", "--format=%cI", head).stdout.strip()))
        self.assertEqual(first["points"][1]["label"], "下一项")
        self.assertEqual(first["points"][2]["label"], "设计受阻")
        self.assertFalse(first["points"][3]["stamp"])
        self.assertEqual(len(first["points"]), 4)
        with path.open("a") as f:
            f.write(json.dumps(dict(rows[-1], outcome="passed")) + "\n")
        plan = dict(progress_title="</script>", milestones={"A": dict(name="文件保护")})
        point = timeline.data(self.wf, prd, plan)["points"][0]
        self.assertEqual((point["stamp"], point["source"], point["name"]),
                         ("2026-01-02 09:02", "工作流通过", "文件保护"))
        self.assertEqual(timeline.render(self.wf, prd, plan).count("</script>"), 1)
        render_tasks.render_tasks(self.repo, prd)
        self.assertIn("PROGRESS.html", (self.wf / "TASKS.md").read_text())
        html = (self.wf / "PROGRESS.html").read_bytes()
        prd["tasks"][0]["status"] = "running"
        render_tasks.render_tasks(self.repo, prd, dry_run=True)
        self.assertEqual(html, (self.wf / "PROGRESS.html").read_bytes())
        self.assertEqual(timeline.data(self.wf, prd)["points"][0]["stamp"], "")
        render_tasks.render_tasks(self.repo, prd)
        self.assertNotEqual(html, (self.wf / "PROGRESS.html").read_bytes())

    def test_render_all_states_and_is_deterministic(self):
        self.init()
        prd = self.tasks(*(dict(id="T{}".format(i), status=state)
                           for i, state in enumerate(STATUSES)))
        prd.update(branch="auto/nightly-test", batch_id="b01", updated_at="2026-12-08")
        prd["tasks"][0].update(commit="abc123", rounds_used=1)
        prd["tasks"][1].update(current_stage="code_review", depends_on=["T0"])
        prd["tasks"][2].update(log_path=".workflow/logs/T2_r3.md", rounds_used=3)
        atomic_write_json(self.wf / "prd.json", prd)
        rendered = render_tasks.render_tasks(self.repo)
        original = rendered.read_bytes()
        board = original.decode()
        for i, mark in enumerate(("x", "~", "!", "!", " ", "-")):
            self.assertIn("- [{}] **T{}**".format(mark, i), board)
        for expected in ("已完成 1", "BLOCKED_ENV) 1", "b01", "2026-12-08", "auto/nightly-test",
                         "abc123", "code_review", "依赖 T0", "(logs/T2_r3.md)"):
            self.assertIn(expected, board)
        result = self.cli("render_tasks.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(rendered.read_bytes(), original)

    def test_allowed_paths_directory_boundaries_and_state_protection(self):
        paths = ["src/module.py", "src2/module.py", "README.md", ".workflow/prd.json",
                 "./.workflow/TASKS.md", "../outside"]
        self.assertEqual(check_allowed_paths(paths, ["src/", "README.md"]),
                         ["../outside", "./.workflow/TASKS.md", ".workflow/prd.json", "src2/module.py"])
        self.assertEqual(check_allowed_paths(paths, []),
                         ["../outside", "./.workflow/TASKS.md", ".workflow/prd.json"])
        self.assertEqual(check_allowed_paths(["./src/a"], ["src"]), [])

    def test_permission_colors_and_red_priority(self):
        cfg = self.init()["permissions"]
        reference = self.sandbox / "reference"
        reference.mkdir()
        cfg["readonly_reference_paths"] = [str(reference)]
        cases = {
            "git status": "green", "python3 tests/check.py": "yellow", "pytest tests": "yellow",
            "rg -e TODO src": "green", "rg --pre run src": "yellow",
            "git diff --output=result": "yellow", "git diff --ext-diff": "yellow",
            "USERPROFILE=$WF_SANDBOX_DIR python3 tests/check.py": "yellow",
            'HOME="${WF_SANDBOX_DIR}" python3 tests/check.py': "yellow",
            "cat %USERPROFILE%/config": "red", "cat $HOME/config": "red",
            "USERPROFILE=/opt/other python3 tests/check.py": "red",
            "cat " + str(reference / "guide.md"): "green",
            "cat /opt/another-project/config": "yellow",
            "python3 -m pip install package": "yellow",
            "python3 -m pip install package && echo end": "yellow",
            "git status && GIT PUSH origin main": "red", "git push": "red",
            "git -C . push origin": "red", "git checkout main": "red",
            "python3 script.py --force": "red", "cat ~/.ssh/config": "red",
            "cat " + str(self.sandbox / "secret.txt"): "red",
            "rm ../file": "red", "sudo python3 tools/check.py": "red",
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                color, reason = classify_permission(command, self.repo, self.repo / "sandbox", cfg)
                self.assertEqual(color, expected)
                self.assertTrue(reason)

    def test_model_and_schema_validation(self):
        cfg = self.init()
        self.assertTrue(validate_no_claude(cfg))
        cfg["models"]["dev_primary"]["provider"] = "antigravity/ClAuDe-example"
        with self.assertRaisesRegex(ValueError, "models"):
            validate_no_claude(cfg)
        dev_schema = read_json(SCHEMAS / "dev_result.schema.json")
        validate_schema(DEV_DONE, dev_schema)
        malformed = dict(DEV_DONE, verify_commands=[dict(cmd="test", exit_code=True, summary="")])
        with self.assertRaisesRegex(ValueError, "exit_code"):
            validate_schema(malformed, dev_schema)
        atomic_write_json(self.wf / "workflow.json", cfg)
        result = self.cli("l0_preflight.py", "--skip-daemon", "--json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)[0]["status"], "fail")

    def test_preflight_skip_and_live_probe_archival(self):
        cfg = self.init()
        cfg["remote_target"].update(enabled=True, server_id="build-id", host_label="build")
        atomic_write_json(self.wf / "workflow.json", cfg)
        offline = self.cli("l0_preflight.py", "--skip-daemon", "--json")
        self.assertEqual(offline.returncode, 0, offline.stderr)
        checks = {row["check"]: row["status"] for row in json.loads(offline.stdout)}
        self.assertEqual(checks["paseo_daemon"], "skip")
        self.assertEqual(checks["sandbox_writable"], "pass")
        commands = []
        workspace_path = []

        def paseo(_repo, *args, **kwargs):
            commands.append(args)
            if args[0] == "status":
                return {"connectedDaemon": "reachable", "serverId": "daemon-id", "daemonVersion": "0.19.1"}
            if args[0] == "provider":
                return [{"provider": provider, "status": "available", "enabled": "Enabled"}
                        for provider in ("codex", "antigravity")]
            if args[0] == "host":
                return [{"serverId": "build-id", "label": "build", "enabled": True, "status": "online"}]
            if args[:2] == ("workspace", "ls"):
                return []
            if args[:2] == ("workspace", "create"):
                workspace_path.append(args[-1])
                return {"workspaceId": "probe-workspace", "cwd": args[-1]}
            if args[0] == "inspect":
                return {"Cwd": workspace_path[-1], "Status": "idle"}
            if args[0] == "run":
                return {"agentId": "probe", "status": "completed"}
            return {}

        with patch.object(l0_preflight, "paseo_json", side_effect=paseo):
            result = l0_preflight.preflight(self.repo, live_probe=True)
        self.assertTrue(all(row["status"] == "pass" for row in result), result)
        counts = Counter(command[0] for command in commands)
        self.assertEqual(counts["run"], 4)
        self.assertEqual(counts["archive"], counts["run"])
        self.assertIn(("workspace", "archive", "probe-workspace"), commands)
        self.assertTrue(any("daemon-id" in row["detail"] and "0.19.1" in row["detail"] for row in result))
        self.assertTrue(all(cmd[1:3] == ("--wait-timeout", "20s") for cmd in commands if cmd[0] == "run"))

    def test_topological_order_skips_blocked_dependencies(self):
        self.init()
        prd = self.tasks(dict(id="A", depends_on=["B"]), dict(id="B", status="blocked"),
                         dict(id="C", status="blocked_env"), dict(id="D", depends_on=["C"]),
                         dict(id="F", depends_on=["E"]), dict(id="E"))
        self.assertEqual(nightly_loop.next_task(prd)["id"], "E")
        prd["tasks"][-1]["status"] = "passed"
        self.assertEqual(nightly_loop.next_task(prd)["id"], "F")
        prd["tasks"][-2]["status"] = "passed"
        self.assertIsNone(nightly_loop.next_task(prd))

    def test_report_alerts_audit_progress_and_commands(self):
        self.init()
        prd = self.tasks(dict(id="A", status="blocked_env", last_error="offline", log_path="logs/A_r1.md"),
                         dict(id="B", status="passed", commit="123abc", rounds_used=2),
                         dict(id="OLD", status="passed", commit="history", rounds_used=1),
                         dict(id="WAIT", depends_on=["MID"]), dict(id="MID", depends_on=["A"]))
        prd.update(branch="auto/nightly-test", base_ref="release", stop_reason="target offline")
        atomic_write_json(self.wf / "prd.json", prd)
        for batch_id, task_id, commit in (("init", "B", "123abc"), ("older", "OLD", "history")):
            append_log(self.wf / "logs/attempts.jsonl",
                       json.dumps(dict(batch_id=batch_id, task_id=task_id, commit=commit, outcome="passed")))
        for color in ("green", "yellow", "red"):
            audit_permission(self.repo, color=color, action="deny", task="A", batch_id="init",
                             command="git push" if color == "red" else "test", reason="policy")
        audit_permission(self.repo, batch_id="older", color="red", command="history command")
        (self.wf / "progress.txt").write_text("B done\n", encoding="utf-8")
        out = self.sandbox / "report.md"
        result = self.cli("morning_report.py", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = out.read_text(encoding="utf-8")
        for alert in ("**BLOCKED_ENV** A", "**红线拦截**"):
            self.assertLess(report.index(alert), report.index("## 批次总览"))
        for expected in ("绿灯 1 / 黄灯 1 / 红线 1", "123abc", "2/3", "logs/A_r1.md",
                         "git diff release...auto/nightly-test", "git switch release",
                         "git merge", "python3 - A", "B done", "WAIT → MID → A", "target offline"):
            self.assertIn(expected, report)
        self.assertNotIn("history", report)
        self.assertEqual(report, morning_report.morning_report(self.repo).read_text(encoding="utf-8"))

    def test_dry_run_cli_respects_limit_and_preserves_git_and_prd(self):
        self.init()
        self.tasks(dict(id="T2", depends_on=["T1"]), dict(id="T1", verify_cmd="exit 99"),
                   dict(id="ENV", status="blocked_env"), dict(id="WAIT", depends_on=["ENV"]))
        head = git(self.repo, "rev-parse", "HEAD").stdout
        before = (self.wf / "prd.json").read_bytes()
        formal = [self.wf / "TASKS.md", self.wf / "MORNING_REPORT.md"]
        for path in formal:
            path.write_text("official " + path.name, encoding="utf-8")
        result = self.cli("nightly_loop.py", "--dry-run", "--max-tasks", "1")
        self.assertEqual(result.returncode, 2, result.stderr)
        board = (self.wf / "logs/dry_run_TASKS.md").read_text(encoding="utf-8")
        self.assertIn("- [x] **T1**", board)
        self.assertIn("- [ ] **T2**", board)
        result = self.cli("nightly_loop.py", "--dry-run")
        self.assertEqual(result.returncode, 2, result.stderr)
        board = (self.wf / "logs/dry_run_TASKS.md").read_text(encoding="utf-8")
        self.assertIn("- [x] **T2**", board)
        self.assertIn("- [ ] **WAIT**", board)
        self.assertIn("演练", (self.wf / "logs/dry_run_MORNING_REPORT.md").read_text(encoding="utf-8"))
        for path in formal:
            self.assertEqual(path.read_text(encoding="utf-8"), "official " + path.name)
        self.assertEqual((self.wf / "prd.json").read_bytes(), before)
        self.assertEqual(current_branch(self.repo), "main")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout, head)

    def test_review_retry_parallel_verification_and_commit(self):
        cfg = self.init()
        cfg["precommit_cmd"] = "test -f feature.txt && test \"$HOME\" = \"$WF_SANDBOX_DIR\""
        atomic_write_json(self.wf / "workflow.json", cfg)
        command = ('test -s feature.txt && test "$USERPROFILE" = "$APPDATA" '
                   '&& test -z "${AWS_SECRET_ACCESS_KEY+x}${PASEO_TOKEN+x}${SSH_AUTH_SOCK+x}"')
        self.tasks(dict(id="R1", allowed_paths=["feature.txt"], verify_cmd=command))
        roles = []
        rendezvous = threading.Barrier(2, timeout=5)

        def agent(batch, task, stage, role, retries):
            roles.append(role)
            if stage == "dev_selftest":
                if role == "dev_escalated":
                    self.assertIn("review evidence", retries)
                    self.assertLessEqual(len(retries.encode()), 8192)
                    self.assertIn("完整日志", retries)
                (self.repo / "feature.txt").write_text(role, encoding="utf-8")
                (self.repo / "base.txt").write_text("changed base", encoding="utf-8")
                return DEV_DONE
            if stage == "code_review":
                patch_text = batch.candidate["path"].read_text(encoding="utf-8")
                self.assertIn("diff --git a/feature.txt b/feature.txt", patch_text)
                self.assertIn("diff --git a/base.txt b/base.txt", patch_text)
                self.assertIn("new file mode", patch_text)
                if roles.count("code_review") == 1:
                    return dict(REVIEW_PASS, verdict="reject", summary="review evidence" + "长" * 5000)
                return REVIEW_PASS
            rendezvous.wait()
            return TEST_PASS

        prd = read_json(self.wf / "prd.json")
        prd["tasks"][0]["allowed_paths"].append("base.txt")
        atomic_write_json(self.wf / "prd.json", prd)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent), patch.dict(os.environ, {
            "AWS_SECRET_ACCESS_KEY": "fake", "PASEO_TOKEN": "fake", "SSH_AUTH_SOCK": "/nonexistent",
        }):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual(task["status"], "passed")
        self.assertEqual(task["rounds_used"], 2)
        self.assertEqual(roles[:4], ["dev_primary", "code_review", "dev_escalated", "code_review"])
        self.assertTrue(current_branch(self.repo).startswith("auto/nightly-"))
        self.assertEqual(git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r",
                             task["commit"]).stdout.splitlines(), ["base.txt", "feature.txt"])
        self.assertIn("[wf-task:R1]", git(self.repo, "log", "-1", "--format=%s").stdout)
        self.assertEqual(len({row["attempt_id"] for row in jsonl_records(self.wf / "logs/attempts.jsonl")}), 2)
        self.assertEqual(len((self.wf / "progress.txt").read_text(encoding="utf-8").splitlines()), 3)
        self.assertIn("退出码 0", (self.wf / task["log_path"]).read_text(encoding="utf-8"))

    def test_target_retry_quarantines_changes_and_continues_independent_task(self):
        self.init()
        self.tasks(dict(id="ENV", requires_target=True, allowed_paths=["target.txt"]),
                   dict(id="WAIT", depends_on=["ENV"]), dict(id="LOCAL", allow_empty_commit=True))
        roles = []

        def agent(batch, task, stage, role, retries):
            roles.append((task["id"], role))
            if stage == "dev_selftest":
                if task["id"] == "ENV":
                    (self.repo / "target.txt").write_text("uncommitted", encoding="utf-8")
                return DEV_DONE
            if stage == "code_review":
                return REVIEW_PASS
            if stage == "blackbox_test" and task["id"] == "ENV":
                return dict(TEST_PASS, status="skip", summary="target offline")
            return TEST_PASS

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        tasks = read_json(self.wf / "prd.json")["tasks"]
        self.assertEqual([task["status"] for task in tasks], ["blocked_env", "todo", "passed"])
        self.assertEqual(tasks[0]["rounds_used"], 0)
        self.assertEqual(roles.count(("ENV", "blackbox_test")), 2)
        self.assertEqual(roles.count(("ENV", "whitebox_test")), 1)
        self.assertFalse((self.repo / "target.txt").exists())
        self.assertEqual(git(self.repo, "show", "stash@{0}^3:target.txt").stdout, "uncommitted")
        self.assertFalse(list_changed_files(self.repo))

    def test_branch_guard_and_workflow_tamper(self):
        cfg = self.init()
        with self.assertRaises(ValueError):
            ensure_nightly_branch(self.repo, cfg, "main")
        self.tasks(dict(id="A"))

        def tamper(batch, *args):
            (self.wf / "prd.json").write_text("invalid", encoding="utf-8")
            return DEV_DONE

        with patch.object(nightly_loop.NightlyBatch, "agent", tamper):
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
            self.assertIn("外环托管", stderr.getvalue())
        self.assertEqual((self.wf / "prd.json").read_text(encoding="utf-8"), "invalid")
        self.assertIn("- [~] **A**", (self.wf / "TASKS.md").read_text(encoding="utf-8"))
        self.assertFalse((self.wf / "MORNING_REPORT.md").exists())
        self.assertEqual(len(list((self.wf / "logs").glob("conflict_*.md"))), 1)

    def test_fuse_denies_git_write_and_preserves_independent_task(self):
        self.init()
        self.tasks(dict(id="BAD", verify_cmd="git push origin main", max_rounds=1),
                   dict(id="WAIT", depends_on=["BAD"]), dict(id="GOOD", allow_empty_commit=True))

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                return DEV_DONE
            return REVIEW_PASS if stage == "code_review" else TEST_PASS

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        tasks = read_json(self.wf / "prd.json")["tasks"]
        self.assertEqual([task["status"] for task in tasks], ["blocked", "todo", "passed"])
        self.assertEqual(tasks[0]["rounds_used"], 1)
        audit = morning_report.audit_entries(self.wf / "logs/audit_permissions.log")
        self.assertEqual([(row["command"], row["color"]) for row in audit],
                         [("git push origin main", "red")])

    def test_batch_timeout_finalizes_reports_and_requeues_incomplete_task(self):
        self.init()
        self.tasks(dict(id="A"))

        def agent(batch, *args):
            (self.repo / "partial.txt").write_text("unfinished", encoding="utf-8")
            raise nightly_loop.BatchTimeout("达到批次总时长")

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual(task["status"], "todo")
        self.assertIn("达到批次总时长", task["last_error"])
        self.assertFalse(list_changed_files(self.repo))
        self.assertIn("- [ ] **A**", (self.wf / "TASKS.md").read_text(encoding="utf-8"))
        self.assertTrue((self.wf / "MORNING_REPORT.md").is_file())

    def test_paseo_async_schema_and_permissions(self):
        cfg = self.init()
        cfg["paseo"]["workspace_id"] = "ws-repo"
        calls = []
        # 0.19.1 CLI projection. The description is a justification rather than tool input.
        projected = {"id": "summary-only", "agentId": "agent-1", "agentShortId": "agent-1",
                     "name": "CodexBash", "description": "git status"}
        request_rows = [projected, *[
            dict(projected, id=key, input={"command": command, "cwd": str(self.repo)})
            for key, command in (("green", ["git", "status"]), ("red", "git push"),
                                 ("yellow", "python3 tests/x.py"))
        ], dict(projected, id="other", agentId="agent-2")]

        def paseo(_repo, *args, **kwargs):
            calls.append(args)
            self.assertEqual(kwargs["paseo"]["workspace_id"], "ws-repo")
            if args == ("status",):
                return DAEMON_A
            if args[:2] == ("workspace", "ls"):
                return [{"workspaceId": "ws-repo", "isolation": "local", "cwd": str(self.repo)}]
            if args[0] == "run":
                self.assertNotIn("--output-schema", args)
                self.assertEqual(args[args.index("--workspace") + 1], "ws-repo")
                self.assertIn('"required"', args[-1])
                return {"agentId": "agent-1"}
            if args[0] == "inspect":
                archived = ("archive", "agent-1") in calls
                poll = sum(call[0] == "inspect" for call in calls)
                state = "closed" if archived else ("initializing", "running", "idle")[min(poll, 3) - 1]
                return {"Status": state, "Cwd": str(self.repo), "PendingPermissions": [],
                        "Archived": archived}
            if args[:2] == ("permit", "ls"):
                return request_rows
            if args[0] == "logs":
                return {"items": [{"type": "assistant_message",
                                   "text": "说明\n```json\n" + json.dumps(DEV_DONE) + "\n```\n完成"}]}
            return {}

        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            with patch.object(nightly_loop, "sleep"):
                result = nightly_loop.run_session(self.repo, cfg, self.sandbox, {"id": "T1"},
                                                  "dev_selftest", "dev_primary", "task",
                                                  time.monotonic() + 5)
        self.assertEqual(result, DEV_DONE)
        self.assertIn(("permit", "allow", "agent-1", "green"), calls)
        self.assertIn(("permit", "deny", "agent-1", "red"), calls)
        self.assertIn(("permit", "deny", "agent-1", "yellow"), calls)
        self.assertIn(("permit", "deny", "agent-1", "summary-only"), calls)
        self.assertFalse(any("agent-2" in call for call in calls))
        self.assertEqual(calls[-2:], [("archive", "agent-1"), ("inspect", "agent-1")])
        self.assertEqual(sum(call[0] == "run" for call in calls), 1)
        audit = morning_report.audit_entries(self.wf / "logs/audit_permissions.log")
        self.assertEqual([row["color"] for row in audit], ["yellow", "green", "red", "yellow"])
        self.assertIn("缺少结构化原始命令", audit[0]["reason"])

    def test_paseo_json_option_precedes_prompt_separator(self):
        output = subprocess.CompletedProcess([], 0, '{"agentId":"agent-1"}', "")
        with patch.object(wf_common, "run_command", return_value=output) as run:
            value = wf_common.paseo_json(self.repo, "run", "--no-wait", "--", "prompt",
                                         paseo={"home": "/tmp/test-home", "host": "test.invalid"})
        self.assertEqual(value["agentId"], "agent-1")
        self.assertEqual(run.call_args[0][0],
                         ["paseo", "run", "--no-wait", "--home", "/tmp/test-home",
                          "--host", "test.invalid", "--json", "--", "prompt"])

    def test_session_timeout_stops_then_archives_and_blackbox_hides_source(self):
        cfg = self.init()
        cfg["limits"]["step_timeout_minutes"] = 0.002
        spec = self.tasks(dict(id="T1", allowed_paths=["src/secret.py"],
                               verify_cmd="python3 src/secret.py"))["tasks"][0]
        prompt = nightly_loop.task_prompt("blackbox_test", spec, "src/secret.py", cfg["remote_target"])
        self.assertNotIn("src/secret.py", prompt)
        calls = []

        def paseo(_repo, *args, **kwargs):
            calls.append(args)
            if args == ("status",):
                return DAEMON_A
            if args[0] == "run":
                return {"agentId": "agent-1"}
            if args[0] == "inspect":
                archived = ("archive", "agent-1") in calls
                return {"Status": "closed" if archived else "running", "Archived": archived,
                        "Cwd": str(self.repo)}
            if args[:2] == ("permit", "ls"):
                return []
            return {}

        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            with self.assertRaisesRegex(nightly_loop.PaseoFailure, "超时"):
                nightly_loop.run_session(self.repo, cfg, self.sandbox, spec, "blackbox_test",
                                         "blackbox_test", prompt, time.monotonic() + 5,
                                         workspace_id="test")
        self.assertEqual(calls[-3:], [("stop", "agent-1"), ("archive", "agent-1"),
                                      ("inspect", "agent-1")])

    def test_0191_closed_unknown_wrong_cwd_and_idle_without_reply(self):
        cfg = self.init()
        for case in ("closed", "unrecognized", "wrong-cwd", "idle"):
            with self.subTest(case=case):
                calls = []

                def paseo(_cwd, *args, **kwargs):
                    calls.append(args)
                    if args == ("status",):
                        return DAEMON_A
                    if args[0] == "run":
                        return {"agentId": "agent-1", "status": "created", "cwd": str(self.repo)}
                    if args[0] == "inspect":
                        archived = ("archive", "agent-1") in calls
                        return {"Id": "agent-1", "Name": "sample", "Provider": "codex",
                                "Status": "closed" if archived else "idle" if case == "wrong-cwd" else case,
                                "Archived": archived, "PendingPermissions": [],
                                "Cwd": str(self.sandbox if case == "wrong-cwd" else self.repo)}
                    if args[:2] == ("permit", "ls"):
                        return []
                    if args[0] == "logs":
                        return {"agentId": "agent-1", "items": []}
                    return {}

                with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
                    with patch.object(nightly_loop, "sleep") as sleep:
                        with self.assertRaises(nightly_loop.PaseoFailure) as exc:
                            nightly_loop.run_session(self.repo, cfg, self.sandbox, {"id": "A"},
                                                      "dev_selftest", "dev_primary", "task",
                                                      time.monotonic() + 5, workspace_id="repo")
                if case == "idle":
                    self.assertIn("缺少 JSON 回复", str(exc.exception))
                    self.assertEqual(sleep.call_count, 3)
                    self.assertEqual(sum(call[0] == "logs" for call in calls), 4)
                else:
                    sleep.assert_not_called()
                    self.assertNotIn(("permit", "ls"), calls)
                self.assertEqual(calls[-2:], [("archive", "agent-1"), ("inspect", "agent-1")])

    def test_cleanup_failure_does_not_replace_primary_error(self):
        cfg = self.init()
        calls = []

        def paseo(_cwd, *args, **kwargs):
            calls.append(args)
            if args == ("status",):
                return DAEMON_A
            if args[0] == "run":
                return {"agentId": "agent-1"}
            if args[0] == "archive":
                raise RuntimeError("archive transport down")
            return {"Id": "agent-1", "Status": "closed", "Archived": False}

        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            with self.assertRaisesRegex(nightly_loop.PaseoFailure, "closed") as exc:
                nightly_loop.run_session(self.repo, cfg, self.sandbox, {"id": "A"},
                                          "dev_selftest", "dev_primary", "task", time.monotonic() + 5,
                                          workspace_id="repo")
        self.assertNotIn("archive transport down", str(exc.exception))
        self.assertFalse(exc.exception.cleanup_verified)
        row = jsonl_records(self.wf / "logs/sessions.jsonl")[-1]
        self.assertIn("closed", row["error"])
        self.assertTrue(any("archive transport down" in error for error in row["cleanup_errors"]))

    def test_manual_yellow_policy_never_defers_summary_only_requests(self):
        cfg = self.init()
        cfg["permissions"]["yellow_policy_night"] = "manual"
        calls = []

        def paseo(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("permit", "ls"):
                sample = dict(agentId="agent", agentShortId="agent", name="CodexBash")
                return [dict(sample, id="summary", description="git status"),
                        dict(sample, id="raw", input={"command": "python3 tests/x.py"})]
            return {}

        nightly_loop.answer_permissions(paseo, self.repo, cfg, self.repo, self.sandbox,
                                        {"id": "A"}, "dev_selftest", "agent", lambda: 10, set())
        self.assertEqual(calls, [("permit", "ls"), ("permit", "deny", "agent", "summary")])
        self.assertEqual([row["action"] for row in jsonl_records(self.wf / "logs/audit_permissions.log")],
                         ["deny", "manual"])

    def test_0191_only_online_remote_passes_and_optional_target_can_be_skipped(self):
        cfg = self.init()
        cfg["remote_target"].update(enabled=True, host_label="build", server_id="srv-build")
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A", requires_target=True), dict(id="B"))
        host_state = "offline"
        enabled = True

        def paseo(_repo, *args, **kwargs):
            if args[0] == "status":
                return {"connectedDaemon": "reachable", "serverId": "srv-local",
                        "daemonVersion": "0.19.1"}
            if args[:2] == ("host", "ls"):
                return [{"registrationId": "reg-1", "label": "build", "serverId": "srv-build",
                         "status": host_state, "enabled": enabled}]
            return [{"provider": name, "enabled": "Enabled", "status": "available"}
                    for name in ("codex", "antigravity")]

        def result(**kwargs):
            checks = l0_preflight.preflight(self.repo, **kwargs)
            return next(row["status"] for row in checks if row["check"] == "remote_target")

        with patch.object(l0_preflight, "paseo_json", side_effect=paseo):
            for host_state in ("offline", "connecting", "error", "disabled"):
                with self.subTest(host_state=host_state):
                    self.assertEqual(result(), "skip")
                    self.assertEqual(result(require_target=True), "fail")
            host_state = "online"
            self.assertEqual(result(), "pass")
            enabled = False
            self.assertEqual(result(require_target=True), "fail")
            self.tasks(dict(id="A", requires_target=True), dict(id="B", depends_on=["A"]))
            self.assertEqual(result(), "fail")

    def test_configuration_rejects_placeholders_and_disabled_example_is_skipped(self):
        self.init()
        self.assertEqual(wf_common.config_files(self.repo)[1]["tasks"][0]["status"], "disabled")
        self.assertEqual(self.cli("nightly_loop.py", "--dry-run").returncode, 0)
        self.assertIn("- [-] **T01**", (self.wf / "logs/dry_run_TASKS.md").read_text(encoding="utf-8"))
        for fields, invalid in [
            ({"allowed_paths": []}, "allowed_paths"),
            ({"allowed_paths": ["."]}, "allowed_paths"),
            ({"acceptance": []}, "acceptance"),
            ({"verify_cmd": "echo 'replace with real verify command'"}, "verify_cmd"),
            ({"blackbox_entrypoint": " \t"}, "blackbox_entrypoint"),
        ]:
            with self.subTest(fields=fields):
                self.tasks(dict(id="A", **fields))
                with self.assertRaisesRegex(ValueError, invalid):
                    wf_common.config_files(self.repo)
        self.tasks(dict(id="A", allowed_paths=[], allow_full_repo=True))
        wf_common.config_files(self.repo)

    def test_pass_requires_executed_cases_and_no_failures(self):
        schema = read_json(SCHEMAS / "test_result.schema.json")
        validate_schema(TEST_PASS, schema)
        for result in (
            dict(TEST_PASS, cases=[]),
            dict(TEST_PASS, cases=[dict(name="invalid", result="fail", detail="not green")]),
            dict(TEST_PASS, cases=[dict(name="skip only", result="skip", detail="unavailable")]),
            dict(TEST_PASS, cases=[*TEST_PASS["cases"], dict(name="second", result="skip", detail="offline")]),
            dict(TEST_PASS, cases=[dict(name=" \t", result="pass", detail="run")]),
            dict(TEST_PASS, cases=[dict(name="ran", result="pass", detail="\n ")]),
            dict(TEST_PASS, failures=[dict(title="x", repro="x", expected="x", actual="y")]),
        ):
            with self.subTest(result=result):
                with self.assertRaisesRegex(ValueError, "实跑通过"):
                    validate_schema(result, schema)
        with self.assertRaisesRegex(ValueError, "唯一"):
            nightly_loop.extract_object('{} ' + json.dumps(TEST_PASS))
        with self.assertRaisesRegex(ValueError, "重复"):
            nightly_loop.extract_object('{"status":"fail","status":"pass"}')
        validate_schema(dict(TEST_PASS, status="skip", cases=[
            *TEST_PASS["cases"], dict(name="second", result="skip", detail="offline"),
        ]), schema)

    def test_empty_candidate_requires_explicit_permission(self):
        self.init()
        self.tasks(dict(id="A", max_rounds=1))
        head = git(self.repo, "rev-parse", "HEAD").stdout
        with patch.object(nightly_loop.NightlyBatch, "agent", return_value=DEV_DONE) as agent:
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
            self.assertEqual(agent.call_count, 1)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual(task["status"], "blocked")
        self.assertIn("禁止空提交", task["last_error"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout, head)

    def test_blackbox_workspace_and_parallel_sandboxes_are_independent(self):
        cfg = self.init()
        prd = self.tasks(dict(id="A", allowed_paths=["src/private.py"],
                             verify_cmd="python3 src/private.py", blackbox_entrypoint="service --help"))
        batch = nightly_loop.NightlyBatch(self.repo, cfg, prd, False, time.monotonic() + 8)
        batch.attempt = {"agent_label": "A_r1_sandbox"}
        calls = []
        runs = {}
        archived = set()
        engines = threading.Barrier(2, timeout=5)

        def paseo(cwd, *args, **kwargs):
            calls.append(args)
            if args == ("status",):
                return DAEMON_A
            if args[:2] == ("workspace", "ls"):
                return [{"workspaceId": "source", "cwd": str(self.repo)}]
            if args[:2] == ("workspace", "create"):
                self.assertEqual(cwd, Path(args[-1]))
                self.assertNotEqual(cwd, self.repo)
                return {"workspaceId": "blackbox", "cwd": str(cwd)}
            if args[:2] == ("workspace", "archive"):
                return {"status": "archived", "workspaceId": args[-1]}
            if args[0] == "run":
                workspace = args[args.index("--workspace") + 1]
                sandbox = args[args.index("--env") + 1].partition("=")[2]
                self.assertEqual(str(cwd), args[args.index("--cwd") + 1])
                runs[workspace] = (str(cwd), sandbox, args[-1])
                if workspace == "blackbox":
                    spec = read_json(cwd / "spec.json")
                    self.assertEqual(spec["blackbox_entrypoint"], "service --help")
                    for hidden in ("allowed_paths", "verify_cmd", str(self.repo), ".workflow/", "src/private.py"):
                        self.assertNotIn(hidden, args[-1])
                        self.assertNotIn(hidden, json.dumps(spec))
                engines.wait()
                return {"agentId": workspace}
            if args[0] == "archive":
                archived.add(args[1])
            if args[0] == "inspect":
                return {"Status": "idle", "Cwd": str(cwd), "Archived": args[1] in archived,
                        "PendingPermissions": [], "output": TEST_PASS}
            if args[:2] == ("permit", "ls"):
                return []
            return {}

        batch.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        prd["branch"] = current_branch(self.repo)
        task = prd["tasks"][0]
        task["log_path"] = "logs/parallel.md"
        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            batch.parallel_tests(task)
        self.assertNotEqual(runs["source"][1], runs["blackbox"][1])
        self.assertEqual(runs["source"][0], str(self.repo))
        self.assertEqual(runs["blackbox"][0], runs["blackbox"][1])
        self.assertIn(("workspace", "archive", "blackbox"), calls)
        self.assertFalse(Path(runs["blackbox"][0]).exists())

    def test_real_failure_precedes_target_skip_and_infra_failure_spares_round(self):
        self.init()
        self.tasks(dict(id="A", requires_target=True, allow_empty_commit=True))
        calls = []

        def agent(batch, task, stage, role, retries):
            calls.append(role)
            if stage == "dev_selftest":
                return DEV_DONE
            if stage == "code_review":
                return REVIEW_PASS
            if calls.count("dev_primary") == 1 and "dev_escalated" not in calls:
                return dict(TEST_PASS, status="fail" if stage == "whitebox_test" else "skip")
            raise nightly_loop.PaseoFailure("transport unreachable")

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with redirect_stderr(io.StringIO()) as output:
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        self.assertIn("transport unreachable", output.getvalue())
        self.assertEqual(calls.count("blackbox_test"), 2)
        self.assertIn("dev_escalated", calls)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("todo", 1))
        self.assertEqual(jsonl_records(self.wf / "logs/attempts.jsonl")[-1]["outcome"], "infra_error")

    def test_passed_commit_on_unrelated_branch_is_fatal_and_preserves_report(self):
        self.init()
        git(self.repo, "switch", "-c", "auto/nightly-other")
        git(self.repo, "commit", "--allow-empty", "-m", "different history")
        other = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "switch", "main")
        self.tasks(dict(id="A", status="passed", commit=other))
        report = self.wf / "MORNING_REPORT.md"
        report.write_text("last valid report", encoding="utf-8")
        result = self.cli("nightly_loop.py", "--skip-l0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("不是目标 HEAD 的祖先", result.stderr)
        self.assertEqual(current_branch(self.repo), "main")
        self.assertEqual(report.read_text(encoding="utf-8"), "last valid report")
        failure = [{"check": "remote_target", "status": "fail", "detail": "target offline"}]
        with patch.object(nightly_loop, "preflight", return_value=failure):
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(nightly_loop.main([str(self.repo), "--require-target"]), 1)
        self.assertIn("L0 失败", stderr.getvalue())
        self.assertEqual(report.read_text(encoding="utf-8"), "last valid report")

    def test_recover_commit_written_before_ledger_update(self):
        self.init()
        git(self.repo, "switch", "-c", "release")
        base = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.tasks(dict(id="A", allow_empty_commit=True))

        def agent(batch, task, stage, role, retries):
            return {"dev_selftest": DEV_DONE, "code_review": REVIEW_PASS}.get(stage, TEST_PASS)

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop.NightlyBatch, "pass_task", side_effect=OSError("interrupted")):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        before = read_json(self.wf / "prd.json")
        self.assertEqual((before["base_ref"], before["base_sha"]), ("release", base))
        self.assertEqual(before["tasks"][0]["status"], "running")
        commit = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        candidate_path = next((self.wf / "logs").glob("*_candidate.json"))
        summary = read_json(candidate_path)
        atomic_write_json(candidate_path, dict(summary, tree="a" * 40))
        result = self.cli("nightly_loop.py", "--recover")
        self.assertEqual(result.returncode, 1)
        self.assertIn("parent 或 tree", result.stderr)
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")
        atomic_write_json(candidate_path, summary)
        for _ in range(2):
            result = self.cli("nightly_loop.py", "--recover")
            self.assertEqual(result.returncode, 0, result.stderr)
        after = read_json(self.wf / "prd.json")
        self.assertEqual((after["tasks"][0]["status"], after["tasks"][0]["commit"]), ("passed", commit))
        self.assertEqual(jsonl_records(self.wf / "logs/attempts.jsonl")[-1]["outcome"], "recovered_passed")
        self.assertEqual(len((self.wf / "progress.txt").read_text(encoding="utf-8").splitlines()), 3)
        self.assertIn("git switch release", (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8"))

    def test_recover_stashes_staged_and_untracked_changes_then_requeues(self):
        self.init()
        self.tasks(dict(id="A"))

        def interrupted(batch, *args):
            (self.repo / "base.txt").write_text("staged", encoding="utf-8")
            git(self.repo, "add", "base.txt")
            (self.repo / "unfinished.txt").write_text("untracked", encoding="utf-8")
            raise KeyboardInterrupt

        with patch.object(nightly_loop.NightlyBatch, "agent", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        result = self.cli("nightly_loop.py", "--recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("todo", 0))
        record = jsonl_records(self.wf / "logs/attempts.jsonl")[-1]
        self.assertEqual(record["outcome"], "recovered_todo")
        self.assertEqual(git(self.repo, "show", record["stash_sha"] + ":base.txt").stdout, "staged")
        self.assertEqual(git(self.repo, "show", record["stash_sha"] + "^3:unfinished.txt").stdout, "untracked")
        self.assertFalse(list_changed_files(self.repo))
        self.assertIn("- [ ] **A**", (self.wf / "TASKS.md").read_text(encoding="utf-8"))

    def test_recover_stops_known_orphan_before_stashing(self):
        self.init()
        self.tasks(dict(id="A"))

        labels = []

        def interrupted(batch, *args):
            (self.repo / "base.txt").write_text("dirty", encoding="utf-8")
            labels.append(batch.attempt["agent_label"] + "-dev_selftest")
            append_log(self.wf / "logs/sessions.jsonl", json.dumps({
                "agent_label": labels[-1], "agent_id": "live", "workspace_id": "repo",
                "server_id": "srv_A",
                "batch_id": batch.prd["batch_id"], "event": "launched", "cleanup_verified": False,
            }))
            raise KeyboardInterrupt

        with patch.object(nightly_loop.NightlyBatch, "agent", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        calls = []

        def paseo(_repo, *args, **kwargs):
            calls.append(args)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "dirty")
            if args == ("status",):
                return DAEMON_A
            if args[0] == "ls":
                return [{"id": "live", "workspaceId": "repo", "status": "running",
                         "labels": {"workflow-attempt": labels[-1]}, "archivedAt": None}]
            return {"Status": "closed", "Archived": True}

        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 0)
        self.assertEqual(calls, [("status",),
                                 ("ls", "--global", "--all", "--label", "workflow-attempt=" + labels[-1]),
                                 ("stop", "live"), ("archive", "live"), ("inspect", "live")])
        self.assertFalse(list_changed_files(self.repo))

    def test_candidate_change_between_review_and_commit_is_fatal(self):
        self.init()
        self.tasks(dict(id="A"))
        head = git(self.repo, "rev-parse", "HEAD").stdout

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("reviewed", encoding="utf-8")
            return {"dev_selftest": DEV_DONE, "code_review": REVIEW_PASS}.get(stage, TEST_PASS)

        commit = nightly_loop.NightlyBatch.commit_task

        def changed(batch, task):
            (self.repo / "base.txt").write_text("unreviewed", encoding="utf-8")
            return commit(batch, task)

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop.NightlyBatch, "commit_task", changed):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout, head)
        self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "unreviewed")
        self.assertEqual(len(list((self.wf / "logs").glob("conflict_*.md"))), 1)

    def test_deadline_between_rounds_stashes_dirty_tree_and_keeps_round_count(self):
        self.init()
        self.tasks(dict(id="A"))
        record = nightly_loop.NightlyBatch.record_attempt

        def deadline(batch, outcome, **fields):
            record(batch, outcome, **fields)
            if outcome == "code_failure":
                batch.deadline = time.monotonic() - 1

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("dirty", encoding="utf-8")
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject")

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop.NightlyBatch, "record_attempt", deadline):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("todo", 1))
        self.assertFalse(list_changed_files(self.repo))
        self.assertEqual(jsonl_records(self.wf / "logs/attempts.jsonl")[-1]["outcome"], "timeout")

    def test_launch_without_response_is_durable_and_recover_checks_ownership(self):
        self.init()
        self.tasks(dict(id="A"))
        session_path = self.wf / "logs/sessions.jsonl"
        launch = []

        def agent(batch, task, stage, role, retries):
            (self.repo / "base.txt").write_text("before reply loss", encoding="utf-8")
            return nightly_loop.run_session(
                self.repo, batch.cfg, self.sandbox, dict(task, _batch_id=batch.prd["batch_id"]),
                stage, role, "work", batch.deadline, workspace_id="ws-repo",
                agent_label=batch.attempt["agent_label"] + "-" + stage,
            )

        def lost_reply(_repo, *args, **kwargs):
            if args == ("status",):
                return DAEMON_A
            self.assertEqual(args[0], "run")
            row = jsonl_records(session_path)[-1]
            self.assertEqual((row["event"], row["agent_id"], row["cleanup_verified"]),
                             ("launching", "", False))
            self.assertEqual((row["workspace_id"], row["task_id"], row["stage"]),
                             ("ws-repo", "A", "dev_selftest"))
            self.assertEqual(row["server_id"], "srv_A")
            self.assertIn("workflow-attempt=" + row["agent_label"], args)
            launch.append(row)
            raise TimeoutError("reply lost")

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop, "paseo_json", side_effect=lost_reply):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        self.assertEqual(jsonl_records(session_path)[-1]["agent_id"], "")
        label = launch[0]["agent_label"]
        lookup = ("ls", "--global", "--all", "--label", "workflow-attempt=" + label)
        calls = []
        scenario = "transport"

        def paseo(_repo, *args, **kwargs):
            calls.append(args)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "before reply loss")
            if args == ("status",):
                return DAEMON_A
            if args == lookup:
                if scenario == "transport":
                    raise RuntimeError("list transport failed")
                return [
                    {"id": "first", "workspaceId": "ws-repo", "status": "running",
                     "labels": {"workflow-attempt": label}, "archivedAt": None},
                    {"agentId": "second", "workspaceId": "wrong" if scenario == "forged" else "ws-repo",
                     "status": "running", "labels": {"workflow-attempt": label}, "archivedAt": None},
                ]
            if args[0] == "inspect":
                return {"Status": "running" if scenario == "still-running" else "closed",
                        "Archived": scenario != "still-running"}
            return {}

        with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
            for scenario in ("transport", "forged", "still-running"):
                with self.subTest(scenario=scenario):
                    calls.clear()
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 1)
                    if scenario != "still-running":
                        self.assertEqual(calls, [("status",), lookup])
                    self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")
                    self.assertEqual(git(self.repo, "stash", "list").stdout, "")
                    self.assertIn("base.txt", list_changed_files(self.repo))
            scenario = "verified"
            calls.clear()
            self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 0)
        self.assertEqual(calls, [("status",), lookup] + [
            (command, agent_id) for agent_id in ("first", "second")
            for command in ("stop", "archive", "inspect")
        ])
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "todo")
        self.assertTrue(jsonl_records(session_path)[-1]["cleanup_verified"])

    def test_recover_empty_agent_list_confirms_launch_without_id(self):
        self.init()
        self.tasks(dict(id="A"))

        def interrupted(batch, *args):
            append_log(self.wf / "logs/sessions.jsonl", json.dumps({
                "event": "launching", "agent_id": "", "workspace_id": "repo",
                "server_id": "srv_A",
                "agent_label": batch.attempt["agent_label"] + "-dev_selftest",
                "batch_id": batch.prd["batch_id"], "cleanup_verified": False,
            }))
            raise KeyboardInterrupt

        with patch.object(nightly_loop.NightlyBatch, "agent", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        with patch.object(nightly_loop, "paseo_json", side_effect=[DAEMON_A, []]) as call:
            self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 0)
        self.assertEqual([item.args[1:4] for item in call.call_args_list],
                         [("status",), ("ls", "--global", "--all")])
        row = jsonl_records(self.wf / "logs/sessions.jsonl")[-1]
        self.assertEqual((row["agent_id"], row["cleanup_verified"]), ("", True))

    def test_recover_refuses_empty_list_from_another_daemon(self):
        self.init()
        self.tasks(dict(id="A"))
        session_path = self.wf / "logs/sessions.jsonl"

        def interrupted(batch, *args):
            (self.repo / "base.txt").write_text("orphan changes", encoding="utf-8")
            append_log(session_path, json.dumps({
                "event": "launching", "agent_id": "", "workspace_id": "repo",
                "server_id": "srv_A", "agent_label": batch.attempt["agent_label"] + "-dev_selftest",
                "batch_id": batch.prd["batch_id"], "cleanup_verified": False,
            }))
            raise KeyboardInterrupt

        with patch.object(nightly_loop.NightlyBatch, "agent", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        original = jsonl_records(session_path)[0]
        before = (self.wf / "prd.json").read_bytes()
        for recorded, connected, error in (
            ("srv_A", "srv_B", "serverId 不匹配"),
            ("srv_A", None, "未返回有效的 serverId"),
            (None, "srv_A", "缺少原 Paseo daemon 的 server_id"),
        ):
            with self.subTest(recorded=recorded, connected=connected):
                row = dict(original)
                if recorded is None:
                    del row["server_id"]
                session_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
                with patch.object(nightly_loop, "paseo_json", side_effect=[
                    dict(DAEMON_A, serverId=connected), [],
                ]) as call:
                    with patch.object(nightly_loop.NightlyBatch, "quarantine") as quarantine:
                        with redirect_stderr(io.StringIO()) as stderr:
                            self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 1)
                        quarantine.assert_not_called()
                self.assertIn(error, stderr.getvalue())
                self.assertEqual([item.args[1:] for item in call.call_args_list], [("status",)])
                self.assertEqual((self.wf / "prd.json").read_bytes(), before)
                self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")
                self.assertEqual(jsonl_records(session_path), [row])
                self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "orphan changes")
                self.assertEqual(git(self.repo, "stash", "list").stdout, "")

    def test_launch_requires_server_id_before_calling_run(self):
        cfg = self.init()
        with patch.object(nightly_loop, "paseo_json",
                          return_value={"connectedDaemon": "reachable"}) as call:
            with self.assertRaisesRegex(nightly_loop.PaseoFailure, "未返回有效的 serverId"):
                nightly_loop.run_session(self.repo, cfg, self.sandbox, {"id": "A"},
                                          "dev_selftest", "dev_primary", "work",
                                          time.monotonic() + 10, workspace_id="repo")
        self.assertEqual([item.args[1:] for item in call.call_args_list], [("status",)])
        self.assertFalse((self.wf / "logs/sessions.jsonl").exists())

    def test_parallel_cleanup_failure_prevents_stash_for_all_primary_errors(self):
        self.init()
        both_errors = []
        original = nightly_loop.NightlyBatch.parallel_tests

        def capture(batch, task):
            try:
                return original(batch, task)
            except Exception as exc:
                both_errors.append(exc)
                raise

        with patch.object(nightly_loop.NightlyBatch, "parallel_tests", capture):
            for primary, code in ((nightly_loop.PaseoFailure, 1), (nightly_loop.BatchTimeout, 2),
                                  (nightly_loop.WorkspaceChanged, 1)):
                with self.subTest(primary=primary):
                    self.tasks(dict(id="A"))
                    (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
                    calls = []

                    def agent(batch, task, stage, role, retries):
                        calls.append(stage)
                        if stage == "dev_selftest":
                            (self.repo / "base.txt").write_text("frozen", encoding="utf-8")
                            return DEV_DONE
                        if stage == "code_review":
                            return REVIEW_PASS
                        if stage == "blackbox_test":
                            fault = primary("black box failed")
                            fault.cleanup_verified = True
                        else:
                            fault = nightly_loop.PaseoFailure("white box cleanup unconfirmed")
                            fault.cleanup_verified = False
                        raise fault

                    with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                        with patch.object(nightly_loop.NightlyBatch, "quarantine") as quarantine:
                            with redirect_stderr(io.StringIO()):
                                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), code)
                            quarantine.assert_not_called()
                    self.assertIsInstance(both_errors[-1], primary)
                    self.assertIs(both_errors[-1].cleanup_verified, False)
                    self.assertEqual(set(calls), {"dev_selftest", "code_review", "blackbox_test", "whitebox_test"})
                    self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")
                    self.assertIn("base.txt", list_changed_files(self.repo))

    def test_recover_rejects_wrong_attempt_parent_and_missing_record(self):
        self.init()
        self.tasks(dict(id="A"))

        with patch.object(nightly_loop.NightlyBatch, "agent", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        journal = self.wf / "logs/attempts.jsonl"
        attempt_id = jsonl_records(journal)[-1]["attempt_id"]
        git(self.repo, "commit", "--allow-empty", "-m", "[wf-task:A]", "-m", "[wf-attempt:other]")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        atomic_write_json(self.wf / "logs" / (attempt_id + "_candidate.json"), {"tree": tree})
        checks = [("HEAD 已变化", None), ("parent 或 tree", attempt_id), ("缺少对应的尝试记录", "missing")]
        for message, marker in checks:
            with self.subTest(message=message):
                if marker == attempt_id:
                    git(self.repo, "commit", "--allow-empty", "-m", "[wf-task:A]",
                        "-m", "[wf-attempt:{}]".format(attempt_id))
                if marker == "missing":
                    journal.unlink()
                result = self.cli("nightly_loop.py", "--recover")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                task = read_json(self.wf / "prd.json")["tasks"][0]
                self.assertEqual((task["status"], task["commit"]), ("running", ""))

    def test_recover_requires_frozen_tree_even_when_commit_identity_matches(self):
        self.init()
        self.tasks(dict(id="A"))
        with patch.object(nightly_loop.NightlyBatch, "agent", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main([str(self.repo), "--skip-l0"])
        journal = self.wf / "logs/attempts.jsonl"
        attempt = jsonl_records(journal)[-1]
        git(self.repo, "commit", "--allow-empty", "-m", "[wf-task:A]",
            "-m", "[wf-attempt:{}]".format(attempt["attempt_id"]))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^").stdout.strip(), attempt["base_head"])
        candidate = self.wf / "logs" / (attempt["attempt_id"] + "_candidate.json")
        self.assertFalse(candidate.exists())
        (self.repo / "base.txt").write_text("keep this work", encoding="utf-8")
        before = (self.wf / "prd.json").read_bytes()
        for content, error in (
            (None, "无法读取冻结候选摘要"),
            ("invalid JSON", "无法读取冻结候选摘要"),
            ('{"tree":""}', "冻结候选摘要的 tree 无效"),
        ):
            with self.subTest(content=content):
                if content is not None:
                    candidate.write_text(content, encoding="utf-8")
                with patch.object(nightly_loop.NightlyBatch, "pass_task") as passed:
                    with patch.object(nightly_loop.NightlyBatch, "quarantine") as quarantine:
                        with redirect_stderr(io.StringIO()) as stderr:
                            self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 1)
                        quarantine.assert_not_called()
                    passed.assert_not_called()
                self.assertIn(error, stderr.getvalue())
                self.assertEqual((self.wf / "prd.json").read_bytes(), before)
                self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")
                self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "keep this work")
                self.assertEqual(jsonl_records(journal)[-1], attempt)

    def test_passed_without_commit_is_rejected_even_if_empty_commit_allowed(self):
        self.init()
        self.tasks(dict(id="A", status="passed", commit="", allow_empty_commit=True))
        result = self.cli("nightly_loop.py", "--skip-l0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("合法的 commit SHA", result.stderr)
        self.assertEqual(current_branch(self.repo), "main")

    def test_existing_nightly_branch_does_not_guess_base_and_disabled_dependency_is_partial(self):
        self.init()
        self.tasks(dict(id="A", status="disabled"), dict(id="B", depends_on=["A"]))
        git(self.repo, "switch", "-c", "auto/nightly-legacy")
        result = self.cli("nightly_loop.py", "--skip-l0")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(read_json(self.wf / "prd.json")["base_ref"], "")
        report = (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8")
        self.assertIn("请人工指定目标合入分支", report)
        self.assertIn("B → A (DISABLED)", report)
        self.assertNotIn("git switch main", report)

    def test_offline_target_never_launches_and_independent_tasks_finish(self):
        cfg = self.init()
        cfg["remote_target"].update(enabled=True, host_label="remote", server_id="srv-remote")
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="TARGET", requires_target=True), dict(id="WAIT", depends_on=["TARGET"]),
                   dict(id="LOCAL", allow_empty_commit=True))
        calls = []

        def agent(batch, task, stage, role, retries):
            calls.append(task["id"])
            return {"dev_selftest": DEV_DONE, "code_review": REVIEW_PASS}.get(stage, TEST_PASS)

        def paseo(_repo, *args, **kwargs):
            if args == ("status",):
                return {"connectedDaemon": "reachable"}
            if args == ("provider", "ls"):
                return [{"provider": name, "status": "available"} for name in ("codex", "antigravity")]
            self.assertEqual(args, ("host", "ls"))
            return [{"serverId": "srv-remote", "label": "remote", "enabled": True, "status": "offline"}]

        with patch.object(l0_preflight, "paseo_json", side_effect=paseo):
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo)]), 2)
        tasks = read_json(self.wf / "prd.json")["tasks"]
        self.assertEqual([task["status"] for task in tasks], ["blocked_env", "todo", "passed"])
        self.assertEqual(tasks[0]["rounds_used"], 0)
        self.assertIn("L0 预检目标离线", tasks[0]["last_error"])
        self.assertEqual(calls, ["LOCAL"] * 4)

    def test_wrong_tree_created_during_commit_is_not_marked_passed(self):
        self.init()
        self.tasks(dict(id="A"))

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("approved", encoding="utf-8")
            return {"dev_selftest": DEV_DONE, "code_review": REVIEW_PASS}.get(stage, TEST_PASS)

        def alter_index(repo, *args, **kwargs):
            if args[0] == "commit":
                (repo / "base.txt").write_text("different tree", encoding="utf-8")
                git(repo, "add", "base.txt")
            return git(repo, *args, **kwargs)

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop, "git", side_effect=alter_index):
                with redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        self.assertIn("parent 或 tree", output.getvalue())
        self.assertIn("[wf-task:A]", git(self.repo, "log", "-1", "--format=%s").stdout)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["commit"]), ("running", ""))
        self.assertEqual((self.wf / "progress.txt").read_text(encoding="utf-8"), "")

    def test_quarantine_records_matching_attempt_even_when_another_stash_is_newer(self):
        self.init()
        self.tasks(dict(id="A", max_rounds=1))

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("attempt changes", encoding="utf-8")
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject")

        def shared_stash(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if args[:2] == ("stash", "push"):
                (repo / "unrelated.txt").write_text("unrelated changes", encoding="utf-8")
                git(repo, "stash", "push", "-u", "-m", "unrelated")
            return result

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            with patch.object(nightly_loop, "git", side_effect=shared_stash):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        latest = jsonl_records(self.wf / "logs/attempts.jsonl")[-1]
        self.assertNotEqual(latest["stash_sha"], git(self.repo, "rev-parse", "refs/stash").stdout.strip())
        self.assertEqual(git(self.repo, "show", latest["stash_sha"] + ":base.txt").stdout, "attempt changes")

    def test_same_root_new_scenarios_pass_all_gates(self):
        cfg = self.init()
        cfg["models"]["dev_escalated"]["provider"] = "codex/gpt-6.3-astra"
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A"), dict(id="B", depends_on=["A"], allow_empty_commit=True))
        calls = []
        def agent(batch, task, stage, role, retries):
            number = task["rounds_used"]
            calls.append((task["id"], number, stage))
            if task["id"] == "A":
                if stage == "dev_selftest":
                    if number > 5:
                        self.assertEqual((self.repo / "base.txt").read_text(), str(number - 1))
                        self.assertIn("issue_review", nightly_loop.task_prompt(
                            stage, task, retries, batch.cfg["remote_target"]))
                    (self.repo / "base.txt").write_text(str(number))
                if stage == "code_review" and number <= 5:
                    issue = dict(severity="major", location="base.txt", problem="loss", fix_suggestion="fix")
                    return dict(REVIEW_PASS, verdict="reject", issues=[issue, issue])
                if stage == "whitebox_test" and number == 6:
                    return dict(TEST_PASS, status="fail", failures=[
                        dict(title="second", repro="cmd", expected="1", actual="0")])
                if stage == "issue_review":
                    self.assertEqual(role, "arch_review")
                    self.assertEqual(json.loads(retries)["tree"], batch.candidate["tree"])
                    count = len(json.loads(retries)["findings"])
                    self.assertEqual(count, 2 if number <= 5 else 1)
                    return dict(summary="confirmed", decisions=[
                        dict(index=i, root="same", scenario="case-%d-%d" % (number,i), progress="different trigger", kind="new_scenario",
                             evidence="repro", repair="fix", test="regression") for i in range(1,count+1)])
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        a, b = wf_common.config_files(self.repo)[1]["tasks"]
        self.assertEqual((a["rounds_used"], a["status"], b["status"]), (7, "passed", "passed"))
        self.assertEqual(len(a["specialist"]["extensions"]), 2)
        self.assertIn("按进展返工 2/2", (self.wf / "TASKS.md").read_text())
        for stage in ("dev_selftest", "code_review", "blackbox_test", "whitebox_test"):
            self.assertIn(("A", 7, stage), calls)
        self.assertEqual(len(git(self.repo, "stash", "list").stdout.splitlines()), 2)

    def test_progress_repair_ceiling_and_multi_digit_replay(self):
        self.init()
        self.tasks(dict(id="A"))
        rounds = []
        def agent(batch, task, stage, role, retries):
            number = task["rounds_used"]
            if stage == "dev_selftest":
                rounds.append(number)
                if number > 5:
                    self.assertEqual((self.repo / "base.txt").read_text(), str(number-1))
                (self.repo / "base.txt").write_text(str(number))
            if stage == "code_review":
                return dict(REVIEW_PASS, verdict="reject", issues=[
                    dict(severity="major", location="f", problem="loss", fix_suggestion="fix")])
            if stage == "issue_review":
                return dict(summary="progress", decisions=[
                    dict(index=1, root="same", scenario="append", progress="branch %d fixed" % number,
                         kind="partial_progress", evidence="cmd", repair="fix", test="test")])
            return passing_agent(batch, task, stage, role, retries)
        args = [str(self.repo), "--skip-l0"]
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main(args), 2)
            self.assertEqual(nightly_loop.main(args), 2)
        task = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((task["rounds_used"], task["status"]), (12, "blocked"))
        self.assertEqual(rounds, list(range(1, 13)))
        self.assertEqual(len(task["specialist"]["extensions"]), 7)
        self.assertFalse(list_changed_files(self.repo))

    def test_legacy_block_reassessed_once_on_original_candidate(self):
        cfg = self.init()
        cfg["limits"]["new_issue_rounds"] = 0
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A"))
        calls = []
        def agent(batch, task, stage, role, retries):
            n = task["rounds_used"]
            if stage == "dev_selftest":
                calls.append(n)
                if n == 6:
                    self.assertEqual((self.repo / "base.txt").read_text(), "r5")
                (self.repo / "base.txt").write_text("r%d" % n)
            if stage == "code_review" and n <= 5:
                return dict(REVIEW_PASS, verdict="reject", issues=[
                    dict(severity="blocker", location="f", problem="loss", fix_suggestion="fix")])
            if stage == "issue_review":
                self.assertFalse(batch.task_changes())
                self.assertEqual(n, 5)
                return dict(summary="different path", decisions=[
                    dict(index=1, root="identity", scenario="append", progress="delete fixed",
                         kind="new_scenario", evidence="cmd", repair="fix", test="test")])
            return passing_agent(batch, task, stage, role, retries)
        args = [str(self.repo), "--skip-l0"]
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main(args), 2)
            cfg["limits"]["new_issue_rounds"] = 7
            atomic_write_json(self.wf / "workflow.json", cfg)
            self.assertEqual(nightly_loop.main(args + ["--reassess", "A"]), 0)
            self.assertEqual(nightly_loop.main(args + ["--reassess", "A"]), 1)
        self.assertEqual(calls, list(range(1, 7)))

    def test_supplement_and_overdesign_only_recheck_without_new_round(self):
        self.init()
        self.tasks(dict(id="A"))
        calls = Counter()
        def agent(batch, task, stage, role, retries):
            calls[stage] += 1
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("same candidate")
            if stage == "code_review" and calls[stage] <= 2:
                return dict(REVIEW_PASS, verdict="reject", issues=[
                    dict(severity="major", location="f", problem="extra", fix_suggestion="fix")])
            if stage == "issue_review":
                kind = "overdesign" if calls[stage] == 1 else "evidence_gap"
                return dict(summary="recheck", decisions=[
                    dict(index=1, root="evidence", scenario="check", progress="no code needed",
                         kind=kind, evidence="report", repair="test", test="test")])
            if stage == "evidence_test":
                self.assertEqual(role, "whitebox_test")
                return dict(DEV_DONE, verify_commands=[dict(cmd="test",exit_code=0,summary="passed")])
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        task = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((task["rounds_used"], task["status"]), (1, "passed"))
        self.assertEqual(calls, Counter(dev_selftest=1, code_review=3, issue_review=2,
                                         blackbox_test=1, whitebox_test=1, evidence_test=1))

    def test_supplement_offline_is_retried_and_refunded(self):
        self.init()
        self.tasks(dict(id="A", requires_target=True))
        calls = []
        def agent(batch, task, stage, role, retries):
            calls.append(stage)
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("new")
                return dict(DEV_DONE, status="blocked", missing_evidence=True)
            self.assertEqual(stage, "evidence_test")
            return dict(DEV_DONE, status="blocked_env")
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        t = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((t["rounds_used"],t["status"]), (0,"blocked_env"))
        self.assertEqual(calls, ["dev_selftest","evidence_test","evidence_test"])
        self.assertFalse(list_changed_files(self.repo))

    def test_repeated_scope_disagreement_does_not_bypass_gates(self):
        self.init()
        self.tasks(dict(id="A"))
        calls = Counter()
        def agent(batch, task, stage, role, retries):
            calls[stage] += 1
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("new")
                return DEV_DONE
            if stage == "code_review":
                return dict(REVIEW_PASS, verdict="reject", issues=[
                    dict(severity="major", location="file", problem="scope", fix_suggestion="expand")])
            self.assertEqual(stage, "issue_review")
            return dict(summary="extra", decisions=[
                dict(index=1, root="scope", scenario="extra", progress="advisory", kind="overdesign",
                     evidence="outside scope", repair="none", test="none")])
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        t = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((t["rounds_used"], t["status"], t["commit"]), (1,"blocked",""))
        self.assertEqual(calls, Counter(dev_selftest=1, code_review=2, issue_review=2))

    def test_supplement_cannot_change_source(self):
        self.init()
        self.tasks(dict(id="A"))
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("initial")
                return dict(DEV_DONE, status="blocked", missing_evidence=True)
            self.assertEqual(stage, "evidence_test")
            (self.repo / "base.txt").write_text("illegal change")
            return DEV_DONE
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        self.assertEqual((self.repo / "base.txt").read_text(), "illegal change")
        self.assertFalse(read_json(self.wf / "prd.json")["tasks"][0]["commit"])

    def test_progress_is_per_scenario_and_consecutive(self):
        def check(previous=None, tree="t", **changes):
            item = dict(index=1, root="identity", scenario="remove", kind="new_scenario",
                        progress="different path", evidence="loss", repair="pin", test="regression")
            item.update(changes)
            return nightly_loop.assess_progress([dict(severity="major")],
                dict(summary="verified", decisions=[item]), previous or {}, tree)
        first = check()
        self.assertEqual(first["action"], "repair")
        second = check(first, kind="stalled")
        self.assertEqual(second["scenarios"]["identity/remove"], 1)
        self.assertEqual(check(second, kind="stalled")["action"], "pause")
        self.assertEqual(check(second, kind="new_required")["action"], "pause")
        self.assertEqual(check(second, kind="partial_progress")["action"], "pause")
        partial = check(second, tree="fixed", kind="partial_progress")
        self.assertEqual(partial["scenarios"]["identity/remove"], 0)
        self.assertEqual(check(second, scenario="append")["action"], "repair")
        for kind, action in (("overdesign", "rereview"), ("uncertain", "hold"),
                             ("evidence_gap", "evidence"), ("design_blocked", "design")):
            self.assertEqual(check(kind=kind)["action"], action)
        for invalid in (dict(progress=""), dict(evidence=" "), dict(test=""), dict(index=3)):
            self.assertEqual(check(**invalid)["action"], "hold")
        self.assertEqual(nightly_loop.material_findings(dict(last_error="timeout")), [])
        cfg = self.init()
        cfg["limits"]["new_issue_rounds"] = 8
        atomic_write_json(self.wf / "workflow.json", cfg)
        with self.assertRaisesRegex(ValueError, "new_issue_rounds"):
            wf_common.config_files(self.repo)

    def test_two_unproductive_rounds_pause_even_with_budget(self):
        self.init()
        self.tasks(dict(id="A"))
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text(str(task["rounds_used"]))
            if stage == "code_review":
                return dict(REVIEW_PASS, verdict="reject", issues=[
                    dict(severity="blocker", location="file", problem="loss", fix_suggestion="repair")])
            if stage == "issue_review":
                return dict(summary="trigger", decisions=[
                    dict(index=1, root="same", scenario="remove", progress="no change", kind="new_required", evidence="cmd", repair="fix", test="test")])
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        task = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((task["rounds_used"], task["status"]), (3, "blocked"))
        self.assertIn("连续两轮无进展", task["last_error"])
        self.assertFalse(list_changed_files(self.repo))

    def test_evidence_is_copied_before_agent_sandbox_cleanup(self):
        cfg = self.init()
        cfg["artifacts"] = {"A": {"reports": ["windows.json", "trace.log"]}}
        prd = self.tasks(dict(id="A"))
        batch = nightly_loop.NightlyBatch(self.repo, cfg, prd, False, time.monotonic() + 10)
        batch.attempt = dict(agent_label="A_r1_handoff")
        batch.workspace_id = "source"
        used = []
        def dev(repo, config, sandbox, task, stage, role, prompt, *args, **kwargs):
            used.append(sandbox)
            self.assertIn("windows.json", prompt)
            (sandbox / "windows.json").write_text('{"status":"pass"}')
            if len(used) == 1:
                (sandbox / "trace.log").write_text("runner success")
            return DEV_DONE
        with patch.object(nightly_loop, "run_session", dev):
            result = batch.agent(prd["tasks"][0], "dev_selftest", "dev_primary", "")
            self.assertEqual(result["status"], "done")
            self.assertFalse(used[0].exists())
            self.assertEqual(batch.evidence["trace.log"]["content"], "runner success")
            result = batch.agent(prd["tasks"][0], "dev_selftest", "dev_primary", "")
            self.assertEqual(result["status"], "blocked")

    def test_report_retention_and_public_artifact_boundaries(self):
        import hashlib
        sandbox = self.sandbox
        cfg = self.init()
        prd = self.tasks(dict(id="A", allowed_paths=["base.txt", "app.exe"]))
        t = prd["tasks"][0]
        data = b'{"status":"pass"}\r\n'
        (sandbox / "run.json").write_bytes(data)
        (sandbox / "link.log").symlink_to(sandbox / "run.json")
        for name in ("link.log", "../run.json", "run.missing"):
            with self.assertRaises((OSError, ValueError)):
                nightly_loop.collect_evidence(sandbox, [name])
        (sandbox / "large.log").write_bytes(b"x" * 524289)
        with self.assertRaises(ValueError):
            nightly_loop.collect_evidence(sandbox, ["large.log"])
        os.link(sandbox / "large.log", sandbox / "other.log")
        with self.assertRaises(ValueError):
            nightly_loop.read_artifact(sandbox / "other.log", 600000)
        b = nightly_loop.NightlyBatch(self.repo, cfg, prd, False, time.monotonic() + 10)
        b.head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        prd["branch"] = current_branch(self.repo)
        b.start_attempt(t, 1)
        b.evidence = nightly_loop.collect_evidence(sandbox, ["run.json"])
        (sandbox / "run.json").unlink()
        (self.repo / "base.txt").write_text("change")
        b.freeze_candidate(t)
        manifest = read_json(b.candidate["path"].with_suffix(".json"))
        self.assertEqual(manifest["evidence"]["run.json"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(manifest["evidence"]["run.json"]["content"].encode(), data)
        (self.repo / "app.exe").write_bytes(b"fixture")
        nightly_loop.provide_entrypoints(self.repo, sandbox, t, ["app.exe"])
        self.assertEqual((sandbox / "app.exe").read_bytes(), b"fixture")
        for path in ("../app.exe", ".workflow/prd.json", "base.txt", "src/secret.exe"):
            with self.assertRaises(ValueError):
                nightly_loop.provide_entrypoints(self.repo, sandbox, t, [path])

    def test_specialist_fifth_round_covers_all_gates(self):
        cfg = self.init(quota=True)
        cfg["models"]["dev_escalated"]["provider"] = "codex/gpt-6.3-astra"
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A"), dict(id="B", depends_on=["A"], allow_empty_commit=True))
        calls = []
        def agent(batch, task, stage, role, retries):
            n = task["rounds_used"]
            calls.append((task["id"], n, stage))
            if task["id"] == "A" and stage == "dev_selftest":
                if n >= 4:
                    self.assertEqual(role, "dev_escalated")
                    self.assertEqual(batch.dev_model["provider"], "codex/gpt-6.3-astra")
                    self.assertIn("fix issue #3", retries)
                    if n == 5:
                        self.assertIn("fix issue #4", retries)
                    self.assertIn("Astra 专项攻坚", nightly_loop.task_prompt(
                        stage, task, retries, batch.cfg["remote_target"]))
                (self.repo / "base.txt").write_text("draft " + str(n))
            if task["id"] == "A" and stage == "code_review" and n < 5:
                return dict(REVIEW_PASS, verdict="reject", summary="fix issue #" + str(n))
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(wf_common, "paseo_json", return_value=quota_sample()), \
             patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        _, prd = wf_common.config_files(self.repo)
        a, b = prd["tasks"]
        self.assertEqual((a["status"], a["rounds_used"], a["max_rounds"]), ("passed", 5, 3))
        self.assertEqual(b["status"], "passed")
        for stage in ("dev_selftest", "code_review", "blackbox_test", "whitebox_test"):
            self.assertIn(("A", 5, stage), calls)
        self.assertEqual(git(self.repo, "show", a["commit"] + ":base.txt").stdout, "draft 5")
        for f in ("TASKS.md", "MORNING_REPORT.md"):
            self.assertIn("Astra 专项攻坚 2/2", (self.wf / f).read_text())

    def test_specialist_reopens_legacy_block_only_once(self):
        cfg = self.init()
        cfg["limits"].pop("specialist_rounds")
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A", rounds_used=2), dict(id="B", depends_on=["A"]))
        seen = []
        def agent(batch, task, stage, role, retries):
            n = task["rounds_used"]
            if stage == "dev_selftest":
                seen.append(n)
                if n == 3:
                    (self.repo / "base.txt").write_text("original")
                else:
                    self.assertIn("third review", retries)
                    self.assertEqual((self.repo / "base.txt").read_text(), "original")
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject", summary="third review")
        args = [str(self.repo), "--skip-l0"]
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main(args), 2)
            self.assertEqual(seen, [3])
            cfg["limits"]["specialist_rounds"] = 2
            atomic_write_json(self.wf / "workflow.json", cfg)
            self.assertEqual(nightly_loop.main(args + ["--start-specialist", "A"]), 2)
            self.assertEqual(nightly_loop.main(args + ["--start-specialist", "A"]), 1)
            self.assertEqual(nightly_loop.main(args), 2)
        self.assertEqual(seen, [3, 4, 5])
        a, b = wf_common.config_files(self.repo)[1]["tasks"]
        self.assertEqual((a["status"], a["rounds_used"], b["status"]), ("blocked", 5, "todo"))
        self.assertFalse(list_changed_files(self.repo))
        self.assertEqual(len(git(self.repo, "stash", "list").stdout.splitlines()), 2)

    def test_specialist_never_bypasses_design_hold_or_model_guard(self):
        cfg = self.init()
        self.tasks(dict(id="A", rounds_used=2))
        def agent(batch, task, stage, role, retries):
            if stage == "design_review":
                return dict(verdict="review_required", summary="review", evidence="verified",
                            alternative="change scope", impact="scope")
            return dict(DEV_DONE, status="design_blocked")
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual(task["status"], "review_required")
        self.assertNotIn("specialist", task)
        self.tasks(dict(id="A", rounds_used=2, allow_empty_commit=True))
        cfg["models"]["dev_escalated"] = cfg["models"]["dev_primary"].copy()
        atomic_write_json(self.wf / "workflow.json", cfg)
        def reject(batch, task, stage, role, retries):
            return DEV_DONE if stage == "dev_selftest" else dict(REVIEW_PASS, verdict="reject")
        with patch.object(nightly_loop.NightlyBatch, "agent", reject):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("blocked", 3))
        self.assertNotIn("specialist", task)
        cfg["limits"]["specialist_rounds"] = 3
        atomic_write_json(self.wf / "workflow.json", cfg)
        with self.assertRaisesRegex(ValueError, "specialist_rounds"):
            wf_common.config_files(self.repo)

    def test_specialist_quota_refund_preserves_two_round_cap(self):
        self.codex_reset_project()
        self.tasks(dict(id="A", rounds_used=2, allow_empty_commit=True))
        calls = []
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                n = task["rounds_used"]
                calls.append(n)
                if n == 4 and calls.count(4) == 1:
                    raise nightly_loop.QuotaExhausted("usage limit", "codex", stage)
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject", summary="one more regression")
        with patch.object(wf_common, "paseo_json", return_value=quota_sample()), \
             patch.object(nightly_loop, "sleep"), \
             patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertEqual(calls, [3, 4, 4, 5])
        self.assertEqual(wf_common.config_files(self.repo)[1]["tasks"][0]["rounds_used"], 5)

    def test_specialist_recovers_after_third_rejection_without_refund(self):
        self.init()
        self.tasks(dict(id="A", rounds_used=2))
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("third candidate")
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject", summary="review findings")
        def crash(batch, outcome, **fields):
            original(batch, outcome, **fields)
            if outcome == "code_failure":
                raise KeyboardInterrupt()
        original = nightly_loop.NightlyBatch.record_attempt
        args = [str(self.repo), "--skip-l0"]
        with patch.object(nightly_loop.NightlyBatch, "agent", agent), \
             patch.object(nightly_loop.NightlyBatch, "record_attempt", crash):
            with self.assertRaises(KeyboardInterrupt):
                nightly_loop.main(args)
        self.assertEqual(nightly_loop.main(args + ["--recover"]), 0)
        a = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((a["rounds_used"], a["status"]), (3, "todo"))
        def specialist(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                self.assertEqual(task["rounds_used"], 4)
                self.assertIn("review findings", retries)
                self.assertEqual((self.repo / "base.txt").read_text(), "third candidate")
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", specialist):
            self.assertEqual(nightly_loop.main(args), 0)
        self.assertEqual(wf_common.config_files(self.repo)[1]["tasks"][0]["rounds_used"], 4)

    def codex_reset_project(self):
        cfg = self.init(quota=True)
        for role in ("code_review", "blackbox_test", "whitebox_test", "arch_review"):
            cfg["models"][role] = cfg["models"]["dev_primary"].copy()
        cfg["quota"]["manual_reset_wait_minutes"] = 30
        atomic_write_json(self.wf / "workflow.json", cfg)
        return cfg

    def test_early_poll_shows_wait_and_resumes_before_scheduled_reset(self):
        self.init(quota=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        def verify_wait(seconds):
            self.assertEqual(seconds, 180)
            self.assertIn("等待额度恢复", (self.wf / "PROGRESS.html").read_text())
            self.assertIn("额度休眠", (self.wf / "TASKS.md").read_text())
        samples = [quota_sample(codex_5h=0, codex_reset="2026-12-08T04:30:00Z"), quota_sample()]
        with patch.object(wf_common, "paseo_json", side_effect=samples), \
             patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}), \
             patch.object(nightly_loop, "sleep", side_effect=verify_wait) as wait, \
             patch.object(nightly_loop.NightlyBatch, "agent", passing_agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        wait.assert_called_once()
        self.assertNotIn("等待额度恢复", (self.wf / "PROGRESS.html").read_text())

    def test_paseo_021_error_is_last_assistant_item(self):
        error = "[System Error] You’ve hit your usage limit. Please try again later."
        def detail(kind, text):
            def call(*args, **kwargs):
                if "--filter" in args:
                    return {"items": []}
                return {"items": [{"item": {"type": kind, "text": text}}]}
            return nightly_loop.session_error(call, "review", {}, "error", lambda: 3)
        self.assertRegex(detail("assistant_message", error), nightly_loop.QUOTA_ERROR)
        self.assertEqual(detail("assistant_message", "example: " + error), "error")
        self.assertEqual(detail("tool_call", error), "error")
        self.assertEqual(detail("assistant_message", "[System Error] service down"), "error")
        with self.assertRaisesRegex(RuntimeError, "usage limit"):
            nightly_loop.session_result(None, "review", dict(output=error), 1)

    def test_manual_reset_recovers_review_without_rewriting_candidate(self):
        self.codex_reset_project()
        self.tasks(dict(id="A", allowed_paths=["base.txt", "new.txt"], rounds_used=2))
        stages = []
        def agent(batch, task, stage, role, retries):
            stages.append(stage)
            if stage == "dev_selftest":
                self.assertEqual(role, "dev_escalated")
                (self.repo / "new.txt").write_text("candidate\n")
                (self.repo / "base.txt").unlink()
            elif stage == "code_review":
                self.assertEqual((self.repo / "new.txt").read_text(), "candidate\n")
                self.assertFalse((self.repo / "base.txt").exists())
                if stages.count(stage) == 1:
                    raise nightly_loop.QuotaExhausted("usage limit", "codex", stage)
            return passing_agent(batch, task, stage, role, retries)

        samples = [quota_sample(), quota_sample(codex_5h=0, codex_reset="2026-12-08T04:00:00Z"),
                   RuntimeError("transient"), quota_sample(codex_weekly=0), quota_sample(codex_5h=98)]
        with patch.object(wf_common, "paseo_json", side_effect=samples), \
             patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}), \
             patch.object(nightly_loop, "sleep") as wait, \
             patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        self.assertEqual([c.args[0] for c in wait.call_args_list], [180, 180, 180])
        self.assertEqual(stages.count("dev_selftest"), 1)
        self.assertEqual(stages.count("code_review"), 2)
        self.assertEqual(stages.count("whitebox_test"), 1)
        self.assertEqual(stages.count("blackbox_test"), 1)
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["rounds_used"], 3)
        self.assertIn("额度复核通过", (self.wf / "MORNING_REPORT.md").read_text())
        self.assertIn("day-night-workflow", git(self.repo, "stash", "list").stdout)

    def test_manual_weekly_pause_has_a_hard_limit(self):
        cfg = self.codex_reset_project()
        cfg["quota"]["max_sleep_minutes"] = 4
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A"))
        with patch.object(wf_common, "paseo_json", return_value=quota_sample(codex_weekly=0)), \
             patch.object(nightly_loop, "sleep") as wait, \
             patch.object(nightly_loop.NightlyBatch, "agent") as agent:
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertIn("额度暂停", (self.wf / "PROGRESS.html").read_text())
        self.assertIn("Codex 额度未确认恢复", (self.wf / "TASKS.md").read_text())
        self.assertEqual([c.args[0] for c in wait.call_args_list], [180, 60])
        agent.assert_not_called()
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["rounds_used"], 0)

    def test_manual_reset_primary_developer_retries_same_provider_once(self):
        self.codex_reset_project()
        self.tasks(dict(id="A"))
        roles = []
        def agent(batch, task, stage, role, retries):
            roles.append(role)
            raise nightly_loop.QuotaExhausted("usage limit", "codex", stage)
        with patch.object(wf_common, "paseo_json", side_effect=[
                quota_sample(), quota_sample(codex_5h=0, codex_reset=None), quota_sample()]), \
             patch.object(nightly_loop, "sleep") as wait, \
             patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertEqual(roles, ["dev_primary", "dev_primary"])
        wait.assert_called_once_with(180)
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["rounds_used"], 0)

    def test_explicit_resume_review_after_process_exit(self):
        self.init()
        self.tasks(dict(id="A"))
        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("first candidate\n")
                return DEV_DONE
            raise nightly_loop.PaseoFailure("session error")
        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        prior = jsonl_records(self.wf / "logs/attempts.jsonl")[-1]
        self.assertEqual(prior["outcome"], "infra_error")
        stages = []
        def retry(batch, task, stage, role, retries):
            stages.append(stage)
            self.assertEqual((self.repo / "base.txt").read_text(), "first candidate\n")
            return passing_agent(batch, task, stage, role, retries)
        with patch.object(nightly_loop.NightlyBatch, "agent", retry):
            args = [str(self.repo), "--skip-l0", "--resume-candidate"]
            self.assertEqual(nightly_loop.main(args + ["not-the-last-attempt"]), 1)
            self.assertEqual(nightly_loop.main(args + [prior["attempt_id"]]), 0)
        self.assertEqual(stages[0], "code_review")
        self.assertNotIn("dev_selftest", stages)
        self.assertEqual(git(self.repo, "show", "HEAD:base.txt").stdout, "first candidate\n")

    def test_resume_candidate_tolerates_umask_group_write_bit(self):
        self.assertEqual(
            nightly_loop.canonical_file_digest([0o100644, "abc"]),
            nightly_loop.canonical_file_digest([0o100664, "abc"]),
        )
        self.assertNotEqual(
            nightly_loop.canonical_file_digest([0o100644, "abc"]),
            nightly_loop.canonical_file_digest([0o100755, "abc"]),
        )
        self.assertNotEqual(
            nightly_loop.canonical_file_digest([0o100644, "abc"]),
            nightly_loop.canonical_file_digest(["link", "abc"]),
        )

    def test_recover_preserves_resumable_candidate_after_unconfirmed_review_launch(self):
        self.init()
        self.tasks(dict(id="A"))

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("reviewed candidate\n")
                return DEV_DONE
            fault = nightly_loop.PaseoFailure("code_review · Authentication required")
            fault.cleanup_verified = False
            raise fault

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 1)
        prior = jsonl_records(self.wf / "logs/attempts.jsonl")[-1]
        self.assertEqual(prior["outcome"], "cleanup_unconfirmed")
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")

        self.assertEqual(nightly_loop.main([str(self.repo), "--recover"]), 0)
        recovered = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((recovered["status"], recovered["rounds_used"]), ("todo", 0))
        self.assertEqual(recovered["stages"]["dev_selftest"], "pass")
        self.assertEqual(recovered["current_stage"], "code_review")
        self.assertFalse(list_changed_files(self.repo))

        stages = []
        def retry(batch, task, stage, role, retries):
            stages.append(stage)
            self.assertEqual((self.repo / "base.txt").read_text(), "reviewed candidate\n")
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(nightly_loop.NightlyBatch, "agent", retry):
            self.assertEqual(nightly_loop.main([
                str(self.repo), "--skip-l0", "--resume-candidate", prior["attempt_id"]
            ]), 0)
        self.assertEqual(stages[0], "code_review")
        self.assertNotIn("dev_selftest", stages)
        self.assertEqual(git(self.repo, "show", "HEAD:base.txt").stdout, "reviewed candidate\n")

    def test_quota_configuration_defaults_and_number_validation(self):
        cfg = self.init()
        del cfg["quota"]
        path = self.wf / "workflow.json"
        atomic_write_json(path, cfg)
        defaults = read_json(TEMPLATES / "workflow.json.tmpl")["quota"]
        self.assertTrue(defaults["enabled"])
        self.assertEqual(wf_common.config_files(self.repo)[0]["quota"], defaults)
        cfg["quota"] = {"min_5h_remaining_pct": 5.5}
        atomic_write_json(path, cfg)
        self.assertEqual(wf_common.config_files(self.repo)[0]["quota"],
                         dict(defaults, min_5h_remaining_pct=5.5))
        for key, value in (("min_weekly_remaining_pct", 101), ("reset_buffer_seconds", -1),
                           ("max_sleep_minutes", float("inf")), ("min_5h_remaining_pct", True),
                           ("gemini_assist_lead_pct", float("nan")), ("enabled", 1)):
            with self.subTest(key=key, value=value):
                cfg["quota"] = {key: value}
                path.write_text(json.dumps(cfg), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "quota\\." + key):
                    wf_common.config_files(self.repo)

    def test_usage_refresh_forwards_connection_and_only_uses_gemini_windows(self):
        output = subprocess.CompletedProcess([], 0, json.dumps(quota_sample()), "")
        with patch.object(wf_common, "run_command", return_value=output) as command:
            windows, warnings = wf_common.read_quota_usage(
                self.repo, {"home": str(self.sandbox), "host": "localhost:6767"}, 10
            )
        self.assertEqual(command.call_args.args[0], [
            "paseo", "usage", "--refresh", "--home", str(self.sandbox), "--host", "localhost:6767", "--json",
        ])
        self.assertEqual(warnings, [])
        self.assertEqual(windows["antigravity"]["weekly"], (75, None))
        self.assertEqual(windows["antigravity"]["five_hour"][0], 71)
        reset = datetime(2026, 12, 8, 1, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(windows["codex"]["five_hour"], (80, reset))

    def test_codex_only_night_ignores_exhausted_gemini_windows(self):
        cfg = self.init(quota=True)
        for role in ("code_review", "blackbox_test", "whitebox_test"):
            cfg["models"][role] = cfg["models"]["dev_primary"].copy()
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A", allow_empty_commit=True), dict(id="B", rounds_used=1, allow_empty_commit=True))
        sample = quota_sample(gemini_5h=0, gemini_weekly=0)
        with patch.object(wf_common, "paseo_json", return_value=sample):
            with patch.object(nightly_loop, "sleep") as sleep:
                with patch.object(nightly_loop.NightlyBatch, "agent", passing_agent):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                sleep.assert_not_called()
        self.assertEqual([t["status"] for t in read_json(self.wf / "prd.json")["tasks"]], ["passed", "passed"])

    def test_weekly_quota_pauses_before_starting_and_reports_the_reason(self):
        self.init(quota=True)
        self.tasks(dict(id="A"))
        payload = quota_sample(codex_5h=0, gemini_weekly=5)
        payload[1]["report"]["status"] = "unavailable"
        with patch.object(wf_common, "paseo_json", return_value=payload):
            with patch.object(nightly_loop.NightlyBatch, "agent") as agent:
                with patch.object(nightly_loop, "sleep") as sleep:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                    sleep.assert_not_called()
                agent.assert_not_called()
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 0))
        self.assertIn("周额度耗尽已安全暂停：antigravity 剩余 5%", prd["stop_reason"])
        report = (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8")
        self.assertIn(prd["stop_reason"], report)
        self.assertIn("**额度暂停**", report)
        self.assertFalse((self.wf / "logs/attempts.jsonl").exists())

    def test_five_hour_quota_waits_until_latest_reset_with_buffer_and_refreshes(self):
        self.init(quota=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        initial = quota_sample(codex_5h=5, gemini_5h=3, gemini_reset="2026-12-08T01:02:00Z")

        def wait_for_reset(seconds):
            self.assertEqual(seconds, 180)
            prd = read_json(self.wf / "prd.json")
            self.assertIn("额度休眠", prd["stop_reason"])
            self.assertEqual(prd["tasks"][0]["status"], "todo")

        with patch.object(wf_common, "paseo_json", side_effect=[initial, quota_sample()]) as usage:
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep", side_effect=wait_for_reset) as sleep:
                    with patch.object(nightly_loop.NightlyBatch, "agent", passing_agent):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        sleep.assert_called_once_with(180)
        self.assertEqual(usage.call_count, 2)
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("passed", 1))
        report = (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8")
        self.assertIn("额度休眠", report)
        self.assertIn("额度复核通过", report)

    def test_five_hour_quota_pauses_when_wait_exceeds_batch_deadline(self):
        self.init(quota=True)
        self.tasks(dict(id="A"))
        sample = quota_sample(codex_5h=0)
        with patch.object(wf_common, "paseo_json", return_value=sample) as usage:
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop.NightlyBatch, "agent") as agent:
                    with patch.object(nightly_loop, "sleep") as sleep:
                        with redirect_stderr(io.StringIO()):
                            self.assertEqual(nightly_loop.main([
                                str(self.repo), "--skip-l0", "--max-hours", "0.01",
                            ]), 2)
                    sleep.assert_not_called()
                agent.assert_not_called()
        self.assertEqual(usage.call_count, 1)
        prd = read_json(self.wf / "prd.json")
        self.assertEqual(prd["tasks"][0]["status"], "todo")
        self.assertIn("批次截止时间", prd["stop_reason"])

    def test_quota_still_low_after_sleep_leaves_task_todo(self):
        self.init(quota=True)
        self.tasks(dict(id="A"))
        samples = [quota_sample(codex_5h=5), quota_sample(codex_5h=4)]
        with patch.object(wf_common, "paseo_json", side_effect=samples) as usage:
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep") as sleep:
                    with patch.object(nightly_loop.NightlyBatch, "agent") as agent:
                        with redirect_stderr(io.StringIO()):
                            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                    agent.assert_not_called()
        sleep.assert_called_once_with(150)
        self.assertEqual(usage.call_count, 2)
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 0))
        self.assertIn("唤醒后未确认额度恢复", prd["stop_reason"])

    def test_escalation_uses_codex_above_floor_even_below_reserve(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        routes = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                routes.append((role, batch.dev_model["provider"]))
            if stage == "code_review" and len(routes) == 1:
                return dict(REVIEW_PASS, verdict="reject")
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(cursor_plan=80), quota_sample(codex_5h=19.9, cursor_plan=80),
        ]):
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        self.assertEqual(routes, [("dev_primary", "codex/gpt-6.2-sol"), ("dev_escalated", "codex/gpt-6.2-astra")])
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["rounds_used"], 2)

    def test_transient_quota_query_failure_warns_and_dry_run_does_not_query(self):
        self.init(quota=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        with patch.object(wf_common, "paseo_json", side_effect=TimeoutError("usage refresh timeout")) as usage:
            with patch.object(nightly_loop.NightlyBatch, "agent", passing_agent):
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0", "--dry-run"]), 0)
                usage.assert_not_called()
                self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        usage.assert_called_once()
        report = (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8")
        self.assertIn("paseo usage 刷新失败", report)

    def test_runtime_429_waits_then_reruns_same_round_after_quarantine(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=1))
        roles, calls = [], []

        def session_paseo(_repo, *args, **kwargs):
            calls.append(args)
            if args[0] == "status":
                return DAEMON_A
            if args[0] == "run":
                return {"agentId": "limited"}
            if args[0] == "inspect":
                return {"Status": "error", "Archived": ("archive", "limited") in calls}
            if args[0] == "logs":
                return {"items": [{"type": "error", "message": "HTTP 429: rate limit reached"}]}
            return {}

        def agent(batch, task, stage, role, retries):
            if stage != "dev_selftest":
                return passing_agent(batch, task, stage, role, retries)
            roles.append(role)
            if len(roles) == 1:
                (self.repo / "base.txt").write_text("interrupted work", encoding="utf-8")
                return nightly_loop.run_session(
                    self.repo, batch.cfg, self.sandbox, dict(task, _batch_id=batch.prd["batch_id"]),
                    stage, role, "work", batch.deadline, workspace_id="repo",
                    agent_label=batch.attempt["agent_label"] + "-dev",
                )
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "base\n")
            (self.repo / "base.txt").write_text("completed work", encoding="utf-8")
            return DEV_DONE

        def wait_for_quota(_seconds):
            task = read_json(self.wf / "prd.json")["tasks"][0]
            self.assertEqual((task["status"], task["rounds_used"]), ("todo", 0))

        samples = [quota_sample(cursor_plan=88), quota_sample(codex_5h=0, gemini_5h=0, cursor_plan=88),
                   quota_sample(cursor_plan=88)]
        with patch.object(wf_common, "paseo_json", side_effect=samples) as usage:
            with patch.object(nightly_loop, "paseo_json", side_effect=session_paseo):
                with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                    with patch.object(nightly_loop, "sleep", side_effect=wait_for_quota) as sleep:
                        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        sleep.assert_called_once_with(150)
        self.assertEqual(usage.call_count, 3)
        self.assertIn(("logs", "limited", "--filter", "errors", "--tail", "20"), calls)
        self.assertIn(("archive", "limited"), calls)
        self.assertEqual(roles, ["dev_primary", "dev_primary"])
        log = jsonl_records(self.wf / "logs/attempts.jsonl")
        exhausted = next(row for row in log if row["outcome"] == "quota_exhausted")
        self.assertEqual(git(self.repo, "show", exhausted["stash_sha"] + ":base.txt").stdout,
                         "interrupted work")
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("passed", 1))
        self.assertTrue(jsonl_records(self.wf / "logs/sessions.jsonl")[-1]["cleanup_verified"])

    def test_runtime_quota_without_reset_pauses_with_refunded_round(self):
        self.init(quota=True)
        self.tasks(dict(id="A", max_rounds=1))

        def agent(batch, task, stage, role, retries):
            (self.repo / "base.txt").write_text("stash this", encoding="utf-8")
            raise nightly_loop.PaseoFailure("provider quota exhausted")

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(), quota_sample(codex_5h=0, codex_reset=None),
        ]) as usage:
            with patch.object(nightly_loop, "sleep") as sleep:
                with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertEqual(usage.call_count, 2)
        sleep.assert_not_called()
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 0))
        self.assertIn("无可用且本轮未尝试的通道", prd["stop_reason"])
        self.assertEqual(list_changed_files(self.repo), [])
        self.assertEqual(git(self.repo, "show", "stash@{0}:base.txt").stdout, "stash this")

    def test_runtime_quota_keeps_running_when_cleanup_is_unconfirmed(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A"))
        calls = []

        def session_paseo(_repo, *args, **kwargs):
            calls.append(args[0])
            if args[0] == "status":
                return DAEMON_A
            return {"error": "429 RESOURCE_EXHAUSTED"}

        def agent(batch, task, stage, role, retries):
            (self.repo / "base.txt").write_text("preserve dirty tree", encoding="utf-8")
            return nightly_loop.run_session(
                self.repo, batch.cfg, self.sandbox, dict(task, _batch_id=batch.prd["batch_id"]),
                stage, role, "work", batch.deadline, workspace_id="repo",
                agent_label=batch.attempt["agent_label"] + "-dev",
            )

        with patch.object(wf_common, "paseo_json", return_value=quota_sample(cursor_plan=90)) as usage:
            with patch.object(nightly_loop, "paseo_json", side_effect=session_paseo):
                with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                    with patch.object(nightly_loop.NightlyBatch, "quarantine") as quarantine:
                        with redirect_stderr(io.StringIO()):
                            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                        quarantine.assert_not_called()
        self.assertEqual(calls, ["status", "run"])
        usage.assert_called_once()
        prd = read_json(self.wf / "prd.json")
        self.assertEqual(prd["tasks"][0]["status"], "running")
        self.assertIn("会话清理未确认", prd["stop_reason"])
        self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "preserve dirty tree")
        entry = jsonl_records(self.wf / "logs/sessions.jsonl")[-1]
        self.assertFalse(entry["cleanup_verified"])
        self.assertIn("RESOURCE_EXHAUSTED", entry["error"])

    def test_parallel_quota_preserves_sibling_cleanup_failure(self):
        self.init(quota=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        calls = []

        def agent(batch, task, stage, role, retries):
            calls.append(stage)
            if stage == "blackbox_test":
                raise nightly_loop.QuotaExhausted("HTTP 429")
            if stage == "whitebox_test":
                exc = nightly_loop.PaseoFailure("archive not confirmed")
                exc.cleanup_verified = False
                raise exc
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", return_value=quota_sample()) as usage:
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with patch.object(nightly_loop.NightlyBatch, "quarantine") as quarantine:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                    quarantine.assert_not_called()
        usage.assert_called_once()
        self.assertEqual(set(calls), {"dev_selftest", "code_review", "blackbox_test", "whitebox_test"})
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["status"], "running")

    def test_cursor_plan_quota_prefers_plan_usage_and_supports_legacy_window(self):
        sample = quota_sample(cursor_plan=5)
        windows, warnings = wf_common.parse_quota_usage(sample)
        self.assertEqual(warnings, [])
        reset = datetime(2026, 12, 8, 1, 1, 30, tzinfo=timezone.utc)
        self.assertEqual(windows["cursor"], {"plan": (5, reset)})
        sample[-1]["report"]["windows"].pop()
        windows, warnings = wf_common.parse_quota_usage(sample)
        self.assertEqual(warnings, [])
        self.assertEqual(windows["cursor"], {"plan": (95, None)})

    def test_development_route_watermarks_and_gemini_review_gate(self):
        cfg = self.init(cursor=True)
        for role, c5, cw, g5, gw, cursor, expected in (
            ("dev_primary", 80, 80, 71, 75, 80, "dev_primary"),
            ("dev_primary", 60, 80, 90, 75, 80, "dev_gemini"),
            ("dev_primary", 30, 80, 55, 75, 80, "dev_gemini"),
            ("dev_primary", 30, 80, 35, 75, 80, "dev_cursor"),
            ("dev_primary", 30, 80, 35, 75, 5, "dev_primary"),
            ("dev_primary", 5, 80, 95, 90, 80, "dev_cursor"),
            ("dev_primary", 55, 5, 95, 90, 80, "dev_cursor"),
            ("dev_primary", 5, 80, 95, 90, 5, None),
            ("dev_escalated", 30, 80, 55, 75, 80, "dev_escalated"),
            ("dev_escalated", 5, 80, 95, 90, 80, None),
            ("dev_escalated", 80, 5, 95, 90, 80, None),
            ("dev_escalated", 5, 80, 95, 90, 5, None),
        ):
            with self.subTest(role=role, codex=c5, codex_weekly=cw, gemini=g5, cursor=cursor):
                windows, _ = wf_common.parse_quota_usage(quota_sample(
                    codex_5h=c5, codex_weekly=cw, gemini_5h=g5, gemini_weekly=gw, cursor_plan=cursor,
                ))
                self.assertEqual(nightly_loop.select_dev_route(role, cfg, windows), expected)
        windows, _ = wf_common.parse_quota_usage(quota_sample(codex_5h=5, gemini_5h=95, cursor_plan=80))
        self.assertIsNone(nightly_loop.select_dev_route(
            "dev_primary", cfg, windows, available={"codex", "antigravity"},
        ))
        self.assertIsNone(nightly_loop.select_review_route(cfg["model_fallbacks"]["dev_gemini"], cfg, windows))

    def test_configuration_rejects_grok_for_review_test_and_escalation_roles(self):
        cfg = self.init(cursor=True)
        self.assertNotIn("review_cursor", cfg["model_fallbacks"])
        path = self.wf / "workflow.json"
        for section, role in (
            ("models", "code_review"), ("models", "arch_review"), ("models", "blackbox_test"),
            ("models", "whitebox_test"), ("models", "dev_escalated"),
            ("model_fallbacks", "review_codex"),
        ):
            with self.subTest(role=role):
                original = cfg[section][role]["provider"]
                cfg[section][role]["provider"] = "cursor/GrOk-4.7"
                atomic_write_json(path, cfg)
                with self.assertRaisesRegex(ValueError, role + " 禁止使用 Grok"):
                    wf_common.config_files(self.repo)
                cfg[section][role]["provider"] = original

    def test_night_models_and_fallbacks_reject_claude_on_all_channels(self):
        cfg = self.init(cursor=True)
        path = self.wf / "workflow.json"
        self.assertTrue(validate_no_claude(cfg))
        parsed, _ = wf_common.config_files(self.repo)
        self.assertEqual(parsed["model_fallbacks"]["dev_cursor"]["provider"], "cursor/grok-4.7")
        original = cfg["model_fallbacks"]["dev_cursor"]["provider"]
        for provider in ("cursor", "codex", "antigravity"):
            with self.subTest(provider=provider):
                cfg["model_fallbacks"]["dev_cursor"]["provider"] = provider + "/ClAuDe-test"
                atomic_write_json(path, cfg)
                with self.assertRaisesRegex(ValueError, "model_fallbacks.*禁止配置 Claude"):
                    wf_common.config_files(self.repo)
        cfg["model_fallbacks"]["dev_cursor"]["provider"] = original
        del cfg["model_fallbacks"]
        del cfg["quota"]["min_cursor_remaining_pct"]
        atomic_write_json(path, cfg)
        parsed, _ = wf_common.config_files(self.repo)
        self.assertEqual(parsed["model_fallbacks"], {})
        self.assertEqual(parsed["quota"]["min_cursor_remaining_pct"], 5)
        cfg["quota"]["min_cursor_remaining_pct"] = 100.1
        atomic_write_json(path, cfg)
        with self.assertRaisesRegex(ValueError, "quota.min_cursor_remaining_pct"):
            wf_common.config_files(self.repo)

    def test_l0_checks_cursor_as_primary_and_checks_extra_fallbacks_separately(self):
        cfg = self.init(quota=True, cursor=True)
        self.tasks(dict(id="A"))
        cursor_status = "available"

        def paseo(_repo, *args, **kwargs):
            if args == ("status",):
                return DAEMON_A
            self.assertEqual(args, ("provider", "ls"))
            return [
                {"provider": name, "status": "available", "enabled": "Enabled"}
                for name in ("codex", "antigravity")
            ] + [{"provider": "cursor", "status": cursor_status, "enabled": "Enabled",
                  "modes": "Agent, Plan, Ask"}]

        with patch.object(l0_preflight, "paseo_json", side_effect=paseo):
            checks = {row["check"]: row for row in l0_preflight.preflight(self.repo)}
            self.assertEqual(checks["providers"]["status"], "pass")
            self.assertEqual(checks["fallback_providers"]["status"], "pass")
            cursor_status = "unavailable"
            checks = {row["check"]: row for row in l0_preflight.preflight(self.repo)}
            self.assertEqual(checks["providers"]["status"], "pass")
            self.assertEqual(checks["fallback_providers"]["status"], "skip")
            primary = cfg["models"]["dev_primary"]
            cfg["models"]["dev_primary"] = cfg["model_fallbacks"]["dev_cursor"]
            atomic_write_json(self.wf / "workflow.json", cfg)
            checks = {row["check"]: row for row in l0_preflight.preflight(self.repo)}
            self.assertEqual(checks["providers"]["status"], "fail")
            cfg["models"]["dev_primary"] = primary
            atomic_write_json(self.wf / "workflow.json", cfg)
            with patch.object(wf_common, "paseo_json", return_value=quota_sample(
                codex_weekly=5, cursor_plan=95,
            )):
                with patch.object(nightly_loop.NightlyBatch, "agent") as agent:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo)]), 2)
                    agent.assert_not_called()
        self.assertIn("周额度耗尽", read_json(self.wf / "prd.json")["stop_reason"])

    def test_dispatch_uses_gemini_with_cross_family_review_and_astra_for_retry(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", allow_empty_commit=True), dict(id="B", allow_empty_commit=True))
        launches, results = [], {}
        archived = set()
        lock = threading.Lock()

        def paseo(cwd, *args, **kwargs):
            if args == ("status",):
                return DAEMON_A
            if args[:2] == ("workspace", "ls"):
                return [{"workspaceId": "source", "cwd": str(self.repo)}]
            if args[:2] == ("workspace", "create"):
                return {"workspaceId": "blackbox", "cwd": str(cwd)}
            if args[:2] == ("workspace", "archive"):
                return {"status": "archived", "workspaceId": args[-1]}
            if args[0] == "run":
                options = dict(zip(args, args[1:]))
                stage = next(name for name in wf_common.STAGES if "-" + name + "-" in options["--title"])
                with lock:
                    launches.append((stage, options["--provider"], options["--thinking"], options["--mode"]))
                    agent_id = "agent-" + str(len(launches))
                    result = passing_agent(None, None, stage, None, None)
                    if stage == "code_review" and sum(row[0] == stage for row in launches) in {1, 3}:
                        result = dict(REVIEW_PASS, verdict="reject")
                    results[agent_id] = result
                return {"agentId": agent_id}
            if args[0] == "archive":
                archived.add(args[1])
            if args[0] == "inspect":
                return {"Status": "idle", "Cwd": str(cwd), "Archived": args[1] in archived,
                        "PendingPermissions": [], "output": results[args[1]]}
            if args[:2] == ("permit", "ls"):
                return []
            return {}

        samples = [
            quota_sample(cursor_plan=5),
            quota_sample(codex_5h=30, cursor_plan=92),
            quota_sample(codex_5h=60, gemini_5h=90, cursor_plan=91),
            quota_sample(codex_5h=60, gemini_5h=90, cursor_plan=91),
            quota_sample(codex_5h=30, cursor_plan=90),
        ]
        with patch.object(wf_common, "paseo_json", side_effect=samples) as usage:
            with patch.object(nightly_loop, "paseo_json", side_effect=paseo):
                with patch.object(nightly_loop, "sleep") as waiting:
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                waiting.assert_not_called()
        self.assertEqual(usage.call_count, 5)
        self.assertEqual([row[1:] for row in launches if row[0] == "dev_selftest"], [
            ("codex/gpt-6.2-sol", "high", "auto-review"),
            ("codex/gpt-6.2-astra", "xhigh", "auto-review"),
            ("antigravity/gemini-4-neon", "high", "auto"),
            ("codex/gpt-6.2-astra", "xhigh", "auto-review"),
        ])
        reviews = [row[1] for row in launches if row[0] == "code_review"]
        self.assertEqual(reviews, ["antigravity/gemini-4-neon", "antigravity/gemini-4-neon",
                                   "codex/gpt-6.2-sol", "antigravity/gemini-4-neon"])
        events = jsonl_records(self.wf / "logs/quota.jsonl")
        self.assertEqual([entry["event"] for entry in events], ["route", "route"])
        report = (self.wf / "MORNING_REPORT.md").read_text(encoding="utf-8")
        self.assertIn("dev_primary · dev_gemini → antigravity/gemini-4-neon", report)
        self.assertIn("code_review · Gemini 开发 → codex/gpt-6.2-sol", report)

    def test_codex_and_cursor_five_hour_depletion_retains_reset_wait(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        samples = [quota_sample(codex_5h=5, cursor_plan=5), quota_sample(cursor_plan=5)]
        with patch.object(wf_common, "paseo_json", side_effect=samples):
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with patch.object(nightly_loop.NightlyBatch, "agent", passing_agent):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                waiting.assert_called_once_with(150)
        events = jsonl_records(self.wf / "logs/quota.jsonl")
        self.assertEqual([entry["event"] for entry in events], ["sleep", "resumed"])

    def test_cursor_exhaustion_after_review_reject_pauses_before_second_round(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A"))
        stages = []

        def agent(batch, task, stage, role, retries):
            stages.append(stage)
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("retain first round", encoding="utf-8")
                return DEV_DONE
            return dict(REVIEW_PASS, verdict="reject")

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(codex_weekly=5, cursor_plan=80),
            quota_sample(codex_weekly=5, cursor_plan=5),
        ]):
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertEqual(stages, ["dev_selftest", "code_review"])
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 1))
        self.assertIn("周额度耗尽", prd["stop_reason"])
        self.assertEqual(git(self.repo, "show", "stash@{0}:base.txt").stdout, "retain first round")

    def test_gemini_weekly_quota_ignores_available_cursor_fallback(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A"))
        with patch.object(wf_common, "paseo_json", return_value=quota_sample(
            codex_5h=0, gemini_weekly=5, cursor_plan=90,
        )):
            with patch.object(nightly_loop.NightlyBatch, "agent") as agent:
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                agent.assert_not_called()
        self.assertIn("antigravity", read_json(self.wf / "prd.json")["stop_reason"])

    def runtime_development_attempt(self, round_number, fallback_fails=False, sample=None):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=round_number, rounds_used=round_number - 1))
        providers = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                model = batch.dev_model["provider"]
                providers.append(model)
                (self.repo / "base.txt").write_text(model, encoding="utf-8")
                if len(providers) == 1 or fallback_fails:
                    raise nightly_loop.PaseoFailure("HTTP 429: insufficient credits")
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", return_value=sample or quota_sample(cursor_plan=90)) as usage:
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2 if fallback_fails else 0)
                    waiting.assert_not_called()
        self.assertEqual(usage.call_count, 3 if fallback_fails else 2)
        events = jsonl_records(self.wf / "logs/quota.jsonl")
        self.assertEqual(sum(event["event"] == "fallback" for event in events), 1)
        task = read_json(self.wf / "prd.json")["tasks"][0]
        expected = ("todo", round_number - 1) if fallback_fails else ("passed", round_number)
        self.assertEqual((task["status"], task["rounds_used"]), expected)
        return providers

    def test_escalation_waits_for_codex_5h_reset_without_using_cursor(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=2, rounds_used=1, allow_empty_commit=True))
        providers = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                providers.append(batch.dev_model["provider"])
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(codex_5h=5, cursor_plan=90), quota_sample(cursor_plan=90),
        ]):
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                    waiting.assert_called_once_with(150)
        self.assertEqual(providers, ["codex/gpt-6.2-astra"])

    def test_escalation_429_retries_only_astra_after_verified_reset(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=2, rounds_used=1, allow_empty_commit=True))
        providers = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                providers.append(batch.dev_model["provider"])
                if len(providers) == 1:
                    raise nightly_loop.PaseoFailure("HTTP 429")
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(cursor_plan=90), quota_sample(codex_5h=5, cursor_plan=90),
            quota_sample(cursor_plan=90),
        ]):
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                    waiting.assert_called_once_with(150)
        self.assertEqual(providers, ["codex/gpt-6.2-astra", "codex/gpt-6.2-astra"])
        self.assertEqual(read_json(self.wf / "prd.json")["tasks"][0]["rounds_used"], 2)

    def test_escalation_429_pauses_on_weekly_floor_even_with_cursor_quota(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=2, rounds_used=1))
        providers = []

        def agent(batch, task, stage, role, retries):
            providers.append(batch.dev_model["provider"])
            raise nightly_loop.PaseoFailure("HTTP 429")

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(cursor_plan=90), quota_sample(codex_weekly=5, cursor_plan=90),
        ]):
            with patch.object(nightly_loop, "sleep") as waiting:
                with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                waiting.assert_not_called()
        self.assertEqual(providers, ["codex/gpt-6.2-astra"])
        prd = read_json(self.wf / "prd.json")
        self.assertIn("周额度耗尽", prd["stop_reason"])
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 1))

    def test_runtime_cursor_429_retries_immediately_with_codex(self):
        self.assertEqual(self.runtime_development_attempt(1, sample=quota_sample(codex_5h=30, gemini_5h=35, cursor_plan=90)),
                         ["cursor/grok-4.7", "codex/gpt-6.2-sol"])

    def test_runtime_fallback_429_does_not_switch_back_and_forth(self):
        self.assertEqual(self.runtime_development_attempt(1, fallback_fails=True),
                         ["codex/gpt-6.2-sol", "cursor/grok-4.7"])
        self.assertEqual(jsonl_records(self.wf / "logs/quota.jsonl")[-1]["event"], "pause")

    def test_runtime_tries_each_development_provider_at_most_once_per_round(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=1))
        providers = []

        def agent(batch, task, stage, role, retries):
            self.assertEqual(stage, "dev_selftest")
            providers.append(batch.dev_model["provider"])
            raise nightly_loop.PaseoFailure("HTTP 429: spending limit")

        with patch.object(wf_common, "paseo_json", return_value=quota_sample(
            codex_5h=60, gemini_5h=90, cursor_plan=80,
        )):
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
                    waiting.assert_not_called()
        self.assertEqual(providers, ["antigravity/gemini-4-neon", "codex/gpt-6.2-sol", "cursor/grok-4.7"])
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("todo", 0))

    def test_gemini_development_pauses_if_codex_review_quota_drains(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", allow_empty_commit=True))
        stages = []

        def agent(batch, task, stage, role, retries):
            stages.append(stage)
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(wf_common, "paseo_json", side_effect=[
            quota_sample(codex_5h=60, gemini_5h=90, cursor_plan=90),
            quota_sample(codex_weekly=5, gemini_5h=90, cursor_plan=90),
        ]):
            with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 2)
        self.assertEqual(stages, ["dev_selftest"])
        prd = read_json(self.wf / "prd.json")
        self.assertEqual((prd["tasks"][0]["status"], prd["tasks"][0]["rounds_used"]), ("todo", 0))
        self.assertIn("暂停 Gemini 开发后的独立审码", prd["stop_reason"])

    def test_cursor_429_disables_fallback_for_task_and_waits_for_codex(self):
        self.init(quota=True, cursor=True)
        self.tasks(dict(id="A", max_rounds=1, allow_empty_commit=True))
        routes = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                routes.append(batch.dev_model["provider"])
                if batch.dev_model["provider"].startswith("cursor/"):
                    raise nightly_loop.QuotaExhausted("HTTP 429", "cursor", stage)
            return passing_agent(batch, task, stage, role, retries)

        samples = [
            quota_sample(codex_5h=5, cursor_plan=90),
            quota_sample(codex_5h=5, cursor_plan=5),
            quota_sample(cursor_plan=5),
        ]
        with patch.object(wf_common, "paseo_json", side_effect=samples):
            with patch.object(nightly_loop, "datetime", **{"now.return_value": QUOTA_NOW}):
                with patch.object(nightly_loop, "sleep") as waiting:
                    with patch.object(nightly_loop.NightlyBatch, "agent", agent):
                        self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
                waiting.assert_called_once_with(150)
        self.assertEqual(routes, ["cursor/grok-4.7", "codex/gpt-6.2-sol"])
        task = read_json(self.wf / "prd.json")["tasks"][0]
        self.assertEqual((task["status"], task["rounds_used"]), ("passed", 1))

    def test_daytime_rescue_exports_prd_and_attempt_log_without_starting_agent(self):
        self.init(cursor=True)
        self.tasks(dict(id="A", status="blocked", last_error="review rejected",
                        log_path="logs/attempt.md"), dict(id="B"))
        (self.repo / "base.txt").write_text("interrupted", encoding="utf-8")
        git(self.repo, "stash", "push", "-m", "rescue sample")
        sha = git(self.repo, "rev-parse", "refs/stash").stdout.strip()
        (self.wf / "logs/attempt.md").write_text("LOG-START\n" + "x" * 3000 + "LOG-END",
                                                 encoding="utf-8")
        append_log(self.wf / "logs/attempts.jsonl", json.dumps({
            "task_id": "A", "attempt_id": "A-1", "round": 1, "outcome": "blocked",
            "stash_sha": sha, "log_path": "logs/attempt.md",
        }))
        before = (self.wf / "prd.json").read_bytes()
        with patch.object(daytime_rescue, "paseo_json") as paseo:
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(daytime_rescue.main([str(self.repo), "A"]), 0)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(daytime_rescue.main([str(self.repo), "B", "--export-only"]), 1)
            paseo.assert_not_called()
        taskbook = self.wf / "logs/rescue_A.md"
        self.assertIn(str(taskbook), stdout.getvalue())
        self.assertIn("stash apply " + sha, stdout.getvalue())
        document = taskbook.read_text(encoding="utf-8")
        for expected in ("allowed_paths", "verify_cmd", "review rejected", "A-1",
                         sha, "LOG-START", "摘要已截断"):
            self.assertIn(expected, document)
        self.assertNotIn("LOG-END", document)
        self.assertEqual((self.wf / "prd.json").read_bytes(), before)
        self.assertEqual(list_changed_files(self.repo), [])
        report = morning_report.morning_report(self.repo).read_text(encoding="utf-8")
        self.assertIn(str(self.repo) + " A --export-only", report)
        self.assertIn(str(self.repo) + " A --run --provider cursor/claude-sonnet-5-5 --thinking high", report)

    def test_daytime_rescue_run_hands_off_manual_claude_session(self):
        cfg = self.init(cursor=True)
        cfg["paseo"]["workspace_id"] = "rescue-ws"
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A", status="blocked_env"))
        before = (self.wf / "prd.json").read_bytes()
        head = git(self.repo, "rev-parse", "HEAD").stdout

        def paseo(cwd, *args, **kwargs):
            self.assertEqual(cwd, self.repo)
            if args[:2] == ("workspace", "ls"):
                return [{"workspaceId": "rescue-ws", "cwd": str(self.repo)}]
            self.assertEqual(args[:2], ("run", "--no-wait"))
            for option, value in (("--provider", "antigravity/claude-opus-5-5"),
                                  ("--workspace", "rescue-ws"), ("--cwd", str(self.repo)),
                                  ("--thinking", "high"), ("--mode", "agent")):
                self.assertEqual(args[args.index(option) + 1], value)
            self.assertIn(".workflow/logs/rescue_A.md", args[-1])
            return {"agentId": "rescue-agent"}

        with patch.object(daytime_rescue, "paseo_json", side_effect=paseo) as call:
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(daytime_rescue.main([
                    str(self.repo), "A", "--run", "--provider", "antigravity/claude-opus-5-5",
                ]), 0)
        self.assertEqual(call.call_count, 2)
        self.assertIn("agentId=rescue-agent", stdout.getvalue())
        self.assertEqual((self.wf / "prd.json").read_bytes(), before)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout, head)
        self.assertTrue(validate_no_claude(read_json(self.wf / "workflow.json")))

    def test_run_session_allows_90s_launch_timeout_while_keeping_20s_poll_cap(self):
        cfg = self.init(cursor=True)
        cfg["paseo"]["workspace_id"] = "ws-launch"
        atomic_write_json(self.wf / "workflow.json", cfg)
        task = self.tasks(dict(id="A"))["tasks"][0]
        timeouts = {}
        archived = {"value": False}

        def fake_paseo(cwd, *args, timeout=30, paseo=None):
            cmd = args[0]
            timeouts.setdefault(cmd, []).append(timeout)
            if cmd == "status":
                return {"connectedDaemon": "reachable", "serverId": "srv-test"}
            if cmd == "run":
                return {"agentId": "agent-launch-90"}
            if cmd == "inspect":
                return {
                    "Status": "idle", "Cwd": str(self.repo),
                    "PendingPermissions": False, "Archived": archived["value"],
                }
            if cmd == "permit":
                return {"permissions": []}
            if cmd == "logs":
                return {"items": [{"type": "assistant_message", "text": json.dumps(DEV_DONE)}]}
            if cmd == "archive":
                archived["value"] = True
                return {"ok": True}
            raise AssertionError("unexpected paseo call: " + repr(args))

        with patch.object(nightly_loop, "paseo_json", side_effect=fake_paseo):
            result = nightly_loop.run_session(
                self.repo, cfg, self.sandbox, task, "dev_selftest", "dev_primary",
                "implement A", time.monotonic() + 3600, workspace_id="ws-launch",
            )
        self.assertEqual(result["status"], "done")
        self.assertGreater(timeouts["run"][0], 20)
        self.assertLessEqual(timeouts["run"][0], 90)
        self.assertLessEqual(timeouts["inspect"][0], 20)

    def test_answer_permissions_accepts_colon_request_id_and_rejects_flag_id(self):
        cfg = self.init()
        task = self.tasks(dict(id="A"))["tasks"][0]
        actions = []

        def fake_call(*args, timeout=20):
            if args[:2] == ("permit", "ls"):
                return {"permissions": [{
                    "id": "antigravity:step:42/tool@1",
                    "agentId": "agent-1",
                    "name": "run_command",
                    "input": {"command": "git status", "cwd": str(self.repo)},
                }]}
            actions.append(args)
            return {"ok": True}

        answered = set()
        nightly_loop.answer_permissions(
            fake_call, self.repo, cfg, self.repo, self.sandbox, task, "code_review",
            "agent-1", lambda: 20, answered,
        )
        self.assertEqual(actions, [("permit", "allow", "agent-1", "antigravity:step:42/tool@1")])
        self.assertIn("antigravity:step:42/tool@1", answered)

        def bad_call(*args, timeout=20):
            return {"permissions": [{"id": "--bad-flag", "agentId": "agent-1", "name": "run_command"}]}

        with self.assertRaisesRegex(ValueError, "权限请求缺少有效 ID"):
            nightly_loop.answer_permissions(
                bad_call, self.repo, cfg, self.repo, self.sandbox, task, "code_review",
                "agent-1", lambda: 20, set(),
            )

    def test_provide_readonly_assets_copies_data_and_rejects_source_code(self):
        cfg = self.init()
        ref = self.repo / "ref_assets"
        (ref / "rules").mkdir(parents=True)
        (ref / "rules/pack.json").write_text('{"v":1}', encoding="utf-8")
        cfg["readonly_reference_paths"] = [str(ref)]
        atomic_write_json(self.wf / "workflow.json", cfg)
        task = self.tasks(dict(id="A"))["tasks"][0]
        sandbox = Path(tempfile.mkdtemp(dir=self.sandbox))
        nightly_loop.provide_readonly_assets(
            self.repo, sandbox, cfg, task, [{"src": "ref_assets/rules", "dest": "assets/rules"}],
        )
        copied = sandbox / "assets/rules/pack.json"
        self.assertEqual(copied.read_text(encoding="utf-8"), '{"v":1}')
        (ref / "rules/leak.go").write_text("package leak", encoding="utf-8")
        sandbox2 = Path(tempfile.mkdtemp(dir=self.sandbox))
        with self.assertRaisesRegex(ValueError, "禁止包含业务源码"):
            nightly_loop.provide_readonly_assets(
                self.repo, sandbox2, cfg, task, [{"src": "ref_assets/rules", "dest": "assets/rules"}],
            )

    def test_blackbox_partial_skip_routes_to_issue_review_and_targeted_evidence(self):
        self.init()
        self.tasks(dict(id="A", requires_target=True))
        calls = Counter()

        def agent(batch, task, stage, role, retries):
            calls[stage] += 1
            if stage == "dev_selftest":
                (self.repo / "base.txt").write_text("partial-skip-candidate", encoding="utf-8")
                return DEV_DONE
            if stage == "blackbox_test":
                return dict(
                    status="skip",
                    summary="Windows suite passed, source-only item skipped",
                    cases=[
                        dict(name="S1", result="pass", detail="real target passed"),
                        dict(name="S2", result="skip", detail="missing rules dir"),
                    ],
                    failures=[],
                )
            if stage == "issue_review":
                return dict(summary="need targeted gap check", decisions=[dict(
                    index=1, root="blackbox-gap", scenario="missing-rules",
                    kind="evidence_gap", evidence="only S2 missing",
                    repair="run S2 only", test="run S2 only", progress="first observation",
                )])
            if stage == "evidence_test":
                return dict(DEV_DONE, verify_commands=[dict(cmd="gap", exit_code=0, summary="S2 passed")])
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(nightly_loop.NightlyBatch, "agent", agent), \
             patch.object(nightly_loop.NightlyBatch, "wait_for_target") as wait_target:
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        wait_target.assert_not_called()
        task = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((task["rounds_used"], task["status"]), (1, "passed"))
        self.assertEqual(calls, Counter(
            dev_selftest=1, code_review=2, blackbox_test=1, whitebox_test=1,
            issue_review=1, evidence_test=1,
        ))

    def test_astra_high_thinking_is_accepted_for_specialist_rounds(self):
        cfg = self.init()
        cfg["models"]["dev_escalated"] = {
            "provider": "codex/gpt-6.3-astra", "thinking": "high", "mode": "auto-review",
        }
        atomic_write_json(self.wf / "workflow.json", cfg)
        self.tasks(dict(id="A", rounds_used=2, allow_empty_commit=True))
        calls = []

        def agent(batch, task, stage, role, retries):
            if stage == "dev_selftest":
                calls.append(task["rounds_used"])
                return DEV_DONE
            if stage == "code_review" and task["rounds_used"] == 3:
                return dict(REVIEW_PASS, verdict="reject", issues=[])
            return passing_agent(batch, task, stage, role, retries)

        with patch.object(nightly_loop.NightlyBatch, "agent", agent):
            self.assertEqual(nightly_loop.main([str(self.repo), "--skip-l0"]), 0)
        self.assertEqual(calls, [3, 4])
        task = wf_common.config_files(self.repo)[1]["tasks"][0]
        self.assertEqual((task["rounds_used"], task["status"]), (4, "passed"))


if __name__ == "__main__":
    unittest.main()
