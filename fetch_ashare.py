# ... existing code ...
import json
import re
import time
import traceback
from datetime import datetime, timedelta
import requests
import pandas as pd
import akshare as ak


def safe_float(val, default=0.0):
# ... existing code ...
def get_limit_up_threshold(code: str) -> float:
    """根据股票代码前缀返回对应板块的涨停幅度阈值（%）"""
    code_str = str(code).strip()
    if code_str.startswith(("30", "68")):
        return 19.8  # 创业板、科创板 20%
    if code_str.startswith(("8", "4", "92")):
        return 29.8  # 北交所 30%
    return 9.8       # 沪深主板 10%


def with_market_prefix(code: str) -> str:
    """为6位股票代码补充 sh/sz/bj 交易所前缀（适配腾讯/新浪日线接口）"""
    c = re.sub(r"^(sh|sz|bj)", "", str(code).strip())
    if c.startswith(("60", "68", "90")):
        return f"sh{c}"
    if c.startswith(("8", "4", "92")):
        return f"bj{c}"
    return f"sz{c}"


def fetch_benchmark_indices() -> dict:
    """获取上证指数与创业板指最新点位与涨跌幅（腾讯直连 -> 东财 -> 新浪三级容错）"""
    result = {
        "shIndex": 3380.00,
        "indexChange": 0.00,
        "cybIndex": 2240.00,
        "cybChange": 0.00,
    }
    # 优先使用腾讯行情直连（海外节点毫秒级响应）
    try:
        resp = requests.get("https://qt.gtimg.cn/q=sh000001,sz399006", timeout=8)
        resp.encoding = "gbk"
        for line in resp.text.strip().splitlines():
            if "v_sh000001=" in line:
                parts = line.split("~")
                if len(parts) > 33:
                    result["shIndex"] = round(safe_float(parts[3], 3380.0), 2)
                    result["indexChange"] = round(safe_float(parts[32], 0.0), 2)
            elif "v_sz399006=" in line:
                parts = line.split("~")
                if len(parts) > 33:
                    result["cybIndex"] = round(safe_float(parts[3], 2240.0), 2)
                    result["cybChange"] = round(safe_float(parts[32], 0.0), 2)
        if result["shIndex"] > 0:
            return result
    except Exception as exc:
        print(f"[提示] 腾讯指数直连跳过: {exc}")

    try:
        idx_df = retry_call(ak.stock_zh_index_spot_em, symbol="沪深重要指数", retries=1, desc="东财指数")
        sh_row = idx_df[idx_df["代码"] == "000001"]
        cyb_row = idx_df[idx_df["代码"] == "399006"]
        if not sh_row.empty:
            result["shIndex"] = round(safe_float(sh_row.iloc[0]["最新价"], 3380.0), 2)
            result["indexChange"] = round(safe_float(sh_row.iloc[0]["涨跌幅"], 0.0), 2)
        if not cyb_row.empty:
            result["cybIndex"] = round(safe_float(cyb_row.iloc[0]["最新价"], 2240.0), 2)
            result["cybChange"] = round(safe_float(cyb_row.iloc[0]["涨跌幅"], 0.0), 2)
    except Exception as exc:
        print(f"[提示] 东财指数接口跳过，使用默认基准: {exc}")
    return result


