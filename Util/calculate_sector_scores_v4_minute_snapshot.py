# -*- coding: utf-8 -*-
"""
板块评分系统 V4（分钟K线快照版）
说明：
1. 由 master 文件每 10 分钟调用一次本脚本；本脚本每次只尝试处理一个快照，不包含 while/sleep。
2. 当天 09:30 的分钟K线股票集合固定为基准股票池，并保存到脚本同目录的 universe 文件。
3. 只处理计划中的精确时间点；若基准股票池或任意基准股票的目标分钟K线缺失/不完整，本次返回 RETRY，
   下一次 master 调用仍重试同一个最早未完成目标。
4. 原评分公式保留；盘中价格、成交额使用分钟K线，昨日收盘价及历史新高基准使用日线。
"""

import os
import json
import traceback
import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text, bindparam


# =========================================================
# 数据库配置：可通过环境变量覆盖
# =========================================================
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "root_secret_2026")
MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_PORT = os.getenv("MYSQL_PORT", "3306")
# 最多允许缺失或不完整的股票数量
MAX_MISSING_STOCKS = 20

def make_engine(database):
    from urllib.parse import quote_plus
    url = (
        f"mysql+pymysql://{quote_plus(MYSQL_USER)}:{quote_plus(MYSQL_PASSWORD)}"
        f"@{MYSQL_HOST}:{MYSQL_PORT}/{database}?charset=utf8mb4"
    )
    return create_engine(url, pool_pre_ping=True, pool_recycle=1800)

engine_quant = make_engine("quant_db")
engine_review = make_engine("trading_review")

SCRIPT_DIR = Path(__file__).resolve().parent
UNIVERSE_DIR = SCRIPT_DIR / "runtime_universe"
UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)


# =========================================================
# 计划快照时间：20 分钟一个快照
# =========================================================
MORNING_TARGETS = [
    dt.time(9, 30),
]
AFTERNOON_TARGETS = [
    # dt.time(13, 10), dt.time(13, 30), dt.time(13, 50),
    # dt.time(14, 10), dt.time(14, 30), dt.time(14, 50),
]
TARGET_TIMES = MORNING_TARGETS + AFTERNOON_TARGETS


def log(message):
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def get_limit_threshold(symbol):
    """保留原脚本的涨停阈值判断：创业板/科创板 20%，其他 10%。"""
    symbol = str(symbol)
    if symbol.startswith(("30", "68")):
        return 19.8
    return 9.8


def universe_file(trade_date):
    return UNIVERSE_DIR / f"sector_score_universe_{trade_date:%Y%m%d}.json"


def get_target_datetimes(trade_date):
    return [dt.datetime.combine(trade_date, t) for t in TARGET_TIMES]


def snapshot_exists(trade_date, target_dt):
    sql = text("""
        SELECT COUNT(*)
        FROM stk_sector_scores
        WHERE trade_date = :trade_date
          AND snapshot_time = :snapshot_time
    """)
    with engine_review.connect() as conn:
        return int(conn.execute(sql, {
            "trade_date": trade_date,
            "snapshot_time": target_dt
        }).scalar() or 0) > 0


def load_baseline_universe(trade_date):
    """
    读取已保存的固定基准股票池；若不存在，仅允许在 09:30 目标点生成。
    股票集合取 stk_min_kline 中当天 09:30:00 的 symbol。
    """
    # path = universe_file(trade_date)
    # if path.exists():
    #     try:
    #         data = json.loads(path.read_text(encoding="utf-8"))
    #         symbols = sorted(set(str(x) for x in data.get("symbols", []) if x))
    #         if symbols:
    #             return symbols
    #     except Exception as exc:
    #         log(f"读取基准股票池文件失败，将尝试重建：{exc}")

    baseline_dt = dt.datetime.combine(trade_date, dt.time(9, 30))
    sql = text("""
        SELECT DISTINCT symbol
        FROM stk_min_kline
        WHERE trade_time = :baseline_dt
          AND symbol IS NOT NULL
    """)
    with engine_quant.connect() as conn:
        symbols = [
            str(row[0])
            for row in conn.execute(sql, {"baseline_dt": baseline_dt}).fetchall()
            if row[0]
        ]

    if not symbols:
        return None

    # path.write_text(
    #     json.dumps({
    #         "trade_date": trade_date.isoformat(),
    #         "baseline_time": baseline_dt.strftime("%Y-%m-%d %H:%M:%S"),
    #         "count": len(symbols),
    #         "symbols": sorted(set(symbols)),
    #     }, ensure_ascii=False, indent=2),
    #     encoding="utf-8",
    # )
    # log(f"已固定当日 09:30 基准股票池：{len(set(symbols))} 只，文件：{path}")
    return sorted(set(symbols))


