"""What the endpoints get from the app (create_app() keeps it in app.state)."""
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session


def db(request: Request):
    with Session(request.app.state.engine) as s:
        yield s


DB = Annotated[Session, Depends(db)]