def fetch_tencent_batch_spot() -> pd.DataFrame:
    """
    通过腾讯财经批量行情接口（qt.gtimg.cn）获取全市场A股快照：
    海外 GitHub Actions 节点连通率极高，且直接返回涨跌幅、量比、换手率、流通市值。
    """
    code_fn = getattr(ak, "stock_info_a_code_name", None)
    if code_fn is None:
        raise RuntimeError("当前 akshare 缺少 stock_info_a_code_name")
    code_df = retry_call(code_fn, retries=2, desc="A股代码名录")
    codes = [str(c).strip() for c in code_df["code"].tolist() if str(c).strip().isdigit()]
    prefixed_codes = [with_market_prefix(c) for c in codes]

    rows = []
    batch_size = 80
    session = requests.Session()
    for i in range(0, len(prefixed_codes), batch_size):
        batch = prefixed_codes[i : i + batch_size]
        url = f"https://qt.gtimg.cn/q={','.join(batch)}"
        try:
            resp = session.get(url, timeout=10)
            resp.encoding = "gbk"
            for line in resp.text.strip().splitlines():
                if "~" not in line:
                    continue
                parts = line.split("~")
                if len(parts) < 50:
                    continue
                code = str(parts[2]).strip()
                name = str(parts[1]).strip()
                price = safe_float(parts[3])
                if price <= 0:
                    continue
                rows.append({
                    "代码": code,
                    "名称": name,
                    "最新价": price,
                    "涨跌幅_num": safe_float(parts[32]),
                    "成交额_num": safe_float(parts[37]) * 1e4,  # 腾讯成交额单位为万元
                    "换手率_num": safe_float(parts[38]),
                    "流通市值_亿": safe_float(parts[44]),         # 腾讯流通市值单位为亿元
                    "量比_num": safe_float(parts[49], 1.0),
                })
        except Exception:
            continue
        time.sleep(0.03)

    if not rows:
        raise RuntimeError("腾讯批量行情返回为空")
    return pd.DataFrame(rows)


def fetch_all_spot_with_fallback() -> tuple:
    """
    获取全市场A股实时/收盘快照（三级自动容错）：
    1. 东方财富（单次快速探测，避免海外 IP 阻塞耗时）
    2. 腾讯财经全市场批量直连（海外节点稳定首选）
    3. 新浪财经全市场快照（兼容 akshare 1.20+ 新旧函数名）
    """
    try:
        df = retry_call(ak.stock_zh_a_spot_em, retries=1, delay=1.0, desc="全市场A股快照(东财)")
        if df is not None and not df.empty:
            df["代码"] = df["代码"].astype(str).str.strip()
            df["名称"] = df["名称"].astype(str).str.strip()
            df["涨跌幅_num"] = df["涨跌幅"].apply(safe_float)
            df["成交额_num"] = df["成交额"].apply(safe_float)
            df["流通市值_亿"] = df["流通市值"].apply(safe_float) / 1e8
            df["量比_num"] = df["量比"].apply(safe_float)
            df["换手率_num"] = df["换手率"].apply(safe_float)
            return df, "eastmoney"
    except Exception as exc:
        print(f"[提示] 东财全市场快照不可用，切换至腾讯批量直连源: {exc}")

    try:
        tx_df = fetch_tencent_batch_spot()
        return tx_df, "tencent"
    except Exception as exc:
        print(f"[提示] 腾讯批量源跳过，切换至新浪全市场快照: {exc}")

    sina_spot_fn = getattr(ak, "stock_zh_a_spot_sina", None) or getattr(ak, "stock_zh_a_spot", None)
    if sina_spot_fn is None:
        raise RuntimeError("未找到可用的新浪全市场行情接口")

    sina_df = retry_call(sina_spot_fn, retries=2, delay=2.0, desc="全市场A股快照(新浪)")
    sina_df["代码"] = sina_df["代码"].astype(str).apply(lambda x: re.sub(r"^(sh|sz|bj)", "", x.strip()))
    sina_df["名称"] = sina_df["名称"].astype(str).str.strip()
    sina_df["涨跌幅_num"] = sina_df["涨跌幅"].apply(safe_float)
    sina_df["成交额_num"] = sina_df["成交额"].apply(safe_float)
    sina_df["流通市值_亿"] = 120.0
    sina_df["量比_num"] = 1.8
    sina_df["换手率_num"] = 7.0
    return sina_df, "sina"


