#!/usr/bin/env python3
"""Idempotently create/update a Gitee Release and mirror release assets.

Required environment variables:
  GITEE_TOKEN       Gitee personal access token (repo/projects write access)
Optional environment variables:
  GITEE_OWNER       Gitee owner/org login (default: xian-yi)
  GITEE_REPO        Gitee repository name (default: TenderWeave)
  GITEE_API_BASE    Gitee API base (default: https://gitee.com/api/v5)
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "tenderweave-release-mirror/1.0"
REDACTED = "[REDACTED]"
MAX_ERROR_DETAIL_LEN = 400

_AUTH_SCHEME_RE = re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._~+/=%-]{3,}")
_AUTH_HEADER_RE = re.compile(r"(?i)(\"?authorization\"?\s*[=:]\s*[\"']?)[^&\s,;\"'}]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\"?(?:access_token|token|password|secret|api_key|apikey)\"?\s*[=:]\s*[\"']?)([^&\s,;\"'}]+)"
)
_URL_USERINFO_RE = re.compile(r"(https?://)[^/@\s:]+:[^/@\s]+@")


class ApiError(RuntimeError):
    """Sanitized API/upload error carrying HTTP status when available."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = status_code


class UploadAssetError(ApiError):
    """Raised when a single attachment upload fails (never includes raw credentials)."""


def _token_variants(token: str | None) -> list[str]:
    raw = (token or "").strip()
    if not raw:
        return []
    variants = {
        raw,
        urllib.parse.quote(raw, safe=""),
        urllib.parse.quote(raw),
        urllib.parse.quote_plus(raw),
    }
    return sorted((v for v in variants if len(v) >= 3), key=len, reverse=True)


def redact_sensitive(text: object, token: str | None = None, max_len: int = MAX_ERROR_DETAIL_LEN) -> str:
    """Redact tokens/authorization values and bound output length for safe logging."""
    s = str(text if text is not None else "")
    effective_token = token if token is not None else os.environ.get("GITEE_TOKEN", "")
    for variant in _token_variants(effective_token):
        s = re.sub(re.escape(variant), REDACTED, s, flags=re.IGNORECASE)
    s = _AUTH_SCHEME_RE.sub(REDACTED, s)
    s = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", s)
    s = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", s)
    s = _URL_USERINFO_RE.sub(f"\\1{REDACTED}@", s)
    s = " ".join(s.split())
    if max_len > 0 and len(s) > max_len:
        s = s[: max(0, max_len - 1)] + "…"
    return s


def api_request(
    method: str,
    url: str,
    token: str,
    data: dict | None = None,
    timeout: int = 60,
):
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        try:
            detail_raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail_raw = ""
        detail = redact_sensitive(detail_raw, token)
        raise ApiError(
            f"HTTP {exc.code} for {method} {redact_sensitive(url, token)}: {detail}",
            status_code=exc.code,
        ) from None
    except urllib.error.URLError as exc:
        raise ApiError(
            f"Connection error for {method} {redact_sensitive(url, token)}: {redact_sensitive(exc.reason, token)}"
        ) from None


def wait_for_tag(
    base: str,
    owner: str,
    repo: str,
    tag: str,
    token: str,
    max_wait_s: int = 120,
) -> str:
    url = f"{base}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/tags?per_page=100"
    deadline = time.time() + max_wait_s
    while True:
        status, tags = api_request("GET", url, token, timeout=30)
        if status == 200 and isinstance(tags, list):
            for item in tags:
                if item.get("name") == tag:
                    commit = item.get("commit") or {}
                    return str(commit.get("sha") or tag)
        if time.time() >= deadline:
            raise RuntimeError(f"Tag {tag!r} not found on Gitee {owner}/{repo} after {max_wait_s}s")
        print(f"Waiting for tag {tag} to appear on Gitee...", flush=True)
        time.sleep(5)


