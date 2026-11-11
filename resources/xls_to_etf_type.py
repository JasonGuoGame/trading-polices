import pandas as pd
from sqlalchemy import create_engine, text

# ================= 1. 配置参数 =================

TXT_PATH = "etf.txt"

# 本次统一设置的 ETF 分类
ETF_TYPE = "STOCK"
ETF_SUB_TYPE = "INDUSTRY"

# ETF 对应的具体行业
# 宽基 ETF 不属于具体行业，因此默认设置为空
INDUSTRY_NAME = "创业板算力"

# 例如：
# ETF_TYPE = "STOCK"
# ETF_SUB_TYPE = "INDUSTRY"
# INDUSTRY_NAME = "半导体"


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

            etf_names = [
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

            etf_names = [
                line.strip()
                for line in f
                if line.strip()
            ]

    # 去重，保持原来的顺序
    etf_names = list(dict.fromkeys(etf_names))

    print(f"从 TXT 中共提取到 {len(etf_names)} 个 ETF 名称。")

    if not etf_names:
        print("未提取到任何有效 ETF 名称，程序退出。")
        return

    print(f"ETF 名称示例（前10个）: {etf_names[:10]}")

    # =====================================================
    # 2. 从数据库查询 stk_etf_info
    # =====================================================

    print("2. 正在从数据库查询 ETF 基础信息...")

    with engine.connect() as conn:

        query_sql = """
            SELECT
                name,
                symbol
            FROM stk_etf_info
            WHERE name IS NOT NULL
        """

        etf_db = pd.read_sql(
            query_sql,
            conn
        )

    print(f"stk_etf_info 表共读取 {len(etf_db)} 条记录。")

    if etf_db.empty:
        print("ETF 基础信息表为空，请先执行 QMT ETF 同步程序。")
        return

    # =====================================================
    # 3. 建立 name -> symbol 映射
    # =====================================================

    etf_db["name"] = (
        etf_db["name"]
        .astype(str)
        .str.strip()
    )

    etf_db["symbol"] = (
        etf_db["symbol"]
        .astype(str)
        .str.strip()
    )

    # 检查数据库是否存在重复名称
    duplicate_names = etf_db[
        etf_db["name"].duplicated(keep=False)
    ]

    if not duplicate_names.empty:
        print("⚠️ 数据库存在同名 ETF，请注意名称匹配：")
        print(duplicate_names.to_string(index=False))

    name_to_symbol = dict(
        zip(
            etf_db["name"],
            etf_db["symbol"]
        )
    )

    # =====================================================
    # 4. 匹配 ETF 名称获取 Symbol
    # =====================================================

    print("3. 正在匹配 ETF Symbol...")

    matched_data = []
    unmatched_names = []

    for name in etf_names:

        if name in name_to_symbol:

            symbol = name_to_symbol[name]

            matched_data.append({
                "symbol": symbol,
                "etf_type": ETF_TYPE,
                "etf_sub_type": ETF_SUB_TYPE,
                "industry_name": INDUSTRY_NAME
            })

        else:

            unmatched_names.append(name)

    print(
        f"匹配成功: {len(matched_data)} 条 | "
        f"未能从 stk_etf_info 表找到 symbol: "
        f"{len(unmatched_names)} 条"
    )

    # =====================================================
    # 5. 显示未匹配 ETF
    # =====================================================

    if unmatched_names:

        print(
            f"\n⚠️ 未找到的 ETF 名称 "
            f"（共 {len(unmatched_names)} 个，前30个）:"
        )

        for name in unmatched_names[:30]:
            print(f"  - {name}")

    if not matched_data:
        print("无匹配数据可更新，程序结束。")
        return

    # =====================================================
    # 6. 去重
    # =====================================================

    matched_df = pd.DataFrame(matched_data)

    matched_df = matched_df.drop_duplicates(
        subset=["symbol"]
    )

    matched_data = matched_df.to_dict(
        orient="records"
    )

    print(f"\n去重后准备更新: {len(matched_data)} 条")

    # =====================================================
    # 7. 批量更新 stk_etf_info
    # =====================================================

    print(
        f"4. 正在更新 stk_etf_info "
        f"(etf_type='{ETF_TYPE}', "
        f"etf_sub_type='{ETF_SUB_TYPE}', "
        f"industry_name='{INDUSTRY_NAME}')..."
    )

    update_sql = text("""
        UPDATE stk_etf_info
        SET
            etf_type = :etf_type,
            etf_sub_type = :etf_sub_type,
            industry_name = :industry_name
        WHERE symbol = :symbol
    """)

    with engine.begin() as conn:

        result = conn.execute(
            update_sql,
            matched_data
        )

        affected_rows = result.rowcount

    print(
        f"✅ 数据更新完成！"
        f"本次影响 {affected_rows} 条记录。"
    )

    # =====================================================
    # 8. 验证数据库
    # =====================================================

    verify_sql = text("""
        SELECT
            etf_type,
            etf_sub_type,
            industry_name,
            COUNT(*) AS total_count
        FROM stk_etf_info
        WHERE etf_type = :etf_type
          AND etf_sub_type = :etf_sub_type
          AND industry_name <=> :industry_name
        GROUP BY
            etf_type,
            etf_sub_type,
            industry_name
    """)

    with engine.connect() as conn:

        result = conn.execute(
            verify_sql,
            {
                "etf_type": ETF_TYPE,
                "etf_sub_type": ETF_SUB_TYPE,
                "industry_name": INDUSTRY_NAME
            }
        )

        rows = result.fetchall()

    print("\n========== ETF 分类验证 ==========")

    for row in rows:
        print(
            f"一级分类: {row.etf_type} | "
            f"二级分类: {row.etf_sub_type} | "
            f"具体行业: {row.industry_name} | "
            f"数量: {row.total_count}"
        )

    print("==================================")


if __name__ == "__main__":
    main()