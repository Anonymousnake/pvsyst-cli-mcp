# PVsyst CLI MCP

[![PyPI version](https://img.shields.io/pypi/v/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/pvsyst-cli-mcp.svg)](https://pypi.org/project/pvsyst-cli-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) | **简体中文**

Windows 下配合本地 PVsyst 8 使用的 **100% 纯无头化（Headless）** MCP 服务端、独立器件库 CLI（`pvsyst-catalog`）与 Python 封装库（彻底移除 Win32 GUI 点击自动化）。它一方面封装了官方 `PVsystCLI.exe` 的仿真、气象转换和许可查询命令；另一方面提供全套原生文本解析与零模板合成引擎（`.PRJ`、`.VCx`、`.PAN`、`.OND`、`.BTR`、`.GEN`、`.SIT`），全面覆盖**产品手册驱动的独立器件库构建**（三级缺失字段追问、物理纠错与 `.bess.json` 双层储能档案）、**器件库硬门禁自动选型**（低温安全裕度、双面电流校核、离散储能柜首年净交流能量与 EOL 披露）、**仿真后红/黄灯体检与结论可信度闸门**（有界 1 轮 A/B 纠偏与红灯禁发投资结论）、并网（含多朝向无限棚架）与 **Stand-Alone 离网光储柴微网**、符合 PVsyst 8.1.7 原生校验规则的中高压 MV/HV 多级变压器网络、3D DEM 连续地形贴合、跨朝向原地转换、光谱修正、原生 PDF 财务页、3D 住宅与工商业屋面自动排布、多源气象一键制备、TOU 经济性与可组合项目融资（债务/税务/折旧/DSCR/股权 IRR）评估以及 Plotly 交互式 HTML + 5 工作表活公式 Excel 工程报告。

运行本项目需要本机已安装 PVsyst 并配置好有效许可证。

## 常用任务入口

| 要做的事 | 入口工具 | 详细文档 |
|---|---|---|
| 基于厂家产品手册构建独立器件库（`.PAN`/`.OND`/`.BTR` + `.bess.json`），支持 **PDF/文本混合规格书解析（`pvsyst-catalog extract`，可选 `[pdf]` `pypdf` 及扫描件 LLM 视觉接力）**、三级缺失字段主动追问、不静默填默认值、跨字段物理一致性校验与笔误纠错建议，以及一键同步至工作区 `ComposPV/` | `pvsyst-catalog` CLI（`extract` / `audit` / `build` / `list` / `sync`） | [独立器件库说明](docs/workflows-guide.md#7-测试ci-验证与发版) |
| 基于器件库执行光伏/逆变器硬门禁自动选型，或零模板执行固定倾角、地面棚架/跟踪器（多朝向、3D 地块 / DXF / **KML·KMZ·GeoJSON 红线 `gis_name`**、**免 Key Open-Meteo `auto_dem` + 离线磁盘缓存**、MV/HV 变压器）及 **Stand-Alone 离网光储柴微网（`scope="stand_alone"`）**，支持仿真前 3D HTML 预览（`preview_html_name`）、**施工图级原生 AutoCAD R2000 `.DXF` 总平导出（`dxf_output_name`）、矢量 SVG/DXF 电气一次单线图（`sld_output_name`）、3D 电缆路由与 IEC 选径 BOM 以及可选 PVsyst 交直流线损闭环回填（`apply_cabling_feedback=true`）** | `pvsyst_suggest_sizing`（`catalog_selection`）、`pvsyst_prepare_design_project`、`pvsyst_simulate_design` | [单方案设计输入](docs/workflows-guide.md#1-单方案设计输入与全年流程) |
| 配置多级 MV/HV 变压器与 ISO 60228 集电线缆（内置 PVsyst 8.1.7 `PNomInvAC` 损耗基准、80%–200% 容量区间、≤1% 铁损 / ≤5% 铜损与 HV ≥ MV 电压校验）、原地跨朝向转换（固定/季节/棚架/单轴/双轴），或写入光谱修正、随机故障与原生 `TEcoEvaluation` PDF 财务页 | `pvsyst_configure_transformers`、`pvsyst_convert_orientation`、`pvsyst_update_variant_parameters` | [工具参考](docs/tool-reference.md) |
| 按电气参数筛选工作区/内置组件，或按规格书无模板合成自定义 `.PAN`（支持 `TOPCon`/`HJT`/`IBC`/`PERC` 技术 Gamma 锚点、AR 镀膜 IAM 预设或自定义 `IAMMode=UserProfile`、IEC 61853 200 W/m² 低辐照 `RSerie`/`Gamma` 校准与 `muGamma` 温度系数标定）/ `.OND`（单/三电压 + 温控降额与过载 `Flags` bit 18/19）/ 锂电 `.BTR`（`NCellSerie <= 48` 分块 + 自定义倍率/温度/循环曲线与 SOC/温限），全部支持通过 `advanced_physics` 传入 | `pvsyst_list_components`、`pvsyst_build_sourced_component`、`pvsyst_update_component` | [规格书组件构建](docs/workflows-guide.md#2-基于规格书引用创建自定义-pan--ond--btr-组件) |
| 拉取权威气象数据（`Open-Meteo ERA5`、`PVGIS v5.3 TMY`、`NASA POWER`）并支持单次调用一键制备 `.SIT`/`.MET`（`prepare=true`） | `pvsyst_resolve_location`、`pvsyst_acquire_weather`、`pvsyst_prepare_weather` | [气象文件制备](docs/workflows-guide.md#3-站点与标准逐时亚小时气象制备pvsyst_prepare_weather) |
| 单次 CLI 批量参数扫描（倾角、间距、反照率、积灰、限发、MPPT），支持**跨运行隔离 SHA-256 缓存（`use_cache=true`）**与**两阶段 RBF 代理模型粗筛 + Top-K 实机复核（`surrogate_top_k`）**，输出曲线数据与自动排序 | `pvsyst_run_batch_sweep` | [工具参考](docs/tool-reference.md) |
| 对仿真结果 CSV（及 `.VC0` 归因）执行物理损失链诊断与**正向证据结论可信度闸门**（`engineering_grade` 需已验证 `trust_tier`、非合成 `weather_source`、≥3 项诊断规则及 ≥8736h 全年证明，否则自动降级为 `preliminary_with_assumptions` / `blocked_diagnostic_only`），并支持有界 1 轮可逆 A/B 纠偏及克隆变体自动优化 | `pvsyst_diagnose_results`、`pvsyst_optimize_variant` | [工具参考](docs/tool-reference.md) |
| 按 TOU 电价派生 `PowerShift` 48 槽两充两放策略，并运行两阶段混合 PV+BESS 容量寻优（支持 AC 原生耦合 + Stage-2 PVsystCLI 实机校验、`coupling="analytical_dc_coupled"` 直流耦合削峰回收、**Rust 确定性动态规划 8760h 现货电价最优调度 `spot_dp` / `spot_rolling`（负电价零上网止逆与循环老化边际成本）**、器件库离散储能柜整数配容、8760 负荷与双轨台账） | `pvsyst_plan_tou_storage_schedule`、`pvsyst_optimize_bess_sizing`（`catalog_bess`、`spot_dp`、`spot_rolling`） | [工具参考](docs/tool-reference.md) |
| 评估固定/分时（TOU）/**8760h 及 15 分钟现货电价（`mode="spot"`）**/两部制需量电价、**多路收益叠加 `revenue_stacking`（容量电价/租赁、辅助服务功率与 SOC 预留带、固定 PPA / 双向 CfD / Floor-Collar 精确对冲与尾期现货衔接）**、25 年储能 SOH 衰减/分批补容与独立度电成本 LCOS（`bess_augmentation`）、可组合项目融资（增值税/所得税/贷款/DSCR/LLCR/股权 IRR）、Rust `rayon` 蒙特卡洛与龙卷风风险分析、敏感性、25 年现金流、LCOE、NPV、多根 IRR 与回收期 | `pvsyst_evaluate_economics` | [工具参考](docs/tool-reference.md) |
| 一站式运行端到端光伏/光储可研（组件合成 → 仿真/断点复用 → 诊断 → 光储寻优 → 经济性 → 中英双语 Plotly 交互报告 + 活公式 `.xlsx` 底稿含 `Bankable_DSCR` / `BESS_Augmentation_LCOS` / `Monte_Carlo_Risk` / `Spot_Revenue_Stacking` / **`Electrical_BOM_Cables`** 银行级伴随工作表 + **离线单文件 3D 地形阴影、8760h 热力图与现货储能调度 HTML 预览** + **DXF/SLD** ZIP 交付打包） | `pvsyst_run_feasibility_study`、`pvsyst_generate_report`、`pvsyst_export_engineering_delivery` | [工程修订与交付](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |
| 生成屋顶光伏与周边遮挡 3D 场景（支持显式坐标或工商业屋面一键自动排布 `auto_layout` + 自动编串）、原生导入并跑全年阴影仿真（`linear` 或 `module_layout`） | `pvsyst_run_house_task` | [住宅建模任务](docs/workflows-guide.md#4-住宅-3d-场景端到端任务pvsyst_run_house_task) |
| 准备逐时或亚小时（`5/10/15/30 min`）气象、配置家用电器/概率分布负荷或弱电网停电序列，并评估 AC 耦合光储方案 | `pvsyst_prepare_weather`、`pvsyst_create_native_load_variant`、`pvsyst_create_grid_storage_system` | [AC 光储评估](docs/workflows-guide.md#5-ac-耦合光储工程pvsyst_run_engineering_task--engineering-storage) |
| 在同一场地（地面 `ground_sheds`/`ground_tracker`/`ground_dome` 或工商业屋面 `roof_flush`/`roof_flat_tilted`/`roof_flat_dome`）与统一气象约束下，自动对比排布、限容淘汰并输出排名与 HTML/Excel 报告 | `pvsyst_compare_design_options` | [工具参考](docs/tool-reference.md) |
| 读取现有工程参数、执行存量电站改造（更换组件/逆变器、重配组串、DC/AC 线缆、MV/HV 变压器、双面/老化与基线 A/B 对比）或多方案结果横评 | `pvsyst_project_handoff`、`pvsyst_run_engineering_task`、`pvsyst_compare_engineering_scenarios` | [多方案对比](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |
| 可研简报核对与固定分块拼装（需 `expert` 组） | `pvsyst_review_engineering_brief`、`pvsyst_prepare_block_project` | [工程简报预审](docs/workflows-guide.md#6-多方案对比简报预审与工程交付打包) |

服务默认仅注册 **8 个默认核心组共 28 个高频工具**（经无损压缩与深层 `$defs` 渐进式披露后仅 ~41 KB / ~1.03 万 tokens，降幅 -89.5%，深层嵌套字段可通过 `pvsyst://schemas/index` 与 `pvsyst://schemas/{schema_name}` 按需读取，运行时仍保持 100% 完整 Pydantic 强校验）；`PVSYST_TOOL_GROUPS` 支持预设或显式组列表：设为 `core` 加载 12 个超精简旗舰入口（~21 KB），单独设置 `admin` 或 `expert` 只加载对应组，设置 `PVSYST_TOOL_GROUPS=all` 可加载全部 **76 个工具**（~87 KB）；若要保留默认组并追加 `expert`，请完整写成 `setup,projects,components,weather,storage,simulation,results,engineering,expert`。从 `v0.1.0` 升级的完整迁移说明见[工具参考中的升级小节](docs/tool-reference.md#upgrading-from-v010)。

## 安装与环境准备

环境要求：
- Windows 系统，Python 3.10+
- 已安装 `PVsystCLI.exe`（已在 8.0.6、8.1.6 rev49278 与 8.1.7 rev49382 验证）
- **100% 无头运行**，无需启动或点击桌面 GUI；如需直接读取 GeoTIFF（`.tif`）高程文件可安装 `pip install "pvsyst-cli-mcp[geo]"`，如需直接解析 PDF 规格书可安装 `pip install "pvsyst-cli-mcp[pdf]"`（纯文本/Markdown 规格书与 JSON/CSV XYZ 地形网格无需额外依赖）

### 从 PyPI 安装（推荐）

直接安装最新正式版：

```powershell
pip install pvsyst-cli-mcp
```

或配合 [`uv`](https://docs.astral.sh/uv/) 免安装运行：

```powershell
uvx --from pvsyst-cli-mcp pvsyst-mcp
```

### 从源码安装（本地开发）

在仓库根目录执行：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
$env:PVSYST_CLI = 'C:\Program Files\PVsyst8.1.7\PVsystCLI.exe'
$env:PVSYST_WORKSPACE = 'C:\path\to\PVsyst8.1_Data'
.\.venv\Scripts\python.exe -m pvsyst_auto
```

包依赖（MCP SDK 2.x、`pydantic` 2.x、交互图表库 `plotly`、Excel 活公式底稿库 `openpyxl` 3.x 与 Windows 时区库 `tzdata`）统一定义在 `pyproject.toml` 中。PyPI 发布的 **Windows x64**、**Linux x64（`manylinux`）** 与 **macOS Apple Silicon（`arm64`）** 预编译 `cp310-abi3` 轮子已内置 Rust 原生加速扩展（`pvsyst_auto._core_rs`），通过 `pip install pvsyst-cli-mcp` 或 `uvx` 安装**无需本地安装 Rust 工具链**。如从源码编译安装（`pip install -e .` / `pip install .`），需通过 `rustup` 安装稳定版 Rust 工具链供 `maturin` 构建；任意时刻可设置 `PVSYST_DISABLE_RUST=1` 强制切换至纯 Python 回退实现。

## 性能与原生 Rust 加速内核（`v0.16.0`–`v0.44.0`）

`v0.16.0`–`v0.44.0` 将不可变列式 SFI CSV 缓存（支持完整 5 分钟 10.5 万行年报缓存）、MCP 按需懒加载与可选原生 Rust（`PyO3` / `abi3-py310` / `rayon`）加速内核（`rust/pvsyst_core_rs/`）深度结合，与纯 Python 回退保持 `< 1e-9` 数值一致。`v0.17.0` 落地了 Rust Year-1 分时结算、多核并行蒙特卡洛与 `PVSYST_STATE_DIR` 隔离；`v0.18.0` 新增 Rust 直流耦合光储削峰回收、逆向级 `.PAN`/`.OND`/`.BTR` 物理校准（`advanced_physics`）、25 年储能补容/LCOS 与银行级活公式 Excel 伴随工作表；`v0.19.0` 新增零依赖 KML/KMZ/GeoJSON 红线与禁建区解析（`gis_name`）、免 Key Open-Meteo Auto-DEM 磁盘缓存与离线回退（`auto_dem`），以及双击即可离线打开的零服务器单文件 3D 地形阴影 + 8760h 热力图 HTML 预览（`preview_html_name` / `interactive_3d_name`）；`v0.20.0` 新增零 C 依赖纯安全 Rust 确定性动态规划 8760h 现货电价储能调度（`spot_dp` / `spot_rolling`）、多路收益叠加 `revenue_stacking`、直连现金流表的银行级 Excel 第 9 页及离线 HTML 现货/储能面板；`v0.21.0` 新增零依赖合标 AutoCAD R2000（`AC1015`）ASCII `.DXF` 施工总平图导出（`dxf_output_name`，10 规范工程图层 + 图框汇总表，无损往返且通过 `ezdxf` 零错审计）、3D 行间沟槽电缆路由与 IEC 60364/60228 自动选径电气 BOM（Excel 第 10 页 `电气BOM与电缆清册`）、可选 PVsyst 交直流线损闭环回填（`apply_cabling_feedback=True`）及矢量一次单线图 SLD（`sld_output_name`，支持 SVG 与 DXF）；`v0.22.0` 新增混合 PDF/文本规格书解析（`pvsyst-catalog extract` 与 `pvsyst_build_sourced_component` 的 `datasheet_text`/`datasheet_name`，可选 `[pdf]` `pypdf` + 扫描件 LLM 视觉接力）、连续多段铰接 3D 地形跟随跟踪支架（`articulated_segments`、`max_joint_angle_deg`、`avoid_exceeding_slope`、NREL 横坡间距审计与防穿地净空校核）、跨运行隔离 SHA-256 批量扫描缓存（`use_cache=True`）+ 两阶段 RBF 代理粗筛（`surrogate_top_k`），以及零新增工具的 MCP App 交互式 3D/8760h 预览资源（`ui://pvsyst/preview/latest` 与 `ui://pvsyst/preview/{preview_name}`，SEP-1865）；`v0.23.0` 将 100 MW 级 3D 多边形排布、三段铰接 DEM 跟踪支架贴地、NREL 横坡审计与 3D 曼哈顿电缆路由全面下沉至 `rayon` 并行 Rust 内核（`layout3d.rs`，零新增 crate），并将离线单文件 3D HTML 预览升级为零 CDN 内联 WebGL2 GPU 实例化渲染引擎（万级方阵流畅交互，无缝回退 Canvas 2D）；`v0.24.0` 新增零新增 crate 的 Rust 流式解析内核（`PVObject`/`.VC0`/`.pvc` 状态机、`ASCII .DXF` 单遍解析与 `rayon` 并发 `ComposPV/` 器件库冷扫描）与纯 Rust 多起点阻尼 Levenberg–Marquardt IEC 61853 全矩阵单二极管物理拟合器（`advanced_physics={"iec61853_matrix": [...]}`）；`v0.25.0` 新增纯 Rust 3D SAH-BVH 光线投射阴影 + 8760h 物理预筛代理（`surrogate_mode="physics_bvh"`）及零 C 依赖多约束 8760h 联合储能优化器（`strategies=["multi_constraint" | "spot_demand_coupled"]`）；`v0.26.0` 将变体 `.VC0`/`.SHD` 实景 3D 障碍物与 DEM 地形三角网接入 `bvh_shadow.rs` 实现逐台 8760h SAH-BVH 阴影与容量均衡**阴影感知智能 MPPT/子阵分组**（`shade_aware_mppt=True` 自动写回原生多子阵 `.VC0`），并将 WebGL2 3D 预览升级为支持全年阴影热力图、12 色 MPPT 分组着色及日期+太阳时双滑块；`v0.27.0` 在 `roof_pack.rs` 中将复杂不规则屋顶/穹顶/地面多边形排布、`rayon` 并行多方位角与 `(u, v)` 网格偏移装机最大化寻优（`auto_optimize_azimuth=True`）、禁建区最大可用矩形求解以及零拷贝流式 AC1015 ASCII `.DXF` / PVsyst `.SHD` 导出全面下沉至 Rust；`v0.28.0` 新增零新增 crate 的 Rust **离线 DEM 360° 远景地平线射线步进**、`rayon` 并行 15 分钟 Erbs 散射分解与 Maximin/RBF 代理求解器（`weather_opt.rs`）、全库逆变器并行容配比选型（`sizing_excel.rs`）及纯 Rust OpenXML `<worksheet>` 流式 Excel 写入加速器（`_excel_fast.py`）；`v0.29.0` 新增零新增 crate 的 Rust **3D 多箱变中压集电分区与全线段避障 A-Star 路由**（`mv_grading.rs`）与 **3D 逐排三点横坡场平土方/桩基双模式对比**；`v0.30.0` 新增零新增 crate 的 Rust **3D 分段地面阴影双面视图因子辐照引擎**（`compute_bifacial_view_factor_3d_rs`）与 **3 旁路二极管（整片/半片 2×3）组串电气失配及 MPPT/MLPE 对比引擎**（`simulate_string_electrical_mismatch_rs`）；`v0.31.0` 新增零新增 crate 的 Rust **10.5 万行零拷贝气象 CSV 质检与 Shewchuk 精确求和引擎**（`weather_qa.rs`）、**多表可融资 Excel OpenXML 流式注入**（`inject_fast_sheets_into_xlsx` 与第 12 页 `逐时运行数据`）及 **CAD `.DXF` 断线闭环缝合 + WebGL2 GPU 实例缓冲预打包与 DEM 埋深剔除**（`scene_prep.rs`）；`v0.32.0` 新增零新增 crate 的 Rust **8,760h IEC 60287 动态热载流/压升与 25 年 TCO 经济选径潮流引擎**（`optimize_cable_tco_8760_rs` 接入 `electrical_bom.py`）与 **DEM 坡度约束场内检修路网/回车场/围栏与布尔扣减土木引擎**（`plan_site_roads_and_fence_rs` 接入 `PV_ROADS`/`PV_FENCE` DXF 与 WebGL2 3D 预览）；`v0.33.0` 新增零新增 crate 的 Rust **PVsyst 级全太阳轨迹 2D 近阴影因子表（线性 + 3 旁路二极管电阴影 + 144 天空片漫反射/反射光视角因子）**（`compute_shading_factor_table_rs`）与毫秒级 **8,760h 双线性插值阴影评估引擎**（`evaluate_8760_from_shading_table_rs`）；`v0.34.0` 新增零新增 crate 的 Rust **多年可融资 TMY 合成引擎**（加权逐日 Finkelstein–Schafer CDF 匹配 + 实测 IAV/P50–P99 + 50 年 Gumbel 极值风压 + PVsyst 通用 TMY CSV 导出）与 **8,760h 追踪器避风滞回状态机 + Marion 倾角积雪滑落引擎**（`tmy_stow.rs`）；`v0.35.0` 新增零新增 crate 的 Rust **2D 多边形等距偏置**（含凹多边形局部塌陷布尔回退）、**精确多边形布尔交/差/并裁剪**与 **2D 空间网格并行全站 6 项施工总平（GA）碰撞与净距审计**（`geom_clash.rs`）；`v0.36.0` 新增零新增 crate 的 Rust **8,760h 辐射状中压集电潮流、并网点 SVG 无功补偿测算与 IEC 60909-0:2016 三相短路校核引擎**（`simulate_mv_loadflow_and_sc_rs`）以及 **DEM Priority-Flood 填洼 + D8 水文汇流、SCS-CN 暴雨径流、防洪排水沟布线与场内资产淹没/冲刷风险审计引擎**（`analyze_dem_hydrology_rs`）；`v0.37.0` 新增零新增 crate 的 Rust **全栈前期多目标帕累托寻优引擎**（`optimize_predesign_pareto_rs` / `pareto_opt.rs`：`rayon` 并行评估固定支架 / 带逆跟踪与避风滞回的平单轴 / 带行间遮挡的东西穹顶 + 25 年削峰前逐年 PV 衰减、逆变器与电网双削峰回收、BESS 衰减/补容恢复、分时与平价调度及精确多根 IRR/LCOE/NPV 帕累托前沿提取）；`v0.38.0` 将剩余纯 Python 3D 场景、CAD `.PVC`、禁建区多边形与矢量排布热路径全面下沉至 `rayon` 并行 Rust（`scene_geom.rs`：CCW 耳切三角剖分、AABB 剪枝 Sutherland-Hodgman 批量重叠与自交校验、共享模板零拷贝 `.PVC` 顶面严格凸包姿态提取、3D 方阵角点与 2D 凸包）；`v0.39.0` 新增零新增 crate 的 Rust **单二极管 STC MPP 与 PVsyst `Rp(G)` `(G, T)` 全矩阵求解**（接入 `energy/dc.py` 与 `components/single_diode.py`）、**IEC 60076-7:2018 变压器 5 分钟步内积分热老化与 Table 3 三约束过载裕度**（`_tx_thermal.py`）以及 **IEC 61724-1:2021 `rayon` 并行多逆变器 SCADA 质检、固定参考温 PR、去削峰积灰漂移与同侪 MAD 故障归因**（`_scada_diag.py` / `electrical_ops.rs`）；`v0.40.0` 新增零新增 crate 的 Rust **ASCE 7-22 结构风荷载分区与 Broms 岩土桩基深度/屈服弯矩审计引擎**（`civil_geotech.rs` / `_geotech_wind.py`），并完成 `v0.30.0`–`v0.40.0` 全量 Rust 引擎到 AC1015 DXF 图层（`PV_DRAINAGE` / `PV_CLASH` / `PV_WIND_ZONES`）、Rust OpenXML Excel 审计工作表（`_delivery_hooks.py`）与规范包命名空间的端到端接线。`v0.41.0` 在不新增默认 MCP 工具（维持 39 默认 / 76 总计）约束下将前期设计、施工总平、中压潮流与运维 Rust 引擎直连进核心 MCP 工具（`pvsyst_run_feasibility_study`、`pvsyst_diagnose_results`、`pvsyst_export_engineering_delivery`、`pvsyst_optimize_variant`）并接入变压器热合规红灯门控；`v0.42.0` 升级离线单文件 HTML5 / MCP App 交互预览（`ui://pvsyst/preview/...`），新增 3D/2D 场址审计叠加层（汇水防洪、GA 碰撞、ASCE 7-22 风压分区、路网围栏与空间网格 DEM 贴地）、交互式 Pareto 前沿散点页签（红灯门控时全链路同步抑制 JSON/MD/Excel/HTML）及 IEC 61724-1 SCADA 逆变器健康热力图 + IEC 60076-7 主变温升曲线页签；`v0.43.0` 在 Windows 实机 `PVsystCLI.exe 8.1.7` 上完成 4 大原型全年 8,760h 实测对标（完整单次实测报告与 SHA-256 证据清单见 [docs/calibration-benchmark.md](docs/calibration-benchmark.md) 与 [docs/calibration-benchmark.json](docs/calibration-benchmark.json)）并新增第 5 项全链路真实 stdio MCP 端到端回归（实测气象 Rust Pareto、MCP App 预览读取、IEC 60076-7 热诊断与审计交付打包）；`v0.44.0` 实施四档全量 MCP Schema 深度瘦身（无损剥离 `title`/`default: null`/折叠可空 `anyOf` + 深层 `$defs` 渐进式披露与按需 `pvsyst://schemas/index` / `pvsyst://schemas/{schema_name}` 资源 + 默认工具面精简至 28 核心工具并新增 12 工具 `core` 预设 + 嵌套字段描述收敛），默认 `tools/list` 体积由 `395 KB` 降至 **`41 KB`（-89.5%，~1.03 万 tokens）**、全量 76 工具由 `581 KB` 降至 **`87 KB`（-85.1%）**，且运行时 Pydantic 强校验零削弱。由 `python scripts/benchmark.py` 实测（Windows x64, Python 3.12）：

| 压测场景 | 基线（`v0.15.2` / 纯 Python） | Rust 混合（`v0.17.0`–`v0.44.0`） | 总提速 / 降幅 |
|---|---:|---:|---:|
| ASCE 7-22 风荷载分区与 Broms 岩土桩基审计（3,000 台方阵） | 18.76 ms（Py） | **2.87 ms**（`rayon`） | **6.5×** (-84.7%) |
| 单二极管 8,760h 矩阵 / SCADA 64 逆变器×8,760h / IEC 60076-7 主变热老化 | 781.4 / 237.2 / 1,944.3 ms（Py） | **32.9 / 11.4 / 230.3 ms**（`rayon`） | **23.8× / 20.8× / 8.4×** |
| 5,000 矩形×40 禁建区重叠 / 2,000 共享 `.PVC` 顶面提取 | 186.6 ms / 31.3 ms（Py） | **0.88 ms / 7.21 ms**（`rayon`） | **211.2× / 4.3×** |
| 前期光储多目标帕累托寻优（54 方案×25 年×8,760h / 432 方案网格） | 7,772.8 ms（Py） | **10.82 ms / 117.21 ms**（`rayon`） | **718.4×** (-99.9%) |
| 100 MW 中压潮流+短路（32 箱变×8,760h）/ 150×150 DEM 水文汇流 | 1,020.7 ms / 95.5 ms（Py） | **6.26 ms / 8.64 ms**（`rayon`） | **163.0× / 11.1×** |
| 3,000 台全站 6 项总平碰撞净距审计 / 100 次 2D 偏置+布尔裁剪 | 326.3 ms / 43.8 ms（Py） | **4.37 ms / 3.77 ms**（`rayon`） | **74.7× / 11.6×** |
| 多年可融资 TMY 合成（15 年 13.1 万行）/ 8,760h 避风滞回 + Marion 积雪 | 319.8 ms / 66.5 ms（Py） | **40.95 ms / 8.02 ms**（`rayon`） | **7.8× / 8.3×** |
| PVsyst 级 2D 近阴影因子表（30 台 11×19 + 264 天空/地面片 / 8,760h 查表） | 25,312.2 ms / 258.2 ms（Py） | **18.37 ms / 17.16 ms**（`rayon`） | **1,377.6× / 15.0×** |
| 8,760h IEC 60287 动态热载流与 25 年 TCO 经济选径（400 回路） | 50,186.9 ms（Python） | **104.02 ms**（`rayon`） | **482.5×** (-99.8%) |
| DEM 坡度约束场内检修路网 + 围栏土木规划（16 箱变 + 禁建区） | 242.54 ms（Python） | **16.86 ms**（`rayon`） | **14.4×** (-93.0%) |
| 3 旁路二极管 SAH-BVH 组串电气失配 + MPPT/MLPE 对比（30 台×720h） | 5,505.6 ms（Python） | **6.55 ms**（`rayon`） | **840.1×** (-99.9%) |
| 3D 双面分段地面阴影视图因子（24 方案 × 720h / 8760h） | 3,578.1 ms（Py 720h） | **33.31 ms / 306.7 ms**（`rayon`） | **107.4×** (-99.1%) |
| 5 分钟 10.5 万行气象 CSV 零拷贝质检（Shewchuk 精确求和 + 位图覆盖） | 1,617.3 ms（Python） | **83.06 ms**（Rust） | **19.5×** (-94.9%) |
| 多表可融资 Excel 3.5 万行逐时遥测 OpenXML 流式注入 | 1,585.7 ms（`openpyxl`） | **284.63 ms**（Rust） | **5.6×** (-82.1%) |
| CAD `.DXF` 2,000 组闭环缝合 / 万级台架 WebGL2 GPU 预打包 | 33.28 ms / 101.6 ms（Py） | **8.68 ms / 60.11 ms**（`rayon`） | **3.8× / 1.7×** |
| 3D TIN 逐排双模式场平土方与桩基 BOM（800 排 / 7,200 根桩，三点横坡积分） | 1,932.52 ms（Python） | **7.45 ms**（`rayon`） | **259.4×** (-99.6%) |
| 100 MW 多箱变中压分区 + 全线段避障 A* 路由（400 逆变器 / 32 箱变） | 41.67 ms（Python） | **5.01 ms**（`rayon`） | **8.3×** (-88.0%) |
| 全税务/贷款蒙特卡洛（5,000 次 × 20 年 + 龙卷风） | 16,872.2 ms（Python） | **10.87 ms**（`rayon`） | **1,552×** (-99.9%) |
| 实景 3D BVH 逐台阴影 + MPPT 聚类（100 台×720h / 500 台×8760h） | 24,127.6 ms（Py 100 台） | **15.79 ms / 979.4 ms**（`rayon`） | **1,527.7×** (-99.9%) |
| 复杂 L 形屋顶 99 组方位角/偏移自动寻优（2,640 块组件） | 19,844.9 ms（Python） | **47.19 ms**（`rayon`） | **420.5×** (-99.8%) |
| 全器件库 500 款逆变器容配比并行选型（5 MW） | 284.21 ms（Python） | **2.33 ms**（`rayon`） | **122.0×** (-99.2%) |
| 15 分钟 Erbs 辐射分解（35,040 行）/ OpenXML 28 万单元格 Excel | 46.9 ms / 2,525.4 ms（`openpyxl`） | **6.83 ms / 455.3 ms**（`rayon`） | **6.9× / 5.5×** |
| 多约束联合储能寻优（单月同口径 / 6 候选 8760h `rayon`） | 55,324.5 ms（Py 单月） | **172.5 ms / 2.85 s**（`rayon`） | **320.7× / ~1,399×** |
| 100 MW 三段铰接 DEM 跟踪支架贴地（4,728 段 + 5 点净空） | 16,794.6 ms（Python） | **49.72 ms**（`rayon`） | **337.8×** (-99.7%) |
| BESS Stage-1 36 方案寻优（15 分钟 / 35,040 行） | 16,115.0 ms（`v0.15.2`） | **66.4 ms** | **242×** (-99.6%) |
| 3D DEM 地形 Delaunay 三角剖分（500 点） | 263.5 ms（`v0.15.2`） | **1.55 ms** | **170×** (-99.4%) |
| 3D 地形插值采样（1,000 次查询） | 89.1 ms（`v0.15.2`） | **0.57 ms** | **156×** (-99.4%) |
| BESS Stage-1 36 方案寻优（小时级 / 8,760 行） | 4,418.6 ms（`v0.15.2`） | **43.3 ms** | **102×** (-99.0%) |
| `ComposPV/` 500 器件库并发冷扫描 | 2,602.8 ms（Python） | **50.43 ms**（`rayon`） | **51.6×** (-98.1%) |
| TOU + 两部制需量经济性结算（8,760h 冷 / 15m 热） | 599.7 ms（`v0.15.2`） | **14.25 ms / 25.3 ms** | **42.1×** (-97.6%) |
| 3D SAH-BVH 8760h 物理预演粗筛（36 候选，1.01 ms/候选） | 1,425.0 ms（Python） | **36.37 ms**（`rayon`） | **39.2×** (-97.4%) |
| IEC 61853 19 点单二极管 LM 联合拟合 | 1,193.6 ms（Python） | **36.74 ms**（`rayon`） | **32.5×** (-96.9%) |
| 100 MW 3D 曼哈顿电缆路由 + IEC BOM（3,264 条直流路径） | 3,628.3 ms（Python） | **164.91 ms**（`rayon`） | **22.0×** (-95.5%) |
| `.pvc` 固定支架朝向聚类（3,000 张） | 24,401.3 ms（`v0.15.2`） | **1,595 ms** | **15.3×** (-93.5%) |
| 100 MW 跟踪支架多边形排布（1,576 排 + 8 禁建区） | 196.95 ms（Python） | **14.95 ms**（`rayon`） | **13.2×** (-92.4%) |
| SFI CSV 解析（8,760 × 25 冷跑）/ 缓存内存 | 1,374 ms / 7.49 MB | **126 ms / 1.69 MB** | **10.9× / -77% 内存** |
| SFI CSV 5 分钟年报（105,120 × 25, 14.3 MB） | 13.85 s（未命中） | **1.23 s（命中缓存）** | **11.3×** |

## 接入 MCP 客户端

### 方式一：使用 `uvx` 零克隆直接启动（推荐）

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

### 方式二：通过 `pip` 或本地虚拟环境启动

如果已通过 `pip install pvsyst-cli-mcp` 安装（或在源码虚拟环境中安装），可直接把客户端启动命令指向 `pvsyst-mcp` 或虚拟环境的 `-m pvsyst_auto`（均不依赖工作目录）：

```json
{
  "mcpServers": {
    "pvsyst": {
      "command": "C:/path/to/pvsyst-cli-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "pvsyst_auto"],
      "env": {
        "PVSYST_CLI": "C:/Program Files/PVsyst8.1.7/PVsystCLI.exe",
        "PVSYST_WORKSPACE": "C:/path/to/PVsyst8.1_Data"
      }
    }
  }
}
```

仓库根目录保留了 `pvsyst_mcp_server.py` 兼容壳，老配置直接指向该脚本也能正常启动。改了环境变量或更新代码后记得重启 MCP 客户端。

连上后，服务端会向 MCP 客户端提供 `instructions`（内置方案/参数不全或出现 `defaulted_fields` / `recommended_web_queries` 时主动联网查原厂规格书指引）、6 个标准工作流 Prompt（`design_fixed_or_utility_pv`、`design_rooftop_3d_pv`、`design_pv_with_storage`、`diagnose_and_optimize_simulation`、`ci_bess_feasibility_study`、`optimize_bess_sizing`）和按需只读资源（`pvsyst://schemas/index`、`pvsyst://schemas/{schema_name}`、`pvsyst://guide/workflows`、`pvsyst://guide/variables`、`pvsyst://workspace/projects`、`pvsyst://workspace/components`、`pvsyst://workspace/results` 以及 MCP App `ui://pvsyst/preview/latest`）。建议先调用 `pvsyst_capabilities` 与 `pvsyst_license_info` 确认本机 CLI 能力与剩余许可配额（PVsyst 的 GUI 许可与 CLI 许可分开计数；激活/停用等写操作仍在 `admin` 组按需开启）。

### 按需调整暴露的工具组

未配置 `PVSYST_TOOL_GROUPS` 时，服务默认仅暴露 **28 个高频核心工具**（涵盖 `setup`、`projects`、`components`、`weather`、`storage`、`simulation`、`results`、`engineering` 八个默认组，线上精简 Schema 仅 ~41 KB），大幅减少 LLM 上下文占用。可通过 `env` 中的 `PVSYST_TOOL_GROUPS` 精确控制；显式列出的组会替换默认组：

- `"PVSYST_TOOL_GROUPS": "core"`：超精简预设，仅加载 12 个最高频旗舰入口（~21 KB）。
- `"PVSYST_TOOL_GROUPS": "all"`：加载全部 **76 个工具**（包含默认组及 `admin`、`expert`，精简后 ~87 KB）。
- `"PVSYST_TOOL_GROUPS": "setup,projects,components,weather,storage,simulation,results,engineering,expert"`：保留默认组并追加 `expert`，共 72 个工具。
- `"PVSYST_TOOL_GROUPS": "setup,engineering,results"`：只加载这三组的 12 个工具。

合法的组名（区分大小写）：`setup`、`projects`、`components`、`weather`、`storage`、`simulation`、`results`、`engineering`、`admin`、`expert`（或预设 `core` / `all`）。传了空项、重复项或拼错的组名会在启动时直接报错退出，免得静默漏挂工具。
- 可选环境变量 `"PVSYST_STATE_DIR": "C:/path/to/pvsyst-mcp-state"`：设置后将 `.mcp-component-index.json`、组件备份及变体备份隔离存储到工作区外按路径哈希命名的独立目录（不设时默认保持写入工作区内，完全向后兼容）。

## 状态字段说明

高层工作流工具在返回结果里用固定的状态字段区分“只做了预检”、“只生成了文件”和“真正跑完了 PVsyst 仿真”：

| 状态 / 标志 | 含义 |
|---|---|
| `ready` | `dry_run` 预检通过，没写盘也没调 PVsyst |
| `prepared` | 工程或输入文件已落盘，但还没跑仿真 |
| `stage=completed` 且 `native_consumption_verified=true` | PVsyst 已跑完仿真，且输出文件、全年时间轴和数值列检查通过 |
| `needs_review` | 流程跑通了，但带有需要人工过目的复核项（例如部分参数沿用了模板默认值、气象时间基准有提示、或未填全工程依据出处） |
| `blocked` / `failed` | 前置检查未过或仿真报错；现场工程与清单会保留在工作区，排查 `issues` 后换个新工程名重试即可，工具不会自动覆盖已有文件 |
| `confidence_tier`（`engineering_grade` / `preliminary_with_assumptions` / `blocked_diagnostic_only`） | 仿真后**结论可信度闸门**：综合电气/储能诊断、器件 `trust_tier` 与气象/负荷来源分级放行；含假设器件或模板数据时强制在报告顶部集中披露，命中红灯或未认证 Generic 回退时自动屏蔽 HTML、Excel 与可研摘要中的投资推荐与 IRR/NPV 主结论 |

## 目录结构

```text
src/pvsyst_auto/
├── api/          # MCP 服务注册、协议引导（Prompt/Resource）、严格参数校验、8 个工具组入口
├── catalog/      # 独立器件库模块（.PAN/.OND/.BTR + .bess.json）、三级缺失追问、物理校验纠错与 `pvsyst-catalog` CLI
├── workflows/    # 端到端业务流（统一设计、地面 3D、批处理扫描、自动优化、有界 A/B 闭环校验、住宅任务、Plotly HTML/Excel 报告、交付打包）
├── engineering/  # 器件库 PV/OND/BESS 自动选型、仿真后可信度闸门、容量预估、物理诊断、财务/TOU 经济性、交接与多方案对比
├── project/      # .PRJ/.VCx 解析、零模板合成器、pvBiFacial 双面模型、子阵电路树与朝向控制
├── components/   # .PAN/.OND/.BTR/.GEN 管理 + mtime 索引缓存、曲线编辑、规格书单二极管/Mode-1 无模板合成
├── scene/        # PVCollada (.pvc2) 3D 房屋、3D DEM 地形三角网贴合与有限 3D 地面排布及阴影构建
├── energy/       # MV/HV 变压器、逐时负荷、AC 耦合储能、光谱修正/停电故障、详细损失与并网限发
├── weather/      # Open-Meteo ERA5 / PVGIS v5.3 TMY / NASA POWER 下载、亚小时 CSV 与 .SIT/.MET 转换
├── native/       # PVsystCLI.exe 进程封装、私有桌面启动隔离、列式 CSV 缓存与免 GUI 原生写入器
├── _accel.py     # 可选 Rust `_core_rs` 原生加速加载器与纯 Python 透明回退（支持 `PVSYST_DISABLE_RUST=1`）
└── results.py    # 仿真结果 CSV 解析与逐时/亚小时指标汇总

rust/pvsyst_core_rs/  # 可选 PyO3/abi3/rayon Rust 加速内核（字节级 CSV 解析、多核并行 BESS 寻优、Year-1 TOU 结算、蒙特卡洛+龙卷风引擎、3D 地形三角网/采样与 PVC 聚类）
```

各子模块的详细职责与旧版扁平模块导入路径对照见[软件包结构](docs/architecture.md)，PVsyst 各功能点的支持情况见[功能入口地图](docs/native-entry-map.md)。

如果在 Python 脚本里直接调用底层 CLI 封装：

```python
from pvsyst_auto import PVsystCLI, PVsystError
```

## 开发与测试

集成测试和单元测试分别放在 `tests/integration/` 与 `tests/unit/` 下，需要连接本机真实 PVsyst 环境的端到端测试放在 `tests/e2e/` 与 `tests/integration/test_live_btr_and_pan_cli.py`（设置 `PVSYST_LIVE_TESTS=1` 开启）。具体分套件运行方式、CI 校验与发版步骤见[测试与发布说明](docs/workflows-guide.md#7-测试ci-验证与发版)。

## 许可证

[MIT](LICENSE)。
