from src.models.audit import Audit
from src.utils.time import utc_stamp


def record(session, action, object_id, actor_id=None, subject=None):
    session.add(Audit(action=action, object_id=object_id, actor_id=actor_id,
                      subject=subject, created_at=utc_stamp()))
