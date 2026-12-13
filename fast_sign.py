# Vmax
"""Run the unmodified sign_target_files_apks, signing in parallel.

The result is identical; only the temporary output zip is compressed less.
Usage: py3-cmd fast_sign.py <sign_target_files_apks> <its arguments...>
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import zipfile

tool = sys.argv[1]
sys.argv = [tool] + sys.argv[2:]
sys.path.insert(0, tool)
sys.executable = None  # as the tool's own launcher does

import add_img_to_target_files
import apex_utils
import common
import sign_target_files_apks as signer

output = os.path.abspath(sys.argv[-1])
# In RAM the archive is not worth compressing; on disk trade a little CPU for fewer writes
level = 0 if output.startswith("/dev/shm/") else 1
zip_init = zipfile.ZipFile.__init__
sign_apk, sign_apex, process = signer.SignApk, apex_utils.SignApex, signer.ProcessTargetFiles
pending = deque()


def init(self, file, *args, **kwargs):
    zip_init(self, file, *args, **kwargs)
    # Only the throwaway archive: zips inside APKs and APEXes must stay byte-identical
    if isinstance(file, (str, os.PathLike)) and os.path.abspath(file) == output:
        self.compresslevel = level


def take(data):
    size, crc, future = pending.popleft()
    if (size, crc) != (len(data), zipfile.crc32(data)):
        raise RuntimeError("Parallel signing lost its place")
    return future.result()


def parallel(archive, output_zip, misc_info, apk_keys, apex_keys, passwords, api, codenames,
             extension):
    """Sign ahead in the order the original loop will ask for the results."""
    def apk(info, name, key, compressed):
        return sign_apk(archive.read(info), key, passwords[key], api, codenames, compressed, name)

    def apex(info, payload, container, sign_tool):
        return sign_apex(misc_info["avb_avbtool"], archive.read(info), payload, container,
                         passwords, apk_keys, codenames, no_hashtree=None,
                         signing_args=common.OPTIONS.avb_extra_args.get("apex"),
                         sign_tool=sign_tool)

    special = common.SPECIAL_CERT_STRINGS
    with ThreadPoolExecutor(max(2, min(8, (os.cpu_count() or 2) // 2))) as pool:
        for info in archive.infolist():
            if info.filename.startswith("IMAGES/"):
                continue
            is_apk, compressed, skipped = signer.GetApkFileInfo(
                info.filename, extension, common.OPTIONS.skip_apks_with_path_prefix)
            future = None
            if is_apk and not skipped:
                name = os.path.basename(info.filename)
                name = name[:-len(extension)] if compressed else name
                if apk_keys[name] not in special:
                    future = pool.submit(apk, info, name, apk_keys[name], compressed)
            elif not is_apk and signer.IsApexFile(info.filename):
                payload, container, sign_tool = apex_keys[signer.GetApexFilename(info.filename)]
                if payload not in special and container not in special:
                    future = pool.submit(apex, info, payload, container, sign_tool)
            if future:
                pending.append((info.file_size, info.CRC, future))
        try:
            process(archive, output_zip, misc_info, apk_keys, apex_keys, passwords, api, codenames,
                    extension)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    if pending:
        raise RuntimeError("Parallel signing signed files that were not used")


zipfile.ZipFile.__init__ = init
signer.ProcessTargetFiles = parallel
signer.SignApk = lambda data, *args, **kwargs: take(data)
# Nested calls inside apex_utils do not go through SignApex, so this only affects the main loop
apex_utils.SignApex = lambda avbtool, data, *args, **kwargs: take(data)
# Rewrites the archive to store poorly compressed images, which is pointless here
add_img_to_target_files.OptimizeCompressedEntries = lambda path: None

try:
    signer.main(sys.argv[1:])
finally:
    common.Cleanup()
