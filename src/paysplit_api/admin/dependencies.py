from typing import Annotated

from fastapi import Depends, HTTPException, status

from paysplit_api.auth.dependencies import get_current_user
from paysplit_api.auth.models import User


def get_admin_user(
    user: Annotated[User, Depends(get_current_user)],
) -> User:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required",
        )
    return user
