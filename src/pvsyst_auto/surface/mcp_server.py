"""MCP SDK transport over the shared operation registry."""

import asyncio
from collections.abc import AsyncIterator
from importlib.metadata import PackageNotFoundError, version
import json
import sys
from typing import BinaryIO

from mcp import stdio_server, types
from mcp.server import Server, ServerRequestContext
from mcp.shared.message import SessionMessage

from .registry import OPERATIONS, ServiceProtocol, invoke
from .schemas import InvalidObject, decode_object


SERVER_INSTRUCTIONS = (
    "先用 pv_catalog 查本机设备（含 kind=batteries）与气象（kind=sites），或用 pv_inspect 读取工作区文件。"
    '未找到组件、逆变器或电池型号时，若能联网，先搜索厂家官方规格书（datasheet），'
    '提取铭牌电性能和尺寸，再用 pv_component(action="create") 创建 .PAN（支持 rel_eff_200_pct 低照度或 iec61853_matrix 矩阵校准）、'
    '.OND（支持三电压效率曲线与高温降额）或 .BTR。'
    "无法联网或找不到官方规格书时，向用户索取规格书或铭牌参数，或与用户改选本机相近型号。"
    "向用户说明自建模型中的拟合值和默认值，以及它与厂家官方 .PAN/.OND/.BTR 文件的区别。"
    "气象输入支持本机 .MET/.CSV/.EPW/TMY3，也可直接传在线气象对象（pvgis_tmy/nasa_power/open_meteo，预览即联网拉取并缓存；"
    '配置外部地平线或 horizon={"provider":"pvgis"} 时自动关闭 PVGIS 内置地平线避免重复扣减）。'
    "查勘场地朝向、屋面障碍物（可用 geometry.exclusions 避让或写入 obstacles 参与遮挡计算）及周边建筑、女儿墙、树木、山体遮挡时，"
    "优先以用户提供的现场照片/踏勘图片为主，公开卫星地图、街景或地形数据为辅（冲突时以现场照片为准）。"
    "pv_design 已支持外部 3D 障碍物（obstacles：building/wall/tree/mesh）、屋面女儿墙（parapet_height_m）、远景地平线（horizon：points_deg/dem/pvgis）、"
    "横竖排与间隙（orientation/spacing_x_m/spacing_y_m）、双面（bifacial）、平单轴逆跟踪（tracking）、东西人字架（dome）、"
    "异构多子阵混装与跨子阵共逆变器（subarrays + inverter_group）、细项物理损耗（albedo/u_const/u_wind/soiling/lid_loss/module_quality_loss/ac_wiring/transformers），"
    "以及双引擎光储仿真：原生 PVsyst 交流母线光储（design.storage + load + .BTR 或默认 LFP）与后处理储能调度/直流限发回收/多容量初筛（bess 参数，pv_price 复用时序零重启）。"
    "需要官方 PVsyst PDF 报告时在 pv_design/pv_compare/pv_run 传 pdf=true（默认中文 zh，也可指定 language 与 pages）在同一次仿真中直出，再由 pv_export(format=\"pdf\") 只读导出；"
    '需要设备清单与线缆统计时调 pv_results(view="bom", routes=...)。'
    "仿真前与导入已有工程时，先从图纸提取或估算组串端点、逆变器、储能 PCS、配电柜/并网点、桥架和竖井位置；在满足同 MPPT 朝向与串长匹配前提下，兼顾减少跨区、绕行、跨天沟与检修便利性。"
    "核算线缆时务必区分路径单程米数、直流正负极分别回程与跨区串内跳线延长线（扣除组件自带引线可用长度、避让天沟，不以中心距充采购量）、交流芯数与并联根数、共用桥架及采购余量，并与原生损耗口径对齐避免重复扣损；"
    "需要三维布点、组串/MPPT 分配与交直流走线联合优化时，可在 pv_design/pv_compare/pv_run 传 routing 参数，基于三维避障/天沟/穿越点/竖井网络寻路（禁用直线替代）、自动校核载流量与压降并单次写入原生电阻/线缆参数，由 PVsyst 全年仿真；多候选路由比选默认按 routing_lifecycle_npv（美元全生命周期净现值，不重复扣线损）排序，显式传入 objective（如 energy）时以显式目标为主并在运行/跨进程回读/导出中全程保持一致；若存在候选失败将持久化失败记录并在全流程保留 status=\"partial\" 且各层均不给出最终推荐。"
    "组件引线支持按用户明确可用长度（module_lead_usable_m）> 型号资料标称值（routing.module_lead，区分标称与实际可用长度并记录来源）> 未知默认（1.2 m 并保留待核实提示）解析。"
    "弱电网或含负荷光储场景会自动回读原生 E_Miss 缺供电量并在汇总中披露缺供比例与扣除上网电量后的真实自给率；"
    "调 pv_price 重算电价时可直接按原生自发自用通道结算、同步更新 study_state 与美元全生命周期净现值，并支持显式传入 objective 切换排序目标（单方案单独调价导致口径不一致时自动撤回最终推荐）。"
    "若缺坐标或线径，可标明工程假设先试算，并主动向用户说明 ACWireLength=0（未另计交流线损）、直流固定百分比假设（未按实际路由回算）或仅统计 BOM 未回填仿真的状态。"
    "若现场有显著周边或远景遮挡但尚未建模输入，必须在 unverified_items 中保留提示并告知发电量偏乐观。"
    "建模时注意 PVsyst 方位角约定：北半球正南为 azimuth_deg=0，南半球正北为 azimuth_deg=0（均按东负西正，即顺时针为正、逆时针为负），场址坐标为 ENU（米）；"
    "平屋面有倾角架时应结合冬至日遮挡角显式给定合理行距 pitch_m，顺坡屋面省略 pitch_m 按共面顺坡铺设。"
    "常用字段提示：site 用 latitude/longitude/elevation_m/utc_offset_minutes/country(ISO-2)；"
    "geometry 用 width_m/depth_m/tilt_deg/azimuth_deg（顺坡屋面可设 mounting=\"flush\"，障碍避让用 exclusions）；"
    "wiring 用 modules_per_string/string_count/inverter_count 或 target_kwp；"
    "远景地平线用 horizon={\"provider\":\"pvgis\"}、{\"points_deg\":...} 或 {\"dem\":...}；"
    "pv_component(action=\"create\") PAN 支持 cells_in_series(或 cells_series)/technology(Si-mono|Si-poly)/depth_m/pnom_tol_low_pct/pnom_tol_up_pct，"
    "OND 支持 imax_mppt_a(或 imax_total_a)/mppt_count/terminals_per_mppt，非对称双 MPPT 可配 imax_mppt_secondary_a/isc_max_mppt_secondary_a/terminals_secondary。"
    "只补问计算仍缺少的物理参数。可采用明确的工程假设，直接调用 pv_design 或 pv_compare。"
    "必须向用户分清 provenance 中的资料事实 facts、工程假设 assumptions、系统默认 defaults，"
    "并单独说明 unverified_items 中的待核实风险。"
)


