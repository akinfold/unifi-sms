"""Documented balance routes and conservative monetary response recognition."""

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re


_CURRENCIES = {
    "EUR": ("EUR", "€"), "GBP": ("GBP", "£"), "NGN": ("NGN", "₦"),
    "USD": ("USD", "US$", "$"), "MXN": ("MXN", "MX$", "$"),
    "BRL": ("BRL", "R$"), "AUD": ("AUD", "A$", "$"),
    "NZD": ("NZD", "NZ$", "$"), "RUB": ("RUB", "₽", "руб.", "руб", "рубль", "рубля", "рублей", "р."),
    "CAD": ("CAD", "C$", "$"), "INR": ("INR", "₹"),
    "ZAR": ("ZAR",), "JPY": ("JPY", "¥"), "CNY": ("CNY", "元"),
    "CHF": ("CHF",), "PLN": ("PLN", "zł"), "TRY": ("TRY", "₺"),
    "UAH": ("UAH", "₴"), "KZT": ("KZT", "₸"), "TWD": ("TWD", "NT$"),
    "PHP": ("PHP", "₱"), "THB": ("THB", "฿"), "IDR": ("IDR", "Rp"), "PEN": ("PEN", "S/"),
    "SEK": ("SEK", "kr"), "CZK": ("CZK", "Kč"), "RON": ("RON", "lei"),
    "XAF": ("XAF", "FCFA"), "XOF": ("XOF", "FCFA"), "MYR": ("MYR", "RM"),
    "AED": ("AED",), "SAR": ("SAR",), "KES": ("KES", "KSh"),
}
_CATALOG = json.loads(Path(__file__).with_name("balance_catalog.json").read_text(encoding="utf-8"))
_BALANCE = re.compile(r"\b(?:balance|credit|crédit|solde|guthaben|saldo|airtime|баланс|остаток|balans|saldosi|bakiye|beltegoed|krediet)\b", re.I)
_NUMBER = r"[-+−]?[0-9](?:[0-9., \u00a0\u202f]*[0-9])?"
_QUOTA = re.compile(r"^\s*(?:%|[kmgt]b\b|[kmgt]ib\b|minutes?\b|mins?\b|days?\b|hours?\b|гб\b|мб\b|мин\b)", re.I)


# Recognize the full reply shape when the modem loses Cyrillic bytes.
_MEGAFON_DAMAGED_REPLY = re.compile(
    r"\?{4}Ñ\? \?{10}Ñ\?: (?P<amount>[-+]?[0-9]{1,12}(?:[.,][0-9]{1,2})?) Ñ\?Ñ\?{3}\."
)


def network_hint(value):
    """Accept only five- or six-digit home network codes."""
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{5,6}", value) else ""


def carrier_details(network):
    """Return the carrier and documented balance requests for an exact home network."""
    carrier = _CATALOG.get(network_hint(network), {})
    label = " · ".join((carrier["carrier"], carrier["country"])) if carrier else ""
    profiles = []
    for route in carrier.get("routes", []):
        profile = manual_profile({
            "label": label, "currency": carrier["currency"],
            **{key: route[key] for key in ("transport", "code", "destination", "text") if key in route},
        })
        profiles.append({**profile, "id": route.get("id", "catalog"), "source": route["source"]})
    return label, profiles


def test_profile(payload, network, carrier_name=""):
    """Validate an editable request and keep catalog metadata for exact matches."""
    profile = manual_profile(payload)
    label, profiles = carrier_details(network)
    fields = ("transport", "code", "destination", "text", "currency", "marker")
    for candidate in profiles:
        if all(candidate[key] == profile[key] for key in fields):
            return {**profile, "id": candidate["id"], "label": candidate["label"]}
    return {**profile, "label": label or carrier_name or profile["label"]}


