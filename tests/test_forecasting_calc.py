r"""Unit tests for the Forecasting calculation engine (app/forecasting/calc.py), carried
over from the standalone Forecasting app; each test now builds its position in a
throwaway Postgres schema (tests/forecasting_pg.py) instead of in-memory sqlite.

These are the numbers the whole tool exists to get right, so they're tested
against an in-memory database rather than the live one — every test builds the
exact stock / sell-through / forecast position it wants to assert on.

Run: .\.venv\Scripts\python.exe -m pytest tests -q
"""
from datetime import date

import pytest

from app.forecasting import calc, db

from forecasting_pg import conn, fc_schema, needs_pg  # noqa: F401


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------

pytestmark = needs_pg      # `conn` = an empty forecasting schema in the local Postgres


@pytest.fixture(autouse=True)
def _cycle_row(conn):
    """Postgres enforces forecast -> cycle (sqlite's in-memory schema didn't), so give
    the a_cycle() dict below (id 1) a real row to point at."""
    conn.execute("INSERT INTO cycle (name, horizon_start) VALUES ('test', '2026-06')")


def add_product(conn, sku, brand="TESTBRAND", carton=10, cubic=0.01, buy=5.0, sell=20.0):
    conn.execute(
        "INSERT INTO product (sku, description, brand, carton_master, item_cubic, "
        "buy_price_usd, sell_price) VALUES (?,?,?,?,?,?,?)",
        (sku, f"{sku} description", brand, carton, cubic, buy, sell))


def add_stock(conn, sku, soh=0, committed=0, backordered=0, on_po=0):
    conn.execute(
        "INSERT INTO stock (sku, soh, committed, backordered, on_po) VALUES (?,?,?,?,?)",
        (sku, soh, committed, backordered, on_po))


def add_sellthru(conn, sku, customer, weeks, units, soh=0):
    """`weeks` ISO dates, each with the same weekly units."""
    for w in weeks:
        conn.execute(
            "INSERT INTO sellthru (sku, customer, week_ending, units, soh) VALUES (?,?,?,?,?)",
            (sku, customer, w, units, soh))


def a_cycle(grain="month", start=None, periods=13, cover=3):
    """A cycle dict shaped like a row from the cycle table."""
    return {
        "id": 1, "name": "test", "region": "Australia", "grain": grain,
        "horizon_start": start or ("2026-06" if grain == "month" else "2026-08-16"),
        "horizon_months": periods, "based_on_cycle_id": None,
        "container_cbm": 28.0, "lead_cover_months": cover,
    }


# --------------------------------------------------------------------------
# carton rounding
# --------------------------------------------------------------------------

class TestRoundCarton:
    def test_no_shortfall_buys_nothing(self):
        assert calc._round_carton(0, 240) == 0
        assert calc._round_carton(-50, 240) == 0

    def test_sub_carton_need_still_buys_one_carton(self):
        assert calc._round_carton(1, 240) == 240
        assert calc._round_carton(239, 240) == 240

    def test_small_overage_rounds_down(self):
        # the docstring's own example: 241.6 with a 240 carton -> 240, not 480
        assert calc._round_carton(241.6, 240) == 240

    def test_at_the_roundown_boundary_rounds_down(self):
        # exactly 20% over a full carton is still "small"
        assert calc._round_carton(288, 240) == 240        # 1.20 cartons

    def test_just_past_the_boundary_rounds_up(self):
        assert calc._round_carton(289, 240) == 480        # 1.204 cartons

    def test_no_carton_size_falls_back_to_whole_units(self):
        assert calc._round_carton(12.3, 0) == 13


# --------------------------------------------------------------------------
# lead demand over a fractional number of periods
# --------------------------------------------------------------------------

class TestLeadDemand:
    def test_whole_periods(self):
        assert calc._lead_demand([10, 20, 30, 40], 2) == 30

    def test_fractional_period_takes_a_slice_of_the_next(self):
        # 2.3 periods = p0 + p1 + 0.3*p2
        assert calc._lead_demand([10, 20, 30, 40], 2.3) == pytest.approx(39.0)

    def test_cover_beyond_the_horizon_is_clamped(self):
        assert calc._lead_demand([10, 20], 9) == 30

    def test_zero_cover_is_zero_demand(self):
        assert calc._lead_demand([10, 20], 0) == 0


# --------------------------------------------------------------------------
# period labelling
# --------------------------------------------------------------------------