def get_next_pending_target(trade_date, now=None):
    """取最早的、已到时间但尚未保存的目标快照；缺数据时不跳过它。"""
    now = now or dt.datetime.now()
    for target_dt in get_target_datetimes(trade_date):
        if target_dt > now:
            continue
        if snapshot_exists(trade_date, target_dt):
            continue
        return target_dt
    return None




def load_target_minute_data(target_dt, baseline_symbols):
    """
    数据完整性：
    只要数据库当天存在任意一根 trade_time > target_dt 的有效分钟K线，
    即认为该股票的数据已更新到目标时间之后。
    例如目标时间10:10，最新记录为10:15，也视为完整。

    评分K线选择：
    仍从目标时间前后各2分钟的5根候选K线中选择：
    后1 -> 后2 -> 目标 -> 前1 -> 前2。

    不完整股票超过 MAX_MISSING_STOCKS 才返回 None。
    """
    if not baseline_symbols:
        log("基准股票池为空。")
        return None

    expected = set(str(s) for s in baseline_symbols)

    # -----------------------------------------------------
    # 1. 独立检查：数据库当天是否存在晚于目标时间的有效K线
    # -----------------------------------------------------
    completeness_sql = text("""
        SELECT DISTINCT symbol
        FROM stk_min_kline
        WHERE symbol IN :symbols
          AND trade_time > :target_dt
          AND trade_time < :next_day
          AND open IS NOT NULL
          AND high IS NOT NULL
          AND low IS NOT NULL
          AND close IS NOT NULL
          AND volume IS NOT NULL
          AND amount IS NOT NULL
    """).bindparams(
        bindparam("symbols", expanding=True)
    )

    next_day = dt.datetime.combine(
        target_dt.date() + dt.timedelta(days=1),
        dt.time(0, 0)
    )

    with engine_quant.connect() as conn:
        complete_rows = conn.execute(
            completeness_sql,
            {
                "symbols": sorted(expected),
                "target_dt": target_dt,
                "next_day": next_day,
            }
        ).fetchall()

    complete_symbols = {str(row[0]) for row in complete_rows}
    incomplete_symbols = expected - complete_symbols
    incomplete_count = len(incomplete_symbols)

    log(
        f"数据完整性检查：目标时间 {target_dt}，"
        f"基准股票 {len(expected)} 只，"
        f"存在更晚有效K线 {len(complete_symbols)} 只，"
        f"不存在更晚有效K线 {incomplete_count} 只。"
    )

    if incomplete_count > MAX_MISSING_STOCKS:
        log(
            f"数据不完整股票超过上限 "
            f"{MAX_MISSING_STOCKS} 只，返回 RETRY。"
            f"示例：{sorted(incomplete_symbols)[:10]}"
        )
        return None

    # -----------------------------------------------------
    # 2. 查询目标时间前后各2分钟，共5根候选K线
    # -----------------------------------------------------
    candidate_times = [
        target_dt - dt.timedelta(minutes=2),
        target_dt - dt.timedelta(minutes=1),
        target_dt,
        target_dt + dt.timedelta(minutes=1),
        target_dt + dt.timedelta(minutes=2),
    ]

    priority_times = [
        (target_dt + dt.timedelta(minutes=1), "后1分钟"),
        (target_dt + dt.timedelta(minutes=2), "后2分钟"),
        (target_dt, "目标分钟"),
        (target_dt - dt.timedelta(minutes=1), "前1分钟"),
        (target_dt - dt.timedelta(minutes=2), "前2分钟"),
    ]

    candidate_sql = text("""
        SELECT symbol, trade_time, open, high, low, close, volume, amount
        FROM stk_min_kline
        WHERE trade_time IN :times
          AND symbol IN :symbols
    """).bindparams(
        bindparam("times", expanding=True),
        bindparam("symbols", expanding=True),
    )

    with engine_quant.connect() as conn:
        df = pd.read_sql(
            candidate_sql,
            conn,
            params={
                "times": candidate_times,
                "symbols": sorted(expected),
            }
        )

    if df.empty:
        log("5根候选K线均无数据，无法计算快照。")
        return None

    df["symbol"] = df["symbol"].astype(str)
    df["trade_time"] = pd.to_datetime(df["trade_time"])

    required = ["open", "high", "low", "close", "volume", "amount"]
    valid_df = df.dropna(subset=required)

    selected_rows = []
    source_counts = {
        "后1分钟": 0,
        "后2分钟": 0,
        "目标分钟": 0,
        "前1分钟": 0,
        "前2分钟": 0,
    }

    # 只选择通过完整性检查的股票。
    # 不完整股票即使有前面的K线，也不参与本次评分。
    for symbol in sorted(complete_symbols):
        stock_rows = valid_df[valid_df["symbol"] == symbol]
        chosen = None

        for candidate_time, source_label in priority_times:
            candidates = stock_rows[
                stock_rows["trade_time"] == candidate_time
            ]

            if not candidates.empty:
                chosen = candidates.iloc[-1].copy()
                source_counts[source_label] += 1
                break

        if chosen is not None:
            selected_rows.append(chosen)

    if not selected_rows:
        log("没有可用于评分的有效候选K线，返回 RETRY。")
        return None

    result = pd.DataFrame(selected_rows).drop_duplicates(
        subset=["symbol"],
        keep="last",
    )

    log(
        "评分K线选择统计：" +
        "，".join(
            f"{name} {count}只"
            for name, count in source_counts.items()
        )
    )

    if incomplete_count:
        log(
            f"允许继续计算：忽略 {incomplete_count} 只"
            f"没有晚于目标时间有效K线的股票。"
        )

    return result




