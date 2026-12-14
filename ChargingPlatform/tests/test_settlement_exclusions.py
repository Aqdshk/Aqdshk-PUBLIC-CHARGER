"""Test charges must not reach a roaming partner's invoice.

November's Touch 'n Go settlement drew six sessions and RM22.43. One of
them, #639 on 30 November, was a real customer charge. The other five were
go-live testing on 25 November, and nothing in the data told them apart:
all six carried ocpi_partner_id = SG/VLT and a real OCPI
authorization_reference, because the testing ran through the production
party.

Two mechanisms, because two different things went wrong:

  * `chargers.billable` is for a device that is not ours to bill for at
    all. VOLTALITYTEST1 is Voltality's simulator on a Macbook, so its
    sessions were revenue for electricity that never moved. Excluded
    everywhere, internal reports included.

  * `charging_sessions.settlement_excluded` is for a real charge on real
    hardware that both sides agree was a test. Excluded from the partner
    settlement only: the energy did leave our charger, so the fleet's own
    report still counts it.

The second distinction is the one worth guarding. Making both filters
settlement-scoped, or both global, would each be wrong in a way that is
invisible until someone compares two reports.
"""
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

# Database configuration lives in conftest.py, which pytest imports before any
# test module, so the engine is already pointed at SQLite by the time this runs.

import api  # noqa: E402
from database import (  # noqa: E402
    Base,
    Charger,
    ChargingSession,
    OcpiPartner,
    SessionLocal,
    engine,
)


