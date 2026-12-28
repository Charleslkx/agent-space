"""Upstream GitHub tarball sync and 24-hour in-memory skill snapshot store."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import gzip
import io
import logging
import math
import re
import tarfile
import threading
import time
from urllib.parse import quote
import zlib

import httpx
import yaml

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

DEFAULT_UPSTREAM_REPO = "obra/superpowers"
DEFAULT_UPSTREAM_REF = "main"
DEFAULT_REFRESH_INTERVAL_SECONDS = 86400
DEFAULT_MIN_REFRESH_INTERVAL_SECONDS = 60
ERROR_RETRY_INTERVAL_SECONDS = 300
MAX_TARBALL_BYTES = 20 * 1024 * 1024
MAX_DECOMPRESSED_TAR_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 16 * 1024 * 1024
MAX_FILES = 1000

_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_COMMIT_RE = re.compile(r"-([0-9a-f]{7,40})$")


@dataclass(frozen=True)
class UpstreamConfig:
    repo: str
    ref: str
    refresh_interval_seconds: int
    min_refresh_interval_seconds: int
    github_token: str | None = None
    http_timeout_seconds: float = 20.0


@dataclass(frozen=True)
class SkillRecord:
    name: str
    directory: str
    description: str
    skill_md: str
    files: dict[str, str]
    supporting_files: tuple[str, ...]


@dataclass(frozen=True)
class SkillSnapshot:
    repo: str
    ref: str
    commit: str | None
    etag: str | None
    fetched_at: float
    skills: dict[str, SkillRecord]


@dataclass(frozen=True)
class RefreshResult:
    refreshed: bool
    changed: bool
    skipped: bool
    serving_stale: bool
    snapshot: SkillSnapshot
    retry_after_seconds: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class _FetchOutcome:
    not_modified: bool
    etag: str | None
    data: bytes | None = None


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_upstream_config(
    repo: str,
    ref: str,
    refresh_interval_seconds: int,
    min_refresh_interval_seconds: int,
    github_token: str | None = None,
    *,
    http_timeout_seconds: float = 20.0,
) -> UpstreamConfig:
    if not isinstance(repo, str):
        raise ValueError("repo must be a string in 'owner/name' format")
    cleaned_repo = repo.strip()
    repo_parts = cleaned_repo.split("/")
    if len(repo_parts) != 2:
        raise ValueError(f"invalid upstream repo {repo!r}; expected 'owner/name'")
    for segment in repo_parts:
        if (
            not segment
            or segment in {".", ".."}
            or ".." in segment
            or not _REPO_SEGMENT_RE.fullmatch(segment)
        ):
            raise ValueError(f"invalid upstream repo {repo!r}; expected 'owner/name'")

    if not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    cleaned_ref = ref.strip()
    if (
        not cleaned_ref
        or not _REF_RE.fullmatch(cleaned_ref)
        or cleaned_ref.startswith(("/", ".", "-"))
        or cleaned_ref.endswith(("/", "."))
        or ".." in cleaned_ref
        or "//" in cleaned_ref
        or any(part in {"", ".", ".."} for part in cleaned_ref.split("/"))
        or any(part.endswith(".lock") for part in cleaned_ref.split("/"))
    ):
        raise ValueError(f"invalid upstream ref {ref!r}")

    if not _is_strict_int(refresh_interval_seconds) or refresh_interval_seconds < 60:
        raise ValueError("refresh_interval_seconds must be an integer >= 60")

    if not _is_strict_int(min_refresh_interval_seconds) or min_refresh_interval_seconds < 0:
        raise ValueError("min_refresh_interval_seconds must be an integer >= 0")

    cleaned_token: str | None = None
    if github_token is not None:
        if not isinstance(github_token, str):
            raise ValueError("github_token must be a string or None")
        stripped_token = github_token.strip()
        if stripped_token:
            if any(ch in stripped_token for ch in ("\r", "\n", "\x00")):
                raise ValueError("github_token contains invalid control characters")
            cleaned_token = stripped_token

    if (
        isinstance(http_timeout_seconds, bool)
        or not isinstance(http_timeout_seconds, (int, float))
        or not math.isfinite(http_timeout_seconds)
        or http_timeout_seconds <= 0
    ):
        raise ValueError("http_timeout_seconds must be a positive finite number")

    return UpstreamConfig(
        repo=cleaned_repo,
        ref=cleaned_ref,
        refresh_interval_seconds=refresh_interval_seconds,
        min_refresh_interval_seconds=min_refresh_interval_seconds,
        github_token=cleaned_token,
        http_timeout_seconds=float(http_timeout_seconds),
    )


def validate_relative_skill_path(path: str) -> str:
    if not isinstance(path, str):
        raise ValueError("skill file path must be a string")
    if "\x00" in path or "\\" in path:
        raise ValueError(f"invalid skill file path {path!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise ValueError(f"invalid skill file path {path!r}")

    cleaned = path.strip()
    if not cleaned:
        raise ValueError("skill file path must not be empty")
    if cleaned.startswith("/"):
        raise ValueError(f"skill file path must be relative: {path!r}")

    while cleaned.startswith("./"):
        cleaned = cleaned[2:]

    if not cleaned or cleaned.startswith("/") or cleaned.endswith("/"):
        raise ValueError(f"invalid skill file path {path!r}")

    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"invalid skill file path {path!r}")

    return "/".join(parts)


def _fallback_description(body_lines: list[str], fallback: str) -> str:
    for line in body_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return stripped
    for line in body_lines:
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped
    return fallback


def _parse_frontmatter(skill_md: str, directory: str) -> tuple[str, str]:
    name = directory
    description: str | None = None
    body_lines = skill_md.splitlines()

    if skill_md.startswith("---\n") or skill_md.startswith("---\r\n"):
        lines = skill_md.splitlines()
        closing_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx] == "---":
                closing_idx = idx
                break
        if closing_idx is not None:
            yaml_block = "\n".join(lines[1:closing_idx])
            body_lines = lines[closing_idx + 1 :]
            try:
                parsed = yaml.safe_load(yaml_block)
            except yaml.YAMLError:
                parsed = None
            if isinstance(parsed, dict):
                raw_name = parsed.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    name = raw_name.strip()
                raw_desc = parsed.get("description")
                if isinstance(raw_desc, str) and raw_desc.strip():
                    description = raw_desc.strip()

    if not description:
        description = _fallback_description(body_lines, name)

    return name, description


class _BoundedReader:
    """Wrap a sequential binary stream and fail once total bytes read exceed a cap."""

    def __init__(self, stream: io.BufferedIOBase | gzip.GzipFile, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self._read
        if remaining < 0:
            raise ValueError(
                f"tarball exceeds maximum decompressed size ({self._max_bytes} bytes)"
            )
        if size is None or size < 0:
            chunk = self._stream.read(remaining + 1)
        else:
            chunk = self._stream.read(size)
        self._read += len(chunk)
        if self._read > self._max_bytes:
            raise ValueError(
                f"tarball exceeds maximum decompressed size ({self._max_bytes} bytes)"
            )
        return chunk


def parse_skill_tarball(
    data: bytes,
    repo: str,
    ref: str,
    etag: str | None,
    fetched_at: float,
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_EXTRACTED_BYTES,
    max_files: int = MAX_FILES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_TAR_BYTES,
) -> SkillSnapshot:
    if (
        max_file_bytes <= 0
        or max_total_bytes <= 0
        or max_files <= 0
        or max_decompressed_bytes <= 0
    ):
        raise ValueError("tarball extraction limits must be positive")

    commit: str | None = None
    skill_files: dict[str, dict[str, str]] = {}
    file_count = 0
    total_bytes = 0
    members_seen = 0
    member_limit = max(max_files * 10, 10_000)

    try:
        with (
            gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz,
            tarfile.open(fileobj=_BoundedReader(gz, max_decompressed_bytes), mode="r|") as tar,
        ):
            for member in tar:
                members_seen += 1
                if members_seen > member_limit:
                    raise ValueError("tarball exceeds maximum member count")

                raw_name = member.name
                if (
                    not raw_name
                    or "\x00" in raw_name
                    or "\\" in raw_name
                    or raw_name.startswith("/")
                ):
                    continue

                while raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                trimmed = raw_name.rstrip("/")
                if not trimmed:
                    continue

                parts = trimmed.split("/")
                if any(part in {"", ".", ".."} for part in parts):
                    continue

                if commit is None:
                    match = _COMMIT_RE.search(parts[0])
                    if match is not None:
                        commit = match.group(1)

                if not member.isfile():
                    continue

                if len(parts) < 4 or parts[1] != "skills":
                    continue

                skill_dir = parts[2]
                if skill_dir in {"", ".", ".."}:
                    continue

                try:
                    rel_path = validate_relative_skill_path("/".join(parts[3:]))
                except ValueError:
                    continue

                file_count += 1
                if file_count > max_files:
                    raise ValueError(f"tarball skill file count exceeds limit ({max_files})")

                if member.size > max_file_bytes:
                    raise ValueError(
                        f"skill file {rel_path!r} exceeds max_file_bytes ({max_file_bytes})"
                    )

                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                raw_bytes = extracted.read(max_file_bytes + 1)
                if len(raw_bytes) > max_file_bytes:
                    raise ValueError(
                        f"skill file {rel_path!r} exceeds max_file_bytes ({max_file_bytes})"
                    )

                total_bytes += len(raw_bytes)
                if total_bytes > max_total_bytes:
                    raise ValueError(
                        f"extracted skill content exceeds max_total_bytes ({max_total_bytes})"
                    )

                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue

                skill_files.setdefault(skill_dir, {})[rel_path] = text
    except ValueError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"invalid skill tarball: {exc}") from exc

    skills: dict[str, SkillRecord] = {}
    for skill_dir in sorted(skill_files):
        files = skill_files[skill_dir]
        skill_md = files.get("SKILL.md")
        if skill_md is None:
            continue
        name, description = _parse_frontmatter(skill_md, skill_dir)
        supporting_files = tuple(sorted(p for p in files if p != "SKILL.md"))
        ordered_files = dict(sorted(files.items()))
        skills[name] = SkillRecord(
            name=name,
            directory=skill_dir,
            description=description,
            skill_md=skill_md,
            files=ordered_files,
            supporting_files=supporting_files,
        )

    if not skills:
        raise ValueError("upstream tarball contained no valid skills")

    return SkillSnapshot(
        repo=repo,
        ref=ref,
        commit=commit,
        etag=etag,
        fetched_at=fetched_at,
        skills=skills,
    )


def _redact_secret(message: str, secret: str | None) -> str:
    if not secret:
        return message
    redacted = message.replace(secret, "[REDACTED]")
    encoded = quote(secret, safe="")
    if encoded and encoded != secret:
        redacted = redacted.replace(encoded, "[REDACTED]")
    return redacted


class SkillCatalog:
    """Thread-safe 24-hour cached mirror of an upstream GitHub skills repository."""

    def __init__(
        self,
        config: UpstreamConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        max_tarball_bytes: int | None = None,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_total_bytes: int = MAX_TOTAL_EXTRACTED_BYTES,
        max_files: int = MAX_FILES,
    ) -> None:
        self._config = config
        self._transport = transport
        self._clock = clock
        self._max_tarball_bytes = max_tarball_bytes
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes
        self._max_files = max_files

        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._snapshot: SkillSnapshot | None = None
        self._last_attempt_at: float | None = None
        self._last_error_at: float | None = None
        self._serving_stale: bool = False

    def _effective_max_tarball_bytes(self) -> int:
        if self._max_tarball_bytes is not None:
            return self._max_tarball_bytes
        return MAX_TARBALL_BYTES

    def _redact(self, message: str) -> str:
        return _redact_secret(message, self._config.github_token)

    def _is_expired_unlocked(self, snapshot: SkillSnapshot, now: float) -> bool:
        return (now - snapshot.fetched_at) >= self._config.refresh_interval_seconds

    def _in_error_backoff_unlocked(self, now: float) -> bool:
        return (
            self._last_error_at is not None
            and (now - self._last_error_at) < ERROR_RETRY_INTERVAL_SECONDS
        )

    def _is_stale_unlocked(self, snapshot: SkillSnapshot, now: float) -> bool:
        return self._serving_stale or self._is_expired_unlocked(snapshot, now)

    def _fetch_tarball(self, etag: str | None) -> _FetchOutcome:
        url = f"https://api.github.com/repos/{self._config.repo}/tarball/{self._config.ref}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "superpowers-pro",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._config.github_token:
            headers["Authorization"] = f"Bearer {self._config.github_token}"
        if etag:
            headers["If-None-Match"] = etag

        limit = self._effective_max_tarball_bytes()
        with httpx.Client(
            follow_redirects=True,
            timeout=self._config.http_timeout_seconds,
            transport=self._transport,
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code == 304:
                    return _FetchOutcome(
                        not_modified=True,
                        etag=response.headers.get("etag") or etag,
                    )
                response.raise_for_status()

                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError:
                        declared_size = None
                    if declared_size is not None and declared_size > limit:
                        raise ValueError(
                            f"upstream tarball size {declared_size} exceeds limit {limit} bytes"
                        )

                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > limit:
                        raise ValueError(
                            f"upstream tarball stream exceeded limit {limit} bytes"
                        )
                    chunks.append(chunk)

                return _FetchOutcome(
                    not_modified=False,
                    etag=response.headers.get("etag"),
                    data=b"".join(chunks),
                )

    def _sync_unlocked_io(self, prior: SkillSnapshot | None) -> tuple[SkillSnapshot, bool]:
        prior_etag = prior.etag if prior is not None else None
        outcome = self._fetch_tarball(prior_etag)
        fetched_at = self._clock()

        if outcome.not_modified:
            if prior is None:
                raise ValueError("upstream returned 304 Not Modified without a prior snapshot")
            updated = SkillSnapshot(
                repo=prior.repo,
                ref=prior.ref,
                commit=prior.commit,
                etag=outcome.etag,
                fetched_at=fetched_at,
                skills=prior.skills,
            )
            return updated, False

        assert outcome.data is not None
        new_snapshot = parse_skill_tarball(
            outcome.data,
            repo=self._config.repo,
            ref=self._config.ref,
            etag=outcome.etag,
            fetched_at=fetched_at,
            max_file_bytes=self._max_file_bytes,
            max_total_bytes=self._max_total_bytes,
            max_files=self._max_files,
        )
        changed = (
            prior is None
            or new_snapshot.commit != prior.commit
            or new_snapshot.skills != prior.skills
        )
        return new_snapshot, changed

    def get_snapshot(self) -> tuple[SkillSnapshot, bool]:
        now = self._clock()
        with self._lock:
            snap = self._snapshot
            if snap is not None:
                if not self._serving_stale and not self._is_expired_unlocked(snap, now):
                    return snap, False
                if self._in_error_backoff_unlocked(now):
                    return snap, True

        with self._fetch_lock:
            now = self._clock()
            with self._lock:
                snap = self._snapshot
                if snap is not None:
                    if not self._serving_stale and not self._is_expired_unlocked(snap, now):
                        return snap, False
                    if self._in_error_backoff_unlocked(now):
                        return snap, True

            try:
                new_snapshot, _ = self._sync_unlocked_io(snap)
            except Exception as exc:
                redacted = self._redact(str(exc))
                if snap is None:
                    raise RuntimeError(
                        f"failed to load upstream skills: {redacted}"
                    ) from None
                fail_time = self._clock()
                logger.warning(
                    "upstream skill refresh failed; serving stale snapshot: %s",
                    redacted,
                )
                with self._lock:
                    self._last_attempt_at = fail_time
                    self._last_error_at = fail_time
                    self._serving_stale = True
                    return self._snapshot or snap, True

            with self._lock:
                self._snapshot = new_snapshot
                self._last_attempt_at = new_snapshot.fetched_at
                self._last_error_at = None
                self._serving_stale = False
                return new_snapshot, False

    def get_skill(self, name: str) -> tuple[SkillRecord, SkillSnapshot, bool]:
        snapshot, stale = self.get_snapshot()
        key = name.strip() if isinstance(name, str) else ""
        record = snapshot.skills.get(key)
        if record is None:
            for candidate in snapshot.skills.values():
                if candidate.directory == key:
                    record = candidate
                    break
        if record is None:
            available = ", ".join(sorted(snapshot.skills))
            raise ValueError(f"unknown skill {name!r}; available skills: {available}")
        return record, snapshot, stale

    def get_skill_file(
        self, name: str, path: str
    ) -> tuple[str, SkillRecord, SkillSnapshot, bool]:
        normalized = validate_relative_skill_path(path)
        record, snapshot, stale = self.get_skill(name)
        content = record.files.get(normalized)
        if content is None:
            available = (
                ", ".join(record.supporting_files)
                if record.supporting_files
                else "(none)"
            )
            raise ValueError(
                f"unknown file {normalized!r} for skill {record.name!r}; "
                f"supporting files: {available}"
            )
        return content, record, snapshot, stale

    def refresh(self, *, force: bool = True) -> RefreshResult:
        with self._fetch_lock:
            now = self._clock()
            with self._lock:
                snap = self._snapshot
                last_attempt = self._last_attempt_at

                if snap is not None:
                    if not force and not self._is_expired_unlocked(snap, now):
                        remaining = max(
                            1,
                            math.ceil(
                                self._config.refresh_interval_seconds
                                - (now - snap.fetched_at)
                            ),
                        )
                        return RefreshResult(
                            refreshed=False,
                            changed=False,
                            skipped=True,
                            serving_stale=self._serving_stale,
                            snapshot=snap,
                            retry_after_seconds=remaining,
                        )

                    if (
                        last_attempt is not None
                        and self._config.min_refresh_interval_seconds > 0
                    ):
                        elapsed = now - last_attempt
                        if elapsed < self._config.min_refresh_interval_seconds:
                            retry_after = max(
                                1,
                                math.ceil(
                                    self._config.min_refresh_interval_seconds - elapsed
                                ),
                            )
                            return RefreshResult(
                                refreshed=False,
                                changed=False,
                                skipped=True,
                                serving_stale=self._is_stale_unlocked(snap, now),
                                snapshot=snap,
                                retry_after_seconds=retry_after,
                            )

            try:
                new_snapshot, changed = self._sync_unlocked_io(snap)
            except Exception as exc:
                redacted = self._redact(str(exc))
                if snap is None:
                    raise RuntimeError(
                        f"failed to load upstream skills: {redacted}"
                    ) from None
                fail_time = self._clock()
                logger.warning(
                    "manual upstream skill refresh failed; serving stale snapshot: %s",
                    redacted,
                )
                with self._lock:
                    preserved = self._snapshot or snap
                    self._last_attempt_at = fail_time
                    self._last_error_at = fail_time
                    is_expired = self._is_expired_unlocked(preserved, fail_time)
                    self._serving_stale = is_expired
                retry_after = (
                    self._config.min_refresh_interval_seconds
                    if self._config.min_refresh_interval_seconds > 0
                    else None
                )
                return RefreshResult(
                    refreshed=False,
                    changed=False,
                    skipped=False,
                    serving_stale=is_expired,
                    snapshot=preserved,
                    retry_after_seconds=retry_after,
                    error=redacted,
                )

            with self._lock:
                self._snapshot = new_snapshot
                self._last_attempt_at = new_snapshot.fetched_at
                self._last_error_at = None
                self._serving_stale = False
                return RefreshResult(
                    refreshed=True,
                    changed=changed,
                    skipped=False,
                    serving_stale=False,
                    snapshot=new_snapshot,
                )

    def warm_up(self) -> SkillSnapshot | None:
        try:
            snapshot, _ = self.get_snapshot()
            return snapshot
        except Exception as exc:
            logger.warning(
                "upstream skill warm-up failed: %s",
                self._redact(str(exc)),
            )
            return None
