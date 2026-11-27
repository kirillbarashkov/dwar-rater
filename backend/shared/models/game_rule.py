from datetime import datetime

from shared.models import db


class GameRule(db.Model):
    """Правило игры — публичный справочный документ для RAG.

    Заполняется вручную (CLI seed_rag_bootstrap.py): 30–50 правил о слотах,
    сетах, качествах, рунах, медалях. Внешние источники сюда не попадают —
    исторические рекомендации строятся на данных самого проекта.
    """

    __tablename__ = 'game_rule'

    id = db.Column(db.Integer, primary_key=True)
    # 'set' | 'quality' | 'rune' | 'medal' | 'general'
    category = db.Column(db.String(50), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    # Структурированные атрибуты правила (например {'slots': [...]}).
    extra = db.Column(db.JSON, nullable=True)
    source_url = db.Column(db.String(500), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<GameRule {self.category}:{self.title}>'

    def to_dict(self):
        return {
            'id': self.id,
            'category': self.category,
            'title': self.title,
            'content': self.content,
            'extra': self.extra or {},
            'source_url': self.source_url,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class ReferenceBuild(db.Model):
    """Эталонный билд персонажа — публичный справочный документ для RAG.

    Описывает проверенную сборку: какие сеты, какие статы, какой порядок
    прокачки. Используется как «образец», к которому сравнивается текущий
    персонаж при построении трека улучшения.
    """

    __tablename__ = 'reference_build'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    # 'warrior' | 'mage' | 'archer' | 'hybrid'
    category = db.Column(db.String(50), nullable=True, index=True)
    # Ключевые характеристики билда: {'Сила': 120, 'Ловкость': 60, ...}
    stats = db.Column(db.JSON, nullable=True)
    # Сеты и предметы билда: [{'slot': 'Кираса', 'title': '...'}]
    equipment = db.Column(db.JSON, nullable=True)
    # Порядок прокачки: ['уровень 1-10: набить Силу', ...]
    progression = db.Column(db.JSON, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<ReferenceBuild {self.name}>'

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'category': self.category,
            'stats': self.stats or {},
            'equipment': self.equipment or [],
            'progression': self.progression or [],
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
