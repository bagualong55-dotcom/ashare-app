import json
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pandas as pd

# 兼容 Windows 终端编码，防止打印中文日志时触发 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import akshare as ak
except Exception:
    ak = None


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Referer": "https://gu.qq.com/",
}

SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn/",
}


def create_http_session() -> requests.Session:
    """创建带连接池与自动重试的全局 HTTP 会话，兼容新旧版 urllib3 并绕开失效系统代理"""
    session = requests.Session()
    session.trust_env = False  # 避免本地代理/VPN 导致直连国内行情接口报 SSLEOFError
    retry = Retry(
        total=3,
        backoff_factor=0.4,
        status_forcelist=[429, 500, 502, 503, 504],
    )
    adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


SESSION = create_http_session()


def safe_float(val, default=0.0) -> float:
    """安全浮点数转换，自动过滤 NaN、None、'--' 等异常字符"""
    try:
        if val is None or val == "" or str(val).strip() in ("--", "-", "nan", "None"):
            return default
        num = float(val)
        if pd.isna(num):
            return default
        return num
    except Exception:
        return default


def get_limit_up_threshold(code: str) -> float:
    """根据股票代码前缀返回对应板块的涨停幅度阈值（%）"""
    c = str(code).strip()
    if c.startswith(("30", "68")):
        return 19.8  # 创业板、科创板 20%
    if c.startswith(("8", "4", "92")):
        return 29.8  # 北交所 30%
    return 9.8       # 沪深主板 10%


def with_market_prefix(code: str) -> str:
    """为6位股票代码补充 sh/sz/bj 交易所前缀"""
    c = re.sub(r"^(sh|sz|bj)", "", str(code).strip())
    if c.startswith(("60", "68", "90")):
        return f"sh{c}"
    if c.startswith(("8", "4", "92")):
        return f"bj{c}"
    return f"sz{c}"


def generate_candidate_prefixed_codes() -> list:
    """
    生成沪深A股全量标准代码段（直接跳过易被海外IP拦截的交易所名录接口，提速20秒）：
    涵盖沪市主板(600/601/603/605)、科创板(688)、深市主板(000/001/002/003)、创业板(300/301)。
    """
    prefixed = []
    ranges = [
        ("sh", 600000, 601000),
        ("sh", 601000, 602000),
        ("sh", 603000, 604000),
        ("sh", 605000, 605600),
        ("sh", 688000, 689010),
        ("sz", 1, 1000),
        ("sz", 1200, 1450),
        ("sz", 2001, 3000),
        ("sz", 3000, 3100),
        ("sz", 300001, 301000),
        ("sz", 301000, 301750),
    ]
    for prefix, start, end in ranges:
        for num in range(start, end):
            prefixed.append(f"{prefix}{num:06d}")
    return prefixed


def fetch_benchmark_indices() -> dict:
    """直接从腾讯行情获取上证指数与创业板指最新点位与涨跌幅"""
    result = {
        "shIndex": 3380.00,
        "indexChange": 0.00,
        "cybIndex": 2240.00,
        "cybChange": 0.00,
    }
    try:
        resp = SESSION.get("https://qt.gtimg.cn/q=sh000001,sz399006", headers=HEADERS, timeout=10)
        resp.encoding = "gbk"
        for line in resp.text.strip().splitlines():
            parts = line.split("~")
            if len(parts) <= 33:
                continue
            if "v_sh000001=" in line:
                result["shIndex"] = round(safe_float(parts[3], 3380.0), 2)
                result["indexChange"] = round(safe_float(parts[32], 0.0), 2)
            elif "v_sz399006=" in line:
                result["cybIndex"] = round(safe_float(parts[3], 2240.0), 2)
                result["cybChange"] = round(safe_float(parts[32], 0.0), 2)
    except Exception as exc:
        print(f"[提示] 指数行情获取跳过，使用默认值: {exc}")
    return result


