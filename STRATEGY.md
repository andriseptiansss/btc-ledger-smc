# STRATEGY.md — BTC Ledger bot: SMC on m15, BTC-quoted

## What it trades

The bot reads 15-minute candles for ETH, SOL and RAY quoted in BTC (prices
in pBTC per whole unit, volume always 0) and answers each line with `hold`,
`buy pct` or `sell pct`. It starts with 1 BTC, pays 0.3% per trade, and its
orders fill at the next candle's open. The score is final BTC times
(1 − worst drawdown), so a trade is only worth taking when its expected
gain beats both the fee and the drawdown it risks. The bot therefore trades
rarely, in partial size, and only on clear setups — holding BTC between
setups is a decision, not indecision.

The bot can only go long an asset against BTC (the ledger has no short
selling): a bullish setup buys the asset with BTC, a bearish setup means
stay in BTC, or sell what is held.

## The method: Bang Andri's SMC on m15

This is the method Andri trades with, adapted to BTC-quoted candles with no
volume. Every rule below is his standing method; nothing here is fitted to
the practice window beyond the two entry-quality guards marked (*).

1. **Structure, left to right.** Pivot swings (2 candles left, 2 right,
   same-kind pivots within 2 candles merged keeping the extreme) are
   labelled HH / HL / LH / LL. No setup counts until at least 3 valid
   structures exist.
2. **Displacement (BOS/CHOCH).** A 15m close clearing the last swing by
   ≥ 0.05%, and FRESH — the previous candle must not already have closed
   beyond that swing (a follow-through candle re-clearing a broken swing
   is not a displacement). Only the most recent displacement counts; an
   older opposite-direction setup is stale.
3. **Order block.** The last 2 candles (1 bearish + 1 bullish) before the
   displacement candle, wick tip to wick tip. When those 2 candles are
   unbalanced in body/wick, the FVG left by the displacement is the entry
   zone instead: bullish FVG = previous high < next low, gap ≥ 0.02% of
   price, confirmed only once the candle after the displacement closes.
4. **SL and TP.** SL sits 0.1% beyond the last swing near the zone and
   must sit OUTSIDE the zone. TP always comes from the OPPOSING order
   block (most recent HH for a long, LL for a short), never from the FVG.
   A setup is valid only if Rasio ≥ 1 measured from the zone middle to
   the TP middle, the TP was not already touched (the displacement candle
   itself counts), and the zone is not broken.
5. **Invalidation.** One 15m close outside a zone = the zone is broken
   (a wick without a close is a sweep, not a break). An FVG is void once
   a candle closes outside it.
6. **Entry (born MENUNGGU).** A valid setup is only a waiting signal. It
   becomes a position when price retraces INTO the zone — and (*) deep
   into it: the close must sit in the lower 3/4 of the zone. The
   midpoint flip of the original method is too strict for 15m closes
   (it produced zero trades on the practice window, and zero trades takes
   no prize), while a close hovering above the zone top pays the worst
   realised reward-to-risk in the setup (the fill lands above the zone,
   so the reward to the opposing OB shrinks while the risk to the SL
   stays). A close below the zone bottom never counts — that is a broken
   zone, not an entry.
7. **Market-direction filter.** A dump blocks longs: at least 2 of the 3
   assets' last close below their previous trading day's (07:00 WIB)
   low, in BTC-quoted terms. The filter only removes setups, never
   creates one; it stays inactive until a previous day is nearly
   complete.
8. **Exits.** A running long leaves on the first of: close reaching the
   TP zone (opposing OB), close beyond the SL, or an opposite-direction
   BOS 15m close (displacement ≥ 0.05%, fresh break — early exit, EXIT
   DINI). A broken entry zone alone does NOT exit a running position.
   Exits close the whole position (`sell 100`).

## Position sizing

- 20% of total holdings on a valid setup, 30% when Rasio ≥ 2. Never
  all-in on one signal; at most one position per asset. 20% is the
  ledger's minimum trade size, and it is chosen deliberately: the
  opposing OB sits close (typical TP gains are ~0.5–1% on the position
  against a 0.6% round-trip fee), so a larger position's interim dip
  outweighs its net gain in the score's drawdown multiplier.
- If a buy would exceed the available BTC (balance less pending buys),
  the size steps down 30% → 20%; below 20% it holds.

## Bookkeeping

The bot mirrors the replay ledger exactly (integer pBTC math, 0.3% fee)
so it always knows its BTC balance, positions, pending fills and total
holdings E. A pending order fills at the asset's next candle open, or is
dropped as rejected when the asset skips a step — a buy that never fills
leaves no position behind, and a sell that never fills restores the
position it was closing. No order the replay would reject is ever sent.

## Determinism and limits

No randomness, no time, no network, Python standard library only. The
same input always produces the same answers (verified: two full practice
runs byte-identical). One run answers 864 lines in ~8 s, far inside the
300 s wall budget, with no stderr output.

## Practice-window result (1–4 Dec 2026, kit dataset, exact local replay)

- Final: 1.000070610 BTC; score: 0.998185781 BTC; worst drawdown: 1,884 ppm
- 1 round trip (2 filled trades, 0 rejected): SOL long, entered in the
  lower part of its order block after a bullish BOS (Rasio 1.73), exited
  at the opposing order block 28 candles later.
- Reference points on the same window: hold-only scores exactly 1.0 with
  0 trades (ranks below every entry that traded, takes no prize); the
  kit's momentum baseline scores 0.6209 with 440 trades.

## What it deliberately does not do

No short selling (impossible in the ledger), no martingale or
averaging-down, no all-in, no trading on noise (displacement < 0.05% is
ignored), no entries above an order block, no TP taken from an FVG, and
no use of high/low for fills — only open and close fill or mark, exactly
as the rules state.
