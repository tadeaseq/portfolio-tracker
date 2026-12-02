"""Shared FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.database import get_db

# a database session for one request (closed by get_db afterwards)
DbSession = Annotated[Session, Depends(get_db)]
