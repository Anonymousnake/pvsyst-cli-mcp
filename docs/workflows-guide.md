# PVsyst 工程工作流与开发指南

本文档整合了单方案设计、规格书组件合成、气象制备、3D 住宅建模、AC 耦合光储、多方案对比、简报预审、工程交付以及测试发版的完整操作指南。完整工具列表见[工具参考](tool-reference.md)，底层支持边界见[功能入口地图](native-entry-map.md)。

---

可用 [network](physical-network.md) 求解分区、多朝向、非均匀 MPPT 和汇流箱接线。

[资料与接线指南](design-sources.md)涵盖 `design_sources` 证据、`wiring` 选型约束、已建固定阵列的显式 `capacity` 与 `subarrays` 组合，以及 CIS 适用范围。扫描页需提供定位摘录。

气象原件用 `design_sources.sources[].path="Meteo/weather.csv"`，仿真用 `weather.csv_name="weather.csv"`。核对到同一份工作区原件时，后者也可填写 `Meteo/weather.csv`。指定其他目录或不同文件不会按同名文件处理。

[空间建模、气象与受控对照](model-evidence.md)说明屋面分区回读、站方 CSV、交流损耗与按预算执行单因素试验的方法。

## 1. 单方案设计输入与全年流程

`pvsyst_simulate_design(spec, dry_run=True)` 是面向单方案设计（固定倾角、地面棚架/跟踪器/东西向双坡及离网系统）的最高层一站式入口。它把组件查找、零模板合成或模板筛选、串并联整数容量规划、天气下载/转换以及全年仿真打包在一个统一的 `spec` 里执行：`dry_run=True` 用于只读预检，确认无误后设 `dry_run=False` 执行写盘、全年仿真以及可选的 3D HTML 预览（`preview_html_name`）/ DXF / SLD 导出。

如需原生工程交付，在**原始请求**的 `spec.delivery_zip` 填入未使用的 `.zip` 文件名（不含路径）；预检后，将返回的 `design_digest` 复制到 `spec.expected_design_digest` 再执行。运行结束核对 `delivery.status`、`delivery.package_complete` 和 `delivery.artifact`，不要把仿真完成当作交付完成。

### `spec` 顶层字段

| 字段名 | 说明与要求 |
|---|---|
| `new_project` | 新生成的 `.PRJ` 工程文件名（连同派生的天气、清单和结果文件均不能与现有文件重名） |
| `year` | 仿真年份（整数 `1969..2068`），需与所选天气数据覆盖年份一致 |
| `target_dc_kw` | 目标直流装机容量（kWp，正数）。省略 `capacity.target_dc_kw` 时沿用顶层目标，两处同时提供时必须相等。 |
| `tilt` / `azimuth` | 固定倾角（`0..90°`）与方位角（`-180..180°`，`0°` 朝赤道，北半球朝南、南半球朝北，偏西为正，偏东为负） |
| `module` / `inverter` | 组件与逆变器标识：可传精确的 `{"manufacturer": "...", "model": "..."}` 或直接传工作区文件名 `{"file_name": "..."}` |
| `template_project` / `variant` | 可选；指定作为底板的模板工程与变体，不传则自动扫描工作区择优或使用内置标准种子 |
| `weather` | 气象数据模式：`existing`（已有 `.SIT`/`.MET`）、`synthetic_from_site`（基于已有 `.SIT` 原生合成逐时气象）、`csv`（本地标准逐时 CSV）、`open_meteo`（Open-Meteo ERA5）、`pvgis_tmy`（PVGIS v5.3 TMY）或 `nasa_power`（NASA POWER） |
| `capacity` / `electrical_design` | 未指定 `subarrays` 且采用严格模式时二选一。`capacity` 直接给电压/电流边界（可设 `allow_asymmetric_mppt=true` 对余数 MPPT 通道分群选型），`electrical_design` 给温度系数与极值推导；若设 `sizing_mode="auto_from_components"` 则**两者都必须省略**，由工具按组件参数自动推导（`ground_sheds`/`ground_tracker` 单朝向默认自动开启余数 MPPT 平衡分群） |
| `subarrays` | `fixed_unshaded_grid`、`ground_sheds`、`ground_tracker` 的 `strict` 模式可用。省略 `capacity` 与 `electrical_design`，可用 `auto_sizing` 声明温度、标准与温度系数。 |
| `input_provenance` | 可选的气象来源、设计低温依据和实际排布说明。声明仅供复核，不改写天气、容量、几何或事件。 |
| `losses` | 可选损失参数覆盖，支持 `LIDLoss`、`PMismMPP`、`ModuleQualityLoss`、主阵列 `UFactor` 与零模板老化 `ageing`（`simulation_year`、`annual_module_degradation_percent`、`imp_degrad_sharing_percent`） |
| `scope` | 可选场景范围：`fixed_unshaded_grid`（默认）、`ground_sheds`、`ground_tracker`、`ground_dome`（东西向双坡屋脊阵列）或 `stand_alone`（仅 `pvsyst_simulate_design`） |
| `ground_layout` | 地面电站布局配置（`ground_sheds`/`ground_tracker`/`ground_dome`）：支持 `model_mode="unlimited"\|"3d"`、多朝向无限棚架 `sub_orientations`、有限地块 `site_polygon`、`obstacles`、`base_slope_deg`、3D DEM `terrain`（棚架/东西向坡面/跟踪器均支持连续地形贴合与整串齐行），以及外部 CAD 直导 `pvc_name`（COLLADA 1.4.1 `.pvc`）或 `dxf_name` / `dxf_layers` / `dxf_unit_scale`（ASCII `.dxf`） |
| `bifacial` / `transformers` / `standalone` | 可选双面组件参数、MV/HV 多级变压器配置（含 PVsyst 8.1.7 原生容量与损耗预检）及离网光储柴 `standalone` 规格 |
| `report_pages` / `report_language` | 可选 PDF 报告页名列表与输出语言代码（仅支持 `"en"` 或 `"zh"`） |

调用示例：

