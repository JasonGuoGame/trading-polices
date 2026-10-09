import pandas as pd
import numpy as np
from sqlalchemy import create_engine, text
from datetime import datetime


# ============================================================
# 配置
# ============================================================

DB_URL = "mysql+pymysql://root:root_secret_2026@localhost:3306/quant_db"

engine = create_engine(
    DB_URL,
    pool_pre_ping=True,
    pool_recycle=3600
)


# ============================================================
# 参数
# ============================================================

# 早盘定义
EARLY_MINUTES = 30

# 开盘后多少分钟内出现最高点，认为是“早盘冲高”
PEAK_MAX_MINUTE = 45

# 最高点之后至少回撤多少 %
MIN_DRAWDOWN_FROM_PEAK = 2.5

# 最高点之后最大反弹不能太强
MAX_REBOUND_AFTER_PEAK = 3.0

# 前30分钟成交量占全天比例
MIN_EARLY_VOLUME_RATIO = 0.25

# 日线涨幅
MIN_DAILY_CHANGE = 2.0

# 最低日涨幅
MAX_DAILY_CHANGE = 15.0


# ============================================================
# 输入
# ============================================================

sector_name = input(
    "请输入板块名称，例如：国资云、MLCC、机器人："
).strip()

trade_date_input = input(
    "请输入交易日期 YYYY-MM-DD（直接回车=最新交易日）："
).strip()


# ============================================================
# 获取交易日期
# ============================================================

if trade_date_input:

    trade_date = trade_date_input

else:

    sql = """
    SELECT MAX(trade_date) AS max_date
    FROM stk_min_kline
    """

    df_date = pd.read_sql(sql, engine)

    if df_date.empty or pd.isna(df_date.iloc[0]["max_date"]):
        raise RuntimeError("stk_min_kline 没有数据")

    trade_date = str(df_date.iloc[0]["max_date"])


print()
print("=" * 90)
print(f"板块：{sector_name}")
print(f"交易日期：{trade_date}")
print("=" * 90)


# ============================================================
# 获取板块股票
# ============================================================

sql_stocks = text("""
SELECT DISTINCT
       s.symbol,
       s.name
FROM stock_sector_relation r
JOIN stocks s
  ON s.symbol = r.symbol
WHERE r.sector_name = :sector_name
""")

df_stocks = pd.read_sql(
    sql_stocks,
    engine,
    params={"sector_name": sector_name}
)


if df_stocks.empty:

    print()
    print("❌ 没有找到这个板块的股票")

    print()
    print("你可以先执行：")
    print("""
SELECT DISTINCT sector_name
FROM stock_sector_relation
WHERE sector_name LIKE '%你的关键词%';
""")

    raise SystemExit


print(f"板块股票数量：{len(df_stocks)}")


symbols = df_stocks["symbol"].tolist()


# ============================================================
# 查询当天分时数据
# ============================================================

placeholders = ",".join(
    [f":symbol_{i}" for i in range(len(symbols))]
)

params = {
    "trade_date": trade_date
}

for i, symbol in enumerate(symbols):
    params[f"symbol_{i}"] = symbol


sql_min = text(f"""
SELECT
    trade_time,
    symbol,
    open,
    close,
    volume,
    amount
FROM stk_min_kline
WHERE symbol IN ({placeholders})
  AND DATE(trade_time) = :trade_date
ORDER BY symbol, trade_time
""")


df_min = pd.read_sql(
    sql_min,
    engine,
    params=params
)


if df_min.empty:

    print()
    print("❌ 这个交易日没有找到分时数据")

    raise SystemExit


df_min["trade_time"] = pd.to_datetime(df_min["trade_time"])


# ============================================================
# 查询日线
# ============================================================

sql_daily = text(f"""
SELECT
    symbol,
    trade_date,
    open,
    high,
    low,
    close,
    volume,
    amount
FROM stk_daily_kline
WHERE trade_date = :trade_date
  AND symbol IN ({placeholders})
""")


df_daily = pd.read_sql(
    sql_daily,
    engine,
    params=params
)


# ============================================================
# VWAP
# ============================================================

def calc_vwap(df):

    volume = df["volume"].fillna(0)

    if volume.sum() <= 0:
        return np.nan

    return (
        (df["close"] * volume).sum()
        / volume.sum()
    )


# ============================================================
# 单只股票分析
# ============================================================

