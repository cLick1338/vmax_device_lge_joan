# Vmax
"""Create local signing keys, sign joan builds, and check native properties."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote
import zipfile

import delta


ROOT = Path(__file__).resolve().parents[3]
KEYS = ROOT / ".repo/local_keys/joan"
BASE_KEYS = ("releasekey", "platform", "shared", "media", "networkstack",
             "bluetooth", "nfc", "sdk_sandbox")
NEED_RAM = 16  # GiB of temporary files a full OTA can need
SUBJECT = "/O=Vmax/OU=joan/CN=joan release"


def run(*args, **kwargs):
    subprocess.run([str(arg) for arg in args], check=True, cwd=ROOT, **kwargs)


def make_key(name, apex=False):
    prefix = KEYS / name
    cert, private = Path(str(prefix) + ".x509.pem"), Path(str(prefix) + ".pk8")
    if cert.exists() != private.exists():
        raise RuntimeError(f"Incomplete key pair: {prefix}")
    if not cert.exists():
        print(f"Generating {name}", flush=True)
        with tempfile.TemporaryDirectory(prefix="joan-key-") as temporary:
            pem = Path(temporary) / "private.pem"
            temporary_cert = Path(temporary) / "certificate.pem"
            temporary_private = Path(temporary) / "private.pk8"
            run("openssl", "genrsa", "-out", pem, "4096" if apex else "2048")
            run("openssl", "req", "-new", "-x509", "-sha256", "-key", pem,
                "-out", temporary_cert, "-days", "10000", "-subj", SUBJECT)
            run("openssl", "pkcs8", "-in", pem, "-topk8", "-outform", "DER",
                "-out", temporary_private, "-nocrypt")
            temporary_cert.replace(cert)
            temporary_private.replace(private)
    if apex and not Path(str(prefix) + ".pem").exists():
        run("openssl", "pkcs8", "-inform", "DER", "-in", private,
            "-nocrypt", "-out", str(prefix) + ".pem")
    return str(prefix.relative_to(ROOT))


def make_base_keys():
    os.umask(0o077)
    KEYS.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in BASE_KEYS:
        make_key(name)
    # SELinux signer definitions resolve testkey relative to the default key directory.
    for suffix in (".pk8", ".x509.pem"):
        alias = KEYS / ("testkey" + suffix)
        if not alias.exists():
            alias.symlink_to("releasekey" + suffix)


def records(data):
    for line in data.decode().splitlines():
        yield dict(re.findall(r'(\w+)="([^"]*)"', line))


def properties(archive):
    for name in ("SYSTEM/build.prop", "SYSTEM/system/build.prop"):
        if name in archive.namelist():
            return dict(line.split("=", 1) for line in
                        archive.read(name).decode().splitlines()
                        if "=" in line and not line.startswith("#"))
    raise RuntimeError("No system build.prop in target files")


def verify_props(props, signed, variant):
    if variant not in ("user", "userdebug"):
        raise RuntimeError(f"Unsupported release variant: {variant}")
    expected = {"ro.build.type": variant, "ro.build.flavor": f"lineage_joan-{variant}",
                "ro.debuggable": "0" if variant == "user" else "1", "ro.secure": "1"}
    if signed:
        expected["ro.build.tags"] = "release-keys"
    for name, value in expected.items():
        actual = props.get(name)
        if actual != value:
            raise RuntimeError(f"{name}: expected {value!r}, got {actual!r}")
    display = props.get("ro.build.display.id", "")
    if "eng." in display or (signed and any(tag in display for tag in ("test-keys", "dev-keys"))):
        raise RuntimeError(f"Unexpected display ID: {display}")
    for name in (*expected, "ro.build.display.id"):
        print(f"{name}={props.get(name)}")


def update_manifest(ota, props, build_number):
    with zipfile.ZipFile(ota) as archive:
        metadata = dict(line.split("=", 1) for line in
                        archive.read("META-INF/com/android/metadata").decode().splitlines()
                        if "=" in line)
    digest = hashlib.sha256()
    with ota.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    base_url = os.environ.get("JOAN_OTA_BASE_URL", "").strip() or (
        "https://github.com/cLick1338/vmax/releases/download/"
        + quote(build_number, safe=""))
    return {"response": [{
        "datetime": int(metadata["post-timestamp"]),
        "filename": ota.name,
        "id": digest.hexdigest(),
        "romtype": props["ro.lineage.releasetype"].lower(),
        "size": ota.stat().st_size,
        "url": base_url.rstrip("/") + "/" + quote(ota.name, safe=""),
        "version": props["ro.lineage.build.version"],
    }]}


def connected_build():
    """Return the build number of the connected joan, or None."""
    adb = os.environ.get("JOAN_ADB") or shutil.which("adb") or (
        "/mnt/c/Program Files/platform-tools/adb.exe")
    if not Path(adb).exists():
        return None
    try:
        # adb.exe rejects the WSL path as its working directory
        answer = subprocess.run(
            [adb, "shell", "getprop ro.product.device; getprop ro.build.version.incremental"],
            capture_output=True, text=True, timeout=15, cwd="/mnt/c" if adb.endswith(".exe") else ROOT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = answer.stdout.split()
    return lines[1] if answer.returncode == 0 and len(lines) == 2 and lines[0] == "joan" else None


def delta_base(build):
    """Pick the build a delta starts from: as given, else the connected phone's, else the newest."""
    origin = "given"
    if not build:
        build, origin = connected_build(), "connected phone"
    if not build:
        build, origin = delta.newest_record(), "newest record, no phone connected"
    if not build:
        raise RuntimeError("No recorded builds to make a delta from; make a full build first")
    delta.load_record(build)
    print(f"Delta base: {build} ({origin})", file=sys.stderr, flush=True)
    return build


