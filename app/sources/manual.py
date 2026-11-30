from typing import Annotated

from pydantic import BaseModel, StringConstraints


class ManualRequest(BaseModel):
    request: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
