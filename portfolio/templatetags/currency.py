from django import template

from portfolio.currency import currency_symbol as _currency_symbol

register = template.Library()


@register.filter
def currency_symbol(code):
    """{{ pos.currency|currency_symbol }} → '€'"""
    return _currency_symbol(code)
