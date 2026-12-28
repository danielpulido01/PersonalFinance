"""Base for response models that are read from a service result or an ORM row."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ReadModel(BaseModel):
    """``X.model_validate(obj)`` reads every field from the attribute with the same name.

    A field with a different source name sets ``Field(validation_alias="source_name")``. Keep an
    explicit mapper when the response computes something: a default, a guard or a joined value.
    """

    model_config = ConfigDict(from_attributes=True)
