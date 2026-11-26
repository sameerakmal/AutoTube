from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies import DatabaseSession, require_admin
from app.models.database import ChannelConfigRow
from app.schemas.settings import ChannelSettings, ChannelSettingsPatch

router = APIRouter(prefix="/settings", tags=["settings"], dependencies=[Depends(require_admin)])


def read_settings(session: Session) -> tuple[ChannelConfigRow, ChannelSettings]:
    try:
        row = session.get(ChannelConfigRow, 1)
        if row is not None:
            return row, ChannelSettings.model_validate(row.settings)
    except (SQLAlchemyError, ValidationError) as exc:
        raise HTTPException(status_code=503, detail="Channel settings are unavailable") from exc

    raise HTTPException(status_code=503, detail="Channel settings are unavailable")


@router.get("", response_model=ChannelSettings)
def get_settings(session: DatabaseSession) -> ChannelSettings:
    _, settings = read_settings(session)
    return settings


@router.patch("", response_model=ChannelSettings)
def patch_settings(patch: ChannelSettingsPatch, session: DatabaseSession) -> ChannelSettings:
    row, current = read_settings(session)
    changes = patch.model_dump(exclude_unset=True)
    if not changes:
        return current

    try:
        updated = ChannelSettings.model_validate(current.model_dump() | changes)
    except ValidationError as exc:
        errors = [
            {**error, "loc": ("body", *error["loc"])}
            for error in exc.errors(include_input=False, include_context=False)
        ]
        raise RequestValidationError(errors) from exc

    statement = (
        update(ChannelConfigRow)
        .where(ChannelConfigRow.id == row.id, ChannelConfigRow.version == row.version)
        .values(settings=updated.model_dump(mode="json"), version=row.version + 1)
        .execution_options(synchronize_session=False)
    )
    try:
        result = session.execute(statement)
        if result.rowcount != 1:
            raise HTTPException(status_code=409, detail="Settings changed. Reload and try again.")
        session.commit()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Channel settings could not be saved") from exc

    return updated
