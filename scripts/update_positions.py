#!/usr/bin/env python3
"""
从各标的的期权链缓存读取最新合约价格，更新 positions.json 中的 current_price 和 ETF 价格。
支持多标的（按 position.underlying 匹配链文件）与 bull_call_spread / short_put 两种持仓类型。
依赖: fetch_chain_sina.py 已先运行(确保 latest.json 是最新数据)。

链文件命名约定（与 fetch_chain_sina.py UNDERLYINGS 一致）:
  588000 → data/option_chain_latest.json（历史原名, scanner等下游依赖）
  其他   → data/option_chain_{code}_latest.json
"""
import json
import sys
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'
POSITIONS_FILE = DATA_DIR / 'positions.json'


def chain_file_for(underlying):
    if underlying == '588000':
        return DATA_DIR / 'option_chain_latest.json'
    return DATA_DIR / f'option_chain_{underlying}_latest.json'


def mid_price(quote):
    """bid/ask 中间价作为当前价(比 last 更稳定), 无效时退回 last"""
    bid, ask = quote.get('bid', 0), quote.get('ask', 0)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2
    return quote.get('last', 0)


def find_quote_by_symbol(chain, contract_symbol):
    """按合约代码(CON_OP_xxx)在整条链中直查报价。
    用于除息调整后的合约(2026-12-03新增, 50ETF除息实操):
    调整后合约行权价变了(2.9→2.849A), 按strike匹配会张冠李戴到新挂的标准2.9合约,
    带 contract_symbol 字段的持仓必须走本函数直查。"""
    for node in chain['contracts'].values():
        for side in ('calls', 'puts'):
            for quote in node.get(side, {}).values():
                if quote.get('symbol') == contract_symbol:
                    return quote
    return None


def main():
    with open(POSITIONS_FILE) as f:
        positions_data = json.load(f)

    # 按标的加载链数据（懒加载 + 缓存）
    chains = {}
    updated = 0
    for pos in positions_data['positions']:
        if pos['status'] != 'open':
            continue
        underlying = pos['underlying']
        if underlying not in chains:
            cf = chain_file_for(underlying)
            if not cf.exists():
                print(f"❌ {cf.name} 不存在，请先运行 fetch_chain_sina.py")
                sys.exit(1)
            with open(cf) as f:
                chain = json.load(f)
            if not chain.get('contracts'):
                print(f"❌ {underlying} 期权链数据为空，请先运行 fetch_chain_sina.py")
                sys.exit(1)
            chains[underlying] = chain
            print(f"✅ {underlying} 期权链: ETF={chain['etf_price']}, 时间={chain['timestamp']}")
        chain = chains[underlying]

        expiry = pos['expiry']
        if expiry not in chain['contracts']:
            print(f"  ⚠️ 组合#{pos['id']}: 到期日 {expiry} 不在 {underlying} 期权链中，跳过")
            continue
        node = chain['contracts'][expiry]
        calls = node.get('calls', {})
        puts = node.get('puts', {})

        # 除息调整合约: 带 contract_symbol 的持仓按合约代码直查
        # (行权价已变, 按strike匹配会张冠李戴到新挂的标准合约, 2026-12-03实操)
        csym = pos.get('contract_symbol')
        if csym:
            q = find_quote_by_symbol(chain, csym)
            if q:
                p = mid_price(q)
                pos['legs']['short']['current_price'] = round(p, 4)
                print(f"  组合#{pos['id']} {csym} 按合约代码直查(除息调整合约): {p:.4f}")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: {csym} 不在链中, 腿价未刷新")
        elif pos['type'] == 'bull_call_spread':
            long_strike = str(pos['long_strike'])
            short_strike = str(pos['short_strike'])
            if long_strike in calls:
                p = mid_price(calls[long_strike])
                pos['legs']['long']['current_price'] = round(p, 4)
                print(f"  组合#{pos['id']} long call@{long_strike}: {p:.4f}")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: call@{long_strike} 不在链中")
            if pos['legs']['short'].get('status') == 'closed':
                print(f"  组合#{pos['id']} short call@{short_strike}: 已平仓({pos['legs']['short'].get('close_date')} @{pos['legs']['short'].get('close_price')}), 跳过")
            elif short_strike in calls:
                p = mid_price(calls[short_strike])
                pos['legs']['short']['current_price'] = round(p, 4)
                print(f"  组合#{pos['id']} short call@{short_strike}: {p:.4f}")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: call@{short_strike} 不在链中")
        elif pos['type'] == 'short_put':
            strike = str(pos['strike'])
            if strike in puts:
                p = mid_price(puts[strike])
                pos['legs']['short']['current_price'] = round(p, 4)
                print(f"  组合#{pos['id']} short put@{strike}: {p:.4f}")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: put@{strike} 不在链中")
        elif pos['type'] == 'covered_call':
            strike = str(pos['strike'])
            if strike in calls:
                p = mid_price(calls[strike])
                pos['legs']['short']['current_price'] = round(p, 4)
                print(f"  组合#{pos['id']} covered call@{strike}: {p:.4f}")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: call@{strike} 不在链中")
        else:
            print(f"  ⚠️ 组合#{pos['id']}: 未知类型 {pos['type']}，跳过")
            continue

        # 回补监控 (rewatch): 刷新被监控合约的当前价, 供报告判断是否触发
        rw = pos.get('rewatch')
        if rw and rw.get('strike'):
            book = calls if rw.get('option_type') == 'call' else puts
            if rw['strike'] in book:
                rw['current_price'] = round(mid_price(book[rw['strike']]), 4)
                print(f"  组合#{pos['id']} rewatch {rw['option_type']}@{rw['strike']}: {rw['current_price']:.4f} (触发线 {rw.get('triggers')})")
            else:
                print(f"  ⚠️ 组合#{pos['id']}: rewatch {rw['option_type']}@{rw['strike']} 不在链中")

        pos['current_prices']['underlying'] = chain['etf_price']
        pos['current_prices']['update_time'] = chain['timestamp']
        updated += 1

    # 正股持仓: 用链中ETF最新价刷新 current_price
    price_map = {}
    for u, chain in chains.items():
        price_map[u] = chain['etf_price']
    # 已结算组合也可能提供ETF价(其current_prices仍在), 补充进price_map
    for pos in positions_data['positions']:
        u = pos['underlying']
        if u not in price_map and pos.get('current_prices'):
            price_map[u] = pos['current_prices']['underlying']
    for h in positions_data.get('stock_holdings', []):
        if h['underlying'] in price_map:
            h['current_price'] = price_map[h['underlying']]
            print(f"✅ 正股 {h['underlying_name']} {h['shares']:,}股: 现价 {h['current_price']:.3f} (成本 {h['cost']:.3f})")

    with open(POSITIONS_FILE, 'w') as f:
        json.dump(positions_data, f, indent=2, ensure_ascii=False)

    print(f"\n✅ 已更新 {updated} 个持仓的当前价格")


if __name__ == '__main__':
    main()
