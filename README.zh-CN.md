# PVsyst CLI MCP

[English](README.md) · **简体中文** · [从 v0.109.0 迁移](docs/v2/migration-guide.md) · [MIT 许可证](LICENSE)

**V2 (0.212.0)**

CLI 和 MCP 共用同一个研究服务，负责结构化资料录入、仿真和复核。[V2 工程约定](docs/v2/v2-contracts.md)说明本版架构，[能力清单](docs/v2/capability-ledger.json)记录验证进度。

PVsyst CLI MCP 根据项目原始资料生成可编辑的 PVsyst 模型、经核验的结果和可追溯的交付包。适用于 Windows x64 上的**固定倾角大型地面电站**和**常规工商业（C&I）屋顶光伏**。原生仿真通过 `PVsystCLI.exe` 执行，需要安装已获许可的 PVsyst 8。每次启动须获明确授权，同一 Windows 用户配置下同时只允许运行一个进程。

## 从图纸到工程结论

1. **竣工复原。** 记录图纸版次、设备表和逆变器台账出处，锁定实际组串和 MPPT 接线。接线记录缺失时应向现场核实，不能用优化结果代替实物接线。
2. **新建设计。** 地面项目核对排间距和禁布区，屋顶项目核对可用坡面与遮挡物。按选定的 PAN、OND 文件校核电压、电流和逆变器分配。仅获准做敏感性分析的屋面假设不能用于推荐、施工或报价。
3. **授权修订。** 更换逆变器时保留原方案，建立有独立标识的子方案，复核受影响的设备、接线和损耗。仅调整电价时，重新结算已验证的时序数据即可，无须重跑物理模型。
4. **按启动次数预算比选。** 先确定候选方案、排除依据、必要证据和启动次数上限。初筛只安排核验顺序。核对保存后的模型、时标、单位和覆盖率。证据不足、预算耗尽或差异无法区分时，不强行推荐。
5. **交付研究成果。** 将封存的研究记录、结论、输入依据、运行回执和原生文件打入同一 ZIP。保留已核验的备选方案，不得为仅做过初筛的方案生成运行记录。接收方可审核交付包，另行申请在干净的工作区内重新仿真。

可选的维护扩展仅包括基础交流或直流耦合储能（BESS，自发自用、分时削峰、容量扫描）和基础设备、电缆工程量清单（BOM），不承担电力交易策略或中压集电网设计。

## Windows 快速开始