def _package_version() -> str:
    try:
        return version("pvsyst-cli-mcp")
    except PackageNotFoundError:
        return "0.0.0-dev"


def list_tools() -> types.ListToolsResult:
    return types.ListToolsResult(tools=[
        types.Tool(name=operation.name, description=operation.description,
                   input_schema=operation.request.model_json_schema())
        for operation in OPERATIONS
    ])


def create_server(service: ServiceProtocol) -> Server:
    listing = list_tools()

    async def on_list_tools(context: ServerRequestContext, params: types.PaginatedRequestParams | None):
        return listing

    async def on_call_tool(context: ServerRequestContext, params: types.CallToolRequestParams):
        payload = await asyncio.to_thread(invoke, service, params.name, params.arguments or {})
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return types.CallToolResult(
            content=[types.TextContent(text=text)], structured_content=payload,
            is_error=payload["status"] in ("invalid", "error"),
        )

    return Server("pvsyst", version=_package_version(), instructions=SERVER_INSTRUCTIONS,
                  on_list_tools=on_list_tools, on_call_tool=on_call_tool)


async def _request_lines(stream: BinaryIO, ready: asyncio.Future) -> AsyncIterator[str]:
    while raw := await asyncio.to_thread(stream.readline):
        try:
            line = raw.decode("utf-8")
            decode_object(line)
        except InvalidObject as error:
            identity = error.request_id
            reason = types.ErrorData(code=types.INVALID_REQUEST, message=str(error))
        except (ValueError, RecursionError):
            identity = None
            reason = types.ErrorData(code=types.PARSE_ERROR, message="Invalid UTF-8 JSON request")
        else:
            yield line
            continue
        writer = await ready
        reply = types.JSONRPCError(jsonrpc="2.0", id=identity, error=reason)
        await writer.send(SessionMessage(reply))


async def serve_stdio(service: ServiceProtocol) -> None:
    server = create_server(service)
    ready = asyncio.get_running_loop().create_future()
    async with stdio_server(stdin=_request_lines(sys.stdin.buffer, ready)) as (reader, writer):
        ready.set_result(writer)
        await server.run(reader, writer, server.create_initialization_options())
