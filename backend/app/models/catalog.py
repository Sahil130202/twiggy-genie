"""Restaurant and dish catalog ORM models."""

from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base

DISH_VEG_TYPES = ("veg", "egg", "nonveg")


class Restaurant(Base):
    """Restaurant catalog record preserving exact dataset IDs (R001-R120)."""

    __tablename__ = "restaurants"
    __table_args__ = (
        CheckConstraint("lat BETWEEN -90.0 AND 90.0", name="lat_range"),
        CheckConstraint("lng BETWEEN -180.0 AND 180.0", name="lng_range"),
        CheckConstraint("rating BETWEEN 0.0 AND 5.0", name="rating_range"),
        CheckConstraint("price_band BETWEEN 1 AND 4", name="price_band_range"),
        Index("ix_restaurants_city_open_cuisine", "city", "is_open", "cuisine"),
        Index(
            "ix_restaurants_city_open_lower_cuisine",
            "city",
            "is_open",
            text("lower(cuisine)"),
        ),
        Index("ix_restaurants_rating", "rating"),
        Index(
            "ix_restaurants_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
        Index(
            "ix_restaurants_description_trgm",
            "description",
            postgresql_using="gin",
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
        Index(
            "ix_restaurants_cuisine_trgm",
            "cuisine",
            postgresql_using="gin",
            postgresql_ops={"cuisine": "gin_trgm_ops"},
        ),
    )

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(Text, nullable=False)
    cuisine: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    lat: Mapped[float] = mapped_column(Double, nullable=False)
    lng: Mapped[float] = mapped_column(Double, nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(3, 1), nullable=False)
    open_hours: Mapped[str] = mapped_column(Text, nullable=False)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    price_band: Mapped[int] = mapped_column(Integer, nullable=False)

    dishes: Mapped[list["Dish"]] = relationship(
        back_populates="restaurant",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Dish(Base):
    """Menu dish record preserving exact dataset IDs (D0001-D3000) without deduplication."""

    __tablename__ = "dishes"
    __table_args__ = (
        CheckConstraint("veg_type IN ('veg', 'egg', 'nonveg')", name="veg_type_enum"),
        CheckConstraint("spice_level BETWEEN 0 AND 5", name="spice_level_range"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint("prep_minutes > 0", name="prep_minutes_positive"),
        CheckConstraint("rating BETWEEN 0.0 AND 5.0", name="rating_range"),
        Index("ix_dishes_restaurant_veg_price", "restaurant_id", "veg_type", "price"),
        Index("ix_dishes_allergens_gin", "allergens", postgresql_using="gin"),
        Index(
            "ix_dishes_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
    )

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    restaurant_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("restaurants.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    veg_type: Mapped[str] = mapped_column(Text, nullable=False)
    # Nullable to support fail-closed Jain compatibility uncertainty testing.
    jain_friendly: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    spice_level: Mapped[int] = mapped_column(Integer, nullable=False)
    # Nullable so NULL allergens is distinct from empty array [] for fail-closed testing.
    allergens: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    prep_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    rating: Mapped[Decimal] = mapped_column(Numeric(3, 1), nullable=False)
    is_available: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    restaurant: Mapped[Restaurant] = relationship(back_populates="dishes")
