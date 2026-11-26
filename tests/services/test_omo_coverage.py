from contextlib import closing

from sniper_office.services.omo_coverage import audit


def test_only_contiguous_observations_before_the_decision_count():
    import sqlite3
    from datetime import datetime, timezone

    at = 100000
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE coverage(mint,lo,hi);
            CREATE TABLE signals(mint,s_slot,first_decided_at,status,truncated);
            CREATE TABLE pool_swaps(mint,slot,block_time);
        """)
        db.executemany("INSERT INTO coverage VALUES (?,?,?)", [
            ("complete", 1, 5), ("complete", 6, 9),
            ("gap", 1, 4), ("gap", 6, 9),
            ("future", 1, 9),
        ])
        db.executemany("INSERT INTO signals VALUES (?,6,?,'read',0)",
                       [(mint, stamp) for mint in ("complete", "gap", "future")])
        db.executemany("INSERT INTO pool_swaps VALUES (?,?,?)", [
            ("complete", 1, at - 3600), ("complete", 9, at + 3600),
            ("gap", 1, at - 7200), ("gap", 8, at + 3600),
            ("future", 2, at + 20),
        ])
        result = audit(db)
        assert result["signals"] == 3
        assert result["one_hour"]["signals"] == 1
        assert result["one_hour"]["distinct_mints"] == 1
        assert result["twenty_four_hours"]["signals"] == 0
        assert result["observed_one_hour_forward"] == 2
