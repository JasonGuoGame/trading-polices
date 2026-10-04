import akshare as ak
import pandas as pd
import requests
import time

# 全局设置 requests 的请求超时与 User-Agent，防止被服务器断开
requests.adapters.DEFAULT_RETRIES = 3
headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}

def get_stocks_by_board(board_name, board_type="concept"):
    """
    获取指定板块成份股（增加重试与防封机制）
    :param board_name: 板块准确名称（如 '燃料电池', '半导体'）
    :param board_type: 'industry'（行业）或 'concept'（概念）
    """
    print(f"Fetching stock list for [{board_name}] ({board_type})...")
    
    # 增加延时，防止请求过快被断开
    time.sleep(1)
    
    for attempt in range(3):
        try:
            if board_type == "industry":
                df = ak.stock_board_industry_cons_em(symbol=board_name)
            else:
                # 概念板块
                df = ak.stock_board_concept_cons_em(symbol=board_name)
                
            if not df.empty:
                return df
        except Exception as e:
            print(f"Attempt {attempt + 1} failed: {e}")
            time.sleep(2)  # 失败后等待 2 秒再试
            
    return pd.DataFrame()

def search_board_name(keyword):
    """
    辅助函数：查询包含关键字的正确板块名称及类型
    """
    print(f"Searching board names matching [{keyword}]...")
    try:
        # 查询概念板块列表
        concept_df = ak.stock_board_concept_name_em()
        matched_concepts = concept_df[concept_df['板块名称'].str.contains(keyword)]['板块名称'].tolist()
        
        # 查询行业板块列表
        industry_df = ak.stock_board_industry_name_em()
        matched_industries = industry_df[industry_df['板块名称'].str.contains(keyword)]['板块名称'].tolist()
        
        print(f"Matched Concepts (概念): {matched_concepts}")
        print(f"Matched Industries (行业): {matched_industries}")
        return matched_concepts, matched_industries
    except Exception as e:
        print(f"Search failed: {e}")
        return [], []

if __name__ == '__main__':
    # 1. 先检索正确的板块名称（“燃料电池”在东财中通常属于“概念板块”）
    concepts, industries = search_board_name("燃料电池")
    
    # 2. 如果找到了匹配的概念板块，取第一个获取成份股
    if concepts:
        target_board = concepts[0]  # 正确的名称通常就是 '燃料电池'
        df_stocks = get_stocks_by_board(target_board, board_type="concept")
        
        if not df_stocks.empty:
            print("\n" + "="*20 + f" {target_board} Sector Stocks " + "="*20)
            cols = [c for c in ['代码', '名称', '最新价', '涨跌幅'] if c in df_stocks.columns]
            print(df_stocks[cols].head(10).to_string(index=False))
            print(f"Total stocks count: {len(df_stocks)}")