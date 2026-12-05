"""近期消耗分析的数据层验证：造一个最小 llm_usage 库，跑 SQL 与聚合。

覆盖：
1. _query_usage_breakdown 的 SQL 能跑通并保留 task / 小时桶
2. _collect_trend_data 补齐空天、按任务聚合、订阅关键词排除
3. _build_trend_html 两种版式都能出完整文档
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plugin  # noqa: E402

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("  [OK]   " if condition else "  [FAIL] ") + name + (f"  {detail}" if detail else ""))
    if not condition:
        FAILURES.append(name)


tmpdir = Path(tempfile.mkdtemp(prefix="trend_test_"))
db_path = tmpdir / "MaiBot.db"
connection = sqlite3.connect(db_path)
connection.executescript(
    """
    CREATE TABLE llm_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        model_name VARCHAR(255) NOT NULL,
        model_assign_name VARCHAR(255),
        model_api_provider_name VARCHAR(255) NOT NULL,
        session_id VARCHAR(255) NOT NULL,
        task_name VARCHAR(100),
        request_type VARCHAR(50) NOT NULL,
        time_cost FLOAT,
        timestamp DATETIME,
        prompt_tokens INTEGER NOT NULL,
        completion_tokens INTEGER NOT NULL,
        total_tokens INTEGER NOT NULL,
        prompt_cache_enabled BOOLEAN DEFAULT 0 NOT NULL,
        prompt_cache_hit_tokens INTEGER DEFAULT 0 NOT NULL,
        prompt_cache_miss_tokens INTEGER DEFAULT 0 NOT NULL,
        cost FLOAT NOT NULL
    );
    """
)

today = datetime.now()
rows = []
for days_ago, hour, task, hit, miss, out, native in [
    (0, 10, "planner", 100_000, 900_000, 50_000, 0.30),
    (0, 11, "planner", 50_000, 450_000, 25_000, 0.15),
    (0, 20, "replyer", 20_000, 80_000, 10_000, 0.04),
    (0, 21, "vlm", 0, 30_000, 5_000, 0.02),
    (0, 22, "embedding", 0, 10_000, 0, 0.0),
    (1, 9, "planner", 30_000, 300_000, 20_000, 0.10),
    (3, 15, "learner", 0, 120_000, 8_000, 0.05),
]:
    moment = (today - timedelta(days=days_ago)).replace(
        hour=hour, minute=10, second=0, microsecond=0
    )
    rows.append(
        (
            "deepseek-flash",
            "deepseek-flash-vl",
            "DeepSeek",
            "sess",
            task,
            task,
            1.0,
            moment.strftime("%Y-%m-%d %H:%M:%S"),
            hit + miss,
            out,
            hit + miss + out,
            1 if hit else 0,
            hit,
            miss,
            native,
        )
    )
connection.executemany(
    "INSERT INTO llm_usage (model_name, model_assign_name, model_api_provider_name, session_id,"
    " task_name, request_type, time_cost, timestamp, prompt_tokens, completion_tokens,"
    " total_tokens, prompt_cache_enabled, prompt_cache_hit_tokens, prompt_cache_miss_tokens, cost)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    rows,
)
connection.commit()
connection.close()

print("\n[1] _query_usage_breakdown")
old_resolve = plugin._resolve_db_path
old_prices = plugin._load_prices
old_active = plugin._active_price_models
plugin._resolve_db_path = lambda: db_path  # type: ignore[assignment]
plugin._load_prices = lambda: {"active": {"version": 7}}  # type: ignore[assignment]
plugin._active_price_models = lambda prices=None: {}  # type: ignore[assignment]

start = (today - timedelta(days=29)).strftime("%Y-%m-%d 00:00:00")
end = (today + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
breakdown = plugin._query_usage_breakdown(db_path, start, end, {})
check("聚合结果非空", bool(breakdown), f"{len(breakdown or [])} 行")
check("保留小时桶", all(len(str(row["bucket"])) == 13 for row in breakdown or []))
tasks = {row["task"] for row in breakdown or []}
check("保留 task 名", {"planner", "replyer", "vlm", "embedding"} <= tasks, str(sorted(tasks)))

print("\n[2] _collect_trend_data")
config = plugin.ExpensesSummaryConfig()
config.trend.days = 30
config.pricing.enabled = False  # 走原生 cost，便于断言
data = plugin._collect_trend_data(config)
check("补齐 30 天", len(data.days) == 30, f"{len(data.days)} 天")
check("今日成本 = 0.30+0.15+0.04+0.02", abs(data.today_cost - 0.51) < 1e-6, f"{data.today_cost}")
check("今日任务已聚合", [item.name for item in data.tasks] == ["planner", "replyer", "vlm"], str([item.name for item in data.tasks]))
check("planner 合并两小时", abs(data.tasks[0].cost - 0.45) < 1e-6, f"{data.tasks[0].cost}")
check("最早一天无记录为 0", data.days[0].cost == 0, str(data.days[0]))
check("今天落在最后一天", data.days[-1].day == today.strftime("%Y-%m-%d"), data.days[-1].day)
check("任务中文标签", data.tasks[0].label == "决策规划", data.tasks[0].label)
check("近 7 天合计", abs(data.week_cost - 0.66) < 1e-6, f"{data.week_cost}")
check("前 7 天无记录", data.prev_week_cost == 0, f"{data.prev_week_cost}")
week_names = [item.name for item in data.week_tasks]
check("近 7 天任务含 learner", "learner" in week_names and "planner" in week_names, str(week_names))
check("近 7 天 planner 合并 3 行", abs(next(i for i in data.week_tasks if i.name == "planner").cost - 0.55) < 1e-6)
check("今日命中 token", data.today_hit == 170000, str(data.today_hit))
check("今日未命中 token", data.today_miss == 1470000, str(data.today_miss))
check("今日输出 token", data.today_out == 90000, str(data.today_out))
check("原生口径备注", "原生" in data.note, data.note)

print("\n[3] 订阅关键词排除")
config2 = plugin.ExpensesSummaryConfig()
config2.billing = plugin.BillingConfig()
config2.pricing.enabled = False
config2.billing.mode = "hybrid"
config2.billing.subscription_models = ["deepseek-flash-vl"]
data2 = plugin._collect_trend_data(config2)
check("订阅模型不再计入按量", "planner" not in [item.name for item in data2.tasks], str([item.name for item in data2.tasks]))
check("订阅日均单独成项", any(item.name == "subscription" for item in data2.tasks), str([item.name for item in data2.tasks]))

print("\n[6] 牌价路径")
models = {
    "DeepSeek||deepseek-flash": plugin._normalize_price_entry(
        {
            "currency": "CNY",
            "bands": [
                {"tz": "Asia/Shanghai", "hours": [[8, 12]], "cache_hit": 0.04, "cache_miss": 2.0, "output": 8.0},
                {"tz": "Asia/Shanghai", "hours": None, "cache_hit": 0.02, "cache_miss": 1.0, "output": 4.0},
            ],
        }
    )
}
plugin._active_price_models = lambda prices=None: models  # type: ignore[assignment]
config3 = plugin.ExpensesSummaryConfig()
config3.billing = plugin.BillingConfig()
config3.pricing.enabled = True
data3 = plugin._collect_trend_data(config3)
check("牌价口径高于原生", data3.today_cost > data.today_cost, f"{data3.today_cost:.4f} vs {data.today_cost:.4f}")
planner3 = next((item for item in data3.tasks if item.name == "planner"), None)
check("高峰时段按高峰价", planner3 is not None and abs(planner3.cost - 3.3060) < 0.01, f"{planner3.cost if planner3 else None}")
check("牌价备注", "牌价" in data3.note, data3.note)
check("无兜底警告", not data3.warnings, str(data3.warnings))

print("\n[7] 两种版式都能出文档")
for layout in (plugin.LAYOUT_PORTRAIT, plugin.LAYOUT_WIDE):
    doc = plugin._build_trend_html(data, layout, 30)
    ok = doc.startswith("<!doctype html>") and doc.rstrip().endswith("</html>") and "近期消耗分析" in doc
    check(f"{layout} 文档完整", ok, f"{len(doc)} bytes")
wide_doc = plugin._build_trend_html(data, plugin.LAYOUT_WIDE, 30)
portrait_doc = plugin._build_trend_html(data, plugin.LAYOUT_PORTRAIT, 30)
for title in ("近 7 天任务开销", "本周与上周", "今日 token 结构"):
    check(f"大屏含「{title}」", title in wide_doc)
    check(f"竖屏不含「{title}」", title not in portrait_doc)
check("版式宽度可辨认", "body class=\"wide\"" in plugin._build_trend_html(data, "大屏", 30))
check("未知版式回落竖屏", "body class=\"portrait\"" in plugin._build_trend_html(data, "??", 30))

print("\n[8] 命令正则")
import re  # noqa: E402

pattern = re.compile(plugin.TREND_COMMAND_PATTERN)
for text in ("/消耗", "/消耗 大屏", "/消耗大屏", "/消耗竖屏", "/消耗趋势", "/近期消耗", "/expensetrend"):
    check(f"{text} 能触发", bool(pattern.match(text)))
# 账本指令 /消耗修正 必须不被吞掉
for text in ("/消耗修正", "/消耗修正 120.5", "/消耗修正 +50", "/消耗修正 清空", "/捐赠修正"):
    check(f"{text} 不误触", not pattern.match(text))

print("\n[9] 参数解析")
class Msg:
    def __init__(self, content):
        self.content = content

check("/消耗 → 空参数", plugin._extract_layout_argument(Msg("/消耗"), {}) == "")
check("/消耗 大屏 → 大屏", plugin._extract_layout_argument(Msg("/消耗 大屏"), {}) == "大屏")
check("/消耗大屏 → 大屏（无空格）", plugin._extract_layout_argument(Msg("/消耗大屏"), {}) == "大屏")
check("匹配组优先", plugin._extract_layout_argument(Msg("/消耗 竖屏"), {"layout": "大屏"}) == "大屏")
check("大屏归一化", plugin._normalize_layout("横屏") == plugin.LAYOUT_WIDE)
check("默认竖屏", plugin._normalize_layout("") == "")

print("\n[10] 财报附带趋势图")
import asyncio  # noqa: E402

reporters = plugin.ReportData(
    date_text="2026年12月05日",
    total_requests=10,
    total_replies=2,
    total_cost=0.5,
    model_costs=[],
)
report_cfg = plugin.ExpensesSummaryConfig()
base_nodes = plugin._build_forward_nodes(reporters, {"image_base64": "QUJD"}, "default", report_cfg, nickname="麦麦")
extra_nodes = plugin._build_forward_nodes(
    reporters,
    {"image_base64": "QUJD"},
    "default",
    report_cfg,
    nickname="麦麦",
    extra_images=[{"image_base64": "REVG"}],
)
check("不附带时节点数不变", len(base_nodes) == 4, str(len(base_nodes)))
check("附带多一个节点", len(extra_nodes) == 5, str(len(extra_nodes)))
check("附带图紧跟财报图", extra_nodes[2]["segments"][0]["type"] == "image", str(extra_nodes[2]["segments"][0]["type"]))
check("附带图内容正确", extra_nodes[2]["segments"][0]["content"] == "REVG", extra_nodes[2]["segments"][0]["content"][:12])
check("感谢语仍收尾", extra_nodes[-1]["segments"][0]["type"] == "text")
report_cfg.trend.in_report = False
check("默认关闭时不出图", asyncio.run(plugin._render_report_trend_image(None, report_cfg)) == [])

plugin._resolve_db_path = old_resolve  # type: ignore[assignment]

print("\n[11] 只读连接与缺列降级")
ro_failed = False
try:
    ro = plugin._open_usage_db(db_path)
    try:
        ro.execute("DELETE FROM llm_usage")
        ro.commit()
    except Exception:
        ro_failed = True
    finally:
        ro.close()
except Exception:
    ro_failed = True
check("mode=ro 拒绝写入", ro_failed)


def _fake_conn(cols):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE llm_usage (" + ", ".join(f"{name} TEXT" for name in cols) + ")")
    return conn


expr_both = plugin._trend_task_expression(_fake_conn(["task_name", "request_type"]))
expr_request = plugin._trend_task_expression(_fake_conn(["request_type"]))
expr_none = plugin._trend_task_expression(_fake_conn(["dummy"]))
check("两列都在 → task_name 优先", "task_name" in expr_both, expr_both)
check("只剩 request_type → 降级", "task_name" not in expr_request and "request_type" in expr_request, expr_request)
check("都没有 → 空任务维度", expr_none == "'' AS task", expr_none)
plugin._load_prices = old_prices  # type: ignore[assignment]
plugin._active_price_models = old_active  # type: ignore[assignment]

print("\n" + "=" * 72)
if FAILURES:
    print(f"失败 {len(FAILURES)} 项: {FAILURES}")
    sys.exit(1)
print("全部通过")
