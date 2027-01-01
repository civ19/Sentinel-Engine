#!/usr/bin/env python3
"""
sentinel.py -- Sentinel firmware tooling.

Four subcommands, one job each:

    verify   gate ONE firmware binary. Is it a valid Sentinel app image, and what version is it?
    publish  verify, then rename + copy into the server's firmware directory, plus a manifest
    serve    own the Spring Boot process for one OTA; stop it when the device is done
    deploy   publish + serve

Standard library only -- no pip install -- so this runs unchanged in python:3.12-slim in CI.

Exit codes. Jenkins gates on these, so they are part of the interface, not decoration:
    0  ok
    2  the device aborted the download mid-stream   (serve)
    3  timed out waiting for the device             (serve)
    4  the binary failed a gate
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import struct
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# The binary layout. These four numbers are the whole reason this script exists
# and they are NOT guesswork -- they were read off a real binary:
#
#   byte 0x00 = E9          every ESP image, app or bootloader
#   0x20      = ABCD5432    app descriptor magic -- app images ONLY
#   0x30      = "1.1.0"     version, NUL-terminated ASCII
#   0x50      = "Sentinel-Engine"
#
# 0x20 is not arbitrary: 0x18 is the ESP image header (8 basic + 17 extended,
# padded) and 0x08 is the first segment's header, so the app descriptor starts
# at 0x18 + 0x08. Inside esp_app_desc_t: magic(4) + secure_version(4) +
# reserv1[2](8) = 16 bytes, so version[] sits at 0x20 + 0x10.
#
# If the firmware layout ever changes, this block is the only thing to re-check.
# ---------------------------------------------------------------------------

IMAGE_MAGIC     = 0xE9        # byte 0
APP_DESC_OFFSET = 0x20        # where esp_app_desc_t starts in the file
APP_DESC_MAGIC  = 0xABCD5432  # "magic_word" of esp_app_desc_t
VERSION_OFFSET  = 0x30        # APP_DESC_OFFSET + 0x10
PROJECT_OFFSET  = 0x50        # APP_DESC_OFFSET + 0x30
FIELD_LEN       = 32          # version / project_name / idf_ver are all char[32]

OTA_PARTITION   = 0x200000    # ota_0 size from sentinel_firmware/partitions.csv

# How many bytes we need to read from the head of the file to see every field
# we touch. 0x90 is the last field offset, +32 for its length, with slack.
HEAD_LEN = 0x100


class VerifyError(Exception):
    """A binary failed a gate. The message is what the user sees on stderr."""


# ---------------------------------------------------------------------------
# Where things live
# ---------------------------------------------------------------------------

def repo_root() -> Path:
    """The repo root, derived from this file's own location.

    __file__ is tools/sentinel.py, so .parent is tools/ and .parent.parent is
    the repo root. Deriving it this way means the script works from ANY current
    directory -- which matters, because CI invokes it from the workspace root
    and you will invoke it from inside sentinel_firmware/ about half the time.
    """
    return Path(__file__).resolve().parent.parent


def cmake_project_version() -> str | None:
    """Read `project(<name> VERSION <x.y.z>)` out of the firmware CMakeLists.

    This is the ONE place the firmware version is declared for the build, so
    it is what the binary's version field must agree with. Returning None means
    'couldn't find it' -- the caller treats that as a warning, not a failure,
    because a bare binary should still be verifiable outside a checkout.
    """
    cmakelists = repo_root() / "sentinel_firmware" / "CMakeLists.txt"
    if not cmakelists.is_file():
        return None
    text = cmakelists.read_text(encoding="utf-8", errors="replace")
    # project(Sentinel-Engine VERSION 1.1.0)
    m = re.search(r"project\s*\(\s*(\S+)\s+VERSION\s+([0-9]+(?:\.[0-9]+)*)", text)
    return m.group(2) if m else None


# ---------------------------------------------------------------------------
# Reading the binary
# ---------------------------------------------------------------------------

def _cstr(buf: bytes, offset: int, length: int = FIELD_LEN) -> str:
    """Read a NUL-terminated ASCII string out of a fixed-width char[] field.

    The descriptor stores these as char[32] with a trailing NUL, so we read 32
    bytes, cut at the first NUL, and decode. errors="replace" so a corrupt
    binary prints something readable instead of raising UnicodeDecodeError --
    a bad gate message should never be a traceback.
    """
    raw = buf[offset:offset + length].split(b"\x00", 1)[0]
    return raw.decode("ascii", errors="replace")


def read_app_desc(path: Path) -> dict:
    """Pull the bits we care about out of one image file.

    Returns a dict: size, magic, version, project, sha256.
    Raises VerifyError with a specific message on the first failed gate.

    Order matters: cheapest and most-likely-to-catch failures first, so you
    fail in milliseconds on the wrong file rather than after hashing 1 MB.
    """
    if not path.is_file():
        raise VerifyError(f"no such file: {path}")

    size = path.stat().st_size
    if size == 0:
        raise VerifyError(f"{path.name} is empty (0 bytes)")

    with path.open("rb") as f:
        head = f.read(HEAD_LEN)

    if len(head) < PROJECT_OFFSET + FIELD_LEN:
        raise VerifyError(
            f"{path.name} is too short ({size} bytes) to contain an app descriptor"
        )

    # --- gate 1: ESP image magic ------------------------------------------
    # Catches "this is not an ESP image at all" -- a text file, a zip, a jar.
    if head[0] != IMAGE_MAGIC:
        raise VerifyError(
            f"{path.name}: byte 0 is 0x{head[0]:02X}, expected "
            f"0x{IMAGE_MAGIC:02X} (ESP image magic)"
        )

    # --- gate 2: does it fit in ota_0? ------------------------------------
    # An oversized image publishes fine locally and fails mid-flash, which is
    # the expensive place to find out. ota_0 is 0x200000 in partitions.csv.
    if size > OTA_PARTITION:
        raise VerifyError(
            f"{path.name} is {size} bytes, which exceeds the ota_0 partition "
            f"({OTA_PARTITION} bytes) by {size - OTA_PARTITION}"
        )

    # --- gate 3: app descriptor magic -------------------------------------
    # The one that matters. bootloader.bin passes gate 1 (it is an ESP image
    # too) but its descriptor magic is not 0xABCD5432 -- and
    # OTAService.getLatestFirmwarePath() picks the newest .bin in the directory
    # by mtime, so without this check a bootloader can be served as firmware.
    magic = struct.unpack_from("<I", head, APP_DESC_OFFSET)[0]
    if magic != APP_DESC_MAGIC:
        raise VerifyError(
            f"{path.name}: app descriptor magic at 0x{APP_DESC_OFFSET:X} is "
            f"0x{magic:08X}, expected 0x{APP_DESC_MAGIC:08X} -- this is not an "
            f"application image (bootloader.bin and ota_data_initial.bin are "
            f"ESP images too, but have no app descriptor)"
        )

    # --- gate 4: the version string ---------------------------------------
    version = _cstr(head, VERSION_OFFSET)
    if not version:
        raise VerifyError(f"{path.name}: app descriptor version field is empty")

    project = _cstr(head, PROJECT_OFFSET)

    return {
        "size": size,
        "version": version,
        "project": project,
        "sha256": sha256_of(path),
    }


def sha256_of(path: Path) -> str:
    """SHA-256 of the whole file, streamed in chunks.

    Read in chunks rather than one f.read() so a 2 MB image doesn't have to sit
    in memory. Standard practice; also the same shape as the Java side.
    """
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# verify -- the gate
# ---------------------------------------------------------------------------

def cmd_verify(args) -> int:
    """Gate one binary and print what it is. Copies nothing."""
    path = Path(args.bin)
    info = read_app_desc(path)

    expected = cmake_project_version()
    if expected is not None and info["version"] != expected:
        # This one is a real failure, not a warning: the server compares the
        # device's version to the version encoded in the FILENAME, by string
        # equality (lastIndexOf('v') + 1). A mismatch means permanent 304.
        print(
            f"VERSION MISMATCH: binary says '{info['version']}', but "
            f"CMakeLists says '{expected}'. Bump one of them.",
            file=sys.stderr,
        )
        return 4

    if info["project"] != "Sentinel-Engine":
        # Warning only: renaming the project should not break the gate.
        print(f"note: project_name is '{info['project']}' (expected 'Sentinel-Engine')")

    print(f"file      : {path}")
    print(f"size      : {info['size']} bytes "
          f"({info['size'] / OTA_PARTITION * 100:.1f}% of ota_0)")
    print(f"version   : {info['version']}")
    print(f"project   : {info['project']}")
    print(f"sha256    : {info['sha256']}")
    print("OK")
    return 0


# ---------------------------------------------------------------------------
# publish -- verify, rename, copy, manifest
# ---------------------------------------------------------------------------

def cmd_publish(args) -> int:
    """Verify, then install the binary under the name the server expects.

    The filename contract is not optional. OTAService derives the served
    version from the filename:

        String baseName = fileName.substring(0, fileName.lastIndexOf('.'));
        String l_ver    = baseName.substring(baseName.lastIndexOf('v') + 1);

    so 'sentinel_v1.1.0.bin' yields "1.1.0", and 'Sentinel-Engine.bin' yields
    "Sentinel-Engine" -- which will never equal a device's version. The rename
    is the whole point of this subcommand.
    """
    src = Path(args.bin)
    info = read_app_desc(src)   # gate first: never copy a binary that can't boot

    expected = cmake_project_version()
    if expected is not None and info["version"] != expected:
        print(
            f"VERSION MISMATCH: binary says '{info['version']}', "
            f"CMakeLists says '{expected}'. Refusing to publish.",
            file=sys.stderr,
        )
        return 4

    target_name = f"sentinel_v{info['version']}.bin"

    # Where the server reads from. application.properties has
    #   sentinel.firmware.bin-dir=${BIN_PATH:../firmware_binaries/}
    # and '..' is relative to sentinel_server/sentinel-api/ (the jar's cwd),
    # so the default lives at sentinel_server/firmware_binaries.
    dest_dir = Path(args.dest) if args.dest else (
        repo_root() / "sentinel_server" / "firmware_binaries"
    )
    dest = dest_dir / target_name

    # A version that is already published is a silent no-op on the device:
    # version match -> 304 -> no flash. Say so loudly rather than let someone
    # wonder why nothing happened.
    if dest.exists() and not args.dry_run:
        print(f"WARNING: {dest.name} already exists. Re-publishing the same "
              f"version is a no-op on the device (it will get a 304).")

    manifest = {
        "version": info["version"],
        "file": target_name,
        "sha256": info["sha256"],
        "size": info["size"],
        "source": str(src),
    }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"version   : {info['version']}")
    print(f"sha256    : {info['sha256']}")
    print(f"manifest  : {manifest_path}")

    if args.dry_run:
        # --dry-run: everything above, minus the copy. This is the CI mode --
        # CI has no firmware_binaries/ and no device to serve, but it runs the
        # same gate and produces the same manifest.
        print(f"DRY RUN   : would copy {src.name} -> {dest}")
        return 0

    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)     # copy2 keeps mtime -- the server sorts by it
    print(f"published : {dest}")
    return 0



# Argument parsing n entry point


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sentinel.py",
        description="Sentinel firmware tooling.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="gate one firmware binary")
    v.add_argument("--bin", required=True, help="path to the IDF-built .bin")
    v.set_defaults(func=cmd_verify)

    pb = sub.add_parser("publish", help="verify and install a firmware binary")
    pb.add_argument("--bin", required=True)
    pb.add_argument("--dry-run", action="store_true",
                    help="verify + write the manifest, but copy nothing (CI mode)")
    pb.add_argument("--out", default="dist", help="where to write manifest.json")
    pb.add_argument("--dest", default=None,
                    help="override the firmware_binaries directory")
    pb.set_defaults(func=cmd_publish)

    # serve / deploy land in the next checkpoint. They need the access log,
    # which needs a properties change first.
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except VerifyError as e:
        # A failed gate is a normal outcome, not a crash: print the reason on
        # stderr and exit 4. No traceback -- the message IS the output.
        print(f"FAIL: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())