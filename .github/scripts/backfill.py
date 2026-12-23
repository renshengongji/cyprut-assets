"""Backfill release metadata into release.json files.

Runs on GitHub Actions after a release is published, edited or deleted, and on a
periodic sweep of every release. For every asset on a release it records, in the
matching release.json:

    url          browser download URL
    hash         sha256 digest reported by GitHub
    size         asset size in bytes
    lastModified upload timestamp (the release asset's updated_at)

Metadata that is no longer backed by a release is removed: a version without a
release asset loses its release.json, and an entity without a media release loses
its "media" entry (the file too when it held nothing else). A missing release is
therefore the same as no published asset, not a stale copy of what was once there.

Nothing is hand-written: the digest comes from the API, so the manifest can never
drift from what is actually published.

Hand-maintained metadata (supportedVersions, the Launcher version) stays in
version.json and is never touched here, so an automatic backfill can never clobber
a manual edit.

The asset naming convention is v<version>.zip, and one release holds every version
of a single plugin (tag plugin/<id>), a data package of a plugin
(tag package/<id>/<package-id>) or the Launcher itself (tag launcher). Plugin ids
are the kebab-case directory names under launcher/plugins. A package id is its
relative directory path under launcher/plugins/<id>/packages, with directories
joined by "." (a legacy flat package directory is allowed to use the whole
dotted id as its name).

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


def asset_version(asset_name: str) -> str | None:
    """Return the version named by a v<version>.zip asset, or None."""
    if not asset_name.endswith(".zip"):
        return None
    version = asset_name[: -len(".zip")]
    if version.startswith("v"):
        version = version[1:]
    if not version or version in (".", "..") or "/" in version or "\\" in version:
        return None
    return version


# Existing release tags/assets still carry the package ids from before the
# cyprut-team rename. Resolve those ids to the current tree as well.
LEGACY_PACKAGE_IDS = {
    "owr.equipments.shared": "cyprut-team.shared",
}
LEGACY_PACKAGE_PREFIXES = {
    "owr.equipments.": "cyprut-team.equipments.",
}


def current_package_id(package_id: str) -> str:
    if package_id in LEGACY_PACKAGE_IDS:
        return LEGACY_PACKAGE_IDS[package_id]
    for legacy, current in LEGACY_PACKAGE_PREFIXES.items():
        if package_id.startswith(legacy):
            return current + package_id[len(legacy):]
    return package_id


def package_dir(plugin: str, package_id: str) -> Path | None:
    """Resolve a dotted package id to its leaf directory (tree or legacy flat)."""
    if not plugin or plugin in (".", "..") or "/" in plugin or "\\" in plugin:
        return None
    packages_root = ROOT / "launcher" / "plugins" / plugin / "packages"
    for candidate in dict.fromkeys((package_id, current_package_id(package_id))):
        segments = candidate.split(".")
        if not segments or any(not part or part in (".", "..") or "/" in part or "\\" in part for part in segments):
            return None
        nested = packages_root.joinpath(*segments)
        if nested.is_dir():
            return nested
        flat = packages_root / candidate
        if flat.is_dir():
            return flat
    return None


def package_dirs(plugin_dir: Path) -> list[Path]:
    packages_root = plugin_dir / "packages"
    if not packages_root.is_dir():
        return []
    return sorted(path.parent for path in packages_root.rglob("manifest.json") if path.is_file())


def version_dir_for(tag: str, asset_name: str) -> Path | None:
    """Map tag + asset name onto the directory that holds this version."""
    version = asset_version(asset_name)
    if version is None:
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
        entity = package_dir(plugin, package)
        return None if entity is None else entity / "versions" / version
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
            return package_dir(plugin, package)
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


def clear(path: Path) -> bool:
    """Drop the managed fields; delete the file once nothing is left.

    Used when the version no longer has a release asset, so a missing release
    leaves no version metadata behind. Returns True when the file changed.
    """
    if not path.is_file():
        return False
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        data = {}
    before = json.dumps(data, sort_keys=True)
    for key in MANAGED:
        data.pop(key, None)
    if json.dumps(data, sort_keys=True) == before:
        return False
    if not data:
        path.unlink()
        return True
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def launcher_version() -> str:
    """Return the Launcher version the update channel currently points at."""
    version_file = ROOT / "launcher" / "update" / "version.json"
    if not version_file.is_file():
        return ""
    return str(json.loads(version_file.read_text(encoding="utf-8-sig")).get("version") or "").strip()


def snapshot_changelogs() -> list[Path]:
    """Copy the Launcher release notes under the version they belong to.

    The hand-written files stay at launcher/update/changelog/<locale>.json; this writes
    the same text to launcher/update/changelog/<version>/<locale>.json, where the
    Launcher collects the notes of every version it updates through. Re-running is a
    no-op, and a corrected changelog overwrites the snapshot of the current version.
    """
    version = launcher_version()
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


def version_dirs():
    """Every local version directory (plugins and their data packages)."""
    plugins_root = ROOT / "launcher" / "plugins"
    if not plugins_root.is_dir():
        return
    for plugin_dir in sorted(plugins_root.iterdir()):
        if not plugin_dir.is_dir():
            continue
        versions_root = plugin_dir / "versions"
        if versions_root.is_dir():
            for version_dir in sorted(versions_root.iterdir()):
                if version_dir.is_dir():
                    yield version_dir
        packages_root = plugin_dir / "packages"
        if not packages_root.is_dir():
            continue
        for directory in package_dirs(plugin_dir):
            versions_root = directory / "versions"
            if versions_root.is_dir():
                for version_dir in sorted(versions_root.iterdir()):
                    if version_dir.is_dir():
                        yield version_dir


def entity_dirs():
    """Every local plugin and package directory (owners of media metadata)."""
    plugins_root = ROOT / "launcher" / "plugins"
    if not plugins_root.is_dir():
        return
    for plugin_dir in sorted(plugins_root.iterdir()):
        if not plugin_dir.is_dir():
            continue
        yield plugin_dir
        packages_root = plugin_dir / "packages"
        if not packages_root.is_dir():
            continue
        yield from package_dirs(plugin_dir)


def main() -> int:
    # Always sweep every release so metadata whose release is gone (deleted, or
    # lost in a rename) is removed. On a release event the triggering release is
    # added even if the list is a moment behind, unless it was just deleted.
    event = os.environ.get("GITHUB_EVENT_NAME")
    tags: list[str] = []
    page = 1
    while True:
        batch = api(f"/releases?per_page=100&page={page}")
        tags.extend(r["tag_name"] for r in batch)
        if len(batch) < 100:
            break
        page += 1

    if event == "release":
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        tag = payload["release"]["tag_name"]
        action = payload.get("action")
        print(f"release event -> {tag}")
        if action == "deleted":
            tags = [t for t in tags if t != tag]
        elif tag not in tags:
            tags.append(tag)
    print(f"sweeping {len(tags)} releases")

    changed: list[Path] = []
    failed: list[str] = []
    claimed_versions: set[Path] = set()
    claimed_media: set[Path] = set()
    for tag in tags:
        try:
            release = api(f"/releases/tags/{tag}")
        except Exception as e:
            # A partial sweep must never be committed: an unreachable release could mean
            # its metadata is stale, and pushing now would hide that.
            print(f"  FAIL {tag}: {e}")
            failed.append(tag)
            continue

        if tag.startswith("media/"):
            media_dir = media_entity_dir_for(tag)
            if media_dir is None or not media_dir.is_dir():
                print(f"  skip {tag}: no matching plugin/package directory")
                continue
            media: dict[str, dict] = {}
            for asset in release.get("assets", []):
                culture = media_culture(asset["name"])
                if culture is None:
                    print(f"  skip {tag}/{asset['name']}: not a <culture>.zip media asset")
                    continue
                media[culture] = media_entry(asset, media_dir / "release.json")
            claimed_media.add(media_dir)
            target = apply_media(media_dir, media)
            if target is not None:
                changed.append(target)
                print(f"  updated {target.relative_to(ROOT)}")
            else:
                print(f"  unchanged {media_dir.relative_to(ROOT)}/release.json")
            continue

        for asset in release.get("assets", []):
            version_dir = version_dir_for(tag, asset["name"])
            if version_dir is None:
                print(f"  skip {tag}/{asset['name']}: no matching version directory")
                continue
            if tag == "launcher":
                # A Launcher release keeps every archive, but update/release.json
                # describes only the version version.json currently points at.
                current = launcher_version()
                if not current or asset_version(asset["name"]) != current:
                    print(f"  skip {tag}/{asset['name']}: not launcher version {current or '(unset)'}")
                    continue
            # Only write where the hand-maintained version.json already exists; a release
            # may legitimately carry a version whose metadata has not landed yet.
            if not (version_dir / "version.json").is_file():
                print(f"  skip {tag}/{asset['name']}: {version_dir.relative_to(ROOT)}/version.json not on this branch")
                continue

            target = version_dir / "release.json"
            claimed_versions.add(version_dir)
            if apply(target, asset):
                changed.append(target)
                print(f"  updated {target.relative_to(ROOT)}")
            else:
                print(f"  unchanged {target.relative_to(ROOT)}")

    if failed:
        print(f"aborting: {len(failed)} release(s) could not be read: {', '.join(failed)}", file=sys.stderr)
        return 1

    # Remove metadata that no release backs. A release may be deleted, or may never
    # have existed for an entity copied from another branch: either way the Launcher
    # must see no release, not metadata left behind from an earlier state.
    for version_dir in version_dirs():
        if version_dir in claimed_versions:
            continue
        target = version_dir / "release.json"
        if clear(target):
            changed.append(target)
            print(f"  removed {target.relative_to(ROOT)}")

    update_dir = ROOT / "launcher" / "update"
    if update_dir not in claimed_versions:
        target = update_dir / "release.json"
        if clear(target):
            changed.append(target)
            print(f"  removed {target.relative_to(ROOT)}")

    for entity_dir in entity_dirs():
        if entity_dir in claimed_media:
            continue
        target = apply_media(entity_dir, {})
        if target is not None:
            changed.append(target)
            print(f"  removed media from {target.relative_to(ROOT)}")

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