def analyze_stock(df):

    df = df.sort_values("trade_time").copy()

    if len(df) < 30:
        return None

    # --------------------------------------------------------
    # 基本数据
    # --------------------------------------------------------

    open_price = df.iloc[0]["open"]

    last_price = df.iloc[-1]["close"]

    high_price = df["close"].max()

    high_idx = df["close"].idxmax()

    peak_position = df.index.get_loc(high_idx)

    total_volume = df["volume"].sum()

    # --------------------------------------------------------
    # 日内收益
    # --------------------------------------------------------

    total_return = (
        last_price / open_price - 1
    ) * 100

    peak_return = (
        high_price / open_price - 1
    ) * 100

    # --------------------------------------------------------
    # 最高点出现时间
    # --------------------------------------------------------

    peak_time = df.loc[
        high_idx,
        "trade_time"
    ]

    first_time = df.iloc[0]["trade_time"]

    peak_minutes = (
        peak_time - first_time
    ).total_seconds() / 60

    # --------------------------------------------------------
    # 从最高点到收盘的回撤
    # --------------------------------------------------------

    drawdown_from_peak = (
        last_price / high_price - 1
    ) * 100

    # --------------------------------------------------------
    # 最高点之后最大反弹
    # --------------------------------------------------------

    after_peak = df.loc[
        high_idx:
    ].copy()

    if len(after_peak) > 1:

        after_peak_min = after_peak["close"].min()

        after_peak_max = after_peak["close"].max()

        rebound_after_low = (
            after_peak_max / after_peak_min - 1
        ) * 100

    else:

        rebound_after_low = 0


    # --------------------------------------------------------
    # 前30分钟成交量
    # --------------------------------------------------------

    early_df = df.head(EARLY_MINUTES)

    early_volume = early_df["volume"].sum()

    early_volume_ratio = (
        early_volume / total_volume
        if total_volume > 0
        else 0
    )

    early_volume_ratio *= 100


    # --------------------------------------------------------
    # VWAP
    # --------------------------------------------------------

    vwap = calc_vwap(df)

    if pd.notna(vwap):

        close_vs_vwap = (
            last_price / vwap - 1
        ) * 100

    else:

        close_vs_vwap = np.nan


    # --------------------------------------------------------
    # 最高点之后的价格变化
    # --------------------------------------------------------

    if peak_position < len(df) - 1:

        after_peak_df = df.iloc[
            peak_position:
        ]

        # 后半段最低价
        post_peak_low = after_peak_df["close"].min()

        # 从高点回撤
        post_peak_drawdown = (
            post_peak_low / high_price - 1
        ) * 100

    else:

        post_peak_drawdown = 0


    # --------------------------------------------------------
    # 午后波动
    # --------------------------------------------------------

    afternoon_start = int(len(df) * 0.60)

    afternoon = df.iloc[
        afternoon_start:
    ]

    if len(afternoon) > 5:

        afternoon_high = afternoon["close"].max()

        afternoon_low = afternoon["close"].min()

        afternoon_range = (
            afternoon_high / afternoon_low - 1
        ) * 100

    else:

        afternoon_range = 0


    return {

        "open": open_price,

        "close": last_price,

        "high": high_price,

        "total_return": total_return,

        "peak_return": peak_return,

        "peak_minutes": peak_minutes,

        "drawdown_from_peak": drawdown_from_peak,

        "post_peak_drawdown": post_peak_drawdown,

        "rebound_after_low": rebound_after_low,

        "early_volume_ratio": early_volume_ratio,

        "vwap": vwap,

        "close_vs_vwap": close_vs_vwap,

        "afternoon_range": afternoon_range,

        "bars": len(df)
    }


# ============================================================
# 开始扫描
# ============================================================

results = []


for symbol, group in df_min.groupby("symbol"):

    result = analyze_stock(group)

    if result is None:
        continue

    result["symbol"] = symbol

    stock_name = df_stocks.loc[
        df_stocks["symbol"] == symbol,
        "name"
    ]

    if len(stock_name) > 0:
        result["name"] = stock_name.iloc[0]
    else:
        result["name"] = ""


    # ========================================================
    # 加入日线数据
    # ========================================================

    daily = df_daily[
        df_daily["symbol"] == symbol
    ]

    if not daily.empty:

        d = daily.iloc[0]

        result["daily_open"] = d["open"]

        result["daily_high"] = d["high"]

        result["daily_low"] = d["low"]

        result["daily_close"] = d["close"]

    else:

        result["daily_open"] = np.nan

        result["daily_high"] = np.nan

        result["daily_low"] = np.nan

        result["daily_close"] = np.nan


    results.append(result)


