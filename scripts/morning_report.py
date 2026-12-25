#!/usr/bin/env python3
"""Render a deterministic morning report from workflow state and audit entries."""

import argparse
import product
from collections import Counter
import json
import shlex
import sys
from pathlib import Path

from render_tasks import task_totals
from wf_common import (round_label, ATTEMPTS_NAME, AUDIT_NAME, ERRORS, QUOTA_LOG, atomic_write_text, dependency_blockers,
                       jsonl_records, log_link, md_cell, read_json)

COLORS = {"green": "绿灯", "yellow": "黄灯", "red": "红线"}


def audit_entries(path):
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if not isinstance(record, dict):
            record = {"command": line, "color": "unknown"}
        records.append(record)
    return records


def record_detail(record):
    return " · ".join(md_cell(record.get(field, "") or "—")
                      for field in ("timestamp", "task", "action", "command", "reason", "result"))


def morning_report(repo, out=None, prd=None, dry_run=False):
    repo = Path(repo).resolve()
    wf = repo / ".workflow"
    if prd is None:
        prd = read_json(wf / "prd.json")
    cfg = read_json(wf / "workflow.json")
    batch_id = prd["batch_id"]
    quota = [row for row in jsonl_records(wf / "logs" / QUOTA_LOG) if row.get("batch_id") == batch_id]
    audit = [row for row in audit_entries(wf / "logs" / AUDIT_NAME)
             if row.get("batch_id") == batch_id]
    completed = {(row.get("task_id"), row.get("commit"))
                 for row in jsonl_records(wf / "logs" / ATTEMPTS_NAME)
                 if row.get("batch_id") == batch_id
                 and row.get("outcome") in {"passed", "recovered_passed"}}
    progress_path = wf / "progress.txt"
    progress = progress_path.read_text(encoding="utf-8") if progress_path.exists() else ""
    tasks = prd["tasks"]
    blocked = [task for task in tasks if task["status"] in ("blocked", "blocked_env")]
    lines = ["# 晨间简报 · " + md_cell(cfg["project_name"]), "", "## 告警", ""]
    if dry_run:
        lines.append("> **演练** · 任务状态为模拟结果。")
    if not dry_run and ((wf / "product.json").exists() or prd.get("product")):
        lines.extend([product.product_links(), ""])
    elif not dry_run and (wf / "PROGRESS.html").exists():
        lines.extend([product.PROGRESS_LINK, ""])
    for task in tasks:
        if task["status"] in product.HOLDS:
            lines.extend(["### " + product.LABEL[task["status"]] + " · " + task["id"],
                          md_cell(task["title"]), "", md_cell(task["last_error"]), "",
                          log_link(task["log_path"], from_logs=dry_run),
                          "保留原目标继续攻坚，或审阅替代方案与影响后明确批准新版本。", ""])
    alerts = [
        "- **BLOCKED_ENV** {} {} · {}".format(
            task["id"], md_cell(task["last_error"]), log_link(task["log_path"], from_logs=dry_run)
        ) for task in blocked if task["status"] == "blocked_env"
    ]
    alerts.extend("- **红线拦截** · " + record_detail(record)
                  for record in audit if record.get("color") == "red")
    alerts.extend("- **额度暂停** · " + md_cell(row["reason"])
                  for row in quota if row.get("event") in {"pause", "paused"} and "reason" in row)
    lines.extend(alerts or ["无环境阻塞、红线拦截或额度暂停。"])
    lines.extend([
        "", "## 批次总览", "",
        "- 批次 " + md_cell(prd["batch_id"] or "—"),
        "- 分支 " + md_cell(prd["branch"] or "—"),
        "- 基线 " + md_cell(prd.get("base_ref") or "—") + " · " + md_cell(prd.get("base_sha") or "—"),
        "- 停止原因 " + md_cell(prd.get("stop_reason") or "—"),
        "- 更新时间 " + md_cell(prd["updated_at"] or "—"),
        "- " + task_totals(tasks),
    ])
    if quota:
        lines.extend(["", "### 额度守卫", ""])
        names = {"route": "动态选模", "fallback": "切换开发备选", "fallback_recovered": "恢复主开发模型",
                 "sleep": "等待额度重置", "pause": "暂停", "paused": "暂停",
                 "resumed": "恢复调度", "warning": "告警"}
        for row in quota:
            event = str(row.get("event", ""))
            lines.append("- {} · {} · {} · {}".format(md_cell(row.get("timestamp", "")),
                         md_cell(row.get("task_id", "")), md_cell(names.get(event, event)),
                         md_cell(row.get("reason", ""))))
    lines.extend([
        "", "## 本批次完成任务", "",
        "| 任务 | 标题 | Commit | 轮次 | 日志 |",
        "| --- | --- | --- | --- | --- |",
    ])
    for task in tasks:
        if task["status"] == "passed" and (
            (task["id"], task["commit"]) in completed or (dry_run and task.get("_simulated"))
        ):
            lines.append("| {} | {} | {} | {} | {} |".format(
                task["id"], md_cell(task["title"]), md_cell(task["commit"] or "—"),
                round_label(task), log_link(task["log_path"], from_logs=dry_run)
            ))
    lines.extend(["", "## 熔断与环境阻塞", ""])
    for task in blocked:
        lines.append("- **{}** {} {} · {} · {}".format(
            task["status"].upper(), task["id"], md_cell(task["title"]) + " · " + round_label(task),
            md_cell(task["last_error"]), log_link(task["log_path"], from_logs=dry_run)
        ))
    if not blocked:
        lines.append("无。")
    lines.extend(["", "## 依赖阻塞链", ""])
    chains = dependency_blockers(prd)
    task_states = {task["id"]: task["status"] for task in tasks}
    if chains:
        for paths in chains.values():
            for path in paths:
                lines.append("- " + " → ".join(path) + " (" + task_states[path[-1]].upper() + ")")
    else:
        lines.append("无。")
    counts = Counter(str(record.get("color", "")) for record in audit)
    lines.extend(["", "## 本批次权限审批审计", "",
                  " / ".join("{} {}".format(label, counts[color]) for color, label in COLORS.items()),
                  ""])
    for record in audit:
        lines.append("- {} · {}".format(
            COLORS.get(str(record.get("color", "")), "未识别记录"), record_detail(record)
        ))
    if progress.strip():
        lines.extend(["", "## 工程进度", ""])
        lines.extend("    " + line for line in progress.rstrip().splitlines())
    lines.extend(["", "## 晨间人工操作", "", "```bash"])
    base = prd.get("base_ref")
    if prd["branch"] and base and not dry_run:
        branch = shlex.quote(prd["branch"])
        lines.extend([
            "git diff " + shlex.quote(base + "..." + prd["branch"]) + " --",
            "# 审阅通过后，在干净的工作区执行",
            "git switch " + shlex.quote(base),
            "git merge --no-ff " + branch,
        ])
    else:
        if prd["branch"] and not dry_run:
            lines.append("# 基线分支未记录，请人工指定目标合入分支")
        lines.append("git diff --")
    if blocked and not dry_run:
        rescue = shlex.quote(str(Path(__file__).with_name("daytime_rescue.py").resolve()))
        for task in blocked:
            command = "python3 {} {} {}".format(rescue, shlex.quote(str(repo)), shlex.quote(task["id"]))
            lines.extend([command + " --export-only",
                          command + " --run --provider cursor/claude-sonnet-5-5 --thinking high"])
        lines.extend([
            "# 修复阻塞原因后，按需删减下列任务 ID，再执行重置",
            "python3 - " + " ".join(shlex.quote(task["id"]) for task in blocked) + " <<'PY'",
            "import sys",
            "from pathlib import Path",
            "sys.path.insert(0, " + repr(str(Path(__file__).resolve().parent)) + ")",
            "from wf_common import atomic_write_json, read_json, utc_timestamp",
            "path = Path('.workflow/prd.json')",
            "prd = read_json(path)",
            "for task in prd['tasks']:",
            "    if task['id'] in sys.argv[1:] and task['status'] in ('blocked', 'blocked_env'):",
            "        task.pop('specialist', None)",
            "        task.update(status='todo', rounds_used=0, current_stage='',",
            "                    last_error='', log_path='', commit='')",
            "        task['stages'] = dict.fromkeys(task['stages'], 'pending')",
            "prd['updated_at'] = utc_timestamp()",
            "atomic_write_json(path, prd)",
            "PY",
            "python3 " + shlex.quote(str(Path(__file__).with_name("render_tasks.py").resolve())) + " .",
        ])
    lines.append("```")
    out = Path(out) if out is not None else wf / (
        "logs/dry_run_MORNING_REPORT.md" if dry_run else "MORNING_REPORT.md")
    atomic_write_text(out, "\n".join(lines) + "\n")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        print(morning_report(args.repo_dir, args.out))
    except ERRORS as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
