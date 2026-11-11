
# -*- coding: utf-8 -*-
"""
国家队宽基ETF资金行为监控系统 V1.0

数据来源:
    quant_db.stk_etf_daily_kline

配置来源:
    quant_db.etf_monitor_pool

输出:
    quant_db.etf_capital_monitor
    quant_db.etf_market_capital_monitor

说明:
    本程序只根据ETF日线成交额和价格行为识别疑似承接/卖压，
    不代表真实国家队账户的交易记录。
"""

import os
import sys
import logging
from datetime import datetime, timedelta
from decimal import Decimal

import pymysql
import pandas as pd
import math
import numpy as np
import pandas as pd


# ============================================================
# 1. 配置
# ============================================================

DB_CONFIG = {
    "host": os.getenv("MYSQL_HOST", "localhost"),
    "port": int(os.getenv("MYSQL_PORT", "3306")),
    "user": os.getenv("MYSQL_USER", "root"),
    "password": os.getenv("MYSQL_PASSWORD", "root_secret_2026"),
    "charset": "utf8mb4",
    "cursorclass": pymysql.cursors.DictCursor,
    "autocommit": False
}

SOURCE_DB = "quant_db"
TARGET_DB = "quant_db"

SOURCE_TABLE = "stk_etf_daily_kline"
POOL_TABLE = "etf_monitor_pool"
RESULT_TABLE = "etf_capital_monitor"
MARKET_TABLE = "etf_market_capital_monitor"

# 最近读取多少个自然日的数据。
# 120个自然日通常足以覆盖60个以上交易日。
LOOKBACK_CALENDAR_DAYS = 120

# 监控池类型
MONITOR_TYPE = "broad"

# 成交额异常阈值
AMOUNT_RATIO_ACTIVE = 1.2
AMOUNT_RATIO_ABNORMAL = 1.5
AMOUNT_RATIO_EXTREME = 2.0

# 日线行为阈值
SUPPORT_CHANGE_THRESHOLD = -0.5
SELL_CHANGE_THRESHOLD = -0.5

# 日志
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(
            os.path.join(LOG_DIR, "etf_capital_monitor.log"),
            encoding="utf-8"
        ),
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)


# ============================================================
# 2. 数据库连接
# ============================================================

def get_connection():
    return pymysql.connect(**DB_CONFIG)


# ============================================================
# 3. 加载ETF监控池
# ============================================================

def load_etf_pool(conn):
    """
    只读取启用的宽基ETF。
    """

    sql = f"""
        SELECT
            symbol,
            etf_name,
            index_group,
            index_name,
            monitor_type,
            is_core,
            weight,
            start_date,
            end_date
        FROM {TARGET_DB}.{POOL_TABLE}
        WHERE is_active = 1
          AND monitor_type = %s
    """

    with conn.cursor() as cursor:
        cursor.execute(sql, (MONITOR_TYPE,))
        rows = cursor.fetchall()

    if not rows:
        raise RuntimeError("ETF监控池为空，请检查 etf_monitor_pool。")

    df = pd.DataFrame(rows)

    df["symbol"] = df["symbol"].astype(str).str.strip()

    df["weight"] = pd.to_numeric(
        df["weight"], errors="coerce"
    ).fillna(1.0)

    # 处理可能为空的权重
    df.loc[df["weight"] <= 0, "weight"] = 1.0

    df["start_date"] = pd.to_datetime(
        df["start_date"], errors="coerce"
    )

    df["end_date"] = pd.to_datetime(
        df["end_date"], errors="coerce"
    )

    logger.info("加载ETF监控池：%s只", len(df))

    for _, row in df.iterrows():
        logger.info(
            "ETF: %s | %s | 指数分类: %s | 权重: %s",
            row["symbol"],
            row["etf_name"],
            row["index_group"],
            row["weight"]
        )

    return df


# ============================================================
# 4. 获取最新完整交易日
# ============================================================

