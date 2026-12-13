# Vmax
"""Build file-level delta OTAs from a build record and a newer signed build.

Every release build leaves a small record of its files in .repo/joan_builds. A delta only needs
the old build's record, so old OTAs and images do not have to be kept.
"""

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import zipfile

from ext4 import Ext4

ROOT = Path(__file__).resolve().parents[3]
KEYS = ROOT / ".repo/local_keys/joan"
RECORDS = ROOT / ".repo/joan_builds"
RAM = Path("/dev/shm")
FORMAT = 1
HOST = ROOT / os.environ.get("OUT_DIR", "out") / "host/linux-x86"
PARTITIONS = ("system_ext", "product", "vendor", "system")  # system last: holds the version marker
MARKER = ("system", "system/build.prop")
RECOVERY = ("etc/recovery.img", "bin/install-recovery.sh")
MOUNT = "/mnt/vmax"
TOOL = "/tmp/install/bin/delta.sh"
BLOCK = 4096
LIMIT = 450 * 2**20  # about 40% of a full OTA
BACKUP = '"/tmp/install/bin/backuptool.sh", "{}", map_partition("system"), "ext4"'
ATOMIC = 256 * 1024  # files up to this size are written aside and renamed
# Addon.d scripts edit these in place, so always hand them a pristine copy
REFRESH = re.compile(r"(^|/)etc/.*\.(xml|prop|conf)$|(^|/)build\.prop$")
# device_check.sh moves these on the device
FIRMWARE = re.compile(r"^firmware/(H93|a540)")
BUILD_PROPS = re.compile(
    r"^(ro\.(\w+\.)*build\.(date|date\.utc|version\.incremental|display\.id|description)"
    r"|ro\.lineage\.(display\.)?version|ro\.modversion)$")


class NeedFullOta(Exception):
    pass


@contextmanager
def workspace(fallback, need):
    """Yield a temporary directory in RAM if need GiB fit there comfortably, else in fallback."""
    for stale in RAM.glob("joan-build-*-*"):  # left by a killed build
        if stale.owner() == Path.home().owner() and not Path("/proc", stale.name.split("-")[2]).exists():
            shutil.rmtree(stale, ignore_errors=True)
    parent = fallback
    if RAM.is_dir():
        available = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1])
        if shutil.disk_usage(RAM).free >= need * 2**30 and available >= (need + 6) * 2**20:
            parent = RAM
    parent.mkdir(parents=True, exist_ok=True)
    print(f"Temporary files: {parent}", flush=True)
    # A plain kill would otherwise leave gigabytes behind
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        with tempfile.TemporaryDirectory(prefix=f"joan-build-{os.getpid()}-", dir=parent) as path:
            yield Path(path)
    finally:
        signal.signal(signal.SIGTERM, previous)


