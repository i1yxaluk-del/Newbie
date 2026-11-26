#!/usr/bin/env python3
"""Согласованный комплект Cloud.ru. Подробный порядок: BACKUP_RUNBOOK_RU.md.

Root, явный --allow-stop. Не меняет DNS и не удаляет production-данные.
Manifest содержит секреты: только внутри шифрованного комплекта, не в Git.
"""
import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tarfile
import time


WRITERS = ["msp-matrix-alerter", "msp-max-alerter", "msp-backend-1", "msp-mas",
           "msp-synapse", "msp-stalwart-1", "msp-vaultwarden-1", "msp-prosody",
           "msp-ntfy", "msp-grafana", "msp-alertmanager"]
UNITS = ["matrix-invite", "xmpp-invite", "coturn"]
VOLUMES = {"vaultwarden": "msp_vaultwarden-data", "stalwart-etc": "msp_stalwart-etc",
           "stalwart-data": "msp_stalwart-data", "grafana": "msp-grafana-data",
           "prosody": "xmpp_prosody-data", "prosody-uploads": "xmpp_prosody-uploads",
           "alertmanager": "msp-alertmanager-data", "max-data": "msp-max-alerter-data"}
ROOTS = ["/etc", "/opt/msp/Newbie", "/opt/matrix", "/opt/mas", "/opt/rtc",
         "/opt/matrix-invite", "/opt/xmpp-invite", "/opt/xmpp", "/opt/ntfy",
         "/opt/restic-scripts", "/opt/msp-tools", "/var/www/landing", "/var/lib/caddy",
         "/var/lib/turn", "/var/spool/cron", "/usr/local/bin", "/usr/local/sbin",
         "/home/ubuntu/.ssh/authorized_keys", "/home/ubuntu/msp-deploy-secrets.txt",
         "/home/ubuntu/turn-creds.json"]
EXCLUDED_PARTS = {"node_modules", "venv", ".venv", "__pycache__", ".cache", ".npm",
                  ".yarn", ".m2", ".launchpadlib", ".git"}
EXPECTED_READERS = {"msp-synapse-db", "msp-mas-db", "msp-mongo-1", "msp-livekit", "msp-lk-jwt",
                    "msp-element-call", "msp-element", "msp-cadvisor", "msp-prometheus",
                    "msp-blackbox", "msp-node-exporter"}


def call(args, **kwargs):
    # Не печатать stdout/stderr: там могут быть credentials и строки БД.
    return subprocess.run(args, check=True, stderr=subprocess.PIPE, **kwargs)


def output(args):
    return call(args, stdout=subprocess.PIPE).stdout.decode().strip()


def keep(info):
    p = Path(info.name)
    if EXCLUDED_PARTS.intersection(p.parts):
        return None
    if info.name == "opt/mas/data/db" or info.name.startswith("opt/mas/data/db/"):
        return None
    if info.name.startswith("home/ubuntu/") and (p.name.startswith("landing-backup-") or p.name.startswith("archive-")):
        return None
    if re.fullmatch(r"opt/matrix/data/homeserver\.log(?:\..*)?", info.name):
        return None
    if p.name in {".bash_history", ".python_history"}:
        return None
    if any(fnmatch.fnmatch(p.name, pat) for pat in ("*.bak", "*.bak-*", "*.bak.*", "*.pre-*")):
        # Старые backup не входят в комплект; текущие архивы артефактов добавляются отдельно.
        return None
    return info


def keep_volume(label, info):
    name = info.name.removeprefix("./")
    if label == "stalwart-data" and (name == "logs" or name == "LOG" or name.startswith("LOG.old.")):
        return None  # Диагностика RocksDB и приложения; числовые *.log — WAL.
    if label == "vaultwarden" and (name == "vaultwarden.log" or name.startswith("vaultwarden.log.")):
        return None
    if label == "max-data" and name == "failed_alerts.log":
        return None
    return info


