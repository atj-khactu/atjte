"""Sending one MT5 hedge as orders the broker takes — pure, shared by the
event hedger and the parity hedge.

SPLITTING. A symbol's ``volume_max`` caps one order; a hedge above it is
refused whole (retcode 10014, "Invalid volume"), and the engine used to
resend it unchanged until someone noticed. :func:`send_split` sends it as
orders of at most ``volume_max`` lots, one after another, and reports what
FILLED: a refusal half-way stops the sequence, and the caller books exactly
the filled lots — never the requested ones — so the hedge book stays true
and the rest is left for the reconciler, which reads both legs.

A hedge worth more than :data:`MAX_SPLIT_ORDERS` maximum-size orders is
refused before anything is sent: no fill of this engine is that large, so a
hedge that size is a sizing error (an inherited book the bot cannot see, a
wrong contract size), and splitting would have made it go through.

PERMANENT REFUSALS. Some retcodes say the REQUEST is wrong — resending it
unchanged gets the same answer (:data:`PERMANENT_RETCODES`).
:func:`permanent_retcode` reads one from the error text the MT5 client
raises (``order rejected: retcode=10014 'Invalid volume'``), through the
gateway's reply as well. The MetaTrader5 package's own refusal of an
ARGUMENT (``order_send`` returns None, ``last_error`` (-2, 'Invalid
"comment" argument')) never reaches the broker and is permanent too
(:data:`ARGUMENT_REFUSED`): it used to be raised as a lost connection, so
nothing held or escalated it (2026-11-04, a member's hedge unsent for 2 h).

CONFIRMED REJECTS. :func:`confirmed_reject` says whether an error is the
broker's own NO — the order did not execute, for certain — as opposed to an
outcome nobody knows (a timeout, a lost connection). The engine does not
count the reconciler's repair of a confirmed reject toward its halt.

THE COMMENT. :func:`mt5_comment` is what every MT5 order's comment goes
out as: printable ASCII, at most :data:`MT5_COMMENT_MAX` characters. The
comment is cosmetic (the magic is the book), so it must never stop an
order: the MT5 client resends a refused one without it."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

#: a hedge that needs more maximum-size orders than this is refused unsent
MAX_SPLIT_ORDERS = 20

#: the longest MT5 order comment sent. MT5 documents 31, but a terminal
#: refused 31 characters on 2026-11-04 ("longer than 30"), and some brokers
#: take fewer: 25 leaves room. Longer is cut, never sent.
MT5_COMMENT_MAX = 25

#: the "retcode" a refusal by the MetaTrader5 package itself carries (its
#: ``last_error`` code -2, RES_E_INVALID_PARAMS): an argument it will not send
ARGUMENT_REFUSED = -2

#: retcodes that refuse the request itself: the same order gets the same answer
PERMANENT_RETCODES = {
    ARGUMENT_REFUSED: "invalid argument",
    10013: "invalid request",
    10014: "invalid volume",
    10016: "invalid stops",
    10017: "trading disabled",
    10022: "invalid expiration",
    10030: "unsupported filling mode",
    10035: "invalid order type",
    10038: "invalid close volume",
    10040: "positions limit reached",
    10042: "only long positions allowed",
    10043: "only short positions allowed",
    10044: "only closing allowed",
    10046: "hedging prohibited",
}

_RETCODE = re.compile(r"retcode\D{0,3}(\d{5})")
#: the MetaTrader5 package's own refusal: ``Invalid "comment" argument``
_ARGUMENT = re.compile(r"invalid\s+\W?\w+\W?\s+argument", re.I)

#: an IBKR hedge's refusal (``ib_code=203 …``, the IBKR gateway's hedge
#: side): the codes that refuse the request itself. Not 201 ("Order
#: rejected - reason: …"): its reasons include margin, which moves
IB_PERMANENT_CODES = {
    200: "no security definition",
    203: "the security is not allowed for this account",
    321: "the order failed validation",
}

_IB_CODE = re.compile(r"ib_code=(\d{2,5})")

#: retcodes that say the order did NOT execute. A list of what is certain:
#: a code not in it is an unknown outcome — 10008 (placed), 10010 (PARTLY
#: filled, which the MT5 client also raises as "order rejected"), 10011
#: (processing error), 10012 (timed out), 10031 (no connection) among them
REJECTED_RETCODES = frozenset(PERMANENT_RETCODES) | {
    10004,      # requote
    10006,      # request rejected
    10015,      # invalid price
    10018,      # market closed
    10019,      # not enough money
    10020,      # prices changed
    10021,      # no quotes to process the request
    10024,      # too many requests
    10026,      # autotrading disabled by the server
    10027,      # autotrading disabled by the terminal
    10033,      # pending orders limit reached
    10034,      # volume limit for the symbol reached
}
#: IBKR: the permanent codes, and 201 "Order rejected - reason: …"
IB_REJECTED_CODES = frozenset(IB_PERMANENT_CODES) | {201}

#: the other hedge gateways' refusal (``cTrader refused the hedge: …``)
_REFUSED_HEDGE = re.compile(r"\b(?:refused|rejected) the hedge\b", re.I)


def retcode_of(err: Any) -> Optional[int]:
    """The MT5 retcode an error's text carries, else None."""
    m = _RETCODE.search(str(err or ""))
    return int(m.group(1)) if m else None


