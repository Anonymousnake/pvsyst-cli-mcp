# PVsyst CLI MCP

> **V2 开发分支（0.200.0），尚未发布。** 不兼容的变更见 [V2 设计约定](docs/v2/v2-contracts.md)。以下指南介绍已发布的 V1，不代表 V2 已实现的功能。

[![PyPI version](https://img.shields.io/pypi/v/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) | **简体中文** | [更新日志](CHANGELOG.md)

Windows 下配合本地 PVsyst 8 使用的 **100% 纯无头化（Headless）** MCP 服务端与 Python 工程封装库（彻底移除 Win32 GUI 自动化）。一方面封装官方 `PVsystCLI.exe` 的仿真、气象转换与许可查询；另一方面内置**必选原生 Rust（`PyO3`/`abi3`/`rayon`）计算内核**（27 个核心引擎：流式 CSV 解析、8,760h 现货/分时储能 DP/LP、蒙特卡洛财务、3D SAH-BVH 阴影、DEM 地形场平与水文、中压潮流、AutoCAD R2000 `.DXF`/一次单线图、IEC 60076-7/61724-1/60287 与 ASCE 7-22）。

运行本项目需要本机已安装 PVsyst 并配置有效许可证。

通过 `spec.iteration` 和 `spec.delivery_zip` [限定变量、比较实机方案并打包交付](docs/iteration.md)。

通过 `physical_layout`、`placement` 和 `routed_network` [完成屋面与地块排布、组串及线路损耗核算](docs/physical-design.md)。

通过 `spec.device_check` [验证组件和逆变器](docs/device-check.md)。先检查型号、来源和物理参数，再用隔离的 PVsyst 工程核对弱光、温度、电压电流和转换效率。

通过 `spec.loss_model` [推算线阻并核验原生输出](docs/physical-effects.md)。屋面任务可按组件核对跨表串序和障碍物接触，结果工具可对照限发及回跟，分开报告无激发、缺少证据和原生响应异常。

使用 `spec.network` [按分区求解接线](docs/physical-network.md)，核对多朝向组串、汇流箱、闲置端口、物理逆变器与表计覆盖范围。

使用 `design_sources.inspect_only=true` [审阅工程资料包](docs/design-sources.md)。可按分区核对 Excel、单线图摘录和既有工程，补交资料后重新预检。

[空间建模、气象与受控对照](docs/model-evidence.md)提供屋面分区、跟踪与双面回读、站方气象字典、计量范围、交流核账和灵敏度试验示例。早期工程如已配置低压线缆却出现全年零线损，请在新变体中重新应用线缆截面后核对。

`pvsyst_simulate_design` 支持按已建电站接线生成固定阵列、逐月反照率和子阵等效电阻。使用预检返回的指纹约束正式仿真，核对保存值。见[固定阵列示例](docs/workflows-guide.md#明确接线的固定阵列)。

[从规格书、设备表与单线图摘录提取设计参数](docs/design-sources.md)。使用 `pvsyst_suggest_sizing(wiring=...)` 核对锁定接线、每路电流和可用位置。

## 常用任务入口

| 要做的事 | 入口工具 | 详细文档 |
|---|---|---|
| 零模板执行固定倾角、地面棚架/跟踪器/东西双坡（3D 地块 / DXF / `.pvc` 显式 `subarrays` / KML·KMZ·GeoJSON `gis_name` / `auto_dem` / MV-HV 变压器）或离网光储柴（`scope="stand_alone"`），支持 WebGL2 3D 预览（`preview_html_name`）、AutoCAD `.DXF` 总平（`dxf_output_name`）、SVG/DXF 单线图（`sld_output_name`）与交直流线损闭环回填 | `pvsyst_suggest_sizing`、`pvsyst_simulate_design` | [单方案设计指南](docs/workflows-guide.md#1-单方案设计输入与全年流程) |
| 基于规格书引用或原始 `datasheet_text`/`datasheet_name`（可选 `[pdf]` `pypdf` 及扫描件视觉接力）零模板合成 `.PAN`/`.OND`/`.BTR`（支持 `advanced_physics` 物理校准与 `.sources.json` 存证） | `pvsyst_list_components`、`pvsyst_build_sourced_component`、`pvsyst_update_component` | [规格书组件构建](docs/workflows-guide.md#2-基于规格书引用创建自定义-pan--ond--btr-组件) |
| 拉取权威气象数据（`Open-Meteo ERA5`、`PVGIS v5.3 TMY`、`NASA POWER`）并一键制备 `.SIT`/`.MET`（`prepare=true`） | `pvsyst_resolve_location`、`pvsyst_acquire_weather`、`pvsyst_prepare_weather` | [气象制备指南](docs/workflows-guide.md#3-站点与标准逐时亚小时气象制备pvsyst_prepare_weather) |
| 按计量点、时标和质量规则对比原生并网端、逆变器端或阵列直流端与实测电量 | `pvsyst_read_results(meter_comparison=...)` | [计量对比](docs/workflows-guide.md#计量对比) |
| 构建 3D 住宅/工商业屋顶场景（支持 `auto_layout` 女儿墙/障碍物避让与自动编串）并跑 `linear` 或 `module_layout` 阴影仿真 | `pvsyst_run_house_task` | [住宅 3D 任务](docs/workflows-guide.md#4-住宅-3d-场景端到端任务pvsyst_run_house_task) |
| 批量参数扫描（`use_cache=true`、`surrogate_top_k`）、损失链与 IEC 60076-7/61724-1 红黄灯体检以及有界 1 轮 A/B 自动纠偏 | `pvsyst_run_batch_sweep`、`pvsyst_diagnose_results`、`pvsyst_optimize_variant` | [工具参考](docs/tool-reference.md) |
| 规划 TOU `PowerShift` 策略、配置原生 AC 耦合储能（直接返回 `battery_bank` 组串电压与 kWh）、寻优光储配容（`spot_dp`/`spot_rolling`/`analytical_dc_coupled`/离散 `.bess.json`）及可组合项目融资/蒙特卡洛/多路收益叠加 | `pvsyst_create_grid_storage_system`、`pvsyst_plan_tou_storage_schedule`、`pvsyst_optimize_bess_sizing`、`pvsyst_evaluate_economics` | [光储与经济性](docs/workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage) |
| 一站式光伏/光储可研、生成中英双语 Plotly HTML + 可复算公式 `.xlsx` + 离线 WebGL2 MCP App 预览、多架构对比（`expert`）或存量电站改造与 ZIP 交付 | `pvsyst_run_feasibility_study`、`pvsyst_generate_report`、`pvsyst_export_engineering_delivery`、`pvsyst_project_handoff`、`pvsyst_run_engineering_task` | [工程修订与交付](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |

服务默认仅注册 **8 个默认核心组共 24 个高频工具**（无损压缩后仅 ~42 KB / ~1.05 万 tokens，较 `v0.43` 降幅 `-89.3%`，深层结构可通过 `pvsyst://schemas/index` 与 `pvsyst://schemas/{schema_name}` 按需读取，运行时保持 100% Pydantic 强校验）。设 `PVSYST_TOOL_GROUPS=core` 加载 12 个超精简入口（~23 KB），设 `PVSYST_TOOL_GROUPS=all` 加载全部 **34 个工具**（~60 KB），或按需显式指定组名列表（如 `setup,projects,components,weather,storage,simulation,results,engineering,expert`）。详见[工具参考](docs/tool-reference.md)。

## 安装与环境准备

环境要求：Windows、Python 3.10+、本机已安装 `PVsystCLI.exe`（已在 8.0.6、8.1.6、8.1.7 验证）。可选扩展：`pip install "pvsyst-cli-mcp[geo]"`（`rasterio` 读取 GeoTIFF 高程）、`pip install "pvsyst-cli-mcp[pdf]"`（`pypdf` 解析 PDF 规格书）。

```powershell
# 推荐：PyPI 预编译 cp310-abi3 轮子已内置 Rust _core_rs，无需本地安装 Rust 工具链
pip install pvsyst-cli-mcp

# 或使用 uvx 免安装直接运行
uvx --from pvsyst-cli-mcp pvsyst-mcp
```

从源码构建（`pip install -e .`）使用 `maturin`，需要安装稳定版 Rust 工具链（`rustup`）。

## 接入 MCP 客户端

```json
{
  "mcpServers": {
    "pvsyst": {
      "command": "uvx",
      "args": ["--from", "pvsyst-cli-mcp", "pvsyst-mcp"],
      "env": {
        "PVSYST_CLI": "C:/Program Files/PVsyst8.1.7/PVsystCLI.exe",
        "PVSYST_WORKSPACE": "C:/path/to/PVsyst8.1_Data"
      }
    }
  }
}
```

- **按需裁剪工具组**：默认暴露 **24 个核心工具**；设置 `"PVSYST_TOOL_GROUPS": "core"`（12 工具）、`"all"`（**34 个工具**）或显式逗号列表（`setup`、`projects`、`components`、`weather`、`storage`、`simulation`、`results`、`engineering`、`admin`、`expert`）。
- **工作区隔离**：可选 `"PVSYST_STATE_DIR": "C:/path/to/pvsyst-mcp-state"` 将索引、扫描缓存与备份隔离到工作区外。
- **协议资源与提示词**：内置 6 个标准工作流 Prompt、按需 Schema/工作区资源及 MCP App `ui://pvsyst/preview/latest`。首次连接建议先调用 `pvsyst_capabilities` 与 `pvsyst_license_info`。

见[工作区保护、平台支持与发布验证](docs/runtime.md)。

## 原生 Rust 性能概览

Windows x64 / Python 3.12 历史 `v0.16`–`v0.44` 纯 Python 基线与原生 Rust 实测对比（当前 Rust 必选内核基准可直接运行 `python scripts/benchmark.py`；Windows 实机 `PVsystCLI.exe 8.1.7` 8,760h 对标报告见 [docs/calibration-benchmark.md](docs/calibration-benchmark.md)；完整版本演进见 [CHANGELOG.md](CHANGELOG.md)）：

| 压测场景 | 旧纯 Python 基线 | 原生 Rust（`rayon`） | 提速 |
|---|---:|---:|---:|
| 全税务/贷款蒙特卡洛（5,000 次 × 20 年 + 龙卷风） | 16,872 ms | **10.9 ms** | **1,552×** |
| 实景 3D SAH-BVH 阴影 + MPPT 聚类（100 台 × 720h） | 24,128 ms | **15.8 ms** | **1,528×** |
| PVsyst 级 2D 近阴影因子表（30 台 + 264 天空/地面片） | 25,312 ms | **18.4 ms** | **1,378×** |
| 前期光储多目标帕累托寻优（54 方案 × 25 年 × 8,760h） | 7,773 ms | **10.8 ms** | **718×** |
| 8,760h IEC 60287 动态热载流与 25 年 TCO 选径（400 回路） | 50,187 ms | **104.0 ms** | **483×** |
| 3D TIN 逐排场平土方与桩基 BOM（800 排 / 7,200 根桩） | 1,933 ms | **7.5 ms** | **259×** |
| BESS Stage-1 36 方案寻优（15 分钟 / 35,040 行） | 16,115 ms | **66.4 ms** | **242×** |
| 100 MW 中压潮流 + IEC 60909 短路（32 箱变 × 8,760h） | 1,021 ms | **6.3 ms** | **163×** |
| `ComposPV/` 500 器件库并发冷扫描 | 2,603 ms | **50.4 ms** | **52×** |
| SFI CSV 解析（8,760 × 25 冷跑）/ 列式缓存内存 | 1,374 ms / 7.5 MB | **126 ms / 1.7 MB** | **10.9× / -77%** |

## 状态字段说明

| 状态 / 标志 | 含义 |
|---|---|
| `ready` | `dry_run` 预检通过，未写盘且未调用 PVsyst |
| `prepared` | 工程或输入文件已落盘，尚未跑仿真 |
| `completed` + `native_consumption_verified=true` | PVsystCLI 仿真完成并通过时间轴、列与单位核验 |
| `needs_review` | 流程完成但含需人工复核项（如自动选型假设、气象偏移或物理诊断提示） |
| `blocked` / `failed` | 前置检查或 CLI 失败；查看 `issues` 后换新工程名重试 |
| `confidence_tier` | 仿真后**结论可信度闸门**（`engineering_grade` / `preliminary_with_assumptions` / `blocked_diagnostic_only`） |

**如何读取推荐结果**　储能的 `best` 保留初筛结果。最终判断读取 `recommendation`、`verification_gate` 和 `executive_summary`。批扫需检查 `results_complete` 和 `recommendation_scope`，原生结果的结构校验不能单独证明每项参数都产生预期物理变化。详见[复核、续跑及计费说明](docs/decision-evidence.md)。

使用 `python -m pvsyst_auto.replay delivery.zip` 校验工程包。指定 `--cli` 与 `--workspace` 可在独立目录复算并网修订，也可用 `--reference-csv` 和 `--reference-build` 对照同构建的另一份原生结果。

通过 `pvsyst_evaluate_economics` 的 `meter_settlement.dispatch`，可用同一份负荷和光伏出力生成无储能、仅光充、允许网充三种情景，按月核对电费。详见[电表、合同与账单示例](docs/decision-evidence.md#逐月复算工商业电费)。

## 目录结构

```text
src/pvsyst_auto/
├── api/          # MCP 服务注册、Prompt/Resource、Schema 压缩与 34 个工具入口
├── workflows/    # 端到端业务流（设计、3D 地面、批处理、优化、住宅、Plotly/Excel 报告、交付打包）
├── engineering/  # 工作区 PV/OND/BESS 自动选型、可信度闸门、容量预估、物理诊断与财务模型
├── project/      # .PRJ/.VCx 解析、零模板合成器、双面模型、子阵电路树与朝向控制
├── components/   # .PAN/.OND/.BTR/.GEN 管理、PDF/文本规格书解析与单二极管/Mode-1 零模板合成
├── scene/        # .pvc/.pvc2/.dxf/GIS 解析、3D DEM 地形贴合、阴影与 AutoCAD DXF/SLD 导出
├── energy/       # MV/HV 变压器、逐时负荷、AC 耦合储能、光谱/故障与并网限发
├── weather/      # Open-Meteo ERA5 / PVGIS v5.3 TMY / NASA POWER 与亚小时 .SIT/.MET 制备
├── native/       # PVsystCLI.exe 进程封装、私有桌面启动、列式 CSV 缓存与内置 BTR 档案
├── _accel.py     # 必选 Rust `_core_rs` 原生计算核心加载器（含精确版本守卫）
└── results.py    # 仿真结果 CSV 解析与逐时/亚小时指标汇总

rust/pvsyst_core_rs/  # 必选 PyO3/abi3/rayon Rust 计算内核（27 个原生引擎模块）
```

详细架构、功能矩阵及测试发版指南见 [docs/architecture.md](docs/architecture.md)、[docs/native-entry-map.md](docs/native-entry-map.md) 与 [docs/workflows-guide.md](docs/workflows-guide.md#7-测试ci-验证与发版)。

## 许可证

[MIT](LICENSE)。
