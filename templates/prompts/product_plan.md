# 开发前产品走查

先用用户语言描述目标、入口与退出。所有面向用户的文案（`goal`、`action`、`given`、`when`、`expect`、`then`、`milestones.detail`）遵循 Sky Skills `explain-ladder` 的 **STE 打八折写作规范**：
- 一句只说一件事，主动语态（写出谁做），同一个东西只用一个名字。
- 说明句中文 ≤ 50 字（英文 ≤ 25 词），操作步骤中文 ≤ 30 字；不用「进行/作出/予以 + 动词」等虚动词，直接写动作。
- 写完 `product.json` 后运行 `python3 scripts/product.py <repo> ste` 核查零 STE 告警。

先做 B，逐步画清前提、操作、成功、失败、取消、恢复、权限差异和下一步。再独立制作 C，让用户能操作同一场景，用编号互相定位。两份都要交付，用户可单独打开任何一份。全局 B/C 模板内置 Sky Skills `graphite-design` 手绘铅笔白板动画（暖纸底 `#f6efe2` / 藏青夜纸 `#131925`、石墨线 `#39332c`、少量彩铅排线、先线后色逐笔画出、支持重画与 0.5x/1x 调速、离线零外链、尊重减少动画设置），并在 C 模板左侧融合 `primer-design` 超大圆号试走清单（先写清「做什么」与马克笔黄高亮「预期看到」，点击卡片直接驱动右侧宿主舞台并统计已试走进度），无需额外手写 SVG。无图形界面的工程可以模拟命令输入输出、设备按键、状态或请求响应。涉及真实宿主时用虚构样本并标明假设。

按功能全景和版本安排标出本期、以后、明确不做、待证实能力。跨平台技术对照另列机制、入口、显示差异、能力缺口和证据。独立审查遗漏路径、可行性与可测性。向用户展示两份文件、实际效果差异、风险和验收办法，等待用户明确确认。不得用任务完成状态推定用户体验已验收。

同时给总进度图配上短标题和各任务的功能名，避免把整段开发说明放到时间线上。将下列示例字段写入 product.json 顶层，任务状态和时间由工作流自动读取。

    "progress_title": "申请服务",
    "milestones": {
      "T01": {"phase": "一期", "name": "提交申请", "detail": "填写资料后可提交申请并获得受理编号。"}
    }

## C 必须贴近真实使用环境

先确认用户在哪种设备或应用里、用什么动作完成任务、出错后能做什么。模拟真实布局、操作顺序、可输入数据与反馈，禁止把试走退化成纯文字按钮。使用虚构样本，明确哪些现状有证据、哪些属于假设。不要把内部技术对照、真实凭据或开发说明放到展示字段。

沿用 schema 1。顶层 `environment` 可设 `title`、`address`、`chrome`、`initial_state` 和 `state_labels`。外壳可用 `browser / desktop / mobile / handheld / terminal / ide`。场景的 `stage` 可覆盖外壳、标题和地址。状态与补丁均为扁平对象，值用文本、有限数值或布尔值。标签按同名键提供文本。

给每条分支设置可达的 `demo`。动作成功、失败、权限受限要分别触发。用 `receipt` 写简短回执，用 `state_patch` 更新会话。屏幕文案、表格单元格、表单默认值及回执可用 `{{状态键}}`。表单提交的回执和补丁也能用 `{{字段名}}`。未完成分支的 `current` 可以是一句现状或独立响应对象，例如 `{"output":"ERROR offline","exit_code":1}`。现状不继承目标补丁。重置会话会恢复初始值。

