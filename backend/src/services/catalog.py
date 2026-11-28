"""Keep ledger snapshots free of borrowed scenes whose consent was withdrawn."""

import hashlib
import json

from sqlalchemy import select

from src.domain.project import normalize_rows, SPEC
from src.models.dataset import Dataset
from src.models.scene import SceneWithdrawal
from src.services.audit import record
from src.utils.csv_files import read_rows


def checksum_of(rows: list[dict]) -> str:
    encoded = json.dumps(rows, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def withdrawn_scene_ids(session) -> set[str]:
    return set(session.scalars(select(SceneWithdrawal.scene_id)))


def scene_key(row) -> str | None:
    value = row.get("scene_id") if isinstance(row, dict) else None
    return value.strip() if isinstance(value, str) else None


def retain_authorized(session, rows: list[dict]) -> tuple[list[dict], list[str]]:
    """Drop every shot of a withdrawn scene before the ledger is stored."""
    withdrawn = withdrawn_scene_ids(session)
    if not withdrawn:
        return rows, []
    kept, excluded = [], set()
    for row in rows:
        scene = scene_key(row)
        if scene in withdrawn:
            excluded.add(scene)
        else:
            kept.append(row)
    return kept, sorted(excluded)


def overview(dataset, excluded_scenes: list[str] | None = None):
    return {'id': dataset.id, 'name': dataset.name, 'checksum': dataset.checksum,
            'count': len(dataset.rows), 'excluded_scenes': excluded_scenes or []}


def list_datasets(session):
    return [overview(dataset) for dataset in session.scalars(select(Dataset).order_by(Dataset.id.desc()))]


def get_dataset(session, dataset_id):
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise LookupError('找不到来源台账')
    return dataset


def add_dataset(session, name, rows, owner):
    rows, _ = retain_authorized(session, rows)
    if not rows:
        raise ValueError('台账中的场次均已撤回授权，补传旧表不能恢复。')
    normalized = normalize_rows(rows)
    dataset = Dataset(name=name, rows=normalized, checksum=checksum_of(normalized), created_by=owner)
    session.add(dataset)
    session.flush()
    return dataset


def import_dataset(session, payload, owner):
    rows, excluded = retain_authorized(session, read_rows(payload.csv, SPEC['columns']))
    dataset = add_dataset(session, payload.name, rows, owner)
    record(session, 'dataset.reimported' if excluded else 'dataset.imported', dataset.id, owner)
    session.commit()
    return overview(dataset, excluded)


def purge_scene(session, scene_id: str):
    """Remove a scene from every stored ledger snapshot."""
    touched = []
    for dataset in session.scalars(select(Dataset).order_by(Dataset.id)):
        rows = dataset.rows or []
        kept = [row for row in rows if scene_key(row) != scene_id]
        if len(kept) == len(rows):
            continue
        dataset.rows = kept
        dataset.checksum = checksum_of(kept)
        touched.append(dataset)
        record(session, 'dataset.redacted', dataset.id)
    return touched