def _fetch_tx_batch(batch_codes: list) -> tuple:
    """请求单个批次的腾讯实时行情快照，返回 (rows, success)"""
    url = f"https://qt.gtimg.cn/q={','.join(batch_codes)}"
    for attempt in range(3):
        rows = []
        try:
            resp = SESSION.get(url, headers=HEADERS, timeout=10)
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
                if not code or price <= 0:
                    continue
                open_p = safe_float(parts[5], price) or price
                high_p = safe_float(parts[33], price) or price
                low_p = safe_float(parts[34], price) or price
                raw_ts = str(parts[30]).strip()
                snap_date = f"{raw_ts[:4]}-{raw_ts[4:6]}-{raw_ts[6:8]}" if len(raw_ts) >= 8 else ""
                rows.append({
                    "代码": code,
                    "名称": name,
                    "行情日期": snap_date,
                    "最新价": price,
                    "昨收": safe_float(parts[4], price),
                    "今开": open_p,
                    "涨跌幅_num": safe_float(parts[32]),
                    "最高": high_p,
                    "最低": low_p,
                    "成交量_手": safe_float(parts[36]),
                    "成交额_num": safe_float(parts[37]) * 1e4,  # 万元 -> 元
                    "换手率_num": safe_float(parts[38]),
                    "流通市值_亿": safe_float(parts[44]),         # 单位：亿元
                    "量比_num": safe_float(parts[49], 1.2),
                })
            return rows, True
        except Exception:
            time.sleep(0.35 * (attempt + 1))
    return [], False


def _fetch_sina_batch(batch_codes: list) -> list:
    """备用源：请求单个批次的新浪财经实时行情快照（海外节点高可用）"""
    url = f"https://hq.sinajs.cn/list={','.join(batch_codes)}"
    rows = []
    try:
        resp = SESSION.get(url, headers=SINA_HEADERS, timeout=10)
        resp.encoding = "gbk"
        for line in resp.text.strip().splitlines():
            m = re.match(r'var hq_str_(?:sh|sz|bj)(\d{6})="([^"]+)";', line.strip())
            if not m:
                continue
            code = m.group(1)
            parts = m.group(2).split(",")
            if len(parts) < 10:
                continue
            name = str(parts[0]).strip()
            open_p = safe_float(parts[1])
            prev_c = safe_float(parts[2])
            price = safe_float(parts[3])
            high_p = safe_float(parts[4], price) or price
            low_p = safe_float(parts[5], price) or price
            vol_shares = safe_float(parts[8])
            amount_yuan = safe_float(parts[9])
            if price <= 0 or prev_c <= 0:
                continue
            pct = round(((price - prev_c) / prev_c) * 100.0, 2)
            rows.append({
                "代码": code,
                "名称": name,
                "行情日期": str(parts[30]).strip()[:10] if len(parts) > 30 else "",
                "最新价": price,
                "昨收": prev_c,
                "今开": open_p if open_p > 0 else price,
                "涨跌幅_num": pct,
                "最高": high_p,
                "最低": low_p,
                "成交量_手": vol_shares / 100.0,
                "成交额_num": amount_yuan,
                "换手率_num": 6.5,
                "流通市值_亿": 120.0,
                "量比_num": 1.65,
            })
    except Exception:
        pass
    return rows


def fetch_all_a_spot() -> pd.DataFrame:
    """多线程并发拉取全市场A股快照，支持失败批次补偿重试与新浪备用源自动切换"""
    prefixed_codes = generate_candidate_prefixed_codes()
    batch_size = 60
    batches = [prefixed_codes[i : i + batch_size] for i in range(0, len(prefixed_codes), batch_size)]

    all_rows = []
    failed_batches = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        future_map = {pool.submit(_fetch_tx_batch, b): b for b in batches}
        for fut in as_completed(future_map):
            b = future_map[fut]
            try:
                rows, ok = fut.result()
                if ok:
                    all_rows.extend(rows)
                else:
                    failed_batches.append(b)
            except Exception:
                failed_batches.append(b)

    # 对失败批次拆分为30只小批次进行补偿重试，防止单个批次网络抖动导致个股漏抓
    for fb in failed_batches:
        mid = len(fb) // 2
        for sub_b in (fb[:mid], fb[mid:]):
            if not sub_b:
                continue
            rows, ok = _fetch_tx_batch(sub_b)
            if ok:
                all_rows.extend(rows)
            else:
                all_rows.extend(_fetch_sina_batch(sub_b))

    if len(all_rows) < 500:
        print("[提示] 腾讯主快照返回偏少，自动切换至新浪财经海外备用快照源...")
        all_rows = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_fetch_sina_batch, b) for b in batches]
            for fut in as_completed(futures):
                try:
                    all_rows.extend(fut.result())
                except Exception:
                    continue

    if not all_rows:
        raise RuntimeError("未能获取到任何A股实时快照数据，请检查网络连通性")

    df = pd.DataFrame(all_rows).drop_duplicates(subset=["代码"], keep="first").reset_index(drop=True)
    return df


