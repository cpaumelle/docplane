"""Server-side content guard for scoped writers.

A SCOPED_CONTRIBUTOR principal may carry a named content guard. Every write
request from it (any method other than GET/HEAD/OPTIONS) is scanned before the
route runs: every string in the JSON body, object keys included, and every
query-string value. A match refuses the whole request with HTTP 422
``CONTENT_GUARD_REFUSED``. The refusal names the guard, the rule and the JSON
pointer of the offending field (omitted when an object key itself matched); it
never contains, logs or stores the matched text.

``FINANCIAL_IDENTIFIERS`` is deliberately conservative: it refuses some text
that is not financial (for example a shell ``$1`` reads as a dollar amount),
because a false refusal costs a rewrite while a false pass leaks data. Counts,
sizes, dates, versions, revisions, hashes, UUIDs and addresses pass.

Rules:

* ``currency_amount``: a number next to a currency symbol or an ISO 4217 code,
  either side (``£12``, ``12.50 EUR``, ``USD 1,200``).
* ``decimal_amount``: a number with thousands grouping and exactly two
  decimals, no currency needed (``12,345.67``, ``12.345,67``, ``12 345,67``,
  ``1'234.56``). The decimal separator must differ from the grouping one.
  Grouped counts without decimals (``13 143``), plain decimals (``12.34``),
  versions, dates, addresses, SHAs and UUIDs pass.
* ``iban``: two letters, two check digits and 11-30 alphanumerics, optionally
  grouped by spaces, passing the ISO 13616 mod-97 check.
* ``bic``: an 8 or 11 character BIC with a valid country code, refused when it
  carries a digit in its location/branch part or is labelled BIC/SWIFT.
* ``card_number``: 13-19 digits, optionally grouped by spaces or hyphens,
  passing the Luhn check.
* ``sort_code``: ``NN-NN-NN``, or six digits labelled as a sort code.
* ``account_number``: six to ten digits labelled as an account number.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterator
from urllib.parse import parse_qsl

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.agent_auth import authenticate

log = logging.getLogger(__name__)

GUARD_FINANCIAL_IDENTIFIERS = "FINANCIAL_IDENTIFIERS"

_SYMBOLS = "£€$¥₹₩₣₤₺₽₪฿₫₦₱"
_ISO_CODES = (
    "AED ARS AUD BGN BRL CAD CHF CLP CNY COP CZK DKK EUR GBP HKD HRK HUF IDR ILS INR "
    "ISK JPY KRW MAD MXN MYR NOK NZD PHP PLN RON RUB SAR SEK SGD THB TRY TWD UAH USD ZAR"
).split()
_ISO = "|".join(_ISO_CODES)
# 1,234.56 / 1.234,56 / 1 234 / 12.5 / 12 ; optional k/m/bn multiplier
_NUM = r"(?:\d{1,3}(?:[,.  ' ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)(?:\s?(?:k|K|m|M|bn))?"

_CURRENCY = re.compile(
    rf"[{_SYMBOLS}]\s?-?{_NUM}"
    rf"|(?<![\w.]){_NUM}\s?[{_SYMBOLS}]"
    rf"|\b(?:{_ISO})\s?-?{_NUM}(?![\w])"
    rf"|(?<![\w.]){_NUM}\s?(?:{_ISO})\b"
)
# Grouping by comma (decimal point), by dot (decimal comma), or by space,
# no-break space, narrow no-break space or apostrophe (either decimal mark);
# exactly two decimals, not followed by another digit or a further group.
_DECIMAL_AMOUNT = re.compile(
    r"(?<![\w.,'\u00a0\u202f])\d{1,3}"
    r"(?:(?:,\d{3})+\.\d{2}|(?:\.\d{3})+,\d{2}|(?:[ \u00a0\u202f']\d{3})+[.,]\d{2})"
    r"(?![\w]|[.,]\d)"
)
_IBAN_CANDIDATE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,34}")
_BIC = re.compile(r"\b[A-Z]{4}([A-Z]{2})([A-Z0-9]{2})([A-Z0-9]{3})?\b")
_BIC_LABEL = re.compile(r"(?i)\b(?:bic|swift)\b[^A-Za-z0-9]{0,6}$")
_CARD = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")
_SORT_CODE = re.compile(r"(?<![\w-])\d{2}-\d{2}-\d{2}(?![\w-])")
_SORT_CODE_LABELLED = re.compile(r"(?i)\bsort[\s-]?code\b\W{0,5}\d{6}\b")
_ACCOUNT_LABELLED = re.compile(
    r"(?i)\b(?:account|acct|a/c)(?:\s*(?:no\.?|number|num|#))?\s*[:#]?\s*\d{6,10}\b"
)

_ISO_3166 = set(
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ "
    "BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM "
    "DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS "
    "GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN "
    "KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ "
    "MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM "
    "PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV "
    "SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI "
    "VN VU WF WS XK YE YT ZA ZM ZW".split()
)


def _iban_valid(compact: str) -> bool:
    if not 15 <= len(compact) <= 34 or compact[:2] not in _ISO_3166:
        return False
    rearranged = compact[4:] + compact[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1


def _has_iban(text: str) -> bool:
    for match in _IBAN_CANDIDATE.finditer(text):
        compact = match.group(0).replace(" ", "")
        # The candidate may run into a following upper-case word: try every length.
        for end in range(min(len(compact), 34), 14, -1):
            if _iban_valid(compact[:end]):
                return True
    return False


def _has_bic(text: str) -> bool:
    for match in _BIC.finditer(text):
        country, location, branch = match.group(1), match.group(2), match.group(3) or ""
        if country not in _ISO_3166:
            continue
        if any(ch.isdigit() for ch in location + branch):
            return True
        if _BIC_LABEL.search(text[max(0, match.start() - 16):match.start()]):
            return True
    return False


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, ch in enumerate(reversed(digits)):
        value = int(ch)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _has_card(text: str) -> bool:
    for match in _CARD.finditer(text):
        digits = re.sub(r"[ -]", "", match.group(0))
        if 13 <= len(digits) <= 19 and _luhn_valid(digits):
            return True
    return False


def financial_rule(text: str) -> str | None:
    """Return the first rule that ``text`` breaks, or None. Never returns the text."""
    if not text:
        return None
    if _CURRENCY.search(text):
        return "currency_amount"
    if _DECIMAL_AMOUNT.search(text):
        return "decimal_amount"
    if _has_iban(text):
        return "iban"
    if _has_card(text):
        return "card_number"
    if _SORT_CODE.search(text) or _SORT_CODE_LABELLED.search(text):
        return "sort_code"
    if _ACCOUNT_LABELLED.search(text):
        return "account_number"
    if _has_bic(text):
        return "bic"
    return None


_GUARDS = {GUARD_FINANCIAL_IDENTIFIERS: financial_rule}


def _strings(value: Any, pointer: str = "") -> Iterator[tuple[str | None, str]]:
    """Yield (json_pointer or None when the string is an object key, string)."""
    if isinstance(value, str):
        yield pointer, value
    elif isinstance(value, dict):
        for key, item in value.items():
            key = str(key)
            yield None, key
            escaped = key.replace("~", "~0").replace("/", "~1")
            yield from _strings(item, f"{pointer}/{escaped}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, f"{pointer}/{index}")


def scan_payload(guard: str, body: bytes, query_string: str = "") -> tuple[str, str | None] | None:
    """Return (rule, field pointer) for the first guarded match, or None."""
    rule_for = _GUARDS[guard]
    for _name, value in parse_qsl(query_string, keep_blank_values=True):
        rule = rule_for(value)
        if rule:
            return rule, None
    if not body:
        return None
    text = body.decode("utf-8", errors="replace")
    try:
        document = json.loads(text)
    except ValueError:
        rule = rule_for(text)
        return (rule, None) if rule else None
    for pointer, value in _strings(document):
        rule = rule_for(value)
        if rule:
            return rule, pointer
    return None


async def enforce_content_guard(request: Request) -> None:
    """App-wide dependency: refuse guarded principals' writes that match their guard.

    Authentication errors are left to the route's own dependency, so callers
    keep DocPlane's precise auth error codes.
    """
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return
    authorization = request.headers.get("authorization")
    if not authorization:
        return
    try:
        principal = await run_in_threadpool(authenticate, authorization)
    except HTTPException:
        return
    scope = principal.write_scope
    if scope is None or not scope.content_guard:
        return
    found = scan_payload(scope.content_guard, await request.body(), request.url.query)
    if found is None:
        return
    rule, pointer = found
    log.warning(
        "event=content_guard_refused principal_id=%s guard=%s rule=%s method=%s route=%s",
        principal.principal_id, scope.content_guard, rule, request.method, request.url.path,
    )
    detail = {
        "code": "CONTENT_GUARD_REFUSED",
        "guard": scope.content_guard,
        "rule": rule,
        "message": "This principal's content guard refused the write. Rewrite the text without the named kind of value and retry; the refused text was not stored.",
    }
    if pointer is not None:
        detail["field"] = pointer
    raise HTTPException(status_code=422, detail=detail)
