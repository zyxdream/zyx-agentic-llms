"""Cheap conditional-polling revisions for the run progress endpoint."""
import hashlib

from sqlalchemy import func

from backend.database import db
from backend.models import AgentArtifact, AgentStep
from backend.util import workspace_service as service


def revision(row):
    """Digest every mutable value the progress payload exposes.

    Live writes touch only the running step's ``summary_json`` (not its
    ``updated_at``), so the running-step digest is part of the revision.
    """
    step_max, step_count = (db.session.query(func.max(AgentStep.updated_at), func.count(AgentStep.id))
                            .filter(AgentStep.run_id == row.id).one())
    live = (db.session.query(AgentStep.summary_json)
            .filter(AgentStep.run_id == row.id, AgentStep.state == 'running')
            .order_by(AgentStep.sequence.desc()).first())
    artifact_count, artifact_max = (db.session.query(func.count(AgentArtifact.id), func.max(AgentArtifact.created_at))
                                    .filter(AgentArtifact.run_id == row.id).one())
    live_digest = hashlib.sha256((live[0] if live and live[0] else '').encode()).hexdigest() if live else None
    material = [
        row.status, row.phase, row.error_message,
        row.updated_at.isoformat() if row.updated_at else None,
        step_max.isoformat() if step_max else None, int(step_count or 0),
        live_digest,
        int(artifact_count or 0),
        artifact_max.isoformat() if artifact_max else None,
    ]
    return hashlib.sha256(service.encode(material).encode()).hexdigest()[:16]
