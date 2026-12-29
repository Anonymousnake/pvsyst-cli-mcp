# PVsyst CLI MCP

[English](README.md) · **简体中文** · [从 v0.109.0 迁移](docs/v2/migration-guide.md) · [MIT 许可证](LICENSE)

**V2（0.200.1）仍在开发，尚未发布。** CLI 和 MCP 共用同一个研究服务。[V2 工程约定](docs/v2/v2-contracts.md)说明目标行为。已验证的功能与仍需验收的项目请查阅[能力清单](docs/v2/capability-ledger.json)。

PVsyst CLI MCP 将项目原始资料、物理模型、仿真回读和工程交付对应起来，便于另一位工程师独立复核。适用对象为 **固定倾角大型地面电站**和**常规工商业（C&I）屋顶光伏**。仅面向 Windows x64，直接调用 `PVsystCLI.exe`，不操作图形界面。原生仿真需要自行安装并授权使用 PVsyst 8；每次启动须获明确许可，同一 Windows 用户配置下同时只运行一个进程。

## 从图纸到工程结论

1. **竣工复原。** 记录图纸版次、设备表和逆变器台账出处，锁定实际组串和 MPPT 接线。接线记录缺失时应向现场核实，不能用优化结果代替实物接线。
2. **新建设计。** 地面项目核对排间距和禁布区，屋顶项目核对可用坡面与遮挡物。按选定的 PAN、OND 文件校核电压、电流和逆变器分配。仅获准做敏感性分析的屋面假设不能用于推荐、施工或报价。
3. **授权修订。** 更换逆变器时保留原方案，建立有独立标识的子方案，复核受影响的设备、接线和损耗。仅调整电价时，重新结算已验证的时序数据即可，无须重跑物理模型。
4. **第三阶段（Phase 3）：按启动次数预算比选。** 先确定候选方案、排除依据、必要证据和原生仿真次数上限。初筛只安排核验顺序，不能直接定优。核对保存后的模型、时标、单位与覆盖率。证据不足、预算耗尽或差异无法区分时，不强行推荐。
5. **可追溯交付与独立复算。** 将封存的研究记录、结论、输入依据、运行回执和原生文件打入同一 ZIP。保留已核验但未入选的方案；不得为仅做过初筛的方案生成运行记录。接收方先核对哈希和使用限制，再在干净的工作区独立复算。文件校验通过不等于复算通过。

可选的维护扩展仅包括基础交流或直流耦合储能（BESS，自发自用、分时削峰、容量扫描）和基础设备、电缆工程量清单（BOM），不承担电力交易策略或中压集电网设计。

## Windows 快速开始