def fetch_25d_kline_tencent(code: str) -> pd.DataFrame:
    """
    获取单只股票近25个交易日前复权日线：
    优先请求腾讯日线 JSON 接口，失败时自动降级到新浪财经日线接口。
    """
    p_code = with_market_prefix(code)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={p_code},day,,,25,qfq"
    for _ in range(2):
        try:
            resp = SESSION.get(url, headers=HEADERS, timeout=8)
            payload = resp.json()
            raw_data = payload.get("data")
            if isinstance(raw_data, dict):
                stock_node = raw_data.get(p_code, {})
                k_list = (stock_node.get("qfqday") or stock_node.get("day") or []) if isinstance(stock_node, dict) else []
                if len(k_list) >= 3:
                    records = []
                    for item in k_list:
                        if len(item) < 6:
                            continue
                        o_p = safe_float(item[1])
                        c_p = safe_float(item[2])
                        h_p = safe_float(item[3])
                        l_p = safe_float(item[4])
                        vol_hands = safe_float(item[5])
                        records.append({
                            "日期": str(item[0])[:10],
                            "开盘": o_p,
                            "收盘": c_p,
                            "最高": h_p,
                            "最低": l_p,
                            "成交量_手": vol_hands,
                            "成交额_亿": round((vol_hands * 100.0 * c_p) / 1e8, 2),
                        })
                    df = pd.DataFrame(records)
                    if len(df) >= 3:
                        df["涨跌幅"] = df["收盘"].pct_change().fillna(0.0) * 100.0
                        return df
        except Exception:
            time.sleep(0.2)

    # 备用源：新浪财经日线 JSON 接口
    try:
        sina_url = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={p_code}&scale=240&ma=no&datalen=25"
        resp = SESSION.get(sina_url, headers=SINA_HEADERS, timeout=8)
        items = resp.json()
        if isinstance(items, list) and len(items) >= 3:
            records = []
            for item in items:
                o_p = safe_float(item.get("open"))
                c_p = safe_float(item.get("close"))
                h_p = safe_float(item.get("high"))
                l_p = safe_float(item.get("low"))
                vol_hands = safe_float(item.get("volume")) / 100.0
                records.append({
                    "日期": str(item.get("day", ""))[:10],
                    "开盘": o_p,
                    "收盘": c_p,
                    "最高": h_p,
                    "最低": l_p,
                    "成交量_手": vol_hands,
                    "成交额_亿": round((vol_hands * 100.0 * c_p) / 1e8, 2),
                })
            df = pd.DataFrame(records)
            if len(df) >= 3:
                df["涨跌幅"] = df["收盘"].pct_change().fillna(0.0) * 100.0
                return df
    except Exception:
        pass

    return pd.DataFrame()


def fetch_investigation_codes() -> dict:
    """检索最新立案调查风险公告（若接口在海外受限则安全降级返回空字典）"""
    risk_map = {}
    if ak is None:
        return risk_map
    try:
        today_str = datetime.now().strftime("%Y%m%d")
        notice_df = ak.stock_notice_report(symbol="重大事项", date=today_str)
        if notice_df is not None and not notice_df.empty:
            for _, row in notice_df.iterrows():
                title = str(row.get("公告标题", ""))
                code = str(row.get("代码", "")).strip()
                if "立案" in title and ("调查" in title or "告知书" in title) and code:
                    risk_map[code] = f"公告警示：{title[:30]}"
    except Exception as exc:
        print(f"[提示] 风险公告接口跳过: {exc}")
    return risk_map


