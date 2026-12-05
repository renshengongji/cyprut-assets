"""Backfill release metadata into release.json files.

Runs on GitHub Actions after a release is published or edited. For every asset on
the release it records, in the matching release.json:

    url          browser download URL
    hash         sha256 digest reported by GitHub
    size         asset size in bytes
    lastModified upload timestamp (the release asset's updated_at)

Nothing is hand-written: the digest comes from the API, so the manifest can never
drift from what is actually published.

Hand-maintained metadata (supportedVersions, the Launcher version) stays in
version.json and is never touched here, so an automatic backfill can never clobber
a manual edit.

The asset naming convention is v<version>.zip, and one release holds every version
of a single plugin (tag plugin/<id>) or the Launcher itself (tag launcher).
"""

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "renshengongji/cyprut-assets")
API = f"https://api.github.com/repos/{REPO}"
ROOT = Path(__file__).resolve().parents[2]

# Fields this script owns; release.json contains nothing else.
MANAGED = ("url", "hash", "size", "lastModified")


def api(path: str):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "backfill"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(API + path, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def version_dir_for(tag: str, asset_name: str) -> Path | None:
    """Map tag + asset name onto the directory that holds this version."""
    if not asset_name.endswith(".zip"):
        return None
    version = asset_name[: -len(".zip")]
    if version.startswith("v"):
        version = version[1:]
    if not version:
        return None

    if tag == "launcher":
        return ROOT / "launcher" / "update"
    if tag.startswith("plugin/"):
        plugin = tag[len("plugin/"):]
        if not plugin:
            return None
        return ROOT / "launcher" / "plugins" / plugin / "versions" / version
    return None


def apply(path: Path, asset: dict) -> bool:
    """Write the managed fields. Returns True when the file content changed."""
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    before = {k: data.get(k) for k in MANAGED}

    digest = asset.get("digest") or ""
    if not digest.startswith("sha256:"):
        raise SystemExit(f"{path}: asset {asset['name']} has no sha256 digest (got {digest!r})")

    data["url"] = asset["browser_download_url"]
    data["hash"] = digest
    data["size"] = asset["size"]
    data["lastModified"] = asset["updated_at"]

    if {k: data.get(k) for k in MANAGED} == before:
        return False

    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def main() -> int:
    # Which release triggered us, if any; otherwise sweep every release.
    event = os.environ.get("GITHUB_EVENT_NAME")
    if event == "release":
        tag = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["release"]["tag_name"]
        tags = [tag]
        print(f"release event -> {tag}")
    else:
        tags = [r["tag_name"] for r in api("/releases?per_page=100")]
        print(f"sweeping {len(tags)} releases")

    changed: list[Path] = []
    failed: list[str] = []
    for tag in tags:
        try:
            release = api(f"/releases/tags/{tag}")
        except Exception as e:
            # A partial sweep must never be committed: an unreachable release could mean
            # its metadata is stale, and pushing now would hide that.
            print(f"  FAIL {tag}: {e}")
            failed.append(tag)
            continue

        for asset in release.get("assets", []):
            version_dir = version_dir_for(tag, asset["name"])
            if version_dir is None:
                print(f"  skip {tag}/{asset['name']}: no matching version directory")
                continue
            # Only write where the hand-maintained version.json already exists; a release
            # may legitimately carry a version whose metadata has not landed yet.
            if not (version_dir / "version.json").is_file():
                print(f"  skip {tag}/{asset['name']}: {version_dir.relative_to(ROOT)}/version.json not on this branch")
                continue

            target = version_dir / "release.json"
            if apply(target, asset):
                changed.append(target)
                print(f"  updated {target.relative_to(ROOT)}")
            else:
                print(f"  unchanged {target.relative_to(ROOT)}")

    if failed:
        print(f"aborting: {len(failed)} release(s) could not be read: {', '.join(failed)}", file=sys.stderr)
        return 1

    if not changed:
        print("no changes")
        return 0

    if os.environ.get("BACKFILL_DRY_RUN") == "1":
        print(f"dry run: would commit {len(changed)} file(s)")
        return 0

    # git wants repository-relative paths; absolute Windows paths with backslashes are
    # silently ignored by `git add`, which would leave nothing staged.
    relatives = [p.relative_to(ROOT).as_posix() for p in changed]

    for cmd in (
        ["git", "config", "user.name", "github-actions[bot]"],
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        ["git", "add", "--", *relatives],
        ["git", "commit", "-m", f"backfill release metadata ({len(changed)} file(s))"],
        ["git", "push"],
    ):
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stdout, r.stderr, file=sys.stderr)
            return 1
    print(f"committed {len(changed)} file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
