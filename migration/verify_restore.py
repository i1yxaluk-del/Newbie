#!/usr/bin/env python3
"""Восстановить данные из расшифрованного комплекта в isolated Docker sandbox.

Не восстанавливает поверх production. Отчёт без credentials. Требует root.
Ограничения и отдельные ручные gates: BACKUP_RUNBOOK_RU.md.
"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import re
import subprocess
import tarfile
import time

from backup_cloud_vm import pg_counts, sha


def run(args, **kwargs):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def checked(args, **kwargs):
    p = run(args, **kwargs)
    if p.returncode:
        # Не включать stderr с конфигами и secrets в исключение/отчёт.
        raise RuntimeError("Command failed: " + args[0] + " exit=" + str(p.returncode))
    return p.stdout.decode().strip()


def extract(source, destination):
    destination.mkdir(parents=True, exist_ok=True)
    # Комплект собственный, а все hash проверены перед вызовом. Чужие архивы не принимать.
    with tarfile.open(source, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise RuntimeError("Unsafe archive path")
        tar.extractall(destination, filter="fully_trusted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if os.geteuid() != 0:
        raise SystemExit("Root required")
    artifacts, target = Path(args.artifacts).resolve(), Path(args.target).resolve()
    if not str(target).startswith("/opt/migration-restore/") or target.exists():
        raise SystemExit("Нужен новый target в /opt/migration-restore/")
    verified = set()
    for line in (artifacts / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        if Path(name).name != name or name in verified:
            raise RuntimeError("Invalid checksum filename")
        if sha(artifacts / name) != expected:
            raise RuntimeError("Checksum mismatch")
        verified.add(name)
    if verified != {path.name for path in artifacts.iterdir() if path.name != "SHA256SUMS"}:
        raise RuntimeError("Incomplete artifact checksums")
    target.mkdir(parents=True, mode=0o700)
    report = {"started_epoch": time.time(), "checksums": "PASS", "checks": {}, "containers": {},
              "limitations": ["Не отдельная VM: isolated Docker на исходном host",
                              "Не проверяет login реальным паролем, E2EE recovery, SMTP delivery, RTC media",
                              "Host systemd/VPN/firewall не применяются на исходном сервере",
                              "cAdvisor/node-exporter не запускаются с production mounts",
                              "Внешние интеграции и федерация намеренно недоступны",
                              "Matrix alerter требует отдельной проверки доставки; на источнике unhealthy"]}
    manifest = json.loads((artifacts / "manifest.private.json").read_text())
    originals = {x["Name"].lstrip("/"): x for x in manifest["containers"]}
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", target.name):
        raise SystemExit("Идентификатор target: до 32 строчных ASCII-символов, цифр, _ и -")
    network = "msp-dr-" + target.name.replace("_", "-")
    prefix = network + "-"
    created = []
    report["network"] = network
    root = target / "root"
    extract(artifacts / "host-files.tar.gz", root)
    # STUN для обнаружения публичного IP не работает в изолированной сети.
    livekit = root / "opt/rtc/livekit.yaml"
    isolated, replacements = re.subn(r"(?m)^(\s*use_external_ip:\s*)true\s*$", r"\g<1>false", livekit.read_text())
    if replacements:
        livekit.write_text(isolated)
    report["livekit_external_ip_disabled"] = bool(replacements)
    mounts = {}
    for label, volume in manifest["volumes"].items():
        dest = target / "volumes" / label
        extract(artifacts / (label + ".tar.gz"), dest)
        mounts[volume["Mountpoint"]] = str(dest)
    # Проверить SQLite до запуска приложений (потом приложения могут штатно мигрировать БД).
    sqlite_paths = [root / "opt/matrix-invite/data/invites.db", root / "opt/xmpp-invite/data/invites.db",
                    target / "volumes/grafana/grafana.db", target / "volumes/vaultwarden/db.sqlite3",
                    root / "opt/ntfy/cache/cache.db", root / "var/lib/turn/turndb"]
    for path in sqlite_paths:
        if not path.is_file():
            raise RuntimeError("Missing SQLite database: " + str(path.relative_to(target)))
        try:
            con = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)
            ok = con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            tables = [x[0] for x in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            counts = {name: con.execute('SELECT count(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0] for name in tables}
            con.close()
            report["checks"][str(path.relative_to(target))] = {"integrity": ok, "counts": counts}
            if not ok:
                raise RuntimeError("SQLite integrity failed")
        except sqlite3.DatabaseError:
            raise RuntimeError("SQLite check failed") from None
    # Контейнеры не получают внешнюю сеть, published ports, host network, sockets или root mounts.
    checked(["docker", "network", "create", "--internal", "--opt",
             "com.docker.network.bridge.gateway_mode_ipv4=isolated", network])

    def create(name):
        original = originals[name]
        config = original["Config"]
        clone = prefix + name
        command = ["docker", "create", "--name", clone, "--network", network,
                   "--memory", "512m", "--cpus", "1", "--restart", "no"]
        aliases = {name}
        for n in original["NetworkSettings"]["Networks"].values():
            aliases.update(n.get("Aliases") or [])
        for alias in aliases:
            if alias and len(alias) < 64:
                command += ["--network-alias", alias]
        environment = config.get("Env") or []
        if any("\n" in entry or "\r" in entry for entry in environment):
            raise RuntimeError("Multiline environment values require manual review for " + name)
        env_file = target / (name + ".env")
        command += ["--env-file", str(env_file)]
        if config.get("User"):
            command += ["--user", config["User"]]
        if config.get("WorkingDir"):
            command += ["-w", config["WorkingDir"]]
        for mount in original.get("Mounts", []):
            source, dest = mount["Source"], mount["Destination"]
            if dest == "/var/lib/postgresql/data":
                path = target / "databases" / name
                path.mkdir(parents=True)
            elif dest in ("/data/db", "/data/configdb"):
                path = target / "databases" / name / dest.lstrip("/")
                path.mkdir(parents=True, exist_ok=True)
            elif name == "msp-prometheus" and dest == "/prometheus":
                # Историю измерений намеренно не переносим: чистое хранилище для нового процесса.
                path = target / "volumes/prometheus-empty"
                path.mkdir()
                os.chown(path, 65534, 65534)
            elif source in mounts:
                path = Path(mounts[source])
            else:
                path = root / source.lstrip("/")
                if not path.exists():
                    raise RuntimeError("Missing archived bind path for " + name)
            command += ["--mount", "type=bind,src=" + str(path) + ",dst=" + dest + ("" if mount.get("RW") else ",readonly")]
        entrypoint = config.get("Entrypoint") or []
        if entrypoint:
            command += ["--entrypoint", entrypoint[0]]
        command += [original["Image"]] + entrypoint[1:] + (config.get("Cmd") or [])
        with env_file.open("x", encoding="utf-8") as stream:
            stream.write("\n".join(environment) + "\n")
        try:
            checked(command)
        finally:
            env_file.unlink()
        created.append(clone)
        if name == "msp-prosody":
            module = artifacts / "mod_invites_register.lua"
            if not module.is_file():
                module = root / "opt/xmpp/runtime-modules/mod_invites_register.lua"
            if not module.is_file():
                raise RuntimeError("Missing runtime Prosody override")
            readable = target / "mod_invites_register.lua"
            readable.write_bytes(module.read_bytes())
            readable.chmod(0o644)  # Родительский каталог остаётся root-only.
            checked(["docker", "cp", str(readable), clone + ":/usr/lib/prosody/modules/mod_invites_register.lua"])
        checked(["docker", "start", clone])
        report["containers"][name] = {"clone": clone, "started": True}
        return clone

    def await_cmd(command, seconds=90):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            p = run(command)
            if not p.returncode:
                return p.stdout.decode().strip()
            time.sleep(2)
        raise RuntimeError("Restore readiness timeout")

    helper_image = originals["msp-backend-1"]["Image"]
    probe = ["docker", "run", "--rm", "--network", network, "--memory", "96m", "--entrypoint", "python", helper_image, "-c"]

    def http(name, port, path="/", expected=(200,), seconds=45):
        code = "import urllib.request,urllib.error,sys;\ntry:\n r=urllib.request.urlopen(sys.argv[1],timeout=5); print(r.status)\nexcept urllib.error.HTTPError as e: print(e.code)\n"
        deadline = time.monotonic() + seconds
        last = None
        while time.monotonic() < deadline:
            p = run(probe + [code, "http://" + name + ":" + str(port) + path])
            text = p.stdout.decode().strip()
            if not p.returncode and text.isdigit():
                last = int(text)
                if last in expected:
                    return last
            time.sleep(2)
        return last

    def stop(names):
        for name in names:
            checked(["docker", "stop", "--time", "15", prefix + name])

    try:
        # У изолированного bridge нет default route для исходящих подключений.
        checked(probe + ["assert not any(row.split()[1] == '00000000' for row in open('/proc/net/route').read().splitlines()[1:])"])
        report["checks"]["no_ipv4_default_route"] = "PASS"
        # Проверка отдельных архивов образов проводится до запуска этого сценария.
        for image in manifest["images"]:
            checked(["docker", "image", "inspect", image["Id"]])
        report["checks"]["required_images_present"] = len(manifest["images"])
        for name, user, db in [("msp-synapse-db", "synapse", "synapse"), ("msp-mas-db", "mas", "mas")]:
            clone = create(name)
            await_cmd(["docker", "exec", clone, "pg_isready", "-h", "127.0.0.1", "-U", user, "-d", db])
            with open(artifacts / (db + ".dump"), "rb") as f:
                checked(["docker", "exec", "-i", clone, "pg_restore", "-U", user, "-d", db, "--exit-on-error", "--no-owner"], stdin=f)
            counts = pg_counts(clone, user, db)
            same = counts == manifest["postgres_counts"][db]
            report["checks"][db + "_counts"] = {"match": same, "tables": len(counts)}
            if not same:
                raise RuntimeError("Postgres counts mismatch")
        create("msp-synapse")
        create("msp-mas")
        report["checks"]["synapse_versions_http"] = http("msp-synapse", 8008, "/_matrix/client/versions")
        report["checks"]["mas_discovery_http"] = http("msp-mas", 8080, "/.well-known/openid-configuration")
        stop(["msp-synapse", "msp-mas", "msp-synapse-db", "msp-mas-db"])
        clone = create("msp-mongo-1")
        await_cmd(["docker", "exec", clone, "mongosh", "--quiet", "--eval", "quit(db.adminCommand({ping:1}).ok ? 0 : 1)"])
        with open(artifacts / "mongo.archive.gz", "rb") as f:
            checked(["docker", "exec", "-i", clone, "mongorestore", "--archive", "--gzip", "--stopOnError"], stdin=f)
        for db in manifest["mongo_counts"]:
            for collection in db["collections"]:
                code = "db.getSiblingDB(" + json.dumps(db["name"]) + ").getCollection(" + json.dumps(collection["name"]) + ").countDocuments({})"
                got = int(checked(["docker", "exec", clone, "mongosh", "--quiet", "--eval", code]))
                if got != collection["count"]:
                    raise RuntimeError("Mongo counts mismatch")
        report["checks"]["mongo_counts"] = "PASS"
        create("msp-backend-1")
        report["checks"]["backend_health_http"] = http("msp-backend-1", 8001, "/api/health")
        stop(["msp-backend-1", "msp-mongo-1"])
        for name, port, path, expected in [
            ("msp-vaultwarden-1", 80, "/alive", (200,)),
            ("msp-stalwart-1", 8080, "/", (200, 302, 303, 404)),
            ("msp-grafana", 3000, "/api/health", (200,)),
            ("msp-element", 80, "/", (200,)),
            ("msp-element-call", 8080, "/", (200,)),
            ("msp-ntfy", 80, "/v1/health", (200,)),
        ]:
            create(name)
            report["checks"][name + "_http"] = http(name, port, path, expected)
            if name == "msp-stalwart-1":
                mail_probe = """import imaplib, smtplib, ssl
