# 损耗建模、组件接线和逐时物理核验

适用于 `pvsyst-cli-mcp` 0.68.0。先用 [工程资料](design-sources.md) 确定设备和容量，再按 [接线网络](physical-network.md) 确认每个子阵实际接入的串。以下设计片段合并到同一次 `pvsyst_simulate_design` 请求的 `spec` 中。先用 `dry_run=true` 核对 `design_facts.loss_decisions` 里的输入、假设、缺项和试验预算，执行时传回 `spec.expected_design_digest`。

## 从导线路径到子阵等效电阻

假设子阵 1 有四条相同的串，每条的单程线长为 30 m，电缆清册同时给出交流侧参数。下面会为基线设置损耗，并允许最多两次额外年度仿真。预检只给出计划。

```json
{
  "loss_model": {
    "reference": "Cable schedule C7 and rack drawing M2",
    "mounting": "open_rack",
    "soiling_pct": 0,
    "mismatch_pct": 1,
    "module_quality_pct": 0,
    "lid_pct": 0,
    "iam": "ashrae",
    "ashrae_b0": 0.05,
    "string_routes": [{
      "subarray_id": 1, "string_count": 4,
      "metal": "Copper", "section_mm2": 6, "conductor_c": 40,
      "one_way_enu_m": [[0,0,0],[3,4,0],[3,4,25]],
      "reference": "C7, circuits S1 through S4"
    }],
    "ac_cabling": {"length_m": 80, "metal": "Copper", "section": "ISO60228_50"},
    "alternatives": [{"parameter":"soiling_pct", "value":3, "basis":"Cleaning interval scenario"}],
    "budget": 2
  }
}
```

每组线路用 `one_way_m`、`loop_m`、`one_way_enu_m` 三者之一。三维点按东、北、上排列，单位为米，沿折线求和。单程按等长回路计算。正负线路不对称时直接给总回路长度 `loop_m`。组号按已解析子阵从 1 开始，每个子阵的路线串数之和必须与接线清册相符。已有 `losses.dc_wiring` 或 `dc_wiring_loss_pct` 时须先解决输入冲突。

按 `R = ρ₂₀ × (1 + α × (T − 20)) × L / A` 计算每串的回路电阻。铜和铝分别采用项目电气清单中 0.017241 和 0.028264 Ω·mm²/m 的电阻率，温度系数分别为 0.00393 和 0.00403 /°C。假设同一子阵的 N 条串电流相等，则 `R_eq = ΣRᵢ / N²`，按 0.001 mΩ 写入。上例为每串 185.961426 mΩ，等效 46.490 mΩ。公共馈线、不同支路电流和接头接触电阻需另行核定。直流截面范围为大于 0 至 10,000 mm²，导体温度为 −60 到 150 °C，回路上限 200 km。这些限制用于校验输入，不能证明线缆选型满足现场要求。

交流侧要求所有逆变器使用同一单程长度、材质和标准截面。材质用 `Copper` 或 `Aluminium`，长度大于 0 且不超过 100,000 m，步长 0.1 m。`ISO60228_` 后缀支持 10、16、25、35、50、70、95、120。预检与保存后均回读主阵材质、子阵长度和截面，仿真再检查 `EACOhmL` 和逐时交流收支。中高压线路和变压器沿用 `spec.transformers`。

## 工程依据和试验范围

| 输入 | 解释和限制 |
| --- | --- |
| `reference` | 必填的依据说明。图号和说明由调用方提供。文件摘录与修订绑定使用 `design_sources`。 |
| `mounting`、`u_factor` | 显式 U 值优先。未提供时按 `open_rack`、`semi_integrated`、`insulated_back` 分别估为 29、20、15 W/(m²·K)，风速项按零处理。显式 U 值大于 0 且不超过 100，最多一位小数。安装条件须复核。 |
| `soiling_pct` | 0 到 100 的百分数，可用全年常数或从一月起的 12 项，最多一位小数。 |
| `mismatch_pct`、`lid_pct`、`module_quality_pct` | 前两项输入范围 0 到 100%，组件质量允许 −20 到 20%，最多两位小数。还要通过原生参数预检。 |
| `iam` | `component` 使用组件模型。`ashrae` 要求 `ashrae_b0` 在 0 到 1 之间，步长 0.001。此入口不生成任意 IAM 曲线。 |
| `ground_albedo` | 仅适用于显式启用的双面模型，范围 0.001 到 1。独立于项目逐月反照率。 |
| `alternatives`、`budget` | 额外运行预算默认为 0，最大 4。每个显式方案须提供依据。仅按安装方式估算 U 时可自动提出通风对照，显式方案优先。不要同时配置两套试验。 |

