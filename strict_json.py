"""Decode JSON without silently rounding decimal inputs."""

import json
import math
from decimal import Decimal, InvalidOperation


def _checked_float(literal):
    number = float(literal)
    if not math.isfinite(number):
        raise ValueError("JSON 숫자는 유한해야 합니다.")
    try:
        unchanged = Decimal(literal) == Decimal(repr(number))
    except InvalidOperation as exc:
        raise ValueError("JSON 숫자의 정밀도를 유지할 수 없습니다.") from exc
    if not unchanged:
        raise ValueError("JSON 숫자의 정밀도를 유지할 수 없습니다.")
    return number


def loads(text):
    return json.loads(text, parse_float=_checked_float, parse_constant=_checked_float)