def validate_recognition(payload):
    """Validate an agreed ISO currency and an optional literal amount prefix."""
    currency = payload.get("currency", "")
    marker = payload.get("marker", "")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Enter a three-letter currency code, such as EUR.")
    if not isinstance(marker, str) or len(marker) > 80 or any(not c.isprintable() for c in marker):
        raise ValueError("The amount marker must be at most 80 printable characters.")
    if marker and not marker.strip():
        raise ValueError("The amount marker cannot contain only whitespace.")
    return {"currency": currency, "marker": marker}


def manual_profile(payload):
    """Validate one manual route without accepting executable expressions or patterns."""
    allowed = {"id", "label", "transport", "code", "destination", "text", "sender", "currency", "marker", "timeout"}
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise ValueError("Unknown manual profile fields.")
    result = {key: payload.get(key, "") for key in allowed - {"timeout"}}
    if any(not isinstance(value, str) for value in result.values()):
        raise ValueError("Profile fields must be text.")
    result["id"] = "manual"
    result["label"] = result["label"] or "Manual profile"
    if len(result["label"]) > 100 or any(not c.isprintable() for c in result["label"]):
        raise ValueError("The profile label must be at most 100 printable characters.")
    currency = result["currency"]
    recognition = validate_recognition({**result, "currency": currency or "USD"})
    result["marker"] = recognition["marker"]
    result["sender"] = result["sender"].strip()
    timeout = payload.get("timeout", 30 if result["transport"] == "ussd" else 90)
    upper_timeout = 60 if result["transport"] == "ussd" else 300
    if type(timeout) is not int or not 5 <= timeout <= upper_timeout:
        raise ValueError(f"Enter a response timeout from 5 to {upper_timeout} seconds.")
    result["timeout"] = timeout
    transport = result["transport"]
    if transport not in {"ussd", "sms", "code"}:
        raise ValueError("Choose USSD, SMS, or code followed by SMS.")
    if transport in {"ussd", "code"}:
        if (not re.fullmatch(r"[*#][*#0-9]{0,30}#", result["code"])
                or not re.search(r"[0-9]", result["code"])):
            raise ValueError("A dial code must contain only digits, * and #, and end in #.")
        if result["destination"] or result["text"]:
            raise ValueError("Dial-code profiles cannot contain an SMS destination or body.")
    else:
        if result["code"] or not re.fullmatch(r"(?:[0-9]{2,15}|\+[1-9][0-9]{7,14})", result["destination"]):
            raise ValueError("An SMS profile requires a short number or an international destination.")
        if len(result["text"]) > 160 or any(not c.isprintable() for c in result["text"]):
            raise ValueError("The SMS body must contain at most 160 printable characters.")
    if transport == "ussd":
        if result["sender"]:
            raise ValueError("Direct USSD profiles do not use an SMS sender.")
    elif result["sender"] and not valid_reply_sender(result["sender"]):
        raise ValueError("Enter the exact reply sender shown in received SMS.")
    return result


def valid_reply_sender(value):
    return bool(re.fullmatch(r"[^\W_][\w+ ._-]{0,63}|\+[0-9]{1,15}", value))


def _amount(raw):
    value = raw.replace("−", "-").replace("\u00a0", " ").replace("\u202f", " ")
    sign = ""
    if value[:1] in {"-", "+"}:
        sign, value = value[0], value[1:]
    if " " in value:
        if not re.fullmatch(r"[0-9]{1,3}(?: [0-9]{3})+(?:[.,][0-9]{1,2})?", value):
            return None
        value = value.replace(" ", "")
    if "." in value and "," in value:
        decimal, grouping = (".", ",") if value.rfind(".") > value.rfind(",") else (",", ".")
        if not re.fullmatch(r"[0-9]{1,3}(?:" + re.escape(grouping) + r"[0-9]{3})+" + re.escape(decimal) + r"[0-9]{1,2}", value):
            return None
        value = value.replace(grouping, "").replace(decimal, ".")
    elif "." in value or "," in value:
        if not re.fullmatch(r"[0-9]+[.,][0-9]{1,2}", value):
            return None
        value = value.replace(",", ".")
    if len(value.split(".")[0]) > 12:
        return None
    try:
        return Decimal(sign + value)
    except InvalidOperation:
        return None


