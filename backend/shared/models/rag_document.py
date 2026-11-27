from datetime import datetime

from pgvector.sqlalchemy import Vector
from shared.models import db

# BAAI/bge-m3 → 1024 измерения. Значение зашито в миграции 019
# (rag_document.embedding — vector(1024)) и в shared.config.Config.EMBEDDING_DIM.
# При смене модели нужна новая миграция: ALTER COLUMN ... TYPE vector(N).
EMBEDDING_DIM = 1024


class RagDocument(db.Model):
    __tablename__ = 'rag_document'

    id = db.Column(db.Integer, primary_key=True)

    # Идентификация источника
    collection = db.Column(db.String(50), nullable=False, index=True)
    # 'character_snapshot' | 'improvement_track' | 'snapshot_equipment'
    # | 'game_rule' | 'reference_build' | 'dwar_catalog' | 'skill'
    source_id = db.Column(db.Integer, nullable=True, index=True)
    user_id = db.Column(db.Integer, nullable=True, index=True)
    # Privacy: user_id IS NULL → документ публичный (game_rule, dwar_catalog).
    # Персональные чанки (экипировка снапшота) всегда is_public=False.
    is_public = db.Column(db.Boolean, nullable=False, default=True, index=True)

    # Контент
    chunk_text = db.Column(db.Text, nullable=False)
    chunk_meta = db.Column(db.JSON, nullable=True)
    # Примеры meta:
    #   snapshot_equipment: {slot, sub_kind, title, quality, set_name, star_level, level}
    #   improvement_track: {character_nick, total_progress, has_equipment_changes}
    #   character_snapshot: {nick, race, rank, level_bucket, main_stat_profile}

    # Embedding
    embedding = db.Column(Vector(EMBEDDING_DIM), nullable=False)
    embedding_model = db.Column(db.String(100), nullable=False)
    embedded_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Служебное
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<RagDocument {self.collection}#{self.source_id}>'

    def to_dict(self, include_embedding=False):
        data = {
            'id': self.id,
            'collection': self.collection,
            'source_id': self.source_id,
            'user_id': self.user_id,
            'is_public': self.is_public,
            'chunk_text': self.chunk_text,
            'chunk_meta': self.chunk_meta or {},
            'embedding_model': self.embedding_model,
            'embedded_at': self.embedded_at.isoformat() if self.embedded_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
        if include_embedding:
            data['embedding'] = list(self.embedding) if self.embedding else None
        return data
