"""
期权组合跟踪报告生成器 - 使用真实期权价格
"""
import json
from datetime import datetime
from pathlib import Path

def calculate_pnl(position):
    """
    计算组合盈亏（按 type 分发：bull_call_spread / short_put）
    到期结算状态(expired/pending_delivery/exercised)的腿按 settlement_price 估值(归零=0)
    """
    pos = position
    if pos.get('status') in ('expired', 'pending_delivery', 'exercised'):
        import copy
        pos = copy.deepcopy(position)
        for leg in pos['legs'].values():
            if 'settlement_price' in leg and leg.get('status') != 'closed':
                leg['current_price'] = leg['settlement_price']
    if pos['type'] == 'short_put':
        return calculate_short_put_pnl(pos)
    if pos['type'] == 'covered_call':
        return calculate_covered_call_pnl(pos)
    legs = pos['legs']
    long_leg = legs['long']
    short_leg = legs['short']
    short_closed = short_leg.get('status') == 'closed'
    long_closed = long_leg.get('status') == 'closed'
    both_closed = short_closed and long_closed
    
    # 开仓成本
    open_debit = long_leg['open_price'] - short_leg['open_price']
    open_value = open_debit * position['lots'] * position['contract_multiplier']
    
    # 当前价值（卖出腿已平则用平仓价锁定, 即含已实现盈亏）
    current_long = long_leg['current_price']
    current_short = short_leg['close_price'] if short_closed else short_leg['current_price']
    current_spread = current_long - current_short
    current_value = current_spread * position['lots'] * position['contract_multiplier']
    
    # 盈亏
    pnl = current_value - open_value
    pnl_pct = (pnl / open_value) * 100 if open_value > 0 else 0
    
    # 接货成本/盈亏平衡（卖出腿已平: 平仓支出抬高实际成本）
    close_extra = short_leg['close_price'] if short_closed else 0
    delivery_cost = position['long_strike'] + open_debit + close_extra
    
    # 最大收益（卖出腿已平 → 剩单腿买Call, 上不封顶）
    if short_closed:
        max_spread_value = None
        max_profit = None
    else:
        max_spread_value = position['short_strike'] - position['long_strike']
        max_profit = (max_spread_value - open_debit) * position['lots'] * position['contract_multiplier']
    
    # 剩余天数 / 已持仓天数 / 总持仓周期
    expiry = datetime.strptime(position['expiry'], '%Y-%m-%d')
    today = datetime.now()
    days_to_expiry = (expiry - today).days
    open_date = position.get('open_date')
    held_days = (today - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None
    total_days = (expiry - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None
    
    # 盈亏平衡
    # 盈亏平衡（同接货成本口径）
    breakeven = delivery_cost
    
    # 安全距离（距离盈亏平衡的百分比）
    etf_price = position['current_prices']['underlying']
    safety_margin = (etf_price - breakeven) / etf_price * 100
    
    # 年化收益率（基于当前浮盈）
    if days_to_expiry > 0 and open_value > 0:
        annualized_return = (pnl / open_value) * (365 / days_to_expiry) * 100
    else:
        annualized_return = 0
    
    # 理论最大收租收益率（持有到期的最大收益 / 投入资金, 及其按总周期年化）
    if max_profit is not None and open_value > 0:
        max_return_pct = max_profit / open_value * 100
        max_annual_return = (max_return_pct * 365 / total_days) if total_days and total_days > 0 else None
    else:
        max_return_pct = None
        max_annual_return = None
    
    # 盈利里程碑
    profit_milestones = []
    if max_profit is not None and max_profit > 0:
        profit_ratio = pnl / max_profit
        if profit_ratio >= 0.5:
            profit_milestones.append(f"✅ 已达最大盈利的50%以上（{profit_ratio*100:.0f}%）")
        elif profit_ratio >= 0.33:
            profit_milestones.append(f"✅ 已达最大盈利的33%以上（{profit_ratio*100:.0f}%）")
    
    # 状态判断
    if both_closed:
        status = "💰 两腿均已平仓(已了结)"
    elif short_closed:
        if etf_price > breakeven:
            status = f"🟢 单腿买Call持有中(卖出腿已平), ETF高于盈亏平衡{breakeven:.4f}"
        else:
            status = f"🟡 单腿买Call持有中(卖出腿已平), ETF低于盈亏平衡{breakeven:.4f}"
    elif etf_price >= position['short_strike']:
        status = f"✅ 已达最大盈利区(ETF≥{position['short_strike']})"
    elif etf_price >= position['long_strike']:
        status = f"⚠️ 接货区({position['long_strike']}≤ETF<{position['short_strike']})"
    else:
        status = f"❌ 亏损区(ETF<{position['long_strike']})"
    
    return {
        'open_value': open_value,
        'current_value': current_value,
        'pnl': pnl,
        'pnl_pct': pnl_pct,
        'delivery_cost': delivery_cost,
        'max_profit': max_profit,
        'days_to_expiry': days_to_expiry,
        'held_days': held_days,
        'total_days': total_days,
        'max_return_pct': max_return_pct,
        'max_annual_return': max_annual_return,
        'breakeven': breakeven,
        'safety_margin': safety_margin,
        'annualized_return': annualized_return,
        'profit_milestones': profit_milestones,
        'status': status
    }

def calculate_short_put_pnl(position):
    """
    计算卖出Put（单腿）盈亏
    - 收入权利金, ETF跌破行权价才有亏损风险
    - 资金占用口径与 scanner.py 一致: ETF价格 × 15% × 合约乘数 × 手数
    - 接货成本 = 行权价 - 权利金
    """
    short_leg = position['legs']['short']
    strike = short_leg['strike']
    lots = position['lots']
    multiplier = position['contract_multiplier']
    open_price = short_leg['open_price']
    current_price = short_leg['current_price']
    etf_price = position['current_prices']['underlying']

    # 权利金收入 / 当前负债
    open_value = open_price * lots * multiplier          # 已收权利金
    current_value = current_price * lots * multiplier    # 当前平仓需付
    pnl = open_value - current_value                     # put跌 → 赚
    margin_capital = etf_price * 0.15 * multiplier * lots
    pnl_pct = (pnl / margin_capital) * 100 if margin_capital > 0 else 0

    # 最大收益 = 全部权利金
    max_profit = open_value

    # 接货成本 / 盈亏平衡（同一值）
    delivery_cost = strike - open_price
    breakeven = strike - open_price

    expiry = datetime.strptime(position['expiry'], '%Y-%m-%d')
    today = datetime.now()
    days_to_expiry = (expiry - today).days
    open_date = position.get('open_date')
    held_days = (today - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None
    total_days = (expiry - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None

    safety_margin = (etf_price - breakeven) / etf_price * 100

    if days_to_expiry > 0 and margin_capital > 0:
        annualized_return = (pnl / margin_capital) * (365 / days_to_expiry) * 100
    else:
        annualized_return = 0

    # 理论最大收租收益率（全部权利金 / 保证金占用, 及其按总周期年化）
    max_return_pct = (max_profit / margin_capital * 100) if margin_capital > 0 else 0
    max_annual_return = (max_return_pct * 365 / total_days) if total_days and total_days > 0 else None

    profit_milestones = []
    if max_profit > 0:
        profit_ratio = pnl / max_profit
        if profit_ratio >= 0.5:
            profit_milestones.append(f"✅ 已达最大盈利的50%以上（{profit_ratio*100:.0f}%）")
        elif profit_ratio >= 0.33:
            profit_milestones.append(f"✅ 已达最大盈利的33%以上（{profit_ratio*100:.0f}%）")

    if etf_price >= strike:
        status = f"✅ 虚值安全区(ETF≥{strike})"
    elif etf_price >= breakeven:
        status = f"⚠️ 进入实值但未破盈亏平衡({breakeven:.4f}≤ETF<{strike})"
    else:
        status = f"❌ 已跌破盈亏平衡(ETF<{breakeven:.4f})"

    return {
        'open_value': open_value,
        'current_value': current_value,
        'pnl': pnl,
        'pnl_pct': pnl_pct,
        'delivery_cost': delivery_cost,
        'max_profit': max_profit,
        'days_to_expiry': days_to_expiry,
        'held_days': held_days,
        'total_days': total_days,
        'max_return_pct': max_return_pct,
        'max_annual_return': max_annual_return,
        'breakeven': breakeven,
        'safety_margin': safety_margin,
        'annualized_return': annualized_return,
        'profit_milestones': profit_milestones,
        'status': status
    }

def calculate_covered_call_pnl(position):
    """
    计算备兑卖Call（单腿, 有正股覆盖）盈亏
    - 收入权利金, ETF涨破行权价则正股被叫走(出货, 非接货)
    - 资金占用口径与 scanner.py 一致: ETF价格 × 合约乘数 × 手数 (正股全额市值)
    - 出货价 = 行权价; 权利金全部落袋为最大收益(租金口径)
    """
    short_leg = position['legs']['short']
    strike = short_leg['strike']
    lots = position['lots']
    multiplier = position['contract_multiplier']
    # 除息调整合约(2026-12-03, 50ETF实操): 开仓时权利金按原乘数10000收, 调整后合约单位变大(10179),
    # 平仓成本/资金占用/交割股数须按现行乘数算 — open_multiplier 缺省=contract_multiplier
    open_mult = position.get('open_multiplier', multiplier)
    open_price = short_leg['open_price']
    current_price = short_leg['current_price']
    etf_price = position['current_prices']['underlying']

    open_value = open_price * lots * open_mult           # 已收权利金(按开仓时乘数, 现金流不变)
    current_value = current_price * lots * multiplier    # 当前平仓需付(按现行乘数)
    pnl = open_value - current_value                     # call跌 → 赚
    capital = etf_price * multiplier * lots              # 正股全额市值(与scanner一致)
    pnl_pct = (pnl / capital) * 100 if capital > 0 else 0

    # 最大收益 = 全部权利金(租金口径; 若被行权另有正股出货盈亏, 单独在正股持仓核算)
    max_profit = open_value

    expiry = datetime.strptime(position['expiry'], '%Y-%m-%d')
    today = datetime.now()
    days_to_expiry = (expiry - today).days
    open_date = position.get('open_date')
    held_days = (today - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None
    total_days = (expiry - datetime.strptime(open_date, '%Y-%m-%d')).days if open_date else None

    # 安全距离 = 行权价高于现价的空间(涨破才被动出货)
    safety_margin = (strike - etf_price) / etf_price * 100
    breakeven = strike          # 出货价=行权价(正股成本另计)
    delivery_cost = strike      # 复用字段: 此处含义为"被行权出货价"

    if days_to_expiry > 0 and capital > 0:
        annualized_return = (pnl / capital) * (365 / days_to_expiry) * 100
    else:
        annualized_return = 0

    max_return_pct = (max_profit / capital * 100) if capital > 0 else 0
    max_annual_return = (max_return_pct * 365 / total_days) if total_days and total_days > 0 else None

    profit_milestones = []
    if max_profit > 0:
        profit_ratio = pnl / max_profit
        if profit_ratio >= 0.5:
            profit_milestones.append(f"✅ 已达最大盈利的50%以上（{profit_ratio*100:.0f}%）")
        elif profit_ratio >= 0.33:
            profit_milestones.append(f"✅ 已达最大盈利的33%以上（{profit_ratio*100:.0f}%）")

    if etf_price < strike:
        status = f"✅ 虚值安全区(ETF<{strike}, 到期不动权利金全收)"
    else:
        status = f"⚠️ 已进入实值(ETF≥{strike}), 到期将被行权出货(权利金仍全赚)"

    return {
        'open_value': open_value,
        'current_value': current_value,
        'pnl': pnl,
        'pnl_pct': pnl_pct,
        'delivery_cost': delivery_cost,
        'max_profit': max_profit,
        'days_to_expiry': days_to_expiry,
        'held_days': held_days,
        'total_days': total_days,
        'max_return_pct': max_return_pct,
        'max_annual_return': max_annual_return,
        'breakeven': breakeven,
        'safety_margin': safety_margin,
        'annualized_return': annualized_return,
        'profit_milestones': profit_milestones,
        'status': status
    }

def generate_suggestion(analysis, position):
    """生成操作建议"""
    # 已了结组合(全部腿平仓/到期结算): 不再给操作建议
    if position.get('status') == 'closed' and all(
            leg.get('status') == 'closed' or 'settlement_price' in leg
            for leg in position['legs'].values()):
        note = position.get('close_note', '')
        return [f"💰 已了结。{note}" if note else "💰 已了结。"]
    days = analysis['days_to_expiry']
    pnl_pct = analysis['pnl_pct']
    safety_margin = analysis['safety_margin']
    max_profit = analysis['max_profit']
    pnl = analysis['pnl']
    etf_price = position['current_prices']['underlying']
    
    suggestions = []
    
    # 卖出腿已平 → 单腿买Call: 提示做T回补计划与theta风险
    if position['type'] == 'bull_call_spread' and position['legs']['short'].get('status') == 'closed':
        rw = position.get('rewatch') or {}
        rprice = rw.get('current_price')
        triggers = rw.get('triggers') or []
        if rprice is not None and triggers:
            t1 = min(triggers)
            if rprice >= t1:
                suggestions.insert(0, f"🚨 回补触发! {rw.get('strike','')}{rw.get('option_type','C').upper()} 现价 {rprice:.4f} ≥ {t1:.3f}，可卖出补齐价差腿")
            else:
                suggestions.append(f"👀 回补监控: {rw.get('strike','')}{rw.get('option_type','C').upper()} 现价 {rprice:.4f}，触发线 {'/'.join(f'{t:.3f}' for t in sorted(triggers))}，未到")
        plan = position.get('plan', '节后上涨后回补卖出腿')
        suggestions.append(f"🔄 卖出腿已平仓, 现为单腿买Call(上不封顶但theta独自承担)。回补计划: {plan}")
        if days <= 30:
            suggestions.append(f"⏰ 剩{days}天到期, 单腿买Call时间价值衰减快, 回补宜早不宜迟")
    
    # 盈利里程碑建议
    if max_profit is not None and max_profit > 0:
        profit_ratio = pnl / max_profit
        if profit_ratio >= 0.5:
            if days <= 14:
                suggestions.append(f"🎯 已达最大盈利{profit_ratio*100:.0f}%，距到期仅{days}天，建议继续持有锁定收益")
            elif safety_margin >= 10:
                suggestions.append(f"🎯 已达最大盈利{profit_ratio*100:.0f}%，安全距离{safety_margin:.1f}%，建议继续持有")
            else:
                suggestions.append(f"🎯 已达最大盈利{profit_ratio*100:.0f}%，但安全距离仅{safety_margin:.1f}%，可考虑部分平仓锁定利润")
        elif profit_ratio >= 0.33:
            if days <= 7:
                suggestions.append(f"📈 已达最大盈利{profit_ratio*100:.0f}%，临近到期，建议持有至到期")
            elif safety_margin >= 15:
                suggestions.append(f"📈 已达最大盈利{profit_ratio*100:.0f}%，安全距离充足，建议继续持有")
            else:
                suggestions.append(f"📈 已达最大盈利{profit_ratio*100:.0f}%，可观察几日再决定")
    
    # 时间衰减提醒
    if days <= 7:
        suggestions.append(f"⏰ 距到期仅{days}天，时间价值衰减加速")
    elif days <= 14:
        suggestions.append(f"⏰ 距到期{days}天，关注ETF走势")
    
    # 安全距离提醒
    if safety_margin < 5 and safety_margin > 0:
        suggestions.append(f"⚠️ 安全距离仅{safety_margin:.1f}%，接近盈亏平衡点")
    elif safety_margin < 0:
        suggestions.append(f"❌ 已跌破盈亏平衡点{analysis['breakeven']:.4f}")
    
    # 亏损提醒
    if pnl_pct <= -10:
        suggestions.append(f"📉 浮亏{abs(pnl_pct):.1f}%，评估是否止损或调整策略")
    
    # 默认建议
    if not suggestions:
        if pnl_pct > 0:
            suggestions.append(f"📊 当前浮盈{pnl_pct:.1f}%，建议继续持有，定期跟踪")
        else:
            suggestions.append(f"📊 当前状态正常，建议继续持有，定期跟踪")
    
    return suggestions

def build_roll_chains(positions_data):
    """按 roll_from/roll_to 字段把展期组合串成链（与行权价/到期月无关，只认组合id）。
    返回 (chains, member):
    - chains = {head_id: {'ids': [按展期顺序的组合id], 'positions': [...], 'tail': 链尾position}}
    - member = {任意链上组合id: head_id}
    """
    pos_by_id = {p['id']: p for p in positions_data['positions']}
    chains = {}
    for p in positions_data['positions']:
        if p.get('roll_to') and not p.get('roll_from'):
            ids = [p['id']]
            cur = p
            while cur.get('roll_to'):
                nxt = pos_by_id.get(cur['roll_to'])
                if not nxt:
                    break
                ids.append(nxt['id'])
                cur = nxt
            chains[p['id']] = {'ids': ids, 'tail': cur,
                               'positions': [pos_by_id[i] for i in ids if i in pos_by_id]}
    member = {}
    for head, ch in chains.items():
        for i in ch['ids']:
            member[i] = head
    return chains, member


def _pos_period_desc(pos):
    """展期链单期描述: 策略+行权价+到期日"""
    if pos['type'] == 'short_put':
        return f"卖Put {pos['strike']} {pos['expiry']}"
    if pos['type'] == 'covered_call':
        return f"备兑卖Call {pos['strike']} {pos['expiry']}"
    return f"{pos.get('long_strike')}/{pos.get('short_strike')}价差 {pos['expiry']}"


def _pos_period_price_str(pos):
    """展期链单期价格串: 开仓→平仓/结算/现价"""
    leg = pos['legs'].get('short') or pos['legs'].get('long')
    op = leg['open_price']
    if leg.get('status') == 'closed':
        return f"{op:.4f}→{leg['close_price']:.4f}"
    if 'settlement_price' in leg:
        return f"{op:.4f}→结算{leg['settlement_price']:.4f}"
    return f"{op:.4f}→现{leg['current_price']:.4f}"


def load_trades_stats(positions_data=None):
    """读取 data/trades.json, 计算历史战绩统计。文件不存在/为空返回 None。

    展期链归并口径（2026-11-20起）:
    - roll_from/roll_to 串成的链视为一笔逻辑交易: 链合计 = 链上全部已实现流水 + 链尾浮动(若仍持仓)
    - 笔数/胜率/平均单笔按逻辑交易计: 独立平仓每笔算1, 已了结的链整条算1(按链合计盈亏定胜负)
    - 链尾仍持仓 = 进行中, 不计入胜率(与未了结的普通交易同口径), 单独展示
    - 累计已实现盈亏 total_pnl 保持真实现金流口径不变(全部流水求和)
    """
    trades_file = Path(__file__).parent.parent / 'data' / 'trades.json'
    if not trades_file.exists():
        return None
    with open(trades_file) as f:
        data = json.load(f)
    trades = data.get('trades', [])
    if not trades:
        return None

    # ---- 展期链归并 ----
    chains, member = build_roll_chains(positions_data) if positions_data else ({}, {})
    chain_items = []
    for head, ch in sorted(chains.items()):
        realized = sum(t['pnl_net'] for t in trades if t['position_id'] in ch['ids'])
        tail = ch['tail']
        floating = None
        if tail['status'] == 'open':
            # 链尾浮动 = 组合浮动盈亏 - 链尾自身已入账的已实现流水(避免部分平仓双计)
            tail_realized = sum(t['pnl_net'] for t in trades if t['position_id'] == tail['id'])
            floating = calc_position_option_pnl(tail) - tail_realized
        settled = floating is None
        total = realized + (floating or 0.0)
        periods = []
        for pid in ch['ids']:
            pos = next((p for p in ch['positions'] if p['id'] == pid), None)
            if pos is None:
                continue
            p_realized = sum(t['pnl_net'] for t in trades if t['position_id'] == pid)
            if pos['status'] == 'open':
                p_pnl, kind = p_realized + ((floating or 0.0) if pid == tail['id'] else 0.0), 'floating'
                # open期的已实现部分(若有)+浮动, 展示为浮动
                if p_realized and pid == tail['id']:
                    kind = 'mixed'
            else:
                p_pnl, kind = p_realized, 'realized'
            periods.append({'id': pid, 'desc': _pos_period_desc(pos),
                            'price_str': _pos_period_price_str(pos),
                            'pnl': p_pnl, 'kind': kind})
        chain_items.append({'head': head, 'ids': ch['ids'], 'rolls': len(ch['ids']) - 1,
                            'realized': realized, 'floating': floating, 'total': total,
                            'settled': settled, 'periods': periods})

    # ---- 逻辑交易单元: 独立流水 + 已了结链 ----
    indep = [t for t in trades if t['position_id'] not in member]
    counted = [t['pnl_net'] for t in indep] + [c['total'] for c in chain_items if c['settled']]
    wins = [p for p in counted if p > 0]

    by_underlying = {}
    for t in trades:
        u = by_underlying.setdefault(t.get('underlying_name', t.get('underlying', '?')),
                                     {'count': 0, 'pnl': 0.0})
        u['count'] += 1
        u['pnl'] += t['pnl_net']
    return {
        'trades': sorted(trades, key=lambda t: t['date'], reverse=True),
        'count': len(counted),
        'indep_count': len(indep),
        'chain_items': chain_items,
        'chains_settled': sum(1 for c in chain_items if c['settled']),
        'chains_open': sum(1 for c in chain_items if not c['settled']),
        'member': member,
        'total_pnl': sum(t['pnl_net'] for t in trades),  # 现金口径不变
        'win_rate': (len(wins) / len(counted) * 100) if counted else 0.0,
        'avg_pnl': (sum(counted) / len(counted)) if counted else 0.0,
        'max_win': max(counted) if counted else 0.0,
        'max_loss': min(counted) if counted else 0.0,
        'by_underlying': by_underlying,
    }


def build_history_section(stats):
    """生成'历史战绩'HTML区块（含展期链归并展示）"""
    if not stats:
        return ""
    pnl_class = 'profit' if stats['total_pnl'] >= 0 else 'loss'
    underlying_line = ' · '.join(
        f"{name}: {u['count']}笔 {'+' if u['pnl'] >= 0 else ''}¥{u['pnl']:,.0f}"
        for name, u in sorted(stats['by_underlying'].items()))

    def sign_cls(v):
        return f"<span class=\"{'profit' if v >= 0 else 'loss'}\">{'+' if v >= 0 else ''}¥{v:,.0f}</span>"

    # ---- 展期链区块（每期一行明细 + 链合计；未了结的链标进行中不计胜率） ----
    # 2026-12-03: 已了结的链收进折叠块(随时间递增), 进行中的链保持展开(需要盯)
    def _chain_block(c):
        ids_str = '→'.join(f"#{i}" for i in c['ids'])
        state = ('已了结, 计入胜率' if c['settled'] else '⏳进行中, 不计胜率')
        state_cls = 'neutral' if c['settled'] else 'highlight'
        rows = ""
        for idx, p in enumerate(c['periods'], 1):
            kind_lbl = '已实现' if p['kind'] == 'realized' else ('浮动' if p['kind'] == 'floating' else '已实现+浮动')
            rows += f"""
                <tr>
                    <td>第{idx}期 #{p['id']}</td>
                    <td>{p['desc']}</td>
                    <td>{p['price_str']}</td>
                    <td>{kind_lbl}</td>
                    <td>{sign_cls(p['pnl'])}</td>
                </tr>"""
        float_str = sign_cls(c['floating']) if c['floating'] is not None else '—'
        return f"""
            <div style="margin:12px 0;padding:10px;background:rgba(255,255,255,0.03);border-radius:8px">
                <div style="font-size:13px;margin-bottom:6px">🔄 展期链 {ids_str}（展期{c['rolls']}次）
                    <span class="{state_cls}" style="margin-left:8px">{state}</span></div>
                <table class="delivery-table">
                    <thead><tr><th>期数</th><th>合约</th><th>价格</th><th>口径</th><th>盈亏</th></tr></thead>
                    <tbody>{rows}
                        <tr>
                            <td colspan="2"><b>链合计</b></td>
                            <td colspan="2">已实现{sign_cls(c['realized'])} + 浮动 {float_str}</td>
                            <td><b>{sign_cls(c['total'])}</b></td>
                        </tr>
                    </tbody>
                </table>
            </div>"""

    all_chains = stats.get('chain_items', [])
    active_chains = [c for c in all_chains if not c['settled']]
    settled_chains = [c for c in all_chains if c['settled']]
    chain_html = "".join(_chain_block(c) for c in active_chains)
    if settled_chains:
        settled_chain_inner = "".join(_chain_block(c) for c in settled_chains)
        chain_html += f"""
            <details class="settled-block" style="margin:8px 0">
                <summary>已了结展期链 {len(settled_chains)} 条 — 点击展开</summary>
                {settled_chain_inner}
            </details>"""

    recent_rows = ""
    ACTION_LABEL = {'close_short_leg': '平卖腿', 'close_position': '整组平仓', 'close_short_put': '平卖Put', 'close': '平仓', 'expired_worthless': '到期归零', 'exercised': '被行权'}
    member = stats.get('member', {})
    shown = 0
    for t in stats['trades']:
        if shown >= 5:
            break
        if t['position_id'] in member:
            continue  # 展期链流水已在链区块展示, 不再重复进"最近5笔"
        t_class = 'profit' if t['pnl_net'] >= 0 else 'loss'
        label = f"{t.get('underlying_name','')} {ACTION_LABEL.get(t.get('action'), t.get('action',''))} {t['strike']}{t.get('option_type','')[:1].upper()}"
        recent_rows += f"""
                <tr>
                    <td>{t['date']}</td>
                    <td>{label}</td>
                    <td>{t['open_price']:.4f} → {t['close_price']:.4f} ×{t['lots']}</td>
                    <td class="{t_class}">{'+' if t['pnl_net'] >= 0 else ''}¥{t['pnl_net']:,.0f}</td>
                </tr>"""
        shown += 1

    count_note = ''
    if stats.get('chain_items'):
        count_note = (f"<div class=\"delivery-note\">笔数口径: 独立平仓{stats['indep_count']}笔"
                      f" + 已了结展期链{stats['chains_settled']}条; 进行中展期链{stats['chains_open']}条不计入胜率</div>")

    return f"""
        <div class="delivery-section">
            <h3>📜 历史战绩（已实现平仓）</h3>
            <div class="metrics-grid" style="margin-bottom:12px">
                <div class="metric">
                    <div class="label">累计平仓(逻辑交易)</div>
                    <div class="value">{stats['count']}笔</div>
                </div>
                <div class="metric">
                    <div class="label">累计已实现盈亏(现金)</div>
                    <div class="value {pnl_class}">{'+' if stats['total_pnl'] >= 0 else ''}¥{stats['total_pnl']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">胜率(已了结)</div>
                    <div class="value">{stats['win_rate']:.0f}%</div>
                </div>
                <div class="metric">
                    <div class="label">平均单笔</div>
                    <div class="value {'profit' if stats['avg_pnl'] >= 0 else 'loss'}">{'+' if stats['avg_pnl'] >= 0 else ''}¥{stats['avg_pnl']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">最大单笔盈利</div>
                    <div class="value profit">+¥{stats['max_win']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">最大单笔亏损</div>
                    <div class="value {'loss' if stats['max_loss'] < 0 else 'neutral'}">{'+' if stats['max_loss'] >= 0 else ''}¥{stats['max_loss']:,.0f}</div>
                </div>
            </div>
            {count_note}
            {chain_html}
            <div class="delivery-note" style="margin-bottom:10px">按标的: {underlying_line}（盈亏为净额, 已扣交易成本）</div>
            <table class="delivery-table">
                <thead>
                    <tr><th>日期</th><th>交易</th><th>开→平 ×手数</th><th>净盈亏</th></tr>
                </thead>
                <tbody>{recent_rows}
                </tbody>
            </table>
            <div class="delivery-note">最近5笔独立平仓 · 完整流水见 data/trades.json</div>
        </div>
"""


def build_roll_chain_info(positions_data):
    """展期链角标信息 {pos_id: {ids, idx(1-based期数), rolls, total(链合计=已实现+浮动), settled,
    prior_realized(链尾之前各期已实现合计), tail_id}}。
    链合计用 calc_position_option_pnl 逐期求和（closed期按平仓价锁定扣费, 与trades.json口径一致;
    open期含浮动）。prior_realized 供链口径盈亏平衡计算（2026-12-08）。"""
    chains, _ = build_roll_chains(positions_data)
    info = {}
    for head, ch in chains.items():
        total = sum(calc_position_option_pnl(pos) for pos in ch['positions'])
        settled = ch['tail']['status'] != 'open'
        prior_realized = sum(calc_position_option_pnl(pos) for pos in ch['positions'][:-1])
        for idx, pid in enumerate(ch['ids'], 1):
            info[pid] = {'ids': ch['ids'], 'idx': idx, 'rolls': len(ch['ids']) - 1,
                         'total': total, 'settled': settled,
                         'prior_realized': prior_realized, 'tail_id': ch['tail']['id']}
    return info


def apply_chain_breakeven(analysis, pos, roll_info):
    """链尾持仓的盈亏平衡改用整链口径（2026-12-08用户要求：roll几次后单期口径会误判整链盈亏）。
    卖Put链尾: 链盈亏平衡 = 行权价 − 本期权利金 − 链上此前各期已实现盈亏/每股
    （此前亏损为负 → 平衡点上移；此前盈利 → 下移）。
    只对 short_put 链尾生效（当前唯一链型）；同时刷新 delivery_cost/safety_margin/status。"""
    r = roll_info.get(pos['id'])
    if not r or pos['id'] != r['tail_id'] or pos['type'] != 'short_put':
        return analysis
    if pos['status'] not in ('open', 'pending_delivery'):
        return analysis
    units = pos['lots'] * pos['contract_multiplier']
    per_unit_prior = r['prior_realized'] / units
    chain_be = pos['strike'] - pos['legs']['short']['open_price'] - per_unit_prior
    analysis['breakeven_single'] = analysis['breakeven']
    analysis['breakeven'] = chain_be
    analysis['delivery_cost'] = chain_be
    analysis['chain_applied'] = True
    analysis['chain_prior_realized'] = r['prior_realized']
    etf_price = pos['current_prices']['underlying']
    analysis['safety_margin'] = (etf_price - chain_be) / etf_price * 100
    strike = pos['strike']
    if etf_price >= strike:
        analysis['status'] = f"✅ 虚值安全区(ETF≥{strike}) [链口径平衡{chain_be:.4f}]"
    elif etf_price >= chain_be:
        analysis['status'] = f"⚠️ 进入实值但未破链口径盈亏平衡({chain_be:.4f}≤ETF<{strike})"
    else:
        analysis['status'] = f"❌ 已跌破链口径盈亏平衡(ETF<{chain_be:.4f}, 单期口径{analysis['breakeven_single']:.4f})"
    return analysis


def calc_position_option_pnl(pos):
    """单个组合的权利金盈亏(已实现+浮动)。
    - open: 期权腿按现价估值(浮动)
    - pending_delivery/expired/exercised: 按结算价(settlement_price, 归零=0)锁定已实现
    - 已平仓腿按 close_price 锁定, 并扣平仓手续费(7元/手)
    """
    lots = pos['lots']
    mult = pos['contract_multiplier']
    open_mult = pos.get('open_multiplier', mult)  # 除息调整合约: 开仓权利金按原乘数(2026-12-03)
    settled = pos['status'] in ('expired', 'pending_delivery', 'exercised')
    if pos['type'] in ('short_put', 'covered_call'):
        leg = pos['legs']['short']
        if pos['status'] == 'closed':
            # 已平仓: 按平仓价锁定, 扣平仓手续费(7元/手)
            return (leg['open_price'] * open_mult - leg['close_price'] * mult) * lots - 7.0 * lots
        eff_price = leg.get('settlement_price', 0.0) if settled else leg['current_price']
        return (leg['open_price'] * open_mult - eff_price * mult) * lots
    long_leg = pos['legs']['long']
    short_leg = pos['legs']['short']
    long_eff = long_leg.get('settlement_price', 0.0) if settled else long_leg['current_price']
    pnl = (long_eff - long_leg['open_price']) * lots * mult
    if long_leg.get('status') == 'closed':
        pnl -= 7.0 * lots
    if short_leg.get('status') == 'closed':
        pnl += (short_leg['open_price'] - short_leg['close_price']) * lots * mult
        pnl -= 7.0 * lots
    else:
        pnl += (short_leg['open_price'] - short_leg['current_price']) * lots * mult
    return pnl


def build_price_map(positions_data):
    """各标的最新ETF价 {underlying_code: price}"""
    pm = {}
    times = {}
    for p in positions_data['positions']:
        cp = p.get('current_prices')
        if cp:
            k = p['underlying']
            if k not in times or cp['update_time'] > times[k]:
                pm[k] = cp['underlying']
                times[k] = cp['update_time']
    return pm


def calculate_portfolio_summary(positions_data):
    """三口径盈亏汇总: ①权利金盈亏 ②接货后盈亏 ③总体盈亏
    - 权利金盈亏: 全部期权腿现金流(已实现+浮动, 含平仓手续费)
    - 接货后盈亏: 正股持仓(市价买入 + 预期/已行权接货)的 (现价-成本)×股数
      行权接货的成本用行权价(权利金已计入口径①, 不重复计)
    - 总体 = ① + ②
    """
    price_map = build_price_map(positions_data)
    # ① 权利金
    opt_items = []
    opt_total = 0.0
    for pos in positions_data['positions']:
        if pos['status'] not in ('open', 'pending_delivery', 'expired', 'exercised', 'closed'):
            continue
        pnl = calc_position_option_pnl(pos)
        opt_total += pnl
        uname = pos.get('underlying_name', pos['underlying'])
        if pos['type'] == 'short_put':
            desc = f"#{pos['id']} {uname} 卖Put {pos['strike']} ({pos['expiry']})"
        elif pos['type'] == 'covered_call':
            desc = f"#{pos['id']} {uname} 备兑卖Call {pos['strike']} ({pos['expiry']})"
        else:
            desc = f"#{pos['id']} {uname} {pos['long_strike']}/{pos['short_strike']}价差 ({pos['expiry']})"
        st = {'open': '浮动', 'pending_delivery': '待行权结算', 'expired': '到期归零', 'exercised': '被行权(权利金锁定)', 'closed': '已平仓(锁定)'}[pos['status']]
        opt_items.append({'desc': desc, 'pnl': pnl, 'state': st,
                          'settled': pos['status'] in ('closed', 'expired', 'exercised')})
    # ② 接货
    dlv_items = []
    dlv_total = 0.0
    for h in positions_data.get('stock_holdings', []):
        cur = price_map.get(h['underlying'])
        pnl = (cur - h['cost']) * h['shares'] if cur is not None else None
        if pnl is not None:
            dlv_total += pnl
        dlv_items.append({
            'desc': (f"{h['underlying_name']} 行权接货 ({h['open_date']})" if h.get('source') == 'exercise'
                     else f"{h['underlying_name']} 市价买入 ({h['open_date']})"),
            'shares': h['shares'], 'cost': h['cost'], 'net_cost': h['cost'],
            'current': cur, 'pnl': pnl, 'state': '持有中'})
    for pos in positions_data['positions']:
        if pos['status'] == 'pending_delivery' and pos['type'] == 'short_put':
            cur = price_map.get(pos['underlying'])
            shares = pos['lots'] * pos['contract_multiplier']
            strike = pos['strike']
            prem = pos['legs']['short']['open_price']
            pnl = (cur - strike) * shares if cur is not None else None
            if pnl is not None:
                dlv_total += pnl
            dlv_items.append({
                'desc': f"#{pos['id']} {pos.get('underlying_name','')} Put{strike} 行权接货 ({pos['expiry']})",
                'shares': shares, 'cost': strike, 'net_cost': strike - prem,
                'current': cur, 'pnl': pnl, 'state': '待交割'})
    return {
        'option_pnl': opt_total, 'option_items': opt_items,
        'delivery_pnl': dlv_total, 'delivery_items': dlv_items,
        'total_pnl': opt_total + dlv_total,
    }


def build_portfolio_summary_html(summary):
    """生成'盈亏三口径'HTML区块"""
    def cls(v):
        return 'profit' if v >= 0 else 'loss'
    def sign(v):
        return f"{'+' if v >= 0 else ''}¥{v:,.0f}"
    opt_rows = ""
    settled_opt_rows = ""
    for it in summary['option_items']:
        row = f"""
                <tr><td>{it['desc']}</td><td>{it['state']}</td><td class="{cls(it['pnl'])}">{sign(it['pnl'])}</td></tr>"""
        if it.get('settled'):
            settled_opt_rows += row
        else:
            opt_rows += row
    n_settled = sum(1 for it in summary['option_items'] if it.get('settled'))
    settled_opt_html = ""
    if n_settled:
        settled_opt_html = f"""
            <details class="settled-block" style="margin:8px 0">
                <summary>已了结组合明细 {n_settled} 笔 — 点击展开</summary>
                <table class="delivery-table">
                    <thead><tr><th>组合</th><th>状态</th><th>盈亏</th></tr></thead>
                    <tbody>{settled_opt_rows}
                    </tbody>
                </table>
            </details>"""
    dlv_rows = ""
    for it in summary['delivery_items']:
        pnl_str = sign(it['pnl']) if it['pnl'] is not None else '—'
        pcls = cls(it['pnl']) if it['pnl'] is not None else 'neutral'
        cur_str = f"{it['current']:.3f}" if it['current'] is not None else '—'
        dlv_rows += f"""
                <tr><td>{it['desc']}</td><td>{it['shares']:,}股</td><td>{it['cost']:.3f}</td><td>{it['net_cost']:.4f}</td><td>{cur_str}</td><td>{it['state']}</td><td class="{pcls}">{pnl_str}</td></tr>"""
    return f"""
        <div class="delivery-section">
            <h3>📊 盈亏三口径汇总</h3>
            <div class="metrics-grid" style="margin-bottom:12px">
                <div class="metric">
                    <div class="label">① 权利金盈亏 (期权腿, 已实现+浮动)</div>
                    <div class="value {cls(summary['option_pnl'])}" style="font-size:20px">{sign(summary['option_pnl'])}</div>
                </div>
                <div class="metric">
                    <div class="label">② 接货后盈亏 (正股, 浮动)</div>
                    <div class="value {cls(summary['delivery_pnl'])}" style="font-size:20px">{sign(summary['delivery_pnl'])}</div>
                </div>
                <div class="metric">
                    <div class="label">③ 总体盈亏 (①+②)</div>
                    <div class="value {cls(summary['total_pnl'])}" style="font-size:22px">{sign(summary['total_pnl'])}</div>
                </div>
            </div>
            <h3 style="font-size:13px;color:#aaa;margin:10px 0 6px">① 权利金明细</h3>
            <table class="delivery-table">
                <thead><tr><th>组合</th><th>状态</th><th>盈亏</th></tr></thead>
                <tbody>{opt_rows}
                </tbody>
            </table>
            {settled_opt_html}
            <h3 style="font-size:13px;color:#aaa;margin:14px 0 6px">② 接货明细（行权接货成本=行权价，权利金已在口径①计入不重复）</h3>
            <table class="delivery-table">
                <thead><tr><th>持仓</th><th>股数</th><th>接货价</th><th>净成本(扣权利金)</th><th>现价</th><th>状态</th><th>盈亏</th></tr></thead>
                <tbody>{dlv_rows}
                </tbody>
            </table>
            <div class="delivery-note">待交割 = 到期实值预期被行权, E+1 交割确认; 净成本列仅作参考(权利金盈亏单独列示于口径①)</div>
        </div>
"""


def generate_html_report(positions_data):
    """生成HTML报告"""
    # 多标的: 按 underlying 分组, 各取最新行情
    underlying_prices = {}
    for p in positions_data['positions']:
        if p.get('current_prices'):
            key = p['underlying']
            cur = underlying_prices.get(key)
            if not cur or p['current_prices']['update_time'] > cur['update_time']:
                underlying_prices[key] = {
                    'name': p.get('underlying_name', key),
                    'price': p['current_prices']['underlying'],
                    'update_time': p['current_prices']['update_time'],
                }
    timestamp = max(u['update_time'] for u in underlying_prices.values())
    etf_line = ' · '.join(f"{u['name']}({k}) ¥{u['price']:.3f}"
                          for k, u in sorted(underlying_prices.items()))
    
    # 计算每个组合的盈亏
    analyses = []
    total_open = 0
    total_current = 0
    total_pnl = 0
    
    ACTIVE_STATUS = ('open', 'pending_delivery', 'expired', 'exercised', 'closed')
    STATUS_BADGE = {'pending_delivery': '⏳ 待行权交割', 'expired': '🔚 到期归零', 'exercised': '✅ 已行权交割', 'closed': '💰 已平仓'}
    roll_info = build_roll_chain_info(positions_data)

    def _roll_badge(pid):
        r = roll_info.get(pid)
        if not r:
            return ''
        ids_str = '→'.join(f"#{i}" for i in r['ids'])
        if r['settled']:
            return f"<span class=\"badge\">🔄 展期链{ids_str} 第{r['idx']}期 链合计{'+' if r['total'] >= 0 else ''}¥{r['total']:,.0f}</span>"
        tail_mark = '(链尾)' if r['idx'] == len(r['ids']) else f"(已展期至#{r['ids'][r['idx']]})"
        return f"<span class=\"badge\">🔄 展期链{ids_str} 第{r['idx']}期{tail_mark} 链合计{'+' if r['total'] >= 0 else ''}¥{r['total']:,.0f} ⏳</span>"

    import copy as _copy
    for pos in positions_data['positions']:
        if pos['status'] in ACTIVE_STATUS:
            # 到期结算组合: 卡片展示用结算价替换市价, 并挂状态角标
            if pos['status'] in ('expired', 'pending_delivery', 'exercised'):
                pos = _copy.deepcopy(pos)
                for leg in pos['legs'].values():
                    if 'settlement_price' in leg and leg.get('status') != 'closed':
                        leg['current_price'] = leg['settlement_price']
            elif pos['status'] == 'closed':
                # 已平仓组合: 卡片按平仓价锁定
                pos = _copy.deepcopy(pos)
                for leg in pos['legs'].values():
                    if leg.get('status') == 'closed':
                        leg['current_price'] = leg['close_price']
            analysis = calculate_pnl(pos)
            apply_chain_breakeven(analysis, pos, roll_info)
            analysis['position'] = pos
            analysis['status_badge'] = STATUS_BADGE.get(pos['status'], '')
            analysis['roll_badge'] = _roll_badge(pos['id'])
            analyses.append(analysis)
            total_open += analysis['open_value']
            total_current += analysis['current_value']
            total_pnl += analysis['pnl']
    
    # 盈亏三口径汇总（权利金 / 接货 / 总体）
    portfolio_summary = calculate_portfolio_summary(positions_data)
    portfolio_section = build_portfolio_summary_html(portfolio_summary)
    
    # 按到期日汇总接货额度 (行权买入正股所需现金, 不含已付权利金)
    # 价差: S到期落在[K1,K2)时行权K1腿接货, 需 K1×lots×multiplier
    delivery_by_expiry = {}
    for a in analyses:
        pos = a['position']
        if pos['status'] != 'open':
            continue  # 待行权/已到期组合已进"接货明细", 不再占接货额度
        uname = pos.get('underlying_name', pos['underlying'])
        if pos['type'] == 'bull_call_spread':
            cash_needed = pos['long_strike'] * pos['lots'] * pos['contract_multiplier']
            if pos['legs']['short'].get('status') == 'closed':
                label = f"{uname} 单腿买Call {pos['long_strike']}×{pos['lots']}组(卖腿已平)"
            else:
                label = f"{uname} {pos['long_strike']}/{pos['short_strike']}价差×{pos['lots']}组"
        elif pos['type'] == 'short_put':
            cash_needed = pos['strike'] * pos['lots'] * pos['contract_multiplier']
            label = f"{uname} 卖Put {pos['strike']}×{pos['lots']}手"
        else:
            continue
        entry = delivery_by_expiry.setdefault(pos['expiry'], {'cash': 0, 'positions': []})
        entry['cash'] += cash_needed
        entry['positions'].append(label)
    
    delivery_rows = ""
    delivery_total = 0
    for expiry in sorted(delivery_by_expiry):
        e = delivery_by_expiry[expiry]
        delivery_total += e['cash']
        delivery_rows += f"""
            <tr>
                <td>{expiry}</td>
                <td>{', '.join(e['positions'])}</td>
                <td class="highlight">¥{e['cash']:,.0f}</td>
            </tr>"""
    if delivery_rows:
        delivery_rows += f"""
            <tr>
                <td><b>合计</b></td>
                <td></td>
                <td class="highlight"><b>¥{delivery_total:,.0f}</b></td>
            </tr>"""
    
    # 生成HTML
    history_section = build_history_section(load_trades_stats(positions_data))
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>期权组合跟踪报告</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #0f0c29 0%, #302b63 50%, #24243e 100%);
            color: #e0e0e0;
            min-height: 100vh;
            padding: 20px;
        }}
        .container {{ max-width: 1000px; margin: 0 auto; }}
        
        .header {{
            text-align: center;
            padding: 30px 20px;
            background: rgba(255,255,255,0.05);
            border-radius: 16px;
            margin-bottom: 20px;
            border: 1px solid rgba(255,215,0,0.2);
        }}
        .header h1 {{
            font-size: 28px;
            background: linear-gradient(90deg, #ffd700, #ffed4e);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            margin-bottom: 10px;
        }}
        .header .subtitle {{
            color: #aaa;
            font-size: 14px;
        }}
        .header .etf-price {{
            font-size: 42px;
            font-weight: bold;
            color: #ffd700;
            margin: 15px 0;
        }}
        .header .update-time {{
            color: #888;
            font-size: 12px;
        }}
        
        .summary-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 15px;
            margin-bottom: 20px;
        }}
        .summary-card {{
            background: rgba(255,255,255,0.08);
            border-radius: 12px;
            padding: 20px;
            text-align: center;
            border: 1px solid rgba(255,255,255,0.1);
        }}
        .summary-card .label {{
            color: #aaa;
            font-size: 12px;
            text-transform: uppercase;
            margin-bottom: 8px;
        }}
        .summary-card .value {{
            font-size: 24px;
            font-weight: bold;
        }}
        .summary-card .value.profit {{ color: #4ade80; }}
        .summary-card .value.loss {{ color: #f87171; }}
        .summary-card .value.neutral {{ color: #fbbf24; }}
        
        .position-card {{
            background: rgba(255,255,255,0.06);
            border-radius: 16px;
            padding: 25px;
            margin-bottom: 20px;
            border: 1px solid rgba(255,215,0,0.15);
        }}
        .position-card h2 {{
            color: #ffd700;
            font-size: 20px;
            margin-bottom: 15px;
            display: flex;
            align-items: center;
            gap: 10px;
            flex-wrap: wrap;
        }}
        .position-card h2 .badge {{
            background: rgba(255,215,0,0.2);
            color: #ffd700;
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 12px;
        }}
        
        .legs-section {{
            background: rgba(0,0,0,0.2);
            border-radius: 12px;
            padding: 15px;
            margin-bottom: 20px;
        }}
        .legs-section h3 {{
            color: #aaa;
            font-size: 14px;
            margin-bottom: 12px;
        }}
        .legs-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }}
        .legs-table th {{
            background: rgba(255,215,0,0.1);
            color: #ffd700;
            padding: 10px;
            text-align: left;
            font-weight: 600;
        }}
        .legs-table td {{
            padding: 8px 10px;
            border-bottom: 1px solid rgba(255,255,255,0.05);
        }}
        .legs-table .direction-buy {{ color: #4ade80; }}
        .legs-table .direction-sell {{ color: #f87171; }}
        .legs-table .price-change {{ font-size: 11px; margin-left: 5px; }}
        .legs-table .price-up {{ color: #4ade80; }}
        .legs-table .price-down {{ color: #f87171; }}
        
        .metrics-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            gap: 12px;
            margin-bottom: 20px;
        }}
        .metric {{
            background: rgba(0,0,0,0.3);
            padding: 12px;
            border-radius: 8px;
        }}
        .metric .label {{
            color: #888;
            font-size: 11px;
            margin-bottom: 4px;
        }}
        .metric .value {{
            font-size: 16px;
            font-weight: 600;
        }}
        
        .milestones {{
            background: rgba(74,222,128,0.1);
            border: 1px solid rgba(74,222,128,0.3);
            border-radius: 8px;
            padding: 12px;
            margin-bottom: 15px;
        }}
        .milestones .milestone-item {{
            color: #4ade80;
            font-size: 13px;
            margin-bottom: 4px;
        }}
        .milestones .milestone-item:last-child {{
            margin-bottom: 0;
        }}
        
        .suggestions {{
            background: rgba(251,191,36,0.1);
            border: 1px solid rgba(251,191,36,0.3);
            border-radius: 8px;
            padding: 15px;
            margin-top: 15px;
        }}
        .suggestions h4 {{
            color: #fbbf24;
            font-size: 14px;
            margin-bottom: 10px;
        }}
        .suggestions .suggestion-item {{
            font-size: 13px;
            margin-bottom: 6px;
            color: #e0e0e0;
        }}
        .suggestions .suggestion-item:last-child {{
            margin-bottom: 0;
        }}
        
        .footer {{
            text-align: center;
            padding: 20px;
            color: #666;
            font-size: 12px;
        }}

        .settled-block {{
            margin: 24px 0 8px;
            border: 1px dashed rgba(255,255,255,0.18);
            border-radius: 12px;
            background: rgba(255,255,255,0.02);
        }}
        .settled-block > summary {{
            cursor: pointer;
            padding: 14px 18px;
            font-size: 14px;
            color: #9ca3af;
            font-weight: 600;
            list-style: none;
            user-select: none;
        }}
        .settled-block > summary::-webkit-details-marker {{ display: none; }}
        .settled-block > summary::before {{
            content: '▶ ';
            color: #fbbf24;
            font-size: 11px;
        }}
        .settled-block[open] > summary::before {{ content: '▼ '; }}
        .settled-block > summary:hover {{ color: #e0e0e0; }}
        .settled-block .position-card {{ opacity: 0.82; }}

        .delivery-section {{
            background: rgba(255,255,255,0.05);
            border: 1px solid rgba(255,255,255,0.1);
            border-radius: 12px;
            padding: 18px;
            margin-bottom: 20px;
        }}
        .delivery-section h3 {{
            font-size: 15px;
            color: #e0e0e0;
            margin-bottom: 12px;
        }}
        .delivery-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }}
        .delivery-table th {{
            text-align: left;
            color: #aaa;
            font-weight: normal;
            padding: 6px 10px;
            border-bottom: 1px solid rgba(255,255,255,0.1);
        }}
        .delivery-table td {{
            padding: 8px 10px;
            color: #e0e0e0;
            border-bottom: 1px solid rgba(255,255,255,0.05);
        }}
        .delivery-table .highlight {{
            color: #fbbf24;
            font-weight: bold;
        }}
        .delivery-note {{
            margin-top: 10px;
            font-size: 12px;
            color: #888;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>🏠 期权组合跟踪报告</h1>
            <div class="subtitle">牛市价差 / 卖出Put</div>
            <div class="etf-price" style="font-size:26px">{etf_line}</div>
            <div class="update-time">更新时间: {timestamp}</div>
        </div>
        
        <div class="summary-grid">
            <div class="summary-card">
                <div class="label">总投入</div>
                <div class="value neutral">¥{total_open:,.0f}</div>
            </div>
            <div class="summary-card">
                <div class="label">当前价值</div>
                <div class="value neutral">¥{total_current:,.0f}</div>
            </div>
            <div class="summary-card">
                <div class="label">浮动盈亏</div>
                <div class="value {'profit' if total_pnl >= 0 else 'loss'}">
                    {'+' if total_pnl >= 0 else ''}¥{total_pnl:,.0f}
                </div>
            </div>
        </div>
{portfolio_section}
        <div class="delivery-section">
            <h3>💰 接货额度提示（按到期日，行权买入正股所需现金）</h3>
            <table class="delivery-table">
                <thead>
                    <tr><th>到期日</th><th>持仓</th><th>需备现金</th></tr>
                </thead>
                <tbody>{delivery_rows}
                </tbody>
            </table>
            <div class="delivery-note">额度上限由人工判断，此处仅提示各到期日若被指派/主动行权接货所需准备的现金</div>
        </div>
{history_section}"""
    
    # 正股批次持股数(除息调整合约交割缺口检查, 2026-12-03)
    stock_held_map = {h['id']: h['shares'] for h in positions_data.get('stock_holdings', [])}
    # 卡片分组(2026-12-03用户要求): 活跃(open/pending_delivery)正常展示,
    # 已了结(closed/expired/exercised)收进折叠块, 防报告随时间无限变长
    SETTLED_STATUS = ('closed', 'expired', 'exercised')
    active_list = [a for a in analyses if a['position']['status'] not in SETTLED_STATUS]
    settled_list = [a for a in analyses if a['position']['status'] in SETTLED_STATUS]
    ordered_analyses = active_list + settled_list
    for _card_idx, a in enumerate(ordered_analyses):
        if _card_idx == len(active_list) and settled_list:
            settled_pnl_sum = sum(x['pnl'] for x in settled_list)
            html += f"""
        <details class="settled-block">
            <summary>📦 已了结持仓 {len(settled_list)} 个（已平仓/到期归零/已行权，合计{'+' if settled_pnl_sum >= 0 else ''}¥{settled_pnl_sum:,.0f}）— 点击展开复盘</summary>
"""
        pos = a['position']
        pnl_class = 'profit' if a['pnl'] >= 0 else 'loss'
        
        # 生成建议
        suggestions = generate_suggestion(a, pos)
        # 除息调整合约: 置顶提示合约变化+交割缺口 (2026-12-03, 50ETF实操)
        if pos.get('adjustment'):
            adj = pos['adjustment']
            need = pos['lots'] * pos['contract_multiplier']
            held_sh = stock_held_map.get(pos.get('covered_holding'), 0)
            gap_txt = ''
            if pos['type'] == 'covered_call' and held_sh and need > held_sh and pos['status'] in ('open', 'pending_delivery'):
                gap_txt = f" 被行权需交付{need:,}股 > 持有{held_sh:,}股, 缺{need-held_sh:,}股, 到期前须补买或部分平仓!"
            suggestions.insert(0, f"⚠️除息调整合约: 原{adj['original_strike']}×{adj['original_multiplier']}份 → {adj['new_strike']}A×{adj['new_multiplier']}份({adj.get('new_name','')})。{gap_txt}")
        held_badge = f"<span class=\"badge\">已持{a['held_days']}天</span>" if a.get('held_days') is not None else ""
        
        if pos['type'] in ('short_put', 'covered_call'):
            # 卖出单腿卡片（卖Put / 备兑卖Call）
            is_cc = pos['type'] == 'covered_call'
            short_leg = pos['legs']['short']
            short_change = ((short_leg['current_price'] - short_leg['open_price']) / short_leg['open_price']) * 100
            # 卖方: 价格上涨=不利 → 颜色反转
            change_class = 'price-down' if short_change >= 0 else 'price-up'
            uname = pos.get('underlying_name', pos['underlying'])
            status_badge = f"<span class=\"badge\">{a.get('status_badge')}</span>" if a.get('status_badge') else ""
            roll_badge = a.get('roll_badge', '')
            adj_badge = ''
            if pos.get('adjustment'):
                adj = pos['adjustment']
                adj_badge = (f"<span class=\"badge\" style=\"background:#8b5a00\">⚠️除息调整 {adj['original_strike']}→{adj['new_strike']}A "
                             f"单位{adj['new_multiplier']}</span>")
            strategy_label = f"备兑卖Call {pos['strike']}" if is_cc else f"卖出Put {pos['strike']}"
            leg_label = "卖出Call" if is_cc else "卖出Put"
            cost_label = "出货价(行权)" if is_cc else "接货成本"
            if a.get('chain_applied'):
                cost_label = "接货成本(整链口径)"
            capital_label = "正股市值占用" if is_cc else "保证金占用"
            safety_label = "距被行权空间" if is_cc else "安全距离"
            html += f"""
        <div class="position-card">
            <h2>
                组合 #{pos['id']}
                <span class="badge">{uname}</span>
                <span class="badge">{strategy_label}</span>
                <span class="badge">{pos['expiry']} 到期</span>
                <span class="badge">剩{a['days_to_expiry']}天</span>
                <span class="badge">{pos['lots']}手</span>
                {held_badge}
                {status_badge}
                {adj_badge}
                {roll_badge}
            </h2>
            
            <div class="legs-section">
                <h3>持仓明细</h3>
                <table class="legs-table">
                    <thead>
                        <tr>
                            <th>方向</th>
                            <th>行权价</th>
                            <th>开仓价</th>
                            <th>当前价</th>
                            <th>变化</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td class="direction-sell">{leg_label}</td>
                            <td>{short_leg['strike']:.2f}</td>
                            <td>{short_leg['open_price']:.4f}</td>
                            <td>{short_leg['current_price']:.4f}</td>
                            <td>
                                <span class="price-change {change_class}">
                                    {'+' if short_change >= 0 else ''}{short_change:.1f}%
                                </span>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
            
            <div class="metrics-grid">
                <div class="metric">
                    <div class="label">权利金收入</div>
                    <div class="value">¥{a['open_value']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">当前平仓成本</div>
                    <div class="value">¥{a['current_value']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">浮动盈亏</div>
                    <div class="value {pnl_class}">{'+' if a['pnl'] >= 0 else ''}¥{a['pnl']:,.0f} ({a['pnl_pct']:+.1f}%)</div>
                </div>
                <div class="metric">
                    <div class="label">{cost_label}</div>
                    <div class="value">¥{a['delivery_cost']:.4f}</div>
                </div>
                <div class="metric">
                    <div class="label">{safety_label}</div>
                    <div class="value {'profit' if a['safety_margin'] >= 5 else 'loss' if a['safety_margin'] < 0 else 'neutral'}">{a['safety_margin']:+.1f}%</div>
                </div>
                <div class="metric">
                    <div class="label">最大收益</div>
                    <div class="value profit">¥{a['max_profit']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">理论最大收租收益率</div>
                    <div class="value profit">{a['max_return_pct']:.1f}%{f" · 年化{a['max_annual_return']:.0f}%" if a.get('max_annual_return') else ""}</div>
                </div>
                <div class="metric">
                    <div class="label">年化收益率(按{capital_label})</div>
                    <div class="value {pnl_class}">{a['annualized_return']:+.1f}%</div>
                </div>
                <div class="metric">
                    <div class="label">状态</div>
                    <div class="value" style="font-size:13px">{a['status']}</div>
                </div>
            </div>
{f'''            <div class="delivery-note">🔗 盈亏平衡按整链口径: 行权价 − 本期权利金 − 链上此前已实现盈亏摊薄({a['chain_prior_realized']:+,.0f}元 ÷ {pos['lots']*pos['contract_multiplier']:,}份 = {a['chain_prior_realized']/(pos['lots']*pos['contract_multiplier']):+.4f}/份); 单期口径为 {a['breakeven_single']:.4f}</div>''' if a.get('chain_applied') else ''}
"""
        else:
            # 牛市价差双腿卡片（卖出腿可能已平 → 单腿买Call）
            long_leg = pos['legs']['long']
            short_leg = pos['legs']['short']
            short_closed = short_leg.get('status') == 'closed'
            long_closed = long_leg.get('status') == 'closed'
            long_change = ((long_leg['current_price'] - long_leg['open_price']) / long_leg['open_price']) * 100
            short_change = ((short_leg.get('close_price', short_leg['current_price']) - short_leg['open_price']) / short_leg['open_price']) * 100
            strategy_badge = ("已了结(两腿均平)" if (short_closed and long_closed) else
                              f"单腿买Call {pos['long_strike']} (价差卖出腿已平)" if short_closed else
                              f"牛市价差 {pos['long_strike']}/{pos['short_strike']}")
            status_badge2 = f"<span class=\"badge\">{a.get('status_badge')}</span>" if a.get('status_badge') else ""
            roll_badge2 = a.get('roll_badge', '')
            
            html += f"""
        <div class="position-card">
            <h2>
                组合 #{pos['id']}
                <span class="badge">{pos.get('underlying_name', pos['underlying'])}</span>
                <span class="badge">{strategy_badge}</span>
                <span class="badge">{pos['expiry']} 到期</span>
                <span class="badge">剩{a['days_to_expiry']}天</span>
                <span class="badge">{pos['lots']}组</span>
                {held_badge}
                {status_badge2}
                {roll_badge2}
            </h2>
"""
            # 卖出腿行（已平显示平仓标记）
            if short_closed:
                short_row_html = f"""                        <tr>
                            <td class="direction-sell">卖出(已平)</td>
                            <td>{short_leg['strike']:.2f}</td>
                            <td>{short_leg['open_price']:.4f}</td>
                            <td>平@{short_leg['close_price']:.4f}</td>
                            <td>
                                <span class="price-change price-up">
                                    {short_change:.1f}%
                                </span>
                            </td>
                        </tr>"""
            else:
                short_row_html = f"""                        <tr>
                            <td class="direction-sell">卖出</td>
                            <td>{short_leg['strike']:.2f}</td>
                            <td>{short_leg['open_price']:.4f}</td>
                            <td>{short_leg['current_price']:.4f}</td>
                            <td>
                                <span class="price-change {'price-up' if short_change >= 0 else 'price-down'}">
                                    {'+' if short_change >= 0 else ''}{short_change:.1f}%
                                </span>
                            </td>
                        </tr>"""
            
            max_profit_html = (f"<div class=\"value profit\">¥{a['max_profit']:,.0f}</div>"
                               if a['max_profit'] is not None else
                               "<div class=\"value neutral\">上不封顶(单腿)</div>")
            if a['max_return_pct'] is not None:
                annual_part = f" · 年化{a['max_annual_return']:.0f}%" if a.get('max_annual_return') else ""
                max_return_html = f"<div class=\"value profit\">{a['max_return_pct']:.1f}%{annual_part}</div>"
            else:
                max_return_html = "<div class=\"value neutral\">—</div>"
            
            html += f"""
            <div class="legs-section">
                <h3>持仓明细</h3>
                <table class="legs-table">
                    <thead>
                        <tr>
                            <th>方向</th>
                            <th>行权价</th>
                            <th>开仓价</th>
                            <th>当前价</th>
                            <th>变化</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td class="direction-buy">{'买入(已平)' if long_closed else '买入'}</td>
                            <td>{long_leg['strike']:.2f}</td>
                            <td>{long_leg['open_price']:.4f}</td>
                            <td>{'平@%.4f' % long_leg['close_price'] if long_closed else '%.4f' % long_leg['current_price']}</td>
                            <td>
                                <span class="price-change {'price-up' if long_change >= 0 else 'price-down'}">
                                    {'+' if long_change >= 0 else ''}{long_change:.1f}%
                                </span>
                            </td>
                        </tr>
{short_row_html}
                    </tbody>
                </table>
            </div>
            
            <div class="metrics-grid">
                <div class="metric">
                    <div class="label">开仓净支出</div>
                    <div class="value">¥{a['open_value']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">当前价值</div>
                    <div class="value">¥{a['current_value']:,.0f}</div>
                </div>
                <div class="metric">
                    <div class="label">{'盈亏(含已实现)' if short_closed else '浮动盈亏'}</div>
                    <div class="value {pnl_class}">{'+' if a['pnl'] >= 0 else ''}¥{a['pnl']:,.0f} ({a['pnl_pct']:+.1f}%)</div>
                </div>
                <div class="metric">
                    <div class="label">接货成本</div>
                    <div class="value">¥{a['delivery_cost']:.4f}</div>
                </div>
                <div class="metric">
                    <div class="label">盈亏平衡</div>
                    <div class="value">¥{a['breakeven']:.4f}</div>
                </div>
                <div class="metric">
                    <div class="label">安全距离</div>
                    <div class="value {'profit' if a['safety_margin'] >= 5 else 'loss' if a['safety_margin'] < 0 else 'neutral'}">{a['safety_margin']:+.1f}%</div>
                </div>
                <div class="metric">
                    <div class="label">最大收益</div>
                    {max_profit_html}
                </div>
                <div class="metric">
                    <div class="label">理论最大收租收益率</div>
                    {max_return_html}
                </div>
                <div class="metric">
                    <div class="label">年化收益率</div>
                    <div class="value {pnl_class}">{a['annualized_return']:+.1f}%</div>
                </div>
            </div>
"""
        
        # 盈利里程碑
        if a['profit_milestones']:
            html += """
            <div class="milestones">
"""
            for milestone in a['profit_milestones']:
                html += f"""                <div class="milestone-item">{milestone}</div>
"""
            html += """            </div>
"""
        
        # 操作建议
        html += f"""
            <div class="suggestions">
                <h4>💡 操作建议</h4>
"""
        for suggestion in suggestions:
            html += f"""                <div class="suggestion-item">{suggestion}</div>
"""
        html += """            </div>
        </div>
"""
    if settled_list:
        html += """        </details>
"""
    
    html += f"""
        <div class="footer">
            数据源: 新浪财经 · 更新时间: {timestamp}
        </div>
    </div>
</body>
</html>
"""
    return html

def run_analysis():
    """运行分析并生成报告"""
    # 加载持仓数据
    data_dir = Path(__file__).parent.parent / 'data'
    with open(data_dir / 'positions.json', 'r') as f:
        positions_data = json.load(f)

    # 价格新鲜度防御: positions.json 的价格时间戳必须来自当天最新链文件
    # (2026-12-03 教训: 日报cron漏跑update_positions.py, 报告用了30小时前的旧价)
    stale_warning = None
    latest_chain_ts = {}
    for pos in positions_data['positions']:
        cp = pos.get('current_prices')
        if cp:
            k = pos['underlying']
            if k not in latest_chain_ts or cp['update_time'] > latest_chain_ts[k]:
                latest_chain_ts[k] = cp['update_time']
    for u, ts in latest_chain_ts.items():
        chain_file = data_dir / ('option_chain_latest.json' if u == '588000' else f'option_chain_{u}_latest.json')
        if chain_file.exists():
            with open(chain_file) as f:
                chain_ts = json.load(f).get('timestamp', '')
            if ts < chain_ts:
                stale_warning = stale_warning or []
                stale_warning.append(f"{u}: positions.json={ts} 落后于链文件={chain_ts}")
    if stale_warning:
        print("⚠️ WARNING: 价格数据过期 — 请先运行 scripts/update_positions.py 再出报告！")
        for w in stale_warning:
            print(f"   {w}")

    # 生成HTML报告
    html = generate_html_report(positions_data)
    
    # 保存报告
    reports_dir = Path(__file__).parent.parent / 'reports'
    reports_dir.mkdir(exist_ok=True)
    
    report_path = reports_dir / 'latest.html'
    with open(report_path, 'w', encoding='utf-8') as f:
        f.write(html)
    
    # 打印摘要
    seen = {}
    for p in positions_data['positions']:
        if p.get('current_prices'):
            k = p['underlying']
            if k not in seen or p['current_prices']['update_time'] > seen[k]['current_prices']['update_time']:
                seen[k] = p
    for k in sorted(seen):
        p = seen[k]
        print(f"{p.get('underlying_name', k)}({k}) ETF价格: {p['current_prices']['underlying']}")
    print(f"报告已生成: {report_path}")
    print()
    
    total_pnl = 0
    import copy as _copy2
    ACTIVE_STATUS = ('open', 'pending_delivery', 'expired', 'exercised', 'closed')
    STATUS_MARK = {'pending_delivery': ' [⏳待行权交割]', 'expired': ' [🔚到期归零]', 'exercised': ' [✅已行权交割]', 'closed': ' [💰已平仓]'}
    roll_info = build_roll_chain_info(positions_data)
    # 正股批次持股数 {批次id: shares}, 用于除息调整合约交割缺口检查(2026-12-03)
    _stock_held = {h['id']: h['shares'] for h in positions_data.get('stock_holdings', [])}
    for pos in positions_data['positions']:
        if pos['status'] in ACTIVE_STATUS:
            raw_pos = pos
            if pos['status'] in ('expired', 'pending_delivery'):
                pos = _copy2.deepcopy(pos)
                for leg in pos['legs'].values():
                    if 'settlement_price' in leg and leg.get('status') != 'closed':
                        leg['current_price'] = leg['settlement_price']
            elif pos['status'] == 'closed':
                pos = _copy2.deepcopy(pos)
                for leg in pos['legs'].values():
                    if leg.get('status') == 'closed':
                        leg['current_price'] = leg['close_price']
            analysis = calculate_pnl(pos)
            apply_chain_breakeven(analysis, pos, roll_info)
            held = f", 已持{analysis['held_days']}天" if analysis.get('held_days') is not None else ""
            mark = STATUS_MARK.get(raw_pos['status'], '')
            if pos['type'] == 'short_put':
                print(f"组合#{pos['id']} ({pos.get('underlying_name','')} 卖Put {pos['strike']} {pos['expiry']}, {pos['lots']}手, 剩{analysis['days_to_expiry']}天{held}){mark}:")
                print(f"  权利金收入: ¥{analysis['open_value']:,.0f}, 当前平仓成本: ¥{analysis['current_value']:,.0f}")
            elif pos['type'] == 'covered_call':
                print(f"组合#{pos['id']} ({pos.get('underlying_name','')} 备兑卖Call {pos['strike']} {pos['expiry']}, {pos['lots']}手, 剩{analysis['days_to_expiry']}天{held}){mark}:")
                print(f"  权利金收入: ¥{analysis['open_value']:,.0f}, 当前平仓成本: ¥{analysis['current_value']:,.0f}, 被行权出货价: {pos['strike']}")
                if pos.get('adjustment'):
                    adj = pos['adjustment']
                    print(f"  ⚠️除息调整合约: {adj['original_strike']}→{adj['new_strike']}A, 合约单位{adj['original_multiplier']}→{adj['new_multiplier']}, {adj.get('new_name','')}")
                    # 交割缺口: 调整后合约单位变大, 被行权需交付股数可能超过正股持有
                    held_shares = _stock_held.get(pos.get('covered_holding'), 0)
                    need = pos['lots'] * pos['contract_multiplier']
                    if held_shares and need > held_shares and pos['status'] in ('open', 'pending_delivery'):
                        print(f"  🚨交割缺口: 被行权需交付{need:,}股, {pos.get('covered_holding')}仅持有{held_shares:,}股, 缺{need-held_shares:,}股 — 到期前须补买或部分平仓")
            else:
                print(f"组合#{pos['id']} ({pos.get('underlying_name','')} {pos['long_strike']}/{pos['short_strike']}, 剩{analysis['days_to_expiry']}天{held}){mark}:")
                print(f"  开仓: ¥{analysis['open_value']:,.0f}, 当前: ¥{analysis['current_value']:,.0f}")
            print(f"  浮盈: {'+' if analysis['pnl'] >= 0 else ''}¥{analysis['pnl']:,.0f} ({analysis['pnl_pct']:+.1f}%)")
            print(f"  接货成本: {analysis['delivery_cost']:.4f}, 盈亏平衡: {analysis['breakeven']:.4f}")
            if analysis.get('chain_applied'):
                units = pos['lots'] * pos['contract_multiplier']
                print(f"  🔗 整链口径: 含此前已实现{'+' if analysis['chain_prior_realized'] >= 0 else ''}¥{analysis['chain_prior_realized']:,.0f}(摊薄{analysis['chain_prior_realized']/units:+.4f}/份), 单期口径盈亏平衡为{analysis['breakeven_single']:.4f}")
            if analysis['max_return_pct'] is not None:
                max_annual_str = f", 年化{analysis['max_annual_return']:.0f}%" if analysis.get('max_annual_return') else ""
                print(f"  理论最大收租: {analysis['max_return_pct']:.1f}%{max_annual_str} (¥{analysis['max_profit']:,.0f})")
            else:
                print(f"  最大收益: 上不封顶(单腿买Call, 价差卖出腿已平)")
            print(f"  安全距离: {analysis['safety_margin']:+.1f}%, 当前年化: {analysis['annualized_return']:+.1f}%")
            print(f"  状态: {analysis['status']}")
            r = roll_info.get(raw_pos['id'])
            if r:
                ids_str = '→'.join(f"#{i}" for i in r['ids'])
                st = '已了结' if r['settled'] else '⏳进行中(不计胜率)'
                tail_mark = '' if r['idx'] == len(r['ids']) else f", 已展期至#{r['ids'][r['idx']]}"
                print(f"  🔄 展期链{ids_str} 第{r['idx']}期/{len(r['ids'])}期{tail_mark} · 链合计{'+' if r['total'] >= 0 else ''}¥{r['total']:,.0f} [{st}]")
            rw = pos.get('rewatch') or {}
            if rw.get('current_price') is not None and rw.get('triggers'):
                t1 = min(rw['triggers'])
                trig = "🚨已触发!" if rw['current_price'] >= t1 else "未到"
                print(f"  👀 回补监控: {rw['strike']}{rw.get('option_type','call').upper()} 现价{rw['current_price']:.4f} / 触发线{'/'.join(f'{t:.3f}' for t in sorted(rw['triggers']))} ({trig})")
            if analysis['profit_milestones']:
                for m in analysis['profit_milestones']:
                    print(f"  {m}")
            print()
            total_pnl += analysis['pnl']
    
    print(f"总浮盈: {'+' if total_pnl >= 0 else ''}¥{total_pnl:,.0f}")
    
    # 盈亏三口径汇总
    ps = calculate_portfolio_summary(positions_data)
    print()
    print("=" * 52)
    print(f"📊 盈亏三口径汇总")
    print(f"  ① 权利金盈亏(期权腿, 已实现+浮动): {'+' if ps['option_pnl'] >= 0 else ''}¥{ps['option_pnl']:,.0f}")
    for it in ps['option_items']:
        print(f"     {it['desc']} [{it['state']}]: {'+' if it['pnl'] >= 0 else ''}¥{it['pnl']:,.0f}")
    print(f"  ② 接货后盈亏(正股浮动): {'+' if ps['delivery_pnl'] >= 0 else ''}¥{ps['delivery_pnl']:,.0f}")
    for it in ps['delivery_items']:
        pnl_str = f"{'+' if it['pnl'] >= 0 else ''}¥{it['pnl']:,.0f}" if it['pnl'] is not None else '—'
        net = f", 净成本{it['net_cost']:.4f}" if it['net_cost'] != it['cost'] else ""
        print(f"     {it['desc']}: {it['shares']:,}股 @{it['cost']:.3f}{net} [{it['state']}] → {pnl_str}")
    print(f"  ③ 总体盈亏(①+②): {'+' if ps['total_pnl'] >= 0 else ''}¥{ps['total_pnl']:,.0f}")
    print("=" * 52)
    
    # 历史战绩 (已实现平仓, 展期链归并)
    stats = load_trades_stats(positions_data)
    if stats:
        print()
        count_note = f"累计平仓{stats['count']}笔"
        if stats.get('chain_items'):
            count_note += f"(独立{stats['indep_count']}笔+已了结展期链{stats['chains_settled']}条)"
        print(f"📜 历史战绩: {count_note}, 已实现(现金){'+' if stats['total_pnl'] >= 0 else ''}¥{stats['total_pnl']:,.0f}, 胜率(已了结){stats['win_rate']:.0f}%, 平均单笔{'+' if stats['avg_pnl'] >= 0 else ''}¥{stats['avg_pnl']:,.0f}")
        for c in stats.get('chain_items', []):
            ids_str = '→'.join(f"#{i}" for i in c['ids'])
            state = '已了结' if c['settled'] else '⏳进行中不计胜率'
            print(f"  🔄 展期链 {ids_str} (展期{c['rolls']}次, {state}):")
            for idx, p in enumerate(c['periods'], 1):
                kind_lbl = '已实现' if p['kind'] == 'realized' else ('浮动' if p['kind'] == 'floating' else '已实现+浮动')
                print(f"    第{idx}期 #{p['id']} {p['desc']} {p['price_str']} [{kind_lbl}] {'+' if p['pnl'] >= 0 else ''}¥{p['pnl']:,.0f}")
            flt = f"{'+' if c['floating'] >= 0 else ''}¥{c['floating']:,.0f}" if c['floating'] is not None else '—'
            print(f"    链合计: 已实现{'+' if c['realized'] >= 0 else ''}¥{c['realized']:,.0f} + 浮动{flt} = {'+' if c['total'] >= 0 else ''}¥{c['total']:,.0f}")
        member = stats.get('member', {})
        shown = 0
        for t in stats['trades']:
            if shown >= 3:
                break
            if t['position_id'] in member:
                continue
            print(f"  {t['date']} {t.get('underlying_name','')} {t['strike']}{t.get('option_type','')[:1].upper()} {t['open_price']:.4f}→{t['close_price']:.4f} ×{t['lots']}: {'+' if t['pnl_net'] >= 0 else ''}¥{t['pnl_net']:,.0f}")
            shown += 1
    
    # 到期未平仓统计 (机器计算, 供日报LLM直接引用, 严禁自己数 — 2026-12-03教训)
    open_by_expiry = {}
    for pos in positions_data['positions']:
        if pos['status'] in ('open', 'pending_delivery'):
            open_by_expiry.setdefault(pos['expiry'], []).append(pos['id'])
    if open_by_expiry:
        print()
        for expiry in sorted(open_by_expiry):
            ids = open_by_expiry[expiry]
            days_left = (datetime.strptime(expiry, '%Y-%m-%d') - datetime.now()).days
            print(f"⏰ {expiry} 到期未平仓 {len(ids)} 个: " + ', '.join(f"#{i}" for i in ids) + f" (剩{days_left}天)")

    # 接货额度提示 (按到期日)
    delivery_by_expiry = {}
    for pos in positions_data['positions']:
        if pos['status'] == 'open':
            uname = pos.get('underlying_name', pos['underlying'])
            if pos['type'] == 'bull_call_spread':
                cash = pos['long_strike'] * pos['lots'] * pos['contract_multiplier']
                if pos['legs']['short'].get('status') == 'closed':
                    label = f"{uname} 单腿买Call {pos['long_strike']}×{pos['lots']}组(卖腿已平)"
                else:
                    label = f"{uname} {pos['long_strike']}/{pos['short_strike']}价差×{pos['lots']}组"
            elif pos['type'] == 'short_put':
                cash = pos['strike'] * pos['lots'] * pos['contract_multiplier']
                label = f"{uname} 卖Put {pos['strike']}×{pos['lots']}手"
            else:
                continue
            entry = delivery_by_expiry.setdefault(pos['expiry'], {'cash': 0, 'positions': []})
            entry['cash'] += cash
            entry['positions'].append(label)
    if delivery_by_expiry:
        print()
        print("💰 接货额度提示 (行权买入正股所需现金, 上限人工判断):")
        total_cash = 0
        for expiry in sorted(delivery_by_expiry):
            e = delivery_by_expiry[expiry]
            total_cash += e['cash']
            print(f"  {expiry}: ¥{e['cash']:,.0f}  ({', '.join(e['positions'])})")
        print(f"  合计: ¥{total_cash:,.0f}")
    
    return str(report_path)

if __name__ == "__main__":
    run_analysis()