Windows x64 的 `cp310-abi3` wheel 包含 Rust 内核。持续集成使用 CPython 3.10 和 3.12 测试。请在已验证的 wheel 所在目录打开 PowerShell。运行最后一条命令前，在工作区创建 `survey.txt`，其中只写一行 `Site: Mesa`。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.212.0-cp310-abi3-win_amd64.whl[pdf]"
pvsyst status
pvsyst catalog --kind components
pvsyst inspect --action read --sources survey.txt --project campus
```

不需要用 `pypdf` 提取 PDF 文字时，可省略 `[pdf]`。将 MCP 客户端配置为从同一环境启动 `pvsyst-mcp` 或 `pvsyst-cli-mcp`。两者启动同一个标准输入输出服务。CLI 的 `--json -` 接受与 MCP 相同的请求对象。

用 `PVSYST_WORKSPACE` 指定独立项目目录（默认为当前目录）。CLI 和 MCP 应共用同一工作区。输入和 ZIP 目标均使用相对路径。`.pvsyst` 保存证据绑定、原生输入和已完成的研究，请勿对外分发。若已授权的 8.1.7.49382 可执行文件位于非默认目录，请设置 `PVSYST_CLI`。状态查询不会启动 PVsyst 或检查许可证。

## 读取资料并绑定声明

1. **读取。** 调用 `pv_inspect(action="read")`，提供项目范围和相对于工作区的 `sources`。服务按固定格式解析有效的 `Station.json`、`Tariff.json`、`*.spec.json`、`.PAN`、`.OND`、支持的 `.DXF` 几何数据、气象和负荷 CSV 文件以及回路台账。完全由这类数据组成的资料包（`machine_structured`）无须手动绑定。对于 `.pdf`、`.xlsx`、`.txt`、`.md`、`.eml` 和一般表格，服务将提取的文本划分为 `SourceBlock`，以 UTF-8 字节标明各块的起止位置。
2. **绑定文档证据。** 当 `intake_state` 为 `needs_binding` 时，操作员或 AI 阅读文档后调用 `pv_inspect(action="bind")`，传入上一步返回的 `evidence_id`，并通过内联 `submission` 或相对于工作区的 `submission_file` 提交 `bind.v1`。将授权、限制、并网限值、电价时段、方案变更和数据值绑定为类型化声明。[可引用整块，也可精确引用原文](docs/v2/v2-contracts.md#anchors-and-coverage)，例如 `{"block": 1, "quote": "Site: Mesa"}`。每个文档块的每段文字都须标为已引用（`claimed`）、背景（`background`）或待厘清（`unresolved`）。启动前须检查 `coverage` 并厘清所有遗留问题。

使用最新的 `evidence_id`，将项目范围作为 `case_id`，将所引用的授权事实编号作为 `authority_id`。比选时还要提交获准的 `candidate_ids` 和 `policy_id`。修订预算包含已核验的母方案，比选预算只计剩余的新启动次数。CLI 退出码 3 不授权重试。

核准交流容量与计量点的外送功率上限须分别核对。共用逆变器须明确分配 MPPT，多个阵列面须采用共同的坐标基准。计算增量净现值时，需提供基准方案、注明日期的确定报价、年度运行费用、估值日、折现率、研究年限、衰减率和签约并网边界的购售电价。报告分别列出电量（kWh）、首年结算额和相对基准方案的年末现金流折现差额，金额用货币最小单位表示。

## 独立复核对权限的影响

文档经解读但尚未独立复核时（`operator_interpreted`），已获批准的研究可启动 `PVsystCLI` 仿真（`launch`）、生成可编辑的原生项目，并精确比对已核验的结果（`compare`）。各项操作均须遵守相应的授权范围、限制和预算。结论保持为 `Withheld(independent_review_required)`。此时不能正式选定推荐方案（`Recommended`），也不能授权施工（`construct`）或报价（`quote`）。

通过 `pv_inspect(action="review")` 提交独立复核意见，复核人须确认本次研究所用的源文件包、声明集和文本块分类。系统核验复核人身份和证明。若仅新增复核确认，重新判定时会复用已核验的 `NativeReceipt`，**无须再次启动 PVsystCLI**。对于已独立复核的证据（`independently_reviewed`），`recommend`、`construct` 和 `quote` 均须[逐项获得授权和复核确认](docs/v2/v2-contracts.md#permitted-uses)。施工和报价还须由相应责任方授权。所有限制继续生效。

## `pv_verify` 的核验内容

归档哈希一致只能说明文件与清单相符。独立复核和实际仿真复现各有单独的结果。请分别查看六项结果。

| 维度 | 核验问题 |
|---|---|
| `archive_integrity` | 文件及其哈希是否与清单一致？ |
| `source_anchors` | 引用的源文件版次、字节范围和原文是否一致？ |
| `machine_reconstruction` | 能否重建结构化观测值和原文块？ |
| `documentary_review` | 独立复核人是否确认了声明和文本块分类？ |
| `engineering_recomputation` | 重新计算的结果、使用限制和结论是否一致？ |
| `native_replay` | 经授权在隔离环境中重新运行 PVsystCLI 后，能否重现观测值？ |

## 同一套接口，16 个工具

MCP 和 `pvsyst <cmd>` 共用同一套类型化请求。按 V2 工程约定，默认 `tools/list` 完整响应以紧凑 UTF-8 JSON 计，目标为 25,500 字节，模式嵌套深度目标为 8 层。上限分别为 30,000 字节和 10 层。

| MCP | CLI 命令 | 用途 |
|---|---|---|
| `pv_status` | `status` | 查询运行环境、许可证状态和可用的原生功能 |
| `pv_catalog` | `catalog` | 检索项目、方案、设备和站点 |
| `pv_inspect` | `inspect` | 读取原文块，绑定声明及其出处，或记录对指定证据版本的独立复核意见 |
| `pv_component` | `component` | 准备并校核光伏组件和逆变器数据 |
| `pv_weather` | `weather` | 获取、绑定并校验站点气象数据 |
| `pv_load` | `load` | 将负荷数据与气象时序对齐 |
| `pv_plan_design` | `plan-design` | 预览地面或屋顶电站的复原与新建方案，校核容量和可行性 |
| `pv_plan_revision` | `plan-revision` | 预览已获授权的模型变更，包括设备更换 |
| `pv_plan_comparison` | `plan-comparison` | 确定候选方案、初筛规则、证据要求和启动次数预算 |
| `pv_run` | `run` | 授权单次仿真，仅适用于未改动且不受预算约束的方案 |
| `pv_execute` | `execute` | 按预览返回的哈希批准并执行对应计划 |
| `pv_job` | `job` | 查询任务进度、启动记录和预算用量 |
| `pv_results` | `results` | 读取观测值、诊断信息和工程结论 |
| `pv_price` | `price` | 按新电价重新结算已核验的时序数据 |
| `pv_export` | `export` | 打包已封存的研究成果，无须重新仿真 |
| `pv_verify` | `verify` | 分六项报告核验结果，支持归档审计、独立比对和隔离重跑 |

**启动前先核对计划。** 原始资料与已核验的 `evidence_id` 二选一。在预览中核对变更、排除项、费用、限制和所需启动次数，再将原样的 `plan_sha256` 提交给 `pv_execute`。输入、授权或预算变化时须重新预览。只有未修改且不受预算约束的单次运行、明确授权的单次隔离重跑可在预检后直接启动。受预算约束的任务和多次重跑均须先批准计划。

## 工程边界

| 包 | 职责 |
|---|---|
| `domain` | 不可变记录、校验、标识和使用限制，仅依赖标准库 |
| `intake` | 解析结构化数据、提取原文块并校验带出处的声明 |
| `modeling` | 核对证据，求解阵列几何、设备和接线 |
| `native` | 编译输入、执行仿真、回读已保存模型和时序。`native.kernel` 连接 Rust 内核 |
| `decision` | 方案初筛、用 Python 统一结算已核验的电量、出具唯一结论 |
| `delivery` | 只读视图、渲染、清单、归档和完整性检查 |
| `surface` | 类型化 MCP 工具与 CLI 命令 |
| `extensions` | 可选的基础储能和工程量清单维护扩展，仅由 `bootstrap.py` 接入 |

`service.py` 编排研究流程，`verify.py` 独立重建证据和使用限制。七种不可变记录为 `EvidenceLedger`（来源、声明、冲突和复核记录）、`ProjectSpec`（物理意图）、`ConstraintPolicy`（授权与预算）、`ModelPlan`（求解后的方案）、`NativeReceipt`（实际运行回执）、`Adjudication`（唯一结论）和 `StudyArtifact`（封存的研究记录）。回执通过哈希绑定内容，不含数字签名。

## 工程检查

[代码规则](docs/v2/guardrails-policy.json)对超过 1,200 行的文件作提示，超过 1,500 行时建议复核。每个函数最多 **100 行、25 个 AST 决策点**。私有模块准入清单只减不增，总数最多 25 个，每个叶包最多一个，`domain` 和 `intake` 中不得存在私有模块。循环依赖、跨包导入私有模块、单行堆叠语句和无理由的转发链均会导致持续集成失败。发行版本由 Cargo 管理，内核 ABI 和工程规则独立版本化。

`arch_report.py --strict-prose` 是长期执行的 AST 检查，禁止在生产代码中用正则表达式解析自然语言、用关键词分类，或在下游解析原文、引文和诊断消息。工程判定依据类型化声明和诊断代码。请在源码目录中使用 Python 3.12 运行离线检查。

```powershell
python scripts/arch_report.py --strict-prose
python scripts/run_tests.py --suite unit --workers 1
```