def load_intraday_aggregates(target_dt, baseline_symbols, selected_minute_df=None):
    """
    聚合每只股票从当日09:30到其选中评分K线时刻的：
    1. 最高价 high_agg
    2. 成交额 amount_agg

    只对 selected_minute_df 中实际选出的股票聚合。
    聚合缺失不超过 MAX_MISSING_STOCKS 时允许继续。
    """

    if selected_minute_df is None or selected_minute_df.empty:
        log("聚合失败：selected_minute_df 为空。")
        return None

    # 只针对实际选出评分K线的股票
    selected = selected_minute_df[
        ["symbol", "trade_time"]
    ].copy()

    selected["symbol"] = selected["symbol"].astype(str)
    selected["trade_time"] = pd.to_datetime(
        selected["trade_time"], errors="coerce"
    )

    selected = selected.dropna(subset=["trade_time"])
    selected = selected.drop_duplicates(
        subset=["symbol"], keep="last"
    )

    if selected.empty:
        log("聚合失败：没有有效的股票代码或K线时间。")
        return None

    selected_symbols = set(selected["symbol"])

    start_dt = dt.datetime.combine(
        target_dt.date(),
        dt.time(9, 30)
    )

    log(
        f"开始盘中聚合：评分股票 {len(selected_symbols)} 只，"
        f"聚合起点 {start_dt}。"
    )

    sql = text("""
        SELECT symbol, trade_time, high, amount
        FROM stk_min_kline
        WHERE trade_time >= :start_dt
          AND trade_time <= :max_trade_time
          AND symbol IN :symbols
    """).bindparams(
        bindparam("symbols", expanding=True)
    )

    max_trade_time = selected["trade_time"].max()

    with engine_quant.connect() as conn:
        raw = pd.read_sql(
            sql,
            conn,
            params={
                "start_dt": start_dt,
                "max_trade_time": max_trade_time,
                "symbols": sorted(selected_symbols),
            }
        )

    if raw.empty:
        log(
            "聚合失败：数据库未查询到盘中K线。"
            f"起点={start_dt}，截止={max_trade_time}，"
            f"股票数={len(selected_symbols)}。"
        )
        return None

    raw["symbol"] = raw["symbol"].astype(str)
    raw["trade_time"] = pd.to_datetime(
        raw["trade_time"], errors="coerce"
    )

    raw["high"] = pd.to_numeric(raw["high"], errors="coerce")
    raw["amount"] = pd.to_numeric(raw["amount"], errors="coerce")

    # 每只股票只能聚合到它自己选中的评分K线时间
    raw = raw.merge(
        selected.rename(
            columns={"trade_time": "selected_trade_time"}
        ),
        on="symbol",
        how="inner"
    )

    raw = raw[
        (raw["trade_time"] >= start_dt)
        & (raw["trade_time"] <= raw["selected_trade_time"])
    ].copy()

    if raw.empty:
        log("聚合失败：按每只股票的截止时间过滤后，结果为空。")
        return None

    # 统计有效数据，避免全空值被误判为有效
    raw["high_valid"] = raw["high"].notna()
    raw["amount_valid"] = raw["amount"].notna()

    agg = raw.groupby("symbol", as_index=False).agg(
        high_agg=("high", "max"),
        amount_agg=(
            "amount",
            lambda s: s.sum(min_count=1)
        ),
        has_high=("high_valid", "any"),
        has_amount=("amount_valid", "any"),
        minute_rows=("trade_time", "size"),
    )

    # 最高价和成交额都必须有效
    agg = agg[
        agg["has_high"]
        & agg["has_amount"]
        & agg["high_agg"].notna()
        & agg["amount_agg"].notna()
    ].copy()

    valid_symbols = set(agg["symbol"].astype(str))
    missing_symbols = selected_symbols - valid_symbols
    missing_count = len(missing_symbols)

    log(
        f"聚合诊断：原始K线 {len(raw)} 行，"
        f"选中股票 {len(selected_symbols)} 只，"
        f"聚合有效股票 {len(valid_symbols)} 只，"
        f"聚合缺失 {missing_count} 只。"
    )

    if missing_symbols:
        log(
            f"聚合缺失股票示例：{sorted(missing_symbols)[:20]}"
        )

    if missing_count > MAX_MISSING_STOCKS:
        log(
            f"聚合缺失 {missing_count} 只，"
            f"超过允许上限 {MAX_MISSING_STOCKS}，返回 RETRY。"
        )
        return None

    if agg.empty:
        log("聚合失败：没有任何有效聚合结果。")
        return None

    result = agg[
        ["symbol", "high_agg", "amount_agg"]
    ].copy()

    log(
        f"盘中聚合完成：有效 {len(result)} 只，"
        f"缺失 {missing_count} 只，允许继续计算。"
    )

    return result



