# Образ для реальной RAG-ингестии: backend + ML-стек (CPU-only torch).
#
# Зачем отдельный образ: базовый backend-образ НАМЕРЕННО не содержит
# torch/sentence-transformers — тяжёлый ML-стек (~200 МБ, ~3 мин установки)
# не должен замедлять каждый CI-прогон. Но для реальной индексации модель
# нужна.
#
# Собирается поверх dwar-rater-backend:latest, поэтому код приложения в нём
# запечён на момент сборки. Для работы с актуальным деревом монтируй
# backend внутрь: -v "$(pwd)/backend:/app:rw" и выполняй `cd /app`
# (см. scripts/rag_index.sh — он делает именно так).
#
# Сборка:
#   docker build -f backend/Dockerfile.ml -t dwar-rater-backend-ml:latest backend
FROM dwar-rater-backend:latest

USER root
RUN pip install --no-cache-dir -r /app/requirements-ml.txt
USER app

WORKDIR /app
CMD ["python", "-m", "cli", "rag", "stats"]
