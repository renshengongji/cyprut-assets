#!/usr/bin/env python3
"""Make a target Cyprut assets repo an exact mirror of a source assets repo.

Invoked by ``.github/workflows/sync-main-to-dev.yml`` and
``.github/workflows/sync-dev-to-main.yml`` (manual workflow_dispatch), or locally
with ``GH_TOKEN`` set.  For source -> target it:

1. mirrors every git tag (missing tags are pushed, moved tags force-updated);
2. mirrors every published GitHub Release and its assets, so target's release
   set equals source's (target-only releases/assets are deleted);
3. force-pushes source ``main`` onto target ``main`` (same commit, same history);
4. dispatches target's own ``backfill-release-metadata.yml`` workflow so the
   target's ``release.json`` files point at the target's own release URLs,
   digests and upload timestamps (never the source's);
5. verifies the result: source main is an ancestor of target main, only
   ``release.json`` / changelog snapshots differ, no source release URL is left
   in the target, and tags/releases/assets match the source.

Every step is idempotent: rerun the workflow after any failure and it converges.
``--dry-run`` only reads from GitHub and prints the plan.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
UPLOADS = "https://uploads.github.com"
BACKFILL_WORKFLOW = "backfill-release-metadata.yml"
SYNC_WORKFLOWS = ("sync-main-to-dev.yml", "sync-dev-to-main.yml")
ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}
MAIN = "main"


class SyncError(Exception):
    pass


# --------------------------------------------------------------------------- #
# GitHub API
# --------------------------------------------------------------------------- #

def _token() -> str:
    value = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not value:
        raise SyncError("缺少 GH_TOKEN：Actions 中需要配置仓库 secret ASSETS_SYNC_TOKEN")
    return value


def _auth_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "cyprut-assets-sync",
    }


def _open(method: str, url: str, data: bytes | None = None,
          headers: dict[str, str] | None = None, timeout: float = 180):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp else b""
        hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return exc.code, hdrs, payload


def api(method: str, path: str, body: object = None, ok: tuple[int, ...] = (200,),
        allow: tuple[int, ...] = (), timeout: float = 180):
    """Call the GitHub REST API with bounded retries. Returns (data, headers)."""
    url = path if path.startswith("http") else API + path
    headers = _auth_headers()
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    last_error = ""
    for attempt in range(5):
        try:
            status, hdrs, payload = _open(method, url, data, headers, timeout)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt == 4:
                break
            time.sleep(2 ** attempt)
            continue
        if status in ok:
            if not payload:
                return None, hdrs
            if "json" in hdrs.get("content-type", ""):
                try:
                    return json.loads(payload), hdrs
                except json.JSONDecodeError:
                    return payload, hdrs
            return payload, hdrs
        if status in allow:
            return None, hdrs
        text = payload[:800].decode("utf-8", "replace")
        limited = status == 429 or (status == 403 and "rate limit" in text.lower())
        if (limited or status >= 500) and attempt < 4:
            retry_after = hdrs.get("retry-after", "")
            wait = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else min(60.0, 5.0 * (2 ** attempt))
            time.sleep(wait)
            continue
        if status == 403:
            raise SyncError(
                f"GitHub API {method} {path} 返回 HTTP 403（PAT 权限不足？需要 repo+workflow 或 "
                f"Contents/Workflows/Actions 读写）: {text}")
        raise SyncError(f"GitHub API {method} {path} 返回 HTTP {status}: {text}")
    raise SyncError(f"GitHub API {method} {path} 多次重试仍失败: {last_error}")


def _next_link(link: str) -> str | None:
    for part in link.split(","):
        if 'rel="next"' in part:
            return part.split(";", 1)[0].strip().strip("<>")
    return None


def paginate(path: str) -> list:
    url = path if path.startswith("http") else API + path
    items: list = []
    while url:
        data, hdrs = api("GET", url)
        if not isinstance(data, list):
            raise SyncError(f"GitHub API 分页返回异常: {path}")
        items.extend(data)
        url = _next_link(hdrs.get("link", ""))
    return items


def download_asset(repo: str, asset: dict, dest: Path) -> None:
    url = f"{API}/repos/{repo}/releases/assets/{asset['id']}"
    headers = _auth_headers()
    headers["Accept"] = "application/octet-stream"
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=900) as resp, open(dest, "wb") as out:
                shutil.copyfileobj(resp, out, 1024 * 1024)
            expected = asset.get("size")
            if expected is not None and dest.stat().st_size != expected:
                raise SyncError(f"下载资产 {asset['name']} 大小不一致: {dest.stat().st_size} != {expected}")
            return
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise SyncError(f"下载资产 {asset['name']} 失败: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt == 3:
                raise SyncError(f"下载资产 {asset['name']} 失败: {exc}") from exc
            time.sleep(2 ** attempt)


def upload_asset(repo: str, release_id: int, asset: dict, path: Path) -> None:
    query = urllib.parse.urlencode({"name": asset["name"]})
    url = f"{UPLOADS}/repos/{repo}/releases/{release_id}/assets?{query}"
    data = path.read_bytes()
    headers = _auth_headers()
    headers["Accept"] = "application/vnd.github+json"
    headers["Content-Type"] = "application/octet-stream"
    headers["Content-Length"] = str(len(data))
    for attempt in range(4):
        try:
            status, _hdrs, payload = _open("POST", url, data, headers, timeout=1800)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt == 3:
                raise SyncError(f"上传资产 {asset['name']} 到 {repo} 失败: {exc}") from exc
            time.sleep(2 ** attempt)
            continue
        if status == 201:
            return
        text = payload[:800].decode("utf-8", "replace")
        if status == 422:
            # A retry after a lost response may find the asset already uploaded.
            existing = paginate(f"/repos/{repo}/releases/{release_id}/assets?per_page=100")
            for item in existing:
                if item.get("name") == asset["name"] and asset_equal(asset, item):
                    return
            raise SyncError(f"上传资产 {asset['name']} 到 {repo} 被拒绝: HTTP 422 {text}")
        if status >= 500 and attempt < 3:
            time.sleep(2 ** attempt)
            continue
        raise SyncError(f"上传资产 {asset['name']} 到 {repo} 失败: HTTP {status} {text}")
    raise SyncError(f"上传资产 {asset['name']} 到 {repo} 重试耗尽")


# --------------------------------------------------------------------------- #
# git helpers
# --------------------------------------------------------------------------- #

def git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and result.returncode != 0:
        raise SyncError(f"git {' '.join(args)} 失败: {result.stderr.strip() or result.stdout.strip()}")
    return result


def _chunks(seq: list[str], size: int = 80):
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


def _remote_tags(cwd: str, remote: str) -> dict[str, str]:
    result = git(cwd, "ls-remote", "--tags", remote)
    tags: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        oid, ref = line.split("\t", 1)
        if ref.endswith("^{}"):
            continue
        tags[ref[len("refs/tags/"):]] = oid
    return tags


def _remote_main(cwd: str, remote: str) -> str:
    result = git(cwd, "ls-remote", remote, "refs/heads/main")
    line = next((x for x in result.stdout.splitlines() if x.strip()), "")
    if not line:
        raise SyncError(f"{remote} 没有 refs/heads/main")
    return line.split("\t", 1)[0]


# --------------------------------------------------------------------------- #
# release comparison
# --------------------------------------------------------------------------- #

def asset_equal(source: dict, target: dict) -> bool:
    if target.get("state") != "uploaded":
        return False
    if source.get("digest") and target.get("digest"):
        return source["digest"] == target["digest"] and source.get("size") == target.get("size")
    return source.get("size") == target.get("size")


def release_snapshot(releases: list[dict]) -> dict:
    snap: dict = {}
    for rel in releases:
        if rel.get("draft"):
            continue
        snap[rel["tag_name"]] = {
            "name": rel.get("name") or "",
            "body": rel.get("body") or "",
            "prerelease": bool(rel.get("prerelease")),
            "assets": {
                a["name"]: [a.get("size"), a.get("digest") or ""]
                for a in rel.get("assets") or []
            },
        }
    return snap


def _diff_manifest(expected: dict, actual: dict) -> list[str]:
    problems: list[str] = []
    for tag in sorted(set(expected) | set(actual)):
        if tag not in actual:
            problems.append(f"缺少 Release {tag}")
        elif tag not in expected:
            problems.append(f"多出 Release {tag}")
        elif expected[tag] != actual[tag]:
            problems.append(f"Release {tag} 元数据/资产不一致")
    return problems


def mirror_releases(source: str, target: str, dry_run: bool, stats: dict[str, int],
                    tmp: str, log) -> None:
    src_releases = [r for r in paginate(f"/repos/{source}/releases?per_page=100") if not r.get("draft")]
    tgt_releases = [r for r in paginate(f"/repos/{target}/releases?per_page=100") if not r.get("draft")]
    src_by_tag = {r["tag_name"]: r for r in src_releases}
    tgt_by_tag = {r["tag_name"]: r for r in tgt_releases}
    if len(src_by_tag) != len(src_releases) or len(tgt_by_tag) != len(tgt_releases):
        raise SyncError("同一仓库存在多个同 tag 的 Release，无法镜像")

    # Target-only releases go first (their tags are removed after asset mirroring).
    for tag in sorted(set(tgt_by_tag) - set(src_by_tag)):
        stats["releases_deleted"] += 1
        log(f"删除目标多余的 Release {tag}")
        if not dry_run:
            api("DELETE", f"/repos/{target}/releases/{tgt_by_tag[tag]['id']}", ok=(204,), allow=(404,))
        del tgt_by_tag[tag]

    for rel in src_releases:
        tag = rel["tag_name"]
        tgt = tgt_by_tag.get(tag)
        if tgt is None:
            stats["releases_created"] += 1
            log(f"创建 Release {tag}")
            if dry_run:
                tgt = {"id": 0, "name": rel.get("name"), "body": rel.get("body"),
                       "prerelease": bool(rel.get("prerelease")), "assets": []}
            else:
                payload = {
                    "tag_name": tag,
                    "body": rel.get("body") or "",
                    "draft": False,
                    "prerelease": bool(rel.get("prerelease")),
                    "make_latest": "legacy",
                }
                if rel.get("name"):
                    payload["name"] = rel["name"]
                created, _ = api("POST", f"/repos/{target}/releases", payload, ok=(201,))
                tgt = dict(created)
                tgt.setdefault("assets", [])
        else:
            patch: dict = {}
            if (rel.get("name") or "") != (tgt.get("name") or ""):
                patch["name"] = rel.get("name") or ""
            if (rel.get("body") or "") != (tgt.get("body") or ""):
                patch["body"] = rel.get("body") or ""
            if bool(rel.get("prerelease")) != bool(tgt.get("prerelease")):
                patch["prerelease"] = bool(rel.get("prerelease"))
            if patch:
                stats["releases_updated"] += 1
                log(f"更新 Release {tag} 元数据: {', '.join(sorted(patch))}")
                if not dry_run:
                    api("PATCH", f"/repos/{target}/releases/{tgt['id']}", patch, ok=(200,))

        src_assets = {a["name"]: a for a in rel.get("assets") or []}
        tgt_assets = {a["name"]: a for a in tgt.get("assets") or []}

        for name in sorted(set(tgt_assets) - set(src_assets)):
            stats["assets_deleted"] += 1
            log(f"  删除资产 {tag}: {name}")
            if not dry_run:
                api("DELETE", f"/repos/{target}/releases/assets/{tgt_assets[name]['id']}", ok=(204,), allow=(404,))

        for name, src_asset in src_assets.items():
            tgt_asset = tgt_assets.get(name)
            if tgt_asset is not None and asset_equal(src_asset, tgt_asset):
                continue
            replaced = tgt_asset is not None
            if replaced:
                stats["assets_replaced"] += 1
                log(f"  替换资产 {tag}: {name} ({src_asset.get('size')} bytes)")
                if not dry_run:
                    api("DELETE", f"/repos/{target}/releases/assets/{tgt_asset['id']}", ok=(204,), allow=(404,))
            else:
                stats["assets_uploaded"] += 1
                log(f"  新增资产 {tag}: {name} ({src_asset.get('size')} bytes)")
            if dry_run:
                continue
            local = Path(tmp) / f"asset-{src_asset['id']}"
            try:
                download_asset(source, src_asset, local)
                upload_asset(target, tgt["id"], src_asset, local)
            finally:
                local.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# backfill + verification
# --------------------------------------------------------------------------- #

def _workflow_runs(repo: str, workflow: str) -> list[dict]:
    data, _ = api("GET", f"/repos/{repo}/actions/workflows/{workflow}/runs?per_page=30")
    return (data or {}).get("workflow_runs", [])


def dispatch_backfill(repo: str, log) -> dict:
    before = _workflow_runs(repo, BACKFILL_WORKFLOW)
    previous_max = max((r["id"] for r in before if r.get("event") == "workflow_dispatch"), default=0)
    api("POST", f"/repos/{repo}/actions/workflows/{BACKFILL_WORKFLOW}/dispatches",
        {"ref": MAIN}, ok=(204,))
    deadline = time.time() + float(os.environ.get("SYNC_BACKFILL_TIMEOUT", "1800"))
    run = None
    while time.time() < deadline:
        runs = _workflow_runs(repo, BACKFILL_WORKFLOW)
        ours = [r for r in runs if r.get("event") == "workflow_dispatch" and r["id"] > previous_max]
        if ours:
            run = max(ours, key=lambda r: r["id"])
            if run.get("status") == "completed":
                break
        time.sleep(5)
    if run is None or run.get("status") != "completed":
        raise SyncError(f"{repo} 的 backfill 工作流未在限时内完成（run: {run.get('html_url') if run else '未出现'}）")
    if run.get("conclusion") != "success":
        raise SyncError(f"{repo} 的 backfill 工作流失败（conclusion={run.get('conclusion')}，run: {run.get('html_url')}）")
    log(f"backfill 完成: {run.get('html_url')}")
    return run


def check_no_active_sync(repos: tuple[str, str]) -> None:
    current = os.environ.get("GITHUB_RUN_ID")
    for repo in repos:
        data, _ = api("GET", f"/repos/{repo}/actions/runs?per_page=50")
        for run in (data or {}).get("workflow_runs", []):
            if current and str(run["id"]) == str(current):
                continue
            name = (run.get("path") or "").rsplit("/", 1)[-1]
            if name in SYNC_WORKFLOWS and run.get("status") in ACTIVE_STATUSES:
                raise SyncError(f"仓库 {repo} 有正在进行的同步任务，请等它结束后再运行: {run.get('html_url')}")


def verify(source: str, target: str, source_head: str, tmp: str, log) -> str:
    git(tmp, "fetch", "--no-tags", "target", "+refs/heads/main:refs/remotes/target/main")
    target_head = git(tmp, "rev-parse", "refs/remotes/target/main").stdout.strip()
    if git(tmp, "merge-base", "--is-ancestor", source_head, target_head, check=False).returncode != 0:
        raise SyncError(f"目标 main ({target_head[:10]}) 不是源 main ({source_head[:10]}) 的后代")
    changed = [p for p in git(tmp, "diff", "--name-only", source_head, target_head).stdout.splitlines() if p]
    unexpected = [
        p for p in changed
        if not (Path(p).name == "release.json" or p.startswith("launcher/update/changelog/"))
    ]
    if unexpected:
        raise SyncError("backfill 后出现了非预期文件差异: " + ", ".join(unexpected[:10]))
    grep = git(tmp, "grep", "-l", "-F", f"github.com/{source}/releases", target_head,
               "--", "*.json", check=False)
    if grep.returncode == 0 and grep.stdout.strip():
        raise SyncError(f"目标仓库仍残留源仓库 Release URL: {grep.stdout.strip().splitlines()[:5]}")
    if grep.returncode not in (0, 1):
        raise SyncError(f"git grep 校验失败: {grep.stderr.strip()}")

    problems = _diff_manifest(release_snapshot(paginate(f"/repos/{source}/releases?per_page=100")),
                              release_snapshot(paginate(f"/repos/{target}/releases?per_page=100")))
    if problems:
        raise SyncError("Release 校验失败: " + "; ".join(problems[:10]))
    if _remote_tags(tmp, "source") != _remote_tags(tmp, "target"):
        raise SyncError("tag 校验失败: 目标仓库 tags 与源仓库不一致")
    log(f"校验通过: 目标 main = {target_head}")
    return target_head


# --------------------------------------------------------------------------- #
# main flow
# --------------------------------------------------------------------------- #

def write_summary(markdown: str) -> None:
    print(markdown)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(markdown.rstrip() + "\n\n")


def run_sync(source: str, target: str, dry_run: bool) -> int:
    if source == target:
        raise SyncError("--source 与 --target 不能相同")
    _token()
    logs: list[str] = []

    def log(message: str) -> None:
        logs.append(message)
        print(message, flush=True)

    check_no_active_sync((source, target))

    stats = {k: 0 for k in (
        "tags_added", "tags_updated", "tags_deleted",
        "releases_created", "releases_updated", "releases_deleted",
        "assets_uploaded", "assets_replaced", "assets_deleted",
    )}

    with tempfile.TemporaryDirectory(prefix="assets-sync-") as tmp:
        # Source is public: read over anonymous HTTPS. Writes to the target always go
        # through its dedicated SSH deploy key (workflow configures one ~/.ssh host
        # alias per repo in ~/.ssh/config), so a repo-scoped API token is enough and
        # workflow-file updates stay pushable.
        target_host = os.environ.get("SYNC_TARGET_SSH_HOST", "github.com")
        git(tmp, "init", "-q")
        git(tmp, "remote", "add", "source", f"https://github.com/{source}.git")
        git(tmp, "remote", "add", "target", f"git@{target_host}:{target}.git")
        git(tmp, "fetch", "--no-tags", "source", "+refs/heads/main:refs/remotes/source/main")
        source_head = git(tmp, "rev-parse", "refs/remotes/source/main").stdout.strip()
        target_head_before = _remote_main(tmp, "target")
        source_tags = _remote_tags(tmp, "source")
        target_tags = _remote_tags(tmp, "target")
        log(f"源 {source} main = {source_head}")
        log(f"目标 {target} main = {target_head_before}")

        # 1. tags: push missing/moved source tags first (releases need them to exist).
        # Tags are fetched into synthetic refs/sync-tags/<n> so case-colliding legacy tag
        # names (plugin/Cyprut and plugin/cyprut) also work on case-insensitive filesystems.
        to_force = sorted(n for n, oid in source_tags.items() if target_tags.get(n) != oid)
        extra_tags = sorted(n for n in target_tags if n not in source_tags)
        stats["tags_added"] = sum(1 for n in to_force if n not in target_tags)
        stats["tags_updated"] = len(to_force) - stats["tags_added"]
        stats["tags_deleted"] = len(extra_tags)
        if to_force:
            log(f"推送 tags: 新增 {stats['tags_added']}，更新 {stats['tags_updated']}")
            if not dry_run:
                synthetic = [("refs/sync-tags/%d" % i, name) for i, name in enumerate(to_force)]
                git(tmp, "fetch", "--no-tags", "source",
                    *[f"+refs/tags/{name}:{ref}" for ref, name in synthetic])
                for chunk in _chunks(synthetic, 40):
                    git(tmp, "push", "--force", "target",
                        *[f"{ref}:refs/tags/{name}" for ref, name in chunk])

        # 2. releases + assets.
        mirror_releases(source, target, dry_run, stats, tmp, log)

        # 3. remove target-only tags (after their releases are gone).
        if extra_tags:
            log(f"删除目标多余 tags: {len(extra_tags)}")
            if not dry_run:
                for chunk in _chunks(extra_tags, 50):
                    git(tmp, "push", "target", "--delete", *[f"refs/tags/{n}" for n in chunk])

        # 4. force push main.
        log(("将 force push " if not dry_run else "将 force push（预览）") +
            f" {target} main: {target_head_before[:10]} -> {source_head[:10]}")
        if dry_run:
            summary = [
                "## assets 同步预览（dry run）",
                "",
                f"- 源：`{source}` @ `{source_head}`",
                f"- 目标：`{target}` @ `{target_head_before}`",
                f"- 分支：`main` 将被强制重置为 `{source_head}`",
                f"- Tags：新增 {stats['tags_added']}，更新 {stats['tags_updated']}，删除 {stats['tags_deleted']}",
                f"- Releases：创建 {stats['releases_created']}，更新 {stats['releases_updated']}，删除 {stats['releases_deleted']}",
                f"- 资产：上传 {stats['assets_uploaded']}，替换 {stats['assets_replaced']}，删除 {stats['assets_deleted']}",
                "- 未修改任何内容；正式运行后目标仓库会自动执行 backfill 重写 release.json。",
            ]
            write_summary("\n".join(summary))
            return 0

        git(tmp, "push", "--force", "target", f"{source_head}:refs/heads/main")
        pushed = _remote_main(tmp, "target")
        if pushed != source_head:
            raise SyncError(f"force push 后目标 main={pushed}，期望 {source_head}")

        # 5. let the target repo's own backfill rewrite release.json to its own URLs.
        run = dispatch_backfill(target, log)

        # 6. verify.
        target_head = verify(source, target, source_head, tmp, log)

        summary = [
            "## assets 同步完成",
            "",
            f"- 源：`{source}` @ `{source_head}`",
            f"- 目标：`{target}` @ `{target_head}`（backfill 前为 `{source_head}`）",
            f"- Tags：新增 {stats['tags_added']}，更新 {stats['tags_updated']}，删除 {stats['tags_deleted']}",
            f"- Releases：创建 {stats['releases_created']}，更新 {stats['releases_updated']}，删除 {stats['releases_deleted']}",
            f"- 资产：上传 {stats['assets_uploaded']}，替换 {stats['assets_replaced']}，删除 {stats['assets_deleted']}",
            f"- 目标 backfill：{run.get('html_url')}",
        ]
        write_summary("\n".join(summary))
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mirror Cyprut assets repositories (source -> target).")
    parser.add_argument("--source", required=True, help="owner/repo of the source repository")
    parser.add_argument("--target", required=True, help="owner/repo of the target repository")
    parser.add_argument("--dry-run", action="store_true", help="only print the plan, change nothing")
    args = parser.parse_args(argv)
    try:
        return run_sync(args.source, args.target, args.dry_run)
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        write_summary(
            "## assets 同步失败\n\n"
            f"- 源：`{args.source}`\n- 目标：`{args.target}`\n- 错误：{exc}\n\n"
            "同步是幂等的：排查后重新运行同一个工作流即可继续收敛。"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
