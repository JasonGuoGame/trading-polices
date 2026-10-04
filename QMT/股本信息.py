# -*- coding: utf-8 -*-

import pymysql
import datetime
import time


# ============================================================
# MySQL Configuration
# ============================================================

DB_CONFIG = {
    'host': 'localhost',
    'port': 3306,
    'user': 'root',
    'password': 'root_secret_2026',
    'database': 'quant_db',
    'charset': 'utf8mb4',
    'autocommit': False
}


# ============================================================
# Configuration
# ============================================================

BATCH_SIZE = 200


# ============================================================
# Safely Get Dictionary Value
# ============================================================

def get_value(detail, *keys, default=None):

    if not isinstance(detail, dict):
        return default

    for key in keys:

        if key in detail:

            value = detail[key]

            if value is not None and value != '':
                return value

    return default


# ============================================================
# Get All Shanghai and Shenzhen A-Shares
# ============================================================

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


# ============================================================
# Parse Instrument Information
# ============================================================

def parse_instrument(stockcode, detail):

    if not detail:
        return None

    # --------------------------------------------------------
    # Stock Code
    # --------------------------------------------------------

    code = stockcode

    if '.' in stockcode:
        stock_code = stockcode.split('.')[0]
    else:
        stock_code = stockcode

    # --------------------------------------------------------
    # Exchange
    # --------------------------------------------------------

    exchange = None

    if '.' in stockcode:

        suffix = stockcode.split('.')[-1].upper()

        if suffix in ('SH', 'SSE'):
            exchange = 'SH'

        elif suffix in ('SZ', 'SZSE'):
            exchange = 'SZ'

        elif suffix in ('BJ', 'BSE'):
            exchange = 'BJ'

    if exchange is None:

        exchange = get_value(
            detail,
            'Exchange',
            'exchange',
            'ExchangeID',
            default=None
        )

    # --------------------------------------------------------
    # Stock Name
    # --------------------------------------------------------

    name = get_value(
        detail,
        'InstrumentName',
        'instrument_name',
        'name',
        'Name',
        default=None
    )

    # --------------------------------------------------------
    # Full Name
    # --------------------------------------------------------

    fullname = get_value(
        detail,
        'FullName',
        'full_name',
        'CompanyName',
        'company_name',
        default=None
    )

    # --------------------------------------------------------
    # Market
    # --------------------------------------------------------

    market = None

    if stock_code.startswith(
        ('688',)
    ):

        market = 'STAR'

    elif stock_code.startswith(
        ('300', '301')
    ):

        market = 'ChiNext'

    elif stock_code.startswith(
        ('600', '601', '603', '605')
    ):

        market = 'Main Board'

    elif stock_code.startswith(
        ('000', '001', '002', '003')
    ):

        market = 'Main Board'

    elif stock_code.startswith(
        ('8', '4')
    ):

        market = 'BSE'

    # --------------------------------------------------------
    # Use QMT market field if available
    # --------------------------------------------------------

    qmt_market = get_value(
        detail,
        'Market',
        'market',
        'MarketType',
        default=None
    )

    if qmt_market:
        market = str(qmt_market)

    # --------------------------------------------------------
    # Industry
    #
    # get_instrument_detail() may not provide industry data.
    # Keep it NULL if unavailable.
    # --------------------------------------------------------

    industry = get_value(
        detail,
        'Industry',
        'industry',
        default=None
    )

    # --------------------------------------------------------
    # Listing Date
    # --------------------------------------------------------

    list_date = get_value(
        detail,
        'OpenDate',
        'openDate',
        'ListDate',
        'list_date',
        default=None
    )

    # --------------------------------------------------------
    # Total Shares
    # --------------------------------------------------------

    total_shares = get_value(
        detail,
        'TotalVolume',
        'TotalShares',
        'total_shares',
        default=None
    )

    # --------------------------------------------------------
    # Float Shares
    # --------------------------------------------------------

    float_shares = get_value(
        detail,
        'FloatVolume',
        'FloatShares',
        'float_volume',
        'float_shares',
        default=None
    )

    # --------------------------------------------------------
    # Free Float Shares
    # --------------------------------------------------------

    free_float_shares = get_value(
        detail,
        'FreeFloatVolume',
        'FreeFloatShares',
        'free_float_shares',
        default=None
    )

    # --------------------------------------------------------
    # Market Capitalization
    # --------------------------------------------------------

    market_cap = get_value(
        detail,
        'MarketValue',
        'MarketCap',
        'market_cap',
        default=None
    )

    # --------------------------------------------------------
    # Float Market Capitalization
    # --------------------------------------------------------

    float_market_cap = get_value(
        detail,
        'FloatMarketValue',
        'FloatMarketCap',
        'float_market_cap',
        default=None
    )

    return (
        code,
        stock_code,
        name,
        exchange,
        market,
        industry,
        list_date,
        total_shares,
        float_shares,
        free_float_shares,
        market_cap,
        float_market_cap
    )