def permanent_retcode(err: Any) -> Optional[int]:
    """The retcode when it is one an unchanged resend cannot fix, else None."""
    rc = retcode_of(err)
    if rc in PERMANENT_RETCODES:
        return rc
    if _ARGUMENT.search(str(err or "")):
        return ARGUMENT_REFUSED
    m = _IB_CODE.search(str(err or ""))
    return int(m.group(1)) if m and int(m.group(1)) in IB_PERMANENT_CODES else None


def confirmed_reject(err: Any) -> bool:
    """True when ``err`` is the broker's own refusal, so the order certainly
    did not execute. False for everything else: a timeout or a lost
    connection (the order may have filled), a short fill, an unknown code."""
    if err is None or isinstance(err, (TimeoutError, ConnectionError)):
        return False
    text = str(err)
    rc = retcode_of(text)
    if rc is not None:
        return rc in REJECTED_RETCODES
    m = _IB_CODE.search(text)
    if m:
        return int(m.group(1)) in IB_REJECTED_CODES
    return bool(_ARGUMENT.search(text) or _REFUSED_HEDGE.search(text))


def mt5_comment(text: Any) -> str:
    """``text`` as an MT5 order comment: printable ASCII only (a character
    outside it is dropped), at most :data:`MT5_COMMENT_MAX` characters, ends
    trimmed. None / "" = no comment."""
    s = "".join(c for c in str(text or "") if 32 <= ord(c) < 127)
    return s.strip()[:MT5_COMMENT_MAX].strip()


def comment_refused(err: Any) -> bool:
    """The MetaTrader5 package refused the order's COMMENT argument."""
    return bool(re.search(r"invalid\s+\W?comment\W?\s+argument", str(err or ""), re.I))


class HedgeTooLarge(ValueError):
    """A hedge needing more than MAX_SPLIT_ORDERS orders: refused unsent."""


def _step(value: float, step: float) -> float:
    if step <= 0:
        return round(value, 8)
    return round(math.floor(value / step + 1e-9) * step, 8)


def valid_round_fraction(fraction: Any) -> float:
    """``HEDGE_ROUND_FRACTION`` as a float in (0.5, 1.0], else ValueError.
    At 0.5 or under, a gap sitting on the boundary would hedge a lot one
    way and straight back the other way: an FX re-size or a tiny fill
    flips it (:func:`hedge_lots`)."""
    try:
        f = float(1.0 if fraction is None else fraction)
    except (TypeError, ValueError):
        raise ValueError(f"HEDGE_ROUND_FRACTION must be a number, not {fraction!r}") from None
    if not 0.5 < f <= 1.0:
        raise ValueError(f"HEDGE_ROUND_FRACTION {f:g} is out of range: it must be above 0.5 "
                         f"and at most 1.0 (0.5 or under trades a lot back and forth on a "
                         f"gap sitting at half a lot)")
    return f


