#!/usr/bin/env python3
"""Run workflow preflight checks and report pass, fail or skip."""

import argparse
import product
from functools import partial
import json
import sys
import tempfile
from pathlib import Path

from wf_common import (ERRORS, SCHEMAS, bind_workspace, collection, config_files, current_branch,
                       dependency_blockers, git, is_git_repo, json_object, matches_directory, paseo_json,
                       read_json, sandbox_options, validate_schema)

PROBE_ROLES = ("dev_primary", "dev_escalated", "code_review", "blackbox_test", "whitebox_test")


def check_contracts():
    fields = {"object": {"properties", "required"}, "array": {"items"},
              "string": {"enum"}, "integer": set()}

    def check(schema):
        kind = schema["type"]
        unknown = set(schema) - fields[kind] - {"type"}
        if unknown:
            raise ValueError("未知的结果 Schema 关键字：" + ", ".join(sorted(unknown)))
        if kind == "object":
            properties = schema["properties"]
            if not set(schema["required"]) <= properties.keys():
                raise ValueError("结果 Schema 的 required 缺少对应定义")
            for value in properties.values():
                check(value)
        elif kind == "array":
            check(schema["items"])
        elif "enum" in schema:
            for value in schema["enum"]:
                validate_schema(value, {"type": kind})

    for name in ("dev", "review", "test", "design", "issue"):
        check(read_json(SCHEMAS / (name + "_result.schema.json")))


def check_git(repo):
    if not is_git_repo(repo):
        raise ValueError("路径须为 Git 仓库根目录")
    branch = current_branch(repo)
    if not branch:
        raise ValueError("当前为 detached HEAD")
    git(repo, "rev-parse", "--verify", "HEAD")
    return "当前分支 {}，实际提交限定在夜间隔离分支".format(branch)


def check_daemon(call):
    payload = json_object(call("status"), "status")
    if payload.get("connectedDaemon") not in {"reachable", "connected"} and payload.get("connected") is not True:
        raise RuntimeError("Paseo daemon 不可达 ({})".format(
            payload.get("connectedDaemon", payload.get("status", "unknown"))))
    server_id, version = payload.get("serverId"), payload.get("daemonVersion")
    return {"serverId": server_id, "daemonVersion": version,
            "detail": "Paseo daemon 可达 · serverId={} · daemonVersion={}".format(
                server_id or "未知", version or "未知")}


def model_providers(models):
    return {model["provider"].partition("/")[0] for model in models.values()}


def check_providers(call, models):
    providers = collection(call("provider", "ls"), "providers")
    available = {
        row.get("provider") for row in providers
        if row.get("status") == "available"
        and row.get("enabled", True) in (True, "Enabled")
        and isinstance(row.get("provider"), str)
    }
    required = model_providers(models)
    missing = required - available
    if missing:
        raise RuntimeError("provider 不可用：" + ", ".join(sorted(missing)))
    return {"detail": "、".join(sorted(required)) + " 可用", "available": sorted(available)}


def check_target(call, target):
    identities = (("serverId", target["server_id"]), ("label", target["host_label"]))
    if not any(value for _, value in identities):
        raise ValueError("remote_target 缺少 server_id 或 host_label")
    hosts = collection(call("host", "ls"), "hosts")
    if not any(all(host.get(key) == value for key, value in identities if value)
               and host.get("enabled") is not False
               and host.get("status") == "online"
               for host in hosts):
        raise RuntimeError("目标节点不存在或不可用")
    return "已找到目标节点"


def probe_model(call, workspace_id, sandbox, model):
    result = json_object(call(
        "run", "--wait-timeout", "20s", "--provider", model["provider"],
        "--thinking", model["thinking"], "--mode", model["mode"], "--cwd", str(sandbox),
        "--workspace", workspace_id,
        "--env", "WF_SANDBOX_DIR=" + str(sandbox), "只回复 OK。禁止调用工具或修改文件。",
        timeout=30,
    ), "run")
    agent_id = result.get("agentId")
    if not agent_id:
        raise RuntimeError("探活响应缺少 agentId")
    try:
        if result.get("status") not in {"completed", "idle"}:
            call("stop", agent_id)
            raise RuntimeError("探活未完成：" + str(result.get("status")))
        state = json_object(call("inspect", agent_id), "inspect")
        if not matches_directory(state.get("Cwd"), sandbox):
            raise ValueError("探活会话目录与沙盒不一致")
    finally:
        call("archive", agent_id)
    return model["provider"] + " " + model["thinking"]


