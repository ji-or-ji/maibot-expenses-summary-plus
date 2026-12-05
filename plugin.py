"""
MaiBot expenses summary plugin.

统计当天模型调用次数与成本，生成财报文本与图片。
成本由官方牌价引擎计算（定时抓取供应商官网牌价，按缓存三分与峰谷时段计价），
支持订阅 / 混合计费口径与账本人工修正量。
"""

from __future__ import annotations

import asyncio
import base64
import calendar
import html
import ipaddress
import json
import random
import re
import shutil
import sqlite3
import time
import urllib.parse
import urllib.request

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore[assignment]
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

try:
    from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase, Tool
except ImportError:  # Allows local syntax checks without the MaiBot SDK.
    def Command(*_args: Any, **_kwargs: Any) -> Callable:
        return lambda func: func

    def Tool(*_args: Any, **_kwargs: Any) -> Callable:
        return lambda func: func

    def Field(default: Any = None, **_kwargs: Any) -> Any:
        default_factory = _kwargs.get("default_factory")
        if default_factory:
            return default_factory()
        return default

    class PluginConfigBase:
        pass

    class MaiBotPlugin:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.ctx = kwargs.get("ctx")
            self.config = kwargs.get("config")


REPORT_MODE_DEFAULT = "default"
REPORT_MODE_MAICHENFENG = "maichenfeng"

# 消耗分析版式：portrait 竖屏（默认，适配手机）、wide 大屏（适配电脑）
# 版式词写死在正则里，不能放宽成 .*，否则会吞掉 /消耗修正 这类以「消耗」开头的账本指令
TREND_COMMAND_PATTERN = (
    r"^/(?:消耗趋势|近期消耗|expensetrend|消耗)\s*"
    r"(?:大屏|横屏|横版|电脑|wide|desktop|landscape|竖屏|竖版|手机|portrait|phone|mobile)?$"
)

LAYOUT_PORTRAIT = "portrait"
LAYOUT_WIDE = "wide"


@dataclass
class ModelCost:
    name: str
    requests: int = 0
    replies: int = 0
    cost: float = 0.0
    subscribed: bool = False


@dataclass
class ReportData:
    date_text: str
    total_requests: int
    total_replies: int
    total_cost: float
    model_costs: list[ModelCost]
    cost_note: str = ""
    # 成本是否来自牌价引擎。为 True 时订阅模型的按量部分已被正确排除，
    # 计费层不能再拿 model_costs 求和（统计接口的模型名区分不出供应商）
    usage_from_prices: bool = False


@dataclass
class FunElements:
    xiao_name: str
    location: str
    went_to: str
    poem: str


@dataclass
class TrendDay:
    """趋势图里的一天。"""

    day: str
    cost: float = 0.0
    requests: int = 0


@dataclass
class TaskCost:
    """今日开销按任务（task_name）聚合的一行。"""

    name: str
    label: str
    cost: float = 0.0
    requests: int = 0


@dataclass
class TrendData:
    """近期消耗分析的数据包。"""

    days: list[TrendDay] = field(default_factory=list)
    tasks: list[TaskCost] = field(default_factory=list)
    week_tasks: list[TaskCost] = field(default_factory=list)
    total_cost: float = 0.0
    total_requests: int = 0
    today_cost: float = 0.0
    today_requests: int = 0
    week_cost: float = 0.0
    prev_week_cost: float = 0.0
    today_hit: int = 0
    today_miss: int = 0
    today_out: int = 0
    note: str = ""
    warnings: list[str] = field(default_factory=list)


class ReportConfig(PluginConfigBase):
    mode: str = Field(
        default=REPORT_MODE_DEFAULT,
        title="财报模式",
        description="可选：default/默认、maichenfeng/麦晨风",
    )
    title: str = Field(default="今日模型调用财报", title="默认模式标题")
    llm_task: str = Field(default="utils", title="财报文案模型任务名")
    use_forward_message: bool = Field(default=True, title="使用转发消息发送")
    nickname: str = Field(default="", title="转发昵称", description="转发消息内的昵称；留空自动取机器人昵称，取不到用麦麦")
    default_opening: str = Field(
        default="{date}模型调用财报已生成，以下是今日请求次数、回复量与模型成本汇总。",
        title="默认模式开头文本",
        description="可使用 {date} 占位符表示当天日期",
    )
    show_commands: bool = Field(
        default=True,
        title="财报附带指令说明",
        description="在财报末尾附上可用指令清单，方便新人上手与自查",
    )
    commands_hint: str = Field(
        default="",
        title="指令说明文本",
        description="自定义指令清单；留空使用内置默认",
    )


class PermissionConfig(PluginConfigBase):
    query_admin_only: bool = Field(default=False, title="查询命令仅管理员可用")
    admins: list[str] = Field(default=[], title="管理员 QQ 号列表")


class SchedulerConfig(PluginConfigBase):
    enabled: bool = Field(default=False, title="启用定时发送")
    time: str = Field(default="23:30", title="定时发送时间")
    group_ids: list[str] = Field(default=[], title="定时发送群号")
    private_ids: list[str] = Field(default=[], title="定时发送私聊 QQ")


class FallbackConfig(PluginConfigBase):
    xiao_names: list[str] = Field(default=["小麦"], title="麦晨风模式小名")
    locations: list[str] = Field(
        default=["家里", "图书馆", "教室", "自习室"],
        title="麦晨风模式地点",
    )
    poems: list[str] = Field(
        default=[
            "How do you do, you like me and I like you.",
            "Shut up! I read this inside the book I read before.",
        ],
        title="麦晨风模式随机诗句",
    )
    thanks_list: list[str] = Field(default=["810", "艾斯比"], title="感谢名单")
    opening_template: str = Field(
        default="",
        title="麦晨风模式开头模板",
        description="占位符：{xiao_name} {location} {date_text} {total_requests} {total_replies} {total_cost} {went_to}；留空用内置默认",
    )
    thanks_template: str = Field(
        default="",
        title="麦晨风模式感谢模板",
        description="占位符：{date_text} {total_cost} {xiao_name} {poem} {thanks_names} {thanks_amounts} {ledger_line}；留空用内置默认",
    )


class LedgerConfig(PluginConfigBase):
    enabled: bool = Field(default=True, title="账本功能总开关")
    admin_only: bool = Field(default=True, title="记账命令仅管理员可用")


class BillingConfig(PluginConfigBase):
    mode: str = Field(
        default="usage",
        title="计费模式",
        description="usage=纯按量(原口径)；subscription=固定月费；hybrid=订阅模型+其余按量混合",
    )
    currency: str = Field(
        default="usd",
        title="订阅支付币种",
        description="usd=美元计费（按续费日汇率折人民币）；cny=人民币计费（不换算汇率）",
    )
    renew_day: int = Field(default=15, title="每月续费日", description="每月扣款日（1-31，大于当月天数时取月末）")
    renew_amount: float = Field(default=10.0, title="每期续费金额", description="每期（续费日到下个续费日）扣款金额，配合 currency 使用")
    share_daily: bool = Field(
        default=True,
        title="按天均摊",
        description="true=把本期订阅费按周期天数均摊为日均成本；false=整期费用一次展示",
    )
    subscription_models: list[str] = Field(
        default=["-go"],
        title="订阅模型关键词",
        description="hybrid 模式生效：模型名包含任一关键词即视为订阅（子串匹配）",
    )
    exchange_rate: float = Field(
        default=7.2,
        title="兜底汇率",
        description="usd 计费且自动获取汇率失败时使用的 USD→CNY 汇率",
    )


class PricingConfig(PluginConfigBase):
    """官方牌价抓取与计费口径配置。"""

    enabled: bool = Field(
        default=True,
        title="启用官方牌价计费",
        description="开启后按抓取到的官方价格计算成本，关闭则退回麦麦原生 cost 口径",
    )
    auto_refresh: bool = Field(default=True, title="定时抓取", description="每天在 refresh_time 自动抓取一次官方价格页")
    refresh_time: str = Field(default="04:10", title="抓取时间", description="每天执行抓取的时刻，格式 HH:MM")
    llm_task: str = Field(
        default="utils",
        title="解析模型任务名",
        description="用于把价格页文本解析成结构化价格的 LLM 任务名，留空用 report.llm_task",
    )
    change_threshold_percent: float = Field(
        default=20.0,
        title="巨变阈值（%）",
        description="任一单价相对现役值的变化幅度超过该百分比，或出现新增/消失的价带时，改为挂起等待管理员确认",
    )
    require_admin_confirm: bool = Field(
        default=True,
        title="巨变需管理员确认",
        description="关闭后即使变化超过阈值也直接自动应用",
    )
    fallback_to_native_cost: bool = Field(
        default=True,
        title="兜底使用麦麦原生 cost",
        description="某模型没有牌价或查询失败时，退回该模型在麦麦里的原生 cost，避免财报开天窗",
    )
    rebuild_ledger: bool = Field(
        default=True,
        title="用真实价重建账本",
        description="启用后首次生效价格时，用官方牌价重算账本里的历史累计开销（只改 cost，不动投喂记录）",
    )
    rebuild_from: str = Field(
        default="",
        title="重建起始日期",
        description="账本重建的起始日（YYYY-MM-DD），留空自动取账本最早一天",
    )
    sources: list[str] = Field(
        default=[],
        title="价格源覆盖",
        description="格式 供应商=页面地址，可覆盖内置默认源；留空用内置",
    )
    holiday_aware: bool = Field(
        default=True,
        title="识别法定节假日与调休",
        description=(
            "按中国法定节假日调整峰谷时段：节假日全天不计高峰，调休补班的周末按工作日计。"
            "取不到日历时自动退回纯星期判断，不阻塞计费"
        ),
    )
    holiday_source: str = Field(
        default="https://api.apihubs.cn/holiday/get?year={year}&size=400",
        title="节假日数据源",
        description="需含 {year} 占位符，返回全年每日 workday 标记（含调休补班）",
    )
    holiday_fallback_source: str = Field(
        default="https://date.nager.at/api/v3/PublicHolidays/{year}/CN",
        title="节假日备用源",
        description="主源失败时使用；只含法定节日当天，不含调休，仅作兑底",
    )


# BGM support is temporarily disabled since 1.0.1 because the current sdk2.x
# public send capability does not expose send.audio.
# class AudioConfig(PluginConfigBase):
#     enabled: bool = Field(default=False, title="启用 BGM 音频")
#     file_location: str = Field(default="audio.mp3", title="音频文件路径")


class TrendConfig(PluginConfigBase):
    """近期消耗分析（/消耗）的配置。"""

    in_report: bool = Field(
        default=False,
        title="财报附带消耗分析",
        description="开启后，每日财报的图上会再附一张近期消耗分析图（默认关闭）",
    )
    report_layout: str = Field(
        default="",
        title="财报附图的版式",
        description="留空则跟随 layout（默认竖屏）；也可单独指定 portrait / wide",
    )
    layout: str = Field(
        default=LAYOUT_PORTRAIT,
        title="默认版式",
        description="portrait=竖屏（适配手机）；wide=大屏（适配电脑）",
    )
    days: int = Field(
        default=30,
        title="趋势天数",
        description="近 N 天的消耗趋势，3-90",
    )
    title: str = Field(default="近期消耗分析", title="标题")
    top_tasks: int = Field(
        default=6,
        title="今日任务展示条数",
        description="今日开销按任务排行展示前 N 项，其余合并为「其他」",
    )


class PluginMetaConfig(PluginConfigBase):
    config_version: str = Field(default="2.0.0", title="配置文件版本")


class ExpensesSummaryConfig(PluginConfigBase):
    plugin: PluginMetaConfig = Field(default_factory=PluginMetaConfig, title="插件")
    report: ReportConfig = Field(default_factory=ReportConfig, title="财报")
    permission: PermissionConfig = Field(default_factory=PermissionConfig, title="权限")
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig, title="定时发送")
    fallback: FallbackConfig = Field(default_factory=FallbackConfig, title="麦晨风素材")
    ledger: LedgerConfig = Field(default_factory=LedgerConfig, title="账本")
    billing: BillingConfig = Field(default_factory=BillingConfig, title="计费模式")
    pricing: PricingConfig = Field(default_factory=PricingConfig, title="牌价计费")
    trend: TrendConfig = Field(default_factory=TrendConfig, title="消耗分析")
    # audio: AudioConfig = Field(default_factory=AudioConfig, title="音频")


class ExpensesSummaryPlugin(MaiBotPlugin):
    """Generate daily model usage and cost reports."""

    config_model = ExpensesSummaryConfig

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._scheduler_task: Optional[asyncio.Task] = None
        self._pricing_task: Optional[asyncio.Task] = None
        self._fallback_config = ExpensesSummaryConfig()

    async def on_load(self) -> None:
        try:
            paths = _get_path(self.ctx, "paths")
            data_dir = getattr(paths, "data_dir", None)
            if data_dir:
                _set_data_dir(data_dir)
                _log(self.ctx, "info", f"数据目录已切换: {data_dir}")
            _migrate_legacy_data()
        except Exception:
            pass
        config = self._get_config()
        if config.scheduler.enabled:
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
            _log(self.ctx, "info", f"定时财报已启用，将在每天 {config.scheduler.time} 发送")
        pricing = getattr(config, "pricing", None)
        if pricing is not None and pricing.enabled and pricing.auto_refresh:
            self._pricing_task = asyncio.create_task(self._pricing_loop())
            _log(self.ctx, "info", f"官方牌价自动抓取已启用，每天 {pricing.refresh_time} 执行")

    async def on_unload(self) -> None:
        for attribute in ("_scheduler_task", "_pricing_task"):
            task = getattr(self, attribute, None)
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, attribute, None)

    async def on_config_update(self, *args: Any, **kwargs: Any) -> None:
        new_config = _extract_updated_config(args, kwargs)
        if new_config is not None:
            self._fallback_config = new_config
        await self.on_unload()
        await self.on_load()

    @Command(
        name="expenses",
        description="生成今日模型调用财报",
        pattern=r"^/(?:expenses|今日财报)$",
    )
    async def expenses_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        if not _can_query(self._get_config(), ctx, message, kwargs):
            return True, "你没有权限使用财报查询命令", True
        sent = await self._send_report(self.ctx, target_stream_id)
        return sent, "已发送今日模型调用财报" if sent else "财报发送失败", True

    @Command(
        name="expenses_mode",
        description="切换财报模式",
        pattern=r"^/(?:财报模式|expensesmode)(?:\s+(?P<mode>\S+))?$",
    )
    async def expenses_mode_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限切换财报模式"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        mode_text = _extract_mode_argument(message, kwargs)
        if not mode_text:
            current_mode = "麦晨风" if _normalize_mode(config.report.mode) == REPORT_MODE_MAICHENFENG else "默认"
            response = f"当前财报模式：{current_mode}。用法：/财报模式 默认 或 /财报模式 麦晨风"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        mode = _normalize_mode(mode_text)
        if not _is_valid_mode_text(mode_text):
            response = "未知财报模式，可用：默认、麦晨风、default、maichenfeng"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        config.report.mode = mode
        label = "麦晨风" if mode == REPORT_MODE_MAICHENFENG else "默认"
        response = f"财报模式已切换为：{label}"
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="expenses_trend_cmd",
        description="近期消耗分析（近 N 天趋势 + 今日按任务开销）",
        pattern=TREND_COMMAND_PATTERN,
    )
    async def expenses_trend_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _can_query(config, ctx, message, kwargs):
            response = "你没有权限使用消耗统计命令"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        layout_text = _extract_layout_argument(message, kwargs)
        layout = _normalize_layout(layout_text)
        if not layout and layout_text:
            response = "未识别的版式，可用：/消耗、/消耗 大屏、/消耗 竖屏"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        if not layout:
            layout = _normalize_layout(getattr(config.trend, "layout", "")) or LAYOUT_PORTRAIT

        sent = await self._send_trend(self.ctx, target_stream_id, layout)
        return sent, "已发送近期消耗分析" if sent else "消耗分析发送失败", True

    @Tool(
        name="expenses_trend",
        description=(
            "生成并发送近期消耗分析图：近 N 天每日消耗趋势 + 今日开销按任务拆分。"
            "用户问最近花了多少钱、消耗趋势、钱花在哪些环节时调用。"
        ),
    )
    async def expenses_trend_tool(
        self,
        ctx: Any = None,
        stream_id: Optional[str] = None,
        *_args: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _can_query(config, ctx, None, kwargs):
            return {
                "success": False,
                "content": "当前配置下没有权限生成消耗分析。",
                "metadata": {"pause_execution": False},
            }
        layout = _normalize_layout(getattr(config.trend, "layout", "")) or LAYOUT_PORTRAIT
        sent = await self._send_trend(self.ctx, target_stream_id, layout)
        return {
            "success": sent,
            "content": (
                "近期消耗分析已生成并发送。不要再额外复述数据，下一步等待用户新消息。"
                if sent
                else "近期消耗分析生成完成但发送失败。"
            ),
            "metadata": {"pause_execution": sent},
        }

    async def _send_trend(self, ctx: Any, stream_id: Optional[str], layout: str) -> bool:
        """生成并发送近期消耗分析卡片。"""
        config = self._get_config()
        trend_config = getattr(config, "trend", None)
        data = _collect_trend_data(config)
        html_doc = _build_trend_html(
            data,
            layout,
            len(data.days) or int(getattr(trend_config, "days", 30) or 30),
            str(getattr(trend_config, "title", "") or "近期消耗分析"),
        )
        image = await _render_html_image(ctx, html_doc, _layout_width(layout))
        opening = _trend_summary_text(data)
        if image is None or not _extract_image_base64(image):
            # 渲染不可用时退回纯文本，至少让数据发得出去
            await _send_command_response(ctx, opening, stream_id)
            return True
        nickname = (config.report.nickname or "").strip() or (await _resolve_bot_nickname(ctx)) or "麦麦"
        nodes = [
            _make_forward_node("text", opening, nickname=nickname),
            _image_node(image, nickname=nickname),
        ]
        if config.report.use_forward_message:
            return await _send_forward(ctx, nodes, stream_id)
        return await _send_plain_messages(ctx, nodes, stream_id)

    @Tool(
        name="expenses_summary",
        description="生成并发送今日模型调用次数与成本财报，可用于公开收入、财务总结、趣味汇报等场景。",
    )
    async def expenses_tool(
        self,
        ctx: Any = None,
        stream_id: Optional[str] = None,
        *_args: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        # 工具与命令同口径鉴权：否则 query_admin_only 打开后，模型仍可绕过命令直接出图。
        if not _can_query(config, ctx, None, kwargs):
            return {
                "success": False,
                "content": "当前配置下没有权限生成财报。",
                "metadata": {"pause_execution": False},
            }
        sent = await self._send_report(self.ctx, target_stream_id)
        return {
            "success": sent,
            "content": (
                "今日模型调用财报已生成并发送。不要再额外复述财报内容，下一步等待用户新消息。"
                if sent
                else "今日模型调用财报生成完成但发送失败。"
            ),
            "metadata": {"pause_execution": sent},
        }

    @Command(
        name="ledger_record",
        description="记录一笔群友投喂，如 /记账 71 抹茶味兽兽",
        pattern=r"^/(?:记账|投喂)(?:\s+(?P<amount>[0-9]+(?:\.[0-9]+)?)(?:\s+(?P<note>.*))?)?$",
    )
    async def ledger_record_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not config.ledger.enabled:
            response = "账本功能未启用"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        if config.ledger.admin_only and not _is_admin(config, ctx, message, kwargs):
            response = "记账命令仅管理员可用"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        amount, note = _extract_ledger_args(message, kwargs)
        if amount is None:
            response = "用法：/记账 <金额> [备注]，如 /记账 71 抹茶味兽兽"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True

        donation, cost, net = _record_donation(amount, note)
        response = (
            f"已记账：{amount:.2f} 元{('（' + note + '）') if note else ''}。"
            f"累计投喂 {donation:.2f} 元，累计开销 {cost:.2f} 元，净收入 {net:+.2f} 元。"
        )
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="ledger_show",
        description="查看累计账本",
        pattern=r"^/(?:账本|查账)$",
    )
    async def ledger_show_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not config.ledger.enabled:
            response = "账本功能未启用"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        # 实时刷新今日开销（statistics API），避免账本停留在上次财报快照
        try:
            live_data = await _collect_report_data(ctx)
            _record_today_cost(live_data.total_cost)
        except Exception:
            pass
        donation, cost, net = _ledger_summary()
        ledger = _load_ledger()
        today = datetime.now().strftime("%Y-%m-%d")
        day = ledger.get("records", {}).get(today, {})
        today_donations = day.get("donations", [])
        today_cost = day.get("cost", 0.0)
        today_donation = sum(float(item.get("amount", 0) or 0) for item in today_donations)
        lines = [
            f"📊 累计账本：投喂 {donation:.2f} 元，开销 {cost:.2f} 元，净收入 {net:+.2f} 元",
            f"今日开销 {today_cost:.2f} 元，今日投喂 {today_donation:.2f} 元",
        ]
        manual = _ledger_manual()
        est_donation, est_cost, _est_net = _ledger_estimated_summary()
        cost_adjust = float(manual.get("cost_adjustment") or 0.0)
        donation_adjust = float(manual.get("donation_adjustment") or 0.0)
        if cost_adjust or donation_adjust:
            lines.append(
                f"口径：开销＝估算 {est_cost:.2f}＋修正 {cost_adjust:+.2f}；"
                f"投喂＝累计 {est_donation:.2f}＋修正 {donation_adjust:+.2f}"
            )
        if today_donations:
            lines.append(
                "今日明细：" + "；".join(
                    f"{(item.get('note') or '匿名')} {float(item.get('amount', 0) or 0):.2f} 元"
                    for item in today_donations
                )
            )
        response = "\n".join(lines)
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="ledger_history",
        description="查看历史所有投喂记录",
        pattern=r"^/(?:投喂史|历史投喂|投喂记录|donations)$",
    )
    async def ledger_history_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not config.ledger.enabled:
            response = "账本功能未启用"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        ledger = _load_ledger()
        rows: list[tuple[str, str, str, float]] = []
        for day_key, day in ledger.get("records", {}).items():
            for item in day.get("donations", []):
                note = str(item.get("note") or "").strip() or "匿名"
                at = str(item.get("at") or "").strip()
                try:
                    amt = float(item.get("amount", 0) or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                rows.append((day_key, at, note, amt))
        rows.sort(key=lambda r: (r[0], r[1]))
        if not rows:
            response = "暂无投喂记录"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        total = sum(r[3] for r in rows)
        lines = [f"📋 历史投喂记录（{len(rows)} 条，合计 {total:.2f} 元）："]
        for day_key, at, note, amt in rows:
            suffix = f" {at}" if at else ""
            lines.append(f"{day_key}{suffix} {note} +{amt:.2f}")
        response = "\n".join(lines)
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    async def _pricing_loop(self) -> None:
        """首次没有生效牌价时先抓一次，之后每天在 refresh_time 抓。"""
        try:
            years = await asyncio.to_thread(_ensure_holiday_calendar, self._get_config())
            if years:
                _log(self.ctx, "info", "节假日日历已就绪: " + "、".join(str(y) for y in years))
        except Exception as exc:
            _log(self.ctx, "warning", f"节假日日历初始化失败，峰谷判定退回纯星期口径: {exc}")
        try:
            if not _active_price_models():
                _log(self.ctx, "info", "未找到生效牌价，20 秒后执行首次抓取")
                await asyncio.sleep(20)
                await _refresh_prices(self.ctx, self._get_config())
        except Exception as exc:
            _log(self.ctx, "error", f"首次抓取牌价失败: {exc}")
        try:
            config = self._get_config()
            marker = _load_prices().get("ledger_rebuild") or {}
            if (
                bool(getattr(getattr(config, "pricing", None), "rebuild_ledger", False))
                and _active_price_models()
                and int(marker.get("version") or 0) < _REBUILD_VERSION
            ):
                _log(self.ctx, "info", "账本重算口径已更新，重新执行一次重算")
                _maybe_rebuild_ledger(self.ctx, config, _active_price_models(), force=True)
        except Exception as exc:
            _log(self.ctx, "error", f"账本重算检查失败: {exc}")
        while True:
            config = self._get_config()
            pricing = getattr(config, "pricing", None)
            if pricing is None or not pricing.enabled or not pricing.auto_refresh:
                return
            await asyncio.sleep(_seconds_until(pricing.refresh_time))
            try:
                await _refresh_prices(self.ctx, self._get_config())
            except Exception as exc:
                _log(self.ctx, "error", f"牌价抓取失败: {exc}")

    @Command(
        name="pricing_show",
        description="查看当前生效的官方牌价表",
        pattern=r"^/(?:价格|pricing)$",
    )
    async def pricing_show_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限查看价格表"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        prices = _load_prices()
        image = await _render_price_card(self.ctx, prices, config)
        if _extract_image_base64(image):
            nickname = (config.report.nickname or "").strip() or (await _resolve_bot_nickname(self.ctx)) or "麦麦"
            nodes = [
                _make_forward_node("text", "官方牌价表（发 /价格刷新 可立即更新）", nickname=nickname),
                _image_node(image, nickname=nickname),
            ]
            if await _send_forward(self.ctx, nodes, target_stream_id):
                return True, "已发送官方牌价表", True
        response = _describe_prices(prices)
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="pricing_refresh",
        description="立即抓取一次官方价格页",
        pattern=r"^/(?:价格刷新|pricingrefresh)$",
    )
    async def pricing_refresh_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限刷新价格表"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        await _send_command_response(self.ctx, "开始抓取官方价格页，稍后回报结果…", target_stream_id)
        try:
            result = await _refresh_prices(self.ctx, config)
        except Exception as exc:
            result = {"applied": False, "reason": f"抓取异常: {exc}"}
        if result.get("applied"):
            response = "牌价表已更新：v{}，{} 个模型，本次变化 {}%".format(
                result.get("version"), result.get("models"), result.get("change_percent")
            )
            if result.get("rebuild"):
                response += f"\n{result['rebuild']}"
        elif result.get("pending"):
            if result.get("structural_count"):
                response = "牌价表有 {n} 项结构性变化（新增/移除模型），已挂起。".format(
                    n=result.get("structural_count")
                )
                if result.get("change_percent"):
                    response += "最大数值变化 {change_percent}%。".format(
                        change_percent=result.get("change_percent")
                    )
            else:
                response = "变化 {change_percent}% 超过阈值，已挂起。".format(
                    change_percent=result.get("change_percent")
                )
            response += "回复 /价格确认 应用，/价格否决 丢弃。"
        else:
            response = f"本次未更新：{result.get('reason', '未知原因')}"
        await _send_command_response(self.ctx, response, target_stream_id)
        if result.get("applied"):
            try:
                prices_now = _load_prices()
                image = await _render_price_card(self.ctx, prices_now, config)
                if _extract_image_base64(image):
                    nickname = (
                        (config.report.nickname or "").strip()
                        or (await _resolve_bot_nickname(self.ctx))
                        or "麦麦"
                    )
                    nodes = [
                        _make_forward_node(
                            "text", "官方牌价表（发 /价格刷新 可立即更新）", nickname=nickname
                        ),
                        _image_node(image, nickname=nickname),
                    ]
                    await _send_forward(self.ctx, nodes, target_stream_id)
            except Exception as exc:
                _log(self.ctx, "warning", f"牌价表卡片发送失败: {exc}")
        return True, response, True

    @Command(
        name="pricing_confirm",
        description="应用挂起的牌价变更",
        pattern=r"^/(?:价格确认|pricingconfirm)$",
    )
    async def pricing_confirm_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限确认价格变更"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        applied = _apply_pending_prices()
        if applied is None:
            response = "当前没有挂起的牌价变更。"
        else:
            response = "已应用挂起的牌价表 v{}（变化 {}%）。".format(
                applied.get("version"), applied.get("change_percent", 0)
            )
            rebuild_note = _maybe_rebuild_ledger(self.ctx, config, applied.get("models") or {})
            if rebuild_note:
                response += f"\n{rebuild_note}"
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="pricing_reject",
        description="丢弃挂起的牌价变更",
        pattern=r"^/(?:价格否决|pricingreject)$",
    )
    async def pricing_reject_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限丢弃价格变更"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        response = "已丢弃挂起的牌价变更。" if _reject_pending_prices() else "当前没有挂起的牌价变更。"
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="cost_adjust",
        description="设置实际总消耗的修正量",
        pattern=r"^/(?:消耗修正|花费修正|实际消耗|实际总消耗|costfix)(?:\s+(?P<value>\S+))?$",
    )
    async def cost_adjust_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限修正实际消耗"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        words = ["消耗修正", "花费修正", "实际消耗", "实际总消耗", "costfix"]
        token = _extract_command_token(message, kwargs, words)
        value, add, error = _parse_adjustment(token)
        if error:
            response = f"{error}\n用法：/消耗修正 120.5（设定）或 /消耗修正 +50（累加）或 /消耗修正 清空"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        if token:
            _set_ledger_adjustment("cost_adjustment", value, add=add)
        response = _describe_ledger_manual()
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    @Command(
        name="donation_adjust",
        description="设置实际总捐赠的修正量",
        pattern=r"^/(?:捐赠修正|投喂修正|实际捐赠|实际总捐赠|donationfix)(?:\s+(?P<value>\S+))?$",
    )
    async def donation_adjust_command(
        self,
        ctx: Any = None,
        message: Any = None,
        stream_id: Optional[str] = None,
        chat_stream: Any = None,
        *_args: Any,
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        target_stream_id = _first_present(
            stream_id,
            _get_stream_id(ctx),
            _get_stream_id(message),
            _get_stream_id(chat_stream),
            _get_stream_id(kwargs),
        )
        config = self._get_config()
        if not _is_admin(config, ctx, message, kwargs):
            response = "你没有权限修正实际捐赠"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        words = ["捐赠修正", "投喂修正", "实际捐赠", "实际总捐赠", "donationfix"]
        token = _extract_command_token(message, kwargs, words)
        value, add, error = _parse_adjustment(token)
        if error:
            response = f"{error}\n用法：/捐赠修正 300（设定）或 /捐赠修正 -30（累加）或 /捐赠修正 清空"
            await _send_command_response(self.ctx, response, target_stream_id)
            return True, response, True
        if token:
            _set_ledger_adjustment("donation_adjustment", value, add=add)
        response = _describe_ledger_manual()
        await _send_command_response(self.ctx, response, target_stream_id)
        return True, response, True

    async def _send_report(self, ctx: Any, stream_id: Optional[str] = None) -> bool:
        config = self._get_config()
        mode = _normalize_mode(config.report.mode)
        data = await _collect_report_data(ctx, config)
        _apply_billing(config, data)
        _record_today_cost(data.total_cost)
        image = await _render_report_image(ctx, data, mode, config.report.title, ledger_enabled=config.ledger.enabled)
        extra_images = await _render_report_trend_image(ctx, config)
        fun = await _generate_fun_elements(ctx, config) if mode == REPORT_MODE_MAICHENFENG else None
        nickname = (config.report.nickname or "").strip() or (await _resolve_bot_nickname(ctx)) or "麦麦"
        nodes = _build_forward_nodes(
            data, image, mode, config, fun, nickname=nickname, extra_images=extra_images
        )
        if config.report.use_forward_message:
            sent = await _send_forward(ctx, nodes, stream_id)
        else:
            sent = await _send_plain_messages(ctx, nodes, stream_id)
        # BGM is disabled until sdk2.x provides a public send.audio capability.
        return sent

    async def _scheduler_loop(self) -> None:
        while True:
            config = self._get_config()
            await asyncio.sleep(_seconds_until(config.scheduler.time))
            try:
                await self._send_scheduled_reports()
            except Exception as exc:
                _log(self.ctx, "error", f"定时发送财报失败: {exc}")

    async def _send_scheduled_reports(self) -> None:
        config = self._get_config()
        group_ids = _config_list(config.scheduler.group_ids)
        private_ids = _config_list(config.scheduler.private_ids)
        if not group_ids and not private_ids:
            _log(self.ctx, "warning", "定时财报已启用，但没有配置目标群聊或私聊")
            return

        for group_id in group_ids:
            await self._send_scheduled_target("group", group_id)
        for user_id in private_ids:
            await self._send_scheduled_target("private", user_id)

    async def _send_scheduled_target(self, chat_type: str, target_id: str) -> None:
        stream_id = await _resolve_target_stream_id(self.ctx, chat_type, target_id)
        if not stream_id:
            _log(self.ctx, "error", f"定时发送财报失败: 无法解析 {chat_type} 目标 {target_id} 的 stream_id")
            return

        sent = await self._send_report(self.ctx, stream_id)
        if sent:
            _log(self.ctx, "info", f"定时财报已发送到 {chat_type} 目标 {target_id}")
        else:
            _log(self.ctx, "error", f"定时发送财报失败: {chat_type} 目标 {target_id} 发送返回失败")

    def _get_config(self) -> ExpensesSummaryConfig:
        try:
            config = self.config
        except RuntimeError:
            return self._fallback_config
        return config or self._fallback_config


async def _resolve_bot_nickname(ctx: Any) -> str:
    try:
        config_get = _get_path(ctx, "config.get")
        if callable(config_get):
            value = await _maybe_await(config_get("bot.nickname", ""))
            if value:
                return str(value).strip()
    except Exception:
        pass
    for path in ("config.bot.nickname", "config.bot.name", "bot.nickname", "bot.name", "self.nickname", "self.name", "sender.name"):
        try:
            value = _get_path(ctx, path)
            if value:
                return str(value).strip()
        except Exception:
            pass
    return ""


async def _collect_report_data(ctx: Any, config: Optional[ExpensesSummaryConfig] = None) -> ReportData:
    local = _resolve_statistics_api(ctx)
    if local is None:
        _log(ctx, "warning", "财报统计失败: statistics API 不可用")
    costs_raw = await _maybe_await(
        _call_first(local, ["model_trend"], days=1, bucket="hour", top_models=50, metric="cost")
    )
    requests_raw = await _maybe_await(
        _call_first(local, ["model_trend"], days=1, bucket="hour", top_models=50, metric="request")
    )
    messages_raw = await _maybe_await(
        _call_first(local, ["message_trend"], days=1, bucket="hour", top_chats=50)
    )

    model_costs = _merge_model_stats(None, costs_raw, requests_raw, today_only=True)
    total_requests = sum(item.requests for item in model_costs)
    native_total = sum(item.cost for item in model_costs)
    total_replies = _series_total(messages_raw, today_only=True)

    if total_requests <= 0:
        total_requests = _series_total(requests_raw, today_only=True)
    if native_total <= 0:
        native_total = _series_total(costs_raw, today_only=True)

    total_cost = native_total
    cost_note = ""
    usage_from_prices = False

    pricing = getattr(config, "pricing", None) if config is not None else None
    if pricing is not None and bool(getattr(pricing, "enabled", False)):
        db_path = _resolve_db_path()
        if db_path is None:
            cost_note = "未找到账单数据库，成本沿用麦麦原生口径"
        else:
            try:
                engine_total, per_name, note, warnings = await _report_cost_by_prices(ctx, config, db_path)
            except Exception as exc:
                engine_total, per_name, note, warnings = None, {}, "", [f"牌价计价异常: {exc}"]
            if engine_total is None:
                cost_note = _merge_cost_note("牌价缺失，成本沿用麦麦原生口径", "；".join(warnings))
            else:
                total_cost = engine_total
                for item in model_costs:
                    if item.name in per_name:
                        item.cost = per_name[item.name]
                cost_note = _merge_cost_note(note, "；".join(warnings))
                usage_from_prices = True

    return ReportData(
        date_text=datetime.now().strftime("%Y年%m月%d日"),
        total_requests=total_requests,
        total_replies=total_replies,
        total_cost=total_cost,
        model_costs=sorted(model_costs, key=lambda item: item.cost, reverse=True),
        cost_note=cost_note,
        usage_from_prices=usage_from_prices,
    )


def _add_months(d: date, months: int) -> date:
    """日期加 N 个月，日超目标月天数时取月末。"""
    total = d.year * 12 + (d.month - 1) + months
    y, m = divmod(total, 12)
    m += 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last))


