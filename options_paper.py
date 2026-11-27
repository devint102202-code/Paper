"""Paper-only replay of explicit long call/put entries using timestamped bid/ask quotes."""
import argparse
import csv
import json
import os
import re
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from paper_common import ledger_lock, require_paper, save_json

ET = ZoneInfo('America/New_York')
SYMBOL = re.compile(r'([A-Z]{1,6})(\d{6})([CP])(\d{8})')


def stamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Quote and order timestamps must have a UTC offset')
    return result.astimezone(timezone.utc)


def quote_cents(value):
    try:
        d = Decimal(value)
        if not d.is_finite() or not 0 <= d <= 100_000 or d * 100 != int(d * 100):
            raise ValueError('Invalid price')
        return int(d * 100)
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(f'Invalid price: {value!r}') from exc


def read_quotes(path, now=None):
    now = now or datetime.now(timezone.utc)
    with path.open(newline='') as file:
        reader = csv.DictReader(file)
        if not {'timestamp','contract','bid','ask'}.issubset(reader.fieldnames or []):
            raise ValueError('Missing required quote columns')
        result, seen = [], set()
        for row in reader:
            ts = stamp(row['timestamp'])
            contract = row['contract']
            match = SYMBOL.fullmatch(contract)
            if not match or int(match[4]) <= 0 or ts > now:
                raise ValueError('Invalid OCC contract or future quote')
            expiry = date.fromisoformat('20'+match[2][:2]+'-'+match[2][2:4]+'-'+match[2][4:])
            session_time = ts.astimezone(ET)
            day = session_time.date()
            bid, ask = quote_cents(row['bid']), quote_cents(row['ask'])
            if bid > ask or not ask or session_time.weekday() >= 5 or day > expiry or not time(9,30) <= session_time.time() <= time(16):
                raise ValueError('Crossed quote, invalid ask, or quote outside contract dates')
            order = row.get('order_timestamp')
            if order and stamp(order) >= ts:
                raise ValueError('Entry order must be timestamped before the quote')
            stop = quote_cents(row['stop']) if order else None
            target = quote_cents(row['target']) if order else None
            key = (ts.isoformat(), contract)
            if key in seen:
                raise ValueError('Duplicate quote timestamp and contract')
            seen.add(key)
            result.append((key, day, expiry, bid, ask, stop, target))
        return sorted(result)


def simulate(state, rows, max_debit):
    events=[]
    for key, day, expiry, bid, ask, stop, target in rows:
        if tuple(state['cursor'] or ()) >= key:
            continue
        ts, contract = key
        state['cursor'] = key
        p = state['position']
        was_open = p is not None
        week = day.strftime('%G-W%V')
        if week != state['week']:
            state['week'], state['weekly_realized'] = week, 0
        if p and day > date.fromisoformat(p['expiry']):
            state['halted'] = True
            state['attention'] = 'Expired without an exit quote; reconcile manually. No settlement assumed.'
        if p and contract == p['contract'] and not state['attention']:
            p['last_bid'] = bid
            reason = ('expiry_exit' if day == expiry else 'stop' if bid <= p['stop']
                      else 'target' if bid >= p['target'] else None)
            if reason and bid > 0:
                pnl = (bid-p['entry'])*100
                state['cash'] += bid*100
                state['weekly_realized'] += pnl
                events.append(dict(action='SELL_PAPER', timestamp=ts, contract=contract,
                                   fill_cents=bid, pnl_cents=pnl, reason=reason))
                p = state['position'] = None
            elif reason and bid == 0:
                events.append(dict(action='NO_PAPER_FILL', timestamp=ts, contract=contract,
                                   reason='no_positive_bid'))
        if stop is not None:
            debit = ask * 100
            loss_room = 1_000 + min(0,state['weekly_realized'])
            drawdown_room = 3_000 - max(0,state['equity_peak']-state['cash'])
            if (not state['halted'] and not was_open and not p and day < expiry and 0 < stop < bid <= ask < target
                    and debit <= min(max_debit, loss_room, drawdown_room, state['cash']-12_500, 40_000)):
                state['cash'] -= debit
                p = state['position'] = dict(contract=contract, entry=ask, last_bid=bid,
                                            stop=stop, target=target, expiry=expiry.isoformat())
                events.append(dict(action='BUY_PAPER', timestamp=ts, contract=contract, fill_cents=ask))
            else:
                events.append(dict(action='SKIP_PAPER', timestamp=ts, contract=contract,
                                   reason='position, halt, expiry, quote, stop, or risk constraint'))
        equity = state['cash'] + (p['last_bid']*100 if p else 0)
        state['equity_peak'] = max(state['equity_peak'], equity)
        if state['weekly_realized'] <= -1_000 or state['equity_peak']-equity >= 3_000:
            state['halted'] = True
    state['events'].extend(events)
    return events


def run(feed, ledger, max_debit=250, *, now=None):
    require_paper()
    if os.getenv('KILL_SWITCH', '').lower() == 'true':
        return None
    etf = Path(os.getenv('STATE_PATH','/data/paper.json'))
    if ledger.resolve() == etf.resolve() or (ledger.exists() and etf.exists() and ledger.samefile(etf)):
        raise ValueError('Options ledger must be separate from ETF ledger')
    if feed.resolve() == ledger.resolve() or (feed.exists() and ledger.exists() and feed.samefile(ledger)):
        raise ValueError('Quotes and ledger must be separate')
    if not isinstance(max_debit,int) or not 0 < max_debit <= 1000:
        raise ValueError('Options debit cap must be 1–1000 cents per trade')
    rows = read_quotes(feed, now)
    with ledger_lock(ledger):
        state = json.loads(ledger.read_text()) if ledger.exists() else dict(
            mode='OPTIONS_PAPER',cash=62500,equity_peak=62500,position=None,cursor=None,
            events=[],week=None,weekly_realized=0,halted=False,attention=None)
        if state.get('mode') != 'OPTIONS_PAPER':
            raise ValueError('Wrong ledger format; refusing to overwrite')
        old_cursor, old_attention = state['cursor'], state['attention']
        events = simulate(state, rows, max_debit)
        p = state['position']
        clock = (now or datetime.now(timezone.utc)).astimezone(ET)
        if p and clock.date() > date.fromisoformat(p['expiry']):
            state['attention'] = 'Expired without an exit quote; reconcile manually. No settlement assumed.'
            state['halted'] = True
        if state['cursor'] != old_cursor or state['attention'] != old_attention:
            save_json(ledger,state)
        return dict(mode=state['mode'], new_events=events, cash_cents=state['cash'],
                    position=state['position'], halted=state['halted'], attention=state['attention'])


if __name__ == '__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('quotes',type=Path)
    ap.add_argument('--ledger',type=Path,required=True)
    ap.add_argument('--max-debit-cents',type=int,default=250)
    args=ap.parse_args()
    print(json.dumps(run(args.quotes,args.ledger,args.max_debit_cents)))
