"""teslim_proformasi

2026-12-17 (Paket 53): teslim proformasi - siparisin teslim edilen kalemleri
icin PROFORMA FATURA. Kayit olarak mevcut Shipment (sevkiyat) kullanilir;
SADECE 3 nullable kolon eklenir, mevcut kayitlarda NULL kalir (= proforma
degil, eski davranis aynen):
  proforma_tarihi    - doluysa bu sevkiyat bir teslim proformasidir
  proforma_kdv_orani - proforma kesildigi andaki KDV orani (teklif sonradan
                       degisse de belge ayni kalsin)
  proforma_kur       - dovizli sipariste proforma kuru (TL karsiligi icin)

Revision ID: f2c6a8e4b0d7
Revises: e3b7c5a9d1f4
Create Date: 2026-12-17 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'f2c6a8e4b0d7'
down_revision = 'e3b7c5a9d1f4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('shipment', schema=None) as batch_op:
        batch_op.add_column(sa.Column('proforma_tarihi', sa.Date(), nullable=True))
        batch_op.add_column(sa.Column('proforma_kdv_orani', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('proforma_kur', sa.Float(), nullable=True))


def downgrade():
    with op.batch_alter_table('shipment', schema=None) as batch_op:
        batch_op.drop_column('proforma_kur')
        batch_op.drop_column('proforma_kdv_orani')
        batch_op.drop_column('proforma_tarihi')
