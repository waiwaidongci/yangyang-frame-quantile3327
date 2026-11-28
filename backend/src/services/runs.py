import math

from fastapi import HTTPException
from sqlalchemy import select

from src.constants.workflow import Decision, Role, RunStatus
from src.domain.project import MIN_TRAIN_SCENES, MIN_TRAIN_SHOTS, SPEC
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.services.catalog import get_dataset, scene_key
from src.services.queue import notify_worker
from src.utils.time import utc_stamp


def run_info(run, review):
    fields = ('id', 'label', 'dataset_id', 'created_at', 'status', 'settings')
    return {**{key: getattr(run, key) for key in fields}, 'decision': review.decision if review else None,
            'invalidated_scene': run.invalidated_scene}


def list_runs(session, actor):
    statement = select(Run, Review).outerjoin(Review, Run.id == Review.run_id).order_by(Run.id.desc()).limit(100)
    if actor.role == Role.VIEWER:
        statement = statement.where(Review.decision == Decision.APPROVED)
    return [run_info(run, review) for run, review in session.execute(statement)]


def get_run(session, run_id, actor):
    run = session.get(Run, run_id)
    review = session.get(Review, run_id)
    if run is None or (actor.role == Role.VIEWER and (not review or review.decision != Decision.APPROVED)):
        raise LookupError('找不到可查看的运行')
    return run, review


def validate_settings(settings):
    parameters = {item['key']: item for item in SPEC['settings']}
    if settings.keys() - parameters.keys():
        raise ValueError('存在本项目未定义的运行参数')
    checked = {}
    for key, parameter in parameters.items():
        value = settings.get(key, parameter['default'])
        if not math.isfinite(value) or not parameter['min'] <= value <= parameter['max']:
            raise ValueError(f"{parameter['label']}超出范围")
        if parameter['step'] == 1 and value != int(value):
            raise ValueError(f"{parameter['label']}必须是整数")
        checked[key] = int(value) if parameter['step'] == 1 else value
    return checked


def create_run(session, payload, actor):
    dataset = get_dataset(session, payload.dataset_id)
    train = [row for row in dataset.rows if row.get('split') == 'train']
    if not train:
        raise ValueError('该台账没有可用的历史镜头，无法提交排班运行。')
    # A snapshot redacted by a withdrawal may fall below the import minimums;
    # such a run still fits what remains but must not schedule a shift.
    enough = len(train) >= MIN_TRAIN_SHOTS and len({row.get('scene_id') for row in train}) >= MIN_TRAIN_SCENES
    run = Run(label=payload.label, dataset_id=payload.dataset_id, created_by=actor.id,
              created_at=utc_stamp(), status=RunStatus.QUEUED, settings=validate_settings(payload.settings),
              scenes=sorted({scene_key(row) for row in dataset.rows if scene_key(row)}),
              enforce_minimums=not enough)
    session.add(run)
    session.flush()
    record(session, 'run.queued', run.id, actor.id)
    session.commit()
    notify_worker()
    return run_info(run, None)


def export_table(session, run_id, key, actor):
    run, review = get_run(session, run_id, actor)
    if review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, '复核通过后可下载正式 CSV')
    if run.status == RunStatus.INVALIDATED:
        # A withdrawal after signing leaves only the shot ids and promised times.
        if key != 'shift_queue':
            raise HTTPException(409, '该运行因场次撤回授权已停用，仅保留已签发工时单的镜头与起止时间')
        table = next((item for item in (run.result or {}).get('tables', []) if item.get('key') == key), None)
        if table is None:
            raise HTTPException(409, '该运行因场次撤回授权已停用，没有可下载的工时单')
        return table
    for table in run.result['tables']:
        if table['key'] == key:
            return table
    raise LookupError('找不到结果表')
