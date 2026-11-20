# Apex Terminal

A Bloomberg-style market terminal that runs in your browser. Type a ticker and a function code (`NVDA DES`, `WEI`, `WIRP`, `OMON`, `TOP`, `HELP`…) and get the screen.

- **Live prices** streamed from Yahoo's quote feed, with pre-market and after-hours; optional Alpaca IEX stream (local only).
- **Screens:** chart, company overview, financials, news (`TOP`, `CN`, `WN`), world indices, commodities, FX, yield curve, Fed rate path, central bank rates, economic data and calendar, CFTC positioning, SEC filings, insiders, holders, options chains, equity screener, earnings, analyst ratings, dividends, money markets, Treasury auctions, backtester.
- **No API keys needed** for any of it. Python standard library only; no `pip install`.

## Run locally

```bash
python3 server.py        # http://127.0.0.1:8765
```

Optional real-time US stocks via Alpaca's free IEX feed: set `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in your shell before starting (needs Node 22+). Keys are read from the environment only and never reach the browser.

## Deploy (Vercel)

Static files live in `public/`; every `/api/*` call is handled by `api/index.py`, which reuses `server.py`. `vercel.json` has the rewrite. The Alpaca relay needs a long-lived process, so it is local-only.

## Data and caveats

Prices, search, fundamentals, options and news come from public, **unofficial** endpoints (Yahoo, Nasdaq) and public feeds; central bank, Treasury, BLS, CFTC and NY Fed data come from official sources. Delayed or incomplete data is possible, and the unofficial endpoints can change or block without notice. Intended for personal use; not for trading decisions. Not affiliated with Bloomberg.

## Credits

Several screens (screener, earnings, analyst ratings, dividends, money markets, auctions, economic calendar) re-implement data logic from [Amber Terminal](https://part-timequant.com/bloomberg) (MIT, © 2026 Lewis Jackson). See `THIRD_PARTY_NOTICES.md`. Charts use TradingView Lightweight Charts (Apache-2.0), loaded from a CDN with its attribution logo.
