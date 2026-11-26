#!/usr/bin/env bash
# Экспорт одного образа в stdout. Приватный ключ на исходной VM не нужен.
set -euo pipefail

image=${1:?Укажите ID образа sha256:...}
recipient=${2:?Укажите публичный сертификат CMS}
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || { echo 'Нужен точный ID образа' >&2; exit 2; }
[[ -r $recipient ]] || { echo 'Сертификат недоступен' >&2; exit 2; }

docker image save "$image" | gzip -1 | openssl cms -encrypt -aes-256-gcm \
  -binary -stream -outform DER -recip "$recipient"
