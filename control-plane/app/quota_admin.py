"""Quota form conversion; limits are stored in bytes, enforced in KiB."""
import re
from decimal import Decimal


MAX_QUOTA_BYTES = 1000000 * 1024 ** 3


def parse_quota_limits(soft, hard, unit):
    if unit not in ('MiB', 'GiB'):
        raise ValueError('Invalid quota unit')
    multiplier = 1024 ** (2 if unit == 'MiB' else 3)

    def parse(raw):
        if not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,20})?', raw):
            raise ValueError('Enter a non-negative quota number')
        # Integer arithmetic avoids rounding a fractional KiB into a valid limit.
        whole, _, fraction = raw.partition('.')
        denominator = 10 ** len(fraction)
        numerator = (int(whole) * denominator + int(fraction or '0')) * multiplier
        value, remainder = divmod(numerator, denominator)
        if remainder or value % 1024:
            raise ValueError('Quota must be a whole number of KiB')
        if value > MAX_QUOTA_BYTES:
            raise ValueError('Quota too large')
        return value or None

    soft_bytes, hard_bytes = parse(soft), parse(hard)
    if soft_bytes is not None and hard_bytes is not None and soft_bytes > hard_bytes:
        raise ValueError('Soft quota exceeds hard quota')
    return soft_bytes, hard_bytes


def quota_form_values(soft, hard):
    unit = 'GiB' if all(not value or value % (1024 ** 3) == 0 for value in (soft, hard)) else 'MiB'
    multiplier = 1024 ** (3 if unit == 'GiB' else 2)
    return (format(Decimal(soft or 0) / multiplier, 'f'),
            format(Decimal(hard or 0) / multiplier, 'f'), unit)


def quota_matches(desired, effective):
    # The helper rounds legacy byte limits up to KiB, and uses 0 for unlimited.
    return effective is not None and ((int(desired or 0) + 1023) // 1024) * 1024 == effective
