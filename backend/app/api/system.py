from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import DatabaseSession
from app.models.database import (
    AnalyticsCooldownRow, AnalyticsSnapshotRow, AutomationRunRow, AutomationSettingsRow,
    ChannelConfigRow, DashboardRevisionRequestRow,
    LLMUsageRow, ModelUsageRow, StrategyRunRow, VideoProductionRow, WorkflowRunRow,
    YouTubeConnectionRow, YouTubeOAuthStateRow, YouTubePublicationRow, YouTubeUploadEventRow, YouTubeUploadRow,
)
from app.schemas.settings import ChannelSettings

router = APIRouter(tags=["system"])


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class Readiness(BaseModel):
    status: Literal["ready", "unavailable"]


@router.get("/health")
def health() -> Health:
    return Health()


@router.get("/readiness", responses={503: {"model": Readiness}})
def readiness(response: Response, session: DatabaseSession) -> Readiness:
    try:
        row = session.get(ChannelConfigRow, 1)
        if row is not None and session.get(AutomationSettingsRow, 1) is not None:
            ChannelSettings.model_validate(row.settings)
            session.execute(select(WorkflowRunRow).where(False)).close()
            session.execute(select(ModelUsageRow).where(False)).close()
            session.execute(select(LLMUsageRow).where(False)).close()
            session.execute(select(VideoProductionRow).where(False)).close()
            for table in (
                YouTubeConnectionRow, YouTubeOAuthStateRow, YouTubePublicationRow, YouTubeUploadRow,
                YouTubeUploadEventRow, AnalyticsSnapshotRow, AnalyticsCooldownRow, StrategyRunRow, DashboardRevisionRequestRow,
                AutomationRunRow,
            ):
                session.execute(select(table).where(False)).close()
            return Readiness(status="ready")
    except (SQLAlchemyError, ValidationError):
        pass

    response.status_code = 503
    return Readiness(status="unavailable")
