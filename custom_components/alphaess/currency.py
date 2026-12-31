"""Currency handling for the monetary sensors.

AlphaESS answers `moneyType` with either an ISO 4217 code or the currency
symbol, and has changed which one it sends. Home Assistant's monetary device
class only accepts a code, so a symbol has to be resolved to one.

Some symbols name more than one currency, and there the only honest tiebreak
available is the currency Home Assistant is already configured for: a "$" from
an inverter belonging to someone running AUD is far more likely to be AUD than
USD.
"""
from __future__ import annotations

from homeassistant.generated import currencies

# Symbol -> the ISO codes that share it, most common first. A single-entry list
# is unambiguous and is used whatever Home Assistant is configured for.
SYMBOL_TO_ISO: dict[str, list[str]] = {
    "$": ["USD", "AUD", "CAD", "NZD", "SGD", "HKD", "MXN"],
    "€": ["EUR"],
    "£": ["GBP"],
    "¥": ["JPY", "CNY"],
    "元": ["CNY"],
    "₩": ["KRW"],
    "₹": ["INR"],
    "₽": ["RUB"],
    "₺": ["TRY"],
    "R$": ["BRL"],
    "₫": ["VND"],
    "₴": ["UAH"],
    "₱": ["PHP"],
    "₦": ["NGN"],
    "Fr": ["CHF"],
    "kr": ["SEK", "NOK", "DKK", "ISK"],
    "zł": ["PLN"],
    "Kč": ["CZK"],
    "A$": ["AUD"],
    "C$": ["CAD"],
    "NZ$": ["NZD"],
    "R": ["ZAR"],
}


def currency_candidates(value: object) -> list[str]:
    """Return only currencies identified by the API code or symbol."""
    normalized = value.strip() if isinstance(value, str) else ""
    # Only active currencies are valid for today's income. Even "BAD" is
    # a historic ISO code, but should not register a monetary unit today.
    if normalized.isascii() and normalized.upper() in currencies.ACTIVE_CURRENCIES:
        return [normalized.upper()]
    return SYMBOL_TO_ISO.get(normalized, [])


def normalize_currency_unit(value: object, fallback: str | None) -> str | None:
    """Prefer the site's currency for ambiguous symbols, then the most common."""
    candidates = currency_candidates(value)
    if not candidates:
        return fallback

    configured = (fallback or "").strip().upper()
    return configured if configured in candidates else candidates[0]
