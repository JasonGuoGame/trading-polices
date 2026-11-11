
import os
import sys
import time
import warnings
import logging
from datetime import datetime, date

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
sys.path.append(r"C:\ws\trading-polices\config")
import config

warnings.filterwarnings("ignore")

# ============================================================
# 1. 配置
# ============================================================

DB_URL = "mysql+pymysql://root:root_secret_2026@localhost:3306/quant_db"

engine = create_engine(
    DB_URL,
    pool_pre_ping=True,
    pool_recycle=3600,
    future=True
)

SCAN_INTERVAL = 600           # 每10分钟扫描一次
DAILY_VOL_RATIO_THRESHOLD = 2.2

# 保留原来的分时脉冲条件
SURGE_RET_THRESHOLD = 0.008    # 单分钟涨幅 > 0.8%
SURGE_VOL_RATIO_THRESHOLD = 5.0

# 资金行为识别参数
ATTACK_5M_RET = 0.010          # 5分钟涨幅 >= 1%
ATTACK_1M_RET = 0.005          # 最近一分钟涨幅 >= 0.5%
ATTACK_VOL_RATIO = 3.0

STAGNATION_VOL_RATIO = 2.0     # 放量倍数
STAGNATION_5M_RET_MAX = 0.003  # 5分钟涨幅小于0.3%

ABSORPTION_DROP_RET = -0.008   # 5分钟下跌幅度
ABSORPTION_RECOVER_RATIO = 0.5 # 回收跌幅比例

SPIKE_MIN_GAIN = 0.020         # 盘中曾上涨2%
SPIKE_PULLBACK = 0.010         # 从盘中高点回撤1%

# 分钟线最少数据量
MIN_KLINE_ROWS = 20

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(
            os.path.join(LOG_DIR, "capital_abnormal.log"),
            encoding="utf-8"
        ),
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)


# ============================================================
# 2. 数据库初始化
# ============================================================

def init_db():
    """
    原表已经存在，这里只检查连接和表结构。
    不删除、不重建原有数据。
    """

    with engine.connect() as conn:
        conn.execute(text("""
            SELECT 1
            FROM stk_capital_abnormal
            LIMIT 1
        """))
        conn.commit()

    logger.info("数据库连接正常，stk_capital_abnormal 已就绪")


# ============================================================
# 3. 获取交易日期
# ============================================================

def get_trade_date():
    """
    仍然使用 stk_factors 中最新的交易日期。
    """

    sql = text("""
        SELECT MAX(trade_date)
        FROM stk_factors
    """)

    with engine.connect() as conn:
        result = conn.execute(sql).scalar()

    if result is None:
        raise RuntimeError("stk_factors 中没有交易日期")

    return result


# ============================================================
# 4. 获取候选股票
# ============================================================

def get_candidate_stocks(trade_date):
    """
    保留原有候选筛选逻辑：
    1. f_vol_ratio > 2.2
    2. 排除 ST
    3. 只保留行业、概念板块
    4. 排除 config.SECTOR_BLACKLIST
    """

    blacklist = getattr(config, "SECTOR_BLACKLIST", [])

    blacklist_conditions = ""
    params = {"trade_date": trade_date}

    for i, sector in enumerate(blacklist):
        key = f"blacklist_{i}"
        blacklist_conditions += (
            f" AND r.sector_name NOT LIKE :{key} "
        )
        params[key] = f"%{sector}%"

    sql = text(f"""
        SELECT
            f.symbol,
            MAX(s.name) AS name,
            MAX(f.f_vol_ratio) AS vol_ratio,
            GROUP_CONCAT(
                DISTINCT r.sector_name
                ORDER BY r.sector_name
                SEPARATOR '/'
            ) AS sector_names
        FROM stk_factors f
        INNER JOIN stocks s
            ON f.symbol = s.symbol
        INNER JOIN stock_sector_relation r
            ON f.symbol = r.symbol
        WHERE f.trade_date = :trade_date
          AND f.f_vol_ratio > {DAILY_VOL_RATIO_THRESHOLD}
          AND s.name NOT LIKE '%ST%'
          AND (
                r.sector_name LIKE '行业-%'
                OR r.sector_name LIKE '概念-%'
          )
          {blacklist_conditions}
        GROUP BY f.symbol
        ORDER BY MAX(f.f_vol_ratio) DESC
    """)

    with engine.connect() as conn:
        df = pd.read_sql(sql, conn, params=params)

    if df.empty:
        logger.info("日线量比筛选没有发现候选股票")
        return df

    # 去掉板块前缀，最多保留前两个板块
    def clean_sector(value):
        if not value:
            return ""

        sectors = []

        for item in str(value).split("/"):
            item = item.strip()

            for prefix in ("行业-", "概念-", "申万-", "中信-"):
                if item.startswith(prefix):
                    item = item[len(prefix):]
                    break

            if item and item not in sectors:
                sectors.append(item)

        return " / ".join(sectors[:2])

    df["sector_name"] = df["sector_names"].apply(clean_sector)

    return df