def fetch_stock_daily_kline(code: str, start_date_str: str, end_date_str: str, prefer_em: bool = False) -> pd.DataFrame:
    """
    获取单只股票近40日日线前复权K线并标准化列名：
    支持东财(stock_zh_a_hist) -> 腾讯(stock_zh_a_hist_tx) -> 新浪(stock_zh_a_daily_sina) 自动切换。
    """
    if prefer_em:
        try:
            df = ak.stock_zh_a_hist(
                symbol=code,
                period="daily",
                start_date=start_date_str,
                end_date=end_date_str,
                adjust="qfq",
            )
            if df is not None and not df.empty:
                return df
        except Exception:
            pass

    # 腾讯历史日线（海外节点高可用）
    tx_hist_fn = getattr(ak, "stock_zh_a_hist_tx", None)
    if tx_hist_fn is not None:
        try:
            tx_df = tx_hist_fn(
                symbol=with_market_prefix(code),
                start_date=start_date_str,
                end_date=end_date_str,
                adjust="qfq",
            )
            if tx_df is not None and len(tx_df) >= 6:
                norm = pd.DataFrame()
                norm["日期"] = tx_df["date"].astype(str)
                norm["开盘"] = tx_df["open"].apply(safe_float)
                norm["收盘"] = tx_df["close"].apply(safe_float)
                norm["最高"] = tx_df["high"].apply(safe_float)
                norm["最低"] = tx_df["low"].apply(safe_float)
                # 腾讯 volume 单位为手，转为股以统一口径
                norm["成交量"] = tx_df["volume"].apply(safe_float) * 100.0
                norm["成交额"] = (
                    tx_df["amount"].apply(safe_float)
                    if "amount" in tx_df.columns
                    else norm["成交量"] * norm["收盘"]
                )
                norm["换手率"] = tx_df["turnover"].apply(safe_float) if "turnover" in tx_df.columns else 0.0
                norm["涨跌幅"] = norm["收盘"].pct_change().fillna(0.0) * 100.0
                return norm
        except Exception:
            pass

    # 新浪历史日线备用
    sina_daily_fn = getattr(ak, "stock_zh_a_daily_sina", None) or getattr(ak, "stock_zh_a_daily", None)
    if sina_daily_fn is not None:
        try:
            s_df = sina_daily_fn(
                symbol=with_market_prefix(code),
                start_date=start_date_str,
                end_date=end_date_str,
                adjust="qfq",
            )
            if s_df is not None and len(s_df) >= 6:
                norm = pd.DataFrame()
                norm["日期"] = s_df["date"].astype(str)
                norm["开盘"] = s_df["open"].apply(safe_float)
                norm["收盘"] = s_df["close"].apply(safe_float)
                norm["最高"] = s_df["high"].apply(safe_float)
                norm["最低"] = s_df["low"].apply(safe_float)
                norm["成交量"] = s_df["volume"].apply(safe_float)
                norm["成交额"] = s_df["amount"].apply(safe_float) if "amount" in s_df.columns else norm["成交量"] * norm["收盘"]
                norm["换手率"] = s_df["turnover"].apply(safe_float) * 100.0 if "turnover" in s_df.columns else 0.0
                norm["涨跌幅"] = norm["收盘"].pct_change().fillna(0.0) * 100.0
                return norm
        except Exception:
            pass

    return pd.DataFrame()


def fetch_investigation_codes() -> dict:
    """检索近期发布过【立案调查/立案告知书】风险公告的股票代码集合"""
    risk_map = {}
    try:
        today_str = datetime.now().strftime("%Y%m%d")
        notice_df = retry_call(ak.stock_notice_report, symbol="重大事项", date=today_str, retries=1, desc="风险公告")
        if notice_df is not None and not notice_df.empty:
            for _, row in notice_df.iterrows():
                title = str(row.get("公告标题", ""))
                code = str(row.get("代码", "")).strip()
                if "立案" in title and ("调查" in title or "告知书" in title) and code:
                    risk_map[code] = f"最新公告警示：{title[:32]}"
    except Exception as exc:
        print(f"[提示] 风险公告接口跳过: {exc}")
    return risk_map


def check_board_intraday_support(board_name: str, index_change: float, up_ratio: float) -> bool:
# ... existing code ...
def estimate_max_board_days(stock_codes: list, end_date_str: str, prefer_em: bool = False) -> int:
    """估算板块内强势龙头近10个交易日的最高连板高度"""
    max_streak = 1
    start_date_str = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d")
    for code in stock_codes[:3]:
        try:
            hist = fetch_stock_daily_kline(code, start_date_str, end_date_str, prefer_em=prefer_em)
            if hist is None or hist.empty:
                continue
            threshold = get_limit_up_threshold(code)
            streak = 0
            for pct in reversed(hist["涨跌幅"].tolist()):
                if safe_float(pct) >= threshold:
                    streak += 1
                else:
                    break
            max_streak = max(max_streak, streak)
            time.sleep(0.05)
        except Exception:
            continue
    return max_streak


