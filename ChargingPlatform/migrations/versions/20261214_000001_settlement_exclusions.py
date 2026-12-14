"""Keep test charges out of a roaming partner's invoice.

November's Touch 'n Go settlement drew six sessions, RM22.43. Exactly one
of them, #639 on 30 November, was a real customer charge. The other five
were go-live testing on 25 November, and the platform had no way to tell
the difference: all six carried ocpi_partner_id = SG/VLT and a real OCPI
authorization_reference, because the testing ran through the production
party.

Two different problems were hiding behind one symptom, so this adds two
flags rather than one.

`chargers.billable` marks a device that is not ours to bill for at all.
VOLTALITYTEST1 is Voltality's own simulator on a Macbook; no electricity
moved through any charger of ours, so its two sessions were revenue that
never existed. This is not the same as `is_public`: roaming visibility
says whether a partner may see the charger, and VOLTALITYTEST1 is visible
again today because Voltality asked for it back for UAT. Tying the two
together would mean every UAT request silently reopened the billing hole.
A non-billable charger is left out of every report, internal included,
because income from a simulator is not income.

`charging_sessions.settlement_excluded` handles the other case: a real
charge, on real hardware, through a real partner, that both sides agree
was a test. Sessions #634, #635 and #636 ran on DC3001 on go-live day and
are indistinguishable in the data from a paying customer. This one is
settlement-scoped: the energy did leave our charger, so the fleet's own
internal report still counts it. What it must not do is reach another
company's invoice. The note, the timestamp and the actor are stored with
it, because an exclusion nobody can explain six months later looks the
same as an invoice being quietly trimmed.

Both defaults preserve today's behaviour: every existing charger is
billable, no existing session is excluded. Nothing is reclassified here.
Setting the flags on the five November sessions is a separate, deliberate
act, not a side effect of a schema change.

Revision ID: 20261214_000001
Revises: 20261210_000001
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261214_000001"
down_revision: Union[str, None] = "20261210_000001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chargers",
        sa.Column("billable", sa.Boolean(), nullable=False,
                  server_default=sa.text("1")),
    )
    op.create_index("ix_chargers_billable", "chargers", ["billable"])

    op.add_column(
        "charging_sessions",
        sa.Column("settlement_excluded", sa.Boolean(), nullable=False,
                  server_default=sa.text("0")),
    )
    op.add_column(
        "charging_sessions",
        sa.Column("settlement_exclusion_note", sa.String(length=255),
                  nullable=True),
    )
    op.add_column(
        "charging_sessions",
        sa.Column("settlement_excluded_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "charging_sessions",
        sa.Column("settlement_excluded_by", sa.String(length=255),
                  nullable=True),
    )
    op.create_index("ix_charging_sessions_settlement_excluded",
                    "charging_sessions", ["settlement_excluded"])


def downgrade() -> None:
    op.drop_index("ix_charging_sessions_settlement_excluded",
                  table_name="charging_sessions")
    op.drop_column("charging_sessions", "settlement_excluded_by")
    op.drop_column("charging_sessions", "settlement_excluded_at")
    op.drop_column("charging_sessions", "settlement_exclusion_note")
    op.drop_column("charging_sessions", "settlement_excluded")
    op.drop_index("ix_chargers_billable", table_name="chargers")
    op.drop_column("chargers", "billable")
