"""Currency display helpers shared by views and templates."""

CURRENCY_SYMBOLS = {
    'USD': '$',
    'EUR': '€',
    'GBP': '£',
    'JPY': '¥',
}


def currency_symbol(code):
    """
    'EUR' → '€'; other codes fall back to the code plus a space ('CHF ').
    A missing currency shows '?' — guessing '$' is how EUR stocks ended up as dollars.
    """
    if not code:
        return '?'
    code = code.upper()
    return CURRENCY_SYMBOLS.get(code, f"{code} ")


def format_money(code, amount):
    """'EUR', 1234.5 → '€1,234.50'."""
    return f"{currency_symbol(code)}{amount:,.2f}"
