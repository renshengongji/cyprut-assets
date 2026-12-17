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
of a single plugin (tag plugin/<id>), a data package of a plugin
(tag package/<id>/<package-id>) or the Launcher itself (tag launcher).

Each release kind lives in its own tag namespace so no tag can ever be a path
prefix of another (git refs cannot be both a file and a directory):

    plugin/<id>                    plugin versions
    package/<id>/<package-id>      data package versions
    media/plugin/<id>              plugin media previews
    media/package/<id>/<package-id>  data package media previews

Media previews (thumbnail + gallery) live in their own releases, one zip per
locale:

    tag media/plugin/<id>                    assets <culture>.zip
    tag media/package/<id>/<package-id>      assets <culture>.zip

Each zip holds thumbnail.<ext> and gallery/*. Their metadata is collected in a
generated release.json next to manifest.json (same directory as manifest.json),
under a "media" key:

    {"media": {"en-US": {"url": ..., "hash": ..., "size": ..., "lastModified": ...}, ...}}

The entity-level release.json is bot-owned; other keys in it are preserved.

Besides the release metadata this script keeps one directory of Launcher release
notes per version: launcher/update/changelog/<version>/<locale>.json. It is a
snapshot of the hand-written launcher/update/changelog/<locale>.json taken while
version.json names that version, so the Launcher can list the notes of every
version an update skips over. The flat files stay because clients released before
versioned changelogs read them.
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

CHANGELOG_ROOT = ROOT / "launcher" / "update" / "changelog"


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
        rest = tag[len("plugin/"):]
        if not rest or "/" in rest:
            return None
        return ROOT / "launcher" / "plugins" / rest / "versions" / version
    if tag.startswith("package/"):
        parts = tag[len("package/"):].split("/")
        if len(parts) != 2 or not all(parts):
            return None
        plugin, package = parts
        return ROOT / "launcher" / "plugins" / plugin / "packages" / package / "versions" / version
    return None


def media_entity_dir_for(tag: str) -> Path | None:
    """Map a media release tag onto the plugin/package directory that owns it.

    Media releases use tag media/plugin/<id> (plugins) or
    media/package/<id>/<package-id> (data packages).
    """
    if tag.startswith("media/plugin/"):
        rest = tag[len("media/plugin/"):]
        if rest and "/" not in rest:
            return ROOT / "launcher" / "plugins" / rest
        return None
    if tag.startswith("media/package/"):
        parts = tag[len("media/package/"):].split("/")
        if len(parts) == 2 and all(parts):
            plugin, package = parts
            return ROOT / "launcher" / "plugins" / plugin / "packages" / package
    return None


def media_culture(asset_name: str) -> str | None:
    """Return the locale of a media archive (<culture>.zip), or None."""
    if not asset_name.endswith(".zip"):
        return None
    culture = asset_name[: -len(".zip")]
    if culture and all(c.isalnum() or c == "-" for c in culture):
        return culture
    return None


def media_entry(asset: dict, path: Path) -> dict:
    digest = asset.get("digest") or ""
    if not digest.startswith("sha256:"):
        raise SystemExit(f"{path}: asset {asset['name']} has no sha256 digest (got {digest!r})")
    return {
        "url": asset["browser_download_url"],
        "hash": digest,
        "size": asset["size"],
        "lastModified": asset["updated_at"],
    }


def apply_media(entity_dir: Path, media: dict[str, dict]) -> Path | None:
    """Write the media entries into <entity_dir>/release.json (next to manifest.json).

    Only the "media" key is managed here; other keys in the file are preserved for
    future release-level metadata. Returns the path when the file changed.
    """
    path = entity_dir / "release.json"
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    if not isinstance(data, dict):
        data = {}
    before = json.dumps(data, sort_keys=True)
    if media:
        data["media"] = {culture: media[culture] for culture in sorted(media)}
    else:
        data.pop("media", None)
    if json.dumps(data, sort_keys=True) == before:
        return None
    if not data:
        if path.is_file():
            path.unlink()
            return path
        return None
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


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


def snapshot_changelogs() -> list[Path]:
    """Copy the Launcher release notes under the version they belong to.

    The hand-written files stay at launcher/update/changelog/<locale>.json; this writes
    the same text to launcher/update/changelog/<version>/<locale>.json, where the
    Launcher collects the notes of every version it updates through. Re-running is a
    no-op, and a corrected changelog overwrites the snapshot of the current version.
    """
    version_file = ROOT / "launcher" / "update" / "version.json"
    if not version_file.is_file():
        return []
    version = str(json.loads(version_file.read_text(encoding="utf-8-sig")).get("version") or "").strip()
    if not version:
        return []

    changed: list[Path] = []
    for source in sorted(CHANGELOG_ROOT.glob("*.json")):
        target = CHANGELOG_ROOT / version / source.name
        text = source.read_text(encoding="utf-8-sig")
        if target.is_file() and target.read_text(encoding="utf-8-sig") == text:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        changed.append(target)
        print(f"  snapshotted {target.relative_to(ROOT)}")
    return changed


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

        media_dir = media_entity_dir_for(tag)
        media: dict[str, dict] = {}
        for asset in release.get("assets", []):
            if media_dir is not None:
                culture = media_culture(asset["name"])
                if culture is None:
                    print(f"  skip {tag}/{asset['name']}: not a <culture>.zip media asset")
                    continue
                media[culture] = media_entry(asset, media_dir / "release.json")
                continue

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

        if media_dir is not None:
            if not media_dir.is_dir():
                print(f"  skip {tag}: {media_dir.relative_to(ROOT)} is not a plugin/package directory")
                continue
            target = apply_media(media_dir, media)
            if target is not None:
                changed.append(target)
                print(f"  updated {target.relative_to(ROOT)}")
            else:
                print(f"  unchanged {media_dir.relative_to(ROOT)}/release.json")

    if failed:
        print(f"aborting: {len(failed)} release(s) could not be read: {', '.join(failed)}", file=sys.stderr)
        return 1

    snapshotted = snapshot_changelogs()
    changed.extend(snapshotted)
    metadata_files = len(changed) - len(snapshotted)

    if not changed:
        print("no changes")
        return 0

    if os.environ.get("BACKFILL_DRY_RUN") == "1":
        print(f"dry run: would commit {len(changed)} file(s)")
        return 0

    message = "backfill " + " and ".join(part for part in (
        f"{metadata_files} release metadata file(s)" if metadata_files else "",
        f"{len(snapshotted)} changelog snapshot(s)" if snapshotted else "",
    ) if part)

    # git wants repository-relative paths; absolute Windows paths with backslashes are
    # silently ignored by `git add`, which would leave nothing staged.
    relatives = [p.relative_to(ROOT).as_posix() for p in changed]

    for cmd in (
        ["git", "config", "user.name", "github-actions[bot]"],
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        ["git", "add", "--", *relatives],
        ["git", "commit", "-m", message],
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
