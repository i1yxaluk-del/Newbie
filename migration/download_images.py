#!/usr/bin/env python3
"""Скачать и проверить отдельные зашифрованные Docker-образы через SSH."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import tarfile


def verify_image(path, image, openssl, cert, key):
    command = [openssl, "cms", "-decrypt", "-inform", "DER", "-binary",
               "-in", str(path), "-recip", str(cert), "-inkey", str(key)]
    configs = set()
    manifests = []
    blobs = set()
    with subprocess.Popen(command, stdout=subprocess.PIPE) as decrypt:
        try:
            with gzip.GzipFile(fileobj=decrypt.stdout) as uncompressed:
                with tarfile.open(fileobj=uncompressed, mode="r|") as archive:
                    for item in archive:
                        name = PurePosixPath(item.name)
                        if item.isfile() and name.name == "manifest.json":
                            manifests.extend(json.load(archive.extractfile(item)))
                        elif item.isfile() and name.parts[:2] == ("blobs", "sha256"):
                            if hashlib.file_digest(archive.extractfile(item), "sha256").hexdigest() != name.name:
                                raise RuntimeError("OCI blob checksum mismatch: " + name.name)
                            blobs.add(str(name))
                            if name.name == image:
                                configs.add(str(name))
                        elif item.isfile() and item.size <= 10 * 1024**2 and image in name.name:
                            body = archive.extractfile(item).read()
                            if hashlib.sha256(body).hexdigest() == image:
                                configs.add(str(name))
                while uncompressed.read(1024**2):
                    pass  # Проверка CRC gzip и завершения аутентификации CMS.
        except Exception:
            decrypt.kill()
            raise
        if decrypt.wait():
            raise RuntimeError("CMS authentication failed")
    matches = [item for item in manifests if str(PurePosixPath(item["Config"])) in configs]
    if not matches:
        raise RuntimeError("Docker manifest does not reference the expected image config")
    for item in matches:
        for layer in map(PurePosixPath, item["Layers"]):
            if layer.parts[:2] == ("blobs", "sha256") and str(layer) not in blobs:
                raise RuntimeError("Missing OCI layer: " + layer.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--recipient-remote", required=True)
    parser.add_argument("--certificate", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--ssh", default="ssh")
    parser.add_argument("--openssl", default="openssl")
    args = parser.parse_args()
    ids = (args.directory / "image-ids.txt").read_text().split()
    if not ids or len(set(ids)) != len(ids) or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", x) for x in ids):
        raise SystemExit("Invalid image-ids.txt")
    destination = args.directory / "images"
    destination.mkdir(exist_ok=True, mode=0o700)
    checksums = []
    for image in ids:
        digest = image.removeprefix("sha256:")
        path = destination / (digest + ".tar.gz.cms")
        if not path.exists():
            partial = path.with_suffix(".partial")
            print("EXPORT " + digest[:12], flush=True)
            stream = partial.open("xb")
            try:
                remote = shlex.join(["sudo", "-n", "bash", "/opt/migration-backup/export_image.sh",
                                     image, args.recipient_remote])
                with stream:
                    subprocess.run([args.ssh, "-o", "BatchMode=yes", "-i", str(args.identity),
                                    "--", args.host, remote], stdout=stream, check=True)
                verify_image(partial, digest, args.openssl, args.certificate, args.key)
                partial.rename(path)
            except Exception:
                if partial.exists():
                    partial.unlink()
                raise
        else:
            verify_image(path, digest, args.openssl, args.certificate, args.key)
        with path.open("rb") as stream:
            checksums.append(hashlib.file_digest(stream, "sha256").hexdigest() + "  " + path.name)
        print(f"OK {digest[:12]} {path.stat().st_size} B", flush=True)
    (destination / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="ascii")


if __name__ == "__main__":
    main()