class TestPeriods:
    def test_month_labels_roll_over_the_year(self):
        assert calc.month_labels("2026-11", 4) == ["Nov 2026", "Dec 2026", "Jan 2027", "Feb 2027"]

    def test_sunday_series_steps_by_seven_days(self):
        assert calc.sunday_series("2026-08-16", 3) == ["2026-08-16", "2026-08-23", "2026-08-30"]

    def test_sunday_series_crosses_the_year_boundary(self):
        assert calc.sunday_series("2026-12-27", 3) == ["2026-12-27", "2027-01-03", "2027-01-10"]

    def test_every_date_in_a_sunday_series_is_a_sunday(self):
        for d in calc.sunday_series("2026-08-16", 60):
            assert date.fromisoformat(d).weekday() == 6, d

    def test_is_sunday(self):
        assert calc.is_sunday("2026-08-16")          # Sunday
        assert not calc.is_sunday("2026-08-17")      # Monday

    def test_next_sunday_is_idempotent_on_a_sunday(self):
        assert calc.next_sunday(date(2026, 8, 16)) == "2026-08-16"

    def test_next_sunday_from_a_midweek_day(self):
        assert calc.next_sunday(date(2026, 8, 12)) == "2026-08-16"   # Wed -> Sun

    def test_monthly_labels_and_short_labels(self):
        labels, short = calc.period_labels(a_cycle("month", "2026-06"), 2)
        assert labels == ["Jun 2026", "Jul 2026"]
        assert short == ["Jun", "Jul"]

    def test_weekly_labels_and_short_labels(self):
        labels, short = calc.period_labels(a_cycle("week", "2026-08-16"), 2)
        assert labels == ["w/e 16 Aug", "w/e 23 Aug"]
        assert short == ["16 Aug", "23 Aug"]

    def test_a_weekly_short_label_is_not_recoverable_by_splitting(self):
        """Why short_labels is sent to the front end at all: the old trick of
        chopping a label at the first space produces 'w/e'."""
        labels, short = calc.period_labels(a_cycle("week", "2026-08-16"), 1)
        assert labels[0].split(" ")[0] == "w/e"
        assert short[0] == "16 Aug"

    def test_cycle_without_a_grain_key_defaults_to_month(self):
        c = a_cycle("month")
        del c["grain"]
        labels, _ = calc.period_labels(c, 1)
        assert labels == ["Jun 2026"]


# --------------------------------------------------------------------------
# lead time -> periods, per grain
# --------------------------------------------------------------------------

class TestCoverPeriods:
    def test_45_days_is_about_one_and_a_half_months(self):
        assert calc._cover_periods("B", {"B": 45}, 3, "month") == pytest.approx(1.478, abs=1e-3)

    def test_45_days_is_about_six_and_a_half_weeks(self):
        assert calc._cover_periods("B", {"B": 45}, 3, "week") == pytest.approx(6.428, abs=1e-3)

    def test_brand_without_a_lead_falls_back_to_the_cycle_default(self):
        assert calc._cover_periods("NOLEAD", {"B": 45}, 3, "week") == 3

    def test_grain_defaults_to_month(self):
        assert calc._cover_periods("B", {"B": 45}, 3) == pytest.approx(1.478, abs=1e-3)


# --------------------------------------------------------------------------
# the monthly grid still behaves (guards the refactor)
# --------------------------------------------------------------------------

