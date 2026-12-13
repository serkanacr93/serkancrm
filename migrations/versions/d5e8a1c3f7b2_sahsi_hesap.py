"""sahsi_hesap

2026-12-12 (Paket 50): KDV %0 (ihracat disi) tekliflerin PDF'inde sirket hesabi
yerine gosterilen sahsi hesap (firma sahibinin) - Ayarlar'dan girilir.
SADECE 3 nullable kolon (company_settings) - mevcut kayitta NULL kalir.

Revision ID: d5e8a1c3f7b2
Revises: b7d2e4f6a813
Create Date: 2026-12-12 15:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'd5e8a1c3f7b2'
down_revision = 'b7d2e4f6a813'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('company_settings', schema=None) as batch_op:
        batch_op.add_column(sa.Column('sahsi_banka_adi', sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column('sahsi_iban', sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column('sahsi_alici', sa.String(length=120), nullable=True))


def downgrade():
    with op.batch_alter_table('company_settings', schema=None) as batch_op:
        batch_op.drop_column('sahsi_alici')
        batch_op.drop_column('sahsi_iban')
        batch_op.drop_column('sahsi_banka_adi')