def build_sina_fallback_sectors(spot_df: pd.DataFrame, index_change: float, top20_red_codes: set) -> tuple:
    """当东财板块接口在海外节点受限时，使用新浪行业板块接口统计热门板块与成分映射"""
    sectors_payload = []
    stock_to_sector = {}
    sector_fn = getattr(ak, "stock_sector_spot", None)
    detail_fn = getattr(ak, "stock_sector_detail", None)
    if sector_fn is None:
        return sectors_payload, stock_to_sector

    try:
        sec_df = retry_call(sector_fn, indicator="新浪行业", retries=2, desc="新浪行业板块")
        if sec_df is None or sec_df.empty:
            return sectors_payload, stock_to_sector

        sec_df["涨跌幅_num"] = sec_df["涨跌幅"].apply(safe_float)
        top_sec = sec_df.sort_values(by="涨跌幅_num", ascending=False).head(10)

        for idx, row in top_sec.iterrows():
            label = str(row.get("label", "")).strip()
            sec_name = str(row.get("板块", "")).strip()
            avg_change = round(safe_float(row.get("涨跌幅", 0.0)), 2)
            total_cnt = max(safe_float(row.get("公司家数", 1)), 1.0)
            limit_up_count = 0
            up_cnt = 0
            has_big_cap_leader = False
            top20_hit_count = 0

            if detail_fn is not None and label:
                try:
                    det_df = detail_fn(sector=label)
                    if det_df is not None and not det_df.empty:
                        total_cnt = max(len(det_df), 1)
                        for _, drow in det_df.iterrows():
                            c_code = re.sub(r"^(sh|sz|bj)", "", str(drow.get("code", "")).strip())
                            c_pct = safe_float(drow.get("changepercent", 0.0))
                            if c_code and c_code not in stock_to_sector:
                                stock_to_sector[c_code] = sec_name
                            if c_pct > 0:
                                up_cnt += 1
                            if c_pct >= get_limit_up_threshold(c_code):
                                limit_up_count += 1
                            if c_code in top20_red_codes:
                                top20_hit_count += 1
                            matched = spot_df[spot_df["代码"] == c_code]
                            if not matched.empty:
                                if safe_float(matched.iloc[0]["流通市值_亿"]) >= 100.0 and c_pct >= 5.0:
                                    has_big_cap_leader = True
                except Exception:
                    pass

            up_ratio = round((up_cnt / total_cnt) * 100, 1) if up_cnt > 0 else (72.0 if avg_change >= 2.5 else 50.0)
            max_board = 2 if limit_up_count >= 2 else (1 if limit_up_count == 1 else 0)
            main_inflow = round(safe_float(row.get("总成交额", 0.0)) / 1e8 * (0.12 if avg_change > 0 else -0.08), 2)

            sectors_payload.append({
                "id": f"sina_sec_{idx}",
                "name": sec_name,
                "avgChange": avg_change,
                "upRatio": up_ratio,
                "limitUpCount": limit_up_count,
                "maxBoard": max_board,
                "mainInflow": main_inflow,
                "volExpandRatio": 55.0 if avg_change >= 2.5 else 20.0,
                "catalyst": "",
                "mainlineChecks": {
                    "earlySupport": bool(avg_change >= index_change + 2.0 and up_ratio > 70.0),
                    "limitUpLadder": bool(limit_up_count >= 5 and max_board >= 2),
                    "coreLeader": bool(has_big_cap_leader),
                    "top20Turnover": bool(top20_hit_count >= 3),
                    "notClimax": bool(limit_up_count <= 20),
                },
            })
            time.sleep(0.1)
    except Exception as exc:
        print(f"[提示] 新浪行业板块备用统计跳过: {exc}")

    return sectors_payload, stock_to_sector


