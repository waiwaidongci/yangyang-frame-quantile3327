"""Exercise the scene-consent withdrawal rules on a throwaway database."""

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault('REDIS_URL', 'redis://127.0.0.1:6399/0')
os.environ.setdefault('SEED_DEMO', 'false')
os.environ.setdefault('JWT_SECRET', 'test-only')

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from src.config.database import Base  # noqa: E402
from src.constants.workflow import Role, RunStatus  # noqa: E402
from src.domain.project import SPEC, analyze, demo_rows  # noqa: E402
from src.models.account import Account  # noqa: E402
from src.models.run import Run  # noqa: E402
from src.schemas.datasets import DatasetImport  # noqa: E402
from src.schemas.reviews import ReviewCreate  # noqa: E402
from src.schemas.runs import RunCreate  # noqa: E402
from src.schemas.withdrawals import WithdrawalCreate  # noqa: E402
from src.services import catalog, reviews, runs, withdrawals  # noqa: E402
from src.services.execution import claim, execute  # noqa: E402
from src.utils.csv_files import write_rows  # noqa: E402
from src.utils.security import hash_password  # noqa: E402


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f'sqlite:///{tmp_path / "test.db"}')
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)
    with session.begin() as setup:
        admin = Account(email='admin@test', password_hash=hash_password('x'), role=Role.ADMIN)
        setup.add(admin)
        setup.add(Account(email='viewer@test', password_hash=hash_password('x'), role=Role.VIEWER))
        setup.flush()
        dataset = catalog.add_dataset(setup, 'demo', demo_rows(), admin.id)
    yield session, admin.id, dataset.id
    engine.dispose()


def _actor(session, actor_id):
    with session() as current:
        return current.get(Account, actor_id)


def _sign(session, actor_id, run_id, decision='approved'):
    with session() as current:
        return reviews.submit(current, run_id, ReviewCreate(decision=decision, note='sign note'),
                              _actor(session, actor_id))


def _run(session, actor_id, dataset_id, label):
    with session() as current:
        return runs.create_run(current, RunCreate(label=label, dataset_id=dataset_id, settings={}),
                               _actor(session, actor_id))['id']


def _compute_all(session):
    while True:
        job = claim(session)
        if job is None:
            return
        execute(job, session)


def _withdraw(session, actor_id, scene_id, note='x'):
    with session() as current:
        return withdrawals.withdraw(current, WithdrawalCreate(scene_id=scene_id, note=note),
                                    _actor(session, actor_id))


def test_withdrawal_redacts_every_ledger_and_blocks_reupload(db):
    session, actor_id, dataset_id = db
    _withdraw(session, actor_id, 'RA-H01', 'consent pulled')
    with session() as current:
        assert not any(row['scene_id'] == 'RA-H01' for row in catalog.get_dataset(current, dataset_id).rows)
        csv_text = write_rows(SPEC['columns'], demo_rows())
        imported = catalog.import_dataset(current, DatasetImport(name='old table again', csv=csv_text), actor_id)
        assert imported['excluded_scenes'] == ['RA-H01']
        assert not any(row['scene_id'] == 'RA-H01'
                       for row in catalog.get_dataset(current, imported['id']).rows)


def test_withdrawal_retrains_and_suspends_shift_when_samples_run_short(db):
    session, actor_id, dataset_id = db
    for scene in [f'RA-H{n:02d}' for n in range(1, 19) if n not in (1, 2)]:
        _withdraw(session, actor_id, scene)
    _compute_all(session)
    with session() as current:
        latest = current.query(Run).filter(Run.label.like('%重训%')).order_by(Run.id).all()[-1]
        assert latest.status == RunStatus.COMPLETED
        assert latest.result['model_retrained'] is True
        assert latest.result['shift_suspended'] is True
        assert latest.result['tables'][0]['rows'] == []
        assert any('排班已暂停' in warning for warning in latest.result['warnings'])


def test_withdrawing_all_history_suspends_models(db):
    session, actor_id, dataset_id = db
    for scene in sorted({row['scene_id'] for row in demo_rows()}):
        _withdraw(session, actor_id, scene)
    _compute_all(session)
    with session() as current:
        latest = current.query(Run).filter(Run.label.like('%重训%')).order_by(Run.id).all()[-1]
        assert latest.status == RunStatus.COMPLETED
        assert latest.result['model_retrained'] is False
        assert latest.result['shift_suspended'] is True


