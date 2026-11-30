"""Shared policy for the fixed daily schedule frequencies we support."""

DAILY_COUNTS = {
    "daily": 1,
    "once daily": 1,
    "once a day": 1,
    "1/day": 1,
    "od": 1,
    "twice daily": 2,
    "twice a day": 2,
    "2/day": 2,
    "bd": 2,
    "bid": 2,
    "three times daily": 3,
    "three times a day": 3,
    "3/day": 3,
    "tds": 3,
    "tid": 3,
    "four times daily": 4,
    "four times a day": 4,
    "4/day": 4,
    "qid": 4,
}


def daily_dose_count(frequency: str, is_prn: bool = False) -> int | None:
    """Return the explicit fixed daily count; never infer from free text."""

    if is_prn:
        return None
    return DAILY_COUNTS.get(" ".join(frequency.lower().split()))
