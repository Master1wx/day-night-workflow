#!/usr/bin/env python3
"""Shared file, validation, process and Git operations for the workflow."""

import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import subprocess
import tempfile
import threading
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
SCHEMAS = ROOT / "schemas"
STAGES = ("dev_selftest", "code_review", "blackbox_test", "whitebox_test", "precommit")
STATUSES = ("passed", "running", "blocked", "blocked_env", "todo", "disabled", "design_blocked", "review_required")
STATUS_LABELS = ("已完成", "进行中", "已熔断 (BLOCKED)", "环境阻塞 (BLOCKED_ENV)", "待执行", "已禁用", "设计受阻", "待你决策")
AUDIT_NAME = "audit_permissions.log"
ATTEMPTS_NAME = "attempts.jsonl"
SESSIONS_NAME = "sessions.jsonl"
QUOTA_LOG = "quota.jsonl"
QUOTA_WINDOWS = {
    "codex": {"five_hour": ("five_hour",), "weekly": ("weekly",)},
    "antigravity": {"five_hour": ("gemini-5h",), "weekly": ("gemini-weekly",)},
    "cursor": {"plan": ("plan_usage", "cursor_usage")},
}
ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, RuntimeError)
_LOG_LOCK = threading.Lock()
GIT_WRITE = re.compile(
    r"\bgit\b[^\n;&|]*\b(?:push|commit|reset|clean|update-ref|switch|checkout|merge|rebase)\b"
    r"|\bgit\s+branch\s+(?!-a\b|-r\b|--list\b|--show-current\b)\S",
    re.IGNORECASE,
)


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_compact():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def local_timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_write_text(path, content):
    path = Path(path)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", errors="surrogateescape", newline="\n", dir=path.parent,
            prefix="." + path.name + ".", delete=False,
        ) as stream:
            temp_name = stream.name
            if path.exists():
                os.fchmod(stream.fileno(), path.stat().st_mode & 0o777)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if temp_name is not None and os.path.lexists(temp_name):
            os.unlink(temp_name)


def atomic_write_json(path, data):
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def append_log(path, message, durable=False):
    with _LOG_LOCK, Path(path).open("a", encoding="utf-8", errors="backslashreplace") as stream:
        stream.write(message.rstrip("\n") + "\n")
        if durable:
            stream.flush()
            os.fsync(stream.fileno())


def jsonl_records(path):
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        if isinstance(record, dict):
            rows.append(record)
    return rows


def audit_permission(repo, **record):
    record["timestamp"] = utc_timestamp()
    append_log(Path(repo) / ".workflow/logs" / AUDIT_NAME, json.dumps(record, ensure_ascii=False))


def run_command(args, cwd, timeout=30, env=None):
    """Bound a subprocess and reap its local process group on interruption."""
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, encoding="utf-8", errors="surrogateescape",
        start_new_session=True,
    ) as process:
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(args, process.returncode, out, err)


def command_error(result):
    return (result.stderr or result.stdout).strip() or "退出码 {}".format(result.returncode)


def git(repo, *args, check=True, env=None):
    result = run_command(["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null",
                          *args], repo, env=env)
    if check and result.returncode:
        raise RuntimeError("git {} 失败：{}".format(args[0], command_error(result)))
    return result


def is_git_repo(repo):
    if not Path(repo).is_dir():
        return False
    result = git(repo, "rev-parse", "--show-toplevel", check=False)
    return result.returncode == 0 and Path(result.stdout.rstrip("\n")).resolve() == Path(repo).resolve()


def current_branch(repo):
    return git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()


def list_changed_files(repo):
    changes = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--no-renames", "--ignore-submodules=none").stdout
    return sorted({entry[3:] for entry in changes.split("\0") if entry})


def has_uncommitted_changes(repo):
    return bool(list_changed_files(repo))


def managed_path(path):
    return path == ".workflow" or path.startswith(".workflow/")


