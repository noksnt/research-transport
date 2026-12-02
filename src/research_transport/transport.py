"""Explicit, staged SCP transfers. No registry or snapshot dependencies."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from uuid import uuid4


class TransferError(RuntimeError):
    """A transfer or remote operation did not complete successfully."""


class VerificationError(TransferError):
    """The transferred content differs from the source inventory."""


@dataclass(frozen=True)
class _Tree:
    kind: str
    # relative path -> (kind, size, sha256); directory size and hash are None.
    entries: dict[str, tuple[str, int | None, str | None]]


def _host(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("host must be an SSH hostname or alias (no user@, spaces or options)")
    return value


def _component(name: str) -> None:
    # Conservative common subset of Windows and macOS filenames; also avoids
    # SFTP glob metacharacters in remote arguments.
    if (not name or name in (".", "..") or name[-1] in " ."
            or any(ord(c) < 32 or c in '<>:"/\\|?*[]' for c in name)
            or name.split(".")[0].rstrip().upper() in
            {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *[f"{p}{i}" for p in ("COM", "LPT") for i in "123456789¹²³"]}):
        raise ValueError(f"Unsupported cross-platform path component: {name!r}")


def _windows_path(value: str | PureWindowsPath) -> str:
    text = str(value).replace("\\", "/").rstrip("/")
    if not re.fullmatch(r"[A-Za-z]:/.+", text):
        raise ValueError("remote path must be an absolute Windows drive path, e.g. D:/work/file")
    for name in text[3:].split("/"):
        _component(name)
    return text[0].upper() + text[1:]


def _scp_path(host: str, path: str) -> str:
    return f"{host}:/{path}"


def _run(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, check=False)
    except OSError as exc:
        raise TransferError(f"Cannot start {argv[0]}: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise TransferError(f"{argv[0]} exited with {result.returncode}: {detail}")
    return result.stdout.decode("utf-8-sig")


def _local_path(value: str | os.PathLike) -> Path:
    path = Path(value).expanduser().absolute()
    # Resolve parent aliases (e.g. macOS /var -> /private/var), not the leaf.
    if path == path.parent:
        raise ValueError("filesystem roots cannot be transferred")
    return path.parent.resolve(strict=True) / path.name


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def _digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def _local_tree(path: Path, hashes: bool) -> _Tree:
    entries = {}

    def visit(item: Path, relative: str) -> str:
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"Symbolic link or reparse point not supported: {item}")
        if stat.S_ISDIR(info.st_mode):
            if relative:
                entries[relative] = ("directory", None, None)
            for child in sorted(item.iterdir()):
                _component(child.name)
                visit(child, f"{relative}/{child.name}" if relative else child.name)
            return "directory"
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Not a regular file or directory: {item}")
        entries[relative] = ("file", info.st_size, _digest(item) if hashes else None)
        return "file"

    tree = _Tree(visit(path, ""), entries)
    _validate_tree(tree, hashes)
    return tree


def _validate_tree(tree: _Tree, hashes: bool) -> None:
    if tree.kind not in ("file", "directory"):
        raise ValueError("Invalid root type")
    if tree.kind == "file" and set(tree.entries) != {""}:
        raise ValueError("Invalid file inventory")
    seen = set()
    for rel, (kind, size, digest) in tree.entries.items():
        if rel:
            if tree.kind != "directory":
                raise ValueError("File inventory has children")
            for part in rel.split("/"):
                _component(part)
            parent = rel.rpartition("/")[0]
            if parent and tree.entries.get(parent) != ("directory", None, None):
                raise ValueError(f"Missing parent directory: {rel}")
        elif tree.kind != "file" or kind != "file":
            raise ValueError("Invalid empty relative path")
        folded = rel.casefold()
        if folded in seen:
            raise ValueError(f"Case-insensitive path collision: {rel}")
        seen.add(folded)
        if kind == "file":
            if type(size) is not int or size < 0 or (hashes and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest))) or (not hashes and digest is not None):
                raise ValueError(f"Invalid file metadata: {rel}")
        elif kind != "directory" or size is not None or digest is not None:
            raise ValueError(f"Invalid directory metadata: {rel}")


# All user values are JSON, encoded separately from the PowerShell program.
# EncodedCommand is UTF-16LE, compatible with Windows PowerShell 5.1.
_PS_HEADER = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$ProgressPreference = 'SilentlyContinue'
$d = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DATA__')) | ConvertFrom-Json
function CheckItem($p) {
    $i = Get-Item -LiteralPath $p -Force
    $a = $i
    while ($null -ne $a) {
        if ($a.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point: $($a.FullName)" }
        if ($a -is [IO.DirectoryInfo]) { $a = $a.Parent } else { $a = $a.Directory }
    }
    return $i
}
"""
_PS_ACTIONS = {
    "inventory": r"""
function Walk($i, [string]$rel) {
    if ($i.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point: $($i.FullName)" }
    if ($i -is [IO.DirectoryInfo]) {
        if ($rel -ne '') { [pscustomobject]@{path=$rel;kind='directory';size=$null;sha256=$null} }
        foreach ($c in $i.GetFileSystemInfos()) {
            $r = $c.Name
            if ($rel -ne '') { $r = $rel + '/' + $r }
            Walk $c $r
        }
    } elseif ($i -is [IO.FileInfo]) {
        $h = $null
        if ($d.hashes) { $h = (Get-FileHash -LiteralPath $i.FullName -Algorithm SHA256).Hash.ToLowerInvariant() }
        [pscustomobject]@{path=$rel;kind='file';size=$i.Length;sha256=$h}
    } else { throw 'Unsupported item type' }
}
$i = CheckItem $d.path
$kind = 'file'
if ($i -is [IO.DirectoryInfo]) { $kind = 'directory' }
$result = @{kind=$kind;entries=@(Walk $i '')}
ConvertTo-Json -InputObject $result -Depth 6 -Compress
""",
    "prepare": r"""
$p = CheckItem ([IO.Path]::GetDirectoryName($d.destination))
if ($p -isnot [IO.DirectoryInfo]) { throw 'Destination parent is not a directory' }
if (Test-Path -LiteralPath $d.destination) { throw 'Destination already exists' }
if (Test-Path -LiteralPath $d.stage) { throw 'Staging path already exists' }
New-Item -ItemType Directory -Path $d.stage | Out-Null
'{}'
""",
    "publish": r"""
$i = CheckItem $d.payload
$p = CheckItem ([IO.Path]::GetDirectoryName($d.destination))
if (Test-Path -LiteralPath $d.destination) { throw 'Destination already exists' }
if ($i -is [IO.DirectoryInfo]) { [IO.Directory]::Move($i.FullName, $d.destination) }
else { [IO.File]::Move($i.FullName, $d.destination) }
'{}'
""",
    "cleanup": r"""
if (Test-Path -LiteralPath $d.stage) {
    $i = CheckItem $d.stage
    Remove-Item -LiteralPath $i.FullName -Recurse -Force
}
'{}'
""",
}