def load_previous_close_and_highs(trade_date, baseline_symbols):
    """
    获取每只基准股票最近一个交易日收盘价，以及目标日之前的历史日线高点。
    新高比较仍使用目标日之前的日线 high，避免把当日盘中数据放进历史基准。
    """
    start_date = trade_date - dt.timedelta(days=400)
    sql_hist = text("""
        SELECT symbol, trade_date, high, close
        FROM stk_daily_kline
        WHERE trade_date >= :start_date
          AND trade_date < :trade_date
          AND symbol IN :symbols
        ORDER BY symbol, trade_date
    """).bindparams(bindparam("symbols", expanding=True))

    with engine_quant.connect() as conn:
        hist = pd.read_sql(sql_hist, conn, params={
            "start_date": start_date,
            "trade_date": trade_date,
            "symbols": list(baseline_symbols),
        })

    if hist.empty:
        log("目标日前的日线历史数据为空，无法计算昨收价和历史新高。")
        return None, None

    hist["symbol"] = hist["symbol"].astype(str)
    hist["trade_date"] = pd.to_datetime(hist["trade_date"])
    hist = hist.sort_values(["symbol", "trade_date"])

    # 每只股票最近一个交易日的收盘价
    prev_close = (
        hist.groupby("symbol", as_index=False)
        .tail(1)[["symbol", "close"]]
        .rename(columns={"close": "prev_close"})
    )

    # 取每只股票最近 250 个交易日数据，分别计算过去 20/60/250 日最高价
    highs = []
    for symbol, group in hist.groupby("symbol", sort=False):
        group = group.sort_values("trade_date")
        highs.append({
            "symbol": symbol,
            "max_20": group["high"].tail(20).max(),
            "max_60": group["high"].tail(60).max(),
            "max_250": group["high"].tail(250).max(),
        })
    high_df = pd.DataFrame(highs)

    expected = set(str(s) for s in baseline_symbols)

    # 清理无效的前收盘价
    prev_close["symbol"] = prev_close["symbol"].astype(str)
    prev_close = prev_close.dropna(subset=["prev_close"]).copy()
    prev_close = prev_close[prev_close["prev_close"] > 0].copy()

    valid_symbols = set(prev_close["symbol"])
    missing_symbols = sorted(expected - valid_symbols)

    log(
        f"历史数据检查：基准股票 {len(expected)} 只，"
        f"有有效前收盘价 {len(valid_symbols)} 只，"
        f"剔除 {len(missing_symbols)} 只。"
    )

    if missing_symbols:
        log(f"缺少前收盘价的股票示例：{missing_symbols[:20]}")

    # 所有股票都缺少有效前收盘价时，保留重试机制
    if prev_close.empty:
        log("没有任何有效前收盘价，本次评分需要重试。")
        return None, None

    return prev_close, high_df


