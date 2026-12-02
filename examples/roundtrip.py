"""Small opt-in real SSH smoke test. No research data is read or modified."""
import argparse
from pathlib import Path
import tempfile
from uuid import uuid4

from research_transport import upload, download


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="lab-analysis-pc")
    parser.add_argument("--remote-parent", default="D:/senta/work")
    parser.add_argument("--snapshot", action="store_true", help="Also test research-snapshot (install separately)")
    args = parser.parse_args()
    if args.snapshot:
        from research_snapshot import snapshot, load_snapshot, verify

    root = Path(tempfile.mkdtemp(prefix="research-transport-test-")).resolve()
    remote = args.remote_parent.replace("\\", "/").rstrip("/") + "/research-transport-test-" + uuid4().hex
    print(f"Local test files: {root}", flush=True)
    print(f"Remote test directory: {remote}", flush=True)

    # The first upload creates a test directory at a new, unique path.
    source = root / "source"
    source.mkdir()
    (source / "data.bin").write_bytes(bytes(range(256)))
    (source / "日本語 file.txt").write_text("hello\n", encoding="utf-8")
    (source / "empty directory").mkdir()
    (source / ".hidden").write_text("hidden\n", encoding="utf-8")
    upload(source, args.host, remote)
    received = download(args.host, remote, root / "received")
    assert (received / "data.bin").read_bytes() == (source / "data.bin").read_bytes()
    print("Directory roundtrip: OK", flush=True)

    upload(source / "data.bin", args.host, remote + "/renamed.bin")
    file = download(args.host, remote + "/renamed.bin", root / "single.bin")
    assert file.read_bytes() == (source / "data.bin").read_bytes()
    print("File roundtrip: OK", flush=True)

    if args.snapshot:
        for mode in ("copy", "reference"):
            snapdir = root / (mode + "_snapshot")
            snapshot(root=source, destination=snapdir, mode=mode)
            remote_snap = remote + "/" + snapdir.name
            upload(snapdir, args.host, remote_snap)
            restored = download(args.host, remote_snap, root / (mode + "_received"))
            snap = load_snapshot(restored)
            if mode == "copy":
                assert verify(snap).ok
            else:
                assert not (restored / "files").exists()
                assert verify(snap, root=source).ok
            print(f"Snapshot ({mode}) roundtrip: OK", flush=True)

    print("PASS: all requested roundtrips succeeded.")
    print("Test artifacts are retained at the two printed paths; remove manually if desired.")


if __name__ == "__main__":
    main()
