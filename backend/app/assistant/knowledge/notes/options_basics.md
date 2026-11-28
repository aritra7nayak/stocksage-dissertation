# Options basics: the numbers on an option chain

## Call and put options
A call option gives the buyer the right to buy the underlying at the strike price until expiry; it gains when the price rises. A put option gives the right to sell at the strike; it gains when the price falls. Index options in India (Nifty, Bank Nifty) are European style and cash settled: they can only be exercised at expiry and settle in money, not shares. The buyer pays a premium; the most a buyer can lose is that premium.

## Premium, lot size and cost of one lot
Options trade in lots. The cost of buying one lot is the premium multiplied by the lot size: a premium of ₹143.75 with a lot size of 65 costs ₹143.75 × 65 = ₹9,343.75, plus charges. That amount is also the buyer's maximum loss on the lot. NSE revises lot sizes periodically, so always use the lot size shown on the options page.

## Moneyness: ITM, ATM and OTM
At the money (ATM) means the strike is closest to the current price. A call is in the money (ITM) when the strike is below the price and out of the money (OTM) when the strike is above it; for a put it is the other way round. ITM options cost more and move more with the underlying; OTM options are cheaper but need a bigger move and lose value faster to time decay.

## Intrinsic value and time value
An option's premium has two parts. Intrinsic value is what it would be worth if exercised now (for a call, price minus strike if positive; otherwise zero). Time value is the rest: the price of the chance that the option gains before expiry. Time value shrinks to zero by expiry, which is why an OTM option that never reaches its strike expires worthless.

## Implied volatility (IV) and historical volatility (HV)
Implied volatility is the yearly volatility that the option's market price implies; it is the market's expectation of future movement. Historical (realised) volatility is how much the price actually moved recently, for example over 20 days (HV20). When IV is above HV, options are expensive relative to recent movement; when IV is below HV, they are relatively cheap. The IV/HV ratio on the StockSage options page compares the two.

## IV crush
IV crush is the sharp fall in implied volatility after an expected event such as results, a policy announcement or the budget. Before the event IV rises because a big move is possible; once the news is out the uncertainty disappears and IV drops. An option buyer can be right about the direction and still lose money, because the fall in IV removes more premium than the price move adds. Buying options just before results is therefore risky unless the expected move is large.

## Expected move
The expected move is the range the option market prices for the underlying by expiry. A common estimate is spot × IV × √(days to expiry ÷ 365). For example, Nifty at 25,600 with IV 14% and 3 days to expiry gives about 25,600 × 0.14 × √(3/365) ≈ 325 points. Under the model's assumptions the price stays inside ± one expected move roughly two times out of three. It is a range, not a forecast of direction.

## Delta
Delta is how much the premium changes for a ₹1 move in the underlying. A call's delta is between 0 and 1, a put's between −1 and 0. An ATM option has a delta near 0.5 (−0.5 for a put); deep ITM options approach 1 and far OTM options approach 0. Delta is also a rough estimate of the chance the option expires in the money.

## Gamma
Gamma is how fast delta changes when the underlying moves. It is highest for ATM options close to expiry, which is why near-expiry ATM options can swing sharply in both directions.

## Theta (time decay)
Theta is how much premium an option loses per day if nothing else changes. Time decay works against the buyer and for the seller, and it speeds up in the last days before expiry, especially for ATM and OTM options. A buyer needs the move to come quickly.

## Vega
Vega is how much the premium changes for a 1-point change in implied volatility. Buyers gain when IV rises and lose when it falls (see IV crush). Longer-dated options have more vega than near-expiry ones.

## Open interest (OI) and change in OI
Open interest is the number of option contracts still open at a strike. A rise in OI means new positions were opened, a fall means positions were closed. Large call OI at a strike is often read as resistance, because call writers there expect the price to stay below it; large put OI is often read as support. Fresh call writing near the current price is read as bearish and fresh put writing as bullish. OI alone does not tell you whether buyers or writers started the trade, so these readings are tendencies, not certainties.

## Put-call ratio (PCR)
The put-call ratio by open interest is total put OI divided by total call OI. In Indian index options a PCR above about 1 is usually read as bullish (put writers are confident the market will hold) and a PCR below about 0.7 as bearish (call writers dominate). The StockSage options score treats PCR 1.2–1.5 as bullish and 0.5–0.8 as bearish. Extreme values in either direction can also mean the market is crowded on one side.

## Max pain
Max pain is the strike at which the total value of all open calls and puts would be lowest at expiry, that is, where option buyers as a group would lose the most and option writers would pay out the least. Some traders expect the price to drift towards max pain near expiry. The evidence for this is weak, so treat it as a minor signal: StockSage gives the max-pain pull only a small weight, stronger in the last week before expiry.

## Volatility skew
Skew compares the implied volatility of OTM puts with OTM calls. Puts priced with higher IV show demand for protection (fear or hedging); calls with higher IV show demand for upside (greed). A small difference is read as balanced.

## Option buying and expiry week
Weekly options are cheap because they have little time value, but time decay is fastest in the final days, and most OTM weekly options expire worthless. Buying in expiry week needs a fast move in the right direction. StockSage scores the time left to expiry and warns when too little time remains for the expected move.
