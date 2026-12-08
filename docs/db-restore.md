# Восстановление базы KumaFlow Brain (локально)

Коротко: **сначала остановить всех писателей, потом restore, потом
`docker compose up` — схема догонится сама.**

## Где бэкапы

Сервис `backup` в `docker-compose.yml` каждую ночь в 03:00 делает
`pg_dump | gzip` в `./backups` и хранит 14 последних файлов:

```bash
ls -lt backups | head
```

## Сделать бэкап перед экспериментами

```bash
# custom format (-Fc): pg_restore умеет --clean --if-exists и параллельность
docker compose exec -T postgres pg_dump -U kumaflow -d kumaflow -Fc \
  > backups/manual-$(date +%Y%m%d-%H%M).dump

# или SQL + gzip
docker compose exec -T postgres pg_dump -U kumaflow -d kumaflow \
  | gzip > backups/manual.sql.gz
```

PowerShell: `>` работает для вывода, но `<` для restore нет (см. ниже).

## Восстановление

### 1. Остановить всё, что пишет в БД

```bash
docker compose stop backend worker worker-audio worker-clap scheduler
```

Без этого restore повиснет на блокировках, а фоновые задания успеют
дописать данные поверх восстановленных.

### 2. Влить дамп

```bash
# custom format
docker compose exec -T postgres pg_restore -U kumaflow -d kumaflow \
  --clean --if-exists --no-owner < backups/....dump

# SQL
gunzip -c backups/....sql.gz | docker compose exec -T postgres psql -U kumaflow -d kumaflow
```

PowerShell не умеет `<`. Для бинарного дампа:

```powershell
cmd /c "docker compose exec -T postgres pg_restore -U kumaflow -d kumaflow --clean --if-exists --no-owner < backups\....dump"
```

Для SQL можно через пайп:

```powershell
docker compose exec -T postgres psql -U kumaflow -d kumaflow < backups\....sql
```

### 3. Поднять backend и воркеры

```bash
docker compose up -d
```

`init_db()` при старте сам догоняет схему: `create_all` +
`schema_patch.ensure_columns/ensure_indexes` (идемпотентно), alembic, если есть
версии, и бэкфиллы (канон жанров и т.п.). Дамп со старой схемой — нормален.

### 4. Redis (если нужно)

Живые слоты волны и кеши протухают сами (TTL). Если после restore видно
треки, которых уже нет в БД, можно очистить Redis:

```bash
docker compose exec redis redis-cli FLUSHDB
```

**Внимание:** `FLUSHDB` удалит и очередь RQ (задачи в ожидании/работе).
Делать только если этими задачами можно пожертвовать.

## Проверка после восстановления

```bash
curl http://localhost:8000/api/health
curl http://localhost:8000/api/version    # версия должна совпадать с образом
```

- `select count(*) from tracks; select count(*) from play_events;`
- веб-логин открывается, «Моя волна» отдаёт треки, «Сейчас играет» обновляется.

## Грабли

- **Не восстанавливать дамп на работающий backend.** DDL и фоновые задачи
  пишут параллельно — получится смесь двух состояний.
- Пароль Postgres помнит `pgdata`: после смены `POSTGRES_PASSWORD` в compose
  нужен `ALTER USER` на живой БД или новый volume.
- Дамп с другого сервера несёт чужие `app_settings`: после restore проверь
  Настройки → Медиа-сервер, URL/логин/токены и часовой пояс.
- `docker compose down -v` **удаляет pgdata**. Только когда реально нужна
  чистая БД.
- Дампы не коммитить в git (`backups/` не для репозитория).
- Локальная разработка без Docker: тесты поднимают временный SQLite сами
  (`server/tests/conftest.py`), для них restore не нужен. Если
  `DB_URL_OVERRIDE=sqlite:///файл`, проще удалить файл — `init_db` создаст заново.