def map_to_official(raw_db_name, official_sector_list):
    """保留原脚本的板块名称清洗与映射逻辑。"""
    if raw_db_name is None or pd.isna(raw_db_name):
        return None

    clean_name = str(raw_db_name).strip()
    for prefix in ["行业-", "概念-", "申万-", "中信-"]:
        if clean_name.startswith(prefix):
            clean_name = clean_name[len(prefix):]

    for suffix in ["Ⅱ", "Ⅲ"]:
        if clean_name.endswith(suffix):
            clean_name = clean_name[:-len(suffix)]
    clean_name = clean_name.strip()

    for off_name in official_sector_list:
        clean_off = str(off_name).replace("概念", "").replace("行业", "").strip()
        if clean_name == clean_off or clean_name == off_name:
            return off_name

    if "风电设备" in official_sector_list and ("风电" in clean_name or "风机" in clean_name):
        return "风电设备"

    # 原脚本的包含匹配兜底，先选最短差异更小的匹配项，降低误匹配风险
    candidates = []
    for off_name in official_sector_list:
        clean_off = str(off_name).replace("概念", "").replace("行业", "").strip()
        if clean_name and (clean_name in clean_off or clean_off in clean_name):
            candidates.append((abs(len(clean_name) - len(clean_off)), off_name))
    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
    return None


