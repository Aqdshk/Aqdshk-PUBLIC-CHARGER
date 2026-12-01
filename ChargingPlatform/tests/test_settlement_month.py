"""A roaming settlement dates a session by when the charge ended.

Clause 4.8 of the Voltality eRoaming Agreement:

    "a charging transaction shall be deemed to belong to the calendar month
    upon which it ends. For example, a charging transaction that begins on
    28th February 1900H but ends on 1st March 0100H shall be considered to
    belong to the calendar month of March, not February."

The report dated by start time, so a charge plugged in at 23:50 on the last
of the month appeared in our invoice for that month and in the partner's
records for the next one. Neither side would have been able to agree the
total, and the month after that it would have gone the other way.

The fixture is the agreement's own example, moved to the month ends we
actually bill. A tenant's report is internal, has no such clause, and keeps
the start time, because changing it would silently restate past months.
"""
import unittest
from datetime import datetime
from decimal import Decimal

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
from database import (  # noqa: E402
    Base,
    Charger,
    ChargingSession,
    OcpiPartner,
    SessionLocal,
    User,
    engine,
)
from security import create_tokens  # noqa: E402

NOV = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
DEC = {"start_date": "2026-12-01", "end_date": "2026-12-31"}


class SettlementMonthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        admin = User(email="month@example.com", password_hash="not-a-real-hash",
                     is_admin=True, is_active=True)
        db.add(admin)
        partner = OcpiPartner(
            country_code="SG", party_id="MTH", role="EMSP",
            business_name="Month Boundary Pte Ltd",
            versions_url="https://api3.example.com/ocpi/emsp/versions",
            token="t",
        )
        charger = Charger(
            charge_point_id="MONTH-CP", tenant="month-test",
            tariff_per_kwh=Decimal("1.0000"),
        )
        db.add_all([partner, charger])
        db.commit()
        for o in (admin, partner, charger):
            db.refresh(o)

        def session(txn, start, stop, unplugged, kwh):
            return ChargingSession(
                charger_id=charger.id, transaction_id=txn, connector_id=1,
                ocpi_partner_id=partner.id,
                start_time=start, stop_time=stop, unplugged_at=unplugged,
                energy_consumed=kwh, status="completed",
                idle_minutes=0, idle_fee_amount=Decimal("0.00"),
                tenant_at_start="month-test",
                tariff_per_kwh_at_start=Decimal("1.0000"),
            )

        db.add_all([
            # Plugged in on the last night of November, unplugged in December.
            # Belongs to December.
            session(992001,
                    datetime(2026, 11, 30, 23, 50, 0),
                    datetime(2026, 12, 1, 0, 25, 0),
                    datetime(2026, 12, 1, 0, 30, 0), 8.0),
            # Wholly inside November.
            session(992002,
                    datetime(2026, 11, 15, 10, 0, 0),
                    datetime(2026, 11, 15, 10, 40, 0),
                    datetime(2026, 11, 15, 10, 45, 0), 5.0),
        ])
        db.commit()
        cls.headers = {
            "Authorization": "Bearer " + create_tokens(admin)["access_token"]
        }
        db.close()
        cls.client = TestClient(api.app)

    def _ids(self, **params):
        r = self.client.get("/api/invoice/export",
                            params={"format": "json", **params},
                            headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        j = r.json()
        return {s["session_id"] for s in j["sessions"]}, j

    def test_a_charge_across_midnight_belongs_to_the_month_it_ended(self):
        ids, j = self._ids(party_id="MTH", **DEC)
        self.assertIn("992001", ids,
                      "the charge ended on 1 December and is missing from "
                      "December")
        self.assertEqual(j["totals"]["total"], 8.0)

    def test_and_is_not_also_in_the_month_it_started(self):
        ids, j = self._ids(party_id="MTH", **NOV)
        self.assertNotIn("992001", ids,
                         "the charge ended in December but still appears in "
                         "November, so both months count it")
        self.assertEqual(ids, {"992002"})
        self.assertEqual(j["totals"]["total"], 5.0)

    def test_the_settlement_says_which_clock_it_used(self):
        _ids, j = self._ids(party_id="MTH", **NOV)
        self.assertEqual(j["meta"]["dating_basis"], "End of charge")

    def test_a_tenant_report_keeps_the_start_time(self):
        ids, j = self._ids(tenant="month-test", **NOV)
        self.assertIn("992001", ids,
                      "an internal report was silently moved onto the "
                      "contract's basis")
        self.assertEqual(j["meta"]["dating_basis"], "Start of charge")

    def test_a_session_still_charging_cannot_fall_out_of_every_month(self):
        """No stop and no unplug: the coalesce falls back to the start time
        rather than NULL, which would drop the row from every period."""
        db = SessionLocal()
        charger = db.query(Charger).filter(
            Charger.charge_point_id == "MONTH-CP").first()
        partner = db.query(OcpiPartner).filter(
            OcpiPartner.party_id == "MTH").first()
        db.add(ChargingSession(
            charger_id=charger.id, transaction_id=992003, connector_id=1,
            ocpi_partner_id=partner.id,
            start_time=datetime(2026, 11, 20, 8, 0, 0),
            stop_time=None, unplugged_at=None,
            energy_consumed=3.0, status="active",
            idle_minutes=0, idle_fee_amount=Decimal("0.00"),
            tenant_at_start="month-test",
            tariff_per_kwh_at_start=Decimal("1.0000"),
        ))
        db.commit()
        db.close()
        # It is excluded from the settlement because its CDR is not settled,
        # not because the date filter lost it. The tenant report, which has
        # no settled filter, must still find it.
        ids, _j = self._ids(tenant="month-test", **NOV)
        self.assertIn("992003", ids)


if __name__ == "__main__":
    unittest.main()
