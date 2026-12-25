---
name: day-night-workflow
description: >-
  昼夜双模式 AI 研发工作流（路线 A：确定性外环 + 短命内环 Agent，Cursor、Codex 与 Gemini 三通道夜间零 Claude）。
  当用户提到 昼夜工作流 / 初始化工作流 / 拆 prd / 夜间自动跑 / 晨间简报 / 架构双审 / 权限审批规则 时触发使用。
---

# 昼夜双模式 AI 研发工作流（路线 A）

本 Skill 沉淀了一套**“白天人机协同拍板 + 夜间确定性外环自动跑 + 次日晨报验收”**的研发工程体系，通过 Paseo 使用 Antigravity、Codex 和 Cursor。夜间主模型和备选模型均禁止 Claude。白天可由人工通过独立救援脚本启动指定模型。

## 1. 模型池

下表为默认模板。具体项目始终以项目 workflow.json 和 AGENTS.md 的角色配置为准。

| 角色 | 模型（通道/思考档） | 职责 |
| :--- | :--- | :--- |
| 白天架构设计 & 拆任务 | `antigravity/gemini-4-neon` (`high`) | 与用户对齐架构、接口契约与 `prd.json` |
| 白天架构独立复审（必做） | `codex/gpt-6.2-sol` (`high`) | 独立审查架构文档，挑实现风险、遗漏边界与可测性漏洞 |
| 夜间第 1 轮开发与自测 | `codex/gpt-6.2-sol` (`high`, `auto-review`) | 编码、写单测、在沙盒跑通验收命令 |
| 第 2～3 轮打回攻坚 | `codex/gpt-6.2-astra` (`xhigh`) | 仅在被审核/测试打回时自动升档 |
| 第 1 轮动态分担 | `antigravity/gemini-4-neon` (`high`, `auto`) | 仅在 Codex 保有审码额度时分担 |
| 首轮写码兜底 | `cursor/grok-4.7` (`xhigh`, `agent`) | 常规开发额度不足时写代码 |
| Gemini 开发时的审码 | `codex/gpt-6.2-sol` (`high`, `auto-review`) | 独立审码 |
| 代码审核（Code Review） | `antigravity/gemini-4-neon` (`high`) | 跨家族审查 `git diff`、架构一致性与测试强度 |
| 黑盒测试（只读规格） | `antigravity/gemini-4-carbon` (`medium`) | **绝不给源码路径**，按规格和入口撞边界与异常 |
| 白盒测试（只读源码） | `antigravity/gemini-4-neon` (`high`) | 通读源码与分支，查判据错位、漏判与文档/行为不一致 |
| 晨间简报摘要 | Python 确定性渲染 | 按当前批次的任务、停止原因和权限记录生成晨报 |

## 总进度图

每次正式刷新任务看板时生成 .workflow/PROGRESS.html，任务看板和晨报均提供入口。先给用户看一条带时间的功能线，再按需打开 B、C 和技术对照。规划时在 product.json 中填写 progress_title 及 milestones，按任务编号提供 name（简短功能名）、phase（阶段）、detail（一句话解释用户能做什么）。没有配置时使用原任务标题。示例见 templates/prompts/product_plan.md。

按任务单顺序显示，已完成数除以未禁用的任务数。研发通过与用户体验验收分别统计。节点时间按北京时间显示，优先匹配同一任务和提交的 passed 记录，缺失时取 Git 提交时间，恢复对账时间不作完成时间。待办不推算日期。

## 产品计划与验收

在架构定稿和任务拆分前，按 `templates/prompts/product_plan.md` 做产品走查。两个成果分别交付，使用同一场景编号。新项目初始化时自动创建示例，已有项目可在 scripts 目录运行 `python3 product.py <repo> init`，已有草稿会保留。

