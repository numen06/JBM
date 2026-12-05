"""A repeatable check of the recovery workflow using a closed sample window."""


def main() -> dict:
    source = ((0, 100), (5, 100), (10, 107), (15, 110))
    expected = {point[0]: point[1] - previous[1] for previous, point in zip(source, source[1:])}
    delta = {5: 0}
    five_minute = {5: 0}

    def fill_missing(target, rows):
        missing = rows.keys() - target.keys()
        target.update({key: rows[key] for key in missing})
        if target != rows:
            raise RuntimeError("历史补算回读不一致")
        return len(missing)

    restored = fill_missing(delta, expected)
    windows = fill_missing(five_minute, delta)
    retry_writes = fill_missing(delta, expected) + fill_missing(five_minute, delta)
    return {
        "source": "fixture", "sourcePoints": len(source), "restoredDelta": restored,
        "restoredFiveMinute": windows, "remaining": len(expected.keys() - five_minute.keys()),
        "retryWrites": retry_writes, "totalUsage": sum(five_minute.values()),
    }