with smtplib.SMTP('msp-stalwart-1', 25, timeout=5, local_hostname='restore-check.invalid') as smtp:
    assert smtp.ehlo()[0] == 250
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE
with imaplib.IMAP4_SSL('msp-stalwart-1', 993, ssl_context=context, timeout=5) as imap:
    assert imap.capability()[0] == 'OK'
"""
                await_cmd(probe + [mail_probe], seconds=30)
                report["checks"]["stalwart_smtp_imaps"] = "PASS"
            stop([name])
        create("msp-prosody")
        xmpp_probe = ("import socket; s=socket.create_connection(('msp-prosody',5222),4); s.settimeout(4); "
                      "s.sendall(b\"<stream:stream to='x.msp-claude.online' xmlns='jabber:client' "
                      "xmlns:stream='http://etherx.jabber.org/streams' version='1.0'>\"); "
                      "assert b'<stream:stream' in s.recv(8192); s.close()")
        await_cmd(probe + [xmpp_probe], seconds=30)
        report["checks"]["prosody_xmpp_stream"] = "PASS"
        report["checks"]["prosody_config_exit"] = run(["docker", "exec", prefix + "msp-prosody", "prosodyctl", "check", "config"]).returncode
        stop(["msp-prosody"])
        for name, port, path, expected in [
            ("msp-prometheus", 9090, "/-/ready", (200,)),
            ("msp-alertmanager", 9093, "/-/ready", (200,)),
            ("msp-blackbox", 9115, "/", (200,)),
            ("msp-max-alerter", 9095, "/health", (200,)),
            ("msp-livekit", 7880, "/", (200,)),
        ]:
            create(name)
            report["checks"][name + "_http"] = http(name, port, path, expected)
            stop([name])
        jwt = create("msp-lk-jwt")
        await_cmd(["docker", "exec", jwt, "/lk-jwt-service-healthcheck"])
        report["checks"]["lk_jwt_health"] = "PASS"
        stop(["msp-lk-jwt"])
        report["finished_epoch"] = time.time()
        expected_http = {"synapse_versions_http": (200,), "mas_discovery_http": (200,),
                         "backend_health_http": (200,), "msp-vaultwarden-1_http": (200,),
                         "msp-stalwart-1_http": (200, 302, 303, 404), "msp-grafana_http": (200,),
                         "msp-element_http": (200,), "msp-element-call_http": (200,),
                         "msp-ntfy_http": (200,), "msp-prometheus_http": (200,), "msp-alertmanager_http": (200,),
                         "msp-blackbox_http": (200,), "msp-max-alerter_http": (200,),
                         "msp-livekit_http": (200,)}
        report["failed_checks"] = [k for k, statuses in expected_http.items() if report["checks"].get(k) not in statuses]
        report["result"] = "PASS" if not report["failed_checks"] else "FAIL"
        if report["failed_checks"]:
            raise RuntimeError("Application restore checks failed")
    except Exception:
        report["result"] = "FAIL"
        raise
    finally:
        cleanup = []
        for clone in reversed(created):
            p = run(["docker", "rm", "-f", "-v", clone])
            if p.returncode:
                cleanup.append(clone)
        if run(["docker", "network", "rm", network]).returncode:
            cleanup.append(network)
        report["cleanup_failures"] = cleanup
        if cleanup and report["result"] == "PASS":
            report["result"] = "FAIL"
        (target / "restore-report.json").write_text(json.dumps(report, indent=2))
        print(json.dumps({"report": str(target / "restore-report.json"), "result": report["result"],
                          "checks": report["checks"], "cleanup_failures": cleanup}, indent=2))
    if cleanup:
        raise RuntimeError("Не удалось убрать все ресурсы проверочного запуска")


if __name__ == "__main__":
    main()
