"""A roaming settlement is billed net of the agreement's discount.

Appendix A of the Voltality eRoaming Agreement, signed 21 July 2026, gives
Voltality 5% of "the net revenue of each charging session ... including but
not limited to fees as calculated by energy consumed, time spent, parking
costs, idling fees ... and all taxes". The platform knew nothing about it,
so every settlement it produced was 5% too high.

Two things have to hold, and the second is the one that is easy to lose:

  * the amount payable is net of the discount, in every format; and
  * the gross is still shown, line by line, at the rates the partner's own
    CDRs carry. Netting the discount off the rates would produce an invoice
    whose lines no longer matched the partner's records, which is an
    argument rather than an invoice.

A tenant's own report is internal and discounts nothing.
"""
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
import invoice_export  # noqa: E402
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

PERIOD = {"start_date": "2026-11-01", "end_date": "2026-11-30"}


class SettlementDiscountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        admin = User(email="settlement@example.com",
                     password_hash="not-a-real-hash",
                     is_admin=True, is_active=True)
        db.add(admin)

        # Two parties for the same company, as the live platform has: a
        # production one that settles and a test one that does not.
        discounted = OcpiPartner(
            country_code="SG", party_id="DSC", role="EMSP",
            business_name="Discounted Partner Pte Ltd",
            versions_url="https://api.example.com/ocpi/emsp/versions",
            token="t", settlement_discount_pct=Decimal("5.00"),
        )
        plain = OcpiPartner(
            country_code="SG", party_id="PLN", role="EMSP",
            business_name="No Agreement Pte Ltd",
            versions_url="https://api2.example.com/ocpi/emsp/versions",
            token="t",
        )
        charger = Charger(
            charge_point_id="SETTLE-CP", tenant="settle-test",
            tariff_per_kwh=Decimal("1.0000"), idle_fee_enabled=True,
            idle_fee_per_min=Decimal("0.20"), idle_grace_minutes=5,
        )
        db.add_all([discounted, plain, charger])
        db.commit()
        for obj in (admin, discounted, plain, charger):
            db.refresh(obj)

        # Three sessions, deliberately producing totals whose 5% does not
        # divide cleanly, so per-session rounding is actually exercised.
        # 10.00 + 7.49 + 3.33 = 20.82 gross.
        plan = [
            (991001, 10.0, Decimal("0.00")),     # 10.00  -> 0.50
            (991002, 7.485, Decimal("0.00")),    #  7.49  -> 0.37
            (991003, 2.33, Decimal("1.00")),     #  3.33  -> 0.17
        ]
        base = datetime(2026, 11, 10, 9, 0, 0)
        for i, (txn, kwh, idle) in enumerate(plan):
            start = base + timedelta(hours=i)
            db.add(ChargingSession(
                charger_id=charger.id, transaction_id=txn, connector_id=1,
                ocpi_partner_id=discounted.id,
                start_time=start,
                stop_time=start + timedelta(minutes=30),
                unplugged_at=start + timedelta(minutes=35),
                energy_consumed=kwh, status="completed",
                idle_minutes=5 if idle else 0, idle_fee_amount=idle,
                tenant_at_start="settle-test",
                tariff_per_kwh_at_start=Decimal("1.0000"),
                idle_fee_enabled_at_start=True,
                idle_fee_per_min_at_start=Decimal("0.20"),
                idle_grace_minutes_at_start=5,
            ))
        # One on the partner with no agreement recorded.
        db.add(ChargingSession(
            charger_id=charger.id, transaction_id=991004, connector_id=1,
            ocpi_partner_id=plain.id,
            start_time=base, stop_time=base + timedelta(minutes=30),
            unplugged_at=base + timedelta(minutes=35),
            energy_consumed=10.0, status="completed",
            idle_minutes=0, idle_fee_amount=Decimal("0.00"),
            tenant_at_start="settle-test",
            tariff_per_kwh_at_start=Decimal("1.0000"),
        ))
        db.commit()
        cls.headers = {
            "Authorization": "Bearer " + create_tokens(admin)["access_token"]
        }
        db.close()
        cls.client = TestClient(api.app)

    def _json(self, **params):
        r = self.client.get("/api/invoice/export",
                            params={"format": "json", **PERIOD, **params},
                            headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_settlement_is_gross_less_five_percent(self):
        j = self._json(party_id="DSC")
        st = j["meta"]["settlement"]
        self.assertEqual(st["discount_pct"], 5.0)
        self.assertEqual(st["gross"], 20.82)
        # 0.50 + 0.37 + 0.17, each rounded on its own session, per the
        # clause. Rounding the month's 20.82 instead gives 1.04.
        self.assertEqual(st["discount"], 1.04)
        self.assertEqual(st["net"], 19.78)

    def test_the_lines_still_show_the_gross_the_partner_was_charged(self):
        j = self._json(party_id="DSC")
        self.assertEqual(j["totals"]["total"], 20.82)
        for row in j["sessions"]:
            self.assertEqual(row["rate_per_kwh"], 1.0)

    def test_a_partner_with_no_agreement_recorded_is_billed_in_full(self):
        j = self._json(party_id="PLN")
        self.assertIsNone(j["meta"]["settlement"])
        self.assertEqual(j["totals"]["total"], 10.0)

    def test_a_tenant_report_discounts_nothing(self):
        j = self._json(tenant="settle-test")
        self.assertIsNone(j["meta"]["settlement"])

    def test_payable_follows_the_settlement(self):
        """The figure in words on the PDF comes from this, so it has to be
        the net or the document contradicts itself."""
        self.assertEqual(
            invoice_export.payable({"settlement": {"net": 19.78}},
                                   {"total": 20.82}), 19.78)
        self.assertEqual(invoice_export.payable({}, {"total": 20.82}), 20.82)

    def test_pct_text_drops_a_pointless_decimal(self):
        self.assertEqual(invoice_export.pct_text(5.0), "5")
        self.assertEqual(invoice_export.pct_text(2.5), "2.5")
        self.assertEqual(invoice_export.pct_text(Decimal("12.25")), "12.25")

    def test_every_format_builds_and_the_csv_states_the_amount_payable(self):
        for fmt in ("csv", "xlsx", "pdf"):
            r = self.client.get("/api/invoice/export",
                                params={"format": fmt, "party_id": "DSC",
                                        **PERIOD},
                                headers=self.headers)
            self.assertEqual(r.status_code, 200, "%s: %s" % (fmt, r.text[:200]))
            self.assertTrue(len(r.content) > 500, fmt)
        csv_text = self.client.get(
            "/api/invoice/export",
            params={"format": "csv", "party_id": "DSC", **PERIOD},
            headers=self.headers).text
        self.assertIn("Less eRoaming discount 5% (Appendix A)", csv_text)
        self.assertIn("-1.04", csv_text)
        self.assertIn("TOTAL PAYABLE (MYR)", csv_text)
        self.assertIn("19.78", csv_text)


if __name__ == "__main__":
    unittest.main()
