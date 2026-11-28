from sqlalchemy import inspect, text

from src.config.database import Base, engine
from src.models import account, audit, dataset, review, run, scene  # noqa: F401


LEGACY_COLUMNS = {
    'analysis_runs': {
        'completed_at': 'VARCHAR(32)',
        'invalidated_at': 'VARCHAR(32)',
        'invalidated_scene': 'VARCHAR(64)',
        'enforce_minimums': 'BOOLEAN DEFAULT FALSE',
        'scenes': 'JSON',
    },
    'audit_events': {
        'subject': 'VARCHAR(64)',
    },
}


def add_missing_columns():
    """Add columns introduced after the v1 schema to volumes created earlier."""
    inspector = inspect(engine)
    for table, columns in LEGACY_COLUMNS.items():
        existing = {column['name'] for column in inspector.get_columns(table)}
        for name, kind in columns.items():
            if name not in existing:
                with engine.begin() as connection:
                    connection.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {kind}'))


def bootstrap():
    Base.metadata.create_all(engine)
    add_missing_columns()