def _subscription_period(today: date, renew_day: int) -> tuple[date, date]:
    """返回当前订阅周期 (起始日, 结束日)：以每月 renew_day 为边界，起始日当天开启新一期。

    续费日大于当月天数时取月末（如 2 月 31 号 → 2/28），下一期从下月实际续费日开始。
    """
    renew_day = max(1, min(int(renew_day or 15), 31))

    def actual_renew(y: int, m: int) -> date:
        return date(y, m, min(renew_day, calendar.monthrange(y, m)[1]))

    this = actual_renew(today.year, today.month)
    if today >= this:
        start = this
    else:
        prev = _add_months(date(today.year, today.month, 1), -1)
        start = actual_renew(prev.year, prev.month)
    nxt = _add_months(date(start.year, start.month, 1), 1)
    end = actual_renew(nxt.year, nxt.month)
    return start, end


_RATE_CACHE_FILENAME = "exchange_rate.json"
_RATE_API_TIMEOUT = 6

# 运行时数据目录：优先使用 MaiBot SDK 的 ctx.paths.data_dir（on_load 时注入），
# 未注入时回退到插件目录下的 data/，避免升级/重装时数据丢失。
_DATA_DIR: Optional[Path] = None


def _set_data_dir(path: Any) -> None:
    """设置运行时数据目录（由 on_load 从 ctx.paths.data_dir 注入）。"""
    global _DATA_DIR
    if path:
        _DATA_DIR = Path(str(path))


def _data_dir() -> Path:
    """返回当前数据目录。"""
    return _DATA_DIR or (Path(__file__).resolve().parent / "data")


def _migrate_legacy_data() -> None:
    """把旧版插件目录下 data/ 的运行时数据迁移到新的数据目录（仅首次，避免历史账本丢失）。"""
    data_dir = _data_dir()
    legacy_dir = Path(__file__).resolve().parent / "data"
    if legacy_dir == data_dir:
        return
    for name in (LEDGER_FILENAME, _RATE_CACHE_FILENAME):
        legacy = legacy_dir / name
        if legacy.exists() and not (data_dir / name).exists():
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(legacy, data_dir / name)
            except Exception:
                pass


