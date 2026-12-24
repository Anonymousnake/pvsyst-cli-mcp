# 空间建模、气象与受控对照

以下示例适用于 0.68.0。材料、线阻、屋面串序和受控物理核验详见[损耗建模与逐时证据](physical-effects.md)。`spec` 示例片段需要合并到完整、已通过预检的输入中。先提交 `dry_run=true`，检查几何、设备、气象和接线，再带上返回的 `expected_design_digest` 执行。指纹按求解器版本生成，跨版本时需重新预检。

## 地面与屋顶

`pvsyst_simulate_design` 的 `design_evidence.modeled_geometry` 区分固定平面、无限排与有限三维。`saved_readback` 记录变体中实际保存的方向、接线与设备，`spatial_observations` 记录可导出的逐时列。跟踪项目请求 `PhiAng` 和 `PlTilt`。8.1.7 的实测导出缺少 `PlAzimt`，保存的轴向不能替代逐时平面方位。单项对照通过不能证明任意组合均已验证。

固定面显式组串和地面项目支持项目级 `monthly_albedo`，从一月开始提供 12 个 0 到 1 的值，最多三位小数。`bifacial.ground_albedo` 是独立的标量。给后者传数组会被拒绝。修改任一个参数后都要重新预检。已存储的数值与仿真可观测性分列。

```json
{
  "monthly_albedo": [0.31,0.29,0.26,0.24,0.22,0.20,0.20,0.21,0.22,0.24,0.27,0.30],
  "bifacial": {"enabled":true, "ground_albedo":0.25, "bifaciality_factor":0.75, "height_above_ground_m":0.8}
}
```

`pvsyst_run_house_task` 使用同一场景生成分区清单、原生遮挡和导出投影。提供 `roof_evidence` 可以记录屋面分区的可用位置、未用原因、障碍物覆盖、缺失资料与汇流箱边界。`soiling` 为常数或 12 个月的百分比，精度 0.1 个百分点。以下假设屋面名为 `South` 且安装 96 块。

```json
{
  "soiling": 1.0,
  "roof_evidence": {
    "geometry_basis":"equivalent", "geometry_level":"equivalent_rows",
    "sources":[{"subject":"roof_geometry","basis":"equivalent","reference":"Roof layout estimate, sheet 2"}],
    "zones":[{"roof_mesh":"South","available_positions":100,"unused_positions":[{"positions":4,"reason":"String alignment"}]}],
    "missing_geometry":["Tower height and equipment footprints"],
    "dc_combiners":{"reported_count":4,"common_dc_bus":true,"reference":"Single line, sheet 3"}
  }
}
```

`available_positions` 减去安装数量须等于未用原因数量之和。未提供位置库存时保持未知。已声明的汇流箱数量不会生成端子映射。包围盒用于筛查候选，组件参考平面与三角网的实际接触单独记录。`module_layout` 对照原生格子与组串，线性遮挡只核对子阵总量。等效排布不能声明为现场实测的完整三维模型。

## 站方气象 CSV

在默认工具 `pvsyst_simulate_design` 中，可将下例作为 `spec.weather`，并在 `spec.year` 指定数据年份。仅适用于逐小时、当地标准时间、区间起点标记的完整年份。示例中 `Time` 为 `2025-01-01 00:00` 这样的时间，逗号分隔各列。必须根据站方说明填写时区、单位和时间口径，不能仅凭表头推定。若另填经纬度或海拔，须与站点信息一致。

```json
{
  "mode":"csv", "csv_name":"station.csv", "country_code":"US",
  "time_basis":"local_standard_interval_start",
  "source_format":{
    "site":{"name":"Station","country":"United States","data_source":"Station log","latitude":35.05,"longitude":-106.54,"altitude_m":1600,"utc_offset_minutes":-420},
    "source_utc_offset_minutes":-420, "interval_label":"start", "delimiter":",",
    "timestamp_column":"Time", "timestamp_format":"%Y-%m-%d %H:%M",
    "columns":{"ghi":{"column":"Horizontal","unit":"W/m2"},"dhi":{"column":"Diffuse","unit":"W/m2"},"temperature":{"column":"AirTemp","unit":"degC"}}
  }
}
```

先用 `dry_run=true` 核查列映射。每行列数必须与表头一致，已映射的观测值必须是有效数字。未映射的列和仅留作来源记录的观测量会显示在警告中。若站方使用区间结束时刻、不同的固定时区或更短步长，请先用专家工具制备，再引用生成的清单，不要把结束时刻改称起点。

在专家工具组使用 `pvsyst_prepare_weather`。标准 CSV 的旧请求仍然有效。以下请求假设 `Meteo/station.csv` 有齐全的固定时区整年数据。站点采用当地标准时间，右端分列标签可用 1 至 24 时。也可用 `timestamp_column` 代替 `calendar`，并指定 `timestamp_format`。