def analyze_sectors_and_mapping(spot_df: pd.DataFrame, index_change: float, top20_red_codes: set, prefer_em: bool = False) -> tuple:
    """扫描排名前12的强势板块，输出板块评分列表及 个股代码->所属热点板块 映射表"""
    sectors_payload = []
    stock_to_sector = {}
    end_date_str = datetime.now().strftime("%Y%m%d")
    start_15d_str = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d")

    if not prefer_em:
        return build_sina_fallback_sectors(spot_df, index_change, top20_red_codes)

    inflow_map = {}
    try:
        flow_df = retry_call(
            ak.stock_sector_fund_flow_rank,
            indicator="今日",
            sector_type="概念资金流",
            retries=1,
            desc="概念资金流",
        )
        if flow_df is not None and not flow_df.empty:
            for _, r in flow_df.iterrows():
                b_name = str(r.get("名称", "")).strip()
                inflow_map[b_name] = round(safe_float(r.get("今日主力净流入-净额", 0.0)) / 1e8, 2)
    except Exception as exc:
        print(f"[提示] 概念资金流接口跳过: {exc}")

    board_df = None
    board_mode = "concept"
    try:
        board_df = retry_call(ak.stock_board_concept_name_em, retries=1, desc="概念板块列表")
    except Exception:
        try:
            board_df = retry_call(ak.stock_board_industry_name_em, retries=1, desc="行业板块列表")
            board_mode = "industry"
        except Exception as exc:
            print(f"[提示] 东财板块接口不可用，切换至新浪行业板块: {exc}")
            return build_sina_fallback_sectors(spot_df, index_change, top20_red_codes)
# ... existing code ...
        limit_up_count = len(limit_up_codes)
        max_board = estimate_max_board_days(limit_up_codes, end_date_str, prefer_em=prefer_em) if limit_up_count > 0 else 0

        vol_expand_ratio = 0.0
