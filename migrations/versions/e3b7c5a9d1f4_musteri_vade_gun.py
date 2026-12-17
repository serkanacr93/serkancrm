"""musteri_vade_gun

2026-12-13 (Paket 52): musteriye ozel odeme vadesi (gun, 0 = pesin) - Tahsilat
Listesi vade sirasinda teklifte vade yoksa kullanilir. SADECE 1 nullable kolon
(customer) - mevcut kayitlarda NULL kalir (= girilmemis).

Revision ID: e3b7c5a9d1f4
Revises: d5e8a1c3f7b2
Create Date: 2026-12-13 21:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'e3b7c5a9d1f4'
down_revision = 'd5e8a1c3f7b2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('customer', schema=None) as batch_op:
        batch_op.add_column(sa.Column('vade_gun', sa.Integer(), nullable=True))


def downgrade():
    with op.batch_alter_table('customer', schema=None) as batch_op:
        batch_op.drop_column('vade_gun')