1. **B 分支线稿**保存在 `.workflow/B-wireflow.html`。从用户入口向右画出每条路径的条件、可见结果和下一步。标出完成、缺口、待证实的地方。全局模板采用 Sky Skills 的 `graphite-design` 暖纸底（`#f6efe2` / 深色藏青墨纸 `#131925`）、石墨线（`#39332c`）、少量彩铅排线与先线后色逐笔手绘白板动画，支持切换场景重画、调速（0.5x / 1x）与明暗主题，离线零外链。
2. **C 交互原型**保存在 `.workflow/C-prototype.html`。必须匹配项目真实使用环境，使用虚构样本让用户亲手完成操作。禁止将试走退化成纯文字按钮或重复显示验收文案。两个文件可独立打开，也能按场景互跳。全局模板融合 `graphite-design` 暖纸外壳与手绘因果白板、`primer-design` 左侧圆号试走任务单（先写清「做什么」和马克笔黄高亮「预期看到」，点击卡片自动在右侧宿主舞台执行并记录已试走进度）以及底部「预期核对 + 下一条试走」导览，让非开发人员也能一眼知道点哪里、点后该看到什么。无需录像或额外的引导助手。
3. **STE 简明文案规范（`explain-ladder`）**。B 和 C 面向用户的文案（`goal`、`action`、`given`、`when`、`expect`、`then`、`milestones.detail`）按 Sky Skills `explain-ladder` 的 STE 打八折规则编写：一句只说一件事、主动语态（写出谁做）、同一个东西只用一个名字、说明句 ≤ 50 字、操作句 ≤ 30 字、直接写动词（不用「进行/作出/予以 + 动词」）。执行 `python3 scripts/product.py <repo> ste` 可调用 `check_ste.py` 自动扫描全部用户文案，`render` 与 `check` 也会提示 STE 告警。
4. **功能全景、版本与技术对照**见 `.workflow/PRODUCT.md`。技术差异按平台、机制、显示和缺项单列。B、C 只讲用户操作。既有代码、自动测试、宿主实测和人工产品验收分别记录。
5. **确认再开发**。先修改 `.workflow/product.json` 并用 `python3 product.py <repo> render` 生成预览，再跑 `python3 product.py <repo> ste` 核对 STE 文案。沿用模板字段，id 全局唯一，next 指向场景。按下表选择 interaction，字段与触发示例见 `templates/prompts/product_plan.md`。state 允许待确认、未实现、部分实现、待验证、已实现、明确不做，已实现必须附 evidence。release 标明交付期，comparison 用 name、base、current、gap。task 仅关联看板，bind 为 true 才是验收要求。新需求先将关联任务保持 disabled。旧项目已批准的任务继续原流程。
6. 独立复审 B、C、STE 可读性、技术可行性与分支覆盖。明确得到用户批准后才执行 `python3 product.py <repo> freeze --decision '实际批准依据'`，再将获批任务改为 todo，运行 `python3 product.py <repo> check` 和 L0。历史版本及批准记录保存在 product-history，摘要和引用写入 prd.json。后续变更另起版本，保留原分支编号及其决策依据。禁止代替用户批准。脚本记录依据，不能鉴别批准人身份。
7. 夜间开发、审码、黑盒、白盒分别获得已确认的场景。黑白盒必须各自覆盖所有绑定编号，保留可复核证据。计划中的交互不能替代宿主测试。验收后由白天负责人凭证据更新状态并重新渲染，研发通过不会直接变成体验已实现。

### C 原型的三种实现方式

1. 先核实宿主、入口、用户输入和可观察结果。用 `environment` 设置外壳与初始会话，`scene.stage` 定义可操作控件，`case.demo` 按输入命中分支并用 `state_patch` 更新共享状态。未实现的分支可用 `demo.current` 对比现状与目标。新项目参考 `templates/product.json.tmpl` 的表单提交和进度查询。
2. 多窗口工具使用 `workbench`，在 `stage.panels` 中左右或上下组合 2～3 个面板，例如终端连接后让设备屏同步显示在线状态。
3. 专用宿主无法用内置舞台还原时，提供可信的项目级 `.workflow/C-template.html`。复制全局 C 模板后定制，保留 `/*PLAN*/`、离线 CSP（`default-src 'none'`）、分支锚点与安全文本渲染。禁止符号链接、外链、真实命令、读写用户文件或访问服务。缺省使用全局模板。

| 使用环境 | interaction 与操作 |
| --- | --- |
| 业务录入、设备配置、管理后台 | `form` 填写与校验，`table` 检索、勾选与审批 |
| 控制台、设备、协议 | `terminal` 键入命令，`screen` 触控与按键，`flow` 发报与模拟故障 |
| 助手、IDE | `chat` 消息与工具审批，`code` 编辑、补全与 Diff 审阅 |
| 旧文件体验 | `drop`、`mention`、`tab` 保留每个分支的 `file` 与布尔 `protected` |
| 旧计划及简单决策 | 缺省 `choice` 仅作兜底。有明确宿主时必须选对应舞台 |

交付前从 B 或进度图的分支链接进入 C，检查定位、错误恢复、下一步、跨场景状态与重置。确认离线打开可操作，移动端不遮挡控件。C 只模拟产品体验，真实实现与验收仍需独立证据。