def _rate_cache_path() -> Path:
    path = _data_dir() / _RATE_CACHE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _fetch_usd_cny_rate(on_date: Optional[date] = None) -> Optional[float]:
    """从公开 API 获取 USD→CNY 汇率；on_date 指定时取该历史日期牌价。失败返回 None。"""
    sources = []
    if on_date is not None:
        sources.append(
            (f"https://api.frankfurter.app/{on_date.isoformat()}?from=USD&to=CNY", "frankfurter-hist")
        )
    sources.append(("https://api.frankfurter.app/latest?from=USD&to=CNY", "frankfurter"))
    sources.append(("https://open.er-api.com/v6/latest/USD", "er-api"))
    for url, tag in sources:
        try:
            with urllib.request.urlopen(url, timeout=_RATE_API_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if tag == "er-api":
                rate = payload.get("rates", {}).get("CNY")
            else:
                rate = payload.get("rates", {}).get("CNY")
            if rate:
                value = float(rate)
                if 1.0 < value < 20.0:  # 合理性校验
                    return value
        except Exception:
            continue
    return None


def _get_exchange_rate(billing: Any, today: Optional[date] = None) -> float:
    """获得订阅计费用汇率：优先取续费日（本期起始日）快照，快照缺失/过期时自动获取并缓存，失败用配置兜底。"""
    today = today or date.today()
    fallback = float(getattr(billing, "exchange_rate", 0) or 0)
    try:
        cache_path = _rate_cache_path()
        cache = {}
        if cache_path.exists():
            try:
                cache = json.loads(cache_path.read_text("utf-8"))
            except Exception:
                cache = {}
        period_start, _period_end = _subscription_period(today, getattr(billing, "renew_day", 15))
        key = period_start.isoformat()
        cached_rate = cache.get(key)
        if isinstance(cached_rate, (int, float)) and cached_rate > 0:
            return float(cached_rate)
        # 无条件优先取续费日（本期起始日）的历史牌价，失败再试实时接口
        rate = _fetch_usd_cny_rate(period_start)
        if rate is None:
            rate = _fetch_usd_cny_rate()
        if rate and rate > 0:
            cache[key] = rate
            try:
                cache_path.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")
            except Exception:
                pass
            return rate
    except Exception:
        pass
    if fallback > 0:
        return fallback
    return 0.0


def _merge_cost_note(existing: str, new: str) -> str:
    """保留已有成本口径说明，把新的追加在后面，避免流程互相覆盖。"""
    first = str(existing or "").strip(" ；;")
    second = str(new or "").strip(" ；;")
    if first and second:
        return f"{first}；{second}"
    return first or second


def _apply_billing(config: ExpensesSummaryConfig, data: ReportData) -> None:
    """按计费模式调整财报成本口径（修改 data 的 total_cost / cost_note / 模型 subscribed）。"""
    billing = config.billing
    mode = str(billing.mode or "").strip().lower()
    if mode in ("", "usage", "pay_as_you_go", "按量"):
        return

    currency = str(billing.currency or "usd").strip().lower()
    renew_amount = float(getattr(billing, "renew_amount", 0) or 0)
    if renew_amount <= 0:
        return
    if currency == "cny":
        period_cny = renew_amount
        rate_text = ""
    elif currency == "usd":
        rate = _get_exchange_rate(billing)
        if rate <= 0:
            return
        period_cny = renew_amount * rate
        rate_text = f"（汇率 {rate:.4f}）"
    else:
        return

    today = date.today()
    period_start, period_end = _subscription_period(today, billing.renew_day)
    period_days = max(1, (period_end - period_start).days)
    period_cost = (period_cny / period_days) if billing.share_daily else period_cny
    if currency == "cny":
        spend_text = f"{period_cny:.2f} 元"
    else:
        spend_text = f"{renew_amount:g} USD{rate_text}≈{period_cny:.2f} 元"
    period_text = f"{period_start.strftime('%m月%d日')}~{period_end.strftime('%m月%d日')}（{period_days} 天）"
    spread_text = "按天均摊" if billing.share_daily else "整期计入"

    if mode in ("subscription", "订阅"):
        for item in data.model_costs:
            item.subscribed = True
        data.total_cost = period_cost
        data.cost_note = _merge_cost_note(
            data.cost_note, f"订阅口径：本期 {spend_text}，{period_text}，{spread_text}，今日成本 {period_cost:.4f} 元"
        )
        return

    if mode in ("hybrid", "混合"):
        keys = [str(k).strip().lower() for k in (billing.subscription_models or []) if str(k).strip()]
        for item in data.model_costs:
            if keys and any(k in str(item.name).lower() for k in keys):
                item.subscribed = True
                item.cost = 0.0
        usage_total = data.total_cost if data.usage_from_prices else sum(item.cost for item in data.model_costs)
        data.total_cost = period_cost + usage_total
        sub_count = sum(1 for item in data.model_costs if item.subscribed)
        data.cost_note = _merge_cost_note(
            data.cost_note,
            f"混合口径：本期订阅 {spend_text}，{period_text}，{spread_text}"
            + (f"；{sub_count} 个订阅模型不计按量，" if sub_count else "")
            + "其余按量计费。",
        )


def _resolve_statistics_api(ctx: Any) -> Any:
    for path in ("statistics.local", "statistics", "stats.local", "stats"):
        candidate = _get_path(ctx, path)
        if candidate is None:
            continue
        if all(callable(getattr(candidate, name, None)) for name in ("models", "model_trend", "message_trend")):
            return candidate
    return None


async def _generate_fun_elements(ctx: Any, config: ExpensesSummaryConfig) -> FunElements:
    configured_xiao_name = _pick_configured_text(config.fallback.xiao_names, "小麦")
    fallback = FunElements(
        xiao_name=configured_xiao_name,
        location=random.choice(config.fallback.locations or ["家里"]),
        went_to=_fallback_went_to(config.fallback.locations),
        poem=random.choice(config.fallback.poems or ["谢谢大家。"]),
    )
    llm = _get_path(ctx, "llm")
    generate = getattr(llm, "generate", None)
    if not callable(generate):
        _log(ctx, "warning", "财报文案模型调用失败: ctx.llm.generate 不可用，使用 fallback 素材")
        return fallback

    prompt = (
        "为模型调用财报生成三个短素材，只输出 JSON，不要解释。\n"
        "字段必须是：location、went_to、poem。\n"
        "location: 一个普通日常的地点（如家里、图书馆、教室），不要夸张。\n"
        "went_to: 按“我去了：地点、地点、地点、地点 回复群员信息。”格式输出，地点用普通日常地点，不要浮夸。\n"
        "poem: 一句40字以内朴实温和的短句。\n"
        "示例：{\"location\":\"图书馆\",\"went_to\":\"我去了：图书馆、教室、实验室、宿舍 回复群员信息。\",\"poem\":\"今天也是认真的一天。\"}"
    )
    try:
        llm_task = _get_llm_task(config)
        result = await _call_llm_generate(generate, prompt, llm_task)
    except Exception as exc:
        _log(ctx, "warning", f"财报文案模型调用失败，使用 fallback 素材: {exc}")
        return fallback

    text = _normalize_llm_text(result)
    if not text:
        _log(ctx, "warning", f"财报文案模型返回为空，使用 fallback 素材: {_summarize_value(result)}")
        return fallback
    values = _parse_fun_elements_text(text)
    if not values:
        _log(ctx, "warning", f"财报文案模型返回无法解析，使用 fallback 素材: {text[:120]}")
        return fallback
    _log(ctx, "info", f"财报文案模型调用成功，使用任务: {_get_llm_task(config)}")
    return FunElements(
        xiao_name=configured_xiao_name,
        location=values.get("location") or fallback.location,
        went_to=_normalize_went_to(values.get("went_to")) or fallback.went_to,
        poem=values.get("poem") or fallback.poem,
    )


async def _call_llm_generate(
    generate: Callable,
    prompt: str,
    llm_task: str,
    max_tokens: int = 180,
    temperature: float = 0.8,
) -> Any:
    call_specs = (
        ((), {"prompt": prompt, "model": llm_task, "temperature": temperature, "max_tokens": max_tokens}),
        ((), {"prompt": prompt, "model": llm_task, "temperature": temperature}),
        ((prompt,), {"model": llm_task, "temperature": temperature, "max_tokens": max_tokens}),
        ((prompt,), {"model": llm_task, "temperature": temperature}),
        ((prompt,), {"model": llm_task}),
    )
    last_type_error: Optional[TypeError] = None
    for args, kwargs in call_specs:
        try:
            return await _maybe_await(generate(*args, **kwargs))
        except TypeError as exc:
            last_type_error = exc
            continue
    if last_type_error:
        raise last_type_error
    return None


def _get_llm_task(config: ExpensesSummaryConfig) -> str:
    task = getattr(config.report, "llm_task", None)
    if not task:
        task = getattr(config.report, "llm_model", None)
    return str(task or "utils")


def _normalize_llm_text(result: Any) -> str:
    if isinstance(result, str):
        return result.strip()
    for key in ("response", "text", "content", "reply", "message", "result", "output"):
        value = _pick(result, key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = _normalize_llm_text(value)
            if nested:
                return nested
    return str(result or "").strip()


def _parse_fun_elements_text(text: str) -> dict[str, str]:
    json_values = _parse_fun_elements_json(text)
    if json_values:
        return json_values
    if _looks_like_json_text(text):
        return {}

    values: dict[str, str] = {}
    for line in str(text or "").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
        elif "：" in line:
            key, value = line.split("：", 1)
        else:
            continue
        normalized_key = key.strip().lower()
        clean_value = _clean_fun_value(value)
        if not clean_value:
            continue
        if "去了" in normalized_key or "went" in normalized_key:
            values["went_to"] = clean_value[:120]
        elif "地点" in normalized_key or "location" in normalized_key:
            values["location"] = clean_value[:40]
        elif "诗" in normalized_key or "句" in normalized_key or "poem" in normalized_key:
            values["poem"] = clean_value[:80]
    return values


def _parse_fun_elements_json(text: str) -> dict[str, str]:
    raw = str(text or "").strip()
    if not raw:
        return {}
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return _parse_fun_elements_jsonish(raw)
    if not isinstance(data, dict):
        return {}
    mappings = {
        "location": ("location", "地点"),
        "went_to": ("went_to", "去了", "went"),
        "poem": ("poem", "诗句", "短句"),
    }
    values: dict[str, str] = {}
    for target, keys in mappings.items():
        for key in keys:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                values[target] = _clean_fun_value(value)
                break
    return values


def _parse_fun_elements_jsonish(text: str) -> dict[str, str]:
    raw = str(text or "")
    mappings = {
        "location": ("location", "地点"),
        "went_to": ("went_to", "去了", "went"),
        "poem": ("poem", "诗句", "短句"),
    }
    values: dict[str, str] = {}
    for target, keys in mappings.items():
        for key in keys:
            match = re.search(
                rf'["“]?{re.escape(key)}["”]?\s*[:：]\s*["“](.*?)(?=["”]\s*[,，}}]|$)',
                raw,
                flags=re.DOTALL,
            )
            if match:
                value = _clean_fun_value(match.group(1))
                if value:
                    values[target] = value
                    break
    return values


def _looks_like_json_text(text: str) -> bool:
    raw = str(text or "").strip()
    return raw.startswith("{") or raw.startswith("```") or '"location"' in raw or "'location'" in raw


def _clean_fun_value(value: Any) -> str:
    text = str(value or "").strip()
    text = text.replace("\\n", " ").strip()
    text = text.strip(" \t\r\n`")
    text = text.strip('"“”\'‘’')
    text = text.strip(" \t\r\n,，:：")
    text = text.strip('"“”\'‘’')
    while text.endswith((",", "，", '"', "'", "”", "’")):
        text = text[:-1].strip()
    return text


def _pick_configured_text(values: list[str], fallback: str) -> str:
    choices = [str(item).strip() for item in (values or []) if str(item).strip()]
    return random.choice(choices) if choices else fallback


def _fallback_went_to(locations: list[str]) -> str:
    choices = list(dict.fromkeys(str(item).strip() for item in (locations or []) if str(item).strip()))
    if not choices:
        choices = ["家里", "图书馆", "教室", "自习室"]
    picked = random.sample(choices, k=min(4, len(choices)))
    return f"我去了：{'、'.join(picked)} 回复群员信息📱。"


def _normalize_went_to(text: Optional[str]) -> str:
    raw = _clean_fun_value(text)
    if not raw:
        return ""
    if "我去了：" not in raw:
        return raw[:120]

    prefix, rest = raw.split("我去了：", 1)
    suffix = ""
    for marker in (" 回复群员信息", "回复群员信息"):
        if marker in rest:
            rest, tail = rest.split(marker, 1)
            suffix_tail = _clean_fun_value(tail)
            suffix = f" 回复群员信息{suffix_tail}"
            break

    places = [_clean_fun_value(item) for item in rest.replace("，", "、").split("、")]
    places = [item for item in places if item]
    unique_places = list(dict.fromkeys(places))
    if not unique_places:
        return raw[:120]
    if not suffix:
        suffix = " 回复群员信息📱。"
    return f"{prefix}我去了：{'、'.join(unique_places[:4])}{suffix}"[:120]


def _summarize_value(value: Any) -> str:
    text = repr(value)
    return text[:240]


def _extract_updated_config(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Optional[ExpensesSummaryConfig]:
    for key in ("new_config", "config", "updated_config"):
        candidate = kwargs.get(key)
        if _looks_like_plugin_config(candidate):
            return candidate

    for candidate in reversed(args):
        if _looks_like_plugin_config(candidate):
            return candidate
    return None


def _looks_like_plugin_config(candidate: Any) -> bool:
    if candidate is None:
        return False
    if isinstance(candidate, ExpensesSummaryConfig):
        return True
    return all(hasattr(candidate, attr) for attr in ("report", "scheduler"))


def _merge_model_stats(
    models_raw: Any,
    costs_raw: Any,
    requests_raw: Any,
    today_only: bool = False,
) -> list[ModelCost]:
    merged: dict[str, ModelCost] = {}

    for item in _iter_items(models_raw):
        name = str(_pick(item, "model_name", "model", "name", default="未知模型"))
        stat = merged.setdefault(name, ModelCost(name=name))
        stat.requests += int(_pick_number(
            item,
            "requests",
            "request_count",
            "total_requests",
            "call_count",
            "calls",
            "count",
            "total",
        ))
        stat.replies += int(_pick_number(
            item,
            "replies",
            "reply",
            "reply_count",
            "total_replies",
            "response_count",
            "responses",
            "message_count",
            "messages",
        ))
        stat.cost += _pick_number(
            item,
            "cost",
            "total_cost",
            "amount",
            "total_amount",
            "price",
            "total_price",
        )

    for name, value in _series_values_by_label(costs_raw, today_only=today_only).items():
        stat = merged.setdefault(name, ModelCost(name=name))
        if stat.cost <= 0:
            stat.cost = value

    for name, value in _series_values_by_label(requests_raw, today_only=today_only).items():
        stat = merged.setdefault(name, ModelCost(name=name))
        if stat.requests <= 0:
            stat.requests = int(value)

    return [item for item in merged.values() if item.requests or item.replies or item.cost]


async def _render_report_image(ctx: Any, data: ReportData, mode: str, title: str, ledger_enabled: bool = True) -> Any:
    html_doc = _build_report_html(data, mode, title, ledger_enabled=ledger_enabled)
    renderer = _get_path(ctx, "render")
    html2png = getattr(renderer, "html2png", None)
    if callable(html2png):
        try:
            return await _maybe_await(
                html2png(
                    html_doc,
                    # full_page 仅在 selector==body 时生效，靠它才能按内容全高截图
                    selector="body",
                    viewport={"width": 900, "height": 480},
                    device_scale_factor=1.0,
                    full_page=True,
                )
            )
        except TypeError:
            return await _maybe_await(html2png(html_doc))
    return html_doc


def _build_report_html(data: ReportData, mode: str, title: str, ledger_enabled: bool = True) -> str:
    is_fun = mode == REPORT_MODE_MAICHENFENG
    page_title = "今日模型调用财报" if is_fun else title
    subtitle = "今日 0 点至当前的模型调用概览" if is_fun else "今日 0 点至当前的模型调用概览"
    rows = data.model_costs or [ModelCost(name="暂无模型记录")]
    max_cost = max([item.cost for item in rows] + [0.01])
    body_rows = "\n".join(
        _model_row_html(item, max_cost) for item in rows[:12]
    )

    ledger_block = ""
    net_footer = f"净收入：-{data.total_cost:.4f} 元。"
    cost_note_html = f'<div class="cost-note">{html.escape(data.cost_note)}</div>' if data.cost_note else ""
    if ledger_enabled:
        donation, cost, net = _ledger_summary()
        manual = _ledger_manual()
        est_donation, est_cost, _est_net = _ledger_estimated_summary()
        cost_adjust = float(manual.get("cost_adjustment") or 0.0)
        donation_adjust = float(manual.get("donation_adjustment") or 0.0)
        if donation > 0 or cost > 0:
            ledger_block = f"""
  <div class="ledger-strip">
    <div class="ledger-item"><div class="ledger-label">累计投喂</div><div class="ledger-value">{donation:.2f} 元</div></div>
    <div class="ledger-item"><div class="ledger-label">累计开销</div><div class="ledger-value">{cost:.2f} 元</div></div>
    <div class="ledger-item"><div class="ledger-label">净收入</div><div class="ledger-value">{net:+.2f} 元</div></div>
  </div>"""
        adjust_bits = []
        if cost_adjust:
            adjust_bits.append(f"开销＝估算 {est_cost:.2f} ＋ 人工修正 {cost_adjust:+.2f}")
        if donation_adjust:
            adjust_bits.append(f"投喂＝累计 {est_donation:.2f} ＋ 人工修正 {donation_adjust:+.2f}")
        if adjust_bits:
            ledger_block += f'\n  <div class="ledger-note">{"；".join(adjust_bits)}</div>'
        net_footer = f"净收入：{net:+.2f} 元（累计投喂 {donation:.2f} 元，累计开销 {cost:.2f} 元）。"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  width: 900px;
  font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
  color: #202124;
  background: linear-gradient(180deg, #ffffff 0%, #eef4f5 100%);
}}
.sheet {{
  padding: 54px;
}}
.head {{
  border-left: 10px solid #0f766e;
  padding-left: 24px;
  margin-bottom: 34px;
}}
.kicker {{
  font-size: 28px;
  color: #52605f;
  margin-bottom: 8px;
}}
h1 {{
  margin: 0;
  font-size: 54px;
  line-height: 1.14;
  letter-spacing: 0;
}}
.subtitle {{
  margin-top: 12px;
  font-size: 26px;
  color: #56616a;
}}
.metrics {{
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 18px;
  margin: 34px 0;
}}
.metric {{
  background: #ffffff;
  border: 1px solid #d9e3e4;
  border-radius: 8px;
  padding: 22px;
}}
.label {{
  font-size: 22px;
  color: #667478;
}}
.value {{
  margin-top: 10px;
  font-size: 38px;
  font-weight: 700;
  color: #0b3b3f;
}}
.section-title {{
  font-size: 30px;
  font-weight: 700;
  margin: 40px 0 18px;
}}
.row {{
  background: #ffffff;
  border: 1px solid #dce5e6;
  border-radius: 8px;
  padding: 18px 20px;
  margin-bottom: 12px;
}}
.row-top {{
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 18px;
}}
.model {{
  min-width: 0;
  overflow-wrap: anywhere;
  font-size: 24px;
  font-weight: 700;
}}
.cost {{
  flex: 0 0 auto;
  font-size: 24px;
  color: #0f766e;
  font-weight: 700;
}}
.bar {{
  height: 12px;
  margin: 14px 0 8px;
  border-radius: 99px;
  background: #dde7e8;
  overflow: hidden;
}}
.bar span {{
  display: block;
  height: 100%;
  background: #0f766e;
}}
.bar span.sub {{
  background: #b45309;
}}
.minor {{
  font-size: 20px;
  color: #657276;
}}
.footer {{
  margin-top: 36px;
  padding-top: 20px;
  border-top: 1px solid #cad7d8;
  font-size: 22px;
  color: #52605f;
}}
.ledger-strip {{
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 18px;
  margin: 34px 0 0;
  background: #0f766e;
  border-radius: 10px;
  padding: 20px 24px;
}}
.ledger-item {{
  text-align: center;
}}
.ledger-label {{
  font-size: 20px;
  color: #cfe8e5;
}}
.ledger-value {{
  margin-top: 6px;
  font-size: 34px;
  font-weight: 700;
  color: #ffffff;
}}
.ledger-note {{
  margin-top: 10px;
  font-size: 19px;
  color: #8a979b;
}}
.cost-note {{
  margin-top: 8px;
  font-size: 17px;
  line-height: 1.55;
  color: #8a979b;
}}
.cost.sub {{
  color: #b45309;
  font-size: 20px;
}}
</style>
</head>
<body>
<main class="sheet">
  <section class="head">
    <div class="kicker">{html.escape(data.date_text)}</div>
    <h1>{html.escape(page_title)}</h1>
    <div class="subtitle">{html.escape(subtitle)}</div>
  </section>
  <section class="metrics">
    <div class="metric"><div class="label">累计请求</div><div class="value">{data.total_requests}</div></div>
    <div class="metric"><div class="label">回复消息</div><div class="value">{int(data.total_replies)}</div></div>
    <div class="metric"><div class="label">回复成本</div><div class="value">{data.total_cost:.4f} 元</div>{cost_note_html}</div>
  </section>
  <div class="section-title">各模型回复成本</div>
  {body_rows}
  {ledger_block}
  <div class="footer">{net_footer} {"数据来自 MaiBot 本地统计接口。" if is_fun else "数据来自 MaiBot 本地统计接口。"}</div>
</main>
</body>
</html>"""


def _model_row_html(item: ModelCost, max_cost: float) -> str:
    width = max(4, min(100, int(item.cost / max_cost * 100)))
    detail = f"请求 {item.requests} 次"
    if item.replies > 0:
        detail += f" / 回复 {item.replies} 条"
    if item.subscribed:
        cost_html = '<div class="cost sub">订阅包</div>'
        span_class = ' class="sub"'
    else:
        cost_html = f'<div class="cost">{item.cost:.4f} 元</div>'
        span_class = ""
    return f"""<div class="row">
  <div class="row-top">
    <div class="model">{html.escape(item.name)}</div>
    {cost_html}
  </div>
  <div class="bar"><span{span_class} style="width:{width}%"></span></div>
  <div class="minor">{detail}</div>
</div>"""


def _build_forward_nodes(
    data: ReportData,
    image: Any,
    mode: str,
    config: ExpensesSummaryConfig,
    fun: Optional[FunElements] = None,
    nickname: str = "麦麦",
    extra_images: Optional[list[Any]] = None,
) -> list[dict[str, Any]]:
    opening = _build_opening(data, mode, config, fun)
    thanks = _build_thanks(data, config, fun)
    nodes = [
        _make_forward_node("text", opening, nickname=nickname),
        _image_node(image, nickname=nickname),
        *[_image_node(extra, nickname=nickname) for extra in (extra_images or [])],
        _make_forward_node("text", thanks, nickname=nickname),
    ]
    hint = _build_commands_hint(config)
    if hint:
        nodes.append(_make_forward_node("text", hint, nickname=nickname))
    return nodes


DEFAULT_COMMANDS_HINT = (
    "📖 可用指令（标「管理」的仅管理员可用）\n"
    "/今日财报　重新生成财报\n"
    "/消耗 [大屏|竖屏]　近 30 天消耗趋势与今日任务开销\n"
    "/账本　累计账本与今日明细\n"
    "/投喂史　历史投喂记录\n"
    "/记账 <金额> [备注]　记一笔投喂（管理）\n"
    "/财报模式 默认|麦晨风　切换财报风格（管理）\n"
    "/价格　查看官方牌价表（管理）\n"
    "更多（均管理）：/价格刷新　/价格确认　/价格否决　/消耗修正　/捐赠修正"
)


def _build_commands_hint(config: ExpensesSummaryConfig) -> str:
    """财报末尾的指令清单。可用 report.show_commands / report.commands_hint 控制。"""
    report = getattr(config, "report", None)
    if not bool(getattr(report, "show_commands", True)):
        return ""
    custom = str(getattr(report, "commands_hint", "") or "").strip()
    return custom or DEFAULT_COMMANDS_HINT


def _build_opening(
    data: ReportData,
    mode: str,
    config: ExpensesSummaryConfig,
    fun: Optional[FunElements] = None,
) -> str:
    if mode == REPORT_MODE_MAICHENFENG:
        xiao_name = fun.xiao_name if fun else random.choice(config.fallback.xiao_names or ["小麦"])
        location = fun.location if fun else random.choice(config.fallback.locations or ["家里"])
        went_to = fun.went_to if fun else _fallback_went_to(config.fallback.locations)
        template = str(config.fallback.opening_template or "").strip() or DEFAULT_MAICHENFENG_OPENING
        return _render_template(
            template,
            xiao_name=xiao_name,
            location=location,
            date_text=data.date_text,
            total_requests=data.total_requests,
            total_replies=int(data.total_replies),
            total_cost=f"{data.total_cost:.4f}",
            went_to=went_to,
        )
    template = config.report.default_opening or ReportConfig().default_opening
    return template.replace("{date}", data.date_text)


# 麦晨风模式内置默认文案（原版 1.0.2）。配置 fallback.opening_template / thanks_template 可覆盖。
DEFAULT_MAICHENFENG_OPENING = (
    "我是{xiao_name}，我在{location}向各位网友兼股东汇报"
    "{date_text}我在全网的收入情况。\n"
    "{date_text}收入再次创出历史新高📈✨\n"
    "我在{date_text}的税前总收入为：0万0元💸。其中：所有收入 0万0元。\n"
    "除广告收入和带货佣金外，在缴纳了约25%即 0万0元 的个人所得税之后，"
    "此为系统自动扣除，"
    "***不🙅‍♀️可🙅‍♀️能🙅‍♀️不🙅‍♀️交*** 😡💢（咬牙切齿😣），"
    "我的税后总收入为 0万0元🙃。\n\n"
    "🖕以上为我的收入情况，下面是我的支出情况👇\n\n"
    "{date_text}{went_to}"
)

DEFAULT_MAICHENFENG_THANKS = (
    "所以，{date_text}我的净收入为 -{total_cost} 元 📉😵💫。\n\n"
    "{xiao_name}一路走来，是因为屏幕前各位群友的支持🤝💛才有了不一样的人生🌟。\n"
    "{poem} 📜✨\n"
    "也正是你们的陪伴，给了我笃定前行的勇气💪🕊️。\n"
    "再次感谢各位群友的支持🙏尤其要感谢 {thanks_names} 的强力支持⚡🔥！\n"
    "以及所有群员的陪伴❤️ 再次谢谢大家🙇‍♂️🙇‍♀️！"
)


def _render_template(template: str, **values: str) -> str:
    """替换模板中的 {占位符}，未提供的占位符保留原样。"""
    result = template
    for key, value in values.items():
        result = result.replace("{" + key + "}", str(value))
    return result


def _build_thanks(
    data: ReportData,
    config: ExpensesSummaryConfig,
    fun: Optional[FunElements] = None,
) -> str:
    xiao_name = fun.xiao_name if fun else random.choice(config.fallback.xiao_names or ["小麦"])
    poem = fun.poem if fun else random.choice(config.fallback.poems or ["谢谢大家。"])
    template = str(config.fallback.thanks_template or "").strip() or DEFAULT_MAICHENFENG_THANKS

    if config.ledger.enabled:
        thanks_names_list, thanks_amounts_list = _ledger_thanks_parts()
        thanks_names = "、".join(thanks_names_list) or "每一位群友"
        thanks_amounts = "、".join(thanks_amounts_list) or "每一位群友"
        thanks_suffix = "等" if len(thanks_names_list) > 6 else ""
    else:
        names = [
            str(item).split("：")[0].strip()
            for item in (config.fallback.thanks_list or [])
            if str(item).strip()
        ]
        thanks_names = "、".join(names) or "每一位群友"
        thanks_amounts = "、".join(config.fallback.thanks_list or []) or "每一位群友"
        thanks_suffix = ""

    donation, cost, net = _ledger_summary()
    manual = _ledger_manual()
    adjust_mark = ""
    if float(manual.get("cost_adjustment") or 0.0) or float(manual.get("donation_adjustment") or 0.0):
        adjust_mark = "（含人工修正）"
    ledger_line = ""
    if config.ledger.enabled and (donation > 0 or cost > 0):
        ledger_line = (
            f"📊 累计账本：投喂 {donation:.2f} 元，开销 {cost:.2f} 元，"
            f"净收入 {net:+.2f} 元{adjust_mark}。\n\n"
        )

    return _render_template(
        template,
        date_text=data.date_text,
        total_cost=f"{data.total_cost:.4f}",
        xiao_name=xiao_name,
        poem=poem,
        thanks_names=thanks_names,
        thanks_amounts=thanks_amounts,
        thanks_suffix=thanks_suffix,
        ledger_line=ledger_line,
    )


# --------------------------------------------------------------------------- #
# 账本（JSON 记账）
# --------------------------------------------------------------------------- #

# ---------------------------------------------------------------------------
# v2.0.0 官方牌价引擎
#
# 麦麦自带的 statistics 能力只开放 request/cost/latency/total_tokens 四种口径，
# 拿不到「缓存命中 / 缓存未命中」的拆分，而命中价往往只有未命中价的几十分之一。
# 所以成本改为：直接只读 llm_usage 表 -> 按小时桶聚合 -> 套官方价带算钱。
# 抓取用确定性代码，解析用 LLM，校验与闸门放在两者之间。
# ---------------------------------------------------------------------------

PRICING_FILENAME = "prices.json"
PRICING_SCHEMA = 1
PRICING_HISTORY_LIMIT = 20

DEFAULT_PRICE_SOURCES: dict[str, dict[str, str]] = {
    "DeepSeek": {
        "label": "DeepSeek 官方（中文页，人民币计价）",
        "url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing",
    },
    "SiliconFlow": {
        "label": "硅基流动",
        "url": "https://siliconflow.cn/pricing",
    },
}

# 页面上的写法与本地模型名的对应提示，交给解析模型参考，避免它把价格接错模型
DEFAULT_MODEL_ALIASES: dict[tuple[str, str], list[str]] = {
    ("DeepSeek", "deepseek-v4-flash"): ["deepseek-flash", "DeepSeek-V4.1-Flash", "deepseek-v4-flash"],
    ("DeepSeek", "deepseek-v4-pro"): ["deepseek-v4-pro", "DeepSeek-V4-Pro"],
    ("DeepSeek", "deepseek-flash"): ["deepseek-flash", "DeepSeek-V4.1-Flash"],
    ("SiliconFlow", "deepseek-ai/DeepSeek-V4-Flash"): ["DeepSeek-V4-Flash", "deepseek-ai/DeepSeek-V4-Flash"],
    ("SiliconFlow", "Qwen/Qwen3.5-35B-A3B"): ["Qwen3.5-35B-A3B", "Qwen/Qwen3.5-35B-A3B"],
}

_PRICE_FETCH_TIMEOUT = 20
_PRICE_FETCH_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MaiBot-Expenses-Summary/2.0"
_PRICE_PAGE_MAX_CHARS = 16000
# 价格 JSON 比财报文案长得多，必须给足输出上限，否则会被截断成半截 JSON
_PRICE_LLM_MAX_TOKENS = 2400
_PRICE_LLM_TEMPERATURE = 0.2
# 命中关键词后向下多保留多少行：供应商一个模型的价格常跨多个时段/档位，窗口太小会把数字截掉
_PRICE_TRIM_LOOKAHEAD = 16
_PRICE_TARGET_LOOKBACK_DAYS = 30
_TZ_FALLBACK_OFFSETS = {"UTC": 0.0, "Asia/Shanghai": 8.0, "Asia/Tokyo": 9.0}


def _pricing_path() -> Path:
    path = _data_dir() / PRICING_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _empty_prices() -> dict[str, Any]:
    return {"schema": PRICING_SCHEMA, "active": None, "pending": None, "history": [], "ledger_rebuild": None}


def _load_prices() -> dict[str, Any]:
    path = _pricing_path()
    if not path.exists():
        return _empty_prices()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_prices()
    if not isinstance(data, dict):
        return _empty_prices()
    data.setdefault("schema", PRICING_SCHEMA)
    data.setdefault("active", None)
    data.setdefault("pending", None)
    data.setdefault("history", [])
    data.setdefault("ledger_rebuild", None)
    return data


def _save_prices(data: dict[str, Any]) -> None:
    _pricing_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _price_key(provider: str, model: str) -> str:
    return f"{str(provider).strip()}||{str(model).strip()}"


def _split_price_key(key: str) -> tuple[str, str]:
    provider, _, model = str(key).partition("||")
    return provider.strip(), model.strip()


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _active_price_models(prices: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    prices = prices if isinstance(prices, dict) else _load_prices()
    active = prices.get("active") or {}
    models = active.get("models") if isinstance(active, dict) else None
    return models if isinstance(models, dict) else {}


def _is_allowed_price_source_url(url: str) -> bool:
    """仅允许 https + 公网主机，拒绝本机、内网与保留地址。"""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _price_source_map(config: Any = None) -> dict[str, dict[str, str]]:
    """内置价格源 + 配置覆盖（配置格式：供应商=页面地址）。"""
    sources = {name: dict(meta) for name, meta in DEFAULT_PRICE_SOURCES.items()}
    overrides = _config_list(getattr(getattr(config, "pricing", None), "sources", None))
    for item in overrides:
        name, _, url = str(item).partition("=")
        name, url = name.strip(), url.strip()
        if not name or not url:
            continue
        if not _is_allowed_price_source_url(url):
            # 跳过非 https 或指向本机/内网/保留地址的覆盖项，保留内置源
            continue
        sources.setdefault(name, {"label": name})
        sources[name]["url"] = url
    return sources


# ---------------------------------------------------------------------------
# 抓取与解析
# ---------------------------------------------------------------------------


def _price_http_get(url: str, timeout: int = _PRICE_FETCH_TIMEOUT) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": _PRICE_FETCH_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        raw = resp.read()
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _price_rsc_model_lines(doc: str) -> str:
    """从 RSC（React Server Components）流式载荷中抽取模型价格行。

    部分供应商（如硅基流动）的定价页由 JS 渲染，模型与价格只存在于 <script>
    内的 RSC flight 数据里；直接去标签会把这些数据一并丢掉。这里还原 flight
    段落、展开 $段号 引用，产出「MODEL 名称 | 货币 | 分档价」紧凑行。
    """
    try:
        bs = chr(92)
        text = doc.replace(bs + '"', '"').replace(bs + "/", "/").replace(bs + "n", chr(10))
        segments: dict[str, str] = {}
        for line in text.splitlines():
            match = re.match(r"^([0-9a-f]{1,4}):(.*)$", line)
            if match and match.group(1) not in segments:
                segments[match.group(1)] = match.group(2).strip()
        if not segments:
            return ""

        def _expand(value: str, depth: int = 0) -> str:
            if depth > 3 or "$" not in value:
                return value

            def _replace(ref) -> str:
                target = segments.get(ref.group(1))
                return _expand(target, depth + 1) if target is not None else ref.group(0)

            return re.sub(r"[$]([0-9a-f]{1,4})", _replace, value, count=24)

        rows: list[str] = []
        for body in segments.values():
            if "modelName" not in body:
                continue
            expanded = _expand(body)
            name = re.search(r'"modelName":"([^"]+)"', expanded)
            if not name:
                continue
            currency = re.search(r'"currency":"([^"]*)"', expanded)
            rates = re.findall(
                r'[{]"price":"([^"]*)","specification":"([^"]*)","unitOfGood":"([^"]*)"[}]',
                expanded,
            )
            if rates:
                detail = "; ".join(
                    "%s=%s %s" % (spec, price, unit) for price, spec, unit in rates
                )
            else:
                price = re.search(r'"price":"([^"]*)"', expanded)
                detail = "price=%s" % (price.group(1) if price else "?")
            rows.append(
                "MODEL %s | %s | %s"
                % (name.group(1), currency.group(1) if currency else "", detail)
            )
        return chr(10).join(rows)
    except Exception:
        return ""


def _price_html_to_text(doc: str) -> str:
    text = re.sub(r"(?is)<script.*?</script>", " ", doc)
    text = re.sub(r"(?is)<style.*?</style>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", chr(10), text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines()]
    body = chr(10).join(line for line in lines if line)

    embedded = _price_rsc_model_lines(doc)
    if embedded:
        return (body + chr(10) + embedded).strip() if body else embedded
    return body


def _price_trim_for_targets(page_text: str, needles: list[str]) -> str:
    """控制嗂给模型的页面体量。

    页面去标签后如果本来就够短，整页递过去：供应商常把价格表放在离模型名很远的地方
    （如 DeepSeek 的文档页），按关键词开窗口反而会把真正的数字裁掉。
    """
    if len(page_text) <= _PRICE_PAGE_MAX_CHARS:
        return page_text
    clean = [item for item in needles if item]
    if not clean:
        return page_text[:_PRICE_PAGE_MAX_CHARS]
    lines = page_text.splitlines()
    lowered = [line.lower() for line in lines]
    keep: set[int] = set()
    for index, line in enumerate(lowered):
        if any(needle.lower() in line for needle in clean):
            for offset in range(0, _PRICE_TRIM_LOOKAHEAD):
                if index + offset < len(lines):
                    keep.add(index + offset)
    if not keep:
        return page_text[:_PRICE_PAGE_MAX_CHARS]
    return "\n".join(lines[i] for i in sorted(keep))[:_PRICE_PAGE_MAX_CHARS]


def _price_alias_hints(config: Any, provider: str, model: str) -> list[str]:
    hints = list(DEFAULT_MODEL_ALIASES.get((provider, model), []))
    if model not in hints:
        hints.append(model)
    return hints


def _build_price_prompt(
    source_label: str,
    url: str,
    targets: list[tuple[str, str]],
    aliases: dict[tuple[str, str], list[str]],
    page_text: str,
) -> str:
    rows = []
    for provider, model in targets:
        hints = aliases.get((provider, model)) or [model]
        rows.append(f"- {provider} :: {model}（页面上可能写作：{' / '.join(hints)}）")
    schema = (
        '{"models": {"<供应商>::<模型>": {"currency": "CNY或USD", '
        '"tiers": null或[输入token整数阈值升序], '
        '"bands": [{"tz": "Asia/Shanghai或UTC", "hours": null或[[起,止]], '
        '"weekdays": null或[0-6,周一为0], "tier": 0, '
        '"cache_hit": 数字, "cache_miss": 数字, "output": 数字}], "note": "可选"}}}'
    )
    return (
        f"你是价格数据提取器。下面是从「{source_label}」（{url}）抓到的页面文本。\n\n"
        "请为下列每一个「供应商 :: 模型」找出它的完整计费规则：\n"
        + "\n".join(rows)
        + "\n\n输出要求：\n"
        "1. 只输出 JSON，不要解释，不要 Markdown 代码块。\n"
        f"2. 结构必须是：{schema}\n"
        "3. 单价单位统一为「每 100 万 token 的价格」，照抄页面原始数字，不要换算币种。\n"
        "4. 分时段定价拆成多个 band：优惠时段写具体 hours，其余时段写 hours 为 null 的兜底 band，兜底 band 放最后。\n"
        "5. 页面没写缓存命中价时，cache_hit 填 0。\n"
        "6. tiers 为 null 表示不按输入长度分档；若按输入长度分档，tiers 填阈值升序数组，band 的 tier 标明档位（0 为最低档）。\n"
        "7. 页面上找不到的模型，直接从结果里省略，不要编造。\n\n"
        "页面文本：\n<<<\n"
        f"{page_text}\n>>>"
    )


def _parse_json_blob(text: str) -> Optional[dict]:
    if not text:
        return None
    candidate = str(text).strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```[a-zA-Z]*\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    for blob in (candidate, _slice_json_object(candidate)):
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except Exception:
            continue
        if isinstance(data, dict):
            return data
    return None


def _slice_json_object(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    return ""


def _coerce_price(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0 or number > 1e6:
        return None
    return number


def _normalize_bands(raw_bands: Any) -> list[dict[str, Any]]:
    bands: list[dict[str, Any]] = []
    if not isinstance(raw_bands, list):
        return bands
    for item in raw_bands:
        if not isinstance(item, dict):
            continue
        hit = _coerce_price(item.get("cache_hit"))
        miss = _coerce_price(item.get("cache_miss"))
        out = _coerce_price(item.get("output"))
        if hit is None or miss is None or out is None:
            continue
        hours = None
        raw_hours = item.get("hours")
        if isinstance(raw_hours, list):
            parsed: list[list[int]] = []
            for pair in raw_hours:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    try:
                        h0, h1 = int(pair[0]), int(pair[1])
                    except (TypeError, ValueError):
                        continue
                    if 0 <= h0 < h1 <= 24:
                        parsed.append([h0, h1])
            if raw_hours and not parsed:
                # 声明了时段却全部非法：直接丢弃，绝不允许降级成全时段兜底价
                continue
            hours = parsed or None
        weekdays = None
        raw_days = item.get("weekdays")
        if isinstance(raw_days, list):
            parsed_days = sorted(
                {int(day) for day in raw_days if isinstance(day, (int, float)) and 0 <= int(day) <= 6}
            )
            weekdays = parsed_days or None
        try:
            tier = max(0, int(item.get("tier", 0) or 0))
        except (TypeError, ValueError):
            tier = 0
        bands.append(
            {
                "tz": str(item.get("tz") or "Asia/Shanghai").strip() or "Asia/Shanghai",
                "hours": hours,
                "weekdays": weekdays,
                "tier": tier,
                "cache_hit": hit,
                "cache_miss": miss,
                "output": out,
            }
        )
    return bands


def _band_is_specific(band: dict[str, Any]) -> int:
    return 0 if (band.get("hours") or band.get("weekdays")) else 1


def _normalize_price_entry(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    currency = str(raw.get("currency") or "CNY").strip().upper()
    if currency not in {"CNY", "USD"}:
        currency = "CNY"
    bands = _normalize_bands(raw.get("bands"))
    if not bands:
        return None
    bands.sort(key=lambda band: (_band_is_specific(band), int(band.get("tier", 0) or 0)))
    tiers = None
    raw_tiers = raw.get("tiers")
    if isinstance(raw_tiers, list):
        parsed_tiers = sorted(
            {int(item) for item in raw_tiers if isinstance(item, (int, float)) and 0 < int(item) < 100_000_000}
        )
        tiers = parsed_tiers or None
    return {
        "currency": currency,
        "tiers": tiers,
        "bands": bands,
        "note": str(raw.get("note") or "").strip()[:200],
    }


def _normalize_model_payload(payload: Any, targets: list[tuple[str, str]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    raw_models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw_models, dict):
        return result
    allowed = {_price_key(provider, model) for provider, model in targets}
    for raw_key, raw_entry in raw_models.items():
        key = str(raw_key).strip().replace(" :: ", "||").replace("::", "||")
        if key not in allowed:
            continue
        entry = _normalize_price_entry(raw_entry)
        if entry:
            result[key] = entry
    return result


def _price_document(
    models: dict[str, Any],
    sources: dict[str, Any],
    *,
    generated_at: str,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    document = {
        "version": datetime.now().strftime("%Y%m%d-%H%M%S"),
        "generated_at": generated_at,
        "sources": sources,
        "models": models,
    }
    if extra:
        document.update(extra)
    return document


# ---------------------------------------------------------------------------
# 价格比对与闸门
# ---------------------------------------------------------------------------


def _band_hour_in_shanghai(tz_name: str, hour: int) -> int:
    """把某个时区的小时换算到 Asia/Shanghai，用于价带签名归一化。"""
    try:
        source = ZoneInfo(tz_name)
    except Exception:
        source = None
    target = None
    if ZoneInfo is not None:
        try:
            target = ZoneInfo("Asia/Shanghai")
        except Exception:
            target = None
    if source is None or target is None:
        # 没有 tzdata 时至少处理最常用的 UTC 偏移。
        if tz_name.upper() in ("UTC", "ETC/UTC"):
            return (hour + 8) % 24
        return hour
    try:
        base = datetime(2026, 1, 5, hour % 24, 0, tzinfo=source)
        return base.astimezone(target).hour
    except Exception:
        return hour


def _band_signature(band: dict[str, Any]) -> str:
    """生成与 tz 表达无关的价带签名（统一换算到上海时区）。"""
    tz_name = str(band.get("tz") or "Asia/Shanghai")
    hours = band.get("hours")
    weekdays = band.get("weekdays")
    tier = int(band.get("tier", 0) or 0)
    if not hours:
        return "all|{}|{}".format(weekdays, tier)
    converted: list[tuple[int, int]] = []
    for item in hours:
        try:
            h0, h1 = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        converted.append((_band_hour_in_shanghai(tz_name, h0), _band_hour_in_shanghai(tz_name, h1)))
    return "{}|{}|{}".format(sorted(converted), weekdays, tier)


def _flatten_price_points(models: Any, usd_rate: float = 0.0) -> dict[str, tuple[float, float, float]]:
    """将价格表展平为统一口径：汇率归一化 + 价带时间归一化。"""
    flat: dict[str, tuple[float, float, float]] = {}
    if not isinstance(models, dict):
        return flat
    rate_default = usd_rate if usd_rate > 0 else 7.2
    for key, entry in models.items():
        if not isinstance(entry, dict):
            continue
        currency = str(entry.get("currency", "CNY") or "CNY").upper()
        rate = rate_default if currency == "USD" else 1.0
        for band in entry.get("bands") or []:
            if not isinstance(band, dict):
                continue
            flat[f"{key}#{_band_signature(band)}"] = (
                float(band.get("cache_hit", 0) or 0) * rate,
                float(band.get("cache_miss", 0) or 0) * rate,
                float(band.get("output", 0) or 0) * rate,
            )
    return flat


def _compare_price_tables(
    old_models: Any, new_models: Any, usd_rate: float = 0.0
) -> tuple[float, list[str], list[str]]:
    old_flat = _flatten_price_points(old_models, usd_rate)
    new_flat = _flatten_price_points(new_models, usd_rate)
    structural: list[str] = []
    changes: list[str] = []
    for key in sorted(set(old_flat) - set(new_flat)):
        structural.append(f"消失 {key}")
    for key in sorted(set(new_flat) - set(old_flat)):
        structural.append(f"新增 {key}")
    max_percent = 0.0
    currency_changes: list[str] = []
    if isinstance(old_models, dict) and isinstance(new_models, dict):
        for key in sorted(set(old_models) & set(new_models)):
            old_entry = old_models.get(key) or {}
            new_entry = new_models.get(key) or {}
            if not isinstance(old_entry, dict) or not isinstance(new_entry, dict):
                continue
            old_currency = str(old_entry.get("currency", "CNY") or "CNY").upper()
            new_currency = str(new_entry.get("currency", "CNY") or "CNY").upper()
            if old_currency != new_currency:
                currency_changes.append(
                    f"{key} 币种 {old_currency} → {new_currency}（已按汇率折算比较）"
                )
    changes = currency_changes + changes
    for key in sorted(set(old_flat) & set(new_flat)):
        for label, before, after in zip(
            ("缓存命中", "缓存未命中", "输出"), old_flat[key], new_flat[key]
        ):
            if before <= 0 and after <= 0:
                continue
            base = before if before > 0 else after
            percent = abs(after - before) / base * 100 if base else 0.0
            if percent > 0.5:
                changes.append(f"{key} {label} {before:g} → {after:g}（{percent:+.1f}%）")
            max_percent = max(max_percent, percent)
    return max_percent, structural, changes


# ---------------------------------------------------------------------------
# 账单读取与计价
# ---------------------------------------------------------------------------


def _resolve_db_path() -> Optional[Path]:
    candidates: list[Path] = []
    try:
        candidates.append(Path(_data_dir()).parents[1] / "MaiBot.db")
    except Exception:
        pass
    try:
        candidates.append(Path(__file__).resolve().parents[2] / "data" / "MaiBot.db")
    except Exception:
        pass
    for candidate in candidates:
        try:
            if candidate.exists() and candidate.stat().st_size > 0:
                return candidate
        except Exception:
            continue
    return None


_USAGE_REQUIRED_COLUMNS = (
    "timestamp",
    "model_name",
    "model_api_provider_name",
    "prompt_tokens",
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
    "completion_tokens",
    "cost",
)


def _usage_schema_ok(connection: Any) -> bool:
    """校验宿主 llm_usage 表是否包含本插件依赖的列，缺列时优雅降级。"""
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(llm_usage)").fetchall()}
    except Exception:
        return False
    return all(name in columns for name in _USAGE_REQUIRED_COLUMNS)


def _open_usage_db(db_path: Path) -> Any:
    # mode=ro 让「只读」由 SQLite 打开层把住（写语句直接报错），
    # 不只依赖 PRAGMA query_only；与 README 里的描述保持一致。
    uri = "file:///" + db_path.as_posix().lstrip("/") + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    connection.execute("PRAGMA query_only = 1")
    return connection


def _build_tier_expression(models: Any) -> tuple[str, list[Any]]:
    """按模型的输入长度档位生成 CASE 表达式，返回 (SQL 片段, 参数)。"""
    branches: list[str] = []
    params: list[Any] = []
    if not isinstance(models, dict):
        return "0 AS tier", params
    for key, entry in models.items():
        tiers = entry.get("tiers") if isinstance(entry, dict) else None
        if not tiers:
            continue
        _provider, model = _split_price_key(key)
        if not model:
            continue
        for index in range(len(tiers), 0, -1):
            branches.append("WHEN model_name = ? AND prompt_tokens >= ? THEN " + str(index))
            params.extend([model, int(tiers[index - 1])])
    if not branches:
        return "0 AS tier", params
    return "CASE " + " ".join(branches) + " ELSE 0 END AS tier", params


def _query_usage(db_path: Path, start_text: str, end_text: str, models: Any) -> Optional[list[dict[str, Any]]]:
    tier_sql, tier_params = _build_tier_expression(models)
    sql = (
        "SELECT strftime('%Y-%m-%d %H', timestamp) AS bucket, "
        "model_name, model_assign_name, model_api_provider_name AS provider, "
        + tier_sql
        + ", COUNT(*) AS reqs, SUM(prompt_tokens) AS pt, "
        "SUM(prompt_cache_hit_tokens) AS hit, SUM(prompt_cache_miss_tokens) AS miss, "
        "SUM(completion_tokens) AS out, SUM(cost) AS native_cost "
        "FROM llm_usage WHERE timestamp >= ? AND timestamp < ? "
        "GROUP BY bucket, model_name, provider, tier"
    )
    try:
        connection = _open_usage_db(db_path)
    except Exception:
        return None
    if not _usage_schema_ok(connection):
        try:
            connection.close()
        except Exception:
            pass
        return None
    try:
        cursor = connection.execute(sql, (*tier_params, start_text, end_text))
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception:
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _query_target_models(db_path: Path, days: int = _PRICE_TARGET_LOOKBACK_DAYS) -> Optional[dict[str, list[str]]]:
    """返回 provider -> 模型名列表；读取失败返回 None（区别于「确实没有记录」的空字典）。"""
    start_text = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    sql = (
        "SELECT DISTINCT model_api_provider_name AS provider, model_name AS model "
        "FROM llm_usage WHERE timestamp >= ?"
    )
    targets: dict[str, list[str]] = {}
    try:
        connection = _open_usage_db(db_path)
    except Exception:
        return None
    if not _usage_schema_ok(connection):
        try:
            connection.close()
        except Exception:
            pass
        return None
    try:
        cursor = connection.execute(sql, (start_text,))
        for provider, model in cursor.fetchall():
            provider_text = str(provider or "").strip()
            model_text = str(model or "").strip()
            if not provider_text or not model_text:
                continue
            targets.setdefault(provider_text, [])
            if model_text not in targets[provider_text]:
                targets[provider_text].append(model_text)
    except Exception:
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass
    return targets


def _parse_bucket_datetime(bucket: Any) -> Optional[datetime]:
    text = str(bucket or "").strip()
    for fmt in ("%Y-%m-%d %H", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except Exception:
            continue
    return None


def _band_local_parts(dt_naive: datetime, tz_name: str) -> tuple[int, int]:
    """把账本里的本地时间换算到价带时区，返回 (周一为 0 的星期, 小时)。"""
    name = (tz_name or "").strip() or "Asia/Shanghai"
    target = None
    if ZoneInfo is not None:
        try:
            target = ZoneInfo(name)
        except Exception:
            target = None
    if target is not None:
        try:
            converted = dt_naive.replace(tzinfo=datetime.now().astimezone().tzinfo).astimezone(target)
            return converted.weekday(), converted.hour
        except Exception:
            pass
    local_offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    target_offset = timedelta(hours=_TZ_FALLBACK_OFFSETS.get(name, 8.0))
    converted = dt_naive - local_offset + target_offset
    return converted.weekday(), converted.hour


# ---------------------------------------------------------------------------
# 中国法定节假日与调休
#
# 官方牌价里的「高峰时段」只算工作日：周一至周五 9:00-12:00 / 14:00-18:00，
# 且不含中国法定节假日。只看 weekday 会把春节、国庆这种长假的白天按高峰计价，
# 反之调休补班的周末本该算高峰却被当成空闲。这里按年拉一份官方放假日历。
# ---------------------------------------------------------------------------

_HOLIDAY_CACHE_FILENAME = "holidays.json"
_HOLIDAY_SCHEMA = 1
_HOLIDAY_REFRESH_DAYS = 7
_HOLIDAY_REQUEST_GAP = 5.0
_HOLIDAY_MEMO: dict[int, dict[str, Any]] = {}


def _holiday_cache_path() -> Path:
    path = _data_dir() / _HOLIDAY_CACHE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load_holidays() -> dict[str, Any]:
    empty = {"schema": _HOLIDAY_SCHEMA, "years": {}}
    path = _holiday_cache_path()
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    if not isinstance(data.get("years"), dict):
        data["years"] = {}
    return data


def _save_holidays(data: dict[str, Any]) -> None:
    try:
        _holiday_cache_path().write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _parse_apihubs_holidays(text: str) -> dict[str, Any]:
    """apihubs 返回全年每日 workday 标记，天然带调休。"""
    payload = json.loads(text)
    rows = ((payload.get("data") or {}).get("list")) or []
    rest: list[str] = []
    work: list[str] = []
    for row in rows:
        try:
            stamp = int(row.get("date"))
            day = date(stamp // 10000, (stamp // 100) % 100, stamp % 100)
            workday = int(row.get("workday") or 0)
        except (TypeError, ValueError):
            continue
        if workday == 2 and day.weekday() <= 4:
            rest.append(day.isoformat())
        elif workday == 1 and day.weekday() >= 5:
            work.append(day.isoformat())
    if not rest and not work:
        raise ValueError("节假日数据为空")
    return {
        "source": "apihubs",
        "rest": sorted(set(rest)),
        "work": sorted(set(work)),
        "fetched_at": _now_text(),
    }


def _parse_nager_holidays(text: str) -> dict[str, Any]:
    """nager.date 只给节日当天，没有调休；只能削掉落在工作日的节日。"""
    payload = json.loads(text)
    rest: list[str] = []
    for item in payload if isinstance(payload, list) else []:
        try:
            day = date.fromisoformat(str(item.get("date")))
        except (TypeError, ValueError):
            continue
        if day.weekday() <= 4:
            rest.append(day.isoformat())
    if not rest:
        raise ValueError("节假日数据为空")
    return {
        "source": "nager",
        "rest": sorted(set(rest)),
        "work": [],
        "fetched_at": _now_text(),
    }


def _fetch_holiday_calendar(year: int, source: str, fallback: str) -> Optional[dict[str, Any]]:
    """抓取某年的放假日历；主源失败依次退备用源，全失败返回 None。"""
    candidates = (
        (str(source or "").replace("{year}", str(year)), _parse_apihubs_holidays),
        (str(fallback or "").replace("{year}", str(year)), _parse_nager_holidays),
    )
    for url, parser in candidates:
        if not url or "{year}" in url:
            continue
        if not _is_allowed_price_source_url(url):
            continue
        parsed: Optional[dict[str, Any]] = None
        for attempt in range(2):
            try:
                parsed = parser(_price_http_get(url, timeout=15))
            except Exception:
                parsed = None
            if parsed is not None:
                break
            # 免费接口限频较严，隔几秒再试；仍失败才换备用源
            if attempt == 0:
                time.sleep(3.0)
        if parsed is None:
            continue
        parsed["year"] = year
        return parsed
    return None


def _ensure_holiday_calendar(config: Any) -> list[int]:
    """确保当年与次年的日历可用；返回本次真正更新过的年份。"""
    pricing = getattr(config, "pricing", None)
    if pricing is None or not bool(getattr(pricing, "holiday_aware", True)):
        return []
    today = datetime.now().date()
    wanted = (today.year, today.year + 1)
    source = str(getattr(pricing, "holiday_source", "") or "")
    fallback = str(getattr(pricing, "holiday_fallback_source", "") or "")
    data = _load_holidays()
    years = data.setdefault("years", {})
    refreshed: list[int] = []
    for year in wanted:
        cached = years.get(str(year)) if isinstance(years.get(str(year)), dict) else None
        if cached:
            stamp = str(cached.get("fetched_at") or "")
            # 备用源只给节日当天、不含调休，只缓存一天，隔天重试主源
            ttl = 1 if str(cached.get("source") or "") == "nager" else _HOLIDAY_REFRESH_DAYS
            age = None
            try:
                age = (datetime.now() - datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")).days
            except Exception:
                age = None
            if age is not None and 0 <= age < ttl and (cached.get("rest") or cached.get("work")):
                continue
        parsed = _fetch_holiday_calendar(year, source, fallback)
        # 每年一次请求，之间留出间隔，避开免费接口的限频
        time.sleep(_HOLIDAY_REQUEST_GAP)
        if parsed is None:
            continue
        years[str(year)] = parsed
        refreshed.append(year)
    if refreshed:
        _save_holidays(data)
        _HOLIDAY_MEMO.clear()
    return refreshed


def _holiday_state(day: date) -> Optional[str]:
    """返回该日的调休状态：work（补班）/ rest（放假）/ None（无数据，按星期判断）。"""
    entry = _HOLIDAY_MEMO.get(day.year)
    if entry is None:
        stored = (_load_holidays().get("years") or {}).get(str(day.year))
        if not isinstance(stored, dict):
            return None
        entry = {
            "rest": set(stored.get("rest") or []),
            "work": set(stored.get("work") or []),
        }
        _HOLIDAY_MEMO[day.year] = entry
    stamp = day.isoformat()
    if stamp in entry["work"]:
        return "work"
    if stamp in entry["rest"]:
        return "rest"
    return None


def _select_band(bands: Any, dt_naive: datetime, tier: int) -> Optional[dict[str, Any]]:
    for band in bands or []:
        if not isinstance(band, dict):
            continue
        if int(band.get("tier", 0) or 0) != tier:
            continue
        weekday, hour = _band_local_parts(dt_naive, str(band.get("tz") or "Asia/Shanghai"))
        days = band.get("weekdays")
        if days:
            day_set = {int(d) for d in days if isinstance(d, (int, float, str)) and str(d).lstrip("-").isdigit()}
            # 只写周一~周五的价带就是「工作日带」：节假日跳过，调休补班日当工作日
            workday_band = bool(day_set) and day_set <= {0, 1, 2, 3, 4}
            state = _holiday_state(dt_naive.date()) if workday_band else None
            if state == "rest":
                continue
            if state != "work" and weekday not in days:
                continue
        hours = band.get("hours")
        if hours and not any(int(h0) <= hour < int(h1) for h0, h1 in hours):
            continue
        return band
    return None


# 重算逻辑的版本号：升位后会在下次插件加载时自动重算一次账本，用于修正口径缺陷
_REBUILD_VERSION = 3


def _compute_cost_range(
    db_path: Path,
    models: Any,
    start_text: str,
    end_text: str,
    billing: Any = None,
    exclude_keywords: Optional[list[str]] = None,
) -> tuple[Optional[float], dict[str, float], dict[str, float], list[str]]:
    """返回 (总成本, 按模型, 按天, 警告)。金额单位人民币。"""
    warnings: list[str] = []
    rows = _query_usage(db_path, start_text, end_text, models)
    if rows is None:
        return None, {}, {}, ["无法读取账单数据库"]

    total = 0.0
    per_model: dict[str, float] = {}
    per_day: dict[str, float] = {}
    missing: set[str] = set()
    usd_rate = 0.0

    for row in rows:
        provider = str(row.get("provider") or "")
        model = str(row.get("model_name") or "")
        try:
            tier = int(row.get("tier") or 0)
        except (TypeError, ValueError):
            tier = 0
        native = float(row.get("native_cost") or 0.0)
        hit = float(row.get("hit") or 0.0)
        miss = float(row.get("miss") or 0.0)
        out = float(row.get("out") or 0.0)
        prompt_tokens = float(row.get("pt") or 0.0)
        if hit + miss <= 0 and prompt_tokens > 0:
            miss = prompt_tokens
        key = _price_key(provider, model)
        # 订阅模型不计按量（与 hybrid 口径一致）。
        # 注意：订阅关键词（如 -go）往往只出现在别名里，账单表的 model_name 是真实模型名，
        # 所以要把供应商 / 真实模型名 / 别名三者拼起来匹配，否则排除会静默失效。
        if exclude_keywords:
            identity = "{}|{}|{}".format(provider, model, row.get("model_assign_name") or "")
            if any(word and word in identity for word in exclude_keywords):
                continue
        entry = models.get(key) if isinstance(models, dict) else None
        day_key = str(row.get("bucket") or "")[:10]

        cost = None
        if isinstance(entry, dict) and entry.get("bands"):
            moment = _parse_bucket_datetime(row.get("bucket"))
            band = _select_band(entry.get("bands"), moment, tier) if moment is not None else None
            if band is not None:
                cost = (
                    hit / 1_000_000 * float(band.get("cache_hit", 0) or 0)
                    + miss / 1_000_000 * float(band.get("cache_miss", 0) or 0)
                    + out / 1_000_000 * float(band.get("output", 0) or 0)
                )
                if str(entry.get("currency", "CNY")).upper() == "USD":
                    if usd_rate <= 0:
                        usd_rate = _get_exchange_rate(billing) if billing is not None else 0.0
                        if usd_rate <= 0:
                            usd_rate = float(getattr(billing, "exchange_rate", 0) or 0) or 7.2
                    cost *= usd_rate
            else:
                missing.add(f"{provider}/{model}（无匹配价带）")

        if cost is None:
            cost = native
            missing.add(f"{provider}/{model}")

        total += cost
        per_model[key] = per_model.get(key, 0.0) + cost
        if day_key:
            per_day[day_key] = per_day.get(day_key, 0.0) + cost

    if missing:
        warnings.append("未匹配到牌价，按麦麦原生 cost 兜底：" + "、".join(sorted(missing)[:8]))
    return total, per_model, per_day, warnings


# ---------------------------------------------------------------------------
# 近期消耗分析（/消耗）
#
# 与今日财报的区别：财报看「今天按模型」，这里看「近 N 天按天」与「今天按任务」。
# task_name 才是开销的真正动因（planner 一次决策就吃掉大半），按模型分只能说明
# 用了哪个渠道，不能回答「钱花在哪些环节」。
# ---------------------------------------------------------------------------

_TREND_TASK_LABELS = {
    "planner": "决策规划",
    "replyer": "生成回复",
    "expression_use": "表达选择",
    "learner": "表达学习",
    "mid_memory": "中期记忆",
    "memory": "长期记忆",
    "utils": "工具调用",
    "vlm": "图像理解",
    "emoji": "表情选择",
    "emoji.see": "表情识别",
    "image": "图片理解",
    "embedding": "向量嵌入",
    "asr": "语音识别",
    "tts": "语音合成",
    "subscription": "订阅分摊",
    "other": "其他",
}

_TREND_LAYOUT_WIDTH = {LAYOUT_PORTRAIT: 750, LAYOUT_WIDE: 1400}


def _task_display_label(name: str) -> str:
    key = str(name or "").strip().lower()
    if not key:
        return "其他"
    return _TREND_TASK_LABELS.get(key, str(name).strip())


def _layout_width(layout: str) -> int:
    return _TREND_LAYOUT_WIDTH.get(_normalize_layout(layout), _TREND_LAYOUT_WIDTH[LAYOUT_PORTRAIT])


def _trend_task_expression(connection: Any) -> str:
    """按当前表结构选任务维度的 SQL 片段。

    task_name / request_type 都不是插件 API 承诺的公开列，宿主改表时不能直接报错，
    缺列就退一层：task_name → request_type → 无任务维度（仍然能出趋势图）。
    """
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(llm_usage)").fetchall()}
    except Exception:
        columns = set()
    if "task_name" in columns and "request_type" in columns:
        return "COALESCE(NULLIF(task_name, ''), NULLIF(request_type, ''), '') AS task"
    if "task_name" in columns:
        return "COALESCE(NULLIF(task_name, ''), '') AS task"
    if "request_type" in columns:
        return "COALESCE(NULLIF(request_type, ''), '') AS task"
    return "'' AS task"


def _query_usage_breakdown(
    db_path: Path,
    start_text: str,
    end_text: str,
    models: Any,
) -> Optional[list[dict[str, Any]]]:
    """按 (小时, 任务, 模型) 聚合账单。

    粒度保持到小时，因为 DeepSeek 这类模型有峰谷两档价，按天聚合会让
    _select_band 拿到零点那个时刻去选价带，白天的高峰时段会被误按空闲价算。
    """
    tier_sql, tier_params = _build_tier_expression(models)
    try:
        connection = _open_usage_db(db_path)
    except Exception:
        return None
    if not _usage_schema_ok(connection):
        try:
            connection.close()
        except Exception:
            pass
        return None
    sql = (
        "SELECT strftime('%Y-%m-%d %H', timestamp) AS bucket, "
        + _trend_task_expression(connection)
        + ", model_name, model_assign_name, model_api_provider_name AS provider, "
        + tier_sql
        + ", COUNT(*) AS reqs, SUM(prompt_tokens) AS pt, "
        "SUM(prompt_cache_hit_tokens) AS hit, SUM(prompt_cache_miss_tokens) AS miss, "
        "SUM(completion_tokens) AS out, SUM(total_tokens) AS tokens, SUM(cost) AS native_cost "
        "FROM llm_usage WHERE timestamp >= ? AND timestamp < ? "
        "GROUP BY bucket, task, model_name, model_assign_name, provider, tier"
    )
    try:
        cursor = connection.execute(sql, (*tier_params, start_text, end_text))
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception:
        return None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _row_cost_from_prices(
    row: dict[str, Any],
    models: Any,
    billing: Any,
    rate_cache: dict[str, float],
) -> Optional[float]:
    """用牌价算一行的成本；没有可用牌价时返回 None，由调用方退回原生 cost。"""
    provider = str(row.get("provider") or "")
    model = str(row.get("model_name") or "")
    entry = models.get(_price_key(provider, model)) if isinstance(models, dict) else None
    if not isinstance(entry, dict) or not entry.get("bands"):
        return None
    try:
        tier = int(row.get("tier") or 0)
    except (TypeError, ValueError):
        tier = 0
    hit = float(row.get("hit") or 0)
    miss = float(row.get("miss") or 0)
    out = float(row.get("out") or 0)
    prompt_tokens = float(row.get("pt") or 0)
    if hit + miss <= 0 and prompt_tokens > 0:
        miss = prompt_tokens
    moment = _parse_bucket_datetime(row.get("bucket"))
    if moment is None:
        return None
    band = _select_band(entry.get("bands"), moment, tier)
    if band is None:
        return None
    cost = (
        hit / 1_000_000 * float(band.get("cache_hit", 0) or 0)
        + miss / 1_000_000 * float(band.get("cache_miss", 0) or 0)
        + out / 1_000_000 * float(band.get("output", 0) or 0)
    )
    if str(entry.get("currency", "CNY")).upper() == "USD":
        rate = float(rate_cache.get("rate", 0.0) or 0.0)
        if rate <= 0:
            rate = _get_exchange_rate(billing) if billing is not None else 0.0
            if rate <= 0:
                rate = float(getattr(billing, "exchange_rate", 0) or 0) or 7.2
            rate_cache["rate"] = rate
        cost *= rate
    return cost


def _collect_trend_data(config: Any) -> TrendData:
    """collection 阶段：拉近 N 天按天成本与今日按任务成本。"""
    trend_config = getattr(config, "trend", None)
    days_count = int(getattr(trend_config, "days", 30) or 30)
    days_count = max(3, min(days_count, 90))
    top_tasks = int(getattr(trend_config, "top_tasks", 6) or 6)
    top_tasks = max(1, min(top_tasks, 12))

    today = date.today()
    first_day = today - timedelta(days=days_count - 1)
    day_map: dict[str, TrendDay] = {}
    for offset in range(days_count):
        key = (first_day + timedelta(days=offset)).strftime("%Y-%m-%d")
        day_map[key] = TrendDay(day=key)
    today_key = today.strftime("%Y-%m-%d")
    week_start_key = (today - timedelta(days=6)).strftime("%Y-%m-%d")

    db_path = _resolve_db_path()
    if db_path is None:
        return TrendData(days=list(day_map.values()), note="未找到账单数据库")

    pricing = getattr(config, "pricing", None)
    models: dict[str, Any] = {}
    if pricing is not None and bool(getattr(pricing, "enabled", False)):
        try:
            models = _active_price_models() or {}
        except Exception:
            models = {}

    rows = _query_usage_breakdown(
        db_path,
        first_day.strftime("%Y-%m-%d 00:00:00"),
        (today + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00"),
        models,
    )
    if rows is None:
        return TrendData(days=list(day_map.values()), note="账单数据库不可读，消耗统计已跳过")

    billing = getattr(config, "billing", None)
    exclude = _subscription_keywords(config)
    rate_cache: dict[str, float] = {"rate": 0.0}
    task_map: dict[str, TaskCost] = {}
    week_task_map: dict[str, TaskCost] = {}
    missing: set[str] = set()
    total = 0.0
    total_requests = 0
    today_hit = 0
    today_miss = 0
    today_out = 0

    def _task_bucket(store: dict[str, TaskCost], name: str) -> TaskCost:
        item = store.get(name)
        if item is None:
            item = TaskCost(name=name, label=_task_display_label(name))
            store[name] = item
        return item

    for row in rows:
        provider = str(row.get("provider") or "")
        model = str(row.get("model_name") or "")
        requests = int(row.get("reqs") or 0)
        native = float(row.get("native_cost") or 0.0)
        bucket = str(row.get("bucket") or "")
        day_key = bucket[:10]
        total_requests += requests
        if exclude:
            identity = "{}|{}|{}".format(provider, model, row.get("model_assign_name") or "")
            if any(word and word in identity for word in exclude):
                continue
        cost = _row_cost_from_prices(row, models, billing, rate_cache)
        if cost is None:
            cost = native
            if models:
                missing.add(f"{provider}/{model}")
        total += cost
        day = day_map.get(day_key)
        if day is not None:
            day.cost += cost
            day.requests += requests
        task_name = str(row.get("task") or "").strip()
        if day_key == today_key:
            task = _task_bucket(task_map, task_name)
            task.cost += cost
            task.requests += requests
            today_hit += int(row.get("hit") or 0)
            today_miss += int(row.get("miss") or 0)
            today_out += int(row.get("out") or 0)
        if day_key >= week_start_key:
            week_task = _task_bucket(week_task_map, task_name)
            week_task.cost += cost
            week_task.requests += requests

    # 订阅口径：每天补上订阅费日均，与今日财报的总成本口径保持一致
    today_day = day_map.get(today_key)
    for day in day_map.values():
        extra = _daily_subscription_cost(config, day.day)
        if not extra:
            continue
        day.cost += extra
        total += extra
        if day.day == today_key:
            _task_bucket(task_map, "subscription").cost += extra
        if day.day >= week_start_key:
            _task_bucket(week_task_map, "subscription").cost += extra

    tasks = [item for item in task_map.values() if item.cost > 0]
    tasks.sort(key=lambda item: (-item.cost, -item.requests))
    if len(tasks) > top_tasks:
        rest = tasks[top_tasks:]
        tasks = tasks[:top_tasks] + [
            TaskCost(
                name="other",
                label=_task_display_label("other"),
                cost=sum(item.cost for item in rest),
                requests=sum(item.requests for item in rest),
            )
        ]

    week_tasks = [item for item in week_task_map.values() if item.cost > 0]
    week_tasks.sort(key=lambda item: (-item.cost, -item.requests))
    if len(week_tasks) > 5:
        rest = week_tasks[5:]
        week_tasks = week_tasks[:5] + [
            TaskCost(
                name="other",
                label=_task_display_label("other"),
                cost=sum(item.cost for item in rest),
                requests=sum(item.requests for item in rest),
            )
        ]

    day_list = list(day_map.values())
    week_cost = sum(item.cost for item in day_list[-7:])
    prev_week_cost = sum(item.cost for item in day_list[-14:-7])

    warnings: list[str] = []
    if missing:
        warnings.append("未匹配到牌价，按原生 cost 兜底：" + "、".join(sorted(missing)[:6]))
    if models:
        try:
            active = _load_prices().get("active") or {}
            note = "成本按官方牌价计算（牌价表 v{}）".format(str(active.get("version") or "?"))
        except Exception:
            note = "成本按官方牌价计算"
    else:
        note = "成本按麦麦原生口径统计"
    if any(item.name == "subscription" for item in task_map.values()):
        note += "；已计入订阅费日均"

    return TrendData(
        days=day_list,
        tasks=tasks,
        week_tasks=week_tasks,
        total_cost=total,
        total_requests=total_requests,
        today_cost=today_day.cost if today_day else 0.0,
        today_requests=today_day.requests if today_day else 0,
        week_cost=week_cost,
        prev_week_cost=prev_week_cost,
        today_hit=today_hit,
        today_miss=today_miss,
        today_out=today_out,
        note=note,
        warnings=warnings,
    )


def _money_text(value: float) -> str:
    value = float(value or 0.0)
    if value >= 100:
        return f"{value:.1f}"
    if value >= 1:
        return f"{value:.2f}"
    return f"{value:.4f}"


def _token_text(value: float) -> str:
    value = float(value or 0)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return f"{int(value)}"


def _trend_chart_svg(days: list[TrendDay], width: int, height: int) -> str:
    """柱状趋势图（纯内联 SVG，截图渲染不依赖 JS）。"""
    if not days:
        return ""
    n = len(days)
    pad_left, pad_right = 10, 10
    pad_top, pad_bottom = 34, 34
    inner_w = max(60.0, float(width - pad_left - pad_right))
    chart_h = max(40.0, float(height - pad_top - pad_bottom))
    baseline = pad_top + chart_h
    max_cost = max([item.cost for item in days] + [0.0])
    scale_max = max_cost if max_cost > 0 else 1.0
    slot = inner_w / n
    bar_w = max(3.0, min(38.0, slot * 0.56))
    radius = min(4.0, bar_w / 2)
    avg = sum(item.cost for item in days) / n
    peak_index = max(range(n), key=lambda index: days[index].cost) if max_cost > 0 else -1

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">',
        '<defs>'
        '<linearGradient id="trendBar" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#3fb3a6"/><stop offset="100%" stop-color="#0f766e"/></linearGradient>'
        '<linearGradient id="trendBarPeak" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#d97706"/><stop offset="100%" stop-color="#92400e"/></linearGradient>'
        '</defs>',
    ]
    for index in range(1, 4):
        y = pad_top + chart_h * index / 4
        parts.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" '
            'stroke="#e3ebec" stroke-width="1"/>'
        )
    for index, item in enumerate(days):
        bar_h = max(2.0, chart_h * (item.cost / scale_max)) if item.cost > 0 else 2.0
        x = pad_left + slot * index + (slot - bar_w) / 2
        y = baseline - bar_h
        fill = "url(#trendBarPeak)" if index == peak_index else ("url(#trendBar)" if item.cost > 0 else "#e6edee")
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" '
            f'rx="{radius:.1f}" fill="{fill}"/>'
        )
    if avg > 0:
        y = baseline - chart_h * (avg / scale_max)
        parts.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" '
            'stroke="#93a4a7" stroke-width="1.5" stroke-dasharray="7 5"/>'
        )
        parts.append(
            f'<text x="{width - pad_right}" y="{y - 8:.1f}" text-anchor="end" font-size="16" '
            f'fill="#6b7c7f">日均 {_money_text(avg)}</text>'
        )
    if peak_index >= 0 and max_cost > 0:
        x = pad_left + slot * peak_index + slot / 2
        label_x = min(max(x, 52.0), float(width) - 52.0)
        peak_y = baseline - chart_h * (days[peak_index].cost / scale_max) - 10
        parts.append(
            f'<text x="{label_x:.1f}" y="{peak_y:.1f}" text-anchor="middle" font-size="17" '
            f'font-weight="700" fill="#92400e">{_money_text(max_cost)}</text>'
        )
    step = max(1, int(round(n / (6 if width < 1000 else 10))))
    for index, item in enumerate(days):
        if index % step and index != n - 1:
            continue
        x = pad_left + slot * index + slot / 2
        x = min(max(x, 26.0), float(width) - 26.0)
        parts.append(
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle" font-size="16" '
            f'fill="#7b8a8d">{item.day[5:]}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


_TREND_CSS = """
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
  color: #202124;
  background: linear-gradient(180deg, #ffffff 0%, #eef4f5 100%);
}
body.portrait { width: 750px; }
body.wide { width: 1400px; }
.sheet { padding: 44px 40px 40px; }
body.wide .sheet { padding: 46px 56px 40px; }
.head { border-left: 10px solid #0f766e; padding-left: 22px; margin-bottom: 30px; }
body.wide .head { display: flex; align-items: flex-end; justify-content: space-between; gap: 40px; }
.kicker { font-size: 23px; color: #52605f; margin-bottom: 8px; }
h1 { margin: 0; font-size: 46px; line-height: 1.16; }
body.wide h1 { font-size: 52px; }
.subtitle { margin-top: 10px; font-size: 22px; color: #56616a; }
.metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; margin-bottom: 24px; }
body.wide .metrics { grid-template-columns: repeat(4, minmax(170px, 1fr)); margin-bottom: 0; }
.metric { background: #ffffff; border: 1px solid #d9e3e4; border-radius: 8px; padding: 18px 18px 16px; }
body.wide .metric { padding: 16px 20px; }
.label { font-size: 20px; color: #667478; }
.value { margin-top: 8px; font-size: 34px; font-weight: 700; color: #0b3b3f; line-height: 1.1; }
body.wide .value { font-size: 32px; }
.unit { font-size: 19px; font-weight: 400; color: #5b6b6d; margin-left: 2px; }
.note-line { margin-top: 6px; font-size: 17px; color: #8a979b; }
.note-line.hi { color: #b45309; }
.card { background: #ffffff; border: 1px solid #d9e3e4; border-radius: 10px; padding: 22px 24px 18px; margin-bottom: 20px; }
.card-head { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin-bottom: 12px; }
.card-title { font-size: 28px; font-weight: 700; }
.card-note { font-size: 19px; color: #7b8a8d; }
.grid-main { display: grid; grid-template-columns: 1fr; gap: 0; }
body.wide .grid-main { grid-template-columns: 1.58fr 1fr; gap: 24px; align-items: start; }
body.wide .grid-main > .card { display: flex; flex-direction: column; }
body.wide .grid-main > .card svg { margin: 0; }
.trend-foot { margin-top: auto; padding-top: 12px; border-top: 1px dashed #e9eff0; font-size: 19px; color: #7b8a8d; }
.task { padding: 12px 0 10px; border-bottom: 1px solid #eef2f3; }
.task:last-child { border-bottom: none; padding-bottom: 2px; }
.task-line { display: flex; align-items: baseline; gap: 10px; }
.task-name { font-size: 23px; font-weight: 700; }
.task-tag { font-size: 16px; color: #7b8a8d; background: #f1f5f5; border-radius: 4px; padding: 2px 7px; }
.task-cost { margin-left: auto; font-size: 23px; font-weight: 700; color: #0f766e; }
.bar { height: 9px; margin: 9px 0 6px; border-radius: 99px; background: #eaf0f1; overflow: hidden; }
.bar span { display: block; height: 100%; border-radius: 99px; background: #0f766e; }
.task-minor { font-size: 18px; color: #7b8a8d; }
.empty { padding: 18px 0 10px; font-size: 21px; color: #8a979b; }
.grid-extra { display: none; }
body.wide .grid-extra { display: grid; grid-template-columns: 1.15fr 1fr; gap: 24px; align-items: stretch; }
body.wide .grid-extra .extra-right { display: flex; flex-direction: column; gap: 24px; }
body.wide .grid-extra > .card,
body.wide .grid-extra .extra-right > .card { margin-bottom: 0; display: flex; flex-direction: column; }
body.wide .grid-extra .card-title { font-size: 24px; }
body.wide .grid-extra .card-head { flex-wrap: wrap; gap: 6px 12px; }
.card-foot { margin-top: auto; padding-top: 14px; border-top: 1px dashed #e9eff0; font-size: 18px; color: #7b8a8d; }
.task.compact { padding: 9px 0 7px; }
.task.compact .task-name { font-size: 21px; }
.task.compact .task-cost { font-size: 21px; }
.task.compact .bar { height: 7px; margin: 7px 0 4px; }
.task.compact .task-minor { font-size: 17px; }
.cmp-row { display: flex; align-items: center; gap: 12px; margin-bottom: 13px; }
.cmp-label { flex: 0 0 74px; font-size: 19px; color: #667478; }
.cmp-bar { flex: 1; height: 10px; border-radius: 99px; background: #eaf0f1; overflow: hidden; }
.cmp-bar span { display: block; height: 100%; border-radius: 99px; background: #0f766e; }
.cmp-bar.muted span { background: #a9c0be; }
.cmp-value { flex: 0 0 auto; font-size: 21px; font-weight: 700; color: #0b3b3f; }
.cmp-note { margin-top: 4px; font-size: 19px; color: #0f766e; }
.cmp-note.up { color: #b45309; }
.stack { display: flex; height: 16px; border-radius: 99px; overflow: hidden; background: #eaf0f1; margin: 4px 0 12px; }
.seg { display: block; height: 100%; }
.seg.hit { background: #0f766e; }
.seg.miss { background: #b45309; }
.seg.out { background: #94a3b8; }
.legend { display: flex; flex-wrap: wrap; gap: 8px 18px; font-size: 17px; color: #667478; }
.legend .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; vertical-align: 1px; }
.dot.hit { background: #0f766e; }
.dot.miss { background: #b45309; }
.dot.out { background: #94a3b8; }
.token-note { margin-top: 10px; font-size: 18px; color: #7b8a8d; }
.footer { margin-top: 8px; padding-top: 18px; border-top: 1px solid #cad7d8; font-size: 18px; line-height: 1.6; color: #6b7c7f; }
.footer .warn { color: #b45309; }
"""


def _task_rows_html(tasks: list[TaskCost], total: float) -> str:
    if not tasks:
        return '<div class="empty">今天还没有产生开销。</div>'
    max_cost = max([item.cost for item in tasks] + [0.0001])
    total = total if total > 0 else sum(item.cost for item in tasks)
    rows: list[str] = []
    for item in tasks:
        width = max(4, min(100, int(round(item.cost / max_cost * 100))))
        share = (item.cost / total * 100) if total > 0 else 0.0
        detail = f"{item.requests} 次 · 占 {share:.1f}%" if item.requests else f"占 {share:.1f}%"
        tag = "" if item.label == item.name else f'<span class="task-tag">{html.escape(item.name)}</span>'
        rows.append(
            '<div class="task">'
            '<div class="task-line">'
            f'<span class="task-name">{html.escape(item.label)}</span>{tag}'
            f'<span class="task-cost">{_money_text(item.cost)} 元</span>'
            '</div>'
            f'<div class="bar"><span style="width:{width}%"></span></div>'
            f'<div class="task-minor">{detail}</div>'
            '</div>'
        )
    return "".join(rows)


def _week_task_rows_html(items: list[TaskCost], total: float) -> str:
    if not items:
        return '<div class="empty">近 7 天还没有产生开销。</div>'
    max_cost = max([item.cost for item in items] + [0.0001])
    total = total if total > 0 else sum(item.cost for item in items)
    rows: list[str] = []
    for item in items:
        width = max(4, min(100, int(round(item.cost / max_cost * 100))))
        share = (item.cost / total * 100) if total > 0 else 0.0
        tag = "" if item.label == item.name else f'<span class="task-tag">{html.escape(item.name)}</span>'
        rows.append(
            '<div class="task compact">'
            '<div class="task-line">'
            f'<span class="task-name">{html.escape(item.label)}</span>{tag}'
            f'<span class="task-cost">{_money_text(item.cost)} 元</span>'
            '</div>'
            f'<div class="bar"><span style="width:{width}%"></span></div>'
            f'<div class="task-minor">占 {share:.0f}%</div>'
            '</div>'
        )
    return "".join(rows)


def _week_compare_html(week_cost: float, prev_week_cost: float) -> str:
    if week_cost <= 0 and prev_week_cost <= 0:
        return '<div class="empty">数据不足，还看不出周对比。</div>'
    peak = max(week_cost, prev_week_cost, 0.0001)
    week_width = max(3, min(100, int(round(week_cost / peak * 100))))
    prev_width = max(3, min(100, int(round(prev_week_cost / peak * 100)))) if prev_week_cost > 0 else 0
    if prev_week_cost > 0:
        delta = (week_cost - prev_week_cost) / prev_week_cost * 100.0
        if abs(delta) < 0.5:
            delta_text, delta_class = "与上周基本持平", ""
        elif delta > 0:
            delta_text, delta_class = f"较上周 ↑ {delta:.1f}%", " up"
        else:
            delta_text, delta_class = f"较上周 ↓ {abs(delta):.1f}%", " down"
    else:
        delta_text, delta_class = "上周无记录", ""
    return "".join(
        [
            '<div class="cmp-row"><span class="cmp-label">近 7 天</span>'
            f'<div class="cmp-bar"><span style="width:{week_width}%"></span></div>'
            f'<span class="cmp-value">{_money_text(week_cost)} 元</span></div>',
            '<div class="cmp-row"><span class="cmp-label">前 7 天</span>'
            f'<div class="cmp-bar muted"><span style="width:{prev_width}%"></span></div>'
            f'<span class="cmp-value">{_money_text(prev_week_cost)} 元</span></div>',
            f'<div class="cmp-note{delta_class}">{delta_text}</div>',
        ]
    )


def _token_mix_html(data: TrendData) -> str:
    hit, miss, out = data.today_hit, data.today_miss, data.today_out
    total = hit + miss + out
    if total <= 0:
        return '<div class="empty">今天还没有 token 记录。</div>'
    segments = [
        f'<span class="seg {cls}" style="width:{value / total * 100:.2f}%"></span>'
        for value, cls in ((hit, "hit"), (miss, "miss"), (out, "out"))
        if value > 0
    ]
    legend = "".join(
        f'<span><i class="dot {cls}"></i>{name} {_token_text(value)}</span>'
        for value, cls, name in ((hit, "hit", "命中"), (miss, "miss", "未命中"), (out, "out", "输出"))
    )
    hit_rate = hit / total * 100
    return (
        f'<div class="stack">{"".join(segments)}</div>'
        f'<div class="legend">{legend}</div>'
        f'<div class="token-note">缓存命中率 {hit_rate:.1f}%</div>'
    )


def _build_trend_html(data: TrendData, layout: str, days_count: int, title: str = "近期消耗分析") -> str:
    layout = _normalize_layout(layout) or LAYOUT_PORTRAIT
    is_wide = layout == LAYOUT_WIDE
    days = data.days or []
    count = max(1, int(days_count or len(days) or 1))
    total = data.total_cost
    avg = total / count if count else 0.0
    today = data.today_cost
    peak = max(days, key=lambda item: item.cost) if days else TrendDay(day="")
    now_text = datetime.now().strftime("%Y年%m月%d日 %H:%M")
    ratio_text = f"相当于日均的 {today / avg * 100:.0f}%" if avg > 0 else "今日暂无开销"
    ratio_class = "" if avg <= 0 or today <= avg else " hi"

    metrics = f"""<section class="metrics">
  <div class="metric"><div class="label">今日开销</div><div class="value">{_money_text(today)}<span class="unit"> 元</span></div><div class="note-line{ratio_class}">{ratio_text}</div></div>
  <div class="metric"><div class="label">近 {count} 天合计</div><div class="value">{_money_text(total)}<span class="unit"> 元</span></div><div class="note-line">日均 {_money_text(avg)} 元</div></div>
  <div class="metric"><div class="label">今日请求</div><div class="value">{data.today_requests}<span class="unit"> 次</span></div><div class="note-line">近 {count} 天共 {data.total_requests} 次</div></div>
</section>"""

    chart_h = 300 if not is_wide else 560
    chart = _trend_chart_svg(days, 726 if is_wide else 622, chart_h)
    peak_text = f"峰值 {_money_text(peak.cost)} 元（{peak.day[5:]}）" if peak.cost > 0 else "暂无数据"
    positive_days = [item for item in days if item.cost > 0]
    low = min(positive_days, key=lambda item: item.cost) if positive_days else None
    if positive_days:
        trend_foot = (
            '<div class="trend-foot">'
            f"日均 {avg:.2f} 元　·　最高 {peak.cost:.2f} 元（{peak.day[5:]}）　·　最低 {low.cost:.2f} 元（{low.day[5:]}）"
            "</div>"
        )
    else:
        trend_foot = f'<div class="trend-foot">近 {count} 天暂无消耗记录</div>'
    trend_card = (
        '<div class="card">'
        '<div class="card-head"><div class="card-title">每日消耗趋势</div>'
        f'<div class="card-note">{peak_text}</div></div>'
        f'{chart}{trend_foot}'
        '</div>'
    )
    task_card = (
        '<div class="card">'
        '<div class="card-head"><div class="card-title">今日开销 · 按任务</div>'
        f'<div class="card-note">合计 {_money_text(today)} 元</div></div>'
        f'{_task_rows_html(data.tasks, today)}'
        '</div>'
    )

    warning_html = ""
    if data.warnings:
        warning_html = '<div class="warn">' + html.escape("；".join(data.warnings)) + "</div>"
    note_text = data.note or "成本统计口径与今日财报一致"

    if is_wide:
        head = f"""<section class="head">
  <div>
    <div class="kicker">{html.escape(now_text)} · 截至此刻</div>
    <h1>{html.escape(title)}</h1>
    <div class="subtitle">近 {count} 天每日成本与今日任务开销</div>
  </div>
  {metrics}
</section>"""
    else:
        head = f"""<section class="head">
  <div class="kicker">{html.escape(now_text)} · 截至此刻</div>
  <h1>{html.escape(title)}</h1>
  <div class="subtitle">近 {count} 天每日成本与今日任务开销</div>
</section>
{metrics}"""

    extra_grid = ""
    if is_wide:
        week_days = days[-7:]
        week_peak = max(week_days, key=lambda item: item.cost) if week_days else None
        week_foot = (
            f"近 7 天日均 {data.week_cost / 7:.2f} 元　·　最高 {_money_text(week_peak.cost)} 元（{week_peak.day[5:]}）"
            if week_peak and week_peak.cost > 0
            else ""
        )
        extra_grid = (
            '<div class="grid-extra">'
            '<div class="card">'
            '<div class="card-head"><div class="card-title">近 7 天任务开销</div>'
            f'<div class="card-note">合计 {_money_text(data.week_cost)} 元</div></div>'
            f"{_week_task_rows_html(data.week_tasks, data.week_cost)}"
            "</div>"
            '<div class="extra-right">'
            '<div class="card">'
            '<div class="card-head"><div class="card-title">本周与上周</div>'
            '<div class="card-note">近 7 天 vs 前 7 天</div></div>'
            f"{_week_compare_html(data.week_cost, data.prev_week_cost)}"
            f'<div class="card-foot">{week_foot}</div>'
            "</div>"
            '<div class="card">'
            '<div class="card-head"><div class="card-title">今日 token 结构</div>'
            f'<div class="card-note">共 {_token_text(data.today_hit + data.today_miss + data.today_out)} token</div></div>'
            f"{_token_mix_html(data)}"
            f'<div class="card-foot">今日请求 {data.today_requests} 次</div>'
            "</div>"
            "</div>"
            "</div>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>{_TREND_CSS}</style>
</head>
<body class="{'wide' if is_wide else 'portrait'}">
<main class="sheet">
{head}
<div class="grid-main">
{trend_card}
{task_card}
</div>
{extra_grid}
<div class="footer">{html.escape(note_text)}{warning_html}</div>
</main>
</body>
</html>"""


async def _render_html_image(ctx: Any, html_doc: str, width: int, height: int = 480) -> Any:
    """通用 HTML→PNG；渲染能力不可用时返回 None。"""
    renderer = _get_path(ctx, "render")
    html2png = getattr(renderer, "html2png", None)
    if not callable(html2png):
        return None
    try:
        return await _maybe_await(
            html2png(
                html_doc,
                selector="body",
                viewport={"width": width, "height": height},
                device_scale_factor=1.0,
                full_page=True,
            )
        )
    except TypeError:
        try:
            return await _maybe_await(html2png(html_doc))
        except Exception:
            return None
    except Exception:
        return None


async def _render_report_trend_image(ctx: Any, config: Any) -> list[Any]:
    """财报附带用：开启 trend.in_report 时渲染一张消耗分析图。

    失败只记日志、返回空列表，不能让附带图把当日财报本身拖下水。
    """
    trend_config = getattr(config, "trend", None)
    if not bool(getattr(trend_config, "in_report", False)):
        return []
    try:
        layout = (
            _normalize_layout(getattr(trend_config, "report_layout", ""))
            or _normalize_layout(getattr(trend_config, "layout", ""))
            or LAYOUT_PORTRAIT
        )
        data = _collect_trend_data(config)
        html_doc = _build_trend_html(
            data,
            layout,
            len(data.days) or int(getattr(trend_config, "days", 30) or 30),
            str(getattr(trend_config, "title", "") or "近期消耗分析"),
        )
        image = await _render_html_image(ctx, html_doc, _layout_width(layout))
        if image is None or not _extract_image_base64(image):
            _log(ctx, "warning", "财报附带消耗分析渲染失败，本次跳过")
            return []
        return [image]
    except Exception as exc:
        _log(ctx, "warning", f"财报附带消耗分析生成失败: {exc}")
        return []


def _trend_summary_text(data: TrendData) -> str:
    count = len(data.days) or 1
    avg = data.total_cost / count
    parts = [
        f"近 {count} 天共消耗 {data.total_cost:.4f} 元，日均 {avg:.4f} 元；今日 {data.today_cost:.4f} 元。"
    ]
    if data.tasks:
        top = "、".join(f"{item.label} {item.cost:.4f} 元" for item in data.tasks[:3])
        parts.append(f"今日主要开销：{top}。")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 账本重建
# ---------------------------------------------------------------------------


def _subscription_keywords(config: Any) -> list[str]:
    """仅在订阅类口径下才需要排除订阅模型的按量部分。"""
    billing = getattr(config, "billing", None)
    mode = str(getattr(billing, "mode", "") or "").strip().lower()
    if mode not in ("hybrid", "混合", "subscription", "订阅"):
        return []
    return _config_list(getattr(billing, "subscription_models", None))


def _daily_subscription_cost(config: Any, day_text: str) -> float:
    """该日按计费模式额外计入的订阅费用（人民币），与 _apply_billing 的订阅口径保持一致。"""
    billing = getattr(config, "billing", None)
    if billing is None:
        return 0.0
    mode = str(getattr(billing, "mode", "") or "").strip().lower()
    if mode in ("", "usage", "pay_as_you_go", "按量"):
        return 0.0
    renew_amount = float(getattr(billing, "renew_amount", 0) or 0)
    if renew_amount <= 0:
        return 0.0
    try:
        target = datetime.strptime(str(day_text), "%Y-%m-%d").date()
    except Exception:
        return 0.0
    currency = str(getattr(billing, "currency", "usd") or "usd").strip().lower()
    if currency == "cny":
        period_cny = renew_amount
    elif currency == "usd":
        rate = _get_exchange_rate(billing, target)
        if rate <= 0:
            rate = float(getattr(billing, "exchange_rate", 0) or 0) or 7.2
        period_cny = renew_amount * rate
    else:
        return 0.0
    period_start, period_end = _subscription_period(target, getattr(billing, "renew_day", 15))
    period_days = max(1, (period_end - period_start).days)
    if bool(getattr(billing, "share_daily", True)):
        return period_cny / period_days
    return period_cny


def _rebuild_ledger_by_prices(
    config: Any,
    db_path: Path,
    models: Any,
    rebuild_from: str = "",
) -> Optional[dict[str, Any]]:
    ledger = _load_ledger()
    records = ledger.get("records")
    if not isinstance(records, dict):
        records = {}
        ledger["records"] = records
    if not records:
        return None

    start_day = (rebuild_from or "").strip()
    if not start_day:
        start_day = min(records.keys())
    try:
        datetime.strptime(start_day, "%Y-%m-%d")
    except Exception:
        return None

    end_day = datetime.now().strftime("%Y-%m-%d")
    billing = getattr(config, "billing", None)
    subscription_keywords = _subscription_keywords(config)
    total, _per_model, per_day, _warnings = _compute_cost_range(
        db_path,
        models,
        f"{start_day} 00:00:00",
        f"{end_day} 23:59:59",
        billing,
        exclude_keywords=subscription_keywords,
    )
    if total is None:
        return None

    updated = 0
    for day_key, usage_cost in per_day.items():
        entry = records.setdefault(day_key, {"cost": 0.0, "donations": []})
        if not isinstance(entry, dict):
            continue
        # 按量部分用真实牌价，订阅部分按日分摊；两边口径与日常财报保持一致
        entry["cost"] = round(float(usage_cost) + _daily_subscription_cost(config, day_key), 4)
        updated += 1
    _save_ledger(ledger)
    return {"days": updated, "from": start_day, "to": end_day}


# ---------------------------------------------------------------------------
# 调度与管理员通知
# ---------------------------------------------------------------------------


_PRICE_CARD_CSS = """
* { box-sizing: border-box; }
body {
  margin: 0;
  width: 900px;
  font-family: "Microsoft YaHei", "PingFang SC", Arial, sans-serif;
  color: #202124;
  background: linear-gradient(180deg, #ffffff 0%, #eef4f5 100%);
}
.sheet { padding: 54px; }
.head { border-left: 10px solid #0f766e; padding-left: 24px; margin-bottom: 30px; }
.kicker { font-size: 26px; color: #52605f; margin-bottom: 8px; }
h1 { margin: 0; font-size: 50px; line-height: 1.14; }
.subtitle { margin-top: 10px; font-size: 24px; color: #56616a; }
.metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin: 30px 0; }
.metric { background: #ffffff; border: 1px solid #d9e3e4; border-radius: 8px; padding: 20px; }
.label { font-size: 21px; color: #667478; }
.value { margin-top: 8px; font-size: 32px; font-weight: 700; color: #0b3b3f; }
.section-title { font-size: 29px; font-weight: 700; margin: 34px 0 16px; }
.row { background: #ffffff; border: 1px solid #dce5e6; border-radius: 8px; padding: 18px 22px; margin-bottom: 12px; }
.row-top { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; }
.model { font-size: 25px; font-weight: 700; overflow-wrap: anywhere; }
.badge { flex: 0 0 auto; font-size: 20px; font-weight: 700; color: #0f766e; }
.band { margin-top: 12px; }
.band-when { font-size: 21px; color: #657276; margin-bottom: 3px; }
.band-price { font-size: 23px; font-weight: 600; }
.band-price em { font-style: normal; color: #0f766e; }
.free { color: #b45309; font-weight: 700; }
.pending { margin: 26px 0 0; background: #b45309; border-radius: 10px; padding: 18px 24px; color: #ffffff; font-size: 22px; }
.footer { margin-top: 32px; padding-top: 18px; border-top: 1px solid #cad7d8; font-size: 21px; line-height: 1.75; color: #52605f; }
.src-ok { color: #0f766e; font-weight: 700; }
.src-bad { color: #b91c1c; font-weight: 700; }
"""

_WEEKDAY_NAMES = ["一", "二", "三", "四", "五", "六", "日"]


def _tz_label(tz_name: str) -> str:
    name = (tz_name or "").strip()
    if name.upper() == "UTC":
        return "UTC"
    if name == "Asia/Shanghai":
        return "北京时间"
    return name or "北京时间"


def _describe_band_when(band: dict[str, Any], tiers: Optional[list[Any]]) -> str:
    """把一个价带翻译成人话：什么时候、哪一档适用。"""
    parts: list[str] = []
    hours = band.get("hours")
    weekdays = band.get("weekdays")
    if hours:
        ranges = "、".join(f"{int(h0):02d}:00-{int(h1):02d}:00" for h0, h1 in hours)
        parts.append(f"{_tz_label(str(band.get('tz') or ''))} {ranges}")
    if weekdays:
        day_set = {int(day) for day in weekdays}
        if day_set == {0, 1, 2, 3, 4}:
            parts.append("工作日")
        elif len(day_set) == 7:
            parts.append("每日")
        else:
            parts.append("周" + "、".join(_WEEKDAY_NAMES[d] for d in sorted(day_set)))
    if tiers:
        tier = int(band.get("tier", 0) or 0)
        lower = 0 if tier == 0 else int(tiers[tier - 1])
        if tier < len(tiers):
            upper = int(tiers[tier]) // 1000
            parts.append(f"输入 <{upper}k" if lower == 0 else f"输入 {lower // 1000}k~{upper}k")
        else:
            parts.append(f"输入 ≥{lower // 1000}k")
    return " · ".join(parts) if parts else "全部时段"


def _band_price_html(band: dict[str, Any], currency: str) -> str:
    hit = float(band.get("cache_hit", 0) or 0)
    miss = float(band.get("cache_miss", 0) or 0)
    out = float(band.get("output", 0) or 0)
    if hit <= 0 and miss <= 0 and out <= 0:
        return '<span class="free">免费</span>'
    return (
        f'命中 <em>{hit:g}</em> · 未命中 <em>{miss:g}</em> · 输出 <em>{out:g}</em> {html.escape(currency)}'
        f'<span style="font-size:19px;color:#8a979b"> / 百万 token</span>'
    )


def _build_price_html(prices: dict[str, Any], config: Any = None) -> str:
    active = prices.get("active") or {}
    models = active.get("models") if isinstance(active, dict) else None
    if not isinstance(models, dict) or not models:
        return (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"></head>"
            "<body style=\"font-family:sans-serif;padding:40px\">暂无生效的官方牌价。</body></html>"
        )

    sources = active.get("sources") if isinstance(active.get("sources"), dict) else {}
    pending = prices.get("pending") or {}
    rebuild = prices.get("ledger_rebuild") or {}
    generated_at = str(active.get("generated_at") or "")
    version = str(active.get("version") or "?")

    rows_html: list[str] = []
    for key in sorted(models.keys()):
        provider, model = _split_price_key(key)
        entry = models[key] if isinstance(models.get(key), dict) else {}
        currency = str(entry.get("currency") or "CNY")
        tiers = entry.get("tiers") or None
        bands = entry.get("bands") or []
        bands_html = "".join(
            '<div class="band"><div class="band-when">{}</div><div class="band-price">{}</div></div>'.format(
                html.escape(_describe_band_when(band, tiers)), _band_price_html(band, currency)
            )
            for band in bands
            if isinstance(band, dict)
        )
        note = str(entry.get("note") or "").strip()
        note_html = (
            '<div class="band-when" style="margin-top:10px;color:#8a979b">{}</div>'.format(html.escape(note[:200]))
            if note
            else ""
        )
        rows_html.append(
            '<div class="row"><div class="row-top"><div class="model">{} / {}</div>'
            '<div class="badge">{}</div></div>{}{}</div>'.format(
                html.escape(provider),
                html.escape(model),
                html.escape(currency),
                bands_html,
                note_html,
            )
        )

    ok_sources = 0
    source_lines: list[str] = []
    for name in sorted(sources.keys()):
        meta = sources[name] if isinstance(sources.get(name), dict) else {}
        if meta.get("ok"):
            ok_sources += 1
            mark = '<span class="src-ok">正常</span>'
        else:
            reason = str(meta.get("error") or "未知原因")[:60]
            mark = f'<span class="src-bad">抓取失败：{html.escape(reason)}</span>'
        source_lines.append(f"{html.escape(str(name))}（{mark}）")

    footer_extra = ""
    if isinstance(rebuild, dict) and rebuild.get("done"):
        footer_extra += "<br>账本已按真实牌价重算 {} 天（{} 起）。".format(
            int(rebuild.get("days") or 0), html.escape(str(rebuild.get("from") or ""))
        )
    pending_html = ""
    if isinstance(pending, dict) and pending.get("models"):
        pending_html = '<div class="pending">有挂起变更待确认：变化 {:.1f}%，发 /价格确认 应用。</div>'.format(
            float(pending.get("change_percent") or 0)
        )

    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>{css}</style>
</head>
<body>
<main class="sheet">
  <section class="head">
    <div class="kicker">{generated}</div>
    <h1>官方牌价表</h1>
    <div class="subtitle">版本 {version} · 已生效</div>
  </section>
  <section class="metrics">
    <div class="metric"><div class="label">覆盖模型</div><div class="value">{model_count}</div></div>
    <div class="metric"><div class="label">价格源正常</div><div class="value">{ok_sources}/{src_count}</div></div>
    <div class="metric"><div class="label">最近抓取</div><div class="value" style="font-size:24px">{generated}</div></div>
  </section>
  <div class="section-title">各模型单价</div>
  {rows}
  {pending}
  <div class="footer">
    来源：{sources_text}{footer_extra}
  </div>
</main>
</body>
</html>""".format(
        css=_PRICE_CARD_CSS,
        generated=html.escape(generated_at),
        version=html.escape(version),
        model_count=len(models),
        ok_sources=ok_sources,
        src_count=len(sources),
        rows="\n  ".join(rows_html),
        pending=pending_html,
        sources_text="；".join(source_lines) if source_lines else "无",
        footer_extra=footer_extra,
    )


async def _render_price_card(ctx: Any, prices: dict[str, Any], config: Any = None) -> Any:
    """把价目表渲染成图片；渲染不可用时返回 None，由调用方退回文字。"""
    html_doc = _build_price_html(prices, config)
    renderer = _get_path(ctx, "render")
    html2png = getattr(renderer, "html2png", None)
    if not callable(html2png):
        return None
    try:
        return await _maybe_await(
            html2png(
                html_doc,
                # 同报告卡片：selector 必须为 body，full_page 才会生效
                selector="body",
                viewport={"width": 900, "height": 480},
                device_scale_factor=1.0,
                full_page=True,
            )
        )
    except TypeError:
        try:
            return await _maybe_await(html2png(html_doc))
        except Exception:
            return None
    except Exception:
        return None


def _band_price_text(band: Optional[dict[str, Any]], currency: str) -> str:
    """把一个价带压成一行可读文本。"""
    if not isinstance(band, dict):
        return "无"
    hit = float(band.get("cache_hit", 0) or 0)
    miss = float(band.get("cache_miss", 0) or 0)
    out = float(band.get("output", 0) or 0)
    if hit <= 0 and miss <= 0 and out <= 0:
        return "免费"
    return "未命中 {:g} / 输出 {:g} {}".format(miss, out, currency)


def _band_change(old_band: Optional[dict[str, Any]], new_band: Optional[dict[str, Any]]) -> tuple[str, Optional[float]]:
    """判断一个价带的变化方向与幅度（百分数）。"""
    if not isinstance(old_band, dict):
        return "新增", None
    if not isinstance(new_band, dict):
        return "移除", None
    # 三项取最大变化幅度，与计算层 _compare_price_tables 的 headline 同口径，
    # 避免出现「标题 350%、明细 50%」这种对不上号的情况。
    direction = "持平"
    percent: Optional[float] = None
    from_zero = False
    for field in ("cache_miss", "output", "cache_hit"):
        old_base = float(old_band.get(field, 0) or 0)
        new_base = float(new_band.get(field, 0) or 0)
        if old_base == new_base:
            continue
        if old_base <= 0:
            if new_base > 0:
                from_zero = True
            continue
        delta = (new_base - old_base) / old_base * 100.0
        if percent is None or abs(delta) > percent:
            percent = abs(delta)
            direction = "增长" if delta > 0 else "下降"
    if direction == "持平" and from_zero:
        return "增长", None
    if direction == "持平":
        return "持平", 0.0
    return direction, percent


def _price_display_alias(provider: str, model: str) -> str:
    """给模型挑一个群友更容易认的短名。"""
    for hint in DEFAULT_MODEL_ALIASES.get((provider, model)) or []:
        text = str(hint or "").strip()
        if text and text != model and "/" not in text:
            return text
    return model.split("/")[-1] if "/" in model else model


_PROVIDER_LABELS = {
    "deepseek": "DeepSeek 官方",
    "siliconflow": "硅基流动",
    "opencodego": "OpenCode Go",
    "opencode": "OpenCode",
    "moonshot": "月之暗面",
    "openrouter": "OpenRouter",
}


def _provider_label(provider: str) -> str:
    """把供应商 id 换成中文短名。同名模型（如 DeepSeek-V4-Flash）在两个供应商下价不同，卡片必须标明家。"""
    key = str(provider or "").strip()
    if not key:
        return ""
    return _PROVIDER_LABELS.get(key.lower(), key)


def _price_entry_title(entry: dict[str, Any]) -> str:
    """变更卡上的标题：带上供应商，避免同名模型认错家。"""
    label = _provider_label(str(entry.get("provider") or ""))
    name = str(entry.get("alias") or "").strip() or str(entry.get("model") or "").strip()
    if label:
        return "{} · {}".format(label, name) if name else label
    return name


def _price_entry_badge(entry: dict[str, Any]) -> str:
    """右上角小字回显完整模型 ID。"""
    alias = str(entry.get("alias") or "").strip()
    model = str(entry.get("model") or "").strip()
    if alias and model and alias != model:
        return model
    return ""


def _price_change_entries(previous: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]]:
    """对比前后两份价目表，产出逐模型逐价带的可读变更条目。"""
    entries: list[dict[str, Any]] = []
    for key in sorted(set(previous.keys()) | set(current.keys())):
        old_raw = previous.get(key)
        new_raw = current.get(key)
        old_entry = old_raw if isinstance(old_raw, dict) else None
        new_entry = new_raw if isinstance(new_raw, dict) else None
        if old_entry is None and new_entry is None:
            continue
        provider, model = _split_price_key(key)
        merged = new_entry or old_entry or {}
        currency = str(merged.get("currency") or "CNY")
        tiers = merged.get("tiers") or None
        old_bands = [b for b in ((old_entry or {}).get("bands") or []) if isinstance(b, dict)]
        new_bands = [b for b in ((new_entry or {}).get("bands") or []) if isinstance(b, dict)]
        # 按价带签名配对，与计算层的 _compare_price_tables 同口径。
        # 早先按数组下标硬配，遇到「旧表一条兜底带、新表多出优惠带」时会把
        # 涨价错配到优惠带上，再凭空给出一个「新增」条目——见 2026-11-15 那张 350% 卡片。
        old_by_sig: dict[str, list[dict[str, Any]]] = {}
        for band in old_bands:
            old_by_sig.setdefault(_band_signature(band), []).append(band)
        new_by_sig: dict[str, list[dict[str, Any]]] = {}
        for band in new_bands:
            new_by_sig.setdefault(_band_signature(band), []).append(band)
        rows: list[dict[str, Any]] = []
        for signature, bands in new_by_sig.items():
            olds = old_by_sig.get(signature) or []
            for index, new_band in enumerate(bands):
                old_band = olds[index] if index < len(olds) else None
                direction, percent = _band_change(old_band, new_band)
                if direction == "持平":
                    continue
                rows.append(
                    {
                        "when": _describe_band_when(new_band, tiers),
                        "direction": direction,
                        "percent": percent,
                        "old": _band_price_text(old_band, currency) if old_band is not None else "",
                        "new": _band_price_text(new_band, currency),
                    }
                )
            for index in range(len(bands), len(olds)):
                old_band = olds[index]
                rows.append(
                    {
                        "when": _describe_band_when(old_band, tiers),
                        "direction": "移除",
                        "percent": None,
                        "old": _band_price_text(old_band, currency),
                        "new": "",
                    }
                )
        for signature, olds in old_by_sig.items():
            if signature in new_by_sig:
                continue
            for old_band in olds:
                rows.append(
                    {
                        "when": _describe_band_when(old_band, tiers),
                        "direction": "移除",
                        "percent": None,
                        "old": _band_price_text(old_band, currency),
                        "new": "",
                    }
                )
        if not rows:
            continue
        alias = _price_display_alias(provider, model)
        entries.append(
            {
                "provider": provider,
                "model": model,
                "alias": "" if alias == model else alias,
                "rows": rows,
            }
        )
    return entries


def _price_unchanged_models(previous: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """找出两边都有、且价格完全没变的模型（用于说明覆盖范围）。"""
    names: list[str] = []
    for key in sorted(set(previous.keys()) & set(current.keys())):
        old_entry = previous.get(key)
        new_entry = current.get(key)
        if not isinstance(old_entry, dict) or not isinstance(new_entry, dict):
            continue
        old_bands = [b for b in (old_entry.get("bands") or []) if isinstance(b, dict)]
        new_bands = [b for b in (new_entry.get("bands") or []) if isinstance(b, dict)]
        if not old_bands or len(old_bands) != len(new_bands):
            continue
        old_by_sig = {_band_signature(b): b for b in old_bands}
        new_by_sig = {_band_signature(b): b for b in new_bands}
        if set(old_by_sig) != set(new_by_sig):
            continue
        if all(
            _band_change(old_by_sig[sig], new_by_sig[sig])[0] == "持平" for sig in old_by_sig
        ):
            provider, model = _split_price_key(key)
            alias = _price_display_alias(provider, model)
            label = _provider_label(provider)
            names.append("{}·{}".format(label, alias) if label else alias)
    return names


def _describe_price_change(previous: dict[str, Any], current: dict[str, Any], headline: str) -> str:
    """文本版变更明细；图渲染不可用时直接发它。"""
    entries = _price_change_entries(previous, current)
    lines = [headline]
    if not entries:
        lines.append("没有可展示的明细。")
    for entry in entries:
        lines.append("")
        lines.append("{}".format(_price_entry_title(entry)))
        for row in entry["rows"]:
            if row["direction"] == "新增":
                lines.append("  {}  {}：{}".format(row["when"], row["direction"], row["new"]))
            elif row["direction"] == "移除":
                lines.append("  {}  已移除（原 {}）".format(row["when"], row["old"]))
            else:
                percent = row["percent"]
                tail = "{} {}".format(row["direction"], "{:.1f}%".format(percent) if percent is not None else "")
                lines.append("  {}  {} -> {}，{}".format(row["when"], row["old"], row["new"], tail.strip()))
    unchanged = _price_unchanged_models(previous, current)
    if unchanged:
        lines.append("")
        lines.append("价格未变（{} 个）：{}".format(len(unchanged), "、".join(unchanged)))
    lines.append("")
    lines.append("已挂起，回复 /价格确认 应用，/价格否决 丢弃。")
    return chr(10).join(lines)


_PRICE_CHANGE_EXTRA_CSS = """
.band-price em { font-style: normal; font-weight: 700; }
.band-price em.up { color: #c0392b; }
.band-price em.down { color: #0f766e; }
.band-price em.add { color: #0f766e; }
.band-price em.del { color: #c0392b; }
.band-price .arrow { color: #98a4a6; font-weight: 400; }
"""


def _price_change_band_html(row: dict[str, Any]) -> str:
    """把一条变更渲染成价带行。"""
    if row["direction"] == "新增":
        price = '<em class="add">新增</em> {}'.format(html.escape(row["new"]))
    elif row["direction"] == "移除":
        price = '<em class="del">移除</em> 原 {}'.format(html.escape(row["old"]))
    else:
        cls = "up" if row["direction"] == "增长" else "down"
        percent = "{:.1f}%".format(row["percent"]) if row["percent"] is not None else ""
        price = '{} <span class="arrow">-&gt;</span> {}，<em class="{}">{} {}</em>'.format(
            html.escape(row["old"]),
            html.escape(row["new"]),
            cls,
            html.escape(row["direction"]),
            percent,
        )
    return '<div class="band"><div class="band-when">{}</div><div class="band-price">{}</div></div>'.format(
        html.escape(row["when"]), price
    )


def _build_price_change_html(previous: dict[str, Any], current: dict[str, Any], headline: str) -> str:
    """把牌价变更渲染成一张卡片 HTML。"""
    entries = _price_change_entries(previous, current)
    rows_html: list[str] = []
    band_count = 0
    for entry in entries:
        band_count += len(entry["rows"])
        rows_html.append(
            '<div class="row"><div class="row-top"><div class="model">{}</div>'
            '<div class="badge">{}</div></div>{}</div>'.format(
                html.escape(_price_entry_title(entry)),
                html.escape(_price_entry_badge(entry)),
                "".join(_price_change_band_html(row) for row in entry["rows"]),
            )
        )
    body_rows = chr(10).join(rows_html) if rows_html else '<div class="row">本次没有需要展示的变更明细。</div>'
    unchanged = _price_unchanged_models(previous, current)
    unchanged_html = (
        "价格未变（{} 个）：{}<br>".format(len(unchanged), html.escape("、".join(unchanged)))
        if unchanged
        else ""
    )
    generated = _now_text()
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>{css}</style>
</head>
<body>
<main class="sheet">
  <section class="head">
    <div class="kicker">{generated}</div>
    <h1>牌价变更待确认</h1>
    <div class="subtitle">{headline}</div>
  </section>
  <section class="metrics">
    <div class="metric"><div class="label">涉及模型</div><div class="value">{model_count}</div></div>
    <div class="metric"><div class="label">变更价带</div><div class="value">{band_count}</div></div>
    <div class="metric"><div class="label">回应用法</div><div class="value" style="font-size:24px">/价格确认</div></div>
  </section>
  <div class="section-title">逐项对比</div>
  {rows}
  <div class="footer">{unchanged}回复 /价格确认 应用，/价格否决 丢弃。</div>
</main>
</body>
</html>""".format(
        css=_PRICE_CARD_CSS + _PRICE_CHANGE_EXTRA_CSS,
        generated=html.escape(generated),
        headline=html.escape(headline),
        model_count=len(entries),
        band_count=band_count,
        rows=body_rows,
        unchanged=unchanged_html,
    )


async def _render_price_change_card(ctx: Any, previous: dict[str, Any], current: dict[str, Any], headline: str) -> Any:
    """把牌价变更渲染成图片；渲染不可用时返回 None，由调用方退回文字。"""
    try:
        html_doc = _build_price_change_html(previous, current, headline)
    except Exception:
        return None
    renderer = _get_path(ctx, "render")
    html2png = getattr(renderer, "html2png", None)
    if not callable(html2png):
        return None
    try:
        return await _maybe_await(
            html2png(
                html_doc,
                selector="body",
                viewport={"width": 900, "height": 480},
                device_scale_factor=1.0,
                full_page=True,
            )
        )
    except TypeError:
        try:
            return await _maybe_await(html2png(html_doc))
        except Exception:
            return None
    except Exception:
        return None


async def _send_image_response(ctx: Any, image: Any, stream_id: str) -> bool:
    """把渲染结果当图片发出去；拿不到图片数据时返回 False。"""
    content = _extract_image_base64(image)
    if not content or not stream_id:
        return False
    sender = _get_path(ctx, "send")
    if sender is None:
        return False
    return await _send_image_segment(sender, content, stream_id)

def _describe_prices(prices: Optional[dict[str, Any]] = None) -> str:
    prices = prices if isinstance(prices, dict) else _load_prices()
    active = prices.get("active") or {}
    if not isinstance(active, dict) or not active.get("models"):
        return "当前还没有生效的官方牌价。发 /价格刷新 手动抓一次，或等下一次定时抓取。"

    lines = [f"官方牌价表 v{active.get('version', '?')}（生成于 {active.get('generated_at', '未知')}）"]
    for name, meta in (active.get("sources") or {}).items():
        if not isinstance(meta, dict):
            continue
        flag = "正常" if meta.get("ok") else "抓取失败"
        lines.append(f"· {name}: {flag}（{meta.get('url', '')}）")
    lines.append("")
    for key in sorted((active.get("models") or {}).keys()):
        provider, model = _split_price_key(key)
        entry = active["models"][key]
        bands = entry.get("bands") or []
        head = bands[0] if bands else {}
        lines.append(
            "· {} / {}：命中 {:g} / 未命中 {:g} / 输出 {:g} {}（{} 个价带）".format(
                provider,
                model,
                head.get("cache_hit", 0),
                head.get("cache_miss", 0),
                head.get("output", 0),
                entry.get("currency", "CNY"),
                len(bands),
            )
        )
    pending = prices.get("pending") or {}
    if isinstance(pending, dict) and pending.get("models"):
        lines.append("")
        lines.append(
            "有挂起的变更等待确认（变化 {:.1f}%）：发 /价格确认 应用，/价格否决 丢弃。".format(
                float(pending.get("change_percent") or 0)
            )
        )
    return "\n".join(lines)


async def _notify_admins(ctx: Any, config: Any, text: str, image: Any = None) -> None:
    """给管理员发变更通知：优先图片，发不出图片时退回文字。"""
    admins = _config_list(getattr(getattr(config, "permission", None), "admins", None))
    if not admins:
        _log(ctx, "warning", f"价格变更需要确认，但没有配置管理员，消息未发出：{text}")
        return
    for admin_id in admins[:3]:
        try:
            stream_id = await _resolve_target_stream_id(ctx, "private", admin_id)
            if not stream_id:
                continue
            sent = False
            if image is not None:
                sent = await _send_image_response(ctx, image, stream_id)
            if not sent:
                await _send_command_response(ctx, text, stream_id)
        except Exception:
            continue


def _billing_fingerprint(billing: Any) -> dict[str, Any]:
    """订阅/混合计费口径的指纹，用于检测币种或金额变化。"""
    if billing is None:
        return {}
    return {
        "mode": str(getattr(billing, "mode", "") or "").strip().lower(),
        "currency": str(getattr(billing, "currency", "") or "").strip().lower(),
        "renew_amount": round(float(getattr(billing, "renew_amount", 0) or 0), 6),
        "renew_day": int(getattr(billing, "renew_day", 0) or 0),
        "share_daily": bool(getattr(billing, "share_daily", True)),
        "exchange_rate": round(float(getattr(billing, "exchange_rate", 0) or 0), 6),
    }


def _maybe_rebuild_ledger(ctx: Any, config: Any, models: Any, force: bool = False) -> str:
    """按官方牌价重建账本历史开销。默认只做一次；force=True 时忽略标记强制重算。"""
    pricing = getattr(config, "pricing", None)
    if not bool(getattr(pricing, "rebuild_ledger", False)):
        return ""
    billing = getattr(config, "billing", None)
    snapshot = _billing_fingerprint(billing)
    prices = _load_prices()
    previous_snapshot = prices.get("billing_snapshot") or {}
    billing_changed = bool(previous_snapshot) and bool(snapshot) and previous_snapshot != snapshot
    if billing_changed:
        force = True
        changed_keys = [key for key in snapshot if previous_snapshot.get(key) != snapshot.get(key)]
        _log(ctx, "info", "检测到计费口径变化，将重算账本：" + ", ".join(changed_keys))
    marker = prices.get("ledger_rebuild") or {}
    if not force and marker.get("done") and int(marker.get("version") or 0) >= _REBUILD_VERSION:
        if snapshot and snapshot != previous_snapshot:
            prices["billing_snapshot"] = snapshot
            _save_prices(prices)
        return ""
    db_path = _resolve_db_path()
    if db_path is None:
        return ""
    rebuilt = _rebuild_ledger_by_prices(
        config, db_path, models, str(getattr(pricing, "rebuild_from", "") or "")
    )
    if not rebuilt:
        return ""
    prices = _load_prices()
    prices["ledger_rebuild"] = {
        "done": True,
        "version": _REBUILD_VERSION,
        "at": _now_text(),
        "from": rebuilt["from"],
        "to": rebuilt["to"],
        "days": rebuilt["days"],
    }
    if snapshot:
        prices["billing_snapshot"] = snapshot
    _save_prices(prices)
    note = f"账本已按官方牌价重算：{rebuilt['from']} ~ {rebuilt['to']}，共 {rebuilt['days']} 天。"
    _log(ctx, "info", note)
    return note


async def _refresh_prices(ctx: Any, config: Any) -> dict[str, Any]:
    """抓取 + 解析 + 校验 + 闸门。返回执行摘要。"""
    pricing = getattr(config, "pricing", None)
    threshold = float(getattr(pricing, "change_threshold_percent", 20.0) or 20.0)
    require_confirm = bool(getattr(pricing, "require_admin_confirm", True))
    try:
        refreshed_years = await asyncio.to_thread(_ensure_holiday_calendar, config)
        if refreshed_years:
            _log(ctx, "info", "节假日日历已更新: " + "、".join(str(y) for y in refreshed_years))
    except Exception as exc:
        _log(ctx, "warning", f"节假日日历更新失败，峰谷判定退回纯星期口径: {exc}")

    db_path = _resolve_db_path()
    if db_path is None:
        _log(ctx, "error", "牌价抓取中止：找不到账单数据库 MaiBot.db")
        return {"applied": False, "reason": "找不到账单数据库"}
    _log(ctx, "info", f"牌价抓取开始，账单库: {db_path}")

    targets_by_provider = _query_target_models(db_path)
    if targets_by_provider is None:
        _log(ctx, "error", "牌价抓取中止：账单库读取失败")
        return {"applied": False, "reason": "账单库读取失败"}
    if not targets_by_provider:
        _log(ctx, "warning", "牌价抓取中止：最近没有模型调用记录")
        return {"applied": False, "reason": "最近没有模型调用记录"}
    _log(
        ctx,
        "info",
        "牌价目标模型: "
        + "；".join(f"{provider}({len(models)})" for provider, models in sorted(targets_by_provider.items())),
    )

    sources = _price_source_map(config)
    subscription_keywords = _config_list(getattr(getattr(config, "billing", None), "subscription_models", None))
    llm_task = str(getattr(pricing, "llm_task", "") or "").strip() or _get_llm_task(config)
    generate = _get_path(ctx, "llm.generate")

    prices = _load_prices()
    previous_models = _active_price_models(prices)
    # 只继承本回仍在抓取目标里的旧模型；已从配置里删掉、或超出用量窗口的会自然滑出
    target_pairs = {
        (provider, model)
        for provider, models in targets_by_provider.items()
        for model in models
    }
    new_models: dict[str, Any] = {
        key: value
        for key, value in previous_models.items()
        if _split_price_key(key) in target_pairs
    }
    source_report: dict[str, Any] = {}

    for provider, models in targets_by_provider.items():
        source = sources.get(provider)
        if source is None:
            continue
        wanted = [m for m in models if not any(k and k in m for k in subscription_keywords)]
        if not wanted:
            continue
        url = source.get("url") or ""
        label = source.get("label") or provider
        entry: dict[str, Any] = {"url": url, "ok": False, "fetched_at": _now_text()}
        try:
            raw_page = _price_http_get(url)
            page_text = _price_html_to_text(raw_page)
            targets = [(provider, model) for model in wanted]
            aliases = {target: _price_alias_hints(config, target[0], target[1]) for target in targets}
            needles = [hint for hints in aliases.values() for hint in hints]
            trimmed = _price_trim_for_targets(page_text, needles)
            if not trimmed.strip():
                raise ValueError("页面内容为空")
            prompt = _build_price_prompt(label, url, targets, aliases, trimmed)
            result = await _maybe_await(
                _call_llm_generate(
                    generate,
                    prompt,
                    llm_task,
                    max_tokens=_PRICE_LLM_MAX_TOKENS,
                    temperature=_PRICE_LLM_TEMPERATURE,
                )
            )
            payload = _parse_json_blob(_normalize_llm_text(result))
            parsed = _normalize_model_payload(payload, targets)
            if not parsed:
                raise ValueError("解析结果为空")
            new_models.update(parsed)
            entry["ok"] = True
            entry["models"] = sorted(parsed.keys())
            entry["page_chars"] = len(trimmed)
        except Exception as exc:
            entry["error"] = str(exc)[:200]
            _log(ctx, "warning", f"价格源 {provider} 抓取/解析失败: {exc}")
        source_report[provider] = entry

    if not new_models:
        _log(ctx, "warning", "牌价抓取结束：本次没有解析出任何可用价格")
        return {"applied": False, "reason": "本次没有解析出任何可用价格"}
    _log(ctx, "info", f"牌价解析完成，共 {len(new_models)} 个模型条目")

    billing = getattr(config, "billing", None)
    usd_rate = _get_exchange_rate(billing) if billing is not None else 0.0
    max_percent, structural, changes = _compare_price_tables(previous_models, new_models, usd_rate)
    document = _price_document(
        new_models,
        source_report,
        generated_at=_now_text(),
        extra={"change_percent": round(max_percent, 2), "structural": structural[:20], "changes": changes[:20]},
    )

    # 首次建表没有基准可比，本身就等同于「巨大变化」，同样要交给管理员过目
    need_confirm = require_confirm and (not previous_models or max_percent > threshold or bool(structural))
    if need_confirm:
        prices["pending"] = document
        _save_prices(prices)
        if not previous_models:
            headline = "首次生成官方牌价表，无基准可比，按巨变处理。"
        elif structural and max_percent <= threshold:
            headline = "牌价表出现 {} 项结构性变化（新增/移除模型）。".format(len(structural))
        else:
            headline = "牌价表变化幅度 {:.1f}%（阈值 {:.0f}%）".format(
                max_percent, threshold
            )
        change_text = _describe_price_change(previous_models, new_models, headline)
        change_image = await _render_price_change_card(ctx, previous_models, new_models, headline)
        await _notify_admins(ctx, config, change_text, image=change_image)
        _log(ctx, "warning", f"牌价表已挂起等待确认：{headline}")
        return {
            "applied": False,
            "pending": True,
            "change_percent": round(max_percent, 2),
            "structural_count": len(structural),
            "reason": (
                "出现结构性变化（新增/移除模型），等待管理员确认"
                if structural and max_percent <= threshold
                else "变化超阈值，等待管理员确认"
            ),
        }

    document["applied_at"] = _now_text()
    prices["active"] = document
    prices["pending"] = None
    history = prices.get("history") if isinstance(prices.get("history"), list) else []
    history.append(
        {
            "version": document["version"],
            "applied_at": document["applied_at"],
            "change_percent": round(max_percent, 2),
            "models": len(new_models),
        }
    )
    prices["history"] = history[-PRICING_HISTORY_LIMIT:]
    _save_prices(prices)
    _log(ctx, "info", f"牌价表已更新：v{document['version']}，模型 {len(new_models)} 个，变化 {max_percent:.1f}%")

    rebuild_note = _maybe_rebuild_ledger(ctx, config, new_models)

    return {
        "applied": True,
        "version": document["version"],
        "models": len(new_models),
        "change_percent": round(max_percent, 2),
        "rebuild": rebuild_note,
    }


def _apply_pending_prices() -> Optional[dict[str, Any]]:
    prices = _load_prices()
    pending = prices.get("pending")
    if not isinstance(pending, dict) or not pending.get("models"):
        return None
    pending["applied_at"] = _now_text()
    prices["active"] = pending
    prices["pending"] = None
    history = prices.get("history") if isinstance(prices.get("history"), list) else []
    history.append(
        {
            "version": pending.get("version"),
            "applied_at": pending["applied_at"],
            "change_percent": pending.get("change_percent", 0),
            "models": len(pending.get("models") or {}),
            "manual": True,
        }
    )
    prices["history"] = history[-PRICING_HISTORY_LIMIT:]
    _save_prices(prices)
    return pending


def _reject_pending_prices() -> bool:
    prices = _load_prices()
    if not prices.get("pending"):
        return False
    prices["pending"] = None
    _save_prices(prices)
    return True


async def _report_cost_by_prices(
    ctx: Any,
    config: Any,
    db_path: Path,
) -> tuple[Optional[float], dict[str, float], str, list[str]]:
    """按官方牌价算今天 0 点至今的成本。返回 (总额, 按模型名, 备注, 警告)。"""
    prices = _load_prices()
    active = prices.get("active") or {}
    models = _active_price_models(prices)
    if not models:
        return None, {}, "", []
    start_text = datetime.now().strftime("%Y-%m-%d 00:00:00")
    end_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total, per_key, _per_day, warnings = _compute_cost_range(
        db_path,
        models,
        start_text,
        end_text,
        getattr(config, "billing", None),
        exclude_keywords=_subscription_keywords(config),
    )
    if total is None:
        return None, {}, "", warnings
    per_name: dict[str, float] = {}
    for key, value in per_key.items():
        _provider, model = _split_price_key(key)
        per_name[model] = per_name.get(model, 0.0) + value
    note = "成本按官方牌价计算（牌价表 v{}）".format(str(active.get("version") or "?"))
    return total, per_name, note, warnings


LEDGER_FILENAME = "ledger.json"


def _ledger_path() -> Path:
    path = _data_dir() / LEDGER_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load_ledger() -> dict[str, Any]:
    path = _ledger_path()
    if not path.exists():
        return {"version": 1, "records": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "records": {}}


def _save_ledger(ledger: dict[str, Any]) -> None:
    _ledger_path().write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")


def _ledger_thanks_parts() -> tuple[list[str], list[str]]:
    """生成贡献榜：
    - 累计投喂 TOP3 保底（长期贡献者不掉榜）
    - 最近 3 天（今天/明天/后天窗口）内投喂过的人必定上榜，按窗口内金额降序优先展示
    返回 (名字列表, 名字+累计金额列表)；空账本时两个都是 []。"""
    ledger = _load_ledger()
    window_start = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    cumulative: dict[str, float] = {}
    window_amount: dict[str, float] = {}
    for day_key, day in ledger.get("records", {}).items():
        for item in day.get("donations", []):
            note = str(item.get("note") or "").strip() or "匿名"
            amt = float(item.get("amount", 0) or 0)
            cumulative[note] = cumulative.get(note, 0.0) + amt
            if str(day_key) >= window_start:
                window_amount[note] = window_amount.get(note, 0.0) + amt

    if not cumulative:
        return [], []

    top3 = [name for name, _ in sorted(cumulative.items(), key=lambda kv: -kv[1])[:3]]
    recent = sorted(window_amount, key=lambda name: -window_amount[name])
    ordered = list(dict.fromkeys([*recent, *top3]))
    amounts = [f"{name} {cumulative[name]:.2f} 元" for name in ordered]
    return ordered, amounts


def _ledger_thanks_line() -> str:
    names, amounts = _ledger_thanks_parts()
    if not names:
        return "感谢每一位群友的投喂🙏\n"
    suffix = "等" if len(names) > 6 else ""
    return f"特别感谢 {'、'.join(amounts)}{suffix} 的投喂🙏\n"


def _record_today_cost(cost: float) -> None:
    if not cost or cost <= 0:
        return
    try:
        ledger = _load_ledger()
        today = datetime.now().strftime("%Y-%m-%d")
        day = ledger["records"].setdefault(today, {"cost": 0.0, "donations": []})
        day["cost"] = round(float(cost), 4)
        _save_ledger(ledger)
    except Exception:
        pass


def _record_donation(amount: float, note: str = "") -> tuple[float, float, float]:
    try:
        ledger = _load_ledger()
        today = datetime.now().strftime("%Y-%m-%d")
        day = ledger["records"].setdefault(today, {"cost": 0.0, "donations": []})
        day["donations"].append(
            {
                "amount": round(float(amount), 2),
                "note": note,
                "at": datetime.now().strftime("%H:%M"),
            }
        )
        _save_ledger(ledger)
    except Exception:
        pass
    return _ledger_summary(ledger)


_ADJUST_CLEAR_WORDS = {"清空", "清除", "重置", "归零", "清零", "auto", "reset", "clear", "0"}


def _ledger_manual(ledger: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """手工修正量（元）。实际总额 = 账本估算/累计 + 修正量。"""
    ledger = ledger if isinstance(ledger, dict) else _load_ledger()
    manual = ledger.get("manual")
    return manual if isinstance(manual, dict) else {}


def _ledger_estimated_summary(ledger: Optional[dict[str, Any]] = None) -> tuple[float, float, float]:
    """估算口径：逐日 cost 之和 + 投喂记录之和。"""
    ledger = ledger if isinstance(ledger, dict) else _load_ledger()
    total_cost = 0.0
    total_donation = 0.0
    for day in ledger.get("records", {}).values():
        total_cost += float(day.get("cost", 0.0) or 0.0)
        for item in day.get("donations", []):
            total_donation += float(item.get("amount", 0.0) or 0.0)
    return total_donation, total_cost, total_donation - total_cost


def _ledger_summary(ledger: Optional[dict[str, Any]] = None) -> tuple[float, float, float]:
    """对外口径：账本值 + 手工修正量。"""
    ledger = ledger if isinstance(ledger, dict) else _load_ledger()
    donation, cost, _net = _ledger_estimated_summary(ledger)
    manual = _ledger_manual(ledger)
    cost += float(manual.get("cost_adjustment") or 0.0)
    donation += float(manual.get("donation_adjustment") or 0.0)
    return donation, cost, donation - cost


def _set_ledger_adjustment(
    field: str,
    value: Optional[float],
    add: bool = False,
) -> tuple[float, float, float]:
    """field 取 cost_adjustment / donation_adjustment；value 为 None 表示清零。

    修正量语义：实际总额 = 账本估算/累计 + 修正量。add=True 时在当前修正量上累加。
    """
    ledger = _load_ledger()
    manual = ledger.get("manual")
    if not isinstance(manual, dict):
        manual = {}
        ledger["manual"] = manual
    stamp_key = "cost_updated_at" if field == "cost_adjustment" else "donation_updated_at"
    current = float(manual.get(field) or 0.0)
    if value is None:
        manual[field] = 0.0
        manual.pop(stamp_key, None)
    else:
        manual[field] = round(current + float(value) if add else float(value), 2)
        manual[stamp_key] = _now_text()
    _save_ledger(ledger)
    return _ledger_summary(ledger)


def _extract_command_token(message: Any, kwargs: dict[str, Any], words: list[str]) -> str:
    """从命令参数里取出第一个词；兼容 SDK 的命名组与直接解析消息文本。"""
    token = _get_path(kwargs, "matched_groups.value") or _get_path(kwargs, "groups.value")
    if token is None:
        content = ""
        for path in ("message.content", "content", "text", "raw_message"):
            content = _get_path(kwargs, path) or _get_path(message, path)
            if isinstance(content, str) and content.strip():
                break
        pattern = r"^/(?:" + "|".join(re.escape(word) for word in words) + r")(?:\s+(\S+))?\s*$"
        match = re.search(pattern, (content or "").strip())
        if match:
            token = match.group(1)
    return str(token).strip() if token is not None else ""


def _parse_adjustment(token: str) -> tuple[Optional[float], bool, Optional[str]]:
    """返回 (数额, 是否累加, 错误信息)。空串或清零词 -> (None, False, None)。"""
    text = (token or "").strip()
    if not text:
        return None, False, None
    if text.lower() in _ADJUST_CLEAR_WORDS:
        return None, False, None
    add = text[0] in "+-"
    try:
        return float(text.lstrip("+")), add, None
    except ValueError:
        return None, False, f"无法识别金额：{text}"


def _describe_ledger_manual() -> str:
    manual = _ledger_manual()
    est_donation, est_cost, _est_net = _ledger_estimated_summary()
    donation, cost, net = _ledger_summary()
    cost_adjust = float(manual.get("cost_adjustment") or 0.0)
    donation_adjust = float(manual.get("donation_adjustment") or 0.0)
    lines = [
        "账本口径（实际 = 账本值 + 修正量）：",
        f"· 实际总消耗：{_money(cost)}",
        f"    账本估算 {_money(est_cost)}  修正 {cost_adjust:+.2f}",
        f"· 实际总捐赠：{_money(donation)}",
        f"    账本累计 {_money(est_donation)}  修正 {donation_adjust:+.2f}",
        f"· 净收入：{net:+.2f} 元",
        "",
        "设定：/消耗修正 120.5　累加：/消耗修正 +50　清零：/消耗修正 清空",
        "捐赠同：/捐赠修正",
    ]
    for key, label in (("cost_updated_at", "消耗"), ("donation_updated_at", "捐赠")):
        stamp = manual.get(key)
        if stamp:
            lines.append(f"（{label}修正于 {stamp}）")
    return "\n".join(lines)


def _money(value: float) -> str:
    return f"¥{float(value):.2f}"


def _extract_ledger_args(message: Any, kwargs: dict[str, Any]) -> tuple[Optional[float], str]:
    amount_raw = (
        _get_path(kwargs, "amount")
        or _get_path(kwargs, "matched_groups.amount")
        or _get_path(kwargs, "groups.amount")
    )
    note = (
        _get_path(kwargs, "note")
        or _get_path(kwargs, "matched_groups.note")
        or _get_path(kwargs, "groups.note")
    )
    if amount_raw is None:
        content = ""
        for path in ("message.content", "content", "text", "raw_message"):
            content = _get_path(kwargs, path) or _get_path(message, path)
            if isinstance(content, str) and content.strip():
                break
        match = re.search(r"/(?:记账|投喂)\s+([0-9]+(?:\.[0-9]+)?)(?:\s+(.*))?", content or "")
        if match:
            amount_raw = match.group(1)
            note = (match.group(2) or "").strip()
    if not amount_raw:
        return None, str(note or "").strip()
    try:
        return float(amount_raw), str(note or "").strip()
    except (TypeError, ValueError):
        return None, str(note or "").strip()


def _make_forward_node(segment_type: str, content: str, nickname: str = "麦麦") -> dict[str, Any]:
    return {
        "user_id": "0",
        "nickname": nickname,
        "segments": [{"type": segment_type, "content": content}],
    }


def _image_node(image: Any, nickname: str = "麦麦") -> dict[str, Any]:
    image_base64 = _extract_image_base64(image)
    if image_base64:
        return _make_forward_node("image", image_base64, nickname=nickname)
    if isinstance(image, str) and image.lstrip().startswith("<!doctype"):
        return _make_forward_node("text", image, nickname=nickname)
    return _make_forward_node("text", "图片生成失败，无法展示财报图。", nickname=nickname)


def _extract_image_base64(image: Any) -> str:
    if isinstance(image, bytes):
        return base64.b64encode(image).decode("utf-8")

    if isinstance(image, dict):
        for key in ("image_base64", "base64", "data", "content"):
            value = image.get(key)
            if isinstance(value, str) and value.strip():
                return _strip_data_url(value)
            if isinstance(value, bytes):
                return base64.b64encode(value).decode("utf-8")
        for key in ("path", "file_path", "filename"):
            value = image.get(key)
            if isinstance(value, str) and value.strip():
                encoded = _base64_from_file(value)
                if encoded:
                    return encoded
        return ""

    if isinstance(image, str):
        value = image.strip()
        if not value or value.startswith("<!doctype"):
            return ""
        if value.startswith("data:image/"):
            return _strip_data_url(value)
        encoded = _base64_from_file(value)
        if encoded:
            return encoded
        if _looks_like_base64(value):
            return value
    return ""


def _base64_from_file(value: str) -> str:
    try:
        path = Path(value)
        if path.exists() and path.is_file():
            return base64.b64encode(path.read_bytes()).decode("utf-8")
    except Exception:
        return ""
    return ""


def _strip_data_url(value: str) -> str:
    if "," in value and value.lstrip().startswith("data:image/"):
        return value.split(",", 1)[1].strip()
    return value.strip()


def _looks_like_base64(value: str) -> bool:
    clean = value.strip()
    if len(clean) < 64:
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\n\r")
    return all(char in allowed for char in clean)


def _forward_nodes_plain_text(nodes: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for node in nodes:
        for segment in node.get("segments", []):
            if segment.get("type") == "text":
                content = str(segment.get("content") or "").strip()
                if content:
                    parts.append(content)
            elif segment.get("type") == "image":
                parts.append("[图片]")
    return "\n\n".join(parts)


async def _send_forward(
    ctx: Any,
    nodes: list[dict[str, Any]],
    stream_id: Optional[str] = None,
) -> bool:
    sender = _get_path(ctx, "send")
    forward = getattr(sender, "forward", None)
    target_stream_id = stream_id or _get_stream_id(ctx)
    if not callable(forward):
        text = _forward_nodes_plain_text(nodes)
        text_method = getattr(sender, "text", None) or getattr(sender, "message", None)
        if callable(text_method):
            try:
                sent = await _maybe_await(text_method(text, target_stream_id))
            except TypeError:
                sent = await _maybe_await(text_method(text))
            return bool(sent)
        _log(ctx, "error", "当前上下文不支持发送转发消息")
        return False

    if not target_stream_id:
        _log(ctx, "error", "发送财报失败: 缺少 stream_id")
        return False

    plain_text = _forward_nodes_plain_text(nodes) or "[今日模型调用财报]"
    call_specs = (
        ((nodes, target_stream_id), {"storage_message": False, "processed_plain_text": plain_text}),
        ((nodes, target_stream_id), {}),
        ((), {"messages": nodes, "stream_id": target_stream_id, "storage_message": False, "processed_plain_text": plain_text}),
        ((), {"messages": nodes, "stream_id": target_stream_id}),
    )
    for args, kwargs in call_specs:
        try:
            sent = await _maybe_await(forward(*args, **kwargs))
            if not sent:
                _log(ctx, "error", "发送财报合并转发失败: send.forward 返回 False")
            return bool(sent)
        except TypeError:
            continue
        except Exception as exc:
            _log(ctx, "error", f"发送财报合并转发失败: {exc}")
            return False
    _log(ctx, "error", "发送财报合并转发失败: send.forward 参数不兼容")
    return False


async def _send_plain_messages(
    ctx: Any,
    nodes: list[dict[str, Any]],
    stream_id: Optional[str] = None,
) -> bool:
    sender = _get_path(ctx, "send")
    target_stream_id = stream_id or _get_stream_id(ctx)
    if not target_stream_id:
        _log(ctx, "error", "发送财报失败: 缺少 stream_id")
        return False

    sent_any = False
    for node in nodes:
        for segment in node.get("segments", []):
            segment_type = segment.get("type")
            content = str(segment.get("content") or "")
            if segment_type == "text":
                sent_any = await _send_text_segment(sender, content, target_stream_id) or sent_any
            elif segment_type == "image":
                sent_any = await _send_image_segment(sender, content, target_stream_id) or sent_any
    return sent_any


async def _send_text_segment(sender: Any, content: str, stream_id: str) -> bool:
    text_method = getattr(sender, "text", None) or getattr(sender, "message", None)
    if not callable(text_method):
        return False
    for args, kwargs in (
        ((content, stream_id), {}),
        ((content,), {"stream_id": stream_id}),
        ((content,), {}),
    ):
        try:
            sent = await _maybe_await(text_method(*args, **kwargs))
            return bool(sent)
        except TypeError:
            continue
    return False


async def _send_command_response(
    ctx: Any,
    content: str,
    stream_id: Optional[str] = None,
) -> bool:
    target_stream_id = stream_id or _get_stream_id(ctx)
    if not target_stream_id:
        _log(ctx, "warning", f"发送命令回应失败: 缺少 stream_id，回应内容: {content}")
        return False
    sender = _get_path(ctx, "send")
    sent = await _send_text_segment(sender, content, target_stream_id)
    if not sent:
        _log(ctx, "warning", f"发送命令回应失败: {content}")
    return sent


async def _send_image_segment(sender: Any, content: str, stream_id: str) -> bool:
    image_method = getattr(sender, "image", None)
    if not callable(image_method):
        return await _send_text_segment(sender, "[图片]", stream_id)
    for args, kwargs in (
        ((content, stream_id), {}),
        ((content,), {"stream_id": stream_id}),
        ((), {"image_base64": content, "stream_id": stream_id}),
        ((), {"base64": content, "stream_id": stream_id}),
        ((), {"content": content, "stream_id": stream_id}),
        ((content,), {}),
    ):
        try:
            sent = await _maybe_await(image_method(*args, **kwargs))
            return bool(sent)
        except TypeError:
            continue
    return False


# async def _try_send_audio(
#     ctx: Any,
#     file_location: str,
#     stream_id: Optional[str] = None,
# ) -> None:
#     sender = _get_path(ctx, "send")
#     audio = getattr(sender, "audio", None) or getattr(sender, "voice", None)
#     if callable(audio):
#         target_stream_id = stream_id or _get_stream_id(ctx)
#         try:
#             await _maybe_await(audio(file_location, stream_id=target_stream_id))
#         except TypeError:
#             await _maybe_await(audio(file_location))


async def _resolve_target_stream_id(ctx: Any, chat_type: str, target_id: str) -> Optional[str]:
    chat = _get_path(ctx, "chat")
    if chat is None:
        _log(ctx, "error", "定时发送财报失败: ctx.chat 不可用")
        return None

    method_names = (
        ("get_stream_by_group_id", "get_group_stream_by_group_id")
        if chat_type == "group"
        else ("get_stream_by_user_id", "get_private_stream_by_user_id")
    )
    for method_name in method_names:
        method = getattr(chat, method_name, None)
        if callable(method):
            try:
                stream = await _maybe_await(method(target_id, platform="qq"))
            except TypeError:
                try:
                    stream = await _maybe_await(method(target_id))
                except Exception as exc:
                    _log(ctx, "warning", f"解析定时财报目标失败: {method_name}({target_id}) 返回异常: {exc}")
                    continue
            except Exception as exc:
                _log(ctx, "warning", f"解析定时财报目标失败: {method_name}({target_id}) 返回异常: {exc}")
                continue

            stream_id = _stream_id_from_result(stream)
            if stream_id:
                return stream_id

    open_session = getattr(chat, "open_session", None)
    if callable(open_session):
        kwargs = {"platform": "qq", "chat_type": chat_type}
        if chat_type == "group":
            kwargs["group_id"] = target_id
        else:
            kwargs["user_id"] = target_id
        try:
            stream = await _maybe_await(open_session(**kwargs))
            stream_id = _stream_id_from_result(stream)
            if stream_id:
                return stream_id
        except Exception as exc:
            _log(ctx, "warning", f"打开定时财报目标会话失败: {chat_type} {target_id}: {exc}")

    return None


def _can_query(
    config: ExpensesSummaryConfig,
    ctx: Any = None,
    message: Any = None,
    kwargs: Optional[dict[str, Any]] = None,
) -> bool:
    if not config.permission.query_admin_only:
        return True
    return _is_admin(config, ctx, message, kwargs)


def _is_admin(
    config: ExpensesSummaryConfig,
    ctx: Any = None,
    message: Any = None,
    kwargs: Optional[dict[str, Any]] = None,
) -> bool:
    user_id = _get_user_id(ctx, message, kwargs)
    admins = {str(item).strip() for item in (config.permission.admins or []) if str(item).strip()}
    return bool(user_id and user_id in admins)


def _get_user_id(
    ctx: Any = None,
    message: Any = None,
    kwargs: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    for obj in (message, kwargs, ctx):
        for path in (
            "user_id",
            "sender.user_id",
            "sender.id",
            "sender.qq",
            "sender_id",
            "from_user_id",
            "operator_id",
            "user_info.user_id",
            "user_info.qq",
            "message_info.user_id",
            "message_info.sender_id",
            "message_info.platform_user_id",
            "message_info.sender.user_id",
            "message_info.user_info.user_id",
            "event.user_id",
            "event.sender.user_id",
            "event.message.user_id",
            "event.message.sender.user_id",
            "event.message.message_info.user_id",
        ):
            value = _get_path(obj, path)
            if value:
                return str(value)
    return None


def _extract_mode_argument(message: Any, kwargs: dict[str, Any]) -> str:
    for key in ("mode", "arg", "args", "text", "content"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return _last_command_part(value)

    for path in ("matched_groups.mode", "groups.mode", "message.content", "content", "text", "raw_message"):
        value = _get_path(kwargs, path) or _get_path(message, path)
        if isinstance(value, str) and value.strip():
            return _last_command_part(value)

    return ""


def _last_command_part(text: str) -> str:
    parts = text.strip().split()
    if len(parts) <= 1:
        return "" if text.strip().startswith("/") else text.strip()
    return parts[-1]


def _is_valid_mode_text(mode: str) -> bool:
    normalized = (mode or "").strip().lower()
    return normalized in {
        "默认",
        "default",
        "normal",
        "麦晨风",
        "maichenfeng",
        "mai-chenfeng",
        "huchenfeng",
        "fun",
    }


def _normalize_mode(mode: str) -> str:
    normalized = (mode or "").strip().lower()
    if normalized in {"麦晨风", "maichenfeng", "mai-chenfeng", "huchenfeng", "fun"}:
        return REPORT_MODE_MAICHENFENG
    return REPORT_MODE_DEFAULT


_TREND_LAYOUT_WORDS = (
    "大屏",
    "横屏",
    "横版",
    "电脑",
    "wide",
    "desktop",
    "landscape",
    "竖屏",
    "竖版",
    "手机",
    "portrait",
    "phone",
    "mobile",
)


def _normalize_layout(layout: Any) -> str:
    key = str(layout or "").strip().lower()
    if key in {"大屏", "横屏", "横版", "电脑", "wide", "desktop", "landscape", "pc"}:
        return LAYOUT_WIDE
    if key in {"竖屏", "竖版", "手机", "portrait", "phone", "mobile"}:
        return LAYOUT_PORTRAIT
    return ""


def _get_member(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _extract_layout_argument(message: Any, kwargs: dict[str, Any]) -> str:
    """取出 /消耗 后面的版式参数，兼容「/消耗 大屏」与「/消耗大屏」两种写法。"""
    for obj in (kwargs, message):
        for key in ("layout", "matched_groups", "groups", "arg", "args"):
            value = _get_member(obj, key)
            if isinstance(value, dict):
                value = value.get("layout")
            if isinstance(value, str) and value.strip():
                return value.strip()
    text = _first_present(
        _get_path(kwargs, "content"),
        _get_path(kwargs, "text"),
        _get_path(kwargs, "raw_message"),
        _get_path(kwargs, "message.content"),
        _get_path(message, "content"),
        _get_path(message, "raw_message"),
    )
    if not isinstance(text, str) or not text.strip():
        return ""
    tokens = text.strip().split()
    if len(tokens) > 1:
        return tokens[-1]
    head = tokens[0].lower()
    for word in _TREND_LAYOUT_WORDS:
        if head.endswith(word):
            return word
    return ""


def _seconds_until(time_text: str) -> float:
    now = datetime.now()
    try:
        hour, minute = [int(part) for part in time_text.split(":", 1)]
    except ValueError:
        hour, minute = 23, 30
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max((target - now).total_seconds(), 1)


def _iter_items(raw: Any) -> Iterable[Any]:
    raw = _unwrap_payload(raw)
    if raw is None:
        return []
    if isinstance(raw, dict):
        for key in ("models", "data", "items", "records", "result"):
            if isinstance(raw.get(key), list):
                return raw[key]
        return [dict({"name": key}, **value) if isinstance(value, dict) else {"name": key, "value": value}
                for key, value in raw.items()]
    if isinstance(raw, list):
        return raw
    return [raw]


def _extract_total(raw: Any, keys: tuple[str, ...]) -> float:
    series_total = _series_total(raw)
    if series_total:
        return series_total
    total = 0.0
    for item in _iter_items(raw):
        total += _pick_number(item, *keys)
    return total


def _series_total(raw: Any, today_only: bool = False) -> float:
    raw = _unwrap_payload(raw)
    if raw is None:
        return 0.0
    timestamps = _pick(raw, "timestamps", "time_labels", "labels")
    direct_total = _pick_number(raw, "total")
    if direct_total and not today_only:
        return direct_total
    values_by_key = _pick(raw, "values_by_key", "series", "data_by_key")
    if isinstance(values_by_key, dict):
        return sum(
            _sum_numeric_sequence(values, timestamps=timestamps, today_only=today_only)
            for values in values_by_key.values()
        )
    values = _pick(raw, "values", "data")
    if isinstance(values, (list, tuple)):
        return _sum_numeric_sequence(values, timestamps=timestamps, today_only=today_only)
    return 0.0


def _series_values_by_label(raw: Any, today_only: bool = False) -> dict[str, float]:
    raw = _unwrap_payload(raw)
    values_by_key = _pick(raw, "values_by_key", "series", "data_by_key")
    if not isinstance(values_by_key, dict):
        return {}
    labels_by_key = _pick(raw, "labels_by_key", "label_by_key", "names_by_key") or {}
    timestamps = _pick(raw, "timestamps", "time_labels", "labels")
    result: dict[str, float] = {}
    for key, values in values_by_key.items():
        label = str(
            labels_by_key.get(key)
            if isinstance(labels_by_key, dict) and labels_by_key.get(key)
            else key
        )
        result[label] = _sum_numeric_sequence(values, timestamps=timestamps, today_only=today_only)
    return result


def _sum_numeric_sequence(
    values: Any,
    timestamps: Any = None,
    today_only: bool = False,
) -> float:
    if isinstance(values, dict):
        total = 0.0
        for timestamp, item in values.items():
            if today_only and not _is_today_timestamp(timestamp):
                continue
            if isinstance(item, (int, float)):
                total += float(item)
            else:
                total += _pick_number(item, "value", "count", "total", "cost")
        return total
    if isinstance(values, (list, tuple)):
        total = 0.0
        timestamp_list = timestamps if isinstance(timestamps, (list, tuple)) else None
        if today_only and timestamp_list is None:
            return 0.0
        for index, item in enumerate(values):
            if today_only and timestamp_list is not None and not _is_today_timestamp(timestamp_list[index] if index < len(timestamp_list) else None):
                continue
            if isinstance(item, (int, float)):
                total += float(item)
            else:
                total += _pick_number(item, "value", "count", "total", "cost")
        return total
    if today_only and timestamps is not None and not _is_today_timestamp(timestamps):
        return 0.0
    try:
        return float(values or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_today_timestamp(value: Any) -> bool:
    parsed = _parse_timestamp(value)
    if parsed is None:
        return False
    return parsed.date() == date.today()


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _pick(item: Any, *keys: str, default: Any = None) -> Any:
    item = _unwrap_payload(item)
    for key in keys:
        if isinstance(item, dict) and key in item:
            return item[key]
        if hasattr(item, key):
            return getattr(item, key)
    return default


def _unwrap_payload(raw: Any) -> Any:
    current = raw
    seen = 0
    while isinstance(current, dict) and seen < 4:
        seen += 1
        if any(key in current for key in (
            "values_by_key",
            "items",
            "models",
            "records",
            "timestamps",
            "total",
        )):
            return current
        for key in ("data", "result", "payload"):
            value = current.get(key)
            if isinstance(value, (dict, list)):
                current = value
                break
        else:
            return current
    return current


def _pick_number(item: Any, *keys: str) -> float:
    value = _pick(item, *keys, default=0)
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _call_first(target: Any, names: list[str], *args: Any, **kwargs: Any) -> Any:
    for name in names:
        method = getattr(target, name, None)
        if callable(method):
            try:
                return method(*args, **kwargs)
            except TypeError:
                return method()
    return None


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _config_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int)):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError:
            items = [value]
    return [str(item).strip() for item in items if str(item).strip()]


def _stream_id_from_result(value: Any) -> Optional[str]:
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    stream_id = _get_stream_id(value)
    if stream_id:
        return stream_id
    for path in (
        "data.stream_id",
        "result.stream_id",
        "payload.stream_id",
        "stream.stream_id",
        "chat_stream.stream_id",
    ):
        candidate = _get_path(value, path)
        if candidate:
            return str(candidate)
    return None


def _get_stream_id(obj: Any) -> Optional[str]:
    for path in (
        "stream_id",
        "session_id",
        "chat_id",
        "chat_stream.stream_id",
        "message.stream_id",
        "message.session_id",
        "message.chat_id",
        "message.chat_stream.stream_id",
        "message.message_info.stream_id",
        "message.message_info.session_id",
        "message.message_info.chat_id",
        "event.stream_id",
        "event.session_id",
        "event.chat_id",
        "event.chat_stream.stream_id",
        "event.message.stream_id",
        "event.message.session_id",
        "event.message.chat_id",
        "event.message.chat_stream.stream_id",
        "event.message.message_info.stream_id",
        "event.message.message_info.session_id",
        "event.message.message_info.chat_id",
        "context.stream_id",
        "context.session_id",
        "context.chat_id",
        "ctx.stream_id",
        "ctx.session_id",
        "ctx.chat_id",
    ):
        value = _get_path(obj, path)
        if value:
            return str(value)
    return None


def _get_path(obj: Any, path: str) -> Any:
    current = obj
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


def _log(ctx: Any, level: str, message: str) -> None:
    logger = getattr(ctx, "logger", None)
    method = getattr(logger, level, None)
    if callable(method):
        method(message)


def create_plugin() -> ExpensesSummaryPlugin:
    return ExpensesSummaryPlugin()