# ============================================================
# Batch Save to MySQL
# ============================================================

def save_batch(conn, data):

    if not data:
        return 0

    sql = """
        INSERT INTO stk_instrument
        (
            symbol,
            stock_code,
            name,
            exchange,
            market,
            industry,
            list_date,
            total_shares,
            float_shares,
            free_float_shares,
            market_cap,
            float_market_cap,
            updated_at
        )
        VALUES
        (
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s,
            NOW()
        )
        ON DUPLICATE KEY UPDATE

            stock_code = VALUES(stock_code),
            name = VALUES(name),
            exchange = VALUES(exchange),
            market = VALUES(market),
            industry = VALUES(industry),
            list_date = VALUES(list_date),
            total_shares = VALUES(total_shares),
            float_shares = VALUES(float_shares),
            free_float_shares = VALUES(free_float_shares),
            market_cap = VALUES(market_cap),
            float_market_cap = VALUES(float_market_cap),
            updated_at = NOW()
    """

    try:

        with conn.cursor() as cursor:

            cursor.executemany(
                sql,
                data
            )

        conn.commit()

        return len(data)

    except Exception as e:

        conn.rollback()

        print(
            f"MySQL batch insert failed: {e}"
        )

        return 0


# ============================================================
# Main Synchronization
# ============================================================

def sync_instruments(ContextInfo):

    start_time = time.time()

    print()
    print("=" * 70)
    print("        QMT -> stk_instrument Synchronization")
    print("=" * 70)

    # --------------------------------------------------------
    # 1. Get stock list
    # --------------------------------------------------------

    stocks = get_a_share_stocks(
        ContextInfo
    )

    if not stocks:

        print(
            "No Shanghai or Shenzhen A-share stocks found."
        )

        return

    # --------------------------------------------------------
    # 2. Connect to MySQL
    # --------------------------------------------------------

    try:

        conn = pymysql.connect(
            **DB_CONFIG
        )

    except Exception as e:

        print(
            f"MySQL connection failed: {e}"
        )

        return

    # --------------------------------------------------------
    # 3. Process stocks
    # --------------------------------------------------------

    total = len(stocks)

    success_count = 0
    fail_count = 0

    batch_data = []

    for i, stock in enumerate(
        stocks,
        start=1
    ):

        try:

            # =================================================
            # Core QMT API
            # =================================================

            detail = ContextInfo.get_instrument_detail(
                stock
            )

            if not detail:

                fail_count += 1

                print(
                    f"Warning: No instrument detail returned "
                    f"for {stock}"
                )

                continue

            record = parse_instrument(
                stock,
                detail
            )

            if record is None:

                fail_count += 1

                continue

            batch_data.append(
                record
            )

            # ------------------------------------------------
            # Save every 200 stocks
            # ------------------------------------------------

            if len(batch_data) >= BATCH_SIZE:

                saved = save_batch(
                    conn,
                    batch_data
                )

                success_count += saved

                print(
                    f"Progress: "
                    f"{i}/{total} "
                    f"| Batch saved: {saved} "
                    f"| Success: {success_count} "
                    f"| Failed: {fail_count}"
                )

                batch_data = []

        except Exception as e:

            fail_count += 1

            print(
                f"Failed to process {stock}: {e}"
            )

        # ----------------------------------------------------
        # Prevent excessive QMT API calls
        # ----------------------------------------------------

        if i % 50 == 0:

            time.sleep(0.2)

    # --------------------------------------------------------
    # 4. Save remaining records
    # --------------------------------------------------------

    if batch_data:

        saved = save_batch(
            conn,
            batch_data
        )

        success_count += saved

        print(
            f"Final batch saved: {saved}"
        )

    # --------------------------------------------------------
    # 5. Close MySQL connection
    # --------------------------------------------------------

    conn.close()

    elapsed = time.time() - start_time

    print()
    print("=" * 70)
    print("Synchronization completed")
    print("-" * 70)
    print(f"Total stocks: {total}")
    print(f"Successfully saved: {success_count}")
    print(f"Failed: {fail_count}")
    print(f"Elapsed time: {elapsed:.2f} seconds")
    print("=" * 70)


# ============================================================
# QMT Initialization
# ============================================================

def init(ContextInfo):

    print(
        "Starting QMT instrument synchronization..."
    )

    sync_instruments(
        ContextInfo
    )

# ============================================================
# QMT Callback
# ============================================================

def handlebar(ContextInfo):

    pass