# SPDX-License-Identifier: MIT
"""The Nebula programs: one pinned version, and nothing runs or is installed unless its fingerprint is the one listed here.

The fingerprints (SHA-256) come from the release's own SHASUM256.txt. To move to a newer version, change VERSION and every
fingerprint together, then run the tunnel tests.
"""

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from collections import namedtuple
from pathlib import Path

VERSION = "1.12.0"
SOURCE = "https://github.com/slackhq/nebula/releases/download/v{version}/{file}"
PROGRAMS = ("nebula", "nebula-cert")
MAX_DOWNLOAD = 40 * 1024 * 1024
MAX_PROGRAM = 60 * 1024 * 1024

Build = namedtuple("Build", "file archive nebula cert")
_ARM64 = Build("nebula-linux-arm64.tar.gz",
               "1279bdde8ccaa0e8c0f90276a295cb471a1d10b5a5308d68d3ed519803df503a",
               "4c095d53563e270b7a4f91a07949dbf44ed2944ff9efac9314f5f48c8b21a298",
               "2f5e5a390e3bd1bf25891ab6296228c35e182de80b262ed70111bc47dec01259")
_ARM7 = Build("nebula-linux-arm-7.tar.gz",
              "776fb7f0a5fc69db9b897bd09f40e46e888a508f1fec4b3c2df9972b3dc7782f",
              "267f34e4fa910150f9317e1c54b2199c910c70a5fac2a18397fa15e21aedcf17",
              "3456a5ad6b292b74f4bf7723916ef9a1795809864a0e4e5ff0b3c497765c78db")
_AMD64 = Build("nebula-linux-amd64.tar.gz",
               "44bf6ae565cf7e5391ca49e8c5f9e3b825755c385eacf79a1f0d28a0b7d3fe51",
               "52639c7003d6f431ab747e30a234c3810841e1fa8d5d8c571a3b7ae6445e22a0",
               "1def0b8f637e0012bba6bb4478e857cb65ae060c04de7ea4247670a8ed17cdd6")
BUILDS = {"aarch64": _ARM64, "arm64": _ARM64, "armv7l": _ARM7, "x86_64": _AMD64, "amd64": _AMD64}


class LinkProgramError(Exception):
    """Something the owner should read. Nothing was installed."""


def build_for(machine=None):
    machine = (machine or platform.machine()).lower()
    if machine not in BUILDS:
        raise LinkProgramError(f"The Link doesn't run on this kind of processor ({machine}). It needs a 64-bit computer, or a "
                               "Raspberry Pi 2 or newer. Nothing was installed.")
    return BUILDS[machine]


def fingerprint(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expect(path, wanted, what):
    if fingerprint(path) != wanted:
        raise LinkProgramError(f"{what} isn't the one this version expects, so it wasn't used. Nothing was installed. Try again "
                               "later; if it keeps happening, tell support.")


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise LinkProgramError("The download was sent to an address that isn't encrypted, so it was stopped. Nothing was installed.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(build, target, opener=None):
    """Fetch the release file. What arrives isn't trusted until unpack() has checked it."""
    opener = opener or urllib.request.build_opener(_HttpsOnly)
    size = 0
    try:
        with opener.open(SOURCE.format(version=VERSION, file=build.file), timeout=60) as response, open(target, "wb") as f:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_DOWNLOAD:
                    raise LinkProgramError("The download is bigger than it should be, so it was stopped. Nothing was installed.")
                f.write(chunk)
    except OSError as error:
        raise LinkProgramError(f"Couldn't download the Link ({type(error).__name__}). Check the internet connection and try again. "
                               "Nothing was installed.") from None


def unpack(build, archive, folder):
    """Check the release file, then take out the two programs by name and check each one."""
    _expect(archive, build.archive, "The downloaded file")
    wanted = dict(zip(PROGRAMS, (build.nebula, build.cert), strict=True))
    with tarfile.open(archive, "r:gz") as tar:
        for name, known in wanted.items():
            try:
                member = tar.getmember(name)
            except KeyError:
                member = None
            if member is None or not member.isfile() or member.size > MAX_PROGRAM:
                raise LinkProgramError("The downloaded file doesn't hold what it should. Nothing was installed.")
            target = Path(folder) / name  # Our own name, never a path from inside the file.
            with tar.extractfile(member) as source, open(target, "wb") as f:
                shutil.copyfileobj(source, f)
            _expect(target, known, f"The program {name}")
            target.chmod(0o755)


def installed(folder, machine=None):
    """True when both programs are there and are exactly the pinned ones."""
    build = build_for(machine)
    try:
        return [fingerprint(Path(folder) / name) for name in PROGRAMS] == [build.nebula, build.cert]
    except OSError:
        return False


def install(folder, machine=None, fetch=download):
    """Put the pinned programs in folder. Returns False when they were already there. On any problem the old ones stay."""
    folder, build = Path(folder), build_for(machine)
    if installed(folder, machine):
        return False
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".new-") as work:
        archive = Path(work) / "download"
        fetch(build, archive)
        unpack(build, archive, work)
        for name in PROGRAMS:
            os.replace(Path(work) / name, folder / name)
    return True


if __name__ == "__main__":  # Used by the tunnel tests: python3 -m engine.link.program FOLDER
    try:
        print("Installed." if install(sys.argv[1]) else "Already there.")
    except LinkProgramError as error:
        sys.exit(str(error))
