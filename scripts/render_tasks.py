#!/usr/bin/env python3
"""Render the task board from the workflow task list."""

import argparse
import product
from collections import Counter
from pathlib import Path
import sys

from wf_common import round_label, ERRORS, STATUSES, STATUS_LABELS, atomic_write_text, log_link, md_cell, read_json

MARKS = dict(zip(STATUSES, ("x", "~", "!", "!", " ", "-", "!", "?")))


def task_totals(tasks):
    counts = Counter(task["status"] for task in tasks)
    return " / ".join("{} {}".format(label, counts[status])
                      for status, label in zip(STATUSES, STATUS_LABELS))


def render_tasks(repo, prd=None, dry_run=False):
    wf = Path(repo) / ".workflow"
    if prd is None:
        prd = read_json(wf / "prd.json")
    lines = ["# TASKS — " + md_cell(prd["project"]), ""]
    if dry_run:
        lines.extend(["> **演练** · 勾选和状态为模拟结果。", ""])
    lines.extend([
        task_totals(prd["tasks"]), "",
        "- 分支 " + md_cell(prd["branch"] or "—"),
        "- 批次 " + md_cell(prd["batch_id"] or "—"),
        "- 更新时间 " + md_cell(prd["updated_at"] or "—"),
        "",
    ])
    if not dry_run and "额度" in prd.get("stop_reason", ""):
        lines.extend(["> " + md_cell(prd["stop_reason"]), ""])
    if not dry_run:
        lines.extend(product.publish(wf, prd))
    for task in prd["tasks"]:
        status = task["status"]
        details = [STATUS_LABELS[STATUSES.index(status)],
                   "轮次 " + round_label(task)]
        if task["commit"]:
            details.append("commit `{}`".format(md_cell(task["commit"])))
        elif task["current_stage"]:
            details.append("阶段 " + md_cell(task["current_stage"]))
        if task["depends_on"]:
            details.append("依赖 " + md_cell(", ".join(task["depends_on"])))
        if task["log_path"]:
            details.append(log_link(task["log_path"], from_logs=dry_run))
        lines.append("- [{}] **{}** {} · {}".format(
            MARKS[status], md_cell(task["id"]), md_cell(task["title"]), " · ".join(details)
        ))
    out = wf / ("logs/dry_run_TASKS.md" if dry_run else "TASKS.md")
    atomic_write_text(out, "\n".join(lines) + "\n")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        print(render_tasks(args.repo_dir))
    except ERRORS as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