```json
{
  "spec": {
    "new_project": "DESIGN.PRJ",
    "year": 2024,
    "target_dc_kw": 21.6,
    "tilt": 28,
    "azimuth": 0,
    "module": {"file_name": "ValidatedModule.PAN"},
    "inverter": {"file_name": "ValidatedInverter.OND"},
    "weather": {"mode": "existing", "sit_name": "SITE.SIT", "met_name": "SITE.MET"},
    "capacity": {
      "max_dc_ac_ratio": 1.3,
      "capacity_tolerance_pct": 5,
      "voltage_standard": "IEC",
      "cold_voc_v": 65,
      "hot_vmp_v": 38,
      "cold_vmp_v": 47,
      "module_max_operating_current_a": 16,
      "module_max_short_circuit_current_a": 18,
      "mppt_max_operating_current_a": 32,
      "mppt_max_short_circuit_current_a": 40,
      "design_min_temperature_c": -10,
      "design_min_operating_temperature_c": 20,
      "design_max_operating_temperature_c": 70,
      "design_basis": "Site extreme -10 C ambient, 20..70 C cell operating range."
    }
  },
  "dry_run": true
}
```

### 明确接线的固定阵列

已有接线图时可用 `purpose="as_built"` 锁定 `subarrays`。明确的固定面接线从设备和站点新建工程，无需提供模板。`strings_per_mppt` 表示同一子阵每路实际串数，总和须等于 `n_string_ch`。组内各路均匀分配。若同一物理逆变器的不同 MPPT 接线不同，按均匀组分成多个子阵，声明同一 `power_sharing_inverter_id` 与一致的物理标识，并验证设备确实支持功率共享。禁止把电表只覆盖的一串当成整机接线。已建电站不自动重排声明的串数。`monthly_albedo` 在此路径传 12 个月的反照率比值，精度 0.001。

以下示例要求工作区内已有对应 PAN、OND、SIT 和 MET。示例线长和设备曲线仍需项目复核。

```json
{
  "spec": {
    "purpose": "as_built", "new_project": "FourStrings.PRJ", "year": 2020,
    "scope": "fixed_unshaded_grid", "tilt": 35, "azimuth": 0, "target_dc_kw": 13.2,
    "module": {"file_name": "Module275.PAN"}, "inverter": {"file_name": "Dual15.OND"},
    "weather": {"mode": "existing", "sit_name": "Site.SIT", "met_name": "Site2020.MET"},
    "auto_sizing": {"voltage_standard": "UL", "min_ambient_c": -20, "min_operating_c": -15, "max_operating_c": 75},
    "subarrays": [{"label": "Array A", "n_mod_serie": 12, "n_string_ch": 4,
                   "inverter_id": "INV-1", "strings_per_mppt": [2, 2]}],
    "losses": {"dc_wiring": {"mode": "resistance", "by_subarray": [{"label": "Array A", "equivalent_mohm": 49.155}]}}
  },
  "dry_run": true
}
```

`equivalent_mohm` 是该子阵全部并联回路的等效毫欧值，最多三位小数。每个子阵应有唯一标签或原生编号。普通单阵模板可以传编号 `"1"`。明确电阻、`dc_wiring_loss_pct` 和 `apply_cabling_feedback=true` 互斥。报告显示的百分比有舍入，不用于覆盖电阻。`strings_per_mppt=[1, 3]` 会被拒绝，不能偷偷改成 `[2, 2]`。

预检后把返回的 `design_digest` 传入同一 `spec.expected_design_digest` 并设置 `dry_run=false`。设备、模板、已有天气、倾角、接线、损耗或设计规则版本发生变化时重新预检。固定阵列的 `design_evidence.saved_readback` 标识实际保存字段是否匹配。该项与逐时数据是否有效、各物理参数是否有独立对照分别记录。自动生成的固定面标签随角度同步，保留自定义注释。

如原生计算已完成而生成报告失败，`pvsyst_run_simulation` 返回 `status="report_failed"`，`simulation_status="completed"`，`report_status="failed"`，`csv` 指向已保留的文件。高阶设计整体返回 `failed`，同时给出 `stage="report"` 和 `preserved_csv`。显式禁用建窗时仅申请 CSV。完整年度指标在有逆变器输出列时增加 `inverter_energy_kwh`，普通摘要按测点给出已观测量、文件完整性与年度完整性。

### 组件检索、模板筛选、边界写法与六种气象模式

1. **组件匹配**：按大小写不敏感精确匹配查找 `manufacturer + model`（或 `file_name`）。工作区 `ComposPV` 散文件优先级高于 `DataRO` 内置库；同优先级目录出现多个同名同型号文件时需改用明确 `file_name`。
2. **模板排序与空工作区打底（Bootstrap）**：不传 `template_project` 时按“逆变器台数改动最少 → 参数修改步数最少 → 容量偏差最小 → 名称字典序”自动择优；对刚建好的空工作区（根目录名为 `PVsyst8.1_Data`），`dry_run=false` 会自动补齐 26 个标准子目录并从内置标准种子派生基础工程。
3. **两种容量边界写法**：
   - **直接传 `capacity`**：直接给出冷态 $V_{oc}$、冷/热态 $V_{mp}$、组件与单路 MPPT 最大工作/短路电流（IEC 62548 / NEC 690）。
   - **传 `electrical_design`**：温度系数必须写明单位和出处（不能拿 $\beta_{P\max}$ 冒充 $\beta_{Vmp}$）；整机 `IDCMax` 不能直接充当单路 MPPT 最大电流；用 $\alpha_{Isc}$ 推导最大电流必须同时给出 `max_irradiance_w_m2` 和 `rear_gain_factor`；温度须满足 `-100 ≤ 最低环境温度 ≤ 最低组件工作温度 ≤ 最高组件工作温度 ≤ 150 °C` 并附 `min_ambient_basis`。
4. **六种 `weather.mode`**：`existing`、`synthetic_from_site`（基于工作区已有 `.SIT` 由 PVsyst MeteoTables 原生合成逐时气象）、`csv`、`open_meteo`（取前后整点均值 `endpoint_mean` 并保留 `needs_review` 说明）、`pvgis_tmy`（仅非闰年）、`nasa_power`。三种在线模式支持传唯一 `location_id`，或显式传齐 `latitude`、`longitude`、`site_label`、`altitude` 与 `timezone_name`（二选一），按 `clock_mode` 对齐仿真时标，遇负夏令时或年内变化的标准偏移时拒绝猜测；`dry_run=true` 时在线模式返回 `status="ready_for_weather"` 与 `execution_preflight_complete=false`。

### 温度、来源与工程边界

