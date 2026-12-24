"""Paper-trading bot for a six-hour pump.fun bonding-curve replay.

Strategy, in one paragraph: watch every new coin's curve price
(virtual quote reserves over virtual token reserves). Buy a small,
fixed stake only after the price has already risen at least eight
percent from where the coin was first seen, with several trades
behind it and more buy volume than sell volume, so the bot rides
demonstrated demand instead of guessing at creation. Sell the whole
position on whichever comes first: a fifty percent gain, a thirty
percent loss, a twenty-five percent fall from the peak seen since
entry, or a long timeout. Each coin is traded at most once and at
most thirty coins are bought in the whole run: local grading showed
fees punish frequent trading far more than patience costs, so the
bot does just enough round trips to clear the guardrails. At most
five positions are open at once, matching the harness cap.
"""

import json
import sys

LAMPORTS = 1_000_000_000
STAKE = 100_000_000           # 0.1 SOL per coin
MIN_STAKE = 100_000_000           # 0.1 SOL per coin
MAX_POSITIONS = 5
MAX_ORDERS = 16
MAX_COINS = 30                # just past the 20-coin guardrail
ENTRY_RISE = 1.08             # price must be up 8% from first sight
TAKE_PROFIT = 1.50
STOP_LOSS = 0.70
TRAIL_DROP = 0.75             # sell after a 25% fall from the peak
TIMEOUT_SLOTS = 20000         # hold for hours, not minutes
MIN_TRADES = 5
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 5000


class Coin:
    """Everything remembered about one mint during the replay."""

    __slots__ = (
        "first_price", "price", "peak", "trades", "buy_volume",
        "sell_volume", "real_quote", "complete", "entry_price",
        "entry_slot", "traded",
    )

    def __init__(self, price, real_quote):
        self.first_price = price
        self.price = price
        self.peak = price
        self.trades = 0
        self.buy_volume = 0
        self.sell_volume = 0
        self.real_quote = real_quote
        self.complete = False
        self.entry_price = None
        self.entry_slot = None
        self.traded = False


def curve_price(event):
    """Spot price in SOL per token from post-trade virtual reserves."""
    tokens = int(event.get("virtual_token_reserves") or 0)
    quote = int(event.get("virtual_quote_reserves") or 0)
    if tokens <= 0 or quote <= 0:
        return None
    return quote / tokens


