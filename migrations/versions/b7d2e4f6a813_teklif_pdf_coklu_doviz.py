"""teklif_pdf_coklu_doviz

2026-11-27 (Paket 45): dovizli teklifin PDF'inde fiyatlar USD/EUR/GBP olarak
basilir - teklifin kendi kuru disindaki iki kur ve kurlarin alindigi gun; ayrica
'İhracat (yurt dışı satış) – KDV muaf' kutucugu.
SADECE 5 nullable kolon (3 FLOAT + 1 DATE + 1 BOOLEAN) - eski kayitlarda NULL kalir.

Revision ID: b7d2e4f6a813
Revises: f1a3c5e7b9d2
Create Date: 2026-11-27 13:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'b7d2e4f6a813'
down_revision = 'f1a3c5e7b9d2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deal', schema=None) as batch_op:
        batch_op.add_column(sa.Column('pdf_kur_usd', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('pdf_kur_eur', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('pdf_kur_gbp', sa.Float(), nullable=True))
        batch_op.add_column(sa.Column('pdf_kur_tarihi', sa.Date(), nullable=True))
        batch_op.add_column(sa.Column('ihracat', sa.Boolean(), nullable=True))


def downgrade():
    with op.batch_alter_table('deal', schema=None) as batch_op:
        batch_op.drop_column('ihracat')
        batch_op.drop_column('pdf_kur_tarihi')
        batch_op.drop_column('pdf_kur_gbp')
        batch_op.drop_column('pdf_kur_eur')
        batch_op.drop_column('pdf_kur_usd')