def calculate_sector_scores_v4(target_dt, baseline_symbols):
    """
    计算并写入一个目标时间的板块快照。
    成功返回 True；任何必需数据不足返回 False，供 master 下一轮重试。
    """
    trade_date = target_dt.date()
    log(f"开始计算板块评分：trade_date={trade_date}，snapshot_time={target_dt}")

    # A. 板块资金流：保留原公式输入
    flow_sql = text("""
        SELECT sector_name, net_inflow_amount, net_inflow_rate
        FROM stk_sector_fund_flow
        WHERE trade_date = :trade_date
    """)
    with engine_quant.connect() as conn:
        df_flow = pd.read_sql(flow_sql, conn, params={"trade_date": trade_date})

    if df_flow.empty:
        log(f"板块资金流数据尚未生成：{trade_date}，本次重试。")
        return False

    df_flow = df_flow.drop_duplicates(subset=["sector_name"], keep="last").set_index("sector_name")
    official_sector_list = df_flow.index.astype(str).tolist()

    # B. 目标分钟K线与盘中聚合
    df_minute = load_target_minute_data(target_dt, baseline_symbols)
    if df_minute is None:
        return False

    df_agg = load_intraday_aggregates(target_dt, baseline_symbols, df_minute)
    if df_agg is None:
        log("盘中累计最高价/成交额聚合不完整，本次重试。")
        return False

    # C. 昨收与历史新高
    prev_close, df_hist_high = load_previous_close_and_highs(trade_date, baseline_symbols)
    if prev_close is None or df_hist_high is None:
        return False

    # D. 加入名称和板块关系
    relation_sql = text("""
        SELECT s.symbol, s.name AS stock_name, r.sector_name AS raw_db_sector_name
        FROM stocks s
        JOIN stock_sector_relation r ON s.symbol = r.symbol
        WHERE s.symbol IN :symbols
    """).bindparams(bindparam("symbols", expanding=True))
    with engine_quant.connect() as conn:
        df_relation = pd.read_sql(relation_sql, conn, params={"symbols": list(baseline_symbols)})

    if df_relation.empty:
        log("stocks 与 stock_sector_relation 没有匹配到基准股票。")
        return False

    df_relation["symbol"] = df_relation["symbol"].astype(str)
    # 同一股票可以属于多个板块，所以按 symbol + sector 保留多行
    df = (
        df_minute.merge(df_agg, on="symbol", how="left", suffixes=("_target", "_agg"))
        .merge(prev_close, on="symbol", how="left")
        .merge(df_hist_high, on="symbol", how="left")
        .merge(df_relation, on="symbol", how="inner")
    )

    df["official_name"] = df["raw_db_sector_name"].apply(
        lambda x: map_to_official(x, official_sector_list)
    )
    df = df.dropna(subset=["official_name", "prev_close"]).copy()
    if df.empty:
        log("分钟K线与官方资金流板块无法映射，本次重试。")
        return False

    # 目标分钟 close 计算涨跌幅；累计 amount 用于资金集中度；盘中最高价用于触板判定
    df["chg_pct"] = (df["close"] / df["prev_close"] - 1) * 100
    df["is_limit"] = False
    df["hit_limit"] = False

    for idx, row in df.iterrows():
        threshold = get_limit_threshold(row["symbol"])
        limit_price = round(float(row["prev_close"]) * (1 + threshold / 100), 2)
        df.at[idx, "is_limit"] = (
            float(row["close"]) >= limit_price
            or np.isclose(float(row["close"]), limit_price, atol=1e-3)
        )
        df.at[idx, "hit_limit"] = (
            float(row["high_agg"]) >= limit_price
            or np.isclose(float(row["high_agg"]), limit_price, atol=1e-3)
        )

    df["is_h20"] = (df["close"] > df["max_20"]).fillna(False).astype(int)
    df["is_h60"] = (df["close"] > df["max_60"]).fillna(False).astype(int)
    df["is_h250"] = (df["close"] > df["max_250"]).fillna(False).astype(int)

    # E. 当日攻击股票名单
    attack_sql = text("""
        SELECT DISTINCT symbol
        FROM stk_market_attack_log
        WHERE trade_date = :trade_date
    """)
    with engine_quant.connect() as conn:
        attack_symbols = set(str(r[0]) for r in conn.execute(
            attack_sql, {"trade_date": trade_date}
        ).fetchall())

    # 前一交易日最后一份板块排名，用于 continuity_score
    previous_day_sql = text("""
        SELECT sector_name, rank_pos
        FROM stk_sector_scores
        WHERE trade_date = (
            SELECT MAX(trade_date)
            FROM stk_sector_scores
            WHERE trade_date < :trade_date
        )
          AND snapshot_time = (
            SELECT MAX(snapshot_time)
            FROM stk_sector_scores
            WHERE trade_date = (
                SELECT MAX(trade_date)
                FROM stk_sector_scores
                WHERE trade_date < :trade_date
            )
          )
    """)
    with engine_review.connect() as conn:
        prev_rows = conn.execute(previous_day_sql, {"trade_date": trade_date}).fetchall()
    prev_rank = {str(r[0]): int(r[1]) for r in prev_rows if r[1] is not None}

    sector_results = []
    for name in official_sector_list:
        group = df[df["official_name"] == name].copy()
        if group.empty:
            continue

        f = df_flow.loc[name]
        inflow_amount = float(f["net_inflow_amount"] or 0)
        inflow_rate = float(f["net_inflow_rate"] or 0)

        # 1. Money score (30) —— 保留原公式
        m_score = (
            min(max(inflow_amount * 1.5, 0), 15)
            + min(max(inflow_rate * 1, 0), 10)
            + (5 if inflow_amount > 0 else 0)
        )

        # 一只股票若在同一板块重复出现，仅计算一次
        unique_group = group.drop_duplicates(subset=["symbol"], keep="last")

        # 2. Profit effect score —— 保留原脚本计算方式
        up_rate = (unique_group["chg_pct"] > 0).sum() / len(unique_group)
        limit_count = int(unique_group["is_limit"].sum())
        hit_limit_count = int(unique_group["hit_limit"].sum())
        broken_rate = (
            (hit_limit_count - limit_count) / hit_limit_count
            if hit_limit_count > 0 else 0
        )
        profit_s = (
            up_rate * 20
            + min(limit_count * 2, 10)
            + max(5 * (1 - broken_rate), 0)
        )

        # 3. Leader strength —— 保留原公式，leader 按盘中累计成交额排序
        leaders = unique_group.sort_values("amount_agg", ascending=False).head(5)
        leader_pct = leaders["chg_pct"].mean() if not leaders.empty else 0
        if leader_pct >= 3:
            core_score = 5
        elif leader_pct >= 0:
            core_score = 3
        else:
            core_score = 0

        l_count = int(unique_group["is_limit"].sum())
        if l_count >= 20:
            limit_score = 10
        elif l_count >= 10:
            limit_score = 6
        else:
            limit_score = 0

        top_amount = float(leaders["amount_agg"].sum())
        sector_amount = float(unique_group["amount_agg"].sum())
        amount_ratio = top_amount / sector_amount if sector_amount > 0 else 0
        if amount_ratio >= 0.3:
            amount_score = 5
        elif amount_ratio >= 0.15:
            amount_score = 3
        else:
            amount_score = 1
        leader_s = core_score + limit_score + amount_score

        # 4. Attack score (10) —— 保留原公式
        attack_s = min(int(unique_group["symbol"].isin(attack_symbols).sum()), 10)

        # 5. Continuity base score (10) —— 前一交易日最新排名
        p_rank = prev_rank.get(name)
        if p_rank == 1:
            cont_s = 10
        elif p_rank is not None and p_rank <= 3:
            cont_s = 8
        elif p_rank is not None:
            cont_s = 6
        else:
            cont_s = 5

        avg_pct_change = unique_group["chg_pct"].mean()
        sector_results.append({
            "trade_date": trade_date,
            "sector_name": name,
            "avg_pct_change": round(float(avg_pct_change), 3) if pd.notna(avg_pct_change) else None,
            "money_score": float(m_score),
            "profit_score": float(profit_s),
            "leader_score": float(leader_s),
            "attack_score": float(attack_s),
            "continuity_score": float(cont_s),
            "total_score": float(m_score + profit_s + leader_s + attack_s + cont_s),
            "high_20d_count": int(unique_group["is_h20"].sum()),
            "high_60d_count": int(unique_group["is_h60"].sum()),
            "high_250d_count": int(unique_group["is_h250"].sum()),
        })

    if not sector_results:
        log("没有生成任何板块评分结果，本次重试。")
        return False

    # F. 排名、排名变化、持续性（历史只按 distinct trade_date 计数）
    df_res = pd.DataFrame(sector_results).sort_values("total_score", ascending=False).reset_index(drop=True)
    df_res["rank_pos"] = range(1, len(df_res) + 1)

    with engine_review.connect() as conn:
        rows = conn.execute(text("""
            SELECT sector_name, rank_pos
            FROM stk_sector_scores
            WHERE trade_date = :trade_date
              AND snapshot_time = (
                SELECT MAX(snapshot_time)
                FROM stk_sector_scores
                WHERE trade_date = :trade_date
                  AND snapshot_time < :snapshot_time
              )
        """), {"trade_date": trade_date, "snapshot_time": target_dt}).fetchall()
    previous_snapshot_rank = {str(r[0]): int(r[1]) for r in rows if r[1] is not None}
    df_res["rank_change"] = df_res.apply(
        lambda row: previous_snapshot_rank.get(row["sector_name"], int(row["rank_pos"]))
                    - int(row["rank_pos"])
                    if row["sector_name"] in previous_snapshot_rank else 0,
        axis=1
    )

    with engine_review.connect() as conn:
        hist_dates = [
            r[0] for r in conn.execute(text("""
                SELECT DISTINCT trade_date
                FROM stk_sector_scores
                WHERE trade_date < :trade_date
                ORDER BY trade_date DESC
                LIMIT 6
            """), {"trade_date": trade_date}).fetchall()
        ]

        if hist_dates:
            hist_sql = text("""
                SELECT sector_name, COUNT(DISTINCT trade_date) AS cnt
                FROM stk_sector_scores
                WHERE trade_date IN :dates
                  AND rank_pos <= 15
                GROUP BY sector_name
            """).bindparams(bindparam("dates", expanding=True))
            hist_counts = pd.read_sql(hist_sql, conn, params={"dates": hist_dates}).set_index("sector_name")["cnt"].to_dict()
        else:
            hist_counts = {}

        # 当天此前已完成的快照：同一板块若之前进入前15，也计入当前连续性
        today_sql = text("""
            SELECT sector_name, MAX(CASE WHEN rank_pos <= 15 THEN 1 ELSE 0 END) AS in_top15
            FROM stk_sector_scores
            WHERE trade_date = :trade_date
              AND snapshot_time < :snapshot_time
            GROUP BY sector_name
        """)
        today_rows = conn.execute(today_sql, {
            "trade_date": trade_date,
            "snapshot_time": target_dt
        }).fetchall()
    today_top15 = {str(r[0]): int(r[1]) for r in today_rows}

    df_res["persistence_7d"] = df_res.apply(
        lambda row: int(hist_counts.get(row["sector_name"], 0))
                    + (1 if int(row["rank_pos"]) <= 15 else 0)
                    + (1 if today_top15.get(row["sector_name"], 0) else 0),
        axis=1
    )
    # 防止同一天多个快照重复增加持久性：以上今日记录只按“是否曾进入前15”加一次
    df_res["is_leader"] = (df_res["persistence_7d"] >= 3).astype(int)

    # G. 写入新高明细（同一股票/板块/日期按主键更新）
    detail = df[(
        (df["is_h20"] == 1) | (df["is_h60"] == 1) | (df["is_h250"] == 1)
    )].copy()
    if not detail.empty:
        detail = detail[[
            "symbol", "stock_name", "official_name", "close",
            "is_h20", "is_h60", "is_h250"
        ]].drop_duplicates(subset=["symbol", "official_name"])
        detail["trade_date"] = trade_date
        detail = detail.rename(columns={
            "official_name": "sector_name",
            "is_h20": "high_20d",
            "is_h60": "high_60d",
            "is_h250": "high_250d",
        })
        detail = detail[[
            "trade_date", "symbol", "stock_name", "sector_name",
            "high_20d", "high_60d", "high_250d", "close"
        ]]
        with engine_review.begin() as conn:
            detail.to_sql("tmp_high_detail", conn, if_exists="replace", index=False)
            conn.execute(text("""
                INSERT INTO stk_new_high_detail
                (trade_date, symbol, stock_name, sector_name, high_20d, high_60d, high_250d, close, created_at)
                SELECT trade_date, symbol, stock_name, sector_name, high_20d, high_60d, high_250d, close, NOW()
                FROM tmp_high_detail
                ON DUPLICATE KEY UPDATE
                    high_20d = VALUES(high_20d),
                    high_60d = VALUES(high_60d),
                    high_250d = VALUES(high_250d),
                    close = VALUES(close)
            """))
            conn.execute(text("DROP TABLE IF EXISTS tmp_high_detail"))

    # H. 保存快照。snapshot_time 使用目标时间，而不是脚本实际运行时间。
    save_sql = text("""
        INSERT INTO stk_sector_scores
        (
            trade_date, sector_name, money_score, profit_score, leader_score,
            attack_score, continuity_score, total_score, avg_pct_change,
            rank_pos, persistence_7d, is_leader, high_20d_count,
            high_60d_count, high_250d_count, snapshot_time, rank_change
        )
        VALUES
        (
            :trade_date, :sector_name, :money_score, :profit_score, :leader_score,
            :attack_score, :continuity_score, :total_score, :avg_pct_change,
            :rank_pos, :persistence_7d, :is_leader, :high_20d_count,
            :high_60d_count, :high_250d_count, :snapshot_time, :rank_change
        )
        ON DUPLICATE KEY UPDATE
            money_score = VALUES(money_score),
            profit_score = VALUES(profit_score),
            leader_score = VALUES(leader_score),
            attack_score = VALUES(attack_score),
            continuity_score = VALUES(continuity_score),
            total_score = VALUES(total_score),
            avg_pct_change = VALUES(avg_pct_change),
            rank_pos = VALUES(rank_pos),
            persistence_7d = VALUES(persistence_7d),
            is_leader = VALUES(is_leader),
            high_20d_count = VALUES(high_20d_count),
            high_60d_count = VALUES(high_60d_count),
            high_250d_count = VALUES(high_250d_count),
            rank_change = VALUES(rank_change)
    """)

    with engine_review.begin() as conn:
        for _, row in df_res.iterrows():
            params = row.to_dict()
            params["snapshot_time"] = target_dt
            conn.execute(save_sql, params)

    leaders = df_res[df_res["is_leader"] == 1]["sector_name"].tolist()
    log(f"快照保存成功：{target_dt}；板块数：{len(df_res)}")
    log(f"当前龙头板块：{', '.join(leaders) if leaders else '无'}")

    rising = df_res[df_res["rank_change"] > 0].sort_values("rank_change", ascending=False).head(10)
    if rising.empty:
        log("排名上升板块：无")
    else:
        log("排名上升前 10：")
        for _, row in rising.iterrows():
            log(f"  {row['sector_name']:<20} 排名={int(row['rank_pos'])} 变化=+{int(row['rank_change'])}")

    return True