| interaction | stage 配置 | demo 触发与响应 |
| --- | --- | --- |
| form | `fields` 列表，每项必填 `name`，可设 `label/required/value/placeholder/type`。类型为 text、email、number、textarea、select、switch、checkbox。select 配 `options` 文本数组，开关和复选框初值用布尔，其他初值用文本。用 `submit` 命名提交键 | `trigger` 为 valid 或 invalid，可用 `match` 精确匹配字段值，具体条件优先。默认模板展示校验、保留输入和回执 |
| terminal | `prompt` 和 `logs`，日志可带 DEBUG、INFO、WARN、ERROR | `command` 为实际输入的样例命令，`output` 为文本或逐行文本数组，`exit_code` 为整数 |
| screen | `screen` 初始画面，`elements` 为文本或含 `label` 的对象列表。可设 `type` 为 button、card、text、hotspot，可配 `trigger` 和成对的整数百分比 `x/y`。实体键 `keys` 为名称列表 | `trigger` 对应控件触发名或按键文字，`screen` 切换画面，`popup` 显示弹窗 |
| table | `columns` 列名列表，`rows` 每行按列名给值，`filter` 默认最后一列。用 `actions` 选择 detail、approve、reject、toggle、delete | `trigger` 为行操作名或 select，`row` 可指定第一列的原始文本，配 `receipt` 和补丁 |
| flow | `nodes` 至少两个，`requests` 为报文样例，`faults` 可选 normal、delay、disconnect、split、merge、timeout | `input` 匹配报文，`fault` 匹配故障模式，`steps` 给出报文步骤 |
| chat | `assistant` 与 `greeting` | `input` 是快捷指令，`reply` 是回复，例 `"tool":{"name":"构建","steps":["检查配置","编译"],"approval":true}`。审批仅模拟 Allow / Deny |
| code | `code`、`suggestion` 或 `files` 列表，每个文件有 `name`，可覆盖代码与补全，`diff` 用 `before/after` 指定原文与替换内容 | `input` 指定文件名，`trigger` 取 accept、reject、tab |
| drop、mention、tab | 沿用原有拖放、@ 引用与补全，每条分支都保留 `file` 与布尔 `protected`，可使用 code 的片段配置 | 用示例文件区分分支，保护文件也要实测 |
| choice | 仅作旧计划或简单决策兜底 | 用 `trigger` 命名动作，结果与期望各展示一次 |

## 复合环境与项目模板

`workbench` 的 `stage.layout` 取 horizontal 或 vertical，`panels` 放 2～3 个平铺的面板。每个面板用 `interaction` 选内置舞台，其余配置直接写在面板上。使用 `id` 和 `demo.panel` 指定分支所属面板，面板间用状态联动。例如左侧执行命令，右侧设备屏立刻更新。也可组合列表与表单、代码与对话。

```json
{
  "interaction": "workbench",
  "stage": {
    "layout": "horizontal",
    "panels": [
      {"id": "cli", "interaction": "terminal", "chrome": "terminal", "prompt": "dev $"},
      {"id": "display", "interaction": "screen", "chrome": "handheld", "screen": "设备 {{link}}", "keys": ["返回"]}
    ]
  },
  "cases": [
    {"id":"S03-01","when":"连接设备","expect":"设备屏显示在线","then":"查看设备","state":"未实现","demo":{"panel":"cli","command":"connect","output":["INFO connected"],"state_patch":{"link":"在线"}}},
    {"id":"S03-02","when":"返回主页","expect":"回到主页","then":"重新选择功能","state":"待确认","demo":{"panel":"display","trigger":"返回","screen":"主页"}}
  ]
}
```

专用宿主可在项目放置 `.workflow/C-template.html`，默认使用全局模板。建议复制全局模板，保留头部离线 CSP（`default-src 'none'`）、脚本里的 `const plan=/*PLAN*/;`、分支定位与返回 B 链接。禁止符号链接与外部资源。所有动态文本用 textContent 或安全转义。模板内联脚本由项目提供，发布前须审查，禁止执行实际命令、连接外网或访问真实用户数据。

用 `python3 scripts/product.py <repo> render` 重新生成。从 B 和进度图的 `#分支编号` 进入 C，实走正常、异常、取消与恢复，核验高亮入口、现状切换、面板联动与重置。避免大段重复验收文案和层层嵌套的卡片。
