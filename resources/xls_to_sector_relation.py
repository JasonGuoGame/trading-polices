import pandas as pd
from sqlalchemy import create_engine, text

# ================= 1. 配置参数 =================

# TXT 文件路径
TXT_PATH = "燃料电池.txt"

# 用户指定的板块名称
SECTOR_NAME = "概念-共封装光学(CPO)"


# ================= 2. 数据库配置 =================

DB_USER = "root"
DB_PASS = "root_secret_2026"
DB_HOST = "localhost"
DB_PORT = 3306
DB_NAME = "quant_db"

DB_URL = (
    f"mysql+pymysql://{DB_USER}:{DB_PASS}"
    f"@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    f"?charset=utf8mb4"
)

engine = create_engine(DB_URL)


def main():

    # =====================================================
    # 1. 读取 TXT 文件
    # =====================================================

    print(f"1. 正在读取 TXT 文件: {TXT_PATH}")

    try:
        with open(
            TXT_PATH,
            "r",
            encoding="utf-8-sig"
        ) as f:

            stock_names = [
                line.strip()
                for line in f
                if line.strip()
            ]

    except UnicodeDecodeError:

        print("UTF-8 读取失败，尝试使用 GB18030...")

        with open(
            TXT_PATH,
            "r",
            encoding="gb18030"
        ) as f:

            stock_names = [
                line.strip()
                for line in f
                if line.strip()
            ]

    # 去重，保持原来的顺序
    stock_names = list(
        dict.fromkeys(stock_names)
    )

    print(
        f"从 TXT 中共提取到 "
        f"{len(stock_names)} 个非空股票名称。"
    )

    if not stock_names:
        print("未提取到任何有效股票名称，程序退出。")
        return

    print(
        f"股票名称示例（前10个）: "
        f"{stock_names[:10]}"
    )


    # =====================================================
    # 2. 从数据库查询 stocks 表建立映射
    # =====================================================

    print("2. 正在从数据库查询 stocks 基础表...")

    with engine.connect() as conn:

        query_sql = """
            SELECT
                name,
                symbol
            FROM stocks
            WHERE name IS NOT NULL
        """

        stocks_db = pd.read_sql(
            query_sql,
            conn
        )

    print(
        f"stocks 表共读取 "
        f"{len(stocks_db)} 条记录。"
    )


    # =====================================================
    # 3. 建立 name -> symbol 映射
    # =====================================================

    stocks_db["name"] = (
        stocks_db["name"]
        .astype(str)
        .str.strip()
    )

    stocks_db["symbol"] = (
        stocks_db["symbol"]
        .astype(str)
        .str.strip()
    )

    name_to_symbol = dict(
        zip(
            stocks_db["name"],
            stocks_db["symbol"]
        )
    )


    # =====================================================
    # 4. 匹配股票名称获取 Symbol
    # =====================================================

    print("3. 正在匹配股票 Symbol...")

    matched_data = []
    unmatched_names = []

    for name in stock_names:

        if name in name_to_symbol:

            symbol = name_to_symbol[name]

            matched_data.append({
                "symbol": symbol,
                "sector_name": SECTOR_NAME
            })

        else:

            unmatched_names.append(name)


    print(
        f"匹配成功: "
        f"{len(matched_data)} 条 | "
        f"未能从 stocks 表找到 symbol: "
        f"{len(unmatched_names)} 条"
    )


    # =====================================================
    # 5. 显示未匹配股票
    # =====================================================

    if unmatched_names:

        print(
            "\n⚠️ 未找到的股票名称 "
            f"（共 {len(unmatched_names)} 个，前30个）:"
        )

        for name in unmatched_names[:30]:

            print(f"  - {name}")


    if not matched_data:

        print(
            "无匹配数据可写入，程序结束。"
        )

        return


    # =====================================================
    # 6. 去重
    # =====================================================

    matched_df = pd.DataFrame(
        matched_data
    )

    matched_df = matched_df.drop_duplicates(
        subset=["symbol", "sector_name"]
    )

    matched_data = matched_df.to_dict(
        orient="records"
    )

    print(
        f"\n去重后准备写入: "
        f"{len(matched_data)} 条"
    )


    # =====================================================
    # 7. 批量写入 stock_sector_relation
    # =====================================================

    print(
        f"4. 正在写入 stock_sector_relation "
        f"(sector_name='{SECTOR_NAME}')..."
    )

    insert_sql = text("""
        INSERT IGNORE INTO stock_sector_relation
        (
            symbol,
            sector_name
        )
        VALUES
        (
            :symbol,
            :sector_name
        )
    """)

    with engine.begin() as conn:

        result = conn.execute(
            insert_sql,
            matched_data
        )


    print(
        f"✅ 数据写入完成！"
        f"本次新增/影响 {result.rowcount} 条。"
    )


    # =====================================================
    # 8. 验证数据库
    # =====================================================

    verify_sql = text("""
        SELECT COUNT(*)
        FROM stock_sector_relation
        WHERE sector_name = :sector_name
    """)

    with engine.connect() as conn:

        count = conn.execute(
            verify_sql,
            {
                "sector_name": SECTOR_NAME
            }
        ).scalar()


    print(
        f"数据库中当前 "
        f"'{SECTOR_NAME}' "
        f"共有 {count} 条股票关系。"
    )


if __name__ == "__main__":
    main()