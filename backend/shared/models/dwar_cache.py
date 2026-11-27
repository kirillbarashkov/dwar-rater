from datetime import datetime

from shared.models import db


class DwarCache(db.Model):
    """Кэш страниц предметов dwar.ru — источник справочной коллекции
    `dwar_catalog` для RAG.

    ## Что это за id

    У dwar.ru ДВА разных идентификатора, и их нельзя путать:

    * `artikul_id` — **шаблон** предмета в каталоге (то, что краулер
      обходит). Именно он отдаёт полный набор полей предмета в
      `art_alt["AA_<id>"]`.
    * `artifact_id` — **экземпляр**: конкретная вещь у конкретного игрока
      (она же `AA_<id>` в `art_alt` персонажа). На странице экземпляра
      лежит ссылка `artifact_info.php?artikul_id=...&as_enchant_for_artifact_id=...`,
      то есть шаблон известен.

    Проверено на живых страницах: `artifact_info.php?artikul_id=37577`
    отдаёт блок `AA_37577` с полями предмета, а `?id=37577` — «Артефакт
    не найден!».

    ## Границы id-пространства

    id шаблонов идут подряд, но **слоты чередуются**: в окне
    37570–37600 только 3 из 20 соседних пар имеют одинаковый слот.
    Поэтому обход «слот по id±N» невозможен — краулер обходит
    пространство id целиком и фильтрует по `slot_type`.

    Пустые id (предмета нет) отдают HTTP 200 с текстом
    «Артефакт не найден!», а НЕ 404 — стоп-сигналом служит длина
    непрерывного пробела, а не код ответа.
    """

    __tablename__ = 'dwar_cache'

    id = db.Column(db.Integer, primary_key=True)

    # Идентификация предмета
    # Внешний id шаблона предмета в каталоге dwar.ru (artikul_id).
    external_id = db.Column(db.Integer, nullable=False, index=True)
    url = db.Column(db.String(500), nullable=False, unique=True)
    # Слот предмета: 'Кираса', 'Шлем', 'Обувь', ... (поле kind в JSON)
    slot_type = db.Column(db.String(50), index=True)
    # Числовой код слота (kind_id): Кираса=20, Поножи=6, Основное=10.
    # Полезен для группировки и для проверки, что слот не сменился.
    slot_kind_id = db.Column(db.Integer, nullable=True)

    # Контент
    http_code = db.Column(db.Integer, nullable=False, default=0)
    title = db.Column(db.String(255), default='')
    # Код качества '0'..'7' — как в processor.QUALITY_MAP.
    quality = db.Column(db.String(10), default='')
    # Стиль боя (trend): 'Универсал', 'Костолом', ...
    trend = db.Column(db.String(50), default='')
    set_name = db.Column(db.String(100), default='')
    # Уровень закалки +1..+15. NULL — предмет не закалён.
    # НЕ путать с «Требуемый уровень» (lev) — это другое поле.
    enchantment_level = db.Column(db.Integer, nullable=True)
    # Требуемый уровень персонажа для надевания (поле lev в JSON).
    required_level = db.Column(db.Integer, nullable=True)
    # Структурированные данные предмета: skills, set, price, profession…
    parsed_data = db.Column(db.JSON, default=dict)

    # Crawler-мета
    # 'seed' | 'walk_up' | 'walk_down'
    discovered_via = db.Column(db.String(20), default='seed')
    depth_from_seed = db.Column(db.Integer, default=0)
    fetched_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow,
                            onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_dwar_cache_slot_id', 'slot_type', 'external_id'),
    )

    def __repr__(self):
        return f'<DwarCache {self.slot_type}#{self.external_id}>'

    def to_dict(self):
        return {
            'id': self.id,
            'external_id': self.external_id,
            'url': self.url,
            'slot_type': self.slot_type,
            'slot_kind_id': self.slot_kind_id,
            'http_code': self.http_code,
            'title': self.title,
            'quality': self.quality,
            'trend': self.trend,
            'set_name': self.set_name,
            'enchantment_level': self.enchantment_level,
            'required_level': self.required_level,
            'parsed_data': self.parsed_data or {},
            'discovered_via': self.discovered_via,
            'depth_from_seed': self.depth_from_seed,
            'fetched_at': self.fetched_at.isoformat() if self.fetched_at else None,
        }
