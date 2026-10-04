# -*- coding: utf-8 -*-
import datetime
import time
import pymysql

# --- Configuration ---
DB_CONFIG = {
    'host': 'localhost',
    'port': 3306,
    'user': 'root',
    'password': 'root_secret_2026',
    'database': 'quant_db',
    'charset': 'utf8mb4',
    'autocommit': True
}
MIN_PERIOD = '1m'
INTERVAL_SECONDS = 900  # 20-minute loop
# ---------------------

def format_qmt_time(time_str):
    """Format time string natively without Pandas parsing."""
    s = str(time_str).strip()
    if len(s) == 14:  # 20260824093000 -> 2026-08-24 09:30:00
        return f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
    elif len(s) >= 12:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:00"
    elif '-' in s:
        return s
    return s

def get_a_share_stocks(ContextInfo):
    """Fetch stock list."""
    all_sectors = ['ASHR', '\u4ed0\u6df1A\u80a1']
    for sector in all_sectors:
        try:
            stocks = ContextInfo.get_stock_list_in_sector(sector)
            if stocks and len(stocks) > 3000:
                return stocks
        except Exception:
            continue
    sh = ContextInfo.get_stock_list_in_sector('\u4e0a\u8bc1A\u80a1') or []
    sz = ContextInfo.get_stock_list_in_sector('\u6df1\u8bc1A\u80a1') or []
    return list(set(sh + sz))

def run_local_cache_sync(ContextInfo):
    """Extract data safely using get_market_data_ex via raw numpy values."""
    now = datetime.datetime.now()
    today_str = now.strftime('%Y%m%d')
    
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Reading today's ({today_str}) minute data using get_market_data_ex...")

    all_stocks = ContextInfo.stocks
    batch_size = 200
    
    try:
        conn = pymysql.connect(**DB_CONFIG)
    except Exception as e:
        print(f"ERROR: Cannot connect to MySQL: {e}")
        return

    total_records = 0
    fields = ['open', 'high', 'low', 'close', 'volume', 'amount']
    
    for i in range(0, len(all_stocks), batch_size):
        chunk = all_stocks[i : i + batch_size]

        # 2. 调用 get_market_data_ex 接口
        res_data = ContextInfo.get_market_data_ex(
            fields=fields,
            stock_code=chunk,
            period=MIN_PERIOD,
            start_time=today_str,
            end_time=today_str,
            subscribe=False
        )
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Reading using get_market_data_ex...")
        if not res_data or not isinstance(res_data, dict):
            continue

        insert_data = []

        for stock in chunk:
            if stock not in res_data:
                continue

            df = res_data[stock]
            if df is None or getattr(df, 'empty', True):
                continue

            try:
                # 安全解析：获取时间索引列表和列名映射，不使用 .to_dict() 或 iterrows()
                times = list(df.index)
                columns = list(df.columns)
                
                # 获取各个字段在 columns 中的位置索引
                col_idx = {}
                for f in fields:
                    if f in columns:
                        col_idx[f] = columns.index(f)

                if len(col_idx) < len(fields):
                    continue

                # 取出底层 NumPy 数组，绕过 Cython 序列化校验
                val_matrix = df.values

                for row_idx, time_key in enumerate(times):
                    try:
                        open_p = float(val_matrix[row_idx][col_idx['open']])
                        high_p = float(val_matrix[row_idx][col_idx['high']])
                        low_p = float(val_matrix[row_idx][col_idx['low']])
                        close_p = float(val_matrix[row_idx][col_idx['close']])
                        vol = int(val_matrix[row_idx][col_idx['volume']])
                        amt = float(val_matrix[row_idx][col_idx['amount']])
                    except (ValueError, TypeError, IndexError):
                        continue

                    if close_p <= 0 or vol <= 0:
                        continue

                    formatted_time = format_qmt_time(time_key)
                    insert_data.append((stock, formatted_time, open_p, high_p, low_p, close_p, vol, amt))

            except Exception:
                continue

        # 3. 批量推送到 MySQL
        if insert_data:
            upsert_sql = """
                INSERT INTO stk_min_kline 
                (symbol, trade_time, open, high, low, close, volume, amount)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE 
                    open = VALUES(open), high = VALUES(high), low = VALUES(low),
                    close = VALUES(close), volume = VALUES(volume), amount = VALUES(amount);
            """
            try:
                with conn.cursor() as cursor:
                    cursor.executemany(upsert_sql, insert_data)
                total_records += len(insert_data)
            except Exception as e:
                print(f"ERROR: Batch insert failed: {e}")

    conn.close()
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] SUCCESS: Local cache read complete. Saved records: {total_records}")

def init(ContextInfo):
    print("Loading stocks...")
    ContextInfo.stocks = get_a_share_stocks(ContextInfo)
    print(f"Loaded {len(ContextInfo.stocks)} stocks. Starting local cache reading loop...")

    while True:
        run_local_cache_sync(ContextInfo)
        print(f"Sleeping for 20 minutes before next local sync...\n")
        time.sleep(INTERVAL_SECONDS)

def handlebar(ContextInfo):
    pass