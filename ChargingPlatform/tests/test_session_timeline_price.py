"""The session timeline panel must price a session at its own frozen rate.

Written after session 639 on 30 November 2026. The charge started while
DC3001 was set to RM1.00/kWh, Touch 'n Go billed the driver RM1.00/kWh, and
the CDR we issued said RM1.00/kWh. Seven minutes after the car unplugged the
charger's tariff was put back to RM1.40, and from that moment the dashboard's
own session panel reported the charge at RM1.40 and RM10.48 instead of
RM1.00 and RM7.49.

Nothing had been mis-billed. The panel was reading `chargers.tariff_per_kwh`
live, while every billing path reads the rate frozen onto the session. That
is worse than a billing bug of the same size, because this panel is the
screen an operator opens to check whether the partner's invoice is right.

Each test below pins one of the four session-level figures: the energy rate,
the idle rate, the grace window, and whether idle is charged at all.
"""
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
import session_timeline as _tl  # noqa: E402
from database import (  # noqa: E402
    Base,
    Charger,
    ChargingSession,
    SessionLocal,
    User,
    engine,
)
from security import create_tokens  # noqa: E402


async def _no_logs(*_a, **_k):
    """The panel's log pane reads Loki, which no test should need."""
    return []


class SessionTimelinePriceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        _tl.fetch_log_lines = _no_logs

        db = SessionLocal()
        admin = User(
            email="timeline-price@example.com",
            password_hash="not-a-real-hash",
            is_admin=True,
            is_active=True,
        )
        db.add(admin)

        # The charger as it stands TODAY: the price was put up after the
        # session ran, and the grace window shortened with it.
        charger = Charger(
            charge_point_id="TL-PRICE-CP",
            # A tenant of its own. The suite shares one SQLite file, and
            # test_tenants counts the chargers in czero-tng.
            tenant="tl-price",
            tariff_per_kwh=Decimal("1.4000"),
            idle_fee_enabled=True,
            idle_fee_per_min=Decimal("0.50"),
            idle_grace_minutes=5,
        )
        db.add(charger)
        db.commit()
        db.refresh(admin)
        db.refresh(charger)

        start = datetime(2026, 11, 30, 15, 58, 5)
        sess = ChargingSession(
            charger_id=charger.id,
            transaction_id=990639,
            connector_id=1,
            start_time=start,
            stop_time=start + timedelta(minutes=24, seconds=50),
            unplugged_at=start + timedelta(minutes=35, seconds=58),
            energy_consumed=7.485,
            status="completed",
            stop_reason="Other",
            idle_minutes=5,
            idle_fee_amount=Decimal("1.00"),
            # What the charger charged when this session began.
            tenant_at_start="tl-price",
            tariff_per_kwh_at_start=Decimal("1.0000"),
            idle_fee_enabled_at_start=True,
            idle_fee_per_min_at_start=Decimal("0.20"),
            idle_grace_minutes_at_start=7,
        )
        db.add(sess)
        db.commit()

        cls.headers = {
            "Authorization": "Bearer " + create_tokens(admin)["access_token"]
        }
        cls.charger_id = charger.id
        db.close()
        cls.client = TestClient(api.app)

    def _money(self, txn=990639):
        r = self.client.get(
            "/api/admin/sessions/%d/timeline" % txn, headers=self.headers
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["money"]

    def test_energy_uses_the_rate_the_session_froze(self):
        m = self._money()
        self.assertEqual(m["rate_per_kwh"], 1.0,
                         "panel took the charger's price today, not the "
                         "session's own")
        self.assertEqual(m["energy_cost"], 7.49)

    def test_idle_rate_and_grace_come_from_the_session(self):
        m = self._money()
        self.assertEqual(m["idle_rate_per_min"], 0.2)
        self.assertEqual(m["idle_grace_minutes"], 7)
        self.assertTrue(m["idle_fee_enabled"])

    def test_idle_cost_is_what_was_billed_not_a_recomputation(self):
        """The stored amount is what the CDR and the invoice both carry, so
        the panel has to show that figure rather than multiply the charger's
        current idle rate by the minutes."""
        m = self._money()
        self.assertEqual(m["idle_minutes"], 5)
        self.assertEqual(m["idle_cost"], 1.00)
        self.assertEqual(m["total"], 8.49)

    def test_a_session_from_before_the_freeze_falls_back_to_the_charger(self):
        """Sessions that ran before 2026-11-12 carry no frozen rate at all.
        Those must still price, from the charger, or old sessions read as
        free."""
        db = SessionLocal()
        old_start = datetime(2026, 10, 1, 9, 0, 0)
        db.add(ChargingSession(
            charger_id=self.charger_id,
            transaction_id=990640,
            connector_id=1,
            start_time=old_start,
            stop_time=old_start + timedelta(minutes=30),
            unplugged_at=old_start + timedelta(minutes=30),
            energy_consumed=10.0,
            status="completed",
            idle_minutes=0,
            idle_fee_amount=Decimal("0.00"),
        ))
        db.commit()
        db.close()

        m = self._money(990640)
        self.assertEqual(m["rate_per_kwh"], 1.4)
        self.assertEqual(m["energy_cost"], 14.0)
        self.assertEqual(m["idle_grace_minutes"], 5)
        self.assertEqual(m["idle_rate_per_min"], 0.5)


if __name__ == "__main__":
    unittest.main()
