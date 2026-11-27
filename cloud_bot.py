"""Daily, paper-only ETF breakout worker. No broker credentials or live order path."""
import json, os, time, math
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from strategy_original import UNIVERSE, evaluate, ACCOUNT_CASH, RESERVE, MAX_EXPOSURE, MAX_POSITIONS, RISK, WEEKLY_LOSS, MAX_DRAWDOWN

from paper_common import ledger_lock, long_daily_exit, require_paper, save_json

STATE=Path(os.getenv('STATE_PATH','/data/paper.json'))
ET=ZoneInfo('America/New_York')

def bars_download():
    import yfinance as yf
    end=datetime.now(timezone.utc).date()+timedelta(days=1)
    start=end-timedelta(days=160)
    data={}
    for symbol in UNIVERSE:
        df=yf.download(symbol,start=str(start),end=str(end),interval='1d',auto_adjust=False,progress=False,threads=False)
        if df.empty: continue
        # Some yfinance versions return MultiIndex columns.
        if getattr(df.columns,'nlevels',1)>1: df.columns=df.columns.get_level_values(0)
        rows=[]
        for idx,r in df.iterrows():
            vals={k:float(r[k]) for k in ['Open','High','Low','Close','Volume']}
            if all(math.isfinite(v) and v>0 for v in vals.values()) and vals['Low']<=min(vals['Open'],vals['Close'])<=max(vals['Open'],vals['Close'])<=vals['High']:
                rows.append({'date':str(idx.date()),'open':vals['Open'],'high':vals['High'],'low':vals['Low'],'close':vals['Close'],'volume':vals['Volume']})
        data[symbol]=rows
    return data

def initial():
    return {'cash':ACCOUNT_CASH,'positions':{},'pending':[],'trades':[],'equity_peak':ACCOUNT_CASH,'weekly_realized_pnl':0,'week':None,'last_processed':None,'halted':False}

