# pvsyst-cli-mcp 架构演进与开发方向报告（v0.13+）

> **编制背景**：结合对项目全仓的架构评审意见，剔除脱离 PVsyst 业务现实的“纯只读 CLI 封装”误判与低收益重写建议，提炼出**高投入产出比、面向可维护性与 LLM 易用性**的后续演进路线。

---

## 1. 战略定力：明确不能动摇的护城河

- **坚持“原生文件读写 + Headless `PVsystCLI`”双引擎路线**：`PVsystCLI.exe` 官方仅提供仿真、气象转换与许可查询，不提供建模/改型 API。放弃原生写能力会让产品退化为无意义的命令行壳子。
- **保留现有 `preserve_workspace_settings` 与私有桌面隔离**：[`_winlaunch.py`](../src/pvsyst_auto/native/_winlaunch.py#L636-L664) 是对 `PVsystCLI` 启动副作用的快照还原而非侵入式 patch，私有桌面则是绕过 VCL 弹窗抢焦点的最小代价方案，无需推倒重做。
- **聚焦“减债、解耦、降噪”而非推倒重写**：当前 134 个模块零循环依赖、核心逻辑已通过 `(cli, store)` 显式注入，重点放在解决真正会随版本迭代放大的 5 个结构性痛点。

---

## 2. 推荐落地的 5 项演进方向

### P0-1：抽离 `PVObject_` 通用文本块解析底座（消除分层倒置）

- **现状痛点**：[`editor.py`](../src/pvsyst_auto/components/editor.py#L92-L139) 里的 `ObjectBlock` / `objects()` 被 `native/`、`scene/`、`energy/`、`engineering/` 全线复用（fan-in 高达 35），导致底层模块反向依赖上层 `components` 领域包。
- **目标改造**：
  1. 新建底层纯解析模块 `src/pvsyst_auto/pvobject.py`（零业务依赖），迁入 `ObjectBlock`、`objects()`、`replace_value()` 等通用词法/块结构原语。
  2. `components/editor.py` 保留薄重导出以维持向后兼容，逐步把 `scene/`、`energy/`、`native/`、`project/` 的导入切到 `pvobject`。
  3. 同步梳理 `project/circuit.py` 的只读节点遍历原语，明确“通用文本结构 -> 工程电路模型 -> 领域能力”的单向依赖。
- **验收标准**：`scene/`、`energy/`、`native/` 下零导入 `pvsyst_auto.components.editor`；依赖图保持零环且跨层反向边清零。

```mermaid
flowchart TD
    A["pvobject.py (PVObject_ 块解析原语) + validation.py + paths.py"] --> B["project/ & components/ & scene/ & energy/ & weather/"]
    B --> C["engineering/ (选型/诊断/经济性)"]
    C --> D["workflows/ (端到端编排)"]
    D --> E["api/ (薄 MCP 工具壳 + Strict Schema)"]
```

---

### P0-2：收拢 PVsyst 版本与格式适配层（对冲上游升级风险）

- **现状痛点**：PVsyst 版本号、目录约定与十六进制位掩码散落在多处——例如 [`headless.py`](../src/pvsyst_auto/native/headless.py#L20) 的 `SHADING_FLAGS`、[`design.py`](../src/pvsyst_auto/workflows/design.py#L39) 的 `EXPECTED_WORKSPACE_BASENAME = "PVsyst8.1_Data"`，以及各合成器里的 `Version=` 与 `Flags` 常量。未来升级到 PVsyst 8.2 / 9.x 时需要全仓扫雷。
- **目标改造**：
  1. 新建 `src/pvsyst_auto/native/profile.py`，集中声明按 PVsyst 主次版本索引的 `PVsystProfile`（包含工作区目录命名规则、默认文本格式版本、阴影/双面/老化/防逆流 `Flags` 常量表、已验证 CLI 构建号）。
  2. 将 `EXPECTED_WORKSPACE_BASENAME` 从 `workflows/design.py` 下沉到 CLI/Profile 配置层，支持通过配置或版本探测匹配 `PVsyst8.x_Data`，不再写死在编排层。
  3. 给关键位掩码补充最小真机探针说明，确保未来适配 8.2 / 9.0 时只需新增或核对一个 Profile 配置表。
- **验收标准**：`workflows/` 层不再出现硬编码目录名与裸十六进制 `Flags`；版本相关常量集中于单一模块。

---

### P1-1：MCP 工具面“防膨胀”与重叠入口治理

- **现状痛点**：`v0.12.0` 后工具规模将达到 **49 默认 / 76 总计**（见 [`context.py`](../src/pvsyst_auto/api/context.py#L30-L80)）。其中存在多组名称相近、职责有重叠的入口（如 `pvsyst_create_grid_storage_variant` vs `pvsyst_create_grid_storage_system`、`pvsyst_simulate_design` vs `pvsyst_prepare_sourced_design`），增加 LLM 选错工具的概率与 Token 开销。
- **目标改造**：
  1. **设定工具预算硬上限**：默认组控制在 `<= 50` 个工具；后续新能力优先以参数扩展方式并入现有旗舰入口（参考 `v0.12.0` 存量改型并入 `pvsyst_run_engineering_task` 的做法），不轻易新增顶层工具。
  2. **清理默认组重叠项**：梳理 3~4 组边界模糊的默认工具，将偏底层/偏单步的变体下沉至 `expert` 组（保持完全兼容，仅在默认视图中降噪），并在 `description` 首句写清“何时用 A、何时用 B”。
  3. **拆分 `api/simulation.py`**：按领域拆分为 `api/weather.py`、`api/storage.py`、`api/engineering.py`、`api/results.py`（与 `GROUP_MODULES` 对齐），消除高扇出的单文件 god module。
- **验收标准**：默认组工具数稳中有降（目标 `40~45`）；`api/` 下按分组一对一映射，单文件体量受控。

---

### P1-2：建立“LLM 选工具评测 + 真机定期回归”双保险

- **现状痛点**：离线单测很全，但缺两类最贴近真实风险的验证：（1）给真实 LLM 喂入 `tools/list` 全套 JSON Schema 后的**选工具准确率**与 schema 体积监控；（2）真实 `PVsystCLI.exe` 回归只在本地手动跑，容易在多次提交间漏检原生格式回退。
- **目标改造**：
  1. **新增协议预算测试**：在 CI 中校验 `tools/list` 总字节/token 上限、所有工具描述具备明确 `[Category]` 与互斥边界提示、无重复或超长 schema 嵌套。
  2. **新增离线 LLM Tool-Routing Eval 基准集**（20~30 条典型中文/英文光伏工程提示词，覆盖新建/改型/多方案比选/屋顶 3D/光储/诊断/经济性），发版前一键跑完，要求 Top-1 路由准确率 `>= 95%`。
  3. **固化本地/自托管 Windows 真机烟测脚本**：一条命令串跑 `simulate_design`（固定+跟踪+东西向）+ `run_house_task` + `run_engineering_task`（改型）+ `compare_design_options`（多方案），作为每个 minor 版本发布前的必跑门禁。
- **验收标准**：CI 自动守护 Schema 体积；每次发版附带 Tool-Routing Eval 报告与真机 0-warning 回归记录。

---

### P2-1：热点路径增量补强类型 & 工作区元文件可选外置

- **现状痛点**：
  - [`design.py`](../src/pvsyst_auto/workflows/design.py) 等编排器内部流转大量裸 `dict[str, Any]`，靠数百行手工白名单校验维持契约。
  - [`store.py`](../src/pvsyst_auto/components/store.py#L421) 把 `.mcp-component-index.json` 和 `.mcp-variant-backups/` 写在用户工作区内，同步盘或 PVsyst 清理功能可能误触。
- **目标改造**（严格控制范围，避免过度设计）：
  1. **增量类型化**：不重做历史代码，仅对新增工作流和 `_design_flow` 的主结果上下文引入 `TypedDict` / `dataclass` 边界对象，逐步替代高出错率的裸 dict 键拼接。
  2. **状态目录可配置**：新增可选环境变量 `PVSYST_STATE_DIR`（默认保持现有行为兼容），允许用户将组件索引缓存和备份目录定向到工作区之外的独立目录；同时让索引持久化行为统一，不再因调用路径不同而时有时无。
- **验收标准**：新代码零新增手工 `frozenset` 字段校验；配置 `PVSYST_STATE_DIR` 后工作区内零额外隐藏文件。

---

## 3. 明确不做的事项（反模式红线）

| 不采纳的建议 | 拒绝理由 |
|---|---|
| 砍掉原生文件写入、退回“只读 + 薄 CLI 封装” | 会直接消灭项目 90% 的核心自动化价值，PVsystCLI 无官方建模 API |
| 重写或移除 `_winlaunch.py` 的私有桌面 / INI 还原 | 现有机制解决的是 PVsystCLI 自身 VCL 弹窗与改写 INI 的硬约束，风险可控 |
| 全仓重构为 100% 强类型领域模型 | 改动面波及上万行稳定代码，投入产出比极低，应只做热点渐进收敛 |
| 引入重型跨进程守护服务来替换 `RLock` | MCP 服务端定位为本地单用户桌面协同工具，乐观锁 SHA-256 + 文件锁已足够 |

---

## 4. 建议迭代节奏

| 阶段 | 目标版本 | 核心交付 | 预计收益 |
|---|---|---|---|
| **第一阶段：底座理顺** | `v0.13.0` | `P0-1`（抽离 `pvobject.py`）+ `P0-2`（集中 `PVsystProfile` 版本适配层）+ 拆分 `api/simulation.py` | 消除反向依赖，为 PVsyst 8.2 / 9.x 升级打好地基 |
| **第二阶段：体验与评测** | `v0.13.1` / `v0.14.0` | `P1-1`（默认工具面降噪）+ `P1-2`（Schema 体积门禁 + Tool-Routing Eval + 一键真机烟测） | 显著降低 LLM 误选率与上下文开销，发版质量可量化 |
| **第三阶段：渐进精修** | 随功能迭代顺手推进 | `P2-1`（热点 `TypedDict` 化 + 可选 `PVSYST_STATE_DIR`） | 低风险持续偿还技术债，不阻塞新特性开发 |
