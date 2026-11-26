# Миграция MSPShield на новую VM

Подготовка переноса всех сервисов без логов/истории monitoring: [минимальный комплект и проверки](MINIMAL_MIGRATION.md).
Пошагово: [создание и проверка зашифрованного комплекта, перенос и откат](BACKUP_RUNBOOK_RU.md).
Результаты: [бэкап и пробное восстановление 26.11.2026](BACKUP_DRILL_2026-11-26.md).
Фактическое обследование Cloud.ru: [26.11.2026, сервисы и размеры](VM_INVENTORY_2026-11-26.md).
Read-only сбор фактов на VM: `sudo python3 inventory_vm.py` (JSON хранить вне Git).

Перед запуском: [`../docs/deployment/SERVICE_MAP.md`](../docs/deployment/SERVICE_MAP.md). Скрипт ниже покрывает основной Compose и MAX; Matrix/MAS/PostgreSQL и другие отдельные сервисы требуют собственных consistent backup/restore. Общий архив `/opt` это не заменяет.

## Принципы

- переносим данные и отдельно проверенные session artifacts, а не старые `.env`;
- SSH host key сверяем через console/provider metadata; `StrictHostKeyChecking=no` запрещён;
- DNS переключаем только после health, alert и restore gates;
- snapshot не заменяет clean-room restore.

## Артефакты

| Файл | Источник | Восстановление |
|---|---|---|
| `mongodump.archive.gz` | логический dump Mongo | `mongorestore --drop` |
| `vaultwarden-data.tar.gz` | остановленный writer volume | Docker volume |
| `stalwart-etc.tar.gz` | mail config/domain/DKIM | Docker volume |
| `stalwart-data.tar.gz` | mail data | Docker volume |
| `max-session.tar.gz` | остановленный max-alerter | bind directory |

Архивы создаёт `migration/restic-backup.sh`. Raw live-copy `/var/lib/docker/volumes` не используется.

## Новая VM

1. Deploy кода.
2. Создать новые `backend/.env`, `deploy/yandex/.env`, `monitoring/.env`.
3. `bash scripts/deployment/preflight.sh --fix`.
4. Загрузить только перечисленные артефакты в `/tmp/migration`.
5. Запустить:

```bash
sudo /tmp/migration/restore-on-vm.sh
```

## Gate DNS switch

- [ ] backend, Prometheus, Alertmanager и MAX health зелёные;
- [ ] Mongo count и выборочные записи проверены;
- [ ] Vaultwarden login проверен;
- [ ] Stalwart домен/ящик/DKIM проверены, если mail profile включён;
- [ ] `max_alerter.auth` возвращает 0 без `--authorize`;
- [ ] P1 доставлен в MAX и Postbox email;
- [ ] новый restic snapshot создан;
- [ ] файл восстановлен в clean target, RTO/RPO записаны;
- [ ] внешний scan не показывает internal ports.

Если MAX session не принимается, только оператор выполняет:

```bash
sudo docker exec -it msp-max-alerter python -m max_alerter.auth --authorize
```

Старую VM держать выключенной до завершения периода наблюдения; удалять после подтверждённого backup новой среды.


## Журнал выполнения (28.09.2026)

- Перенесено успешно: Mongo (`mongorestore --drop`), `vaultwarden-data`, `stalwart-etc` + `stalwart-data`, `max-session`.
- Исторический обход: ранее требовалась плоская раскладка; текущий `find_artifact()` поддерживает `MIGRATION_DIR`, его `volumes/` и вложенный `opt/msp-backups/current{/volumes}`. Для однозначной приёмки рекомендуется плоский проверенный комплект:

  ```text
  /tmp/migration/mongodump.archive.gz
  /tmp/migration/vaultwarden-data.tar.gz
  /tmp/migration/stalwart-etc.tar.gz
  /tmp/migration/stalwart-data.tar.gz
  /tmp/migration/max-session.tar.gz
  ```

  В полном ките бэкапа файлы лежат в `opt/msp-backups/current/` и `.../volumes/` — перед запуском скопировать плоско (из root-only каталогов — только `sudo sh -c 'cp ...'`: glob в пользовательском шелле не раскроется).
- Напоминание: пустой том `stalwart-data` = Stalwart в bootstrap-режиме (конфиг хранится внутри RocksDB); восстанавливать оба тома.
- После восстановления: `sudo docker compose --profile mail up -d stalwart` и проверка отсутствия «bootstrap mode» в логе.
