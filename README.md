# stonks-dash

A self-hosted market heatmap in the style of TradingView and finviz. The two heatmap sections share the same treemap UI:

- **Markets**: boards for world indices, index funds and ETFs, US mega caps, Europe, IBEX 35, macro (commodities, FX, rates) and crypto. You can create, rename, reorder and delete boards and add any Yahoo Finance symbol to them.
- **My portfolio**: your own positions with market value, invested amount, unrealized P&L and today's P&L. Each position is a tile sized by value and colored by total P&L % or by price change over a period.

**Analysis** is an interactive technical-analysis chart for any ticker. **Market hours** shows which exchanges are open right now, with countdowns to the next open or close, a 24-hour session timeline, lunch breaks, holidays and early closes, and the **dividends** of your holdings.

All values can be shown in **EUR or USD**. Positions in other currencies are converted at live FX rates, and GBp/ZAc/ILA quotes are normalized to their major unit.

The backend is FastAPI with yfinance and SQLite. The frontend is vanilla JS with d3 and TradingView Lightweight Charts (both vendored, so no CDN is needed at runtime). Everything ships as a single Docker container.

## Run it

```bash
docker compose up -d --build
# open http://localhost:8000
```

To try it offline with synthetic prices and a demo portfolio:

```bash
STONKS_PROVIDER=mock docker compose up -d --build
```

On Windows with Docker Desktop, run the same commands in PowerShell. For environment variables there, use a `.env` file (copy `.env.example`) or `$env:STONKS_PROVIDER="mock"`.

The base image `python:3.12-slim` is multi-arch, so the same compose file also builds on a Raspberry Pi (arm64).

### Configuration (`.env` or environment)

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token for Telegram alerts (optional; it can also be pasted in Sell targets). |
| `STONKS_BIND` | `127.0.0.1` | Host interface. The dashboard is behind a PIN, but it's plain HTTP (no encryption, so the PIN crosses your network in clear). Keep it on localhost or your LAN, or expose it only through a VPN (WireGuard) or an HTTPS reverse proxy. |
| `STONKS_PORT` | `8000` | Host port |
| `STONKS_PROVIDER` | `yahoo` | `yahoo` for live data, or `mock` for offline demo data |
| `STONKS_QUOTE_TTL` | `60` | Seconds to cache the latest prices |
| `STONKS_HISTORY_TTL` | `21600` | Seconds to cache the 13-month daily history used for 1W…1Y changes |
| `STONKS_SEC_UA` | `stonks-dash personal portfolio dashboard` | User-Agent for SEC EDGAR (long revenue / net income history). The SEC asks for a name and email, e.g. `Jane Doe jane@example.com`; set it if the chart reports a 403. |
| `STONKS_SECRET` | random, in `/data/.stonks_secret` | Extra secret mixed into the key derived from the dashboard PIN. Setting or changing it later makes the PIN stop working: run the reset command (see *Dashboard PIN lock*) and set a new PIN. |
| `TZ` | `Europe/Madrid` | Container timezone |

Data lives in the named volume `stonks-data` (`/data/stonks.db`). To back it up, use **Settings → Export JSON** in the UI or `docker cp stonks-dash:/data/stonks.db .`.

The container runs as a non-root user with a read-only root filesystem, `cap_drop: ALL` and `no-new-privileges`.

## Using it

**Theme:** the half-moon button in the top bar switches between automatic (follows your phone or computer setting), light and dark. Each browser remembers its own choice. The font (Inter Tight) is served by the Pi itself, so nothing is loaded from Google.

**On a phone** (screens up to 720 px wide) the app works like a broker app:

- **Navigation:** the four sections sit in a bottom tab bar. Rows of controls, the summary boxes and the portfolio sub-tabs scroll sideways instead of stacking up, and dialogs slide up from the bottom.
- **Holdings** is a list, shown above the heatmap: name, the share price and how much it's up or down today (▲/▼ %), the ticker and units, your value, your total return (€ and %) and today's € move.
- **Tap a holding or any heatmap tile** to open its sheet (on a computer, click the ticker in the table or a tile):
  - big price and the change over **1D · 1W · 1M · 1Y · Max**;
  - a line chart you **drag a finger across**: the price, the change and the date follow your finger, and the rest of the line greys out;
  - the dotted line is where the change is measured from: the previous close for 1D, the start of the range otherwise. The gold dashed line is your average buy price, and the gold circles are your buys;
  - your position as swipeable cards: value, return, today, average buy price, time held, weight;
  - key stats: previous close, the range's low and high, 52-week low and high, typical daily move, and for stocks the P/E (price-to-earnings), forward P/E, P/B (price-to-book) and market cap;
  - **Buy more**, **Sell** and **Analysis** buttons. Swipe the sheet down to close it.
- **Charts** (P&L over time, Performance vs index): drag sideways to read values; vertical swipes still scroll the page.
- **Analysis:** one finger pans the chart sideways, two fingers zoom, press and hold to read a candle (the read-out goes when you lift your finger). The indicator list starts folded.

To use it like an app on the iPhone, open it in Safari, tap **Share → Add to Home Screen**.

**Tiles.** Hover a tile, or tap it on mobile, to see the price, a 30-day sparkline, the change for 1D, 1W, 1M, 3M, 6M, YTD and 1Y, and the market cap or AUM. Click a group header (for example "Technology ›") to zoom into that group. Press `Esc` to zoom back out.

**Toolbar.**

- **Period** sets which change colors the tiles (1D to 1Y).
- **Size** can be market cap, √ market cap (so mega caps don't swallow the map), equal, or a custom weight per symbol.
- **Group** can be your custom groups, sector, industry, asset type, or none.
- **Range** is the color saturation: auto, or fixed at ±1% up to ±50%.
- **Highlight** dims every tile that doesn't match the text you type.

The size and group choices are saved per board. Period, range and currency are global.

**Boards.** Use **+ Board** to create one and **Edit board** to change it. The symbol search accepts tickers, company names and **ISINs**, which is how you find European index funds. Yahoo lists many UCITS mutual funds under Morningstar IDs (`0P0000…`): search the fund's ISIN and pick the result.

**Portfolio.** Each position has these fields:

- **Quantity** and **average cost per unit**.
- **Cost currency**: the currency you paid in. If you bought a US stock from a EUR account, enter the EUR cost per share, and P&L will include the FX effect exactly. If the cost currency differs from the base currency, the cost is converted at today's FX rate.
- **Account** and **Group**, used to group the treemap.
- **Index funds** (Vanguard, Fidelity, Amundi, iShares index funds…): open *Index fund?* in the dialog and pick a popular one, or type any fund's ISIN in Symbol. The app finds Yahoo's listing for it (mutual funds appear under a Morningstar id like `0P00000WLG.F`) and its last NAV. Funds have one price a day, published the next working day, so the table shows the NAV's date and "Today" is the last NAV's change. Look-through exposure recognises their index from the name (MSCI World, S&P 500, emerging markets, Europe, global bonds…).
- **Manual price**, for assets Yahoo doesn't cover (pension plans, some funds). Update it whenever you like.

**Portfolio sub-tabs.**

- **Holdings** is the heatmap and table. Each row has **Sell**, **Edit** and **Delete**. A **Vs index** column shows each position's return minus the benchmark's return over the same dates, in percentage points. It only appears for buys that have a purchase date.
  - A switch above the heatmap, **▦ Heatmap / ∿ P&L over time**, replaces the heatmap with a chart of your profit and loss (P&L) since your first buy. **Unrealized P&L** is, for each day, the value of what you held at that day's prices minus what those units cost (converted at that day's exchange rate); its last point is the live *Unrealized P&L* box. **Total incl. realized** is value minus the net money you put in, so it also counts gains from sales, dividends and currency effects. Show it in money or as % of cost, over 1M to All. Hover for the day's value and cost; the header shows today's figure, the change over the chosen range and the best and worst day. Green above zero, red below.
