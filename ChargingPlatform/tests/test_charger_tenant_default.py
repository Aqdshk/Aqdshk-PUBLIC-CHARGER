"""A new charger must not arrive in a paying partner's tenant.

`chargers.tenant` defaulted to "czero-tng", the tenant Touch 'n Go customers
charge under, so a charger that connected before anyone configured it put its
energy on a roaming partner's invoice. Nothing said so: the column read like a
decision someone had made.

That was survivable at one charger a month. The Perodua rollout is 300 to 600
chargers, where the same default is a billing dispute with a partner over
energy that was never theirs.

Chargers are created at five places (api.py, edge_sync twice, and both OCPP
stacks), so these tests pin the guarantee at the mapper rather than trusting
five callers to pass the right thing, and a sixth not to forget.
"""
import unittest

# Database configuration lives in conftest.py, which pytest imports before any
# test module, so the engine is already pointed at SQLite by the time this runs.

from database import (  # noqa: E402
    UNASSIGNED_TENANT,
    Base,
    Charger,
    SessionLocal,
    engine,
    tenant_is_assigned,
)


class NewChargerTenantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)

    def setUp(self):
        self.db = SessionLocal()
        self._made = []

    def tearDown(self):
        for cp_id in self._made:
            row = self.db.query(Charger).filter(
                Charger.charge_point_id == cp_id).first()
            if row:
                self.db.delete(row)
        self.db.commit()
        self.db.close()

    def _make(self, cp_id, **kwargs):
        self._made.append(cp_id)
        charger = Charger(charge_point_id=cp_id, **kwargs)
        self.db.add(charger)
        self.db.commit()
        self.db.refresh(charger)
        return charger

    def test_charger_created_with_no_tenant_is_unassigned(self):
        """The case every one of the five creation sites actually hits.

        A BootNotification carries no tenant, so this is what a charger
        plugged in at a Perodua site before commissioning looks like.
        """
        charger = self._make("TEST-TENANT-DEFAULT-1")
        self.assertEqual(charger.tenant, UNASSIGNED_TENANT)
        self.assertNotEqual(charger.tenant, "czero-tng")

    def test_explicit_none_does_not_become_the_tng_tenant(self):
        """An explicit value suppresses the column default.

        Passing None would otherwise skip `default=` and hit NOT NULL, so the
        before_insert hook normalises it. edge_sync and both OCPP stacks build
        a Charger from whatever a device sent, which makes this a real input
        rather than a hypothetical one.
        """
        charger = self._make("TEST-TENANT-DEFAULT-2", tenant=None)
        self.assertEqual(charger.tenant, UNASSIGNED_TENANT)

    def test_empty_and_whitespace_tenant_are_unassigned(self):
        for i, value in enumerate(("", "   ", "\t")):
            with self.subTest(value=repr(value)):
                charger = self._make(
                    f"TEST-TENANT-DEFAULT-BLANK-{i}", tenant=value)
                self.assertEqual(charger.tenant, UNASSIGNED_TENANT)

    def test_a_real_tenant_is_left_alone(self):
        """The guard must not fight a deliberate assignment.

        Commissioning a charger into a fleet is the whole point; if this broke,
        the fix would be worse than the bug.
        """
        charger = self._make("TEST-TENANT-DEFAULT-3", tenant="perodua")
        self.assertEqual(charger.tenant, "perodua")

    def test_assigning_a_tenant_later_sticks(self):
        charger = self._make("TEST-TENANT-DEFAULT-4")
        self.assertFalse(tenant_is_assigned(charger))

        charger.tenant = "czero-tng"
        self.db.commit()
        self.db.refresh(charger)

        self.assertEqual(charger.tenant, "czero-tng")
        self.assertTrue(tenant_is_assigned(charger))

    def test_tenant_is_assigned_rejects_the_sentinel_and_blanks(self):
        """Call sites must never compare to the sentinel's spelling themselves."""
        for value, expected in (
            (UNASSIGNED_TENANT, False),
            ("", False),
            (None, False),
            ("czero-tng", True),
            ("perodua", True),
        ):
            with self.subTest(tenant=repr(value)):
                charger = Charger(charge_point_id="x", tenant=value)
                self.assertIs(tenant_is_assigned(charger), expected)

    def test_the_sentinel_is_not_a_real_tenant_key(self):
        """It must not collide with a fleet somebody could register.

        If a tenant were ever seeded with this key, an unassigned charger
        would start appearing in that fleet's invoice, which is the original
        bug wearing a different name.
        """
        self.assertNotIn(
            UNASSIGNED_TENANT,
            {"czero-tng", "perodua", "hicom", "proton", "mini"},
        )


if __name__ == "__main__":
    unittest.main()