def hedge_lots(gap_lots: float, volume_step: float, volume_min: float,
               fraction: float = 1.0) -> float:
    """The lots to send for an unsigned gap of ``gap_lots``: whole
    ``volume_step``s, plus one more step when what is left is at least
    ``fraction`` of a step; under ``volume_min``, the minimum when the gap
    is at least ``fraction`` of it, else 0 (carried).

    ``fraction`` 1.0 rounds DOWN (the leftover is up to a whole step or
    minimum lot). 0.75 rounds up from three quarters: the leftover is at
    most 0.75 of a step either way, and a hedge reverses only once the gap
    has moved 2 x 0.75 - 1 = 0.5 step back (the slack that stops a gap at
    the boundary trading a lot back and forth; :func:`valid_round_fraction`
    refuses 0.5 and under). The rule reads only the gap, so the event
    hedger and the parity hedge size alike."""
    gap = float(gap_lots)       # not rounded: at 1.0 this is round_to_step exactly
    if gap <= 0:
        return 0.0
    vmin = float(volume_min or 0.0)
    if vmin > 0 and gap < vmin - 1e-9:
        return round(vmin, 8) if fraction < 1.0 and gap >= fraction * vmin - 1e-9 else 0.0
    step = float(volume_step or 0.0)
    if step <= 0:
        return gap
    n = math.floor(gap / step + 1e-9)
    if fraction < 1.0 and gap - n * step >= fraction * step - 1e-9:
        n += 1
    return round(n * step, 8)


def split_lots(lots: float, volume_max: float, volume_step: float,
               volume_min: float = 0.0) -> list[float]:
    """``lots`` as order sizes of at most ``volume_max`` (0 / None = no cap),
    each a multiple of ``volume_step``. A remainder under ``volume_min``
    borrows from the order before it, so every order is one the broker
    takes. Raises :class:`HedgeTooLarge` past :data:`MAX_SPLIT_ORDERS`."""
    lots = round(float(lots), 8)
    vmax = _step(float(volume_max or 0.0), volume_step)
    if lots <= 0:
        return []
    if vmax <= 0 or lots <= vmax + 1e-9:
        return [lots]
    n_full = int(math.floor(lots / vmax + 1e-9))
    rem = _step(lots - n_full * vmax, volume_step)
    n = n_full + (1 if rem > 1e-9 else 0)
    if n > MAX_SPLIT_ORDERS:
        raise HedgeTooLarge(
            f"a hedge of {lots:g} lot needs {n} orders of at most {vmax:g} lot (the "
            f"symbol's volume_max); more than {MAX_SPLIT_ORDERS} is no fill of this "
            f"bot's -- a sizing error or a hedge book it cannot see. Refused unsent")
    chunks = [vmax] * n_full
    if rem > 1e-9:
        if rem < volume_min and chunks:
            short = round(volume_min - rem, 8)
            chunks[-1] = round(chunks[-1] - short, 8)
            rem = round(volume_min, 8)
        chunks.append(rem)
    return chunks


@dataclass
class SplitResult:
    """What a split hedge did: ``filled_lots`` is what MT5 took (the only
    figure to book); ``error`` the refusal that stopped it, if any."""
    requested_lots: float
    chunks: list[float]
    filled_lots: float = 0.0
    orders: list = field(default_factory=list)      # (lots filled, order) per order sent
    error: Optional[BaseException] = None

    @property
    def complete(self) -> bool:
        return self.error is None and abs(self.filled_lots - self.requested_lots) < 1e-9

    @property
    def partial(self) -> bool:
        return self.filled_lots > 1e-9 and not self.complete


def send_split(place: Callable[[Any, float], Any], side: Any, lots: float,
               volume_max: float, volume_step: float,
               volume_min: float = 0.0) -> SplitResult:
    """Send ``lots`` through ``place(side, chunk)`` as :func:`split_lots`
    sizes, in order. An order is counted at its reported fill (``filled``
    when the client reports one — 0 included —, else, when it reports none
    at all, the size sent, as a market order that returns is done); a
    refusal, or an order filled short (or not at all), ends the sequence
    with ``error`` set. :class:`HedgeTooLarge` is raised before any order."""
    chunks = split_lots(lots, volume_max, volume_step, volume_min)
    res = SplitResult(requested_lots=round(float(lots), 8), chunks=chunks)
    for chunk in chunks:
        try:
            o = place(side, chunk)
        except Exception as e:                              # noqa: BLE001
            res.error = e
            break
        # only a client that reports NO fill figure is taken at the size it
        # was sent; an explicit 0 is nothing filled (a cTrader market order
        # ended ORDER_CANCELLED came back filled=0.0 and was booked whole:
        # a phantom hedge, 2026-11-01, IC EURUSD)
        f = getattr(o, "filled", None)
        got = chunk if f is None else max(float(f), 0.0)
        got = min(got, chunk)
        res.filled_lots = round(res.filled_lots + got, 8)
        res.orders.append((got, o))
        if got < chunk - 1e-9:
            res.error = RuntimeError(f"order filled {got:g} of {chunk:g} lot")
            break
    return res