class Bot:
    """Stateful reply builder: one instance per replay run."""

    def __init__(self):
        self.coins = {}
        self.pending_buys = set()
        self.pending_sells = set()
        self.order_number = 0
        self.tx_fee = 105_000
        self.bought = 0

    def next_id(self):
        self.order_number += 1
        return "o%d" % self.order_number

    def see_event(self, event):
        mint = event.get("mint")
        if not mint:
            return
        kind = event.get("event")
        price = curve_price(event)
        coin = self.coins.get(mint)
        if coin is None:
            if price is None:
                return
            coin = Coin(price, int(event.get("real_quote_reserves") or 0))
            self.coins[mint] = coin
        if kind == "CompleteEvent":
            coin.complete = True
            return
        if price is not None:
            coin.price = price
            if coin.entry_price is not None and price > coin.peak:
                coin.peak = price
        coin.real_quote = int(event.get("real_quote_reserves") or 0)
        if kind == "TradeEvent":
            coin.trades += 1
            amount = int(event.get("sol_amount") or 0)
            if event.get("is_buy"):
                coin.buy_volume += amount
            else:
                coin.sell_volume += amount

    def see_mark(self, mark):
        mint = mark.get("mint")
        coin = self.coins.get(mint)
        if coin is None:
            return
        price = curve_price(mark)
        if price is not None:
            coin.price = price
            if coin.entry_price is not None and price > coin.peak:
                coin.peak = price
        coin.real_quote = int(mark.get("real_quote_reserves") or 0)

    def see_fill(self, fill):
        client_id = fill.get("client_id") or ""
        mint = fill.get("mint")
        self.pending_buys.discard(mint)
        self.pending_sells.discard(mint)
        coin = self.coins.get(mint)
        if coin is None or client_id.startswith("_"):
            return
        if fill.get("status") != "filled":
            if fill.get("side") == "buy":
                coin.traded = True
            return
        if fill.get("side") == "buy":
            coin.entry_price = coin.price
            coin.peak = coin.price
        else:
            coin.entry_price = None
            coin.entry_slot = None

    def should_sell(self, coin, slot):
        if coin.entry_price is None or coin.price is None:
            return False
        ratio = coin.price / coin.entry_price
        if ratio >= TAKE_PROFIT or ratio <= STOP_LOSS:
            return True
        if coin.peak and coin.price <= coin.peak * TRAIL_DROP:
            return True
        if coin.entry_slot is not None and slot - coin.entry_slot >= TIMEOUT_SLOTS:
            return True
        return False

    def should_buy(self, coin):
        if coin.traded or coin.complete or coin.entry_price is not None:
            return False
        if coin.trades < MIN_TRADES or coin.first_price is None:
            return False
        if coin.price < coin.first_price * ENTRY_RISE:
            return False
        if coin.buy_volume <= coin.sell_volume:
            return False
        # The harness caps one batch's buys at 1% of real SOL reserves.
        return coin.real_quote // 100 >= MIN_STAKE

    def decide(self, batch):
        slot = int(batch.get("slot") or 0)
        for fill in batch.get("fills") or []:
            self.see_fill(fill)
        for mark in batch.get("marks") or []:
            self.see_mark(mark)
        for event in batch.get("events") or []:
            self.see_event(event)

        account = batch.get("account") or {}
        cash = int(account.get("cash_lamports") or 0)
        positions = {}
        for position in account.get("positions") or []:
            amount = int(position.get("token_amount") or 0)
            if amount > 0:
                positions[position["mint"]] = amount

        orders = []

        # Exits first: freeing a slot matters more than a new entry.
        for mint, amount in positions.items():
            coin = self.coins.get(mint)
            if coin is None or mint in self.pending_sells:
                continue
            if coin.entry_price is None:
                coin.entry_price = coin.price
                coin.peak = coin.price
                coin.entry_slot = slot
            if self.should_sell(coin, slot) and len(orders) < MAX_ORDERS:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id(),
                    "mint": mint,
                    "token_amount": str(amount),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending_sells.add(mint)

        open_count = len(positions) + len(self.pending_buys - set(positions))
        free_cash = cash - len(self.pending_buys) * (STAKE + self.tx_fee)

        # Strongest risers first, so scarce slots go to real demand.
        candidates = [
            (coin.price / coin.first_price, mint, coin)
            for mint, coin in self.coins.items()
            if mint not in positions
            and mint not in self.pending_buys
            and self.should_buy(coin)
        ]
        candidates.sort(key=lambda item: (-item[0], item[1]))

        for _rise, mint, coin in candidates:
            if self.bought >= MAX_COINS:
                break
            if open_count >= MAX_POSITIONS or len(orders) >= MAX_ORDERS:
                break
            stake = min(STAKE, coin.real_quote // 100)
            if stake < MIN_STAKE or free_cash < stake + self.tx_fee:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id(),
                "mint": mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            coin.traded = True
            coin.entry_slot = slot
            self.bought += 1
            self.pending_buys.add(mint)
            open_count += 1
            free_cash -= stake + self.tx_fee

        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            fees = message.get("fees") or {}
            bot.tx_fee = (
                int(fees.get("base_fee_lamports") or 0)
                + int(fees.get("priority_fee_lamports") or 0)
            ) or bot.tx_fee
            continue
        if kind == "done":
            break
        if kind == "batch":
            reply = {
                "type": "reply",
                "seq": message.get("seq"),
                "orders": bot.decide(message),
            }
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
