"""Keep Trash out of all ordinary workspace queries, including direct-ID reads."""

from sqlalchemy import String, cast, event, exists
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from backend.db.models import AnalysisProject, Dataset, Job, Scenario

_parent = AnalysisProject.__table__.alias("trashed_parent")
_upload = Dataset.__table__.alias("trashed_upload")


class WorkspaceSession(Session):
    """Request session. Recovery and maintenance explicitly opt into Trash."""


@event.listens_for(WorkspaceSession, "do_orm_execute")
def _hide_trash(state: ORMExecuteState) -> None:
    if not state.is_select or state.execution_options.get("novaq_include_trash"):
        return
    state.statement = state.statement.options(
        with_loader_criteria(AnalysisProject, lambda row: row.trash_receipt.is_(None), include_aliases=True),
        with_loader_criteria(
            Dataset,
            lambda row: row.trash_receipt.is_(None) & ~exists().where(
                _parent.c.id == row.analysis_id, _parent.c.trash_receipt.is_not(None)
            ).correlate_except(_parent),
            include_aliases=True,
        ),
        with_loader_criteria(
            Scenario,
            lambda row: ~exists().where(
                _parent.c.id == row.analysis_id, _parent.c.trash_receipt.is_not(None)
            ).correlate_except(_parent) & ~exists().where(
                _upload.c.id == row.dataset_id, _upload.c.trash_receipt.is_not(None)
            ).correlate_except(_upload),
            include_aliases=True,
        ),
        with_loader_criteria(
            Job,
            lambda row: ~exists().where(
                cast(_parent.c.id, String) == cast(row.params_json["analysis_id"].as_string(), String),
                _parent.c.trash_receipt.is_not(None),
            ).correlate_except(_parent),
            include_aliases=True,
        ),
    )