- **Sell targets** monitors every open buy (lot) separately. Type your own **target**, **stop loss** and **trailing stop** (as a price or a % of the buy price) and click suggestions, or switch to **automatic exits**:
  - **Automatic exits** (*Exits: Automatic for all*, or **Auto** on one row; a row's own switch wins). The Pi sets the stop and target from the zones below and updates them at every check, with no browser open, so the page and the Telegram bot use the same numbers (`app/autoexit.py`). The **stop only moves up**, like a broker's trailing stop: half a daily move under the nearest strong support within 6 daily moves, or under a resistance the price has broken; with no support that close, 3 daily moves under the highest price since you switched it on (so a buy that already fell isn't stopped out on the spot). The **target** is the nearest resistance paying at least 1.5× what the stop risks from today's price; after 2 closes more than a daily move above it, the stop goes under it and the target moves to the next resistance (none left: the analyst consensus if high enough, otherwise no target). Telegram sends 🔼 when an automatic stop is raised or a target moves (event *Automatic exits*). Switching a buy resets its levels; your typed values are kept for manual mode.
  - **Resistance and support zones** from daily closes of the last 3 years, with bad ticks removed (Hampel filter plus one-day spikes that revert). Turning points are found with 5-, 10- and 20-day look-backs and kept only if at least two agree. They are grouped into zones as wide as the asset's typical daily move, and ranked by touches, with recent touches weighted more (half-life one year). Chips under the target show the strongest zones above the price with their touch count (`3×`). Chips under the stop sit half a daily move below the strongest supports. Closes are the prices as traded (not adjusted for dividends).
  - **Analyst consensus**: Yahoo's mean target, its upside and the number of analysts for stocks. For **ETFs** an **implied target**: each top holding's consensus upside weighted by its share of the fund, with the coverage shown (e.g. top 10 = 38% of an S&P 500 fund); funds Yahoo has no holdings for use the holdings of an ETF on the same index (as in Exposure). The uncovered part is assumed to behave like the covered part, and FX is not included unless the fund is hedged. Crypto has no analyst coverage. It says **likely to break** when the consensus is more than 5% above the nearest resistance, and **★ agrees** when a resistance zone is within 3% of it.
  - **Volatility (chandelier) trailing stop**: switch the trailing stop from **%** to **×ATR**, which means the highest close since the buy minus k × the typical daily move (22-day average of close-to-close changes). The highest of the fixed stop, % trailing and ×ATR trailing is used.
  - **Chance to touch** the target, the stop or any zone within 3 months, 6 months or 1 year, from the asset's own volatility, assuming no trend.
  - **Broke out**: the price closed for 2 days more than one daily move above your target, or above a resistance it was under in the last 4 weeks. **Raise stop** moves the stop half a daily move under that level and the target to the next resistance, instead of selling.
  - Each row also shows the peak since the buy, a stop · buy · now · target bar with the zones shaded, the distance to the target and the stop, the P/L at the target after the account's sell fee, and a status: *Broke out*, *Target hit*, *Stop hit*, *Near target*, *Near stop*, *Watching* or *No exit set*. Alerts show as a count on the tab.
  - **Sell** opens the sale dialog prefilled. **All buys** copies a lot's exits to every buy of the same asset. **Fill buys that have no exit yet** sets default exits in one go. Nothing is sold automatically. Later buys of an asset are flagged **FIFO n/m**, because a sale always uses the oldest buy first.
- **Telegram alerts** (panel at the top of Sell targets). The Pi checks your buys every 15 minutes (see *Background refresh*), using the same rules as the tab, even when no browser is open. It sends a message only when something **changes**: a target hit, a stop hit (fixed, % trailing or ×ATR), a breakout with the suggested new stop and target, an automatic stop raised or target moved, near target or near stop (optional), earnings within N days, and **golden / death crosses** (below). There's a cooldown so a price flapping around a level doesn't spam you, and an optional daily summary at a time you choose. Setup:
  1. Create a bot with **@BotFather** (`/newbot`).
  2. Paste the token in the panel, or set `TELEGRAM_BOT_TOKEN` in `.env`, which is safer. The token is stored only on the Pi and is never returned by the API or included in backups.
  3. Press **Link my Telegram** and **Start** in the bot. Only the chat that sends the one-time code is linked; messages from any other chat are ignored.

  **Golden cross / death cross**: the 50-day simple moving average (SMA, the plain average of the last 50 daily closes) crossing above (golden 🌟) or below (death 💀) the 200-day SMA, for your holdings and, by default, the Highs & lows watch list (*Crosses for* switches to holdings only). Only completed daily closes count, so a cross is announced once, after the close (from 22:15 local time, when US markets have closed). The message gives both averages, the close against the 200-day average and the previous cross. The first time the Pi sees a ticker it only announces a cross from the last 2 sessions. The panel lists each ticker's current state and the date of its last cross. It's a lagging trend signal: it confirms a move that has already happened.

  Commands in the chat: `/status`, `/summary`, `/crosses` (50-day vs 200-day state of each ticker), `/mute [hours]`, `/unmute`. Buys without any exit set are skipped unless you tick that option. The bot answers only the linked chat.
- **Highs & lows** shows, for each holding and for the last 15 days, 6 months and 1 year:
  - the lowest and highest price (intraday or closing), with dates;
  - how far today's price is from each one, and where it sits in that range (the bar);
  - the change over the period;
  - the biggest one-day rise and fall.

  You can add tickers you don't hold (search box at the top). They're saved with your settings and marked *watch*. When Yahoo's history for a listing is short (common with Munich and other secondary listings), the earlier part comes from another listing of the same fund or an ETF on the same index, as in Risk. The row then says *via SYMBOL*, and highs and lows from that part are estimates.

  Badges flag a new high or low and a record day. Each badge names only the longest window in which it holds, since a 1-year high is also a 6-month high. The cards at the top list which holdings are at a high or a low in each window. The **Intraday / Close** switch picks what min and max mean. *Intraday* (the default) uses each day's lowest low and highest high from Yahoo, as charts do. Bad ticks, meaning a high or low far beyond both that day's and the previous close, fall back to the close. *Close* uses closing prices only. The biggest one-day rise and fall are always close to close.
- **Risk** replays today's holdings and weights over the last 1, 3 or 5 years of prices, in your base currency. It has its own benchmark picker (MSCI World by default), and each option shows its correlation with your portfolio, with ★ on the best fit. If the benchmark used by Performance and "Vs index" fits much worse, a button lets you switch that one too. Holdings with a short price history (for example a Munich listing Yahoo barely covers) borrow the earlier part from a proxy. The app tries, in order: a ticker you type in the table, another listing of the same fund (same root ticker, currency and price), then an ETF on the same index (in its local currency if your fund is hedged). This way they're never treated as cash.
  - Volatility, max drawdown (peak, trough, recovery and how long it lasted), distance from the last peak, worst month and beta/correlation vs the benchmark, next to the same figures for the benchmark. There's also the max drawdown of the portfolio you actually held, time-weighted so contributions don't count. It starts on the first day you held at least 3 effective positions with none above 50% of cost, so a period when you owned a single stock doesn't count as a portfolio drawdown. That earlier figure is shown alongside.
  - A drawdown chart, your mix against the benchmark.
  - Per holding: weight vs **share of the risk** (variance contribution), volatility, beta, correlation with the index and with the rest of the portfolio, max drawdown, distance from its peak, and foreign-currency exposure.
  - A correlation heatmap.
  - **Concentration**: top 5 holdings, effective number of holdings, and the top companies once funds are looked through.
  - A **stress test**: choose the moves for stocks, crypto, bonds, gold and foreign currencies, or a preset. Each stock or equity fund moves by its beta.
  - **Past crises** (COVID 2020, 2022 bear, crypto winter, Aug 2024, 2025 tariffs) replayed on today's portfolio. Holdings bought or listed later are estimated from beta × index (BTC for crypto).
  - An **earnings calendar** for your stocks: the next report date, expected EPS, the last 4 surprises, the typical price move after a report, and how far your stop is. The Risk tab shows a count when a report is within the warning window (7 days by default), and Sell targets rows show an *earnings* pill in the 14 days before. The pill turns amber when the stop sits inside the typical earnings move.
- **Ideas** is a stock screener that changes with your portfolio. It is a screen, not advice. There are two lists: **Spain** (the IBEX 35) and **World** (about 100 large caps from the US, Europe, Japan, Asia, Canada and Australia). You can add your own tickers to either list. Each stock gets eight 0–100 factor scores, each a percentile within its list:
  - **Fit**: sectors and regions where your stocks (with funds looked through) are below a global index; low correlation with your current holdings; a penalty for companies you already own, directly or through funds.
  - **Value**: P/E, P/B and EV/EBITDA, each compared with the same sector.
  - **Quality**: ROE, operating margin and debt.
  - **Growth**: sales and earnings growth.
  - **Momentum**: 12-month return excluding the last month, and distance from the 52-week high.
  - **Analysts**: consensus upside and recommendation.
  - **Income**: dividend yield **net of the foreign withholding a Spanish resident can't credit**, which is the part above the usual 15% treaty rate. Spanish dividends lose nothing.
  - **Low risk**: low volatility.

  A third list, **Commodities**, covers gold, silver, platinum, palladium, copper, aluminium, Brent, WTI, natural gas, wheat, corn, soybeans, coffee, cocoa and sugar (front-month futures on Yahoo). Commodities have no earnings, so they're scored on different factors:
  - **Diversify**: low correlation with your portfolio and with world stocks.
  - **Crisis hedge**: average return during the 2020, 2022, Aug 2024 and 2025 stock-market falls.
  - **Trend**: vs the 200-day average, and whether the 50-day average is above the 200-day.
  - **Momentum**, **Pullback** (how far below the 1-year high) and **Low risk**.

  Each commodity shows how to buy it as a UCITS ETC (name, ISIN, TER) and whether that product is physical (follows spot) or futures-based (its return differs from spot because of the roll). There are broad commodity ETFs for the rest, and your portfolio's asset-class mix is shown alongside. Commodities have their own presets (Balanced, Diversify me, Crisis hedge, Trend, Contrarian).
  Presets (Balanced, Diversify me, Value, Quality, Growth, Dividends) or Custom sliders weight the factors, and the ranking updates instantly. Each row explains why it ranks there and flags problems: high debt, payout above 100%, falling earnings, a sector you're already heavy in, or a stock you already hold. Company data comes from Yahoo and is fetched in the background the first time each day (about 100 calls for World); prices, momentum and fit update with the page.
- **Performance vs index** compares your portfolio with a "shadow portfolio". Every euro you invested or took out on a date is treated as a buy or sell of the benchmark on that same date. It shows both gains, the difference, and the money-weighted annual return (XIRR) for you and for the index. The chart plots your portfolio value, the index value and the net amount invested. The default benchmark is IWDA.AS (MSCI World in EUR), and you can switch to VWCE, the S&P 500, the Nasdaq-100, emerging markets, the Stoxx 600 or any other ticker. Manual or unpriced assets are carried at cost.
- **Allocation** lets you pick what to allocate by (my groups, asset type, account, sector or each asset) and set a target % for each bucket. It shows the current %, how far each bucket has drifted, and how much to buy to reach the target. **Measure by** compares against market value or money invested. **To reach target** sets how the table gets there:
  - **Buy only** (the default) never suggests selling. The most overweight bucket shows *hold* and fixes the total. Every other bucket is topped up to its target % of that total, and the footer shows the new money needed in all.
  - **Buy & sell** rebalances the current total, buying some buckets and selling others.
- **Next order** (in **Allocation**): you enter a goal for total money invested, your monthly contribution and the maximum number of orders per month (1–3), and it tells you what to buy this month. It works on the money you've invested in each bucket, buys only, and uses whole orders to keep fixed fees low.
  - **How it picks:**
    1. Each bucket's remaining need towards your target % of the goal is worked out by "water-filling". Buckets already above their share get no new money.
    2. The money is cut into whole orders, so each bucket gets a whole number of them.
    3. This month's order goes to the bucket furthest below its target.
  - After you record the buy (the **Buy…** button pre-fills ticker, quantity and fee), the next order updates. It works for any horizon.
- **Monthly plan** (below **Next order**, using the same inputs) shows the whole path to the goal:
  - the month you reach it and the number of orders;
  - estimated fees, compared with splitting every month across every asset;
  - a month-by-month list (12 months at a time) and the final allocation against your targets.
  - Plans longer than 100 years are only listed for their first 1,200 months.
  - **Projection (Monte Carlo):** 2,000 simulated futures, month by month, using your expected yearly return (default 6%) and the volatility of the mix. That volatility comes from 3 years of prices of your target mix when you allocate by asset, or of today's portfolio otherwise; you can also type your own. Monthly returns are fat-tailed (Student-t, 5 degrees of freedom). You get the median path with bands for half and 80% of the paths, the **chance of reaching a value you choose** by the goal date (default: the goal), the chance of ending below the money invested, and the same figures per year in the table.
  - **Projected allocation:** a stacked chart (as % or as money) of what you'll have invested in each asset, month by month, plus a table with each asset's share (and €) now, at the end of each year and at the goal, next to its target.
- **Allocation targets for real assets:** in **Allocation**, "Add an asset you don't hold yet" searches real tickers on Yahoo, by name, ticker or ISIN.
  - With "Allocate by: Each asset", the asset gets its own target.
  - With "Asset type" or "Sector", it counts toward its type or sector bucket.
  - With "My groups" or "Account", you can still type a label of your own. Picking a ticker there switches to "Each asset".
  - In **Next order**, the **Buy…** button opens a buy pre-filled with the ticker, price, quantity and fee.
- **Exposure** shows what you really own once your funds are broken down into their holdings, by company, sector, country or currency, split into "direct" and "through funds".
  - It flags overlaps, for example a stock you hold directly that is also inside your S&P 500 ETF.
  - Fund holdings come from Yahoo's published top holdings (usually the top 10); the rest of each fund is shown as "Other holdings of …".
  - Countries and currencies for funds use approximate index weights, detected from the fund name, and you can change the profile per fund.
  - Hedged share classes count as their hedge currency.
- **Costs** shows the fees you've paid (total, this year, and as a share of traded volume), broken down by account and by year, plus your most expensive trades by fee %.
  - It also shows the yearly running cost of your funds (TER).
  - You can set a fee rule per account: a fixed €, a %, a minimum. The buy and sell dialogs then pre-fill the fee, and **Fill missing** applies the rule to past trades that have no fee.
- **Taxes · ES** is an IRPF estimate for the base del ahorro, in EUR. It is not tax advice.
  - It uses the 2025+ savings scale (19/21/23/27/30%) and FIFO cost at the FX rate of each date.
  - It applies the **2-month rule** (losses deferred when the same security is bought 2 months before or after, and released when those shares are sold).
  - It applies the 25% offset between gains/losses and dividends, and carries losses forward for 4 years. You can add losses from years before you used the app.
  - **Dividends and double taxation** (art. 80 LIRPF): each dividend records what the source country withheld, the Spanish 19% if your broker applies it, and the source country (automatic from the company or the listing, or picked by you). Foreign tax is credited **per country** up to the least of what was withheld, the treaty rate (15% for the US with a W-8BEN and most of Europe; Denmark has no treaty) and the Spanish tax on those dividends at your average savings rate. The table *Dividends · double taxation* shows what's credited, what was withheld above the treaty (reclaim it from that country) and what's lost. Spanish withholding is a payment on account: it comes off in full, and the *Left to pay* / *Refund* box shows the result.
  - For the current year it also shows "if you sold today" (extra tax per position), losses you could sell to offset gains, and the date until which you shouldn't buy back what you sold at a loss.
- **Transactions** lists every buy, sale and dividend, with a yearly summary: gains, losses, net realized, gross dividends, tax withheld, net dividends and fees.
  - Sales are matched to your oldest buys first (**FIFO**) per asset and account.
  - Costs and proceeds are converted at the **FX rate of each date**. Buy fees are added to the cost and sale fees are subtracted from the proceeds.
  - The app won't save a sale (or an edit or deletion of a buy) that would leave you selling more than you held on that date.
  - Hacienda applies FIFO across all your brokers for the same security. If you hold the same ISIN in two accounts, check the result.

**Analysis.** Bar sizes go from **1m, 5m, 15m, 30m, 1H, 4H** to **D, W, M**, like TradingView. Yahoo keeps 1-minute bars for about 7 days, 5–30-minute bars for 60 days and hourly bars for 2 years; 4H bars are built from the hourly ones. *1D* and *5D* in the range bar show the last 1 or 5 sessions. Intraday times are in your time zone. With *Real-time* prices the last candle moves with each trade. Otherwise intraday charts reload every 30 s while you're on the tab. A candlestick chart for any ticker: search one, or pick from your holdings, your Highs & lows watch list or recent tickers. **Chart** in Holdings and *chart* in Highs & lows open the ticker here.

- **Chart:**
  - **Bars and types:** daily, weekly or monthly bars; candles, Heikin-Ashi, OHLC bars, line or area; optional log scale.
  - **Other chart types:**
    - Renko, Kagi (thick yang / thin yin) and Three Line Break.
    - Point & Figure, using the high/low method with an ATR, fixed or % box. It marks double and triple top breakouts and bottom breakdowns, with a vertical-count price objective.
    - CandleVolume and EquiVolume, where bar width is proportional to volume.
    - Seasonality: average and median return by calendar month, the % of years each month was up, and a year × month table.
  - **Ranges:** 1M to All, the full history Yahoo has.
  - **Navigation:** scroll to zoom and drag to pan. Pane borders can be dragged.
  - **Legend:** shows open, high, low, close, change and every indicator's value at the crosshair.
- **Indicators**, each with editable parameters and saved with your settings:
  - **Overlays:**
    - 4 moving averages (SMA, EMA, WMA, HMA, DEMA, TEMA or KAMA);
    - MA Envelopes, the Guppy MA ribbon and the Williams Alligator;
    - Chandelier Exit and ATR trailing stop;
    - linear regression forecast and channel, and ZigZag;
    - Volume-by-price for the bars on screen, with the point of control marked;
    - Elder Impulse bar colours;
    - Bollinger, Keltner and Donchian channels;
    - Ichimoku, including the cloud projected ahead;
    - Parabolic SAR, Supertrend and anchored VWAP.
  - **Levels:** the Sell targets support/resistance zones, previous-period pivot points, auto-Fibonacci over the visible range, the 52-week high and low, and golden/death cross markers.
  - **Your own data:** your buys, average cost, stop and target.
  - **Patterns:**
    - About 40 candlestick patterns: doji types, hammer and hanging man, stars, engulfing, harami, piercing / dark cloud, tweezers, kickers, soldiers and crows, three inside/outside, tasuki gaps, rising/falling three methods and others.
    - Gaps, shaded until they're filled.
    - Chart patterns, detected from ZigZag swings (experimental: check them by eye):
      - double and triple tops and bottoms;
      - head & shoulders and inverse head & shoulders;
      - ascending, descending and symmetrical triangles;
      - rising and falling wedges, and rectangles;
      - flags and pennants.

      Each one shows its neckline or boundaries, whether it's still forming or confirmed, and a measured-move target.
  - **Panes:** volume, RSI, MACD, Stochastic, ADX/DMI, ATR, OBV, MFI, CMF, CCI, Williams %R and rate of change.
- **Drawing tools**, saved per ticker:
  - **Lines:** horizontal line; trend line, extended to today; Fibonacci retracement between two clicks.
  - **More:** Andrews' Pitchfork (3 clicks); Fibonacci fan, arcs and time zones; Raff regression channel; speed resistance lines; cycle lines. A preview follows the mouse while you place them.
  - **Measure:** the % change, bars and days between two points.
  - **⚓ VWAP:** sets the anchor date for the anchored VWAP.
  - **Escape** leaves a tool.
- **Valuation** (expensive or cheap?):
  - **Ratios:** trailing P/E (price ÷ earnings per share, EPS, of the last 12 months), forward P/E (price ÷ analysts' EPS estimate for the next 12 months), PEG (P/E ÷ expected EPS growth), earnings yield, P/S (price ÷ sales), P/B (price ÷ book value) and EV/EBITDA (enterprise value ÷ earnings before interest, taxes, depreciation and amortisation).
  - **Against its own history:** a 10-year chart of the stock's weekly trailing P/E, built from its quarterly reported EPS. It shows the 5-year median and usual range, today's percentile, and the price the stock would have at its median P/E.
  - **Against its sector:** median multiples of its sector and industry peers among the ~130 large caps of the Ideas screener, fetched in the background the first time.
  - **Against the market:** the P/E of the S&P 500 and Europe, plus the home market for Spanish, Japanese and UK stocks, taken from index ETFs.
  - **Funds** without their own P/E use the ETF on the same index.
  - **Summary:** plain-language notes and a glossary of the ratios.
- **Latest results** (quarterly or annual):
  - **What it compares:** the last reported period against the 3 before it, and against the same quarter a year earlier (YoY, year over year) where Yahoo has it.
  - **Income statement:** revenue, gross profit and margin, operating income and margin, EBITDA, net income and margin, diluted EPS (accounting), R&D.
  - **Earnings release:** the EPS as announced (usually adjusted), the analysts' estimate and the surprise.
  - **Cash flow and balance sheet:** operating cash flow, capex, free cash flow (FCF) and its margin, cash, debt, net debt, share count.
  - **On screen:** a revenue and margin chart with beat/miss dots, plain-language notes (growth, margin trend in percentage points, beat/miss track record, cash conversion, buybacks or dilution), the next report date and a glossary.
- **Revenue vs net income:** area chart of revenue and net income, with optional operating income.
  - **Views:** TTM (trailing twelve months: each point adds up the last 4 quarters), annual or quarterly. Losses show in red below zero.
  - **Hover:** values and margins for that period.
  - **Summary:** revenue CAGR (compound annual growth rate) over the whole period and over the last 5 years, net margin now vs its average and range, and the periods with losses.
  - **Where the data comes from:**
    - **SEC filers** (US companies, plus foreign ones filing 20-F/40-F, such as TSM or ASML): about 15 years from the 10-K/10-Q filings in SEC EDGAR's XBRL API. Q4 is derived as the full year minus Q1–Q3, and the history is cached for a week.
    - **Other companies:** Yahoo's last ~4 years and recent quarters.
    - **If the SEC refuses with a 403 error:** set `STONKS_SEC_UA` in `.env` to your name and email; the SEC asks API users to identify themselves.
- **Readings table:** every indicator's value on the last bar, with a neutral reading (above/below, overbought/oversold, crossed up/down on a date, squeeze) and a ↑ / ↓ / · tally per group. It describes what the indicators show; it is not a forecast. The **Patterns** group adds:
  - Elder impulse;
  - candlesticks on the last 3 bars, and recent chart patterns with their targets;
  - the nearest unfilled gaps;
  - the last ZigZag swing and the regression slope with R²;
  - the Point & Figure signal and objective, and the Kagi state.
- **Data:** indicators are computed in the browser from daily OHLCV from Yahoo, with bad ticks cleaned. Weekly and monthly bars are built from the daily ones. Listings with short Yahoo history are priced from their main listing, as everywhere else in the app.

**Market hours.** Each row shows the exchange's status (open, lunch break, pre-market or after-hours, closed or holiday), a live countdown, today's session times and its main index's 1D change. The timeline covers your day (or the next 24 hours), with a line marking the current time.

- **Times** switches the session times between your time zone and the exchange's local time.
- **Choose markets** picks from about 30 exchanges plus FX, CME Globex and crypto.
- Below the timeline is a list of holidays and early closes for the next 14 days.

**Pre-market & after-hours (US)**, at the top of Market hours:

- **Session status.** Where the US session stands: pre-market 04:00–09:30, regular, after-hours 16:00–20:00 New York time, or closed. It shows when the current phase ends, what comes next, and upcoming holidays and early closes.
- **Overnight gauges.** S&P 500, Nasdaq 100, Dow and Russell 2000 futures (they trade almost round the clock and show where Wall Street is heading), the VIX (expected volatility), oil, gold and EUR/USD. Each shows its change since the previous settlement or close and a small 20-day sparkline.
- **Your US stocks and ETFs, plus US tickers on your Highs & lows watch list.** For each one:
  - the regular close and the pre-market or after-hours price with its time;
  - the change against the regular close;
  - what the move means for your position in your currency, and the total: "if the US open matched these prices".
- **Elsewhere in the app.** The same move appears as a small *pre −0.4%* / *after +1.1%* badge in Holdings, and as a line under the price in the ticker sheet.
- **Your ETFs listed in Europe** (VWCE.DE, IWDA.AS, IS3N.DE…). Their exchange (Xetra, Euronext: 09:00–17:30) is closed most of the day, so they get an **indicative value**: each country's weight in the fund × that market's move since the fund's last close, converted into the fund's currency.
  - **Weights** come from the fund's index profile, the same one used in Exposure (MSCI World ≈ 72% US, 5% Japan…). Countries without a gauge are left out and the rest is scaled back to 100%.
  - **Gauges:** S&P 500 futures for the US (Nasdaq 100 futures for Nasdaq funds), Nikkei 225 for Japan, Hang Seng for China, and so on. A market that hasn't traded since the fund's last close counts as unchanged: Europe before 09:00 contributes 0.
  - **Currency:** funds that aren't hedged gain when the dollar, yen and so on rise against the fund's currency. *EUR Hedged* classes ignore currency.
  - **Display:** the estimated price, the move, and what it means for your position. Tap ▸ for each country's contribution. Holdings shows a dashed *est +0.4%* badge, and the ticker sheet shows an *Indicative now* line.
  - **Open hours:** while the exchange is open, the fund's own live price is shown instead.
  - **Caveat:** it is an estimate, not a quote. The real opening price also reflects spreads and demand.
- **Data.** From Yahoo's quote for each ticker, refreshed every 30 s while a page shows it. Yahoo has no pre-market trades for European listings. Some brokers, such as Trade Republic, quote them from 07:30 on their own venue, which is why the indicative value above exists.

**Searching by ISIN.** Yahoo lists many European funds under their ISIN on Stuttgart (for example *IE00BNRQM384.SG*), and those lines have no prices. When a search by ISIN only finds such a line, the app looks up the same fund by name and lists its real tickers first. The ISIN line is greyed out as *no prices on Yahoo*. If you pick it anyway, in any search box, the app switches to the fund's listing with prices, Xetra first, and tells you so.

**Dividends** (Market hours, **💰 Dividends ↓**) follows the payouts of everything you hold:

- **Words used.** The *ex-dividend date* (ex-date) is the first day a buyer no longer gets the coming payment: you must own the units **before** it, and the units you held then are what you're paid on. The *pay date* is when the cash arrives, usually 1–6 weeks later.
- **Summary boxes:**
  - what you can expect per year, gross: each payer's latest regular amount × its frequency × your units;
  - what's due in the next 90 days;
  - what you've received this year and all-time, as recorded;
  - how many past payments are still to record.
- **Monthly bars:** received dividends for the last 12 months (recorded, net), and expected ones for the next 12 (gross, by ex-date month). Hover a month for the detail.
- **One row per payer:**
  - frequency (quarterly, twice a year…) and last ex-date with its amount per share;
  - next ex-date, and its payment date when Yahoo has published it. Otherwise it's marked *est.*, estimated from the usual spacing with the last amount;
  - your units and the expected gross amount;
  - TTM (trailing twelve months) yield: last year's dividends ÷ today's price;
  - yield on cost: the yearly payout rate on what you paid;
  - estimated income per year, and what you've recorded.
- **Click a row** for its payment history and **your payments**: every ex-date of the last 2 years you held units for, with the units you held then and the expected gross. Each one shows *Recorded* (a dividend of that ticker recorded from 5 days before to 75 days after the ex-date), *Awaiting payment* (ex-date less than 45 days ago) or *Not recorded*. **Record** opens the Dividend dialog prefilled with the expected gross and currency; replace them with what your broker paid and the tax withheld.
- **Funds that don't pay out:** accumulating funds (*Acc* in the name) and funds without distributions are listed apart, as are stocks without a dividend and crypto. A fund priced from another listing (*via IBCF.DE*) uses that listing's dividends.
- **Telegram:** the *Dividends 💰* alert (on by default) tells you N days before a published ex-date (the *Earnings & ex-dividend: days before* setting), with your units and the expected amount, and on the payment day. Estimated dates never trigger alerts.
- **Data:** Yahoo's dividend history and calendar, cached 12 hours, refreshed in the background every 3 hours. Amounts are gross per share in the listing's currency; the payment you get is net of tax withheld at source (for example 15% on US stocks with the W-8BEN form, the US tax treaty form) and converted by your broker.

Schedules come from [`exchange_calendars`](https://github.com/gerrymanoim/exchange_calendars). Its holiday data ships with each release, and a few exchanges (Shanghai, Mumbai, Singapore) only have holidays recorded through the current year. When that data runs out, the row shows "calendar outdated"; rebuild with `--pull` to update it. FX (Sunday 17:00 to Friday 17:00 New York time), CME Globex (Sunday to Thursday 18:00 to 17:00 New York time) and crypto (24/7) follow fixed weekly rules and ignore holidays. US pre-market (04:00) and after-hours (until 20:00 ET) are shown for NYSE / Nasdaq.

**Settings.** Choose between the classic red/green scheme and a colorblind-safe red/blue scheme, ticker or name labels, the auto-refresh interval (off, 30 s, 1 min, 5 min or 15 min), and JSON export/import.

## Background refresh (no browser needed)

The Pi refreshes the data and runs the alerts on its own, whether or not a page is open. The page and the Telegram messages read the **same shared results**: whatever the worker computed last is what you see. When you add a buy or change a setting, those results are cleared and recomputed on the next read.

| Job | While markets are busy* | Otherwise |
| --- | --- | --- |
| Portfolio prices | every minute (`STONKS_QUOTE_TTL`) | 15 min |
| Telegram alerts check, golden / death crosses | every *Check every* minutes (15) | hourly |
| Sell-target levels, Highs & lows (with the watch list) | 15 min | 2 h |
| Markets heatmaps (every board) | 10 min | 2 h |
| P&L history | 1 h | 6 h |
| Earnings dates | 6 h | 6 h |

\* Weekdays 08:00–22:30 in the container's time zone (`TZ`, Europe/Madrid by default), which covers the European and US sessions, or always if you hold crypto. To stop the heatmap refresh on a slow Pi, set `"worker": {"boards": false}` in settings.

**Real-time prices** (Settings → *Live prices* → *Real-time*):

- **How it works.** The Pi opens Yahoo's streaming feed (a WebSocket that pushes each new trade price) for the tickers on screen: your holdings, the Markets board shown, the Analysis chart, or the open ticker sheet. It pushes every change to the page, about once a second.
- **What updates.** Prices, values, P&L (profit and loss) and the summary boxes update in place. The heatmap redraws every few seconds. In Analysis the last candle moves with each trade, and a trade past the end of the bar opens a new one.
- **What still refreshes on a timer.** The full results (totals, alerts, charts) refresh every 15 s as before.
- **Status.** The header shows a pulsing red dot and *real-time*.
- **Limits.**
  - Yahoo's feed is as real-time as its website: most US and many European exchanges are live, and some are delayed.
  - The feed only covers what's on screen, and closes when no page is open.
  - It reconnects by itself if it drops.
  - `/api/worker` shows its state: connected, tickers, messages and last error.

**Dashboard PIN lock.** The whole dashboard is behind a PIN, enforced on the Pi: every `/api` call without a session gets a 401 (unauthorized), so a locked dashboard serves no data, not even to `curl`.

- **First visit.** Choose a PIN (4–8 digits; 6–8 is safer).
- **Auto-lock.** After **10 minutes without use** (Settings → *Security*: 1–240) the dashboard locks, and every open tab reloads into the lock screen.
  - Only your activity counts: clicks, keys, scrolling and touches, reported to the Pi at most every 30 s.
  - The page's own background refreshes don't count, so an open but unused tab locks too.
- **Locking and the PIN.** The lock icon in the header (Settings → *Lock now* on phones) locks at once. Settings → *Security* also changes the PIN; other browsers then have to enter the new one.
- **Session cookie.** Unlocking sets a random session cookie that scripts can't read (HttpOnly) and that other sites can't send (SameSite=Strict). Requests that change something from another origin are refused. Sessions live in memory, so restarting the container locks every browser.
- **Wrong PINs.** 5 wrong PINs block attempts for 15 minutes.
- **Forgot the PIN.** On the Pi:

  ```bash
  sudo docker exec stonks-dash python -m app.auth reset
  sudo docker restart stonks-dash
  ```

  This deletes the PIN and the saved Trade Republic session; your portfolio data stays. Then set a new PIN in the page.
- **How the PIN is stored.** It isn't, as such. It derives a key with scrypt (deliberately slow and memory-hard) together with a random secret kept outside the database: `STONKS_SECRET` if set, otherwise `/data/.stonks_secret`, mode 600. A right PIN is one whose key decrypts the vault (AES-GCM).
  - A copy of the database alone reveals nothing.
  - Someone with the whole `/data` volume could try every 4–8-digit PIN offline, so keep the volume private and use 6–8 digits.

**Trade Republic live prices** (the **TR** button in the header). Once you connect Trade Republic, it becomes the first source of live prices for **every ticker on screen**, not just your TR holdings:

- **What it covers.** Your holdings at any broker (Revolut, Coinbase…) plus what the open page shows: the Markets board, the Analysis chart, the ticker sheet. The tickers stay priced for 90 s after the last page closes.
- **Venues.** Each instrument is priced on the venue the TR app shows for it: the instrument's own trading venue as TR reports it, else TIB, else Lang & Schwarz Exchange (LSX, 07:30–23:00); venues TR marks inactive are skipped. That covers US stocks before the US open and the European ETFs Yahoo barely updates. `/api/tr/venues?symbol=ICOM.L` shows TR's quote on every venue, for checking a price against the app.
- **Fallback.** Anything TR doesn't list (indices, FX, futures), or hasn't priced in the last 2 minutes (venue closed, connection down), keeps its current source: Yahoo, or another listing of the same fund (*via IBCF.DE*).
- **Matching.** Each ticker is matched to a TR instrument through TR's search: by ticker first, or failing that by price (within 2.5%). The result is cached for a week; a miss is retried after a day. The panel's *Other tickers on screen* table shows each match: type an ISIN to choose one yourself, *none* to keep the current source, *auto* to look it up again.
- **Charts.** The ticker sheet's **1D** and **1W** charts, and the **last 5 days of intraday bars** in Analysis (1m–4H), come from TR's price history, converted to the listing's currency. Older bars and longer ranges stay Yahoo's; Analysis tags the chart *last 5 days: TR*.

- **Connecting.** Click **TR**, enter your phone number (`+34…`) and your Trade Republic PIN, then confirm the login in the Trade Republic app (or type the code from your authenticator app; a wrong code can be retried).
- **Matching.**
  - The panel lists your TR holdings with their names, venues and the ticker each one is shown as.
  - It matches them by ISIN (the 12-character security code) and the instrument's name against the tickers you hold, preferring positions whose account contains "Trade Republic". You can pick another ticker, or *don't use*.
  - *Dashboard units* counts your Trade Republic account, or all accounts if none is named that, and turns amber when it differs from TR.
- **Prices, as in the TR app.**
  - **Price:** those tickers get TR's `last` price (the one TR values your portfolio with) instead of Yahoo's, converted from euros to the listing's currency. This applies on every page and in the Pi's own totals.
  - **Today's change (1D, Today's P&L):** measured against that venue's previous close (Lang & Schwarz at 23:00), as the app does, not against the home exchange's last close.
  - **Badge:** Holdings shows a green **TR** tag instead of Yahoo's *pre* / *after* / *est* badges, since Lang & Schwarz already trades before and after the US and European sessions.
  - **Hover:** a price shows bid, ask, venue and the euro price.
  - **While connected:** TR stays the source even when the venue is closed (the last price is kept, like the app at night).
  - **Compare with the app:** `/api/tr/quote?symbol=MSFT` shows TR's raw euro prices next to what the dashboard shows and Yahoo's own figures.
  - If TR's prices stop for 2 minutes (venue closed, connection down), Yahoo's take over again.
- **While the dashboard is locked.** The feed keeps running, so the background worker and Telegram alerts keep TR prices.
  - It reconnects by itself after a dropped connection (5 s, then longer pauses up to 5 min).
  - It saves the refreshed session (encrypted) every few minutes.
  - After a container restart it starts again at your next unlock.
  - If TR ends the session (after a while, or when you log in elsewhere), the panel says so: log in again.
- **Security.**
  - Your TR PIN is sent to Trade Republic once, for the login request; the Pi doesn't store it or keep it in memory.
  - The session cookies TR returns are stored encrypted with the dashboard PIN's key (see above).
  - *Disconnect* stops the feed and deletes the session.
- **Unofficial.**
  - Trade Republic has no public API. This uses [pytr](https://github.com/pytr-org/pytr), which talks to the private API of TR's web app as you.
  - It is read-only: holdings, instrument details and prices, no order calls.
  - TR may change the API (rebuild with a newer pytr) or object to automated access under its terms. Use it at your own risk.

**Projection** (Portfolio → *Projection*). A Monte Carlo simulation of your portfolio 10–15 years out (any horizon from 1 to 40 years): 10 000 possible futures. It doesn't predict a value; it shows how wide the range of outcomes is under the assumptions you set.

- **Inputs:**
  - Horizon.
  - What you put in every month, and how much it rises each year. The default is what you invested a month over the last year.
  - An optional target.
  - Amounts in today's money (deflated by the inflation you set) or nominal.
  - Under *Mix and expected returns*: the mix by asset class (stocks & equity ETFs, bonds, commodities & gold, crypto), which starts from today's, and an expected yearly return per class.
- **How a scenario is built:**
  - **The shape comes from history.** Monthly returns per class, from your holdings with gaps filled by long indices (S&P 500, US bonds, commodities, Bitcoin), converted to your base currency. Whole 12-month blocks are drawn at random, the same months for every class, so crashes, streaks and the way classes move together stay in.
  - **The trend comes from your expected returns.** Each class's own historical average is removed and replaced by the return you entered (prudent defaults: stocks 6 %, bonds 3 %, commodities 3 %, crypto 5 %, nominal, before taxes and fees). A strong recent run isn't projected forward.
  - **Classes with short histories.** Before a class's own history starts (crypto from 2014), its months move like the class with the longest history, at its own volatility, so earlier crises stay in.
  - **Rebalancing and contributions.** The mix is rebalanced monthly; contributions are added at each month's end.
- **Results:**
  - The median and the range 8 in 10 scenarios end in.
  - What you put in, and the chance of ending below it.
  - The chance of reaching the target, at the end and by year.
  - The worst fall from a peak along the way, typical and in the worst 5 % of scenarios.
  - A chart of the scenario bands, with what you put in and the target.
- **Repeatable.** The same inputs always give the same numbers, and your inputs are remembered.

**Bonds** (the tab next to Market hours). Government and corporate bonds Trade Republic sells, from any country. It needs Trade Republic connected.

- **Finding bonds.** Search by issuer, country or ISIN (*Spain*, *Bund*, *Telefónica*…); an empty search lists TR's own order, 50 at a time (*Load more*). Filter by type (government / corporate), currency and years to maturity; sort by yield, maturity, coupon or name.
- **What each row shows.**
  - Issuer, coupon, maturity date, years left and the next coupon date.
  - TR's live price, in % of the face value. Hover it for the bid and ask.
  - **Yield**: the yield to maturity if you bought now at TR's ask price, before taxes and fees, with coupons reinvested at the same rate. Accrued interest is added to the quoted price, as on the exchange. While the venue is closed and the quote is one-sided, the yield uses the last price instead.
- **Where the facts come from.** Each bond's details are fetched from TR once, a few a second, and kept for two days, so a new search fills in over a few seconds. TR doesn't document its bond fields: the coupon, maturity and issuer type are read from several possible fields and, failing those, from the bond's name. `/api/bonds/raw?isin=…` shows what TR returned for one bond, so a field read wrongly can be fixed.
- **Phones:** one card per bond, with the yield on the right.

**Live updates while a page is open.** The page opens one Server-Sent Events connection to the Pi (SSE: a single HTTP response the server keeps writing to; `/api/events`). It tells the Pi what it's showing: your portfolio, a Markets board, or the dividends in Market hours. Every **15 s** (Settings → *Live prices*: 10 s to 1 min, or off), the Pi refreshes exactly that and pushes an event the moment the new result is ready. The page reloads only when prices actually moved; otherwise just the *Updated* clock advances. The header then reads *Updated 10:31:05 · live 15s*.

- An edit (a buy, a sale, a setting that changes the numbers) is pushed to every open tab, so they all reload.
- A hidden browser tab closes its connection, so the Pi slows back down to the background rate; the tab catches up when you return.
- If the connection drops, the browser reconnects by itself. Meanwhile the page polls at *Auto-refresh (fallback)*, which also drives Market hours and Analysis.
- Faster rates mean more requests to Yahoo, which blocks clients that ask too often for a while. 15 s for a dozen holdings is fine.
- Behind a reverse proxy (nginx…), response buffering must be off for `/api/events`. The app sends `X-Accel-Buffering: no` for nginx.

The header shows **● Pi 30s ago**: when the background refresh last updated your prices. Hover it for every job, its next run and any error. Green means OK, amber means an error or a late job, red means the worker isn't running. Errors are also in `sudo docker logs stonks-dash`.

## Data notes

- Yahoo Finance is an unofficial source. Some exchanges are delayed by about 15 minutes, and Yahoo rate-limits aggressive clients. The app batches downloads, caches prices for 60 s and history for 6 h, and caches metadata for 24 h in SQLite. A failed metadata lookup is retried after 10 minutes and never cached as a guess.
- Changes are price returns from closes (dividends are not included). 1D compares the latest bar with the previous close. YTD uses the last close of the previous year.
- Yahoo's data for secondary listings of ETFs (Munich, Stuttgart and similar) is often only a few weeks long, stale, or missing intraday highs and lows. When a fund's own history is shorter than about 11 months or more than a week old, the app prices it from another listing of the same fund: same ticker root and same currency, Xetra (`.DE`) first, and the same price within 3% when Yahoo has one. This applies everywhere: price, charts, Sell targets, Risk, Highs & lows and alerts. The position keeps its own ticker and shows *via IBCF.DE* in Holdings. To override, set `price_sources` in settings, e.g. `{"IBCF.MU": "IBCF.DE"}`. An empty value keeps the listing's own prices.
- Indices and futures have no market cap. In market-cap mode, tiles without a cap get the board's median cap; use Equal or Custom weight for those boards.
- If Yahoo changes its API and quotes stop loading, rebuild to pick up a newer yfinance: `docker compose build --pull --no-cache && docker compose up -d`.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/boards` | Boards with their items |
| POST/PATCH/DELETE | `/api/boards[/{id}]` | Board CRUD (`config.size_mode`, `config.group_mode`) |
| POST | `/api/boards/{id}/items` | Add a symbol (`symbol`, `label`, `group_name`, `weight`) |
| PATCH/DELETE | `/api/items/{id}` | Edit or remove a symbol |
| GET | `/api/boards/{id}/heatmap?base=EUR` | Tiles with price, changes and market cap in the base currency |
| GET/POST/PATCH/DELETE | `/api/positions[/{id}]` | Portfolio CRUD |
| GET | `/api/risk?base=EUR&years=3` | Risk of today's mix: volatility, drawdowns, beta, per-holding risk share and correlation, concentration, crisis scenarios |
| POST | `/api/risk/mix` | Volatility of any weighted mix of tickers (`{"weights": {"IWDA.AS": 60, "BTC-EUR": 10}}`) |
| GET | `/api/ideas?universe=spain\|world\|commodities` | Screener: factor scores (0–100), reasons and flags per stock, your sector/region exposure vs the world; company data loads in the background (`progress`) |
| GET | `/api/dividends?base=EUR` | Per holding: payout frequency, last and next ex-date and payment, expected amount, TTM yield, yield on cost, recorded dividends, past ex-dates to record; monthly received / expected; totals |
| GET | `/api/resolve?symbol=IE00BNRQM384.SG` | A listing with prices for what you picked: Yahoo lists many European funds under their ISIN on Stuttgart without any prices, so this finds the same fund under a real ticker (same ISIN or same name on Yahoo's search; Xetra first) |
| GET | `/api/premarket?base=EUR` | US session phase (pre-market / regular / after-hours / closed, holidays), index futures and other gauges, pre-market or after-hours price of your US holdings and watch list with the P&L effect |
| GET | `/api/chart?symbol=SAN.MC&range=1D` | Line chart for the ticker sheet: 1D (5-minute bars, against the previous close), 1W (30-minute), 1M (hourly), 1Y (daily), MAX (weekly); points, reference value, change |
| GET | `/api/ta?symbol=SAN.MC&interval=5m` | Bars for Analysis: `interval` 1m, 5m, 15m, 30m, 1h, 4h (intraday, UTC ISO times) or D (daily, default), plus support/resistance zones |
| GET | `/api/events?watch=port:EUR,heat:1:EUR,sym:AAPL` | Live updates (Server-Sent Events): `hello`, then `update` {key, at, changed} after every refresh of a watched result, `ticks` [{s, p, t, chp, dv}] in real-time mode (with `src: "TR"`, `bid`, `ask`, `eur` for Trade Republic prices), and `clear` after any edit; the watched results are refreshed every `live_seconds` while the stream is open |
| GET | `/api/auth` | Lock state (`no_pin`, `locked`, `unlocked`), minutes before auto-lock, PIN attempts left. Public, like `/api/health` |
| POST | `/api/auth/setup` `{new_pin}` · `/api/auth/unlock` `{pin}` · `/api/auth/lock` | Set the first PIN, unlock (sets the session cookie), lock now |
| POST | `/api/auth/ping` · `/api/auth/pin` `{pin, new_pin}` · PUT `/api/auth/config` `{idle_minutes}` | Report that you used the page; change the PIN; auto-lock minutes |
| GET | `/api/tr` | Trade Republic feed state (`no_session`, `pending`, `connecting`, `live`, `stopped`), holdings with names, venues and tickers |
| POST | `/api/tr/login` `{phone, tr_pin}` · `/api/tr/login/code` `{code}` · `/api/tr/reconnect` · `/api/tr/disconnect` | Log in (confirm in the TR app, or send the authenticator code), restart the feed, delete the session |
| GET | `/api/tr/lookup?symbol=NVDA` | Look a ticker up on TR now: the instrument (ISIN, name, venue) and how it matched |
| GET | `/api/projection/defaults` | Today's value and mix by asset class, default expected returns, each class's past volatility and history start |
| POST | `/api/projection` `{years, monthly, growth, target, inflation, real, mix?, mu?}` | Monte Carlo projection: percentile bands by month, final percentiles, chance of reaching the target, worst falls |
| GET | `/api/bonds?q=spain&page=1` | Bonds TR sells matching the search: issuer, type, coupon, maturity, TR's live price and yield to maturity at the ask |
| GET | `/api/bonds/raw?isin=ES0000012L52` | What TR returned for one bond (details, `bondInfo`, quote) and how it was read |
| GET | `/api/tr/venues?symbol=ICOM.L` | TR's raw quote for a ticker on every venue it trades on, and which one the dashboard uses |
| GET | `/api/tr/quote?symbol=NVDA` | TR's raw prices for a ticker (EUR last, bid, ask, previous close), how they're converted, what the dashboard shows and Yahoo's own figures |
| PUT | `/api/tr/config` `{map: {ISIN: ticker \| "auto" \| "none"}, isin: {ticker: ISIN \| "auto" \| "none"}}` | Choices for your TR holdings, and for any other ticker |
| GET / POST | `/api/worker`, `/api/worker/run?job=` | Background refresh: each job's last run, duration, error and next run; run one job (or all) now |
| GET/PUT/POST | `/api/alerts`, `/api/alerts/config`, `/api/alerts/token`, `/api/alerts/link`, `/api/alerts/unlink`, `/api/alerts/test`, `/api/alerts/check` | Telegram alerts: status and log, settings, write-only bot token, one-time link code, test message, check now |
| GET | `/api/earnings` | Earnings calendar for the stocks you hold: next date, estimates, past surprises, typical move |
| GET | `/api/fin_history?symbol=MU` | Annual / quarterly revenue, net income and operating income (SEC EDGAR for SEC filers, else Yahoo) |
| GET | `/api/financials?symbol=MSFT` | Last quarterly / annual results (income, cash flow, balance sheet), EPS surprises and next report date |
| GET | `/api/valuation?symbol=MSFT` | Trailing / forward P/E and other multiples, P/E history from reported EPS, sector-peer and market comparisons |
| GET | `/api/ta?symbol=NVDA&years=10` | Daily OHLCV (cleaned) for the Analysis tab, plus support/resistance zones and volatility |
| GET | `/api/moves?extra=AAPL,ITX.MC` | Per held ticker (plus `extra`): typical daily move, this week's moves, and for 15 days / 6 months / 1 year the highest and lowest close, distance from them, position in range and biggest one-day rise and fall |
| GET | `/api/targets/levels` | Per symbol: resistance and support zones, typical daily move and volatility, breakout, analyst consensus. Per buy: peak and low since the buy. Exits are the `target_price`, `stop_price`, `trail_pct` and `atr_k` fields of a position |
| GET | `/api/targets/peaks` | Peak and low close since each open, dated buy |
| GET | `/api/portfolio?base=USD` | Positions with value, cost, P&L, day P&L and totals |
| GET | `/api/search?q=` | Symbol search (ticker, name, ISIN) |
| GET | `/api/quote/{symbol}` | One quote |
| GET | `/api/quotes?symbols=a,b` | Several quotes |
| GET/POST/PATCH/DELETE | `/api/transactions[/{id}]` | Sales (`SELL`: quantity, price, fees) and dividends (`DIVIDEND`: amount, withholding) |
| GET | `/api/ledger?base=EUR` | Buys, sales (with FIFO lots and realized gain) and dividends, plus totals per year |
| GET | `/api/performance?base=EUR` | Daily portfolio value, net invested, cost basis of the units held (value − cost = unrealized P&L) and the benchmark shadow portfolio, plus XIRR |
| GET | `/api/exposure?base=EUR` | Exposure by company, sector, country and currency, with funds broken down into their holdings |
| GET | `/api/costs?base=EUR` | Fees by account and year, most expensive trades, fund running costs |
| POST | `/api/costs/fill` | Apply an account's fee rule to its trades that have no fee |
| GET | `/api/tax?year=2026` | Spanish IRPF estimate: per-year base and tax, 2-month rule, carry-forward, what-if and losses to harvest |
| GET | `/api/sessions[?codes=XNYS,XMAD]` | Session schedule (UTC ms), holidays, early closes and the exchange catalog |
| GET/PUT | `/api/settings` | UI settings |
| GET/POST | `/api/export`, `/api/import` | JSON backup |

Interactive docs are at `/docs`.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
node tests/js/planner.test.js
node tests/js/ta.test.js       # indicator math vs reference values from the Python `ta` library
node tests/js/ta-ext.test.js   # extra overlays, Renko/Kagi/Line Break/P&F, candlestick, gap and chart-pattern detection
STONKS_PROVIDER=mock STONKS_DATA_DIR=./data uvicorn app.main:app --reload
```
# stonks-dash
# stonks-dash
