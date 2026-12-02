"""Response shapes more than one router returns."""

from pydantic import BaseModel


class AddedResponse(BaseModel):
    added: int