并网设计的 `design_temperatures_c` 是容量校核使用的最低环境温度、最低和最高组件运行温度。新 PRJ 对应 `DesignTempMin`、`TempOperMin`、`TempOperMax`，写出后以 `project_temperatures_c` 再核对。此写入路径只接受整摄氏度，不作舍入或额外温度偏移。小数工况需先选取有依据的整度边界并重新计算电气包络。独立的 `TempOper` 参考值保持原样。源模板不改，未要求调整容量时保留其温度。

显式组串允许在 `auto_sizing` 指定 `min_ambient_c`、`min_operating_c`、`max_operating_c`，缺省值依次为 −10、0、65 °C。冷态 Voc 超过组件或逆变器额定上限会阻断。禁止以单年气象最低值放宽设计极温。`design_evidence.temperature_sources` 区分申报和默认，`temperature_basis` 可记录低温依据。

`input_provenance` 可按下例说明用等效双坡复现现场车棚的假设。气象来源可组合 `measured`、`inverse_transposition`、`reanalysis`、`gap_filled`、`synthetic`、`tmy`。这些标签只说明处理过程。只有倾面辐照时，需另行反演并核对朝向、时标及单位后再提供 GHI/DHI。

```json
{"input_provenance":{"weather_sources":["measured","gap_filled"],"geometry_basis":"equivalent","site_row_count":5,"site_plane_count":8,"notes":"模型按四排规则双坡计算。遮挡物位置尚未核对。"}}
```

查看 `design_evidence.modeled_geometry` 中的组件数、串数、双坡排数与坡面数。`row_count_delta_vs_site` 和 `plane_count_delta_vs_site` 按模型减现场计算。`unavailability` 回显实际配置的停机模式、时段数与小时数，随机停机不能证明已覆盖实际事件。`native_consumption_verified` 表示原生仿真输入上下文通过核对，气象一致性另查 `weather_comparison`。`ready_for_weather` 尚未完成执行预检，`pending_stage` 指明尚需下载、制备气象或创建种子。使用现有天气时也可能只剩 `template_seed`。


---

## 2. 基于规格书引用创建自定义 PAN / OND / BTR 组件

使用 `pvsyst_build_sourced_component` 可基于工作区模板覆盖（`template_name` 设值，继承底层参数记入 `.sources.json` 且状态为 `needs_review`）或零模板合成（`template_name` 省略）：
- **`.PAN`**：5 参数单二极管求解器（`RShunt`、`Rp_0`、`RSerie`、`Gamma`），自动写入双面标志位 `$00800000`；已有 `.PAN` 可通过 `pvsyst_update_component(..., refit_single_diode=True)` 重拟合。
- **`.OND`**：自动生成 Mode-1 8 点单电压 `ProfilPIO` 或三电压 `ProfilPIOV1..3`（`$1560` + `VNomEff`）。
- **`.BTR`**：零模板合成 `LFP` / `NMC` 锂电池，自动校核单电芯内阻 ESR（`<= 40 mV@I10`）与 `AlphaSOC` 约束；离网 `.GEN` 由 `pvsyst_simulate_design(scope="stand_alone")` 内联合成。

操作流程：`dry_run=true` 预览 `diff` / `inherited_fields` / `inherited_curves` / `provenance` → 审核无误后以 `dry_run=false` + `acknowledge_inherited_model=true` 正式写盘。

| 组件类型 | 字段名 | 允许单位与换算规则 |
|---|---|---|
| `PAN` | `PNom` / `ISC`, `Imp` / `Voc`, `Vmp` | `W`（原文 `Wp` 可用 `source_unit_text="Wp"`）/ `A` / `V` |
| `PAN` | `MuISC` | `mA/degC`、`mA/C`、`A_per_degC`、`pct_per_degC`（正值） |
| `PAN` | `muVocSpec` | `mV/degC`、`mV/C`、`V_per_degC`、`pct_per_degC`（**负值**） |
| `PAN` | `muPmpReq` | 仅 `pct_per_degC`（**负值**） |
| `PAN` | `BifacialityFactor`, `NCelS`, `NCelP` | `ratio`（`0..1`）或 `%`，与 `count`/`cells`/`strings` |
| `OND` | `PNomConv`, `PMaxOUT` / `VMppMin`, `VMPPMax`, `VAbsMax`, `VOutConv` / `IDCMax` / `NbMPPT`, `NbInputs`, `phases` / `EfficMax`, `EfficEuro` | `kW` / `V` / `A` / `count` / `%`（如 `97.8`） |
| `OND` 三电压曲线 | `VNomEff1/2/3`、`EfficMaxV1/2/3`、`EfficEuroV1/2/3` | 电压 `V`、效率 `%`。每组拆为三个键，如 `VNomEff1`、`VNomEff2`、`VNomEff3`。 |
| 通用商业字段（8.1.6） | `Width`, `Height`, `Depth`, `Weight` | `m` 或 `mm`（`mm` 自动 `/1000` 并记录 `unit_conversions`）、`kg` |