def ensure_release(
    base: str,
    owner: str,
    repo: str,
    tag: str,
    name: str,
    body: str,
    token: str,
    target_commitish: str,
) -> dict:
    repo_url = f"{base}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
    tag_url = f"{repo_url}/releases/tags/{urllib.parse.quote(tag)}"
    existing = None
    try:
        _, existing = api_request("GET", tag_url, token, timeout=30)
    except (ApiError, urllib.error.HTTPError) as exc:
        status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
        if status_code != 404:
            raise ApiError(
                f"GET release by tag failed HTTP {status_code}: {redact_sensitive(exc, token)}",
                status_code=status_code,
            ) from None

    if existing and existing.get("id"):
        release_id = existing["id"]
        _, updated = api_request(
            "PATCH",
            f"{repo_url}/releases/{release_id}",
            token,
            data={"tag_name": tag, "name": name, "body": body, "prerelease": False},
            timeout=30,
        )
        print(f"Updated existing Gitee release id={release_id} tag={tag}", flush=True)
        return updated or existing

    _, created = api_request(
        "POST",
        f"{repo_url}/releases",
        token,
        data={
            "tag_name": tag,
            "name": name,
            "body": body,
            "prerelease": False,
            "target_commitish": target_commitish,
        },
        timeout=30,
    )
    if not created or not created.get("id"):
        raise RuntimeError(f"Create Gitee release failed for tag {tag!r}")
    print(f"Created Gitee release id={created['id']} tag={tag}", flush=True)
    return created


def _curl_config_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def upload_asset(
    base: str,
    owner: str,
    repo: str,
    release_id: int,
    file_path: pathlib.Path,
    token: str,
) -> dict:
    url = f"{base}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/releases/{release_id}/attach_files"
    # Pass the Authorization header via stdin config so the token never appears
    # in argv, process listings, or logs.
    header_line = _curl_config_quote(f"Authorization: token {token}")
    cfg = f'header = "{header_line}"\n'
    cmd = [
        "curl",
        "-sS",
        "-K",
        "-",
        "--retry",
        "3",
        "--retry-delay",
        "3",
        "--max-time",
        "300",
        "-w",
        "\n%{http_code}",
        "-X",
        "POST",
        "-F",
        f"file=@{file_path}",
        url,
    ]
    proc = subprocess.run(cmd, input=cfg, text=True, capture_output=True)
    if proc.returncode != 0:
        raise UploadAssetError(
            f"curl upload failed for {file_path.name}: rc={proc.returncode} {redact_sensitive(proc.stderr, token)}"
        )
    lines = proc.stdout.rsplit("\n", 1)
    body = lines[0] if len(lines) == 2 else ""
    code = lines[-1].strip()
    if code not in ("200", "201"):
        raise UploadAssetError(
            f"Upload {file_path.name} returned HTTP {code}: {redact_sensitive(body, token)}",
            status_code=int(code) if code.isdigit() else None,
        )
    try:
        return json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        raise UploadAssetError(
            f"Upload {file_path.name} returned non-JSON response: {redact_sensitive(body, token)}",
            status_code=int(code),
        ) from None


