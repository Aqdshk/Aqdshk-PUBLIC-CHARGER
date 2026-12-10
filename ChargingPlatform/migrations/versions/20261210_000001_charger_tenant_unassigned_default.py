"""A new charger arrives in no tenant, not in Touch 'n Go's.

`chargers.tenant` defaulted to "czero-tng", which is the tenant Touch 'n Go
customers charge under. Any charger that connected before someone had
configured it therefore billed its energy to a roaming partner's invoice,
with nothing in the dashboard saying so: the tenant column read like a
decision somebody had made.

At one charger a month that is a nuisance a human catches. The Perodua
rollout is 300 to 600 chargers across DMM sites and branches, so the same
default becomes a billing dispute with a partner over energy that was never
theirs. The cost of the wrong default scales with the fleet and the cost of
fixing it does not, which is why it is being fixed before the hardware
arrives rather than after.

The new default is "unassigned", a sentinel rather than NULL. The column is
NOT NULL and about thirty places read `charger.tenant` expecting a string,
so NULL would turn one billing bug into a scatter of AttributeErrors. The
sentinel matches no row in `tenants`, so a per-tenant report or invoice
cannot pick it up by accident.

A charger in this state refuses to charge: Authorize is answered Blocked on
both OCPP versions, and the remote-start and quick-pay paths refuse before
taking money. See _new_charger_has_no_tenant and tenant_is_assigned in
database.py.

**No existing row is touched.** All 493 chargers currently carry a real
tenant (czero-tng, perodua, hicom, proton, mini), verified on production on
10 December 2026. Rewriting any of them would move energy between invoices,
which is the exact harm this migration exists to prevent. This changes the
column default and nothing else.

Revision ID: 20261210_000001
Revises: 20261201_000001
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261210_000001"
down_revision: Union[str, None] = "20261201_000001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # alter_column with existing_* is how MySQL is told to keep the type and
    # nullability while only the default moves. Passing the type is not
    # optional on MySQL: it rewrites the whole column definition.
    op.alter_column(
        "chargers",
        "tenant",
        existing_type=sa.String(length=50),
        existing_nullable=False,
        server_default="unassigned",
    )


def downgrade() -> None:
    # Restores the old default, which is the bug. Kept so the revision is
    # reversible, not because reverting is a good idea: a charger created
    # while this is reverted lands in Touch 'n Go's tenant again.
    op.alter_column(
        "chargers",
        "tenant",
        existing_type=sa.String(length=50),
        existing_nullable=False,
        server_default="czero-tng",
    )
