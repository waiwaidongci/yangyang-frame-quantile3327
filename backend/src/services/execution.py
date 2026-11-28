import json
import logging

from sqlalchemy import select, update

from src.config.database import Session
from src.constants.workflow import RunStatus
from src.domain.project import analyze
from src.models.dataset import Dataset
from src.models.run import Run
from src.models.scene import SceneWithdrawal
from src.services.audit import record
from src.utils.time import utc_stamp


def recover_jobs(session_factory=Session):
    with session_factory.begin() as session:
        session.execute(update(Run).where(Run.status == RunStatus.RUNNING).values(status=RunStatus.QUEUED))


def claim(session_factory=Session):
    with session_factory.begin() as session:
        run = session.scalar(select(Run).where(Run.status == RunStatus.QUEUED)
                             .order_by(Run.id).limit(1).with_for_update(skip_locked=True))
        if run is None:
            return None
        run.status = RunStatus.RUNNING
        dataset = session.get(Dataset, run.dataset_id)
        record(session, 'run.started', run.id)
        scenes = run.scenes if run.scenes is not None else sorted(
            {row.get('scene_id') for row in dataset.rows if isinstance(row.get('scene_id'), str)})
        return run.id, dataset.rows, run.settings, run.enforce_minimums, scenes, run.created_at


def execute(job, session_factory=Session):
    run_id, rows, settings, enforce_minimums, scenes, created_at = job
    result = None
    error_message = None
    try:
        result = analyze(rows, settings, enforce_minimums=enforce_minimums)
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except ValueError as error:
        result = None
        error_message = str(error)
    except Exception:
        logging.getLogger(__name__).exception('计算运行 %s 失败', run_id)
        result = None
        error_message = '计算遇到内部错误，请检查台账后重试。'
    with session_factory.begin() as session:
        run = session.get(Run, run_id, with_for_update=True)
        run_scenes = {scene for scene in (scenes or []) if isinstance(scene, str)}
        late = session.scalars(select(SceneWithdrawal)
                               .where(SceneWithdrawal.scene_id.in_(run_scenes),
                                      SceneWithdrawal.created_at >= created_at)
                               .order_by(SceneWithdrawal.created_at)).first()
        if run.status == RunStatus.INVALIDATED or late is not None:
            # A withdrawal landed while this run was computing. Keep the run
            # retired: predictions that used withdrawn data must not become
            # signable just because they finished after the redaction.
            run.status = RunStatus.INVALIDATED
            run.result = None
            if late is not None:
                run.invalidated_at = late.created_at
                run.invalidated_scene = late.scene_id
            record(session, 'run.invalidated', run.id)
            return
        run.status = RunStatus.FAILED if error_message is not None else RunStatus.COMPLETED
        run.result = result
        run.error = error_message
        run.completed_at = utc_stamp() if error_message is None else None
        run.scenes = sorted(run_scenes)
        record(session, 'run.' + run.status, run.id)