```json
{
  "csv_name":"station.csv", "year":2020, "sit_name":"Station.SIT", "met_name":"Station_2020.MET",
  "country_code":"US", "step_minutes":60, "dry_run":true,
  "source_format":{
    "site":{"name":"Station","country":"United States","data_source":"Station log","latitude":35.05,"longitude":-106.54,"altitude_m":1600,"utc_offset_minutes":-420},
    "columns":{"ghi":{"column":"Horizontal","unit":"W/m2"},"dhi":{"column":"Diffuse","unit":"W/m2"},"temperature":{"column":"AirTemp","unit":"deg.C"}},
    "source_utc_offset_minutes":-420, "interval_label":"end",
    "calendar":{"year":"Year","month":"Month","day":"Day","hour":"HourEnding"},
    "quality":{"column":"WeatherValid","valid_values":["1"],"reason_column":"Reason"}
  }
}
```

缺少闰日时，可在 `source_format` 内加入 `feb29_csv_name`，只补当地 2 月 29 日缺失的区间。夏令时、重复映射、空白观测和未补齐的时间轴会被拒绝。原生导入只采用 GHI、DHI 和气温。DNI 与 POA 可登记为独立字段，不能替代水平辐照。原值、规范化输入、导入值与质量标记分开保留。质量标记不会自动删掉对照时段。正式制备后，使用 `weather.mode="existing"` 及 `weather_manifest_name` 绑定同一站点、气象和来源清单。

## 损耗和测点

`loss_baseline_disclosure` 列出热损、积灰、失配、组件质量、IAM、老化、直流电阻、交流线缆和变压器的依据及适用范围。`pvsyst_run_engineering_task` 的 `changes.ac_cabling` 同步设置电路节点和子阵的长度与截面编号。早期版本创建的项目如果在声明线缆后仍出现全零低压损耗，请用原始长度、材质与截面另存新变体，再检查 `EACOhmL`。

```json
{"csv_name":"annual.csv", "ac_balance_losses":["EACOhmL","EMVOhmL","EMVTrfL"]}
```

把该请求交给 `pvsyst_read_results`。只在已知单纯并网、下游损耗项明确时使用。无下游损耗时传 `[]`。每小时按原生打印的每一项末位半个增量之和核对 `EOutInv − E_Grid − 损耗`。漏列或未选择已导出的损耗列返回 `not_comparable`。全年为零的损耗单列，用户侧负荷、限发、储能或其他未建入的能量流需要另查。保留负功率和有符号余差。

`meter_comparison` 可同时提交 `simulation_scope` 与 `meter_scope`，例如两者都为 `{"kind":"project","id":"F4"}`。两端项目 ID 必须一致。原生总量列不能直接与 `string`、`subarray` 或 `inverter` 局部表计配对，即使用户给两端填入同一个支路编号。仅可使用单独验证过的、覆盖该范围的独立项目导出。旧请求省略范围时报告 `unverified`。声明一致只证明用户给出了相同的标识。

## 有预算的灵敏度分析

在 `pvsyst_simulate_design.spec` 中显式加入以下字段。使用已制备的 SIT 和 MET。固定面须锁定 `subarrays` 或通过 `wiring` 得到唯一接线。试验依据由调用者提供，基线要显式给出对应标量。

```json
{
  "losses":{"UFactor":29,"soiling":0},
  "sensitivity":{"budget":2,"trials":[
    {"parameter":"u_factor","value":35,"basis":"Mounting ventilation range"},
    {"parameter":"soiling_pct","value":3,"basis":"Site dust survey"},
    {"parameter":"tilt","value":30,"basis":"Alternative racking angle"}
  ]}
}
```

`budget` 为 0 到 4 的整数，限制基线以外的年度试验。未指定 `sensitivity` 且 `loss_model.budget` 为零或省略时无额外仿真。只读预检不启动年度仿真。支持的变量还有双面模型的 `ground_albedo` 和跟踪模型的布尔 `backtracking`。单次最多列出 24 项。每个方案独立命名，按输入顺序使用预算。重复、超预算、缺少基线、预检失败和不可比的试验分别列出。工作区已有同名输出时不会覆盖。

结果中的 `resolve_first` 用于定位阻断，`priority` 按可比试验的绝对年并网变化排序。`monthly_grid_delta_kwh` 从一月起按试验减基线计算，`physical_changes` 记录同口径物理量。对照核对设备、站点、MET、接线、逐时天气与年度完整性。不要据此推算 P90。分区项目、随机停机、自动下载地形、模板项目和布线反馈须分开处理。

## 实机范围

Windows 上使用 PVsystCLI 8.1.7 rev. 49382。已对照规则固定排、单轴回跟、双面、东西向、三分区等效屋面、参照屋面新增障碍物、月反照率、单因素试验和低压／中压交流损耗。G 案例的三分区尺寸为假设。未覆盖任意屋面精确碰撞、未记录的实际端子、高压与复杂场景的所有组合。站点实测误差不会参与试验选型。
