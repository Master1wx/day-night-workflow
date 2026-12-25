#!/usr/bin/env python3
"""Export a blocked task or start a manually supervised Paseo rescue session."""

import argparse
from functools import partial
import json
from pathlib import Path
import re
import shlex
import sys

from wf_common import (ATTEMPTS_NAME, ERRORS, atomic_write_text, bind_workspace, is_git_repo,
                       is_within, json_object, jsonl_records, paseo_json, read_json)


DEFAULT_PROVIDER = "cursor/claude-sonnet-5-5"


def markdown_block(value, language=""):
    fence = "`" * max(3, 1 + max((len(match) for match in re.findall(r"`+", value)), default=0))
    return fence + language + "\n" + value + "\n" + fence


def export_rescue(repo, task_id):
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]*", task_id) or not is_git_repo(repo):
        raise ValueError("无效的任务 ID 或 Git 仓库路径")
    wf = repo / ".workflow"
    logs = wf / "logs"
    if logs.resolve() != repo / ".workflow" / "logs":
        raise ValueError("救援日志目录必须位于仓库 .workflow/logs")
    prd = read_json(wf / "prd.json")
    task = next((row for row in prd["tasks"] if row["id"] == task_id), None)
    if task is None or task["status"] not in {"blocked", "blocked_env"}:
        raise ValueError("任务必须存在且处于 blocked 或 blocked_env")
    history = [row for row in jsonl_records(logs / ATTEMPTS_NAME) if row.get("task_id") == task_id]
    stash = next((sha for row in reversed(history) for sha in [row.get("stash_sha")]
                  if isinstance(sha, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha)), "")
    lines = ["# 白天人工救援 · " + task_id, "", "## 任务规格", "",
             markdown_block(json.dumps(task, ensure_ascii=False, indent=2), "json"),
             "", "## 恢复现场", ""]
    hint = "git -C {} stash apply {}".format(shlex.quote(str(repo)), stash) if stash else ""
    lines += [markdown_block(hint, "bash") if hint else "暂无记录的 stash。", "", "## 尝试历史", ""]
    for row in history:
        lines.append("- {} · 第 {} 轮 · {} · {} · stash {}".format(
            row.get("attempt_id", ""), row.get("round", ""), row.get("model", ""),
            row.get("outcome", ""), row.get("stash_sha") or "—",
        ))
    if not history:
        lines.append("暂无尝试记录。")
    lines.extend(["", "## 最近日志摘要", ""])
    paths = dict.fromkeys([task.get("log_path"), *(row.get("log_path") for row in reversed(history))])
    for log_name in list(name for name in paths if isinstance(name, str) and name)[:5]:
        logfile = (wf / log_name).resolve()
        if not is_within(logfile, logs) or not logfile.is_file() or logfile.name == "rescue_" + task_id + ".md":
            continue
        with logfile.open("rb") as stream:
            content = stream.read(2048)
            clipped = bool(stream.read(1))
        lines.extend(["- " + logfile.name, "",
                      markdown_block(content.decode("utf-8", errors="replace")
                                     + ("\n…摘要已截断，见原日志。" if clipped else "")), ""])
    out = logs / ("rescue_" + task_id + ".md")
    atomic_write_text(out, "\n".join(lines) + "\n")
    return out, hint


def run_rescue(repo, taskbook, provider, thinking, mode):
    cfg = read_json(repo / ".workflow/workflow.json")
    paseo = cfg.get("paseo", {})
    call = partial(paseo_json, repo, paseo=paseo)
    workspace_id, _ = bind_workspace(call, repo, paseo.get("workspace_id", ""))
    prompt = (
        "这是用户手动启动的白天救援。先读取 {}，核对允许修改路径和验证命令。"
        "与用户确认后再恢复 stash，保持对话供用户接管。禁止修改 .workflow/prd.json，禁止自动提交或推送。"
    ).format(taskbook.relative_to(repo))
    result = json_object(call(
        "run", "--no-wait", "--workspace", workspace_id, "--cwd", str(repo),
        "--provider", provider, "--thinking", thinking, "--mode", mode, "--", prompt,
    ), "run")
    agent_id = result.get("agentId")
    if not isinstance(agent_id, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", agent_id):
        raise ValueError("Paseo 启动响应缺少有效 agentId")
    return agent_id


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("task_id")
    parser.add_argument("--provider", default=DEFAULT_PROVIDER)
    parser.add_argument("--thinking", default="high")
    parser.add_argument("--mode", default="agent")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--export-only", action="store_true")
    action.add_argument("--run", action="store_true")
    args = parser.parse_args(argv)
    if args.run and not re.fullmatch(r"(?:codex|antigravity|cursor)/[\w.-]+", args.provider):
        parser.error("--provider 要求 provider/model")
    try:
        repo = args.repo_dir.resolve()
        taskbook, hint = export_rescue(repo, args.task_id)
        print(taskbook)
        if hint:
            print(hint)
        if args.run:
            print("agentId=" + run_rescue(repo, taskbook, args.provider, args.thinking, args.mode))
    except ERRORS as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
