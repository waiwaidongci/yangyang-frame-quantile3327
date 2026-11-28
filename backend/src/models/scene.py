from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class SceneWithdrawal(Base):
    """A borrowed scene whose data authorization has been withdrawn."""

    __tablename__ = 'scene_withdrawals'

    scene_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey('accounts.id'))
    note: Mapped[str] = mapped_column(Text, default='')
    created_at: Mapped[str] = mapped_column(String(32))