def _asset_size(item: dict) -> int | None:
    raw = item.get("size")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_name_conflict(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 409:
        return True
    text = redact_sensitive(exc, max_len=2000).lower()
    return bool(
        status == 400
        and any(marker in text for marker in ("already exists", "conflict", "duplicate", "同名", "已存在"))
    )


def _delete_old_assets(list_url: str, token: str, old_items: list[dict], name: str) -> None:
    for old in old_items:
        old_id = old.get("id")
        if old_id is not None:
            api_request("DELETE", f"{list_url}/{old_id}", token, timeout=30)
            print(f"Removed old attachment {name} (id={old_id})", flush=True)


def _sync_single_asset(
    base: str,
    owner: str,
    repo: str,
    release_id: int,
    file_path: pathlib.Path,
    token: str,
    list_url: str,
    old_items: list[dict],
) -> None:
    """Sync one asset without losing pre-existing attachments on transient failures.

    Default order: upload new attachment first, then delete only the pre-existing
    same-name attachment IDs captured before the upload. If Gitee rejects the upload
    due to a same-name conflict (HTTP 409 / conflict message), fallback to
    deleting only this filename's old IDs and retrying the upload once.
    """
    print(f"Uploading {file_path.name} ({file_path.stat().st_size} bytes)...", flush=True)
    try:
        upload_asset(base, owner, repo, release_id, file_path, token)
    except Exception as exc:
        if not _is_name_conflict(exc):
            raise
        print(
            f"Same-name conflict for {file_path.name}; replacing only this file's old attachment(s)...",
            flush=True,
        )
        _delete_old_assets(list_url, token, old_items, file_path.name)
        upload_asset(base, owner, repo, release_id, file_path, token)
    else:
        _delete_old_assets(list_url, token, old_items, file_path.name)


def _run(args: argparse.Namespace, token: str) -> int:
    owner = os.environ.get("GITEE_OWNER", "xian-yi").strip() or "xian-yi"
    repo = os.environ.get("GITEE_REPO", "TenderWeave").strip() or "TenderWeave"
    base = os.environ.get("GITEE_API_BASE", "https://gitee.com/api/v5").rstrip("/")

    asset_dir = pathlib.Path(args.dir)
    if not asset_dir.is_dir():
        print(f"Asset directory not found: {asset_dir}", file=sys.stderr)
        return 1

    files = sorted(path for path in asset_dir.iterdir() if path.is_file())
    if not files:
        print(f"No files found in {asset_dir}", file=sys.stderr)
        return 1

    target_sha = wait_for_tag(base, owner, repo, args.tag, token, max_wait_s=args.wait_tag)
    gh_url = f"https://github.com/zhuyiyu/TenderWeave/releases/tag/{args.tag}"
    body = args.body.strip() or (
        f"自动镜像自 GitHub Release：{gh_url}\n\n附件包含 tenderweave Wheel 与 SHA256SUMS.txt。"
    )
    release = ensure_release(base, owner, repo, args.tag, args.tag, body, token, target_sha)
    release_id = release["id"]

    list_url = f"{base}/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/releases/{release_id}/attach_files"
    _, existing_assets = api_request("GET", list_url, token, timeout=30)
    existing_by_name: dict[str, list[dict]] = {}
    for item in existing_assets or []:
        if isinstance(item, dict):
            existing_by_name.setdefault(str(item.get("name") or ""), []).append(item)

    for file_path in files:
        _sync_single_asset(
            base,
            owner,
            repo,
            release_id,
            file_path,
            token,
            list_url,
            list(existing_by_name.get(file_path.name, [])),
        )

    # Read-back verification: every expected asset must exist exactly once with
    # a matching size when the API reports one.
    _, final_assets = api_request("GET", list_url, token, timeout=30)
    final_by_name: dict[str, list[dict]] = {}
    for item in final_assets or []:
        if isinstance(item, dict):
            final_by_name.setdefault(str(item.get("name") or ""), []).append(item)

    missing: list[str] = []
    duplicates: list[str] = []
    size_mismatch: list[str] = []
    for file_path in files:
        matches = final_by_name.get(file_path.name, [])
        if not matches:
            missing.append(file_path.name)
            continue
        if len(matches) != 1:
            duplicates.append(file_path.name)
        reported_size = _asset_size(matches[0])
        if reported_size is not None and reported_size != file_path.stat().st_size:
            size_mismatch.append(f"{file_path.name}: local={file_path.stat().st_size} remote={reported_size}")
    if missing or duplicates or size_mismatch:
        raise RuntimeError(
            f"Post-upload verification failed: missing={missing} duplicates={duplicates} size_mismatch={size_mismatch}"
        )

    print(
        json.dumps(
            {
                "ok": True,
                "release_id": release_id,
                "tag": args.tag,
                "url": f"https://gitee.com/{owner}/{repo}/releases/tag/{args.tag}",
                "assets": [
                    {
                        "name": file_path.name,
                        "size": file_path.stat().st_size,
                        "browser_download_url": final_by_name[file_path.name][0].get("browser_download_url"),
                    }
                    for file_path in files
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync release assets to Gitee Releases")
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v1.0.1)")
    parser.add_argument("--dir", required=True, help="Directory containing release asset files")
    parser.add_argument("--body", default="", help="Release description markdown")
    parser.add_argument("--wait-tag", type=int, default=120, help="Seconds to wait for tag on Gitee")
    args = parser.parse_args()

    token = os.environ.get("GITEE_TOKEN", "").strip()
    if not token:
        print("GITEE_TOKEN is required", file=sys.stderr)
        return 1

    try:
        return _run(args, token)
    except urllib.error.HTTPError as exc:
        try:
            detail_raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            detail_raw = ""
        detail = redact_sensitive(detail_raw, token)
        print(f"ERROR: HTTP {exc.code} upload/request failed: {detail}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {redact_sensitive(exc, token)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