### 实现受阻时

开发、审核或测试报告 design_blocked 后，由 arch_review 全新只读会话复核。能实现则按原目标返工。确实不可行标记 design_blocked，需要用户选取替代方案标记 review_required。隔离现场，暂停该任务及其依赖，其他独立任务继续。晨报列出原目标、证据、备选和影响。一般缺陷、环境不可用继续原流程。

白天把原路径与备选路径分别画在 B、C 上，说明影响、验证办法和风险。例如拖入即拒绝若只能做到提交时拒绝，必须单列附件是否出现、内容是否已读取、是否离开本机。用户可以保留原目标、批准变更或暂缓。任何降低要求都须重新批准。决定继续时用新版本记录实际选择，更新相关任务和绑定，执行 `python3 product.py <repo> freeze --decision '实际决定' --resume <任务ID>`。只恢复指定任务，重新走开发、自测、独立审码、黑盒、白盒和提交前门禁。未决任务禁止按普通失败一键重置。

### 按具体场景确认进展

独立审码或黑白盒返回结构化问题时，由 arch_review 新开只读会话，核对冻结树、原目标、历次证据和实际后果。每项用 root 记录共同原因，用 scenario 标识操作、触发条件及后果。复核结论写入当轮日志的 issue_review 节，按场景记录连续无进展轮数。每个任务最多 12 轮。常规 3 轮和专项 2 轮用完后，每次只追加一轮。limits.new_issue_rounds 配置追加上限，取值 0 到 7。新项目默认 7，既有项目保留原配置，缺省 0 表示关闭按进展复核。

- 新的必要缺陷、原有根因下新发现的操作场景和有证据的部分修复都可继续返工。每轮仍须重走完整门禁。
- 同一具体场景第一次无进展时给出修复建议再试。连续两轮无进展则暂停，记录分析和现场。只改措辞、换行号或重复报同一问题不重新计数。部分修复须有候选变化和可核查的行为改善。
- 仅缺证据时由独立白盒会话只读补测。仅属过度设计时，剔除超出原需求的建议并重新独立审核。两条路径每轮各可重试一次，不额外消耗代码轮次，复核仍未通过则暂停。无法实现或需要产品选择时交还用户决定。
- 环境和额度沿用下方等待及重试机制，不扣代码返工轮次。所有重试受批次截止时间约束。未通过验收不得提交。
- 旧版熔断任务可在原夜间分支执行 python3 scripts/nightly_loop.py <repo> --reassess <任务ID>。核验基线、已隔离候选和历史记录，经独立复核后按条件接续。保留原 stash 和已使用的轮次。

workflow.json 可按任务配置 artifacts。reports 是开发沙盒根目录内须交给外环的 UTF-8 原始报告文件名列表，最多 12 份，每份至多 512 KiB，仅支持 json、md、txt、log。instructions 说明报告内容及脱敏要求，禁止包含凭据、真实用户配置或业务内容。外环把原文和 SHA-256 绑定到候选清单的 evidence。public 只列已核准公开的可执行产物和测试入口，最多 8 个，每个至多 64 MiB，不含业务源码，usage 说明在黑盒沙盒根目录下的调用方法。不配置就不交接。

## 2. 白天模式（人机协同）

1. **晨间复盘**：读取 `.workflow/MORNING_REPORT.md` 与 `.workflow/TASKS.md`，核对已打钩任务、审关键 diff、处理 `BLOCKED` / `BLOCKED_ENV` 项。
2. **完成 B 和 C 两份产品设计走查后进行架构与框架双审**：
   - 先由用户与项目配置的 arch_design 完成架构方案与程序框架；
   - **必须**调用项目配置的 arch_review（使用 `templates/prompts/arch_review.md`）独立复审一轮；
   - 吸收复审意见修订后由用户拍板定稿。
3. **冻结夜间任务单**：
   - 把任务拆成 5～10 个小颗粒原子切片写入 `.workflow/prd.json`（每条明确 `id`、`title`、`depends_on`、`allowed_paths`、`acceptance`、`verify_cmd`、`requires_target`、`max_rounds`）；
   - 模板示例默认 `disabled`。填写真正的验收、验证命令、允许修改路径和 `blackbox_entrypoint` 公开运行入口或产物说明后，再改为 `todo`。需要整仓变更或空提交时，分别显式开启 `allow_full_repo`、`allow_empty_commit`。
   - 运行 `render_tasks.py` 生成勾选看板 `.workflow/TASKS.md`。