def ensure_nightly_branch(repo, cfg, branch=None):
    original = current_branch(repo)
    if not original:
        raise RuntimeError("当前为 detached HEAD")
    prefix = cfg["branch_prefix"]
    forbidden = set(cfg["forbid_main_branch"]) | {"main", "master"}
    if branch is None:
        if original.startswith(prefix) and original not in forbidden:
            branch = original
        else:
            branch = prefix + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if not branch.startswith(prefix) or branch == prefix or branch in forbidden:
        raise ValueError("分支必须使用隔离前缀 {} 且不能是主干".format(prefix))
    if git(repo, "check-ref-format", "refs/heads/" + branch, check=False).returncode:
        raise ValueError("非法 Git 分支名称：" + branch)
    if original != branch:
        exists = git(repo, "show-ref", "--verify", "--quiet", "refs/heads/" + branch,
                     check=False).returncode == 0
        if exists:
            git(repo, "switch", "--no-overwrite-ignore", branch)
        else:
            git(repo, "switch", "-c", branch)
    return branch


def check_allowed_paths(changed_files, allowed_paths):
    """Return sorted violations. An empty allowlist permits task files."""
    allowed = [PurePosixPath(path).as_posix() for path in allowed_paths]
    violations = []
    for path in changed_files:
        normalized = PurePosixPath(path)
        name = normalized.as_posix()
        if (normalized.is_absolute() or ".." in normalized.parts or managed_path(name)
                or (allowed and not any(
                    base == "." or name == base or name.startswith(base + "/") for base in allowed
                ))):
            violations.append(path)
    return sorted(set(violations))


