# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""SIRIUS 6.2.2 and ExtractTrees.jar discovery and auto-download."""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

import fcntl
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

# Deliberately pinned to 6.2.2; verify CLI flags and behavior before upgrading.
SIRIUS_VERSION = "6.2.2"
SIRIUS_DOWNLOAD_URL = (
    "https://github.com/sirius-ms/sirius/releases/download/"
    f"v{SIRIUS_VERSION}/sirius-{SIRIUS_VERSION}-linux-x64.zip"
)

EXTRACT_TREES_VERSION = "0.1.0"
EXTRACT_TREES_JAR_NAME = "ExtractTrees.jar"
EXTRACT_TREES_DOWNLOAD_URL = (
    "https://github.com/google-deepmind/extract_frag_trees/"
    f"releases/download/v{EXTRACT_TREES_VERSION}/{EXTRACT_TREES_JAR_NAME}"
)
# Pinned from the v0.1.0 release SHA256SUMS.txt.
EXTRACT_TREES_SHA256 = (
    "eb4770e803696d871010ea5faad5f21e0be7c6b17164056a25bbb96837247d6f"
)


def _find_existing_binary(binary_install_directory: str) -> str | None:
  """Locate an executable SIRIUS binary inside `binary_install_directory`."""
  root = binary_install_directory
  versioned = f"sirius-{SIRIUS_VERSION}-linux-x64"
  candidates = [
      os.path.join(root, "sirius", "bin", "sirius"),
      os.path.join(root, versioned, "bin", "sirius"),
      *sorted(glob.glob(os.path.join(root, "sirius*", "bin", "sirius"))),
  ]
  for candidate in candidates:
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
      return os.path.abspath(candidate)
  return None


def get_sirius_binary(
    binary_install_directory: str, *, auto_setup: bool, timeout_s: int
) -> str | None:
  """Returns the SIRIUS 6.2.2 binary path, or None if it is not available.

  With `auto_setup`, a missing SIRIUS is downloaded into the directory; the
  download and the extraction are each bounded by `timeout_s` seconds.
  """
  install_dir = os.path.abspath(binary_install_directory)
  existing = _find_existing_binary(install_dir)
  if existing or not auto_setup:
    return existing

  try:
    os.makedirs(install_dir, exist_ok=True)
    lock_f = open(os.path.join(install_dir, ".sirius_setup.lock"), "w")
  except OSError as exc:
    print(
        f"[sirius/setup] Cannot write to {install_dir}: {exc}", file=sys.stderr
    )
    return None
  # Serialize parallel downloads; another process may have finished meanwhile.
  with lock_f:
    fcntl.flock(lock_f, fcntl.LOCK_EX)
    return _find_existing_binary(install_dir) or _download_and_extract(
        install_dir, timeout_s
    )


def _remove_path(path: str) -> None:
  """Removes a file or directory tree; warns on stderr if that fails."""
  try:
    if os.path.isdir(path):
      shutil.rmtree(path)
    elif os.path.exists(path):
      os.remove(path)
  except OSError as exc:
    print(
        f"[sirius/setup] WARNING: could not remove {path!r}: {exc}",
        file=sys.stderr,
    )