### 白天人工救援

对 `blocked` 或 `blocked_env` 任务，运行 `python3 scripts/daytime_rescue.py <repo_dir> <task_id> --export-only` 导出规格、尝试历史、日志摘要和可选的 stash 恢复命令。默认只导出。用 `--run --provider cursor/claude-sonnet-5-5 --thinking high` 可显式启动受人工监督的会话，输出 `agentId` 后可在 Paseo UI 接管。脚本本身只导出任务书及启动会话。晨报为每个阻塞任务给出可复制的命令。

## 3. 夜间模式（确定性外环驱动，防卡死）

通过确定性 Python 脚本 `scripts/nightly_loop.py` 编排，**每个内环节点都是全新短会话**，不养长寿协调器。可通过 `paseo.home`、`paseo.host` 和 `paseo.workspace_id` 指定连接和目标工作区；黑盒测试使用独立的临时工作区。

1. **L0 预检**（`scripts/l0_preflight.py`）：检查 Paseo daemon、隔离分支与沙盒目录；传 `--live-probe` 时关键模型使用 `--wait-timeout 20s` 探活。远程目标必须为已启用的 `online` 节点；目标离线默认跳过检查，待跑任务全部依赖目标或传 `--require-target` 时预检失败。
2. **串行单任务推进**（同一开发线按依赖拓扑串行，消灭多 worktree 合并冲突）：
   - `开发与自测`（按额度选模）→ `代码审核`（按项目配置）→ `黑盒 & 白盒并行测试`（只读双隔离 Agent）→ `提交门禁 & Git Commit & 自动刷新 TASKS.md 打钩 [x]`。
   - 审核或任一测试不通过 → 携带精确复现步骤与问题清单打回 Codex，第 2 轮起自动升档 项目 dev_escalated 角色。
   - 单步硬超时默认 **20 分钟**，默认常规开发 **3 轮**。第三轮代码或测试仍失败时，按 limits.specialist_rounds 自动进入 **最多 2 轮 Astra 专项攻坚**。每轮独立新会话，携带第三轮和最近一次打回的证据，要求补回归和逐项说明。每轮仍须完整自测、独立审码、黑盒与白盒测试及提交门禁。设计待决、环境故障、限流和工作区异常沿用各自流程。专项仅使用 dev_escalated 的 Codex Astra xhigh，禁止降档。新项目默认 2，旧项目缺省 0，配置范围 0 到 2，仅对 max_rounds 为 3 的任务生效。专项耗尽后按上方规则核对具体场景进展，无加轮条件时熔断，记为 `BLOCKED` 并留存日志，自动跳过其下游依赖，继续跑其他无依赖任务。
3. **外部环境 / 目标机断连降级**：
   - L0 发现远程目标离线、批次仍可执行本地任务时，直接将待跑的目标机任务标为 `BLOCKED_ENV`，并继续执行独立的本地任务。
   - `requires_target: true` 任务遇目标机断连或权限缺失：等 30 秒重试 1 次；仍失败则将目标机测试标 `SKIP`，任务置为 `BLOCKED_ENV`（**不扣 3 轮代码返工预算**），外环继续跑 `requires_target: false` 的纯本地任务。
