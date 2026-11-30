#!/usr/bin/env python3
"""Reconstruct the pinned candidate using the owner's authorized private base.

The public package contains the authored overlay and a minimal core delta.
It never contains the complete upstream core. Source is read-only; destination
must be new and outside both the source and this public package.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import stat
import subprocess


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def relative_name(name):
    value = Path(name)
    if value.is_absolute() or ".." in value.parts or not value.parts:
        raise RuntimeError("Invalid source manifest path")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    package = Path(__file__).resolve().parent
    base = args.source.resolve()
    destination = args.destination.resolve()
    if (not base.is_dir() or destination.exists() or base in destination.parents
            or package == destination or package in destination.parents):
        parser.error("Use an existing private source and a fresh destination outside source and public package")
    frozen = json.loads((package / "source-sha256.json").read_text())
    hooks = json.loads((package / "core-hooks-manifest.json").read_text())
    scope = json.loads((package / "publication-scope.json").read_text())
    if len({frozen["candidate_sha"], hooks["candidate_sha"], scope["candidate_sha"]}) != 1:
        raise RuntimeError("Candidate metadata disagrees")
    if (base / "RELEASE_COMMIT").read_text().strip() != hooks["production_sha"]:
        raise RuntimeError("Private base release marker changed; rebuild/retest the integration")
    patch = package / "core-hooks.patch"
    if digest(patch) != hooks["patch_sha256"]:
        raise RuntimeError("Core delta checksum mismatch")
    authored = set(scope["authored_files"])
    private = set(scope["private_core_files_omitted"])
    overlay = package / "overlay"
    actual_overlay = {str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()}
    if actual_overlay != authored or authored & private:
        raise RuntimeError("Public overlay differs from authorized file scope")
    if set(frozen["file_modes"]) != set(frozen["files"]):
        raise RuntimeError("Incomplete file mode manifest")
    selected = {}
    input_fingerprints = {}
    for name, expected in frozen["files"].items():
        relative = relative_name(name)
        path = overlay / relative if name in authored else base / relative
        if not path.is_file() or path.is_symlink():
            raise RuntimeError("Missing or symbolic-link source: " + name)
        if frozen["file_modes"][name] not in ("100644", "100755"):
            raise RuntimeError("Unsupported source mode: " + name)
        expected_input = hooks["base_core_sha256"].get(name, expected)
        fingerprint = digest(path)
        if fingerprint != expected_input:
            raise RuntimeError("Input fingerprint changed: " + name)
        selected[name] = path
        input_fingerprints[name] = fingerprint
    destination.mkdir(parents=True)
    for name, path in selected.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        target.chmod(int(frozen["file_modes"][name], 8) & 0o777)
    subprocess.run(["git", "apply", "--check", "--unidiff-zero", str(patch)], cwd=destination, check=True)
    subprocess.run(["git", "apply", "--unidiff-zero", str(patch)], cwd=destination, check=True)
    output_paths = {str(p.relative_to(destination)) for p in destination.rglob("*") if p.is_file()}
    bad_bytes = [name for name, expected in frozen["files"].items() if digest(destination / name) != expected]
    bad_modes = [name for name, mode in frozen["file_modes"].items()
                 if stat.S_IMODE((destination / name).stat().st_mode) != (int(mode, 8) & 0o777)]
    changed_inputs = [name for name, path in selected.items() if digest(path) != input_fingerprints[name]]
    if output_paths != set(frozen["files"]) or bad_bytes or bad_modes or changed_inputs:
        raise RuntimeError("Output bytes/modes/set mismatch or input changed")
    print(json.dumps({"candidate_sha": frozen["candidate_sha"], "production_sha": hooks["production_sha"],
                      "verified_files": len(frozen["files"]), "verified_modes": len(frozen["file_modes"]),
                      "authored_overlay_files": len(authored), "private_core_files_omitted": len(private),
                      "source_modified": False, "destination": str(destination),
                      "mismatches": [], "mode_mismatches": [], "changed_inputs": []}, sort_keys=True))


if __name__ == "__main__":
    main()
