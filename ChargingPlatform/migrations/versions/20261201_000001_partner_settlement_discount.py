"""Record the discount a roaming agreement takes off the settlement.

Appendix A of the Voltality eRoaming Agreement, signed 21 July 2026, gives
Voltality a flat 5% of "the net revenue of each charging session ...
including but not limited to fees as calculated by energy consumed, time
spent, parking costs, idling fees, anti-hogging penalties, reservations and
cancellation costs, flat fees, applicable discounts, all taxes".

Nothing in the platform knew about it. Every settlement drawn so far has
been 5% too high, which on November's six sessions is RM1.12 of RM22.43,
and which scales with the fleet. Finding it in the signed PDF rather than
in a rejected invoice is the cheap way to find it.

It belongs on the partner row and not in configuration: it is a term of
one company's contract, and the next partner's agreement will say
something else. Nullable, so a partner whose agreement has not been read
is billed at face value rather than quietly discounted.

Both Voltality rows are set to 5.00. A settlement is only ever drawn from
the production party, SG/VLT, but SG/VOL is the same company under the
same agreement and leaving the two disagreeing would invite the wrong
answer during a test.

Revision ID: 20261201_000001
Revises: 20261126_000002
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261201_000001"
down_revision: Union[str, None] = "20261126_000002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMN = "settlement_discount_pct"


def _columns() -> set:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns("ocpi_partners")}


def upgrade() -> None:
    if COLUMN not in _columns():
        op.add_column(
            "ocpi_partners",
            sa.Column(COLUMN, sa.Numeric(5, 2), nullable=True),
        )

    # Only where it is still unset, so re-running this cannot overwrite a
    # rate someone has since negotiated.
    op.execute(
        sa.text(
            "UPDATE ocpi_partners SET %s = 5.00 "
            "WHERE %s IS NULL AND country_code = 'SG' "
            "AND party_id IN ('VLT', 'VOL')" % (COLUMN, COLUMN)
        )
    )


def downgrade() -> None:
    if COLUMN in _columns():
        op.drop_column("ocpi_partners", COLUMN)