def readable_balance_reply(text, profile):
    if (profile.get("id") == "megafon-ru:balance"
            and profile.get("transport") == "ussd"
            and profile.get("code") == "*100#"
            and profile.get("currency") == "RUB"
            and not profile.get("marker")):
        match = _MEGAFON_DAMAGED_REPLY.fullmatch(text)
        if match:
            return f"Баланс МегаФона: {match['amount']} руб."
    return text


def parse_balance(text, profile):
    """Return one monetary amount, or None for unrecognized or ambiguous text."""
    if not isinstance(text, str) or not 0 < len(text) <= 4096:
        return None
    if any(not c.isprintable() and c not in "\r\n\t\u00a0\u202f" for c in text):
        return None
    try:
        recognition = validate_recognition(profile)
    except (ValueError, AttributeError):
        return None
    text = readable_balance_reply(text, profile)
    currency, marker = recognition["currency"], recognition["marker"]
    currency_aliases = _CURRENCIES.get(currency, (currency,))
    aliases = "(?:" + "|".join(re.escape(alias) for alias in sorted(currency_aliases, key=len, reverse=True)) + ")"
    if marker:
        if text.casefold().count(marker.casefold()) != 1:
            return None
        location = re.search(re.escape(marker), text, re.I)
        if not location:
            return None
        start = location.end()
        pattern = re.compile(r"\s*(?:" + aliases + r"\s*)?(?P<amount>" + _NUMBER + r")(?![\w/:-]|[.,][0-9])", re.I)
        found = pattern.match(text, start)
        if not found or _QUOTA.match(text[found.end():]):
            return None
        # Reject a conflicting explicit currency rather than changing its meaning.
        tail = text[found.end():]
        for other, symbols in _CURRENCIES.items():
            if other != currency and any(re.match(r"\s*" + re.escape(s) + r"(?!\w)", tail, re.I) for s in symbols if s not in currency_aliases):
                return None
        return _amount(found["amount"])
    if not _BALANCE.search(text):
        return None
    pattern = re.compile(
        r"(?<![\w.,/:+-])(?:" + aliases + r"\s*(?P<before>" + _NUMBER + r")|(?P<after>" + _NUMBER + r")\s*" + aliases + r")(?![\w/:-]|[.,][0-9])", re.I)
    matches = list(pattern.finditer(text))
    all_aliases = "(?:" + "|".join(
        re.escape(alias) for alias in sorted(
            {currency, *(alias for group in _CURRENCIES.values() for alias in group)},
            key=len, reverse=True,
        )
    ) + ")"
    all_money = re.compile(
        r"(?<![\w.,/:+-])(?:" + all_aliases + r"\s*" + _NUMBER
        + "|" + _NUMBER + r"\s*" + all_aliases + r")(?![\w/:-]|[.,][0-9])", re.I)
    if len(list(all_money.finditer(text))) != 1:
        return None
    if len(matches) != 1 or _QUOTA.match(text[matches[0].end():]):
        return None
    money = matches[0]
    associated = False
    for label in _BALANCE.finditer(text):
        if label.end() <= money.start():
            gap = text[label.end():money.start()]
        elif money.end() <= label.start():
            gap = text[money.end():label.start()]
        else:
            continue
        if (len(gap) <= 40 and not re.search(r"[0-9\r\n;.!?]", gap)
                and not re.search(r"\b(?:bonus|limit|renewal|price|cost|top|recharge|data)\b", gap, re.I)):
            associated = True
    return _amount(money["before"] or money["after"]) if associated else None


def recognize_amount(reply, profile):
    """Return the amount and its currency when the reply identifies both."""
    currency = profile["currency"]
    if currency:
        return parse_balance(reply, profile), currency
    matches = {}
    for candidate in _CURRENCIES:
        amount = parse_balance(reply, {**profile, "currency": candidate, "marker": ""})
        if amount is not None:
            matches[candidate] = amount
    if len(matches) == 1:
        currency, amount = matches.popitem()
        return amount, currency
    return None, ""