def process_day(state, day, history):
    last = state['last_processed']
    if last and day <= last:
        return None
    spy = [r for r in history.get('SPY', []) if r['date'] <= day]
    if not spy or spy[-1]['date'] != day:
        raise ValueError('Missing SPY bar')
    bysym = {s: next((r for r in reversed(rows) if r['date'] == day), None)
             for s, rows in history.items()}
    required = set(state['positions']) | {q['symbol'] for q in state['pending']}
    if any(bysym.get(s) is None for s in required):
        raise ValueError('Missing current bar for held or queued symbol; ledger unchanged')
    prior_session = spy[-2]['date'] if len(spy) >= 2 else None
    if last and prior_session != last and required:
        raise ValueError('Missed a market session with exposure or pending entries; reconcile before advancing')
    week = datetime.fromisoformat(day).strftime('%G-W%V')
    if state['week'] != week:
        state['week'], state['weekly_realized_pnl'] = week, 0
    skips, screened = {}, {}
    def sell(symbol, price, reason):
        p = state['positions'].pop(symbol)
        pnl = round(p['qty'] * (price - p['entry']), 2)
        state['cash'] = round(state['cash'] + p['qty'] * price, 2)
        state['weekly_realized_pnl'] = round(state['weekly_realized_pnl'] + pnl, 2)
        state['trades'].append(dict(date=day, action='SELL_PAPER', symbol=symbol,
                                   qty=p['qty'], price=price, pnl=pnl, reason=reason))
    def mark(field):
        return round(state['cash'] + sum(p['qty'] * bysym[s][field]
                     for s, p in state['positions'].items()), 2)
    def limits(equity):
        state['equity_peak'] = max(state['equity_peak'], equity)
        drawdown = round(state['equity_peak'] - equity, 2)
        state['halted'] = (state['halted'] or state['weekly_realized_pnl'] <= -WEEKLY_LOSS
                           or drawdown >= MAX_DRAWDOWN)
        return drawdown
    # Process known opening exits and risk before any new entries.
    for symbol, p in list(state['positions'].items()):
        price, reason = long_daily_exit(bysym[symbol], p['stop'], p['target'], at_open_only=True)
        if price is not None:
            sell(symbol, price, reason)
    limits(mark('open'))
    queued, state['pending'] = state['pending'], []
    for q in queued:
        s = q['symbol']
        if q['signal_date'] != prior_session:
            skips[s] = 'stale_signal'
            continue
        if state['halted'] or s in state['positions'] or len(state['positions']) >= MAX_POSITIONS:
            skips[s] = 'halted_or_no_slot'
            continue
        entry, stop = round(bysym[s]['open'], 2), q['stop']
        risk = round(entry - stop, 2)
        if risk <= 0 or entry > q['signal_close'] * 1.01:
            skips[s] = 'entry_gap'
            continue
        exposure = sum(p['qty'] * bysym[t]['open'] for t, p in state['positions'].items())
        room = min(MAX_EXPOSURE - exposure, state['cash'] - RESERVE)
        qty = min(math.floor(RISK / risk), math.floor(room / entry))
        if qty <= 0:
            skips[s] = 'whole_share_exceeds_risk_or_cash'
            continue
        state['cash'] = round(state['cash'] - qty * entry, 2)
        state['positions'][s] = dict(qty=qty, entry=entry, stop=stop,
                                    target=round(entry + 2*risk, 2), entry_date=day)
        state['trades'].append(dict(date=day, action='BUY_PAPER', symbol=s, qty=qty, price=entry))
    for s, p in list(state['positions'].items()):
        price, reason = long_daily_exit(bysym[s], p['stop'], p['target'])
        if price is not None:
            sell(s, price, reason)
    equity = mark('close')
    drawdown = limits(equity)
    if not state['halted']:
        picks = []
        for s in UNIVERSE:
            if s == 'SPY' or s in state['positions']:
                continue
            sig = evaluate([r for r in history.get(s, []) if r['date'] <= day], spy)
            if not sig:
                screened[s] = ['missing_or_short_history']
            elif sig['qualified']:
                screened[s] = ['qualified']
                picks.append(dict(symbol=s, stop=sig['stop'], signal_close=sig['close'],
                                  score=sig['relative_volume']+sig['relative_strength'], signal_date=day))
            else:
                screened[s] = sig['failed'] or ['threshold_rounding']
        state['pending'] = sorted(picks, key=lambda p: (-p['score'], p['symbol']))[:max(0, MAX_POSITIONS-len(state['positions']))]
    state['last_processed'] = day
    return dict(date=day, mode='PAPER_ONLY', cash=state['cash'], equity=equity, drawdown=drawdown,
                halted=state['halted'], positions=state['positions'], queued=state['pending'],
                entry_skips=skips, screen=screened)

def run_once():
    require_paper()
    if os.getenv('KILL_SWITCH','false').lower()=='true':print('KILL_SWITCH active: no processing');return
    now=datetime.now(ET)
    if now.weekday()>=5 or now.hour<17:print('Waiting for completed US trading session');return
    history=bars_download()
    if 'SPY' not in history or len(history['SPY'])<56:raise RuntimeError('Insufficient SPY history; no trading')
    # No historical paper fills on initial deployment: only the latest completed bar.
    latest=history['SPY'][-1]['date']
    if latest!=now.date().isoformat():print('No completed current-day SPY bar; no action');return
    with ledger_lock(STATE):
        state=json.loads(STATE.read_text()) if STATE.exists() else initial()
        result=process_day(state,latest,history)
        if result:
            save_json(STATE,state)
            print(json.dumps(result),flush=True)

def run_options():
    feed = os.getenv('OPTIONS_QUOTES_PATH')
    if not feed:
        return
    from options_paper import run
    result = run(Path(feed), STATE.with_name('options-paper.json'),
                 int(os.getenv('OPTIONS_MAX_DEBIT_CENTS', '250')))
    if result and (result['new_events'] or result['attention']):
        print(json.dumps(result), flush=True)


if __name__=='__main__':
    if os.getenv('RUN_ONCE','false').lower()=='true':
        run_once()
        run_options()
    else:
        while True:
            for job in (run_once, run_options):
                try:
                    job()
                except Exception as e:
                    print('FAIL_CLOSED:', job.__name__, repr(e), flush=True)
            time.sleep(3600)
