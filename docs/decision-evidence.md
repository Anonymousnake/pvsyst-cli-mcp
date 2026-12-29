# 工程复核、续跑与财务口径

## 核对现场与仿真边界

并网方案查看 `design_evidence` 中的组件来源、现场声明、气象时标、排布差异和停机配置。`source_evidence` 或旧记录显示从规格书合成、从模板重构的器件，即使文件哈希匹配，也不能凭这份记录得到 `engineering_grade`。`weather_comparison` 记录源数据和原生输出的差异，不能把异常小时自动补零。按原始计量边界、时间窗与来源特定的质量规则进行[逐时对比](workflows-guide.md#计量对比)，留出未见过的时段评估预测精度。

`pvsyst_read_results` 的 `meter_comparison` 只按显式 `invalid_quality_values`、`quality_min`、`quality_max` 筛选，不默认把质量码 0 或有符号电量 0 当作无效。明确无效的质量码与空读数同时出现时，按质量原因计一次。核对 `meter.excluded_samples_by_reason`、真正缺时间戳的 `meter.missing_samples`、`paired_intervals` 和 `expected_intervals`。同一小时内多个子样本被剔除，只损失一个配对小时。8,760 个逐小时段中分别筛掉 163、48 个时，应剩 8,597、8,712 对，不补点、不改分母。

质量筛选能说明为何缺少配对，不能推断停机或限发。分别如实填写 `field_evidence.outages`、`curtailment`；声明 `excluded` 还须有窗口内实际筛选。未披露事件、同年实测气象不足、计量边界或物理范围未核对时仍仅供描述。空白且质量正常、格式错误、时间戳缺失或混合缺口不能一概归为质量剔除。核对 JSON 与报告的 `field_validation.status`、原因、覆盖率及各月配对数；有符号偏差按仿真减实测计算，描述性数值和合成算例都不是现场精度认证。

## 怎样读取推荐

先看 `verification_gate.allow_investment_conclusion` 与 `confidence_tier`。`blocked_diagnostic_only` 只供诊断。`preliminary_with_assumptions` 允许比较经济假设，不能据此宣称输入已经过工程核验。`engineering_grade` 仍需复核人确认资料来源与现场适用性。

储能结果保留 `best`、热力图和帕累托前沿，均来自初筛。最终选项读取 `recommendation.selected` 和 `recommendation.rank_by`，核对 `scope` 及 `unverified_labels`。原生 CLI 计算物理量，NPV、IRR、LCOE 和回收期由本项目依照财务及电价假设计算。历史字段 `pvsyst_exact` 的财务数字也按这一口径解释。

| 范围 | 可作出的判断 |
|---|---|
| `screening` | 尚未正式复核。可以挑选候选，数值来自快速模型。 |
| `full` | 已按当前指标比较全部符合条件的候选。可研会额外比较无储能基线。 |
| `verified_subset` | 结论只涵盖可比较的已复核方案。查看未验证列表和每项 `exclusion_reasons`。 |
| `withheld` | 当前证据不足，或诊断已阻断。保留明细，不给出最终推荐。 |

原生上网限发与用户侧购电需量是两个指标。网充增量、动态调度、不同容量或硬件、不同负荷及不完整的年度序列都可能令复核结果不可比。单看 `annual_schedule_equivalence_verified` 不足以判断方案可比性。

多架构比较遵守 `verify_top_k` 的预算。区间重叠但未复核所有相关方案时，`recommended_design.unresolved_overlap` 为真。核对 `cost_assumptions` 中的币种、地区、基准日期和确认人。内置价格仅供初筛，未填写的成本依据保留为空。`metric_sources` 逐项区分原生电量与后续计算。

## 授权方案的单一结论

显式提交 `spec.decision` 时，只读 `decision.verdict` 和 `decision.summary`。普通批扫、储能或财务工具的数值排名不代表这次决策。预览只冻结计划，不消耗启动次数；执行和交付流程见[迭代说明](iteration.md)。

先核对 `study.plan.request` 中的授权变更、允许联动的路径和锁定值，再对照各行的 `derived_changes`、`constraint_checks` 与原始凭据。注入点有功上限看 `E_Grid`，逆变器端看 `EOutInv`，不能相互替代。`screen.rank` 只决定提交顺序；即使初筛估计较低，也不能跳过可行方案或把估计填入原生结果。

| `status`（依优先级） | 怎样处理 |
|---|---|
| `withheld` | 授权、并网、历史绑定、必要价格或不确定度等证据不足或冲突，或无可行方案。先按 `reason_codes` 和 `required_evidence` 补证。 |
| `needs_verification` | 预览、缺少基线或仍有待验证方案。逐项核对 `pending_ids`，不可从成功子集中选优。 |
| `tie` | 与最高值之差不超过阈值的方案全部列在 `tied_ids`。需更窄的独立证据或另行批准目标，不按成本、名称或初筛名次破平。 |
| `recommended` | 全部相关方案已有结论，唯一领先或仅剩一个可行方案。只有此时 `selected_id` 有值，也可能是保留 `base`。这不是施工批准。 |

`margin` 是合格方案最优值与次优值之差，不足两项时为空。阈值为基准量乘以有出处的 `uncertainty_pct / 100`，在显示舍入前比较。明确批准的 0 只允许完全相等的并列。以基线 100,000 kWh、0.5% 为例，阈值为 500 kWh。100,500 与基线并列，100,501 则超出阈值；若有 100,800 和 100,400，两者并列，基线不会因接近 100,400 被连带纳入。

### 计量、报价和差额

- `net_grid_kwh` 比较原生净上网电量，基准量必须是正的基线净电量。`physical_only` 只说明电量优劣。没有可比报价时标为 `unpriced_pending_cost_evidence`，不是零成本。
- `incremental_npv` 比较相对于 `base` 的有符号净现值差，基线自身差额为 0。阈值使用同币种、另有 `scale_basis` 的正数 `npv_scale_amount`，不用可能为零或负数的基线净现值，也不套用电量误差带。
- `cost_evidence` 统一币种、期限、折现、衰减及递增假设。每项报价标明剩余总投资 `capex_total`、年度 `annual_opex` 及来源，不填增量或每千瓦单价。经济目标缺报价时停止；矛盾报价对两种目标都阻断。
- 按各方案实际直流容量和同一时轴的完整原生 CSV 结算。分时表必须恰好覆盖每天 0–23 时各一次。分别按对应费率结算正向售电和购电，不把净电量当毛售电量再扣一次夜间购电，也不以年汇总或默认电价代替缺失时段。
- `deltas` 均为本行减基线：净电量、总投资、首年净收益、净现值。基线电量为零时相对变化为空。与财务工具对账时按币种精度核对，勿用已四舍五入的两行显示值重新判定并列。

交付时 `decision.json`、`decision.md` 和 `decision.csv` 共用结论及摘要。候选按声明顺序列出，空白数值不是 0；`remaining_constraints` 为未通过检查的 JSON。启动次数含新基线、失败和重试，复用已核验凭据不新增启动。用完额度但已全部验证仍可作出判断；接收方复算次数另计。

## 来源证据

在可研、诊断或报告的 `provenance.run_manifest_name` 提供工作区 `Results` 内已经完成的工程运行清单文件名。接收方应核对清单所指向的工程、变体、CSV 及依赖文件。系统验证现存文件摘要、原生输出标识和实际子阵器件。只有声明、记录缺失、文件变化、内置器件无可核对来源、运行仍需复核等情况都会保留初筛等级或更严格的诊断结论。

- 器件沿用 `pvsyst_build_sourced_component` 产生的 `Results/<器件文件名>.sources.json`。摘要应匹配，引用应包括来源编号、资料位置和匹配记录，不应有未确认电气默认值。
- 实测气象和适用的原始负荷文件分别读取 `Results/<文件名含扩展名>.sources.json`。记录需包含文件字节的 `sha256`、`source_type`（`measured` 或 `measured_8760`）、`sourceID`、`locator`。只在有相应实测依据时记录。摘要验证说明文件匹配，资料本身的真实性仍由提供方和复核人确认。
- 可研基线上的器件证据不能代替新增电池的证据。检查点能复用的输出仍要接受本次诊断。

## 批扫、中断和续跑

全量扫描按实际提交的场景核对 ID、次数、可读取的参数回显及所需数值。正常乱序可接受。`results_complete=false` 时不可把成功子集解释为全量最优。原生警告随结果保留，显式错误退出排名。基线失败时不再以胜者替代基线。代理筛选只验证每次实际提交的子集。

后台轮询以工作进程持久化的完成记录为准。没有完成凭据时，即使看见 CSV 也返回 `unknown`。若进程已终止或只有旧版任务记录，请保留原件供检查，使用新名称重新执行。可研的 `ageing_years` 在新变体上同步扫描，全部年份和场景匹配后再用于财务计算。预览列出待创建的变体及老化参数，执行时按现有文件重新选择可用编号。

设计续跑会核对 CLI 构建、求解器版本、显式文件、原生引用、工作工程及输出摘要。无法确认依赖或 CLI 构建时按新请求执行，已有同名文件仍受覆盖保护。`force_rerun=true` 可跳过复用。新增输入格式时应把实际读取位置纳入核对范围。

## 计费与工程交付

`monthly_peaks[].demand_savings` 表示采用相应计费方式的节省，`potential_demand_savings` 是按需量的对照。容量不变且按容量计费时节省为零。`compare` 分别给基线与项目选择全年费用较低的计费方式。`meter_step_minutes` 是输入步长。需量窗口、计量点和电价版本须与实际合同逐项核对，逐时数据无法恢复小时内尖峰。

默认修订重播 ZIP 中的 `replay.json` 记录工程、变体、CLI 版本、依赖摘要、请求与保存变更、已记录的经济假设和基线差值。`source_artifacts_sha256` 用于检查包内来源文件的字节一致性，外部模型、负荷和气象须按清单自行准备。历史任务未记录的信息保留为空。按同一构建逐项做 A/B 仿真，核对改动的物理影响。`profile_scope=version_family` 只描述配置系列，`tracking_build_verified` 只适用于跟踪路径的已验证构建。

新建项目的 `spec.delivery_zip` 和修订的 `native_handover=True` 均是给 PVsyst 打开的原生包，不提供 `replay.json`。这两种包请按 `manifest.json` 和 `SHA256SUMS` 核对，不使用下述重播命令。文件齐全不等于业主签收或工程批准。

`calendar.load_profile_csv` 与原生逐时输出按实际时标对齐，投产月决定先结算哪个自然月。不要将全年自用收益按光伏月占比拆分，也不要把需量节省均摊到十二个月。核对 `bess_kwh=0` 的候选行而非 `best`，用 `verbose=true` 比较 `phase_breakdown`、`monthly_cashflow_schedule`、年度现金流和 NPV。例：上半年零价全额上网，下半年自用每度 1 元、余电零价，逐日正午发 10 kWh；若负荷只在上半年同刻出现，首年收益为 0，若只在非闰年下半年同刻出现，则为 1,840 元。

储能筛选按完整自然年从设定初始荷电状态调度，月内及月间连续。年中进入或退出储能电价、非一月投产、缺少共享负荷或 `compare` 需量/容量择优等无法核对的组合，含非零储能的候选集不排序，`recommendation.scope=withheld`、`selected=null`。此时零容量现金流可单独复核，不能据此推荐不装储能，也不能将未核实的增量收益当成零。筛选结果不等于原生验证。

## 逐月复算工商业电费

调用 `pvsyst_evaluate_economics` 时单独提供 `meter_settlement` 与 `tariff`。下面是一个合成费率示例。金额单位沿用合同，三个情景共用同一套费率。

```json
{
  "meter_settlement": {
    "meter_csv": "imports.csv",
    "meter_id": "M1",
    "tariff_version": "T1",
    "step_minutes": 15,
    "demand_window_minutes": 15,
    "cycle_start_day": 15,
    "bills_csv": "invoices.csv"
  },
  "tariff": {
    "mode": "tou",
    "import_tariff": 1,
    "tou_schedule": [{"name": "offpeak", "hours": [0], "import_rate": 0.5}],
    "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 10}
  }
}
```

把两份 UTF-8 逗号分隔文件放入工作区 `Results`。以下为电表文件的开头，实际调用须补齐每个周期的所有区间。每行给出同一受电点三个情景的交流侧平均购电功率，依次为无储能、仅光充、允许网充，均以正值或零表示。调用方负责提供相同负荷和发电条件下的测量或调度序列。系统无法仅凭购电功率判定电池的充电来源。

```csv
timestamp,meter_id,tariff_version,no_storage_kw,solar_charge_kw,grid_enabled_kw
2024-02-15T00:00:00,M1,T1,400,200,200
2024-02-15T00:15:00,M1,T1,200,200,300
```

如有售电，另加 `no_storage_export_kw`、`solar_charge_export_kw`、`grid_enabled_export_kw` 三列，同时给出适用的上网价格。未提供这三列时 `export_included=false`，结果只覆盖购电与基本电费。用当地标准时间的区间起点，不附时区。允许 5、10、15、30、60 分钟电表数据。需量默认按从午夜起连续、不重叠的 15、30 或 60 分钟窗口计算，电表步长必须整除窗口。不能用逐时输入估算 15 分钟尖峰。

可选账单每个周期一行，`scenario` 为实际执行的方案。左闭右开，起始日支持 1 至 31 日，短月用当月最后一天，下一月恢复约定日期。以同一模型口径填写净额 `total_charge`，把未建模的税费、补贴和违约金分开处理。以下示例假设该月余下各段功率均为 200 kW。

```csv
start,end_exclusive,meter_id,tariff_version,scenario,import_kwh,peak_kw,total_charge
2024-02-15,2024-03-15,M1,T1,no_storage,139250,400,140325
```

- 逐月查看 `monthly[].scenarios` 中的购电量、购电峰值、电量费、基本电费、上网收入和净额。`solar_charge_savings` 等于无储能减仅光充，`grid_incremental_savings` 等于仅光充减允许网充。负值表示增支。二者相加等于 `total_savings`。
- `capacity` 按固定合同容量计费。`compare` 要求 12 个连续完整周期，分别为每种情景选出全年费用较低的方式，仅作对照。核对实际账单时应按实际合同指定计费方式。基本电费的适用月份以周期起始月为准。分时电量费按每一段的实际日期计算。
- `bill_check` 为 `not_provided`、`matched` 或 `needs_review`。`bill.calculated_minus_bill` 按计算值减账单值，电量及峰值保留三位小数，费用分项四舍五入至分。对齐失败、重复、缺段、计量点或费率版本不一致时拒绝结算。输入摘要在 `input_sha256`。
- 本次使用合成数据核对了结算逻辑。真实电表、客户账单及适用合同尚待按项目核验。使用当地标准时间，未处理夏令时跳时、功率因数奖惩、阶梯电量和地方性附加费。

### 从同一计量点自动生成三个方案

0.62.0 起，可在 `meter_settlement` 内添加 `dispatch`。同一负荷与光伏序列分别计算无储能、仅光充、允许网充三个方案，输出 `scope=generated_ac_dispatch`。省略 `dispatch` 时仍接收三组外部模拟或计量数据。两种输入不可混用。

```json
{
  "meter_settlement": {
    "meter_csv": "load.csv", "meter_id": "DEMO01", "tariff_version": "example-2024",
    "step_minutes": 15, "demand_window_minutes": 15, "cycle_start_day": 31,
    "window_mode": "block",
    "dispatch": {
      "usable_kwh": 8, "power_kw": 8, "round_trip_efficiency": 0.9,
      "grid_charge_hours": [0], "discharge_hours": [7, 19],
      "max_grid_import_kw": 6, "discharge_target_kw": 0
    },
    "contract": {
      "minimum_demand_kw": 7, "contract_demand_kw": 7.5,
      "excess_rate_multiplier": 2, "fixed_monthly_fee": 10, "tax_pct": 10
    }
  },
  "tariff": {
    "mode": "tou", "import_tariff": 1, "feed_in_tariff": 0.25,
    "tou_schedule": [{"name": "offpeak", "hours": [0], "import_rate": 0.5}],
    "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 10}
  }
}
```

`Results/load.csv` 的表头和前两行如下。使用负荷侧用电功率，避免把已有光储作用后的净购电再次扣除光伏。每个账期需补齐全部区间。

```csv
timestamp,meter_id,tariff_version,load_kw,pv_kw
2024-01-31T00:00:00,DEMO01,example-2024,2,0
2024-01-31T00:15:00,DEMO01,example-2024,2,0
```

若使用真实 PVsyst 发电结果，去掉 `pv_kw` 列并在 `dispatch` 中指定 `pv_csv`，填写 `Results` 内的纯光伏 SFI CSV 文件名。读取有正负号的 `E_Grid`，负值代表辅机购电。要求时间戳和步长逐段一致，拒绝含 `E_User`、`EFrGrid`、`EBatCh` 或 `EBatDis` 的序列。不得把逐时结果复制四次用于 15 分钟需量测算。

**调度规则**

- 首段可用电量为零，跨账期连续结转。可用容量已扣除安全储备。充放电功率均受交流侧 `power_kw` 约束，单程效率为往返效率的平方根。优先直接供负荷，其余光伏优先入储，剩余上网。
- 允许网充的方案仅在指定本地小时用电网补能。`max_grid_import_kw` 限制充电引起的新增购电，现场负荷自身超限时不会截断负荷。放电小时仅补偿高于 `discharge_target_kw` 的用电，不将电池能量送回电网。禁止网充与放电小时重叠。该策略按给定时间表计算，未求解全局最优。
- `solar_to_battery_kwh`、`grid_to_battery_kwh` 与 `battery_to_load_kwh` 均为交流侧电量。期初库存加两种充电量，扣除放电量、损耗后得到期末库存。期末库存不计价，`disclosures` 提示未结清库存。`period_totals` 给出完整期间金额和增量。原生 CSV 仅提供光伏出力，电池调度和电费由项目计算。

**合同和对账**

- `rolling` 以电表步长移动完整的需量窗口，`block` 从账期起点划分固定窗口，均不跨账期。最高值相同时 `peak_start` 取首次出现的窗口起点。
- 需量计费先取实际峰值与约定保底值的较大者，超出 `contract_demand_kw` 的部分按 `excess_rate_multiplier` 倍计费。容量计费沿用合同容量乘费率。基本费和电量费加固定费后计算 `tax_pct`，再减售电收入。税前费率、月费、保底与倍数均须据合同填写，未指定时无附加税费或保底。
- 输入账单可增加 `billing_mode`、`import_charge`、`basic_charge`、`export_credit`、`fixed_charge`、`tax`、`export_kwh` 列。每个账期标明实际情景及计费方式。`compare` 只用于选择假设计费方式，不能与账单同时使用。`calculated_minus_bill` 逐项列出差额，总额一致但明细不同也会标为 `needs_review`。

## 参数与运行证据

交付包的文件完整性、指定构建的原生复算和外部基准对照是三种不同证据。`intact` 不代表已运行 PVsyst，也不能证明现场计量、并网限额、负荷或分期电价正确。原生复算不自动重放外部电表质量筛选、逐月结算或储能寻优；另留原始时序、质量规则、费率阶段和财务输入，逐项复核。缺少同构建、依赖或可核验器件时不得将无法复算写成通过。

工程交付 ZIP 的 `differences.md` 逐个方案列出字段、修改前记录、保存目标、回读值及年指标差额。`replay.json` 的 `runs[].field_evidence` 提供机器可读记录。`matched` 表示目标值和工程读回值一致，`recorded` 保留原生分组字段，`unavailable` 表示缺少可比映射。`mismatch` 触发交付复核。`paired_delta_observed` 仅说明同一构建的单项对照观测到并网电量差，`no_resolved_energy_delta` 表示在汇总精度下未分辨出差异。多项同时变更、只有历史 CSV、缺少基线或回读不足时不作单项归因。

`compare_with_baseline=true` 且由本次任务在副本中仿真基线时，交付包同时收录副本的基线变体和原生基线 CSV，并复核摘要。外部历史 CSV 只记录绑定状态与摘要。独立复算前请核对测站、气象、器件、计量点和财务假设。工程文件内嵌的参数及依赖文件不保证可在另一个构建复现完全相同的结果。

### 2026-12-12 同构建实机对照

每次使用独立临时工程，沿用 `scripts/live_smoke.py` 的合成组件、逆变器与 Geneva MN90 气象。固定支架，1990 年 8,760 个逐时区间，224 块 440 W 组件，直流容量 98.56 kWp，方位角 0°，基线倾角 25°。两个改动分别从同一初始条件运行。每次均核对源 `VC0` 未变、交付包中基线和修改后 CSV 及文件摘要一致。

| 构建 | 场景与修改 | 原生年并网电量 | 观测范围 |
|---|---|---|---|
| 8.1.6 rev.49278 | 固定支架倾角 25° → 35° | 134,571.18 → 136,663.60 kWh | 回读为 35°，差值 +2,092.41 kWh |
| 8.1.7 rev.49382 | 同上 | 134,571.18 → 136,663.60 kWh | 回读为 35°，差值 +2,092.41 kWh |
| 8.1.6 rev.49278 | 新增一台 20 kV 中压变压器 | 134,571.18 → 132,971.73 kWh | `EMVTrfL` 年积分 1,599.437 kWh |
| 8.1.7 rev.49382 | 同上 | 134,571.18 → 132,971.73 kWh | `EMVTrfL` 年积分 1,599.437 kWh |
| 8.1.7 rev.49382 | 老化，第 1、10、20、25 年 | 134.3、128.1、121.3、117.8 MWh | 原生四行含选型警告，保留复核状态 |
| 8.1.8、8.1.9 | 上述路径、混合组件分配、阴影和变压器参数 | 待实测 | 不从版本系列推定兼容性 |

变压器组输入铁损与铜损比例为 0.001 和 0.01。回读的 `STCIronLossFrac`、`STCCopperLossFrac` 为 0.00101 和 0.00986，二者的参考功率口径须区分。基线没有 `EMVTrfL` 列，因此只列修改后原生损耗，缺失项不补零。上述合成案例均保留 `needs_review`。未核验人工制作的 GUI 基准、逐项独立损耗因果关系或客户现场表现。

## 独立检查和复算交付包

从 0.61.0 开始，新包采用 `replay.json` 结构版本 2。校验命令逐个读取包内文件并比对清单，涵盖差异表、受控附件和源文件。`archive_sha256` 可与发送方通过独立渠道提供的摘要核对。包内清单本身不能证明发送人身份。仅打开可信工程进行原生仿真。

```powershell
python -m pvsyst_auto.replay .\delivery.zip
python -m pvsyst_auto.replay .\delivery.zip --cli 'C:\Program Files\PVsyst8.1.7\PVsystCLI.exe' --workspace 'D:\PVsyst8.1_Data'
python -m pvsyst_auto.replay .\delivery.zip --reference-csv .\manual.csv --reference-build 'PVsystCLI 8.1.7 (rev. 49382)' --reference-role baseline
```

- 第一条只检查文件完整性，不调用 PVsyst。成功返回 `intact`。原始 ZIP 中额外加入文件、改动已绑定文件、重复路径或清单缺失都会阻断检查。
- 第二条适用于有完整年输出、变体和 SFI 的并网修订。它只读指定工作区的站点、气象、组件和逆变器并核对摘要，用指定构建在临时目录运行。若该包包含本次隔离仿真的基线，先跑基线，再跑修改后变体。会使用本机已授权的仿真次数。来自原生数据库且无法独立核对的器件会阻断复算。住宅或储能包可做文件检查，未提供相同的自动全年并网复算能力。
- 第三条对照独立导出的参考 CSV。可选择 `baseline` 或 `revised`。参考构建号由提供人声明，程序比较声明、站点、气象、时间轴、单位、容量对应的 PR、原生逐段指标与年结果。不能凭这些检查证明外部文件由人工 GUI 创建。要作人工基准，还需保留操作者及原始工程、组件分配、场景和导出设置的记录。
- 多方案包使用 `--run-index`，从 0 开始。逐段核对 `E_Grid`、`EArray`、`GlobInc`、`IL_Pmax` 以及原始输出存在的 `EMVTrfL`、`EHVTrfL`、`GlobShd`、`ShdElec`。报告最大绝对偏差、发生时间及缺失配对数。绝对容差为各列原单位的 0.000001，年度数值同样采用绝对容差。退出码 0 表示检查通过或数值一致，1 表示可对比但存在差异，2 表示无法验证。`review_required` 保留原有工程复核事项。

### 补充实机覆盖

下表为 2026 年 12 月 12 日用 `95c739a` 快照和各自安装目录的 PVsystCLI 独立测得的结果。每组均为相同构建内的 1990 年逐时结果，每份 CSV 含 8,760 行。以下值只适用于所列案例。

| 对照输入 | 8.1.6 rev.49278 | 8.1.7 rev.49382 | 结论范围 |
|---|---|---|---|
| 软件随附 `_DEMO_Residential.VC0`，原样复制 | 11,901.84 kWh | 11,901.84 kWh | 以软件附带的示例作为外部参照，人工 GUI 制作过程未知 |
| 两个子阵，每个 14 串联 × 16 串，子阵 1 保持 440 W，子阵 2 换用 465 W | +8,009.73 kWh | +8,009.73 kWh | 原生 PDF 与保存文件均保留两种组件分配，容量同时变化 |
| 屋面组件级阴影，新增一棵树 | −3,047.91 kWh | −3,047.91 kWh | `GlobShd` 减少 148.99 kWh/m²，`ShdElec` 增加 1,741.84 kWh |
| 热损系数 `UFactor` 从 20 改为 29 W/(m²·K) | +400.79 kWh | +400.79 kWh | `TempLss` 从 832.04 降到 414.84 kWh，原生数据库器件来源仍需复核 |

两版源文件的哈希在各自试验前后未变。保留工程依据未声明、内置模型无法核对等复核事项。本次未使用更新构建，没有外推其兼容性。
