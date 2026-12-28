"""
Data fetching services for stock market data using yfinance
"""
import math
import threading
import yfinance as yf
import pandas as pd
from datetime import datetime, timedelta, date
from decimal import Decimal
from typing import Optional, Dict, List, Tuple
from django.utils import timezone
from django.db import transaction
import logging

from .models import Stock, HistoricalPrice, Dividend, StockSplit, FinancialMetrics

logger = logging.getLogger(__name__)


def infer_dividend_frequency(stock: Stock, as_of_date: Optional[date] = None) -> int:
    """
    Infer how many dividends a stock pays per year from its actual payment
    history, rather than assuming quarterly for everyone.

    Uses the median gap (in days) between consecutive ex-dividend dates over
    the trailing ~5 years of history — median rather than a raw average or
    payment count so that a handful of special dividends (which insert extra,
    anomalously-short gaps into the sequence) don't distort the stock's true
    recurring cadence. E.g. BHP is a semi-annual payer that occasionally adds
    a special dividend some years; the median gap still resolves to ~182
    days (frequency 2) since only a couple of gaps out of many are affected.

    Falls back to 4 (quarterly, the most common case) when there's fewer
    than 2 dividends to compare, i.e. not enough history to infer anything.
    """
    dates_qs = Dividend.objects.filter(stock=stock)
    if as_of_date is not None:
        dates_qs = dates_qs.filter(date__lte=as_of_date)
    dates = list(dates_qs.order_by('date').values_list('date', flat=True))

    if len(dates) < 2:
        return 4

    cutoff = dates[-1] - timedelta(days=5 * 365)
    recent = [d for d in dates if d >= cutoff]
    if len(recent) < 2:
        recent = dates[-2:]

    gaps = sorted((recent[i + 1] - recent[i]).days for i in range(len(recent) - 1))
    n = len(gaps)
    median_gap = gaps[n // 2] if n % 2 else (gaps[n // 2 - 1] + gaps[n // 2]) / 2

    if median_gap <= 45:
        return 12
    if median_gap <= 135:
        return 4
    if median_gap <= 275:
        return 2
    return 1


def infer_entity_type(name: Optional[str], sector: Optional[str]) -> str:
    """
    Best-guess tax entity classification from a stock's name/sector — used only
    to seed Stock.entity_type when a stock is first created (never overwrites
    an existing value). MLPs almost always carry "L.P." in their legal name
    (e.g. "Enterprise Products Partners L.P."); REITs are identified by sector
    since there's no equally reliable naming convention.
    """
    if name and 'l.p.' in name.lower():
        return 'MLP'
    if sector == 'Real Estate':
        return 'REIT'
    return 'REGULAR'


class StockDataFetcher:
    """Service class for fetching stock data from yfinance and storing in database"""
    
    def __init__(self):
        self.session = None
    
    def fetch_stock_info(self, symbol: str, prefer_us_exchanges: bool = True) -> Optional[Dict]:
        """
        Fetch basic stock information from yfinance
        
        Args:
            symbol: Stock ticker symbol (e.g., 'AAPL')
            prefer_us_exchanges: If True, prioritize US exchanges (NYSE, NASDAQ)
            
        Returns:
            Dictionary with stock info or None if failed
        """
        try:
            ticker = yf.Ticker(symbol.upper())
            
            # Try to get info first
            try:
                info = ticker.info
                if info and 'symbol' in info:
                    exchange = info.get('exchange', '')
                    
                    # If preferring US exchanges, check if this is a non-US exchange
                    # and if symbol without suffix might be US
                    if prefer_us_exchanges and exchange and '.' in symbol:
                        # Symbol has exchange suffix (e.g., 'INTC.L')
                        # Try the base symbol without suffix for US exchanges
                        base_symbol = symbol.split('.')[0]
                        logger.info(f"Symbol {symbol} has exchange suffix, trying US version: {base_symbol}")
                        us_info = self.fetch_stock_info(base_symbol, prefer_us_exchanges=False)
                        if us_info and us_info.get('exchange') in ['NMS', 'NYQ', 'NYSE', 'NASDAQ']:
                            logger.info(f"Found US listing for {base_symbol}, using instead of {symbol}")
                            return us_info
                    
                    name = info.get('longName', info.get('shortName', symbol))
                    sector = info.get('sector')
                    return {
                        'symbol': symbol.upper(),
                        'name': name,
                        'sector': sector,
                        'industry': info.get('industry'),
                        'exchange': exchange,
                        # Blank when yfinance doesn't say — never guess USD
                        'currency': info.get('currency') or '',
                        'country': info.get('country'),
                        'is_etf': info.get('quoteType') == 'ETF',
                        'entity_type': infer_entity_type(name, sector),
                    }
            except Exception as info_error:
                logger.warning(f"Could not fetch info for {symbol}, trying historical data: {info_error}")
            
            # Fallback: try to get historical data to verify symbol exists
            hist = ticker.history(period="5d")
            if not hist.empty:
                logger.info(f"Symbol {symbol} verified via historical data")
                # Create minimal stock info
                return {
                    'symbol': symbol.upper(),
                    'name': f"{symbol.upper()} (Historical Data Only)",
                    'sector': None,
                    'industry': None,
                    'exchange': None,
                    'currency': '',
                    'country': None,
                }
            
            logger.warning(f"No data found for symbol: {symbol}")
            return None
            
        except Exception as e:
            logger.error(f"Error fetching info for {symbol}: {str(e)}")
            return None
    
    def fetch_historical_prices(
        self, 
        symbol: str, 
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        period: str = "1y"
    ) -> Optional[pd.DataFrame]:
        """
        Fetch historical price data from yfinance
        
        Args:
            symbol: Stock ticker symbol
            start_date: Start date for historical data
            end_date: End date for historical data
            period: Period string if dates not provided (e.g., '1y', '5y', 'max')
            
        Returns:
            DataFrame with historical prices or None if failed
        """
        try:
            ticker = yf.Ticker(symbol.upper())
            
            if start_date and end_date:
                hist = ticker.history(start=start_date, end=end_date)
            else:
                hist = ticker.history(period=period)
            
            if hist.empty:
                logger.warning(f"No historical data found for {symbol}")
                return None
            
            # Reset index to make date a column
            hist.reset_index(inplace=True)
            
            return hist
        except Exception as e:
            logger.error(f"Error fetching historical data for {symbol}: {str(e)}")
            return None
    
    def fetch_dividends(self, symbol: str) -> Optional[pd.Series]:
        """
        Fetch dividend history from yfinance
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Series with dividend data or None if failed
        """
        try:
            ticker = yf.Ticker(symbol.upper())
            dividends = ticker.dividends
            
            if dividends.empty:
                logger.info(f"No dividend data found for {symbol}")
                return None
            
            return dividends
        except Exception as e:
            logger.error(f"Error fetching dividends for {symbol}: {str(e)}")
            return None
    
    def fetch_splits(self, symbol: str) -> Optional[pd.Series]:
        """
        Fetch stock split history from yfinance
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Series with split data or None if failed
        """
        try:
            ticker = yf.Ticker(symbol.upper())
            splits = ticker.splits
            
            if splits.empty:
                logger.info(f"No split data found for {symbol}")
                return None
            
            return splits
        except Exception as e:
            logger.error(f"Error fetching splits for {symbol}: {str(e)}")
            return None
    
    @transaction.atomic
    def save_stock_info(self, symbol: str) -> Optional[Stock]:
        """
        Fetch and save stock information to database
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Stock instance or None if failed
        """
        info = self.fetch_stock_info(symbol)
        if not info:
            return None

        # entity_type is a manually-correctable classification — only seed it on
        # true creation, never overwrite it on a later refresh (same principle as
        # declaration_date/declaration_date_checked: auto-populate once, then trust
        # the user if they've since corrected it).
        entity_type = info.pop('entity_type', None)
        detected_currency = info.pop('currency', '')

        stock, created = Stock.objects.update_or_create(
            symbol=info['symbol'],
            defaults=info
        )
        if created and entity_type:
            stock.entity_type = entity_type
            stock.save(update_fields=['entity_type'])
        self._apply_detected_currency(stock, detected_currency, created)

        action = "Created" if created else "Updated"
        logger.info(f"{action} stock: {stock.symbol} - {stock.name}")
        
        return stock

    @staticmethod
    def _apply_detected_currency(stock, detected, created):
        """
        Reconcile yfinance's reported currency with the stored one. The currency
        drives every FX conversion, so a refresh never changes it silently:
        a known value is never replaced by a blank or a disagreeing value
        (the disagreement is parked in currency_detected for the user to review).
        """
        if created or stock.currency_source == 'unknown':
            if detected:
                stock.currency, stock.currency_source, stock.currency_detected = detected, 'auto', ''
            else:
                stock.currency, stock.currency_source = '', 'unknown'
        elif not detected or detected == stock.currency:
            stock.currency_detected = ''
        else:
            logger.warning(
                "yfinance reports %s for %s but %s is stored (%s) — flagged for review",
                detected, stock.symbol, stock.currency, stock.currency_source,
            )
            stock.currency_detected = detected
        stock.save(update_fields=['currency', 'currency_source', 'currency_detected'])

    @transaction.atomic
    def save_historical_prices(
        self, 
        symbol: str,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        period: str = "1y"
    ) -> Tuple[int, int]:
        """
        Fetch and save historical prices to database
        
        Args:
            symbol: Stock ticker symbol
            start_date: Start date for historical data
            end_date: End date for historical data
            period: Period string if dates not provided
            
        Returns:
            Tuple of (created_count, updated_count)
        """
        # Ensure stock exists
        stock = Stock.objects.filter(symbol=symbol.upper()).first()
        if not stock:
            stock = self.save_stock_info(symbol)
            if not stock:
                logger.error(f"Failed to create stock record for {symbol}")
                return (0, 0)
        
        # Fetch historical data
        hist_df = self.fetch_historical_prices(symbol, start_date, end_date, period)
        if hist_df is None or hist_df.empty:
            return (0, 0)
        
        created_count = 0
        updated_count = 0
        
        # Save each price record
        for _, row in hist_df.iterrows():
            try:
                # Extract date (handle both DatetimeIndex and Date column)
                if 'Date' in row:
                    date = row['Date'].date() if hasattr(row['Date'], 'date') else row['Date']
                else:
                    date = row.name.date() if hasattr(row.name, 'date') else row.name
                
                price_data = {
                    'open': Decimal(str(row['Open'])),
                    'high': Decimal(str(row['High'])),
                    'low': Decimal(str(row['Low'])),
                    'close': Decimal(str(row['Close'])),
                    'volume': int(row['Volume']),
                    'adjusted_close': Decimal(str(row.get('Adj Close', row['Close']))),
                }
                
                _, created = HistoricalPrice.objects.update_or_create(
                    stock=stock,
                    date=date,
                    defaults=price_data
                )
                
                if created:
                    created_count += 1
                else:
                    updated_count += 1
                    
            except Exception as e:
                logger.error(f"Error saving price record for {symbol} on {date}: {str(e)}")
                continue
        
        logger.info(f"Saved {created_count} new and updated {updated_count} price records for {symbol}")
        return (created_count, updated_count)
    
    @transaction.atomic
    def _fetch_dividends_alphavantage(self, symbol: str) -> Optional[List[Dict]]:
        """
        Fetch full dividend history from Alpha Vantage, including payment_date.

        Returns a list of dicts with keys: ex_dividend_date, payment_date,
        declaration_date, record_date, amount.  Returns None if the API key is
        missing, the rate limit is hit, or any other error occurs — callers
        should fall back to yfinance in that case.
        """
        from django.conf import settings
        import requests as _requests

        api_key = getattr(settings, 'ALPHA_VANTAGE_API_KEY', '')
        if not api_key:
            return None

        try:
            resp = _requests.get(
                'https://www.alphavantage.co/query',
                params={'function': 'DIVIDENDS', 'symbol': symbol.upper(), 'apikey': api_key},
                timeout=10,
            )
            data = resp.json()

            if 'data' not in data:
                # Rate-limit or error message from AV
                logger.warning(f"Alpha Vantage DIVIDENDS no data for {symbol}: {data}")
                return None

            return data['data']

        except Exception as e:
            logger.warning(f"Alpha Vantage DIVIDENDS fetch failed for {symbol}: {e}")
            return None

    # Exchange codes yfinance reports for US-listed securities (same set
    # fetch_stock_info already checks against for suffix disambiguation).
    # FMP's free tier serves full dividend history — including declaration_date
    # — only for symbols on these exchanges; anything else (e.g. LSE) comes
    # back "Premium Query Parameter" even on a paid-for key.
    US_EXCHANGES = {'NMS', 'NYQ', 'NYSE', 'NASDAQ'}

    def _fetch_dividends_fmp(self, symbol: str) -> Optional[List[Dict]]:
        """
        Fetch full dividend history from Financial Modeling Prep in a single
        request (their /stable/dividends endpoint returns the entire history
        for a symbol, same as Alpha Vantage's DIVIDENDS endpoint) — US-listed
        symbols only on the free tier.

        Returns a list of dicts normalized to the same shape as
        _fetch_dividends_alphavantage: ex_dividend_date, payment_date,
        declaration_date, record_date, amount. Returns None if the API key is
        missing, the symbol isn't covered (non-US, premium-gated), or any
        other error occurs — callers should fall back accordingly.
        """
        from django.conf import settings
        import requests as _requests

        api_key = getattr(settings, 'FMP_API_KEY', '')
        if not api_key:
            return None

        try:
            resp = _requests.get(
                'https://financialmodelingprep.com/stable/dividends',
                params={'symbol': symbol.upper(), 'apikey': api_key},
                timeout=10,
            )
            data = resp.json()

            if not isinstance(data, list):
                # Error dict: invalid key, premium-gated symbol, rate limit, etc.
                logger.warning(f"FMP dividends no data for {symbol}: {data}")
                return None

            return [
                {
                    'ex_dividend_date': entry.get('date', ''),
                    'payment_date': entry.get('paymentDate', ''),
                    'declaration_date': entry.get('declarationDate', ''),
                    'record_date': entry.get('recordDate', ''),
                    'amount': entry.get('dividend', ''),
                }
                for entry in data
            ]

        except Exception as e:
            logger.warning(f"FMP dividends fetch failed for {symbol}: {e}")
            return None

    def dividend_source_name(self, stock: Stock) -> str:
        """'FMP' for US-listed stocks, 'Alpha Vantage' for everything else —
        FMP's free tier doesn't cover non-US exchanges at all."""
        return 'FMP' if stock.exchange in self.US_EXCHANGES else 'Alpha Vantage'

    def _fetch_dividends_primary(self, stock: Stock) -> Tuple[Optional[List[Dict]], str]:
        """
        Route to whichever free-tier source actually covers this stock's
        exchange, in a single request either way: FMP for US-listed (deeper
        declaration_date history and a much roomier daily quota), Alpha
        Vantage for everything else (FMP's free tier blocks non-US symbols
        outright, "Premium Query Parameter").

        FMP also premium-gates a handful of individual US tickers outright
        regardless of exchange (confirmed live via HTTP 402 "Special Endpoint"
        for NEE, and separately for CAT/HON/MO/WDS — see
        backfill_dividend_declaration_dates). When that happens we retry once
        against Alpha Vantage rather than dropping straight to the yfinance
        fallback, since AV still gives us the same declaration_date/
        payment_date confirmation FMP would have — without it, unconfirmed
        yfinance rows have to survive the plausibility heuristic in
        _is_plausible_dividend_amount, which is far more likely to leave a
        stock's history sparse or empty than an actual confirmed-date source.

        Returns (data, source_name) — source_name reflects whichever source
        was actually used (or last attempted, if data is None), for logging.
        """
        if self.dividend_source_name(stock) == 'FMP':
            data = self._fetch_dividends_fmp(stock.symbol)
            if data:
                return data, 'FMP'
            logger.info(f"FMP unavailable for {stock.symbol}, trying Alpha Vantage before yfinance")
            return self._fetch_dividends_alphavantage(stock.symbol), 'Alpha Vantage (FMP fallback)'
        return self._fetch_dividends_alphavantage(stock.symbol), 'Alpha Vantage'

    def _fetch_payment_date_map_yfinance(self, symbol: str) -> dict:
        """
        Fallback: build a {ex_date: pay_date} map from yfinance calendar / info.
        Only covers the single next upcoming dividend; used when Alpha Vantage
        is unavailable.
        """
        from datetime import datetime as dt
        payment_map = {}
        try:
            ticker = yf.Ticker(symbol.upper())

            cal = ticker.calendar
            if isinstance(cal, dict):
                ex_d  = cal.get('Ex-Dividend Date')
                pay_d = cal.get('Dividend Date')
                if ex_d is not None and pay_d is not None:
                    ex_obj  = ex_d.date()  if hasattr(ex_d,  'date') else ex_d
                    pay_obj = pay_d.date() if hasattr(pay_d, 'date') else pay_d
                    payment_map[ex_obj] = pay_obj

            info = ticker.info
            ex_ts  = info.get('exDividendDate')
            pay_ts = info.get('dividendDate')
            if ex_ts and pay_ts:
                ex_obj  = dt.utcfromtimestamp(ex_ts).date()
                pay_obj = dt.utcfromtimestamp(pay_ts).date()
                payment_map.setdefault(ex_obj, pay_obj)

        except Exception as e:
            logger.warning(f"yfinance payment date map failed for {symbol}: {e}")
        return payment_map

    def _split_adjustment_factor(self, stock: Stock, from_date, to_date, splits=None) -> float:
        """
        Cumulative share-multiplication factor for every split between
        from_date (exclusive) and to_date (inclusive) — e.g. 2.0 for a single
        2-for-1 split. A per-share amount recorded at from_date, expressed in
        to_date's post-split terms, should be divided by this factor: a $2.00
        dividend before a 2-for-1 split is the same real payout as $1.00 after
        it, not an implausible drop.

        `splits` may be a preloaded list of this stock's StockSplit rows —
        save_dividends passes one in to avoid a DB round trip per call when
        checking many dividends for the same stock in one batch; a stock's
        full split history is at most a handful of rows, cheap to filter in
        Python instead.
        """
        if splits is None:
            splits = StockSplit.objects.filter(stock=stock, date__gt=from_date, date__lte=to_date)
        else:
            splits = [s for s in splits if from_date < s.date <= to_date]
        factor = 1.0
        for split in splits:
            if split.split_to:
                factor *= split.split_from / split.split_to
        return factor

    def _split_is_reflected_in_dividend_data(self, split, dividends) -> bool:
        """
        Whether `dividends` already reflects `split` (FMP/Alpha Vantage return
        dividend history pre-adjusted for later splits) rather than recording
        the raw per-share amount actually paid at the time (the yfinance
        fallback path does this) — see _effective_split_adjustment_factor,
        which exists because the two disagree and treating one as the other
        corrupts any comparison spanning the split: WMT's 2024 3-for-1 split
        shows $0.57 -> $0.2075 (raw, needs adjusting), while MKC's 2020
        2-for-1 split shows $0.31 -> $0.34 (already adjusted — it's just
        continuing its normal raise cadence; adjusting it again would halve
        the "before" side a second time).

        Compares the nearest dividend on each side of the split date against
        the two hypotheses in log space: raw (ratio ~ 1/factor, since the
        share count changed but the per-share payout didn't) vs
        already-adjusted (ratio ~ 1, since the series would already be in
        consistent terms). Defaults to True — already reflected, no
        adjustment — whenever there isn't enough nearby data to tell;
        wrongly adjusting a series that's already correct is just as wrong
        as the bug this is guarding against.
        """
        if not split.split_to or split.split_from == split.split_to:
            return True
        before = [d for d in dividends if d.date < split.date]
        after = [d for d in dividends if d.date >= split.date]
        if not before or not after:
            return True
        amt_before = float(max(before, key=lambda d: d.date).amount)
        amt_after = float(min(after, key=lambda d: d.date).amount)
        if amt_before <= 0 or amt_after <= 0:
            return True
        ratio = amt_after / amt_before
        factor = split.split_from / split.split_to
        dist_raw = abs(math.log(ratio) - math.log(1 / factor))
        dist_adjusted = abs(math.log(ratio))
        return dist_adjusted <= dist_raw

    def _effective_split_adjustment_factor(self, stock: Stock, from_date, to_date, splits=None, dividends=None) -> float:
        """
        Like _split_adjustment_factor, but skips any split already reflected
        in the dividend data itself (see _split_is_reflected_in_dividend_data)
        instead of assuming every split needs correcting for.

        `dividends` may be a preloaded list of this stock's Dividend rows,
        same rationale as the `splits` param.
        """
        if splits is None:
            splits = StockSplit.objects.filter(stock=stock, date__gt=from_date, date__lte=to_date)
        else:
            splits = [s for s in splits if from_date < s.date <= to_date]
        if dividends is None:
            dividends = list(Dividend.objects.filter(stock=stock))
        factor = 1.0
        for split in splits:
            if split.split_to and not self._split_is_reflected_in_dividend_data(split, dividends):
                factor *= split.split_from / split.split_to
        return factor

    # How far back a prior dividend can be and still count as a "recent" baseline
    # for the plausibility check below. Without this bound, a single stale/sparse
    # row (e.g. one lone decades-old dividend left over from an earlier partial
    # import) gets picked up as the "nearest earlier" comparator for every
    # subsequent unconfirmed entry, rejects it for being nowhere close in size,
    # and — since a rejected row is never saved — keeps being the nearest
    # comparator forever, permanently locking the stock out of real history
    # (seen live: NEE stuck at 2 rows since a $0.0172 1973 entry poisoned every
    # later comparison). Two years comfortably covers every payment cadence we
    # infer (monthly/quarterly/semi-annual/annual) with room to spare.
    _RECENT_DIVIDEND_LOOKBACK_DAYS = 730

    def _is_plausible_dividend_amount(
        self, stock: Stock, ex_date, amount, has_confirming_date: bool, recent_dividends=None, splits=None
    ) -> bool:
        """
        Reject an incoming dividend amount that's wildly inconsistent with the
        stock's own recent dividend history when it carries no
        declaration_date/payment_date to back it up. A real special dividend
        is always confirmed by the source with at least one of those dates;
        an unconfirmed outlier (seen from a noisy fallback fetch) is far more
        likely to be bad data than a genuine payout many times the norm.

        Recent amounts are split-adjusted to ex_date's terms first — otherwise
        a stock split between them reads as a several-fold "implausible" jump
        or drop when it's actually the same real payout (seen live: MO's
        $21.91 pre-split entry next to $0.69/$0.75 post-split ones).

        Only dividends within `_RECENT_DIVIDEND_LOOKBACK_DAYS` of ex_date count
        as a baseline — see that constant's comment for why an older one isn't
        trustworthy as "recent". No qualifying baseline is treated the same as
        no history at all: insufficient data to judge, not implausible.

        `recent_dividends`/`splits` may be preloaded lists of this stock's
        Dividend/StockSplit rows — see save_dividends, which passes them in
        to avoid a DB round trip per call.
        """
        if has_confirming_date:
            return True
        cutoff = ex_date - timedelta(days=self._RECENT_DIVIDEND_LOOKBACK_DAYS)
        if recent_dividends is None:
            recent = list(
                Dividend.objects.filter(stock=stock, date__lt=ex_date, date__gte=cutoff)
                .order_by('-date')[:4]
            )
        else:
            recent = sorted(
                (d for d in recent_dividends if cutoff <= d.date < ex_date),
                key=lambda d: d.date, reverse=True,
            )[:4]
        if not recent:
            return True
        adjusted = [
            float(d.amount) / (self._split_adjustment_factor(stock, d.date, ex_date, splits=splits) or 1.0)
            for d in recent
        ]
        avg = sum(adjusted) / len(adjusted)
        if avg <= 0:
            return True
        ratio = float(amount) / avg
        return 0.34 <= ratio <= 3.0

    def _find_nearby_dividend(self, stock: Stock, ex_date, amount, window_days=5, tolerance=0.15, candidates=None):
        """
        Look for an already-recorded dividend within `window_days` of ex_date
        whose amount is within `tolerance` of the new one. Used to catch the
        same real-world payment being re-reported under a slightly different
        ex-date (e.g. a fallback source disagreeing with the primary source
        by a few days) instead of recording it as a second, distinct dividend.

        `candidates` may be a preloaded list of this stock's Dividend rows —
        see save_dividends, which passes one in to avoid a DB round trip per
        call.
        """
        lo, hi = ex_date - timedelta(days=window_days), ex_date + timedelta(days=window_days)
        if candidates is None:
            candidates = Dividend.objects.filter(stock=stock, date__gte=lo, date__lte=hi).exclude(date=ex_date)
        else:
            candidates = [c for c in candidates if lo <= c.date <= hi and c.date != ex_date]
        for c in candidates:
            if c.amount and abs(float(c.amount) - float(amount)) <= float(c.amount) * tolerance:
                return c
        return None

    def save_dividends(self, symbol: str) -> int:
        """
        Fetch and save dividend history to database.

        Primary source: FMP for US-listed stocks, Alpha Vantage for everything
        else (see dividend_source_name) — both return full history, including
        declaration_date/payment_date, in a single request. If FMP
        premium-gates the specific symbol, retries once against Alpha Vantage
        before giving up on a confirmed-date source (see
        _fetch_dividends_primary). Falls back to yfinance only once both of
        those are unavailable or rate-limited.

        Incoming rows are sanity-checked before being persisted: an amount far
        outside the stock's recent range with no declaration_date/payment_date
        to confirm it is rejected outright (see _is_plausible_dividend_amount),
        and an ex-date landing within a few days of an already-recorded
        dividend of similar size is treated as the same event rather than a
        duplicate (see _find_nearby_dividend) — both patterns have shown up
        from noisy upstream data (yfinance fallback / rate-limited re-fetches).
        """
        stock = Stock.objects.filter(symbol=symbol.upper()).first()
        if not stock:
            stock = self.save_stock_info(symbol)
            if not stock:
                return 0

        # Preloaded once per call and threaded through _is_plausible_dividend_amount /
        # _find_nearby_dividend below — those used to each run their own DB query per
        # incoming row, which for a stock with decades of history (common for blue
        # chips, and the norm on the yfinance fallback path) multiplied into several
        # queries per row across a full history refetch. A stock's full
        # dividend/split history is at most a few hundred rows, cheap to filter in
        # Python instead. Updated in place as rows are persisted below so
        # same-batch duplicates are still caught exactly as before.
        known_dividends = list(Dividend.objects.filter(stock=stock))
        known_splits = list(StockSplit.objects.filter(stock=stock))

        def _remember(dividend_obj):
            known_dividends[:] = [d for d in known_dividends if d.date != dividend_obj.date]
            known_dividends.append(dividend_obj)

        # --- Primary source (FMP or Alpha Vantage, by exchange — plus an
        # Alpha Vantage retry if FMP premium-gates this particular symbol) ---
        primary_data, source = self._fetch_dividends_primary(stock)
        if primary_data:
            created_count = 0
            for entry in primary_data:
                try:
                    ex_date_str   = entry.get('ex_dividend_date', '')
                    pay_date_str  = entry.get('payment_date', '')
                    decl_date_str = entry.get('declaration_date', '')
                    amount_str    = entry.get('amount', '')
                    if not ex_date_str or not amount_str:
                        continue

                    ex_date  = date.fromisoformat(ex_date_str)
                    # AV sends the string 'None' for records without a known payment/declaration date
                    pay_date  = date.fromisoformat(pay_date_str) if pay_date_str and pay_date_str != 'None' else None
                    decl_date = date.fromisoformat(decl_date_str) if decl_date_str and decl_date_str != 'None' else None
                    # The source has genuinely answered for this ex-date: either it gave us
                    # a declaration_date, or the dividend has already gone ex so a missing
                    # declaration_date means it will never have one — not "not announced yet".
                    decl_checked = decl_date is not None or ex_date < date.today()

                    has_confirming_date = pay_date is not None or decl_date is not None
                    if not self._is_plausible_dividend_amount(
                        stock, ex_date, amount_str, has_confirming_date,
                        recent_dividends=known_dividends, splits=known_splits,
                    ):
                        logger.warning(
                            f"Skipping implausible {source} dividend for {symbol} on {ex_date}: "
                            f"amount={amount_str}, no declaration/payment date to confirm it"
                        )
                        continue
                    if not has_confirming_date:
                        nearby = self._find_nearby_dividend(stock, ex_date, amount_str, candidates=known_dividends)
                        if nearby is not None:
                            logger.warning(
                                f"Skipping {source} dividend for {symbol} on {ex_date} (amount={amount_str}): "
                                f"treating as the same event already recorded on {nearby.date}"
                            )
                            continue

                    defaults = {'amount': Decimal(str(amount_str))}
                    if pay_date is not None:
                        defaults['payment_date'] = pay_date
                    if decl_date is not None:
                        defaults['declaration_date'] = decl_date

                    obj, created = Dividend.objects.get_or_create(
                        stock=stock,
                        date=ex_date,
                        defaults={
                            **defaults, 'payment_date': pay_date, 'declaration_date': decl_date,
                            'declaration_date_checked': decl_checked,
                        },
                    )
                    if not created:
                        obj.amount = Decimal(str(amount_str))
                        if pay_date is not None:
                            obj.payment_date = pay_date
                        if decl_date is not None:
                            obj.declaration_date = decl_date
                        if decl_checked:
                            obj.declaration_date_checked = True
                        obj.save()
                    _remember(obj)

                    if created:
                        created_count += 1

                except Exception as e:
                    logger.error(f"Error saving {source} dividend for {symbol} on {entry}: {e}")
                    continue

            logger.info(f"{source}: saved/updated {len(primary_data)} dividend records for {symbol} ({created_count} new)")
            return created_count

        # --- yfinance fallback ---
        logger.info(f"{source} unavailable for {symbol}, falling back to yfinance")
        dividends = self.fetch_dividends(symbol)
        if dividends is None:
            return 0

        payment_map = self._fetch_payment_date_map_yfinance(symbol)
        created_count = 0

        for div_date, amount in dividends.items():
            try:
                date_obj = div_date.date() if hasattr(div_date, 'date') else div_date
                pay_date = payment_map.get(date_obj)

                has_confirming_date = pay_date is not None
                if not self._is_plausible_dividend_amount(
                    stock, date_obj, amount, has_confirming_date,
                    recent_dividends=known_dividends, splits=known_splits,
                ):
                    logger.warning(
                        f"Skipping implausible yfinance dividend for {symbol} on {date_obj}: "
                        f"amount={amount}, no payment date to confirm it"
                    )
                    continue
                if not has_confirming_date:
                    nearby = self._find_nearby_dividend(stock, date_obj, amount, candidates=known_dividends)
                    if nearby is not None:
                        logger.warning(
                            f"Skipping yfinance dividend for {symbol} on {date_obj} (amount={amount}): "
                            f"treating as the same event already recorded on {nearby.date}"
                        )
                        continue

                defaults = {'amount': Decimal(str(amount))}
                if pay_date is not None:
                    defaults['payment_date'] = pay_date

                obj, created = Dividend.objects.get_or_create(
                    stock=stock,
                    date=date_obj,
                    defaults={**defaults, 'payment_date': pay_date},
                )
                if not created:
                    obj.amount = Decimal(str(amount))
                    if pay_date is not None:
                        obj.payment_date = pay_date
                    obj.save()
                _remember(obj)

                if created:
                    created_count += 1

            except Exception as e:
                logger.error(f"Error saving yfinance dividend for {symbol} on {div_date}: {e}")
                continue

        logger.info(f"yfinance fallback: saved {created_count} new dividend records for {symbol}")
        return created_count
    
    @transaction.atomic
    def save_splits(self, symbol: str) -> int:
        """
        Fetch and save stock split history to database
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Number of split records created
        """
        # Ensure stock exists
        stock = Stock.objects.filter(symbol=symbol.upper()).first()
        if not stock:
            stock = self.save_stock_info(symbol)
            if not stock:
                return 0
        
        # Fetch splits
        splits = self.fetch_splits(symbol)
        if splits is None:
            return 0
        
        created_count = 0
        
        for date, ratio_value in splits.items():
            try:
                date_obj = date.date() if hasattr(date, 'date') else date
                
                # Parse split ratio (e.g., 2.0 means 2:1 split)
                split_from = int(ratio_value) if ratio_value >= 1 else 1
                split_to = 1 if ratio_value >= 1 else int(1 / ratio_value)
                ratio_str = f"{split_from}:{split_to}"
                
                _, created = StockSplit.objects.get_or_create(
                    stock=stock,
                    date=date_obj,
                    defaults={
                        'ratio': ratio_str,
                        'split_from': split_from,
                        'split_to': split_to
                    }
                )
                
                if created:
                    created_count += 1
                    
            except Exception as e:
                logger.error(f"Error saving split for {symbol} on {date}: {str(e)}")
                continue
        
        logger.info(f"Saved {created_count} split records for {symbol}")
        return created_count
    
    def calculate_dividend_growth(self, symbol: str) -> Dict[str, Optional[Decimal]]:
        """
        Calculate 1-year and 5-year dividend growth rates
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Dictionary with growth_1y and growth_5y (as percentages)
        """
        result = {
            'growth_1y': None,
            'growth_5y': None
        }
        
        try:
            # Get stock instance
            stock = Stock.objects.filter(symbol=symbol.upper()).first()
            if not stock:
                return result
            
            # Get all dividends ordered by date
            dividends = Dividend.objects.filter(stock=stock).order_by('date')
            
            if dividends.count() < 2:
                logger.info(f"Insufficient dividend data for {symbol}")
                return result
            
            # Convert to DataFrame for easier calculation
            df = pd.DataFrame(list(dividends.values('date', 'amount')))
            df['date'] = pd.to_datetime(df['date'])
            df = df.set_index('date').sort_index()

            now = datetime.now()
            # Exclude future-dated dividends (Alpha Vantage includes declared but unpaid ones)
            df = df[df.index <= pd.Timestamp(now.date())]

            if len(df) < 2:
                logger.info(f"Insufficient past dividend data for {symbol}")
                return result

            # Payments per year, inferred from actual history rather than
            # assumed quarterly — a semi-annual or annual payer would
            # otherwise have "1Y"/"5Y" windows that actually span several
            # years' worth of payments.
            freq = infer_dividend_frequency(stock)

            # Split-adjust every historical amount to today's share terms so a
            # split between an old payment and now doesn't read as a dividend
            # cut (or hike) purely from the share count changing — e.g. WMT's
            # Feb 2024 3-for-1 split made its post-split $0.2075/qtr look like
            # a ~64% cut from the pre-split $0.57/qtr when compared head-on.
            # Uses the source-aware variant since our dividend sources disagree
            # on whether history is already split-adjusted (see
            # _split_is_reflected_in_dividend_data) — MKC's data already
            # reflects its 2020 split, and blindly adjusting it again would
            # introduce the same kind of distortion this is meant to fix.
            splits = list(StockSplit.objects.filter(stock=stock))
            dividends_list = list(dividends)
            now_date = now.date()
            df['amount'] = [
                float(amount) / (self._effective_split_adjustment_factor(
                    stock, idx.date(), now_date, splits=splits, dividends=dividends_list
                ) or 1.0)
                for idx, amount in df['amount'].items()
            ]

            # Exclude special/extra dividends from the growth windows — a
            # one-off payment far above the stock's typical cadence (e.g.
            # T. Rowe Price's $3.00 special in 2021 next to ~$1.08 regular
            # quarterlies) would otherwise displace a real recurring payment
            # from the positional last-`freq` window below and inflate
            # whichever side of the comparison it lands on, reading as a
            # false cut. Only an upper threshold is applied — a genuine cut
            # should still count in full.
            window = min(len(df), 2 * freq + 1)
            rolling_median = df['amount'].rolling(window=window, center=True, min_periods=1).median()
            df = df[df['amount'] <= 1.8 * rolling_median]

            if len(df) < 2:
                logger.info(f"Insufficient regular dividend data for {symbol}")
                return result

            # 1Y growth: last `freq` dividends / penultimate `freq` dividends − 1
            # Using positional slicing avoids time-window edge cases where an
            # off-by-one period produces more recent than prior and inflates the result.
            try:
                if len(df) >= 2 * freq:
                    recent   = float(df['amount'].iloc[-freq:].sum())
                    previous = float(df['amount'].iloc[-2 * freq:-freq].sum())
                    if previous > 0 and recent > 0:
                        growth_1y = (recent / previous - 1) * 100
                        result['growth_1y'] = Decimal(str(round(growth_1y, 2)))
                        logger.info(f"1Y dividend growth for {symbol}: {result['growth_1y']}%")
                else:
                    logger.info(f"Not enough dividends for 1Y growth ({len(df)} records) for {symbol}")
            except Exception as e:
                logger.warning(f"Could not calculate 1Y growth for {symbol}: {str(e)}")

            # 5Y growth CAGR: last `freq` dividends vs the `freq` most recent
            # dividends paid on or before 5 years ago, raised to the 1/5 power.
            try:
                five_years_ago = pd.Timestamp((now - timedelta(days=365 * 5)).date())
                df_old = df[df.index <= five_years_ago]
                if len(df_old) >= freq:
                    recent = float(df['amount'].iloc[-freq:].sum())
                    base   = float(df_old['amount'].iloc[-freq:].sum())
                    if base > 0 and recent > 0:
                        cagr = ((recent / base) ** (1 / 5) - 1) * 100
                        result['growth_5y'] = Decimal(str(round(cagr, 2)))
                        logger.info(f"5Y dividend growth for {symbol}: {result['growth_5y']}%")
                else:
                    logger.info(f"Not enough historical dividends for 5Y growth for {symbol}")
            except Exception as e:
                logger.warning(f"Could not calculate 5Y growth for {symbol}: {str(e)}")
            
        except Exception as e:
            logger.error(f"Error calculating dividend growth for {symbol}: {str(e)}")
        
        return result
    
    def _derive_dividend_rate_from_history(self, stock: Stock) -> Optional[float]:
        """
        Fallback annual dividend rate for when yfinance's own `dividendRate`
        is missing — common for ETFs, whose fund-level distributions don't
        fit Yahoo's per-share "declared rate" model and come back blank even
        though `dividendYield` is populated (observed live for SCHD). Likely
        affects other categories yfinance doesn't treat as ordinary
        dividend-paying equity too (newly-listed tickers, non-US issuers).

        Sums the most recent `frequency` confirmed payments from our own
        dividend history — the same annualisation
        PortfolioCalculationService.fetch_and_store_buy_yield already uses
        for ETF buy_yield — so it stays consistent with the yield figure
        shown elsewhere in the app.
        """
        frequency = infer_dividend_frequency(stock)
        amounts = list(
            Dividend.objects.filter(stock=stock)
            .order_by('-date')
            .values_list('amount', flat=True)[:frequency]
        )
        if not amounts:
            return None
        return float(sum(amounts))

    @staticmethod
    def _statement_fcf_and_dividends(ticker):
        """
        (free cash flow, dividends paid) from the cash flow statement, as
        positive numbers in the stock's currency, or None where unavailable.

        Trailing twelve months (sum of the last 4 quarters) when all four are
        reported, otherwise the latest annual statement. TTM is preferred
        because an annual figure can be a year old and distorted by one-offs
        (KO's 2024 tax deposit made its annual FCF payout read 166% vs 79% TTM).
        """
        def ttm(df, row):
            if df is None or df.empty or row not in df.index:
                return None
            values = df.loc[row].iloc[:4]
            return None if len(values) < 4 or values.isna().any() else float(values.sum())

        def annual(df, row):
            if df is None or df.empty or row not in df.index:
                return None
            values = df.loc[row].dropna()
            return float(values.iloc[0]) if len(values) else None

        def fetch(attr):
            try:
                return getattr(ticker, attr)
            except Exception as e:
                logger.warning(f"Could not fetch {attr} for {ticker.ticker}: {e}")
                return None

        quarterly = fetch('quarterly_cashflow')
        fcf, paid = ttm(quarterly, 'Free Cash Flow'), ttm(quarterly, 'Cash Dividends Paid')
        if fcf is None:
            yearly = fetch('cashflow')
            fcf, paid = annual(yearly, 'Free Cash Flow'), annual(yearly, 'Cash Dividends Paid')
        return fcf, (abs(paid) if paid else None)

    def fetch_financial_metrics(self, symbol: str) -> Optional[Dict]:
        """
        Fetch financial metrics from yfinance

        Args:
            symbol: Stock ticker symbol

        Returns:
            Dictionary with financial metrics or None if failed
        """
        try:
            ticker = yf.Ticker(symbol.upper())
            info = ticker.info

            if not info:
                logger.warning(f"No info available for {symbol}")
                return None

            # Extract metrics with smart conversion to percentages
            metrics = {}

            # P/E ratios and beta - already in correct format
            metrics['trailing_pe'] = info.get('trailingPE')
            metrics['forward_pe'] = info.get('forwardPE')
            metrics['beta'] = info.get('beta')

            # Payout ratio - yfinance returns as decimal (0.6672 = 66.72%)
            payout = info.get('payoutRatio')
            if payout is not None:
                # If value is between 0 and 1, it's a decimal that needs conversion
                metrics['payout_ratio'] = payout * 100 if 0 < payout <= 1 else payout
            else:
                metrics['payout_ratio'] = None

            # Annual dividend per share. yfinance doesn't always populate this
            # (see _derive_dividend_rate_from_history) even when it reports a
            # dividendYield, so fall back to our own payment history.
            div_rate = info.get('dividendRate')
            if not div_rate:
                stock = Stock.objects.filter(symbol=symbol.upper()).first()
                if stock:
                    div_rate = self._derive_dividend_rate_from_history(stock)
            metrics['dividend_rate'] = div_rate if div_rate else None

            # FCF Payout Ratio = dividends paid / free cash flow, both from the
            # cash flow statement. Not info['freeCashflow']: that's Yahoo's
            # levered FCF and can be wildly off (MSFT $3.0B vs $67B real,
            # which read as a 972% payout).
            fcf, dividends_paid = self._statement_fcf_and_dividends(ticker)
            metrics['fcf'] = fcf
            metrics['fcf_payout_ratio'] = None

            if fcf and fcf > 0:
                if dividends_paid is None and div_rate and info.get('sharesOutstanding'):
                    dividends_paid = div_rate * info['sharesOutstanding']
                if dividends_paid:
                    metrics['fcf_payout_ratio'] = min(dividends_paid / fcf * 100, 999.99)  # Cap at 999.99%
                    logger.info(f"FCF Payout Ratio for {symbol}: {metrics['fcf_payout_ratio']:.2f}%")

            # Correct yield derived from dividend_rate / price (avoids yfinance % format ambiguity)
            current_price = info.get('currentPrice') or info.get('regularMarketPrice')
            if div_rate and current_price and current_price > 0:
                metrics['_yield_pct'] = (div_rate / current_price) * 100
            else:
                metrics['_yield_pct'] = None

            # dividend_yield kept for display/backward compatibility only
            div_yield = info.get('dividendYield')
            if div_yield is not None:
                metrics['dividend_yield'] = div_yield * 100 if 0 < div_yield <= 1 else div_yield
            else:
                metrics['dividend_yield'] = None

            # Convert to Decimal for database storage — skip transient _ keys
            for key, value in list(metrics.items()):
                if key.startswith('_'):
                    continue
                if value is not None:
                    try:
                        metrics[key] = Decimal(str(round(value, 2)))
                    except:
                        metrics[key] = None

            # Check if stock pays dividends
            pays_dividend = bool(info.get('dividendYield') or info.get('dividendRate') or div_rate)
            metrics['pays_dividend'] = pays_dividend
            
            logger.info(f"Fetched financial metrics for {symbol} - Pays dividend: {pays_dividend}")
            return metrics
            
        except Exception as e:
            logger.error(f"Error fetching financial metrics for {symbol}: {str(e)}")
            return None
    
    @staticmethod
    def summarize_price_history(hist: pd.DataFrame, frequency: int, is_etf: bool) -> Dict:
        """
        Reduce a yfinance daily history (auto_adjust=False, so Close is
        split-adjusted but not dividend-adjusted, and Dividends is
        split-adjusted on the same basis) to the price/yield figures the
        alerts app needs.

        avg_yield_5y uses the same annualisation as Transaction.buy_yield so
        the two are directly comparable: for each trading day, the latest
        regular dividend gone ex on or before that day × `frequency` (ETFs:
        sum of the last `frequency` distributions), divided by that day's
        close. Special dividends are dropped with the same 1.8× rolling-median
        rule calculate_dividend_growth uses. The mean is only reported when
        there are at least 3 years of daily yields to average — a "5y average"
        built on a few months would be meaningless.

        Returns only the keys it could compute, so callers can leave existing
        DB values in place for the rest.
        """
        result = {}
        if hist is None or hist.empty or 'Close' not in hist:
            return result

        hist = hist[hist['Close'] > 0].copy()
        if hist.empty:
            return result
        idx = pd.DatetimeIndex(hist.index)
        hist.index = idx.tz_localize(None) if idx.tz is not None else idx

        last_date = hist.index[-1]
        result['current_price'] = float(hist['Close'].iloc[-1])
        result['price_date'] = last_date.date()

        year = hist[hist.index > last_date - pd.Timedelta(days=365)]
        low_col = 'Low' if 'Low' in year else 'Close'
        high_col = 'High' if 'High' in year else 'Close'
        result['week52_low'] = float(year[low_col].min())
        result['week52_high'] = float(year[high_col].max())

        if 'Dividends' not in hist:
            return result
        divs = hist['Dividends'][hist['Dividends'] > 0]
        if divs.empty:
            return result

        if not is_etf:
            window = min(len(divs), 2 * frequency + 1)
            median = divs.rolling(window=window, center=True, min_periods=1).median()
            divs = divs[divs <= 1.8 * median]
            annual = divs * frequency
        else:
            annual = divs.rolling(window=frequency, min_periods=frequency).sum()

        # Forward-fill each day's applicable annualised dividend; days before
        # the first usable dividend stay NaN and are excluded from the mean.
        annual_daily = annual.reindex(hist.index, method='ffill')
        daily_yield = (annual_daily / hist['Close'] * 100).dropna()
        daily_yield = daily_yield[daily_yield.index > last_date - pd.Timedelta(days=5 * 365)]

        if len(daily_yield) and daily_yield.index[-1] - daily_yield.index[0] >= pd.Timedelta(days=3 * 365):
            result['avg_yield_5y'] = float(daily_yield.mean())
        return result

    def fetch_price_history_summary(self, stock: Stock) -> Dict:
        """Pull ~6y of daily history (one extra year so the 5y window starts with a known dividend)."""
        try:
            hist = yf.Ticker(stock.symbol).history(period='6y', auto_adjust=False)
        except Exception as e:
            logger.warning(f"Price history fetch failed for {stock.symbol}: {e}")
            return {}
        return self.summarize_price_history(hist, infer_dividend_frequency(stock), stock.is_etf)

    @transaction.atomic
    def save_financial_metrics(self, symbol: str, include_history: bool = True) -> bool:
        """
        Fetch and save financial metrics to database

        Args:
            symbol: Stock ticker symbol
            include_history: also refresh the price-history-derived fields
                (current_price, 52-week range, avg_yield_5y). Costs one extra
                yfinance call, so latency-sensitive callers (sync-dividends)
                skip it and keep whatever the daily cron last stored.

        Returns:
            True if successful, False otherwise
        """
        try:
            # Ensure stock exists
            stock = Stock.objects.filter(symbol=symbol.upper()).first()
            if not stock:
                stock = self.save_stock_info(symbol)
                if not stock:
                    logger.error(f"Failed to create stock record for {symbol}")
                    return False
            
            # Fetch metrics from yfinance
            metrics = self.fetch_financial_metrics(symbol)
            if not metrics:
                logger.warning(f"No financial metrics available for {symbol}")
                return False
            
            pays_dividend = metrics.pop('pays_dividend', False)
            yield_pct     = metrics.pop('_yield_pct', None)   # transient — not a DB column

            # Calculate dividend growth if stock pays dividends
            if pays_dividend:
                growth_data = self.calculate_dividend_growth(symbol)
                metrics['dividend_growth_1y'] = growth_data['growth_1y']
                metrics['dividend_growth_5y'] = growth_data['growth_5y']

                # Chowder = correct_yield + 5Y dividend growth rate
                if yield_pct and metrics.get('dividend_growth_5y'):
                    chowder = yield_pct + float(metrics['dividend_growth_5y'])
                    metrics['chowder_number'] = Decimal(str(round(chowder, 2)))
                else:
                    metrics['chowder_number'] = None
            else:
                # Non-dividend stock - set all dividend metrics to None
                metrics['dividend_growth_1y'] = None
                metrics['dividend_growth_5y'] = None
                metrics['chowder_number'] = None
            
            metrics['pays_dividend'] = pays_dividend
            metrics['current_yield'] = (
                Decimal(str(round(min(yield_pct, 9999.99), 2))) if yield_pct else None
            )

            if include_history:
                for key, value in self.fetch_price_history_summary(stock).items():
                    if key == 'price_date':
                        metrics[key] = value
                    elif key == 'avg_yield_5y':
                        metrics[key] = Decimal(str(round(min(value, 9999.99), 2)))
                    else:
                        metrics[key] = Decimal(str(round(value, 4)))

            # Save to database
            financial_metrics, created = FinancialMetrics.objects.update_or_create(
                stock=stock,
                defaults=metrics
            )
            
            action = "Created" if created else "Updated"
            logger.info(f"{action} financial metrics for {symbol}")
            
            return True
            
        except Exception as e:
            logger.error(f"Error saving financial metrics for {symbol}: {str(e)}")
            return False
    
    def fetch_and_save_all(self, symbol: str, period: str = "1y") -> Dict:
        """
        Fetch and save all data for a stock symbol
        
        Args:
            symbol: Stock ticker symbol
            period: Period for historical data (e.g., '1y', '5y', 'max')
            
        Returns:
            Dictionary with counts of saved records
        """
        results = {
            'symbol': symbol.upper(),
            'success': False,
            'stock_saved': False,
            'prices_created': 0,
            'prices_updated': 0,
            'dividends_saved': 0,
            'splits_saved': 0,
            'financial_metrics_saved': False,
            'errors': []
        }
        
        try:
            # Save stock info
            stock = self.save_stock_info(symbol)
            if stock:
                results['stock_saved'] = True
            else:
                results['errors'].append('Failed to fetch stock info')
                return results
            
            # Save historical prices
            created, updated = self.save_historical_prices(symbol, period=period)
            results['prices_created'] = created
            results['prices_updated'] = updated
            
            # Save dividends
            results['dividends_saved'] = self.save_dividends(symbol)
            
            # Save splits
            results['splits_saved'] = self.save_splits(symbol)
            
            # Save financial metrics
            if self.save_financial_metrics(symbol):
                results['financial_metrics_saved'] = True
            else:
                results['errors'].append('Failed to fetch financial metrics')
            
            results['success'] = True
            
        except Exception as e:
            logger.error(f"Error in fetch_and_save_all for {symbol}: {str(e)}")
            results['errors'].append(str(e))

        return results


class PriceCacheService:
    """
    Real-time price layer with market-aware TTL.

    During NYSE hours (Mon–Fri 09:30–16:00 ET) prices are refreshed every 15 min
    from yfinance (15-min delayed, same as Yahoo Finance).  Outside market hours
    a 2-hour TTL keeps the last known close in cache.

    All pages share the same per-symbol cache key so discrepancies between views
    are impossible.  After market close the day's OHLC is lazily persisted to
    HistoricalPrice in a background thread.
    """

    LIVE_TTL = 15 * 60      # seconds — during market hours
    CLOSED_TTL = 2 * 3600   # seconds — outside market hours

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    @staticmethod
    def is_market_open() -> bool:
        """True when NYSE regular session is active (no holiday check)."""
        from zoneinfo import ZoneInfo
        now = datetime.now(tz=ZoneInfo('America/New_York'))
        if now.weekday() >= 5:          # Saturday or Sunday
            return False
        open_time  = now.replace(hour=9,  minute=30, second=0, microsecond=0)
        close_time = now.replace(hour=16, minute=0,  second=0, microsecond=0)
        return open_time <= now <= close_time

    @classmethod
    def get_prices(cls, symbols: list) -> dict:
        """
        Return {symbol: {'price': float, 'is_live': bool, 'price_date': str}}.

        is_live=True  → fresh yfinance price (intraday, 15-min delayed)
        is_live=False → last close from HistoricalPrice DB
        price_date    → ISO date string ('YYYY-MM-DD')
        """
        from django.core.cache import cache

        result = {}
        to_fetch = []

        for symbol in symbols:
            cached = cache.get(f"live_price_{symbol}")
            if cached is not None:
                result[symbol] = cached
            else:
                to_fetch.append(symbol)

        if to_fetch:
            is_open  = cls.is_market_open()
            ttl      = cls.LIVE_TTL if is_open else cls.CLOSED_TTL
            today    = date.today().isoformat()

            yf_prices = cls._fetch_yfinance_prices(to_fetch)

            for symbol in to_fetch:
                if symbol in yf_prices:
                    entry = {
                        'price':      yf_prices[symbol],
                        'is_live':    is_open,
                        'price_date': today,
                    }
                    cache.set(f"live_price_{symbol}", entry, timeout=ttl)
                    result[symbol] = entry

            # After close: persist today's candle to HistoricalPrice in background
            if not is_open and yf_prices:
                threading.Thread(
                    target=cls._lazy_save_historical,
                    args=(list(yf_prices.keys()),),
                    daemon=True,
                ).start()

        # Fall back to HistoricalPrice for any symbol yfinance could not serve
        missing = [s for s in symbols if s not in result]
        if missing:
            cls._fill_from_historical(missing, result)

        return result

    @classmethod
    def invalidate(cls, symbol: str) -> None:
        """Force a yfinance refresh on the next request for this symbol."""
        from django.core.cache import cache
        cache.delete(f"live_price_{symbol}")

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _fetch_yfinance_prices(symbols: list) -> dict:
        """Fast per-symbol last-price lookup via fast_info."""
        result = {}
        for symbol in symbols:
            try:
                price = yf.Ticker(symbol).fast_info.last_price
                if price is not None and not math.isnan(float(price)):
                    result[symbol] = float(price)
            except Exception as e:
                logger.warning(f"Live price fetch failed for {symbol}: {e}")
        return result

    @staticmethod
    def _fill_from_historical(symbols: list, result: dict) -> None:
        """Populate result with the most-recent HistoricalPrice close for each symbol."""
        from django.db.models import Max, Q
        latest_dates = (
            HistoricalPrice.objects.filter(stock__symbol__in=symbols)
            .values('stock__symbol')
            .annotate(latest_date=Max('date'))
        )
        date_map = {r['stock__symbol']: r['latest_date'] for r in latest_dates}
        if not date_map:
            return
        q = Q()
        for sym, dt in date_map.items():
            q |= Q(stock__symbol=sym, date=dt)
        for row in HistoricalPrice.objects.filter(q).values('stock__symbol', 'close', 'date'):
            result[row['stock__symbol']] = {
                'price':      float(row['close']),
                'is_live':    False,
                'price_date': row['date'].isoformat(),
            }

    @staticmethod
    def _lazy_save_historical(symbols: list) -> None:
        """Background thread: save today's full OHLC candle to HistoricalPrice if missing."""
        today = date.today()
        fetcher = StockDataFetcher()
        for symbol in symbols:
            try:
                if not HistoricalPrice.objects.filter(stock__symbol=symbol, date=today).exists():
                    fetcher.save_historical_prices(symbol, period='5d')
                    logger.info(f"Lazy-saved historical prices for {symbol}")
            except Exception as e:
                logger.warning(f"Lazy historical save failed for {symbol}: {e}")