def preflight(repo, skip_daemon=False, live_probe=False, require_target=False):
    repo = Path(repo).resolve()
    results = []

    def check(name, operation=None, skip_reason="", failure_status="fail"):
        if operation is None:
            results.append({"check": name, "status": "skip", "detail": skip_reason})
            return False
        try:
            detail = operation()
        except ERRORS as exc:
            results.append({"check": name, "status": failure_status, "detail": str(exc)})
            return False
        metadata = detail if isinstance(detail, dict) else {"detail": detail}
        results.append(dict(metadata, check=name, status="pass"))
        return True

    cfg = prd = None

    def configuration():
        nonlocal cfg, prd
        config, tasks = config_files(repo)
        check_contracts()
        product.ready(Path(repo) / ".workflow", tasks)
        cfg, prd = config, tasks
        return "配置、任务依赖及会话 JSON Schema 有效"

    def sandbox():
        with tempfile.TemporaryDirectory(**sandbox_options(cfg)) as directory:
            probe = Path(directory) / "probe"
            probe.write_text("ok", encoding="utf-8")
        return "沙盒根路径可写"

    check("config_schema", configuration)
    sandbox_ok = check("sandbox_writable", sandbox if cfg else None, "配置不可用")
    check("git_branch", lambda: check_git(repo))
    call = partial(paseo_json, repo, paseo=cfg["paseo"]) if cfg else None
    daemon_ok = check("paseo_daemon", (lambda: check_daemon(call)) if call and not skip_daemon else None,
                      "已跳过 daemon 检查或配置不可用")
    providers_ok = check("providers", (lambda: check_providers(call, cfg["models"])) if daemon_ok else None,
                         "已跳过 daemon 检查" if skip_daemon else "daemon 不可用")
    extra = model_providers(cfg["model_fallbacks"]) - model_providers(cfg["models"]) if cfg else set()
    if extra:
        missing = extra - set(results[-1].get("available", ()))
        if not providers_ok:
            check("fallback_providers", skip_reason="未确认备选通道")
            results[-1]["reason"] = "not_checked"
        elif missing:
            check("fallback_providers", skip_reason="备选通道不可用：" + "、".join(sorted(missing)))
            results[-1]["reason"] = "unavailable"
        else:
            check("fallback_providers", lambda: "备选通道可用：" + "、".join(sorted(extra)))

    def target():
        if not cfg or not cfg["remote_target"]["enabled"]:
            raise ValueError("目标未启用或配置不可用")
        if not daemon_ok:
            raise ValueError("无法在当前预检中确认目标在线")
        return check_target(call, cfg["remote_target"])

    if cfg and cfg["remote_target"]["enabled"] and not skip_daemon:
        blocked = dependency_blockers(prd)
        pending = {task["id"]: task for task in prd["tasks"]
                   if task["status"] == "todo" and task["id"] not in blocked}

        def needs_target(task):
            return task["requires_target"] or any(needs_target(pending[parent])
                for parent in task["depends_on"] if parent in pending)

        mandatory = require_target or (pending and all(map(needs_target, pending.values())))
        check("remote_target", target, failure_status="fail" if mandatory else "skip")
    else:
        check("remote_target", target if require_target else None,
              "目标未启用、配置不可用或已跳过 daemon 检查")
        if results[-1]["status"] == "skip":
            results[-1]["reason"] = "not_checked"
    if live_probe and providers_ok and sandbox_ok:
        def probes():
            with tempfile.TemporaryDirectory(**sandbox_options(cfg)) as directory:
                sandbox_path = Path(directory).resolve()
                workspace_id, owned = bind_workspace(call, sandbox_path)
                try:
                    seen = set()
                    for role in PROBE_ROLES:
                        model = cfg["models"][role]
                        key = (model["provider"], model["thinking"], model["mode"])
                        if key not in seen:
                            check("live_probe/" + role,
                                  lambda: probe_model(call, workspace_id, sandbox_path, model))
                            seen.add(key)
                finally:
                    if owned:
                        call("workspace", "archive", workspace_id)
            return "探活工作区已清理"

        check("live_probe_workspace", probes)
    else:
        check("live_probe", skip_reason="未启用探活或探活前置检查未通过")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("--skip-daemon", action="store_true")
    parser.add_argument("--live-probe", action="store_true")
    parser.add_argument("--require-target", action="store_true")
    parser.add_argument("--dry-run", dest="skip_daemon", action="store_true",
                        help="仅执行本地预检")
    parser.add_argument("--skip-model-probe", dest="live_probe", action="store_false")
    parser.set_defaults(live_probe=False)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = preflight(args.repo_dir, args.skip_daemon, args.live_probe, args.require_target)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print("[{status}] {check} · {detail}".format(**item))
    return int(any(item["status"] == "fail" for item in results))


if __name__ == "__main__":
    sys.exit(main())