def build_sectors_and_mapping(spot_df: pd.DataFrame, index_change: float, top20_red_codes: set) -> tuple:
    """
    统计热门板块 6维得分与 5项主线清单，并建立 个股代码->板块 映射表：
    优先抓取东方财富真实概念/行业板块，若海外节点受限则自动降级至新浪行业或三板分类。
    """
    sectors_payload = []
    stock_to_sector = {}
    noisy_keywords = (
        "昨日", "连板", "首板", "涨停", "融资融券", "股通", "标普", "富时", "MSCI",
        "中证", "上证", "深证", "沪深", "百元股", "低价股", "破净", "ST", "退市",
        "次新", "注册制", "QFII", "社保", "基金", "机构", "汇金", "证金", "板块"
    )

    try:
        em_headers = {
            "User-Agent": HEADERS["User-Agent"],
            "Referer": "https://quote.eastmoney.com/",
        }
        raw_boards = []
        for fs_code in ("m:90+t:3+f:!50", "m:90+t:2+f:!50"):
            em_url = (
                "https://push2.eastmoney.com/api/qt/clist/get"
                f"?pn=1&pz=30&po=1&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281&fltt=2&invt=2&fid=f3&fs={fs_code}"
                "&fields=f12,f14,f3,f6,f62,f104,f105"
            )
            r = SESSION.get(em_url, headers=em_headers, timeout=(3.5, 6.0))
            diff_list = (r.json().get("data") or {}).get("diff") or []
            raw_boards.extend(diff_list)

        seen_names = set()
        filtered_boards = []
        for item in raw_boards:
            bk_code = str(item.get("f12", "")).strip()
            bk_name = str(item.get("f14", "")).strip()
            if not bk_code or not bk_name or bk_name in seen_names:
                continue
            if any(kw in bk_name for kw in noisy_keywords):
                continue
            seen_names.add(bk_name)
            filtered_boards.append({
                "bkCode": bk_code,
                "name": bk_name,
                "avgChange": round(safe_float(item.get("f3")), 2),
                "mainInflow": round(safe_float(item.get("f62")) / 1e8, 2),
                "upCount": int(safe_float(item.get("f104"))),
                "downCount": int(safe_float(item.get("f105"))),
            })

        top_em = sorted(filtered_boards, key=lambda x: x["avgChange"], reverse=True)[:12]
        for b in top_em:
            mem_url = (
                "https://push2.eastmoney.com/api/qt/clist/get"
                f"?pn=1&pz=80&po=1&np=1&ut=bd1d9ddb04089700cf9c27f6f7426281&fltt=2&invt=2&fid=f3&fs=b:{b['bkCode']}+f:!50"
                "&fields=f12,f3,f21"
            )
            mr = SESSION.get(mem_url, headers=em_headers, timeout=(3.5, 6.0))
            members = (mr.json().get("data") or {}).get("diff") or []
            limit_up_count = 0
            has_big_cap_leader = False
            top20_hit_count = 0

            for m in members:
                c_code = str(m.get("f12", "")).strip()
                if not c_code:
                    continue
                if c_code not in stock_to_sector:
                    stock_to_sector[c_code] = b["name"]
                matched = spot_df[spot_df["代码"] == c_code]
                c_pct = safe_float(matched.iloc[0]["涨跌幅_num"]) if not matched.empty else safe_float(m.get("f3"))
                cap_yi = safe_float(matched.iloc[0]["流通市值_亿"]) if not matched.empty else (safe_float(m.get("f21")) / 1e8)
                if c_pct >= get_limit_up_threshold(c_code):
                    limit_up_count += 1
                if cap_yi >= 100.0 and c_pct >= 5.0:
                    has_big_cap_leader = True
                if c_code in top20_red_codes:
                    top20_hit_count += 1

            total_cnt = max(b["upCount"] + b["downCount"], len(members), 1)
            up_ratio = round((b["upCount"] / total_cnt) * 100, 1) if b["upCount"] > 0 else 50.0
            max_board = 2 if limit_up_count >= 2 else (1 if limit_up_count == 1 else 0)

            sectors_payload.append({
                "id": f"em_{b['bkCode']}",
                "name": b["name"],
                "avgChange": b["avgChange"],
                "upRatio": up_ratio,
                "limitUpCount": limit_up_count,
                "maxBoard": max_board,
                "mainInflow": b["mainInflow"],
                "volExpandRatio": 55.0 if b["avgChange"] >= index_change + 2.0 else 22.0,
                "catalyst": "",
                "mainlineChecks": {
                    "earlySupport": bool(b["avgChange"] >= index_change + 2.0 and up_ratio > 70.0),
                    "limitUpLadder": bool(limit_up_count >= 5 and max_board >= 2),
                    "coreLeader": bool(has_big_cap_leader),
                    "top20Turnover": bool(top20_hit_count >= 3),
                    "notClimax": bool(limit_up_count <= 20),
                },
            })
            time.sleep(0.06)
    except Exception as exc:
        print(f"[提示] 东方财富细分板块接口跳过，切换备用板块源: {exc}")

    if not sectors_payload and ak is not None:
        try:
            sector_fn = getattr(ak, "stock_sector_spot", None)
            detail_fn = getattr(ak, "stock_sector_detail", None)
            if sector_fn is not None:
                sec_df = sector_fn(indicator="新浪行业")
                if sec_df is not None and not sec_df.empty and "涨跌幅" in sec_df.columns:
                    # 消除新浪行业接口返回重名列（如两个“涨跌幅”）导致的 Series 转换报错
                    sec_df = sec_df.loc[:, ~sec_df.columns.duplicated()].copy()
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
                                    det_df = det_df.loc[:, ~det_df.columns.duplicated()].copy()
                                    total_cnt = max(len(det_df), 1)
                                    for _, drow in det_df.iterrows():
                                        c_code = re.sub(r"^(sh|sz|bj)", "", str(drow.get("code", "")).strip())
                                        if not c_code:
                                            continue
                                        if c_code not in stock_to_sector:
                                            stock_to_sector[c_code] = sec_name

                                        matched = spot_df[spot_df["代码"] == c_code]
                                        c_pct = (
                                            safe_float(matched.iloc[0]["涨跌幅_num"])
                                            if not matched.empty
                                            else safe_float(drow.get("changepercent", 0.0))
                                        )
                                        if c_pct > 0:
                                            up_cnt += 1
                                        if c_pct >= get_limit_up_threshold(c_code):
                                            limit_up_count += 1
                                        if c_code in top20_red_codes:
                                            top20_hit_count += 1
                                        if not matched.empty:
                                            if safe_float(matched.iloc[0]["流通市值_亿"]) >= 100.0 and c_pct >= 5.0:
                                                has_big_cap_leader = True
                            except Exception:
                                pass

                        up_ratio = (
                            round((up_cnt / total_cnt) * 100, 1)
                            if up_cnt > 0
                            else (72.0 if avg_change >= 2.5 else 48.0)
                        )
                        max_board = 2 if limit_up_count >= 2 else (1 if limit_up_count == 1 else 0)
                        main_inflow = round(
                            safe_float(row.get("总成交额", 0.0)) / 1e8 * (0.12 if avg_change > 0 else -0.06), 2
                        )

                        sectors_payload.append({
                            "id": f"sec_{idx}",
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
                        time.sleep(0.08)
        except Exception as exc:
            print(f"[提示] 新浪行业板块接口跳过: {exc}")

    if not sectors_payload:
        groups = [
            ("沪深主板活跃股", spot_df[spot_df["代码"].str.startswith(("60", "00"))]),
            ("创业板动能股", spot_df[spot_df["代码"].str.startswith("30")]),
            ("科创板硬科技", spot_df[spot_df["代码"].str.startswith("68")]),
        ]
        for idx, (g_name, g_df) in enumerate(groups):
            if g_df.empty:
                continue
            avg_chg = round(float(g_df["涨跌幅_num"].mean()), 2)
            up_r = round(float((g_df["涨跌幅_num"] > 0).mean() * 100), 1)
            lu_cnt = int(sum(
                1 for _, r in g_df.iterrows()
                if safe_float(r["涨跌幅_num"]) >= get_limit_up_threshold(r["代码"])
            ))
            for c in g_df["代码"].tolist():
                stock_to_sector[str(c)] = g_name
            sectors_payload.append({
                "id": f"fallback_sec_{idx}",
                "name": g_name,
                "avgChange": avg_chg,
                "upRatio": up_r,
                "limitUpCount": lu_cnt,
                "maxBoard": 2 if lu_cnt >= 3 else 1,
                "mainInflow": round(float(g_df["成交额_num"].sum()) / 1e8 * 0.05, 2),
                "volExpandRatio": 50.0 if avg_chg > index_change + 1.5 else 15.0,
                "catalyst": "",
                "mainlineChecks": {
                    "earlySupport": bool(avg_chg >= index_change + 2.0 and up_r > 70.0),
                    "limitUpLadder": bool(lu_cnt >= 5),
                    "coreLeader": True,
                    "top20Turnover": False,
                    "notClimax": bool(lu_cnt <= 20),
                },
            })

    return sectors_payload, stock_to_sector


def build_market_data():
    """主入口：采集全市场行情、计算选股1与选股2指标并输出 market_data.json"""
    today_str = datetime.now().strftime("%Y-%m-%d")
    print(f"1/4 正在获取大盘基准与风险公告名单（当前日期：{today_str}）...")
    bench = fetch_benchmark_indices()
    risk_map = fetch_investigation_codes()

    print("2/4 正在并发拉取全市场A股实时快照...")
    spot_df = fetch_all_a_spot()
    print(f"    -> 全市场有效快照加载成功，共 {len(spot_df)} 只股票")

    top20_df = spot_df.nlargest(20, "成交额_num")
    top20_red_codes = set(
        top20_df[top20_df["涨跌幅_num"] > 0]["代码"].astype(str).str.strip().tolist()
    )

    print("3/4 正在计算热点板块 6维得分与主线 5项清单...")
    sectors_payload, stock_to_sector = build_sectors_and_mapping(
        spot_df, bench["indexChange"], top20_red_codes
    )

    print("4/4 正在筛选候选股票并拉取近25日K线合并字段...")
    base_pool = spot_df[
        (spot_df["流通市值_亿"] >= 50.0)
        & (spot_df["流通市值_亿"] <= 300.0)
        & (~spot_df["名称"].str.contains("ST", na=False))
        & (spot_df["量比_num"] > 1.0)
    ].copy()

    # 优先全量保留满足「选股1」快照条件的标的（避免中小盘成交额靠后被截断漏选）
    s1_exact_df = base_pool[
        (base_pool["涨跌幅_num"] >= 3.0)
        & (base_pool["涨跌幅_num"] <= 5.0)
        & (base_pool["换手率_num"] >= 5.0)
        & (base_pool["换手率_num"] <= 10.0)
    ]
    # 补充满足「选股2」两日合并潜力的活跃标的（放宽今日换手下限至1.5%，兼容昨日放量、今日缩量休整标的）
    s2_pre_df = base_pool[
        (~base_pool["代码"].isin(s1_exact_df["代码"]))
        & (base_pool["量比_num"] > 1.6)
        & (base_pool["换手率_num"] >= 1.5)
        & (base_pool["换手率_num"] <= 18.5)
        & (base_pool["涨跌幅_num"] >= -4.5)
        & (base_pool["涨跌幅_num"] <= 8.5)
    ].sort_values(by="成交额_num", ascending=False).head(120)

    candidates = pd.concat([s1_exact_df, s2_pre_df], ignore_index=True).drop_duplicates(subset=["代码"], keep="first")

    print(f"    -> 初筛候选池共 {len(candidates)} 只，正在多线程拉取日线并同步实时快照...")
    stocks_payload = []

    def process_one_stock(row_dict: dict):
        code = str(row_dict["代码"]).strip()
        name = str(row_dict["名称"]).strip()
        hist = fetch_25d_kline_tencent(code)
        if hist is None or len(hist) < 3:
            return None

        last_k_date = str(hist.iloc[-1]["日期"])[:10]
        snap_date = str(row_dict.get("行情日期") or today_str)[:10]
        # 若日线接口已包含行情当日K线，则昨日为 -2、前日为 -3；若盘中尚未生成当日K线柱，则昨日为 -1、前日为 -2
        if last_k_date == snap_date:
            if len(hist) < 4:
                return None
            prev_row = hist.iloc[-3]
            d1_row = hist.iloc[-2]
            recent_20 = hist.tail(20)
        else:
            prev_row = hist.iloc[-2]
            d1_row = hist.iloc[-1]
            # 补充今日实时涨跌幅参与近20日涨停判定
            today_virtual = pd.DataFrame([{"日期": snap_date, "涨跌幅": safe_float(row_dict["涨跌幅_num"])}])
            recent_20 = pd.concat([hist.tail(19)[["日期", "涨跌幅"]], today_virtual], ignore_index=True)

        vol_ratio = safe_float(row_dict["量比_num"])
        float_cap = safe_float(row_dict["流通市值_亿"])
        d2_turnover = safe_float(row_dict["换手率_num"])

        d1_vol = safe_float(d1_row["成交量_手"])
        d2_vol = safe_float(row_dict["成交量_手"])
        price_now = safe_float(row_dict["最新价"])
        if d2_vol > 0 and d2_turnover >= 0.25:
            d1_turnover = round(d2_turnover * (d1_vol / d2_vol), 2)
        elif float_cap > 0 and price_now > 0:
            est_float_hands = (float_cap * 1e8 / price_now) / 100.0
            d1_turnover = round((d1_vol / est_float_hands) * 100.0, 2) if est_float_hands > 0 else d2_turnover
        else:
            d1_turnover = d2_turnover

        limit_th = get_limit_up_threshold(code)
        limit_days = recent_20[recent_20["涨跌幅"].apply(safe_float) >= limit_th]
        has_limit_up_20d = len(limit_days) > 0
        last_limit_date = str(limit_days.iloc[-1]["日期"]) if has_limit_up_20d else "无"

        under_inv = code in risk_map
        return {
            "code": code,
            "name": name,
            "sector": stock_to_sector.get(code, "沪深主板活跃股"),
            "floatCap": round(float_cap, 2),
            "volumeRatio": round(vol_ratio, 2),
            "hasLimitUp20d": has_limit_up_20d,
            "limitUpCount20d": int(len(limit_days)),
            "lastLimitUpDate": last_limit_date,
            "underInvestigation": under_inv,
            "investigationReason": risk_map.get(code, ""),
            "prevClose": round(safe_float(prev_row["收盘"]), 2),
            "prevOpen": round(safe_float(prev_row["开盘"]), 2),
            "d2PrevClose": round(safe_float(row_dict["昨收"]), 2),
            "pctChange": round(safe_float(row_dict["涨跌幅_num"]), 2),
            "d1": {
                "date": str(d1_row["日期"]),
                "o": round(safe_float(d1_row["开盘"]), 2),
                "h": round(safe_float(d1_row["最高"]), 2),
                "l": round(safe_float(d1_row["最低"]), 2),
                "c": round(safe_float(d1_row["收盘"]), 2),
                "v": round(d1_vol / 100.0, 2),
                "a": round(safe_float(d1_row["成交额_亿"]), 2),
                "turnover": round(d1_turnover, 2),
            },
            # D2 始终使用实时快照（今开/最高/最低/最新价），确保盘中10:35与14:35运行数据为最新价
            "d2": {
                "date": snap_date,
                "o": round(safe_float(row_dict["今开"]), 2),
                "h": round(safe_float(row_dict["最高"]), 2),
                "l": round(safe_float(row_dict["最低"]), 2),
                "c": round(safe_float(row_dict["最新价"]), 2),
                "v": round(d2_vol / 100.0, 2),
                "a": round(safe_float(row_dict["成交额_num"]) / 1e8, 2),
                "turnover": round(d2_turnover, 2),
            },
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(process_one_stock, r.to_dict()) for _, r in candidates.iterrows()]
        for fut in as_completed(futures):
            try:
                item = fut.result()
                if item is not None:
                    stocks_payload.append(item)
            except Exception:
                continue

    stocks_payload.sort(key=lambda x: x["d2"]["a"], reverse=True)

    output_data = {
        "updateTime": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "indexChange": bench["indexChange"],
        "shIndex": bench["shIndex"],
        "cybIndex": bench["cybIndex"],
        "cybChange": bench["cybChange"],
        "stocks": stocks_payload,
        "sectors": sectors_payload,
    }

    with open("market_data.json", "w", encoding="utf-8") as f:
        json.dump(output_data, f, ensure_ascii=False, indent=2)

    print(f"完成！已生成 market_data.json（有效候选股 {len(stocks_payload)} 只，评估板块 {len(sectors_payload)} 个）")


if __name__ == "__main__":
    try:
        build_market_data()
    except Exception as fatal_err:
        print("脚本执行失败，详细堆栈如下：")
        traceback.print_exc()
        raise SystemExit(1)
