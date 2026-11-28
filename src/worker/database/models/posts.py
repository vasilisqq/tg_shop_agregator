import uuid

from sqlalchemy import UUID, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import ARRAY

from .base import Base
from typing import List


class Post(Base):
    __tablename__ = "posts"

    id: Mapped[uuid.UUID] = mapped_column(UUID, primary_key=True)
    # grouped_id: Mapped[int] = mapped_column(BigInteger)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    price: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[List[str] | None] = mapped_column(
        ARRAY(Text), nullable=True, default=None
    )
    kind: Mapped[int] = mapped_column(ForeignKey("categories.id"), nullable=False)
    seller: Mapped[str] = mapped_column(Text, nullable=False)
    brand: Mapped[str] = mapped_column(Text, nullable=True, default=None)
    messages: Mapped[list["Message"]] = relationship(back_populates="post")