4. **批次收尾**：正式批次完结、熔断或超时后刷新看板与晨报；演练只写 `.workflow/logs/dry_run_TASKS.md` 和 `.workflow/logs/dry_run_MORNING_REPORT.md`。检测到外部修改时留存冲突现场；中断后在原夜间分支用 `--recover` 对账。退出码 `0` 为可执行任务完成，`2` 为阻塞、配额或超时的部分完成，`1` 为配置、预检、协议或冲突故障。
5. **套餐额度守卫**：每个真实开发轮次启动前刷新 `paseo usage --refresh --json`。需要的 5 小时窗口见底时按批次截止时间和等待上限等待重置，周额度见底且无法继续时暂停。
   - 等待五小时额度时每 180 秒复查，提前重置后可在原截止时间内恢复。纯 Codex 且无备选的项目支持 quota.manual_reset_wait_minutes，默认 0。启用时，周额度不足、五小时额度不足、额度暂不可查或收到运行时限额都先停止派发，仅轮询用量。两个窗口都高于门槛后才续跑，等待受该项、max_sleep_minutes 与批次剩余时长共同限制。清理未确认、重复限流或等待超限则停止。进程已退出时无法自行复活。
   - 审码或测试被限流且安全隔离后，批次内重试会重新核对同一候选的基线、路径和摘要，重跑验证、独立审码及黑白盒。已退出的批次可以在原分支用 nightly_loop.py <repo> --resume-candidate <attempt_id> 续跑当前任务的已自测候选。仅适用于 infra_error 或 quota_exhausted，保留原 stash。先检查原日志、任务规格和会话清理结果。
   - 首轮优先 Codex Sol。Gemini 5 小时和周额度分别至少为 70% 与 50%，且 5 小时额度领先 Codex 至少 15 个百分点时，可主动分担。Codex 触及 35% 或周额度 25% 的预留线后，优先考虑高于 40% 与 30% 预留线的 Gemini，其次考虑高于 5% 的 Cursor。预留条件均不满足时，仍可使用高于最低线的 Codex。
   - Gemini 写代码的前提是 Codex 两个窗口均高于最低线，且本轮由 Codex Sol 审码。审码前复查 Codex 额度，失去审码能力时暂停。Codex 见底时，首轮由 Cursor 写代码、Gemini 审码。Grok 只用于写代码，配置禁止用 Grok 审核或测试。
   - 第 2 轮起只用 Codex Astra。两个额度窗口均高于最低线时才能启动；5 小时额度见底时等 Codex 重置，周额度见底时暂停。攻坚限流后，确认会话清理且有可等待的 5 小时重置窗口时，重置后最多重试一次 Astra，否则暂停。配置禁止 Grok 攻坚，清理未确认时冻结现场。
   - 路由、等待和暂停写入晨报，演练跳过额度查询。L0 检查主模型实际使用的通道，并单独报告额外备选通道。

## 4. 权限最小边界与统筹 Agent 三色代审

底层执行 Agent 运行在工作区可写模式（越界会向 Paseo 发起权限申请）。统筹/审批器通过 `paseo permit ls --json` / `paseo permit allow|deny`（或 MCP `list_pending_permissions` / `respond_to_permission`）按三色规则审批，全部记录到 `.workflow/logs/audit_permissions.log`：

- **🟢 绿灯（自动批准）**：结构化原始命令经核验后，只批准工作区、临时沙盒或参考白名单内的受控只读查询。构建与测试由外环验证器运行。
- **🟡 黄灯（审慎裁决）**：结构化命令按 `yellow_policy_night` 处理，默认 `deny_and_record`，配置为 `manual` 可留给人工审批。Paseo 0.19.1 只返回申请理由的权限请求会直接拒绝并记录。
- **🔴 红线（永远直接拒绝，绝不代人批准）**：`git push` / `force` / 改主干分支、访问真实宿主机用户目录与凭证（`~/.ssh`、`~/.cursor`、真实 `USERPROFILE`）、越界删除、`sudo`、改系统服务配置。

验收脚本及其加载的仓内代码按宿主账号权限运行，临时目录与环境白名单只隔离默认写入位置与继承变量，试跑限于可信项目与无生产凭据账号。

## 5. 常用命令（均在 `~/.gemini/config/skills/day-night-workflow/scripts/`）

```bash
# 1. 为任意项目初始化 .workflow/ 与 AGENTS.md（自动把运行态加入 .git/info/exclude）
python3 ~/.gemini/config/skills/day-night-workflow/scripts/init_workflow.py /path/to/repo

# 2. 刷新带打钩 [x] 的 TASKS.md
python3 ~/.gemini/config/skills/day-night-workflow/scripts/render_tasks.py /path/to/repo

# 3. 跑 L0 预检（可加 --live-probe、--skip-daemon 或 --require-target）
python3 ~/.gemini/config/skills/day-night-workflow/scripts/l0_preflight.py /path/to/repo

# 4. 启动夜间确定性外环（支持 --dry-run 演练、--max-tasks N、--max-hours H）
python3 ~/.gemini/config/skills/day-night-workflow/scripts/nightly_loop.py /path/to/repo

# 旧版第三轮已熔断的任务，核对候选和审查证据后，在原分支接续专项
python3 ~/.gemini/config/skills/day-night-workflow/scripts/nightly_loop.py /path/to/repo --start-specialist T07

# 5. 中断后在原夜间分支对账
python3 ~/.gemini/config/skills/day-night-workflow/scripts/nightly_loop.py /path/to/repo --recover

# 6. 手动重生成晨间简报
python3 ~/.gemini/config/skills/day-night-workflow/scripts/morning_report.py /path/to/repo
```