除温度系数 `muVocSpec`、`muPmpReq` 必须为**负值**外，其余电学/尺寸数值均须为正数（`EfficMax`/`EfficEuro` 在 `(0, 100]`），且强制校验 `Vmp < Voc`、`Imp < ISC`、`VMppMin < VMPPMax <= VAbsMax`、`PMaxOUT >= PNomConv`、`EfficEuro <= EfficMax`。`Manufacturer`/`Model`/`DataSource`/根 `Comment` 同步更新（非 ASCII 自动加 UTF-8 BOM）并保留原 `Remarks`。官方参考：[PV modules basic data](https://www.pvsyst.com/help-pvsyst7/pvmodule_basicdata.htm)、[Determination of model parameters](https://www.pvsyst.com/help-pvsyst7/pvmodule_parameters.htm)。

| 零模板 OND 输入 | 原生 Converter 字段 | 使用边界 |
|---|---|---|
| `phases` | `MonoTri` | 1 为单相，3 为三相。省略时默认三相，须核对现场。 |
| `IDCMax` | `IDCMax` | 变换器直流限流。`IMaxDC` 不是建库输入键，总电流不能证明各 MPPT 的短路额定值。 |
| `VNomEff1`、`VNomEff2`、`VNomEff3` | `VNomEff` | 三个电压组成一个原生字段，不能直接提交原生字段名。 |

散件搜索无命中只说明查询范围内没有匹配。查看 `source_evidence` 或 `design_evidence.components` 来区分安装散件、同型号重构、系列代理、默认和未核实字段。安装散件仍需核对原厂出处。重构曲线和未核实的输入分配只能用于诊断与初筛。实际相数、MPPT 接线、汇流与每路限值应另查铭牌和接线图。

---

## 3. 站点与标准逐时/亚小时气象制备（`pvsyst_prepare_weather`）

`pvsyst_prepare_weather` 将 `Meteo` 下经 `pvsyst_inspect_weather_csv` 校验通过的标准 CSV（支持原生 `5/10/15/30/60 min` 步长）转换为 `.SIT` 与 `.MET`，并在 `Results` 下生成来源清单 JSON。如须联网下载，可先用 `pvsyst_acquire_weather(..., prepare=true)` 一键串联。

输入要求与校验规则：
- 仅含 `GHI`、`DHI`（`W/m²` 或 `MJ/m²`）与 `Tamb`（`deg.C`/`degC`），完整覆盖目标年份（`1969..2068`，含闰年 2 月 29 日）。
- 显式传入 `time_basis="local_standard_interval_start"` 与两位大写 ISO `country_code`。
- `dry_run=false` 拒绝覆盖同名文件，按序写出规范导入 CSV/月值 CSV、`create-site` 生成 `.SIT`（回读校验经纬度 `±0.0000501°`、海拔 `±0.500001 m`、月辐射 `±0.051 kWh/m²`、月均温 `±0.0051 °C`）、生成 `RefTime=LegalTime` 的 `.MEF` 并调用 `convert-meteo` 生成 `HLeg=True` 的 `.MET`，最后写入清单。
- 将清单文件名传给 `pvsyst_simulate_design` 的 `weather.weather_manifest_name`，仿真前自动重验哈希与时基，结束后自动比对 `GlobHor`/`DiffHor`/`T_Amb`（差值超 `0.1 W/m²` 或 `0.01 °C` 标 `needs_review`）。官方参考：[PVsyst standard format](https://www.pvsyst.com/help/meteo-database/import-meteo-data/pvsyst-standard-format.html)、[Custom meteo procedure](https://www.pvsyst.com/help/meteo-database/custom-meteo-files/procedure.html)、[Time shift](https://www.pvsyst.com/help/meteo-database/custom-meteo-files/time-shift.html)。

### 气象 CSV 和时标

下例展示文件开头。实际文件需要连续完整的一年，单位行的前四格留空。首行、标签和国家名称均有意义。`US` 可配 `US` 或 `United States`，`CN` 可配 `CN` 或 `China`，`AU` 可配 `AU` 或 `Australia`。其他国家代码仍需核对原生 SIT 的实际标签。

```text
#Weather data hourly data
#Site;Example
#Country;Australia
#Data Source;Station A
#Time step;Hour
#Latitude;-23.7
#Longitude;133.9
#Altitude;550
#Time Zone;9.5
Year;Month;Day;Hour;GHI;Tamb;DHI
;;;;W/m2;deg.C;W/m2
2024;1;1;0;0;24;0
2024;1;1;1;0;23;0
```

- CSV 采用当地标准时区间起点。澳洲 `TimeZone=9.5` 已通过原生逐时导入和仿真。在线小时数据遇半小时时区时按前后区间各 50% 的重叠量重分配，假定原区间内辐照均匀。四分之一小时时区使用 UTC 仿真钟，保留坐标。请核对 `simulation_utc_offset_hours`。
- `pvsyst_prepare_load_profile` 和原生停电计划目前要求整数 `utc_offset_hours`。不要把 `9.5` 四舍五入后与原气象混用。计量比较可单独声明 `UTC+09:30`。
- `conversion_status`、`met_declarations_status`、`native_met_load_status` 分别报告转换、文件声明和已知加载阻断。严重晴空错误返回 `blocked`，保留诊断与 `created_files`，重试须换新输出名。一般告警保留 `needs_review`。`weather_comparison.simulation_readback_status` 才反映实际仿真回读。`difference_details` 提供原值、单位、归一值、回读值、时刻和截断计数。源数据永不按仿真电量修正。

### 逆变器硬限额与业主结算

地面设计、屋顶任务及已有工程改版均可在 `spec` 中逐次声明以下两项。改版时按改后设备和有效条款重新提交，不能把原方案的容量沿用到更换设备的方案。示例仅说明输入格式：

```json
{
  "inverter_limit": {"max_active_kw": 800, "source": "供货保证表第 3 条，全站有功上限"},
  "owner_settlement": {
    "source": "交付点条款第 5 条",
    "loss_basis": "forward_squared",
    "loss_fraction": 0.01,
    "reference_kw": 800,
    "service_kw": 0.2
  }
}
```

对固定式纯光伏并网项目，在设计和每次修订时明确提交 `inverter_limit`，以 0.1 kW 为步长填写全站有功硬上限及出处。仿真前在逆变器端设置原生限值，并回读限值和功率控制设置。该模式关闭单列限发损耗（`LimGrSeparLoss=False`），否则并网点可能已限发而 `EOutInv` 仍超限。不可同时设置并网点注入上限，也不覆盖已有冲突控制。

`inverter_output_check` 逐时段比对打印的 `EOutInv`，保留原值、峰值和超限时刻。未明确提交硬上限时，受支持的单组等配、无共享、无过载电路可用原生回读台数乘以同型号厂家明确引用且相等的 `PMaxOUT` 与 `PNomConv`，仅作事后检查。并网批复、kVA 和额定值本身都不能代替硬上限。未检出小时超限不代表已验证瞬时行为或单机分配。

`owner_settlement_check` 仅用于纯光伏并网的算术核对。令 `P` 为一小时内从逆变器端有符号电量求得的平均 kW，`F = max(P, 0)`，损耗率为 `f`。`forward_linear` 扣 `f × F`；`forward_squared` 扣 `f × F² / reference_kw`；`signed_squared` 扣 `f × P² / reference_kw`，反向时也有损耗。平方模型必须明确基准功率。每小时从 `P` 扣去上述损耗和连续服务功率，保留负值；不从 `E_Grid` 重复扣减。原生并网端减算术对照为正表示原生值更高。

合同计价：在 `owner_settlement.tariff` 中填写 `account`、`year`、三字母 `currency` 和 12 个不重复的 `months`。每月给出 `month` 和 `rate_per_kwh`，或覆盖 0–24 时的 `periods`，或末档不限量的 `tiers`。也可在 `design_sources` 提供 `Invoice.txt` 和 `Bands.csv`，或在条款来源明确引用 `UserData/Invoice.txt` 与 `UserData/Bands.csv`。修订导出可传 `tariff` 或 `settlement_sources`。表格与条款冲突时先更正，不能用外置表格代替包内结算表。

只转交一个 ZIP 时，核对 `contractual_complete` 和 `priced_artifacts` 中逐时、月度、年度三个 CSV 的名称与 SHA-256。先加总未舍入金额，再分别按月和全年舍入到分（中点取偶），不累加已显示的月金额。`package_complete` 不代表合同齐备或业主已签收。

通过来源和时序复核后，原生交付包另附 `engineering/owner_settlement.csv`，月度及年度对照见 `engineering/handover_scope.json`。原生表不变。即使差额为零，也不表示 PVsyst 已实现合同条款；保留复核要求，不据此签收、选型、报价或施工。资料不完整时不生成确定的结算量。

### 计量对比

`pvsyst_build_sfi` 的 `all_common` 和并网设计的默认 SFI 会一起导出 `E_Grid`、`EOutInv`、`EArray`。交流并网表用 `grid_ac`，逆变器端用 `inverter_ac`，阵列直流端用 `array_dc`。缺列时重新导出，不能用另一测点替代。`pvsyst_read_results` 的计量模式与 `compare_to`、`compare_folder`、自选 `columns` 互斥。

```json
{
  "csv_name": "Plant_annual_2015.csv",
  "meter_comparison": {
    "folder": "UserHourly", "csv_name": "inverter_minutes.csv",
    "boundary": "inverter_ac", "timestamp_column": "timestamp",
    "value_column": "power_kw", "unit": "kW", "step_minutes": 1,
    "timezone": "UTC-05:00", "simulation_timezone": "UTC-05:00",
    "timestamp_label": "start", "missing_values": [-999],
    "quality_column": "status", "quality_min": 0
  }
}
```

电表 CSV 用 UTF-8，首行为列名，逗号或分号分隔，按 UTC 递增排列。时间戳可用 `2015-01-01T00:00` 或带偏移的 ISO 时间，也可指定 `timestamp_format`。`timestamp_label` 可选 `start` 或 `end`。按原始数据字典选择缺测码与质量规则，上例仅适用于该来源。有效负自耗和零出力均保留。夏令时重叠时刻须提供可区分的偏移。相同重复样本只计一次，冲突、缺口或无效样本使对应比较区间失效。

默认 `simulation_step_minutes=60`，`interval_minutes=60`。双方步长必须整除比较区间，比较区间必须整除一小时。功率按区间均值积分，电量按区间合计。查看 `meter_comparison.paired_intervals`、`coverage_fraction`、`paired_gaps` 和 `meter.excluded_samples_by_reason`。`metrics.bias_kwh` 是每个配对区间的平均仿真减实测，`mae_kwh` 和 `rmse_kwh` 单位也是 kWh。若 `status="no_complete_pairs"`，指标为空。报告误差时需同时给出计量点与有效覆盖率。

只比较配对时段时不需要声明现场验证条件。若要评估现场误差，请在 `meter_comparison` 中另加以下字段，并按实际情况填写。例中电表覆盖全站逆变器交流输出，不是其中一台逆变器。支路数据需使用已核验覆盖范围的独立导出，不能按台数分摊全站电量。

```json
{
  "simulation_scope": {"kind": "project", "id": "Plant"},
  "meter_scope": {"kind": "project", "id": "Plant"},
  "field_evidence": {
    "meter_boundary": "inverter_ac", "weather_source": "measured", "weather_year": 2015,
    "outages": "included", "curtailment": "none"
  }
}
```

`outages` 和 `curtailment` 分别声明停机、限电时段的处理方式：`none` 表示没有此类事件，`included` 表示保留，`excluded` 需要实际的质量筛选记录，未核实则用 `unknown`。`field_validation` 返回有效覆盖率、逐月有符号偏差、nRMSE 及判定原因。偏差以实测为基准，正值表示仿真偏高。只有计量边界匹配、气象为同期实测、仿真覆盖完整自然年、每月有有效配对且缺口与事件处理可解释，才可得到 `assessed`。`descriptive_only` 仅描述配对样本；没有有效配对为 `not_assessed`。年度偏差为空时不能用配对样本偏差代替。上述状态不代表独立认证，账单结算结果也不能提升现场验证等级。

### MCP 客户端检查

收件复算：将原生交付 ZIP 放入 `Results`，先单独传 `replay_zip="Plant.zip"` 给 `pvsyst_run_simulation`，核对返回的项目、SFI 哈希、变量、步长和单位；再加新的 `csv_name="Check.csv"` 在隔离工作区复算。`matched` 允许 W/kW 换算；`exact_match` 要求所有列、单位和值一致。无 `EOutInv` 时不能判断逆变器是否超限。

只改倾角：在独立工作区打开交付工程，用 `pvsyst_run_engineering_task` 从 `Plant.PRJ` 的 `VC0` 新建 `Study.PRJ` 的 `VC1`，先 `dry_run=true`。沿用 `tilt_revision_inputs`，补齐功率、来源和目的；`changes.tilt=2` 配 `declarations.tilt_mode="per_slope_increment"`，按接线的 `NoOrient` 选择 `tilt_planes`。地面阵列核对原排距，屋面按编号提供 `roof_sections` 或明确的 `sensitivity_authorization`，不重填模板或接线。

仅在 `native_started=false` 且 `safe_to_correct=true` 时一次修正所有输入问题。待处理任务只按 `job_id` 查询；执行失败或状态不明时不要重跑。检查 `handover_scope.readiness`，遇到冲突即停止，证据或时间不足记为 `INCOMPLETE`。

`pvsyst_capabilities` 查询仿真命令用 `command="run-simulation"`。`pvsyst_run_simulation` 的日期用点分隔，例如 `start_date="2025.01.01"`、`end_date="2025.12.31"`。以下示例适用本次验证的 Python MCP SDK 2.2.0，`session` 已初始化，超时传数值秒。

```python
import json

async def check_design(session, spec):
    reply = await session.call_tool(
        "pvsyst_simulate_design", {"spec": spec, "dry_run": True},
        read_timeout_seconds=180.0,
    )
    text = "\n".join(item.text for item in reply.content if hasattr(item, "text"))
    if reply.is_error:
        raise RuntimeError(text)
    result = reply.structured_content or json.loads(text)
    if result.get("status") in {"blocked", "failed"} or result.get("error"):
        raise RuntimeError((result.get("stage"), result.get("issues"), result.get("error")))
    return result
```

检查 `warnings`、`pending_stage` 和 `execution_preflight_complete` 后再决定是否执行。正式返回 `needs_review` 时保留告警，不能据此给出已核验的工程结论。

---

## 4. 住宅 3D 场景端到端任务（`pvsyst_run_house_task`）

住宅任务和 `pvsyst_compare_design_options` 的屋顶候选都可通过 `spec.declarations` 提供工程依据。下例仅演示字段含义，实际项目请填写自己的来源和现场条件。

```json
{
  "declarations": {
    "equipment": "组件与逆变器选型表，第 3 版",
    "weather": "现场气象站 2024 年逐小时记录，按当地标准时整理",
    "site": "屋面测绘记录 A-02，女儿墙高 0.6 m"
  }
}
```

三项均为可选的非空文本。比选时各屋顶候选共用这份声明。未提供的依据保留在 `input_handoff.missing_items`，不会从设备文件、天气文件或软件默认值推断。声明单独保存在 `input_handoff.declarations`，不改写仿真输入，也不会消除遮挡等独立复核项。住宅任务可用 `verbose=true` 查看完整交接信息，屋顶比选可逐个查看 `Results/<工程名>_house_task.json`。续跑须保持原声明一致。

住宅任务指定 `spec.delivery_zip` 后，可在包内 `engineering/assumptions.json` 的 `assumptions_and_gaps.input_handoff` 核对声明、缺项和复核状态。请填写适合交付的来源描述。包内会隐去含本机绝对路径或网址的声明值。

`pvsyst_run_house_task(spec, dry_run=True, confirm=False, resume=False, retry_simulation=False)` 全程无桌面 GUI 自动化，串联工作工程克隆、`.pvc2` 生成（含屋顶网格与 `building`/`tree`/`wall`/`mesh` 四类 `obstacles`）、免头写入含 3D 阴影/组件布局的 `.VCx`，再调 `PVsystCLI.exe` 跑全年仿真并支持断点续跑；正式执行（`dry_run=False`）与断点续跑（`resume=True`）都必须同时传入 `confirm=True`（未确认时返回 `status="confirmation_required"`）。若需使用自定义规格书组件，请先用 `pvsyst_build_sourced_component` 生成 `.PAN`/`.OND`，再将其文件名传入 `pvsyst_run_house_task`。

新建住宅或工商业屋面交付也使用原始请求的 `spec.delivery_zip`。在 `spec.roof_evidence` 中注明屋面几何和障碍物的测绘来源，预检后以 `dry_run=False, confirm=True` 执行，并核对 `delivery` 回执；原生仿真不能替代现场测绘。

### 关键特性与边界

- **多屋面与坐标基准**：单/多固定朝向屋面均需符合 `anchor0` 约束（原生多朝向中朝向 1 使用 `FieldAzim=0` 作为参考系）；源 `.PRJ` 与 `.VCx` 必须引用同一对工作区 `.SIT`/`.MET`。
- **Module Layout 与显式 `string_layout`**：传入 `"shading_mode": "module_layout"` 启用原生组件布局与精细电气阴影（导出 `ShdElec`）。无 `string_layout` 时支持单朝向双表双串或分组多朝向每子阵 1 串 1 表（`PowerSharingInverterId >= 0`）；提供同级 `string_layout={tables:[{name,subarray_id,cells:[{row,col,global_string}]}]}`（`row`/`col` 1 基，`global_string=0` 草稿禁止直接导入）可支持 `1..64` 张表跨表/一表多串，且 `linear` 模式会在写入前拒绝带有 `string_layout` 的场景避免静默忽略。
- **CSV-only 输出（`report_pdf=False`）**：严格布尔可选参数；复用纯 CSV 单出口（不传 `-rpf:`），不产 PDF 也不列 PDF 守卫，阴影重算仍在私有非交互桌面允许建窗（若同时设置 `allow_window_creation=false` 会在预检拦截）。损失图 PDF 渲染仍依赖 CLI 创建窗口权限。
- **屋顶一键自动排布（`auto_layout`）**：工商业或平/斜屋面无需手工逐行算 `tables`/`origin_m`/`string_layout`，传顶层 `auto_layout={"mode": "roof_flush"|"roof_flat_tilted"|"roof_flat_dome", "roof": {"length_m": 30, "width_m": 20, "eave_height_m": 6.0, "parapet_height_m": 0.6} | {"roof_polygon": ...} | {"dxf_name": ...} | {"roof_mesh": ...}, "tilt_deg": 15.0, "row_spacing_m": 0.02}` 与顶层 `obstacles=[...]`（或结合已有 `house.meshes`）即可自动避让女儿墙与天窗/空调外机、整串对齐裁剪并派生 1 基 `string_layout`（不改变现有 `house`+`layout` 显式路径）。
- **阶段与续跑**：产物统一使用 `<stem>_house` 前缀，阶段依次为 `initialized` → `project_created` → `scene_created` → `prepared` → `native_saved`（`stored_geometry_verified` 为 `true`；仅 `shading_mode="module_layout"` 时 `stored_module_layout_verified` 为 `true`，`linear` 模式下保持 `false`；此时 `native_consumption_verified` 仍为 `false`）→ `simulated` → `completed`。支持 `resume=true, confirm=true` 断点续跑、`native_save_reconciliation` 保护未登记变体以及 `resume=true, confirm=true, retry_simulation=true` 递增 `_run02` 重试仿真。

---

## 5. AC 耦合光储工程（`pvsyst_run_engineering_task` & `engineering-storage`）

`pvsyst_run_engineering_task` 支持固定平面、无限跟踪（`UnlimTracking`）以及集中式 AC 耦合光储工程的隔离修订与全年仿真（在 `spec` 中传 `changes.storage` 和 `load_manifest_name`；`changes: {"storage": {}}` 可生成基线对照清单）：

- **负荷与光储前提**：源 `.PRJ`/`.VCx` 须引用同一对 `.SIT`/`.MET`，站点标准时偏移须与 `load_manifest_name` 一致；`WeakGrid` 策略必须同时提供覆盖全年的 `availability` 宣言。注意 PVsyst 仿真直接消费 `pvLoad` 内嵌的 `Energy/MJ` base62 缓存——仅修改外部 CSV 或 `HourlyFile` 仍会继续沿用旧负荷，改完 CSV 须重跑 `pvsyst_prepare_load_profile` 和 `pvsyst_create_native_load_variant`。同时 PVsyst 8.1.7 中 `PowerShift` 仅使用可用光伏发电充电（含 `SpecChargPower` 模式，不支持电网充电）。
- **能量平衡与字段核对**：使用 `grid_storage` `.SFI` 预设导出 `E_User`、`EFrGrid`、`E_Grid`/`EToGrid`、`E_Miss`、`EUnused`、`CL_Over`、`EBatCh`、`EBatDis`、`SOC_Beg`/`SOC_End`/`SOC`；自动核对全年时间轴、`E_User` 与逐时负荷一致性、SOC 与 AC 充放电功率边界（含变流器效率损耗换算）及 AC 能量平衡，光储场景跳过标准纯光伏 PR 校核。在组合功率控制中，视在功率限发模式下 `PGridLim` 列头仍标为 `kW` 但实际为 kVA，且 `LimGrSeparLoss=True` 时 `E_Grid` 为扣减限发损失后的上网电量。

---

## 6. 多方案对比、简报预审与工程交付打包

### 多方案对比（`pvsyst_compare_engineering_scenarios`）

对 2~3 个已完成仿真做差值对比（候选 − 基准），输出 `<stem>.json`/`.csv`/`.md`：
- 基准方案 `declared_changes` 必须为空 `[]`；候选方案显式声明改动的分组或点路径（如 `"orientations"`、`"storage"`、`"subarrays.0.values.NModSerie"`），工具自动区分 `intended` 有意改动与 `unintended` 意外差异。
- 强烈建议绑定 `run_manifest_name`（`<stem>_engineering_<year>.json`），由 `load_engineering_run` 校验运行时快照与文件指纹防篡改；不传时 `historical_input_binding_verified=false` 且状态降为 `needs_review`。两方案均为逐时负荷时须确认内嵌 base62 快照与清单/源 CSV 一致才会把临时目录差异归入 `normalized_location_differences`。
- 逐时对比严格按时间戳对齐，功率列按固定步长积分为 `kWh`，保留缺测不补零，`EBatCh`/`EBatDis` 按直流侧原值读取、`SOC*`/`SolFrac` 不做积分并汇总 `soc_changes`。

### 简报只读预审（`pvsyst_review_engineering_brief`）

纯内存校验 `sources`（`<=50`）、`claims`（`<=500`）与可选 `blocks`（`<=100`）：
- 按 `field` 严格配对单位（例如 `module_count`/`modules_per_string`/`string_count`/`inverter_count`/`inverter_input_count`/`block_count` 传 `count` 正整数；`dc_capacity_kw`/`ac_capacity_kw` 传 `kW`，勿把视在功率 kVA 当有功 kW）。
- 仅对 `scope="project"` 无冲突条目汇总验算容量乘积、整串整除、分块累加、$P_{\max}$ 与 $V_{mp}\times I_{mp}$ 偏差及储能时长比；有硬冲突或缺失关键项时返回 `blocked`，否则返回 `needs_review`。

### 工程修订与 ZIP 交付（`pvsyst_export_engineering_delivery`）

1. `pvsyst_project_handoff(project, variant, declarations?)` 只读导出保存态与缺失项。

固定支架改倾角时，`changes.tilt` 默认是绝对角度。逐坡增加 2° 应传 `changes={"tilt": 2}` 和 `declarations={"tilt_mode": "per_slope_increment"}`；各坡方位角保持不变。地面排架按原生排距和斜面宽度核查，不填屋面断面。多坡屋面须用 `declarations.roof_sections` 按原生 `NoOrient` 编号（字符串键）逐坡提供断面，不能共用一个断面。资料不全时，仅在有明确 `sensitivity_authorization` 的情况下做独立灵敏度分析，不据此批准施工、报价或推荐方案。

2. `pvsyst_run_engineering_task(..., dry_run=True/False)` 克隆并运行修订（支持既有电站的 `.PAN`/`.OND` 替换、重配组串/MPPT、DC/AC 线缆、MV/HV 变压器、双面/老化改型、`scene_conflict_policy` 及 `compare_with_baseline` 基线 A/B 对比；`nominal_dc_power_kw` 须显式声明；失败时保留现场，先核实执行状态，不要自动重试）。
新建项目的 `spec.delivery_zip` 提供 `manifest.json` 和原生文件（PRJ/VCi、SIT/MET、CSV），不含 `replay.json`；按清单在 PVsyst 中打开工程。

3. 仅对已完成的 `pvsyst_run_engineering_task` 修订，使用其清单调用 `pvsyst_export_engineering_delivery(manifest_name=..., output_name=..., dry_run=True)`，核对后再以 `dry_run=False` 打包。默认方式保留历史文件原字节和 `replay.json`，供 `python -m pvsyst_auto.replay` 使用。若气象来源是必须改写的绝对路径，默认方式会停止，不会自动换成交付副本。此工具不用于补打新建地面或屋面项目的交付包。
4. 收件人只需在 PVsyst 打开工程时，预检和正式导出均指定 `native_handover=True`。仅适用于单个固定并网工程修订，要求已核实的本地设备、站点、气象、输出定义、全年逐时结果和原生报告。不能附带比较、审计或额外附件，也不适用于屋面任务修订。预检为 `ready` 后再导出，成功为 `created`；`blocked` 时按缺项补齐，不要手改原工程。只在包内副本中把核实过的气象绝对来源改成文件名。按 `SHA256SUMS` 校验文件，按 `manifest.json` 打开指定变体。此包没有 `replay.json`。

单个固定地面、常规屋面新建包和上述原生修订包中，`package_complete` 只表示原生必需文件齐全。核对回执 `handover_scope` 和包内 `engineering/handover_scope.json`，按清单另交有授权的气象原件、端接图和未完成的校核。`owner_acceptance=not_assessed` 表示未判断业主是否验收；`needs_review` 仍须复核。全年逐时结果具备两个电量边界且绑定、单位、时标一致时，`engineering/monthly_ac.csv` 列出每月和全年的逆变器端电量、带符号净注入与差额（kWh）。保留夜间输入，差额不能直接认作线损。附表不是原生 PDF 的一部分。

- **多方案对比 & Live Excel 财务底稿**：`pvsyst_compare_design_options` 同步支持地面与工商业屋面（`roof_flush`/`roof_flat_tilted`/`roof_flat_dome`）架构对比；`pvsyst_generate_report(..., excel_output_name=...)` 可额外生成兼容 Excel 2016+/WPS 的 5 工作表活公式 `.xlsx` 底稿（`Assumptions`/`Cashflow`/`Monthly_Energy`/`Scenario_Compare`/`Sensitivity`），单独生成的 HTML / Excel 是经济性报告，不是原生工程交付包；如另有已完成的工程修订，可通过导出器的 `excel_name` 校验并附带该底稿。
- **阶段与打包细节**：`pvsyst_compare_design_options`（支持 `report.excel_output_name`）与 `pvsyst_optimize_bess_sizing`（`tou_peak_shaving` 两充两放+需量防倒升、8760 `hourly_csv` 负荷与 `pvsyst_native_pv_only` / `extended_grid_charge_delta` 双口径拆分）详见[工具参考](tool-reference.md)。

---

## 7. 测试、CI 验证与发版

- **工作区规格书组件合成与 PDF/文本提取**：`pvsyst_build_sourced_component` 直接内置 `components/datasheet_extract.py`（支持 `datasheet_text` 或工作区 `UserData` 下 `.pdf`/`.txt`/`.md` 文件，可选 `[pdf]` `pypdf` 依赖及扫描件 LLM 视觉接力），零模板合成 PVsyst 8.1.7 `.PAN`/`.OND`/`.BTR` 并自动生成 `Results/<name>.sources.json` 来源清单；离散储能柜选型读取 `ComposPV/Batteries/*.bess.json` 伴随规格文件。
- **器件库驱动选型与仿真后可信度闭环（v0.16 + v0.17）**：
  - **光伏/逆变器硬门禁自动选型**（`pvsyst_suggest_sizing(..., catalog_selection=...)` / `engineering/catalog_selection.py`）：强制从气象 8760 CSV 提取逐时最低温叠加安全裕度（或要求显式提供极端低温，缺失即阻断追问）；双面组件按 `1 + 0.15 * BF` 校核 MPPT `Idc_max`/`Isc_max`；多维评分返回 Top 3 候选及全部淘汰原因，无匹配时硬拦截输出结构化缺口规格（仅显式 `fallback_to_workspace_generic=True` 才允许带红警回退 Generic）。
  - **离散标准储能柜选型与双轨台账**（`pvsyst_optimize_bess_sizing(..., catalog_bess=...)` / `engineering/catalog_bess_selection.py`）：按整数台数匹配首年净交流可交付能量（同步披露第 10 年 / EOL 剩余容量，支持 `guarantee_eol_capacity=True` 按 EOL 反推台数），严格校验交直流耦合拓扑电压窗，并强制隔离 `pvsyst_native_pv_only` 与 `extended_grid_charge_delta` 双轨财务台账。
  - **仿真后红/黄灯体检、有界 1 轮 A/B 纠偏与可信度闸门**（`engineering/verification_gate.py`、`workflows/closed_loop_verify.py`，已接入 `pvsyst_diagnose_results`、`pvsyst_run_feasibility_study` 与 HTML/Excel 报告）：按 `engineering_grade` / `preliminary_with_assumptions` / `blocked_diagnostic_only` 三级放行；仅对 `IL_Vmax` / `IL_Imax` / `IL_Pmax` 触发最多 1 轮可逆 A/B 纠偏；命中红灯或未认证 Generic 回退时自动屏蔽推荐投资与 IRR/NPV 主结论。
  - 在 `run_closed_loop_verification` 的顶层结果和 `ab_comparison` 中，`active_variant` 表示当前诊断方案。旧字段 `recommended_variant` 是它的兼容别名，已弃用。投资推荐请读取 `investment_recommended_variant`。当 `recommendation_withheld=true` 时，该字段为 `null`，即使 A/B 诊断有所改善也不能据此建议投资。
- **分层套件（零依赖并行 + 变更感知）**：
  - **日常改代码（推荐，`<10s`）**：`python scripts/run_tests.py --changed`（自动按 `git diff` + 静态 AST 导入图只跑受影响测试与架构/Schema 护栏；也可传基线分支如 `--changed main`）。
  - **按切片快跑**：`python scripts/run_tests.py --suite <core|energy|weather|workflows|fast|mcp|integration> --workers auto`。
  - **合并/发版前全量离线（`<30s`）**：`python scripts/run_tests.py --suite all --workers auto --timings 10`（默认测试期跳过非持久化模块的 `os.fsync()`；需要强制真实落盘时加 `--real-fsync`）。
  - `tests/e2e/test_mcp_full_workflows_e2e.py`：需连接真实 Windows `PVsystCLI.exe`（`PVSYST_E2E_REAL_NATIVE=1 PVSYST_E2E_CLI=... python -m unittest tests/e2e/test_mcp_full_workflows_e2e.py -v`），自动从 `DataRO\PVsyst8.1_Data` 播种并快照恢复 `PVsyst.ini`/`PVsystCLI.ini`。
- **本地 Wheel 与 CI 校验**：
  ```sh
  python -m pip install build
  python -m build
  python -m pip install dist/pvsyst_cli_mcp-0.109.0-cp310-abi3-win_amd64.whl
  python scripts/ci_checks.py --workers auto --report dist/ci-report.json
  python scripts/run_tests.py --suite unit --exclude-ci-checks --workers auto --timings 10
  ```
- **CI/发布**：[Windows CI](../.github/workflows/ci.yml) 构建 Windows x64 `cp310-abi3` wheel 和源码包，在 Windows 上验证源码重建、Rust、Python 3.10 / 3.12 离线测试、短路径和真实 `pypdf`。只有 `main` 同一提交的最新推送检查全部通过后才能打标签。[发布流程](../.github/workflows/publish-pypi.yml) 核对提交、运行编号、重试次数和文件摘要后，直接发布这两个已验证的文件，不重新构建。