class TestGrid:
    def test_available_includes_on_po(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100, committed=10, backordered=5, on_po=50)
        g = calc.compute_grid(conn, a_cycle("month"))
        assert g["rows"][0]["available"] == 135         # 100 - 10 - 5 + 50

    def test_requirement_is_available_less_lead_demand(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        for i in range(3):
            conn.execute("INSERT INTO forecast VALUES (1, 'A', 'JB HiFi', ?, 60)", (i,))
        g = calc.compute_grid(conn, a_cycle("month", cover=3))
        # 3 months of cover = 180 demand against 100 available
        assert g["rows"][0]["requirement"] == -80

    def test_the_same_position_buys_more_on_a_weekly_cycle(self, conn):
        """A 90-day lead is ~3 months but ~12.9 weeks, so a weekly cycle covers a
        longer stretch of its (shorter) periods."""
        add_product(conn, "A", carton=1)
        add_stock(conn, "A", soh=0)
        conn.execute("INSERT INTO brand_lead VALUES ('TESTBRAND', 90)")
        for i in range(13):
            conn.execute("INSERT INTO forecast VALUES (1, 'A', 'JB HiFi', ?, 10)", (i,))
        monthly = calc.compute_grid(conn, a_cycle("month", periods=13))["rows"][0]
        weekly = calc.compute_grid(conn, a_cycle("week", periods=13))["rows"][0]
        assert monthly["cover_months"] == pytest.approx(2.96, abs=0.01)
        assert weekly["cover_months"] == pytest.approx(12.86, abs=0.01)
        assert weekly["suggested_order"] > monthly["suggested_order"]


# --------------------------------------------------------------------------
# the weekly replenishment projection
# --------------------------------------------------------------------------

WEEKS8 = calc.sunday_series("2026-08-16", 8)


class TestProjection:
    def test_opening_excludes_on_po_which_arrives_as_inbound_instead(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100, committed=10, backordered=5, on_po=50)
        p = calc.projection(conn, a_cycle(), weeks=4, start="2026-08-16")
        r = p["rows"][0]
        assert r["opening"][0] == 85                    # 100 - 10 - 5, no on_po
        assert r["inbound"][0] == 50                    # lands immediately
        assert r["closing"][0] == 135                   # same net position as the grid

    def test_roll_forward_identity(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=500)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=20, soh=40)
        p = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")
        r = p["rows"][0]
        for w in range(8):
            assert r["closing"][w] == pytest.approx(
                r["opening"][w] - r["demand"][w] + r["inbound"][w], abs=0.05)
            if w + 1 < 8:
                assert r["opening"][w + 1] == pytest.approx(r["closing"][w], abs=0.05)

    def test_runrate_demand_is_the_mean_weekly_sellthrough(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=500)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=20)
        add_sellthru(conn, "A", "Amazon", WEEKS8, units=5)
        p = calc.projection(conn, a_cycle(), weeks=4, start="2026-08-16")
        assert p["rows"][0]["demand"] == [25.0] * 4     # summed across channels

    def test_stockout_and_order_by_week(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=40)
        conn.execute("INSERT INTO brand_lead VALUES ('TESTBRAND', 14)")   # 2 weeks
        p = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")
        r = p["rows"][0]
        # 100 units at 40/wk: closes 60, 20, -20 -> stockout in week 2
        assert r["stockout_week"] == 2
        assert r["lead_weeks"] == 2.0
        assert r["order_by_week"] == 0                  # 2 - ceil(2)
        assert r["order_status"] == "now"

    def test_a_long_lead_pushes_the_order_date_into_the_past(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=40)
        conn.execute("INSERT INTO brand_lead VALUES ('TESTBRAND', 90)")   # ~12.9 weeks
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert r["stockout_week"] == 2
        assert r["order_by_week"] == -11                 # 2 - ceil(12.86)
        assert r["order_status"] == "late"

    def test_no_stockout_means_no_order(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=10_000)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=5)
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert r["stockout_week"] is None
        assert r["order_status"] is None
        assert r["suggested_qty"] == 0

    def test_suggested_quantity_rounds_to_master_cartons(self, conn):
        add_product(conn, "A", carton=240)
        add_stock(conn, "A", soh=0)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=40)
        r = calc.projection(conn, a_cycle(), weeks=26, start="2026-08-16")["rows"][0]
        assert r["suggested_qty"] % 240 == 0
        assert r["suggested_qty"] > 0

    # ---- inbound ETAs ----

    def test_inbound_lands_in_the_week_containing_its_eta(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        # 2 Sep 2026 is a Wednesday; its week ends Sunday 6 Sep = index 3
        conn.execute("INSERT INTO inbound VALUES ('A', '2026-09-02', 600, 'PO1')")
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert r["inbound"][3] == 600
        assert sum(r["inbound"]) == 600

    def test_an_eta_on_a_sunday_lands_in_that_same_week(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        conn.execute("INSERT INTO inbound VALUES ('A', '2026-08-30', 600, 'PO1')")
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert r["inbound"][2] == 600                   # w/e 30 Aug is index 2

    def test_an_eta_before_the_horizon_lands_in_week_zero(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        conn.execute("INSERT INTO inbound VALUES ('A', '2026-01-05', 600, 'PO1')")
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert r["inbound"][0] == 600

    def test_an_eta_past_the_horizon_is_reported_not_silently_dropped(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        conn.execute("INSERT INTO inbound VALUES ('A', '2027-06-01', 999, 'PO1')")
        p = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")
        assert sum(p["rows"][0]["inbound"]) == 0
        assert p["late_inbound"] == 999

    def test_the_inbound_feed_replaces_on_po_rather_than_adding_to_it(self, conn):
        """The precedence rule: an ETA'd PO and the on_po lump are the same stock
        seen two ways, so counting both would inflate the position."""
        add_product(conn, "A")
        add_stock(conn, "A", soh=0, on_po=140)
        conn.execute("INSERT INTO inbound VALUES ('A', '2026-09-20', 140, 'PO-REAL')")
        r = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"][0]
        assert sum(r["inbound"]) == 140                 # not 280
        assert r["inbound"][0] == 0                     # and not landed immediately
        assert r["inbound"][5] == 140                   # w/e 20 Sep

    def test_on_po_is_still_used_when_the_feed_says_nothing_about_a_sku(self, conn):
        add_product(conn, "A")
        add_product(conn, "B")
        add_stock(conn, "A", soh=0, on_po=140)
        add_stock(conn, "B", soh=0, on_po=99)
        conn.execute("INSERT INTO inbound VALUES ('A', '2026-09-20', 140, 'PO-REAL')")
        rows = {r["sku"]: r for r in
                calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")["rows"]}
        assert rows["A"]["inbound"][0] == 0             # has ETAs, so no lump
        assert rows["B"]["inbound"][0] == 99            # no ETAs, lump lands now

    # ---- forecast-driven demand ----

    def test_forecast_demand_on_a_weekly_cycle_maps_week_for_week(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=1000)
        conn.execute("INSERT INTO forecast VALUES (1, 'A', 'JB HiFi', 0, 50)")
        conn.execute("INSERT INTO forecast VALUES (1, 'A', 'JB HiFi', 2, 70)")
        cyc = a_cycle("week", "2026-08-16", periods=8)
        r = calc.projection(conn, cyc, weeks=8, start="2026-08-16",
                            demand="forecast")["rows"][0]
        assert r["demand"][0] == 50
        assert r["demand"][1] == 0
        assert r["demand"][2] == 70

    def test_forecast_demand_on_a_monthly_cycle_spreads_across_its_weeks(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=1000)
        # 400 units in Sep 2026; the 8-week window from 16 Aug holds 4 Sep weeks
        conn.execute("INSERT INTO forecast VALUES (1, 'A', 'JB HiFi', 3, 400)")
        cyc = a_cycle("month", "2026-06", periods=13)
        r = calc.projection(conn, cyc, weeks=8, start="2026-08-16",
                            demand="forecast")["rows"][0]
        sep = [d for d, w in zip(r["demand"], calc.sunday_series("2026-08-16", 8))
               if w[:7] == "2026-09"]
        assert len(sep) == 4
        assert sep == [100.0] * 4
        assert sum(r["demand"]) == pytest.approx(400)

    def test_an_unknown_demand_source_falls_back_to_runrate(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=100)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=20)
        p = calc.projection(conn, a_cycle(), weeks=4, start="2026-08-16", demand="nonsense")
        assert p["demand_source"] == "runrate"
        assert p["rows"][0]["demand"] == [20.0] * 4

    # ---- shape / filtering ----

    def test_skus_with_no_stock_demand_or_inbound_are_omitted(self, conn):
        add_product(conn, "QUIET")
        add_stock(conn, "QUIET", soh=0)
        p = calc.projection(conn, a_cycle(), weeks=4, start="2026-08-16")
        assert p["rows"] == []

    def test_brand_filter(self, conn):
        add_product(conn, "A", brand="ALPHA")
        add_product(conn, "B", brand="BETA")
        add_stock(conn, "A", soh=10)
        add_stock(conn, "B", soh=10)
        p = calc.projection(conn, a_cycle(), weeks=4, start="2026-08-16", brand="ALPHA")
        assert [r["sku"] for r in p["rows"]] == ["A"]

    def test_rows_are_ordered_most_urgent_first(self, conn):
        add_product(conn, "SLOW")
        add_product(conn, "FAST")
        add_stock(conn, "SLOW", soh=1000)
        add_stock(conn, "FAST", soh=10)
        add_sellthru(conn, "SLOW", "JB HiFi", WEEKS8, units=20)
        add_sellthru(conn, "FAST", "JB HiFi", WEEKS8, units=20)
        p = calc.projection(conn, a_cycle(), weeks=8, start="2026-08-16")
        assert [r["sku"] for r in p["rows"]] == ["FAST", "SLOW"]

    def test_labels_are_weekly_whatever_the_cycle_grain(self, conn):
        add_product(conn, "A")
        add_stock(conn, "A", soh=10)
        for grain, start in (("month", "2026-06"), ("week", "2026-08-16")):
            p = calc.projection(conn, a_cycle(grain, start), weeks=2, start="2026-08-16")
            assert p["labels"] == ["w/e 16 Aug", "w/e 23 Aug"]
            assert p["short_labels"] == ["16 Aug", "23 Aug"]

    def test_the_cycles_buy_cover_is_converted_into_weeks(self, conn):
        """A 3-month cover on a monthly cycle is ~13 weeks; a 3-week cover on a
        weekly cycle stays 3. Both feed the order-by calculation in weeks."""
        add_product(conn, "A")
        add_stock(conn, "A", soh=0)
        add_sellthru(conn, "A", "JB HiFi", WEEKS8, units=10)
        monthly = calc.projection(conn, a_cycle("month", cover=3), weeks=8,
                                  start="2026-08-16")["rows"][0]
        weekly = calc.projection(conn, a_cycle("week", cover=3), weeks=8,
                                 start="2026-08-16")["rows"][0]
        assert monthly["lead_weeks"] == 13.0            # 3 * 30.44/7, rounded to 1dp
        assert weekly["lead_weeks"] == 3.0