def get_latest_complete_trade_date(conn, pool):
    """
    获取监控池中所有符合上市日期条件的ETF，
    均有日线数据的最新交易日。

    这样避免部分ETF已经更新、部分ETF尚未更新时，
    误将不完整行情作为当日结果。
    """

    symbols = pool["symbol"].tolist()
    placeholders = ",".join(["%s"] * len(symbols))

    sql = f"""
        SELECT MAX(k.trade_date) AS trade_date
        FROM {SOURCE_DB}.{SOURCE_TABLE} k
        INNER JOIN {TARGET_DB}.{POOL_TABLE} p
            ON k.symbol = p.symbol
        WHERE p.is_active = 1
          AND p.monitor_type = %s
          AND p.symbol IN ({placeholders})
          AND (p.start_date IS NULL OR k.trade_date >= p.start_date)
          AND (p.end_date IS NULL OR k.trade_date <= p.end_date)
        GROUP BY k.trade_date
        HAVING COUNT(DISTINCT k.symbol) = %s
        ORDER BY k.trade_date DESC
        LIMIT 1
    """

    params = [MONITOR_TYPE] + symbols + [len(symbols)]

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()

    if not row or not row["trade_date"]:
        raise RuntimeError(
            "没有找到监控池全部ETF行情完整的交易日。"
            "请检查ETF代码格式、行情更新情况和监控池配置。"
        )

    trade_date = row["trade_date"]

    logger.info("最新完整交易日：%s", trade_date)

    return trade_date


# ============================================================
# 5. 加载ETF历史日线
# ============================================================

def load_etf_daily_data(conn, pool, trade_date):
    """
    每只ETF读取最近一段时间日线。
    """

    symbols = pool["symbol"].tolist()
    placeholders = ",".join(["%s"] * len(symbols))

    start_date = trade_date - timedelta(
        days=LOOKBACK_CALENDAR_DAYS
    )

    sql = f"""
        SELECT
            k.symbol,
            k.trade_date,
            k.open,
            k.high,
            k.low,
            k.close,
            k.volume,
            k.amount
        FROM {SOURCE_DB}.{SOURCE_TABLE} k
        INNER JOIN {TARGET_DB}.{POOL_TABLE} p
            ON k.symbol = p.symbol
        WHERE p.is_active = 1
          AND p.monitor_type = %s
          AND p.symbol IN ({placeholders})
          AND k.trade_date BETWEEN %s AND %s
          AND (p.start_date IS NULL OR k.trade_date >= p.start_date)
          AND (p.end_date IS NULL OR k.trade_date <= p.end_date)
        ORDER BY k.symbol, k.trade_date
    """

    params = (
        [MONITOR_TYPE]
        + symbols
        + [start_date, trade_date]
    )

    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    if not rows:
        raise RuntimeError("没有读取到ETF日线数据。")

    df = pd.DataFrame(rows)

    df["trade_date"] = pd.to_datetime(df["trade_date"])

    numeric_cols = [
        "open", "high", "low", "close", "volume", "amount"
    ]

    for col in numeric_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df.dropna(
        subset=["symbol", "trade_date", "close", "amount"]
    )

    df = df.sort_values(
        ["symbol", "trade_date"]
    ).reset_index(drop=True)

    logger.info(
        "读取ETF日线完成：%s条，涉及%s只ETF",
        len(df),
        df["symbol"].nunique()
    )

    return df


# ============================================================
# 6. 计算ETF基础因子
# ============================================================

def calculate_etf_factors(df):
    """
    注意：
    amount_ma20 使用 shift(1)，不包含当天成交额。
    """

    result = df.copy()

    grouped = result.groupby("symbol", group_keys=False)

    # 前一交易日收盘价
    result["prev_close"] = grouped["close"].shift(1)

    # 涨跌幅，单位：百分比
    result["change_pct"] = (
        (result["close"] / result["prev_close"] - 1) * 100
    )

    # 前20个交易日成交额均值，不含当天
    result["amount_ma20"] = grouped["amount"].transform(
        lambda s: s.shift(1).rolling(
            window=20,
            min_periods=20
        ).mean()
    )

    # 成交额放大倍数
    result["amount_ratio"] = (
        result["amount"] / result["amount_ma20"].replace(0, pd.NA)
    )

    # 收盘位置
    price_range = result["high"] - result["low"]

    result["close_position"] = (
        (result["close"] - result["low"])
        / price_range.replace(0, pd.NA)
    )

    # 当天高低收相同，无法计算收盘位置时按中性处理
    result["close_position"] = (
        result["close_position"].fillna(0.5).clip(0, 1)
    )

    # 成交额MA20不足时，不生成有效放量信号
    result["amount_ratio"] = (
        result["amount_ratio"].replace(
            [float("inf"), float("-inf")], pd.NA
        )
    )

    return result