def is_within(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def command_tokens(command):
    try:
        return shlex.split(command)
    except ValueError:
        return []


READ_OPTIONS = {
    "ls": {"-l", "-a", "-la", "-al", "-1", "-h", "-lh", "-d", "-ld", "--color=never"},
    "cat": {"-n", "-b", "-s"},
    "head": {"-n", "-c", "-q", "-v"},
    "tail": {"-n", "-c", "-q", "-v"},
    "rg": {"-e", "--regexp", "-n", "-i", "-S", "-F", "-w", "-l", "-c",
           "--hidden", "--files", "--color=never", "--line-number", "--no-heading"},
    "status": {"--short", "-s", "--branch", "-b", "--porcelain", "--porcelain=v1"},
    "diff": {"--stat", "--name-only", "--name-status", "--cached", "--staged", "--no-ext-diff",
             "--no-textconv", "--check", "--no-color", "-U0"},
    "log": {"--oneline", "--stat", "--name-only", "--no-color", "--decorate", "-n",
            "--no-ext-diff", "--no-textconv"},
}


def readonly_operands(tokens):
    """Return pathname candidates from a supported query, or None for unknown syntax."""
    if not tokens:
        return None
    name = tokens[0]
    if name == "git":
        if len(tokens) < 2 or tokens[1] not in {"status", "diff", "log"}:
            return None
        name = tokens[1]
        tokens = tokens[1:]
    elif name not in {"ls", "cat", "head", "tail", "rg"}:
        return None
    options = True
    paths = []
    has_pattern = False
    index = 1
    while index < len(tokens):
        arg = tokens[index]
        index += 1
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-") and arg != "-":
            if arg not in READ_OPTIONS[name]:
                return None
            if name == "rg" and arg in {"-e", "--regexp"}:
                if index == len(tokens):
                    return None
                has_pattern = True
                index += 1
            if name in {"head", "tail", "log"} and arg in {"-n", "-c"}:
                if index == len(tokens) or not re.fullmatch(r"[+-]?[0-9]+", tokens[index]):
                    return None
                index += 1
        elif name == "rg" and not has_pattern and "--files" not in tokens:
            has_pattern = True
        else:
            paths.append(arg)
    return paths


def classify_permission(command_or_desc, repo_dir, sandbox_dir, perm_cfg, command_cwd=None):
    """Apply red lines first and grant green only to scoped, controlled queries."""
    command = command_or_desc.strip()
    sandbox = Path(sandbox_dir).resolve()
    repo = Path(repo_dir).resolve()
    cwd = Path(command_cwd).resolve() if command_cwd is not None else repo
    tokens = command_tokens(command)
    approved_assignments = set()
    for token in tokens:
        key, sep, value = token.partition("=")
        if sep and key in {"HOME", "USERPROFILE", "APPDATA"}:
            if (value in {"$WF_SANDBOX_DIR", "${WF_SANDBOX_DIR}"} or
                    (Path(value).is_absolute() and is_within(Path(value).resolve(), sandbox))):
                approved_assignments.add(token)
            else:
                return "red", "用户目录变量未指向沙盒"
    expanded = command
    for token in approved_assignments:
        expanded = expanded.replace(token, token.partition("=")[0] + "=<sandbox>")
    lowered = expanded.casefold()
    for pattern in perm_cfg.get("red_patterns", ()):
        if pattern.casefold() not in {"home", "userprofile", "appdata", ""} and pattern.casefold() in lowered:
            return "red", "匹配红线规则 " + pattern
    normalized = " ".join(tokens).casefold()
    if GIT_WRITE.search(normalized or lowered) or re.search(
        r"\bsudo\b|(?:^|\s)--force(?:[\s=-]|$)|\bgit\s+[^;&|]*\s-f(?:\s|$)"
        r"|\b(?:systemctl|launchctl|regedit|schtasks)\b"
        r"|(?:\bid_rsa\b|\bid_ed25519\b|/\.ssh\b|/\.cursor\b|/\.aws\b|/\.git(?:/|\b))"
        r"|(?:/systemd/(?:system|user)|/var/spool/cron|/proc/[^ ]+/environ)\b",
        normalized or lowered,
    ):
        return "red", "涉及 Git 写操作、提权、系统服务或凭证"
    if re.search(r"\$\{?(?:home|userprofile|appdata)\b|%(?:home|userprofile|appdata)%", lowered):
        return "red", "涉及真实用户目录"
    if any(token.startswith("~") for token in tokens):
        return "red", "涉及真实用户目录"

    operands = readonly_operands(tokens)
    simple = not re.search(r"[;&|<>\x60\n\r*?\[\]{}\\]|\$", command)
    readonly = operands is not None and simple
    refs = [Path(path).expanduser().resolve()
            for path in perm_cfg.get("readonly_reference_paths", ())]
    host_roots = [Path.home().resolve(), *(Path(p) for p in ("/home", "/root", "/Users", "/etc"))]
    external = False
    for token in (str(cwd), *tokens):
        if token in approved_assignments:
            continue
        value = token.partition("=")[2] if token.startswith("-") and "=" in token else token
        if value.startswith("-") and "/" in value:
            value = value[value.index("/"):]
        if not value or value.startswith("-"):
            continue
        path = (cwd / value).resolve()
        local = is_within(path, repo) or is_within(path, sandbox)
        reference = readonly and any(is_within(path, ref) for ref in refs)
        if is_within(path, repo / ".workflow") and not readonly:
            return "red", "工作流状态由外环托管"
        if not (local or reference) and any(is_within(path, root) for root in host_roots):
            return "red", "涉及宿主用户目录或系统配置"
        if re.match(r"^[a-zA-Z]:[\\/]", value):
            return "red", "涉及宿主机绝对路径"
        if not (local or reference):
            external = True
    if external and re.search(r"(?:^|[\s;&|])(?:rm|rmdir|unlink|del)(?:\s|$)", lowered):
        return "red", "越界删除"
    if not readonly or external:
        return "yellow", "需要人工核对命令属性或路径"
    prefixes = perm_cfg.get("green_command_prefixes", ())
    if any(tuple(tokens[:len(parts)]) == tuple(parts)
           for parts in map(command_tokens, prefixes) if parts):
        return "green", "受控只读查询且路径位于允许范围"
    return "yellow", "未命中绿灯规则"


def validate_no_claude(workflow_cfg):
    for section in ("models", "model_fallbacks"):
        if "claude" in json.dumps(workflow_cfg.get(section, {}), ensure_ascii=False).casefold():
            raise ValueError(section + " 夜间禁止配置 Claude")
    return True


def validate_schema(value, schema, location="$"):
    """Validate the JSON Schema vocabulary used by the three result contracts."""
    types = {"object": dict, "array": list, "string": str, "integer": int,
             "boolean": bool, "number": (int, float)}
    expected = schema["type"]
    if not isinstance(value, types[expected]) or (
        expected in {"integer", "number"} and isinstance(value, bool)
    ):
        raise ValueError("{} 必须是 {}".format(location, expected))
    if expected == "number":
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError(location + " 必须是有限数值")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(location + " 不在允许取值中")
    if expected == "object":
        for name in schema.get("required", ()):
            if name not in value:
                raise ValueError(location + " 缺少字段 " + name)
        for name, child in schema.get("properties", {}).items():
            if name in value:
                validate_schema(value[name], child, location + "." + name)
        if {"cases", "failures", "status"} <= schema.get("properties", {}).keys() and value["status"] == "pass":
            cases = value["cases"]
            if (not cases or value["failures"] or any(
                case["result"] != "pass" or not case["name"].strip() or not case["detail"].strip()
                for case in cases
            )):
                raise ValueError(location + " 的 pass 必须全部为实跑通过用例，且名称和详情非空")
    elif expected == "array" and "items" in schema:
        for index, item in enumerate(value):
            validate_schema(item, schema["items"], "{}[{}]".format(location, index))


def template_schema(example):
    if isinstance(example, dict):
        return {"type": "object", "required": list(example),
                "properties": {k: template_schema(v) for k, v in example.items()}}
    if isinstance(example, list):
        return {"type": "array", "items": template_schema(example[0] if example else "")}
    return {"type": {str: "string", bool: "boolean", int: "integer"}[type(example)]}


def round_limit(task):
    spec = task.get("specialist", {})
    return task["max_rounds"] + spec.get("budget", 0) + len(spec.get("extensions", []))


def round_label(task):
    used, normal = task["rounds_used"], task["max_rounds"]
    if "specialist" in task:
        budget = task["specialist"]["budget"]
        extra = len(task["specialist"].get("extensions", []))
        label = "常规 {0}/{0} · Astra 专项攻坚 {1}/{2}".format(
            normal, min(budget, max(0, used - normal)), budget)
        if extra:
            label += " · 按进展返工 {}/{}".format(max(0, used - normal - budget), extra)
        return label
    return "{}/{}".format(used, normal)


def config_files(repo):
    wf = Path(repo) / ".workflow"
    cfg, prd = (read_json(wf / name) for name in ("workflow.json", "prd.json"))
    cfg_template = read_json(TEMPLATES / "workflow.json.tmpl")
    prd_template = read_json(TEMPLATES / "prd.json.tmpl")
    cfg.setdefault("paseo", cfg_template["paseo"])
    cfg.setdefault("model_fallbacks", {})
    for key in ("home", "host", "workspace_id"):
        if isinstance(cfg["paseo"], dict):
            cfg["paseo"].setdefault(key, "")
    for key in ("base_ref", "base_sha", "stop_reason"):
        prd.setdefault(key, "")
    quota = cfg.setdefault("quota", {})
    quota_defaults = cfg_template["quota"]
    if isinstance(quota, dict):
        for key, value in quota_defaults.items():
            quota.setdefault(key, value)
    if isinstance(cfg.get("limits"), dict):
        cfg["limits"].setdefault("specialist_rounds", 0)
        cfg["limits"].setdefault("new_issue_rounds", 0)
    cfg_schema = template_schema(cfg_template)
    cfg_schema["properties"]["model_fallbacks"]["required"] = []
    for key in ("step_timeout_minutes", "batch_max_hours", "target_retry_wait_seconds"):
        cfg_schema["properties"]["limits"]["properties"][key] = {"type": "number"}
    for key in quota_defaults.keys() - {"enabled"}:
        cfg_schema["properties"]["quota"]["properties"][key] = {"type": "number"}
    validate_schema(cfg, cfg_schema, "workflow.json")
    for key in quota_defaults.keys() - {"enabled"}:
        if quota[key] < 0 or (key.endswith("_pct") and quota[key] > 100):
            raise ValueError("quota.{} 超出范围".format(key))
    prd_schema = template_schema(prd_template)
    task_schema = prd_schema["properties"]["tasks"]["items"]
    for key in ("blackbox_entrypoint", "allow_full_repo", "allow_empty_commit"):
        task_schema["required"].remove(key)
    validate_schema(prd, prd_schema, "prd.json")
    if not cfg["branch_prefix"].startswith("auto/nightly-") or not cfg["forbid_git_push"]:
        raise ValueError("隔离分支必须使用 auto/nightly- 前缀并始终禁止推送")
    if cfg["permissions"]["yellow_policy_night"] not in {"deny_and_record", "manual"}:
        raise ValueError("yellow_policy_night 必须为 deny_and_record 或 manual")
    for key, value in cfg["limits"].items():
        if key in ("specialist_rounds", "new_issue_rounds"):
            maximum = 7 if key == "new_issue_rounds" else 2
            if not 0 <= value <= maximum:
                raise ValueError("limits.{} 必须为 0 到 {} 的整数".format(key, maximum))
            continue
        if value < 0 or (key != "target_retry_wait_seconds" and value == 0):
            raise ValueError("limits.{} 超出范围".format(key))
    prefix = Path(cfg["sandbox_root_prefix"])
    if not prefix.is_absolute() or not prefix.name or cfg["sandbox_root_prefix"].endswith("/"):
        raise ValueError("sandbox_root_prefix 必须是绝对路径前缀")
    for section in ("models", "model_fallbacks"):
        for name, model in cfg[section].items():
            if not re.fullmatch(r"(?:codex|antigravity|cursor)/[\w.-]+", model["provider"]):
                raise ValueError("{}.{} 的 provider 无效".format(section, name))
            restricted = name in {"arch_review", "code_review", "blackbox_test", "whitebox_test",
                                  "dev_escalated"}
            if "grok" in model["provider"].partition("/")[2].casefold() and (
                restricted or (section == "model_fallbacks" and name.startswith("review_"))
            ):
                raise ValueError("{}.{} 禁止使用 Grok".format(section, name))
            if not model["thinking"].strip() or not model["mode"].strip():
                raise ValueError("{}.{} 缺少 thinking 或 mode".format(section, name))
    validate_no_claude(cfg)
    tasks = {}
    for task in prd["tasks"]:
        task_id = task["id"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", task_id) or task_id in tasks:
            raise ValueError("非法或重复任务 ID：" + task_id)
        tasks[task_id] = task
        if "specialist" in task:
            spec = task["specialist"]
            if (not isinstance(spec, dict) or type(spec.get("budget")) is not int
                    or spec["budget"] not in (1, 2) or task["max_rounds"] != 3
                    or task["rounds_used"] < 3 or not isinstance(spec.get("origin"), str)
                    or not re.fullmatch(re.escape(task_id) + r"_r3_[A-Za-z0-9_-]+", spec["origin"])):
                raise ValueError(task_id + " 专项攻坚记录无效")
            extra = spec.get("extensions", [])
            if not isinstance(extra, list) or len(extra) > 7 or 3 + spec["budget"] + len(extra) > 12:
                raise ValueError(task_id + " 新问题返工预算无效")
            for number, grant in enumerate(extra, 3 + spec["budget"]):
                if (not isinstance(grant, dict) or task["rounds_used"] < number
                        or not isinstance(grant.get("origin"), str)
                        or not re.fullmatch(re.escape(task_id) + "_r%d_[A-Za-z0-9_-]+" % number, grant["origin"])
                        or not isinstance(grant.get("roots"), list) or not grant["roots"]
                        or any(not isinstance(k, str) or not re.fullmatch("[a-z][a-z0-9-]{0,79}", k)
                               for k in grant["roots"])):
                    raise ValueError(task_id + " 新问题返工记录无效")
            if "restore" in spec and (not isinstance(spec["restore"], str)
                    or not re.fullmatch(re.escape(task_id) + r"_r(?:[3-9]|1[01])_[A-Za-z0-9_-]+", spec["restore"])):
                raise ValueError(task_id + " 专项候选编号无效")
        if task["status"] not in STATUSES or not 0 <= task["rounds_used"] <= round_limit(task):
            raise ValueError(task_id + " 的任务状态或轮次无效")
        if not 1 <= task["max_rounds"] <= 12:
            raise ValueError(task_id + " 缺少有效轮次")
        if task["status"] != "disabled":
            if not task.get("blackbox_entrypoint", "").strip():
                raise ValueError(task_id + " 的 blackbox_entrypoint 必须提供公开运行入口或产物说明")
            if not task["acceptance"] or not all(item.strip() for item in task["acceptance"]):
                raise ValueError(task_id + " 的 acceptance 不能为空")
            command = task["verify_cmd"].strip()
            if not command or re.match(r"""^echo\s+['"]?replace\b""", command, re.I):
                raise ValueError(task_id + " 缺少真实验证命令 verify_cmd")
            if not task.get("allow_full_repo", False) and (
                not task["allowed_paths"] or any(PurePosixPath(path).as_posix() == "."
                                                 for path in task["allowed_paths"])
            ):
                raise ValueError(task_id + " 缺少 allowed_paths 或显式 allow_full_repo")
        for path in task["allowed_paths"]:
            if not path or check_allowed_paths([path], []):
                raise ValueError(task_id + " 的 allowed_paths 无效：" + path)
    pending = dict(tasks)
    resolved = set()
    while pending:
        ready = [key for key, task in pending.items() if set(task["depends_on"]) <= resolved]
        if not ready:
            raise ValueError("任务依赖包含未知 ID 或循环：" + ", ".join(pending))
        for key in ready:
            resolved.add(key)
            del pending[key]
    return cfg, prd


def sandbox_options(cfg):
    prefix = Path(cfg["sandbox_root_prefix"])
    return {"dir": str(prefix.parent), "prefix": prefix.name}


def sandbox_environment(directory):
    directory = str(directory)
    return {key: directory for key in
            ("WF_SANDBOX_DIR", "HOME", "USERPROFILE", "APPDATA", "TMPDIR",
             "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "PYTHONPYCACHEPREFIX")}


def verification_environment(directory):
    basics = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "SYSTEMROOT")
    env = {name: os.environ[name] for name in basics if name in os.environ}
    env.update(sandbox_environment(directory))
    return env


def paseo_json(repo, *args, timeout=20, paseo=None):
    separator = args.index("--") if "--" in args else len(args)
    options = []
    for key in ("home", "host"):
        if (paseo or {}).get(key):
            options.extend(("--" + key, paseo[key]))
    result = run_command(["paseo", *args[:separator], *options, "--json", *args[separator:]], repo, timeout)
    if result.returncode:
        raise RuntimeError("paseo {}：{}".format(args[0], command_error(result)))
    return json.loads(result.stdout)


def quota_reset_time(value):
    if not isinstance(value, str):
        return None
    try:
        reset = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return reset.astimezone(timezone.utc) if reset.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def parse_quota_usage(payload):
    """Keep only the configured provider windows, with diagnostics for unavailable data."""
    rows = collection(payload, "reports")
    quota, warnings = {}, []
    for source, window_ids in QUOTA_WINDOWS.items():
        reports = [row.get("report") for row in rows if row.get("sourceId") == source]
        if source == "cursor" and not reports:
            continue
        report = reports[0] if len(reports) == 1 else None
        if not isinstance(report, dict) or report.get("status") != "available":
            warnings.append(source + " 额度报告不可用")
            continue
        windows = report.get("windows")
        if not isinstance(windows, list):
            warnings.append(source + " 缺少额度窗口")
            continue
        quota[source] = {}
        for kind, alternatives in window_ids.items():
            for window_id in alternatives:
                matches = [row for row in windows if isinstance(row, dict) and row.get("id") == window_id]
                if matches:
                    break
            window = matches[0] if len(matches) == 1 else {}
            pct = window.get("remainingPct")
            if type(pct) not in (int, float) or not 0 <= pct <= 100:
                warnings.append(window_id + " 缺少有效 remainingPct")
                continue
            quota[source][kind] = (pct, quota_reset_time(window.get("resetsAt")))
    return quota, warnings


def read_quota_usage(repo, paseo, timeout):
    return parse_quota_usage(paseo_json(repo, "usage", "--refresh", paseo=paseo, timeout=timeout))


def collection(value, key):
    if isinstance(value, dict):
        value = value.get(key, value.get("data"))
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("Paseo JSON 缺少列表 " + key)
    return value


def json_object(value, name):
    if not isinstance(value, dict):
        raise ValueError(name + " 响应必须是 JSON 对象")
    return value


def matches_directory(value, directory):
    return isinstance(value, str) and Path(value).is_absolute() and Path(value).resolve() == directory


def bind_workspace(call, directory, configured_id=""):
    """Bind an exact directory on the selected daemon before starting a session."""
    def identity(row):
        return row.get("workspaceId") or row.get("id")

    def directory_matches(row):
        return matches_directory(row.get("cwd") or row.get("workspaceDirectory") or row.get("path"),
                                 directory)

    workspaces = collection(call("workspace", "ls", "--background"), "workspaces")
    candidates = [row for row in workspaces if directory_matches(row)
                  and (not configured_id or identity(row) == configured_id)]
    owned = not candidates
    if owned and configured_id:
        raise ValueError("配置的 Paseo workspace_id 与目标目录不匹配")
    if owned:
        row = json_object(call("workspace", "create", "--isolation", "local",
                               "--path", str(directory)), "workspace create")
    else:
        row = sorted(candidates, key=lambda entry: str(identity(entry)))[0]
    workspace_id = identity(row)
    if (not isinstance(workspace_id, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*", workspace_id)):
        raise ValueError("Paseo workspace 响应缺少有效 workspaceId")
    if not directory_matches(row):
        if owned:
            call("workspace", "archive", workspace_id)
        raise ValueError("Paseo workspace 的目录与请求不符")
    return workspace_id, owned


def dependency_blockers(prd):
    tasks = {task["id"]: task for task in prd["tasks"]}
    reasons = {}

    def chain(task_id):
        task = tasks[task_id]
        if task["status"] in {"blocked", "blocked_env", "disabled", "design_blocked", "review_required"}:
            return [(task_id,)]
        if task["status"] != "todo":
            return []
        if task_id not in reasons:
            reasons[task_id] = [(task_id, *path) for parent in task["depends_on"]
                                if parent in tasks for path in chain(parent)]
        return reasons[task_id]

    return {key: paths for key, task in tasks.items() if task["status"] == "todo"
            for paths in [chain(key)] if paths}


def md_cell(value):
    return str(value).replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def log_link(path, from_logs=False):
    from urllib.parse import quote

    path = PurePosixPath(path)
    if path.parts[:1] == (".workflow",):
        path = PurePosixPath(*path.parts[1:])
    if path.parts[:1] == ("logs",) and ".." not in path.parts:
        if from_logs:
            path = PurePosixPath(*path.parts[1:])
        return "[现场日志](" + quote(path.as_posix()) + ")"
    return "—"