def full_ota(host, signed, work, output, code, date, props):
    staged_ota = work / "ota.zip"
    run(host / "ota_from_target_files", "-k", KEYS / "releasekey",
        "--block", "--backup=true", signed, staged_ota)
    with staged_ota.open("rb") as stream:
        tag = date + hashlib.file_digest(stream, "sha256").hexdigest()[:4]
    ota = output / f"vmax_joan-{code}-{tag}.zip"
    if ota.exists():
        raise RuntimeError(f"Refusing to overwrite release artifact: {ota}")
    # Same name while staged: the manifest records it
    staged_ota = staged_ota.rename(work / ota.name)
    manifest = json.dumps(update_manifest(staged_ota, props, tag), indent=2) + "\n"
    partial, partial_json = output / f".{ota.name}.partial", output / ".update.json.partial"
    try:
        shutil.move(staged_ota, partial)
        partial_json.write_text(manifest, encoding="utf-8")
        partial.replace(ota)
        partial_json.replace(output / "update.json")
    finally:
        partial.unlink(missing_ok=True)
        partial_json.unlink(missing_ok=True)
    print(f"\nINSTALL IN RECOVERY (ADB SIDELOAD): {ota}")
    print(f"UPDATE MANIFEST: {output / 'update.json'}")


def sign(target, output, base=None):
    source = delta.load_record(base) if base else None
    make_base_keys()
    target = target.resolve()
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target) as archive:
        variant = properties(archive).get("ro.build.type")
        verify_props(properties(archive), signed=False, variant=variant)
        lean = "l" if properties(archive).get("ro.vmax.lean") == "true" else ""
    code = {"user": "u", "userdebug": "ud"}.get(variant, variant) + lean
    date = re.sub(r"\D", "", os.environ.get("BUILD_NUMBER", ""))[:8] or "unknown"
    host = ROOT / os.environ.get("OUT_DIR", "out") / "host/linux-x86/bin"
    java = Path(os.environ.get("ANDROID_JAVA_HOME", ROOT / "prebuilts/jdk/jdk21/linux-x86"))
    os.environ["PATH"] = os.pathsep.join((str(host), str(java / "bin"), os.environ["PATH"]))
    args = [ROOT / "prebuilts/build-tools/linux-x86/bin/py3-cmd",
            Path(__file__).with_name("fast_sign.py"), host / "sign_target_files_apks",
            "-o", "-d", KEYS]
    with zipfile.ZipFile(target) as archive:
        apks = list(records(archive.read("META/apkcerts.txt")))
        installed = {Path(name).name for name in archive.namelist()
                     if name.endswith(".apk")}
        certs = set()
        for entry in apks:
            cert = entry["certificate"]
            # Include production Mainline APK keys, including APKs inside APEXes.
            if (entry["name"] in installed or
                    (cert.startswith("packages/modules/") and "/tests/" not in cert)):
                if cert not in ("PRESIGNED", "EXTERNAL"):
                    certs.add(cert.removesuffix(".x509.pem"))
        for cert in sorted(certs):
            if cert.startswith(str(KEYS.relative_to(ROOT)) + "/"):
                name = Path(cert).name
            elif cert.startswith("build/make/target/product/security/"):
                name = Path(cert).name
                name = "releasekey" if name in ("testkey", "devkey") else name
            else:
                name = "apk-" + Path(cert).name + "-" + hashlib.sha256(
                    cert.encode()).hexdigest()[:12]
            args.extend(("-k", f"{cert}={make_key(name)}"))
        installed_apex = {Path(name).name.replace(".capex", ".apex")
                          for name in archive.namelist()
                          if name.endswith((".apex", ".capex"))}
        for entry in records(archive.read("META/apexkeys.txt")):
            if entry["name"] not in installed_apex:
                continue
            if entry["private_key"] == "PRESIGNED":
                continue
            name = entry["name"].removesuffix(".apex")
            key = make_key(name, apex=True)
            args.extend(("--extra_apks", f"{entry['name']}={key}",
                         "--extra_apex_payload_key", f"{entry['name']}={key}.pem"))
    with delta.workspace(output, NEED_RAM) as work:
        signed = work / "signed-target_files.zip"
        run(*args, target, signed, env={**os.environ, "TMPDIR": str(work)})
        os.environ["TMPDIR"] = str(work)
        with zipfile.ZipFile(signed) as archive:
            props = properties(archive)
            verify_props(props, signed=True, variant=variant)
            build = delta.TargetFiles(archive, props)
            end = props["ro.build.version.incremental"]
            if source:
                package = output / "delta" / f"vmax_joan-{code}-{base}-to-{end}.zip"
                try:
                    record = delta.make_delta(build, source, package, work)
                    delta.save_record(record)
                    print(f"\nINSTALL ON {base} ONLY (ADB SIDELOAD): {package}")
                    return
                except delta.NeedFullOta as reason:
                    print(f"\nNo delta possible, making a full OTA instead: {reason}", flush=True)
                    for leftover in work.glob("delta*.zip"):
                        leftover.unlink()
            record = delta.build(build, work)
        full_ota(host, signed, work, output, code, date, props)
        delta.save_record(record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("keys")
    signing = commands.add_parser("sign")
    signing.add_argument("target", type=Path)
    signing.add_argument("output", type=Path)
    signing.add_argument("--delta-from", metavar="BUILD", help="make only a delta from this build")
    base = commands.add_parser("delta-base", help="print the build a delta would start from")
    base.add_argument("build", nargs="?")
    verify = commands.add_parser("verify")
    verify.add_argument("target", type=Path)
    verify.add_argument("--variant", choices=("user", "userdebug"), default="userdebug")
    device = commands.add_parser("verify-device")
    device.add_argument("--adb", default="adb")
    device.add_argument("--variant", choices=("user", "userdebug"), default="userdebug")
    args = parser.parse_args()
    if args.command == "keys":
        make_base_keys()
    elif args.command == "sign":
        sign(args.target, args.output, args.delta_from)
    elif args.command == "delta-base":
        print(delta_base(args.build))
    elif args.command == "verify":
        with zipfile.ZipFile(args.target) as archive:
            verify_props(properties(archive), signed=True, variant=args.variant)
    else:
        data = subprocess.check_output([args.adb, "shell", "getprop"], text=True)
        verify_props(dict(re.findall(r"\[([^]]+)\]: \[([^]]*)\]", data)),
                     signed=True, variant=args.variant)


if __name__ == "__main__":
    main()