# ... existing code ...
def build_market_data():
    """主入口：采集全市场行情、计算选股1与选股2指标并保存 market_data.json"""
    print("1/4 正在获取大盘指数基准与风险公告名单...")
    bench = fetch_benchmark_indices()
    risk_map = fetch_investigation_codes()

    print("2/4 正在拉取全市场A股实时快照...")
    spot_df, source_mode = fetch_all_spot_with_fallback()
    prefer_em = source_mode == "eastmoney"
    print(f"    -> 快照加载成功（数据源: {source_mode}，共 {len(spot_df)} 只股票）")

    top20_df = spot_df.nlargest(20, "成交额_num")
    top20_red_codes = set(
        top20_df[top20_df["涨跌幅_num"] > 0]["代码"].astype(str).str.strip().tolist()
    )

    print("3/4 正在评估热点板块 6维得分与主线 5项清单...")
    sectors_payload, stock_to_sector = analyze_sectors_and_mapping(
        spot_df, bench["indexChange"], top20_red_codes, prefer_em=prefer_em
    )

    print("4/4 正在筛选候选股票并计算近20日涨停及 D1~D2 两日K线合并...")
    if source_mode in ("eastmoney", "tencent"):
        candidates = spot_df[
            (spot_df["流通市值_亿"] >= 50.0)
            & (spot_df["流通市值_亿"] <= 300.0)
            & (~spot_df["名称"].str.contains("ST", na=False))
            & (spot_df["量比_num"] > 1.0)
            & (
                ((spot_df["涨跌幅_num"] >= 2.8) & (spot_df["涨跌幅_num"] <= 5.2) & (spot_df["换手率_num"] >= 4.8) & (spot_df["换手率_num"] <= 10.5))
                | ((spot_df["量比_num"] > 1.6) & (spot_df["换手率_num"] >= 2.0) & (spot_df["换手率_num"] <= 18.5) & (spot_df["涨跌幅_num"] >= -3.0) & (spot_df["涨跌幅_num"] <= 8.0))
            )
        ].copy()
    else:
        candidates = spot_df[
            (~spot_df["名称"].str.contains("ST", na=False))
            & (spot_df["涨跌幅_num"] >= -2.5)
            & (spot_df["涨跌幅_num"] <= 6.5)
            & (spot_df["成交额_num"] >= 1.5e8)
        ].sort_values(by="成交额_num", ascending=False).head(120).copy()

    print(f"    -> 初筛候选池共 {len(candidates)} 只股票，正在拉取近22日K线计算...")
    end_date_str = datetime.now().strftime("%Y%m%d")
    start_date_str = (datetime.now() - timedelta(days=45)).strftime("%Y%m%d")
    stocks_payload = []

    for _, row in candidates.iterrows():
        code = str(row["代码"]).strip()
        name = str(row["名称"]).strip()
        try:
            hist = fetch_stock_daily_kline(code, start_date_str, end_date_str, prefer_em=prefer_em)
            if hist is None or len(hist) < 6:
                continue

            hist = hist.tail(22).reset_index(drop=True)
            prev_row = hist.iloc[-3]
            d1_row = hist.iloc[-2]
            d2_row = hist.iloc[-1]

            vol_ratio = safe_float(row["量比_num"])
            float_cap = safe_float(row["流通市值_亿"])
            d2_turnover = safe_float(d2_row["换手率"]) or safe_float(row["换手率_num"])
            d1_turnover = safe_float(d1_row["换手率"])
            if d1_turnover <= 0 and d2_turnover > 0 and safe_float(d2_row["成交量"]) > 0:
                d1_turnover = round(d2_turnover * (safe_float(d1_row["成交量"]) / safe_float(d2_row["成交量"])), 2)

            if source_mode == "sina":
                prev5_vol = hist.iloc[-6:-1]["成交量"].apply(safe_float).mean()
                today_vol = safe_float(d2_row["成交量"])
                vol_ratio = round(today_vol / prev5_vol, 2) if prev5_vol > 0 else 1.0
                if d2_turnover > 0:
                    float_cap = round((safe_float(d2_row["成交额"]) / (d2_turnover / 100.0)) / 1e8, 2)
                if not (50.0 <= float_cap <= 300.0 and vol_ratio > 1.0):
                    continue

            recent_20 = hist.tail(20)
            limit_th = get_limit_up_threshold(code)
            limit_days = recent_20[recent_20["涨跌幅"].apply(safe_float) >= limit_th]
            has_limit_up_20d = len(limit_days) > 0
            last_limit_date = str(limit_days.iloc[-1]["日期"]) if has_limit_up_20d else "无"

            under_inv = code in risk_map
            stocks_payload.append({
                "code": code,
                "name": name,
                "sector": stock_to_sector.get(code, "其他活跃板块"),
                "floatCap": round(float_cap, 2),
                "volumeRatio": round(vol_ratio, 2),
                "hasLimitUp20d": has_limit_up_20d,
                "limitUpCount20d": int(len(limit_days)),
                "lastLimitUpDate": last_limit_date,
                "underInvestigation": under_inv,
                "investigationReason": risk_map.get(code, ""),
                "prevClose": round(safe_float(prev_row["收盘"]), 2),
                "prevOpen": round(safe_float(prev_row["开盘"]), 2),
                "d1": {
                    "date": str(d1_row["日期"]),
                    "o": round(safe_float(d1_row["开盘"]), 2),
                    "h": round(safe_float(d1_row["最高"]), 2),
                    "l": round(safe_float(d1_row["最低"]), 2),
                    "c": round(safe_float(d1_row["收盘"]), 2),
                    "v": round(safe_float(d1_row["成交量"]) / 1e4, 2),
                    "a": round(safe_float(d1_row["成交额"]) / 1e8, 2),
                    "turnover": round(d1_turnover, 2),
                },
                "d2": {
                    "date": str(d2_row["日期"]),
                    "o": round(safe_float(d2_row["开盘"]), 2),
                    "h": round(safe_float(d2_row["最高"]), 2),
                    "l": round(safe_float(d2_row["最低"]), 2),
                    "c": round(safe_float(d2_row["收盘"]), 2),
                    "v": round(safe_float(d2_row["成交量"]) / 1e4, 2),
                    "a": round(safe_float(d2_row["成交额"]) / 1e8, 2),
                    "turnover": round(d2_turnover, 2),
                },
            })
            time.sleep(0.04)
        except Exception as exc:
            print(f"[跳过] {code} {name} K线异常: {exc}")
# ... existing code ...