同名显式损耗冲突会阻断。缺少依据的参数列在 `missing_evidence`。固定面设置 IAM 或低压交流线缆时需要可解析的接线。单变量试验要求同一套已制备的站点和天气文件，适用于单个新建并网项目。每次只更改一个变量，记录逐月和全年变化。热损建议参考 [PVsyst 热损耗说明](https://www.pvsyst.com/help/project-design/array-and-system-losses/array-thermal-losses/index.html)。这些情景无法替代实测校准或概率分析。

新建设计的物理假设与已有工程的修订字段不能互换。已有变体先用 `pvsyst_get_variant_parameters` 回读，再按[默认工具修订流程](tool-reference.md)在新项目中预检 `spec.changes.losses.UFactor`，授权执行后核对新值及源文件哈希。

## 屋面组件、串和障碍物

`pvsyst_run_house_task` 保留原有 `string_layout`。可为 `roof_evidence.string_routes` 添加实测串序。下例只演示一个恰有两块组件的串，实际请求需逐格列出该串全部组件。

```json
{
  "roof_evidence": {
    "string_routes": [{
      "global_string": 1, "reference": "Roof SLD, S1",
      "series_order": [{"table":"A","row":1,"col":1},{"table":"B","row":1,"col":1}],
      "series_links": [{"after_module":1,"via_enu_m":[[2,4,8]]}],
      "negative": {"terminal":"CB1-","terminal_enu_m":[0,2,6]},
      "positive": {"terminal":"CB1+","terminal_enu_m":[1,2,6]}
    }]
  }
}
```

串序由负到正，行列和 `after_module` 均从 1 开始。组件中心近似接线盒位置。缺少串序或端子坐标时，端部线长和总长保持空值。按表、行、列得到的参考顺序不代表实际极性。此处的几何估算不会直接写成直流损耗，确认回路、材质和截面后才能用于损耗建模。

任务清单中的 `/roof_evidence/module_mapping` 包含每块组件的场景坐标、子阵、串号、接触对象及跨表路线。`module_layout` 从保存的原生格子核对归属。线性遮挡只支持子阵汇总。组件参考平面与障碍三角网按 1 mm 容差检查，闭合网格还检查包含关系。不同高程可以有相同的平面投影。接触结果不证明施工净距或全年无阴影。

多朝向地面项目按分区核对电气数量与可用槽位。`scene_summary.geometry_basis` 中 `planned_3d_tables` 使用与 3D 写入相同的排布算法，`aggregate_per_orientation` 是无限排的朝向汇总。两者都需要结合变体回读复核。自动分配的非均匀 MPPT 组若没有明确朝向，请提供 `subarrays` 或 `network`。

## 既有原生 CSV 的独立核验

通过 `pvsyst_read_results` 读取同一工作区的小时或亚小时 SFI 输出。该模式与表计、普通列比较和 AC 核账分别调用。以下请求对照并网点 95 kW 限发。

```json
{
  "csv_name":"limited.csv",
  "physical_effects":{
    "effects":["grid_limit","soiling"], "grid_limit_point":"injection", "grid_limit_kw":95,
    "soiling_pct":3, "control_csv":"unlimited.csv",
    "control_basis":"Identical plant, weather, soiling and wiring with the grid limit disabled"
  }
}
```

限发对照须匹配时标、步长、`GlobHor`、`GlobInc`、`GlobEff` 和计量点。回跟对照检查相同天气和日间 `PhiAng`，允许入射辐照随角度变化。一次只能指定一个受控效应，控制文件必须独立，调用方仍需核实其余参数。主动损耗列可以单独提供响应证据。未观察到削减时，只有合格的不限发对照才能证明功率未达到限制。

并网限额不是设备铭牌。区分组件阵列直流 kWp、逆变器额定交流 kW 合计、最大交流输出和并网点允许注入的 kW。例：100 kW 逆变器组受 80 kW 注入上限约束，不能把装机改成 80 kW。`grid_limit_point="injection"` 应在并网点核对 `E_Grid`，不是把逆变器输出 `EOutInv` 直接与限额比较；自用和线路损耗可能改变两者之差。先按时步和单位换算区间平均功率，再与同条件不限发对照比较。没有触及上限不证明控制已生效；仅凭削顶、负净上网或电表质量码也无法认定限发。交付包哈希检查不是控制器回放或现场验收。

另可核验 `lv_cable`、`mv_cable`、`hv_cable`、`mv_transformer`、`hv_transformer`、`near_shading`、`electrical_shading`、`bifacial`、`tracking`、`backtracking`。`observed` 表示有原生响应，`no_excitation` 表示已禁用或没有可辨识的触发条件，`unobservable` 表示证据不足，`suspect` 表示需要复核。地平线条件不明时，缺少 `GlobHrz` 会限制近遮挡归因。缺列不补零，响应存在也不保证数值准确。

对已确认单朝向、单面、无储能的输出，可以在 `physical_effects` 中补充 `monofacial_nameplate_kw`。符合条件的新建工程会自动请求相应变量。`nameplate_check` 分别计算 `ΣEArrNom / ΣGlobEff` 和 `ΣEArrRef / ΣGlobInc`，用统一步长和单位换算成 kW。两者任一偏离铭牌超过 2% 就提示复核。2% 是本工具的工程筛查阈值，不能作为现场误差验收线。缺列、未知单位、不完整配对或检测到背面辐照时保留未核验状态。不能据此反推 PAN、修正发电量或认定原生软件存在故障。

`pvsyst_diagnose_results.generation_boundaries` 在高辐照时段按 `EArray`、`EOutInv`、`E_Avail` 和 `E_Grid` 分别统计非正样本、直流和交流交集、同时出现的损耗及部分负值。默认辐照门槛为 100 W/m²。非正样本按原单位小于或等于 0.000001 统计，并保留原始 CSV。负净上网可能包含厂用电，损耗并发也不能单独证明停机原因。
