"""Column types that behave the same on Postgres and SQLite."""

from sqlalchemy import String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.types import TypeDecorator


class GUID(TypeDecorator):
    """
    A UUID kept as its usual text form ("1111...-...-...").

    Postgres: the native UUID type (exactly what the tables had before).
    SQLite: VARCHAR(36). The Postgres UUID type there would be stored as 32
    hex digits in a column with NUMERIC affinity, and an id made only of digits
    (or digits and one "e") would silently turn into a number.
    """

    impl = String(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PG_UUID(as_uuid=False))
        return dialect.type_descriptor(String(36))

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)