df_result = pd.DataFrame(results)


if df_result.empty:

    print("❌ 没有可以分析的股票")

    raise SystemExit


# ============================================================
# 相似度评分
# ============================================================

def similarity_score(row):

    score = 0


    # --------------------------------------------------------
    # 1. 早盘快速冲高
    # --------------------------------------------------------

    if row["peak_minutes"] <= 15:

        score += 25

    elif row["peak_minutes"] <= 30:

        score += 20

    elif row["peak_minutes"] <= 45:

        score += 10


    # --------------------------------------------------------
    # 2. 早盘冲高幅度
    # --------------------------------------------------------

    if row["peak_return"] >= 5:

        score += 20

    elif row["peak_return"] >= 3:

        score += 15

    elif row["peak_return"] >= 2:

        score += 8


    # --------------------------------------------------------
    # 3. 冲高后的回撤
    # --------------------------------------------------------

    dd = abs(row["drawdown_from_peak"])

    if dd >= 5:

        score += 20

    elif dd >= 3:

        score += 15

    elif dd >= 2:

        score += 8


    # --------------------------------------------------------
    # 4. 成交量集中在早盘
    # --------------------------------------------------------

    ev = row["early_volume_ratio"]

    if ev >= 40:

        score += 15

    elif ev >= 30:

        score += 12

    elif ev >= 25:

        score += 8


    # --------------------------------------------------------
    # 5. 最高点后没有再次大幅反弹
    # --------------------------------------------------------

    rb = row["rebound_after_low"]

    if rb <= 2:

        score += 10

    elif rb <= 3:

        score += 6


    # --------------------------------------------------------
    # 6. 午后波动较小
    # --------------------------------------------------------

    ar = row["afternoon_range"]

    if ar <= 2:

        score += 10

    elif ar <= 4:

        score += 6


    return score


df_result["similarity_score"] = (
    df_result.apply(
        similarity_score,
        axis=1
    )
)


# ============================================================
# 额外过滤
# ============================================================

df_result["daily_return"] = (
    df_result["close"]
    / df_result["open"]
    - 1
) * 100


# ============================================================
# 排序
# ============================================================

df_result = df_result.sort_values(
    [
        "similarity_score",
        "peak_return",
        "early_volume_ratio"
    ],
    ascending=False
)


# ============================================================
# 输出
# ============================================================

print()
print("=" * 120)
print("📊 分时走势相似股票")
print("=" * 120)

columns = [
    "symbol",
    "name",
    "similarity_score",
    "daily_return",
    "peak_minutes",
    "peak_return",
    "drawdown_from_peak",
    "early_volume_ratio",
    "rebound_after_low",
    "afternoon_range",
    "close_vs_vwap"
]

show = df_result[
    columns
].head(30).copy()


show.columns = [
    "代码",
    "名称",
    "相似度",
    "日内涨幅",
    "最高点分钟",
    "最高点涨幅",
    "冲高回撤",
    "前30分量比",
    "回撤后反弹",
    "午后振幅",
    "收盘_VWAP"
]


print(
    show.to_string(
        index=False,
        formatters={
            "相似度": "{:.0f}".format,
            "日内涨幅": "{:.2f}%".format,
            "最高点分钟": "{:.1f}".format,
            "最高点涨幅": "{:.2f}%".format,
            "冲高回撤": "{:.2f}%".format,
            "前30分量比": "{:.1f}%".format,
            "回撤后反弹": "{:.2f}%".format,
            "午后振幅": "{:.2f}%".format,
            "收盘_VWAP": "{:.2f}%".format,
        }
    )
)


# ============================================================
# 保存 CSV
# ============================================================

filename = (
    f"intraday_similar_"
    f"{sector_name}_"
    f"{trade_date}.csv"
)

# df_result.to_csv(
#     filename,
#     index=False,
#     encoding="utf-8-sig"
# )


print()
print("=" * 90)
print(f"✅ 扫描完成")
print(f"✅ 结果保存：{filename}")
print("=" * 90)