def test_signed_run_keeps_only_promised_queue_and_unsigned_cannot_sign_late(db):
    session, actor_id, dataset_id = db
    signed_run = _run(session, actor_id, dataset_id, 'signed run')
    _compute_all(session)
    _sign(session, actor_id, signed_run)
    unsigned_run = _run(session, actor_id, dataset_id, 'unsigned run')
    _compute_all(session)
    _withdraw(session, actor_id, 'RA-H01')

    with session() as current:
        signed = current.get(Run, signed_run)
        unsigned = current.get(Run, unsigned_run)
        assert signed.status == unsigned.status == RunStatus.INVALIDATED
        assert signed.invalidated_scene == 'RA-H01'
        assert [table['key'] for table in signed.result['tables']] == ['shift_queue']
        assert signed.result['tables'][0]['columns'] == ['id', 'start_minute', 'finish_minute']
        assert unsigned.result['tables'] == []
        table = runs.export_table(current, signed_run, 'shift_queue', _actor(session, actor_id))
        assert table['columns'] == ['id', 'start_minute', 'finish_minute']
        for key in ('holdout_metrics', 'holdout_shots', 'scene_manifest', 'model_profile'):
            with pytest.raises(Exception):
                runs.export_table(current, signed_run, key, _actor(session, actor_id))
    with pytest.raises(Exception):
        _sign(session, actor_id, unsigned_run)


def test_run_finishing_after_withdrawal_stays_invalidated(db):
    session, actor_id, dataset_id = db
    in_flight = _run(session, actor_id, dataset_id, 'in flight run')
    job = claim(session)
    assert job is not None and job[0] == in_flight
    _withdraw(session, actor_id, 'RA-H02')
    execute(job, session)
    with session() as current:
        run = current.get(Run, in_flight)
        assert run.status == RunStatus.INVALIDATED
        assert run.invalidated_scene == 'RA-H02'
        assert run.result is None


def test_withdrawal_is_admin_only_and_not_repeatable(db):
    from fastapi import HTTPException
    session, actor_id, dataset_id = db
    with session() as current:
        viewer = current.query(Account).filter(Account.role == Role.VIEWER).one()
        with pytest.raises(HTTPException) as denied:
            withdrawals.withdraw(current, WithdrawalCreate(scene_id='RA-H01', note='x'), viewer)
        assert denied.value.status_code == 403
    _withdraw(session, actor_id, 'RA-H01')
    with session() as current:
        with pytest.raises(HTTPException) as duplicate:
            withdrawals.withdraw(current, WithdrawalCreate(scene_id='RA-H01', note='x'),
                                 _actor(session, actor_id))
        assert duplicate.value.status_code == 409
        with pytest.raises(LookupError):
            withdrawals.withdraw(current, WithdrawalCreate(scene_id='RA-NOPE', note='x'),
                                 _actor(session, actor_id))


def test_fully_withdrawn_ledger_cannot_start_a_new_run(db):
    session, actor_id, dataset_id = db
    for scene in sorted({row['scene_id'] for row in demo_rows()}):
        _withdraw(session, actor_id, scene)
    with session() as current:
        with pytest.raises(ValueError):
            runs.create_run(current, RunCreate(label='empty run', dataset_id=dataset_id, settings={}),
                            _actor(session, actor_id))


def test_baseline_demo_still_matches_published_numbers():
    result = analyze(demo_rows(), {})
    assert result['metrics']['P50 留出 Pinball'] == 2.950420
    assert result['metrics']['P90 留出 Pinball'] == 1.996761
    assert result['metrics']['P50 常量 Pinball'] == 12.839357
    assert result['metrics']['P90 常量 Pinball'] == 6.453071
    assert result['metrics']['已分配镜头数'] == 2
    assert result['metrics']['本班已预留分钟'] == 166
    assert 'shift_suspended' not in result


def test_retrain_prefers_a_ledger_that_still_has_history(db):
    session, actor_id, dataset_id = db
    with session() as current:
        # A newer snapshot that is only pending shots must not become the retrain source.
        from src.models.dataset import Dataset
        pending = [row for row in demo_rows() if row['split'] == 'pending']
        current.add(Dataset(name='pending only', checksum='x', rows=pending, created_by=actor_id))
        current.commit()
    _withdraw(session, actor_id, 'RA-H01')
    with session() as current:
        retrain = current.query(Run).filter(Run.label.like('%重训%')).one()
        assert retrain.dataset_id == dataset_id


def test_new_run_on_a_redacted_ledger_suspends_the_queue(db):
    session, actor_id, dataset_id = db
    for scene in [f'RA-H{n:02d}' for n in range(3, 19)]:
        _withdraw(session, actor_id, scene)
    run_id = _run(session, actor_id, dataset_id, 'after redaction')
    _compute_all(session)
    with session() as current:
        run = current.get(Run, run_id)
        assert run.status == RunStatus.COMPLETED
        assert run.result['shift_suspended'] is True
        assert run.result['tables'][0]['rows'] == []
