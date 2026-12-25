# day-night-workflow

昼夜双模式 AI 研发工作流（路线 A：确定性外环 + 短命内环 Agent，通过 Paseo 编排多模型协同）。

## 核心设计

- **白天人机协同拍板**：
  - 按 `product.json` 单一事实源生成两份离线单文件 HTML：
    - **B 分支线稿（`B-wireflow.html`）**：石墨手绘白板动画，展示每个入口的条件、结果、状态与缺口。
    - **C 交互原型（`C-prototype.html`）**：融合手绘三步因果白板、圆号步骤试走清单、白话词典与「改前 vs 改后」红绿并排对比，离线零外链、零 `innerHTML`。
  - **STE 简明文案校验**：`python3 scripts/product.py <repo> ste` 检查面向用户的文案句长与虚动词（自动对接 `explain-ladder/scripts/check_ste.py`，缺失时使用内置检查）。
  - **独立架构复审与基线冻结**：经独立只读复审并由人工批准后，用 `product.py <repo> freeze` 冻结带 SHA-256 的产品基线。
- **夜间确定性外环自动跑（`scripts/nightly_loop.py`）**：
  - 每个环节启动全新短命 Agent：`开发与自测` → `独立审码` → `只读隔离黑盒 & 白盒并行测试` → `提交门禁 & 自动刷新 TASKS.md / PROGRESS.html`。
  - 黑盒测试运行在源仓之外的空沙盒，只接收公开产物、`spec.json` 和冻结的 `experience` 合同，绝不接触源码。
  - 内置三色权限审计、套餐额度守卫、专项攻坚升级、按进展复核和晨间简报（`MORNING_REPORT.md`）。

## 目录结构

```text
day-night-workflow/
├── SKILL.md                  # Skill 完整规范
├── schemas/                  # 各环节输出 JSON Schema
├── scripts/                  # 确定性外环与产品走查工具链
│   ├── init_workflow.py      # 初始化项目 .workflow/ 与 AGENTS.md
│   ├── product.py            # 产品走查 init / render / ste / freeze / check
│   ├── timeline.py           # 生成离线总进度图 PROGRESS.html
│   ├── render_tasks.py       # 刷新任务看板 TASKS.md
│   ├── l0_preflight.py       # L0 预检（配置、分支、Paseo 与模型探活）
│   ├── nightly_loop.py       # 夜间确定性外环编排器
│   ├── morning_report.py     # 晨间简报生成器
│   ├── daytime_rescue.py     # 白天人工救援导出与启动
│   └── wf_common.py          # 公共校验、锁与权限判断
├── templates/                # B/C/PROGRESS 离线 HTML 与各角色提示词模板
└── tests/                    # 完整自动化单元测试套件
```

## 快速开始

```bash
# 1. 为目标 Git 仓库初始化工作流目录
python3 scripts/init_workflow.py /path/to/repo

# 2. 渲染 B 线稿、C 原型、PRODUCT.md 与 PROGRESS.html，并检查 STE 文案
python3 scripts/product.py /path/to/repo render
python3 scripts/product.py /path/to/repo ste

# 3. 人工确认后冻结产品基线
python3 scripts/product.py /path/to/repo freeze --decision "评审通过原因"

# 4. 运行 L0 预检并启动夜间外环
python3 scripts/l0_preflight.py /path/to/repo
python3 scripts/nightly_loop.py /path/to/repo
```

## 运行单元测试

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```
