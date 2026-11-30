"""Financial expressions using standard periodic and dated cash flows."""

import math

import pandas as pd


def _number(value):
    return float(value) if math.isfinite(value) else None


def finance_fv(rate, periods, payment, present=0, when=0):
    import numpy_financial as finance

    return _number(finance.fv(rate, periods, payment, present, when))


def finance_pv(rate, periods, payment, future=0, when=0):
    import numpy_financial as finance

    return _number(finance.pv(rate, periods, payment, future, when))


def finance_nper(rate, payment, present, future=0, when=0):
    import numpy_financial as finance

    return _number(finance.nper(rate, payment, present, future, when))


def finance_rate(periods, payment, present, future=0, when=0, guess=0.1):
    import numpy_financial as finance

    rate = _number(finance.rate(periods, payment, present, future, when, guess))
    return round(rate, 6) if rate is not None else None


def finance_irr(*values):
    import numpy_financial as finance

    return _number(finance.irr(values))


def finance_npv(rate, *values):
    if pd.isna(rate) or rate <= -1 or any(pd.isna(value) for value in values):
        return None
    return math.fsum(float(value) / (1 + rate) ** index for index, value in enumerate(values, 1))


def _dated_cashflows(pairs):
    if len(pairs) < 4 or len(pairs) % 2 or any(pd.isna(value) for value in pairs):
        return []
    dated = [(float(value), pd.Timestamp(day).date()) for value, day in zip(pairs[::2], pairs[1::2])]
    origin = dated[0][1]
    return [(value, (day - origin).days / 365) for value, day in dated]


def finance_xnpv(rate, *pairs):
    flows = _dated_cashflows(pairs)
    if pd.isna(rate) or rate <= -1 or not flows:
        return None
    return math.fsum(value / (1 + rate) ** years for value, years in flows)


def finance_xirr(*pairs):
    """Solve dated NPV in log-rate space so the rate stays greater than -1."""
    flows = _dated_cashflows(pairs)
    if not flows or not min(value for value, _ in flows) < 0 < max(value for value, _ in flows):
        return None
    log_rate = math.log1p(0.1)
    for _ in range(100):
        try:
            discounted = [(value * math.exp(-years * log_rate), years) for value, years in flows]
            residual = math.fsum(value for value, _ in discounted)
            slope = math.fsum(-value * years for value, years in discounted)
        except (OverflowError, ValueError):
            return None
        if abs(residual) <= 1e-14 * max(1.0, math.fsum(abs(value) for value, _ in discounted)):
            return _number(math.expm1(log_rate)) if log_rate < 709 else None
        if not slope:
            return None
        log_rate -= residual / slope
    return None


FINANCE_FUNCTIONS = {
    "FINANCEFV": finance_fv, "FINANCEPV": finance_pv, "FINANCENPER": finance_nper,
    "FINANCERATE": finance_rate, "FINANCEIRR": finance_irr, "FINANCENPV": finance_npv,
    "FINANCEXNPV": finance_xnpv, "FINANCEXIRR": finance_xirr,
}
