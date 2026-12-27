#!/usr/bin/env python3
"""Deploy a local static bundle to InfinityFree over FTP.

Required env vars:
- INFINITYFREE_FTP_HOST
- INFINITYFREE_FTP_USER
- INFINITYFREE_FTP_PASS
Optional:
- INFINITYFREE_FTP_PASS_ALT
- INFINITYFREE_LOCAL_DIR (default: focus_ai/published/public_site)
- INFINITYFREE_REMOTE_DIR (default: auto)
- INFINITYFREE_REMOTE_DIR_CANDIDATES (comma-separated)
"""

from __future__ import annotations

import os
import ssl
from ipaddress import ip_address
import time
from ftplib import FTP, FTP_TLS, error_perm
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
PUBLIC = ROOT / "published" / "public_site"
DEFAULT_REMOTE_DIR_CANDIDATES = [
    "thefocuscorp.com/htdocs",
    "htdocs",
    "domains/thefocuscorp.com/public_html",
]
DEFAULT_LOGIN_RETRIES = 3
DEFAULT_LOGIN_RETRY_DELAY = 2.0
FALLBACK_DNS_SERVERS = ["8.8.8.8", "1.1.1.1"]


def _parse_remote_dir_candidates(raw: str | None) -> list[str]:
    if not raw:
        return list(DEFAULT_REMOTE_DIR_CANDIDATES)
    parsed = [item.strip().strip("/") for item in raw.split(",") if item.strip()]
    return parsed or list(DEFAULT_REMOTE_DIR_CANDIDATES)


def _resolve_local_dir(raw: str | None) -> Path:
    if not raw:
        return PUBLIC
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    return candidate.resolve()


def _host_candidates(raw_host: str | None) -> list[str]:
    """Use only the configured FTP hostname so TLS certificate checks remain valid."""
    if not raw_host:
        return []
    host = raw_host.strip()
    if not host:
        return []
    try:
        ip_address(host.strip("[]"))
    except ValueError:
        return [host]
    raise ValueError(
        "INFINITYFREE_FTP_HOST must be the provider's FTP hostname, not an IP address, "
        "so explicit TLS certificate validation can verify the server identity."
    )


def _path_exists(ftp: FTP, remote_path: str) -> bool:
    start_dir = ftp.pwd()
    try:
        ftp.cwd(remote_path)
    except error_perm:
        return False
    finally:
        try:
            ftp.cwd(start_dir)
        except error_perm:
            pass
    return True