# ============================================================
# 7. 计算承接评分和卖压评分
# ============================================================

def calculate_scores(row):
    """
    个体ETF评分，范围0-100。

    承接：
        成交额放大 40%
        收盘位置 35%
        下跌特征 25%

    卖压：
        成交额放大 40%
        收盘位置偏低 35%
        下跌/冲高回落特征 25%
    """

    ratio = row["amount_ratio"]
    change = row["change_pct"]
    cp = row["close_position"]

    if pd.isna(ratio):
        return 0.0, 0.0

    # 成交额放大得分
    volume_score = min(
        max((float(ratio) - 1.0) / 1.5 * 100, 0),
        100
    )

    # 收盘位置得分
    position_support = float(cp) * 100
    position_sell = (1 - float(cp)) * 100

    # 下跌承接特征
    if pd.notna(change) and change < 0:
        decline_score = min(abs(float(change)) / 3 * 100, 100)
    else:
        decline_score = 0

    # 下跌卖压特征
    if pd.notna(change) and change < 0:
        sell_change_score = min(abs(float(change)) / 3 * 100, 100)
    else:
        sell_change_score = 0

    support_score = (
        volume_score * 0.40
        + position_support * 0.35
        + decline_score * 0.25
    )

    sell_pressure_score = (
        volume_score * 0.40
        + position_sell * 0.35
        + sell_change_score * 0.25
    )

    return (
        round(min(max(support_score, 0), 100), 2),
        round(min(max(sell_pressure_score, 0), 100), 2)
    )


# ============================================================
# 8. 生成行为信号
# ============================================================

def generate_signal(row):
    ratio = row["amount_ratio"]
    change = row["change_pct"]
    cp = row["close_position"]

    if pd.isna(ratio) or pd.isna(change):
        return "INSUFFICIENT_DATA", "历史数据不足，暂不判断"

    ratio = float(ratio)
    change = float(change)
    cp = float(cp)

    # 强承接
    if (
        change <= -1.0
        and ratio >= 2.0
        and cp >= 0.75
    ):
        return "STRONG_SUPPORT", "强承接：明显下跌、极端放量、收盘接近日高"

    # 疑似承接
    if (
        change <= -0.5
        and ratio >= 1.5
        and cp >= 0.65
    ):
        return "SUPPORT", "疑似承接：下跌放量但收盘位置偏强"

    # 高位卖压
    if (
        change >= 1.0
        and ratio >= 1.5
        and cp <= 0.35
    ):
        return "HIGH_SELL_PRESSURE", "高位卖压：上涨放量但收盘接近日低"

    # 疑似卖压
    if (
        change <= -0.5
        and ratio >= 1.5
        and cp <= 0.35
    ):
        return "SELL_PRESSURE", "疑似卖压：下跌放量且收盘接近日低"

    # 放量上涨
    if (
        change >= 0.5
        and ratio >= 1.5
        and cp >= 0.70
    ):
        return "VOLUME_UP", "放量上涨：成交活跃且收盘位置偏强"

    if ratio >= 2.0:
        return "EXTREME_VOLUME", "极端放量，需结合价格结构进一步判断"

    if ratio >= 1.5:
        return "ABNORMAL_VOLUME", "成交额明显放大"

    if ratio >= 1.2:
        return "ACTIVE_VOLUME", "成交额活跃"

    if ratio < 0.8:
        return "LOW_VOLUME", "成交额明显萎缩"

    return "NORMAL", "成交和价格表现正常"


# ============================================================
# 9. 生成个体ETF结果
# ============================================================