def run_once():
    """供 master 文件调用：单次运行，只处理一个目标时间。"""
    now = dt.datetime.now()
    today = now.date()

    log("=" * 80)
    log("板块评分脚本启动：单次执行模式（循环由 master 控制）")
    log(f"当前时间：{now}")
    log("=" * 80)

    try:
        # 交易日判断：没有当天 09:30 K线时，不生成其他时间的基准池
        baseline_symbols = load_baseline_universe(today)
        if not baseline_symbols:
            log("09:30 基准股票池尚未准备好，本次不计算；等待 master 下一轮调用。")
            return {"status": "RETRY", "target_time": None, "message": "09:30 基准股票池尚未就绪"}

        target_dt = get_next_pending_target(today, now)
        if target_dt is None:
            log("当前没有到期且尚未完成的目标快照。")
            return {"status": "NO_TARGET", "target_time": None, "message": "没有待处理目标"}

        log(f"本次处理目标时间：{target_dt}")
        success = calculate_sector_scores_v4(target_dt, baseline_symbols)
        if success:
            return {
                "status": "SUCCESS",
                "target_time": target_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "message": "快照计算成功",
            }

        log(f"目标 {target_dt} 数据不完整或计算未完成；保留当前目标，等待 master 下一轮调用。")
        return {
            "status": "RETRY",
            "target_time": target_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "message": "目标数据不完整或计算未完成",
        }
    except Exception as exc:
        log(f"单次执行异常：{exc}")
        traceback.print_exc()
        return {"status": "ERROR", "target_time": None, "message": str(exc)}


if __name__ == "__main__":
    try:
        result = run_once()
        log(f"本次执行状态：{result['status']}")
        log(f"执行结果：{result['message']}")
    finally:
        engine_quant.dispose()
        engine_review.dispose()