def _strict_mode() -> bool:
    return os.getenv("INFINITYFREE_STRICT", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _close_quietly(ftp: FTP) -> None:
    try:
        ftp.quit()
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass


def _connect_and_login(
    host: str,
    user: str,
    password: str,
    *,
    retries: int = DEFAULT_LOGIN_RETRIES,
    retry_delay: float = DEFAULT_LOGIN_RETRY_DELAY,
    ftp_factory=FTP_TLS,
) -> FTP:
    attempts = max(1, retries)
    last_exc: Exception | None = None

    for attempt in range(1, attempts + 1):
        ftp = ftp_factory(host, timeout=30, context=ssl.create_default_context())
        ftp.set_pasv(True)
        try:
            ftp.login(user=user, passwd=password)
            ftp.prot_p()
            return ftp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            _close_quietly(ftp)
            if attempt >= attempts:
                raise
            print(
                f"FTP login attempt {attempt} failed: {exc}. "
                f"Retrying in {retry_delay * attempt:.1f}s..."
            )
            time.sleep(max(0.0, retry_delay) * attempt)

    assert last_exc is not None
    raise last_exc


def _resolve_remote_dir(ftp: FTP, configured_remote_dir: str, candidates: list[str]) -> str:
    configured = configured_remote_dir.strip().strip("/")
    if configured and configured.lower() not in {"auto", "suggested"}:
        return configured

    for candidate in candidates:
        if _path_exists(ftp, candidate):
            return candidate

    return candidates[0]


def _mkdirs(ftp: FTP, path: str) -> None:
    current = ""
    for part in [p for p in path.strip("/").split("/") if p]:
        current = f"{current}/{part}" if current else part
        try:
            ftp.mkd(current)
        except error_perm as exc:
            if not str(exc).startswith("550"):
                raise


def _upload_dir(ftp: FTP, local_dir: Path, remote_dir: str) -> tuple[int, int]:
    files = 0
    dirs = 0
    _mkdirs(ftp, remote_dir)

    for path in sorted(local_dir.rglob("*")):
        rel = path.relative_to(local_dir).as_posix()
        remote_path = f"{remote_dir.rstrip('/')}/{rel}"
        if path.is_dir():
            _mkdirs(ftp, remote_path)
            dirs += 1
            continue

        parent = remote_path.rsplit("/", 1)[0]
        _mkdirs(ftp, parent)
        with path.open("rb") as fh:
            ftp.storbinary(f"STOR {remote_path}", fh)
        files += 1

    return files, dirs


def main() -> int:
    local_dir = _resolve_local_dir(os.getenv("INFINITYFREE_LOCAL_DIR"))
    if not local_dir.exists():
        if local_dir == PUBLIC:
            print("Missing public site bundle. Run: make public-build")
        else:
            print(f"Missing local deploy bundle: {local_dir}")
        return 1

    host = os.getenv("INFINITYFREE_FTP_HOST", "")
    user = os.getenv("INFINITYFREE_FTP_USER")
    password = os.getenv("INFINITYFREE_FTP_PASS")
    password_alt = os.getenv("INFINITYFREE_FTP_PASS_ALT")
    remote_dir_setting = os.getenv("INFINITYFREE_REMOTE_DIR", "auto")
    remote_dir_candidates = _parse_remote_dir_candidates(
        os.getenv("INFINITYFREE_REMOTE_DIR_CANDIDATES")
    )
    retry_count = int(os.getenv("INFINITYFREE_LOGIN_RETRIES", str(DEFAULT_LOGIN_RETRIES)))
    retry_delay = float(
        os.getenv("INFINITYFREE_LOGIN_RETRY_DELAY", str(DEFAULT_LOGIN_RETRY_DELAY))
    )

    strict = _strict_mode()
    missing = [
        name
        for name, value in {
            "INFINITYFREE_FTP_HOST": host,
            "INFINITYFREE_FTP_USER": user,
            "INFINITYFREE_FTP_PASS": password,
        }.items()
        if not value
    ]
    if missing:
        print("Missing required env vars:")
        for name in missing:
            print(f"- {name}")
        if strict:
            return 1
        print("InfinityFree deploy skipped (non-strict mode).")
        return 0

    last_error: Exception | None = None
    passwords = [secret for secret in [password, password_alt] if secret]
    for ftp_host in _host_candidates(host):
        for passwd in passwords:
            try:
                with _connect_and_login(
                    ftp_host,
                    user,
                    passwd,
                    retries=retry_count,
                    retry_delay=retry_delay,
                    ftp_factory=FTP,
                ) as ftp:
                    remote_dir = _resolve_remote_dir(ftp, remote_dir_setting, remote_dir_candidates)
                    if remote_dir_setting.strip().lower() in {"", "auto", "suggested"}:
                        print(f"Auto-selected remote deploy directory: {remote_dir}")
                    files, dirs = _upload_dir(ftp, local_dir, remote_dir)
                    print(f"Uploaded {files} files ({dirs} directories) to {ftp_host}:{remote_dir}")
                    return 0
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                print(f"Failed host {ftp_host} with provided credential set: {exc}")

    if last_error is not None:
        print(f"InfinityFree deploy failed: {last_error}")
        if strict:
            return 1
        print("InfinityFree deploy skipped because INFINITYFREE_STRICT is disabled.")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
