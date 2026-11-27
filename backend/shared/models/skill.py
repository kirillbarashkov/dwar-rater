from datetime import datetime

from shared.models import db


class Skill(db.Model):
    """Типизированный навык-сценарий (Skills-as-Scenarios).

    Навык — это переиспользуемый сценарий анализа: JSON-схемы входа/выхода,
    шаблон промпта, перечень RAG-коллекций для контекста. Иерархия — через
    parent_id (навык-наследник переиспользует коллекции и промпт родителя).
    """

    __tablename__ = 'skill'

    id = db.Column(db.Integer, primary_key=True)
    # Иерархия навыков: parent_id → skill.id (FK добавляет миграция 021).
    # Без FK relationship('Skill') не может определить join condition.
    parent_id = db.Column(db.Integer, db.ForeignKey('skill.id'), nullable=True, index=True)
    slug = db.Column(db.String(100), nullable=False, unique=True, index=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    input_schema = db.Column(db.JSON, nullable=False)
    output_schema = db.Column(db.JSON, nullable=False)
    prompt_template = db.Column(db.Text, nullable=False)
    fallback_template = db.Column(db.Text, nullable=True)
    rag_collections = db.Column(db.JSON, nullable=True)
    rag_top_k = db.Column(db.Integer, nullable=True, default=20)
    is_system = db.Column(db.Boolean, nullable=False, default=False)
    # Публичный навык виден всем; но публикация требует одобрения админа.
    is_public = db.Column(db.Boolean, nullable=False, default=False)
    approved_by_admin = db.Column(db.Boolean, nullable=False, default=False)
    author_user_id = db.Column(db.Integer, nullable=True, index=True)
    run_count = db.Column(db.Integer, nullable=False, default=0)
    avg_rating = db.Column(db.Float, nullable=False, default=0.0)
    rating_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    parent = db.relationship('Skill', remote_side=[id], backref='children')

    def __repr__(self):
        return f'<Skill {self.slug}>'

    def to_dict(self, include_schemas=True):
        data = {
            'id': self.id,
            'parent_id': self.parent_id,
            'slug': self.slug,
            'name': self.name,
            'description': self.description,
            'rag_collections': self.rag_collections or [],
            'rag_top_k': self.rag_top_k,
            'is_system': self.is_system,
            'is_public': self.is_public,
            'approved_by_admin': self.approved_by_admin,
            'author_user_id': self.author_user_id,
            'run_count': self.run_count,
            'avg_rating': self.avg_rating,
            'rating_count': self.rating_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_schemas:
            data['input_schema'] = self.input_schema
            data['output_schema'] = self.output_schema
        return data


class SkillRun(db.Model):
    """Один запуск навыка: вход, выход, использованные RAG-ссылки, оценка."""

    __tablename__ = 'skill_run'

    id = db.Column(db.Integer, primary_key=True)
    # FK → skill.id (добавляет миграция 021). Без него relationship('Skill')
    # не может определить join condition — NoForeignKeysError при маппинге.
    skill_id = db.Column(db.Integer, db.ForeignKey('skill.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    input_data = db.Column(db.JSON, nullable=False)
    output_data = db.Column(db.JSON, nullable=False)
    rag_refs = db.Column(db.JSON, nullable=True)
    rag_meta = db.Column(db.JSON, nullable=True)
    parser_signals = db.Column(db.JSON, nullable=True)
    user_rating = db.Column(db.Integer, nullable=True)
    user_feedback = db.Column(db.Text, nullable=True)
    was_helpful = db.Column(db.Boolean, nullable=True)
    resulted_in_track_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    skill = db.relationship('Skill', backref='runs')

    def __repr__(self):
        return f'<SkillRun skill={self.skill_id} user={self.user_id}>'

    def to_dict(self):
        return {
            'id': self.id,
            'skill_id': self.skill_id,
            'user_id': self.user_id,
            'input_data': self.input_data,
            'output_data': self.output_data,
            'rag_refs': self.rag_refs or [],
            'rag_meta': self.rag_meta or {},
            'parser_signals': self.parser_signals or [],
            'user_rating': self.user_rating,
            'user_feedback': self.user_feedback,
            'was_helpful': self.was_helpful,
            'resulted_in_track_id': self.resulted_in_track_id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
