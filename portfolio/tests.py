from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from research.models import Stock, Dividend as ResearchDividend

from .models import Portfolio, Position, Transaction, Dividend as PortfolioDividend
from .services import PortfolioCalculationService


class AutoRecordDividendsTests(TestCase):
    """
    Covers the resync scenario: a user backfills a buy/sell transaction dated
    before an ex-dividend date *after* the dividend was already auto-recorded.
    The stored quantity/amount must be corrected on the next sync rather than
    frozen at whatever was true when the row was first created.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main')
        self.stock = Stock.objects.create(symbol='ACME', name='Acme Corp', currency='USD')
        self.ex_date = timezone.now().date() - timezone.timedelta(days=30)
        self.research_div = ResearchDividend.objects.create(
            stock=self.stock,
            date=self.ex_date,
            payment_date=self.ex_date + timezone.timedelta(days=5),
            amount=Decimal('1.00'),
        )

        # yfinance refresh is irrelevant to this logic and would hit the network.
        patcher = patch.object(PortfolioCalculationService, '_shares_held_on_date',
                                wraps=PortfolioCalculationService._shares_held_on_date)
        self.addCleanup(patcher.stop)
        patcher.start()

        fetch_patcher = patch('research.services.StockDataFetcher.save_dividends')
        fetch_patcher.start()
        self.addCleanup(fetch_patcher.stop)
        metrics_patcher = patch('research.services.StockDataFetcher.save_financial_metrics')
        metrics_patcher.start()
        self.addCleanup(metrics_patcher.stop)

    def _buy(self, quantity, days_before_ex):
        Transaction.objects.create(
            portfolio=self.portfolio,
            symbol='ACME',
            transaction_type='BUY',
            quantity=Decimal(quantity),
            price=Decimal('10'),
            transaction_date=timezone.make_aware(
                timezone.datetime.combine(
                    self.ex_date - timezone.timedelta(days=days_before_ex),
                    timezone.datetime.min.time(),
                )
            ),
        )

    def test_backfilled_earlier_buy_updates_existing_dividend(self):
        self._buy(10, days_before_ex=10)
        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(result['created'], 1)

        div = PortfolioDividend.objects.get(portfolio=self.portfolio, symbol='ACME')
        self.assertEqual(div.quantity, Decimal('10'))
        self.assertEqual(div.amount, Decimal('10.00'))

        # User forgot this buy and backfills it now, dated before the ex-date.
        self._buy(5, days_before_ex=20)

        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(result['created'], 0)
        self.assertEqual(result['updated'], 1)

        div.refresh_from_db()
        self.assertEqual(div.quantity, Decimal('15'))
        self.assertEqual(div.amount, Decimal('15.00'))
        self.assertEqual(PortfolioDividend.objects.filter(portfolio=self.portfolio, symbol='ACME').count(), 1)

    def test_backfilled_sell_to_zero_deletes_dividend(self):
        self._buy(10, days_before_ex=10)
        PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(PortfolioDividend.objects.filter(portfolio=self.portfolio).count(), 1)

        Transaction.objects.create(
            portfolio=self.portfolio,
            symbol='ACME',
            transaction_type='SELL',
            quantity=Decimal('10'),
            price=Decimal('12'),
            transaction_date=timezone.make_aware(
                timezone.datetime.combine(
                    self.ex_date - timezone.timedelta(days=9),
                    timezone.datetime.min.time(),
                )
            ),
        )

        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(result['deleted'], 1)
        self.assertEqual(PortfolioDividend.objects.filter(portfolio=self.portfolio).count(), 0)

    def test_manually_edited_dividend_is_never_touched(self):
        self._buy(10, days_before_ex=10)
        PortfolioCalculationService.auto_record_dividends(self.portfolio)

        div = PortfolioDividend.objects.get(portfolio=self.portfolio, symbol='ACME')
        div.is_manual = True
        div.amount = Decimal('999.00')
        div.save(update_fields=['is_manual', 'amount'])

        self._buy(5, days_before_ex=20)
        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(result['updated'], 0)
        self.assertEqual(result['created'], 0)

        div.refresh_from_db()
        self.assertEqual(div.amount, Decimal('999.00'))

    def test_unchanged_run_is_idempotent(self):
        self._buy(10, days_before_ex=10)
        PortfolioCalculationService.auto_record_dividends(self.portfolio)
        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)
        self.assertEqual(result['created'], 0)
        self.assertEqual(result['updated'], 0)
        self.assertEqual(result['deleted'], 0)
        self.assertEqual(result['skipped'], 1)

    def test_oversized_amount_is_skipped_without_crashing_the_sync(self):
        """
        quantity x per-share amount can exceed Dividend.amount's max_digits=10
        for a large enough position (a big institutional-size share count).
        That row should be skipped and reported, not take the whole sync down.
        """
        huge_stock = Stock.objects.create(symbol='HUGE', name='Huge Corp', currency='USD')
        ResearchDividend.objects.create(
            stock=huge_stock,
            date=self.ex_date,
            payment_date=self.ex_date + timezone.timedelta(days=5),
            amount=Decimal('1.00'),
        )
        Transaction.objects.create(
            portfolio=self.portfolio,
            symbol='HUGE',
            transaction_type='BUY',
            quantity=Decimal('100000000'),
            price=Decimal('1'),
            transaction_date=timezone.make_aware(
                timezone.datetime.combine(
                    self.ex_date - timezone.timedelta(days=10),
                    timezone.datetime.min.time(),
                )
            ),
        )
        self._buy(10, days_before_ex=10)  # unrelated ACME dividend should still process fine

        result = PortfolioCalculationService.auto_record_dividends(self.portfolio)

        self.assertEqual(result['created'], 1)
        self.assertIn('HUGE', result.get('errors', []))
        self.assertEqual(PortfolioDividend.objects.filter(portfolio=self.portfolio, symbol='ACME').count(), 1)
        self.assertEqual(PortfolioDividend.objects.filter(portfolio=self.portfolio, symbol='HUGE').count(), 0)


class SpinOffCostBasisTests(TestCase):
    """
    A spin-off is a virtual buy: the shares received need a real cost basis
    (the fair-market-value price entered on the SPOF transaction), not a $0
    one, otherwise selling them later overstates profit.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main')
        Stock.objects.create(symbol='PARENT', name='Parent Co', currency='USD')
        Stock.objects.create(symbol='SPINCO', name='Spin Co', currency='USD')

    def _tx(self, **kwargs):
        defaults = dict(
            portfolio=self.portfolio, quantity=Decimal('1'), price=Decimal('0'),
            commission=Decimal('0'), transaction_date=timezone.now(),
        )
        defaults.update(kwargs)
        tx = Transaction.objects.create(**defaults)
        if tx.transaction_type in ('BUY', 'SELL', 'SPOF'):
            PortfolioCalculationService.update_position_from_transaction(tx)
        return tx

    def test_spof_establishes_cost_basis_like_a_buy(self):
        self._tx(symbol='SPINCO', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('5.00'))
        position = self.portfolio.positions.get(symbol='SPINCO')
        self.assertEqual(position.quantity, Decimal('10'))
        self.assertEqual(position.average_cost, Decimal('5.00'))

    def test_spof_blends_with_existing_buy_lot(self):
        self._tx(symbol='PARENT', transaction_type='BUY', quantity=Decimal('10'), price=Decimal('20.00'))
        # Spin-off of the same symbol (e.g. a return-of-capital adjustment) blends in
        self._tx(symbol='PARENT', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('10.00'))
        position = self.portfolio.positions.get(symbol='PARENT')
        self.assertEqual(position.quantity, Decimal('20'))
        self.assertEqual(position.average_cost, Decimal('15.00'))  # (10*20 + 10*10) / 20

    def test_selling_spof_shares_uses_spof_price_not_zero(self):
        self._tx(symbol='SPINCO', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('5.00'))
        self._tx(symbol='SPINCO', transaction_type='SELL', quantity=Decimal('4'), price=Decimal('8.00'))
        position = self.portfolio.positions.get(symbol='SPINCO')
        self.assertEqual(position.quantity, Decimal('6'))
        # average_cost must stay at the SPOF-established basis, not reset to 0
        self.assertEqual(position.average_cost, Decimal('5.00'))
        self.assertEqual(position.total_cost, Decimal('30.00'))  # 6 remaining shares * $5 basis

    def test_rebuild_position_replays_spof_correctly(self):
        self._tx(symbol='SPINCO', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('5.00'))
        PortfolioCalculationService.rebuild_position(self.portfolio, 'SPINCO')
        position = self.portfolio.positions.get(symbol='SPINCO')
        self.assertEqual(position.quantity, Decimal('10'))
        self.assertEqual(position.average_cost, Decimal('5.00'))

    def test_total_amount_treats_spof_like_a_buy(self):
        tx = self._tx(symbol='SPINCO', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('5.00'))
        self.assertEqual(tx.total_amount, Decimal('50.00'))

    def test_broker_summary_does_not_count_spof_as_a_sale(self):
        self._tx(symbol='PARENT', transaction_type='BUY', quantity=Decimal('10'), price=Decimal('20.00'),
                  broker='Degiro')
        self._tx(symbol='SPINCO', transaction_type='SPOF', quantity=Decimal('10'), price=Decimal('5.00'),
                  broker='Degiro')
        summary = {b['broker']: b for b in PortfolioCalculationService.calculate_broker_summary(self.portfolio)}
        # SPOF must not be subtracted from total_invested like a cash sale would be
        self.assertEqual(summary['Degiro']['total_invested'], 200.0)


