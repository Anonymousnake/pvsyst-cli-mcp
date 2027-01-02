# PVsyst CLI MCP

[English](README.md) · **简体中文** · [从 v0.109.0 迁移](docs/v2/migration-guide.md) · [MIT 许可证](LICENSE)

**V2 · 0.251.2 工程契约**

面向 Windows x64 上的固定倾角、平单轴跟踪、东西人字架地面电站、常规工商业屋顶及光储一体化系统，支持本机 EPW/TMY3 与在线气象源（PVGIS/NASA POWER/Open-Meteo）、PVGIS/DEM 远景地平线、外部 3D 遮挡与女儿墙、双面组件、异构多型号子阵与共逆变器 PowerSharing、PAN 弱光/IEC 61853 校准、OND 三电压/热降额与 BTR 电池建模、细项物理损耗、三维布点与双极/跨区走线及美元全生命周期比选、弱电网 `E_Miss` 缺供回读以及同次仿真直出官方 PVsyst PDF 报告。CLI 与 MCP 共用 11 个工具，可查本机设备、模拟方案、评估收益/储能/BOM 并交付项目。[接口契约](docs/v2/v2-contracts.md)列出参数，[能力台账](docs/v2/capability-ledger.json)列出对应验证。

## 在项目工作区开始

原生模拟需要经过验证的 Windows 轮包和有许可的 PVsyst 8。同一 Windows 用户配置下只运行一个原生进程。CI 覆盖 CPython 3.10 和 3.12。在 PowerShell 中安装轮包，按需保留 PDF 读取依赖。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.251.2-cp310-abi3-win_amd64.whl[pdf]"
```

将 `PVSYST_WORKSPACE` 设为独立项目目录，默认使用当前目录。MCP 客户端可从同一环境启动 `pvsyst-mcp` 或 `pvsyst-cli-mcp`，通过标准输入输出通信。若程序装在其他位置，可设置 `PVSYST_CLI`。研究数据保存在 `.pvsyst/studies/<study_id>/`。文件使用工作区相对路径，导出请选择新文件名。

先查本机设备与气象，再将示例中的型号、站点和文件名换成本机实际值。最后一条命令只预览 60 kWp 屋顶设计，不会启动模拟。

```powershell
pvsyst status
pvsyst catalog --kind modules --query 580
pvsyst catalog --kind sites
pvsyst inspect --paths roof.dxf --paths wiring.csv
'{"design":{"family":"ci_roof","site":"Mesa.SIT","weather":"weather.csv","module":"M580","inverter":"I50","target_kwp":60,"geometry":{"width_m":40,"depth_m":30,"tilt_deg":10}},"preview_only":true}' | pvsyst design --json -
```

直接模拟时省略 `preview_only` 或设为 `false`。仅补问影响计算的物理缺项，允许采用明确的工程假设直接计算。无需用户提供哈希或再次执行。

## 一次比较两个屋面倾角

将以下对象传给 `pv_compare`，也可保存为 `tilts.json` 后运行 `Get-Content -Raw tilts.json | pvsyst compare --json -`。默认比较发电量。比较首年收益时，把 `objective` 设为 `year1_revenue` 并提供 `pricing`，例如 `{"export_rate":0.42,"currency":"CNY"}`。

```json
{
  "base": {
    "family": "ci_roof", "site": "Mesa.SIT", "weather": "weather.csv",
    "module": "M580", "inverter": "I50", "target_kwp": 60
  },
  "candidates": [
    {"name": "south-10", "design": {"geometry": {"width_m": 40, "depth_m": 30, "tilt_deg": 10}}},
    {"name": "south-15", "design": {"geometry": {"width_m": 40, "depth_m": 30, "tilt_deg": 15}}}
  ]
}
```

解读结果时，必须把 `provenance` 内的三类来源分开说明。资料事实 `facts` 来自文件，工程假设 `assumptions` 由本次研究采用，系统默认 `defaults` 由程序补入。另列 `unverified_items` 中的待核实风险，如屋面承载能力、未核实的并网限电条件。省略 `export_limit_kw` 表示本次未施加额外上网限制，明确填零表示禁止上网。

查结果、重算电价或导出时，使用返回的 `study_id` 或 `run_id`，两者选一。例如，已有运行编号为 `south-10` 时，执行 `pvsyst results --run-id south-10 --view hourly --limit 24` 可查看前 24 条逐时结果。重新计价直接使用已有时序。

## 工具与命令

| MCP | CLI | 用途 |
|---|---|---|
| `pv_status` | `status` | 查看本机运行环境与能力，无参数。 |
| `pv_catalog` | `catalog` | 查找设备、站点、气象文件、项目和变体。 |
| `pv_inspect` | `inspect` | 读取工作区文件，路径列表不能为空。 |
| `pv_component` | `component` | 检查 PAN、OND 或 BTR 文件，或根据铭牌数据新建。 |
| `pv_design` | `design` | 模拟单方案（可选官方 PDF/储能调度），或用 `base_run` 修改。 |
| `pv_compare` | `compare` | 比较至少两个具名候选方案，可共用基础参数。 |
| `pv_run` | `run` | 运行原生项目变体、已有运行或交付文件。 |
| `pv_results` | `results` | 读取摘要、逐月、逐时、诊断或 BOM 工程量数据。 |
| `pv_price` | `price` | 用电价/造价和（或）储能调度对已有结果重新评估。 |
| `pv_export` | `export` | 导出 Markdown、CSV、PDF、原生文件或 ZIP 包。 |
| `pv_verify` | `verify` | 检查交付文件完整性或复算工程结果。 |

## 工程边界

八个包分工如下。`domain` 定义不可变数据，`intake` 读取资料和直接输入，`modeling` 处理几何与电气约束，`native` 接入 PVsyst 和 Rust 内核，`decision` 比较方案并计价，`delivery` 负责报告与校验，`surface` 处理请求和响应，`extensions` 维护可选的基础储能与工程量功能。

七类内部记录贯穿工作流。`EvidenceLedger` 汇集来源，`ProjectSpec` 描述项目物理条件，`ConstraintPolicy` 定义研究准则，`ModelPlan` 保存建模结果，`NativeReceipt` 记录实际运行，`Adjudication` 给出结论，`StudyArtifact` 组织交付资料。Cargo 管理发行版本，内核 ABI 和工程语义分别演进。

## 离线开发检查

使用 Python 3.12。[工程门禁](docs/v2/guardrails-policy.json)检查包依赖、函数规模和循环引用，禁止使用正则表达式解析自然语言。SDK 工具列表目标为 15,000 字节，上限 18,000 字节，模式深度不得超过 8。

```powershell
python -B -X utf8 scripts/arch_report.py --strict-prose
python -B -X utf8 scripts/run_tests.py --suite unit --workers 1
```