def _remote(host: str, action: str, **params):
    payload = base64.b64encode(json.dumps(params, ensure_ascii=False).encode("utf-8")).decode("ascii")
    script = _PS_HEADER.replace("__DATA__", payload) + "\n" + _PS_ACTIONS[action]
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # Windows cmd.exe (a common default SSH shell) has an 8191-character limit.
    if len(encoded) + 120 > 8191:
        raise ValueError("Remote command too long for Windows OpenSSH default shell")
    stdout = _run(["ssh", "-o", "BatchMode=yes", host, "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded])
    try:
        return json.loads(stdout)
    except (ValueError, TypeError) as exc:
        raise TransferError(f"Invalid JSON from Windows during {action}: {stdout[:300]!r}") from exc


def _remote_tree(host: str, path: str, hashes: bool) -> _Tree:
    data = _remote(host, "inventory", path=path, hashes=hashes)
    try:
        entries = {}
        for entry in data["entries"]:
            rel = entry["path"]
            if rel in entries:
                raise ValueError(f"Duplicate path: {rel}")
            entries[rel] = (entry["kind"], entry["size"], entry["sha256"])
        tree = _Tree(data["kind"], entries)
        _validate_tree(tree, hashes)
        return tree
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise TransferError(f"Invalid or unsupported remote inventory: {exc}") from exc


def _compare(before: _Tree, after: _Tree) -> None:
    if before.kind != after.kind:
        raise VerificationError("Transferred root type differs")
    for path in sorted(before.entries.keys() | after.entries.keys()):
        if before.entries.get(path) != after.entries.get(path):
            raise VerificationError(f"Transferred content differs at {path or '(root file)'}")


def _scp(source: str, destination: str, kind: str) -> None:
    argv = ["scp", "-B", "-q"]
    if kind == "directory":
        argv.append("-r")
    # Both local arguments are absolute paths; remote args are SFTP-style.
    _run(argv + [source, destination])


def _cleanup_remote(host: str, stage: str, original: BaseException | None) -> None:
    try:
        _remote(host, "cleanup", stage=stage)
    except Exception as exc:
        message = f"Could not remove remote staging directory {stage}: {exc}"
        if original is None:
            raise TransferError(f"Destination was published, but {message}") from exc
        raise TransferError(f"{original}; {message}") from original


def upload(source: str | os.PathLike, host: str, destination: str | PureWindowsPath, *, verify: bool = True) -> str:
    """Upload a file or directory to an exact Windows path. Return that path.

    Parent must already exist; destination must not exist. With verify=False,
    still compare names, types and sizes, but skip SHA-256. No concurrent writers.
    """
    host = _host(host)
    dest = _windows_path(destination)
    src = _local_path(source)
    before = _local_tree(src, verify)
    stage = dest.rsplit("/", 1)[0] + "/.research-transport-" + uuid4().hex
    payload = stage + "/payload"
    try:
        _remote(host, "prepare", destination=dest, stage=stage)
    except Exception as exc:
        # If SSH disconnected after creating the stage, ownership cannot be
        # confirmed. Do not delete anything; expose the possible orphan path.
        raise TransferError(f"Remote preparation failed (possible staging path: {stage}): {exc}") from exc
    original = None
    try:
        _scp(str(src), _scp_path(host, payload), before.kind)
        _compare(before, _remote_tree(host, payload, verify))
        try:
            _remote(host, "publish", payload=payload, destination=dest)
        except Exception as exc:
            raise TransferError(f"Publication failed or was not acknowledged; inspect {dest}: {exc}") from exc
    except BaseException as exc:
        original = exc
        raise
    finally:
        _cleanup_remote(host, stage, original)
    return dest


def download(host: str, source: str | PureWindowsPath, destination: str | os.PathLike, *, verify: bool = True) -> Path:
    """Download a file or directory to an exact local path. Return that Path."""
    host = _host(host)
    src = _windows_path(source)
    dest = _local_path(destination)
    if _exists(dest):
        raise FileExistsError(dest)
    before = _remote_tree(host, src, verify)
    stage = Path(tempfile.mkdtemp(prefix=".research-transport-", dir=dest.parent))
    payload = stage / "payload"
    try:
        _scp(_scp_path(host, src), str(payload), before.kind)
        _compare(before, _local_tree(payload, verify))
        if _exists(dest):
            raise FileExistsError(dest)
        # Same filesystem; callers must not concurrently create this destination.
        payload.rename(dest)
    finally:
        shutil.rmtree(stage)
    return dest
