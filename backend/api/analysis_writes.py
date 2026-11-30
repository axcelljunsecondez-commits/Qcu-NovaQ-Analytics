"""Serialize saving and deleting an analysis and its owned data."""

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session

from backend.db.models import AnalysisProject, Dataset, Scenario


def lock_analysis_write(
    db: Session, *, analysis_id: int, user_id: int, generation: str, trash_version: int = 0
) -> None:
    # An explicit no-op UPDATE both locks the PostgreSQL row and starts a SQLite
    # write transaction. The identity check rejects a deleted or replaced row.
    locked = db.scalar(
        update(AnalysisProject)
        .where(
            AnalysisProject.id == analysis_id,
            AnalysisProject.user_id == user_id,
            AnalysisProject.generation == generation,
            AnalysisProject.trash_receipt.is_(None),
            AnalysisProject.trash_version == trash_version,
        )
        .values(updated_at=AnalysisProject.updated_at)
        .returning(AnalysisProject.id)
        .execution_options(synchronize_session=False)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Analysis not found.")


def lock_existing_analysis(db: Session, analysis: AnalysisProject, user_id: int) -> None:
    lock_analysis_write(
        db, analysis_id=analysis.id, user_id=user_id, generation=analysis.generation,
        trash_version=analysis.trash_version,
    )


def lock_existing_dataset(db: Session, dataset: Dataset, user_id: int) -> None:
    locked = db.scalar(
        update(Dataset)
        .where(
            Dataset.id == dataset.id, Dataset.user_id == user_id, Dataset.generation == dataset.generation,
            Dataset.analysis_id.is_not_distinct_from(dataset.analysis_id),
            Dataset.trash_receipt.is_(None), Dataset.trash_version == dataset.trash_version,
        )
        .values(analysis_id=Dataset.analysis_id)
        .returning(Dataset.id)
        .execution_options(synchronize_session=False)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")


def lock_existing_scenario(db: Session, scenario: Scenario, user_id: int) -> None:
    if scenario.analysis_id is not None:
        analysis = db.get(AnalysisProject, scenario.analysis_id)
        if analysis is None or analysis.user_id != user_id:
            raise HTTPException(status_code=404, detail="Scenario not found.")
        lock_existing_analysis(db, analysis, user_id)
    locked = db.scalar(
        update(Scenario)
        .where(Scenario.id == scenario.id, Scenario.user_id == user_id, Scenario.generation == scenario.generation)
        .values(name=Scenario.name)
        .returning(Scenario.id)
        .execution_options(synchronize_session=False)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Scenario not found.")