class OptionPremiumTests(TestCase):
    """
    Option premiums (OPT_PAID / OPT_REC) are cash-only entries — no Position
    is created/updated, but they must flow into the portfolio's cash balance
    and yearly summary like every other cash transaction type.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main')

    def test_total_amount_opt_paid_adds_commission(self):
        tx = Transaction.objects.create(
            portfolio=self.portfolio, symbol='AAPL', transaction_type='OPT_PAID',
            quantity=Decimal('100'), price=Decimal('2.50'), commission=Decimal('1.00'),
            transaction_date=timezone.now(),
        )
        self.assertEqual(tx.total_amount, Decimal('251.00'))

    def test_total_amount_opt_rec_subtracts_commission(self):
        tx = Transaction.objects.create(
            portfolio=self.portfolio, symbol='AAPL', transaction_type='OPT_REC',
            quantity=Decimal('100'), price=Decimal('2.50'), commission=Decimal('1.00'),
            transaction_date=timezone.now(),
        )
        self.assertEqual(tx.total_amount, Decimal('249.00'))

    def test_option_premium_does_not_create_a_position(self):
        Transaction.objects.create(
            portfolio=self.portfolio, symbol='AAPL', transaction_type='OPT_REC',
            quantity=Decimal('100'), price=Decimal('2.50'), transaction_date=timezone.now(),
        )
        self.assertFalse(self.portfolio.positions.filter(symbol='AAPL').exists())

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_cash_balance_reflects_premium_paid_and_received(self):
        self.client.force_login(self.user)
        self.client.post(reverse('portfolio:transaction_create_view', args=[self.portfolio.id]), {
            'transaction_type': 'OPT_REC', 'symbol': 'AAPL', 'quantity': '100', 'price': '2.50',
            'commission': '1.00', 'transaction_date': timezone.now().date().isoformat(),
            'transaction_currency': 'USD',
        })
        self.client.post(reverse('portfolio:transaction_create_view', args=[self.portfolio.id]), {
            'transaction_type': 'OPT_PAID', 'symbol': 'MSFT', 'quantity': '50', 'price': '1.20',
            'commission': '0.50', 'transaction_date': timezone.now().date().isoformat(),
            'transaction_currency': 'USD',
        })

        response = self.client.get(reverse('portfolio:portfolio_detail_view', args=[self.portfolio.id]))
        balances = {b['currency']: b['balance'] for b in response.context['cash_balances']}
        # +249 (100*2.50 - 1) - 60.50 (50*1.20 + 0.50) = 188.50
        self.assertEqual(balances['USD'], 188.50)

        self.assertFalse(self.portfolio.positions.filter(symbol__in=['AAPL', 'MSFT']).exists())


class DividendCrudViewTests(TestCase):
    """
    Covers the manual edit/delete UI: editing a Dividend must mark it
    is_manual=True so auto_record_dividends leaves it alone afterward.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.client.force_login(self.user)
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main')
        self.stock = Stock.objects.create(symbol='ACME', name='Acme Corp', currency='USD')

    def test_edit_view_marks_previously_auto_recorded_dividend_manual(self):
        div = PortfolioDividend.objects.create(
            portfolio=self.portfolio, symbol='ACME', amount=Decimal('10.00'),
            quantity=Decimal('10'), payment_date=timezone.now().date(),
            ex_dividend_date=timezone.now().date(), notes='Auto-recorded', is_manual=False,
        )
        response = self.client.post(
            reverse('portfolio:dividend_edit_view', args=[self.portfolio.id, div.id]),
            {
                'symbol': 'ACME',
                'amount': '11.00',
                'quantity': '10',
                'tax': '0',
                'payment_date': div.payment_date.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 302)
        div.refresh_from_db()
        self.assertTrue(div.is_manual)
        self.assertEqual(div.amount, Decimal('11.00'))

    def test_delete_view_removes_dividend(self):
        div = PortfolioDividend.objects.create(
            portfolio=self.portfolio, symbol='ACME', amount=Decimal('10.00'), is_manual=True,
        )
        response = self.client.post(reverse('portfolio:dividend_delete_view', args=[self.portfolio.id, div.id]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PortfolioDividend.objects.filter(pk=div.id).exists())

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_edit_form_renders(self):
        div = PortfolioDividend.objects.create(
            portfolio=self.portfolio, symbol='ACME', amount=Decimal('10.00'), is_manual=True,
        )
        response = self.client.get(reverse('portfolio:dividend_edit_view', args=[self.portfolio.id, div.id]))
        self.assertEqual(response.status_code, 200)

    def test_other_users_dividend_is_not_editable(self):
        other = User.objects.create_user(username='other', password='pw')
        other_portfolio = Portfolio.objects.create(user=other, name='Other')
        div = PortfolioDividend.objects.create(
            portfolio=other_portfolio, symbol='ACME', amount=Decimal('10.00'), is_manual=True,
        )
        response = self.client.post(
            reverse('portfolio:dividend_edit_view', args=[other_portfolio.id, div.id]),
            {'symbol': 'ACME', 'amount': '999', 'payment_date': ''},
        )
        self.assertEqual(response.status_code, 404)


@override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
class MixedCurrencyDisplayTests(TestCase):
    """
    Positions are priced in their stock's own currency: EUR instruments must
    show €, and portfolio totals must convert every position to the
    portfolio's native currency instead of adding EUR and USD 1:1.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.client.force_login(self.user)
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main', native_currency='EUR')
        Stock.objects.create(symbol='SXR8.DE', name='iShares S&P 500', currency='EUR')
        Stock.objects.create(symbol='ACME', name='Acme Corp', currency='USD')
        Position.objects.create(portfolio=self.portfolio, symbol='SXR8.DE',
                                quantity=Decimal('10'), average_cost=Decimal('100'))
        Position.objects.create(portfolio=self.portfolio, symbol='ACME',
                                quantity=Decimal('10'), average_cost=Decimal('50'))

        prices = {
            'SXR8.DE': {'price': 110.0, 'is_live': True, 'price_date': None},
            'ACME':    {'price': 60.0,  'is_live': True, 'price_date': None},
        }
        for target in ('portfolio.services.PriceCacheService.get_prices',
                       'portfolio.views.PriceCacheService.get_prices',
                       'research.services.PriceCacheService.get_prices'):
            patcher = patch(target, side_effect=lambda symbols: {s: prices[s] for s in symbols if s in prices})
            self.addCleanup(patcher.stop)
            patcher.start()

        # 1 USD = 0.5 EUR keeps the expected numbers easy to read
        fx = patch('portfolio.services.FXRateService.get_rate',
                   side_effect=lambda f, t, d: (Decimal('1'), 'same_currency') if f == t else (Decimal('0.5'), 'frankfurter'))
        self.addCleanup(fx.stop)
        fx.start()

    def test_summary_totals_are_converted_to_native_currency(self):
        summary = PortfolioCalculationService.calculate_portfolio_summary(self.portfolio)
        self.assertEqual(summary['currency'], 'EUR')
        self.assertEqual(summary['fx_missing'], [])
        # EUR 10×110 + USD 10×60 × 0.5
        self.assertAlmostEqual(summary['summary']['current_value'], 1100 + 300)
        self.assertAlmostEqual(summary['summary']['total_invested'], 1000 + 250)
        by_symbol = {p['symbol']: p for p in summary['positions']}
        self.assertEqual(by_symbol['SXR8.DE']['currency'], 'EUR')
        self.assertEqual(by_symbol['ACME']['currency'], 'USD')

    def test_missing_fx_rate_is_flagged(self):
        with patch('portfolio.services.FXRateService.get_rate',
                   side_effect=lambda f, t, d: (Decimal('1'), 'same_currency') if f == t else (None, 'unavailable')):
            summary = PortfolioCalculationService.calculate_portfolio_summary(self.portfolio)
        self.assertEqual(summary['fx_missing'], ['USD'])

    def test_detail_page_shows_each_position_in_its_own_currency(self):
        response = self.client.get(reverse('portfolio:portfolio_detail_view', args=[self.portfolio.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '€110.00')   # SXR8.DE price
        self.assertContains(response, '$60.00')    # ACME price
        self.assertContains(response, '€1400.00')  # converted current value total

    def test_position_rows_show_size_in_native_currency_with_local_underneath(self):
        response = self.client.get(reverse('portfolio:portfolio_detail_view', args=[self.portfolio.id]))
        content = response.content.decode()
        # ACME value: $600 → €300 in the row, $600 kept underneath; sorts by the EUR amount
        self.assertIn('data-sort="300.00"', content)
        self.assertIn('€300.00', content)
        self.assertIn('$600.00', content)
        self.assertContains(response, 'Value (EUR)')
        # Per-share figures stay in the instrument's own currency
        self.assertContains(response, '$50.00')    # ACME avg cost

    def test_position_page_shows_size_in_native_and_local(self):
        response = self.client.get(reverse('portfolio:position_detail_view', args=[self.portfolio.id, 'ACME']))
        self.assertContains(response, '€300.00')           # current value in EUR
        self.assertContains(response, '$600.00 in USD')    # local underneath
        self.assertContains(response, '$60.00')            # price stays local
        self.assertContains(response, '+€50.00')           # gain: $100 → €50

    def test_list_page_shows_native_currency_totals(self):
        response = self.client.get(reverse('portfolio:portfolio_list_view'))
        self.assertContains(response, '€1400.00')
        self.assertNotContains(response, '$1400.00')

    def test_combined_page_converts_totals(self):
        response = self.client.get(reverse('portfolio:portfolio_combined_view'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '€110.00')
        self.assertContains(response, '€1400.00')


@override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
class UnknownCurrencyFallbackTests(TestCase):
    """
    When a stock's currency can't be detected it must never silently become
    USD: positions fall back to the first BUY's currency or are left out of
    the totals, and the user can set it (position page / transaction form),
    with a soft confirmation when the choice disagrees with the stock's.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='pw')
        self.client.force_login(self.user)
        self.portfolio = Portfolio.objects.create(user=self.user, name='Main', native_currency='EUR')
        self.stock = Stock.objects.create(symbol='MYST', name='Mystery', currency='', currency_source='unknown')
        Stock.objects.create(symbol='SXR8.DE', name='iShares S&P 500', currency='EUR')
        Position.objects.create(portfolio=self.portfolio, symbol='MYST',
                                quantity=Decimal('10'), average_cost=Decimal('10'))

        patcher = patch('portfolio.services.PriceCacheService.get_prices',
                        side_effect=lambda symbols: {s: {'price': 12.0, 'is_live': True, 'price_date': None} for s in symbols})
        self.addCleanup(patcher.stop)
        patcher.start()
        fx = patch('portfolio.services.FXRateService.get_rate',
                   side_effect=lambda f, t, d: (Decimal('1'), 'same_currency') if f == t else (Decimal('0.5'), 'frankfurter'))
        self.addCleanup(fx.stop)
        fx.start()
        for target in ('portfolio.services.PortfolioCalculationService.fetch_and_store_buy_yield',
                       'portfolio.services.PortfolioCalculationService.fetch_and_store_transaction_tax'):
            p = patch(target)
            self.addCleanup(p.stop)
            p.start()

    def _post_buy(self, symbol, currency, **extra):
        return self.client.post(reverse('portfolio:transaction_create_view', args=[self.portfolio.id]), {
            'transaction_type': 'BUY', 'symbol': symbol, 'quantity': '1', 'price': '100',
            'commission': '0', 'transaction_date': timezone.now().date().isoformat(),
            'transaction_currency': currency, **extra,
        })

    def test_unknown_currency_is_left_out_of_totals(self):
        summary = PortfolioCalculationService.calculate_portfolio_summary(self.portfolio)
        self.assertEqual(summary['currency_unknown'], ['MYST'])
        self.assertEqual(summary['summary']['current_value'], 0)
        self.assertTrue(summary['positions'][0]['currency_needs_review'])

    def test_unknown_currency_falls_back_to_first_buy_currency(self):
        Transaction.objects.create(
            portfolio=self.portfolio, symbol='MYST', transaction_type='BUY', quantity=Decimal('10'),
            price=Decimal('10'), transaction_date=timezone.now(), transaction_currency='USD',
        )
        summary = PortfolioCalculationService.calculate_portfolio_summary(self.portfolio)
        self.assertEqual(summary['positions'][0]['currency'], 'USD')
        self.assertEqual(summary['currency_unknown'], [])
        self.assertAlmostEqual(summary['summary']['current_value'], 10 * 12.0 * 0.5)

    def test_position_page_sets_manual_currency(self):
        url = reverse('portfolio:position_detail_view', args=[self.portfolio.id, 'MYST'])
        self.assertContains(self.client.get(url), "couldn't be detected automatically")
        self.client.post(url, {'action': 'set_currency', 'currency': 'gbp'})
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.currency, self.stock.currency_source), ('GBP', 'manual'))
        self.assertFalse(self.stock.currency_needs_review)

    def test_buy_for_unknown_currency_stock_asks_first_then_saves_choice(self):
        response = self._post_buy('MYST', 'EUR')
        self.assertEqual(response.status_code, 200)
        self.assertIn("couldn't be detected", response.context['currency_warning'])
        self.assertFalse(Transaction.objects.filter(symbol='MYST').exists())

        response = self._post_buy('MYST', 'EUR', currency_confirmed='1')
        self.assertEqual(response.status_code, 302)
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.currency, self.stock.currency_source), ('EUR', 'manual'))

    def test_buy_in_mismatching_currency_is_soft_confirmed(self):
        response = self._post_buy('SXR8.DE', 'USD')
        self.assertIn('trades in EUR', response.context['currency_warning'])
        self.assertFalse(Transaction.objects.filter(symbol='SXR8.DE').exists())

        response = self._post_buy('SXR8.DE', 'USD', currency_confirmed='1')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Transaction.objects.get(symbol='SXR8.DE').transaction_currency, 'USD')
        # Overriding a transaction doesn't change the stock's own currency
        self.assertEqual(Stock.objects.get(symbol='SXR8.DE').currency, 'EUR')

    def test_buy_in_matching_currency_needs_no_confirmation(self):
        self.assertEqual(self._post_buy('SXR8.DE', 'EUR').status_code, 302)
