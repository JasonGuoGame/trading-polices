import pymysql
import pandas as pd

# ==============================================================================
# 【配置区】只需修改 DB_CONFIG 中的数据库连接信息
# ==============================================================================
DB_CONFIG = {
    "host": "localhost",
    "port": 3306,
    "user": "root",
    "password": "root_secret_2026",
    "charset": "utf8mb4",
}

# 补齐起始日期（设为 None 则自动补齐表内所有 amount_ratio 为 NULL 的历史记录）
START_DATE = "2026-06-24"

# 已实锤：stk_daily_kline.amount 单位为“元”，且表内是纯正全A股（5221只）
AMOUNT_TO_YUAN = 1

# 收盘快照识别规则：
#   False -> 取每天最晚的一条 snapshot_time（如 15:00:00；若当天全是 NULL 也能自动兼容）
#   True  -> 若当天同时存在盘中时间戳和 NULL，优先把 NULL 当作收盘记录
EOD_PREFER_NULL = False
# ==============================================================================


def clean_sector_name(raw_name: str) -> str:
    """精准剥离 stock_sector_relation 中的 '行业-' 和 '概念-' 前缀"""
    raw_name = raw_name.strip()
    for prefix in ("行业-", "概念-"):
        if raw_name.startswith(prefix):
            return raw_name[len(prefix):]
    return raw_name


def query_df(conn, sql: str, params=None) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cols = [desc[0] for desc in cur.description]
    return pd.DataFrame(list(rows), columns=cols)


def load_sector_relation(conn) -> pd.DataFrame:
    sql = "SELECT symbol, sector_name FROM quant_db.stock_sector_relation"
    df = query_df(conn, sql)
    df["symbol"] = df["symbol"].astype(str)
    df["sector_name"] = df["sector_name"].astype(str).map(clean_sector_name)
    # 防止极少数"行业-XX"与"概念-XX"撞名导致同一只股票在同板块内重复计算
    return df.drop_duplicates(subset=["symbol", "sector_name"])


def get_pending_dates(conn, start_date) -> list:
    if start_date:
        sql = """
            SELECT DISTINCT trade_date
            FROM trading_review.stk_sector_breadths
            WHERE trade_date >= %s AND amount_ratio IS NULL
            ORDER BY trade_date ASC
        """
        df = query_df(conn, sql, (start_date,))
    else:
        sql = """
            SELECT DISTINCT trade_date
            FROM trading_review.stk_sector_breadths
            WHERE amount_ratio IS NULL
            ORDER BY trade_date ASC
        """
        df = query_df(conn, sql)
    return df["trade_date"].tolist() if not df.empty else []


def get_eod_target_rows(conn, trade_date) -> pd.DataFrame:
    sql = """
        SELECT id, sector_name, sector_type, snapshot_time, amount_ratio
        FROM trading_review.stk_sector_breadths
        WHERE trade_date = %s
    """
    df = query_df(conn, sql, (trade_date,))
    if df.empty:
        return df

    if EOD_PREFER_NULL:
        df["_sort_key"] = df["snapshot_time"].apply(
            lambda x: pd.Timestamp("2099-12-31") if pd.isna(x) else pd.Timestamp(x)
        )
    else:
        df["_sort_key"] = df["snapshot_time"].apply(
            lambda x: pd.Timestamp("1970-01-01") if pd.isna(x) else pd.Timestamp(x)
        )

    eod_df = (
        df.sort_values("_sort_key")
          .groupby("sector_name", as_index=False)
          .tail(1)
    )
    eod_df = eod_df[eod_df["amount_ratio"].isna()]
    return eod_df[["id", "sector_name", "sector_type"]]


def get_daily_kline_amounts(conn, trade_date) -> pd.DataFrame:
    # 命中 idx_date_amount (trade_date, amount) 覆盖索引，速度极快
    sql = """
        SELECT symbol, amount
        FROM quant_db.stk_daily_kline
        WHERE trade_date = %s
          AND amount IS NOT NULL
    """
    df = query_df(conn, sql, (trade_date,))
    if df.empty:
        return df

    df["symbol"] = df["symbol"].astype(str)
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0) * AMOUNT_TO_YUAN
    return df


def main():
    conn = pymysql.connect(**DB_CONFIG)
    try:
        print("1. 正在加载板块成分关系并清洗前缀...")
        rel_df = load_sector_relation(conn)
        print(f"   已加载 {len(rel_df)} 条成分关系，涵盖 {rel_df['sector_name'].nunique()} 个清洗后板块。")

        pending_dates = get_pending_dates(conn, START_DATE)
        print(f"2. 共发现 {len(pending_dates)} 个待补齐交易日。")
        if not pending_dates:
            print("没有需要补齐的数据，退出。")
            return

        update_sql = """
            UPDATE trading_review.stk_sector_breadths
            SET sector_amount = %s, amount_ratio = %s
            WHERE id = %s
        """

        total_updated = 0
        checked_unmatched = False

        for idx, trade_date in enumerate(pending_dates):
            eod_df = get_eod_target_rows(conn, trade_date)
            if eod_df.empty:
                continue

            kline_df = get_daily_kline_amounts(conn, trade_date)
            if kline_df.empty:
                print(f"   [{trade_date}] ⚠️ stk_daily_kline 无当日行情，跳过")
                continue

            market_amount = float(kline_df["amount"].sum())
            if market_amount <= 0:
                print(f"   [{trade_date}] ⚠️ 全市场总成交额为 0，跳过")
                continue

            # 关联成分股并计算各板块成交额及占比(%)
            merged = rel_df.merge(kline_df, on="symbol", how="inner")
            sec_amt = (
                merged.groupby("sector_name", as_index=False)["amount"]
                      .sum()
                      .rename(columns={"amount": "sector_amount"})
            )
            sec_amt["amount_ratio"] = sec_amt["sector_amount"] / market_amount * 100.0

            final_df = eod_df.merge(sec_amt, on="sector_name", how="inner")

            # 仅在首个有效交易日打印一次未匹配板块（预期只有那几个宽基和6个特殊名称）
            if not checked_unmatched:
                checked_unmatched = True
                unmatched = set(eod_df["sector_name"]) - set(final_df["sector_name"])
                if unmatched:
                    print(f"   ℹ️ 提示：以下 {len(unmatched)} 个板块不在关系表中（已自动跳过）: {sorted(unmatched)}")

            if final_df.empty:
                print(f"   [{trade_date}] ⚠️ 无可更新板块，跳过")
                continue

            update_rows = [
                (
                    round(float(row.sector_amount), 2),
                    round(float(row.amount_ratio), 4),
                    int(row.id),
                )
                for row in final_df.itertuples(index=False)
            ]

            with conn.cursor() as cur:
                cur.executemany(update_sql, update_rows)
            conn.commit()

            total_updated += len(update_rows)
            print(
                f"   [{idx + 1}/{len(pending_dates)}] {trade_date} 完成 | "
                f"更新 {len(update_rows)} 个板块 | 全市场成交 {market_amount / 1e8:.0f} 亿"
            )

        print(f"\n全部执行完毕！累计更新 {total_updated} 条收盘板块记录。")

    finally:
        conn.close()


if __name__ == "__main__":
    main()