def rebuild(archive, partition, directory):
    """Write the partition image contained in a full OTA."""
    commands = [line.split() for line in
                archive.read(partition + ".transfer.list").decode().splitlines()[4:]]
    if any(c[0] not in ("new", "erase", "zero") for c in commands):
        raise NeedFullOta(f"{partition}: not a full OTA")
    size = int(re.search(rf"^resize {partition} (\d+)$",
                         archive.read("dynamic_partitions_op_list").decode(), re.M)[1])
    image = directory / (partition + ".img")

    def feed():
        with archive.open(partition + ".new.dat.br") as source, data.stdin:
            shutil.copyfileobj(source, data.stdin, 1 << 20)

    with subprocess.Popen([HOST / "bin/brotli", "-dc"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as data, image.open("wb") as target:
        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        target.truncate(size)
        for command in commands:
            if command[0] != "new":
                continue
            ranges = [int(n) for n in command[1].split(",")][1:]
            for start, end in zip(ranges[::2], ranges[1::2]):
                target.seek(start * BLOCK)
                left = (end - start) * BLOCK
                while left:
                    chunk = data.stdout.read(min(left, 1 << 22))
                    if not chunk:
                        raise RuntimeError(f"{partition}: short image data")
                    target.write(chunk)
                    left -= len(chunk)
        if data.stdout.read(1):
            raise RuntimeError(f"{partition}: trailing image data")
    if data.returncode:
        raise RuntimeError(f"{partition}: brotli failed")
    return image


def read_metadata(archive):
    return dict(line.split("=", 1) for line in
                archive.read("META-INF/com/android/metadata").decode().splitlines() if "=" in line)


class FullOta:
    """A signed full OTA as the new build."""
    updater = "META-INF/com/google/android/update-binary"
    tools = "install/bin/"

    def __init__(self, archive):
        self.archive = archive
        self.metadata = read_metadata(archive)
        if "vmax-source-incremental" in self.metadata:
            raise RuntimeError("This is a delta, not a full OTA")
        self.metadata.pop("ota-property-files", None)

    def image(self, partition, directory):
        return rebuild(self.archive, partition, directory)

    def bootable(self, name):
        return self.archive.read(name)


class TargetFiles:
    """Signed target-files as the new build, so no full OTA has to be generated."""
    updater = "OTA/bin/updater"
    tools = "INSTALL/bin/"

    def __init__(self, archive, props):
        self.archive = archive
        info = dict(line.split("=", 1) for line in
                    archive.read("META/misc_info.txt").decode().splitlines() if "=" in line)
        self.metadata = {
            "ota-required-cache": "0",
            "ota-type": "BLOCK",
            "post-build-incremental": props["ro.build.version.incremental"],
            "post-sdk-level": props["ro.build.version.sdk"],
            "post-security-patch-level": props["ro.build.version.security_patch"],
            "post-timestamp": props["ro.build.date.utc"],
            "pre-device": info["ota_override_device"],
        }

    def image(self, partition, directory):
        image = directory / (partition + ".img")
        with self.archive.open(f"IMAGES/{partition}.img") as source, image.open("wb") as target:
            shutil.copyfileobj(source, target, 1 << 20)
        return image

    def bootable(self, name):
        return self.archive.read("IMAGES/" + name)


def record_path(incremental):
    if not re.fullmatch(r"[\w.-]+", incremental):
        raise RuntimeError(f"Bad build number: {incremental!r}")
    return RECORDS / (incremental + ".json.gz")


def load_record(incremental):
    path = record_path(incremental)
    if not path.exists():
        raise RuntimeError(f"No record of build {incremental}. If you have its full OTA, run: "
                           "python3 device/lge/joan/delta.py record <full OTA>")
    record = json.loads(gzip.decompress(path.read_bytes()))
    if record["format"] != FORMAT:
        raise RuntimeError(f"Outdated build record: {path}")
    return record


def save_record(record):
    RECORDS.mkdir(parents=True, exist_ok=True)
    path = record_path(record["incremental"])
    staged = path.with_suffix(".tmp")
    staged.write_bytes(gzip.compress(json.dumps(record, separators=(",", ":")).encode(), mtime=0))
    staged.replace(path)


def all_records():
    return (json.loads(gzip.decompress(p.read_bytes())) for p in RECORDS.glob("*.json.gz"))


def newest_record():
    newest = max(all_records(), key=lambda r: r["timestamp"], default=None)
    return newest and newest["incremental"]


def find_record(timestamp):
    found = [r["incremental"] for r in all_records() if r["timestamp"] == timestamp]
    return load_record(found[0]) if found else None


def ramdisk_files(data):
    data, at, files = gzip.decompress(data), 0, {}
    while True:
        field = [int(data[at + 6 + 8 * i:at + 14 + 8 * i], 16) for i in range(13)]
        name = data[at + 110:at + 109 + field[11]].decode()
        start = (at + 110 + field[11] + 3) & ~3
        if name == "TRAILER!!!":
            return files
        files[name] = (*field[1:4], data[start:start + field[6]])
        at = (start + field[6] + 3) & ~3


def recovery_parts(image):
    """Split a boot image into (everything but the ramdisk, ramdisk files without build values)."""
    if image[:8] != b"ANDROID!":
        raise ValueError("Not a boot image")
    kernel, ramdisk = struct.unpack_from("<I", image, 8)[0], struct.unpack_from("<I", image, 16)[0]
    page = struct.unpack_from("<I", image, 36)[0]
    start = page + -(-kernel // page) * page
    end = start + -(-ramdisk // page) * page
    header = bytearray(image[:page])
    header[16:20] = bytes(4)  # ramdisk size
    header[576:608] = bytes(32)  # content hash
    files = ramdisk_files(image[start:start + ramdisk])
    *meta, props = files["prop.default"]
    files["prop.default"] = (*meta, [line for line in props.decode().splitlines()
                                     if not line.startswith("#")
                                     and not BUILD_PROPS.match(line.split("=", 1)[0])])
    return bytes(header), image[page:start], image[end:].rstrip(b"\0"), files


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def recovery_digest(image):
    """Hash a recovery image without its build values."""
    header, kernel, rest, files = recovery_parts(image)
    return sha256(repr([header, sha256(kernel), sha256(rest), sorted(files.items())]).encode())


def quote(text):
    if not re.fullmatch(r"[\w@%+=:,./ \[\]{}$#~-]+", text):
        raise NeedFullOta(f"Unsupported path: {text!r}")
    return f'"{text}"'


def metadata(path, entry):
    args = f'"uid", {entry.uid}, "gid", {entry.gid}, "mode", {stat.S_IMODE(entry.mode):#05o}'
    args = args.replace("0o", "0")
    if stat.S_ISREG(entry.mode):
        args += f', "capabilities", {entry.caps:#x}'
    if entry.label:
        args += f', "selabel", "{entry.label}"'
    return f"set_metadata({path}, {args});"


def scan(partition, image, before, skip):
    """Record a partition's files and, given the old record, find what turns old into new."""
    filesystem = Ext4(image)
    after, files, dirs, links, keep = {}, [], [], [], []
    for path, entry in sorted(filesystem.walk().items()):
        kind = stat.S_IFMT(entry.mode)
        if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
            raise RuntimeError(f"{partition}/{path}: special file")
        if kind == stat.S_IFREG and entry.nlink != 1:
            raise RuntimeError(f"{partition}/{path}: hard link")
        data = filesystem.read(entry) if kind == stat.S_IFREG else None
        # directory size is an allocation detail
        after[path] = now = [*entry[:5], 0 if kind == stat.S_IFDIR else entry.size, entry.link,
                             sha256(data) if data is not None else None]
        if before is None or path in skip:
            continue
        last = before.get(path)
        if last and stat.S_IFMT(last[0]) != kind:
            raise NeedFullOta(f"{partition}/{path}: file type changed")
        changed = last != now
        if kind == stat.S_IFREG:
            if changed and partition == "vendor" and FIRMWARE.match(path):
                raise NeedFullOta(f"GPU firmware changed: {path}")
            if changed or (partition != "vendor" and REFRESH.search(path)):
                files.append((path, entry, data))
            elif partition != "vendor" or not FIRMWARE.match(path):
                keep.append(f"{now[-1]}  {path}\n")
        elif changed and kind == stat.S_IFDIR:
            dirs.append((path, entry, not last))
        elif changed:
            links.append((path, entry))
    filesystem.close()
    removed = [(path, stat.S_ISDIR(last[0])) for path, last in
               sorted((before or {}).items(), reverse=True) if path not in after]
    if partition == "vendor" and any(FIRMWARE.match(path) for path, _ in removed):
        raise NeedFullOta("GPU firmware removed")
    return after, (removed, dirs, links, files), keep


def write_partition(partition, changes, package, script, listing):
    removed, dirs, links, files = changes
    root = f"{MOUNT}/{partition}/"
    script.append(f'ui_print("Updating {partition}");')
    for path, is_dir in removed:
        target = quote(root + path)
        script.append(f'run_program("{TOOL}", "rmdir", {target});' if is_dir
                      else f"delete({target});")
    created = {path for path, _, new in dirs if new}
    for path, entry, new in dirs:
        target = quote(root + path)
        if new:
            script.append(f'assert(run_program("{TOOL}", "mkdir", {target}) == "0");')
            script.append(metadata(target, entry))
        else:
            script.append(f'if run_program("{TOOL}", "isdir", {target}) == "0" then '
                          f"{metadata(target, entry)} endif;")

    groups = {}
    for path, entry in links:
        target = quote(root + path)
        body = f"symlink({quote(entry.link)}, {target});"
        if entry.label:
            body += f'\n  set_metadata({target}, "selabel", "{entry.label}");'
        groups.setdefault(os.path.dirname(path), []).append(body)
    # The install script pins the recovery image hash, so it follows the image
    late = lambda path: ((partition, path) == MARKER, path == RECOVERY[1])
    for path, entry, data in sorted(files, key=lambda f: (late(f[0]), f[0])):
        name, target = f"delta/{partition}/{path}", quote(root + path)
        package.writestr(name, data)
        listing.append(f"{partition} {-(-len(data) // BLOCK) * 4} {path}")
        if len(data) <= ATOMIC:
            aside = quote(root + path + ".vmax")
            body = (f"assert(package_extract_file({quote(name)}, {aside}));\n"
                    f"  {metadata(aside, entry)}\n  rename({aside}, {target});")
        else:
            body = (f"assert(package_extract_file({quote(name)}, {target}));\n"
                    f"  {metadata(target, entry)}")
        key = os.path.dirname(path)
        # late files get their own group at the end
        groups.setdefault((key, path) if any(late(path)) else key, []).append(body)
    for key, bodies in groups.items():
        parent = key[0] if isinstance(key, tuple) else key
        body = "\n  ".join(bodies)
        if not parent or parent in created:
            script.append(body)
        else:
            # A missing folder means the user or GApps removed the app: leave it removed
            script.append(f'if run_program("{TOOL}", "isdir", {quote(root + parent)}) == "0" then\n'
                          f"  {body}\nendif;")


def sign(source, target):
    java = Path(os.environ.get("ANDROID_JAVA_HOME", ROOT / "prebuilts/jdk/jdk21/linux-x86"))
    key = KEYS / "releasekey"
    subprocess.run([java / "bin/java", "-Xmx4096m", f"-Djava.library.path={HOST / 'lib64'}",
                    "-jar", HOST / "framework/signapk.jar", "-w",
                    f"{key}.x509.pem", f"{key}.pk8", source, target], check=True)


def run_tool(args):
    return f'run_program("{TOOL}", {args}) == "0" || abort(read_file("/tmp/install/error"));'


def start_script(devices, start, end):
    devices = devices.split(",")
    known = " || ".join(f'getprop("{prop}") == "{device}"' for device in devices
                        for prop in ("ro.product.device", "ro.build.product"))
    return [f'assert({known} || abort("E3004: This package is for device: {",".join(devices)}"););',
            f'ui_print("Update {start} to {end}");',
            'package_extract_dir("install", "/tmp/install");',
            'set_metadata_recursive("/tmp/install", "uid", 0, "gid", 0, '
            '"dmode", 0755, "fmode", 0755);',
            *(f'map_partition("{p}");' for p in PARTITIONS),
            run_tool(f'"check", "{start}", "{end}"'),
            f'run_program({BACKUP.format("backup")});']


def write_odm(image, package, script):
    """Nothing on the device edits odm and it has no free space, so send it whole."""
    data = subprocess.run([HOST / "bin/brotli", "-q", "9", "-c"], input=image,
                          stdout=subprocess.PIPE, check=True).stdout
    blocks = len(image) // BLOCK
    package.writestr("odm.transfer.list", f"4\n{blocks}\n0\n0\nnew 2,0,{blocks}")
    package.writestr("odm.new.dat.br", data, zipfile.ZIP_STORED)
    package.writestr("odm.patch.dat", b"", zipfile.ZIP_STORED)
    script.append('block_image_update(map_partition("odm"), '
                  'package_extract_file("odm.transfer.list"), "odm.new.dat.br", '
                  '"odm.patch.dat") || abort("E2001: Failed to update odm image.");')


def raw_image(path):
    """Read a whole image, expanding it if it is sparse."""
    filesystem = Ext4(path)
    size = filesystem.chunks[-1][1] if filesystem.chunks else path.stat().st_size
    data = filesystem._read(0, size)
    filesystem.close()
    return data


def build(target, work, source=None, package=None):
    """Return the record of a build, writing a delta from source into package if given."""
    metadata = target.metadata
    start, end = source and source["incremental"], metadata["post-build-incremental"]
    timestamp = int(metadata["post-timestamp"])
    if source and source["timestamp"] >= timestamp:
        raise RuntimeError(f"Build {start} is not older than {end}")
    boot, recovery = target.bootable("boot.img"), target.bootable("recovery.img")
    odm_path = target.image("odm", work)
    odm = raw_image(odm_path)
    odm_path.unlink()
    record = {"format": FORMAT, "incremental": end, "timestamp": timestamp, "boot": sha256(boot),
              "recovery": recovery_digest(recovery), "odm": [len(odm), sha256(odm)], "files": {}}
    script, listing, skip = [], [], ()
    if source:
        script += start_script(metadata["pre-device"], start, end)
        if source["recovery"] == record["recovery"]:
            skip = RECOVERY
            print("recovery: only build values changed, skipped")
        odm_changed = source["odm"] != record["odm"]
        if odm_changed and source["odm"][0] != len(odm):
            raise NeedFullOta("odm changed size")
        # Also refuses edited files, so it comes before the first write
        script.append(run_tool('"mount"'))
        if odm_changed:
            write_odm(odm, package, script)
    for partition in PARTITIONS:
        image = target.image(partition, work)
        record["files"][partition], changes, keep = scan(
            partition, image, source and source["files"][partition],
            skip if partition == "vendor" else ())
        image.unlink()
        if source:
            write_partition(partition, changes, package, script, listing)
            package.writestr("install/keep." + partition, "".join(keep))
            print(f"{partition}: {len(changes[3])} files, {len(changes[0])} removed")
    if not source:
        return record

    script += [f'assert(run_program("{TOOL}", "unmount") == "0");',
               f'run_program({BACKUP.format("restore")});']
    if source["boot"] != record["boot"]:
        package.writestr("boot.img", boot)
        script.append('if getprop("vmax.ota.preserve_boot") == "1" then\n'
                      '  ui_print("Preserving current boot image");\nelse\n'
                      '  assert(package_extract_file("boot.img", '
                      '"/dev/block/bootdevice/by-name/boot"));\nendif;')
    else:
        print("boot: unchanged, skipped")
    script.append("set_progress(1.000000);")
    for name in ("backuptool.sh", "backuptool.functions"):
        package.writestr("install/bin/" + name, target.archive.read(target.tools + name))
    package.writestr(FullOta.updater, target.archive.read(target.updater))
    package.write(Path(__file__).with_name("releasetools") / "delta.sh", "install/bin/delta.sh")
    package.writestr("install/delta.list", "\n".join(listing) + "\n")
    package.writestr("META-INF/com/google/android/updater-script", "\n".join(script) + "\n")
    package.writestr("META-INF/com/android/vmax-preserve-boot", "1")
    # Not pre-build-incremental: recovery refuses to preserve boot when it is set
    package.writestr("META-INF/com/android/metadata", "".join(
        f"{k}={v}\n" for k, v in sorted({**metadata, "vmax-source-incremental": start}.items())),
        zipfile.ZIP_STORED)
    return record


def make_delta(target, source, output, work, limit=LIMIT):
    """Write a signed delta from a recorded build to output and return the new build's record."""
    if output.exists():
        raise RuntimeError(f"Refusing to overwrite {output}")
    staged, signed = work / "delta.zip", work / "delta-signed.zip"
    with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as package:
        record = build(target, work, source, package)
    if staged.stat().st_size > limit:
        raise NeedFullOta(f"delta is {staged.stat().st_size / 2**20:.0f} MiB")
    sign(staged, signed)
    staged.unlink()
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_suffix(".partial")
    shutil.move(signed, partial)
    partial.replace(output)
    print(f"{output}: {output.stat().st_size / 2**20:.1f} MiB")
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="record a build from its full OTA")
    record.add_argument("ota", type=Path)
    make = commands.add_parser("make", help="make a delta from a recorded build to a full OTA")
    make.add_argument("source", help="build number (ro.build.version.incremental)")
    make.add_argument("ota", type=Path)
    make.add_argument("output", type=Path)
    args = parser.parse_args()
    with zipfile.ZipFile(args.ota) as archive, workspace(args.ota.resolve().parent, 4) as work:
        target = FullOta(archive)
        if args.command == "record":
            save_record(build(target, work))
            print(record_path(target.metadata["post-build-incremental"]))
            return
        try:
            save_record(make_delta(target, load_record(args.source), args.output.resolve(), work))
        except NeedFullOta as reason:
            raise SystemExit(f"No delta, use the full OTA: {reason}")


if __name__ == "__main__":
    main()
