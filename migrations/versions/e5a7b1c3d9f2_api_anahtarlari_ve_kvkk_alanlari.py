"""api anahtarlari tablosu; kvkk_onay_at ve son_giris_at alanlari

Revision ID: e5a7b1c3d9f2
Revises: c4a1e07b92d5
Create Date: 2026-11-23 12:00:00.000000

YALNIZCA EKLEME yapar: yeni bir tablo ve user tablosuna iki bos (nullable)
kolon. Var olan hicbir kayit degismez ya da silinmez. Yine de canli sunucuda
calistirmadan once "flask yedekle" ile yedek alinmalidir.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e5a7b1c3d9f2'
down_revision = 'c4a1e07b92d5'
branch_labels = None
depends_on = None


def _var_mi(tablo):
    return tablo in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    # "python app.py" ilk acilista create_all() calistirir. Kod guncellenip
    # uygulama bu gocten ONCE baslatilirsa tablo zaten olusmus olur; o durumda
    # tekrar olusturmaya calismak gocu durdururdu.
    if _var_mi('api_anahtarlari'):
        _kullanici_kolonlari()
        return

    op.create_table(
        'api_anahtarlari',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('ad', sa.String(length=120), nullable=False),
        sa.Column('on_ek', sa.String(length=16), nullable=False),
        sa.Column('ozet', sa.String(length=64), nullable=False),
        sa.Column('olusturan_id', sa.Integer(), nullable=True),
        sa.Column('olusturma_at', sa.DateTime(), nullable=False),
        sa.Column('son_kullanim_at', sa.DateTime(), nullable=True),
        sa.Column('kullanim_sayisi', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('iptal_at', sa.DateTime(), nullable=True),
        sa.Column('son_gecerlilik_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['olusturan_id'], ['user.id'],
                                name='fk_api_anahtarlari_olusturan_id_user'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('api_anahtarlari', schema=None) as batch_op:
        batch_op.create_index('ix_api_anahtarlari_ozet', ['ozet'], unique=True)

    _kullanici_kolonlari()


def _kullanici_kolonlari():
    # Ikisi de nullable: mevcut hesaplar oldugu gibi kalir.
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('kvkk_onay_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('son_giris_at', sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('son_giris_at')
        batch_op.drop_column('kvkk_onay_at')
    with op.batch_alter_table('api_anahtarlari', schema=None) as batch_op:
        batch_op.drop_index('ix_api_anahtarlari_ozet')
    op.drop_table('api_anahtarlari')
