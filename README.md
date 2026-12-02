# research-transport

A small file/directory transfer wrapper for macOS → Windows and Windows → macOS,
using the local OpenSSH `ssh` and `scp` commands. Independent of research-snapshot,
research-storage, HTCondor, and the analysis code. No third-party runtime Python dependencies.

Version: 0.1.0.

## Requirements

- Python 3.10 or later on the initiating machine (macOS is the intended client).
- OpenSSH client with SFTP-mode SCP (OpenSSH 9.0+), using its default SFTP protocol.
  Do not use legacy `scp -O`. Existing `~/.ssh/config`, key authentication,
  host-key verification and SSH aliases are reused. Batch mode means authentication
  and host-key prompts must already be resolved; do not disable host-key checking.
- Windows OpenSSH Server (SFTP enabled) and Windows PowerShell 5.1 (`powershell.exe`).
  The remote account needs read/write access to the selected paths, not administrator privileges.
  Python is not required on Windows. No script is installed on Windows.
- An existing destination parent directory on either machine. Use absolute drive paths
  such as `D:/senta/work/file` for the remote endpoint. No UNC paths or drive roots.
- Inputs must not be modified during transfer; destinations/staging directories must
  not be concurrently modified by another process.

## Installation and tests

```sh
cd ~/Documents/code/research-transport
uv venv
uv pip install -e .
uv run --no-sync python -m unittest discover -s tests -v
```

Or `python -m pip install -e .` in an existing virtual environment. The unit tests
use a temporary filesystem double and mocked subprocess calls, not a live Windows
server. On case-insensitive filesystems the case-collision test may be skipped.

## API

```python
from research_transport import upload, download, TransferError, VerificationError

remote_path = upload(
    source="snapshots/glmm_code_001",
    host="lab-analysis-pc",
    destination="D:/senta/work/glmm_code_001",
)

local_path = download(
    host="lab-analysis-pc",
    source="D:/senta/work/glmm_code_001",
    destination="results/glmm_code_001",
)
```

Create `results/` first, for example `Path("results").mkdir(exist_ok=True)`.
Both `source` and `destination` identify the file/directory itself, not a container
for the basename. `upload()` returns the normalized Windows path (`str`);
`download()` returns an absolute local `Path`. Backslashes in Windows paths
are accepted; use raw Python strings or forward slashes. `host` is a configured SSH
alias or hostname, not a username or a shell expression. A Windows path is converted
to the SCP SFTP argument `host:/D:/...` internally.

Both functions accept the keyword-only `verify=True` (default). With this option,
SHA-256 is computed at the source before copying and at the destination after copying.
The relative paths, file sizes, file/directory types, and empty directories must also match.
With `verify=False`, the SHA-256 calculation is skipped, but names, types and sizes
are still checked. Equal sizes alone cannot detect same-size content changes.

A Snapshot directory is just an ordinary directory to Transport. A Copy Snapshot
is sent with its payload; a Reference Snapshot contains only its manifest. There is
no special parsing of manifests, dereferencing, or automatic registry update.

## Transfer lifecycle

1. Inspect the source, rejecting symbolic links and unsupported file types.
2. Check that the target is absent and its parent exists. Create a uniquely named
   sibling staging directory (`.research-transport-<uuid>`).
3. SCP directly to the new `payload` path inside the staging directory.
4. Compare the source inventory with the transferred payload, including SHA-256 by default.
5. Move the validated payload to the exact destination; remove the staging directory.

This avoids making an incomplete transfer look like a finished one. Existing targets
are not intentionally overwritten. A local rename is not a race-proof no-clobber
operation on all filesystems; do not use concurrent writers for the same destination.
Remote moves use .NET `File.Move` / `Directory.Move`, which reject existing targets.
The client uses argument arrays rather than a local shell. Remote PowerShell commands
use `-EncodedCommand` with separately base64-encoded JSON arguments (not interpolation
into executable PowerShell expressions). Windows `Get-FileHash` provides remote SHA-256.

## Error handling

`TransferError` reports SSH/SCP errors and invalid remote responses.
`VerificationError` (a subclass) reports a difference in the transferred inventory.
Local path/I/O failures may raise `ValueError`, `FileNotFoundError`, `FileExistsError`,
or other ordinary Python `OSError` subclasses. A remote existing destination raises
`TransferError`. Errors are not silently ignored. No automatic retries are made.

After an error, the owned staging directory is removed if possible. If the network
is unavailable, the remote directory may remain; the error reports its path. When
SSH fails during creation or final publication, the server may have completed the
operation without sending an acknowledgement. Inspect the reported path before
retrying. Never delete an existing final destination automatically. A force-killed
client can also leave a staging directory; inspect and remove only its own leftover
staging directory manually. A successful publication followed by a cleanup failure
is reported as such (the final data may already exist).

## Real Windows roundtrip (opt-in)

Run only after SSH/SCP are already working. The following creates a uniquely named,
small test directory under `D:/senta/work`, and a local temporary directory. It
transfers a binary file, a nested/empty directory, a hidden file, and a name containing
Japanese characters and a space. No real research data is used. Test artifacts
are intentionally retained for inspection; the script prints their exact locations.

```sh
uv run --no-sync python examples/roundtrip.py
```

Expected final output: `PASS: all requested roundtrips succeeded.`
If needed, pass `--host` or `--remote-parent` explicitly. The remote parent must
exist and be writable. Do not use a Windows user-home folder for research files.

Optional cross-library test (not a runtime dependency):

```sh
uv pip install -e ../research-snapshot
uv run --no-sync python examples/roundtrip.py --snapshot
```

This also sends a tiny Copy and Reference Snapshot, downloads both and checks them
with the existing Snapshot API. Adjust the editable install path if necessary.

## Deliberate limits

- No SSH server configuration, password storage, compression/ZIP, incremental sync,
  automatic retry/resume, parallel transfer, remote-to-remote transfer, registry
  integration, or job management. No transfer progress UI; operations are synchronous.
- Ordinary files/directories only. Symlinks and Windows reparse points in the
  transferred tree are rejected; local parent aliases are resolved (e.g. `/var`
  on macOS), and remote ancestor reparse points are rejected. This is not a sandbox
  against a malicious or concurrently modified filesystem.
- For portability, reject Windows-invalid/reserved names, trailing dots/spaces,
  `[` and `]` (SFTP glob syntax), and case-fold collisions. Spaces and Unicode are
  allowed; if a filesystem changes filename normalization the exact inventory
  comparison may fail. Long paths remain subject to Windows/PowerShell/OpenSSH
  limits. Absolute drive paths only on Windows.
- Preserve file bytes and relative names, not ownership, ACLs, timestamps, modes,
  extended attributes, or filesystem-specific metadata. Filesystems and OpenSSH
  implementations may differ; no claim of compatibility with all filesystems.
- The source inventory is in memory; SHA-256 reads the complete input and output.
  Intended for selected code/data/results rather than repeated transfers of 265 GB
  raw data. For large datasets already copied manually, use the separate Storage
  Registry and Snapshot verification instead.
- Unit tests and package install are tested on Linux/Python 3.13.5. This environment
  does not have SSH/SCP or Windows PowerShell available. The actual OpenSSH/Windows
  invocation and real Mac–Windows roundtrip still require the smoke test above.