def build_etf_monitor_result(df, pool, trade_date):
    """
    只取最新完整交易日的ETF数据。
    """

    current = df[
        df["trade_date"] == pd.Timestamp(trade_date)
    ].copy()

    pool_columns = [
        "symbol",
        "etf_name",
        "index_group",
        "index_name",
        "weight"
    ]

    current = current.merge(
        pool[pool_columns],
        on="symbol",
        how="inner"
    )

    if current.empty:
        raise RuntimeError("指定交易日没有ETF个体数据。")

    records = []

    for _, row in current.iterrows():

        support_score, sell_score = calculate_scores(row)

        signal_code, signal_desc = generate_signal(row)

        ratio = row["amount_ratio"]
        ma20 = row["amount_ma20"]
        change = row["change_pct"]

        records.append({
            "trade_date": trade_date,
            "symbol": row["symbol"],
            "index_group": row["index_group"],
            "amount": row["amount"],
            "amount_ma20": None if pd.isna(ma20) else ma20,
            "amount_ratio": None if pd.isna(ratio) else ratio,
            "change_pct": None if pd.isna(change) else change,
            "close_position": row["close_position"],
            "relative_strength": None,
            "support_score": support_score,
            "sell_pressure_score": sell_score,
            "signal_code": signal_code,
            "signal_desc": signal_desc,
            "weight": row["weight"]
        })

    result = pd.DataFrame(records)

    logger.info("生成ETF个体监控结果：%s条", len(result))

    return result


# ============================================================
# 10. ETF个体结果写入数据库
# ============================================================


def clean_mysql_value(value):
    """
    将 Pandas / NumPy 数据转换成 PyMySQL 可接受的类型。

    NaN、NaT、None、正负无穷 -> None（MySQL NULL）
    NumPy 数值 -> Python 原生数值
    """

    if value is None or value is pd.NaT or value is pd.NA:
        return None

    # 判断缺失值
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass

    # NumPy 类型转换
    if isinstance(value, np.generic):
        value = value.item()

    # 处理浮点数 NaN / Infinity
    if isinstance(value, float):
        if not math.isfinite(value):
            return None

    return value


def save_etf_monitor_result(conn, result):
    """
    ETF个体结果写入数据库。
    自动将 NaN 转为 MySQL NULL。
    """

    sql = f"""
        INSERT INTO {TARGET_DB}.{RESULT_TABLE}
        (
            trade_date,
            symbol,
            index_group,
            amount,
            amount_ma20,
            amount_ratio,
            change_pct,
            close_position,
            relative_strength,
            support_score,
            sell_pressure_score,
            signal_code,
            signal_desc
        )
        VALUES
        (
            %(trade_date)s,
            %(symbol)s,
            %(index_group)s,
            %(amount)s,
            %(amount_ma20)s,
            %(amount_ratio)s,
            %(change_pct)s,
            %(close_position)s,
            %(relative_strength)s,
            %(support_score)s,
            %(sell_pressure_score)s,
            %(signal_code)s,
            %(signal_desc)s
        )
        ON DUPLICATE KEY UPDATE
            index_group = VALUES(index_group),
            amount = VALUES(amount),
            amount_ma20 = VALUES(amount_ma20),
            amount_ratio = VALUES(amount_ratio),
            change_pct = VALUES(change_pct),
            close_position = VALUES(close_position),
            relative_strength = VALUES(relative_strength),
            support_score = VALUES(support_score),
            sell_pressure_score = VALUES(sell_pressure_score),
            signal_code = VALUES(signal_code),
            signal_desc = VALUES(signal_desc)
    """

    data = result.drop(columns=["weight"], errors="ignore").to_dict(
        orient="records"
    )

    # 核心修复：逐字段清洗 NaN 和 NumPy 数据类型
    data = [
        {
            key: clean_mysql_value(value)
            for key, value in record.items()
        }
        for record in data
    ]

    # 写入前检查
    for record in data:
        for key, value in record.items():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(
                    f"MySQL写入前仍存在非法数值：{key}={value}"
                )

    with conn.cursor() as cursor:
        cursor.executemany(sql, data)

    logger.info(
        "ETF个体结果写入完成：%s条",
        len(data)
    )



# ============================================================
# 11. 市场级别汇总
# ============================================================

