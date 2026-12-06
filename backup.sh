#!/usr/bin/env bash
# Резервная копия: пользователи, журнал разборов, фрагменты с векторами, сценарии и учётные данные n8n (одна база) и настройки.
# Правило 3-2-1: 3 копии, 2 носителя, 1 вне сервера. В копии тексты кода из чужих репозиториев и в .env ключи:
# храните копии закрытыми и зашифрованными. Не удаляйте оригиналы, пока восстановление не проверено.
# Ночной запуск по cron (пример): 30 3 * * * cd /opt/repo-xray && bash backup.sh >> backup.log 2>&1
set -euo pipefail
umask 077
cd "$(dirname "$0")"
[ -f .env ] || { echo "нет файла .env рядом со скриптом"; exit 1; }
set -a; . ./.env; set +a
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="${BACKUP_DIR:-./backups}"
mkdir -p "$OUT"
docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" | gzip > "$OUT/db_${STAMP}.sql.gz"
tar czf "$OUT/config_${STAMP}.tar.gz" .env docker-compose.yml init.sql xray.Dockerfile service.py core.py xray_n8n.json
ls -lh "$OUT"/*"${STAMP}"*
echo "Готово. Скопируйте файлы из $OUT на второй носитель и вне сервера, затем проверьте восстановление на тестовой машине."