def _download_and_extract(install_dir: str, timeout_s: int) -> str | None:
  """Download and unzip SIRIUS into `install_dir`; return the binary or None.

  The archive is unpacked into a staging directory inside `install_dir`; only
  a complete extraction is moved to `<install_dir>/sirius`. On any failure the
  staging directory and the archive are removed, so no partial install is left.
  """
  zip_path = os.path.join(install_dir, f"sirius-{SIRIUS_VERSION}-linux-x64.zip")
  staging_dir = None
  print(
      f"[sirius/setup] Downloading {SIRIUS_DOWNLOAD_URL} into {install_dir}",
      file=sys.stderr,
  )
  try:
    subprocess.run(
        [
            "curl",
            "-fsSL",
            "--max-time",
            str(timeout_s),
            "-o",
            zip_path,
            SIRIUS_DOWNLOAD_URL,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    staging_dir = tempfile.mkdtemp(dir=install_dir, prefix=".sirius_extract_")
    subprocess.run(
        ["unzip", "-qo", zip_path, "-d", staging_dir],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    extracted = _find_existing_binary(staging_dir)
    if not extracted:
      print(
          "[sirius/setup] SIRIUS binary not found after extraction.",
          file=sys.stderr,
      )
      return None
    # Move the extracted directory to <install_dir>/sirius/bin/sirius.
    os.replace(
        os.path.dirname(os.path.dirname(extracted)),
        os.path.join(install_dir, "sirius"),
    )
    final_bin = _find_existing_binary(install_dir)
  except (subprocess.SubprocessError, OSError) as exc:
    detail = getattr(exc, "stderr", None)
    print(
        "[sirius/setup] Download or extraction failed (--timeout_s="
        f"{timeout_s}): {exc}"
        + (f"\n{detail.strip()}" if detail else ""),
        file=sys.stderr,
    )
    return None
  finally:
    if staging_dir is not None:
      _remove_path(staging_dir)
    _remove_path(zip_path)
  if not final_bin:
    print(
        "[sirius/setup] SIRIUS binary not found after extraction.",
        file=sys.stderr,
    )
  return final_bin


def _find_existing_extract_trees_jar(
    binary_install_directory: str,
) -> str | None:
  """Locate `ExtractTrees.jar` inside `binary_install_directory`."""
  candidate = os.path.join(binary_install_directory, EXTRACT_TREES_JAR_NAME)
  if os.path.isfile(candidate):
    return os.path.abspath(candidate)
  return None


def get_extract_trees_jar(
    binary_install_directory: str, *, auto_setup: bool, timeout_s: int
) -> str | None:
  """Returns the `ExtractTrees.jar` path, downloading it if `auto_setup`."""
  install_dir = os.path.abspath(binary_install_directory)
  existing = _find_existing_extract_trees_jar(install_dir)
  if existing or not auto_setup:
    return existing

  try:
    os.makedirs(install_dir, exist_ok=True)
    lock_f = open(os.path.join(install_dir, ".extract_trees_setup.lock"), "w")
  except OSError as exc:
    print(
        f"[sirius/setup] Cannot write to {install_dir}: {exc}", file=sys.stderr
    )
    return None
  # Serialize parallel downloads; another process may have finished meanwhile.
  with lock_f:
    fcntl.flock(lock_f, fcntl.LOCK_EX)
    return _find_existing_extract_trees_jar(
        install_dir
    ) or _download_extract_trees_jar(install_dir, timeout_s)


def _download_extract_trees_jar(install_dir: str, timeout_s: int) -> str | None:
  """Download `ExtractTrees.jar` atomically into `install_dir`."""
  target_path = os.path.join(install_dir, EXTRACT_TREES_JAR_NAME)
  tmp_path = None
  print(
      f"[sirius/setup] Downloading {EXTRACT_TREES_DOWNLOAD_URL} into"
      f" {install_dir}",
      file=sys.stderr,
  )
  try:
    fd, tmp_path = tempfile.mkstemp(
        dir=install_dir, prefix=".extract_trees_", suffix=".jar.tmp"
    )
    os.close(fd)
    subprocess.run(
        [
            "curl",
            "-fsSL",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--max-time",
            str(timeout_s),
            "-o",
            tmp_path,
            EXTRACT_TREES_DOWNLOAD_URL,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    with open(tmp_path, "rb") as f:
      actual_sha256 = hashlib.sha256(f.read()).hexdigest()
    if (
        not EXTRACT_TREES_SHA256
        or actual_sha256 != EXTRACT_TREES_SHA256.lower()
    ):
      print(
          "[sirius/setup] ExtractTrees.jar SHA-256 mismatch "
          f"(expected {EXTRACT_TREES_SHA256!r}, got {actual_sha256!r}).",
          file=sys.stderr,
      )
      return None
    umask = os.umask(0)
    os.umask(umask)
    os.chmod(tmp_path, 0o666 & ~umask)
    os.replace(tmp_path, target_path)
    tmp_path = None
    return os.path.abspath(target_path)
  except (subprocess.SubprocessError, OSError) as exc:
    detail = getattr(exc, "stderr", None)
    print(
        "[sirius/setup] ExtractTrees.jar download failed (--timeout_s="
        f"{timeout_s}): {exc}"
        + (f"\n{detail.strip()}" if detail else ""),
        file=sys.stderr,
    )
    return None
  finally:
    if tmp_path is not None:
      _remove_path(tmp_path)
