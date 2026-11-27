#!/usr/bin/env bash
# Реальная индексация RAG-индекса (нужна настоящая модель bge-m3).
#
# Зачем скрипт: фоновая авто-ингестия в dev выключена намеренно
# (RAG_INGESTION_ENABLED=false) — базовый backend-образ не содержит
# torch/sentence-transformers, а модель весит ~1.9 ГБ RAM. Индексация
# запускается явно, в отдельном ML-образе, и только на то, что нужно.
#
# Что делает:
#   1. Собирает ML-образ, если его нет или исходники изменились.
#   2. Поднимает контейнер с РАБОЧИМ деревом backend (не запечённым кодом).
#   3. Выполняет `python -m cli rag backfill` с правильным DATABASE_URL.
#
# Usage:
#   bash scripts/rag_index.sh                      # все коллекции
#   bash scripts/rag_index.sh --collection game_rule
#   bash scripts/rag_index.sh --dry-run
#   bash scripts/rag_index.sh --stats              # только показать индекс
#
# Модель живёт в томе ml_models — между прогонами не перекачивается.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO_DIR="$(pwd)"

if [[ ! -f .env ]]; then
  echo "error: .env не найден — запускай из корня репозитория" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1091
. ./.env
set +a

ML_IMAGE="dwar-rater-backend-ml:latest"
MODEL_VOLUME="ml_models"

COLLECTION="all"
DRY_RUN=""
STATS_ONLY=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --collection) COLLECTION="${2:-all}"; shift 2 ;;
    --dry-run)    DRY_RUN="--dry-run"; shift ;;
    --stats)      STATS_ONLY="1"; shift ;;
    -h|--help)    sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "error: неизвестный аргумент '$1'" >&2; exit 1 ;;
  esac
done

# --- образ ---
if ! docker image inspect "$ML_IMAGE" >/dev/null 2>&1; then
  echo "=== Сборка ML-образа (первый раз — долго, ~3 мин на torch) ==="
  docker build -f backend/Dockerfile.ml -t "$ML_IMAGE" backend
else
  echo "=== ML-образ на месте: $ML_IMAGE ==="
fi

docker volume create "$MODEL_VOLUME" >/dev/null

# --- команда внутри контейнера ---
if [[ -n "$STATS_ONLY" ]]; then
  CMD="python -m cli rag stats"
elif [[ "$COLLECTION" == "all" ]]; then
  CMD="python -m cli rag backfill ${DRY_RUN}"
else
  CMD="python -m cli rag backfill --collection ${COLLECTION} ${DRY_RUN}"
fi

# Рабочее дерево монтируется целиком: образ содержит ЗАПЕЧЁННЫЙ код, и правки
# в него не попадают (та же ловушка, что с тестами). Монтировать :ro нельзя —
# приложение пишет логи рядом с кодом и падает с OSError.
docker run --rm \
  -v "${MODEL_VOLUME}:/models" \
  -v "${REPO_DIR}/backend:/app:rw" \
  -e HF_HOME=/models \
  -e EMBEDDING_LOAD_MODE=eager \
  -e "DATABASE_URL=postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@postgres:5432/dwar_rater" \
  --network dwar-rater_default \
  --entrypoint sh "$ML_IMAGE" \
  -c "cd /app && ${CMD}"
