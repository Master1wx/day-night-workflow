"""Build an offline, task-ordered milestone view from the normal workflow ledger."""
from datetime import datetime, timedelta, timezone
import json
import re

from wf_common import ATTEMPTS_NAME, ERRORS, TEMPLATES, git, jsonl_records

ZONE = timezone(timedelta(hours=8))
LABELS = {"passed": "已完成", "running": "进行中", "todo": "待开始", "blocked": "开发受阻",
          "blocked_env": "环境受阻", "design_blocked": "设计受阻", "review_required": "待决策"}


def local_time(value):
    if not isinstance(value, str):
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt.astimezone(ZONE).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError):
        pass
    return ""


def completions(wf, tasks):
    passed = {(t["id"], t["commit"]) for t in tasks if t["status"] == "passed" and t["commit"]}
    times = {}
    if not passed:
        return times
    path = wf / "logs" / ATTEMPTS_NAME
    try:
        records = [] if path.is_symlink() else jsonl_records(path)
    except (OSError, ValueError):
        records = []
    for r in records:
        if r.get("outcome") != "passed":
            continue
        key = (r.get("task_id"), r.get("commit"))
        if all(isinstance(s, str) for s in key) and key in passed:
            stamp = local_time(r.get("timestamp"))
            if stamp:
                times.setdefault(key, (stamp, "工作流通过"))
    # Older tasks and recovered commits may have no original pass event.
    for key in passed - times.keys():
        sha = key[1]
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", sha):
            continue
        try:
            res = git(wf.parent, "show", "-s", "--format=%cI", sha, "--", check=False)
            stamp = local_time(res.stdout.strip()) if not res.returncode else ""
        except ERRORS:
            continue
        if stamp:
            times[key] = (stamp, "提交时间")
    return times


def data(wf, prd, plan=None):
    tasks = [t for t in prd["tasks"] if t["status"] != "disabled"]
    times = completions(wf, tasks)
    done = {t["id"] for t in tasks if t["status"] == "passed"}
    current = next((t for t in tasks if t["status"] == "running"), None)
    if current is None:
        current = next((t for t in tasks if t["status"] == "todo" and
                        set(t["depends_on"]) <= done), None)
    config = (plan or {}).get("milestones", {})
    branches = {}
    for scene in (plan or {}).get("scenes", []):
        for case in scene["cases"]:
            if "task" in case:
                branches.setdefault(case["task"], []).append(case["id"])
    points = []
    for t in tasks:
        key, status = t["id"], t["status"]
        meta = config.get(key, {})
        label = "下一项" if t is current and status == "todo" else LABELS[status]
        if status == "running" and "specialist" in t:
            used = t["rounds_used"] - t["max_rounds"]
            budget = t["specialist"]["budget"]
            label = ("按进展返工 {}/{}".format(used - budget, len(t["specialist"]["extensions"]))
                     if used > budget else "专项攻坚 {}/{}".format(used, budget))
        stamp, source = times.get((key, t["commit"]), ("", ""))
        points.append(dict(id=key, name=meta.get("name", t["title"]),
                           detail=meta.get("detail", t["title"]), phase=meta.get("phase", ""),
                           status=status, label=label, stamp=stamp, source=source,
                           focus=t is current, branches=branches.get(key, [])))
    reason = prd.get("stop_reason", "")
    quota_status = ("等待额度恢复" if "额度休眠" in reason else
                    "额度暂停" if "额度" in reason else "")
    return dict(quota_status=quota_status, title=(plan or {}).get("progress_title", prd["project"]), points=points,
                product=bool(plan), done=len(done))


def render(wf, prd, plan=None):
    payload = json.dumps(data(wf, prd, plan), ensure_ascii=False).replace("<", "\\u003c")
    html = (TEMPLATES / "PROGRESS.html").read_text(encoding="utf-8")
    return html.replace("/*PROGRESS*/", payload)

