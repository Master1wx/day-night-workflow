#!/usr/bin/env python3
"""Initialize local workflow files in a project directory."""

import argparse
import sys
from pathlib import Path

from render_tasks import render_tasks
from wf_common import (ERRORS, TEMPLATES, atomic_write_json, atomic_write_text, git,
                       is_git_repo, read_json, validate_no_claude)

BEGIN = "# >>> day-night-workflow"
END = "# <<< day-night-workflow"


def update_exclude(repo, exclude):
    tracked = git(repo, "ls-files", "--error-unmatch", "--", "AGENTS.md",
                  check=False).returncode == 0
    block = [BEGIN, ".workflow/"]
    if not tracked:
        block.append("AGENTS.md")
    block.append(END)
    original = exclude.read_text(encoding="utf-8", errors="surrogateescape")
    lines = original.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == BEGIN]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == END]
    replacement = "\n".join(block) + "\n"
    if starts or ends:
        if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
            raise ValueError(".git/info/exclude 中的工作流忽略块不完整或重复")
        updated = "".join(lines[:starts[0]]) + replacement + "".join(lines[ends[0] + 1:])
    else:
        updated = original + ("\n" if original and not original.endswith("\n") else "") + replacement
    if updated != original:
        atomic_write_text(exclude, updated)


def init_workflow(repo, project_name=None, no_exclude_local=False, force=False):
    repo = Path(repo).resolve(strict=True)
    if not repo.is_dir():
        raise ValueError("项目路径必须是目录")
    project_name = project_name if project_name is not None else repo.name
    wf = repo / ".workflow"
    new_project = not (wf / "prd.json").exists()
    (wf / "logs").mkdir(parents=True, exist_ok=True)
    for filename, field in (("workflow.json", "project_name"), ("prd.json", "project")):
        path = wf / filename
        if force or not path.exists():
            data = read_json(TEMPLATES / (filename + ".tmpl"))
            data[field] = project_name
            if filename == "workflow.json":
                validate_no_claude(data)
            atomic_write_json(path, data)
    if new_project and not (wf / "product.json").exists():
        atomic_write_json(wf / "product.json", read_json(TEMPLATES / "product.json.tmpl"))
    progress = wf / "progress.txt"
    if force or not progress.exists():
        atomic_write_text(progress, "")
    agents = repo / "AGENTS.md"
    if force or not agents.exists():
        atomic_write_text(agents, (TEMPLATES / "AGENTS.md.tmpl").read_text(encoding="utf-8"))
    else:
        print("保留已有 AGENTS.md")
    if not no_exclude_local and is_git_repo(repo):
        exclude = Path(git(repo, "rev-parse", "--git-path", "info/exclude").stdout.strip())
        exclude = repo / exclude
        if exclude.is_file():
            update_exclude(repo, exclude)
    render_tasks(repo)
    return wf


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("--project-name")
    parser.add_argument("--no-exclude-local", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(init_workflow(args.repo_dir, args.project_name, args.no_exclude_local, args.force))
    except ERRORS as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
