from datetime import datetime

from shared.models import db


class ParserSignal(db.Model):
    """Структурированный сигнал о недостатке данных при разборе персонажа.

    Сигналы копятся по стабильному `code` + `fingerprint`: один и тот же дефект
    парсера на разных персонажах агрегируется в одну запись с растущим
    `occurrences`, а не плодит тысячу строк. `resolved_at` заполняется, когда
    парсер починен и подтверждён серией чистых повторных разборов.
    """

    __tablename__ = 'parser_signal'

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, nullable=True, index=True)
    equipment_item_id = db.Column(db.Integer, nullable=True)
    artifact_id = db.Column(db.String(20), nullable=True)
    # 'info' | 'warning' | 'error'
    severity = db.Column(db.String(20), nullable=False, index=True)
    # 'equipment' | 'stats' | 'medal' | 'artifact' | 'html' | 'profile'
    category = db.Column(db.String(50), nullable=False)
    # Стабильный машинный код, например 'EQUIPMENT_KIND_UNKNOWN'
    code = db.Column(db.String(100), nullable=False, index=True)
    message = db.Column(db.Text, nullable=True)
    payload = db.Column(db.JSON, nullable=True)
    source_url = db.Column(db.String(500), nullable=True)
    user_id = db.Column(db.Integer, nullable=True)
    # Хэш контекста дефекта: отличает разные вхождения одного кода
    # (например, разные слоты с одинаковой ошибкой разбора).
    fingerprint = db.Column(db.String(64), nullable=False, index=True)
    occurrences = db.Column(db.Integer, nullable=False, default=1)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    resolved_in_parser_version = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<ParserSignal {self.code} x{self.occurrences}>'

    @property
    def is_resolved(self):
        return self.resolved_at is not None

    def to_dict(self):
        return {
            'id': self.id,
            'snapshot_id': self.snapshot_id,
            'severity': self.severity,
            'category': self.category,
            'code': self.code,
            'message': self.message,
            'payload': self.payload or {},
            'source_url': self.source_url,
            'fingerprint': self.fingerprint,
            'occurrences': self.occurrences,
            'last_seen_at': self.last_seen_at.isoformat() if self.last_seen_at else None,
            'resolved_at': self.resolved_at.isoformat() if self.resolved_at else None,
            'resolved_in_parser_version': self.resolved_in_parser_version,
            'is_resolved': self.is_resolved,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
