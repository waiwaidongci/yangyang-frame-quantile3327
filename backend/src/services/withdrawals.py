"""Withdrawing a borrowed scene's consent and retiring every run that used it."""

from fastapi import HTTPException
from sqlalchemy import select

from src.constants.workflow import Decision, Role, RunStatus
from src.domain.reports import invalidated_result
from src.models.dataset import Dataset
from src.models.review import Review
from src.models.run import Run
from src.models.scene import SceneWithdrawal
from src.services import catalog
from src.services.audit import record
from src.services.queue import notify_worker
from src.utils.time import utc_stamp


def withdrawal_info(withdrawal: SceneWithdrawal):
    return {'scene_id': withdrawal.scene_id, 'note': withdrawal.note, 'created_at': withdrawal.created_at}


def list_withdrawals(session):
    return [withdrawal_info(item)
            for item in session.scalars(select(SceneWithdrawal).order_by(SceneWithdrawal.created_at))]


def used_scenes(run: Run) -> set[str]:
    """Scenes a run consumed, whether or not it has finished computing."""
    if run.scenes is not None:
        return {scene for scene in run.scenes if isinstance(scene, str)}
    if run.result:
        return {row['scene_id'] for table in run.result.get('tables', []) for row in table.get('rows', [])
                if isinstance(row, dict) and isinstance(row.get('scene_id'), str)}
    return set()


def _grandfathered_queue(run: Run) -> dict | None:
    if not run.result:
        return None
    return next((table for table in run.result.get('tables', []) if table.get('key') == 'shift_queue'), None)


def _signed(review: Review | None) -> bool:
    return review is not None and review.decision == Decision.APPROVED


def retire_run(run: Run, review: Review | None, scene_id: str, withdrawn_at: str) -> bool:
    """Invalidate a run that used the withdrawn scene; return whether it was signed."""
    signed = _signed(review)
    run.status = RunStatus.INVALIDATED
    run.invalidated_at = withdrawn_at
    run.invalidated_scene = scene_id
    run.result = invalidated_result(scene_id, _grandfathered_queue(run) if signed else None)
    return signed


def _affected_runs(session, scene_id: str) -> list[Run]:
    """Lock every non-retired run that touched the scene, before any redaction."""
    affected = []
    for run in session.scalars(select(Run).where(Run.status != RunStatus.INVALIDATED)
                               .order_by(Run.id).with_for_update()):
        used = used_scenes(run)
        if not used:
            dataset = session.get(Dataset, run.dataset_id)
            used = {catalog.scene_key(row) for row in (dataset.rows if dataset else []) if catalog.scene_key(row)}
        if scene_id in used:
            affected.append(run)
    return affected


def _queue_retrain(session, scene_id: str, actor_id: int):
    """Re-fit P50/P90 from the ledger that still holds the most history."""
    datasets = list(session.scalars(select(Dataset).order_by(Dataset.id.desc())))
    if not datasets:
        return None
    with_history = [dataset for dataset in datasets
                    if any(row.get('split') == 'train' for row in dataset.rows or [])]
    source = max(with_history or datasets,
                 key=lambda dataset: (len(dataset.rows or []), dataset.id))
    run = Run(label=f'{source.name} · 撤回 {scene_id} 后重训', dataset_id=source.id, created_by=actor_id,
              created_at=utc_stamp(), status=RunStatus.QUEUED, settings={}, enforce_minimums=True,
              scenes=sorted({catalog.scene_key(row) for row in source.rows or [] if catalog.scene_key(row)}))
    session.add(run)
    session.flush()
    record(session, 'run.queued', run.id, actor_id, subject=scene_id)
    return run


def _scene_present(session, scene_id: str) -> bool:
    for dataset in session.scalars(select(Dataset)):
        if any(catalog.scene_key(row) == scene_id for row in dataset.rows or []):
            return True
    return any(scene_id in used_scenes(run) for run in session.scalars(select(Run)))


def withdraw(session, payload, actor):
    if actor.role != Role.ADMIN:
        raise HTTPException(403, '撤回授权需要负责人权限')
    scene_id = payload.scene_id.strip()
    if session.get(SceneWithdrawal, scene_id):
        raise HTTPException(409, '该场次已经撤回授权')
    if not _scene_present(session, scene_id):
        raise LookupError(f'台账中找不到场次 {scene_id}')
    withdrawn_at = utc_stamp()
    session.add(SceneWithdrawal(scene_id=scene_id, actor_id=actor.id, note=payload.note, created_at=withdrawn_at))
    session.flush()

    affected = _affected_runs(session, scene_id)
    purged = catalog.purge_scene(session, scene_id)

    retired, signed = [], []
    for run in affected:
        if retire_run(run, session.get(Review, run.id), scene_id, withdrawn_at):
            signed.append(run.id)
        retired.append(run.id)
        record(session, 'run.invalidated', run.id, actor.id, subject=scene_id)

    retrain = _queue_retrain(session, scene_id, actor.id)
    if retrain is not None:
        record(session, 'scene.retrain.queued', retrain.id, actor.id, subject=scene_id)
    record(session, 'scene.withdrawn', 0, actor.id, subject=scene_id)
    session.commit()
    if retrain is not None:
        notify_worker()
    return {
        'scene_id': scene_id,
        'redacted_datasets': [dataset.id for dataset in purged],
        'invalidated_runs': retired,
        'signed_runs': signed,
        'retrain_run_id': retrain.id if retrain is not None else None,
    }