# ============================================================
# 5. 获取当日分钟线
# ============================================================

def get_intraday_kline(symbol, trade_date):
    sql = text("""
        SELECT
            trade_time,
            close,
            volume
        FROM stk_min_kline
        WHERE symbol = :symbol
          AND DATE(trade_time) = :trade_date
        ORDER BY trade_time ASC
    """)

    with engine.connect() as conn:
        df = pd.read_sql(
            sql,
            conn,
            params={
                "symbol": symbol,
                "trade_date": trade_date
            }
        )

    if df.empty:
        return df

    df["trade_time"] = pd.to_datetime(df["trade_time"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce")

    df = df.dropna(subset=["close", "volume"])
    df = df[df["close"] > 0]
    df = df.sort_values("trade_time").reset_index(drop=True)

    return df


# ============================================================
# 6. 分时数据指标计算
# ============================================================

def calculate_intraday_indicators(df):
    """
    基于完整当日分钟线计算指标。

    vol_ratio：
    当前分钟成交量 / 前10根分钟K线平均成交量。

    注意：这里的滚动均量不包含当前分钟。
    """

    df = df.copy()

    df["ret"] = df["close"].pct_change()

    df["vol_ma10"] = (
        df["volume"]
        .rolling(window=10, min_periods=5)
        .mean()
        .shift(1)
    )

    df["vol_ratio"] = (
        df["volume"] /
        df["vol_ma10"].replace(0, np.nan)
    )

    df["ret_5m"] = df["close"].pct_change(5)
    df["ret_10m"] = df["close"].pct_change(10)

    df["day_high_close"] = df["close"].cummax()

    df["pullback_from_high"] = (
        df["close"] / df["day_high_close"] - 1
    )

    return df


# ============================================================
# 7. 识别原有分时脉冲
# ============================================================

def analyze_intraday_surge(df):
    """
    保留原有规则：
    单分钟涨幅 > 0.8%
    且
    成交量 / 前10分钟均量 > 5
    """

    surge_df = df[
        (df["ret"] > SURGE_RET_THRESHOLD)
        &
        (df["vol_ratio"] > SURGE_VOL_RATIO_THRESHOLD)
    ].copy()

    if surge_df.empty:
        return {
            "surge_count": 0,
            "max_surge_ret": 0,
            "surge_times": ""
        }

    # 3分钟冷却，避免同一段脉冲连续重复计数
    selected_indices = []
    last_time = None

    for idx, row in surge_df.iterrows():
        current_time = row["trade_time"]

        if last_time is None:
            selected_indices.append(idx)
            last_time = current_time
            continue

        if (current_time - last_time).total_seconds() >= 180:
            selected_indices.append(idx)
            last_time = current_time

    selected = surge_df.loc[selected_indices]

    surge_times = ",".join(
        selected["trade_time"].dt.strftime("%H:%M").tolist()
    )

    max_surge_ret = (
        selected["ret"].max() * 100
        if not selected.empty else 0
    )

    return {
        "surge_count": int(len(selected)),
        "max_surge_ret": round(float(max_surge_ret), 2),
        "surge_times": surge_times
    }


# ============================================================
# 8. 资金行为分类
# ============================================================

def identify_capital_behavior(df):
    """
    根据当日分钟线识别五类行为：

    主动进攻
    放量滞涨
    抛压承接
    冲高回落
    持续异动

    分类是量价模式识别，不代表真实账户资金身份。
    """

    behaviors = []

    if df is None or len(df) < MIN_KLINE_ROWS:
        return behaviors

    latest = df.iloc[-1]

    latest_ret = (
        float(latest["ret"])
        if pd.notna(latest["ret"]) else 0
    )

    latest_vol_ratio = (
        float(latest["vol_ratio"])
        if pd.notna(latest["vol_ratio"]) else 0
    )

    ret_5m = (
        float(latest["ret_5m"])
        if pd.notna(latest["ret_5m"]) else 0
    )

    # 最近5根分钟线成交量均值
    recent_vol = df["volume"].tail(5).mean()

    # 最近5分钟之前的20根分钟线成交量均值
    previous_vol = (
        df["volume"].iloc[-25:-5].mean()
        if len(df) >= 25 else np.nan
    )

    recent_vol_ratio = (
        recent_vol / previous_vol
        if pd.notna(previous_vol) and previous_vol > 0
        else 0
    )

    # --------------------------------------------------------
    # 1. 主动进攻
    # --------------------------------------------------------

    if (
        ret_5m >= ATTACK_5M_RET
        and (
            latest_ret >= ATTACK_1M_RET
            or latest_vol_ratio >= ATTACK_VOL_RATIO
        )
    ):
        behaviors.append("主动进攻")

    # --------------------------------------------------------
    # 2. 放量滞涨
    # --------------------------------------------------------

    if (
        recent_vol_ratio >= STAGNATION_VOL_RATIO
        and abs(ret_5m) <= STAGNATION_5M_RET_MAX
    ):
        behaviors.append("放量滞涨")

    # --------------------------------------------------------
    # 3. 抛压承接
    #
    # 检查最近5分钟是否出现明显下跌，
    # 随后价格是否收回至少一半跌幅。
    # --------------------------------------------------------

    if len(df) >= 7:
        recent = df.tail(6)

        start_close = float(recent.iloc[0]["close"])
        min_close = float(recent["close"].min())
        latest_close = float(recent.iloc[-1]["close"])

        if start_close > 0 and min_close < start_close:
            drop_ratio = (
                min_close / start_close - 1
            )

            drop_amount = start_close - min_close
            recover_amount = latest_close - min_close

            recover_ratio = (
                recover_amount / drop_amount
                if drop_amount > 0 else 0
            )

            # 下跌期间有明显放量，随后收回至少一半跌幅
            drop_period = recent[
                recent["close"] <= min_close * 1.003
            ]

            drop_volume = (
                drop_period["volume"].mean()
                if not drop_period.empty else 0
            )

            normal_volume = (
                df["volume"].iloc[-20:-5].mean()
                if len(df) >= 25 else 0
            )

            volume_expanded = (
                normal_volume > 0
                and drop_volume >= normal_volume * 1.5
            )

            if (
                drop_ratio <= ABSORPTION_DROP_RET
                and recover_ratio >= ABSORPTION_RECOVER_RATIO
                and volume_expanded
            ):
                behaviors.append("抛压承接")

    # --------------------------------------------------------
    # 4. 冲高回落
    # --------------------------------------------------------

    day_high_close = float(df["close"].max())
    current_close = float(latest["close"])

    first_close = float(df.iloc[0]["close"])

    day_gain = (
        day_high_close / first_close - 1
        if first_close > 0 else 0
    )

    pullback = (
        current_close / day_high_close - 1
        if day_high_close > 0 else 0
    )

    if (
        day_gain >= SPIKE_MIN_GAIN
        and pullback <= -SPIKE_PULLBACK
    ):
        behaviors.append("冲高回落")

    return behaviors


# ============================================================
# 9. 分析单只股票
# ============================================================

def analyze_stock(symbol, name, sector_name, trade_date, vol_ratio):
    """
    返回：
    - 分时脉冲统计
    - 本次扫描识别到的资金行为
    - 日线量比
    """

    try:
        df = get_intraday_kline(symbol, trade_date)

        if df.empty:
            return {
                "status": "NO_DATA",
                "symbol": symbol
            }

        if len(df) < MIN_KLINE_ROWS:
            return {
                "status": "INSUFFICIENT_DATA",
                "symbol": symbol,
                "rows": len(df)
            }

        df = calculate_intraday_indicators(df)

        surge_result = analyze_intraday_surge(df)

        behaviors = identify_capital_behavior(df)

        # 原有脉冲异常仍然保留：
        # 即使没有触发新的行为标签，只要发现原有脉冲，也记录。
        if surge_result["surge_count"] > 0:
            if "主动进攻" not in behaviors:
                # 不直接把所有脉冲都判定为主动进攻。
                # 保留脉冲记录，由行为规则独立判断标签。
                pass

        if not behaviors and surge_result["surge_count"] == 0:
            return {
                "status": "NO_ABNORMAL",
                "symbol": symbol
            }

        return {
            "status": "OK",
            "symbol": symbol,
            "name": name,
            "sector_name": sector_name,
            "trade_date": trade_date,
            "vol_ratio": round(float(vol_ratio or 0), 2),
            "surge_count": surge_result["surge_count"],
            "max_surge_ret": surge_result["max_surge_ret"],
            "surge_times": surge_result["surge_times"],
            "behaviors": behaviors
        }

    except Exception:
        logger.exception("分析股票失败：%s %s", symbol, name)

        return {
            "status": "ERROR",
            "symbol": symbol
        }


# ============================================================
# 10. 累计标签
# ============================================================

def merge_behavior_types(old_types, new_types):
    """
    合并旧标签和新标签：
    - 去重
    - 保持原有标签顺序
    - 只增加，不删除
    """

    result = []

    if old_types:
        for item in str(old_types).split("/"):
            item = item.strip()
            if item and item not in result:
                result.append(item)

    if new_types:
        for item in new_types:
            item = item.strip()
            if item and item not in result:
                result.append(item)

    return ",".join(result)


# ============================================================
# 11. 保存数据：累计 UPSERT
# ============================================================

def save_to_mysql_cumulative(results_list, trade_date):
    """
    重要：
    1. 不再 DELETE 当天记录。
    2. 没有新结果时直接返回，不影响旧记录。
    3. abnormal_types 累计所有历史标签。
    4. current_types 更新为本次扫描标签。
    5. scan_count 每次命中增加一次。
    6. first_detect_time 只在首次插入时写入。
    """

    if not results_list:
        logger.info("本次扫描没有新增异动，不修改数据库")
        return

    now = datetime.now()

    upsert_sql = text("""
        INSERT INTO stk_capital_abnormal (
            symbol,
            name,
            sector_name,
            trade_date,
            vol_ratio,
            surge_count,
            max_surge_ret,
            surge_times,
            last_update,
            first_detect_time,
            scan_count,
            abnormal_types,
            current_types
        )
        VALUES (
            :symbol,
            :name,
            :sector_name,
            :trade_date,
            :vol_ratio,
            :surge_count,
            :max_surge_ret,
            :surge_times,
            :last_update,
            :first_detect_time,
            1,
            :abnormal_types,
            :current_types
        )
        ON DUPLICATE KEY UPDATE
            name = VALUES(name),
            sector_name = VALUES(sector_name),
            vol_ratio = GREATEST(
                COALESCE(vol_ratio, 0),
                COALESCE(VALUES(vol_ratio), 0)
            ),
            surge_count = GREATEST(
                COALESCE(surge_count, 0),
                COALESCE(VALUES(surge_count), 0)
            ),
            max_surge_ret = GREATEST(
                COALESCE(max_surge_ret, 0),
                COALESCE(VALUES(max_surge_ret), 0)
            ),
            surge_times = VALUES(surge_times),
            last_update = VALUES(last_update),
            first_detect_time = COALESCE(
                first_detect_time,
                VALUES(first_detect_time)
            ),
            scan_count = COALESCE(scan_count, 0) + 1,
            abnormal_types = VALUES(abnormal_types),
            current_types = VALUES(current_types)
    """)

    symbols = [item["symbol"] for item in results_list]

    # 先读取已有累计标签
    existing_types = {}

    if symbols:
        select_sql = text("""
            SELECT symbol, abnormal_types
            FROM stk_capital_abnormal
            WHERE trade_date = :trade_date
              AND symbol IN :symbols
        """).bindparams()

        # 使用 expanding 参数，兼容不同数量的股票代码
        from sqlalchemy import bindparam

        select_sql = text("""
            SELECT symbol, abnormal_types
            FROM stk_capital_abnormal
            WHERE trade_date = :trade_date
              AND symbol IN :symbols
        """).bindparams(bindparam("symbols", expanding=True))

        with engine.connect() as conn:
            rows = conn.execute(
                select_sql,
                {
                    "trade_date": trade_date,
                    "symbols": symbols
                }
            ).mappings().all()

        existing_types = {
            row["symbol"]: row["abnormal_types"]
            for row in rows
        }

    records = []

    for item in results_list:
        symbol = item["symbol"]

        old_types = existing_types.get(symbol)

        current_types = ",".join(item["behaviors"])

        cumulative_types = merge_behavior_types(
            old_types,
            item["behaviors"]
        )

        records.append({
            "symbol": symbol,
            "name": item["name"],
            "sector_name": item["sector_name"],
            "trade_date": trade_date,
            "vol_ratio": item["vol_ratio"],
            "surge_count": item["surge_count"],
            "max_surge_ret": item["max_surge_ret"],
            "surge_times": item["surge_times"],
            "last_update": now,
            "first_detect_time": now,
            "abnormal_types": cumulative_types,
            "current_types": current_types
        })

    with engine.begin() as conn:
        conn.execute(upsert_sql, records)

    logger.info(
        "累计保存完成：本次命中 %s 只股票",
        len(records)
    )


# ============================================================
# 12. 单次扫描
# ============================================================

def run_one_scan():
    scan_start = datetime.now()

    logger.info("=" * 70)
    logger.info("开始资金异动扫描：%s", scan_start.strftime("%Y-%m-%d %H:%M:%S"))

    trade_date = get_trade_date()

    logger.info("当前交易日期：%s", trade_date)

    candidates = get_candidate_stocks(trade_date)

    logger.info("日线量比候选股票：%s 只", len(candidates))

    if candidates.empty:
        logger.info("本次没有候选股票，保留数据库已有记录")
        return

    results = []

    stats = {
        "OK": 0,
        "NO_DATA": 0,
        "INSUFFICIENT_DATA": 0,
        "NO_ABNORMAL": 0,
        "ERROR": 0
    }

    behavior_counts = {
        "主动进攻": 0,
        "放量滞涨": 0,
        "抛压承接": 0,
        "冲高回落": 0
    }

    for _, row in candidates.iterrows():
        symbol = row["symbol"]

        result = analyze_stock(
            symbol=symbol,
            name=row["name"],
            sector_name=row["sector_name"],
            trade_date=trade_date,
            vol_ratio=row["vol_ratio"]
        )

        status = result.get("status", "ERROR")
        stats[status] = stats.get(status, 0) + 1

        if status != "OK":
            continue

        results.append(result)

        for behavior in result["behaviors"]:
            if behavior in behavior_counts:
                behavior_counts[behavior] += 1

        logger.info(
            "异动：%s %s | 行为：%s | 脉冲：%s次 | 日线量比：%s",
            symbol,
            row["name"],
            ",".join(result["behaviors"]) or "仅触发原有脉冲",
            result["surge_count"],
            result["vol_ratio"]
        )

    # --------------------------------------------------------
    # 持续异动标签
    #
    # 如果同一股票在之前的扫描批次已经入库，
    # 本次再次命中，则追加“持续异动”。
    # --------------------------------------------------------

    if results:
        symbols = [item["symbol"] for item in results]

        from sqlalchemy import bindparam

        check_sql = text("""
            SELECT symbol, scan_count
            FROM stk_capital_abnormal
            WHERE trade_date = :trade_date
              AND symbol IN :symbols
        """).bindparams(bindparam("symbols", expanding=True))

        with engine.connect() as conn:
            old_rows = conn.execute(
                check_sql,
                {
                    "trade_date": trade_date,
                    "symbols": symbols
                }
            ).mappings().all()

        old_scan_count = {
            row["symbol"]: int(row["scan_count"] or 0)
            for row in old_rows
        }

        for item in results:
            if old_scan_count.get(item["symbol"], 0) >= 1:
                item["behaviors"].append("持续异动")

    # 保存本次命中结果
    save_to_mysql_cumulative(results, trade_date)

    logger.info("-" * 70)
    logger.info("扫描统计：%s", stats)
    logger.info("资金行为统计：%s", behavior_counts)
    logger.info("本次入库股票：%s 只", len(results))
    logger.info(
        "扫描耗时：%.2f 秒",
        (datetime.now() - scan_start).total_seconds()
    )
    logger.info("=" * 70)


# ============================================================
# 13. 循环运行
# ============================================================

def run_capital_monitor():
    logger.info("资金异动监控启动，每 %s 分钟扫描一次", SCAN_INTERVAL // 60)

    # init_db()
    run_one_scan()


# ============================================================
# 14. 程序入口
# ============================================================

if __name__ == "__main__":
    run_capital_monitor()