class SettlementExclusionTests(unittest.TestCase):
    PARTY = "EXC"
    REAL = "EXCREAL"      # our hardware
    RIG = "EXCRIG"        # a partner's simulator

    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()

        cls.partner = OcpiPartner(
            country_code="SG", party_id=cls.PARTY, role="EMSP",
            business_name="Exclusion Test Partner",
            token="t", token_inbound="t-in",
            versions_url="https://example.invalid/ocpi/versions",
        )
        db.add(cls.partner)
        db.commit()

        cls.real = Charger(charge_point_id=cls.REAL, tenant="czero-tng",
                           tariff_per_kwh=Decimal("1.00"), is_public=True)
        # The simulator. Published, because the partner asked for it back
        # for UAT, and still not billable: the two are separate questions.
        cls.rig = Charger(charge_point_id=cls.RIG, tenant="czero-tng",
                          tariff_per_kwh=Decimal("1.00"), is_public=True,
                          billable=False)
        db.add_all([cls.real, cls.rig])
        db.commit()

        cls.t0 = datetime(2026, 11, 25, 16, 0, 0)
        mk = cls._mk_session
        # Two on our hardware through the partner: one real, one a go-live
        # test that a human will exclude by hand.
        cls.s_keep = mk(db, cls.real, 9001, cls.t0, Decimal("5.0"), cls.partner.id)
        cls.s_drop = mk(db, cls.real, 9002, cls.t0, Decimal("3.0"), cls.partner.id)
        # One on the partner's own rig. Nobody has to touch this one.
        cls.s_rig = mk(db, cls.rig, 9003, cls.t0, Decimal("2.0"), cls.partner.id)
        db.commit()

        cls.s_drop.settlement_excluded = True
        cls.s_drop.settlement_exclusion_note = "Go-live testing, agreed with partner"
        db.commit()
        db.close()

    @staticmethod
    def _mk_session(db, charger, txn, start, kwh, partner_id=None):
        s = ChargingSession(
            charger_id=charger.id,
            transaction_id=txn,
            connector_id=1,
            start_time=start,
            stop_time=start + timedelta(minutes=20),
            energy_consumed=float(kwh),
            status="completed",
            # unplugged_at is what releases the CDR, so without it the
            # settlement query drops the row for an unrelated reason and
            # the test would pass while proving nothing.
            unplugged_at=start + timedelta(minutes=25),
            ocpi_partner_id=partner_id,
            authorization_reference="auth-%s" % txn,
        )
        db.add(s)
        db.flush()
        return s

    @classmethod
    def tearDownClass(cls):
        db = SessionLocal()
        db.query(ChargingSession).filter(
            ChargingSession.transaction_id.in_([9001, 9002, 9003])
        ).delete(synchronize_session=False)
        db.query(Charger).filter(
            Charger.charge_point_id.in_([cls.REAL, cls.RIG])
        ).delete(synchronize_session=False)
        db.query(OcpiPartner).filter(
            OcpiPartner.party_id == cls.PARTY
        ).delete(synchronize_session=False)
        db.commit()
        db.close()

    # ---- the charger-level flag -------------------------------------

    def test_a_charger_is_billable_unless_someone_says_otherwise(self):
        """The default must preserve today's behaviour.

        Every one of the 493 live chargers relies on this. A default of
        False would empty every invoice on the day it deployed.
        """
        db = SessionLocal()
        try:
            c = Charger(charge_point_id="EXC-DEFAULT", tenant="perodua")
            db.add(c)
            db.commit()
            db.refresh(c)
            self.assertTrue(c.billable)
            db.delete(c)
            db.commit()
        finally:
            db.close()

    def test_billable_is_not_the_same_switch_as_roaming_visibility(self):
        """The rig is published and still not billable.

        Voltality asked for VOLTALITYTEST1 back for UAT, so it is visible
        to them again. If these two were one flag, honouring that request
        would have silently put the simulator back on the invoice.
        """
        db = SessionLocal()
        try:
            rig = db.query(Charger).filter(
                Charger.charge_point_id == self.RIG).first()
            self.assertTrue(rig.is_public)
            self.assertFalse(rig.billable)
        finally:
            db.close()

    def test_a_non_billable_charger_is_absent_from_every_report(self):
        """Not settlement-scoped: income from a simulator is not income.

        Leaving it in the internal report would mean our own revenue line
        counted electricity that never moved.
        """
        db = SessionLocal()
        try:
            rows, *_ = self._rows(db, tenant="czero-tng")
            ids = {r["session_id"] for r in rows}
            self.assertNotIn("9003", ids)
            self.assertIn("9001", ids)
        finally:
            db.close()

    # ---- the session-level exclusion ---------------------------------

    def test_a_session_is_in_the_settlement_unless_excluded(self):
        db = SessionLocal()
        try:
            s = db.query(ChargingSession).filter(
                ChargingSession.transaction_id == 9001).first()
            self.assertFalse(s.settlement_excluded)
        finally:
            db.close()

    def test_an_excluded_session_still_counts_in_the_fleet_report(self):
        """This is the asymmetry worth protecting.

        The energy did leave our charger. Hiding it internally would make
        our own numbers disagree with the meter, and the next person to
        reconcile them would have no way to find out why.
        """
        db = SessionLocal()
        try:
            rows, *_ = self._rows(db, tenant="czero-tng")
            ids = {r["session_id"] for r in rows}
            self.assertIn("9002", ids)
        finally:
            db.close()

    def test_the_exclusion_reason_is_stored_with_the_session(self):
        """An exclusion nobody can explain looks like a trimmed invoice."""
        db = SessionLocal()
        try:
            s = db.query(ChargingSession).filter(
                ChargingSession.transaction_id == 9002).first()
            self.assertTrue(s.settlement_excluded)
            self.assertIn("Go-live", s.settlement_exclusion_note)
        finally:
            db.close()

    def test_the_settlement_drops_both_the_rig_and_the_excluded_session(self):
        """The whole point, in one assertion.

        This is November in miniature: three sessions carrying the same
        production party, of which one is a real customer charge, one ran
        on the partner's own simulator, and one was go-live testing on our
        hardware. Only the first may be invoiced.
        """
        db = SessionLocal()
        try:
            rows, *_ = self._rows(db, party_id=self.PARTY)
            ids = {r["session_id"] for r in rows}
            self.assertEqual(ids, {"9001"},
                             "settlement should carry the real charge alone")
        finally:
            db.close()

    # ---- helper ------------------------------------------------------

    @staticmethod
    def _rows(db, tenant=None, party_id=None):
        return api._export_rows(
            db,
            datetime(2026, 11, 1), datetime(2026, 11, 30, 23, 59, 59),
            tenant=tenant, party_id=party_id,
        )


if __name__ == "__main__":
    unittest.main()
