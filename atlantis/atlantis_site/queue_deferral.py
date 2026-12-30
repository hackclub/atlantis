"""Bounded queue deferrals, independent of the underlying queue data."""

DEFER_PLACES = 10


def defer_rows(rows, deferrals):
    """Move a ship behind its recorded followers, never beyond its priority band.

    rows are (ship_id, *priority_band) tuples in current order. Each deferral
    is (ship_id, follower_ids), oldest first. Only the original followers
    count; new arrivals cannot extend a deferral. This also works when some
    followers have since been reviewed or the ship's priority has changed.
    """
    rows = list(rows)
    for ship_id, followers in deferrals:
        position = next((i for i, row in enumerate(rows) if row[0] == ship_id), None)
        if position is None:
            continue
        row = rows[position]
        followers = set(followers)
        behind = [
            i for i in range(position + 1, len(rows))
            if rows[i][0] in followers and rows[i][1:] == row[1:]
        ]
        if behind:
            rows.pop(position)
            rows.insert(behind[-1], row)
    return rows


def next_followers(rows, ship_id):
    """At most the next ten ships with the same priority, not a moving offset."""
    for position, row in enumerate(rows):
        if row[0] == ship_id:
            return [
                following[0] for following in rows[position + 1:]
                if following[1:] == row[1:]
            ][:DEFER_PLACES]
    return []