def archive(target, paths):
    with tarfile.open(target, "w:gz", compresslevel=3) as tar:
        for path in paths:
            if Path(path).exists():
                tar.add(path, arcname=str(path).lstrip("/"), filter=keep)


def sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seal_artifacts(stage, encrypted, recipient):
    checksums = stage / "SHA256SUMS"
    checksums.write_text("".join(sha(path) + "  " + path.name + "\n" for path in sorted(stage.iterdir())
                                 if path.is_file() and path != checksums), encoding="ascii")
    command = ["openssl", "cms", "-encrypt", "-aes-256-gcm", "-binary", "-stream",
               "-outform", "DER", "-recip", str(recipient)]
    partial = encrypted.with_suffix(".partial")
    with partial.open("xb") as destination, subprocess.Popen(command, stdin=subprocess.PIPE,
                                                               stdout=destination) as encrypt:
        try:
            with tarfile.open(fileobj=encrypt.stdin, mode="w|") as tar:
                tar.add(stage, arcname="artifacts")
        finally:
            encrypt.stdin.close()
        if encrypt.wait():
            raise RuntimeError("CMS encryption failed")
    partial.rename(encrypted)


def pg_counts(container, user, db):
    sql = "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    tables = output(["docker", "exec", container, "psql", "-U", user, "-d", db, "-Atc", sql]).splitlines()
    counts = {}
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        counts[table] = int(output(["docker", "exec", container, "psql", "-U", user, "-d", db,
                                    "-Atc", "SELECT count(*) FROM public." + quoted]))
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--recipient", required=True, help="Публичный RSA-сертификат CMS")
    parser.add_argument("--allow-stop", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0 or not args.allow_stop:
        raise SystemExit("Нужны root и явный --allow-stop")
    os.umask(0o077)
    base = Path(args.directory).resolve()
    if not str(base).startswith("/opt/migration-backup/") or base.exists():
        raise SystemExit("Нужен НОВЫЙ каталог /opt/migration-backup/<run-id>")
    if shutil.disk_usage("/opt").free < 2 * 1024**3:
        raise SystemExit("Нужно не менее 2 GiB свободно для подготовки данных")
    # Тот же замок, что у restic-backup.sh: один процесс отвечает за состояние writers.
    lock = open("/var/lock/msp-restic-backup.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    base.mkdir(parents=True, mode=0o700)
    stage = base / "artifacts"
    stage.mkdir(mode=0o700)
    containers = json.loads(output(["docker", "inspect", *output(["docker", "ps", "-aq"]).split()]))
    byname = {x["Name"].lstrip("/"): x for x in containers}
    if set(byname) != set(WRITERS) | EXPECTED_READERS:
        raise SystemExit("Inventory изменился: пересмотрите список контейнеров и хранилищ")
    for item in containers:
        item["State"].get("Health", {}).pop("Log", None)
    images = sorted({x["Image"] for x in containers})
    manifest = {"format": 1, "started_epoch": time.time(), "containers": containers,
                "images": json.loads(output(["docker", "image", "inspect", *images])),
                "volumes": {}, "postgres_counts": {}, "stopped_containers": [], "stopped_units": [],
                "source_head": output(["git", "-c", "safe.directory=/opt/msp/Newbie", "-C", "/opt/msp/Newbie", "rev-parse", "HEAD"])}
    for name, volume in VOLUMES.items():
        manifest["volumes"][name] = json.loads(output(["docker", "volume", "inspect", volume]))[0]
    (stage / "manifest.private.json").write_text(json.dumps(manifest, indent=2))
    # Архивы образов передаются отдельно по одному: docker save требует временное место.
    (base / "image-ids.txt").write_text("\n".join(images) + "\n")
    stopped, units = [], []
    freeze = time.time()
    def interrupt(signum, frame):
        raise InterruptedError("Interrupted")
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    try:
        units = [unit for unit in UNITS if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0]
        stopped = [name for name in WRITERS if byname[name]["State"]["Running"]]
        manifest["stopped_containers"], manifest["stopped_units"] = stopped, units
        # Recovery manifest пишется до stop, чтобы оператор мог восстановить запуск при SIGKILL.
        (stage / "manifest.private.json").write_text(json.dumps(manifest, indent=2))
        for unit in units:
            call(["systemctl", "stop", unit])
        print("FREEZE_WRITERS", flush=True)
        if stopped:
            call(["docker", "stop", "--time", "30", *stopped], stdout=subprocess.DEVNULL)
        manifest["freeze_epoch"] = time.time()
        for container, user, db in [("msp-synapse-db", "synapse", "synapse"), ("msp-mas-db", "mas", "mas")]:
            with open(stage / (db + ".dump"), "wb") as dest:
                call(["docker", "exec", container, "pg_dump", "-U", user, "-d", db, "-Fc"], stdout=dest)
            with open(stage / (db + "-globals.sql"), "wb") as dest:
                call(["docker", "exec", container, "pg_dumpall", "-U", user, "--globals-only"], stdout=dest)
            manifest["postgres_counts"][db] = pg_counts(container, user, db)
        mongo_code = "JSON.stringify(db.adminCommand({listDatabases:1}).databases.filter(x=>!['local','config','admin'].includes(x.name)).map(x=>({name:x.name,collections:db.getSiblingDB(x.name).getCollectionNames().sort().map(n=>({name:n,count:db.getSiblingDB(x.name).getCollection(n).countDocuments({})}))})))"
        manifest["mongo_counts"] = json.loads(output(["docker", "exec", "msp-mongo-1", "mongosh", "--quiet", "--eval", mongo_code]))
        with open(stage / "mongo.archive.gz", "wb") as dest:
            call(["docker", "exec", "msp-mongo-1", "mongodump", "--archive", "--gzip", "--quiet"], stdout=dest)
        for name, volume in manifest["volumes"].items():
            root = volume["Mountpoint"]
            with tarfile.open(stage / (name + ".tar.gz"), "w:gz") as tar:
                tar.add(root, arcname=".", filter=lambda info: keep_volume(name, info))
        archive(stage / "host-files.tar.gz", ROOTS)
        call(["docker", "cp", "msp-prosody:/usr/lib/prosody/modules/mod_invites_register.lua",
              str(stage / "mod_invites_register.lua")], stdout=subprocess.DEVNULL)
        manifest["capture_finished_epoch"] = time.time()
    finally:
        failures = []
        # Запускаем каждого отдельно: сбой одного не должен блокировать остальных.
        for name in reversed(stopped):
            if subprocess.run(["docker", "start", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                failures.append(name)
        for unit in reversed(units):
            if subprocess.run(["systemctl", "start", unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                failures.append(unit)
        manifest["restart_failures"] = failures
        manifest["window_seconds"] = round(time.time() - freeze, 2)
        (stage / "manifest.private.json").write_text(json.dumps(manifest, indent=2))
        print("WRITERS_RESTARTED seconds=" + str(manifest["window_seconds"]), flush=True)
        if failures:
            raise RuntimeError("Некоторые сервисы не запущены; нужен операторский разбор")
    # Штатные версии и зависимости, без вывода env.
    (stage / "packages.txt").write_text(output(["dpkg-query", "-W"]))
    for portal in ("matrix-invite", "xmpp-invite"):
        (stage / (portal + "-requirements.txt")).write_text(output(["/opt/" + portal + "/venv/bin/python", "-m", "pip", "freeze"]))
    print("ENCRYPT", flush=True)
    encrypted = base / "migration.tar.cms"
    seal_artifacts(stage, encrypted, args.recipient)
    summary = {"file": encrypted.name, "bytes": encrypted.stat().st_size, "sha256": sha(encrypted),
               "window_seconds": manifest["window_seconds"], "container_count": len(containers),
               "created_epoch": time.time()}
    (base / "backup-summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
