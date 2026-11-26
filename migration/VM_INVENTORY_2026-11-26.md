# Cloud.ru: подготовка миграции, 26.11.2026

[← Миграция](README.md) · [Состав и приёмка комплекта](MINIMAL_MIGRATION.md)

Это обследование **до копирования**. Результат последующего бэкапа и испытания — в [отчёте восстановления](BACKUP_DRILL_2026-11-26.md).

## Доступ и идентичность

SSH `ubuntu@10.9.0.1` через AmneziaWG проверен. Hostname остался `msp-cloud-vm`.
По сообщению оператора новая VM: `msp-cloud-vm-prod`, ID `61f1538e-ec4f-43f4-9a3d-162e6fc428f8`,
публичный IP `45.132.176.118`; старая VM с `.143` в error. Cloud API в этой проверке не использовался.
Из VM DNS для apex, `m`, `bastion` всё ещё возвращает `45.132.176.143`.
DNS/PTR и старую VM не меняли. Требуются отдельное переключение DNS и проверка PTR новым операторским change.

Ubuntu 22.04.5 LTS; Docker 29.8.2; Compose 5.6.0. RAM 4,10 GB, swap 4,29 GB.
Корневой диск 40 GiB, занято около 31 GiB, доступно около 7 GiB.

## Фактические сервисы

22 контейнера, все running: backend, Mongo, Stalwart, Vaultwarden; Prometheus,
Grafana, Alertmanager, MAX alerter, Matrix alerter, node-exporter, cAdvisor,
blackbox; Synapse, Synapse PostgreSQL, Element; MAS, MAS PostgreSQL;
LiveKit, lk-jwt, Element Call; Prosody; ntfy.

Matrix alerter **unhealthy**, последние пять healthcheck завершились exit 1.
Причина пока не установлена; устаревший DNS — проверяемая гипотеза, не доказанный диагноз.
Остальные настроенные container healthchecks успешны; running без healthcheck не означает прикладную проверку.
Активны host-службы Caddy, coturn, matrix-invite, xmpp-invite, Docker.
Failed systemd units не обнаружены. Есть backup-calendar.timer; restic timer в списке не найден.
Loki/Wazuh в Docker inventory этой VM не обнаружены.

## Измеренные данные

Размеры на диске, если не указано иное; live-замеры не являются согласованным бэкапом.

| Объект | Размер | Решение |
|---|---:|---|
| Synapse PostgreSQL, pg_database_size | 24 861 719 B | Native dump |
| MAS PostgreSQL, pg_database_size | 19 471 383 B | Native dump |
| Synapse pg_dump -Fc, поток посчитан и отброшен | 671 423 B | Команда успешна; финальный dump повторить при заморозке writers |
| MAS pg_dump -Fc, поток посчитан и отброшен | 886 047 B | Аналогично |
| Mongo raw data volume | 526 045 184 B | Не копировать raw live volume |
| Mongo mongodump --archive --gzip, поток отброшен | 1 889 B | Команда успешна; финальный dump и counts проверить отдельно |
| Stalwart data / etc | 20 475 904 / 8 192 B | Согласованно сохранить оба |
| Vaultwarden volume | 1 425 408 B | БД, ключи, вложения; не raw live-copy SQLite |
| Grafana volume | 1 220 608 B | Сохранить БД/настройки, не исключать как метрики |
| Synapse media_store | 192 512 B | Сохранить |
| Matrix invite DB / XMPP invite DB, длина файлов | 45 056 / 24 576 B | SQLite backup либо остановка writers |
| Prosody data / uploads | 425 984 / 270 336 B | Сохранить |
| Caddy data | 430 080 B | TLS/ACME, закрытый комплект |
| Текущий landing | 6 115 328 B | Сохранить фактически опубликованную статику |
| /opt целиком | 742 645 760 B | Не архивировать вслепую |
| frontend/node_modules | 450 801 664 B | Исключить, сохранить lockfile/исходники |
| venv обоих порталов | 94 937 088 + 77 209 600 B | Пересоздать; зафиксировать зависимости/версии |
| Prometheus volume | 221 290 496 B | Историю TSDB не переносить |

В `/opt/matrix/data` около 12 MB журналов `homeserver.log*`: исключить эти файлы,
но сохранить `log.config`, `homeserver.yaml` и signing key.
MAX `/session` пуст; в `/data` найден только `failed_alerts.log` около 1,53 MB.
Не считать MAX-сессию сохранённой/авторизованной; искать фактический путь сессии и проверить auth до миграции.
Не терять очередь недоставленных уведомлений без разбора её семантики.
ntfy cache около 98 KB: проверить наличие auth/state перед исключением.

## Оценка места

Два сжатых PostgreSQL dump и Mongo вместе около **1,56 MB** в текущем пробном измерении.
Основные файловые данные малы; предварительный резерв **300 MiB на комплект без образов**
и **1 GiB на staging/локальную копию с запасом** выглядит достаточным по измеренным путям,
но это НЕ точный размер готового архива и не гарантия полноты до разбора всех host-зависимостей.
На локальном C: ранее измерено около 6,1 GiB свободно: небольшой комплект помещается предварительно.

Точный размер получится после создания финальных артефактов. Для восстановления дополнительно нужны
ОС, Docker images и writable layers: локальная полноценная тестовая VM сейчас не подготовлена.
Сохранение всех Docker images отдельно может увеличить комплект на гигабайты; оценка 300 MiB их не включает.

## Расхождения и условия перед первым копированием

- Серверный Git HEAD `10b8237259d613060810e8d5e42dac7352ee64b7`, много локальных изменений.
  Клонирование GitHub main не воспроизводит сервер. Сохранить фактические исходники, конфиги и untracked runtime files.
- Требуется точный manifest digests и экспорт зависимостей локальных образов (`msp-backend`, Prosody, alerters).
  Доступность каждого внешнего образа в registry проверить; недоступные/local-only образы сохранить отдельно.
- Native порталы `/opt/matrix-invite` и `/opt/xmpp-invite` не входят в основной Compose.
- Сохранить custom systemd units, coturn, Caddy, VPN с PSK, firewall, routes, sysctl,
  env и deploy-код; сетевые конфиги адаптировать к новой VM, не применять старые IP вслепую.
- Останавливать писателей только в согласованное окно. Результаты окна, локальной проверки SHA-256 и расшифровки приведены в [отчёте восстановления](BACKUP_DRILL_2026-11-26.md).
- Для тестового стенда отключить исходящую доставку/федерацию; после restore проверить связку Synapse/MAS,
  вход Element, медиа, порталы, vault/mail, monitoring и RTC/TURN. E2EE требует клиентских recovery keys.

Полные диагностические JSON сохранены локально вне Git в approved temp-каталоге OpenCode.
Содержимое env, БД, секретов и логов в отчёт не включено.