Windows x64 的 `cp310-abi3` wheel 已包含 Rust 内核。持续集成的目标环境为 CPython 3.10 和 3.12。取得已开放 V2 入口并通过验证的安装包后，在 wheel 所在目录打开 PowerShell：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.200.1-cp310-abi3-win_amd64.whl[pdf]"
pvsyst status
pvsyst catalog --kind components
pvsyst inspect --sources survey.txt --project campus
```

不需要用 `pypdf` 提取 PDF 文字层时，可省略 `[pdf]`。使用 MCP 时，将客户端启动命令设为同一环境中的 `pvsyst-mcp`。请勿直接提交旧版请求。

`pvsyst-cli-mcp` 启动同一个标准输入输出服务，不增加工具。用 `PVSYST_WORKSPACE` 指定独立项目目录（默认为当前目录），CLI 和 MCP 应使用同一目录。输入和 ZIP 目标均使用相对路径。`.pvsyst` 保存证据绑定、原生输入和已完成的研究，不应作为交付包分发。非默认安装位置请用 `PVSYST_CLI` 指定已授权的 8.1.7.49382 可执行文件。状态查询不会启动 PVsyst 或检查许可证。

执行最后一条命令前，请创建内容为 `Site: Mesa` 的 `survey.txt`。正式研究时，使用 `project` 指定项目范围，使用 `sources` 列出工作区内的原始文件，包括签署的指令、电网许可、测量资料、接线表、PAN、OND、站点和逐时气象数据。合成示例见 `tests/support/loose_plant.py`。仍支持 `*.packet.json`，示例见 `tests/support/plant.py`。

预览时引用检查返回的 `evidence_id`、项目范围 `case_id` 和授权事实编号 `authority_id`。比较时还要提交完整的 `candidate_ids` 和 `policy_id`。修订预算包含已核实的母方案，比较预算则指剩余可启动次数。批准前请核对变更、费用、限制和所需次数。核准交流容量与并网注入上限互不替代。增量净现值按基准方案计算，单独列出电量、首年结算和折现差额。平局、经济证据不足或仅限研究时不选出推荐方案。CLI 退出码 3 不授权再次启动模拟。

## 同一套接口，16 个工具

MCP 和 `pvsyst <cmd>` 命令行共用同一套类型化请求和研究服务。默认 `tools/list` 完整响应按紧凑 UTF-8 JSON 计，目标 **≤ 30 KB**（30,000 字节），硬上限 32,000 字节，模式嵌套深度不超过 10。

| MCP | CLI 命令 | 用途 |
|---|---|---|
| `pv_status` | `status` | 检查运行环境、许可证和原生能力 |
| `pv_catalog` | `catalog` | 查询项目、方案、站点和设备 |
| `pv_inspect` | `inspect` | 核对资料出处、冲突、已保存状态和证据标识 |
| `pv_component` | `component` | 制备和校核设备数据 |
| `pv_weather` | `weather` | 获取、绑定并校验站点气象数据 |
| `pv_load` | `load` | 将负荷时序对齐到研究时标 |
| `pv_plan_design` | `plan-design` | 预览竣工复原或新建设计，检查可行性 |
| `pv_plan_revision` | `plan-revision` | 预览相对基准方案的授权修改 |
| `pv_plan_comparison` | `plan-comparison` | 确定候选集、核验要求和启动次数预算 |
| `pv_run` | `run` | 授权单次运行未改动且不受预算约束的模型 |
| `pv_execute` | `execute` | 按计划哈希批准并执行 |
| `pv_job` | `job` | 查询进度、运行尝试和已用预算 |
| `pv_results` | `results` | 读取观测值、诊断、使用限制和结论 |
| `pv_price` | `price` | 按电价重新结算已核验的时段数据 |
| `pv_export` | `export` | 打包已有研究，不重新仿真 |
| `pv_verify` | `verify` | 审核资料、对照独立结果或申请隔离复算 |

**先审计划，再消耗启动次数。** 原始资料与已核验的 `evidence_id` 二选一。审阅 `pv_plan_*` 返回的预览，将原样的 `plan_sha256` 提交给 `pv_execute`。输入、授权或预算发生变化时须重新预览。只有未修改且不受预算约束的单次运行、明确授权的单次隔离复算可在预检后直接启动。受预算约束的任务和多次复算均须先批准计划。

## 工程边界

| 包 | 职责 |
|---|---|
| `domain` | 不可变记录、校验、标识和使用限制，仅依赖标准库 |
| `intake` | 提取事实，保留出处、版次和单位 |
| `modeling` | 核对证据，求解阵列几何、设备和接线 |
| `native` | 编译输入、执行仿真、回读已保存模型和时序；`native.kernel` 连接 Rust 内核 |
| `decision` | 方案初筛、用 Python 统一结算已核验的电量、出具唯一结论 |
| `delivery` | 只读视图、渲染、清单、归档和完整性检查 |
| `surface` | 类型化 MCP 工具与 CLI 命令 |
| `extensions` | 可选的基础储能和工程量清单维护扩展，仅由 `bootstrap.py` 接入 |

`service.py` 编排研究流程，`verify.py` 独立重建证据和使用限制。七种不可变记录为 `EvidenceLedger`（事实与冲突）、`ProjectSpec`（物理意图）、`ConstraintPolicy`（授权与预算）、`ModelPlan`（求解后的方案）、`NativeReceipt`（实际运行回执）、`Adjudication`（唯一结论）和 `StudyArtifact`（封存的研究记录）。回执通过哈希绑定内容，不是数字签名。

## 工程检查

[代码规则](docs/v2/guardrails-policy.json)仅对文件长度作提示：不超过 1,200 行为正常，1,201–1,500 行提醒，超过 1,500 行建议复核，不单凭行数判失败。每个函数不得超过 **100 行或 25 个 AST 决策点**。私有模块总数不超过 **25**，准入清单只减不增，每个叶包最多一个，`domain` 和 `intake` 中不得存在私有模块。循环依赖、跨包导入私有模块、单行堆叠语句和无理由的转发链均会导致检查失败。发行版本由 Cargo 管理，内核 ABI 和工程规则独立版本化。

在源码目录中使用 Python 3.12 进行离线检查：

```powershell
python scripts/arch_report.py
python scripts/run_tests.py --suite unit --workers 1
```