def weighted_average(group, column):
    """
    按ETF监控池配置权重计算加权平均。
    """

    values = pd.to_numeric(group[column], errors="coerce")
    weights = pd.to_numeric(group["weight"], errors="coerce")

    valid = values.notna() & weights.notna() & (weights > 0)

    if not valid.any():
        return 0.0

    return round(
        float((values[valid] * weights[valid]).sum()
              / weights[valid].sum()),
        2
    )


def build_market_result(etf_result):
    """
    先按 index_group 汇总。
    同一指数跟踪的多只ETF不重复算作多个独立指数。
    """

    df = etf_result.copy()

    abnormal_codes = [
        "STRONG_SUPPORT",
        "SUPPORT",
        "HIGH_SELL_PRESSURE",
        "SELL_PRESSURE",
        "VOLUME_UP",
        "EXTREME_VOLUME",
        "ABNORMAL_VOLUME"
    ]

    support_codes = [
        "STRONG_SUPPORT",
        "SUPPORT"
    ]

    sell_codes = [
        "HIGH_SELL_PRESSURE",
        "SELL_PRESSURE"
    ]

    df["is_abnormal"] = (
        df["signal_code"].isin(abnormal_codes)
    ).astype(int)

    df["is_support"] = (
        df["signal_code"].isin(support_codes)
    ).astype(int)

    df["is_sell_pressure"] = (
        df["signal_code"].isin(sell_codes)
    ).astype(int)

    # 指数分类汇总
    group_rows = []

    for index_group, group in df.groupby("index_group"):

        group_rows.append({
            "index_group": index_group,
            "support_score": weighted_average(
                group, "support_score"
            ),
            "sell_pressure_score": weighted_average(
                group, "sell_pressure_score"
            ),
            "abnormal_count": int(group["is_abnormal"].sum()),
            "support_count": int(group["is_support"].sum()),
            "sell_count": int(group["is_sell_pressure"].sum()),
            "etf_count": len(group)
        })

    group_df = pd.DataFrame(group_rows)

    # 每个指数分类只计一次
    market_support = round(
        group_df["support_score"].mean(), 2
    )

    market_sell = round(
        group_df["sell_pressure_score"].mean(), 2
    )

    # ETF层面的统计
    abnormal_count = int(df["is_abnormal"].sum())
    support_count = int(df["is_support"].sum())
    sell_count = int(df["is_sell_pressure"].sum())

    # 市场判断
    support_groups = int(
        (group_df["support_score"] >= 65).sum()
    )

    sell_groups = int(
        (group_df["sell_pressure_score"] >= 65).sum()
    )

    total_groups = len(group_df)

    if (
        market_support >= 65
        and support_groups >= max(2, (total_groups + 1) // 2)
        and market_support > market_sell
    ):
        market_signal = "STRONG_SUPPORT"
        market_description = (
            "多个宽基指数ETF出现较强承接特征，"
            "市场整体呈现疑似资金托底迹象"
        )

    elif (
        market_sell >= 65
        and sell_groups >= max(2, (total_groups + 1) // 2)
        and market_sell > market_support
    ):
        market_signal = "STRONG_SELL_PRESSURE"
        market_description = (
            "多个宽基指数ETF出现较强卖压特征，"
            "市场整体承压"
        )

    elif market_support >= 60 and market_support > market_sell:
        market_signal = "SUPPORT"
        market_description = "宽基ETF整体承接特征偏强"

    elif market_sell >= 60 and market_sell > market_support:
        market_signal = "SELL_PRESSURE"
        market_description = "宽基ETF整体卖压特征偏强"

    elif abnormal_count > 0:
        market_signal = "ABNORMAL_ACTIVITY"
        market_description = "部分宽基ETF出现异常成交，需要观察后续持续性"

    else:
        market_signal = "NORMAL"
        market_description = "宽基ETF整体表现正常，暂未出现明显异常"

    market_result = {
        "trade_date": df["trade_date"].iloc[0],
        "etf_count": int(len(df)),
        "active_index_count": int(total_groups),
        "abnormal_volume_count": abnormal_count,
        "support_count": support_count,
        "sell_pressure_count": sell_count,
        "support_score": market_support,
        "sell_pressure_score": market_sell,
        "market_signal": market_signal,
        "market_description": market_description
    }

    logger.info("市场汇总：%s", market_result)

    return market_result, group_df


# ============================================================
# 12. 写入市场汇总表
# ============================================================

def save_market_result(conn, market_result):
    sql = f"""
        INSERT INTO {TARGET_DB}.{MARKET_TABLE}
        (
            trade_date,
            etf_count,
            active_index_count,
            abnormal_volume_count,
            support_count,
            sell_pressure_count,
            support_score,
            sell_pressure_score,
            market_signal,
            market_description
        )
        VALUES
        (
            %(trade_date)s,
            %(etf_count)s,
            %(active_index_count)s,
            %(abnormal_volume_count)s,
            %(support_count)s,
            %(sell_pressure_count)s,
            %(support_score)s,
            %(sell_pressure_score)s,
            %(market_signal)s,
            %(market_description)s
        )
        ON DUPLICATE KEY UPDATE
            etf_count = VALUES(etf_count),
            active_index_count = VALUES(active_index_count),
            abnormal_volume_count = VALUES(abnormal_volume_count),
            support_count = VALUES(support_count),
            sell_pressure_count = VALUES(sell_pressure_count),
            support_score = VALUES(support_score),
            sell_pressure_score = VALUES(sell_pressure_score),
            market_signal = VALUES(market_signal),
            market_description = VALUES(market_description)
    """

    with conn.cursor() as cursor:
        cursor.execute(sql, market_result)

    logger.info("市场级别结果写入完成")


# ============================================================
# 13. 打印结果
# ============================================================

def print_result(etf_result, market_result, group_df):

    print("\n" + "=" * 110)
    print("国家队宽基ETF资金行为监控")
    print("=" * 110)

    print("\n【ETF个体监控】")

    display_cols = [
        "symbol",
        "index_group",
        "amount_ratio",
        "change_pct",
        "close_position",
        "support_score",
        "sell_pressure_score",
        "signal_code"
    ]

    print(
        etf_result[display_cols].to_string(
            index=False
        )
    )

    print("\n【指数分类汇总】")

    print(group_df.to_string(index=False))

    print("\n【市场级别监控】")

    for key, value in market_result.items():
        print(f"{key}: {value}")

    print("=" * 110)


# ============================================================
# 14. 主程序
# ============================================================

def main():

    conn = None

    try:
        logger.info("=" * 70)
        logger.info("国家队宽基ETF资金行为监控系统启动")
        logger.info("=" * 70)

        conn = get_connection()

        # 1. 读取ETF池
        pool = load_etf_pool(conn)

        # 2. 获取最新完整交易日
        trade_date = get_latest_complete_trade_date(
            conn, pool
        )

        # 3. 加载ETF历史日线
        df = load_etf_daily_data(
            conn, pool, trade_date
        )

        # 4. 计算因子
        df_factor = calculate_etf_factors(df)

        # 5. 生成个体ETF信号
        etf_result = build_etf_monitor_result(
            df_factor,
            pool,
            trade_date
        )

        # 6. 检查个体结果覆盖率
        expected_symbols = set(pool["symbol"])
        actual_symbols = set(etf_result["symbol"])

        missing = expected_symbols - actual_symbols

        if missing:
            raise RuntimeError(
                f"个体ETF结果不完整，缺少：{sorted(missing)}"
            )

        if len(etf_result) != len(expected_symbols):
            raise RuntimeError(
                "ETF结果数量与监控池数量不一致，终止写入。"
            )

        # 7. 市场级别汇总
        market_result, group_df = build_market_result(
            etf_result
        )

        # 8. 同一个事务写入两张表
        save_etf_monitor_result(conn, etf_result)

        save_market_result(conn, market_result)

        conn.commit()

        logger.info("数据库事务提交成功")

        # 9. 打印结果
        print_result(
            etf_result,
            market_result,
            group_df
        )

        logger.info("ETF资金行为监控完成")

    except Exception as e:

        if conn:
            conn.rollback()

        logger.exception("ETF资金行为监控失败：%s", e)

        raise

    finally:

        if conn:
            conn.close()


if __name__ == "__main__":
    main()
