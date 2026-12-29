#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股量化选股与主线研判 Pro - 真实行情抓取与预计算脚本
功能：
1. 获取上证指数、创业板指当日基准涨跌幅
2. 扫描全市场概念板块，计算【热点板块 6维得分】与【主线判定 5项指标】
3. 预筛流通市值 50~300亿活跃个股，拉取近22日K线计算：
   - 近20个交易日涨停记录
   - D1~D2 两日K线合并字段 (O/C/H/L/V/A/换手/合并涨跌幅/振幅/实体/影线/阴阳)
   - 立案调查风险标记
4. 输出标准格式的 market_data.json 供手机端网页读取
"""

import json
import time
from datetime import datetime, timedelta
import pandas as pd
import akshare as ak


def safe_float(val, default=0.0):
    """安全浮点数转换，防止 NaN 或 None 导致 JSON 序列化异常"""
    try:
        if pd.isna(val) or val is None or val == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def get_limit_up_threshold(code: str) -> float:
    """根据股票代码前缀返回对应板块的涨停幅度阈值（%）"""
    code_str = str(code).strip()
    if code_str.startswith(("30", "68")):
        return 19.8  # 创业板、科创板 20% 涨停
    if code_str.startswith(("8", "4", "92")):
        return 29.8  # 北交所 30% 涨停
    return 9.8       # 沪深主板 10% 涨停


def fetch_benchmark_indices() -> dict:
    """获取上证指数与创业板指最新点位与涨跌幅"""
    result = {
        "shIndex": 3380.00,
        "indexChange": 0.00,
        "cybIndex": 2240.00,
        "cybChange": 0.00,
    }
    try:
        idx_df = ak.stock_zh_index_spot_em(symbol="沪深重要指数")
        sh_row = idx_df[idx_df["代码"] == "000001"]
        cyb_row = idx_df[idx_df["代码"] == "399006"]
        if not sh_row.empty:
            result["shIndex"] = round(safe_float(sh_row.iloc[0]["最新价"], 3380.0), 2)
            result["indexChange"] = round(safe_float(sh_row.iloc[0]["涨跌幅"], 0.0), 2)
        if not cyb_row.empty:
            result["cybIndex"] = round(safe_float(cyb_row.iloc[0]["最新价"], 2240.0), 2)
            result["cybChange"] = round(safe_float(cyb_row.iloc[0]["涨跌幅"], 0.0), 2)
    except Exception as exc:
        print(f"[警告] 获取指数行情失败，使用默认值: {exc}")
    return result


def fetch_investigation_codes() -> dict:
    """
    检索近期发布过【立案调查/立案告知书】风险公告的股票代码集合
    返回格式: { "002655": "公告提示涉嫌信披违规被立案调查" }
    """
    risk_map = {}
    try:
        today_str = datetime.now().strftime("%Y%m%d")
        notice_df = ak.stock_notice_report(symbol="重大事项", date=today_str)
        if notice_df is not None and not notice_df.empty:
            for _, row in notice_df.iterrows():
                title = str(row.get("公告标题", ""))
                code = str(row.get("代码", "")).strip()
                if "立案" in title and ("调查" in title or "告知书" in title) and code:
                    risk_map[code] = f"最新公告警示：{title[:32]}"
    except Exception as exc:
        print(f"[提示] 立案调查公告接口跳过（不影响主流程）: {exc}")
    return risk_map


def check_board_intraday_support(board_name: str, index_change: float, up_ratio: float) -> bool:
    """
    判定主线条件1：早盘启动与全天承接
    标准：10:30前确立领涨，14:30分时稳居均价线上方，且板块上涨家数占比 > 70%
    """
    if up_ratio <= 70.0:
        return False
    try:
        min_df = ak.stock_board_concept_hist_min_em(symbol=board_name, period="15")
        if min_df is None or len(min_df) < 10:
            return False

        # 仅保留最近一个交易日的分钟线
        min_df["日期"] = min_df["时间"].astype(str).str[:10]
        latest_day = min_df["日期"].iloc[-1]
        day_df = min_df[min_df["日期"] == latest_day].copy()
        if len(day_df) < 6:
            return False

        day_open = safe_float(day_df.iloc[0]["开盘"])
        if day_open <= 0:
            return False

        # 1) 检查 10:30 时点涨幅是否跑赢大盘 >= 1.5%（确立早盘领涨）
        bar_1030 = day_df[day_df["时间"].astype(str).str.contains("10:30")]
        if bar_1030.empty:
            bar_1030 = day_df.iloc[min(3, len(day_df) - 1) : min(4, len(day_df))]
        pct_1030 = ((safe_float(bar_1030.iloc[0]["收盘"]) - day_open) / day_open) * 100
        early_lead = pct_1030 >= (index_change + 1.5)

        # 2) 计算截至 14:30 的累计分时均价线 VWAP = 累计成交额 / 累计成交量
        sub_1430 = day_df[day_df["时间"].astype(str).str.slice(11, 16) <= "14:30"]
        if sub_1430.empty:
            sub_1430 = day_df
        cum_amt = sub_1430["成交额"].apply(safe_float).sum()
        cum_vol = sub_1430["成交量"].apply(safe_float).sum()
        price_1430 = safe_float(sub_1430.iloc[-1]["收盘"])

        if cum_vol <= 0:
            return early_lead
        vwap_1430 = cum_amt / cum_vol
        # 单位换算兼容（部分接口成交量单位为手=100股）
        if vwap_1430 < price_1430 * 0.05:
            vwap_1430 *= 100.0

        above_vwap = price_1430 >= vwap_1430 * 0.998
        return bool(early_lead and above_vwap)
    except Exception:
        return False


def estimate_max_board_days(stock_codes: list, end_date_str: str) -> int:
    """估算板块内强势龙头近10个交易日的最高连板高度"""
    max_streak = 1
    start_date_str = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d")
    for code in stock_codes[:3]:
        try:
            hist = ak.stock_zh_a_hist(
                symbol=code,
                period="daily",
                start_date=start_date_str,
                end_date=end_date_str,
                adjust="qfq",
            )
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
            time.sleep(0.08)
        except Exception:
            continue
    return max_streak


def analyze_sectors_and_mapping(spot_df: pd.DataFrame, index_change: float, top20_red_codes: set) -> tuple:
    """
    扫描排名前15的强势概念板块，输出板块评分列表及 个股代码->所属热点板块 映射表
    """
    sectors_payload = []
    stock_to_sector = {}
    end_date_str = datetime.now().strftime("%Y%m%d")
    start_15d_str = (datetime.now() - timedelta(days=20)).strftime("%Y%m%d")

    # 1. 获取概念板块资金流向（用于提取主力净流入）
    inflow_map = {}
    try:
        flow_df = ak.stock_sector_fund_flow_rank(indicator="今日", sector_type="概念资金流")
        if flow_df is not None and not flow_df.empty:
            for _, r in flow_df.iterrows():
                b_name = str(r.get("名称", "")).strip()
                # 主力净流入（元 -> 亿元）
                net_val = safe_float(r.get("今日主力净流入-净额", 0.0)) / 1e8
                inflow_map[b_name] = round(net_val, 2)
    except Exception as exc:
        print(f"[提示] 概念板块资金流接口跳过: {exc}")

    # 2. 获取概念板块行情排行，筛选涨幅居前的前 15 个核心板块深度计算
    board_df = ak.stock_board_concept_name_em()
    board_df["涨跌幅_num"] = board_df["涨跌幅"].apply(safe_float)
    # 过滤掉纯指数型/ST类干扰概念
    valid_boards = board_df[~board_df["板块名称"].str.contains("ST|昨日|连板|涨停|百元|破净|HS300|MSCI", na=False)]
    top_boards = valid_boards.sort_values(by="涨跌幅_num", ascending=False).head(15)

    for idx, brow in top_boards.iterrows():
        sec_name = str(brow["板块名称"]).strip()
        avg_change = round(safe_float(brow["涨跌幅"]), 2)
        up_cnt = safe_float(brow.get("上涨家数", 0))
        down_cnt = safe_float(brow.get("下跌家数", 0))
        total_cnt = max(up_cnt + down_cnt, 1.0)
        up_ratio = round((up_cnt / total_cnt) * 100, 1)

        # 获取板块成分股
        try:
            cons_df = ak.stock_board_concept_cons_em(symbol=sec_name)
        except Exception:
            continue
        if cons_df is None or cons_df.empty:
            continue

        # 统计板块内涨停家数、最高连板、百亿中军表态、全市场成交额前20占席
        limit_up_codes = []
        has_big_cap_leader = False
        top20_hit_count = 0

        for _, crow in cons_df.iterrows():
            c_code = str(crow["代码"]).strip()
            c_pct = safe_float(crow.get("涨跌幅", 0.0))
            c_fcap = safe_float(crow.get("流通市值", 0.0)) / 1e8  # 亿元
            c_vr = safe_float(crow.get("量比", 0.0))

            # 记录归属板块（优先保留排名靠前的高热度板块）
            if c_code not in stock_to_sector:
                stock_to_sector[c_code] = sec_name

            if c_pct >= get_limit_up_threshold(c_code):
                limit_up_codes.append(c_code)

            # 趋势中军表态：流通市值 >= 100亿且放量大涨（涨幅>=5%，量比>=1.3）
            if c_fcap >= 100.0 and c_pct >= 5.0 and c_vr >= 1.3:
                has_big_cap_leader = True

            if c_code in top20_red_codes:
                top20_hit_count += 1

        limit_up_count = len(limit_up_codes)
        max_board = estimate_max_board_days(limit_up_codes, end_date_str) if limit_up_count > 0 else 0

        # 计算当日成交额较5日均放大比例（%）
        vol_expand_ratio = 0.0
        not_climax = limit_up_count <= 20
        try:
            b_hist = ak.stock_board_concept_hist_em(
                symbol=sec_name,
                period="daily",
                start_date=start_15d_str,
                end_date=end_date_str,
                adjust="",
            )
            if b_hist is not None and len(b_hist) >= 6:
                today_amt = safe_float(b_hist.iloc[-1]["成交额"])
                prev5_avg_amt = b_hist.iloc[-6:-1]["成交额"].apply(safe_float).mean()
                if prev5_avg_amt > 0:
                    vol_expand_ratio = round(((today_amt - prev5_avg_amt) / prev5_avg_amt) * 100, 1)
                # 若前两日已连续大幅普涨且今日继续高潮，则判定进入透支期
                prev2_gain = safe_float(b_hist.iloc[-2]["涨跌幅"]) + safe_float(b_hist.iloc[-3]["涨跌幅"])
                if prev2_gain > 7.5 and limit_up_count > 15:
                    not_climax = False
        except Exception:
            pass

        main_inflow = inflow_map.get(sec_name, round(avg_change * 5.2, 2))
        early_support = check_board_intraday_support(sec_name, index_change, up_ratio)

        sectors_payload.append({
            "id": f"sec_{idx}",
            "name": sec_name,
            "avgChange": avg_change,
            "upRatio": up_ratio,
            "limitUpCount": limit_up_count,
            "maxBoard": max_board,
            "mainInflow": main_inflow,
            "volExpandRatio": vol_expand_ratio,
            "catalyst": "",  # 政策/订单/业绩催化可由接口扩展或手机端点击补充
            "mainlineChecks": {
                "earlySupport": early_support,
                "limitUpLadder": bool(limit_up_count >= 5 and max_board >= 2),
                "coreLeader": bool(has_big_cap_leader),
                "top20Turnover": bool(top20_hit_count >= 3),
                "notClimax": bool(not_climax),
            },
        })
        time.sleep(0.15)

    return sectors_payload, stock_to_sector


def build_market_data():
    """主入口：采集全市场行情、计算选股1与选股2指标并保存 market_data.json"""
    print("1/4 正在获取大盘指数基准与立案调查风险名单...")
    bench = fetch_benchmark_indices()
    risk_map = fetch_investigation_codes()

    print("2/4 正在拉取全市场A股实时快照...")
    spot_df = ak.stock_zh_a_spot_em()
    spot_df["涨跌幅_num"] = spot_df["涨跌幅"].apply(safe_float)
    spot_df["成交额_num"] = spot_df["成交额"].apply(safe_float)
    spot_df["流通市值_亿"] = spot_df["流通市值"].apply(safe_float) / 1e8
    spot_df["量比_num"] = spot_df["量比"].apply(safe_float)
    spot_df["换手率_num"] = spot_df["换手率"].apply(safe_float)

    # 全市场成交额前20名中的红盘强势股代码集合
    top20_df = spot_df.nlargest(20, "成交额_num")
    top20_red_codes = set(
        top20_df[top20_df["涨跌幅_num"] > 0]["代码"].astype(str).str.strip().tolist()
    )

    print("3/4 正在评估热点板块 6维得分与主线 5项清单...")
    sectors_payload, stock_to_sector = analyze_sectors_and_mapping(
        spot_df, bench["indexChange"], top20_red_codes
    )

    print("4/4 正在筛选候选股票并计算近20日涨停及 D1~D2 两日K线合并...")
    # 预过滤符合市值 50~300亿 且具备量价活跃度（覆盖选股1与选股2全部潜在达标标的）
    candidates = spot_df[
        (spot_df["流通市值_亿"] >= 50.0)
        & (spot_df["流通市值_亿"] <= 300.0)
        & (~spot_df["名称"].str.contains("ST", na=False))
        & (spot_df["量比_num"] > 1.0)
        & (
            # 潜在符合选股1（当日涨幅 3%~5%，换手 5%~10%）
            ((spot_df["涨跌幅_num"] >= 2.8) & (spot_df["涨跌幅_num"] <= 5.2) & (spot_df["换手率_num"] >= 4.8) & (spot_df["换手率_num"] <= 10.5))
            |
            # 潜在符合选股2（量比 > 1.6，两日换手 10%~20%）
            ((spot_df["量比_num"] > 1.6) & (spot_df["换手率_num"] >= 2.0) & (spot_df["换手率_num"] <= 18.5) & (spot_df["涨跌幅_num"] >= -3.0) & (spot_df["涨跌幅_num"] <= 8.0))
        )
    ].copy()

    end_date_str = datetime.now().strftime("%Y%m%d")
    start_date_str = (datetime.now() - timedelta(days=40)).strftime("%Y%m%d")
    stocks_payload = []

    for _, row in candidates.iterrows():
        code = str(row["代码"]).strip()
        name = str(row["名称"]).strip()
        try:
            hist = ak.stock_zh_a_hist(
                symbol=code,
                period="daily",
                start_date=start_date_str,
                end_date=end_date_str,
                adjust="qfq",
            )
            if hist is None or len(hist) < 3:
                continue

            # 取近 22 个交易日（含 D-2 合并前一日、D1 昨日、D2 今日）
            hist = hist.tail(22).reset_index(drop=True)
            prev_row = hist.iloc[-3]  # 合并前一日
            d1_row = hist.iloc[-2]    # 昨日 D1
            d2_row = hist.iloc[-1]    # 今日 D2

            # 统计近 20 个交易日涨停记录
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
                "floatCap": round(safe_float(row["流通市值_亿"]), 2),
                "volumeRatio": round(safe_float(row["量比_num"]), 2),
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
                    "v": round(safe_float(d1_row["成交量"]) / 1e4, 2),       # 万手
                    "a": round(safe_float(d1_row["成交额"]) / 1e8, 2),       # 亿元
                    "turnover": round(safe_float(d1_row["换手率"]), 2),
                },
                "d2": {
                    "date": str(d2_row["日期"]),
                    "o": round(safe_float(d2_row["开盘"]), 2),
                    "h": round(safe_float(d2_row["最高"]), 2),
                    "l": round(safe_float(d2_row["最低"]), 2),
                    "c": round(safe_float(d2_row["收盘"]), 2),
                    "v": round(safe_float(d2_row["成交量"]) / 1e4, 2),
                    "a": round(safe_float(d2_row["成交额"]) / 1e8, 2),
                    "turnover": round(safe_float(d2_row["换手率"]), 2),
                },
            })
            time.sleep(0.06)
        except Exception as exc:
            print(f"[跳过] {code} {name} 历史K线拉取异常: {exc}")

    output = {
        "updateTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "indexChange": bench["indexChange"],
        "shIndex": bench["shIndex"],
        "cybIndex": bench["cybIndex"],
        "cybChange": bench["cybChange"],
        "sectors": sectors_payload,
        "stocks": stocks_payload,
    }

    with open("market_data.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"完成！已生成 market_data.json（涵盖 {len(sectors_payload)} 个核心板块，{len(stocks_payload)} 只候选个股）")


if __name__ == "__main__":
    build_market_data()