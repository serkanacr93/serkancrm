"""fatura_bizimhesap_belge_no

2026-12-24: manuel / tekliften faturaya "Bizim Hesap Belge No" (muhasebe
programindaki resmi fatura numarasi). SADECE 1 nullable kolon (invoice) -
mevcut kayitlarda NULL kalir (= girilmemis). Benzersiz kisit YOK: ayni numara
ikinci kez girilirse uygulama uyarir ama engellemez.

Revision ID: a4d9c2e7f1b3
Revises: f2c6a8e4b0d7
Create Date: 2026-12-24 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'a4d9c2e7f1b3'
down_revision = 'f2c6a8e4b0d7'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('invoice', schema=None) as batch_op:
        batch_op.add_column(sa.Column('bizimhesap_belge_no', sa.String(length=50), nullable=True))


def downgrade():
    with op.batch_alter_table('invoice', schema=None) as batch_op:
        batch_op.drop_column('bizimhesap_belge_no')
